#!/usr/bin/env python3
"""1.20.0 设备令牌（Bearer）测试：快捷指令 / Apple Watch 上传录音。

覆盖：
  · 令牌创建/列表/吊销/过期/停用与重置密码自动失效；
  · 外部入口 Bearer 认证（不依赖 Cookie、跳过 CSRF / Origin）、永不管理员、scope 白名单；
  · 带 Bearer 上传音频（multipart，source=watch）并读取会议状态/来源标签；
  · 会话 Cookie 与 Bearer 互不干扰：Cookie 写操作仍需 CSRF；
  · 审计记录不含明文令牌。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for p in (str(TESTS_DIR), str(ROOT / "app" / "bin")):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("FNM_SCRYPT_N", "1024")

from fnmeeting import auth, db, users  # noqa: E402
from test_api import ADMIN, make_server  # noqa: E402
from test_external_zone import (  # noqa: E402
    STRONG_PW,
    ExtClient,
    create_account,
    enable_external,
    free_port,
    http_req,
)


def _multipart(fields: dict, filename: str = "watch.m4a",
               content: bytes = b"\x00" * 128) -> tuple[bytes, str]:
    boundary = "----fnm-test-boundary"
    parts = []
    for k, v in fields.items():
        parts.append(
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n')
            .encode())
    parts.append(
        (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
         f'filename="{filename}"\r\nContent-Type: audio/mp4\r\n\r\n').encode())
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def create_token(srv, account_id: int, name: str = "手表快捷指令",
                 scopes=None, expires_days: int = 0, source: str = "") -> tuple[str, dict]:
    body: dict = {"account_id": account_id, "name": name, "expires_days": expires_days}
    if scopes is not None:
        body["scopes"] = scopes
    if source:
        body["source"] = source
    code, d, _ = srv.post("/api/admin/tokens/create", ADMIN, body, via="socket")
    assert code == 200, (code, d)
    return d["token"], d["info"]


def bearer(token: str, extra: dict | None = None) -> dict:
    h = {"Authorization": "Bearer " + token}
    if extra:
        h.update(extra)
    return h


# ============================ 集成：真实服务子进程 ============================

class DeviceTokenApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        cls.boss = create_account(cls.srv, "boss", is_admin=True)
        cls.worker = create_account(cls.srv, "worker", linked_uid="1002", display_name="小王")
        cls.newbie = create_account(cls.srv, "newbie", must_change_password=True)
        cls.ext_port = free_port()
        code, d = enable_external(cls.srv, cls.ext_port)
        assert code == 200, (code, d)

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.ext_port}{path}"

    @staticmethod
    def _req(method: str, port: int, path: str, headers: dict | None = None, body=None):
        return http_req(port, method, path, headers, body)

    # ---------- 令牌管理 ----------

    def test_create_list_revoke_and_hash_hidden(self):
        tok, info = create_token(self.srv, self.worker["id"], name="我的手表")
        self.assertTrue(tok.startswith(auth.DEVICE_TOKEN_PREFIX))
        self.assertEqual(info["token_prefix"], tok[:12])
        self.assertEqual(info["scopes"], ["upload", "read"])
        self.assertEqual(info["account_name"], "worker")
        # 列表不返回明文，也不返回哈希
        code, d, _ = self.srv.get("/api/admin/tokens", ADMIN, via="socket")
        self.assertEqual(code, 200)
        raw = str(d)
        self.assertNotIn(tok, raw)
        item = next(x for x in d["items"] if x["id"] == info["id"])
        self.assertNotIn("token_hash", item)
        self.assertEqual(item["token_prefix"], tok[:12])
        self.assertTrue(item["active"])
        # 吊销后令牌立即失效
        code, r, _ = self.srv.post("/api/admin/tokens/revoke", ADMIN,
                                   {"id": info["id"]}, via="socket")
        self.assertEqual(code, 200)
        self.assertEqual(r["revoked"], 1)
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 401)
        self.assertEqual(d.get("code"), "invalid_token")

    def test_admin_only_token_management(self):
        # 非管理员无法管理令牌；未登录也无法管理
        code, d, _ = self.srv.get("/api/admin/tokens")
        self.assertEqual(code, 401)
        c = ExtClient(self.ext_port)
        c.login("worker", STRONG_PW)
        code, d, _, _ = c.req("GET", "/api/admin/tokens")
        self.assertEqual(code, 403)
        code, d, _, _ = c.post("/api/admin/tokens/create",
                               {"account_id": self.worker["id"], "name": "x"})
        self.assertEqual(code, 403)

    def test_create_token_validation(self):
        code, d, _ = self.srv.post("/api/admin/tokens/create", ADMIN,
                                   {"account_id": 99999, "name": "x"}, via="socket")
        self.assertEqual(code, 404)
        code, d, _ = self.srv.post("/api/admin/tokens/create", ADMIN,
                                   {"account_id": self.worker["id"], "scopes": ["root"]},
                                   via="socket")
        self.assertEqual(code, 400)
        self.assertEqual(d.get("code"), "bad_scopes")
        code, d, _ = self.srv.post("/api/admin/tokens/create", ADMIN,
                                   {"account_id": self.worker["id"], "expires_days": -1},
                                   via="socket")
        self.assertEqual(code, 400)

    # ---------- Bearer 认证与权限 ----------

    def test_bearer_me_never_admin_even_for_admin_account(self):
        tok, _ = create_token(self.srv, self.boss["id"], name="boss-watch")
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 200)
        self.assertTrue(d.get("authenticated"))
        self.assertEqual(d.get("auth"), "token")
        self.assertFalse(d.get("admin"))
        self.assertEqual(d.get("account_name"), "boss")
        # 会话接口也认 Bearer
        code, s, _, _ = self._req("GET", self.ext_port, "/api/auth/session", bearer(tok))
        self.assertEqual(code, 200)
        self.assertEqual(s.get("auth"), "token")
        self.assertEqual(s.get("csrf_token"), "")
        # 管理员接口一律拒绝（即便令牌所属账号是管理员）
        code, d, _, _ = self._req("GET", self.ext_port, "/api/admin/accounts", bearer(tok))
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "forbidden_scope")
        code, d, _, _ = self._req("POST", self.ext_port, "/api/admin/tokens/create",
                                  bearer(tok, {"Content-Type": "application/json"}),
                                  {"account_id": self.worker["id"], "name": "x"})
        self.assertEqual(code, 403)
        # 未开放给令牌的接口（修改配置、删除会议）同样拒绝
        code, d, _, _ = self._req("GET", self.ext_port, "/api/config", bearer(tok))
        self.assertEqual(code, 403)
        code, d, _, _ = self._req("DELETE", self.ext_port,
                                  "/api/meetings/00000000-0000-0000-0000-000000000000",
                                  bearer(tok))
        self.assertEqual(code, 403)

    def test_bearer_upload_audio_without_csrf_and_read_back(self):
        tok, _ = create_token(self.srv, self.worker["id"], name="upload-watch")
        body, ctype = _multipart({"title": "手表录音 12-29 09:10", "source": "watch"})
        hdrs = bearer(tok, {"Content-Type": ctype})
        code, d, _, _ = self._req("POST", self.ext_port, "/api/import/audio", hdrs, body)
        self.assertEqual(code, 200, d)
        mid = d["id"]
        # 用同一个 Bearer 读状态与列表
        code, m, _, _ = self._req("GET", self.ext_port, f"/api/meetings/{mid}", bearer(tok))
        self.assertEqual(code, 200, m)
        self.assertEqual(m.get("source"), "Apple Watch")
        self.assertEqual(m.get("source_label"), "Apple Watch")
        self.assertEqual(m.get("owner_uid"), "1002")
        code, items, _, _ = self._req("GET", self.ext_port, "/api/meetings", bearer(tok))
        self.assertEqual(code, 200)
        self.assertIn(mid, [x["id"] for x in items])

    def test_upload_chinese_filename_title_decoded(self):
        # Apple 快捷指令在 filename="..." 里直接发 UTF-8 原始字节，标题取文件名去后缀，不能乱码
        tok, _ = create_token(self.srv, self.worker["id"], name="utf8-title")
        fname = "录音 2026-12-29 09.45.41.m4a"
        body, ctype = _multipart({"source": "watch"}, filename=fname)
        code, d, _, _ = self._req("POST", self.ext_port, "/api/import/audio",
                                  bearer(tok, {"Content-Type": ctype}), body)
        self.assertEqual(code, 200, d)
        code, m, _, _ = self._req("GET", self.ext_port, f"/api/meetings/{d['id']}",
                                  bearer(tok))
        self.assertEqual(code, 200, m)
        self.assertEqual(m.get("title"), "录音 2026-12-29 09.45.41")

    def test_read_only_scope_cannot_upload(self):
        tok, info = create_token(self.srv, self.worker["id"], name="ro", scopes=["read"])
        self.assertEqual(info["scopes"], ["read"])
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 200)
        body, ctype = _multipart({"title": "x", "source": "watch"})
        code, d, _, _ = self._req("POST", self.ext_port, "/api/import/audio",
                                  bearer(tok, {"Content-Type": ctype}), body)
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "forbidden_scope")

    def test_upload_only_scope_cannot_read_meetings(self):
        tok, _ = create_token(self.srv, self.worker["id"], name="up", scopes=["upload"])
        code, d, _, _ = self._req("GET", self.ext_port, "/api/meetings", bearer(tok))
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "forbidden_scope")

    def test_invalid_and_malformed_tokens_rejected(self):
        # 形如 Bearer <无效令牌>：401 invalid_token
        for tok in ("fnm_not-a-real-token", "fnm_" + "x" * 40):
            code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
            self.assertEqual(code, 401, (tok, code, d))
            self.assertEqual(d.get("code"), "invalid_token")
        # 非 Bearer / 空令牌：视为未携带，按未认证处理而不是 401
        for hdr in ("Bearer ", "Basic abc"):
            code, d, _, _ = self._req("GET", self.ext_port, "/api/me", {"Authorization": hdr})
            self.assertEqual(code, 200, (hdr, code, d))
            self.assertFalse(d.get("authenticated"))
        # 设备令牌只在外部入口有效，网关入口不认
        tok, _ = create_token(self.srv, self.worker["id"], name="gw")
        code, d, _ = self.srv.get("/api/me", bearer(tok), via="socket")
        self.assertEqual(code, 200)
        self.assertEqual(d.get("uid"), "unknown")

    def test_cookie_session_still_requires_csrf(self):
        tok, _ = create_token(self.srv, self.worker["id"], name="session-check")
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("worker", STRONG_PW)
        self.assertEqual(code, 200, js)
        body, ctype = _multipart({"title": "cookie", "source": "watch"})
        h = {"Content-Type": ctype}
        # 会话 Cookie 不带 CSRF 仍被拒（Bearer 才跳过）
        code, d, _, _ = c.req("POST", "/api/import/audio", h, body, use_csrf=False)
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "csrf")
        # 同一请求带 Bearer 则放行（会话 Cookie 同时存在也不影响）
        h2 = dict(h)
        h2.update(bearer(tok))
        code, d, _, _ = c.req("POST", "/api/import/audio", h2, body, use_csrf=False)
        self.assertEqual(code, 200, d)

    # ---------- 生命周期 ----------

    def test_must_change_password_blocks_bearer_write(self):
        tok, _ = create_token(self.srv, self.newbie["id"], name="newbie-watch")
        body, ctype = _multipart({"title": "x", "source": "watch"})
        code, d, _, _ = self._req("POST", self.ext_port, "/api/import/audio",
                                  bearer(tok, {"Content-Type": ctype}), body)
        self.assertEqual(code, 403)
        self.assertEqual(d.get("code"), "must_change_password")

    def test_disable_account_revokes_tokens(self):
        acc = create_account(self.srv, "tempuser", display_name="临时")
        tok, _ = create_token(self.srv, acc["id"], name="temp")
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 200)
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": acc["id"], "enabled": False}, via="socket")
        self.assertEqual(code, 200, d)
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 401)
        # 重新启用后不会“复活”旧令牌（停用时已吊销）
        code, d, _ = self.srv.post("/api/admin/accounts/update", ADMIN,
                                   {"id": acc["id"], "enabled": True}, via="socket")
        self.assertEqual(code, 200, d)
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 401)

    def test_password_reset_revokes_tokens(self):
        acc = create_account(self.srv, "resetme", display_name="重置测试")
        tok, info = create_token(self.srv, acc["id"], name="reset-watch")
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 200)
        code, r, _ = self.srv.post("/api/admin/accounts/password", ADMIN,
                                   {"id": acc["id"]}, via="socket")
        self.assertEqual(code, 200, r)
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 401)
        code, d, _ = self.srv.get("/api/admin/tokens", ADMIN, via="socket")
        item = next(x for x in d["items"] if x["id"] == info["id"])
        self.assertTrue(item["revoked"])

    def test_delete_account_removes_tokens(self):
        acc = create_account(self.srv, "deltok", display_name="删除测试")
        tok, info = create_token(self.srv, acc["id"], name="del-watch")
        code, d, _ = self.srv.post("/api/admin/accounts/delete", ADMIN,
                                   {"id": acc["id"]}, via="socket")
        self.assertEqual(code, 200, d)
        code, d, _, _ = self._req("GET", self.ext_port, "/api/me", bearer(tok))
        self.assertEqual(code, 401)
        code, d, _ = self.srv.get("/api/admin/tokens", ADMIN, via="socket")
        self.assertNotIn(info["id"], [x["id"] for x in d["items"]])

    def test_audit_records_token_events_without_plaintext(self):
        tok, info = create_token(self.srv, self.worker["id"], name="audit-watch")
        # 打一次无效令牌，确保失败也进审计
        self._req("GET", self.ext_port, "/api/me", bearer("fnm_audit-invalid-token"))
        self._req("GET", self.ext_port, "/api/admin/accounts", bearer(tok))
        code, d, _ = self.srv.get(
            "/api/admin/accounts/sessions?account_id=%d" % self.worker["id"],
            ADMIN, via="socket")
        self.assertEqual(code, 200)
        actions = [r["action"] for r in d["audit"]]
        self.assertIn("token_create", actions)
        self.assertIn("token_denied", actions)
        self.assertNotIn(tok, str(d))

    def test_lucky_https_forwarded_scenario_with_bearer(self):
        tok, _ = create_token(self.srv, self.worker["id"], name="lucky-watch")
        body, ctype = _multipart({"title": "Lucky 手表录音", "source": "watch"})
        hdrs = bearer(tok, {
            "Content-Type": ctype,
            "Host": "meeting.douxiaohao.asia:18443",
            "X-Forwarded-Proto": "https",
            "Origin": "https://meeting.douxiaohao.asia:18443",
        })
        code, d, _, _ = self._req("POST", self.ext_port, "/api/import/audio", hdrs, body)
        self.assertEqual(code, 200, d)
        # 反代场景不带 Origin（快捷指令通常不带）也能上传
        body2, ctype2 = _multipart({"title": "无 Origin", "source": "watch"})
        hdrs2 = bearer(tok, {"Content-Type": ctype2, "Host": "meeting.douxiaohao.asia:18443",
                             "X-Forwarded-Proto": "https"})
        code, d2, _, _ = self._req("POST", self.ext_port, "/api/import/audio", hdrs2, body2)
        self.assertEqual(code, 200, d2)


# ============================ 单元：令牌核心（临时数据库） ============================

class DeviceTokenCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fnm-tok-"))
        self._old_db = db.DB_PATH
        db.DB_PATH = self.tmp / "test.db"
        users._USER_NAMES_CACHE = None
        db.init_db()
        auth.reset_rate_limits()
        self.acc, _ = auth.create_account(username="alice", password="Str0ng!Pass9")

    def tearDown(self):
        db.DB_PATH = self._old_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_create_resolve_and_expiry(self):
        res = auth.create_device_token(self.acc["id"], name="手表")
        tok = res["token"]
        ctx = auth.resolve_device_token(tok)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["account"]["username"], "alice")
        self.assertEqual(ctx["scopes"], ["upload", "read"])
        # 库里存哈希而不是明文
        with db.db_connect() as conn:
            row = conn.execute("SELECT token_hash FROM api_tokens WHERE id=?",
                               (res["info"]["id"],)).fetchone()
        self.assertNotEqual(row["token_hash"], tok)
        self.assertEqual(row["token_hash"], auth._token_hash(tok))
        # 过期后失效
        with db.db_connect() as conn:
            conn.execute("UPDATE api_tokens SET expires_at=? WHERE id=?",
                         (int(__import__("time").time()) - 10, res["info"]["id"]))
        self.assertIsNone(auth.resolve_device_token(tok))

    def test_expires_days_sets_expiry(self):
        res = auth.create_device_token(self.acc["id"], expires_days=30)
        self.assertGreater(res["info"]["expires_at"], 0)
        self.assertIsNotNone(auth.resolve_device_token(res["token"]))

    def test_scopes_validation(self):
        self.assertEqual(auth.normalize_device_scopes(None), ["upload", "read"])
        self.assertEqual(auth.normalize_device_scopes("read"), ["read"])
        self.assertEqual(auth.normalize_device_scopes(["read", "upload", "read"]),
                         ["upload", "read"])
        with self.assertRaises(auth.AuthError):
            auth.normalize_device_scopes("admin")
        with self.assertRaises(auth.AuthError):
            auth.normalize_device_scopes([])

    def test_disabled_account_cannot_create_or_resolve(self):
        res = auth.create_device_token(self.acc["id"])
        auth.update_account(self.acc["id"], {"enabled": False})
        self.assertIsNone(auth.resolve_device_token(res["token"]))
        with self.assertRaises(auth.AuthError) as cm:
            auth.create_device_token(self.acc["id"])
        self.assertEqual(cm.exception.code, "account_disabled")

    def test_revoke_unknown_token_404(self):
        with self.assertRaises(auth.AuthError) as cm:
            auth.revoke_device_token(99999)
        self.assertEqual(cm.exception.status, 404)


if __name__ == "__main__":
    unittest.main()


# ============================ 单元：multipart 中文参数解码 ============================

class MultipartDecodeTests(unittest.TestCase):
    def test_utf8_chinese_filename_and_field(self):
        from fnmeeting.textutil import parse_multipart
        body = (
            b"--b0\r\n"
            b'Content-Disposition: form-data; name="title"\r\n\r\n'
            + "手表录音".encode() + b"\r\n"
            b"--b0\r\n"
            b'Content-Disposition: form-data; name="file"; '
            b'filename="' + "语音 09.45.41.m4a".encode() + b'"\r\n'
            b"Content-Type: audio/mp4\r\n\r\nDATA\r\n"
            b"--b0--\r\n")
        fields, files = parse_multipart(body, "multipart/form-data; boundary=b0")
        self.assertEqual(fields["title"], "手表录音")
        self.assertEqual(files["file"][0], "语音 09.45.41.m4a")
        self.assertEqual(files["file"][1], b"DATA")

    def test_rfc5987_filename_star(self):
        from fnmeeting.textutil import parse_multipart
        body = (
            b"--b0\r\n"
            b'Content-Disposition: form-data; name="file"; filename="fallback.m4a"; '
            b"filename*=UTF-8''" + b"%E5%BD%95%E9%9F%B3.m4a" + b"\r\n\r\nDATA\r\n"
            b"--b0--\r\n")
        _, files = parse_multipart(body, "multipart/form-data; boundary=b0")
        self.assertEqual(files["file"][0], "录音.m4a")

    def test_gbk_filename_fallback(self):
        from fnmeeting.textutil import parse_multipart
        body = (
            b"--b0\r\n"
            b'Content-Disposition: form-data; name="file"; filename="'
            + "会议录音.m4a".encode("gbk") + b'"\r\n\r\nDATA\r\n'
            b"--b0--\r\n")
        _, files = parse_multipart(body, "multipart/form-data; boundary=b0")
        self.assertEqual(files["file"][0], "会议录音.m4a")

    def test_init_db_repairs_legacy_mojibake_titles(self):
        # 旧版本上传时已写入库的乱码标题，在启动建表时自愈
        from fnmeeting import db as db_mod

        tmp = tempfile.mkdtemp(prefix="fnm-db-")
        self.addCleanup(shutil.rmtree, tmp, True)
        old = db_mod.DB_PATH
        db_mod.DB_PATH = os.path.join(tmp, "meeting.db")
        self.addCleanup(setattr, db_mod, "DB_PATH", old)
        db_mod.init_db()
        garbled = "录音 2026-12-29 09.45.41".encode().decode("latin-1")
        with sqlite3.connect(db_mod.DB_PATH) as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, created_at) VALUES (?,?,?)",
                ("m1", garbled, 1))
            conn.execute(
                "INSERT INTO meetings (id, title, created_at) VALUES (?,?,?)",
                ("m2", "正常标题", 1))
        db_mod.init_db()
        with sqlite3.connect(db_mod.DB_PATH) as conn:
            got = dict(conn.execute("SELECT id, title FROM meetings").fetchall())
        self.assertEqual(got["m1"], "录音 2026-12-29 09.45.41")
        self.assertEqual(got["m2"], "正常标题")

    def test_fix_mojibake_repairs_and_keeps_clean_text(self):
        from fnmeeting.textutil import fix_mojibake
        raw = "录音 2026-12-29 09.45.41.m4a"
        garbled = raw.encode("utf-8").decode("latin-1")
        self.assertNotEqual(garbled, raw)
        self.assertEqual(fix_mojibake(garbled), raw)
        # cp1252 解码路径同样可修复
        garbled_cp = raw.encode("utf-8").decode("cp1252", "replace")
        if "\ufffd" not in garbled_cp:
            self.assertEqual(fix_mojibake(garbled_cp), raw)
        # 正常中文 / 纯 ASCII / 合法拉丁文本保持不变
        for ok in ("正常标题", "Meeting 2026", "café"):
            self.assertEqual(fix_mojibake(ok), ok)
