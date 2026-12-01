# MCUOps M0 开发交付报告

**日期：2026-11-30。项目：`<PROJECT_DIR>`。目标版本：v0.1.0。**

**M0 本地验收通过。** Windows 上使用 CPython 3.13.12 运行 20 项测试，
全部通过。CLI 和 wheel 已验证。交付停在 M0，等待架构审核和 Antigravity
独立代码审查。

## 文件树

以下是本轮新增的项目文件，专属虚拟环境与自动生成目录另列。

```text
<PROJECT_DIR>
├── .gitignore
├── LICENSE
├── README.md
├── README.zh-CN.md
├── pyproject.toml
├── uv.lock
├── docs
│   ├── architecture.md
│   └── m0-delivery.md
├── src
│   └── mcuops
│       ├── __init__.py
│       ├── __main__.py
│       ├── _winjob.py
│       ├── cli.py
│       ├── config.py
│       ├── process.py
│       ├── result.py
│       └── state.py
└── tests
    ├── test_cli.py
    ├── test_process.py
    └── test_state_config.py
```

生成目录为 `.venv/`、`.uv-cache/`、`build/` 和
`src/mcuops.egg-info/`，均纳入忽略规则。验证 wheel 位于
`.uv-cache/mcuops-wheel/mcuops-0.1.0-py3-none-any.whl`。
CC 既有任务记录增加一条交付索引。没有移动、重命名或删除既有用户文件。

## 关键模块

| 源码 | 职责 |
|---|---|
| `src/mcuops/cli.py`、`__main__.py` | argparse、安装入口和模块入口、文本和 JSON 输出。五个工作流命令为保留入口，均返回非零 |
| `src/mcuops/result.py` | 结果信封、schema 版本、运行 ID、固定状态和退出码 |
| `src/mcuops/config.py` | 工程参数与用户政策的独立读取、字段校验和默认拒绝硬件写入 |
| `src/mcuops/state.py` | UUIDv4、SHA-256、JSON 原子替换、跨进程工作区锁、`workspace_busy` |
| `src/mcuops/process.py` | 显式 argv、工作目录和超时，分开采集 stdout/stderr，区分成功、非零、无法启动和超时 |
| `src/mcuops/_winjob.py` | Win32 Job Object 分配、剩余成员终止与验证 |
| `docs/architecture.md` | M0 已实现边界、后续 receipt、固件暂存、授权、串口取证及 M1 至 M4 约定 |

保留入口还没有接线到构建、烧录、串口或硬件功能断言。M0 也没有实现可信
Keil 产物判断、实际 receipt、硬件授权绑定或分发版 Skill。MCP、GUI、云服务
和复杂调试均在首版范围之外。

## 实际验证

在工程根目录使用 `uv` 执行以下命令。
`UV_CACHE_DIR` 仅对任务进程设置为工程内 `.uv-cache`，
`UV_PYTHON_DOWNLOADS` 设置为 `never`。

```powershell
uv sync --python "<PYTHON_3_13_EXE>"
uv run --locked python -B -m unittest discover -s tests -v
uv --no-cache build --wheel --out-dir .uv-cache/mcuops-wheel
```

最后一次 Windows 测试统计为 **20 通过、0 失败、0 错误、0 跳过，11.476 秒**。
CLI 5 项，状态与授权 7 项，子进程 8 项。另以 Python 3.10 的语法模式解析
11 个源码和测试文件。该检查只覆盖语法，Python 3.10 未实际运行测试，
也没有创建或运行远端 CI。Wheel ZIP 完整性与 MIT 许可元数据已检查。

### CLI 实际输出

```text
> .venv\Scripts\mcuops.exe --help
usage: mcuops [-h] [--version] [--json] COMMAND ...
MCUOps - Build. Flash. Verify.

> .venv\Scripts\mcuops.exe --version
mcuops 0.1.0
```

两条命令退出码均为 0。`python -m mcuops` 的帮助与显式 `--help` 一致，
已由测试核对。带错误选项的 `python -m mcuops build --bad-option --json`
退出码为 2，返回 `failed / invalid_arguments`，命令记录为 `build`。

`python -m mcuops build --json` 的实际结果如下，退出码为 1。

```json
{
  "schema_version": 1,
  "run_id": "dad5d386250548fab292b03d6fcf10a8",
  "ok": false,
  "status": "skipped",
  "command": "build",
  "stage_failed": null,
  "stages": [],
  "artifacts": [],
  "error": {
    "code": "not_implemented",
    "message": "build is reserved and not implemented in M0."
  },
  "timing": {"elapsed_ms": 3.367}
}
```

### Windows 进程树实际证据

测试创建真实的三代 Windows 替身进程，并用 Win32 过程句柄确认对应 PID
已退出或不再存在。

```text
Windows tree [ok] all stopped: {'root': 41352, 'child': 39376, 'grandchild': 18364}
Windows tree [timeout] all stopped: {'root': 11220, 'child': 34228, 'grandchild': 27188}
```

另有一项注入 Job 分配失败的测试，确认目标程序没有生成启动标记。
大量输出测试各写入 4,000,000 字节至 stdout 和 stderr，验证无管道阻塞，
每路返回前 1 MiB 并标记截断。

第一次测试暴露了 Windows 本机文本编码与测试的 UTF-8 假设不一致，
以及 Job 活动计数可能先于进程句柄归零的问题。帮助改为 ASCII 标题，
清理增加实际进程句柄等待，最终全量回归通过。

## 依赖、许可与限制

- **运行时**使用 Python 标准库。Windows Job API 通过 `ctypes` 调用。
  pyserial 留待 M3 使用，M0 未安装或声明为运行依赖。
- **构建时**使用 setuptools 77 或更新版本，uv 管理开发环境。
  两者不作为 MCUOps 运行时依赖。
- 工程使用 MIT。代码原创实现，未复制 embeddedskills 或其他项目代码。
  Windows 作业管理按官方 API 的行为编写。 [Microsoft Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)
- Windows 清理保证的范围是分配到 Job 内并可由系统管控的进程。
  外部服务或 Job 外进程不在范围内。操作系统进程创建和文件系统调用
  不受 Python 等待超时强制打断。
- 返回的输出有大小上限，临时捕获文件在执行期间会随进程输出增长。
  采集按 UTF-8 解码，厂商工具编码适配保留给后续阶段。

本轮没有创建本地或远程 Git 仓库，没有上传、发布、操作真实硬件、
修改全局环境、现有 Skills、embeddedskills 或真实用户政策。
