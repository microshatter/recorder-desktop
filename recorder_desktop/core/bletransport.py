"""BLE 传输层（bleak）：扫描、连接、Notify 订阅与写入，支持两种录音卡。

设备差异收进 `BleProfile`，其余流程（Windows MTA 工作线程、配对、重试、
断线回调投递）完全共用：

    QS668（旧卡） 服务 AE20 / 写 AE21 / 通知 AE22（必需）+ AE23（按键，尽力）
    Ai08（新卡）  服务 D0D0 / 写 D0D1 / 通知 D0D3（控制，必需）、
                  D0D4（文件数据）、D0D2（音频），可选通道各自独立回调

关键约束（历史调试结论，勿删）：2-2 文件导入请求帧（QS668，36B）必须一次
GATT 写入，不允许分包器拆分（拆成 20+16 会稳定返回"文件不存在"）——
见 `write_frame(atomic=True)`。
"""
from __future__ import annotations
import asyncio
import logging
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Optional, TypeVar
from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

logger = logging.getLogger(__name__)

# ============================================================================
# Windows + PyInstaller(打包后) 专用：MTA 工作线程。
#
# 现象：打包的 EXE 里调用 bleak（扫描/连接）时抛
#   BleakError: Thread is configured for Windows GUI but callbacks are not working.
#              Suspect unwanted side effects from importing 'pythoncom'.
#
# 根因：PyInstaller 的 pywin32 hook 会在程序入口前把主线程 COM 模型锁死在
# STA(APARTMENTTHREADED)/MAIN_STA，而 bleak 的 WinRT 后端需要
# COINIT_MULTITHREADED (MTA)；SetTimer 回调需要消息泵，STA 线程没泵就超时。
#
# 解决方案：所有 bleak 相关协程（scan/pair/connect/disconnect/write）统一丢
# 到单独的"BLE-MTA-Worker"线程里执行。该线程从未被任何代码初始化过 COM，
# bleak/winsdk 会自己用 MTA 初始化 → 回调正常 → 扫描连接均 OK。
#
# 跨线程回调：notify/disconnect 等 BLE 回调在 MTA 线程里被调用时，通过
# caller_loop.call_soon_threadsafe 投递回 API 调用方的事件循环。
# ============================================================================
_T = TypeVar("_T")


class _MtaWorker:
    """封装长期存活的 MTA 工作线程 + 专属 asyncio 事件循环。"""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # 只在 Windows 启用；Linux/macOS 直接在调用者 loop 里跑
        self._enabled = sys.platform.startswith("win")

    # ---- 生命周期 ----
    def _ensure_started(self) -> None:
        if self._thread is not None or not self._enabled:
            return
        self._thread = threading.Thread(
            target=self._thread_main, name="BLE-MTA-Worker", daemon=True)
        self._thread.start()
        if not self._ready_evt.wait(timeout=10):
            raise RuntimeError("BLE 工作线程启动超时（请重试）")

    def _thread_main(self) -> None:
        try:
            # 显式用 MTA 初始化 COM（bleak/winsdk 若未初始化会自己做，
            # 这里先把它锁死到 MTA，避免 bleak 多线程下的竞态）
            if sys.platform.startswith("win"):
                try:
                    import ctypes as _ct
                    _COINIT_MULTITHREADED = 0x0
                    _ct.WinDLL("ole32").CoInitializeEx(None, _COINIT_MULTITHREADED)
                except Exception:
                    pass
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
        finally:
            self._ready_evt.set()
        # 永久运行；程序退出 daemon=True 会自动杀
        try:
            self._loop.run_forever()
        finally:
            try:
                self._loop.close()
            except Exception:
                pass
            if sys.platform.startswith("win"):
                try:
                    import ctypes as _ct
                    _ct.WinDLL("ole32").CoUninitialize()
                except Exception:
                    pass

    def restart(self) -> None:
        """重启 MTA 工作线程（当 BLE 操作阻塞事件循环时用于恢复）。"""
        old_loop = self._loop
        old_thread = self._thread
        # 标记旧 loop 停止
        if old_loop:
            try:
                old_loop.call_soon_threadsafe(old_loop.stop)
            except Exception:
                pass
        # 重置状态，下次 run() 时会自动启动新线程
        self._loop = None
        self._thread = None
        self._ready_evt = threading.Event()

    # ---- 公共 API：把一个协程/工厂丢到 MTA loop 执行，对调用方表现为 awaitable ----
    async def run(self, coro_factory: Callable[[], Awaitable[_T]],
                  *, caller_loop: Optional[asyncio.AbstractEventLoop] = None) -> _T:
        """
        coro_factory: 一个 0 参的工厂函数，返回 awaitable（必须是工厂而不是直接传
            coroutine 对象，因为 coroutine 绑定创建 loop，跨线程跑会炸）。
        """
        if not self._enabled:
            # 非 Windows：直接在当前 loop 跑，保证行为一致
            return await coro_factory()
        self._ensure_started()
        assert self._loop is not None
        # 用 run_coroutine_threadsafe 把协程塞到 MTA loop，拿到 concurrent.futures.Future
        fut = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
        # 对当前 caller_loop 暴露一个 asyncio Future
        return await asyncio.wrap_future(fut, loop=caller_loop)


# 全局单例：整个进程共享一个 MTA 线程
_MTA = _MtaWorker()


def _run_in_mta(coro_factory: Callable[[], Awaitable[_T]]) -> Awaitable[_T]:
    """顶层便利函数：等价于 _MTA.run()，自动获取当前 caller_loop。"""
    return _MTA.run(coro_factory)

def _uuid16(short: int) -> str:
    """16bit UUID 扩展为 128bit 标准形式。"""
    return f"0000{short:04x}-0000-1000-8000-00805f9b34fb"
