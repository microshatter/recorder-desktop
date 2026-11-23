"""自动流水线：检测录音卡 → 复制并校验 → 本地转写 → 安全删除。

设计要点（与任务 2-1 方案一致）：
- 状态机 detected→copied→transcribed→deleted，失败可重试，不删卡；
- 幂等：同文件（名+大小）成功过且档案/文本仍在则跳过；
- 默认不删卡（auto_delete=False），且只在“复制校验 + 转写成功 + 文本非空”后删除；
- 任务表持久化到 JSON，GUI 与后台线程共享；
- message_key/message_detail 供界面多语言（zh_CN/en_US/ja_JP），message 保留日志用中文。
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..settings import AppSettings
from . import usb
from .transcribe import AsrUnavailable, LocalAsr

log = logging.getLogger("recorder_desktop.pipeline")

STATUS_DETECTED = "detected"
STATUS_COPIED = "copied"
STATUS_TRANSCRIBED = "transcribed"
STATUS_DELETED = "deleted"
STATUS_SKIPPED = "skipped"
STATUS_DRY_RUN = "dry_run"
STATUS_FAILED = "failed"


@dataclass
class TaskRecord:
    key: str  # 源文件名 + 大小
    source_name: str
    source_size: int
    duration_s: float | None = None
    status: str = STATUS_DETECTED
    message: str = ""  # 中文日志/兼容字段
    message_key: str = ""  # i18n key
    message_detail: str = ""  # 供 {detail} 占位
    archived_path: str = ""
    txt_path: str = ""
    text_preview: str = ""
    updated_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M:%S"))


class TaskStore:
    def __init__(self, path: Path):
        self.path = path
        self.tasks: dict[str, TaskRecord] = {}
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for k, v in raw.items():
                self.tasks[k] = TaskRecord(**v)
        except Exception as exc:  # noqa: BLE001
            log.warning("任务表读取失败：%s", exc)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        raw = {k: asdict(v) for k, v in self.tasks.items()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def upsert(self, rec: TaskRecord) -> TaskRecord:
        rec.updated_at = time.strftime("%Y-%m-%d %H:%M:%S")
        self.tasks[rec.key] = rec
        return rec


class AutoPipeline:
    """无 Qt 依赖；GUI 后台线程调用 process_once()。"""

    def __init__(
        self,
        settings: AppSettings,
        asr: LocalAsr,
        on_log: Callable[[str], None] | None = None,
        on_task: Callable[[TaskRecord], None] | None = None,
        state_dir: Path | None = None,
    ):
        self.settings = settings
        self.asr = asr
        self.on_log = on_log or (lambda m: None)
        self.on_task = on_task or (lambda t: None)
        self.state_dir = state_dir or self._state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = TaskStore(self.state_dir / "tasks.json")
        self._busy = False
        # Linux 自动挂载限频：没有卡时每 15s 最多试一次，避免每轮轮询都起进程。
        self.mount_retry_seconds = 15.0
        self._last_mount_try = 0.0
        self._mount_warned: set[str] = set()
        self._cleanup_partials()

    def _cleanup_partials(self) -> None:
        """清掉上次异常退出遗留的 .part 半成品，避免越积越多。"""
        try:
            for p in self.settings.archive_path.rglob("*.part"):
                try:
                    p.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def _state_dir(self) -> Path:
        from ..settings import config_dir

        return config_dir() / "state"

    def log(self, msg: str) -> None:
        log.info(msg)
        self.on_log(msg)

    def volumes(self) -> list[usb.CardVolume]:
        return usb.find_card_volumes()

    def volumes_auto(self) -> list[usb.CardVolume]:
        """先找已挂载的卡；Linux 上找不到时尝试自动挂载可移动设备（限频）。

        Windows 由系统自动分配盘符，不走这里。自动挂载失败只提示一次，
        避免每轮轮询刷屏。
        """
        cards = usb.find_card_volumes()
        if cards or os.name == "nt":
            return cards
        now = time.monotonic()
        if now - self._last_mount_try < self.mount_retry_seconds:
            return cards
        self._last_mount_try = now
        for attempt in usb.mount_removable_devices():
            if attempt.ok:
                self.log(attempt.message)
                self._mount_warned.discard(attempt.device)
            elif attempt.device not in self._mount_warned:
                self._mount_warned.add(attempt.device)
                self.log(attempt.message)
        return usb.find_card_volumes()

    def _key(self, f: usb.RecordedFile) -> str:
        return f"{f.name}|{f.size}"

    def process_once(self) -> int:
        if self._busy:
            return 0
        self._busy = True
        processed = 0
        try:
            cards = self.volumes_auto()
            if not cards:
                return 0
            for card in cards:
                self.log(
                    f"发现录音卡：{card.root}（{card.record_dir}，{len(card.files)} 个文件）"
                )
                for f in card.files:
                    try:
                        if self._process_file(f):
                            processed += 1
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"处理失败（下一轮重试）：{f.name}：{type(exc).__name__}: {exc}")
            self.store.save()
        finally:
            self._busy = False
        return processed

    def _process_file(self, f: usb.RecordedFile) -> bool:
        key = self._key(f)
        existed = self.store.tasks.get(key)

        if (
            existed
            and existed.status in (STATUS_DELETED, STATUS_SKIPPED)
            and existed.txt_path
            and Path(existed.txt_path).is_file()
        ):
            return False
        if (
            existed
            and existed.status == STATUS_TRANSCRIBED
            and existed.txt_path
            and Path(existed.txt_path).is_file()
        ):
            self.log(f"跳过（已转写）：{f.name}")
            return False

        rec = existed or TaskRecord(
            key=key, source_name=f.name, source_size=f.size, duration_s=f.duration_s
        )
        rec.status = STATUS_DETECTED
        rec.message = "检测到文件"
        rec.message_key = "msg_detected"
        rec.message_detail = ""
        rec.duration_s = f.duration_s
        self.store.upsert(rec)
        self.on_task(rec)

        if self.settings.dry_run:
            rec.status = STATUS_DRY_RUN
            rec.message = "dry-run：只识别，不复制/不转写/不删除"
            rec.message_key = "msg_dry_run"
            self.store.upsert(rec)
            self.on_task(rec)
            self.log(f"[dry-run] {f.name}（{f.size} B，{f.duration_s}s）")
            return True

        # 1) 复制 + 校验
        day_dir = self.settings.archive_path / time.strftime("%Y-%m-%d")
        try:
            expected_sha = (
                usb.sha256_file(f.path) if self.settings.auto_delete else None
            )
            res = usb.copy_and_verify(f.path, day_dir, expected_sha=expected_sha)
        except Exception as exc:  # noqa: BLE001
            rec.status = STATUS_FAILED
            rec.message = f"复制/校验失败：{type(exc).__name__}: {exc}"
            rec.message_key = "msg_copy_failed"
            rec.message_detail = f"{type(exc).__name__}: {exc}"
            self.store.upsert(rec)
            self.on_task(rec)
            self.log(f"失败：{f.name}：{rec.message}")
            return True

        rec.archived_path = str(res.archived)
        rec.status = STATUS_COPIED
        rec.message = res.message
        rec.message_key = "msg_duplicate" if res.skipped_duplicate else "msg_copied"
        rec.message_detail = ""
        self.store.upsert(rec)
        self.on_task(rec)
        if res.skipped_duplicate:
            self.log(f"归档已存在，跳过复制：{f.name}")

        # 2) 转写（同目录、同主名 .txt）
        try:
            txt = self.asr.transcribe_to_txt(res.archived)
        except AsrUnavailable as exc:
            rec.status = STATUS_FAILED
            rec.message = f"本地转写不可用：{exc}"
            rec.message_key = "msg_transcribe_failed"
            rec.message_detail = str(exc)
            self.store.upsert(rec)
            self.on_task(rec)
            self.log(f"转写失败（不删卡）：{f.name}：{exc}")
            return True

        rec.txt_path = str(txt)
        rec.text_preview = txt.read_text(encoding="utf-8").strip()[:200]
        rec.status = STATUS_TRANSCRIBED
        rec.message = "转写完成" + (
            "，已删除卡内文件" if self.settings.auto_delete else "，保留卡内文件"
        )
        rec.message_key = (
            "msg_deleted" if self.settings.auto_delete else "msg_transcribed_keep"
        )
        self.store.upsert(rec)
        self.on_task(rec)

        # 3) 删除（仅在显式开启且校验/转写成功后）
        if self.settings.auto_delete and rec.text_preview:
            ok, msg = usb.delete_card_file(f.path)
            rec.status = STATUS_DELETED if ok else STATUS_TRANSCRIBED
            rec.message_key = "msg_deleted" if ok else "msg_delete_failed"
            rec.message_detail = "" if ok else msg
            rec.message = msg if ok else f"转写完成，但{msg}"
            self.store.upsert(rec)
            self.on_task(rec)

        self.store.save()
        self.log(f"完成：{f.name} → {txt}")
        return True
