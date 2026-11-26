"""新增状态/控制 API 的 HTTP 层自测（ASGITransport，不触发 lifespan）。"""
import asyncio

import httpx
import pytest

from app.timeservice import TimeService


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.fixture()
def isolated_service(monkeypatch):
    from app import main

    svc = TimeService(
        upstream_host="127.0.0.1",
        upstream_port=1,
        listen_host="127.0.0.1",
        listen_port=0,
    )
    monkeypatch.setattr(main, "service", svc)
    return main


def test_status_payload_contract(isolated_service):
    async def run():
        async with _client(isolated_service.app) as c:
            r = await c.get("/status")
            assert r.status_code == 200
            d = r.json()
            # 任务要求的两个核心可查项
            assert "synced" in d and "sample_age_seconds" in d
            assert d["synced"] is False
            assert d["li"] == 3 and d["leap_indicator"] == 3
            assert d["sample_age_seconds"] is None
            assert 0.5 <= d["thresholds"]["min_rate"]
            assert d["thresholds"]["max_rate"] <= 1.5
            assert d["thresholds"]["max_age_seconds"] == 5.0
            assert d["thresholds"]["sync_tolerance_seconds"] == 0.05
            assert d["thresholds"]["recovery_sample_limit_seconds"] == 2.0
            assert d["thresholds"]["recovery_deadline_seconds"] == 8.0

    asyncio.run(run())


@pytest.mark.parametrize(
    "path",
    ["/sync", "/sync/status", "/api/status", "/api/sync", "/ntp/status",
     "/time", "/now", "/status"],
)
def test_status_path_aliases(isolated_service, path):
    async def run():
        async with _client(isolated_service.app) as c:
            r = await c.get(path)
            assert r.status_code == 200
            assert r.json()["leap_indicator"] == 3

    asyncio.run(run())


def test_health_keeps_legacy_status_ok(isolated_service):
    async def run():
        async with _client(isolated_service.app) as c:
            r = await c.get("/health")
            d = r.json()
            assert d["status"] == "ok"  # 旧测试契约不能破
            assert d["synced"] is False and d["leap_indicator"] == 3

    asyncio.run(run())


def test_samples_endpoint(isolated_service):
    async def run():
        async with _client(isolated_service.app) as c:
            r = await c.get("/samples")
            assert r.status_code == 200
            assert r.json()["samples"] == []

    asyncio.run(run())


def test_upstream_control_bad_gateway_when_control_plane_absent(
    isolated_service, monkeypatch
):
    monkeypatch.setattr(isolated_service.settings, "source_control_host", "127.0.0.1")
    monkeypatch.setattr(isolated_service.settings, "source_control_port", 1)

    async def run():
        async with _client(isolated_service.app) as c:
            r = await c.post("/upstream/control", json={"responding": False})
            assert r.status_code == 502
            r2 = await c.post("/upstream/control", json={})
            assert r2.status_code == 400

    asyncio.run(run())


def test_clock_adjust_still_works(isolated_service):
    async def run():
        async with _client(isolated_service.app) as c:
            before = (await c.get("/clock")).json()["offset_seconds"]
            r = await c.post("/clock/adjust", json={"delta_seconds": 12.5})
            assert r.status_code == 200
            assert r.json()["offset_seconds"] == pytest.approx(before + 12.5)
            await c.post("/clock/adjust", json={"delta_seconds": -12.5})

    asyncio.run(run())
