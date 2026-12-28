"""外部账号密码登录端口（第二个监听端口）的启停管理。

外部入口与飞牛网关入口共用同一套业务代码，但使用独立的 Handler（zone=external）：
完全忽略 X-Trim-* 身份头，禁用本机回环免登录管理员，只认本地账号的会话 Cookie。
"""

from __future__ import annotations

import threading
from http.server import ThreadingHTTPServer

_LOCK = threading.RLock()
_SERVER: ThreadingHTTPServer | None = None
_THREAD: threading.Thread | None = None
_STATE = {"running": False, "host": "", "port": 0, "bind": "", "error": ""}


class ExternalHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def start(port: int, bind: str) -> dict:
    """在 bind:port 启动外部入口监听；失败抛出 OSError 并记录错误状态。"""
    global _SERVER, _THREAD
    with _LOCK:
        if _SERVER is not None:
            stop_locked()
        from .api import ExternalHandler  # 延迟导入，避免与 api.py 循环依赖
        try:
            srv = ExternalHTTPServer((bind, int(port)), ExternalHandler)
        except Exception as e:  # noqa: BLE001
            _STATE.update({"running": False, "host": "", "port": int(port), "bind": bind,
                           "error": str(e)})
            raise
        srv.daemon_threads = True
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.3},
                             name="fn-meeting-external", daemon=True)
        t.start()
        _SERVER, _THREAD = srv, t
        _STATE.update({"running": True, "host": bind, "port": int(port), "bind": bind,
                       "error": ""})
        print(f"fn-meeting external login listening on {bind}:{port}", flush=True)
        return dict(_STATE)


def stop_locked() -> None:
    global _SERVER, _THREAD
    srv, t = _SERVER, _THREAD
    _SERVER, _THREAD = None, None
    if srv is not None:
        try:
            srv.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
    if t is not None and t.is_alive() and t is not threading.current_thread():
        try:
            t.join(timeout=3)
        except Exception:  # noqa: BLE001
            pass
    prev = dict(_STATE)
    _STATE.update({"running": False, "host": "", "port": prev.get("port", 0),
                   "bind": "", "error": ""})


def stop() -> None:
    with _LOCK:
        stop_locked()


def status() -> dict:
    with _LOCK:
        d = dict(_STATE)
        d["running"] = _SERVER is not None and bool(d.get("running"))
        # 运行中时对外显示「监听地址」
        if d["running"]:
            d["address"] = f"{d['bind']}:{d['port']}"
        else:
            d["address"] = ""
        return d


def is_running() -> bool:
    with _LOCK:
        return _SERVER is not None
