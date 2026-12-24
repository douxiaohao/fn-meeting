#!/usr/bin/env python3
"""AI 会议助手 —— 飞牛 fnOS 原生应用后端。

纯 Python 标准库实现，无第三方依赖：
1. 接收手机上传的录音与标记（项目分类、级别）
2. 录音过程中按段上传，边录边出逐字稿（准实时）
3. 调腾讯云录音文件识别 V3（bigmodel + 说话人分离），音频以数据内联上传
4. 调 OpenAI 兼容接口生成结构化会议纪要
5. SQLite 落库，按 NAS 用户（X-Trim-Userid）隔离

运行方式由 cmd/main 拉起。监听两个入口：
- Unix Socket（${TRIM_APPDEST}/app.sock）：飞牛统一网关，会注入用户身份头
- TCP 127.0.0.1:APP_PORT：健康检查与排障回退
"""

from __future__ import annotations

import base64
import bisect
import hashlib
import hmac
import inspect
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
import traceback
import uuid
import wave
import zlib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import Request, urlopen

# ---------------- 路径与配置 ----------------

VERSION = "1.16.7"

APP_PORT = int(os.environ.get("APP_PORT", "12770"))
WEBROOT = Path(os.environ.get("WEBROOT", "./web")).resolve()
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "meetings.db"
CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "./config.json"))
# 页面里改的密钥落在这里（0600），优先于安装向导写的 config.json，
# 这样换密钥不用卸载重装
OVERRIDE_FILE = DATA_DIR / "config.override.json"
SOCKET_PATH = os.environ.get("GATEWAY_SOCKET", "").strip()
if not SOCKET_PATH:
    # 飞牛统一网关把 gatewaySocket 解析为 ${TRIM_APPDEST}/app.sock。
    # TRIM_APPDEST 由 fnOS 注入到启动脚本的环境里，子进程可直接继承，
    # 因此这里不依赖 cmd/main 是否导出了 GATEWAY_SOCKET。
    _apd = os.environ.get("TRIM_APPDEST", "").strip()
    if _apd and os.path.isdir(_apd):
        SOCKET_PATH = str(Path(_apd) / "app.sock")

GATEWAY_PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/fn-meeting")
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(256 * 1024 * 1024)))
TC_INLINE_MAX_BYTES = int(os.environ.get("TC_INLINE_MAX_BYTES", str(3 * 1024 * 1024)))
TC_SEGMENT_SECONDS = int(os.environ.get("TC_SEGMENT_SECONDS", "900"))

ALLOWED_EXT = {".m4a", ".mp3", ".wav", ".aac", ".ogg", ".webm", ".mp4", ".flac"}

SUMMARY_PROMPT = (
    "请把以下会议逐字稿整理成结构化会议纪要，严格按这五部分输出，用 Markdown 标题分节："
    "1) 会议主题；2) 讨论要点；3) 达成的结论；4) 待办事项（每条含负责人和截止时间，"
    "原文没提就写「未指定」）；5) 未决问题。保留原文中的数字、金额、日期和专有名词，"
    "不要编造内容。"
    "逐字稿每行以 [起始秒,结束秒,spk:xxx] 开头，标出这一句是谁说的："
    "xxx 是人名（如 spk:张三）时，正文一律用该姓名指代发言人，待办事项的负责人优先写姓名；"
    "xxx 是「说话人1」「说话人2」这类占位称呼时，正文沿用该称呼，"
    "不要把编号当成姓名，也不要臆测谁是谁。"
)

# 文本导入的是「别处已经整理过的原文/聊天记录/速记」，没有 spk 时间轴，
# 有时带「张三：」这样的人名前缀，提示词要单独写，否则模型会硬套逐字稿格式。
TEXT_PROMPT = (
    "以下内容是用户从其他来源导入的会议原文（可能是语音转写稿、聊天记录、会议速记或他人的会议纪要），"
    "不是带时间轴的逐字稿。请据此整理成结构化会议纪要，严格按这五部分输出，用 Markdown 标题分节："
    "1) 会议主题；2) 讨论要点；3) 达成的结论；4) 待办事项（每条含负责人和截止时间，"
    "原文没提就写「未指定」）；5) 未决问题。"
    "保留原文中的数字、金额、日期和专有名词，不要编造原文没有的信息；"
    "原文用「张三：」「Speaker 1:」这类前缀标出说话人时，正文直接用该名字指代发言人，"
    "遇到未标明的发言不要臆测是谁说的。"
    "如果导入内容本身已是一份纪要，请重组为上述结构并补全缺失部分，不要逐句复述。"
)

# 数据来源标识：本系统录音、腾讯会议同步、语音文件导入、文本导入。
# 库里老的记录 source 为空，一律按「本系统」处理（init_db 会顺手补齐）。
SOURCE_LABELS = {
    "record": "本系统",
    "tmeet": "腾讯会议",
    "audio": "语音导入",
    "text": "文本导入",
}


def norm_source(value) -> str:
    s = str(value or "").strip()
    if not s:
        return "record"
    return s if s in SOURCE_LABELS else s


def source_label(value) -> str:
    s = norm_source(value)
    return SOURCE_LABELS.get(s, s)


# 费用估算用的默认单价（元）。管理后台可改，仅用于折算展示，不是账单口径。
AI_PRICE_DEFAULTS = {
    "ASR_HOUR": 1.5,     # 录音文件识别 元/小时
    "VP_KCALL": 4.2,     # 声纹比对 元/千次（后付费 0~299 千次/日 档）
    "LLM_IN": 2.0,       # 纪要生成输入 元/百万 token
    "LLM_OUT": 8.0,      # 纪要生成输出 元/百万 token
    # Qwen（阿里云百炼）语音识别按 token 计费，元/百万 token
    "QWEN_OFF_IN": 0.8,   # qwen-audio-3.1-asr-flash-filetrans 输入
    "QWEN_OFF_OUT": 2.7,  # qwen-audio-3.1-asr-flash-filetrans 输出
    "QWEN_RT_IN": 6.0,    # qwen-audio-3.1-asr-flash-streaming 输入
    "QWEN_RT_OUT": 4.5,   # qwen-audio-3.1-asr-flash-streaming 输出
}


def load_config() -> dict:
    """先读环境变量，再用配置文件补全（向导写入的密钥在文件里）。"""
    cfg = {}
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    if OVERRIDE_FILE.exists():
        try:
            cfg.update(json.loads(OVERRIDE_FILE.read_text(encoding="utf-8")) or {})
        except Exception:
            pass
    for key in ("TC_SDKAPPID", "TC_SECRETKEY", "TC_API_SECRETID", "TC_API_SECRETKEY",
                "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                "LLM_PROVIDER", "WB_LLM_BASE_URL", "WB_LLM_TOKEN", "WB_LLM_MODEL",
                "TC_ENGINE", "TC_LANGUAGE",
                "TC_ASR_HOST", "TC_RT_ENGINE", "VP_THRESHOLD",
                "VP_PROVIDER", "VP_LOCAL_MODEL", "VP_LOCAL_THRESHOLD",
                "ASR_RT_PROVIDER", "ASR_OFF_PROVIDER", "ASR_LOCAL_URL", "ASR_LOCAL_MODEL",
                "QWEN_API_KEY", "QWEN_BASE_URL", "QWEN_MODEL_OFF", "QWEN_MODEL_RT",
                "QWEN_DIARIZE", "QWEN_SPEAKER_COUNT", "QWEN_LANGUAGE",
                "AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                "TMEET_AUTO_SYNC", "TMEET_SYNC_HOUR", "TMEET_SYNC_DAYS",
                "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT",
                "AI_PRICE_QWEN_OFF_IN", "AI_PRICE_QWEN_OFF_OUT",
                "AI_PRICE_QWEN_RT_IN", "AI_PRICE_QWEN_RT_OUT"):
        val = os.environ.get(key)
        if val:
            cfg[key] = val
    cfg.setdefault("LLM_BASE_URL", "https://api.deepseek.com/v1")
    cfg.setdefault("LLM_MODEL", "deepseek-chat")
    # 纪要来源（1.13.0）：api=OpenAI 兼容的云端接口（原路径），workbuddy=NAS 上常驻登录的
    # WorkBuddy 客户端中继（/api/v1/llm/completions，复用已有会话、不额外产生 API 费用）
    cfg.setdefault("LLM_PROVIDER", "api")
    cfg.setdefault("WB_LLM_BASE_URL", "http://127.0.0.1:23882")
    cfg.setdefault("WB_LLM_MODEL", "deepseek-v4.1-flash")
    cfg.setdefault("TC_ENGINE", "bigmodel")
    cfg.setdefault("TC_LANGUAGE", "zh")
    cfg.setdefault("TC_ASR_HOST", "asr.cloud-rtc.com")
    cfg.setdefault("TC_RT_ENGINE", "bigmodel")
    # 实时识别（边录边上屏）总开关，1=开 0=关；关掉后录音只走结束时整段识别，省一笔实时费用
    cfg.setdefault("RT_ENABLED", "1")
    # 识别服务来源：tencent=腾讯云，local=NAS 上的 sherpa-onnx（speech-lab 容器），
    # qwen=阿里云百炼 Qwen-Audio-ASR（1.12.0）
    cfg.setdefault("ASR_RT_PROVIDER", "tencent")
    cfg.setdefault("ASR_OFF_PROVIDER", "tencent")
    cfg.setdefault("ASR_LOCAL_URL", "http://127.0.0.1:8099")
    cfg.setdefault("ASR_LOCAL_MODEL", "paraformer")
    # Qwen（阿里云百炼）：整段走异步转写（带说话人分离），实时上屏走后端代理的 WebSocket 流式识别
    cfg.setdefault("QWEN_BASE_URL", "https://dashscope.aliyuncs.com")
    cfg.setdefault("QWEN_MODEL_OFF", "qwen-audio-3.1-asr-flash-filetrans")
    cfg.setdefault("QWEN_MODEL_RT", "qwen-audio-3.1-asr-flash-streaming")
    cfg.setdefault("QWEN_DIARIZE", "1")
    cfg.setdefault("QWEN_SPEAKER_COUNT", "0")
    cfg.setdefault("QWEN_LANGUAGE", "zh")
    # 本地整段识别的说话人分离（1.11.6）：1=开 0=关；失败退回全篇 spk:0
    # 1.11.8 起默认用 wespeaker（campplus 在远场低信噪比录音上嵌入挤在一起，容易全并成 1 人）
    cfg.setdefault("ASR_LOCAL_DIARIZE", "1")
    cfg.setdefault("ASR_LOCAL_DIARIZE_MODEL", "wespeaker")
    cfg.setdefault("VP_THRESHOLD", "70")
    # 声纹来源：tencent=腾讯云，local=本地 speech-lab（1.11.5）
    cfg.setdefault("VP_PROVIDER", "tencent")
    cfg.setdefault("VP_LOCAL_MODEL", "wespeaker")
    # 本地阈值用 0~100 制（余弦相似度×100），55 对应 0.55
    cfg.setdefault("VP_LOCAL_THRESHOLD", "55")
    # 费用估算单价（只是折算用的参考价，实际以云厂商账单为准）
    for key, val in AI_PRICE_DEFAULTS.items():
        cfg.setdefault("AI_PRICE_" + key, str(val))
    return cfg


CFG = load_config()

_TRUTHY = {"1", "true", "on", "yes", "y"}


def rt_enabled() -> bool:
    """实时识别（边录边上屏）是否开启，来源是「设置」里的 RT_ENABLED。"""
    return str(CFG.get("RT_ENABLED", "1")).strip().lower() in _TRUTHY


# ---------------- 本地识别（NAS 上的 sherpa-onnx）----------------
# 1.11.0：识别服务多了一个「本地」来源。模型跑在 asr-lab 容器里（默认
# 127.0.0.1:8099），本进程只做转发与拼装，不引入任何第三方依赖。

def asr_provider(which: str) -> str:
    """which: rt=实时识别 / off=整段识别。返回 tencent、local、qwen 或 workbuddy。"""
    key = "ASR_RT_PROVIDER" if which == "rt" else "ASR_OFF_PROVIDER"
    v = str(CFG.get(key, "tencent")).strip().lower()
    if v in ("local", "sherpa", "ondevice"):
        return "local"
    if v in ("qwen", "dashscope", "bailian"):
        return "qwen"
    if v in ("workbuddy", "wb"):
        return "workbuddy"
    return "tencent"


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


# ---------------- 本地声纹（speech-lab 的 /api/sv/embed）----------------
# 1.11.5：声纹多了一个「本地」来源。向量由 speech-lab 容器算（复用 ASR_LOCAL_URL），
# 本进程只做转发和余弦比对，向量直接存在 voiceprints.embedding（float32 小端）。
# 比对分统一换算成 0~100（余弦×100），和腾讯云的分数、阈值、流水口径一致。

def vp_provider() -> str:
    """声纹来源：tencent=腾讯云，local=本地 speech-lab。"""
    v = str(CFG.get("VP_PROVIDER", "tencent")).strip().lower()
    return "local" if v in ("local", "sherpa", "ondevice") else "tencent"


def vp_local_model() -> str:
    return str(CFG.get("VP_LOCAL_MODEL", "wespeaker")).strip() or "wespeaker"


def vp_threshold() -> float:
    """当前声纹来源的判定阈值，统一 0~100 制（本地是余弦×100）。"""
    if vp_provider() == "local":
        try:
            return float(CFG.get("VP_LOCAL_THRESHOLD", "55") or 55)
        except (TypeError, ValueError):
            return 55.0
    try:
        return float(CFG.get("VP_THRESHOLD", "70") or 70)
    except (TypeError, ValueError):
        return 70.0


def local_sv_post(path: str, body: bytes, timeout: float = 30.0) -> dict:
    """把 PCM 推给本地声纹服务（与识别共用 speech-lab 地址）。"""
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


def local_sv_health(force: bool = False) -> dict:
    """探一次本地声纹服务（缓存 30 秒），看目标模型是否已部署。"""
    now = time.time()
    if not force and now - _SV_HEALTH["at"] < 30:
        return _SV_HEALTH["data"]
    out: dict = {"ok": False, "url": local_asr_base(), "model": vp_local_model(),
                 "models": [], "error": ""}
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
            want = vp_local_model().lower()
            if not any(want in n.lower() for n in names):
                out["error"] = f"没有模型 {vp_local_model()}，可选 {', '.join(names)}"
            else:
                out["ok"] = True
    except Exception as e:  # noqa: BLE001
        out["error"] = str(getattr(e, "reason", "") or e)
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


def _ts_label(sec: float) -> str:
    """秒 → 与腾讯云结果一致的 m:ss.SSS（逐字稿解析器认这个格式）。"""
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    return f"{m}:{sec - m * 60:06.3f}"


def local_diarize_enabled() -> bool:
    """本地整段识别是否顺带做说话人分离（ASR_LOCAL_DIARIZE，默认开）。"""
    return str(CFG.get("ASR_LOCAL_DIARIZE", "1")).strip().lower() in _TRUTHY


def local_diarize_model() -> str:
    return str(CFG.get("ASR_LOCAL_DIARIZE_MODEL", "wespeaker")).strip() or "wespeaker"


# 1.11.7：记录本次本地整段识别的分离结果（是否成功、分了几人），给后续「自动认人」
# 判断用。以前只靠逐字稿里 spk 的个数猜，单人会议（只有自己说话）也只有一个 spk:0，
# 会被误判成「分离失败/全场混音」而跳过认人。
_LOCAL_DIAR_STATE: dict[str, dict] = {}


def _decode_to_pcm(audio_path: Path, out_path: Path) -> None:
    """整段解码成 16k 单声道 s16le 临时文件（ffmpeg 纯解码，1 小时音频约几秒）。"""
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError("系统缺少 ffmpeg，无法解码音频")
    proc = subprocess.run(
        [ff, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(audio_path),
         "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-acodec", "pcm_s16le",
         "-y", str(out_path)],
        capture_output=True, timeout=1800)
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        msg = (proc.stderr or b"").decode("utf-8", "replace")[:200]
        raise RuntimeError(f"音频解码失败（ffmpeg 退出码 {proc.returncode}）：{msg}")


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


# ---------------- Qwen（阿里云百炼 Qwen-Audio-ASR）----------------
# 1.12.0：识别来源多了第三个选项 qwen。
#  · 整段识别：qwen-audio-3.1-asr-flash-filetrans（异步任务，支持说话人分离）。
#    本地文件先走百炼临时上传（getPolicy → 表单 POST 到 OSS → oss:// URL），
#    再提交任务、轮询、下载结果 JSON，转成和腾讯云一致的 [m:ss.SSS,m:ss.SSS,spk:N] 逐字稿。
#  · 实时上屏：qwen-audio-3.1-asr-flash-streaming（WebSocket 流式，不支持说话人分离）。
#    API Key 不能下发到浏览器，所以浏览器仍把 PCM 分片 POST 回本应用，
#    由本进程用纯标准库实现的 WebSocket 客户端连百炼，代理收发。
#  · 声纹认人不依赖识别来源：仍按逐字稿里的 spk 分段抽音频，走当前声纹来源（推荐本地 wespeaker）。

def qwen_api_key() -> str:
    return str(CFG.get("QWEN_API_KEY", "")).strip()


def qwen_base_url() -> str:
    base = str(CFG.get("QWEN_BASE_URL", "https://dashscope.aliyuncs.com")).strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "https://dashscope.aliyuncs.com"
    return base


def qwen_model(which: str) -> str:
    key = "QWEN_MODEL_RT" if which == "rt" else "QWEN_MODEL_OFF"
    default = ("qwen-audio-3.1-asr-flash-streaming" if which == "rt"
               else "qwen-audio-3.1-asr-flash-filetrans")
    return str(CFG.get(key, default) or default).strip() or default


def qwen_diarize_enabled() -> bool:
    """Qwen 整段识别是否开启说话人分离（QWEN_DIARIZE，默认开）。"""
    return str(CFG.get("QWEN_DIARIZE", "1")).strip().lower() in _TRUTHY


def qwen_speaker_count() -> int:
    """预估说话人数（2~100）；0/空/非法 = 由模型自动判断。"""
    try:
        n = int(str(CFG.get("QWEN_SPEAKER_COUNT", "0") or "0").strip())
    except (TypeError, ValueError):
        return 0
    return n if 2 <= n <= 100 else 0


def qwen_language_hints() -> list[str]:
    raw = str(CFG.get("QWEN_LANGUAGE", "zh") or "").strip()
    if not raw or raw.lower() in ("auto", "0", "none"):
        return []
    vals = [x.strip().lower() for x in re.split(r"[,，\s]+", raw) if x.strip()]
    return vals[:4]


def qwen_ws_url() -> str:
    """由 HTTP 接口地址推出实时识别 WebSocket 地址（业务空间专属域名原样沿用）。"""
    u = urlsplit(qwen_base_url())
    scheme = "wss" if u.scheme == "https" else "ws"
    host = u.hostname or "dashscope.aliyuncs.com"
    port = f":{u.port}" if u.port else ""
    return f"{scheme}://{host}{port}/api-ws/v1/inference"


def qwen_upload_base() -> str:
    """临时上传/结果下载地址。

    公共 DashScope 入口（dashscope.aliyuncs.com / dashscope-intl）原样沿用；
    百炼业务空间专属域名（如 <ws>.cn-beijing.maas.aliyuncs.com）上不一定有
    /api/v1/uploads，回退到公共入口；其余自定义地址（本机、内网、代理网关）原样使用。
    """
    base = qwen_base_url()
    host = (urlsplit(base).hostname or "").lower()
    if host.endswith("dashscope.aliyuncs.com") or host.endswith("dashscope-intl.aliyuncs.com"):
        return base
    dedicated = (".maas." in host or host.endswith("qianwenaiapi.com")
                 or host.endswith("qwencloudapi.com"))
    if not dedicated:
        return base
    low = base.lower()
    if "ap-southeast" in low or "intl" in low or "singapore" in low:
        return "https://dashscope-intl.aliyuncs.com"
    return "https://dashscope.aliyuncs.com"


def qwen_http(method: str, url: str, payload=None, headers: dict | None = None,
              timeout: int = 120) -> bytes:
    """极简 HTTP 调用，把 DashScope 的错误 JSON 转成可读的 RuntimeError。"""
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, method=method, headers=hdrs)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        msg = raw[:400]
        try:
            d = json.loads(raw)
            err_obj = d.get("error") if isinstance(d.get("error"), dict) else {}
            msg = (d.get("message") or err_obj.get("message") or d.get("detail") or msg)
            code = d.get("code") or err_obj.get("code")
            if code:
                msg = f"{code}: {msg}"
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"Qwen 接口 HTTP {e.code}：{msg}") from e
    except URLError as e:
        raise RuntimeError(f"连不上 Qwen 接口（{url}）：{getattr(e, 'reason', e)}") from e


# ---------------- 纯标准库 WebSocket 客户端（Qwen 实时识别代理用）----------------

class WSConn:
    """极简 WebSocket 客户端（RFC6455），只覆盖 Qwen 实时识别用到的能力。

    TLS 握手 + 自定义请求头（Authorization）→ masked 文本/二进制帧发送 →
    接收（分片、ping/pong、close）。不依赖任何第三方库。
    """

    def __init__(self, url: str, headers: dict | None = None, timeout: float = 10.0):
        u = urlsplit(url)
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "wss" else 80)
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            if u.scheme == "wss":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=host)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Qwen 实时连接失败（无法连接 {host}:{port}：{e}）") from e
        self.sock = sock
        self._send_lock = threading.Lock()
        self._buf = b""
        # HTTP 升级握手：Sec-WebSocket-Key 随机 16 字节 base64
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}" + (f":{port}" if port not in (80, 443) else ""),
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in (headers or {}).items():
            lines.append(f"{k}: {v}")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp += chunk
        head, _, rest = resp.partition(b"\r\n\r\n")
        first = head.split(b"\r\n", 1)[0].decode("latin-1", "replace") if head else ""
        if " 101 " not in first:
            try:
                sock.close()
            except OSError:
                pass
            body = rest[:300].decode("utf-8", "replace")
            raise RuntimeError(f"Qwen 实时连接失败（{first or '无响应'}）：{body}")
        self._buf = rest
        sock.settimeout(timeout)

    def _read_exact(self, n: int, idle_ok: bool = False) -> bytes:
        while len(self._buf) < n:
            self.sock.settimeout(1.0 if idle_ok else 30.0)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout as e:
                # 只在「帧开头且缓冲区为空」时允许超时返回，避免帧半截被打断
                if idle_ok and not self._buf:
                    raise TimeoutError() from e
                if idle_ok:
                    continue
                raise RuntimeError("Qwen 实时连接读取超时") from e
            if not chunk:
                raise EOFError("连接已关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += n.to_bytes(2, "big")
        else:
            header.append(0x80 | 127)
            header += n.to_bytes(8, "big")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(bytes(header) + mask + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_frame(0x2, data)

    def recv(self) -> tuple[int, bytes] | None:
        """读一条完整消息；帧开头空闲超时抛 TimeoutError，连接关闭返回 None。"""
        fragments: list[bytes] = []
        msg_op = 0
        while True:
            b1 = self._read_exact(1, idle_ok=True)[0]
            b2 = self._read_exact(1)[0]
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = int.from_bytes(self._read_exact(2), "big")
            elif ln == 127:
                ln = int.from_bytes(self._read_exact(8), "big")
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(ln) if ln else b""
            if masked:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:       # ping → pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:       # pong
                continue
            if opcode == 0x8:       # close
                return None
            if opcode in (0x1, 0x2):
                msg_op = opcode
                fragments = [data]
            elif opcode == 0x0:
                fragments.append(data)
            else:
                continue
            if fin:
                return msg_op, b"".join(fragments)

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def qwen_token_cost(kind: str, in_tokens: int, out_tokens: int) -> float:
    """按 token 估算 Qwen 费用（元）。kind: off=整段 / rt=实时。"""
    if kind == "rt":
        p_in, p_out = ai_price("QWEN_RT_IN"), ai_price("QWEN_RT_OUT")
    else:
        p_in, p_out = ai_price("QWEN_OFF_IN"), ai_price("QWEN_OFF_OUT")
    return (float(in_tokens or 0) * p_in + float(out_tokens or 0) * p_out) / 1_000_000.0


# ---------------- Qwen 实时识别会话（服务端代理 WebSocket）----------------

_QWEN_LIVE: dict = {}
_QWEN_LIVE_LOCK = threading.Lock()
_QWEN_SID_MEETING: dict[str, str] = {}
_QWEN_RT_LOGGED: dict[str, float] = {}
# 1.14.0：WorkBuddy 实时识别（容器内 relay 代理云端 WebSocket），按 sid 记活跃会话
_WB_LIVE_SIDS: set = set()
_WB_LIVE_LOCK = threading.Lock()


def remember_qwen_sid(sid: str, meeting_id: str) -> None:
    """把实时票据的 sid 关联到会议号，会话结束时按会议记账。"""
    if sid and meeting_id:
        _QWEN_SID_MEETING[sid] = meeting_id
        if len(_QWEN_SID_MEETING) > 200:
            for k in list(_QWEN_SID_MEETING)[:100]:
                _QWEN_SID_MEETING.pop(k, None)


# 1.16.6：经本应用转发的实时识别会话（本地 / Qwen / WorkBuddy），sid 归属表。
# 签发票据时记下「这个 sid 是哪个用户申请的」，推流与结束时核对，
# 避免知道 sid 的其他人往这场录音里灌音频或提前把它结束。
_LIVE_SID_OWNER: dict[str, str] = {}
_LIVE_SID_LOCK = threading.Lock()
_LIVE_SID_MAX = 1000


def bind_live_sid(sid: str, uid: str) -> None:
    """登记 sid 的归属用户；同一 sid 重复签发时以最后一次为准。"""
    if not sid:
        return
    with _LIVE_SID_LOCK:
        _LIVE_SID_OWNER[sid] = uid or ""
        if len(_LIVE_SID_OWNER) > _LIVE_SID_MAX:
            # 超量时清掉最旧的一半，正常情况下一场会议只有一个 sid，不会走到这里
            for k in list(_LIVE_SID_OWNER)[: _LIVE_SID_MAX // 2]:
                _LIVE_SID_OWNER.pop(k, None)


def live_sid_owner(sid: str) -> str | None:
    """返回签发该 sid 的用户；未登记过返回 None。"""
    with _LIVE_SID_LOCK:
        return _LIVE_SID_OWNER.get(sid)


def release_live_sid(sid: str) -> None:
    with _LIVE_SID_LOCK:
        _LIVE_SID_OWNER.pop(sid, None)


def mark_qwen_rt_logged(meeting_id: str) -> None:
    if not meeting_id:
        return
    _QWEN_RT_LOGGED[meeting_id] = time.time()
    if len(_QWEN_RT_LOGGED) > 500:
        for k in list(_QWEN_RT_LOGGED)[:200]:
            _QWEN_RT_LOGGED.pop(k, None)


def qwen_rt_logged(meeting_id: str) -> bool:
    return bool(meeting_id and meeting_id in _QWEN_RT_LOGGED)


class QwenLiveSession:
    """一场 Qwen 实时识别会话：后端连百炼 WebSocket，前端每次 POST 推一段 PCM。

    对外和 speech-lab 的 /api/live 保持一致：push()/end() 返回
    {"ok": True, "lines": [[start_s, end_s, text], ...], "text": 中间结果}，
    其中 lines 只给「上次之后新定稿的句子」，前端直接复用本地模式的上屏逻辑。
    """

    def __init__(self, sid: str, meeting_id: str = ""):
        self.sid = sid
        self.meeting_id = meeting_id
        self.model = qwen_model("rt")
        key = qwen_api_key()
        if not key:
            raise RuntimeError("未配置 Qwen API Key")
        self.ws = WSConn(qwen_ws_url(), headers={
            "Authorization": f"Bearer {key}",
            "User-Agent": "fn-meeting",
        }, timeout=10.0)
        self.task_id = str(uuid.uuid4())
        self.lock = threading.Lock()
        self.started = threading.Event()
        self.finished = threading.Event()
        self.stop_flag = False
        self.error = ""
        self.finished_lines: dict[int, tuple[float, float, str]] = {}
        self.sent_ids: set[int] = set()
        self.partial = ""
        self.cur: dict[int, tuple[float, str]] = {}
        self.usage = {"duration": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        self.last_active = time.time()
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

        params: dict = {"format": "pcm", "sample_rate": 16000, "max_sentence_silence": 800}
        langs = qwen_language_hints()
        if langs:
            params["language_hints"] = langs
        try:
            self._send_json({
                "header": {"action": "run-task", "task_id": self.task_id, "streaming": "duplex"},
                "payload": {
                    "task_group": "audio", "task": "asr", "function": "recognition",
                    "model": self.model, "parameters": params, "input": {},
                },
            })
        except Exception as e:  # noqa: BLE001
            self.close()
            raise RuntimeError(f"向 Qwen 发送 run-task 失败：{e}") from e
        if not self.started.wait(10.0):
            err = self.error or "Qwen 实时识别 10 秒内未返回 task-started"
            self.close()
            raise RuntimeError(err)

    def _send_json(self, obj: dict) -> None:
        self.ws.send_text(json.dumps(obj, ensure_ascii=False))

    def _read_loop(self) -> None:
        while not self.stop_flag:
            try:
                msg = self.ws.recv()
            except TimeoutError:
                continue
            except Exception as e:  # noqa: BLE001
                if not self.finished.is_set():
                    with self.lock:
                        self.error = self.error or f"Qwen 实时连接中断：{e}"
                    self.finished.set()
                break
            if msg is None:
                if not self.finished.is_set():
                    with self.lock:
                        self.error = self.error or "Qwen 实时连接被关闭"
                    self.finished.set()
                break
            op, data = msg
            if op != 0x1:          # 事件都是文本帧
                continue
            try:
                ev = json.loads(data.decode("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(ev, dict):
                self._on_event(ev)

    def _on_event(self, ev: dict) -> None:
        header = ev.get("header") or {}
        name = str(header.get("event") or "")
        if name == "task-started":
            self.started.set()
            return
        if name in ("task-failed", "error"):
            code = str(header.get("error_code") or "")
            msg = str(header.get("error_message") or (ev.get("payload") or {}).get("message") or "")
            with self.lock:
                self.error = f"Qwen 实时识别失败：{code} {msg}".strip()
            self.finished.set()
            return
        if name == "task-finished":
            self._take_usage(ev.get("payload"))
            self.finished.set()
            return
        if name != "result-generated":
            return
        payload = ev.get("payload") or {}
        self._take_usage(payload)
        sentence = ((payload.get("output") or {}).get("sentence")) or {}
        if not isinstance(sentence, dict) or sentence.get("heartbeat"):
            return
        try:
            sid = int(sentence.get("sentence_id") or 0)
        except (TypeError, ValueError):
            return
        if sid <= 0:
            return
        text = str(sentence.get("text") or "").strip()
        begin = float(sentence.get("begin_time") or 0) / 1000.0
        end = float(sentence.get("end_time") or sentence.get("begin_time") or 0) / 1000.0
        is_end = bool(sentence.get("sentence_end"))
        with self.lock:
            if is_end:
                if text:
                    self.finished_lines[sid] = (begin, max(begin, end), text)
                self.cur.pop(sid, None)
            else:
                self.cur[sid] = (begin, text)
            # 中间结果只保留正在进行的那一句
            live = [(k, v[1]) for k, v in sorted(self.cur.items()) if v[1]]
            self.partial = live[-1][1] if live else ""

    def _take_usage(self, payload) -> None:
        if not isinstance(payload, dict):
            return
        u = payload.get("usage")
        if not isinstance(u, dict):
            return
        with self.lock:
            for k in ("duration", "input_tokens", "output_tokens", "total_tokens"):
                try:
                    val = int(u.get(k) or 0)
                except (TypeError, ValueError):
                    val = 0
                # usage 是累计值，只增不减
                if val > int(self.usage.get(k) or 0):
                    self.usage[k] = val

    def push(self, pcm: bytes) -> dict:
        """推一段 PCM（s16le/16k/单声道），返回这次新定稿的行和当前中间结果。"""
        self.last_active = time.time()
        with self.lock:
            err = self.error
            done = self.finished.is_set()
        if err:
            raise RuntimeError(err)
        if done:
            raise RuntimeError("Qwen 实时识别会话已结束")
        try:
            self.ws.send_binary(pcm)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"向 Qwen 发送音频失败：{e}") from e
        return self._snapshot(take=True)

    def _snapshot(self, take: bool = False, text: str | None = None) -> dict:
        with self.lock:
            lines = []
            for sid in sorted(self.finished_lines, key=lambda k: self.finished_lines[k][0]):
                if sid in self.sent_ids:
                    continue
                a, b, t = self.finished_lines[sid]
                lines.append([round(a, 2), round(b, 2), t])
                if take:
                    self.sent_ids.add(sid)
            part = self.partial if text is None else text
            return {"ok": True, "lines": lines, "text": part}

    def end(self) -> dict:
        """收尾：发 finish-task，等 task-finished，返回剩余句子并记账。"""
        self.last_active = time.time()
        if not self.finished.is_set():
            try:
                self._send_json({
                    "header": {"action": "finish-task", "task_id": self.task_id,
                               "streaming": "duplex"},
                    "payload": {"input": {}},
                })
            except Exception:  # noqa: BLE001
                pass
            self.finished.wait(8.0)
        # 还没等到 sentence_end 的尾句也收进来，避免最后一句丢字
        with self.lock:
            for sid, (begin, text) in sorted(self.cur.items()):
                if text and sid not in self.finished_lines:
                    end_s = float(self.usage.get("duration") or 0) or begin
                    self.finished_lines[sid] = (begin, max(begin, end_s), text)
            self.cur.clear()
        out = self._snapshot(take=True, text="")
        self.stop_flag = True
        self.close()
        try:
            self._log_usage(out)
        except Exception:  # noqa: BLE001
            pass
        return out

    def _log_usage(self, out: dict) -> None:
        u = self.usage
        in_t = int(u.get("input_tokens") or 0)
        out_t = int(u.get("output_tokens") or 0)
        total = max(int(u.get("total_tokens") or 0), in_t + out_t)
        cost = qwen_token_cost("rt", in_t, out_t)
        ok = not self.error
        detail = self.error or (
            f"Qwen 实时识别 {len(out.get('lines') or [])} 句，tokens {total}（"
            f"in {in_t} / out {out_t}）")
        log_ai_call("asr", "实时识别", provider="qwen", model=self.model,
                    meeting_id=self.meeting_id, ok=ok, amount=total, unit="token",
                    in_tokens=in_t, out_tokens=out_t, cost=cost, detail=detail)
        if self.meeting_id and ok:
            mark_qwen_rt_logged(self.meeting_id)

    def close(self) -> None:
        self.stop_flag = True
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass


def qwen_live_get(sid: str) -> QwenLiveSession:
    """按 sid 取或建 Qwen 实时会话（顺带回收 30 分钟没动静的僵尸会话）。"""
    now = time.time()
    stale = []
    with _QWEN_LIVE_LOCK:
        stale_keys = [k for k, v in _QWEN_LIVE.items() if now - v.last_active > 1800]
        for k in stale_keys:
            old = _QWEN_LIVE.pop(k, None)
            if old is not None:
                stale.append(old)
        cur = _QWEN_LIVE.get(sid)
    for old in stale:
        try:
            old.close()
        except Exception:  # noqa: BLE001
            pass
    if cur is not None:
        return cur
    meeting_id = _QWEN_SID_MEETING.get(sid, "")
    sess = QwenLiveSession(sid, meeting_id=meeting_id)
    with _QWEN_LIVE_LOCK:
        existing = _QWEN_LIVE.get(sid)
        if existing is not None:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass
            return existing
        _QWEN_LIVE[sid] = sess
    return sess


def qwen_live_end(sid: str) -> dict:
    with _QWEN_LIVE_LOCK:
        sess = _QWEN_LIVE.pop(sid, None)
    _QWEN_SID_MEETING.pop(sid, None)
    if sess is None:
        return {"ok": True, "lines": [], "text": "", "sid": sid}
    try:
        out = sess.end()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e), "lines": [], "text": "", "sid": sid}
    out["sid"] = sid
    return out


# ---------------- Qwen 整段识别（filetrans：上传 → 提交 → 轮询 → 下载）----------------

def qwen_get_upload_policy(model: str) -> dict:
    """调百炼 getPolicy 取临时上传凭证（免费，限流 100 QPS）。"""
    key = qwen_api_key()
    if not key:
        raise RuntimeError("未配置 Qwen API Key")
    url = f"{qwen_upload_base()}/api/v1/uploads?action=getPolicy&model={quote(model)}"
    raw = qwen_http("GET", url, headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }, timeout=60)
    try:
        d = json.loads(raw.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Qwen 上传凭证返回异常：{raw[:200]!r}") from e
    data = d.get("data") if isinstance(d, dict) else None
    if not isinstance(data, dict) or not data.get("upload_host") or not data.get("policy"):
        msg = (d.get("message") or d.get("code") or str(d)[:200]) if isinstance(d, dict) else str(d)[:200]
        raise RuntimeError(f"获取 Qwen 上传凭证失败：{msg}")
    return data


def _qwen_mp_field(boundary: bytes, name: str, value) -> bytes:
    return (b"--" + boundary + b"\r\n"
            + f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + str(value).encode("utf-8") + b"\r\n")


def _qwen_oss_flag(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value if value is not None else "true").strip().lower() or "true"


def qwen_upload_audio(audio_path: Path, model: str) -> str:
    """把音频传到百炼临时存储，返回 oss:// 临时 URL（48 小时有效，仅该模型可用）。"""
    pol = qwen_get_upload_policy(model)
    boundary = ("----fnmeeting" + uuid.uuid4().hex).encode()
    filename = f"audio_{uuid.uuid4().hex[:12]}{audio_path.suffix or '.mp3'}"
    key = f"{str(pol.get('upload_dir') or '').rstrip('/')}/{filename}"
    body = b"".join([
        _qwen_mp_field(boundary, "OSSAccessKeyId", pol.get("oss_access_key_id", "")),
        _qwen_mp_field(boundary, "Signature", pol.get("signature", "")),
        _qwen_mp_field(boundary, "policy", pol.get("policy", "")),
        _qwen_mp_field(boundary, "x-oss-object-acl", pol.get("x_oss_object_acl") or "private"),
        _qwen_mp_field(boundary, "x-oss-forbid-overwrite",
                       _qwen_oss_flag(pol.get("x_oss_forbid_overwrite", True))),
        _qwen_mp_field(boundary, "key", key),
        _qwen_mp_field(boundary, "success_action_status", "200"),
        # file 必须放最后
        (b"--" + boundary + b"\r\n"
         + f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
         + b"Content-Type: audio/mpeg\r\n\r\n"
         + audio_path.read_bytes() + b"\r\n"),
        b"--" + boundary + b"--\r\n",
    ])
    req = Request(str(pol["upload_host"]), data=body, method="POST", headers={
        "Content-Type": "multipart/form-data; boundary=" + boundary.decode(),
        "Content-Length": str(len(body)),
    })
    try:
        with urlopen(req, timeout=600) as resp:
            resp.read()
    except HTTPError as e:
        raw = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"上传音频到百炼存储失败（HTTP {e.code}）：{raw}") from e
    except URLError as e:
        raise RuntimeError(f"连不上百炼上传地址：{getattr(e, 'reason', e)}") from e
    return "oss://" + key


def qwen_prepare_audio(audio_path: Path) -> tuple[Path, Path | None]:
    """转成 16k 单声道 mp3（体积小、格式一定支持）；转码失败就原样上传。

    返回 (上传用文件, 需要清理的临时目录或 None)。
    """
    ff = find_ffmpeg()
    if not ff:
        return audio_path, None
    tmp_dir = UPLOAD_DIR / f".qwen_{uuid.uuid4().hex}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    mp3 = tmp_dir / "audio.mp3"
    try:
        r = subprocess.run(
            [ff, "-y", "-loglevel", "error", "-nostdin", "-i", str(audio_path),
             "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", str(mp3)],
            capture_output=True, timeout=1800)
        if r.returncode == 0 and mp3.is_file() and mp3.stat().st_size > 0:
            return mp3, tmp_dir
    except Exception as e:  # noqa: BLE001
        print(f"[qwen] 音频转码失败，按原文件上传：{e}", flush=True)
    shutil.rmtree(tmp_dir, ignore_errors=True)
    return audio_path, None


def qwen_result_to_transcript(result: dict, diarize: bool) -> tuple[str, dict]:
    """Qwen 结果 JSON → 逐字稿文本 + 分离状态（给 process_meeting 的自动认人判断用）。"""
    transcripts = result.get("transcripts") or []
    tr = transcripts[0] if transcripts and isinstance(transcripts[0], dict) else {}
    sentences = tr.get("sentences") or []
    rows: list[tuple[float, float, int, str]] = []
    remap: dict[str, int] = {}
    has_spk = False
    for s in sentences:
        if not isinstance(s, dict):
            continue
        text = str(s.get("text") or "").strip()
        if not text:
            continue
        try:
            a = float(s.get("begin_time") or 0) / 1000.0
            b = float(s.get("end_time") or s.get("begin_time") or 0) / 1000.0
        except (TypeError, ValueError):
            continue
        if b < a:
            b = a
        raw_spk = s.get("speaker_id")
        if diarize and raw_spk is not None:
            has_spk = True
            k = str(raw_spk)
            if k not in remap:
                remap[k] = len(remap)
            spk = remap[k]
        else:
            spk = 0
        rows.append((a, b, spk, text))
    lines = [f"[{_ts_label(a)},{_ts_label(b)},spk:{k}] {t}" for a, b, k, t in rows]
    ok = (not diarize) or has_spk
    state = {
        "ok": ok,
        "speakers": len({r[2] for r in rows}) if rows else 0,
        "segments": len(rows),
        "mode": "Qwen 说话人分离" if (diarize and has_spk) else "Qwen 整段识别",
        "error": "" if ok else "Qwen 结果里没有 speaker_id（说话人分离未生效）",
    }
    return "\n".join(lines), state


def transcribe_qwen(audio_path: Path, meeting_id: str = "") -> str:
    """整段识别走 Qwen（阿里云百炼 qwen-audio-3.1-asr-flash-filetrans）。

    流程：转 16k mp3 → getPolicy 上传临时 OSS → 提交异步转写（可带说话人分离）
    → 轮询任务 → 下载结果 JSON → 转成 [m:ss.SSS,m:ss.SSS,spk:N] 逐字稿。
    """
    key = qwen_api_key()
    if not key:
        raise RuntimeError("未配置 Qwen API Key（参数配置 → 语音识别 → Qwen）")
    model = qwen_model("off")
    base = qwen_base_url()
    diar = qwen_diarize_enabled()
    spk_n = qwen_speaker_count()
    langs = qwen_language_hints()
    t0 = time.time()
    err = ""
    tmp_dir: Path | None = None
    usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "duration": 0}
    state: dict = {"ok": False, "speakers": 0, "segments": 0,
                   "mode": "Qwen 说话人分离" if diar else "Qwen 整段识别", "error": ""}
    transcript = ""
    try:
        upload_path, tmp_dir = qwen_prepare_audio(audio_path)
        oss_url = qwen_upload_audio(upload_path, model)
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            tmp_dir = None
        params: dict = {"diarization_enabled": bool(diar)}
        if diar and spk_n:
            params["speaker_count"] = spk_n
        if langs:
            params["language_hints"] = langs
        sub_raw = qwen_http(
            "POST", f"{base}/api/v1/services/audio/asr/transcription",
            payload={"model": model, "input": {"file_urls": [oss_url]},
                     "parameters": params},
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "X-DashScope-Async": "enable",
                "X-DashScope-OssResourceResolve": "enable",
            }, timeout=120)
        sub = json.loads(sub_raw.decode("utf-8", "replace"))
        task_id = str(((sub.get("output") or {}).get("task_id")) or "")
        if not task_id:
            msg = sub.get("message") or sub.get("code") or str(sub)[:200]
            raise RuntimeError(f"Qwen 提交转写任务失败：{msg}")

        deadline = time.time() + 3600
        result_url = ""
        while time.time() < deadline:
            raw = qwen_http("GET", f"{base}/api/v1/tasks/{quote(task_id)}",
                            headers={"Authorization": f"Bearer {key}"}, timeout=60)
            polled = json.loads(raw.decode("utf-8", "replace"))
            out = polled.get("output") or {}
            st = str(out.get("task_status") or "").upper()
            u = polled.get("usage") or out.get("usage") or {}
            if isinstance(u, dict):
                for k in usage:
                    try:
                        val = int(u.get(k) or 0)
                    except (TypeError, ValueError):
                        val = 0
                    if val:
                        usage[k] = val
            if st in ("PENDING", "RUNNING"):
                time.sleep(2 if st == "PENDING" else 3)
                continue
            if st == "SUCCEEDED":
                results = out.get("results") or []
                r0 = results[0] if results and isinstance(results[0], dict) else {}
                if str(r0.get("subtask_status") or "").upper() != "SUCCEEDED" \
                        or not r0.get("transcription_url"):
                    msg = r0.get("message") or r0.get("code") or "无结果"
                    raise RuntimeError(f"Qwen 转写子任务失败：{msg}")
                result_url = str(r0["transcription_url"])
                break
            if st in ("FAILED", "UNKNOWN"):
                msg = out.get("message") or out.get("code") or st
                raise RuntimeError(f"Qwen 转写任务失败：{msg}")
            time.sleep(2)
        if not result_url:
            raise RuntimeError("Qwen 识别超时（超过 60 分钟）")

        raw = qwen_http("GET", result_url, timeout=120)
        result = json.loads(raw.decode("utf-8", "replace"))
        transcript, state = qwen_result_to_transcript(result, diar)
        if not transcript.strip():
            raise RuntimeError("Qwen 识别没有返回任何文字（音频可能全程无人声）")
    except Exception as e:  # noqa: BLE001
        err = str(e)
        raise
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        in_t = int(usage.get("input_tokens") or 0)
        out_t = int(usage.get("output_tokens") or 0)
        total_t = int(usage.get("total_tokens") or 0) or (in_t + out_t)
        cost = qwen_token_cost("off", in_t, out_t)
        detail = err or (f"Qwen 整段识别 {state.get('segments', 0)} 句 / "
                         f"{state.get('speakers', 0)} 人（{state.get('mode')}，tokens {total_t}）")
        log_ai_call("asr", "录音文件识别", provider="qwen", model=model,
                    meeting_id=meeting_id, ok=not err,
                    ms=(time.time() - t0) * 1000, amount=total_t, unit="token",
                    in_tokens=in_t, out_tokens=out_t, cost=cost, detail=detail)
        dst_key = meeting_id or f"_qwen_{uuid.uuid4().hex}"
        _LOCAL_DIAR_STATE[dst_key] = {
            "ok": bool(state.get("ok")), "speakers": state.get("speakers", 0),
            "segments": state.get("segments", 0), "mode": state.get("mode", ""),
            "error": state.get("error", ""),
        }
        while len(_LOCAL_DIAR_STATE) > 32:
            _LOCAL_DIAR_STATE.pop(next(iter(_LOCAL_DIAR_STATE)))
    return transcript


