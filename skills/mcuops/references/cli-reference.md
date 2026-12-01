# MCUOps v0.1.0 CLI reference

Run the installed `mcuops` command, or from a prepared source checkout prefix it with `uv run --locked`. Replace placeholders with confirmed values. Paths may contain spaces. `<UV4_EXE>` and `<APPROVED_OPENOCD_EXE>` are absolute paths. Use the UV4 edition appropriate to the selected project and the OpenOCD installation approved in user policy. Use a port from the current enumeration and the actual firmware baud rate.

## Host checks and build

```powershell
mcuops doctor --workspace "<WORKSPACE>" --json
mcuops doctor --workspace "<WORKSPACE>" --mdk-uv4 "<MDK_UV4_EXE>" --c51-uv4 "<C51_UV4_EXE>" --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --list-targets --json
mcuops build --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --rebuild --json
```

Doctor accepts no workspace for a host-only snapshot. A zero exit means diagnostics completed. Inspect each capability and check status for missing prerequisites, lack of authorization and unverified live readiness. `build` accepts `.uvprojx` or `.uvproj`; omit `--project` or `--target` only when config or unique discovery resolves the choice. Omit `--rebuild` for an incremental build. Supply a project digest to `--allow-hooks` only after reviewing the external hooks and obtaining approval for their execution. Verify rejects Targets with external build hooks.

## Flash

Use this command only after approving the exact board and expected Flash effects, including sector erase and reset.

```powershell
mcuops flash --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --openocd "<APPROVED_OPENOCD_EXE>" --timeout 60 --json
```

If the operator specifically requests a live read-only SWD probe, use `flash --probe` with the current raw, case-sensitive USB serial. Confirm the operator permits an SWD session. Windows instance IDs and protocol-reported serials are separate from the USB serial.

```powershell
mcuops flash --workspace "<WORKSPACE>" --openocd "<APPROVED_OPENOCD_EXE>" --probe --probe-serial "<USB_SERIAL>" --json
```

## UART

```powershell
mcuops serial --list --json
mcuops serial --workspace "<WORKSPACE>" --port "<PORT>" --baudrate 115200 --timeout 2 --max-bytes 256 --encoding utf-8 --json
```

The example uses 115200/8N1 without flow control. Opening a port can affect control lines. A receive-only call omits `--send-hex`. For an expressly approved manual transmission, use `--send-hex "<AUTHORIZED_HEX_BYTES>"` on the same bounded call only after matching the current device and the applicable policy grant. Prefer narrowly scoped fixed bytes for manual probes.

## Full verification

Use a Target that implements the challenge protocol and a UART grant scoped to `ping_nonce_v1`. Confirm approval for the complete operation before running this command once.

```powershell
mcuops verify --workspace "<WORKSPACE>" --project "<PROJECT>" --target "<TARGET>" --uv4 "<UV4_EXE>" --openocd "<APPROVED_OPENOCD_EXE>" --port "<PORT>" --baudrate 115200 --timeout 300 --response-timeout 5 --max-bytes 4096 --warnings-as-errors --json
```

Verify owns the build, serial open, flash, reset and challenge sequence. Inspect the subreceipts it produced. Failed Verify runs should be reported from their existing evidence before deciding whether any separately authorized diagnostic operation is needed.
