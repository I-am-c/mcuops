import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mcuops import doctor, flash, openocd, serial_io
from mcuops.cli import main
from mcuops.process import ProcessResult
from mcuops.result import ExitCode, Status
from mcuops.state import sha256_file, write_json_atomic
from mcuops.verify import _failure


@unittest.skipUnless(os.name == "nt", "Windows tool and USB diagnostics")
class DoctorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.project = self.workspace / "Test.uvprojx"
        self.project.write_text("""<Project><Targets><Target><TargetName>Debug</TargetName>
<ToolsetName>ARM-ADS</ToolsetName><uAC6>0</uAC6><TargetOption><TargetCommonOption>
<Device>STM32F103C8</Device><Cpu>IROM(0x08000000,0x10000)</Cpu>
<OutputDirectory>BUILD</OutputDirectory><OutputName>fixture</OutputName><CreateHexFile>1</CreateHexFile>
</TargetCommonOption></TargetOption></Target></Targets></Project>""", encoding="ascii")
        self.home = root / "home"
        self.pp = self.home / ".mcuops/policy.json"
        self.pp.parent.mkdir(parents=True)
        self.binary = root / "OpenOCD/bin/openocd.exe"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"harmless version fixture")
        self.dll = self.binary.with_name("libhidapi-0.dll")
        self.dll.write_bytes(b"harmless dependency")
        for item in openocd.CONFIGS:
            file = self.binary.parent.parent / "share/openocd/scripts" / item
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("# fixture", encoding="ascii")
        self.uv4 = root / "MDK/UV4/UV4.exe"
        compiler = root / "MDK/ARM/ARMCC/bin/armcc.exe"
        compiler.parent.mkdir(parents=True)
        self.uv4.parent.mkdir()
        compiler.touch()
        self.uv4.touch()
        self.profile = {"probe_serial": "FIXTURE001", "probe_usb_instance": r"USB\VID_0D28&PID_0204\FIXTURE001",
                        "chip_uid": "1234567890abcdef00000001", "flash_start": 0x08000000, "flash_end": 0x08000400}
        self.probes = [{"pnp_instance_id": self.profile["probe_usb_instance"], "usb_serial": "FIXTURE001",
                        "vid": 0x0d28, "pid": 0x0204, "backend": "hid"}]
        self.ports = [{"port": "COM7", "vid": 6790, "pid": 29987, "serial_number": None, "location": "1-2",
                       "hwid": "fixture"}]
        self.policy = {"openocd_executable": str(self.binary)}
        write_json_atomic(self.pp, self.policy)
        self.query = ProcessResult("ok", 0, stderr=f"Open On-Chip Debugger {openocd.VERIFIED_HID_VERSION}\n")

    def run_doctor(self, *extra, tools=True):
        out, stderr = io.StringIO(), io.StringIO()
        use_tools = ["--mdk-uv4", str(self.uv4)] if tools else []
        with (
            patch.dict(os.environ, {"PATH": ""}),
            patch("mcuops.config.Path.home", return_value=self.home),
            patch("mcuops.doctor.windows_usb.inventory", return_value=(self.probes, ProcessResult("ok", 0))) as usb,
            patch("mcuops.doctor.serial_io.enumerate_ports", return_value=self.ports) as ports,
            patch("mcuops.doctor.serial_io.serial.Serial", side_effect=AssertionError("real COM open")),
            patch("mcuops.doctor.flash.flash_command", side_effect=AssertionError("unexpected flash")),
            patch("mcuops.doctor.keil.build_command", side_effect=AssertionError("unexpected build")),
            patch("mcuops.doctor.openocd.stage_configs", side_effect=AssertionError("unexpected staging")),
            patch("mcuops.openocd.VERIFIED_HID_EXE", sha256_file(self.binary)),
            patch("mcuops.openocd.VERIFIED_HID_DLL", sha256_file(self.dll)),
            patch("mcuops.doctor.keil.executable_version", return_value=None),
            patch("mcuops.doctor.run_process", return_value=self.query) as process,
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(stderr),
        ):
            code = main(["doctor", "--workspace", str(self.workspace), "--json", *use_tools, *extra])
        self.process, self.usb, self.enumerate = process, usb, ports
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        return code, json.loads(out.getvalue())

    def test_normal_static_diagnosis_and_no_hardware_side_effects(self):
        before = sha256_file(self.pp)
        code, value = self.run_doctor()
        self.assertEqual((code, value["status"], value["command"]), (0, "ok", "doctor"))
        self.assertIsNone(value["stage_failed"])
        self.assertEqual(value["artifacts"], [])
        self.assertFalse(value["doctor"]["hardware_exercised"])
        checks = value["doctor"]["checks"]
        self.assertEqual(checks["keil_c51"]["status"], "missing")
        self.assertEqual(checks["armcc5"]["installations"][0]["version_status"], "unknown")
        self.assertEqual(checks["openocd_version"]["status"], "available")
        self.assertEqual(checks["cmsis_dap"]["devices"], self.probes)
        self.assertEqual(checks["serial_ports"]["devices"], self.ports)
        cap = value["doctor"]["capabilities"]
        self.assertEqual({k: v["status"] for k, v in cap.items()},
                         {"build": "available", "flash": "unauthorized", "serial": "available", "verify": "unauthorized"})
        self.assertEqual(self.process.call_args.args[0], [str(self.binary), "--version"])
        self.assertEqual(self.process.call_args.kwargs["timeout"], 5)
        self.usb.assert_called_once()
        self.enumerate.assert_called_once_with()
        self.assertEqual(sha256_file(self.pp), before)
        self.assertEqual(sorted(p.name for p in self.workspace.iterdir()), ["Test.uvprojx"])

    def test_missing_tools_and_devices_do_not_overwrite_other_capabilities(self):
        self.probes, self.ports = [], []
        write_json_atomic(self.pp, {})
        code, result = self.run_doctor()
        self.assertEqual(code, 0)
        checks = result["doctor"]["checks"]
        self.assertEqual((checks["cmsis_dap"]["status"], checks["serial_ports"]["status"],
                          checks["openocd"]["status"]), ("missing", "missing", "missing"))
        self.assertEqual(result["doctor"]["capabilities"]["build"]["status"], "available")
        self.process.assert_not_called()
        code, result = self.run_doctor(tools=False)
        self.assertEqual((code, result["doctor"]["capabilities"]["build"]["status"]), (0, "missing"))

    def test_untrusted_project_local_openocd_is_never_executed(self):
        risky = self.workspace / "openocd.exe"
        risky.write_bytes(b"fixture")
        write_json_atomic(self.pp, {"openocd_executable": str(risky)})
        code, result = self.run_doctor()
        self.assertEqual((code, result["doctor"]["checks"]["openocd"]["reason"]), (0, "openocd_path_untrusted"))
        self.process.assert_not_called()

    def test_unrecognized_binary_even_if_approved_is_not_executed(self):
        with patch("mcuops.doctor.sha256_file", return_value="unknown"):
            code, result = self.run_doctor()
        version = result["doctor"]["checks"]["openocd_version"]
        self.assertEqual((code, version["status"], version["version"]), (0, "unverified", None))
        self.process.assert_not_called()

    def test_openocd_version_failure_or_timeout_reports_failed_check(self):
        for process, reason in ((ProcessResult("nonzero_exit", 1), "openocd_version_failed"),
                                (ProcessResult("timeout"), "openocd_version_timeout"),
                                (ProcessResult("ok", 0, stdout="unexpected version"), "openocd_version_failed")):
            with self.subTest(process=process):
                self.query = process
                code, result = self.run_doctor()
                self.assertEqual((code, result["doctor"]["checks"]["openocd_version"]["reason"]), (1, reason))
                self.assertEqual(result["doctor"]["capabilities"]["build"]["status"], "available")

    def test_invalid_workspace_project_and_policy(self):
        code, result = self.run_doctor("--workspace", str(self.workspace / "absent"))
        self.assertEqual((code, result["doctor"]["checks"]["project"]["reason"]), (2, "workspace_invalid"))
        self.project.write_bytes(b"<broken")
        code, result = self.run_doctor()
        self.assertEqual((code, result["doctor"]["checks"]["project"]["reason"]), (2, "project_invalid"))
        self.pp.write_bytes(b"broken")
        code, result = self.run_doctor()
        self.assertEqual((code, result["doctor"]["checks"]["policy"]["reason"]), (2, "policy_invalid"))
        self.assertEqual(result["doctor"]["capabilities"]["serial"]["status"], "available")
        self.process.assert_not_called()

    def test_invalid_project_configuration_and_uv4_argument(self):
        write_json_atomic(self.workspace / "mcuops.json", {"hardware_write": ["fixture"]})
        code, result = self.run_doctor("--c51-uv4", "relative.exe")
        self.assertEqual(code, 2)
        self.assertEqual(result["doctor"]["checks"]["project"]["reason"], "workspace_config_invalid")
        self.assertEqual(result["doctor"]["checks"]["keil_c51"]["reason"], "invalid_uv4_path")

    def test_authorized_hardware_remains_unverified_and_verify_needs_no_previous_receipt(self):
        write_json_atomic(self.workspace / "mcuops.json", {"hardware_target": "bench"})
        grant = {k: self.ports[0][k] for k in ("port", "vid", "pid", "serial_number", "location")}
        grant["scope"] = {"protocol": "ping_nonce_v1"}
        write_json_atomic(self.pp, {**self.policy, "hardware_write": ["bench"], "openocd_targets": {"bench": self.profile},
                                    "serial_send": [grant]})
        code, result = self.run_doctor()
        self.assertEqual(code, 0)
        caps = result["doctor"]["capabilities"]
        self.assertEqual(caps["flash"]["checks"]["build_receipt"], "unverified")
        self.assertNotIn("build_receipt", caps["verify"]["checks"])
        self.assertEqual(caps["verify"]["reason"], "live_verify_unverified")
        self.assertEqual(caps["flash"]["status"], "unverified")
        self.assertEqual(caps["verify"]["status"], "unverified")

    def test_pyserial_missing_is_reported_without_enumeration(self):
        with patch("mcuops.serial_io.list_ports", None):
            code, result = self.run_doctor()
        self.assertEqual((code, result["doctor"]["capabilities"]["serial"]["status"]), (0, "missing"))
        self.enumerate.assert_not_called()

    def test_enabled_hooks_require_review_for_build_and_preclude_verify(self):
        xml = self.project.read_text(encoding="ascii").replace(
            "</TargetCommonOption>", "<RunUserProg1>1</RunUserProg1></TargetCommonOption>")
        self.project.write_text(xml, encoding="ascii")
        code, result = self.run_doctor()
        capabilities = result["doctor"]["capabilities"]
        self.assertEqual((code, capabilities["build"]["status"], capabilities["verify"]["status"]),
                         (0, "unauthorized", "unsupported"))

    def test_inventory_failure_is_diagnostic_failure(self):
        self.probes = None
        code, result = self.run_doctor()
        self.assertEqual((code, result["doctor"]["checks"]["cmsis_dap"]["reason"]), (1, "usb_inventory_failed"))
        self.assertEqual(result["doctor"]["capabilities"]["serial"]["status"], "available")


class VerifyFlashRefusedTests(unittest.TestCase):
    def test_flash_refused_preserves_exit_status_and_error(self):
        for status, code in ((Status.UNVERIFIED, ExitCode.FLASH), (Status.BLOCKED, ExitCode.BLOCKED)):
            exc = flash.FlashRefused("address", "firmware_outside_range", "Exact gate reason.",
                                     status=status, exit_code=code)
            failure = _failure(exc, "preflight")
            self.assertEqual((failure.code, failure.status, failure.error),
                             (code, status, {"code": "firmware_outside_range", "message": "Exact gate reason."}))
