"""会议业务接口：创建、分片、完成、更新、删除、纪要重生成、说话人合并、文本导入。"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import parse_qs

from .aicalls import ai_bind, log_ai_call
from .aiedit import AI_EDIT_PROMPT, guard_ai_edit_instruction, strip_ai_chatter, validate_ai_edit_output
from .cloud import renumber_speakers
from .config import ALLOWED_EXT, CFG, UPLOAD_DIR, norm_source, source_label
from .db import db_connect
from .local_ai import local_asr_model, vp_db_provider
from .media import audio_levels, audio_seconds, is_silent, level_text, merge_parts
from .processing import process_meeting
from .qwen import qwen_model, qwen_rt_logged, qwen_token_cost
from .report_versions import (
    get_report_version,
    list_report_versions,
    normalize_report,
    record_report_version,
    report_version_meta,
)
from .rt import had_rt_session, take_rt_provider
from .textutil import apply_transcript_edits, parse_multipart, parse_transcript_lines
from .voiceprint import (
    auto_identify_speakers,
    enroll_meeting_speakers,
    record_vp_matches,
    regenerate_report_async,
)
from .wb import WB_ASR_MODEL, llm_complete, summarize_by_source


class MeetingMixin:
    """会议业务接口：创建、分片、完成、更新、删除、纪要重生成、说话人合并、文本导入。"""

    def _fetch(self, meeting_id: str):
        with db_connect() as conn:
            return conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()

    def _can_access(self, row, uid: str, admin: bool) -> bool:
        """能否访问这场会议。

        - 未登录（uid 为空或 unknown）：一律不可访问。归属为空的旧记录也只对已登录用户开放，
          否则所有未登录请求会共用同一个「匿名所有者」，彼此可见。
        - 管理员可访问全部；普通用户只能访问自己的会议（含归属为空的旧记录）。
          管理员跨用户访问是既定行为，本次未改动。
        """
        if not uid or uid == "unknown":
            return False
        return admin or row["owner_uid"] in ("", uid)

    def _get_meeting(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        data = dict(row)
        data["source"] = norm_source(data.get("source"))
        data["source_label"] = source_label(data["source"])
        data["segments"] = parse_transcript_lines(row["transcript"])
        data.update(report_version_meta(meeting_id))
        return self._send_json(data)

    def _live_state(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        return self._send_json({
            "id": row["id"],
            "status": row["status"],
            "live_text": row["live_text"] or "",
            "error": row["error"] or "",
            "duration": row["duration"],
        })

    def _delete_meeting(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权删除该会议"}, 403)
        with db_connect() as conn:
            conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
        for p in UPLOAD_DIR.glob(f"{meeting_id}*"):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
        return self._send_json({"ok": True})

    def _ai_edit_report(self, meeting_id: str):
        """会议纪要 AI 编辑（1.16.0）：只接收当前编辑框里的纪要文本 + 一条修改指令，
        只返回改写后的文本，不写库、不改会议其他字段。

        前端拿到结果先展示红删绿增 diff，用户点「应用到文本」再点「保存纪要」才走现有 update 落盘。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)
        if row["status"] in ("pending", "transcribing", "summarizing"):
            return self._send_json(
                {"detail": "正在识别/生成纪要，等它跑完再用 AI 修改"}, 409)
        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        if not isinstance(payload, dict):
            return self._send_json({"detail": "请求体格式不正确"}, 400)
        text = str(payload.get("text") or "").replace("\r\n", "\n")
        ins = str(payload.get("instruction") or "").strip()
        if not text.strip():
            return self._send_json({"detail": "纪要内容为空，没有可修改的文本"}, 400)
        if len(text) > 200_000:
            return self._send_json({"detail": "纪要太长（上限 20 万字），请分段修改"}, 400)
        if len(ins) > 500:
            return self._send_json({"detail": "修改指令太长（最多 500 字）"}, 400)

        g = guard_ai_edit_instruction(ins)
        if not g["ok"]:
            return self._send_json({"ok": False, "stage": "guard",
                                    "kind": g["kind"], "message": g["msg"]})

        user_msg = (
            "<纪要原文>\n" + text + "\n</纪要原文>\n\n"
            "修改指令：" + ins + "\n\n"
            "请只输出修改后的完整纪要正文（Markdown），不要任何解释："
        )
        with ai_bind(meeting_id):
            try:
                raw = llm_complete(AI_EDIT_PROMPT, user_msg, "纪要 AI 编辑",
                                   temperature=0.2, timeout=300,
                                   est_in_chars=len(text) + len(ins))
            except Exception as e:  # noqa: BLE001
                return self._send_json({"ok": False, "stage": "ai",
                                        "message": "AI 修改失败：" + str(e)}, 502)

        st = strip_ai_chatter(raw)
        v = validate_ai_edit_output(text, st["text"])
        if not v["ok"]:
            return self._send_json({"ok": False, "stage": "output", "message": v["msg"]})
        unchanged = st["text"].strip() == text.strip()
        return self._send_json({"ok": True, "text": st["text"],
                                "cleaned": st["cleaned"], "unchanged": unchanged})

    def _update_meeting(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, uname, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        payload: dict = {}
        if "application/json" in ctype:
            payload = json.loads(self._read_body() or b"{}")
        else:
            body = self._read_body()
            fields, _ = parse_multipart(body, ctype) if "multipart" in ctype else ({}, {})
            payload = fields or {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        sets, args = [], []
        for key in ("title", "project", "level"):
            if key in payload and payload[key] is not None:
                val = str(payload[key]).strip()
                if key == "title":
                    val = val or row["title"]
                sets.append(f"{key}=?")
                args.append(val)

        speaker_map = None
        if "speaker_map" in payload and payload["speaker_map"] is not None:
            sm = payload["speaker_map"]
            if isinstance(sm, str):
                try:
                    sm = json.loads(sm)
                except Exception:
                    sm = {}
            clean = {str(k): str(v).strip()[:40] for k, v in (sm or {}).items() if str(v).strip()}
            speaker_map = clean
            sets.append("speaker_map=?")
            args.append(json.dumps(clean, ensure_ascii=False))

        # 1.10.0：人工校对。纪要整篇替换；逐字稿支持两种写法——
        # transcript 直接给全文，或 transcript_edits 只给「第几行改成什么/删掉」，
        # 后者更省流量，也不会因为前端重新拼装而丢时间戳。
        report_saved: str | None = None
        report_source = str(payload.get("report_source") or "manual").strip().lower()
        if report_source not in ("manual", "ai_edit"):
            report_source = "manual"
        report_note = str(payload.get("report_note") or "").strip()[:80]
        if "report" in payload and payload["report"] is not None:
            if row["status"] in ("pending", "transcribing", "summarizing"):
                return self._send_json(
                    {"detail": "正在识别/生成纪要，等它跑完再改，不然会被覆盖"}, 409)
            report_text = str(payload["report"]).replace("\r\n", "\n")
            if len(report_text) > 200_000:
                return self._send_json({"detail": "纪要太长（上限 20 万字），请分批修改"}, 400)
            report_saved = report_text.strip()
            sets.append("report=?")
            args.append(report_saved)
            sets.append("report_edited_at=?")
            args.append(int(time.time()))

        transcript_new: str | None = None
        if "transcript" in payload and payload["transcript"] is not None:
            transcript_new = str(payload["transcript"]).replace("\r\n", "\n")
        elif isinstance(payload.get("transcript_edits"), list):
            transcript_new = apply_transcript_edits(
                row["transcript"] or "", payload.get("transcript_edits") or [])
        if transcript_new is not None:
            if len(transcript_new) > 4_000_000:
                return self._send_json({"detail": "逐字稿太长，无法保存"}, 400)
            if row["status"] in ("pending", "transcribing", "summarizing"):
                return self._send_json(
                    {"detail": "这条记录正在识别/生成纪要，处理完再改逐字稿，否则会被覆盖"}, 409)
            if row["status"] == "recording":
                # 边录边传的分片还在往逐字稿末尾追加，按行号改会错位
                return self._send_json(
                    {"detail": "这段录音还没结束，分片仍在追加；先「结束并生成纪要」再改逐字稿"}, 409)
            sets.append("transcript=?")
            args.append(transcript_new)
            sets.append("transcript_edited_at=?")
            args.append(int(time.time()))

        if not sets:
            return self._send_json({"detail": "没有要修改的字段"}, 400)

        args.append(meeting_id)
        with db_connect() as conn:
            conn.execute(f"UPDATE meetings SET {', '.join(sets)} WHERE id=?", args)

        # 纪要版本记录：人工保存 / AI 编辑应用后保存都生成新版本（正文没变则自动跳过）
        if report_saved is not None:
            record_report_version(meeting_id, report_saved, report_source,
                                  actor_uid=uid, actor_name=uname, note=report_note)

        # 改了说话人名字，纪要里的旧称呼就过期了，稍后重写一遍（先做完声纹注册）
        need_rewrite = False
        if speaker_map is not None and row["status"] == "done":
            try:
                old_map = json.loads(row["speaker_map"] or "{}") or {}
            except Exception:
                old_map = {}
            need_rewrite = old_map != speaker_map and bool((row["transcript"] or "").strip())

        vp_enroll: dict | None = None

        # 1.9.0：入库只认「人工动过」的说话人——新起一个名字（建分组）或从声纹库选（给已有分组加模版）。
        # 前端把每个说话人的来源放进 speaker_enroll：{spk: {name, mode}}，auto 命中的行不传，
        # 所以「都能认出来了」就不会再白占一个云端 ID 名额。
        enroll_req: dict[str, dict] = {}
        raw_enroll = payload.get("speaker_enroll")
        if isinstance(raw_enroll, dict):
            for spk_k, info in raw_enroll.items():
                spk_k = str(spk_k)
                if speaker_map is not None and spk_k not in speaker_map:
                    continue
                if isinstance(info, dict):
                    en_name = str(info.get("name") or speaker_map.get(spk_k) or "").strip()
                    en_mode = str(info.get("mode") or "new").strip().lower()
                else:
                    en_name = str(info or speaker_map.get(spk_k) or "").strip()
                    en_mode = "new"
                if not en_name:
                    continue
                enroll_req[spk_k] = {
                    "name": en_name,
                    # pick = 从声纹库选已有的人，只追加模版；new = 新名字，库里没有才建组
                    "mode": "pick" if en_mode == "pick" else "new",
                }

        # 说话人名字记进本人（登录账号）的声纹库，下次换项目也能直接选。
        # 1.8.0 起同名可以有多份模版，这里只在「这个名字一条都没有」时才补一条占位，
        # 否则每保存一次就会多一行空模版。占位行没有 voiceprint_id，不参与云端比对。
        if speaker_map:
            project = (payload.get("project") or row["project"] or "").strip()
            # 声纹库按「登录账号」存：会议详情下拉列的是操作者自己的声纹库，
            # 入库也必须记到操作者本人名下。此前误用会议归属人 row["owner_uid"]，
            # 管理员代改别人（如家人账号录的）会议时，新模版会落到对方库里，本人看不到。
            owner_uid = uid or row["owner_uid"] or ""
            now = int(time.time())
            with db_connect() as conn:
                for name in speaker_map.values():
                    name = str(name).strip()
                    if not name:
                        continue
                    try:
                        # 行里的 provider 用 vp_db_provider()（本地系统一 'local'），
                        # 与声纹库列表/比对查询保持一致；vp_provider() 在内置模式下是
                        # 'builtin'，会让占位行在「本地声纹库」里不可见、pick 也找不到名字。
                        prov = vp_db_provider()
                        conn.execute(
                            "INSERT INTO voiceprints (owner_uid, name, project, updated_at, provider)"
                            " SELECT ?,?,?,?,? WHERE NOT EXISTS ("
                            "   SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=? AND provider=?)",
                            (owner_uid, name, project, now, prov, owner_uid, name, prov))
                    except Exception:
                        pass
            if enroll_req:
                vp_enroll = self._enroll_voiceprints(
                    meeting_id, owner_uid, project,
                    {k: v["name"] for k, v in enroll_req.items()},
                    {k: v["mode"] for k, v in enroll_req.items()})

        if need_rewrite:
            regenerate_report_async(meeting_id, source="respeaker", actor_uid=uid,
                                    actor_name=uname, note="说话人修改")

        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        if need_rewrite:
            data["rewriting"] = True
        data["vp_enroll"] = vp_enroll
        data.update(report_version_meta(meeting_id))
        return self._send_json(data)

    def _enroll_voiceprints(self, meeting_id: str, owner_uid: str, project: str,
                            speaker_map: dict, modes: dict | None = None) -> dict:
        """把本次人工命名 / 选择的人声注册进本人声纹库。

        1.8.0 起改成同步执行：用户点了保存就想知道这段声音到底有没有进库，
        每人一次注册（切音频 + 一次云端调用，通常 1 秒内），失败也不影响保存本身。
        modes 是每个说话人的入库方式（new / pick），见 enroll_meeting_speakers。
        """
        row = self._fetch(meeting_id)
        if not row:
            return {"ok": 0, "skip": 0, "full": False, "last": ""}
        audio_name = row["audio_file"] or ""
        transcript = row["transcript"] or ""
        if not audio_name or not transcript.strip():
            return {"ok": 0, "skip": 0, "full": False,
                    "last": "这条会议没有录音或逐字稿（文本导入 / 腾讯会议导入没有音频），"
                            "只能记名字，注册不了声纹"}
        audio_path = UPLOAD_DIR / audio_name
        if not audio_path.is_file():
            return {"ok": 0, "skip": 0, "full": False,
                    "last": "这条会议的录音文件不在了（可能被清理），注册不了声纹"}
        return enroll_meeting_speakers(
            meeting_id, audio_path, owner_uid, project, dict(speaker_map), transcript,
            modes or {})

    def _retry_voiceprint(self, meeting_id: str):
        """对已有会议重跑一次声纹检索，方便排查或补标名字。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, uname, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)
        audio_name = row["audio_file"] or ""
        transcript = row["transcript"] or ""
        if not audio_name or not transcript.strip():
            return self._send_json({"detail": "还没有录音或逐字稿，无法识别"}, 400)
        audio_path = UPLOAD_DIR / audio_name
        if not audio_path.is_file():
            return self._send_json({"detail": "录音文件已丢失"}, 400)
        speaker_map: dict = {}
        try:
            speaker_map = json.loads(row["speaker_map"] or "{}") or {}
        except Exception:  # noqa: BLE001
            speaker_map = {}
        found, debug = auto_identify_speakers(meeting_id, audio_path,
                                              row["owner_uid"] or "", transcript)
        before = dict(speaker_map)
        for spk, info in (found or {}).items():
            speaker_map.setdefault(str(spk), info["name"])
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET speaker_map=?, spk_auto=?, vp_debug=? WHERE id=?",
                         (json.dumps(speaker_map, ensure_ascii=False),
                          json.dumps(found or {}, ensure_ascii=False),
                          json.dumps(debug, ensure_ascii=False), meeting_id))
        # 认出新名字后纪要还是旧的「说话人1」，得跟着重写
        rewritten = speaker_map != before and row["status"] == "done"
        if rewritten:
            regenerate_report_async(meeting_id, source="respeaker", actor_uid=uid,
                                    actor_name=uname, note="重新识别声纹")
        # 1.9.0：重识别只补名字和匹配流水，不再顺手加模版——能认出来就说明库里的样本够用。
        # 留痕是给后台「最后会议 / 会议追溯 / 相似度」用的。
        if found:
            record_vp_matches(meeting_id, row["owner_uid"] or "", found)
        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        if rewritten:
            data["rewriting"] = True
        return self._send_json(data)

    def _merge_speakers(self, meeting_id: str):
        """合并说话人（同一个人被分成两个），并重排编号、重写纪要。

        sources 为空时只做编号整理（云端编号不一定从 0 开始）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, uname, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)

        transcript = row["transcript"] or ""
        if not transcript.strip():
            return self._send_json({"detail": "还没有逐字稿，无法合并"}, 400)

        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            payload = {}
        sources = [str(s).strip() for s in (payload.get("sources") or []) if str(s).strip()]
        target = str(payload.get("target") or "").strip()
        if sources:
            if len(set(sources)) < 2:
                return self._send_json({"detail": "至少选两个说话人才能合并"}, 400)
            if not target:
                target = sources[0]
            if target not in sources:
                sources.append(target)

        try:
            old_map = json.loads(row["speaker_map"] or "{}") or {}
        except Exception:
            old_map = {}
        try:
            old_auto = json.loads(row["spk_auto"] or "{}") or {}
        except Exception:
            old_auto = {}

        text = transcript
        merged_map: dict = {}
        merged_auto: dict = {}
        if sources:
            def _swap(m):
                num = m.group(1)
                return "spk:" + (target if num in sources else num)
            text = re.sub(r"spk:(\d+)", _swap, text)
            for k, v in old_map.items():
                nk = target if k in sources else k
                if nk == target and merged_map.get(nk):
                    continue            # 目标已有名字，优先保留
                merged_map[nk] = v
            for k, v in old_auto.items():
                nk = target if k in sources else k
                merged_auto.setdefault(nk, v)
        else:
            merged_map = dict(old_map)
            merged_auto = dict(old_auto)

        # 重排编号：说话人永远从「说话人1」开始连续
        text, remap = renumber_speakers(text, base=0)
        if remap:
            merged_map = {remap.get(k, k): v for k, v in merged_map.items()}
            merged_auto = {remap.get(k, k): v for k, v in merged_auto.items()}

        # vp_debug 里的分数也按同样的映射重排，否则合并后提示会挂到错误的说话人下面
        try:
            vp_debug = json.loads(row["vp_debug"] or "{}") or {}
        except Exception:
            vp_debug = {}
        scores = vp_debug.get("scores")
        if isinstance(scores, dict) and scores:
            new_scores: dict = {}
            for k, v in scores.items():
                nk = target if (sources and k in sources) else k
                new_scores.setdefault(remap.get(nk, nk), v)
            vp_debug["scores"] = new_scores

        with db_connect() as conn:
            conn.execute("UPDATE meetings SET transcript=?, speaker_map=?, spk_auto=?, vp_debug=? "
                         "WHERE id=?",
                         (text, json.dumps(merged_map, ensure_ascii=False),
                          json.dumps(merged_auto, ensure_ascii=False),
                          json.dumps(vp_debug, ensure_ascii=False), meeting_id))
        print(f"[merge] {meeting_id} sources={sources} target={target} "
              f"remap={remap}", flush=True)
        regenerate_report_async(meeting_id, source="respeaker", actor_uid=uid,
                                actor_name=uname, note="合并说话人" if sources else "整理说话人编号")
        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        data["rewriting"] = True
        return self._send_json(data)

    def _resummarize(self, meeting_id: str):
        ident = self._require_login()
        if not ident:
            return None
        uid, uname, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)
        transcript = row["transcript"] or ""
        if not transcript.strip():
            return self._send_json({"detail": "还没有逐字稿，无法重新生成"}, 400)

        sm = {}
        try:
            sm = json.loads(row["speaker_map"] or "{}")
        except Exception:
            sm = {}

        with db_connect() as conn:
            conn.execute("UPDATE meetings SET status='summarizing', error='' WHERE id=?", (meeting_id,))
        # 直接把「原始逐字稿 + 说话人映射」交给 summarize_by_source：
        # 是否带时间轴/说话人分段必须在替换成姓名之前判断，否则会误用纯文本提示词。
        threading.Thread(target=self._do_resummarize,
                         args=(meeting_id, transcript, norm_source(row["source"]),
                               str(row["owner_uid"] or ""), sm, uid, uname), daemon=True).start()
        return self._send_json({"ok": True, "status": "summarizing"})

    @staticmethod
    def _do_resummarize(meeting_id: str, text: str, source: str = "record",
                        owner_uid: str = "", speaker_map: dict | None = None,
                        actor_uid: str = "", actor_name: str = ""):
        with ai_bind(meeting_id):
            try:
                report = summarize_by_source(text, source, action="重新生成纪要",
                                             owner_uid=owner_uid, speaker_map=speaker_map)
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET report=?, report_edited_at=0,"
                                 " status='done' WHERE id=?", (report, meeting_id))
                record_report_version(meeting_id, report, "resummarize",
                                      actor_uid=actor_uid, actor_name=actor_name)
            except Exception as e:  # noqa: BLE001
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                                 (str(e), meeting_id))

    def _init_meeting(self):
        """录音开始前先建记录，用于边录边转写。"""
        ctype = self.headers.get("Content-Type", "")
        fields: dict = {}
        body = self._read_body()
        if "application/json" in ctype:
            try:
                fields = json.loads(body or b"{}")
            except Exception:
                fields = {}
        elif "multipart" in ctype:
            fields, _ = parse_multipart(body, ctype)
        elif body:
            fields = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        ident = self._require_login()
        if not ident:
            return None
        uid, name, _ = ident
        meeting_id = str(uuid.uuid4())
        title = (str(fields.get("title") or "")).strip() or "未命名会议"
        project = (str(fields.get("project") or "")).strip()
        level = (str(fields.get("level") or "")).strip()
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status, "
                "audio_file, owner_uid, owner_name, source) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "recording", "", uid,
                 name, "record"))
        return self._send_json({"id": meeting_id, "status": "recording"})

    def _add_chunk(self, meeting_id: str):
        """录音中上传一段（15 秒）：只落盘 + 算电平，不再调用识别。

        1.11.3 起这里不做 AI 识别了。理由：这段文字以前只用于「边录边看」上屏，
        而录音结束时一定会用合并后的完整音频再识别一遍（`transcribe_file`），
        两轮结果互不复用，等于同一段音频被识别了两次。

        仍然保留的两件事：
          · 分片落盘 —— 这是录音音频的唯一来源，`merge_parts()` 靠它拼整段；
          · 人声检测 —— 纯 ffmpeg 算法（不花钱），麦克风静音/录错设备能当场提示。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._send_json({"detail": "需要 multipart/form-data"}, 400)
        body = self._read_body()
        fields, files = parse_multipart(body, ctype)
        if "file" not in files:
            return self._send_json({"detail": "缺少音频分片"}, 400)

        filename, content = files["file"]
        if not content:
            return self._send_json({"detail": "分片内容为空"}, 400)
        ext = Path(filename or "").suffix.lower() or ".m4a"
        if ext not in ALLOWED_EXT:
            ext = ".m4a"
        seq = int(fields.get("seq") or 0)
        try:
            chunk_sec = float(fields.get("dur") or 0)
        except (TypeError, ValueError):
            chunk_sec = 0
        part_path = UPLOAD_DIR / f"{meeting_id}_part{seq:03d}{ext}"
        part_path.write_bytes(content)

        # 人声检测照旧做：纯算法，用来在录音过程中提示「这一段没人说话」
        lv = audio_levels(part_path)
        silent = is_silent(lv)

        # 时长先按分片累加，录音结束时前端上报的精确值会覆盖它
        if chunk_sec > 0:
            with db_connect() as conn:
                conn.execute("UPDATE meetings SET duration=duration+? WHERE id=?",
                             (int(chunk_sec), meeting_id))
        if silent:
            print(f"[chunk] {meeting_id} seq={seq} 静音 ({level_text(lv)})", flush=True)

        return self._send_json({"seq": seq, "saved": True,
                                "silent": silent, "levels": lv})

    def _finish_meeting(self, meeting_id: str):
        """录音结束：合并分片（或接收完整文件），转入整段识别 + 生成纪要。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        uploaded = None
        if "multipart/form-data" in ctype:
            body = self._read_body()
            fields, files = parse_multipart(body, ctype)
            if "file" in files:
                filename, content = files["file"]
                if content:
                    ext = Path(filename or "").suffix.lower() or ".m4a"
                    if ext not in ALLOWED_EXT:
                        ext = ".m4a"
                    uploaded = UPLOAD_DIR / f"{meeting_id}{ext}"
                    uploaded.write_bytes(content)
            d = str(fields.get("duration") or "").strip()
            if d.isdigit():
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET duration=? WHERE id=?", (int(d), meeting_id))

        if uploaded is None:
            uploaded = merge_parts(meeting_id)

        # 语音导入的记录本来就有整段音频；识别失败后重试时不用再传一遍
        if uploaded is None and (row["audio_file"] or "").strip():
            existing = UPLOAD_DIR / os.path.basename(row["audio_file"])
            if existing.is_file() and existing.stat().st_size > 0:
                uploaded = existing

        if uploaded is None or not uploaded.exists() or uploaded.stat().st_size == 0:
            with db_connect() as conn:
                conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                             ("没有收到任何音频数据", meeting_id))
            return self._send_json({"detail": "没有收到任何音频数据", "status": "failed"}, 400)

        # 1.16.1：会议时长以合并后音频的真实时长为准。浏览器用 setInterval 计时，
        # 后台标签页会被节流（实测 8 分 56 秒的录音只记成 4 分 44 秒）；
        # 探不到时长（ffmpeg 不可用等）时退回前端上报的值。
        probed = audio_seconds(uploaded)
        if probed > 0:
            with db_connect() as conn:
                conn.execute("UPDATE meetings SET duration=? WHERE id=?",
                             (int(probed + 0.5), meeting_id))
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET audio_file=?, status='pending', error='' WHERE id=?",
                         (uploaded.name, meeting_id))
        # 边录边转写用的是实时识别，和下面的整段识别是两笔开销，按会议时长单独计量一次。
        # 判据是「这场会签发过实时票据」：没有会话就没有这笔费用。
        cur = self._fetch(meeting_id)
        live_sec = int((cur["duration"] if cur else 0) or 0)
        if live_sec > 0 and had_rt_session(meeting_id):
            rtp = take_rt_provider(meeting_id)
            if rtp == "local":
                # 本地模型不产生腾讯云费用，但时长还是要记，方便和整段识别对账
                log_ai_call("asr", "实时识别", provider="local",
                            model=local_asr_model(), meeting_id=meeting_id,
                            amount=live_sec, unit="sec", cost=0.0,
                            detail="本地识别，不计费（按会议时长记）")
            elif rtp == "workbuddy":
                log_ai_call("asr", "实时识别", provider="workbuddy",
                            model=WB_ASR_MODEL, meeting_id=meeting_id,
                            amount=live_sec, unit="sec", cost=0.0,
                            detail="WorkBuddy 云端实时识别，不计费（按会议时长记）")
            elif rtp == "qwen":
                # Qwen 实时识别在会话结束时按真实 token 记过账了；只有会话异常中断、
                # 没走到 /end 时才在这里按音频时长粗估一次，避免漏记
                if not qwen_rt_logged(meeting_id):
                    in_t = int(live_sec * 20)
                    out_t = int(live_sec * 5)
                    log_ai_call("asr", "实时识别", provider="qwen",
                                model=qwen_model("rt"), meeting_id=meeting_id,
                                amount=in_t + out_t, unit="token",
                                in_tokens=in_t, out_tokens=out_t,
                                cost=qwen_token_cost("rt", in_t, out_t),
                                detail="会话未正常结束，按音频时长估算 token")
            else:
                log_ai_call("asr", "实时识别", provider="tencent",
                            model=str(CFG.get("TC_RT_ENGINE") or "bigmodel"),
                            meeting_id=meeting_id, amount=live_sec, unit="sec",
                            detail="按会议时长计（边录边转写）")
        threading.Thread(target=process_meeting, args=(meeting_id, uploaded), daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "pending"})

    def _create_meeting(self):
        # 先验身份再读请求体：未登录的请求不应占用上传内容的内存与解析开销
        ident = self._require_login()
        if not ident:
            return None
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._send_text("需要 multipart/form-data", 400)
        body = self._read_body()
        fields, files = parse_multipart(body, ctype)
        if "file" not in files:
            return self._send_json({"detail": "缺少音频文件"}, 400)

        filename, content = files["file"]
        ext = Path(filename or "").suffix.lower() or ".m4a"
        if ext not in ALLOWED_EXT:
            return self._send_json({"detail": f"不支持的格式: {ext}"}, 400)
        if not content:
            return self._send_json({"detail": "音频内容为空"}, 400)

        uid, name, _ = ident
        meeting_id = str(uuid.uuid4())
        audio_path = UPLOAD_DIR / f"{meeting_id}{ext}"
        audio_path.write_bytes(content)

        title = (fields.get("title") or "").strip() or Path(filename or "").stem.strip() \
            or "未命名会议"
        project = (fields.get("project") or "").strip()
        level = (fields.get("level") or "").strip()
        raw_source = (fields.get("source") or "").strip()
        if not raw_source:
            # 设备令牌上传未带 source 时，沿用令牌上配置的来源
            bctx = self._bearer_ctx()
            raw_source = str((bctx or {}).get("source") or "")
        source = norm_source(raw_source or "audio")
        origin = (fields.get("origin") or "").strip()[:40]
        duration = fields.get("duration") or "0"
        dur = int(duration) if str(duration).isdigit() else 0
        if dur <= 0:
            # 语音导入拿不到浏览器计时，用 ffmpeg 读一次真实时长，列表里的时长才不是 0
            dur = int(audio_seconds(audio_path) + 0.5)

        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status, "
                "audio_file, owner_uid, owner_name, duration, source, source_ref)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "pending",
                 audio_path.name, uid, name, dur, source, origin),
            )
        threading.Thread(target=process_meeting, args=(meeting_id, audio_path),
                         daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "pending"})

    def _import_text(self):
        """文本导入：别处来的会议原文，跳过识别，直接让 AI 整理成纪要。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, name, _ = ident
        ctype = self.headers.get("Content-Type", "")
        body = self._read_body()
        payload: dict = {}
        if "application/json" in ctype:
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        elif "multipart" in ctype:
            payload, _ = parse_multipart(body, ctype)
        elif body:
            payload = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}
        if not isinstance(payload, dict):
            return self._send_json({"detail": "请求体格式不正确"}, 400)

        text = str(payload.get("text") or "").strip()
        if len(text) < 20:
            return self._send_json({"detail": "文本太短，至少 20 个字才能整理成纪要"}, 400)
        if len(text) > 200000:
            return self._send_json({"detail": "文本太长（超过 20 万字符），请分段导入"}, 400)

        meeting_id = str(uuid.uuid4())
        title = str(payload.get("title") or "").strip()[:120] or "导入的会议记录"
        project = str(payload.get("project") or "").strip()
        level = str(payload.get("level") or "").strip()
        source = norm_source(payload.get("source") or "text")
        origin = str(payload.get("origin") or "").strip()[:40]

        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status,"
                " audio_file, transcript, report, error,"
                " owner_uid, owner_name, source, source_ref)"
                " VALUES (?,?,?,?,?,?,'',?,'','',?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "summarizing",
                 text, uid, name, source, origin))
        threading.Thread(target=self._do_import_text, args=(meeting_id, text, source, uid, name),
                         daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "summarizing"})

    @staticmethod
    def _do_import_text(meeting_id: str, text: str, source: str, owner_uid: str = "",
                        actor_name: str = ""):
        with ai_bind(meeting_id):
            try:
                report = summarize_by_source(text, source, action="文本导入生成纪要",
                                             owner_uid=owner_uid)
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET report=?, report_edited_at=0,"
                                 " status='done', error='' WHERE id=?",
                                 (report, meeting_id))
                record_report_version(meeting_id, report, "initial",
                                      actor_uid=owner_uid, actor_name=actor_name)
            except Exception as e:  # noqa: BLE001
                print(f"[import_text] {meeting_id} failed: {e}", flush=True)
                traceback.print_exc()
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                                 (str(e), meeting_id))

    # ---------- 纪要版本记录（1.21.0） ----------

    def _report_versions(self, meeting_id: str):
        """纪要版本列表（不含正文，按版本号倒序）：查看变更记录与回退入口。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        items = list_report_versions(meeting_id)
        return self._send_json({
            "items": items,
            "current_version": items[0]["version"] if items else 0,
            "current_report": row["report"] or "",
        })

    def _report_version_get(self, meeting_id: str, version: int):
        """单个历史版本的正文与元信息（用于预览、与当前版本对比）。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        v = get_report_version(meeting_id, version)
        if not v:
            return self._send_json({"detail": "版本不存在"}, 404)
        # 当前版本以库里最新正文为准，避免前端缓存过期导致对比基准不对
        cur = normalize_report(row["report"] or "")
        v["current"] = bool(cur) and normalize_report(v["report"]) == cur
        return self._send_json(v)

    def _report_version_revert(self, meeting_id: str, version: int):
        """回退纪要：把指定版本的正文写回当前纪要，并追加一个新版本（回退本身也可再回退）。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, uname, admin = ident
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)
        if row["status"] in ("pending", "transcribing", "summarizing"):
            return self._send_json(
                {"detail": "正在识别/生成纪要，等它跑完再回退，不然会被覆盖"}, 409)
        v = get_report_version(meeting_id, version)
        if not v:
            return self._send_json({"detail": "版本不存在"}, 404)
        target = normalize_report(v["report"])
        if not target:
            return self._send_json({"detail": "该版本内容为空，无法回退"}, 400)
        if normalize_report(row["report"] or "") == target:
            return self._send_json(
                {"detail": f"当前纪要已经是 v{version} 的内容，无需回退"}, 400)
        now = int(time.time())
        # 这一版正文是否属于「人工改过」决定了回退后的「已人工修改」标签
        edited_at = now if v.get("edited") else 0
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET report=?, report_edited_at=? WHERE id=?",
                         (target, edited_at, meeting_id))
        new_v = record_report_version(meeting_id, target, "revert",
                                      actor_uid=uid, actor_name=uname,
                                      note=f"回退到 v{version}")
        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        data.update(report_version_meta(meeting_id))
        data["reverted_to"] = int(version)
        data["version_created"] = new_v
        return self._send_json(data)
