"""纯文本解析/改写工具：署名时间戳、multipart、逐字稿行、日志行。"""

from __future__ import annotations

import re
from urllib.parse import unquote_to_bytes


def _ts_label(sec: float) -> str:
    """秒 → 与腾讯云结果一致的 m:ss.SSS（逐字稿解析器认这个格式）。"""
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    return f"{m}:{sec - m * 60:06.3f}"


def _decode_param(raw: bytes) -> str:
    """multipart 头参数按原始字节解码。

    浏览器/curl 按 UTF-8 发；Apple 快捷指令（URLSession）也会在
    filename="..." 里直接塞 UTF-8 原始字节；Windows 客户端可能是 GBK。
    一律按 UTF-8 → GBK → latin-1 兜底，避免中文文件名变成「å½•éŸ³」。
    """
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", "replace")


def _disp_param(disp: bytes, key: str) -> str | None:
    """从 Content-Disposition 原始字节里取参数；优先 RFC 5987 的 key*。"""
    kb = key.encode()
    m = re.search(rb"(?:^|[;\s])" + kb + rb"\*\s*=\s*([^;]+)", disp, re.I)
    if m:
        val = m.group(1).strip().strip(b'"')
        try:
            charset, _lang, encoded = val.split(b"'", 2)
            return unquote_to_bytes(encoded).decode(
                charset.decode("ascii", "replace") or "utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
    m = re.search(rb"(?:^|[;\s])" + kb + rb'\s*=\s*"([^"]*)"', disp, re.I)
    if m:
        return _decode_param(m.group(1))
    m = re.search(rb"(?:^|[;\s])" + kb + rb"\s*=\s*([^;\s]+)", disp, re.I)
    if m:
        return _decode_param(m.group(1))
    return None


def fix_mojibake(text: str) -> str:
    """修复 UTF-8 字节被按 latin-1 / cp1252 解码产生的乱码（如 å½•éŸ³）。"""
    s = str(text or "")
    if not s or all(ord(ch) < 0x80 for ch in s):
        return s
    for enc in ("latin-1", "cp1252"):
        try:
            raw = s.encode(enc)
        except UnicodeEncodeError:
            continue
        try:
            fixed = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if fixed != s and "\ufffd" not in fixed:
            return fixed
    return s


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
                headers[k.strip().lower()] = v.strip()
        disp = headers.get(b"content-disposition", b"")
        name = _disp_param(disp, "name")
        if not name:
            continue
        fname = _disp_param(disp, "filename")
        if fname is not None:
            files[name] = (fname, data)
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files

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
