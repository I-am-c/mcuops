"""Validate a Build Receipt V2, authorize a board and record an OpenOCD run."""

from contextlib import nullcontext
from hashlib import sha256
import math
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import monotonic

from . import openocd, windows_usb
from .config import (ConfigurationError, WriteBlocked, load_user_policy, load_workspace_config,
                     require_hardware_write)
from .keil import LOCK_TIMEOUT, timestamp
from .keil_project import find_project, read_project, select_target
from .keil_receipt import (
    HEX_LIMIT, INDEX_NAME, file_fingerprint, hex_data_segments, index_key, load_index, output_stat, previous_receipt,
)
from .process import run_process
from .result import ExitCode, Status, envelope
from .state import WorkspaceBusy, sha256_file, time_left, workspace_lock, write_json_atomic


class FlashRefused(Exception):
    def __init__(self, stage, code, message, *, status=Status.BLOCKED, exit_code=ExitCode.BLOCKED):
        super().__init__(message)
        self.stage, self.code, self.status, self.exit_code = stage, code, status, exit_code


def reject_receipt(message):
    raise FlashRefused("receipt", "build_receipt_untrusted", message)


def load_firmware(state, project, target, receipt):
    try:
        output_stat(state / INDEX_NAME)
        entry = load_index(state).get(index_key(project.path, target.name))
    except (OSError, ValueError) as exc:
        reject_receipt(f"Cannot safely read the latest build index: {exc}")
    prior = previous_receipt(state, entry)
    firmware = prior.get("firmware")
    path = target.outputs.get("hex")
    if (prior.get("project") != str(project.path) or prior.get("target") != target.name
            or prior.get("project_sha256") != project.digest or prior.get("status") != "ok"
            or prior.get("build_status") != "ok" or prior.get("artifacts_verified") is not True
            or prior.get("artifact_verification") != "verified_firmware" or prior.get("firmware_available") is not True
            or not isinstance(firmware, dict) or firmware.get("type") != "hex"
            or path is None or firmware.get("path") != str(path) or firmware not in prior["artifacts"]):
        reject_receipt("A matching latest trusted Build Receipt V2 with verified HEX is required.")
    folder = project.targets[target.name].findtext("./TargetOption/TargetCommonOption/OutputDirectory", "").strip()
    declared = Path(os.path.abspath(project.path.parent / folder.replace("\\", "/"))) / path.name
    if declared != path or declared.resolve() != declared:
        reject_receipt("A redirected HEX output cannot be flashed.")
    receipt.update(build_id=prior["build_id"], build_receipt_sha256=entry["receipt_sha256"])
    try:
        fingerprint = file_fingerprint(path)
        if fingerprint is None or any(firmware.get(key) != value for key, value in fingerprint.items()):
            reject_receipt("The current HEX fingerprint differs from the build receipt.")
        if not 0 < fingerprint["size"] <= HEX_LIMIT:
            reject_receipt("The HEX file exceeds the validation limit.")
        with path.open("rb") as source:
            data = source.read(HEX_LIMIT + 1)
        if sha256(data).hexdigest() != fingerprint["sha256"] or file_fingerprint(path) != fingerprint:
            reject_receipt("The HEX changed while it was being read.")
    except OSError as exc:
        reject_receipt(f"Cannot safely read the verified HEX: {exc}")
    segments = hex_data_segments(data, openocd=True)
    if segments is None:
        reject_receipt("The HEX is invalid or outside the supported OpenOCD Intel HEX subset.")
    receipt["firmware_sha256"] = fingerprint["sha256"]
    return data, segments


