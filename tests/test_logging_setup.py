"""loguru 日志后端测试：stdlib logging 能落到 loguru 文件。"""
from __future__ import annotations

import logging
import os
import tempfile
import unittest
from pathlib import Path

from recorder_desktop import logging_setup as ls


class LoggingSetupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("RECORDER_DESKTOP_HOME")
        os.environ["RECORDER_DESKTOP_HOME"] = self.tmp.name

    def tearDown(self) -> None:
        ls.close_logging()
        if self._old is None:
            os.environ.pop("RECORDER_DESKTOP_HOME", None)
        else:
            os.environ["RECORDER_DESKTOP_HOME"] = self._old
        self.tmp.cleanup()

    def test_stdlib_logger_reaches_file(self) -> None:
        ls.setup_logging()
        log_file = ls.log_file_path()
        self.assertEqual(log_file, Path(self.tmp.name) / "logs" / "app.log")
        logging.getLogger("recorder_desktop.test").info("hello from stdlib")
        ls.logger.complete()  # 刷新 enqueue 队列
        text = log_file.read_text(encoding="utf-8")
        self.assertIn("hello from stdlib", text)
        self.assertIn("INFO", text)


if __name__ == "__main__":
    unittest.main()