def qwen_check() -> dict:
    """检测 Qwen 配置：只调一次免费的 getPolicy（不上传、不产生识别费用）。"""
    key = qwen_api_key()
    out = {
        "ok": False, "base_url": qwen_base_url(), "ws_url": qwen_ws_url(),
        "model_off": qwen_model("off"), "model_rt": qwen_model("rt"),
        "key_tail": key[-4:] if key else "", "diarize": qwen_diarize_enabled(),
        "speaker_count": qwen_speaker_count(), "language": qwen_language_hints(),
        "error": "",
    }
    if not key:
        out["error"] = "未配置 Qwen API Key"
        return out
    try:
        pol = qwen_get_upload_policy(qwen_model("off"))
        out["ok"] = True
        out["upload_host"] = str(pol.get("upload_host") or "")
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    return out


def rt_ready() -> tuple:
    """实时识别能不能用，返回 (可用, 原因)。"""
    if not rt_enabled():
        return False, "实时识别已在设置里关闭"
    if asr_provider("rt") == "local":
        h = local_asr_health()
        if not h.get("ok"):
            return False, f"连不上本地识别服务（{h.get('url') or local_asr_base()}）"
        return True, ""
    if asr_provider("rt") == "qwen":
        if not qwen_api_key():
            return False, "未配置 Qwen API Key"
        if not qwen_base_url().startswith(("http://", "https://")):
            return False, "Qwen 接口地址无效"
        return True, ""
    if asr_provider("rt") == "workbuddy":
        if not wb_llm_token():
            return False, "未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）"
        st = wb_asr_status()
        if not st.get("ok"):
            return False, "WorkBuddy 语音识别未就绪：" + str(st.get("error") or st.get("hint") or "容器中继未返回就绪")
        return True, ""
    if not (CFG.get("TC_SDKAPPID") or "").strip() or not (CFG.get("TC_SECRETKEY") or "").strip():
        return False, "未配置腾讯云 SDKAppID / SecretKey"
    return True, ""


def find_ffmpeg() -> str | None:
    explicit = os.environ.get("FFMPEG_BIN", "")
    if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
        return explicit
    return shutil.which("ffmpeg")


# ---------------- 腾讯会议（元宝纪要）----------------
# 官方 tmeet CLI 自带各平台原生二进制，这里随包分发 Linux 版，
# 由服务进程直接以子进程方式调用，不依赖任何外部中转。
# 1.16.5 起每个登录用户各自连接自己的腾讯会议账号：登录态（master.key + <openid>.enc）
# 与缓存按用户隔离在 DATA_DIR/tmeet/users/<用户目录> 下，互不串号；
# 老版本单账号的登录态（DATA_DIR/tmeet/home 等）启动时自动迁给原来的绑定用户，无需重新授权。
TMEET_BIN = Path(os.environ.get("TMEET_BIN", str(Path(__file__).parent / "tmeet"))).resolve()
TMEET_DIR = Path(os.environ.get("TMEET_DIR", str(DATA_DIR / "tmeet"))).resolve()
TMEET_USERS_DIR = TMEET_DIR / "users"
TMEET_LOGIN_TIMEOUT = int(os.environ.get("TMEET_LOGIN_TIMEOUT", "240"))
TMEET_MIGRATION_KEY = "tmeet:migration"

# 老版本全局（单账号）目录，仅用于迁移
_TMEET_LEGACY_DIRS = {
    "home": TMEET_DIR / "home",
    "conf": TMEET_DIR / "conf",
    "xdgconf": TMEET_DIR / "xdgconf",
    "xdgdata": TMEET_DIR / "xdgdata",
    "xdgcache": TMEET_DIR / "xdgcache",
}

# 登录 / 同步 / 回溯都按用户各自进行：一个用户在授权或同步，不影响其他人
_TMEET_LOGIN_LOCK = threading.Lock()
_TMEET_LOGIN: dict[str, dict] = {}
_TMEET_SYNC_LOCKS: dict[str, threading.Lock] = {}
_TMEET_BACKFILL_LOCKS: dict[str, threading.Lock] = {}
_TMEET_LOCKS_GUARD = threading.Lock()


def _tmeet_lock(table: dict, uid: str) -> threading.Lock:
    with _TMEET_LOCKS_GUARD:
        lk = table.get(uid)
        if lk is None:
            lk = threading.Lock()
            table[uid] = lk
        return lk


def _tmeet_dir_name(uid: str) -> str:
    """uid → 目录名：可读前缀 + 哈希后缀，避免特殊字符或重名。"""
    raw = str(uid or "")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", raw)[:40] or "u"
    tail = uuid.uuid5(uuid.NAMESPACE_URL, "tmeet-user:" + raw).hex[:10]
    return f"{safe}-{tail}"


def tmeet_user_dir(uid: str) -> Path:
    return TMEET_USERS_DIR / _tmeet_dir_name(uid)


def _tk(uid: str, name: str) -> str:
    return f"tmeet:u:{uid}:{name}"


def _tget(uid: str, name: str, default: str = "") -> str:
    return kv_get(_tk(uid, name), default)


def _tset(uid: str, name: str, value) -> None:
    if uid:
        kv_set(_tk(uid, name), str(value))


def _tmeet_users() -> dict[str, str]:
    """登记过腾讯会议授权的用户 {uid: 显示名}。"""
    raw = kv_get("tmeet:users", "{}")
    try:
        d = json.loads(raw or "{}")
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(d, dict):
        return {}
    return {str(k): str(v or "") for k, v in d.items()}


def _tmeet_register_user(uid: str, name: str = "") -> None:
    if not uid:
        return
    d = _tmeet_users()
    old = d.get(uid, "")
    if uid in d and (not name or name == old):
        return
    d[uid] = name or old
    kv_set("tmeet:users", json.dumps(d, ensure_ascii=False))


def tmeet_ready() -> bool:
    try:
        return TMEET_BIN.is_file() and os.access(TMEET_BIN, os.X_OK)
    except OSError:
        return False


def _tmeet_cfg_hour() -> int:
    """同步时刻：0 点是合法值，不能写成 `int(...) or 21` 把它吃掉。"""
    try:
        h = int(CFG.get("TMEET_SYNC_HOUR", 21))
    except (TypeError, ValueError):
        h = 21
    return h if 0 <= h <= 23 else 21


def _tmeet_cfg_days() -> int:
    try:
        d = int(CFG.get("TMEET_SYNC_DAYS", 7))
    except (TypeError, ValueError):
        d = 7
    return max(1, min(400, d))


def tmeet_env(uid: str) -> dict:
    """每个用户的登录态、配置、缓存收在自己的目录下，方便随数据备份，也互不串号。"""
    base = tmeet_user_dir(uid)
    home = base / "home"
    conf = base / "conf"
    for d in (home, conf, base / "xdgconf", base / "xdgdata", base / "xdgcache"):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    e = dict(os.environ)
    e["HOME"] = str(home)
    e["TMEET_CLI_CONFIG_DIR"] = str(conf)
    e["XDG_CONFIG_HOME"] = str(base / "xdgconf")
    e["XDG_DATA_HOME"] = str(base / "xdgdata")
    e["XDG_CACHE_HOME"] = str(base / "xdgcache")
    # NAS 内网直连，别继承外层可能存在的代理
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        e.pop(k, None)
    return e


def tmeet_run(args: list[str], timeout: int = 120, uid: str = "") -> tuple[int, str, str]:
    exe = str(TMEET_BIN)
    if not tmeet_ready():
        raise RuntimeError("应用内未找到腾讯会议组件（app/bin/tmeet），请重新安装完整安装包")
    if not uid:
        raise RuntimeError("缺少用户身份，无法访问腾讯会议")
    p = subprocess.run([exe] + args, capture_output=True, text=True,
                       timeout=timeout, env=tmeet_env(uid))
    return p.returncode, p.stdout or "", p.stderr or ""


def _tmeet_parse_expire(text: str, label: str) -> tuple[str, int]:
    """从 auth status 里取某个 token 的到期时间与剩余天数。"""
    m = re.search(label + r":\s*(valid|expired|invalid)[^\n]*", text or "")
    if not m:
        return "", -1
    line = m.group(0)
    exp = ""
    me = re.search(r"expires at ([\d\-: ]+)", line)
    if me:
        exp = me.group(1).strip()
    days = -1
    md = re.search(r"remaining (\d+)d", line)
    if md:
        days = int(md.group(1))
    elif "remaining" in line:
        days = 0
    return exp, days


def tmeet_status(uid: str) -> dict:
    """当前用户的腾讯会议连接与同步概况。自动同步计划是全局配置，其它都是个人维度。"""
    info = {
        "installed": tmeet_ready(),
        "logged_in": False,
        "user_name": "",
        "openid": "",
        "access_expire": "",
        "access_days": -1,
        "refresh_expire": "",
        "refresh_days": -1,
        "auto_sync": str(CFG.get("TMEET_AUTO_SYNC", "on")).lower() not in ("off", "0", "false"),
        "sync_hour": _tmeet_cfg_hour(),
        "sync_days": _tmeet_cfg_days(),
        "last_sync": _tget(uid, "last_sync", ""),
        "last_auto": _tget(uid, "last_auto", ""),
        "backfill": {
            "state": _tget(uid, "bf_state", ""),
            "to": _tget(uid, "bf_to", ""),
            "cursor": _tget(uid, "bf_cursor", ""),
            "attempt": _tget(uid, "bf_attempt", ""),
            "scanned": int(_tget(uid, "bf_scanned", "0") or 0),
            "created": int(_tget(uid, "bf_created", "0") or 0),
        },
        "error": "",
    }
    if not info["installed"]:
        info["error"] = "未内置 tmeet 组件"
        return info
    if not uid:
        info["error"] = "缺少用户身份"
        return info
    try:
        rc, out, err = tmeet_run(["auth", "status"], 30, uid=uid)
    except Exception as e:  # noqa: BLE001
        info["error"] = str(e)
        return info
    text = (out or "") + (err or "")
    if "Logged in" not in text:
        info["error"] = (text.strip().splitlines() or [""])[-1][:200]
        return info
    info["logged_in"] = True
    m = re.search(r"OpenId:\s*(\S+)", text)
    if m:
        info["openid"] = m.group(1)
    m = re.search(r"UserName:\s*([^\n]+)", text)
    if m:
        info["user_name"] = m.group(1).strip()
    info["access_expire"], info["access_days"] = _tmeet_parse_expire(text, "AccessToken")
    info["refresh_expire"], info["refresh_days"] = _tmeet_parse_expire(text, "RefreshToken")
    return info


def _tmeet_login_get(uid: str) -> dict:
    with _TMEET_LOGIN_LOCK:
        cur = _TMEET_LOGIN.get(uid)
        if not cur:
            return {"state": "idle", "url": "", "msg": "", "started": 0, "done_at": 0}
        st = dict(cur)
    if st["state"] in ("starting", "waiting") and \
            time.time() - st["started"] > TMEET_LOGIN_TIMEOUT + 30:
        st["state"] = "failed"
        st["msg"] = "授权超时，请重新发起"
    return st


def _tmeet_login_set(uid: str, token: int, **kw) -> None:
    """只在同一个授权会话（token 相同）下更新状态，避免过期 worker 覆盖新一次授权。"""
    with _TMEET_LOGIN_LOCK:
        cur = _TMEET_LOGIN.get(uid)
        if not cur or cur.get("started") != token:
            return
        cur.update(kw)


def tmeet_login(uid: str, name: str) -> dict:
    """启动一次后台授权。返回当前状态；该用户已有授权在进行中则直接复用。"""
    if not uid:
        raise RuntimeError("缺少用户身份")
    with _TMEET_LOGIN_LOCK:
        cur = _TMEET_LOGIN.get(uid)
        if cur and cur["state"] in ("starting", "waiting") and \
                time.time() - cur["started"] < TMEET_LOGIN_TIMEOUT:
            return dict(cur)
        started = int(time.time())
        _TMEET_LOGIN[uid] = {"state": "starting", "url": "", "msg": "",
                             "started": started, "done_at": 0}
        st = dict(_TMEET_LOGIN[uid])
    threading.Thread(target=_tmeet_login_worker, args=(uid, name, started), daemon=True).start()
    return st


def tmeet_login_state(uid: str) -> dict:
    return _tmeet_login_get(uid)


def _tmeet_login_worker(uid: str, name: str, token: int) -> None:
    import queue

    deadline = time.time() + TMEET_LOGIN_TIMEOUT
    try:
        p = subprocess.Popen([str(TMEET_BIN), "auth", "login", "--no-browser"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, env=tmeet_env(uid))
    except Exception as e:  # noqa: BLE001
        _tmeet_login_set(uid, token, state="failed", msg=f"启动授权失败：{e}")
        return

    q: queue.Queue = queue.Queue()

    def _reader() -> None:
        try:
            for line in p.stdout:  # type: ignore[union-attr]
                q.put(line)
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    buf: list[str] = []
    try:
        while time.time() < deadline:
            try:
                line = q.get(timeout=1)
            except queue.Empty:
                if p.poll() is not None:
                    break
                continue
            if line is None:
                break
            s = line.strip()
            if not s:
                continue
            buf.append(s)
            if "authorize url" in s:
                url = s.split("url:", 1)[-1].strip()
                _tmeet_login_set(uid, token, state="waiting", url=url,
                                 msg="等待你在浏览器里确认授权")
            if "Login successful" in s:
                _tmeet_login_set(uid, token, msg="授权成功，正在保存登录态")
    finally:
        if p.poll() is None:
            p.kill()
        try:
            p.wait(5)
        except Exception:  # noqa: BLE001
            pass

    st = tmeet_status(uid)
    if st.get("logged_in"):
        _tset(uid, "openid", st.get("openid", ""))
        _tset(uid, "user", st.get("user_name", ""))
        _tmeet_register_user(uid, name or st.get("user_name", ""))
        _tmeet_login_set(uid, token, state="done",
                         msg="已连接：" + st.get("user_name", ""),
                         done_at=int(time.time()))
        print(f"[tmeet] 登录成功 user={st.get('user_name')} uid={uid}", flush=True)
    else:
        # tmeet 的原始输出里既有授权链接又有等待提示，链接已经放到 url 字段了，
        # 这里只保留真正有信息量的行，避免前端把整段输出原样弹出来。
        tail = [x for x in buf
                if "authorize url" not in x
                and "waiting for authorization" not in x
                and "open the following URL" not in x]
        if tail:
            reason = "授权未完成：" + " / ".join(tail[-2:])[:200]
        elif time.time() >= deadline:
            reason = f"授权超时（约 {TMEET_LOGIN_TIMEOUT // 60} 分钟），请重新点「连接腾讯会议」"
        else:
            reason = "授权没有完成，请重新点「连接腾讯会议」"
        _tmeet_login_set(uid, token, state="failed", msg=reason)
        print(f"[tmeet] 登录失败 uid={uid}: {buf[-3:]}", flush=True)


def tmeet_logout(uid: str) -> dict:
    """断开当前用户自己的腾讯会议授权。"""
    rc, out, err = tmeet_run(["auth", "logout"], 60, uid=uid)
    with _TMEET_LOGIN_LOCK:
        _TMEET_LOGIN[uid] = {"state": "idle", "url": "", "msg": "", "started": 0, "done_at": 0}
    _tset(uid, "openid", "")
    _tset(uid, "user", "")
    return {"ok": rc == 0, "output": (out or err).strip()[:300]}


def _tmeet_parties(overview: str) -> str:
    """从元宝纪要概览里取「发言人」名单。

    真实返回的分段之间**没有分隔符**，形如：
        会议主题：健康档案调阅方案研讨发言人：钱红美、尤加力、陈栗姣会议摘要：……
    所以不能一路抓到行尾，要停在下一个段标签之前。
    """
    s = (overview or "").replace("\r\n", " ")
    m = re.search(r"发言人[:：]\s*(.*?)(?=\s*(?:会议摘要|会议主题|会议结论|参会人|另需|$))", s)
    if not m:
        return ""
    return m.group(1).strip(" ｜|、，,;；")[:120]


def _tmeet_overview(overview: str) -> str:
    """给概览里的段标签补上「｜」分隔，读起来不再糊成一句。"""
    s = (overview or "").strip()
    for label in ("发言人", "会议摘要"):
        pat = re.compile(r"(?<![｜|])\s*(" + label + r"[:：])")

        def _rep(m: re.Match, _label: str = label) -> str:
            return (" " if m.start() == 0 else " ｜ ") + m.group(1)

        s = pat.sub(_rep, s)
    return s


def _tmeet_tidy_error(raw: str) -> str:
    """把 CLI 的原始报错收成一句人话。"""
    s = (raw or "").strip()
    if not s:
        return "未知错误"
    if "500246" in s or "使用次数已达上限" in s:
        return ("腾讯会议 CLI 的使用次数已达上限（error 500246），"
                "需在腾讯会议购买 AI 服务席位后才能继续拉取纪要")
    if "Please login" in s or "not logged in" in s.lower():
        return "腾讯会议登录态已失效，请重新授权"
    m = re.search(r'"message"\s*:\s*"([^"]{1,140})"', s)
    if m:
        return m.group(1)
    m2 = re.search(r"business err:\s*(\{.*)", s)
    if m2:
        return m2.group(1)[:160]
    return s.replace("\n", " ")[:160]


def _tmeet_report(overview: str, points: str, todos: list) -> str:
    """把元宝纪要的三块内容拼成与本地纪要一致的 Markdown。"""
    def clean(s: str) -> str:
        s = (s or "").replace("\r\n", "\n").strip()
        s = re.sub(r"\n*-{3,}\n*$", "", s).strip()
        return s

    overview, points = _tmeet_overview(clean(overview)), clean(points)
    parts: list[str] = []
    if overview:
        parts.append("## 会议概览\n\n" + overview)
    if points:
        parts.append("## 主要内容\n\n" + points)
    lines = []
    for t in todos or []:
        if not isinstance(t, dict):
            continue
        content = (t.get("content") or "").strip()
        if not content:
            continue
        owners = [str(o) for o in (t.get("owners") or []) if str(o).strip()]
        lines.append("- " + content + (f"（负责人：{'、'.join(owners)}）" if owners else ""))
    if lines:
        parts.append("## 待办事项\n\n" + "\n".join(lines))
    return "\n\n".join(parts).strip()


# ---------------- 历史回溯（按天配额续跑） ----------------
# 腾讯会议 CLI 读纪要的额度是「20 篇 / 天 / 人」，按自然日重置；一次把整年拉完必然撞上限。
# 所以回溯做成游标式：每天额度恢复后，从上次停的地方接着往回走，直到够到起点。

BACKFILL_QUOTA_HINT = ("使用次数", "500246", "已达上限")


def _backfill_is_quota(errors) -> bool:
    for e in errors or []:
        if any(k in str(e) for k in BACKFILL_QUOTA_HINT):
            return True
    return False


def tmeet_backfill_start(uid: str, to_day: str = "") -> dict:
    """从今天往回按 30 天一段补历史，直到 to_day（默认今年 1 月 1 日）。按用户各自推进。"""
    if not uid:
        raise RuntimeError("缺少用户身份")
    to = (to_day or "").strip()[:10] or (time.strftime("%Y") + "-01-01")
    try:
        datetime.strptime(to, "%Y-%m-%d")
    except ValueError as e:
        raise RuntimeError("回溯起点格式应为 YYYY-MM-DD") from e
    if to >= time.strftime("%Y-%m-%d"):
        raise RuntimeError("回溯起点必须早于今天")
    _tset(uid, "bf_to", to)
    _tset(uid, "bf_cursor", time.strftime("%Y-%m-%d"))
    _tset(uid, "bf_state", "running")
    _tset(uid, "bf_attempt", "")
    _tset(uid, "bf_scanned", "0")
    _tset(uid, "bf_created", "0")
    threading.Thread(target=_tmeet_backfill_worker, args=(uid,), daemon=True).start()
    return tmeet_status(uid).get("backfill") or {}


def _tmeet_backfill_worker(uid: str, max_windows: int = 4) -> None:
    """往回一段段拉；撞到该用户的每日额度就停，游标留着等明天。"""
    if not _tmeet_lock(_TMEET_BACKFILL_LOCKS, uid).acquire(blocking=False):
        return
    try:
        to = _tget(uid, "bf_to", "") or (time.strftime("%Y") + "-01-01")
        cursor = _tget(uid, "bf_cursor", "") or time.strftime("%Y-%m-%d")
        scanned = int(_tget(uid, "bf_scanned", "0") or 0)
        created = int(_tget(uid, "bf_created", "0") or 0)
        to_date = datetime.strptime(to, "%Y-%m-%d").date()
        _tset(uid, "bf_state", "running")
        for _ in range(max(1, max_windows)):
            try:
                d1 = datetime.strptime(cursor, "%Y-%m-%d").date()
            except ValueError:
                break
            d0 = max(d1 - timedelta(days=29), to_date)
            try:
                res = tmeet_sync(start_day=d0.isoformat(), end_day=d1.isoformat(),
                                 trigger="backfill", uid=uid)
            except Exception as e:  # noqa: BLE001
                _tset(uid, "bf_state", "error")
                print(f"[tmeet] 回溯失败 uid={uid} {d0}~{d1}: {e}", flush=True)
                return
            scanned += int(res.get("scanned") or 0)
            created += int(res.get("created") or 0)
            _tset(uid, "bf_scanned", scanned)
            _tset(uid, "bf_created", created)
            if _backfill_is_quota(res.get("errors") or []):
                _tset(uid, "bf_state", "quota")
                _tset(uid, "bf_cursor", d1.isoformat())
                _tset(uid, "bf_attempt", time.strftime("%Y-%m-%d"))
                print(f"[tmeet] 回溯停在 uid={uid} {d0}~{d1}：今日额度用完，明天接着来", flush=True)
                return
            if d0 <= to_date:
                _tset(uid, "bf_cursor", "")
                _tset(uid, "bf_state", "done")
                print(f"[tmeet] 回溯完成 uid={uid}，累计新增 {created} 条", flush=True)
                return
            cursor = (d0 - timedelta(days=1)).isoformat()
            _tset(uid, "bf_cursor", cursor)
    finally:
        _tmeet_lock(_TMEET_BACKFILL_LOCKS, uid).release()


def tmeet_owner(uid: str = "", name: str = "") -> tuple[str, str]:
    """老版本（单账号）时代：这个腾讯会议账号绑定的飞牛用户是谁。

    1.16.5 起登录态和同步都按用户各自进行，不再需要「认领」；
    这里仅用于启动时把老登录态迁移给原来的绑定用户，以及补齐老记录的归属人。
    """
    b_uid = kv_get("tmeet_owner_uid", "")
    b_name = kv_get("tmeet_owner_name", "")

    if not b_uid:
        try:
            with db_connect() as conn:
                row = conn.execute(
                    "SELECT owner_uid, owner_name FROM meetings"
                    " WHERE source='tmeet' AND owner_uid<>''"
                    " ORDER BY created_at ASC LIMIT 1").fetchone()
        except Exception:  # noqa: BLE001
            row = None
        if row:
            b_uid = str(row["owner_uid"] or "")
            b_name = b_name or str(row["owner_name"] or "")

    if not b_uid and uid:
        b_uid = uid
        b_name = b_name or name

    if b_uid and not b_name:
        b_name = name or kv_get("tmeet_user", "") or ("用户" + b_uid)

    if b_uid and (kv_get("tmeet_owner_uid", "") != b_uid
                  or (b_name and kv_get("tmeet_owner_name", "") != b_name)):
        kv_set("tmeet_owner_uid", b_uid)
        if b_name:
            kv_set("tmeet_owner_name", b_name)
    return b_uid, b_name


def tmeet_backfill_owner() -> int:
    """把历史上归属人为空的腾讯会议记录补成原绑定用户，幂等。"""
    uid, name = tmeet_owner()
    if not uid and not name:
        return 0
    try:
        with db_connect() as conn:
            cur = conn.execute(
                "UPDATE meetings SET owner_uid=?, owner_name=?"
                " WHERE source='tmeet' AND (owner_uid='' OR owner_name='')",
                (uid, name))
            conn.commit()
            fixed = cur.rowcount or 0
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 归属人回填失败: {e}", flush=True)
        return 0
    if fixed:
        print(f"[tmeet] 归属人回填 {fixed} 条 → {name or uid}", flush=True)
    return fixed


def tmeet_migrate_legacy() -> dict:
    """老版本单账号登录态 → 按用户隔离目录，幂等，只跑一次。

    原来的 master.key / <openid>.enc、上次同步时间、回溯游标、同步台账全部归给
    老版本绑定的那个用户，升级后不用重新授权；旧目录原地保留作回滚备份。
    """
    stats = {"skipped": False, "uid": "", "files": 0, "rows": 0}
    if kv_get(TMEET_MIGRATION_KEY, "") == "per-user-1":
        stats["skipped"] = True
        return stats
    uid, name = tmeet_owner()
    if not uid:
        # 还没有任何绑定关系（未登录过）：不写标记，下次启动再试
        return stats

    dst = tmeet_user_dir(uid)
    copied = 0
    for sub, src in _TMEET_LEGACY_DIRS.items():
        if not src.is_dir():
            continue
        try:
            files = [p for p in src.rglob("*") if p.is_file()]
        except OSError:
            files = []
        for p in files:
            try:
                target = dst / sub / p.relative_to(src)
                if target.exists():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, target)
                copied += 1
            except OSError as e:  # noqa: PERF203
                print(f"[tmeet] 迁移登录文件失败 {p}: {e}", flush=True)
    for sub in _TMEET_LEGACY_DIRS:
        try:
            (dst / sub).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    try:
        os.chmod(dst, 0o700)
    except OSError:
        pass

    # 老的全局 kv → 该用户的命名空间
    for old, new in (("tmeet_last_sync", "last_sync"), ("tmeet_last_auto", "last_auto"),
                     ("tmeet_openid", "openid"), ("tmeet_user", "user"),
                     ("tmeet_backfill_to", "bf_to"), ("tmeet_backfill_cursor", "bf_cursor"),
                     ("tmeet_backfill_state", "bf_state"),
                     ("tmeet_backfill_attempt", "bf_attempt"),
                     ("tmeet_backfill_scanned", "bf_scanned"),
                     ("tmeet_backfill_created", "bf_created")):
        val = kv_get(old, "")
        if val and not _tget(uid, new, ""):
            _tset(uid, new, val)
    _tmeet_register_user(uid, name or kv_get("tmeet_user", ""))

    # 同步台账：能对上会议记录的按会议归属人，剩下的（失败记录等）归老绑定用户
    try:
        with db_connect() as conn:
            conn.execute(
                "UPDATE tmeet_sync SET owner_uid=("
                "  SELECT m.owner_uid FROM meetings m WHERE m.id=tmeet_sync.local_id"
                ") WHERE owner_uid='' AND local_id<>'' AND EXISTS ("
                "  SELECT 1 FROM meetings m WHERE m.id=tmeet_sync.local_id"
                "  AND m.owner_uid<>'')")
            cur = conn.execute("UPDATE tmeet_sync SET owner_uid=? WHERE owner_uid=''", (uid,))
            fixed = cur.rowcount or 0
            conn.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 迁移同步台账失败: {e}", flush=True)
        fixed = 0

    kv_set(TMEET_MIGRATION_KEY, "per-user-1")
    stats.update(uid=uid, files=copied, rows=fixed)
    print(f"[tmeet] 老登录态已迁移给用户 {name or uid}：文件 {copied} 个，台账 {fixed} 行",
          flush=True)
    return stats


def tmeet_sync(days: int = 7, trigger: str = "manual", uid: str = "", name: str = "",
               start_day: str = "", end_day: str = "") -> dict:
    """拉取腾讯会议元宝纪要，按「会议号 + 纪要 ID」去重入库。

    days：最近 N 天；start_day / end_day（YYYY-MM-DD）：指定区间（同步整年用，
    前端按月分段调用，单次请求不会太长）。
    """
    if not uid:
        raise RuntimeError("缺少用户身份")
    if not _tmeet_lock(_TMEET_SYNC_LOCKS, uid).acquire(timeout=90):
        raise RuntimeError("已有同步任务在跑，请稍后")
    try:
        return _tmeet_sync_impl(days, trigger, uid, name, start_day, end_day)
    finally:
        _tmeet_lock(_TMEET_SYNC_LOCKS, uid).release()


def _tmeet_list(uid: str, start: str, end: str) -> list[dict]:
    """拉一段时间的已结束会议。列表接口分页时自动翻页，避免长区间只拿到第一页。"""
    items: list[dict] = []
    token = ""
    for _ in range(30):
        args = ["meeting", "list-ended", "--start", start, "--end", end, "--compact"]
        if token:
            args += ["--page-token", token]
        rc, out, err = tmeet_run(args, 180, uid=uid)
        if rc != 0:
            raise RuntimeError(_tmeet_tidy_error(err or out))
        try:
            payload = json.loads(out)
        except json.JSONDecodeError as e:
            raise RuntimeError("会议列表返回的不是合法 JSON：" + out[:200]) from e
        data = payload.get("data") or {}
        batch = data.get("meeting_info_list") or []
        items.extend(batch)
        token = str(data.get("next_page_token") or "").strip()
        if not token or not batch:
            break
    return items


def _tmeet_windows(start_day: str, end_day: str, step: int = 30) -> list[tuple[str, str]]:
    """把 [start_day, end_day] 切成不超过 step 天的小窗口。

    列表接口对时间跨度有上限、单页也有条数上限，整年一次查容易漏，
    拆成一段一段查最稳；每段内部还会跟 next_page_token 翻页。
    段数不宜过多：腾讯会议读纪要的额度是 20 篇/天/人，列表调用本身也会占用。
    """
    d0 = datetime.strptime(start_day, "%Y-%m-%d").date()
    d1 = datetime.strptime(end_day, "%Y-%m-%d").date()
    out: list[tuple[str, str]] = []
    cur = d0
    while cur <= d1:
        nxt = min(cur + timedelta(days=max(1, step) - 1), d1)
        out.append((cur.isoformat(), nxt.isoformat()))
        cur = nxt + timedelta(days=1)
    return out


