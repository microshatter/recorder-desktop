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
from ..core.stt_server import SttHost
from ..core.transcribe import LocalAsr
from ..i18n import tr
from ..logging_setup import log_file_path
from ..qt_i18n import install_qt_translations
from ..settings import AppSettings, config_dir
from .stt_server_tab import SttServerTab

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

    def __init__(self, settings: AppSettings, asr: LocalAsr | None = None):
        super().__init__()
        self.settings = settings
        self._stop = threading.Event()
        self.asr = asr or LocalAsr(settings.model_cache_dir, language=settings.language)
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
    ble_connected = Signal(object)  # DeviceInfo
    ble_disconnected = Signal(str)
    ble_files = Signal(object)
    ble_progress = Signal(str, int, int)
    ble_downloaded = Signal(str)
    ble_deleted = Signal(str)
    ble_error = Signal(str)
    ble_info = Signal(object)  # CardStatus / Qs668 信息对象
    ble_recording = Signal(str)

    def __init__(self, settings: AppSettings):
        super().__init__()
        self.settings = settings
        self.settings.ensure_dirs()
        # One inference owner is shared by USB auto-import and the HTTP STT
        # server.  LocalAsr serializes access to FunASR's module-level models.
        self.asr = LocalAsr(settings.model_cache_dir, language=settings.language)
        self.stt_host = SttHost(self.asr)
        self.device_service = DeviceService(
            self.settings.archive_path / "bt",
            on_log=lambda m: self.ble_log.emit(m),
            on_devices=lambda d: self.devices_found.emit(d),
            on_connected=lambda d: self.ble_connected.emit(d),
            on_disconnected=lambda m: self.ble_disconnected.emit(m),
            on_files=lambda f: self.ble_files.emit(f),
            on_progress=lambda n, done, total: self.ble_progress.emit(n, done, total),
            on_downloaded=lambda path: self.ble_downloaded.emit(path),
            on_deleted=lambda name: self.ble_deleted.emit(name),
            on_error=lambda m: self.ble_error.emit(m),
            on_info=lambda i: self.ble_info.emit(i),
            on_recording=lambda k: self.ble_recording.emit(k),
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
                          (self.ble_info, self._on_ble_info),
                          (self.ble_recording, self._on_ble_recording)):
            sig.connect(slot)
        self._log_lines: list[str] = []
        self._model_key = ""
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
        self.stt_tab = SttServerTab(self.stt_host, self.settings)
        tabs.addTab(self.stt_tab, tr("tab_stt"))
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
        self._worker = PipelineWorker(self.settings, self.asr)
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
        self.ble_info_label.setWordWrap(True)
        v.addWidget(self.ble_info_label)

        # 录音控制（Ai08 才显示；QS668 固件不支持 App 侧录音控制）
        self.ble_rec_bar = QWidget()
        rec_row = QHBoxLayout(self.ble_rec_bar)
        rec_row.setContentsMargins(0, 0, 0, 0)
        rec_row.addWidget(QLabel(tr("ble_recording_controls")))
        for key, action in (("ble_rec_start", "start"), ("ble_rec_pause", "pause"),
                            ("ble_rec_resume", "resume"), ("ble_rec_stop", "stop")):
            btn = QPushButton(tr(key))
            btn.clicked.connect(lambda _=False, a=action: self._ble_record(a))
            rec_row.addWidget(btn)
        rec_row.addStretch(1)
        self.ble_rec_bar.setVisible(False)
        v.addWidget(self.ble_rec_bar)

        # Wi-Fi 快传区（默认隐藏，识别为 Ai08 后显示）
        self.ble_wifi_box = QWidget()
        wifi_v = QVBoxLayout(self.ble_wifi_box)
        wifi_v.setContentsMargins(0, 0, 0, 0)
        wifi_row = QHBoxLayout()
        wifi_row.addWidget(QLabel(tr("ble_wifi_group")))
        btn_hot_on = QPushButton(tr("ble_hotspot_on"))
        btn_hot_on.clicked.connect(lambda: self.device_service.set_hotspot(True))
        btn_hot_off = QPushButton(tr("ble_hotspot_off"))
        btn_hot_off.clicked.connect(lambda: self.device_service.set_hotspot(False))
        wifi_row.addWidget(btn_hot_on)
        wifi_row.addWidget(btn_hot_off)
        wifi_row.addStretch(1)
        wifi_v.addLayout(wifi_row)

        tcp_row = QHBoxLayout()
        tcp_row.addWidget(QLabel(tr("ble_tcp_host")))
        self.ed_tcp_host = QLineEdit(self.settings.bt_tcp_host)
        self.ed_tcp_host.setMaximumWidth(160)
        tcp_row.addWidget(self.ed_tcp_host)
        tcp_row.addWidget(QLabel(tr("ble_tcp_port")))
        self.spin_tcp_port = QSpinBox()
        self.spin_tcp_port.setRange(1, 65535)
        self.spin_tcp_port.setValue(self.settings.bt_tcp_port)
        tcp_row.addWidget(self.spin_tcp_port)
        tcp_row.addWidget(QLabel(tr("ble_bind")))
        self.ed_tcp_bind = QLineEdit(self.settings.bt_tcp_bind)
        self.ed_tcp_bind.setMaximumWidth(160)
        tcp_row.addWidget(self.ed_tcp_bind)
        btn_apply = QPushButton(tr("ble_apply_tcp"))
        btn_apply.clicked.connect(self._ble_apply_tcp)
        tcp_row.addWidget(btn_apply)
        tcp_row.addStretch(1)
        wifi_v.addLayout(tcp_row)

        hint = QLabel(tr("ble_wifi_note"))
        hint.setWordWrap(True)
        wifi_v.addWidget(hint)
        self.ble_wifi_box.setVisible(False)
        v.addWidget(self.ble_wifi_box)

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
        self.btn_dl = QPushButton(tr("ble_download_sel"))
        self.btn_dl.clicked.connect(self._ble_download)
        self.btn_wifi_dl = QPushButton(tr("ble_wifi_download"))
        self.btn_wifi_dl.setVisible(False)
        self.btn_wifi_dl.clicked.connect(self._ble_download_wifi)
        btn_del = QPushButton(tr("ble_delete_sel"))
        btn_del.clicked.connect(self._ble_delete)
        self.ble_progress_bar = QProgressBar()
        self.ble_progress_bar.setRange(0, 100)
        self.ble_progress_bar.setValue(0)
        row2.addWidget(self.btn_dl)
        row2.addWidget(self.btn_wifi_dl)
        row2.addWidget(btn_del)
        row2.addWidget(self.ble_progress_bar, 1)
        v.addLayout(row2)

        note = QLabel(tr("ble_note"))
        note.setWordWrap(True)
        v.addWidget(note)
        wifi_hint = QLabel(tr("ble_wifi_hint"))
        wifi_hint.setWordWrap(True)
        v.addWidget(wifi_hint)
        self._ble_files = []
        return w

    def _set_model_ui(self, model_key: str) -> None:
        """按卡型显示/隐藏录音控制与 Wi-Fi 快传。"""
        self._model_key = model_key
        is_ai08 = model_key == "ai08"
        self.ble_rec_bar.setVisible(is_ai08)
        self.ble_wifi_box.setVisible(is_ai08)
        self.btn_wifi_dl.setVisible(is_ai08)
        self.btn_dl.setVisible(not is_ai08)

    def _ble_apply_tcp(self) -> None:
        host = self.ed_tcp_host.text().strip() or "192.168.10.1"
        port = self.spin_tcp_port.value()
        bind = self.ed_tcp_bind.text().strip()
        self.settings.bt_tcp_host = host
        self.settings.bt_tcp_port = port
        self.settings.bt_tcp_bind = bind
        self.settings.save()
        self.device_service.configure_tcp(host, port, bind)

    def _ble_record(self, action: str) -> None:
        self.device_service.record_action(action)

    @Slot()
    def _ble_download_wifi(self) -> None:
        rows = self._ble_selected_rows()
        if not rows:
            return
        self.ble_progress_bar.setValue(0)
        self.device_service.download_wifi(rows)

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

    def _on_ble_connected(self, dev) -> None:
        text = f"{getattr(dev, 'name', '')} ({getattr(dev, 'address', '')})"
        self.ble_status.setText(tr("ble_connected"))
        self._set_model_ui(getattr(dev, "model", "") or "qs668")
        self._append_log(f"BLE {tr('ble_connected')}: {text}"
                         f" · {getattr(dev, 'model_label', '') or 'QS668 / CB08'}")
        if getattr(dev, "serial", ""):
            self._append_log(f"{tr('ble_serial')}: {dev.serial}"
                             f"  {tr('ble_mac')}: {getattr(dev, 'mac', '')}")

    def _on_ble_disconnected(self, text: str) -> None:
        self.ble_status.setText(tr("ble_disconnected"))
        self._append_log(f"BLE {text}")

    def _on_ble_info(self, info) -> None:
        status = getattr(info, "status", None)
        if status is not None:
            self._render_card_status(status)
            return
        # 极端兼容：早期实现曾回调 dict；非 dict 直接忽略，避免界面崩在设备数据上
        getter = getattr(info, "get", None)
        if getter is None:
            self._append_log(f"未识别的设备信息：{info!r}")
            return

        def fmt(v):
            if isinstance(v, (list, tuple)) and len(v) == 2:
                try:
                    return f"{self._fmt(int(v[0]))}/{self._fmt(int(v[1]))}"
                except (TypeError, ValueError):
                    return str(v)
            return str(v)

        parts = [f"{tr('ble_battery')}: {getter('battery')}",
                 f"{tr('ble_capacity')}: {fmt(getter('capacity'))}",
                 f"{tr('ble_version')}: {getter('version')}"]
        self.ble_info_label.setText("  |  ".join(parts))

    def _render_card_status(self, status) -> None:
        model = (getattr(status, "model_label", "") or
                 (tr("ble_model_unknown") if not self._model_key else self._model_key))
        parts = [f"{tr('ble_model')}: {model}"]
        if status.battery is not None:
            parts.append(f"{tr('ble_battery')}: {status.battery}%")
        if status.used_bytes is not None or status.free_bytes is not None:
            parts.append(f"{tr('ble_used')}: {self._fmt(status.used_bytes or 0)}"
                         f" / {tr('ble_free')}: {self._fmt(status.free_bytes or 0)}")
        if getattr(status, "state_key", ""):
            parts.append(f"{tr('ble_state')}: {tr(status.state_key)}")
        identity = getattr(status, "identity", None)
        if identity is not None and getattr(identity, "serial_display", ""):
            parts.append(f"{tr('ble_serial')}: {identity.serial_display}")
        if getattr(status, "serial", ""):
            parts.append(f"{tr('ble_serial')}: {status.serial}")
        if getattr(status, "firmware", ""):
            parts.append(f"{tr('ble_version')}: {status.firmware}")
        self.ble_info_label.setText("  |  ".join(parts))

    def _on_ble_recording(self, action: str) -> None:
        key = {"start": "ai08_rec_started", "stop": "ai08_rec_stopped",
               "pause": "ai08_rec_paused", "resume": "ai08_rec_resumed"}.get(action)
        if key:
            self._append_log(tr(key))

    def _on_ble_files(self, files) -> None:
        self._ble_files = list(files)
        self.ble_table.setRowCount(0)
        for f in files:
            row = self.ble_table.rowCount()
            self.ble_table.insertRow(row)
            self.ble_table.setItem(
                row, 0, QTableWidgetItem(getattr(f, "display", "") or f.name))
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
        if self._model_key == "ai08":
            # Ai08 的 BLE 文件通道协议未实测，引导走 Wi-Fi，避免产出坏文件
            self._append_log(tr("ble_ble_unsupported"))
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
        self.stt_host.stop(wait=True)
        self.device_service.shutdown()
        self._stop_worker()
        super().closeEvent(event)
