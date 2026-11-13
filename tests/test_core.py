"""核心纯函数与状态机单测（无需真机/无需模型）。

运行：.cache/venv-asr/Scripts/python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations

import struct
import tempfile
import unittest
import wave
from pathlib import Path

from recorder_desktop.core import usb
from recorder_desktop.core.pipeline import TaskRecord, TaskStore
from recorder_desktop.core.usb import RecordedFile


def make_wav(path: Path, seconds: float = 1.0, rate: int = 16000) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = int(seconds * rate)
        w.writeframes(b"\x00\x00" * frames)


class UsbCoreTest(unittest.TestCase):
    def test_wav_duration_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.wav"
            make_wav(p, 1.5)
            self.assertAlmostEqual(usb.wav_duration_s(p) or 0, 1.5, places=2)
            ok, msg = usb.verify_audio(p)
            self.assertTrue(ok, msg)

    def test_opus_raw_duration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "b.opus"
            p.write_bytes(b"\x4b" * 40 * 50)  # 50 包 = 1s
            self.assertAlmostEqual(usb.opus_duration_s(p) or 0, 1.0, places=3)
            ok, msg = usb.verify_audio(p)
            self.assertTrue(ok, msg)

    def test_raw_opus_bad_length(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.opus"
            p.write_bytes(b"x" * 41)
            ok, msg = usb.verify_audio(p)
            self.assertFalse(ok, msg)

    def test_unique_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "x.wav").write_bytes(b"1")
            self.assertEqual(usb.unique_path(d, "x.wav").name, "x_1.wav")
            (d / "x_1.wav").write_bytes(b"1")
            self.assertEqual(usb.unique_path(d, "x.wav").name, "x_2.wav")

    def test_copy_and_verify_and_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            src = d / "call01.wav"
            make_wav(src, 0.5)
            dst = d / "archive"
            r1 = usb.copy_and_verify(src, dst)
            self.assertTrue(r1.verified)
            self.assertTrue(r1.archived.is_file())
            sha = usb.sha256_file(src)
            r2 = usb.copy_and_verify(src, dst, expected_sha=sha)
            self.assertTrue(r2.skipped_duplicate)
            self.assertEqual(r2.archived, r1.archived)

    def test_find_record_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "record").mkdir()
            (root / "record" / "x.opus").write_bytes(b"\x4b" * 40)
            self.assertEqual(usb.find_record_dir(root), root / "record")
            files = usb.scan_recordings(root / "record")
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].kind, "opus")


class TaskStoreTest(unittest.TestCase):
    def test_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tasks.json"
            st = TaskStore(p)
            st.upsert(TaskRecord(key="a|1", source_name="a.wav", source_size=1))
            st.save()
            st2 = TaskStore(p)
            self.assertIn("a|1", st2.tasks)
            self.assertEqual(st2.tasks["a|1"].source_name, "a.wav")


if __name__ == "__main__":
    unittest.main()