def _tmeet_sync_impl(days: int, trigger: str, uid: str, name: str,
                     start_day: str = "", end_day: str = "") -> dict:
    if not uid:
        raise RuntimeError("缺少用户身份")
    st = tmeet_status(uid)
    if not st.get("logged_in"):
        raise RuntimeError("还没有连接腾讯会议，请先点「连接腾讯会议」")
    try:
        days = max(1, min(400, int(days or 7)))
    except (TypeError, ValueError):
        days = 7

    now = time.time()
    today = datetime.fromtimestamp(now).date()
    if start_day:
        try:
            d0 = datetime.strptime(str(start_day)[:10], "%Y-%m-%d").date()
        except ValueError as err:
            raise RuntimeError("起始日期格式应为 YYYY-MM-DD") from err
    else:
        d0 = datetime.fromtimestamp(now - days * 86400).date()
    if end_day:
        try:
            d1 = datetime.strptime(str(end_day)[:10], "%Y-%m-%d").date()
        except ValueError as err:
            raise RuntimeError("结束日期格式应为 YYYY-MM-DD") from err
    else:
        d1 = today
    d1 = min(d1, today)
    if d0 > d1:
        raise RuntimeError("起始日期晚于结束日期")

    start = d0.isoformat() + "T00:00+08:00"
    end = d1.isoformat() + "T23:59+08:00"
    if d1 == today:
        end = time.strftime("%Y-%m-%dT%H:%M+08:00", time.localtime(now))

    windows = _tmeet_windows(d0.isoformat(), d1.isoformat())
    meetings: list[dict] = []
    list_errors: list[str] = []
    for ws, we in windows:
        try:
            meetings.extend(_tmeet_list(uid, ws + "T00:00+08:00", we + "T23:59+08:00"))
        except RuntimeError as e:  # noqa: PERF203
            list_errors.append(f"{ws}~{we}: {e}")

    # 窗口边界可能重复列出同一场，按会议号去重
    seen: set[str] = set()
    uniq: list[dict] = []
    for m in meetings:
        code = str(m.get("meeting_code") or "").strip()
        if code:
            if code in seen:
                continue
            seen.add(code)
        uniq.append(m)
    meetings = uniq

    # 每个用户的同步记录只归他自己：手动 / 自动 / 回溯都按登录身份落归属
    owner_uid = uid
    owner_name = (name or _tget(uid, "user", "") or _tmeet_users().get(uid, "")
                  or ("用户" + uid))
    if name and _tget(uid, "user", "") != name:
        _tmeet_register_user(uid, name)

    result = {"scanned": len(meetings), "created": 0, "updated": 0,
              "skipped": 0, "no_minute": 0, "failed": 0, "errors": list_errors,
              "start": start, "end": end, "windows": len(windows)}

    ukey = _tmeet_dir_name(uid)
    for m in meetings:
        code = str(m.get("meeting_code") or "").strip()
        if not code:
            continue
        minute = (m.get("minutes") or [{}])[0] if m.get("minutes") else {}
        minute_id = str(minute.get("minute_id") or "").strip()
        if not minute_id:
            result["no_minute"] += 1
            continue
        start_ts = _tmeet_ts(m.get("start_time")) or 0
        base_key = f"{code}:{minute_id}"
        # 按用户隔离幂等键：同一个人同一场会只入库一次，不同用户在同一场会各自入库
        sync_key = f"{ukey}:{base_key}"

        with db_connect() as conn:
            done = conn.execute("SELECT local_id FROM tmeet_sync WHERE sync_key=?",
                                (sync_key,)).fetchone()
            if not done:
                # 老版本单账号的台账键没有用户前缀，按归属人认领，避免重复入库
                done = conn.execute(
                    "SELECT local_id FROM tmeet_sync WHERE sync_key=? AND owner_uid=?",
                    (base_key, uid)).fetchone()
            exists = bool(done and done["local_id"] and conn.execute(
                "SELECT 1 FROM meetings WHERE id=?", (done["local_id"],)).fetchone())
        if exists:
            result["skipped"] += 1
            continue

        rc, out2, err2 = tmeet_run(["minutes", "get", "--meeting-code", code], 120, uid=uid)
        if rc != 0:
            result["failed"] += 1
            raw = (err2 or out2).strip()
            tail = _tmeet_tidy_error(raw)
            result["errors"].append(f"{m.get('subject') or code}: {tail}")
            with db_connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO tmeet_sync (sync_key, meeting_code, minute_id,"
                    " subject, start_ts, local_id, status, error, synced_at, owner_uid)"
                    " VALUES (?,?,?,?,?,'','failed',?,?,?)",
                    (sync_key, code, minute_id, str(m.get("subject") or ""),
                     start_ts, (tail + "｜原始: " + raw.replace("\n", " "))[:500],
                     int(time.time()), owner_uid))
                conn.commit()
            continue
        try:
            mp = json.loads(out2)
            item = (mp.get("data") or {}).get("minutes") or []
            if not item:
                raise ValueError("返回里没有纪要内容")
            one = item[0]
        except Exception as e:  # noqa: BLE001
            result["failed"] += 1
            result["errors"].append(f"{m.get('subject') or code}: {str(e)[:160]}")
            continue

        overview = str(one.get("overview") or "")
        points = str(one.get("summary_points") or "")
        todos = one.get("todos") or []
        subject = str(m.get("subject") or one.get("subject") or "腾讯会议").strip()
        report = _tmeet_report(overview, points, todos)
        if not report:
            result["no_minute"] += 1
            continue

        parties = _tmeet_parties(overview)

        end_ts = _tmeet_ts(m.get("end_time")) or 0
        duration = max(0, end_ts - start_ts) if (start_ts and end_ts) else 0
        # 必须用纯 UUID：详情/更新等路由的正则只认 36 位 uuid，带前缀会 404
        mid = str(uuid.uuid5(uuid.NAMESPACE_URL, "tmeet:" + sync_key))
        created = _tmeet_ts(one.get("created_at")) or start_ts or int(time.time())

        with db_connect() as conn:
            row = conn.execute("SELECT id FROM meetings WHERE id=?", (mid,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE meetings SET title=?, report=?, todos=?, parties=?,"
                    " duration=?, status='done', error='', source='tmeet', source_ref=?,"
                    " owner_uid=CASE WHEN owner_uid='' THEN ? ELSE owner_uid END,"
                    " owner_name=CASE WHEN owner_name='' THEN ? ELSE owner_name END"
                    " WHERE id=?",
                    (subject, report, json.dumps(todos, ensure_ascii=False),
                     parties, duration, code, owner_uid, owner_name, mid))
                result["updated"] += 1
            else:
                conn.execute(
                    "INSERT INTO meetings (id, title, project, level, created_at, status,"
                    " audio_file, transcript, report, error, owner_uid, owner_name,"
                    " speaker_map, live_text, duration, spk_auto, source, source_ref,"
                    " todos, parties)"
                    " VALUES (?,?,'','',?,'done','','',?,'',?,?,'{}','',?,'{}','tmeet',?,?,?)",
                    (mid, subject, created, report, owner_uid, owner_name,
                     duration, code, json.dumps(todos, ensure_ascii=False), parties))
                result["created"] += 1
            conn.execute(
                "INSERT OR REPLACE INTO tmeet_sync (sync_key, meeting_code, minute_id,"
                " subject, start_ts, local_id, status, error, synced_at, owner_uid)"
                " VALUES (?,?,?,?,?,?,'ok','',?,?)",
                (sync_key, code, minute_id, subject, start_ts, mid, int(time.time()), owner_uid))
            conn.commit()

    _tset(uid, "last_sync", time.strftime("%Y-%m-%d %H:%M:%S"))
    if trigger == "auto":
        _tset(uid, "last_auto", time.strftime("%Y-%m-%d"))
    result["ok"] = True
    result["owner_uid"] = owner_uid
    print(f"[tmeet] 同步完成 uid={uid} trigger={trigger} {result}", flush=True)
    return result


def _tmeet_ts(value) -> int:
    """tmeet 返回的时间是 RFC3339（UTC 或带 +08:00），统一转成本地时间戳。"""
    s = str(value or "").strip()
    if not s:
        return 0
    try:
        from datetime import datetime
        s2 = s.replace("Z", "+00:00")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", s2):
            s2 += ":00+08:00"
        if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?", s2):
            fmt = "%Y-%m-%d %H:%M:%S" if s2.count(":") == 2 else "%Y-%m-%d %H:%M"
            return int(datetime.strptime(s2, fmt).timestamp())
        return int(datetime.fromisoformat(s2).timestamp())
    except Exception:  # noqa: BLE001
        return 0


def _tmeet_auto_user(uid: str, name: str) -> None:
    """单个用户的每日自动同步（独立线程，互不阻塞）。"""
    try:
        today = time.strftime("%Y-%m-%d")
        if _tget(uid, "last_auto", "") == today:
            return
        st = tmeet_status(uid)
        if not st.get("logged_in"):
            return
        tmeet_sync(days=_tmeet_cfg_days(), trigger="auto", uid=uid, name=name)
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 自动同步失败 uid={uid}: {e}", flush=True)


def _tmeet_backfill_tick(uid: str, today: str) -> None:
    """单个用户的历史回溯推进（额度撞上限后隔天自动接着走）。"""
    try:
        bf = _tget(uid, "bf_state", "")
        if bf not in ("quota", "running"):
            return
        if bf == "quota" and _tget(uid, "bf_attempt", "") == today:
            return
        if bf == "quota":
            _tset(uid, "bf_attempt", today)
        _tmeet_backfill_worker(uid)
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 回溯推进失败 uid={uid}: {e}", flush=True)


def tmeet_scheduler() -> None:
    """每天到点给每个已连接的用户各自动同步一次；服务晚启动错过时间也会补跑。"""
    time.sleep(20)
    while True:
        try:
            auto = str(CFG.get("TMEET_AUTO_SYNC", "on")).lower()
            if auto in ("off", "0", "false"):
                time.sleep(300)
                continue
            hour = _tmeet_cfg_hour()
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            users = _tmeet_users()
            for uid, name in list(users.items()):
                if not uid:
                    continue
                # 到点且今天还没自动同步过、且当前没有同步任务在跑
                if now.tm_hour >= hour and _tget(uid, "last_auto", "") != today \
                        and not _tmeet_lock(_TMEET_SYNC_LOCKS, uid).locked():
                    threading.Thread(target=_tmeet_auto_user, args=(uid, name),
                                     daemon=True).start()
                # 历史回溯：额度按自然日重置，撞过上限的隔天自动接着往回走
                if _tget(uid, "bf_state", "") in ("quota", "running") \
                        and not _tmeet_lock(_TMEET_BACKFILL_LOCKS, uid).locked():
                    threading.Thread(target=_tmeet_backfill_tick, args=(uid, today),
                                     daemon=True).start()
        except Exception as e:  # noqa: BLE001
            print(f"[tmeet] 自动同步巡检失败: {e}", flush=True)
        time.sleep(300)


# ---------------- 数据库 ----------------

def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meetings (
                id          TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                project     TEXT NOT NULL DEFAULT '',
                level       TEXT NOT NULL DEFAULT '',
                created_at  INTEGER NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                audio_file  TEXT NOT NULL DEFAULT '',
                transcript  TEXT DEFAULT '',
                report      TEXT DEFAULT '',
                error       TEXT DEFAULT '',
                owner_uid   TEXT NOT NULL DEFAULT '',
                owner_name  TEXT NOT NULL DEFAULT '',
                speaker_map TEXT NOT NULL DEFAULT '{}',
                live_text   TEXT NOT NULL DEFAULT '',
                duration    INTEGER NOT NULL DEFAULT 0,
                spk_auto    TEXT NOT NULL DEFAULT '{}',
                source      TEXT NOT NULL DEFAULT '',
                source_ref  TEXT NOT NULL DEFAULT '',
                todos       TEXT NOT NULL DEFAULT '[]',
                parties     TEXT NOT NULL DEFAULT ''
            )
        """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(meetings)")}
        for col, ddl in (
            ("owner_uid", "TEXT NOT NULL DEFAULT ''"),
            ("owner_name", "TEXT NOT NULL DEFAULT ''"),
            ("speaker_map", "TEXT NOT NULL DEFAULT '{}'"),
            ("live_text", "TEXT NOT NULL DEFAULT ''"),
            ("duration", "INTEGER NOT NULL DEFAULT 0"),
            ("spk_auto", "TEXT NOT NULL DEFAULT '{}'"),
            ("vp_debug", "TEXT NOT NULL DEFAULT ''"),
            # 1.6.0：腾讯会议同步进来的会议，report 是元宝纪要，待办单独存一份
            ("source", "TEXT NOT NULL DEFAULT ''"),
            ("source_ref", "TEXT NOT NULL DEFAULT ''"),
            ("todos", "TEXT NOT NULL DEFAULT '[]'"),
            ("parties", "TEXT NOT NULL DEFAULT ''"),
            # 1.10.0：人工校对留痕。纪要 / 逐字稿被改过之后打个时间戳，
            # 界面上标「已人工修改」，也能看出这份纪要不是 AI 原样产出的。
            ("report_edited_at", "INTEGER NOT NULL DEFAULT 0"),
            ("transcript_edited_at", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE meetings ADD COLUMN {col} {ddl}")
        # 1.7.0：来源标识落实体值。1.6.x 之前的录音记录 source 是空串，
        # 语义上就是「本系统录音」，一次性补上，前端就不用到处兼容空值。
        conn.execute("UPDATE meetings SET source='record' WHERE TRIM(source)=''")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS speakers (
                project    TEXT NOT NULL DEFAULT '',
                name       TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                enrolled_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (project, name)
            )
        """)
        scols = {r[1] for r in conn.execute("PRAGMA table_info(speakers)")}
        if "enrolled_at" not in scols:
            conn.execute("ALTER TABLE speakers ADD COLUMN enrolled_at INTEGER NOT NULL DEFAULT 0")
        if "voiceprint_id" not in scols:
            conn.execute("ALTER TABLE speakers ADD COLUMN voiceprint_id TEXT NOT NULL DEFAULT ''")
        # 声纹库按「登录用户」存；1.8.0 起一个人可以有多份模版（同名多行）：
        # 腾讯云的 SpeakerNick 允许重复，一个 group 最多 20 个说话人 ID，
        # 同名的多份模版会一起参与 1:N 检索，取最高分，所以多段不同场景的样本能提高召回。
        # speakers 表保留作 1.5.0 之前的迁移来源，不再写入。
        _vp_cols = {r[1] for r in conn.execute("PRAGMA table_info(voiceprints)")}
        if _vp_cols and "id" not in _vp_cols:
            # 旧库：主键是 (owner_uid, name)，一人只能一份。整表搬到新结构，数据原样保留。
            # 上次迁移如果中断过，先清掉残留的 voiceprints_v1，避免 RENAME 撞名。
            conn.execute("DROP TABLE IF EXISTS voiceprints_v1")
            conn.execute("ALTER TABLE voiceprints RENAME TO voiceprints_v1")
            conn.execute("""
                CREATE TABLE voiceprints (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_uid      TEXT NOT NULL DEFAULT '',
                    name           TEXT NOT NULL,
                    project        TEXT NOT NULL DEFAULT '',
                    group_id       TEXT NOT NULL DEFAULT '',
                    voiceprint_id  TEXT NOT NULL DEFAULT '',
                    meeting_id     TEXT NOT NULL DEFAULT '',
                    seconds        REAL NOT NULL DEFAULT 0,
                    updated_at     INTEGER NOT NULL DEFAULT 0,
                    enrolled_at    INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.execute("""
                INSERT INTO voiceprints
                    (owner_uid, name, project, group_id, voiceprint_id, meeting_id,
                     seconds, updated_at, enrolled_at)
                SELECT owner_uid, name, project, group_id, voiceprint_id, '',
                       0, updated_at, enrolled_at FROM voiceprints_v1
            """)
            n_old = conn.execute("SELECT COUNT(*) FROM voiceprints_v1").fetchone()[0]
            n_new = conn.execute("SELECT COUNT(*) FROM voiceprints").fetchone()[0]
            if n_new != n_old:
                raise RuntimeError("voiceprints 迁移行数不一致：%s -> %s" % (n_old, n_new))
            # 旧表不删，改名留作回滚点（想恢复就把它整表搬回来），只占几百字节
            conn.execute("ALTER TABLE voiceprints_v1 RENAME TO voiceprints_bak_17x")
            print(f"[db] voiceprints 升级为多模版结构（{n_new} 行）", flush=True)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS voiceprints (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_uid      TEXT NOT NULL DEFAULT '',
                name           TEXT NOT NULL,
                project        TEXT NOT NULL DEFAULT '',
                group_id       TEXT NOT NULL DEFAULT '',
                voiceprint_id  TEXT NOT NULL DEFAULT '',
                meeting_id     TEXT NOT NULL DEFAULT '',
                seconds        REAL NOT NULL DEFAULT 0,
                updated_at     INTEGER NOT NULL DEFAULT 0,
                enrolled_at    INTEGER NOT NULL DEFAULT 0,
                provider       TEXT NOT NULL DEFAULT 'tencent',
                embedding      BLOB,
                preset         INTEGER NOT NULL DEFAULT 0
            )
        """)
        # 1.11.5：声纹多一个「本地」来源。老库补 provider/embedding 两列，
        # 已有行默认算腾讯云；本地模版的向量（float32）存 embedding。
        # 1.16.0：preset=1 表示这是管理员「新增」的预设姓名（没有声纹模版，仅登记姓名），
        # 会议详情里选中它时会正式注册一份模版；与自动补的占位行区分开，删除最后一份模版时保留预设。
        _vp_cols2 = {r[1] for r in conn.execute("PRAGMA table_info(voiceprints)")}
        if "provider" not in _vp_cols2:
            conn.execute("ALTER TABLE voiceprints ADD COLUMN provider TEXT NOT NULL DEFAULT 'tencent'")
        if "embedding" not in _vp_cols2:
            conn.execute("ALTER TABLE voiceprints ADD COLUMN embedding BLOB")
        if "preset" not in _vp_cols2:
            conn.execute("ALTER TABLE voiceprints ADD COLUMN preset INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vp_name ON voiceprints(owner_uid, name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vp_meeting ON voiceprints(meeting_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_vp_vpid"
                     " ON voiceprints(owner_uid, voiceprint_id) WHERE voiceprint_id<>''")
        # 1.9.0：每次「自动认出」留一条痕迹（哪场会、哪个说话人、命中哪份模版、多少分）。
        # 声纹库的「最后会议」和「会议追溯」都靠它；只记自动命中，手动命名没有相似度可记。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS vp_matches (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_uid      TEXT NOT NULL DEFAULT '',
                meeting_id     TEXT NOT NULL DEFAULT '',
                spk            TEXT NOT NULL DEFAULT '',
                name           TEXT NOT NULL DEFAULT '',
                voiceprint_id  TEXT NOT NULL DEFAULT '',
                score          REAL NOT NULL DEFAULT 0,
                ts             INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vpm_name"
                     " ON vp_matches(owner_uid, name, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vpm_vpid"
                     " ON vp_matches(voiceprint_id, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vpm_meeting ON vp_matches(meeting_id)")
        conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL DEFAULT '')")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_owner ON meetings(owner_uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_created ON meetings(created_at)")
        # AI 调用流水：录音识别 / 声纹 / 大模型纪要，每次真实调用一条
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_calls (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                ts         INTEGER NOT NULL,
                kind       TEXT NOT NULL DEFAULT '',
                action     TEXT NOT NULL DEFAULT '',
                provider   TEXT NOT NULL DEFAULT '',
                model      TEXT NOT NULL DEFAULT '',
                meeting_id TEXT NOT NULL DEFAULT '',
                title      TEXT NOT NULL DEFAULT '',
                owner_uid  TEXT NOT NULL DEFAULT '',
                ok         INTEGER NOT NULL DEFAULT 1,
                ms         INTEGER NOT NULL DEFAULT 0,
                amount     REAL NOT NULL DEFAULT 0,
                unit       TEXT NOT NULL DEFAULT '',
                in_tokens  INTEGER NOT NULL DEFAULT 0,
                out_tokens INTEGER NOT NULL DEFAULT 0,
                cost       REAL NOT NULL DEFAULT 0,
                detail     TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_ts ON ai_calls(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_kind ON ai_calls(kind, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_meeting ON ai_calls(meeting_id)")
        # 腾讯会议同步台账：以「纪要 ID + 会议号」为幂等键，避免重复入库；
        # 1.16.5 起按用户隔离（owner_uid），同一场会议不同用户各自入库互不影响。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tmeet_sync (
                sync_key     TEXT PRIMARY KEY,
                meeting_code TEXT NOT NULL DEFAULT '',
                minute_id    TEXT NOT NULL DEFAULT '',
                subject      TEXT NOT NULL DEFAULT '',
                start_ts     INTEGER NOT NULL DEFAULT 0,
                local_id     TEXT NOT NULL DEFAULT '',
                status       TEXT NOT NULL DEFAULT '',
                error        TEXT NOT NULL DEFAULT '',
                synced_at    INTEGER NOT NULL DEFAULT 0,
                owner_uid    TEXT NOT NULL DEFAULT ''
            )
        """)
        _ts_cols = {r[1] for r in conn.execute("PRAGMA table_info(tmeet_sync)")}
        if "owner_uid" not in _ts_cols:
            conn.execute("ALTER TABLE tmeet_sync ADD COLUMN owner_uid TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tmeet_start ON tmeet_sync(start_ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tmeet_owner ON tmeet_sync(owner_uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_meeting_source ON meetings(source)")
        conn.commit()


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def kv_get(key: str, default: str = "") -> str:
    try:
        with db_connect() as conn:
            row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return str(row["v"]) if row else default
    except Exception:  # noqa: BLE001
        return default


def kv_set(key: str, value: str) -> None:
    try:
        with db_connect() as conn:
            conn.execute("INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                         (key, str(value)))
    except Exception as e:  # noqa: BLE001
        print(f"[kv] set {key} failed: {e}", flush=True)


# ---------------- 用户显示名注册表 ----------------
# 网关注入 X-Trim-Userid 是数字账号（如 1002），X-Trim-Username 才是登录名（如 wuxuefeng）。
# 老数据里 meetings.owner_name 可能为空，直接展示 owner_uid 会变成一串数字；
# 这里把每次请求认到的 uid -> 显示名记下来（kv: user_names），后台展示/筛选统一走这里。

_USER_NAMES_LOCK = threading.RLock()
_USER_NAMES_CACHE: dict[str, str] | None = None


def _valid_user_name(uid: str, name: str) -> bool:
    name = str(name or "").strip()
    uid = str(uid or "").strip()
    if not name or not uid or uid in ("unknown", "local"):
        return False
    return name not in ("未识别用户", "本地调试") and name != ("用户" + uid)


def _user_names() -> dict[str, str]:
    global _USER_NAMES_CACHE
    with _USER_NAMES_LOCK:
        if _USER_NAMES_CACHE is None:
            d: dict[str, str] = {}
            try:
                raw = kv_get("user_names", "")
                obj = json.loads(raw) if raw else {}
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        if k and v:
                            d[str(k)] = str(v)
            except Exception:  # noqa: BLE001
                d = {}
            _USER_NAMES_CACHE = d
        return dict(_USER_NAMES_CACHE)


def _remember_user_name(uid: str, name: str) -> None:
    """记下 uid -> 登录名；首次见到或改名时落库，并顺手补齐该用户历史会议的空 owner_name。"""
    global _USER_NAMES_CACHE
    uid = str(uid or "").strip()
    name = str(name or "").strip()
    if not _valid_user_name(uid, name):
        return
    with _USER_NAMES_LOCK:
        d = _user_names()
        if d.get(uid) == name:
            return
        d[uid] = name
        _USER_NAMES_CACHE = d
        kv_set("user_names", json.dumps(d, ensure_ascii=False))
    try:
        with db_connect() as conn:
            conn.execute(
                "UPDATE meetings SET owner_name=? WHERE owner_uid=? AND owner_name=''",
                (name, uid))
    except Exception:  # noqa: BLE001
        pass


def _known_user_names() -> dict[str, str]:
    """uid -> 显示名。优先级：登录名注册表 > 腾讯会议昵称 > 会议里留的 owner_name。"""
    names: dict[str, str] = {}
    try:
        with db_connect() as conn:
            for r in conn.execute(
                    "SELECT owner_uid, MAX(owner_name) nm FROM meetings"
                    " WHERE owner_uid<>'' GROUP BY owner_uid"):
                ou = str(r["owner_uid"] or "")
                nm = str(r["nm"] or "").strip()
                if ou and nm and nm != ou and nm != ("用户" + ou):
                    names[ou] = nm
    except Exception:  # noqa: BLE001
        pass
    for k, v in _tmeet_users().items():
        if k and v:
            names[str(k)] = str(v)
    for k, v in _user_names().items():
        if k and v:
            names[str(k)] = str(v)
    return names


# ---------------- AI 调用记账 ----------------
# 每次真实的外部 AI 调用（录音识别 / 声纹 / 大模型纪要）写一条 ai_calls 流水，
# 管理后台据此算调用量、失败率、耗时和费用估算。记账失败绝不影响主流程。

_AI_CTX = threading.local()


class _AIBind:
    """把「当前这次调用属于哪个会议」挂在线程上，省得每个函数都传 meeting_id。"""

    def __init__(self, meeting_id: str = "", owner_uid: str = "", title: str = ""):
        self.vals = (meeting_id or "", owner_uid or "", title or "")
        self.old: tuple = ("", "", "")

    def __enter__(self):
        self.old = (getattr(_AI_CTX, "meeting_id", ""),
                    getattr(_AI_CTX, "owner_uid", ""),
                    getattr(_AI_CTX, "title", ""))
        _AI_CTX.meeting_id, _AI_CTX.owner_uid, _AI_CTX.title = self.vals
        return self

    def __exit__(self, *exc):
        _AI_CTX.meeting_id, _AI_CTX.owner_uid, _AI_CTX.title = self.old
        return False

    def push(self) -> _AIBind:
        self.__enter__()
        return self

    def pop(self) -> None:
        self.__exit__(None, None, None)


def ai_bind(meeting_id: str = "", owner_uid: str = "", title: str = "") -> _AIBind:
    return _AIBind(meeting_id, owner_uid, title)


def ai_price(key: str) -> float:
    try:
        return float(CFG.get("AI_PRICE_" + key) or AI_PRICE_DEFAULTS[key])
    except (TypeError, ValueError, KeyError):
        return float(AI_PRICE_DEFAULTS.get(key, 0.0))


def _ai_context(meeting_id: str = "") -> tuple[str, str, str]:
    """返回 (会议ID, 归属用户, 会议标题)，会议信息缺的字段从库里补。"""
    mid = meeting_id or getattr(_AI_CTX, "meeting_id", "") or ""
    owner = getattr(_AI_CTX, "owner_uid", "") or ""
    title = getattr(_AI_CTX, "title", "") or ""
    if mid and (not title or not owner):
        try:
            with db_connect() as conn:
                row = conn.execute("SELECT title, owner_uid FROM meetings WHERE id=?",
                                   (mid,)).fetchone()
            if row:
                title = title or (row["title"] or "")
                owner = owner or (row["owner_uid"] or "")
        except Exception:  # noqa: BLE001
            pass
    return mid, owner, title


def ai_cost(kind: str, unit: str, amount: float,
            in_tokens: int = 0, out_tokens: int = 0) -> float:
    if kind == "asr" and unit == "sec":
        return float(amount) / 3600.0 * ai_price("ASR_HOUR")
    if kind == "vp" and unit == "call":
        return float(amount) * ai_price("VP_KCALL") / 1000.0
    if kind == "llm":
        return (in_tokens * ai_price("LLM_IN") + out_tokens * ai_price("LLM_OUT")) / 1000000.0
    return 0.0


def log_ai_call(kind: str, action: str, *, model: str = "", provider: str = "",
                meeting_id: str = "", ok: bool = True, ms: float = 0,
                amount: float = 0.0, unit: str = "", in_tokens: int = 0,
                out_tokens: int = 0, cost: float | None = None,
                detail: str = "") -> None:
    try:
        mid, owner, title = _ai_context(meeting_id)
        if cost is None:
            cost = ai_cost(kind, unit, amount, in_tokens, out_tokens)
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO ai_calls (ts, kind, action, provider, model, meeting_id, title,"
                " owner_uid, ok, ms, amount, unit, in_tokens, out_tokens, cost, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(time.time()), kind, action[:40], provider, model[:60], mid, title[:120],
                 owner, 1 if ok else 0, int(ms),
                 0.0 if amount is None else round(float(amount), 3), unit,
                 int(in_tokens or 0), int(out_tokens or 0),
                 round(float(cost), 6), (detail or "")[:300]))
    except Exception as e:  # noqa: BLE001  记账失败不能影响主流程
        print(f"[ai-log] skip {kind}/{action}: {e}", flush=True)


# ---- 静音检测 ----
# 只靠「峰值」判断不可靠：手机麦即使没人说话，底噪峰值也常在 -40 dB 上下，
# 一律放行就会为一整段无声录音付识别费。下面三条判据同时用上。
SILENT_PEAK_DB = -45.0        # 峰值低于此值：基本只有数字静音
SILENT_MEAN_DB = -55.0        # 平均能量低于此值：人声到不了这么低
SILENT_NOISE_DB = -35.0       # silencedetect 的「有声」门限
SILENT_MIN_VOICED_MS = 600.0  # 有声时长不足 0.6 秒：只剩零星爆音/按键声


def audio_levels(path: Path) -> dict | None:
    """一次解码拿到峰值、均值、有声时长（包内只有 ffmpeg，没有 ffprobe）。

    silencedetect 先标出低于噪声门限的时段，volumedetect 再统计整体电平，
    两个滤镜串在一个 -af 里只解码一遍，长会议也不额外耗时。
    读不出来（没有 ffmpeg、文件损坏、超时）返回 None —— 调用方按「有声音」处理。
    """
    ff = find_ffmpeg()
    if not ff:
        return None
    try:
        r = subprocess.run(
            [ff, "-hide_banner", "-nostats", "-i", str(path),
             "-vn", "-sn",
             "-af", f"silencedetect=noise={SILENT_NOISE_DB}dB:d=0.2,volumedetect",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=600)
    except Exception:  # noqa: BLE001
        return None
    err = r.stderr or ""
    m_max = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", err)
    if not m_max:
        return None
    m_mean = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", err)
    total = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m_dur:
        total = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))

    # 累计静音时长；结尾一直静音时没有 silence_end，用总时长补齐
    silent_sec = 0.0
    open_at: float | None = None
    for line in err.splitlines():
        if "silence_start:" in line:
            try:
                open_at = float(line.split("silence_start:", 1)[1].strip().split()[0])
            except (ValueError, IndexError):
                open_at = None
        elif "silence_end:" in line:
            try:
                end = float(line.split("silence_end:", 1)[1].split("|")[0].strip())
            except (ValueError, IndexError):
                continue
            if open_at is not None:
                silent_sec += max(0.0, end - open_at)
            open_at = None
    if open_at is not None and total > open_at:
        silent_sec += total - open_at
    voiced_ms = max(0.0, (total - silent_sec) * 1000.0) if total > 0 else 0.0
    try:
        return {
            "max_db": float(m_max.group(1)),
            "mean_db": float(m_mean.group(1)) if m_mean else None,
            "total_sec": round(total, 2),
            "voiced_ms": round(voiced_ms, 1),
        }
    except ValueError:
        return None


def is_silent(lv: dict | None) -> bool:
    """这段音频是不是「全程没人说话」。命中任一判据即算静音。

    判据：峰值 ≤ −45 dB（数字静音/极静房间）／有声时长不足 0.6 秒（只剩零星爆音）／
    平均能量 ≤ −55 dB（人声到不了这么低）。
    探测失败（lv 为 None）一律当作有声音：宁可多识别一次，也不误伤真实录音。
    """
    if not lv:
        return False
    peak = lv.get("max_db")
    if peak is None:
        return False
    if peak <= SILENT_PEAK_DB:
        return True
    if lv.get("voiced_ms", 0) < SILENT_MIN_VOICED_MS:
        return True
    mean = lv.get("mean_db")
    if mean is not None and mean <= SILENT_MEAN_DB:
        return True
    return False


def level_text(lv: dict) -> str:
    """给用户看的电平说明。"""
    mean = lv.get("mean_db")
    return "峰值 %.1f dB / 均值 %s / 有声 %.1f 秒" % (
        lv.get("max_db", 0.0),
        "?" if mean is None else "%.1f dB" % mean,
        lv.get("voiced_ms", 0.0) / 1000.0)

def audio_seconds(path: Path) -> float:
    """用 ffmpeg 读时长（包内只有 ffmpeg，没有 ffprobe，只能解析 stderr）。"""
    ff = find_ffmpeg()
    if not ff:
        return 0.0
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", str(path)],
                           capture_output=True, text=True, timeout=60)
    except Exception:  # noqa: BLE001
        return 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not m:
        return 0.0
    try:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except ValueError:
        return 0.0


# ---------------- 腾讯云 UserSig ----------------

def gen_usersig(sdkappid: str, secretkey: str, userid: str, expire: int = 86400) -> str:
    cur = int(time.time())
    raw = (
        f"TLS.identifier:{userid}\n"
        f"TLS.sdkappid:{sdkappid}\n"
        f"TLS.time:{cur}\n"
        f"TLS.expire:{expire}\n"
    )
    sig = base64.b64encode(
        hmac.new(secretkey.encode(), raw.encode(), hashlib.sha256).digest()
    ).decode()
    payload = {
        "TLS.ver": "2.0",
        "TLS.identifier": str(userid),
        "TLS.sdkappid": int(sdkappid),
        "TLS.expire": int(expire),
        "TLS.time": int(cur),
        "TLS.sig": sig,
    }
    compressed = zlib.compress(json.dumps(payload).encode())
    return base64.b64encode(compressed).decode().replace("+", "*").replace("/", "-").replace("=", "_")


# ---------------- 腾讯云 API 3.0 签名（声纹接口用）----------------

TC_API_HOST = "asr.tencentcloudapi.com"
TC_API_SERVICE = "asr"
TC_API_VERSION = "2019-06-14"


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _api_creds() -> tuple[str, str]:
    sid = (CFG.get("TC_API_SECRETID") or "").strip()
    skey = (CFG.get("TC_API_SECRETKEY") or "").strip()
    if not sid or not skey:
        raise RuntimeError("未配置腾讯云账号 API 密钥，声纹功能不可用")
    return sid, skey


# 声纹各 Action 的记账口径：(能力, 中文动作, 是否计费调用)
TC_ACTION_META = {
    "VoicePrintEnroll": ("vp", "声纹注册", True),
    "VoicePrintGroupVerify": ("vp", "声纹比对", True),
    "VoicePrintVerify": ("vp", "声纹比对(1:1)", True),
    "VoicePrintGroupList": ("vp", "声纹分组查询", False),
    "VoicePrintCount": ("vp", "声纹数量查询", False),
    "VoicePrintDelete": ("vp", "声纹删除", False),
    "VoicePrintList": ("vp", "声纹列表查询", False),
}


def tc_api(action: str, payload: dict, timeout: int = 30) -> dict:
    """调用腾讯云 API 3.0，成功失败都记一条 AI 流水。"""
    kind, label, billed = TC_ACTION_META.get(action, ("vp", action, False))
    t0 = time.time()
    try:
        out = _tc_api_raw(action, payload, timeout)
    except Exception as e:
        log_ai_call(kind, label, provider="tencent", model="VPR", ok=False,
                    ms=(time.time() - t0) * 1000, detail=str(e))
        raise
    log_ai_call(kind, label, provider="tencent", model="VPR", ok=True,
                ms=(time.time() - t0) * 1000,
                amount=1 if billed else 0, unit="call" if billed else "",
                cost=None if billed else 0.0)
    return out


def _tc_api_raw(action: str, payload: dict, timeout: int = 30) -> dict:
    """调用腾讯云 API 3.0（TC3-HMAC-SHA256），返回 Response 体。"""
    sid, skey = _api_creds()
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    ctype = "application/json; charset=utf-8"
    ts = int(time.time())
    date = time.strftime("%Y-%m-%d", time.gmtime(ts))
    scope = f"{date}/{TC_API_SERVICE}/tc3_request"
    canonical = (
        f"POST\n/\n\ncontent-type:{ctype}\nhost:{TC_API_HOST}\n\n"
        f"content-type;host\n{_sha256_hex(body)}"
    )
    to_sign = f"TC3-HMAC-SHA256\n{ts}\n{scope}\n{_sha256_hex(canonical.encode())}"
    k_date = hmac.new(("TC3" + skey).encode(), date.encode(), hashlib.sha256).digest()
    k_service = hmac.new(k_date, TC_API_SERVICE.encode(), hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b"tc3_request", hashlib.sha256).digest()
    sig = hmac.new(k_signing, to_sign.encode(), hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": ctype,
        "Host": TC_API_HOST,
        "Authorization": (f"TC3-HMAC-SHA256 Credential={sid}/{scope}, "
                          f"SignedHeaders=content-type;host, Signature={sig}"),
        "X-TC-Action": action,
        "X-TC-Version": TC_API_VERSION,
        "X-TC-Timestamp": str(ts),
        "X-TC-Region": "ap-guangzhou",
    }
    req = Request(f"https://{TC_API_HOST}", data=body, method="POST", headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"网络不可达: {e.reason}") from e
    out = data.get("Response") or {}
    err = out.get("Error")
    if err:
        raise RuntimeError(f"{err.get('Code')}: {err.get('Message')}")
    return out


# ---------------- 实时语音识别（WebSocket 直连）----------------

RT_HOST = "asr.cloud-rtc.com"

# 实时识别来源按「会议」记一笔：票据签发时写入，录音结束记账时读出来。
# 这样录到一半去后台改了来源，也不会把这场会记成错的通道；
# 进程重启字典会丢，那就退回读当前配置。
_RT_PROVIDER_BY_MEETING: dict[str, str] = {}
_RT_PROVIDER_LOCK = threading.Lock()


def remember_rt_provider(meeting_id: str, mode: str) -> None:
    if not meeting_id:
        return
    real = ("local" if mode == "local" else ("qwen" if mode == "qwen"
            else ("workbuddy" if mode == "workbuddy" else "tencent")))
    with _RT_PROVIDER_LOCK:
        _RT_PROVIDER_BY_MEETING[meeting_id] = real
        if len(_RT_PROVIDER_BY_MEETING) > 500:
            for k in list(_RT_PROVIDER_BY_MEETING)[:200]:
                _RT_PROVIDER_BY_MEETING.pop(k, None)


def take_rt_provider(meeting_id: str) -> str:
    """取这场会用过的实时识别来源，取完即弃；没有记录就看当前配置。"""
    with _RT_PROVIDER_LOCK:
        hit = _RT_PROVIDER_BY_MEETING.pop(meeting_id, "")
    return hit or asr_provider("rt")


def had_rt_session(meeting_id: str) -> bool:
    """这场会是否签发过实时识别票据（= 真的开过一次实时会话）。

    1.11.3 起分片识别不再写 `live_text`，所以不能再用「有没有上屏文字」判断
    实时识别有没有发生 —— 那会把整场都在实时识别、却因为文字只在前端内存里
    而漏记一笔。改成看票据记录：签过票据 = 开过会话，才按会议时长计费。
    """
    if not meeting_id:
        return False
    with _RT_PROVIDER_LOCK:
        return meeting_id in _RT_PROVIDER_BY_MEETING


def gen_rt_ticket(uid: str = "") -> dict:
    """签发实时识别的连接参数。

    1.11.0 起有两种来源：
      - tencent：浏览器直连腾讯云 v3（URL + 首帧鉴权）
      - local：浏览器把 PCM 分片 POST 回本应用，后端转发给 asr-lab 容器

    uid 为申请该票据的用户；经本应用转发的通道（local / qwen / workbuddy）
    会把 sid 与这个用户绑定，后续推流只接受同一用户。
    """
    if not rt_enabled():
        raise RuntimeError("实时识别已在「设置」里关闭")
    if asr_provider("rt") == "local":
        h = local_asr_health()
        if not h.get("ok"):
            raise RuntimeError(f"连不上本地识别服务（{local_asr_base()}）：{h.get('error') or '未响应'}")
        sid = uuid.uuid4().hex
        bind_live_sid(sid, uid)
        log_ai_call("asr", "实时识别建连", provider="local",
                    model=local_asr_model(), amount=0, unit="session",
                    cost=0.0, detail="本地分片推流")
        return {
            "mode": "local",
            "url": "api/asr/live",
            "sid": sid,
            "model": local_asr_model(),
            "engine": "sherpa-onnx",
        }
    if asr_provider("rt") == "qwen":
        if not qwen_api_key():
            raise RuntimeError("未配置 Qwen API Key")
        sid = uuid.uuid4().hex
        bind_live_sid(sid, uid)
        log_ai_call("asr", "实时识别建连", provider="qwen",
                    model=qwen_model("rt"), amount=0, unit="session",
                    cost=0.0, detail="Qwen 实时识别（服务端代理 WebSocket）")
        return {
            "mode": "qwen",
            "url": "api/asr/live",
            "sid": sid,
            "model": qwen_model("rt"),
            "engine": "qwen-audio-3.1",
        }
    if asr_provider("rt") == "workbuddy":
        if not wb_llm_token():
            raise RuntimeError("未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）")
        sid = uuid.uuid4().hex
        d = wb_asr_http("POST", f"/api/v1/asr/live/start?sid={sid}", raw=b"", timeout=20)
        if not isinstance(d, dict) or not d.get("ok"):
            msg = (d or {}).get("error") if isinstance(d, dict) else ""
            raise RuntimeError("WorkBuddy 实时识别建连失败：" + str(msg or "中继未返回就绪"))
        model = str(d.get("model") or "cloud-asr-3")
        with _WB_LIVE_LOCK:
            _WB_LIVE_SIDS.add(sid)
            if len(_WB_LIVE_SIDS) > 500:
                _WB_LIVE_SIDS.clear()
        bind_live_sid(sid, uid)
        log_ai_call("asr", "实时识别建连", provider="workbuddy",
                    model=model, amount=0, unit="session",
                    cost=0.0, detail="WorkBuddy 云端实时识别（容器中继代理 WebSocket）")
        return {
            "mode": "workbuddy",
            "url": "api/asr/live",
            "sid": sid,
            "model": model,
            "engine": "workbuddy-asr",
        }

    appid = (CFG.get("TC_SDKAPPID") or "").strip()
    secret = (CFG.get("TC_SECRETKEY") or "").strip()
    if not appid or not secret:
        raise RuntimeError("未配置 SDKAppID / SecretKey")

    voice_id = str(uuid.uuid4())
    # 票据有效期：一场会议足够即可。过期后前端会在下次开录时重新申请。
    ticket_ttl = int(os.environ.get("RT_TICKET_TTL", str(4 * 3600)))
    params = {
        "engine_model_type": CFG.get("TC_RT_ENGINE", "bigmodel"),
        "language": CFG.get("TC_LANGUAGE", "zh"),
        "voice_format": 1,          # PCM 16bit 单声道 16k
        "needvad": 1,
    }
    if not CFG.get("TC_LANGUAGE"):
        params.pop("language")
    # 实时识别是一次独立会话（按时长计费），时长在录音结束时才知道，这里先记一次建连
    log_ai_call("asr", "实时识别建连", provider="tencent",
                model=params["engine_model_type"], amount=0, unit="session",
                cost=0.0, detail="票据签发（时长在录音结束时计量）")
    return {
        "mode": "tencent",
        "url": f"wss://{RT_HOST}/asr/v3?voice_id={voice_id}",
        "voice_id": voice_id,
        # 前端建连后必须先发这一帧文本，再开始推音频
        "start": {
            "type": "start",
            "auth": {"sdkappid": appid,
                     "usersig": gen_usersig(appid, secret, voice_id, expire=ticket_ttl)},
            "params": params,
        },
        "engine": params["engine_model_type"],
        "expires_in": ticket_ttl,
    }


# ---------------- 声纹（跨会议自动认人）----------------

def _group_hash(seed: str, prefix: str, width: int = 20) -> str:
    n = int.from_bytes(hashlib.sha1(seed.encode()).digest()[:8], "big")
    letters = "abcdefghijklmnopqrstuvwxyz"
    out = []
    while n:
        n, r = divmod(n, 26)
        out.append(letters[r])
    return prefix + ("".join(out) or "a")[:width]


def group_id_for(project: str) -> str:
    """把项目名映射成合法的 GroupId（只允许大小写字母 + 下划线）。

    1.5.0 起声纹不再按项目分组，这个函数只用来读历史项目组（迁移/兜底）。
    """
    project = (project or "").strip()
    if not project:
        return "g_default"
    return _group_hash(project, "g_")


def group_id_for_user(uid: str) -> str:
    """每个登录账号一个声纹组：同一个人换项目、换设备都是同一份声纹。"""
    uid = (uid or "").strip()
    if not uid:
        return "g_local"
    return _group_hash(uid, "u_")


def speaker_spans(segments: list, spk: int, min_sec: float = 3.0) -> list[tuple[float, float]]:
    """把某个说话人的发言合并成连续区间，按长度降序返回。"""
    spans: list[list[float]] = []
    for s in segments:
        if s.get("spk") != spk or s.get("start") is None or s.get("end") is None:
            continue
        if spans and s["start"] - spans[-1][1] <= 1.2:
            spans[-1][1] = max(spans[-1][1], s["end"])
        else:
            spans.append([s["start"], s["end"]])
    good = [(a, b) for a, b in spans if b - a >= min_sec]
    good.sort(key=lambda x: x[1] - x[0], reverse=True)
    return good


def cut_wav(src: Path, start: float, dur: float, out: Path, max_sec: float = 20.0) -> bool:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False
    dur = min(max(dur, 1.0), max_sec)
    r = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
         "-i", str(src), "-ac", "1", "-ar", "16000", "-acodec", "pcm_s16le",
         "-f", "wav", str(out)],
        capture_output=True,
    )
    return r.returncode == 0 and out.exists() and out.stat().st_size > 32000


def voiceprint_enroll(group: str, name: str, wav: Path) -> tuple[str, bytes | None]:
    """把一段音频注册进声纹库，返回 (VoicePrintId, 本地向量或 None)。

    腾讯模式返回云端给的 VoicePrintId；本地模式生成 lvp_ 前缀的本地 ID，
    向量随行存进 voiceprints.embedding，不调腾讯云。
    """
    if vp_provider() == "local":
        t0 = time.time()
        try:
            emb = local_sv_embed(wav)
        except Exception as e:  # noqa: BLE001
            log_ai_call("vp", "声纹注册", provider="local", model=vp_local_model(),
                        ok=False, ms=(time.time() - t0) * 1000, amount=1, unit="call",
                        cost=0.0, detail=str(e))
            raise
        log_ai_call("vp", "声纹注册", provider="local", model=vp_local_model(),
                    ok=True, ms=(time.time() - t0) * 1000, amount=1, unit="call",
                    cost=0.0, detail="本地声纹入库")
        return "lvp_" + uuid.uuid4().hex[:16], emb
    data = base64.b64encode(wav.read_bytes()).decode()
    if len(data) > 2 * 1024 * 1024:
        raise RuntimeError("注册音频超过 2MB，换一段更短的")
    resp = tc_api("VoicePrintEnroll", {
        "VoiceFormat": 1, "SampleRate": 16000, "Data": data,
        "SpeakerNick": name[:32], "GroupId": group,
    })
    return str((resp.get("Data") or {}).get("VoicePrintId") or ""), None


_VP_STATE = {"ts": 0.0, "checked": False, "running": False, "ok": None, "error": ""}

# 探针会真的一次 VoicePrintGroupVerify（约 ¥0.004/次），而进程每次重启都要探一次的话
# 就成了白花钱。成功结果落库复用 7 天，失败只记 10 分钟（怕把一次抖动记成长期不可用）。
_VP_PROBE_KV = "vp_probe"
_VP_OK_TTL = 7 * 86400


def _vp_probe_load() -> dict:
    try:
        raw = kv_get(_VP_PROBE_KV, "")
        d = json.loads(raw) if raw else {}
        return {"ok": bool(d.get("ok")), "ts": float(d.get("ts") or 0),
                "error": str(d.get("error") or "")}
    except Exception:  # noqa: BLE001
        return {"ok": False, "ts": 0.0, "error": ""}


def _vp_probe_save(st: dict) -> None:
    try:
        kv_set(_VP_PROBE_KV, json.dumps({
            "ok": bool(st.get("ok")), "ts": int(st.get("ts") or 0),
            "error": str(st.get("error") or "")[:200]}, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def vp_health(force: bool = False, ttl: int = 600) -> dict:
    """探测声纹「比对」接口是否真的可用。

    注册/查询接口开通不代表比对接口开通，很多账号会卡在这里，所以单独探一次。
    探针用 1 秒静音 wav，只关心接口给不给过，不关心比对结果。
    结果先落库：成功的 7 天内不再重复探测，失败的 10 分钟后允许重探。
    """
    now = time.time()
    if vp_provider() == "local":
        # 本地声纹：只探 speech-lab 有没有这个模型，不花钱、不用落库
        h = local_sv_health(force=force)
        return {"ts": now if h.get("ok") else 0.0, "checked": True, "running": False,
                "ok": bool(h.get("ok")), "error": h.get("error") or ""}
    if not force and _VP_STATE["checked"] and now - _VP_STATE["ts"] < ttl:
        return dict(_VP_STATE)
    if not force:
        disk = _vp_probe_load()
        alive = _VP_OK_TTL if disk["ok"] else ttl
        if disk["ts"] and now - disk["ts"] < alive:
            _VP_STATE.update(ts=disk["ts"], checked=True, running=False,
                             ok=disk["ok"], error=disk["error"])
            return dict(_VP_STATE)
    try:
        _api_creds()
    except RuntimeError as e:
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
        _vp_probe_save(_VP_STATE)
        return dict(_VP_STATE)

    groups: list[str] = []
    probe_bind = ai_bind("", "", "声纹服务探测").push()
    try:
        resp = tc_api("VoicePrintGroupList", {})
        groups = [str(g) for g in ((resp.get("Data") or {}).get("GroupIds") or [])]
    except Exception as e:  # noqa: BLE001
        probe_bind.pop()
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
        _vp_probe_save(_VP_STATE)
        return dict(_VP_STATE)

    try:
        import io
        import wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)
        tc_api("VoicePrintGroupVerify", {
            "VoiceFormat": 1, "SampleRate": 16000,
            "Data": base64.b64encode(buf.getvalue()).decode(),
            "GroupId": groups[0] if groups else group_id_for(""), "TopN": 1,
        })
        _VP_STATE.update(ts=now, checked=True, ok=True, error="")
    except Exception as e:  # noqa: BLE001
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
    finally:
        probe_bind.pop()
    _vp_probe_save(_VP_STATE)
    return dict(_VP_STATE)


def vp_health_async() -> dict:
    """非阻塞版：没探过就后台探一次，本次先返回当前已知状态。"""
    st = _VP_STATE
    if st["checked"] or st["running"]:
        return dict(st)
    st["running"] = True

    def _run() -> None:
        try:
            vp_health(force=True)
        except Exception:  # noqa: BLE001
            pass
        finally:
            st["running"] = False

    threading.Thread(target=_run, daemon=True).start()
    return dict(st)


def vp_groups_for_owner(owner_uid: str) -> list[str]:
    """检索用的组顺序：先本账号的组，再补这个账号名下还留在旧项目组里的声纹。

    1.5.0 之前声纹按项目分组，迁移没跑完或重新注册失败时，旧组里还有这个人的声纹，
    留着兜底；正常情况下只有一组，声纹比对调用从「最多 5 组」降到 1 组。
    """
    primary = group_id_for_user(owner_uid)
    groups: list[str] = [primary]
    try:
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT group_id FROM voiceprints WHERE owner_uid=? AND group_id<>''"
                " AND group_id<>? ORDER BY updated_at DESC LIMIT 2", (owner_uid or "", primary)
            ).fetchall()
        for r in rows:
            g = str(r["group_id"] or "").strip()
            if g and g not in groups:
                groups.append(g)
    except Exception as e:  # noqa: BLE001
        print(f"[voiceprint] legacy group lookup failed: {e}", flush=True)
    return groups[:3]


def voiceprint_identify(group: str, wav: Path,
                        owner_uid: str = "") -> tuple[str, float, str]:
    """组内 1:N 检索，返回得分最高的 (SpeakerNick, Score, VoicePrintId)；没结果给 ("", 0, "")。

    带上 VoicePrintId 是为了回答「这次是拿哪一份模版认出来的」——声纹库的模版行要显示
    「最后会议 + 当时相似度」，会议追溯也要按模版精确列出用过它的会议。
    owner_uid 非空时严格限定只比对这个人自己名下的声纹（旧项目组里可能混着别人的模版）。
    """
    if vp_provider() == "local":
        t0 = time.time()
        q = _emb_floats(local_sv_embed(wav))
        with db_connect() as conn:
            if owner_uid:
                rows = conn.execute(
                    "SELECT name, voiceprint_id, embedding FROM voiceprints"
                    " WHERE group_id=? AND provider='local' AND owner_uid=?"
                    "   AND embedding IS NOT NULL AND length(embedding)>0",
                    (group, owner_uid)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT name, voiceprint_id, embedding FROM voiceprints"
                    " WHERE group_id=? AND provider='local'"
                    "   AND embedding IS NOT NULL AND length(embedding)>0",
                    (group,)).fetchall()
        best_name, best_score, best_vpid = "", 0.0, ""
        for r in rows:
            v = _emb_floats(r["embedding"])
            if len(v) != len(q):
                continue
            score = round(_cosine(q, v) * 100.0, 1)
            if score > best_score:
                best_name = str(r["name"] or "")
                best_vpid = str(r["voiceprint_id"] or "")
                best_score = score
        log_ai_call("vp", "声纹比对", provider="local", model=vp_local_model(),
                    ok=True, ms=(time.time() - t0) * 1000, amount=1, unit="call",
                    cost=0.0, detail=f"1:N 候选 {len(rows)} 条")
        return best_name, best_score, best_vpid
    data = base64.b64encode(wav.read_bytes()).decode()
    if len(data) > 2 * 1024 * 1024:
        return "", 0.0, ""
    resp = tc_api("VoicePrintGroupVerify", {
        "VoiceFormat": 1, "SampleRate": 16000, "Data": data,
        "GroupId": group, "TopN": 5,
    })
    tops = ((resp.get("Data") or {}).get("VerifyTops")) or []
    allowed: set[str] = set()
    if owner_uid:
        # 腾讯云端检索只认组，旧组里可能混有别人名下的声纹：按本地台账再过滤一次
        with db_connect() as conn:
            allowed = {str(r["voiceprint_id"] or "") for r in conn.execute(
                "SELECT voiceprint_id FROM voiceprints"
                " WHERE owner_uid=? AND provider='tencent' AND voiceprint_id<>''",
                (owner_uid,)).fetchall()}
    best_name, best_score, best_vpid = "", 0.0, ""
    for t in tops:
        try:
            score = float(t.get("Score") or 0)
        except (TypeError, ValueError):
            continue
        vpid = str(t.get("VoicePrintId") or "")
        if owner_uid and vpid not in allowed:
            continue
        if score > best_score:
            best_name = str(t.get("SpeakerId") or "")
            best_vpid = vpid
            best_score = score
    return best_name, best_score, best_vpid


def auto_identify_speakers(meeting_id: str, audio_path: Path, owner_uid: str,
                           transcript: str) -> tuple[dict, dict]:
    """对新会议里的每个 spk 做 1:N 声纹检索，命中就自动写名字。

    检索范围是会议归属人自己的声纹组（1.5.0 起按登录用户存，不再按项目）。
    返回 (found, debug)。debug 里带组信息、每个说话人的最高分和错误原因，
    这样界面上能说清「为什么没认出来」，而不是静默失败。
    """
    provider = vp_provider()
    debug: dict = {"provider": provider, "group": group_id_for_user(owner_uid),
                   "pool": 0, "calls": 0, "scores": {}, "error": ""}
    if provider == "local":
        h = local_sv_health()
        if not h.get("ok"):
            debug["error"] = h.get("error") or "本地声纹服务不可用"
            return {}, debug
    else:
        try:
            _api_creds()
        except RuntimeError as e:
            debug["error"] = str(e)
            return {}, debug
    segments = parse_transcript_lines(transcript)
    spks = sorted({s["spk"] for s in segments if s.get("spk") is not None})
    if not spks:
        return {}, debug

    threshold = vp_threshold()
    vp_bind = ai_bind(meeting_id).push()
    groups = ([group_id_for_user(owner_uid)] if provider == "local"
              else vp_groups_for_owner(owner_uid))
    debug["pool"] = len(groups)
    tmp_dir = UPLOAD_DIR / f"{meeting_id}_vp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    found: dict[str, dict] = {}
    try:
        for spk in spks:
            spans = speaker_spans(segments, spk)
            if not spans:
                continue
            best_name, best_score, best_vpid = "", 0.0, ""
            stop = False
            # 最多试 3 段区间：某段基本没人声（NoHumanVoice）时换更长的段再试
            for start, end in spans[:3]:
                wav = tmp_dir / f"spk{spk}.wav"
                if not cut_wav(audio_path, start, end - start, wav):
                    continue
                retry_span = False
                for gid in groups:
                    try:
                        name, score, vpid = voiceprint_identify(gid, wav, owner_uid)
                    except Exception as e:  # noqa: BLE001
                        err = str(e)
                        debug["calls"] = debug.get("calls", 0) + 1
                        if provider == "local":
                            # 本地没有腾讯那套错误码：连不上/模型异常就记下来换下一段
                            if not debug["error"]:
                                debug["error"] = err
                            retry_span = True
                            print(f"[voiceprint] local spk{spk}: {err}", flush=True)
                            continue
                        # 分组里没有有效声纹：正常情况，换下一个组
                        if "NotExistentVoicePrintGroup" in err:
                            continue
                        # 切片没人声/超长：换一段区间再试
                        if "NoHumanVoice" in err or "ErrorVoicedataTooLong" in err:
                            retry_span = True
                            continue
                        # 欠费、未开通属于账号级硬错误，换组换切片都没用
                        if any(t in err for t in ("UserNotRegistered", "unopened",
                                                  "HasNoFreeAmount", "no free amount")):
                            stop = True
                        if not debug["error"]:
                            debug["error"] = err
                            print(f"[voiceprint] spk{spk} {gid}: {err}", flush=True)
                        if stop:
                            break
                        continue
                    debug["calls"] = debug.get("calls", 0) + 1
                    if score > best_score:
                        best_name, best_score, best_vpid = name, score, vpid
                    if best_score >= threshold and best_name:
                        break
                if stop or (best_score >= threshold and best_name) or not retry_span:
                    break
            if stop:
                break
            if best_score > 0:
                debug["scores"][str(spk)] = {"name": best_name,
                                             "score": round(best_score, 1)}
            if best_name and best_score >= threshold:
                found[str(spk)] = {"name": best_name, "score": round(best_score, 1),
                                   "vp": best_vpid}
    finally:
        for p in tmp_dir.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass
        vp_bind.pop()
    return found, debug


MAX_VP_TEMPLATES = int(os.environ.get("VP_MAX_TEMPLATES", "3"))
VP_GROUP_CAP = 20          # 腾讯云硬限制：一个 group 最多 20 个说话人 ID


def vp_group_used(group: str) -> int:
    """这个组已经占了多少个云端说话人 ID（22 个额度，含所有模版）。本地库不限额。"""
    with db_connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c FROM voiceprints WHERE group_id=? AND voiceprint_id<>''"
            " AND provider='tencent'", (group,)).fetchone()
    return int((row["c"] if row else 0) or 0)


def vp_template_count(owner_uid: str, name: str) -> int:
    """同一个人在当前声纹库里的模版数（腾讯/本地分开算，切换来源不互相占名额）。"""
    with db_connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c FROM voiceprints WHERE owner_uid=? AND name=?"
            " AND voiceprint_id<>'' AND provider=?", (owner_uid, name, vp_provider())).fetchone()
    return int((row["c"] if row else 0) or 0)


def vp_name_taken(owner_uid: str, name: str) -> bool:
    """当前声纹库里是否已经有这个名字（含只有姓名、没注册成功的占位行）。"""
    if not name:
        return False
    with db_connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=? AND provider=? LIMIT 1",
            (owner_uid, name, vp_provider())).fetchone()
    return row is not None


def vp_known_names(owner_uid: str, limit: int = 120) -> list[str]:
    """声纹库里该账号登记过的所有姓名（含只有姓名的预设、腾讯/本地两库合并去重）。

    1.16.0 起生成纪要时把这些姓名写进提示词，供模型纠正同音/近音的人名转写。
    只用于「参考」，不会替代 speaker_map，也不会因此把没出现的人写进纪要。
    """
    uid = str(owner_uid or "").strip()
    if not uid:
        return []
    try:
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT name, MAX(updated_at) AS u FROM voiceprints"
                " WHERE owner_uid=? AND TRIM(name)<>'' GROUP BY name"
                " ORDER BY u DESC LIMIT ?", (uid, int(limit))).fetchall()
    except Exception as e:  # noqa: BLE001
        print(f"[voiceprint] known names query failed: {e}", flush=True)
        return []
    out: list[str] = []
    seen: set[str] = set()
    for r in rows:
        n = str(r["name"] or "").strip()
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def with_vp_name_hint(sys_prompt: str, owner_uid: str) -> str:
    """把声纹库姓名作为「纠错参考」追加到纪要提示词后面；库里没有姓名时原样返回。"""
    names = vp_known_names(owner_uid)
    if not names:
        return sys_prompt
    return (
        sys_prompt
        + "\n\n【声纹库姓名参考】本账号声纹库里登记过的姓名有：" + "、".join(names) + "。"
        "这些是真实参会人可能使用的姓名，仅作转写纠错参考："
        "逐字稿中出现读音相近、字形相近的称呼，或人名疑似被识别错时，优先按上面的姓名书写；"
        "但只有原文确实提到该人、或上下文明确指向该人时才使用，"
        "不要把没有出现的姓名写进纪要，也不要臆测谁是谁。"
    )


def record_vp_matches(meeting_id: str, owner_uid: str, found: dict) -> int:
    """把这次自动认人的结果落成流水：哪场会、哪个说话人、命中哪份模版、多少分。

    只记自动命中的（有相似度才有意义）。重复识别时先清掉这场会的旧记录，
    避免「重新识别声纹」点两次就多出一堆重复行。
    """
    rows = []
    now = int(time.time())
    for spk, info in (found or {}).items():
        name = str(info.get("name") or "").strip()
        if not name:
            continue
        rows.append((owner_uid or "", meeting_id, str(spk), name,
                     str(info.get("vp") or ""), float(info.get("score") or 0), now))
    with db_connect() as conn:
        conn.execute("DELETE FROM vp_matches WHERE meeting_id=?", (meeting_id,))
        if rows:
            conn.executemany(
                "INSERT INTO vp_matches"
                " (owner_uid, meeting_id, spk, name, voiceprint_id, score, ts)"
                " VALUES (?,?,?,?,?,?,?)", rows)
    return len(rows)


def template_last_meetings(limit: int = 5000) -> dict[str, dict]:
    """每份模版（voiceprint_id）最近一次被自动命中：{vpid: {meeting_id,title,score,ts}}。"""
    out: dict[str, dict] = {}
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT vm.voiceprint_id, vm.meeting_id, vm.score, vm.ts,"
            " COALESCE(NULLIF(m.title,''),'') AS title"
            " FROM vp_matches vm JOIN meetings m ON m.id=vm.meeting_id"
            " WHERE vm.voiceprint_id<>'' ORDER BY vm.ts DESC, vm.id DESC LIMIT ?",
            (limit,)).fetchall()
    for r in rows:
        vpid = str(r["voiceprint_id"] or "")
        if vpid and vpid not in out:
            out[vpid] = {
                "meeting_id": str(r["meeting_id"] or ""),
                "title": str(r["title"] or ""),
                "score": round(float(r["score"] or 0), 1),
                "ts": int(r["ts"] or 0),
            }
    return out


def speaker_usage() -> dict[tuple, dict]:
    """每个 (账号, 姓名) 的引用情况：多少场会议用到、最后一次是什么时候、那场会属于哪个项目。

    直接扫会议表的 speaker_map，比 SQL LIKE 准：不会把「李」算进「李四」。
    会议按 created_at 倒序扫，所以第一次遇到某个人时的那一行就是「最后一次使用」——
    「最后项目」要的是「最近一次拿他开会时的项目」，不是「最后注册模版时的项目」，
    这两个值在自动命中（不注册新模版）或没音频无法注册时会差很远。
    """
    out: dict[tuple, dict] = {}
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT id, owner_uid, project, created_at, title, speaker_map FROM meetings"
            " WHERE speaker_map<>'' ORDER BY created_at DESC LIMIT 5000").fetchall()
    for r in rows:
        try:
            smap = json.loads(r["speaker_map"] or "{}") or {}
        except Exception:  # noqa: BLE001
            continue
        seen = set()
        for v in smap.values():
            n = str(v).strip()
            if not n or n in seen:
                continue
            seen.add(n)
            k = (r["owner_uid"] or "", n)
            cur = out.get(k)
            if cur is None:
                out[k] = {
                    "meetings": 1,
                    "last_at": int(r["created_at"] or 0),
                    "last_project": str(r["project"] or "").strip(),
                    # 「最后会议」：最近一次在会议里用到他的那一场（标题可能为空）
                    "last_meeting_id": str(r["id"] or ""),
                    "last_title": str(r["title"] or ""),
                }
            else:
                cur["meetings"] += 1
    return out


def speaker_use_counts() -> dict[tuple, int]:
    """老接口：只要「用了多少场会议」这个数。"""
    return {k: v["meetings"] for k, v in speaker_usage().items()}


def voiceprint_delete(group: str, voiceprint_id: str) -> None:
    """从云端删掉一份模版。删不掉就抛异常，调用方决定要不要继续。
    """
    if not voiceprint_id:
        return
    tc_api("VoicePrintDelete", {"GroupId": group, "VoicePrintId": voiceprint_id})


def enroll_meeting_speakers(meeting_id: str, audio_path: Path, owner_uid: str, project: str,
                            speaker_map: dict, transcript: str,
                            modes: dict | None = None) -> dict:
    """把这次人工命名 / 从声纹库选择的说话人音频注册进「这个账号」的声纹库。

    1.9.0 起入库只有两个入口，都由前端在保存时声明（modes: {spk: "new"|"pick"}）：
      · new  —— 给「新面孔」起了一个新名字：库里没有这个名字就建新分组并写入第一份模版；
                已经有同名（含只登记了姓名、没注册成功的占位行）就按已有的人处理，追加模版，
                绝不再产生第二个同名分组；
      · pick —— 从声纹库下拉里选了已有的人：给那个分组追加一份模版。
    自动命中的人一律不入库（都能认出来了，再加一份只是白占一个云端 ID 名额）。

    三条护栏不变：
      · 同一场会议同一个人只加一次（重复点保存不会重复计费）；
      · 腾讯云模式每人最多 MAX_VP_TEMPLATES 份，超了不再注册（原有模版照常参与比对）；
        本地库不设份数上限（向量只占数据库空间，不占云端名额），同一场会议只入一次，其余场景可一直追加；
      · 腾讯云一个 group 最多 20 个说话人 ID，满了跳过并提示去后台清理。
    返回 {"ok": 新增模版数, "skip": 跳过数, "full": 是否撞到容量上限, "last": 最后一条说明}。
    """
    out = {"ok": 0, "skip": 0, "full": False, "last": ""}
    provider = vp_provider()
    if provider == "local":
        h = local_sv_health()
        if not h.get("ok"):
            out["last"] = h.get("error") or "本地声纹服务不可用"
            return out
    else:
        try:
            _api_creds()
        except RuntimeError as e:
            out["last"] = str(e)
            return out
    segments = parse_transcript_lines(transcript)
    group = group_id_for_user(owner_uid)
    tmp_dir = UPLOAD_DIR / f"{meeting_id}_enroll"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    enroll_bind = ai_bind(meeting_id).push()
    try:
        for spk, name in speaker_map.items():
            name = str(name).strip()
            if not name:
                continue
            try:
                spk_i = int(spk)
            except (TypeError, ValueError):
                continue
            spans = speaker_spans(segments, spk_i)
            if not spans:
                out["skip"] += 1
                out["last"] = (f"说话人{spk_i + 1}（{name}）在这份逐字稿里没有可用片段，"
                               "没切到音频就无法注册")
                print(f"[voiceprint] {name!r} spk={spk_i} 无可用片段，跳过", flush=True)
                continue

            # 这场会议这个人已经加过模版：直接跳过（保存两次不会重复注册）
            with db_connect() as conn:
                dup = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints"
                    " WHERE owner_uid=? AND name=? AND meeting_id=? AND voiceprint_id<>''"
                    " AND provider=?", (owner_uid, name, meeting_id, provider)).fetchone()
            if dup and dup["c"]:
                out["skip"] += 1
                if not out["last"]:
                    out["last"] = f"「{name}」这场会议的声音已经入过库，没有重复注册"
                continue
            mode = str((modes or {}).get(str(spk)) or "new").strip().lower()
            if mode == "pick" and not vp_name_taken(owner_uid, name):
                # 下拉选的人被别处删掉了：这时候再建组等于把模型名字写错，直接说清楚
                out["skip"] += 1
                out["last"] = (f"声纹库里已经找不到「{name}」（可能刚被删除），"
                               "这次没有入库；要新建请在名字框里重新输入")
                continue
            # 份数上限只针对腾讯云（每个说话人 ID 都占云端 20 个名额之一）；
            # 本地库向量存在自己库里，不设上限，想追加多少份都行。
            if provider == "tencent" and vp_template_count(owner_uid, name) >= MAX_VP_TEMPLATES:
                out["skip"] += 1
                out["last"] = (f"「{name}」已有 {MAX_VP_TEMPLATES} 份模版，"
                               "本次不再追加（后台声纹库可删掉旧模版）")
                print(f"[voiceprint] {name!r} 模版已满 {MAX_VP_TEMPLATES}", flush=True)
                continue
            if provider == "tencent" and vp_group_used(group) >= VP_GROUP_CAP:
                out["full"] = True
                out["skip"] += 1
                out["last"] = (f"云端分组已满（{VP_GROUP_CAP} 个说话人 ID），"
                               "请在后台「声纹库」删掉不用的模版后再命名")
                print(f"[voiceprint] group {group} 已达 {VP_GROUP_CAP} 上限", flush=True)
                continue

            wav = tmp_dir / f"spk{spk_i}.wav"
            picked = None
            for start, end in spans[:3]:
                if cut_wav(audio_path, start, end - start, wav):
                    picked = (start, end)
                    break
            if not picked:
                out["skip"] += 1
                out["last"] = (f"「{name}」的声音切不出来（录音缺失、损坏，或这段说话太短），"
                               "本次没有入库")
                print(f"[voiceprint] {name!r} cut_wav 失败，跳过", flush=True)
                continue
            sec = round(min(picked[1] - picked[0], 20.0), 1)
            try:
                vpid, emb = voiceprint_enroll(group, name, wav)
                out["ok"] += 1
                now_ts = int(time.time())
                with db_connect() as conn:
                    conn.execute(
                        "INSERT INTO voiceprints"
                        " (owner_uid, name, project, group_id, voiceprint_id,"
                        "  meeting_id, seconds, updated_at, enrolled_at, provider, embedding)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (owner_uid, name, project, group, vpid, meeting_id,
                         sec, now_ts, now_ts, provider, emb))
                print(f"[voiceprint] enrolled {name!r} +1 (共"
                      f"{vp_template_count(owner_uid, name)} 份) provider={provider}"
                      f" group={group} vpid={vpid}", flush=True)
            except Exception as e:  # noqa: BLE001
                out["last"] = str(e)
                print(f"[voiceprint] enroll {name} failed: {e}", flush=True)
    finally:
        enroll_bind.pop()
        for p in tmp_dir.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass
    return out


def backfill_record_durations() -> dict:
    """1.16.1 一次性修复：旧版录音记录时长来自前端计时（后台标签页会少算），
    按磁盘上实际音频重新探一次；只处理 source='record' 且有音频文件的记录。
    """
    if kv_get("duration_audio_backfill"):
        return {"done": True, "skipped": True}
    fixed = 0
    checked = 0
    with db_connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, audio_file, duration FROM meetings"
            " WHERE source='record' AND audio_file<>'' AND status<>'recording'")]
    for r in rows:
        path = UPLOAD_DIR / os.path.basename(r["audio_file"] or "")
        if not path.is_file() or path.stat().st_size == 0:
            continue
        checked += 1
        try:
            sec = audio_seconds(path)
        except Exception:  # noqa: BLE001
            continue
        if sec <= 0:
            continue
        real = int(sec + 0.5)
        if abs(real - int(r["duration"] or 0)) < 2:
            continue
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET duration=? WHERE id=?", (real, r["id"]))
        fixed += 1
        print(f"[duration] {r['id']} {r['duration']}s -> {real}s", flush=True)
    kv_set("duration_audio_backfill", str(int(time.time())))
    return {"done": True, "checked": checked, "fixed": fixed}


def migrate_voiceprint_owners(force: bool = False) -> dict:
    """1.5.0 一次性迁移：旧「按项目」的声纹登记 → 「按登录用户」的声纹库。

    旧 speakers 行没有归属人，用「同项目 + speaker_map 里出现这个名字」的会议推断；
    然后用那场会议的录音重新注册到该用户的组，成功后尽力删掉旧项目组里的那一份，
    避免同一个人留两份声纹。幂等：voiceprints 里已有该用户同名声纹的直接跳过。
    """
    if vp_provider() == "local":
        return {"done": True, "skipped": True, "error": "当前声纹来源是本地库，旧腾讯声纹无需迁移"}
    if not force and kv_get("vp_owner_migration"):
        return {"done": True, "skipped": True}
    with db_connect() as conn:
        legacy = [dict(r) for r in conn.execute(
            "SELECT project, name, voiceprint_id FROM speakers"
            " ORDER BY updated_at DESC LIMIT 50")]
    stats = {"total": len(legacy), "migrated": 0, "reused": 0, "failed": 0, "removed_old": 0}
    if not legacy:
        kv_set("vp_owner_migration", str(int(time.time())))
        stats["done"] = True
        return stats
    try:
        _api_creds()
    except RuntimeError:
        stats["error"] = "未配置腾讯云密钥，迁移跳过"
        return stats

    bind = ai_bind("", "", "声纹库迁移").push()
    try:
        for row in legacy:
            name = str(row["name"] or "").strip()
            project = str(row["project"] or "").strip()
            old_vpid = str(row["voiceprint_id"] or "").strip()
            if not name:
                continue
            with db_connect() as conn:
                cands = conn.execute(
                    "SELECT id, owner_uid, audio_file, speaker_map, transcript FROM meetings"
                    " WHERE project=? AND speaker_map LIKE ? AND audio_file<>''"
                    " ORDER BY created_at DESC LIMIT 8", (project, f"%{name}%")).fetchall()
            target = None
            for c in cands:
                if (UPLOAD_DIR / (c["audio_file"] or "")).is_file():
                    target = c
                    break
            if not target:
                stats["failed"] += 1
                print(f"[migrate] {name!r} 找不到可用录音，先保留仅登记", flush=True)
                continue
            owner_uid = target["owner_uid"] or ""
            group = group_id_for_user(owner_uid)
            with db_connect() as conn:
                exist = conn.execute(
                    "SELECT enrolled_at FROM voiceprints WHERE owner_uid=? AND name=?",
                    (owner_uid, name)).fetchone()
            if exist and exist["enrolled_at"] > 0:
                stats["reused"] += 1
                continue

            try:
                smap = json.loads(target["speaker_map"] or "{}") or {}
            except Exception:  # noqa: BLE001
                smap = {}
            audio_path = UPLOAD_DIR / (target["audio_file"] or "")
            segments = parse_transcript_lines(target["transcript"] or "")
            tmp_dir = UPLOAD_DIR / f"{target['id']}_migrate"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            vpid = ""
            try:
                for spk in [k for k, v in smap.items() if str(v).strip() == name]:
                    try:
                        spk_i = int(spk)
                    except (TypeError, ValueError):
                        continue
                    spans = speaker_spans(segments, spk_i)
                    if not spans:
                        continue
                    wav = tmp_dir / f"spk{spk_i}.wav"
                    for start, end in spans[:2]:
                        if cut_wav(audio_path, start, end - start, wav):
                            vpid, _ = voiceprint_enroll(group, name, wav)
                            break
                    if vpid:
                        break
            except Exception as e:  # noqa: BLE001
                print(f"[migrate] {name!r} 重新注册失败: {e}", flush=True)
            finally:
                for p in tmp_dir.glob("*"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                try:
                    tmp_dir.rmdir()
                except OSError:
                    pass
            if not vpid:
                stats["failed"] += 1
                print(f"[migrate] {name!r} 没能重新注册，保留旧记录兜底", flush=True)
                continue

            now = int(time.time())
            with db_connect() as conn:
                conn.execute(
                    "INSERT INTO voiceprints"
                    " (owner_uid, name, project, group_id, voiceprint_id, updated_at, enrolled_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (owner_uid, name, project, group, vpid, now, now))
            stats["migrated"] += 1
            print(f"[migrate] {name!r} -> owner={owner_uid!r} group={group} vpid={vpid}", flush=True)

            # 旧项目组里那份不删就是「同一个人两份声纹」，尽力删掉（失败不影响）
            if old_vpid:
                try:
                    tc_api("VoicePrintDelete", {"GroupId": group_id_for(project),
                                                "VoicePrintId": old_vpid})
                    stats["removed_old"] += 1
                except Exception as e:  # noqa: BLE001
                    print(f"[migrate] 旧声纹 {old_vpid} 未删除: {e}", flush=True)
        kv_set("vp_owner_migration", str(int(time.time())))
        stats["done"] = True
        return stats
    finally:
        bind.pop()


def apply_speaker_names(transcript: str, speaker_map: dict) -> str:
    """把逐字稿里的 spk:N 换成发言人称呼，编号口径与界面一致（spk:0 → 「说话人1」）。

    即便一个名字都还没登记，也要把裸编号换成「说话人N」：以前这里在 speaker_map
    为空时直接返回原文，模型拿到 spk:0 就照着提示词写成「说话人0」，
    而界面（逐字稿 / 说话人编辑）显示的是 spk+1，于是纪要 0~7、界面 1~8 对不上。
    """
    sm = speaker_map or {}

    def _name(num: str) -> str:
        return sm.get(str(num), f"说话人{int(num) + 1}")

    text = re.sub(r"spk:(\d+)", lambda m: "spk:" + _name(m.group(1)), transcript)
    if sm:
        # 「Speaker N」只在有人工/声纹命名时才替换，避免把原文里 1 起算的编号再 +1
        text = re.sub(r"Speaker\s+(\d+)", lambda m: _name(m.group(1)), text)
    return text


def regenerate_report(meeting_id: str) -> bool:
    """按库里当前的 speaker_map 重写纪要。

    说话人改名（手动补名字或声纹命中）后必须重跑，否则纪要里还是旧的「说话人1」。
    """
    with db_connect() as conn:
        row = conn.execute("SELECT transcript, speaker_map, owner_uid FROM meetings WHERE id=?",
                           (meeting_id,)).fetchone()
    if not row:
        return False
    transcript = (row["transcript"] or "").strip()
    if not transcript:
        return False
    try:
        sm = json.loads(row["speaker_map"] or "{}") or {}
    except Exception:
        sm = {}
    report = summarize_transcript(transcript, sm, action="重写纪要",
                                  owner_uid=str(row["owner_uid"] or ""))
    with db_connect() as conn:
        # AI 重写完就是「机器版」了，人工修改标记要清掉
        conn.execute("UPDATE meetings SET report=?, report_edited_at=0, status='done',"
                     " error='' WHERE id=?", (report, meeting_id))
    return True


def regenerate_report_async(meeting_id: str) -> None:
    """后台重写纪要，不阻塞请求。"""
    def _run() -> None:
        with ai_bind(meeting_id):
            try:
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='summarizing', error='' WHERE id=?",
                                 (meeting_id,))
                regenerate_report(meeting_id)
            except Exception as e:  # noqa: BLE001
                print(f"[report] regenerate {meeting_id} failed: {e}", flush=True)
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='done', error=? WHERE id=?",
                                 (str(e)[:300], meeting_id))

    threading.Thread(target=_run, daemon=True).start()


# ---------------- 云端调用 ----------------

def http_json(url: str, body: dict, timeout: int = 120, headers: dict | None = None) -> dict:
    data = json.dumps(body).encode()
    req = Request(url, data=data, method="POST",
                  headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"网络不可达: {e.reason}") from e


def _run_asr_task(params: dict) -> str:
    sdkappid = CFG.get("TC_SDKAPPID", "")
    secret = CFG.get("TC_SECRETKEY", "")
    host = CFG.get("TC_ASR_HOST", "asr.cloud-rtc.com")
    if not sdkappid or not secret:
        raise RuntimeError("未配置腾讯云 SDKAppID / SecretKey")

    request_id = str(uuid.uuid4())
    auth = {
        "sdkappid": sdkappid,
        "usersig": gen_usersig(sdkappid, secret, request_id),
        "request_id": request_id,
    }
    base = f"https://{host}/v3"
    body = http_json(f"{base}/create_transcription", {"auth": auth, "params": params})
    if body.get("code") != 0:
        raise RuntimeError(f"创建识别任务失败: {body.get('code')} {body.get('message')}")
    tid = body["transcription_id"]

    deadline = time.time() + 1800
    while time.time() < deadline:
        q = http_json(f"{base}/describe_transcription",
                      {"auth": auth, "params": {"transcription_id": tid}})
        if q.get("code") != 0:
            raise RuntimeError(f"查询识别任务失败: {q.get('code')} {q.get('message')}")
        status = q.get("status")
        if status == 2:
            return q.get("result", "")
        if status == 3:
            raise RuntimeError(f"识别失败: {q.get('error_msg')}")
        time.sleep(2 if params.get("_fast") else 3)
    raise RuntimeError("识别超时（超过 30 分钟）")


def transcribe_inline(audio_bytes: bytes, fast: bool = False) -> str:
    params = {
        "engine_model_type": CFG.get("TC_ENGINE", "bigmodel"),
        "language": CFG.get("TC_LANGUAGE", "zh"),
        "res_text_format": 0,
        "channel_num": 1,
        "source_type": 1,
        "data": base64.b64encode(audio_bytes).decode(),
        "data_len": len(audio_bytes),
        "speaker_diarization": 1,
    }
    if fast:
        params["_fast"] = True
    return _run_asr_task(params)


def prepare_chunks(audio_path: Path) -> list[Path]:
    """把音频压到内联上限内：够小直接用，大了先转码，再不够就切片。"""
    if audio_path.stat().st_size <= TC_INLINE_MAX_BYTES:
        return [audio_path]

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(
            f"录音超过 {TC_INLINE_MAX_BYTES // 1024 // 1024}MB，需要 ffmpeg 压缩但系统未找到 ffmpeg"
        )

    seg_dir = UPLOAD_DIR / f"{audio_path.stem}_seg"
    seg_dir.mkdir(parents=True, exist_ok=True)
    mp3 = seg_dir / "full.mp3"
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(audio_path),
         "-ac", "1", "-ar", "16000", "-b:a", "24k", str(mp3)],
        check=True, capture_output=True,
    )
    if mp3.stat().st_size <= TC_INLINE_MAX_BYTES:
        return [mp3]

    pattern = seg_dir / "seg_%03d.mp3"
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(mp3),
         "-f", "segment", "-segment_time", str(TC_SEGMENT_SECONDS),
         "-c", "copy", str(pattern)],
        check=True, capture_output=True,
    )
    mp3.unlink(missing_ok=True)
    return sorted(seg_dir.glob("seg_*.mp3"))


def renumber_speakers(transcript: str, base: int = 0) -> tuple:
    """按首次出现顺序把 spk 编号压成连续整数，返回 (新文本, 旧→新映射)。

    云端返回的编号不保证从 0 开始、也不保证连续（实测出现过 1、2、3，
    界面上就成了「说话人2/3/4」），所以统一重排一次。
    """
    seen: list = []
    for m in re.finditer(r"spk:(\d+)", transcript or ""):
        num = m.group(1)
        if num not in seen:
            seen.append(num)
    if not seen:
        return transcript, {}
    remap = {num: str(base + i) for i, num in enumerate(seen)}
    if all(k == v for k, v in remap.items()):
        return transcript, remap
    text = re.sub(r"spk:(\d+)",
                  lambda m: "spk:" + remap.get(m.group(1), m.group(1)), transcript)
    return text, remap


def transcribe_file(audio_path: Path, meeting_id: str = "") -> str:
    if asr_provider("off") == "local":
        return transcribe_local(audio_path, meeting_id=meeting_id)
    if asr_provider("off") == "qwen":
        return transcribe_qwen(audio_path, meeting_id=meeting_id)
    if asr_provider("off") == "workbuddy":
        return transcribe_workbuddy(audio_path, meeting_id=meeting_id)
    chunks = prepare_chunks(audio_path)
    parts = []
    offset = 0
    t0 = time.time()
    err = ""
    try:
        for i, chunk in enumerate(chunks, 1):
            text = transcribe_inline(chunk.read_bytes())
            # 每段的说话人编号相互独立，先各自压成 0..n-1 再整体平移，避免跨段撞号
            text, remap = renumber_speakers(text, base=offset)
            if remap:
                offset += len(remap)
            if len(chunks) > 1:
                text = f"\n[第 {i} 段]\n{text}"
            parts.append(text)
    except Exception as e:
        err = str(e)
        raise
    finally:
        sec = audio_seconds(audio_path) if not err else 0.0
        log_ai_call("asr", "录音文件识别", provider="tencent",
                    model=str(CFG.get("TC_ENGINE") or "bigmodel"),
                    meeting_id=meeting_id, ok=not err,
                    ms=(time.time() - t0) * 1000, amount=sec, unit="sec",
                    detail=err or f"{len(chunks)} 个分片")
        if chunks != [audio_path]:
            for c in chunks:
                try:
                    c.unlink()
                except OSError:
                    pass
            try:
                (UPLOAD_DIR / f"{audio_path.stem}_seg").rmdir()
            except OSError:
                pass
    return "\n".join(parts).strip()


def llm_provider() -> str:
    """纪要来源：api=云端 OpenAI 兼容接口，workbuddy=WorkBuddy 客户端中继。"""
    v = str(CFG.get("LLM_PROVIDER", "api") or "api").strip().lower()
    return "workbuddy" if v in ("workbuddy", "wb") else "api"


def wb_llm_token() -> str:
    return str(CFG.get("WB_LLM_TOKEN", "") or "").strip()


def wb_llm_base() -> str:
    b = str(CFG.get("WB_LLM_BASE_URL", "") or "http://127.0.0.1:23882").strip().rstrip("/")
    for suf in ("/api/v1/llm/completions", "/api/v1"):
        if b.endswith(suf):
            b = b[: -len(suf)]
            break
    return b or "http://127.0.0.1:23882"


def wb_llm_model() -> str:
    return str(CFG.get("WB_LLM_MODEL", "") or "deepseek-v4.1-flash").strip() or "deepseek-v4.1-flash"


def wb_llm_http(method: str, path: str, payload=None, timeout: int = 120) -> dict:
    """WorkBuddy 中继（relay.mjs）请求封装：Bearer 令牌 + 可读错误。"""
    base = wb_llm_base()
    token = wb_llm_token()
    if not token:
        raise RuntimeError("未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）")
    url = base + path
    hdrs = {"Authorization": f"Bearer {token}"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = Request(url, data=data, method=method, headers=hdrs)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        msg = text[:300]
        try:
            d = json.loads(text)
            msg = (d.get("message") or d.get("hint") or d.get("error") or msg) if isinstance(d, dict) else msg
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"WorkBuddy 接口 HTTP {e.code}：{msg}") from e
    except URLError as e:
        raise RuntimeError(f"连不上 WorkBuddy 中继（{url}）：{getattr(e, 'reason', e)}") from e
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"WorkBuddy 返回不是 JSON：{raw[:200]!r}") from e


def wb_llm_chat(system_prompt: str, user_prompt: str, model: str = "",
                temperature: float = 0.3, timeout: int = 240) -> str:
    """调 WorkBuddy 中继生成文本。同步返回 {text, success}，无流式、无 usage。"""
    body = {
        "userPrompt": user_prompt,
        "systemPrompt": system_prompt,
        "model": model or wb_llm_model(),
        "temperature": temperature,
    }
    d = wb_llm_http("POST", "/api/v1/llm/completions", body, timeout=timeout)
    if not isinstance(d, dict) or not d.get("success") or "text" not in d:
        msg = ""
        if isinstance(d, dict):
            msg = str(d.get("message") or d.get("error") or d)[:200]
        raise RuntimeError(f"WorkBuddy 生成失败：{msg or str(d)[:200]}")
    text = str(d.get("text") or "").strip()
    if not text:
        raise RuntimeError("WorkBuddy 返回空内容")
    return text


def wb_llm_check() -> dict:
    """检测 WorkBuddy 中继与网关是否就绪（GET /status，不消耗模型额度）。"""
    base = wb_llm_base()
    token = wb_llm_token()
    out = {"ok": False, "base_url": base, "model": wb_llm_model(),
           "token_tail": token[-4:] if token else "", "gateway": "", "version": "",
           "provider": llm_provider(), "configured": bool(token), "error": ""}
    if not token:
        out["error"] = "未配置 WorkBuddy 中继令牌"
        return out
    try:
        d = wb_llm_http("GET", "/status", timeout=15)
        if not isinstance(d, dict) or not d.get("ok"):
            out["error"] = str((d or {}).get("hint") or (d or {}).get("error") or "WorkBuddy 网关未就绪")
            return out
        gw = d.get("gateway") or {}
        info = ((d.get("info") or {}).get("data") or {}) if isinstance(d.get("info"), dict) else {}
        out["ok"] = True
        out["gateway"] = f"127.0.0.1:{gw.get('port')}" if gw.get("port") else ""
        out["version"] = str(info.get("version") or "")
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    return out


# ---------------- WorkBuddy 实时语音识别（1.14.0，复用 AI 纪要的 WorkBuddy 中继）----------------
# 中继（NAS 上 workbuddy-client 容器内的 relay.mjs）在容器里直接连云端
# wss://www.workbuddy.cn/v2/audio/asr，本应用只往中继推 PCM 分片、取回逐字句子；
# 登录令牌/续期全在容器内完成，这里只配中继地址与令牌（与 AI 纪要共用 WB_LLM_*）。

WB_ASR_MODEL = "cloud-asr-3"
# 1.14.5：整段识别也支持走 WorkBuddy（中继 POST /api/v1/asr → 云端 /agenttool/v1/asr）。
# 云端整段接口只返回一整段纯文本（没有逐句时间轴、也没有 speaker 字段），所以：
#   · 逐字稿按句末标点拆行，每行不带 [开始,结束,spk:N] 前缀 → 不分说话人；
#   · 声纹自动认人在 process_meeting 里跳过（提取不出各说话人的声音片段）。
# 长音频按 WB_ASR_CHUNK_SECONDS 切成 16k 单声道 WAV 分段送识别，再把文本拼回。
# 云端 /agenttool/v1/asr 单次上传上限 3MB（整个 multipart 请求体），16k/16bit 单声道
# WAV 每秒 32000 字节 → 单段最多约 80 秒（2.56MB）；给大就会 502
# "failed to parse multipart form, ensure file size is under 3MB"，所以这里硬性封顶 80 秒。
WB_ASR_CHUNK_SECONDS = int(os.environ.get("WB_ASR_CHUNK_SECONDS", "80"))
WB_ASR_MAX_CHUNK_SECONDS = 80
WB_ASR_PARALLEL = 3  # 分段并发数（保序拼回）
_WB_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;])")
_WB_ASR_STATUS = {"at": 0.0, "data": {}}


def wb_asr_http(method: str, path: str, raw: bytes | None = None,
                timeout: int = 20, content_type: str = "application/octet-stream",
                headers: dict | None = None) -> dict:
    """调 WorkBuddy 中继的语音识别端点：Bearer 令牌 + 原始字节体。"""
    base = wb_llm_base()
    token = wb_llm_token()
    if not token:
        raise RuntimeError("未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）")
    url = base + path
    hdrs = {"Authorization": f"Bearer {token}"}
    if raw is not None:
        hdrs["Content-Type"] = content_type
    if headers:
        hdrs.update(headers)
    req = Request(url, data=raw, method=method, headers=hdrs)
    try:
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        msg = text[:300]
        try:
            d = json.loads(text)
            msg = (d.get("error") or d.get("detail") or d.get("msg") or msg) if isinstance(d, dict) else msg
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"WorkBuddy 语音识别 HTTP {e.code}：{msg}") from e
    except URLError as e:
        raise RuntimeError(f"连不上 WorkBuddy 中继（{url}）：{getattr(e, 'reason', e)}") from e
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"WorkBuddy 语音识别返回不是 JSON：{body[:200]!r}") from e


def wb_asr_status(force: bool = False, ttl: int = 30) -> dict:
    """中继的语音识别就绪状态（令牌是否找到/账号/到期时间），结果缓存 ttl 秒。"""
    now = time.time()
    if not force and _WB_ASR_STATUS["data"] and now - _WB_ASR_STATUS["at"] < ttl:
        return _WB_ASR_STATUS["data"]
    try:
        d = wb_asr_http("GET", "/api/v1/asr/status", timeout=8)
    except Exception as e:  # noqa: BLE001
        d = {"ok": False, "error": str(e)}
    if not isinstance(d, dict):
        d = {"ok": False, "error": "WorkBuddy 中继返回格式异常"}
    if not d.get("ok") and not d.get("error"):
        d["error"] = str(d.get("hint") or "容器内语音识别未就绪")
    _WB_ASR_STATUS.update({"at": now, "data": d})
    return d


def wb_asr_check() -> dict:
    """检测 WorkBuddy 通道：纪要网关 + 语音识别令牌状态（不产生任何模型/识别调用）。"""
    g = wb_llm_check()
    st = wb_asr_status(force=True)
    tf = st.get("token_file_state") if isinstance(st.get("token_file_state"), dict) else {}
    tok = st.get("token") if isinstance(st.get("token"), dict) else {}
    asr_ok = bool(st.get("ok"))
    out = {
        "ok": bool(g.get("ok") and asr_ok),
        "base_url": g.get("base_url", ""),
        "model": g.get("model", ""),
        "gateway": g.get("gateway", ""),
        "version": g.get("version", ""),
        "provider": g.get("provider", ""),
        "configured": bool(wb_llm_token()),
        "asr_ok": asr_ok,
        "asr_model": str(st.get("model") or WB_ASR_MODEL),
        "asr_uid_tail": str(tf.get("uid_tail") or tok.get("uid_tail") or ""),
        "asr_nickname": str(tf.get("nickname") or ""),
        "asr_token_exp": str(tf.get("expires_at") or tok.get("exp") or ""),
        "asr_refreshable": bool(tf.get("refreshable")),
        "asr_error": str(st.get("error") or ("" if asr_ok else st.get("hint") or "语音识别未就绪")),
        "error": "",
    }
    if not out["ok"]:
        out["error"] = str(g.get("error") or out["asr_error"] or "WorkBuddy 通道未就绪")
    return out


# ---------------- WorkBuddy 登录（1.16.7）----------------
# 容器内 WorkBuddy 登录失效后，在参数配置页重新登录：本应用只把请求转给中继，
# 由中继走官方「浏览器登录」流程（创建登录状态 → 用户浏览器登录 → 轮询取令牌）。
# 令牌只保存在容器中继一侧，本应用不接触、不保存令牌本身。
WB_LOGIN_STATE_RE = re.compile(r"^[0-9A-Za-z-]{16,64}$")


def wb_login_start() -> dict:
    """让中继创建登录状态，返回网页登录地址。"""
    d = wb_llm_http("POST", "/api/v1/auth/start", payload={}, timeout=20)
    if not isinstance(d, dict) or not d.get("authUrl"):
        raise RuntimeError(str((d or {}).get("error") or "中继未返回登录地址") if isinstance(d, dict)
                           else "中继返回格式异常")
    return {"state": str(d.get("state") or ""), "url": str(d["authUrl"]),
            "expires_in": int(d.get("expiresIn") or 1800)}


def wb_login_poll(state: str) -> dict:
    """查询登录结果；成功时中继已写好令牌文件与桌面端会话文件。"""
    state = str(state or "").strip()
    if not WB_LOGIN_STATE_RE.match(state):
        raise RuntimeError("登录状态参数无效")
    d = wb_llm_http("GET", f"/api/v1/auth/poll?state={state}", timeout=20)
    if not isinstance(d, dict):
        raise RuntimeError("中继返回格式异常")
    out = {"ok": bool(d.get("ok")), "done": bool(d.get("done")), "error": str(d.get("error") or "")}
    if d.get("done"):
        acc = d.get("account") if isinstance(d.get("account"), dict) else {}
        out.update({
            "account": {"nickname": str(acc.get("nickname") or ""), "uid_tail": str(acc.get("uid_tail") or "")},
            "expires_at": str(d.get("expires_at") or ""),
            "desktop_restart_needed": bool(d.get("desktop_restart_needed")),
            "desktop_error": str(d.get("desktop_error") or ""),
        })
    return out


def wb_login_desktop_restart() -> dict:
    """让中继重启容器内的 WorkBuddy 桌面客户端（新会话在重启后生效）。"""
    d = wb_llm_http("POST", "/api/v1/auth/desktop-restart", payload={}, timeout=15)
    if not isinstance(d, dict):
        raise RuntimeError("中继返回格式异常")
    return {"ok": bool(d.get("ok")), "hint": str(d.get("hint") or "重启指令已发出")}


WB_CREDITS_HISTORY_KEY = "wb_credits_history"
WB_CREDITS_HISTORY_MAX = 30


def _wb_credits_history() -> list:
    """读取积分查询历史（最新在前），持久化在 kv 表，最多保留 30 条。"""
    try:
        raw = kv_get(WB_CREDITS_HISTORY_KEY, "")
        arr = json.loads(raw) if raw else []
        return [x for x in arr if isinstance(x, dict)][:WB_CREDITS_HISTORY_MAX]
    except Exception:  # noqa: BLE001
        return []


def _wb_credits_record(out: dict) -> None:
    """把一次积分查询（成功或失败）追加进历史，供后台弹窗倒序查看。"""
    rec = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": bool(out.get("ok")),
        "total": out.get("total"),
        "subscription": out.get("subscription", ""),
        "is_paid_user": bool(out.get("is_paid_user")),
        "groups": out.get("groups") or [],
        "packages": out.get("packages", 0),
        "nickname": out.get("nickname", ""),
        "uid_tail": out.get("uid_tail", ""),
        "error": out.get("error", ""),
    }
    hist = [rec] + _wb_credits_history()
    kv_set(WB_CREDITS_HISTORY_KEY, json.dumps(hist[:WB_CREDITS_HISTORY_MAX], ensure_ascii=False))


def _wb_credits_query_once() -> dict:
    """查询 WorkBuddy 中继登录账号（容器内乌托小邦）的积分余额；只读，不触发签到/派猫。"""
    out = {
        "ok": False, "total": None, "subscription": "", "is_paid_user": False,
        "groups": [], "packages": 0, "nickname": "", "uid_tail": "", "error": "",
    }
    try:
        d = wb_llm_http("GET", "/api/v1/rewards/credits", timeout=15)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
        return out
    if not isinstance(d, dict):
        out["error"] = "WorkBuddy 中继返回格式异常"
        return out
    acc = d.get("account") if isinstance(d.get("account"), dict) else {}
    out["nickname"] = str(acc.get("nickname") or "")
    out["uid_tail"] = str(acc.get("uid_tail") or "")
    if not d.get("ok"):
        out["error"] = str(d.get("error") or d.get("hint") or "WorkBuddy 积分查询失败")
        return out
    cr = d.get("credits") if isinstance(d.get("credits"), dict) else {}
    out["ok"] = True
    out["total"] = cr.get("total")
    out["subscription"] = str(cr.get("subscription") or "")
    out["is_paid_user"] = bool(cr.get("is_paid_user"))
    out["groups"] = [
        {"name": str(g.get("name") or ""), "remain": g.get("remain", 0), "total": g.get("total", 0)}
        for g in (cr.get("groups") or [])
        if isinstance(g, dict) and (g.get("remain") or 0) > 0
    ]
    out["packages"] = len([
        p for p in (cr.get("packages") or [])
        if isinstance(p, dict) and (p.get("remain") or 0) > 0
    ])
    return out


def wb_credits_query() -> dict:
    """查一次积分并落一条历史记录；返回本次结果 + history（按查询时间倒序，首项为本次）。"""
    out = _wb_credits_query_once()
    try:
        _wb_credits_record(out)
        out["history"] = _wb_credits_history()
    except Exception as e:  # noqa: BLE001
        print(f"[wb-credits] history failed: {e}", flush=True)
        out["history"] = []
    return out


def _wb_split_sentences(text: str) -> list[str]:
    """把 WorkBuddy 返回的整段纯文本按句末标点拆成行（仅排版/校对用，无时间戳）。"""
    out: list[str] = []
    for para in (text or "").splitlines():
        para = para.strip()
        if not para:
            continue
        for part in _WB_SENT_SPLIT.split(para):
            part = part.strip()
            if part:
                out.append(part)
    return out


def transcribe_workbuddy(audio_path: Path, meeting_id: str = "") -> str:
    """整段识别走 WorkBuddy：ffmpeg 解码成 16k 单声道 PCM，按时间切 WAV 分段（每段 ≤ 80 秒），
    并发 POST 中继 /api/v1/asr（Bearer 令牌），按顺序把返回的纯文本按句拼成逐字稿。

    WorkBuddy 云端整段接口只给整段文本，没有逐句时间戳与说话人分离，
    所以逐字稿不带 [开始,结束,spk:N] 前缀（parse_transcript_lines 会当成
    无说话人的普通段），声纹自动认人在 process_meeting 里会被跳过。
    """
    t0 = time.time()
    sec = 0.0
    err = ""
    tmp_pcm = UPLOAD_DIR / f".wb_{uuid.uuid4().hex}.pcm"
    chunk_sec = max(10, min(WB_ASR_CHUNK_SECONDS, WB_ASR_MAX_CHUNK_SECONDS))
    chunks = 0
    out_lines: list[str] = []

    def _post_chunk(idx: int, raw: bytes) -> str:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(raw)
        wav = buf.getvalue()
        last_err = ""
        for attempt in range(2):
            try:
                d = wb_asr_http(
                    "POST", "/api/v1/asr", raw=wav,
                    timeout=max(180, chunk_sec), content_type="audio/wav",
                    headers={"X-Audio-Mime": "audio/wav",
                             "X-Audio-Name": f"chunk{idx:03d}.wav"})
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
                if attempt == 0:
                    time.sleep(0.8)
                    continue
                raise
            if not isinstance(d, dict) or not d.get("ok"):
                msg = (d.get("error") if isinstance(d, dict) else "") or "中继未返回识别结果"
                last_err = f"WorkBuddy 整段识别失败：{msg}"
                if attempt == 0:
                    time.sleep(0.8)
                    continue
                raise RuntimeError(last_err)
            return str(d.get("text") or "")
        raise RuntimeError(last_err or "WorkBuddy 整段识别失败")

    try:
        _decode_to_pcm(audio_path, tmp_pcm)
        size = tmp_pcm.stat().st_size
        sec = size / 32000.0
        step = chunk_sec * 32000
        total_chunks = max(1, (size + step - 1) // step)
        results: dict[int, str] = {}
        pending: dict = {}
        idx = 0

        def _collect(done):
            for f in done:
                i = pending.pop(f)
                results[i] = f.result()

        with tmp_pcm.open("rb") as fh, ThreadPoolExecutor(max_workers=WB_ASR_PARALLEL) as ex:
            try:
                while True:
                    raw = fh.read(step)
                    if not raw:
                        break
                    idx += 1
                    fut = ex.submit(_post_chunk, idx, raw)
                    pending[fut] = idx
                    if len(pending) >= WB_ASR_PARALLEL:
                        done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
                        _collect(done)
                while pending:
                    done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
                    _collect(done)
            except Exception:
                for f in list(pending):
                    f.cancel()
                raise

        for i in range(1, idx + 1):
            chunks += 1
            seg_lines = _wb_split_sentences(results.get(i, ""))
            if not seg_lines:
                continue
            if total_chunks > 1:
                out_lines.append(f"[第 {i} 段]")
            out_lines.extend(seg_lines)
    except Exception as e:  # noqa: BLE001
        err = str(e)
        raise
    finally:
        try:
            tmp_pcm.unlink(missing_ok=True)
        except OSError:
            pass
        log_ai_call("asr", "录音文件识别", provider="workbuddy",
                    model=WB_ASR_MODEL, meeting_id=meeting_id, ok=not err,
                    ms=(time.time() - t0) * 1000, amount=sec if not err else 0.0,
                    unit="sec", cost=0.0,
                    detail=err or (f"WorkBuddy 整段识别 {chunks} 段 / {len(out_lines)} 行"
                                   "（纯文本，无说话人分离）"))
    if not out_lines:
        raise RuntimeError("WorkBuddy 整段识别没有返回任何文字（音频可能全程无人声）")
    return "\n".join(out_lines)


def llm_complete(system_prompt: str, user_prompt: str, action: str,
                 *, temperature: float = 0.3, timeout: int = 300,
                 est_in_chars: int | None = None) -> str:
    """通用大模型调用（纪要生成 / AI 编辑纪要共用），并写入 AI 调用流水。

    provider 跟「AI 纪要」配置：workbuddy=客户端中继（无 usage，token 按字数估算、记 0 元），
    api=OpenAI 兼容接口（有 usage 用 usage，缺失时估算并标注）。
    """
    t0 = time.time()
    if llm_provider() == "workbuddy":
        model = wb_llm_model()
        try:
            text = wb_llm_chat(system_prompt, user_prompt, model,
                               temperature=temperature, timeout=timeout)
        except Exception as e:
            log_ai_call("llm", action, provider="workbuddy", model=model, ok=False,
                        ms=(time.time() - t0) * 1000, detail=str(e))
            raise
        # 中继不回 usage，按中文字数粗估 token，费用记 0（复用本机已登录客户端）
        src_len = len(user_prompt) if est_in_chars is None else int(est_in_chars)
        in_t = int((src_len + len(system_prompt)) / 1.5)
        out_t = int(len(text) / 1.5)
        note = "WorkBuddy 通道；usage 缺失，token 为估算值"
        log_ai_call("llm", action, provider="workbuddy", model=model,
                    ms=(time.time() - t0) * 1000, amount=in_t + out_t, unit="token",
                    in_tokens=in_t, out_tokens=out_t, cost=0.0, detail=note)
        return text
    key = CFG.get("LLM_API_KEY", "")
    model = CFG.get("LLM_MODEL", "deepseek-chat")
    if not key:
        raise RuntimeError("未配置 AI 接口 Key")
    base = CFG.get("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "stream": False,
    }
    try:
        resp = http_json(f"{base}/chat/completions", body, timeout=timeout,
                         headers={"Authorization": f"Bearer {key}"})
    except Exception as e:
        log_ai_call("llm", action, provider="llm", model=model, ok=False,
                    ms=(time.time() - t0) * 1000, detail=str(e))
        raise

    usage = resp.get("usage") or {}
    in_t = int(usage.get("prompt_tokens") or 0)
    out_t = int(usage.get("completion_tokens") or 0)
    note = ""
    if not in_t and not out_t:
        # 少数中转网关不回 usage，按字数粗估（中文约 1.5 字/token），标注清楚是估算
        src_len = len(user_prompt) if est_in_chars is None else int(est_in_chars)
        in_t = int(src_len / 1.5) + len(system_prompt) // 2
        out_t = int(len(str(resp.get("choices") or "")) / 4)
        note = "usage 缺失，token 为估算值"
    log_ai_call("llm", action, provider="llm", model=model,
                ms=(time.time() - t0) * 1000, amount=in_t + out_t, unit="token",
                in_tokens=in_t, out_tokens=out_t, detail=note)

    try:
        return resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise RuntimeError(f"接口返回异常: {str(resp)[:200]}") from e


def summarize(transcript: str, action: str = "生成纪要",
              prompt: str | None = None, label: str = "会议逐字稿",
              owner_uid: str = "") -> str:
    sys_prompt = with_vp_name_hint(prompt or SUMMARY_PROMPT, owner_uid)
    user_msg = f"{label}：\n{transcript}"
    return llm_complete(sys_prompt, user_msg, action, est_in_chars=len(transcript))


def summarize_by_source(text: str, source: str, action: str = "生成纪要",
                        owner_uid: str = "") -> str:
    """按来源选提示词：文本导入的原文不是时间轴逐字稿，要用另一套提示。"""
    if norm_source(source) == "text":
        return summarize(text, action=action, prompt=TEXT_PROMPT, label="导入原文",
                         owner_uid=owner_uid)
    return summarize_transcript(text, action=action, owner_uid=owner_uid)


# 1.14.5：逐字稿里没有 [开始,结束,spk:N] 标记时（WorkBuddy 整段识别只有纯文本、
# 无时间轴无说话人分离）改用这套提示词，否则模型会因「不是带时间轴的逐字稿」拒绝整理。
PLAIN_TRANSCRIPT_PROMPT = (
    "请把以下会议转写文本整理成结构化会议纪要，严格按这五部分输出，用 Markdown 标题分节："
    "1) 会议主题；2) 讨论要点；3) 达成的结论；4) 待办事项（每条含负责人和截止时间，"
    "原文没提就写「未指定」）；5) 未决问题。保留原文中的数字、金额、日期和专有名词，"
    "不要编造内容。"
    "注意：这份转写是纯文本，没有逐句时间戳，也没有说话人分离或发言人标记；"
    "请直接按文字内容整理，不要因为没有时间轴/发言人标记而拒绝或要求补充，"
    "也不要臆测每句话是谁说的（待办负责人只写原文明确提到的）。"
)


def _has_spk_segments(transcript: str) -> bool:
    return bool(re.search(r"\[\d+:\d+(?:\.\d+)?,\d+:\d+(?:\.\d+)?,\s*spk:\d+\]",
                          transcript or ""))


def summarize_transcript(transcript: str, speaker_map: dict | None = None,
                         action: str = "生成纪要", owner_uid: str = "") -> str:
    """逐字稿 → 纪要：有 [开始,结束,spk:N] 分段时走默认提示词；纯文本走 PLAIN_TRANSCRIPT_PROMPT。"""
    text = apply_speaker_names(transcript, speaker_map or {})
    if _has_spk_segments(transcript):
        return summarize(text, action=action, owner_uid=owner_uid)
    return summarize(text, action=action, prompt=PLAIN_TRANSCRIPT_PROMPT,
                     label="会议逐字稿（纯文本，无说话人分离）", owner_uid=owner_uid)


# ---------------- 纪要 AI 编辑（1.16.0，方案 A 行内指令条） ----------------
# 边界：AI 只能按用户指令修改「当前编辑框里的纪要文字」，不聊天、不回答提问、不做纪要之外的创作。
# 四道防线：
#   1) 指令侧：明显聊天/提问的指令直接拦截，不发给模型；
#   2) 输入侧：只把当前纪要文本和这一条指令发给模型（不带逐字稿、说话人等其他数据）；
#   3) 提示词：明确要求只输出改后的完整纪要，指令不是修改要求就原样返回，不得输出解释；
#   4) 输出侧：剥掉模型的开场白/代码块，校验相似度、长度、表格行数，超界直接拦截不写入。
# 且接口只返回文本不写库；前端 diff 预览后需人工点「应用」再点「保存纪要」才落盘。

AI_EDIT_PROMPT = (
    "你是会议纪要的文字编辑助手。你唯一能做的事，是按照用户给出的修改指令，"
    "修改 <纪要原文> 中的文字。必须严格遵守：\n"
    "1. 只输出修改后的完整纪要正文（Markdown），不要输出任何解释、说明、开场白、"
    "代码块围栏或对话内容；\n"
    "2. 不得回答问题、不得聊天、不得扩写或创作与指令无关的内容；如果指令不是在要求修改纪要文字，"
    "或无法在不改变事实的前提下完成，就原样输出 <纪要原文> 的内容，不要添加任何说明；\n"
    "3. 保持原有标题层级、列表、表格结构（表格的行数、列数、对齐行不变）、数字、金额、日期和事实不变，"
    "除非指令明确要求修改；\n"
    "4. 不要编造原文没有的信息；只改指令涉及的部分，其余文字逐字保持不变。"
)

_AI_EDIT_RE = re.compile(
    r"(替换|改为|改成|换成|精简|缩写|压缩|润色|改写|正式|书面|口语|删除|删掉|去掉|补全|统一|"
    r"修正|纠错|错别字|调整|整理|改名)")
_AI_CHAT_RE = re.compile(
    r"([?？]|吗$|^你好|^hi\b|^hello|你是谁|什么|怎么|为什么|谁是|几点|哪里|多少|介绍一下|"
    r"讲讲|写一|写个|翻译|笑话|故事)", re.I)


def guard_ai_edit_instruction(ins: str) -> dict:
    """第一道防线：判断是不是「修改纪要文字」的指令；聊天/提问/创作类直接拦截。"""
    t = str(ins or "").strip()
    if not t:
        return {"ok": False, "kind": "empty",
                "msg": "请先输入修改指令，例如：把“小明”改成“晓明”。"}
    is_edit = bool(_AI_EDIT_RE.search(t))
    is_chat = bool(_AI_CHAT_RE.search(t))
    if is_chat and not is_edit:
        return {
            "ok": False, "kind": "chat",
            "msg": "越权指令已拦截：AI 只修改这份会议纪要的文字，不聊天、不回答问题。"
                   "请换成修改指令，例如：把“小明”改成“晓明”。",
        }
    if not is_edit:
        return {
            "ok": False, "kind": "unknown",
            "msg": "看不出要改哪里。支持的说法：把 A 替换为 B / 精简 / 改为正式语气 / 删掉某句。",
        }
    return {"ok": True, "kind": ""}


def strip_ai_chatter(raw: str) -> dict:
    """剥掉模型爱加的开场白（「好的，以下是修改后的纪要：」）或 ``` 代码块包裹。"""
    out = str(raw or "").strip()
    cleaned = False
    # 先去掉开场白：模型常写成「好的，以下是修改后的纪要：」再跟代码块包裹
    for _ in range(2):
        before = out
        out = re.sub(r"^(好的|当然|没问题|收到)[，,。!！\s]*", "", out)
        out = re.sub(r"^以下是(修改|改写|调整|校对)(后|过)?的[^：:\n]*[：:]\s*", "", out)
        out = out.strip()
        if out == before:
            break
        cleaned = True
    # ``` 包裹（通常在开场白之后；取完整包裹的内容）
    if out.startswith("```"):
        m = re.match(r"^```[a-zA-Z]*\n([\s\S]*?)\n```\s*$", out) \
            or re.match(r"^```[a-zA-Z]*\n([\s\S]*?)\n```", out)
        if m:
            out = m.group(1).strip()
            cleaned = True
    return {"text": out, "cleaned": cleaned}


def _text_bigrams(s: str) -> tuple[dict, int]:
    t = re.sub(r"\s+", "", str(s or ""))
    m: dict[str, int] = {}
    for i in range(len(t) - 1):
        g = t[i:i + 2]
        m[g] = m.get(g, 0) + 1
    return m, max(0, len(t) - 1)


def _text_similarity(a: str, b: str) -> float:
    A, an = _text_bigrams(a)
    B, bn = _text_bigrams(b)
    if not an and not bn:
        return 1.0
    if not an or not bn:
        return 0.0
    hit = 0
    for g, c in A.items():
        hit += min(c, B.get(g, 0))
    return (2.0 * hit) / (an + bn)


def validate_ai_edit_output(orig: str, next_text: str) -> dict:
    """第四道防线：输出跑偏（回答提问/扩写/写文案/破坏表格）一律拦截，不返回给前端。"""
    out = str(next_text or "")
    if not out.strip():
        return {"ok": False, "msg": "AI 返回了空内容，已丢弃，没有写入。"}
    o = str(orig or "")
    if len(o.strip()) < 30:
        if len(out) > len(o) * 4 + 30:
            return {"ok": False,
                    "msg": "返回内容明显变长（疑似扩写或夹带解释），已拦截，没有写入。"}
        return {"ok": True, "sim": 1.0}
    sim = _text_similarity(o, out)
    if sim < 0.55:
        return {
            "ok": False,
            "msg": f"改动幅度过大（与原内容相似度仅 {round(sim * 100)}%），"
                   "超出「只修改纪要文字」的范围，已拦截，没有写入。",
        }
    if len(out) > len(o) * 1.8 + 120:
        return {"ok": False,
                "msg": "返回内容明显变长（疑似扩写或夹带解释），已拦截，没有写入。"}
    ol = len(re.findall(r"^\s*\|.*\|\s*$", o, flags=re.M))
    nl = len(re.findall(r"^\s*\|.*\|\s*$", out, flags=re.M))
    if ol and ol != nl:
        return {"ok": False, "msg": "表格结构被破坏（表格行数不一致），已拦截，没有写入。"}
    return {"ok": True, "sim": sim}


# ---------------- 音频合并（分段录音 → 完整文件）----------------

def merge_parts(meeting_id: str) -> Path | None:
    """把录音过程中按段上传的分片合并成一个完整音频。"""
    parts = sorted(p for p in UPLOAD_DIR.glob(f"{meeting_id}_part*") if p.is_file())
    if not parts:
        return None
    if len(parts) == 1:
        target = UPLOAD_DIR / f"{meeting_id}{parts[0].suffix}"
        parts[0].rename(target)
        return target

    ffmpeg = find_ffmpeg()
    out = UPLOAD_DIR / f"{meeting_id}.m4a"
    if ffmpeg:
        lst = UPLOAD_DIR / f"{meeting_id}_concat.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
        r = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(lst), "-c", "copy", str(out)],
            capture_output=True,
        )
        if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            # 直接拼接失败时退回逐段解码合并
            subprocess.run(
                [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                 "-i", str(lst), "-ac", "1", "-ar", "16000", str(out)],
                capture_output=True,
            )
        lst.unlink(missing_ok=True)
        if out.exists() and out.stat().st_size > 0:
            for p in parts:
                p.unlink(missing_ok=True)
            return out

    # 没有 ffmpeg：至少保留第一段，避免整条记录没有音频
    first = parts[0]
    target = UPLOAD_DIR / f"{meeting_id}{first.suffix}"
    first.rename(target)
    for p in parts[1:]:
        p.unlink(missing_ok=True)
    return target


