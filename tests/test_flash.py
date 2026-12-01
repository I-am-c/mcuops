import contextlib
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from time import monotonic
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcuops import flash, openocd, windows_usb
from mcuops.cli import main
from mcuops.keil_receipt import file_fingerprint, index_key, load_index, save_index
from mcuops.process import ProcessResult, run_process
from mcuops.state import sha256_file, workspace_lock, write_json_atomic

FAKE = Path(__file__).with_name("fake_openocd.py")
UID = "1234567890abcdef00000001"
PNP_ID = r"USB\VID_0D28&PID_0204\FIXTURE001"
DEVICE = {"pnp_instance_id": PNP_ID, "vid": 0x0d28, "pid": 0x0204, "usb_serial": "FIXTURE001",
          "backend": "hid", "interface_number": 2, "interface_instance_id": PNP_ID,
          "hid_collection_instance_id": r"HID\VID_0D28&PID_0204&MI_02\fixture", "hid_candidate_count": 1}
OK = [
    "Info : CMSIS-DAP: FW Version = 2.0.0", "Info : CMSIS-DAP: Interface ready",
    "Info : CMSIS-DAP: Serial# = FIXTURE001",
    f"MCUOPS TARGET 20036410 411fc231 128 {UID}",
    "MCUOPS PROBE_OK", "MCUOPS TARGET_OK", "MCUOPS WRITE_STARTED", "MCUOPS WRITE_OK",
    r"MCUOPS NATIVE ok verified 2 bytes in 0.005s\n", "MCUOPS READBACK 08000000 2",
    "MCUOPS VERIFY_OK", "MCUOPS RESET_OK",
]


def ihex(kind=4, upper=0x0800, offset=0):
    def record(kind, address, payload):
        data = bytes([len(payload)]) + address.to_bytes(2, "big") + bytes([kind]) + payload
        return b":" + (data + bytes([-sum(data) % 256])).hex().encode() + b"\n"
    return record(kind, 0, upper.to_bytes(2, "big")) + record(0, offset, b"\x12\x34") + record(1, 0, b"")


