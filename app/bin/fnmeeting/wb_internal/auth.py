"""内置 WorkBuddy 登录态：读取 CLI 网关写下的 auth 文件、自动续期、扫码登录。

登录态文件：<HOME>/.local/share/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info
与 WorkBuddy 桌面端格式一致（{auth:{accessToken,refreshToken,expiresIn,expiresAt,...}, account:{uid,nickname}}）。
accessToken 临期（<120 秒）或上游返回 401 时，用 refreshToken 调官方刷新接口并原子写回；
refreshToken 会轮换，只要约 60 天内用过一次就永不过期。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from . import cli_runtime, paths

_REFRESH_LOCK = threading.Lock()
_LOGIN_LOCK = threading.Lock()
_LOGIN_SESSIONS: dict[str, dict] = {}   # state -> {sig, uid, started_at}
_LOGIN_TTL = 35 * 60                    # 登录发起记录保留 35 分钟（二维码 30 分钟有效）
_SELF_REFRESH_SIGS: list[str] = []      # 本模块续期换出的令牌指纹，避免误判成「扫码登录成功」


# ---------------- 登录态文件读写 ----------------

def read_store() -> dict | None:
    try:
        j = json.loads(paths.auth_file().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(j, dict) or not (j.get("auth") or {}).get("accessToken"):
        return None
    return j


def _token_sig(store: dict | None) -> str:
    """登录态令牌指纹（只用于前后对比判断是否换了令牌，不保留明文）。"""
    tok = str(((store or {}).get("auth") or {}).get("accessToken") or "")
    if not tok:
        return ""
    return hashlib.sha256(tok.encode("utf-8", "replace")).hexdigest()[:16]


def _uid_of(store: dict | None) -> str:
    return str(((store or {}).get("account") or {}).get("uid") or "")


def _remember_self_refresh(sig: str) -> None:
    if not sig:
        return
    with _LOGIN_LOCK:
        _SELF_REFRESH_SIGS.append(sig)
        del _SELF_REFRESH_SIGS[:-32]


def _write_store(store: dict) -> None:
    f = paths.auth_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f"{f.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(store), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(f)


def _normalize_auth_payload(j) -> dict | None:
    """兼容 {code:0,data:{accessToken...}} / {data:{data:{auth...}}} 等返回形态。"""
    d = j.get("data", j) if isinstance(j, dict) else None
    if isinstance(d, dict) and not d.get("accessToken"):
        if isinstance(d.get("data"), dict):
            d = d["data"]
        elif isinstance(d.get("auth"), dict):
            d = d["auth"]
    return d if isinstance(d, dict) else None


def _do_refresh(store: dict) -> dict:
    auth = store.get("auth") or {}
    if not auth.get("refreshToken"):
        raise RuntimeError("登录态文件缺少 refreshToken，请重新扫码登录")
    body = json.dumps({}).encode("utf-8")
    req = Request(
        f"{paths.WB_ENDPOINT}/v2/plugin/auth/token/refresh", data=body, method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Refresh-Token": str(auth["refreshToken"]),
            "X-Auth-Refresh-Source": "plugin",
            "X-User-Id": str((store.get("account") or {}).get("uid") or ""),
        })
    try:
        with urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8", "replace")
    except HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            j = json.loads(text)
            msg = j.get("msg") or j.get("message") or text[:200]
        except Exception:  # noqa: BLE001
            msg = text[:200]
        raise RuntimeError(f"登录态刷新失败（HTTP {e.code}）：{msg}") from e
    except URLError as e:
        raise RuntimeError(f"登录态刷新失败（网络不可达）：{getattr(e, 'reason', e)}") from e
    try:
        j = json.loads(text)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"登录态刷新返回非 JSON：{text[:200]}") from e
    if (isinstance(j, dict) and isinstance(j.get("code"), (int, float)) and j.get("code") != 0):
        raise RuntimeError(f"登录态刷新失败：{j.get('msg') or j.get('message') or j.get('code')}")
    na = _normalize_auth_payload(j)
    if not na or not na.get("accessToken"):
        raise RuntimeError("登录态刷新未返回 accessToken")
    now_ms = int(time.time() * 1000)
    nxt = dict(auth)
    for k in ("accessToken", "refreshToken", "tokenType", "sessionState", "domain",
              "expiresIn", "refreshExpiresIn"):
        if na.get(k) is not None:
            nxt[k] = na[k]
    nxt["lastRefreshTime"] = now_ms
    if nxt.get("expiresIn"):
        nxt["expiresAt"] = now_ms + int(nxt["expiresIn"]) * 1000
    if nxt.get("refreshExpiresIn"):
        nxt["refreshExpiresAt"] = now_ms + int(nxt["refreshExpiresIn"]) * 1000
    out = dict(store)
    out["auth"] = nxt
    _write_store(out)
    _remember_self_refresh(_token_sig(out))
    print(f"[wb-auth] accessToken 已续期，到期时间戳 {nxt.get('expiresAt')}", flush=True)
    return out


def access_token(force_refresh: bool = False) -> tuple[str, str]:
    """返回 (accessToken, uid)；临期自动续期，401 时可传 force_refresh 强制换新。"""
    store = read_store()
    if not store:
        raise RuntimeError("WorkBuddy 未登录：请在「参数配置 → WorkBuddy」里扫码登录")
    auth = store.get("auth") or {}
    exp = int(auth.get("expiresAt") or 0)
    near = (not exp) or (exp - time.time() * 1000 < 120_000)
    if force_refresh or near:
        with _REFRESH_LOCK:
            store = read_store() or store
            auth = store.get("auth") or {}
            exp = int(auth.get("expiresAt") or 0)
            # 等锁期间别的线程可能已经续期成功，直接复用
            if force_refresh or (not exp) or (exp - time.time() * 1000 < 120_000):
                try:
                    store = _do_refresh(store)
                except Exception as e:  # noqa: BLE001
                    print(f"[wb-auth] 续期失败: {e}", flush=True)
                    cur = read_store()
                    if not force_refresh and cur and int((cur.get("auth") or {}).get("expiresAt") or 0) > time.time() * 1000:
                        store = cur
                    else:
                        raise RuntimeError(str(e)) from e
    account = store.get("account") or {}
    return str((store.get("auth") or {}).get("accessToken") or ""), str(account.get("uid") or "")


# ---------------- 状态与扫码登录 ----------------

def _iso_from_ms(ms) -> str:
    try:
        n = int(ms or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(n / 1000.0)) + "Z"


def _account_of(store: dict) -> dict:
    acc = store.get("account") or {}
    uid = str(acc.get("uid") or "")
    nickname = str(acc.get("nickname") or acc.get("userName") or "")
    return {"uid_tail": uid[-4:] if uid else "", "nickname": nickname}


def status_summary() -> dict:
    """登录态摘要（不启动网关）：后台配置页/状态接口直接用。"""
    store = read_store() or {}
    auth = store.get("auth") or {}
    acc = _account_of(store)
    exp_ms = int(auth.get("expiresAt") or 0)
    return {
        "authenticated": bool(store),
        "nickname": acc["nickname"],
        "uid_tail": acc["uid_tail"],
        "expires_at": _iso_from_ms(exp_ms),
        "expired": bool(exp_ms and exp_ms < time.time() * 1000),
        "refreshable": bool(auth.get("refreshToken")),
    }


def gateway_account_status() -> dict:
    """问内置 CLI 网关当前的账号登录状态：{authenticated, loginPending, account?}。"""
    try:
        d = cli_runtime.gw_request("GET", "/api/v1/auth/account/status", timeout=10)
    except Exception as e:  # noqa: BLE001
        return {"authenticated": False, "loginPending": False, "error": str(e)}
    data = d.get("data") if isinstance(d.get("data"), dict) else d
    if not isinstance(data, dict):
        return {"authenticated": False, "loginPending": False}
    return data


def login_start() -> dict:
    """让内置 CLI 生成网页登录地址（前端渲染成二维码/链接给手机扫码）。

    同时记下发起时的登录态令牌指纹：轮询时只有令牌真的变了（扫码完成登录）才算成功，
    避免「切换登录」时把旧的已登录状态误报成登录成功。
    """
    base = read_store()
    base_sig = _token_sig(base)
    base_uid = _uid_of(base)
    d = cli_runtime.gw_request("POST", "/api/v1/auth/account/login", payload={}, timeout=20)
    data = d.get("data") if isinstance(d.get("data"), dict) else d
    url = str((data or {}).get("authUrl") or (data or {}).get("url") or "")
    if not url:
        msg = str((data or {}).get("message") or (data or {}).get("error") or "内置 CLI 未返回登录地址")
        raise RuntimeError(msg)
    q = parse_qs(urlsplit(url).query)
    state = str((q.get("state") or [""])[0]) or uuid.uuid4().hex
    now = time.time()
    with _LOGIN_LOCK:
        for k in [k for k, v in _LOGIN_SESSIONS.items()
                  if now - float(v.get("started_at") or 0) > _LOGIN_TTL]:
            _LOGIN_SESSIONS.pop(k, None)
        _LOGIN_SESSIONS[state] = {"sig": base_sig, "uid": base_uid, "started_at": now}
    return {"state": state, "url": url, "expires_in": 1800}


def _login_done(nickname: str, uid_tail: str, expires_at: str) -> dict:
    return {
        "ok": True, "done": True, "error": "",
        "account": {"nickname": nickname, "uid_tail": uid_tail},
        "expires_at": expires_at or "",
        "desktop_restart_needed": False,
        "desktop_error": "",
    }


def login_poll(state: str = "") -> dict:
    """轮询扫码登录结果：以登录态文件的令牌是否变化为准（state 来自 login_start）。"""
    now = time.time()
    store = read_store()
    cur_sig = _token_sig(store)
    this = status_summary()
    with _LOGIN_LOCK:
        sess = _LOGIN_SESSIONS.get(state or "")
        if sess is not None and now - float(sess.get("started_at") or 0) > _LOGIN_TTL:
            _LOGIN_SESSIONS.pop(state, None)
            sess = None
        if sess is not None and sess.get("sig") and cur_sig and cur_sig != sess["sig"]:
            # 我们自己续期换出的令牌不算用户扫码登录
            if cur_sig in _SELF_REFRESH_SIGS:
                sess["sig"] = cur_sig
        changed = bool(sess is not None and cur_sig and cur_sig != sess.get("sig"))
        baseline_sig = str(sess.get("sig") or "") if sess is not None else ""

    if changed:
        st = gateway_account_status()
        nick = this.get("nickname") or ""
        tail = this.get("uid_tail") or ""
        if not nick:
            gacc = st.get("account") if isinstance(st.get("account"), dict) else {}
            if gacc:
                nick = str(gacc.get("userName") or gacc.get("nickname") or "")
                uid = str(gacc.get("userId") or "")
                tail = tail or uid[-4:]
        return _login_done(nick or "WorkBuddy", tail, this.get("expires_at") or "")

    if sess is None:
        return {"ok": False, "done": True, "error": "登录会话已失效，请重新点「扫码登录」"}

    st = gateway_account_status()
    if st.get("error"):
        return {"ok": False, "done": True, "error": f"内置 CLI 网关不可用：{st.get('error')}"}

    if not baseline_sig:
        # 发起时未登录：网关确认已登录即成功（登录态文件可能稍后才落盘）
        if st.get("authenticated"):
            gacc = st.get("account") if isinstance(st.get("account"), dict) else {}
            return _login_done(
                this.get("nickname") or str(gacc.get("userName") or "WorkBuddy"),
                this.get("uid_tail") or str(gacc.get("userId") or "")[-4:],
                this.get("expires_at") or "",
            )
        if st.get("loginPending"):
            return {"ok": True, "done": False, "error": ""}
        err = str(st.get("loginError") or "")
        if err:
            return {"ok": False, "done": True, "error": f"扫码登录失败：{err}"}
        return {"ok": False, "done": True, "error": "登录链接已失效，请重新点「扫码登录」"}

    # 发起时已登录（切换登录）：旧登录态仍在，必须等新令牌落盘才算成功
    return {"ok": True, "done": False, "error": ""}


def logout() -> dict:
    """退出内置 CLI 当前账号（同时清理登录态文件）。"""
    out = {"ok": True, "hint": ""}
    try:
        cli_runtime.gw_request("GET", "/api/v1/auth/account/logout", timeout=10)
    except Exception as e:  # noqa: BLE001
        out["hint"] = str(e)
    try:
        f = paths.auth_file()
        if f.exists():
            f.unlink()
    except OSError:
        pass
    return out
