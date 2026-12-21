"""把上游 `device.Recorder`（旧卡 QS668 / CB08）收敛成 DeviceService 认的形状。

上游是 NextProto 的 MIT 代码，这里只做转接，不改它的行为：
    - `output_dir` / `on_progress` / `transport` 本来就是同名属性；
    - 补上 `model_key` / `model_label` / `profile` 与 `read_status()`；
    - 文件列表条目（`protocol.FileEntry`）包一层 `FileInfo`。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .models import CardStatus, FileInfo


@dataclass
class Qs668DeviceInfo:
    """旧卡没有 52/01 这类结构化身份应答，沿用原有电量/容量/版本三项。"""

    status: CardStatus
    version: str = ""
    raw: Optional[dict] = None


class Qs668Adapter:
    model_key = "qs668"
    model_label = "QS668 / CB08"

    def __init__(self, recorder: Any) -> None:
        self.recorder = recorder
        self.output_dir = Path(getattr(recorder, "output_dir", "downloads"))

    # ---- 透传属性（DeviceService 与上游都按这个名字用）
    @property
    def transport(self):
        return self.recorder.transport

    @property
    def on_progress(self):
        return getattr(self.recorder, "on_progress", None)

    @on_progress.setter
    def on_progress(self, value):
        self.recorder.on_progress = value

    @property
    def is_connected(self) -> bool:
        return bool(getattr(self.recorder, "is_connected", False))

    @property
    def profile(self):
        return getattr(self.transport, "profile", None)

    # ---- 生命周期
    async def scan(self, timeout: float = 6.0, compat: bool = False):
        # 上游 Recorder.scan(timeout, compat=...)；测试假对象可能只收 timeout
        try:
            return await self.recorder.scan(timeout, compat=compat)
        except TypeError:
            return await self.recorder.scan(timeout)

    async def pair(self, device, *, open_settings: bool = True):
        return await self.recorder.pair(device, open_settings=open_settings)

    async def connect(self, device, *, quick: bool = False) -> None:
        await self.recorder.connect(device, quick=quick)

    async def disconnect(self) -> None:
        await self.recorder.disconnect()

    # ---- 文件
    async def get_file_list(self):
        entries = await self.recorder.get_file_list()
        return [FileInfo(name=e.name, size=e.size, duration=e.duration,
                         display=e.name, entry=e) for e in entries]

    async def download(self, file_info: FileInfo):
        return await self.recorder.download(file_info.entry)

    async def download_wifi(self, files: list[FileInfo], **_kwargs):
        raise NotImplementedError("QS668 不支持 Wi-Fi 快传，请用 BLE 下载")

    async def delete_file(self, file_info: FileInfo):
        return await self.recorder.delete_file(file_info.entry)

    # ---- 状态
    async def read_status(self) -> Qs668DeviceInfo:
        async def safe(coro, default=None):
            try:
                return await coro
            except Exception:  # noqa: BLE001
                return default

        battery = await safe(self.recorder.get_battery())
        capacity = await safe(self.recorder.get_capacity())
        version = await safe(self.recorder.get_version(), "")
        used = free = None
        if isinstance(capacity, (list, tuple)) and len(capacity) == 2:
            # 上游按 1KB 单位返回（remain, total）
            try:
                remain_kb, total_kb = int(capacity[0]), int(capacity[1])
                used = max(total_kb - remain_kb, 0) * 1024
                free = remain_kb * 1024
            except (TypeError, ValueError):
                used = free = None
        status = CardStatus(model_key=self.model_key,
                            model_label=self.model_label,
                            battery=battery if isinstance(battery, int) else None,
                            used_bytes=used, free_bytes=free,
                            firmware=str(version or ""))
        return Qs668DeviceInfo(status=status, version=str(version or ""))
