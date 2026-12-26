"""内置 WorkBuddy 实时语音识别会话（后端长连云端 WebSocket，前端按 sid 推 PCM）。

对外与「本地 / Qwen」通道一致：
  · start(sid) 建连（发 asr.start，等 asr.started）
  · push(pcm)  推一段 16k/单声道/s16le PCM，返回 {"ok", "lines": [[起,止,文本],...], "text": 中间结果}
  · end()      发 asr.end 收尾，把云端未标 final 的尾句也收进来，返回 {"ok","lines","text":"","usage","error"}
会话空闲超过 30 分钟自动回收。
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from urllib.parse import quote

from ..ws_client import WSConn
from . import auth, paths

_SESSIONS: dict = {}
_LOCK = threading.Lock()
IDLE_SECONDS = 30 * 60


class CloudAsrSession:
    """一场 WorkBuddy 实时识别会话（协议：asr.start / asr.started / asr.result / asr.done）。"""

    def __init__(self, sid: str):
        self.sid = sid
        self.model = paths.ASR_MODEL
        self.last_active = time.time()
        self.lock = threading.Lock()
        self.started = threading.Event()
        self.finished = threading.Event()
        self.stop_flag = False
        self.error = ""
        self.sentences: dict[int, dict] = {}
        self.finished_lines: dict[int, tuple[float, float, str]] = {}
        self.delivered: set[int] = set()   # 已返回给前端的行
        self.partial = ""
        self.usage = None
        self.ws: WSConn | None = None
        self.reader: threading.Thread | None = None
        try:
            self._open()
        except Exception:
            self.close()
            raise

    # ---------------- 连接与事件 ----------------

    def _open(self) -> None:
        url = f"{paths.WS_ASR_URL}?model={quote(self.model)}"
        try:
            self.ws = self._connect(url, force_refresh=False)
        except RuntimeError as e:
            msg = str(e)
            if " 401 " in msg or "401" in msg or "15056" in msg:
                print(f"[wb-live] 握手被拒，刷新登录态后重试: {msg[:160]}", flush=True)
                self.ws = self._connect(url, force_refresh=True)
            else:
                raise
        # 读线程必须在发 asr.start 之前就起来：asr.started / 错误事件都是靠它收的，
        # 否则这里等 started 时没人读 socket，必然 8 秒超时（实时上屏一直没字）。
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()
        self.ws.send_text(json.dumps({"event": "asr.start",
                                      "audio": {"format": "pcm", "sample_rate": 16000, "channel": 1}}))
        deadline = time.time() + 8.0
        while not self.started.is_set() and not self.error and time.time() < deadline:
            self.started.wait(0.2)
        if self.error:
            raise RuntimeError(self.error)
        if not self.started.is_set():
            raise RuntimeError("WorkBuddy 语音识别 8 秒内未返回 asr.started")

    def _connect(self, url: str, force_refresh: bool) -> WSConn:
        token, uid = auth.access_token(force_refresh=force_refresh)
        rid = str(uuid.uuid4())
        headers = {
            "Authorization": f"Bearer {token}",
            "X-User-Id": uid,
            "X-Request-ID": rid,
            "X-Conversation-ID": f"voice-{rid}",
            "X-Conversation-Request-ID": rid.replace("-", ""),
            "X-Conversation-Message-ID": str(uuid.uuid4()),
            "X-IDE-Type": "WorkBuddy",
            "X-IDE-Name": "WorkBuddy",
            "User-Agent": "WorkBuddy/5.13.2",
        }
        return WSConn(url, headers=headers, timeout=10.0, label="WorkBuddy 实时识别")

    def _read_loop(self) -> None:
        while not self.stop_flag:
            try:
                msg = self.ws.recv() if self.ws else None
            except TimeoutError:
                continue
            except Exception as e:  # noqa: BLE001
                self._fail(f"WorkBuddy 语音识别连接中断：{e}")
                break
            if msg is None:
                self._fail("WorkBuddy 语音识别连接已断开")
                break
            op, data = msg
            if op != 0x1:
                continue
            try:
                ev = json.loads(data.decode("utf-8", "replace"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(ev, dict):
                self._on_event(ev)

    def _fail(self, msg: str) -> None:
        if not self.finished.is_set():
            with self.lock:
                self.error = self.error or msg
        self.finished.set()

    def _on_event(self, ev: dict) -> None:
        name = str(ev.get("event") or ev.get("type") or "")
        if name == "asr.started":
            self.started.set()
            return
        code = ev.get("code")
        if name == "error" or (code is not None and code != 0):
            data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            msg = (ev.get("msg") or ev.get("message") or data.get("message")
                   or (f"code {code}" if code is not None else "未知错误"))
            self._fail(f"WorkBuddy 语音识别返回错误：{msg}")
            return
        if name not in ("asr.result", "asr.done", "asr.end"):
            return
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        with self.lock:
            arr = data.get("sentences") if isinstance(data.get("sentences"), list) else []
            for s in arr:
                if not isinstance(s, dict):
                    continue
                try:
                    idx = int(s.get("index") or 0)
                except (TypeError, ValueError):
                    continue
                prev = self.sentences.get(idx) or {}
                begin = s.get("begin_time", prev.get("begin_ms", 0))
                end = s.get("end_time", prev.get("end_ms", 0))
                try:
                    begin_ms, end_ms = float(begin or 0), float(end or 0)
                except (TypeError, ValueError):
                    begin_ms, end_ms = float(prev.get("begin_ms", 0)), float(prev.get("end_ms", 0))
                self.sentences[idx] = {
                    "text": str(s.get("text", prev.get("text", "")) or ""),
                    "begin_ms": begin_ms,
                    "end_ms": end_ms,
                    "final": bool(s.get("is_final")),
                }
            ordered = sorted(self.sentences.items())
            for idx, s in ordered:
                if s["final"] and s["text"] and idx not in self.finished_lines:
                    a, b = s["begin_ms"] / 1000.0, s["end_ms"] / 1000.0
                    self.finished_lines[idx] = (a, max(a, b), s["text"])
            self.partial = "".join(s["text"] for _, s in ordered
                                   if not s["final"] and s["text"]).strip()
            if name == "asr.done":
                self.usage = ev.get("usage") or data.get("usage") or self.usage
        if name == "asr.done":
            self.finished.set()

    # ---------------- 对外：推流 / 快照 / 收尾 ----------------

    def push(self, pcm: bytes) -> dict:
        self.last_active = time.time()
        with self.lock:
            err, done = self.error, self.finished.is_set()
        if err:
            raise RuntimeError(err)
        if done:
            raise RuntimeError("WorkBuddy 语音识别会话已结束")
        try:
            self.ws.send_binary(pcm)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"向 WorkBuddy 发送音频失败：{e}") from e
        return self._snapshot(take=True)

    def _snapshot(self, take: bool = False, text: str | None = None) -> dict:
        with self.lock:
            lines = []
            for idx in sorted(self.finished_lines, key=lambda k: self.finished_lines[k][0]):
                if idx in self.delivered:
                    continue
                a, b, t = self.finished_lines[idx]
                lines.append([round(a, 2), round(b, 2), t])
                if take:
                    self.delivered.add(idx)
            part = self.partial if text is None else text
            return {"ok": True, "lines": lines, "text": part}

    def end(self) -> dict:
        self.last_active = time.time()
        try:
            if not self.finished.is_set() and self.ws is not None:
                try:
                    self.ws.send_text(json.dumps({"event": "asr.end"}))
                except Exception:  # noqa: BLE001
                    pass
                self.finished.wait(6.0)
        except Exception as e:  # noqa: BLE001
            self.error = self.error or str(e)
        # 云端还没标 final 的尾句也收进来，避免最后一句丢字
        if self.started.is_set():
            with self.lock:
                for idx, s in sorted(self.sentences.items()):
                    if idx not in self.finished_lines and s["text"]:
                        a, b = s["begin_ms"] / 1000.0, s["end_ms"] / 1000.0
                        self.finished_lines[idx] = (a, max(a, b), s["text"])
        out = self._snapshot(take=True, text="")
        out["usage"] = self.usage
        out["error"] = self.error or ""
        out["ok"] = not self.error
        if self.error:
            out["detail"] = self.error
        self.stop_flag = True
        self.close()
        return out

    def close(self) -> None:
        self.stop_flag = True
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:  # noqa: BLE001
            pass
        self.finished.set()


# ---------------- 会话注册表（按 sid） ----------------

def _sweep() -> list:
    cut = time.time() - IDLE_SECONDS
    stale = []
    with _LOCK:
        for sid, s in list(_SESSIONS.items()):
            if s.last_active < cut:
                stale.append(_SESSIONS.pop(sid, None))
    return [s for s in stale if s is not None]


def live_get(sid: str) -> CloudAsrSession:
    for old in _sweep():
        try:
            old.close()
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        cur = _SESSIONS.get(sid)
    if cur is not None:
        return cur
    sess = CloudAsrSession(sid)
    with _LOCK:
        existing = _SESSIONS.get(sid)
        if existing is not None:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass
            return existing
        _SESSIONS[sid] = sess
    return sess


def live_start(sid: str) -> dict:
    """建立实时识别会话（在会话表里登记）；失败直接抛异常由调用方转 503。"""
    live_get(sid)
    return {"ok": True, "sid": sid, "model": paths.ASR_MODEL}


def live_end(sid: str) -> dict:
    with _LOCK:
        sess = _SESSIONS.pop(sid, None)
    if sess is None:
        return {"ok": True, "lines": [], "text": "", "usage": None, "sid": sid}
    try:
        out = sess.end()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": str(e), "error": str(e), "lines": [], "text": "", "sid": sid}
    out["sid"] = sid
    return out


def close_all() -> None:
    with _LOCK:
        sessions = list(_SESSIONS.values())
        _SESSIONS.clear()
    for s in sessions:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass
