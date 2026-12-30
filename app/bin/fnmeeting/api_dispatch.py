"""路由表与分发：do_GET/POST/DELETE、健康检查、能力探测与 WorkBuddy 登录接口。"""

from __future__ import annotations

import hmac
import inspect
import re
import traceback
from urllib.error import HTTPError
from urllib.parse import urlsplit

from . import auth as auth_mod
from .cloud import wb_llm_check
from .config import CFG, GATEWAY_PREFIX, VERSION, rt_enabled, wb_mode
from .local_ai import (
    asr_provider,
    local_asr_health,
    local_asr_model,
    local_sv_health,
    vp_local_like,
    vp_provider,
    vp_threshold,
)
from .processing import rt_ready
from .qwen import qwen_check, qwen_model, remember_qwen_sid
from .rt import gen_rt_ticket, remember_rt_provider
from .voiceprint import vp_health_async
from .wb import (
    WB_ASR_MODEL,
    wb_asr_check,
    wb_credits_query,
    wb_login_desktop_restart,
    wb_login_poll,
    wb_login_start,
    workbuddy_separates_speakers,
)

MEETING_RE = re.compile(r"/api/meetings/([0-9a-f\-]{36})")
MEETING_ACTION_RE = re.compile(r"/api/meetings/([0-9a-f\-]{36})/(update|resummarize|chunk|finish|live|vp-retry|merge-speakers|ai-edit)")
# 纪要版本记录：GET 列表 / GET 单版本 / POST 回退
VERSIONS_RE = re.compile(r"/api/meetings/([0-9a-f\-]{36})/versions(?:/(\d+))?(?:/(revert))?")

# 1.20.3：参数配置与账号管理的写操作只允许经飞牛 NAS 入口（gateway）发起；
# 外部入口（Lucky 反代 / 独立登录端口）即便是管理员账号也只能查看，不能修改。
NAS_ONLY_WRITE_PATHS = frozenset({
    "/api/config",
    "/api/admin/auth-gateway",
    "/api/admin/accounts/create",
    "/api/admin/accounts/update",
    "/api/admin/accounts/password",
    "/api/admin/accounts/delete",
    "/api/admin/accounts/revoke",
    "/api/admin/accounts/unlock",
    "/api/admin/tokens/create",
    "/api/admin/tokens/revoke",
    "/api/admin/sources",
    "/api/wb/login/start",
    "/api/wb/login/desktop-restart",
    "/api/wb/logout",
    "/api/wb/rewards/run",
})


