"""Execute one Keil build and publish a receipt for its current evidence."""

from contextlib import nullcontext
from datetime import datetime, timezone
import math
import os
from pathlib import Path
from time import monotonic

from .config import ConfigurationError, load_workspace_config
from .keil_log import read_log
from .keil_project import find_project, read_project, select_target, build_hooks, configured_compiler
from .keil_receipt import (
    EVIDENCE_VERSION, UnsafeArtifact, begin_attempt, file_fingerprint, generation_evidence,
    index_key, invalidate_hardlink_aliases, isolate_outputs, load_index, previous_receipt,
    save_index, verified_hex,
)
from .process import run_process
from .result import ExitCode, Status, envelope
from .state import WorkspaceBusy, sha256_file, time_left, workspace_lock, write_json_atomic

DEFAULT_TIMEOUT = 300
LOCK_TIMEOUT = 5


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def executable_version(path):
    if os.name != "nt":
        return None
    import ctypes as ct
    from ctypes import wintypes as wt

    version = ct.WinDLL("version", use_last_error=True)
    version.GetFileVersionInfoSizeW.argtypes = (wt.LPCWSTR, ct.POINTER(wt.DWORD))
    version.GetFileVersionInfoSizeW.restype = wt.DWORD
    version.GetFileVersionInfoW.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p)
    version.GetFileVersionInfoW.restype = wt.BOOL
    version.VerQueryValueW.argtypes = (ct.c_void_p, wt.LPCWSTR, ct.POINTER(ct.c_void_p), ct.POINTER(wt.UINT))
    version.VerQueryValueW.restype = wt.BOOL
    size = version.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    block = ct.create_string_buffer(size)
    value = ct.c_void_p()
    length = wt.UINT()
    if (
        not version.GetFileVersionInfoW(str(path), 0, size, block)
        or not version.VerQueryValueW(block, "\\", ct.byref(value), ct.byref(length))
        or length.value < 52
    ):
        return None
    fields = ct.cast(value, ct.POINTER(wt.DWORD))
    return ".".join(str(part) for word in fields[2:4] for part in (word >> 16, word & 0xffff))


def find_tool(requested):
    candidates = (
        [Path(requested)] if requested is not None else
        [Path(directory) / "UV4.exe" for directory in os.environ.get("PATH", "").split(os.pathsep)
         if Path(directory).is_absolute()]
    )
    for candidate in candidates:
        if candidate.is_absolute() and candidate.suffix.lower() == ".exe":
            tool = candidate.resolve()
            if tool.suffix.lower() == ".exe" and tool.is_file():
                return tool
    raise ConfigurationError("Keil UV4 executable not found. Use --uv4 with an existing absolute .exe path.")


def describe_artifacts(project, target, log, before, previous, tool, compiler, mode, isolated):
    native = next((kind for kind, path in target.outputs.items() if kind != "hex" and path == log.native), None)
    if native is None:
        return [], "reported_output_mismatch"
    after = {}
    for kind, path in target.outputs.items():
        if path.is_symlink() or path.resolve() != path:
            return [], "output_path_changed"
        after[kind] = file_fingerprint(path)

    previous_artifacts = {}
    if (
        mode == "incremental" and log.noop and previous.get("build_status") == "ok"
        and previous.get("status") == "ok" and previous.get("project_sha256") == project.digest
        and previous.get("project") == str(project.path) and previous.get("target") == target.name
        and previous.get("tool") == tool
        and previous.get("compiler", {}).get("family") == compiler["family"]
        and (compiler["version"] is None or previous["compiler"]["version"] == compiler["version"])
        and previous["compiler"].get("installed_version") == compiler.get("installed_version")
    ):
        previous_artifacts = {item["type"]: item for item in previous["artifacts"]}

    def artifact(kind, generated):
        fingerprint = after[kind]
        path = target.outputs[kind]
        if fingerprint is None:
            return None
        item = {"type": kind, "path": str(path), **fingerprint}
        proof = ("recreated_after_isolation" if kind in isolated else
                 generation_evidence(before[kind], fingerprint))
        if generated and proof:
            return {**item, "evidence": "generated", "generation_proof": proof}
        prior = previous_artifacts.get(kind, {})
        if before[kind] == fingerprint and all(prior.get(key) == value for key, value in item.items()):
            return {**item, "evidence": "incremental_reuse", "previous_build_id": previous["build_id"]}
        return None

    linked = artifact(native, log.linked)
    if linked is None:
        return [], "native_output_unverified"
    if native in ("axf", "elf"):
        with target.outputs[native].open("rb") as stream:
            if stream.read(4) != b"\x7fELF":
                return [], "native_output_invalid"
    if "hex" not in target.outputs:
        return [linked], "verified_no_firmware"
    firmware = artifact("hex", log.generated_hex)
    if firmware is None or not verified_hex(target.outputs["hex"], firmware):
        return [linked], "hex_unverified"
    return [linked, firmware], "verified_firmware"


