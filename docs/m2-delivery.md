# MCUOps M2 开发交付报告

目标版本 v0.1.0 · 2026-11-30

本文记录 M2 当时的实现与示例。当前探针身份字段和授权迁移见 [M2.1 修复报告](m2.1-fixes.md)。

已实现 Windows 上基于 Build Receipt V2 的 STM32F103 中密度 OpenOCD 烧录和
按探针序列号的只读探测。自动化验证与无硬件 OpenOCD 检查已完成。实板的探测、
烧录、校验及复位尚待操作者确认指定测试板后执行。

## 文件与职责

| 变更 | 文件 | 职责 |
| --- | --- | --- |
| 新增 | [flash.py](../src/mcuops/flash.py) | 工作区锁、V2 入参复核、暂存、地址计划、结果和 Flash Receipt |
| 新增 | [openocd.py](../src/mcuops/openocd.py) | 可信安装、固定配置、USB 唯一性、固定 Tcl 会话与硬件门禁 |
| 新增 | [test_flash.py](../tests/test_flash.py)、[fake_openocd.py](../tests/fake_openocd.py) | 替身 OpenOCD 和临时状态的回归验证 |
| 新增 | 本报告 | 实现、运行和验收记录 |
| 修改 | [cli.py](../src/mcuops/cli.py)、[test_cli.py](../tests/test_cli.py) | 激活 flash，复用 JSON 信封，调整保留命令覆盖 |
| 修改 | [config.py](../src/mcuops/config.py) | 保留精确 `hardware_write` 授权，增加可信安装和板配置 |
| 修改 | [keil_receipt.py](../src/mcuops/keil_receipt.py) | 复用 V2 读取和指纹，提取 HEX 校验及数据段，增加 OpenOCD 子集 |
| 修改 | [process.py](../src/mcuops/process.py) | 外部进程可显式传递环境，原调用的默认行为保留 |
| 修改 | [架构文档](architecture.md)、[README](../README.md)、[中文 README](../README.zh-CN.md) | 同步安全边界和操作入口 |

源码为原创实现，延用 MIT。依赖操作者本机的 OpenOCD 及其安装版脚本。脚本在
执行时临时复制，仓库中无第三方脚本或二进制。没有增加 Python 运行时依赖。

## 操作方式与用户授权

仅由操作者维护 `~/.mcuops/policy.json`。首次探测可只设置
`openocd_executable`。只有明确确认目标板、UID 和擦除范围后，才加入相应的
`hardware_write` 条目及同名板配置。下例是完整政策形状，序列号与 UID 使用替身值，
授权地址为主 Flash 起始后的 64 KiB，`flash_end` 为不包含的上限。

```json
{
  "openocd_executable": "<OPENOCD_EXE_ABSOLUTE_PATH>",
  "hardware_write": ["bench-f103"],
  "openocd_targets": {
    "bench-f103": {
      "probe_serial": "FIXTURE001",
      "chip_uid": "1234567890abcdef00000001",
      "flash_start": 134217728,
      "flash_end": 134283264
    }
  }
}
```

烧录时工作区根的 `mcuops.json` 只选择工程、Target 和已存在的授权名。

```json
{"project":"USER/Project.uvprojx","target":"STM32F103C8T6","hardware_target":"bench-f103"}
```

```powershell
uv run mcuops flash --help
uv run mcuops flash --workspace "<ISOLATED_WORKSPACE>" --openocd "<OPENOCD_EXE>" --probe --probe-serial "<CMSIS_DAP_USB_SERIAL>" --json
uv run mcuops build --workspace "<ISOLATED_WORKSPACE>" --project "USER/Project.uvprojx" --target "STM32F103C8T6" --uv4 "<UV4_EXE>" --rebuild --json
uv run mcuops flash --workspace "<ISOLATED_WORKSPACE>" --openocd "<OPENOCD_EXE>" --json
```

显式工具路径必须与用户政策一致。省略 `--openocd` 时，PATH 的绝对目录只用于
查找已审批的程序。标准安装布局为 `bin/openocd.exe` 与
`share/openocd/scripts/`。会话只使用 CMSIS-DAP 与 `stm32f1x` 的固定脚本和
固定文件名，忽略工程自带配置，关闭 GDB、Telnet 和 Tcl 监听。子进程 PATH 只含
可信安装和 Windows 系统目录，移除 `OPENOCD_SCRIPTS`。日志记录工具版本、二进制
和四份配置的 SHA-256。

探测要求 Windows 的当前 USB 父设备记录中恰有一项匹配选定序列号。调用采用
`adapter serial`。读取 MCU 芯片 ID、CPUID、容量和三字 UID，另记录 OpenOCD
给出的探针固件版本及序列号（若有）。烧录以操作者已确认的 UID 与精确探针序列号
配对，VID/PID 和芯片 ID 仅辅助识别类别。探测没有显式 halt、reset 或 Flash 命令。
标准 `examine-end` 回调会写 DBGMCU 寄存器，MCUOps 在初始化前将其清空。
SWD 附着仍涉及调试接口，操作员应先确认允许接入指定板。

## V2 复核与地址门禁

1. 持 M1 相同的工作区锁，从选择工程与 Target 到最终凭据发布。要求最新索引
   为 `ok`，凭据文件未重定向、SHA-256 匹配、schema=1、evidence=2、
   build ID 一致。工程规范路径、Target 和当前 XML SHA-256 需匹配。构建和
   产物状态须允许烧录，HEX 须为当前 Target 启用的有效候选产物。
2. 核对完整文件指纹，拒绝链接异常、重定向、历史失败、旧证据和缺失产物。
   将已验证字节复制到运行专用目录，重新核对 SHA-256 和 Intel HEX 数据段。
   OpenOCD 只打开该目录下的固定相对路径 `firmware.hex`。临时会话文件清理后
   保留独立日志和摘要。原 HEX 保持原状。
