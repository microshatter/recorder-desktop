"""主窗口：自动导入表格 + 设置 + 日志；后台线程跑流水线。支持 zh_CN/en_US/ja_JP 即时切换。"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import i18n
from ..core.pipeline import AutoPipeline, TaskRecord, TaskStore
from ..core.transcribe import LocalAsr
from ..i18n import tr
from ..logging_setup import log_file_path
from ..qt_i18n import install_qt_translations
from ..settings import AppSettings, config_dir

log = logging.getLogger("recorder_desktop.ui")

COLUMN_KEYS = [
    "col_file",
    "col_size",
    "col_duration",
    "col_status",
    "col_message",
    "col_preview",
]


class PipelineWorker(QObject):
    log_line = Signal(str)
    task_updated = Signal(object)
    card_status = Signal(str)

    def __init__(self, settings: AppSettings):
        super().__init__()
        self.settings = settings
        self._stop = threading.Event()
        self.asr = LocalAsr(settings.model_cache_dir, language=settings.language)
        self.pipeline = AutoPipeline(
            settings,
            self.asr,
            on_log=lambda m: self.log_line.emit(m),
            on_task=lambda t: self.task_updated.emit(t),
        )

    @Slot()
    def run(self) -> None:
        self.log_line.emit(tr("worker_started", seconds=self.settings.poll_seconds))
        while not self._stop.is_set():
            try:
                cards = self.pipeline.volumes()
                if cards:
                    detail = "；".join(f"{c.root}（{len(c.files)}）" for c in cards)
                    self.card_status.emit(tr("sb_card", detail=detail))
                else:
                    self.card_status.emit(tr("sb_no_card"))
                n = self.pipeline.process_once()
                if n:
                    self.log_line.emit(tr("worker_round", count=n))
            except Exception as exc:  # noqa: BLE001
                self.log_line.emit(
                    tr("worker_error", detail=f"{type(exc).__name__}: {exc}")
                )
            self._stop.wait(max(1, int(self.settings.poll_seconds)))

    def stop(self) -> None:
        self._stop.set()


class MainWindow(QMainWindow):
    def __init__(self, settings: AppSettings):
        super().__init__()
        self.settings = settings
        self.settings.ensure_dirs()
        self._log_lines: list[str] = []
        self._thread: QThread | None = None
        self._worker: PipelineWorker | None = None
        self._apply_i18n(self.settings.ui_language)
        self._build_ui()
        self._load_existing_tasks()
        self._start_worker()
        self._make_tray()

    # ---------------- i18n ----------------
    def _apply_i18n(self, lang: str) -> None:
        if lang not in i18n.LANGUAGES:
            lang = i18n.DEFAULT_LANGUAGE
        i18n.set_language(lang)
        self.settings.ui_language = lang
        from PySide6.QtWidgets import QApplication

        install_qt_translations(QApplication.instance(), lang)

    def _rebuild_ui(self) -> None:
        central = self.centralWidget()
        if central is not None:
            central.deleteLater()
        self._build_ui()
        self._load_existing_tasks()
        self._update_tray_menu()
        self.status.showMessage(tr("sb_starting"))

    def _on_language_changed(self) -> None:
        lang = self.cmb_lang.currentData()
        if lang == self.settings.ui_language:
            return
        self._apply_i18n(lang)
        self.settings.save()
        self._rebuild_ui()
        self._append_log(f"[i18n] {i18n.LANGUAGE_LABELS[lang]}")

    # ---------------- UI ----------------
    def _build_ui(self) -> None:
        self.setWindowTitle(tr("window_title"))
        self.resize(1080, 720)
        tabs = QTabWidget(self)
        tabs.addTab(self._build_import_tab(), tr("tab_auto"))
        tabs.addTab(self._build_settings_tab(), tr("tab_settings"))
        tabs.addTab(self._build_log_tab(), tr("tab_log"))
        self.setCentralWidget(tabs)
        self.status = self.statusBar()
        self.status.showMessage(tr("sb_starting"))

    def _build_import_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        bar = QHBoxLayout()
        self.card_label = QLabel(tr("label_detecting"))
        self.card_label.setMinimumWidth(420)
        btn_refresh = QPushButton(tr("btn_scan_now"))
        btn_refresh.clicked.connect(self._scan_now)
        btn_open = QPushButton(tr("btn_open_archive"))
        btn_open.clicked.connect(lambda: self._open_dir(self.settings.archive_path))
        self.chk_auto_delete = QCheckBox(tr("chk_auto_delete"))
        self.chk_auto_delete.setChecked(self.settings.auto_delete)
        self.chk_auto_delete.toggled.connect(self._toggle_auto_delete)
        self.chk_dry = QCheckBox(tr("chk_dry_run"))
        self.chk_dry.setChecked(self.settings.dry_run)
        self.chk_dry.toggled.connect(self._toggle_dry_run)
        bar.addWidget(self.card_label, 1)
        bar.addWidget(btn_refresh)
        bar.addWidget(btn_open)
        bar.addWidget(self.chk_auto_delete)
        bar.addWidget(self.chk_dry)
        v.addLayout(bar)

        self.table = QTableWidget(0, len(COLUMN_KEYS))
        self.table.setHorizontalHeaderLabels([tr(k) for k in COLUMN_KEYS])
        for i in range(5):
            self.table.horizontalHeader().setSectionResizeMode(
                i, QHeaderView.ResizeToContents
            )
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        v.addWidget(self.table, 1)

        hint = QLabel(tr("hint_auto"))
        hint.setWordWrap(True)
        v.addWidget(hint)
        return w

    def _build_settings_tab(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)

        def dir_row(initial: str, caption: str):
            row = QHBoxLayout()
            edit = QLineEdit(initial)
            btn = QPushButton(tr("btn_browse"))
            btn.clicked.connect(lambda: self._pick_dir(edit))
            row.addWidget(edit, 1)
            row.addWidget(btn)
            box = QWidget()
            box.setLayout(row)
            form.addRow(caption, box)
            return edit

        self.ed_archive = dir_row(self.settings.archive_dir, tr("set_archive"))
        self.ed_model = dir_row(self.settings.model_cache_dir, tr("set_model"))

        self.cmb_lang = QComboBox()
        for code, label in i18n.language_labels():
            self.cmb_lang.addItem(label, code)
        idx = self.cmb_lang.findData(self.settings.ui_language)
        self.cmb_lang.setCurrentIndex(max(0, idx))
        self.cmb_lang.currentIndexChanged.connect(self._on_language_changed)
        form.addRow(tr("set_language"), self.cmb_lang)

        self.cmb_asr_lang = QComboBox()
        for code, label in (
            ("auto", "Auto"),
            ("zh", "中文"),
            ("en", "English"),
            ("ja", "日本語"),
            ("ko", "한국어"),
        ):
            self.cmb_asr_lang.addItem(label, code)
        self.cmb_asr_lang.setCurrentIndex(
            max(0, self.cmb_asr_lang.findData(self.settings.language))
        )
        form.addRow("ASR", self.cmb_asr_lang)

        self.spin_poll = QSpinBox()
        self.spin_poll.setRange(1, 60)
        self.spin_poll.setValue(self.settings.poll_seconds)
        form.addRow(tr("set_poll"), self.spin_poll)
        btn_save = QPushButton(tr("btn_save"))
        btn_save.clicked.connect(self._save_settings)
        form.addRow("", btn_save)
        return w

    def _build_log_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        for line in self._log_lines:
            self.log_view.appendPlainText(line)
        v.addWidget(self.log_view, 1)
        row = QHBoxLayout()
        btn_clear = QPushButton(tr("btn_clear"))
        btn_clear.clicked.connect(self.log_view.clear)
        btn_open = QPushButton(tr("btn_open_log"))
        btn_open.clicked.connect(lambda: self._open_dir(log_file_path().parent))
        row.addWidget(btn_clear)
        row.addWidget(btn_open)
        row.addStretch(1)
        v.addLayout(row)
        return w

    # ---------------- worker ----------------
    def _start_worker(self) -> None:
        self._thread = QThread(self)
        self._worker = PipelineWorker(self.settings)
        self._worker.moveToThread(self._thread)
        self._worker.log_line.connect(self._append_log)
        self._worker.task_updated.connect(self._on_task)
        self._worker.card_status.connect(self._on_card_status)
        self._thread.started.connect(self._worker.run)
        self._thread.start()

    def _stop_worker(self) -> None:
        if self._worker:
            self._worker.stop()
        if self._thread:
            self._thread.quit()
            self._thread.wait(4000)

    # ---------------- slots ----------------
    def _append_log(self, line: str) -> None:
        self._log_lines.append(line)
        self.log_view.appendPlainText(line)

    def _on_card_status(self, text: str) -> None:
        self.card_label.setText(text)

    def _on_task(self, rec: TaskRecord) -> None:
        self._upsert_row(rec)

    def _localized_message(self, rec: TaskRecord) -> str:
        if rec.message_key:
            return tr(rec.message_key, detail=rec.message_detail)
        return rec.message

    def _localized_status(self, status: str) -> str:
        key = f"status_{status}"
        text = tr(key)
        return status if text == key else text

    def _upsert_row(self, rec: TaskRecord) -> None:
        row = self._find_row(rec.key)
        if row < 0:
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, QTableWidgetItem())
            self.table.item(row, 0).setData(Qt.UserRole, rec.key)
        dur = f"{rec.duration_s:.1f}s" if rec.duration_s else ""
        values = [
            rec.source_name,
            self._fmt(rec.source_size),
            dur,
            self._localized_status(rec.status),
            self._localized_message(rec),
            (rec.text_preview or "").replace("\n", " "),
        ]
        for col, val in enumerate(values):
            if self.table.item(row, col) is None:
                self.table.setItem(row, col, QTableWidgetItem())
            self.table.item(row, col).setText(val)
        self.table.scrollToBottom()
        self.status.showMessage(
            tr(
                "sb_updated",
                name=rec.source_name,
                status=self._localized_status(rec.status),
            )
        )

    def _find_row(self, key: str) -> int:
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it and it.data(Qt.UserRole) == key:
                return r
        return -1

    @staticmethod
    def _fmt(n: int) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
            n /= 1024
        return f"{n}"

    def _load_existing_tasks(self) -> None:
        store = TaskStore(config_dir() / "state" / "tasks.json")
        for rec in sorted(store.tasks.values(), key=lambda t: t.updated_at):
            self._upsert_row(rec)

    def _scan_now(self) -> None:
        self._append_log(tr("sb_scan_requested"))

    def _toggle_auto_delete(self, checked: bool) -> None:
        if checked:
            ok = QMessageBox.question(
                self,
                tr("confirm_delete_title"),
                tr("confirm_delete_body"),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ok != QMessageBox.Yes:
                self.chk_auto_delete.setChecked(False)
                return
        self.settings.auto_delete = checked
        self.settings.save()
        log.info("auto_delete=%s", checked)

    def _toggle_dry_run(self, checked: bool) -> None:
        self.settings.dry_run = checked
        self.settings.save()
        log.info("dry_run=%s", checked)

    def _save_settings(self) -> None:
        self.settings.archive_dir = self.ed_archive.text().strip()
        self.settings.model_cache_dir = self.ed_model.text().strip()
        self.settings.language = self.cmb_asr_lang.currentData()
        self.settings.poll_seconds = self.spin_poll.value()
        try:
            self.settings.ensure_dirs()
            self.settings.save()
            self._append_log(tr("saved"))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, tr("save_failed"), str(exc))

    def _pick_dir(self, edit: QLineEdit) -> None:
        d = QFileDialog.getExistingDirectory(
            self, tr("btn_browse"), edit.text() or str(Path.home())
        )
        if d:
            edit.setText(d)

    def _open_dir(self, path: Path) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    # ---------------- tray / close ----------------
    def _make_tray(self) -> None:
        pix = QPixmap(32, 32)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setBrush(QColor("#2d6cdf"))
        p.setPen(Qt.NoPen)
        p.drawEllipse(4, 4, 24, 24)
        p.end()
        self.tray = None
        self._tray_menu = None
        try:
            from PySide6.QtWidgets import QSystemTrayIcon

            if QSystemTrayIcon.isSystemTrayAvailable():
                self.tray = QSystemTrayIcon(QIcon(pix), self)
                self.tray.setToolTip(tr("tray_tooltip"))
                self.tray.show()
                self._update_tray_menu()
        except Exception:
            self.tray = None

    def _update_tray_menu(self) -> None:
        if not self.tray:
            return
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        act_show = QAction(tr("tray_show"), self)
        act_show.triggered.connect(self.showNormal)
        act_quit = QAction(tr("tray_quit"), self)
        act_quit.triggered.connect(self.close)
        menu.addAction(act_show)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self._tray_menu = menu

    def closeEvent(self, event) -> None:
        self._stop_worker()
        super().closeEvent(event)
