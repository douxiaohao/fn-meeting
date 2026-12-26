"""云端调用：腾讯云录音文件识别任务、OpenAI 兼容与 WorkBuddy 中继的公共 HTTP 封装。"""

from __future__ import annotations

import base64
import json
import re
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import CFG, wb_mode
from .tc_sign import gen_usersig


def http_json(url: str, body: dict, timeout: int = 120, headers: dict | None = None) -> dict:
    data = json.dumps(body).encode()
    req = Request(url, data=data, method="POST",
                  headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"网络不可达: {e.reason}") from e

def _run_asr_task(params: dict) -> str:
    sdkappid = CFG.get("TC_SDKAPPID", "")
    secret = CFG.get("TC_SECRETKEY", "")
    host = CFG.get("TC_ASR_HOST", "asr.cloud-rtc.com")
    if not sdkappid or not secret:
        raise RuntimeError("未配置腾讯云 SDKAppID / SecretKey")

    request_id = str(uuid.uuid4())
    auth = {
        "sdkappid": sdkappid,
        "usersig": gen_usersig(sdkappid, secret, request_id),
        "request_id": request_id,
    }
    base = f"https://{host}/v3"
    body = http_json(f"{base}/create_transcription", {"auth": auth, "params": params})
    if body.get("code") != 0:
        raise RuntimeError(f"创建识别任务失败: {body.get('code')} {body.get('message')}")
    tid = body["transcription_id"]

    deadline = time.time() + 1800
    while time.time() < deadline:
        q = http_json(f"{base}/describe_transcription",
                      {"auth": auth, "params": {"transcription_id": tid}})
        if q.get("code") != 0:
            raise RuntimeError(f"查询识别任务失败: {q.get('code')} {q.get('message')}")
        status = q.get("status")
        if status == 2:
            return q.get("result", "")
        if status == 3:
            raise RuntimeError(f"识别失败: {q.get('error_msg')}")
        time.sleep(2 if params.get("_fast") else 3)
    raise RuntimeError("识别超时（超过 30 分钟）")

def transcribe_inline(audio_bytes: bytes, fast: bool = False) -> str:
    params = {
        "engine_model_type": CFG.get("TC_ENGINE", "bigmodel"),
        "language": CFG.get("TC_LANGUAGE", "zh"),
        "res_text_format": 0,
        "channel_num": 1,
        "source_type": 1,
        "data": base64.b64encode(audio_bytes).decode(),
        "data_len": len(audio_bytes),
        "speaker_diarization": 1,
    }
    if fast:
        params["_fast"] = True
    return _run_asr_task(params)

def renumber_speakers(transcript: str, base: int = 0) -> tuple:
    """按首次出现顺序把 spk 编号压成连续整数，返回 (新文本, 旧→新映射)。

    云端返回的编号不保证从 0 开始、也不保证连续（实测出现过 1、2、3，
    界面上就成了「说话人2/3/4」），所以统一重排一次。
    """
    seen: list = []
    for m in re.finditer(r"spk:(\d+)", transcript or ""):
        num = m.group(1)
        if num not in seen:
            seen.append(num)
    if not seen:
        return transcript, {}
    remap = {num: str(base + i) for i, num in enumerate(seen)}
    if all(k == v for k, v in remap.items()):
        return transcript, remap
    text = re.sub(r"spk:(\d+)",
                  lambda m: "spk:" + remap.get(m.group(1), m.group(1)), transcript)
    return text, remap

def llm_provider() -> str:
    """纪要来源：workbuddy=WorkBuddy（默认，内置 CLI 或外部中继），api=云端 OpenAI 兼容接口。"""
    v = str(CFG.get("LLM_PROVIDER", "workbuddy") or "workbuddy").strip().lower()
    return "api" if v in ("api", "openai", "llm") else "workbuddy"

def wb_llm_token() -> str:
    return str(CFG.get("WB_LLM_TOKEN", "") or "").strip()

