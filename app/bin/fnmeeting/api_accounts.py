"""认证接口（/api/auth/*）与账号管理接口（/api/admin/accounts*、auth-gateway）。

外部入口专属接口在网关入口返回 404；管理接口统一 _require_admin() 校验并写审计。
"""

from __future__ import annotations

import ipaddress
import json
import os
import time

from . import auth, external
from .config import APP_PORT, GATEWAY_PREFIX


def _bool(v, default=False):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "on", "yes")
    return default


class AccountsMixin:
    """认证与账号管理 HTTP 处理方法。"""

    # ---------- 通用辅助 ----------

    def _json_body(self, limit: int = 65536) -> dict:
        cl = int(self.headers.get("Content-Length") or 0)
        if cl > limit:
            raise ValueError("请求体过大")
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        raw = self._read_body() if (cl > 0 or "chunked" in te) else b""
        if len(raw) > limit:
            raise ValueError("请求体过大")
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            raise ValueError("请求体不是合法 JSON") from e
        if not isinstance(data, dict):
            raise ValueError("请求体格式错误")
        return data

    def _auth_fail(self, e: auth.AuthError):
        payload = {"detail": e.detail}
        if e.code:
            payload["code"] = e.code
        if isinstance(e, auth.RateLimitError):
            payload["retry_after"] = e.retry_after
            return self._send_json(payload, e.status,
                                   {"Retry-After": str(e.retry_after)})
        payload.update(e.extra)
        return self._send_json(payload, e.status)

    def _cookie_header(self, token: str, max_age: int, clear: bool = False) -> dict:
        secure = self._is_https_request()
        if clear:
            val = (f"{auth.COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
                   + ("; Secure" if secure else ""))
        else:
            val = (f"{auth.COOKIE_NAME}={token}; Path=/; Max-Age={int(max_age)};"
                   " HttpOnly; SameSite=Lax" + ("; Secure" if secure else ""))
        return {"Set-Cookie": val}

    def _actor_label(self) -> str:
        uid, name, _ = self._identity()
        return f"{name or ''}({uid or ''})" if uid else ""

    def _actor_account_id(self) -> int:
        ctx = self._session_ctx()
        return int(ctx["account"]["id"]) if ctx else 0

    def _ua(self) -> str:
        return (self.headers.get("User-Agent") or "")[:200]

    # ---------- 外部入口认证接口 ----------

    def _auth_session(self):
        if self._zone() != "external":
            return self._send_json({"detail": "Not Found"}, 404)
        ctx = self._session_ctx()
        if not ctx:
            bctx = self._bearer_ctx()
            if bctx:
                acct = bctx["account"]
                uid = acct.get("linked_uid") or ("ext:%s" % acct["id"])
                return self._send_json({
                    "authenticated": True,
                    "auth": "token",
                    "uid": uid,
                    "name": acct.get("display_name") or acct.get("username"),
                    "admin": False,
                    "token_name": bctx["name"],
                    "scopes": bctx["scopes"],
                    "expires_at": bctx.get("expires_at") or 0,
                    "csrf_token": "",
                    "must_change_password": bool(acct.get("must_change_password")),
                })
            return self._send_json({"authenticated": False, "auth": "external"})
        acct = ctx["account"]
        sess = ctx["session"]
        uid = acct.get("linked_uid") or ("ext:%s" % acct["id"])
        return self._send_json({
            "authenticated": True,
            "auth": "session",
            "uid": uid,
            "name": acct.get("display_name") or acct.get("username"),
            "admin": bool(acct.get("is_admin")),
            "account": {
                "id": acct["id"], "username": acct["username"],
                "display_name": acct.get("display_name") or acct["username"],
                "is_admin": bool(acct.get("is_admin")),
                "linked_uid": acct.get("linked_uid") or "",
                "must_change_password": bool(acct.get("must_change_password")),
            },
            "csrf_token": sess.get("csrf_token") or "",
            "expires_at": sess.get("expires_at") or 0,
            "must_change_password": bool(acct.get("must_change_password")),
        })

    def _auth_login(self):
        if self._zone() != "external":
            return self._send_json({"detail": "Not Found"}, 404)
        ip = self._client_ip()
        ua = self._ua()
        try:
            auth.check_rate(ip, "auth")
            auth.check_rate(ip, "login")
            payload = self._json_body(4096)
            settings = auth.gateway_settings()
            if settings.get("https_only") and not self._https_allowed():
                auth.audit("login_fail", False, 0, str(payload.get("username") or "")[:64],
                           ip, ua, "https_required")
                return self._send_json(
                    {"detail": "请通过 HTTPS 访问登录入口（反代需终止 TLS 并传递 HTTPS 标识）",
                     "code": "https_required"}, 400)
            username = str(payload.get("username") or "").strip()
            password = str(payload.get("password") or "")
            if not username or not password:
                return self._send_json({"detail": "请输入用户名和密码", "code": "empty"},
                                       400)
            res = auth.login_attempt(username, password, ip, ua)
            if not res.get("ok"):
                payload = {"detail": res.get("detail") or "用户名或密码错误"}
                if res.get("locked"):
                    payload["code"] = "locked"
                    payload["retry_after"] = int(res.get("retry_after") or 60)
                    return self._send_json(payload, res.get("status", 429),
                                           {"Retry-After": str(payload["retry_after"])})
                return self._send_json(payload, res.get("status", 401))
            hdrs = self._cookie_header(res["token"], auth.SESSION_ABS_MAX_SECONDS)
            return self._send_json({
                "ok": True,
                "account": res["account"],
                "csrf_token": res["csrf_token"],
                "must_change_password": res["must_change_password"],
            }, 200, hdrs)
        except auth.AuthError as e:
            return self._auth_fail(e)

    def _auth_logout(self):
        if self._zone() != "external":
            return self._send_json({"detail": "Not Found"}, 404)
        ctx = self._session_ctx()
        if ctx:
            auth.revoke_session_by_token(ctx.get("raw_token") or "")
            auth.audit("logout", True, ctx["account"]["id"], ctx["account"]["username"],
                       self._client_ip(), self._ua(), "")
        return self._send_json({"ok": True}, 200,
                               self._cookie_header("", 0, clear=True))

    def _auth_password(self):
        if self._zone() != "external":
            return self._send_json({"detail": "Not Found"}, 404)
        ctx = self._session_ctx()
        if not ctx:
            return self._send_json({"detail": "请先登录"}, 401)
        try:
            payload = self._json_body(4096)
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        try:
            res = auth.change_password(
                ctx["account"]["id"], str(payload.get("old_password") or ""),
                str(payload.get("new_password") or ""), self._client_ip(), self._ua())
        except auth.AuthError as e:
            return self._auth_fail(e)
        hdrs = self._cookie_header(res["token"], auth.SESSION_ABS_MAX_SECONDS)
        return self._send_json({"ok": True, "csrf_token": res["csrf_token"]}, 200, hdrs)

    # ---------- 管理员：外部登录入口开关 ----------

    def _admin_gateway_get(self):
        if not self._require_admin():
            return None
        settings = auth.gateway_settings()
        st = external.status()
        return self._send_json({
            "settings": settings,
            "server": st,
            "accounts_enabled": auth.count_enabled_accounts(),
            "accounts_total": len(auth.list_accounts()),
            "local_debug_admin": os.environ.get(
                "LOCAL_DEBUG_ADMIN", "").strip().lower() in ("1", "on", "true", "yes"),
            "app_port": APP_PORT,
            "gateway_prefix": GATEWAY_PREFIX,
        })

    def _admin_gateway_post(self):
        if not self._require_admin():
            return None
        ip = self._client_ip()
        ua = self._ua()
        actor = self._actor_label()
        try:
            payload = self._json_body(4096)
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        cur = auth.gateway_settings()
        enabled = _bool(payload.get("enabled", cur.get("enabled")), False)
        https_only = _bool(payload.get("https_only", cur.get("https_only", True)), True)
        bind = str(payload.get("bind", cur.get("bind")) or "").strip()
        try:
            port = int(payload.get("port", cur.get("port")))
        except (TypeError, ValueError):
            return self._send_json({"detail": "端口必须是数字"}, 400)
        if port < 1024 or port > 65535:
            return self._send_json({"detail": "端口需在 1024~65535 之间"}, 400)
        if port == APP_PORT:
            return self._send_json({"detail": "外部端口不能与内部服务端口相同"}, 400)
        try:
            ipaddress.IPv4Address(bind)
        except ValueError:
            return self._send_json({"detail": "绑定地址需为合法的 IPv4 地址（如 127.0.0.1 或 0.0.0.0）"}, 400)
        if enabled and auth.count_enabled_accounts() < 1:
            return self._send_json(
                {"detail": "请先创建并启用至少一个本地账号，再开启外部登录入口"}, 400)
        warning = ""
        if bind != "127.0.0.1":
            warning = ("当前绑定地址不是 127.0.0.1：请确保外部端口只允许反代访问（防火墙限制），"
                       "并由反代终止 HTTPS，不要把该端口直接暴露到公网。")
        st_before = external.status()
        was_enabled = bool(cur.get("enabled")) and bool(st_before.get("running"))
        try:
            if enabled:
                same = (st_before.get("running") and int(st_before.get("port") or 0) == port
                        and str(st_before.get("bind") or "") == bind)
                if not same:
                    if st_before.get("running"):
                        external.stop()
                    external.start(port, bind)
                settings = auth.save_gateway_settings({
                    "enabled": True, "port": port, "bind": bind, "https_only": https_only})
                if not was_enabled:
                    auth.audit("gateway_on", True, 0, actor, ip, ua,
                               f"bind={bind}:{port} https_only={https_only}")
            else:
                if st_before.get("running"):
                    external.stop()
                settings = auth.save_gateway_settings({
                    "enabled": False, "port": port, "bind": bind, "https_only": https_only})
                revoked = auth.revoke_all_sessions()
                if cur.get("enabled") or st_before.get("running"):
                    auth.audit("gateway_off", True, 0, actor, ip, ua,
                               f"sessions_revoked={revoked}")
        except Exception as e:  # noqa: BLE001
            external.stop()
            settings = auth.save_gateway_settings({
                "enabled": False, "port": port, "bind": bind, "https_only": https_only})
            auth.audit("gateway_on", False, 0, actor, ip, ua, f"failed={e}")
            return self._send_json(
                {"detail": f"启动外部入口失败：{e}", "settings": settings,
                 "server": external.status()}, 502)
        return self._send_json({
            "ok": True, "settings": settings, "server": external.status(),
            "warning": warning, "accounts_enabled": auth.count_enabled_accounts(),
        })

    # ---------- 管理员：账号管理 ----------

    def _admin_accounts_list(self):
        if not self._require_admin():
            return None
        return self._send_json({"items": auth.list_accounts(), "now": int(time.time())})

    def _admin_accounts_nas_users(self):
        if not self._require_admin():
            return None
        return self._send_json({"items": auth.nas_users()})

    def _admin_accounts_create(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body()
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        try:
            acc, generated_pw = auth.create_account(
                username=str(p.get("username") or ""),
                display_name=str(p.get("display_name") or ""),
                password=str(p.get("password") or ""),
                is_admin=_bool(p.get("is_admin"), False),
                linked_uid=str(p.get("linked_uid") or ""),
                must_change_password=_bool(p.get("must_change_password"), False),
                actor=actor, ip=ip, ua=ua)
        except auth.AuthError as e:
            return self._auth_fail(e)
        out = {"ok": True, "account": acc, "generated_password": bool(generated_pw)}
        if generated_pw:
            out["initial_password"] = generated_pw
        return self._send_json(out)

    def _admin_accounts_update(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body()
            aid = int(p.get("id") or 0)
        except (ValueError, TypeError) as e:
            return self._send_json({"detail": f"参数错误：{e}"}, 400)
        try:
            acc, merged = auth.update_account(
                aid, p, actor=actor, actor_account_id=self._actor_account_id(),
                ip=ip, ua=ua)
        except auth.AuthError as e:
            return self._auth_fail(e)
        return self._send_json({"ok": True, "account": acc, "merged": merged})

    def _admin_accounts_password(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body()
            aid = int(p.get("id") or 0)
        except (ValueError, TypeError) as e:
            return self._send_json({"detail": f"参数错误：{e}"}, 400)
        try:
            res = auth.reset_password(aid, actor=actor,
                                      must_change=_bool(p.get("must_change_password"), True),
                                      ip=ip, ua=ua)
        except auth.AuthError as e:
            return self._auth_fail(e)
        return self._send_json(res)

    def _admin_accounts_delete(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body()
            aid = int(p.get("id") or 0)
        except (ValueError, TypeError) as e:
            return self._send_json({"detail": f"参数错误：{e}"}, 400)
        try:
            res = auth.delete_account(aid, delete_data=_bool(p.get("delete_data"), False),
                                      actor=actor, ip=ip, ua=ua,
                                      actor_account_id=self._actor_account_id())
        except auth.AuthError as e:
            return self._auth_fail(e)
        return self._send_json(res)

    def _admin_accounts_revoke(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body()
            aid = int(p.get("id") or 0)
        except (ValueError, TypeError) as e:
            return self._send_json({"detail": f"参数错误：{e}"}, 400)
        try:
            return self._send_json(auth.revoke_account_sessions(
                aid, actor=actor, ip=ip, ua=ua))
        except auth.AuthError as e:
            return self._auth_fail(e)

    def _admin_accounts_unlock(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body()
            aid = int(p.get("id") or 0)
        except (ValueError, TypeError) as e:
            return self._send_json({"detail": f"参数错误：{e}"}, 400)
        try:
            return self._send_json(auth.unlock_account(aid, actor=actor, ip=ip, ua=ua))
        except auth.AuthError as e:
            return self._auth_fail(e)

    def _admin_accounts_sessions(self, query: dict):
        if not self._require_admin():
            return None
        aid = 0
        try:
            aid = int(str((query.get("account_id") or ["0"])[0] or 0))
        except ValueError:
            aid = 0
        sessions = auth.list_sessions(aid or None)
        audit_rows = auth.list_audit(aid or None, limit=80)
        return self._send_json({
            "sessions": sessions,
            "audit": audit_rows,
            "account_id": aid,
        })

    # ---------- 管理员：设备令牌（1.20.0，快捷指令 / Apple Watch） ----------

    def _admin_tokens_list(self, query: dict):
        if not self._require_admin():
            return None
        aid = 0
        try:
            aid = int(str((query.get("account_id") or ["0"])[0] or 0))
        except ValueError:
            aid = 0
        return self._send_json({
            "items": auth.list_device_tokens(aid or None),
            "now": int(time.time()),
            "scopes": list(auth.DEVICE_TOKEN_SCOPES),
        })

    def _admin_tokens_create(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body(4096)
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        try:
            aid = int(p.get("account_id") or 0)
            days = int(p.get("expires_days") or 0)
        except (TypeError, ValueError) as e:
            return self._send_json({"detail": f"参数错误：{e}"}, 400)
        try:
            res = auth.create_device_token(
                account_id=aid, name=str(p.get("name") or ""),
                scopes=p.get("scopes"), expires_days=days,
                actor=actor, ip=ip, ua=ua,
                source=str(p.get("source") or ""))
        except auth.AuthError as e:
            return self._auth_fail(e)
        return self._send_json({
            "ok": True, "token": res["token"], "info": res["info"],
            "warning": "令牌明文只显示这一次，请立即复制保存；丢失后只能吊销并重新生成。",
        })

    def _admin_tokens_revoke(self):
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body(4096)
            tid = int(p.get("id") or 0)
        except (ValueError, TypeError) as e:
            return self._send_json({"detail": f"参数错误：{e}"}, 400)
        try:
            return self._send_json(auth.revoke_device_token(
                tid, actor=actor, ip=ip, ua=ua))
        except auth.AuthError as e:
            return self._auth_fail(e)

    # ---------- 来源字典（1.23.0） ----------

    def _sources_list(self):
        """来源字典：登录用户可读，供首页/历史记录筛选与来源标签展示。"""
        ident = self._require_login()
        if not ident:
            return None
        from . import sources as sources_mod
        return self._send_json({
            "items": sources_mod.list_sources(),
            "icons": sources_mod.icon_keys(),
        })

    def _admin_sources_save(self):
        """管理员维护来源字典（仅 NAS 入口可写）；保存后首页/历史记录同步生效。"""
        if not self._require_admin():
            return None
        ip, ua, actor = self._client_ip(), self._ua(), self._actor_label()
        try:
            p = self._json_body(32768)
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        from . import sources as sources_mod
        try:
            items = sources_mod.save_sources(p.get("items"))
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        ident = self._identity()
        uname = str(ident[1] or "")
        try:
            auth.audit("sources_update", True, 0, uname, ip, ua,
                       f"by={actor} count={len(items)}")
        except Exception:  # noqa: BLE001
            pass
        return self._send_json({
            "ok": True, "items": items, "icons": sources_mod.icon_keys(),
        })
