"""内置 CLI 网关的模型调用（纪要生成）与网关信息。"""

from __future__ import annotations

from . import cli_runtime, paths


def _payload_data(d: dict) -> dict:
    """网关响应有时把结果放在 data 下，有时放在顶层，统一摊平。"""
    if isinstance(d, dict) and isinstance(d.get("data"), dict) and "success" not in d:
        return d["data"]
    return d if isinstance(d, dict) else {}


def llm_chat(system_prompt: str, user_prompt: str, model: str = "",
             temperature: float = 0.3, timeout: int = 300) -> str:
    """调内置 CLI 网关生成文本（同步返回，无流式、无 usage）。"""
    body = {
        "userPrompt": user_prompt,
        "systemPrompt": system_prompt,
        "model": model or "deepseek-v4.1-flash",
        "temperature": temperature,
    }
    d = cli_runtime.gw_request("POST", "/api/v1/llm/completions", payload=body, timeout=timeout)
    data = _payload_data(d)
    if not data.get("success") or "text" not in data:
        msg = str(data.get("message") or data.get("error") or d)[:200]
        raise RuntimeError(f"WorkBuddy 生成失败：{msg}")
    text = str(data.get("text") or "").strip()
    if not text:
        raise RuntimeError("WorkBuddy 返回空内容")
    return text


def info() -> dict:
    """网关客户端版本信息（version / nodeVersion）。"""
    try:
        d = cli_runtime.gw_request("GET", "/api/v1/info", timeout=8)
    except Exception:  # noqa: BLE001
        return {}
    data = _payload_data(d)
    return {
        "version": str(data.get("version") or ""),
        "nodeVersion": str(data.get("nodeVersion") or ""),
    }


def llm_check() -> dict:
    """检测内置 CLI 网关是否就绪（不消耗模型额度）。"""
    out = {"ok": False, "base_url": "内置 CLI 网关", "model": "deepseek-v4.1-flash",
           "token_tail": "", "gateway": "", "version": "", "provider": "internal",
           "configured": (paths.cli_dir() / "bin" / "codebuddy").is_file(), "error": ""}
    try:
        from ..cloud import wb_llm_model
        out["model"] = wb_llm_model()
    except Exception:  # noqa: BLE001
        pass
    st = cli_runtime.status(start=True)
    if st.get("cli_present") is False:
        out["error"] = f"内置 WorkBuddy CLI 未安装：{st.get('cli_dir')}"
        return out
    if not st.get("node"):
        out["error"] = "未找到 Node.js：请确认飞牛已安装 nodejs_v22（本应用已声明依赖）"
        return out
    if not st.get("gateway_ready"):
        out["error"] = st.get("error") or "内置 WorkBuddy CLI 网关未就绪"
        return out
    out["ok"] = True
    out["gateway"] = f"127.0.0.1:{st.get('port')}"
    out["version"] = info().get("version", "")
    return out