def wb_llm_base() -> str:
    b = str(CFG.get("WB_LLM_BASE_URL", "") or "http://127.0.0.1:23882").strip().rstrip("/")
    for suf in ("/api/v1/llm/completions", "/api/v1"):
        if b.endswith(suf):
            b = b[: -len(suf)]
            break
    return b or "http://127.0.0.1:23882"

def wb_llm_model() -> str:
    return str(CFG.get("WB_LLM_MODEL", "") or "deepseek-v4.1-flash").strip() or "deepseek-v4.1-flash"

def wb_llm_http(method: str, path: str, payload=None, timeout: int = 120) -> dict:
    """WorkBuddy 中继（relay.mjs）请求封装：Bearer 令牌 + 可读错误。"""
    base = wb_llm_base()
    token = wb_llm_token()
    if not token:
        raise RuntimeError("未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）")
    url = base + path
    hdrs = {"Authorization": f"Bearer {token}"}
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = Request(url, data=data, method=method, headers=hdrs)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        msg = text[:300]
        try:
            d = json.loads(text)
            msg = (d.get("message") or d.get("hint") or d.get("error") or msg) if isinstance(d, dict) else msg
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"WorkBuddy 接口 HTTP {e.code}：{msg}") from e
    except URLError as e:
        raise RuntimeError(f"连不上 WorkBuddy 中继（{url}）：{getattr(e, 'reason', e)}") from e
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"WorkBuddy 返回不是 JSON：{raw[:200]!r}") from e

def wb_llm_chat(system_prompt: str, user_prompt: str, model: str = "",
                temperature: float = 0.3, timeout: int = 240) -> str:
    """调 WorkBuddy 生成文本。同步返回 {text, success}，无流式、无 usage。

    WB_MODE=internal 时走内置 CLI 网关（/api/v1/llm/completions），
    external 时走外部中继（老逻辑，Bearer 令牌）。
    """
    if wb_mode() == "internal":
        from . import wb_internal
        return wb_internal.llm_chat(system_prompt, user_prompt, model or wb_llm_model(),
                                    temperature=temperature, timeout=timeout)
    body = {
        "userPrompt": user_prompt,
        "systemPrompt": system_prompt,
        "model": model or wb_llm_model(),
        "temperature": temperature,
    }
    d = wb_llm_http("POST", "/api/v1/llm/completions", body, timeout=timeout)
    if not isinstance(d, dict) or not d.get("success") or "text" not in d:
        msg = ""
        if isinstance(d, dict):
            msg = str(d.get("message") or d.get("error") or d)[:200]
        raise RuntimeError(f"WorkBuddy 生成失败：{msg or str(d)[:200]}")
    text = str(d.get("text") or "").strip()
    if not text:
        raise RuntimeError("WorkBuddy 返回空内容")
    return text

def wb_llm_check() -> dict:
    """检测 WorkBuddy 通道是否就绪（不消耗模型额度）。

    内置模式：检查内置 CLI 网关；外部模式：GET 中继 /status。
    """
    if wb_mode() == "internal":
        from .wb_internal import gateway
        return gateway.llm_check()
    base = wb_llm_base()
    token = wb_llm_token()
    out = {"ok": False, "base_url": base, "model": wb_llm_model(),
           "token_tail": token[-4:] if token else "", "gateway": "", "version": "",
           "provider": llm_provider(), "configured": bool(token), "error": ""}
    if not token:
        out["error"] = "未配置 WorkBuddy 中继令牌"
        return out
    try:
        d = wb_llm_http("GET", "/status", timeout=15)
        if not isinstance(d, dict) or not d.get("ok"):
            out["error"] = str((d or {}).get("hint") or (d or {}).get("error") or "WorkBuddy 网关未就绪")
            return out
        gw = d.get("gateway") or {}
        info = ((d.get("info") or {}).get("data") or {}) if isinstance(d.get("info"), dict) else {}
        out["ok"] = True
        out["gateway"] = f"127.0.0.1:{gw.get('port')}" if gw.get("port") else ""
        out["version"] = str(info.get("version") or "")
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    return out
