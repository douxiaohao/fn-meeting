"""内置 WorkBuddy CLI 登录态下的每日积分任务（Buddy 加油站签到 + Buddy 旅行派猫猫）。

与外部中继 /api/v1/rewards/* 对齐，直接用内置 CLI 的登录 accessToken 调官方接口：
  POST copilot.tencent.com/billing/meter/daily-checkin        （code 0 成功 / 10001 今日已签到）
  GET  www.workbuddy.cn/activity/growth/buddy/travel/status   （state: idle|traveling|arrived）
  POST www.workbuddy.cn/activity/growth/buddy/travel/claim    （arrived → 领奖）
  POST www.workbuddy.cn/activity/growth/buddy/travel/depart   （idle 且未达上限 → 派去咖啡馆）
每次运行每个任务只做一个动作（幂等）：到站→领奖；闲置且未达上限→派遣；旅行中不重复派。

自动化：`scheduler()` 由 api.main 作为守护线程启动（仅 internal 模式 + 已登录时生效）：
  每天 00:10 签到 + 派猫，05:00 补领奖；服务晚启动错过时间会补跑当天；
  任务失败后 30 分钟再试。环境变量 WB_REWARDS_AUTO=off 可关闭自动任务。
"""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..config import wb_mode
from . import auth, paths

CHECKIN_HOST = "copilot.tencent.com"
TRAVEL_HOST = "www.workbuddy.cn"
CHECKIN_PATH = "/billing/meter/daily-checkin"
TRAVEL_STATUS_PATH = "/activity/growth/buddy/travel/status"
TRAVEL_CLAIM_PATH = "/activity/growth/buddy/travel/claim"
TRAVEL_DEPART_PATH = "/activity/growth/buddy/travel/depart"
REWARD_UA = "WorkBuddy/5.3.14"

PRIMARY_MINUTE = 10           # 00:10 签到 + 派猫
SECONDARY_MINUTE = 5 * 60     # 05:00 补领奖
RETRY_SECONDS = 1800          # 失败后 30 分钟再试
HISTORY_MAX = 20              # 保留最近 20 次执行记录（自动 + 手动）

_LOCK = threading.RLock()


# ---------------- 状态文件 ----------------

def _state_file():
    return paths.data_dir() / "rewards-state.json"


def _load_state() -> dict:
    try:
        j = json.loads(_state_file().read_text(encoding="utf-8"))
        return j if isinstance(j, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_state(st: dict) -> None:
    f = _state_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f"{f.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(f)
    except OSError as e:
        print(f"[rewards] 状态写入失败: {e}", flush=True)


def _now_local() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _record(out: dict) -> dict:
    """把一次运行写入状态文件的 last 与 history（最新在前，最多 HISTORY_MAX 条）。"""
    rec = {k: v for k, v in out.items() if k != "history"}
    st = _load_state()
    hist = st.get("history")
    if not isinstance(hist, list):
        hist = []
    hist.insert(0, rec)
    st["history"] = hist[:HISTORY_MAX]
    st["last"] = rec
    _save_state(st)
    return rec


# ---------------- HTTP 与单个任务 ----------------

def _fmt_cst(ts) -> str:
    """云端时间戳（秒或毫秒）→ 北京时间 YYYY-MM-DD HH:MM。"""
    try:
        n = float(ts or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    ms = n if n > 1e11 else n * 1000
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ms / 1000.0 + 8 * 3600))


