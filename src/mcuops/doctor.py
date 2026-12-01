"""Read-only inspection of MCUOps prerequisites."""

from importlib import metadata
import os
from pathlib import Path
import platform
from shutil import which
import sys
from tempfile import TemporaryDirectory

from . import __version__, flash, keil, openocd, serial_io, windows_usb
from .config import CHALLENGE_PROTOCOL, ConfigurationError, WriteBlocked, load_user_policy, load_workspace_config
from .keil_project import find_project, read_project, select_target
from .process import run_process
from .result import ExitCode, Status, envelope
from .state import sha256_file

COMPILERS = {
    "armcc5": ("ARM/ARMCC/bin/armcc.exe", "ARM/BIN/armcc.exe"),
    "armclang": ("ARM/ARMCLANG/bin/armclang.exe",),
    "c51": ("C51/BIN/C51.exe",),
}
RANK = ("failed", "unsupported", "missing", "unauthorized", "unverified", "available")


def check(status, reason, message, **details):
    return {"status": status, "reason": reason, "message": message, **details}


def keil_checks(args, windows, checks):
    if not windows:
        for name in ("keil_mdk", "keil_c51", "armcc5", "armclang", "c51"):
            checks[name] = check("unsupported", "windows_required", "Keil discovery requires Windows.")
        return False

    invalid = False
    tools = {}
    directories = (Path(item) for item in os.environ.get("PATH", "").split(os.pathsep))
    candidates = [("path", str(path / "UV4.exe")) for path in directories if path.is_absolute()]
    if args.mdk_uv4 is not None:
        candidates.append(("mdk", args.mdk_uv4))
    if args.c51_uv4 is not None:
        candidates.append(("c51", args.c51_uv4))
    explicit_errors = {}
    versions = {}
    found = {name: [] for name in COMPILERS}
    for kind, value in candidates:
        try:
            uv4 = keil.find_tool(value)
        except ConfigurationError as exc:
            if kind != "path":
                explicit_errors[kind] = str(exc)
                invalid = True
            continue
        if uv4 in tools:
            if kind != "path":
                tools[uv4]["sources"].append(kind)
            continue
        root = uv4.parent.parent
        paths = {family: next((root / relative for relative in names if (root / relative).is_file()), None)
                 for family, names in COMPILERS.items()}
        version = keil.executable_version(uv4)
        tools[uv4] = {"path": str(uv4), "version": version, "version_status": "file_metadata" if version else "unknown",
                      "sources": [kind], "families": [family for family, path in paths.items() if path]}
        for family, path in paths.items():
            if path:
                if path not in versions:
                    versions[path] = keil.executable_version(path)
                found[family].append({"path": str(path), "uv4": str(uv4), "version": versions[path],
                                      "version_status": "file_metadata" if versions[path] else "unknown"})

    for family, paths in found.items():
        checks[family] = (check("available", "binary_present", "Compiler binary located; not executed.", installations=paths)
                          if paths else check("missing", "compiler_not_discovered", "Compiler binary not discovered.", installations=[]))
    for kind, families, flag in (("mdk", {"armcc5", "armclang"}, "--mdk-uv4"), ("c51", {"c51"}, "--c51-uv4")):
        chosen = [info for info in tools.values() if set(info["families"]) & families]
        explicit = [info for info in tools.values() if kind in info["sources"]]
        if kind in explicit_errors:
            outcome = check("failed", "invalid_uv4_path", explicit_errors[kind])
        elif explicit and not any(set(info["families"]) & families for info in explicit):
            outcome = check("unverified", "uv4_edition_unknown",
                            "UV4 located, but the expected compiler is not beside the explicit installation.", installations=explicit)
        elif chosen:
            outcome = check("available", "installation_discovered", "UV4 and compiler files located; licenses untested.", installations=chosen)
        elif any(not info["families"] for info in tools.values()):
            outcome = check("unverified", "uv4_edition_unknown", f"No matching UV4 edition identified; supply {flag}.",
                            installations=[info for info in tools.values() if not info["families"]])
        else:
            outcome = check("missing", "uv4_not_discovered", f"Supply an existing absolute {flag} path.")
        checks[f"keil_{kind}"] = outcome
    return invalid


