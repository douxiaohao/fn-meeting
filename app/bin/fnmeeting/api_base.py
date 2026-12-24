"""HTTP 服务基类：身份解析、响应封装、静态与媒体文件响应。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .config import GATEWAY_PREFIX, MAX_BODY_BYTES, UPLOAD_DIR, WEBROOT
from .db import db_connect
from .users import _remember_user_name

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

class BaseHandler(BaseHTTPRequestHandler):
    """HTTP 服务基类：身份解析、响应封装、静态与媒体文件响应。"""

    server_version = "fn-meeting/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 标准库在协议级错误（如 501/414/505）会以 HTTPStatus 作为 args[0] 调用这里，
        # 不能直接对它做 `in` 判断，统一转字符串即可（%d 对 IntEnum 仍可用）。
        if args and "/api/health" in str(args[0]):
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

    def _log_denied(self, what: str, uid: str, why: str) -> None:
        print(f"[denied] {what} uid={uid} {why}", flush=True)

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
