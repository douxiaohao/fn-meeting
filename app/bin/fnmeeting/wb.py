"""WorkBuddy：实时语音识别、登录与积分、整段识别、纪要生成（LLM 调用与提示词）。"""

from __future__ import annotations

import io
import json
import os
import re
import time
import uuid
import wave
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .aicalls import log_ai_call
from .cloud import (
    http_json,
    llm_provider,
    wb_llm_base,
    wb_llm_chat,
    wb_llm_check,
    wb_llm_http,
    wb_llm_model,
    wb_llm_token,
)
from .config import CFG, SUMMARY_PROMPT, TEXT_PROMPT, UPLOAD_DIR, norm_source, wb_mode
from .db import kv_get, kv_set
from .media import _decode_to_pcm
from .voiceprint import apply_speaker_names, fix_report_speaker_names, with_vp_name_hint

WB_ASR_MODEL = "cloud-asr-3"

# 1.14.5：整段识别也支持走 WorkBuddy（中继 POST /api/v1/asr → 云端 /agenttool/v1/asr）。
# 云端整段接口只返回一整段纯文本（没有逐句时间轴、也没有 speaker 字段），所以：
#   · 逐字稿按句末标点拆行，每行不带 [开始,结束,spk:N] 前缀 → 不分说话人；
#   · 声纹自动认人在 process_meeting 里跳过（提取不出各说话人的声音片段）。
# 长音频按 WB_ASR_CHUNK_SECONDS 切成 16k 单声道 WAV 分段送识别，再把文本拼回。
# 云端 /agenttool/v1/asr 单次上传上限 3MB（整个 multipart 请求体），16k/16bit 单声道
# WAV 每秒 32000 字节 → 单段最多约 80 秒（2.56MB）；给大就会 502
# "failed to parse multipart form, ensure file size is under 3MB"，所以这里硬性封顶 80 秒。
WB_ASR_CHUNK_SECONDS = int(os.environ.get("WB_ASR_CHUNK_SECONDS", "80"))

WB_ASR_MAX_CHUNK_SECONDS = 80
WB_ASR_PARALLEL = 3  # 分段并发数（保序拼回）
_WB_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;])")
_WB_ASR_STATUS = {"at": 0.0, "data": {}}

def wb_asr_http(method: str, path: str, raw: bytes | None = None,
                timeout: int = 20, content_type: str = "application/octet-stream",
                headers: dict | None = None) -> dict:
    """调 WorkBuddy 中继的语音识别端点：Bearer 令牌 + 原始字节体。"""
    base = wb_llm_base()
    token = wb_llm_token()
    if not token:
        raise RuntimeError("未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）")
    url = base + path
    hdrs = {"Authorization": f"Bearer {token}"}
    if raw is not None:
        hdrs["Content-Type"] = content_type
    if headers:
        hdrs.update(headers)
    req = Request(url, data=raw, method=method, headers=hdrs)
    try:
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        msg = text[:300]
        try:
            d = json.loads(text)
            msg = (d.get("error") or d.get("detail") or d.get("msg") or msg) if isinstance(d, dict) else msg
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"WorkBuddy 语音识别 HTTP {e.code}：{msg}") from e
    except URLError as e:
        raise RuntimeError(f"连不上 WorkBuddy 中继（{url}）：{getattr(e, 'reason', e)}") from e
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"WorkBuddy 语音识别返回不是 JSON：{body[:200]!r}") from e

def workbuddy_separates_speakers() -> bool:
    """当前 WorkBuddy 通道的整段识别是否带说话人分离。

    内置 CLI 走云端 wb-asr 异步任务（带说话人分离与逐句时间轴）；
    外部中继走 /agenttool/v1/asr，只返回整段纯文本。界面与自动认人按此区分。
    """
    return wb_mode() == "internal"

