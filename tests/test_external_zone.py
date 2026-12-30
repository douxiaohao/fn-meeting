#!/usr/bin/env python3
"""1.19.0 外部账号密码登录入口隔离与端到端接口测试（真实服务子进程）。

覆盖：
  · 外部入口忽略 X-Trim-* 身份头、禁用本机回环免登录管理员；网关入口 /api/auth/* 404；
  · 外部账号登录、Cookie 属性、会话、关联 NAS 账号后的数据互通、未关联命名空间隔离；
  · CSRF 令牌 / Origin / Referer 校验、强制改密拦截、退出登录、密码轮换；
  · 管理员接口权限、最后管理员保护、锁定解锁、IP 限流、审计不泄露密码；
  · 打开/关闭外部监听、端口冲突、设置持久化与重启恢复、关闭时吊销全部会话。
"""
from __future__ import annotations

import http.client
import json
import socket
import sys
import time
import unittest
from http.cookies import SimpleCookie
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for p in (str(TESTS_DIR), str(ROOT / "app" / "bin")):
    if p not in sys.path:
        sys.path.insert(0, p)

from fnmeeting.api_base import BaseHandler  # noqa: E402
from test_api import ADMIN, ALICE, ServerFixture, make_meeting, make_server  # noqa: E402

STRONG_PW = "Str0ng!Pass9"
LONG_TEXT = "张三：今天我们对一下项目上线计划，接口联调周三前完成，测试用例周四提测，周五回归。"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_req(port: int, method: str, path: str, headers: dict | None = None, body=None,
             timeout: float = 15):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        hdrs.setdefault("Content-Type", "application/json")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    conn.request(method, path, body=data, headers=hdrs)
    r = conn.getresponse()
    raw = r.read()
    code = r.status
    hdict: dict[str, str] = {}
    cookies: list[str] = []
    for k, v in r.getheaders():
        lk = k.lower()
        if lk == "set-cookie":
            cookies.append(v)
        if lk in hdict:
            hdict[lk] += ", " + v
        else:
            hdict[lk] = v
    conn.close()
    try:
        js = json.loads(raw or b"null")
    except ValueError:
        js = raw.decode("utf-8", "replace")
    return code, js, hdict, cookies


class ExtClient:
    """绑定一个外部登录会话的 HTTP 小客户端。"""

    def __init__(self, port: int):
        self.port = port
        self.cookie = ""
        self.csrf = ""

    def req(self, method: str, path: str, headers: dict | None = None, body=None,
            use_csrf: bool = True, cookie: str | None = None, xff: str | None = None):
        hdrs = dict(headers or {})
        if xff:
            hdrs["X-Forwarded-For"] = xff
        ck = self.cookie if cookie is None else cookie
        if ck and "Cookie" not in hdrs:
            hdrs["Cookie"] = "fnm_sid=" + ck
        if use_csrf and method not in ("GET", "HEAD") and self.csrf \
                and "X-CSRF-Token" not in hdrs:
            hdrs["X-CSRF-Token"] = self.csrf
        return http_req(self.port, method, path, hdrs, body)

    def login(self, username: str, password: str, xff: str | None = None,
              headers: dict | None = None):
        code, js, hdrs, cookies = self.req(
            "POST", "/api/auth/login", headers=headers,
            body={"username": username, "password": password}, use_csrf=False, xff=xff)
        if code == 200 and isinstance(js, dict) and js.get("ok"):
            for c in cookies:
                if c.startswith("fnm_sid="):
                    self.cookie = c.split(";")[0].split("=", 1)[1]
            self.csrf = js.get("csrf_token", "")
        return code, js, hdrs, cookies

    def post(self, path: str, body=None, headers: dict | None = None,
             use_csrf: bool = True, xff: str | None = None):
        return self.req("POST", path, headers, body, use_csrf=use_csrf, xff=xff)


def create_account(srv, username: str, password: str = STRONG_PW, **kw) -> dict:
    body = {"username": username, "password": password}
    body.update(kw)
    code, d, _ = srv.post("/api/admin/accounts/create", ADMIN, body, via="socket")
    assert code == 200, (code, d)
    return d["account"]


def enable_external(srv, port: int, bind: str = "127.0.0.1", https_only: bool = True):
    code, d, _ = srv.post("/api/admin/auth-gateway", ADMIN,
                          {"enabled": True, "port": port, "bind": bind,
                           "https_only": https_only}, via="socket")
    return code, d


# ============================ 入口隔离 ============================

class ZoneIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        create_account(cls.srv, "boss", is_admin=True)
        cls.ext_port = free_port()
        code, d = enable_external(cls.srv, cls.ext_port)
        assert code == 200, (code, d)

    def test_gateway_auth_routes_404(self):
        code, d, _ = self.srv.get("/api/auth/session", via="socket")
        self.assertEqual(code, 404)
        code, d, _ = self.srv.post("/api/auth/login", ADMIN,
                                   {"username": "boss", "password": STRONG_PW}, via="socket")
        self.assertEqual(code, 404)
        code, d, _ = self.srv.post("/api/auth/logout", ADMIN, {}, via="socket")
        self.assertEqual(code, 404)

    def test_external_ignores_x_trim_headers_and_never_admin(self):
        # 伪造管理员头到外部入口：完全无效
        code, d, _, _ = http_req(self.ext_port, "GET", "/api/me", ADMIN)
        self.assertEqual(code, 200)
        self.assertFalse(d.get("authenticated"))
        self.assertFalse(d.get("admin"))
        self.assertEqual(d.get("uid"), "")
        code, d, _, _ = http_req(self.ext_port, "GET", "/api/admin/accounts", ADMIN)
        self.assertEqual(code, 401)
        code, d, _, _ = http_req(self.ext_port, "GET", "/api/meetings", ADMIN)
        self.assertEqual(code, 401)
        code, d, _, _ = http_req(self.ext_port, "GET", "/api/config", ADMIN)
        self.assertEqual(code, 401)
        # 普通回环请求（无 Cookie）也不是管理员
        code, d, _, _ = http_req(self.ext_port, "GET", "/api/me")
        self.assertFalse(d.get("admin"))
        self.assertFalse(d.get("authenticated"))
        code, d, _, _ = http_req(self.ext_port, "POST", "/api/admin/accounts/create",
                                 ADMIN, {"username": "x", "password": "Str0ng!Pass9"})
        self.assertEqual(code, 401)

    def test_gateway_loopback_debug_disabled_but_headers_still_work(self):
        # 启用外部入口后，回环直连不再免登录成管理员
        code, d, _ = self.srv.get("/api/me", via="tcp")
        self.assertEqual(code, 200)
        self.assertEqual(d.get("uid"), "unknown")
        self.assertFalse(d.get("admin"))
        code, d, _ = self.srv.get("/api/admin/accounts", via="tcp")
        self.assertEqual(code, 401)
        # 飞牛网关身份头仍然有效
        code, d, _ = self.srv.get("/api/me", ADMIN, via="socket")
        self.assertEqual(d.get("uid"), "1000")
        self.assertTrue(d.get("admin"))
        self.assertEqual(d.get("auth"), "gateway")

    def test_login_page_and_public_static(self):
        code, d, h, _ = http_req(self.ext_port, "GET", "/login.html")
        self.assertEqual(code, 200)
        self.assertIn("text/html", h.get("content-type", ""))
        self.assertIn("lgUser", d)
        code, d, h, _ = http_req(self.ext_port, "GET", "/login.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", h.get("content-type", ""))
        # 未登录也能访问首页静态文件（前端会跳转登录页，数据接口仍受保护）
        code, d, h, _ = http_req(self.ext_port, "GET", "/app.js")
        self.assertEqual(code, 200)
        # /api/caps 与 /api/wb/notice 是公开只读接口
        code, d, _, _ = http_req(self.ext_port, "GET", "/api/caps")
        self.assertEqual(code, 200)

    def test_external_login_errors_are_uniform(self):
        c = ExtClient(self.ext_port)
        code, d, _, _ = c.login("boss", "wrong-password", xff="10.10.0.1")
        self.assertEqual(code, 401)
        self.assertEqual(d.get("detail"), "用户名或密码错误")
        code2, d2, _, _ = c.login("no_such_user", "wrong-password", xff="10.10.0.1")
        self.assertEqual(code2, 401)
        self.assertEqual(d2.get("detail"), d.get("detail"))
        code, d, _, _ = http_req(self.ext_port, "GET", "/api/auth/session")
        self.assertEqual(code, 200)
        self.assertFalse(d.get("authenticated"))

    def test_external_does_not_allow_cors(self):
        code, d, h, _ = http_req(self.ext_port, "GET", "/api/caps",
                                 {"Origin": "https://evil.example"})
        self.assertEqual(code, 200)
        self.assertNotIn("access-control-allow-origin", h)


# ============================ 登录、会话、数据互通 ============================

class ExternalFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        cls.nas_meeting = make_meeting(cls.srv, ALICE, "NAS会议")
        create_account(cls.srv, "worker", linked_uid="1002", display_name="小王")
        create_account(cls.srv, "solo", display_name="独立用户")
        create_account(cls.srv, "newbie", must_change_password=True)
        cls.ext_port = free_port()
        code, d = enable_external(cls.srv, cls.ext_port)
        assert code == 200, (code, d)

    def test_linked_login_cookie_me_and_data_shared_with_nas(self):
        c = ExtClient(self.ext_port)
        code, js, hdrs, cookies = c.login("worker", STRONG_PW, xff="10.20.0.1")
        self.assertEqual(code, 200, js)
        self.assertTrue(js.get("ok"))
        self.assertTrue(c.cookie)
        self.assertTrue(c.csrf)
        self.assertIn("HttpOnly", hdrs.get("set-cookie", ""))
        self.assertIn("SameSite=Lax", hdrs.get("set-cookie", ""))
        self.assertIn("Path=/", hdrs.get("set-cookie", ""))
        # 回环 HTTP 调试不强制 Secure；带 X-Forwarded-Proto: https 时应带 Secure
        self.assertNotIn("Secure", hdrs.get("set-cookie", ""))
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertEqual(code, 200)
        self.assertEqual(me.get("uid"), "1002")
        self.assertEqual(me.get("name"), "小王")
        self.assertFalse(me.get("admin"))
        self.assertEqual(me.get("auth"), "session")
        self.assertTrue(me.get("authenticated"))
        self.assertEqual(me.get("linked_uid"), "1002")
        # 会话接口返回 CSRF 令牌
        code, sess, _, _ = c.req("GET", "/api/auth/session")
        self.assertEqual(code, 200)
        self.assertTrue(sess.get("authenticated"))
        self.assertEqual(sess.get("csrf_token"), c.csrf)
        # 数据互通：看到 NAS 账号 1002 的会议
        code, items, _, _ = c.req("GET", "/api/meetings")
        self.assertEqual(code, 200)
        ids = [m["id"] for m in items]
        self.assertIn(self.nas_meeting, ids)
        # 普通用户不能访问账号管理
        code, d, _, _ = c.req("GET", "/api/admin/accounts")
        self.assertEqual(code, 403)
        # 经外部入口新建会议：收到记录归属 NAS uid 1002
        code, d, _, _ = c.post("/api/import/text", {"title": "外部新建会议", "text": LONG_TEXT},
                               headers={"Origin": f"http://127.0.0.1:{self.ext_port}"})
        self.assertEqual(code, 200, d)
        code, items2, _ = self.srv.get("/api/admin/meetings", ALICE, via="socket")
        self.assertEqual(code, 200)
        titles = [x["title"] for x in items2["items"]]
        self.assertIn("外部新建会议", titles)

    def test_secure_cookie_with_forwarded_proto_https(self):
        c = ExtClient(self.ext_port)
        code, js, hdrs, cookies = c.login("worker", STRONG_PW, xff="10.20.0.2",
                                          headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(code, 200, js)
        self.assertIn("Secure", hdrs.get("set-cookie", ""))

    def test_unlinked_account_isolated_ext_namespace(self):
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("solo", STRONG_PW, xff="10.20.0.3")
        self.assertEqual(code, 200, js)
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertTrue(me.get("uid", "").startswith("ext:"))
        code, items, _, _ = c.req("GET", "/api/meetings")
        self.assertNotIn(self.nas_meeting, [m["id"] for m in items])
        code, d, _, _ = c.post("/api/import/text", {"title": "独立会议", "text": LONG_TEXT})
        self.assertEqual(code, 200, d)
        # 关联 NAS 账号 1002 的用户看不到独立账号的会议
        c2 = ExtClient(self.ext_port)
        c2.login("worker", STRONG_PW, xff="10.20.0.4")
        code, items2, _, _ = c2.req("GET", "/api/meetings")
        self.assertNotIn("独立会议", [m["title"] for m in items2])
        code, items3, _ = self.srv.get("/api/meetings", ALICE, via="socket")
        self.assertNotIn("独立会议", [m["title"] for m in items3])

    def test_lucky_reverse_proxy_scenario(self):
        """模拟 NAS Docker 内 Lucky 反代：Host 为域名、X-Forwarded-Proto https、带真实客户端 IP。"""
        proxy_headers = {
            "Host": "meeting.example.com",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "203.0.113.7",
            "X-Forwarded-Host": "meeting.example.com",
        }
        c = ExtClient(self.ext_port)
        code, js, hdrs, cookies = c.login("worker", STRONG_PW, headers=proxy_headers)
        self.assertEqual(code, 200, js)
        self.assertIn("Secure", hdrs.get("set-cookie", ""))
        self.assertIn("HttpOnly", hdrs.get("set-cookie", ""))
        # 带反代头访问业务接口与同源写操作
        code, me, _, _ = c.req("GET", "/api/me", headers=proxy_headers)
        self.assertEqual(me.get("uid"), "1002")
        code, me, _, _ = c.req("GET", "/api/me", cookie="", headers=proxy_headers)
        self.assertFalse(me.get("authenticated"))
        code, d, _, _ = c.req(
            "POST", "/api/import/text",
            headers=dict(proxy_headers, Origin="https://meeting.example.com"),
            body={"title": "Lucky 反代会议", "text": LONG_TEXT})
        self.assertEqual(code, 200, d)
        # 跨站 Origin 仍被拒绝（即使 Host 是反代域名）
        code, d, _, _ = c.req(
            "POST", "/api/import/text",
            headers=dict(proxy_headers, Origin="https://evil.example"),
            body={"title": "x", "text": LONG_TEXT})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "origin")

    def test_csrf_and_origin_checks(self):
        c = ExtClient(self.ext_port)
        c.login("solo", STRONG_PW, xff="10.20.0.5")
        body = {"title": "CSRF 测试", "text": LONG_TEXT}
        # 缺少 X-CSRF-Token
        code, d, _, _ = c.post("/api/import/text", body, use_csrf=False)
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "csrf")
        # 错误令牌
        code, d, _, _ = c.post("/api/import/text", body, use_csrf=False,
                               headers={"X-CSRF-Token": "wrong-token"})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "csrf")
        # 正确令牌但跨站 Origin
        code, d, _, _ = c.post("/api/import/text", body,
                               headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "origin")
        # 跨站 Referer（无 Origin）
        code, d, _, _ = c.post("/api/import/text", body,
                               headers={"Referer": "https://evil.example/page"})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "origin")
        # 正确令牌 + 同源 Origin 放行
        code, d, _, _ = c.post("/api/import/text", body,
                               headers={"Origin": f"http://127.0.0.1:{self.ext_port}"})
        self.assertEqual(code, 200, d)
        # 按 Host 匹配的 Referer 也放行
        code, d, _, _ = c.post("/api/import/text", dict(body, title="Referer 放行"),
                               headers={"Referer": f"http://127.0.0.1:{self.ext_port}/index.html"})
        self.assertEqual(code, 200, d)
        # GET 不需要 CSRF 令牌
        code, d, _, _ = c.req("GET", "/api/meetings")
        self.assertEqual(code, 200)

    def test_realtime_asr_live_chunk_requires_csrf(self):
        """实时转写音频分片（POST /api/asr/live）在外部入口下必须带 CSRF 令牌。

        回归：前端 pumpLocal 原用裸 fetch 上传分片、不带 X-CSRF-Token，外部入口会被
        写操作守卫拦成 403 code=csrf，界面显示「实时识别中断：CSRF 校验失败」。
        这里验证服务端行为：不带令牌 403/csrf；带上令牌则通过守卫进入接口自身校验
        （缺 sid 返回 400 缺少 sid）。
        """
        c = ExtClient(self.ext_port)
        c.login("solo", STRONG_PW, xff="10.20.0.9")
        ctype = {"Content-Type": "application/octet-stream"}
        code, d, _, _ = c.post("/api/asr/live", headers=ctype, use_csrf=False)
        self.assertEqual(code, 403, d)
        self.assertEqual(d.get("code"), "csrf")
        code, d, _, _ = c.post("/api/asr/live", headers=ctype)
        self.assertEqual(code, 400, d)
        self.assertIn("sid", d.get("detail", ""))
        # 模拟 Lucky 反代（Host 为带端口的域名 + X-Forwarded-Proto + 同源 Origin）：
        # 带令牌的音频分片要同时通过 CSRF 与 Origin 校验，进入接口自身校验
        proxy_headers = {"Host": "meeting.douxiaohao.asia:18443",
                         "X-Forwarded-Proto": "https",
                         "X-Forwarded-For": "203.0.113.9"}
        c2 = ExtClient(self.ext_port)
        code, js, _, _ = c2.login("worker", STRONG_PW, headers=proxy_headers)
        self.assertEqual(code, 200, js)
        code, d, _, _ = c2.post(
            "/api/asr/live",
            headers=dict(proxy_headers, **ctype,
                         Origin="https://meeting.douxiaohao.asia:18443"))
        self.assertEqual(code, 400, d)
        self.assertIn("sid", d.get("detail", ""))

    def test_logout_clears_cookie_and_revokes_session(self):
        c = ExtClient(self.ext_port)
        c.login("solo", STRONG_PW, xff="10.20.0.6")
        old_cookie = c.cookie
        code, d, hdrs, _ = c.post("/api/auth/logout", {})
        self.assertEqual(code, 200)
        self.assertIn("Max-Age=0", hdrs.get("set-cookie", ""))
        code, me, _, _ = c.req("GET", "/api/me", cookie=old_cookie)
        self.assertFalse(me.get("authenticated"))
        code, d, _, _ = c.req("GET", "/api/meetings", cookie=old_cookie)
        self.assertEqual(code, 401)

    def test_must_change_password_blocks_business_until_changed(self):
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("newbie", STRONG_PW, xff="10.20.0.7")
        self.assertEqual(code, 200, js)
        self.assertTrue(js.get("must_change_password"))
        old_cookie = c.cookie
        # 未改密前业务接口被拦截
        code, d, _, _ = c.req("GET", "/api/meetings")
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "must_change_password")
        code, d, _, _ = c.post("/api/import/text", {"title": "x", "text": "y"})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "must_change_password")
        # /api/me 仍可读，便于前端提示
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertEqual(code, 200)
        self.assertTrue(me.get("must_change_password"))
        # 弱密码被拒
        code, d, _, _ = c.post("/api/auth/password",
                               {"old_password": STRONG_PW, "new_password": "12345678"})
        self.assertEqual(code, 400)
        self.assertEqual(d.get("code"), "weak_password")
        # 改密成功后旧 Cookie 失效、新 Cookie 可用
        code, d, hdrs, _ = c.post("/api/auth/password",
                                  {"old_password": STRONG_PW, "new_password": "NewStr0ng!7"})
        self.assertEqual(code, 200, d)
        self.assertIn("set-cookie", hdrs)
        new_cookie = hdrs["set-cookie"].split("fnm_sid=", 1)[1].split(";")[0]
        self.assertNotEqual(old_cookie, new_cookie)
        c.cookie = new_cookie
        c.csrf = d.get("csrf_token", c.csrf)
        code, me, _, _ = c.req("GET", "/api/me", cookie=old_cookie)
        self.assertFalse(me.get("authenticated"))
        code, d, _, _ = c.req("GET", "/api/meetings")
        self.assertEqual(code, 200, d)

    def test_logout_without_session_is_ok(self):
        code, d, _, _ = http_req(self.ext_port, "POST", "/api/auth/logout", {}, {})
        self.assertEqual(code, 200)