3. 校验 HEX 格式、校验和、EOF、重叠及地址算法。M2 只接受类型 00/01/04/05，
   拒绝重叠记录、空行和单条跨 64 KiB 边界的线性记录。保留 M1 的通用验证规则。
4. 数据与整扇区擦除计划均需处于主 Flash、政策区间及工程 IROM 交集内。
   工程以 Keil `Cpu/IROM` 和已有 `OnChipMemories/IROM`、
   `OCR_RVCT4` 的交集计，不因物理容量更大而扩大。Tcl 在同一连接中
   核对 UID、Cortex-M3、中密度 ID/修订号、64/128 KiB 容量及 OpenOCD
   探测的唯一 bank。物理复核通过后才允许 halt。
5. 擦除计划包含首末数据地址之间的连续 1 KiB 扇区，空隙或边界扇区中的
   未写入数据也可能被擦除。请求覆盖整座物理 bank 时拒绝，因为 STM32F1
   驱动可把该扇区范围转换成整片擦除。之后通过 `flash write_image`
   写入，调用无 `erase` 或 `unlock` 参数。无 Option Bytes、读保护解除
   或 raw 命令入口。

## 结果和证据

OpenOCD 固定脚本在每一阶段的原生命令成功后输出独立标记。`verify_image`
必须在写入完成之后报告与解析数据量相同的校验字节数。复位阶段以
`reset run` 成功及调试器报告目标运行作为证据。进程非零退出、截断、已知错误、
清理异常或阶段证据缺失均拒绝成功。授权或静态地址门禁退出 3，参数或配置错误
退出 2，OpenOCD 探测、写入、校验或复位失败退出 5，状态 I/O 故障退出 1。
硬件结果不明时提示设备可能被部分写入或仍处于暂停。工具不会自动重试或擦除恢复。

Flash Receipt 在 `.mcuops/flash-runs/<flash_run_id>/flash-receipt.json`。
执行前原子记录 `pending`，完成后原子更新。最终写入失败时可从待定凭据和日志
复核已执行的操作。下面摘录一次实际替身运行生成的 JSON。

```json
{
  "flash_run_id": "5a21af02173443829dd53af37058d0df",
  "build_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "build_receipt_sha256": "97912f7b9f3de54573ab519bf09b686b5329ef56ffc391238938e19abd87f93d",
  "firmware_sha256": "b164cce76e6f1444a997b7afdff3de15737638ce05ea01c890f7ddd0e21eb087",
  "status": "ok",
  "phases": {"probe":"ok","write":"ok","verify":"ok","reset":"ok"},
  "addresses": {
    "project": [134217728, 134283264],
    "data": [134217728, 134217730],
    "data_bytes": 2,
    "erase": [134217728, 134218752],
    "pages": [0, 0],
    "physical_check": true
  },
  "hardware_may_be_partial": false,
  "function_verified": false
}
```

## 验证与验收

```powershell
uv run --locked python -B -m unittest discover -s tests -v
```

Windows / CPython 3.13.12。保留基线 67 项测试的覆盖，新加 20 项。
最终全量 **87 项通过，0 失败、0 错误、0 跳过，耗时 46.784 秒**。
替身覆盖授权、状态与文件篡改、先暂存后派发、USB 与目标歧义、地址和扇区边界、
阶段日志缺失、进程退出与清理、待定凭据和最终原子写入。文件符号链接在当前机器
缺少创建权限时用替身覆盖，目录重定向使用真实 NTFS junction。

本机 OpenOCD 0.12.0-rc2-g7a1adfbec 通过版本与 `noinit` 配置检查。使用其
Jim Tcl 解释器，把目标接口和硬件操作换成替身后，复验了正确 UID 的完整阶段顺序，
以及错误 UID、整片覆盖、容量超限均在擦除前失败。配置检查包含中文路径，Windows
PowerShell 的 USB 过滤逻辑也使用合成设备记录实际运行。还读取了 M1.1 ARMCC5
和 ARMClang 实测凭据，均通过 M2 完整 V2 复核和写入地址规划。最近索引为 blocked
的 C51 样本未被接受。历史 OpenOCD
记录中的 64 KiB 工程、128 KiB 物理容量和额外擦除范围用于确定边界规则，
历史记录不构成本轮实板验收。

**实板待验。** 操作者需确认一块可恢复且可擦除覆盖扇区的 STM32F103C8T6 测试板，
使用 DAPLink 连接 SWDIO、SWCLK、GND 和适用的 3.3 V 目标参考，避免重复供电。
首次只授权探测，取得 USB 序列号和确认板上的 UID 后，再由操作者设置地址与写入
授权。验证目标是最小测试工程的探测、写入、校验及复位。实板验收与独立审查均待完成。

独立 flash 绑定最近可信构建的固件，不追踪完整源码依赖。OpenOCD 安装、
脚本及其运行依赖在信任边界内。暂存及锁面向误操作和同工作区协作，不提供对
同权限进程、并行 IDE、探针或硬件物理替换的绝对隔离。芯片 UID 不是防伪凭证。
首版支持范围限定为 OpenOCD 0.12.0 系列和当前中密度几何配置。复位成功不代表
板上应用功能通过。M2 保留 M0/M1 的锁、索引、凭据版本和进程清理架构。

[OpenOCD Flash 命令](https://openocd.org/doc/html/Flash-Commands.html) ·
[STM32F1 驱动实现](https://github.com/openocd-org/openocd/blob/v0.12.0/src/flash/nor/stm32f1x.c) ·
[OpenOCD 调试命令](https://openocd.org/doc/html/General-Commands.html)
