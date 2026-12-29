"""识别调度与后台处理：选提供方转写、静音跳过、识别后自动生成纪要与声纹入库。"""

from __future__ import annotations

import json
import re
import subprocess
import time
import traceback
from pathlib import Path

from .aicalls import ai_bind, log_ai_call
from .cloud import renumber_speakers, transcribe_inline, wb_llm_token
from .config import CFG, TC_INLINE_MAX_BYTES, TC_SEGMENT_SECONDS, UPLOAD_DIR, rt_enabled, wb_mode
from .db import db_connect
from .local_ai import (
    _LOCAL_DIAR_STATE,
    asr_provider,
    local_asr_base,
    local_asr_health,
    local_diarize_enabled,
    transcribe_local,
    vp_provider,
)
from .media import audio_levels, audio_seconds, find_ffmpeg, is_silent, level_text
from .qwen import qwen_api_key, qwen_base_url, qwen_diarize_enabled, transcribe_qwen
from .report_versions import record_report_version
from .voiceprint import auto_identify_speakers, group_id_for_user, record_vp_matches
from .wb import summarize_transcript, transcribe_workbuddy, wb_asr_status, workbuddy_separates_speakers


def rt_ready() -> tuple:
    """实时识别能不能用，返回 (可用, 原因)。"""
    if not rt_enabled():
        return False, "实时识别已在设置里关闭"
    if asr_provider("rt") == "local":
        h = local_asr_health()
        if not h.get("ok"):
            return False, f"连不上本地识别服务（{h.get('url') or local_asr_base()}）"
        return True, ""
    if asr_provider("rt") == "qwen":
        if not qwen_api_key():
            return False, "未配置 Qwen API Key"
        if not qwen_base_url().startswith(("http://", "https://")):
            return False, "Qwen 接口地址无效"
        return True, ""
    if asr_provider("rt") == "workbuddy":
        if wb_mode() == "internal":
            from . import wb_internal
            return wb_internal.ready_for_asr()
        if not wb_llm_token():
            return False, "未配置 WorkBuddy 中继令牌（参数配置 → AI 纪要）"
        st = wb_asr_status()
        if not st.get("ok"):
            return False, "WorkBuddy 语音识别未就绪：" + str(st.get("error") or st.get("hint") or "容器中继未返回就绪")
        return True, ""
    if not (CFG.get("TC_SDKAPPID") or "").strip() or not (CFG.get("TC_SECRETKEY") or "").strip():
        return False, "未配置腾讯云 SDKAppID / SecretKey"
    return True, ""

def prepare_chunks(audio_path: Path) -> list[Path]:
    """把音频压到内联上限内：够小直接用，大了先转码，再不够就切片。"""
    if audio_path.stat().st_size <= TC_INLINE_MAX_BYTES:
        return [audio_path]

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError(
            f"录音超过 {TC_INLINE_MAX_BYTES // 1024 // 1024}MB，需要 ffmpeg 压缩但系统未找到 ffmpeg"
        )

    seg_dir = UPLOAD_DIR / f"{audio_path.stem}_seg"
    seg_dir.mkdir(parents=True, exist_ok=True)
    mp3 = seg_dir / "full.mp3"
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(audio_path),
         "-ac", "1", "-ar", "16000", "-b:a", "24k", str(mp3)],
        check=True, capture_output=True,
    )
    if mp3.stat().st_size <= TC_INLINE_MAX_BYTES:
        return [mp3]

    pattern = seg_dir / "seg_%03d.mp3"
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(mp3),
         "-f", "segment", "-segment_time", str(TC_SEGMENT_SECONDS),
         "-c", "copy", str(pattern)],
        check=True, capture_output=True,
    )
    mp3.unlink(missing_ok=True)
    return sorted(seg_dir.glob("seg_*.mp3"))

