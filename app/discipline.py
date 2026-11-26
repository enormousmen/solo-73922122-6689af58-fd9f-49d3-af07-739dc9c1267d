"""连续授时钟（驯服钟 / servo clock）。

设计约束（任务要求）：

- 任何情况下授时都连续向前，**绝不跳时**（收到新样本只平滑改变走速）；
- 走速始终夹在正常速度的 ``min_rate`` (0.5) 到 ``max_rate`` (1.5) 倍之间；
- 时间轴以单调钟为参数：``served(t_m) = anchor_t + rate * (t_m - anchor_m)``，
  因此拨动模拟墙钟（``app.clock.WallClock``）完全不会影响授时连续性。

控制律：每次收到匹配样本，得到误差 ``e = 时源时间 - 授时时间``，
把走速设为 ``1 + gain * e`` 并夹到 [0.5, 1.5]。样本之间按该速率线性推进。

对于 \\|e0\\| <= 2s 的首个恢复样本，取 gain=0.7 时的最坏收敛序列
（每秒一个样本）为 2.0 -> 1.5 -> 1.0 -> 0.5 -> 0.15 -> 0.045，
即约 5 秒进入 50ms 同步阈值，小于 8 秒恢复上限，留有裕量。
"""
from __future__ import annotations

import time
from typing import Callable

#: 允许的最小/最大走速（正常速度的倍数，闭区间）
MIN_RATE = 0.5
MAX_RATE = 1.5

#: 比例增益：e 以秒计；0.7 可在约 5 秒内收敛 2s 初差且不振荡
DEFAULT_GAIN = 0.7


class DisciplinedClock:
    """以单调钟为横轴、带受限走速的连续软件钟。"""

    def __init__(
        self,
        start_time: float | None = None,
        *,
        mono: Callable[[], float] = time.monotonic,
        min_rate: float = MIN_RATE,
        max_rate: float = MAX_RATE,
        gain: float = DEFAULT_GAIN,
        initial_rate: float = 1.0,
    ) -> None:
        self._mono = mono
        self.min_rate = min_rate
        self.max_rate = max_rate
        self.gain = gain
        m = mono()
        t = time.time() if start_time is None else start_time
        self._anchor_mono = m
        self._anchor_time = t
        self._rate = min(max(initial_rate, min_rate), max_rate)

    # ---- 读数 ----------------------------------------------------------
    def time_at(self, mono_now: float | None = None) -> float:
        """指定单调钟时刻对应的授时时间（纯函数，不修改状态）。"""
        m = self._mono() if mono_now is None else mono_now
        return self._anchor_time + self._rate * (m - self._anchor_mono)

    def now(self) -> float:
        return self.time_at()

    def step(self, delta_seconds: float, mono_now: float | None = None) -> float:
        """显式步进（模拟管理员/接口拨动本机墙钟）。

        与 :meth:`observe_error` 不同，这里**允许跳时**——它模拟的是人工拨钟；
        跳变后仍从新锚点按有界速率连续向前。样本驯服路径绝不调用本方法，
        因此“收到新样本不跳时”始终成立。返回跳变后的授时时间。
        """
        m = self._mono() if mono_now is None else mono_now
        current = self.time_at(m)
        self._anchor_mono = m
        self._anchor_time = current + delta_seconds
        return self._anchor_time

    @property
    def rate(self) -> float:
        """当前走速倍率，保证在 [min_rate, max_rate] 内。"""
        return self._rate

    # ---- 样本驯服 ------------------------------------------------------
    def observe_error(
        self, error_seconds: float, mono_now: float | None = None
    ) -> float:
        """按新样本误差调整走速；在当前点重新锚定，保证时间不跳变。

        ``error_seconds = 时源时间 - 授时时间``（正=授时偏慢）。
        返回调整前该单调时刻的授时时间。
        """
        m = self._mono() if mono_now is None else mono_now
        served = self.time_at(m)  # 先取连续值
        # 在 m 处用完全相同的 served 重新锚定 -> 数学上零跳变
        self._anchor_mono = m
        self._anchor_time = served
        wanted = 1.0 + self.gain * error_seconds
        self._rate = min(self.max_rate, max(self.min_rate, wanted))
        return served

    def snapshot(self, mono_now: float | None = None) -> dict:
        m = self._mono() if mono_now is None else mono_now
        return {
            "served_time": self.time_at(m),
            "rate": self._rate,
            "slew_rate": self._rate,
            "min_rate": self.min_rate,
            "max_rate": self.max_rate,
            "anchor_monotonic": self._anchor_mono,
        }
