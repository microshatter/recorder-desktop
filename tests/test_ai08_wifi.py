"""Ai08 Wi-Fi（TCP 22000）下载测试：用假 socket 精确控制字节流切分。

重点验证协议第 7 节里最容易写错的三处：
    1) TCP 没有消息边界 → 控制帧必须凑满 4+LEN 才算一帧；
    2) 文件字节数只认目录 size，**不能在缓冲里搜结束标记**；
    3) 任何不一致都保留 .part 并抛错，不静默改名成功。
"""

from __future__ import annotations

import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from recorder_desktop.core import ai08_protocol as A
from recorder_desktop.core import ai08_wifi as W


def frame(cmd: int, payload: bytes = b"") -> bytes:
    """设备→App 方向（AC CA）。"""
    return A.build_reply(cmd, payload)


class FakeSocket:
    """按预置数据吐出字节的假 socket。

    `cuts` 是「每次 recv 最多返回几个字节」的预算序列（比真实 socket 更苛刻：
    总能切开帧头），用完后恢复为调用方请求的长度。
    """

    def __init__(self, data: bytes, cuts: list[int] | None = None) -> None:
        self.data = data
        self.pos = 0
        self.cuts = list(cuts or [])
        self.sent: list[bytes] = []
        self.closed = False

    def recv(self, count: int) -> bytes:
        if self.pos >= len(self.data):
            return b""
        limit = count
        if self.cuts:
            limit = min(count, self.cuts.pop(0))
        chunk = self.data[self.pos:self.pos + limit]
        self.pos += len(chunk)
        return chunk

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def close(self) -> None:
        self.closed = True


def make_entry(size: int, name: str = "20261026164827") -> A.Ai08Entry:
    return A.Ai08Entry(name=name, size=size, seconds=36, type=1)


def start_long(total: int = 0) -> bytes:
    return frame(A.CMD_GET_BLE_FILE,
                 bytes([A.TCP_STATE_OK]) + total.to_bytes(4, "big"))


