# 第三方代码来源与许可

本目录下的 `asr.py`、`protocol.py`、`crc16.py`、`ble.py`、`device.py` 来自开源项目 **NextProto**（作者 uui77，
<https://github.com/uui77/NextProto>，MIT License），其协议实现源自 **record**（作者 lomehong，
<https://github.com/lomehong/record>，协议作者实现）。

本项目（recorder-desktop-pyside）在此基础上：
- 新增 PySide6 图形界面、USB 自动发现/导入/安全删除、任务状态机、本地转写流水线与蓝牙设备页；
- 将 ASR 缓存目录改为可配置（默认放 D 盘），不再写死 `~/.cache/modelscope/hub`。

保留上游 MIT 许可证与署名；上游 README/LICENSE 见 NextProto 仓库。
