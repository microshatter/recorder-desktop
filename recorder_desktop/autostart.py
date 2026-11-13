"""开机自启（Windows HKCU Run 键）；非 Windows 或权限不足时安全降级。"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

log = logging.getLogger("recorder_desktop.autostart")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_NAME = "RecorderDesktop"


def _command() -> str:
    if getattr(sys, "frozen", False):  # PyInstaller onedir/onefile
        return f'"{sys.executable}"'
    entry = Path(sys.argv[0]).resolve()
    return f'"{sys.executable}" "{entry}"'


def _winreg():
    if sys.platform != "win32":
        return None
    try:
        import winreg
        return winreg
    except Exception:  # noqa: BLE001
        return None


def is_enabled(registry=None) -> bool:
    reg = registry or _winreg()
    if reg is None:
        return False
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = reg.QueryValueEx(key, APP_NAME)
            return bool(value)
    except OSError:
        return False
    except Exception:  # noqa: BLE001
        return False


def set_enabled(enabled: bool, registry=None) -> bool:
    """写入/删除 HKCU Run 项；返回是否成功。"""
    reg = registry or _winreg()
    if reg is None:
        log.info("当前平台不支持开机自启")
        return False
    try:
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
            if enabled:
                reg.SetValueEx(key, APP_NAME, 0, reg.REG_SZ, _command())
                log.info("已设置开机自启：%s", _command())
            else:
                try:
                    reg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
                log.info("已取消开机自启")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("设置开机自启失败：%s", exc)
        return False
