"""两种录音卡的统一视图：DeviceService / 界面只认这里的结构体。

刻意保持极薄，避免为了"统一"去改上游 NextProto 的核心（QS668 那条链路
仍然走 `device.Recorder`，只是被 `Qs668Adapter` 收敛成同一组属性）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class DeviceInfo:
    name: str
    address: str
    model: str = ""  # "qs668" / "ai08"；连接后才能确定
    model_label: str = ""  # 界面显示名
    serial: str = ""
    mac: str = ""


@dataclass
class FileInfo:
    """蓝牙页表格的一行。`entry` 保留原始对象供下载/删除使用。"""

    name: str
    size: int
    duration: int
    display: str = ""
    entry: Any = None


@dataclass
class CardStatus:
    """耳机页顶栏的设备摘要；未知字段留 None，界面显示 '—'。"""

    model_key: str = ""
    model_label: str = ""
    battery: Optional[int] = None
    used_bytes: Optional[int] = None
    free_bytes: Optional[int] = None
    state_key: str = ""  # i18n key，例如 ai08_state_idle
    firmware: str = ""
    serial: str = ""
