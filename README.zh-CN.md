<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/README/hero-dark.svg">
    <img src="assets/README/hero-light.svg" alt="MCUOps — Build. Flash. Verify." width="100%">
  </picture>
</p>

<p align="center">
  MCUOps 帮助嵌入式开发者与 AI Agent 自动编译、烧录并验证真实 MCU，并记录实际构建、写入和测试的内容。
</p>

<p align="center">
  <strong>简体中文</strong> &nbsp;|&nbsp; <a href="README.md"><strong>English</strong></a>
</p>

<p align="center">
  <a href="#核心能力">核心能力</a> ·
  <a href="#工作流程">工作流程</a> ·
  <a href="#系统架构">系统架构</a> ·
  <a href="#实际硬件验证">实际硬件</a> ·
  <a href="#安装">安装</a>
</p>

<p align="center">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-2F6F62?style=flat-square">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square">
  <img alt="Platform: Windows x64" src="https://img.shields.io/badge/platform-Windows%20x64-4B5563?style=flat-square">
  <img alt="Runtime: pySerial 3.5" src="https://img.shields.io/badge/runtime-pySerial%203.5-6B7280?style=flat-square">
  <img alt="Status: Release Candidate" src="https://img.shields.io/badge/status-Release%20Candidate-C98A3A?style=flat-square">
</p>

---

一套本地 CLI 驱动 Keil、OpenOCD 与 pySerial，并把构建、烧录和串口证据关联成可事后核查的凭据，而不是只凭一行日志。

## 核心能力

| 能力 | 作用 |
| --- | --- |
| **Build** | 在 Windows x64 上驱动 Keil UV4，支持 ARMCC5、Arm Compiler 6 与 C51。只有工具退出码、Target、日志与产物身份相互一致时才发布固件；外部构建钩子需审阅并按工程摘要单次授权。 |
| **Flash** | 面向中密度 STM32F103，通过 OpenOCD 与 CMSIS-DAP HID 探针完成身份核对、暂停、扇区擦除、写入、逐字节读回和复位。 |
| **Serial** | 使用 pySerial 枚举端口，进行有界被动接收；只有被用户授权明确覆盖的字节才会发送。 |
| **Verify** | 一条命令闭环：授权预检、重新构建、打开串口、烧录、读回、复位，然后发送全新的 `ping_nonce_v1` 挑战并匹配应答。 |
| **Doctor** | 只读的主机诊断，覆盖工具、工程配置、策略与已连接设备。不打开串口，不建立 SWD 会话。 |
| **Agent Skill** | 一层很薄的项目级 Skill，已在 Codex 的 Skill 发现流程中验证，负责选命令、传参和转述 JSON；安全判断留在 CLI。 |

所有命令都支持 `--json` 并返回稳定的退出码，Agent 可以按 `status`、`stage_failed` 和 `error` 分支处理，而无需解析自然语言输出。

## 工作流程

`verify` 是统一闭环，每个阶段也可以单独执行。

```mermaid
flowchart TB
  P["授权预检<br/>写入与串口授权 · 板配置 · 端口 · 探针"] --> B["构建<br/>Keil UV4 全量重建 · 可信 HEX"]
  B --> S["打开串口会话<br/>在烧录和复位之前"]
  S --> F["烧录<br/>暂停 · 扇区擦除 · 写入"]
  F --> R["完整读回<br/>全部预期字节比对"]
  R --> X["复位<br/>仅在全部匹配之后"]
  X --> C["挑战<br/>发送全新 ping_nonce_v1 · 匹配精确应答"]
  C --> E["Verify Receipt<br/>关联构建、烧录与串口证据"]
```

授权预检会在任何硬件会话开始前解析工程、Target、板配置、策略授权、可信 OpenOCD 构建与串口设备。串口会话会跨烧录保持打开，因此挑战只会发往已授权的同一端口，而且必须在完整读回匹配并复位之后才发送。

