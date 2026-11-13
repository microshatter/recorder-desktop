"""蓝牙设备服务：把异步 Recorder（bleak）包成后台事件循环 + 回调，供 Qt 线程调用。

- 所有协程跑在独立线程的 asyncio loop 里（Recorder 要求同 loop）；
- 回调在 loop 线程触发，GUI 侧用 Qt Signal 转发即可（Qt 自动排队到主线程）；
- 不依赖 Qt，便于单测用 FakeRecorder 注入。
"""
from __future__ import annotations

import asyncio
import logging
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
        return self._recorder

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
        self.on_devices(infos)

    def connect(self, index: int) -> None:
        if not (0 <= index < len(self._devices)):
            self.on_error("请先扫描并选择设备")
            return
        self.on_log("连接设备…")
        self._submit(self._connect(index), desc="connect")

    async def _connect(self, index: int) -> None:
        dev = self._devices[index]
        rec = self._rec()
        try:
            await rec.pair(dev)
        except Exception as exc:  # noqa: BLE001
            self.on_log(f"配对未完成（继续尝试连接）：{exc}")
        await rec.connect(dev, quick=True)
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
        files = await self._rec().get_file_list()
        self._files = list(files)
        self.on_files([FileInfo(f.name, f.size, f.duration) for f in self._files])

    def download(self, indices: list[int]) -> None:
        self._submit(self._download(indices), desc="download")

    async def _download(self, indices: list[int]) -> None:
        rec = self._rec()
        for i in indices:
            if not (0 <= i < len(self._files)):
                continue
            entry = self._files[i]
            rec.on_progress = lambda done, total, n=entry.name: self.on_progress(n, done, total)
            result = await rec.download(entry)
            self.on_downloaded(str(result.path or result.filename))
        rec.on_progress = None
        await self._load_files()

    def delete(self, indices: list[int]) -> None:
        self._submit(self._delete(indices), desc="delete")

    async def _delete(self, indices: list[int]) -> None:
        rec = self._rec()
        for i in indices:
            if not (0 <= i < len(self._files)):
                continue
            entry = self._files[i]
            await rec.delete_file(entry)
            self.on_deleted(entry.name)
        await self._load_files()
