"""AI 调用记账：按令牌/次数折算费用并写入 ai_calls 表。"""

from __future__ import annotations

import threading
import time

from .config import AI_PRICE_DEFAULTS, CFG
from .db import db_connect

_AI_CTX = threading.local()

class _AIBind:
    """把「当前这次调用属于哪个会议」挂在线程上，省得每个函数都传 meeting_id。"""

    def __init__(self, meeting_id: str = "", owner_uid: str = "", title: str = ""):
        self.vals = (meeting_id or "", owner_uid or "", title or "")
        self.old: tuple = ("", "", "")

    def __enter__(self):
        self.old = (getattr(_AI_CTX, "meeting_id", ""),
                    getattr(_AI_CTX, "owner_uid", ""),
                    getattr(_AI_CTX, "title", ""))
        _AI_CTX.meeting_id, _AI_CTX.owner_uid, _AI_CTX.title = self.vals
        return self

    def __exit__(self, *exc):
        _AI_CTX.meeting_id, _AI_CTX.owner_uid, _AI_CTX.title = self.old
        return False

    def push(self) -> _AIBind:
        self.__enter__()
        return self

    def pop(self) -> None:
        self.__exit__(None, None, None)

def ai_bind(meeting_id: str = "", owner_uid: str = "", title: str = "") -> _AIBind:
    return _AIBind(meeting_id, owner_uid, title)

def ai_price(key: str) -> float:
    try:
        return float(CFG.get("AI_PRICE_" + key) or AI_PRICE_DEFAULTS[key])
    except (TypeError, ValueError, KeyError):
        return float(AI_PRICE_DEFAULTS.get(key, 0.0))

def _ai_context(meeting_id: str = "") -> tuple[str, str, str]:
    """返回 (会议ID, 归属用户, 会议标题)，会议信息缺的字段从库里补。"""
    mid = meeting_id or getattr(_AI_CTX, "meeting_id", "") or ""
    owner = getattr(_AI_CTX, "owner_uid", "") or ""
    title = getattr(_AI_CTX, "title", "") or ""
    if mid and (not title or not owner):
        try:
            with db_connect() as conn:
                row = conn.execute("SELECT title, owner_uid FROM meetings WHERE id=?",
                                   (mid,)).fetchone()
            if row:
                title = title or (row["title"] or "")
                owner = owner or (row["owner_uid"] or "")
        except Exception:  # noqa: BLE001
            pass
    return mid, owner, title

def ai_cost(kind: str, unit: str, amount: float,
            in_tokens: int = 0, out_tokens: int = 0) -> float:
    if kind == "asr" and unit == "sec":
        return float(amount) / 3600.0 * ai_price("ASR_HOUR")
    if kind == "vp" and unit == "call":
        return float(amount) * ai_price("VP_KCALL") / 1000.0
    if kind == "llm":
        return (in_tokens * ai_price("LLM_IN") + out_tokens * ai_price("LLM_OUT")) / 1000000.0
    return 0.0

def log_ai_call(kind: str, action: str, *, model: str = "", provider: str = "",
                meeting_id: str = "", ok: bool = True, ms: float = 0,
                amount: float = 0.0, unit: str = "", in_tokens: int = 0,
                out_tokens: int = 0, cost: float | None = None,
                credit: float = 0.0, detail: str = "") -> None:
    """写一条 AI 调用流水。

    `cost` 是折算的人民币参考费用；`credit` 是 WorkBuddy 云端直接返回的积分消耗
    （如整段识别的 `usage.credit`），两者分开记，不互相折算。
    """
    try:
        mid, owner, title = _ai_context(meeting_id)
        if cost is None:
            cost = ai_cost(kind, unit, amount, in_tokens, out_tokens)
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO ai_calls (ts, kind, action, provider, model, meeting_id, title,"
                " owner_uid, ok, ms, amount, unit, in_tokens, out_tokens, cost, credit, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(time.time()), kind, action[:40], provider, model[:60], mid, title[:120],
                 owner, 1 if ok else 0, int(ms),
                 0.0 if amount is None else round(float(amount), 3), unit,
                 int(in_tokens or 0), int(out_tokens or 0),
                 round(float(cost), 6), round(float(credit or 0.0), 4), (detail or "")[:300]))
    except Exception as e:  # noqa: BLE001  记账失败不能影响主流程
        print(f"[ai-log] skip {kind}/{action}: {e}", flush=True)
