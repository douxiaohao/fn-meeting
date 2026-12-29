#!/usr/bin/env python3
"""1.22.0 会议纪要版本记录测试。

覆盖：
  · report_versions 模块：版本号递增、正文未变不生成空版本、来源/备注/操作者留痕、旧库回填；
  · 接口：保存纪要生成新版本、AI 编辑来源标记、版本列表、单版本内容、回退（回退本身也记版本）、
    重复回退拦截、越权与未登录拦截、回退后「已人工修改」标记随目标版本恢复。
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for p in (str(TESTS_DIR), str(ROOT / "app" / "bin")):
    if p not in sys.path:
        sys.path.insert(0, p)

from fnmeeting import db  # noqa: E402
from fnmeeting import report_versions as rvmod  # noqa: E402
from test_api import ALICE, BOB, ServerCase  # noqa: E402

# ============================ 模块单元测试 ============================

class ReportVersionsUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fnm-rv-"))
        self._old_db = db.DB_PATH
        db.DB_PATH = str(self.tmp / "meetings.db")
        self.addCleanup(self._restore_db)
        db.init_db()

    def _restore_db(self):
        db.DB_PATH = self._old_db
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _new_meeting(self, mid: str, report: str = "", edited_at: int = 0) -> None:
        with db.db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, created_at, status, report,"
                " report_edited_at, owner_uid, owner_name) VALUES (?,?,?,?,?,?,?,?)",
                (mid, "测试会议", 1767000000, "done", report, edited_at, "1002", "alice"))

    def test_numbering_dedupe_and_labels(self):
        mid = "11111111-1111-4111-8111-111111111111"
        self._new_meeting(mid)
        # 首次记录 v1
        self.assertEqual(rvmod.record_report_version(mid, "第一版纪要", "initial"), 1)
        # 正文完全相同：不生成空版本
        self.assertEqual(rvmod.record_report_version(mid, "第一版纪要", "manual"), 0)
        # 空白差异（首尾空白 / CRLF）也算没变
        self.assertEqual(rvmod.record_report_version(mid, "  第一版纪要\r\n", "manual"), 0)
        # 内容变化：v2，人工编辑，留操作者
        self.assertEqual(rvmod.record_report_version(
            mid, "第二版纪要\n新增一行", "manual", actor_uid="1000", actor_name="窦晓浩"), 2)
        # v3：AI 编辑 + 指令备注
        self.assertEqual(rvmod.record_report_version(
            mid, "第三版纪要", "ai_edit", actor_uid="1000", actor_name="窦晓浩",
            note="精简一下"), 3)
        # 空正文不记
        self.assertEqual(rvmod.record_report_version(mid, "   ", "manual"), 0)

        items = rvmod.list_report_versions(mid)
        self.assertEqual([x["version"] for x in items], [3, 2, 1])
        self.assertTrue(items[0]["current"])
        self.assertFalse(items[-1]["current"])
        self.assertEqual(items[0]["source_label"], "AI 编辑：精简一下")
        self.assertEqual(items[1]["source_label"], "人工编辑")
        self.assertEqual(items[1]["actor_name"], "窦晓浩")
        self.assertEqual(items[2]["source_label"], "首次生成")
        self.assertTrue(items[1]["edited"])
        self.assertFalse(items[2]["edited"])
        self.assertTrue(items[0]["preview"].startswith("第三版纪要"))

        v1 = rvmod.get_report_version(mid, 1)
        self.assertEqual(v1["report"], "第一版纪要")
        self.assertFalse(v1["current"])
        self.assertEqual(v1["latest_version"], 3)
        self.assertIsNone(rvmod.get_report_version(mid, 99))
        self.assertEqual(rvmod.report_version_meta(mid),
                         {"report_version": 3, "report_version_count": 3})

    def test_revert_note_label(self):
        mid = "22222222-2222-4222-8222-222222222222"
        self._new_meeting(mid)
        rvmod.record_report_version(mid, "A", "initial")
        rvmod.record_report_version(mid, "B", "manual")
        rvmod.record_report_version(mid, "A", "revert", note="回退到 v1")
        items = rvmod.list_report_versions(mid)
        self.assertEqual(items[0]["source_label"], "回退到 v1")
        self.assertTrue(items[0]["edited"])

    def test_backfill_legacy_versions_is_idempotent(self):
        mid1 = "33333333-3333-4333-8333-333333333333"
        mid2 = "44444444-4444-4444-8444-444444444444"
        mid3 = "55555555-5555-4555-8555-555555555555"
        # 模拟升级前的库：已有纪要、尚无版本记录
        self._new_meeting(mid1, "升级前已存在的纪要", edited_at=1767000100)
        self._new_meeting(mid2, "")           # 空纪要不应有版本
        self._new_meeting(mid3, "机器生成的纪要")

        db.init_db()
        items = rvmod.list_report_versions(mid1)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["version"], 1)
        self.assertEqual(items[0]["source"], "legacy")
        self.assertEqual(items[0]["source_label"], "历史版本")
        self.assertTrue(items[0]["edited"])
        # 升级前未被人工改过的保持「未人工修改」
        self.assertFalse(rvmod.list_report_versions(mid3)[0]["edited"])
        self.assertEqual(rvmod.list_report_versions(mid2), [])

        # 再次初始化不会重复回填
        db.init_db()
        self.assertEqual(len(rvmod.list_report_versions(mid1)), 1)
        # 回填后继续修改，版本号从 v2 开始
        self.assertEqual(rvmod.record_report_version(mid1, "升级后改了一版", "manual"), 2)

    def test_failure_never_breaks_caller(self):
        # 表被删掉时 record 只返回 0，不抛异常（不能影响纪要保存本身）
        with sqlite3.connect(db.DB_PATH) as conn:
            conn.execute("DROP TABLE report_versions")
        self.assertEqual(rvmod.record_report_version("any-id", "内容", "manual"), 0)


# ============================ 接口集成测试 ============================

class ReportVersionApiTests(ServerCase):
    def _create_meeting(self, title: str) -> str:
        code, d, _ = self.srv.post(
            "/api/import/text", ALICE,
            {"title": title,
             "text": "张三：这次周会我们对一下上线计划，接口联调周三前完成，测试周四提测。"})
        self.assertEqual(code, 200, d)
        mid = d["id"] if isinstance(d, dict) and "id" in d else d["meeting"]["id"]
        # 等后台导入任务跑完（测试环境 LLM 不可用，很快变成 failed，此时允许人工改纪要）
        deadline = time.time() + 10
        while time.time() < deadline:
            code, m, _ = self.srv.get(f"/api/meetings/{mid}", ALICE, via="socket")
            if code == 200 and m.get("status") in ("done", "failed"):
                return mid
            time.sleep(0.1)
        self.fail("导入任务未在 10 秒内结束")

    def _update_report(self, mid: str, report: str, **extra) -> dict:
        body = {"report": report}
        body.update(extra)
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/update", ALICE, body, via="socket")
        self.assertEqual(code, 200, d)
        return d

    def test_save_creates_versions_and_lists_them(self):
        mid = self._create_meeting("版本记录-保存")
        m = self._update_report(mid, "第一版纪要\n- 要点一")
        self.assertEqual(m["report_version"], 1)
        self.assertEqual(m["report_version_count"], 1)
        self.assertGreater(m["report_edited_at"], 0)

        # 再次保存相同内容：不新增版本
        m2 = self._update_report(mid, "第一版纪要\n- 要点一")
        self.assertEqual(m2["report_version"], 1)
        self.assertEqual(m2["report_version_count"], 1)

        # AI 编辑应用后保存：来源与指令进版本记录
        m3 = self._update_report(mid, "第一版纪要\n- 要点一（精简）",
                                 report_source="ai_edit", report_note="精简一下")
        self.assertEqual(m3["report_version"], 2)
        self.assertEqual(m3["report_version_count"], 2)

        code, d, _ = self.srv.get(f"/api/meetings/{mid}/versions", ALICE, via="socket")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["current_version"], 2)
        items = d["items"]
        self.assertEqual([x["version"] for x in items], [2, 1])
        self.assertEqual(items[0]["source_label"], "AI 编辑：精简一下")
        self.assertTrue(items[0]["current"])
        self.assertEqual(items[0]["actor_name"], "alice")
        self.assertEqual(items[1]["source_label"], "人工编辑")
        self.assertEqual(items[1]["preview"], "第一版纪要")
        # 列表不含正文（省流量）
        self.assertNotIn("report", items[0])

        code, v, _ = self.srv.get(f"/api/meetings/{mid}/versions/1", ALICE, via="socket")
        self.assertEqual(code, 200, v)
        self.assertEqual(v["report"], "第一版纪要\n- 要点一")
        self.assertFalse(v["current"])
        code, v2, _ = self.srv.get(f"/api/meetings/{mid}/versions/2", ALICE, via="socket")
        self.assertEqual(code, 200)
        self.assertTrue(v2["current"])

        # 会议详情也带版本摘要
        code, detail, _ = self.srv.get(f"/api/meetings/{mid}", ALICE, via="socket")
        self.assertEqual(detail["report_version"], 2)
        self.assertEqual(detail["report_version_count"], 2)

    def test_revert_restores_content_and_records_new_version(self):
        mid = self._create_meeting("版本记录-回退")
        self._update_report(mid, "原始版本")
        self._update_report(mid, "第二版内容", report_source="ai_edit", report_note="改写")

        # 回退到 v1（人工版本）：正文恢复、已人工修改标记为真、生成 v3
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/1/revert", ALICE, {},
                                   via="socket")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["report"], "原始版本")
        self.assertEqual(d["reverted_to"], 1)
        self.assertEqual(d["version_created"], 3)
        self.assertEqual(d["report_version"], 3)
        self.assertGreater(d["report_edited_at"], 0)

        code, lst, _ = self.srv.get(f"/api/meetings/{mid}/versions", ALICE, via="socket")
        self.assertEqual(code, 200)
        self.assertEqual([x["version"] for x in lst["items"]], [3, 2, 1])
        self.assertEqual(lst["items"][0]["source_label"], "回退到 v1")
        self.assertTrue(lst["items"][0]["current"])

        # 已回退到 v1，再次回退到 v1 被拦截
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/1/revert", ALICE, {},
                                   via="socket")
        self.assertEqual(code, 400)
        self.assertIn("无需回退", d.get("detail", ""))

        # 回退到 v2（AI 编辑应用后的版本，属于人工改动）：内容恢复且仍标「已人工修改」
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/2/revert", ALICE, {},
                                   via="socket")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["report"], "第二版内容")
        self.assertGreater(d["report_edited_at"], 0)
        self.assertEqual(d["report_version"], 4)

        # 构造一个「机器生成」版本（edited=0），再人工改一版；回退到机器版时「已人工修改」标记应清零
        now = int(time.time())
        with sqlite3.connect(self.srv.data_dir / "meetings.db") as conn:
            conn.execute(
                "INSERT INTO report_versions (meeting_id, version, report, preview, chars,"
                " source, note, actor_uid, actor_name, edited, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (mid, 5, "模型重新生成的纪要", "模型重新生成的纪要", 9, "resummarize",
                 "", "", "", 0, now))
        m6 = self._update_report(mid, "又一次人工修改")
        self.assertEqual(m6["report_version"], 6)
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/5/revert", ALICE, {},
                                   via="socket")
        self.assertEqual(code, 200, d)
        self.assertEqual(d["report"], "模型重新生成的纪要")
        self.assertEqual(d["report_edited_at"], 0)
        self.assertEqual(d["report_version"], 7)

        # 回退到不存在的版本：404
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/99/revert", ALICE, {},
                                   via="socket")
        self.assertEqual(code, 404)
        code, d, _ = self.srv.get(f"/api/meetings/{mid}/versions/99", ALICE, via="socket")
        self.assertEqual(code, 404)

    def test_auth_and_isolation(self):
        mid = self._create_meeting("版本记录-越权")
        self._update_report(mid, "只有 alice 能看")
        # 未登录
        code, d, _ = self.srv.get(f"/api/meetings/{mid}/versions", via="socket")
        self.assertEqual(code, 401)
        code, d, _ = self.srv.get(f"/api/meetings/{mid}/versions/1", via="socket")
        self.assertEqual(code, 401)
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/1/revert", None, {},
                                   via="socket")
        self.assertEqual(code, 401)
        # 其他用户
        code, d, _ = self.srv.get(f"/api/meetings/{mid}/versions", BOB, via="socket")
        self.assertEqual(code, 403)
        code, d, _ = self.srv.get(f"/api/meetings/{mid}/versions/1", BOB, via="socket")
        self.assertEqual(code, 403)
        code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/1/revert", BOB, {},
                                   via="socket")
        self.assertEqual(code, 403)
        # 会议不存在
        ghost = "99999999-9999-4999-8999-999999999999"
        code, d, _ = self.srv.get(f"/api/meetings/{ghost}/versions", ALICE, via="socket")
        self.assertEqual(code, 404)

    def test_revert_blocked_while_processing(self):
        mid = self._create_meeting("版本记录-处理中")
        self._update_report(mid, "可回退内容")
        self._update_report(mid, "当前内容")
        with sqlite3.connect(self.srv.data_dir / "meetings.db") as conn:
            conn.execute("UPDATE meetings SET status='summarizing' WHERE id=?", (mid,))
        try:
            code, d, _ = self.srv.post(f"/api/meetings/{mid}/versions/1/revert", ALICE, {},
                                       via="socket")
            self.assertEqual(code, 409, d)
        finally:
            with sqlite3.connect(self.srv.data_dir / "meetings.db") as conn:
                conn.execute("UPDATE meetings SET status='done' WHERE id=?", (mid,))


if __name__ == "__main__":
    unittest.main()
