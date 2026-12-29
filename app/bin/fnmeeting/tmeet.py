"""腾讯会议（元宝纪要）客户端、登录态、同步与历史回溯调度。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .config import BIN_DIR, CFG, DATA_DIR
from .db import db_connect, kv_get, kv_set
from .report_versions import record_report_version

# 官方 tmeet CLI 自带各平台原生二进制，这里随包分发 Linux 版，
# 由服务进程直接以子进程方式调用，不依赖任何外部中转。
# 1.16.5 起每个登录用户各自连接自己的腾讯会议账号：登录态（master.key + <openid>.enc）
# 与缓存按用户隔离在 DATA_DIR/tmeet/users/<用户目录> 下，互不串号；
# 老版本单账号的登录态（DATA_DIR/tmeet/home 等）启动时自动迁给原来的绑定用户，无需重新授权。
TMEET_BIN = Path(os.environ.get("TMEET_BIN", str(BIN_DIR / "tmeet"))).resolve()

TMEET_DIR = Path(os.environ.get("TMEET_DIR", str(DATA_DIR / "tmeet"))).resolve()
TMEET_USERS_DIR = TMEET_DIR / "users"
TMEET_LOGIN_TIMEOUT = int(os.environ.get("TMEET_LOGIN_TIMEOUT", "240"))
TMEET_MIGRATION_KEY = "tmeet:migration"

# 老版本全局（单账号）目录，仅用于迁移
_TMEET_LEGACY_DIRS = {
    "home": TMEET_DIR / "home",
    "conf": TMEET_DIR / "conf",
    "xdgconf": TMEET_DIR / "xdgconf",
    "xdgdata": TMEET_DIR / "xdgdata",
    "xdgcache": TMEET_DIR / "xdgcache",
}

# 登录 / 同步 / 回溯都按用户各自进行：一个用户在授权或同步，不影响其他人
_TMEET_LOGIN_LOCK = threading.Lock()

_TMEET_LOGIN: dict[str, dict] = {}
_TMEET_SYNC_LOCKS: dict[str, threading.Lock] = {}
_TMEET_BACKFILL_LOCKS: dict[str, threading.Lock] = {}
_TMEET_LOCKS_GUARD = threading.Lock()

def _tmeet_lock(table: dict, uid: str) -> threading.Lock:
    with _TMEET_LOCKS_GUARD:
        lk = table.get(uid)
        if lk is None:
            lk = threading.Lock()
            table[uid] = lk
        return lk

def _tmeet_dir_name(uid: str) -> str:
    """uid → 目录名：可读前缀 + 哈希后缀，避免特殊字符或重名。"""
    raw = str(uid or "")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", raw)[:40] or "u"
    tail = uuid.uuid5(uuid.NAMESPACE_URL, "tmeet-user:" + raw).hex[:10]
    return f"{safe}-{tail}"

def tmeet_user_dir(uid: str) -> Path:
    return TMEET_USERS_DIR / _tmeet_dir_name(uid)

def _tk(uid: str, name: str) -> str:
    return f"tmeet:u:{uid}:{name}"

def _tget(uid: str, name: str, default: str = "") -> str:
    return kv_get(_tk(uid, name), default)

def _tset(uid: str, name: str, value) -> None:
    if uid:
        kv_set(_tk(uid, name), str(value))

def _tmeet_users() -> dict[str, str]:
    """登记过腾讯会议授权的用户 {uid: 显示名}。"""
    raw = kv_get("tmeet:users", "{}")
    try:
        d = json.loads(raw or "{}")
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(d, dict):
        return {}
    return {str(k): str(v or "") for k, v in d.items()}

def _tmeet_register_user(uid: str, name: str = "") -> None:
    if not uid:
        return
    d = _tmeet_users()
    old = d.get(uid, "")
    if uid in d and (not name or name == old):
        return
    d[uid] = name or old
    kv_set("tmeet:users", json.dumps(d, ensure_ascii=False))

def tmeet_ready() -> bool:
    try:
        return TMEET_BIN.is_file() and os.access(TMEET_BIN, os.X_OK)
    except OSError:
        return False

def _tmeet_cfg_hour() -> int:
    """同步时刻：0 点是合法值，不能写成 `int(...) or 21` 把它吃掉。"""
    try:
        h = int(CFG.get("TMEET_SYNC_HOUR", 21))
    except (TypeError, ValueError):
        h = 21
    return h if 0 <= h <= 23 else 21

def _tmeet_cfg_days() -> int:
    try:
        d = int(CFG.get("TMEET_SYNC_DAYS", 7))
    except (TypeError, ValueError):
        d = 7
    return max(1, min(400, d))

def tmeet_env(uid: str) -> dict:
    """每个用户的登录态、配置、缓存收在自己的目录下，方便随数据备份，也互不串号。"""
    base = tmeet_user_dir(uid)
    home = base / "home"
    conf = base / "conf"
    for d in (home, conf, base / "xdgconf", base / "xdgdata", base / "xdgcache"):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    e = dict(os.environ)
    e["HOME"] = str(home)
    e["TMEET_CLI_CONFIG_DIR"] = str(conf)
    e["XDG_CONFIG_HOME"] = str(base / "xdgconf")
    e["XDG_DATA_HOME"] = str(base / "xdgdata")
    e["XDG_CACHE_HOME"] = str(base / "xdgcache")
    # NAS 内网直连，别继承外层可能存在的代理
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        e.pop(k, None)
    return e

def tmeet_run(args: list[str], timeout: int = 120, uid: str = "") -> tuple[int, str, str]:
    exe = str(TMEET_BIN)
    if not tmeet_ready():
        raise RuntimeError("应用内未找到腾讯会议组件（app/bin/tmeet），请重新安装完整安装包")
    if not uid:
        raise RuntimeError("缺少用户身份，无法访问腾讯会议")
    p = subprocess.run([exe] + args, capture_output=True, text=True,
                       timeout=timeout, env=tmeet_env(uid))
    return p.returncode, p.stdout or "", p.stderr or ""

def _tmeet_parse_expire(text: str, label: str) -> tuple[str, int]:
    """从 auth status 里取某个 token 的到期时间与剩余天数。"""
    m = re.search(label + r":\s*(valid|expired|invalid)[^\n]*", text or "")
    if not m:
        return "", -1
    line = m.group(0)
    exp = ""
    me = re.search(r"expires at ([\d\-: ]+)", line)
    if me:
        exp = me.group(1).strip()
    days = -1
    md = re.search(r"remaining (\d+)d", line)
    if md:
        days = int(md.group(1))
    elif "remaining" in line:
        days = 0
    return exp, days

def tmeet_status(uid: str) -> dict:
    """当前用户的腾讯会议连接与同步概况。自动同步计划是全局配置，其它都是个人维度。"""
    info = {
        "installed": tmeet_ready(),
        "logged_in": False,
        "user_name": "",
        "openid": "",
        "access_expire": "",
        "access_days": -1,
        "refresh_expire": "",
        "refresh_days": -1,
        "auto_sync": str(CFG.get("TMEET_AUTO_SYNC", "on")).lower() not in ("off", "0", "false"),
        "sync_hour": _tmeet_cfg_hour(),
        "sync_days": _tmeet_cfg_days(),
        "last_sync": _tget(uid, "last_sync", ""),
        "last_auto": _tget(uid, "last_auto", ""),
        "backfill": {
            "state": _tget(uid, "bf_state", ""),
            "to": _tget(uid, "bf_to", ""),
            "cursor": _tget(uid, "bf_cursor", ""),
            "attempt": _tget(uid, "bf_attempt", ""),
            "scanned": int(_tget(uid, "bf_scanned", "0") or 0),
            "created": int(_tget(uid, "bf_created", "0") or 0),
        },
        "error": "",
    }
    if not info["installed"]:
        info["error"] = "未内置 tmeet 组件"
        return info
    if not uid:
        info["error"] = "缺少用户身份"
        return info
    try:
        rc, out, err = tmeet_run(["auth", "status"], 30, uid=uid)
    except Exception as e:  # noqa: BLE001
        info["error"] = str(e)
        return info
    text = (out or "") + (err or "")
    if "Logged in" not in text:
        info["error"] = (text.strip().splitlines() or [""])[-1][:200]
        return info
    info["logged_in"] = True
    m = re.search(r"OpenId:\s*(\S+)", text)
    if m:
        info["openid"] = m.group(1)
    m = re.search(r"UserName:\s*([^\n]+)", text)
    if m:
        info["user_name"] = m.group(1).strip()
    info["access_expire"], info["access_days"] = _tmeet_parse_expire(text, "AccessToken")
    info["refresh_expire"], info["refresh_days"] = _tmeet_parse_expire(text, "RefreshToken")
    return info

def _tmeet_login_get(uid: str) -> dict:
    with _TMEET_LOGIN_LOCK:
        cur = _TMEET_LOGIN.get(uid)
        if not cur:
            return {"state": "idle", "url": "", "msg": "", "started": 0, "done_at": 0}
        st = dict(cur)
    if st["state"] in ("starting", "waiting") and \
            time.time() - st["started"] > TMEET_LOGIN_TIMEOUT + 30:
        st["state"] = "failed"
        st["msg"] = "授权超时，请重新发起"
    return st

def _tmeet_login_set(uid: str, token: int, **kw) -> None:
    """只在同一个授权会话（token 相同）下更新状态，避免过期 worker 覆盖新一次授权。"""
    with _TMEET_LOGIN_LOCK:
        cur = _TMEET_LOGIN.get(uid)
        if not cur or cur.get("started") != token:
            return
        cur.update(kw)

def tmeet_login(uid: str, name: str) -> dict:
    """启动一次后台授权。返回当前状态；该用户已有授权在进行中则直接复用。"""
    if not uid:
        raise RuntimeError("缺少用户身份")
    with _TMEET_LOGIN_LOCK:
        cur = _TMEET_LOGIN.get(uid)
        if cur and cur["state"] in ("starting", "waiting") and \
                time.time() - cur["started"] < TMEET_LOGIN_TIMEOUT:
            return dict(cur)
        started = int(time.time())
        _TMEET_LOGIN[uid] = {"state": "starting", "url": "", "msg": "",
                             "started": started, "done_at": 0}
        st = dict(_TMEET_LOGIN[uid])
    threading.Thread(target=_tmeet_login_worker, args=(uid, name, started), daemon=True).start()
    return st

def tmeet_login_state(uid: str) -> dict:
    return _tmeet_login_get(uid)

def _tmeet_login_worker(uid: str, name: str, token: int) -> None:
    import queue

    deadline = time.time() + TMEET_LOGIN_TIMEOUT
    try:
        p = subprocess.Popen([str(TMEET_BIN), "auth", "login", "--no-browser"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, env=tmeet_env(uid))
    except Exception as e:  # noqa: BLE001
        _tmeet_login_set(uid, token, state="failed", msg=f"启动授权失败：{e}")
        return

    q: queue.Queue = queue.Queue()

    def _reader() -> None:
        try:
            for line in p.stdout:  # type: ignore[union-attr]
                q.put(line)
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    buf: list[str] = []
    try:
        while time.time() < deadline:
            try:
                line = q.get(timeout=1)
            except queue.Empty:
                if p.poll() is not None:
                    break
                continue
            if line is None:
                break
            s = line.strip()
            if not s:
                continue
            buf.append(s)
            if "authorize url" in s:
                url = s.split("url:", 1)[-1].strip()
                _tmeet_login_set(uid, token, state="waiting", url=url,
                                 msg="等待你在浏览器里确认授权")
            if "Login successful" in s:
                _tmeet_login_set(uid, token, msg="授权成功，正在保存登录态")
    finally:
        if p.poll() is None:
            p.kill()
        try:
            p.wait(5)
        except Exception:  # noqa: BLE001
            pass

    st = tmeet_status(uid)
    if st.get("logged_in"):
        _tset(uid, "openid", st.get("openid", ""))
        _tset(uid, "user", st.get("user_name", ""))
        _tmeet_register_user(uid, name or st.get("user_name", ""))
        _tmeet_login_set(uid, token, state="done",
                         msg="已连接：" + st.get("user_name", ""),
                         done_at=int(time.time()))
        print(f"[tmeet] 登录成功 user={st.get('user_name')} uid={uid}", flush=True)
    else:
        # tmeet 的原始输出里既有授权链接又有等待提示，链接已经放到 url 字段了，
        # 这里只保留真正有信息量的行，避免前端把整段输出原样弹出来。
        tail = [x for x in buf
                if "authorize url" not in x
                and "waiting for authorization" not in x
                and "open the following URL" not in x]
        if tail:
            reason = "授权未完成：" + " / ".join(tail[-2:])[:200]
        elif time.time() >= deadline:
            reason = f"授权超时（约 {TMEET_LOGIN_TIMEOUT // 60} 分钟），请重新点「连接腾讯会议」"
        else:
            reason = "授权没有完成，请重新点「连接腾讯会议」"
        _tmeet_login_set(uid, token, state="failed", msg=reason)
        print(f"[tmeet] 登录失败 uid={uid}: {buf[-3:]}", flush=True)

def tmeet_logout(uid: str) -> dict:
    """断开当前用户自己的腾讯会议授权。"""
    rc, out, err = tmeet_run(["auth", "logout"], 60, uid=uid)
    with _TMEET_LOGIN_LOCK:
        _TMEET_LOGIN[uid] = {"state": "idle", "url": "", "msg": "", "started": 0, "done_at": 0}
    _tset(uid, "openid", "")
    _tset(uid, "user", "")
    return {"ok": rc == 0, "output": (out or err).strip()[:300]}

def _tmeet_parties(overview: str) -> str:
    """从元宝纪要概览里取「发言人」名单。

    真实返回的分段之间**没有分隔符**，形如：
        会议主题：健康档案调阅方案研讨发言人：钱红美、尤加力、陈栗姣会议摘要：……
    所以不能一路抓到行尾，要停在下一个段标签之前。
    """
    s = (overview or "").replace("\r\n", " ")
    m = re.search(r"发言人[:：]\s*(.*?)(?=\s*(?:会议摘要|会议主题|会议结论|参会人|另需|$))", s)
    if not m:
        return ""
    return m.group(1).strip(" ｜|、，,;；")[:120]

def _tmeet_overview(overview: str) -> str:
    """给概览里的段标签补上「｜」分隔，读起来不再糊成一句。"""
    s = (overview or "").strip()
    for label in ("发言人", "会议摘要"):
        pat = re.compile(r"(?<![｜|])\s*(" + label + r"[:：])")

        def _rep(m: re.Match, _label: str = label) -> str:
            return (" " if m.start() == 0 else " ｜ ") + m.group(1)

        s = pat.sub(_rep, s)
    return s

def _tmeet_tidy_error(raw: str) -> str:
    """把 CLI 的原始报错收成一句人话。"""
    s = (raw or "").strip()
    if not s:
        return "未知错误"
    if "500246" in s or "使用次数已达上限" in s:
        return ("腾讯会议 CLI 的使用次数已达上限（error 500246），"
                "需在腾讯会议购买 AI 服务席位后才能继续拉取纪要")
    if "Please login" in s or "not logged in" in s.lower():
        return "腾讯会议登录态已失效，请重新授权"
    m = re.search(r'"message"\s*:\s*"([^"]{1,140})"', s)
    if m:
        return m.group(1)
    m2 = re.search(r"business err:\s*(\{.*)", s)
    if m2:
        return m2.group(1)[:160]
    return s.replace("\n", " ")[:160]

def _tmeet_report(overview: str, points: str, todos: list) -> str:
    """把元宝纪要的三块内容拼成与本地纪要一致的 Markdown。"""
    def clean(s: str) -> str:
        s = (s or "").replace("\r\n", "\n").strip()
        s = re.sub(r"\n*-{3,}\n*$", "", s).strip()
        return s

    overview, points = _tmeet_overview(clean(overview)), clean(points)
    parts: list[str] = []
    if overview:
        parts.append("## 会议概览\n\n" + overview)
    if points:
        parts.append("## 主要内容\n\n" + points)
    lines = []
    for t in todos or []:
        if not isinstance(t, dict):
            continue
        content = (t.get("content") or "").strip()
        if not content:
            continue
        owners = [str(o) for o in (t.get("owners") or []) if str(o).strip()]
        lines.append("- " + content + (f"（负责人：{'、'.join(owners)}）" if owners else ""))
    if lines:
        parts.append("## 待办事项\n\n" + "\n".join(lines))
    return "\n\n".join(parts).strip()

BACKFILL_QUOTA_HINT = ("使用次数", "500246", "已达上限")

def _backfill_is_quota(errors) -> bool:
    for e in errors or []:
        if any(k in str(e) for k in BACKFILL_QUOTA_HINT):
            return True
    return False

def tmeet_backfill_start(uid: str, to_day: str = "") -> dict:
    """从今天往回按 30 天一段补历史，直到 to_day（默认今年 1 月 1 日）。按用户各自推进。"""
    if not uid:
        raise RuntimeError("缺少用户身份")
    to = (to_day or "").strip()[:10] or (time.strftime("%Y") + "-01-01")
    try:
        datetime.strptime(to, "%Y-%m-%d")
    except ValueError as e:
        raise RuntimeError("回溯起点格式应为 YYYY-MM-DD") from e
    if to >= time.strftime("%Y-%m-%d"):
        raise RuntimeError("回溯起点必须早于今天")
    _tset(uid, "bf_to", to)
    _tset(uid, "bf_cursor", time.strftime("%Y-%m-%d"))
    _tset(uid, "bf_state", "running")
    _tset(uid, "bf_attempt", "")
    _tset(uid, "bf_scanned", "0")
    _tset(uid, "bf_created", "0")
    threading.Thread(target=_tmeet_backfill_worker, args=(uid,), daemon=True).start()
    return tmeet_status(uid).get("backfill") or {}

def _tmeet_backfill_worker(uid: str, max_windows: int = 4) -> None:
    """往回一段段拉；撞到该用户的每日额度就停，游标留着等明天。"""
    if not _tmeet_lock(_TMEET_BACKFILL_LOCKS, uid).acquire(blocking=False):
        return
    try:
        to = _tget(uid, "bf_to", "") or (time.strftime("%Y") + "-01-01")
        cursor = _tget(uid, "bf_cursor", "") or time.strftime("%Y-%m-%d")
        scanned = int(_tget(uid, "bf_scanned", "0") or 0)
        created = int(_tget(uid, "bf_created", "0") or 0)
        to_date = datetime.strptime(to, "%Y-%m-%d").date()
        _tset(uid, "bf_state", "running")
        for _ in range(max(1, max_windows)):
            try:
                d1 = datetime.strptime(cursor, "%Y-%m-%d").date()
            except ValueError:
                break
            d0 = max(d1 - timedelta(days=29), to_date)
            try:
                res = tmeet_sync(start_day=d0.isoformat(), end_day=d1.isoformat(),
                                 trigger="backfill", uid=uid)
            except Exception as e:  # noqa: BLE001
                _tset(uid, "bf_state", "error")
                print(f"[tmeet] 回溯失败 uid={uid} {d0}~{d1}: {e}", flush=True)
                return
            scanned += int(res.get("scanned") or 0)
            created += int(res.get("created") or 0)
            _tset(uid, "bf_scanned", scanned)
            _tset(uid, "bf_created", created)
            if _backfill_is_quota(res.get("errors") or []):
                _tset(uid, "bf_state", "quota")
                _tset(uid, "bf_cursor", d1.isoformat())
                _tset(uid, "bf_attempt", time.strftime("%Y-%m-%d"))
                print(f"[tmeet] 回溯停在 uid={uid} {d0}~{d1}：今日额度用完，明天接着来", flush=True)
                return
            if d0 <= to_date:
                _tset(uid, "bf_cursor", "")
                _tset(uid, "bf_state", "done")
                print(f"[tmeet] 回溯完成 uid={uid}，累计新增 {created} 条", flush=True)
                return
            cursor = (d0 - timedelta(days=1)).isoformat()
            _tset(uid, "bf_cursor", cursor)
    finally:
        _tmeet_lock(_TMEET_BACKFILL_LOCKS, uid).release()

def tmeet_owner(uid: str = "", name: str = "") -> tuple[str, str]:
    """老版本（单账号）时代：这个腾讯会议账号绑定的飞牛用户是谁。

    1.16.5 起登录态和同步都按用户各自进行，不再需要「认领」；
    这里仅用于启动时把老登录态迁移给原来的绑定用户，以及补齐老记录的归属人。
    """
    b_uid = kv_get("tmeet_owner_uid", "")
    b_name = kv_get("tmeet_owner_name", "")

    if not b_uid:
        try:
            with db_connect() as conn:
                row = conn.execute(
                    "SELECT owner_uid, owner_name FROM meetings"
                    " WHERE source='tmeet' AND owner_uid<>''"
                    " ORDER BY created_at ASC LIMIT 1").fetchone()
        except Exception:  # noqa: BLE001
            row = None
        if row:
            b_uid = str(row["owner_uid"] or "")
            b_name = b_name or str(row["owner_name"] or "")

    if not b_uid and uid:
        b_uid = uid
        b_name = b_name or name

    if b_uid and not b_name:
        b_name = name or kv_get("tmeet_user", "") or ("用户" + b_uid)

    if b_uid and (kv_get("tmeet_owner_uid", "") != b_uid
                  or (b_name and kv_get("tmeet_owner_name", "") != b_name)):
        kv_set("tmeet_owner_uid", b_uid)
        if b_name:
            kv_set("tmeet_owner_name", b_name)
    return b_uid, b_name

def tmeet_backfill_owner() -> int:
    """把历史上归属人为空的腾讯会议记录补成原绑定用户，幂等。"""
    uid, name = tmeet_owner()
    if not uid and not name:
        return 0
    try:
        with db_connect() as conn:
            cur = conn.execute(
                "UPDATE meetings SET owner_uid=?, owner_name=?"
                " WHERE source='tmeet' AND (owner_uid='' OR owner_name='')",
                (uid, name))
            conn.commit()
            fixed = cur.rowcount or 0
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 归属人回填失败: {e}", flush=True)
        return 0
    if fixed:
        print(f"[tmeet] 归属人回填 {fixed} 条 → {name or uid}", flush=True)
    return fixed

def tmeet_migrate_legacy() -> dict:
    """老版本单账号登录态 → 按用户隔离目录，幂等，只跑一次。

    原来的 master.key / <openid>.enc、上次同步时间、回溯游标、同步台账全部归给
    老版本绑定的那个用户，升级后不用重新授权；旧目录原地保留作回滚备份。
    """
    stats = {"skipped": False, "uid": "", "files": 0, "rows": 0}
    if kv_get(TMEET_MIGRATION_KEY, "") == "per-user-1":
        stats["skipped"] = True
        return stats
    uid, name = tmeet_owner()
    if not uid:
        # 还没有任何绑定关系（未登录过）：不写标记，下次启动再试
        return stats

    dst = tmeet_user_dir(uid)
    copied = 0
    for sub, src in _TMEET_LEGACY_DIRS.items():
        if not src.is_dir():
            continue
        try:
            files = [p for p in src.rglob("*") if p.is_file()]
        except OSError:
            files = []
        for p in files:
            try:
                target = dst / sub / p.relative_to(src)
                if target.exists():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, target)
                copied += 1
            except OSError as e:  # noqa: PERF203
                print(f"[tmeet] 迁移登录文件失败 {p}: {e}", flush=True)
    for sub in _TMEET_LEGACY_DIRS:
        try:
            (dst / sub).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    try:
        os.chmod(dst, 0o700)
    except OSError:
        pass

    # 老的全局 kv → 该用户的命名空间
    for old, new in (("tmeet_last_sync", "last_sync"), ("tmeet_last_auto", "last_auto"),
                     ("tmeet_openid", "openid"), ("tmeet_user", "user"),
                     ("tmeet_backfill_to", "bf_to"), ("tmeet_backfill_cursor", "bf_cursor"),
                     ("tmeet_backfill_state", "bf_state"),
                     ("tmeet_backfill_attempt", "bf_attempt"),
                     ("tmeet_backfill_scanned", "bf_scanned"),
                     ("tmeet_backfill_created", "bf_created")):
        val = kv_get(old, "")
        if val and not _tget(uid, new, ""):
            _tset(uid, new, val)
    _tmeet_register_user(uid, name or kv_get("tmeet_user", ""))

    # 同步台账：能对上会议记录的按会议归属人，剩下的（失败记录等）归老绑定用户
    try:
        with db_connect() as conn:
            conn.execute(
                "UPDATE tmeet_sync SET owner_uid=("
                "  SELECT m.owner_uid FROM meetings m WHERE m.id=tmeet_sync.local_id"
                ") WHERE owner_uid='' AND local_id<>'' AND EXISTS ("
                "  SELECT 1 FROM meetings m WHERE m.id=tmeet_sync.local_id"
                "  AND m.owner_uid<>'')")
            cur = conn.execute("UPDATE tmeet_sync SET owner_uid=? WHERE owner_uid=''", (uid,))
            fixed = cur.rowcount or 0
            conn.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 迁移同步台账失败: {e}", flush=True)
        fixed = 0

    kv_set(TMEET_MIGRATION_KEY, "per-user-1")
    stats.update(uid=uid, files=copied, rows=fixed)
    print(f"[tmeet] 老登录态已迁移给用户 {name or uid}：文件 {copied} 个，台账 {fixed} 行",
          flush=True)
    return stats

def tmeet_sync(days: int = 7, trigger: str = "manual", uid: str = "", name: str = "",
               start_day: str = "", end_day: str = "") -> dict:
    """拉取腾讯会议元宝纪要，按「会议号 + 纪要 ID」去重入库。

    days：最近 N 天；start_day / end_day（YYYY-MM-DD）：指定区间（同步整年用，
    前端按月分段调用，单次请求不会太长）。
    """
    if not uid:
        raise RuntimeError("缺少用户身份")
    if not _tmeet_lock(_TMEET_SYNC_LOCKS, uid).acquire(timeout=90):
        raise RuntimeError("已有同步任务在跑，请稍后")
    try:
        return _tmeet_sync_impl(days, trigger, uid, name, start_day, end_day)
    finally:
        _tmeet_lock(_TMEET_SYNC_LOCKS, uid).release()

def _tmeet_list(uid: str, start: str, end: str) -> list[dict]:
    """拉一段时间的已结束会议。列表接口分页时自动翻页，避免长区间只拿到第一页。"""
    items: list[dict] = []
    token = ""
    for _ in range(30):
        args = ["meeting", "list-ended", "--start", start, "--end", end, "--compact"]
        if token:
            args += ["--page-token", token]
        rc, out, err = tmeet_run(args, 180, uid=uid)
        if rc != 0:
            raise RuntimeError(_tmeet_tidy_error(err or out))
        try:
            payload = json.loads(out)
        except json.JSONDecodeError as e:
            raise RuntimeError("会议列表返回的不是合法 JSON：" + out[:200]) from e
        data = payload.get("data") or {}
        batch = data.get("meeting_info_list") or []
        items.extend(batch)
        token = str(data.get("next_page_token") or "").strip()
        if not token or not batch:
            break
    return items

def _tmeet_windows(start_day: str, end_day: str, step: int = 30) -> list[tuple[str, str]]:
    """把 [start_day, end_day] 切成不超过 step 天的小窗口。

    列表接口对时间跨度有上限、单页也有条数上限，整年一次查容易漏，
    拆成一段一段查最稳；每段内部还会跟 next_page_token 翻页。
    段数不宜过多：腾讯会议读纪要的额度是 20 篇/天/人，列表调用本身也会占用。
    """
    d0 = datetime.strptime(start_day, "%Y-%m-%d").date()
    d1 = datetime.strptime(end_day, "%Y-%m-%d").date()
    out: list[tuple[str, str]] = []
    cur = d0
    while cur <= d1:
        nxt = min(cur + timedelta(days=max(1, step) - 1), d1)
        out.append((cur.isoformat(), nxt.isoformat()))
        cur = nxt + timedelta(days=1)
    return out

def _tmeet_sync_impl(days: int, trigger: str, uid: str, name: str,
                     start_day: str = "", end_day: str = "") -> dict:
    if not uid:
        raise RuntimeError("缺少用户身份")
    st = tmeet_status(uid)
    if not st.get("logged_in"):
        raise RuntimeError("还没有连接腾讯会议，请先点「连接腾讯会议」")
    try:
        days = max(1, min(400, int(days or 7)))
    except (TypeError, ValueError):
        days = 7

    now = time.time()
    today = datetime.fromtimestamp(now).date()
    if start_day:
        try:
            d0 = datetime.strptime(str(start_day)[:10], "%Y-%m-%d").date()
        except ValueError as err:
            raise RuntimeError("起始日期格式应为 YYYY-MM-DD") from err
    else:
        d0 = datetime.fromtimestamp(now - days * 86400).date()
    if end_day:
        try:
            d1 = datetime.strptime(str(end_day)[:10], "%Y-%m-%d").date()
        except ValueError as err:
            raise RuntimeError("结束日期格式应为 YYYY-MM-DD") from err
    else:
        d1 = today
    d1 = min(d1, today)
    if d0 > d1:
        raise RuntimeError("起始日期晚于结束日期")

    start = d0.isoformat() + "T00:00+08:00"
    end = d1.isoformat() + "T23:59+08:00"
    if d1 == today:
        end = time.strftime("%Y-%m-%dT%H:%M+08:00", time.localtime(now))

    windows = _tmeet_windows(d0.isoformat(), d1.isoformat())
    meetings: list[dict] = []
    list_errors: list[str] = []
    for ws, we in windows:
        try:
            meetings.extend(_tmeet_list(uid, ws + "T00:00+08:00", we + "T23:59+08:00"))
        except RuntimeError as e:  # noqa: PERF203
            list_errors.append(f"{ws}~{we}: {e}")

    # 窗口边界可能重复列出同一场，按会议号去重
    seen: set[str] = set()
    uniq: list[dict] = []
    for m in meetings:
        code = str(m.get("meeting_code") or "").strip()
        if code:
            if code in seen:
                continue
            seen.add(code)
        uniq.append(m)
    meetings = uniq

    # 每个用户的同步记录只归他自己：手动 / 自动 / 回溯都按登录身份落归属
    owner_uid = uid
    owner_name = (name or _tget(uid, "user", "") or _tmeet_users().get(uid, "")
                  or ("用户" + uid))
    if name and _tget(uid, "user", "") != name:
        _tmeet_register_user(uid, name)

    result = {"scanned": len(meetings), "created": 0, "updated": 0,
              "skipped": 0, "no_minute": 0, "failed": 0, "errors": list_errors,
              "start": start, "end": end, "windows": len(windows)}

    ukey = _tmeet_dir_name(uid)
    for m in meetings:
        code = str(m.get("meeting_code") or "").strip()
        if not code:
            continue
        minute = (m.get("minutes") or [{}])[0] if m.get("minutes") else {}
        minute_id = str(minute.get("minute_id") or "").strip()
        if not minute_id:
            result["no_minute"] += 1
            continue
        start_ts = _tmeet_ts(m.get("start_time")) or 0
        base_key = f"{code}:{minute_id}"
        # 按用户隔离幂等键：同一个人同一场会只入库一次，不同用户在同一场会各自入库
        sync_key = f"{ukey}:{base_key}"

        with db_connect() as conn:
            done = conn.execute("SELECT local_id FROM tmeet_sync WHERE sync_key=?",
                                (sync_key,)).fetchone()
            if not done:
                # 老版本单账号的台账键没有用户前缀，按归属人认领，避免重复入库
                done = conn.execute(
                    "SELECT local_id FROM tmeet_sync WHERE sync_key=? AND owner_uid=?",
                    (base_key, uid)).fetchone()
            exists = bool(done and done["local_id"] and conn.execute(
                "SELECT 1 FROM meetings WHERE id=?", (done["local_id"],)).fetchone())
        if exists:
            result["skipped"] += 1
            continue

        rc, out2, err2 = tmeet_run(["minutes", "get", "--meeting-code", code], 120, uid=uid)
        if rc != 0:
            result["failed"] += 1
            raw = (err2 or out2).strip()
            tail = _tmeet_tidy_error(raw)
            result["errors"].append(f"{m.get('subject') or code}: {tail}")
            with db_connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO tmeet_sync (sync_key, meeting_code, minute_id,"
                    " subject, start_ts, local_id, status, error, synced_at, owner_uid)"
                    " VALUES (?,?,?,?,?,'','failed',?,?,?)",
                    (sync_key, code, minute_id, str(m.get("subject") or ""),
                     start_ts, (tail + "｜原始: " + raw.replace("\n", " "))[:500],
                     int(time.time()), owner_uid))
                conn.commit()
            continue
        try:
            mp = json.loads(out2)
            item = (mp.get("data") or {}).get("minutes") or []
            if not item:
                raise ValueError("返回里没有纪要内容")
            one = item[0]
        except Exception as e:  # noqa: BLE001
            result["failed"] += 1
            result["errors"].append(f"{m.get('subject') or code}: {str(e)[:160]}")
            continue

        overview = str(one.get("overview") or "")
        points = str(one.get("summary_points") or "")
        todos = one.get("todos") or []
        subject = str(m.get("subject") or one.get("subject") or "腾讯会议").strip()
        report = _tmeet_report(overview, points, todos)
        if not report:
            result["no_minute"] += 1
            continue

        parties = _tmeet_parties(overview)

        end_ts = _tmeet_ts(m.get("end_time")) or 0
        duration = max(0, end_ts - start_ts) if (start_ts and end_ts) else 0
        # 必须用纯 UUID：详情/更新等路由的正则只认 36 位 uuid，带前缀会 404
        mid = str(uuid.uuid5(uuid.NAMESPACE_URL, "tmeet:" + sync_key))
        created = _tmeet_ts(one.get("created_at")) or start_ts or int(time.time())

        with db_connect() as conn:
            row = conn.execute("SELECT id FROM meetings WHERE id=?", (mid,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE meetings SET title=?, report=?, todos=?, parties=?,"
                    " duration=?, status='done', error='', source='tmeet', source_ref=?,"
                    " owner_uid=CASE WHEN owner_uid='' THEN ? ELSE owner_uid END,"
                    " owner_name=CASE WHEN owner_name='' THEN ? ELSE owner_name END"
                    " WHERE id=?",
                    (subject, report, json.dumps(todos, ensure_ascii=False),
                     parties, duration, code, owner_uid, owner_name, mid))
                result["updated"] += 1
            else:
                conn.execute(
                    "INSERT INTO meetings (id, title, project, level, created_at, status,"
                    " audio_file, transcript, report, error, owner_uid, owner_name,"
                    " speaker_map, live_text, duration, spk_auto, source, source_ref,"
                    " todos, parties)"
                    " VALUES (?,?,'','',?,'done','','',?,'',?,?,'{}','',?,'{}','tmeet',?,?,?)",
                    (mid, subject, created, report, owner_uid, owner_name,
                     duration, code, json.dumps(todos, ensure_ascii=False), parties))
                result["created"] += 1
            conn.execute(
                "INSERT OR REPLACE INTO tmeet_sync (sync_key, meeting_code, minute_id,"
                " subject, start_ts, local_id, status, error, synced_at, owner_uid)"
                " VALUES (?,?,?,?,?,?,'ok','',?,?)",
                (sync_key, code, minute_id, subject, start_ts, mid, int(time.time()), owner_uid))
            conn.commit()
        # 纪要版本记录：腾讯会议同步进来的纪要同样留版本（正文没变不会重复记）
        record_report_version(mid, report, "tmeet", actor_uid=owner_uid,
                              actor_name=owner_name)

    _tset(uid, "last_sync", time.strftime("%Y-%m-%d %H:%M:%S"))
    if trigger == "auto":
        _tset(uid, "last_auto", time.strftime("%Y-%m-%d"))
    result["ok"] = True
    result["owner_uid"] = owner_uid
    print(f"[tmeet] 同步完成 uid={uid} trigger={trigger} {result}", flush=True)
    return result

def _tmeet_ts(value) -> int:
    """tmeet 返回的时间是 RFC3339（UTC 或带 +08:00），统一转成本地时间戳。"""
    s = str(value or "").strip()
    if not s:
        return 0
    try:
        from datetime import datetime
        s2 = s.replace("Z", "+00:00")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", s2):
            s2 += ":00+08:00"
        if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?", s2):
            fmt = "%Y-%m-%d %H:%M:%S" if s2.count(":") == 2 else "%Y-%m-%d %H:%M"
            return int(datetime.strptime(s2, fmt).timestamp())
        return int(datetime.fromisoformat(s2).timestamp())
    except Exception:  # noqa: BLE001
        return 0

def _tmeet_auto_user(uid: str, name: str) -> None:
    """单个用户的每日自动同步（独立线程，互不阻塞）。"""
    try:
        today = time.strftime("%Y-%m-%d")
        if _tget(uid, "last_auto", "") == today:
            return
        st = tmeet_status(uid)
        if not st.get("logged_in"):
            return
        tmeet_sync(days=_tmeet_cfg_days(), trigger="auto", uid=uid, name=name)
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 自动同步失败 uid={uid}: {e}", flush=True)

def _tmeet_backfill_tick(uid: str, today: str) -> None:
    """单个用户的历史回溯推进（额度撞上限后隔天自动接着走）。"""
    try:
        bf = _tget(uid, "bf_state", "")
        if bf not in ("quota", "running"):
            return
        if bf == "quota" and _tget(uid, "bf_attempt", "") == today:
            return
        if bf == "quota":
            _tset(uid, "bf_attempt", today)
        _tmeet_backfill_worker(uid)
    except Exception as e:  # noqa: BLE001
        print(f"[tmeet] 回溯推进失败 uid={uid}: {e}", flush=True)

def tmeet_scheduler() -> None:
    """每天到点给每个已连接的用户各自动同步一次；服务晚启动错过时间也会补跑。"""
    time.sleep(20)
    while True:
        try:
            auto = str(CFG.get("TMEET_AUTO_SYNC", "on")).lower()
            if auto in ("off", "0", "false"):
                time.sleep(300)
                continue
            hour = _tmeet_cfg_hour()
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            users = _tmeet_users()
            for uid, name in list(users.items()):
                if not uid:
                    continue
                # 到点且今天还没自动同步过、且当前没有同步任务在跑
                if now.tm_hour >= hour and _tget(uid, "last_auto", "") != today \
                        and not _tmeet_lock(_TMEET_SYNC_LOCKS, uid).locked():
                    threading.Thread(target=_tmeet_auto_user, args=(uid, name),
                                     daemon=True).start()
                # 历史回溯：额度按自然日重置，撞过上限的隔天自动接着往回走
                if _tget(uid, "bf_state", "") in ("quota", "running") \
                        and not _tmeet_lock(_TMEET_BACKFILL_LOCKS, uid).locked():
                    threading.Thread(target=_tmeet_backfill_tick, args=(uid, today),
                                     daemon=True).start()
        except Exception as e:  # noqa: BLE001
            print(f"[tmeet] 自动同步巡检失败: {e}", flush=True)
        time.sleep(300)
