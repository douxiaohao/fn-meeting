"""参数配置读取与保存接口。"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import parse_qs

from .aicalls import ai_price
from .cloud import llm_provider, wb_llm_base, wb_llm_model, wb_llm_token
from .config import _TRUTHY, CFG, OVERRIDE_FILE, VERSION, rt_enabled, wb_mode
from .local_ai import (
    _LOCAL_HEALTH,
    _SV_HEALTH,
    asr_provider,
    local_asr_base,
    local_asr_health,
    local_asr_model,
    local_diarize_enabled,
    local_diarize_model,
    local_sv_health,
    vp_local_like,
    vp_local_model,
    vp_provider,
    vp_threshold,
)
from .qwen import qwen_api_key, qwen_base_url, qwen_diarize_enabled, qwen_model, qwen_ws_url


def _wb_internal_status() -> dict:
    """内置 WorkBuddy CLI 状态摘要（不拉起子进程，只读登录态与已有网关状态）。"""
    try:
        from . import wb_internal
        st = wb_internal.status(start=False)
        return {k: st.get(k) for k in ("cli_present", "node", "gateway_ready", "authenticated",
                                       "nickname", "uid_tail", "expires_at", "expired",
                                       "refreshable", "error")}
    except Exception as e:  # noqa: BLE001
        return {"cli_present": False, "gateway_ready": False, "authenticated": False,
                "error": str(e)}


class ConfigMixin:
    """参数配置读取与保存接口。"""

    def _get_config(self):
        # 1.16.6：配置视图含模型名、服务地址等信息，只有登录后才会用到（参数配置页），
        # 首页不读取它，所以这里统一要求登录。
        if not self._require_login():
            return None
        _, _, admin = self._identity()
        sid = (CFG.get("TC_API_SECRETID") or "").strip()
        skey = (CFG.get("TC_API_SECRETKEY") or "").strip()
        sdk = (CFG.get("TC_SDKAPPID") or "").strip()
        sdk_key = (CFG.get("TC_SECRETKEY") or "").strip()
        llm = (CFG.get("LLM_API_KEY") or "").strip()
        # 普通用户也可以打开「参数配置」页，但只读：下面返回完整配置视图时，
        # 不会下发任何明文凭据（密钥只有尾号与是否已配置），前端也会锁定所有控件。
        override_keys: list[str] = []
        if OVERRIDE_FILE.exists():
            try:
                override_keys = sorted((json.loads(
                    OVERRIDE_FILE.read_text(encoding="utf-8")) or {}).keys())
            except Exception:
                override_keys = []
        data = {
            "admin": admin,
            # 实时识别总开关
            "rt_enabled": rt_enabled(),
            # 录音识别（腾讯云 TRTC 应用）
            "sdkappid": sdk,
            "sdk_configured": bool(sdk and sdk_key),
            "sdk_secret_tail": sdk_key[-4:] if sdk_key else "",
            # 声纹（账号级 API 密钥）
            "api_configured": bool(sid and skey),
            # 1.16.6：SecretId 与 SecretKey 一样不再明文下发，只给尾号用于显示「已配置」。
            # 保存时输入框留空即表示不修改（见 _save_config），所以不需要回填原值。
            "secretid_tail": sid[-4:] if sid else "",
            "secretkey_tail": skey[-4:] if skey else "",
            # 当前声纹来源（1.11.5）：tencent / local
            "vp_provider": vp_provider(),
            "threshold": vp_threshold(),
            "vp_threshold_tc": float(CFG.get("VP_THRESHOLD", "70") or 70),
            "vp_local_model": vp_local_model(),
            "vp_local_threshold": float(CFG.get("VP_LOCAL_THRESHOLD", "55") or 55),
            "vp_local_health": (local_sv_health()
                                if (vp_local_like() or _SV_HEALTH["at"])
                                else {"ok": None}),
            # 引擎与模型
            "rt_engine": CFG.get("TC_RT_ENGINE", "bigmodel"),
            "engine": CFG.get("TC_ENGINE", "bigmodel"),
            "language": CFG.get("TC_LANGUAGE", "zh"),
            # 识别来源（1.11.0）：tencent / local
            "rt_provider": asr_provider("rt"),
            "off_provider": asr_provider("off"),
            "local_url": local_asr_base(),
            "local_model": local_asr_model(),
            "local_diarize": local_diarize_enabled(),
            "local_diarize_model": local_diarize_model(),
            # Qwen（阿里云百炼，1.12.0）
            "qwen_configured": bool(qwen_api_key()),
            "qwen_key_tail": qwen_api_key()[-4:] if qwen_api_key() else "",
            "qwen_base_url": qwen_base_url(),
            "qwen_ws_url": qwen_ws_url(),
            "qwen_model_off": qwen_model("off"),
            "qwen_model_rt": qwen_model("rt"),
            "qwen_diarize": qwen_diarize_enabled(),
            "qwen_speaker_count": str(CFG.get("QWEN_SPEAKER_COUNT", "0") or "0"),
            "qwen_language": str(CFG.get("QWEN_LANGUAGE", "zh") or "zh"),
            # 只有真的在用本地识别（或已经探过一次）才去探活，避免打开后台白等 4 秒
            "local_health": ({k: v for k, v in local_asr_health().items() if k != "at"}
                             if (_LOCAL_HEALTH["at"] or asr_provider("rt") == "local"
                                 or asr_provider("off") == "local")
                             else {"ok": None}),
            "llm_base_url": CFG.get("LLM_BASE_URL", ""),
            "llm_model": CFG.get("LLM_MODEL", ""),
            "llm_configured": bool(llm),
            "llm_provider": llm_provider(),
            # WorkBuddy 取用方式（1.18.0）：internal=内置 CLI（默认），external=外部中继
            "wb_mode": wb_mode(),
            "wb_internal": _wb_internal_status(),
            "wb_llm_base_url": wb_llm_base(),
            "wb_llm_model": wb_llm_model(),
            "wb_llm_configured": bool(wb_llm_token()) or (wb_mode() == "internal" and bool(_wb_internal_status().get("authenticated"))),
            "wb_llm_token_tail": (wb_llm_token()[-4:] if wb_llm_token() else ""),
            "llm_active_configured": bool(
                (wb_llm_token() or (wb_mode() == "internal" and _wb_internal_status().get("authenticated")))
                if llm_provider() == "workbuddy" else llm),
            # 费用估算单价（元/小时、元/千次、元/百万 token）
            "ai_price": {
                "asr_hour": ai_price("ASR_HOUR"),
                "vp_kcall": ai_price("VP_KCALL"),
                "llm_in": ai_price("LLM_IN"),
                "llm_out": ai_price("LLM_OUT"),
                "qwen_off_in": ai_price("QWEN_OFF_IN"),
                "qwen_off_out": ai_price("QWEN_OFF_OUT"),
                "qwen_rt_in": ai_price("QWEN_RT_IN"),
                "qwen_rt_out": ai_price("QWEN_RT_OUT"),
            },
            # 诊断
            "override_keys": override_keys,
            "override_path": str(OVERRIDE_FILE),
            "version": VERSION,
        }
        data["voiceprint"] = (bool(local_sv_health().get("ok")) if vp_local_like()
                              else bool(sid and skey))
        data["threshold"] = vp_threshold()
        if not admin:
            # 普通用户只读视图：去掉服务器路径，只保留模型/链路等展示用信息。
            # （凭据对所有角色都只下发尾号，无需在这里另行清空。）
            data["override_path"] = ""
            data["override_keys"] = []
        return self._send_json(data)

    # 管理页允许在线修改的键
    CONFIG_KEYS = ("TC_SDKAPPID", "TC_SECRETKEY", "TC_API_SECRETID", "TC_API_SECRETKEY",
                   "VP_THRESHOLD", "VP_PROVIDER", "VP_LOCAL_MODEL", "VP_LOCAL_THRESHOLD",
                   "RT_ENABLED", "TC_RT_ENGINE", "TC_ENGINE", "TC_LANGUAGE",
                   "ASR_RT_PROVIDER", "ASR_OFF_PROVIDER", "ASR_LOCAL_URL", "ASR_LOCAL_MODEL",
                   "ASR_LOCAL_DIARIZE", "ASR_LOCAL_DIARIZE_MODEL",
                   "QWEN_API_KEY", "QWEN_BASE_URL", "QWEN_MODEL_OFF", "QWEN_MODEL_RT",
                   "QWEN_DIARIZE", "QWEN_SPEAKER_COUNT", "QWEN_LANGUAGE",
                   "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                   "LLM_PROVIDER", "WB_MODE", "WB_LLM_BASE_URL", "WB_LLM_TOKEN", "WB_LLM_MODEL",
                   "AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                   "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT",
                   "AI_PRICE_QWEN_OFF_IN", "AI_PRICE_QWEN_OFF_OUT",
                   "AI_PRICE_QWEN_RT_IN", "AI_PRICE_QWEN_RT_OUT",
                   "TMEET_AUTO_SYNC", "TMEET_SYNC_HOUR", "TMEET_SYNC_DAYS")

    def _save_config(self):
        _, _, admin = self._identity()
        if not admin:
            return self._send_json({"detail": "只有管理员能改配置"}, 403)
        ctype = self.headers.get("Content-Type", "")
        body = self._read_body()
        if "application/json" in ctype:
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        else:
            payload = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        patch = {}
        for key in self.CONFIG_KEYS:
            val = payload.get(key)
            if val is not None and str(val).strip():
                patch[key] = str(val).strip()
        if not patch:
            return self._send_json({"detail": "没有要修改的配置"}, 400)

        if "ASR_LOCAL_DIARIZE" in patch:
            patch["ASR_LOCAL_DIARIZE"] = (
                "1" if patch["ASR_LOCAL_DIARIZE"].strip().lower() in _TRUTHY else "0")
        if "ASR_LOCAL_DIARIZE_MODEL" in patch:
            patch["ASR_LOCAL_DIARIZE_MODEL"] = (
                re.sub(r"[^A-Za-z0-9._-]", "", patch["ASR_LOCAL_DIARIZE_MODEL"]) or "wespeaker")
        if "QWEN_DIARIZE" in patch:
            patch["QWEN_DIARIZE"] = (
                "1" if patch["QWEN_DIARIZE"].strip().lower() in _TRUTHY else "0")
        if "QWEN_BASE_URL" in patch:
            u = patch["QWEN_BASE_URL"].strip().rstrip("/")
            if not u.lower().startswith(("http://", "https://")):
                return self._send_json({"detail": "Qwen 接口地址必须以 http:// 或 https:// 开头"}, 400)
            patch["QWEN_BASE_URL"] = u
        if "QWEN_MODEL_OFF" in patch:
            patch["QWEN_MODEL_OFF"] = (
                re.sub(r"[^A-Za-z0-9._-]", "", patch["QWEN_MODEL_OFF"])
                or "qwen-audio-3.1-asr-flash-filetrans")
        if "QWEN_MODEL_RT" in patch:
            patch["QWEN_MODEL_RT"] = (
                re.sub(r"[^A-Za-z0-9._-]", "", patch["QWEN_MODEL_RT"])
                or "qwen-audio-3.1-asr-flash-streaming")
        if "QWEN_SPEAKER_COUNT" in patch:
            try:
                n = int(str(patch["QWEN_SPEAKER_COUNT"]).strip() or "0")
            except ValueError:
                return self._send_json({"detail": "预估说话人数应为 0（自动）或 2~100 的整数"}, 400)
            if n != 0 and not 2 <= n <= 100:
                return self._send_json({"detail": "预估说话人数应为 0（自动）或 2~100 的整数"}, 400)
            patch["QWEN_SPEAKER_COUNT"] = str(n)
        if "QWEN_LANGUAGE" in patch:
            lang = re.sub(r"[^A-Za-z0-9_,-]", "", patch["QWEN_LANGUAGE"].strip())
            patch["QWEN_LANGUAGE"] = lang or "auto"
        if "VP_THRESHOLD" in patch:
            try:
                thr = float(patch["VP_THRESHOLD"])
            except ValueError:
                return self._send_json({"detail": "声纹阈值必须是数字"}, 400)
            if not 50 <= thr <= 99:
                return self._send_json({"detail": "声纹阈值应在 50~99 之间"}, 400)
            patch["VP_THRESHOLD"] = str(int(thr)) if thr.is_integer() else str(thr)
        if "VP_PROVIDER" in patch:
            v = patch["VP_PROVIDER"].strip().lower()
            if v in ("builtin", "embedded", "internal"):
                v = "builtin"
            if v not in ("tencent", "local", "builtin"):
                return self._send_json({"detail": "声纹来源只能是 tencent、local 或 builtin（内置模型）"}, 400)
            patch["VP_PROVIDER"] = v
            if v == "builtin":
                patch.setdefault("VP_LOCAL_MODEL", "wespeaker")
                patch["VP_LOCAL_MODEL"] = "wespeaker"
        if "VP_LOCAL_MODEL" in patch:
            patch["VP_LOCAL_MODEL"] = (re.sub(r"[^A-Za-z0-9._-]", "", patch["VP_LOCAL_MODEL"])
                                       or "wespeaker")
        if "VP_LOCAL_THRESHOLD" in patch:
            try:
                thr = float(patch["VP_LOCAL_THRESHOLD"])
            except ValueError:
                return self._send_json({"detail": "本地声纹阈值必须是数字"}, 400)
            if not 30 <= thr <= 95:
                return self._send_json({"detail": "本地声纹阈值应在 30~95 之间（对应余弦 0.30~0.95）"}, 400)
            patch["VP_LOCAL_THRESHOLD"] = str(int(thr)) if thr.is_integer() else str(thr)
        if "RT_ENABLED" in patch:
            v = patch["RT_ENABLED"].strip().lower()
            patch["RT_ENABLED"] = "1" if v in _TRUTHY else "0"
        for key in ("ASR_RT_PROVIDER", "ASR_OFF_PROVIDER"):
            if key in patch:
                v = patch[key].strip().lower()
                if v == "wb":
                    v = "workbuddy"
                allowed = ("tencent", "local", "qwen", "workbuddy")
                if v not in allowed:
                    tip = ("实时识别来源只能是 tencent、local、qwen 或 workbuddy"
                           if key == "ASR_RT_PROVIDER"
                           else "整段识别来源只能是 tencent、local、qwen 或 workbuddy")
                    return self._send_json({"detail": tip}, 400)
                patch[key] = v
        if "ASR_LOCAL_URL" in patch and not patch["ASR_LOCAL_URL"].lower().startswith(
                ("http://", "https://")):
            return self._send_json({"detail": "本地识别地址必须以 http:// 或 https:// 开头"}, 400)
        if "ASR_LOCAL_MODEL" in patch:
            patch["ASR_LOCAL_MODEL"] = re.sub(r"[^A-Za-z0-9._-]", "", patch["ASR_LOCAL_MODEL"]) or "paraformer"
        if "LLM_BASE_URL" in patch and not patch["LLM_BASE_URL"].lower().startswith(
                ("http://", "https://")):
            return self._send_json({"detail": "LLM 接口地址必须以 http:// 或 https:// 开头"}, 400)
        if "LLM_PROVIDER" in patch:
            v = patch["LLM_PROVIDER"].strip().lower()
            if v in ("wb", "workbuddy"):
                patch["LLM_PROVIDER"] = "workbuddy"
            elif v in ("", "api", "openai"):
                patch["LLM_PROVIDER"] = "api"
            else:
                return self._send_json({"detail": "纪要来源只能是 api 或 workbuddy"}, 400)
        if "WB_MODE" in patch:
            v = patch["WB_MODE"].strip().lower()
            if v in ("internal", "builtin", "embedded", "cli", "local"):
                patch["WB_MODE"] = "internal"
            elif v in ("external", "relay", "remote"):
                patch["WB_MODE"] = "external"
            else:
                return self._send_json({"detail": "WorkBuddy 取用方式只能是 internal（内置 CLI）或 external（外部中继）"}, 400)
        if "WB_LLM_BASE_URL" in patch:
            u = patch["WB_LLM_BASE_URL"].strip().rstrip("/")
            if not u:
                patch["WB_LLM_BASE_URL"] = "http://127.0.0.1:23882"
            elif not u.lower().startswith(("http://", "https://")):
                return self._send_json({"detail": "WorkBuddy 中继地址必须以 http:// 或 https:// 开头"}, 400)
            else:
                patch["WB_LLM_BASE_URL"] = u
        if "WB_LLM_MODEL" in patch:
            patch["WB_LLM_MODEL"] = (
                re.sub(r"[^A-Za-z0-9._:/-]", "", patch["WB_LLM_MODEL"].strip())
                or "deepseek-v4.1-flash")
        if "WB_LLM_TOKEN" in patch:
            patch["WB_LLM_TOKEN"] = patch["WB_LLM_TOKEN"].strip()
        if "TC_SDKAPPID" in patch and not patch["TC_SDKAPPID"].isdigit():
            return self._send_json({"detail": "SDKAppID 应该是纯数字"}, 400)
        for key in ("AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                    "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT",
                    "AI_PRICE_QWEN_OFF_IN", "AI_PRICE_QWEN_OFF_OUT",
                    "AI_PRICE_QWEN_RT_IN", "AI_PRICE_QWEN_RT_OUT"):
            if key in patch:
                try:
                    val = float(patch[key])
                except ValueError:
                    return self._send_json({"detail": f"{key} 必须是数字"}, 400)
                if not 0 <= val <= 100000:
                    return self._send_json({"detail": f"{key} 超出合理范围（0~100000）"}, 400)
                patch[key] = str(val)

        if "TMEET_SYNC_HOUR" in patch:
            try:
                h = int(patch["TMEET_SYNC_HOUR"])
            except ValueError:
                return self._send_json({"detail": "同步时间应是 0~23 的整数"}, 400)
            if not 0 <= h <= 23:
                return self._send_json({"detail": "同步时间应是 0~23 的整数"}, 400)
            patch["TMEET_SYNC_HOUR"] = str(h)
        if "TMEET_SYNC_DAYS" in patch:
            try:
                d = int(patch["TMEET_SYNC_DAYS"])
            except ValueError:
                return self._send_json({"detail": "同步天数应是 1~90 的整数"}, 400)
            if not 1 <= d <= 90:
                return self._send_json({"detail": "同步天数应是 1~90 的整数"}, 400)
            patch["TMEET_SYNC_DAYS"] = str(d)
        if "TMEET_AUTO_SYNC" in patch:
            v = patch["TMEET_AUTO_SYNC"].lower()
            patch["TMEET_AUTO_SYNC"] = "on" if v in ("on", "1", "true", "yes") else "off"

        current = {}
        if OVERRIDE_FILE.exists():
            try:
                current = json.loads(OVERRIDE_FILE.read_text(encoding="utf-8")) or {}
            except Exception:
                current = {}
        current.update(patch)
        try:
            tmp = OVERRIDE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(OVERRIDE_FILE)
        except OSError as e:
            return self._send_json({"detail": f"写入配置失败: {e}"}, 500)
        CFG.update(patch)
        _SV_HEALTH["at"] = 0.0   # 切了来源/模型，下次重新探本地声纹服务
        print(f"[config] updated keys: {sorted(patch)}", flush=True)
        sid = (CFG.get("TC_API_SECRETID") or "").strip()
        return self._send_json({
            "ok": True,
            "updated": sorted(patch),
            "api_configured": bool(sid and (CFG.get("TC_API_SECRETKEY") or "").strip()),
            "secretid_tail": sid[-4:] if sid else "",
        })