class DispatchMixin:
    """路由表与分发：do_GET/POST/DELETE、健康检查、能力探测与 WorkBuddy 登录接口。"""

    def _health(self):
        return self._send_json({"ok": True, "service": "fn-meeting", "version": VERSION})

    def _me(self):
        if self._zone() == "external":
            ctx = self._session_ctx()
            if not ctx:
                bctx = self._bearer_ctx()
                if bctx:
                    acct = bctx["account"]
                    uid = acct.get("linked_uid") or ("ext:%s" % acct["id"])
                    return self._send_json({
                        "uid": uid,
                        "name": acct.get("display_name") or acct.get("username"),
                        "admin": False,
                        "auth": "token",
                        "authenticated": True,
                        "linked_uid": acct.get("linked_uid") or "",
                        "account_id": acct["id"],
                        "account_name": acct["username"],
                        "token_name": bctx["name"],
                        "scopes": bctx["scopes"],
                        "must_change_password": bool(acct.get("must_change_password")),
                        "headers": [],
                    })
                return self._send_json({
                    "uid": "", "name": "", "admin": False,
                    "auth": "external", "authenticated": False,
                    "linked_uid": "", "headers": [],
                })
            acct = ctx["account"]
            uid = acct.get("linked_uid") or ("ext:%s" % acct["id"])
            return self._send_json({
                "uid": uid,
                "name": acct.get("display_name") or acct.get("username"),
                "admin": bool(acct.get("is_admin")),
                "auth": "session",
                "authenticated": True,
                "linked_uid": acct.get("linked_uid") or "",
                "account_id": acct["id"],
                "account_name": acct["username"],
                "must_change_password": bool(acct.get("must_change_password")),
                "headers": [],
            })
        uid, name, admin = self._identity()
        hkeys = [k for k in self.headers.keys() if k.lower().startswith("x-trim")]
        return self._send_json({
            "uid": uid, "name": name, "admin": admin, "headers": hkeys,
            "auth": "local-debug" if uid == "local" else "gateway",
            "authenticated": uid not in ("", "unknown"),
            "linked_uid": "",
        })

    def _external_write_guard(self, path: str) -> bool:
        """外部入口写操作统一守卫：CSRF 令牌 + Origin 同源 + 强制改密拦截。

        设备令牌（Bearer）不依赖浏览器 Cookie，不存在 CSRF 面，跳过 CSRF / Origin 校验，
        但强制改密拦截与 scope 白名单（见 _token_guard）照旧生效。
        """
        if self._zone() != "external" or path == "/api/auth/login":
            return True
        bctx = self._bearer_ctx()
        if bctx:
            if bctx["account"].get("must_change_password"):
                self._send_json({"detail": "请先修改初始密码",
                                 "code": "must_change_password"}, 403)
                return False
            return True
        ctx = self._session_ctx()
        if not ctx:
            return True     # 未登录交给各接口返回 401，不在此处泄露信息
        if path not in ("/api/auth/logout", "/api/auth/password"):
            if ctx["account"].get("must_change_password"):
                self._send_json({"detail": "请先修改初始密码",
                                 "code": "must_change_password"}, 403)
                return False
        csrf = (self.headers.get("X-CSRF-Token") or "").strip()
        want = ctx["session"].get("csrf_token") or ""
        if not csrf or not want or not hmac.compare_digest(csrf, want):
            self._send_json({"detail": "CSRF 校验失败，请刷新页面后重试",
                             "code": "csrf"}, 403)
            return False
        if not self._origin_ok():
            self._send_json({"detail": "请求来源校验失败", "code": "origin"}, 403)
            return False
        return True

    def _nas_only_guard(self, path: str) -> bool:
        """配置 / 账号管理的写操作仅允许飞牛 NAS 入口（gateway）；外部入口只读。返回 False 表示已响应。"""
        if self._zone() == "gateway" or path not in NAS_ONLY_WRITE_PATHS:
            return True
        _, _, is_admin = self._identity()
        if not is_admin:
            # 未登录 / 非管理员交给各接口按「请先登录 / 仅管理员可访问」拒绝，保持原有错误语义
            return True
        ctx = self._session_ctx()
        acct = ctx["account"] if ctx else {}
        auth_mod.audit("nas_write_denied", False, int(acct.get("id") or 0),
                       str(acct.get("username") or ""), self._client_ip(),
                       (self.headers.get("User-Agent") or "")[:200], "POST " + path[:80])
        self._send_json({"detail": "参数配置与账号管理仅支持通过飞牛 NAS 访问时修改，外部入口仅可查看",
                         "code": "nas_only"}, 403)
        return False

    def _token_route_scope(self, method: str, path: str) -> tuple[bool, str]:
        """设备令牌允许访问的接口与所需 scope（最小权限白名单）。"""
        if method == "GET":
            if path in ("/api/me", "/api/caps", "/api/meetings", "/api/speakers",
                        "/api/auth/session"):
                return True, "read"
            if MEETING_RE.fullmatch(path) or path.startswith("/media/"):
                return True, "read"
            if VERSIONS_RE.fullmatch(path):
                return True, "read"
            return False, "read"
        if method == "POST" and path in ("/api/import/audio", "/api/meetings"):
            return True, "upload"
        return False, ""

    def _token_guard(self, method: str, path: str) -> bool:
        """外部入口设备令牌守卫：令牌有效性、按令牌限流、scope 白名单。返回 False 表示已响应。"""
        if self._zone() != "external" or not path.startswith("/api/"):
            return True
        if not self._bearer_header():
            return True
        ip = self._client_ip()
        ua = (self.headers.get("User-Agent") or "")[:200]
        bctx = self._bearer_ctx()
        if not bctx:
            auth_mod.audit("token_fail", False, 0, "", ip, ua, f"{method} {path[:80]}")
            self._send_json({"detail": "设备令牌无效或已过期", "code": "invalid_token"}, 401)
            return False
        try:
            auth_mod.check_rate("token:%d" % bctx["token_id"], "device")
        except auth_mod.RateLimitError as e:
            self._send_json({"detail": e.detail, "code": "rate_limited",
                             "retry_after": e.retry_after}, 429,
                            {"Retry-After": str(e.retry_after)})
            return False
        allowed, need = self._token_route_scope(method, path)
        if not allowed or need not in (bctx.get("scopes") or []):
            auth_mod.audit("token_denied", False, bctx["account"]["id"],
                           bctx["account"]["username"], ip, ua,
                           f"{method} {path[:80]} need={need or '-'}")
            self._send_json({"detail": "设备令牌权限不足或该接口不向设备令牌开放",
                             "code": "forbidden_scope"}, 403)
            return False
        return True

    def _caps(self):
        """各能力当前是否可用。不含凭据，未登录也可访问（首页据此决定是否显示录音开关）。"""
        provider = vp_provider()
        rt_ok, rt_why = rt_ready()
        vp_ready = None
        vp_err = ""
        if vp_local_like(provider):
            h = local_sv_health()
            vp_ok = bool(h.get("ok"))
            vp_ready = vp_ok
            vp_err = h.get("error") or ""
        else:
            vp_ok = bool((CFG.get("TC_API_SECRETID") or "").strip()
                         and (CFG.get("TC_API_SECRETKEY") or "").strip())
            if vp_ok:
                st = vp_health_async()
                if st.get("checked"):
                    vp_ready = bool(st.get("ok"))
                    vp_err = st.get("error") or ""
        return self._send_json({
            "realtime": rt_ok,
            "rt_enabled": rt_enabled(),
            "rt_why": rt_why,
            "rt_provider": asr_provider("rt"),
            "off_provider": asr_provider("off"),
            "wb_mode": wb_mode(),
            "wb_sep": workbuddy_separates_speakers(),
            "voiceprint": vp_ok,
            "voiceprint_ready": vp_ready,
            "voiceprint_error": vp_err,
            "vp_provider": provider,
            "threshold": vp_threshold(),
            "rt_engine": (local_asr_model() if asr_provider("rt") == "local"
                          else (qwen_model("rt") if asr_provider("rt") == "qwen"
                                else (WB_ASR_MODEL if asr_provider("rt") == "workbuddy"
                                      else CFG.get("TC_RT_ENGINE", "bigmodel")))),
        })

    def _asr_ticket(self):
        """签发实时识别票据。需登录；经本应用转发的通道会把 sid 绑定到当前用户。"""
        ident = self._require_login()
        if not ident:
            return None
        uid = ident[0]
        _, tq = self._current_path()
        try:
            t = gen_rt_ticket(uid)
            # 记下这场会实际用的通道，结束记账时按它落账（本地/Qwen 不该记腾讯的钱）
            meeting = (tq.get("meeting") or [""])[0].strip()
            remember_rt_provider(meeting, t.get("mode") or "tencent")
            if t.get("mode") == "qwen" and t.get("sid"):
                remember_qwen_sid(t["sid"], meeting)
            return self._send_json(t)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 503)

    def _asr_local_check(self):
        if not self._require_admin():
            return None
        h = local_asr_health(force=True)
        h.pop("at", None)
        h["model_setting"] = local_asr_model()
        h["rt_provider"] = asr_provider("rt")
        h["off_provider"] = asr_provider("off")
        return self._send_json(h)

    def _asr_qwen_check(self):
        if not self._require_admin():
            return None
        return self._send_json(qwen_check())

    def _llm_wb_check(self):
        if not self._require_admin():
            return None
        return self._send_json(wb_llm_check())

    def _asr_wb_check(self):
        if not self._require_admin():
            return None
        return self._send_json(wb_asr_check())

    def _wb_credits(self):
        if not self._require_admin():
            return None
        return self._send_json(wb_credits_query())

    def _wb_notice(self):
        """内置 WorkBuddy 未登录提示（首页 / 参数配置页顶部）：只读，未登录也返回（仅布尔与文案，不含凭据）。"""
        try:
            from .wb_internal import wb_notice
            return self._send_json(wb_notice())
        except Exception as e:  # noqa: BLE001
            return self._send_json({"show": False, "error": str(e)})

    def _wb_login_start(self):
        """发起 WorkBuddy 登录（仅管理员）：返回网页登录地址。"""
        if not self._require_admin():
            return None
        try:
            return self._send_json(wb_login_start())
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)

    def _wb_login_status(self):
        """确认内置 CLI 登录状态（仅管理员）：只读登录态与已有网关状态，不拉起子进程。"""
        if not self._require_admin():
            return None
        try:
            from . import wb_internal
            return self._send_json(wb_internal.status(start=False))
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)

    def _wb_login_poll(self, query):
        ident = self._require_admin()
        if not ident:
            return None
        try:
            return self._send_json(wb_login_poll((query or {}).get("state", [""])[0]))
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)

    def _wb_logout(self):
        """退出 WorkBuddy（仅管理员）：内置 CLI 模式清理登录态，外部模式无此操作。"""
        if not self._require_admin():
            return None
        if wb_mode() != "internal":
            return self._send_json({"detail": "外部中继模式请在中继侧管理登录态"}, 400)
        from .wb_internal import auth
        try:
            return self._send_json(auth.logout())
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)

    def _wb_rewards_status(self):
        """每日积分任务状态（仅管理员）：只读，不触发签到/派猫请求。"""
        if not self._require_admin():
            return None
        try:
            from .wb_internal import rewards
            return self._send_json(rewards.status())
        except Exception as e:  # noqa: BLE001
            return self._send_json({"detail": str(e)}, 502)

    def _wb_rewards_run(self):
        """立即执行一次每日积分任务（仅管理员）：body 可选 {"tasks":["checkin","travel"]}。"""
        if not self._require_admin():
            return None
        try:
            import json
            raw = self._read_body()
            payload = json.loads(raw or b"{}")
            if not isinstance(payload, dict):
                payload = {}
            tasks = payload.get("tasks")
            from .wb_internal import rewards
            return self._send_json(rewards.run(tasks))
        except Exception as e:  # noqa: BLE001
            return self._send_json({"ok": False, "error": str(e)}, 502)

    def _wb_login_desktop_restart(self):
        ident = self._require_admin()
        if not ident:
            return None
        try:
            return self._send_json(wb_login_desktop_restart())
        except Exception as e:  # noqa: BLE001
            # 桌面客户端一退出容器就会重启，应答可能来不及送达；连接中断不代表指令没发出
            msg = str(e)
            if "连不上" in msg:
                return self._send_json({"ok": False, "hint": "重启指令可能已发出（连接在容器重启时断开）；"
                                                "请稍后点「检测 WorkBuddy 通道」确认"})
            return self._send_json({"detail": msg}, 502)

    # GET：路径 -> 处理方法名。新增 GET 接口只需在此登记一行。
    # 标 admin 的仅管理员可用；/api/admin/ 前缀下未标注的接口是「按本人数据」返回的，
    # 登录用户均可调用，并不要求管理员。
    GET_ROUTES = {
        "/api/health": "_health",
        "/api/me": "_me",
        "/api/auth/session": "_auth_session",
        "/api/caps": "_caps",
        "/api/asr/ticket": "_asr_ticket",
        "/api/asr/local/check": "_asr_local_check",   # admin
        "/api/asr/qwen/check": "_asr_qwen_check",     # admin
        "/api/llm/wb/check": "_llm_wb_check",         # admin
        "/api/asr/wb/check": "_asr_wb_check",         # admin
        "/api/asr/wb/credits": "_wb_credits",         # admin
        "/api/wb/login/status": "_wb_login_status",  # admin
        "/api/wb/login/poll": "_wb_login_poll",      # admin
        "/api/wb/rewards/status": "_wb_rewards_status",  # admin
        "/api/wb/notice": "_wb_notice",
        "/api/config": "_get_config",
        "/admin": "_serve_admin_page",
        "/admin/": "_serve_admin_page",
        "/admin.html": "_serve_admin_page",
        "/api/admin/overview": "_admin_overview",
        "/api/admin/meetings": "_admin_meetings",
        "/api/admin/auth-gateway": "_admin_gateway_get",     # admin
        "/api/admin/accounts": "_admin_accounts_list",       # admin
        "/api/admin/accounts/nas-users": "_admin_accounts_nas_users",  # admin
        "/api/admin/accounts/sessions": "_admin_accounts_sessions",    # admin
        "/api/admin/tokens": "_admin_tokens_list",                     # admin
        "/api/admin/speakers": "_admin_speakers",
        "/api/admin/speakers/trace": "_admin_speaker_trace",
        "/api/admin/ai-stats": "_admin_ai_stats",
        "/api/admin/ai-calls": "_admin_ai_calls",
        "/api/admin/ai-calls/titles": "_admin_ai_call_titles",
        "/api/admin/logs": "_admin_logs",
        "/api/tmeet/status": "_tmeet_status",
        "/api/sources": "_sources_list",
        "/api/tmeet/login-status": "_tmeet_login_status",
        "/api/tmeet/items": "_tmeet_items",
        "/api/meetings": "_list_meetings",
        "/api/speakers": "_list_speakers",
        "/api/speaker-groups": "_list_speaker_groups",
    }

    # POST：路径 -> 处理方法名
    POST_ROUTES = {
        "/api/auth/login": "_auth_login",
        "/api/auth/logout": "_auth_logout",
        "/api/auth/password": "_auth_password",
        "/api/admin/auth-gateway": "_admin_gateway_post",        # admin
        "/api/admin/accounts/create": "_admin_accounts_create",  # admin
        "/api/admin/accounts/update": "_admin_accounts_update",  # admin
        "/api/admin/accounts/password": "_admin_accounts_password",  # admin
        "/api/admin/accounts/delete": "_admin_accounts_delete",  # admin
        "/api/admin/accounts/revoke": "_admin_accounts_revoke",  # admin
        "/api/admin/accounts/unlock": "_admin_accounts_unlock",  # admin
        "/api/admin/tokens/create": "_admin_tokens_create",       # admin
        "/api/admin/tokens/revoke": "_admin_tokens_revoke",       # admin
        "/api/admin/sources": "_admin_sources_save",              # admin
        "/api/meetings": "_create_meeting",
        "/api/import/text": "_import_text",
        "/api/import/audio": "_create_meeting",
        "/api/meetings/init": "_init_meeting",
        "/api/config": "_save_config",
        "/api/asr/live": "_asr_live",
        "/api/asr/live/end": "_asr_live_end",
        "/api/admin/speakers/delete": "_admin_delete_speaker",
        "/api/admin/speakers/add": "_admin_add_speaker",
        "/api/admin/vp-probe": "_admin_vp_probe",
        "/api/admin/vp-migrate": "_admin_vp_migrate",
        "/api/tmeet/login": "_tmeet_login",
        "/api/tmeet/sync": "_tmeet_sync",
        "/api/tmeet/backfill": "_tmeet_backfill",
        "/api/tmeet/logout": "_tmeet_logout",
        "/api/wb/login/start": "_wb_login_start",            # admin
        "/api/wb/login/desktop-restart": "_wb_login_desktop_restart",  # admin
        "/api/wb/logout": "_wb_logout",                      # admin
        "/api/wb/rewards/run": "_wb_rewards_run",            # admin
    }

    # POST /api/meetings/{id}/{action} -> 处理方法名
    MEETING_ACTIONS = {
        "update": "_update_meeting",
        "resummarize": "_resummarize",
        "chunk": "_add_chunk",
        "finish": "_finish_meeting",
        "vp-retry": "_retry_voiceprint",
        "merge-speakers": "_merge_speakers",
        "ai-edit": "_ai_edit_report",
    }

    def _call_route(self, routes: dict, path: str, query: dict):
        """按路由表调用处理方法。未命中返回 False，由调用方继续做正则路由与静态文件。

        是否传入 query 由处理方法的签名决定（除 self 外还声明了参数才传），
        这样新增接口时不需要再维护一份「哪些接口要 query」的名单。
        """
        name = routes.get(path)
        if not name:
            return False
        fn = getattr(self, name)
        if inspect.signature(fn).parameters:
            fn(query)
        else:
            fn()
        return True

    def do_GET(self):
        raw_path = urlsplit(self.path).path
        # 网关入口 /app/fn-meeting 不带结尾斜杠时，相对路径会解析到 /app/ 下，
        # 这里补一个 302 到带斜杠的地址，保证前端资源与 API 都能正确解析。
        if (GATEWAY_PREFIX and raw_path.rstrip("/") == GATEWAY_PREFIX.rstrip("/")
                and not raw_path.endswith("/")):
            self.send_response(302)
            self.send_header("Location", GATEWAY_PREFIX + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path, query = self._current_path()
        try:
            if not self._token_guard("GET", path):
                return None
            # 外部登录接口只在外部入口有效；飞牛网关入口统一 404
            if self._zone() == "gateway" and path.startswith("/api/auth/"):
                return self._send_json({"detail": "Not Found"}, 404)
            if self._call_route(self.GET_ROUTES, path, query):
                return None
            mv = VERSIONS_RE.fullmatch(path)
            if mv:
                if mv.group(2):
                    return self._report_version_get(mv.group(1), int(mv.group(2)))
                return self._report_versions(mv.group(1))
            m = MEETING_ACTION_RE.fullmatch(path)
            if m and m.group(2) == "live":
                return self._live_state(m.group(1))
            m2 = MEETING_RE.fullmatch(path)
            if m2:
                return self._get_meeting(m2.group(1))
            if path.startswith("/media/"):
                return self._serve_media(path[len("/media/"):], query)
            return self._serve_static(path)
        except HTTPError:
            raise
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    def do_HEAD(self):
        path, query = self._current_path()
        if path.startswith("/media/"):
            return self._serve_media(path[len("/media/"):], query, head=True)
        if path in ("/api/health",):
            return self._send_json({"ok": True})
        return self._send_text("", 200)

    def do_POST(self):
        path, query = self._current_path()
        try:
            if self._zone() == "gateway" and path.startswith("/api/auth/"):
                return self._send_json({"detail": "Not Found"}, 404)
            if not self._token_guard("POST", path):
                return None
            if not self._external_write_guard(path):
                return None
            if not self._nas_only_guard(path):
                return None
            if self._call_route(self.POST_ROUTES, path, query):
                return None
            m = MEETING_ACTION_RE.fullmatch(path)
            if m:
                name = self.MEETING_ACTIONS.get(m.group(2))
                if name:
                    return getattr(self, name)(m.group(1))
            mv = VERSIONS_RE.fullmatch(path)
            if mv and mv.group(2) and mv.group(3) == "revert":
                return self._report_version_revert(mv.group(1), int(mv.group(2)))
            return self._send_json({"detail": "Not Found"}, 404)
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    def do_DELETE(self):
        path, _ = self._current_path()
        try:
            if not self._token_guard("DELETE", path):
                return None
            if not self._external_write_guard(path):
                return None
            m = MEETING_RE.fullmatch(path)
            if m:
                return self._delete_meeting(m.group(1))
            return self._send_json({"detail": "Not Found"}, 404)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)
