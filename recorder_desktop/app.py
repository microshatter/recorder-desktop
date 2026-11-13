"""应用入口：创建 QApplication 与主窗口。"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from . import i18n
from .logging_setup import setup_logging
from .settings import AppSettings
from .ui.main_window import MainWindow


def create_app(argv: list[str] | None = None) -> tuple[QApplication, MainWindow]:
    setup_logging()
    app = QApplication(argv or sys.argv)
    app.setApplicationName("RecorderDesktop")
    settings = AppSettings.load()
    settings.ensure_dirs()
    i18n.set_language(
        settings.ui_language
        if settings.ui_language in i18n.LANGUAGES
        else i18n.DEFAULT_LANGUAGE
    )
    app.setApplicationDisplayName(i18n.tr("window_title"))
    win = MainWindow(settings)
    return app, win


def main(argv: list[str] | None = None) -> int:
    app, win = create_app(argv)
    win.show()
    return app.exec()