def wb_asr_status(force: bool = False, ttl: int = 30) -> dict:
    """WorkBuddy 语音识别的就绪状态（令牌是否找到/账号/到期时间），缓存 ttl 秒。

    内置 CLI 模式直接读本地登录态文件；外部中继模式访问中继 /api/v1/asr/status。
    """
    if wb_mode() == "internal":
        from . import wb_internal
        return wb_internal.asr_status()
    now = time.time()
    if not force and _WB_ASR_STATUS["data"] and now - _WB_ASR_STATUS["at"] < ttl:
        return _WB_ASR_STATUS["data"]
    try:
        d = wb_asr_http("GET", "/api/v1/asr/status", timeout=8)
    except Exception as e:  # noqa: BLE001
        d = {"ok": False, "error": str(e)}
    if not isinstance(d, dict):
        d = {"ok": False, "error": "WorkBuddy 中继返回格式异常"}
    if not d.get("ok") and not d.get("error"):
        d["error"] = str(d.get("hint") or "容器内语音识别未就绪")
    _WB_ASR_STATUS.update({"at": now, "data": d})
    return d

def wb_asr_check() -> dict:
    """检测 WorkBuddy 通道：纪要网关 + 语音识别令牌状态（不产生任何模型/识别调用）。"""
    if wb_mode() == "internal":
        from . import wb_internal
        return wb_internal.asr_check()
    g = wb_llm_check()
    st = wb_asr_status(force=True)
    tf = st.get("token_file_state") if isinstance(st.get("token_file_state"), dict) else {}
    tok = st.get("token") if isinstance(st.get("token"), dict) else {}
    asr_ok = bool(st.get("ok"))
    out = {
        "ok": bool(g.get("ok") and asr_ok),
        "base_url": g.get("base_url", ""),
        "model": g.get("model", ""),
        "gateway": g.get("gateway", ""),
        "version": g.get("version", ""),
        "provider": g.get("provider", ""),
        "configured": bool(wb_llm_token()),
        "asr_ok": asr_ok,
        "asr_model": str(st.get("model") or WB_ASR_MODEL),
        "asr_uid_tail": str(tf.get("uid_tail") or tok.get("uid_tail") or ""),
        "asr_nickname": str(tf.get("nickname") or ""),
        "asr_token_exp": str(tf.get("expires_at") or tok.get("exp") or ""),
        "asr_refreshable": bool(tf.get("refreshable")),
        "asr_error": str(st.get("error") or ("" if asr_ok else st.get("hint") or "语音识别未就绪")),
        "error": "",
    }
    if not out["ok"]:
        out["error"] = str(g.get("error") or out["asr_error"] or "WorkBuddy 通道未就绪")
    return out

# 容器内 WorkBuddy 登录失效后，在参数配置页重新登录：本应用只把请求转给中继，
# 由中继走官方「浏览器登录」流程（创建登录状态 → 用户浏览器登录 → 轮询取令牌）。
# 令牌只保存在容器中继一侧，本应用不接触、不保存令牌本身。
WB_LOGIN_STATE_RE = re.compile(r"^[0-9A-Za-z-]{16,64}$")

def wb_login_start() -> dict:
    """发起 WorkBuddy 登录，返回网页登录地址（内置模式由内置 CLI 生成）。"""
    if wb_mode() == "internal":
        from .wb_internal import auth
        return auth.login_start()
    d = wb_llm_http("POST", "/api/v1/auth/start", payload={}, timeout=20)
    if not isinstance(d, dict) or not d.get("authUrl"):
        raise RuntimeError(str((d or {}).get("error") or "中继未返回登录地址") if isinstance(d, dict)
                           else "中继返回格式异常")
    return {"state": str(d.get("state") or ""), "url": str(d["authUrl"]),
            "expires_in": int(d.get("expiresIn") or 1800)}