def project_flash_range(project, target):
    node = project.targets[target.name]
    common = node.find("./TargetOption/TargetCommonOption")
    device = common.findtext("Device", "").strip()
    if (target.compiler not in ("armcc5", "armclang")
            or not re.fullmatch(r"STM32F103[A-Z][8B](?:[A-Z][0-9])?", device, re.I)):
        raise FlashRefused("address", "unsupported_device", "The Keil Target must declare a medium-density STM32F103.")
    values = re.findall(r"\bIROM\s*\(\s*(0x[0-9a-f]+|\d+)\s*,\s*(0x[0-9a-f]+|\d+)\s*\)",
                        common.findtext("Cpu", ""), re.I)
    if len(values) != 1:
        raise ConfigurationError("The selected Keil Target must declare a unique Cpu IROM range.")
    start, size = (int(value, 16 if value.lower().startswith("0x") else 10) for value in values[0])
    first, end = start, start + size
    arm = node.find("./TargetOption/TargetArmAds/ArmAdsMisc")
    if arm is not None:
        for name in ("IROM", "OCR_RVCT4"):
            region = arm.find(f"./OnChipMemories/{name}")
            if region is not None:
                try:
                    base = int(region.findtext("StartAddress", ""), 0)
                    length = int(region.findtext("Size", ""), 0)
                except ValueError as exc:
                    raise ConfigurationError(f"Invalid Keil {name} address range.") from exc
                if base or length:
                    first, end = max(first, base), min(end, base + length)
    if not openocd.FLASH_BASE <= first < end <= openocd.FLASH_LIMIT:
        raise ConfigurationError("The Keil IROM ranges must overlap within supported main Flash.")
    return device, first, end


def board_profile(policy, name):
    profile = policy.get("openocd_targets", {}).get(name)
    if profile is None:
        raise WriteBlocked("The authorized identifier needs an OpenOCD board profile in user policy.")
    if (not isinstance(profile, dict) or profile.keys() != {
            "probe_serial", "probe_usb_instance", "chip_uid", "flash_start", "flash_end"}
            or not isinstance(profile["probe_serial"], str) or not openocd.SERIAL.fullmatch(profile["probe_serial"])
            or not isinstance(profile["probe_usb_instance"], str)
            or not windows_usb.USB_PARENT.fullmatch(profile["probe_usb_instance"])
            or not isinstance(profile["chip_uid"], str) or not openocd.UID.fullmatch(profile["chip_uid"])
            or profile["chip_uid"].lower() in ("0" * 24, "f" * 24)
            or type(profile["flash_start"]) is not int or type(profile["flash_end"]) is not int
            or not openocd.FLASH_BASE <= profile["flash_start"] < profile["flash_end"] <= openocd.FLASH_LIMIT):
        raise ConfigurationError("Invalid OpenOCD board profile. Supply exact probe_serial, probe_usb_instance, chip_uid, flash_start and exclusive flash_end.")
    return profile


def address_plan(project, target, profile, segments, receipt, *, readback_only=False):
    device, start, end = project_flash_range(project, target)
    low = segments[0][0]
    high = max(addr + len(data) for addr, data in segments)
    base, page = openocd.FLASH_BASE, openocd.PAGE_SIZE
    first, last = (low - base) // page, (high - 1 - base) // page
    erase_start, erase_end = base + first * page, base + (last + 1) * page
    approved_start, approved_end = profile["flash_start"], profile["flash_end"]
    receipt["addresses"] = {
        "project_device": device, "project": [start, end], "policy": [approved_start, approved_end],
        "data": [low, high], "data_bytes": sum(len(data) for _, data in segments),
        "erase": None if readback_only else [erase_start, erase_end],
        "pages": None if readback_only else [first, last], "static_check": False,
        "physical_check": False,
    }
    check_start, check_end = (low, high) if readback_only else (erase_start, erase_end)
    if not max(start, approved_start) <= check_start < check_end <= min(end, approved_end):
        operation = "Data readback" if readback_only else "Data or sector erase"
        raise FlashRefused("address", "flash_range_denied",
                           f"{operation} falls outside the project and authorized main Flash ranges.")
    receipt["addresses"]["static_check"] = True
    return first, last


