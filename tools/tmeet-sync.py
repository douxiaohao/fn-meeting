#!/usr/bin/env python3
"""从腾讯会议拉取「元宝纪要」，写成 JSON 落入共享目录，供 fn-meeting 自动导入。

依赖本机已授权腾讯会议官方 CLI（tmeet auth login）。
只做只读查询，不做任何会议控制操作。

用法：
    ./tools/tmeet-sync.py                          # 最近 7 天，默认目录
    ./tools/tmeet-sync.py --days 3                 # 最近 3 天
    ./tools/tmeet-sync.py --out /path/to/dir       # 指定落地目录
    ./tools/tmeet-sync.py --dry-run                # 只看会拉到什么，不写文件

退出码：0 正常；1 有会议取失败（其余会议照常写入）。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_OUT = "/Volumes/00_中转站/腾讯会议"
DONE_SUBDIR = "已导入"
TZ = timezone(timedelta(hours=8))


def tmeet(*args: str, timeout: int = 60) -> dict:
    """调 tmeet 并解析它输出的 JSON（stdout 里可能混有提示行）。"""
    exe = shutil.which("tmeet") or "tmeet"
    cmd = [exe, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    raw = (proc.stdout or "") + (proc.stderr or "")
    i = raw.find("{")
    if i < 0:
        raise RuntimeError(f"tmeet {args[0]} 无 JSON 输出：{raw.strip()[:200]}")
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw[i:])
    except json.JSONDecodeError as e:
        raise RuntimeError(f"tmeet {args[0]} 输出无法解析：{e}；原文 {raw[i:i + 200]}")
    return obj


def parse_dt(s: str) -> datetime | None:
    """解析 '2026-12-04T16:00:00+08:00' 这类时间，失败返回 None。"""
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M%z", "%Y-%m-%d %H:%M:%S%z"):
        try:
            return datetime.strptime(s.replace(":", "", 0), fmt) if False else datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def as_epoch_ms(s: str) -> int:
    dt = parse_dt(s)
    return int(dt.timestamp() * 1000) if dt else 0


def build_record(meeting: dict, minute: dict) -> dict:
    """把会议 + 元宝纪要合成一份导入用的记录。"""
    return {
        "schema": "fn-meeting.tmeet-minutes.v1",
        "source": "tencent_meeting",
        "source_id": minute.get("minute_id") or meeting.get("meeting_id") or "",
        "meeting_id": meeting.get("meeting_id") or "",
        "meeting_code": meeting.get("meeting_code") or "",
        "subject": meeting.get("subject") or minute.get("subject") or "未命名会议",
        "start_time": meeting.get("start_time") or "",
        "end_time": meeting.get("end_time") or "",
        "start_ms": as_epoch_ms(meeting.get("start_time") or ""),
        "end_ms": as_epoch_ms(meeting.get("end_time") or ""),
        "minutes_created_at": minute.get("created_at") or "",
        "overview": minute.get("overview") or "",
        "summary_points": minute.get("summary_points") or "",
        "todos": minute.get("todos") or [],
        # 元宝纪要是 AI 加工产物，没有逐字稿
        "has_transcript": False,
        "exported_at": datetime.now(TZ).isoformat(timespec="seconds"),
    }


def safe_name(rec: dict) -> str:
    """文件名用 开始时间_会议号，稳定且便于人工辨认。"""
    dt = parse_dt(rec.get("start_time") or "")
    prefix = dt.strftime("%Y%m%d-%H%M") if dt else "unknown"
    code = rec.get("meeting_code") or rec.get("source_id")[:12] or "nocode"
    return f"{prefix}_{code}.json"


def main() -> int:
    ap = argparse.ArgumentParser(description="腾讯会议元宝纪要 → fn-meeting 导入目录")
    ap.add_argument("--days", type=int, default=7, help="回溯天数（默认 7）")
    ap.add_argument("--out", default=DEFAULT_OUT, help=f"落地目录（默认 {DEFAULT_OUT}）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    args = ap.parse_args()

    out_dir = Path(args.out)
    done_dir = out_dir / DONE_SUBDIR
    if not args.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(TZ)
    start = (now - timedelta(days=max(1, args.days))).strftime("%Y-%m-%dT00:00+08:00")
    end = now.strftime("%Y-%m-%dT23:59+08:00")

    print(f"[tmeet-sync] 查询 {start} ~ {end}")
    try:
        listing = tmeet("meeting", "list-ended", "--start", start, "--end", end, "--compact")
    except Exception as e:
        print(f"[tmeet-sync] 拉会议列表失败：{e}", file=sys.stderr)
        return 1

    meetings = (listing.get("data") or {}).get("meeting_info_list") or []
    print(f"[tmeet-sync] 已结束会议 {len(meetings)} 场")

    written = skipped = failed = 0
    for m in meetings:
        subject = m.get("subject") or "未命名会议"
        code = m.get("meeting_code") or ""
        if not (m.get("minute_total_count") or m.get("minutes")):
            print(f"  - 跳过（无元宝纪要）：{subject} {code}")
            skipped += 1
            continue
        try:
            got = tmeet("minutes", "get", "--meeting-code", code)
        except Exception as e:
            print(f"  ! 取纪要失败：{subject} {code} → {e}", file=sys.stderr)
            failed += 1
            continue

        minutes = (got.get("data") or {}).get("minutes") or []
        if not minutes:
            print(f"  - 跳过（纪要为空）：{subject} {code}")
            skipped += 1
            continue

        rec = build_record(m, minutes[0])
        name = safe_name(rec)
        path = out_dir / name
        if path.exists():
            print(f"  = 已存在：{name}")
            skipped += 1
            continue

        if args.dry_run:
            print(f"  + 将写入 {name}  主题={rec['subject']}  待办={len(rec['todos'])} 条")
            written += 1
            continue

        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        print(f"  + 写入 {name}  主题={rec['subject']}  待办={len(rec['todos'])} 条")
        written += 1

    print(f"[tmeet-sync] 完成：写入 {written}，跳过 {skipped}，失败 {failed}")
    print(f"[tmeet-sync] 目录：{out_dir}（fn-meeting 每 5 分钟扫描一次；导入后自动移入 {DONE_SUBDIR}/）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
