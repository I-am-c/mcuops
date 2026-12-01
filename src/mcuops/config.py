"""Workspace preferences and operator-owned hardware write policy."""

import json
import re
from pathlib import Path

SERIAL_USB_FIELDS = ("vid", "pid", "serial_number", "location")
SERIAL_ID_FIELDS = ("port", *SERIAL_USB_FIELDS)
CHALLENGE_PROTOCOL = "ping_nonce_v1"
CHALLENGE_REQUEST = re.compile(rb"PING [0-9a-f]{32}\n")
SERIAL_TX_LIMIT = 4096


class ConfigurationError(ValueError):
    """A JSON configuration exists but cannot be trusted."""


class WriteBlocked(PermissionError):
    code = "hardware_write_denied"


def _object(path: Path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigurationError(f"Cannot load configuration: {path}") from exc
    if not isinstance(value, dict):
        raise ConfigurationError(f"Expected a JSON object: {path}")
    return value


def _nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def load_workspace_config(workspace: Path):
    """Read preferences only. Unknown keys, including grants, are rejected."""
    config = _object(workspace / "mcuops.json")
    fields = {"project", "target", "hardware_target"}
    if config.keys() - fields or not all(map(_nonempty_string, config.values())):
        raise ConfigurationError("mcuops.json accepts only non-empty project, target and hardware_target strings.")
    return config


def load_user_policy(*, policy_path: Path | None = None):
    """Read operator-owned policy, using an override only for local callers such as tests."""
    path = Path.home() / ".mcuops" / "policy.json" if policy_path is None else policy_path
    policy = _object(path)
    allowed = policy.get("hardware_write", [])
    if (
        policy.keys() - {"hardware_write", "openocd_executable", "openocd_targets", "serial_send"}
        or not isinstance(allowed, list)
        or not all(map(_nonempty_string, allowed))
    ):
        raise ConfigurationError("policy.json hardware_write must list explicit target identifiers.")
    if any(any(char in item for char in "*?[]") for item in allowed):
        raise ConfigurationError("policy.json hardware_write uses exact target identifiers. Wildcards (*, ?, [ and ]) are not supported.")
    if "openocd_executable" in policy and not _nonempty_string(policy["openocd_executable"]):
        raise ConfigurationError("policy.json openocd_executable must be an absolute executable path.")
    if not isinstance(policy.get("openocd_targets", {}), dict):
        raise ConfigurationError("policy.json openocd_targets must map exact identifiers to board profiles.")
    grants = policy.get("serial_send", [])
    if not isinstance(grants, list) or not all(_serial_grant(grant) for grant in grants):
        raise ConfigurationError(
            "policy.json serial_send must list exact port, vid, pid, serial_number and location fields; "
            "supply a USB serial number or location, and optionally exact hex or ping_nonce_v1 scope."
        )
    return policy


def _serial_grant(grant):
    return (
        isinstance(grant, dict) and set(SERIAL_ID_FIELDS) <= grant.keys() <= {*SERIAL_ID_FIELDS, "scope"}
        and _nonempty_string(grant["port"])
        and all(type(grant[key]) is int and 0 < grant[key] <= 0xffff for key in ("vid", "pid"))
        and any(grant[key] is not None for key in ("serial_number", "location"))
        and all(value is None or (_nonempty_string(value) and value == value.strip()
                                  and value.isprintable() and not any(char in value for char in "*?[]"))
                for value in (grant["port"], grant["serial_number"], grant["location"]))
        and ("scope" not in grant or _serial_scope(grant["scope"]))
    )


def _serial_scope(scope):
    if not isinstance(scope, dict):
        return False
    if scope == {"protocol": CHALLENGE_PROTOCOL}:
        return True
    data = scope.get("hex")
    return (scope.keys() == {"hex"} and isinstance(data, str) and 0 < len(data) <= SERIAL_TX_LIMIT * 2
            and len(data) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", data) is not None)


def require_hardware_write(target: str, *, policy_path: Path | None = None):
    """Require an exact operator grant. The CLI never derives a policy path from a workspace."""
    policy = load_user_policy(policy_path=policy_path)
    if not _nonempty_string(target) or target not in policy.get("hardware_write", []):
        raise WriteBlocked("Hardware write requires a matching user policy grant.")
    return policy
