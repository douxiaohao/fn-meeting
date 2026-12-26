"""内置 WorkBuddy 积分余额查询（只读，不触发签到/派猫）。

复用内置 CLI 登录态的 accessToken 调官方积分汇总接口：
  POST https://copilot.tencent.com/billing/meter/get-user-resource-summary
返回结构与外部中继 GET /api/v1/rewards/credits 对齐，调用方（wb.py）无需区分来源。
"""

from __future__ import annotations

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import auth

CREDITS_HOST = "copilot.tencent.com"
CREDITS_PATH = "/billing/meter/get-user-resource-summary"
CREDITS_UA = "WorkBuddy/5.3.14"


def _num(v) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _post_summary(token: str, uid: str) -> tuple[int, dict | None, str]:
    req = Request(
        f"https://{CREDITS_HOST}{CREDITS_PATH}", data=b"{}", method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": CREDITS_UA,
            "Authorization": f"Bearer {token}",
            "X-User-Id": uid,
        })
    try:
        with urlopen(req, timeout=15) as resp:
            text = resp.read().decode("utf-8", "replace")
            code = resp.status
    except HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        code = e.code
    except URLError as e:
        raise RuntimeError(f"积分接口网络异常：{getattr(e, 'reason', e)}") from e
    try:
        return code, json.loads(text), ""
    except Exception:  # noqa: BLE001
        return code, None, text[:200]


def query() -> dict:
    """查询当前登录账号的积分余额；返回与旧中继 /api/v1/rewards/credits 同形。"""
    account = auth.status_summary()
    base = {"ok": False, "account": {"nickname": account["nickname"],
                                     "uid_tail": account["uid_tail"]}, "error": ""}
    try:
        token, uid = auth.access_token()
    except Exception as e:  # noqa: BLE001
        base["error"] = str(e)
        return base
    try:
        code, j, raw = _post_summary(token, uid)
        if code == 401:
            token, uid = auth.access_token(force_refresh=True)
            code, j, raw = _post_summary(token, uid)
    except Exception as e:  # noqa: BLE001
        base["error"] = str(e)
        return base
    if code == 401:
        base["error"] = "积分查询失败：令牌失效（401），请重新扫码登录 WorkBuddy"
        return base
    if j is None:
        base["error"] = f"积分接口返回非 JSON（HTTP {code}）：{raw}"
        return base
    if j.get("code") != 0:
        base["error"] = f"积分接口业务错误：code={j.get('code')} msg={j.get('msg') or raw}"
        return base
    d = j.get("data") or {}
    groups = []
    for g in (d.get("CreditGroups") or []):
        if not isinstance(g, dict):
            continue
        item = {"kind": str(g.get("Kind") or ""), "name": str(g.get("Name") or ""),
                "remain": _num(g.get("CycleRemainCapacity")), "total": _num(g.get("CycleTotalCapacity"))}
        if item["name"] and (item["remain"] > 0 or item["total"] > 0):
            groups.append(item)
    packages = []
    for p in (d.get("Packages") or []):
        if not isinstance(p, dict):
            continue
        item = {"remain": _num(p.get("CycleRemainCapacity")),
                "total": _num(p.get("CycleTotalCapacity")),
                "unit": str(p.get("CapacityUnit") or "")}
        if item["remain"] > 0:
            packages.append(item)
    base.update({
        "ok": True,
        "credits": {
            "total": _num(d.get("TotalCredits")),
            "subscription": str(d.get("SubscriptionPackageName") or ""),
            "is_paid_user": bool(d.get("IsPaidUser")),
            "groups": groups,
            "packages": packages,
        },
    })
    return base
