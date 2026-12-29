#!/usr/bin/env python3
"""1.19.0 外部账号认证核心单元测试（不启服务、不联网，仅标准库 unittest）。

覆盖：密码哈希与策略、账号 CRUD、会话生命周期、登录失败锁定与限流、改密轮换、
1:1 关联与数据合并/删除、最后管理员保护、网关设置与审计脱敏。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT / "app" / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
os.environ.setdefault("FNM_SCRYPT_N", "1024")

from fnmeeting import auth, db, users  # noqa: E402


class AuthBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fnm-auth-"))
        self._old_db = db.DB_PATH
        db.DB_PATH = self.tmp / "test.db"
        self._old_upload = auth.UPLOAD_DIR
        auth.UPLOAD_DIR = self.tmp / "uploads"
        auth.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        users._USER_NAMES_CACHE = None
        db.init_db()
        auth.reset_rate_limits()

    def tearDown(self):
        db.DB_PATH = self._old_db
        auth.UPLOAD_DIR = self._old_upload
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk(self, username="alice", password="Str0ng!Pass", **kw):
        acc, gen = auth.create_account(username=username, password=password, **kw)
        return acc, gen


class PasswordTests(AuthBase):
    def test_hash_and_verify(self):
        h = auth.hash_password("Str0ng!Pass")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertNotIn("Str0ng!Pass", h)
        self.assertTrue(auth.verify_password("Str0ng!Pass", h))
        self.assertFalse(auth.verify_password("wrong-pass", h))
        self.assertFalse(auth.verify_password("anything", "not-a-hash"))
        self.assertFalse(auth.password_needs_rehash(h))

    def test_hash_salt_is_unique(self):
        self.assertNotEqual(auth.hash_password("same-pass-123"), auth.hash_password("same-pass-123"))

    def test_policy_rejects_weak_and_username_echo(self):
        self.assertTrue(auth.validate_password("short"))
        self.assertTrue(auth.validate_password("alice", "alice"))
        self.assertTrue(auth.validate_password("password123"))
        self.assertTrue(auth.validate_password("Abcd1234", "abcd1234"))
        self.assertEqual(auth.validate_password("Str0ng!Pass", "alice"), "")

    def test_username_validation(self):
        self.assertEqual(auth.validate_username("alice_01"), "")
        self.assertTrue(auth.validate_username("ab"))
        self.assertTrue(auth.validate_username("has space"))
        self.assertTrue(auth.validate_username("中文名"))
        self.assertTrue(auth.validate_username("a" * 33))

    def test_linked_uid_validation(self):
        self.assertEqual(auth.normalize_linked_uid(" 1002 "), "1002")
        self.assertEqual(auth.normalize_linked_uid(""), "")
        for bad in ("local", "unknown", "ext:1", "x" * 65):
            with self.subTest(bad=bad):
                with self.assertRaises(auth.AuthError):
                    auth.normalize_linked_uid(bad)

    def test_fake_hash_is_stable(self):
        self.assertEqual(auth._fake_hash(), auth._fake_hash())


class AccountCrudTests(AuthBase):
    def test_create_and_duplicate_username(self):
        acc, gen = self._mk("Alice", is_admin=True, linked_uid="1002", display_name="爱丽丝")
        self.assertEqual(gen, "")
        self.assertTrue(acc["is_admin"])
        self.assertEqual(acc["linked_uid"], "1002")
        self.assertNotIn("password_hash", acc)
        self.assertEqual(auth.effective_uid(acc), "1002")
        st = auth.get_account(acc["id"])
        self.assertTrue(st["password_hash"].startswith("scrypt$"))
        with self.assertRaises(auth.AuthError) as cm:
            self._mk("alice", password="Another!Pass1")
        self.assertEqual(cm.exception.code, "username_exists")

    def test_generated_password_forces_change(self):
        acc, gen = auth.create_account(username="bob", password="")
        self.assertTrue(len(gen) >= 10)
        self.assertTrue(acc["must_change_password"])
        self.assertTrue(auth.verify_password(gen, auth.get_account(acc["id"])["password_hash"]))

    def test_unlinked_uid_namespace(self):
        acc, _ = self._mk("solo")
        self.assertEqual(auth.effective_uid(acc), "ext:%d" % acc["id"])

    def test_linked_uid_unique(self):
        self._mk("one", linked_uid="1002")
        with self.assertRaises(auth.AuthError) as cm:
            self._mk("two", linked_uid="1002")
        self.assertEqual(cm.exception.code, "linked_conflict")

    def test_update_link_needs_merge_and_merges(self):
        acc, _ = self._mk("solo")
        uid = "ext:%d" % acc["id"]
        with db.db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, created_at, owner_uid) VALUES (?,?,?,?)",
                ("m1", "独立会议", 100, uid))
        with self.assertRaises(auth.AuthError) as cm:
            auth.update_account(acc["id"], {"linked_uid": "1002"})
        self.assertEqual(cm.exception.code, "needs_merge")
        self.assertEqual(cm.exception.extra["counts"]["meetings"], 1)
        out, merged = auth.update_account(acc["id"], {"linked_uid": "1002", "merge_data": True})
        self.assertTrue(merged)
        self.assertEqual(out["linked_uid"], "1002")
        with db.db_connect() as conn:
            row = conn.execute("SELECT owner_uid FROM meetings WHERE id='m1'").fetchone()
            self.assertEqual(row["owner_uid"], "1002")

    def test_last_admin_protection_and_self_checks(self):
        a, _ = self._mk("boss", is_admin=True)
        with self.assertRaises(auth.AuthError) as cm:
            auth.update_account(a["id"], {"is_admin": False})
        self.assertEqual(cm.exception.code, "last_admin")
        with self.assertRaises(auth.AuthError) as cm:
            auth.update_account(a["id"], {"enabled": False})
        self.assertEqual(cm.exception.code, "last_admin")
        with self.assertRaises(auth.AuthError) as cm:
            auth.update_account(a["id"], {"is_admin": False}, actor_account_id=a["id"])
        self.assertEqual(cm.exception.code, "self_demote")
        with self.assertRaises(auth.AuthError) as cm:
            auth.update_account(a["id"], {"enabled": False}, actor_account_id=a["id"])
        self.assertEqual(cm.exception.code, "self_disable")
        with self.assertRaises(auth.AuthError) as cm:
            auth.delete_account(a["id"], actor_account_id=a["id"])
        self.assertEqual(cm.exception.code, "self_delete")
        with self.assertRaises(auth.AuthError) as cm:
            auth.delete_account(a["id"])
        self.assertEqual(cm.exception.code, "last_admin")
        # 第二个管理员存在后，可以降级第一个
        self._mk("boss2", is_admin=True)
        out, _ = auth.update_account(a["id"], {"is_admin": False}, actor_account_id=999)
        self.assertFalse(out["is_admin"])

    def test_disable_revokes_sessions(self):
        a, _ = self._mk("alice")
        token, _ = auth.create_session(a["id"])
        self.assertIsNotNone(auth.resolve_session(token))
        auth.update_account(a["id"], {"enabled": False})
        self.assertIsNone(auth.resolve_session(token))
        # 停用账号即使密码正确也不能登录
        res = auth.login_attempt("alice", "Str0ng!Pass")
        self.assertFalse(res["ok"])
        self.assertEqual(res["detail"], "用户名或密码错误")

    def test_reset_password_revokes_and_returns_temp(self):
        a, _ = self._mk("alice")
        token, _ = auth.create_session(a["id"])
        res = auth.reset_password(a["id"], must_change=True)
        self.assertTrue(len(res["password"]) >= 10)
        self.assertIsNone(auth.resolve_session(token))
        r = auth.login_attempt("alice", res["password"])
        self.assertTrue(r["ok"])
        self.assertTrue(r["must_change_password"])

    def test_delete_unlinked_requires_confirm_then_deletes(self):
        a, _ = self._mk("solo")
        uid = "ext:%d" % a["id"]
        f = auth.UPLOAD_DIR / "a.mp3"
        f.write_bytes(b"fake-audio")
        with db.db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, created_at, owner_uid, audio_file)"
                " VALUES (?,?,?,?,?)", ("m1", "会", 1, uid, "a.mp3"))
            conn.execute(
                "INSERT INTO voiceprints (owner_uid, name, provider) VALUES (?,?,?)",
                (uid, "张三", "local"))
        with self.assertRaises(auth.AuthError) as cm:
            auth.delete_account(a["id"])
        self.assertEqual(cm.exception.code, "needs_delete_data")
        out = auth.delete_account(a["id"], delete_data=True)
        self.assertEqual(out["deleted_data"]["meetings"], 1)
        self.assertFalse(f.exists())
        self.assertIsNone(auth.get_account(a["id"]))
        with db.db_connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM meetings WHERE owner_uid=?", (uid,)).fetchone()["c"], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM voiceprints WHERE owner_uid=?", (uid,)).fetchone()["c"], 0)

    def test_delete_linked_keeps_nas_data(self):
        a, _ = self._mk("worker", linked_uid="1002")
        with db.db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, created_at, owner_uid) VALUES (?,?,?,?)",
                ("m1", "NAS 会议", 100, "1002"))
        out = auth.delete_account(a["id"])
        self.assertEqual(out["deleted_data"], {})
        self.assertIsNone(auth.get_account(a["id"]))
        with db.db_connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM meetings WHERE id='m1'").fetchone()["c"], 1)

    def test_nas_users_excludes_ext_and_reserved(self):
        self._mk("worker", linked_uid="1002")
        with db.db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, created_at, owner_uid) VALUES (?,?,?,?)",
                ("m1", "会", 1, "1003"))
        names = {u["uid"]: u for u in auth.nas_users()}
        self.assertIn("1002", names)
        self.assertIn("1003", names)
        self.assertEqual(names["1002"]["linked_account_id"], 1)
        for bad in ("local", "unknown"):
            self.assertNotIn(bad, names)
        self.assertFalse(any(k.startswith("ext:") for k in names))


class SessionTests(AuthBase):
    def test_session_lifecycle(self):
        a, _ = self._mk("alice")
        token, csrf = auth.create_session(a["id"], ip="1.2.3.4", ua="UA")
        ctx = auth.resolve_session(token)
        self.assertEqual(ctx["account"]["username"], "alice")
        self.assertEqual(ctx["session"]["csrf_token"], csrf)
        # 数据库只存哈希
        with db.db_connect() as conn:
            row = conn.execute("SELECT token_hash FROM auth_sessions").fetchone()
            self.assertNotEqual(row["token_hash"], token)
            self.assertEqual(len(row["token_hash"]), 64)
        self.assertEqual(auth.revoke_session_by_token(token), 1)
        self.assertIsNone(auth.resolve_session(token))

    def test_session_idle_expiry_and_absolute_expiry(self):
        a, _ = self._mk("alice")
        token, _ = auth.create_session(a["id"], now=1000)
        self.assertIsNotNone(auth.resolve_session(token, touch=False, now=1000 + 11 * 3600))
        self.assertIsNone(auth.resolve_session(token, touch=False, now=1000 + 13 * 3600))
        token2, _ = auth.create_session(a["id"], now=1000)
        with db.db_connect() as conn:
            conn.execute("UPDATE auth_sessions SET idle_expires_at=? WHERE token_hash=?",
                         (10**12, auth._token_hash(token2)))
        self.assertIsNone(auth.resolve_session(token2, now=1000 + 7 * 86400 + 1))

    def test_sliding_touch_updates_idle(self):
        a, _ = self._mk("alice")
        token, _ = auth.create_session(a["id"], now=1000)
        # 6 小时后访问应滑动续期空闲时间（超过 5 分钟节流间隔才写库）
        self.assertIsNotNone(auth.resolve_session(token, now=1000 + 6 * 3600))
        with db.db_connect() as conn:
            row = conn.execute("SELECT last_seen_at, idle_expires_at FROM auth_sessions").fetchone()
            self.assertEqual(row["last_seen_at"], 1000 + 6 * 3600)
            self.assertGreaterEqual(row["idle_expires_at"], 1000 + 6 * 3600 + 11 * 3600)

    def test_list_sessions_hides_full_hash(self):
        a, _ = self._mk("alice")
        auth.create_session(a["id"])
        ss = auth.list_sessions(a["id"])
        self.assertEqual(len(ss), 1)
        self.assertNotIn("token_hash", ss[0])
        self.assertEqual(len(ss[0]["id"]), 16)

    def test_revoke_all(self):
        a, _ = self._mk("alice")
        t1, _ = auth.create_session(a["id"])
        t2, _ = auth.create_session(a["id"])
        self.assertEqual(auth.revoke_all_sessions(), 2)
        self.assertIsNone(auth.resolve_session(t1))
        self.assertIsNone(auth.resolve_session(t2))


class LoginTests(AuthBase):
    def test_wrong_password_generic_message(self):
        self._mk("alice")
        r = auth.login_attempt("alice", "bad-pass", ip="9.9.9.1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["detail"], "用户名或密码错误")
        r2 = auth.login_attempt("no_such_user", "bad-pass", ip="9.9.9.1")
        self.assertEqual(r2["detail"], "用户名或密码错误")

    def test_lockout_and_unlock(self):
        a, _ = self._mk("alice")
        for _ in range(4):
            r = auth.login_attempt("alice", "bad", ip="9.9.9.2")
            self.assertEqual(r["detail"], "用户名或密码错误")
        r5 = auth.login_attempt("alice", "bad", ip="9.9.9.2")
        self.assertTrue(r5.get("locked"))
        self.assertEqual(r5["status"], 429)
        self.assertEqual(r5["detail"], "尝试过多，请稍后再试")
        acc = auth.get_account(a["id"])
        self.assertGreater(acc["locked_until"], int(time.time()))
        self.assertEqual(acc["failed_count"], 5)
        # 锁定期间正确密码也不放行
        r6 = auth.login_attempt("alice", "Str0ng!Pass", ip="9.9.9.2")
        self.assertTrue(r6.get("locked"))
        # 管理员解锁
        auth.unlock_account(a["id"])
        r7 = auth.login_attempt("alice", "Str0ng!Pass", ip="9.9.9.2")
        self.assertTrue(r7["ok"])
        self.assertEqual(auth.get_account(a["id"])["failed_count"], 0)

    def test_lock_duration_escalates_and_caps(self):
        self.assertEqual(auth._lock_seconds(5), 15 * 60)
        self.assertEqual(auth._lock_seconds(6), 30 * 60)
        self.assertEqual(auth._lock_seconds(7), 60 * 60)
        self.assertEqual(auth._lock_seconds(20), 60 * 60)

    def test_success_login_updates_last_login(self):
        a, _ = self._mk("alice")
        r = auth.login_attempt("alice", "Str0ng!Pass", ip="8.8.8.8", ua="UnitTest/1")
        self.assertTrue(r["ok"])
        self.assertNotIn("password_hash", r["account"])
        acc = auth.get_account(a["id"])
        self.assertEqual(acc["last_login_ip"], "8.8.8.8")
        self.assertEqual(acc["last_login_ip"], "8.8.8.8")
        self.assertIsNotNone(auth.resolve_session(r["token"], touch=False))

    def test_rate_limit_per_ip(self):
        limit, _window = auth.RATE_RULES["login"]
        for _ in range(limit):
            auth.check_rate("7.7.7.7", "login")
        with self.assertRaises(auth.RateLimitError) as cm:
            auth.check_rate("7.7.7.7", "login")
        self.assertGreater(cm.exception.retry_after, 0)
        # 其他 IP 不受影响
        auth.check_rate("7.7.7.8", "login")


class ChangePasswordTests(AuthBase):
    def test_change_password_rotates_session(self):
        a, _ = self._mk("alice", must_change_password=True)
        r = auth.login_attempt("alice", "Str0ng!Pass")
        old_token = r["token"]
        other, _ = auth.create_session(a["id"])
        with self.assertRaises(auth.AuthError) as cm:
            auth.change_password(a["id"], "wrong-old", "NewStr0ng!2")
        self.assertEqual(cm.exception.code, "bad_old_password")
        with self.assertRaises(auth.AuthError) as cm:
            auth.change_password(a["id"], "Str0ng!Pass", "123")
        self.assertEqual(cm.exception.code, "weak_password")
        with self.assertRaises(auth.AuthError) as cm:
            auth.change_password(a["id"], "Str0ng!Pass", "Str0ng!Pass")
        self.assertEqual(cm.exception.code, "same_password")
        res = auth.change_password(a["id"], "Str0ng!Pass", "NewStr0ng!2")
        self.assertTrue(res["ok"])
        self.assertIsNone(auth.resolve_session(old_token))
        self.assertIsNone(auth.resolve_session(other))
        ctx = auth.resolve_session(res["token"])
        self.assertIsNotNone(ctx)
        self.assertFalse(ctx["account"]["must_change_password"])
        self.assertFalse(auth.login_attempt("alice", "Str0ng!Pass")["ok"])
        self.assertTrue(auth.login_attempt("alice", "NewStr0ng!2")["ok"])


class AuditAndGatewayTests(AuthBase):
    def test_audit_never_records_secret(self):
        a, _ = self._mk("alice")
        r = auth.login_attempt("alice", "Str0ng!Pass", ip="6.6.6.6")
        auth.change_password(a["id"], "Str0ng!Pass", "NewStr0ng!2")
        rows = auth.list_audit()
        blob = str(rows)
        self.assertNotIn("Str0ng!Pass", blob)
        self.assertNotIn("NewStr0ng!2", blob)
        self.assertNotIn(r["token"], blob)
        self.assertNotIn("scrypt$", blob)
        actions = {x["action"] for x in rows}
        self.assertIn("login_ok", actions)
        self.assertIn("account_create", actions)
        self.assertIn("password_change", actions)

    def test_gateway_settings_defaults_and_sanitize(self):
        d = auth.gateway_settings()
        self.assertFalse(d["enabled"])
        self.assertEqual(d["port"], 12771)
        self.assertEqual(d["bind"], "127.0.0.1")
        self.assertTrue(d["https_only"])
        saved = auth.save_gateway_settings({"enabled": True, "port": 80, "bind": "0.0.0.0",
                                           "https_only": False})
        self.assertFalse(saved["enabled"], "非法端口应被拒绝并回落默认启用状态")
        self.assertTrue(saved["enabled"] is False or saved["port"] == 12771)
        saved = auth.save_gateway_settings({"enabled": True, "port": 12775, "bind": "0.0.0.0",
                                           "https_only": False})
        self.assertTrue(saved["enabled"])
        self.assertEqual(saved["port"], 12775)
        self.assertTrue(auth.gateway_enabled())


if __name__ == "__main__":
    unittest.main(verbosity=2)