def transcribe_file(audio_path: Path, meeting_id: str = "") -> str:
    if asr_provider("off") == "local":
        return transcribe_local(audio_path, meeting_id=meeting_id)
    if asr_provider("off") == "qwen":
        return transcribe_qwen(audio_path, meeting_id=meeting_id)
    if asr_provider("off") == "workbuddy":
        return transcribe_workbuddy(audio_path, meeting_id=meeting_id)
    chunks = prepare_chunks(audio_path)
    parts = []
    offset = 0
    t0 = time.time()
    err = ""
    try:
        for i, chunk in enumerate(chunks, 1):
            text = transcribe_inline(chunk.read_bytes())
            # 每段的说话人编号相互独立，先各自压成 0..n-1 再整体平移，避免跨段撞号
            text, remap = renumber_speakers(text, base=offset)
            if remap:
                offset += len(remap)
            if len(chunks) > 1:
                text = f"\n[第 {i} 段]\n{text}"
            parts.append(text)
    except Exception as e:
        err = str(e)
        raise
    finally:
        sec = audio_seconds(audio_path) if not err else 0.0
        log_ai_call("asr", "录音文件识别", provider="tencent",
                    model=str(CFG.get("TC_ENGINE") or "bigmodel"),
                    meeting_id=meeting_id, ok=not err,
                    ms=(time.time() - t0) * 1000, amount=sec, unit="sec",
                    detail=err or f"{len(chunks)} 个分片")
        if chunks != [audio_path]:
            for c in chunks:
                try:
                    c.unlink()
                except OSError:
                    pass
            try:
                (UPLOAD_DIR / f"{audio_path.stem}_seg").rmdir()
            except OSError:
                pass
    return "\n".join(parts).strip()

