"""DeviceService 流程单测：用 FakeRecorder 注入，不碰真实蓝牙。"""
from __future__ import annotations

import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from recorder_desktop.core.device_service import DeviceService, DeviceInfo, FileInfo


class FakeDevice:
    name = "QS668"
    address = "AA:BB:CC:DD:EE:FF"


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

    async def scan(self, timeout: float = 6.0):
        self.calls.append("scan")
        return [FakeDevice()]

    async def pair(self, dev):
        self.calls.append("pair")
        return True

    async def connect(self, dev, quick: bool = False):
        self.calls.append(f"connect:{quick}")

    async def disconnect(self):
        self.calls.append("disconnect")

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
        return FakeResult(self.out_dir / entry.name)

    async def delete_file(self, entry):
        self.calls.append("delete")
        self.entries = []
        return 0


class DeviceServiceTest(unittest.TestCase):
    def _service(self, td: TemporaryDirectory):
        out = Path(td) / "bt"
        out.mkdir(parents=True, exist_ok=True)
        fake = FakeRecorder(out)
        ev = {"devices": threading.Event(), "connected": threading.Event(),
              "files": threading.Event(), "downloaded": threading.Event(),
              "deleted": threading.Event(), "error": threading.Event(), "info": threading.Event()}
        got: dict[str, object] = {}
        svc = DeviceService(
            out, recorder_factory=lambda: fake,
            on_devices=lambda d: (got.__setitem__("devices", d), ev["devices"].set()),
            on_connected=lambda d: (got.__setitem__("connected", d), ev["connected"].set()),
            on_files=lambda f: (got.__setitem__("files", f), ev["files"].set()),
            on_downloaded=lambda p: (got.__setitem__("downloaded", p), ev["downloaded"].set()),
            on_deleted=lambda n: (got.__setitem__("deleted", n), ev["deleted"].set()),
            on_error=lambda m: (got.__setitem__("error", m), ev["error"].set()),
            on_info=lambda i: (got.__setitem__("info", i), ev["info"].set()),
            on_log=lambda m: None,
        )
        return svc, fake, ev, got

    def test_full_flow(self) -> None:
        with TemporaryDirectory() as td:
            svc, fake, ev, got = self._service(td)
            try:
                svc.scan(1.0)
                self.assertTrue(ev["devices"].wait(5), "no scan callback")
                self.assertEqual(got["devices"], [DeviceInfo("QS668", "AA:BB:CC:DD:EE:FF")])

                svc.connect(0)
                self.assertTrue(ev["connected"].wait(5), "no connect callback")
                self.assertIn("pair", fake.calls)
                self.assertIn("connect:True", fake.calls)
                self.assertTrue(ev["info"].wait(5))
                self.assertEqual(got["info"]["battery"], 88)

                svc.download([0])
                self.assertTrue(ev["downloaded"].wait(5), "no download callback")
                self.assertIn("download", fake.calls)
                self.assertTrue(str(got["downloaded"]).endswith(".opus"))

                svc.delete([0])
                self.assertTrue(ev["deleted"].wait(5), "no delete callback")
                self.assertEqual(got["deleted"], fake.entries[0].name if fake.entries else "note20260101-120000.opus")
            finally:
                svc.shutdown()

    def test_error_reported(self) -> None:
        class BoomRecorder(FakeRecorder):
            async def scan(self, timeout: float = 6.0):
                raise RuntimeError("蓝牙不可用")

        with TemporaryDirectory() as td:
            out = Path(td) / "bt"
            out.mkdir(parents=True, exist_ok=True)
            ev = threading.Event()
            msgs: list[str] = []
            svc = DeviceService(out, recorder_factory=lambda: BoomRecorder(out),
                                on_error=lambda m: (msgs.append(m), ev.set()))
            try:
                svc.scan(1.0)
                self.assertTrue(ev.wait(5))
                self.assertIn("蓝牙不可用", msgs[0])
            finally:
                svc.shutdown()


if __name__ == "__main__":
    unittest.main()

