"""运行配置：均可用环境变量覆盖。

保留旧版双路探测（NTP_A_* / NTP_B_*、PROBE_TIMEOUT_SECONDS）配置；
新增单上游授时服务配置（NTP_UPSTREAM_*、NTP_LISTEN_*、同步阈值等）。
"""
from __future__ import annotations

import os


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw not in (None, "") else default


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw not in (None, "") else default


class Settings:
    def __init__(self) -> None:
        # ---- 旧版：双路探测目标（测试 / /probe 仍在使用） ----
        self.ntp_a_host = os.environ.get("NTP_A_HOST", "127.0.0.1")
        self.ntp_a_port = _int("NTP_A_PORT", 12300)
        self.ntp_b_host = os.environ.get("NTP_B_HOST", "127.0.0.1")
        self.ntp_b_port = _int("NTP_B_PORT", 12301)
        # 每路发出后多少秒未收到匹配回包判超时（需求：1 秒）
        self.probe_timeout = _float("PROBE_TIMEOUT_SECONDS", 1.0)

        # ---- 新版：授时服务每秒取样的唯一上游模拟时源 ----
        # 未单独设置 NTP_UPSTREAM_* 时回退到 NTP_A_*（compose 里即 ntp-a）
        self.ntp_upstream_host = os.environ.get(
            "NTP_UPSTREAM_HOST",
            os.environ.get("NTP_A_HOST", "127.0.0.1"),
        )
        self.ntp_upstream_port = _int(
            "NTP_UPSTREAM_PORT", _int("NTP_A_PORT", 12300)
        )

        # ---- 下游设备访问的 UDP NTP 授时端口 ----
        self.ntp_listen_host = os.environ.get(
            "NTP_LISTEN_HOST", os.environ.get("NTP_HOST", "0.0.0.0")
        )
        # 兼容常见命名：NTP_LISTEN_PORT / NTP_PORT / NTP_SERVER_PORT
        listen_port_raw = (
            os.environ.get("NTP_LISTEN_PORT")
            or os.environ.get("NTP_PORT")
            or os.environ.get("NTP_SERVER_PORT")
        )
        self.ntp_listen_port = int(listen_port_raw) if listen_port_raw else 123

        # ---- 取样 / 同步参数（默认值即任务要求值） ----
        self.sample_interval = _float("SAMPLE_INTERVAL_SECONDS", 1.0)
        self.sample_timeout = _float(
            "SAMPLE_TIMEOUT_SECONDS", self.probe_timeout
        )
        self.sample_max_age = _float("SAMPLE_MAX_AGE_SECONDS", 5.0)
        self.sync_tolerance = _float("SYNC_TOLERANCE_SECONDS", 0.05)
        self.recovery_limit = _float("RECOVERY_LIMIT_SECONDS", 2.0)
        self.recovery_deadline = _float("RECOVERY_DEADLINE_SECONDS", 8.0)

        # ---- 模拟时源的运行时控制 HTTP 端口（演示停答/调偏移） ----
        self.source_control_host = os.environ.get(
            "SOURCE_CONTROL_HOST", self.ntp_upstream_host
        )
        self.source_control_port = _int("SOURCE_CONTROL_PORT", 8001)

    def targets(self) -> list[tuple[str, str, int]]:
        return [
            ("source-a", self.ntp_a_host, self.ntp_a_port),
            ("source-b", self.ntp_b_host, self.ntp_b_port),
        ]
