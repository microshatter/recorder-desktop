"""Offscreen tests for the desktop STT Server tab."""

from __future__ import annotations

import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication, QLineEdit
except ImportError:  # pragma: no cover - CI without Qt skips these tests
    QApplication = None  # type: ignore[assignment,misc]
    QLineEdit = None  # type: ignore[assignment,misc]


class FakeAsr:
    def preload(self) -> None:
        pass

    def transcribe(self, path: Path, *, language: str | None = None) -> dict:
        return {"text": "ok"}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@unittest.skipIf(QApplication is None, "PySide6 未安装")
class SttServerTabTest(unittest.TestCase):
    app = None  # type: ignore[var-annotated]

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        from recorder_desktop import i18n
        from recorder_desktop.core.stt_server import SttHost
        from recorder_desktop.settings import AppSettings
        from recorder_desktop.ui.stt_server_tab import SttServerTab

        i18n.set_language("zh_CN")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(
            os.environ, {"RECORDER_DESKTOP_HOME": self.tmp.name}
        )
        env.start()
        self.addCleanup(env.stop)
        self.port = free_port()
        self.settings = AppSettings(
            archive_dir=str(Path(self.tmp.name) / "archive"),
            model_cache_dir=str(Path(self.tmp.name) / "models"),
            stt_bind_host="127.0.0.1",
            stt_port=self.port,
            stt_api_key="initial-key",
        )
        self.host = SttHost(FakeAsr())
        self.tab = SttServerTab(self.host, self.settings)
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        self.host.stop(wait=True)
        self.tab.deleteLater()
        self.app.processEvents()

    def wait_ui(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.02)
        self.app.processEvents()
        return bool(predicate())

    def test_initial_state_and_invalid_host_stays_stopped(self) -> None:
        from recorder_desktop.core.stt_server import STATE_STOPPED
        from recorder_desktop.i18n import tr

        self.assertEqual(self.tab.lbl_status.text(), tr("stt_state_stopped"))
        self.assertEqual(self.tab.btn_toggle.text(), tr("stt_start"))
        self.assertEqual(self.tab.ed_key.echoMode(), QLineEdit.Password)
        self.assertTrue(self.tab.cmb_host.isEnabled())
        self.assertEqual(
            self.tab.ed_endpoint.text(),
            f"http://127.0.0.1:{self.port}/v1/audio/transcriptions",
        )

        self.tab.cmb_host.setCurrentText("0.0.0.0")
        self.tab._on_toggle()
        self.assertEqual(self.tab.lbl_detail.text(), tr("stt_err_host"))
        self.assertEqual(self.host.status_snapshot().state, STATE_STOPPED)

    def test_start_stop_updates_controls_and_key_rotation(self) -> None:
        from recorder_desktop.core.stt_server import STATE_RUNNING, STATE_STOPPED
        from recorder_desktop.i18n import tr
        from recorder_desktop.settings import AppSettings

        self.tab._on_toggle()
        self.assertTrue(
            self.wait_ui(
                lambda: self.host.status_snapshot().state == STATE_RUNNING
            )
        )
        self.assertTrue(
            self.wait_ui(lambda: self.tab.lbl_status.text() == tr("stt_state_running"))
        )
        self.assertEqual(self.tab.btn_toggle.text(), tr("stt_stop"))
        self.assertFalse(self.tab.cmb_host.isEnabled())
        self.assertFalse(self.tab.spin_port.isEnabled())
        self.assertFalse(self.tab.btn_rotate_key.isEnabled())
        self.assertEqual(self.tab.ed_endpoint.text(), self.host.status_snapshot().endpoint)
        self.tab._rotate_key()
        self.assertEqual(self.tab.ed_key.text(), "initial-key")

        self.tab._on_toggle()
        self.assertTrue(
            self.wait_ui(lambda: self.host.status_snapshot().state == STATE_STOPPED)
        )
        self.assertTrue(
            self.wait_ui(lambda: self.tab.lbl_status.text() == tr("stt_state_stopped"))
        )
        self.assertEqual(self.tab.btn_toggle.text(), tr("stt_start"))
        self.assertTrue(self.tab.cmb_host.isEnabled())
        self.assertTrue(self.tab.spin_port.isEnabled())
        self.assertTrue(self.tab.btn_rotate_key.isEnabled())

        self.tab._rotate_key()
        new_key = self.tab.ed_key.text()
        self.assertNotEqual(new_key, "initial-key")
        self.assertEqual(self.settings.stt_api_key, new_key)
        loaded = AppSettings.load()
        self.assertEqual(loaded.stt_api_key, new_key)
        self.assertEqual(loaded.stt_bind_host, "127.0.0.1")
        self.assertEqual(loaded.stt_port, self.port)

        info = self.tab.connection_text()
        self.assertIn("Model: sensevoice", info)
        self.assertIn("Request style: OpenAI multipart", info)
        self.assertIn(f"API Key: {new_key}", info)
        self.assertIn(
            f"URL: http://127.0.0.1:{self.port}/v1/audio/transcriptions", info
        )

    def test_request_history_rows(self) -> None:
        from recorder_desktop.core.stt_server import RequestRecord

        self.host._publish_request(
            RequestRecord("10:00:00", "192.168.1.7", "a.wav", 200, True, 123, chars=4)
        )
        self.host._publish_request(
            RequestRecord(
                "10:00:01", "192.168.1.7", "b.wav", 500, False, 50, error="boom"
            )
        )
        self.app.processEvents()
        self.assertEqual(self.tab.req_table.rowCount(), 2)
        self.assertEqual(self.tab.req_table.item(0, 2).text(), "b.wav")
        self.assertIn("boom", self.tab.req_table.item(0, 3).text())
        self.assertEqual(self.tab.req_table.item(1, 2).text(), "a.wav")
        self.assertIn("4", self.tab.req_table.item(1, 3).text())
        self.assertEqual(self.tab.req_table.item(1, 4).text(), "123 ms")

    def test_show_key_toggles_echo_mode_and_copy_text(self) -> None:
        self.tab.chk_show_key.setChecked(True)
        self.assertEqual(self.tab.ed_key.echoMode(), QLineEdit.Normal)
        self.tab.chk_show_key.setChecked(False)
        self.assertEqual(self.tab.ed_key.echoMode(), QLineEdit.Password)


if __name__ == "__main__":
    unittest.main()