# ---------------- 后台处理 ----------------

def process_meeting(meeting_id: str, audio_path: Path) -> None:
    def set_status(sql: str, args: tuple) -> None:
        with db_connect() as conn:
            conn.execute(sql, args)

    # 这个线程里所有 AI 调用都记到该会议名下（识别 / 声纹 / 纪要）
    bind = ai_bind(meeting_id).push()
    try:
        set_status("UPDATE meetings SET status='transcribing' WHERE id=?", (meeting_id,))
        # 全程没人出声就不送去识别了：识别按音频时长计费，静音一样收钱
        lv = audio_levels(audio_path)
        if is_silent(lv):
            raise RuntimeError(
                "这段录音全程没有检测到人声（%s，低于静音阈值），已跳过语音识别，"
                "不产生识别费用。请确认麦克风没有被静音、说话时离设备近一些，"
                "重新录制后再生成纪要。" % level_text(lv))
        transcript = transcribe_file(audio_path, meeting_id=meeting_id)
        plain = re.sub(r"\[[^\]]*\]", "", transcript or "").strip()
        if len(plain) < 2:
            raise RuntimeError("未识别到语音内容：录音可能为空、过短或麦克风未开启，请重新录制")
        set_status("UPDATE meetings SET transcript=?, status='summarizing' WHERE id=?",
                   (transcript, meeting_id))

        # 声纹认人：和这个账号自己的声纹库比对（按登录用户存，不再按项目）
        with db_connect() as conn:
            row = conn.execute("SELECT project, owner_uid, speaker_map FROM meetings WHERE id=?",
                               (meeting_id,)).fetchone()
        owner_uid = (row["owner_uid"] if row else "") or ""
        speaker_map: dict = {}
        try:
            speaker_map = json.loads((row["speaker_map"] if row else "") or "{}") or {}
        except Exception:
            speaker_map = {}

        auto: dict = {}
        vp_debug: dict = {}
        off_provider = asr_provider("off")
        if off_provider == "workbuddy":
            # 1.14.5：WorkBuddy 整段识别只返回纯文本（无时间轴、无说话人分离），
            # 逐字稿里没有 spk 分段，提取不出各说话人的声音片段 → 跳过自动认人，
            # 并在界面上说明（仍可手动重新识别声纹）。
            vp_debug = {
                "provider": vp_provider(),
                "group": group_id_for_user(owner_uid),
                "pool": 0, "calls": 0, "scores": {}, "error": "",
                "skip": "WorkBuddy 整段识别不做说话人分离（纯文本、无时间轴），本次未自动认人",
            }
            print(f"[voiceprint] {meeting_id} 跳过：整段识别来源为 WorkBuddy，无说话人分离", flush=True)
        elif off_provider in ("local", "qwen"):
            # 1.11.7：按「分离是否成功」决定要不要认人，而不是看逐字稿里有几个 spk。
            # 分离成功时哪怕只有 1 个说话人（单人会议/自己试音）也照常比对；
            # 分离被用户关掉时和 1.11.5 一致（整篇 spk:0）也照常比对；
            # 只有「分离开着但失败了」时整篇 spk:0 其实是全场混音，拿去 1:N 比对
            # 容易把别人的话认成自己，跳过自动认人并在界面上说明（仍可手动重新识别）。
            dst = _LOCAL_DIAR_STATE.pop(meeting_id, None) or {}
            diar_on = (local_diarize_enabled() if off_provider == "local"
                       else qwen_diarize_enabled())
            who = "本地" if off_provider == "local" else "Qwen "
            if diar_on and dst and not dst.get("ok"):
                vp_debug = {
                    "provider": vp_provider(),
                    "group": group_id_for_user(owner_uid),
                    "pool": 0, "calls": 0, "scores": {}, "error": "",
                    "skip": "%s说话人分离失败（%s），本次未自动认人" % (
                        who, dst.get("error") or "未知原因"),
                }
                print(f"[voiceprint] {meeting_id} 跳过：{who}说话人分离失败 "
                      f"{dst.get('error') or '未知原因'}", flush=True)
            else:
                auto, vp_debug = auto_identify_speakers(meeting_id, audio_path, owner_uid, transcript)
        else:
            auto, vp_debug = auto_identify_speakers(meeting_id, audio_path, owner_uid, transcript)
        # 不管有没有命中，都把检索过程写进 vp_debug，界面上能说清原因
        if vp_debug.get("error") or vp_debug.get("scores"):
            print(f"[voiceprint] {meeting_id} debug: {json.dumps(vp_debug, ensure_ascii=False)}",
                  flush=True)
        if auto:
            for spk, info in auto.items():
                speaker_map.setdefault(spk, info["name"])
            set_status("UPDATE meetings SET speaker_map=?, spk_auto=?, vp_debug=? WHERE id=?",
                       (json.dumps(speaker_map, ensure_ascii=False),
                        json.dumps(auto, ensure_ascii=False),
                        json.dumps(vp_debug, ensure_ascii=False), meeting_id))
            print(f"[voiceprint] {meeting_id} auto: {auto}", flush=True)
        elif vp_debug.get("error") or vp_debug.get("scores") or vp_debug.get("skip"):
            set_status("UPDATE meetings SET vp_debug=? WHERE id=?",
                       (json.dumps(vp_debug, ensure_ascii=False), meeting_id))

        report = summarize_transcript(transcript, speaker_map, owner_uid=owner_uid)
        set_status("UPDATE meetings SET report=?, report_edited_at=0, status='done'"
                   " WHERE id=?", (report, meeting_id))

        # 1.9.0：自动命中只留痕（供后台「最后会议 / 会议追溯 / 相似度」），不再追加模版。
        # 都能认出来了，再存一份只是白占云端名额；模版只由人工命名 / 从声纹库选择产生。
        if auto:
            try:
                record_vp_matches(meeting_id, owner_uid, auto)
            except Exception as e:  # noqa: BLE001
                print(f"[voiceprint] {meeting_id} 匹配流水写入失败: {e}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[process_meeting] {meeting_id} failed: {e}", flush=True)
        traceback.print_exc()
        set_status("UPDATE meetings SET status='failed', error=? WHERE id=?", (str(e), meeting_id))
    finally:
        bind.pop()


