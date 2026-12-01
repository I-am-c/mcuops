# MCUOps M3 串口通信交付报告

2026-11-30 · v0.1.0

M3 提供串口枚举、显式选口、有界接收、用户授权下的单次 HEX 发送和原始字节留证。自动化回归已通过，真实串口通信和控制线行为留待单独验收。

## CLI 使用

```powershell
uv run --locked mcuops serial --list --json
uv run --locked mcuops serial --port COM7 --baudrate 115200 --timeout 2 --max-bytes 4096 --encoding utf-8 --json
uv run --locked mcuops serial --port COM7 --baudrate 115200 --send-hex "50 49 4E 47 0A" --timeout 2 --max-bytes 4096 --json
```

- `--list` 独立枚举当前端口。空列表为成功执行枚举。通信要求显式 `--port` 和 `--baudrate`，即使只有一个设备也需选口。Windows 上 CLI 的端口查找忽略大小写。
- `--timeout` 默认 2 秒，范围 (0, 300]。预算从尝试打开前计时，覆盖可选发送和接收。单次读取最多请求 4096 字节，超时取剩余预算与 100 ms 的较小值。操作系统枚举、打开、关闭、驱动调用和证据保存可能增加总耗时，Python 截止时间不能强制终止这些调用。
- `--max-bytes` 默认 4096，范围 1 至 1 MiB。到达上限返回 `byte_limit`，截止时已有数据返回 `deadline_with_data`；两者均只表示采集操作完成。无数据时返回 `no_data_timeout`、状态 `timeout`、退出码 6。读取失败会保留失败前已经接收的数据。
- `--send-hex` 解析 1 至 4096 个字节，遵循用户策略，单次提交，无自动重连或发送重试。短写报告可获得的提交数量，写异常后的 `sent_bytes` 为 `null`，因为可能已有部分发送。
- `--encoding` 可选，使用指定文本编码严格解码。非法编码名提前拒绝，无法解码会标记 `invalid_data`，收到的原始字节仍有效。文本渲染转义设备控制字符。
- `--workspace` 默认为当前目录。有接收数据时保存在 `.mcuops/serial-runs/<run_id>/rx.bin`，提供 SHA-256 及大小。JSON 模式输出单个统一信封。参数或策略格式错误退出 2，发送门禁拒绝退出 3，串口超时及设备错误退出 6。

可从系统明确区分的错误包括占用、权限不足和设备断开。Windows 开口时若只给出 `ERROR_ACCESS_DENIED`，返回 `serial_access_denied_or_busy`。驱动没有给出足够信息时，结果保留通用错误。设备自报描述只作为展示字段。

## 身份、授权和控制线

枚举记录端口、VID/PID、后端报告的 USB 序列号、位置、硬件标识 `hwid`、产品、描述、制造商及接口。字段缺失保留空值。pySerial 的 Windows 元数据来源于系统枚举，`hwid` 可为后端组合文本。发送门禁不把描述或历史 COM 号当成硬件身份。

操作员在 `~/.mcuops/policy.json` 保留自己的既有设置，并按实际 `--list --json` 输出添加 `serial_send`。下面是缺少序列号的 CH340 示例，数值和位置为测试占位，VID/PID 使用十进制整数。

```json
{
  "serial_send": [
    {
      "port": "COM7",
      "vid": 6790,
      "pid": 29987,
      "serial_number": null,
      "location": "1-3"
    }
  ]
}
```

五个字段全部精确匹配，至少能取得序列号或 USB 位置。位置可用于约束无序列号设备，操作者仍需确认同一插口没有换入同型号设备。缺少这两类信息时可显式选口读取，发送被阻止。发送需先通过用户策略授权与唯一身份检查，打开后、实际发送前再次枚举并重新读取策略。工程配置及 CLI 无法自行授予权限。枚举与实际句柄之间仍存在系统热插拔竞态，此设计用于防止误操作。

