"""Ai08 录音卡 Wi-Fi 热点 TCP 快传（协议第 7 节）。

角色：录音卡开热点，电脑 / 手机连入后作为 TCP 客户端。默认端点
192.168.10.1:22000，SSID 与密码必须从 BLE 的 F3 应答在运行时取得。

与 BLE 路径的本质区别：TCP 是字节流，没有消息边界——
    1) 先按「4B 帧头 + LEN」严格读取控制帧，跳过 0x45 传输序号应答；
    2) 读到 08 开始应答（短格式 1B / 长格式 5B）后，**严格收满目录里的
       文件字节数**，再单独读取结束帧 08 01 02；
    3) 不要在缓冲里搜索结束标记——音频内部可能出现相同字节；
    4) 任何不一致都保留 .part 并报错，不静默改名成功。

Windows 侧没有 Android 的 Network.SocketFactory，热点通常直接是默认路由，
因此这里用普通 socket；若系统同时走有线网，可用 `bind_address` 指定本机
在此网段的地址（例如 192.168.10.2）强制走录音卡网卡。
"""

from __future__ import annotations

import logging
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import ai08_protocol as A

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 8.0
IO_TIMEOUT = 15.0
READ_CHUNK = 32768
MAX_CONTROL_FRAMES = 16  # 开始应答前的控制帧上限（防死循环）
INTER_FILE_DELAY = 0.15  # 序号帧与文件请求之间的间隔，与原 App 一致


class WifiTransferError(Exception):
    """下载失败；`partial` 非空表示已保留 .part 文件。"""

    def __init__(self, message: str, partial: Optional[Path] = None) -> None:
        super().__init__(message)
        self.partial = partial


@dataclass
class WifiConfig:
    host: str = A.DEFAULT_TCP_HOST
    port: int = A.DEFAULT_TCP_PORT
    bind_address: str = ""
    connect_timeout: float = CONNECT_TIMEOUT
    io_timeout: float = IO_TIMEOUT

    def validate(self) -> None:
        if not self.host.strip():
            raise ValueError("TCP 主机不能为空")
        if not 1 <= int(self.port) <= 65535:
            raise ValueError(f"TCP 端口非法：{self.port}")


@dataclass
class WifiDownloadResult:
    entry: A.Ai08Entry
    path: Path
    size: int
    elapsed: float


def _read_exactly(sock: socket.socket, count: int) -> bytes:
    """TCP 流只能保证「至少」读到一个字节，凑够 count 才算一个控制帧。"""
    chunks = bytearray()
    while len(chunks) < count:
        data = sock.recv(count - len(chunks))
        if not data:
            raise WifiTransferError(
                f"录音卡提前关闭连接，控制响应不完整（{len(chunks)}/{count}B）")
        chunks.extend(data)
    return bytes(chunks)


def _read_control(sock: socket.socket) -> A.Frame:
    header = _read_exactly(sock, A.FRAME_OVERHEAD)
    try:
        length = A.peek_frame_length(header)
    except ValueError as exc:
        # 帧头对不上通常意味着前面的文件字节数与目录不符（流已错位）
        raise WifiTransferError(f"控制帧错位：{exc}") from exc
    payload = _read_exactly(sock, length) if length else b""
    return A.Frame(cmd=header[2], payload=payload)


def _write_all(sock: socket.socket, data: bytes) -> None:
    sock.sendall(data)


