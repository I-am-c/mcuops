"""One bounded Build -> Flash -> nonce challenge workflow."""

import math
from pathlib import Path
import secrets
from time import monotonic
from types import SimpleNamespace

from . import flash, keil, openocd, serial_io
from .config import CHALLENGE_PROTOCOL, ConfigurationError, WriteBlocked, load_workspace_config, require_hardware_write
from .keil_project import find_project, read_project, select_target
from .keil_receipt import output_stat
from .result import ExitCode, Status, envelope
from .state import WorkspaceBusy, sha256_file, time_left, workspace_lock, write_json_atomic

MAX_LINE = 96
MIN_CAPTURE = 39  # PONG + space + 32 lowercase hex digits + CRLF.
MAX_CAPTURE = 4096
MAX_WORKFLOW_SECONDS = 900


class Response:
    """Accept only a complete CRLF line, discarding an overlong line through LF."""

    def __init__(self, nonce):
        self.expected = b"PONG " + nonce.encode("ascii") + b"\r"
        self.line = bytearray()
        self.overflow = False
        self.matched = False

    def feed(self, data):
        for byte in data:
            if byte == 10:
                if not self.overflow and self.line == self.expected:
                    self.matched = True
                    return True
                self.line.clear()
                self.overflow = False
            elif not self.overflow:
                if len(self.line) == MAX_LINE:
                    self.line.clear()
                    self.overflow = True
                else:
                    self.line.append(byte)
        return False


class VerifyFailure(Exception):
    def __init__(self, code, status, error):
        self.code, self.status, self.error = code, status, error


def _gate(code, status, error, message):
    raise VerifyFailure(code, status, {"code": error, "message": message})


def _checked_result(code, result):
    if code != ExitCode.SUCCESS or not result.get("ok"):
        raise VerifyFailure(code or ExitCode.INTERNAL,
                            Status(result["status"]) if code else Status.UNVERIFIED,
                            result.get("error") or {"code": "stage_unverified", "message": "Stage did not report success."})


def _failure(exc, name):
    if isinstance(exc, VerifyFailure):
        return exc
    if isinstance(exc, (serial_io.SerialFailure, flash.FlashRefused)):
        return VerifyFailure(exc.exit_code, exc.status, {"code": exc.code, "message": str(exc)})
    if isinstance(exc, WriteBlocked):
        return VerifyFailure(ExitCode.BLOCKED, Status.BLOCKED, {"code": exc.code, "message": str(exc)})
    if isinstance(exc, WorkspaceBusy):
        return VerifyFailure(ExitCode.BLOCKED, Status.BLOCKED, {"code": exc.code, "message": str(exc)})
    if isinstance(exc, TimeoutError):
        return VerifyFailure(ExitCode.VERIFY, Status.TIMEOUT, {"code": "verify_timeout", "message": str(exc)})
    if isinstance(exc, ConfigurationError):
        return VerifyFailure(ExitCode.INVALID_INPUT, Status.FAILED, {"code": "invalid_configuration", "message": str(exc)})
    if isinstance(exc, KeyboardInterrupt):
        return VerifyFailure(ExitCode.VERIFY, Status.UNVERIFIED,
                             {"code": "verify_interrupted", "message": "Verification interrupted."})
    if isinstance(exc, OSError) and name in ("serial_open", "challenge_send", "challenge_receive", "serial_close"):
        stage = {"serial_open": "open", "challenge_send": "write",
                 "challenge_receive": "read", "serial_close": "close"}[name]
        return _failure(serial_io._os_failure(exc, stage), name)
    return VerifyFailure(ExitCode.INTERNAL, Status.FAILED, {"code": "verify_internal_error", "message": str(exc)})


class Run:
    def __init__(self, receipt):
        self.receipt = receipt
        self.current = None
        self.started = None
        self.failed = None

    def stage(self, name):
        self.end(Status.OK)
        self.current = self.receipt["stages"][name]
        self.started = monotonic()
        self.failed = name
        self.current["status"] = "pending"

    def end(self, status):
        if self.current is not None:
            self.current.update(status=status.value, elapsed_ms=round((monotonic() - self.started) * 1000, 3))
            self.current = None


