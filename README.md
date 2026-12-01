<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/README/hero-dark.svg">
    <img src="assets/README/hero-light.svg" alt="MCUOps — Build. Flash. Verify." width="100%">
  </picture>
</p>

<p align="center">
  MCUOps helps embedded developers and AI agents build, flash and verify real MCU firmware — and records what was actually built, written and tested.
</p>

<p align="center">
  <a href="README.zh-CN.md"><strong>简体中文</strong></a> &nbsp;|&nbsp; <strong>English</strong>
</p>

<p align="center">
  <a href="#capabilities">Capabilities</a> ·
  <a href="#workflow">Workflow</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#hardware-validation">Hardware</a> ·
  <a href="#install">Install</a>
</p>

<p align="center">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-2F6F62?style=flat-square">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square">
  <img alt="Platform: Windows x64" src="https://img.shields.io/badge/platform-Windows%20x64-4B5563?style=flat-square">
  <img alt="Runtime: pySerial 3.5" src="https://img.shields.io/badge/runtime-pySerial%203.5-6B7280?style=flat-square">
  <img alt="Status: Release Candidate" src="https://img.shields.io/badge/status-Release%20Candidate-C98A3A?style=flat-square">
</p>

---

One local CLI drives Keil, OpenOCD and pySerial, then links the resulting receipts so a result can be inspected later instead of trusted from a log line.

## Capabilities

| Capability | What it does |
| --- | --- |
| **Build** | Drives Keil UV4 on Windows x64 with ARMCC5, Arm Compiler 6 and C51. Publishes firmware only when the tool exit code, Target, log and artifact identity agree. External build hooks require review and a digest-specific opt-in. |
| **Flash** | Uses OpenOCD and a CMSIS-DAP HID probe on medium-density STM32F103: identity checks, halt, sector erase, write, full byte readback, reset. |
| **Serial** | Enumerates ports with pySerial, captures bounded passive receive, and sends only bytes covered by an explicit user grant. |
| **Verify** | One command closes the loop: preflight grants, rebuild, open UART, flash, read back, reset, then send a fresh `ping_nonce_v1` challenge and match the reply. |
| **Doctor** | Read-only host diagnostics for tools, project configuration, policy and connected devices. It opens no COM port and starts no SWD session. |
| **Agent Skill** | A thin project-local Skill, validated through Codex Skill discovery, that selects commands, passes parameters and relays JSON. Safety decisions stay in the CLI. |

Every command supports `--json` and returns a stable exit code, so an agent can branch on `status`, `stage_failed` and `error` instead of parsing prose.

## Workflow

`verify` is the closed loop. Each stage can also run on its own.

```mermaid
flowchart TB
  P["Preflight<br/>write and serial grants · board profile · port · probe"] --> B["Build<br/>Keil UV4 rebuild · trusted HEX"]
  B --> S["Open UART session<br/>before flash and reset"]
  S --> F["Flash<br/>halt · sector erase · write"]
  F --> R["Full readback<br/>all expected bytes compared"]
  R --> X["Reset<br/>only after a complete match"]
  X --> C["Challenge<br/>send a fresh ping_nonce_v1 · match exact reply"]
  C --> E["Verify Receipt<br/>build, flash and UART evidence linked"]
```

Preflight resolves the project, Target, board profile, policy grants, trusted OpenOCD build and UART device before any hardware session starts. The UART session stays open across flashing, so the challenge is sent to the same port that was authorized, and only after a full readback has matched and the target has been reset.

A reply that matches the fresh nonce proves freshness for that challenge only. It is not cryptographic authentication, and it says nothing about unrelated application functions.

## Architecture

```mermaid
flowchart TB
  DEV["Developer"] --> CLI
  AGENT["AI Agent + project Skill"] --> CLI

  CFG["Workspace mcuops.json<br/>project · Target · hardware_target"] --> CLI
  POL["User policy<br/>grants · trusted tools"] --> CLI

  CLI["MCUOps CLI<br/>authorization · workspace lock · receipts"]

  CLI --> KEIL["Keil UV4"]
  CLI --> OCD["OpenOCD"]
  CLI --> SER["pySerial"]

  KEIL --> ART["Firmware artifact<br/>HEX / AXF"]
  OCD --> PROBE["CMSIS-DAP probe"]
  PROBE --> MCU["STM32F103 target"]
  SER --> UART["USB-UART adapter<br/>CH340"]
  UART --> MCU

  CLI --> REC[".mcuops receipts<br/>build · flash · verify"]
```

The CLI owns authorization, workspace locking and evidence writing. The workspace file contributes only the project path, Target name and `hardware_target` name; it cannot carry grants or point at a policy file. OpenOCD arguments, Tcl commands and firmware paths come from fixed CLI logic and staged copies, not from the project. Build hooks are blocked by default and, when explicitly allowed, run with the operator's own privileges.

These are guardrails against mistakes and configuration injection. They are not an operating-system sandbox: trusted tools, approved build hooks and same-privilege processes still act with the operator's permissions.

## Hardware validation

The v0.1.0 evidence comes from one real bench setup, not from a compatibility matrix.

