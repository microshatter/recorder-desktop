"""自动流水线编排单测（Fake ASR，不加载模型、不碰真机/卡）。"""

from __future__ import annotations

import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from recorder_desktop.core import usb
from recorder_desktop.core.pipeline import (
    STATUS_DELETED,
    STATUS_TRANSCRIBED,
    AutoPipeline,
)
from recorder_desktop.settings import AppSettings


def make_wav(path: Path, seconds: float = 1.0) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(seconds * 16000))


class FakeAsr:
    def __init__(self) -> None:
        self.calls = 0

    def transcribe_to_txt(self, audio_path: Path) -> Path:
        self.calls += 1
        txt = Path(audio_path).with_suffix(".txt")
        txt.write_text("这是测试转写文本\n", encoding="utf-8")
        return txt


class PipelineTest(unittest.TestCase):
    def _setup(self, auto_delete: bool = False, dry_run: bool = False):
        td = tempfile.TemporaryDirectory()
        root = Path(td.name)
        card_root = root / "card"
        rec_dir = card_root / "record"
        rec_dir.mkdir(parents=True)
        make_wav(rec_dir / "call01.wav", 1.5)
        snapshot = usb.scan_recordings(rec_dir)
        archive = root / "archive"
        settings = AppSettings(
            archive_dir=str(archive),
            model_cache_dir=str(root / "models"),
            auto_delete=auto_delete,
            dry_run=dry_run,
        )
        fake = FakeAsr()
        pipe = AutoPipeline(settings, fake, state_dir=root / "state")
        cards = [usb.CardVolume(card_root, rec_dir, snapshot)]
        patcher = mock.patch.object(usb, "find_card_volumes", return_value=cards)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(td.cleanup)
        return pipe, fake, rec_dir, archive, card_root

    def test_copy_verify_transcribe_keeps_card_file(self) -> None:
        pipe, fake, rec_dir, archive, _ = self._setup(auto_delete=False)
        n = pipe.process_once()
        self.assertEqual(n, 1)
        self.assertEqual(fake.calls, 1)
        self.assertTrue((rec_dir / "call01.wav").is_file(), "未开启自动删除时不得删卡")
        archived = list(archive.rglob("call01.wav"))
        self.assertEqual(len(archived), 1)
        txt = archived[0].with_suffix(".txt")
        self.assertTrue(txt.is_file())
        self.assertIn("测试转写文本", txt.read_text(encoding="utf-8"))
        tasks = list(pipe.store.tasks.values())
        self.assertEqual(tasks[0].status, STATUS_TRANSCRIBED)

    def test_delete_card_file_after_success(self) -> None:
        pipe, fake, rec_dir, archive, _ = self._setup(auto_delete=True)
        pipe.process_once()
        self.assertFalse(
            (rec_dir / "call01.wav").exists(), "开启自动删除时应在成功后删除"
        )
        tasks = list(pipe.store.tasks.values())
        self.assertEqual(tasks[0].status, STATUS_DELETED)

    def test_dry_run_does_nothing(self) -> None:
        pipe, fake, rec_dir, archive, _ = self._setup(dry_run=True)
        pipe.process_once()
        self.assertEqual(fake.calls, 0)
        self.assertTrue((rec_dir / "call01.wav").is_file())
        self.assertFalse(archive.exists() and list(archive.rglob("*.wav")))

    def test_idempotent_second_run(self) -> None:
        pipe, fake, rec_dir, archive, _ = self._setup(auto_delete=False)
        pipe.process_once()
        self.assertEqual(fake.calls, 1)
        n2 = pipe.process_once()
        self.assertEqual(n2, 0, "已转写的文件第二轮应跳过")
        self.assertEqual(fake.calls, 1)


if __name__ == "__main__":
    unittest.main()