# ============================ 安全与管理接口 ============================

class ExternalSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        cls.boss = create_account(cls.srv, "boss", is_admin=True)
        cls.worker = create_account(cls.srv, "worker", linked_uid="3100")
        cls.ext_port = free_port()
        code, d = enable_external(cls.srv, cls.ext_port)
        assert code == 200, (code, d)

    def _admin_client(self):
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("boss", STRONG_PW, xff="10.30.0.1")
        assert code == 200, (code, js)
        return c

    def test_admin_apis_require_admin(self):
        # 未登录 401
        for method, path in (("GET", "/api/admin/accounts"),
                             ("GET", "/api/admin/auth-gateway"),
                             ("GET", "/api/admin/accounts/nas-users")):
            code, _, _, _ = http_req(self.ext_port, method, path)
            self.assertEqual(code, 401, path)
        c = ExtClient(self.ext_port)
        c.login("worker", STRONG_PW, xff="10.30.0.2")
        for method, path, body in (
                ("GET", "/api/admin/accounts", None),
                ("POST", "/api/admin/auth-gateway", {"enabled": True, "port": 12771}),
                ("POST", "/api/admin/accounts/create", {"username": "hack"}),
                ("POST", "/api/admin/accounts/update", {"id": self.worker["id"]}),
                ("POST", "/api/admin/accounts/delete", {"id": self.boss["id"]})):
            code, _, _, _ = c.req(method, path, body=body)
            self.assertEqual(code, 403, path)

    def test_admin_session_can_only_read_accounts(self):
        """1.20.3：管理员经外部入口只能查看账号/配置，写操作一律 403 nas_only。"""
        c = self._admin_client()
        code, data, _, _ = c.req("GET", "/api/admin/accounts")
        self.assertEqual(code, 200)
        items = {x["username"]: x for x in data["items"]}
        self.assertIn("boss", items)
        self.assertNotIn("password_hash", json.dumps(data))
        # 账号 / 令牌 / 外部入口开关 / 参数配置 / WorkBuddy 登录与积分任务的写操作全部拒绝
        for path, body in (
                ("/api/admin/accounts/create", {"username": "viaext", "password": STRONG_PW}),
                ("/api/admin/accounts/update", {"id": self.worker["id"], "enabled": False}),
                ("/api/admin/accounts/password", {"id": self.worker["id"]}),
                ("/api/admin/accounts/delete", {"id": self.worker["id"]}),
                ("/api/admin/accounts/revoke", {"id": self.worker["id"]}),
                ("/api/admin/accounts/unlock", {"id": self.worker["id"]}),
                ("/api/admin/tokens/create", {"account_id": self.worker["id"], "name": "x"}),
                ("/api/admin/tokens/revoke", {"id": 1}),
                ("/api/admin/sources", {"items": []}),
                ("/api/admin/auth-gateway", {"enabled": False, "port": self.ext_port}),
                ("/api/config", {"RT_ENABLED": "0"}),
                ("/api/wb/login/start", {}),
                ("/api/wb/login/desktop-restart", {}),
                ("/api/wb/logout", {}),
                ("/api/wb/rewards/run", {})):
            code, d, _, _ = c.post(path, body)
            self.assertEqual(code, 403, (path, d))
            self.assertEqual(d.get("code"), "nas_only", (path, d))
        # 外部入口的写尝试没有改动任何数据
        code, data2, _, _ = c.req("GET", "/api/admin/accounts")
        names = [x["username"] for x in data2["items"]]
        self.assertIn("worker", names)
        self.assertNotIn("viaext", names)
        self.assertEqual(next(x for x in data2["items"] if x["username"] == "worker")["enabled"], 1)
        # 只读视图仍可读取：配置 / 令牌 / 外部入口设置
        for path in ("/api/config", "/api/admin/tokens", "/api/admin/auth-gateway",
                     "/api/admin/accounts/sessions", "/api/sources"):
            code, d, _, _ = c.req("GET", path)
            self.assertEqual(code, 200, (path, d))
        # 通过飞牛 NAS 入口（gateway）管理员仍可管理账号：创建（留空密码自动生成）
        code, d, _ = self.srv.post("/api/admin/accounts/create", ADMIN,
                                   {"username": "genuser", "password": "", "linked_uid": "3101"},
                                   via="socket")
        self.assertEqual(code, 200, d)
        self.assertTrue(d.get("generated_password"))
        gen_pw = d.get("initial_password", "")
        self.assertTrue(len(gen_pw) >= 10)
        # 弱密码 / 重名 / 关联冲突
        code, d, _ = self.srv.post("/api/admin/accounts/create", ADMIN,
                                   {"username": "weak1", "password": "12345678"}, via="socket")
        self.assertEqual(code, 400)
        code, d, _ = self.srv.post("/api/admin/accounts/create", ADMIN,
                                   {"username": "genuser", "password": STRONG_PW}, via="socket")
        self.assertEqual(code, 409)
        code, d, _ = self.srv.post("/api/admin/accounts/create", ADMIN,
                                   {"username": "duplink", "password": STRONG_PW,
                                    "linked_uid": "3101"}, via="socket")
        self.assertEqual(code, 409)
        self.assertEqual(d.get("code"), "linked_conflict")
        # 生成的初始密码可登录且要求改密
        c2 = ExtClient(self.ext_port)
        code, js, _, _ = c2.login("genuser", gen_pw, xff="10.30.0.3")
        self.assertEqual(code, 200, js)
        self.assertTrue(js.get("must_change_password"))
        # 管理员重置专门账号的密码（经网关）：旧会话失效，新临时密码可登录且要求改密
        create_account(self.srv, "resetme")
        w = ExtClient(self.ext_port)
        code, js, _, _ = w.login("resetme", STRONG_PW, xff="10.30.0.4")
        self.assertEqual(code, 200, js)
        code, lst, _ = self.srv.get("/api/admin/accounts", ADMIN, via="socket")
        rid = next(x["id"] for x in lst["items"] if x["username"] == "resetme")
        code, reset, _ = self.srv.post("/api/admin/accounts/password", ADMIN,
                                       {"id": rid}, via="socket")
        self.assertEqual(code, 200, reset)
        self.assertTrue(reset.get("password"))
        code, me, _, _ = w.req("GET", "/api/me")
        self.assertFalse(me.get("authenticated"))
        code, js, _, _ = w.login("resetme", reset["password"], xff="10.30.0.5")
        self.assertEqual(code, 200, js)
        self.assertTrue(js.get("must_change_password"))

    def test_self_protection_and_last_admin(self):
        c = self._admin_client()
        # 外部入口管理员不能修改账号（只读）
        code, d, _, _ = c.post("/api/admin/accounts/update",
                               {"id": self.boss["id"], "is_admin": False})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "nas_only")
        # 经网关管理员也不能取消 / 停用 / 删除唯一管理员
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": self.boss["id"], "is_admin": False}, via="socket")
        self.assertEqual(code, 400)
        self.assertEqual(d.get("code"), "last_admin")
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": self.boss["id"], "enabled": False}, via="socket")
        self.assertEqual(code, 400)
        self.assertEqual(d.get("code"), "last_admin")
        code, d, _ = self.srv.post("/api/admin/accounts/delete", ADMIN,
                                   {"id": self.boss["id"]}, via="socket")
        self.assertEqual(code, 400)
        self.assertEqual(d.get("code"), "last_admin")

    def test_lockout_unlock_and_rate_limit(self):
        create_account(self.srv, "locky")
        c = ExtClient(self.ext_port)
        xff = "10.30.1.1"
        for _ in range(4):
            code, d, _, _ = c.login("locky", "BadPass!1", xff=xff)
            self.assertEqual(code, 401)
            self.assertEqual(d.get("detail"), "用户名或密码错误")
        code, d, _, _ = c.login("locky", "BadPass!1", xff=xff)
        self.assertEqual(code, 429)
        self.assertEqual(d.get("code"), "locked")
        # 锁定期间正确密码也不放行
        code, d, _, _ = c.login("locky", STRONG_PW, xff=xff)
        self.assertEqual(code, 429)
        self.assertEqual(d.get("detail"), "尝试过多，请稍后再试")
        # 通过账号列表找 locky 的 id
        code, lst, _ = self.srv.get("/api/admin/accounts", ADMIN, via="socket")
        lid = next(x["id"] for x in lst["items"] if x["username"] == "locky")
        code, d, _ = self.srv.post("/api/admin/accounts/unlock", ADMIN, {"id": lid}, via="socket")
        self.assertEqual(code, 200, d)
        code, js, _, _ = c.login("locky", STRONG_PW, xff=xff)
        self.assertEqual(code, 200, js)

        # IP 限流：同一 IP 10 分钟内最多 20 次登录尝试
        xff2 = "10.30.1.2"
        c2 = ExtClient(self.ext_port)
        last_code = 0
        for i in range(21):
            code, d, hdrs, _ = c2.login("ghost_user", "BadPass!1", xff=xff2)
            last_code = code
            if code == 429:
                self.assertEqual(d.get("code"), "rate_limited")
                self.assertIn("retry-after", hdrs)
                self.assertEqual(i, 20, "应在第 21 次尝试触发 IP 限流")
                break
        self.assertEqual(last_code, 429)

    def test_sessions_and_audit_never_expose_secrets(self):
        c = self._admin_client()
        self.srv.post("/api/admin/accounts/revoke", ADMIN, {"id": self.worker["id"]},
                      via="socket")
        code, data, _, _ = c.req(
            "GET", f"/api/admin/accounts/sessions?account_id={self.worker['id']}")
        self.assertEqual(code, 200)
        self.assertIn("sessions", data)
        self.assertTrue(data.get("audit"))
        blob = json.dumps(data)
        self.assertNotIn(STRONG_PW, blob)
        self.assertNotIn("scrypt$", blob)
        self.assertNotIn("password_hash", blob)
        # 审计动作应包含失败的登录与重置密码记录（收集所有账号的审计）
        code, all_audit, _, _ = c.req("GET", "/api/admin/accounts/sessions")
        actions = {x["action"] for x in all_audit.get("audit", [])}
        self.assertIn("login_fail", actions)
        self.assertIn("password_reset", actions)
        self.assertIn("session_revoke", actions)

    def test_force_revoke_sessions(self):
        create_account(self.srv, "torevoke")
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("torevoke", STRONG_PW, xff="10.30.2.1")
        self.assertEqual(code, 200, js)
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertTrue(me.get("authenticated"))
        lid = me.get("account_id")
        admin = self._admin_client()
        # 外部入口管理员只读（强制下线也被拒），经网关才能操作
        code, d, _, _ = admin.post("/api/admin/accounts/revoke", {"id": lid})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "nas_only")
        code, d, _ = self.srv.post("/api/admin/accounts/revoke", ADMIN, {"id": lid}, via="socket")
        self.assertEqual(code, 200, d)
        self.assertEqual(d.get("revoked"), 1)
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertFalse(me.get("authenticated"))
        code, d, _, _ = c.req("GET", "/api/meetings")
        self.assertEqual(code, 401)

    def test_update_toggle_disable_revokes_and_blocks(self):
        acc = create_account(self.srv, "toggle1")
        c = ExtClient(self.ext_port)
        c.login("toggle1", STRONG_PW, xff="10.30.2.2")
        admin = self._admin_client()
        # 外部入口管理员只读：停用账号被拒
        code, d, _, _ = admin.post("/api/admin/accounts/update",
                                   {"id": acc["id"], "enabled": False})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "nas_only")
        # 经网关管理员停用：会话立即失效、登录被拒
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": acc["id"], "enabled": False}, via="socket")
        self.assertEqual(code, 200, d)
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertFalse(me.get("authenticated"))
        code, js, _, _ = c.login("toggle1", STRONG_PW, xff="10.30.2.3")
        self.assertEqual(code, 401)
        # 重新启用后可登录
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": acc["id"], "enabled": True}, via="socket")
        self.assertEqual(code, 200, d)
        code, js, _, _ = c.login("toggle1", STRONG_PW, xff="10.30.2.4")
        self.assertEqual(code, 200, js)