def receive_file(sock: socket.socket,
                 entry: A.Ai08Entry,
                 partial: Path,
                 on_progress: Optional[Callable[[int, int], None]] = None,
                 on_control: Optional[Callable[[A.Frame], None]] = None,
                 ) -> int:
    """在已建立连接的 socket 上取一个文件，写入 `partial`，返回实际字节数。

    调用方负责先发送 45 序号帧与 08 文件请求帧。
    """
    started = False
    for _ in range(MAX_CONTROL_FRAMES):
        frame = _read_control(sock)
        if on_control is not None:
            on_control(frame)
        if frame.cmd == A.CMD_TRANSFER_INDEX:
            continue  # 序号应答，跳过
        if frame.cmd != A.CMD_GET_BLE_FILE or len(frame.payload) not in (
                A.TCP_START_SHORT, A.TCP_START_LONG):
            raise WifiTransferError(f"未知的文件开始响应：{frame.hex()}")
        state = frame.payload[0]
        if state == A.TCP_STATE_REJECTED:
            raise WifiTransferError("录音卡拒绝下载该文件，请刷新目录后重试")
        if state == A.TCP_STATE_END and entry.size == 0:
            return 0
        if state != A.TCP_STATE_OK:
            raise WifiTransferError(f"文件开始状态异常：{state}")
        started = True
        break
    if not started:
        raise WifiTransferError("未收到文件开始响应")

    expected = entry.size
    received = 0
    last_report = 0.0
    with open(partial, "wb") as fp:
        while received < expected:
            chunk = sock.recv(min(READ_CHUNK, expected - received))
            if not chunk:
                raise WifiTransferError(
                    f"录音数据不足：{received}/{expected}B", partial)
            fp.write(chunk)
            received += len(chunk)
            if on_progress is not None:
                now = time.monotonic()
                if received == expected or now - last_report > 0.2:
                    last_report = now
                    on_progress(received, expected)
        fp.flush()
        try:
            os.fsync(fp.fileno())
        except OSError:
            pass

    ending = _read_control(sock)
    if on_control is not None:
        on_control(ending)
    if (ending.cmd != A.CMD_GET_BLE_FILE or ending.payload
            != bytes([A.TCP_STATE_END])):
        raise WifiTransferError(
            f"结束响应不匹配（{ending.hex()}），已保留 .part 数据", partial)
    return received


def download_one(entry: A.Ai08Entry,
                 out_dir: Path,
                 config: WifiConfig,
                 index: tuple[int, int] = (1, 1),
                 sock: Optional[socket.socket] = None,
                 on_progress: Optional[Callable[[int, int], None]] = None,
                 ) -> WifiDownloadResult:
    """下载单个文件。`sock` 为空时自建连接（单文件便捷入口）。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / entry.filename
    if target.exists():
        target = out_dir / f"{entry.name}-{int(time.time() * 1000)}.aac"
    partial = target.with_name(target.name + ".part")
    if partial.exists():
        partial = target.with_name(f"{target.name}-{int(time.time() * 1000)}.part")
    started_at = time.monotonic()
    own_socket = sock is None
    if own_socket:
        sock = open_socket(config)
    assert sock is not None
    try:
        _write_all(sock, A.build_transfer_index(*index))
        time.sleep(INTER_FILE_DELAY)
        _write_all(sock, A.build_tcp_file_request(entry.name))
        received = receive_file(sock, entry, partial, on_progress=on_progress)
        if received != entry.size:
            raise WifiTransferError(
                f"文件大小不符：{received}/{entry.size}B，已保留 .part", partial)
        partial.replace(target)
    except WifiTransferError as exc:
        if exc.partial is None and partial.exists():
            exc.partial = partial
        raise
    except OSError as exc:
        raise WifiTransferError(f"TCP 传输异常：{exc}", partial) from exc
    finally:
        if own_socket and sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return WifiDownloadResult(entry=entry, path=target, size=received,
                              elapsed=time.monotonic() - started_at)


def open_socket(config: WifiConfig) -> socket.socket:
    """建立到录音卡的 TCP 连接（可选绑定本机 IP 以强制走该网卡）。"""
    config.validate()
    source = (config.bind_address, 0) if config.bind_address else None
    sock = socket.create_connection(
        (config.host, int(config.port)), timeout=config.connect_timeout,
        source_address=source)
    sock.settimeout(config.io_timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    return sock


def download_many(entries: list[A.Ai08Entry],
                  out_dir: Path,
                  config: WifiConfig,
                  on_progress: Optional[Callable[[str, int, int], None]] = None,
                  on_saved: Optional[Callable[[Path], None]] = None,
                  ) -> list[WifiDownloadResult]:
    """一次连接下载多个文件：序号帧的 position 从 1 递增，total 固定。"""
    if not entries:
        return []
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[WifiDownloadResult] = []
    sock = open_socket(config)
    try:
        for pos, entry in enumerate(entries, start=1):
            callback = (None if on_progress is None
                        else lambda done, total, n=entry.name: on_progress(
                            n, done, total))
            result = download_one(entry, out_dir, config, index=(pos, len(entries)),
                                  sock=sock, on_progress=callback)
            results.append(result)
            if on_saved is not None:
                on_saved(result.path)
            time.sleep(0.2)
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return results


def enable_hotspot_payload(on: bool) -> bytes:
    """F3 载荷：01 开 / 00 关（BLE 侧发送，不属于 TCP）。"""
    return bytes([1 if on else 0])
