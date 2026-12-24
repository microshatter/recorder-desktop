"""界面冒烟测试：离屏构造主窗口，验证卡型切换只露出对应模块。

不连真设备——只调用槽函数模拟 DeviceService 的回调，
确认「Ai08 显示录音控制 + Wi-Fi 快传，QS668 只显示 BLE 下载」。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
except ImportError:  # 打包机 / CI 未装 PySide6 时跳过
    QApplication = None  # type: ignore[assignment]


@unittest.skipIf(QApplication is None, "PySide6 未安装")
class MainWindowSmokeTest(unittest.TestCase):
    app = None  # type: ignore[var-annotated]

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        from recorder_desktop.settings import AppSettings
        from recorder_desktop.ui.main_window import MainWindow

        self.tmp = tempfile.TemporaryDirectory()
        self.settings = AppSettings()
        # 默认值是 D:\.cache\modelscope\hub，构造时会 ensure_dirs()，测试里改到临时目录
        self.settings.archive_dir = str(Path(self.tmp.name) / "archive")
        self.settings.model_cache_dir = str(Path(self.tmp.name) / "models")
        # 不写真实用户配置（%LOCALAPPDATA%\RecorderDesktop\config.json）
        self.saved = 0

        def _fake_save() -> None:
            self.saved += 1

        self.settings.save = _fake_save  # type: ignore[method-assign]
        self.win = MainWindow(self.settings)

    def tearDown(self) -> None:
        try:
            self.win.stt_host.stop(wait=True)
            self.win.device_service.shutdown()
        except Exception:  # noqa: BLE001
            pass
        self.win.deleteLater()
        self.tmp.cleanup()

    def test_default_hides_ai08_only_widgets(self) -> None:
        # 窗口未 show()，"isVisible" 恒为 False；用 isHidden() 看控件自身的显隐状态
        self.assertTrue(self.win.ble_rec_bar.isHidden())
        self.assertTrue(self.win.ble_wifi_box.isHidden())
        self.assertTrue(self.win.btn_wifi_dl.isHidden())
        self.assertFalse(self.win.btn_dl.isHidden())

    def test_ai08_shows_record_and_wifi(self) -> None:
        from recorder_desktop.core.models import CardStatus, DeviceInfo

        self.win._on_ble_connected(DeviceInfo(name="Ai08", address="C8:47:8C:B0:65:BE",
                                              model="ai08", model_label="Ai08",
                                              serial="MRHW000761",
                                              mac="C8:47:8C:B0:65:BE"))
        self.assertFalse(self.win.ble_rec_bar.isHidden())
        self.assertFalse(self.win.ble_wifi_box.isHidden())
        self.assertFalse(self.win.btn_wifi_dl.isHidden())
        self.assertTrue(self.win.btn_dl.isHidden())

        self.win._on_ble_info(type("I", (), {"status": CardStatus(
            model_key="ai08", model_label="Ai08", battery=100,
            state_key="ai08_state_idle", serial="MRHW000761")})())
        self.assertIn("100%", self.win.ble_info_label.text())
        self.assertNotIn("存储", self.win.ble_info_label.text())

    def test_qs668_keeps_ble_controls(self) -> None:
        from recorder_desktop.core.models import DeviceInfo

        self.win._on_ble_connected(DeviceInfo(name="CB08", address="AA:BB",
                                              model="qs668",
                                              model_label="QS668 / CB08"))
        self.assertTrue(self.win.ble_rec_bar.isHidden())
        self.assertTrue(self.win.ble_wifi_box.isHidden())
        self.assertFalse(self.win.btn_dl.isHidden())

    def test_tcp_settings_persist(self) -> None:
        self.win.ed_tcp_host.setText("192.168.10.1")
        self.win.spin_tcp_port.setValue(22000)
        self.win.ed_tcp_bind.setText("192.168.10.2")
        self.win._ble_apply_tcp()
        self.assertEqual(self.settings.bt_tcp_host, "192.168.10.1")
        self.assertEqual(self.settings.bt_tcp_port, 22000)
        self.assertEqual(self.settings.bt_tcp_bind, "192.168.10.2")

    def test_unknown_info_does_not_crash(self) -> None:
        self.win._on_ble_info(object())  # 不应抛异常
        self.assertTrue(True)

    def test_recording_action_logged(self) -> None:
        self.win._on_ble_recording("pause")
        log = self.win.log_view.toPlainText() if hasattr(
            self.win, "log_view") else "".join(self.win._log_lines)
        self.assertTrue(log.strip())

    def test_stt_tab_is_present_and_shares_engine(self) -> None:
        tabs = self.win.centralWidget()
        self.assertGreaterEqual(tabs.indexOf(self.win.stt_tab), 0)
        self.assertEqual(tabs.tabText(tabs.indexOf(self.win.stt_tab)), "STT 服务")
        self.assertIs(self.win.stt_host._asr, self.win.asr)
        self.assertIs(self.win._worker.asr, self.win.asr)


if __name__ == "__main__":
    unittest.main()