# ============================ 关联、合并与删除 ============================

class AccountLinkAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        create_account(cls.srv, "boss", is_admin=True)
        cls.ext_port = free_port()
        code, d = enable_external(cls.srv, cls.ext_port)
        assert code == 200, (code, d)

    def _admin_client(self):
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("boss", STRONG_PW, xff="10.31.0.1")
        assert code == 200, (code, js)
        return c

    def test_link_conflict_and_merge_ext_data(self):
        a = create_account(self.srv, "linked_a", linked_uid="4100")
        # 同一 NAS uid 不能被第二个账号关联（经网关管理员操作）
        code, d, _ = self.srv.post(
            "/api/admin/accounts/update", ADMIN,
            {"id": create_account(self.srv, "linked_b")["id"], "linked_uid": "4100"},
            via="socket")
        self.assertEqual(code, 409)
        self.assertEqual(d.get("code"), "linked_conflict")
        # 独立账号有数据时关联：先 409 needs_merge，确认 merge_data 后合并
        m = create_account(self.srv, "mergee")
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("mergee", STRONG_PW, xff="10.31.0.2")
        self.assertEqual(code, 200, js)
        code, d, _, _ = c.post("/api/import/text", {"title": "独立数据会议", "text": LONG_TEXT})
        self.assertEqual(code, 200, d)
        admin = self._admin_client()
        # 外部入口管理员只读：关联变更被拒
        code, d, _, _ = admin.post("/api/admin/accounts/update",
                                   {"id": m["id"], "linked_uid": "4101"})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "nas_only")
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": m["id"], "linked_uid": "4101"}, via="socket")
        self.assertEqual(code, 409)
        self.assertEqual(d.get("code"), "needs_merge")
        self.assertGreaterEqual(d.get("counts", {}).get("meetings", 0), 1)
        # 未确认前不应合并
        code, items, _ = self.srv.get("/api/admin/meetings", ADMIN, via="socket")
        self.assertFalse(any(x["title"] == "独立数据会议" for x in items["items"]))
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": m["id"], "linked_uid": "4101", "merge_data": True},
                                   via="socket")
        self.assertEqual(code, 200, d)
        self.assertTrue(d.get("merged"))
        # 旧会话已被吊销，重新登录后 uid 为关联的 NAS uid
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertFalse(me.get("authenticated"))
        code, js, _, _ = c.login("mergee", STRONG_PW, xff="10.31.0.3")
        code, me, _, _ = c.req("GET", "/api/me")
        self.assertEqual(me.get("uid"), "4101")
        # 合并后的数据归属于 NAS uid 4101（飞牛网关侧用该 uid 能看到）
        code, items, _ = self.srv.get(
            "/api/meetings", {"X-Trim-Userid": "4101", "X-Trim-Username": "nas4101",
                              "X-Trim-Isadmin": "0"}, via="socket")
        self.assertIn("独立数据会议", [x["title"] for x in items])
        self.assertTrue(a)

    def test_delete_linked_keeps_nas_data_and_unlinked_requires_confirm(self):
        # 关联账号删除：仅删除本地账号，不动 NAS 数据
        w = create_account(self.srv, "del_linked", linked_uid="4200")
        code0, d0, _ = self.srv.post(
            "/api/import/text",
            {"X-Trim-Userid": "4200", "X-Trim-Username": "nas4200", "X-Trim-Isadmin": "0"},
            {"title": "NAS 数据", "text": LONG_TEXT}, via="socket")
        self.assertEqual(code0, 200, d0)
        code, d, _ = self.srv.post("/api/admin/accounts/delete", ADMIN, {"id": w["id"]}, via="socket")
        self.assertEqual(code, 200, d)
        self.assertEqual(d.get("deleted_data"), {})
        code, items, _ = self.srv.get(
            "/api/meetings", {"X-Trim-Userid": "4200", "X-Trim-Username": "nas4200",
                              "X-Trim-Isadmin": "0"}, via="socket")
        self.assertIn("NAS 数据", [x["title"] for x in items])

        # 未关联账号有数据：需要 delete_data 二次确认
        u = create_account(self.srv, "del_solo")
        c = ExtClient(self.ext_port)
        c.login("del_solo", STRONG_PW, xff="10.31.0.4")
        code, d, _, _ = c.post("/api/import/text", {"title": "待删除数据", "text": LONG_TEXT})
        self.assertEqual(code, 200, d)
        admin = self._admin_client()
        code, d, _, _ = admin.post("/api/admin/accounts/delete", {"id": u["id"]})
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "nas_only")
        code, d, _ = self.srv.post("/api/admin/accounts/delete", ADMIN,
                                   {"id": u["id"]}, via="socket")
        self.assertEqual(code, 409)
        self.assertEqual(d.get("code"), "needs_delete_data")
        self.assertGreaterEqual(d.get("counts", {}).get("meetings", 0), 1)
        code, d, _ = self.srv.post("/api/admin/accounts/delete", ADMIN,
                                   {"id": u["id"], "delete_data": True}, via="socket")
        self.assertEqual(code, 200, d)
        self.assertGreaterEqual(d.get("deleted_data", {}).get("meetings", 0), 1)
        # 账号已删，无法再登录
        c2 = ExtClient(self.ext_port)
        code, _, _, _ = c2.login("del_solo", STRONG_PW, xff="10.31.0.5")
        self.assertEqual(code, 401)
        ids = [x["id"] for x in admin.req("GET", "/api/admin/accounts")[1]["items"]]
        self.assertNotIn(u["id"], ids)

    def test_nas_users_endpoint_and_account_list_fields(self):
        admin = self._admin_client()
        code, d, _, _ = admin.req("GET", "/api/admin/accounts/nas-users")
        self.assertEqual(code, 200)
        self.assertIsInstance(d.get("items"), list)
        self.assertFalse(any(x["uid"].startswith("ext:") for x in d["items"]))
        code, d, _, _ = admin.req("GET", "/api/admin/accounts")
        for it in d["items"]:
            self.assertIn("data_counts", it)
            self.assertNotIn("password_hash", it)


