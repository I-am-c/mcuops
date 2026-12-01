# Safety and evidence

## Preconditions

- For a write, confirm current probe and board identity, the workspace `hardware_target`, user-level target grant and permitted Flash range. Check the full erase sectors involved, including bytes adjacent to data within those sectors. MCUOps enforces the authoritative live gates on an approved operation.
- Standalone Flash uses the latest trusted Build Receipt V2 and verifies the project and firmware identities. It does not establish freshness of every source or external dependency. Build failures invalidate affected firmware eligibility. Never substitute a stale HEX or alternate programming tool.
- For serial send, require the current enumerated device identity and the applicable user grant. A serial adapter without a USB serial may need its current exact USB location. Verify requires a matching `ping_nonce_v1` scope. The legacy broad device grant and fixed-byte grants cannot authorize Verify. Ask the operator to configure and later revoke their own temporary grants.
- Verify builds afresh, opens serial before reset, checks flash bytes before reset, and sends a fresh challenge only after successful reset. A prior grant or prior successful run is not approval of a new hardware action.
- The user-level policy reduces accidental operations. It is not an operating-system security sandbox and offers no isolation from a malicious process running with the same permissions.

## Read the result

| Exit | Meaning |
| --- | --- |
| 0 | Requested command succeeded. For Doctor, diagnostics completed and capabilities may remain missing or unauthorized |
| 1 | Internal or diagnostic execution error |
| 2 | Invalid input or configuration |
| 3 | A policy or safety gate blocked the operation |
| 4 | Build failure or untrusted build evidence |
| 5 | Probe, flash or firmware verification failure |
| 6 | Serial or functional verification failure |

The outer status is `ok`, `failed`, `blocked`, `timeout` or `unverified`; stage entries can also be `skipped`. `unverified` means evidence is insufficient, and `skipped` gives no evidence that a stage ran. Inspect the exit code together with the JSON status, `stage_failed`, `error.code` and subreceipts. A missing, malformed or unconfirmed result should be reported as such.

- **Build Receipt:** check Build ID, exact project and Target, firmware availability and SHA-256. A successful build can lack eligible firmware.
- **Flash Receipt:** check its referenced build and firmware identity, probe and chip gates, erase scope, write, full byte comparison and reset. Successful byte comparison confirms the covered firmware bytes. It does not prove application behavior. `hardware_may_be_partial=true` means hardware state may be uncertain or partially changed. Report a possible halted state when indicated and stop without automatic retry, reset or recovery.
- **Serial evidence:** use RX byte count and raw artifact digest. A receive-only success or fixed PONG can include pre-existing data. Raw capture or a transport-level send count alone proves no fresh response.
- **Verify Receipt:** check Build ID, firmware SHA-256 and referenced Build and Flash evidence for the same run. Read the assertion and actual reply. `nonce_matched` is evidence that a complete reply matched this run's post-reset 128-bit challenge. It proves the configured challenge-response assertion only. This protocol is not cryptographic identity authentication.

For a partial or failed run, report the failed stage, which stages completed or were skipped, the relevant error, and what remains unknown. Keep raw receipts and device-specific paths or identifiers private. Use explicitly approved summaries for sharing.