匹配到新 nonce 的应答只证明该次挑战的新鲜度。它不提供加密身份认证，也不能说明与本次断言无关的应用功能。

## 系统架构

```mermaid
flowchart TB
  DEV["开发者"] --> CLI
  AGENT["AI Agent + 项目级 Skill"] --> CLI

  CFG["工作区 mcuops.json<br/>project · Target · hardware_target"] --> CLI
  POL["用户策略<br/>授权 · 可信工具"] --> CLI

  CLI["MCUOps CLI<br/>授权 · 工作区锁 · 凭据"]

  CLI --> KEIL["Keil UV4"]
  CLI --> OCD["OpenOCD"]
  CLI --> SER["pySerial"]

  KEIL --> ART["固件产物<br/>HEX / AXF"]
  OCD --> PROBE["CMSIS-DAP 探针"]
  PROBE --> MCU["STM32F103 目标板"]
  SER --> UART["USB 转串口<br/>CH340"]
  UART --> MCU

  CLI --> REC[".mcuops 凭据<br/>build · flash · verify"]
```

授权、工作区加锁和证据写入都由 CLI 负责。工作区配置只提供工程路径、Target 名称和 `hardware_target` 名称，不能携带授权字段，也不能指定策略文件。OpenOCD 参数、Tcl 命令和固件路径来自固定的 CLI 逻辑与暂存副本，不来自工程文件。构建钩子默认拦截；一旦显式放行，钩子以操作者自身权限运行。

这些机制用于防止误操作和配置注入，不构成操作系统级沙箱：可信工具、获准的构建钩子以及同权限进程仍然以操作者权限行事。

## 实际硬件验证

v0.1.0 的证据来自一套真实测试装置，而不是一张兼容性矩阵。

| 组件 | 作用 | 已验证 |
| --- | --- | --- |
| STM32F103C8T6 | 目标板 | 真实烧录、逐字节读回、复位、串口与完整 Verify |
| CMSIS-DAP（HID） | 调试探针 | 已完成真实烧录。使用经核实的 EIDE Windows HID 构建时，DAP_Info 协议序列报告允许缺省，因为 USB 身份与芯片 UID 门禁仍会执行。 |
| CH340 | USB 转串口 | 有界接收、授权发送、复位后的挑战应答 |
| OpenOCD `0.12.0-rc2-g7a1adfbec` | 烧录后端 | EIDE Windows HID 构建，按 EXE、HIDAPI 与配置摘要固定 |

**已验证边界**

- 仅 Windows x64。
- 仅中密度 STM32F103；`hardware_target` 是显式配置名称。
- 实板路径为 CMSIS-DAP **HID**；CMSIS-DAP **Bulk** 目前只有替身测试覆盖，仍待实物验证。
- 仅对精确核实的 EIDE `7a1adfbec` Windows HID 构建，才允许 DAP_Info 协议序列报告缺省，且前提是 PnP 父实例、VID/PID、原始 USB 序列、唯一 HID 集合与芯片 UID 全部通过。未知构建、报告不符或存在歧义，以及 **Bulk** 写入，仍要求匹配的协议报告。
- C51 仅覆盖**构建**，C51 烧录不在范围内。
- 其他操作系统、开发板和烧录后端超出已验证范围。
- 打开串口可能改变 DTR/RTS，该瞬态尚未进行电气测量。

## 示例工程

三个可直接构建的 STM32F103 工程，各自带有 `mcuops.json`：

| 示例 | 说明 |
| --- | --- |
| [`stm32f103-blink`](examples/stm32f103-blink/) | 最小固件：构建 Target 并烧录可信 HEX |
| [`stm32f103-uart`](examples/stm32f103-uart/) | 有界串口输出与被动采集 |
| [`stm32f103-challenge`](examples/stm32f103-challenge/) | 完整 Verify 所需的 `ping_nonce_v1` 协议 |