@unittest.skipUnless(os.name == "nt", "Windows OpenOCD integration")
class FlashTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mcuops flash 中文 ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "work space {test}; $file"
        self.workspace.mkdir()
        self.state = self.workspace / ".mcuops"
        self.project = self.workspace / "Project.uvprojx"
        self.project.write_text("""<Project><Targets><Target><TargetName>Debug</TargetName>
<ToolsetName>ARM-ADS</ToolsetName><uAC6>0</uAC6><TargetOption><TargetCommonOption>
<Device>STM32F103C8</Device><Cpu>IROM(0x08000000,0x10000)</Cpu><OutputDirectory>BUILD</OutputDirectory>
<OutputName>fixture</OutputName><CreateHexFile>1</CreateHexFile>
</TargetCommonOption></TargetOption></Target></Targets></Project>""", encoding="ascii")
        self.hex = self.workspace / "BUILD" / "fixture.hex"
        self.hex.parent.mkdir()
        self.hex.write_bytes(ihex())
        self.key = index_key(self.project, "Debug")
        self.build_id = "a" * 32
        self.build_path = self.state / "runs" / self.build_id / "receipt.json"
        self.build_path.parent.mkdir(parents=True)
        self.binary = self.root / "installed openocd" / "bin" / "openocd.exe"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"not a runnable executable")
        self.scripts = self.binary.parent.parent / "share" / "openocd" / "scripts"
        for name in openocd.CONFIGS:
            path = self.scripts / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text("# harmless fixture\n", encoding="ascii")
        self.policy_file = self.root / "home" / ".mcuops" / "policy.json"
        self.policy_file.parent.mkdir(parents=True)
        self.policy = {
            "hardware_write": ["bench"], "openocd_executable": str(self.binary),
            "openocd_targets": {"bench": {"probe_serial": "FIXTURE001", "probe_usb_instance": PNP_ID, "chip_uid": UID,
                                         "flash_start": 0x08000000, "flash_end": 0x08020000}},
        }
        write_json_atomic(self.policy_file, self.policy)
        write_json_atomic(self.workspace / "mcuops.json", {"hardware_target": "bench"})
        self.publish_build()
        self.plan()
        self.calls = []
        self.devices = [dict(DEVICE)]

    def publish_build(self, *, status="ok", e_version=2, valid_hex=True):
        firmware = {"type": "hex", "path": str(self.hex), "evidence": "generated", **file_fingerprint(self.hex)}
        write_json_atomic(self.build_path, {
            "schema_version": 1, "evidence_version": e_version, "build_id": self.build_id,
            "project": str(self.project), "target": "Debug", "project_sha256": sha256_file(self.project),
            "build_status": status, "status": status, "effective_warnings": 0, "artifacts_verified": True,
            "artifact_verification": "verified_firmware" if valid_hex else "verified_no_firmware",
            "firmware_available": valid_hex, "firmware": firmware if valid_hex else None, "artifacts": [firmware],
        })
        save_index(self.state, {self.key: {
            "status": status, "build_id": self.build_id, "receipt_sha256": sha256_file(self.build_path),
            "directory": str(self.hex.parent), "paths": [str(self.hex)],
        }})

    def plan(self, lines=OK, **extra):
        self.plan_path = self.root / "plan.json"
        write_json_atomic(self.plan_path, {"hex": self.hex.read_bytes().hex(), "lines": lines, **extra})

    def execute(self, argv, **kwargs):
        self.calls.append(argv[1:])
        self.assertEqual(argv[0], str(self.binary))
        self.assertNotEqual(kwargs["cwd"], self.workspace)
        if argv[-1] == "session.tcl":
            name = "readback-receipt.json" if json.loads(self.plan_path.read_bytes()).get("readback") else "flash-receipt.json"
            receipt = json.loads((kwargs["cwd"].parent / name).read_bytes())
            self.assertEqual(receipt["status"], "pending")
            with self.assertRaises(flash.WorkspaceBusy), workspace_lock(self.workspace, timeout=0):
                self.fail("Hardware dispatch must hold the workspace lock.")
        return run_process([sys.executable, "-B", str(FAKE), str(self.plan_path), *argv[1:]], **kwargs)

    def cli(self, *options, execute=None, explicit=True):
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            patch("mcuops.config.Path.home", return_value=self.policy_file.parent.parent),
            patch("mcuops.flash.run_process", side_effect=execute or self.execute),
            patch("mcuops.windows_usb.inventory", return_value=(self.devices, ProcessResult("ok", 0))),
        ):
            args = ["flash", "--workspace", str(self.workspace), "--json"]
            if explicit:
                args += ["--openocd", str(self.binary)]
            code = main([*args, *options])
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        return code, json.loads(out.getvalue())

    def test_trusted_receipt_and_flash_receipt(self):
        original = file_fingerprint(self.hex)
        code, result = self.cli()
        self.assertEqual((code, result["status"]), (0, "ok"), result)
        path = Path(result["receipt"])
        receipt = json.loads(path.read_bytes())
        self.assertEqual(receipt, result["flash"])
        self.assertEqual(receipt["build_id"], self.build_id)
        self.assertEqual(receipt["flash_run_id"], result["run_id"])
        self.assertEqual(receipt["build_receipt_sha256"], load_index(self.state)[self.key]["receipt_sha256"])
        self.assertEqual(receipt["firmware_sha256"], original["sha256"])
        self.assertEqual(file_fingerprint(self.hex), original)
        self.assertTrue(receipt["addresses"]["physical_check"])
        self.assertEqual(receipt["addresses"]["project"][1], 0x08010000)
        self.assertEqual(receipt["chip"]["main_flash"][1], 0x08020000)
        self.assertEqual(set(receipt["phases"].values()), {"ok"})
        self.assertEqual(receipt["verification"], {
            "method": "verify_image_and_swd_byte_compare", "expected_bytes": 2, "compared_bytes": 2,
            "verified_ranges": [[0x08000000, 0x08000002]], "matched": True,
            "native_verify": {"status": "ok", "result": "verified 2 bytes in 0.005s\n"},
            "status": "ok", "failure_reason": None, "target_may_be_halted": False,
        })
        self.assertFalse(receipt["function_verified"])
        self.assertFalse(receipt["hardware_may_be_partial"])
        log = receipt["logs"]["session"]["stderr"]
        self.assertEqual(sha256_file(Path(log["path"])), log["sha256"])
        self.assertEqual(list(path.parent.glob("session-*")), [])

    def test_probe_only_never_halts_or_writes(self):
        self.policy["hardware_write"] = []
        write_json_atomic(self.policy_file, self.policy)
        self.plan(OK[:5], probe=True)
        code, result = self.cli("--probe", "--probe-serial", "FIXTURE001")
        self.assertEqual((code, result["flash"]["phases"]), (0, dict(probe="ok", write="skipped", verify="skipped", reset="skipped")))

    def test_missing_authorization_and_workspace_grant(self):
        self.policy_file.unlink()
        self.assertEqual(self.cli()[1]["error"]["code"], "hardware_write_denied")
        write_json_atomic(self.workspace / "mcuops.json", {"hardware_write": ["bench"]})
        self.assertEqual(self.cli()[0], 2)
        self.assertEqual(self.calls, [])

    def test_failed_legacy_missing_or_modified_build_receipt(self):
        for values in ({"status": "failed"}, {"e_version": 1}, {"valid_hex": False}, {}):
            with self.subTest(values=values):
                self.publish_build(**values)
                if not values:
                    self.build_path.write_bytes(self.build_path.read_bytes() + b" ")
                code, result = self.cli()
                self.assertEqual((code, result["error"]["code"]), (3, "build_receipt_untrusted"))
        self.assertEqual(self.calls, [])

    def test_changed_project_or_firmware(self):
        content = self.project.read_bytes()
        self.project.write_bytes(content + b"\n")
        self.assertEqual(self.cli()[1]["error"]["code"], "build_receipt_untrusted")
        self.project.write_bytes(content)
        self.hex.write_bytes(ihex(offset=4))
        self.assertEqual(self.cli()[1]["error"]["code"], "build_receipt_untrusted")
        self.assertEqual(self.calls, [])

    def test_hardlinked_firmware_is_rejected(self):
        os.link(self.hex, self.hex.with_suffix(".alias"))
        self.assertEqual(self.cli()[1]["error"]["code"], "build_receipt_untrusted")
        self.assertEqual(self.calls, [])

    def test_symlink_or_junction_is_rejected(self):
        destination = self.workspace / "real output"
        self.hex.parent.rename(destination)
        command = [os.environ["ComSpec"], "/d", "/c", "mklink", "/J", str(self.hex.parent), str(destination)]
        outcome = subprocess.run(command, capture_output=True, timeout=10)
        if outcome.returncode:
            self.skipTest("This filesystem cannot create a directory junction.")
        self.addCleanup(self.hex.parent.rmdir)
        self.assertEqual(self.cli()[1]["error"]["code"], "build_receipt_untrusted")
        self.assertEqual(self.calls, [])

    def test_file_symlink_is_rejected(self):
        destination = self.hex.with_suffix(".actual")
        self.hex.rename(destination)
        try:
            self.hex.symlink_to(destination)
        except OSError:
            self.hex.write_bytes(destination.read_bytes())
            original = Path.is_symlink
            with patch.object(Path, "is_symlink", lambda path: path == self.hex or original(path)):
                self.assertEqual(self.cli()[0], 2)
            self.assertEqual(self.calls, [])
            return
        self.assertIn(self.cli()[0], (2, 3))
        self.assertEqual(self.calls, [])

    def test_staged_fingerprint_mismatch(self):
        def fingerprint(path):
            result = file_fingerprint(path)
            if path.parent.name.startswith("session-"):
                result["sha256"] = "0" * 64
            return result
        with patch("mcuops.flash.file_fingerprint", side_effect=fingerprint):
            code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (3, "staged_firmware_mismatch"))
        self.assertEqual(self.calls, [["--version"]])

    def test_project_and_policy_sector_range_never_expand_to_physical_capacity(self):
        self.hex.write_bytes(ihex(upper=0x0801))
        self.publish_build()
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (3, "flash_range_denied"))
        self.assertEqual(self.calls, [])
        self.hex.write_bytes(ihex())
        self.publish_build()
        self.policy["openocd_targets"]["bench"]["flash_end"] = 0x08000002
        write_json_atomic(self.policy_file, self.policy)
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (3, "flash_range_denied"))

    def test_stale_or_altered_hex_address_formats_do_not_launch(self):
        for image in (ihex(upper=0x1fff, offset=0xf800), ihex(kind=2, upper=0x1000),
                      ihex().replace(b":02000000", b" :02000000")):
            with self.subTest(image=image):
                self.hex.write_bytes(image)
                self.publish_build()
                self.assertEqual(self.cli()[0], 3)
        self.assertEqual(self.calls, [])

    def test_multiple_usb_matches_fail_before_openocd_session(self):
        self.devices.append(dict(DEVICE, pid=0x0205, pnp_instance_id=r"USB\VID_0D28&PID_0205\FIXTURE001"))
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (5, "probe_not_unique"))
        self.assertEqual(self.calls, [["--version"]])

    def test_chip_mismatch_and_target_ambiguity(self):
        for line in ("Error: Ambiguous target list", "MCUOPS TARGET 20036412 411fc231 128 " + UID):
            self.plan([*OK[:3], line, "MCUOPS FAILED probe"], code=1)
            code, result = self.cli()
            self.assertEqual((code, result["stage_failed"]), (5, "probe"))
            self.assertFalse(result["flash"]["addresses"]["physical_check"])
        self.plan([*OK[:3], "MCUOPS TARGET 20036410 411fc231 128 " + "1" * 24,
                   "MCUOPS PROBE_OK", "MCUOPS FAILED target_gate"], code=1)
        code, result = self.cli()
        self.assertEqual((code, result["stage_failed"]), (5, "probe"))
        self.assertEqual(result["flash"]["phases"]["write"], "skipped")

    def test_missing_verify_evidence_and_failed_verify_or_reset(self):
        for lines, returncode, expected in (
            (OK[:8] + OK[9:], 0, "verify"),
            ([OK[8], *OK[:8], *OK[9:]], 0, "verify"),
            (OK[:9] + ["MCUOPS READBACK 08000000 1", *OK[10:]], 0, "verify"),
            (OK[:8] + ["MCUOPS FAILED verify", "Error: verification failed"], 1, "verify"),
            (OK[:-1] + ["MCUOPS FAILED reset", "Error: reset failed"], 1, "reset"),
        ):
            with self.subTest(lines=lines):
                self.plan(lines, code=returncode)
                code, result = self.cli()
                self.assertEqual((code, result["stage_failed"]), (5, expected), result)
                self.assertTrue(result["flash"]["hardware_may_be_partial"])
                self.assertFalse(result["ok"])

    def test_reset_failure_keeps_verified_bytes_but_disallows_success(self):
        for lines in ([*OK[:-1], "MCUOPS FAILED reset"], [*OK, "MCUOPS FAILED reset"]):
            with self.subTest(lines=lines):
                self.plan(lines, code=1)
                code, result = self.cli()
                receipt = result["flash"]
                self.assertEqual((code, receipt["stage_failed"], receipt["phases"]["reset"]),
                                 (5, "reset", "failed"))
                self.assertEqual(receipt["verification"]["compared_bytes"], 2)
                self.assertEqual(receipt["verification"]["status"], "ok")
                self.assertTrue(receipt["hardware_may_be_partial"])

    def test_native_summary_is_diagnostic_and_empty_result_is_allowed(self):
        for native in ("MCUOPS NATIVE ok ", "MCUOPS NATIVE ok verified 1 bytes in 0.001s"):
            with self.subTest(native=native):
                self.plan([*OK[:8], native, *OK[9:]])
                code, result = self.cli()
                self.assertEqual((code, result["flash"]["verification"]["compared_bytes"]), (0, 2), result)

    def test_duplicate_wrong_address_and_out_of_order_readback_evidence(self):
        for lines in (
            [*OK[:10], OK[9], *OK[10:]],
            [*OK[:9], "MCUOPS READBACK 08000001 2", *OK[10:]],
            [*OK[:8], OK[9], OK[8], *OK[10:]],
            [*OK[:11], OK[9], OK[11]],
            [*OK[:9], OK[8], *OK[9:]],
        ):
            with self.subTest(lines=lines):
                self.plan(lines)
                code, result = self.cli()
                evidence = result["flash"]["verification"]
                self.assertEqual((code, result["stage_failed"], evidence["compared_bytes"]), (5, "verify", 0))
                self.assertIsNone(evidence["matched"])

    def test_readback_failure_records_reason_and_skipped_reset(self):
        for reason in ("readback_mismatch", "read_length_mismatch", "read_failed", "invalid_readback"):
            with self.subTest(reason=reason):
                self.plan([*OK[:9], "MCUOPS FAILED verify", reason], code=1)
                code, result = self.cli()
                evidence = result["flash"]["verification"]
                self.assertIsInstance(evidence, dict, result)
                self.assertEqual((code, evidence["failure_reason"]), (5, reason))
                self.assertEqual(evidence["native_verify"]["status"], "ok")
                self.assertEqual(evidence["matched"], False if reason == "readback_mismatch" else None)
                self.assertTrue(evidence["target_may_be_halted"])
                self.assertEqual(result["flash"]["phases"]["reset"], "skipped")

    def test_native_failure_stops_before_readback_and_reset(self):
        self.plan([*OK[:8], r"MCUOPS NATIVE failed native comparison failed\n", "MCUOPS FAILED native_verify"], code=1)
        code, result = self.cli()
        receipt = result["flash"]
        self.assertEqual((code, receipt["stage_failed"], receipt["phases"]["reset"]), (5, "verify", "skipped"))
        self.assertEqual(receipt["verification"]["native_verify"],
                         {"status": "failed", "result": "native comparison failed\n"})
        self.assertEqual(receipt["verification"]["compared_bytes"], 0)

    def test_partial_sparse_coverage_and_success(self):
        self.hex.write_bytes(ihex().replace(b":00000001ff", b":02002000123498\n:00000001ff"))
        self.publish_build()
        sparse = [*OK[:10], "MCUOPS READBACK 08000020 2", *OK[10:]]
        for lines, expected in ((OK, (5, 2)), (sparse, (0, 4))):
            with self.subTest(expected=expected):
                self.plan(lines)
                code, result = self.cli()
                evidence = result["flash"]["verification"]
                self.assertEqual((code, evidence["compared_bytes"]), expected, result)
                self.assertEqual(evidence["expected_bytes"], 4)
                self.assertEqual(evidence["verified_ranges"],
                                 [[0x08000000, 0x08000002]] + ([[0x08000020, 0x08000022]] if code == 0 else []))

    def test_internal_readback_is_bound_and_saves_independent_receipt(self):
        self.policy["hardware_write"] = []
        write_json_atomic(self.policy_file, self.policy)
        opts = SimpleNamespace(workspace=self.workspace, openocd=str(self.binary), timeout=60,
                               probe=False, project=None, target=None, probe_serial=None)
        history = self.state / "flash-runs" / ("b" * 32) / "flash-receipt.json"
        history.parent.mkdir(parents=True)
        write_json_atomic(history, {"status": "unverified"})
        fingerprint = sha256_file(history)
        self.plan([*OK[:6], OK[9], OK[10]], readback=True)
        with (
            patch("mcuops.config.Path.home", return_value=self.policy_file.parent.parent),
            patch("mcuops.flash.run_process", side_effect=self.execute),
            patch("mcuops.windows_usb.inventory", return_value=(self.devices, ProcessResult("ok", 0))),
        ):
            rejected, bad = flash.flash_command(opts, monotonic(), expected_readback=(self.build_id, "0" * 64))
            self.assertEqual((rejected, bad["stage_failed"], self.calls), (3, "receipt", []))
            code, result = flash.flash_command(opts, monotonic(),
                                               expected_readback=(self.build_id, sha256_file(self.hex)))
        self.assertEqual(code, 0, result)
        receipt = result["flash"]
        self.assertEqual((receipt["mode"], receipt["authorization"]["write"]), ("readback", False))
        self.assertEqual(receipt["phases"], {"probe": "ok", "write": "skipped", "verify": "ok", "reset": "skipped"})
        self.assertIsNone(receipt["verification"]["native_verify"])
        self.assertFalse(receipt["hardware_may_be_partial"])
        self.assertEqual(Path(result["receipt"]).name, "readback-receipt.json")
        self.assertEqual(sha256_file(history), fingerprint)

    def test_session_timeout_interruption_and_cleanup_error(self):
        for operation in ("timeout", "interrupt", "cleanup"):
            with self.subTest(operation=operation):
                self.plan(sleep=3 if operation == "timeout" else 0)

                def execute(argv, **kwargs):
                    if argv[-1] == "session.tcl" and operation == "interrupt":
                        raise KeyboardInterrupt
                    if argv[-1] == "session.tcl" and operation == "cleanup":
                        return ProcessResult("cleanup_failed", 0, stderr="\n".join(OK), cleanup_error="fixture")
                    return self.execute(argv, **kwargs)

                code, result = self.cli("--timeout", "1", execute=execute)
                self.assertEqual((code, result["status"]), (5, "timeout" if operation == "timeout" else "unverified"), result)
                self.assertTrue(result["flash"]["hardware_may_be_partial"])

    def test_user_installation_allowlist_and_no_raw_options(self):
        alien = self.workspace / "openocd.exe"
        alien.write_bytes(b"never execute")
        for options, expected in (
            (("--openocd", str(alien)), 3), (("--openocd", "openocd.exe"), 2),
            (("--scripts", str(self.workspace)), 2), (("--force",), 2), (("-c", "init"), 2),
            (("--probe", "--probe-serial", "X}; reset run;{"), 2),
        ):
            with self.subTest(options=options):
                self.assertEqual(self.cli(*options)[0], expected)
        self.assertEqual(self.calls, [])

    def test_auto_lookup_skips_empty_and_relative_path(self):
        cwd = Path.cwd()
        alien = self.workspace / "openocd.exe"
        alien.write_bytes(b"never execute")
        try:
            os.chdir(self.workspace)
            with patch.dict(os.environ, PATH=os.pathsep.join(["", ".", "relative"])):
                self.assertEqual(self.cli(explicit=False)[0], 2)
            with patch.dict(os.environ, PATH=os.pathsep.join(["", ".", str(self.binary.parent)])):
                self.assertEqual(self.cli(explicit=False)[0], 0)
        finally:
            os.chdir(cwd)

    def test_atomic_pending_state_blocks_launch_on_write_error(self):
        def fail_pending(path, receipt):
            if receipt["status"] == "pending":
                raise OSError("injected state write failure")
            write_json_atomic(path, receipt)
        with patch("mcuops.flash.write_json_atomic", side_effect=fail_pending):
            code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (1, "flash_io_error"))
        self.assertEqual(self.calls, [["--version"]])

    def test_duplicate_or_wrong_usb_devices_are_not_inferred_from_vid_pid(self):
        self.devices.append(dict(DEVICE, usb_serial="FIXTURE002", pnp_instance_id=PNP_ID + "1"))
        code, result = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(result["flash"]["probe"]["usb_matches"], [PNP_ID])

    def test_raw_serial_with_space_is_distinct_from_pnp_tail_and_case(self):
        self.devices[0].update(usb_serial="Fixt 001", pnp_instance_id=PNP_ID.replace("FIXTURE001", "FIXT_001"))
        for wrong in ("Fixt_001", "FIXT 001", "fixt 001"):
            self.assertEqual(self.cli("--probe", "--probe-serial", wrong)[1]["error"]["code"], "probe_not_unique")
        self.plan([line.replace("FIXTURE001", "Fixt 001") for line in OK[:5]], probe=True, serial="Fixt 001")
        code, result = self.cli("--probe", "--probe-serial", "Fixt 001")
        self.assertEqual(code, 0, result)
        data = result["flash"]["probe"]
        self.assertEqual((data["usb_serial"], data["reported_serial"], data["pnp_instance_id"]),
                         ("Fixt 001", "Fixt 001", self.devices[0]["pnp_instance_id"]))

    def test_tcl_metacharacters_are_rejected_in_serial(self):
        for char in (";", "\n", "\r", "\0", "\t", "{", "}", "[", "]", "$", "\\", '"', "'",
                     chr(96), "/", ":", "#", "\u00a0"):
            with self.subTest(char=char):
                candidate = "Fixt" + char + "001"
                self.assertEqual(self.cli("--probe", "--probe-serial", candidate)[0], 2)
                with self.assertRaises(flash.ConfigurationError):
                    openocd.make_session(dict(DEVICE, usb_serial=candidate))
        self.assertEqual(self.calls, [])

    def test_write_rejects_an_unapproved_pnp_instance_even_with_same_serial(self):
        self.devices[0]["pnp_instance_id"] = PNP_ID + "1"
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (3, "probe_instance_denied"))
        self.assertEqual(self.calls, [["--version"]])

    def test_openocd_serial_mismatch_or_absence_stops_before_write(self):
        for report in ([], ["Info : CMSIS-DAP: Serial# = fixture001"],
                       ["Info : CMSIS-DAP: Serial# = FIXTURE001 "], [OK[2], OK[2]]):
            self.plan([*OK[:2], *report, "MCUOPS FAILED adapter_gate"], code=1)
            code, result = self.cli()
            self.assertEqual((code, result["stage_failed"]), (5, "probe"), result)
            self.assertEqual(result["flash"]["phases"]["write"], "skipped")
            self.assertFalse(result["flash"]["hardware_may_be_partial"])

    def approved_fixture_build(self):
        self.dll = self.binary.with_name("libhidapi-0.dll")
        self.dll.write_bytes(b"fixture hid library")
        configs = {name: sha256_file(self.scripts / name) for name in openocd.CONFIGS}
        return patch.multiple(openocd, VERIFIED_HID_EXE=sha256_file(self.binary),
                              VERIFIED_HID_DLL=sha256_file(self.dll), VERIFIED_HID_CONFIGS=configs)

    def test_verified_hid_records_matched_and_missing_protocol_evidence(self):
        with self.approved_fixture_build():
            for status, lines in (("matched", OK), ("missing", [*OK[:2], *OK[3:]])):
                self.plan(lines, version=openocd.VERIFIED_HID_VERSION, allow_missing_report=True)
                code, result = self.cli()
                self.assertEqual((code, result["status"]), (0, "ok"), result)
                probe = result["flash"]["probe"]
                self.assertEqual(probe["protocol_serial_status"], status)
                self.assertEqual(probe["reported_serial"], "FIXTURE001" if status == "matched" else None)
                self.assertEqual(probe["compatibility_rule_applied"], status == "missing")
                self.assertEqual(probe["usb_selection"]["adapter_serial"], "FIXTURE001")
                self.assertTrue(probe["usb_selection"]["connection_verified"])
                self.assertEqual(probe["identity_gate"]["status"], "passed")
                self.assertEqual(probe["hid_compatibility_rule"], openocd.VERIFIED_HID_RULE)

    def test_verified_hid_rejects_protocol_mismatch_duplicates_and_missing_target_uid_match(self):
        with self.approved_fixture_build():
            for reports, status in ((["Info : CMSIS-DAP: Serial# = wrong"], "mismatch"),
                                    ([OK[2], OK[2]], "ambiguous"),
                                    (["Info : CMSIS-DAP: Serial# garbage"], "mismatch")):
                self.plan([*OK[:2], *reports, "MCUOPS FAILED adapter_gate"], code=1,
                          version=openocd.VERIFIED_HID_VERSION, allow_missing_report=True)
                code, result = self.cli()
                self.assertEqual((code, result["flash"]["probe"]["protocol_serial_status"]), (5, status))
                self.assertFalse(result["flash"]["probe"]["compatibility_rule_applied"])
                self.assertTrue(result["flash"]["probe"]["usb_selection"]["connection_verified"])
            self.plan([*OK[:2], f"MCUOPS TARGET 20036410 411fc231 128 {'1' * 24}",
                       "MCUOPS PROBE_OK", "MCUOPS FAILED target_gate"], code=1,
                      version=openocd.VERIFIED_HID_VERSION, allow_missing_report=True)
            code, result = self.cli()
            self.assertEqual((code, result["flash"]["probe"]["identity_gate"]["status"]), (5, "blocked"))
            self.assertEqual(result["flash"]["phases"]["write"], "skipped")

    def test_same_version_changed_binary_or_dll_and_bulk_keep_strict_report_requirement(self):
        with self.approved_fixture_build():
            original = self.binary.read_bytes()
            for change in ("exe", "dll", "bulk"):
                with self.subTest(change=change):
                    if change == "exe":
                        self.binary.write_bytes(b"different executable, same banner")
                    elif change == "dll":
                        self.binary.write_bytes(original)
                        self.dll.write_bytes(b"changed backend library")
                    else:
                        self.dll.write_bytes(b"fixture hid library")
                        self.devices[0]["backend"] = "usb_bulk"
                    self.plan([*OK[:2], "MCUOPS FAILED adapter_gate"], code=1,
                              version=openocd.VERIFIED_HID_VERSION, backend=self.devices[0]["backend"])
                    code, result = self.cli()
                    self.assertEqual(code, 5, result)
                    probe = result["flash"]["probe"]
                    self.assertIsNone(probe["hid_compatibility_rule"])
                    self.assertIsNone(probe["reported_serial"])
                    self.assertEqual(probe["protocol_serial_status"], "missing")

    def test_missing_serial_and_unproven_hid_uniqueness_cannot_enable_exception(self):
        with self.assertRaises(flash.ConfigurationError):
            openocd.make_session(dict(DEVICE, usb_serial=""), allow_missing_report=True)
        for count in (0, 2):
            with self.assertRaises(flash.ConfigurationError):
                openocd.make_session(dict(DEVICE, hid_candidate_count=count), allow_missing_report=True)

    def test_verified_tool_without_connection_evidence_cannot_report_success(self):
        with self.approved_fixture_build():
            self.plan([*OK[:2], *OK[3:]], version=openocd.VERIFIED_HID_VERSION,
                      allow_missing_report=True, omit_usb_marker=True)
            code, result = self.cli()
        self.assertEqual((code, result["status"]), (5, "unverified"))
        probe = result["flash"]["probe"]
        self.assertFalse(probe["usb_selection"]["connection_verified"])
        self.assertFalse(probe["compatibility_rule_applied"])
        self.assertEqual(probe["identity_gate"]["status"], "blocked")

    def test_failure_to_publish_final_receipt_leaves_uncertain_pending_evidence(self):
        def fail_final(path, receipt):
            if receipt["status"] != "pending":
                raise OSError("injected final replace failure")
            write_json_atomic(path, receipt)
        with patch("mcuops.flash.write_json_atomic", side_effect=fail_final):
            code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (1, "flash_receipt_write_failed"))
        path = self.state / "flash-runs" / result["run_id"] / "flash-receipt.json"
        pending = json.loads(path.read_bytes())
        self.assertEqual(pending["status"], "pending")
        self.assertTrue(pending["hardware_may_be_partial"])