def capture(run_dir, receipt, name, result):
    record = {"status": result.status, "returncode": result.returncode, "error": result.error,
              "cleanup_error": result.cleanup_error, "truncated": result.stdout_truncated or result.stderr_truncated}
    receipt["logs"][name] = record
    for stream in ("stdout", "stderr"):
        data = getattr(result, stream + "_bytes") or getattr(result, stream).encode("utf-8")
        path = run_dir / f"{name}.{stream}.log"
        path.write_bytes(data)
        record[stream] = {"path": str(path), "sha256": sha256(data).hexdigest()}


def inspect_readback(outputs, primary, chunks, evidence, *, readback_only):
    """Accept only an ordered, exact prefix of the session's planned comparisons."""
    start_marker = "MCUOPS TARGET_OK" if readback_only else "MCUOPS WRITE_OK"
    end_markers = ("MCUOPS VERIFY_OK", "MCUOPS FAILED verify", "MCUOPS FAILED native_verify")
    prefix = ("MCUOPS NATIVE", "MCUOPS READBACK")
    log = outputs[primary].split("\n")
    positions = [i for i, line in enumerate(log) if line == start_marker]
    ends = [i for i, line in enumerate(log) if line in end_markers]
    frames = [(i, line) for i, line in enumerate(log) if line.startswith(prefix)]
    if (len(positions) != 1 or len(ends) > 1
            or any(line.startswith(prefix) for line in outputs[1 - primary].split("\n"))):
        return False
    start, end = positions[0], ends[0] if ends else len(log)
    if start >= end or any(not start < index < end for index, _ in frames):
        return False

    lines = [line for _, line in frames]
    native_failure = bool(ends and log[end] == "MCUOPS FAILED native_verify")
    if not readback_only and lines:
        native = re.fullmatch(r"MCUOPS NATIVE (ok|failed) ((?:[^\\]|\\[\\rn])*)", lines[0])
        if not native or (native[1] == "failed") != native_failure:
            return False
        escapes = {"r": "\r", "n": "\n", "\\": "\\"}
        evidence["native_verify"] = {
            "status": native[1],
            "result": re.sub(r"\\(.)", lambda match: escapes[match[1]], native[2]),
        }
        lines = lines[1:]
        if native_failure:
            return False
    elif not readback_only:
        return False

    expected = [f"MCUOPS READBACK {address:08x} {len(data)}" for address, data in chunks]
    if lines != expected[:len(lines)]:
        return False
    for line in lines:
        _, _, hex_address, decimal_count = line.split()
        address, count = int(hex_address, 16), int(decimal_count)
        end_address = address + count
        ranges = evidence["verified_ranges"]
        if ranges and ranges[-1][1] == address:
            ranges[-1][1] = end_address
        else:
            ranges.append([address, end_address])
        evidence["compared_bytes"] += count
    return bool(ends and log[end] == "MCUOPS VERIFY_OK" and len(lines) == len(expected)
                and evidence["compared_bytes"] == evidence["expected_bytes"])


