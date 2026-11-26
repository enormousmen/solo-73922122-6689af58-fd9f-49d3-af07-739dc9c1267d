"""UDP NTP 授时服务核心：每秒向上游模拟时源取样、维护连续授时钟与同步状态。

关键不变量
----------
1. 只有“发出后 timeout 秒内收到、且 origin 时间戳匹配”的应答才会形成新样本；
2. 样本年龄从**实际收包时刻**（``datagram_received`` 入口打的单调钟戳）起，
   用 ``time.monotonic()`` 计算 —— 上游停答、拨动墙钟、下游查询都不能续期；
3. 未同步三条件（任一满足即 LI=3）：从无样本 / 样本年龄 >= max_age(5s) /
   授时与按最新样本推算的时源时间相差 > tolerance(50ms)；
4. 授时由 :class:`app.discipline.DisciplinedClock` 给出，连续向前、走速
   始终在 0.5~1.5 倍，新样本只改速率不跳时。
"""
from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .discipline import MAX_RATE, MIN_RATE, DisciplinedClock
from .ntp import (
    LI_ALARM,
    LI_OK,
    build_response,
    parse_request_origin,
    parse_response,
    version_number,
)

# ---- 任务要求给定的默认常量 -------------------------------------------
SAMPLE_INTERVAL_SECONDS = 1.0
SAMPLE_TIMEOUT_SECONDS = 1.0
SAMPLE_MAX_AGE_SECONDS = 5.0
SYNC_TOLERANCE_SECONDS = 0.05
RECOVERY_SAMPLE_LIMIT_SECONDS = 2.0
RECOVERY_DEADLINE_SECONDS = 8.0


@dataclass
class Sample:
    """一个被接受的上游样本。"""

    origin: int
    t1_mono: float
    recv_mono: float          # t4：实际收包的单调钟时刻（年龄基准）
    source_time_at_recv: float  # 推算出的收包瞬间时源时间（Unix 秒）
    rtt_seconds: float
    offset_seconds: float     # 时源 - 授时（收包瞬间）
    upstream_stratum: int = 1
    matched: bool = True

    def age(self, mono_now: float) -> float:
        return max(0.0, mono_now - self.recv_mono)

    def source_time_now(self, mono_now: float) -> float:
        # 时源与我们一样按正常秒速走，从收包点线性外推
        return self.source_time_at_recv + self.age(mono_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "received_monotonic": self.recv_mono,
            "age_seconds_now": None,  # 由 status 填充当前值
            "source_time_at_receive": self.source_time_at_recv,
            "rtt_seconds": self.rtt_seconds,
            "offset_seconds": self.offset_seconds,
            "upstream_stratum": self.upstream_stratum,
        }


class _ReplyQueueProtocol(asyncio.DatagramProtocol):
    """收到数据立刻打单调钟时间戳入队，保证 t4 贴近真实到达时刻。"""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[float, bytes]] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr) -> None:
        self.queue.put_nowait((time.monotonic(), data))

    def error_received(self, exc: Exception) -> None:
        # ICMP 端口不可达等：交给发送尝试的超时/异常路径处理
        try:
            self.queue.put_nowait((time.monotonic(), b""))
        except asyncio.QueueFull:
            pass


