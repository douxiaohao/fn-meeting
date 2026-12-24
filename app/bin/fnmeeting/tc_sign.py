"""腾讯云 UserSig 与 API 3.0 签名（声纹接口用）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import zlib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .aicalls import log_ai_call
from .config import CFG


def gen_usersig(sdkappid: str, secretkey: str, userid: str, expire: int = 86400) -> str:
    cur = int(time.time())
    raw = (
        f"TLS.identifier:{userid}\n"
        f"TLS.sdkappid:{sdkappid}\n"
        f"TLS.time:{cur}\n"
        f"TLS.expire:{expire}\n"
    )
    sig = base64.b64encode(
        hmac.new(secretkey.encode(), raw.encode(), hashlib.sha256).digest()
    ).decode()
    payload = {
        "TLS.ver": "2.0",
        "TLS.identifier": str(userid),
        "TLS.sdkappid": int(sdkappid),
        "TLS.expire": int(expire),
        "TLS.time": int(cur),
        "TLS.sig": sig,
    }
    compressed = zlib.compress(json.dumps(payload).encode())
    return base64.b64encode(compressed).decode().replace("+", "*").replace("/", "-").replace("=", "_")

TC_API_HOST = "asr.tencentcloudapi.com"
TC_API_SERVICE = "asr"
TC_API_VERSION = "2019-06-14"

def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def _api_creds() -> tuple[str, str]:
    sid = (CFG.get("TC_API_SECRETID") or "").strip()
    skey = (CFG.get("TC_API_SECRETKEY") or "").strip()
    if not sid or not skey:
        raise RuntimeError("未配置腾讯云账号 API 密钥，声纹功能不可用")
    return sid, skey

# 声纹各 Action 的记账口径：(能力, 中文动作, 是否计费调用)
TC_ACTION_META = {
    "VoicePrintEnroll": ("vp", "声纹注册", True),
    "VoicePrintGroupVerify": ("vp", "声纹比对", True),
    "VoicePrintVerify": ("vp", "声纹比对(1:1)", True),
    "VoicePrintGroupList": ("vp", "声纹分组查询", False),
    "VoicePrintCount": ("vp", "声纹数量查询", False),
    "VoicePrintDelete": ("vp", "声纹删除", False),
    "VoicePrintList": ("vp", "声纹列表查询", False),
}

def tc_api(action: str, payload: dict, timeout: int = 30) -> dict:
    """调用腾讯云 API 3.0，成功失败都记一条 AI 流水。"""
    kind, label, billed = TC_ACTION_META.get(action, ("vp", action, False))
    t0 = time.time()
    try:
        out = _tc_api_raw(action, payload, timeout)
    except Exception as e:
        log_ai_call(kind, label, provider="tencent", model="VPR", ok=False,
                    ms=(time.time() - t0) * 1000, detail=str(e))
        raise
    log_ai_call(kind, label, provider="tencent", model="VPR", ok=True,
                ms=(time.time() - t0) * 1000,
                amount=1 if billed else 0, unit="call" if billed else "",
                cost=None if billed else 0.0)
    return out

def _tc_api_raw(action: str, payload: dict, timeout: int = 30) -> dict:
    """调用腾讯云 API 3.0（TC3-HMAC-SHA256），返回 Response 体。"""
    sid, skey = _api_creds()
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    ctype = "application/json; charset=utf-8"
    ts = int(time.time())
    date = time.strftime("%Y-%m-%d", time.gmtime(ts))
    scope = f"{date}/{TC_API_SERVICE}/tc3_request"
    canonical = (
        f"POST\n/\n\ncontent-type:{ctype}\nhost:{TC_API_HOST}\n\n"
        f"content-type;host\n{_sha256_hex(body)}"
    )
    to_sign = f"TC3-HMAC-SHA256\n{ts}\n{scope}\n{_sha256_hex(canonical.encode())}"
    k_date = hmac.new(("TC3" + skey).encode(), date.encode(), hashlib.sha256).digest()
    k_service = hmac.new(k_date, TC_API_SERVICE.encode(), hashlib.sha256).digest()
    k_signing = hmac.new(k_service, b"tc3_request", hashlib.sha256).digest()
    sig = hmac.new(k_signing, to_sign.encode(), hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": ctype,
        "Host": TC_API_HOST,
        "Authorization": (f"TC3-HMAC-SHA256 Credential={sid}/{scope}, "
                          f"SignedHeaders=content-type;host, Signature={sig}"),
        "X-TC-Action": action,
        "X-TC-Version": TC_API_VERSION,
        "X-TC-Timestamp": str(ts),
        "X-TC-Region": "ap-guangzhou",
    }
    req = Request(f"https://{TC_API_HOST}", data=body, method="POST", headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except URLError as e:
        raise RuntimeError(f"网络不可达: {e.reason}") from e
    out = data.get("Response") or {}
    err = out.get("Error")
    if err:
        raise RuntimeError(f"{err.get('Code')}: {err.get('Message')}")
    return out