def inspect_session(result, receipt, probe_only, *, chunks=(), readback_only=False):
    outputs = ["\n".join(stream.splitlines()) for stream in (result.stdout, result.stderr)]
    text = "\n".join(outputs)
    matches = re.findall(r"(?m)^MCUOPS TARGET ([\da-f]{8}) ([\da-f]{8}) (\d+) ([\da-f]{24})\s*$", text)
    if len(matches) == 1:
        chip, core, kib, uid = matches[0]
        chip, core, kib = int(chip, 16), int(core, 16), int(kib)
        receipt["chip"] = {"idcode": f"0x{chip:08x}", "device_id": f"0x{chip & 0xfff:03x}",
                           "cpuid": f"0x{core:08x}", "core": "Cortex-M3" if core & 0xff00fff0 == 0x4100c230 else None,
                           "uid": uid, "flash_kib": kib,
                           "main_flash": [openocd.FLASH_BASE, openocd.FLASH_BASE + kib * 1024]}
    probe = receipt["probe"]
    found = re.findall(r"(?m)^(?:Info[ \t]*:[ \t]*)?CMSIS-DAP: Serial#(.*)$", text)
    reported = found[0][3:] if len(found) == 1 and found[0].startswith(" = ") else None
    report_status = (
        "ambiguous" if len(found) > 1 else "missing" if not found else
        "matched" if reported == probe["usb_serial"] else "mismatch"
    )
    probe.update(reported_serial=reported, protocol_serial_status=report_status)
    identity_markers = re.findall(r"(?m)^MCUOPS ADAPTER_IDENTITY (matched|missing)$", text)
    connected = (re.findall(r"(?m)^MCUOPS USB_SELECTION (\S+)$", text) == ["connected"]
                 and bool(re.search(r"(?m)^Info\s*:\s*CMSIS-DAP: Interface ready\s*$", text)))
    adapter_verified = (
        connected and identity_markers == [report_status]
        and (report_status == "matched" or (
            report_status == "missing" and (probe_only or probe["hid_compatibility_rule"] is not None)
        ))
    )
    probe["usb_selection"]["connection_verified"] = connected
    probe["compatibility_rule_applied"] = bool(adapter_verified and not probe_only and report_status == "missing")
    version = re.findall(r"(?m)^Info\s*:\s*CMSIS-DAP: FW Version = (.+?)\s*$", text)
    receipt["probe"]["firmware_version"] = version[0] if len(version) == 1 else None
    phases = ["PROBE_OK", "TARGET_OK", "WRITE_STARTED", "WRITE_OK", "VERIFY_OK", "RESET_OK"]
    if probe_only:
        phases = phases[:1]
    elif readback_only:
        phases = ["PROBE_OK", "TARGET_OK", "VERIFY_OK"]
    marker = r"(?m)^MCUOPS ([A-Z_]+)\s*$"
    streams = [re.findall(marker, output) for output in outputs]
    observed = streams[0] or streams[1]
    ordered = not all(streams) and observed == phases[:len(observed)]
    protocol_ok = ordered and len(observed) == len(phases)
    failed = re.findall(r"(?m)^MCUOPS FAILED (probe|adapter_gate|target_gate|halt|write|native_verify|verify|reset)\s*$", text)
    chip = receipt["chip"]
    probe_ok = (ordered and "PROBE_OK" in observed and chip and chip["device_id"] == "0x410"
                and int(chip["idcode"], 16) >> 16 in openocd.STM32_REVISIONS
                and chip["core"] == "Cortex-M3" and chip["flash_kib"] in (64, 128)
                and chip["uid"] not in ("0" * 24, "f" * 24)
                and adapter_verified)
    if probe_ok:
        receipt["phases"]["probe"] = "ok"
    gated = False
    verify_ok = False
    if not probe_only:
        addresses = receipt["addresses"]
        gated = bool(probe_ok and "TARGET_OK" in observed and chip["uid"] == probe["authorized_uid"]
                     and addresses["data"][1] <= chip["main_flash"][1]
                     and (readback_only or (addresses["erase"][1] <= chip["main_flash"][1]
                                            and addresses["erase"] != chip["main_flash"])))
        addresses["physical_check"] = gated
        if gated and "WRITE_OK" in observed:
            receipt["phases"]["write"] = "ok"
        evidence = receipt["verification"]
        if gated:
            verify_ok = inspect_readback(outputs, 0 if streams[0] else 1, chunks, evidence,
                                         readback_only=readback_only) and failed in ([], ["reset"])
        if verify_ok:
            evidence.update(status="ok", matched=True)
            receipt["phases"]["verify"] = "ok"
        if verify_ok and not readback_only and "RESET_OK" in observed and not failed:
            receipt["phases"]["reset"] = "ok"
    if (probe_only and probe_ok) or gated:
        probe["identity_gate"] = {
            "status": "passed",
            "basis": "readonly_probe" if probe_only else
            "verified_hid_usb_and_uid" if probe["compatibility_rule_applied"] else "usb_protocol_and_uid",
        }
    diagnostic = re.search(r"(?im)^(?:Error\s*:|MCUOPS FAILED\b)|verification failed|target disconnected", text)
    if openocd.process_ok(result) and protocol_ok and probe_ok and not diagnostic:
        if probe_only or (gated and verify_ok):
            receipt["hardware_may_be_partial"] = False
            return
    stage = failed[0] if len(failed) == 1 else next(
        (key for key, value in receipt["phases"].items() if value not in ("ok", "skipped")), "session")
    if stage in ("target_gate", "adapter_gate"):
        stage = "probe"
        if ordered and "WRITE_STARTED" not in observed and not result.cleanup_error and result.status == "nonzero_exit":
            receipt["hardware_may_be_partial"] = False
            receipt["phases"].update(write="skipped", verify="skipped", reset="skipped")
    if stage == "halt":
        stage = "write"
    if not probe_only and stage in ("native_verify", "verify"):
        evidence = receipt["verification"]
        if failed == ["native_verify"]:
            evidence["failure_reason"] = "native_verify_failed"
        elif failed == ["verify"]:
            reason = re.search(r"(?m)^MCUOPS FAILED verify\n(read_failed|read_length_mismatch|invalid_readback|readback_mismatch|incomplete_readback)$", text)
            evidence["failure_reason"] = reason[1] if reason else "readback_failed"
            if reason and reason[1] == "readback_mismatch":
                evidence["matched"] = False
        if failed in (["native_verify"], ["verify"]) and ordered and "WRITE_OK" in observed and "VERIFY_OK" not in observed:
            receipt["phases"]["reset"] = "skipped"
        stage = "verify"
    status = (Status.TIMEOUT if result.status == "timeout" else Status.FAILED
              if failed or diagnostic or result.status in ("start_failed", "nonzero_exit") else Status.UNVERIFIED)
    if stage in receipt["phases"]:
        receipt["phases"][stage] = status.value
    if stage == "verify" and not probe_only:
        receipt["verification"]["status"] = status.value
    raise FlashRefused(stage, f"openocd_{stage}_{status.value}",
                       "OpenOCD did not provide consistent stage evidence. See the run logs.",
                       status=status, exit_code=ExitCode.FLASH)