# ---------------- HTTP 工具 ----------------

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}

AUDIO_MIME = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
}


def parse_multipart(body: bytes, content_type: str):
    """极简 multipart/form-data 解析，够用于「若干文本字段 + 一个文件」。"""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not m:
        raise ValueError("缺少 multipart boundary")
    boundary = (m.group(1) or m.group(2)).strip().encode()
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in body.split(b"--" + boundary):
        if not part or part in (b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        if part.endswith(b"--"):
            part = part[:-2]
        if b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        headers = {}
        for line in head.split(b"\r\n"):
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.strip().lower().decode("latin-1")] = v.strip().decode("latin-1")
        disp = headers.get("content-disposition", "")
        nm = re.search(r'name="([^"]*)"', disp)
        if not nm:
            continue
        name = nm.group(1)
        fn = re.search(r'filename="([^"]*)"', disp)
        if fn:
            files[name] = (fn.group(1), data)
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


MEETING_RE = re.compile(r"/api/meetings/([0-9a-f\-]{36})")
MEETING_ACTION_RE = re.compile(r"/api/meetings/([0-9a-f\-]{36})/(update|resummarize|chunk|finish|live|vp-retry|merge-speakers|ai-edit)")


def apply_transcript_edits(transcript: str, edits: list) -> str:
    """按「第几行」改写逐字稿，用于会议详情里的人工校对（改错别字、删掉废话）。

    下标口径与 parse_transcript_lines 完全一致：都是「去掉空行后」的行序号，
    所以前端拿到的 segments 下标可以直接用。edits: [{"i": 3, "text": "新文字"}]
    或 [{"i": 5, "del": true}]；text 为空等同于删除。

    只替换方括号前缀（时间/说话人）之后的正文，时间轴一律保留 —— 声纹取音频
    样本、录音回放定位都靠这些时间戳，改字不该把它们弄丢。
    """
    raw_lines = [ln for ln in (transcript or "").splitlines() if ln.strip()]
    if not isinstance(edits, list):
        return transcript or ""
    plan: dict[int, dict] = {}
    for e in edits:
        if not isinstance(e, dict):
            continue
        try:
            i = int(e.get("i"))
        except (TypeError, ValueError):
            continue
        if 0 <= i < len(raw_lines):
            plan[i] = e

    out: list[str] = []
    for i, raw in enumerate(raw_lines):
        e = plan.get(i)
        if e is None:
            out.append(raw)
            continue
        if e.get("del"):
            continue
        text = str(e.get("text") or "").strip()
        if not text:
            continue
        m = re.match(r"^(\[[^\]]*\]\s*)(.*)$", raw.strip())
        out.append((m.group(1) + text) if m else text)
    return "\n".join(out)