def wb_login_poll(state: str) -> dict:
    """查询登录结果；成功时中继已写好令牌文件与桌面端会话文件。"""
    state = str(state or "").strip()
    if not WB_LOGIN_STATE_RE.match(state):
        raise RuntimeError("登录状态参数无效")
    if wb_mode() == "internal":
        from .wb_internal import auth
        return auth.login_poll(state)
    d = wb_llm_http("GET", f"/api/v1/auth/poll?state={state}", timeout=20)
    if not isinstance(d, dict):
        raise RuntimeError("中继返回格式异常")
    out = {"ok": bool(d.get("ok")), "done": bool(d.get("done")), "error": str(d.get("error") or "")}
    if d.get("done"):
        acc = d.get("account") if isinstance(d.get("account"), dict) else {}
        out.update({
            "account": {"nickname": str(acc.get("nickname") or ""), "uid_tail": str(acc.get("uid_tail") or "")},
            "expires_at": str(d.get("expires_at") or ""),
            "desktop_restart_needed": bool(d.get("desktop_restart_needed")),
            "desktop_error": str(d.get("desktop_error") or ""),
        })
    return out

def wb_login_desktop_restart() -> dict:
    """让中继重启容器内的 WorkBuddy 桌面客户端（新会话在重启后生效）。"""
    if wb_mode() == "internal":
        return {"ok": True, "hint": "内置 WorkBuddy CLI 无需重启客户端，登录后即时生效"}
    d = wb_llm_http("POST", "/api/v1/auth/desktop-restart", payload={}, timeout=15)
    if not isinstance(d, dict):
        raise RuntimeError("中继返回格式异常")
    return {"ok": bool(d.get("ok")), "hint": str(d.get("hint") or "重启指令已发出")}

WB_CREDITS_HISTORY_KEY = "wb_credits_history"
WB_CREDITS_HISTORY_MAX = 30

def _wb_credits_history() -> list:
    """读取积分查询历史（最新在前），持久化在 kv 表，最多保留 30 条。"""
    try:
        raw = kv_get(WB_CREDITS_HISTORY_KEY, "")
        arr = json.loads(raw) if raw else []
        return [x for x in arr if isinstance(x, dict)][:WB_CREDITS_HISTORY_MAX]
    except Exception:  # noqa: BLE001
        return []

def _wb_credits_record(out: dict) -> None:
    """把一次积分查询（成功或失败）追加进历史，供后台弹窗倒序查看。"""
    rec = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": bool(out.get("ok")),
        "total": out.get("total"),
        "subscription": out.get("subscription", ""),
        "is_paid_user": bool(out.get("is_paid_user")),
        "groups": out.get("groups") or [],
        "packages": out.get("packages", 0),
        "nickname": out.get("nickname", ""),
        "uid_tail": out.get("uid_tail", ""),
        "error": out.get("error", ""),
    }
    hist = [rec] + _wb_credits_history()
    kv_set(WB_CREDITS_HISTORY_KEY, json.dumps(hist[:WB_CREDITS_HISTORY_MAX], ensure_ascii=False))

def _wb_credits_query_once() -> dict:
    """查询 WorkBuddy 中继登录账号（容器内乌托小邦）的积分余额；只读，不触发签到/派猫。"""
    out = {
        "ok": False, "total": None, "subscription": "", "is_paid_user": False,
        "groups": [], "packages": 0, "nickname": "", "uid_tail": "", "error": "",
    }
    try:
        if wb_mode() == "internal":
            from . import wb_internal
            d = wb_internal.credits_query()
        else:
            d = wb_llm_http("GET", "/api/v1/rewards/credits", timeout=15)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
        return out
    if not isinstance(d, dict):
        out["error"] = "WorkBuddy 中继返回格式异常"
        return out
    acc = d.get("account") if isinstance(d.get("account"), dict) else {}
    out["nickname"] = str(acc.get("nickname") or "")
    out["uid_tail"] = str(acc.get("uid_tail") or "")
    if not d.get("ok"):
        out["error"] = str(d.get("error") or d.get("hint") or "WorkBuddy 积分查询失败")
        return out
    cr = d.get("credits") if isinstance(d.get("credits"), dict) else {}
    out["ok"] = True
    out["total"] = cr.get("total")
    out["subscription"] = str(cr.get("subscription") or "")
    out["is_paid_user"] = bool(cr.get("is_paid_user"))
    out["groups"] = [
        {"name": str(g.get("name") or ""), "remain": g.get("remain", 0), "total": g.get("total", 0)}
        for g in (cr.get("groups") or [])
        if isinstance(g, dict) and (g.get("remain") or 0) > 0
    ]
    out["packages"] = len([
        p for p in (cr.get("packages") or [])
        if isinstance(p, dict) and (p.get("remain") or 0) > 0
    ])
    return out