def _cloud_json(method: str, host: str, path: str, token: str, uid: str = "",
                body: dict | None = None, timeout: int = 15) -> tuple[int, dict | None, str]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": REWARD_UA}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if uid:
        headers["X-User-Id"] = uid
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(f"https://{host}{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            code = resp.status
            text = resp.read().decode("utf-8", "replace")
    except HTTPError as e:
        code = e.code
        text = e.read().decode("utf-8", "replace")
    except (URLError, OSError) as e:
        raise RuntimeError(f"网络异常：{getattr(e, 'reason', e)}") from e
    try:
        j = json.loads(text)
    except Exception:  # noqa: BLE001
        j = None
    return code, (j if isinstance(j, dict) else None), text[:200]


def _checkin(token: str, uid: str) -> dict:
    code, j, raw = _cloud_json("POST", CHECKIN_HOST, CHECKIN_PATH, token, uid, {})
    if code == 401:
        return {"task": "checkin", "status": "_unauthorized"}
    j = j or {}
    if j.get("code") == 0:
        d = j.get("data") or {}
        return {"task": "checkin", "status": "success", "credit": d.get("credit")}
    if j.get("code") == 10001:
        return {"task": "checkin", "status": "already_checked", "message": "今日已签到"}
    return {"task": "checkin", "status": "failed",
            "reason": f"签到未成功：code={j.get('code')} msg={j.get('msg') or raw}"}


def _travel(token: str, uid: str) -> dict:
    code, j, raw = _cloud_json("GET", TRAVEL_HOST, TRAVEL_STATUS_PATH, token, uid)
    if code == 401:
        return {"task": "travel", "status": "_unauthorized"}
    j = j or {}
    if j.get("code") != 0:
        return {"task": "travel", "status": "failed",
                "reason": f"状态接口业务错误：code={j.get('code')} msg={j.get('msg') or raw}"}
    d = j.get("data") or {}
    state = d.get("state")
    limit = bool(d.get("daily_limit_reached"))

    def _with_arrive(o: dict, ts=None) -> dict:
        t = ts or d.get("arrive_at")
        if t:
            o["arrive_at"] = t
            o["arrive_at_local"] = _fmt_cst(t)
        return o

    if state == "arrived":
        c_code, cj, c_raw = _cloud_json("POST", TRAVEL_HOST, TRAVEL_CLAIM_PATH, token, uid, {})
        if c_code == 401:
            return {"task": "travel", "status": "_unauthorized"}
        cj = cj or {}
        if cj.get("code") != 0:
            return {"task": "travel", "status": "failed",
                    "reason": f"claim 业务错误：code={cj.get('code')} msg={cj.get('msg') or c_raw}"}
        cd = cj.get("data") or {}
        return {"task": "travel", "status": "claimed", "reward_credit": cd.get("reward_credit"),
                "record_id": cd.get("record_id")}
    if state == "idle":
        if limit:
            return {"task": "travel", "status": "daily_limit_reached", "message": "今日旅行次数已完成"}
        d_code, dj, d_raw = _cloud_json("POST", TRAVEL_HOST, TRAVEL_DEPART_PATH, token, uid,
                                        {"location_id": 1})
        if d_code == 401:
            return {"task": "travel", "status": "_unauthorized"}
        dj = dj or {}
        if dj.get("code") != 0:
            return {"task": "travel", "status": "failed",
                    "reason": f"depart 业务错误：code={dj.get('code')} msg={dj.get('msg') or d_raw}"}
        dd = dj.get("data") or {}
        o = {"task": "travel", "status": "departed", "record_id": dd.get("record_id"),
             "location": (dd.get("location") or {}).get("name") or ""}
        return _with_arrive(o, dd.get("arrive_at"))
    if state == "traveling":
        return _with_arrive({"task": "travel", "status": "traveling"})
    return {"task": "travel", "status": "failed", "reason": f"未知旅行状态：state={state}"}


# ---------------- 运行 ----------------

def _task_list(tasks) -> list[str]:
    src = list(tasks) if isinstance(tasks, (list, tuple)) and tasks else ["checkin", "travel"]
    out: list[str] = []
    for t in src:
        t = str(t).strip().lower()
        if t in ("checkin", "travel") and t not in out:
            out.append(t)
    return out


def _account() -> dict:
    st = auth.status_summary()
    return {"nickname": st.get("nickname") or "", "uid_tail": st.get("uid_tail") or ""}


def _run_locked(tasks=None, trigger: str = "manual") -> dict:
    names = _task_list(tasks)
    out: dict = {"ok": False, "at": _now_local(), "trigger": trigger, "tasks": names,
                 "account": _account()}
    try:
        token, uid = auth.access_token()
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
        return _record(out)
    for name in names:
        fn = _checkin if name == "checkin" else _travel
        try:
            r = fn(token, uid)
        except Exception as e:  # noqa: BLE001
            r = {"task": name, "status": "failed", "reason": str(e)}
        if r.get("status") == "_unauthorized":
            try:
                token, uid = auth.access_token(force_refresh=True)
            except Exception as e:  # noqa: BLE001
                r = {"task": name, "status": "failed", "reason": f"令牌失效且续期失败：{e}"}
            else:
                out["account"] = _account()
                try:
                    r = fn(token, uid)
                except Exception as e:  # noqa: BLE001
                    r = {"task": name, "status": "failed", "reason": str(e)}
                if r.get("status") == "_unauthorized":
                    r = {"task": name, "status": "failed",
                         "reason": "令牌失效（401），请重新扫码登录内置 CLI"}
        out[name] = r
    failed = [k for k in names if (out.get(k) or {}).get("status") == "failed"]
    out["ok"] = not failed
    if failed:
        out["error"] = (out[failed[0]] or {}).get("reason") or "积分任务失败"
    rec = _record(out)
    print("[rewards] run trigger=%s tasks=%s ok=%s checkin=%s travel=%s" % (
        trigger, ",".join(names), rec["ok"],
        (rec.get("checkin") or {}).get("status", "-"),
        (rec.get("travel") or {}).get("status", "-")), flush=True)
    return rec


def run(tasks=None) -> dict:
    """执行一次积分任务（手动触发）：tasks 可选 ["checkin"] / ["travel"] / 两者都跑。"""
    with _LOCK:
        rec = _run_locked(tasks, trigger="manual")
        st = _load_state()
        out = dict(rec)
        out["history"] = st.get("history") or []
        return out


# ---------------- 每日调度 ----------------

def auto_enabled() -> bool:
    return str(os.environ.get("WB_REWARDS_AUTO", "on") or "on").strip().lower() not in (
        "0", "off", "false", "no")


def _due_tasks(hour_minute: int, done_primary: bool, done_secondary: bool) -> tuple[list[str], list[str]]:
    """根据当前分钟数与今日完成标记，返回 (要跑的任务, 要标记完成的字段)。"""
    tasks: list[str] = []
    marks: list[str] = []
    if hour_minute >= PRIMARY_MINUTE and not done_primary:
        tasks += ["checkin", "travel"]
        marks.append("done_primary")
    if hour_minute >= SECONDARY_MINUTE and not done_secondary:
        tasks.append("travel")
        marks.append("done_secondary")
    uniq: list[str] = []
    for t in tasks:
        if t not in uniq:
            uniq.append(t)
    return uniq, marks


def tick(now_ts: float | None = None) -> dict | None:
    """巡检一次：到点且今天未完成时跑一轮；服务晚启动会补跑当天。"""
    if not auto_enabled() or wb_mode() != "internal" or not auth.read_store():
        return None
    ts = time.time() if now_ts is None else float(now_ts)
    lt = time.localtime(ts)
    today = time.strftime("%Y-%m-%d", lt)
    hm = lt.tm_hour * 60 + lt.tm_min
    with _LOCK:
        st = _load_state()
        if float(st.get("retry_after") or 0) > ts:
            return None
        tasks, marks = _due_tasks(hm, st.get("done_primary") == today,
                                  st.get("done_secondary") == today)
        if not tasks:
            return None
        out = _run_locked(tasks, trigger="auto")
        st = _load_state()
        if out.get("ok"):
            for k in marks:
                st[k] = today
            st.pop("retry_after", None)
        else:
            st["retry_after"] = ts + RETRY_SECONDS
        _save_state(st)
        return out


def scheduler() -> None:
    """守护线程：每分钟巡检一次（仅到达时间点且当天未执行时才会真的调用接口）。"""
    if not auto_enabled():
        return
    time.sleep(15)
    while True:
        try:
            tick()
        except Exception as e:  # noqa: BLE001
            print(f"[rewards] 定时巡检失败: {e}", flush=True)
        time.sleep(60)


def status() -> dict:
    """积分任务状态（只读，不触发任何外部请求）。"""
    st = _load_state()
    authed = bool(auth.read_store())
    today = time.strftime("%Y-%m-%d")
    return {
        "ok": True,
        "enabled": auto_enabled(),
        "mode": wb_mode(),
        "authenticated": authed,
        "account": _account() if authed else {"nickname": "", "uid_tail": ""},
        "today": today,
        "done_today": {"primary": st.get("done_primary") == today,
                       "secondary": st.get("done_secondary") == today},
        "schedule": {"primary": "00:10", "secondary": "05:00"},
        "last": st.get("last") or None,
        "history": st.get("history") if isinstance(st.get("history"), list) else [],
    }