# ============================ 开关监听与持久化 ============================

class GatewayToggleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        cls.port_a = free_port()
        cls.port_b = free_port()

    def test_toggle_lifecycle(self):
        srv = self.srv
        # 初始关闭：状态、回环调试管理员仍在
        code, st, _ = srv.get("/api/admin/auth-gateway", via="tcp")
        self.assertEqual(code, 200)
        self.assertFalse(st["settings"]["enabled"])
        self.assertFalse(st["server"]["running"])
        code, me, _ = srv.get("/api/me", via="tcp")
        self.assertTrue(me["admin"])
        self.assertEqual(me["uid"], "local")
        # 没有账号时不能开启
        code, d, _ = srv.post("/api/admin/auth-gateway", via="tcp",
                              body={"enabled": True, "port": self.port_a, "bind": "127.0.0.1"})
        self.assertEqual(code, 400)
        self.assertIn("账号", d.get("detail", ""))
        # 创建账号（此时关闭状态，回环调试管理员可用）
        create_account(srv, "boss", is_admin=True)
        # 端口与绑定地址校验
        for bad in ({"port": 80}, {"port": srv.port}, {"port": 70000},
                    {"bind": "not-an-ip"}, {"port": "abc"}):
            payload = {"enabled": True, "port": self.port_a, "bind": "127.0.0.1"}
            payload.update(bad)
            code, d, _ = srv.post("/api/admin/auth-gateway", via="tcp", body=payload)
            self.assertEqual(code, 400, bad)
        # 端口被占用：返回 502 且保持关闭
        occupied = socket.socket()
        occupied.bind(("127.0.0.1", self.port_a))
        occupied.listen(1)
        try:
            code, d, _ = srv.post("/api/admin/auth-gateway", via="tcp",
                                  body={"enabled": True, "port": self.port_a,
                                        "bind": "127.0.0.1", "https_only": True})
            self.assertEqual(code, 502, d)
            self.assertFalse(d["settings"]["enabled"])
            self.assertFalse(d["server"]["running"])
            code, st, _ = srv.get("/api/admin/auth-gateway", via="tcp")
            self.assertFalse(st["settings"]["enabled"])
            self.assertFalse(st["server"]["running"])
        finally:
            occupied.close()
        # 正常开启
        code, d, _ = srv.post("/api/admin/auth-gateway", via="tcp",
                              body={"enabled": True, "port": self.port_a,
                                    "bind": "127.0.0.1", "https_only": True})
        self.assertEqual(code, 200, d)
        self.assertTrue(d["settings"]["enabled"])
        self.assertTrue(d["server"]["running"])
        self.assertEqual(d["server"]["port"], self.port_a)
        # 回环免登录管理员已自动关闭
        code, me, _ = srv.get("/api/me", via="tcp")
        self.assertFalse(me["admin"])
        self.assertEqual(me["uid"], "unknown")
        # 通过外部端口登录可用
        c = ExtClient(self.port_a)
        code, js, _, _ = c.login("boss", STRONG_PW, xff="10.40.0.1")
        self.assertEqual(code, 200, js)
        saved_cookie = c.cookie
        # 同配置再次保存不重启监听（不报端口占用）
        code, d, _ = srv.post("/api/admin/auth-gateway", ADMIN,
                              {"enabled": True, "port": self.port_a, "bind": "127.0.0.1",
                               "https_only": True}, via="socket")
        self.assertEqual(code, 200, d)
        self.assertTrue(d["server"]["running"])
        # 改端口：旧端口关闭、新端口监听
        code, d, _ = srv.post("/api/admin/auth-gateway", ADMIN,
                              {"enabled": True, "port": self.port_b, "bind": "127.0.0.1",
                               "https_only": True}, via="socket")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["server"]["port"], self.port_b)
        with self.assertRaises(OSError):
            http_req(self.port_a, "GET", "/api/health", timeout=2)
        c = ExtClient(self.port_b)
        code, js, _, _ = c.login("boss", STRONG_PW, xff="10.40.0.2")
        self.assertEqual(code, 200, js)
        # 关闭入口：停止监听、吊销全部会话、回环调试管理员恢复
        code, d, _ = srv.post("/api/admin/auth-gateway", ADMIN,
                              {"enabled": False, "port": self.port_b, "bind": "127.0.0.1",
                               "https_only": True}, via="socket")
        self.assertEqual(code, 200, d)
        self.assertFalse(d["server"]["running"])
        self.assertFalse(d["settings"]["enabled"])
        with self.assertRaises(OSError):
            http_req(self.port_b, "GET", "/api/health", timeout=2)
        code, me, _ = srv.get("/api/me", via="tcp")
        self.assertTrue(me["admin"])
        # 重新开启同一端口：旧 Cookie 已因关闭入口被吊销
        code, d, _ = srv.post("/api/admin/auth-gateway", ADMIN,
                              {"enabled": True, "port": self.port_b, "bind": "127.0.0.1",
                               "https_only": True}, via="socket")
        self.assertEqual(code, 200, d)
        c_old = ExtClient(self.port_b)
        c_old.cookie = saved_cookie
        code, me, _, _ = c_old.req("GET", "/api/me")
        self.assertFalse(me.get("authenticated"))
        # 清理：关闭
        srv.post("/api/admin/auth-gateway", ADMIN,
                 {"enabled": False, "port": self.port_b, "bind": "127.0.0.1"}, via="socket")


