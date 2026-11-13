"""界面与系统对话框的翻译安装（Qt 标准按钮用 qtbase 翻译，本应用字符串用 i18n.tr）。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QTranslator

_QT_LANG = {"zh_CN": "zh_CN", "en_US": "en", "ja_JP": "ja"}


def install_qt_translations(app, language: str) -> QTranslator | None:
    """加载 qtbase_<lang>.qm，让 QMessageBox 等标准控件跟随界面语言。"""
    code = _QT_LANG.get(language)
    if not code:
        return None
    import PySide6

    candidates = [
        QLibraryInfo.path(QLibraryInfo.TranslationsPath),
        str(Path(PySide6.__file__).parent / "translations"),
    ]
    for base in candidates:
        t = QTranslator(app)
        if t.load(f"qtbase_{code}", base):
            old = getattr(app, "_app_qt_translator", None)
            app.installTranslator(t)
            app._app_qt_translator = t  # 保持引用，避免被回收
            if old is not None:
                app.removeTranslator(old)
            return t
    return None
