# MCUOps M1 开发交付报告

**日期：2026-11-30。目标版本：v0.1.0。**

M1 实现了 Windows Keil 构建、产物验证与凭据发布。ARMCC5、ARMClang 与 C51
均通过真实构建。已验证真实工程上的无变化增量复用、失败失效、关闭 HEX 后
拒绝遗留固件，以及 C51 警告门禁。开发停在 M1，等待 ChatGPT 验收和
Antigravity 独立审查。

## 文件与模块

| 变更 | 路径 | 职责 |
|---|---|---|
| 新增 | `src/mcuops/keil_project.py` | 工程发现、Target 选择、工具集配置、工件路径和钩子识别 |
| 新增 | `src/mcuops/keil_log.py` | 当次日志、Target 完成证据、编译器身份、大小与警告统计 |
| 新增 | `src/mcuops/keil_receipt.py` | 稳定文件指纹、Intel HEX 记录校验、最近尝试索引和共享产物失效 |
| 新增 | `src/mcuops/keil.py` | 执行 UV4、工作区锁、阶段结果、凭据和发布顺序 |
| 新增 | `tests/fake_uv4.py`、`tests/test_keil.py` | 替身 UV4 及 M1 回归 |
| 新增 | `docs/m1-delivery.md` | 本报告 |
| 修改 | `src/mcuops/cli.py`、`tests/test_cli.py` | 接入 build，既有保留命令继续测试 |
| 修改 | `README.md`、`README.zh-CN.md`、`docs/architecture.md` | 更新使用及安全契约 |

真实工程隔离副本、原始 UV4 日志、标准输出 JSON、凭据和索引留在项目
忽略的 `.mcuops/` 验证子目录。没有移动、重命名或删除既有文件。
原始业务工程、归档、公共模板与项目外记录均未编辑。

## CLI 和凭据

```powershell
uv run mcuops build --workspace "<WORKSPACE>" --project "USER/Project.uvprojx" --list-targets --json
uv run mcuops build --workspace "<WORKSPACE>" --project "USER/Project.uvprojx" --target "STM32F103C8T6" --uv4 "<UV4_EXE>" --rebuild --json
uv run mcuops build --workspace "<WORKSPACE>" --project "USER/Project.uvprojx" --target "STM32F103C8T6" --uv4 "<UV4_EXE>"
```

真实文本输出为 `Targets: STM32F103C8T6`。配置或参数错误退出 2，
未授权钩子、警告门禁和工作区忙退出 3，构建失败、超时和无法验证退出 4。
构建及可选 HEX 结论分开记录。其他四个命令继续返回 `not_implemented`。

真实 ARMCC5 增量调用的 JSON 摘录如下。路径已脱敏，省略了重复凭据和
文件系统标识字段，完整实例留在本地。

```json
{
  "schema_version": 1,
  "run_id": "c4bc3e6a160f4ec38d10847f4359f5c1",
  "ok": true,
  "status": "ok",
  "command": "build",
  "stage_failed": null,
  "stages": [
    {"name": "prepare", "status": "ok"},
    {"name": "build", "status": "ok"},
    {"name": "artifacts", "status": "ok"}
  ],
  "error": null,
  "timing": {"elapsed_ms": 5544.547},
  "receipt": "<WORKSPACE>/.mcuops/runs/c4bc3e6a160f4ec38d10847f4359f5c1/receipt.json"
}
```

同次运行的 `receipt.json` 摘录如下。

```json
{
  "schema_version": 1,
  "build_id": "c4bc3e6a160f4ec38d10847f4359f5c1",
  "project": "<WORKSPACE>/USER/Project.uvprojx",
  "target": "STM32F103C8T6",
  "project_sha256": "35f6bbac12d583e58bc4bef95c20c3cd72427f4c2c159832c8a90d243a332d2f",
  "tool": {
    "path": "<UV4_EXE>",
    "version": "5.28.0.0",
    "sha256": "5994c7d38b4ae0630f1294b47657ede638453791df6402e0879fb253bd6eb35f"
  },
  "compiler": {
    "family": "armcc5",
    "configured": "armcc5",
    "observed": "armcc5",
    "version": "V5.06 update 6 (build 750)"
  },
  "mode": "incremental",
  "status": "ok",
  "build_status": "ok",
  "uv4_returncode": 0,
  "errors": 0,
  "warnings": 0,
  "log": "<WORKSPACE>/.mcuops/runs/c4bc3e6a160f4ec38d10847f4359f5c1/uv4.log",
  "log_sha256": "98e3fac1272dbbdeda5c8e2d4fc5710af3e9f84188164f05d119b6240fde7fba",
  "started_at": "2026-11-30T08:00:26.064+00:00",
  "finished_at": "2026-11-30T08:00:31.594+00:00",
  "artifact_verification": "verified_firmware",
  "artifacts_verified": true,
  "firmware_available": true,
  "firmware": {
    "type": "hex",
    "path": "<WORKSPACE>/BUILD/Keil/Project.hex",
    "size": 66050,
    "sha256": "1c91b17691ff801cb50c083d153a1dedb7b681ca0ed40c2fbc996caa9d116198",
    "evidence": "incremental_reuse",
    "previous_build_id": "d36249ab9d00418dbcf15047d0295528"
  }
}
```