def wb_credits_query() -> dict:
    """查一次积分并落一条历史记录；返回本次结果 + history（按查询时间倒序，首项为本次）。"""
    out = _wb_credits_query_once()
    try:
        _wb_credits_record(out)
        out["history"] = _wb_credits_history()
    except Exception as e:  # noqa: BLE001
        print(f"[wb-credits] history failed: {e}", flush=True)
        out["history"] = []
    return out

def _wb_split_sentences(text: str) -> list[str]:
    """把 WorkBuddy 返回的整段纯文本按句末标点拆成行（仅排版/校对用，无时间戳）。"""
    out: list[str] = []
    for para in (text or "").splitlines():
        para = para.strip()
        if not para:
            continue
        for part in _WB_SENT_SPLIT.split(para):
            part = part.strip()
            if part:
                out.append(part)
    return out

def transcribe_workbuddy(audio_path: Path, meeting_id: str = "") -> str:
    """整段识别走 WorkBuddy：ffmpeg 解码成 16k 单声道 PCM，按时间切 WAV 分段（每段 ≤ 80 秒），
    并发 POST 中继 /api/v1/asr（Bearer 令牌），按顺序把返回的纯文本按句拼成逐字稿。

    WorkBuddy 云端整段接口只给整段文本，没有逐句时间戳与说话人分离，
    所以逐字稿不带 [开始,结束,spk:N] 前缀（parse_transcript_lines 会当成
    无说话人的普通段），声纹自动认人在 process_meeting 里会被跳过。
    """
    if wb_mode() == "internal":
        from . import wb_internal
        return wb_internal.transcribe(audio_path, meeting_id=meeting_id)
    t0 = time.time()
    sec = 0.0
    err = ""
    tmp_pcm = UPLOAD_DIR / f".wb_{uuid.uuid4().hex}.pcm"
    chunk_sec = max(10, min(WB_ASR_CHUNK_SECONDS, WB_ASR_MAX_CHUNK_SECONDS))
    chunks = 0
    out_lines: list[str] = []

    def _post_chunk(idx: int, raw: bytes) -> str:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(raw)
        wav = buf.getvalue()
        last_err = ""
        for attempt in range(2):
            try:
                d = wb_asr_http(
                    "POST", "/api/v1/asr", raw=wav,
                    timeout=max(180, chunk_sec), content_type="audio/wav",
                    headers={"X-Audio-Mime": "audio/wav",
                             "X-Audio-Name": f"chunk{idx:03d}.wav"})
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
                if attempt == 0:
                    time.sleep(0.8)
                    continue
                raise
            if not isinstance(d, dict) or not d.get("ok"):
                msg = (d.get("error") if isinstance(d, dict) else "") or "中继未返回识别结果"
                last_err = f"WorkBuddy 整段识别失败：{msg}"
                if attempt == 0:
                    time.sleep(0.8)
                    continue
                raise RuntimeError(last_err)
            return str(d.get("text") or "")
        raise RuntimeError(last_err or "WorkBuddy 整段识别失败")

    try:
        _decode_to_pcm(audio_path, tmp_pcm)
        size = tmp_pcm.stat().st_size
        sec = size / 32000.0
        step = chunk_sec * 32000
        total_chunks = max(1, (size + step - 1) // step)
        results: dict[int, str] = {}
        pending: dict = {}
        idx = 0

        def _collect(done):
            for f in done:
                i = pending.pop(f)
                results[i] = f.result()

        with tmp_pcm.open("rb") as fh, ThreadPoolExecutor(max_workers=WB_ASR_PARALLEL) as ex:
            try:
                while True:
                    raw = fh.read(step)
                    if not raw:
                        break
                    idx += 1
                    fut = ex.submit(_post_chunk, idx, raw)
                    pending[fut] = idx
                    if len(pending) >= WB_ASR_PARALLEL:
                        done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
                        _collect(done)
                while pending:
                    done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
                    _collect(done)
            except Exception:
                for f in list(pending):
                    f.cancel()
                raise

        for i in range(1, idx + 1):
            chunks += 1
            seg_lines = _wb_split_sentences(results.get(i, ""))
            if not seg_lines:
                continue
            if total_chunks > 1:
                out_lines.append(f"[第 {i} 段]")
            out_lines.extend(seg_lines)
    except Exception as e:  # noqa: BLE001
        err = str(e)
        raise
    finally:
        try:
            tmp_pcm.unlink(missing_ok=True)
        except OSError:
            pass
        log_ai_call("asr", "录音文件识别", provider="workbuddy",
                    model=WB_ASR_MODEL, meeting_id=meeting_id, ok=not err,
                    ms=(time.time() - t0) * 1000, amount=sec if not err else 0.0,
                    unit="sec", cost=0.0,
                    detail=err or (f"WorkBuddy 整段识别 {chunks} 段 / {len(out_lines)} 行"
                                   "（纯文本，无说话人分离）"))
    if not out_lines:
        raise RuntimeError("WorkBuddy 整段识别没有返回任何文字（音频可能全程无人声）")
    return "\n".join(out_lines)

def llm_complete(system_prompt: str, user_prompt: str, action: str,
                 *, temperature: float = 0.3, timeout: int = 300,
                 est_in_chars: int | None = None) -> str:
    """通用大模型调用（纪要生成 / AI 编辑纪要共用），并写入 AI 调用流水。

    provider 跟「AI 纪要」配置：workbuddy=客户端中继（无 usage，token 按字数估算、记 0 元），
    api=OpenAI 兼容接口（有 usage 用 usage，缺失时估算并标注）。
    """
    t0 = time.time()
    if llm_provider() == "workbuddy":
        model = wb_llm_model()
        try:
            text = wb_llm_chat(system_prompt, user_prompt, model,
                               temperature=temperature, timeout=timeout)
        except Exception as e:
            log_ai_call("llm", action, provider="workbuddy", model=model, ok=False,
                        ms=(time.time() - t0) * 1000, detail=str(e))
            raise
        # 中继不回 usage，按中文字数粗估 token，费用记 0（复用本机已登录客户端）
        src_len = len(user_prompt) if est_in_chars is None else int(est_in_chars)
        in_t = int((src_len + len(system_prompt)) / 1.5)
        out_t = int(len(text) / 1.5)
        note = "WorkBuddy 通道；usage 缺失，token 为估算值"
        log_ai_call("llm", action, provider="workbuddy", model=model,
                    ms=(time.time() - t0) * 1000, amount=in_t + out_t, unit="token",
                    in_tokens=in_t, out_tokens=out_t, cost=0.0, detail=note)
        return text
    key = CFG.get("LLM_API_KEY", "")
    model = CFG.get("LLM_MODEL", "deepseek-chat")
    if not key:
        raise RuntimeError("未配置 AI 接口 Key")
    base = CFG.get("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "stream": False,
    }
    try:
        resp = http_json(f"{base}/chat/completions", body, timeout=timeout,
                         headers={"Authorization": f"Bearer {key}"})
    except Exception as e:
        log_ai_call("llm", action, provider="llm", model=model, ok=False,
                    ms=(time.time() - t0) * 1000, detail=str(e))
        raise

    usage = resp.get("usage") or {}
    in_t = int(usage.get("prompt_tokens") or 0)
    out_t = int(usage.get("completion_tokens") or 0)
    note = ""
    if not in_t and not out_t:
        # 少数中转网关不回 usage，按字数粗估（中文约 1.5 字/token），标注清楚是估算
        src_len = len(user_prompt) if est_in_chars is None else int(est_in_chars)
        in_t = int(src_len / 1.5) + len(system_prompt) // 2
        out_t = int(len(str(resp.get("choices") or "")) / 4)
        note = "usage 缺失，token 为估算值"
    log_ai_call("llm", action, provider="llm", model=model,
                ms=(time.time() - t0) * 1000, amount=in_t + out_t, unit="token",
                in_tokens=in_t, out_tokens=out_t, detail=note)

    try:
        return resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise RuntimeError(f"接口返回异常: {str(resp)[:200]}") from e

def summarize(transcript: str, action: str = "生成纪要",
              prompt: str | None = None, label: str = "会议逐字稿",
              owner_uid: str = "") -> str:
    sys_prompt = with_vp_name_hint(prompt or SUMMARY_PROMPT, owner_uid)
    user_msg = f"{label}：\n{transcript}"
    return llm_complete(sys_prompt, user_msg, action, est_in_chars=len(transcript))

def summarize_by_source(text: str, source: str, action: str = "生成纪要",
                        owner_uid: str = "", speaker_map: dict | None = None) -> str:
    """按来源选提示词：文本导入的原文不是时间轴逐字稿，要用另一套提示。

    speaker_map 必须传「原始逐字稿」配「发言人映射」：是否带时间轴/说话人分段要在
    替换成姓名之前判断（重新生成纪要曾先替换成姓名再判断，导致误用纯文本提示词）。
    """
    if norm_source(source) == "text":
        return summarize(text, action=action, prompt=TEXT_PROMPT, label="导入原文",
                         owner_uid=owner_uid)
    return summarize_transcript(text, speaker_map=speaker_map, action=action,
                                owner_uid=owner_uid)

# 1.14.5：逐字稿里没有 [开始,结束,spk:N] 标记时（WorkBuddy 整段识别只有纯文本、
# 无时间轴无说话人分离）改用这套提示词，否则模型会因「不是带时间轴的逐字稿」拒绝整理。
PLAIN_TRANSCRIPT_PROMPT = (
    "请把以下会议转写文本整理成结构化会议纪要，严格按这五部分输出，用 Markdown 标题分节："
    "1) 会议主题；2) 讨论要点；3) 达成的结论；4) 待办事项（每条含负责人和截止时间，"
    "原文没提就写「未指定」）；5) 未决问题。保留原文中的数字、金额、日期和专有名词，"
    "不要编造内容。"
    "注意：这份转写是纯文本，没有逐句时间戳，也没有说话人分离或发言人标记；"
    "请直接按文字内容整理，不要因为没有时间轴/发言人标记而拒绝或要求补充，"
    "也不要臆测每句话是谁说的（待办负责人只写原文明确提到的）。"
)

def _has_spk_segments(transcript: str) -> bool:
    # spk: 后面既可能是编号（0/1），也可能是已经替换好的姓名（张三 / 说话人1）
    return bool(re.search(r"\[\d+:\d+(?:\.\d+)?,\d+:\d+(?:\.\d+)?,\s*spk:[^\]\r\n]+\]",
                          transcript or ""))

def summarize_transcript(transcript: str, speaker_map: dict | None = None,
                         action: str = "生成纪要", owner_uid: str = "") -> str:
    """逐字稿 → 纪要：有 [开始,结束,spk:...] 分段时走默认提示词；纯文本走 PLAIN_TRANSCRIPT_PROMPT。"""
    text = apply_speaker_names(transcript, speaker_map or {})
    if _has_spk_segments(transcript):
        out = summarize(text, action=action, owner_uid=owner_uid)
    else:
        out = summarize(text, action=action, prompt=PLAIN_TRANSCRIPT_PROMPT,
                        label="会议逐字稿（纯文本，无说话人分离）", owner_uid=owner_uid)
    # 1.20.4：模型把生僻姓氏写成常见姓氏（窦晓浩 → 邓晓浩）时兜底改回名单写法
    if speaker_map:
        try:
            out = fix_report_speaker_names(out, speaker_map, owner_uid)
        except Exception:  # noqa: BLE001
            pass
    return out
