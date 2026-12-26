"""内置 WorkBuddy 整段语音识别（带说话人分离）。

流程（与 workbuddy-cli-nas 中继一致，直接调云端异步任务，不依赖外部中继）：
  1. 取登录态 accessToken（临期自动续期；401 时强制换新重试一次）
  2. POST /v2/as/support/presigned_url 取对象存储上传地址 → PUT 音频
  3. POST /v2/async/tasks/create {model:'wb-asr', audio_transcription:{audio_url, speaker_diarization:1}}
  4. 每 3 秒 POST /v2/async/tasks/query 轮询，完成取 data.audio_transcription.text
  5. 云端返回 `[m:ss.ss, m:ss.ss, N] 文本` 行 → 转成本项目逐字稿格式
     `[m:ss.SSS,m:ss.SSS,spk:N] 文本`，说话人按首次出现顺序重排为 0..n-1
  6. 结果里的 `data.usage` 同时记两笔用量：`meters.audio_second`（音频秒数，记用量）
     与 `credit`（本次扣除的 WorkBuddy 积分，记到 ai_calls.credit，不折算人民币）
长音频先由 ffmpeg 压成 16k 单声道 mp3 再上传，节省上传时间与流量。
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..aicalls import log_ai_call
from ..config import UPLOAD_DIR
from ..media import find_ffmpeg
from ..textutil import _ts_label
from . import auth, paths

# 云端行格式：[m:ss.ss, m:ss.ss, N] 文本（逗号后可能带空格，稳妥起见全部允许空白）
_SEG_RE = re.compile(
    r"^\[\s*(\d+):(\d+(?:\.\d+)?)\s*,\s*(\d+):(\d+(?:\.\d+)?)\s*,\s*(\d+)\s*\]\s*(.*)$")
_LOCAL_EXT = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".amr", ".mp4", ".webm"}
_MIME = {
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "video/mp4",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".aac": "audio/aac",
    ".amr": "audio/amr", ".webm": "video/webm",
}
MAX_DIRECT_BYTES = 16 * 1024 * 1024


class _Unauthorized(Exception):
    pass


def _headers(token: str, uid: str) -> dict:
    rid = str(uuid.uuid4())
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Authorization": f"Bearer {token}",
        "User-Agent": "CLI/2.176.0 WorkBuddy/2.176.0 CodeBuddy/1.0.0",
        "X-Conversation-ID": str(uuid.uuid4()),
        "X-Conversation-Request-ID": rid.replace("-", ""),
        "X-Conversation-Message-ID": rid,
        "X-Request-ID": rid,
        "X-Agent-Intent": "craft",
        "X-Agent-Type": "main",
        "X-Agent-Runtime": "other",
        "X-Agent-Purpose": "conversation",
        "X-Root-Request-ID": rid,
        "X-IDE-Type": "CLI",
        "X-IDE-Name": "CodeBuddy",
        "X-IDE-Version": "0.0.0",
        "X-Client-Version": "5.13.2",
        "X-Client-Platform": "linux",
        "X-Client-Product": "WorkBuddy",
        "X-User-Id": uid or "",
        "X-Domain": "www.workbuddy.cn",
        "X-Product": "SaaS",
    }


def _asr_post(path: str, body: dict, token: str, uid: str, timeout: float = 30.0) -> tuple[int, dict]:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = Request(paths.WB_ENDPOINT + path, data=raw, method="POST",
                  headers=_headers(token, uid))
    try:
        with urlopen(req, timeout=timeout) as resp:
            status, text = resp.status, resp.read().decode("utf-8", "replace")
    except HTTPError as e:
        status, text = e.code, e.read().decode("utf-8", "replace")
    except URLError as e:
        raise RuntimeError(f"连不上 WorkBuddy 云端（{paths.WB_ENDPOINT}）：{getattr(e, 'reason', e)}") from e
    if status == 401:
        raise _Unauthorized("upstream 401")
    try:
        j = json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"WorkBuddy 语音识别返回非 JSON（HTTP {status}）：{text[:200]}") from e
    if not isinstance(j, dict):
        raise RuntimeError(f"WorkBuddy 语音识别返回格式异常：{text[:200]}")
    return status, j


def _safe_name(name: str) -> str:
    base = re.sub(r"[\x00-\x1f\x7f\\/?#%&+=<>|*:\"'`\s]+", "_", name or "audio")
    base = re.sub(r"_{2,}", "_", base).strip("._") or "audio"
    return base[:120]


def _prepare_upload(audio_path: Path) -> tuple[bytes, str, str, Path | None]:
    """返回 (音频字节, 上传文件名, mime, 需要清理的临时文件)。

    小文件且格式云端支持就直接传原文件；否则用 ffmpeg 压成 16k 单声道 mp3。
    """
    ext = audio_path.suffix.lower()
    size = audio_path.stat().st_size
    if ext in _LOCAL_EXT and size <= MAX_DIRECT_BYTES:
        return audio_path.read_bytes(), _safe_name(audio_path.name), _MIME.get(ext, "application/octet-stream"), None
    ff = find_ffmpeg()
    if not ff:
        if ext in _LOCAL_EXT:
            return audio_path.read_bytes(), _safe_name(audio_path.name), _MIME.get(ext, "application/octet-stream"), None
        raise RuntimeError("系统缺少 ffmpeg，无法转换音频格式后上传识别")
    tmp = UPLOAD_DIR / f".wbint_{uuid.uuid4().hex}.mp3"
    cmd = [ff, "-y", "-loglevel", "error", "-i", str(audio_path),
           "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", str(tmp)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=1800)
    except Exception as e:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError(f"音频转码失败：{e}") from e
    return tmp.read_bytes(), "audio.mp3", "audio/mpeg", tmp


def _put_upload(upload_url: str, data: bytes, mime: str) -> None:
    req = Request(upload_url, data=data, method="PUT", headers={"Content-Type": mime})
    try:
        with urlopen(req, timeout=600) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"上传音频到对象存储失败（HTTP {resp.status}）")
    except HTTPError as e:
        raise RuntimeError(f"上传音频到对象存储失败（HTTP {e.code}）") from e
    except URLError as e:
        raise RuntimeError(f"上传音频到对象存储失败（网络不可达）：{getattr(e, 'reason', e)}") from e


def _parse_segments(text: str) -> list[dict]:
    segs: list[dict] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _SEG_RE.match(line)
        if not m:
            segs.append({"begin": None, "end": None, "speaker": None, "text": line})
            continue
        begin = round(int(m.group(1)) * 60 + float(m.group(2)), 2)
        end = round(int(m.group(3)) * 60 + float(m.group(4)), 2)
        segs.append({"begin": begin, "end": end, "speaker": int(m.group(5)), "text": m.group(6)})
    return segs


def _segments_to_transcript(segs: list[dict]) -> tuple[str, int, int]:
    """云端分段 → 项目逐字稿（说话人按首次出现顺序重排为 0..n-1）。"""
    order: dict[int, int] = {}
    lines: list[str] = []
    for s in segs:
        text = str(s.get("text") or "").strip()
        if not text:
            continue
        if s.get("speaker") is None or s.get("begin") is None:
            lines.append(text)
            continue
        old = int(s["speaker"])
        if old not in order:
            order[old] = len(order)
        lines.append(f"[{_ts_label(float(s['begin']))},{_ts_label(max(float(s['begin']), float(s['end'])))},"
                     f"spk:{order[old]}] {text}")
    return "\n".join(lines), len(lines), len(order)


def _num(v) -> float | None:
    """只接受有限的 int/float（排除 bool、字符串、NaN/Inf）。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _usage_of(d: dict) -> tuple[float | None, float | None]:
    """从云端任务结果里取 (audio_second, credit)。

    - `usage.meters.audio_second`：本次识别的音频秒数（用量，不是积分）
    - `usage.credit`：本次转写从登录账号积分池实际扣除的积分
      （随包 CLI 与 workbuddy-cli-nas 中继均按此读取，实测约 0.76 积分/分钟）
    """
    usage = d.get("usage") if isinstance(d, dict) else None
    if not isinstance(usage, dict):
        return None, None
    meters = usage.get("meters") if isinstance(usage.get("meters"), dict) else {}
    audio_second = _num(meters.get("audio_second"))
    credit = _num(usage.get("credit"))
    if credit is not None and credit < 0:
        credit = None
    return audio_second, credit


