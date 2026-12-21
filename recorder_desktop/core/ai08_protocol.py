"""Ai08（新领用录音卡 / XinWu 协议）纯协议层：帧、命令、字段解码、TCP 传输。

依据：`1_Recorder_Card_Communication_Protocol_EN_V1.0.md`（协议 V1.0）及交付包内
设备日志 `evidence/ai08-protocol-20261026-165121.txt`。与 QS668 的差异：

    方向       App→设备 CA AC CMD LEN PAYLOAD    设备→App AC CA CMD LEN PAYLOAD
    帧头       4B（2B 帧头 + 1B CMD + 1B LEN），总长 4+LEN
    校验       无通用 CRC，也无包序号
    字节序     目录大小/时长为大端（BE32）；BLE 文件偏移也是 BE32
    GATT       主服务 D0D0，写 D0D1，通知 D0D2（音频）/D0D3（控制）/D0D4（文件）

本模块不依赖 bleak / Qt，便于单测。所有"源码依据、未实测"的字段都在
docstring 里显式标注，避免把推断当成已验证结论。
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass, field

# ============================================================ 方向与长度
APP_HEADER = b"\xca\xac"  # App → 设备
DEV_HEADER = b"\xac\xca"  # 设备 → App
FRAME_OVERHEAD = 4
MAX_PAYLOAD = 255  # LEN 只有 1 字节
DIR_ENTRY_LEN = 24  # 目录条目定长
DIR_END_MARKER = 2  # 目录结束：AC CA 02 01 02
NAME_LEN = 14  # yyyyMMddHHmmss
TCP_FILE_NAME_LEN = 14  # TCP 文件请求：仅文件名，无 offset

# ============================================================ 命令表（十六进制）
CMD_GET_DEVICE_INFO = 0x01  # 空；应答 52B 载荷（本模块解析出已确认字段）
CMD_GET_DIRECTORY = 0x02  # 空；N×24B 条目 + 结束帧
CMD_SET_TIME = 0x03  # 6B：year-2000, month, day, hour, minute, second
CMD_START_RECORD = 0x04  # 空
CMD_STOP_RECORD = 0x05  # 空
CMD_PAUSE_RECORD = 0x06  # 空
CMD_RESUME_RECORD = 0x07  # 空
CMD_GET_BLE_FILE = 0x08  # 14B ASCII 文件名 + BE32 offset（BLE 路径）
CMD_STOP_BLE_FILE = 0x09  # 空
CMD_DELETE_FILE = 0x0A  # 文件名原始字节（源码；未在设备上执行）
CMD_FORMAT = 0x0B  # 空（源码；破坏性操作，本应用不提供）
CMD_FACTORY_RESET = 0x0C  # 空（源码；破坏性操作，本应用不提供）
CMD_GET_RECORD_STATE = 0x0D  # 空；空闲应答 AC CA 0D 01 01
CMD_RECORD_SPLIT = 0x0E  # 1B 枚举（枚举待固件核对）
CMD_NOISE_REDUCTION = 0x0F  # 1B 级别（范围待固件核对）
CMD_SET_PHONE_TYPE = 0x10  # 1B；Android 原 App 发 00
CMD_USB_SWITCH = 0x15  # 1B：01 开 / 00 关
CMD_DEVICE_STATUS = 0x44  # 设备主动推送（异步，会插在命令应答之前）
CMD_TRANSFER_INDEX = 0x45  # TCP：BE32 当前序号 + BE32 总数（BLE 侧亦有同名通知）
CMD_GET_IDENTITY = 0x52  # 空；应答 18B：厂商 2B + MAC 6B + 序列号 ASCII 10B
CMD_WIFI_SWITCH = 0xF3  # 1B：01 开 / 00 关；应答载荷为 UTF-8 "SSID,密码"
CMD_OTA_BEGIN = 0x61  # APK 内常量，未实现（本应用不提供 OTA）
CMD_OTA_DATA = 0x62
CMD_OTA_END = 0x63

# 录音状态：源码把 00/01 映射到「录音中 / 空闲」，02 保留为暂停；
# 设备日志只直接确认了空闲应答 01，其余取值仍需抓包核对。
REC_STATE_RECORDING = 0
REC_STATE_IDLE = 1
REC_STATE_PAUSED = 2

STATE_LABEL_KEY = {
    REC_STATE_RECORDING: "ai08_state_recording",
    REC_STATE_IDLE: "ai08_state_idle",
    REC_STATE_PAUSED: "ai08_state_paused",
}

# TCP 端点默认值（来自原 App 的 XinWu 实现，未在真机 Wi-Fi 日志确认）
DEFAULT_TCP_HOST = "192.168.10.1"
DEFAULT_TCP_PORT = 22000
TCP_START_LONG = 5  # AC CA 08 05 00 11 11 11 11（11 11 11 11 是常量，不是长度）
TCP_START_SHORT = 1
TCP_STATE_OK = 0
TCP_STATE_REJECTED = 1
TCP_STATE_END = 2
TCP_CONTROL_MAX_LEN = 64  # 控制帧 LEN 合理上限，超出视为边界错乱


# ============================================================ 帧构造
def build_frame(cmd: int, payload: bytes = b"") -> bytes:
    """App→设备帧：CA AC CMD LEN PAYLOAD[LEN]。"""
    if not 0 <= cmd <= 0xFF:
        raise ValueError(f"CMD 超出 1 字节范围：{cmd}")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"载荷 {len(payload)}B 超过 LEN 上限 {MAX_PAYLOAD}B")
    return APP_HEADER + bytes([cmd, len(payload)]) + bytes(payload)


def build_reply(cmd: int, payload: bytes = b"") -> bytes:
    """设备→App 帧：AC CA CMD LEN PAYLOAD[LEN]。

    只用于测试桩与离线抓包构造；应用本身从不发送此方向的帧，
    但把方向写反（用 build_frame 造应答）是很容易犯的错，因此显式提供。
    """
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"载荷 {len(payload)}B 超过 LEN 上限 {MAX_PAYLOAD}B")
    return DEV_HEADER + bytes([cmd, len(payload)]) + bytes(payload)


def build_time_payload(year: int, month: int, day: int,
                       hour: int, minute: int, second: int) -> bytes:
    """03 校时载荷：year-2000 起算的二进制日历，不是 Unix 时间戳、也不是 BCD。"""
    offset = year - 2000
    if not 0 <= offset <= 255:
        raise ValueError(f"年份 {year} 超出线格式范围（2000~2255）")
    for name, value, hi in (("月", month, 12), ("日", day, 31), ("时", hour, 23),
                            ("分", minute, 59), ("秒", second, 59)):
        if not 0 <= value <= hi:
            raise ValueError(f"{name} 取值非法：{value}")
    return bytes([offset, month, day, hour, minute, second])


def build_ble_file_request(name: str, offset: int = 0) -> bytes:
    """08 BLE 文件请求：14B ASCII 文件名 + BE32 offset（共 18B）。"""
    raw = ascii_name(name)
    if not 0 <= offset <= 0xFFFFFFFF:
        raise ValueError(f"offset 超出 uint32：{offset}")
    return build_frame(CMD_GET_BLE_FILE, raw + struct.pack(">I", offset))


def build_tcp_file_request(name: str) -> bytes:
    """TCP 文件请求：CA AC 08 0E + 14B 文件名（无 offset、无扩展名、无路径）。"""
    return build_frame(CMD_GET_BLE_FILE, ascii_name(name))


def build_transfer_index(current: int, total: int) -> bytes:
    """TCP 传输序号：CA AC 45 08 + CURRENT_BE32 + TOTAL_BE32。"""
    if not 1 <= current <= total <= 0xFFFFFFFF:
        raise ValueError(f"传输序号非法：{current}/{total}")
    return build_frame(CMD_TRANSFER_INDEX, struct.pack(">II", current, total))


def ascii_name(name: str) -> bytes:
    """文件名必须是 14 位数字原始 ASCII；顺手剥离设备上可能出现的扩展名。"""
    cleaned = name.strip()
    for ext in (".aac", ".opus", ".wav", ".mp3"):
        if cleaned.lower().endswith(ext):
            cleaned = cleaned[: -len(ext)]
            break
    if len(cleaned) != NAME_LEN or not cleaned.isdigit():
        raise ValueError(f"文件名须为 {NAME_LEN} 位数字：{name!r}")
    return cleaned.encode("ascii")


# ============================================================ 帧解析
@dataclass(frozen=True)
class Frame:
    """一条完整的 AC CA 控制帧。"""

    cmd: int
    payload: bytes = b""

    @property
    def is_empty(self) -> bool:
        return not self.payload

    def hex(self) -> str:
        return (DEV_HEADER + bytes([self.cmd, len(self.payload)])
                + self.payload).hex(" ").upper()


class FrameParser:
    """BLE 通知用的流式控制帧解析器（一个通知恰好一帧，但按流处理更稳）。

    与 QS668 的 FrameParser 不同：没有 CRC，只能靠 LEN 自洽性判断边界。
    LEN 异常（>255 不可能出现）或帧头错位时逐字节重同步。
    """

    def __init__(self, name: str = "Ai08") -> None:
        self.name = name
        self._buf = bytearray()
        self.resyncs = 0

    def feed(self, chunk: bytes) -> Iterator[Frame]:
        self._buf.extend(chunk)
        while True:
            frame = self._try_parse_one()
            if frame is None:
                return
            yield frame

    def _try_parse_one(self) -> Frame | None:
        buf = self._buf
        while len(buf) >= 2 and bytes(buf[:2]) != DEV_HEADER:
            del buf[0]
            self.resyncs += 1
        if len(buf) < 1:
            return None
        if len(buf) < FRAME_OVERHEAD:
            return None
        length = buf[3]
        if len(buf) < FRAME_OVERHEAD + length:
            return None
        cmd = buf[2]
        payload = bytes(buf[FRAME_OVERHEAD: FRAME_OVERHEAD + length])
        del buf[: FRAME_OVERHEAD + length]
        return Frame(cmd=cmd, payload=payload)

    def reset(self) -> None:
        self._buf.clear()


def parse_frame(raw: bytes) -> Frame:
    """解析一条内存中的完整帧，尾部多余字节报错（便于定位边界问题）。"""
    if len(raw) < FRAME_OVERHEAD or raw[:2] != DEV_HEADER:
        raise ValueError(f"不是 AC CA 控制帧：{raw[:8].hex(' ')}")
    length = raw[3]
    if len(raw) != FRAME_OVERHEAD + length:
        raise ValueError(
            f"帧长不符：声明 {FRAME_OVERHEAD + length}B，实得 {len(raw)}B")
    return Frame(cmd=raw[2], payload=raw[FRAME_OVERHEAD:])


def looks_like_frame(raw: bytes) -> bool:
    """不抛异常的预检：帧头正确且长度自洽。"""
    return (len(raw) >= FRAME_OVERHEAD and raw[:2] == DEV_HEADER
            and len(raw) == FRAME_OVERHEAD + raw[3])


# ============================================================ 目录条目
@dataclass
class Ai08Entry:
    """目录条目（24B，按 2026-10-26 设备日志确认的布局）。"""

    name: str  # 14 位 yyyyMMddHHmmss
    size: int  # 文件字节数，BE32（下载时以此为准，不用 11 11 11 11 常量）
    seconds: int  # 时长，日志按秒使用
    type: int = 1  # 实测 01
    marker: int = 0  # 首字节，实测 00；00 也是有效条目，不能过滤
    raw: bytes = field(default=b"", repr=False)

    @property
    def filename(self) -> str:
        """落盘文件名：设备实际存储为 AAC 流，协议只给 14 位数字基名。"""
        return f"{self.name}.aac"

    @property
    def display_name(self) -> str:
        """界面展示：20261026164827 → 2026-10-26 16:48:27。"""
        n = self.name
        if len(n) == 14 and n.isdigit():
            return (f"{n[0:4]}-{n[4:6]}-{n[6:8]} "
                    f"{n[8:10]}:{n[10:12]}:{n[12:14]}")
        return n


def decode_directory_payload(payload: bytes) -> list[Ai08Entry]:
    """解析一条 02 帧载荷：24B 条目 → 1 条；单字节 02 → 结束（返回空表）。

    单帧允许多条 24B 条目（真机固件通常会拆成一帧一条）。
    """
    if payload == bytes([DIR_END_MARKER]):
        return []
    if not payload:
        return []
    if len(payload) % DIR_ENTRY_LEN != 0:
        raise ValueError(f"目录条目载荷长度异常：{len(payload)}B")
    entries: list[Ai08Entry] = []
    for off in range(0, len(payload), DIR_ENTRY_LEN):
        entries.append(_decode_entry(payload[off: off + DIR_ENTRY_LEN]))
    return entries


def _decode_entry(raw: bytes) -> Ai08Entry:
    name = raw[1:15].decode("ascii", errors="replace")
    size, seconds = struct.unpack_from(">II", raw, 15)
    return Ai08Entry(name=name, size=size, seconds=seconds, type=raw[23],
                     marker=raw[0], raw=bytes(raw))


def is_directory_end(payload: bytes) -> bool:
    return payload == bytes([DIR_END_MARKER])


# ============================================================ 身份 / 设备信息
@dataclass
class Ai08Identity:
    """52 应答：厂商 2B + MAC 6B + 序列号 ASCII 10B（实测 18B）。"""

    vendor: bytes
    mac: str
    serial: str

    @property
    def mac_display(self) -> str:
        return self.mac

    @property
    def serial_display(self) -> str:
        # 日志里序列号为 "MRHW000761" + 尾部填充；去掉不可见填充即可
        return self.serial.strip().strip("\x00").strip()


def decode_identity(payload: bytes) -> Ai08Identity:
    if len(payload) < 8:
        raise ValueError(f"身份载荷过短：{len(payload)}B")
    vendor = payload[0:2]
    mac_raw = payload[2:8]
    serial = payload[8:18].decode("ascii", errors="replace")
    mac = ":".join(f"{b:02X}" for b in mac_raw)
    return Ai08Identity(vendor=vendor, mac=mac, serial=serial)


@dataclass
class Ai08DeviceInfo:
    """01 应答（52B）能确认的字段。

    设备日志 2026-10-26 的载荷前 16B：
        77 FC 00 00 | 77 FB 40 00 | 64 | 00 | 01 | 00 07 00 01 01 …
    协议明确说的是「原 App 解析存储、电量、固件版本、设备模式等字段」，但
    没有给出字段偏移，交付的 SDK 也刻意把整段载荷原样交给宿主。可确认的
    只有：第 8 字节 0x64 = 100，与满电设备一致。

    ⚠️ 0x77FC / 0x77FB4000 曾被怀疑是「已用 / 剩余」容量，但取证发现该机
    目录总占用 145772+26321 = 172093 B，与 0x77FC(=64631) 或 0x2A03D 都对
    不上（且 0x77FC 恰好是 0x77FB4000 的高 16 位），**不能按容量展示**。
    因此这里只暴露原始字段与已确认字段，`fields_verified` 标明可信度。
    """

    battery: int
    mode: int
    raw: bytes = field(default=b"", repr=False)
    raw_u32: tuple[int, int, int, int] = (0, 0, 0, 0)  # 前 16B 按 4 个 BE32 读出
    fields_verified: bool = False

    @property
    def capacity_known(self) -> bool:
        return False  # 固件未提供可确认的容量字段


def decode_device_info(payload: bytes) -> Ai08DeviceInfo:
    if len(payload) < 16:
        raise ValueError(f"设备信息载荷过短：{len(payload)}B")
    words = struct.unpack_from(">IIII", payload, 0)
    return Ai08DeviceInfo(battery=payload[8], mode=payload[9],
                          raw=bytes(payload), raw_u32=words,
                          fields_verified=True)


def decode_record_state(payload: bytes) -> int:
    """0D 应答：1B 状态（00 录音中 / 01 空闲 / 02 暂停）。"""
    if not payload:
        raise ValueError("录音状态载荷为空")
    return payload[0]


# ============================================================ 热点凭据
def decode_wifi_credentials(payload: bytes) -> tuple[str, str]:
    """F3 应答：UTF-8 "SSID,密码"。密码可能为空，SSID 不可为空。"""
    text = payload.decode("utf-8", errors="replace").replace("\x00", "")
    ssid, sep, password = text.partition(",")
    if not sep or not ssid:
        raise ValueError(f"热点配置格式异常（应为 SSID,密码）：{text!r}")
    return ssid, password


# ============================================================ 控制帧（TCP 复用）
def peek_frame_length(header: bytes) -> int:
    """读取 TCP 控制帧的 LEN 字节；调用方须先读到 4B 帧头。

    TCP 通道上两个方向共享一条流：录音卡的控制应答用 AC CA 开头，
    但 45 序号帧的**回显**可能原样是 CA AC（见协议 7.3 示例），
    所以两种头都接受，避免把合法控制帧当越界数据。
    """
    if len(header) < FRAME_OVERHEAD or header[:2] not in (DEV_HEADER, APP_HEADER):
        raise ValueError(f"TCP 控制边界不匹配：{header[:8].hex(' ')}")
    length = header[3]
    if length > TCP_CONTROL_MAX_LEN:
        raise ValueError(f"TCP 控制响应长度异常：{length}")
    return length
