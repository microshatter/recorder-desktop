"""Ai08Recorder 高层逻辑测试：命令配对、0x44 插队、目录结束帧、下载路由。

不碰真实 BLE：注入假 transport，只验证「帧进来怎么分派、命令怎么等应答」。
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Optional

from recorder_desktop.core import ai08_protocol as A
from recorder_desktop.core.ai08_device import Ai08Error, Ai08Recorder
from recorder_desktop.core.models import FileInfo


def frame(cmd: int, payload: bytes = b"") -> bytes:
    """设备→App 方向（AC CA）。用 build_frame 会得到 CA AC，解析器不认。"""
    return A.build_reply(cmd, payload)


def dir_entry(name: str, size: int, seconds: int = 36) -> bytes:
    return (b"\x00" + name.encode("ascii") + size.to_bytes(4, "big")
            + seconds.to_bytes(4, "big") + b"\x01")


class FakeTransport:
    """记录写出的帧，并允许测试手动触发通知回调。

    注意：`on_main` / `on_file` / `on_audio` 是 **transport 上**的属性，
    由 Ai08Recorder.__init__ 注册；测试必须调 `self.tr.on_main(...)`。
    """

    def __init__(self) -> None:
        self.profile = None
        self.is_connected = True
        self.services = []
        self.written: list[tuple[bytes, bool]] = []
        self.on_main = None
        self.on_file = None
        self.on_audio = None
        self.on_disconnect = None
        self._auto: Optional[dict[int, bytes]] = None

    def auto_reply(self, mapping: dict[int, bytes]) -> None:
        """write 时立即回一帧，模拟设备应答。"""
        self._auto = mapping

    async def write_frame(self, data: bytes, atomic: bool = False) -> None:
        self.written.append((bytes(data), atomic))
        if self._auto and len(data) >= 3:
            reply = self._auto.get(data[2])
            if reply is not None and self.on_main is not None:
                self.on_main(reply)

    async def disconnect(self) -> None:
        self.is_connected = False


def run(coro):
    return asyncio.run(coro)


class Ai08RecorderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.tr = FakeTransport()
        # Ai08Recorder.__init__ 会绑定 on_main/on_file/on_audio，此处换成假 transport
        self.rec = Ai08Recorder(self.out)
        self.rec.transport = self.tr
        self.rec.transport.on_main = self.rec._feed_control
        self.rec.transport.on_file = self.rec._feed_file_data
        self.rec.transport.on_audio = self.rec._feed_audio

    def tearDown(self) -> None:
        self.tmp.cleanup()

    async def _connect(self) -> None:
        # _command 依赖 _lock / _loop，正常由 connect() 初始化
        self.rec._loop = asyncio.get_running_loop()
        self.rec._lock = asyncio.Lock()

    # ---------------- 命令配对 ----------------
    def test_command_matches_by_cmd(self) -> None:
        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_GET_RECORD_STATE: frame(
                A.CMD_GET_RECORD_STATE, b"\x01")})
            return await self.rec.read_record_state()
        self.assertEqual(run(go()), 1)
        self.assertEqual(self.tr.written[0][0], A.build_frame(A.CMD_GET_RECORD_STATE))
        self.assertTrue(self.tr.written[0][1], "Ai08 帧应一次写入")

    def test_async_status_not_treated_as_reply(self) -> None:
        """0x44 插在 0D 应答之前：必须跳过，不能当 0D 的结果。"""
        async def go():
            await self._connect()
            events = []
            self.rec.on_ai08_event = lambda f: events.append(f.cmd)

            async def writer():
                await asyncio.sleep(0)
                self.tr.on_main(frame(A.CMD_DEVICE_STATUS, b"\x00"))
                self.tr.on_main(frame(A.CMD_GET_RECORD_STATE, b"\x02"))

            task = asyncio.create_task(writer())
            state = await self.rec.read_record_state()
            await task
            return state, events
        state, events = run(go())
        self.assertEqual(state, 2)
        self.assertEqual(events, [A.CMD_DEVICE_STATUS])

    def test_timeout_raises_ai08_error(self) -> None:
        async def go():
            await self._connect()
            await self.rec._command(A.CMD_GET_RECORD_STATE, timeout=0.05)
        with self.assertRaises(Ai08Error) as ctx:
            run(go())
        self.assertIn("无应答", str(ctx.exception))

    def test_not_connected_raises(self) -> None:
        self.tr.is_connected = False
        with self.assertRaises(Ai08Error):
            run(self.rec.read_record_state())

    # ---------------- 目录 ----------------
    def test_directory_assembled_until_end_marker(self) -> None:
        entry_a = dir_entry("20261026164827", 145772)
        entry_b = dir_entry("20261026164828", 30716, 12)

        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_GET_DIRECTORY: frame(
                A.CMD_GET_DIRECTORY, entry_a)})
            task = asyncio.create_task(self.rec.get_file_list())
            await asyncio.sleep(0.02)
            # 多帧累加（条目必须是 24B 的整数倍），最后给结束帧
            self.tr.on_main(frame(A.CMD_GET_DIRECTORY, entry_b))
            self.tr.on_main(frame(A.CMD_GET_DIRECTORY, bytes([2])))
            return await task
        entries = run(go())
        self.assertEqual([e.name for e in entries],
                         ["20261026164827", "20261026164828"])
        self.assertEqual(entries[0].size, 145772)
        self.assertEqual(entries[0].seconds, 36)

    def test_directory_idle_fallback(self) -> None:
        """结束帧没来时，空闲 1.5s 也要收工（协议可能省略结束帧）。"""
        entry = dir_entry("20261026164827", 100)

        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_GET_DIRECTORY: frame(
                A.CMD_GET_DIRECTORY, entry)})
            import recorder_desktop.core.ai08_device as D
            old = D.DIRECTORY_IDLE
            D.DIRECTORY_IDLE = 0.1
            try:
                return await self.rec.get_file_list(timeout=3)
            finally:
                D.DIRECTORY_IDLE = old
        entries = run(go())
        self.assertEqual(len(entries), 1)

    def test_marker_zero_entries_kept(self) -> None:
        """首字节 00 是合法条目，不能被当空位过滤。"""
        payload = dir_entry("20261026164827", 10) + dir_entry("20261026164829", 20)

        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_GET_DIRECTORY: frame(
                A.CMD_GET_DIRECTORY, payload)})
            task = asyncio.create_task(self.rec.get_file_list())
            await asyncio.sleep(0.02)
            self.tr.on_main(frame(A.CMD_GET_DIRECTORY, bytes([2])))
            return await task
        self.assertEqual(len(run(go())), 2)

    # ---------------- 状态 / 身份 / 热点 ----------------
    def test_read_status_battery_and_identity(self) -> None:
        info = bytes([0x77, 0xFC, 0, 0, 0x77, 0xFB, 0x40, 0, 0x64, 0x00,
                      0x01, 0x00, 0x07, 0x00, 0x01, 0x01]) + b"\x00" * 36
        ident = bytes.fromhex("0001") + bytes.fromhex("c8478cb065be") + \
            b"MRHW000761"

        async def go():
            await self._connect()
            self.tr.auto_reply({
                A.CMD_GET_DEVICE_INFO: frame(A.CMD_GET_DEVICE_INFO, info),
                A.CMD_GET_RECORD_STATE: frame(A.CMD_GET_RECORD_STATE, b"\x01"),
                A.CMD_GET_IDENTITY: frame(A.CMD_GET_IDENTITY, ident),
            })
            return await self.rec.read_status()
        status = run(go())
        self.assertEqual(status.status.battery, 100)
        self.assertEqual(status.status.state_key, "ai08_state_idle")
        self.assertEqual(status.status.identity.serial_display, "MRHW000761")
        self.assertIsNone(status.status.used_bytes, "容量未证实，必须留空")

    def test_set_hotspot_returns_credentials(self) -> None:
        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_WIFI_SWITCH: frame(
                A.CMD_WIFI_SWITCH, "Ai08-1234,abc12345".encode())})
            return await self.rec.set_hotspot(True)
        self.assertEqual(run(go()), ("Ai08-1234", "abc12345"))
        self.assertEqual(self.tr.written[0][0], A.build_frame(A.CMD_WIFI_SWITCH, b"\x01"))

    def test_set_hotspot_off_skips_parse(self) -> None:
        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_WIFI_SWITCH: frame(A.CMD_WIFI_SWITCH,
                                                         b"")})
            return await self.rec.set_hotspot(False)
        self.assertEqual(run(go()), ("", ""))
        self.assertEqual(self.tr.written[0][0], A.build_frame(A.CMD_WIFI_SWITCH, b"\x00"))

    def test_initialize_sends_no_destructive_command(self) -> None:
        async def go():
            await self._connect()
            self.tr.auto_reply({
                A.CMD_SET_PHONE_TYPE: frame(A.CMD_SET_PHONE_TYPE, b"\x00"),
                A.CMD_SET_TIME: frame(A.CMD_SET_TIME, b"\x00"),
                A.CMD_GET_RECORD_STATE: frame(A.CMD_GET_RECORD_STATE, b"\x01"),
                A.CMD_GET_DIRECTORY: frame(A.CMD_GET_DIRECTORY, bytes([2])),
            })
            await self.rec.initialize()
        run(go())
        sent = [w[0][2] for w in self.tr.written]
        self.assertEqual(sent[:2], [A.CMD_SET_PHONE_TYPE, A.CMD_SET_TIME])
        for forbidden in (A.CMD_FORMAT, A.CMD_FACTORY_RESET, A.CMD_DELETE_FILE,
                          A.CMD_OTA_BEGIN):
            self.assertNotIn(forbidden, sent)

    # ---------------- 文件列表 / 删除 ----------------
    def test_get_files_unified_view(self) -> None:
        self.rec.entries = [A.Ai08Entry("20261026164827", 145772, 36)]
        files = [
            FileInfo(name=e.display_name, size=e.size, duration=e.seconds,
                     display=e.filename, entry=e) for e in self.rec.entries]
        self.assertEqual(files[0].display, "20261026164827.aac")
        self.assertEqual(files[0].name, "2026-10-26 16:48:27")

    def test_delete_sends_ascii_name_only(self) -> None:
        entry = A.Ai08Entry("20261026164827", 100, 10)

        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_DELETE_FILE: frame(A.CMD_DELETE_FILE,
                                                         b"\x00")})
            self.rec.entries = [entry]
            return await self.rec.delete_file(FileInfo("x", 100, 10, entry=entry))
        self.assertEqual(run(go()), 0)
        self.assertEqual(self.tr.written[0][0],
                         A.build_frame(A.CMD_DELETE_FILE, b"20261026164827"))
        self.assertEqual(self.rec.entries, [])

    def test_delete_failure_raises(self) -> None:
        entry = A.Ai08Entry("20261026164827", 100, 10)

        async def go():
            await self._connect()
            self.tr.auto_reply({A.CMD_DELETE_FILE: frame(A.CMD_DELETE_FILE,
                                                         b"\x01")})
            await self.rec.delete_file(FileInfo("x", 100, 10, entry=entry))
        with self.assertRaises(Ai08Error):
            run(go())

    # ---------------- BLE 下载（保守策略） ----------------
    def test_ble_download_accumulates_to_size(self) -> None:
        entry = A.Ai08Entry("20261026164827", 6, 1)

        async def go():
            self.rec._loop = asyncio.get_running_loop()
            task = asyncio.create_task(self.rec.download_ble(entry))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.tr.on_file(b"\xff\xf1\x00\x00")  # 首 2B 是 ADTS 同步字
            self.tr.on_file(b"\x00\x00")
            return await task
        path = run(go())
        self.assertEqual(path.name, "20261026164827.aac")
        self.assertEqual(path.read_bytes()[:2], b"\xff\xf1")
        self.assertEqual(self.tr.written[0][0],
                         A.build_ble_file_request("20261026164827", 0))

    def test_ble_download_interrupt_keeps_part(self) -> None:
        entry = A.Ai08Entry("20261026164827", 10, 1)

        async def go():
            import recorder_desktop.core.ai08_device as D
            old = D.TRANSFER_IDLE
            D.TRANSFER_IDLE = 0.05
            try:
                self.rec._loop = asyncio.get_running_loop()
                task = asyncio.create_task(self.rec.download_ble(entry))
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.tr.on_file(b"\xff\xf1\x00\x00")
                with self.assertRaises(Ai08Error):
                    await task
            finally:
                D.TRANSFER_IDLE = old
        run(go())
        parts = list(self.out.glob("*.part"))
        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].read_bytes(), b"\xff\xf1\x00\x00")

    def test_ble_download_refuses_concurrent(self) -> None:
        self.rec._file_active = True
        with self.assertRaises(Ai08Error):
            run(self.rec.download_ble(A.Ai08Entry("20261026164827", 1, 1)))

    def test_file_data_ignored_without_session(self) -> None:
        self.tr.on_file(b"\x00" * 32)  # 不应抛错、不应建文件
        self.assertEqual(list(self.out.glob("*")), [])

    # ---------------- Wi-Fi 路由 ----------------
    def test_download_wifi_delegates_to_download_many(self) -> None:
        from unittest import mock
        from recorder_desktop.core import ai08_device as D

        entry = A.Ai08Entry("20261026164827", 4, 1)
        fake = mock.Mock(return_value=["res"])
        files = [FileInfo("x", 4, 1, entry=entry)]

        async def go():
            with mock.patch.object(D, "download_many", fake):
                return await self.rec.download_wifi(files)
        self.assertEqual(run(go()), ["res"])
        args = fake.call_args.args
        self.assertEqual(args[0], [entry])  # FileInfo 已解包为 entry
        self.assertEqual(args[1], self.out)


if __name__ == "__main__":
    unittest.main()
