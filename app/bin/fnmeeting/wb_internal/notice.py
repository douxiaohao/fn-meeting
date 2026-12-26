"""内置 WorkBuddy 未登录提示。

参数配置里选了内置 WorkBuddy（实时上屏 / 整段识别 / AI 纪要任一），但内置 CLI 还没登录时，
首页与参数配置页顶部显示提示；未使用内置 WorkBuddy 或已登录时不提示。
只读登录态文件与已有网关状态，不拉起子进程、不返回任何凭据。
"""

from __future__ import annotations

from ..cloud import llm_provider
from ..config import wb_mode
from ..local_ai import asr_provider
from . import status as wb_status


def used_features() -> list[tuple[str, str]]:
    """当前参数配置里实际使用内置 WorkBuddy 的能力列表 [(key, 中文名)]。"""
    if wb_mode() != "internal":
        return []
    feats: list[tuple[str, str]] = []
    if asr_provider("rt") == "workbuddy":
        feats.append(("rt", "实时上屏"))
    if asr_provider("off") == "workbuddy":
        feats.append(("off", "整段识别"))
    if llm_provider() == "workbuddy":
        feats.append(("llm", "AI 纪要"))
    return feats


def notice() -> dict:
    """首页 / 参数配置页顶部提示内容（纯展示数据，不含凭据）。"""
    feats = used_features()
    out: dict = {
        "show": False,
        "uses": [k for k, _ in feats],
        "labels": [lbl for _, lbl in feats],
        "reason": "",
        "message": "",
        "authenticated": False,
        "cli_present": True,
        "node": True,
        "expired": False,
    }
    if not feats:
        return out
    st = wb_status.status(start=False)
    authed = bool(st.get("authenticated"))
    expired = bool(st.get("expired"))
    refreshable = bool(st.get("refreshable"))
    out.update({
        "authenticated": authed,
        "cli_present": st.get("cli_present") is not False,
        "node": bool(st.get("node")),
        "expired": expired,
    })
    if authed and (not expired or refreshable):
        return out
    names = "、".join(lbl for _, lbl in feats)
    head = f"当前「{names}」使用内置 WorkBuddy，"
    if st.get("cli_present") is False:
        reason, detail = "cli_missing", "但安装包缺少内置 CLI（bin/wb-cli），无法扫码登录，请重新安装完整应用包。"
    elif not st.get("node"):
        reason, detail = "node_missing", "但未找到 Node.js（需先在应用中心安装 nodejs_v22），安装后再扫码登录。"
    elif authed and expired and not refreshable:
        reason, detail = "expired", "但内置 CLI 登录态已过期且无法自动续期，需要重新扫码登录。"
    else:
        reason, detail = "not_logged_in", "但内置 CLI 尚未登录，扫码登录后才能正常使用。"
    out.update({"show": True, "reason": reason, "message": head + detail})
    return out
