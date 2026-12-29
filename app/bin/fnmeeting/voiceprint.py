"""声纹跨会议自动认人：入库、比对、模版管理、迁移与纪要重生成。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .aicalls import ai_bind, log_ai_call
from .config import UPLOAD_DIR
from .db import db_connect, kv_get, kv_set
from .local_ai import (
    _cosine,
    _emb_floats,
    local_sv_embed,
    local_sv_health,
    vp_db_provider,
    vp_local_like,
    vp_local_model,
    vp_provider,
    vp_threshold,
)
from .media import audio_seconds, find_ffmpeg
from .report_versions import record_report_version
from .tc_sign import _api_creds, tc_api
from .textutil import parse_transcript_lines


def _group_hash(seed: str, prefix: str, width: int = 20) -> str:
    n = int.from_bytes(hashlib.sha1(seed.encode()).digest()[:8], "big")
    letters = "abcdefghijklmnopqrstuvwxyz"
    out = []
    while n:
        n, r = divmod(n, 26)
        out.append(letters[r])
    return prefix + ("".join(out) or "a")[:width]

def group_id_for(project: str) -> str:
    """把项目名映射成合法的 GroupId（只允许大小写字母 + 下划线）。

    1.5.0 起声纹不再按项目分组，这个函数只用来读历史项目组（迁移/兜底）。
    """
    project = (project or "").strip()
    if not project:
        return "g_default"
    return _group_hash(project, "g_")

def group_id_for_user(uid: str) -> str:
    """每个登录账号一个声纹组：同一个人换项目、换设备都是同一份声纹。"""
    uid = (uid or "").strip()
    if not uid:
        return "g_local"
    return _group_hash(uid, "u_")

def speaker_spans(segments: list, spk: int, min_sec: float = 3.0) -> list[tuple[float, float]]:
    """把某个说话人的发言合并成连续区间，按长度降序返回。"""
    spans: list[list[float]] = []
    for s in segments:
        if s.get("spk") != spk or s.get("start") is None or s.get("end") is None:
            continue
        if spans and s["start"] - spans[-1][1] <= 1.2:
            spans[-1][1] = max(spans[-1][1], s["end"])
        else:
            spans.append([s["start"], s["end"]])
    good = [(a, b) for a, b in spans if b - a >= min_sec]
    good.sort(key=lambda x: x[1] - x[0], reverse=True)
    return good

def cut_wav(src: Path, start: float, dur: float, out: Path, max_sec: float = 20.0) -> bool:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False
    dur = min(max(dur, 1.0), max_sec)
    r = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
         "-i", str(src), "-ac", "1", "-ar", "16000", "-acodec", "pcm_s16le",
         "-f", "wav", str(out)],
        capture_output=True,
    )
    return r.returncode == 0 and out.exists() and out.stat().st_size > 32000

def voiceprint_enroll(group: str, name: str, wav: Path) -> tuple[str, bytes | None]:
    """把一段音频注册进声纹库，返回 (VoicePrintId, 本地向量或 None)。

    腾讯模式返回云端给的 VoicePrintId；本地模式生成 lvp_ 前缀的本地 ID，
    向量随行存进 voiceprints.embedding，不调腾讯云。
    """
    if vp_local_like():
        t0 = time.time()
        try:
            emb = local_sv_embed(wav)
        except Exception as e:  # noqa: BLE001
            log_ai_call("vp", "声纹注册", provider="local", model=vp_local_model(),
                        ok=False, ms=(time.time() - t0) * 1000, amount=1, unit="call",
                        cost=0.0, detail=str(e))
            raise
        log_ai_call("vp", "声纹注册", provider="local", model=vp_local_model(),
                    ok=True, ms=(time.time() - t0) * 1000, amount=1, unit="call",
                    cost=0.0, detail="本地声纹入库")
        return "lvp_" + uuid.uuid4().hex[:16], emb
    data = base64.b64encode(wav.read_bytes()).decode()
    if len(data) > 2 * 1024 * 1024:
        raise RuntimeError("注册音频超过 2MB，换一段更短的")
    resp = tc_api("VoicePrintEnroll", {
        "VoiceFormat": 1, "SampleRate": 16000, "Data": data,
        "SpeakerNick": name[:32], "GroupId": group,
    })
    return str((resp.get("Data") or {}).get("VoicePrintId") or ""), None

_VP_STATE = {"ts": 0.0, "checked": False, "running": False, "ok": None, "error": ""}

# 探针会真的一次 VoicePrintGroupVerify（约 ¥0.004/次），而进程每次重启都要探一次的话
# 就成了白花钱。成功结果落库复用 7 天，失败只记 10 分钟（怕把一次抖动记成长期不可用）。
_VP_PROBE_KV = "vp_probe"

_VP_OK_TTL = 7 * 86400

def _vp_probe_load() -> dict:
    try:
        raw = kv_get(_VP_PROBE_KV, "")
        d = json.loads(raw) if raw else {}
        return {"ok": bool(d.get("ok")), "ts": float(d.get("ts") or 0),
                "error": str(d.get("error") or "")}
    except Exception:  # noqa: BLE001
        return {"ok": False, "ts": 0.0, "error": ""}

def _vp_probe_save(st: dict) -> None:
    try:
        kv_set(_VP_PROBE_KV, json.dumps({
            "ok": bool(st.get("ok")), "ts": int(st.get("ts") or 0),
            "error": str(st.get("error") or "")[:200]}, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass

def vp_health(force: bool = False, ttl: int = 600) -> dict:
    """探测声纹「比对」接口是否真的可用。

    注册/查询接口开通不代表比对接口开通，很多账号会卡在这里，所以单独探一次。
    探针用 1 秒静音 wav，只关心接口给不给过，不关心比对结果。
    结果先落库：成功的 7 天内不再重复探测，失败的 10 分钟后允许重探。
    """
    now = time.time()
    if vp_local_like():
        # 本地声纹：只探 speech-lab 有没有这个模型，不花钱、不用落库
        h = local_sv_health(force=force)
        return {"ts": now if h.get("ok") else 0.0, "checked": True, "running": False,
                "ok": bool(h.get("ok")), "error": h.get("error") or ""}
    if not force and _VP_STATE["checked"] and now - _VP_STATE["ts"] < ttl:
        return dict(_VP_STATE)
    if not force:
        disk = _vp_probe_load()
        alive = _VP_OK_TTL if disk["ok"] else ttl
        if disk["ts"] and now - disk["ts"] < alive:
            _VP_STATE.update(ts=disk["ts"], checked=True, running=False,
                             ok=disk["ok"], error=disk["error"])
            return dict(_VP_STATE)
    try:
        _api_creds()
    except RuntimeError as e:
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
        _vp_probe_save(_VP_STATE)
        return dict(_VP_STATE)

    groups: list[str] = []
    probe_bind = ai_bind("", "", "声纹服务探测").push()
    try:
        resp = tc_api("VoicePrintGroupList", {})
        groups = [str(g) for g in ((resp.get("Data") or {}).get("GroupIds") or [])]
    except Exception as e:  # noqa: BLE001
        probe_bind.pop()
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
        _vp_probe_save(_VP_STATE)
        return dict(_VP_STATE)

    try:
        import io
        import wave
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)
        tc_api("VoicePrintGroupVerify", {
            "VoiceFormat": 1, "SampleRate": 16000,
            "Data": base64.b64encode(buf.getvalue()).decode(),
            "GroupId": groups[0] if groups else group_id_for(""), "TopN": 1,
        })
        _VP_STATE.update(ts=now, checked=True, ok=True, error="")
    except Exception as e:  # noqa: BLE001
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
    finally:
        probe_bind.pop()
    _vp_probe_save(_VP_STATE)
    return dict(_VP_STATE)

def vp_health_async() -> dict:
    """非阻塞版：没探过就后台探一次，本次先返回当前已知状态。"""
    st = _VP_STATE
    if st["checked"] or st["running"]:
        return dict(st)
    st["running"] = True

    def _run() -> None:
        try:
            vp_health(force=True)
        except Exception:  # noqa: BLE001
            pass
        finally:
            st["running"] = False

    threading.Thread(target=_run, daemon=True).start()
    return dict(st)

def vp_groups_for_owner(owner_uid: str) -> list[str]:
    """检索用的组顺序：先本账号的组，再补这个账号名下还留在旧项目组里的声纹。

    1.5.0 之前声纹按项目分组，迁移没跑完或重新注册失败时，旧组里还有这个人的声纹，
    留着兜底；正常情况下只有一组，声纹比对调用从「最多 5 组」降到 1 组。
    """
    primary = group_id_for_user(owner_uid)
    groups: list[str] = [primary]
    try:
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT group_id FROM voiceprints WHERE owner_uid=? AND group_id<>''"
                " AND group_id<>? ORDER BY updated_at DESC LIMIT 2", (owner_uid or "", primary)
            ).fetchall()
        for r in rows:
            g = str(r["group_id"] or "").strip()
            if g and g not in groups:
                groups.append(g)
    except Exception as e:  # noqa: BLE001
        print(f"[voiceprint] legacy group lookup failed: {e}", flush=True)
    return groups[:3]

def voiceprint_identify(group: str, wav: Path,
                        owner_uid: str = "") -> tuple[str, float, str]:
    """组内 1:N 检索，返回得分最高的 (SpeakerNick, Score, VoicePrintId)；没结果给 ("", 0, "")。

    带上 VoicePrintId 是为了回答「这次是拿哪一份模版认出来的」——声纹库的模版行要显示
    「最后会议 + 当时相似度」，会议追溯也要按模版精确列出用过它的会议。
    owner_uid 非空时严格限定只比对这个人自己名下的声纹（旧项目组里可能混着别人的模版）。
    """
    if vp_local_like():
        t0 = time.time()
        q = _emb_floats(local_sv_embed(wav))
        with db_connect() as conn:
            if owner_uid:
                rows = conn.execute(
                    "SELECT name, voiceprint_id, embedding FROM voiceprints"
                    " WHERE group_id=? AND provider='local' AND owner_uid=?"
                    "   AND embedding IS NOT NULL AND length(embedding)>0",
                    (group, owner_uid)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT name, voiceprint_id, embedding FROM voiceprints"
                    " WHERE group_id=? AND provider='local'"
                    "   AND embedding IS NOT NULL AND length(embedding)>0",
                    (group,)).fetchall()
        best_name, best_score, best_vpid = "", 0.0, ""
        for r in rows:
            v = _emb_floats(r["embedding"])
            if len(v) != len(q):
                continue
            score = round(_cosine(q, v) * 100.0, 1)
            if score > best_score:
                best_name = str(r["name"] or "")
                best_vpid = str(r["voiceprint_id"] or "")
                best_score = score
        log_ai_call("vp", "声纹比对", provider="local", model=vp_local_model(),
                    ok=True, ms=(time.time() - t0) * 1000, amount=1, unit="call",
                    cost=0.0, detail=f"1:N 候选 {len(rows)} 条")
        return best_name, best_score, best_vpid
    data = base64.b64encode(wav.read_bytes()).decode()
    if len(data) > 2 * 1024 * 1024:
        return "", 0.0, ""
    resp = tc_api("VoicePrintGroupVerify", {
        "VoiceFormat": 1, "SampleRate": 16000, "Data": data,
        "GroupId": group, "TopN": 5,
    })
    tops = ((resp.get("Data") or {}).get("VerifyTops")) or []
    allowed: set[str] = set()
    if owner_uid:
        # 腾讯云端检索只认组，旧组里可能混有别人名下的声纹：按本地台账再过滤一次
        with db_connect() as conn:
            allowed = {str(r["voiceprint_id"] or "") for r in conn.execute(
                "SELECT voiceprint_id FROM voiceprints"
                " WHERE owner_uid=? AND provider='tencent' AND voiceprint_id<>''",
                (owner_uid,)).fetchall()}
    best_name, best_score, best_vpid = "", 0.0, ""
    for t in tops:
        try:
            score = float(t.get("Score") or 0)
        except (TypeError, ValueError):
            continue
        vpid = str(t.get("VoicePrintId") or "")
        if owner_uid and vpid not in allowed:
            continue
        if score > best_score:
            best_name = str(t.get("SpeakerId") or "")
            best_vpid = vpid
            best_score = score
    return best_name, best_score, best_vpid

def auto_identify_speakers(meeting_id: str, audio_path: Path, owner_uid: str,
                           transcript: str) -> tuple[dict, dict]:
    """对新会议里的每个 spk 做 1:N 声纹检索，命中就自动写名字。

    检索范围是会议归属人自己的声纹组（1.5.0 起按登录用户存，不再按项目）。
    返回 (found, debug)。debug 里带组信息、每个说话人的最高分和错误原因，
    这样界面上能说清「为什么没认出来」，而不是静默失败。
    """
    provider = vp_provider()
    debug: dict = {"provider": provider, "group": group_id_for_user(owner_uid),
                   "pool": 0, "calls": 0, "scores": {}, "error": ""}
    if vp_local_like(provider):
        h = local_sv_health()
        if not h.get("ok"):
            debug["error"] = h.get("error") or "本地声纹服务不可用"
            return {}, debug
    else:
        try:
            _api_creds()
        except RuntimeError as e:
            debug["error"] = str(e)
            return {}, debug
    segments = parse_transcript_lines(transcript)
    spks = sorted({s["spk"] for s in segments if s.get("spk") is not None})
    if not spks:
        return {}, debug

    threshold = vp_threshold()
    vp_bind = ai_bind(meeting_id).push()
    groups = ([group_id_for_user(owner_uid)] if vp_local_like(provider)
              else vp_groups_for_owner(owner_uid))
    debug["pool"] = len(groups)
    tmp_dir = UPLOAD_DIR / f"{meeting_id}_vp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    found: dict[str, dict] = {}
    try:
        for spk in spks:
            spans = speaker_spans(segments, spk)
            if not spans:
                continue
            best_name, best_score, best_vpid = "", 0.0, ""
            stop = False
            # 最多试 3 段区间：某段基本没人声（NoHumanVoice）时换更长的段再试
            for start, end in spans[:3]:
                wav = tmp_dir / f"spk{spk}.wav"
                if not cut_wav(audio_path, start, end - start, wav):
                    continue
                retry_span = False
                for gid in groups:
                    try:
                        name, score, vpid = voiceprint_identify(gid, wav, owner_uid)
                    except Exception as e:  # noqa: BLE001
                        err = str(e)
                        debug["calls"] = debug.get("calls", 0) + 1
                        if vp_local_like(provider):
                            # 本地没有腾讯那套错误码：连不上/模型异常就记下来换下一段
                            if not debug["error"]:
                                debug["error"] = err
                            retry_span = True
                            print(f"[voiceprint] local spk{spk}: {err}", flush=True)
                            continue
                        # 分组里没有有效声纹：正常情况，换下一个组
                        if "NotExistentVoicePrintGroup" in err:
                            continue
                        # 切片没人声/超长：换一段区间再试
                        if "NoHumanVoice" in err or "ErrorVoicedataTooLong" in err:
                            retry_span = True
                            continue
                        # 欠费、未开通属于账号级硬错误，换组换切片都没用
                        if any(t in err for t in ("UserNotRegistered", "unopened",
                                                  "HasNoFreeAmount", "no free amount")):
                            stop = True
                        if not debug["error"]:
                            debug["error"] = err
                            print(f"[voiceprint] spk{spk} {gid}: {err}", flush=True)
                        if stop:
                            break
                        continue
                    debug["calls"] = debug.get("calls", 0) + 1
                    if score > best_score:
                        best_name, best_score, best_vpid = name, score, vpid
                    if best_score >= threshold and best_name:
                        break
                if stop or (best_score >= threshold and best_name) or not retry_span:
                    break
            if stop:
                break
            if best_score > 0:
                debug["scores"][str(spk)] = {"name": best_name,
                                             "score": round(best_score, 1)}
            if best_name and best_score >= threshold:
                found[str(spk)] = {"name": best_name, "score": round(best_score, 1),
                                   "vp": best_vpid}
    finally:
        for p in tmp_dir.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass
        vp_bind.pop()
    return found, debug

MAX_VP_TEMPLATES = int(os.environ.get("VP_MAX_TEMPLATES", "3"))
VP_GROUP_CAP = 20          # 腾讯云硬限制：一个 group 最多 20 个说话人 ID

def vp_group_used(group: str) -> int:
    """这个组已经占了多少个云端说话人 ID（22 个额度，含所有模版）。本地库不限额。"""
    with db_connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c FROM voiceprints WHERE group_id=? AND voiceprint_id<>''"
            " AND provider='tencent'", (group,)).fetchone()
    return int((row["c"] if row else 0) or 0)

def vp_template_count(owner_uid: str, name: str) -> int:
    """同一个人在当前声纹库里的模版数（腾讯/本地分开算，切换来源不互相占名额）。"""
    with db_connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c FROM voiceprints WHERE owner_uid=? AND name=?"
            " AND voiceprint_id<>'' AND provider=?", (owner_uid, name, vp_db_provider())).fetchone()
    return int((row["c"] if row else 0) or 0)

def vp_name_taken(owner_uid: str, name: str) -> bool:
    """当前声纹库里是否已经有这个名字（含只有姓名、没注册成功的占位行）。"""
    if not name:
        return False
    with db_connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM voiceprints WHERE owner_uid=? AND name=? AND provider=? LIMIT 1",
            (owner_uid, name, vp_db_provider())).fetchone()
    return row is not None

def vp_known_names(owner_uid: str, limit: int = 500) -> list[str]:
    """声纹库里该账号登记过的所有姓名（含只有姓名的预设、腾讯/本地两库合并去重）。

    1.16.0 起生成纪要时把这些姓名写进提示词，供模型纠正同音/近音的人名转写。
    只用于「参考」，不会替代 speaker_map，也不会因此把没出现的人写进纪要。
    1.18.0 把上限从 120 提到 500：姓名超过 120 个时，较早登记的参会人会被漏掉，
    纪要里出现同音字时模型就无从纠正（如声纹库有「包忆雯」却写成「包一文」）。
    """
    uid = str(owner_uid or "").strip()
    if not uid:
        return []
    try:
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT name, MAX(updated_at) AS u FROM voiceprints"
                " WHERE owner_uid=? AND TRIM(name)<>'' GROUP BY name"
                " ORDER BY u DESC LIMIT ?", (uid, int(limit))).fetchall()
    except Exception as e:  # noqa: BLE001
        print(f"[voiceprint] known names query failed: {e}", flush=True)
        return []
    out: list[str] = []
    seen: set[str] = set()
    for r in rows:
        n = str(r["name"] or "").strip()
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out

def with_vp_name_hint(sys_prompt: str, owner_uid: str) -> str:
    """把声纹库姓名作为「纠错参考」追加到纪要提示词后面；库里没有姓名时原样返回。

    1.18.0：从「优先按上面的姓名书写」改成硬规则——同音/近音/错字人名一律改成名单写法、
    全文统一，且不得保留错字或加「（原文称…）」「（转写为…）」之类括号注释。
    原来的措辞太软，模型会一会儿纠正、一会儿照抄逐字稿错字（如把「包忆雯」写成「包一文」），
    还会在纪要里写出「陆遥（原文称"陆阳"）」这种影响阅读的注记。
    """
    names = vp_known_names(owner_uid)
    if not names:
        return sys_prompt
    return (
        sys_prompt
        + "\n\n【声纹库姓名参考】本账号声纹库里登记过的姓名有：" + "、".join(names) + "。"
        "这些是本次参会人姓名的权威写法，请严格按以下规则纠正逐字稿里的人名转写错误：\n"
        "1. 逐字稿正文、spk:xxx 发言人称呼中出现的人名，只要与上面某个姓名读音相同或相近、"
        "字形相近（包括被识别成同音字、近音字、错别字或写成别的字），一律改写为名单里的写法；"
        "例如名单里是「李晓明」、逐字稿写成「李小明」，纪要里一律写「李晓明」。"
        "生僻姓氏必须逐字照抄名单，不要改写成更常见的姓氏（例如名单是「窦晓浩」，"
        "不要写成「邓晓浩」「豆晓浩」），只出现在 spk:姓名 标签里的发言人姓名同样适用。\n"
        "2. 同一个人的姓名在「讨论要点」「达成的结论」「待办事项负责人」等全文所有位置"
        "必须写法完全一致，不能有的地方写对、有的地方还留着错字。\n"
        "3. 直接写纠正后的姓名，不要保留错别字，也不要加「（原文称“某某”）」「（转写为“某某”）」"
        "「（疑为某某）」之类的括号注释或说明。\n"
        "4. 但只有原文确实提到该人、或上下文明确指向该人时才使用，"
        "不要把原文没有出现、指向不明的姓名写进纪要，也不要臆测某句话是谁说的。"
    )

# 1.20.4：模型偶尔会把生僻姓氏写错（把「窦晓浩」写成「邓晓浩」），逐字稿里没念出姓名、
# 只在 spk: 标签里出现时更容易发生——提示词只是软约束，这里在纪要生成后做一次确定性的
# 字形纠错：参会说话人的姓名里，与名单只差一个字、且处于「发言人」语境（后接发言动词
# 或前面是引导字/行首）的写法，一律改回名单写法；本身就在声纹库名单里的姓名不动。
_REPORT_SPEAKER_VERBS = (
    "提到", "表示", "指出", "认为", "说", "介绍", "说明", "补充", "询问", "回答",
    "强调", "同意", "提议", "建议", "负责", "确认", "解释", "称", "问", "答",
    "主持", "演示", "汇报", "跟进", "牵头", "反馈", "提出", "讲到", "分享",
    "提醒", "安排", "要求", "通知", "总结", "回复", "记录", "展示", "整理",
    "继续", "明确", "同步", "计划", "希望", "透露", "追问", "反问", "回应",
    "声称", "重申", "承认", "否认", "质疑", "告知",
)
_REPORT_NAME_LEADS = set("由向给让跟和与请叫同及对为、：:，,。（(「『“\" \t\n-*•")


def _is_cjk_name(s: str) -> bool:
    return bool(s) and all("\u4e00" <= ch <= "\u9fff" for ch in s)


def fix_report_speaker_names(report: str, speaker_map: dict | None,
                             owner_uid: str = "") -> str:
    """纪要生成后的确定性人名纠错（1.20.4）。

    只处理本场会议 speaker_map 里登记的说话人姓名：如果纪要里出现「和该姓名等长、
    只差一个字」且不在声纹库名单里的写法（典型是姓氏被写成常见的同形近音字，
    如 窦晓浩 → 邓晓浩），并且它处在发言人语境，就改回名单写法。
    不认识的姓名、只差两字以上的写法、占位称呼（说话人1）一律不动。
    """
    text = report or ""
    names: list[str] = []
    for v in (speaker_map or {}).values():
        n = str(v or "").strip()
        if len(n) >= 2 and _is_cjk_name(n) and n not in names:
            names.append(n)
    if not text or not names:
        return text
    try:
        known = {str(x).strip() for x in vp_known_names(owner_uid) if str(x).strip()}
    except Exception:  # noqa: BLE001
        known = set()
    known.update(names)
    out: list[str] = []
    i, total = 0, len(text)
    while i < total:
        hit = False
        for name in names:
            size = len(name)
            if i + size > total:
                continue
            cand = text[i:i + size]
            if cand == name or not _is_cjk_name(cand) or cand in known:
                continue
            if sum(1 for a, b in zip(cand, name) if a == b) < size - 1:
                continue
            before = text[i - 1] if i > 0 else "\n"
            after = text[i + size:i + size + 6]
            if after.startswith(_REPORT_SPEAKER_VERBS) or before in _REPORT_NAME_LEADS:
                out.append(name)
                i += size
                hit = True
                break
        if not hit:
            out.append(text[i])
            i += 1
    return "".join(out)


def record_vp_matches(meeting_id: str, owner_uid: str, found: dict) -> int:
    """把这次自动认人的结果落成流水：哪场会、哪个说话人、命中哪份模版、多少分。

    只记自动命中的（有相似度才有意义）。重复识别时先清掉这场会的旧记录，
    避免「重新识别声纹」点两次就多出一堆重复行。
    """
    rows = []
    now = int(time.time())
    for spk, info in (found or {}).items():
        name = str(info.get("name") or "").strip()
        if not name:
            continue
        rows.append((owner_uid or "", meeting_id, str(spk), name,
                     str(info.get("vp") or ""), float(info.get("score") or 0), now))
    with db_connect() as conn:
        conn.execute("DELETE FROM vp_matches WHERE meeting_id=?", (meeting_id,))
        if rows:
            conn.executemany(
                "INSERT INTO vp_matches"
                " (owner_uid, meeting_id, spk, name, voiceprint_id, score, ts)"
                " VALUES (?,?,?,?,?,?,?)", rows)
    return len(rows)

def template_last_meetings(limit: int = 5000) -> dict[str, dict]:
    """每份模版（voiceprint_id）最近一次被自动命中：{vpid: {meeting_id,title,score,ts}}。"""
    out: dict[str, dict] = {}
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT vm.voiceprint_id, vm.meeting_id, vm.score, vm.ts,"
            " COALESCE(NULLIF(m.title,''),'') AS title"
            " FROM vp_matches vm JOIN meetings m ON m.id=vm.meeting_id"
            " WHERE vm.voiceprint_id<>'' ORDER BY vm.ts DESC, vm.id DESC LIMIT ?",
            (limit,)).fetchall()
    for r in rows:
        vpid = str(r["voiceprint_id"] or "")
        if vpid and vpid not in out:
            out[vpid] = {
                "meeting_id": str(r["meeting_id"] or ""),
                "title": str(r["title"] or ""),
                "score": round(float(r["score"] or 0), 1),
                "ts": int(r["ts"] or 0),
            }
    return out

def speaker_usage() -> dict[tuple, dict]:
    """每个 (账号, 姓名) 的引用情况：多少场会议用到、最后一次是什么时候、那场会属于哪个项目。

    直接扫会议表的 speaker_map，比 SQL LIKE 准：不会把「李」算进「李四」。
    会议按 created_at 倒序扫，所以第一次遇到某个人时的那一行就是「最后一次使用」——
    「最后项目」要的是「最近一次拿他开会时的项目」，不是「最后注册模版时的项目」，
    这两个值在自动命中（不注册新模版）或没音频无法注册时会差很远。
    """
    out: dict[tuple, dict] = {}
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT id, owner_uid, project, created_at, title, speaker_map FROM meetings"
            " WHERE speaker_map<>'' ORDER BY created_at DESC LIMIT 5000").fetchall()
    for r in rows:
        try:
            smap = json.loads(r["speaker_map"] or "{}") or {}
        except Exception:  # noqa: BLE001
            continue
        seen = set()
        for v in smap.values():
            n = str(v).strip()
            if not n or n in seen:
                continue
            seen.add(n)
            k = (r["owner_uid"] or "", n)
            cur = out.get(k)
            if cur is None:
                out[k] = {
                    "meetings": 1,
                    "last_at": int(r["created_at"] or 0),
                    "last_project": str(r["project"] or "").strip(),
                    # 「最后会议」：最近一次在会议里用到他的那一场（标题可能为空）
                    "last_meeting_id": str(r["id"] or ""),
                    "last_title": str(r["title"] or ""),
                }
            else:
                cur["meetings"] += 1
    return out

def speaker_use_counts() -> dict[tuple, int]:
    """老接口：只要「用了多少场会议」这个数。"""
    return {k: v["meetings"] for k, v in speaker_usage().items()}

def voiceprint_delete(group: str, voiceprint_id: str) -> None:
    """从云端删掉一份模版。删不掉就抛异常，调用方决定要不要继续。
    """
    if not voiceprint_id:
        return
    tc_api("VoicePrintDelete", {"GroupId": group, "VoicePrintId": voiceprint_id})

def enroll_meeting_speakers(meeting_id: str, audio_path: Path, owner_uid: str, project: str,
                            speaker_map: dict, transcript: str,
                            modes: dict | None = None) -> dict:
    """把这次人工命名 / 从声纹库选择的说话人音频注册进「这个账号」的声纹库。

    1.9.0 起入库只有两个入口，都由前端在保存时声明（modes: {spk: "new"|"pick"}）：
      · new  —— 给「新面孔」起了一个新名字：库里没有这个名字就建新分组并写入第一份模版；
                已经有同名（含只登记了姓名、没注册成功的占位行）就按已有的人处理，追加模版，
                绝不再产生第二个同名分组；
      · pick —— 从声纹库下拉里选了已有的人：给那个分组追加一份模版。
    自动命中的人一律不入库（都能认出来了，再加一份只是白占一个云端 ID 名额）。

    三条护栏不变：
      · 同一场会议同一个人只加一次（重复点保存不会重复计费）；
      · 腾讯云模式每人最多 MAX_VP_TEMPLATES 份，超了不再注册（原有模版照常参与比对）；
        本地库不设份数上限（向量只占数据库空间，不占云端名额），同一场会议只入一次，其余场景可一直追加；
      · 腾讯云一个 group 最多 20 个说话人 ID，满了跳过并提示去后台清理。
    返回 {"ok": 新增模版数, "skip": 跳过数, "full": 是否撞到容量上限, "last": 最后一条说明}。
    """
    out = {"ok": 0, "skip": 0, "full": False, "last": ""}
    provider = vp_db_provider()
    if provider == "local":
        h = local_sv_health()
        if not h.get("ok"):
            out["last"] = h.get("error") or "本地声纹服务不可用"
            return out
    else:
        try:
            _api_creds()
        except RuntimeError as e:
            out["last"] = str(e)
            return out
    segments = parse_transcript_lines(transcript)
    group = group_id_for_user(owner_uid)
    tmp_dir = UPLOAD_DIR / f"{meeting_id}_enroll"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    enroll_bind = ai_bind(meeting_id).push()
    try:
        for spk, name in speaker_map.items():
            name = str(name).strip()
            if not name:
                continue
            try:
                spk_i = int(spk)
            except (TypeError, ValueError):
                continue
            spans = speaker_spans(segments, spk_i)
            if not spans:
                out["skip"] += 1
                out["last"] = (f"说话人{spk_i + 1}（{name}）在这份逐字稿里没有可用片段，"
                               "没切到音频就无法注册")
                print(f"[voiceprint] {name!r} spk={spk_i} 无可用片段，跳过", flush=True)
                continue

            # 这场会议这个人已经加过模版：直接跳过（保存两次不会重复注册）
            with db_connect() as conn:
                dup = conn.execute(
                    "SELECT COUNT(*) c FROM voiceprints"
                    " WHERE owner_uid=? AND name=? AND meeting_id=? AND voiceprint_id<>''"
                    " AND provider=?", (owner_uid, name, meeting_id, provider)).fetchone()
            if dup and dup["c"]:
                out["skip"] += 1
                if not out["last"]:
                    out["last"] = f"「{name}」这场会议的声音已经入过库，没有重复注册"
                continue
            mode = str((modes or {}).get(str(spk)) or "new").strip().lower()
            if mode == "pick" and not vp_name_taken(owner_uid, name):
                # 下拉选的人被别处删掉了：这时候再建组等于把模型名字写错，直接说清楚
                out["skip"] += 1
                out["last"] = (f"声纹库里已经找不到「{name}」（可能刚被删除），"
                               "这次没有入库；要新建请在名字框里重新输入")
                continue
            # 份数上限只针对腾讯云（每个说话人 ID 都占云端 20 个名额之一）；
            # 本地库向量存在自己库里，不设上限，想追加多少份都行。
            if provider == "tencent" and vp_template_count(owner_uid, name) >= MAX_VP_TEMPLATES:
                out["skip"] += 1
                out["last"] = (f"「{name}」已有 {MAX_VP_TEMPLATES} 份模版，"
                               "本次不再追加（后台声纹库可删掉旧模版）")
                print(f"[voiceprint] {name!r} 模版已满 {MAX_VP_TEMPLATES}", flush=True)
                continue
            if provider == "tencent" and vp_group_used(group) >= VP_GROUP_CAP:
                out["full"] = True
                out["skip"] += 1
                out["last"] = (f"云端分组已满（{VP_GROUP_CAP} 个说话人 ID），"
                               "请在后台「声纹库」删掉不用的模版后再命名")
                print(f"[voiceprint] group {group} 已达 {VP_GROUP_CAP} 上限", flush=True)
                continue

            wav = tmp_dir / f"spk{spk_i}.wav"
            picked = None
            for start, end in spans[:3]:
                if cut_wav(audio_path, start, end - start, wav):
                    picked = (start, end)
                    break
            if not picked:
                out["skip"] += 1
                out["last"] = (f"「{name}」的声音切不出来（录音缺失、损坏，或这段说话太短），"
                               "本次没有入库")
                print(f"[voiceprint] {name!r} cut_wav 失败，跳过", flush=True)
                continue
            sec = round(min(picked[1] - picked[0], 20.0), 1)
            try:
                vpid, emb = voiceprint_enroll(group, name, wav)
                out["ok"] += 1
                now_ts = int(time.time())
                with db_connect() as conn:
                    conn.execute(
                        "INSERT INTO voiceprints"
                        " (owner_uid, name, project, group_id, voiceprint_id,"
                        "  meeting_id, seconds, updated_at, enrolled_at, provider, embedding)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (owner_uid, name, project, group, vpid, meeting_id,
                         sec, now_ts, now_ts, provider, emb))
                print(f"[voiceprint] enrolled {name!r} +1 (共"
                      f"{vp_template_count(owner_uid, name)} 份) provider={provider}"
                      f" group={group} vpid={vpid}", flush=True)
            except Exception as e:  # noqa: BLE001
                out["last"] = str(e)
                print(f"[voiceprint] enroll {name} failed: {e}", flush=True)
    finally:
        enroll_bind.pop()
        for p in tmp_dir.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            tmp_dir.rmdir()
        except OSError:
            pass
    return out

def backfill_record_durations() -> dict:
    """1.16.1 一次性修复：旧版录音记录时长来自前端计时（后台标签页会少算），
    按磁盘上实际音频重新探一次；只处理 source='record' 且有音频文件的记录。
    """
    if kv_get("duration_audio_backfill"):
        return {"done": True, "skipped": True}
    fixed = 0
    checked = 0
    with db_connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, audio_file, duration FROM meetings"
            " WHERE source='record' AND audio_file<>'' AND status<>'recording'")]
    for r in rows:
        path = UPLOAD_DIR / os.path.basename(r["audio_file"] or "")
        if not path.is_file() or path.stat().st_size == 0:
            continue
        checked += 1
        try:
            sec = audio_seconds(path)
        except Exception:  # noqa: BLE001
            continue
        if sec <= 0:
            continue
        real = int(sec + 0.5)
        if abs(real - int(r["duration"] or 0)) < 2:
            continue
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET duration=? WHERE id=?", (real, r["id"]))
        fixed += 1
        print(f"[duration] {r['id']} {r['duration']}s -> {real}s", flush=True)
    kv_set("duration_audio_backfill", str(int(time.time())))
    return {"done": True, "checked": checked, "fixed": fixed}

def migrate_voiceprint_owners(force: bool = False) -> dict:
    """1.5.0 一次性迁移：旧「按项目」的声纹登记 → 「按登录用户」的声纹库。

    旧 speakers 行没有归属人，用「同项目 + speaker_map 里出现这个名字」的会议推断；
    然后用那场会议的录音重新注册到该用户的组，成功后尽力删掉旧项目组里的那一份，
    避免同一个人留两份声纹。幂等：voiceprints 里已有该用户同名声纹的直接跳过。
    """
    if vp_local_like():
        return {"done": True, "skipped": True, "error": "当前声纹来源是本地库，旧腾讯声纹无需迁移"}
    if not force and kv_get("vp_owner_migration"):
        return {"done": True, "skipped": True}
    with db_connect() as conn:
        legacy = [dict(r) for r in conn.execute(
            "SELECT project, name, voiceprint_id FROM speakers"
            " ORDER BY updated_at DESC LIMIT 50")]
    stats = {"total": len(legacy), "migrated": 0, "reused": 0, "failed": 0, "removed_old": 0}
    if not legacy:
        kv_set("vp_owner_migration", str(int(time.time())))
        stats["done"] = True
        return stats
    try:
        _api_creds()
    except RuntimeError:
        stats["error"] = "未配置腾讯云密钥，迁移跳过"
        return stats

    bind = ai_bind("", "", "声纹库迁移").push()
    try:
        for row in legacy:
            name = str(row["name"] or "").strip()
            project = str(row["project"] or "").strip()
            old_vpid = str(row["voiceprint_id"] or "").strip()
            if not name:
                continue
            with db_connect() as conn:
                cands = conn.execute(
                    "SELECT id, owner_uid, audio_file, speaker_map, transcript FROM meetings"
                    " WHERE project=? AND speaker_map LIKE ? AND audio_file<>''"
                    " ORDER BY created_at DESC LIMIT 8", (project, f"%{name}%")).fetchall()
            target = None
            for c in cands:
                if (UPLOAD_DIR / (c["audio_file"] or "")).is_file():
                    target = c
                    break
            if not target:
                stats["failed"] += 1
                print(f"[migrate] {name!r} 找不到可用录音，先保留仅登记", flush=True)
                continue
            owner_uid = target["owner_uid"] or ""
            group = group_id_for_user(owner_uid)
            with db_connect() as conn:
                exist = conn.execute(
                    "SELECT enrolled_at FROM voiceprints WHERE owner_uid=? AND name=?",
                    (owner_uid, name)).fetchone()
            if exist and exist["enrolled_at"] > 0:
                stats["reused"] += 1
                continue

            try:
                smap = json.loads(target["speaker_map"] or "{}") or {}
            except Exception:  # noqa: BLE001
                smap = {}
            audio_path = UPLOAD_DIR / (target["audio_file"] or "")
            segments = parse_transcript_lines(target["transcript"] or "")
            tmp_dir = UPLOAD_DIR / f"{target['id']}_migrate"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            vpid = ""
            try:
                for spk in [k for k, v in smap.items() if str(v).strip() == name]:
                    try:
                        spk_i = int(spk)
                    except (TypeError, ValueError):
                        continue
                    spans = speaker_spans(segments, spk_i)
                    if not spans:
                        continue
                    wav = tmp_dir / f"spk{spk_i}.wav"
                    for start, end in spans[:2]:
                        if cut_wav(audio_path, start, end - start, wav):
                            vpid, _ = voiceprint_enroll(group, name, wav)
                            break
                    if vpid:
                        break
            except Exception as e:  # noqa: BLE001
                print(f"[migrate] {name!r} 重新注册失败: {e}", flush=True)
            finally:
                for p in tmp_dir.glob("*"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                try:
                    tmp_dir.rmdir()
                except OSError:
                    pass
            if not vpid:
                stats["failed"] += 1
                print(f"[migrate] {name!r} 没能重新注册，保留旧记录兜底", flush=True)
                continue

            now = int(time.time())
            with db_connect() as conn:
                conn.execute(
                    "INSERT INTO voiceprints"
                    " (owner_uid, name, project, group_id, voiceprint_id, updated_at, enrolled_at)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (owner_uid, name, project, group, vpid, now, now))
            stats["migrated"] += 1
            print(f"[migrate] {name!r} -> owner={owner_uid!r} group={group} vpid={vpid}", flush=True)

            # 旧项目组里那份不删就是「同一个人两份声纹」，尽力删掉（失败不影响）
            if old_vpid:
                try:
                    tc_api("VoicePrintDelete", {"GroupId": group_id_for(project),
                                                "VoicePrintId": old_vpid})
                    stats["removed_old"] += 1
                except Exception as e:  # noqa: BLE001
                    print(f"[migrate] 旧声纹 {old_vpid} 未删除: {e}", flush=True)
        kv_set("vp_owner_migration", str(int(time.time())))
        stats["done"] = True
        return stats
    finally:
        bind.pop()

def apply_speaker_names(transcript: str, speaker_map: dict) -> str:
    """把逐字稿里的 spk:N 换成发言人称呼，编号口径与界面一致（spk:0 → 「说话人1」）。

    即便一个名字都还没登记，也要把裸编号换成「说话人N」：以前这里在 speaker_map
    为空时直接返回原文，模型拿到 spk:0 就照着提示词写成「说话人0」，
    而界面（逐字稿 / 说话人编辑）显示的是 spk+1，于是纪要 0~7、界面 1~8 对不上。
    """
    sm = speaker_map or {}

    def _name(num: str) -> str:
        return sm.get(str(num), f"说话人{int(num) + 1}")

    text = re.sub(r"spk:(\d+)", lambda m: "spk:" + _name(m.group(1)), transcript)
    if sm:
        # 「Speaker N」只在有人工/声纹命名时才替换，避免把原文里 1 起算的编号再 +1
        text = re.sub(r"Speaker\s+(\d+)", lambda m: _name(m.group(1)), text)
    return text

def regenerate_report(meeting_id: str, source: str = "respeaker",
                      actor_uid: str = "", actor_name: str = "", note: str = "") -> bool:
    """按库里当前的 speaker_map 重写纪要。

    说话人改名（手动补名字或声纹命中）后必须重跑，否则纪要里还是旧的「说话人1」。
    每次重写的结果都会记入纪要版本记录（source 默认按说话人重写）。
    """
    with db_connect() as conn:
        row = conn.execute("SELECT transcript, speaker_map, owner_uid FROM meetings WHERE id=?",
                           (meeting_id,)).fetchone()
    if not row:
        return False
    transcript = (row["transcript"] or "").strip()
    if not transcript:
        return False
    try:
        sm = json.loads(row["speaker_map"] or "{}") or {}
    except Exception:
        sm = {}
    from .wb import summarize_transcript  # 延迟导入：wb 在模块级依赖本模块的声纹函数
    report = summarize_transcript(transcript, sm, action="重写纪要",
                                  owner_uid=str(row["owner_uid"] or ""))
    with db_connect() as conn:
        # AI 重写完就是「机器版」了，人工修改标记要清掉
        conn.execute("UPDATE meetings SET report=?, report_edited_at=0, status='done',"
                     " error='' WHERE id=?", (report, meeting_id))
    record_report_version(meeting_id, report, source, actor_uid=actor_uid,
                          actor_name=actor_name, note=note)
    return True

def regenerate_report_async(meeting_id: str, source: str = "respeaker",
                            actor_uid: str = "", actor_name: str = "", note: str = "") -> None:
    """后台重写纪要，不阻塞请求。"""
    def _run() -> None:
        with ai_bind(meeting_id):
            try:
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='summarizing', error='' WHERE id=?",
                                 (meeting_id,))
                regenerate_report(meeting_id, source=source, actor_uid=actor_uid,
                                  actor_name=actor_name, note=note)
            except Exception as e:  # noqa: BLE001
                print(f"[report] regenerate {meeting_id} failed: {e}", flush=True)
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='done', error=? WHERE id=?",
                                 (str(e)[:300], meeting_id))

    threading.Thread(target=_run, daemon=True).start()