## 真实 Windows 构建

| 样本 | 实际工具 | 重建 | 紧接着增量 |
|---|---|---|---|
| 既有 STM32F103 工程隔离副本 | UV4 5.28，ARMCC 5.06 update 6 build 750 | UV4 0，0 错 0 警告，AXF 与 66,050 字节 HEX 已验证 | UV4 确认无工作，原受信 AXF/HEX 通过指纹复核并复用 |
| STM32F103 最小验证工程，基于隔离模板副本 | UV4 5.28，ARMClang 6.12 | UV4 0，0 错 0 警告，AXF 与 3,111 字节 HEX 已验证 | UV4 实际重新链接及生成 HEX，凭据记录 `generated` |
| 门窗报警 V1.0 隔离源码副本 | C51 UV4 5.14.1，安装目录编译器文件版本 9.54 | UV4 1，0 错 2 条 L16，扩展名为空的链接产物与 917 字节 HEX 已验证 | UV4 实际重新链接，`code=257`、`data=12.4`、`xdata=0`，凭据保留 12 字节及 4 位 |

- ARMCC5 注入受控编译错误时，UV4 2、错误 1、MCUOps 退出 4。旧 HEX 字节仍在，
  最近索引指向失败尝试，JSON 没有产物。恢复源文件后重建成功。
- 在同一隔离副本关闭 HEX 后重建，旧 HEX 字节保持，返回
  `verified_no_firmware`，仅发布已验证 AXF。恢复工程设置后重建成功。
- C51 用 `--warnings-as-errors` 时，UV4 构建仍完成，MCUOps 退出 3，无发布产物。
- 更大的 C51 实物测试工程在该 UV4 下触发 2 KiB 评估限制。把完整旧 STM32
  模板直接改用 ARMClang 会遇到旧 CMSIS 头的 C 语言模式兼容问题。两者均
  保留为真实失败记录。上表的成功验证使用较小的实际 C51 工程和最小 ARMClang
  工程，未修改工具授权、旧模板或生产源码。 [Keil 评估版本限制](https://www2.keil.com/limits)

## 自动化验证

```powershell
uv run --locked python -B -m unittest discover -s tests -v
```

Windows / CPython 3.13.12 全量 **58 项通过、0 失败、0 错误、0 跳过**，耗时 31.995 秒。新增 26 项 M1 测试。Python 3.10 语法模式检查通过，未执行 Python 3.10 实机回归。

回归涵盖三种编译器日志、L16 和警告门禁、编译失败、旧 HEX、关闭 HEX、
日志缺失或截断、无变化增量、产物或凭据被替换、错 Target 或路径、共享产物、
工作区锁、异常收尾、超时、中断、工程改动、钩子授权、中文空格路径、原子写入、
JSON 和退出码。M0/M0.1 测试入口保留，原 build 保留命令断言由实际构建
断言接替。公开文档包含脱敏示例。

## 许可及边界

M1 延用 MIT。参考了本机 embeddedskills PR #22 的日志、新鲜度与最近尝试
设计，以及 `stm32-keil.ps1` 的 UV4 调用经验，独立实现本项目模块与测试。
未复制第三方代码、工具二进制或私有业务工程到拟公开文件，未增加运行时依赖。
Keil 由操作者自行安装授权。UV4 参数与退出码按厂商文档和本机证据核对。
[Keil UV4 命令行](https://www.keil.com/support/man/docs/uv4cl/uv4cl_commandline.htm)

凭据能关联某次完成的构建、当次日志及具体文件，不覆盖完整源码依赖图、
跨工作区或 IDE 的并发操作、不证明 HEX 与原生文件逐段等价，也不证明
实物功能。支持范围以已验证的 Windows UV4 日志格式和当前工作区为界。
M2 尚未开始，本轮未烧录、未打开串口、未创建远端仓库或发布软件包。