def openocd_checks(workspace, policy, windows):
    if not windows:
        item = check("unsupported", "windows_required", "MCUOps OpenOCD support requires Windows.")
        return item, item, item
    unknown = check("unverified", "version_unknown", "Version not verified.", version=None, version_status="unknown")
    if policy is None:
        item = check("unverified", "policy_unavailable", "Load a valid user policy first.")
        return item, item, unknown
    approved = policy.get("openocd_executable")
    if not approved:
        item = check("missing", "openocd_not_configured", "Choose a trusted absolute OpenOCD path in user policy.")
        return item, item, unknown
    try:
        binary = openocd.tool_path(approved, approved, workspace)
    except WriteBlocked as exc:
        item = check("unauthorized", "openocd_path_untrusted", str(exc))
        return item, item, unknown
    except ConfigurationError as exc:
        invalid = not Path(approved).is_absolute() or Path(approved).suffix.lower() != ".exe"
        item = check("failed" if invalid else "missing",
                     "invalid_openocd_path" if invalid else "openocd_not_found", str(exc))
        return item, item, unknown

    path_check = check("available", "openocd_path_approved", "Policy-approved OpenOCD found.", path=str(binary))
    try:
        root, sources = openocd.config_sources(binary, workspace)
        scripts = check("available", "openocd_scripts_present", "Required config files located.",
                        path=str(root), files=list(sources))
    except (ConfigurationError, WriteBlocked) as exc:
        scripts = check("missing" if isinstance(exc, ConfigurationError) else "unauthorized",
                        "openocd_scripts_unavailable", str(exc))
    try:
        if (sha256_file(binary) != openocd.VERIFIED_HID_EXE
                or openocd.hidapi_sha256(binary) != openocd.VERIFIED_HID_DLL):
            return path_check, scripts, check("unverified", "openocd_fingerprint_unknown",
                "Version query withheld for this unverified binary or HID library.", version=None, version_status="unknown")
        with TemporaryDirectory(prefix="mcuops-doctor-") as cwd:
            result = run_process([str(binary), "--version"], cwd=Path(cwd), timeout=5,
                                 env=openocd.process_env(binary))
        matches = openocd.VERSION.findall(result.stdout + "\n" + result.stderr)
        if not openocd.process_ok(result) or len(matches) != 1 or matches[0] != openocd.VERIFIED_HID_VERSION:
            reason = "openocd_version_timeout" if result.status == "timeout" else "openocd_version_failed"
            return path_check, scripts, check("failed", reason, "Trusted OpenOCD version query did not yield verified evidence.",
                                              version=None, version_status="unknown", process_status=result.status)
        return path_check, scripts, check("available", "openocd_version_verified", "Fingerprint-verified version query passed.",
                                          version=matches[0], version_status="reported")
    except (OSError, ConfigurationError) as exc:
        return path_check, scripts, check("failed", "openocd_version_failed", str(exc), version=None, version_status="unknown")


