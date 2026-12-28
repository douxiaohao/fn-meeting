"""HTTP 服务装配：Handler 组合、Unix Socket / TCP 双入口与 main()。"""

from __future__ import annotations

import os
import socket
import threading
from http.server import ThreadingHTTPServer

from . import auth as auth_mod
from . import external as external_mod
from .api_accounts import AccountsMixin
from .api_admin import AdminMixin
from .api_base import BaseHandler
from .api_config import ConfigMixin
from .api_dispatch import DispatchMixin
from .api_live import LiveMixin
from .api_meeting import MeetingMixin
from .api_tmeet import TmeetMixin
from .config import APP_PORT, DATA_DIR, SOCKET_PATH, UPLOAD_DIR, WEBROOT
from .db import init_db
from .tmeet import tmeet_backfill_owner, tmeet_migrate_legacy, tmeet_ready, tmeet_scheduler
from .voiceprint import backfill_record_durations, migrate_voiceprint_owners, vp_health_async
from .wb_internal import rewards as wb_rewards


class Handler(DispatchMixin, AccountsMixin, AdminMixin, TmeetMixin, ConfigMixin,
              LiveMixin, MeetingMixin, BaseHandler):
    """fn-meeting HTTP 请求处理：按域拆成多个 mixin，这里组合成一个类。"""

    zone = "gateway"


class ExternalHandler(Handler):
    """外部账号密码登录入口（独立监听端口）：忽略网关身份头，只认会话 Cookie。"""

    zone = "external"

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

def _children_stop():
    """应用退出时回收内置 WorkBuddy CLI 网关与内置声纹服务子进程。"""
    for fn in ("wb_internal", "vp_builtin"):
        try:
            mod = __import__(f"fnmeeting.{fn}", fromlist=["stop"])
            mod.stop()
        except Exception:  # noqa: BLE001
            pass
    try:
        external_mod.stop()
    except Exception:  # noqa: BLE001
        pass


def _install_child_cleanup() -> None:
    """SIGTERM / SIGINT / 正常退出时先停子进程，再按原行为退出。"""
    import atexit
    import signal

    atexit.register(_children_stop)
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            old = signal.getsignal(sig)
            def _handler(signum, frame, _old=old):
                _children_stop()
                if callable(_old):
                    _old(signum, frame)
                else:
                    raise SystemExit(0)
            signal.signal(sig, _handler)
        except Exception:  # noqa: BLE001
            pass


def main():
    _install_child_cleanup()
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

    # 1.19.0：若之前开启了外部账号密码登录入口，启动时恢复监听（默认关闭不监听）
    try:
        gs = auth_mod.gateway_settings()
        if gs.get("enabled"):
            external_mod.start(int(gs["port"]), str(gs["bind"]))
    except Exception as e:  # noqa: BLE001
        print(f"[external] 启动外部登录入口失败: {e}", flush=True)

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

    # 1.18.0：内置 CLI 每日积分任务（00:10 签到 + 派猫，05:00 补领奖；未登录/外部模式自动跳过）
    threading.Thread(target=wb_rewards.scheduler, daemon=True).start()

    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