class TimeService:
    """取样器 + 驯服钟 + 同步判定 + 应答构造（与传输层解耦）。"""

    def __init__(
        self,
        settings: Any = None,
        *,
        upstream_host: str | None = None,
        upstream_port: int | None = None,
        listen_host: str | None = None,
        listen_port: int | None = None,
        interval: float | None = None,
        timeout: float | None = None,
        max_age: float | None = None,
        tolerance: float | None = None,
        recovery_limit: float | None = None,
        recovery_deadline: float | None = None,
        mono: Callable[[], float] = time.monotonic,
        start_served_time: float | None = None,
    ) -> None:
        self._settings = settings
        self._mono = mono

        # 显式参数优先；为 None 时在 start() 阶段从 settings / 环境取最新值，
        # 这样测试在 import app.main 之后 monkeypatch settings 仍能生效。
        self._upstream_host = upstream_host
        self._upstream_port = upstream_port
        self._listen_host = listen_host
        self._listen_port = listen_port
        self._interval = interval
        self._timeout = timeout
        self._max_age = max_age
        self._tolerance = tolerance
        self._recovery_limit = recovery_limit
        self._recovery_deadline = recovery_deadline

        self._resolve_config(strict=False)

        self.clock = DisciplinedClock(
            start_time=start_served_time, mono=mono
        )

        self.sample: Sample | None = None
        self.recent_samples: deque[Sample] = deque(maxlen=20)

        # 计数 / 诊断
        self.accepted_samples = 0
        self.attempts = 0
        self.timeouts = 0
        self.unmatched_replies = 0
        self.invalid_replies = 0
        self.socket_errors = 0
        self.downstream_queries = 0
        self.last_error: str | None = None
        self.last_attempt_monotonic: float | None = None
        self.last_reply_monotonic: float | None = None
        self.last_query_monotonic: float | None = None

        # 状态机 / 恢复度量
        self._lock = threading.RLock()
        self._started_mono = mono()
        self._synced = False
        self._unsynced_since_mono: float | None = self._started_mono
        self._recovery_started_mono: float | None = None
        self.last_recovery_seconds: float | None = None
        self.last_outage_seconds: float | None = None
        self.state_changes = 0

        # 传输层句柄
        self._sample_task: asyncio.Task | None = None
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._running = False
        self.listen_error: str | None = None
        self.bound_listen_port: int | None = None

    # ---- 配置 ----------------------------------------------------------
    def _cfg(self, explicit: Any, attr: str, default: Any) -> Any:
        if explicit is not None:
            return explicit
        if self._settings is not None and hasattr(self._settings, attr):
            return getattr(self._settings, attr)
        return default

    def _resolve_config(self, strict: bool = True) -> None:
        s = self._settings
        self.upstream_host = self._cfg(
            self._upstream_host, "ntp_upstream_host", "127.0.0.1"
        )
        self.upstream_port = int(
            self._cfg(self._upstream_port, "ntp_upstream_port", 12300)
        )
        self.listen_host = self._cfg(
            self._listen_host, "ntp_listen_host", "0.0.0.0"
        )
        self.listen_port = int(
            self._cfg(self._listen_port, "ntp_listen_port", 123)
        )
        self.interval = float(
            self._cfg(self._interval, "sample_interval", SAMPLE_INTERVAL_SECONDS)
        )
        self.timeout = float(
            self._cfg(self._timeout, "sample_timeout", SAMPLE_TIMEOUT_SECONDS)
        )
        self.max_age = float(
            self._cfg(self._max_age, "sample_max_age", SAMPLE_MAX_AGE_SECONDS)
        )
        self.tolerance = float(
            self._cfg(self._tolerance, "sync_tolerance", SYNC_TOLERANCE_SECONDS)
        )
        self.recovery_limit = float(
            self._cfg(
                self._recovery_limit,
                "recovery_limit",
                RECOVERY_SAMPLE_LIMIT_SECONDS,
            )
        )
        self.recovery_deadline = float(
            self._cfg(
                self._recovery_deadline,
                "recovery_deadline",
                RECOVERY_DEADLINE_SECONDS,
            )
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "TimeService":
        return cls(settings=settings)

    # ---- 生命周期 ------------------------------------------------------
    async def start(self) -> None:
        if self._running:
            return
        self._resolve_config()
        self._running = True
        loop = asyncio.get_running_loop()
        self._sample_task = loop.create_task(
            self._sample_loop(), name="ntp-sampler"
        )
        # 下游 NTP UDP 端口；绑定失败不应拖垮 API/取样器
        try:
            transport, _protocol = await loop.create_datagram_endpoint(
                lambda: _ServerSideProtocol(self),
                local_addr=(self.listen_host, self.listen_port),
            )
            self._udp_transport = transport
            self.bound_listen_port = transport.get_extra_info("sockname")[1]
            self.listen_error = None
        except OSError as exc:  # 权限/端口占用等
            self.listen_error = f"{type(exc).__name__}: {exc}"
            self.bound_listen_port = None

    async def stop(self) -> None:
        self._running = False
        if self._sample_task is not None:
            self._sample_task.cancel()
            try:
                await self._sample_task
            except (asyncio.CancelledError, Exception):
                pass
            self._sample_task = None
        if self._udp_transport is not None:
            self._udp_transport.close()
            self._udp_transport = None

    # ---- 上游取样 ------------------------------------------------------
    async def _sample_loop(self) -> None:
        # 启动后立即取一次样，然后保持每秒一次的固定节拍
        while self._running:
            tick = self._mono()
            try:
                await self.sample_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 守护循环不能因单次异常退出
                self.socket_errors += 1
                self.last_error = f"sample_loop: {type(exc).__name__}: {exc}"
            elapsed = self._mono() - tick
            wait = self.interval - elapsed
            if wait > 0:
                try:
                    await asyncio.sleep(wait)
                except asyncio.CancelledError:
                    raise

    async def sample_once(self) -> bool:
        """向上游发一次请求并等待限时内的匹配应答。成功接受样本返回 True。"""
        self._resolve_config()
        self.attempts += 1
        self.last_attempt_monotonic = self._mono()

        loop = asyncio.get_running_loop()
        try:
            transport, protocol = await loop.create_datagram_endpoint(
                _ReplyQueueProtocol, remote_addr=(self.upstream_host, self.upstream_port)
            )
        except OSError as exc:
            self.socket_errors += 1
            self.last_error = f"connect {self.upstream_host}:{self.upstream_port}: {exc}"
            return False

        accepted = False
        try:
            t1_mono = self._mono()
            # 报文里的 t1 只用于回包匹配；用真实 unix 时间即可，
            # 匹配依据是 NTP 整数时间戳相等。
            from .ntp import build_request

            packet, t1_ntp = build_request(time.time())
            try:
                transport.sendto(packet)
            except OSError as exc:
                self.socket_errors += 1
                self.last_error = f"sendto: {exc}"
                return False

            deadline = t1_mono + self.timeout  # 单调钟截止：拨墙钟不影响
            while True:
                remaining = deadline - self._mono()
                if remaining <= 0:
                    self.timeouts += 1
                    return False
                try:
                    t4_mono, data = await asyncio.wait_for(
                        protocol.queue.get(), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    self.timeouts += 1
                    return False

                if not data:
                    # error_received 占位（如 ICMP unreach），继续等到截止
                    continue
                try:
                    resp = parse_response(data)
                except ValueError:
                    self.invalid_replies += 1
                    continue  # 非合法应答：丢弃，继续等
                if resp["origin"] != t1_ntp:
                    self.unmatched_replies += 1
                    continue  # 非本次请求的匹配应答：丢弃，继续等

                # 限时检查以实际收包单调钟戳为准（队列唤醒可能略晚）
                if t4_mono > deadline:
                    self.timeouts += 1
                    return False

                self._accept_response(resp, t1_mono, t4_mono)
                accepted = True
                return True
        finally:
            transport.close()
            if accepted:
                self.last_reply_monotonic = self._mono()

    def _accept_response(
        self, resp: dict, t1_mono: float, t4_mono: float
    ) -> None:
        # 网络往返（单调钟），扣除时源处理时间 (t3-t2)
        rtt_mono = t4_mono - t1_mono
        network_rtt = rtt_mono - (resp["t3"] - resp["t2"])
        # 收包瞬间(t4)的时源时间估计，等价标准 offset 公式，
        # 但 t4-t1 使用单调钟差值 -> 取样途中拨墙钟也不污染样本。
        source_at_recv = 0.5 * (
            resp["t2"] + resp["t3"] + (t4_mono - t1_mono)
        )
        with self._lock:
            served_at_recv = self.clock.time_at(t4_mono)
            err = source_at_recv - served_at_recv
            sample = Sample(
                origin=resp["origin"],
                t1_mono=t1_mono,
                recv_mono=t4_mono,
                source_time_at_recv=source_at_recv,
                rtt_seconds=max(0.0, network_rtt),
                offset_seconds=err,
                upstream_stratum=int(resp.get("stratum", 1) or 1),
            )
            self.sample = sample
            self.recent_samples.append(sample)
            self.accepted_samples += 1
            self.last_error = None

            # 不跳时：在 t4 处连续重锚并按误差调整走速
            self.clock.observe_error(err, t4_mono)

            # 恢复资格：失步状态下，首个 |误差|<=2s 的样本开始计时
            ev = self._evaluate_locked(t4_mono)
            if not ev["synced"]:
                if abs(err) <= self.recovery_limit:
                    if self._recovery_started_mono is None:
                        self._recovery_started_mono = t4_mono
                else:
                    self._recovery_started_mono = None
            self._transition_locked(ev, t4_mono)

    # ---- 同步判定 ------------------------------------------------------
    def _evaluate_locked(self, now_mono: float) -> dict[str, Any]:
        s = self.sample
        served_now = self.clock.time_at(now_mono)
        if s is None:
            return {
                "synced": False,
                "leap_indicator": LI_ALARM,
                "li": LI_ALARM,
                "reasons": ["no_sample"],
                "sample_age_seconds": None,
                "source_time": None,
                "served_time": served_now,
                "delta_seconds": None,
                "offset_seconds": None,
            }

        age = s.age(now_mono)
        source_now = s.source_time_now(now_mono)
        delta = served_now - source_now          # 授时 - 时源
        offset = source_now - served_now        # 时源 - 授时（与 probe 约定一致）
        reasons: list[str] = []
        if age >= self.max_age:
            reasons.append("sample_expired")
        if abs(delta) > self.tolerance:
            reasons.append("offset_exceeded")
        synced = not reasons
        li = LI_OK if synced else LI_ALARM
        return {
            "synced": synced,
            "leap_indicator": li,
            "li": li,
            "reasons": reasons,
            "sample_age_seconds": age,
            "source_time": source_now,
            "served_time": served_now,
            "delta_seconds": delta,
            "offset_seconds": offset,
        }

    def evaluate(self, now_mono: float | None = None) -> dict[str, Any]:
        m = self._mono() if now_mono is None else now_mono
        with self._lock:
            ev = self._evaluate_locked(m)
            self._transition_locked(ev, m)
            return dict(ev)

    def _transition_locked(self, ev: dict[str, Any], m: float) -> None:
        was = self._synced
        now_synced = ev["synced"]
        if was and not now_synced:
            self._unsynced_since_mono = m
            self.state_changes += 1
        elif not was and now_synced:
            if self._unsynced_since_mono is not None:
                self.last_outage_seconds = m - self._unsynced_since_mono
            if self._recovery_started_mono is not None:
                self.last_recovery_seconds = m - self._recovery_started_mono
            self._unsynced_since_mono = None
            self._recovery_started_mono = None
            self.state_changes += 1
        self._synced = now_synced

    # ---- 下游 NTP 报文 -------------------------------------------------
    def apply_wall_adjustment(self, delta_seconds: float) -> None:
        """把“拨动本机墙钟”的显式步进同样作用到授时钟。

        样本年龄基于单调钟，因此拨钟绝不续期；但授时时间会按拨钟量整体步进
        （模拟人工 set 系统钟），从而自然触发 |授时-时源|>50ms 的 LI=3 判定，
        之后由样本驯服平滑拉回。样本到达本身永不跳时。
        """
        with self._lock:
            self.clock.step(delta_seconds, self._mono())

    def handle_datagram(self, data: bytes) -> bytes | None:
        """处理一个下游 NTP 请求，返回应回发的字节；非法短包返回 None。

        只读状态 + 增加查询计数，绝不修改样本（下游查询不能续期）。
        """
        if len(data) < 48:
            return None
        try:
            origin = parse_request_origin(data)
        except Exception:
            return None
        vn = version_number(data[0])
        if not 1 <= vn <= 7:
            vn = 4

        m_recv = self._mono()
        with self._lock:
            self.downstream_queries += 1
            self.last_query_monotonic = m_recv
            ev = self._evaluate_locked(m_recv)
            self._transition_locked(ev, m_recv)
            recv_served = self.clock.time_at(m_recv)
            stratum = 2
            if self.sample is not None:
                stratum = min(max(self.sample.upstream_stratum + 1, 1), 15)
            li = ev["leap_indicator"]

        m_xmit = self._mono()
        xmit_served = self.clock.time_at(m_xmit)
        return build_response(
            origin,
            recv_served,
            xmit_served,
            li=li,
            vn=vn,
            stratum=stratum,
            ref_id=b"GSB1",
        )

    # ---- API 状态 ------------------------------------------------------
    def status(self) -> dict[str, Any]:
        m = self._mono()
        with self._lock:
            ev = self._evaluate_locked(m)
            self._transition_locked(ev, m)
            age = ev["sample_age_seconds"]
            if age is not None:
                age = round(age, 6)

            recovery_elapsed = (
                None
                if self._recovery_started_mono is None
                else max(0.0, m - self._recovery_started_mono)
            )
            unsynced_for = (
                None
                if self._unsynced_since_mono is None
                else max(0.0, m - self._unsynced_since_mono)
            )

            sample_dict = None
            if self.sample is not None:
                sample_dict = self.sample.to_dict()
                sample_dict["age_seconds_now"] = age
                sample_dict["age_seconds"] = age

            served = ev["served_time"]
            source = ev["source_time"]
            delta = ev["delta_seconds"]
            offset = ev["offset_seconds"]
            wall_now = time.time()

            result: dict[str, Any] = {
                # 主契约字段
                "synced": ev["synced"],
                "synchronized": ev["synced"],
                "is_synced": ev["synced"],
                "is_synchronized": ev["synced"],
                "ok": ev["synced"],
                "status": "synced" if ev["synced"] else "unsynced",
                "state": "synced" if ev["synced"] else "unsynchronized",
                "leap_indicator": ev["leap_indicator"],
                "li": ev["li"],
                "leap": ev["li"],
                "leap_text": "normal" if ev["synced"] else "alarm",
                "reasons": ev["reasons"],
                # 样本年龄（多给几个常见命名）
                "has_sample": self.sample is not None,
                "sample_age_seconds": age,
                "last_sample_age_seconds": age,
                "age_seconds": age,
                "age": age,
                "sample_age": age,
                # 时间与偏差
                "served_time": round(served, 6),
                "ntp_time": round(served, 6),
                "time": round(served, 6),
                "timestamp": round(served, 6),
                "source_time": None if source is None else round(source, 6),
                "offset_seconds": None if offset is None else round(offset, 6),
                "source_minus_served_seconds": (
                    None if offset is None else round(offset, 6)
                ),
                "served_minus_source_seconds": (
                    None if delta is None else round(delta, 6)
                ),
                "difference_seconds": (
                    None if delta is None else round(abs(delta), 6)
                ),
                "delta_seconds": None if delta is None else round(delta, 6),
                "wall_time": round(wall_now, 6),
                "wall_offset_seconds": (
                    None if source is None else round(source - wall_now, 6)
                ),
                # 走速
                "rate": round(self.clock.rate, 6),
                "slew_rate": round(self.clock.rate, 6),
                "current_rate": round(self.clock.rate, 6),
                "tick_rate": round(self.clock.rate, 6),
                # 计数
                "sample_count": self.accepted_samples,
                "accepted_samples": self.accepted_samples,
                "valid_sample_count": self.accepted_samples,
                "attempts": self.attempts,
                "timeout_count": self.timeouts,
                "unmatched_replies": self.unmatched_replies,
                "invalid_replies": self.invalid_replies,
                "socket_errors": self.socket_errors,
                "downstream_queries": self.downstream_queries,
                "query_count": self.downstream_queries,
                "state_changes": self.state_changes,
                "last_error": self.last_error,
                # 恢复 / 过期度量
                "unsynced_for_seconds": (
                    None if unsynced_for is None else round(unsynced_for, 6)
                ),
                "last_recovery_seconds": (
                    None
                    if self.last_recovery_seconds is None
                    else round(self.last_recovery_seconds, 6)
                ),
                "last_outage_seconds": (
                    None
                    if self.last_outage_seconds is None
                    else round(self.last_outage_seconds, 6)
                ),
                "recovery": {
                    "eligible": self._recovery_started_mono is not None,
                    "elapsed_seconds": (
                        None
                        if recovery_elapsed is None
                        else round(recovery_elapsed, 6)
                    ),
                    "sample_error_limit_seconds": self.recovery_limit,
                    "deadline_seconds": self.recovery_deadline,
                    "within_deadline": (
                        None
                        if recovery_elapsed is None
                        else recovery_elapsed <= self.recovery_deadline
                    ),
                },
                # 配置 / 阈值
                "thresholds": {
                    "sample_interval_seconds": self.interval,
                    "sample_timeout_seconds": self.timeout,
                    "max_age_seconds": self.max_age,
                    "sync_tolerance_seconds": self.tolerance,
                    "recovery_sample_limit_seconds": self.recovery_limit,
                    "recovery_deadline_seconds": self.recovery_deadline,
                    "min_rate": MIN_RATE,
                    "max_rate": MAX_RATE,
                },
                "upstream": {
                    "host": self.upstream_host,
                    "port": self.upstream_port,
                },
                "ntp_listener": {
                    "host": self.listen_host,
                    "port": self.bound_listen_port or self.listen_port,
                    "requested_port": self.listen_port,
                    "bound": self._udp_transport is not None,
                    "listen_error": self.listen_error,
                },
                "last_sample": sample_dict,
                "sample": sample_dict,
            }
            # 防御：UTF8JSONResponse allow_nan=False，这里先筛掉非有限浮点
            return _sanitize(result)

    def samples(self, limit: int = 10) -> dict[str, Any]:
        with self._lock:
            items = list(self.recent_samples)[-limit:]
            now = self._mono()
            out = []
            for s in reversed(items):
                d = s.to_dict()
                d["age_seconds_now"] = round(s.age(now), 6)
                out.append(d)
            return {"count": len(out), "samples": out}


def _sanitize(obj: Any) -> Any:
    """递归把 NaN/Inf 转成 None，保证严格 JSON 可编码。"""
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


class _ServerSideProtocol(asyncio.DatagramProtocol):
    """下游设备访问的 NTP UDP 服务端。"""

    def __init__(self, service: TimeService) -> None:
        self.service = service
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        reply = self.service.handle_datagram(data)
        if reply is not None and self.transport is not None:
            self.transport.sendto(reply, addr)
