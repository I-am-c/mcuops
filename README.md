# MCUOps

**Build. Flash. Verify.**

MCUOps is a local CLI for embedded developers and AI agents. It builds firmware, programs an authorized board, and records which firmware was built, written and verified.

[简体中文](README.zh-CN.md) · [Architecture](docs/architecture.md) · [Agent Skill](docs/m4.2-skill-delivery.md) · [Changelog](CHANGELOG.md)

## Supported in v0.1.0

| Capability | Validated scope |
| --- | --- |
| Keil build | Windows x64, with real builds using ARMCC5, Arm Compiler 6 and C51 |
| Flash and readback | Windows, medium-density STM32F103, CMSIS-DAP and OpenOCD. Board testing used an STM32F103C8T6 setup, a HID probe and OpenOCD `0.12.0-rc2-g7a1adfbec` |
| UART and end-to-end Verify | CH340 on the same setup, including bounded receive, authorized send and a fresh challenge after reset |
| Doctor and Agent Skill | Windows host metadata diagnostics and project-local Skill discovery in Codex |

C51 support covers build only. CMSIS-DAP Bulk has substitute-test coverage and awaits real hardware validation. Other OSes, boards and flash backends are outside the validated scope. DTR/RTS transitions are possible at port open and have not been measured electrically.

## Install

Use Python 3.10 or later. In an activated virtual environment, install from the checkout with `python -m pip install .` or from a local wheel with `python -m pip install "<MCUOPS_WHEEL>"`.

```powershell
mcuops --version
mcuops doctor --json
```

The installed CLI requires Python and pySerial. uv is optional and useful for locked development. pip resolves the setuptools build backend when installing from source. Keil and OpenOCD are installed separately for the workflows that use them.

## Quick Start

```powershell
mcuops doctor --workspace "<WORKSPACE>" --mdk-uv4 "<UV4_EXE>" --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --list-targets --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --rebuild --json
mcuops serial --list --json
mcuops serial --workspace "<WORKSPACE>" --port "<PORT>" --baudrate 115200 --timeout 2 --max-bytes 256 --encoding utf-8 --json
```

Doctor exits 0 when diagnosis completes. Check each capability for missing prerequisites, permissions and unverified live state. Select the correct UV4 edition, exact Target and current serial port. `build` defaults to incremental. External build hooks require review and a digest-specific opt-in. A successful build can lack eligible HEX. The serial example is passive receive at 115200 baud, 8N1 with no flow control. Opening a port may affect control lines.

## Authorized hardware operations

The operator configures `~/.mcuops/policy.json`. An authorized write binds the trusted OpenOCD installation, workspace `hardware_target`, exact probe and chip identities, and the full required erase sectors. Serial sends require a matching user grant. Full Verify requires the `ping_nonce_v1` scope for the current UART device. See [Flash policy](docs/m2-delivery.md), [USB identity](docs/m2.2-fixes.md) and [Verify policy](docs/m4.1-delivery.md) for templates and details.

Obtain approval for the exact board, halt, full sector erase, write, readback and reset. Verify also opens the UART port and sends a challenge. Revoke temporary grants after use.

```powershell
mcuops flash --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --openocd "<APPROVED_OPENOCD_EXE>" --json
mcuops verify --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --openocd "<APPROVED_OPENOCD_EXE>" --port "<PORT>" --baudrate 115200 --json
```

Flash uses the latest trusted build for the selected project and Target. It does not check the freshness of every source file or dependency. Verify rebuilds and needs firmware implementing the challenge protocol, such as the [challenge example](examples/stm32f103-challenge/). User policy prevents accidental operations within MCUOps. It is not an operating-system sandbox.

## Evidence

- **Build Receipt** binds the project, Target, build and verified firmware fingerprint.
- **Flash Receipt** adds the target identity, erase scope, write, full byte comparison and reset. A failure can leave hardware halted or partially programmed.
- **Verify Receipt** links the Build and Flash receipts to the UART capture and post-reset assertion. `nonce_matched` proves the configured challenge received its matching reply. It provides no cryptographic authentication or assurance about unrelated application functions.

Read the exit code with `status`, `stage_failed` and `error`. A passive capture or fixed reply does not establish freshness. Keep workspace `.mcuops` receipts, raw RX and device identifiers private and manage their retention locally.

See the [three examples](examples/), [Skill entry point](skills/mcuops/SKILL.md) and [contribution instructions](CONTRIBUTING.md). MCUOps is [MIT](LICENSE). pySerial, its sole direct runtime dependency, is BSD-3-Clause.
