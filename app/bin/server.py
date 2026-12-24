#!/usr/bin/env python3
"""AI 会议助手 —— 飞牛 fnOS 原生应用后端入口。

纯 Python 标准库实现，无第三方依赖。业务代码按职责拆在 fnmeeting/ 包内：
  · config / db / users / aicalls    配置、SQLite、显示名、AI 记账
  · textutil / media / aiedit        纯文本工具、ffmpeg 与静音检测、纪要 AI 编辑
  · local_ai / qwen / wb / cloud     本地识别与声纹、Qwen、WorkBuddy 中继、云端调用
  · tmeet / tc_sign / rt             腾讯会议同步、腾讯云签名、实时识别
  · voiceprint / processing          声纹认人与后台处理
  · api_* / api                      HTTP 路由（按域拆成 mixin）与服务装配

运行方式由 cmd/main 拉起。监听两个入口：
- Unix Socket（${TRIM_APPDEST}/app.sock）：飞牛统一网关，会注入用户身份头
- TCP 127.0.0.1:APP_PORT：健康检查与排障回退
"""

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from fnmeeting.api import main  # noqa: E402

if __name__ == "__main__":
    main()