class RestartPersistenceTests(unittest.TestCase):
    def test_external_listener_restores_after_restart(self):
        srv = make_server()
        ext_port = free_port()
        create_account(srv, "boss", is_admin=True)
        code, d = enable_external(srv, ext_port)
        self.assertEqual(code, 200, d)
        c = ExtClient(ext_port)
        code, js, _, _ = c.login("boss", STRONG_PW, xff="10.41.0.1")
        self.assertEqual(code, 200, js)
        srv.stop()
        # 等待端口释放
        time.sleep(0.3)
        new_app_port = free_port()
        srv2 = ServerFixture(new_app_port, srv.workdir)
        try:
            # 重启后自动恢复外部监听，账号与设置仍在
            c2 = ExtClient(ext_port)
            deadline = time.time() + 5
            code = 0
            while time.time() < deadline:
                try:
                    code, js, _, _ = c2.login("boss", STRONG_PW, xff="10.41.0.2")
                    break
                except OSError:
                    time.sleep(0.15)
            self.assertEqual(code, 200, js if code else "外部端口未恢复监听")
            code, st, _ = srv2.get("/api/admin/auth-gateway", ADMIN, via="socket")
            self.assertEqual(code, 200)
            self.assertTrue(st["settings"]["enabled"])
            self.assertTrue(st["server"]["running"])
            self.assertEqual(st["server"]["port"], ext_port)
        finally:
            try:
                srv2.post("/api/admin/auth-gateway", ADMIN,
                          {"enabled": False, "port": ext_port, "bind": "127.0.0.1"},
                          via="socket")
            except Exception:  # noqa: BLE001
                pass
            srv2.stop()


