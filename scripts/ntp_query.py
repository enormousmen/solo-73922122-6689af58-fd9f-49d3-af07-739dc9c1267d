#!/usr/bin/env python3
"""最小 NTP 客户端：向授时服务发一次 48 字节 SNTP 请求并解析应答。

只依赖标准库，供 demo.sh / 人工核对使用：

    python3 scripts/ntp_query.py 127.0.0.1 123
    python3 scripts/ntp_query.py 127.0.0.1 12323 --json

退出码：收到合法 server 应答 0；超时/非法应答 2。
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from pathlib import Path

# 允许直接 `python3 scripts/ntp_query.py` 运行时找到 app 包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.ntp import (  # noqa: E402
    build_request,
    from_ntp,
    parse_response,
)


def query(host: str, port: int, timeout: float = 2.0) -> dict:
    t1 = time.time()
    packet, origin = build_request(t1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, (host, port))
        data, addr = sock.recvfrom(2048)
        t4 = time.time()

    resp = parse_response(data)
    matched = resp["origin"] == origin
    # 标准 offset/rtt（用真实本机墙钟；本脚本只做观测）
    offset = ((resp["t2"] - t1) + (resp["t3"] - t4)) / 2.0
    rtt = (t4 - t1) - (resp["t3"] - resp["t2"])
    li_text = {0: "none(synced)", 1: "insert-leap", 2: "delete-leap",
               3: "alarm(unsynchronized)"}.get(resp["li"], "?")
    return {
        "server": f"{host}:{port}",
        "source_addr": f"{addr[0]}:{addr[1]}",
        "leap_indicator": resp["li"],
        "li_text": li_text,
        "version": resp["vn"],
        "mode": resp["mode"],
        "stratum": resp["stratum"],
        "origin_matched": matched,
        "server_receive_time": resp["t2"],
        "server_transmit_time": resp["t3"],
        "offset_seconds": round(offset, 6),
        "rtt_seconds": round(max(rtt, 0.0), 6),
        "client_time": t4,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Query an NTP server once.")
    ap.add_argument("host", nargs="?", default="127.0.0.1")
    ap.add_argument("port", nargs="?", type=int, default=123)
    ap.add_argument("--timeout", type=float, default=2.0)
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()

    try:
        result = query(args.host, args.port, args.timeout)
    except (socket.timeout, TimeoutError):
        print(f"NTP query timeout after {args.timeout}s", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"NTP query error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Bad NTP reply: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"NTP reply from {result['source_addr']}")
        print(f"  LI={result['leap_indicator']} ({result['li_text']})  "
              f"VN={result['version']} mode={result['mode']} "
              f"stratum={result['stratum']}")
        print(f"  origin matched      : {result['origin_matched']}")
        print(f"  server t2/t3 (unix) : {result['server_receive_time']:.6f} / "
              f"{result['server_transmit_time']:.6f}")
        print(f"  offset(source-local): {result['offset_seconds']:+.6f} s")
        print(f"  rtt                 : {result['rtt_seconds']*1000:.3f} ms")
    # LI=3 不算请求失败：服务器仍回了包，由调用方解读
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
