"""下游 NTP UDP 服务端的公共入口。

核心状态机在 :class:`app.timeservice.TimeService`；本模块只暴露
UDP 传输装配函数与协议类别名，并支持独立进程运行（不启动 HTTP API）：

    python -m app.ntp_server                 # 用环境变量配置
    NTP_LISTEN_PORT=12323 \\
    NTP_UPSTREAM_PORT=12300 python -m app.ntp_server
"""
from __future__ import annotations

import asyncio
import os

from .settings import Settings
from .timeservice import TimeService, _ServerSideProtocol

#: 公共名称
NtpServerProtocol = _ServerSideProtocol


async def start_ntp_server(
    service: TimeService, host: str | None = None, port: int | None = None
):
    """只启动下游 UDP 监听（取样器需另行 ``service.start()``）。"""
    loop = asyncio.get_running_loop()
    host = host or service.listen_host
    port = service.listen_port if port is None else port
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: NtpServerProtocol(service), local_addr=(host, port)
    )
    return transport, protocol


async def _main() -> None:
    settings = Settings()
    # 独立运行时允许 NTP_PORT 直接指定监听口
    if os.environ.get("NTP_PORT") and not os.environ.get("NTP_LISTEN_PORT"):
        settings.ntp_listen_port = int(os.environ["NTP_PORT"])
    service = TimeService(settings=settings)
    await service.start()
    print(
        f"NTP time server on udp/{service.bound_listen_port or service.listen_port} "
        f"(bound={service.bound_listen_port is not None}); "
        f"upstream {service.upstream_host}:{service.upstream_port}, "
        f"error={service.listen_error}",
        flush=True,
    )
    try:
        await asyncio.Event().wait()
    finally:
        await service.stop()


if __name__ == "__main__":
    asyncio.run(_main())
