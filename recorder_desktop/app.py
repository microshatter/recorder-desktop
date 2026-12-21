"""应用入口：单实例、异常钩子、QApplication 与主窗口。"""
from __future__ import annotations

import logging
import sys

from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from . import i18n
from .logging_setup import close_logging, setup_logging
from .settings import AppSettings
from .ui.main_window import MainWindow

SERVER_NAME = "RecorderDesktop_single_instance"
log = logging.getLogger("recorder_desktop.app")


def _notify_existing() -> bool:
    sock = QLocalSocket()
    sock.connectToServer(SERVER_NAME)
    if not sock.waitForConnected(400):
        return False
    try:
        sock.write(b"show")
        sock.waitForBytesWritten(400)
    finally:
        sock.disconnectFromServer()
    return True


def _install_excepthook() -> None:
    def _hook(exc_type, exc, tb):
        log.exception("未捕获异常：%s", exc)
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _hook


def _on_new_connection(server: QLocalServer, win: MainWindow) -> None:
    while server.hasPendingConnections():
        conn = server.nextPendingConnection()
        if conn is None:
            break
        conn.readAll()
        win.showNormal()
        win.raise_()
        win.activateWindow()
        conn.disconnectFromServer()


def create_app(argv: list[str] | None = None) -> tuple[QApplication, MainWindow | None, QLocalServer | None]:
    setup_logging()
    _install_excepthook()
    app = QApplication(argv or sys.argv)
    app.setApplicationName("RecorderDesktop")
    settings = AppSettings.load()
    settings.ensure_dirs()
    i18n.set_language(settings.ui_language if settings.ui_language in i18n.LANGUAGES else i18n.DEFAULT_LANGUAGE)
    if hasattr(app, "setApplicationDisplayName"):  # Qt 6.10 起为 setDisplayName
        app.setApplicationDisplayName(i18n.tr("window_title"))
    else:
        app.setDisplayName(i18n.tr("window_title"))

    if _notify_existing():
        log.info("检测到已运行的实例，已唤醒主窗口")
        close_logging()
        return app, None, None

    QLocalServer.removeServer(SERVER_NAME)
    server = QLocalServer()
    if not server.listen(SERVER_NAME):
        log.warning("单实例监听失败（继续运行）：%s", server.errorString())
        server = None

    win = MainWindow(settings)
    if server is not None:
        server.newConnection.connect(lambda: _on_new_connection(server, win))
    return app, win, server


def main(argv: list[str] | None = None) -> int:
    app, win, server = create_app(argv)
    if win is None:
        return 0
    win.show()
    try:
        return app.exec()
    finally:
        if server is not None:
            server.close()
        close_logging()
