"""本地模拟 NTP 时源（被取样/被探测对象）。

环境变量：
  SERVER_OFFSET_SECONDS  时源时钟相对真实时间的初始偏移（正=快），默认 0
  SERVER_DELAY_SECONDS   收到请求后延迟多久回包（时源处理时间），默认 0.1
  SERVER_HOST            监听地址，默认 0.0.0.0
  SERVER_PORT            监听 UDP 端口，默认 123
  CONTROL_PORT           若非 0，额外启动 HTTP 控制端口（默认 0=不启动），
                         供演示时动态停答/恢复/调整偏移

运行时也可直接修改协议对象属性（测试常用）：
  proto.responding = False / True   停答 / 恢复
  proto.offset = -1.5               让时源突然落后 1.5s
  proto.delay = 0.02

HTTP 控制（CONTROL_PORT）：
  GET  /control                     查看状态
  POST /control  {"responding": false, "offset_seconds": -1.5}
  POST /stop  /pause                停止应答（丢包）
  POST /resume /start               恢复应答
  POST /offset?seconds=-1.5         调整偏移
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .ntp import build_response, parse_request_origin


class MockNtpServer(asyncio.DatagramProtocol):
    def __init__(
        self,
        offset_seconds: float = 0.0,
        delay_seconds: float = 0.1,
        *,
        responding: bool = True,
    ) -> None:
        self.offset = float(offset_seconds)
        self.delay = float(delay_seconds)
        # False 时直接丢弃所有请求（模拟上游停答），不回任何包
        self.responding = bool(responding)
        self.received_count = 0
        self.dropped_count = 0
        self.transport: asyncio.DatagramTransport | None = None

    # -- 便捷控制方法（同时提供常见命名，方便不同调用习惯） -------------
    def stop_responding(self) -> None:
        self.responding = False

    def pause(self) -> None:
        self.responding = False

    def resume_responding(self) -> None:
        self.responding = True

    def resume(self) -> None:
        self.responding = True

    def start(self) -> None:
        self.responding = True

    def set_offset(self, offset_seconds: float) -> None:
        self.offset = float(offset_seconds)

    def set_delay(self, delay_seconds: float) -> None:
        self.delay = float(delay_seconds)

    def control_state(self) -> dict:
        return {
            "responding": self.responding,
            "enabled": self.responding,
            "offset_seconds": self.offset,
            "delay_seconds": self.delay,
            "received_count": self.received_count,
            "dropped_count": self.dropped_count,
        }

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self.received_count += 1
        if not self.responding:
            self.dropped_count += 1
            return  # 上游停答：静默丢包
        try:
            origin = parse_request_origin(data)
        except ValueError:
            return
        t2 = time.time() + self.offset  # 时源本地钟：收到时刻
        asyncio.get_running_loop().create_task(self._reply(addr, origin, t2))

    async def _reply(self, addr, origin: int, t2: float) -> None:
        await asyncio.sleep(self.delay)  # 模拟时源处理耗时（回包快慢）
        if not self.responding:
            # 延迟期间被停答：不再发出
            self.dropped_count += 1
            return
        t3 = time.time() + self.offset  # 时源本地钟：发出时刻
        assert self.transport is not None
        self.transport.sendto(build_response(origin, t2, t3), addr)


def start_control_http(server: MockNtpServer, port: int, host: str = "0.0.0.0"):
    """在守护线程里启动一个 stdlib HTTP 控制面，返回 HTTPServer。"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 静默默认访问日志
            pass

        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/") or "/control"
            if path in ("/control", "/status", "/"):
                self._send_json(200, server.control_state())
            else:
                self._send_json(404, {"error": f"unknown path {self.path}"})

        def do_POST(self):  # noqa: N802
            path = self.path.split("?", 1)[0].rstrip("/")
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else {}
                if not isinstance(body, dict):
                    body = {}
            except Exception as exc:
                self._send_json(400, {"error": f"bad json: {exc}"})
                return

            try:
                if path in ("/stop", "/pause", "/disable"):
                    server.stop_responding()
                elif path in ("/resume", "/start", "/enable"):
                    server.resume_responding()
                elif path in ("/offset", "/offset/"):
                    if "seconds" in body:
                        server.set_offset(float(body["seconds"]))
                    else:
                        from urllib.parse import parse_qs

                        q = parse_qs(query)
                        server.set_offset(float(q.get("seconds", ["nan"])[0]))
                elif path in ("/delay",):
                    if "seconds" in body:
                        server.set_delay(float(body["seconds"]))
                elif path in ("/control", "/"):
                    if "responding" in body:
                        server.responding = bool(body["responding"])
                    elif "enabled" in body:
                        server.responding = bool(body["enabled"])
                    if "offset_seconds" in body:
                        server.set_offset(float(body["offset_seconds"]))
                    if "offset" in body:
                        server.set_offset(float(body["offset"]))
                    if "delay_seconds" in body:
                        server.set_delay(float(body["delay_seconds"]))
                else:
                    self._send_json(404, {"error": f"unknown path {self.path}"})
                    return
            except (TypeError, ValueError) as exc:
                self._send_json(400, {"error": f"bad parameter: {exc}"})
                return

            self._send_json(200, server.control_state())

    httpd = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(
        target=httpd.serve_forever, name="mock-control-http", daemon=True
    )
    thread.start()
    return httpd


async def _main() -> None:
    host = os.environ.get("SERVER_HOST", "0.0.0.0")
    port = int(os.environ.get("SERVER_PORT", "123"))
    offset = float(os.environ.get("SERVER_OFFSET_SECONDS", "0"))
    delay = float(os.environ.get("SERVER_DELAY_SECONDS", "0.1"))
    control_port = int(os.environ.get("CONTROL_PORT", "0") or "0")

    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: MockNtpServer(offset, delay), local_addr=(host, port)
    )
    actual_port = transport.get_extra_info("sockname")[1]

    if control_port:
        start_control_http(protocol, control_port)

    print(
        f"mock NTP server on {host}:{actual_port} "
        f"offset={offset:+}s delay={delay}s "
        f"control_port={control_port or 'off'}",
        flush=True,
    )
    await asyncio.Event().wait()  # 常驻


if __name__ == "__main__":
    asyncio.run(_main())