# ---- QS668（旧卡）常量：保留旧名，上游 device.py 仍在引用
SERVICE_UUID = _uuid16(0xAE20)
CHAR_WRITE = _uuid16(0xAE21)
CHAR_NOTIFY_MAIN = _uuid16(0xAE22)
CHAR_NOTIFY_KEY = _uuid16(0xAE23)
# ---- Ai08（新卡，XinWu 协议 V1.0）
AI08_SERVICE_UUID = _uuid16(0xD0D0)
AI08_CHAR_WRITE = _uuid16(0xD0D1)
AI08_CHAR_AUDIO = _uuid16(0xD0D2)
AI08_CHAR_CONTROL = _uuid16(0xD0D3)
AI08_CHAR_FILE = _uuid16(0xD0D4)
DEFAULT_CHUNK = 20  # 未协商 MTU 时的保守单包载荷
# 已知设备型号关键字：旧卡 QS668 / CB08（厂商测试页），新卡广播名 Ai08
QS668_NAME_KEYWORDS = ("cb08", "qs668")
AI08_NAME_KEYWORDS = ("ai08",)
DEVICE_NAME_KEYWORDS = QS668_NAME_KEYWORDS + AI08_NAME_KEYWORDS


@dataclass(frozen=True)
class BleProfile:
    """一款录音卡的 GATT 布局。连接/订阅流程按它走，命令语义由上层决定。"""

    key: str
    label: str
    service_uuid: str
    write_uuid: str
    # 通知通道：(uuid, 回调属性名, 是否必需)
    notify: tuple[tuple[str, str, bool], ...]
    name_keywords: tuple[str, ...]
    # 未请求 MTU 时的保守单包载荷；Ai08 请求 512，QS668 沿用 bleak 默认协商
    default_chunk: int = 20
    request_mtu: int = 0  # >0 时连接后显式 request_mtu
    ios_mtu_hint: int = 0  # Windows/WinRT 不走 request_mtu，只记日志

    def supports_service(self, service_uuids: Sequence[str]) -> bool:
        return self.service_uuid in service_uuids

    def matches_name(self, name: str) -> bool:
        low = (name or "").lower()
        return any(k in low for k in self.name_keywords)


QS668_PROFILE = BleProfile(
    key="qs668",
    label="QS668 / CB08",
    service_uuid=SERVICE_UUID,
    write_uuid=CHAR_WRITE,
    notify=((CHAR_NOTIFY_MAIN, "main", True),
            (CHAR_NOTIFY_KEY, "key", False)),
    name_keywords=QS668_NAME_KEYWORDS,
    default_chunk=DEFAULT_CHUNK,
)

AI08_PROFILE = BleProfile(
    key="ai08",
    label="Ai08",
    service_uuid=AI08_SERVICE_UUID,
    write_uuid=AI08_CHAR_WRITE,
    notify=((AI08_CHAR_CONTROL, "main", True),
            (AI08_CHAR_FILE, "file", False),
            (AI08_CHAR_AUDIO, "audio", False)),
    name_keywords=AI08_NAME_KEYWORDS,
    default_chunk=DEFAULT_CHUNK,
    request_mtu=512,  # 协议第 3 节：实测协商到 512；实际以协商结果为准
)

PROFILES: tuple[BleProfile, ...] = (QS668_PROFILE, AI08_PROFILE)
PROFILES_BY_KEY: Mapping[str, BleProfile] = {p.key: p for p in PROFILES}


def choose_profile(service_uuids: Sequence[str]) -> Optional[BleProfile]:
    """按已枚举的 GATT 服务判定卡型；广播里的服务列表不可靠，以连接为准。"""
    for profile in PROFILES:
        if profile.supports_service(service_uuids):
            return profile
    return None

# WinError → 中文友好提示（对应 bleak 在 Windows 上常见的适配器错误）
#   -2147020577 = 0x800710DF = HRESULT_FROM_WIN32(ERROR_DEVICE_NOT_AVAILABLE)
#   -2147467259 = 0x80004005 = E_FAIL（一般也是蓝牙关了/适配器 hang）
#   -2147024809 = 0x80070057 = E_INVALIDARG
#   -2147467260 = 0x80004004 = E_ABORT「已中止操作」—— 刚配对完就立即连接、
#                   或上一个 BLE 客户端未断开就新建连接时，WinRT GATT 异步
#                   操作会被 COM 层主动 cancel。不是"蓝牙接口不可用"，通常
#                   重试 / 断开旧连接 / 再等几秒即可。
#   -2147417842 = 0x8001010E = RPC_E_WRONG_THREAD / E_NOINTERFACE 变体，
#                   同样提示清理后重试。
_WINERROR_HINTS = {
    -2147020577: (
        "蓝牙未开启或适配器未就绪。请在 Windows 设置 → 蓝牙和其他设备 中打开蓝牙，"
        "并确保以下服务正在运行：蓝牙音频网关服务 / Bluetooth Support Service / "
        "设备关联服务。然后重试。"
    ),
    -2147467259: (
        "蓝牙适配器未就绪（未启用或驱动异常）。请检查 Windows 设置中蓝牙是否已开启，"
        "或在设备管理器中确认蓝牙适配器工作正常后重试。"
    ),
    -2147023922: (
        "未找到蓝牙适配器。请确认电脑带有蓝牙功能，且在设备管理器中没有被禁用。"
    ),
    -2147467260: (
        "蓝牙连接被系统中止（E_ABORT）。这通常发生在「刚配对完立即连接」或\n"
        "上一次连接尚未完全清理时，Windows 主动取消了 GATT 操作。可立即重试，\n"
        "如仍失败可尝试：\n"
        "  1) 等待 5~10 秒再连接\n"
        "  2) 在 Windows 设置 → 蓝牙中删除录音笔配对后重新配对\n"
        "  3) 频繁出现时：重启 Bluetooth Support Service 或重启电脑"
    ),
    -2147417842: (
        "蓝牙跨线程接口不可用（RPC_E_WRONG_THREAD）。Windows BLE 线程处于\n"
        "异常状态。建议：断开再重连；如仍失败请在 Windows「设置 → 蓝牙」\n"
        "中删除录音笔配对并重新扫描配对。"
    ),
}


