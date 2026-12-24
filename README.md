# 录音卡桌面助手（recorder-desktop-pyside）

QS668 / CB08 与 Ai08 录音卡的 Windows / Linux 桌面应用（PySide6）：**USB 接入自动发现 → 自动复制校验 → 本地转写（同名 `.txt`）→ 可选安全删除卡内文件**；蓝牙页连接后自动识别卡型（见下）。不依赖云端，录音不离开本机。

> **平台**：Windows 全功能；Linux 已支持 USB 导入（自动发现 `/run/media/<用户>/<卷标>`，未挂载时用 udisks2 自动挂载），BLE 需 BlueZ 含 2026-03 次要服务发现修复，否则会给出明确诊断。
>
> **分支说明**：`older` 分支 = **Python 3.12**，ASR 在主进程内直跑（依赖 numpy 1.26）；`main` 分支 = **Python 3.14**，ASR 改为独立的 3.12 worker 进程。

> [!WARNING]
> This project is vibe coded with DeepSeek V4.1 Flash

## 当前能力

- USB（大容量存储）自动发现：识别 `record` 目录中的 `.wav` / `.opus`（原始 40B/包）
- 复制到档案目录（`archive/YYYY-MM-DD/`），`.part` 原子落盘，不覆盖同名文件
- 保存前校验：WAV 的 RIFF/WAVE 与声明长度；raw Opus 的 40B 包结构；可选 SHA-256
- 本地转写：SenseVoiceSmall（FunASR ONNX）+ VAD，**纯 CPU 可离线**；输出与音频同目录、同主名的 `.txt`
- 本地 STT 服务：在「STT 服务」页按需启动 OpenAI 兼容的 `/v1/audio/transcriptions`，供 Android 端复用本机 SenseVoice 引擎
- 安全删除：**默认关闭**；仅在"复制+校验+转写成功且文本非空"后，才删除卡内原文件（可勾选启用）
- 干跑模式：只识别不动作，便于先验证
- 任务表持久化（`%LOCALAPPDATA%\RecorderDesktop\state\tasks.json`），重启可继续/查看
- 托盘常驻；日志用 **loguru** 统一后端（2 MB 滚动、保留 3 份、UTF-8；接管标准库 logging）
  - `%LOCALAPPDATA%\RecorderDesktop\logs\app.log`
- **界面多语言**：US English / 简体中文 / 日本語，设置页即时切换（无需重启）；17 项单测含三语 key/占位符完整性与 BLE 服务流程

## 环境与运行

需要 Python 3.12（ASR 依赖栈 `funasr-onnx` 目前不支持 3.15）。

```powershell
cd repos/recorder-desktop-pyside
uv sync            # 首次会装 PySide6 / bleak / funasr-onnx 等
uv run python main.py
```

首次转写时自动下载 SenseVoiceSmall ONNX 模型（约 230 MiB）到设置中的"模型缓存目录"（Windows 默认 `D:/.cache/modelscope/hub`，D 盘不存在时退回 `%LOCALAPPDATA%`；Linux 默认 `~/.cache/modelscope/hub`，可用 `XDG_CACHE_HOME` 覆盖）。原始 40B Opus 解码依赖 `ffmpeg`（需在 PATH；本机已装）。

## 打包（PyInstaller）

> 以下流程对应 `main` 分支（Python 3.14）。

```powershell
powershell -ExecutionPolicy Bypass -File build.ps1
# 产物：dist\RecorderDesktop\RecorderDesktop.exe（onedir，已带 ffmpeg.exe）
```

- 主程序打包为 windowed onedir；本机验证：exe 可启动并常驻（离屏 8s 存活）。
- 体积约 650 MB（Qt/PySide6 约 430 MB + ffmpeg 223 MB），属预期；如需减小可换精简版 ffmpeg。
- **ASR 的 3.12 worker 环境不随包分发**（`main` 分支）：目标机需按上文准备 `.cache/venv-asr`（或将设置里的 ASR Python 指向已有 3.12 环境）；未配置时应用仍可运行，仅转写会失败且不删卡。

## 蓝牙（BLE）模式：支持两种录音卡

设置页相邻的 **“设备（蓝牙）”** 页提供：扫描（自动过滤 AE20/D0D0 服务与 QS668/CB08/Ai08 名称）、连接/断开、读取状态、文件列表、按所选下载或删除（删除需二次确认）。连接后**自动识别卡型**，并只显示该卡支持的功能模块。

| | QS668 / CB08（旧卡） | **Ai08（新卡，鑫无协议 V1.0）** |
|---|---|---|
| 判定依据 | GATT 服务 `AE20` | GATT 服务 `0000d0d0` |
| 帧格式 | 6B 头 + CRC-16/XMODEM + 2B LE LEN | 4B 头 `CA AC CMD LEN`，**无 CRC、无序号** |
| 文件下载 | BLE（原协议） | **Wi-Fi 热点 + TCP 22000**（主通道）；BLE 为保守备用 |
| 录音控制 | 不支持 | 开始 / 暂停 / 继续 / 结束（CMD 04–07） |
| 特有模块 | 电量 / 存储 / 版本 | 电量 / 录音状态 / 序列号 / MAC、热点开关、TCP 端点设置 |

