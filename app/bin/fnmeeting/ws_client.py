"""极简 WebSocket 客户端（RFC6455，纯标准库）。

给「后端代理 WebSocket」的实时识别通道复用：TLS 握手 + 自定义请求头
（Authorization 等）→ masked 文本/二进制帧发送 → 接收（分片、ping/pong、close）。
目前 Qwen（百炼）与内置 WorkBuddy 实时识别都用它。
"""

from __future__ import annotations

import base64
import os
import socket
import ssl
import threading
from urllib.parse import urlsplit


class WSConn:
    """极简 WebSocket 客户端（RFC6455），只覆盖实时识别用到的能力。"""

    def __init__(self, url: str, headers: dict | None = None, timeout: float = 10.0,
                 label: str = "WebSocket"):
        self.label = label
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
            raise RuntimeError(f"{label} 连接失败（无法连接 {host}:{port}：{e}）") from e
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
            raise RuntimeError(f"{label} 连接失败（{first or '无响应'}）：{body}")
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
                raise RuntimeError(f"{self.label} 连接读取超时") from e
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