def project_check(args):
    if args.workspace is None:
        invalid = args.project is not None or args.target is not None
        return None, {}, None, None, check(
            "failed" if invalid else "unverified",
            "workspace_required" if invalid else "workspace_not_requested",
            "Supply --workspace to inspect a project."), invalid
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        return None, {}, None, None, check("failed", "workspace_invalid", "Workspace must be an existing directory."), True
    try:
        config = load_workspace_config(workspace)
    except ConfigurationError as exc:
        return workspace, {}, None, None, check("failed", "workspace_config_invalid", str(exc)), True
    selected = args.project if args.project is not None else config.get("project")
    try:
        path = find_project(workspace, selected)
    except ConfigurationError as exc:
        return workspace, config, None, None, check(
            "failed" if selected else "missing", "project_unresolved", str(exc)), bool(selected)
    try:
        project = read_project(path)
    except ConfigurationError as exc:
        return workspace, config, None, None, check("failed", "project_invalid", str(exc)), True
    selected_target = args.target if args.target is not None else config.get("target")
    try:
        target = select_target(project, selected_target, workspace)
        return workspace, config, project, target, check(
            "available", "project_target_resolved", "Keil project and Target parsed.",
            project=str(project.path), target=target.name, compiler=target.compiler, hooks=list(target.hooks)), False
    except ConfigurationError as exc:
        return workspace, config, None, None, check(
            "failed" if selected_target else "missing", "project_target_unresolved", str(exc)), bool(selected_target)


def snapshot_hardware(windows, checks):
    probes = ports = None
    if windows:
        try:
            probes, process = windows_usb.inventory(cwd=Path.cwd(), timeout=15)
            if probes is None or not openocd.process_ok(process):
                checks["cmsis_dap"] = check("failed", "usb_inventory_failed", "Windows USB metadata query failed.",
                                             process_status=process.status)
            else:
                checks["cmsis_dap"] = check("available" if probes else "missing", "usb_inventory",
                                             "CMSIS-DAP candidate metadata only. Chip connection untested.", devices=probes)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            checks["cmsis_dap"] = check("failed", "usb_inventory_failed", str(exc))
    else:
        checks["cmsis_dap"] = check("unsupported", "windows_required", "CMSIS-DAP inventory requires Windows.")
    if checks["pyserial"]["status"] != "available":
        checks["serial_ports"] = check("missing", "pyserial_missing", "Install the declared pySerial dependency.")
    else:
        try:
            ports = serial_io.enumerate_ports()
            checks["serial_ports"] = check("available" if ports else "missing", "serial_inventory",
                                           "Serial metadata only; no ports were opened.", devices=ports)
        except (OSError, ValueError, serial_io.SerialFailure) as exc:
            checks["serial_ports"] = check("failed", "serial_inventory_failed", str(exc))
    return probes, ports


def policy_checks(policy, config, probes, ports, checks):
    profile = None
    if policy is None:
        checks["hardware_write"] = checks["serial_send"] = checks["challenge_scope"] = checks["probe_selection"] = check(
            "unverified", "policy_unavailable", "Resolve the user policy error first.")
        return None
    grants, send = policy.get("hardware_write", []), policy.get("serial_send", [])
    board = config.get("hardware_target")
    checks["serial_send"] = check("available" if send else "unauthorized",
                                  "serial_grants_present" if send else "serial_send_disabled",
                                  "Serial sending is optional and disabled by default.",
                                  grants=len(send), protocol_grants=sum(g.get("scope") == {"protocol": CHALLENGE_PROTOCOL} for g in send),
                                  legacy_grants=sum("scope" not in g for g in send))
    authorized = []
    if ports is not None:
        for device in ports:
            try:
                current = serial_io.select_port(ports, device["port"])
                serial_io.require_send(current, ports, b"PING " + b"0" * 32 + b"\n",
                                       challenge_only=True, policy=policy)
                authorized.append(current["port"])
            except serial_io.SerialFailure:
                continue
    checks["challenge_scope"] = check(
        "unverified" if send and ports is None else "available" if authorized else "unauthorized",
        "challenge_scope_matches" if authorized else "challenge_scope_unconfirmed",
        "Verify requires a matching user grant scoped to ping_nonce_v1.", ports=authorized)

    if not grants or (board is not None and board not in grants):
        checks["hardware_write"] = check("unauthorized", "hardware_write_disabled",
                                         "No grant for this board. Hardware write is disabled by default.", target=board)
    elif board is None:
        checks["hardware_write"] = check("unverified", "hardware_target_unselected",
                                         "Select a project with an exact hardware_target.", grants=len(grants))
    else:
        try:
            profile = flash.board_profile(policy, board)
            checks["hardware_write"] = check("available", "board_grant_matches", "Exact workspace target grant configured.", target=board)
        except WriteBlocked as exc:
            checks["hardware_write"] = check("unauthorized", "board_profile_missing", str(exc))
        except ConfigurationError as exc:
            checks["hardware_write"] = check("failed", "board_profile_invalid", str(exc))
    if profile is None or probes is None:
        checks["probe_selection"] = check("unverified", "probe_binding_unverified", "No active board/USB identity binding established.")
    else:
        matches = [probe for probe in probes if probe["usb_serial"] == profile["probe_serial"]]
        exact = len(matches) == 1 and matches[0]["pnp_instance_id"].casefold() == profile["probe_usb_instance"].casefold()
        checks["probe_selection"] = check("available" if exact else "missing",
            "probe_metadata_matches" if exact else "probe_binding_not_found",
            "USB identity matches the board profile." if exact else "No unique USB probe matches the board profile.")
    return profile


