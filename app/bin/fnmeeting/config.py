"""路径、常量与运行配置（环境变量 + config.json + 页面覆盖项）。"""

from __future__ import annotations

import json
import os
from pathlib import Path

VERSION = "1.23.0"
# 后端目录（app/bin），tmeet 可执行文件等相对它定位
BIN_DIR = Path(__file__).resolve().parent.parent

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
    "xxx 是「说话人1」「说话人2」这类占位称呼时，正文沿用该称呼，"
    "不要把编号当成姓名，也不要臆测谁是谁。"
)

# 文本导入的是「别处已经整理过的原文/聊天记录/速记」，没有 spk 时间轴，
# 有时带「张三：」这样的人名前缀，提示词要单独写，否则模型会硬套逐字稿格式。
TEXT_PROMPT = (
    "以下内容是用户从其他来源导入的会议原文（可能是语音转写稿、聊天记录、会议速记或他人的会议纪要），"
    "不是带时间轴的逐字稿。请据此整理成结构化会议纪要，严格按这五部分输出，用 Markdown 标题分节："
    "1) 会议主题；2) 讨论要点；3) 达成的结论；4) 待办事项（每条含负责人和截止时间，"
    "原文没提就写「未指定」）；5) 未决问题。"
    "保留原文中的数字、金额、日期和专有名词，不要编造原文没有的信息；"
    "原文用「张三：」「Speaker 1:」这类前缀标出说话人时，正文直接用该名字指代发言人，"
    "遇到未标明的发言不要臆测是谁说的。"
    "如果导入内容本身已是一份纪要，请重组为上述结构并补全缺失部分，不要逐句复述。"
)

# 数据来源标识：本系统录音、腾讯会议同步、语音文件导入、文本导入。
# 库里老的记录 source 为空，一律按「本系统」处理（init_db 会顺手补齐）。
SOURCE_LABELS = {
    "record": "本系统",
    "tmeet": "腾讯会议",
    "audio": "语音导入",
    "text": "文本导入",
    "Apple Watch": "Apple Watch",
    "iPhone": "iPhone",
}


def norm_source(value) -> str:
    """来源值归一（实际字典由 sources.py 从 kv 读取，后台可维护）。"""
    try:
        from .sources import norm_source as _norm
        return _norm(value)
    except Exception:  # noqa: BLE001
        s = str(value or "").strip()
        return s or "record"


def source_label(value) -> str:
    try:
        from .sources import source_label as _label
        return _label(value)
    except Exception:  # noqa: BLE001
        s = norm_source(value)
        return SOURCE_LABELS.get(s, s)