def execute(args, workspace, state, run_dir, receipt, receipt_path, *, expected_readback=None,
            expected_build=None, deadline=None, before_write=None):
    readback_only = expected_readback is not None
    if os.name != "nt":
        raise ConfigurationError("OpenOCD flash and probe are supported on Windows.")
    args_timeout = args.timeout
    if not math.isfinite(args_timeout) or args_timeout <= 0:
        raise ConfigurationError("OpenOCD timeout must be finite and positive.")
    data = profile = project = None
    chunks = ()
    if args.probe:
        if not args.probe_serial or args.project is not None or args.target is not None:
            raise ConfigurationError("--probe requires --probe-serial and accepts no Keil project or Target.")
        serial = args.probe_serial
        policy = load_user_policy()
        receipt["authorization"] = {"write": False, "mode": "probe_only"}
    else:
        if args.probe_serial is not None:
            raise ConfigurationError("--probe-serial is only accepted with --probe.")
        config = load_workspace_config(workspace)
        name = config.get("hardware_target")
        policy = load_user_policy() if readback_only else require_hardware_write(name)
        profile = board_profile(policy, name)
        serial = profile["probe_serial"]
        receipt["authorization"] = {
            "write": not readback_only, "target": name,
            "scope": ["readback"] if readback_only else ["halt", "sector_erase", "write", "verify", "reset"],
        }
        project = read_project(find_project(workspace, args.project if args.project is not None else config.get("project")))
        target = select_target(project, args.target if args.target is not None else config.get("target"), workspace)
        receipt.update(project=str(project.path), target=target.name)
        data, segments = load_firmware(state, project, target, receipt)
        if readback_only and expected_readback != (receipt["build_id"], receipt["firmware_sha256"]):
            reject_receipt("The latest trusted build does not match the approved readback firmware.")
        if expected_build is not None and expected_build != (
                receipt["build_id"], receipt["firmware_sha256"], receipt["build_receipt_sha256"]):
            reject_receipt("The current Build Receipt does not match this verification run.")
        first, last = address_plan(project, target, profile, segments, receipt, readback_only=readback_only)
    if not openocd.SERIAL.fullmatch(serial):
        raise ConfigurationError("A valid exact CMSIS-DAP USB serial is required.")
    receipt["probe"] = {"adapter": "CMSIS-DAP", "selected_serial": serial, "reported_serial": None,
                        "protocol_serial_status": None, "hid_compatibility_rule": None,
                        "compatibility_rule_applied": False, "usb_selection": None,
                        "identity_gate": {"status": "not_reached", "basis": None},
                        "authorized_uid": profile["chip_uid"].lower() if profile else None}
    binary = openocd.tool_path(args.openocd, policy.get("openocd_executable"), workspace)
    with TemporaryDirectory(prefix="session-", dir=run_dir) as temp:
        cwd = Path(temp)
        tool = openocd.stage_configs(binary, cwd, workspace)
        receipt["tool"] = tool
        env = openocd.process_env(binary)
        version = run_process([str(binary), "--version"], cwd=cwd, timeout=time_left(deadline, min(args_timeout, 10)), env=env)
        capture(run_dir, receipt, "version", version)
        matches = openocd.VERSION.findall(version.stdout + "\n" + version.stderr)
        if not openocd.process_ok(version) or len(matches) != 1:
            raise FlashRefused("tool", "openocd_version_unverified", "OpenOCD 0.12.0 version could not be confirmed.",
                               status=Status.UNVERIFIED, exit_code=ExitCode.FLASH)
        tool["version"] = matches[0]
        tool["hidapi_sha256"] = openocd.hidapi_sha256(binary)
        usb_timeout = time_left(deadline, min(args_timeout, 20))
        try:
            devices, usb_result = windows_usb.inventory(cwd=cwd, timeout=usb_timeout)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise FlashRefused("probe", "probe_identity_unverified", str(exc),
                               status=Status.UNVERIFIED, exit_code=ExitCode.FLASH) from exc
        capture(run_dir, receipt, "usb", usb_result)
        matches = [device for device in devices or [] if device["usb_serial"] == serial]
        receipt["probe"]["usb_matches"] = [device["pnp_instance_id"] for device in matches]
        if devices is None or len(matches) != 1:
            raise FlashRefused("probe", "probe_not_unique", "Exactly one verified USB parent must match the raw USB serial.",
                               status=Status.UNVERIFIED, exit_code=ExitCode.FLASH)
        device = matches[0]
        probe = receipt["probe"]
        probe.update(device)
        if profile is not None and device["pnp_instance_id"].casefold() != profile["probe_usb_instance"].casefold():
            raise FlashRefused("probe", "probe_instance_denied", "USB parent instance does not match the approved probe.")
        rule = openocd.verified_hid_rule(tool, device)
        probe["hid_compatibility_rule"] = rule
        probe["usb_selection"] = {
            "backend": device["backend"], "vid": device["vid"], "pid": device["pid"],
            "adapter_serial": device["usb_serial"],
            "openocd_interface_number": device["interface_number"] if device["backend"] == "usb_bulk" else None,
            "connection_verified": False,
        }
        if args.probe:
            script = openocd.make_session(device)
        else:
            staged = cwd / "firmware.hex"
            staged.write_bytes(data)
            fingerprint = file_fingerprint(staged)
            if (fingerprint is None or fingerprint["sha256"] != receipt["firmware_sha256"]
                    or hex_data_segments(staged.read_bytes(), openocd=True) != segments):
                raise FlashRefused("stage", "staged_firmware_mismatch", "Staged HEX failed independent verification.")
            if sha256_file(project.path) != project.digest:
                reject_receipt("Keil project changed before the OpenOCD session.")
            flash_range = (max(receipt["addresses"]["project"][0], profile["flash_start"]),
                           min(receipt["addresses"]["project"][1], profile["flash_end"]))
            chunks = openocd.readback_chunks(segments, *flash_range)
            receipt["verification"] = {
                "method": "swd_byte_compare" if readback_only else "verify_image_and_swd_byte_compare",
                "expected_bytes": receipt["addresses"]["data_bytes"], "compared_bytes": 0, "verified_ranges": [],
                "matched": None, "native_verify": None, "status": "unverified", "failure_reason": None,
                "target_may_be_halted": False,
            }
            script = openocd.make_session(device, uid=profile["chip_uid"], first_page=first, last_page=last,
                                          allow_missing_report=rule is not None, segments=segments,
                                          flash_range=flash_range, readback_only=readback_only)
        (cwd / "session.tcl").write_bytes(script.encode("ascii"))
        receipt["session_sha256"] = sha256(script.encode("ascii")).hexdigest()
        if before_write is not None:
            before_write()
            current_policy = require_hardware_write(name)
            if (load_workspace_config(workspace).get("hardware_target") != name
                    or board_profile(current_policy, name) != profile
                    or openocd.tool_path(args.openocd, current_policy.get("openocd_executable"), workspace) != binary):
                raise WriteBlocked("The verification board or trusted tool policy changed before dispatch.")
        if expected_build is not None:
            current = {}
            current_data, _ = load_firmware(state, project, target, current)
            if ((current["build_id"], current["firmware_sha256"], current["build_receipt_sha256"]) != expected_build
                    or current_data != data or file_fingerprint(staged) != fingerprint
                    or sha256_file(project.path) != project.digest):
                reject_receipt("Bound build or staged firmware changed before verification dispatch.")
        if (sha256_file(binary) != tool["sha256"]
                or (rule is not None and openocd.hidapi_sha256(binary) != tool["hidapi_sha256"])):
            raise FlashRefused("tool", "openocd_changed", "The approved OpenOCD executable or HID library changed before launch.")
        time_left(deadline, args_timeout)
        receipt["hardware_may_be_partial"] = not (args.probe or readback_only)
        receipt["phases"]["probe"] = "unverified"
        if not args.probe:
            receipt["phases"]["verify"] = "unverified"
            receipt["verification"]["target_may_be_halted"] = not readback_only
        if receipt["hardware_may_be_partial"]:
            receipt["phases"].update(write="unverified", reset="unverified")
        # Durable intent comes before any possible erase. An abrupt exit leaves a pending receipt.
        write_json_atomic(receipt_path, receipt)
        result = run_process([str(binary), "-s", ".", "-f", "session.tcl"], cwd=cwd, timeout=time_left(deadline, args_timeout), env=env)
        capture(run_dir, receipt, "session", result)
        inspect_session(result, receipt, args.probe, chunks=chunks, readback_only=readback_only)