class ReceiveFileTests(unittest.TestCase):
    def test_split_control_frame_reassembled(self) -> None:
        payload = b"AB\x00\x00\x00"  # 长格式开始帧固定 1B 状态 + 4B 长度
        stream = (frame(A.CMD_GET_BLE_FILE,
                        bytes([A.TCP_STATE_OK]) + len(payload).to_bytes(4, "big"))
                  + payload
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
        sock = FakeSocket(stream, cuts=[1, 2, 1])  # 帧头也被切开
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "x.aac.part"
            got = W.receive_file(sock, make_entry(len(payload)), part)
            self.assertEqual(got, len(payload))
            self.assertEqual(part.read_bytes(), payload)

    def test_skip_transfer_index_frames(self) -> None:
        stream = (frame(A.CMD_TRANSFER_INDEX, (1).to_bytes(4, "big") * 2)
                  + start_long(3) + b"xyz"
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "x.part"
            self.assertEqual(W.receive_file(sock, make_entry(3), part), 3)
            self.assertEqual(part.read_bytes(), b"xyz")

    def test_data_containing_end_marker_is_not_truncated(self) -> None:
        """音频内部出现 AC CA 08 01 02 也不能提前收工。"""
        body = b"\xac\xca\x08\x01\x02" + b"\xff" * 10
        stream = (start_long(len(body)) + body
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "x.part"
            self.assertEqual(W.receive_file(sock, make_entry(len(body)), part),
                             len(body))
            self.assertEqual(part.read_bytes(), body)

    def test_short_start_response_accepted(self) -> None:
        stream = (frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_OK])) + b"ok"
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "x.part"
            self.assertEqual(W.receive_file(sock, make_entry(2), part), 2)

    def test_rejected_raises(self) -> None:
        sock = FakeSocket(frame(A.CMD_GET_BLE_FILE,
                                bytes([A.TCP_STATE_REJECTED])))
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(W.WifiTransferError):
                W.receive_file(sock, make_entry(2), Path(td) / "x.part")

    def test_missing_tail_keeps_partial(self) -> None:
        stream = start_long(10) + b"1234"
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "x.part"
            with self.assertRaises(W.WifiTransferError) as ctx:
                W.receive_file(sock, make_entry(10), part)
            self.assertIsNotNone(ctx.exception.partial)
            self.assertEqual(part.read_bytes(), b"1234")

    def test_bad_end_frame_keeps_partial(self) -> None:
        stream = (start_long(2) + b"ab"
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_OK])))
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "x.part"
            with self.assertRaises(W.WifiTransferError) as ctx:
                W.receive_file(sock, make_entry(2), part)
            self.assertIsNotNone(ctx.exception.partial)

    def test_zero_size_file(self) -> None:
        stream = frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END]))
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(W.receive_file(sock, make_entry(0),
                                            Path(td) / "x.part"), 0)

    def test_progress_reports_final_total(self) -> None:
        body = b"a" * 100
        stream = (start_long(100) + body
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
        sock = FakeSocket(stream, cuts=[10] * 10)
        seen: list[tuple[int, int]] = []
        with tempfile.TemporaryDirectory() as td:
            W.receive_file(sock, make_entry(100), Path(td) / "x.part",
                           on_progress=lambda d, t: seen.append((d, t)))
        self.assertEqual(seen[-1], (100, 100))


class DownloadOneTests(unittest.TestCase):
    def _patch_socket(self, sock: FakeSocket):
        return mock.patch.object(W, "open_socket", return_value=sock)

    def test_writes_sequence_then_request(self) -> None:
        stream = (start_long(3) + b"abc"
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td, self._patch_socket(sock), \
                mock.patch.object(W, "INTER_FILE_DELAY", 0):
            res = W.download_one(make_entry(3), Path(td), W.WifiConfig(),
                                 index=(2, 5))
            self.assertEqual(res.path.name, "20261026164827.aac")
            self.assertEqual(res.size, 3)
            self.assertEqual(res.path.read_bytes(), b"abc")
            self.assertFalse(res.path.with_suffix(".aac.part").exists())
            self.assertEqual(sock.sent[0], A.build_transfer_index(2, 5))
            self.assertEqual(sock.sent[1], A.build_tcp_file_request(
                "20261026164827"))
            self.assertTrue(sock.closed)

    def test_size_mismatch_keeps_part(self) -> None:
        # 目录说 2B，设备侧截断：开始帧后的数据直接换成了控制帧
        stream = (start_long(1) + b"abc"
                  + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(W, "open_socket", return_value=sock), \
                mock.patch.object(W, "INTER_FILE_DELAY", 0):
            with self.assertRaises(W.WifiTransferError) as ctx:
                W.download_one(make_entry(2), Path(td), W.WifiConfig())
            part = ctx.exception.partial
            self.assertIsNotNone(part)
            self.assertTrue(part.exists())
            # 目录 2B / 实际流更长 → 多收的字节覆盖了结束帧，流已错位；
            # 关键是报错 + 保留 .part，绝不能把错位数据改名成 .aac
            self.assertFalse(
                [p for p in Path(td).iterdir() if p.suffix == ".aac"])

    def test_existing_target_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            existing = Path(td) / "20261026164827.aac"
            existing.write_bytes(b"old")
            stream = (start_long(2) + b"nn"
                      + frame(A.CMD_GET_BLE_FILE, bytes([A.TCP_STATE_END])))
            sock = FakeSocket(stream)
            with self._patch_socket(sock), \
                    mock.patch.object(W, "INTER_FILE_DELAY", 0):
                res = W.download_one(make_entry(2), Path(td), W.WifiConfig())
            self.assertNotEqual(res.path, existing)
            self.assertEqual(existing.read_bytes(), b"old")


class DownloadManyTests(unittest.TestCase):
    def test_sequence_position_increments(self) -> None:
        entries = [make_entry(2, "20261026100001"),
                   make_entry(3, "20261026100002")]
        stream = b"".join([
            start_long(2), b"aa", frame(A.CMD_GET_BLE_FILE,
                                        bytes([A.TCP_STATE_END])),
            start_long(3), b"bbb", frame(A.CMD_GET_BLE_FILE,
                                         bytes([A.TCP_STATE_END])),
        ])
        sock = FakeSocket(stream)
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
                W, "open_socket", return_value=sock), \
                mock.patch.object(W, "INTER_FILE_DELAY", 0), \
                mock.patch.object(W.time, "sleep", lambda *_: None):
            saved: list[Path] = []
            results = W.download_many(entries, Path(td), W.WifiConfig(),
                                      on_saved=saved.append)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(saved), 2)
        seqs = [b for b in sock.sent if b[2] == A.CMD_TRANSFER_INDEX]
        self.assertEqual([int.from_bytes(s[4:8], "big") for s in seqs], [1, 2])
        self.assertEqual([int.from_bytes(s[8:12], "big") for s in seqs], [2, 2])
        self.assertTrue(sock.closed)

    def test_empty_list_no_connection(self) -> None:
        with mock.patch.object(W, "open_socket") as opener:
            self.assertEqual(W.download_many([], Path("."), W.WifiConfig()), [])
            opener.assert_not_called()


class ConfigTests(unittest.TestCase):
    def test_defaults_match_protocol(self) -> None:
        cfg = W.WifiConfig()
        self.assertEqual((cfg.host, cfg.port), ("192.168.10.1", 22000))

    def test_validate_rejects_bad_values(self) -> None:
        with self.assertRaises(ValueError):
            W.WifiConfig(host="  ").validate()
        with self.assertRaises(ValueError):
            W.WifiConfig(port=0).validate()
        with self.assertRaises(ValueError):
            W.WifiConfig(port=70000).validate()

    def test_open_socket_binds_source(self) -> None:
        fake = mock.Mock()
        fake.recv.return_value = b""
        with mock.patch.object(socket, "create_connection",
                               return_value=fake) as cc:
            sock = W.open_socket(W.WifiConfig(bind_address="192.168.10.2"))
        self.assertIs(sock, fake)
        self.assertEqual(cc.call_args.kwargs["source_address"],
                         ("192.168.10.2", 0))
        fake.settimeout.assert_called_once()

    def test_hotspot_payload(self) -> None:
        self.assertEqual(W.enable_hotspot_payload(True), b"\x01")
        self.assertEqual(W.enable_hotspot_payload(False), b"\x00")


if __name__ == "__main__":
    unittest.main()
