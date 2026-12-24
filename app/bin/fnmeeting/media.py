"""ffmpeg 定位、音频解码为 PCM、静音检测、分段音频合并。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import UPLOAD_DIR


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

def find_ffmpeg() -> str | None:
    explicit = os.environ.get("FFMPEG_BIN", "")
    if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
        return explicit
    return shutil.which("ffmpeg")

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
