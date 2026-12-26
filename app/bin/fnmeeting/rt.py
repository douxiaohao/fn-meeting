"""腾讯云实时语音识别（WebSocket 直连）票据与提供方记录。"""

from __future__ import annotations

import os
import threading
import uuid

from .aicalls import log_ai_call
from .cloud import wb_llm_token
from .config import CFG, rt_enabled, wb_mode
from .local_ai import asr_provider, local_asr_base, local_asr_health, local_asr_model
from .qwen import _WB_LIVE_LOCK, _WB_LIVE_SIDS, bind_live_sid, qwen_api_key, qwen_model
from .tc_sign import gen_usersig
from .wb import wb_asr_http

RT_HOST = "asr.cloud-rtc.com"

# 实时识别来源按「会议」记一笔：票据签发时写入，录音结束记账时读出来。
# 这样录到一半去后台改了来源，也不会把这场会记成错的通道；
# 进程重启字典会丢，那就退回读当前配置。
_RT_PROVIDER_BY_MEETING: dict[str, str] = {}

_RT_PROVIDER_LOCK = threading.Lock()

def remember_rt_provider(meeting_id: str, mode: str) -> None:
    if not meeting_id:
        return
    real = ("local" if mode == "local" else ("qwen" if mode == "qwen"
            else ("workbuddy" if mode == "workbuddy" else "tencent")))
    with _RT_PROVIDER_LOCK:
        _RT_PROVIDER_BY_MEETING[meeting_id] = real
        if len(_RT_PROVIDER_BY_MEETING) > 500:
            for k in list(_RT_PROVIDER_BY_MEETING)[:200]:
                _RT_PROVIDER_BY_MEETING.pop(k, None)

def take_rt_provider(meeting_id: str) -> str:
    """取这场会用过的实时识别来源，取完即弃；没有记录就看当前配置。"""
    with _RT_PROVIDER_LOCK:
        hit = _RT_PROVIDER_BY_MEETING.pop(meeting_id, "")
    return hit or asr_provider("rt")

def had_rt_session(meeting_id: str) -> bool:
    """这场会是否签发过实时识别票据（= 真的开过一次实时会话）。

    1.11.3 起分片识别不再写 `live_text`，所以不能再用「有没有上屏文字」判断
    实时识别有没有发生 —— 那会把整场都在实时识别、却因为文字只在前端内存里
    而漏记一笔。改成看票据记录：签过票据 = 开过会话，才按会议时长计费。
    """
    if not meeting_id:
        return False
    with _RT_PROVIDER_LOCK:
        return meeting_id in _RT_PROVIDER_BY_MEETING

