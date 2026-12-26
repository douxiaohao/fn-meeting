"""内置声纹服务管理：拉起随包 vp-engine/sv_server.py，提供与本地 speech-lab 一致的调用。

内置模型只有 wespeaker 一个（app/bin/vp-engine/models/sv/wespeaker_zh_cnceleb_resnet34_LM.onnx），
依赖 sherpa-onnx + numpy 随包放在 app/bin/vp-engine/pylib，复用系统 Python 3.11。
端口与状态记录在 DATA_DIR/vp-builtin/runtime.json，应用重启时复用仍在运行的服务。
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from ..config import BIN_DIR, DATA_DIR

_OPENER = build_opener(ProxyHandler({}))
_LOCK = threading.Lock()
_STATE = {
    "proc": None, "port": 0, "ready": False, "stopping": False,
    "monitor": None, "last_error": "", "restarts": 0,
}
BUILTIN_MODEL = "wespeaker"


def engine_dir() -> Path:
    p = os.environ.get("VP_BUILTIN_DIR", "").strip()
    return Path(p) if p else (BIN_DIR / "vp-engine")


def data_dir():
    d = DATA_DIR / "vp-builtin"
    d.mkdir(parents=True, exist_ok=True)
    return d


def runtime_file():
    return data_dir() / "runtime.json"


def log_file():
    logs = DATA_DIR / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs / "vp-builtin.log"


def base_url() -> str:
    with _LOCK:
        port = _STATE["port"]
        if not port:
            try:
                port = int((json.loads(runtime_file().read_text(encoding="utf-8")) or {}).get("port") or 0)
            except Exception:  # noqa: BLE001
                port = 0
    return f"http://127.0.0.1:{port or 18099}"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _python_candidates() -> list[str]:
    """按优先级列出真正可执行的 Python 解释器。

    部分运行环境（应用沙箱）里 sys.executable 可能为空字符串，直接拿它当 argv[0]
    会在启动子进程时报 ``[Errno 13] Permission denied: ''``；因此退回 PATH 与常见绝对路径。
    """
    raw: list[str] = []
    env_py = os.environ.get("VP_BUILTIN_PYTHON", "").strip()
    if env_py:
        raw.append(env_py)
    if sys.executable:
        raw.append(sys.executable)
    for name in ("python3.11", "python3"):
        w = shutil.which(name)
        if w:
            raw.append(w)
    raw += ["/usr/bin/python3.11", "/usr/local/bin/python3.11",
            "/usr/bin/python3", "/usr/local/bin/python3"]
    out: list[str] = []
    seen: set[str] = set()
    for p in raw:
        if p in seen:
            continue
        seen.add(p)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            out.append(p)
    return out


def python_bin() -> str:
    c = _python_candidates()
    return c[0] if c else ""


def _probe(port: int, timeout: float = 2.0) -> bool:
    if not port:
        return False
    try:
        with _OPENER.open(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _log_tail(n: int = 400) -> str:
    try:
        data = log_file().read_bytes()[-n:]
        lines = [x for x in data.decode("utf-8", "replace").splitlines() if x.strip()]
        return lines[-1] if lines else ""
    except Exception:  # noqa: BLE001
        return ""


def _save_runtime(port: int) -> None:
    try:
        f = runtime_file()
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"port": port}), encoding="utf-8")
        tmp.replace(f)
    except OSError:
        pass


def _spawn_locked() -> bool:
    eng = engine_dir()
    server = eng / "sv_server.py"
    model_dir = eng / "models" / "sv"
    pylib = eng / "pylib"
    if not server.is_file():
        _STATE["last_error"] = f"内置声纹引擎不存在：{server}"
        return False
    if not model_dir.is_dir() or not list(model_dir.glob("*.onnx")):
        _STATE["last_error"] = f"内置声纹模型缺失：{model_dir}"
        return False
    if not _STATE["port"]:
        _STATE["port"] = _free_port()
    _save_runtime(_STATE["port"])
    py = python_bin()
    if not py:
        _STATE["last_error"] = ("未找到可用的 Python 解释器：sys.executable 为空且 PATH 中没有 python3，"
                                "请确认系统已安装 python3 或设置 VP_BUILTIN_PYTHON")
        return False
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["OMP_NUM_THREADS"] = env.get("VP_BUILTIN_THREADS", "2")
    cmd = [py, str(server), "--host", "127.0.0.1", "--port", str(_STATE["port"]),
           "--model-dir", str(model_dir), "--pylib", str(pylib),
           "--threads", env.get("VP_BUILTIN_THREADS", "2")]
    try:
        log_f = open(log_file(), "ab")
    except OSError:
        log_f = subprocess.DEVNULL
    try:
        proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                stdout=log_f, stderr=subprocess.STDOUT,
                                start_new_session=True)
    except Exception as e:  # noqa: BLE001
        _STATE["last_error"] = f"启动内置声纹服务失败：{e}（解释器 {py}）"
        return False
    finally:
        if log_f is not subprocess.DEVNULL:
            try:
                log_f.close()
            except OSError:
                pass
    _STATE.update(proc=proc, ready=False, last_error="")
    print(f"[vp-builtin] 启动内置声纹服务 pid={proc.pid} port={_STATE['port']} python={py}", flush=True)
    return True


def _monitor_loop() -> None:
    while not _STATE["stopping"]:
        time.sleep(5)
        try:
            with _LOCK:
                if _STATE["stopping"]:
                    break
                proc = _STATE["proc"]
                if proc is not None and proc.poll() is not None:
                    _STATE["proc"] = None
                    _STATE["ready"] = False
                    _STATE["restarts"] += 1
                    _spawn_locked()
                elif proc is not None:
                    _STATE["ready"] = _probe(_STATE["port"])
        except Exception as e:  # noqa: BLE001
            print(f"[vp-builtin] 巡检异常: {e}", flush=True)


def ensure_started(wait: float = 30.0) -> bool:
    """确保内置声纹服务就绪（首次会加载模型，约 1~3 秒）。"""
    with _LOCK:
        if _STATE["stopping"]:
            return False
        if _STATE["ready"] and _probe(_STATE["port"], timeout=1.0):
            return True
        if _STATE["proc"] is not None and _STATE["proc"].poll() is None:
            port = _STATE["port"]
        else:
            try:
                old = int((json.loads(runtime_file().read_text(encoding="utf-8")) or {}).get("port") or 0)
            except Exception:  # noqa: BLE001
                old = 0
            if old and _probe(old, timeout=1.0):
                _STATE.update(port=old, ready=True)
                return True
            _STATE["port"] = 0
            if not _spawn_locked():
                return False
            if _STATE["monitor"] is None:
                t = threading.Thread(target=_monitor_loop, name="vp-builtin-monitor", daemon=True)
                _STATE["monitor"] = t
                t.start()
            port = _STATE["port"]
        deadline = time.time() + max(1.0, wait)
        while time.time() < deadline:
            if _probe(port):
                _STATE["ready"] = True
                _STATE["last_error"] = ""
                _STATE["restarts"] = 0
                return True
            if _STATE["proc"] is not None and _STATE["proc"].poll() is not None:
                tail = _log_tail()
                _STATE["last_error"] = "内置声纹服务启动失败：" + (tail or "详见 logs/vp-builtin.log")
                return False
            time.sleep(0.25)
        _STATE["last_error"] = "内置声纹服务 30 秒内未就绪（首次加载模型较慢，请稍后重试）"
        return False


def stop() -> None:
    _STATE["stopping"] = True
    with _LOCK:
        proc = _STATE["proc"]
        _STATE["proc"] = None
        _STATE["ready"] = False
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass


atexit.register(stop)


def reset_stopping() -> None:
    _STATE["stopping"] = False


def request(method: str, path: str, body: bytes = b"", timeout: float = 30.0) -> dict:
    """请求内置声纹服务（自动启动），返回解析后的 JSON。"""
    if not ensure_started():
        raise RuntimeError(_STATE["last_error"] or "内置声纹服务不可用")
    with _LOCK:
        port = _STATE["port"]
    req = Request(f"http://127.0.0.1:{port}{path}", data=body or b"", method=method,
                  headers={"Content-Type": "application/octet-stream"})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read()
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"内置声纹服务 HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"连不上内置声纹服务：{getattr(e, 'reason', e)}") from e
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"内置声纹服务返回非 JSON：{raw[:200]!r}") from e


def health() -> dict:
    """探测内置声纹服务与模型是否就绪，返回 local_sv_health 同形结构。"""
    out = {"ok": False, "url": "内置模型（随应用打包）", "model": BUILTIN_MODEL,
           "models": [], "error": ""}
    if not ensure_started():
        out["error"] = _STATE["last_error"] or "内置声纹服务不可用"
        out["url"] = base_url()
        return out
    try:
        d = request("GET", "/api/sv/models", timeout=5)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
        return out
    names = list((d.get("embedding") or {}).keys())
    out["models"] = names
    if not d.get("ok"):
        out["error"] = "内置声纹服务未就绪"
    elif not names:
        out["error"] = "内置声纹模型缺失"
    else:
        want = BUILTIN_MODEL.lower()
        if any(want in n.lower() for n in names):
            out["ok"] = True
        else:
            out["error"] = f"内置声纹模型异常：{', '.join(names)}"
    out["url"] = base_url()
    return out


def shutdown() -> None:
    stop()
