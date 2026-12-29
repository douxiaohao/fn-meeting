#!/usr/bin/env python3
"""fn-meeting 接口测试（仅用标准库 unittest，无需安装任何依赖）。

运行方式：
    python3 -m unittest discover -s tests -v

测试会在临时目录里以子进程方式启动真实的服务进程（同时监听 TCP 与 Unix Socket），
每个用例使用独立端口与独立数据目录，互不影响，结束后自动清理。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "app" / "bin" / "server.py"
WEBROOT = ROOT / "app" / "web"
BASE_PORT = 21400          # 测试端口区间 21400~21499，避开正式的 12770
ALICE = {"X-Trim-Userid": "1002", "X-Trim-Username": "alice", "X-Trim-Isadmin": "0"}
BOB = {"X-Trim-Userid": "1003", "X-Trim-Username": "bob", "X-Trim-Isadmin": "0"}
ADMIN = {"X-Trim-Userid": "1000", "X-Trim-Username": "admin", "X-Trim-Isadmin": "1"}
SECRET_ID = "AKIDtestSecretId0001"
SECRET_KEY = "sk-test-secretkey-0001"
LLM_KEY = "llm-test-0001"


class UnixSocketConnection(__import__("http.client", fromlist=["HTTPConnection"]).HTTPConnection):
    """经 Unix Socket 发 HTTP，等价于飞牛网关转发到本应用的请求。"""

    def __init__(self, sock_path: str, timeout: float = 15):
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._sock_path)
        self.sock = s


class ServerFixture:
    """一个真实运行的服务实例（子进程），用完即停。"""

    def __init__(self, port: int, workdir: Path, cfg: dict | None = None):
        self.port = port
        self.workdir = workdir
        self.data_dir = workdir / "data"
        self.sock = str(workdir / "app.sock")
        self.config = workdir / "config.json"
        base = {
            "TC_SDKAPPID": "1400000000", "TC_SECRETKEY": SECRET_KEY,
            "TC_API_SECRETID": SECRET_ID, "TC_API_SECRETKEY": "tk-test-0001",
            "LLM_API_KEY": LLM_KEY, "RT_ENABLED": "1",
            # 让导入后的后台处理指向本机一个不监听的端口：立刻被拒，测试期间不向外部接口发请求
            "LLM_BASE_URL": "http://127.0.0.1:1", "LLM_MODEL": "test-model",
            "ASR_OFF_PROVIDER": "local", "ASR_RT_PROVIDER": "tencent",
            "ASR_LOCAL_URL": "http://127.0.0.1:1",
        }
        base.update(cfg or {})
        self.config.write_text(json.dumps(base), encoding="utf-8")
        env = dict(os.environ)
        env.update({
            "APP_PORT": str(port), "WEBROOT": str(WEBROOT),
            "DATA_DIR": str(self.data_dir), "CONFIG_FILE": str(self.config),
            "GATEWAY_SOCKET": self.sock,
            "TRIM_APPDEST": "",           # 固定使用上面的临时 socket，不读 shell 里的同名变量
        })
        self.log = open(workdir / "server.log", "wb")
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)], cwd=str(ROOT), env=env,
            stdout=self.log, stderr=subprocess.STDOUT)
        self._wait_ready()

    def _wait_ready(self, timeout: float = 15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("服务启动即退出，见 " + str(self.workdir / "server.log"))
            try:
                self.get("/api/health")
                return
            except (OSError, urllib.error.URLError):
                time.sleep(0.1)
        raise RuntimeError("服务在 %.0f 秒内未就绪" % timeout)

    # ---- 请求辅助 ----
    def _do(self, method: str, path: str, headers: dict | None, body: bytes | None,
            via: str, want: str):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = body
            hdrs.setdefault("Content-Type", "application/json")
        raw = None
        if via == "socket":
            c = UnixSocketConnection(self.sock)
            c.request(method, path, body=data, headers=hdrs)
            r = c.getresponse()
            raw = r.read()
            code, rhdrs = r.status, {k.lower(): v for k, v in r.getheaders()}
            c.close()
        else:
            req = urllib.request.Request(
                "http://127.0.0.1:%d%s" % (self.port, path), data=data, method=method, headers=hdrs)
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    code, rhdrs, raw = resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
            except urllib.error.HTTPError as e:
                code, rhdrs, raw = e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
        if want == "json":
            try:
                return code, json.loads(raw or b"null"), rhdrs
            except ValueError:
                return code, raw.decode("utf-8", "replace"), rhdrs
        return code, raw.decode("utf-8", "replace"), rhdrs

    def get(self, path, headers=None, via="tcp", want="json"):
        return self._do("GET", path, headers, None, via, want)

    def post(self, path, headers=None, body=None, via="tcp", want="json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        return self._do("POST", path, headers, body, via, want)

    def delete(self, path, headers=None, via="tcp"):
        return self._do("DELETE", path, headers, None, via, "json")

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.log.close()


_servers: list[ServerFixture] = []
_ports = iter(range(BASE_PORT, BASE_PORT + 100))


def make_server(cfg: dict | None = None) -> ServerFixture:
    """创建一个服务实例；整个测试进程结束时统一关闭。"""
    workdir = Path(tempfile.mkdtemp(prefix="fnmeet-test-"))
    srv = ServerFixture(next(_ports), workdir, cfg)
    _servers.append(srv)
    return srv


def make_meeting(srv: ServerFixture, headers: dict, title: str) -> str:
    """用文本导入建一场会议，返回会议 id。"""
    text = ("张三：这次周会我们对一下上线计划，接口联调周三前完成。"
            "李四：测试用例还差支付部分，周四可以提测。"
            "张三：那周五做回归，下周一上线。李四：好，风险点我再补一份清单。")
    code, d, _ = srv.post("/api/import/text", headers, {"title": title, "text": text})
    assert code == 200, (code, d)
    return d["id"] if isinstance(d, dict) and "id" in d else d["meeting"]["id"]


class ServerCase(unittest.TestCase):
    """公共基类：每个测试类共用一个独立的服务实例（各自独立的数据目录与端口）。"""
    CFG = None

    @classmethod
    def setUpClass(cls):
        cls.srv = make_server(cls.CFG)

    @classmethod
    def tearDownClass(cls):
        pass   # 进程结束时由 atexit 统一清理，避免反复启停拖慢测试


def _cleanup():
    for s in _servers:
        try:
            s.stop()
        except Exception:
            pass
    import shutil
    for s in _servers:
        shutil.rmtree(s.workdir, ignore_errors=True)


import atexit  # noqa: E402

atexit.register(_cleanup)


# ============================ 身份识别 ============================

class IdentityTests(ServerCase):
    def test_health_is_public(self):
        code, d, _ = self.srv.get("/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])

    def test_caps_is_public_and_has_no_secrets(self):
        code, d, _ = self.srv.get("/api/caps")
        self.assertEqual(code, 200)
        raw = json.dumps(d)
        self.assertNotIn(SECRET_ID, raw)
        self.assertNotIn(SECRET_KEY, raw)

    def test_gateway_without_login_is_not_admin(self):
        """经网关且没有身份头：必须是未识别用户，不能是管理员。"""
        code, d, _ = self.srv.get("/api/me", via="socket")
        self.assertEqual(code, 200)
        self.assertEqual(d["uid"], "unknown")
        self.assertFalse(d["admin"])

    def test_gateway_faked_localhost_host_is_not_admin(self):
        """伪造 Host: localhost 不能再骗到管理员身份。"""
        code, d, _ = self.srv.get("/api/me", {"Host": "localhost"}, via="socket")
        self.assertFalse(d["admin"])

    def test_loopback_direct_access_is_local_admin(self):
        """本机直接访问（排障用）仍然免登录，这是保留下来的调试便利。"""
        code, d, _ = self.srv.get("/api/me", via="tcp")
        self.assertEqual(d["uid"], "local")
        self.assertTrue(d["admin"])

    def test_gateway_honours_identity_headers(self):
        code, d, _ = self.srv.get("/api/me", ALICE, via="socket")
        self.assertEqual((d["uid"], d["name"], d["admin"]), ("1002", "alice", False))


# ============================ 未登录必须拒绝 ============================

class RequireLoginTests(ServerCase):
    def test_ticket_requires_login(self):
        code, d, _ = self.srv.get("/api/asr/ticket", via="socket")
        self.assertEqual(code, 401)

    def test_live_push_requires_login(self):
        code, d, _ = self.srv.post("/api/asr/live?sid=abc", via="socket")
        self.assertEqual(code, 401)

    def test_live_end_requires_login(self):
        code, d, _ = self.srv.post("/api/asr/live/end?sid=abc", via="socket")
        self.assertEqual(code, 401)

    def test_meetings_require_login(self):
        code, d, _ = self.srv.get("/api/meetings", via="socket")
        self.assertEqual(code, 401)

    def test_create_meeting_requires_login(self):
        code, d, _ = self.srv.post("/api/import/text", {"title": "x", "text": "y"}, via="socket")
        self.assertEqual(code, 401)

    def test_audio_upload_is_rejected_before_body_is_parsed(self):
        """未登录的上传请求应在读取、解析请求体之前被拒绝。"""
        headers = {"Content-Type": "multipart/form-data; boundary=zzz"}
        code, d, _ = self.srv.post("/api/meetings", headers, b"not-a-real-multipart-body", via="socket")
        self.assertEqual(code, 401, "未登录时应返回 401 而不是 400（请求体格式错误）")

    VALID_ID = "0123abcd-4567-ef01-89ab-0123456789ab"

    def test_meeting_existence_is_not_revealed(self):
        """未登录时不能靠状态码探测某个会议 id 是否存在：一律 401，而不是 404/403。"""
        mid = self.VALID_ID
        for method, path in (("GET", "/api/meetings/%s" % mid), ("GET", "/api/meetings/%s/live" % mid),
                             ("POST", "/api/meetings/%s/update" % mid), ("DELETE", "/api/meetings/%s" % mid)):
            with self.subTest(path=path):
                code, d, _ = self.srv._do(method, path, None, b"{}", "socket", "json")
                self.assertEqual(code, 401)
        # 对照：登录后才会得到真实的「不存在」
        code, d, _ = self.srv.get("/api/meetings/%s" % mid, ALICE, via="socket")
        self.assertEqual(code, 404)

    def test_read_config_requires_login(self):
        code, d, _ = self.srv.get("/api/config", via="socket")
        self.assertEqual(code, 401)

    def test_every_business_endpoint_rejects_unauthenticated(self):
        """经网关、无身份头：除 health / caps / me 以外，所有接口都必须被拒绝。"""
        mid = self.VALID_ID
        cases = [("GET", "/api/meetings"), ("GET", "/api/speakers"), ("GET", "/api/speaker-groups"),
                 ("GET", "/api/admin/overview"), ("GET", "/api/admin/meetings"), ("GET", "/api/admin/speakers"),
                 ("GET", "/api/admin/ai-stats"), ("GET", "/api/admin/ai-calls"), ("GET", "/api/admin/ai-calls/titles"),
                 ("GET", "/api/admin/logs"), ("GET", "/api/config"), ("GET", "/api/tmeet/status"),
                 ("GET", "/api/tmeet/items"), ("GET", "/api/asr/ticket"), ("GET", "/api/caps"),
                 ("POST", "/api/import/text"), ("POST", "/api/meetings/init"), ("POST", "/api/config"),
                 ("POST", "/api/tmeet/sync"), ("POST", "/api/meetings/%s/finish" % mid),
                 ("DELETE", "/api/meetings/%s" % mid), ("POST", "/api/asr/live?sid=abc")]
        for method, path in cases:
            with self.subTest(path=path):
                code, d, _ = self.srv._do(method, path, None, b"{}", "socket", "json")
                expected = 200 if path == "/api/caps" else (401, 403)
                if isinstance(expected, tuple):
                    self.assertIn(code, expected)
                else:
                    self.assertEqual(code, expected)

    def test_ticket_ttl_is_bounded(self):
        """腾讯云直连票据的有效期从 24 小时缩短为 4 小时。"""
        code, t, _ = self.srv.get("/api/asr/ticket?meeting=m1", ALICE, via="socket")
        self.assertEqual(code, 200, t)
        self.assertEqual(t["expires_in"], 4 * 3600)


# ============================ 仅管理员 ============================

class AdminOnlyTests(ServerCase):
    CHECK_PATHS = ["/api/asr/local/check", "/api/asr/qwen/check",
                   "/api/llm/wb/check", "/api/asr/wb/check", "/api/asr/wb/credits",
                   "/api/admin/logs", "/api/admin/vp-probe", "/api/admin/vp-migrate"]

    def test_normal_user_gets_403(self):
        for p in self.CHECK_PATHS:
            with self.subTest(path=p):
                code, d, _ = self.srv.get(p, ALICE, via="socket") if p.endswith(
                    ("check", "credits", "logs")) else self.srv.post(p, ALICE, {}, via="socket")
                self.assertEqual(code, 403, p)

    def test_unauthenticated_gets_401(self):
        """未登录是 401（需要登录），已登录但非管理员才是 403。"""
        for p in self.CHECK_PATHS:
            with self.subTest(path=p):
                is_get = p.endswith(("check", "credits", "logs"))
                code, d, _ = self.srv.get(p, via="socket") if is_get else self.srv.post(p, {}, via="socket")
                self.assertEqual(code, 401, p)

    def test_normal_user_cannot_save_config(self):
        code, d, _ = self.srv.post("/api/config", ALICE, {"RT_ENABLED": "0"}, via="socket")
        self.assertEqual(code, 403)

    def test_admin_can_save_config(self):
        code, d, _ = self.srv.post("/api/config", ADMIN, {"RT_ENABLED": "1"}, via="socket")
        self.assertEqual(code, 200)


# ============================ WorkBuddy 登录 ============================

class WbLoginTests(ServerCase):
    """参数配置页的 WorkBuddy 登录接口：仅管理员可用，登录状态参数先校验再转发。"""
    # 这组用例验证的是「外部中继」方式的登录逻辑（内置 CLI 的登录见 BuiltinModeApiTests）
    CFG = {"WB_MODE": "external"}
    POST_PATHS = ["/api/wb/login/start", "/api/wb/login/desktop-restart"]

    def test_normal_user_gets_403(self):
        for p in self.POST_PATHS:
            with self.subTest(path=p):
                code, d, _ = self.srv.post(p, ALICE, {}, via="socket")
                self.assertEqual(code, 403)
        code, d, _ = self.srv.get("/api/wb/login/poll?state=0123456789abcdef0123456789abcdef", ALICE, via="socket")
        self.assertEqual(code, 403)

    def test_unauthenticated_gets_401(self):
        for p in self.POST_PATHS:
            with self.subTest(path=p):
                code, d, _ = self.srv.post(p, via="socket")
                self.assertEqual(code, 401)
        code, d, _ = self.srv.get("/api/wb/login/poll?state=0123456789abcdef0123456789abcdef", via="socket")
        self.assertEqual(code, 401)

    def test_malformed_state_is_rejected_before_reaching_relay(self):
        for state in ("", "abc", "0123456789abcdef/../x", "0123456789abcdef?x=1"):
            with self.subTest(state=state):
                code, d, _ = self.srv.get("/api/wb/login/poll?state=" + urllib.parse.quote(state), ADMIN, via="socket")
                self.assertEqual(code, 502)
                self.assertIn("登录状态参数无效", d["detail"])

    def test_admin_without_relay_token_gets_readable_error(self):
        code, d, _ = self.srv.post("/api/wb/login/start", ADMIN, {}, via="socket")
        self.assertEqual(code, 502)
        self.assertIn("中继令牌", d["detail"])
        code, d, _ = self.srv.get("/api/wb/login/poll?state=0123456789abcdef0123456789abcdef", ADMIN, via="socket")
        self.assertEqual(code, 502)
        self.assertIn("中继令牌", d["detail"])


# ============================ 凭据不外泄 ============================

class CredentialLeakTests(ServerCase):
    def test_config_never_returns_plaintext_secrets(self):
        for who in (ALICE, ADMIN):
            with self.subTest(user=who["X-Trim-Username"]):
                code, c, _ = self.srv.get("/api/config", who, via="socket")
                self.assertEqual(code, 200)
                raw = json.dumps(c)
                self.assertNotIn(SECRET_ID, raw)
                self.assertNotIn(SECRET_KEY, raw)
                self.assertNotIn(LLM_KEY, raw)
                self.assertNotIn("secretid", c, "不应再下发 secretid 字段")
                self.assertEqual(c["secretid_tail"], SECRET_ID[-4:])

    def test_no_endpoint_leaks_secrets(self):
        """把登录用户能访问的 GET 接口都扫一遍，确认没有任何一个带出明文凭据。"""
        paths = ["/api/me", "/api/caps", "/api/config", "/api/meetings", "/api/speakers",
                 "/api/speaker-groups", "/api/admin/overview", "/api/admin/meetings",
                 "/api/admin/speakers", "/api/admin/ai-stats", "/api/admin/ai-calls",
                 "/api/tmeet/status", "/api/tmeet/login-status"]
        for p in paths:
            with self.subTest(path=p):
                code, raw, _ = self.srv.get(p, ALICE, via="socket", want="text")
                for secret in (SECRET_ID, SECRET_KEY, LLM_KEY):
                    self.assertNotIn(secret, raw, "%s 泄露了 %s" % (p, secret[:6]))


# ============================ 数据隔离 ============================

class IsolationTests(ServerCase):
    def test_user_only_sees_own_meetings(self):
        a = make_meeting(self.srv, ALICE, "alice 的会议")
        b = make_meeting(self.srv, BOB, "bob 的会议")
        code, items, _ = self.srv.get("/api/meetings", ALICE, via="socket")
        self.assertEqual(code, 200)
        ids = {m["id"] for m in items}
        self.assertIn(a, ids)
        self.assertNotIn(b, ids)
        titles = " ".join(m["title"] for m in items)
        self.assertNotIn("bob", titles)

    def test_meeting_list_time_range_filter(self):
        a = make_meeting(self.srv, ALICE, "时间筛选会议")
        now = int(time.time())
        code, items, _ = self.srv.get(
            "/api/meetings?ts_from=%d&ts_to=%d" % (now - 3600, now + 60), ALICE, via="socket")
        self.assertEqual(code, 200)
        self.assertIn(a, {m["id"] for m in items})
        code, items, _ = self.srv.get("/api/meetings?ts_from=%d" % (now + 3600), ALICE, via="socket")
        self.assertEqual(code, 200)
        self.assertNotIn(a, {m["id"] for m in items})
        code, items, _ = self.srv.get("/api/meetings?ts_to=%d" % (now - 3600), ALICE, via="socket")
        self.assertEqual(code, 200)
        self.assertNotIn(a, {m["id"] for m in items})
        # 非法/负数时间参数忽略，不影响其余结果
        code, items, _ = self.srv.get("/api/meetings?ts_from=bogus&ts_to=-5", ALICE, via="socket")
        self.assertEqual(code, 200)
        self.assertIn(a, {m["id"] for m in items})

    def test_user_cannot_read_others_meeting(self):
        b = make_meeting(self.srv, BOB, "bob 的会议")
        code, d, _ = self.srv.get("/api/meetings/%s" % b, ALICE, via="socket")
        self.assertEqual(code, 403)

    def test_user_cannot_update_others_meeting(self):
        b = make_meeting(self.srv, BOB, "bob 的会议")
        code, d, _ = self.srv.post("/api/meetings/%s/update" % b, ALICE, {"title": "改名"}, via="socket")
        self.assertEqual(code, 403)

    def test_user_cannot_delete_others_meeting(self):
        b = make_meeting(self.srv, BOB, "bob 的会议")
        code, d, _ = self.srv.delete("/api/meetings/%s" % b, ALICE, via="socket")
        self.assertEqual(code, 403)
        code, d, _ = self.srv.get("/api/meetings/%s" % b, BOB, via="socket")
        self.assertEqual(code, 200, "被他人尝试删除后会议必须仍然存在")

    def test_owner_can_update_and_delete_own_meeting(self):
        a = make_meeting(self.srv, ALICE, "alice 的会议")
        code, d, _ = self.srv.post("/api/meetings/%s/update" % a, ALICE, {"title": "改过的标题"}, via="socket")
        self.assertEqual(code, 200)
        code, d, _ = self.srv.get("/api/meetings/%s" % a, ALICE, via="socket")
        self.assertEqual(d["title"], "改过的标题")
        code, d, _ = self.srv.delete("/api/meetings/%s" % a, ALICE, via="socket")
        self.assertEqual(code, 200)
        code, d, _ = self.srv.get("/api/meetings/%s" % a, ALICE, via="socket")
        self.assertEqual(code, 404)

    def test_admin_can_still_access_others_meeting(self):
        """管理员跨用户访问是产品既定行为，本次保持不变，这里把它固定下来。"""
        b = make_meeting(self.srv, BOB, "bob 的会议")
        code, d, _ = self.srv.get("/api/meetings/%s" % b, ADMIN, via="socket")
        self.assertEqual(code, 200)


# ============================ 实时识别会话归属 ============================

class LiveSidOwnershipTests(ServerCase):
    """本地识别通道：用一个最小的假识别服务承接推流，不依赖 speech-lab。"""
    CFG = {"ASR_RT_PROVIDER": "local"}

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading

        cls.hits: list[tuple[str, str]] = []

        class Stub(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                b = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                self._send({"ok": True, "model": "stub"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                sid = self.path.split("sid=")[-1].split("&")[0] if "sid=" in self.path else ""
                cls.hits.append((self.path.split("?")[0], sid))
                if self.path.startswith("/api/live/end"):
                    self._send({"ok": True, "lines": [{"t0": 0, "t1": 1, "text": "尾句"}], "text": "尾句"})
                else:
                    self._send({"ok": True, "partial": "", "lines": []})

        cls.stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        cls.stub_port = cls.stub.server_address[1]
        threading.Thread(target=cls.stub.serve_forever, daemon=True).start()
        cfg = dict(cls.CFG, ASR_LOCAL_URL="http://127.0.0.1:%d" % cls.stub_port)
        cls.srv = make_server(cfg)

    @classmethod
    def tearDownClass(cls):
        cls.stub.shutdown()

    def _ticket(self, who):
        code, t, _ = self.srv.get("/api/asr/ticket", who, via="socket")
        self.assertEqual(code, 200, t)
        return t["sid"]

    def test_ticket_binds_sid_to_requester(self):
        sid = self._ticket(ALICE)
        self.hits.clear()
        code, d, _ = self.srv.post("/api/asr/live?sid=%s" % sid, ALICE, b"\x00\x01", via="socket")
        self.assertEqual(code, 200)
        self.assertEqual(len(self.hits), 1, "本人的推流应到达识别服务")

    def test_other_user_cannot_push_into_session(self):
        sid = self._ticket(ALICE)
        self.hits.clear()
        code, d, _ = self.srv.post("/api/asr/live?sid=%s" % sid, BOB, b"\x00\x01", via="socket")
        self.assertEqual(code, 403)
        self.assertEqual(self.hits, [], "他人的推流不能到达识别服务")

    def test_other_user_cannot_end_session(self):
        sid = self._ticket(ALICE)
        self.hits.clear()
        code, d, _ = self.srv.post("/api/asr/live/end?sid=%s" % sid, BOB, via="socket")
        self.assertEqual(code, 403)
        self.assertEqual(self.hits, [], "他人不能结束这场会话")

    def test_owner_can_end_own_session(self):
        sid = self._ticket(ALICE)
        code, d, _ = self.srv.post("/api/asr/live/end?sid=%s" % sid, ALICE, via="socket")
        self.assertEqual(code, 200)

    def test_unregistered_local_sid_is_harmless(self):
        """本地通道对未登记的 sid 放行（兼容服务重启前开始的录音）。

        sid 是 32 位随机值且不会下发给他人，所以这里只会新建一个属于调用者自己的空会话。
        """
        self.srv.post("/api/asr/live?sid=%s" % ("f" * 32), ALICE, b"", via="socket")
        # 本地通道下未登记的 sid 允许放行（兼容重启前的录音），这里只断言不会 5xx
        code, d, _ = self.srv.post("/api/asr/live?sid=%s" % ("f" * 32), ALICE, b"", via="socket")
        self.assertLess(code, 500)


# ============================ 安全响应头与静态文件 ============================

class HeaderAndStaticTests(ServerCase):
    def test_security_headers_on_every_response_kind(self):
        for path, via in (("/api/health", "tcp"), ("/", "tcp"), ("/api/meetings", "socket")):
            with self.subTest(path=path):
                code, d, h = self.srv.get(path, ALICE if via == "socket" else None, via=via)
                self.assertEqual(h.get("x-content-type-options"), "nosniff")
                self.assertEqual(h.get("referrer-policy"), "same-origin")
                self.assertNotIn("x-frame-options", h, "应用由应用中心 iframe 打开，不能设置 X-Frame-Options")

    def test_security_headers_appear_exactly_once(self):
        c = UnixSocketConnection(self.srv.sock)
        c.request("GET", "/api/health")
        r = c.getresponse()
        r.read()
        c.close()
        names = [k.lower() for k, v in r.getheaders()]
        self.assertEqual(names.count("x-content-type-options"), 1)
        self.assertEqual(names.count("referrer-policy"), 1)

    def test_static_page_is_served(self):
        code, body, _ = self.srv.get("/", want="text")
        self.assertEqual(code, 200)
        self.assertIn("<html", body.lower())

    def test_directory_traversal_is_blocked(self):
        for bad in ("/../bin/server.py", "/%2e%2e/bin/server.py", "/..%2fbin%2fserver.py",
                    "/web/../../bin/server.py"):
            with self.subTest(path=bad):
                code, body, _ = self.srv.get(bad, want="text")
                self.assertIn(code, (403, 404), bad)
                self.assertNotIn("def main(", body, "不能读到源码")

    def test_missing_media_is_not_found(self):
        """登录用户请求不存在的媒体文件返回 404，不返回任何文件内容。"""
        code, d, _ = self.srv.get("/media/does-not-exist.wav", ALICE, via="socket")
        self.assertEqual(code, 404)


class MalformedRequestTests(ServerCase):
    """协议级错误（由标准库 send_error 发出）必须正常返回状态码，不能因日志格式化异常而断连。"""

    def _raw(self, payload: bytes) -> bytes:
        s = socket.create_connection(("127.0.0.1", self.srv.port), timeout=5)
        try:
            s.sendall(payload)
            chunks = []
            while True:
                b = s.recv(4096)
                if not b:
                    break
                chunks.append(b)
            return b"".join(chunks)
        finally:
            s.close()

    def test_unsupported_method_gets_501(self):
        resp = self._raw(b"FOO / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertTrue(resp.startswith(b"HTTP/1.1 501"), resp[:80])

    def test_unsupported_http_version_gets_505(self):
        # 版本号解析失败时标准库按 HTTP/0.9 处理，只回错误页不写状态行，故检查正文里的错误码
        resp = self._raw(b"GET / HTTP/2.0\r\nHost: x\r\n\r\n")
        self.assertIn(b"Error code: 505", resp)

    def test_overlong_uri_gets_414(self):
        resp = self._raw(b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(resp.startswith(b"HTTP/1.1 414"), resp[:80])

    def test_bad_request_line_gets_400(self):
        resp = self._raw(b"GET / extra words HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(resp.startswith(b"HTTP/1.1 400"), resp[:80])

    def test_malformed_requests_leave_no_traceback(self):
        self._raw(b"FOO / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self._raw(b"GET / HTTP/2.0\r\nHost: x\r\n\r\n")
        log = (self.srv.workdir / "server.log").read_text(encoding="utf-8", errors="replace")
        self.assertNotIn("TypeError", log)
        self.assertNotIn("Traceback", log)


class AsyncWorkflowTests(ServerCase):
    """后台线程任务（文本导入、重新生成纪要）必须真正执行并把状态推进到终态。"""

    def _wait_settled(self, meeting_id: str, headers: dict, timeout: float = 10) -> dict:
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            code, d, _ = self.srv.get(f"/api/meetings/{meeting_id}", headers)
            if code == 200 and isinstance(d, dict):
                last = d
                if d.get("status") in ("done", "failed"):
                    return d
            time.sleep(0.1)
        self.fail("后台任务未在 %.0f 秒内结束，最后状态: %r" % (timeout, last.get("status")))

    def _import_text(self, title: str) -> str:
        code, d, _ = self.srv.post("/api/import/text", ALICE,
                                   {"title": title, "text": "张三：测试文本导入异步生成纪要。\n李四：收到。"})
        self.assertEqual(code, 200)
        return d["id"] if isinstance(d, dict) and "id" in d else d["meeting"]["id"]

    def test_import_text_worker_runs_and_settles(self):
        mid = self._import_text("异步导入测试")
        m = self._wait_settled(mid, ALICE)
        # 测试环境 LLM 地址指向不可用端口，应快速失败并带上原因，而不是卡在 summarizing
        self.assertEqual(m["status"], "failed")
        self.assertTrue(m.get("error"))

    def test_resummarize_worker_runs_and_settles(self):
        mid = self._import_text("重新生成纪要测试")
        self._wait_settled(mid, ALICE)
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/resummarize", ALICE, {})
        self.assertEqual(code, 200)
        self.assertTrue(d.get("ok"))
        m = self._wait_settled(mid, ALICE)
        self.assertEqual(m["status"], "failed")
        self.assertTrue(m.get("error"))
        log = (self.srv.workdir / "server.log").read_text(encoding="utf-8", errors="replace")
        self.assertNotIn("Exception in thread", log)
        self.assertNotIn("TypeError", log)


# ============================ 重新生成纪要提示词 ============================

class ResummarizePromptApiTests(ServerCase):
    """重新生成纪要接口：带说话人分段的逐字稿沿用时间轴提示词，并带上声纹库姓名参考。"""

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        cls.captured = []
        cap = cls.captured

        class _LLM(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except Exception:
                    body = {}
                cap.append(body)
                out = json.dumps({
                    "choices": [{"message": {"content": "# 测试纪要"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        cls.llm = ThreadingHTTPServer(("127.0.0.1", 0), _LLM)
        cls.llm_port = cls.llm.server_address[1]
        threading.Thread(target=cls.llm.serve_forever, daemon=True).start()
        cls.CFG = {
            "LLM_PROVIDER": "api", "LLM_API_KEY": "k",
            "LLM_BASE_URL": "http://127.0.0.1:%d/v1" % cls.llm_port,
        }
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        cls.llm.shutdown()
        cls.llm.server_close()

    def _seed(self, mid: str, transcript: str, speaker_map: dict, vp_name: str):
        con = sqlite3.connect(str(self.srv.data_dir / "meetings.db"))
        try:
            con.execute(
                "INSERT INTO meetings (id,title,project,level,created_at,status,audio_file,"
                "transcript,report,error,owner_uid,owner_name,source,speaker_map)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, "重新生成提示词测试", "", "普通", int(time.time()), "done", "",
                 transcript, "旧纪要", "", ALICE["X-Trim-Userid"], "alice", "record",
                 json.dumps(speaker_map, ensure_ascii=False)))
            con.execute(
                "INSERT INTO voiceprints (owner_uid,name,project,updated_at,provider)"
                " VALUES (?,?,?,?,?)",
                (ALICE["X-Trim-Userid"], vp_name, "", int(time.time()), "local"))
            con.commit()
        finally:
            con.close()

    def test_resummarize_sends_segment_prompt_with_vp_names(self):
        import uuid
        mid = str(uuid.uuid4())
        self._seed(mid, "[0:0.000,0:3.000,spk:0] 大家好，我是张三\n"
                        "[0:3.000,0:6.000,spk:1] 我是李四，说下进度",
                   {"0": "张三"}, "王小明")
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/resummarize", ALICE, {}, via="socket")
        self.assertEqual(code, 200, d)
        deadline = time.time() + 10
        while time.time() < deadline and not self.captured:
            time.sleep(0.05)
        self.assertTrue(self.captured, "未收到模型调用")
        sysp = self.captured[-1]["messages"][0]["content"]
        userp = self.captured[-1]["messages"][1]["content"]
        # 不能把带说话人分段的逐字稿当纯文本（此前重新生成时先替换姓名，导致误判）
        self.assertNotIn("没有逐句时间戳", sysp)
        self.assertIn("逐字稿每行以 [起始秒,结束秒,spk:xxx] 开头", sysp)
        # 声纹库姓名参考照常带上，且要求同音错字一律改成名单写法
        self.assertIn("【声纹库姓名参考】", sysp)
        self.assertIn("王小明", sysp)
        self.assertIn("一律改写", sysp)
        # speaker_map 的姓名/占位称呼已在逐字稿正文里
        self.assertIn("spk:张三", userp)
        self.assertIn("spk:说话人2", userp)
        self.assertNotIn("纯文本", userp)


# ============================ 内置化（1.18.0） ============================

class BuiltinModeApiTests(ServerCase):
    """WB_MODE（外部中继 / 内置 CLI）与 VP_PROVIDER=builtin（内置声纹模型）的保存与能力开关。"""

    def test_defaults_to_internal_cli_and_builtin_vp(self):
        """安装即用的默认值：WorkBuddy 取用方式=内置 CLI，声纹来源=内置模型。"""
        code, d, _ = self.srv.get("/api/caps", via="socket")
        self.assertEqual(code, 200)
        self.assertEqual(d.get("wb_mode"), "internal")
        self.assertTrue(d.get("wb_sep"))          # 内置 CLI 整段带说话人分离
        self.assertEqual(d.get("vp_provider"), "builtin")

    def test_switch_wb_mode_to_external_and_back(self):
        try:
            code, d, _ = self.srv.post("/api/config", ADMIN, {"WB_MODE": "external"}, via="socket")
            self.assertEqual(code, 200)
            self.assertIn("WB_MODE", d.get("updated") or [])
            code, caps, _ = self.srv.get("/api/caps", via="socket")
            self.assertEqual(caps.get("wb_mode"), "external")
            self.assertFalse(caps.get("wb_sep"))
            code, d, _ = self.srv.post("/api/config", ADMIN, {"WB_MODE": "internal"}, via="socket")
            self.assertEqual(code, 200)
            code, caps, _ = self.srv.get("/api/caps", via="socket")
            self.assertEqual(caps.get("wb_mode"), "internal")
            self.assertTrue(caps.get("wb_sep"))
            code, cfg, _ = self.srv.get("/api/config", ADMIN, via="socket")
            self.assertEqual(cfg.get("wb_mode"), "internal")
            self.assertIn("wb_internal", cfg)
            for k in ("cli_present", "gateway_ready", "authenticated"):
                self.assertIn(k, cfg["wb_internal"])
        finally:
            self.srv.post("/api/config", ADMIN, {"WB_MODE": "internal"}, via="socket")

    def test_invalid_wb_mode_rejected(self):
        code, d, _ = self.srv.post("/api/config", ADMIN, {"WB_MODE": "banana"}, via="socket")
        self.assertEqual(code, 400)

    def test_vp_provider_builtin_forces_wespeaker(self):
        try:
            code, d, _ = self.srv.post("/api/config", ADMIN, {
                "VP_PROVIDER": "builtin", "VP_LOCAL_MODEL": "campplus", "VP_LOCAL_THRESHOLD": "60",
            }, via="socket")
            self.assertEqual(code, 200)
            code, cfg, _ = self.srv.get("/api/config", ADMIN, via="socket")
            self.assertEqual(cfg.get("vp_provider"), "builtin")
            self.assertEqual(cfg.get("vp_local_model"), "wespeaker")
            self.assertEqual(float(cfg.get("vp_local_threshold")), 60.0)
            code, caps, _ = self.srv.get("/api/caps", via="socket")
            self.assertEqual(caps.get("vp_provider"), "builtin")
        finally:
            self.srv.post("/api/config", ADMIN, {
                "VP_PROVIDER": "tencent", "VP_LOCAL_MODEL": "wespeaker", "VP_LOCAL_THRESHOLD": "55",
            }, via="socket")

    def test_invalid_vp_provider_rejected(self):
        code, d, _ = self.srv.post("/api/config", ADMIN, {"VP_PROVIDER": "banana"}, via="socket")
        self.assertEqual(code, 400)

    def test_wb_logout_is_for_internal_mode_only(self):
        try:
            self.srv.post("/api/config", ADMIN, {"WB_MODE": "external"}, via="socket")
            # 外部中继没有内置登录态可退：明确 400，而不是去找不存在的登录文件
            code, d, _ = self.srv.post("/api/wb/logout", ADMIN, {}, via="socket")
            self.assertEqual(code, 400)
            # 普通用户不能调用
            code, d, _ = self.srv.post("/api/wb/logout", ALICE, {}, via="socket")
            self.assertIn(code, (401, 403))
        finally:
            self.srv.post("/api/config", ADMIN, {"WB_MODE": "internal"}, via="socket")

    def test_wb_login_status_endpoint(self):
        """参数配置页每次进入 / 点「内置 CLI」时确认登录态：管理员可读，普通用户不可读。"""
        code, d, _ = self.srv.get("/api/wb/login/status", ADMIN, via="socket")
        self.assertEqual(code, 200)
        for k in ("cli_present", "node", "gateway_ready", "authenticated",
                  "nickname", "uid_tail", "expires_at", "expired", "refreshable"):
            self.assertIn(k, d)
        self.assertIsInstance(d.get("authenticated"), bool)
        code, _, _ = self.srv.get("/api/wb/login/status", ALICE, via="socket")
        self.assertIn(code, (401, 403))


# ============================ AI 调用积分 ============================

class AiCreditTests(ServerCase):
    """WorkBuddy 整段识别记录的积分（ai_calls.credit）要在明细与统计里回显。"""

    def test_ai_calls_and_stats_return_credit(self):
        con = sqlite3.connect(str(self.srv.data_dir / "meetings.db"))
        try:
            con.execute(
                "INSERT INTO ai_calls (ts, kind, action, provider, model, meeting_id, title,"
                " owner_uid, ok, ms, amount, unit, in_tokens, out_tokens, cost, credit, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(time.time()), "asr", "录音文件识别", "workbuddy", "wb-asr", "", "积分回显测试",
                 ADMIN["X-Trim-Userid"], 1, 8800, 369.5, "sec", 0, 0, 0.0, 4.69, "demo"))
            con.commit()
        finally:
            con.close()
        code, d, _ = self.srv.get("/api/admin/ai-calls?q=%E7%A7%AF%E5%88%86%E5%9B%9E%E6%98%BE%E6%B5%8B%E8%AF%95",
                                  ADMIN, via="socket")
        self.assertEqual(code, 200)
        self.assertAlmostEqual(d["credit"], 4.69, places=4)
        item = [it for it in d["items"] if it["title"] == "积分回显测试"][0]
        self.assertAlmostEqual(item["credit"], 4.69, places=4)
        self.assertEqual((item["amount"], item["unit"], item["cost"]), (369.5, "sec", 0.0))
        code, s, _ = self.srv.get("/api/admin/ai-stats?days=1", ADMIN, via="socket")
        self.assertEqual(code, 200)
        self.assertAlmostEqual(s["total"]["credit"], 4.69, places=4)
        self.assertAlmostEqual(s["all_credit"], 4.69, places=4)


# ============================ 每日积分任务接口 ============================

class RewardsApiTests(ServerCase):
    """内置 CLI 每日积分任务接口：仅管理员可读状态 / 手动触发。"""

    def test_status_requires_admin(self):
        code, d, _ = self.srv.get("/api/wb/rewards/status", ALICE, via="socket")
        self.assertIn(code, (401, 403))
        code, d, _ = self.srv.get("/api/wb/rewards/status", ADMIN, via="socket")
        self.assertEqual(code, 200)
        self.assertTrue(d.get("ok"))
        self.assertIn("enabled", d)
        self.assertIn("done_today", d)
        self.assertIn("last", d)

    def test_run_requires_admin(self):
        code, d, _ = self.srv.post("/api/wb/rewards/run", ALICE, {}, via="socket")
        self.assertIn(code, (401, 403))

    def test_run_without_login_returns_error_not_crash(self):
        code, d, _ = self.srv.post("/api/wb/rewards/run", ADMIN, {}, via="socket")
        self.assertEqual(code, 200)
        self.assertIn("ok", d)
        if not d.get("ok"):
            self.assertIn("未登录", d.get("error", ""))


# ============================ 内置 WorkBuddy 未登录提示接口 ============================

class WbNoticeApiTests(ServerCase):
    """首页 / 参数配置页顶部提示：默认有纪要走 WorkBuddy，未登录应 show=True。"""

    def test_notice_endpoint_shape_and_values(self):
        code, d, _ = self.srv.get("/api/wb/notice")
        self.assertEqual(code, 200)
        for k in ("show", "uses", "labels", "reason", "message",
                  "authenticated", "cli_present", "node", "expired"):
            self.assertIn(k, d)
        self.assertTrue(d["show"])
        self.assertIn("llm", d["uses"])
        self.assertTrue(d["reason"])
        raw = json.dumps(d)
        for secret in (SECRET_ID, SECRET_KEY, LLM_KEY):
            self.assertNotIn(secret, raw)
        code, d2, _ = self.srv.get("/api/wb/notice", ALICE, via="socket")
        self.assertEqual(code, 200)
        self.assertEqual(d2["show"], d["show"])


class WbNoticeUnusedApiTests(ServerCase):
    """全部改成非 WorkBuddy 后即使没登录也不提示。"""

    CFG = {"ASR_RT_PROVIDER": "local", "ASR_OFF_PROVIDER": "local",
           "LLM_PROVIDER": "api"}

    def test_notice_hidden_when_builtin_unused(self):
        code, d, _ = self.srv.get("/api/wb/notice", ADMIN, via="socket")
        self.assertEqual(code, 200)
        self.assertFalse(d["show"])
        self.assertEqual(d["uses"], [])
        self.assertEqual(d["message"], "")


# ============================ 路由表 ============================

class RouteTableTests(unittest.TestCase):
    """不启服务，直接检查路由表自身的完整性。"""

    def _handler_cls(self):
        # 后端已拆成 app/bin/fnmeeting 包，HTTP 路由类在 fnmeeting.api 里
        bin_dir = str(ROOT / "app" / "bin")
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        import fnmeeting.api as api
        return api.Handler

    def test_every_route_targets_an_existing_method(self):
        H = self._handler_cls()
        for table in (H.GET_ROUTES, H.POST_ROUTES, H.MEETING_ACTIONS):
            for path, name in table.items():
                with self.subTest(path=path):
                    self.assertTrue(callable(getattr(H, name, None)), "%s -> %s 不存在" % (path, name))

    def test_get_and_post_tables_do_not_overlap_unintentionally(self):
        H = self._handler_cls()
        overlap = set(H.GET_ROUTES) & set(H.POST_ROUTES)
        self.assertEqual(overlap, {"/api/config", "/api/meetings", "/api/admin/auth-gateway"},
                         "仅这三个路径允许 GET/POST 并存（后两个/三个均有明确语义）")

    def test_unknown_api_path_is_404_for_post(self):
        srv = make_server()
        code, d, _ = srv.post("/api/no/such/endpoint", ALICE, {}, via="socket")
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ============================ 声纹库归属（1.20.2） ============================

class VoiceprintLibraryOwnerTests(ServerCase):
    """管理员代改别人的会议时，新增说话人的声纹应进操作者自己的声纹库。

    回归：此前入库用会议归属人 row["owner_uid"]，管理员给家人账号录的会议
    补选自己的名字后，模版落到了对方库里，本人「本地声纹库」看不到新增模版。
    """

    def test_admin_editing_other_users_meeting_enrolls_into_own_library(self):
        mid = make_meeting(self.srv, ALICE, "别人录的会议")
        body = {
            "speaker_map": {"0": "甄测"},
            "speaker_enroll": {"0": {"name": "甄测", "mode": "new"}},
        }
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/update", ADMIN, body, via="socket")
        self.assertEqual(code, 200, d)
        self.assertIn("vp_enroll", d)
        con = sqlite3.connect(str(self.srv.data_dir / "meetings.db"))
        try:
            rows = con.execute(
                "SELECT owner_uid, provider, group_id FROM voiceprints WHERE name='甄测'"
            ).fetchall()
        finally:
            con.close()
        self.assertEqual(len(rows), 1, rows)
        # 记在操作者（管理员 1000）名下，而不是会议归属人 alice（1002）
        self.assertEqual(rows[0][0], ADMIN["X-Trim-Userid"])
        # 内置声纹模式下行里也必须记 'local'，否则本地声纹库列表/比对都看不到
        self.assertEqual(rows[0][1], "local")
        # 操作者自己的「从声纹库选择」列表能看到它；会议归属人的库里没有
        code, groups, _ = self.srv.get("/api/speaker-groups", ADMIN, via="socket")
        self.assertEqual(code, 200, groups)
        self.assertIn("甄测", [g["name"] for g in groups])
        code, groups2, _ = self.srv.get("/api/speaker-groups", ALICE, via="socket")
        self.assertEqual(code, 200, groups2)
        self.assertNotIn("甄测", [g["name"] for g in groups2])