def _workflow(args, workspace, state, deadline, run, capture, receipt_path):
    r = run.receipt
    cfg = load_workspace_config(workspace)
    project = read_project(find_project(workspace, args.project if args.project is not None else cfg.get("project")))
    target = select_target(project, args.target if args.target is not None else cfg.get("target"), workspace)
    board = cfg.get("hardware_target")
    policy = require_hardware_write(board)
    profile = flash.board_profile(policy, board)
    binary = openocd.tool_path(args.openocd or policy.get("openocd_executable"),
                               policy.get("openocd_executable"), workspace)
    flash.project_flash_range(project, target)
    uv4 = keil.find_tool(args.uv4)
    if target.hooks:
        _gate(ExitCode.BLOCKED, Status.BLOCKED, "verify_build_hooks_blocked",
              "Verify requires a Keil Target without external build hooks.")
    ports = serial_io.enumerate_ports()
    device = serial_io.select_port(ports, args.port)
    nonce = secrets.token_hex(16)
    payload = f"PING {nonce}\n".encode("ascii")
    response = Response(nonce)
    serial_info = r["serial"]
    serial_info.update(device=device, baudrate=args.baudrate, **serial_io.LINE_SETTINGS)
    serial_info["send_scope"] = serial_io.require_send(device, ports, payload, challenge_only=True)

    def check_board():
        current = require_hardware_write(board)
        if (load_workspace_config(workspace).get("hardware_target") != board
                or flash.board_profile(current, board) != profile
                or openocd.tool_path(str(binary), current.get("openocd_executable"), workspace) != binary):
            raise WriteBlocked("The board or tool authorization changed during verification.")

    def before_write():
        check_board()
        try:
            serial_io.recheck_send(device, payload, challenge_only=True)
        except serial_io.SerialFailure as exc:
            raise flash.FlashRefused("prepare", exc.code, str(exc),
                                     status=exc.status, exit_code=exc.exit_code) from exc

    pinned = dict(workspace=str(workspace), project=str(project.path), target=target.name)
    run.stage("build")
    build_args = SimpleNamespace(**pinned, uv4=str(uv4), rebuild=True, list_targets=False,
                                 timeout=args.timeout, allow_hooks=None,
                                 warnings_as_errors=args.warnings_as_errors)
    code, result = keil.build_command(build_args, monotonic(), locked_state=state, deadline=deadline)
    b = result.get("build", {})
    firmware = b.get("firmware")
    r["build"] = {"receipt": result.get("receipt"), "build_id": b.get("build_id") or result.get("run_id"),
                  "firmware_sha256": firmware.get("sha256") if firmware else None,
                  "stage_failed": result.get("stage_failed")}
    _checked_result(code, result)
    if not (b.get("mode") == "rebuild" and b.get("evidence_version") == 2 and b.get("firmware_available")
            and firmware and firmware.get("sha256") and b.get("build_id") == result.get("run_id")
            and result.get("receipt")):
        _gate(ExitCode.BUILD, Status.UNVERIFIED, "verify_firmware_untrusted", "A new trusted HEX build is required.")
    digest = sha256_file(Path(result["receipt"]))
    r["build"]["receipt_sha256"] = digest
    expected = (b["build_id"], firmware["sha256"], digest)

    run.stage("serial_open")
    check_board()
    serial_io.recheck_send(device, payload, challenge_only=True)
    time_left(deadline, args.timeout)
    serial_info["control_line_side_effects_possible"] = True
    serial_info["control_lines"] = {"dtr": False, "rts": False, "applied": "requested_before_open"}
    with serial_io.open_serial(device["port"], args.baudrate) as link:
        run.stage("flash")
        flash_args = SimpleNamespace(**pinned, openocd=str(binary), timeout=60,
                                     probe=False, probe_serial=None)
        # Until the child receipt arrives, interruption cannot exclude a partial write.
        r.update(hardware_may_be_partial=True, hardware_state="unknown_or_partial")
        write_json_atomic(receipt_path, r)
        code, result = flash.flash_command(flash_args, monotonic(), locked_state=state, deadline=deadline,
                                           expected_build=expected, before_write=before_write)
        f = result.get("flash", {})
        r["flash"] = {"receipt": result.get("receipt"), "run_id": f.get("flash_run_id") or result.get("run_id"),
                      "stage_failed": f.get("stage_failed") or result.get("stage_failed"),
                      "phases": f.get("phases"), "verification": f.get("verification")}
        r["hardware_may_be_partial"] = f.get("hardware_may_be_partial", True)
        if not f and code != ExitCode.INTERNAL:
            r["hardware_may_be_partial"] = False
        if not r["hardware_may_be_partial"]:
            r["hardware_state"] = ("write_not_started" if (f.get("phases") or {}).get("write", "skipped")
                                   == "skipped" else "flash_state_unconfirmed")
        _checked_result(code, result)
        evidence = f.get("verification") or {}
        if not (result.get("receipt") and (f.get("build_id"), f.get("firmware_sha256"),
                f.get("build_receipt_sha256")) == expected and f.get("hardware_may_be_partial") is False
                and all((f.get("phases") or {}).get(phase) == "ok" for phase in ("probe", "write", "verify", "reset"))
                and evidence.get("status") == "ok" and evidence.get("matched") is True
                and evidence.get("expected_bytes", 0) > 0
                and evidence.get("expected_bytes") == evidence.get("compared_bytes")):
            _gate(ExitCode.FLASH, Status.UNVERIFIED, "verify_flash_unproven", "Bound flash, full readback and reset are required.")

        r["hardware_state"] = "firmware_verified_and_running_at_reset"
        run.stage("challenge_send")
        r["assertion"]["challenge"] = nonce
        check_board()
        serial_info["send_scope"] = serial_io.recheck_send(device, payload, challenge_only=True)
        time_left(deadline, args.timeout)
        serial_info.update(send_attempted=True, sent_bytes=None)
        written = serial_io.write_payload(link, payload, deadline)
        serial_info["sent_bytes"] = written
        if written != len(payload):
            _gate(ExitCode.VERIFY, Status.FAILED, "serial_short_write", "The full challenge was not written.")
        serial_info["send_completed"] = True

        run.stage("challenge_receive")
        read_deadline = min(deadline, monotonic() + args.response_timeout)
        reason = serial_io.collect(link, deadline=read_deadline, max_bytes=args.max_bytes,
                                   capture=capture, stop=response.feed)
        serial_info["completion_reason"] = reason
        if not response.matched:
            live = serial_io.enumerate_ports()
            if not any(item["port"] == device["port"] for item in live):
                raise serial_io.SerialFailure("serial_disconnected", "The verification port disappeared during capture.")
            status = Status.TIMEOUT if reason != "byte_limit" else Status.UNVERIFIED
            _gate(ExitCode.VERIFY, status, "challenge_no_data" if not capture else "challenge_response_unverified",
                  "No complete response matched this run's challenge.")
        r["assertion"].update(response=f"PONG {nonce}\r\n", matched=True, freshness="nonce_matched")
        run.stage("serial_close")


