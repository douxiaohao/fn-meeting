"""外部账号密码登录核心：密码哈希、账号/会话管理、锁定限流、审计与网关设置。

仅使用标准库。本模块不涉及 HTTP，供 api_accounts / api_base / external 调用；
所有写库操作都通过参数化 SQL，审计记录绝不包含密码、哈希或会话令牌。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque

from .config import UPLOAD_DIR
from .db import db_connect, kv_get, kv_set
from .users import _known_user_names

COOKIE_NAME = "fnm_sid"
SESSION_IDLE_SECONDS = 12 * 3600
SESSION_ABS_MAX_SECONDS = 7 * 86400
SESSION_TOUCH_INTERVAL = 300
LOCK_FAIL_LIMIT = 5
LOCK_BASE_SECONDS = 15 * 60
LOCK_MAX_SECONDS = 3600
AUDIT_KEEP_ROWS = 5000
AUDIT_KEEP_SECONDS = 90 * 86400

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_WEAK_PASSWORDS = {
    "12345678", "123456789", "1234567890", "password", "password1", "password123",
    "pa55word", "passw0rd", "qwerty123", "qwertyuiop", "abc12345", "abcd1234",
    "11111111", "00000000", "88888888", "66666666", "12341234", "11223344",
    "a12345678", "a123456789", "admin123", "admin1234", "admin12345", "admin@123",
    "welcome1", "iloveyou", "1q2w3e4r", "1qaz2wsx", "qwe12345", "asd12345",
    "meeting123", "letmein1", "changeme", "root1234", "test1234",
}
RESERVED_UIDS = {"", "local", "unknown"}

# scrypt 参数：单次约 16MB 内存、几十毫秒；允许测试通过环境变量降低开销
try:
    _SCRYPT_LOG_N = int(os.environ.get("FNM_SCRYPT_N", "16384") or 16384)
except ValueError:
    _SCRYPT_LOG_N = 16384
_SCRYPT_N = 16384 if _SCRYPT_LOG_N < 1024 else _SCRYPT_LOG_N
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32

_HASH_LOCK = threading.Lock()
_HASH_SEM = threading.Semaphore(int(os.environ.get("FNM_HASH_CONCURRENCY", "4") or 4))
_FAKE_HASH: str | None = None
_AUDIT_COUNTER = 0
_AUDIT_LOCK = threading.Lock()
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[tuple[str, str], deque] = {}

# 每 IP 限流：登录 10 分钟 20 次；认证相关接口 10 分钟 100 次；设备令牌 10 分钟 240 次
RATE_RULES = {
    "login": (20, 600),
    "auth": (100, 600),
    "device": (240, 600),
}


class AuthError(Exception):
    """带状态码与业务 code 的认证/账号管理错误，由 HTTP 层转成 JSON 响应。"""

    def __init__(self, detail: str, status: int = 400, code: str = "",
                 extra: dict | None = None):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.code = code
        self.extra = extra or {}


class RateLimitError(AuthError):
    def __init__(self, retry_after: int):
        super().__init__("请求过于频繁，请稍后再试", 429, "rate_limited",
                         {"retry_after": max(1, int(retry_after))})
        self.retry_after = max(1, int(retry_after))


# ---------------------------------------------------------------- 密码哈希

def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          dklen=dklen, maxmem=256 * 1024 * 1024)


def hash_password(password: str) -> str:
    """生成 `scrypt$n$r$p$base64(salt)$base64(hash)`，明文不落库。"""
    salt = secrets.token_bytes(16)
    with _HASH_SEM:
        dk = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_DKLEN)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64e(salt)}${_b64e(dk)}"


def _parse_hash(stored: str) -> tuple[int, int, int, bytes, bytes] | None:
    try:
        parts = str(stored or "").split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return None
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt, dk = _b64d(parts[4]), _b64d(parts[5])
        if n < 1024 or n > (1 << 20) or r < 1 or r > 64 or p < 1 or p > 16:
            return None
        if len(salt) < 8 or len(dk) < 16:
            return None
        return n, r, p, salt, dk
    except Exception:  # noqa: BLE001
        return None


def password_needs_rehash(stored: str) -> bool:
    parsed = _parse_hash(stored)
    if not parsed:
        return True
    n, r, p, _, _ = parsed
    return (n, r, p) != (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P)


def verify_password(password: str, stored: str) -> bool:
    parsed = _parse_hash(stored)
    if not parsed:
        return False
    n, r, p, salt, want = parsed
    try:
        with _HASH_SEM:
            got = _scrypt(password, salt, n, r, p, len(want))
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(got, want)


def _fake_hash() -> str:
    global _FAKE_HASH
    with _HASH_LOCK:
        if _FAKE_HASH is None:
            _FAKE_HASH = hash_password("fnm-placeholder-password-not-real")
        return _FAKE_HASH


def verify_dummy(password: str) -> None:
    """用户不存在时也跑一次同样代价的 scrypt，避免通过响应时间枚举用户名。"""
    verify_password(password, _fake_hash())


def validate_password(password: str, username: str = "") -> str:
    """密码策略校验；通过返回空串，否则返回错误文案。"""
    pw = str(password or "")
    if len(pw) < 8:
        return "密码至少 8 位"
    if len(pw) > 128:
        return "密码不能超过 128 位"
    if any(ord(c) < 32 or ord(c) == 127 for c in pw):
        return "密码不能包含控制字符"
    if username and pw.strip().lower() == str(username).strip().lower():
        return "密码不能与用户名相同"
    if pw.strip().lower() in _WEAK_PASSWORDS:
        return "密码过于简单，请换一个更复杂的密码"
    return ""


def validate_username(username: str) -> str:
    u = str(username or "")
    if not _USERNAME_RE.match(u):
        return "用户名需为 3~32 位字母、数字、下划线、点或连字符"
    return ""


def normalize_linked_uid(uid) -> str:
    s = str(uid or "").strip()
    if not s:
        return ""
    if len(s) > 64:
        raise AuthError("关联的 NAS 账号标识过长")
    if s.lower() in RESERVED_UIDS:
        raise AuthError("不能关联到保留标识")
    if s.lower().startswith("ext:"):
        raise AuthError("不能关联到其他外部账号")
    return s


def generate_password(length: int = 16) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789!@#%+-_"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(max(10, length)))
        if validate_password(pw):
            continue
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw)):
            return pw


# ---------------------------------------------------------------- 限流

def check_rate(ip: str, bucket: str = "login") -> None:
    """内存滑动窗口限流；超限抛出 RateLimitError（带 Retry-After）。"""
    limit, window = RATE_RULES.get(bucket, RATE_RULES["auth"])
    key = (str(ip or "unknown"), bucket)
    now = time.time()
    with _RATE_LOCK:
        q = _RATE_BUCKETS.get(key)
        if q is None:
            q = deque()
            _RATE_BUCKETS[key] = q
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            retry = int(window - (now - q[0])) + 1
            raise RateLimitError(retry)
        q.append(now)
        # 防止内存无限增长：桶数量过多时清理完全过期的桶
        if len(_RATE_BUCKETS) > 2000:
            stale = [k for k, dq in _RATE_BUCKETS.items()
                     if not dq or now - dq[-1] > window]
            for k in stale:
                _RATE_BUCKETS.pop(k, None)


def reset_rate_limits() -> None:
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


# ---------------------------------------------------------------- 审计

def audit(action: str, ok: bool = True, account_id: int = 0, username: str = "",
          ip: str = "", ua: str = "", detail: str = "") -> None:
    """写一条认证审计流水；绝不写入密码、哈希或令牌。"""
    global _AUDIT_COUNTER
    now = int(time.time())
    try:
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO auth_audit (ts, account_id, username, action, ok, ip, ua, detail)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (now, int(account_id or 0), str(username or "")[:64], str(action or "")[:40],
                 1 if ok else 0, str(ip or "")[:64], str(ua or "")[:200], str(detail or "")[:200]))
        with _AUDIT_LOCK:
            _AUDIT_COUNTER += 1
            do_trim = (_AUDIT_COUNTER % 25 == 0)
        if do_trim:
            trim_audit()
    except Exception as e:  # noqa: BLE001
        print(f"[auth] audit failed: {e}", flush=True)


def trim_audit() -> None:
    try:
        cutoff = int(time.time()) - AUDIT_KEEP_SECONDS
        with db_connect() as conn:
            conn.execute("DELETE FROM auth_audit WHERE ts<?", (cutoff,))
            conn.execute(
                "DELETE FROM auth_audit WHERE id NOT IN"
                " (SELECT id FROM auth_audit ORDER BY id DESC LIMIT ?)",
                (AUDIT_KEEP_ROWS,))
    except Exception:  # noqa: BLE001
        pass


def list_audit(account_id: int | None = None, limit: int = 50) -> list[dict]:
    limit = max(1, min(200, int(limit or 50)))
    sql = "SELECT id, ts, account_id, username, action, ok, ip, ua, detail FROM auth_audit"
    args: list = []
    if account_id:
        sql += " WHERE account_id=?"
        args.append(int(account_id))
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with db_connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


# ---------------------------------------------------------------- 账号读取

def _public(row) -> dict:
    d = dict(row) if row is not None else {}
    d.pop("password_hash", None)
    if "is_admin" in d:
        d["is_admin"] = bool(d["is_admin"])
    if "enabled" in d:
        d["enabled"] = bool(d["enabled"])
    if "must_change_password" in d:
        d["must_change_password"] = bool(d["must_change_password"])
    if "locked_until" in d:
        d["locked_until"] = int(d.get("locked_until") or 0)
        d["locked"] = d["locked_until"] > int(time.time())
    return d


def get_account(account_id: int):
    with db_connect() as conn:
        row = conn.execute("SELECT * FROM auth_accounts WHERE id=?",
                           (int(account_id),)).fetchone()
    return dict(row) if row else None


def get_account_by_username(username: str):
    with db_connect() as conn:
        row = conn.execute("SELECT * FROM auth_accounts WHERE username=? COLLATE NOCASE",
                           (str(username or "").strip(),)).fetchone()
    return dict(row) if row else None


def effective_uid(account) -> str:
    linked = str(account.get("linked_uid") or "")
    return linked or ("ext:%s" % account["id"])


def _data_counts(conn, uid: str) -> dict:
    out = {}
    for table, where in (
        ("meetings", "owner_uid=?"),
        ("voiceprints", "owner_uid=?"),
        ("vp_matches", "owner_uid=?"),
        ("ai_calls", "owner_uid=?"),
        ("tmeet_sync", "owner_uid=?"),
    ):
        try:
            out[table] = int(conn.execute(
                f"SELECT COUNT(*) c FROM {table} WHERE {where}", (uid,)).fetchone()["c"])
        except Exception:  # noqa: BLE001
            out[table] = 0
    return out


def _linked_names() -> dict[str, str]:
    return _known_user_names()


def list_accounts() -> list[dict]:
    nas_names = _linked_names()
    now = int(time.time())
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM auth_accounts ORDER BY id ASC").fetchall()
        linked = {str(r["linked_uid"] or ""): r["id"] for r in rows}
        items = []
        for r in rows:
            d = _public(r)
            uid = effective_uid(d)
            d["effective_uid"] = uid
            d["linked_name"] = nas_names.get(uid, "") if d["linked_uid"] else ""
            d["active_sessions"] = int(conn.execute(
                "SELECT COUNT(*) c FROM auth_sessions WHERE account_id=? AND revoked=0"
                " AND expires_at>? AND idle_expires_at>?",
                (d["id"], now, now)).fetchone()["c"])
            d["data_counts"] = _data_counts(conn, uid)
            ext = f"ext:{d['id']}"
            d["ext_counts"] = _data_counts(conn, ext) if d["linked_uid"] else d["data_counts"]
            d["linked_locked"] = bool(d["linked_uid"] and d["linked_uid"] in linked
                                      and linked[d["linked_uid"]] != d["id"])
            items.append(d)
    return items


def nas_users() -> list[dict]:
    """可选作关联目标的 NAS 账号：登录名注册表 + 各业务表里出现过的 owner_uid。"""
    names = _known_user_names()
    uids: dict[str, dict] = {}
    for uid, name in names.items():
        if uid and uid not in RESERVED_UIDS and not uid.startswith("ext:"):
            uids[uid] = {"uid": uid, "name": name or ""}
    try:
        with db_connect() as conn:
            for table in ("meetings", "voiceprints", "ai_calls", "tmeet_sync"):
                try:
                    rows = conn.execute(
                        f"SELECT DISTINCT owner_uid FROM {table}").fetchall()
                except Exception:  # noqa: BLE001
                    continue
                for r in rows:
                    uid = str(r["owner_uid"] or "")
                    if (not uid or uid in RESERVED_UIDS or uid.startswith("ext:")
                            or uid in uids):
                        continue
                    uids[uid] = {"uid": uid, "name": ""}
            accounts = conn.execute(
                "SELECT id, linked_uid FROM auth_accounts WHERE linked_uid<>''").fetchall()
            linked = {str(r["linked_uid"]): int(r["id"]) for r in accounts}
            for uid in linked:
                if uid not in uids and uid not in RESERVED_UIDS and not uid.startswith("ext:"):
                    uids[uid] = {"uid": uid, "name": names.get(uid, "")}
            out = []
            for uid, item in uids.items():
                item["name"] = item["name"] or names.get(uid, "")
                item["linked_account_id"] = linked.get(uid, 0)
                out.append(item)
    except Exception:  # noqa: BLE001
        out = [{"uid": u, "name": n or "", "linked_account_id": 0}
               for u, n in uids.items()]
    out.sort(key=lambda x: (x["name"] or x["uid"]))
    return out


def _count_enabled_admins(conn, exclude_id: int = 0) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) c FROM auth_accounts WHERE is_admin=1 AND enabled=1 AND id<>?",
        (int(exclude_id or 0),)).fetchone()["c"])


def _check_unique_linked(conn, linked_uid: str, exclude_id: int = 0) -> None:
    if not linked_uid:
        return
    row = conn.execute(
        "SELECT id, username FROM auth_accounts WHERE linked_uid=? AND id<>?",
        (linked_uid, int(exclude_id or 0))).fetchone()
    if row:
        raise AuthError(f"该 NAS 账号已关联到本地账号「{row['username']}」（仅支持 1:1）",
                        409, "linked_conflict")


def _name_for_linked(linked_uid: str) -> str:
    if not linked_uid:
        return ""
    return _known_user_names().get(linked_uid, "") or ""


# ---------------------------------------------------------------- 账号管理

def create_account(username: str, display_name: str = "", password: str = "",
                   is_admin: bool = False, linked_uid: str = "",
                   must_change_password: bool = False, actor: str = "",
                   ip: str = "", ua: str = "") -> tuple[dict, str]:
    """新建本地账号；password 为空则随机生成并在返回值里一次性给出。"""
    username = str(username or "").strip()
    err = validate_username(username)
    if err:
        raise AuthError(err, 400, "bad_username")
    linked = normalize_linked_uid(linked_uid)
    display = str(display_name or "").strip()
    if len(display) > 64:
        raise AuthError("显示名不能超过 64 个字符")
    generated = False
    pw = str(password or "")
    if not pw:
        pw = generate_password()
        # 初始密码是系统随机生成的，无论管理员是否勾选都要求首次登录改密
        must_change_password = True
        generated = True
    err = validate_password(pw, username)
    if err:
        raise AuthError(err, 400, "weak_password")
    if not display:
        display = _name_for_linked(linked) or username
    pw_hash = hash_password(pw)
    now = int(time.time())
    try:
        with db_connect() as conn:
            dup = conn.execute(
                "SELECT 1 FROM auth_accounts WHERE username=? COLLATE NOCASE",
                (username,)).fetchone()
            if dup:
                raise AuthError("用户名已存在", 409, "username_exists")
            _check_unique_linked(conn, linked)
            cur = conn.execute(
                "INSERT INTO auth_accounts"
                " (username, display_name, password_hash, is_admin, linked_uid, enabled,"
                "  must_change_password, created_at, updated_at, created_by)"
                " VALUES (?,?,?,?,?,1,?,?,?,?)",
                (username, display, pw_hash, 1 if is_admin else 0, linked,
                 1 if must_change_password else 0, now, now, str(actor or "")[:64]))
            new_id = int(cur.lastrowid)
    except sqlite3.IntegrityError as e:
        msg = "用户名已存在" if "username" in str(e).lower() else "该 NAS 账号已被关联"
        raise AuthError(msg, 409, "conflict") from e
    audit("account_create", True, new_id, username, ip, ua,
          f"admin={is_admin} linked={linked or '-'}")
    acc = get_account(new_id)
    return _public(acc), (pw if generated else "")


def _has_ext_data(conn, account_id: int) -> dict:
    return _data_counts(conn, f"ext:{int(account_id)}")


def _merge_ext_data(conn, account_id: int, target_uid: str) -> None:
    src = f"ext:{int(account_id)}"
    if src == target_uid or not target_uid:
        return
    for table in ("meetings", "voiceprints", "vp_matches", "ai_calls", "tmeet_sync"):
        conn.execute(f"UPDATE {table} SET owner_uid=? WHERE owner_uid=?", (target_uid, src))


def update_account(account_id: int, payload: dict, actor: str = "",
                   actor_account_id: int = 0, ip: str = "", ua: str = "") -> tuple[dict, bool]:
    """更新账号；返回 (账号, 是否已合并独立数据)。"""
    aid = int(account_id)
    acc = get_account(aid)
    if not acc:
        raise AuthError("账号不存在", 404, "not_found")
    old_linked = str(acc.get("linked_uid") or "")
    old_admin = bool(acc.get("is_admin"))
    old_enabled = bool(acc.get("enabled"))
    new_display = str(payload.get("display_name", acc.get("display_name") or "") or "").strip()
    if len(new_display) > 64:
        raise AuthError("显示名不能超过 64 个字符")
    new_admin = bool(payload.get("is_admin", old_admin))
    new_enabled = bool(payload.get("enabled", old_enabled))
    if "linked_uid" in payload:
        new_linked = normalize_linked_uid(payload.get("linked_uid"))
    else:
        new_linked = old_linked
    new_must = bool(payload.get("must_change_password", acc.get("must_change_password")))
    merge_data = bool(payload.get("merge_data"))
    if actor_account_id and int(actor_account_id) == aid and old_admin and not new_admin:
        raise AuthError("不能取消自己的管理员身份（避免把自己锁在门外）", 400, "self_demote")
    if actor_account_id and int(actor_account_id) == aid and old_enabled and not new_enabled:
        raise AuthError("不能停用当前登录的账号", 400, "self_disable")
    revoked = False
    merged = False
    with db_connect() as conn:
        if old_admin and old_enabled and (not new_admin or not new_enabled):
            if _count_enabled_admins(conn, exclude_id=aid) < 1:
                raise AuthError("至少需要保留一个启用状态的管理员", 400, "last_admin")
        _check_unique_linked(conn, new_linked, exclude_id=aid)
        if new_linked != old_linked:
            if new_linked and not old_linked:
                counts = _has_ext_data(conn, aid)
                total = sum(counts.values())
                if total:
                    if not merge_data:
                        raise AuthError(
                            "该账号已有独立数据，关联后需要确认是否合并到目标 NAS 账号",
                            409, "needs_merge", {"counts": counts})
                    _merge_ext_data(conn, aid, new_linked)
                    merged = True
            # 关联变化后生效 uid 会变，必须踢掉旧会话重新登录
            conn.execute("UPDATE auth_sessions SET revoked=1 WHERE account_id=?", (aid,))
            revoked = True
        if not new_display:
            new_display = _name_for_linked(new_linked) or acc["username"]
        now = int(time.time())
        conn.execute(
            "UPDATE auth_accounts SET display_name=?, is_admin=?, enabled=?, linked_uid=?,"
            " must_change_password=?, updated_at=? WHERE id=?",
            (new_display, 1 if new_admin else 0, 1 if new_enabled else 0, new_linked,
             1 if new_must else 0, now, aid))
        if old_enabled and not new_enabled:
            conn.execute("UPDATE auth_sessions SET revoked=1 WHERE account_id=?", (aid,))
            conn.execute("UPDATE api_tokens SET revoked=1 WHERE account_id=? AND revoked=0",
                         (aid,))
            revoked = True
    changes = []
    if old_admin != new_admin:
        changes.append(f"admin={new_admin}")
    if old_enabled != new_enabled:
        changes.append(f"enabled={new_enabled}")
    if old_linked != new_linked:
        changes.append(f"link={old_linked or '-'}->{new_linked or '-'}")
        audit("link_change", True, aid, acc["username"], ip, ua,
              f"{old_linked or '-'}->{new_linked or '-'} merged={merged}")
    if new_display != acc.get("display_name"):
        changes.append("display_name")
    if old_enabled and not new_enabled:
        audit("account_disable", True, aid, acc["username"], ip, ua, f"by={actor}")
    audit("account_update", True, aid, acc["username"], ip, ua,
          " ".join(changes) + (f" by={actor}" if actor else ""))
    if revoked:
        audit("session_revoke", True, aid, acc["username"], ip, ua, "account_update")
    return _public(get_account(aid)), merged


def reset_password(account_id: int, actor: str = "", must_change: bool = True,
                   ip: str = "", ua: str = "") -> dict:
    """管理员重置密码：生成随机临时密码，吊销该账号全部会话。"""
    aid = int(account_id)
    acc = get_account(aid)
    if not acc:
        raise AuthError("账号不存在", 404, "not_found")
    pw = generate_password()
    pw_hash = hash_password(pw)
    now = int(time.time())
    with db_connect() as conn:
        conn.execute(
            "UPDATE auth_accounts SET password_hash=?, must_change_password=?,"
            " failed_count=0, locked_until=0, updated_at=? WHERE id=?",
            (pw_hash, 1 if must_change else 0, now, aid))
        conn.execute("UPDATE auth_sessions SET revoked=1 WHERE account_id=?", (aid,))
        # 管理员重置密码属于凭据轮换：已配对的设备令牌一并作废，需要重新生成
        conn.execute("UPDATE api_tokens SET revoked=1 WHERE account_id=? AND revoked=0",
                     (aid,))
    audit("password_reset", True, aid, acc["username"], ip, ua, f"by={actor}")
    audit("session_revoke", True, aid, acc["username"], ip, ua, "password_reset")
    audit("token_revoke", True, aid, acc["username"], ip, ua, "password_reset")
    return {"ok": True, "id": aid, "username": acc["username"], "password": pw,
            "must_change_password": bool(must_change)}


def delete_account(account_id: int, delete_data: bool = False, actor: str = "",
                   ip: str = "", ua: str = "", actor_account_id: int = 0) -> dict:
    """删除本地账号；已关联账号不动 NAS 数据；未关联账号有数据时需显式 delete_data。"""
    aid = int(account_id)
    acc = get_account(aid)
    if not acc:
        raise AuthError("账号不存在", 404, "not_found")
    if actor_account_id and int(actor_account_id) == aid:
        raise AuthError("不能删除当前登录的账号", 400, "self_delete")
    linked = str(acc.get("linked_uid") or "")
    deleted_data = {}
    files: list[str] = []
    with db_connect() as conn:
        if acc.get("is_admin") and acc.get("enabled"):
            if _count_enabled_admins(conn, exclude_id=aid) < 1:
                raise AuthError("至少需要保留一个启用状态的管理员", 400, "last_admin")
        counts = _has_ext_data(conn, aid)
        total = sum(counts.values())
        if total and not linked:
            if not delete_data:
                raise AuthError(
                    "该账号名下仍有独立数据，删除前请确认是否一并删除这些数据",
                    409, "needs_delete_data", {"counts": counts})
            uid = f"ext:{aid}"
            for r in conn.execute(
                    "SELECT audio_file FROM meetings WHERE owner_uid=? AND audio_file<>''",
                    (uid,)):
                files.append(str(r["audio_file"]))
            for table in ("meetings", "voiceprints", "vp_matches", "ai_calls", "tmeet_sync"):
                conn.execute(f"DELETE FROM {table} WHERE owner_uid=?", (uid,))
            deleted_data = counts
        conn.execute("DELETE FROM auth_sessions WHERE account_id=?", (aid,))
        conn.execute("DELETE FROM api_tokens WHERE account_id=?", (aid,))
        conn.execute("DELETE FROM auth_accounts WHERE id=?", (aid,))
    if files:
        upload_root = UPLOAD_DIR.resolve()
        for name in files:
            try:
                base = os.path.basename(name)
                fp = (upload_root / base).resolve()
                if fp.parent == upload_root and fp.is_file():
                    fp.unlink()
            except OSError:
                pass
    audit("account_delete", True, aid, acc["username"], ip, ua,
          f"by={actor} linked={linked or '-'} data={bool(deleted_data)}")
    return {"ok": True, "id": aid, "deleted_data": deleted_data}


def revoke_account_sessions(account_id: int, actor: str = "", ip: str = "",
                            ua: str = "") -> dict:
    aid = int(account_id)
    acc = get_account(aid)
    if not acc:
        raise AuthError("账号不存在", 404, "not_found")
    with db_connect() as conn:
        cur = conn.execute(
            "UPDATE auth_sessions SET revoked=1 WHERE account_id=? AND revoked=0", (aid,))
        n = cur.rowcount if cur.rowcount is not None else 0
    audit("session_revoke", True, aid, acc["username"], ip, ua, f"manual by={actor}")
    return {"ok": True, "revoked": int(n)}


def unlock_account(account_id: int, actor: str = "", ip: str = "", ua: str = "") -> dict:
    aid = int(account_id)
    acc = get_account(aid)
    if not acc:
        raise AuthError("账号不存在", 404, "not_found")
    with db_connect() as conn:
        conn.execute(
            "UPDATE auth_accounts SET failed_count=0, locked_until=0, updated_at=?"
            " WHERE id=?", (int(time.time()), aid))
    audit("account_update", True, aid, acc["username"], ip, ua, f"unlock by={actor}")
    return {"ok": True, "id": aid}


# ---------------------------------------------------------------- 会话

def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def create_session(account_id: int, ip: str = "", ua: str = "",
                   now: int | None = None) -> tuple[str, str]:
    """新建会话，返回 (明文令牌, CSRF 令牌)；数据库只保存令牌的 SHA-256。"""
    now = int(time.time()) if now is None else int(now)
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    th = _token_hash(token)
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO auth_sessions"
            " (token_hash, account_id, csrf_token, created_at, last_seen_at,"
            "  expires_at, idle_expires_at, ip, user_agent, revoked)"
            " VALUES (?,?,?,?,?,?,?,?,?,0)",
            (th, int(account_id), csrf, now, now,
             now + SESSION_ABS_MAX_SECONDS, now + SESSION_IDLE_SECONDS,
             str(ip or "")[:64], str(ua or "")[:200]))
        _cleanup_sessions_conn(conn, now)
    return token, csrf


def _cleanup_sessions_conn(conn, now: int) -> None:
    try:
        conn.execute(
            "DELETE FROM auth_sessions WHERE expires_at<? OR"
            " (revoked=1 AND last_seen_at<?)", (now - 86400 * 7, now - 86400))
    except Exception:  # noqa: BLE001
        pass


def resolve_session(token: str, touch: bool = True, now: int | None = None):
    """校验会话令牌；有效返回 {token_hash, account, session}，否则 None。"""
    if not token or len(token) > 256:
        return None
    now = int(time.time()) if now is None else int(now)
    th = _token_hash(token)
    try:
        with db_connect() as conn:
            row = conn.execute(
                "SELECT s.*, a.username, a.display_name, a.is_admin, a.linked_uid,"
                " a.enabled, a.must_change_password"
                " FROM auth_sessions s JOIN auth_accounts a ON a.id=s.account_id"
                " WHERE s.token_hash=?", (th,)).fetchone()
            if not row:
                return None
            if int(row["revoked"] or 0) or not int(row["enabled"] or 0):
                return None
            if int(row["expires_at"] or 0) <= now or int(row["idle_expires_at"] or 0) <= now:
                try:
                    conn.execute("UPDATE auth_sessions SET revoked=1 WHERE token_hash=?", (th,))
                except Exception:  # noqa: BLE001
                    pass
                return None
            if touch and now - int(row["last_seen_at"] or 0) >= SESSION_TOUCH_INTERVAL:
                new_idle = min(now + SESSION_IDLE_SECONDS, int(row["expires_at"] or 0))
                try:
                    conn.execute(
                        "UPDATE auth_sessions SET last_seen_at=?, idle_expires_at=?"
                        " WHERE token_hash=?", (now, new_idle, th))
                    conn.commit()
                except Exception:  # noqa: BLE001
                    pass
            account = {
                "id": int(row["account_id"]),
                "username": row["username"],
                "display_name": row["display_name"] or row["username"],
                "is_admin": bool(row["is_admin"]),
                "linked_uid": row["linked_uid"] or "",
                "must_change_password": bool(row["must_change_password"]),
            }
            session = {
                "token_hash": th,
                "account_id": int(row["account_id"]),
                "csrf_token": row["csrf_token"] or "",
                "created_at": int(row["created_at"] or 0),
                "expires_at": int(row["expires_at"] or 0),
                "idle_expires_at": min(int(row["idle_expires_at"] or 0),
                                       int(row["expires_at"] or 0)),
            }
            return {"token_hash": th, "account": account, "session": session}
    except AuthError:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"[auth] resolve_session failed: {e}", flush=True)
        return None


def revoke_session_by_token(token: str) -> int:
    if not token:
        return 0
    th = _token_hash(token)
    with db_connect() as conn:
        cur = conn.execute("UPDATE auth_sessions SET revoked=1 WHERE token_hash=?", (th,))
        return int(cur.rowcount or 0)


def revoke_all_sessions() -> int:
    with db_connect() as conn:
        cur = conn.execute("UPDATE auth_sessions SET revoked=1 WHERE revoked=0")
        return int(cur.rowcount or 0)


def list_sessions(account_id: int | None = None, now: int | None = None) -> list[dict]:
    now = int(time.time()) if now is None else int(now)
    sql = ("SELECT s.token_hash, s.account_id, a.username, s.created_at, s.last_seen_at,"
           " s.expires_at, s.idle_expires_at, s.ip, s.user_agent, s.revoked"
           " FROM auth_sessions s JOIN auth_accounts a ON a.id=s.account_id"
           " WHERE s.revoked=0 AND s.expires_at>? AND s.idle_expires_at>?")
    args: list = [now, now]
    if account_id:
        sql += " AND s.account_id=?"
        args.append(int(account_id))
    sql += " ORDER BY s.last_seen_at DESC LIMIT 200"
    with db_connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        th = str(d.pop("token_hash") or "")
        d["id"] = th[:16]
        d["active"] = True
        out.append(d)
    return out


# ---------------------------------------------------------------- 登录与改密

def _lock_seconds(failed_count: int) -> int:
    # 连续失败 5 次锁 15 分钟，之后每次再失败翻倍，上限 1 小时
    step = max(0, int(failed_count) - LOCK_FAIL_LIMIT)
    return min(LOCK_MAX_SECONDS, LOCK_BASE_SECONDS * (2 ** min(step, 2)))


def login_attempt(username: str, password: str, ip: str = "", ua: str = "") -> dict:
    """校验账号密码并签发会话。失败统一返回「用户名或密码错误」。"""
    username = str(username or "").strip()
    password = str(password or "")
    now = int(time.time())
    acc = get_account_by_username(username) if username else None
    if not acc:
        verify_dummy(password)
        audit("login_fail", False, 0, username[:64], ip, ua, "unknown_user")
        return {"ok": False, "detail": "用户名或密码错误", "status": 401}
    if int(acc.get("locked_until") or 0) > now:
        audit("login_fail", False, acc["id"], acc["username"], ip, ua, "locked")
        return {"ok": False, "detail": "尝试过多，请稍后再试", "status": 429,
                "locked": True, "retry_after": int(acc["locked_until"]) - now}
    ok = verify_password(password, acc.get("password_hash") or "")
    if not ok:
        failed = int(acc.get("failed_count") or 0) + 1
        locked_until = 0
        if failed >= LOCK_FAIL_LIMIT:
            locked_until = now + _lock_seconds(failed)
        with db_connect() as conn:
            conn.execute(
                "UPDATE auth_accounts SET failed_count=?, locked_until=?, updated_at=?"
                " WHERE id=?", (failed, locked_until, now, acc["id"]))
        audit("login_fail", False, acc["id"], acc["username"], ip, ua,
              f"bad_password n={failed}")
        if locked_until:
            audit("lockout", False, acc["id"], acc["username"], ip, ua,
                  f"until={locked_until}")
            return {"ok": False, "detail": "尝试过多，请稍后再试", "status": 429,
                    "locked": True, "retry_after": int(locked_until) - now}
        return {"ok": False, "detail": "用户名或密码错误", "status": 401}
    if not int(acc.get("enabled") or 0):
        audit("login_fail", False, acc["id"], acc["username"], ip, ua, "disabled")
        return {"ok": False, "detail": "用户名或密码错误", "status": 401}
    # 密码参数升级时顺手重算哈希
    new_hash = ""
    if password_needs_rehash(acc.get("password_hash") or ""):
        try:
            new_hash = hash_password(password)
        except Exception:  # noqa: BLE001
            new_hash = ""
    with db_connect() as conn:
        if new_hash:
            conn.execute(
                "UPDATE auth_accounts SET password_hash=? WHERE id=?", (new_hash, acc["id"]))
        conn.execute(
            "UPDATE auth_accounts SET failed_count=0, locked_until=0, last_login_at=?,"
            " last_login_ip=?, updated_at=? WHERE id=?",
            (now, str(ip or "")[:64], now, acc["id"]))
    token, csrf = create_session(acc["id"], ip, ua, now=now)
    audit("login_ok", True, acc["id"], acc["username"], ip, ua, "")
    fresh = get_account(acc["id"]) or acc
    account = {
        "id": int(fresh["id"]),
        "username": fresh["username"],
        "display_name": fresh["display_name"] or fresh["username"],
        "is_admin": bool(fresh["is_admin"]),
        "linked_uid": fresh["linked_uid"] or "",
        "must_change_password": bool(fresh["must_change_password"]),
    }
    return {"ok": True, "account": account, "token": token, "csrf_token": csrf,
            "must_change_password": account["must_change_password"]}


def change_password(account_id: int, old_password: str, new_password: str,
                    ip: str = "", ua: str = "") -> dict:
    """已登录用户改密：校验旧密码、策略校验、吊销其它会话并轮换当前会话。"""
    acc = get_account(int(account_id))
    if not acc:
        raise AuthError("账号不存在", 404, "not_found")
    if not verify_password(str(old_password or ""), acc.get("password_hash") or ""):
        audit("password_change", False, acc["id"], acc["username"], ip, ua, "bad_old")
        raise AuthError("原密码不正确", 400, "bad_old_password")
    err = validate_password(new_password, acc["username"])
    if err:
        raise AuthError(err, 400, "weak_password")
    if str(new_password) == str(old_password):
        raise AuthError("新密码不能与原密码相同", 400, "same_password")
    pw_hash = hash_password(new_password)
    now = int(time.time())
    with db_connect() as conn:
        conn.execute(
            "UPDATE auth_accounts SET password_hash=?, must_change_password=0,"
            " updated_at=? WHERE id=?", (pw_hash, now, acc["id"]))
        conn.execute("UPDATE auth_sessions SET revoked=1 WHERE account_id=?", (acc["id"],))
    token, csrf = create_session(acc["id"], ip, ua, now=now)
    audit("password_change", True, acc["id"], acc["username"], ip, ua, "")
    audit("session_revoke", True, acc["id"], acc["username"], ip, ua, "password_change")
    return {"ok": True, "token": token, "csrf_token": csrf}


# ---------------------------------------------------------------- 设备令牌（1.20.0）
#
# 面向 Apple Watch 快捷指令 / 脚本等非浏览器客户端：
#   · 令牌格式 fnm_<随机串>，仅创建时返回一次明文，库里只存 SHA-256；
#   · scope 最小化：upload（创建音频会议）、read（读自己的会议与状态）；
#   · 设备令牌永不具备管理员权限（即使所属账号是管理员），也不能调用账号管理接口；
#   · 可单独吊销、可设过期天数；账号停用 / 删除 / 管理员重置密码时自动吊销。

DEVICE_TOKEN_PREFIX = "fnm_"
DEVICE_TOKEN_SCOPES = ("upload", "read")
DEVICE_TOKEN_DEFAULT_NAME = "快捷指令"
DEVICE_TOKEN_TOUCH_INTERVAL = 60


def normalize_device_scopes(scopes) -> list[str]:
    """规范化设备令牌 scope 列表；空表示默认全部最小权限（upload + read）。"""
    if scopes is None or scopes == "":
        return list(DEVICE_TOKEN_SCOPES)
    if isinstance(scopes, str):
        raw = [s.strip().lower() for s in scopes.split(",") if s.strip()]
    elif isinstance(scopes, (list, tuple, set)):
        raw = [str(s).strip().lower() for s in scopes if str(s).strip()]
    else:
        raise AuthError("scopes 格式不正确", 400, "bad_scopes")
    bad = [s for s in raw if s not in DEVICE_TOKEN_SCOPES]
    if bad:
        raise AuthError("不支持的权限范围：" + "、".join(bad), 400, "bad_scopes")
    out = [s for s in DEVICE_TOKEN_SCOPES if s in raw]
    if not out:
        raise AuthError("至少需要保留一个权限范围", 400, "bad_scopes")
    return out


def create_device_token(account_id: int, name: str = "", scopes=None,
                        expires_days: int = 0, actor: str = "", ip: str = "",
                        ua: str = "", source: str = "") -> dict:
    """为账号生成设备令牌；返回含明文令牌的字典（仅此一次返回明文）。"""
    aid = int(account_id)
    acc = get_account(aid)
    if not acc:
        raise AuthError("账号不存在", 404, "not_found")
    if not int(acc.get("enabled") or 0):
        raise AuthError("账号已停用，无法生成设备令牌", 400, "account_disabled")
    sc = normalize_device_scopes(scopes)
    nm = str(name or "").strip()[:64] or DEVICE_TOKEN_DEFAULT_NAME
    src = str(source or "").strip()
    if src:
        from . import sources as sources_mod
        found = sources_mod.find_source(src)
        if not found:
            raise AuthError("来源不在来源字典中，请先在「来源配置」里添加", 400, "bad_source")
        src = found["value"]
    try:
        days = int(expires_days or 0)
    except (TypeError, ValueError) as e:
        raise AuthError("有效期天数格式不正确", 400, "bad_expires") from e
    if days < 0 or days > 3650:
        raise AuthError("有效期需为 0（永不过期）或 1~3650 天", 400, "bad_expires")
    now = int(time.time())
    token = DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)
    th = _token_hash(token)
    expires_at = now + days * 86400 if days else 0
    with db_connect() as conn:
        cur = conn.execute(
            "INSERT INTO api_tokens"
            " (account_id, name, token_hash, token_prefix, scopes, source, created_at,"
            "  last_used_at, last_used_ip, expires_at, revoked, created_by)"
            " VALUES (?,?,?,?,?,?,?,0,'',?,0,?)",
            (aid, nm, th, token[:12], ",".join(sc), src, now, expires_at,
             str(actor or "")[:64]))
        tid = int(cur.lastrowid)
    audit("token_create", True, aid, acc["username"], ip, ua,
          f"id={tid} name={nm} scopes={','.join(sc)} source={src} days={days}")
    meta = {
        "id": tid, "account_id": aid, "account_name": acc["username"],
        "name": nm, "token_prefix": token[:12], "scopes": sc, "source": src,
        "created_at": now, "last_used_at": 0, "expires_at": expires_at,
        "revoked": False,
    }
    return {"token": token, "info": meta}


def resolve_device_token(token: str, touch: bool = True, now: int | None = None,
                         ip: str = ""):
    """校验设备令牌；有效返回 {token_id, name, scopes, account}，否则 None。"""
    tok = str(token or "")
    if not tok or len(tok) > 256 or not tok.startswith(DEVICE_TOKEN_PREFIX):
        return None
    now = int(time.time()) if now is None else int(now)
    th = _token_hash(tok)
    try:
        with db_connect() as conn:
            row = conn.execute(
                "SELECT t.id, t.account_id, t.name, t.scopes, t.source, t.last_used_at,"
                " t.expires_at, t.revoked, a.username, a.display_name, a.is_admin,"
                " a.linked_uid, a.enabled, a.must_change_password"
                " FROM api_tokens t JOIN auth_accounts a ON a.id=t.account_id"
                " WHERE t.token_hash=?", (th,)).fetchone()
            if not row:
                return None
            if int(row["revoked"] or 0) or not int(row["enabled"] or 0):
                return None
            if int(row["expires_at"] or 0) and int(row["expires_at"]) <= now:
                return None
            if touch and now - int(row["last_used_at"] or 0) >= DEVICE_TOKEN_TOUCH_INTERVAL:
                try:
                    conn.execute(
                        "UPDATE api_tokens SET last_used_at=?, last_used_ip=? WHERE id=?",
                        (now, str(ip or "")[:64], int(row["id"])))
                    conn.commit()
                except Exception:  # noqa: BLE001
                    pass
            try:
                scopes = normalize_device_scopes(row["scopes"])
            except AuthError:
                scopes = []
            account = {
                "id": int(row["account_id"]),
                "username": row["username"],
                "display_name": row["display_name"] or row["username"],
                "is_admin": bool(row["is_admin"]),
                "linked_uid": row["linked_uid"] or "",
                "must_change_password": bool(row["must_change_password"]),
            }
            return {
                "token_id": int(row["id"]),
                "name": row["name"] or DEVICE_TOKEN_DEFAULT_NAME,
                "scopes": scopes,
                "source": row["source"] or "",
                "expires_at": int(row["expires_at"] or 0),
                "account": account,
            }
    except Exception as e:  # noqa: BLE001
        print(f"[auth] resolve_device_token failed: {e}", flush=True)
        return None


def list_device_tokens(account_id: int | None = None) -> list[dict]:
    now = int(time.time())
    sql = ("SELECT t.id, t.account_id, a.username AS account_name, a.display_name,"
           " t.name, t.token_prefix, t.scopes, t.source, t.created_at, t.last_used_at,"
           " t.last_used_ip, t.expires_at, t.revoked"
           " FROM api_tokens t LEFT JOIN auth_accounts a ON a.id=t.account_id")
    args: list = []
    if account_id:
        sql += " WHERE t.account_id=?"
        args.append(int(account_id))
    sql += " ORDER BY t.revoked ASC, t.id DESC LIMIT 200"
    with db_connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["scopes"] = normalize_device_scopes(d.get("scopes"))
        except AuthError:
            d["scopes"] = []
        d["revoked"] = bool(d.get("revoked"))
        d["expired"] = bool(d.get("expires_at") and int(d["expires_at"]) <= now)
        d["active"] = (not d["revoked"]) and (not d["expired"])
        try:
            from . import sources as sources_mod
            d["source_label"] = sources_mod.source_label(d.get("source")) if d.get("source") else ""
            d["source_icon"] = sources_mod.source_icon(d.get("source")) if d.get("source") else ""
        except Exception:  # noqa: BLE001
            d["source_label"] = d.get("source") or ""
            d["source_icon"] = ""
        out.append(d)
    return out


def revoke_device_token(token_id: int, actor: str = "", ip: str = "", ua: str = "") -> dict:
    tid = int(token_id)
    with db_connect() as conn:
        row = conn.execute(
            "SELECT t.id, t.account_id, t.name, a.username FROM api_tokens t"
            " LEFT JOIN auth_accounts a ON a.id=t.account_id WHERE t.id=?",
            (tid,)).fetchone()
        if not row:
            raise AuthError("设备令牌不存在", 404, "not_found")
        cur = conn.execute(
            "UPDATE api_tokens SET revoked=1 WHERE id=? AND revoked=0", (tid,))
        n = int(cur.rowcount or 0)
    audit("token_revoke", True, int(row["account_id"] or 0), row["username"] or "",
          ip, ua, f"id={tid} name={row['name'] or ''} by={actor}")
    return {"ok": True, "id": tid, "revoked": n}


def revoke_account_tokens(account_id: int, actor: str = "", ip: str = "",
                          ua: str = "") -> int:
    aid = int(account_id)
    with db_connect() as conn:
        cur = conn.execute(
            "UPDATE api_tokens SET revoked=1 WHERE account_id=? AND revoked=0", (aid,))
        return int(cur.rowcount or 0)


# ---------------------------------------------------------------- 网关设置

GATEWAY_DEFAULTS = {"enabled": False, "port": 12771, "bind": "127.0.0.1", "https_only": True}
GATEWAY_KV_KEY = "auth_gateway"


def _sanitize_gateway(raw) -> dict:
    out = dict(GATEWAY_DEFAULTS)
    if not isinstance(raw, dict):
        return out
    enabled = bool(raw.get("enabled"))
    try:
        p = int(raw.get("port"))
        if 1024 <= p <= 65535:
            out["port"] = p
        else:
            enabled = False
    except (TypeError, ValueError):
        enabled = False
    b = str(raw.get("bind") or "").strip()
    if b:
        out["bind"] = b
    else:
        enabled = False
    out["enabled"] = enabled
    out["https_only"] = bool(raw.get("https_only", True))
    return out


def gateway_settings() -> dict:
    raw = kv_get(GATEWAY_KV_KEY, "")
    try:
        obj = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        obj = {}
    return _sanitize_gateway(obj)


def save_gateway_settings(settings: dict) -> dict:
    clean = _sanitize_gateway(settings)
    kv_set(GATEWAY_KV_KEY, json.dumps(clean, ensure_ascii=False))
    return clean


def gateway_enabled() -> bool:
    try:
        return bool(gateway_settings().get("enabled"))
    except Exception:  # noqa: BLE001
        return False


def count_enabled_accounts() -> int:
    try:
        with db_connect() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) c FROM auth_accounts WHERE enabled=1").fetchone()["c"])
    except Exception:  # noqa: BLE001
        return 0
