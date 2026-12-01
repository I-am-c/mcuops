"""Replacement UV4 subprocess used by the M1 regression suite."""

import json
import os
from pathlib import Path
import sys
import time

arguments = sys.argv[1:]
project = Path(arguments[1])
target = arguments[arguments.index("-t") + 1]
log = Path(arguments[arguments.index("-o") + 1])
plan = json.loads((project.parent / "fake-plan.json").read_text(encoding="utf-8"))
assert target == plan["target"]
assert project.parent == Path.cwd()
assert arguments[0] in ("-b", "-r") and "-j0" in arguments
Path("invoked").write_text(arguments[0], encoding="ascii")
if plan.get("sleep"):
    time.sleep(plan["sleep"])
for name in plan.get("touch", []):
    path = project.parent / name
    assert path.is_file()
    now = path.stat().st_mtime_ns + 2_000_000_000
    os.utime(path, ns=(now, now))
for name, content in plan.get("files", {}).items():
    path = project.parent / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes.fromhex(content))
    # Preserve test determinism even where the platform has a coarse write timestamp.
    now = time.time_ns()
    os.utime(path, ns=(now, now))
if plan.get("modify_project"):
    project.write_bytes(project.read_bytes() + b"\n")
if plan.get("log") is not None:
    log.write_bytes(plan["log"].encode(plan.get("encoding", "utf-8")))
print("subprocess output must not escape the result envelope")
raise SystemExit(plan.get("returncode", 0))
