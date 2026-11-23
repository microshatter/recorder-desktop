"""蓝牙设备服务：把异步 Recorder（bleak）包成后台事件循环 + 回调，供 Qt 线程调用。

- 所有协程跑在独立线程的 asyncio loop 里（Recorder 要求同 loop）；
- 回调在 loop 线程触发，GUI 侧用 Qt Signal 转发即可（Qt 自动排队到主线程）；
- 不依赖 Qt，便于单测用 FakeRecorder 注入。
"""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from .device import Recorder

log = logging.getLogger("recorder_desktop.device")


@dataclass
class DeviceInfo:
    name: str
    address: str


@dataclass
class FileInfo:
    name: str
    size: int
    duration: int


class DeviceService:
    def __init__(self, output_dir: Path,
                 recorder_factory: Callable[[], Any] | None = None,
                 on_log: Optional[Callable[[str], None]] = None,
                 on_devices: Optional[Callable[[list[DeviceInfo]], None]] = None,
                 on_connected: Optional[Callable[[DeviceInfo], None]] = None,
                 on_disconnected: Optional[Callable[[str], None]] = None,
                 on_files: Optional[Callable[[list[FileInfo]], None]] = None,
                 on_progress: Optional[Callable[[str, int, int], None]] = None,
                 on_downloaded: Optional[Callable[[str], None]] = None,
                 on_deleted: Optional[Callable[[str], None]] = None,
                 on_error: Optional[Callable[[str], None]] = None,
                 on_info: Optional[Callable[[dict], None]] = None):
        self.output_dir = Path(output_dir)
        self._factory = recorder_factory or (lambda: Recorder(self.output_dir))
        self.on_log = on_log or (lambda m: None)
        self.on_devices = on_devices or (lambda d: None)
        self.on_connected = on_connected or (lambda d: None)
        self.on_disconnected = on_disconnected or (lambda m: None)
        self.on_files = on_files or (lambda f: None)
        self.on_progress = on_progress or (lambda n, d, t: None)
        self.on_downloaded = on_downloaded or (lambda p: None)
        self.on_deleted = on_deleted or (lambda n: None)
        self.on_error = on_error or (lambda m: None)
        self.on_info = on_info or (lambda d: None)

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._recorder: Any = None
        self._devices: list[Any] = []
        self._files: list[Any] = []
        self._last_device: Any = None
        self._wrapped = False
        self._reconnect_attempts = 3
        self._reconnect_delay = 1.0
        self._closed = False

    # ---------------- loop 生命周期 ----------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="ble-loop", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def shutdown(self) -> None:
        self._closed = True
        if self._loop is None:
            return
        if self._recorder is not None:
            try:
                asyncio.run_coroutine_threadsafe(self._recorder.disconnect(), self._loop).result(3)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread is not None:
                self._thread.join(3)
        except Exception:  # noqa: BLE001
            pass
        self._loop = None
        self._thread = None

    def _rec(self) -> Any:
        if self._recorder is None:
            self._recorder = self._factory()
            self._wrap_disconnect(self._recorder)
        return self._recorder

    def _wrap_disconnect(self, rec: Any) -> None:
        """设备断开（保存/删除后固件会主动断）时同步 UI 状态。"""
        if self._wrapped:
            return
        transport = getattr(rec, "transport", None)
        if transport is None:
            return
        self._wrapped = True
        prev = getattr(transport, "on_disconnect", None)

        def _on_disconnect() -> None:
            try:
                if prev is not None:
                    prev()
            finally:
                log.info("BLE 连接断开")
                self.on_log("设备连接已断开")
                self.on_disconnected("设备已断开")

        transport.on_disconnect = _on_disconnect

    async def _ensure_connected(self) -> bool:
        """设备在保存/删除后主动断开时，尝试自动重连（快速模式 × 3）。

        注意：这里不再调用 pair()。配对是一次性的用户动作（Windows 走 PairAsync，
        其他平台要额外建一次连接），自动重连时反复调用只会拖慢恢复速度。
        """
        rec = self._rec()
        if getattr(rec, "is_connected", False):
            return True
        if self._last_device is None:
            return False
        self.on_log("设备在保存后断开，尝试自动重连…")
        last_err: Exception | None = None
        for attempt in range(1, self._reconnect_attempts + 1):
            try:
                await rec.connect(self._last_device, quick=True)
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                log.warning("BLE 自动重连第 %d/%d 次失败：%s",
                            attempt, self._reconnect_attempts, exc)
                if attempt < self._reconnect_attempts:
                    await asyncio.sleep(self._reconnect_delay)
                continue
            log.info("BLE 自动重连成功（第 %d 次）", attempt)
            self.on_log("已自动重连")
            try:
                await self._query_info()
            except Exception:  # noqa: BLE001
                pass
            return True
        log.warning("BLE 自动重连失败：%s", last_err)
        self.on_error(f"自动重连失败：{last_err}")
        return False

    def _submit(self, coro: Any, done: Optional[Callable[[Any], None]] = None,
                desc: str = "") -> None:
        if self._closed:
            return
        if self._loop is None:
            self.start()
        assert self._loop is not None
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _cb(f: Any) -> None:
            try:
                res = f.result()
            except Exception as exc:  # noqa: BLE001
                log.warning("BLE %s 失败：%s", desc, exc)
                self.on_error(f"{type(exc).__name__}: {exc}")
            else:
                if done is not None:
                    done(res)

        fut.add_done_callback(_cb)

    # ---------------- 操作 ----------------
    def scan(self, timeout: float = 6.0) -> None:
        self.on_log(f"扫描蓝牙设备（{timeout:.0f}s）…")
        self._submit(self._scan(timeout), desc="scan")

    async def _scan(self, timeout: float) -> None:
        devices = await self._rec().scan(timeout)
        self._devices = list(devices)
        infos = [DeviceInfo(getattr(d, "name", "") or "", getattr(d, "address", "")) for d in self._devices]
        log.info("BLE 扫描到 %d 个设备", len(infos))
        self.on_devices(infos)

    def connect(self, index: int) -> None:
        if not (0 <= index < len(self._devices)):
            self.on_error("请先扫描并选择设备")
            return
        self.on_log("连接设备…")
        self._submit(self._connect(index), desc="connect")

    def pair(self, index: int) -> None:
        """用户点「配对」：只做系统级配对，不建立业务连接。"""
        if not (0 <= index < len(self._devices)):
            self.on_error("请先扫描并选择设备")
            return
        dev = self._devices[index]
        self._last_device = dev
        self.on_log("正在配对…")
        self._submit(self._pair(dev), desc="pair")

    async def _pair(self, dev: Any) -> None:
        try:
            result = await self._rec().pair(dev)
        except Exception as exc:  # noqa: BLE001
            self.on_error(f"配对失败：{exc}")
            return
        if result is True:
            self.on_log("配对成功，请点「连接」")
        elif result == "settings_opened":
            self.on_log(
                "已打开系统蓝牙设置页：请在其中完成配对"
                "（PIN 常见 0000 / 1234），然后回到本页点「连接」。")
        else:
            if sys.platform.startswith("linux"):
                self.on_error(
                    "配对未成功：可在终端执行 bluetoothctl → agent on → "
                    "pair <MAC>（PIN 常见 0000 / 1234）；若提示 "
                    "AuthenticationFailed，说明设备拒绝了配对，"
                    "请确认它没有被手机等其他主机占用。")
            else:
                self.on_error(
                    "配对未成功：请确认录音笔已开机并靠近电脑，"
                    "或在系统蓝牙设置里手动完成配对（PIN 常见 0000 / 1234），"
                    "然后点「连接」。")

    async def _connect(self, index: int) -> None:
        dev = self._devices[index]
        self._last_device = dev
        rec = self._rec()
        # Windows 上先做一次系统级配对：WinRT PairAsync 不需要 GATT 连接，
        # 已配对时立即返回，未配对时会弹系统确认框。open_settings=False 表示
        # 不自动弹系统设置页——配对失败也先继续尝试连接，避免打断用户。
        if sys.platform.startswith("win"):
            try:
                paired = await rec.pair(dev, open_settings=False)
            except Exception as exc:  # noqa: BLE001
                self.on_log(f"配对未完成（继续尝试连接）：{exc}")
            else:
                if paired is not True:
                    self.on_log(
                        "未能自动完成配对，先尝试直接连接；"
                        "若失败请点「配对」按钮（PIN 常见 0000 / 1234）。")
        # 标准模式：每次 12s、最多 2 次。旧的 quick 模式只有 6s 且不重试，
        # 设备响应稍慢（或需要在连接阶段做 bond）就必然失败。
        await rec.connect(dev)
        log.info("BLE 已连接：%s", getattr(dev, "address", ""))
        self.on_connected(DeviceInfo(getattr(dev, "name", "") or "", getattr(dev, "address", "")))
        await self._query_info()
        await self._load_files()

    async def _query_info(self) -> None:
        rec = self._rec()
        info = {}
        for key, coro in (("battery", rec.get_battery()), ("capacity", rec.get_capacity()),
                          ("version", rec.get_version())):
            try:
                info[key] = await coro
            except Exception as exc:  # noqa: BLE001
                info[key] = f"? ({type(exc).__name__})"
        self.on_info(info)

    def disconnect(self) -> None:
        self._submit(self._disconnect(), desc="disconnect")

    async def _disconnect(self) -> None:
        await self._rec().disconnect()
        self.on_disconnected("已断开")

    def list_files(self) -> None:
        self._submit(self._load_files(), desc="list")

    async def _load_files(self) -> None:
        rec = self._rec()
        if not getattr(rec, "is_connected", False):
            if not await self._ensure_connected():
                self.on_error("设备未连接，无法刷新列表")
                return
        files = await rec.get_file_list()
        log.info("BLE 文件列表：%d 个", len(files))
        self._files = list(files)
        self.on_files([FileInfo(f.name, f.size, f.duration) for f in self._files])

    def _already_downloaded(self, entry: Any) -> bool:
        base = str(getattr(entry, "name", "")).rstrip(".")
        for ext in (".opus", ".wav", ".mp3"):
            if base.lower().endswith(ext):
                base = base[: -len(ext)]
                break
        if not base:
            return False
        out = Path(self.output_dir)
        if not out.exists():
            return False
        for f in out.iterdir():
            if f.is_file() and f.stem.startswith(base):
                return True
        return False

    def download(self, indices: list[int]) -> None:
        self._submit(self._download(indices), desc="download")

    async def _download(self, indices: list[int]) -> None:
        rec = self._rec()
        if not getattr(rec, "is_connected", False):
            if not await self._ensure_connected():
                self.on_error("设备未连接，无法下载")
                return
        skipped = 0
        for i in indices:
            if not (0 <= i < len(self._files)):
                continue
            entry = self._files[i]
            if self._already_downloaded(entry):
                skipped += 1
                log.info("BLE 跳过（已存在）：%s", entry.name)
                self.on_log(f"已存在，跳过：{entry.name}")
                continue
            rec.on_progress = lambda done, total, n=entry.name: self.on_progress(n, done, total)
            try:
                result = await rec.download(entry)
            except Exception as exc:  # noqa: BLE001
                if getattr(rec, "is_connected", False):
                    raise
                log.warning("BLE 下载中断（%s），尝试重连后重试一次", exc)
                self.on_log("下载中断，尝试重连后重试一次…")
                if not await self._ensure_connected():
                    raise
                result = await rec.download(entry)
            log.info("BLE 已下载：%s", result.path or result.filename)
            self.on_downloaded(str(result.path or result.filename))
        rec.on_progress = None
        if skipped:
            log.info("BLE 本次跳过 %d 个已下载文件", skipped)
        await self._refresh_after_mutation()

    async def _refresh_after_mutation(self) -> None:
        try:
            if not getattr(self._rec(), "is_connected", False):
                if not await self._ensure_connected():
                    return
            await self._load_files()
        except Exception as exc:  # noqa: BLE001
            log.warning("刷新文件列表失败：%s", exc)
            self.on_error(f"刷新列表失败：{exc}")

    def delete(self, indices: list[int]) -> None:
        self._submit(self._delete(indices), desc="delete")

    async def _delete(self, indices: list[int]) -> None:
        rec = self._rec()
        if not getattr(rec, "is_connected", False):
            if not await self._ensure_connected():
                self.on_error("设备未连接，无法删除")
                return
        for i in indices:
            if not (0 <= i < len(self._files)):
                continue
            entry = self._files[i]
            await rec.delete_file(entry)
            log.info("BLE 已删除：%s", entry.name)
            self.on_deleted(entry.name)
        await self._refresh_after_mutation()
