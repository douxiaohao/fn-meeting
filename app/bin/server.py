#!/usr/bin/env python3
"""AI 会议助手 —— 飞牛 fnOS 原生应用后端。

纯 Python 标准库实现，无第三方依赖：
1. 接收手机上传的录音与标记（项目分类、级别）
2. 录音过程中按段上传，边录边出逐字稿（准实时）
3. 调腾讯云录音文件识别 V3（bigmodel + 说话人分离），音频以数据内联上传
4. 调 OpenAI 兼容接口生成结构化会议纪要
5. SQLite 落库，按 NAS 用户（X-Trim-Userid）隔离

运行方式由 cmd/main 拉起。监听两个入口：
- Unix Socket（${TRIM_APPDEST}/app.sock）：飞牛统一网关，会注入用户身份头
- TCP 127.0.0.1:APP_PORT：健康检查与排障回退
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import shutil
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
import traceback
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

# ---------------- 路径与配置 ----------------

VERSION = "1.5.0"

APP_PORT = int(os.environ.get("APP_PORT", "12770"))
WEBROOT = Path(os.environ.get("WEBROOT", "./web")).resolve()
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "meetings.db"
CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "./config.json"))
# 页面里改的密钥落在这里（0600），优先于安装向导写的 config.json，
# 这样换密钥不用卸载重装
OVERRIDE_FILE = DATA_DIR / "config.override.json"
SOCKET_PATH = os.environ.get("GATEWAY_SOCKET", "").strip()
if not SOCKET_PATH:
    # 飞牛统一网关把 gatewaySocket 解析为 ${TRIM_APPDEST}/app.sock。
    # TRIM_APPDEST 由 fnOS 注入到启动脚本的环境里，子进程可直接继承，
    # 因此这里不依赖 cmd/main 是否导出了 GATEWAY_SOCKET。
    _apd = os.environ.get("TRIM_APPDEST", "").strip()
    if _apd and os.path.isdir(_apd):
        SOCKET_PATH = str(Path(_apd) / "app.sock")

GATEWAY_PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/fn-meeting")
MAX_BODY_BYTES = int(os.environ.get("MAX_BODY_BYTES", str(256 * 1024 * 1024)))
TC_INLINE_MAX_BYTES = int(os.environ.get("TC_INLINE_MAX_BYTES", str(3 * 1024 * 1024)))
TC_SEGMENT_SECONDS = int(os.environ.get("TC_SEGMENT_SECONDS", "900"))

ALLOWED_EXT = {".m4a", ".mp3", ".wav", ".aac", ".ogg", ".webm", ".mp4", ".flac"}

SUMMARY_PROMPT = (
    "请把以下会议逐字稿整理成结构化会议纪要，严格按这五部分输出，用 Markdown 标题分节："
    "1) 会议主题；2) 讨论要点；3) 达成的结论；4) 待办事项（每条含负责人和截止时间，"
    "原文没提就写「未指定」）；5) 未决问题。保留原文中的数字、金额、日期和专有名词，"
    "不要编造内容。"
    "逐字稿每行以 [起始秒,结束秒,spk:xxx] 开头，标出这一句是谁说的："
    "xxx 是人名（如 spk:张三）时，正文一律用该姓名指代发言人，待办事项的负责人优先写姓名；"
    "xxx 是数字（如 spk:0、spk:1）时，说明该发言人尚未命名，请统一写成「说话人0」「说话人1」，"
    "不要把数字当成姓名，也不要臆测谁是谁。"
)


# 费用估算用的默认单价（元）。管理后台可改，仅用于折算展示，不是账单口径。
AI_PRICE_DEFAULTS = {
    "ASR_HOUR": 1.5,     # 录音文件识别 元/小时
    "VP_KCALL": 4.2,     # 声纹比对 元/千次（后付费 0~299 千次/日 档）
    "LLM_IN": 2.0,       # 纪要生成输入 元/百万 token
    "LLM_OUT": 8.0,      # 纪要生成输出 元/百万 token
}


def load_config() -> dict:
    """先读环境变量，再用配置文件补全（向导写入的密钥在文件里）。"""
    cfg = {}
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    if OVERRIDE_FILE.exists():
        try:
            cfg.update(json.loads(OVERRIDE_FILE.read_text(encoding="utf-8")) or {})
        except Exception:
            pass
    for key in ("TC_SDKAPPID", "TC_SECRETKEY", "TC_API_SECRETID", "TC_API_SECRETKEY",
                "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "TC_ENGINE", "TC_LANGUAGE",
                "TC_ASR_HOST", "TC_RT_ENGINE", "VP_THRESHOLD",
                "AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT"):
        val = os.environ.get(key)
        if val:
            cfg[key] = val
    cfg.setdefault("LLM_BASE_URL", "https://api.deepseek.com/v1")
    cfg.setdefault("LLM_MODEL", "deepseek-chat")
    cfg.setdefault("TC_ENGINE", "bigmodel")
    cfg.setdefault("TC_LANGUAGE", "zh")
    cfg.setdefault("TC_ASR_HOST", "asr.cloud-rtc.com")
    cfg.setdefault("TC_RT_ENGINE", "bigmodel")
    cfg.setdefault("VP_THRESHOLD", "70")
    # 费用估算单价（只是折算用的参考价，实际以云厂商账单为准）
    for key, val in AI_PRICE_DEFAULTS.items():
        cfg.setdefault("AI_PRICE_" + key, str(val))
    return cfg


CFG = load_config()


def find_ffmpeg() -> str | None:
    explicit = os.environ.get("FFMPEG_BIN", "")
    if explicit and Path(explicit).is_file() and os.access(explicit, os.X_OK):
        return explicit
    return shutil.which("ffmpeg")


# ---------------- 数据库 ----------------

def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meetings (
                id          TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                project     TEXT NOT NULL DEFAULT '',
                level       TEXT NOT NULL DEFAULT '',
                created_at  INTEGER NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                audio_file  TEXT NOT NULL DEFAULT '',
                transcript  TEXT DEFAULT '',
                report      TEXT DEFAULT '',
                error       TEXT DEFAULT '',
                owner_uid   TEXT NOT NULL DEFAULT '',
                owner_name  TEXT NOT NULL DEFAULT '',
                speaker_map TEXT NOT NULL DEFAULT '{}',
                live_text   TEXT NOT NULL DEFAULT '',
                duration    INTEGER NOT NULL DEFAULT 0,
                spk_auto    TEXT NOT NULL DEFAULT '{}'
            )
        """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(meetings)")}
        for col, ddl in (
            ("owner_uid", "TEXT NOT NULL DEFAULT ''"),
            ("owner_name", "TEXT NOT NULL DEFAULT ''"),
            ("speaker_map", "TEXT NOT NULL DEFAULT '{}'"),
            ("live_text", "TEXT NOT NULL DEFAULT ''"),
            ("duration", "INTEGER NOT NULL DEFAULT 0"),
            ("spk_auto", "TEXT NOT NULL DEFAULT '{}'"),
            ("vp_debug", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE meetings ADD COLUMN {col} {ddl}")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS speakers (
                project    TEXT NOT NULL DEFAULT '',
                name       TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                enrolled_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (project, name)
            )
        """)
        scols = {r[1] for r in conn.execute("PRAGMA table_info(speakers)")}
        if "enrolled_at" not in scols:
            conn.execute("ALTER TABLE speakers ADD COLUMN enrolled_at INTEGER NOT NULL DEFAULT 0")
        if "voiceprint_id" not in scols:
            conn.execute("ALTER TABLE speakers ADD COLUMN voiceprint_id TEXT NOT NULL DEFAULT ''")
        # 声纹库按「登录用户」存：一个人在哪台设备、哪个项目开会，都是同一份声纹。
        # speakers 表保留作 1.5.0 之前的迁移来源，不再写入。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS voiceprints (
                owner_uid      TEXT NOT NULL DEFAULT '',
                name           TEXT NOT NULL,
                project        TEXT NOT NULL DEFAULT '',
                group_id       TEXT NOT NULL DEFAULT '',
                voiceprint_id  TEXT NOT NULL DEFAULT '',
                updated_at     INTEGER NOT NULL DEFAULT 0,
                enrolled_at    INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (owner_uid, name)
            )
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL DEFAULT '')")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_owner ON meetings(owner_uid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_created ON meetings(created_at)")
        # AI 调用流水：录音识别 / 声纹 / 大模型纪要，每次真实调用一条
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_calls (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                ts         INTEGER NOT NULL,
                kind       TEXT NOT NULL DEFAULT '',
                action     TEXT NOT NULL DEFAULT '',
                provider   TEXT NOT NULL DEFAULT '',
                model      TEXT NOT NULL DEFAULT '',
                meeting_id TEXT NOT NULL DEFAULT '',
                title      TEXT NOT NULL DEFAULT '',
                owner_uid  TEXT NOT NULL DEFAULT '',
                ok         INTEGER NOT NULL DEFAULT 1,
                ms         INTEGER NOT NULL DEFAULT 0,
                amount     REAL NOT NULL DEFAULT 0,
                unit       TEXT NOT NULL DEFAULT '',
                in_tokens  INTEGER NOT NULL DEFAULT 0,
                out_tokens INTEGER NOT NULL DEFAULT 0,
                cost       REAL NOT NULL DEFAULT 0,
                detail     TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_ts ON ai_calls(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_kind ON ai_calls(kind, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_meeting ON ai_calls(meeting_id)")
        conn.commit()


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def kv_get(key: str, default: str = "") -> str:
    try:
        with db_connect() as conn:
            row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return str(row["v"]) if row else default
    except Exception:  # noqa: BLE001
        return default


def kv_set(key: str, value: str) -> None:
    try:
        with db_connect() as conn:
            conn.execute("INSERT INTO kv (k, v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                         (key, str(value)))
    except Exception as e:  # noqa: BLE001
        print(f"[kv] set {key} failed: {e}", flush=True)


# ---------------- AI 调用记账 ----------------
# 每次真实的外部 AI 调用（录音识别 / 声纹 / 大模型纪要）写一条 ai_calls 流水，
# 管理后台据此算调用量、失败率、耗时和费用估算。记账失败绝不影响主流程。

_AI_CTX = threading.local()


class _AIBind:
    """把「当前这次调用属于哪个会议」挂在线程上，省得每个函数都传 meeting_id。"""

    def __init__(self, meeting_id: str = "", owner_uid: str = "", title: str = ""):
        self.vals = (meeting_id or "", owner_uid or "", title or "")
        self.old: tuple = ("", "", "")

    def __enter__(self):
        self.old = (getattr(_AI_CTX, "meeting_id", ""),
                    getattr(_AI_CTX, "owner_uid", ""),
                    getattr(_AI_CTX, "title", ""))
        _AI_CTX.meeting_id, _AI_CTX.owner_uid, _AI_CTX.title = self.vals
        return self

    def __exit__(self, *exc):
        _AI_CTX.meeting_id, _AI_CTX.owner_uid, _AI_CTX.title = self.old
        return False

    def push(self) -> "_AIBind":
        self.__enter__()
        return self

    def pop(self) -> None:
        self.__exit__(None, None, None)


def ai_bind(meeting_id: str = "", owner_uid: str = "", title: str = "") -> _AIBind:
    return _AIBind(meeting_id, owner_uid, title)


def ai_price(key: str) -> float:
    try:
        return float(CFG.get("AI_PRICE_" + key) or AI_PRICE_DEFAULTS[key])
    except (TypeError, ValueError, KeyError):
        return float(AI_PRICE_DEFAULTS.get(key, 0.0))


def _ai_context(meeting_id: str = "") -> tuple[str, str, str]:
    """返回 (会议ID, 归属用户, 会议标题)，会议信息缺的字段从库里补。"""
    mid = meeting_id or getattr(_AI_CTX, "meeting_id", "") or ""
    owner = getattr(_AI_CTX, "owner_uid", "") or ""
    title = getattr(_AI_CTX, "title", "") or ""
    if mid and (not title or not owner):
        try:
            with db_connect() as conn:
                row = conn.execute("SELECT title, owner_uid FROM meetings WHERE id=?",
                                   (mid,)).fetchone()
            if row:
                title = title or (row["title"] or "")
                owner = owner or (row["owner_uid"] or "")
        except Exception:  # noqa: BLE001
            pass
    return mid, owner, title


def ai_cost(kind: str, unit: str, amount: float,
            in_tokens: int = 0, out_tokens: int = 0) -> float:
    if kind == "asr" and unit == "sec":
        return float(amount) / 3600.0 * ai_price("ASR_HOUR")
    if kind == "vp" and unit == "call":
        return float(amount) * ai_price("VP_KCALL") / 1000.0
    if kind == "llm":
        return (in_tokens * ai_price("LLM_IN") + out_tokens * ai_price("LLM_OUT")) / 1000000.0
    return 0.0


def log_ai_call(kind: str, action: str, *, model: str = "", provider: str = "",
                meeting_id: str = "", ok: bool = True, ms: float = 0,
                amount: float = 0.0, unit: str = "", in_tokens: int = 0,
                out_tokens: int = 0, cost: float | None = None,
                detail: str = "") -> None:
    try:
        mid, owner, title = _ai_context(meeting_id)
        if cost is None:
            cost = ai_cost(kind, unit, amount, in_tokens, out_tokens)
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO ai_calls (ts, kind, action, provider, model, meeting_id, title,"
                " owner_uid, ok, ms, amount, unit, in_tokens, out_tokens, cost, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(time.time()), kind, action[:40], provider, model[:60], mid, title[:120],
                 owner, 1 if ok else 0, int(ms),
                 0.0 if amount is None else round(float(amount), 3), unit,
                 int(in_tokens or 0), int(out_tokens or 0),
                 round(float(cost), 6), (detail or "")[:300]))
    except Exception as e:  # noqa: BLE001  记账失败不能影响主流程
        print(f"[ai-log] skip {kind}/{action}: {e}", flush=True)


def audio_seconds(path: Path) -> float:
    """用 ffmpeg 读时长（包内只有 ffmpeg，没有 ffprobe，只能解析 stderr）。"""
    ff = find_ffmpeg()
    if not ff:
        return 0.0
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", str(path)],
                           capture_output=True, text=True, timeout=60)
    except Exception:  # noqa: BLE001
        return 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not m:
        return 0.0
    try:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except ValueError:
        return 0.0


# ---------------- 腾讯云 UserSig ----------------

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


# ---------------- 腾讯云 API 3.0 签名（声纹接口用）----------------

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


# ---------------- 实时语音识别（WebSocket 直连）----------------

RT_HOST = "asr.cloud-rtc.com"


def gen_rt_ticket() -> dict:
    """签发实时语音识别 v3 连接票据（鉴权全在首帧，URL 只带 voice_id）。

    v3 用的是 sdkappid + UserSig（TRTC 那套），且签名 identifier 必须等于
    voice_id；不再需要账号级 SecretId/SecretKey。
    """
    appid = (CFG.get("TC_SDKAPPID") or "").strip()
    secret = (CFG.get("TC_SECRETKEY") or "").strip()
    if not appid or not secret:
        raise RuntimeError("未配置 SDKAppID / SecretKey")

    voice_id = str(uuid.uuid4())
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
        "url": f"wss://{RT_HOST}/asr/v3?voice_id={voice_id}",
        "voice_id": voice_id,
        # 前端建连后必须先发这一帧文本，再开始推音频
        "start": {
            "type": "start",
            "auth": {"sdkappid": appid, "usersig": gen_usersig(appid, secret, voice_id)},
            "params": params,
        },
        "engine": params["engine_model_type"],
        "expires_in": 86400,
    }


# ---------------- 声纹（跨会议自动认人）----------------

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


def voiceprint_enroll(group: str, name: str, wav: Path) -> str:
    """把一段音频注册进项目声纹库，返回腾讯云给的 VoicePrintId。"""
    data = base64.b64encode(wav.read_bytes()).decode()
    if len(data) > 2 * 1024 * 1024:
        raise RuntimeError("注册音频超过 2MB，换一段更短的")
    resp = tc_api("VoicePrintEnroll", {
        "VoiceFormat": 1, "SampleRate": 16000, "Data": data,
        "SpeakerNick": name[:32], "GroupId": group,
    })
    return str(((resp.get("Data") or {}).get("VoicePrintId") or ""))


_VP_STATE = {"ts": 0.0, "checked": False, "running": False, "ok": None, "error": ""}


def vp_health(force: bool = False, ttl: int = 600) -> dict:
    """探测声纹「比对」接口是否真的可用，结果缓存 10 分钟。

    注册/查询接口开通不代表比对接口开通，很多账号会卡在这里，所以单独探一次。
    探针用 1 秒静音 wav，只关心接口给不给过，不关心比对结果。
    """
    now = time.time()
    if not force and _VP_STATE["checked"] and now - _VP_STATE["ts"] < ttl:
        return dict(_VP_STATE)
    try:
        _api_creds()
    except RuntimeError as e:
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
        return dict(_VP_STATE)

    groups: list[str] = []
    probe_bind = ai_bind("", "", "声纹服务探测").push()
    try:
        resp = tc_api("VoicePrintGroupList", {})
        groups = [str(g) for g in ((resp.get("Data") or {}).get("GroupIds") or [])]
    except Exception as e:  # noqa: BLE001
        probe_bind.pop()
        _VP_STATE.update(ts=now, checked=True, ok=False, error=str(e))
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


def voiceprint_identify(group: str, wav: Path) -> tuple[str, float]:
    """组内 1:N 检索，返回得分最高的 (SpeakerNick, Score)；没结果给 ("", 0)。"""
    data = base64.b64encode(wav.read_bytes()).decode()
    if len(data) > 2 * 1024 * 1024:
        return "", 0.0
    resp = tc_api("VoicePrintGroupVerify", {
        "VoiceFormat": 1, "SampleRate": 16000, "Data": data,
        "GroupId": group, "TopN": 3,
    })
    tops = ((resp.get("Data") or {}).get("VerifyTops")) or []
    best_name, best_score = "", 0.0
    for t in tops:
        try:
            score = float(t.get("Score") or 0)
        except (TypeError, ValueError):
            continue
        if score > best_score:
            best_name = str(t.get("SpeakerId") or "")
            best_score = score
    return best_name, best_score


def auto_identify_speakers(meeting_id: str, audio_path: Path, owner_uid: str,
                           transcript: str) -> tuple[dict, dict]:
    """对新会议里的每个 spk 做 1:N 声纹检索，命中就自动写名字。

    检索范围是会议归属人自己的声纹组（1.5.0 起按登录用户存，不再按项目）。
    返回 (found, debug)。debug 里带组信息、每个说话人的最高分和错误原因，
    这样界面上能说清「为什么没认出来」，而不是静默失败。
    """
    debug: dict = {"group": group_id_for_user(owner_uid), "pool": 0, "calls": 0,
                   "scores": {}, "error": ""}
    try:
        _api_creds()
    except RuntimeError as e:
        debug["error"] = str(e)
        return {}, debug
    segments = parse_transcript_lines(transcript)
    spks = sorted({s["spk"] for s in segments if s.get("spk") is not None})
    if not spks:
        return {}, debug

    threshold = float(CFG.get("VP_THRESHOLD", "70") or 70)
    vp_bind = ai_bind(meeting_id).push()
    groups = vp_groups_for_owner(owner_uid)
    debug["pool"] = len(groups)
    tmp_dir = UPLOAD_DIR / f"{meeting_id}_vp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    found: dict[str, dict] = {}
    try:
        for spk in spks:
            spans = speaker_spans(segments, spk)
            if not spans:
                continue
            best_name, best_score = "", 0.0
            stop = False
            # 最多试 3 段区间：某段基本没人声（NoHumanVoice）时换更长的段再试
            for start, end in spans[:3]:
                wav = tmp_dir / f"spk{spk}.wav"
                if not cut_wav(audio_path, start, end - start, wav):
                    continue
                retry_span = False
                for gid in groups:
                    try:
                        name, score = voiceprint_identify(gid, wav)
                    except Exception as e:  # noqa: BLE001
                        err = str(e)
                        debug["calls"] = debug.get("calls", 0) + 1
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
                        best_name, best_score = name, score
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
                found[str(spk)] = {"name": best_name, "score": round(best_score, 1)}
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


def enroll_meeting_speakers(meeting_id: str, audio_path: Path, owner_uid: str, project: str,
                            speaker_map: dict, transcript: str) -> int:
    """用户给说话人命名后，把该说话人的音频注册进「这个账号」的声纹库。

    1.5.0 起一个人只注册一份：同账号下已经注册过同名的人，直接复用，
    不再因为换了项目就重复注册（也就不会在声纹库里出现两个「窦晓浩」）。
    """
    try:
        _api_creds()
    except RuntimeError:
        return 0
    segments = parse_transcript_lines(transcript)
    group = group_id_for_user(owner_uid)
    tmp_dir = UPLOAD_DIR / f"{meeting_id}_enroll"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    ok = 0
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
            if not speaker_spans(segments, spk_i):
                continue

            # 先查重（放在切音频之前，省一次 ffmpeg 和一次云端注册）
            with db_connect() as conn:
                exist = conn.execute(
                    "SELECT voiceprint_id, group_id, enrolled_at FROM voiceprints"
                    " WHERE owner_uid=? AND name=?", (owner_uid, name)).fetchone()
            if (exist and exist["enrolled_at"] > 0 and exist["voiceprint_id"]
                    and exist["group_id"] == group):
                with db_connect() as conn:
                    conn.execute(
                        "UPDATE voiceprints SET project=?, updated_at=? WHERE owner_uid=? AND name=?",
                        (project, int(time.time()), owner_uid, name))
                ok += 1
                print(f"[voiceprint] reuse {name!r} group={group} "
                      f"vpid={exist['voiceprint_id']}", flush=True)
                continue

            wav = tmp_dir / f"spk{spk_i}.wav"
            picked = False
            for start, end in speaker_spans(segments, spk_i)[:2]:
                if cut_wav(audio_path, start, end - start, wav):
                    picked = True
                    break
            if not picked:
                continue
            try:
                vpid = voiceprint_enroll(group, name, wav)
                ok += 1
                now_ts = int(time.time())
                with db_connect() as conn:
                    conn.execute(
                        "INSERT INTO voiceprints"
                        " (owner_uid, name, project, group_id, voiceprint_id, updated_at, enrolled_at)"
                        " VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner_uid, name) DO UPDATE SET"
                        " project=excluded.project, group_id=excluded.group_id,"
                        " voiceprint_id=excluded.voiceprint_id,"
                        " enrolled_at=excluded.enrolled_at, updated_at=excluded.updated_at",
                        (owner_uid, name, project, group, vpid, now_ts, now_ts))
                print(f"[voiceprint] enrolled {name!r} -> group={group} vpid={vpid}", flush=True)
            except Exception as e:  # noqa: BLE001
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
    return ok


def migrate_voiceprint_owners(force: bool = False) -> dict:
    """1.5.0 一次性迁移：旧「按项目」的声纹登记 → 「按登录用户」的声纹库。

    旧 speakers 行没有归属人，用「同项目 + speaker_map 里出现这个名字」的会议推断；
    然后用那场会议的录音重新注册到该用户的组，成功后尽力删掉旧项目组里的那一份，
    避免同一个人留两份声纹。幂等：voiceprints 里已有该用户同名声纹的直接跳过。
    """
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
                            vpid = voiceprint_enroll(group, name, wav)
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
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(owner_uid, name) DO UPDATE SET"
                    " project=excluded.project, group_id=excluded.group_id,"
                    " voiceprint_id=excluded.voiceprint_id,"
                    " enrolled_at=excluded.enrolled_at, updated_at=excluded.updated_at",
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
    if not speaker_map:
        return transcript

    def _name(num: str) -> str:
        # 兜底名和界面保持一致：编号 0 显示为「说话人1」
        return speaker_map.get(str(num), f"说话人{int(num) + 1}")

    text = re.sub(r"spk:(\d+)", lambda m: "spk:" + _name(m.group(1)), transcript)
    return re.sub(r"Speaker\s+(\d+)", lambda m: _name(m.group(1)), text)


def regenerate_report(meeting_id: str) -> bool:
    """按库里当前的 speaker_map 重写纪要。

    说话人改名（手动补名字或声纹命中）后必须重跑，否则纪要里还是旧的「说话人1」。
    """
    with db_connect() as conn:
        row = conn.execute("SELECT transcript, speaker_map FROM meetings WHERE id=?",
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
    report = summarize(apply_speaker_names(transcript, sm), action="重写纪要")
    with db_connect() as conn:
        conn.execute("UPDATE meetings SET report=?, status='done', error='' WHERE id=?",
                     (report, meeting_id))
    return True


def regenerate_report_async(meeting_id: str) -> None:
    """后台重写纪要，不阻塞请求。"""
    def _run() -> None:
        with ai_bind(meeting_id):
            try:
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='summarizing', error='' WHERE id=?",
                                 (meeting_id,))
                regenerate_report(meeting_id)
            except Exception as e:  # noqa: BLE001
                print(f"[report] regenerate {meeting_id} failed: {e}", flush=True)
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='done', error=? WHERE id=?",
                                 (str(e)[:300], meeting_id))

    threading.Thread(target=_run, daemon=True).start()


# ---------------- 云端调用 ----------------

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


def transcribe_file(audio_path: Path, meeting_id: str = "") -> str:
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


def summarize(transcript: str, action: str = "生成纪要") -> str:
    key = CFG.get("LLM_API_KEY", "")
    model = CFG.get("LLM_MODEL", "deepseek-chat")
    if not key:
        raise RuntimeError("未配置 AI 接口 Key")
    base = CFG.get("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SUMMARY_PROMPT},
            {"role": "user", "content": f"会议逐字稿：\n{transcript}"},
        ],
        "temperature": 0.3,
        "stream": False,
    }
    t0 = time.time()
    try:
        resp = http_json(f"{base}/chat/completions", body, timeout=300,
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
        in_t = int(len(transcript) / 1.5) + len(SUMMARY_PROMPT) // 2
        out_t = int(len(str(resp.get("choices") or "")) / 4)
        note = "usage 缺失，token 为估算值"
    log_ai_call("llm", action, provider="llm", model=model,
                ms=(time.time() - t0) * 1000, amount=in_t + out_t, unit="token",
                in_tokens=in_t, out_tokens=out_t, detail=note)

    try:
        return resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise RuntimeError(f"接口返回异常: {str(resp)[:200]}") from e


# ---------------- 音频合并（分段录音 → 完整文件）----------------

def merge_parts(meeting_id: str) -> Path | None:
    """把录音过程中按段上传的分片合并成一个完整音频。"""
    parts = sorted(p for p in UPLOAD_DIR.glob(f"{meeting_id}_part*") if p.is_file())
    if not parts:
        return None
    if len(parts) == 1:
        target = UPLOAD_DIR / f"{meeting_id}{parts[0].suffix}"
        parts[0].rename(target)
        return target

    ffmpeg = find_ffmpeg()
    out = UPLOAD_DIR / f"{meeting_id}.m4a"
    if ffmpeg:
        lst = UPLOAD_DIR / f"{meeting_id}_concat.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
        r = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(lst), "-c", "copy", str(out)],
            capture_output=True,
        )
        if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            # 直接拼接失败时退回逐段解码合并
            subprocess.run(
                [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                 "-i", str(lst), "-ac", "1", "-ar", "16000", str(out)],
                capture_output=True,
            )
        lst.unlink(missing_ok=True)
        if out.exists() and out.stat().st_size > 0:
            for p in parts:
                p.unlink(missing_ok=True)
            return out

    # 没有 ffmpeg：至少保留第一段，避免整条记录没有音频
    first = parts[0]
    target = UPLOAD_DIR / f"{meeting_id}{first.suffix}"
    first.rename(target)
    for p in parts[1:]:
        p.unlink(missing_ok=True)
    return target


# ---------------- 后台处理 ----------------

def process_meeting(meeting_id: str, audio_path: Path) -> None:
    def set_status(sql: str, args: tuple) -> None:
        with db_connect() as conn:
            conn.execute(sql, args)

    # 这个线程里所有 AI 调用都记到该会议名下（识别 / 声纹 / 纪要）
    bind = ai_bind(meeting_id).push()
    try:
        set_status("UPDATE meetings SET status='transcribing' WHERE id=?", (meeting_id,))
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
        project = (row["project"] if row else "") or ""
        owner_uid = (row["owner_uid"] if row else "") or ""
        speaker_map: dict = {}
        try:
            speaker_map = json.loads((row["speaker_map"] if row else "") or "{}") or {}
        except Exception:
            speaker_map = {}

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
        elif vp_debug.get("error") or vp_debug.get("scores"):
            set_status("UPDATE meetings SET vp_debug=? WHERE id=?",
                       (json.dumps(vp_debug, ensure_ascii=False), meeting_id))

        report = summarize(apply_speaker_names(transcript, speaker_map))
        set_status("UPDATE meetings SET report=?, status='done' WHERE id=?", (report, meeting_id))
    except Exception as e:  # noqa: BLE001
        print(f"[process_meeting] {meeting_id} failed: {e}", flush=True)
        traceback.print_exc()
        set_status("UPDATE meetings SET status='failed', error=? WHERE id=?", (str(e), meeting_id))
    finally:
        bind.pop()


# ---------------- HTTP 工具 ----------------

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}

AUDIO_MIME = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
}


def parse_multipart(body: bytes, content_type: str):
    """极简 multipart/form-data 解析，够用于「若干文本字段 + 一个文件」。"""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not m:
        raise ValueError("缺少 multipart boundary")
    boundary = (m.group(1) or m.group(2)).strip().encode()
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in body.split(b"--" + boundary):
        if not part or part in (b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        if part.endswith(b"--"):
            part = part[:-2]
        if b"\r\n\r\n" not in part:
            continue
        head, data = part.split(b"\r\n\r\n", 1)
        headers = {}
        for line in head.split(b"\r\n"):
            if b":" in line:
                k, v = line.split(b":", 1)
                headers[k.strip().lower().decode("latin-1")] = v.strip().decode("latin-1")
        disp = headers.get("content-disposition", "")
        nm = re.search(r'name="([^"]*)"', disp)
        if not nm:
            continue
        name = nm.group(1)
        fn = re.search(r'filename="([^"]*)"', disp)
        if fn:
            files[name] = (fn.group(1), data)
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


MEETING_RE = re.compile(r"/api/meetings/([0-9a-f\-]{36})")
MEETING_ACTION_RE = re.compile(r"/api/meetings/([0-9a-f\-]{36})/(update|resummarize|chunk|finish|live|vp-retry|merge-speakers)")


def parse_transcript_lines(transcript: str):
    """把腾讯云结果拆成 [{start, end, spk, text}]，兼容两种常见格式。"""
    out = []
    for raw in (transcript or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        # [0:0.000,0:3.000,spk:1] 文本
        m = re.match(r"\[(\d+):([\d.]+),(\d+):([\d.]+),\s*spk:(\d+)\]\s*(.*)", line)
        if m:
            out.append({
                "start": int(m.group(1)) * 60 + float(m.group(2)),
                "end": int(m.group(3)) * 60 + float(m.group(4)),
                "spk": int(m.group(5)),
                "text": m.group(6).strip(),
            })
            continue
        # [第 N 段] 之类的分段标记
        if re.fullmatch(r"\[[^\]]*\]", line):
            out.append({"start": None, "end": None, "spk": None, "text": line})
            continue
        out.append({"start": None, "end": None, "spk": None, "text": line})
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "fn-meeting/1.1"
    protocol_version = "HTTP/1.1"

    # ---- 通用 ----

    def log_message(self, fmt, *args):
        if "/api/health" in (args[0] if args else ""):
            return
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def _identity(self):
        if os.getenv("LOG_HEADERS", "0") == "1":
            safe = {}
            for k, v in self.headers.items():
                lk = k.lower()
                safe[k] = "<masked>" if lk in ("cookie", "authorization", "x-trim-token") else v
            print("[headers] %s %s -> %s" % (self.command, self.path,
                                             json.dumps(safe, ensure_ascii=False)), flush=True)
        uid = self.headers.get("X-Trim-Userid", "").strip()
        name = unquote(self.headers.get("X-Trim-Username", "").strip())
        is_admin = self.headers.get("X-Trim-Isadmin", "").strip().lower() in ("1", "true", "yes")
        if uid:
            return uid, name or ("用户" + uid), is_admin
        # 统一网关走 Unix Socket：没有身份头就是没登录，绝不当成本地管理员
        ca = self.client_address
        if isinstance(ca, tuple) and ca and ca[0] == "unix":
            return "unknown", "未识别用户", False
        host = (self.headers.get("Host") or "").split(":")[0]
        if host in ("127.0.0.1", "localhost"):
            return "local", "本地调试", True
        return "unknown", "未识别用户", False

    def _send_json(self, obj, code: int = 200):
        payload = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_text(self, text: str, code: int = 200):
        payload = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks, total = [], 0
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                total += size
                if total > MAX_BODY_BYTES:
                    raise ValueError("请求体过大")
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            raise ValueError("请求体过大")
        buf = bytearray()
        while len(buf) < length:
            piece = self.rfile.read(min(65536, length - len(buf)))
            if not piece:
                break
            buf.extend(piece)
        return bytes(buf)

    def _strip_prefix(self, path: str) -> str:
        if GATEWAY_PREFIX and path.startswith(GATEWAY_PREFIX):
            path = path[len(GATEWAY_PREFIX):]
        return path or "/"

    def _current_path(self) -> tuple[str, dict]:
        parsed = urlsplit(self.path)
        return self._strip_prefix(parsed.path), parse_qs(parsed.query)

    # ---- 路由 ----

    def do_GET(self):
        raw_path = urlsplit(self.path).path
        # 网关入口 /app/fn-meeting 不带结尾斜杠时，相对路径会解析到 /app/ 下，
        # 这里补一个 302 到带斜杠的地址，保证前端资源与 API 都能正确解析。
        if (GATEWAY_PREFIX and raw_path.rstrip("/") == GATEWAY_PREFIX.rstrip("/")
                and not raw_path.endswith("/")):
            self.send_response(302)
            self.send_header("Location", GATEWAY_PREFIX + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path, query = self._current_path()
        try:
            if path == "/api/health":
                return self._send_json({"ok": True, "service": "fn-meeting", "version": VERSION})
            if path == "/api/me":
                uid, name, admin = self._identity()
                hkeys = [k for k in self.headers.keys() if k.lower().startswith("x-trim")]
                return self._send_json({"uid": uid, "name": name, "admin": admin, "headers": hkeys})
            if path == "/api/caps":
                api_ok = bool((CFG.get("TC_API_SECRETID") or "").strip()
                              and (CFG.get("TC_API_SECRETKEY") or "").strip())
                rt_ok = bool((CFG.get("TC_SDKAPPID") or "").strip()
                             and (CFG.get("TC_SECRETKEY") or "").strip())
                vp_ready = None
                vp_err = ""
                if api_ok:
                    st = vp_health_async()
                    if st.get("checked"):
                        vp_ready = bool(st.get("ok"))
                        vp_err = st.get("error") or ""
                return self._send_json({
                    "realtime": rt_ok,
                    "voiceprint": api_ok,
                    "voiceprint_ready": vp_ready,
                    "voiceprint_error": vp_err,
                    "threshold": float(CFG.get("VP_THRESHOLD", "75") or 75),
                    "rt_engine": CFG.get("TC_RT_ENGINE", "bigmodel"),
                })
            if path == "/api/asr/ticket":
                try:
                    return self._send_json(gen_rt_ticket())
                except Exception as e:  # noqa: BLE001
                    return self._send_json({"detail": str(e)}, 503)
            if path == "/api/config":
                return self._get_config()
            if path in ("/admin", "/admin/", "/admin.html"):
                return self._serve_admin_page()
            if path == "/api/admin/overview":
                return self._admin_overview()
            if path == "/api/admin/meetings":
                return self._admin_meetings(query)
            if path == "/api/admin/speakers":
                return self._admin_speakers(query)
            if path == "/api/admin/ai-stats":
                return self._admin_ai_stats(query)
            if path == "/api/admin/ai-calls":
                return self._admin_ai_calls(query)
            if path == "/api/meetings":
                return self._list_meetings(query)
            if path == "/api/speakers":
                return self._list_speakers(query)
            m = MEETING_ACTION_RE.fullmatch(path)
            if m and m.group(2) == "live":
                return self._live_state(m.group(1))
            m2 = MEETING_RE.fullmatch(path)
            if m2:
                return self._get_meeting(m2.group(1))
            if path.startswith("/media/"):
                return self._serve_media(path[len("/media/"):], query)
            return self._serve_static(path)
        except HTTPError:
            raise
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    def do_HEAD(self):
        path, query = self._current_path()
        if path.startswith("/media/"):
            return self._serve_media(path[len("/media/"):], query, head=True)
        if path in ("/api/health",):
            return self._send_json({"ok": True})
        return self._send_text("", 200)

    def do_POST(self):
        path, _ = self._current_path()
        try:
            if path == "/api/meetings":
                return self._create_meeting()
            if path == "/api/meetings/init":
                return self._init_meeting()
            if path == "/api/config":
                return self._save_config()
            if path == "/api/admin/speakers/delete":
                return self._admin_delete_speaker()
            if path == "/api/admin/vp-probe":
                return self._admin_vp_probe()
            if path == "/api/admin/vp-migrate":
                return self._admin_vp_migrate()
            m = MEETING_ACTION_RE.fullmatch(path)
            if m:
                action = m.group(2)
                if action == "update":
                    return self._update_meeting(m.group(1))
                if action == "resummarize":
                    return self._resummarize(m.group(1))
                if action == "chunk":
                    return self._add_chunk(m.group(1))
                if action == "finish":
                    return self._finish_meeting(m.group(1))
                if action == "vp-retry":
                    return self._retry_voiceprint(m.group(1))
                if action == "merge-speakers":
                    return self._merge_speakers(m.group(1))
            return self._send_json({"detail": "Not Found"}, 404)
        except ValueError as e:
            return self._send_json({"detail": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    def do_DELETE(self):
        path, _ = self._current_path()
        try:
            m = MEETING_RE.fullmatch(path)
            if m:
                return self._delete_meeting(m.group(1))
            return self._send_json({"detail": "Not Found"}, 404)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send_json({"detail": str(e)}, 500)

    # ---- 业务 ----

    def _list_meetings(self, query: dict):
        uid, _, admin = self._identity()
        sql = ("SELECT id, title, project, level, created_at, status, owner_name, duration "
               "FROM meetings")
        conds, args = [], []
        if not admin:
            conds.append("(owner_uid=? OR owner_uid='')")
            args.append(uid)
        if query.get("project"):
            conds.append("project=?")
            args.append(query["project"][0])
        if query.get("level"):
            conds.append("level=?")
            args.append(query["level"][0])
        if query.get("q"):
            conds.append("(title LIKE ? OR transcript LIKE ?)")
            kw = f"%{query['q'][0]}%"
            args.extend([kw, kw])
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY created_at DESC LIMIT 500"
        with db_connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return self._send_json([dict(r) for r in rows])

    def _list_speakers(self, query: dict):
        """主界面「说话人姓名」的候选：当前登录账号自己的声纹库。"""
        uid, _, _ = self._identity()
        with db_connect() as conn:
            rows = conn.execute(
                "SELECT name FROM voiceprints WHERE owner_uid=? ORDER BY updated_at DESC LIMIT 50",
                (uid or "",)).fetchall()
        return self._send_json([r["name"] for r in rows])

    # ---- 管理后台（仅管理员）----

    def _require_admin(self) -> bool:
        _, _, admin = self._identity()
        if not admin:
            self._send_json({"detail": "仅管理员可访问"}, 403)
        return admin

    def _serve_admin_page(self):
        target = WEBROOT / "admin.html"
        if not target.is_file():
            return self._send_text("管理页面未安装", 404)
        if not self._require_admin():
            return
        self._file_response(target, MIME[".html"])

    def _admin_overview(self):
        if not self._require_admin():
            return
        now = int(time.time())
        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM meetings").fetchone()["c"]
            by_status = {r["status"]: r["c"] for r in conn.execute(
                "SELECT status, COUNT(*) c FROM meetings GROUP BY status")}
            duration = int((conn.execute(
                "SELECT COALESCE(SUM(duration),0) d FROM meetings").fetchone()["d"]) or 0)
            owners = [dict(r) for r in conn.execute(
                "SELECT owner_uid, owner_name, COUNT(*) c, COALESCE(SUM(duration),0) d "
                "FROM meetings GROUP BY owner_uid ORDER BY c DESC LIMIT 30")]
            projects = [dict(r) for r in conn.execute(
                "SELECT project, COUNT(*) c FROM meetings WHERE project<>'' "
                "GROUP BY project ORDER BY c DESC LIMIT 30")]
            daily = [dict(r) for r in conn.execute(
                "SELECT date(created_at,'unixepoch','localtime') d, COUNT(*) c FROM meetings "
                "WHERE created_at >= ? GROUP BY d ORDER BY d", (now - 29 * 86400,))]
            vp_enrolled = conn.execute(
                "SELECT COUNT(*) c FROM voiceprints WHERE enrolled_at>0").fetchone()["c"]
            spk_names = conn.execute("SELECT COUNT(*) c FROM voiceprints").fetchone()["c"]
        files, media_bytes = 0, 0
        try:
            for p in UPLOAD_DIR.iterdir():
                if p.is_file():
                    files += 1
                    try:
                        media_bytes += p.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        db_bytes = 0
        try:
            db_bytes = DB_PATH.stat().st_size
        except OSError:
            pass
        return self._send_json({
            "total": total,
            "by_status": by_status,
            "duration": duration,
            "owners": owners,
            "projects": projects,
            "daily": daily,
            "voiceprints": vp_enrolled,
            "speaker_names": spk_names,
            "files": files,
            "media_bytes": media_bytes,
            "db_bytes": db_bytes,
            "version": VERSION,
            "now": now,
        })

    def _admin_meetings(self, query: dict):
        if not self._require_admin():
            return

        def one(key: str, default: str = "") -> str:
            return str((query.get(key) or [default])[0] or "").strip()

        conds, args = [], []
        kw_raw = one("q")
        if kw_raw:
            kw = f"%{kw_raw}%"
            conds.append("(title LIKE ? OR project LIKE ? OR owner_name LIKE ? "
                         "OR transcript LIKE ? OR report LIKE ?)")
            args += [kw] * 5
        for key in ("project", "level", "status", "owner_uid"):
            val = one(key)
            if val:
                conds.append(f"{key}=?")
                args.append(val)
        d1, d2 = one("from"), one("to")
        if d1:
            conds.append("date(created_at,'unixepoch','localtime') >= ?")
            args.append(d1)
        if d2:
            conds.append("date(created_at,'unixepoch','localtime') <= ?")
            args.append(d2)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""

        try:
            page = max(1, int(one("page", "1") or 1))
        except ValueError:
            page = 1
        try:
            size = int(one("size", "20") or 20)
        except ValueError:
            size = 20
        size = min(200, max(5, size))

        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM meetings" + where, args).fetchone()["c"]
            rows = conn.execute(
                "SELECT id, title, project, level, created_at, status, owner_uid, owner_name,"
                " duration, audio_file, length(transcript) tlen, length(report) rlen"
                " FROM meetings" + where + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
                args + [size, (page - 1) * size]).fetchall()

        items = []
        for r in rows:
            item = dict(r)
            name = item.get("audio_file") or ""
            size_bytes = 0
            if name:
                try:
                    fp = UPLOAD_DIR / name
                    if fp.is_file():
                        size_bytes = fp.stat().st_size
                except OSError:
                    size_bytes = 0
            item["bytes"] = size_bytes
            items.append(item)
        return self._send_json({
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "items": items,
        })

    def _admin_speakers(self, query: dict):
        """声纹库：按登录账号列（1.5.0 起一个人一份，不再按项目重复）。"""
        if not self._require_admin():
            return
        owner = str((query.get("owner") or [""])[0] or "").strip()
        sql = ("SELECT v.owner_uid, v.name, v.project, v.group_id, v.voiceprint_id,"
               " v.enrolled_at, v.updated_at,"
               " COALESCE((SELECT MAX(m.owner_name) FROM meetings m"
               "           WHERE m.owner_uid=v.owner_uid),'') owner_name,"
               " (SELECT COUNT(*) FROM meetings m WHERE m.owner_uid=v.owner_uid"
               "  AND m.speaker_map LIKE '%' || v.name || '%') uses"
               " FROM voiceprints v")
        args: list = []
        if owner:
            # 支持按 uid 片段或姓名筛（datalist 里给的是「姓名 · uid 尾号」）
            like = f"%{owner}%"
            sql += (" WHERE v.owner_uid LIKE ? OR v.owner_uid IN"
                    " (SELECT owner_uid FROM meetings WHERE owner_name LIKE ?)")
            args.extend([like, like])
        sql += " ORDER BY v.owner_uid, v.updated_at DESC LIMIT 500"
        with db_connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return self._send_json([dict(r) for r in rows])

    def _admin_vp_probe(self):
        """管理员自检：声纹库是否可读、比对接口是否已开通（同时刷新缓存状态）。"""
        if not self._require_admin():
            return
        out = {"ok": False, "groups": 0, "voiceprints": 0, "error": ""}
        try:
            _api_creds()
        except RuntimeError as e:
            out["error"] = str(e)
            return self._send_json(out)

        try:
            resp = tc_api("VoicePrintGroupList", {})
            out["groups"] = len([g for g in ((resp.get("Data") or {}).get("GroupIds") or [])])
        except Exception as e:  # noqa: BLE001
            out["error"] = str(e)
            return self._send_json(out)
        try:
            cnt = tc_api("VoicePrintCount", {})
            out["voiceprints"] = int(((cnt.get("Data") or {}).get("Total")) or 0)
        except Exception:  # noqa: BLE001
            pass

        st = vp_health(force=True)
        out["ok"] = bool(st.get("ok"))
        out["error"] = st.get("error") or ""
        out["checked_at"] = int(st.get("ts") or 0)
        return self._send_json(out)

    def _admin_vp_migrate(self):
        """手动重跑「旧项目声纹 → 按用户声纹」的迁移（幂等，跑过的会跳过）。"""
        if not self._require_admin():
            return
        stats = migrate_voiceprint_owners(force=True)
        return self._send_json(stats)

    # ---- AI 调用统计 ----

    AI_KIND_LABEL = {"asr": "语音识别", "llm": "纪要生成", "vp": "声纹识别"}

    def _admin_ai_stats(self, query: dict):
        """近 N 天的调用量、费用、时长与失败情况，另附全量累计。"""
        if not self._require_admin():
            return
        try:
            days = int(str((query.get("days") or ["14"])[0]))
        except ValueError:
            days = 14
        days = max(1, min(365, days))
        now = int(time.time())
        since = now - days * 86400

        with db_connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) calls, COALESCE(SUM(ok),0) ok,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail,"
                " COALESCE(SUM(cost),0) cost,"
                " COALESCE(SUM(CASE WHEN unit='sec' THEN amount ELSE 0 END),0) sec,"
                " COALESCE(SUM(in_tokens),0) tin, COALESCE(SUM(out_tokens),0) tout,"
                " COALESCE(SUM(CASE WHEN unit='call' THEN amount ELSE 0 END),0) vcalls"
                " FROM ai_calls WHERE ts>=?", (since,)).fetchone()
            by_kind = [dict(r) for r in conn.execute(
                "SELECT kind, COUNT(*) calls, COALESCE(SUM(cost),0) cost,"
                " COALESCE(SUM(CASE WHEN unit='sec' THEN amount ELSE 0 END),0) sec,"
                " COALESCE(SUM(in_tokens),0) tin, COALESCE(SUM(out_tokens),0) tout,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail"
                " FROM ai_calls WHERE ts>=? GROUP BY kind ORDER BY calls DESC", (since,))]
            by_action = [dict(r) for r in conn.execute(
                "SELECT kind, action, model, COUNT(*) calls, COALESCE(SUM(cost),0) cost,"
                " COALESCE(AVG(ms),0) avg_ms,"
                " COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) fail"
                " FROM ai_calls WHERE ts>=? GROUP BY kind, action, model"
                " ORDER BY calls DESC LIMIT 20", (since,))]
            daily = [dict(r) for r in conn.execute(
                "SELECT date(ts,'unixepoch','localtime') d, kind, COUNT(*) calls,"
                " COALESCE(SUM(cost),0) cost FROM ai_calls WHERE ts>=?"
                " GROUP BY d, kind ORDER BY d", (since,))]
            top = [dict(r) for r in conn.execute(
                "SELECT meeting_id, MAX(title) title, COUNT(*) calls,"
                " COALESCE(SUM(cost),0) cost, MAX(ts) last_ts FROM ai_calls"
                " WHERE ts>=? AND meeting_id<>'' GROUP BY meeting_id"
                " ORDER BY cost DESC, calls DESC LIMIT 8", (since,))]
            errors = [dict(r) for r in conn.execute(
                "SELECT ts, kind, action, model, title, meeting_id, detail FROM ai_calls"
                " WHERE ok=0 ORDER BY ts DESC LIMIT 5")]
            alltime = conn.execute(
                "SELECT COUNT(*) calls, COALESCE(SUM(cost),0) cost FROM ai_calls").fetchone()

        kinds = {k["kind"]: k for k in by_kind}
        return self._send_json({
            "days": days,
            "now": now,
            "total": dict(total),
            "by_kind": by_kind,
            "by_action": by_action,
            "daily": daily,
            "top_meetings": top,
            "recent_errors": errors,
            "all_calls": int(alltime["calls"] or 0),
            "all_cost": round(float(alltime["cost"] or 0), 6),
            "kind_labels": self.AI_KIND_LABEL,
            "pricing": {
                "asr_hour": ai_price("ASR_HOUR"),
                "vp_kcall": ai_price("VP_KCALL"),
                "llm_in": ai_price("LLM_IN"),
                "llm_out": ai_price("LLM_OUT"),
            },
            "has_kinds": sorted(kinds.keys()),
        })

    def _admin_ai_calls(self, query: dict):
        """调用明细（分页 + 筛选）。"""
        if not self._require_admin():
            return

        def one(key: str, default: str = "") -> str:
            return str((query.get(key) or [default])[0] or "").strip()

        conds, args = [], []
        kind = one("kind")
        if kind:
            conds.append("kind=?")
            args.append(kind)
        okv = one("ok")
        if okv in ("0", "1"):
            conds.append("ok=?")
            args.append(int(okv))
        try:
            days = int(one("days", "0") or 0)
        except ValueError:
            days = 0
        if days > 0:
            conds.append("ts>=?")
            args.append(int(time.time()) - days * 86400)
        kw = one("q")
        if kw:
            like = f"%{kw}%"
            conds.append("(title LIKE ? OR action LIKE ? OR model LIKE ? OR meeting_id LIKE ?"
                         " OR detail LIKE ?)")
            args += [like] * 5
        mid = one("meeting_id")
        if mid:
            conds.append("meeting_id=?")
            args.append(mid)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""

        try:
            page = max(1, int(one("page", "1") or 1))
        except ValueError:
            page = 1
        try:
            size = int(one("size", "20") or 20)
        except ValueError:
            size = 20
        size = min(200, max(5, size))

        with db_connect() as conn:
            total = conn.execute("SELECT COUNT(*) c FROM ai_calls" + where, args).fetchone()["c"]
            agg = conn.execute(
                "SELECT COALESCE(SUM(cost),0) cost, COUNT(*) calls FROM ai_calls" + where,
                args).fetchone()
            rows = conn.execute(
                "SELECT * FROM ai_calls" + where + " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                args + [size, (page - 1) * size]).fetchall()
        return self._send_json({
            "total": total,
            "page": page,
            "size": size,
            "pages": max(1, (total + size - 1) // size),
            "cost": round(float(agg["cost"] or 0), 6),
            "kind_labels": self.AI_KIND_LABEL,
            "items": [dict(r) for r in rows],
        })

    def _admin_delete_speaker(self):
        if not self._require_admin():
            return
        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"detail": "请求体不是合法 JSON"}, 400)
        owner_uid = str(payload.get("owner_uid") or "").strip()
        name = str(payload.get("name") or "").strip()
        if not name:
            return self._send_json({"detail": "缺少姓名"}, 400)
        with db_connect() as conn:
            if owner_uid:
                cur = conn.execute(
                    "DELETE FROM voiceprints WHERE owner_uid=? AND name=?", (owner_uid, name))
            else:
                cur = conn.execute("DELETE FROM voiceprints WHERE owner_uid='' AND name=?", (name,))
            deleted = cur.rowcount
        print(f"[admin] voiceprint removed: owner={owner_uid!r} name={name!r}", flush=True)
        return self._send_json({"ok": True, "deleted": deleted})

    def _get_config(self):
        _, _, admin = self._identity()
        sid = (CFG.get("TC_API_SECRETID") or "").strip()
        skey = (CFG.get("TC_API_SECRETKEY") or "").strip()
        sdk = (CFG.get("TC_SDKAPPID") or "").strip()
        sdk_key = (CFG.get("TC_SECRETKEY") or "").strip()
        llm = (CFG.get("LLM_API_KEY") or "").strip()
        if not admin:
            # 普通用户不需要、也不应该看到服务端凭证信息
            return self._send_json({
                "admin": False,
                "voiceprint": bool(sid and skey),
                "threshold": float(CFG.get("VP_THRESHOLD", "75") or 75),
            })
        override_keys: list[str] = []
        if OVERRIDE_FILE.exists():
            try:
                override_keys = sorted((json.loads(
                    OVERRIDE_FILE.read_text(encoding="utf-8")) or {}).keys())
            except Exception:
                override_keys = []
        return self._send_json({
            "admin": admin,
            # 录音识别（腾讯云 TRTC 应用）
            "sdkappid": sdk,
            "sdk_configured": bool(sdk and sdk_key),
            "sdk_secret_tail": sdk_key[-4:] if sdk_key else "",
            # 声纹（账号级 API 密钥）
            "api_configured": bool(sid and skey),
            "secretid": sid,
            "secretid_tail": sid[-4:] if sid else "",
            "secretkey_tail": skey[-4:] if skey else "",
            "threshold": float(CFG.get("VP_THRESHOLD", "75") or 75),
            # 引擎与模型
            "rt_engine": CFG.get("TC_RT_ENGINE", "bigmodel"),
            "engine": CFG.get("TC_ENGINE", "bigmodel"),
            "language": CFG.get("TC_LANGUAGE", "zh"),
            "llm_base_url": CFG.get("LLM_BASE_URL", ""),
            "llm_model": CFG.get("LLM_MODEL", ""),
            "llm_configured": bool(llm),
            # 费用估算单价（元/小时、元/千次、元/百万 token）
            "ai_price": {
                "asr_hour": ai_price("ASR_HOUR"),
                "vp_kcall": ai_price("VP_KCALL"),
                "llm_in": ai_price("LLM_IN"),
                "llm_out": ai_price("LLM_OUT"),
            },
            # 诊断
            "override_keys": override_keys,
            "override_path": str(OVERRIDE_FILE),
            "version": VERSION,
        })

    # 管理页允许在线修改的键
    CONFIG_KEYS = ("TC_SDKAPPID", "TC_SECRETKEY", "TC_API_SECRETID", "TC_API_SECRETKEY",
                   "VP_THRESHOLD", "TC_RT_ENGINE", "TC_ENGINE", "TC_LANGUAGE",
                   "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                   "AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                   "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT")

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

        if "VP_THRESHOLD" in patch:
            try:
                thr = float(patch["VP_THRESHOLD"])
            except ValueError:
                return self._send_json({"detail": "声纹阈值必须是数字"}, 400)
            if not 50 <= thr <= 99:
                return self._send_json({"detail": "声纹阈值应在 50~99 之间"}, 400)
            patch["VP_THRESHOLD"] = str(int(thr)) if thr.is_integer() else str(thr)
        if "LLM_BASE_URL" in patch and not patch["LLM_BASE_URL"].lower().startswith(
                ("http://", "https://")):
            return self._send_json({"detail": "LLM 接口地址必须以 http:// 或 https:// 开头"}, 400)
        if "TC_SDKAPPID" in patch and not patch["TC_SDKAPPID"].isdigit():
            return self._send_json({"detail": "SDKAppID 应该是纯数字"}, 400)
        for key in ("AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                    "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT"):
            if key in patch:
                try:
                    val = float(patch[key])
                except ValueError:
                    return self._send_json({"detail": f"{key} 必须是数字"}, 400)
                if not 0 <= val <= 100000:
                    return self._send_json({"detail": f"{key} 超出合理范围（0~100000）"}, 400)
                patch[key] = str(val)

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
        print(f"[config] updated keys: {sorted(patch)}", flush=True)
        sid = (CFG.get("TC_API_SECRETID") or "").strip()
        return self._send_json({
            "ok": True,
            "updated": sorted(patch),
            "api_configured": bool(sid and (CFG.get("TC_API_SECRETKEY") or "").strip()),
            "secretid_tail": sid[-4:] if sid else "",
        })

    def _fetch(self, meeting_id: str):
        with db_connect() as conn:
            return conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()

    def _can_access(self, row, uid: str, admin: bool) -> bool:
        return admin or row["owner_uid"] in ("", uid)

    def _get_meeting(self, meeting_id: str):
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        data = dict(row)
        data["segments"] = parse_transcript_lines(row["transcript"])
        return self._send_json(data)

    def _live_state(self, meeting_id: str):
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权查看该会议"}, 403)
        return self._send_json({
            "id": row["id"],
            "status": row["status"],
            "live_text": row["live_text"] or "",
            "error": row["error"] or "",
            "duration": row["duration"],
        })

    def _delete_meeting(self, meeting_id: str):
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权删除该会议"}, 403)
        with db_connect() as conn:
            conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
        for p in UPLOAD_DIR.glob(f"{meeting_id}*"):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
        return self._send_json({"ok": True})

    def _update_meeting(self, meeting_id: str):
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        payload: dict = {}
        if "application/json" in ctype:
            payload = json.loads(self._read_body() or b"{}")
        else:
            body = self._read_body()
            fields, _ = parse_multipart(body, ctype) if "multipart" in ctype else ({}, {})
            payload = fields or {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        sets, args = [], []
        for key in ("title", "project", "level"):
            if key in payload and payload[key] is not None:
                val = str(payload[key]).strip()
                if key == "title":
                    val = val or row["title"]
                sets.append(f"{key}=?")
                args.append(val)

        speaker_map = None
        if "speaker_map" in payload and payload["speaker_map"] is not None:
            sm = payload["speaker_map"]
            if isinstance(sm, str):
                try:
                    sm = json.loads(sm)
                except Exception:
                    sm = {}
            clean = {str(k): str(v).strip()[:40] for k, v in (sm or {}).items() if str(v).strip()}
            speaker_map = clean
            sets.append("speaker_map=?")
            args.append(json.dumps(clean, ensure_ascii=False))

        if not sets:
            return self._send_json({"detail": "没有要修改的字段"}, 400)

        args.append(meeting_id)
        with db_connect() as conn:
            conn.execute(f"UPDATE meetings SET {', '.join(sets)} WHERE id=?", args)

        # 改了说话人名字，纪要里的旧称呼就过期了，稍后重写一遍（先做完声纹注册）
        need_rewrite = False
        if speaker_map is not None and row["status"] == "done":
            try:
                old_map = json.loads(row["speaker_map"] or "{}") or {}
            except Exception:
                old_map = {}
            need_rewrite = old_map != speaker_map and bool((row["transcript"] or "").strip())

        # 说话人名字记进本人（登录账号）的声纹库，下次换项目也能直接选
        if speaker_map:
            project = (payload.get("project") or row["project"] or "").strip()
            owner_uid = row["owner_uid"] or ""
            now = int(time.time())
            with db_connect() as conn:
                for name in speaker_map.values():
                    try:
                        conn.execute(
                            "INSERT INTO voiceprints (owner_uid, name, project, updated_at)"
                            " VALUES (?,?,?,?) ON CONFLICT(owner_uid, name) DO UPDATE SET"
                            " project=excluded.project, updated_at=excluded.updated_at",
                            (owner_uid, str(name).strip(), project, now))
                    except Exception:
                        pass
            self._enroll_voiceprints(meeting_id, owner_uid, project, speaker_map)

        if need_rewrite:
            regenerate_report_async(meeting_id)

        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        if need_rewrite:
            data["rewriting"] = True
        return self._send_json(data)

    def _enroll_voiceprints(self, meeting_id: str, owner_uid: str, project: str,
                            speaker_map: dict):
        """把本次命名的说话人音频注册进本人声纹库（后台执行，失败不影响保存）。"""
        row = self._fetch(meeting_id)
        if not row:
            return
        audio_name = row["audio_file"] or ""
        transcript = row["transcript"] or ""
        if not audio_name or not transcript.strip():
            return
        audio_path = UPLOAD_DIR / audio_name
        if not audio_path.is_file():
            return
        threading.Thread(
            target=enroll_meeting_speakers,
            args=(meeting_id, audio_path, owner_uid, project, dict(speaker_map), transcript),
            daemon=True,
        ).start()

    def _retry_voiceprint(self, meeting_id: str):
        """对已有会议重跑一次声纹检索，方便排查或补标名字。"""
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)
        audio_name = row["audio_file"] or ""
        transcript = row["transcript"] or ""
        if not audio_name or not transcript.strip():
            return self._send_json({"detail": "还没有录音或逐字稿，无法识别"}, 400)
        audio_path = UPLOAD_DIR / audio_name
        if not audio_path.is_file():
            return self._send_json({"detail": "录音文件已丢失"}, 400)
        speaker_map: dict = {}
        try:
            speaker_map = json.loads(row["speaker_map"] or "{}") or {}
        except Exception:  # noqa: BLE001
            speaker_map = {}
        found, debug = auto_identify_speakers(meeting_id, audio_path,
                                              row["owner_uid"] or "", transcript)
        before = dict(speaker_map)
        for spk, info in (found or {}).items():
            speaker_map.setdefault(str(spk), info["name"])
        with db_connect() as conn:
            conn.execute("UPDATE meetings SET speaker_map=?, spk_auto=?, vp_debug=? WHERE id=?",
                         (json.dumps(speaker_map, ensure_ascii=False),
                          json.dumps(found or {}, ensure_ascii=False),
                          json.dumps(debug, ensure_ascii=False), meeting_id))
        # 认出新名字后纪要还是旧的「说话人1」，得跟着重写
        rewritten = speaker_map != before and row["status"] == "done"
        if rewritten:
            regenerate_report_async(meeting_id)
        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        if rewritten:
            data["rewriting"] = True
        return self._send_json(data)

    def _merge_speakers(self, meeting_id: str):
        """合并说话人（同一个人被分成两个），并重排编号、重写纪要。

        sources 为空时只做编号整理（云端编号不一定从 0 开始）。
        """
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权修改该会议"}, 403)

        transcript = row["transcript"] or ""
        if not transcript.strip():
            return self._send_json({"detail": "还没有逐字稿，无法合并"}, 400)

        try:
            payload = json.loads(self._read_body() or b"{}")
        except Exception:
            payload = {}
        sources = [str(s).strip() for s in (payload.get("sources") or []) if str(s).strip()]
        target = str(payload.get("target") or "").strip()
        if sources:
            if len(set(sources)) < 2:
                return self._send_json({"detail": "至少选两个说话人才能合并"}, 400)
            if not target:
                target = sources[0]
            if target not in sources:
                sources.append(target)

        try:
            old_map = json.loads(row["speaker_map"] or "{}") or {}
        except Exception:
            old_map = {}
        try:
            old_auto = json.loads(row["spk_auto"] or "{}") or {}
        except Exception:
            old_auto = {}

        text = transcript
        merged_map: dict = {}
        merged_auto: dict = {}
        if sources:
            def _swap(m):
                num = m.group(1)
                return "spk:" + (target if num in sources else num)
            text = re.sub(r"spk:(\d+)", _swap, text)
            for k, v in old_map.items():
                nk = target if k in sources else k
                if nk == target and merged_map.get(nk):
                    continue            # 目标已有名字，优先保留
                merged_map[nk] = v
            for k, v in old_auto.items():
                nk = target if k in sources else k
                merged_auto.setdefault(nk, v)
        else:
            merged_map = dict(old_map)
            merged_auto = dict(old_auto)

        # 重排编号：说话人永远从「说话人1」开始连续
        text, remap = renumber_speakers(text, base=0)
        if remap:
            merged_map = {remap.get(k, k): v for k, v in merged_map.items()}
            merged_auto = {remap.get(k, k): v for k, v in merged_auto.items()}

        # vp_debug 里的分数也按同样的映射重排，否则合并后提示会挂到错误的说话人下面
        try:
            vp_debug = json.loads(row["vp_debug"] or "{}") or {}
        except Exception:
            vp_debug = {}
        scores = vp_debug.get("scores")
        if isinstance(scores, dict) and scores:
            new_scores: dict = {}
            for k, v in scores.items():
                nk = target if (sources and k in sources) else k
                new_scores.setdefault(remap.get(nk, nk), v)
            vp_debug["scores"] = new_scores

        with db_connect() as conn:
            conn.execute("UPDATE meetings SET transcript=?, speaker_map=?, spk_auto=?, vp_debug=? "
                         "WHERE id=?",
                         (text, json.dumps(merged_map, ensure_ascii=False),
                          json.dumps(merged_auto, ensure_ascii=False),
                          json.dumps(vp_debug, ensure_ascii=False), meeting_id))
        print(f"[merge] {meeting_id} sources={sources} target={target} "
              f"remap={remap}", flush=True)
        regenerate_report_async(meeting_id)
        updated = self._fetch(meeting_id)
        data = dict(updated)
        data["segments"] = parse_transcript_lines(updated["transcript"])
        data["rewriting"] = True
        return self._send_json(data)

    def _resummarize(self, meeting_id: str):
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)
        transcript = row["transcript"] or ""
        if not transcript.strip():
            return self._send_json({"detail": "还没有逐字稿，无法重新生成"}, 400)

        sm = {}
        try:
            sm = json.loads(row["speaker_map"] or "{}")
        except Exception:
            sm = {}
        text = apply_speaker_names(transcript, sm)

        with db_connect() as conn:
            conn.execute("UPDATE meetings SET status='summarizing', error='' WHERE id=?", (meeting_id,))
        threading.Thread(target=self._do_resummarize, args=(meeting_id, text), daemon=True).start()
        return self._send_json({"ok": True, "status": "summarizing"})

    @staticmethod
    def _do_resummarize(meeting_id: str, text: str):
        with ai_bind(meeting_id):
            try:
                report = summarize(text, action="重新生成纪要")
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET report=?, status='done' WHERE id=?",
                                 (report, meeting_id))
            except Exception as e:  # noqa: BLE001
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                                 (str(e), meeting_id))

    def _init_meeting(self):
        """录音开始前先建记录，用于边录边转写。"""
        ctype = self.headers.get("Content-Type", "")
        fields: dict = {}
        body = self._read_body()
        if "application/json" in ctype:
            try:
                fields = json.loads(body or b"{}")
            except Exception:
                fields = {}
        elif "multipart" in ctype:
            fields, _ = parse_multipart(body, ctype)
        elif body:
            fields = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}

        uid, name, _ = self._identity()
        meeting_id = str(uuid.uuid4())
        title = (str(fields.get("title") or "")).strip() or "未命名会议"
        project = (str(fields.get("project") or "")).strip()
        level = (str(fields.get("level") or "")).strip()
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status, "
                "audio_file, owner_uid, owner_name) VALUES (?,?,?,?,?,?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "recording", "", uid, name))
        return self._send_json({"id": meeting_id, "status": "recording"})

    def _add_chunk(self, meeting_id: str):
        """录音中上传一段（约 20~30 秒），立刻识别并把结果追加到 live_text。"""
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._send_json({"detail": "需要 multipart/form-data"}, 400)
        body = self._read_body()
        fields, files = parse_multipart(body, ctype)
        if "file" not in files:
            return self._send_json({"detail": "缺少音频分片"}, 400)

        filename, content = files["file"]
        if not content:
            return self._send_json({"detail": "分片内容为空"}, 400)
        ext = Path(filename or "").suffix.lower() or ".m4a"
        if ext not in ALLOWED_EXT:
            ext = ".m4a"
        seq = int(fields.get("seq") or 0)
        noasr = str(fields.get("noasr") or "") in ("1", "true", "yes")
        try:
            chunk_sec = float(fields.get("dur") or 0)
        except (TypeError, ValueError):
            chunk_sec = 0
        part_path = UPLOAD_DIR / f"{meeting_id}_part{seq:03d}{ext}"
        part_path.write_bytes(content)

        # 实时识别已经在上屏时，这里只留音频、不重复烧识别额度
        if noasr:
            if chunk_sec > 0:
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET duration=duration+? WHERE id=?",
                                 (int(chunk_sec), meeting_id))
            return self._send_json({"seq": seq, "text": "", "skipped": True})

        try:
            _t0 = time.time()
            text = transcribe_inline(content, fast=True)
        except Exception as e:  # noqa: BLE001
            log_ai_call("asr", "分片识别", provider="tencent",
                        model=str(CFG.get("TC_ENGINE") or "bigmodel"),
                        meeting_id=meeting_id, ok=False,
                        ms=(time.time() - _t0) * 1000, detail=str(e))
            return self._send_json({"detail": f"分片识别失败: {e}", "seq": seq}, 200)
        log_ai_call("asr", "分片识别", provider="tencent",
                    model=str(CFG.get("TC_ENGINE") or "bigmodel"),
                    meeting_id=meeting_id, ok=True,
                    ms=(time.time() - _t0) * 1000, amount=chunk_sec, unit="sec",
                    detail=f"第 {seq} 段")

        plain = re.sub(r"\[[^\]]*\]", "", text or "").strip()
        if plain:
            with db_connect() as conn:
                cur = conn.execute("SELECT live_text FROM meetings WHERE id=?", (meeting_id,)).fetchone()
                live = (cur["live_text"] if cur else "") or ""
                if len(live) > 20000:
                    live = live[-16000:]
                live = (live + "\n" + text).strip()
                conn.execute("UPDATE meetings SET live_text=? WHERE id=?", (live, meeting_id))
                conn.execute("UPDATE meetings SET duration=duration+? WHERE id=?",
                             (int(chunk_sec or 30), meeting_id))

        with db_connect() as conn:
            cur = conn.execute("SELECT live_text FROM meetings WHERE id=?", (meeting_id,)).fetchone()
        return self._send_json({"seq": seq, "text": text, "live_text": cur["live_text"] if cur else ""})

    def _finish_meeting(self, meeting_id: str):
        """录音结束：合并分片（或接收完整文件），转入整段识别 + 生成纪要。"""
        uid, _, admin = self._identity()
        row = self._fetch(meeting_id)
        if not row:
            return self._send_json({"detail": "会议不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权操作该会议"}, 403)

        ctype = self.headers.get("Content-Type", "")
        uploaded = None
        if "multipart/form-data" in ctype:
            body = self._read_body()
            fields, files = parse_multipart(body, ctype)
            if "file" in files:
                filename, content = files["file"]
                if content:
                    ext = Path(filename or "").suffix.lower() or ".m4a"
                    if ext not in ALLOWED_EXT:
                        ext = ".m4a"
                    uploaded = UPLOAD_DIR / f"{meeting_id}{ext}"
                    uploaded.write_bytes(content)
            d = str(fields.get("duration") or "").strip()
            if d.isdigit():
                with db_connect() as conn:
                    conn.execute("UPDATE meetings SET duration=? WHERE id=?", (int(d), meeting_id))

        if uploaded is None:
            uploaded = merge_parts(meeting_id)

        if uploaded is None or not uploaded.exists() or uploaded.stat().st_size == 0:
            with db_connect() as conn:
                conn.execute("UPDATE meetings SET status='failed', error=? WHERE id=?",
                             ("没有收到任何音频数据", meeting_id))
            return self._send_json({"detail": "没有收到任何音频数据", "status": "failed"}, 400)

        with db_connect() as conn:
            conn.execute("UPDATE meetings SET audio_file=?, status='pending', error='' WHERE id=?",
                         (uploaded.name, meeting_id))
        # 边录边转写用的是实时识别，和下面的整段识别是两笔开销，按会议时长单独计量一次
        cur = self._fetch(meeting_id)
        live_sec = int((cur["duration"] if cur else 0) or 0)
        if cur and (cur["live_text"] or "").strip() and live_sec > 0:
            log_ai_call("asr", "实时识别", provider="tencent",
                        model=str(CFG.get("TC_RT_ENGINE") or "bigmodel"),
                        meeting_id=meeting_id, amount=live_sec, unit="sec",
                        detail="按会议时长计（边录边转写）")
        threading.Thread(target=process_meeting, args=(meeting_id, uploaded), daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "pending"})

    def _create_meeting(self):
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._send_text("需要 multipart/form-data", 400)
        body = self._read_body()
        fields, files = parse_multipart(body, ctype)
        if "file" not in files:
            return self._send_json({"detail": "缺少音频文件"}, 400)

        filename, content = files["file"]
        ext = Path(filename or "").suffix.lower() or ".m4a"
        if ext not in ALLOWED_EXT:
            return self._send_json({"detail": f"不支持的格式: {ext}"}, 400)
        if not content:
            return self._send_json({"detail": "音频内容为空"}, 400)

        uid, name, _ = self._identity()
        meeting_id = str(uuid.uuid4())
        audio_path = UPLOAD_DIR / f"{meeting_id}{ext}"
        audio_path.write_bytes(content)

        title = (fields.get("title") or "").strip() or "未命名会议"
        project = (fields.get("project") or "").strip()
        level = (fields.get("level") or "").strip()
        duration = fields.get("duration") or "0"

        with db_connect() as conn:
            conn.execute(
                "INSERT INTO meetings (id, title, project, level, created_at, status, "
                "audio_file, owner_uid, owner_name, duration) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (meeting_id, title, project, level, int(time.time()), "pending",
                 audio_path.name, uid, name, int(duration) if str(duration).isdigit() else 0),
            )
        threading.Thread(target=process_meeting, args=(meeting_id, audio_path),
                         daemon=True).start()
        return self._send_json({"id": meeting_id, "status": "pending"})

    def _serve_media(self, filename: str, query: dict, head: bool = False):
        uid, _, admin = self._identity()
        name = os.path.basename(filename)
        path = (UPLOAD_DIR / name).resolve()
        if path.parent != UPLOAD_DIR or not path.is_file():
            return self._send_json({"detail": "文件不存在"}, 404)
        with db_connect() as conn:
            row = conn.execute("SELECT owner_uid, title FROM meetings WHERE audio_file=?",
                               (name,)).fetchone()
        if not row:
            return self._send_json({"detail": "文件不存在"}, 404)
        if not self._can_access(row, uid, admin):
            return self._send_json({"detail": "无权访问"}, 403)

        ext = path.suffix.lower()
        mime = AUDIO_MIME.get(ext, "application/octet-stream")
        download_name = None
        if (query.get("download") or [""])[0] in ("1", "true"):
            safe_title = re.sub(r'[\\/:*?"<>|]+', "_", row["title"] or "会议录音")
            download_name = f"{safe_title}{ext}"
        self._file_response(path, mime, download_name=download_name, head=head)

    def _serve_static(self, path: str):
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        # 管理页只给管理员，避免直接猜路径绕过入口检查
        if rel.startswith("admin"):
            if not self._require_admin():
                return
        target = (WEBROOT / rel).resolve()
        if not str(target).startswith(str(WEBROOT) + os.sep) and target != WEBROOT:
            return self._send_text("Forbidden", 403)
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            return self._send_text("Not Found", 404)
        mime = MIME.get(target.suffix.lower(), "application/octet-stream")
        self._file_response(target, mime)

    def _file_response(self, path: Path, mime: str, download_name: str | None = None,
                       head: bool = False):
        total = path.stat().st_size
        start, end, partial = 0, total - 1, False
        rng = (self.headers.get("Range") or "").strip()
        if rng.startswith("bytes=") and total > 0:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = int(m.group(2))
                elif m.group(2):
                    start = max(0, total - int(m.group(2)))
                end = min(end, total - 1)
                if start > end or start >= total:
                    start, end = 0, total - 1
                else:
                    partial = True
        length = max(0, end - start + 1)

        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-cache")
        if download_name:
            self.send_header(
                "Content-Disposition",
                "attachment; filename*=UTF-8''" + quote(download_name))
        self.end_headers()
        if head:
            return
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                piece = f.read(min(65536, remaining))
                if not piece:
                    break
                try:
                    self.wfile.write(piece)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(piece)


class UnixHTTPServer(ThreadingHTTPServer):
    """监听 Unix Socket 的 HTTP 服务，供飞牛统一网关转发。"""

    address_family = socket.AF_UNIX
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 128

    def server_bind(self):
        addr = self.server_address
        if isinstance(addr, str) and os.path.lexists(addr):
            try:
                os.unlink(addr)
            except OSError:
                pass
        self.socket.bind(addr)
        if isinstance(addr, str):
            try:
                os.chmod(addr, 0o666)
            except OSError:
                pass

    def server_activate(self):
        self.socket.listen(self.request_queue_size)

    def get_request(self):
        request, _ = self.socket.accept()
        return request, ("unix", 0)


def main():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
    init_db()

    servers = []

    tcp = ThreadingHTTPServer(("127.0.0.1", APP_PORT), Handler)
    tcp.daemon_threads = True
    servers.append(tcp)

    if SOCKET_PATH:
        try:
            usock = UnixHTTPServer(SOCKET_PATH, Handler)
            servers.append(usock)
            print(f"fn-meeting unix socket: {SOCKET_PATH}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] unix socket 启动失败: {e}", flush=True)

    print(f"fn-meeting listening on 127.0.0.1:{APP_PORT}, webroot={WEBROOT}", flush=True)

    # 提前探一次声纹比对是否可用，用户打开页面时就能看到真实状态
    try:
        vp_health_async()
    except Exception:  # noqa: BLE001
        pass

    # 1.5.0：声纹从「按项目」改成「按登录用户」，旧记录在后台搬一次，不阻塞启动
    def _migrate() -> None:
        try:
            st = migrate_voiceprint_owners()
            if not st.get("skipped"):
                print(f"[migrate] 声纹库按用户重建: {st}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[migrate] 失败: {e}", flush=True)

    threading.Thread(target=_migrate, daemon=True).start()

    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