### 使用 Ai08 的 Wi-Fi 快传

1. 页面上点“开启热点”，应用通过 BLE 发 `F3 01` 取回 `SSID,密码` 并写进日志；
2. 电脑连入该热点（默认录音卡为 `192.168.10.1`，应用为 TCP 客户端）；
3. 端点可在页面上改（主机 / 端口 / 本机绑定 IP）——**有线网同时在线时**填本机在该网段的地址（如 `192.168.10.2`）强制走录音卡网卡；
4. 选文件 → “Wi-Fi 下载”。落盘目录同为档案目录 `bt/`，文件名取卡内的 14 位时间戳基名 + `.aac`。

实现要点（`core/ai08_wifi.py`）：TCP 无消息边界，故**严格收满目录里的文件字节数**再读结束帧 `AC CA 08 01 02`，绝不在缓冲里搜结束标记；任何不一致都保留 `.part` 并报错，不会把不完整数据改名成成功。

### 共同行为

- 下载目录：档案目录下 `bt/`；删除需二次确认（Ai08 走 CMD 0A，仅发 14 位数字名；QS668 走协议格式 B，只在 BLE 连接下）。
- 依赖 `bleak` + 系统蓝牙适配器（Windows 走 WinRT，Linux 走 BlueZ）；录音卡需开机并广播；失败不影响本地录音与 USB 自动导入。
- 实现：`core/bletransport.py`（两种卡共用的传输层，按 `BleProfile` 参数化）、`core/device.py` + `core/qs668_adapter.py`、`core/ai08_protocol.py` / `ai08_device.py` / `ai08_wifi.py`、`core/device_service.py`（asyncio 后台循环桥接 Qt）、`ui/main_window.py`。

### Ai08 的已知边界（不猜测、不造假）

- **容量（剩余/已用）未显示**：52B 设备信息里只有 `battery` 偏移经日志确认为电量，其余 4 个 BE32 语义未证实，界面显示“—”。
- **固件版本未显示**：字段偏移未证实。
- **破坏性命令未接入**：格式化（0B）、恢复出厂（0C）、OTA（50–52）一律不发。
- **BLE 文件通道（08 + D0D4）协议未给出分片格式**，实现按“累计到目录 size、3s 无数据即中断、失败留 `.part`”的保守策略；Wi-Fi 通道才是协议推荐路径。

## 使用流程

1. 数据线连接录音卡（识别为大容量存储），确认卡内有 `record/*.wav|*.opus`
2. 打开应用 → "自动导入"页：默认干跑可先看识别结果
3. 关闭干跑 → 复制 + 转写；完成后在"打开档案目录"查看同名的 `.wav/.opus` 与 `.txt`
4. 需要自动清卡时，勾选"转写成功后删除卡内文件"（会二次确认；失败/转写为空时不删）

## 供 Android 连接（STT 服务页）

1. 电脑与手机连接同一个局域网；在桌面端「STT 服务」页选择一个本机局域网 IPv4 地址和端口（默认 `8765`），点「启动服务」。首次启动会先加载模型，状态变为「运行中」后才会监听。
2. 在 Android 的 AI 转写服务设置中填写页面显示的值：
   - 服务地址：`http://<所选 IP>:<端口>/v1/audio/transcriptions`
   - API Key：桌面端生成的访问密钥（可显示、复制，停止服务后可重新生成）
   - 模型：`sensevoice`
   - 请求形态：`OpenAI multipart`
3. 点击 Android 设置页的「测试连接」或直接发起转写；桌面端「最近请求」会显示时间、客户端、文件名、结果和耗时。

安全与边界：服务默认关闭，每次启动应用都要手动开启；监听地址限定为回环或私有 IPv4，并要求 Bearer 鉴权。只支持 WAV 音频的 `response_format=json`。这是明文 HTTP，仅用于可信局域网；应用不会修改防火墙规则，Windows 首次询问时只应允许专用网络。最小化到托盘时服务继续运行，显式停止或退出应用时关闭。HTTP 转写与 USB 自动导入共用同一个串行推理锁，因此不会并发运行 FunASR；新请求会排队或返回「忙」。

## 已知限制 / 下一步

- Ai08 的**容量与固件版本**未显示（字段语义未证实，不填猜测值）；录音控制与热点已在协议层实现，仍待真机逐项验证
- 长录音（>5 分钟）转写、方言/强噪声下的准确率仍待实测；当前输出无标点
- 代码签名与自动更新尚未做

## 许可与来源

`recorder_desktop/core/` 下的 `asr.py`、`protocol.py`、`crc16.py` 复用自 MIT 项目 **NextProto**（uui77）与 **record**（lomehong），见 [core/ATTRIBUTION.md](recorder_desktop/core/ATTRIBUTION.md)。