def build_command(args, started, *, locked_state=None, deadline=None):
    workspace = Path(args.workspace).resolve()
    try:
        if not workspace.is_dir():
            raise ConfigurationError("Workspace must be an existing directory.")
        state_directory = workspace / ".mcuops"
        if state_directory.resolve() != state_directory:
            raise ConfigurationError("Workspace state must not be redirected outside its canonical directory.")
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ConfigurationError("Build timeout must be finite and positive.")
        config = load_workspace_config(workspace)
        path = find_project(workspace, args.project if args.project is not None else config.get("project"))
        if args.list_targets:
            project = read_project(path)
            choices = [
                {"name": name, "configured_compiler": configured_compiler(node), "hooks": build_hooks(node)}
                for name, node in project.targets.items()
            ]
            result = envelope("build", Status.OK, started)
            result.update(project=str(path), project_sha256=project.digest, targets=choices,
                          message="Targets: " + ", ".join(project.targets))
            return ExitCode.SUCCESS, result

        lock = (workspace_lock(workspace, timeout=LOCK_TIMEOUT) if locked_state is None
                else nullcontext(locked_state))
        with lock as state:
            project = read_project(path)
            target = select_target(project, args.target if args.target is not None else config.get("target"), workspace)
            return _build_attempt(args, started, state, project, target, deadline=deadline)
    except ConfigurationError as exc:
        return ExitCode.INVALID_INPUT, envelope(
            "build", Status.FAILED, started, stage_failed="prepare",
            error={"code": "invalid_configuration", "message": str(exc)},
        )
    except WorkspaceBusy as exc:
        return ExitCode.BLOCKED, envelope(
            "build", Status.BLOCKED, started, stage_failed="prepare",
            error={"code": exc.code, "message": str(exc)},
        )
    except (OSError, ValueError) as exc:
        return ExitCode.INTERNAL, envelope(
            "build", Status.FAILED, started, stage_failed="state",
            error={"code": "build_state_error", "message": str(exc)},
        )


def _build_attempt(args, started, state, project, target, *, deadline=None):
    result = envelope("build", Status.OK, started)
    build_id = result["run_id"]
    mode = "rebuild" if args.rebuild else "incremental"
    run_dir = state / "runs" / build_id
    if run_dir.parent.resolve() != run_dir.parent:
        raise ConfigurationError("Workspace run directory must not be redirected.")
    run_dir.mkdir(parents=True)
    log_path = run_dir / "uv4.log"
    receipt_path = run_dir / "receipt.json"
    key = index_key(project.path, target.name)
    entries = load_index(state)
    prior = previous_receipt(state, entries.get(key))
    record = begin_attempt(state, entries, key, build_id, target)

    receipt = {
        "schema_version": 1, "evidence_version": EVIDENCE_VERSION,
        "build_id": build_id, "project": str(project.path), "target": target.name,
        "project_sha256": project.digest, "mode": mode, "build_status": "not_run",
        "started_at": timestamp(), "log": str(log_path), "log_sha256": None,
        "tool": None, "compiler": None, "uv4_returncode": None, "errors": None, "warnings": None,
        "warning_codes": [], "effective_warnings": None,
        "sizes": None, "artifacts": [], "artifact_verification": "not_verified", "firmware": None,
        "hooks": list(target.hooks), "output_isolation": None,
    }

    try:
        code, status, stage, error_code, message = _execute(args, project, target, log_path, prior, receipt, deadline=deadline)
    except KeyboardInterrupt:
        receipt["build_status"] = "interrupted"
        code, status, stage, error_code, message = (
            ExitCode.BUILD, Status.FAILED, "build", "build_interrupted", "Build was interrupted.",
        )
    except TimeoutError as exc:
        receipt["build_status"] = "timeout"
        code, status, stage, error_code, message = ExitCode.BUILD, Status.TIMEOUT, "build", "build_timeout", str(exc)
    except (OSError, ValueError) as exc:
        code, status, stage, error_code, message = (
            ExitCode.INTERNAL, Status.FAILED, "build", "build_io_error", str(exc),
        )

    receipt.update(
        status=status.value, finished_at=timestamp(), error_code=error_code,
        artifacts_verified=receipt["artifact_verification"] in ("verified_firmware", "verified_no_firmware"),
        firmware_available=receipt["firmware"] is not None,
    )
    error = {"code": error_code, "message": message} if error_code else None
    try:
        if invalidate_hardlink_aliases(state, entries, key, target):
            # Preserve alias invalidation even if writing the receipt below fails.
            save_index(state, entries)
        write_json_atomic(receipt_path, receipt)
        record.update(status=status.value, receipt_sha256=sha256_file(receipt_path))
        save_index(state, entries)
    except OSError as exc:
        result.update(
            ok=False, status="failed", stage_failed="state",
            error={"code": "receipt_write_failed", "message": str(exc), "operation_error": error},
            timing={"elapsed_ms": round((monotonic() - started) * 1000, 3)},
        )
        return ExitCode.INTERNAL, result

    result.update(
        ok=status is Status.OK, status=status.value, stage_failed=stage, error=error,
        message=message, receipt=str(receipt_path), build=receipt,
        timing={"elapsed_ms": round((monotonic() - started) * 1000, 3)},
        artifacts=receipt["artifacts"], stages=[
            {"name": "prepare", "status": status.value if stage == "prepare" else "ok"},
            {"name": "build", "status": (
                "skipped" if stage == "prepare" else status.value if stage == "build"
                else receipt["build_status"]
            )},
            {"name": "artifacts", "status": status.value if stage == "artifacts" else
             "ok" if status is Status.OK else "skipped"},
        ],
    )
    return code, result


