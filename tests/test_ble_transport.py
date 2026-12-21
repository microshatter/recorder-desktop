"""BleTransport 单测：用假 BleakClient 验证 bleak 3.x 的 API 用法，
不需要真机、不需要蓝牙适配器。

重点回归：
  1. pair() 不能对裸 BleakClient 调 .pair()（bleak 3.x 会 AssertionError），
     非 Windows 必须用 BleakClient(..., pair=True) 让 connect() 内部完成配对；
  2. connect() 用 client.services（bleak 3.x 已删除 get_services()）；
  3. 连接失败后的清理回调不应把「从未连上」误报成「设备已断开」。
"""
from __future__ import annotations

import unittest
from unittest import mock

from recorder_desktop.core import bletransport as ble


class FakeCharacteristic:
    def __init__(self, uuid: str) -> None:
        self.uuid = uuid


class FakeService:
    def __init__(self, uuid: str, chars: list[str]) -> None:
        self.uuid = uuid
        self.characteristics = [FakeCharacteristic(c) for c in chars]


class FakeServices:
    def __init__(self, services: list[FakeService]) -> None:
        self._services = services

    def __iter__(self):
        return iter(self._services)


def default_services() -> FakeServices:
    return FakeServices([
        FakeService(ble.SERVICE_UUID, [
            ble.CHAR_WRITE, ble.CHAR_NOTIFY_MAIN, ble.CHAR_NOTIFY_KEY,
        ]),
    ])


class FakeDevice:
    name = "QS668"
    address = "AA:BB:CC:DD:EE:FF"


class FakeClient:
    """最小 BleakClient 替身（bleak 3.x 签名）。"""

    instances: list["FakeClient"] = []

    def __init__(self, target, disconnected_callback=None, pair=False):
        self.target = target
        self.disconnected_callback = disconnected_callback
        self.pair_flag = pair
        self.connected = False
        self._services = default_services()
        self.notifications: list[str] = []
        self.services_exc: Exception | None = None
        self.pair_called = False
        FakeClient.instances.append(self)

    async def connect(self, **kwargs):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def start_notify(self, uuid, callback):
        self.notifications.append(uuid)

    async def pair(self, *args, **kwargs):  # 不应被调用
        self.pair_called = True

    @property
    def services(self):
        return self._services

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def mtu_size(self) -> int:
        return 185


class PairTest(unittest.IsolatedAsyncioTestCase):
    async def test_pair_uses_pair_true_connect(self) -> None:
        FakeClient.instances.clear()
        transport = ble.BleTransport()
        with mock.patch.object(ble, "BleakClient", FakeClient):
            ok = await transport.pair(FakeDevice())

        self.assertTrue(ok)
        self.assertEqual(len(FakeClient.instances), 1)
        client = FakeClient.instances[0]
        # bleak 3.x 的可靠做法：pair=True 交给后端在 connect() 里完成
        self.assertTrue(client.pair_flag)
        self.assertFalse(client.pair_called)
        # 配对成功后应断开，不把临时连接留给上层
        self.assertFalse(client.connected)


class ConnectTest(unittest.IsolatedAsyncioTestCase):
    async def test_connect_uses_services_property(self) -> None:
        FakeClient.instances.clear()
        transport = ble.BleTransport()
        with mock.patch.object(ble, "BleakClient", FakeClient):
            await transport.connect(FakeDevice())

        client = FakeClient.instances[0]
        self.assertTrue(transport.is_connected)
        self.assertEqual(
            client.notifications,
            [ble.CHAR_NOTIFY_MAIN, ble.CHAR_NOTIFY_KEY],
        )

    async def test_connect_retries_after_timeout(self) -> None:
        class SlowClient(FakeClient):
            async def connect(self, **kwargs):
                import asyncio
                await asyncio.sleep(1.0)  # 必然被 wait_for 取消

        FakeClient.instances.clear()
        transport = ble.BleTransport()
        transport.CONNECT_TIMEOUT = 0.05
        transport.RETRY_WAIT_TIMEOUT = 0
        with mock.patch.object(ble, "BleakClient", SlowClient):
            with self.assertRaises(RuntimeError) as ctx:
                await transport.connect(FakeDevice())
        self.assertIn("蓝牙连接超时", str(ctx.exception))
        # 标准模式：2 次尝试（而不是旧 quick 模式的 1 次）
        self.assertEqual(len(FakeClient.instances), 2)

    async def test_timeout_with_link_up_reports_service_discovery(self) -> None:
        class HangingDiscoveryClient(FakeClient):
            async def connect(self, **kwargs):
                import asyncio
                self.connected = True  # 链路已建立，卡在 GATT 服务发现
                await asyncio.sleep(1.0)

        FakeClient.instances.clear()
        transport = ble.BleTransport()
        transport.CONNECT_TIMEOUT = 0.05
        transport.RETRY_WAIT_TIMEOUT = 0
        with mock.patch.object(ble, "BleakClient", HangingDiscoveryClient):
            with self.assertRaises(RuntimeError) as ctx:
                await transport.connect(FakeDevice())
        self.assertIn("服务发现", str(ctx.exception))

    async def test_services_error_does_not_fail_connect(self) -> None:
        class BrokenServicesClient(FakeClient):
            @property
            def services(self):
                raise RuntimeError("services unavailable")

        FakeClient.instances.clear()
        transport = ble.BleTransport()
        with mock.patch.object(ble, "BleakClient", BrokenServicesClient):
            await transport.connect(FakeDevice())
        self.assertTrue(transport.is_connected)


class DisconnectCallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_ignores_inactive_client(self) -> None:
        transport = ble.BleTransport()
        called: list[bool] = []
        transport.on_disconnect = lambda: called.append(True)

        active = object()
        stale = object()
        transport._client = active

        transport._handle_disconnect(stale)
        self.assertEqual(called, [])
        self.assertIs(transport._client, active)

        transport._handle_disconnect(active)
        self.assertEqual(called, [True])
        self.assertIsNone(transport._client)


class ErrorMessageTest(unittest.TestCase):
    def test_authentication_error_suggests_pairing(self) -> None:
        msg = ble._describe_ble_error(
            Exception("Operation failed with ATT error: 0x05 "
                      "(Insufficient Authentication)"))
        self.assertIsNotNone(msg)
        self.assertIn("配对", msg)


class TimeoutMessageTest(unittest.TestCase):
    def test_service_discovery_message(self) -> None:
        msg = ble._describe_connect_timeout("service_discovery", 12.0, 12.0)
        self.assertIn("服务发现", msg)
        if ble.sys.platform.startswith("linux"):
            # 已知 BlueZ 兼容性问题：设备不响应 0x2801 次要服务发现
            self.assertIn("0x2801", msg)

    def test_timeout_message_is_platform_specific(self) -> None:
        msg = ble._describe_connect_timeout("connect", 8.0, 6.0)
        self.assertIn("8", msg)  # 实际等待时间
        self.assertIn("蓝牙连接超时", msg)
        with mock.patch.object(ble.sys, "platform", "linux"):
            linux_msg = ble._describe_connect_timeout("connect", 6.0, 6.0)
        self.assertIn("bluetoothctl", linux_msg)
        with mock.patch.object(ble.sys, "platform", "win32"):
            win_msg = ble._describe_connect_timeout("connect", 6.0, 6.0)
        self.assertIn("配对", win_msg)


if __name__ == "__main__":
    unittest.main()
