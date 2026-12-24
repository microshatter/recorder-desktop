"""Qt tab for hosting the local STT endpoint for recorder-android."""

from __future__ import annotations

import logging

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.stt_server import (
    ENDPOINT_PATH,
    STATE_ERROR,
    STATE_RUNNING,
    STATE_STARTING,
    STATE_STOPPED,
    HostStatus,
    RequestRecord,
    SttHost,
    generate_api_key,
    local_ipv4_addresses,
    validate_bind_host,
)
from ..i18n import tr
from ..settings import AppSettings

log = logging.getLogger("recorder_desktop.ui.stt")

MODEL_NAME = "sensevoice"
REQUEST_STYLE = "OpenAI multipart"


class SttServerTab(QWidget):
    """Status/control surface over a long-lived :class:`SttHost`."""

    status_changed = Signal(object)
    request_recorded = Signal(object)

    def __init__(
        self,
        host: SttHost,
        settings: AppSettings,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.host = host
        self.settings = settings
        self._last_status = HostStatus(STATE_STOPPED)
        self._build_ui()
        self.status_changed.connect(self._on_status)
        self.request_recorded.connect(self._refresh_requests)
        self.host.set_callbacks(self._relay_status, self._relay_request)
        self._refresh_requests()
        self._on_status(self.host.status_snapshot())

    def _relay_status(self, status: HostStatus) -> None:
        self.status_changed.emit(status)

    def _relay_request(self, _record: RequestRecord) -> None:
        self.request_recorded.emit(_record)

    # ---------------- construction ----------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        status_row = QHBoxLayout()
        self.lbl_status = QLabel()
        font = self.lbl_status.font()
        font.setBold(True)
        self.lbl_status.setFont(font)
        self.btn_toggle = QPushButton(tr("stt_start"))
        self.btn_toggle.clicked.connect(self._on_toggle)
        status_row.addWidget(self.lbl_status)
        status_row.addStretch(1)
        status_row.addWidget(self.btn_toggle)
        layout.addLayout(status_row)

        self.lbl_detail = QLabel()
        self.lbl_detail.setWordWrap(True)
        layout.addWidget(self.lbl_detail)

        settings_group = QGroupBox(tr("stt_group_settings"))
        form = QFormLayout(settings_group)

        host_row = QHBoxLayout()
        self.cmb_host = QComboBox()
        self.cmb_host.setEditable(True)
        self.cmb_host.setInsertPolicy(QComboBox.NoInsert)
        self.cmb_host.setMinimumWidth(180)
        self._populate_hosts(self.settings.stt_bind_host.strip() or "127.0.0.1")
        self.cmb_host.currentTextChanged.connect(self._update_endpoint)
        self.btn_refresh_hosts = QPushButton(tr("stt_btn_refresh_hosts"))
        self.btn_refresh_hosts.clicked.connect(self._refresh_hosts)
        host_row.addWidget(self.cmb_host, 1)
        host_row.addWidget(self.btn_refresh_hosts)
        host_box = QWidget()
        host_box.setLayout(host_row)
        form.addRow(tr("stt_label_host"), host_box)

        self.spin_port = QSpinBox()
        self.spin_port.setRange(1024, 65535)
        self.spin_port.setValue(max(1024, min(65535, int(self.settings.stt_port))))
        self.spin_port.valueChanged.connect(self._update_endpoint)
        form.addRow(tr("stt_label_port"), self.spin_port)

        key_row = QHBoxLayout()
        self.ed_key = QLineEdit(self._ensure_key())
        self.ed_key.setReadOnly(True)
        self.ed_key.setEchoMode(QLineEdit.Password)
        self.ed_key.setMinimumWidth(220)
        self.chk_show_key = QCheckBox(tr("stt_show_key"))
        self.chk_show_key.toggled.connect(self._on_show_key)
        self.btn_copy_key = QPushButton(tr("stt_btn_copy_key"))
        self.btn_copy_key.clicked.connect(self._copy_key)
        self.btn_rotate_key = QPushButton(tr("stt_btn_rotate_key"))
        self.btn_rotate_key.clicked.connect(self._rotate_key)
        key_row.addWidget(self.ed_key, 1)
        key_row.addWidget(self.chk_show_key)
        key_row.addWidget(self.btn_copy_key)
        key_row.addWidget(self.btn_rotate_key)
        key_box = QWidget()
        key_box.setLayout(key_row)
        form.addRow(tr("stt_label_key"), key_box)
        layout.addWidget(settings_group)

        connect_group = QGroupBox(tr("stt_group_connect"))
        connect_layout = QVBoxLayout(connect_group)
        connect_hint = QLabel(tr("stt_connect_hint"))
        connect_hint.setWordWrap(True)
        connect_layout.addWidget(connect_hint)

        endpoint_row = QHBoxLayout()
        self.ed_endpoint = QLineEdit()
        self.ed_endpoint.setReadOnly(True)
        self.btn_copy_endpoint = QPushButton(tr("stt_btn_copy_endpoint"))
        self.btn_copy_endpoint.clicked.connect(self._copy_endpoint)
        self.btn_copy_all = QPushButton(tr("stt_btn_copy_all"))
        self.btn_copy_all.clicked.connect(self._copy_all)
        endpoint_row.addWidget(self.ed_endpoint, 1)
        endpoint_row.addWidget(self.btn_copy_endpoint)
        endpoint_row.addWidget(self.btn_copy_all)
        form_endpoint = QFormLayout()
        form_endpoint.addRow(tr("stt_label_endpoint"), endpoint_row)
        connect_layout.addLayout(form_endpoint)

        values_row = QHBoxLayout()
        values_row.addWidget(QLabel(f"{tr('stt_label_model')}: {MODEL_NAME}"))
        values_row.addSpacing(24)
        values_row.addWidget(QLabel(f"{tr('stt_label_style')}: {REQUEST_STYLE}"))
        values_row.addStretch(1)
        connect_layout.addLayout(values_row)

        network_hint = QLabel(tr("stt_network_hint"))
        network_hint.setWordWrap(True)
        connect_layout.addWidget(network_hint)
        layout.addWidget(connect_group)

        requests_group = QGroupBox(tr("stt_group_requests"))
        requests_layout = QVBoxLayout(requests_group)
        self.req_table = QTableWidget(0, 5)
        self.req_table.setHorizontalHeaderLabels(
            [
                tr("stt_col_time"),
                tr("stt_col_client"),
                tr("stt_col_file"),
                tr("stt_col_result"),
                tr("stt_col_duration"),
            ]
        )
        header = self.req_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.req_table.verticalHeader().setVisible(False)
        self.req_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.req_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.req_table.setAlternatingRowColors(True)
        requests_layout.addWidget(self.req_table)
        layout.addWidget(requests_group, 1)

        self._update_endpoint()

    # ---------------- settings/connection ----------------
    def _ensure_key(self) -> str:
        key = self.settings.stt_api_key.strip()
        if key:
            return key
        key = generate_api_key()
        self.settings.stt_api_key = key
        try:
            self.settings.save()
        except OSError:
            log.warning("Could not persist generated STT API key", exc_info=True)
        return key

    def _populate_hosts(self, current: str) -> None:
        addresses = local_ipv4_addresses()
        current = current.strip()
        if current and current not in addresses:
            addresses.insert(0, current)
        if not addresses:
            addresses = ["127.0.0.1"]
        self.cmb_host.blockSignals(True)
        self.cmb_host.clear()
        self.cmb_host.addItems(addresses)
        self.cmb_host.setCurrentText(current or addresses[0])
        self.cmb_host.blockSignals(False)
        if hasattr(self, "ed_endpoint"):
            self._update_endpoint()

    def _refresh_hosts(self) -> None:
        self._populate_hosts(self.cmb_host.currentText().strip())

    def _current_endpoint(self) -> str:
        host = self.cmb_host.currentText().strip()
        if not host:
            return ""
        return f"http://{host}:{self.spin_port.value()}{ENDPOINT_PATH}"

    def _update_endpoint(self, *_args) -> None:
        if self._last_status.state == STATE_RUNNING and self._last_status.endpoint:
            self.ed_endpoint.setText(self._last_status.endpoint)
        else:
            self.ed_endpoint.setText(self._current_endpoint())

    def connection_text(self) -> str:
        return "\n".join(
            [
                f"URL: {self.ed_endpoint.text()}",
                f"API Key: {self.ed_key.text()}",
                f"Model: {MODEL_NAME}",
                f"Request style: {REQUEST_STYLE}",
            ]
        )

    # ---------------- actions ----------------
    def _on_toggle(self) -> None:
        state = self._last_status.state
        if state in (STATE_RUNNING, STATE_STARTING):
            self.host.stop(wait=False)
        else:
            self._start()

    def _start(self) -> None:
        host = self.cmb_host.currentText().strip()
        if not validate_bind_host(host):
            self.lbl_detail.setText(tr("stt_err_host"))
            return
        key = self.ed_key.text().strip() or self._ensure_key()
        port = int(self.spin_port.value())
        self.settings.stt_bind_host = host
        self.settings.stt_port = port
        self.settings.stt_api_key = key
        try:
            self.settings.save()
        except OSError:
            log.warning("Could not persist STT server settings", exc_info=True)
        try:
            self.host.start(host, port, key)
        except Exception as exc:  # noqa: BLE001
            self.lbl_detail.setText(tr("stt_err_start", detail=str(exc)))

    def _on_status(self, status: HostStatus) -> None:
        self._last_status = status
        state = status.state
        state_keys = {
            STATE_STOPPED: "stt_state_stopped",
            STATE_STARTING: "stt_state_starting",
            STATE_RUNNING: "stt_state_running",
            STATE_ERROR: "stt_state_error",
        }
        self.lbl_status.setText(tr(state_keys.get(state, "stt_state_stopped")))
        if state == STATE_RUNNING:
            detail = tr("stt_detail_running")
        elif state == STATE_STARTING:
            detail = tr("stt_detail_starting")
        elif state == STATE_ERROR:
            detail = tr("stt_detail_error", detail=status.error)
        else:
            detail = tr("stt_detail_stopped")
        self.lbl_detail.setText(detail)

        editable = state in (STATE_STOPPED, STATE_ERROR)
        self.cmb_host.setEnabled(editable)
        self.spin_port.setEnabled(editable)
        self.btn_refresh_hosts.setEnabled(editable)
        self.btn_rotate_key.setEnabled(editable)
        active = state in (STATE_RUNNING, STATE_STARTING)
        self.btn_toggle.setText(tr("stt_stop") if active else tr("stt_start"))
        self._update_endpoint()

    def _on_show_key(self, checked: bool) -> None:
        self.ed_key.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)

    def _rotate_key(self) -> None:
        if self._last_status.state in (STATE_STARTING, STATE_RUNNING):
            return
        key = generate_api_key()
        self.settings.stt_api_key = key
        try:
            self.settings.save()
        except OSError:
            log.warning("Could not persist rotated STT API key", exc_info=True)
        self.ed_key.setText(key)

    def _copy(self, text: str) -> None:
        QApplication.clipboard().setText(text)

    def _copy_key(self) -> None:
        self._copy(self.ed_key.text())

    def _copy_endpoint(self) -> None:
        self._copy(self.ed_endpoint.text())

    def _copy_all(self) -> None:
        self._copy(self.connection_text())

    # ---------------- requests ----------------
    def _refresh_requests(self, *_args) -> None:
        records = self.host.history_snapshot()[-20:]
        self.req_table.setRowCount(0)
        for record in reversed(records):
            row = self.req_table.rowCount()
            self.req_table.insertRow(row)
            if record.ok:
                result = tr("stt_req_ok", chars=record.chars)
            else:
                result = tr("stt_req_failed", detail=record.error)
            values = [
                record.timestamp,
                record.client,
                record.filename,
                result,
                f"{record.duration_ms} ms",
            ]
            for col, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if col == 3:
                    cell.setToolTip(record.error or result)
                self.req_table.setItem(row, col, cell)