def verify_command(args, started):
    result = envelope("verify", Status.OK, started)
    r = {
        "schema_version": 1, "verify_id": result["run_id"], "status": "pending", "stages": {
            name: {"status": "skipped", "elapsed_ms": None} for name in
            ("preflight", "build", "serial_open", "flash", "challenge_send", "challenge_receive", "serial_close", "evidence")
        },
        "build": None, "flash": None,
        "serial": {"device": None, "send_scope": None, "send_attempted": False, "send_completed": False, "sent_bytes": 0,
                   "received_bytes": 0, "raw": None, "control_line_side_effects_possible": False},
        "assertion": {"protocol": CHALLENGE_PROTOCOL, "challenge": None, "response": None,
                      "matched": False, "freshness": "unverified"},
        "function_verified": False, "hardware_may_be_partial": False, "hardware_state": "write_not_started",
        "error": None, "stage_failed": None,
    }
    capture = bytearray()
    run = Run(r)
    run.stage("preflight")
    failure = None
    path = None
    try:
        if not (math.isfinite(args.timeout) and 0 < args.timeout <= MAX_WORKFLOW_SECONDS
                and math.isfinite(args.response_timeout) and 0 < args.response_timeout <= args.timeout
                and MIN_CAPTURE <= args.max_bytes <= MAX_CAPTURE and 0 < args.baudrate <= 0x7fffffff):
            raise ConfigurationError("Invalid verify timeout, response timeout, baud rate, or receive byte limit.")
        workspace = Path(args.workspace).resolve()
        state_path = workspace / ".mcuops"
        if not workspace.is_dir() or state_path.resolve() != state_path:
            raise ConfigurationError("Verify requires an existing workspace with canonical state.")
        output_stat(state_path / "workspace.lock")
        deadline = started + args.timeout
        with workspace_lock(workspace, timeout=time_left(deadline, keil.LOCK_TIMEOUT)) as state:
            directory = state / "verify-runs" / result["run_id"]
            if directory.resolve() != directory:
                raise ConfigurationError("Verify evidence directory must not be redirected.")
            directory.mkdir(parents=True)
            path = directory / "verify-receipt.json"
            write_json_atomic(path, r)
            try:
                _workflow(args, workspace, state, deadline, run, capture, path)
            except (Exception, KeyboardInterrupt) as exc:
                failure = _failure(exc, run.failed)
                run.end(failure.status)
            failed_stage = run.failed if failure else None
            if not failure:
                run.stage("evidence")
            r["serial"]["received_bytes"] = len(capture)
            if capture:
                try:
                    raw = serial_io.save_capture(directory, capture)
                    r["serial"]["raw"] = raw
                    result["artifacts"].append({"type": "serial_rx", **raw})
                except OSError as exc:
                    r["evidence_error"] = str(exc)
                    r["stages"]["evidence"]["status"] = "failed"
                    if failure is None:
                        failed_stage = "evidence"
                        failure = VerifyFailure(ExitCode.INTERNAL, Status.FAILED,
                                                {"code": "verify_evidence_failed", "message": str(exc)})
            run.end(failure.status if failure else Status.OK)
            _finish(r, result, started, failure, failed_stage)
            try:
                write_json_atomic(path, r)
            except OSError as exc:
                r["stages"]["evidence"]["status"] = "failed"
                failure = VerifyFailure(ExitCode.INTERNAL, Status.FAILED,
                                        {"code": "verify_receipt_write_failed", "message": str(exc),
                                         "operation_error": r["error"]})
                _finish(r, result, started, failure, "evidence")
    except (Exception, KeyboardInterrupt) as exc:
        failure = _failure(exc, run.failed)
        run.end(failure.status)
        _finish(r, result, started, failure, run.failed)
    if path is not None and path.is_file():
        result["receipt"] = str(path)
    result["verify"] = r
    if failure is None:
        result["message"] = "Fresh nonce response matched after trusted build, flash readback, and reset."
    return failure.code if failure else ExitCode.SUCCESS, result


def _finish(receipt, result, started, failure, stage):
    status = failure.status.value if failure else "ok"
    error = failure.error if failure else None
    receipt.update(status=status, error=error, stage_failed=stage, function_verified=failure is None,
                   elapsed_ms=round((monotonic() - started) * 1000, 3))
    result.update(ok=failure is None, status=status, error=error, stage_failed=stage,
                  stages=[{"name": name, **info} for name, info in receipt["stages"].items()],
                  timing={"elapsed_ms": receipt["elapsed_ms"]})
