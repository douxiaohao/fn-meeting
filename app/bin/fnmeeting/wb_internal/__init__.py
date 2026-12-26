"""内置 WorkBuddy CLI 运行时（wb_internal）。

本包把「最小化 WorkBuddy CLI + 云端接口」封装成项目内部的 WorkBuddy 能力，
外部接口（wb.py / cloud.py / rt.py / api_live.py）按 WB_MODE=internal 路由到这里；
WB_MODE=external（仅在显式配置或环境变量指定时启用）继续沿用外部中继的老逻辑。

模块划分：
  · paths       目录、Node 定位、云端地址
  · cli_runtime CLI 网关子进程守护 + 带门禁头的网关请求
  · auth        登录态文件读写、token 自动续期、扫码登录/状态
  · gateway     纪要模型调用（/api/v1/llm/completions）
  · asr_file    整段识别（wb-asr 异步任务，带说话人分离）
  · asr_live    实时识别会话（WebSocket cloud-asr-3）
  · credits     积分余额查询
  · rewards     每日积分任务（Buddy 加油站签到 + Buddy 旅行派猫猫，自动定时）
  · notice      使用内置 WorkBuddy 却未登录时的首页 / 参数配置页提示
  · status      运行状态与通道检测
"""

from .asr_file import transcribe
from .asr_live import live_end, live_get, live_start
from .credits import query as credits_query
from .gateway import llm_chat
from .notice import notice as wb_notice
from .rewards import run as rewards_run
from .rewards import status as rewards_status
from .status import asr_check, asr_status, ready_for_asr, status, stop

__all__ = [
    "transcribe", "live_start", "live_get", "live_end", "credits_query",
    "llm_chat", "asr_check", "asr_status", "ready_for_asr", "status", "stop",
    "rewards_run", "rewards_status", "wb_notice",
]
