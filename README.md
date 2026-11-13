# 录音卡桌面助手（recorder-desktop-pyside）

QS668 / CB08 录音卡的 Windows 桌面应用（PySide6）：**USB 接入自动发现 → 自动复制校验 → 本地转写（同名 `.txt`）→ 可选安全删除卡内文件**。不依赖云端，录音不离开本机。

> **分支说明**：`older` 分支 = **Python 3.12**，ASR 在主进程内直跑（依赖 numpy 1.26）；`main` 分支 = **Python 3.14**，ASR 改为独立的 3.12 worker 进程。

## 当前能力

- USB（大容量存储）自动发现：识别 `record` 目录中的 `.wav` / `.opus`（原始 40B/包）
- 复制到档案目录（`archive/YYYY-MM-DD/`），`.part` 原子落盘，不覆盖同名文件
- 保存前校验：WAV 的 RIFF/WAVE 与声明长度；raw Opus 的 40B 包结构；可选 SHA-256
- 本地转写：SenseVoiceSmall（FunASR ONNX）+ VAD，**纯 CPU 可离线**；输出与音频同目录、同主名的 `.txt`
- 安全删除：**默认关闭**；仅在"复制+校验+转写成功且文本非空"后，才删除卡内原文件（可勾选启用）
- 干跑模式：只识别不动作，便于先验证
- 任务表持久化（`%LOCALAPPDATA%\RecorderDesktop\state\tasks.json`），重启可继续/查看
- 托盘常驻、日志滚动（`%LOCALAPPDATA%\RecorderDesktop\logs\app.log`）
- **界面多语言**：US English / 简体中文 / 日本語，设置页即时切换（无需重启）；15 项单测含三语 key/占位符完整性校验

## 环境与运行

需要 Python 3.12（ASR 依赖栈 `funasr-onnx` 目前不支持 3.15）。

```powershell
cd repos/recorder-desktop-pyside
uv sync            # 首次会装 PySide6 / bleak / funasr-onnx 等
uv run python main.py
```

首次转写时自动下载 SenseVoiceSmall ONNX 模型（约 230 MiB）到设置中的"模型缓存目录"（默认 `D:/.cache/modelscope/hub`，避免占满 C 盘）。原始 40B Opus 解码依赖 `ffmpeg`（需在 PATH；本机已装）。

## 使用流程

1. 数据线连接录音卡（识别为大容量存储），确认卡内有 `record/*.wav|*.opus`
2. 打开应用 → "自动导入"页：默认干跑可先看识别结果
3. 关闭干跑 → 复制 + 转写；完成后在"打开档案目录"查看同名的 `.wav/.opus` 与 `.txt`
4. 需要自动清卡时，勾选"转写成功后删除卡内文件"（会二次确认；失败/转写为空时不删）

## 已知限制 / 下一步

- 蓝牙（手动扫描/列表/下载/删除）沿用上游 NextProto 核心，尚未接入本 GUI（下一步）
- 长录音（>5 分钟）转写、方言/强噪声下的准确率仍待实测；当前输出无标点
- 打包（PyInstaller，含 ffmpeg）与签名尚未做

## 许可与来源

`recorder_desktop/core/` 下的 `asr.py`、`protocol.py`、`crc16.py` 复用自 MIT 项目 **NextProto**（uui77）与 **record**（lomehong），见 [core/ATTRIBUTION.md](recorder_desktop/core/ATTRIBUTION.md)。


