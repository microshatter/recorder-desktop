"""USB 挂载发现 / Linux 自动挂载单测（不碰真机、不执行真实 mount）。"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from recorder_desktop.core import usb
from recorder_desktop.core.pipeline import AutoPipeline
from recorder_desktop.settings import AppSettings


class FakeAsr:
    def transcribe_to_txt(self, audio_path: Path) -> Path:
        txt = Path(audio_path).with_suffix(".txt")
        txt.write_text("text\n", encoding="utf-8")
        return txt


def make_card(root: Path) -> usb.CardVolume:
    rec = root / "record"
    rec.mkdir(parents=True)
    (rec / "a.wav").write_bytes(b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 8)
    return usb.CardVolume(root, rec, usb.scan_recordings(rec))


class MountRootsTest(unittest.TestCase):
    def test_finds_nested_udisks_layout(self) -> None:
        # udisks2 默认 /run/media/<用户>/<卷标>，旧代码只扫 /media 一层会漏掉。
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "run_media"
            card = base / "alice" / "CB08"
            (card / "record").mkdir(parents=True)
            roots = usb._candidate_mount_roots(bases=[base], depth=2)
            self.assertIn(base / "alice", roots)
            self.assertIn(card, roots)
            self.assertEqual(len(roots), len(set(roots)))

    def test_find_card_volumes_on_nested_mount(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            card = Path(td) / "run_media" / "alice" / "CB08"
            volume = make_card(card)
            with mock.patch.object(usb, "_list_drives", return_value=[card]):
                cards = usb.find_card_volumes()
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0].root, card)
            self.assertEqual(cards[0].record_dir, volume.record_dir)

    def test_skips_dirs_without_record(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td) / "run_media" / "alice" / "MUSIC"
            plain.mkdir(parents=True)
            with mock.patch.object(usb, "_list_drives", return_value=[plain]):
                self.assertEqual(usb.find_card_volumes(), [])


class RemovablePartitionsTest(unittest.TestCase):
    TREE = {
        "blockdevices": [
            {  # USB 读卡器：盘本身无文件系统，分区未挂载 → 应返回
                "name": "sda", "path": "/dev/sda", "type": "disk",
                "rm": True, "tran": "usb", "fstype": None, "mountpoint": None,
                "children": [
                    {"name": "sda1", "path": "/dev/sda1", "type": "part",
                     "rm": True, "tran": "usb", "fstype": "vfat",
                     "mountpoint": None},
                ],
            },
            {  # 内置 NVMe：绝不自动挂载
                "name": "nvme0n1", "path": "/dev/nvme0n1", "type": "disk",
                "rm": False, "tran": "nvme", "fstype": None, "mountpoint": None,
                "children": [
                    {"name": "nvme0n1p2", "path": "/dev/nvme0n1p2",
                     "type": "part", "rm": False, "tran": "nvme",
                     "fstype": "btrfs", "mountpoint": "/home"},
                ],
            },
            {  # 已挂载的 U 盘：不用再挂
                "name": "sdb1", "path": "/dev/sdb1", "type": "part",
                "rm": True, "tran": "usb", "fstype": "exfat",
                "mountpoint": "/run/media/alice/USB",
            },
            {  # 加密卷 / swap：跳过
                "name": "sdc1", "path": "/dev/sdc1", "type": "part",
                "rm": True, "tran": "usb", "fstype": "crypto_LUKS",
                "mountpoint": None,
            },
        ]
    }

    def test_filters(self) -> None:
        self.assertEqual(usb.removable_unmounted_partitions(self.TREE),
                         ["/dev/sda1"])

    def test_empty_tree(self) -> None:
        self.assertEqual(usb.removable_unmounted_partitions({}), [])
        self.assertEqual(usb.removable_unmounted_partitions(None), [])


class MountCommandTest(unittest.TestCase):
    def test_parses_mountpoint_from_udisksctl(self) -> None:
        cp = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout="Mounted /dev/sda1 at /run/media/alice/CB08.\n", stderr="")
        with mock.patch.object(usb, "removable_unmounted_partitions",
                              return_value=["/dev/sda1"]), \
             mock.patch("recorder_desktop.core.usb.shutil.which",
                        return_value="/usr/bin/udisksctl"), \
             mock.patch.object(usb, "_run", return_value=cp) as run:
            attempts = usb.mount_removable_devices()
        self.assertEqual(len(attempts), 1)
        self.assertTrue(attempts[0].ok)
        self.assertEqual(attempts[0].mountpoint, Path("/run/media/alice/CB08"))
        run.assert_called_once_with(
            ["/usr/bin/udisksctl", "mount", "-b", "/dev/sda1"])

    def test_failure_is_reported_once(self) -> None:
        cp = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="",
            stderr="Error: not authorized\n")
        with mock.patch.object(usb, "removable_unmounted_partitions",
                              return_value=["/dev/sda1"]), \
             mock.patch("recorder_desktop.core.usb.shutil.which",
                        return_value="/usr/bin/udisksctl"), \
             mock.patch.object(usb, "_run", return_value=cp):
            attempts = usb.mount_removable_devices()
        self.assertFalse(attempts[0].ok)
        self.assertIn("not authorized", attempts[0].message)

    def test_missing_udisksctl(self) -> None:
        with mock.patch.object(usb, "removable_unmounted_partitions",
                              return_value=["/dev/sda1"]), \
             mock.patch("recorder_desktop.core.usb.shutil.which",
                        return_value=None):
            attempts = usb.mount_removable_devices()
        self.assertFalse(attempts[0].ok)
        self.assertIn("udisksctl", attempts[0].message)

    def test_parse_mounted_path(self) -> None:
        self.assertEqual(
            usb._parse_mounted_path("Mounted /dev/sdb1 at /media/u/CARD."),
            Path("/media/u/CARD"))
        self.assertIsNone(usb._parse_mounted_path("Error: something"))


class VolumesAutoTest(unittest.TestCase):
    def _pipe(self, td: str) -> AutoPipeline:
        root = Path(td)
        settings = AppSettings(
            archive_dir=str(root / "archive"),
            model_cache_dir=str(root / "models"),
        )
        return AutoPipeline(settings, FakeAsr(), state_dir=root / "state")

    def test_mounts_then_rescans(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            card = make_card(Path(td) / "card")
            pipe = self._pipe(td)
            calls = {"n": 0}

            def fake_find():
                calls["n"] += 1
                return [] if calls["n"] == 1 else [card]

            attempt = usb.MountAttempt(
                "/dev/sda1", True, card.root, f"已自动挂载 /dev/sda1 → {card.root}")
            with mock.patch.object(usb, "find_card_volumes",
                                   side_effect=fake_find), \
                 mock.patch.object(usb, "mount_removable_devices",
                                   return_value=[attempt]) as mount:
                volumes = pipe.volumes_auto()
                self.assertEqual([v.root for v in volumes], [card.root])
                self.assertEqual(mount.call_count, 1)
                # 已经能看到卡，不应再尝试挂载
                pipe.volumes_auto()
                self.assertEqual(mount.call_count, 1)

    def test_mount_failure_throttled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pipe = self._pipe(td)
            pipe.mount_retry_seconds = 999
            failure = usb.MountAttempt(
                "/dev/sda1", False, None, "自动挂载 /dev/sda1 未成功：not authorized")
            with mock.patch.object(usb, "find_card_volumes", return_value=[]), \
                 mock.patch.object(usb, "mount_removable_devices",
                                   return_value=[failure]) as mount:
                pipe.volumes_auto()
                pipe.volumes_auto()
            # 限频窗口内最多尝试一次，避免每轮轮询都起进程
            self.assertEqual(mount.call_count, 1)


if __name__ == "__main__":
    unittest.main()
