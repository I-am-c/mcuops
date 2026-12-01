"""Harmless OpenOCD replacement. Never accesses hardware."""

import json
from pathlib import Path
import sys
import time

plan = json.loads(Path(sys.argv[1]).read_bytes())
args = sys.argv[2:]
if args == ["--version"]:
    print("Open On-Chip Debugger " + plan.get("version", "0.12.0-fixture"), file=sys.stderr)
    raise SystemExit(0)
assert args == ["-s", ".", "-f", "session.tcl"]
script = Path("session.tcl").read_text(encoding="ascii")
assert "set mcuops_serial {" + plan.get("serial", "FIXTURE001") + "}" in script
assert "adapter serial $mcuops_serial" in script
assert "cmsis_dap_backend " + plan.get("backend", "hid") in script
assert "set mcuops_allow_missing_report " + str(int(plan.get("allow_missing_report", False))) in script
assert "gdb_port disabled" in script and "tcl_port disabled" in script and "telnet_port disabled" in script
assert "stm32f1x.cpu configure -event examine-end {}" in script
if plan.get("probe"):
    assert not any(command in script for command in ("halt", "reset run", "erase_sector", "write_image", "verify_image"))
elif plan.get("readback"):
    assert not any(command in script for command in ("checked halt", "reset run", "erase_sector", "write_image", "verify_image"))
    assert script.index("checked target_gate") < script.index("read_memory $address")
    assert Path("firmware.hex").read_bytes().hex() == plan["hex"]
else:
    assert "flash erase_sector 0 0 0" in script
    assert "flash write_image firmware.hex 0 ihex" in script
    assert script.index('checked adapter_gate') < script.index('checked target_gate') < script.index('checked halt') < script.index('flash erase_sector')
    assert script.index("verify_image firmware.hex") < script.index("read_memory $address") < script.index("reset run")
    assert Path("firmware.hex").read_bytes().hex() == plan["hex"]
if plan.get("sleep"):
    time.sleep(plan["sleep"])
lines = plan["lines"]
if not plan.get("omit_usb_marker") and "Info : CMSIS-DAP: Interface ready" in lines:
    lines.insert(lines.index("Info : CMSIS-DAP: Interface ready") + 1, "MCUOPS USB_SELECTION connected")
if any(line.startswith("MCUOPS TARGET ") for line in lines) and "MCUOPS FAILED probe" not in lines:
    index = next(i for i, line in enumerate(lines) if line.startswith("MCUOPS TARGET "))
    report = "matched" if any("CMSIS-DAP: Serial#" in line for line in lines) else "missing"
    lines.insert(index, "MCUOPS ADAPTER_IDENTITY " + report)
print("\n".join(lines), file=sys.stderr)
raise SystemExit(plan.get("code", 0))
