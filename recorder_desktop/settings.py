"""应用配置：用户目录下的 JSON，带默认值与持久化。"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_NAME = "RecorderDesktop"


def config_dir() -> Path:
    """配置/状态/日志目录；可用 RECORDER_DESKTOP_HOME 覆盖（便携/测试用）。"""
    override = os.environ.get("RECORDER_DESKTOP_HOME")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME


def default_archive_dir() -> str:
    # 默认放 D 盘（本机 C 盘紧张）；不存在则退回用户目录
    d = Path("D:/RecorderArchive")
    return str(
        d
        if d.drive and Path(d.drive + "/").exists()
        else Path.home() / "RecorderArchive"
    )


def default_model_cache_dir() -> str:
    """模型缓存默认目录。

    Windows：沿用 D 盘（本机 C 盘紧张），D 盘不存在时退回 LOCALAPPDATA；
    Linux/macOS：用 XDG 缓存目录（$XDG_CACHE_HOME 或 ~/.cache），避免在
    工作目录里创建一个字面量 ``D:`` 目录。
    """
    if os.name == "nt":
        d = Path("D:/.cache/modelscope/hub")
        try:
            if Path(d.drive + "/").exists():
                return str(d)
        except OSError:
            pass
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home()
        return str(root / "modelscope" / "hub")
    cache = os.environ.get("XDG_CACHE_HOME")
    root = Path(cache) if cache else Path.home() / ".cache"
    return str(root / "modelscope" / "hub")


@dataclass
class AppSettings:
    archive_dir: str = field(default_factory=default_archive_dir)
    model_cache_dir: str = field(default_factory=default_model_cache_dir)
    poll_seconds: int = 3
    language: str = "auto"  # auto / zh / en / ja / ko / yue
    auto_delete: bool = False  # 转写成功后才删除卡内文件（默认关闭，安全优先）
    dry_run: bool = False  # 只识别不动作
    min_free_mb: int = 500  # 目标盘剩余空间不足时暂停导入
    ui_language: str = "zh_CN"  # zh_CN / en_US / ja_JP
    autostart: bool = False  # Windows 开机自启（HKCU Run）
    asr_python: str = ""  # 3.12 ASR worker 解释器；空=自动探测
    # 本地 STT HTTP 服务：监听地址/端口与 Android 连接所用的 Bearer 密钥。
    # 服务不会随应用自动启动，见 SttHost 生命周期。
    stt_bind_host: str = "127.0.0.1"
    stt_port: int = 8765
    stt_api_key: str = ""
    # Ai08 Wi-Fi 快传端点：协议默认 192.168.10.1:22000，允许在设置里覆盖
    bt_tcp_host: str = "192.168.10.1"
    bt_tcp_port: int = 22000
    bt_tcp_bind: str = ""  # 可选：本机在该网段的 IP，强制走录音卡网卡

    @property
    def archive_path(self) -> Path:
        return Path(self.archive_dir)

    @property
    def model_cache_path(self) -> Path:
        return Path(self.model_cache_dir)

    def ensure_dirs(self) -> None:
        self.archive_path.mkdir(parents=True, exist_ok=True)
        self.model_cache_path.mkdir(parents=True, exist_ok=True)

    @classmethod
    def path(cls) -> Path:
        return config_dir() / "config.json"

    @classmethod
    def load(cls) -> AppSettings:
        p = cls.path()
        if not p.is_file():
            s = cls()
            s.save()
            return s
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return cls()
        base = asdict(cls())
        base.update({k: v for k, v in raw.items() if k in base})
        return cls(**base)

    def save(self) -> None:
        p = self.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8"
        )
