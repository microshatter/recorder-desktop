"""界面与系统对话框的翻译安装（Qt 标准按钮用 qtbase 翻译，本应用字符串用 i18n.tr）。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QTranslator

_QT_LANG = {"zh_CN": "zh_CN", "en_US": "en", "ja_JP": "ja"}


def _translations_path() -> str:
    """Qt 6.9 起 QLibraryInfo.TranslationsPath 改名 TranslationsDirectory。"""
    for attr in ("TranslationsPath", "TranslationsDirectory"):
        try:
            return QLibraryInfo.path(getattr(QLibraryInfo.LibraryPath, attr))
        except (AttributeError, TypeError, KeyError):
            continue
    return ""


def install_qt_translations(app, language: str) -> QTranslator | None:
    """加载 qtbase_<lang>.qm，让 QMessageBox 等标准控件跟随界面语言。"""
    code = _QT_LANG.get(language)
    if not code:
        return None
    import PySide6

    candidates = [
        _translations_path(),
        str(Path(PySide6.__file__).parent / "translations"),
    ]
    for base in dict.fromkeys(c for c in candidates if c):
        t = QTranslator(app)
        if t.load(f"qtbase_{code}", base):
            old = getattr(app, "_app_qt_translator", None)
            app.installTranslator(t)
            app._app_qt_translator = t  # 保持引用，避免被回收
            if old is not None:
                app.removeTranslator(old)
            return t
    return None
