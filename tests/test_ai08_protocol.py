"""Ai08（XinWu）协议层单测：帧、字段、目录、TCP 帧边界。

样例字节全部来自交付包的 2026-10-26 真机日志（evidence/ 目录），
用于保证实现与「已实测」的部分一致；推断字段（设备信息/固件版本）只断言
不抛异常、不越界，不断言语义。
"""

from __future__ import annotations

import unittest

from recorder_desktop.core import ai08_protocol as A
from recorder_desktop.core.ble import (AI08_PROFILE, QS668_PROFILE,
                                       choose_profile, uuid16)

LOG_DEVICE_INFO = bytes.fromhex(
    "77FC000077FB4000640001000700010100000000000000000000000000"
    "000000000000000000030500000300000000000000000000")
LOG_IDENTITY = bytes.fromhex("350AC8478CB065BE4D524857303030373631")
LOG_DIRECTORY_1 = bytes.fromhex("003230323631303236313634383237"
                                "0002396C0000002401")
LOG_REC_STATE_IDLE = bytes.fromhex("01")


class FrameTest(unittest.TestCase):
    def test_build_basic_commands(self) -> None:
        # 与协议第 5 节样例逐字节一致
        self.assertEqual(A.build_frame(A.CMD_START_RECORD).hex(" "),
                         "ca ac 04 00")
        self.assertEqual(A.build_frame(A.CMD_GET_RECORD_STATE).hex(" "),
                         "ca ac 0d 00")
        self.assertEqual(A.build_frame(A.CMD_WIFI_SWITCH, b"\x01").hex(" "),
                         "ca ac f3 01 01")
        self.assertEqual(A.build_frame(A.CMD_SET_PHONE_TYPE, b"\x00").hex(" "),
                         "ca ac 10 01 00")

    def test_transfer_index_sample(self) -> None:
        self.assertEqual(A.build_transfer_index(1, 2).hex(" "),
                         "ca ac 45 08 00 00 00 01 00 00 00 02")
        with self.assertRaises(ValueError):
            A.build_transfer_index(0, 2)
        with self.assertRaises(ValueError):
            A.build_transfer_index(3, 2)

    def test_time_payload_is_binary_calendar(self) -> None:
        # 协议 5.2 样例：2026-10-26 16:00:00 → 1A 0A 1A 10 00 00
        self.assertEqual(A.build_time_payload(2026, 10, 26, 16, 0, 0).hex(" "),
                         "1a 0a 1a 10 00 00")
        with self.assertRaises(ValueError):
            A.build_time_payload(1999, 1, 1, 0, 0, 0)
        with self.assertRaises(ValueError):
            A.build_time_payload(2026, 13, 1, 0, 0, 0)

    def test_ble_file_request_payload_len(self) -> None:
        frame = A.build_ble_file_request("20261026164827", 145772)
        self.assertEqual(frame[3], 18)  # 14B 文件名 + 4B offset
        self.assertEqual(frame[:4], b"\xca\xac\x08\x12")
        self.assertEqual(frame[4:18], b"20261026164827")
        self.assertEqual(frame[18:], (145772).to_bytes(4, "big"))

    def test_tcp_file_request_has_no_offset(self) -> None:
        frame = A.build_tcp_file_request("20261026164827")
        self.assertEqual(len(frame), 18)
        self.assertEqual(frame[3], 14)

    def test_ascii_name_rejects_bad_names(self) -> None:
        self.assertEqual(A.ascii_name("20261026164827.aac"), b"20261026164827")
        for bad in ("2026-10-26", "2026102616482", "20261026164827x"):
            with self.assertRaises(ValueError):
                A.ascii_name(bad)

    def test_payload_limit(self) -> None:
        with self.assertRaises(ValueError):
            A.build_frame(0x01, b"\x00" * 256)

    def test_directions_have_distinct_headers(self) -> None:
        """App→Dev 是 CA AC，Dev→App 是 AC CA；写反了解析器会全部丢弃。"""
        self.assertEqual(A.build_frame(0x0D)[:2], bytes.fromhex("CAAC"))
        self.assertEqual(A.build_reply(0x0D)[:2], bytes.fromhex("ACCA"))
        parser = A.FrameParser()
        self.assertEqual([f.cmd for f in parser.feed(A.build_reply(0x0D, b"\x01"))],
                         [0x0D])
        self.assertEqual(list(A.FrameParser().feed(A.build_frame(0x0D, b"\x01"))),
                         [], "设备方向解析器不应接受 CA AC")


