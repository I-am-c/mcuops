"""Bounded UART sessions backed by pySerial."""

from contextlib import contextmanager
import errno
from hashlib import sha256
import math
import os
from pathlib import Path
import re
from time import monotonic

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = list_ports = None

from .config import (CHALLENGE_PROTOCOL, CHALLENGE_REQUEST, ConfigurationError,
                     SERIAL_ID_FIELDS, SERIAL_TX_LIMIT, SERIAL_USB_FIELDS, load_user_policy)
from .result import ExitCode, Status, envelope

DEFAULT_TIMEOUT = 2.0
MAX_TIMEOUT = 300
DEFAULT_RX = 4096
MAX_RX = 1024 * 1024
MAX_TX = SERIAL_TX_LIMIT
READ_SLICE = 0.1
READ_CHUNK = 4096
LINE_SETTINGS = {"bytesize": 8, "parity": "N", "stopbits": 1,
                 "xonxoff": False, "rtscts": False, "dsrdtr": False}


class SerialFailure(Exception):
    def __init__(self, code, message, *, status=Status.FAILED, exit_code=ExitCode.VERIFY):
        super().__init__(message)
        self.code, self.status, self.exit_code = code, status, exit_code


def add_serial_arguments(parser):
    parser.add_argument("--list", action="store_true", help="enumerate ports without opening them")
    parser.add_argument("--port", help="explicit port from --list")
    parser.add_argument("--baudrate", type=int, help="explicit baud rate (8N1, no flow control)")
    parser.add_argument("--timeout", type=float, help=f"I/O budget in seconds (default: {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--max-bytes", type=int, help=f"maximum RX bytes (default: {DEFAULT_RX})")
    parser.add_argument("--send-hex", help=f"send up to {MAX_TX} bytes once, with an exact user policy grant")
    parser.add_argument("--encoding", help="optionally decode RX with a named text encoding")
    parser.add_argument("--workspace", help="workspace for raw RX artifacts (default: current directory)")


def enumerate_ports():
    """Enumerate backend-reported metadata without opening any port."""
    if list_ports is None:
        raise SerialFailure("pyserial_missing", "pySerial is required for serial I/O.")
    ports = []
    for info in list_ports.comports():
        if not info.device:
            continue
        ports.append({"port": info.device, "vid": info.vid, "pid": info.pid, "hwid": info.hwid,
                      **{key: getattr(info, key, None) or None for key in (
                          "serial_number", "location", "description", "product", "manufacturer", "interface",
                      )}})
    return sorted(ports, key=lambda item: item["port"])


def _port_key(port):
    return port.upper() if os.name == "nt" else port


def select_port(ports, requested):
    if not ports:
        raise SerialFailure("no_serial_devices", "No serial devices were enumerated.")
    if not requested:
        code = "serial_port_ambiguous" if len(ports) > 1 else "serial_port_required"
        raise SerialFailure(code, "Select an explicit port from serial --list.",
                            exit_code=ExitCode.INVALID_INPUT)
    selected = [device for device in ports if _port_key(device["port"]) == _port_key(requested)]
    if len(selected) != 1:
        code = "serial_port_ambiguous" if selected else "serial_port_not_found"
        raise SerialFailure(code, "The requested port does not uniquely match the current inventory.")
    return selected[0]


def require_send(device, ports, payload, *, challenge_only=False, policy=None):
    identity = {key: device[key] for key in SERIAL_ID_FIELDS}
    candidates = [item for item in ports if all(item[key] == identity[key] for key in SERIAL_USB_FIELDS)]
    grants = (load_user_policy() if policy is None else policy).get("serial_send", [])
    matching = [grant for grant in grants if all(grant[k] == identity[k] for k in SERIAL_ID_FIELDS)]
    # A scoped entry for this identity also disables a coexisting legacy grant.
    scopes = [grant["scope"] for grant in matching if "scope" in grant]
    if len(candidates) == 1:
        if {"protocol": CHALLENGE_PROTOCOL} in scopes and CHALLENGE_REQUEST.fullmatch(payload):
            return {"protocol": CHALLENGE_PROTOCOL}
        if not challenge_only:
            for scope in scopes:
                if "hex" in scope and bytes.fromhex(scope["hex"]) == payload:
                    return scope
            if matching and not scopes and 0 < len(payload) <= MAX_TX:
                return {"legacy_device": True}
    raise SerialFailure("serial_send_denied", "Serial send requires a unique device and a matching user policy scope.",
                        status=Status.BLOCKED, exit_code=ExitCode.BLOCKED)