def _transcribe_once(audio_path: Path, force_refresh: bool) -> dict:
    token, uid = auth.access_token(force_refresh=force_refresh)
    data, filename, mime, cleanup = _prepare_upload(audio_path)
    try:
        object_key = f"uploads/{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}-{filename}"
        _, pre = _asr_post("/v2/as/support/presigned_url", {"object_keys": [object_key]}, token, uid)
        if isinstance(pre.get("code"), (int, float)) and pre.get("code") != 0:
            raise RuntimeError(f"获取上传地址失败：{pre.get('msg') or pre.get('message') or pre.get('code')}")
        items = ((pre.get("data") or pre).get("items") or []) if isinstance(pre.get("data") or pre, dict) else []
        item = items[0] if items and isinstance(items[0], dict) else {}
        upload_url, download_url = item.get("upload_url"), item.get("download_url")
        if not upload_url or not download_url:
            raise RuntimeError("获取上传地址失败：未返回 items")
        _put_upload(upload_url, data, mime)

        _, created = _asr_post("/v2/async/tasks/create", {
            "model": paths.FILE_ASR_MODEL,
            "audio_transcription": {"audio_url": download_url, "channel_num": 1, "speaker_diarization": 1},
        }, token, uid)
        if isinstance(created.get("code"), (int, float)) and created.get("code") != 0:
            raise RuntimeError(f"创建转写任务失败：{created.get('msg') or created.get('message') or created.get('code')}")
        task_id = (created.get("data") or {}).get("task_id")
        if not task_id:
            raise RuntimeError("创建转写任务失败：未返回 task_id")

        deadline = time.time() + 15 * 60
        while True:
            if time.time() > deadline:
                raise RuntimeError(f"WorkBuddy 转写超时（任务 {task_id}）")
            try:
                qs, q = _asr_post("/v2/async/tasks/query", {"task_id": task_id}, token, uid)
            except _Unauthorized:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[wb-asr] 查询任务异常，稍后重试: {e}", flush=True)
                time.sleep(3)
                continue
            if qs == 429 or q.get("code") == 14003:
                time.sleep(6)
                continue
            if isinstance(q.get("code"), (int, float)) and q.get("code") != 0:
                raise RuntimeError(f"查询转写任务失败：{q.get('msg') or q.get('message') or q.get('code')}")
            d = q.get("data") or {}
            status = d.get("status")
            if status == "completed":
                text = (d.get("audio_transcription") or {}).get("text") or ""
                audio_second, credit = _usage_of(d)
                return {
                    "task_id": task_id,
                    "text": text,
                    "segments": _parse_segments(text),
                    "audio_second": audio_second,
                    "credit": credit,
                    "engine": (d.get("attributes") or {}).get("engine") or "",
                }
            if status == "failed":
                err = d.get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise RuntimeError(f"转写任务失败：{msg or '未知原因'}（task {task_id}）")
            time.sleep(3)
    finally:
        if cleanup is not None:
            try:
                cleanup.unlink(missing_ok=True)
            except OSError:
                pass


