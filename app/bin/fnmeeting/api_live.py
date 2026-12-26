"""实时上屏会话的鉴权与转发（WebSocket 代理）。"""

from __future__ import annotations

from urllib.parse import quote

from .config import wb_mode
from .local_ai import asr_provider, local_asr_model, local_asr_post
from .qwen import (
    _QWEN_LIVE,
    _QWEN_LIVE_LOCK,
    _QWEN_SID_MEETING,
    _WB_LIVE_LOCK,
    _WB_LIVE_SIDS,
    live_sid_owner,
    qwen_live_end,
    qwen_live_get,
    release_live_sid,
)
from .wb import wb_asr_http


class LiveMixin:
    """实时上屏会话的鉴权与转发（WebSocket 代理）。"""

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
                if wb_mode() == "internal":
                    # 内置 CLI：会话就在本进程（wb_internal.asr_live），直接推 PCM
                    from . import wb_internal
                    d = wb_internal.live_get(sid).push(body)
                else:
                    d = wb_asr_http("POST", f"/api/v1/asr/live/push?sid={quote(sid)}",
                                    raw=body, timeout=30)
            except Exception as e:  # noqa: BLE001
                with _WB_LIVE_LOCK:
                    _WB_LIVE_SIDS.discard(sid)
                if wb_mode() == "internal":
                    try:
                        from . import wb_internal
                        wb_internal.live_end(sid)
                    except Exception:  # noqa: BLE001
                        pass
                return self._send_json({"detail": str(e), "ok": False, "error": str(e),
                                        "lines": [], "text": ""}, 502)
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
            if wb_mode() == "internal":
                try:
                    from . import wb_internal
                    d = wb_internal.live_end(sid)
                except Exception as e:  # noqa: BLE001
                    d = {"ok": False, "detail": str(e), "error": str(e), "lines": [], "text": ""}
                return self._send_json(d)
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
