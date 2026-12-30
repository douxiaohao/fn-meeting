#!/usr/bin/env python3
"""1.23.0 来源字典与设备令牌来源测试。

覆盖：
  · 来源字典默认值（含 Apple Watch / iPhone 及图标）与登录可读；
  · 管理员保存来源字典（新增自定义来源与图标），会议来源标签随之更新；
  · 来源字典校验（重复值、缺少 record、非法图标）；
  · 外部入口管理员修改来源字典被拒（403 nas_only）；
  · 设备令牌来源字段：创建、列表展示、非法来源、上传未带 source 时沿用令牌来源；
  · 老数据迁移：watch / iphone 与旧令牌名回填为 Apple Watch / iPhone。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for p in (str(TESTS_DIR), str(ROOT / "app" / "bin")):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("FNM_SCRYPT_N", "1024")

from fnmeeting import config, db  # noqa: E402
from test_api import ADMIN, make_server  # noqa: E402
from test_device_tokens import _multipart, bearer, create_token  # noqa: E402
from test_external_zone import (  # noqa: E402
    STRONG_PW,
    ExtClient,
    create_account,
    enable_external,
    free_port,
)


class SourceDictApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        cls.boss = create_account(cls.srv, "boss", is_admin=True)
        cls.ext_port = free_port()
        code, d = enable_external(cls.srv, cls.ext_port)
        assert code == 200, (code, d)

    def test_sources_defaults_and_login_required(self):
        code, d, _ = self.srv.get("/api/sources", via="socket")
        self.assertEqual(code, 401)
        code, d, _ = self.srv.get("/api/sources", ADMIN, via="socket")
        self.assertEqual(code, 200, d)
        items = {x["value"]: x for x in d["items"]}
        for v in ("record", "tmeet", "audio", "text", "Apple Watch", "iPhone"):
            self.assertIn(v, items, v)
        self.assertEqual(items["Apple Watch"]["label"], "Apple Watch")
        self.assertEqual(items["Apple Watch"]["icon"], "watch")
        self.assertEqual(items["iPhone"]["icon"], "phone")
        keys = {x["key"] for x in d["icons"]}
        self.assertIn("watch", keys)
        self.assertIn("phone", keys)
        # 图标库扩充的设备类图标（Lucide）
        for k in ("laptop", "headphones", "headset", "server", "router", "projector"):
            self.assertIn(k, keys, k)
        self.assertTrue(all(x.get("group") for x in d["icons"]), "图标应带分组")

    def test_save_sources_and_meeting_label_sync(self):
        code, d, _ = self.srv.get("/api/sources", ADMIN, via="socket")
        items = d["items"]
        custom = {"value": "会议室终端", "label": "会议室终端", "icon": "desktop"}
        if not any(x["value"] == custom["value"] for x in items):
            items.append(custom)
        code, r, _ = self.srv.post("/api/admin/sources", ADMIN,
                                   {"items": items}, via="socket")
        self.assertEqual(code, 200, r)
        self.assertTrue(r.get("ok"))
        saved = {x["value"]: x for x in r["items"]}
        self.assertEqual(saved["会议室终端"]["icon"], "desktop")
        # 上传一场来源为自定义值的会议，来源标签来自字典
        body, ctype = _multipart({"title": "来源字典测试", "source": "会议室终端"})
        hdrs = dict(ADMIN)
        hdrs["Content-Type"] = ctype
        code, m, _ = self.srv._do("POST", "/api/import/audio", hdrs, body, "socket", "json")
        self.assertEqual(code, 200, m)
        code, detail, _ = self.srv.get("/api/meetings/" + m["id"], ADMIN, via="socket")
        self.assertEqual(code, 200, detail)
        self.assertEqual(detail.get("source"), "会议室终端")
        self.assertEqual(detail.get("source_label"), "会议室终端")

    def test_save_sources_validation(self):
        code, d, _ = self.srv.get("/api/sources", ADMIN, via="socket")
        base = d["items"]
        # 重复来源值
        bad = base + [{"value": "record", "label": "重复", "icon": "mic"}]
        code, r, _ = self.srv.post("/api/admin/sources", ADMIN, {"items": bad}, via="socket")
        self.assertEqual(code, 400, r)
        # 缺少 record
        bad = [x for x in base if x["value"] != "record"]
        code, r, _ = self.srv.post("/api/admin/sources", ADMIN, {"items": bad}, via="socket")
        self.assertEqual(code, 400, r)
        # 非法图标
        bad = [dict(x) for x in base]
        bad[0]["icon"] = "not-an-icon"
        code, r, _ = self.srv.post("/api/admin/sources", ADMIN, {"items": bad}, via="socket")
        self.assertEqual(code, 400, r)

    def test_preset_sources_locked(self):
        code, d, _ = self.srv.get("/api/sources", ADMIN, via="socket")
        base = d["items"]
        # 删除任一系统预设来源 → 400
        for val in ("record", "tmeet", "audio", "text", "Apple Watch", "iPhone"):
            bad = [x for x in base if x["value"] != val]
            code, r, _ = self.srv.post("/api/admin/sources", ADMIN, {"items": bad}, via="socket")
            self.assertEqual(code, 400, (val, r))
        # 修改预设来源的显示名与图标 → 保存后仍为预设值
        changed = [dict(x) for x in base]
        for x in changed:
            if x["value"] == "Apple Watch":
                x["label"] = "改名手表"
                x["icon"] = "laptop"
            if x["value"] == "record":
                x["label"] = "改名本系统"
        code, r, _ = self.srv.post("/api/admin/sources", ADMIN, {"items": changed}, via="socket")
        self.assertEqual(code, 200, r)
        saved = {x["value"]: x for x in r["items"]}
        self.assertEqual(saved["Apple Watch"]["label"], "Apple Watch")
        self.assertEqual(saved["Apple Watch"]["icon"], "watch")
        self.assertEqual(saved["record"]["label"], "本系统")
        # 预设来源固定在列表最前
        self.assertEqual([x["value"] for x in r["items"][:6]],
                         ["record", "tmeet", "audio", "text", "Apple Watch", "iPhone"])

    def test_external_admin_cannot_save_sources(self):
        c = ExtClient(self.ext_port)
        code, js, _, _ = c.login("boss", STRONG_PW)
        self.assertEqual(code, 200, js)
        code, d, _, _ = c.req("GET", "/api/sources")
        self.assertEqual(code, 200, d)
        code, r, _, _ = c.post("/api/admin/sources", {"items": d["items"]})
        self.assertEqual(code, 403, r)
        self.assertEqual(r.get("code"), "nas_only")


class DeviceTokenSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = make_server()
        cls.boss = create_account(cls.srv, "boss", is_admin=True)
        cls.worker = create_account(cls.srv, "worker", linked_uid="1002")
        cls.ext_port = free_port()
        code, d = enable_external(cls.srv, cls.ext_port)
        assert code == 200, (code, d)

    def _req(self, method: str, path: str, headers: dict | None = None, body=None):
        from test_external_zone import http_req
        return http_req(self.ext_port, method, path, headers, body)

    def test_token_source_and_list_label(self):
        tok, info = create_token(self.srv, self.worker["id"],
                                 name="iPhone 快捷指令", source="iPhone")
        self.assertEqual(info.get("source"), "iPhone")
        code, d, _ = self.srv.get("/api/admin/tokens", ADMIN, via="socket")
        self.assertEqual(code, 200)
        item = next(x for x in d["items"] if x["id"] == info["id"])
        self.assertEqual(item.get("source"), "iPhone")
        self.assertEqual(item.get("source_label"), "iPhone")
        self.assertEqual(item.get("source_icon"), "phone")
        # 非法来源被拒绝
        code, r, _ = self.srv.post("/api/admin/tokens/create", ADMIN,
                                   {"account_id": self.worker["id"], "name": "bad",
                                    "source": "不存在的来源"}, via="socket")
        self.assertEqual(code, 400, r)
        self.assertEqual(r.get("code"), "bad_source")

    def test_upload_without_source_uses_token_source(self):
        tok, _ = create_token(self.srv, self.worker["id"],
                              name="iPhone 快捷指令", source="iPhone")
        body, ctype = _multipart({"title": "手机录音"})
        code, d, _, _ = self._req("POST", "/api/import/audio",
                                  bearer(tok, {"Content-Type": ctype}), body)
        self.assertEqual(code, 200, d)
        code, m, _, _ = self._req("GET", f"/api/meetings/{d['id']}", bearer(tok))
        self.assertEqual(code, 200, m)
        self.assertEqual(m.get("source"), "iPhone")
        self.assertEqual(m.get("source_label"), "iPhone")


class SourceMigrationTests(unittest.TestCase):
    def test_init_db_migrates_watch_iphone_and_token_source(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "m.db")
            with mock.patch.object(db, "DB_PATH", path), \
                    mock.patch.object(config, "DB_PATH", path):
                db.init_db()
                with sqlite3.connect(path) as conn:
                    conn.execute(
                        "INSERT INTO meetings (id, title, source, created_at)"
                        " VALUES ('m1','手表会','watch',0)")
                    conn.execute(
                        "INSERT INTO api_tokens (account_id, name, token_hash, token_prefix,"
                        " scopes, source, created_at, expires_at, revoked, created_by)"
                        " VALUES (1,'Apple Watch 快捷指令','h1','fnm_a','upload','',0,0,0,'')")
                    conn.execute(
                        "INSERT INTO api_tokens (account_id, name, token_hash, token_prefix,"
                        " scopes, source, created_at, expires_at, revoked, created_by)"
                        " VALUES (1,'IPhone 快捷指令','h2','fnm_b','upload','',0,0,0,'')")
                    conn.commit()
                db.init_db()
                with sqlite3.connect(path) as conn:
                    src = conn.execute(
                        "SELECT source FROM meetings WHERE id='m1'").fetchone()[0]
                    toks = dict(conn.execute(
                        "SELECT name, source FROM api_tokens").fetchall())
            self.assertEqual(src, "Apple Watch")
            self.assertEqual(toks["Apple Watch 快捷指令"], "Apple Watch")
            self.assertEqual(toks["IPhone 快捷指令"], "iPhone")


if __name__ == "__main__":
    unittest.main()
