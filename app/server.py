"""模块名兼容别名：授时服务核心常被命名为 ``app.server``。

规范实现见 :mod:`app.timeservice` 与 :mod:`app.ntp_server`。
"""
from __future__ import annotations

from .ntp_server import NtpServerProtocol, start_ntp_server
from .timeservice import TimeService

# 常见类名别名
NtpService = TimeService
SyncService = TimeService
TimeServer = TimeService

__all__ = [
    "TimeService",
    "NtpService",
    "SyncService",
    "TimeServer",
    "NtpServerProtocol",
    "start_ntp_server",
]
