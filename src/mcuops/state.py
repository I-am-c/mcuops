"""Run identities, artifact fingerprints and local workspace state."""

from contextlib import contextmanager
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
from uuid import uuid4


class WorkspaceBusy(TimeoutError):
    code = "workspace_busy"


def time_left(deadline, limit):
    """Apply an optional workflow deadline to a local operation's timeout."""
    remaining = limit if deadline is None else min(limit, deadline - time.monotonic())
    if remaining <= 0:
        raise TimeoutError("The verification time budget was exhausted.")
    return remaining


def new_run_id():
    return uuid4().hex


def sha256_file(path: Path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json_atomic(path: Path, value):
    """Write beside the destination so replace stays on the same filesystem."""
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", newline="\n",
        prefix=f".{path.name}.", suffix=".tmp", delete=False,
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(temporary, path)
        finally:
            stream.close()
            temporary.unlink(missing_ok=True)


def workspace_state_dir(workspace: Path):
    return workspace.resolve(strict=True) / ".mcuops"


def _try_lock(stream):
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        return False
    return True


@contextmanager
def workspace_lock(workspace: Path, *, timeout: float):
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Lock timeout must be finite and non-negative.")
    state_dir = workspace_state_dir(workspace)
    state_dir.mkdir(exist_ok=True)
    deadline = time.monotonic() + timeout
    # Closing releases the OS lock. Keep the lock file so waiters share one identity.
    with (state_dir / "workspace.lock").open("a+b") as stream:
        stream.seek(0)
        while not _try_lock(stream):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkspaceBusy(f"Workspace is busy: {workspace}")
            time.sleep(min(0.05, remaining))
        yield state_dir