def _describe_ble_error(exc: Exception) -> str:
    """把 bleak/Windows 抛的原始异常翻译成用户能看懂的中文提示。"""
    # 0) bleak 自己抛出的 BleakError（先从消息特征识别，比如 Unreachable）
    msg_lower = str(exc).lower()
    if ("unreachable" in msg_lower
            or "could not get gatt services" in msg_lower
            or "get services" in msg_lower and "unreachable" in msg_lower):
        return (
            "设备 GATT 服务暂不可达（设备瞬时 Unreachable）。常见原因：\n"
            "  1) 刚完成配对，设备在做 bond-reset（1~3 秒），请再点一次连接；\n"
            "  2) 录音笔已被其他设备（手机 / 另一台电脑）连接占用，请断开那边的蓝牙再试；\n"
            "  3) 距离过远 / 电量过低：请把录音笔靠近电脑或充电后重试；\n"
            "  4) Windows 蓝牙缓存异常：按 Win+I → 蓝牙 → 找到已配对的 CB08/QS668 → "
            "「删除设备」，然后回到本页重新扫描 + 配对（PIN 0000 / 1234）。"
        )
    # 1) OSError + winerror
    if isinstance(exc, OSError):
        win_err = getattr(exc, "winerror", None)
        if win_err is not None and win_err in _WINERROR_HINTS:
            return _WINERROR_HINTS[win_err]
        msg = str(exc)
        # 有些异常没有正确填 winerror，但在消息里写了
        if "device not ready" in msg.lower() or "设备未就绪" in msg:
            return _WINERROR_HINTS[-2147020577]
        if "no bluetooth adapter" in msg.lower():
            return _WINERROR_HINTS[-2147023922]
        if sys.platform.startswith("win"):
            return f"蓝牙调用失败（Windows 错误 {win_err or '未知'}）：请先确认蓝牙已开启后重试。"
    # 2) bleak 自己抛的异常（含特定关键词）
    if "no bluetooth adapter found" in msg_lower or "could not find any bluetooth adapter" in msg_lower:
        return "未检测到蓝牙适配器。请确认电脑已开启蓝牙功能，或外接蓝牙适配器。"
    if "adapter not found" in msg_lower or "adapter not ready" in msg_lower:
        return "蓝牙适配器未就绪。请打开 Windows 设置中的蓝牙开关后重试。"
    # 3) 设备要求先配对/加密才能访问 GATT（BlueZ 常见 0x05 Insufficient
    #    Authentication；WinRT 则是 "Could not pair with device"）
    if ("insufficient authentication" in msg_lower
            or "insufficient encryption" in msg_lower
            or "not authorized" in msg_lower
            or "not permitted" in msg_lower
            or "could not pair" in msg_lower
            or "failure trying to pair" in msg_lower):
        hint = ("请先完成系统蓝牙配对：点设备页的「配对」按钮；"
                "录音笔常见 PIN 为 0000 / 1234。")
        if sys.platform.startswith("linux"):
            hint += ("也可以在终端执行 `bluetoothctl` → `agent on` → "
                     "`pair <MAC>` → `trust <MAC>`。")
        return "设备要求配对/加密后才能访问：" + hint
    return None


def _describe_connect_timeout(step: str, elapsed: float, limit: float) -> str:
    """连接超时的友好提示（按平台给不同的排查建议）。"""
    step_hint = {
        "connect": "BLE 连接建立",
        "get_services": "GATT 服务发现",
        "service_discovery": "GATT 服务发现",
    }.get(step, step)
    head = f"蓝牙连接超时（{step_hint} 步骤 {limit:.0f}s 无响应"
    if elapsed > limit + 1.0:
        head += f"，实际等待 {elapsed:.0f}s"
    head += "）。"

    if step == "service_discovery":
        if sys.platform.startswith("linux"):
            return head + (
                "设备已经连上，但 BlueZ 的 GATT 服务发现卡住了：这台录音笔不响应"
                "「次要服务发现」请求（ATT 0x2801），旧版 BlueZ 会一直等到 ATT "
                "超时，服务/特征值始终解析不出来。BlueZ 上游已有对应修复"
                "（skip_secondary / 2s 超时补丁），请升级 bluez 后重试；"
                "也可以先在 Windows 上使用。"
            )
        return head + (
            "设备已经连上，但 GATT 服务发现没有完成——部分录音笔固件在服务发现"
            "阶段会掉线或卡死（服务/特征值查不出来，后续订阅自然也做不了）。"
            "请重试一次；仍失败时可换一台主机或在 Linux 上连接对比，"
            "也可以在系统蓝牙设置里删除设备后重新配对。"
        )
    if sys.platform.startswith("win"):
        return head + (
            "这通常表示录音笔还没完成系统配对：Windows「设置 → 蓝牙和其他设备」"
            "里配一次（常见 PIN 0000 / 1234），或在设备页点「配对」按钮；"
            "若已配对仍超时，删除设备后重新配对再试。"
        )
    if sys.platform.startswith("linux"):
        return head + (
            "请确认录音笔已开机且在广播范围内；可在终端执行 "
            "`bluetoothctl` → `power on` → `agent on` → `scan on`，"
            "找到设备后 `pair <MAC>` / `trust <MAC>` 完成配对；"
            "也请检查设备是否已被手机等其他主机占用。"
        )
    return head + "请确认录音笔已开机、在范围内，并在系统蓝牙设置中完成配对后重试。"