def parse_transcript_lines(transcript: str):
    """把腾讯云结果拆成 [{start, end, spk, text}]，兼容两种常见格式。"""
    out = []
    for raw in (transcript or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        # [0:0.000,0:3.000,spk:1] 文本
        m = re.match(r"\[(\d+):([\d.]+),(\d+):([\d.]+),\s*spk:(\d+)\]\s*(.*)", line)
        if m:
            out.append({
                "start": int(m.group(1)) * 60 + float(m.group(2)),
                "end": int(m.group(3)) * 60 + float(m.group(4)),
                "spk": int(m.group(5)),
                "text": m.group(6).strip(),
            })
            continue
        # [第 N 段] 之类的分段标记
        if re.fullmatch(r"\[[^\]]*\]", line):
            out.append({"start": None, "end": None, "spk": None, "text": line})
            continue
        out.append({"start": None, "end": None, "spk": None, "text": line})
    return out


_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d+)?)\s*-?\s*(.*)$")
_LOG_LV_RE = re.compile(r"\b(ERROR|CRITICAL|FATAL|WARN(?:ING)?|INFO|DEBUG)\b")


def parse_log_line(line: str) -> dict:
    """把一行日志粗分成 时间 / 级别 / 正文，供管理后台「运行日志」页展示与筛选。"""
    raw = line.rstrip("\r\n")
    ts, body = "", raw
    m = _LOG_TS_RE.match(raw)
    if m:
        ts = m.group(1).replace("T", " ")
        body = m.group(2)
    lm = _LOG_LV_RE.search(body)
    if lm:
        word = lm.group(1)
        if word in ("ERROR", "CRITICAL", "FATAL"):
            lv = "ERROR"
        elif word.startswith("WARN"):
            lv = "WARN"
        elif word == "DEBUG":
            lv = "DEBUG"
        else:
            lv = "INFO"
        if lm.start() <= 1:   # 级别词就在正文开头，去掉避免与左侧级别列重复
            body = (body[:lm.start()] + body[lm.end():]).lstrip()
    elif raw.startswith("Traceback") or "Traceback (most recent call last)" in body:
        lv = "ERROR"
    else:
        lv = "INFO"
    if len(body) > 600:
        body = body[:600] + "…"
    return {"t": ts, "lv": lv, "m": body}