def flash_command(args, started, *, expected_readback=None, expected_build=None,
                  locked_state=None, deadline=None, before_write=None):
    """Standalone flash or a workflow call under its existing workspace lock."""
    readback_only = expected_readback is not None
    if readback_only and args.probe:
        raise ValueError("Probe and firmware readback modes are mutually exclusive.")
    result = envelope("flash", Status.OK, started)
    receipt = {
        "schema_version": 1, "flash_run_id": result["run_id"],
        "mode": "readback" if readback_only else "probe" if args.probe else "flash",
        "started_at": timestamp(), "status": "pending", "build_id": None, "build_receipt_sha256": None,
        "project": None, "target": None, "firmware_sha256": None, "tool": None, "probe": None, "chip": None,
        "authorization": {"write": False}, "addresses": None, "verification": None, "logs": {}, "error": None,
        "phases": dict.fromkeys(("probe", "write", "verify", "reset"), "skipped"),
        "hardware_may_be_partial": False, "function_verified": False,
    }
    workspace = Path(args.workspace).resolve()
    run_dir = workspace / ".mcuops" / "flash-runs" / result["run_id"]

    def finish(code, status, stage=None, error=None):
        result.update(ok=status is Status.OK, status=status.value, stage_failed=stage, error=error,
                      timing={"elapsed_ms": round((monotonic() - started) * 1000, 3)})
        if receipt["hardware_may_be_partial"] and error:
            error["message"] += " Hardware may be partially programmed or halted. No automatic recovery was attempted."
        return code, result

    try:
        if not workspace.is_dir() or run_dir.parent.resolve() != run_dir.parent:
            raise ConfigurationError("Flash requires an existing workspace with canonical state directories.")
        output_stat(run_dir.parent.parent / "workspace.lock")
        lock = (workspace_lock(workspace, timeout=LOCK_TIMEOUT) if locked_state is None
                else nullcontext(locked_state))
        with lock as state:
            run_dir.mkdir(parents=True)
            path = run_dir / ("readback-receipt.json" if readback_only else "flash-receipt.json")
            try:
                execute(args, workspace, state, run_dir, receipt, path, expected_readback=expected_readback,
                        expected_build=expected_build, deadline=deadline, before_write=before_write)
                outcome = ExitCode.SUCCESS, Status.OK, None, None
            except FlashRefused as exc:
                outcome = exc.exit_code, exc.status, exc.stage, {"code": exc.code, "message": str(exc)}
            except (ConfigurationError, WriteBlocked) as exc:
                blocked = isinstance(exc, WriteBlocked)
                outcome = (ExitCode.BLOCKED if blocked else ExitCode.INVALID_INPUT,
                           Status.BLOCKED if blocked else Status.FAILED, "prepare",
                           {"code": exc.code if blocked else "invalid_configuration", "message": str(exc)})
            except KeyboardInterrupt:
                outcome = ExitCode.FLASH, Status.UNVERIFIED, "session", {
                    "code": "flash_interrupted", "message": "The OpenOCD operation was interrupted."}
            except TimeoutError as exc:
                outcome = ExitCode.FLASH, Status.TIMEOUT, "session", {"code": "flash_timeout", "message": str(exc)}
            except (OSError, ValueError) as exc:
                outcome = ExitCode.INTERNAL, Status.FAILED, "state", {"code": "flash_io_error", "message": str(exc)}
            code, status, stage, error = outcome
            finish(*outcome)
            probe = receipt["probe"]
            if probe is not None and error is not None and probe["identity_gate"]["status"] == "not_reached":
                probe["identity_gate"] = {"status": "blocked" if stage == "probe" else "not_reached",
                                          "basis": error["code"]}
            evidence = receipt["verification"]
            if evidence is not None:
                evidence["target_may_be_halted"] = receipt["hardware_may_be_partial"]
                if error and evidence["status"] != "ok":
                    evidence["failure_reason"] = evidence["failure_reason"] or error["code"]
            receipt.update(status=status.value, finished_at=timestamp(), error=error, stage_failed=stage)
            write_json_atomic(path, receipt)
            result.update(receipt=str(path), flash=receipt,
                          stages=[{"name": name, "status": value} for name, value in receipt["phases"].items()])
            if code == ExitCode.SUCCESS:
                result["message"] = ("OpenOCD verified the existing firmware by readback." if readback_only
                                     else "OpenOCD read-only probe completed." if args.probe else
                                     "OpenOCD programmed, verified and reset the authorized target.")
            return code, result
    except WorkspaceBusy as exc:
        return finish(ExitCode.BLOCKED, Status.BLOCKED, "prepare", {"code": exc.code, "message": str(exc)})
    except ConfigurationError as exc:
        return finish(ExitCode.INVALID_INPUT, Status.FAILED, "prepare",
                      {"code": "invalid_configuration", "message": str(exc)})
    except OSError as exc:
        code, result = finish(ExitCode.INTERNAL, Status.FAILED, "state",
                              {"code": "flash_receipt_write_failed", "message": str(exc)})
        if expected_build is not None:
            result["flash"] = receipt
            if "path" in locals() and path.is_file():
                result["receipt"] = str(path)
        return code, result