class BleTransport:
    """封装一台录音卡的 BLE 连接与收发。

    每款卡一个实例，用 `profile` 指定 GATT 布局；通知通道按 profile 里声明的
    回调属性名（QS668：on_main/on_key；Ai08：on_main/on_file/on_audio）投递
    原始字节，上层各自用独立 FrameParser 处理。

    实现注意（Windows 打包）：
    所有 BLE 操作都通过 _run_in_mta 跳到「BLE-MTA-Worker」线程执行。
    self._client 只能在 MTA 线程里访问；用户代码里设置的回调会通过
    caller_loop.call_soon_threadsafe 回到调用方线程的事件循环，保证上层
    FrameParser 等逻辑的线程归属与之前一致。
    """

    CONNECT_TIMEOUT = 12.0       # BLE 连接/订阅显式超时（秒）
    PAIR_TIMEOUT    = 20.0       # 配对超时（秒）：需要用户在系统弹窗里点确认，留久一点。
    RETRY_BACKOFF   = 2.0        # GATT Unreachable 重试间隔基数（秒）
    RETRY_WAIT_TIMEOUT = 3.0     # 连接超时后的重试等待基数（秒）

    def __init__(self, profile: BleProfile = QS668_PROFILE) -> None:
        self.profile = profile
        self._client: Optional[BleakClient] = None
        self.on_main: Optional[Callable[[bytes], None]] = None
        self.on_key: Optional[Callable[[bytes], None]] = None  # QS668 AE23
        self.on_file: Optional[Callable[[bytes], None]] = None  # Ai08 D0D4
        self.on_audio: Optional[Callable[[bytes], None]] = None  # Ai08 D0D2
        self.on_disconnect: Optional[Callable[[], None]] = None
        self.on_connect_progress: Optional[Callable[[str], None]] = None
        # 最近一次连接枚举到的服务/特征（选型与排障用）
        self.services: list[str] = []
        self.characteristics: list[str] = []
        # 调用方事件循环：回调时用 call_soon_threadsafe 把事件投递回去
        self._caller_loop: Optional[asyncio.AbstractEventLoop] = None

    # ============================================================== 扫描
    @staticmethod
    async def scan(timeout: float = 6.0,
                   compat: bool = False) -> list[BLEDevice]:
        """扫描录音卡：广播含已知服务 UUID，或名称匹配已知型号关键字。

        compat=True 时返回全部有名设备（兼容广播不携带服务 UUID 的固件，
        对应厂家测试页的"兼容扫描"）。
        """
        def factory(timeout=timeout, compat=compat):
            async def _do():
                found: list[BLEDevice] = []
                try:
                    devices = await BleakScanner.discover(
                        timeout=timeout, return_adv=True)
                except Exception as exc:
                    friendly = _describe_ble_error(exc)
                    if friendly:
                        raise RuntimeError(friendly) from exc
                    raise
                for device, adv in devices.values():
                    name = (device.name or adv.local_name or "")
                    uuids = [u.lower() for u in (adv.service_uuids or [])]
                    if (any(p.supports_service(uuids) for p in PROFILES)
                            or any(p.matches_name(name) for p in PROFILES)):
                        found.append(device)
                    elif compat and name:
                        found.append(device)
                return found
            return _do()
        return await _run_in_mta(factory)

    # ============================================================== 连接

    async def pair(self, device, *, open_settings: bool = True) -> bool:
        """请求与设备配对（尽力而为）。

        策略（按平台）：
          1) Windows：直接调 WinRT 的 DeviceInformation.Pairing.PairAsync()
             搭配 ConfirmOnly | ProvidePin（Just Works 自动接受 / 需要 PIN 时自动
             填 0000、1234），这是官方推荐的程序化配对入口；不需要先 GATT connect，
             也不影响后续 connect。
          2) 其他平台：用 ``BleakClient(device, pair=True)`` 走「配对 + 连接」。
             bleak 3.x 的 ``client.pair()`` 必须在连接上下文里调用（BlueZ 需要
             ``_device_path``、WinRT 需要 ``_requester``，都由 connect() 创建），
             对裸 client 调 pair() 只会抛 AssertionError（消息为空）。
             配对成功后立即 disconnect，bond 由系统保存。
          3) Windows 上程序化配对不可用：打开系统蓝牙设置页让用户手动配对。

        参数 open_settings=False 时不会自动弹出系统设置页（"连接"流程用来
        先试一次程序化配对，失败就直接继续连接，避免打断用户）。

        返回 True/"settings_opened"/False 见 device.py.Recorder.pair 的 docstring。
        """
        # 保存调用方事件循环（回调时跨线程用）
        try:
            self._caller_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._caller_loop = None

        _self = self   # 闭包里避免直接写 self 引起歧义
        PAIR_TIMEOUT = self.PAIR_TIMEOUT
        addr = getattr(device, "address", str(device))

        def factory():
            async def _do():
                import asyncio as _aio

                if sys.platform.startswith("win"):
                    # Step 1: Windows 优先 WinRT 专属配对（不占 GATT 连接）
                    paired = await _self._pair_via_winrt(
                        addr, timeout=PAIR_TIMEOUT)
                    if paired is True:
                        logger.info("WinRT 配对成功（无需 GATT 连接）")
                        return True
                    if paired == "timed_out":
                        raise RuntimeError(
                            f"配对等待超时（{PAIR_TIMEOUT:.0f}s）：请在系统弹出的"
                            "配对对话框中确认（录音笔常见 PIN：0000 / 1234），再重试。"
                        )
                    # Step 2: 兜底——打开 Windows 蓝牙设置页（可选）
                    if open_settings:
                        _self._launch_windows_bluetooth_settings(addr)
                        return "settings_opened"
                    logger.info("程序化配对不可用；先跳过，继续尝试直接连接")
                    return False

                # 非 Windows：bleak 3.x 的 pair() 依赖连接上下文，
                # 必须用 pair=True 让后端在 connect() 内部先配对再连接。
                client = BleakClient(device, pair=True)
                try:
                    await _aio.wait_for(client.connect(),
                                        timeout=PAIR_TIMEOUT)
                    logger.info("bleak 配对成功（%s）", addr)
                    return True
                except NotImplementedError:
                    logger.info("当前 bleak 后端不支持程序化配对")
                    return False
                except _aio.TimeoutError:
                    logger.warning("bleak 配对超时 %.0fs", PAIR_TIMEOUT)
                    return False
                except Exception as exc:
                    logger.info("bleak 配对失败（可继续尝试直接连接）：%s", exc)
                    return False
                finally:
                    try:
                        if getattr(client, "is_connected", False):
                            await client.disconnect()
                    except Exception:
                        pass
            return _do()
        return await _run_in_mta(factory)

    async def _pair_via_winrt(self, address: str, timeout: float):
        """Windows 专属：用 WinRT 的 DeviceInformation.Pairing.PairAsync() 做程序化配对。

        返回：
          True            配对成功或已配对
          "timed_out"     用户没在 timeout 秒内点系统弹窗确认
          False           此环境缺 winsdk/无法调用（需要走兜底打开设置页）
          "unsupported"   其他不支持情况
        """
        import asyncio as _aio
        try:
            # bleak 0.22+ 依赖 winrt / winsdk 系列安装包（通常都在）
            try:
                from winsdk.windows.devices.enumeration import (
                    DeviceInformation, DevicePairingKinds, DevicePairingResultStatus,
                    DevicePairingRequestedEventArgs,
                )
                from winsdk.windows.devices.bluetooth import BluetoothDevice
            except ModuleNotFoundError:
                # 旧包命名
                from winrt.windows.devices.enumeration import (
                    DeviceInformation, DevicePairingKinds, DevicePairingResultStatus,
                    DevicePairingRequestedEventArgs,
                )
                from winrt.windows.devices.bluetooth import BluetoothDevice
        except Exception as exc:
            logger.warning("未安装 winsdk/winrt 配对模块：%s，跳到打开设置页", exc)
            return False

        # 1) 将 MAC 字符串解析成 64 位整数
        try:
            mac_int = int(address.replace(":", "").replace("-", ""), 16)
        except Exception as exc:
            logger.warning("无法解析 MAC 地址 %r：%s", address, exc)
            return False

        # 2) 从 MAC 获取 BluetoothDevice 对象（异步）
        try:
            # winsdk 的异步工厂方法名带 _async 后缀，且返回 IAsyncOperation，
            # 可直接 await（不应丢进 run_in_executor）。
            bt_dev = await _aio.wait_for(
                BluetoothDevice.from_bluetooth_address_async(mac_int),
                timeout=10.0,
            )
            if bt_dev is None:
                logger.info("WinRT BluetoothDevice.from_bluetooth_address_async 返回 None")
                return False
        except Exception as exc:
            logger.info("获取 BluetoothDevice 对象失败：%s", exc)
            return False

        # 3) 取 DeviceInformation.Pairing 对象并调 PairAsync
        pairing = getattr(bt_dev.device_information, "pairing", None)
        if pairing is None:
            logger.info("DeviceInformation.Pairing 不可用，降级打开设置页")
            return "unsupported"

        # Just Works（CONFIRM_ONLY）：注册 pairing_requested 处理器并在回调里自动
        # accept()，从而等效于官方网页 Web Bluetooth 的"点一下就自动配对"，无需用户
        # 进 Windows 蓝牙设置页。此前不注册处理器报 REQUIRED_HANDLER_NOT_REGISTERED。
        kinds = int(DevicePairingKinds.CONFIRM_ONLY)
        custom = pairing.custom

        def _on_pairing_requested(_sender, args) -> None:
            logger.info("收到系统配对请求（自动接受）：%s", args.pairing_kind)
            try:
                args.accept()
            except Exception as exc:  # 设备可能已被占用/disconnect，捕获避免打断
                logger.info("自动接受配对回调异常：%s", exc)

        custom.add_pairing_requested(_on_pairing_requested)
        try:
            pair_operation = custom.pair_async(kinds)
            # winsdk 的 IAsyncOperation 可直接 await；事件回调会在同一线程派发
            res = await _aio.wait_for(pair_operation, timeout=timeout)
            status = getattr(res, "status", None)
            paired_statuses = {
                int(DevicePairingResultStatus.PAIRED),
                int(DevicePairingResultStatus.ALREADY_PAIRED),
                int(DevicePairingResultStatus.ACCESS_DENIED),  # 拒绝也算已处理
            }
            ok = (status is not None) and (int(status) in paired_statuses)
            if ok and int(status) != int(DevicePairingResultStatus.ACCESS_DENIED):
                logger.info("WinRT PairAsync 成功 status=%s", status)
                return True
            if status is not None and \
                    int(status) == int(DevicePairingResultStatus.ALREADY_PAIRED):
                logger.info("WinRT 提示已配对，直接返回成功")
                return True
            logger.info("WinRT PairAsync 返回 status=%s（失败），打开设置页兜底", status)
            return "unsupported"
        except _aio.TimeoutError:
            return "timed_out"
        except NotImplementedError:
            return "unsupported"
        except Exception as exc:
            logger.info("WinRT PairAsync 异常：%s", exc)
            return False
        finally:
            try:
                custom.remove_pairing_requested(_on_pairing_requested)
            except Exception:
                pass

    @staticmethod
    def _launch_windows_bluetooth_settings(address: str) -> None:
        """帮用户打开 Windows 蓝牙/添加设备设置页。

        尝试顺序：
          1) ms-settings-connectabledevices:devicediscovery  → 新版"添加设备"直达
          2) ms-settings:bluetooth                              → 蓝牙和其他设备页
          3) control bthprops.cpl                                → 旧版 Bluetooth 设置对话框
        """
        import os, subprocess, shlex
        opened = False
        for uri in (
            "ms-settings-connectabledevices:devicediscovery",
            "ms-settings:bluetooth",
        ):
            try:
                # Windows 上 os.startfile 可启动 URI Scheme
                if hasattr(os, "startfile"):
                    os.startfile(uri)  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(["start", "", uri], shell=True)
                opened = True
                break
            except Exception:
                continue
        if not opened:
            try:
                subprocess.Popen(["control", "bthprops.cpl"])
                opened = True
            except Exception as exc:
                logger.warning("打开 Windows 蓝牙设置页失败：%s", exc)
        if opened:
            logger.info(
                "已打开 Windows 蓝牙设置页（设备 MAC %s）：请点击「添加设备 → 选录音笔 → "
                "配对码输入 0000 或 1234」，配对成功后回到页面点击连接。",
                address,
            )

    async def connect(self, device, *, quick: bool = False) -> None:
        """连接并按 profile 订阅通知通道。

        QS668：AE22 必需、AE23 尽力；Ai08：D0D3 必需，D0D4/D0D2 尽力。
        Ai08 在连接后先 request_mtu(512)（失败不致命，以协商值为准）。

        参数：
          quick=True 快速模式：仅 1 次尝试 + 每步超时减半，用于"设备可能已
                    配对"时的快速探测。失败则抛异常，由上层决定是否走配对
                    再用标准模式重试。避免未配对设备等完整 2 轮（~27s）。

        说明：
          - 显式加 connect+notify 的总超时 CONNECT_TIMEOUT；
          - 捕获常见 OSError / TimeoutError → 带"先配对/蓝牙是否关了"的友好提示；
          - 对「Unreachable / 服务发现失败」做最多 2 次带 2s backoff 的自动重试
            （Windows 下刚配对完设备常会瞬时不可达，重试后基本成功）。
        """
        try:
            self._caller_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._caller_loop = None

        _self = self
        profile = self.profile
        if quick:
            # 快速模式：仅1次机会，每步超时减半（~6s 内出结果）
            CONNECT_TIMEOUT = self.CONNECT_TIMEOUT * 0.5
            _outer_timeout_factor = 0.7  # 外层也相应缩短
            _force_max_retries_override = 0
        else:
            CONNECT_TIMEOUT = self.CONNECT_TIMEOUT
            _outer_timeout_factor = 1.0
            _force_max_retries_override = None

        def factory():
            async def _do():
                # 清理旧连接（避免 BLE 残留连接阻塞新连接）
                if _self._client is not None:
                    try:
                        old, _self._client = _self._client, None
                        await old.disconnect()
                    except Exception:
                        pass
                import asyncio as _aio
                max_retries = (
                    _force_max_retries_override
                    if _force_max_retries_override is not None
                    else 1
                )
                backoff = _self.RETRY_BACKOFF
                last_exc = None
                friendly: Optional[str] = None
                addr = getattr(device, "address", str(device))
                name = getattr(device, "name", "") or ""
                logger.info("[connect] 开始连接 %s (%s) [MTA worker 线程]", addr, name)
                for attempt in range(max_retries + 1):
                    # 重试时改用纯 MAC 地址，强制 bleak 重新发现设备（避免 GATT 缓存过期）
                    connect_target = device if attempt == 0 else addr
                    client = BleakClient(
                        connect_target, disconnected_callback=_self._handle_disconnect)
                    unreachable_this_attempt = False
                    timeout_this_attempt = False
                    current_step = "connect"
                    attempt_started = time.monotonic()

                    def _progress(msg):
                        if _self.on_connect_progress:
                            try:
                                _self.on_connect_progress(msg)
                            except Exception:
                                pass

                    # 监控链路是否曾经建立：bleak 的 connect() 在 BlueZ 后端
                    # 把「建链 + GATT 服务发现」合在一起，超时取消时它会先把
                    # is_connected 置 False，事后再看就分辨不出卡在哪一步了。
                    link_state = {"up": False}

                    async def _watch_link(c=client, st=link_state):
                        try:
                            while True:
                                if c.is_connected:
                                    st["up"] = True
                                    return
                                await _aio.sleep(0.05)
                        except Exception:
                            return

                    watcher = _aio.ensure_future(_watch_link())

                    try:
                        _progress(f"正在建立 BLE 连接…（第 {attempt+1}/{max_retries+1} 次）")
                        logger.info("[connect] attempt %d/%d: client.connect() ...",
                                    attempt + 1, max_retries + 1)
                        await _aio.wait_for(client.connect(), timeout=CONNECT_TIMEOUT)
                        logger.info("[connect] connect() OK, is_connected=%s", client.is_connected)
                        _self._client = client
                        # Ai08：协议要求连上后请求 MTU 512，再发现服务
                        if profile.request_mtu:
                            current_step = "request_mtu"
                            try:
                                neg = await _aio.wait_for(
                                    client.request_mtu(profile.request_mtu),
                                    timeout=CONNECT_TIMEOUT)
                                logger.info("[connect] request_mtu(%d) → %s",
                                            profile.request_mtu,
                                            getattr(client, "mtu_size", neg))
                            except Exception as exc:
                                logger.info("[connect] request_mtu 失败（不致命）：%s", exc)
                        # ---- 诊断：打印设备暴露的所有 GATT 服务和特征值 ----
                        current_step = "get_services"
                        _progress("正在发现 GATT 服务…")
                        try:
                            # bleak 3.x：connect() 内部已完成服务发现，不再提供
                            # get_services() 协程；直接读 services 属性即可（同步）。
                            svcs = client.services
                            # BleakGATTServiceCollection 是 dict-like（无 len()/
                            # 直接迭代可能失败）；统一转 list 再处理。
                            try:
                                svc_list = list(svcs)
                            except Exception:
                                # 更旧版 / 非 WinRT 后端可能直接就是 list
                                svc_list = svcs if isinstance(svcs, list) else []
                            svc_uuids = [str(s.uuid).lower() for s in svc_list]
                            char_uuids = []
                            for s in svc_list:
                                try:
                                    chars = list(s.characteristics)
                                except Exception:
                                    chars = (s.characteristics if isinstance(
                                        s.characteristics, list) else [])
                                for c in chars:
                                    char_uuids.append(str(c.uuid).lower())
                            logger.info("[connect] 发现 %d 个服务, %d 个特征值",
                                        len(svc_list), len(char_uuids))
                            logger.info("[connect] services: %s", svc_uuids)
                            _self.services = svc_uuids
                            _self.characteristics = char_uuids
                            has_service = profile.service_uuid in svc_uuids
                            logger.info("[connect] %s 服务 %s 存在=%s",
                                        profile.label, profile.service_uuid,
                                        has_service)
                            if not has_service:
                                logger.warning(
                                    "[connect] 警告：%s 服务不在设备暴露的服务列表里！"
                                    "可能 Windows GATT 缓存了旧的服务列表。"
                                    "解决：Windows 设置 → 蓝牙 → 删除该设备"
                                    "（移除配对）→ 重新配对 → 再连接。",
                                    profile.service_uuid)
                        except Exception as exc:
                            logger.warning("[connect] 读取 GATT 服务列表失败: %s", exc)
                        # ---- 按 profile 逐个订阅通知：必需通道失败即整体失败 ----
                        for notify_uuid, attr, required in profile.notify:
                            current_step = f"start_notify({notify_uuid[4:8]})"
                            _progress(f"正在订阅通知（{notify_uuid[4:8].upper()}）…")
                            logger.info("[connect] start_notify(%s) ...", notify_uuid)
                            callback = getattr(_self, f"_notify_{attr}")
                            try:
                                await _aio.wait_for(
                                    client.start_notify(notify_uuid, callback),
                                    timeout=CONNECT_TIMEOUT,
                                )
                                logger.info("[connect] %s 订阅成功", notify_uuid)
                            except Exception as exc:
                                if required:
                                    raise
                                logger.warning("%s 订阅失败（忽略）：%s",
                                               notify_uuid, exc)
                        logger.info("[connect] 全部完成, 连接就绪")
                        return  # 正常退出
                    except _aio.TimeoutError as exc:
                        last_exc = exc
                        timeout_this_attempt = True
                        elapsed = time.monotonic() - attempt_started
                        # bleak 在 BlueZ 后端里把「建链 + GATT 服务发现」都放在
                        # connect() 内。超时那一刻链路还在，说明卡的是服务发现，
                        # 而不是建链——这条区分对排查便宜设备固件问题很关键。
                        # 注意：取消清理可能已经把 is_connected 置 False，
                        # 只能靠上面的 watcher 记录的「链路曾经建立」来判断。
                        link_still_up = bool(link_state["up"])
                        if link_still_up and current_step == "connect":
                            current_step = "service_discovery"
                            logger.warning(
                                "[connect] 链路已建立但 GATT 服务发现未完成，"
                                "设备固件可能在服务发现阶段卡死/掉线")
                        logger.warning(
                            "[connect] 超时 (attempt %d/%d, step=%s, %.1fs): %r",
                            attempt + 1, max_retries + 1, current_step,
                            elapsed, exc)
                        friendly = _describe_connect_timeout(
                            current_step, elapsed, CONNECT_TIMEOUT)
                    except Exception as exc:
                        last_exc = exc
                        friendly = _describe_ble_error(exc)
                        msg_lower = str(exc).lower()
                        logger.warning("[connect] 异常 (attempt %d): %s: %s",
                                       attempt + 1, type(exc).__name__, exc)
                        unreachable_this_attempt = (
                            "unreachable" in msg_lower or
                            "could not get gatt services" in msg_lower
                        )
                        # E_ABORT (0x80004004) = 刚配对完立即 connect /
                        # WinRT 内部 COM 对象状态异常。99% 再等几秒、
                        # 清理旧客户端后重试即可成功，应视为可重试。
                        if (isinstance(exc, OSError)
                                and getattr(exc, "winerror", None) == -2147467260):
                            timeout_this_attempt = True  # 走"超时等待后重试"分支
                            unreachable_this_attempt = False
                    finally:
                        watcher.cancel()
                        try:
                            await _aio.gather(watcher, return_exceptions=True)
                        except Exception:
                            pass
                    # 失败清理：先把「当前客户端」摘掉，再 disconnect——bleak 的
                    # disconnect() 会同步触发 disconnected_callback；如果此时
                    # _self._client 还指向这个从未连上的 client，UI 会收到一条
                    # 莫名其妙的「设备已断开」。
                    _self._client = None
                    # 无论 client 是否标记为 is_connected，都强制 disconnect() 一次
                    # ——否则 WinRT 会把旧 GATT 会话对象挂在系统层，下一次
                    # BleakClient() 新建连接时读到的是陈旧 COM 接口，
                    # 直接抛 E_ABORT / E_NOINTERFACE。
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    # 再额外把 client 对象的内部引用释放掉，避免 GC 拖延
                    # 导致 WinRT 缓存迟迟不释放。
                    try:
                        client._backend = None
                    except Exception:
                        pass
                    should_retry = (
                        (unreachable_this_attempt or timeout_this_attempt)
                        and attempt < max_retries
                    )
                    if not should_retry:
                        if not friendly:
                            raise last_exc
                        raise RuntimeError(friendly) from last_exc
                    wait = (_self.RETRY_WAIT_TIMEOUT * (attempt + 1)
                            if timeout_this_attempt
                            else backoff * (attempt + 1))
                    _progress(f"{'订阅/连接超时' if timeout_this_attempt else 'GATT 不可达'}，{wait:g}s 后重试…")
                    logger.info(
                        "连接遇到 %s，%ds 后进行第 %d/%d 次重试（若浏览器官方测试页仍"
                        "开着，请先关闭以释放设备连接）…",
                        "订阅/连接超时" if timeout_this_attempt else "GATT Unreachable",
                        wait, attempt + 2, max_retries + 1,
                    )
                    await _aio.sleep(wait)
            return _do()
        # 外层超时（主线程事件循环）：当 MTA worker 事件循环被 BLE 操作
        # 阻塞时，内层 wait_for 无法触发，需要主线程的外层超时来兜底
        # 标准模式：CONNECT_TIMEOUT(12s)×2 步 + 重试间隔 3s + 余量 → 30s
        # 快速模式：相应缩短（系数 0.7 → 21s，远超内层 6s）
        OUTER_TIMEOUT = 30.0 * _outer_timeout_factor  # 主线程外层超时
        try:
            return await asyncio.wait_for(_run_in_mta(factory), timeout=OUTER_TIMEOUT)
        except asyncio.TimeoutError:
            # MTA worker 事件循环被阻塞，重启以恢复
            self._client = None  # 清理可能残留的客户端
            if self.on_connect_progress:
                try:
                    self.on_connect_progress("连接超时，正在恢复 BLE 线程…")
                except Exception:
                    pass
            _MTA.restart()
            raise RuntimeError(
                "蓝牙连接超时（BLE 操作无响应，已自动恢复）。"
                "请尝试：1) 在 Windows「设置 → 蓝牙」中删除设备后重新配对；"
                "2) 确认设备已开机且在附近；3) 重试连接。"
            )

    async def disconnect(self) -> None:
        _self = self

        def factory():
            async def _do():
                if _self._client is not None:
                    client, _self._client = _self._client, None
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
            return _do()
        return await _run_in_mta(factory)

    @property
    def is_connected(self) -> bool:
        # 注意：_client 只在 MTA 线程里访问/更新，但 bool 引用是原子的，
        # 读端（主线程）直接检查不会出问题。
        c = self._client
        return c is not None and getattr(c, "is_connected", False)

    @property
    def mtu(self) -> int:
        """真实 ATT_MTU；bleak 在 Windows/WinRT 上自动协商。"""
        c = self._client
        if c is not None:
            try:
                return c.mtu_size
            except Exception:
                pass
        return 23

    @property
    def payload_size(self) -> int:
        """常规命令的单次写入上限：MTU-3。"""
        return max(self.mtu - 3, self.profile.default_chunk)

    # ============================================================== 写入
    async def write_frame(self, frame: bytes, *, atomic: bool = False) -> None:
        """向写特征（QS668 AE21 / Ai08 D0D1）写入完整协议帧。

        atomic=True 用于 2-2 等必须整帧单写的命令，超过单次上限时直接报错
        而不是拆分，避免设备解析出错误文件名（QS668 拆包=稳定失败）。
        Ai08 的控制帧都很短（≤ 22B），协商 512B MTU 后一次写入即可。
        """
        if self._client is None:
            raise RuntimeError("BLE 未连接")
        limit = self.payload_size
        if atomic and len(frame) > limit:
            raise RuntimeError(
                f"帧长 {len(frame)}B 超过单写上限 {limit}B，"
                "该命令要求整帧单写，请确认 MTU 协商结果")
        _self = self
        _frame = frame
        _atomic = atomic
        _limit = limit

        def factory():
            async def _do():
                import asyncio as _aio
                if _self._client is None:
                    raise RuntimeError("BLE 未连接")
                write_uuid = _self.profile.write_uuid
                if len(_frame) <= _limit:
                    await _self._client.write_gatt_char(
                        write_uuid, _frame, response=False)
                    return
                if _atomic:
                    raise RuntimeError(
                        f"帧长 {len(_frame)}B 超过单写上限 {_limit}B，"
                        "该命令要求整帧单写，请确认 MTU 协商结果")
                for i in range(0, len(_frame), _limit):
                    await _self._client.write_gatt_char(
                        write_uuid, _frame[i:i + _limit], response=False)
                    await _aio.sleep(0.01)
            return _do()
        return await _run_in_mta(factory)

    # ============================================================== 回调
    # 说明：回调发生在 MTA 线程。为了保持上层（FrameParser/Recorder 等）
    # 逻辑线程归属不变，这里用 caller_loop.call_soon_threadsafe 把用户回调
    # 投递回 connect/pair 时保存的调用方事件循环。若 caller_loop 不存在
    # （源码 CLI 模式等），则直接在本线程调用，行为与改造前一致。
    def _dispatch(self, cb, *args) -> None:
        if cb is None:
            return
        loop = self._caller_loop
        if loop is None or loop.is_closed():
            try:
                cb(*args)
            except Exception:
                logger.exception("BLE 回调异常（直调模式）")
            return
        try:
            loop.call_soon_threadsafe(cb, *args)
        except RuntimeError:
            # loop 已停/关，退化直调
            try:
                cb(*args)
            except Exception:
                logger.exception("BLE 回调异常（call_soon_threadsafe 失败直调）")

    def _notify_main(self, _sender, data: bytearray) -> None:
        # QS668: AE22（控制/音频/列表/文件数据）；Ai08: D0D3（控制应答/状态/目录）
        self._dispatch(self.on_main, bytes(data))

    def _notify_key(self, _sender, data: bytearray) -> None:
        # QS668: AE23（机身按键与录音状态）
        self._dispatch(self.on_key, bytes(data))

    def _notify_file(self, _sender, data: bytearray) -> None:
        # Ai08: D0D4（BLE 文件数据），不能交给控制帧解析器
        self._dispatch(self.on_file, bytes(data))

    def _notify_audio(self, _sender, data: bytearray) -> None:
        # Ai08: D0D2（音频通道）；原 App 回调为空，本项目只做透传
        self._dispatch(self.on_audio, bytes(data))

    def _handle_disconnect(self, client=None) -> None:
        # 连接失败后的清理也会触发该回调（bleak 的 disconnect() 会同步回调）。
        # 此时 client 从未成为过「当前连接」，不应该向 UI 报「设备已断开」——
        # 旧日志里 connect 超时前那条「设备已断开」就是这么来的。
        if client is not None and client is not self._client:
            logger.debug("忽略未激活连接的断开回调：%r",
                         getattr(client, "address", client))
            return
        logger.info("设备已断开")
        self._client = None
        self._dispatch(self.on_disconnect)
