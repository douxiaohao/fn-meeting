"""NAS 本地识别（sherpa-onnx）与本地声纹（speech-lab）的 HTTP 客户端。"""

from __future__ import annotations

import base64
import bisect
import json
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .aicalls import log_ai_call
from .config import _TRUTHY, CFG, UPLOAD_DIR
from .media import _decode_to_pcm, audio_seconds, find_ffmpeg
from .textutil import _ts_label


def asr_provider(which: str) -> str:
    """which: rt=实时识别 / off=整段识别。返回 tencent、local、qwen 或 workbuddy（默认）。"""
    key = "ASR_RT_PROVIDER" if which == "rt" else "ASR_OFF_PROVIDER"
    v = str(CFG.get(key, "workbuddy") or "workbuddy").strip().lower()
    if v in ("local", "sherpa", "ondevice"):
        return "local"
    if v in ("qwen", "dashscope", "bailian"):
        return "qwen"
    if v in ("tencent", "tc", "trtc"):
        return "tencent"
    return "workbuddy"

def local_asr_base() -> str:
    return str(CFG.get("ASR_LOCAL_URL", "http://127.0.0.1:8099")).rstrip("/")

def local_asr_model() -> str:
    return str(CFG.get("ASR_LOCAL_MODEL", "paraformer")).strip() or "paraformer"

