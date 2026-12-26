"""管理后台接口：概览、会议/声纹/AI 调用统计、日志、声纹增删。"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

from .aicalls import ai_price
from .api_base import MIME
from .config import DATA_DIR, UPLOAD_DIR, VERSION, WEBROOT, norm_source, source_label
from .db import db_connect
from .local_ai import (
    local_asr_base,
    local_sv_health,
    local_sv_post,
    vp_db_provider,
    vp_local_model,
    vp_provider,
)
from .tc_sign import _api_creds, tc_api
from .textutil import parse_log_line
from .users import _known_user_names, _valid_user_name
from .voiceprint import migrate_voiceprint_owners, speaker_usage, template_last_meetings, voiceprint_delete, vp_health


class AdminMixin:
    """管理后台接口：概览、会议/声纹/AI 调用统计、日志、声纹增删。"""

    def _list_meetings(self, query: dict):
        ident = self._require_login()
        if not ident:
            return None
        uid = ident[0]
        sql = ("SELECT id, title, project, level, created_at, status, owner_name, duration,"
               " source, source_ref FROM meetings")
        conds, args = [], []
        # 应用首页一律只列本人记录（含早期无归属记录），管理员看全部请走工作台「历史记录」
        conds.append("(owner_uid=? OR owner_uid='')")
        args.append(uid)
        if query.get("project"):
            conds.append("project=?")
            args.append(query["project"][0])
        if query.get("level"):
            conds.append("level=?")
            args.append(query["level"][0])
        if query.get("source"):
            conds.append("source=?")
            args.append(query["source"][0])
        if query.get("q"):
            conds.append("(title LIKE ? OR transcript LIKE ?)")
            kw = f"%{query['q'][0]}%"
            args.extend([kw, kw])
        # 时间段（精确到分钟）：前端按浏览器本地时区换算成时间戳传上来，服务端只做数值比较
        def ts_arg(key: str):
            raw = str((query.get(key) or [""])[0] or "").strip()
            if not raw:
                return None
            try:
                v = int(float(raw))
            except ValueError:
                return None
            return v if v > 0 else None

        ts_from = ts_arg("ts_from")
        ts_to = ts_arg("ts_to")
        if ts_from is not None and ts_to is not None and ts_from > ts_to:
            ts_from, ts_to = ts_to, ts_from
        if ts_from is not None:
            conds.append("created_at>=?")
            args.append(ts_from)
        if ts_to is not None:
            conds.append("created_at<=?")
            args.append(ts_to)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY created_at DESC LIMIT 500"
        with db_connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["source"] = norm_source(d.get("source"))
            d["source_label"] = source_label(d["source"])
            items.append(d)
        return self._send_json(items)

    def _list_speakers(self, query: dict):
        """主界面「说话人姓名」的候选：当前登录账号自己的声纹库（同名只出一条）。

        只列当前声纹来源（腾讯/本地）的库：切到本地后，腾讯库里的名字在本地库
        并不存在，列出来选了会注册失败。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, _ = ident
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT name, MAX(updated_at) AS upd, COUNT(*) AS n FROM voiceprints"
                " WHERE owner_uid=? AND provider=? GROUP BY name ORDER BY upd DESC LIMIT 50",
                (uid or "", vp_db_provider())).fetchall()
        return self._send_json([r["name"] for r in rows])

    def _list_speaker_groups(self, query: dict):
        """本人声纹库的分组（姓名 + 模版数），给会议详情里「从声纹库选择」下拉用。

        templates 只数真正有 voiceprint_id 的模版行：只有姓名的预设行（preset=1）
        和自动占位行不算模版，否则预设姓名会被误标成「1 个模版」。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, _ = ident
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT name, SUM(CASE WHEN voiceprint_id<>'' THEN 1 ELSE 0 END) AS templates,"
                " SUM(CASE WHEN preset=1 THEN 1 ELSE 0 END) AS presets,"
                " MAX(updated_at) AS updated_at FROM voiceprints"
                " WHERE owner_uid=? AND provider=?"
                " GROUP BY name ORDER BY updated_at DESC LIMIT 200",
                (uid or "", vp_db_provider())).fetchall()
        return self._send_json([dict(r) for r in rows])

    def _serve_admin_page(self):
        target = WEBROOT / "admin.html"
        if not target.is_file():
            return self._send_text("管理页面未安装", 404)
        self._file_response(target, MIME[".html"])

    def _admin_overview(self):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        now = int(time.time())
        # 历史记录页与首页口径一致：所有角色（含管理员）都只统计本人的记录
        mw = " WHERE (owner_uid=? OR owner_uid='')"
        ma = [uid]
        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM meetings" + mw, ma).fetchone()["c"]
            by_status = {r["status"]: r["c"] for r in conn.execute(
                "SELECT status, COUNT(*) c FROM meetings" + mw + " GROUP BY status", ma)}
            duration = int((conn.execute(
                "SELECT COALESCE(SUM(duration),0) d FROM meetings" + mw, ma).fetchone()["d"]) or 0)
            owners = [dict(r) for r in conn.execute(
                "SELECT owner_uid, owner_name, COUNT(*) c, COALESCE(SUM(duration),0) d "
                "FROM meetings" + mw + " GROUP BY owner_uid ORDER BY c DESC LIMIT 30", ma)]
            projects = [dict(r) for r in conn.execute(
                "SELECT project, COUNT(*) c FROM meetings"
                + (mw + " AND project<>''" if mw else " WHERE project<>''")
                + " GROUP BY project ORDER BY c DESC LIMIT 30", ma)]
            daily = [dict(r) for r in conn.execute(
                "SELECT date(created_at,'unixepoch','localtime') d, COUNT(*) c FROM meetings"
                " WHERE created_at >= ? AND (owner_uid=? OR owner_uid='')"
                " GROUP BY d ORDER BY d", [now - 29 * 86400, uid])]
            by_source = {}
            for r in conn.execute(
                    "SELECT source, COUNT(*) c FROM meetings" + mw + " GROUP BY source", ma):
                by_source[norm_source(r["source"])] = r["c"]
            # 多模版后要区分「多少条声纹模版」和「多少个人」
            vp_enrolled = conn.execute(
                "SELECT COUNT(*) c FROM voiceprints WHERE enrolled_at>0 AND owner_uid=?",
                (uid,)).fetchone()["c"]
            spk_names = conn.execute(
                "SELECT COUNT(DISTINCT name) c FROM voiceprints WHERE owner_uid=?",
                (uid,)).fetchone()["c"]
        files, media_bytes, db_bytes = 0, 0, 0
        # 只统计自己会议关联的录音文件；库体积是全局信息，不下发
        with db_connect() as conn:
            arows = conn.execute(
                "SELECT audio_file FROM meetings"
                " WHERE audio_file<>'' AND (owner_uid=? OR owner_uid='')", (uid,)).fetchall()
        for r in arows:
            try:
                fp = UPLOAD_DIR / r["audio_file"]
                if fp.is_file():
                    files += 1
                    media_bytes += fp.stat().st_size
            except OSError:
                pass
        return self._send_json({
            "total": total,
            "by_status": by_status,
            "duration": duration,
            "owners": owners,
            "projects": projects,
            "by_source": by_source,
            "daily": daily,
            "voiceprints": vp_enrolled,
            "speaker_names": spk_names,
            "files": files,
            "media_bytes": media_bytes,
            "db_bytes": db_bytes,
            "admin": admin,
            "version": VERSION,
            "now": now,
        })

    def _admin_meetings(self, query: dict):
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident

        def one(key: str, default: str = "") -> str:
            return str((query.get(key) or [default])[0] or "").strip()

        conds, args = [], []
        # 所有角色（含管理员）都只看自己的会议；无归属的历史记录与首页口径一致，也可查看
        conds.append("(owner_uid=? OR owner_uid='')")
        args.append(uid)
        kw_raw = one("q")
        if kw_raw:
            kw = f"%{kw_raw}%"
            conds.append("(title LIKE ? OR project LIKE ? OR owner_name LIKE ? "
                         "OR transcript LIKE ? OR report LIKE ?)")
            args += [kw] * 5
        for key in ("project", "level", "status", "source"):
            val = one(key)
            if val:
                conds.append(f"{key}=?")
                args.append(val)
        d1, d2 = one("from"), one("to")
        if d1:
            conds.append("date(created_at,'unixepoch','localtime') >= ?")
            args.append(d1)
        if d2:
            conds.append("date(created_at,'unixepoch','localtime') <= ?")
            args.append(d2)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""

        try:
            page = max(1, int(one("page", "1") or 1))
        except ValueError:
            page = 1
        try:
            size = int(one("size", "20") or 20)
        except ValueError:
            size = 20
        size = min(200, max(5, size))

        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM meetings" + where, args).fetchone()["c"]
            rows = conn.execute(
                "SELECT id, title, project, level, created_at, status, owner_uid, owner_name,"
                " duration, audio_file, source, length(transcript) tlen, length(report) rlen"
                " FROM meetings" + where + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
                args + [size, (page - 1) * size]).fetchall()

        items = []
        for r in rows:
            item = dict(r)
            name = item.get("audio_file") or ""
            size_bytes = 0
            if name:
                try:
                    fp = UPLOAD_DIR / name
                    if fp.is_file():
                        size_bytes = fp.stat().st_size
                except OSError:
                    size_bytes = 0
            item["bytes"] = size_bytes
            item["source"] = norm_source(item.get("source"))
            item["source_label"] = source_label(item["source"])
            items.append(item)
        return self._send_json({
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "items": items,
        })

    def _admin_speakers(self, query: dict):
        """声纹库：按「来源 + 账号 + 姓名」分组，一个人可以有多份模版。

        返回 {items:[组...], owners:[...], provider:当前生效来源}，每个组带 provider
        和模版明细；前端按 provider 分成「腾讯云声纹库 / 本地声纹库」两块展示。
        「引用次数」按会议说话人里出现过这个名字统计（自动命中与人工命名都算）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        # 所有角色（含管理员）只看自己名下的声纹库
        scope_sql, scope_args = " WHERE owner_uid=?", [uid]
        with db_connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT id, owner_uid, name, project, group_id, voiceprint_id, provider,"
                " meeting_id, seconds, enrolled_at, updated_at, preset FROM voiceprints"
                + scope_sql +
                " ORDER BY provider, owner_uid, name, enrolled_at DESC, id DESC LIMIT 2000",
                scope_args).fetchall()]
            owner_names = _known_user_names()

        usage = speaker_usage()
        # 每份模版最后一次被自动命中的会议 + 当时相似度（1.9.0 起才有流水）
        tlast = template_last_meetings()
        groups: dict[tuple, dict] = {}
        for r in rows:
            prov = str(r.get("provider") or "tencent")
            key = (prov, r["owner_uid"] or "", r["name"])
            u = usage.get((key[1], key[2])) or {}
            g = groups.get(key)
            if g is None:
                g = groups[key] = {
                    "provider": prov,
                    "owner_uid": key[1], "owner_name": owner_names.get(key[1], ""),
                    "name": r["name"], "templates": 0, "uses": int(u.get("meetings") or 0),
                    "project": "", "enrolled_project": "",
                    "updated_at": 0, "enrolled_at": 0, "last_used_at": int(u.get("last_at") or 0),
                    "legacy": False, "preset": False, "items": [],
                }
            if r["voiceprint_id"]:
                g["templates"] += 1
            if r.get("preset"):
                g["preset"] = True
            g["enrolled_at"] = max(g["enrolled_at"], r["updated_at"] or 0)
            # 注册时记的项目只用来兜底：真正要展示的是「最近一次拿他开会」的项目
            if not g["enrolled_project"] and (r["project"] or ""):
                g["enrolled_project"] = r["project"]
            if str(r["group_id"] or "").startswith("g_"):
                g["legacy"] = True
            vpid = str(r["voiceprint_id"] or "")
            g["items"].append({
                "id": r["id"], "voiceprint_id": vpid, "provider": prov,
                "project": r["project"], "meeting_id": r["meeting_id"],
                "seconds": r["seconds"], "group_id": r["group_id"],
                "enrolled_at": r["enrolled_at"], "updated_at": r["updated_at"],
                "preset": bool(r.get("preset")),
                # 这份模版最近一次被哪场会命中、当时多少分（没被用过就是 null）
                "last_meeting": tlast.get(vpid) if vpid else None,
            })

        for g in groups.values():
            u = usage.get((g["owner_uid"], g["name"])) or {}
            # 最后项目 = 最近一次在会议里用到他时，那场会所属的项目（没填就是「未分类」）
            g["project"] = (str(u.get("last_project") or "").strip()
                            or g["enrolled_project"] or "")
            # 更新时间 = 最后使用时间与模版注册时间取较晚的，并分开回传，前端可解释
            g["updated_at"] = max(g["enrolled_at"], g["last_used_at"])
            # 最后会议 = 最近一次在会议里用到他的那一场（点标题可看详情）
            mid = str(u.get("last_meeting_id") or "")
            g["last_meeting"] = ({"id": mid, "title": str(u.get("last_title") or ""),
                                  "ts": int(u.get("last_at") or 0)}
                                 if mid else None)

        items = list(groups.values())
        items.sort(key=lambda g: g["updated_at"], reverse=True)
        owners = sorted({(g["owner_uid"], g["owner_name"]) for g in items},
                        key=lambda x: x[1] or x[0])
        return self._send_json({
            "items": items,
            "owners": [{"uid": u, "name": n or "未知用户"} for u, n in owners],
            "provider": vp_db_provider(),
        })

    def _admin_speaker_trace(self, query: dict):
        """会议追溯：某个姓名 / 某份模版在哪些会议里被用到过，按会议时间倒序。

        - 按姓名（组）：扫该账号所有会议的 speaker_map，口径与「引用次数」一致；
          相似度取这场会里这个人自动命中的最高分，手动命名的那场没有分数（回 0，前端显示「—」）。
        - 按模版（vp_id）：直接查 vp_matches 的 voiceprint_id，精确到「这一份模版」用过哪些会议。
        普通用户只能追溯自己声纹库里的姓名/模版，且只返回自己的会议。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        owner = str((query.get("owner_uid") or [""])[0] or "").strip()
        name = str((query.get("name") or [""])[0] or "").strip()
        vp_id = str((query.get("vp_id") or [""])[0] or "").strip()
        # 所有角色（含管理员）只能追溯自己声纹库里的姓名/模版，且只返回自己的会议
        owner = uid
        if not name and not vp_id:
            return self._send_json({"detail": "缺少 name 或 vp_id"}, 400)

        def pack(r, score: float, matched_at: int = 0) -> dict:
            return {
                "id": str(r["id"] or ""),
                "title": str(r["title"] or ""),
                "project": str(r["project"] or ""),
                "level": str(r["level"] or ""),
                "created_at": int(r["created_at"] or 0),
                "duration": int(r["duration"] or 0),
                "audio_file": str(r["audio_file"] or ""),
                "source": str(r["source"] or ""),
                "status": str(r["status"] or ""),
                "owner_uid": str(r["owner_uid"] or ""),
                "owner_name": str(r["owner_name"] or ""),
                "score": round(float(score or 0), 1),
                "matched_at": int(matched_at or 0),
            }

        items: list[dict] = []
        with db_connect() as conn:
            if vp_id:
                own = conn.execute(
                    "SELECT 1 FROM voiceprints WHERE owner_uid=? AND voiceprint_id=?"
                    " LIMIT 1", (uid, vp_id)).fetchone()
                if not own:
                    return self._send_json({"detail": "无权查看该声纹"}, 403)
                extra = " AND (m.owner_uid=? OR m.owner_uid='')"
                xargs = [vp_id, uid]
                rows = conn.execute(
                    "SELECT m.id, m.title, m.project, m.level, m.created_at, m.duration,"
                    " m.audio_file, m.source, m.status, m.owner_uid, m.owner_name,"
                    " MAX(vm.score) AS score, MAX(vm.ts) AS ts"
                    " FROM vp_matches vm JOIN meetings m ON m.id=vm.meeting_id"
                    " WHERE vm.voiceprint_id=?" + extra + " GROUP BY vm.meeting_id"
                    " ORDER BY m.created_at DESC LIMIT 500", xargs).fetchall()
                items = [pack(r, r["score"], r["ts"]) for r in rows]
            else:
                scores: dict[str, float] = {}
                for r in conn.execute(
                        "SELECT meeting_id, MAX(score) s FROM vp_matches"
                        " WHERE owner_uid=? AND name=? GROUP BY meeting_id", (owner, name)):
                    scores[str(r["meeting_id"] or "")] = float(r["s"] or 0)
                rows = conn.execute(
                    "SELECT id, title, project, level, created_at, duration, audio_file,"
                    " source, status, owner_uid, owner_name, speaker_map, spk_auto"
                    " FROM meetings WHERE owner_uid=? ORDER BY created_at DESC LIMIT 3000",
                    (owner,)).fetchall()
                for r in rows:
                    try:
                        smap = json.loads(r["speaker_map"] or "{}") or {}
                    except Exception:  # noqa: BLE001
                        continue
                    names = {str(v).strip() for v in smap.values() if str(v).strip()}
                    if name not in names:
                        continue
                    score = scores.get(str(r["id"] or ""), 0)
                    if not score:
                        # 1.9.0 之前没有 vp_matches 流水，退回会议自带的 spk_auto（也记了分数）
                        try:
                            auto = json.loads(r["spk_auto"] or "{}") or {}
                        except Exception:  # noqa: BLE001
                            auto = {}
                        for info in auto.values():
                            if str((info or {}).get("name") or "").strip() == name:
                                score = float((info or {}).get("score") or 0)
                                break
                    items.append(pack(r, score))

        return self._send_json({
            "items": items,
            "name": name,
            "vp_id": vp_id,
            "owner_uid": owner,
        })

    def _admin_vp_probe(self):
        """管理员自检：声纹库是否可读、比对接口是否已开通（同时刷新缓存状态）。

        可带 ?provider=local|tencent 强制探某一侧：配置页里选了本地但还没保存时，
        点「检测本地声纹服务」也要能探到本地，而不是按旧配置去探腾讯。
        """
        if not self._require_admin():
            return
        _, q = self._current_path()
        prov = str((q.get("provider") or [""])[0] or "").strip().lower() or vp_provider()
        if prov in ("local", "builtin"):
            model = vp_local_model(prov)
            out = {"ok": False, "local": True, "builtin": prov == "builtin", "model": model,
                   "url": ("内置模型（随应用打包）" if prov == "builtin" else local_asr_base()),
                   "templates": 0, "people": 0, "ms": 0, "dim": 0, "error": ""}
            h = local_sv_health(force=True, provider=prov)
            if not h.get("ok"):
                out["error"] = h.get("error") or "本地声纹服务不可用"
                return self._send_json(out)
            with db_connect() as conn:
                out["templates"] = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints WHERE provider='local'"
                    " AND voiceprint_id<>''").fetchone()["c"]
                out["people"] = conn.execute(
                    "SELECT COUNT(DISTINCT owner_uid || '|' || name) c FROM voiceprints"
                    " WHERE provider='local'").fetchone()["c"]
            try:
                # 0.5 秒静音，只验证「切音频→算向量」这条链路和延迟
                t0 = time.time()
                d = local_sv_post(f"/api/sv/embed?model={quote(model)}",
                                  b"\x00\x00" * 8000, timeout=40, provider=prov)
                out["ms"] = round((time.time() - t0) * 1000, 1)
                out["ok"] = bool(d.get("ok"))
                out["dim"] = int(d.get("dim") or 0)
                if not out["ok"]:
                    out["error"] = d.get("detail") or "本地声纹服务没有返回向量"
            except Exception as e:  # noqa: BLE001
                out["error"] = str(e)
            return self._send_json(out)
        out = {"ok": False, "groups": 0, "voiceprints": 0, "error": ""}
        try:
            _api_creds()
        except RuntimeError as e:
            out["error"] = str(e)
            return self._send_json(out)

        try:
            resp = tc_api("VoicePrintGroupList", {})
            out["groups"] = len([g for g in ((resp.get("Data") or {}).get("GroupIds") or [])])
        except Exception as e:  # noqa: BLE001
            out["error"] = str(e)
            return self._send_json(out)
        try:
            cnt = tc_api("VoicePrintCount", {})
            out["voiceprints"] = int(((cnt.get("Data") or {}).get("Total")) or 0)
        except Exception:  # noqa: BLE001
            pass

        st = vp_health(force=True)
        out["ok"] = bool(st.get("ok"))
        out["error"] = st.get("error") or ""
        out["checked_at"] = int(st.get("ts") or 0)
        return self._send_json(out)

    def _admin_vp_migrate(self):
        """手动重跑「旧项目声纹 → 按用户声纹」的迁移（幂等，跑过的会跳过）。"""
        if not self._require_admin():
            return
        stats = migrate_voiceprint_owners(force=True)
        return self._send_json(stats)

    AI_KIND_LABEL = {"asr": "语音识别", "llm": "纪要生成", "vp": "声纹识别"}

    def _admin_ai_stats(self, query: dict):
        """近 N 天的调用量、费用、时长与失败情况，另附全量累计。

        普通用户只统计自己发起的调用（owner_uid=本人）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        try:
            days = int(str((query.get("days") or ["14"])[0]))
        except ValueError:
            days = 14
        days = max(1, min(365, days))
        now = int(time.time())
        since = now - days * 86400
        ow = "" if admin else " AND owner_uid=?"
        oarg = [] if admin else [uid]

        with db_connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) calls, COALESCE(SUM(ok),0) ok,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail,"
                " COALESCE(SUM(cost),0) cost, COALESCE(SUM(credit),0) credit,"
                " COALESCE(SUM(CASE WHEN unit='sec' THEN amount ELSE 0 END),0) sec,"
                " COALESCE(SUM(in_tokens),0) tin, COALESCE(SUM(out_tokens),0) tout,"
                " COALESCE(SUM(CASE WHEN unit='call' THEN amount ELSE 0 END),0) vcalls"
                " FROM ai_calls WHERE ts>=?" + ow, [since] + oarg).fetchone()
            by_kind = [dict(r) for r in conn.execute(
                "SELECT kind, COUNT(*) calls, COALESCE(SUM(cost),0) cost,"
                " COALESCE(SUM(credit),0) credit,"
                " COALESCE(SUM(CASE WHEN unit='sec' THEN amount ELSE 0 END),0) sec,"
                " COALESCE(SUM(in_tokens),0) tin, COALESCE(SUM(out_tokens),0) tout,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail"
                " FROM ai_calls WHERE ts>=?" + ow + " GROUP BY kind ORDER BY calls DESC",
                [since] + oarg)]
            by_action = [dict(r) for r in conn.execute(
                "SELECT kind, action, model, COUNT(*) calls, COALESCE(SUM(cost),0) cost,"
                " COALESCE(AVG(ms),0) avg_ms,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail"
                " FROM ai_calls WHERE ts>=?" + ow + " GROUP BY kind, action, model"
                " ORDER BY calls DESC LIMIT 20", [since] + oarg)]
            daily = [dict(r) for r in conn.execute(
                "SELECT date(ts,'unixepoch','localtime') d, kind, COUNT(*) calls,"
                " COALESCE(SUM(cost),0) cost FROM ai_calls WHERE ts>=?" + ow +
                " GROUP BY d, kind ORDER BY d", [since] + oarg)]
            top = [dict(r) for r in conn.execute(
                "SELECT a.meeting_id, COALESCE(NULLIF(TRIM(m.title), ''), '未命名会议') title,"
                " COUNT(*) calls, COALESCE(SUM(a.cost),0) cost, MAX(a.ts) last_ts"
                " FROM ai_calls a JOIN meetings m ON m.id=a.meeting_id"
                " WHERE a.ts>=? AND a.meeting_id<>''"
                + ("" if admin else " AND a.owner_uid=?")
                + " GROUP BY a.meeting_id ORDER BY cost DESC, calls DESC LIMIT 8",
                [since] + oarg)]
            errors = [dict(r) for r in conn.execute(
                "SELECT ts, kind, action, model, title, meeting_id, detail FROM ai_calls"
                " WHERE ok=0" + ow + " ORDER BY ts DESC LIMIT 5", oarg)]
            alltime = conn.execute(
                "SELECT COUNT(*) calls, COALESCE(SUM(cost),0) cost,"
                " COALESCE(SUM(credit),0) credit FROM ai_calls"
                + ("" if admin else " WHERE owner_uid=?"), oarg).fetchone()

        kinds = {k["kind"]: k for k in by_kind}
        return self._send_json({
            "days": days,
            "now": now,
            "total": dict(total),
            "by_kind": by_kind,
            "by_action": by_action,
            "daily": daily,
            "top_meetings": top,
            "recent_errors": errors,
            "all_calls": int(alltime["calls"] or 0),
            "all_cost": round(float(alltime["cost"] or 0), 6),
            "all_credit": round(float(alltime["credit"] or 0), 4),
            "kind_labels": self.AI_KIND_LABEL,
            "pricing": {
                "asr_hour": ai_price("ASR_HOUR"),
                "vp_kcall": ai_price("VP_KCALL"),
                "llm_in": ai_price("LLM_IN"),
                "llm_out": ai_price("LLM_OUT"),
            },
            "has_kinds": sorted(kinds.keys()),
        })

    def _admin_ai_calls(self, query: dict):
        """调用明细（分页 + 筛选）。普通用户只看自己发起的调用；管理员可按用户筛选。"""
        ident = self._require_login()
        if not ident:
            return None
        uid, me_name, admin = ident

        def one(key: str, default: str = "") -> str:
            return str((query.get(key) or [default])[0] or "").strip()

        conds, args = [], []
        kind = one("kind")
        if kind:
            conds.append("a.kind=?")
            args.append(kind)
        okv = one("ok")
        if okv in ("0", "1"):
            conds.append("a.ok=?")
            args.append(int(okv))
        try:
            days = int(one("days", "0") or 0)
        except ValueError:
            days = 0
        if days > 0:
            conds.append("a.ts>=?")
            args.append(int(time.time()) - days * 86400)

        # 时间段（精确到分钟）：前端按浏览器本地时区换算成时间戳再传上来，
        # 服务端只做数值比较 —— 免得 NAS 与手机/电脑时区不同时差出几个小时。
        def ts_arg(key: str) -> int | None:
            raw = one(key)
            if not raw:
                return None
            try:
                v = int(float(raw))
            except ValueError:
                return None
            return v if v > 0 else None

        ts_from = ts_arg("ts_from")
        ts_to = ts_arg("ts_to")
        if ts_from is not None and ts_to is not None and ts_from > ts_to:
            ts_from, ts_to = ts_to, ts_from
        if ts_from is not None:
            conds.append("a.ts>=?")
            args.append(ts_from)
        if ts_to is not None:
            conds.append("a.ts<=?")
            args.append(ts_to)

        kw = one("q")
        if kw:
            like = f"%{kw}%"
            # 标题按会议表里的「当前」名字匹配：改名后再搜旧名/新名都能命中
            conds.append("(COALESCE(NULLIF(m.title,''), a.title) LIKE ? OR a.action LIKE ?"
                         " OR a.model LIKE ? OR a.meeting_id LIKE ? OR a.detail LIKE ?)")
            args += [like] * 5
        mid = one("meeting_id")
        if mid:
            conds.append("a.meeting_id=?")
            args.append(mid)
        owner_filter = one("owner_uid")
        if owner_filter and admin:
            conds.append("a.owner_uid=?")
            args.append(owner_filter)
        if not admin:
            conds.append("a.owner_uid=?")
            args.append(uid)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        # 记账时留的 title 是当时的快照（会议名叫「未命名会议」就永远是它），
        # 展示一律以 meetings 表当前标题为准，会议被删了再退回快照。
        frm = " FROM ai_calls a LEFT JOIN meetings m ON m.id=a.meeting_id"

        try:
            page = max(1, int(one("page", "1") or 1))
        except ValueError:
            page = 1
        try:
            size = int(one("size", "20") or 20)
        except ValueError:
            size = 20
        size = min(200, max(5, size))

        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c" + frm + where, args).fetchone()["c"]
            agg = conn.execute(
                "SELECT COALESCE(SUM(a.cost),0) cost, COALESCE(SUM(a.credit),0) credit,"
                " COUNT(*) calls" + frm + where,
                args).fetchone()
            rows = conn.execute(
                "SELECT a.id, a.ts, a.kind, a.action, a.provider, a.model, a.meeting_id,"
                " CASE WHEN a.meeting_id<>'' AND m.id IS NULL THEN 1 ELSE 0 END AS meeting_deleted,"
                " COALESCE(NULLIF(m.title,''), a.title) AS title, a.owner_uid, a.ok, a.ms,"
                " a.amount, a.unit, a.in_tokens, a.out_tokens, a.cost, a.credit, a.detail" + frm + where
                + " ORDER BY a.ts DESC, a.id DESC LIMIT ? OFFSET ?",
                args + [size, (page - 1) * size]).fetchall()
            if admin:
                own_rows = conn.execute(
                    "SELECT DISTINCT owner_uid FROM ai_calls"
                    " WHERE owner_uid<>'' ORDER BY owner_uid").fetchall()
            else:
                own_rows = [{"owner_uid": uid}] if uid else []
        # 显示名优先取登录名注册表（uid 1002 -> wuxuefeng），避免老数据回退成一串数字
        name_map = _known_user_names()
        if uid and me_name and _valid_user_name(uid, me_name):
            name_map[uid] = me_name
        items = []
        for r in rows:
            d = dict(r)
            d["meeting_deleted"] = bool(d.pop("meeting_deleted", 0))
            ou = str(d.get("owner_uid") or "")
            d["owner_name"] = name_map.get(ou, "") or ou
            items.append(d)
        owners = []
        for r in own_rows:
            ou = str(r["owner_uid"] or "")
            if ou:
                owners.append({"uid": ou, "name": name_map.get(ou, "") or ou})
        owners.sort(key=lambda x: (x["name"], x["uid"]))
        return self._send_json({
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "cost": round(float(agg["cost"] or 0), 6),
            "credit": round(float(agg["credit"] or 0), 4),
            "ts_from": ts_from,
            "ts_to": ts_to,
            "kind_labels": self.AI_KIND_LABEL,
            "items": items,
            "owners": owners,
        })

    def _admin_ai_call_titles(self):
        """调用明细的「会议标题」下拉数据：按创建时间倒序。

        标题取会议表当前值（改名即变），没有标题的归到「未命名会议」；
        顺带带上 id 与该会议已产生的调用条数，前端用它区分同名会议、也可显示条数。
        普通用户只返回自己的会议（只统计自己的调用条数）。
        """
        ident = self._require_login()
        if not ident:
            return None
        uid, _, admin = ident
        with db_connect() as conn:
            if admin:
                rows = conn.execute(
                    "SELECT m.id, COALESCE(NULLIF(TRIM(m.title), ''), '未命名会议') AS title,"
                    " m.created_at, COUNT(a.id) AS calls"
                    " FROM meetings m LEFT JOIN ai_calls a ON a.meeting_id=m.id"
                    " GROUP BY m.id ORDER BY m.created_at DESC, m.id DESC LIMIT 2000").fetchall()
            else:
                rows = conn.execute(
                    "SELECT m.id, COALESCE(NULLIF(TRIM(m.title), ''), '未命名会议') AS title,"
                    " m.created_at, COUNT(a.id) AS calls"
                    " FROM meetings m LEFT JOIN ai_calls a ON a.meeting_id=m.id AND a.owner_uid=?"
                    " WHERE (m.owner_uid=? OR m.owner_uid='')"
                    " GROUP BY m.id ORDER BY m.created_at DESC, m.id DESC LIMIT 2000",
                    (uid, uid)).fetchall()
        return self._send_json({"items": [dict(r) for r in rows]})

    def _admin_logs(self, query):
        """运行日志：只读读取 server.log（服务输出）或 info.log（启动脚本启停记录）末尾若干行。"""
        if not self._require_admin():
            return
        fname = (query.get("file") or ["server.log"])[0]
        if fname not in ("server.log", "info.log"):
            return self._send_json({"detail": "只支持 server.log 与 info.log"}, 400)
        try:
            n = int((query.get("lines") or ["300"])[0])
        except Exception:
            n = 300
        n = max(20, min(1000, n))
        if fname == "server.log":
            path = DATA_DIR / "logs" / "server.log"
        else:
            app_var = (os.environ.get("APP_VAR") or "").strip() or str(DATA_DIR.parent)
            path = Path(app_var) / "info.log"
        if not path.exists():
            return self._send_json({"ok": True, "file": fname, "path": str(path),
                                    "exists": False, "size": 0, "mtime": None, "lines": []})
        st = path.stat()
        start = max(0, st.st_size - 256 * 1024)
        with open(path, "rb") as f:
            f.seek(start)
            data = f.read()
        raw = data.decode("utf-8", "replace").splitlines()
        if start > 0 and raw:
            raw = raw[1:]   # 从中间开始读时第一行可能被截断，丢掉
        lines = [parse_log_line(x) for x in raw[-n:]]
        return self._send_json({"ok": True, "file": fname, "path": str(path), "exists": True,
                                "size": st.st_size, "mtime": st.st_mtime, "lines": lines})

    def _admin_add_speaker(self):
        """新增一条「只有姓名、没有声纹模版」的预设姓名（1.16.0）。

        预设姓名记在当前管理员自己的声纹库里，provider 跟所选区块一致（默认当前生效来源）。
        用途：
          · 会议详情「说话人」里可以直接从声纹库下拉选这些预设姓名，选中保存时正式注册一份模版；
          · 生成会议纪要时把所有姓名带进提示词，供 AI 纠正同音/近音的人名转写。
        """
        ident = self._require_login()
        if not ident:
            return
        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        name = str(payload.get("name") or "").strip()
        prov = str(payload.get("provider") or "").strip().lower()
        if prov == "builtin":
            prov = "local"
        if prov not in ("tencent", "local"):
            prov = vp_db_provider()
        if not name:
            return self._send_json({"detail": "请填写姓名"}, 400)
        if len(name) > 40:
            return self._send_json({"detail": "姓名太长了（最多 40 个字）"}, 400)
        if re.search(r"[\x00-\x1f\x7f]", name):
            return self._send_json({"detail": "姓名里不能有控制字符"}, 400)
        uid, _, _ = self._identity()
        uid = uid or ""
        with db_connect() as conn:
            dup = conn.execute(
                "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=? AND provider=? LIMIT 1",
                (uid, name, prov)).fetchone()
            if dup:
                return self._send_json(
                    {"detail": f"「{name}」已经在{('本地' if prov == 'local' else '腾讯云')}声纹库里了"},
                    400)
            now = int(time.time())
            conn.execute(
                "INSERT INTO voiceprints"
                " (owner_uid, name, project, group_id, voiceprint_id, meeting_id,"
                "  seconds, updated_at, enrolled_at, provider, preset)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                (uid, name, "", "", "", "", 0.0, now, 0, prov))
        print(f"[admin] preset name added: {name!r} provider={prov} owner={uid!r}", flush=True)
        return self._send_json({"ok": True, "name": name, "provider": prov, "owner_uid": uid})

    def _admin_delete_speaker(self):
        """删除声纹：带 id 删单份模版，带 name 删整组（同名所有模版）。

        云端 VoicePrintId 一并删掉，否则库里清空了、云端还在，之后的会议仍会被它命中。
        云端删除失败不阻断本地删除，但把原因回给前端，方便去控制台手工清理。
        """
        ident = self._require_login()
        if not ident:
            return
        uid, _, admin = ident
        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        owner_uid = str(payload.get("owner_uid") or "").strip()
        name = str(payload.get("name") or "").strip()
        prov = str(payload.get("provider") or "").strip().lower()
        try:
            vp_id = int(payload.get("id") or 0)
        except (TypeError, ValueError):
            vp_id = 0
        if not vp_id and not name:
            return self._send_json({"detail": "缺少 id 或姓名"}, 400)
        # 所有角色（含管理员）只能操作自己声纹库里的记录（忽略传入的 owner_uid）
        owner_uid = uid

        with db_connect() as conn:
            if vp_id:
                rows = conn.execute(
                    "SELECT id, owner_uid, group_id, voiceprint_id, name, provider FROM voiceprints"
                    " WHERE id=?", (vp_id,)).fetchall()
            elif owner_uid:
                if prov:
                    rows = conn.execute(
                        "SELECT id, owner_uid, group_id, voiceprint_id, name, provider"
                        " FROM voiceprints WHERE owner_uid=? AND name=? AND provider=?",
                        (owner_uid, name, prov)).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, owner_uid, group_id, voiceprint_id, name, provider"
                        " FROM voiceprints WHERE owner_uid=? AND name=?", (owner_uid, name)).fetchall()
            elif prov:
                rows = conn.execute(
                    "SELECT id, owner_uid, group_id, voiceprint_id, name, provider FROM voiceprints"
                    " WHERE owner_uid='' AND name=? AND provider=?", (name, prov)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, owner_uid, group_id, voiceprint_id, name, provider FROM voiceprints"
                    " WHERE owner_uid='' AND name=?", (name,)).fetchall()
        if not rows:
            return self._send_json({"detail": "记录不存在"}, 404)
        if any(str(r["owner_uid"] or "") != uid for r in rows):
            return self._send_json({"detail": "无权删除该声纹"}, 403)

        cloud_err = ""
        # 只有腾讯云模版才需要删云端；本地模版（provider='local'）删行即可
        need_creds = any(r["provider"] != "local" and (r["voiceprint_id"] or "") for r in rows)
        if need_creds:
            try:
                _api_creds()
            except RuntimeError as e:
                cloud_err = str(e)
        if not cloud_err:
            for r in rows:
                if r["provider"] == "local" or not r["voiceprint_id"]:
                    continue
                try:
                    voiceprint_delete(r["group_id"] or "", r["voiceprint_id"])
                except Exception as e:  # noqa: BLE001
                    cloud_err = str(e)
                    print(f"[admin] cloud delete {r['voiceprint_id']} failed: {e}", flush=True)

        with db_connect() as conn:
            conn.executemany("DELETE FROM voiceprints WHERE id=?", [(r["id"],) for r in rows])
            # 1.9.0：删掉最后一份模版后，这个组不该再出现在列表里——顺手清掉只剩姓名、
            # 没注册成功的占位行（preset=0 的自动占位），不然组还在、模版数却是 0。
            # 1.16.0：管理员「新增」的预设姓名（preset=1）要保留，删掉最后一份模版后它回到
            # 「仅姓名、无声纹模版」的预设状态；只有连预设行也被删掉（或本来就没有预设）才移除分组。
            # 云端 group 本身不删：里面可能还有本机没登记过的声纹，删组会连它们一起清掉。
            gone = set()
            kept_preset = set()
            for r in rows:
                g_owner = str(r["owner_uid"] or "")
                g_name = str(r["name"] or "")
                g_prov = str(r["provider"] or "tencent")
                left = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints WHERE owner_uid=? AND name=?"
                    " AND provider=?", (g_owner, g_name, g_prov)).fetchone()["c"]
                if left:
                    has_tpl = conn.execute(
                        "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=?"
                        " AND provider=? AND voiceprint_id<>'' LIMIT 1",
                        (g_owner, g_name, g_prov)).fetchone()
                    if has_tpl:
                        continue
                    has_preset = conn.execute(
                        "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=?"
                        " AND provider=? AND preset=1 LIMIT 1",
                        (g_owner, g_name, g_prov)).fetchone()
                    if has_preset:
                        kept_preset.add(g_name)
                        continue
                conn.execute("DELETE FROM voiceprints WHERE owner_uid=? AND name=?"
                             " AND voiceprint_id='' AND preset=0 AND provider=?",
                             (g_owner, g_name, g_prov))
                left2 = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints WHERE owner_uid=? AND name=?"
                    " AND provider=?", (g_owner, g_name, g_prov)).fetchone()["c"]
                if not left2:
                    gone.add(g_name)
        print(f"[admin] voiceprint removed: rows={len(rows)} owner={owner_uid!r} name={name!r}"
              f" id={vp_id} cloud_error={cloud_err!r} groups_removed={sorted(gone)!r}"
              f" presets_kept={sorted(kept_preset)!r}",
              flush=True)
        return self._send_json({"ok": True, "deleted": len(rows), "cloud_error": cloud_err,
                                "groups_removed": sorted(gone),
                                "presets_kept": sorted(kept_preset)})