## 安装

需要 Python 3.10 或更高版本。

```powershell
python -m pip install .
mcuops --version
mcuops doctor --json
```

也可用 `python -m pip install "<MCUOPS_WHEEL>"` 安装本地 wheel。`uv` 是可选工具，便于锁定开发环境。Keil 与 OpenOCD 由需要相应工作流的使用者单独安装；CLI 本身只依赖 Python 和 pySerial。

## 快速开始

```powershell
mcuops doctor --workspace "<WORKSPACE>" --mdk-uv4 "<UV4_EXE>" --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --list-targets --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --rebuild --json
mcuops serial --list --json
mcuops serial --workspace "<WORKSPACE>" --port "<PORT>" --baudrate 115200 --timeout 2 --max-bytes 256 --encoding utf-8 --json
```

`doctor` 退出 0 表示诊断完成——请逐项查看各能力的缺项、授权状态和尚未验证的实物状态。`build` 默认增量构建；构建成功时也可能没有符合烧录条件的 HEX。串口示例按 115200 波特率、8N1、无流控只读接收。

## 授权硬件操作

操作者维护 `~/.mcuops/policy.json`。写入授权绑定可信的 OpenOCD 安装、工程的 `hardware_target`、精确的探针与芯片身份，以及获批的 Flash 范围。串口发送需要匹配的用户授权；完整 Verify 还需要当前串口设备的 `ping_nonce_v1` 授权。

```powershell
mcuops flash --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --openocd "<APPROVED_OPENOCD_EXE>" --json
mcuops verify --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --openocd "<APPROVED_OPENOCD_EXE>" --port "<PORT>" --baudrate 115200 --json
```

执行烧录前，请针对指定开发板确认暂停、完整扇区擦除、写入、读回和复位。失败后目标可能仍处于暂停或部分写入状态。用完后撤销临时授权。策略模板见[烧录](docs/m2-delivery.md)、[USB 身份](docs/m2.2-fixes.md)、[Verify](docs/m4.1-delivery.md)。

Flash 使用该工程和 Target 最近一次可信构建，但不证明此后所有源码或依赖保持不变。用户级策略用于约束 MCUOps 内的误操作，不提供操作系统级隔离。

## 安全与证据

- **Build Receipt** 绑定工程、Target、构建身份和已验证的固件指纹。
- **Flash Receipt** 进一步记录目标身份、擦除范围、写入、已验证范围内的逐字节比对和复位。
- **Verify Receipt** 将 Build 与 Flash 凭据关联到串口采集和复位后的断言。

| 退出码 | 含义 |
| --- | --- |
| 0 | 成功 |
| 1 | 内部异常或尚未实现 |
| 2 | 参数或配置错误 |
| 3 | 安全门禁拦截 |
| 4 | 构建失败 |
| 5 | 探测、烧录或校验失败 |
| 6 | 串口或功能断言失败 |

工作区凭据、原始串口数据和设备身份归操作者所有。请将 `.mcuops/` 保持私有，并在本地管理保留期限。

## 项目状态

v0.1.0 是**本地发布候选**：双语 README、打包、安装测试和候选内容隐私检查均已完成。远端 CI 工作流尚未执行，也尚未打 Tag 或正式发布。

## 文档

- [架构与约束](docs/architecture.md)
- [Agent Skill 交付](docs/m4.2-skill-delivery.md)
- [发布前验收报告](docs/m4.3-release-readiness.md)
- [变更日志](CHANGELOG.md)
- [贡献说明](CONTRIBUTING.md)

## 参与贡献

欢迎提交 Issue 和 Pull Request。请让新增的能力声明始终有证据支撑：说明结果来自真实硬件、替身测试还是静态检查，并且不要把私有的工作区数据带进提交。

MCUOps 使用 [MIT 许可证](LICENSE)，唯一直接运行时依赖 pySerial 使用 BSD-3-Clause。
