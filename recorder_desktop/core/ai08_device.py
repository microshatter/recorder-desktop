"""Ai08 录音卡高层逻辑：命令匹配、目录组装、状态解析、BLE / Wi-Fi 下载。

设计要点（协议 V1.0 第 4/5/6/7 节）：
    - 控制帧短、无 CRC、无序号，一次通知一帧；**串行化**所有命令，
      用「等匹配 CMD 的应答」一一配对。
    - CMD=0x44 是设备主动状态推送，会插在命令应答之前，绝不能被当作应答。
    - 目录：24B 条目可拆成多帧，直到 AC CA 02 01 02 才算结束；条目首字节
      00 是合法条目，不能按「只收 01」过滤。
    - 下载：Wi-Fi(TCP) 是主要通道（协议第 7 节）；BLE 通道（08 + D0D4）
      协议未给出分片格式，实现按「累计到目录 size、超时即中断、失败留
      .part」的保守策略，不静默把不完整数据当成功。
    - 删除 / 格式化 / 恢复出厂 / OTA 属于破坏性或未证实操作：本应用只
      提供单文件删除，且不做多种载荷格式的反复重试。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import ai08_protocol as A
from .ai08_wifi import WifiConfig, WifiDownloadResult, download_many
from .ble import AI08_PROFILE, BleTransport
from .models import FileInfo

logger = logging.getLogger(__name__)

CMD_TIMEOUT = 5.0
DIRECTORY_TIMEOUT = 15.0
DIRECTORY_IDLE = 1.5  # 结束帧迟迟不到时的空闲兜底
TRANSFER_IDLE = 3.0  # BLE 文件数据中断判定

MODEL_KEY = "ai08"
MODEL_LABEL = "Ai08"


class Ai08Error(Exception):
    pass


@dataclass
class Ai08Status:
    """界面用的设备摘要。容量字段留空表示固件未提供可确认的值。"""

    battery: Optional[int] = None
    used_bytes: Optional[int] = None
    free_bytes: Optional[int] = None
    state: Optional[int] = None
    mode: Optional[int] = None
    firmware: str = ""
    identity: Optional[A.Ai08Identity] = None

    @property
    def state_key(self) -> str:
        return A.STATE_LABEL_KEY.get(self.state or -1, "")


@dataclass
class Ai08DeviceInfo:
    status: Ai08Status = field(default_factory=Ai08Status)
    entries: list[A.Ai08Entry] = field(default_factory=list)

    @property
    def version(self) -> str:
        # 固件版本字段偏移未证实，界面不展示猜测值
        return self.status.firmware


class Ai08Recorder:
    """新卡高层封装；所有方法须在同一 asyncio loop 中调用（DeviceService 保证）。"""

    model_key = MODEL_KEY
    model_label = MODEL_LABEL

    def __init__(self, output_dir: Path) -> None:
        self.transport = BleTransport(AI08_PROFILE)
        self.output_dir = Path(output_dir)
        self.entries: list[A.Ai08Entry] = []
        self.last_info: Optional[Ai08DeviceInfo] = None
        self.wifi = WifiConfig()
        self.on_progress: Optional[Callable[[int, int], None]] = None
        self.on_ai08_event: Optional[Callable[[A.Frame], None]] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None
        # 必须是 Ai08 的无 CRC 解析器（A.FrameParser），不能误用 QS668 的
        # protocol.FrameParser——后者要求 CRC-16，Ai08 帧会被全部丢弃。
        self._parser = A.FrameParser("D0D3")
        self._pending: dict[int, asyncio.Future] = {}
        # 目录组装
        self._dir_entries: list[A.Ai08Entry] = []
        self._dir_future: Optional[asyncio.Future] = None
        self._dir_idle: Optional[asyncio.TimerHandle] = None
        # BLE 文件传输
        self._file_active = False
        self._file_entry: Optional[A.Ai08Entry] = None
        self._file_fp = None
        self._file_received = 0
        self._file_future: Optional[asyncio.Future] = None
        self._file_idle: Optional[asyncio.TimerHandle] = None
        self._state_from_notify: Optional[int] = None

        self.transport.on_main = self._feed_control
        self.transport.on_file = self._feed_file_data
        self.transport.on_audio = self._feed_audio
        self.transport.on_disconnect = self._handle_disconnect

    # ============================================================ 连接
    @property
    def is_connected(self) -> bool:
        return self.transport.is_connected

    @property
    def profile(self):
        return self.transport.profile

    async def scan(self, timeout: float = 6.0, compat: bool = False):
        return await BleTransport.scan(timeout, compat=compat)

    async def pair(self, device, *, open_settings: bool = True):
        return await self.transport.pair(device, open_settings=open_settings)

    async def connect(self, device, *, quick: bool = False) -> None:
        self._loop = asyncio.get_running_loop()
        self._lock = asyncio.Lock()
        await self.transport.connect(device, quick=quick)

    async def disconnect(self) -> None:
        self._cleanup(Ai08Error("连接已断开"))
        await self.transport.disconnect()

    def _handle_disconnect(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._cleanup, Ai08Error("设备已断开"))

    def _cleanup(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()
        for handle in (self._dir_idle, self._file_idle):
            if handle is not None:
                handle.cancel()
        self._dir_idle = self._file_idle = None
        for fut in (self._dir_future, self._file_future):
            if fut is not None and not fut.done():
                fut.set_exception(exc)
        self._dir_future = self._file_future = None
        self._close_file()
        self._parser.reset()

    # ============================================================ 帧分发
    def _feed_control(self, chunk: bytes) -> None:
        try:
            frames = list(self._parser.feed(chunk))
        except Exception as exc:  # noqa: BLE001  防御式兜底
            logger.warning("D0D3 解析异常：%s（原始 %s）", exc, chunk.hex(" "))
            return
        for frame in frames:
            self._on_control_frame(frame)

    def _on_control_frame(self, frame: A.Frame) -> None:
        logger.debug("Ai08 RX %s", frame.hex())
        if frame.cmd == A.CMD_DEVICE_STATUS:
            # 异步状态推送，永不当应答
            self._state_from_notify = frame.payload[0] if frame.payload else None
            self._emit_event(frame)
            return
        if frame.cmd == A.CMD_GET_DIRECTORY:
            self._on_directory_frame(frame)
            return
        fut = self._pending.pop(frame.cmd, None)
        if fut is not None and not fut.done():
            fut.set_result(frame)
        else:
            self._emit_event(frame)

    def _emit_event(self, frame: A.Frame) -> None:
        if self.on_ai08_event is not None:
            self.on_ai08_event(frame)
        else:
            logger.info("Ai08 未请求的帧：%s", frame.hex())

    def _feed_file_data(self, chunk: bytes) -> None:
        """D0D4：BLE 文件数据。不能交给控制帧解析器。"""
        if not self._file_active or self._file_fp is None:
            logger.info("收到 %dB BLE 文件数据但无下载会话，已忽略", len(chunk))
            return
        try:
            self._file_fp.write(chunk)
        except OSError as exc:
            self._fail_file(Ai08Error(f"写入失败：{exc}"))
            return
        self._file_received += len(chunk)
        self._arm_file_idle()
        if self.on_progress is not None:
            self.on_progress(self._file_received,
                             self._file_entry.size if self._file_entry else 0)
        if self._file_entry and self._file_received >= self._file_entry.size:
            self._finish_file()

    def _feed_audio(self, chunk: bytes) -> None:
        # D0D2：原 App 回调为空，本项目只记日志，不声称支持实时音频
        logger.debug("Ai08 音频通道 %dB（未解码）", len(chunk))

    # ============================================================ 命令收发
    async def _command(self, cmd: int, payload: bytes = b"",
                       timeout: float = CMD_TIMEOUT) -> A.Frame:
        if not self.transport.is_connected:
            raise Ai08Error("BLE 未连接")
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending[cmd] = fut
            try:
                await self.transport.write_frame(
                    A.build_frame(cmd, payload), atomic=True)
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError as exc:
                raise Ai08Error(
                    f"命令 0x{cmd:02X} 无应答（{timeout:.0f}s）："
                    "请确认 D0D3 订阅成功、设备未被其他 App 占用") from exc
            finally:
                self._pending.pop(cmd, None)

    # ============================================================ 目录
    async def get_file_list(self, timeout: float = DIRECTORY_TIMEOUT
                            ) -> list[A.Ai08Entry]:
        """CMD 02 读取完整目录，等 AC CA 02 01 02 结束帧（或空闲兜底）。

        目录应答常常**没有单独的「应答帧」**：设备直接把 24B 条目当 02 应答
        发出来，条目多时再拆成多帧。因此这里不向 `_pending` 登记 02，
        改为：发送命令 → 等 `_dir_future`（结束帧或空闲兜底）。
        """
        if self._dir_future is not None:
            raise Ai08Error("已有目录请求进行中")
        if not self.transport.is_connected:
            raise Ai08Error("BLE 未连接")
        if self._lock is None:
            self._lock = asyncio.Lock()
        loop = asyncio.get_running_loop()
        self._dir_entries = []
        self._dir_future = loop.create_future()
        try:
            async with self._lock:
                await self.transport.write_frame(
                    A.build_frame(A.CMD_GET_DIRECTORY), atomic=True)
            self._dir_idle = loop.call_later(DIRECTORY_IDLE, self._finish_directory)
            entries = await asyncio.wait_for(self._dir_future, timeout)
        finally:
            if self._dir_idle is not None:
                self._dir_idle.cancel()
                self._dir_idle = None
            self._dir_future = None
        self.entries = list(entries)
        return self.entries

    def _on_directory_frame(self, frame: A.Frame) -> None:
        if A.is_directory_end(frame.payload):
            self._finish_directory()
            return
        try:
            entries = A.decode_directory_payload(frame.payload)
        except ValueError as exc:
            logger.warning("目录条目解析失败：%s（%s）", exc, frame.hex())
            return
        self._dir_entries.extend(entries)
        if self._dir_idle is not None:
            self._dir_idle.cancel()
        if self._loop is not None and self._dir_future is not None:
            self._dir_idle = self._loop.call_later(
                DIRECTORY_IDLE, self._finish_directory)

    def _finish_directory(self) -> None:
        if self._dir_idle is not None:
            self._dir_idle.cancel()
            self._dir_idle = None
        if self._dir_future is not None and not self._dir_future.done():
            self._dir_future.set_result(list(self._dir_entries))

    # ============================================================ 状态 / 身份
    async def read_record_state(self) -> int:
        frame = await self._command(A.CMD_GET_RECORD_STATE)
        return A.decode_record_state(frame.payload)

    async def read_identity(self) -> A.Ai08Identity:
        frame = await self._command(A.CMD_GET_IDENTITY)
        return A.decode_identity(frame.payload)

    async def read_device_info(self) -> Ai08DeviceInfo:
        frame = await self._command(A.CMD_GET_DEVICE_INFO)
        info = A.decode_device_info(frame.payload)
        try:
            state = await self.read_record_state()
        except Ai08Error:
            state = self._state_from_notify
        try:
            identity = await self.read_identity()
        except (Ai08Error, ValueError):
            identity = None
        # 容量：固件未给可确认字段（见 ai08_protocol.Ai08DeviceInfo），留空
        status = Ai08Status(battery=info.battery, state=state, mode=info.mode,
                            identity=identity)
        self.last_info = Ai08DeviceInfo(status=status, entries=list(self.entries))
        return self.last_info

    # 别名：DeviceService 统一用 read_status()
    async def read_status(self) -> Ai08DeviceInfo:
        return await self.read_device_info()

    async def initialize(self) -> None:
        """协议 5.2 的**非破坏性**初始化：设手机类型 → 校时 → 读状态/目录。

        不包含删除 / 格式化 / 恢复出厂 / OTA。
        """
        await self._command(A.CMD_SET_PHONE_TYPE, b"\x00")
        ts = time.localtime()
        await self._command(A.CMD_SET_TIME, A.build_time_payload(
            ts.tm_year, ts.tm_mon, ts.tm_mday, ts.tm_hour, ts.tm_min, ts.tm_sec))
        try:
            await self.read_record_state()
        except Ai08Error:
            logger.info("录音状态查询失败（继续）")
        await self.get_file_list()

    # ============================================================ 录音控制
    async def start_recording(self) -> A.Frame:
        return await self._command(A.CMD_START_RECORD)

    async def stop_recording(self) -> A.Frame:
        return await self._command(A.CMD_STOP_RECORD)

    async def pause_recording(self) -> A.Frame:
        return await self._command(A.CMD_PAUSE_RECORD)

    async def resume_recording(self) -> A.Frame:
        return await self._command(A.CMD_RESUME_RECORD)

    async def set_hotspot(self, on: bool) -> tuple[str, str]:
        """F3 开关热点；开启时返回 (SSID, 密码)。"""
        frame = await self._command(A.CMD_WIFI_SWITCH, bytes([1 if on else 0]))
        if not on:
            return "", ""
        return A.decode_wifi_credentials(frame.payload)

    # ============================================================ 文件列表（统一视图）
    async def get_files(self) -> list[FileInfo]:
        entries = await self.get_file_list()
        return [FileInfo(name=e.display_name, size=e.size, duration=e.seconds,
                         display=e.filename, entry=e) for e in entries]

    def _target_for(self, name: str) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        target = self.output_dir / name
        if not target.exists():
            return target
        stem, suffix = target.stem, target.suffix
        n = 1
        while True:
            cand = self.output_dir / f"{stem}_{n}{suffix}"
            if not cand.exists():
                return cand
            n += 1

    # ============================================================ BLE 下载
    def _arm_file_idle(self) -> None:
        if self._file_idle is not None:
            self._file_idle.cancel()
        if self._loop is not None and self._file_active:
            self._file_idle = self._loop.call_later(
                TRANSFER_IDLE, lambda: self._fail_file(
                    Ai08Error(f"BLE 传输中断：已收 {self._file_received}B / "
                              f"{self._file_entry.size if self._file_entry else 0}B")))

    def _finish_file(self) -> None:
        if self._file_idle is not None:
            self._file_idle.cancel()
            self._file_idle = None
        self._close_file()
        fut = self._file_future
        if fut is not None and not fut.done():
            fut.set_result(self._file_received)

    def _fail_file(self, exc: Exception) -> None:
        if self._file_idle is not None:
            self._file_idle.cancel()
            self._file_idle = None
        self._close_file()
        fut = self._file_future
        if fut is not None and not fut.done():
            fut.set_exception(exc)

    def _close_file(self) -> None:
        fp, self._file_fp = self._file_fp, None
        if fp is not None:
            try:
                fp.flush()
                os.fsync(fp.fileno())
            except (OSError, ValueError):
                pass
            finally:
                fp.close()
        self._file_active = False

    async def download(self, file_info: FileInfo) -> Path:
        """回调视图的 BLE 下载（DeviceService 统一入口）。"""
        path = await self.download_ble(file_info.entry)
        return path

    async def download_ble(self, entry: A.Ai08Entry) -> Path:
        """CMD 08 + D0D4。协议未给出分片格式，采用保守全量累计策略。

        校验：累计字节数必须等于目录 BE32 大小；结束后检查 AAC 首字节，
        不符合只记警告（真实容器待真机确认）。失败保留 .part。
        """
        if self._file_active:
            raise Ai08Error("已有 BLE 文件传输进行中")
        target = self._target_for(entry.filename)
        partial = target.with_name(target.name + ".part")
        loop = asyncio.get_running_loop()
        self._file_active = True
        self._file_entry = entry
        self._file_received = 0
        self._file_fp = open(partial, "wb")
        self._file_future = loop.create_future()
        try:
            # 08：14B 文件名 + BE32 offset=0；数据走 D0D4（不经 D0D3 应答）
            await self.transport.write_frame(
                A.build_ble_file_request(entry.name, 0), atomic=True)
            self._arm_file_idle()
            await asyncio.wait_for(self._file_future, DIRECTORY_TIMEOUT)
            if partial.stat().st_size != entry.size:
                raise Ai08Error(
                    f"BLE 文件大小不符：{partial.stat().st_size}/{entry.size}B")
            partial.replace(target)
            self._warn_if_not_aac(target)
            return target
        except asyncio.TimeoutError as exc:
            raise Ai08Error("BLE 文件传输超时，已保留 .part") from exc
        except Exception:
            self._close_file()
            raise
        finally:
            self._file_entry = None
            self._file_future = None

    @staticmethod
    def _warn_if_not_aac(path: Path) -> None:
        try:
            with open(path, "rb") as f:
                head = f.read(2)
        except OSError:
            return
        if len(head) < 2 or head[0] != 0xFF or (head[1] & 0xF0) != 0xF0:
            logger.warning(
                "下载文件 %s 首字节 %s 不像 ADTS AAC（可能是其他容器或含控制头），"
                "请真机播放确认后再转写", path.name, head.hex(" ").upper())

    # ============================================================ Wi-Fi 下载
    async def download_wifi(self, files: list, on_progress=None, on_saved=None,
                            ) -> list[WifiDownloadResult]:
        """Wi-Fi TCP 下载（录音卡作热点）。阻塞 socket 放线程池执行。"""
        entries = [f.entry if isinstance(f, FileInfo) else f for f in files]
        if not entries:
            return []
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None,
            lambda: download_many(entries, self.output_dir, self.wifi,
                                  on_progress=on_progress, on_saved=on_saved))

    # ============================================================ 删除
    async def delete_file(self, file_info: FileInfo) -> int:
        """CMD 0A 删除单个文件（源码依据，未在设备验证）。

        只发 14 位数字名（不带扩展名），只试一次；返回 payload 首位或 0。
        """
        entry = file_info.entry
        frame = await self._command(A.CMD_DELETE_FILE, A.ascii_name(entry.name))
        code = frame.payload[0] if frame.payload else 0
        if code != 0:
            raise Ai08Error(f"删除失败（设备返回 {frame.hex()}）")
        self.entries = [e for e in self.entries if e.name != entry.name]
        return code