# ============================ 协议辅助函数单测 ============================

class RequestHelperTests(unittest.TestCase):
    class Fake(BaseHandler):
        zone = "external"

        def __init__(self, headers, addr):
            self.headers = headers
            self.client_address = addr

    def test_is_https_trusts_only_internal_peers(self):
        h = self.Fake({"X-Forwarded-Proto": "https"}, ("127.0.0.1", 12345))
        self.assertTrue(BaseHandler._is_https_request(h))
        self.assertTrue(BaseHandler._https_allowed(h))
        # 公网直连伪造 X-Forwarded-Proto 不被采信
        h2 = self.Fake({"X-Forwarded-Proto": "https"}, ("8.8.8.8", 12345))
        self.assertFalse(BaseHandler._is_https_request(h2))
        self.assertFalse(BaseHandler._https_allowed(h2))
        # 内网反代（Docker 网桥）传递 https 被采信
        h3 = self.Fake({"X-Forwarded-Proto": "https"}, ("172.17.0.1", 12345))
        self.assertTrue(BaseHandler._is_https_request(h3))
        self.assertTrue(BaseHandler._https_allowed(h3))
        # 内网反代未传 Proto：https_only 拒绝
        h4 = self.Fake({}, ("172.17.0.1", 12345))
        self.assertFalse(BaseHandler._https_allowed(h4))
        # 回环明文允许本地调试
        h5 = self.Fake({}, ("127.0.0.1", 12345))
        self.assertTrue(BaseHandler._https_allowed(h5))

    def test_client_ip_respects_trusted_proxy(self):
        h = self.Fake({"X-Forwarded-For": "203.0.113.9, 172.17.0.1"}, ("127.0.0.1", 1))
        self.assertEqual(BaseHandler._client_ip(h), "203.0.113.9")
        # 公网直连不采信 XFF
        h2 = self.Fake({"X-Forwarded-For": "1.1.1.1"}, ("8.8.8.8", 1))
        self.assertEqual(BaseHandler._client_ip(h2), "8.8.8.8")
        # 非法 XFF 回落实际对端
        h3 = self.Fake({"X-Forwarded-For": "not-ip"}, ("127.0.0.1", 1))
        self.assertEqual(BaseHandler._client_ip(h3), "127.0.0.1")

    def test_origin_ok_matches_host(self):
        h = self.Fake({"Host": "meeting.example.com", "Origin": "https://meeting.example.com"}, ("127.0.0.1", 1))
        self.assertTrue(BaseHandler._origin_ok(h))
        h2 = self.Fake({"Host": "meeting.example.com", "Origin": "https://evil.example"}, ("127.0.0.1", 1))
        self.assertFalse(BaseHandler._origin_ok(h2))
        h3 = self.Fake({"Host": "meeting.example.com", "Origin": "null"}, ("127.0.0.1", 1))
        self.assertFalse(BaseHandler._origin_ok(h3))
        h4 = self.Fake({"Host": "meeting.example.com", "Referer": "https://meeting.example.com/a/b"},
                       ("127.0.0.1", 1))
        self.assertTrue(BaseHandler._origin_ok(h4))
        h5 = self.Fake({"Host": "meeting.example.com"}, ("127.0.0.1", 1))
        self.assertTrue(BaseHandler._origin_ok(h5), "无 Origin/Referer（非浏览器客户端）允许，但仍需 CSRF 头")
        h6 = self.Fake({"Host": "127.0.0.1:12771", "Origin": "http://127.0.0.1:9999"},
                       ("127.0.0.1", 1))
        self.assertTrue(BaseHandler._origin_ok(h6), "同主机不同端口按域名匹配")

    def test_cookie_parsing(self):
        h = self.Fake({"Cookie": "a=1; fnm_sid=abcDEF_123; b=2"}, ("127.0.0.1", 1))
        self.assertEqual(BaseHandler._cookie_token(h), "abcDEF_123")
        h2 = self.Fake({"Cookie": "broken"}, ("127.0.0.1", 1))
        self.assertEqual(BaseHandler._cookie_token(h2), "")
        self.assertEqual(BaseHandler._cookie_token(self.Fake({}, ("127.0.0.1", 1))), "")

    def test_simple_cookie_sanity(self):
        c = SimpleCookie()
        c.load("fnm_sid=xyz")
        self.assertEqual(c["fnm_sid"].value, "xyz")


if __name__ == "__main__":
    unittest.main(verbosity=2)
