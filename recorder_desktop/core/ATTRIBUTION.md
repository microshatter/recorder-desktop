# 第三方代码来源与许可

本目录下的 `asr.py`、`protocol.py`、`crc16.py`、`ble.py`、`device.py` 来自开源项目 **NextProto**（作者 uui77，
<https://github.com/uui77/NextProto>，MIT License），其协议实现源自 **record**（作者 lomehong，
<https://github.com/lomehong/record>，协议作者实现）。

本项目（recorder-desktop-pyside）在此基础上：
- 新增 PySide6 图形界面、USB 自动发现/导入/安全删除、任务状态机、本地转写流水线与蓝牙设备页；
- 将 ASR 缓存目录改为可配置（默认放 D 盘），不再写死 `~/.cache/modelscope/hub`。

## 新增：Ai08 录音卡支持（非上游代码）

以下文件为本项目**新写**，不属于 NextProto，亦未复制其代码；协议依据为厂商文档
《Recorder Card Communication Protocol EN V1.0》（鑫无 / XinWu 协议）与 2026-10-26 真机 BLE 日志：

| 文件 | 作用 |
|---|---|
| `ai08_protocol.py` | 纯编解码：`CA AC CMD LEN` 帧、目录 24B 条目、身份 52/18B、热点凭据 |
| `ai08_wifi.py` | 录音卡热点 + TCP 22000 快传（严格按目录字节数收满，失败留 `.part`） |
| `ai08_device.py` | 高层命令配对、目录组装、录音控制、两种下载通道 |
| `bletransport.py` | 把上游 `ble.py` 的传输层参数化为 `BleProfile`，同时服务 AE20 与 D0D0 |
| `qs668_adapter.py`、`models.py` | 两种卡的统一视图（不动上游 `device.py` 逻辑） |

改造原则：**不改上游核心**。`ble.py` 保留为 `bletransport` 的再导出壳，`device.py` / `protocol.py` /
`crc16.py` 未改动，QS668 链路行为与改动前一致（回归测试覆盖）。

保留上游 MIT 许可证与署名；上游 README/LICENSE 见 NextProto 仓库。