# 费用估算用的默认单价（元）。管理后台可改，仅用于折算展示，不是账单口径。
AI_PRICE_DEFAULTS = {
    "ASR_HOUR": 1.5,     # 录音文件识别 元/小时
    "VP_KCALL": 4.2,     # 声纹比对 元/千次（后付费 0~299 千次/日 档）
    "LLM_IN": 2.0,       # 纪要生成输入 元/百万 token
    "LLM_OUT": 8.0,      # 纪要生成输出 元/百万 token
    # Qwen（阿里云百炼）语音识别按 token 计费，元/百万 token
    "QWEN_OFF_IN": 0.8,   # qwen-audio-3.1-asr-flash-filetrans 输入
    "QWEN_OFF_OUT": 2.7,  # qwen-audio-3.1-asr-flash-filetrans 输出
    "QWEN_RT_IN": 6.0,    # qwen-audio-3.1-asr-flash-streaming 输入
    "QWEN_RT_OUT": 4.5,   # qwen-audio-3.1-asr-flash-streaming 输出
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
                "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                "LLM_PROVIDER", "WB_MODE", "WB_LLM_BASE_URL", "WB_LLM_TOKEN", "WB_LLM_MODEL",
                "TC_ENGINE", "TC_LANGUAGE",
                "TC_ASR_HOST", "TC_RT_ENGINE", "VP_THRESHOLD",
                "VP_PROVIDER", "VP_LOCAL_MODEL", "VP_LOCAL_THRESHOLD",
                "ASR_RT_PROVIDER", "ASR_OFF_PROVIDER", "ASR_LOCAL_URL", "ASR_LOCAL_MODEL",
                "QWEN_API_KEY", "QWEN_BASE_URL", "QWEN_MODEL_OFF", "QWEN_MODEL_RT",
                "QWEN_DIARIZE", "QWEN_SPEAKER_COUNT", "QWEN_LANGUAGE",
                "AI_PRICE_ASR_HOUR", "AI_PRICE_VP_KCALL",
                "TMEET_AUTO_SYNC", "TMEET_SYNC_HOUR", "TMEET_SYNC_DAYS",
                "AI_PRICE_LLM_IN", "AI_PRICE_LLM_OUT",
                "AI_PRICE_QWEN_OFF_IN", "AI_PRICE_QWEN_OFF_OUT",
                "AI_PRICE_QWEN_RT_IN", "AI_PRICE_QWEN_RT_OUT"):
        val = os.environ.get(key)
        if val:
            cfg[key] = val
    cfg.setdefault("LLM_BASE_URL", "https://api.deepseek.com/v1")
    cfg.setdefault("LLM_MODEL", "deepseek-chat")
    # 纪要来源（1.13.0）：api=OpenAI 兼容的云端接口（原路径），workbuddy=WorkBuddy（NAS 客户端中继或内置 CLI）。
    # 1.18.0 起默认 workbuddy + 内置 CLI，装好扫码登录即可用，不需要另配 API Key
    cfg.setdefault("LLM_PROVIDER", "workbuddy")
    # WorkBuddy 取用方式（1.18.0）：internal=项目内置的最小化 WorkBuddy CLI（默认，免配中继地址与令牌，后台扫码登录）；
    # external=外部中继（沿用旧逻辑，兼容已有部署）
    cfg.setdefault("WB_MODE", "internal")
    cfg.setdefault("WB_LLM_BASE_URL", "http://127.0.0.1:23882")
    cfg.setdefault("WB_LLM_MODEL", "deepseek-v4.1-flash")
    cfg.setdefault("TC_ENGINE", "bigmodel")
    cfg.setdefault("TC_LANGUAGE", "zh")
    cfg.setdefault("TC_ASR_HOST", "asr.cloud-rtc.com")
    cfg.setdefault("TC_RT_ENGINE", "bigmodel")
    # 实时识别（边录边上屏）总开关，1=开 0=关；关掉后录音只走结束时整段识别，省一笔实时费用
    cfg.setdefault("RT_ENABLED", "1")
    # 识别服务来源：workbuddy=WorkBuddy（默认，内置 CLI / 外部中继，装好扫码登录即可用），
    # tencent=腾讯云，local=NAS 上的 sherpa-onnx（speech-lab 容器），qwen=阿里云百炼 Qwen-Audio-ASR（1.12.0）
    cfg.setdefault("ASR_RT_PROVIDER", "workbuddy")
    cfg.setdefault("ASR_OFF_PROVIDER", "workbuddy")
    cfg.setdefault("ASR_LOCAL_URL", "http://127.0.0.1:8099")
    cfg.setdefault("ASR_LOCAL_MODEL", "paraformer")
    # Qwen（阿里云百炼）：整段走异步转写（带说话人分离），实时上屏走后端代理的 WebSocket 流式识别
    cfg.setdefault("QWEN_BASE_URL", "https://dashscope.aliyuncs.com")
    cfg.setdefault("QWEN_MODEL_OFF", "qwen-audio-3.1-asr-flash-filetrans")
    cfg.setdefault("QWEN_MODEL_RT", "qwen-audio-3.1-asr-flash-streaming")
    cfg.setdefault("QWEN_DIARIZE", "1")
    cfg.setdefault("QWEN_SPEAKER_COUNT", "0")
    cfg.setdefault("QWEN_LANGUAGE", "zh")
    # 本地整段识别的说话人分离（1.11.6）：1=开 0=关；失败退回全篇 spk:0
    # 1.11.8 起默认用 wespeaker（campplus 在远场低信噪比录音上嵌入挤在一起，容易全并成 1 人）
    cfg.setdefault("ASR_LOCAL_DIARIZE", "1")
    cfg.setdefault("ASR_LOCAL_DIARIZE_MODEL", "wespeaker")
    cfg.setdefault("VP_THRESHOLD", "70")
    # 声纹来源：builtin=随应用打包的内置模型（1.18.0，默认，仅 wespeaker，免装 speech-lab），
    # local=本地 speech-lab（1.11.5），tencent=腾讯云
    cfg.setdefault("VP_PROVIDER", "builtin")
    cfg.setdefault("VP_LOCAL_MODEL", "wespeaker")
    # 本地阈值用 0~100 制（余弦相似度×100），55 对应 0.55
    cfg.setdefault("VP_LOCAL_THRESHOLD", "55")
    # 费用估算单价（只是折算用的参考价，实际以云厂商账单为准）
    for key, val in AI_PRICE_DEFAULTS.items():
        cfg.setdefault("AI_PRICE_" + key, str(val))
    return cfg

CFG = load_config()
_TRUTHY = {"1", "true", "on", "yes", "y"}

def rt_enabled() -> bool:
    """实时识别（边录边上屏）是否开启，来源是「设置」里的 RT_ENABLED。"""
    return str(CFG.get("RT_ENABLED", "1")).strip().lower() in _TRUTHY

def wb_mode() -> str:
    """WorkBuddy 取用方式：internal=内置 CLI（默认），external=外部中继（旧逻辑）。"""
    v = str(CFG.get("WB_MODE", "internal") or "internal").strip().lower()
    return "external" if v in ("external", "relay", "http") else "internal"
