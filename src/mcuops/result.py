"""Stable CLI status and exit-code definitions."""

from enum import Enum, IntEnum
from time import monotonic

from .state import new_run_id


class Status(str, Enum):
    OK = "ok"
    FAILED = "failed"
    BLOCKED = "blocked"
    TIMEOUT = "timeout"
    UNVERIFIED = "unverified"
    SKIPPED = "skipped"


class ExitCode(IntEnum):
    SUCCESS = 0
    INTERNAL = 1
    INVALID_INPUT = 2
    BLOCKED = 3
    BUILD = 4
    FLASH = 5
    VERIFY = 6


def envelope(command, status, started, *, stage_failed=None, error=None):
    return {
        "schema_version": 1,
        "run_id": new_run_id(),
        "ok": status is Status.OK,
        "status": status.value,
        "command": command,
        "stage_failed": stage_failed,
        "stages": [],
        "artifacts": [],
        "error": error,
        "timing": {"elapsed_ms": round((monotonic() - started) * 1000, 3)},
    }
