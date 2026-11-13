"""日志：loguru 作为统一后端（滚动文件 + 控制台），并接管标准库 logging。

- 业务代码继续用 `logging.getLogger("recorder_desktop...")`，经 InterceptHandler 进入 loguru；
- 文件：`%LOCALAPPDATA%/RecorderDesktop/logs/app.log`（2 MB 滚动、保留 3 份、UTF-8）；
- 控制台：stderr；UI 的“日志”页仍通过流水线回调实时显示。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from loguru import logger

from .settings import config_dir

LOGGER_NAME = "recorder_desktop"  # 兼容旧调用
_configured = False


class _InterceptHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame, depth = logging.currentframe(), 2
        while frame is not None and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


def setup_logging(level: int = logging.INFO):
    global _configured
    log_dir = config_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    if not _configured:
        logger.remove()
        logger.add(sys.stderr, level=level,
                   format="<green>{time:HH:mm:ss}</green> {level: <7} {message}")
        logger.add(
            log_dir / "app.log",
            level=level,
            rotation="2 MB",
            retention=3,
            encoding="utf-8",
            enqueue=True,
            backtrace=False,
            diagnose=False,
            format="{time:YYYY-MM-DD HH:mm:ss} {level: <7} {message}",
        )
        handler = _InterceptHandler()
        root = logging.getLogger()
        root.handlers[:] = [handler]
        root.setLevel(level)
        _configured = True
    return logger


def log_file_path() -> Path:
    return config_dir() / "logs" / "app.log"


def close_logging() -> None:
    global _configured
    try:
        logger.complete()
    finally:
        logger.remove()
        _configured = False