def readiness(checks, keys, final=None):
    details = {key: checks[key]["status"] for key in keys}
    status = min(details.values(), key=RANK.index)
    if status == "available" and final is not None:
        status = "unverified"
        reason, message = final
    elif status == "available":
        reason, message = "static_prerequisites_met", "Static prerequisites found."
    else:
        key = next(key for key in keys if details[key] == status)
        reason, message = checks[key]["reason"], checks[key]["message"]
    return {"status": status, "reason": reason, "message": message, "checks": details}


def doctor_command(args, started):
    windows = os.name == "nt"
    python_ok = sys.version_info >= (3, 10)
    checks = {
        "platform": check("available" if windows else "unsupported", "platform_detected",
                          "Build and flash require Windows; serial enumeration uses pySerial.",
                          os=platform.system(), machine=platform.machine()),
        "python": check("available" if python_ok else "unsupported", "python_detected",
                        "Python 3.10 or later is required.", version=platform.python_version()),
    }
    try:
        uv = which("uv")
    except OSError:
        uv = None
    checks["uv"] = check("available" if uv else "missing", "optional_dev_tool",
                         "uv is optional for installed MCUOps users.", path=uv)
    pyserial_ok = serial_io.serial is not None and serial_io.list_ports is not None
    try:
        pyserial_version = metadata.version("pyserial") if pyserial_ok else None
    except metadata.PackageNotFoundError:
        pyserial_version = getattr(serial_io.serial, "VERSION", None)
    checks["pyserial"] = check("available" if pyserial_ok else "missing", "pyserial_status",
                              "pySerial is the sole direct runtime dependency.", version=pyserial_version)
    workspace, config, project, target, checks["project"], invalid = project_check(args)
    invalid = keil_checks(args, windows, checks) or invalid
    try:
        policy = load_user_policy()
        checks["policy"] = check("available", "policy_parsed" if policy else "safe_default",
                                 "User policy parsed." if policy else "No grants; safe default.")
    except ConfigurationError as exc:
        invalid = True
        policy = None
        checks["policy"] = check("failed", "policy_invalid", str(exc))
    checks["openocd"], checks["openocd_scripts"], checks["openocd_version"] = openocd_checks(workspace, policy, windows)
    probes, ports = snapshot_hardware(windows, checks)
    profile = policy_checks(policy, config, probes, ports, checks)
    compiler = target.compiler if target is not None else None
    checks["build_tool"] = checks.get(compiler) or check(
        "unverified", "compiler_selection_unverified", "Select a workspace and Target to identify the required compiler.")
    if target is None and not any(checks[name]["status"] == "available" for name in COMPILERS):
        checks["build_tool"] = check("missing", "keil_toolchain_not_discovered",
                                     "Provide --mdk-uv4 or --c51-uv4 with the appropriate installation.")
    checks["flash_project"] = check("unverified", "flash_project_unverified", "Select an STM32F103 project with HEX output.")
    checks["build_receipt"] = check("unverified", "receipt_not_checked", "No workspace firmware check was performed.")
    checks["build_hooks"] = checks["verify_hooks"] = check(
        "unverified", "target_hooks_unchecked", "Select a Target to check build hooks.")
    if target is not None:
        if target.hooks:
            checks["build_hooks"] = check("unauthorized", "build_hooks_require_review",
                "Review enabled Keil build hooks before using build --allow-hooks.")
            checks["verify_hooks"] = check("unsupported", "verify_build_hooks_blocked", "Verify rejects Targets with external build hooks.")
        else:
            checks["build_hooks"] = checks["verify_hooks"] = check(
                "available", "no_build_hooks", "Selected Target has no enabled build hooks.")
        try:
            flash.project_flash_range(project, target)
            checks["flash_project"] = (check("available", "stm32_hex_project", "Supported project metadata and HEX output configured.")
                                       if "hex" in target.outputs else check("missing", "hex_output_disabled", "Enable HEX output."))
        except (ConfigurationError, flash.FlashRefused) as exc:
            checks["flash_project"] = check("unsupported", "flash_project_unsupported", str(exc))
        try:
            evidence = {}
            _, segments = flash.load_firmware(workspace / ".mcuops", project, target, evidence)
            if profile is not None:
                flash.address_plan(project, target, profile, segments, evidence)
            checks["build_receipt"] = check("available", "trusted_hex_found", "Current trusted firmware passed offline checks.",
                                            build_id=evidence["build_id"], firmware_sha256=evidence["firmware_sha256"])
        except (flash.FlashRefused, ConfigurationError, OSError, ValueError) as exc:
            checks["build_receipt"] = check("unverified", "firmware_prerequisite_unverified", str(exc))

    flash_keys = ("platform", "python", "policy", "openocd", "openocd_scripts", "openocd_version",
                  "cmsis_dap", "hardware_write", "probe_selection", "flash_project")
    capabilities = {
        "build": readiness(checks, ("platform", "python", "project", "build_tool", "build_hooks")),
        "flash": readiness(checks, (*flash_keys, "build_receipt"), (
            "live_target_unverified", "Static prerequisites found; SWD, chip identity and write remain untested.")),
        "serial": readiness(checks, ("python", "pyserial", "serial_ports")),
        "verify": readiness(checks, (*flash_keys, "build_tool", "verify_hooks", "pyserial", "serial_ports",
                                     "challenge_scope"), ("live_verify_unverified", "Static prerequisites found; live chain untested.")),
    }
    invalid = invalid or checks["openocd"]["reason"] == "invalid_openocd_path" or checks["hardware_write"]["status"] == "failed"
    failed = any(item["status"] == "failed" for item in checks.values())
    code = ExitCode.INVALID_INPUT if invalid else ExitCode.INTERNAL if failed else ExitCode.SUCCESS
    error = None if not code else {
        "code": "doctor_invalid_configuration" if invalid else "doctor_check_failed",
        "message": "Doctor found invalid configuration." if invalid else "One or more Doctor checks failed.",
    }
    result = envelope("doctor", Status.FAILED if code else Status.OK, started,
                      stage_failed="diagnostics" if code else None, error=error)
    result.update(doctor={"mcuops_version": __version__, "checks": checks, "capabilities": capabilities,
                          "hardware_exercised": False},
                  stages=[{"name": "diagnostics", "status": result["status"]}])
    result["message"] = "\n".join([f"MCUOps {__version__} environment diagnostics",
                                  *(f"{name}: {item['status']} ({item['message']})" for name, item in capabilities.items()),
                                  "Hardware operations were not exercised. Use --json for check details."])
    return code, result
