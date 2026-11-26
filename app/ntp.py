"""最小 NTP(SNTP) 报文编解码。

48 字节定长报文；时间戳为 1900 纪元的 64 位定点数（秒<<32 | 小数）。
客户端 t1 -> 时源收到记 t2 -> 时源发出记 t3 -> 客户端收到记 t4。
"""
from __future__ import annotations

import struct

NTP_EPOCH_OFFSET = 2_208_988_800  # 1900-01-01 -> 1970-01-01 的秒数
MODE_CLIENT = 3
MODE_SERVER = 4
VERSION = 4

# 闰秒指示 / 同步状态（LI, leap indicator 高两位）
LI_OK = 0        # 正常，已同步
LI_INSERT = 1
LI_DELETE = 2
LI_ALARM = 3     # 未同步（时钟告警）

# flags(1) stratum(1) poll(1) precision(1) root_delay(4) root_dispersion(4)
# ref_id(4) ref_ts(8) origin_ts(8) recv_ts(8) xmit_ts(8)
_PACKET = struct.Struct("!BBbbII4sQQQQ")
PACKET_SIZE = _PACKET.size  # 48


def to_ntp(ts_unix: float) -> int:
    """Unix 秒 -> NTP 64 位时间戳。"""
    secs = int(ts_unix) + NTP_EPOCH_OFFSET
    frac = int((ts_unix - int(ts_unix)) * (1 << 32)) & 0xFFFFFFFF
    return (secs << 32) | frac


def from_ntp(ts: int) -> float:
    """NTP 64 位时间戳 -> Unix 秒。"""
    return (ts >> 32) - NTP_EPOCH_OFFSET + (ts & 0xFFFFFFFF) / float(1 << 32)


def leap_indicator(packet0: int) -> int:
    """从报文首字节取 LI（高两位）。"""
    return (packet0 >> 6) & 0x3


def version_number(packet0: int) -> int:
    """从报文首字节取 VN（第 3-5 位）。"""
    return (packet0 >> 3) & 0x7


def build_request(t1_unix: float) -> tuple[bytes, int]:
    """构造客户端请求。

    返回 (报文字节, t1 的 NTP 整数形式)；后者用于校验回包是否匹配本次请求。
    """
    t1 = to_ntp(t1_unix)
    packet = _PACKET.pack(
        (VERSION << 3) | MODE_CLIENT,  # LI=0, VN=4, Mode=3(client)
        0, 0, 0, 0, 0,
        b"\x00" * 4,
        0,  # reference timestamp
        0,  # origin timestamp
        0,  # receive timestamp
        t1,  # transmit timestamp
    )
    return packet, t1


def parse_request_origin(data: bytes) -> int:
    """取出客户端请求里的发送时间戳（应答时作为 origin 原样带回）。"""
    if len(data) < PACKET_SIZE:
        raise ValueError("packet too short")
    return _PACKET.unpack(data[:PACKET_SIZE])[10]  # transmit timestamp


def build_response(
    origin: int,
    t2_unix: float,
    t3_unix: float,
    li: int = LI_OK,
    vn: int = VERSION,
    stratum: int = 1,
    ref_id: bytes = b"LOCL",
) -> bytes:
    """构造 NTP 服务端应答：origin 原样回显，t2=收到时刻，t3=发出时刻。

    第 4 个位置参数 li 决定首字节高两位（LI=3 表示未同步）；vn 通常回显
    客户端版本号。默认参数与旧版逐字节兼容（LI=0/VN=4/stratum=1/LOCL）。
    """
    if len(ref_id) != 4:
        ref_id = ref_id[:4].ljust(4, b"\x00")
    return _PACKET.pack(
        ((li & 0x3) << 6) | ((vn & 0x7) << 3) | MODE_SERVER,
        stratum, 6, -20,
        0, 0,
        ref_id,
        to_ntp(t2_unix),  # reference timestamp（此处复用 t2）
        origin,
        to_ntp(t2_unix),  # receive timestamp
        to_ntp(t3_unix),  # transmit timestamp
    )


def parse_response(data: bytes) -> dict:
    """解析 NTP 应答；非合法应答抛 ValueError。"""
    if len(data) < PACKET_SIZE:
        raise ValueError("packet too short")
    fields = _PACKET.unpack(data[:PACKET_SIZE])
    first = fields[0]
    mode = first & 0x07
    if mode != MODE_SERVER:
        raise ValueError(f"not a server response (mode={mode})")
    return {
        "li": (first >> 6) & 0x3,
        "vn": (first >> 3) & 0x7,
        "mode": mode,
        "stratum": fields[1],
        "origin": fields[8],
        "reference_ts": from_ntp(fields[7]),
        "t2": from_ntp(fields[9]),
        "t3": from_ntp(fields[10]),
    }


def parse_server_reply(data: bytes) -> dict:
    """解析本服务发出的应答（不强制 mode 之外的字段），供客户端/测试使用。"""
    parsed = parse_response(data)
    parsed["leap_indicator"] = parsed["li"]
    return parsed