def gen_rt_ticket(uid: str = "") -> dict:
    """签发实时识别的连接参数。

    1.11.0 起有两种来源：
      - tencent：浏览器直连腾讯云 v3（URL + 首帧鉴权）
      - local：浏览器把 PCM 分片 POST 回本应用，后端转发给 asr-lab 容器

    uid 为申请该票据的用户；经本应用转发的通道（local / qwen / workbuddy）
    会把 sid 与这个用户绑定，后续推流只接受同一用户。
    """
    if not rt_enabled():
        raise RuntimeError("实时识别已在「设置」里关闭")
    if asr_provider("rt") == "local":
        h = local_asr_health()
        if not h.get("ok"):
            raise RuntimeError(f"连不上本地识别服务（{local_asr_base()}）：{h.get('error') or '未响应'}")
        sid = uuid.uuid4().hex
        bind_live_sid(sid, uid)
        log_ai_call("asr", "实时识别建连", provider="local",
                    model=local_asr_model(), amount=0, unit="session",
                    cost=0.0, detail="本地分片推流")
        return {
            "mode": "local",
            "url": "api/asr/live",
            "sid": sid,
            "model": local_asr_model(),
            "engine": "sherpa-onnx",
        }
    if asr_provider("rt") == "qwen":
        if not qwen_api_key():
            raise RuntimeError("未配置 Qwen API Key")
        sid = uuid.uuid4().hex
        bind_live_sid(sid, uid)
        log_ai_call("asr", "实时识别建连", provider="qwen",
                    model=qwen_model("rt"), amount=0, unit="session",
                    cost=0.0, detail="Qwen 实时识别（服务端代理 WebSocket）")
        return {
            "mode": "qwen",
            "url": "api/asr/live",
            "sid": sid,
            "model": qwen_model("rt"),
            "engine": "qwen-audio-3.1",
        }
    if asr_provider("rt") == "workbuddy":
        internal = wb_mode() == "internal"
        if not internal and not wb_llm_token():
            raise RuntimeError("未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）")
        sid = uuid.uuid4().hex
        if internal:
            # 内置 CLI：本进程直接连云端实时识别（会话在 wb_internal.asr_live 里维护）
            from . import wb_internal
            ok, why = wb_internal.ready_for_asr()
            if not ok:
                raise RuntimeError("WorkBuddy 实时识别建连失败：" + why)
            try:
                d = wb_internal.live_start(sid)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError("WorkBuddy 实时识别建连失败：" + str(e)) from e
        else:
            d = wb_asr_http("POST", f"/api/v1/asr/live/start?sid={sid}", raw=b"", timeout=20)
            if not isinstance(d, dict) or not d.get("ok"):
                msg = (d or {}).get("error") if isinstance(d, dict) else ""
                raise RuntimeError("WorkBuddy 实时识别建连失败：" + str(msg or "中继未返回就绪"))
        model = str(d.get("model") or "cloud-asr-3")
        with _WB_LIVE_LOCK:
            _WB_LIVE_SIDS.add(sid)
            if len(_WB_LIVE_SIDS) > 500:
                _WB_LIVE_SIDS.clear()
        bind_live_sid(sid, uid)
        log_ai_call("asr", "实时识别建连", provider="workbuddy",
                    model=model, amount=0, unit="session",
                    cost=0.0, detail=("WorkBuddy 云端实时识别（内置 CLI 登录态直连 WebSocket）"
                                      if internal else "WorkBuddy 云端实时识别（容器中继代理 WebSocket）"))
        return {
            "mode": "workbuddy",
            "url": "api/asr/live",
            "sid": sid,
            "model": model,
            "engine": "workbuddy-asr",
        }

    appid = (CFG.get("TC_SDKAPPID") or "").strip()
    secret = (CFG.get("TC_SECRETKEY") or "").strip()
    if not appid or not secret:
        raise RuntimeError("未配置 SDKAppID / SecretKey")

    voice_id = str(uuid.uuid4())
    # 票据有效期：一场会议足够即可。过期后前端会在下次开录时重新申请。
    ticket_ttl = int(os.environ.get("RT_TICKET_TTL", str(4 * 3600)))
    params = {
        "engine_model_type": CFG.get("TC_RT_ENGINE", "bigmodel"),
        "language": CFG.get("TC_LANGUAGE", "zh"),
        "voice_format": 1,          # PCM 16bit 单声道 16k
        "needvad": 1,
    }
    if not CFG.get("TC_LANGUAGE"):
        params.pop("language")
    # 实时识别是一次独立会话（按时长计费），时长在录音结束时才知道，这里先记一次建连
    log_ai_call("asr", "实时识别建连", provider="tencent",
                model=params["engine_model_type"], amount=0, unit="session",
                cost=0.0, detail="票据签发（时长在录音结束时计量）")
    return {
        "mode": "tencent",
        "url": f"wss://{RT_HOST}/asr/v3?voice_id={voice_id}",
        "voice_id": voice_id,
        # 前端建连后必须先发这一帧文本，再开始推音频
        "start": {
            "type": "start",
            "auth": {"sdkappid": appid,
                     "usersig": gen_usersig(appid, secret, voice_id, expire=ticket_ttl)},
            "params": params,
        },
        "engine": params["engine_model_type"],
        "expires_in": ticket_ttl,
    }
