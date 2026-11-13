"""桌面端收尾（k29/k30）单测：开机自启注册表、半成品清理、失败重试。"""
from __future__ import annotations

import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from recorder_desktop import autostart
from recorder_desktop.core import usb
from recorder_desktop.core.pipeline import (
    AutoPipeline, STATUS_FAILED, STATUS_TRANSCRIBED,
)
from recorder_desktop.core.transcribe import AsrUnavailable
from recorder_desktop.settings import AppSettings


# ---------------- 开机自启 ----------------
class FakeKey:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeRegistry:
    HKEY_CURRENT_USER = 0x80000001
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.calls: list[str] = []

    def OpenKey(self, root, key, reserved=0, access=0):
        self.calls.append(f"open:{key}")
        return FakeKey()

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, type_, value):
        self.calls.append("set")
        self.values[name] = value

    def DeleteValue(self, key, name):
        self.calls.append("delete")
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


class AutostartTest(unittest.TestCase):
    def test_set_and_clear(self) -> None:
        reg = FakeRegistry()
        self.assertFalse(autostart.is_enabled(registry=reg))
        self.assertTrue(autostart.set_enabled(True, registry=reg))
        self.assertTrue(autostart.is_enabled(registry=reg))
        self.assertIn("RecorderDesktop", reg.values)
        self.assertTrue(autostart.set_enabled(False, registry=reg))
        self.assertFalse(autostart.is_enabled(registry=reg))

    def test_non_windows_noop(self) -> None:
        with mock.patch("sys.platform", "linux"):
            self.assertFalse(autostart.set_enabled(True))
            self.assertFalse(autostart.is_enabled())


# ---------------- 流水线健壮性 ----------------
def make_wav(path: Path, seconds: float = 1.0) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(seconds * 16000))


class FlakyAsr:
    def __init__(self) -> None:
        self.calls = 0
        self.fail_first = True

    def transcribe_to_txt(self, audio_path: Path) -> Path:
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise AsrUnavailable("模拟首次转写失败")
        txt = Path(audio_path).with_suffix(".txt")
        txt.write_text("重试成功\n", encoding="utf-8")
        return txt


class PipelineRobustnessTest(unittest.TestCase):
    def _env(self, asr=None):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        rec = root / "card" / "record"
        rec.mkdir(parents=True)
        make_wav(rec / "a.wav", 0.5)
        snapshot = usb.scan_recordings(rec)
        archive = root / "archive"
        (archive / "2026-11-14").mkdir(parents=True, exist_ok=True)
        (archive / "2026-11-14" / "old.wav.part").write_bytes(b"junk")
        settings = AppSettings(archive_dir=str(archive), model_cache_dir=str(root / "m"),
                               auto_delete=False, dry_run=False)
        fake_asr = asr or FlakyAsr()
        pipe = AutoPipeline(settings, fake_asr, state_dir=root / "state")
        cards = [usb.CardVolume(root / "card", rec, snapshot)]
        patcher = mock.patch.object(usb, "find_card_volumes", return_value=cards)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(td.cleanup)
        return pipe, fake_asr, archive

    def test_stale_part_cleaned_on_start(self) -> None:
        pipe, _, archive = self._env()
        self.assertEqual(list(archive.rglob("*.part")), [])

    def test_failed_transcribe_retried_next_round(self) -> None:
        pipe, asr, archive = self._env()
        n1 = pipe.process_once()
        self.assertEqual(n1, 1)
        tasks = list(pipe.store.tasks.values())
        self.assertEqual(tasks[0].status, STATUS_FAILED)
        self.assertEqual(asr.calls, 1)

        n2 = pipe.process_once()
        self.assertEqual(n2, 1, "失败任务应在下一轮重试")
        tasks = list(pipe.store.tasks.values())
        self.assertEqual(tasks[0].status, STATUS_TRANSCRIBED)
        self.assertEqual(asr.calls, 2)
        self.assertTrue(list(archive.rglob("*.txt")))


if __name__ == "__main__":
    unittest.main()