class Handler(BaseHTTPRequestHandler):
    server_version = "fn-meeting/1.1"
    protocol_version = "HTTP/1.1"

    # ---- 通用 ----

    def log_message(self, fmt, *args):
        if "/api/health" in (args[0] if args else ""):
            return
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def _identity(self):
        if os.getenv("LOG_HEADERS", "0") == "1":
            safe = {}
            for k, v in self.headers.items():
                lk = k.lower()
                safe[k] = "<masked>" if lk in ("cookie", "authorization", "x-trim-token") else v
            print("[headers] %s %s -> %s" % (self.command, self.path,
                                             json.dumps(safe, ensure_ascii=False)), flush=True)
        uid = self.headers.get("X-Trim-Userid", "").strip()
        name = unquote(self.headers.get("X-Trim-Username", "").strip())
        is_admin = self.headers.get("X-Trim-Isadmin", "").strip().lower() in ("1", "true", "yes")
        if uid:
            _remember_user_name(uid, name)
            return uid, name or ("用户" + uid), is_admin
        # 统一网关走 Unix Socket：没有身份头就是没登录，绝不当成本地管理员
        ca = self.client_address
        if isinstance(ca, tuple) and ca and ca[0] == "unix":
            return "unknown", "未识别用户", False
        if self._is_local_debug():
            return "local", "本地调试", True
        return "unknown", "未识别用户", False

    def _is_local_debug(self) -> bool:
        """本机调试免登录：仅当请求确实来自本机回环地址时才成立。

        1.16.6 之前只看请求头 Host 是否为 localhost，而 Host 是客户端可以随便写的；
        若本应用的端口被转发到局域网，任何人都能借此拿到管理员身份。
        现在改为以服务端看到的对端地址为准，Host 头不再参与判断。
        """
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except (ValueError, TypeError, IndexError):
            return False
        return ip.is_loopback

    def end_headers(self):
        # 1.16.6 安全响应头，所有响应统一带上。
        # 说明：本应用由飞牛应用中心以 iframe 方式打开，因此不设置 X-Frame-Options，
        # 否则会把应用自己挡掉；admin.html 仍有内联脚本，CSP 留待前端改造时再加。
        self._send_header_once("X-Content-Type-Options", "nosniff")
        self._send_header_once("Referrer-Policy", "same-origin")
        super().end_headers()

    def _send_header_once(self, name: str, value: str) -> None:
        """同一名称的头只发一次（处理方法已自己设置过就不再重复）。"""
        key = name.lower() + ":"
        for line in getattr(self, "_headers_buffer", []) or []:
            if line.decode("latin-1", "replace").lower().startswith(key):
                return
        self.send_header(name, value)

    def _send_json(self, obj, code: int = 200):
        payload = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_text(self, text: str, code: int = 200):
        payload = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks, total = [], 0
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                total += size
                if total > MAX_BODY_BYTES:
                    raise ValueError("请求体过大")
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise ValueError("请求体过大")
        buf = bytearray()
        while len(buf) < length:
            piece = self.rfile.read(min(65536, length - len(buf)))
            if not piece:
                break
            buf.extend(piece)
        return bytes(buf)

    def _strip_prefix(self, path: str) -> str:
        if GATEWAY_PREFIX and path.startswith(GATEWAY_PREFIX):
            path = path[len(GATEWAY_PREFIX):]
        return path or "/"

    def _current_path(self) -> tuple[str, dict]:
        parsed = urlsplit(self.path)
        return self._strip_prefix(parsed.path), parse_qs(parsed.query)

    # ---- 路由 ----

    def _health(self):
        return self._send_json({"ok": True, "service": "fn-meeting", "version": VERSION})

    def _me(self):
        uid, name, admin = self._identity()
        hkeys = [k for k in self.headers.keys() if k.lower().startswith("x-trim")]
        return self._send_json({"uid": uid, "name": name, "admin": admin, "headers": hkeys})

    def _caps(self):
        """各能力当前是否可用。不含凭据，未登录也可访问（首页据此决定是否显示录音开关）。"""
        provider = vp_provider()
        rt_ok, rt_why = rt_ready()
        vp_ready = None
        vp_err = ""
        if provider == "local":
            h = local_sv_health()
            vp_ok = bool(h.get("ok"))
            vp_ready = vp_ok
            vp_err = h.get("error") or ""
        else:
            vp_ok = bool((CFG.get("TC_API_SECRETID") or "").strip()
                         and (CFG.get("TC_API_SECRETKEY") or "").strip())
            if vp_ok:
                st = vp_health_async()
                if st.get("checked"):
                    vp_ready = bool(st.get("ok"))
                    vp_err = st.get("error") or ""
        return self._send_json({
            "realtime": rt_ok,
            "rt_enabled": rt_enabled(),
            "rt_why": rt_why,
            "rt_provider": asr_provider("rt"),
            "off_provider": asr_provider("off"),
            "voiceprint": vp_ok,
            "voiceprint_ready": vp_ready,
            "voiceprint_error": vp_err,
            "vp_provider": provider,
            "threshold": vp_threshold(),
            "rt_engine": (local_asr_model() if asr_provider("rt") == "local"
                          else (qwen_model("rt") if asr_provider("rt") == "qwen"
                                else (WB_ASR_MODEL if asr_provider("rt") == "workbuddy"
                                      else CFG.get("TC_RT_ENGINE", "bigmodel")))),
        })

    def _asr_ticket(self):
        """签发实时识别票据。需登录；经本应用转发的通道会把 sid 绑定到当前用户。"""
        ident = self._require_login()
        if not ident:
            return None
        uid = ident[0]
        _, tq = self._current_path()
        try:
            t = gen_rt_ticket(uid)
            # 记下这场会实际用的通道，结束记账时按它落账（本地/Qwen 不该记腾讯的钱）
            meeting = (tq.get("meeting") or [""])[0].strip()
            remember_rt_provider(meeting, t.get("mode") or "tencent")
            if t.get("mode") == "qwen" and t.get("sid"):
                remember_qwen_sid(t["sid"], meeting)
            return self._send_json(t)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 503)

    def _asr_local_check(self):
        if not self._require_admin():
            return None
        h = local_asr_health(force=True)
        h.pop("at", None)
        h["model_setting"] = local_asr_model()
        h["rt_provider"] = asr_provider("rt")
        h["off_provider"] = asr_provider("off")
        return self._send_json(h)

    def _asr_qwen_check(self):
        if not self._require_admin():
            return None
        return self._send_json(qwen_check())

    def _llm_wb_check(self):
        if not self._require_admin():
            return None
        return self._send_json(wb_llm_check())

    def _asr_wb_check(self):
        if not self._require_admin():
            return None
        return self._send_json(wb_asr_check())

    def _wb_credits(self):
        if not self._require_admin():
            return None
        return self._send_json(wb_credits_query())

    def _wb_login_start(self):
        """发起 WorkBuddy 登录（仅管理员）：返回网页登录地址。"""
        if not self._require_admin():
            return None
        try:
            return self._send_json(wb_login_start())
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)

    def _wb_login_poll(self, query):
        ident = self._require_admin()
        if not ident:
            return None
        try:
            return self._send_json(wb_login_poll((query or {}).get("state", [""])[0]))
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)

    def _wb_login_desktop_restart(self):
        ident = self._require_admin()
        if not ident:
            return None
        try:
            return self._send_json(wb_login_desktop_restart())
        except Exception as e:  # noqa: BLE001
            # 桌面客户端一退出容器就会重启，应答可能来不及送达；连接中断不代表指令没发出
            msg = str(e)
            if "连不上" in msg:
                return self._send_json({"ok": False, "hint": "重启指令可能已发出（连接在容器重启时断开）；"
                                                "请稍后点「检测 WorkBuddy 通道」确认"})
            return self._send_json({"detail": msg}, 502)

    # ---- 路由表 ----
    # GET：路径 -> 处理方法名。新增 GET 接口只需在此登记一行。
    # 标 admin 的仅管理员可用；/api/admin/ 前缀下未标注的接口是「按本人数据」返回的，
    # 登录用户均可调用，并不要求管理员。
    GET_ROUTES = {
        "/api/health": "_health",
        "/api/me": "_me",
        "/api/caps": "_caps",
        "/api/asr/ticket": "_asr_ticket",
        "/api/asr/local/check": "_asr_local_check",   # admin
        "/api/asr/qwen/check": "_asr_qwen_check",     # admin
        "/api/llm/wb/check": "_llm_wb_check",         # admin
        "/api/asr/wb/check": "_asr_wb_check",         # admin
        "/api/asr/wb/credits": "_wb_credits",         # admin
        "/api/wb/login/poll": "_wb_login_poll",      # admin
        "/api/config": "_get_config",
        "/admin": "_serve_admin_page",
        "/admin/": "_serve_admin_page",
        "/admin.html": "_serve_admin_page",
        "/api/admin/overview": "_admin_overview",
        "/api/admin/meetings": "_admin_meetings",
        "/api/admin/speakers": "_admin_speakers",
        "/api/admin/speakers/trace": "_admin_speaker_trace",
        "/api/admin/ai-stats": "_admin_ai_stats",
        "/api/admin/ai-calls": "_admin_ai_calls",
        "/api/admin/ai-calls/titles": "_admin_ai_call_titles",
        "/api/admin/logs": "_admin_logs",
        "/api/tmeet/status": "_tmeet_status",
        "/api/tmeet/login-status": "_tmeet_login_status",
        "/api/tmeet/items": "_tmeet_items",
        "/api/meetings": "_list_meetings",
        "/api/speakers": "_list_speakers",
        "/api/speaker-groups": "_list_speaker_groups",
    }

    # POST：路径 -> 处理方法名
    POST_ROUTES = {
        "/api/meetings": "_create_meeting",
        "/api/import/text": "_import_text",
        "/api/import/audio": "_create_meeting",
        "/api/meetings/init": "_init_meeting",
        "/api/config": "_save_config",
        "/api/asr/live": "_asr_live",
        "/api/asr/live/end": "_asr_live_end",
        "/api/admin/speakers/delete": "_admin_delete_speaker",
        "/api/admin/speakers/add": "_admin_add_speaker",
        "/api/admin/vp-probe": "_admin_vp_probe",
        "/api/admin/vp-migrate": "_admin_vp_migrate",
        "/api/tmeet/login": "_tmeet_login",
        "/api/tmeet/sync": "_tmeet_sync",
        "/api/tmeet/backfill": "_tmeet_backfill",
        "/api/tmeet/logout": "_tmeet_logout",
        "/api/wb/login/start": "_wb_login_start",            # admin
        "/api/wb/login/desktop-restart": "_wb_login_desktop_restart",  # admin
    }
    # POST /api/meetings/{id}/{action} -> 处理方法名
    MEETING_ACTIONS = {
        "update": "_update_meeting",
        "resummarize": "_resummarize",
        "chunk": "_add_chunk",
        "finish": "_finish_meeting",
        "vp-retry": "_retry_voiceprint",
        "merge-speakers": "_merge_speakers",
        "ai-edit": "_ai_edit_report",
    }

    def _call_route(self, routes: dict, path: str, query: dict):
        """按路由表调用处理方法。未命中返回 False，由调用方继续做正则路由与静态文件。

        是否传入 query 由处理方法的签名决定（除 self 外还声明了参数才传），
        这样新增接口时不需要再维护一份「哪些接口要 query」的名单。
        """
        name = routes.get(path)
        if not name:
            return False
        fn = getattr(self, name)
        if inspect.signature(fn).parameters:
            fn(query)
        else:
            fn()
        return True

    def do_GET(self):
        raw_path = urlsplit(self.path).path
        # 网关入口 /app/fn-meeting 不带结尾斜杠时，相对路径会解析到 /app/ 下，
        # 这里补一个 302 到带斜杠的地址，保证前端资源与 API 都能正确解析。
        if (GATEWAY_PREFIX and raw_path.rstrip("/") == GATEWAY_PREFIX.rstrip("/")
                and not raw_path.endswith("/")):
            self.send_response(302)
            self.send_header("Location", GATEWAY_PREFIX + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path, query = self._current_path()
        try:
            if self._call_route(self.GET_ROUTES, path, query):
                return None
            m = MEETING_ACTION_RE.fullmatch(path)
            if m and m.group(2) == "live":
                return self._live_state(m.group(1))
            m2 = MEETING_RE.fullmatch(path)
            if m2:
                return self._get_meeting(m2.group(1))
            if path.startswith("/media/"):
                return self._serve_media(path[len("/media/"):], query)
            return self._serve_static(path)
        except HTTPError:
            raise
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    def do_HEAD(self):
        path, query = self._current_path()
        if path.startswith("/media/"):
            return self._serve_media(path[len("/media/"):], query, head=True)
        if path in ("/api/health",):
            return self._send_json({"ok": True})
        return self._send_text("", 200)

    def do_POST(self):
        path, query = self._current_path()
        try:
            if self._call_route(self.POST_ROUTES, path, query):
                return None
            m = MEETING_ACTION_RE.fullmatch(path)
            if m:
                name = self.MEETING_ACTIONS.get(m.group(2))
                if name:
                    return getattr(self, name)(m.group(1))
            return self._send_json({"detail": "Not Found"}, 404)
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    def do_DELETE(self):
        path, _ = self._current_path()
        try:
            m = MEETING_RE.fullmatch(path)
            if m:
                return self._delete_meeting(m.group(1))
            return self._send_json({"detail": "Not Found"}, 404)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    # ---- 业务 ----

    def _list_meetings(self, query: dict):
        ident = self._require_login()
        if not ident:
            return None
        uid = ident[0]
        sql = ("SELECT id, title, project, level, created_at, status, owner_name, duration,"
               " source, source_ref FROM meetings")
        conds, args = [], []
        # 应用首页一律只列本人记录（含早期无归属记录），管理员看全部请走工作台「历史记录」
        conds.append("(owner_uid=? OR owner_uid='')")
        args.append(uid)
        if query.get("project"):
            conds.append("project=?")
            args.append(query["project"][0])
        if query.get("level"):
            conds.append("level=?")
            args.append(query["level"][0])
        if query.get("source"):
            conds.append("source=?")
            args.append(query["source"][0])
        if query.get("q"):
            conds.append("(title LIKE ? OR transcript LIKE ?)")
            kw = f"%{query['q'][0]}%"
            args.extend([kw, kw])
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY created_at DESC LIMIT 500"
        with db_connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["source"] = norm_source(d.get("source"))
            d["source_label"] = source_label(d["source"])
            items.append(d)
        return self._send_json(items)

    def _list_speakers(self, query: dict):
        """主界面「说话人姓名」的候选：当前登录账号自己的声纹库（同名只出一条）。

        只列当前声纹来源（腾讯/本地）的库：切到本地后，腾讯库里的名字在本地库
        并不存在，列出来选了会注册失败。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, _ = ident
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT name, MAX(updated_at) AS upd, COUNT(*) AS n FROM voiceprints"
                " WHERE owner_uid=? AND provider=? GROUP BY name ORDER BY upd DESC LIMIT 50",
                (uid or "", vp_provider())).fetchall()
        return self._send_json([r["name"] for r in rows])

    def _list_speaker_groups(self, query: dict):
        """本人声纹库的分组（姓名 + 模版数），给会议详情里「从声纹库选择」下拉用。

        templates 只数真正有 voiceprint_id 的模版行：只有姓名的预设行（preset=1）
        和自动占位行不算模版，否则预设姓名会被误标成「1 个模版」。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, _ = ident
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT name, SUM(CASE WHEN voiceprint_id<>'' THEN 1 ELSE 0 END) AS templates,"
                " SUM(CASE WHEN preset=1 THEN 1 ELSE 0 END) AS presets,"
                " MAX(updated_at) AS updated_at FROM voiceprints"
                " WHERE owner_uid=? AND provider=?"
                " GROUP BY name ORDER BY updated_at DESC LIMIT 200",
                (uid or "", vp_provider())).fetchall()
        return self._send_json([dict(r) for r in rows])

    # ---- 管理后台（仅管理员）----

    def _require_admin(self) -> bool:
        """仅管理员可用。未登录回 401，已登录但非管理员回 403。"""
        uid, _, admin = self._identity()
        if not uid or uid == "unknown":
            self._send_json({"detail": "请先登录"}, 401)
            return False
        if not admin:
            self._send_json({"detail": "仅管理员可访问"}, 403)
        return admin

    def _require_login(self):
        """已登录用户（含普通用户）；未登录回 401。返回 (uid, name, admin)。"""
        uid, name, admin = self._identity()
        if not uid or uid == "unknown":
            self._send_json({"detail": "请先登录"}, 401)
            return None
        return uid, name, admin

    def _serve_admin_page(self):
        target = WEBROOT / "admin.html"
        if not target.is_file():
            return self._send_text("管理页面未安装", 404)
        self._file_response(target, MIME[".html"])

    def _admin_overview(self):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        now = int(time.time())
        # 历史记录页与首页口径一致：所有角色（含管理员）都只统计本人的记录
        mw = " WHERE (owner_uid=? OR owner_uid='')"
        ma = [uid]
        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM meetings" + mw, ma).fetchone()["c"]
            by_status = {r["status"]: r["c"] for r in conn.execute(
                "SELECT status, COUNT(*) c FROM meetings" + mw + " GROUP BY status", ma)}
            duration = int((conn.execute(
                "SELECT COALESCE(SUM(duration),0) d FROM meetings" + mw, ma).fetchone()["d"]) or 0)
            owners = [dict(r) for r in conn.execute(
                "SELECT owner_uid, owner_name, COUNT(*) c, COALESCE(SUM(duration),0) d "
                "FROM meetings" + mw + " GROUP BY owner_uid ORDER BY c DESC LIMIT 30", ma)]
            projects = [dict(r) for r in conn.execute(
                "SELECT project, COUNT(*) c FROM meetings"
                + (mw + " AND project<>''" if mw else " WHERE project<>''")
                + " GROUP BY project ORDER BY c DESC LIMIT 30", ma)]
            daily = [dict(r) for r in conn.execute(
                "SELECT date(created_at,'unixepoch','localtime') d, COUNT(*) c FROM meetings"
                " WHERE created_at >= ? AND (owner_uid=? OR owner_uid='')"
                " GROUP BY d ORDER BY d", [now - 29 * 86400, uid])]
            by_source = {}
            for r in conn.execute(
                    "SELECT source, COUNT(*) c FROM meetings" + mw + " GROUP BY source", ma):
                by_source[norm_source(r["source"])] = r["c"]
            # 多模版后要区分「多少条声纹模版」和「多少个人」
            vp_enrolled = conn.execute(
                "SELECT COUNT(*) c FROM voiceprints WHERE enrolled_at>0 AND owner_uid=?",
                (uid,)).fetchone()["c"]
            spk_names = conn.execute(
                "SELECT COUNT(DISTINCT name) c FROM voiceprints WHERE owner_uid=?",
                (uid,)).fetchone()["c"]
        files, media_bytes, db_bytes = 0, 0, 0
        # 只统计自己会议关联的录音文件；库体积是全局信息，不下发
        with db_connect() as conn:
            arows = conn.execute(
                "SELECT audio_file FROM meetings"
                " WHERE audio_file<>'' AND (owner_uid=? OR owner_uid='')", (uid,)).fetchall()
        for r in arows:
            try:
                fp = UPLOAD_DIR / r["audio_file"]
                if fp.is_file():
                    files += 1
                    media_bytes += fp.stat().st_size
            except OSError:
                pass
        return self._send_json({
            "total": total,
            "by_status": by_status,
            "duration": duration,
            "owners": owners,
            "projects": projects,
            "by_source": by_source,
            "daily": daily,
            "voiceprints": vp_enrolled,
            "speaker_names": spk_names,
            "files": files,
            "media_bytes": media_bytes,
            "db_bytes": db_bytes,
            "admin": admin,
            "version": VERSION,
            "now": now,
        })

    def _admin_meetings(self, query: dict):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident

        def one(key: str, default: str = "") -> str:
            return str((query.get(key) or [default])[0] or "").strip()

        conds, args = [], []
        # 所有角色（含管理员）都只看自己的会议；无归属的历史记录与首页口径一致，也可查看
        conds.append("(owner_uid=? OR owner_uid='')")
        args.append(uid)
        kw_raw = one("q")
        if kw_raw:
            kw = f"%{kw_raw}%"
            conds.append("(title LIKE ? OR project LIKE ? OR owner_name LIKE ? "
                         "OR transcript LIKE ? OR report LIKE ?)")
            args += [kw] * 5
        for key in ("project", "level", "status", "source"):
            val = one(key)
            if val:
                conds.append(f"{key}=?")
                args.append(val)
        d1, d2 = one("from"), one("to")
        if d1:
            conds.append("date(created_at,'unixepoch','localtime') >= ?")
            args.append(d1)
        if d2:
            conds.append("date(created_at,'unixepoch','localtime') <= ?")
            args.append(d2)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""

        try:
            page = max(1, int(one("page", "1") or 1))
        except ValueError:
            page = 1
        try:
            size = int(one("size", "20") or 20)
        except ValueError:
            size = 20
        size = min(200, max(5, size))

        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM meetings" + where, args).fetchone()["c"]
            rows = conn.execute(
                "SELECT id, title, project, level, created_at, status, owner_uid, owner_name,"
                " duration, audio_file, source, length(transcript) tlen, length(report) rlen"
                " FROM meetings" + where + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
                args + [size, (page - 1) * size]).fetchall()

        items = []
        for r in rows:
            item = dict(r)
            name = item.get("audio_file") or ""
            size_bytes = 0
            if name:
                try:
                    fp = UPLOAD_DIR / name
                    if fp.is_file():
                        size_bytes = fp.stat().st_size
                except OSError:
                    size_bytes = 0
            item["bytes"] = size_bytes
            item["source"] = norm_source(item.get("source"))
            item["source_label"] = source_label(item["source"])
            items.append(item)
        return self._send_json({
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "items": items,
        })

    def _admin_speakers(self, query: dict):
        """声纹库：按「来源 + 账号 + 姓名」分组，一个人可以有多份模版。

        返回 {items:[组...], owners:[...], provider:当前生效来源}，每个组带 provider
        和模版明细；前端按 provider 分成「腾讯云声纹库 / 本地声纹库」两块展示。
        「引用次数」按会议说话人里出现过这个名字统计（自动命中与人工命名都算）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        # 所有角色（含管理员）只看自己名下的声纹库
        scope_sql, scope_args = " WHERE owner_uid=?", [uid]
        with db_connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, owner_uid, name, project, group_id, voiceprint_id, provider,"
                " meeting_id, seconds, enrolled_at, updated_at, preset FROM voiceprints"
                + scope_sql +
                " ORDER BY provider, owner_uid, name, enrolled_at DESC, id DESC LIMIT 2000",
                scope_args).fetchall()]
            owner_names = _known_user_names()

        usage = speaker_usage()
        # 每份模版最后一次被自动命中的会议 + 当时相似度（1.9.0 起才有流水）
        tlast = template_last_meetings()
        groups: dict[tuple, dict] = {}
        for r in rows:
            prov = str(r.get("provider") or "tencent")
            key = (prov, r["owner_uid"] or "", r["name"])
            u = usage.get((key[1], key[2])) or {}
            g = groups.get(key)
            if g is None:
                g = groups[key] = {
                    "provider": prov,
                    "owner_uid": key[1], "owner_name": owner_names.get(key[1], ""),
                    "name": r["name"], "templates": 0, "uses": int(u.get("meetings") or 0),
                    "project": "", "enrolled_project": "",
                    "updated_at": 0, "enrolled_at": 0, "last_used_at": int(u.get("last_at") or 0),
                    "legacy": False, "preset": False, "items": [],
                }
            if r["voiceprint_id"]:
                g["templates"] += 1
            if r.get("preset"):
                g["preset"] = True
            g["enrolled_at"] = max(g["enrolled_at"], r["updated_at"] or 0)
            # 注册时记的项目只用来兜底：真正要展示的是「最近一次拿他开会」的项目
            if not g["enrolled_project"] and (r["project"] or ""):
                g["enrolled_project"] = r["project"]
            if str(r["group_id"] or "").startswith("g_"):
                g["legacy"] = True
            vpid = str(r["voiceprint_id"] or "")
            g["items"].append({
                "id": r["id"], "voiceprint_id": vpid, "provider": prov,
                "project": r["project"], "meeting_id": r["meeting_id"],
                "seconds": r["seconds"], "group_id": r["group_id"],
                "enrolled_at": r["enrolled_at"], "updated_at": r["updated_at"],
                "preset": bool(r.get("preset")),
                # 这份模版最近一次被哪场会命中、当时多少分（没被用过就是 null）
                "last_meeting": tlast.get(vpid) if vpid else None,
            })

        for g in groups.values():
            u = usage.get((g["owner_uid"], g["name"])) or {}
            # 最后项目 = 最近一次在会议里用到他时，那场会所属的项目（没填就是「未分类」）
            g["project"] = (str(u.get("last_project") or "").strip()
                            or g["enrolled_project"] or "")
            # 更新时间 = 最后使用时间与模版注册时间取较晚的，并分开回传，前端可解释
            g["updated_at"] = max(g["enrolled_at"], g["last_used_at"])
            # 最后会议 = 最近一次在会议里用到他的那一场（点标题可看详情）
            mid = str(u.get("last_meeting_id") or "")
            g["last_meeting"] = ({"id": mid, "title": str(u.get("last_title") or ""),
                                  "ts": int(u.get("last_at") or 0)}
                                 if mid else None)

        items = list(groups.values())
        items.sort(key=lambda g: g["updated_at"], reverse=True)
        owners = sorted({(g["owner_uid"], g["owner_name"]) for g in items},
                        key=lambda x: x[1] or x[0])
        return self._send_json({
            "items": items,
            "owners": [{"uid": u, "name": n or "未知用户"} for u, n in owners],
            "provider": vp_provider(),
        })

    def _admin_speaker_trace(self, query: dict):
        """会议追溯：某个姓名 / 某份模版在哪些会议里被用到过，按会议时间倒序。

        - 按姓名（组）：扫该账号所有会议的 speaker_map，口径与「引用次数」一致；
          相似度取这场会里这个人自动命中的最高分，手动命名的那场没有分数（回 0，前端显示「—」）。
        - 按模版（vp_id）：直接查 vp_matches 的 voiceprint_id，精确到「这一份模版」用过哪些会议。
        普通用户只能追溯自己声纹库里的姓名/模版，且只返回自己的会议。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        owner = str((query.get("owner_uid") or [""])[0] or "").strip()
        name = str((query.get("name") or [""])[0] or "").strip()
        vp_id = str((query.get("vp_id") or [""])[0] or "").strip()
        # 所有角色（含管理员）只能追溯自己声纹库里的姓名/模版，且只返回自己的会议
        owner = uid
        if not name and not vp_id:
            return self._send_json({"detail": "缺少 name 或 vp_id"}, 400)

        def pack(r, score: float, matched_at: int = 0) -> dict:
            return {
                "id": str(r["id"] or ""),
                "title": str(r["title"] or ""),
                "project": str(r["project"] or ""),
                "level": str(r["level"] or ""),
                "created_at": int(r["created_at"] or 0),
                "duration": int(r["duration"] or 0),
                "audio_file": str(r["audio_file"] or ""),
                "source": str(r["source"] or ""),
                "status": str(r["status"] or ""),
                "owner_uid": str(r["owner_uid"] or ""),
                "owner_name": str(r["owner_name"] or ""),
                "score": round(float(score or 0), 1),
                "matched_at": int(matched_at or 0),
            }

        items: list[dict] = []
        with db_connect() as conn:
            if vp_id:
                own = conn.execute(
                    "SELECT 1 FROM voiceprints WHERE owner_uid=? AND voiceprint_id=?"
                    " LIMIT 1", (uid, vp_id)).fetchone()
                if not own:
                    return self._send_json({"detail": "无权查看该声纹"}, 403)
                extra = " AND (m.owner_uid=? OR m.owner_uid='')"
                xargs = [vp_id, uid]
                rows = conn.execute(
                    "SELECT m.id, m.title, m.project, m.level, m.created_at, m.duration,"
                    " m.audio_file, m.source, m.status, m.owner_uid, m.owner_name,"
                    " MAX(vm.score) AS score, MAX(vm.ts) AS ts"
                    " FROM vp_matches vm JOIN meetings m ON m.id=vm.meeting_id"
                    " WHERE vm.voiceprint_id=?" + extra + " GROUP BY vm.meeting_id"
                    " ORDER BY m.created_at DESC LIMIT 500", xargs).fetchall()
                items = [pack(r, r["score"], r["ts"]) for r in rows]
            else:
                scores: dict[str, float] = {}
                for r in conn.execute(
                        "SELECT meeting_id, MAX(score) s FROM vp_matches"
                        " WHERE owner_uid=? AND name=? GROUP BY meeting_id", (owner, name)):
                    scores[str(r["meeting_id"] or "")] = float(r["s"] or 0)
                rows = conn.execute(
                    "SELECT id, title, project, level, created_at, duration, audio_file,"
                    " source, status, owner_uid, owner_name, speaker_map, spk_auto"
                    " FROM meetings WHERE owner_uid=? ORDER BY created_at DESC LIMIT 3000",
                    (owner,)).fetchall()
                for r in rows:
                    try:
                        smap = json.loads(r["speaker_map"] or "{}") or {}
                    except Exception:  # noqa: BLE001
                        continue
                    names = {str(v).strip() for v in smap.values() if str(v).strip()}
                    if name not in names:
                        continue
                    score = scores.get(str(r["id"] or ""), 0)
                    if not score:
                        # 1.9.0 之前没有 vp_matches 流水，退回会议自带的 spk_auto（也记了分数）
                        try:
                            auto = json.loads(r["spk_auto"] or "{}") or {}
                        except Exception:  # noqa: BLE001
                            auto = {}
                        for info in auto.values():
                            if str((info or {}).get("name") or "").strip() == name:
                                score = float((info or {}).get("score") or 0)
                                break
                    items.append(pack(r, score))

        return self._send_json({
            "items": items,
            "name": name,
            "vp_id": vp_id,
            "owner_uid": owner,
        })

    def _admin_vp_probe(self):
        """管理员自检：声纹库是否可读、比对接口是否已开通（同时刷新缓存状态）。

        可带 ?provider=local|tencent 强制探某一侧：配置页里选了本地但还没保存时，
        点「检测本地声纹服务」也要能探到本地，而不是按旧配置去探腾讯。
        """
        if not self._require_admin():
            return
        _, q = self._current_path()
        prov = str((q.get("provider") or [""])[0] or "").strip().lower() or vp_provider()
        if prov == "local":
            out = {"ok": False, "local": True, "model": vp_local_model(),
                   "url": local_asr_base(), "templates": 0, "people": 0,
                   "ms": 0, "dim": 0, "error": ""}
            h = local_sv_health(force=True)
            if not h.get("ok"):
                out["error"] = h.get("error") or "本地声纹服务不可用"
                return self._send_json(out)
            with db_connect() as conn:
                out["templates"] = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints WHERE provider='local'"
                    " AND voiceprint_id<>''").fetchone()["c"]
                out["people"] = conn.execute(
                    "SELECT COUNT(DISTINCT owner_uid || '|' || name) c FROM voiceprints"
                    " WHERE provider='local'").fetchone()["c"]
            try:
                # 0.5 秒静音，只验证「切音频→算向量」这条链路和延迟
                t0 = time.time()
                d = local_sv_post(f"/api/sv/embed?model={quote(vp_local_model())}",
                                  b"\x00\x00" * 8000, timeout=20)
                out["ms"] = round((time.time() - t0) * 1000, 1)
                out["ok"] = bool(d.get("ok"))
                out["dim"] = int(d.get("dim") or 0)
                if not out["ok"]:
                    out["error"] = d.get("detail") or "本地声纹服务没有返回向量"
            except Exception as e:  # noqa: BLE001
                out["error"] = str(e)
            return self._send_json(out)
        out = {"ok": False, "groups": 0, "voiceprints": 0, "error": ""}
        try:
            _api_creds()
        except RuntimeError as e:
            out["error"] = str(e)
            return self._send_json(out)

        try:
            resp = tc_api("VoicePrintGroupList", {})
            out["groups"] = len([g for g in ((resp.get("Data") or {}).get("GroupIds") or [])])
        except Exception as e:  # noqa: BLE001
            out["error"] = str(e)
            return self._send_json(out)
        try:
            cnt = tc_api("VoicePrintCount", {})
            out["voiceprints"] = int(((cnt.get("Data") or {}).get("Total")) or 0)
        except Exception:  # noqa: BLE001
            pass

        st = vp_health(force=True)
        out["ok"] = bool(st.get("ok"))
        out["error"] = st.get("error") or ""
        out["checked_at"] = int(st.get("ts") or 0)
        return self._send_json(out)

    def _admin_vp_migrate(self):
        """手动重跑「旧项目声纹 → 按用户声纹」的迁移（幂等，跑过的会跳过）。"""
        if not self._require_admin():
            return
        stats = migrate_voiceprint_owners(force=True)
        return self._send_json(stats)

    # ---- 腾讯会议同步 ----

    def _tmeet_status(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        return self._send_json(tmeet_status(uid))

    def _tmeet_login_status(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        return self._send_json(tmeet_login_state(uid))

    def _tmeet_login(self):
        r = self._require_login()
        if not r:
            return
        uid, name, _ = r
        if not tmeet_ready():
            return self._send_json({"detail": "应用内未找到腾讯会议组件，请重装完整安装包"}, 400)
        return self._send_json(tmeet_login(uid, name))

    def _tmeet_logout(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        try:
            res = tmeet_logout(uid)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 500)
        return self._send_json(res)

    def _tmeet_sync(self):
        r = self._require_login()
        if not r:
            return
        uid, name, _ = r
        payload: dict = {}
        ctype = self.headers.get("Content-Type", "")
        if "application/json" in ctype:
            try:
                payload = json.loads(self._read_body() or b"{}")
            except Exception:
                payload = {}
        try:
            days = int(payload.get("days") or _tmeet_cfg_days())
        except (TypeError, ValueError):
            days = _tmeet_cfg_days()
        start_day = str(payload.get("start") or "").strip()
        end_day = str(payload.get("end") or "").strip()
        try:
            res = tmeet_sync(days=days, trigger="manual",
                             uid=uid, name=name, start_day=start_day, end_day=end_day)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 400)
        return self._send_json(res)

    def _tmeet_backfill(self):
        r = self._require_login()
        if not r:
            return
        uid, _, _ = r
        payload: dict = {}
        if "application/json" in self.headers.get("Content-Type", ""):
            try:
                payload = json.loads(self._read_body() or b"{}")
            except Exception:
                payload = {}
        try:
            res = tmeet_backfill_start(uid, str(payload.get("start") or ""))
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 400)
        return self._send_json({"ok": True, "backfill": res})

    def _tmeet_items(self, query: dict):
        r = self._require_login()
        if not r:
            return
        uid, _, admin = r
        try:
            page = max(1, int(str((query.get("page") or ["1"])[0])))
        except ValueError:
            page = 1
        size = 20
        with db_connect() as conn:
            # 腾讯会议页只展示当前登录用户自己账号的同步记录（含失败记录，方便排查授权/额度问题）
            w = (" FROM tmeet_sync t LEFT JOIN meetings m ON m.id=t.local_id"
                 " WHERE t.owner_uid=? OR (t.owner_uid='' AND m.owner_uid=?)")
            total = conn.execute("SELECT COUNT(*) c" + w, (uid, uid)).fetchone()["c"]
            rows = conn.execute(
                "SELECT t.*" + w + " ORDER BY t.synced_at DESC LIMIT ? OFFSET ?",
                (uid, uid, size, (page - 1) * size)).fetchall()
        items = []
        names = _known_user_names()
        for r in rows:
            d = dict(r)
            d["start_date"] = (time.strftime("%Y-%m-%d %H:%M", time.localtime(d["start_ts"]))
                               if d.get("start_ts") else "")
            # 管理员看全部记录时能分清归属；普通用户看到的是自己
            ou = str(d.get("owner_uid") or "")
            d["owner_name"] = names.get(ou, "") or ou
            items.append(d)
        return self._send_json({"total": total, "page": page,
                                "pages": max(1, (total + size - 1) // size),
                                "items": items})

    # ---- AI 调用统计 ----

    AI_KIND_LABEL = {"asr": "语音识别", "llm": "纪要生成", "vp": "声纹识别"}

    def _admin_ai_stats(self, query: dict):
        """近 N 天的调用量、费用、时长与失败情况，另附全量累计。

        普通用户只统计自己发起的调用（owner_uid=本人）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        try:
            days = int(str((query.get("days") or ["14"])[0]))
        except ValueError:
            days = 14
        days = max(1, min(365, days))
        now = int(time.time())
        since = now - days * 86400
        ow = "" if admin else " AND owner_uid=?"
        oarg = [] if admin else [uid]

        with db_connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) calls, COALESCE(SUM(ok),0) ok,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail,"
                " COALESCE(SUM(cost),0) cost,"
                " COALESCE(SUM(CASE WHEN unit='sec' THEN amount ELSE 0 END),0) sec,"
                " COALESCE(SUM(in_tokens),0) tin, COALESCE(SUM(out_tokens),0) tout,"
                " COALESCE(SUM(CASE WHEN unit='call' THEN amount ELSE 0 END),0) vcalls"
                " FROM ai_calls WHERE ts>=?" + ow, [since] + oarg).fetchone()
            by_kind = [dict(r) for r in conn.execute(
                "SELECT kind, COUNT(*) calls, COALESCE(SUM(cost),0) cost,"
                " COALESCE(SUM(CASE WHEN unit='sec' THEN amount ELSE 0 END),0) sec,"
                " COALESCE(SUM(in_tokens),0) tin, COALESCE(SUM(out_tokens),0) tout,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail"
                " FROM ai_calls WHERE ts>=?" + ow + " GROUP BY kind ORDER BY calls DESC",
                [since] + oarg)]
            by_action = [dict(r) for r in conn.execute(
                "SELECT kind, action, model, COUNT(*) calls, COALESCE(SUM(cost),0) cost,"
                " COALESCE(AVG(ms),0) avg_ms,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail"
                " FROM ai_calls WHERE ts>=?" + ow + " GROUP BY kind, action, model"
                " ORDER BY calls DESC LIMIT 20", [since] + oarg)]
            daily = [dict(r) for r in conn.execute(
                "SELECT date(ts,'unixepoch','localtime') d, kind, COUNT(*) calls,"
                " COALESCE(SUM(cost),0) cost FROM ai_calls WHERE ts>=?" + ow +
                " GROUP BY d, kind ORDER BY d", [since] + oarg)]
            top = [dict(r) for r in conn.execute(
                "SELECT a.meeting_id, COALESCE(NULLIF(TRIM(m.title), ''), '未命名会议') title,"
                " COUNT(*) calls, COALESCE(SUM(a.cost),0) cost, MAX(a.ts) last_ts"
                " FROM ai_calls a JOIN meetings m ON m.id=a.meeting_id"
                " WHERE a.ts>=? AND a.meeting_id<>''"
                + ("" if admin else " AND a.owner_uid=?")
                + " GROUP BY a.meeting_id ORDER BY cost DESC, calls DESC LIMIT 8",
                [since] + oarg)]
            errors = [dict(r) for r in conn.execute(
                "SELECT ts, kind, action, model, title, meeting_id, detail FROM ai_calls"
                " WHERE ok=0" + ow + " ORDER BY ts DESC LIMIT 5", oarg)]
            alltime = conn.execute(
                "SELECT COUNT(*) calls, COALESCE(SUM(cost),0) cost FROM ai_calls"
                + ("" if admin else " WHERE owner_uid=?"), oarg).fetchone()

        kinds = {k["kind"]: k for k in by_kind}
        return self._send_json({
            "days": days,
            "now": now,
            "total": dict(total),
            "by_kind": by_kind,
            "by_action": by_action,
            "daily": daily,
            "top_meetings": top,
            "recent_errors": errors,
            "all_calls": int(alltime["calls"] or 0),
            "all_cost": round(float(alltime["cost"] or 0), 6),
            "kind_labels": self.AI_KIND_LABEL,
            "pricing": {
                "asr_hour": ai_price("ASR_HOUR"),
                "vp_kcall": ai_price("VP_KCALL"),
                "llm_in": ai_price("LLM_IN"),
                "llm_out": ai_price("LLM_OUT"),
            },
            "has_kinds": sorted(kinds.keys()),
        })

    def _admin_ai_calls(self, query: dict):
        """调用明细（分页 + 筛选）。普通用户只看自己发起的调用；管理员可按用户筛选。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, me_name, admin = ident

        def one(key: str, default: str = "") -> str:
            return str((query.get(key) or [default])[0] or "").strip()

        conds, args = [], []
        kind = one("kind")
        if kind:
            conds.append("a.kind=?")
            args.append(kind)
        okv = one("ok")
        if okv in ("0", "1"):
            conds.append("a.ok=?")
            args.append(int(okv))
        try:
            days = int(one("days", "0") or 0)
        except ValueError:
            days = 0
        if days > 0:
            conds.append("a.ts>=?")
            args.append(int(time.time()) - days * 86400)

        # 时间段（精确到分钟）：前端按浏览器本地时区换算成时间戳再传上来，
        # 服务端只做数值比较 —— 免得 NAS 与手机/电脑时区不同时差出几个小时。
        def ts_arg(key: str) -> int | None:
            raw = one(key)
            if not raw:
                return None
            try:
                v = int(float(raw))
            except ValueError:
                return None
            return v if v > 0 else None

        ts_from = ts_arg("ts_from")
        ts_to = ts_arg("ts_to")
        if ts_from is not None and ts_to is not None and ts_from > ts_to:
            ts_from, ts_to = ts_to, ts_from
        if ts_from is not None:
            conds.append("a.ts>=?")
            args.append(ts_from)
        if ts_to is not None:
            conds.append("a.ts<=?")
            args.append(ts_to)

        kw = one("q")
        if kw:
            like = f"%{kw}%"
            # 标题按会议表里的「当前」名字匹配：改名后再搜旧名/新名都能命中
            conds.append("(COALESCE(NULLIF(m.title,''), a.title) LIKE ? OR a.action LIKE ?"
                         " OR a.model LIKE ? OR a.meeting_id LIKE ? OR a.detail LIKE ?)")
            args += [like] * 5
        mid = one("meeting_id")
        if mid:
            conds.append("a.meeting_id=?")
            args.append(mid)
        owner_filter = one("owner_uid")
        if owner_filter and admin:
            conds.append("a.owner_uid=?")
            args.append(owner_filter)
        if not admin:
            conds.append("a.owner_uid=?")
            args.append(uid)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        # 记账时留的 title 是当时的快照（会议名叫「未命名会议」就永远是它），
        # 展示一律以 meetings 表当前标题为准，会议被删了再退回快照。
        frm = " FROM ai_calls a LEFT JOIN meetings m ON m.id=a.meeting_id"

        try:
            page = max(1, int(one("page", "1") or 1))
        except ValueError:
            page = 1
        try:
            size = int(one("size", "20") or 20)
        except ValueError:
            size = 20
        size = min(200, max(5, size))

        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c" + frm + where, args).fetchone()["c"]
            agg = conn.execute(
                "SELECT COALESCE(SUM(a.cost),0) cost, COUNT(*) calls" + frm + where,
                args).fetchone()
            rows = conn.execute(
                "SELECT a.id, a.ts, a.kind, a.action, a.provider, a.model, a.meeting_id,"
                " CASE WHEN a.meeting_id<>'' AND m.id IS NULL THEN 1 ELSE 0 END AS meeting_deleted,"
                " COALESCE(NULLIF(m.title,''), a.title) AS title, a.owner_uid, a.ok, a.ms,"
                " a.amount, a.unit, a.in_tokens, a.out_tokens, a.cost, a.detail" + frm + where
                + " ORDER BY a.ts DESC, a.id DESC LIMIT ? OFFSET ?",
                args + [size, (page - 1) * size]).fetchall()
            if admin:
                own_rows = conn.execute(
                    "SELECT DISTINCT owner_uid FROM ai_calls"
                    " WHERE owner_uid<>'' ORDER BY owner_uid").fetchall()
            else:
                own_rows = [{"owner_uid": uid}] if uid else []
        # 显示名优先取登录名注册表（uid 1002 -> wuxuefeng），避免老数据回退成一串数字
        name_map = _known_user_names()
        if uid and me_name and _valid_user_name(uid, me_name):
            name_map[uid] = me_name
        items = []
        for r in rows:
            d = dict(r)
            d["meeting_deleted"] = bool(d.pop("meeting_deleted", 0))
            ou = str(d.get("owner_uid") or "")
            d["owner_name"] = name_map.get(ou, "") or ou
            items.append(d)
        owners = []
        for r in own_rows:
            ou = str(r["owner_uid"] or "")
            if ou:
                owners.append({"uid": ou, "name": name_map.get(ou, "") or ou})
        owners.sort(key=lambda x: (x["name"], x["uid"]))
        return self._send_json({
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "cost": round(float(agg["cost"] or 0), 6),
            "ts_from": ts_from,
            "ts_to": ts_to,
            "kind_labels": self.AI_KIND_LABEL,
            "items": items,
            "owners": owners,
        })

    def _admin_ai_call_titles(self):
        """调用明细的「会议标题」下拉数据：按创建时间倒序。

        标题取会议表当前值（改名即变），没有标题的归到「未命名会议」；
        顺带带上 id 与该会议已产生的调用条数，前端用它区分同名会议、也可显示条数。
        普通用户只返回自己的会议（只统计自己的调用条数）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        with db_connect() as conn:
            if admin:
                rows = conn.execute(
                    "SELECT m.id, COALESCE(NULLIF(TRIM(m.title), ''), '未命名会议') AS title,"
                    " m.created_at, COUNT(a.id) AS calls"
                    " FROM meetings m LEFT JOIN ai_calls a ON a.meeting_id=m.id"
                    " GROUP BY m.id ORDER BY m.created_at DESC, m.id DESC LIMIT 2000").fetchall()
            else:
                rows = conn.execute(
                    "SELECT m.id, COALESCE(NULLIF(TRIM(m.title), ''), '未命名会议') AS title,"
                    " m.created_at, COUNT(a.id) AS calls"
                    " FROM meetings m LEFT JOIN ai_calls a ON a.meeting_id=m.id AND a.owner_uid=?"
                    " WHERE (m.owner_uid=? OR m.owner_uid='')"
                    " GROUP BY m.id ORDER BY m.created_at DESC, m.id DESC LIMIT 2000",
                    (uid, uid)).fetchall()
        return self._send_json({"items": [dict(r) for r in rows]})

    def _admin_logs(self, query):
        """运行日志：只读读取 server.log（服务输出）或 info.log（启动脚本启停记录）末尾若干行。"""
        if not self._require_admin():
            return
        fname = (query.get("file") or ["server.log"])[0]
        if fname not in ("server.log", "info.log"):
            return self._send_json({"detail": "只支持 server.log 与 info.log"}, 400)
        try:
            n = int((query.get("lines") or ["300"])[0])
        except Exception:
            n = 300
        n = max(20, min(1000, n))
        if fname == "server.log":
            path = DATA_DIR / "logs" / "server.log"
        else:
            app_var = (os.environ.get("APP_VAR") or "").strip() or str(DATA_DIR.parent)
            path = Path(app_var) / "info.log"
        if not path.exists():
            return self._send_json({"ok": True, "file": fname, "path": str(path),
                                    "exists": False, "size": 0, "mtime": None, "lines": []})
        st = path.stat()
        start = max(0, st.st_size - 256 * 1024)
        with open(path, "rb") as f:
            f.seek(start)
            data = f.read()
        raw = data.decode("utf-8", "replace").splitlines()
        if start > 0 and raw:
            raw = raw[1:]   # 从中间开始读时第一行可能被截断，丢掉
        lines = [parse_log_line(x) for x in raw[-n:]]
        return self._send_json({"ok": True, "file": fname, "path": str(path), "exists": True,
                                "size": st.st_size, "mtime": st.st_mtime, "lines": lines})

    def _admin_add_speaker(self):
        """新增一条「只有姓名、没有声纹模版」的预设姓名（1.16.0）。

        预设姓名记在当前管理员自己的声纹库里，provider 跟所选区块一致（默认当前生效来源）。
        用途：
          · 会议详情「说话人」里可以直接从声纹库下拉选这些预设姓名，选中保存时正式注册一份模版；
          · 生成会议纪要时把所有姓名带进提示词，供 AI 纠正同音/近音的人名转写。
        """
        ident = self._require_login()
        if not ident:
            return
        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        name = str(payload.get("name") or "").strip()
        prov = str(payload.get("provider") or "").strip().lower()
        if prov not in ("tencent", "local"):
            prov = vp_provider()
        if not name:
            return self._send_json({"detail": "请填写姓名"}, 400)
        if len(name) > 40:
            return self._send_json({"detail": "姓名太长了（最多 40 个字）"}, 400)
        if re.search(r"[\x00-\x1f\x7f]", name):
            return self._send_json({"detail": "姓名里不能有控制字符"}, 400)
        uid, _, _ = self._identity()
        uid = uid or ""
        with db_connect() as conn:
            dup = conn.execute(
                "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=? AND provider=? LIMIT 1",
                (uid, name, prov)).fetchone()
            if dup:
                return self._send_json(
                    {"detail": f"「{name}」已经在{('本地' if prov == 'local' else '腾讯云')}声纹库里了"},
                    400)
            now = int(time.time())
            conn.execute(
                "INSERT INTO voiceprints"
                " (owner_uid, name, project, group_id, voiceprint_id, meeting_id,"
                "  seconds, updated_at, enrolled_at, provider, preset)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                (uid, name, "", "", "", "", 0.0, now, 0, prov))
        print(f"[admin] preset name added: {name!r} provider={prov} owner={uid!r}", flush=True)
        return self._send_json({"ok": True, "name": name, "provider": prov, "owner_uid": uid})

    def _admin_delete_speaker(self):
        """删除声纹：带 id 删单份模版，带 name 删整组（同名所有模版）。

        云端 VoicePrintId 一并删掉，否则库里清空了、云端还在，之后的会议仍会被它命中。
        云端删除失败不阻断本地删除，但把原因回给前端，方便去控制台手工清理。
        """
        ident = self._require_login()
        if not ident:
            return
        uid, _, admin = ident
        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        owner_uid = str(payload.get("owner_uid") or "").strip()
        name = str(payload.get("name") or "").strip()
        prov = str(payload.get("provider") or "").strip().lower()
        try:
            vp_id = int(payload.get("id") or 0)
        except (TypeError, ValueError):
            vp_id = 0
        if not vp_id and not name:
            return self._send_json({"detail": "缺少 id 或姓名"}, 400)
        # 所有角色（含管理员）只能操作自己声纹库里的记录（忽略传入的 owner_uid）
        owner_uid = uid

        with db_connect() as conn:
            if vp_id:
                rows = conn.execute(
                    "SELECT id, owner_uid, group_id, voiceprint_id, name, provider FROM voiceprints"
                    " WHERE id=?", (vp_id,)).fetchall()
            elif owner_uid:
                if prov:
                    rows = conn.execute(
                        "SELECT id, owner_uid, group_id, voiceprint_id, name, provider"
                        " FROM voiceprints WHERE owner_uid=? AND name=? AND provider=?",
                        (owner_uid, name, prov)).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, owner_uid, group_id, voiceprint_id, name, provider"
                        " FROM voiceprints WHERE owner_uid=? AND name=?", (owner_uid, name)).fetchall()
            elif prov:
                rows = conn.execute(
                    "SELECT id, owner_uid, group_id, voiceprint_id, name, provider FROM voiceprints"
                    " WHERE owner_uid='' AND name=? AND provider=?", (name, prov)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, owner_uid, group_id, voiceprint_id, name, provider FROM voiceprints"
                    " WHERE owner_uid='' AND name=?", (name,)).fetchall()
        if not rows:
            return self._send_json({"detail": "记录不存在"}, 404)
        if any(str(r["owner_uid"] or "") != uid for r in rows):
            return self._send_json({"detail": "无权删除该声纹"}, 403)

        cloud_err = ""
        # 只有腾讯云模版才需要删云端；本地模版（provider='local'）删行即可
        need_creds = any(r["provider"] != "local" and (r["voiceprint_id"] or "") for r in rows)
        if need_creds:
            try:
                _api_creds()
            except RuntimeError as e:
                cloud_err = str(e)
        if not cloud_err:
            for r in rows:
                if r["provider"] == "local" or not r["voiceprint_id"]:
                    continue
                try:
                    voiceprint_delete(r["group_id"] or "", r["voiceprint_id"])
                except Exception as e:  # noqa: BLE001
                    cloud_err = str(e)
                    print(f"[admin] cloud delete {r['voiceprint_id']} failed: {e}", flush=True)

        with db_connect() as conn:
            conn.executemany("DELETE FROM voiceprints WHERE id=?", [(r["id"],) for r in rows])
            # 1.9.0：删掉最后一份模版后，这个组不该再出现在列表里——顺手清掉只剩姓名、
            # 没注册成功的占位行（preset=0 的自动占位），不然组还在、模版数却是 0。
            # 1.16.0：管理员「新增」的预设姓名（preset=1）要保留，删掉最后一份模版后它回到
            # 「仅姓名、无声纹模版」的预设状态；只有连预设行也被删掉（或本来就没有预设）才移除分组。
            # 云端 group 本身不删：里面可能还有本机没登记过的声纹，删组会连它们一起清掉。
            gone = set()
            kept_preset = set()
            for r in rows:
                g_owner = str(r["owner_uid"] or "")
                g_name = str(r["name"] or "")
                g_prov = str(r["provider"] or "tencent")
                left = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints WHERE owner_uid=? AND name=?"
                    " AND provider=?", (g_owner, g_name, g_prov)).fetchone()["c"]
                if left:
                    has_tpl = conn.execute(
                        "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=?"
                        " AND provider=? AND voiceprint_id<>'' LIMIT 1",
                        (g_owner, g_name, g_prov)).fetchone()
                    if has_tpl:
                        continue
                    has_preset = conn.execute(
                        "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=?"
                        " AND provider=? AND preset=1 LIMIT 1",
                        (g_owner, g_name, g_prov)).fetchone()
                    if has_preset:
                        kept_preset.add(g_name)
                        continue
                conn.execute("DELETE FROM voiceprints WHERE owner_uid=? AND name=?"
                             " AND voiceprint_id='' AND preset=0 AND provider=?",
                             (g_owner, g_name, g_prov))
                left2 = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints WHERE owner_uid=? AND name=?"
                    " AND provider=?", (g_owner, g_name, g_prov)).fetchone()["c"]
                if not left2:
                    gone.add(g_name)
        print(f"[admin] voiceprint removed: rows={len(rows)} owner={owner_uid!r} name={name!r}"
              f" id={vp_id} cloud_error={cloud_err!r} groups_removed={sorted(gone)!r}"
              f" presets_kept={sorted(kept_preset)!r}",
              flush=True)
        return self._send_json({"ok": True, "deleted": len(rows), "cloud_error": cloud_err,
                                "groups_removed": sorted(gone),
                                "presets_kept": sorted(kept_preset)})

    def _get_config(self):
        # 1.16.6：配置视图含模型名、服务地址等信息，只有登录后才会用到（参数配置页），
        # 首页不读取它，所以这里统一要求登录。
        if not self._require_login():
            return None
        _, _, admin = self._identity()
        sid = (CFG.get("TC_API_SECRETID") or "").strip()
        skey = (CFG.get("TC_API_SECRETKEY") or "").strip()
        sdk = (CFG.get("TC_SDKAPPID") or "").strip()
        sdk_key = (CFG.get("TC_SECRETKEY") or "").strip()
        llm = (CFG.get("LLM_API_KEY") or "").strip()
        # 普通用户也可以打开「参数配置」页，但只读：下面返回完整配置视图时，
        # 不会下发任何明文凭据（密钥只有尾号与是否已配置），前端也会锁定所有控件。
        override_keys: list[str] = []
        if OVERRIDE_FILE.exists():
            try:
                override_keys = sorted((json.loads(
                    OVERRIDE_FILE.read_text(encoding="utf-8")) or {}).keys())
            except Exception:
                override_keys = []
        data = {
            "admin": admin,
            # 实时识别总开关
            "rt_enabled": rt_enabled(),
            # 录音识别（腾讯云 TRTC 应用）
            "sdkappid": sdk,
            "sdk_configured": bool(sdk and sdk_key),
            "sdk_secret_tail": sdk_key[-4:] if sdk_key else "",
            # 声纹（账号级 API 密钥）
            "api_configured": bool(sid and skey),
            # 1.16.6：SecretId 与 SecretKey 一样不再明文下发，只给尾号用于显示「已配置」。
            # 保存时输入框留空即表示不修改（见 _save_config），所以不需要回填原值。
            "secretid_tail": sid[-4:] if sid else "",
            "secretkey_tail": skey[-4:] if skey else "",
            # 当前声纹来源（1.11.5）：tencent / local
            "vp_provider": vp_provider(),
            "threshold": vp_threshold(),
            "vp_threshold_tc": float(CFG.get("VP_THRESHOLD", "70") or 70),
            "vp_local_model": vp_local_model(),
            "vp_local_threshold": float(CFG.get("VP_LOCAL_THRESHOLD", "55") or 55),
            "vp_local_health": (local_sv_health()
                                if (vp_provider() == "local" or _SV_HEALTH["at"])
                                else {"ok": None}),
            # 引擎与模型
            "rt_engine": CFG.get("TC_RT_ENGINE", "bigmodel"),
            "engine": CFG.get("TC_ENGINE", "bigmodel"),
            "language": CFG.get("TC_LANGUAGE", "zh"),
            # 识别来源（1.11.0）：tencent / local
            "rt_provider": asr_provider("rt"),
            "off_provider": asr_provider("off"),
            "local_url": local_asr_base(),
            "local_model": local_asr_model(),
            "local_diarize": local_diarize_enabled(),
            "local_diarize_model": local_diarize_model(),
            # Qwen（阿里云百炼，1.12.0）
            "qwen_configured": bool(qwen_api_key()),
            "qwen_key_tail": qwen_api_key()[-4:] if qwen_api_key() else "",
            "qwen_base_url": qwen_base_url(),
            "qwen_ws_url": qwen_ws_url(),
            "qwen_model_off": qwen_model("off"),
            "qwen_model_rt": qwen_model("rt"),
            "qwen_diarize": qwen_diarize_enabled(),
            "qwen_speaker_count": str(CFG.get("QWEN_SPEAKER_COUNT", "0") or "0"),
            "qwen_language": str(CFG.get("QWEN_LANGUAGE", "zh") or "zh"),
            # 只有真的在用本地识别（或已经探过一次）才去探活，避免打开后台白等 4 秒
            "local_health": ({k: v for k, v in local_asr_health().items() if k != "at"}
                             if (_LOCAL_HEALTH["at"] or asr_provider("rt") == "local"
                                 or asr_provider("off") == "local")
                             else {"ok": None}),
            "llm_base_url": CFG.get("LLM_BASE_URL", ""),
            "llm_model": CFG.get("LLM_MODEL", ""),
            "llm_configured": bool(llm),
            "llm_provider": llm_provider(),
            "wb_llm_base_url": wb_llm_base(),
            "wb_llm_model": wb_llm_model(),
            "wb_llm_configured": bool(wb_llm_token()),
            "wb_llm_token_tail": (wb_llm_token()[-4:] if wb_llm_token() else ""),
            "llm_active_configured": bool(wb_llm_token() if llm_provider() == "workbuddy" else llm),
            # 费用估算单价（元/小时、元/千次、元/百万 token）
            "ai_price": {
                "asr_hour": ai_price("ASR_HOUR"),
                "vp_kcall": ai_price("VP_KCALL"),
                "llm_in": ai_price("LLM_IN"),
                "llm_out": ai_price("LLM_OUT"),
                "qwen_off_in": ai_price("QWEN_OFF_IN"),
                "qwen_off_out": ai_price("QWEN_OFF_OUT"),
                "qwen_rt_in": ai_price("QWEN_RT_IN"),
                "qwen_rt_out": ai_price("QWEN_RT_OUT"),
            },
            # 诊断
            "override_keys": override_keys,
            "override_path": str(OVERRIDE_FILE),
            "version": VERSION,
        }
        data["voiceprint"] = (bool(local_sv_health().get("ok")) if vp_provider() == "local"
                              else bool(sid and skey))
        data["threshold"] = vp_threshold()
        if not admin:
            # 普通用户只读视图：去掉服务器路径，只保留模型/链路等展示用信息。
            # （凭据对所有角色都只下发尾号，无需在这里另行清空。）
            data["override_path"] = ""
            data["override_keys"] = []
        return self._send_json(data)

    # 管理页允许在线修改的键
    CONFIG_KEYS = ("TC_SDKAPPID", "TC_SECRETKEY", "TC_API_SECRETID", "TC_API_SECRETKEY",
                   "VP_THRESHOLD", "VP_PROVIDER", "VP_LOCAL_MODEL", "VP_LOCAL_THRESHOLD",
                   "RT_ENABLED", "TC_RT_ENGINE", "TC_ENGINE", "TC_LANGUAGE",
                   "ASR_RT_PROVIDER", "ASR_OFF_PROVIDER", "ASR_LOCAL_URL", "ASR_LOCAL_MODEL",
                   "ASR_LOCAL_DIARIZE", "ASR_LOCAL_DIARIZE_MODEL",
                   "QWEN_API_KEY", "QWEN_BASE_URL", "QWEN_MODEL_OFF", "QWEN_MODEL_RT",
                   "QWEN_DIARIZE", "QWEN_SPEAKER_COUNT", "QWEN_LANGUAGE",
                   "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                   "LLM_PROVIDER", "WB_LLM_BASE_URL", "WB_LLM_TOKEN", "WB_LLM_MODEL",
                   "AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                   "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT",
                   "AI_PRICE_QWEN_OFF_IN", "AI_PRICE_QWEN_OFF_OUT",
                   "AI_PRICE_QWEN_RT_IN", "AI_PRICE_QWEN_RT_OUT",
                   "TMEET_AUTO_SYNC", "TMEET_SYNC_HOUR", "TMEET_SYNC_DAYS")

    def _save_config(self):
        _, _, admin = self._identity()
        if not admin:
            return self._send_json({"detail": "只有管理员能改配置"}, 403)
        ctype = self.headers.get("Content-Type", "")
        body = self._read_body()
        if "application/json" in ctype:
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        else:
            payload = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        patch = {}
        for key in self.CONFIG_KEYS:
            val = payload.get(key)
            if val is not None and str(val).strip():
                patch[key] = str(val).strip()
        if not patch:
            return self._send_json({"detail": "没有要修改的配置"}, 400)

        if "ASR_LOCAL_DIARIZE" in patch:
            patch["ASR_LOCAL_DIARIZE"] = (
                "1" if patch["ASR_LOCAL_DIARIZE"].strip().lower() in _TRUTHY else "0")
        if "ASR_LOCAL_DIARIZE_MODEL" in patch:
            patch["ASR_LOCAL_DIARIZE_MODEL"] = (
                re.sub(r"[^A-Za-z0-9._-]", "", patch["ASR_LOCAL_DIARIZE_MODEL"]) or "wespeaker")
        if "QWEN_DIARIZE" in patch:
            patch["QWEN_DIARIZE"] = (
                "1" if patch["QWEN_DIARIZE"].strip().lower() in _TRUTHY else "0")
        if "QWEN_BASE_URL" in patch:
            u = patch["QWEN_BASE_URL"].strip().rstrip("/")
            if not u.lower().startswith(("http://", "https://")):
                return self._send_json({"detail": "Qwen 接口地址必须以 http:// 或 https:// 开头"}, 400)
            patch["QWEN_BASE_URL"] = u
        if "QWEN_MODEL_OFF" in patch:
            patch["QWEN_MODEL_OFF"] = (
                re.sub(r"[^A-Za-z0-9._-]", "", patch["QWEN_MODEL_OFF"])
                or "qwen-audio-3.1-asr-flash-filetrans")
        if "QWEN_MODEL_RT" in patch:
            patch["QWEN_MODEL_RT"] = (
                re.sub(r"[^A-Za-z0-9._-]", "", patch["QWEN_MODEL_RT"])
                or "qwen-audio-3.1-asr-flash-streaming")
        if "QWEN_SPEAKER_COUNT" in patch:
            try:
                n = int(str(patch["QWEN_SPEAKER_COUNT"]).strip() or "0")
            except ValueError:
                return self._send_json({"detail": "预估说话人数应为 0（自动）或 2~100 的整数"}, 400)
            if n != 0 and not 2 <= n <= 100:
                return self._send_json({"detail": "预估说话人数应为 0（自动）或 2~100 的整数"}, 400)
            patch["QWEN_SPEAKER_COUNT"] = str(n)
        if "QWEN_LANGUAGE" in patch:
            lang = re.sub(r"[^A-Za-z0-9_,-]", "", patch["QWEN_LANGUAGE"].strip())
            patch["QWEN_LANGUAGE"] = lang or "auto"
        if "VP_THRESHOLD" in patch:
            try:
                thr = float(patch["VP_THRESHOLD"])
            except ValueError:
                return self._send_json({"detail": "声纹阈值必须是数字"}, 400)
            if not 50 <= thr <= 99:
                return self._send_json({"detail": "声纹阈值应在 50~99 之间"}, 400)
            patch["VP_THRESHOLD"] = str(int(thr)) if thr.is_integer() else str(thr)
        if "VP_PROVIDER" in patch:
            v = patch["VP_PROVIDER"].strip().lower()
            if v not in ("tencent", "local"):
                return self._send_json({"detail": "声纹来源只能是 tencent 或 local"}, 400)
            patch["VP_PROVIDER"] = v
        if "VP_LOCAL_MODEL" in patch:
            patch["VP_LOCAL_MODEL"] = (re.sub(r"[^A-Za-z0-9._-]", "", patch["VP_LOCAL_MODEL"])
                                       or "wespeaker")
        if "VP_LOCAL_THRESHOLD" in patch:
            try:
                thr = float(patch["VP_LOCAL_THRESHOLD"])
            except ValueError:
                return self._send_json({"detail": "本地声纹阈值必须是数字"}, 400)
            if not 30 <= thr <= 95:
                return self._send_json({"detail": "本地声纹阈值应在 30~95 之间（对应余弦 0.30~0.95）"}, 400)
            patch["VP_LOCAL_THRESHOLD"] = str(int(thr)) if thr.is_integer() else str(thr)
        if "RT_ENABLED" in patch:
            v = patch["RT_ENABLED"].strip().lower()
            patch["RT_ENABLED"] = "1" if v in _TRUTHY else "0"
        for key in ("ASR_RT_PROVIDER", "ASR_OFF_PROVIDER"):
            if key in patch:
                v = patch[key].strip().lower()
                if v == "wb":
                    v = "workbuddy"
                allowed = ("tencent", "local", "qwen", "workbuddy")
                if v not in allowed:
                    tip = ("实时识别来源只能是 tencent、local、qwen 或 workbuddy"
                           if key == "ASR_RT_PROVIDER"
                           else "整段识别来源只能是 tencent、local、qwen 或 workbuddy")
                    return self._send_json({"detail": tip}, 400)
                patch[key] = v
        if "ASR_LOCAL_URL" in patch and not patch["ASR_LOCAL_URL"].lower().startswith(
                ("http://", "https://")):
            return self._send_json({"detail": "本地识别地址必须以 http:// 或 https:// 开头"}, 400)
        if "ASR_LOCAL_MODEL" in patch:
            patch["ASR_LOCAL_MODEL"] = re.sub(r"[^A-Za-z0-9._-]", "", patch["ASR_LOCAL_MODEL"]) or "paraformer"
        if "LLM_BASE_URL" in patch and not patch["LLM_BASE_URL"].lower().startswith(
                ("http://", "https://")):
            return self._send_json({"detail": "LLM 接口地址必须以 http:// 或 https:// 开头"}, 400)
        if "LLM_PROVIDER" in patch:
            v = patch["LLM_PROVIDER"].strip().lower()
            if v in ("wb", "workbuddy"):
                patch["LLM_PROVIDER"] = "workbuddy"
            elif v in ("", "api", "openai"):
                patch["LLM_PROVIDER"] = "api"
            else:
                return self._send_json({"detail": "纪要来源只能是 api 或 workbuddy"}, 400)
        if "WB_LLM_BASE_URL" in patch:
            u = patch["WB_LLM_BASE_URL"].strip().rstrip("/")
            if not u:
                patch["WB_LLM_BASE_URL"] = "http://127.0.0.1:23882"
            elif not u.lower().startswith(("http://", "https://")):
                return self._send_json({"detail": "WorkBuddy 中继地址必须以 http:// 或 https:// 开头"}, 400)
            else:
                patch["WB_LLM_BASE_URL"] = u
        if "WB_LLM_MODEL" in patch:
            patch["WB_LLM_MODEL"] = (
                re.sub(r"[^A-Za-z0-9._:/-]", "", patch["WB_LLM_MODEL"].strip())
                or "deepseek-v4.1-flash")
        if "WB_LLM_TOKEN" in patch:
            patch["WB_LLM_TOKEN"] = patch["WB_LLM_TOKEN"].strip()
        if "TC_SDKAPPID" in patch and not patch["TC_SDKAPPID"].isdigit():
            return self._send_json({"detail": "SDKAppID 应该是纯数字"}, 400)
        for key in ("AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                    "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT",
                    "AI_PRICE_QWEN_OFF_IN", "AI_PRICE_QWEN_OFF_OUT",
                    "AI_PRICE_QWEN_RT_IN", "AI_PRICE_QWEN_RT_OUT"):
            if key in patch:
                try:
                    val = float(patch[key])
                except ValueError:
                    return self._send_json({"detail": f"{key} 必须是数字"}, 400)
                if not 0 <= val <= 100000:
                    return self._send_json({"detail": f"{key} 超出合理范围（0~100000）"}, 400)
                patch[key] = str(val)

        if "TMEET_SYNC_HOUR" in patch:
            try:
                h = int(patch["TMEET_SYNC_HOUR"])
            except ValueError:
                return self._send_json({"detail": "同步时间应是 0~23 的整数"}, 400)
            if not 0 <= h <= 23:
                return self._send_json({"detail": "同步时间应是 0~23 的整数"}, 400)
            patch["TMEET_SYNC_HOUR"] = str(h)
        if "TMEET_SYNC_DAYS" in patch:
            try:
                d = int(patch["TMEET_SYNC_DAYS"])
            except ValueError:
                return self._send_json({"detail": "同步天数应是 1~90 的整数"}, 400)
            if not 1 <= d <= 90:
                return self._send_json({"detail": "同步天数应是 1~90 的整数"}, 400)
            patch["TMEET_SYNC_DAYS"] = str(d)
        if "TMEET_AUTO_SYNC" in patch:
            v = patch["TMEET_AUTO_SYNC"].lower()
            patch["TMEET_AUTO_SYNC"] = "on" if v in ("on", "1", "true", "yes") else "off"

        current = {}
        if OVERRIDE_FILE.exists():
            try:
                current = json.loads(OVERRIDE_FILE.read_text(encoding="utf-8")) or {}
            except Exception:
                current = {}
        current.update(patch)
        try:
            tmp = OVERRIDE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(OVERRIDE_FILE)
        except OSError as e:
            return self._send_json({"detail": f"写入配置失败: {e}"}, 500)
        CFG.update(patch)
        _SV_HEALTH["at"] = 0.0   # 切了来源/模型，下次重新探本地声纹服务
        print(f"[config] updated keys: {sorted(patch)}", flush=True)
        sid = (CFG.get("TC_API_SECRETID") or "").strip()
        return self._send_json({
            "ok": True,
            "updated": sorted(patch),
            "api_configured": bool(sid and (CFG.get("TC_API_SECRETKEY") or "").strip()),
            "secretid_tail": sid[-4:] if sid else "",
        })

    # ---- 本地实时识别：浏览器推 PCM 分片，这里转给 asr-lab ----

    def _check_live_sid(self, sid: str) -> str | None:
        """核对推流 sid 的归属；通过返回当前 uid，否则返回 None（已回错误响应）。

        - 已登记的 sid：必须是签发它的用户本人（或管理员），否则 403；
        - 未登记的 sid：只有本地识别通道放行。本地通道的会话保存在 speech-lab 容器里，
          本应用重启后登记表会清空，而重启前开始的录音仍在正常推流，不能把它们打断；
          且本地通道的 sid 是 32 位随机值，speech-lab 对未知 sid 只会新建一个空会话，
          无法借此影响别人的录音。其余通道（Qwen / WorkBuddy）的会话只存在于本进程，
          未登记即不存在，一律拒绝。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        owner = live_sid_owner(sid)
        if owner is not None:
            if admin or owner == uid:
                return uid
            self._log_denied("asr/live", uid, f"sid 归属不符（owner={owner}）")
            self._send_json({"detail": "无权操作该识别会话"}, 403)
            return None
        local_channel = (asr_provider("rt") == "local" and not self._is_forwarded_sid(sid))
        if local_channel:
            return uid
        self._log_denied("asr/live", uid, "未登记的 sid")
        self._send_json({"detail": "识别会话已失效，请重新开始录音"}, 403)
        return None

    def _is_forwarded_sid(self, sid: str) -> bool:
        """该 sid 是否属于经本应用转发、且本进程持有状态的通道。"""
        with _QWEN_LIVE_LOCK:
            if sid in _QWEN_LIVE:
                return True
        with _WB_LIVE_LOCK:
            return sid in _WB_LIVE_SIDS

    def _log_denied(self, what: str, uid: str, why: str) -> None:
        print(f"[denied] {what} uid={uid} {why}", flush=True)

    def _asr_live(self):
        """POST /api/asr/live?sid=…  body=裸 PCM(s16le/16k/单声道)"""
        _, query = self._current_path()
        sid = (query.get("sid") or [""])[0].strip()
        if not sid:
            return self._send_json({"detail": "缺少 sid"}, 400)
        if not self._check_live_sid(sid):
            return None
        try:
            body = self._read_body()
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 413)
        # 正在跑的 Qwen / WorkBuddy 会话按 sid 路由（录到一半改配置也不会串通道）
        with _QWEN_LIVE_LOCK:
            is_qwen = sid in _QWEN_LIVE
        with _WB_LIVE_LOCK:
            is_wb = sid in _WB_LIVE_SIDS
        if (is_wb or asr_provider("rt") == "workbuddy") and not is_qwen:
            try:
                d = wb_asr_http("POST", f"/api/v1/asr/live/push?sid={quote(sid)}",
                                raw=body, timeout=30)
            except Exception as e:  # noqa: BLE001
                with _WB_LIVE_LOCK:
                    _WB_LIVE_SIDS.discard(sid)
                return self._send_json({"detail": str(e)}, 502)
            return self._send_json(d)
        if is_qwen or asr_provider("rt") == "qwen":
            try:
                sess = qwen_live_get(sid)
                d = sess.push(body)
            except Exception as e:  # noqa: BLE001
                with _QWEN_LIVE_LOCK:
                    old = _QWEN_LIVE.pop(sid, None)
                if old is not None:
                    try:
                        old.close()
                    except Exception:  # noqa: BLE001
                        pass
                _QWEN_SID_MEETING.pop(sid, None)
                return self._send_json({"detail": str(e)}, 502)
            return self._send_json(d)
        if asr_provider("rt") != "local":
            return self._send_json({"detail": "实时识别来源不是「本地」或「Qwen」，无需推流"}, 409)
        try:
            d = local_asr_post(
                f"/api/live?sid={quote(sid)}&model={quote(local_asr_model())}",
                body, timeout=120)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)
        return self._send_json(d)

    def _asr_live_end(self):
        """POST /api/asr/live/end?sid=… 收尾，返回最后几句。"""
        _, query = self._current_path()
        sid = (query.get("sid") or [""])[0].strip()
        if not sid:
            return self._send_json({"detail": "缺少 sid"}, 400)
        if not self._check_live_sid(sid):
            return None
        # 会话收尾后登记表里这条归属不再需要
        release_live_sid(sid)
        with _QWEN_LIVE_LOCK:
            is_qwen = sid in _QWEN_LIVE
        with _WB_LIVE_LOCK:
            is_wb = sid in _WB_LIVE_SIDS
            _WB_LIVE_SIDS.discard(sid)
        if (is_wb or asr_provider("rt") == "workbuddy") and not is_qwen:
            try:
                d = wb_asr_http("POST", f"/api/v1/asr/live/end?sid={quote(sid)}",
                                raw=b"", timeout=20)
            except Exception as e:  # noqa: BLE001
                return self._send_json({"ok": False, "detail": str(e), "lines": [], "text": ""}, 502)
            return self._send_json(d)
        if is_qwen or asr_provider("rt") == "qwen":
            return self._send_json(qwen_live_end(sid))
        try:
            d = local_asr_post(f"/api/live/end?sid={quote(sid)}", b"", timeout=60)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)
        return self._send_json(d)

    def _fetch(self, meeting_id: str):
        with db_connect() as conn:
            return conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()

    def _can_access(self, row, uid: str, admin: bool) -> bool:
        """能否访问这场会议。

        - 未登录（uid 为空或 unknown）：一律不可访问。归属为空的旧记录也只对已登录用户开放，
          否则所有未登录请求会共用同一个「匿名所有者」，彼此可见。
        - 管理员可访问全部；普通用户只能访问自己的会议（含归属为空的旧记录）。
          管理员跨用户访问是既定行为，本次未改动。
        """
        if not uid or uid == "unknown":
            return False
        return admin or row["owner_uid"] in ("", uid)

    def _get_meeting(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        data = dict(row)
        data["source"] = norm_source(data.get("source"))
        data["source_label"] = source_label(data["source"])
        data["segments"] = parse_transcript_lines(row["transcript"])
        return self._send_json(data)

    def _live_state(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        return self._send_json({
            "id": row["id"],
            "status": row["status"],
            "live_text": row["live_text"] or "",
            "error": row["error"] or "",
            "duration": row["duration"],
        })

    def _delete_meeting(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权删除该会议"}, 403)
        with db_connect() as conn:
            conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
        for p in UPLOAD_DIR.glob(f"{meeting_id}*"):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
        return self._send_json({"ok": True})

    def _ai_edit_report(self, meeting_id: str):
        """会议纪要 AI 编辑（1.16.0）：只接收当前编辑框里的纪要文本 + 一条修改指令，
        只返回改写后的文本，不写库、不改会议其他字段。

        前端拿到结果先展示红删绿增 diff，用户点「应用到文本」再点「保存纪要」才走现有 update 落盘。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)
        if row["status"] in ("pending", "transcribing", "summarizing"):
            return self._send_json(
                {"detail": "正在识别/生成纪要，等它跑完再用 AI 修改"}, 409)
        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        if not isinstance(payload, dict):
            return self._send_json({"detail": "请求体格式不正确"}, 400)
        text = str(payload.get("text") or "").replace("\r\n", "\n")
        ins = str(payload.get("instruction") or "").strip()
        if not text.strip():
            return self._send_json({"detail": "纪要内容为空，没有可修改的文本"}, 400)
        if len(text) > 200_000:
            return self._send_json({"detail": "纪要太长（上限 20 万字），请分段修改"}, 400)
        if len(ins) > 500:
            return self._send_json({"detail": "修改指令太长（最多 500 字）"}, 400)

        g = guard_ai_edit_instruction(ins)
        if not g["ok"]:
            return self._send_json({"ok": False, "stage": "guard",
                                    "kind": g["kind"], "message": g["msg"]})

        user_msg = (
            "<纪要原文>\n" + text + "\n</纪要原文>\n\n"
            "修改指令：" + ins + "\n\n"
            "请只输出修改后的完整纪要正文（Markdown），不要任何解释："
        )
        with ai_bind(meeting_id):
            try:
                raw = llm_complete(AI_EDIT_PROMPT, user_msg, "纪要 AI 编辑",
                                   temperature=0.2, timeout=300,
                                   est_in_chars=len(text) + len(ins))
            except Exception as e:  # noqa: BLE001
                return self._send_json({"ok": False, "stage": "ai",
                                        "message": "AI 修改失败：" + str(e)}, 502)

        st = strip_ai_chatter(raw)
        v = validate_ai_edit_output(text, st["text"])
        if not v["ok"]:
            return self._send_json({"ok": False, "stage": "output", "message": v["msg"]})
        unchanged = st["text"].strip() == text.strip()
        return self._send_json({"ok": True, "text": st["text"],
                                "cleaned": st["cleaned"], "unchanged": unchanged})

    def _update_meeting(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        payload: dict = {}
        if "application/json" in ctype:
            payload = json.loads(self._read_body() or b"{}")
        else:
            body = self._read_body()
            fields, _ = parse_multipart(body, ctype) if "multipart" in ctype else ({}, {})
            payload = fields or {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        sets, args = [], []
        for key in ("title", "project", "level"):
            if key in payload and payload[key] is not None:
                val = str(payload[key]).strip()
                if key == "title":
                    val = val or row["title"]
                sets.append(f"{key}=?")
                args.append(val)

        speaker_map = None
        if "speaker_map" in payload and payload["speaker_map"] is not None:
            sm = payload["speaker_map"]
            if isinstance(sm, str):
                try:
                    sm = json.loads(sm)
                except Exception:
                    sm = {}
            clean = {str(k): str(v).strip()[:40] for k, v in (sm or {}).items() if str(v).strip()}
            speaker_map = clean
            sets.append("speaker_map=?")
            args.append(json.dumps(clean, ensure_ascii=False))

        # 1.10.0：人工校对。纪要整篇替换；逐字稿支持两种写法——
        # transcript 直接给全文，或 transcript_edits 只给「第几行改成什么/删掉」，
        # 后者更省流量，也不会因为前端重新拼装而丢时间戳。
        if "report" in payload and payload["report"] is not None:
            if row["status"] in ("pending", "transcribing", "summarizing"):
                return self._send_json(
                    {"detail": "正在识别/生成纪要，等它跑完再改，不然会被覆盖"}, 409)
            report_text = str(payload["report"]).replace("\r\n", "\n")
            if len(report_text) > 200_000:
                return self._send_json({"detail": "纪要太长（上限 20 万字），请分批修改"}, 400)
            sets.append("report=?")
            args.append(report_text.strip())
            sets.append("report_edited_at=?")
            args.append(int(time.time()))

        transcript_new: str | None = None
        if "transcript" in payload and payload["transcript"] is not None:
            transcript_new = str(payload["transcript"]).replace("\r\n", "\n")
        elif isinstance(payload.get("transcript_edits"), list):
            transcript_new = apply_transcript_edits(
                row["transcript"] or "", payload.get("transcript_edits") or [])
        if transcript_new is not None:
            if len(transcript_new) > 4_000_000:
                return self._send_json({"detail": "逐字稿太长，无法保存"}, 400)
            if row["status"] in ("pending", "transcribing", "summarizing"):
                return self._send_json(
                    {"detail": "这条记录正在识别/生成纪要，处理完再改逐字稿，否则会被覆盖"}, 409)
            if row["status"] == "recording":
                # 边录边传的分片还在往逐字稿末尾追加，按行号改会错位
                return self._send_json(
                    {"detail": "这段录音还没结束，分片仍在追加；先「结束并生成纪要」再改逐字稿"}, 409)
            sets.append("transcript=?")
            args.append(transcript_new)
            sets.append("transcript_edited_at=?")
            args.append(int(time.time()))

        if not sets:
            return self._send_json({"detail": "没有要修改的字段"}, 400)

        args.append(meeting_id)
        with db_connect() as conn:
            conn.execute(f"UPDATE meetings SET {', '.join(sets)} WHERE id=?", args)

        # 改了说话人名字，纪要里的旧称呼就过期了，稍后重写一遍（先做完声纹注册）
        need_rewrite = False
        if speaker_map is not None and row["status"] == "done":
            try:
                old_map = json.loads(row["speaker_map"] or "{}") or {}
            except Exception:
                old_map = {}
            need_rewrite = old_map != speaker_map and bool((row["transcript"] or "").strip())

        vp_enroll: dict | None = None

        # 1.9.0：入库只认「人工动过」的说话人——新起一个名字（建分组）或从声纹库选（给已有分组加模版）。
        # 前端把每个说话人的来源放进 speaker_enroll：{spk: {name, mode}}，auto 命中的行不传，
        # 所以「都能认出来了」就不会再白占一个云端 ID 名额。
        enroll_req: dict[str, dict] = {}
        raw_enroll = payload.get("speaker_enroll")
        if isinstance(raw_enroll, dict):
            for spk_k, info in raw_enroll.items():
                spk_k = str(spk_k)
                if speaker_map is not None and spk_k not in speaker_map:
                    continue
                if isinstance(info, dict):
                    en_name = str(info.get("name") or speaker_map.get(spk_k) or "").strip()
                    en_mode = str(info.get("mode") or "new").strip().lower()
                else:
                    en_name = str(info or speaker_map.get(spk_k) or "").strip()
                    en_mode = "new"
                if not en_name:
                    continue
                enroll_req[spk_k] = {
                    "name": en_name,
                    # pick = 从声纹库选已有的人，只追加模版；new = 新名字，库里没有才建组
                    "mode": "pick" if en_mode == "pick" else "new",
                }

        # 说话人名字记进本人（登录账号）的声纹库，下次换项目也能直接选。
        # 1.8.0 起同名可以有多份模版，这里只在「这个名字一条都没有」时才补一条占位，
        # 否则每保存一次就会多一行空模版。占位行没有 voiceprint_id，不参与云端比对。
        if speaker_map:
            project = (payload.get("project") or row["project"] or "").strip()
            owner_uid = row["owner_uid"] or ""
            now = int(time.time())
            with db_connect() as conn:
                for name in speaker_map.values():
                    name = str(name).strip()
                    if not name:
                        continue
                    try:
                        prov = vp_provider()
                        conn.execute(
                            "INSERT INTO voiceprints (owner_uid, name, project, updated_at, provider)"
                            " SELECT ?,?,?,?,? WHERE NOT EXISTS ("
                            "   SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=? AND provider=?)",
                            (owner_uid, name, project, now, prov, owner_uid, name, prov))
                    except Exception:
                        pass
            if enroll_req:
                vp_enroll = self._enroll_voiceprints(
                    meeting_id, owner_uid, project,
                    {k: v["name"] for k, v in enroll_req.items()},
                    {k: v["mode"] for k, v in enroll_req.items()})

        if need_rewrite:
            regenerate_report_async(meeting_id)

        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        if need_rewrite:
            data["rewriting"] = True
        data["vp_enroll"] = vp_enroll
        return self._send_json(data)

    def _enroll_voiceprints(self, meeting_id: str, owner_uid: str, project: str,
                            speaker_map: dict, modes: dict | None = None) -> dict:
        """把本次人工命名 / 选择的人声注册进本人声纹库。

        1.8.0 起改成同步执行：用户点了保存就想知道这段声音到底有没有进库，
        每人一次注册（切音频 + 一次云端调用，通常 1 秒内），失败也不影响保存本身。
        modes 是每个说话人的入库方式（new / pick），见 enroll_meeting_speakers。
        """
        row = self._fetch(meeting_id)
        if not row:
            return {"ok": 0, "skip": 0, "full": False, "last": ""}
        audio_name = row["audio_file"] or ""
        transcript = row["transcript"] or ""
        if not audio_name or not transcript.strip():
            return {"ok": 0, "skip": 0, "full": False,
                    "last": "这条会议没有录音或逐字稿（文本导入 / 腾讯会议导入没有音频），"
                            "只能记名字，注册不了声纹"}
        audio_path = UPLOAD_DIR / audio_name
        if not audio_path.is_file():
            return {"ok": 0, "skip": 0, "full": False,
                    "last": "这条会议的录音文件不在了（可能被清理），注册不了声纹"}
        return enroll_meeting_speakers(
            meeting_id, audio_path, owner_uid, project, dict(speaker_map), transcript,
            modes or {})

    def _retry_voiceprint(self, meeting_id: str):
        """对已有会议重跑一次声纹检索，方便排查或补标名字。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)
        audio_name = row["audio_file"] or ""
        transcript = row["transcript"] or ""
        if not audio_name or not transcript.strip():
            return self._send_json({"detail": "还没有录音或逐字稿，无法识别"}, 400)
        audio_path = UPLOAD_DIR / audio_name
        if not audio_path.is_file():
            return self._send_json({"detail": "录音文件已丢失"}, 400)
        speaker_map: dict = {}
        try:
            speaker_map = json.loads(row["speaker_map"] or "{}") or {}
        except Exception:  # noqa: BLE001
            speaker_map = {}
        found, debug = auto_identify_speakers(meeting_id, audio_path,
                                              row["owner_uid"] or "", transcript)
        before = dict(speaker_map)
        for spk, info in (found or {}).items():
            speaker_map.setdefault(str(spk), info["name"])
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET speaker_map=?, spk_auto=?, vp_debug=? WHERE id=?",
                         (json.dumps(speaker_map, ensure_ascii=False),
                          json.dumps(found or {}, ensure_ascii=False),
                          json.dumps(debug, ensure_ascii=False), meeting_id))
        # 认出新名字后纪要还是旧的「说话人1」，得跟着重写
        rewritten = speaker_map != before and row["status"] == "done"
        if rewritten:
            regenerate_report_async(meeting_id)
        # 1.9.0：重识别只补名字和匹配流水，不再顺手加模版——能认出来就说明库里的样本够用。
        # 留痕是给后台「最后会议 / 会议追溯 / 相似度」用的。
        if found:
            record_vp_matches(meeting_id, row["owner_uid"] or "", found)
        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        if rewritten:
            data["rewriting"] = True
        return self._send_json(data)

    def _merge_speakers(self, meeting_id: str):
        """合并说话人（同一个人被分成两个），并重排编号、重写纪要。

        sources 为空时只做编号整理（云端编号不一定从 0 开始）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)

        transcript = row["transcript"] or ""
        if not transcript.strip():
            return self._send_json({"detail": "还没有逐字稿，无法合并"}, 400)

        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            payload = {}
        sources = [str(s).strip() for s in (payload.get("sources") or []) if str(s).strip()]
        target = str(payload.get("target") or "").strip()
        if sources:
            if len(set(sources)) < 2:
                return self._send_json({"detail": "至少选两个说话人才能合并"}, 400)
            if not target:
                target = sources[0]
            if target not in sources:
                sources.append(target)

        try:
            old_map = json.loads(row["speaker_map"] or "{}") or {}
        except Exception:
            old_map = {}
        try:
            old_auto = json.loads(row["spk_auto"] or "{}") or {}
        except Exception:
            old_auto = {}

        text = transcript
        merged_map: dict = {}
        merged_auto: dict = {}
        if sources:
            def _swap(m):
                num = m.group(1)
                return "spk:" + (target if num in sources else num)
            text = re.sub(r"spk:(\d+)", _swap, text)
            for k, v in old_map.items():
                nk = target if k in sources else k
                if nk == target and merged_map.get(nk):
                    continue            # 目标已有名字，优先保留
                merged_map[nk] = v
            for k, v in old_auto.items():
                nk = target if k in sources else k
                merged_auto.setdefault(nk, v)
        else:
            merged_map = dict(old_map)
            merged_auto = dict(old_auto)

        # 重排编号：说话人永远从「说话人1」开始连续
        text, remap = renumber_speakers(text, base=0)
        if remap:
            merged_map = {remap.get(k, k): v for k, v in merged_map.items()}
            merged_auto = {remap.get(k, k): v for k, v in merged_auto.items()}

        # vp_debug 里的分数也按同样的映射重排，否则合并后提示会挂到错误的说话人下面
        try:
            vp_debug = json.loads(row["vp_debug"] or "{}") or {}
        except Exception:
            vp_debug = {}
        scores = vp_debug.get("scores")
        if isinstance(scores, dict) and scores:
            new_scores: dict = {}
            for k, v in scores.items():
                nk = target if (sources and k in sources) else k
                new_scores.setdefault(remap.get(nk, nk), v)
            vp_debug["scores"] = new_scores

        with db_connect() as conn:
            conn.execute("UPDATE meetings SET transcript=?, speaker_map=?, spk_auto=?, vp_debug=? "
                         "WHERE id=?",
                         (text, json.dumps(merged_map, ensure_ascii=False),
                          json.dumps(merged_auto, ensure_ascii=False),
                          json.dumps(vp_debug, ensure_ascii=False), meeting_id))
        print(f"[merge] {meeting_id} sources={sources} target={target} "
              f"remap={remap}", flush=True)
        regenerate_report_async(meeting_id)
        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        data["rewriting"] = True
        return self._send_json(data)

    def _resummarize(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)
        transcript = row["transcript"] or ""
        if not transcript.strip():
            return self._send_json({"detail": "还没有逐字稿，无法重新生成"}, 400)

        sm = {}
        try:
            sm = json.loads(row["speaker_map"] or "{}")
        except Exception:
            sm = {}
        text = apply_speaker_names(transcript, sm)

        with db_connect() as conn:
            conn.execute("UPDATE meetings SET status='summarizing', error='' WHERE id=?", (meeting_id,))
        threading.Thread(target=self._do_resummarize,
                         args=(meeting_id, text, norm_source(row["source"]),
                               str(row["owner_uid"] or "")), daemon=True).start()
        return self._send_json({"ok": True, "status": "summarizing"})

    @staticmethod
    def _do_resummarize(meeting_id: str, text: str, source: str = "record",
                        owner_uid: str = ""):
        with ai_bind(meeting_id):
            try:
                report = summarize_by_source(text, source, action="重新生成纪要",
                                             owner_uid=owner_uid)
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET report=?, report_edited_at=0,"
                                 " status='done' WHERE id=?", (report, meeting_id))
            except Exception as e:  # noqa: BLE001
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                                 (str(e), meeting_id))

    def _init_meeting(self):
        """录音开始前先建记录，用于边录边转写。"""
        ctype = self.headers.get("Content-Type", "")
        fields: dict = {}
        body = self._read_body()
        if "application/json" in ctype:
            try:
                fields = json.loads(body or b"{}")
            except Exception:
                fields = {}
        elif "multipart" in ctype:
            fields, _ = parse_multipart(body, ctype)
        elif body:
            fields = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        ident = self._require_login()
        if not ident:
            return None
        uid, name, _ = ident
        meeting_id = str(uuid.uuid4())
        title = (str(fields.get("title") or "")).strip() or "未命名会议"
        project = (str(fields.get("project") or "")).strip()
        level = (str(fields.get("level") or "")).strip()
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status, "
                "audio_file, owner_uid, owner_name, source) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "recording", "", uid,
                 name, "record"))
        return self._send_json({"id": meeting_id, "status": "recording"})

    def _add_chunk(self, meeting_id: str):
        """录音中上传一段（15 秒）：只落盘 + 算电平，不再调用识别。

        1.11.3 起这里不做 AI 识别了。理由：这段文字以前只用于「边录边看」上屏，
        而录音结束时一定会用合并后的完整音频再识别一遍（`transcribe_file`），
        两轮结果互不复用，等于同一段音频被识别了两次。

        仍然保留的两件事：
          · 分片落盘 —— 这是录音音频的唯一来源，`merge_parts()` 靠它拼整段；
          · 人声检测 —— 纯 ffmpeg 算法（不花钱），麦克风静音/录错设备能当场提示。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._send_json({"detail": "需要 multipart/form-data"}, 400)
        body = self._read_body()
        fields, files = parse_multipart(body, ctype)
        if "file" not in files:
            return self._send_json({"detail": "缺少音频分片"}, 400)

        filename, content = files["file"]
        if not content:
            return self._send_json({"detail": "分片内容为空"}, 400)
        ext = Path(filename or "").suffix.lower() or ".m4a"
        if ext not in ALLOWED_EXT:
            ext = ".m4a"
        seq = int(fields.get("seq") or 0)
        try:
            chunk_sec = float(fields.get("dur") or 0)
        except (TypeError, ValueError):
            chunk_sec = 0
        part_path = UPLOAD_DIR / f"{meeting_id}_part{seq:03d}{ext}"
        part_path.write_bytes(content)

        # 人声检测照旧做：纯算法，用来在录音过程中提示「这一段没人说话」
        lv = audio_levels(part_path)
        silent = is_silent(lv)

        # 时长先按分片累加，录音结束时前端上报的精确值会覆盖它
        if chunk_sec > 0:
            with db_connect() as conn:
                conn.execute("UPDATE meetings SET duration=duration+? WHERE id=?",
                             (int(chunk_sec), meeting_id))
        if silent:
            print(f"[chunk] {meeting_id} seq={seq} 静音 ({level_text(lv)})", flush=True)

        return self._send_json({"seq": seq, "saved": True,
                                "silent": silent, "levels": lv})

    def _finish_meeting(self, meeting_id: str):
        """录音结束：合并分片（或接收完整文件），转入整段识别 + 生成纪要。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        uploaded = None
        if "multipart/form-data" in ctype:
            body = self._read_body()
            fields, files = parse_multipart(body, ctype)
            if "file" in files:
                filename, content = files["file"]
                if content:
                    ext = Path(filename or "").suffix.lower() or ".m4a"
                    if ext not in ALLOWED_EXT:
                        ext = ".m4a"
                    uploaded = UPLOAD_DIR / f"{meeting_id}{ext}"
                    uploaded.write_bytes(content)
            d = str(fields.get("duration") or "").strip()
            if d.isdigit():
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET duration=? WHERE id=?", (int(d), meeting_id))

        if uploaded is None:
            uploaded = merge_parts(meeting_id)

        # 语音导入的记录本来就有整段音频；识别失败后重试时不用再传一遍
        if uploaded is None and (row["audio_file"] or "").strip():
            existing = UPLOAD_DIR / os.path.basename(row["audio_file"])
            if existing.is_file() and existing.stat().st_size > 0:
                uploaded = existing

        if uploaded is None or not uploaded.exists() or uploaded.stat().st_size == 0:
            with db_connect() as conn:
                conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                             ("没有收到任何音频数据", meeting_id))
            return self._send_json({"detail": "没有收到任何音频数据", "status": "failed"}, 400)

        # 1.16.1：会议时长以合并后音频的真实时长为准。浏览器用 setInterval 计时，
        # 后台标签页会被节流（实测 8 分 56 秒的录音只记成 4 分 44 秒）；
        # 探不到时长（ffmpeg 不可用等）时退回前端上报的值。
        probed = audio_seconds(uploaded)
        if probed > 0:
            with db_connect() as conn:
                conn.execute("UPDATE meetings SET duration=? WHERE id=?",
                             (int(probed + 0.5), meeting_id))
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET audio_file=?, status='pending', error='' WHERE id=?",
                         (uploaded.name, meeting_id))
        # 边录边转写用的是实时识别，和下面的整段识别是两笔开销，按会议时长单独计量一次。
        # 判据是「这场会签发过实时票据」：没有会话就没有这笔费用。
        cur = self._fetch(meeting_id)
        live_sec = int((cur["duration"] if cur else 0) or 0)
        if live_sec > 0 and had_rt_session(meeting_id):
            rtp = take_rt_provider(meeting_id)
            if rtp == "local":
                # 本地模型不产生腾讯云费用，但时长还是要记，方便和整段识别对账
                log_ai_call("asr", "实时识别", provider="local",
                            model=local_asr_model(), meeting_id=meeting_id,
                            amount=live_sec, unit="sec", cost=0.0,
                            detail="本地识别，不计费（按会议时长记）")
            elif rtp == "workbuddy":
                log_ai_call("asr", "实时识别", provider="workbuddy",
                            model=WB_ASR_MODEL, meeting_id=meeting_id,
                            amount=live_sec, unit="sec", cost=0.0,
                            detail="WorkBuddy 云端实时识别，不计费（按会议时长记）")
            elif rtp == "qwen":
                # Qwen 实时识别在会话结束时按真实 token 记过账了；只有会话异常中断、
                # 没走到 /end 时才在这里按音频时长粗估一次，避免漏记
                if not qwen_rt_logged(meeting_id):
                    in_t = int(live_sec * 20)
                    out_t = int(live_sec * 5)
                    log_ai_call("asr", "实时识别", provider="qwen",
                                model=qwen_model("rt"), meeting_id=meeting_id,
                                amount=in_t + out_t, unit="token",
                                in_tokens=in_t, out_tokens=out_t,
                                cost=qwen_token_cost("rt", in_t, out_t),
                                detail="会话未正常结束，按音频时长估算 token")
            else:
                log_ai_call("asr", "实时识别", provider="tencent",
                            model=str(CFG.get("TC_RT_ENGINE") or "bigmodel"),
                            meeting_id=meeting_id, amount=live_sec, unit="sec",
                            detail="按会议时长计（边录边转写）")
        threading.Thread(target=process_meeting, args=(meeting_id, uploaded), daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "pending"})

    def _create_meeting(self):
        # 先验身份再读请求体：未登录的请求不应占用上传内容的内存与解析开销
        ident = self._require_login()
        if not ident:
            return None
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._send_text("需要 multipart/form-data", 400)
        body = self._read_body()
        fields, files = parse_multipart(body, ctype)
        if "file" not in files:
            return self._send_json({"detail": "缺少音频文件"}, 400)

        filename, content = files["file"]
        ext = Path(filename or "").suffix.lower() or ".m4a"
        if ext not in ALLOWED_EXT:
            return self._send_json({"detail": f"不支持的格式: {ext}"}, 400)
        if not content:
            return self._send_json({"detail": "音频内容为空"}, 400)

        uid, name, _ = ident
        meeting_id = str(uuid.uuid4())
        audio_path = UPLOAD_DIR / f"{meeting_id}{ext}"
        audio_path.write_bytes(content)

        title = (fields.get("title") or "").strip() or Path(filename or "").stem.strip() \
            or "未命名会议"
        project = (fields.get("project") or "").strip()
        level = (fields.get("level") or "").strip()
        source = norm_source(fields.get("source") or "audio")
        origin = (fields.get("origin") or "").strip()[:40]
        duration = fields.get("duration") or "0"
        dur = int(duration) if str(duration).isdigit() else 0
        if dur <= 0:
            # 语音导入拿不到浏览器计时，用 ffmpeg 读一次真实时长，列表里的时长才不是 0
            dur = int(audio_seconds(audio_path) + 0.5)

        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status, "
                "audio_file, owner_uid, owner_name, duration, source, source_ref)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "pending",
                 audio_path.name, uid, name, dur, source, origin),
            )
        threading.Thread(target=process_meeting, args=(meeting_id, audio_path),
                         daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "pending"})

    def _import_text(self):
        """文本导入：别处来的会议原文，跳过识别，直接让 AI 整理成纪要。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, name, _ = ident
        ctype = self.headers.get("Content-Type", "")
        body = self._read_body()
        payload: dict = {}
        if "application/json" in ctype:
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        elif "multipart" in ctype:
            payload, _ = parse_multipart(body, ctype)
        elif body:
            payload = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        if not isinstance(payload, dict):
            return self._send_json({"detail": "请求体格式不正确"}, 400)

        text = str(payload.get("text") or "").strip()
        if len(text) < 20:
            return self._send_json({"detail": "文本太短，至少 20 个字才能整理成纪要"}, 400)
        if len(text) > 200000:
            return self._send_json({"detail": "文本太长（超过 20 万字符），请分段导入"}, 400)

        meeting_id = str(uuid.uuid4())
        title = str(payload.get("title") or "").strip()[:120] or "导入的会议记录"
        project = str(payload.get("project") or "").strip()
        level = str(payload.get("level") or "").strip()
        source = norm_source(payload.get("source") or "text")
        origin = str(payload.get("origin") or "").strip()[:40]

        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status,"
                " audio_file, transcript, report, error,"
                " owner_uid, owner_name, source, source_ref)"
                " VALUES (?,?,?,?,?,?,'',?,'','',?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "summarizing",
                 text, uid, name, source, origin))
        threading.Thread(target=self._do_import_text, args=(meeting_id, text, source, uid),
                         daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "summarizing"})

    @staticmethod
    def _do_import_text(meeting_id: str, text: str, source: str, owner_uid: str = ""):
        with ai_bind(meeting_id):
            try:
                report = summarize_by_source(text, source, action="文本导入生成纪要",
                                             owner_uid=owner_uid)
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET report=?, report_edited_at=0,"
                                 " status='done', error='' WHERE id=?",
                                 (report, meeting_id))
            except Exception as e:  # noqa: BLE001
                print(f"[import_text] {meeting_id} failed: {e}", flush=True)
                traceback.print_exc()
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                                 (str(e), meeting_id))

    def _serve_media(self, filename: str, query: dict, head: bool = False):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        name = os.path.basename(filename)
        path = (UPLOAD_DIR / name).resolve()
        if path.parent != UPLOAD_DIR or not path.is_file():
            return self._send_json({"detail": "文件不存在"}, 404)
        with db_connect() as conn:
            row = conn.execute("SELECT owner_uid, title FROM meetings WHERE audio_file=?",
                               (name,)).fetchone()
        if not row:
            return self._send_json({"detail": "文件不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权访问"}, 403)

        ext = path.suffix.lower()
        mime = AUDIO_MIME.get(ext, "application/octet-stream")
        download_name = None
        if (query.get("download") or [""])[0] in ("1", "true"):
            safe_title = re.sub(r'[\\/:*?"<>|]+', "_", row["title"] or "会议录音")
            download_name = f"{safe_title}{ext}"
        self._file_response(path, mime, download_name=download_name, head=head)

    def _serve_static(self, path: str):
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        # 管理页（含 admin.js）对已登录用户开放；数据权限由 /api/* 接口按角色控制
        target = (WEBROOT / rel).resolve()
        if not str(target).startswith(str(WEBROOT) + os.sep) and target != WEBROOT:
            return self._send_text("Forbidden", 403)
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            return self._send_text("Not Found", 404)
        mime = MIME.get(target.suffix.lower(), "application/octet-stream")
        self._file_response(target, mime)

    def _file_response(self, path: Path, mime: str, download_name: str | None = None,
                       head: bool = False):
        total = path.stat().st_size
        start, end, partial = 0, total - 1, False
        rng = (self.headers.get("Range") or "").strip()
        if rng.startswith("bytes=") and total > 0:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = int(m.group(2))
                elif m.group(2):
                    start = max(0, total - int(m.group(2)))
                end = min(end, total - 1)
                if start > end or start >= total:
                    start, end = 0, total - 1
                else:
                    partial = True
        length = max(0, end - start + 1)

        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-cache")
        if download_name:
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''" + quote(download_name))
        self.end_headers()
        if head:
            return
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                piece = f.read(min(65536, remaining))
                if not piece:
                    break
                try:
                    self.wfile.write(piece)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(piece)


