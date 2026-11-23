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
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import autostart, i18n
from ..core.device_service import DeviceService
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
                cards = self.pipeline.volumes_auto()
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
    devices_found = Signal(object)
    ble_log = Signal(str)
    ble_connected = Signal(str)
    ble_disconnected = Signal(str)
    ble_files = Signal(object)
    ble_progress = Signal(str, int, int)
    ble_downloaded = Signal(str)
    ble_deleted = Signal(str)
    ble_error = Signal(str)
    ble_info = Signal(object)

    def __init__(self, settings: AppSettings):
        super().__init__()
        self.settings = settings
        self.settings.ensure_dirs()
        self.device_service = DeviceService(
            self.settings.archive_path / "bt",
            on_log=lambda m: self.ble_log.emit(m),
            on_devices=lambda d: self.devices_found.emit(d),
            on_connected=lambda d: self.ble_connected.emit(f"{d.name} ({d.address})"),
            on_disconnected=lambda m: self.ble_disconnected.emit(m),
            on_files=lambda f: self.ble_files.emit(f),
            on_progress=lambda n, done, total: self.ble_progress.emit(n, done, total),
            on_downloaded=lambda path: self.ble_downloaded.emit(path),
            on_deleted=lambda name: self.ble_deleted.emit(name),
            on_error=lambda m: self.ble_error.emit(m),
            on_info=lambda i: self.ble_info.emit(i),
        )
        for sig, slot in ((self.devices_found, self._on_ble_devices),
                          (self.ble_log, self._append_log),
                          (self.ble_connected, self._on_ble_connected),
                          (self.ble_disconnected, self._on_ble_disconnected),
                          (self.ble_files, self._on_ble_files),
                          (self.ble_progress, self._on_ble_progress),
                          (self.ble_downloaded, self._on_ble_downloaded),
                          (self.ble_deleted, self._on_ble_deleted),
                          (self.ble_error, self._on_ble_error),
                          (self.ble_info, self._on_ble_info)):
            sig.connect(slot)
        self._log_lines: list[str] = []
        self._quitting = False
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
        tabs.addTab(self._build_ble_tab(), tr("tab_ble"))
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

        self.chk_autostart = QCheckBox(tr("set_autostart"))
        self.chk_autostart.setChecked(self.settings.autostart)
        form.addRow("", self.chk_autostart)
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
            want_autostart = self.chk_autostart.isChecked()
            if want_autostart != self.settings.autostart:
                if autostart.set_enabled(want_autostart):
                    self.settings.autostart = want_autostart
                else:
                    QMessageBox.warning(self, tr("save_failed"), tr("autostart_failed"))
                    self.chk_autostart.setChecked(self.settings.autostart)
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

    # ---------------- 蓝牙（BLE） ----------------
    def _build_ble_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        row = QHBoxLayout()
        self.ble_status = QLabel(tr("ble_status_idle"))
        self.ble_status.setMinimumWidth(220)
        btn_scan = QPushButton(tr("ble_scan"))
        btn_scan.clicked.connect(self._ble_scan)
        self.ble_combo = QComboBox()
        self.ble_combo.setMinimumWidth(240)
        btn_conn = QPushButton(tr("ble_connect"))
        btn_conn.clicked.connect(self._ble_connect)
        btn_pair = QPushButton(tr("ble_pair"))
        btn_pair.setToolTip(tr("ble_pair_tip"))
        btn_pair.clicked.connect(self._ble_pair)
        btn_disc = QPushButton(tr("ble_disconnect"))
        btn_disc.clicked.connect(self._ble_disconnect)
        btn_refresh = QPushButton(tr("ble_refresh"))
        btn_refresh.clicked.connect(self._ble_refresh)
        row.addWidget(self.ble_status, 1)
        row.addWidget(btn_scan)
        row.addWidget(self.ble_combo)
        row.addWidget(btn_conn)
        row.addWidget(btn_pair)
        row.addWidget(btn_disc)
        row.addWidget(btn_refresh)
        v.addLayout(row)

        self.ble_info_label = QLabel("")
        v.addWidget(self.ble_info_label)

        self.ble_table = QTableWidget(0, 3)
        self.ble_table.setHorizontalHeaderLabels(
            [tr("ble_col_name"), tr("ble_col_size"), tr("ble_col_duration")])
        self.ble_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.ble_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.ble_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.ble_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.ble_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        v.addWidget(self.ble_table, 1)

        row2 = QHBoxLayout()
        btn_dl = QPushButton(tr("ble_download_sel"))
        btn_dl.clicked.connect(self._ble_download)
        btn_del = QPushButton(tr("ble_delete_sel"))
        btn_del.clicked.connect(self._ble_delete)
        self.ble_progress_bar = QProgressBar()
        self.ble_progress_bar.setRange(0, 100)
        self.ble_progress_bar.setValue(0)
        row2.addWidget(btn_dl)
        row2.addWidget(btn_del)
        row2.addWidget(self.ble_progress_bar, 1)
        v.addLayout(row2)

        note = QLabel(tr("ble_note"))
        note.setWordWrap(True)
        v.addWidget(note)
        self._ble_files = []
        return w

    def _ble_selected_rows(self) -> list[int]:
        return sorted({i.row() for i in self.ble_table.selectedIndexes()})

    @Slot()
    def _ble_scan(self) -> None:
        self.ble_status.setText(tr("ble_scanning"))
        self.device_service.scan(6.0)

    @Slot()
    def _ble_connect(self) -> None:
        self.device_service.connect(self.ble_combo.currentIndex())

    @Slot()
    def _ble_pair(self) -> None:
        self.device_service.pair(self.ble_combo.currentIndex())

    @Slot()
    def _ble_disconnect(self) -> None:
        self.device_service.disconnect()

    @Slot()
    def _ble_refresh(self) -> None:
        self.device_service.list_files()

    def _on_ble_devices(self, infos) -> None:
        self.ble_combo.clear()
        for d in infos:
            self.ble_combo.addItem(f"{d.name} ({d.address})")
        if not infos:
            self.ble_status.setText(tr("ble_device_none"))
        self._append_log(f"BLE 扫描到 {len(infos)} 个设备")

    def _on_ble_connected(self, text: str) -> None:
        self.ble_status.setText(tr("ble_connected"))
        self._append_log(f"BLE {tr('ble_connected')}: {text}")

    def _on_ble_disconnected(self, text: str) -> None:
        self.ble_status.setText(tr("ble_disconnected"))
        self._append_log(f"BLE {text}")

    def _on_ble_info(self, info) -> None:
        def fmt(v):
            if isinstance(v, (list, tuple)) and len(v) == 2:
                try:
                    return f"{self._fmt(int(v[0]))}/{self._fmt(int(v[1]))}"
                except (TypeError, ValueError):
                    return str(v)
            return str(v)

        parts = [f"{tr('ble_battery')}: {info.get('battery')}",
                 f"{tr('ble_capacity')}: {fmt(info.get('capacity'))}",
                 f"{tr('ble_version')}: {info.get('version')}"]
        self.ble_info_label.setText("  |  ".join(parts))

    def _on_ble_files(self, files) -> None:
        self._ble_files = list(files)
        self.ble_table.setRowCount(0)
        for f in files:
            row = self.ble_table.rowCount()
            self.ble_table.insertRow(row)
            self.ble_table.setItem(row, 0, QTableWidgetItem(f.name))
            self.ble_table.setItem(row, 1, QTableWidgetItem(self._fmt(f.size)))
            self.ble_table.setItem(row, 2, QTableWidgetItem(f"{f.duration}s"))
        self._append_log(f"BLE 列表：{len(files)} 个文件")

    def _on_ble_progress(self, name: str, done: int, total: int) -> None:
        self.ble_progress_bar.setValue(int(done * 100 / total) if total else 0)
        self.ble_status.setText(f"{name} {done}/{total}")

    def _on_ble_downloaded(self, path: str) -> None:
        self.ble_progress_bar.setValue(100)
        self._append_log(f"{tr('ble_downloaded')}: {path}")

    def _on_ble_deleted(self, name: str) -> None:
        self._append_log(f"{tr('ble_deleted')}: {name}")

    def _on_ble_error(self, msg: str) -> None:
        self._append_log(f"BLE 错误：{msg}")
        self.ble_status.setText(msg[:80])

    @Slot()
    def _ble_download(self) -> None:
        rows = self._ble_selected_rows()
        if not rows:
            return
        self.ble_progress_bar.setValue(0)
        self.device_service.download(rows)

    @Slot()
    def _ble_delete(self) -> None:
        rows = self._ble_selected_rows()
        if not rows:
            return
        ok = QMessageBox.question(self, tr("ble_confirm_delete_title"),
                                  tr("ble_confirm_delete_body"),
                                  QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ok == QMessageBox.Yes:
            self.device_service.delete(rows)

    # ---------------- tray / close ----------------
    def _show_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit_from_tray(self) -> None:
        self._quitting = True
        self.close()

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
                self.tray.activated.connect(
                    lambda reason: self._show_window()
                    if reason == QSystemTrayIcon.DoubleClick else None)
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
        act_show.triggered.connect(self._show_window)
        act_quit = QAction(tr("tray_quit"), self)
        act_quit.triggered.connect(self._quit_from_tray)
        menu.addAction(act_show)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self._tray_menu = menu

    def closeEvent(self, event) -> None:
        if self.tray is not None and not self._quitting:
            self.hide()
            event.ignore()
            self._append_log(tr("minimized_to_tray"))
            return
        self.device_service.shutdown()
        self._stop_worker()
        super().closeEvent(event)
