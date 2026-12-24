"""阿里云百炼 Qwen-Audio-ASR：配置、WebSocket 客户端、实时会话与整段识别。"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from .aicalls import ai_price, log_ai_call
from .config import _TRUTHY, CFG, UPLOAD_DIR
from .local_ai import _LOCAL_DIAR_STATE
from .media import find_ffmpeg
from .textutil import _ts_label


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