class UnixHTTPServer(ThreadingHTTPServer):
    """监听 Unix Socket 的 HTTP 服务，供飞牛统一网关转发。"""

    address_family = socket.AF_UNIX
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 128

    def server_bind(self):
        addr = self.server_address
        if isinstance(addr, str) and os.path.lexists(addr):
            try:
                os.unlink(addr)
            except OSError:
                pass
        self.socket.bind(addr)
        if isinstance(addr, str):
            try:
                os.chmod(addr, 0o666)
            except OSError:
                pass

    def server_activate(self):
        self.socket.listen(self.request_queue_size)

    def get_request(self):
        request, _ = self.socket.accept()
        return request, ("unix", 0)


def main():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
    init_db()

    servers = []

    tcp = ThreadingHTTPServer(("127.0.0.1", APP_PORT), Handler)
    tcp.daemon_threads = True
    servers.append(tcp)

    if SOCKET_PATH:
        try:
            usock = UnixHTTPServer(SOCKET_PATH, Handler)
            servers.append(usock)
            print(f"fn-meeting unix socket: {SOCKET_PATH}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] unix socket 启动失败: {e}", flush=True)

    print(f"fn-meeting listening on 127.0.0.1:{APP_PORT}, webroot={WEBROOT}", flush=True)

    # 提前探一次声纹比对是否可用，用户打开页面时就能看到真实状态
    try:
        vp_health_async()
    except Exception:  # noqa: BLE001
        pass

    # 1.5.0：声纹从「按项目」改成「按登录用户」，旧记录在后台搬一次，不阻塞启动
    def _migrate() -> None:
        try:
            st = migrate_voiceprint_owners()
            if not st.get("skipped"):
                print(f"[migrate] 声纹库按用户重建: {st}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[migrate] 失败: {e}", flush=True)

    threading.Thread(target=_migrate, daemon=True).start()

    # 1.16.1：老录音时长一次性按实际音频回填（只跑一次，有 kv 标记）
    def _fix_dur() -> None:
        try:
            st = backfill_record_durations()
            if st.get("fixed"):
                print(f"[duration] 历史录音时长已修正: {st}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[duration] 回填失败: {e}", flush=True)

    threading.Thread(target=_fix_dur, daemon=True).start()

    # 1.6.0：腾讯会议元宝纪要每天自动同步一次（未登录或已关闭就什么都不做）
    if tmeet_ready():
        # 1.7.1：老版本自动同步进来的记录没归属人，启动时补一次（幂等）
        try:
            tmeet_backfill_owner()
        except Exception as e:  # noqa: BLE001
            print(f"[tmeet] 归属人回填跳过: {e}", flush=True)
        # 1.16.5：单账号登录态迁移为「每个用户各自连接」，老绑定用户无需重新授权
        try:
            tmeet_migrate_legacy()
        except Exception as e:  # noqa: BLE001
            print(f"[tmeet] 老登录态迁移跳过: {e}", flush=True)
        threading.Thread(target=tmeet_scheduler, daemon=True).start()
    else:
        print("[tmeet] 未找到 app/bin/tmeet，跳过腾讯会议同步", flush=True)

    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
