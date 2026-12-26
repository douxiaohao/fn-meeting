#!/usr/bin/env python3
"""内置声纹引擎（仅标准库 HTTP + 随包 sherpa-onnx / numpy）。

由 fnmeeting.vp_builtin 守护进程拉起，只提供声纹认人需要的最小接口：
  · GET  /api/health         健康检查
  · GET  /api/sv/models      模型列表（与 speech-lab 返回结构一致）
  · POST /api/sv/embed?model=  PCM(s16le/16k/单声道) → 归一化 192 维嵌入（base64 小端 float32）

用法：
  python3 sv_server.py --host 127.0.0.1 --port 18099 \
      --model-dir <模型目录> --pylib <随包依赖目录> --threads 2
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SAMPLE_RATE = 16000
ALIAS = {"wespeaker": "wespeaker_zh_cnceleb_resnet34_LM"}
MAX_BODY = 32 * 1024 * 1024


class Engine:
    """模型发现与嵌入计算（单模型：随包的 wespeaker）。"""

    def __init__(self, model_dir: Path, threads: int):
        import numpy as np  # noqa: F401  （由调用方提前把 pylib 加入 sys.path）
        import sherpa_onnx
        self.np = np
        self.sherpa = sherpa_onnx
        self.model_dir = model_dir
        self.threads = max(1, int(threads or 2))
        self.lock = threading.Lock()
        self.models = self._scan()
        if not self.models:
            raise RuntimeError(f"模型目录里没有 .onnx 声纹模型：{model_dir}")
        self.loaded: dict[str, object] = {}

    def _scan(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        if self.model_dir.is_dir():
            for p in sorted(self.model_dir.glob("*.onnx")):
                out[p.stem] = {"path": str(p), "size_mb": round(p.stat().st_size / 1048576, 1)}
        return out

    def resolve(self, name: str) -> str:
        name = (name or "").strip()
        if name in self.models:
            return name
        low = name.lower()
        alias = ALIAS.get(low)
        if alias and alias in self.models:
            return alias
        hits = [k for k in self.models if low and low in k.lower()]
        if len(hits) == 1:
            return hits[0]
        if hits:
            return hits[0]
        # 只有一个内置模型：未指定或名字对不上时回退到它，避免界面配置差异导致不可用
        if len(self.models) == 1:
            return next(iter(self.models))
        raise KeyError(f"没有声纹模型 {name!r}，可选 {sorted(self.models)}")

    def extractor(self, name: str):
        key = self.resolve(name)
        with self.lock:
            ext = self.loaded.get(key)
            if ext is None:
                cfg = self.sherpa.SpeakerEmbeddingExtractorConfig(
                    model=self.models[key]["path"], num_threads=self.threads,
                    provider="cpu", debug=False)
                t0 = time.time()
                ext = self.sherpa.SpeakerEmbeddingExtractor(cfg)
                print(f"[vp-builtin] 加载 {key}（dim={ext.dim}）用时 {time.time() - t0:.1f}s", flush=True)
                self.loaded[key] = ext
            return key, ext

    def embed(self, name: str, pcm: bytes) -> dict:
        key, ext = self.extractor(name)
        np = self.np
        raw = pcm[: len(pcm) - len(pcm) % 2]
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        t0 = time.time()
        with self.lock:
            s = ext.create_stream()
            s.accept_waveform(SAMPLE_RATE, samples)
            s.input_finished()
            v = np.asarray(ext.compute(s), dtype=np.float32)
        n = float(np.linalg.norm(v))
        if n > 0:
            v = v / n
        return {
            "ok": True, "model": key, "dim": int(v.shape[0]),
            "ms": round((time.time() - t0) * 1000, 1),
            "sec": round(len(samples) / SAMPLE_RATE, 2),
            "emb": base64.b64encode(v.tobytes()).decode(),
        }


def make_handler(engine: Engine):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: A003
            # 只保留错误日志，正常请求不刷屏
            return

        def _send(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/api/health":
                models = {k: {"size_mb": v["size_mb"]} for k, v in engine.models.items()}
                return self._send(200, {"ok": True, "service": "vp-builtin", "models": models,
                                        "threads": engine.threads, "provider": "cpu"})
            if path == "/api/sv/models":
                emb = {k: {"size_mb": v["size_mb"],
                           "dim": int(engine.loaded[k].dim) if k in engine.loaded else None}
                       for k, v in engine.models.items()}
                return self._send(200, {"ok": True, "dir": str(engine.model_dir), "embedding": emb,
                                        "segmentation": {}, "loaded": sorted(engine.loaded),
                                        "ffmpeg": "", "fnm_data": ""})
            return self._send(404, {"ok": False, "detail": "not found"})

        def do_POST(self):  # noqa: N802
            u = urlsplit(self.path)
            if u.path != "/api/sv/embed":
                return self._send(404, {"ok": False, "detail": "not found"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._send(413, {"ok": False, "detail": "音频过大"})
            data = self.rfile.read(length) if length > 0 else b""
            if len(data) < 3200:
                return self._send(400, {"ok": False, "detail": "音频太短（不足 0.1 秒）"})
            model = (parse_qs(u.query).get("model") or ["wespeaker"])[0]
            try:
                return self._send(200, engine.embed(model, data))
            except KeyError as e:
                return self._send(404, {"ok": False, "detail": str(e)})
            except Exception as e:  # noqa: BLE001
                print(f"[vp-builtin] embed 失败: {e}", flush=True)
                return self._send(500, {"ok": False, "detail": f"声纹计算失败：{e}"})

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18099)
    ap.add_argument("--model-dir", required=True)
    ap.add_argument("--pylib", default="")
    ap.add_argument("--threads", type=int, default=2)
    args = ap.parse_args()
    if args.pylib:
        sys.path.insert(0, os.path.abspath(args.pylib))
    try:
        engine = Engine(Path(args.model_dir), args.threads)
    except Exception as e:  # noqa: BLE001
        print(f"[vp-builtin] 启动失败：{e}", flush=True)
        return 1
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(engine))
    srv.daemon_threads = True
    print(f"[vp-builtin] listening on {args.host}:{args.port} models={sorted(engine.models)}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
