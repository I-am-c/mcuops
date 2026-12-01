import contextlib
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.sax.saxutils import escape

from mcuops.cli import main
from mcuops.config import ConfigurationError
from mcuops.keil import find_tool
from mcuops.keil_receipt import file_fingerprint, index_key, load_index, save_index, verified_hex
from mcuops.process import ProcessResult, run_process
from mcuops.state import workspace_lock

FAKE = Path(__file__).with_name("fake_uv4.py")
HEX = b":0100000001FE\n:00000001FF\n"


class KeilTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mcuops 中文 path ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / ".mcuops"
        self.project = self.root / "Demo project.uvprojx"
        self.uv4 = self.root / "Replacement UV4.exe"
        self.uv4.write_bytes(b"test tool identity")
        self.folder = "输出 artifacts"
        self.write_project()
        self.native = self.root / self.folder / "demo.axf"
        self.hex = self.root / self.folder / "demo.hex"
        self.invocations = []

    def write_project(self, targets=("Debug",), *, compiler="armcc5", hex_enabled=True, hook="", project=None):
        configuration = {
            "armcc5": ("ARM-ADS", "0"),
            "armclang": ("ARM-ADS", "1"),
            "c51": ("MCS-51", "0"),
        }
        toolset, version = configuration[compiler]
        target_nodes = []
        for name in targets:
            target_nodes.append(f"""
<Target><TargetName>{escape(name)}</TargetName><ToolsetName>{toolset}</ToolsetName>
<uAC6>{version}</uAC6><TargetOption><TargetCommonOption>
<OutputDirectory>{escape(self.folder)}</OutputDirectory><OutputName>demo</OutputName>
<CreateHexFile>{int(hex_enabled)}</CreateHexFile>{hook}
</TargetCommonOption></TargetOption></Target>""")
        path = project or self.project
        path.write_text("<Project><Targets>" + "".join(target_nodes) + "</Targets></Project>", encoding="utf-8")

    def plan(self, *, target="Debug", compiler="armcc5", warnings=0, errors=0,
             noop=False, log=None, files=None, returncode=None, **extras):
        linked = "demo" if compiler == "c51" else "demo.axf"
        path = f"{self.folder}/{linked}"
        banner = {"armcc5": "*** Using Compiler 'V5.06 update 6 (build 750)'",
                  "armclang": "*** Using Compiler 'V6.12'", "c51": ""}[compiler]
        if log is None:
            activity = []
            if not noop:
                activity.append("linking...")
                if compiler == "c51":
                    activity.extend(["*** WARNING L16: UNCALLED SEGMENT",
                                     "Program Size: data=12.4 xdata=0 code=257",
                                     f'creating hex file from "{path}"...'])
                else:
                    activity.extend(["Program Size: Code=22 RO-data=8 RW-data=3 ZI-data=6",
                                     "FromELF: creating hex file..."])
            log = "\n".join([banner, f"Build target '{target}'", *activity,
                             f'"{path}" - {errors} Error(s), {warnings} Warning(s).',
                             "Build Time Elapsed:  00:00:01", ""])
        if files is None:
            files = {} if noop or errors else {path: b"\x7fELFbinary", f"{self.folder}/demo.hex": HEX}
        plan = {
            "target": target, "log": log, "returncode": (2 if errors else int(bool(warnings))) if returncode is None else returncode,
            "files": {name: content.hex() for name, content in files.items()}, **extras,
        }
        (self.root / "fake-plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def execute(self, argv, **kwargs):
        self.invocations.append(argv)
        return run_process([sys.executable, "-B", str(FAKE), *argv[1:]], **kwargs)

    def cli(self, *options, execute=None, project=True, tool=True):
        args = ["build", "--workspace", str(self.root), "--json"]
        if project:
            args.extend(["--project", str(self.project)])
        if tool:
            args.extend(["--uv4", str(self.uv4)])
        output = io.StringIO()
        with patch("mcuops.keil.run_process", side_effect=execute or self.execute), contextlib.redirect_stdout(output):
            code = main([*args, *options])
        return code, json.loads(output.getvalue())

    def assert_receipt(self, result):
        path = Path(result["receipt"])
        receipt = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(receipt, result["build"])
        self.assertEqual(receipt["build_id"], result["run_id"])
        index = load_index(self.state)
        entry = next(value for value in index.values() if value["build_id"] == receipt["build_id"])
        self.assertEqual(entry["receipt_sha256"], sha256(path.read_bytes()).hexdigest())
        self.assertEqual(entry["status"], result["status"])
        if receipt["log_sha256"]:
            self.assertEqual(receipt["log_sha256"], sha256(Path(receipt["log"]).read_bytes()).hexdigest())
        return receipt

    def test_armcc5_rebuild_json_receipt_and_unicode_paths(self):
        self.plan(encoding="cp936")
        code, result = self.cli("--rebuild")
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        receipt = self.assert_receipt(result)
        self.assertEqual(receipt["project_sha256"], sha256(self.project.read_bytes()).hexdigest())
        self.assertEqual(receipt["compiler"]["family"], "armcc5")
        self.assertEqual(receipt["compiler"]["version"], "V5.06 update 6 (build 750)")
        self.assertEqual(receipt["sizes"]["flash_bytes"], 33)
        self.assertTrue(receipt["artifacts_verified"])
        self.assertTrue(receipt["firmware_available"])
        self.assertEqual(receipt["firmware"]["sha256"], sha256(HEX).hexdigest())
        self.assertEqual((self.root / "invoked").read_text(), "-r")
        self.assertGreater(result["timing"]["elapsed_ms"], 0)

    def test_armclang_elf_and_compiler_identity(self):
        self.write_project(compiler="armclang")
        log = "\n".join(["*** Using Compiler 'V6.12'", "Build target 'Debug'", "linking...",
                         "FromELF: creating hex file...", f'"{self.folder}/demo.elf" - 0 Error(s), 0 Warning(s).', ""])
        self.plan(compiler="armclang", log=log, files={f"{self.folder}/demo.elf": b"\x7fELFtest", f"{self.folder}/demo.hex": HEX})
        code, result = self.cli()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["build"]["compiler"]["family"], "armclang")
        self.assertEqual([item["type"] for item in result["artifacts"]], ["elf", "hex"])

    def test_c51_l16_warnings_and_program_size(self):
        self.project = self.root / "Demo.uvproj"
        self.write_project(compiler="c51")
        self.plan(compiler="c51", warnings=2, files={f"{self.folder}/demo": b"native", f"{self.folder}/demo.hex": HEX})
        code, result = self.cli()
        self.assertEqual(code, 0, result)
        receipt = self.assert_receipt(result)
        self.assertEqual(receipt["compiler"]["family"], "c51")
        self.assertEqual(receipt["warning_codes"], ["L16"])
        self.assertEqual((receipt["warnings"], receipt["uv4_returncode"]), (2, 1))
        self.assertEqual((receipt["sizes"]["code_bytes"], receipt["sizes"]["data_bits"]), (257, 4))
        self.assertEqual(result["artifacts"][0]["type"], "c51_linked")

    def test_warning_gate_blocks_publication(self):
        self.plan(warnings=1)
        code, result = self.cli("--warnings-as-errors")
        self.assertEqual((code, result["status"], result["error"]["code"]), (3, "blocked", "warnings_blocked"))
        self.assertEqual(self.assert_receipt(result)["build_status"], "ok")
        self.assertFalse(result["artifacts"])

    def test_warning_gate_also_applies_to_noop_reuse(self):
        self.plan(warnings=1)
        self.assertEqual(self.cli()[0], 0)
        self.plan(noop=True)
        code, result = self.cli("--warnings-as-errors")
        self.assertEqual((code, result["build"]["warnings"], result["build"]["effective_warnings"]), (3, 0, 1))
        self.assertFalse(result["artifacts"])

    def test_failed_attempt_invalidates_before_launch_and_no_history_fallback(self):
        self.plan()
        _, old = self.cli()
        self.plan(errors=2)
        def execute(argv, **kwargs):
            entries = list(load_index(self.state).values())
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["status"], "pending")
            self.assertNotEqual(entries[0]["build_id"], old["run_id"])
            return self.execute(argv, **kwargs)
        code, result = self.cli(execute=execute)
        self.assertEqual((code, result["error"]["code"]), (4, "build_failed"))
        self.assertEqual(self.assert_receipt(result)["errors"], 2)
        self.assertTrue(self.hex.is_file())
        self.assertFalse(result["artifacts"])
        self.plan(noop=True)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "native_output_unverified"))

    def test_stale_hex_rejected_even_with_hex_generation_line(self):
        self.plan()
        self.assertEqual(self.cli()[0], 0)
        self.plan(files={f"{self.folder}/demo.axf": b"\x7fELFnew"})
        code, result = self.cli("--rebuild")
        self.assertEqual((code, result["status"], result["error"]["code"]), (4, "unverified", "hex_unverified"))
        self.assertIsNone(self.assert_receipt(result)["firmware"])
        self.assertEqual([item["type"] for item in result["artifacts"]], ["axf"])

    def test_disabled_hex_keeps_old_file_but_publishes_only_native(self):
        self.plan()
        self.assertEqual(self.cli()[0], 0)
        self.write_project(hex_enabled=False)
        self.plan(files={f"{self.folder}/demo.axf": b"\x7fELFfresh"})
        code, result = self.cli("--rebuild")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.hex.read_bytes(), HEX)
        receipt = self.assert_receipt(result)
        self.assertEqual(receipt["artifact_verification"], "verified_no_firmware")
        self.assertTrue(receipt["artifacts_verified"])
        self.assertFalse(receipt["firmware_available"])
        self.assertEqual([item["type"] for item in receipt["artifacts"]], ["axf"])

    def test_bad_hex_checksum_is_unverified(self):
        self.plan(files={f"{self.folder}/demo.axf": b"\x7fELFbinary", f"{self.folder}/demo.hex": b":0100000001FF\n:00000001FF\n"})
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "hex_unverified"))
        self.assertIsNone(result["build"]["firmware"])

    def test_missing_and_truncated_logs_are_unverified(self):
        for log in (None, "Build target 'Debug'\nlinking...\n",
                    f"Build target 'Debug'\n\"{self.folder}/demo.axf\" - 0 Error(s), 0 Warning(s).",
                    f"Build target 'Debug'\n\"{self.folder}/demo.axf\" - 0 Error(s), 0 Warning(s).\nBuild Time Ela"):
            with self.subTest(log=log):
                self.plan(log=log)
                if log is None:
                    path = self.root / "fake-plan.json"
                    plan = json.loads(path.read_text())
                    path.write_text(json.dumps({**plan, "log": None}), encoding="utf-8")
                code, result = self.cli()
                self.assertEqual((code, result["status"], result["error"]["code"]),
                                 (4, "unverified", "build_log_unverified"))
                self.assertFalse(result["artifacts"])

    def test_noop_reuses_only_matching_receipt_and_artifacts(self):
        self.plan()
        _, original = self.cli("--rebuild")
        self.plan(noop=True)
        code, result = self.cli()
        self.assertEqual(code, 0, result)
        receipt = self.assert_receipt(result)
        self.assertNotEqual(receipt["log"], original["build"]["log"])
        self.assertEqual({item["evidence"] for item in result["artifacts"]}, {"incremental_reuse"})
        self.assertEqual({item["previous_build_id"] for item in result["artifacts"]}, {original["run_id"]})
        self.assertEqual(receipt["sizes"], original["build"]["sizes"])

    def test_noop_rejects_replaced_artifact(self):
        self.plan()
        self.assertEqual(self.cli()[0], 0)
        self.hex.write_bytes(b":0100000002FD\n:00000001FF\n")
        self.plan(noop=True)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "hex_unverified"))

    def test_noop_rejects_changed_reported_compiler_version(self):
        self.plan()
        self.assertEqual(self.cli()[0], 0)
        log = "\n".join([
            "*** Using Compiler 'V5.05'", "Build target 'Debug'",
            f'"{self.folder}/demo.axf" - 0 Error(s), 0 Warning(s).', "",
        ])
        self.plan(noop=True, log=log)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "native_output_unverified"))

    def test_noop_rejects_preexisting_firmware_without_receipt(self):
        self.native.parent.mkdir()
        self.native.write_bytes(b"\x7fELFold")
        self.hex.write_bytes(HEX)
        self.plan(noop=True)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "native_output_unverified"))

    def test_log_reported_wrong_target_or_output_is_not_accepted(self):
        for heading, output, expected in (
            ("Other", f"{self.folder}/demo.axf", "build_log_unverified"),
            ("Debug", "elsewhere/demo.axf", "reported_output_mismatch"),
        ):
            with self.subTest(heading=heading):
                log = f"*** Using Compiler 'V5.06'\nBuild target '{heading}'\nlinking...\n\"{output}\" - 0 Error(s), 0 Warning(s).\n"
                self.plan(log=log)
                code, result = self.cli()
                self.assertEqual((code, result["error"]["code"]), (4, expected))

    def test_compiler_configuration_disagreement_is_unverified(self):
        self.plan(compiler="armclang")
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "compiler_unverified"))

    def test_project_and_target_ambiguity_and_readonly_enumeration(self):
        self.write_project(targets=("Debug", "Release"))
        self.write_project(project=self.root / "Second.uvprojx")
        code, result = self.cli(project=False)
        self.assertEqual(code, 2)
        self.assertIn("Second.uvprojx", result["error"]["message"])
        code, result = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("Debug, Release", result["error"]["message"])
        code, result = self.cli("--list-targets")
        self.assertEqual(code, 0)
        self.assertEqual([item["name"] for item in result["targets"]], ["Debug", "Release"])
        self.assertFalse(self.invocations)

    def test_shared_output_invalidates_other_target_and_project(self):
        self.write_project(targets=("Debug", "Release"))
        self.plan()
        self.assertEqual(self.cli("--target", "Debug")[0], 0)
        self.plan(target="Release", errors=1)
        self.assertEqual(self.cli("--target", "Release")[0], 4)
        self.assertEqual(len(load_index(self.state)), 1)
        self.plan()
        self.assertEqual(self.cli("--target", "Debug", "--rebuild")[0], 0)
        self.project = self.root / "Other.uvprojx"
        self.write_project()
        self.plan(errors=1)
        self.assertEqual(self.cli()[0], 4)
        self.assertEqual(len(load_index(self.state)), 1)

    def test_timeout_and_interruption_invalidate_receipt(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.plan()
                self.assertEqual(self.cli("--rebuild")[0], 0)
                self.plan(sleep=5)
                def interrupt(argv, **kwargs):
                    raise KeyboardInterrupt
                code, result = self.cli("--timeout", "0.75", execute=interrupt if interrupted else None)
                self.assertEqual(code, 4)
                self.assertEqual(result["error"]["code"], "build_interrupted" if interrupted else "build_timeout")
                self.assertFalse(result["artifacts"])
                self.assertEqual(self.assert_receipt(result)["build_status"], "interrupted" if interrupted else "timeout")

    def test_process_start_failure_and_cleanup_failure(self):
        self.plan()
        _, result = self.cli(execute=lambda *args, **kwargs: ProcessResult("start_failed", error="denied"))
        self.assertEqual(result["error"]["code"], "uv4_start_failed")
        def cleanup_failed(argv, **kwargs):
            outcome = self.execute(argv, **kwargs)
            return ProcessResult("cleanup_failed", outcome.returncode, cleanup_error="could not confirm exit")
        code, result = self.cli(execute=cleanup_failed)
        self.assertEqual((code, result["status"], result["error"]["code"]),
                         (4, "unverified", "process_cleanup_unverified"))

    def test_project_change_during_build_and_between_noops(self):
        self.plan(modify_project=True)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "project_changed"))
        self.plan()
        self.assertEqual(self.cli("--rebuild")[0], 0)
        self.project.write_bytes(self.project.read_bytes() + b"\n")
        self.plan(noop=True)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "native_output_unverified"))

    def test_hooks_block_by_default_and_digest_must_match(self):
        hook = "<BeforeMake><RunUserProg1>1</RunUserProg1><UserProg1Name>review.cmd</UserProg1Name></BeforeMake>"
        self.write_project(hook=hook)
        self.plan()
        code, result = self.cli("--allow-hooks", "old-digest")
        self.assertEqual((code, result["error"]["code"]), (3, "build_hooks_not_authorized"))
        self.assertEqual(self.assert_receipt(result)["hooks"], ["BeforeMake/RunUserProg1"])
        self.assertFalse(self.invocations)
        _, listing = self.cli("--list-targets")
        code, result = self.cli("--allow-hooks", listing["project_sha256"])
        self.assertEqual(code, 0, result)
        self.assertEqual(len(self.invocations), 1)

    def test_receipt_atomic_failure_keeps_pending_index(self):
        self.plan()
        self.assertEqual(self.cli()[0], 0)
        self.plan()
        from mcuops.state import write_json_atomic
        def fail_receipt(path, value):
            if path.name == "receipt.json":
                raise OSError("injected receipt replace failure")
            write_json_atomic(path, value)
        with patch("mcuops.keil.write_json_atomic", side_effect=fail_receipt):
            code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (1, "receipt_write_failed"))
        entry = next(iter(load_index(self.state).values()))
        self.assertEqual(entry["status"], "pending")
        self.assertNotIn("receipt_sha256", entry)

    def test_busy_workspace_never_dispatches_uv4(self):
        self.plan()
        with workspace_lock(self.root, timeout=0), patch("mcuops.keil.LOCK_TIMEOUT", 0):
            code, result = self.cli()
        self.assertEqual((code, result["status"], result["error"]["code"]), (3, "blocked", "workspace_busy"))
        self.assertFalse(self.invocations)

    def test_modified_receipt_cannot_supply_incremental_evidence(self):
        self.plan()
        code, original = self.cli()
        self.assertEqual(code, 0, original)
        path = Path(original["receipt"])
        path.write_bytes(path.read_bytes() + b" ")
        self.plan(noop=True)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "native_output_unverified"))

    def test_missing_uv4_invalidates_existing_attempt(self):
        self.plan()
        self.assertEqual(self.cli()[0], 0)
        code, result = self.cli("--uv4", "missing.exe")
        self.assertEqual((code, result["error"]["code"]), (2, "uv4_not_found"))
        self.assertEqual(self.assert_receipt(result)["build_status"], "not_run")

    def test_tool_search_uses_only_absolute_path_entries(self):
        cwd_tool = self.root / "UV4.exe"
        cwd_tool.touch()
        relative = self.root / "relative"
        relative.mkdir()
        (relative / "UV4.exe").touch()
        trusted = self.root / "trusted path"
        trusted.mkdir()
        trusted_tool = trusted / "UV4.exe"
        trusted_tool.touch()
        cwd = Path.cwd()
        try:
            os.chdir(self.root)
            with patch.dict(os.environ, PATH=os.pathsep.join(["", relative.name, str(trusted), ""])):
                self.assertEqual(find_tool(None), trusted_tool.resolve())
                self.assertEqual(find_tool(str(cwd_tool)), cwd_tool.resolve())
                code, result = self.cli(tool=False, execute=lambda *a, **k: ProcessResult("start_failed"))
                self.assertEqual((code, result["build"]["tool"]["path"]), (4, str(trusted_tool.resolve())))
            for value in ("", os.pathsep.join(["", ".", relative.name, ""])):
                with patch.dict(os.environ, PATH=value), self.assertRaises(ConfigurationError):
                    find_tool(None)
            with self.assertRaises(ConfigurationError):
                find_tool("UV4.exe")
        finally:
            os.chdir(cwd)

    def test_incremental_touch_and_identical_rewrite_do_not_prove_generation(self):
        for touch_only in (True, False):
            with self.subTest(touch_only=touch_only):
                self.plan()
                self.assertEqual(self.cli("--rebuild")[0], 0)
                before = file_fingerprint(self.hex)
                if touch_only:
                    self.plan(files={}, touch=[f"{self.folder}/{p.name}" for p in (self.native, self.hex)])
                code, result = self.cli()
                self.assertEqual((code, result["status"]), (4, "unverified"), result)
                self.assertFalse(self.assert_receipt(result)["firmware_available"])
                after = file_fingerprint(self.hex)
                self.assertEqual((before["sha256"], before["file_id"]), (after["sha256"], after["file_id"]))

    def test_rebuild_proves_equal_bytes_after_isolation_and_noop_reuses(self):
        self.plan()
        _, first = self.cli("--rebuild")
        code, second = self.cli("--rebuild")
        self.assertEqual(code, 0, second)
        receipt = self.assert_receipt(second)
        self.assertEqual(first["build"]["firmware"]["sha256"], receipt["firmware"]["sha256"])
        self.assertEqual({item["generation_proof"] for item in receipt["artifacts"]}, {"recreated_after_isolation"})
        manifest = json.loads(Path(receipt["output_isolation"]).read_bytes())
        self.assertEqual({Path(move["source"]) for move in manifest["outputs"]}, {self.native, self.hex})
        for move in manifest["outputs"]:
            self.assertEqual(file_fingerprint(Path(move["backup"]))["sha256"], move["fingerprint"]["sha256"])
        self.plan(noop=True)
        code, third = self.cli()
        self.assertEqual(code, 0, third)
        self.assertEqual(third["build"]["firmware"]["previous_build_id"], second["run_id"])

    def test_partial_rebuild_isolation_failure_retains_files_and_blocks_dispatch(self):
        self.plan()
        self.assertEqual(self.cli()[0], 0)
        rename = Path.rename

        def deny_hex(path, destination):
            if path.name == "demo.hex":
                raise PermissionError("injected sharing violation")
            return rename(path, destination)

        with patch.object(Path, "rename", deny_hex):
            code, result = self.cli("--rebuild")
        self.assertEqual((code, result["error"]["code"]), (4, "output_isolation_failed"))
        self.assertEqual(len(self.invocations), 1)
        receipt = self.assert_receipt(result)
        run = Path(receipt["output_isolation"]).parent
        self.assertEqual((run / "previous-outputs" / self.native.name).read_bytes(), b"\x7fELFbinary")
        self.assertEqual(self.hex.read_bytes(), HEX)
        self.assertFalse(receipt["firmware_available"])

    def test_failed_rebuild_preserves_isolated_outputs_and_invalidates_prior(self):
        for stop in ("failed", "interrupted", "timeout"):
            with self.subTest(stop=stop):
                self.plan()
                self.assertEqual(self.cli("--rebuild")[0], 0)
                self.plan(errors=1)

                def stop_build(argv, **kwargs):
                    self.assertFalse(self.native.exists())
                    self.assertFalse(self.hex.exists())
                    if stop == "interrupted":
                        raise KeyboardInterrupt
                    if stop == "timeout":
                        return ProcessResult("timeout")
                    return self.execute(argv, **kwargs)

                code, result = self.cli("--rebuild", execute=stop_build)
                self.assertEqual(code, 4, result)
                receipt = self.assert_receipt(result)
                self.assertEqual(receipt["build_status"], stop)
                self.assertFalse(receipt["firmware_available"])
                run = Path(receipt["output_isolation"]).parent
                self.assertEqual((run / "previous-outputs" / self.hex.name).read_bytes(), HEX)
                self.assertFalse(self.hex.exists())

    def test_diagnostics_and_exit_code_cannot_be_overwritten_by_summary(self):
        for compiler, diagnostic, warnings, returncode, options, expected in (
            ("armcc5", "main.c(17): error: fixture", 0, 0, (), (4, "build_log_conflict")),
            ("armclang", r"C:\source dir\main.c:17:2: fatal error: fixture", 0, 0, (), (4, "build_log_conflict")),
            ("armcc5", "Error: Q0122E: fixture", 0, 0, (), (4, "build_log_conflict")),
            ("c51", "*** WARNING L16: fixture", 0, 0, ("--warnings-as-errors",), (4, "build_log_conflict")),
            ("c51", "*** ERROR C141 IN LINE 17 OF main.c: fixture", 0, 0, (), (4, "build_log_conflict")),
            ("armcc5", 'compiling warning and error.c...', 0, 0, (), (0, None)),
            ("armcc5", "Warning: L6314W: warning says error", 1, 1, ("--warnings-as-errors",), (3, "warnings_blocked")),
            ("armclang", "armclang: warning: fixture", 1, 1, (), (0, None)),
            ("armcc5", "", 1, 0, (), (4, "build_log_conflict")),
            ("armcc5", "", 0, 1, (), (4, "build_log_conflict")),
        ):
            with self.subTest(compiler=compiler, diagnostic=diagnostic, options=options, returncode=returncode):
                self.write_project(compiler=compiler)
                self.plan(compiler=compiler, warnings=warnings, returncode=returncode)
                path = self.root / "fake-plan.json"
                plan = json.loads(path.read_bytes())
                plan["log"] = plan["log"].replace("linking...", f"{diagnostic}\nlinking...")
                if compiler == "c51":
                    plan["log"] = plan["log"].replace("*** WARNING L16: UNCALLED SEGMENT\n", "")
                path.write_text(json.dumps(plan), encoding="utf-8")
                code, result = self.cli("--rebuild", *options)
                self.assertEqual((code, (result["error"] or {}).get("code")), expected, result)
                self.assertEqual(self.assert_receipt(result)["firmware_available"], code == 0)

    def test_hex_overlaps_address_modes_and_ranges(self):
        def record(kind, address, data=b""):
            value = bytes([len(data)]) + address.to_bytes(2, "big") + bytes([kind]) + data
            return b":" + (value + bytes([-sum(value) % 256])).hex().encode()

        self.hex.parent.mkdir()
        segment_one = record(2, 0, b"\x00\x01")
        linear_zero = record(4, 0, b"\x00\x00")
        for records, expected in (
            ([segment_one, record(0, 0, b"AB"), linear_zero, record(0, 17, b"B")], True),
            ([segment_one, record(0, 0, b"AB"), linear_zero, record(0, 17, b"C")], False),
            ([record(0, 0, b"AB"), record(0, 0, b"AB")], True),
            ([record(0, 0xffff, b"AB")], False),
            ([segment_one, record(0, 0xffff, b"AB")], False),
            ([record(2, 0, b"\xff\xff"), record(0, 15, b"AB")], False),
            ([record(4, 0, b"\xff\xff"), record(0, 0xffff, b"A")], True),
            ([record(4, 0, b"\xff\xff"), record(0, 0xffff, b"AB")], False),
            ([record(4, 1, b"\x00\x00"), record(0, 0, b"A")], False),
            ([record(4, 0, b"\x00"), record(0, 0, b"A")], False),
            ([record(0, 0, b""), record(0, 1, b"A")], False),
        ):
            with self.subTest(records=records):
                self.hex.write_bytes(b"\n".join([*records, record(1, 0)]))
                self.assertEqual(verified_hex(self.hex, file_fingerprint(self.hex)), expected)

    def test_hardlinked_outputs_invalidate_other_target_before_or_after_launch(self):
        self.write_project(targets=("Debug", "Release"))
        self.project.write_text(
            self.project.read_text(encoding="utf-8").replace(
                f"<TargetName>Release</TargetName><ToolsetName>ARM-ADS</ToolsetName>\n<uAC6>0</uAC6>"
                f"<TargetOption><TargetCommonOption>\n<OutputDirectory>{self.folder}</OutputDirectory>",
                "<TargetName>Release</TargetName><ToolsetName>ARM-ADS</ToolsetName>\n<uAC6>0</uAC6>"
                "<TargetOption><TargetCommonOption>\n<OutputDirectory>release</OutputDirectory>",
            ), encoding="utf-8",
        )
        alias = self.root / "release" / self.hex.name
        alias.parent.mkdir()
        debug_key = index_key(self.project, "Debug")
        for preexisting in (True, False):
            with self.subTest(preexisting=preexisting):
                self.plan()
                code, result = self.cli("--target", "Debug", "--rebuild")
                self.assertEqual(code, 0, result)
                self.assertEqual(self.hex.stat().st_nlink, 1)
                self.assertIn(debug_key, load_index(self.state))
                if preexisting:
                    os.link(self.hex, alias)

                def fail_after_link(argv, **kwargs):
                    self.assertFalse(preexisting, "UV4 must not run for a preexisting hard link")
                    os.link(self.hex, alias)
                    return ProcessResult("failed", returncode=2)

                code, result = self.cli("--target", "Release", "--rebuild", execute=fail_after_link)
                self.assertEqual((code, result["error"]["code"]), (4, "unsafe_artifact" if preexisting else "build_failed"))
                self.assertNotIn(debug_key, load_index(self.state))
                self.assertEqual(alias.read_bytes(), HEX)
                alias.unlink()
                self.assertNotIn(debug_key, load_index(self.state))

    def test_legacy_receipt_cannot_supply_incremental_evidence(self):
        self.plan()
        code, initial = self.cli()
        self.assertEqual(code, 0, initial)
        receipt_path = Path(initial["receipt"])
        receipt = initial["build"]
        del receipt["evidence_version"]
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        entries = load_index(self.state)
        entries[index_key(self.project, "Debug")]["receipt_sha256"] = sha256(receipt_path.read_bytes()).hexdigest()
        save_index(self.state, entries)

        self.plan(noop=True)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (4, "native_output_unverified"))