def _execute(args, project, target, log_path, prior, receipt, *, deadline=None):
    if target.hooks and args.allow_hooks != project.digest:
        return (
            ExitCode.BLOCKED, Status.BLOCKED, "prepare", "build_hooks_not_authorized",
            "Review the enabled Keil build hooks before supplying --allow-hooks with this project SHA-256.",
        )
    try:
        uv4 = find_tool(args.uv4)
    except ConfigurationError as exc:
        return ExitCode.INVALID_INPUT, Status.FAILED, "prepare", "uv4_not_found", str(exc)

    tool = {"path": str(uv4), "sha256": sha256_file(uv4), "version": executable_version(uv4)}
    receipt["tool"] = tool
    try:
        before = {kind: file_fingerprint(path) for kind, path in target.outputs.items()}
    except UnsafeArtifact as exc:
        return ExitCode.BUILD, Status.UNVERIFIED, "prepare", "unsafe_artifact", str(exc)
    if sha256_file(project.path) != project.digest:
        return (
            ExitCode.BLOCKED, Status.BLOCKED, "prepare", "project_changed",
            "The project changed after its Target and hooks were checked.",
        )
    isolated = set()
    if args.rebuild:
        manifest = log_path.parent / "output-isolation.json"
        try:
            isolate_outputs(log_path.parent, target.outputs, before)
            if any(file_fingerprint(path) is not None for path in target.outputs.values()):
                raise UnsafeArtifact("A candidate output appeared before rebuild launch.")
            isolated = {kind for kind, fingerprint in before.items() if fingerprint is not None}
        except OSError as exc:
            return ExitCode.BUILD, Status.UNVERIFIED, "prepare", "output_isolation_failed", str(exc)
        finally:
            if manifest.is_file():
                receipt["output_isolation"] = str(manifest)
        if sha256_file(project.path) != project.digest:
            return ExitCode.BLOCKED, Status.BLOCKED, "prepare", "project_changed", "The project changed before UV4 launch."
    receipt["build_status"] = "started"
    process = run_process(
        [str(uv4), "-r" if args.rebuild else "-b", str(project.path), "-t", target.name, "-j0", "-o", str(log_path)],
        cwd=project.path.parent, timeout=time_left(deadline, args.timeout),
    )
    log = read_log(log_path, project.path.parent, target.name)
    receipt.update(uv4_returncode=process.returncode, log_sha256=log.digest,
                   errors=log.errors, warnings=log.warnings, sizes=log.sizes, warning_codes=list(log.warning_codes),
                   explicit_errors=log.explicit_errors, explicit_warnings=log.explicit_warnings)
    receipt["compiler"] = {
        "family": log.compiler or target.compiler, "configured": target.compiler,
        "observed": log.compiler,
        "version": log.compiler_version,
    }
    if receipt["compiler"]["family"] == "c51":
        installed = uv4.parent.parent / "C51" / "BIN" / "C51.exe"
        receipt["compiler"]["installed_version"] = executable_version(installed)
    if process.cleanup_error:
        receipt["cleanup_error"] = process.cleanup_error
    if process.status == "timeout":
        receipt["build_status"] = "timeout"
        return ExitCode.BUILD, Status.TIMEOUT, "build", "build_timeout", process.error or "UV4 timed out."
    if process.status == "start_failed":
        receipt["build_status"] = "failed"
        return ExitCode.BUILD, Status.FAILED, "build", "uv4_start_failed", process.error or "UV4 could not start."
    if process.returncode not in (0, 1) or log.failed or (log.errors or 0) > 0:
        receipt["build_status"] = "failed"
        return ExitCode.BUILD, Status.FAILED, "build", "build_failed", "UV4 reported a build failure. See the run log."
    if process.cleanup_error or process.status == "cleanup_failed":
        receipt["build_status"] = "unverified"
        return ExitCode.BUILD, Status.UNVERIFIED, "build", "process_cleanup_unverified", process.cleanup_error or "Process cleanup could not be confirmed."
    if not log.complete or log.warnings is None:
        receipt["build_status"] = "unverified"
        return ExitCode.BUILD, Status.UNVERIFIED, "build", "build_log_unverified", "No consistent completion summary for the selected Target."
    if log.explicit_errors or (log.explicit_warnings and not log.warnings) or process.returncode != int(bool(log.warnings)):
        receipt["build_status"] = "unverified"
        return ExitCode.BUILD, Status.UNVERIFIED, "build", "build_log_conflict", "UV4 exit code, diagnostics and completion counts disagree."
    if (
        log.compiler and target.compiler and log.compiler != target.compiler
        or log.compiler is None and target.compiler != "c51"
        or log.compiler is None and not log.noop
    ):
        receipt["build_status"] = "unverified"
        return ExitCode.BUILD, Status.UNVERIFIED, "build", "compiler_unverified", "Compiler evidence does not match the selected Target."
    receipt["build_status"] = "ok"
    receipt["effective_warnings"] = log.warnings
    if sha256_file(uv4) != tool["sha256"]:
        return ExitCode.BUILD, Status.UNVERIFIED, "artifacts", "uv4_changed", "UV4 changed during the build."
    if sha256_file(project.path) != project.digest:
        return ExitCode.BUILD, Status.UNVERIFIED, "artifacts", "project_changed", "Keil project changed during the build."
    if args.warnings_as_errors and log.warnings:
        return ExitCode.BLOCKED, Status.BLOCKED, "artifacts", "warnings_blocked", "The build completed with warnings and policy blocks its artifacts."

    try:
        artifacts, verification = describe_artifacts(
            project, target, log, before, prior, tool, receipt["compiler"], receipt["mode"], isolated,
        )
    except UnsafeArtifact as exc:
        return ExitCode.BUILD, Status.UNVERIFIED, "artifacts", "unsafe_artifact", str(exc)
    if any(item["evidence"] == "incremental_reuse" for item in artifacts):
        if receipt["sizes"] is None:
            receipt["sizes"] = prior.get("sizes")
        receipt["effective_warnings"] = max(log.warnings, prior["effective_warnings"])
        if args.warnings_as_errors and receipt["effective_warnings"]:
            return (
                ExitCode.BLOCKED, Status.BLOCKED, "artifacts", "warnings_blocked",
                "The unchanged artifacts come from a build with warnings and policy blocks them.",
            )
    receipt.update(artifacts=artifacts, artifact_verification=verification)
    if verification == "verified_firmware":
        receipt["firmware"] = next(item for item in artifacts if item["type"] == "hex")
        return ExitCode.SUCCESS, Status.OK, None, None, "Build completed and HEX firmware was verified."
    if verification == "verified_no_firmware":
        return ExitCode.SUCCESS, Status.OK, None, None, "Build completed with a verified native output. HEX generation is disabled."
    return ExitCode.BUILD, Status.UNVERIFIED, "artifacts", verification, "Build completed without sufficient evidence for the configured artifacts."
