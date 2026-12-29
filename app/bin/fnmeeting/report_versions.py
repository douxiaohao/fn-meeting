"""会议纪要版本记录：每次纪要内容变化存一份快照，可查看历史、对比差异、按版本回退。

约定：
  · 版本号按会议从 1 开始递增，同一会议内唯一（meeting_id + version）。
  · 只有纪要正文真的变了才生成新版本（与最新版本的正文逐字比较）；
    重复点保存、重新生成结果一字不差时都不会产生空版本。
  · 回退不是删除历史：把旧版本正文写回 meetings.report，同时追加一个新版本
    （source=revert，备注「回退到 vN」），所以回退本身也能再退回去。
"""

from __future__ import annotations

import time

from .db import db_connect

# 版本来源 -> 中文标签。edited 表示这一版的正文是人工改过的（回退时据此恢复「已人工修改」标记）。
VERSION_SOURCES = {
    "initial": "首次生成",
    "resummarize": "重新生成",
    "respeaker": "按说话人重写",
    "manual": "人工编辑",
    "ai_edit": "AI 编辑",
    "revert": "回退",
    "tmeet": "腾讯会议同步",
    "legacy": "历史版本",
}
HUMAN_SOURCES = frozenset({"manual", "ai_edit", "revert"})


def normalize_report(text) -> str:
    return str(text or "").replace("\r\n", "\n").strip()


def version_label(source: str, note: str = "") -> str:
    base = VERSION_SOURCES.get(str(source or ""), "修改")
    note = str(note or "").strip()
    if not note:
        return base
    if base and base in note:
        return note
    return f"{base}：{note}"


def _preview(text: str, limit: int = 60) -> str:
    for line in str(text or "").splitlines():
        s = line.strip().lstrip("#>*- \t").strip()
        if s:
            s = " ".join(s.split())
            return s[:limit] + ("…" if len(s) > limit else "")
    return ""


def _record(conn, meeting_id: str, report: str, source: str = "manual",
            actor_uid: str = "", actor_name: str = "", note: str = "",
            edited: bool | None = None, created_at: int = 0) -> int:
    """在给定连接上追加一个版本；正文为空或与最新版本相同则跳过，返回新版本号（跳过返回 0）。"""
    text = normalize_report(report)
    if not text or not meeting_id:
        return 0
    last = conn.execute(
        "SELECT version, report FROM report_versions WHERE meeting_id=?"
        " ORDER BY version DESC LIMIT 1", (meeting_id,)).fetchone()
    if last is not None and normalize_report(last[1]) == text:
        return 0
    version = (int(last[0]) + 1) if last is not None else 1
    if edited is None:
        edited = str(source or "") in HUMAN_SOURCES
    conn.execute(
        "INSERT INTO report_versions (meeting_id, version, report, preview, chars,"
        " source, note, actor_uid, actor_name, edited, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (meeting_id, version, text, _preview(text), len(text),
         str(source or ""), str(note or "")[:120], str(actor_uid or ""),
         str(actor_name or "")[:80], 1 if edited else 0,
         int(created_at or time.time())))
    return version


def record_report_version(meeting_id: str, report: str, source: str = "manual",
                          actor_uid: str = "", actor_name: str = "",
                          note: str = "", edited: bool | None = None) -> int:
    """记录一次纪要修改。失败只打日志，不影响纪要本身的保存。"""
    try:
        with db_connect() as conn:
            return _record(conn, meeting_id, report, source=source,
                           actor_uid=actor_uid, actor_name=actor_name,
                           note=note, edited=edited)
    except Exception as e:  # noqa: BLE001
        print(f"[report_versions] record {meeting_id} failed: {e}", flush=True)
        return 0


def backfill_report_versions(conn) -> int:
    """升级时给已有纪要补一个 v1（升级前的纪要）。只在完全没有版本记录时执行。"""
    rows = conn.execute(
        "SELECT m.id, m.report, m.report_edited_at, m.owner_uid, m.owner_name, m.created_at"
        " FROM meetings m WHERE TRIM(COALESCE(m.report,''))<>'' AND NOT EXISTS"
        " (SELECT 1 FROM report_versions v WHERE v.meeting_id=m.id)").fetchall()
    n = 0
    for r in rows:
        mid, report, edited_at = r[0], r[1], int(r[2] or 0)
        owner_uid, owner_name, created = str(r[3] or ""), str(r[4] or ""), int(r[5] or 0)
        if not normalize_report(report):
            continue
        try:
            n += 1 if _record(conn, mid, report, source="legacy",
                              actor_uid=owner_uid, actor_name=owner_name,
                              edited=bool(edited_at),
                              created_at=edited_at or created or int(time.time())) else 0
        except Exception as e:  # noqa: BLE001
            print(f"[report_versions] backfill {mid} failed: {e}", flush=True)
    return n


def list_report_versions(meeting_id: str) -> list[dict]:
    """版本列表（不含正文，按版本号倒序）。"""
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT id, version, source, note, actor_uid, actor_name, chars, preview,"
            " edited, created_at FROM report_versions WHERE meeting_id=?"
            " ORDER BY version DESC", (meeting_id,)).fetchall()
    out = []
    latest = int(rows[0]["version"]) if rows else 0
    for r in rows:
        ver = int(r["version"])
        out.append({
            "id": int(r["id"]),
            "version": ver,
            "source": r["source"] or "",
            "source_label": version_label(r["source"], r["note"]),
            "note": r["note"] or "",
            "actor_uid": r["actor_uid"] or "",
            "actor_name": r["actor_name"] or "",
            "chars": int(r["chars"] or 0),
            "preview": r["preview"] or "",
            "edited": bool(r["edited"]),
            "created_at": int(r["created_at"] or 0),
            "current": ver == latest,
        })
    return out


def get_report_version(meeting_id: str, version: int) -> dict | None:
    """单个版本详情（含正文）。"""
    with db_connect() as conn:
        r = conn.execute(
            "SELECT id, version, report, source, note, actor_uid, actor_name, chars,"
            " edited, created_at FROM report_versions WHERE meeting_id=? AND version=?",
            (meeting_id, int(version))).fetchone()
        if not r:
            return None
        top = conn.execute(
            "SELECT COALESCE(MAX(version),0) FROM report_versions WHERE meeting_id=?",
            (meeting_id,)).fetchone()
    latest = int(top[0] or 0) if top else 0
    return {
        "id": int(r["id"]),
        "version": int(r["version"]),
        "report": r["report"] or "",
        "source": r["source"] or "",
        "source_label": version_label(r["source"], r["note"]),
        "note": r["note"] or "",
        "actor_uid": r["actor_uid"] or "",
        "actor_name": r["actor_name"] or "",
        "chars": int(r["chars"] or 0),
        "edited": bool(r["edited"]),
        "created_at": int(r["created_at"] or 0),
        "latest_version": latest,
        "current": int(r["version"]) == latest,
    }


def report_version_meta(meeting_id: str) -> dict:
    """给会议详情响应附带的版本摘要：当前版本号与版本总数。"""
    try:
        with db_connect() as conn:
            r = conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(version),0) FROM report_versions"
                " WHERE meeting_id=?", (meeting_id,)).fetchone()
        return {"report_version": int(r[1] or 0), "report_version_count": int(r[0] or 0)}
    except Exception:  # noqa: BLE001
        return {"report_version": 0, "report_version_count": 0}