def local_asr_post(path: str, body: bytes, timeout: float = 60.0) -> dict:
    """把一段 PCM 推给本地识别服务。body 为空就是收尾/查询类调用。"""
    url = local_asr_base() + path
    req = Request(url, data=body or b"", method="POST",
                  headers={"Content-Type": "application/octet-stream"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"本地识别服务 HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"连不上本地识别服务（{local_asr_base()}）：{e.reason}") from e
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"本地识别请求失败: {e}") from e

def vp_provider() -> str:
    """声纹来源：builtin=随包内置模型（默认），local=本地 speech-lab，tencent=腾讯云。"""
    v = str(CFG.get("VP_PROVIDER", "builtin") or "builtin").strip().lower()
    if v in ("local", "sherpa", "ondevice"):
        return "local"
    if v in ("tencent", "tc"):
        return "tencent"
    return "builtin"

def vp_local_like(prov: str | None = None) -> bool:
    """是否「本地系」声纹（speech-lab 或随包内置模型），向量存本地、不产生云端费用。"""
    return (prov or vp_provider()) in ("local", "builtin")

def vp_db_provider() -> str:
    """声纹库行里的 provider 值：本地系共用 'local'（内置与 speech-lab 用同一个 wespeaker，
    向量格式一致，切到内置模型后原有本地声纹库可继续使用）。"""
    return "local" if vp_local_like() else "tencent"

def vp_local_model(provider: str | None = None) -> str:
    prov = provider or vp_provider()
    if prov == "builtin":
        return "wespeaker"
    return str(CFG.get("VP_LOCAL_MODEL", "wespeaker")).strip() or "wespeaker"

def vp_threshold() -> float:
    """当前声纹来源的判定阈值，统一 0~100 制（本地/内置是余弦×100）。"""
    if vp_local_like():
        try:
            return float(CFG.get("VP_LOCAL_THRESHOLD", "55") or 55)
        except (TypeError, ValueError):
            return 55.0
    try:
        return float(CFG.get("VP_THRESHOLD", "70") or 70)
    except (TypeError, ValueError):
        return 70.0

def local_sv_post(path: str, body: bytes, timeout: float = 30.0,
                  provider: str | None = None) -> dict:
    """把 PCM 推给本地声纹服务：speech-lab 走 HTTP 地址，内置模型走随包声纹引擎。

    provider 可显式指定（后台「检测」在保存前探某一侧时用），缺省按当前配置。
    """
    if (provider or vp_provider()) == "builtin":
        from . import vp_builtin
        method = "POST" if path.startswith("/api/sv/embed") else "GET"
        return vp_builtin.request(method, path, body if method == "POST" else b"", timeout=timeout)
    url = local_asr_base() + path
    req = Request(url, data=body or b"", method="POST",
                  headers={"Content-Type": "application/octet-stream"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"本地声纹服务 HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"连不上本地声纹服务（{local_asr_base()}）：{e.reason}") from e
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"本地声纹请求失败: {e}") from e

def local_sv_embed(wav: Path) -> bytes:
    """把一段 16k 单声道 wav 交给 speech-lab，返回归一化向量（float32 小端字节）。"""
    import wave as _wave
    try:
        with _wave.open(str(wav), "rb") as w:
            pcm = w.readframes(w.getnframes())
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"读取音频失败: {e}") from e
    d = local_sv_post(f"/api/sv/embed?model={quote(vp_local_model())}", pcm, timeout=30)
    if not d.get("ok"):
        raise RuntimeError(d.get("detail") or "本地声纹服务没有返回向量")
    raw = base64.b64decode(d.get("emb") or "")
    if len(raw) < 16:
        raise RuntimeError("本地声纹服务返回的向量为空")
    return raw

def _emb_floats(blob) -> tuple:
    import struct
    n = len(blob) // 4
    return struct.unpack("<%df" % n, bytes(blob[:n * 4]))

def _cosine(a: tuple, b: tuple) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0

_SV_HEALTH = {"at": 0.0, "data": {}}

def local_sv_health(force: bool = False, provider: str | None = None) -> dict:
    """探一次本地声纹服务（缓存 30 秒），看目标模型是否已部署。

    provider 可显式指定 "local"（speech-lab）或 "builtin"（随包内置模型）；
    指定时不读写缓存，结果反映这一次探测。
    """
    now = time.time()
    prov = provider or vp_provider()
    use_cache = provider is None
    if use_cache and not force and now - _SV_HEALTH["at"] < 30:
        return _SV_HEALTH["data"]
    model = vp_local_model(prov)
    out: dict = {"ok": False, "url": local_asr_base(), "model": model,
                 "models": [], "error": ""}
    if prov == "builtin":
        from . import vp_builtin
        out.update(vp_builtin.health())
        if use_cache:
            _SV_HEALTH["at"] = now
            _SV_HEALTH["data"] = out
        return out
    try:
        with urlopen(local_asr_base() + "/api/sv/models", timeout=4) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        names = list((d.get("embedding") or {}).keys())
        out["models"] = names
        if not d.get("ok"):
            out["error"] = "speech-lab 没有启用声纹模块"
        elif not names:
            out["error"] = "speech-lab 里没有部署声纹模型"
        else:
            want = model.lower()
            if not any(want in n.lower() for n in names):
                out["error"] = f"没有模型 {vp_local_model()}，可选 {', '.join(names)}"
            else:
                out["ok"] = True
    except Exception as e:  # noqa: BLE001
        out["error"] = str(getattr(e, "reason", "") or e)
    if use_cache:
        _SV_HEALTH["at"] = now
        _SV_HEALTH["data"] = out
    return out

_LOCAL_HEALTH = {"at": 0.0, "data": {}}

def local_asr_health(force: bool = False) -> dict:
    """探一次本地服务（缓存 30 秒），失败也缓存，避免每次开录音都等超时。"""
    now = time.time()
    if not force and now - _LOCAL_HEALTH["at"] < 30:
        return _LOCAL_HEALTH["data"]
    out: dict = {"ok": False, "url": local_asr_base(), "models": {}, "error": ""}
    try:
        with urlopen(local_asr_base() + "/api/health", timeout=4) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        out.update({
            "ok": bool(d.get("ok")),
            "models": {k: v.get("size_mb") for k, v in (d.get("models") or {}).items()},
            "threads": d.get("threads"),
            "provider": d.get("provider"),
        })
    except Exception as e:  # noqa: BLE001
        out["error"] = str(getattr(e, "reason", "") or e)
    _LOCAL_HEALTH["at"] = now
    _LOCAL_HEALTH["data"] = out
    return out

def local_diarize_enabled() -> bool:
    """本地整段识别是否顺带做说话人分离（ASR_LOCAL_DIARIZE，默认开）。"""
    return str(CFG.get("ASR_LOCAL_DIARIZE", "1")).strip().lower() in _TRUTHY

def local_diarize_model() -> str:
    return str(CFG.get("ASR_LOCAL_DIARIZE_MODEL", "wespeaker")).strip() or "wespeaker"

# 1.11.7：记录本次本地整段识别的分离结果（是否成功、分了几人），给后续「自动认人」
# 判断用。以前只靠逐字稿里 spk 的个数猜，单人会议（只有自己说话）也只有一个 spk:0，
# 会被误判成「分离失败/全场混音」而跳过认人。
_LOCAL_DIAR_STATE: dict[str, dict] = {}

def local_diarize(pcm_path: Path, audio_sec: float, meeting_id: str = "") -> dict:
    """调 speech-lab 的说话人分离（它内部起子进程，不会卡住流式识别）。

    返回 {"ok", "segments": [[start,end,spk],...], "model", "error", "ms"}。
    任何异常都吞成 ok=False，由调用方退回全篇 spk:0，不影响识别本身。
    """
    model = local_diarize_model()
    out: dict = {"ok": False, "segments": [], "model": model, "error": "", "ms": 0.0}
    if not local_diarize_enabled():
        out["error"] = "已关闭本地说话人分离"
        return out
    t0 = time.time()
    try:
        body = pcm_path.read_bytes()
        if len(body) < 32000:
            raise RuntimeError("音频太短")
        # 1.11.6 起识别排在分离之后串行跑，分离可以用满容器 4 核（threads=0 即默认）
        timeout = max(300.0, audio_sec * 1.5 + 120.0)
        d = local_sv_post(
            f"/api/sv/diarize?model={quote(model)}&threads=0&merge=0.5",
            body, timeout=timeout)
        if not d.get("ok"):
            raise RuntimeError(str(d.get("detail") or "分离失败"))
        out["segments"] = d.get("segments") or []
        out["ms"] = float(d.get("ms") or 0)
        out["ok"] = bool(out["segments"])
        if not out["segments"]:
            out["error"] = "分离没有返回片段"
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    finally:
        log_ai_call("asr", "说话人分离", provider="local", model=model,
                    meeting_id=meeting_id, ok=out["ok"],
                    ms=(time.time() - t0) * 1000, cost=0.0,
                    detail=(f"本地分离 {len({s[2] for s in out['segments']})} 人 / "
                            f"{len(out['segments'])} 段") if out["ok"]
                    else (out["error"] or "跳过"))
    return out

def assign_speakers_to_lines(lines: list, segments: list) -> list:
    """把识别出的句子按时间重叠归到说话人，返回 [(start, end, spk, text), ...]。

    lines: [[start, end, text], ...]（paraformer 的句子时间）
    segments: [[start, end, spk], ...]（说话人分离结果）
    重叠取占比最大的那个 spk；完全不重叠（句尾静音等）取离句子中点最近的段。
    最后按首次出现顺序把 spk 重编号为 0..n-1，编号稳定、界面顺序自然。
    """
    segs = sorted(((float(x[0]), float(x[1]), int(x[2])) for x in (segments or [])),
                  key=lambda x: x[0])
    if not segs:
        return [(float(a), float(b), 0, t) for a, b, t in lines]
    ends = [x[1] for x in segs]
    out = []
    for a, b, t in lines:
        a, b = float(a), float(b)
        # 从「结束时间 > 句子起点」的第一段开始扫，长会议也不用全表扫描
        i0 = max(0, bisect.bisect_right(ends, a) - 1)
        best_spk, best_ov = None, 0.0
        for i in range(i0, len(segs)):
            s, e, k = segs[i]
            if s >= b:
                break
            ov = min(b, e) - max(a, s)
            if ov > best_ov:
                best_ov, best_spk = ov, k
        if best_spk is None:
            mid = (a + b) / 2.0
            best_spk = min(segs, key=lambda x: abs((x[0] + x[1]) / 2.0 - mid))[2]
        out.append((a, b, best_spk, t))
    order: dict[int, int] = {}
    res = []
    for a, b, k, t in out:
        if k not in order:
            order[k] = len(order)
        res.append((a, b, order[k], t))
    return res

def _local_stream_lines(pcm_path: Path) -> list:
    """流式分片识别（旧路径，回退用）：60s 一片推 /api/live，返回 [[start,end,text],...]。"""
    sid = uuid.uuid4().hex
    slice_bytes = 16000 * 2 * 60          # 60 秒一个分片，1.9MB/次
    lines: list = []
    with pcm_path.open("rb") as fh:
        while True:
            chunk = fh.read(slice_bytes)
            if not chunk:
                break
            d = local_asr_post(
                f"/api/live?sid={sid}&model={quote(local_asr_model())}",
                chunk, timeout=300)
            lines.extend(d.get("lines") or [])
    end = local_asr_post(f"/api/live/end?sid={sid}", b"", timeout=120)
    lines.extend(end.get("lines") or [])
    return lines

def local_asr_offline(pcm_path: Path, audio_sec: float, turns: list | None = None) -> dict:
    """整段 PCM 交给 speech-lab 的离线识别（VAD 切句 + 离线 paraformer 逐句解码）。

    turns：说话人分离结果 [[start,end,spk],...]（可选）。给了就一起送过去，让
    speech-lab 按说话人切换点把句子再切开，每行只属于一个人；没给/分离失败时
    只按停顿切句。
    返回 {"ok", "lines": [[start,end,text],...], "ms", "model", "error"}。
    speech-lab 还是旧版（没有 /api/asr/offline）或没部署离线模型时 ok=False，
    由调用方回退到流式分片识别，行为和旧版一致。
    """
    import struct
    out: dict = {"ok": False, "lines": [], "ms": 0.0, "model": "", "error": ""}
    t0 = time.time()
    try:
        pcm = pcm_path.read_bytes()
        meta = json.dumps({"turns": turns or []}, ensure_ascii=False).encode("utf-8")
        body = struct.pack(">I", len(meta)) + meta + pcm
        timeout = max(300.0, audio_sec * 0.8 + 120.0)
        # 分离已经跑完，识别可以用满容器 4 核（threads=0 即默认）
        d = local_asr_post("/api/asr/offline?threads=0&framed=1", body, timeout=timeout)
        if not d.get("ok"):
            raise RuntimeError(str(d.get("detail") or "离线识别失败"))
        out["lines"] = d.get("lines") or []
        out["ms"] = float(d.get("ms") or 0)
        out["model"] = str(d.get("model") or "")
        out["ok"] = bool(out["lines"])
        if not out["lines"]:
            out["error"] = "离线识别没有返回文字"
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    out["elapsed_ms"] = (time.time() - t0) * 1000
    return out

def transcribe_local(audio_path: Path, meeting_id: str = "") -> str:
    """整段识别走本地：ffmpeg 解码成 16k 单声道，再交给 speech-lab。

    1.11.8：先做说话人分离（默认 wespeaker 聚类 + 分离前降噪，子进程），再把整段 PCM 连同分离结果
    交给离线整段接口（/api/asr/offline：Silero VAD 按停顿切句 + 离线 paraformer
    逐句解码，句级时间戳到 0.01s，并按说话人切换点再切开），最后按时间重叠把
    每句话归到说话人。speech-lab 还是旧版/离线模型没部署时回退到流式分片
    （60s 一片推 /api/live），行为与旧版一致；分离关闭/失败时退回全篇 spk:0，
    不影响识别本身。
    """
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("系统缺少 ffmpeg，无法解码音频")
    lines: list = []
    mode = "流式分片"
    model_used = local_asr_model()
    t0 = time.time()
    err = ""
    pcm_path = UPLOAD_DIR / f".local_{uuid.uuid4().hex}.pcm"
    diar: dict = {"ok": False, "segments": [], "error": "", "model": local_diarize_model()}
    try:
        _decode_to_pcm(audio_path, pcm_path)
        audio_sec = pcm_path.stat().st_size / 32000.0
        if local_diarize_enabled():
            diar.update(local_diarize(pcm_path, audio_sec, meeting_id))
        turns = diar.get("segments") if diar.get("ok") else None
        off = local_asr_offline(pcm_path, audio_sec, turns)
        if off["ok"]:
            lines = off["lines"]
            mode = "离线整段" + ("+分离切句" if turns else "")
            model_used = off["model"] or model_used
        else:
            lines = _local_stream_lines(pcm_path)
    except Exception as e:  # noqa: BLE001
        err = str(e)
        raise
    finally:
        try:
            pcm_path.unlink(missing_ok=True)
        except OSError:
            pass
        sec = audio_seconds(audio_path) if not err else 0.0
        log_ai_call("asr", "录音文件识别", provider="local",
                    model=model_used, meeting_id=meeting_id, ok=not err,
                    ms=(time.time() - t0) * 1000, amount=sec, unit="sec",
                    cost=0.0, detail=err or f"本地识别 {len(lines)} 句（{mode}）")
    if not lines:
        raise RuntimeError("本地识别没有返回任何文字（音频可能全程无人声）")
    segs = diar.get("segments") or []
    rows = assign_speakers_to_lines(lines, segs)
    # 记下分离状态给 process_meeting 的自动认人判断用（单人会议 ok=True、1 个说话人）
    dst_key = meeting_id or f"_local_{uuid.uuid4().hex}"
    _LOCAL_DIAR_STATE[dst_key] = {
        "ok": bool(diar.get("ok")),
        "speakers": len({s[2] for s in segs}),
        "segments": len(segs),
        "mode": mode,
        "error": str(diar.get("error") or ""),
    }
    while len(_LOCAL_DIAR_STATE) > 32:
        _LOCAL_DIAR_STATE.pop(next(iter(_LOCAL_DIAR_STATE)))
    return "\n".join(f"[{_ts_label(a)},{_ts_label(b)},spk:{k}] {t}"
                     for a, b, k, t in rows if str(t).strip())
