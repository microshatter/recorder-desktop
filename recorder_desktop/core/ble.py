"""QS668 / CB08 的 BLE 传输层入口（兼容层）。

实现已抽到 `bletransport.py`，按 `BleProfile` 同时支持旧卡（AE20）与新领用的
Ai08（D0D0）。本模块保留原来的导入路径与常量名，避免上层（device.py、
device_service.py、单测）被改动。

    服务          0xAE20  录音笔业务服务
    特征 0xAE21   WRITE_WITHOUT_RESPONSE  App→Dev 协议帧
    特征 0xAE22   NOTIFY  Dev→App 控制应答、音频、列表、文件数据
    特征 0xAE23   NOTIFY  Dev→App 机身按键及录音状态消息
"""
from __future__ import annotations

from .bletransport import (  # noqa: F401  兼容导出
    AI08_CHAR_AUDIO,
    AI08_CHAR_CONTROL,
    AI08_CHAR_FILE,
    AI08_CHAR_WRITE,
    AI08_NAME_KEYWORDS,
    AI08_PROFILE,
    AI08_SERVICE_UUID,
    CHAR_NOTIFY_KEY,
    CHAR_NOTIFY_MAIN,
    CHAR_WRITE,
    DEFAULT_CHUNK,
    DEVICE_NAME_KEYWORDS,
    PROFILES,
    PROFILES_BY_KEY,
    QS668_NAME_KEYWORDS,
    QS668_PROFILE,
    SERVICE_UUID,
    BleProfile,
    BleTransport,
    _MTA,
    _describe_ble_error,
    choose_profile,
    _uuid16,
)

# 公开别名（测试与外部代码用 uuid16）
uuid16 = _uuid16

__all__ = [
    "AI08_CHAR_AUDIO", "AI08_CHAR_CONTROL", "AI08_CHAR_FILE", "AI08_CHAR_WRITE",
    "AI08_NAME_KEYWORDS", "AI08_PROFILE", "AI08_SERVICE_UUID", "BleProfile",
    "BleTransport", "CHAR_NOTIFY_KEY", "CHAR_NOTIFY_MAIN", "CHAR_WRITE",
    "DEFAULT_CHUNK", "DEVICE_NAME_KEYWORDS", "PROFILES", "PROFILES_BY_KEY",
    "QS668_NAME_KEYWORDS", "QS668_PROFILE", "SERVICE_UUID", "choose_profile",
    "uuid16",
]
