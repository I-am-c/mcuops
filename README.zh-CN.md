# MCUOps

**Build. Flash. Verify.**

MCUOps 为嵌入式开发者和 AI Agent 提供本地 CLI，用于构建固件、烧录获授权的开发板，并记录实际构建、写入和验证的是哪一份固件。

[English](README.md) · [架构](docs/architecture.md) · [Agent Skill](docs/m4.2-skill-delivery.md) · [变更日志](CHANGELOG.md)

## v0.1.0 支持范围

| 能力 | 已验证范围 |
| --- | --- |
| Keil 构建 | Windows x64，已实际使用 ARMCC5、Arm Compiler 6 和 C51 构建 |
| 烧录及读回 | Windows、中密度 STM32F103、CMSIS-DAP 和 OpenOCD。实板使用 STM32F103C8T6 测试装置、HID 探针和 OpenOCD `0.12.0-rc2-g7a1adfbec` |
| 串口及完整 Verify | 同一装置上的 CH340，验证了有界接收、授权发送及复位后的新鲜挑战应答 |
| Doctor 与 Agent Skill | Windows 宿主元数据诊断，以及 Codex 的项目级 Skill 发现 |

C51 支持构建。CMSIS-DAP Bulk 有替身测试覆盖，待实物验证。其他系统、开发板和烧录后端超出已验证范围。打开串口时 DTR/RTS 可能变化，尚未进行电气测量。

## 安装

使用 Python 3.10 或更高版本。在已激活的虚拟环境中，用 `python -m pip install .` 安装项目源码，也可用 `python -m pip install "<MCUOPS_WHEEL>"` 安装本地 wheel。

```powershell
mcuops --version
mcuops doctor --json
```

已安装的 CLI 需要 Python 和 pySerial。uv 是可选工具，方便使用开发锁文件。源码安装时，pip 会解析 setuptools 构建后端。Keil 和 OpenOCD 由需要相应工作流的使用者单独安装。

## 快速开始

```powershell
mcuops doctor --workspace "<WORKSPACE>" --mdk-uv4 "<UV4_EXE>" --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --list-targets --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --rebuild --json
mcuops serial --list --json
mcuops serial --workspace "<WORKSPACE>" --port "<PORT>" --baudrate 115200 --timeout 2 --max-bytes 256 --encoding utf-8 --json
```

Doctor 退出 0 表示诊断完成。请查看各能力的缺项、授权及尚未验证的实物状态。选择正确的 UV4 版本、明确的 Target 和当前串口。`build` 默认增量构建。外部构建钩子需审阅并按工程摘要单次授权。构建成功时也可能没有符合烧录条件的 HEX。串口示例按 115200 波特率、8N1、无流控只读接收，开口可能改变控制线。

## 授权硬件操作

操作者配置 `~/.mcuops/policy.json`。写入授权绑定可信 OpenOCD、工程的 `hardware_target`、精确的探针和芯片身份，以及必要的完整擦除扇区。串口发送要求匹配的用户授权。完整 Verify 还需绑定当前串口设备的 `ping_nonce_v1` 范围。配置模板见[烧录策略](docs/m2-delivery.md)、[USB 身份](docs/m2.2-fixes.md)和 [Verify 策略](docs/m4.1-delivery.md)。

执行前须得到操作者对指定板的明确批准，涵盖暂停、完整扇区擦除、写入、读回和复位。Verify 还会打开串口并发送挑战。用完后撤销临时授权。

```powershell
mcuops flash --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --openocd "<APPROVED_OPENOCD_EXE>" --json
mcuops verify --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --openocd "<APPROVED_OPENOCD_EXE>" --port "<PORT>" --baudrate 115200 --json
```

Flash 使用该工程和 Target 最近一次可信构建，不检查所有源码或依赖的新鲜度。Verify 会重新构建，固件必须实现挑战协议，可参考[挑战示例](examples/stm32f103-challenge/)。用户级策略用于约束 MCUOps 内的误操作，不提供操作系统级隔离。

## 证据

- **Build Receipt** 绑定工程、Target、构建身份和已验证的固件指纹。
- **Flash Receipt** 进一步记录目标身份、擦除范围、写入、完整逐字节校验和复位。失败后硬件可能仍暂停或处于部分写入状态。
- **Verify Receipt** 将 Build 和 Flash 凭据与串口采集、复位后断言绑定。`nonce_matched` 证明本轮挑战收到了匹配应答，范围限于该断言，不提供加密身份认证。

结合退出码、`status`、`stage_failed` 和 `error` 判断结果。普通串口接收或固定应答不能证明新鲜度。工作区 `.mcuops` 中的凭据、原始串口数据和设备身份应保持私有，由操作者管理保留期限。

见[三个示例](examples/)、[Skill 入口](skills/mcuops/SKILL.md)和[贡献说明](CONTRIBUTING.md)。MCUOps 使用 [MIT](LICENSE) 许可证，唯一直接运行时依赖 pySerial 使用 BSD-3-Clause。
