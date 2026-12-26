"""内置 WorkBuddy CLI 的运行状态与通道检测（后台配置页 / 能力探测用）。"""

from __future__ import annotations

from . import auth, cli_runtime, gateway, paths


def status(start: bool = False) -> dict:
    """运行状态摘要：CLI 文件是否齐全、Node、网关是否就绪、登录账号信息。"""
    st = cli_runtime.status(start=start)
    acc = auth.status_summary()
    st.update({
        "authenticated": acc["authenticated"],
        "nickname": acc["nickname"],
        "uid_tail": acc["uid_tail"],
        "expires_at": acc["expires_at"],
        "expired": acc["expired"],
        "refreshable": acc["refreshable"],
        "data_dir": str(paths.data_dir()),
    })
    return st


def asr_status() -> dict:
    """语音识别就绪状态（与外部中继 /api/v1/asr/status 返回结构对齐，调用方无感切换）。"""
    acc = auth.status_summary()
    exp = 0
    try:
        f = paths.auth_file()
        if f.is_file():
            exp = int(f.stat().st_mtime)
    except OSError:
        pass
    authed = bool(acc["authenticated"])
    ok = authed and (not acc["expired"] or acc["refreshable"])
    err = ""
    if not authed:
        err = "内置 WorkBuddy CLI 未登录：请在「参数配置 → WorkBuddy」里扫码登录"
    elif not ok:
        err = "内置 WorkBuddy CLI 登录态已过期且无法自动续期，请重新扫码登录"
    state = {
        "source": "builtin-cli",
        "uid_tail": acc["uid_tail"],
        "nickname": acc["nickname"],
        "expires_at": acc["expires_at"],
        "refreshable": acc["refreshable"],
        "file_mtime": exp,
    }
    return {
        "ok": ok,
        "provider": "workbuddy",
        "mode": "internal",
        "model": paths.ASR_MODEL,
        "token_source": "builtin-cli",
        "token_file_state": state,
        "token": {"found": authed, "uid_tail": acc["uid_tail"],
                  "exp": acc["expires_at"]},
        "error": err,
        "hint": err,
    }


def asr_check() -> dict:
    """检测 WorkBuddy 通道（内置 CLI）：网关 + 登录态，不产生模型/识别调用。"""
    g = gateway.llm_check()
    st = asr_status()
    tf = st.get("token_file_state") or {}
    asr_ok = bool(st.get("ok"))
    out = {
        "ok": bool(g.get("ok") and asr_ok),
        "mode": "internal",
        "base_url": g.get("base_url", ""),
        "model": g.get("model", ""),
        "gateway": g.get("gateway", ""),
        "version": g.get("version", ""),
        "provider": "internal",
        "configured": bool(g.get("configured")),
        "asr_ok": asr_ok,
        "asr_model": str(st.get("model") or paths.ASR_MODEL),
        "asr_uid_tail": str(tf.get("uid_tail") or ""),
        "asr_nickname": str(tf.get("nickname") or ""),
        "asr_token_exp": str(tf.get("expires_at") or ""),
        "asr_refreshable": bool(tf.get("refreshable")),
        "asr_error": str(st.get("error") or ("" if asr_ok else st.get("hint") or "语音识别未就绪")),
        "error": "",
    }
    if not out["ok"]:
        out["error"] = str(g.get("error") or out["asr_error"] or "WorkBuddy 内置 CLI 未就绪")
    return out


def ready_for_asr() -> tuple[bool, str]:
    """实时识别是否可用（processing.rt_ready 用）。"""
    st = asr_status()
    if st.get("ok"):
        return True, ""
    return False, str(st.get("error") or "WorkBuddy 内置 CLI 未就绪")


def stop() -> None:
    """应用退出时回收内置 CLI 网关与会话。"""
    try:
        from . import asr_live
        asr_live.close_all()
    except Exception:  # noqa: BLE001
        pass
    cli_runtime.stop()