串口固定 8N1、关闭流控。创建关闭态句柄后先请求 DTR 和 RTS 去使能，再调用 `open`。驱动可能在打开或关闭时改变控制线，引发复位等硬件副作用。JSON 记录控制线策略和风险，不把配置意图当成已测电平。会话退出时关闭句柄，清理失败保留主要故障。 [pySerial API 控制线说明](https://pyserial.readthedocs.io/en/latest/pyserial_api.html)

## JSON 证据示例

以下摘自实际替身输出，路径已脱敏，耗时来自替身时钟。收到数据的 `receive_freshness` 为 `unknown`，应用功能结论为 `function_verified=false`。

```json
{
  "ok": true,
  "status": "ok",
  "command": "serial",
  "serial": {
    "operation": "read",
    "device": {
      "port": "COM7",
      "vid": 6790,
      "pid": 29987,
      "serial_number": "UART-007",
      "location": "1-3"
    },
    "settings": {
      "baudrate": 115200,
      "bytesize": 8,
      "parity": "N",
      "stopbits": 1
    },
    "sent_bytes": 0,
    "received_bytes": 8,
    "send_attempted": false,
    "elapsed_ms": 0,
    "raw": {
      "path": "<workspace>/.mcuops/serial-runs/<run_id>/rx.bin",
      "size": 8,
      "sha256": "1b1e777c8b4cf362e413966901d019e7c5c681f6514103df040de1a203dbbcad"
    },
    "decode": {
      "encoding": "utf-8",
      "status": "ok",
      "text": "RUN OK\r\n"
    },
    "completion_reason": "byte_limit",
    "control_line_side_effects_possible": true,
    "receive_freshness": "unknown",
    "function_verified": false
  }
}
```

## 变更文件与验证

| 路径 | 变更 |
| --- | --- |
| [serial_io.py](../src/mcuops/serial_io.py#L35) | 新增枚举、端口选择、发送门禁、会话、有限读取与结果证据。 |
| [config.py](../src/mcuops/config.py#L42) | 扩展既有用户策略格式以接受并验证 `serial_send`，工程配置契约保持原样。无该字段的策略继续兼容，无效策略仍统一拒绝。 |
| [cli.py](../src/mcuops/cli.py#L86) | 注册实际 `serial` 命令，沿用 JSON 信封及退出码，显示原始数据路径与转义后的文本。 |
| [pyproject.toml](../pyproject.toml#L13)、[uv.lock](../uv.lock#L17) | 锁定唯一直接运行时依赖 pySerial 3.5，Python 要求保持 >=3.10。 |
| [test_serial_io.py](../tests/test_serial_io.py)、[test_cli.py](../tests/test_cli.py#L32) | 新增 21 项串口替身测试。保留基线 CLI 测试并更新保留命令断言。 |
| [架构](architecture.md#串口与板上断言)、[英文 README](../README.md#serial-io)、[中文 README](../README.zh-CN.md#串口通信) | 更新 M3 状态、接口及边界。 |

Windows / Python 3.13.12，使用已核实的 OpenOCD 路径设置 `MCUOPS_JIM_OPENOCD`，让既有 Jim Tcl 无硬件测试参与全量回归。

```powershell
uv lock --check
uv run --locked python -B -m unittest discover -s tests -v
```

锁定检查通过。全量 **140 项通过，0 失败、0 跳过**，耗时 68.142 秒。原有 119 项加 21 项串口替身测试。测试覆盖枚举、空列表、歧义、缺序列号、开口失败、占用与权限、接收及上限、解码与二进制、断开、发送授权撤销、超时总预算及 JSON 和原始字节 SHA-256 一致性。项目仍为 MIT。pySerial 通过 uv 作为依赖安装，许可证为 BSD-3-Clause。 [pySerial 3.5 许可证](https://github.com/pyserial/pyserial/blob/v3.5/LICENSE.txt)

## 实板验收计划

1. 使用已知 UART 参数和输出内容的测试固件，确认 TX/RX、共地及电平。先用 `--list --json` 核对实际适配器与端口，关闭竞争串口工具。首次打开前由操作者确认 DTR/RTS 接线及可能的复位副作用。
2. 首轮仅接收，约定输出后检查字节数、内容、原始文件摘要和终止原因。静默用例检查无数据超时。物理拔插仅在操作者另行确认后测试，确认错误和部分证据。
3. 单独批准发送后，人工配置精确授权，使用明确无副作用的回显或挑战数据，检查单次发送及响应。验收完成后撤销该条授权。本轮未打开或发送到任何真实 COM 端口。

## M4 可复用接口

[open_serial](../src/mcuops/serial_io.py#L87) 提供可持有的上下文管理句柄，[collect](../src/mcuops/serial_io.py#L109) 接收绝对单调时钟截止时间和调用方缓冲区。M4 可在复位前打开同一会话，自行建立旧缓冲处理边界，复位后复用 `collect`，需要主动挑战时复用 [require_send](../src/mcuops/serial_io.py#L77) 和发送前设备复核。M3 保留原始观测，不给缓冲数据赋予固件版本或应用功能结论。本轮未实现 M4 `verify`。

等待 ChatGPT 初审及 Antigravity 独立审查。
