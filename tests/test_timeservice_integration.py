"""TimeService 真实 UDP 集成测试：取样、LI 翻转、过期、查询不续期、恢复。

时间参数压缩到毫秒级以保证测试迅速；数值规则本身由 test_discipline.py
用假单调钟按真实 1s 采样节拍做确定性验证。
"""
import asyncio
import socket
import time

import pytest

from app.mock_server import MockNtpServer
from app.ntp import build_request, parse_response
from app.timeservice import TimeService


async def _start_mock(offset: float = 0.0, delay: float = 0.01):
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: MockNtpServer(offset, delay),
        local_addr=("127.0.0.1", 0),
    )
    return transport, protocol, transport.get_extra_info("sockname")[1]


def _ntp_query(port: int, timeout: float = 2.0) -> dict:
    pkt, origin = build_request(time.time())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(pkt, ("127.0.0.1", port))
        data, _ = s.recvfrom(2048)
    resp = parse_response(data)
    resp["origin_matches"] = resp["origin"] == origin
    return resp


async def _wait_for(predicate, timeout: float = 5.0, step: float = 0.05):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return True
        await asyncio.sleep(step)
    return False


def _fast_service(port: int) -> TimeService:
    return TimeService(
        upstream_host="127.0.0.1",
        upstream_port=port,
        listen_host="127.0.0.1",
        listen_port=0,
        interval=0.1,
        timeout=0.09,
        max_age=0.35,
        tolerance=0.05,
    )


def test_sync_then_expire_then_recover_over_udp():
    async def main():
        mock_t, mock_proto, mock_port = await _start_mock(offset=0.0)
        svc = _fast_service(mock_port)
        await svc.start()
        ntp_port = svc.bound_listen_port
        try:
            ok = await _wait_for(lambda: svc.status()["synced"], timeout=4)
            assert ok, svc.status()

            # 下游真实 NTP 查询：LI=0、origin 匹配
            resp = await asyncio.to_thread(_ntp_query, ntp_port)
            assert resp["li"] == 0 and resp["origin_matches"]

            # 上游停答 -> max_age 后 LI=3，但仍回包
            mock_proto.responding = False
            ok = await _wait_for(lambda: svc.status()["li"] == 3, timeout=4)
            assert ok, svc.status()
            assert svc.status()["sample_age_seconds"] >= 0.35 - 1e-6
            resp = await asyncio.to_thread(_ntp_query, ntp_port)
            assert resp["li"] == 3  # 未同步仍回包

            # 下游查询不续期：连续查询后年龄继续增长
            a1 = svc.status()["sample_age_seconds"]
            for _ in range(5):
                await asyncio.to_thread(_ntp_query, ntp_port)
            await asyncio.sleep(0.15)
            a2 = svc.status()["sample_age_seconds"]
            assert a2 > a1

            # 恢复应答 -> 重新同步
            mock_proto.responding = True
            ok = await _wait_for(lambda: svc.status()["synced"], timeout=6)
            assert ok, svc.status()
            resp = await asyncio.to_thread(_ntp_query, ntp_port)
            assert resp["li"] == 0
        finally:
            await svc.stop()
            mock_t.close()

    asyncio.run(main())


def test_source_step_beyond_threshold_flips_li_then_recovers():
    async def main():
        mock_t, mock_proto, mock_port = await _start_mock(offset=0.0)
        svc = _fast_service(mock_port)
        await svc.start()
        try:
            assert await _wait_for(lambda: svc.status()["synced"], timeout=4)
            # 时源突然落后 0.2s（>50ms，但 <2s 恢复样本上限）
            mock_proto.offset = -0.2
            assert await _wait_for(lambda: svc.status()["li"] == 3, timeout=3)
            st = svc.status()
            assert "offset_exceeded" in st["reasons"]
            # 走速必须在下界附近且授时继续向前
            assert 0.5 - 1e-9 <= st["rate"] <= 1.5 + 1e-9
            t_a = svc.clock.now()
            await asyncio.sleep(0.2)
            t_b = svc.clock.now()
            assert t_b > t_a
            assert await _wait_for(lambda: svc.status()["synced"], timeout=6)
        finally:
            await svc.stop()
            mock_t.close()

    asyncio.run(main())


def test_unmatched_reply_is_not_a_sample():
    class WrongOrigin(asyncio.DatagramProtocol):
        def connection_made(self, t):
            self.t = t

        def datagram_received(self, data, addr):
            now = time.time()
            self.t.sendto(build_response_wrong(now), addr)

    def build_response_wrong(now):
        from app.ntp import build_response

        return build_response(999999, now, now)

    async def main():
        loop = asyncio.get_running_loop()
        t, _ = await loop.create_datagram_endpoint(
            WrongOrigin, local_addr=("127.0.0.1", 0)
        )
        port = t.get_extra_info("sockname")[1]
        svc = TimeService(
            upstream_host="127.0.0.1", upstream_port=port, timeout=0.2
        )
        try:
            accepted = await svc.sample_once()
            assert accepted is False
            assert svc.sample is None
            assert svc.unmatched_replies >= 1
        finally:
            t.close()

    asyncio.run(main())


def test_late_reply_after_deadline_not_accepted():
    async def main():
        # delay 0.4s > timeout 0.15s -> 限时内无匹配应答，不形成样本
        mock_t, _, port = await _start_mock(offset=0.0, delay=0.4)
        svc = TimeService(
            upstream_host="127.0.0.1", upstream_port=port, timeout=0.15
        )
        try:
            t0 = time.monotonic()
            accepted = await svc.sample_once()
            elapsed = time.monotonic() - t0
            assert accepted is False
            assert svc.sample is None
            assert svc.timeouts >= 1
            assert 0.15 <= elapsed < 0.35
        finally:
            mock_t.close()

    asyncio.run(main())


def test_listener_bind_failure_does_not_break_service():
    """绑定特权/占用端口失败时 start() 不抛异常，API 状态仍可用。"""

    async def main():
        svc = TimeService(
            upstream_host="127.0.0.1",
            upstream_port=1,  # 无需可达
            listen_host="127.0.0.1",
            listen_port=1,  # 非 root 通常 EACCES；root 下可能可绑，则跳过断言
            interval=10,
        )
        await svc.start()
        try:
            if svc.listen_error is not None:
                assert svc.bound_listen_port is None
                assert svc.status()["ntp_listener"]["bound"] is False
        finally:
            await svc.stop()

    asyncio.run(main())
