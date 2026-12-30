#!/usr/bin/env python3
"""1.18.0 内置化相关单元测试（不启服务、不联网，仅标准库 unittest）。

覆盖：
  · WB_MODE / VP_PROVIDER 的取值归一与派生函数（wb_mode / vp_local_like / vp_db_provider / vp_local_model）
  · 内置 WorkBuddy 整段识别结果（云端 [m:ss.ss, m:ss.ss, N] 文本）→ 项目逐字稿格式的转换与说话人重排
  · 内置声纹引擎（vp-engine）与内置 CLI 资源的随包路径
  · 共用 WebSocket 客户端的错误文案带上调用方 label

运行方式：
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = ROOT / "app" / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from fnmeeting import config  # noqa: E402


class WbModeTests(unittest.TestCase):
    """WB_MODE 只认外部中继 / 内置 CLI 两类，默认内置 CLI（1.18.0 起安装即用）。"""

    def _mode(self, value):
        with mock.patch.dict(config.CFG, {"WB_MODE": value}, clear=False):
            return config.wb_mode()

    def test_default_is_internal(self):
        with mock.patch.dict(config.CFG, {}, clear=True):
            self.assertEqual(config.wb_mode(), "internal")

    def test_internal_aliases(self):
        for v in ("internal", "builtin", "embedded", "CLI", " local ", "Internal"):
            with self.subTest(v=v):
                self.assertEqual(self._mode(v), "internal")

    def test_explicit_external(self):
        for v in ("external", "relay", "http", " External "):
            with self.subTest(v=v):
                self.assertEqual(self._mode(v), "external")

    def test_unknown_falls_back_to_internal(self):
        for v in ("", "whatever", None):
            with self.subTest(v=v):
                self.assertEqual(self._mode(v), "internal")

    def test_install_defaults_are_builtin(self):
        """缺省（未配置）时：识别与纪要走内置 WorkBuddy，声纹走内置模型。"""
        from fnmeeting import cloud
        from fnmeeting import local_ai as la
        with mock.patch.dict(config.CFG, {}, clear=True):
            self.assertEqual(la.asr_provider("rt"), "workbuddy")
            self.assertEqual(la.asr_provider("off"), "workbuddy")
            self.assertEqual(cloud.llm_provider(), "workbuddy")
            self.assertEqual(la.vp_provider(), "builtin")

    def test_workbuddy_separates_speakers_follows_mode(self):
        from fnmeeting import wb
        with mock.patch.dict(config.CFG, {"WB_MODE": "internal"}, clear=False):
            self.assertTrue(wb.workbuddy_separates_speakers())
        with mock.patch.dict(config.CFG, {"WB_MODE": "external"}, clear=False):
            self.assertFalse(wb.workbuddy_separates_speakers())


class VpProviderTests(unittest.TestCase):
    """声纹来源：tencent / local（speech-lab）/ builtin（随包 wespeaker，共用本地库）。"""

    def _with(self, provider, model="wespeaker"):
        return mock.patch.dict(config.CFG, {"VP_PROVIDER": provider, "VP_LOCAL_MODEL": model},
                               clear=False)

    def test_provider_aliases(self):
        from fnmeeting import local_ai as la
        for v in ("builtin", "embedded", "internal", "Builtin"):
            with self.subTest(v=v), self._with(v):
                self.assertEqual(la.vp_provider(), "builtin")
        for v in ("local", "sherpa", "ondevice"):
            with self.subTest(v=v), self._with(v):
                self.assertEqual(la.vp_provider(), "local")
        with self._with("nonsense"):
            self.assertEqual(la.vp_provider(), "builtin")
        with mock.patch.dict(config.CFG, {}, clear=True):
            self.assertEqual(la.vp_provider(), "builtin")

    def test_local_like_and_db_provider(self):
        from fnmeeting import local_ai as la
        with self._with("builtin"):
            self.assertTrue(la.vp_local_like())
            self.assertTrue(la.vp_local_like("builtin"))
            self.assertEqual(la.vp_db_provider(), "local")   # 内置模型与本地库共用数据
        with self._with("local"):
            self.assertTrue(la.vp_local_like())
            self.assertEqual(la.vp_db_provider(), "local")
        with self._with("tencent"):
            self.assertFalse(la.vp_local_like())
            self.assertEqual(la.vp_db_provider(), "tencent")

    def test_builtin_model_is_forced_to_wespeaker(self):
        from fnmeeting import local_ai as la
        with self._with("builtin", model="campplus"):
            self.assertEqual(la.vp_local_model(), "wespeaker")
        with self._with("local", model="campplus"):
            self.assertEqual(la.vp_local_model(), "campplus")

    def test_threshold_shared_with_local(self):
        from fnmeeting import local_ai as la
        with self._with("builtin"), mock.patch.dict(config.CFG, {"VP_LOCAL_THRESHOLD": "62"}, clear=False):
            self.assertAlmostEqual(la.vp_threshold(), 62.0)


class BuiltinAsrParseTests(unittest.TestCase):
    """内置整段识别：云端行格式 → 项目逐字稿（[m:ss.SSS,m:ss.SSS,spk:N] 文本，spk 按首次出现重排）。"""

    SAMPLE = ("[0:01.50, 0:04.20, 2] 大家好，今天的会由我主持。\n"
              "[0:04.60, 0:08.00, 5] 我先同步一下进度。\n"
              "[0:08.30, 0:12.00, 2] 好的。\n"
              "没有时间戳的一行\n")

    def test_parse_segments(self):
        from fnmeeting.wb_internal.asr_file import _parse_segments
        segs = _parse_segments(self.SAMPLE)
        self.assertEqual(len(segs), 4)
        self.assertEqual((segs[0]["begin"], segs[0]["end"], segs[0]["speaker"]), (1.5, 4.2, 2))
        self.assertEqual(segs[1]["speaker"], 5)
        self.assertEqual(segs[2]["text"], "好的。")
        self.assertIsNone(segs[3]["speaker"])
        self.assertEqual(segs[3]["text"], "没有时间戳的一行")

    def test_segments_to_transcript(self):
        from fnmeeting.wb_internal.asr_file import _parse_segments, _segments_to_transcript
        text, n_lines, n_spk = _segments_to_transcript(_parse_segments(self.SAMPLE))
        lines = text.splitlines()
        self.assertEqual(n_lines, 4)
        self.assertEqual(n_spk, 2)                          # 原始 spk 2 / 5 → 重排为 0 / 1
        self.assertIn("spk:0] 大家好，今天的会由我主持。", lines[0])
        self.assertIn("spk:1] 我先同步一下进度。", lines[1])
        self.assertIn("spk:0] 好的。", lines[2])
        self.assertEqual(lines[3], "没有时间戳的一行")
        # 每行时间戳要是 [数字:数字,数字:数字,spk:N] 结构，便于前端与说话人分离解析
        self.assertRegex(lines[0], r"^\[\d+:\d{2}\.\d{3},\d+:\d{2}\.\d{3},spk:0\] ")


class BuiltinAsrCreditTests(unittest.TestCase):
    """整段识别记账：云端 data.usage.credit 是本次扣除的积分（与 audio_second 用量分开）。"""

    def test_usage_of_extracts_audio_second_and_credit(self):
        from fnmeeting.wb_internal.asr_file import _usage_of
        self.assertEqual(
            _usage_of({"usage": {"meters": {"audio_second": 369.536}, "credit": 4.69}}),
            (369.536, 4.69))
        self.assertEqual(_usage_of({"usage": {"meters": {"audio_second": 12.2}}}), (12.2, None))
        self.assertEqual(_usage_of({}), (None, None))
        self.assertEqual(_usage_of({"usage": None}), (None, None))
        # 异常值（负数 / 字符串 / 布尔 / NaN）不应写进记账
        self.assertEqual(_usage_of({"usage": {"credit": -1, "meters": {"audio_second": "x"}}}),
                         (None, None))
        self.assertEqual(_usage_of({"usage": {"credit": True}}), (None, None))
        self.assertEqual(_usage_of({"usage": {"credit": float("nan")}}), (None, None))

    def test_transcribe_records_credit_separately_from_cost(self):
        from fnmeeting.wb_internal import asr_file
        fake = {
            "segments": asr_file._parse_segments("[0:00.00, 0:01.50, 0] 你好"),
            "text": "[0:00.00, 0:01.50, 0] 你好",
            "audio_second": 61.0,
            "credit": 0.77,
            "task_id": "t-1",
            "engine": "16k_zh_en_meeting",
        }
        calls = []
        with mock.patch.object(asr_file, "_transcribe_once", return_value=fake), \
             mock.patch.object(asr_file, "log_ai_call",
                               side_effect=lambda *a, **k: calls.append((a, k))):
            out = asr_file.transcribe(Path("dummy.m4a"), meeting_id="m-1")
        self.assertIn("你好", out)
        self.assertEqual(len(calls), 1)
        kw = calls[0][1]
        self.assertEqual(kw["amount"], 61.0)       # 音频秒数（用量）
        self.assertEqual(kw["unit"], "sec")
        self.assertEqual(kw["cost"], 0.0)          # 不折算成人民币
        self.assertEqual(kw["credit"], 0.77)       # 云端返回的积分
        self.assertIn("0.77", kw["detail"])

    def test_transcribe_failure_logs_zero_credit(self):
        from fnmeeting.wb_internal import asr_file
        calls = []
        with mock.patch.object(asr_file, "_transcribe_once",
                               side_effect=RuntimeError("转写任务失败")), \
             mock.patch.object(asr_file, "log_ai_call",
                               side_effect=lambda *a, **k: calls.append(k)):
            with self.assertRaises(RuntimeError):
                asr_file.transcribe(Path("dummy.m4a"), meeting_id="m-2")
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0]["ok"])
        self.assertEqual(calls[0]["credit"], 0.0)


class BuiltinResourceTests(unittest.TestCase):
    """随包资源：内置 CLI 与内置声纹引擎都在 app/bin 下，路径由环境变量或默认值决定。"""

    def test_builtin_model_constant(self):
        from fnmeeting import vp_builtin
        self.assertEqual(vp_builtin.BUILTIN_MODEL, "wespeaker")

    def test_engine_dir_exists(self):
        from fnmeeting import vp_builtin
        d = vp_builtin.engine_dir()
        self.assertTrue(d.is_dir(), d)
        self.assertTrue((d / "sv_server.py").is_file())
        self.assertTrue((d / "models" / "sv" / "wespeaker_zh_cnceleb_resnet34_LM.onnx").is_file())
        self.assertTrue((d / "pylib" / "sherpa_onnx").is_dir())

    def test_cli_dir_exists(self):
        from fnmeeting.wb_internal import paths
        d = paths.cli_dir()
        self.assertTrue((d / "bin" / "codebuddy").is_file())
        self.assertTrue((d / "package.json").is_file())

    def test_asr_model_names(self):
        from fnmeeting.wb_internal import paths
        self.assertEqual(paths.ASR_MODEL, "cloud-asr-3")      # 实时
        self.assertEqual(paths.FILE_ASR_MODEL, "wb-asr")      # 整段（带说话人分离）


class BuiltinEngineSpawnTests(unittest.TestCase):
    """拉起内置声纹引擎：sys.executable 为空（应用沙箱常见）时不能拿空串当 argv[0]。"""

    def test_python_bin_found_when_sys_executable_empty(self):
        from fnmeeting import vp_builtin
        with mock.patch.object(vp_builtin.sys, "executable", ""):
            py = vp_builtin.python_bin()
        self.assertTrue(py, "PATH / 常见绝对路径里应能找到 python3")
        self.assertTrue(os.access(py, os.X_OK), py)

    def test_spawn_uses_resolved_python_when_sys_executable_empty(self):
        from fnmeeting import vp_builtin
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            eng = root / "vp-engine"
            (eng / "models" / "sv").mkdir(parents=True)
            (eng / "sv_server.py").write_text("# stub\n", encoding="utf-8")
            (eng / "models" / "sv" / "wespeaker.onnx").write_bytes(b"stub")
            captured = {}

            class FakeProc:
                pid = 12345

                def poll(self):
                    return None

            def fake_popen(cmd, **kw):
                captured["cmd"] = cmd
                return FakeProc()

            saved = dict(vp_builtin._STATE)
            try:
                with mock.patch.object(vp_builtin, "engine_dir", lambda: eng), \
                     mock.patch.object(vp_builtin, "DATA_DIR", root / "data"), \
                     mock.patch.object(vp_builtin.sys, "executable", ""), \
                     mock.patch.object(vp_builtin.subprocess, "Popen", fake_popen):
                    ok = vp_builtin._spawn_locked()
                self.assertTrue(ok, vp_builtin._STATE.get("last_error"))
                cmd = captured.get("cmd") or []
                self.assertTrue(cmd and cmd[0], "解释器路径不能为空")
                self.assertNotIn("Permission denied", vp_builtin._STATE.get("last_error") or "")
                self.assertTrue(os.access(cmd[0], os.X_OK), cmd[0])
                self.assertEqual(cmd[1], str(eng / "sv_server.py"))
            finally:
                vp_builtin._STATE.clear()
                vp_builtin._STATE.update(saved)


class BuiltinLiveAsrTests(unittest.TestCase):
    """内置实时识别：等 asr.started 之前读线程必须已在收消息（否则必然 8 秒超时、上屏没字）。"""

    def test_session_reads_started_event_without_timeout(self):
        from fnmeeting.wb_internal import asr_live

        class FakeWS:
            def __init__(self, *a, **kw):
                self.sent = []
                self.closed = False
                self._queue = [(0x1, b'{"event":"asr.started"}')]

            def send_text(self, text):
                self.sent.append(text)

            def send_binary(self, data):
                pass

            def recv(self):
                if self._queue:
                    return self._queue.pop(0)
                time.sleep(0.02)
                raise TimeoutError()

            def close(self):
                self.closed = True

        made = []

        def make_ws(*a, **kw):
            w = FakeWS(*a, **kw)
            made.append(w)
            return w

        with mock.patch.object(asr_live, "WSConn", make_ws), \
             mock.patch.object(asr_live.auth, "access_token",
                               return_value=("tok", "uid-1")):
            t0 = time.time()
            sess = asr_live.CloudAsrSession("sid-live-test")
            elapsed = time.time() - t0
            try:
                self.assertLess(elapsed, 2.0, "asr.started 应立刻被读线程收到，不应等到 8 秒超时")
                self.assertTrue(sess.started.is_set())
                self.assertEqual(sess.error, "")
                self.assertTrue(made and made[0].sent)
                self.assertIn("asr.start", made[0].sent[0])
            finally:
                sess.close()
        self.assertTrue(made[0].closed)


class RewardsTests(unittest.TestCase):
    """每日积分任务：Buddy 加油站签到 + Buddy 旅行派猫猫（状态机与定时判定）。"""

    def setUp(self):
        from fnmeeting.wb_internal import rewards
        self.rw = rewards

    def test_checkin_success_already_and_401(self):
        with mock.patch.object(self.rw, "_cloud_json",
                               return_value=(200, {"code": 0, "data": {"credit": 100}}, "")):
            r = self.rw._checkin("t", "u")
        self.assertEqual((r["status"], r["credit"]), ("success", 100))
        with mock.patch.object(self.rw, "_cloud_json",
                               return_value=(200, {"code": 10001, "msg": "已签到"}, "")):
            self.assertEqual(self.rw._checkin("t", "u")["status"], "already_checked")
        with mock.patch.object(self.rw, "_cloud_json", return_value=(401, {"code": 401}, "")):
            self.assertEqual(self.rw._checkin("t", "u")["status"], "_unauthorized")
        with mock.patch.object(self.rw, "_cloud_json",
                               return_value=(200, {"code": 500, "msg": "boom"}, "")):
            r = self.rw._checkin("t", "u")
            self.assertEqual(r["status"], "failed")
            self.assertIn("boom", r["reason"])

    def test_travel_arrived_claims(self):
        calls = []

        def fake(method, host, path, token, uid="", body=None, timeout=15):
            calls.append((method, path, body))
            if path.endswith("/status"):
                return 200, {"code": 0, "data": {"state": "arrived", "arrive_at": 0}}, ""
            return 200, {"code": 0, "data": {"reward_credit": 7, "record_id": 12}}, ""

        with mock.patch.object(self.rw, "_cloud_json", side_effect=fake):
            r = self.rw._travel("t", "u")
        self.assertEqual((r["status"], r["reward_credit"]), ("claimed", 7))
        self.assertEqual(calls[-1][1], self.rw.TRAVEL_CLAIM_PATH)
        self.assertEqual(calls[-1][2], {})

    def test_travel_idle_departs_or_limit(self):
        def fake_depart(method, host, path, token, uid="", body=None, timeout=15):
            if path.endswith("/status"):
                return 200, {"code": 0, "data": {"state": "idle", "daily_limit_reached": False}}, ""
            return 200, {"code": 0, "data": {"record_id": 3, "location": {"name": "咖啡馆"},
                                             "arrive_at": 1798290000000}}, ""

        with mock.patch.object(self.rw, "_cloud_json", side_effect=fake_depart):
            r = self.rw._travel("t", "u")
        self.assertEqual(r["status"], "departed")
        self.assertEqual(r["location"], "咖啡馆")
        self.assertRegex(r["arrive_at_local"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        with mock.patch.object(self.rw, "_cloud_json",
                               return_value=(200, {"code": 0, "data": {
                                   "state": "idle", "daily_limit_reached": True}}, "")):
            self.assertEqual(self.rw._travel("t", "u")["status"], "daily_limit_reached")

    def test_travel_traveling_does_not_depart_again(self):
        with mock.patch.object(self.rw, "_cloud_json",
                               return_value=(200, {"code": 0, "data": {
                                   "state": "traveling", "arrive_at": 1798290000000}}, "")) as m:
            r = self.rw._travel("t", "u")
        self.assertEqual(r["status"], "traveling")
        self.assertEqual(m.call_count, 1, "旅行中只查状态，不重复派遣")

    def test_due_tasks_schedule(self):
        self.assertEqual(self.rw._due_tasks(9, False, False), ([], []))
        self.assertEqual(self.rw._due_tasks(10, False, False),
                         (["checkin", "travel"], ["done_primary"]))
        self.assertEqual(self.rw._due_tasks(300, True, False),
                         (["travel"], ["done_secondary"]))
        # 服务晚启动到白天：补跑签到 + 派猫，只跑一次 travel
        self.assertEqual(self.rw._due_tasks(720, False, False),
                         (["checkin", "travel"], ["done_primary", "done_secondary"]))
        self.assertEqual(self.rw._due_tasks(720, True, True), ([], []))

    def test_run_refreshes_token_once_on_401(self):
        tokens = iter([("old", "u1"), ("new", "u2")])
        calls = []

        def fake_token(force_refresh=False):
            calls.append(force_refresh)
            return next(tokens)

        statuses = iter([{"task": "checkin", "status": "_unauthorized"},
                         {"task": "checkin", "status": "success", "credit": 100}])

        def fake_checkin(token, uid):
            return next(statuses)

        with mock.patch.object(self.rw.auth, "access_token", side_effect=fake_token), \
             mock.patch.object(self.rw.auth, "status_summary",
                               return_value={"nickname": "测试", "uid_tail": "1234"}), \
             mock.patch.object(self.rw, "_checkin", side_effect=fake_checkin), \
             mock.patch.object(self.rw, "_load_state", return_value={}), \
             mock.patch.object(self.rw, "_save_state") as save:
            out = self.rw.run(["checkin"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["checkin"]["status"], "success")
        self.assertEqual(calls, [False, True], "先普通取令牌，401 后再强制续期一次")
        self.assertTrue(save.called)

    def test_status_is_readonly(self):
        with mock.patch.object(self.rw.auth, "read_store", return_value=None), \
             mock.patch.object(self.rw, "_load_state", return_value={}):
            st = self.rw.status()
        self.assertTrue(st["ok"])
        self.assertIn("enabled", st)
        self.assertFalse(st["authenticated"])
        self.assertIn("primary", st["done_today"])


    def test_history_keeps_auto_and_manual_runs(self):
        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "rewards-state.json"
            with mock.patch.object(self.rw, "_state_file", return_value=sf), \
                 mock.patch.object(self.rw, "wb_mode", return_value="internal"), \
                 mock.patch.object(self.rw, "auto_enabled", return_value=True), \
                 mock.patch.object(self.rw.auth, "read_store", return_value={"auth": {"accessToken": "t"}}), \
                 mock.patch.object(self.rw.auth, "access_token", return_value=("t", "u")), \
                 mock.patch.object(self.rw.auth, "status_summary",
                                   return_value={"nickname": "测试", "uid_tail": "1234"}), \
                 mock.patch.object(self.rw, "_checkin",
                                   return_value={"task": "checkin", "status": "success", "credit": 100}), \
                 mock.patch.object(self.rw, "_travel",
                                   return_value={"task": "travel", "status": "arrived"}):
                out = self.rw.run(["checkin", "travel"])
                self.assertEqual(out["trigger"], "manual")
                self.assertTrue(out["ok"])
                self.assertEqual(len(out["history"]), 1)
                self.assertEqual(out["history"][0]["trigger"], "manual")
                # 模拟每天 00:10 的自动任务：记入同一份历史，最新在前
                self.rw.tick(now_ts=time.mktime((2026, 12, 27, 0, 10, 0, 0, 0, -1)))
                st = self.rw.status()
                self.assertEqual(len(st["history"]), 2)
                self.assertEqual(st["history"][0]["trigger"], "auto")
                self.assertEqual(st["history"][1]["trigger"], "manual")
                self.assertEqual(st["last"]["trigger"], "auto")
                for _ in range(self.rw.HISTORY_MAX + 3):
                    self.rw.run(["checkin"])
                self.assertEqual(len(self.rw.status()["history"]), self.rw.HISTORY_MAX)


class LoginPollTests(unittest.TestCase):
    """扫码登录轮询：已登录时点「切换登录」不能把旧登录态误报成登录成功。"""

    def setUp(self):
        from fnmeeting.wb_internal import auth
        self.auth = auth
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "workbuddy-desktop.info"
        p = mock.patch.object(auth.paths, "auth_file", return_value=self.store)
        p.start()
        self.addCleanup(p.stop)
        auth._LOGIN_SESSIONS.clear()
        auth._SELF_REFRESH_SIGS.clear()

    def _write(self, token, uid="10001", nickname="皓"):
        self.store.write_text(json.dumps({
            "auth": {"accessToken": token, "refreshToken": "r-" + token,
                     "expiresAt": int(time.time() * 1000) + 3600_000},
            "account": {"uid": uid, "nickname": nickname},
        }), encoding="utf-8")

    def _start(self):
        with mock.patch.object(self.auth.cli_runtime, "gw_request",
                               return_value={"data": {"authUrl": "https://login.example/x?state=abc"}}):
            return self.auth.login_start()

    def test_switch_login_waits_for_new_token(self):
        self._write("token-old", "10001", "旧账号")
        st = self._start()
        self.assertEqual(st["state"], "abc")
        with mock.patch.object(self.auth, "gateway_account_status",
                               return_value={"authenticated": True,
                                             "account": {"userName": "旧账号"}}):
            r = self.auth.login_poll("abc")
        self.assertEqual((r["ok"], r["done"]), (True, False), "切号未扫码时不能报登录成功")
        self._write("token-new", "20002", "新账号")
        with mock.patch.object(self.auth, "gateway_account_status",
                               return_value={"authenticated": True}):
            r = self.auth.login_poll("abc")
        self.assertTrue(r["ok"] and r["done"])
        self.assertEqual(r["account"]["nickname"], "新账号")

    def test_fresh_login_pending_then_success(self):
        st = self._start()
        with mock.patch.object(self.auth, "gateway_account_status",
                               return_value={"authenticated": False, "loginPending": True}):
            r = self.auth.login_poll(st["state"])
        self.assertEqual((r["ok"], r["done"]), (True, False))
        self._write("token-1", "30003", "扫码账号")
        with mock.patch.object(self.auth, "gateway_account_status",
                               return_value={"authenticated": True}):
            r = self.auth.login_poll(st["state"])
        self.assertTrue(r["ok"] and r["done"])
        self.assertEqual(r["account"]["nickname"], "扫码账号")

    def test_self_refresh_is_not_login_success(self):
        self._write("token-a", "10001", "老账号")
        self._start()
        self._write("token-b", "10001", "老账号")
        self.auth._remember_self_refresh(self.auth._token_sig(self.auth.read_store()))
        with mock.patch.object(self.auth, "gateway_account_status",
                               return_value={"authenticated": True}):
            r = self.auth.login_poll("abc")
        self.assertEqual((r["ok"], r["done"]), (True, False), "自动续期换的令牌不算扫码成功")
        self._write("token-c", "10001", "老账号")
        with mock.patch.object(self.auth, "gateway_account_status",
                               return_value={"authenticated": True}):
            r = self.auth.login_poll("abc")
        self.assertTrue(r["ok"] and r["done"])

    def test_unknown_state_and_failed_fresh_flow(self):
        r = self.auth.login_poll("no-such-state")
        self.assertFalse(r["ok"])
        self.assertTrue(r["done"])
        self.assertIn("登录会话已失效", r["error"])
        st = self._start()
        with mock.patch.object(self.auth, "gateway_account_status",
                               return_value={"authenticated": False, "loginPending": False}):
            r = self.auth.login_poll(st["state"])
        self.assertFalse(r["ok"])
        self.assertIn("失效", r["error"])


class NoticeTests(unittest.TestCase):
    """内置 WorkBuddy 未登录提示（首页 / 参数配置页顶部）：用了内置且没登录才提示。"""

    def setUp(self):
        from fnmeeting.wb_internal import notice
        self.n = notice

    def _run(self, st, rt="workbuddy", off="workbuddy", llm="workbuddy", mode="internal"):
        base = {"cli_present": True, "node": True, "authenticated": False,
                "expired": False, "refreshable": False}
        base.update(st)
        with mock.patch.object(self.n, "wb_mode", return_value=mode), \
             mock.patch.object(self.n, "asr_provider",
                               side_effect=lambda w: rt if w == "rt" else off), \
             mock.patch.object(self.n, "llm_provider", return_value=llm), \
             mock.patch.object(self.n.wb_status, "status", return_value=base):
            return self.n.notice()

    def test_not_logged_in_shows_with_all_features(self):
        r = self._run({})
        self.assertTrue(r["show"])
        self.assertEqual(r["reason"], "not_logged_in")
        self.assertEqual(r["uses"], ["rt", "off", "llm"])
        self.assertEqual(r["labels"], ["实时上屏", "整段识别", "AI 纪要"])
        for x in ("实时上屏", "整段识别", "AI 纪要", "尚未登录"):
            self.assertIn(x, r["message"])

    def test_only_selected_feature_in_message(self):
        r = self._run({}, rt="local", off="tencent", llm="workbuddy")
        self.assertTrue(r["show"])
        self.assertEqual(r["uses"], ["llm"])
        self.assertIn("AI 纪要", r["message"])
        self.assertNotIn("实时上屏", r["message"])

    def test_not_using_builtin_never_shows(self):
        for st in ({}, {"cli_present": False, "node": False}):
            r = self._run(st, rt="local", off="tencent", llm="api")
            self.assertFalse(r["show"])
            self.assertEqual(r["message"], "")
        self.assertFalse(self._run({}, mode="external")["show"])

    def test_logged_in_hides_even_if_expired_but_refreshable(self):
        self.assertFalse(self._run({"authenticated": True})["show"])
        self.assertFalse(self._run({"authenticated": True, "expired": True,
                                    "refreshable": True})["show"])

    def test_expired_not_refreshable_prompts_relogin(self):
        r = self._run({"authenticated": True, "expired": True, "refreshable": False})
        self.assertTrue(r["show"])
        self.assertEqual(r["reason"], "expired")
        self.assertIn("过期", r["message"])

    def test_cli_missing_and_node_missing_reasons(self):
        r = self._run({"cli_present": False})
        self.assertEqual((r["show"], r["reason"]), (True, "cli_missing"))
        self.assertIn("内置 CLI", r["message"])
        self.assertFalse(r["cli_present"])
        r = self._run({"node": False})
        self.assertEqual((r["show"], r["reason"]), (True, "node_missing"))
        self.assertIn("Node.js", r["message"])
        self.assertFalse(r["node"])



class VoiceprintHintTests(unittest.TestCase):
    """声纹库姓名参考：硬规则（同音/错字一律改成名单写法、全文统一、不加括号说明）。"""

    def test_hint_states_hard_rules(self):
        from fnmeeting import voiceprint as vp
        with mock.patch.object(vp, "vp_known_names", return_value=["包忆雯", "刘旖", "陆遥"]):
            out = vp.with_vp_name_hint("SYS", "1002")
        self.assertTrue(out.startswith("SYS"))
        for x in ("【声纹库姓名参考】", "包忆雯", "刘旖", "陆遥", "权威写法",
                  "一律改写", "写法完全一致", "不要保留错别字", "括号注释"):
            self.assertIn(x, out)
        with mock.patch.object(vp, "vp_known_names", return_value=[]):
            self.assertEqual(vp.with_vp_name_hint("SYS", ""), "SYS")

    def test_fix_report_speaker_names_corrects_typo_surname(self):
        """1.20.4：模型把生僻姓氏写错（窦晓浩 → 邓晓浩）时按名单兜底改回。"""
        from fnmeeting import voiceprint as vp
        rep = "# 会议纪要\n- 邓晓浩提到“腾讯网”，邓晓浩表示同意。\n- 由邓晓浩负责。"
        with mock.patch.object(vp, "vp_known_names", return_value=["窦晓浩", "王小明"]):
            out = vp.fix_report_speaker_names(rep, {"0": "窦晓浩"}, "1000")
        self.assertEqual(out, "# 会议纪要\n- 窦晓浩提到“腾讯网”，窦晓浩表示同意。\n- 由窦晓浩负责。")
        # 已正确、占位称呼、差两个字以上、非发言人语境、声纹库已知姓名都不应被误改
        same = "# 纪要\n- 窦晓浩提到腾讯网；说话人1提到；包一文提到；把邓晓浩的简历发我；王小明提到。"
        with mock.patch.object(vp, "vp_known_names",
                               return_value=["窦晓浩", "王小明", "包忆雯"]):
            out2 = vp.fix_report_speaker_names(
                same, {"0": "窦晓浩", "1": "说话人1", "2": "包忆雯"}, "1000")
        self.assertEqual(out2, same)

    def test_known_names_include_more_than_old_120_cap(self):
        from fnmeeting import voiceprint as vp
        fake_rows = [{"name": "人%d" % i, "u": 200 - i} for i in range(130)]
        conn = mock.MagicMock()
        conn.execute.return_value.fetchall.return_value = fake_rows
        cm = mock.MagicMock()
        cm.__enter__.return_value = conn
        cm.__exit__.return_value = False
        with mock.patch.object(vp, "db_connect", return_value=cm):
            names = vp.vp_known_names("1002")
        self.assertEqual(len(names), 130)
        sql, params = conn.execute.call_args[0]
        self.assertIn("LIMIT ?", sql)
        self.assertGreaterEqual(params[-1], 500)


class ResummarizePromptTests(unittest.TestCase):
    """重新生成纪要：带说话人分段的逐字稿要沿用带时间轴提示词，并带上声纹库姓名参考。"""

    RAW = "[0:0.000,0:3.000,spk:0] 大家好，我是张三\n[0:3.000,0:6.000,spk:1] 我是李四，说下进度"
    SM = {"0": "张三", "1": "说话人2"}

    def setUp(self):
        self.calls = []
        p1 = mock.patch("fnmeeting.wb.llm_complete",
                        side_effect=lambda sysp, user, action, **kw: self.calls.append(
                            {"sys": sysp, "user": user, "action": action}) or "# 纪要")
        p2 = mock.patch("fnmeeting.voiceprint.vp_known_names",
                        side_effect=lambda uid, limit=120: ["王小明", "赵六"] if uid else [])
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def test_resummarize_keeps_segment_prompt_and_names(self):
        from fnmeeting import wb
        wb.summarize_by_source(self.RAW, "record", action="重新生成纪要",
                               owner_uid="1002", speaker_map=self.SM)
        c = self.calls[-1]
        self.assertTrue(c["sys"].startswith(wb.SUMMARY_PROMPT), "不能误用纯文本提示词")
        self.assertNotIn("没有逐句时间戳", c["sys"])
        # 声纹库姓名作为纠错参考带进 system prompt
        self.assertIn("【声纹库姓名参考】", c["sys"])
        self.assertIn("王小明", c["sys"])
        self.assertIn("一律改写", c["sys"])
        self.assertIn("括号注释", c["sys"])
        # speaker_map 里的姓名/占位称呼进到逐字稿正文
        self.assertIn("spk:张三", c["user"])
        self.assertIn("spk:说话人2", c["user"])
        self.assertTrue(c["user"].startswith("会议逐字稿："), c["user"][:20])
        self.assertNotIn("纯文本", c["user"])

    def test_plain_transcript_still_uses_plain_prompt(self):
        from fnmeeting import wb
        wb.summarize_transcript("今天讨论上线计划，下周一发布。", {}, owner_uid="")
        c = self.calls[-1]
        self.assertTrue(c["sys"].startswith(wb.PLAIN_TRANSCRIPT_PROMPT))
        self.assertNotIn("【声纹库姓名参考】", c["sys"])
        self.assertIn("纯文本", c["user"])

    def test_already_named_segments_are_detected(self):
        from fnmeeting import wb
        self.assertTrue(wb._has_spk_segments(self.RAW))
        self.assertTrue(wb._has_spk_segments("[0:0.000,0:3.000,spk:张三] 你好"))
        self.assertTrue(wb._has_spk_segments("[0:0.000,0:3.000,spk:说话人1] 你好"))
        self.assertFalse(wb._has_spk_segments("没有分段的纯文本 0:0.000,0:3.000"))
        # 已经替换成姓名的逐字稿再进 summarize_transcript 也不能退回纯文本提示
        wb.summarize_transcript("[0:0.000,0:3.000,spk:张三] 你好", {},
                                action="重新生成纪要", owner_uid="")
        self.assertTrue(self.calls[-1]["sys"].startswith(wb.SUMMARY_PROMPT))

    def test_report_speaker_name_typo_is_fixed_after_summarize(self):
        """1.20.4：模型输出里的生僻姓氏错字在 summarize_transcript 返回前被纠正。"""
        from fnmeeting import wb
        with mock.patch("fnmeeting.voiceprint.vp_known_names",
                        return_value=["窦晓浩", "王小明"]), \
                mock.patch("fnmeeting.wb.llm_complete",
                           return_value="# 会议纪要\n- 邓晓浩提到腾讯网。"):
            out = wb.summarize_transcript(self.RAW, {"0": "窦晓浩"}, owner_uid="1000")
        self.assertIn("窦晓浩提到腾讯网", out)
        self.assertNotIn("邓晓浩", out)

    def test_text_import_source_keeps_text_prompt_with_hint(self):
        from fnmeeting import wb
        wb.summarize_by_source("张三：今天开会讨论上线。", "text", action="文本导入生成纪要",
                               owner_uid="1002")
        c = self.calls[-1]
        self.assertTrue(c["sys"].startswith(wb.TEXT_PROMPT))
        self.assertIn("【声纹库姓名参考】", c["sys"])
        self.assertIn("王小明", c["sys"])


class ConfigUiLayoutTests(unittest.TestCase):
    """参数配置页排序、WorkBuddy 按钮行、安装向导与 manifest 文案检查（纯文本断言）。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "app" / "web" / "admin.html").read_text(encoding="utf-8")
        cls.manifest = (ROOT / "manifest").read_text(encoding="utf-8")
        cls.wizard = (ROOT / "wizard" / "install").read_text(encoding="utf-8")

    def _provider_order(self, cap):
        m = re.search(r'<div class="prov-grid[^"]*" data-cap="%s">(.*?)</div>' % cap,
                      self.html, re.S)
        self.assertIsNotNone(m, cap)
        return re.findall(r'data-p="([^"]+)"', m.group(1))

    def test_provider_card_orders(self):
        self.assertEqual(self._provider_order("rt"), ["workbuddy", "local", "tencent", "qwen"])
        self.assertEqual(self._provider_order("off"), ["workbuddy", "local", "tencent", "qwen"])
        self.assertEqual(self._provider_order("vp"), ["builtin", "local", "tencent"])
        self.assertEqual(self._provider_order("llm"), ["workbuddy", "local", "api"])

    def test_workbuddy_mode_selector_hidden_and_buttons_in_one_row(self):
        self.assertNotIn('data-wbm="external"', self.html, "界面不再提供外部中继选择")
        ids = ['id="checkWbLlm"', 'id="wbIntLogin"', 'id="wbIntLogout"', 'id="checkWbCredits"']
        pos = [self.html.index(x) for x in ids]
        self.assertEqual(pos, sorted(pos), "按钮顺序应为 检测WorkBuddy通道→切换登录→退出登录→查询积分")
        row_start = self.html.rfind('<div class="wb-btn-row"', 0, pos[0])
        self.assertGreater(row_start, 0)
        row_end = self.html.find("</div>", pos[-1])
        row = self.html[row_start:row_end]
        for x in ids:
            self.assertIn(x, row, "四个按钮应在同一行容器内")

    def test_rewards_manual_buttons_and_history_modal(self):
        for x in ('id="wbRewardsRunPrimary"', 'id="wbRewardsRunClaim"', '>签到+派猫<', '>领奖<',
                  'id="rewardsModal"', 'id="rwBody"'):
            self.assertIn(x, self.html)
        js = (ROOT / "app" / "web" / "admin.js").read_text(encoding="utf-8")
        self.assertIn("function renderRewardsHistory", js)
        self.assertIn("api/wb/rewards/run", js)
        self.assertIn("prov === 'workbuddy'", js, "WorkBuddy 参数面板头部应按来源隐藏")
        self.assertNotIn("内置 CLI / 外部中继", js)

    def test_login_notice_banner_on_home_and_config(self):
        for rel in ("index.html", "web.html", "admin.html"):
            h = (ROOT / "app" / "web" / rel).read_text(encoding="utf-8")
            for x in ('id="wbLoginWarn"', 'id="wbLoginWarnText"'):
                self.assertIn(x, h, rel)
        app_js = (ROOT / "app" / "web" / "app.js").read_text(encoding="utf-8")
        admin_js = (ROOT / "app" / "web" / "admin.js").read_text(encoding="utf-8")
        for js in (app_js, admin_js):
            self.assertIn("api/wb/notice", js)
            self.assertIn("function wbNoticeRefresh", js)
        # 提示条在参数配置页顶部（页头之前）
        self.assertLess(self.html.index('id="wbLoginWarn"'), self.html.index('<h1>参数配置</h1>'))
        # WorkBuddy 登录成功 / 退出 / 刷新状态后都要同步提示条
        self.assertGreaterEqual(admin_js.count("wbNoticeRefresh();"), 3)

    def test_install_wizard_asks_no_api_fields(self):
        steps = json.loads(self.wizard)
        fields = [it.get("field") for st in steps for it in st.get("items", []) if it.get("field")]
        self.assertEqual(fields, ["APP_PORT"])
        for key in ("TC_SDKAPPID", "TC_SECRETKEY", "TC_API_SECRETID", "LLM_API_KEY"):
            self.assertNotIn(key, self.wizard)

    def test_manifest_description_and_concise_changelog(self):
        desc = next(line for line in self.manifest.splitlines() if line.startswith("desc="))
        self.assertIn("【AI 会议助手】", desc)
        self.assertIn("【多用户】", desc)
        self.assertIn("【开源项目】", desc)
        self.assertIn("https://github.com/douxiaohao/fn-meeting", desc)
        self.assertNotIn("录音与导入", desc, "旧版长介绍应已替换")
        ver = next(line for line in self.manifest.splitlines() if line.startswith("version="))
        self.assertEqual(ver.strip(), "version=1.23.0")
        cl = next(line for line in self.manifest.splitlines() if line.startswith("changelog="))
        self.assertIn("声纹", cl)
        self.assertIn("乱码", cl)
        self.assertIn("Apple Watch", cl)
        self.assertIn("说话人", cl)
        self.assertIn("外部入口", cl)
        self.assertIn("只能查看", cl)
        self.assertIn("窦晓浩", cl)
        self.assertIn("邓晓浩", cl)
        self.assertIn("逐行", cl)
        self.assertIn("版本记录", cl)
        self.assertIn("回退", cl)
        self.assertIn("来源配置", cl)
        self.assertIn("设备令牌", cl)
        self.assertLess(len(cl), 900, "商店更新说明只保留重点")


