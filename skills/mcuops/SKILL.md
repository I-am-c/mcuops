---
name: mcuops
description: Diagnose MCUOps environments, build Keil firmware, flash authorized STM32F103 boards, capture UART data, or run an explicitly approved Build–Flash–Verify workflow. Use when the user asks to operate an MCUOps project or interpret its JSON evidence.
---

# MCUOps

Use the MCUOps CLI for v0.1.0. Start with the actual workspace and the user's requested outcome. Use `mcuops doctor --workspace "<WORKSPACE>" --json` for uncertain prerequisites. Doctor and `serial --list` collect host metadata and leave COM and SWD sessions unopened.

## Choose the smallest operation

| User goal | CLI operation |
| --- | --- |
| Diagnose tools, project, devices or grants | `doctor` |
| Identify Keil Targets or compile firmware only | `build --list-targets` or `build` |
| Program the latest trusted HEX and verify its bytes | `flash` |
| List ports or capture UART output | `serial --list` or bounded `serial` without `--send-hex` |
| Send specifically approved bytes and read UART output | `serial --send-hex` with a matching user grant |
| Rebuild, flash, reset and check a fresh challenge response | `verify` for firmware implementing `ping_nonce_v1` |

Read the [CLI reference](references/cli-reference.md) for supported options and examples. Read [Safety and evidence](references/safety-and-evidence.md) before any hardware write, COM open, serial send or assessment of a receipt.

## Authorization and stopping points

- Match the workspace, exact Keil Target and hardware to the user's request. Build-only requests end at the build result. A request to inspect an environment or list devices does not call for a COM or SWD session.
- Obtain explicit operator approval for the requested hardware operation and target. COM open can change DTR/RTS. A flash may halt, erase complete sectors, write and reset. Verify also opens a serial session, performs a fresh build and sends a single challenge. Check the applicable user-level grants in addition to the operator's approval.
- Leave real user policy changes to the operator. Never grant yourself access, broaden scope through project config, invoke external tools to circumvent an MCUOps gate, or retry a failed flash or verify without new approval.
- Use `--json` and retain the CLI exit code. Read `status`, `stage_failed`, `error`, stage results and referenced evidence. For a failure, report the last confirmed stage and possible hardware state before proposing any further action.
- Describe the verified scope. Flash byte equality, serial reception, a fresh challenge response and application behavior are separate claims. Identify mocked or offline results explicitly.

## v0.1.0 support

Windows Keil builds have real ARMCC5, ARMClang and C51 evidence. The supported flash path is Windows OpenOCD, CMSIS-DAP and medium-density STM32F103 with a trusted MCUOps Intel HEX receipt. STM32F103 with a CMSIS-DAP HID probe and CH340 has real flash, UART and full Verify evidence for the tested setup. Doctor reports current metadata. These results do not establish compatibility with every probe, board, tool build or UART adapter. C51 flashing, other flash backends, raw OpenOCD commands and arbitrary firmware files are outside this release.
