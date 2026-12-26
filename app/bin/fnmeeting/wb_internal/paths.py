"""内置 WorkBuddy CLI（wb_internal）的目录、路径与环境解析。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ..config import BIN_DIR, DATA_DIR

# 云端接口地址与模型（与外部中继 relay.mjs 保持一致）
WB_ENDPOINT = (os.environ.get("WB_ENDPOINT", "") or "https://www.workbuddy.cn").rstrip("/")
WS_ASR_URL = (os.environ.get("WB_WS_ASR_URL", "") or "wss://www.workbuddy.cn/v2/audio/asr").rstrip("/")
ASR_MODEL = os.environ.get("WB_ASR_MODEL", "cloud-asr-3") or "cloud-asr-3"
FILE_ASR_MODEL = "wb-asr"


def cli_dir() -> Path:
    """内嵌的最小化 WorkBuddy CLI 目录（打包在 app/bin/wb-cli）。"""
    p = os.environ.get("WB_CLI_DIR", "").strip()
    return Path(p) if p else (BIN_DIR / "wb-cli")


def data_dir() -> Path:
    """CLI 的数据目录，作为子进程的 HOME（登录态、配置都落在这里）。"""
    p = os.environ.get("WB_CLI_DATA_DIR", "").strip()
    d = Path(p) if p else (DATA_DIR / "wb-cli")
    d.mkdir(parents=True, exist_ok=True)
    return d


def runtime_file() -> Path:
    """保存 CLI 网关端口与密码（0600），跨进程重启复用同一个网关。"""
    return data_dir() / "runtime.json"


def gateway_log() -> Path:
    logs = DATA_DIR / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return logs / "wb-cli.log"


def auth_file() -> Path:
    """CLI 网关写下的登录态文件（与 WorkBuddy 桌面端格式一致）。"""
    return (data_dir() / ".local" / "share" / "CodeBuddyExtension" / "Data" / "Public"
            / "auth" / "workbuddy-desktop.info")


def find_node() -> str:
    """定位 Node.js：优先飞牛内置的 nodejs_v22，其次常见路径与 PATH。"""
    explicit = os.environ.get("WB_NODE_BIN", "").strip()
    candidates = [explicit] if explicit else []
    candidates += [
        "/var/apps/nodejs_v22/target/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    for pat in ("/var/apps/nodejs_v*/target/bin/node", "/vol*/@appcenter/nodejs_v*/bin/node"):
        try:
            candidates += sorted(str(p) for p in Path("/").glob(pat.lstrip("/")))
        except OSError:
            pass
    for c in candidates:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return c
    return shutil.which("node") or ""
