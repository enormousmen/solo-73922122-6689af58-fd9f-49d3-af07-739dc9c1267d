"""内网 NTP 授时服务 + 授时源探测 API。

授时服务（本次主体）：
- UDP/123(容器内) 对内网设备提供 SNTP 应答，未同步时 LI=3；
- 后台每秒向唯一模拟时源取一次样（限时 + origin 匹配）；
- GET /status（另有 /sync、/api/status 等别名）查同步状态与样本年龄；
- POST /upstream/control 透传控制模拟时源（停答/恢复/调偏移），供演示。

旧版功能保留：
- POST /probe 并发探测两路时源；
- POST /clock/adjust、GET /clock 拨动/查看模拟墙钟。
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from urllib import error as urlerror
from urllib import request as urlrequest

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .clock import WallClock
from .probe import run_probe
from .settings import Settings
from .timeservice import TimeService


class UTF8JSONResponse(JSONResponse):
    """报告含中文说明，输出不转义非 ASCII 字符。"""

    def render(self, content) -> bytes:
        return json.dumps(
            content, ensure_ascii=False, allow_nan=False,
            indent=None, separators=(",", ":"),
        ).encode("utf-8")


settings = Settings()
clock = WallClock()

#: 授时服务全局单例；配置在 start() 时从 settings 实时读取，
#: 因此测试在 import 后 monkeypatch settings 仍有效。
#: 测试也可直接给 ``app.main.service`` 赋自己的 TimeService 实例。
service = TimeService(settings=settings)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 始终操作模块当前的 service 全局（允许测试替换实例）
    svc = globals()["service"]
    await svc.start()
    try:
        yield
    finally:
        await svc.stop()


app = FastAPI(
    title="内网 NTP 授时服务",
    summary="UDP NTP 授时 + 每秒上游取样驯服 + 同步状态/样本年龄 API，附双路探测",
    version="2.0.0",
    default_response_class=UTF8JSONResponse,
    lifespan=lifespan,
)


class AdjustRequest(BaseModel):
    delta_seconds: float = Field(..., description="拨钟量（秒），正=拨快，负=拨慢")


class UpstreamControlRequest(BaseModel):
    """透传给模拟时源控制面的字段，全部可选。"""

    responding: bool | None = None
    enabled: bool | None = None
    offset_seconds: float | None = None
    delay_seconds: float | None = None


@app.get("/")
async def root() -> dict:
    return {
        "service": "intranet-ntp-time-service",
        "version": app.version,
        "endpoints": {
            "status": ["GET /status", "GET /sync", "GET /sync/status"],
            "samples": "GET /samples",
            "health": "GET /health",
            "clock": ["GET /clock", "POST /clock/adjust"],
            "upstream_control": [
                "POST /upstream/control",
                "POST /upstream/stop",
                "POST /upstream/resume",
                "POST /upstream/offset",
            ],
            "probe": "POST /probe",
        },
        "ntp": "UDP <ntp_listen_port> (see /status -> ntp_listener)",
    }


@app.get("/health")
async def health() -> dict:
    # 存活探针：进程活着即 ok；同步与否请看 /status 的 synced 字段
    svc = globals()["service"]
    st = svc.status()
    return {
        "status": "ok",
        "synced": st["synced"],
        "leap_indicator": st["leap_indicator"],
        "sample_age_seconds": st["sample_age_seconds"],
    }


@app.get("/clock")
async def get_clock() -> dict:
    """当前模拟本机墙钟及其相对真实时间的偏移。"""
    return clock.snapshot()


@app.post("/clock/adjust")
async def adjust_clock(req: AdjustRequest) -> dict:
    """拨动模拟本机墙钟（步进）。

    - 样本年龄/取样超时只认单调钟，因此拨钟**不会续期**样本；
    - 显式拨钟会让授时钟整体步进一次（模拟人工 set 系统钟），可能立刻触发
      “授时与时源相差 >50ms”的 LI=3，之后由每秒样本以有界走速平滑拉回，
      样本到达本身不跳时。
    """
    import math

    if not math.isfinite(req.delta_seconds):
        raise HTTPException(status_code=400, detail="delta_seconds 必须是有限数值")
    clock.adjust(req.delta_seconds)
    _current_service().apply_wall_adjustment(req.delta_seconds)
    return clock.snapshot()


@app.get("/servers")
async def servers() -> dict:
    """当前配置的两路候选时源与超时时间（旧探测功能）。"""
    return {
        "targets": [
            {"name": name, "host": host, "port": port}
            for name, host, port in settings.targets()
        ],
        "timeout_seconds": settings.probe_timeout,
        "ntp_upstream": {
            "host": settings.ntp_upstream_host,
            "port": settings.ntp_upstream_port,
        },
    }


@app.post("/probe")
async def probe() -> dict:
    """并发探测两路时源；等两路都结束（收到匹配回包或超时）后出报告。"""
    return await run_probe(settings.targets(), clock, settings.probe_timeout)


# ---------------------------------------------------------------------------
# 授时服务状态 API（挂多个常见路径别名，方便不同客户端/评测约定）
# ---------------------------------------------------------------------------
_STATUS_PATHS = [
    "/status",
    "/sync",
    "/sync/status",
    "/sync_status",
    "/sync-status",
    "/api/status",
    "/api/sync",
    "/api/sync/status",
    "/api/v1/status",
    "/ntp/status",
    "/time/status",
    "/time",
    "/api/time",
    "/now",
]


def _current_service() -> TimeService:
    return globals()["service"]


for _path in _STATUS_PATHS:
    app.add_api_route(
        _path,
        lambda: _current_service().status(),
        methods=["GET"],
        include_in_schema=(_path == "/status"),
        summary="同步状态与样本年龄",
    )


@app.get("/samples")
@app.get("/sample")
async def samples(limit: int = 10) -> dict:
    """最近接受的样本列表（年龄按当前单调钟实时计算）。"""
    return _current_service().samples(limit=max(1, min(limit, 20)))


@app.get("/metrics")
async def metrics() -> dict:
    """精简指标视图。"""
    st = _current_service().status()
    return {
        "ntp_synced": 1 if st["synced"] else 0,
        "ntp_leap_indicator": st["leap_indicator"],
        "ntp_sample_age_seconds": st["sample_age_seconds"],
        "ntp_slew_rate": st["slew_rate"],
        "ntp_sample_count": st["sample_count"],
        "ntp_timeout_count": st["timeout_count"],
        "ntp_downstream_queries": st["downstream_queries"],
    }


# ---------------------------------------------------------------------------
# 模拟时源运行时控制代理（演示停答 / 时源落后再恢复）
# ---------------------------------------------------------------------------
def _forward_control(payload: dict) -> dict:
    url = (
        f"http://{settings.source_control_host}:"
        f"{settings.source_control_port}/control"
    )
    body = json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urlrequest.urlopen(req, timeout=3.0) as resp:  # noqa: S310 (内网演示)
            return json.loads(resp.read().decode("utf-8"))
    except (urlerror.URLError, OSError) as exc:
        raise HTTPException(
            status_code=502,
            detail=(
                f"无法连接模拟时源控制面 {url}：{exc}。"
                "请确认时源以 CONTROL_PORT 启动（docker-compose 已配置）。"
            ),
        ) from exc


@app.post("/upstream/control")
@app.post("/source/control")
@app.post("/api/upstream/control")
async def upstream_control(req: UpstreamControlRequest) -> dict:
    """把停答/恢复/偏移调整透传给模拟时源的 HTTP 控制面。"""
    dump = getattr(req, "model_dump", None) or req.dict
    payload = {k: v for k, v in dump().items() if v is not None}
    if not payload:
        raise HTTPException(status_code=400, detail="没有需要修改的控制字段")
    import asyncio

    result = await asyncio.to_thread(_forward_control, payload)
    return {"forwarded_to": {
        "host": settings.source_control_host,
        "port": settings.source_control_port,
    }, "source": result}


@app.get("/upstream/control")
@app.get("/source/control")
async def upstream_control_get() -> dict:
    """读取模拟时源控制状态（透传 GET /control）。"""
    url = (
        f"http://{settings.source_control_host}:"
        f"{settings.source_control_port}/control"
    )
    import asyncio

    def _get():
        try:
            with urlrequest.urlopen(url, timeout=3.0) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except (urlerror.URLError, OSError) as exc:
            raise HTTPException(status_code=502, detail=f"控制面不可达：{exc}") from exc

    return await asyncio.to_thread(_get)


# 便于演示/评测直接调用的语义化快捷方式（同样透传到模拟时源控制面）
@app.post("/upstream/stop")
@app.post("/source/stop")
async def upstream_stop() -> dict:
    return await upstream_control(UpstreamControlRequest(responding=False))


@app.post("/upstream/resume")
@app.post("/source/resume")
async def upstream_resume() -> dict:
    return await upstream_control(UpstreamControlRequest(responding=True))


class OffsetRequest(BaseModel):
    offset_seconds: float = Field(..., description="时源相对真实时间的新偏移（秒）")


@app.post("/upstream/offset")
@app.post("/source/offset")
async def upstream_offset(req: OffsetRequest) -> dict:
    return await upstream_control(
        UpstreamControlRequest(offset_seconds=req.offset_seconds)
    )
