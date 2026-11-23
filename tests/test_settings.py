"""配置默认值单测：Linux 上模型缓存不应落到字面量 ``D:`` 目录。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from recorder_desktop import settings
from recorder_desktop.settings import AppSettings


class ModelCacheDefaultTest(unittest.TestCase):
    def test_posix_uses_xdg_cache_home(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX only")
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/tmp/xdg-test"}):
            self.assertEqual(
                settings.default_model_cache_dir(),
                "/tmp/xdg-test/modelscope/hub",
            )

    def test_posix_falls_back_to_home_cache(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX only")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XDG_CACHE_HOME", None)
            self.assertEqual(
                settings.default_model_cache_dir(),
                str(Path.home() / ".cache" / "modelscope" / "hub"),
            )

    def test_default_settings_do_not_create_relative_d(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX only")
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/tmp/xdg-test"}):
            s = AppSettings()
            self.assertEqual(s.model_cache_dir, "/tmp/xdg-test/modelscope/hub")
            self.assertFalse(s.model_cache_dir.startswith("D:"))


class ConfigRoundTripTest(unittest.TestCase):
    def test_existing_model_cache_is_preserved(self) -> None:
        # 已有配置（例如 Windows 迁移过来的 D:/... 路径）必须原样保留，
        # 平台默认值只影响没有该字段的新装环境。
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"RECORDER_DESKTOP_HOME": td}):
            AppSettings(model_cache_dir="/models/existing").save()
            loaded = AppSettings.load()
            self.assertEqual(loaded.model_cache_dir, "/models/existing")

    def test_missing_field_uses_platform_default(self) -> None:
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {
                    "RECORDER_DESKTOP_HOME": td,
                    "XDG_CACHE_HOME": "/tmp/xdg-test",
                }):
            Path(td, "config.json").write_text('{"poll_seconds": 7}',
                                               encoding="utf-8")
            loaded = AppSettings.load()
            self.assertEqual(loaded.poll_seconds, 7)
            if os.name != "nt":
                self.assertEqual(loaded.model_cache_dir,
                                 "/tmp/xdg-test/modelscope/hub")


if __name__ == "__main__":
    unittest.main()
