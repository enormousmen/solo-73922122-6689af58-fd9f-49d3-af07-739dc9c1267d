"""驯服钟与同步状态机的确定性测试（假单调钟，无真实等待）。

重点锁定任务的硬性数值：
- 走速始终在 0.5~1.5；
- 新样本不跳时、时间连续向前；
- 2s 以内的首个恢复样本 + 每秒稳定样本 -> 8s 内同步；
- 无样本 / 年龄满 5s / 偏差 >50ms 三条件触发 LI=3；
- 年龄只由单调钟决定，拨墙钟、下游查询均不续期。
"""
import pytest

from app.discipline import MAX_RATE, MIN_RATE, DisciplinedClock
from app.timeservice import TimeService


class FakeMono:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def make_service(fake: FakeMono, **kw) -> TimeService:
    kw.setdefault("start_served_time", 0.0)
    return TimeService(mono=fake, **kw)


def feed_sample(
    svc: TimeService,
    fake: FakeMono,
    source_time: float,
    *,
    rtt: float = 0.001,
) -> None:
    """在 fake 当前时刻喂一个“收包”样本，使其推算的收包点时源时间=source_time。"""
    t4 = fake()
    t1 = t4 - rtt
    # source_at_recv = 0.5*(t2+t3+(t4-t1))，取 t2=t3=q -> q = source-rtt/2
    q = source_time - rtt / 2.0
    resp = {
        "origin": 1,
        "t2": q,
        "t3": q,
        "stratum": 1,
    }
    svc._accept_response(resp, t1, t4)


# ---------------------------------------------------------------------------
# DisciplinedClock
# ---------------------------------------------------------------------------
def test_rate_clamped_to_bounds_for_huge_errors():
    fake = FakeMono()
    clk = DisciplinedClock(start_time=0.0, mono=fake)
    clk.observe_error(1e9, fake())
    assert clk.rate == MAX_RATE
    clk.observe_error(-1e9, fake())
    assert clk.rate == MIN_RATE
    assert MIN_RATE <= clk.rate <= MAX_RATE


def test_never_jumps_and_moves_forward():
    fake = FakeMono()
    clk = DisciplinedClock(start_time=100.0, mono=fake)
    prev = clk.now()
    for err in [2.0, -2.0, 50.0, -50.0, 0.3, -0.3]:
        before = clk.time_at(fake())
        clk.observe_error(err, fake())
        after = clk.time_at(fake())
        # 重锚瞬间严格连续（浮点误差内零跳变）
        assert after == pytest.approx(before, abs=1e-9)
        fake.advance(0.1)
        nxt = clk.now()
        assert nxt > prev
        # 0.1s 内增量也必须落在速率界内
        assert 0.1 * MIN_RATE - 1e-9 <= nxt - after <= 0.1 * MAX_RATE + 1e-9
        prev = nxt


def test_effective_rate_over_window_with_rate_changes_is_bounded():
    fake = FakeMono()
    clk = DisciplinedClock(start_time=0.0, mono=fake)
    t0 = fake()
    # 每秒根据巨大误差切换饱和速率；跨切换窗口的平均速率仍是各段凸组合
    for err in [2.0, 2.0, -2.0, -2.0, 0.0]:
        clk.observe_error(err, fake())
        fake.advance(1.0)
    dt = fake() - t0
    served = clk.time_at(fake())
    effective = served / dt  # 起点 served=0
    assert MIN_RATE - 1e-9 <= effective <= MAX_RATE + 1e-9


# ---------------------------------------------------------------------------
# 同步判定三条件
# ---------------------------------------------------------------------------
def test_no_sample_means_alarm_li3():
    fake = FakeMono()
    svc = make_service(fake)
    st = svc.status()
    assert st["synced"] is False
    assert st["li"] == 3 and st["leap_indicator"] == 3
    assert st["sample_age_seconds"] is None
    assert "no_sample" in st["reasons"]
    # 即便没有样本也能构造 LI=3 的回包
    pkt = svc.handle_datagram(_client_packet())
    assert pkt is not None
    assert (pkt[0] >> 6) == 3


def test_age_at_five_seconds_is_expired():
    fake = FakeMono()
    svc = make_service(fake)
    feed_sample(svc, fake, 0.0)  # 与初始授时 0 对齐
    assert svc.status()["synced"] is True
    fake.advance(4.999)
    assert svc.status()["synced"] is True
    fake.advance(0.002)  # 5.001
    st = svc.status()
    assert st["synced"] is False and st["li"] == 3
    assert "sample_expired" in st["reasons"]
    assert st["sample_age_seconds"] >= 5.0


def test_offset_over_50ms_triggers_alarm():
    fake = FakeMono()
    svc = make_service(fake)
    feed_sample(svc, fake, 0.0)
    assert svc.status()["synced"] is True
    fake.advance(1.0)
    # 时源一秒后比授时快 0.1s（走速仍近似 1）
    feed_sample(svc, fake, 1.1)
    st = svc.status()
    assert st["synced"] is False and st["li"] == 3
    assert "offset_exceeded" in st["reasons"]