class ParserTest(unittest.TestCase):
    def test_parse_single_frame(self) -> None:
        frame = A.parse_frame(bytes.fromhex("ACCA0D0101"))
        self.assertEqual(frame.cmd, 0x0D)
        self.assertEqual(frame.payload, b"\x01")
        self.assertEqual(frame.hex(), "AC CA 0D 01 01")

    def test_parse_rejects_trailing_garbage(self) -> None:
        with self.assertRaises(ValueError):
            A.parse_frame(bytes.fromhex("ACCA0D0101FF"))

    def test_stream_parser_handles_split_and_coalesced(self) -> None:
        raw = bytes.fromhex("ACCA020102") + bytes.fromhex("ACCA5212") + LOG_IDENTITY
        parser = A.FrameParser()
        # 故意逐字节喂入：模拟一个通知拆成多段
        frames = []
        for i in range(len(raw)):
            frames.extend(parser.feed(raw[i:i + 1]))
        self.assertEqual([f.cmd for f in frames], [0x02, 0x52])
        self.assertTrue(A.is_directory_end(frames[0].payload))
        self.assertEqual(frames[1].payload, LOG_IDENTITY)

    def test_parser_resyncs_on_noise(self) -> None:
        parser = A.FrameParser()
        frames = list(parser.feed(b"\x00\x11" + bytes.fromhex("ACCA0400")))
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].cmd, A.CMD_START_RECORD)


class DecodeTest(unittest.TestCase):
    def test_directory_entry_from_log(self) -> None:
        entry = A.decode_directory_payload(LOG_DIRECTORY_1)[0]
        # 日志：20261026164827 / 145772B / 36 秒 / 类型 01 / 标记 00
        self.assertEqual(entry.name, "20261026164827")
        self.assertEqual(entry.size, 145772)
        self.assertEqual(entry.seconds, 36)
        self.assertEqual(entry.type, 1)
        self.assertEqual(entry.marker, 0)
        self.assertEqual(entry.filename, "20261026164827.aac")
        self.assertEqual(entry.display_name, "2026-10-26 16:48:27")

    def test_directory_end_marker(self) -> None:
        self.assertTrue(A.is_directory_end(b"\x02"))
        self.assertEqual(A.decode_directory_payload(b"\x02"), [])

    def test_directory_unknown_length_is_loud(self) -> None:
        with self.assertRaises(ValueError):
            A.decode_directory_payload(b"\x00" * 10)

    def test_identity_from_log(self) -> None:
        ident = A.decode_identity(LOG_IDENTITY)
        self.assertEqual(ident.mac_display, "C8:47:8C:B0:65:BE")
        self.assertEqual(ident.serial_display, "MRHW000761")

    def test_device_info_from_log(self) -> None:
        info = A.decode_device_info(LOG_DEVICE_INFO)
        # 唯一可确认的字段：第 8 字节 0x64 = 100（满电），与日志一致
        self.assertEqual(info.battery, 100)
        self.assertTrue(info.fields_verified)
        # 前 16B 原样以 4 个 BE32 暴露，供真机对照，不解释语义
        self.assertEqual(info.raw_u32, (0x77FC0000, 0x77FB4000, 0x64000100,
                                        0x07000101))
        self.assertFalse(info.capacity_known)
        with self.assertRaises(ValueError):
            A.decode_device_info(b"\x00" * 8)

    def test_record_state(self) -> None:
        self.assertEqual(A.decode_record_state(LOG_REC_STATE_IDLE),
                         A.REC_STATE_IDLE)
        with self.assertRaises(ValueError):
            A.decode_record_state(b"")

    def test_wifi_credentials(self) -> None:
        self.assertEqual(A.decode_wifi_credentials("Ai08-1234,secret123".encode()),
                         ("Ai08-1234", "secret123"))
        self.assertEqual(A.decode_wifi_credentials(b"Ai08-1234,"),
                         ("Ai08-1234", ""))
        with self.assertRaises(ValueError):
            A.decode_wifi_credentials(b"no-separator")


class ProfileTest(unittest.TestCase):
    def test_uuids_match_protocol(self) -> None:
        self.assertEqual(uuid16(0xD0D0), "0000d0d0-0000-1000-8000-00805f9b34fb")
        self.assertEqual(AI08_PROFILE.service_uuid, uuid16(0xD0D0))
        self.assertEqual(AI08_PROFILE.write_uuid, uuid16(0xD0D1))
        self.assertEqual([u for u, _, _ in AI08_PROFILE.notify],
                         [uuid16(0xD0D3), uuid16(0xD0D4), uuid16(0xD0D2)])

    def test_choose_profile(self) -> None:
        self.assertIs(choose_profile([uuid16(0xD0D0)]), AI08_PROFILE)
        self.assertIs(choose_profile([uuid16(0xAE20)]), QS668_PROFILE)
        self.assertIsNone(choose_profile([uuid16(0x1800)]))
        # 广播里出现过 A0A0，连接后是 D0D0：只认后者
        self.assertIsNone(choose_profile([uuid16(0xA0A0)]))


if __name__ == "__main__":
    unittest.main()
