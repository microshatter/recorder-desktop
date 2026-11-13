"""本地语音转文字：包装上游 FunASR ONNX 实现（SenseVoiceSmall + VAD）。

- 模型缓存目录可配置（默认 D 盘），不写死用户目录；
- 懒加载：首次转写才加载模型（约 15–30s），之后常驻；
- 原始 40B Opus 由上游 asr.py 负责 wrap→Ogg→解码（依赖 ffmpeg 在 PATH）。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import asr as _asr

log = logging.getLogger("recorder_desktop.asr")


class AsrUnavailable(RuntimeError):
    """依赖或模型不可用（缺 funasr-onnx / 模型下载失败）。"""


class LocalAsr:
    def __init__(self, model_cache_dir: str, language: str = "auto", device: str = "cpu"):
        self.model_cache_dir = str(model_cache_dir)
        self.language = language
        self.device = device
        self._configured = False

    def _configure(self) -> None:
        if self._configured:
            return
        Path(self.model_cache_dir).mkdir(parents=True, exist_ok=True)
        # 上游把缓存目录放在模块级变量里，这里改成用户配置的位置
        _asr._model_cache_dir = self.model_cache_dir
        self._configured = True
        log.info("ASR 模型缓存目录：%s", self.model_cache_dir)

    def transcribe(self, audio_path: Path) -> dict[str, Any]:
        self._configure()
        try:
            result = _asr.transcribe_file_sync(
                Path(audio_path),
                language=self.language,
                model="sensevoice",
                spk=False,
                device=self.device,
                volume_gain="auto",
            )
        except _asr.AsrNotAvailable as exc:
            raise AsrUnavailable(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise AsrUnavailable(f"{type(exc).__name__}: {exc}") from exc
        text = (result.get("text") or "").strip()
        result["text"] = text
        log.info("转写完成：%s（%d 字）", Path(audio_path).name, len(text))
        return result

    def transcribe_to_txt(self, audio_path: Path) -> Path:
        """转写并写入与音频同目录、同主名的 .txt（UTF-8）。"""
        result = self.transcribe(audio_path)
        txt = Path(audio_path).with_suffix(".txt")
        txt.write_text(result["text"] + "\n", encoding="utf-8")
        return txt