def process_meeting(meeting_id: str, audio_path: Path) -> None:
    def set_status(sql: str, args: tuple) -> None:
        with db_connect() as conn:
            conn.execute(sql, args)

    # 这个线程里所有 AI 调用都记到该会议名下（识别 / 声纹 / 纪要）
    bind = ai_bind(meeting_id).push()
    try:
        set_status("UPDATE meetings SET status='transcribing' WHERE id=?", (meeting_id,))
        # 全程没人出声就不送去识别了：识别按音频时长计费，静音一样收钱
        lv = audio_levels(audio_path)
        if is_silent(lv):
            raise RuntimeError(
                "这段录音全程没有检测到人声（%s，低于静音阈值），已跳过语音识别，"
                "不产生识别费用。请确认麦克风没有被静音、说话时离设备近一些，"
                "重新录制后再生成纪要。" % level_text(lv))
        transcript = transcribe_file(audio_path, meeting_id=meeting_id)
        plain = re.sub(r"\[[^\]]*\]", "", transcript or "").strip()
        if len(plain) < 2:
            raise RuntimeError("未识别到语音内容：录音可能为空、过短或麦克风未开启，请重新录制")
        set_status("UPDATE meetings SET transcript=?, status='summarizing' WHERE id=?",
                   (transcript, meeting_id))

        # 声纹认人：和这个账号自己的声纹库比对（按登录用户存，不再按项目）
        with db_connect() as conn:
            row = conn.execute("SELECT project, owner_uid, speaker_map FROM meetings WHERE id=?",
                               (meeting_id,)).fetchone()
        owner_uid = (row["owner_uid"] if row else "") or ""
        speaker_map: dict = {}
        try:
            speaker_map = json.loads((row["speaker_map"] if row else "") or "{}") or {}
        except Exception:
            speaker_map = {}

        auto: dict = {}
        vp_debug: dict = {}
        off_provider = asr_provider("off")
        if off_provider == "workbuddy" and not workbuddy_separates_speakers():
            # 1.14.5：外部中继的 WorkBuddy 整段识别只返回纯文本（无时间轴、无说话人分离），
            # 逐字稿里没有 spk 分段，提取不出各说话人的声音片段 → 跳过自动认人，
            # 并在界面上说明（仍可手动重新识别声纹）。
            # 1.18.0：内置 CLI 走 wb-asr 异步任务，逐句带时间轴与说话人分离，可正常自动认人。
            vp_debug = {
                "provider": vp_provider(),
                "group": group_id_for_user(owner_uid),
                "pool": 0, "calls": 0, "scores": {}, "error": "",
                "skip": "WorkBuddy 整段识别不做说话人分离（纯文本、无时间轴），本次未自动认人",
            }
            print(f"[voiceprint] {meeting_id} 跳过：整段识别来源为 WorkBuddy，无说话人分离", flush=True)
        elif off_provider == "workbuddy":
            # 内置 WorkBuddy CLI：逐字稿带 [起,止,spk:N]，与腾讯云一样直接自动认人
            auto, vp_debug = auto_identify_speakers(meeting_id, audio_path, owner_uid, transcript)
        elif off_provider in ("local", "qwen"):
            # 1.11.7：按「分离是否成功」决定要不要认人，而不是看逐字稿里有几个 spk。
            # 分离成功时哪怕只有 1 个说话人（单人会议/自己试音）也照常比对；
            # 分离被用户关掉时和 1.11.5 一致（整篇 spk:0）也照常比对；
            # 只有「分离开着但失败了」时整篇 spk:0 其实是全场混音，拿去 1:N 比对
            # 容易把别人的话认成自己，跳过自动认人并在界面上说明（仍可手动重新识别）。
            dst = _LOCAL_DIAR_STATE.pop(meeting_id, None) or {}
            diar_on = (local_diarize_enabled() if off_provider == "local"
                       else qwen_diarize_enabled())
            who = "本地" if off_provider == "local" else "Qwen "
            if diar_on and dst and not dst.get("ok"):
                vp_debug = {
                    "provider": vp_provider(),
                    "group": group_id_for_user(owner_uid),
                    "pool": 0, "calls": 0, "scores": {}, "error": "",
                    "skip": "%s说话人分离失败（%s），本次未自动认人" % (
                        who, dst.get("error") or "未知原因"),
                }
                print(f"[voiceprint] {meeting_id} 跳过：{who}说话人分离失败 "
                      f"{dst.get('error') or '未知原因'}", flush=True)
            else:
                auto, vp_debug = auto_identify_speakers(meeting_id, audio_path, owner_uid, transcript)
        else:
            auto, vp_debug = auto_identify_speakers(meeting_id, audio_path, owner_uid, transcript)
        # 不管有没有命中，都把检索过程写进 vp_debug，界面上能说清原因
        if vp_debug.get("error") or vp_debug.get("scores"):
            print(f"[voiceprint] {meeting_id} debug: {json.dumps(vp_debug, ensure_ascii=False)}",
                  flush=True)
        if auto:
            for spk, info in auto.items():
                speaker_map.setdefault(spk, info["name"])
            set_status("UPDATE meetings SET speaker_map=?, spk_auto=?, vp_debug=? WHERE id=?",
                       (json.dumps(speaker_map, ensure_ascii=False),
                        json.dumps(auto, ensure_ascii=False),
                        json.dumps(vp_debug, ensure_ascii=False), meeting_id))
            print(f"[voiceprint] {meeting_id} auto: {auto}", flush=True)
        elif vp_debug.get("error") or vp_debug.get("scores") or vp_debug.get("skip"):
            set_status("UPDATE meetings SET vp_debug=? WHERE id=?",
                       (json.dumps(vp_debug, ensure_ascii=False), meeting_id))

        report = summarize_transcript(transcript, speaker_map, owner_uid=owner_uid)
        set_status("UPDATE meetings SET report=?, report_edited_at=0, status='done'"
                   " WHERE id=?", (report, meeting_id))
        # 纪要版本记录：首次生成存为 v1（正文与当前版本相同则自动跳过，不会重复记）
        record_report_version(meeting_id, report, "initial", actor_uid=owner_uid)

        # 1.9.0：自动命中只留痕（供后台「最后会议 / 会议追溯 / 相似度」），不再追加模版。
        # 都能认出来了，再存一份只是白占云端名额；模版只由人工命名 / 从声纹库选择产生。
        if auto:
            try:
                record_vp_matches(meeting_id, owner_uid, auto)
            except Exception as e:  # noqa: BLE001
                print(f"[voiceprint] {meeting_id} 匹配流水写入失败: {e}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[process_meeting] {meeting_id} failed: {e}", flush=True)
        traceback.print_exc()
        set_status("UPDATE meetings SET status='failed', error=? WHERE id=?", (str(e), meeting_id))
    finally:
        bind.pop()