@pytest.mark.parametrize("gap", [2.0, 1.9, 1.0, 0.05])
def test_recovery_within_8_seconds_for_sample_within_2s(gap):
    """首个恢复样本 |误差|<=2s，之后每秒稳定样本 -> 8s 内必须同步。"""
    fake = FakeMono()
    svc = make_service(fake)

    # 先有一个旧样本并失步（过期）
    feed_sample(svc, fake, 0.0)
    fake.advance(6.0)
    assert svc.status()["synced"] is False

    # 首个恢复样本：时源与当前授时相差恰好 gap（<=2s）
    served0 = svc.clock.time_at(fake())
    first_source = served0 + gap
    feed_sample(svc, fake, first_source)

    recovered_at = 0 if svc.status()["synced"] else None
    if recovered_at is None:
        assert svc.status()["recovery"]["eligible"] is True

    for k in range(1, 9):  # 后续每秒一个稳定样本，最多到第 8 秒
        if recovered_at is not None:
            break
        fake.advance(1.0)
        # 时源按正常秒速前进
        feed_sample(svc, fake, first_source + k)
        # 任何时刻走速都不能越界
        assert MIN_RATE - 1e-12 <= svc.clock.rate <= MAX_RATE + 1e-12
        if svc.status()["synced"]:
            recovered_at = k
            break

    assert recovered_at is not None, f"gap={gap} 未在 8s 内恢复"
    assert recovered_at <= 8
    if svc.last_recovery_seconds is not None:
        assert svc.last_recovery_seconds <= 8.0 + 1e-9


def test_first_sample_beyond_2s_not_marked_recovery_eligible():
    fake = FakeMono()
    svc = make_service(fake)
    feed_sample(svc, fake, 0.0)
    fake.advance(6.0)
    # 恢复样本差 2.5s > 2s：不满足快速恢复前提
    feed_sample(svc, fake, svc.clock.time_at(fake()) + 2.5)
    assert svc.status()["recovery"]["eligible"] is False


def test_downstream_query_does_not_renew_age():
    fake = FakeMono()
    svc = make_service(fake)
    feed_sample(svc, fake, 0.0)
    fake.advance(4.0)
    age_before = svc.status()["sample_age_seconds"]
    for _ in range(10):
        svc.handle_datagram(_client_packet())
    st = svc.status()
    assert st["sample_age_seconds"] == pytest.approx(age_before)
    assert st["downstream_queries"] == 10
    # 再推进到过期：查询没有把年龄清零，因此照常 LI=3
    fake.advance(1.1)
    assert svc.status()["li"] == 3


def test_wall_clock_adjust_does_not_renew_sample():
    """拨动独立的模拟墙钟不改变单调钟年龄。"""
    from app.clock import WallClock

    fake = FakeMono()
    svc = make_service(fake)
    wall = WallClock()
    feed_sample(svc, fake, 0.0)
    fake.advance(4.5)
    age = svc.status()["sample_age_seconds"]

    wall.adjust(-100000.0)
    wall.adjust(200000.0)
    assert svc.status()["sample_age_seconds"] == pytest.approx(age)
    fake.advance(1.0)
    assert svc.status()["li"] == 3  # 没有被“倒拨续期”


def test_manual_wall_step_moves_served_time_but_not_age():
    """拨钟显式步进授时钟 -> 触发 50ms 告警，但样本年龄不变、不续期。"""
    fake = FakeMono()
    svc = make_service(fake)
    feed_sample(svc, fake, 0.0)
    assert svc.status()["synced"] is True
    age_before = svc.status()["sample_age_seconds"]
    served_before = svc.clock.time_at(fake())

    svc.apply_wall_adjustment(1.0)  # 拨快 1s（>50ms）
    # 授时整体步进约 1s
    assert svc.clock.time_at(fake()) == pytest.approx(served_before + 1.0, abs=1e-9)
    st = svc.status()
    assert st["synced"] is False and st["li"] == 3
    assert "offset_exceeded" in st["reasons"]
    # 年龄几乎不变（同一假时刻），拨钟没有产生新样本
    assert st["sample_age_seconds"] == pytest.approx(age_before, abs=1e-9)
    assert svc.accepted_samples == 1

    # 拨回后偏差消失（样本仍在 5s 内）-> 恢复同步
    svc.apply_wall_adjustment(-1.0)
    assert svc.status()["synced"] is True


def test_reply_always_uses_current_sync_li_and_echoes_origin():
    fake = FakeMono()
    svc = make_service(fake)
    # 无样本：LI=3 但仍回包
    req, origin = _request_with_origin()
    pkt = svc.handle_datagram(req)
    assert len(pkt) == 48
    assert (pkt[0] >> 6) == 3
    # origin 时间戳（字段索引 8）必须原样回显
    import struct

    fields = struct.Struct("!BBbbII4sQQQQ").unpack(pkt)
    assert fields[8] == origin

    # 对齐样本后 LI=0
    feed_sample(svc, fake, 0.0)
    pkt2 = svc.handle_datagram(req)
    assert (pkt2[0] >> 6) == 0


def _client_packet() -> bytes:
    from app.ntp import build_request

    pkt, _ = build_request(1700000000.0)
    return pkt


def _request_with_origin():
    from app.ntp import build_request

    return build_request(1700000123.456)