def recheck_send(device, payload, *, challenge_only=False):
    live = enumerate_ports()
    try:
        current = select_port(live, device["port"])
    except SerialFailure as exc:
        raise SerialFailure("serial_device_changed", "The selected serial device disappeared or became ambiguous.") from exc
    if any(current[key] != device[key] for key in SERIAL_ID_FIELDS):
        raise SerialFailure("serial_device_changed", "The selected serial device changed before send.")
    return require_send(current, live, payload, challenge_only=challenge_only)


def write_payload(link, payload, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise SerialFailure("serial_write_timeout", "The I/O deadline elapsed before writing.", status=Status.TIMEOUT)
    link.write_timeout = remaining
    return link.write(payload)


@contextmanager
def open_serial(port, baudrate):
    """Open 8N1, requesting deasserted DTR/RTS; yield the open pySerial handle."""
    if serial is None:
        raise SerialFailure("pyserial_missing", "pySerial is required for serial I/O.")
    link = serial.Serial(port=None, baudrate=baudrate, timeout=READ_SLICE, write_timeout=READ_SLICE,
                         exclusive=True if os.name == "posix" else None, **LINE_SETTINGS)
    failed = False
    try:
        link.dtr = link.rts = False
        link.port = port
        link.open()
        yield link
    except BaseException:
        failed = True
        raise
    finally:
        # Preserve any primary open or I/O error if cleanup also fails.
        try:
            link.close()
        except OSError:
            if not failed:
                raise


def collect(link, *, deadline, max_bytes, capture, stop=None):
    """Append up to max_bytes to capture (initially empty), preserving bytes on error."""
    if not math.isfinite(deadline) or not 0 <= len(capture) <= max_bytes <= MAX_RX or max_bytes == 0:
        raise ValueError("Invalid serial collection bounds.")
    while len(capture) < max_bytes:
        if deadline - monotonic() <= 0:
            break
        size = min(max(1, link.in_waiting), max_bytes - len(capture), READ_CHUNK)
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        link.timeout = min(READ_SLICE, remaining)
        payload = link.read(size)
        if len(payload) > size:
            raise serial.SerialException("Serial backend returned more bytes than requested.")
        capture.extend(payload)
        if stop is not None and monotonic() < deadline and stop(payload):
            return "matched_response"
    if len(capture) == max_bytes:
        return "byte_limit"
    return "deadline_with_data" if capture else "no_data_timeout"


def _parameters(args):
    if args.list:
        if any(value is not None for value in (args.port, args.baudrate, args.timeout, args.max_bytes,
                                               args.send_hex, args.encoding, args.workspace)):
            raise ConfigurationError("--list cannot be combined with serial session options.")
        return None, None, b""
    if args.baudrate is not None and not 1 <= args.baudrate <= 0x7fffffff:
        raise ConfigurationError("--baudrate must be positive and fit a signed 32-bit integer.")
    timeout = DEFAULT_TIMEOUT if args.timeout is None else args.timeout
    maximum = DEFAULT_RX if args.max_bytes is None else args.max_bytes
    if not math.isfinite(timeout) or not 0 < timeout <= MAX_TIMEOUT or not 1 <= maximum <= MAX_RX:
        raise ConfigurationError(f"--timeout must be >0 and <= {MAX_TIMEOUT}; --max-bytes must be 1..{MAX_RX}.")
    if args.encoding is not None:
        try:
            b"x".decode(args.encoding, errors="replace")
        except (LookupError, ValueError) as exc:
            raise ConfigurationError("--encoding must name a supported text encoding.") from exc
    send = b""
    if args.send_hex is not None:
        try:
            if len(args.send_hex) > MAX_TX * 3 or not (send := bytes.fromhex(args.send_hex)) or len(send) > MAX_TX:
                raise ValueError
        except ValueError:
            raise ConfigurationError(f"--send-hex must contain 1..{MAX_TX} hexadecimal bytes.") from None
    return timeout, maximum, send


def _run_dir(workspace, run_id):
    workspace = Path(workspace or ".").resolve()
    if not workspace.is_dir():
        raise ConfigurationError("Serial capture requires an existing workspace.")
    directory = workspace / ".mcuops" / "serial-runs" / run_id
    if directory.resolve() != directory:
        raise ConfigurationError("Serial evidence directories must not be redirected.")
    directory.mkdir(parents=True)
    return directory


def save_capture(directory, capture):
    path = directory / "rx.bin"
    if path.resolve() != path:
        raise OSError("Serial evidence path is redirected.")
    with path.open("xb") as output:
        if output.write(capture) != len(capture):
            raise OSError("Short write while saving serial evidence.")
    return {"path": str(path), "size": len(capture), "sha256": sha256(capture).hexdigest()}


def _os_failure(exc, stage):
    number = getattr(exc, "winerror", None)
    if number is None and os.name == "nt" and serial is not None and isinstance(exc, serial.SerialException):
        # pySerial 3.5 embeds repr(ctypes.WinError()) in SerialException without chaining it.
        match = re.search(r", None, (\d+)\)\)?$", str(exc))
        number = int(match[1]) if match else None
    posix = exc.errno
    if serial is not None and isinstance(exc, serial.SerialTimeoutException):
        return SerialFailure("serial_write_timeout", "Serial write timed out; transmitted count is unknown.",
                             status=Status.TIMEOUT)
    if number in (32, 33) or posix in (errno.EBUSY, errno.EAGAIN):
        return SerialFailure("serial_port_busy", "The operating system reported a busy serial port.")
    if number == 5 and stage == "open":
        return SerialFailure("serial_access_denied_or_busy", "Windows denied access; the port may be busy or restricted.")
    if number == 5 or posix in (errno.EACCES, errno.EPERM):
        return SerialFailure("serial_permission_denied", "Permission to access the serial port was denied.")
    if number in (2, 3, 6, 1167, 1617) or posix in (errno.ENOENT, errno.ENXIO, errno.ENODEV, errno.EBADF):
        return SerialFailure("serial_disconnected", "The serial device is no longer available.")
    return SerialFailure(f"serial_{stage}_failed", f"Serial {stage} failed: {exc}")


def _decode(capture, encoding):
    if encoding is None or not capture:
        return {"encoding": encoding, "status": "skipped", "text": None}
    try:
        return {"encoding": encoding, "status": "ok", "text": capture.decode(encoding)}
    except UnicodeError:
        return {"encoding": encoding, "status": "invalid_data", "text": None}


def serial_command(args, started):
    result = envelope("serial", Status.OK, started)
    operation = "list" if args.list else "send_read" if args.send_hex is not None else "read"
    details = {
        "operation": operation, "device": None, "ports": [], "settings": None, "raw": None,
        "decode": {"encoding": args.encoding, "status": "skipped", "text": None},
        "completion_reason": None, "elapsed_ms": 0, "function_verified": False,
        "receive_freshness": "unknown" if not args.list else None,
        "send_authorized": False, "send_attempted": False, "send_completed": False, "sent_bytes": 0,
        "received_bytes": 0, "opened": False, "open_attempted": False,
        "control_lines": None, "control_line_side_effects_possible": False,
    }
    result["serial"] = details
    stages = result["stages"]
    stage = "prepare"
    capture = bytearray()
    directory = None
    failure = None
    try:
        timeout, maximum, outgoing = _parameters(args)
        stage = "enumerate"
        ports = enumerate_ports()
        details["ports"] = ports
        stages.append({"name": stage, "status": "ok"})
        if args.list:
            details["completion_reason"] = "enumerated" if ports else "no_devices"
        else:
            stage = "select"
            device = select_port(ports, args.port)
            details["device"] = device
            if args.baudrate is None:
                raise ConfigurationError("Select an explicit --baudrate for a serial session.")
            details["settings"] = {"baudrate": args.baudrate, **LINE_SETTINGS,
                                   "timeout_seconds": timeout, "max_bytes": maximum}
            stages.append({"name": stage, "status": "ok"})
            if outgoing:
                stage = "authorize"
                details["send_scope"] = require_send(device, ports, outgoing)
                details["send_authorized"] = True
                stages.append({"name": stage, "status": "ok"})
            stage = "evidence"
            directory = _run_dir(args.workspace, result["run_id"])
            stage = "open"
            details["control_lines"] = {"dtr": False, "rts": False, "applied": "requested_before_open"}
            details["open_attempted"] = details["control_line_side_effects_possible"] = True
            deadline = monotonic() + timeout
            with open_serial(device["port"], args.baudrate) as link:
                details["opened"] = True
                stages.append({"name": stage, "status": "ok"})
                if outgoing:
                    stage = "send"
                    details["send_authorized"] = False
                    details["send_scope"] = recheck_send(device, outgoing)
                    details["send_authorized"] = True
                    if deadline <= monotonic():
                        raise SerialFailure("serial_write_timeout", "The I/O deadline elapsed before writing.", status=Status.TIMEOUT)
                    details["send_attempted"] = True
                    details["sent_bytes"] = None
                    written = write_payload(link, outgoing, deadline)
                    details["sent_bytes"] = written
                    if written != len(outgoing):
                        raise SerialFailure("serial_short_write", "Serial backend accepted only part of the requested data.")
                    details["send_completed"] = True
                    stages.append({"name": stage, "status": "ok"})
                stage = "read"
                reason = collect(link, deadline=deadline, max_bytes=maximum, capture=capture)
                if reason != "byte_limit" and not any(
                        item["port"] == device["port"] for item in enumerate_ports()):
                    raise SerialFailure("serial_disconnected", "The selected serial device disappeared during collection.")
                details["completion_reason"] = reason
                if reason == "no_data_timeout":
                    raise SerialFailure(reason, "No data arrived before the serial I/O deadline.", status=Status.TIMEOUT)
                stages.append({"name": stage, "status": "ok"})
                stage = "close"
            stages.append({"name": stage, "status": "ok"})
    except ConfigurationError as exc:
        failure = SerialFailure("invalid_configuration", str(exc), exit_code=ExitCode.INVALID_INPUT)
    except SerialFailure as exc:
        failure = exc
    except OSError as exc:
        failure = (SerialFailure("serial_evidence_failed", f"Cannot prepare serial evidence: {exc}",
                                 exit_code=ExitCode.INTERNAL) if stage == "evidence" else _os_failure(exc, stage))
    except (OverflowError, ValueError) as exc:
        failure = SerialFailure("serial_parameters_rejected", str(exc), exit_code=ExitCode.INVALID_INPUT)
    except KeyboardInterrupt:
        failure = SerialFailure("serial_interrupted", "Serial operation interrupted.", status=Status.UNVERIFIED)

    details["received_bytes"] = len(capture)
    details["decode"] = _decode(capture, args.encoding)
    if capture:
        try:
            raw = save_capture(directory, capture)
            details["raw"] = raw
            result["artifacts"].append({"type": "serial_rx", **raw})
        except OSError as exc:
            stages.append({"name": "evidence", "status": "failed"})
            details["evidence_error"] = {"code": "serial_evidence_failed", "message": str(exc)}
            if failure is None:
                failure = SerialFailure("serial_evidence_failed", f"Cannot save serial evidence: {exc}",
                                        exit_code=ExitCode.INTERNAL)
                stage = "evidence"
    elapsed = round((monotonic() - started) * 1000, 3)
    details["elapsed_ms"] = result["timing"]["elapsed_ms"] = elapsed
    if failure is not None:
        details["completion_reason"] = failure.code
        failed_stage = {"name": stage, "status": failure.status.value}
        if failed_stage not in stages:
            stages.append(failed_stage)
        result.update(ok=False, status=failure.status.value, stage_failed=stage,
                      error={"code": failure.code, "message": str(failure)})
        return failure.exit_code, result
    if args.list:
        result["message"] = "\n".join(
            f"{ascii(device['port'])[1:-1]}: {ascii(device['description'])}" for device in details["ports"]
        ) or "No serial devices found."
    else:
        result["message"] = (
            f"{ascii(details['device']['port'])[1:-1]}: sent {details['sent_bytes']}, "
            f"received {len(capture)} bytes ({details['completion_reason']})."
        )
    return ExitCode.SUCCESS, result
