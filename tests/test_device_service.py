"""DeviceService 流程单测：FakeRecorder/FakeTransport 注入，不碰真实蓝牙。"""
from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from recorder_desktop.core.device_service import DeviceService, DeviceInfo


class FakeDevice:
    name = "QS668"
    address = "AA:BB:CC:DD:EE:FF"


class FakeTransport:
    def __init__(self) -> None:
        self.on_disconnect = None


class FakeEntry:
    def __init__(self, name: str = "note20260101-120000.opus") -> None:
        self.name = name
        self.size = 1234
        self.duration = 42


class FakeResult:
    def __init__(self, path: Path) -> None:
        self.filename = path.name
        self.path = path


class FakeRecorder:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        self.on_progress = None
        self.calls: list[str] = []
        self.entries = [FakeEntry()]
        self.transport = FakeTransport()
        self.is_connected = False
        self.drop_after_download = False
        self.connect_failures = 0
        self.pair_result = True
        self.pair_open_settings = None

    async def scan(self, timeout: float = 6.0):
        self.calls.append("scan")
        return [FakeDevice()]

    async def pair(self, dev, *, open_settings: bool = True):
        self.calls.append("pair")
        self.pair_open_settings = open_settings
        return self.pair_result

    async def connect(self, dev, quick: bool = False):
        self.calls.append(f"connect:{quick}")
        if self.connect_failures > 0:
            self.connect_failures -= 1
            raise RuntimeError("connect timeout")
        self.is_connected = True

    async def disconnect(self):
        self.calls.append("disconnect")
        self.is_connected = False

    async def get_battery(self):
        return 88

    async def get_capacity(self):
        return (1024, 4096)

    async def get_version(self):
        return "1.2.3"

    async def get_file_list(self):
        self.calls.append("list")
        return self.entries

    async def download(self, entry):
        self.calls.append("download")
        if self.on_progress:
            self.on_progress(100, 200)
        if self.drop_after_download:
            self.is_connected = False
            if self.transport.on_disconnect:
                self.transport.on_disconnect()
        return FakeResult(self.out_dir / entry.name)

    async def delete_file(self, entry):
        self.calls.append("delete")
        self.entries = []
        return 0


class DeviceServiceTest(unittest.TestCase):
    def _service(self, out: Path, recorder_factory):
        ev = {k: threading.Event() for k in
              ("devices", "connected", "files", "downloaded", "deleted", "error", "info", "disconnected")}
        got: dict[str, object] = {}

        def make(key):
            def cb(value=None):
                got[key] = value
                ev[key].set()
            return cb

        svc = DeviceService(
            out, recorder_factory=recorder_factory,
            on_devices=make("devices"), on_connected=make("connected"),
            on_files=make("files"), on_downloaded=make("downloaded"),
            on_deleted=make("deleted"), on_error=make("error"),
            on_info=make("info"), on_disconnected=make("disconnected"),
            on_log=lambda m: None,
        )
        svc._reconnect_delay = 0.01
        return svc, ev, got

    def test_full_flow(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                self.assertEqual(got["devices"], [DeviceInfo("QS668", "AA:BB:CC:DD:EE:FF")])

                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5))
                self.assertTrue(ev["info"].wait(5))
                # 显式连接走标准模式（12s × 2 次），不再用 6s 的快速探测
                self.assertIn("connect:False", fake.calls)

                svc.download([0])
                self.assertTrue(ev["downloaded"].wait(5))
                self.assertIn("download", fake.calls)
                self.assertTrue(str(got["downloaded"]).endswith(".opus"))

                svc.delete([0])
                self.assertTrue(ev["deleted"].wait(5))
            finally:
                svc.shutdown()

    def test_auto_reconnect_after_save_disconnect(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            fake.drop_after_download = True
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5))
                reconnect_base = fake.calls.count("connect:True")
                svc.download([0])
                self.assertTrue(ev["downloaded"].wait(5))
                self.assertTrue(ev["disconnected"].wait(5), "disconnect callback missing")
                self.assertGreater(fake.calls.count("connect:True"), reconnect_base,
                                   "no auto reconnect")
                self.assertTrue(fake.is_connected)
            finally:
                svc.shutdown()

    def test_preop_reconnect_when_device_slept(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5))
                fake.is_connected = False
                reconnect_base = fake.calls.count("connect:True")
                svc.download([0])
                self.assertTrue(ev["downloaded"].wait(5))
                self.assertGreater(fake.calls.count("connect:True"), reconnect_base)
            finally:
                svc.shutdown()

    def test_reconnect_retries_transient_timeout(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5))
                fake.is_connected = False
                fake.connect_failures = 1  # 第一次重连超时，第二次成功
                reconnect_base = fake.calls.count("connect:True")
                svc.download([0])
                self.assertTrue(ev["downloaded"].wait(5))
                self.assertTrue(fake.is_connected)
                self.assertGreaterEqual(fake.calls.count("connect:True"), reconnect_base + 2)
            finally:
                svc.shutdown()

    def test_skip_already_downloaded(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5))
                (out / "note20260101-120000.opus").write_bytes(b"x")
                svc.download([0])
                time.sleep(0.6)
                self.assertNotIn("download", fake.calls)
            finally:
                svc.shutdown()

    def test_transport_disconnect_notifies_ui(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5))
                fake.transport.on_disconnect()
                self.assertTrue(ev["disconnected"].wait(5))
            finally:
                svc.shutdown()

    def test_error_reported(self) -> None:
        class BoomRecorder(FakeRecorder):
            async def scan(self, timeout: float = 6.0):
                raise RuntimeError("蓝牙不可用")

        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            svc, ev, got = self._service(out, lambda: BoomRecorder(out))
            try:
                svc.scan(1.0)
                self.assertTrue(ev["error"].wait(5))
                self.assertIn("蓝牙不可用", got["error"])
            finally:
                svc.shutdown()

    def test_explicit_connect_does_not_pair_on_linux(self) -> None:
        # Linux/BlueZ 上 pairing 要额外建一条连接，显式连接时不该自动做；
        # 用户可以用「配对」按钮单独触发。
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5))
                self.assertNotIn("pair", fake.calls)
            finally:
                svc.shutdown()

    def test_pair_button(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.pair(0)
                time.sleep(0.3)
                self.assertIn("pair", fake.calls)
                self.assertTrue(fake.pair_open_settings)
                self.assertFalse(ev["error"].is_set())
            finally:
                svc.shutdown()

    def test_pair_failure_reports_error(self) -> None:
        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            fake.pair_result = False
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                svc.pair(0)
                self.assertTrue(ev["error"].wait(5))
                self.assertIn("配对", str(got["error"]))
            finally:
                svc.shutdown()

    def test_windows_pairs_first_without_opening_settings(self) -> None:
        # Windows 上连接前先试程序化配对，但不要自动弹系统设置页；
        # 配对不可用时仍继续尝试连接（设备可能本来就不需要配对）。
        from unittest import mock

        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            fake = FakeRecorder(out)
            fake.pair_result = "settings_opened"
            svc, ev, got = self._service(out, lambda: fake)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5))
                with mock.patch("recorder_desktop.core.device_service.sys") as fake_sys:
                    fake_sys.platform = "win32"
                    svc.connect(0)
                    self.assertTrue(ev["connected"].wait(5))
                self.assertIn("pair", fake.calls)
                self.assertFalse(fake.pair_open_settings)
                self.assertIn("connect:False", fake.calls)
                self.assertFalse(ev["error"].is_set())
            finally:
                svc.shutdown()


if __name__ == "__main__":
    unittest.main()
