"""Bounded subprocess execution with separate stdout and stderr capture."""

from contextlib import nullcontext
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from time import monotonic


OUTPUT_LIMIT = 1024 * 1024
REAP_TIMEOUT = 3


@dataclass(frozen=True)
class ProcessResult:
    status: str
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    error: str | None = None
    cleanup_error: str | None = None
    stdout_bytes: bytes = b""
    stderr_bytes: bytes = b""


def _read_capture(stream):
    stream.seek(0)
    data = stream.read(OUTPUT_LIMIT + 1)
    return data[:OUTPUT_LIMIT], len(data) > OUTPUT_LIMIT


def _cleanup(process, job, assigned):
    errors = []
    try:
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
    except OSError as exc:
        errors.append(f"close startup pipe: {exc}")
    try:
        if assigned:
            job.terminate()
        elif job is not None:
            process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    except OSError as exc:
        errors.append(f"terminate process tree: {exc}")
    try:
        process.wait(timeout=REAP_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        errors.append(f"reap process: {exc}")
    return " | ".join(errors) if errors else None


def run_process(argv, *, cwd: Path, timeout: float, encoding: str = "utf-8", env=None):
    """Capture text with replacement for invalid bytes, plus the same bounded raw bytes."""
    if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("argv must be a non-empty list or tuple of strings.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Process timeout must be finite and positive.")
    b"a".decode(encoding, errors="replace")

    if os.name == "nt":
        from ._winjob import Job

        containment = Job()
    else:
        containment = nullcontext()

    started = monotonic()
    with tempfile.TemporaryDirectory(prefix="mcuops-process-") as capture_dir:
        tool_result = Path(capture_dir) / "tool-result.json"
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            try:
                with containment as job:
                    return _run(argv, cwd, timeout, encoding, started, job, stdout, stderr, tool_result, env)
            except OSError as exc:
                return ProcessResult("start_failed", error=str(exc))


def _run(argv, cwd, timeout, encoding, started, job, stdout, stderr, tool_result, env=None):
    command = argv
    if job is not None:
        # The helper cannot start the requested tool before assignment succeeds.
        command = [sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve()), str(tool_result), *argv]
    process = subprocess.Popen(
        command, cwd=cwd, shell=False, env=env,
        stdin=subprocess.PIPE if job is not None else subprocess.DEVNULL,
        stdout=stdout, stderr=stderr, start_new_session=job is None,
    )
    assigned = False
    code = None
    error = None
    status = "start_failed"
    try:
        if job is not None:
            job.assign(process.pid)
            assigned = True
            process.stdin.write(b"1")
            process.stdin.close()
        runner_code = process.wait(timeout=max(0, timeout - (monotonic() - started)))
        if job is None:
            code = runner_code
        elif tool_result.is_file():
            outcome = json.loads(tool_result.read_text(encoding="utf-8"))
            code, error = outcome["returncode"], outcome["error"]
        else:
            error = f"Windows launcher exited with {runner_code} without reporting the target result."
        if code is not None:
            status = "ok" if code == 0 else "nonzero_exit"
    except subprocess.TimeoutExpired:
        status, error = "timeout", f"Process exceeded {timeout:g} seconds."
    except OSError as exc:
        error = str(exc)
    finally:
        cleanup_error = _cleanup(process, job, assigned)

    if cleanup_error is not None and status == "ok":
        status = "cleanup_failed"
    out, out_truncated = _read_capture(stdout)
    err, err_truncated = _read_capture(stderr)
    return ProcessResult(
        status, code, out.decode(encoding, errors="replace"), err.decode(encoding, errors="replace"),
        out_truncated, err_truncated, error, cleanup_error, out, err,
    )


def _windows_launcher():
    """Wait behind a pipe gate, then start the target in the inherited job."""
    if sys.stdin.buffer.read(1) != b"1":
        return 1
    try:
        result = subprocess.run(sys.argv[2:], stdin=subprocess.DEVNULL, shell=False, check=False)
    except (OSError, ValueError) as exc:
        outcome = {"returncode": None, "error": str(exc)}
    else:
        outcome = {"returncode": result.returncode, "error": None}
    Path(sys.argv[1]).write_text(json.dumps(outcome), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(_windows_launcher())
