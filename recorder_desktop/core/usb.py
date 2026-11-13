"""录音卡 USB（大容量存储）发现、扫描、校验、复制与安全删除。

只处理"录音卡以数据线接电脑、被识别为大容量存储"这一条链路；不依赖蓝牙。
"""

from __future__ import annotations

import hashlib
import os
import wave
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

AUDIO_SUFFIXES = (".wav", ".opus")
RECORD_DIR_NAMES = ("record", "RECORD", "Record", "REC")


@dataclass(frozen=True)
class RecordedFile:
    path: Path
    name: str
    size: int
    kind: str  # wav / opus / opus_ogg
    duration_s: float | None


@dataclass(frozen=True)
class CardVolume:
    root: Path
    record_dir: Path
    files: list[RecordedFile]


def _list_drives() -> list[Path]:
    """Windows：os.listdrives（3.12+）；其它平台退回挂载点扫描。"""
    try:
        return [Path(d) for d in os.listdrives()]  # type: ignore[attr-defined]
    except Exception:
        pass
    roots: list[Path] = []
    if os.name == "nt":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            p = Path(f"{letter}:/")
            if p.exists():
                roots.append(p)
    else:
        for base in ("/media", "/mnt", "/Volumes"):
            b = Path(base)
            if b.is_dir():
                roots.extend([p for p in b.iterdir() if p.is_dir()])
    return roots


def find_record_dir(volume_root: Path) -> Path | None:
    for name in RECORD_DIR_NAMES:
        d = volume_root / name
        if d.is_dir():
            return d
    return None


def wav_duration_s(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as w:
            if w.getframerate() <= 0:
                return None
            return round(w.getnframes() / w.getframerate(), 2)
    except Exception:
        return None


def opus_duration_s(path: Path) -> float | None:
    """设备原始 Opus 为 40B/包、20ms/包（无 OggS 头）。"""
    try:
        head = path.open("rb").read(4)
        size = path.stat().st_size
        if head[:4] == b"OggS":
            return None  # Ogg 容器：时长交给解码器，这里不猜
        if size > 0 and size % 40 == 0:
            return round(size / 40 * 0.02, 2)
    except Exception:
        return None
    return None


def scan_recordings(record_dir: Path) -> list[RecordedFile]:
    out: list[RecordedFile] = []
    for p in sorted(record_dir.iterdir(), key=lambda x: x.name):
        if not p.is_file() or p.suffix.lower() not in AUDIO_SUFFIXES:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size <= 0:
            continue
        if p.suffix.lower() == ".wav":
            kind, dur = "wav", wav_duration_s(p)
        else:
            head = p.open("rb").read(4)
            if head[:4] == b"OggS":
                kind, dur = "opus_ogg", None
            else:
                kind, dur = "opus", opus_duration_s(p)
        out.append(RecordedFile(p, p.name, size, kind, dur))
    return out


def find_card_volumes() -> list[CardVolume]:
    cards: list[CardVolume] = []
    for root in _list_drives():
        try:
            if not root.exists():
                continue
            rec = find_record_dir(root)
            if rec is None:
                continue
            files = scan_recordings(rec)
            cards.append(CardVolume(root, rec, files))
        except OSError:
            continue
    return cards


def verify_audio(path: Path) -> tuple[bool, str]:
    """保存前校验：WAV 看 RIFF/WAVE 与声明长度；Opus 看非空与包结构。

    注意：复制过程中文件名可能是 `*.wav.part`，因此按 suffixes 判断类型。
    """
    try:
        suffixes = [s.lower() for s in path.suffixes]
        size = path.stat().st_size
        if size <= 0:
            return False, "空文件"
        with path.open("rb") as f:
            head = f.read(12)
        if ".wav" in suffixes:
            if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                return False, "不是 RIFF/WAVE"
            with wave.open(str(path), "rb") as w:
                declared = w.getnframes() * w.getsampwidth() * w.getnchannels()
            if declared <= 0:
                return False, "WAV 帧数为 0"
            return True, f"WAV 校验通过（{wav_duration_s(path)}s）"
        if head[:4] == b"OggS":
            return True, "Ogg Opus 容器"
        if size % 40 != 0:
            return False, f"raw Opus 长度不是 40 的倍数（{size}）"
        return True, "raw Opus（40B/包）"
    except Exception as exc:  # noqa: BLE001
        return False, f"校验异常：{type(exc).__name__}: {exc}"


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def unique_path(dst_dir: Path, name: str) -> Path:
    """同名文件不覆盖：加 _1/_2 后缀。"""
    dst = dst_dir / name
    if not dst.exists():
        return dst
    stem, suffix = dst.stem, dst.suffix
    i = 1
    while True:
        cand = dst_dir / f"{stem}_{i}{suffix}"
        if not cand.exists():
            return cand
        i += 1


@dataclass
class CopyResult:
    source: Path
    archived: Path
    sha256: str
    size: int
    verified: bool
    message: str
    skipped_duplicate: bool = False


def copy_and_verify(
    src: Path, dst_dir: Path, *, expected_sha: str | None = None
) -> CopyResult:
    """复制到 .part → 校验 → 原子改名；失败不留半成品，也不动源文件。

    expected_sha 用于幂等：若内容完全相同，返回 skipped_duplicate。
    """
    dst_dir.mkdir(parents=True, exist_ok=True)
    if expected_sha:
        for existing in dst_dir.iterdir():
            if (
                existing.is_file()
                and existing.name.startswith(src.stem)
                and existing.suffix.lower() == src.suffix.lower()
            ):
                try:
                    if sha256_file(existing) == expected_sha:
                        return CopyResult(
                            src,
                            existing,
                            expected_sha,
                            existing.stat().st_size,
                            True,
                            "同名同内容已存在，跳过复制",
                            True,
                        )
                except OSError:
                    pass
    dst = unique_path(dst_dir, src.name)
    part = dst.with_name(dst.name + ".part")
    h = hashlib.sha256()
    try:
        with src.open("rb") as fin, part.open("wb") as fout:
            while True:
                chunk = fin.read(1 << 20)
                if not chunk:
                    break
                fout.write(chunk)
                h.update(chunk)
        digest = h.hexdigest()
        if expected_sha and digest != expected_sha:
            raise OSError("复制后哈希与源不一致")
        ok, msg = verify_audio(part)
        if not ok:
            raise OSError(f"校验失败：{msg}")
        os.replace(part, dst)
        return CopyResult(src, dst, digest, dst.stat().st_size, True, msg)
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def delete_card_file(path: Path) -> tuple[bool, str]:
    """删除卡内文件（仅应在复制+校验+转写成功后调用）。"""
    try:
        path.unlink()
        return True, "已删除卡内文件"
    except Exception as exc:  # noqa: BLE001
        return False, f"删除失败：{type(exc).__name__}: {exc}"


def total_size(files: Iterable[RecordedFile]) -> int:
    return sum(f.size for f in files)
