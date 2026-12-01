# MCUOps M2-T2 最小测试固件可信构建

2026-11-30（UTC+8） · **ARMCC5 可信构建通过，实板写入待单独批准**

## 工程与预期行为

独立工作区为 [examples/stm32f103-blink](../examples/stm32f103-blink/)。

| 文件 | 用途 |
| --- | --- |
| [blink.uvprojx](../examples/stm32f103-blink/blink.uvprojx) | STM32F103C8T6、ARMCC5.06、HEX 输出及两段内存布局 |
| [startup.s](../examples/stm32f103-blink/startup.s) | 向量表、复位入口及默认异常处理 |
| [blink.c](../examples/stm32f103-blink/blink.c) | 切到 8 MHz HSI，以 SysTick 轮询每 500 ms 翻转 PC13 |
| [blink.sct](../examples/stm32f103-blink/blink.sct) | 首地址向量表及链接范围，IROM 为 64 KiB，IRAM 为 20 KiB |
| [mcuops.json](../examples/stm32f103-blink/mcuops.json) | 相对工程路径、Target 和通用授权名 `mcuops-f103-blink` |
| [.gitignore](../examples/stm32f103-blink/.gitignore) | 忽略构建产物、运行凭据和 µVision 本机文件 |

PC13 配置为 2 MHz 推挽。假定 LED 低电平点亮，预期亮约 500 ms、灭约 500 ms。
周期由内部 RC 的实际频率决定。操作者仍须确认测试板 LED 的引脚、极性和负载。
启动入口直接调用 `blink_run`，因此保持固件无须初始化的 RAM 数据，未接入中断、
串口、RTOS 或 C 运行库。向量、C 代码、链接布局和工程配置为本任务原创，沿用
项目 [MIT 许可证](../LICENSE)。工程声明本机工具可用的 Keil 设备包元数据，
`stdint.h` 由 ARMCC 环境提供，未将 CMSIS、设备包、厂商头文件、启动源码、
编译器或运行库加入项目。实际链接映射只列 `startup.o` 与 `blink.o`，
库贡献为零。寄存器、HSI 及 PC13 电气限制按厂商资料核对。
[ST RM0008](https://www.st.com/resource/en/reference_manual/rm0008-stm32f101-stm32f102-stm32f103-stm32f105-and-stm32f107-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) ·
[STM32F103C8 数据手册](https://www.st.com/resource/en/datasheet/stm32f103c8.pdf)

## 构建与凭据

从 MCUOps 根目录执行一次全量重建。下列命令用占位符代替本机 UV4 绝对路径，
私有记录保留实参。

```powershell
uv run --locked python -B -m mcuops build --workspace examples/stm32f103-blink --uv4 "<UV4_EXE>" --rebuild --warnings-as-errors --json
```

- MCUOps 与 UV4 均退出 **0**。实际编译器为 **ARMCC V5.06 update 6 (build 750)**，
  错误 **0**，警告 **0**。
- Build Receipt 为 schema 1、evidence version **2**，build ID
  `97f26bcd871a414ea7ea423776e55630`。最新构建索引状态为 `ok`。
  CLI JSON 中的凭据与落盘内容一致，对照索引复核了凭据文件和工程 SHA-256，
  同时复核了原始日志摘要。凭据 SHA-256 为
  `1e0dfc0aa00a3528e6ac98483e7f8e7901edd5cf1ab6d5ade00fe6714cda722d`。
- `firmware_available=true`。对 `build/blink.hex` 逐项复核路径、普通单链接文件、
  大小、SHA-256、mtime、ctime、文件 ID 和卷 ID。完整本机指纹保留于私有凭据。
  SHA-256 为 `6083fe75ec5673502399adae08892a55c346ead8793ab635fbc702e27e715e78`。
- Intel HEX 文件本身为 **1,107 字节**，包含 **24 条数据记录、372 字节有效数据**。
  原始 HEX 通过当前 MCUOps Flash 路径的离线解析。首个 MSP 为 `0x20005000`，
  Thumb 复位向量为 `0x080000ED`，指向镜像内部。链接器报告 136 字节 Code、
  236 字节 RO-data，RW-data 与 ZI-data 均为 0。

## 地址计划

调用当前 `load_firmware`、`project_flash_range` 和 `address_plan` 离线复算。
物理容量来自最近已验收的只读凭据，写入时仍须在同一会话重核。

| 项目 | 半开区间或结果 |
| --- | --- |
| HEX 实际数据段 | 单段 `[0x08000000, 0x08000174)` |
| 最低 / 最高实际数据地址 | `0x08000000` / `0x08000173` |
| 工程 IROM | `[0x08000000, 0x08010000)`，64 KiB |
| 工程 IRAM | `[0x20000000, 0x20005000)`，20 KiB |
| 已探测物理 Flash | `[0x08000000, 0x08020000)`，128 KiB |
| 计划实际擦除 | 第 **0** 扇区，`[0x08000000, 0x08000400)`，1 KiB |
| 最小必要授权 | `flash_start=134217728`，`flash_end=134218752`，上限不含 |
| IROM、物理 Flash、授权交集 | `[0x08000000, 0x08000400)`，与计划擦除完全相同 |

虽然 HEX 只用 372 字节，**擦除会覆盖整个首扇区**。其中 652 字节未由这份 HEX
写入，原有数据仍会随所在扇区擦除。首扇区含向量表，替换后原应用通常无法再按原样启动。

## 人工授权准备

先确认同一块可恢复测试板、探针和 SWD 接线，板处于正常主 Flash 启动条件，PC13
可安全驱动相应 LED，并明确同意擦除首扇区、写入、校验和复位。若原固件或首扇区
数据需要保留，应在批准写入前确认另有可恢复副本。私有验收记录包含真实探针、
PnP 父实例、芯片 UID 和完整建议策略，操作者自行配置。以下只展示结构与最小范围。

```json
{
  "openocd_executable": "<APPROVED_OPENOCD_EXE>",
  "hardware_write": ["mcuops-f103-blink"],
  "openocd_targets": {
    "mcuops-f103-blink": {
      "probe_serial": "<RAW_USB_SERIAL>",
      "probe_usb_instance": "<FULL_USB_PARENT_INSTANCE>",
      "chip_uid": "<MCU_UID>",
      "flash_start": 134217728,
      "flash_end": 134218752
    }
  }
}
```

下一阶段命令如下，**须待单独明确批准及人工配置后执行**。授权只覆盖板和地址，
人工审核仍应确认当前索引、build ID 和 HEX 摘要与本报告一致。若重新构建，先复核新凭据
和实际擦除范围。

```powershell
$tool = (Get-Content -Raw -LiteralPath (Join-Path $env:USERPROFILE '.mcuops/policy.json') |
  ConvertFrom-Json).openocd_executable
uv run --locked python -B -m mcuops flash --workspace examples/stm32f103-blink --openocd $tool --json
```

本轮只完成构建与离线核验。当前用户策略仍只有工具授权，没有写入授权。
未发起 SWD、halt、复位、擦除或烧录。实际 LED 与时序未进行板上验证。