def transcribe(audio_path: Path, meeting_id: str = "") -> str:
    """整段识别（内置 WorkBuddy CLI 登录态 + 云端 wb-asr，带说话人分离）→ 逐字稿文本。"""
    t0 = time.time()
    err = ""
    transcript = ""
    lines_n = speakers = 0
    amount = 0.0
    credit = 0.0
    try:
        try:
            res = _transcribe_once(audio_path, force_refresh=False)
        except _Unauthorized:
            res = _transcribe_once(audio_path, force_refresh=True)
        transcript, lines_n, speakers = _segments_to_transcript(res["segments"])
        try:
            amount = float(res.get("audio_second") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        try:
            credit = max(0.0, float(res.get("credit") or 0))
        except (TypeError, ValueError):
            credit = 0.0
        if not transcript.strip():
            raise RuntimeError("WorkBuddy 整段识别没有返回任何文字（音频可能全程无人声）")
        return transcript
    except Exception as e:  # noqa: BLE001
        err = str(e)
        raise
    finally:
        log_ai_call("asr", "录音文件识别", provider="workbuddy",
                    model=paths.FILE_ASR_MODEL, meeting_id=meeting_id, ok=not err,
                    ms=(time.time() - t0) * 1000, amount=amount if not err else 0.0,
                    unit="sec", cost=0.0, credit=credit if not err else 0.0,
                    detail=err or (f"内置 CLI 整段识别 {lines_n} 行 / {speakers} 个说话人"
                                   "（wb-asr 异步任务，带说话人分离）"
                                   + (f" · 扣除 {credit:g} 积分" if credit > 0 else "")))
