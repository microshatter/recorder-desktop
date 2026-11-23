"""录音卡 USB（大容量存储）发现、扫描、校验、复制与安全删除。

只处理"录音卡以数据线接电脑、被识别为大容量存储"这一条链路；不依赖蓝牙。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import wave
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

AUDIO_SUFFIXES = (".wav", ".opus")
RECORD_DIR_NAMES = ("record", "RECORD", "Record", "REC")
# Linux/macOS 常见挂载根。udisks2 默认是 /run/media/<用户>/<卷标>（两级），
# 老系统 /media/<卷标> 或 /media/<用户>/<卷标>，手工挂载多在 /mnt/<名字>。
POSIX_MOUNT_BASES = ("/run/media", "/media", "/mnt", "/Volumes")
# 自动挂载时跳过的文件系统：交换区、加密卷、光盘镜像。
SKIP_FSTYPES = ("swap", "iso9660", "udf")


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


def _candidate_mount_roots(
    bases: Iterable[Path] | None = None, depth: int = 2
) -> list[Path]:
    """枚举 POSIX 下可能的挂载点目录（只列目录，不判断是否真的挂了盘）。

    depth=2 是为了覆盖 udisks2 的 ``/run/media/<用户>/<卷标>``；同时也会列到
    挂在里面的普通子目录，但只有真正含 ``record/`` 的目录才会被当成录音卡，
    所以多列一些没有副作用。
    """
    if bases is None:
        bases = [Path(p) for p in POSIX_MOUNT_BASES]
    out: list[Path] = []
    seen: set[str] = set()

    def walk(p: Path, level: int) -> None:
        try:
            children = sorted(p.iterdir(), key=lambda x: x.name)
        except OSError:
            return
        for child in children:
            try:
                if not child.is_dir():
                    continue
            except OSError:
                continue
            key = str(child)
            if key not in seen:
                seen.add(key)
                out.append(child)
            if level > 1:
                walk(child, level - 1)

    for base in bases:
        try:
            if base.is_dir():
                walk(base, depth)
        except OSError:
            continue
    return out


def _list_drives() -> list[Path]:
    """Windows：os.listdrives（3.12+）；其它平台枚举常见挂载点（两级）。"""
    try:
        return [Path(d) for d in os.listdrives()]  # type: ignore[attr-defined]
    except Exception:
        pass
    if os.name == "nt":
        roots: list[Path] = []
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            p = Path(f"{letter}:/")
            if p.exists():
                roots.append(p)
        return roots
    return _candidate_mount_roots()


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


# ================================================================ Linux 自动挂载
# 桌面环境不一定自动挂载；而“已挂载”也可能落在老代码没扫的 /run/media/<user>/。
# 这里用 lsblk 找“可移动且未挂载”的分区，再用 udisksctl（无需 root）挂上。

@dataclass(frozen=True)
class MountAttempt:
    device: str
    ok: bool
    mountpoint: Path | None
    message: str


def _run(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _lsblk_tree() -> dict | None:
    # PATH 列需要 util-linux >= 2.38；老系统退回用 NAME 拼 /dev/。
    for columns in (
        "NAME,PATH,TYPE,RM,TRAN,FSTYPE,MOUNTPOINT,LABEL",
        "NAME,TYPE,RM,TRAN,FSTYPE,MOUNTPOINT,LABEL",
    ):
        cp = _run(["lsblk", "-J", "-o", columns])
        if cp is None or cp.returncode != 0 or not (cp.stdout or "").strip():
            continue
        try:
            return json.loads(cp.stdout)
        except json.JSONDecodeError:
            continue
    return None


def _walk_blockdevices(node: dict) -> Iterable[dict]:
    yield node
    for child in node.get("children") or []:
        yield from _walk_blockdevices(child)


def removable_unmounted_partitions(tree: dict | None = None) -> list[str]:
    """返回「可移动 + 有文件系统 + 未挂载」的块设备路径（如 /dev/sdb1）。

    tree 参数供单测注入；缺省时调用 lsblk。只认 USB / 可移动介质，
    绝不碰内置磁盘（避免自动挂载用户的系统分区）。
    """
    tree = tree if tree is not None else _lsblk_tree()
    if not tree:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for top in tree.get("blockdevices", []):
        for dev in _walk_blockdevices(top):
            if dev.get("type") not in ("part", "disk"):
                continue
            if not dev.get("rm") and dev.get("tran") != "usb":
                continue
            if dev.get("mountpoint"):
                continue
            fstype = (dev.get("fstype") or "").strip().lower()
            if not fstype or fstype in SKIP_FSTYPES or fstype.startswith("crypto"):
                continue
            path = dev.get("path") or (
                f"/dev/{dev['name']}" if dev.get("name") else None
            )
            if path and path not in seen:
                seen.add(path)
                out.append(path)
    return out


def _parse_mounted_path(text: str) -> Path | None:
    """从 udisksctl 输出里取挂载点：``Mounted /dev/sdb1 at /run/media/u/CB08.``"""
    for line in text.splitlines():
        if " at " not in line:
            continue
        candidate = line.split(" at ", 1)[1].strip().rstrip(".")
        if candidate.startswith("/"):
            return Path(candidate)
    return None


def mount_removable_devices(tree: dict | None = None) -> list[MountAttempt]:
    """Linux：用 udisksctl 挂载未挂载的可移动分区（polkit 授权，无需 root）。"""
    if os.name == "nt":
        return []
    devices = removable_unmounted_partitions(tree)
    if not devices:
        return []
    udisksctl = shutil.which("udisksctl")
    if not udisksctl:
        return [
            MountAttempt(
                dev, False, None,
                f"检测到可移动设备 {dev}，但未找到 udisksctl，无法自动挂载；"
                "请手动挂载录音卡后重试。",
            )
            for dev in devices
        ]
    attempts: list[MountAttempt] = []
    for dev in devices:
        cp = _run([udisksctl, "mount", "-b", dev])
        if cp is None:
            attempts.append(
                MountAttempt(dev, False, None, f"自动挂载 {dev} 失败：无法执行 udisksctl"))
            continue
        output = f"{cp.stdout or ''}{cp.stderr or ''}".strip()
        mountpoint = _parse_mounted_path(output)
        if cp.returncode == 0:
            attempts.append(
                MountAttempt(
                    dev, True, mountpoint,
                    f"已自动挂载 {dev}"
                    + (f" → {mountpoint}" if mountpoint else ""),
                )
            )
        else:
            attempts.append(
                MountAttempt(
                    dev, False, mountpoint,
                    f"自动挂载 {dev} 未成功：{output[:200] or '未知错误'}",
                )
            )
    return attempts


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