| Component | Role | Validated |
| --- | --- | --- |
| STM32F103C8T6 | Target board | Real flash, byte readback, reset, UART and full Verify |
| CMSIS-DAP (HID) | Debug probe | Real flash. The exact verified EIDE Windows HID build may omit the DAP_Info serial report; USB and target identity checks still run. |
| CH340 | USB-UART adapter | Bounded receive, authorized send, challenge reply after reset |
| OpenOCD `0.12.0-rc2-g7a1adfbec` | Flash backend | The EIDE Windows HID build, pinned by EXE, HIDAPI and configuration digests |

**Validated boundaries**

- Windows x64 only.
- Medium-density STM32F103 only; `hardware_target` is an explicit configuration name.
- CMSIS-DAP **HID** is the real-hardware path. CMSIS-DAP **Bulk** has substitute-test coverage and still awaits hardware validation.
- A missing DAP_Info serial report is accepted only for the exact verified EIDE `7a1adfbec` Windows HID build, and only after the PnP parent, VID/PID, raw USB serial, unique HID set and on-target UID all pass. Unknown builds, mismatched or ambiguous reports, and **Bulk** writes still require a matching protocol report.
- C51 covers **build only**; C51 flashing is out of scope.
- Other operating systems, boards and flash backends are outside the validated scope.
- Opening a serial port may toggle DTR/RTS. Those transients have not been measured electrically.

## Examples

Three ready-to-build STM32F103 projects, each with its own `mcuops.json`:

| Example | Shows |
| --- | --- |
| [`stm32f103-blink`](examples/stm32f103-blink/) | Minimal firmware: build a Target and flash the trusted HEX |
| [`stm32f103-uart`](examples/stm32f103-uart/) | Bounded UART output and passive capture |
| [`stm32f103-challenge`](examples/stm32f103-challenge/) | The `ping_nonce_v1` protocol needed for a full Verify |

## Install

Requires Python 3.10 or later.

```powershell
python -m pip install .
mcuops --version
mcuops doctor --json
```

Install from a local wheel with `python -m pip install "<MCUOPS_WHEEL>"`. `uv` is optional and useful for locked development. Keil and OpenOCD are installed separately for the workflows that use them; the CLI itself depends only on Python and pySerial.

## Quick start

```powershell
mcuops doctor --workspace "<WORKSPACE>" --mdk-uv4 "<UV4_EXE>" --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --list-targets --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --rebuild --json
mcuops serial --list --json
mcuops serial --workspace "<WORKSPACE>" --port "<PORT>" --baudrate 115200 --timeout 2 --max-bytes 256 --encoding utf-8 --json
```

`doctor` exits 0 when diagnosis completes — read each capability for missing prerequisites, permissions and unverified live state. `build` defaults to incremental mode; a successful build can still lack a flashable HEX. The serial example is passive receive at 115200 baud, 8N1, no flow control.

## Authorized hardware operations

The operator maintains `~/.mcuops/policy.json`. An authorized write binds the trusted OpenOCD installation, the project's `hardware_target`, the exact probe and chip identities, and the approved flash range. A serial send needs a matching user grant. A full Verify additionally needs `ping_nonce_v1` for the current UART device.

```powershell
mcuops flash --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --openocd "<APPROVED_OPENOCD_EXE>" --json
mcuops verify --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --openocd "<APPROVED_OPENOCD_EXE>" --port "<PORT>" --baudrate 115200 --json
```

Approve the exact board, halt, complete sector erase, write, readback and reset before running a flash. A failure can leave the target halted or partially programmed. Revoke temporary grants after use. Policy templates: [flash](docs/m2-delivery.md), [USB identity](docs/m2.2-fixes.md), [Verify](docs/m4.1-delivery.md).

Flash uses the latest trusted build for the selected project and Target; it does not prove that every source file or dependency is unchanged since that build. User policy constrains accidental operations inside MCUOps. It is not an operating-system sandbox.

## Safety and evidence

- **Build Receipt** binds project, Target, build identity and the verified firmware fingerprint.
- **Flash Receipt** adds target identity, erase scope, write, byte-for-byte comparison of the verified range and reset.
- **Verify Receipt** links the Build and Flash receipts to the UART capture and the post-reset assertion.

| Exit code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Internal error or not implemented |
| 2 | Argument or configuration error |
| 3 | Safety gate blocked the operation |
| 4 | Build failed |
| 5 | Probe, flash or verification failed |
| 6 | Serial or functional assertion failed |

Workspace receipts, raw RX captures and device identifiers belong to the operator. Keep `.mcuops/` private and manage its retention locally.

## Project status

v0.1.0 is a **local release candidate**: both READMEs, packaging, installation tests and the privacy review of the candidate are complete. The remote CI workflow has not run yet, and the release has not been tagged or published.

## Documentation

- [Architecture and invariants](docs/architecture.md)
- [Agent Skill delivery](docs/m4.2-skill-delivery.md)
- [Release readiness report](docs/m4.3-release-readiness.md)
- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)

## Contributing

Issues and pull requests are welcome. Please keep new capability claims tied to evidence: say whether a result came from real hardware, a substitute test or a static check, and keep private workspace data out of commits.

MCUOps is [MIT licensed](LICENSE). pySerial, its sole direct runtime dependency, is BSD-3-Clause.