class AccountUiLayoutTests(unittest.TestCase):
    """1.19.0 账号管理界面与外部登录页的结构检查。"""

    def setUp(self):
        self.web = ROOT / "app" / "web"
        self.admin_html = (self.web / "admin.html").read_text(encoding="utf-8")
        self.admin_js = (self.web / "admin.js").read_text(encoding="utf-8")
        self.app_js = (self.web / "app.js").read_text(encoding="utf-8")
        self.login_html = (self.web / "login.html").read_text(encoding="utf-8")
        self.login_js = (self.web / "login.js").read_text(encoding="utf-8")

    def test_admin_accounts_tab_markup_and_scripts(self):
        self.assertIn('data-tab="accounts"', self.admin_html)
        self.assertIn('id="tab-accounts"', self.admin_html)
        for x in ('id="agEnabled"', 'id="agPort"', 'id="agBind"', 'id="agHttpsOnly"',
                  'id="agSave"', 'id="agStatus"', 'id="agMsg"', 'id="agCopy"',
                  'id="accAdd"', 'id="accBody"', 'id="accModal"', 'id="accFUser"',
                  'id="accFLink"', 'id="accFCustomUid"', 'id="accPwdModal"',
                  'id="accSessModal"', 'id="accGenPw"'):
            self.assertIn(x, self.admin_html, x)
        self.assertIn("Lucky", self.admin_html)
        self.assertIn("0.0.0.0", self.admin_html)
        for x in ("function loadAccounts", "function renderGateway", "function renderAccounts",
                  "function saveGateway", "function openAccModal", "function accSave",
                  "function openSessModal", "api/admin/auth-gateway", "api/admin/accounts",
                  "X-CSRF-Token", "api/auth/logout", "function fnLogout"):
            self.assertIn(x, self.admin_js, x)
        # 页签仅管理员可见：ALL_TABS 包含 accounts，USER_TABS 不含
        self.assertIn("const ALL_TABS = ['history', 'ai', 'config', 'speakers', 'tmeet', 'accounts', 'logs'];",
                      self.admin_js)
        self.assertNotIn("USER_TABS = ['history', 'ai', 'config', 'speakers', 'tmeet', 'accounts']", self.admin_js)
        self.assertIn("hide(document.querySelector('.tab[data-tab=\"accounts\"]'));", self.admin_js)
        # 1.20.0 设备令牌区块与弹窗
        for x in ('id="tokAdd"', 'id="tokBody"', 'id="tokModal"', 'id="tokFAcc"',
                  'id="tokFName"', 'id="tokFExp"', 'id="tokFSource"', 'id="tokExample"',
                  'id="tokMsg"', 'id="srcCfgBtn"', 'id="srcModal"', 'id="srcRows"',
                  'id="srcAddRow"', 'id="srcSave"', 'id="srcErr"', 'id="iconModal"',
                  'id="iconGrid"', 'id="iconTabs"', 'id="iconSearch"'):
            self.assertIn(x, self.admin_html, x)
        self.assertIn("设备令牌", self.admin_html)
        self.assertNotIn("设备令牌 · Apple Watch 快捷指令", self.admin_html)
        self.assertNotIn("source</code> = <code>watch</code>", self.admin_html)
        self.assertIn("Authorization: Bearer", self.admin_html)
        for x in ("function renderTokens", "function openTokModal", "function tokSave",
                  "api/admin/tokens", "api/admin/tokens/create", "api/admin/tokens/revoke",
                  "function openSourceModal", "function srcSave", "api/admin/sources",
                  "applySourceDict", "ICON_SVGS", "tokFSource", "syncTokNameFromSource",
                  "function openIconPicker", "function renderIconGrid", "function pickIcon",
                  "src-icon-btn", "SRC_PRESET", "系统预设"):
            self.assertIn(x, self.admin_js, x)
        # app.js 同步来源字典：动态筛选下拉框与图标
        for x in ("function applySourceDict", "function loadSourceDict", "api('api/sources')",
                  "ICON_SVGS", "populateSourceFilter", "Apple Watch", "iPhone"):
            self.assertIn(x, self.app_js, x)

    def test_external_login_page_and_logout_buttons(self):
        for x in ('id="loginForm"', 'id="chgForm"', 'id="lgUser"', 'id="lgPass"',
                  'id="chgOld"', 'id="chgNew"', 'id="lgErr"'):
            self.assertIn(x, self.login_html, x)
        self.assertIn('src="login.js"', self.login_html)
        for x in ("api/auth/login", "api/auth/session", "api/auth/password",
                  "X-CSRF-Token", "index.html", "location.replace"):
            self.assertIn(x, self.login_js, x)
        for rel in ("index.html", "web.html", "admin.html"):
            h = (self.web / rel).read_text(encoding="utf-8")
            self.assertTrue('id="logoutBtn"' in h or 'id="hdLogout"' in h, rel)
        self.assertIn("function fnLogout", self.app_js)
        self.assertIn("X-CSRF-Token", self.app_js)
        self.assertIn("must_change_password", self.app_js)
        self.assertIn("EXT_MODE", self.app_js)
        # 外部入口在网关侧返回 404 的认证路由与 api_base 隔离逻辑存在
        dispatch = (ROOT / "app" / "bin" / "fnmeeting" / "api_dispatch.py").read_text(encoding="utf-8")
        self.assertIn('path.startswith("/api/auth/")', dispatch)
        base = (ROOT / "app" / "bin" / "fnmeeting" / "api_base.py").read_text(encoding="utf-8")
        self.assertIn('self._zone() == "external"', base)
        self.assertIn("LOCAL_DEBUG_ADMIN", base)

    def test_topbar_actions_order_and_colors_unified(self):
        """右上角三个操作统一为：用户名 → 管理后台（返回应用）→ 退出登录，三色区分、样式同款。"""
        web = (self.web / "web.html").read_text(encoding="utf-8")
        idx = (self.web / "index.html").read_text(encoding="utf-8")
        adm = self.admin_html
        # 顺序：web.html（用户名 → 管理后台 → 退出登录）、admin.html（用户名 → 返回应用 → 退出登录）
        for h, anchor, who, nav, out in (
            (web, 'class="wtop-right"', 'id="whoami"', 'id="adminLink"', 'id="logoutBtn"'),
            (adm, 'class="atop-right"', 'id="hdUser"', "返回应用", 'id="hdLogout"'),
        ):
            top = h[h.index(anchor):]
            top = top[:top.index("</header>")]
            self.assertLess(top.index(who), top.index(nav), anchor)
            self.assertLess(top.index(nav), top.index(out), anchor)
        # 配色与样式类：用户名 tb-chip（中性蓝灰）、管理后台/返回应用 tb-btn（蓝）、退出登录 tb-btn tb-danger（红）
        self.assertIn('<span class="tb-chip">', web)
        self.assertIn('class="tb-btn hidden" id="adminLink"', web)
        self.assertIn('class="tb-btn tb-danger hidden" id="logoutBtn"', web)
        self.assertIn('<div class="tb-chip">', adm)
        self.assertIn('class="tb-btn" href="./"', adm)
        self.assertIn('class="tb-btn tb-danger hidden" id="hdLogout"', adm)
        # 手机端两枚按钮同款类名
        self.assertIn('class="tb-btn hidden" id="adminLink"', idx)
        self.assertIn('class="tb-btn tb-danger hidden" id="logoutBtn"', idx)
        self.assertNotIn("ghost-btn", web + idx + adm)
        # 桌面首页（app.css）与后台（内联样式）保持同一套定义
        css = (self.web / "app.css").read_text(encoding="utf-8")
        for sel in (".tb-chip", ".tb-btn", ".tb-btn.tb-danger"):
            self.assertIn(sel, css)
            adm_sel = sel.replace(".tb-btn", "header .tb-btn")
            self.assertIn(adm_sel, adm)
        # 后台顶部三个按钮使用同一套色值
        for color in ("#eef3fb", "#e9f1ff", "#fff0f0", "#1f5fe0", "#d13a44"):
            self.assertIn(color, css)
            self.assertIn(color, adm)

    def test_frontend_writes_go_through_api_with_csrf(self):
        """1.19.1 回归：前端所有写请求都必须走统一 api()，才能带上 X-CSRF-Token。

        之前实时转写音频分片（/api/asr/live）和删除会议（DELETE /api/meetings/<id>）
        直接用裸 fetch，外部登录入口（Lucky 反代）下会被 CSRF 守卫拦成 403。
        """
        # app.js 里的 fetch 只允许出现在 api() 内部（取会话令牌补 CSRF + 正式请求）
        self.assertEqual(self.app_js.count("fetch("), 2, "app.js 不应再有绕过 api() 的裸 fetch")
        self.assertIn("async function api(path, opts)", self.app_js)
        self.assertIn("api('api/asr/live?sid=' + encodeURIComponent(rt.sid)", self.app_js)
        self.assertIn("await api(`api/meetings/${encodeURIComponent(id)}`, { method: 'DELETE' })",
                      self.app_js)
        # 外部模式下写操作前自动补取 CSRF 令牌
        self.assertIn("EXT_MODE && !CSRF_TOKEN", self.app_js)
        self.assertIn("api/auth/session", self.app_js)
        # admin.js 同样只允许 api() 内一处 fetch
        self.assertEqual(self.admin_js.count("fetch("), 1, "admin.js 不应有绕过 api() 的裸 fetch")

    def test_transcript_line_playback_controls(self):
        """1.21.0：逐字稿每行带小播放按钮，点击播放该句对应的录音片段，播完自动停。"""
        js = self.app_js
        for x in ("function segPlayBtn", "function playSegLine", "function bindSegPlayback",
                  "function clearSegPlay", 'data-act="seg-play"', "data-start=", "data-end=",
                  "st.segPlay", "if (act === 'seg-play')", "bindSegPlayback();"):
            self.assertIn(x, js, x)
        # 桌面端与手机端逐字稿行都带按钮；手机端音频也要有 id 供逐行播放控制
        self.assertIn('id="detailAudio"', js)
        self.assertGreaterEqual(js.count("segPlayBtn(s, !!m.audio_file)"), 2)
        self.assertIn("audio.currentTime >= sp.end", js)
        self.assertIn("audio.currentTime = Math.max(0, start)", js)
        css = (self.web / "app.css").read_text(encoding="utf-8")
        for sel in (".seg .seg-play", ".seg .seg-play.on", ".seg.playing"):
            self.assertIn(sel, css)

    def test_report_version_history_ui(self):
        """1.22.0：会议纪要版本记录按钮、弹层、对比/回退入口与样式。"""
        js = self.app_js
        for x in ("function rvEnsureMask", "function openReportVersions", "function rvSelect",
                  "function rvRenderPane", "function rvRevert", "function closeReportVersions",
                  "function reportVersionBtn", 'data-act="report-versions"',
                  "if (act === 'report-versions')", "reportVersionBtn(m)",
                  "versions/${v}/revert", "api/meetings/${st.currentId}/versions",
                  "data-rv-revert", "data-rv-mode", "report_source = 'ai_edit'",
                  "report_note"):
            self.assertIn(x, js, x)
        # 桌面端与手机端纪要头部都有「版本记录」按钮
        self.assertGreaterEqual(js.count("reportVersionBtn(m)"), 2)
        # 版本正文对比复用现有行级 diff 渲染
        self.assertIn("diffHtml(d.report, curText)", js)
        self.assertIn("mdRender(d.report)", js)
        css = (self.web / "app.css").read_text(encoding="utf-8")
        for sel in (".rv-mask", ".rv-dialog", ".rv-list", ".rv-item", ".rv-pane",
                    ".rv-revert", ".rv-diff", ".rv-content"):
            self.assertIn(sel, css, sel)
        # 后端：版本记录模块、表、接口路由与三个写入点接入
        rv_mod = (ROOT / "app" / "bin" / "fnmeeting" / "report_versions.py").read_text(
            encoding="utf-8")
        for x in ("def record_report_version", "def list_report_versions",
                  "def get_report_version", "def backfill_report_versions",
                  "def report_version_meta"):
            self.assertIn(x, rv_mod, x)
        db_src = (ROOT / "app" / "bin" / "fnmeeting" / "db.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS report_versions", db_src)
        self.assertIn("backfill_report_versions(conn)", db_src)
        api_src = (ROOT / "app" / "bin" / "fnmeeting" / "api_meeting.py").read_text(
            encoding="utf-8")
        for x in ("def _report_versions", "def _report_version_get",
                  "def _report_version_revert", "record_report_version(meeting_id, report_saved",
                  'record_report_version(meeting_id, report, "resummarize"'):
            self.assertIn(x, api_src, x)
        for mod in ("processing.py", "voiceprint.py", "tmeet.py"):
            src = (ROOT / "app" / "bin" / "fnmeeting" / mod).read_text(encoding="utf-8")
            self.assertIn("record_report_version", src, mod)
        dispatch = (ROOT / "app" / "bin" / "fnmeeting" / "api_dispatch.py").read_text(
            encoding="utf-8")
        self.assertIn("VERSIONS_RE", dispatch)
        self.assertIn("_report_version_revert(", dispatch)

    def test_admin_external_readonly_ui_and_guard(self):
        """1.20.3：参数配置与账号管理仅飞牛 NAS 入口可编辑；外部入口管理员只读。"""
        # 前端：只读提示条元素与文案常量
        self.assertIn('id="accReadonlyNote"', self.admin_html)
        self.assertIn("当前通过外部入口访问", self.admin_html)
        for x in ("CFG_RO_NOTE_NAS", "ACC_RO_NOTE_NAS", "function applyNasViewOnly",
                  "st.canEdit = st.admin && !EXT_MODE", "if (st.admin && st.canEdit) return;",
                  "if (!st.canEdit)"):
            self.assertIn(x, self.admin_js, x)
        # 外部管理员只读：账号操作按钮按 st.canEdit 渲染、写入口函数均有兜底
        self.assertIn("const ops = st.canEdit && t.active", self.admin_js)
        self.assertIn("if (sessions.length && st.canEdit)", self.admin_js)
        self.assertIn("if (!st.canEdit && act !== 'sessions')", self.admin_js)
        self.assertIn("applyNasViewOnly();", self.admin_js)
        # 后端：写路径白名单 + 守卫在 POST 分发前调用 + 审计动作 + 中文标签
        dispatch = (ROOT / "app" / "bin" / "fnmeeting" / "api_dispatch.py").read_text(encoding="utf-8")
        for x in ("NAS_ONLY_WRITE_PATHS", "def _nas_only_guard", '"nas_only"',
                  "nas_write_denied", "if not self._nas_only_guard(path):"):
            self.assertIn(x, dispatch, x)
        for p in ('"/api/config"', '"/api/admin/auth-gateway"', '"/api/admin/accounts/create"',
                  '"/api/admin/accounts/update"', '"/api/admin/accounts/password"',
                  '"/api/admin/accounts/delete"', '"/api/admin/accounts/revoke"',
                  '"/api/admin/accounts/unlock"', '"/api/admin/tokens/create"',
                  '"/api/admin/tokens/revoke"'):
            self.assertIn(p, dispatch, p)
        self.assertIn("nas_write_denied: '外部入口修改被拒'", self.admin_js)
        # 外部入口下管理员仍可读取只读接口（没有把它们加进写路径白名单）
        for p in ('"/api/admin/accounts"', '"/api/admin/tokens"'):
            self.assertNotIn(p, dispatch.split("NAS_ONLY_WRITE_PATHS = frozenset({")[1]
                             .split("})")[0], p)

class WsClientTests(unittest.TestCase):
    """共用 WebSocket 客户端的报错应带上调用方 label，避免把 Qwen 写成内置通道。"""

    def test_connect_error_uses_label(self):
        from fnmeeting.ws_client import WSConn
        with self.assertRaises(RuntimeError) as cm:
            WSConn("ws://127.0.0.1:1", timeout=0.3, label="内置 WorkBuddy 实时识别")
        self.assertIn("内置 WorkBuddy 实时识别", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
