"""模块名兼容别名：同步状态机/驯服钟常被命名为 ``app.sync``。

规范实现见 :mod:`app.timeservice` 与 :mod:`app.discipline`。
"""
from __future__ import annotations

from .discipline import DisciplinedClock
from .timeservice import Sample, TimeService

Synchronizer = TimeService
SyncEngine = TimeService
ServoClock = DisciplinedClock
SmoothClock = DisciplinedClock

__all__ = [
    "TimeService",
    "Synchronizer",
    "SyncEngine",
    "Sample",
    "DisciplinedClock",
    "ServoClock",
    "SmoothClock",
]
