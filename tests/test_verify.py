import contextlib
import errno
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from mcuops import flash, keil, serial_io
from mcuops.cli import main
from mcuops.config import CHALLENGE_PROTOCOL, ConfigurationError, load_user_policy
from mcuops.keil_receipt import load_index, save_index
from mcuops.process import ProcessResult, run_process
from mcuops.state import WorkspaceBusy, workspace_lock, write_json_atomic
from mcuops.verify import Response

import test_flash as flash_fixture
from test_serial_io import device


NONCE = "1a" * 16
REQUEST = f"PING {NONCE}\n".encode()
RESPONSE = f"PONG {NONCE}\r\n".encode()
DEVICE_SCOPE = {"protocol": CHALLENGE_PROTOCOL}


class ResponseTests(unittest.TestCase):
    def test_complete_split_line_with_heartbeat_and_old_response(self):
        parser = Response(NONCE)
        self.assertFalse(parser.feed(b"TICK 0000000001\r\nPONG\r\nPONG " + b"2" * 32 + b"\r\n"))
        self.assertFalse(parser.feed(RESPONSE[:8]))
        self.assertFalse(parser.feed(RESPONSE[8:-1]))
        self.assertTrue(parser.feed(RESPONSE[-1:]))

    def test_substring_lf_only_truncation_and_overlong_line_do_not_match(self):
        for incoming in (b"x" + RESPONSE, RESPONSE.replace(b"\r", b""), RESPONSE[:-1],
                         b"x" * 150 + RESPONSE, RESPONSE[:-2] + b"extra\r\n"):
            with self.subTest(incoming=incoming):
                parser = Response(NONCE)
                self.assertFalse(parser.feed(incoming))
        parser = Response(NONCE)
        self.assertTrue(parser.feed(b"x" * 150 + b"\n" + RESPONSE))


@unittest.skipUnless(os.name == "nt", "Windows MCUOps workflow integration")
class VerifyTests(unittest.TestCase):
    publish_build = flash_fixture.FlashTests.publish_build
    plan = flash_fixture.FlashTests.plan
    execute_flash = flash_fixture.FlashTests.execute

    def setUp(self):
        flash_fixture.FlashTests.setUp(self)
        self.legacy_id = self.build_id
        self.uv4 = self.root / "UV4.exe"
        self.uv4.write_bytes(b"harmless fixture")
        self.ports = [device()]
        self.events = []
        self.reply = RESPONSE
        self.rx = bytearray()
        self.after_open = None
        self.after_version = None
        self.after_flash = None
        self.open_error = None
        self.read_error = None
        self.fragments = []
        self.grant(DEVICE_SCOPE)
        self.plan_build()

    def grant(self, scope):
        info = self.ports[0]
        grant = {"port": info.device, "vid": info.vid, "pid": info.pid,
                 "serial_number": info.serial_number, "location": info.location}
        if scope is not None:
            grant["scope"] = scope
        self.policy["serial_send"] = [grant]
        write_json_atomic(self.policy_file, self.policy)

    def revoke(self):
        self.policy["serial_send"] = []
        write_json_atomic(self.policy_file, self.policy)

    def plan_build(self, errors=0):
        log = "\n".join(["*** Using Compiler 'V5.06 update 6 (build 750)'", "Build target 'Debug'",
                         "linking...", "Program Size: Code=2 RO-data=0 RW-data=0 ZI-data=0",
                         "FromELF: creating hex file...", f'"BUILD/fixture.axf" - {errors} Error(s), 0 Warning(s).',
                         "Build Time Elapsed:  00:00:01", ""])
        files = {} if errors else {"BUILD/fixture.axf": b"\x7fELFbinary".hex(),
                                   "BUILD/fixture.hex": flash_fixture.ihex().hex()}
        (self.workspace / "fake-plan.json").write_text(
            json.dumps({"target": "Debug", "log": log, "files": files, "returncode": 2 if errors else 0}))

    def assert_locked(self):
        with self.assertRaises(WorkspaceBusy), workspace_lock(self.workspace, timeout=0):
            self.fail("Workflow must retain its workspace lock.")

    def build_runner(self, argv, **kwargs):
        self.assert_locked()
        self.events.append("build")
        self.assertEqual(argv[1], "-r")
        fake = Path(__file__).with_name("fake_uv4.py")
        return run_process([sys.executable, "-B", str(fake), *argv[1:]], **kwargs)

    def flash_runner(self, argv, **kwargs):
        self.assert_locked()
        if argv[-1] == "--version":
            self.events.append("version")
            if self.after_version:
                self.after_version()
        if argv[-1] == "session.tcl":
            self.events.append("flash")
            self.assertIn("open", self.events)
        result = self.execute_flash(argv, **kwargs)
        if argv[-1] == "session.tcl" and self.after_flash:
            self.after_flash()
        return result

    @contextlib.contextmanager
    def open_port(self, name, baud):
        self.assert_locked()
        self.assertEqual((name, baud), ("COM7", 115200))
        self.events.append("open")
        if self.open_error:
            raise self.open_error
        try:
            if self.after_open:
                self.after_open()
            yield self
        finally:
            self.events.append("close")

    @property
    def in_waiting(self):
        return len(self.rx)

    def read(self, size):
        if self.read_error:
            raise self.read_error
        if not self.rx:
            import time
            time.sleep(self.timeout)
        count = min(size, self.fragments.pop(0)) if self.fragments else size
        data = bytes(self.rx[:count])
        del self.rx[:count]
        return data

    def write(self, payload):
        self.assert_locked()
        self.events.append("send")
        self.assertEqual(payload, REQUEST)
        self.assertLess(self.events.index("flash"), self.events.index("send"))
        self.rx += self.reply
        return len(payload)

    def cli(self, *args):
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            patch("mcuops.config.Path.home", return_value=self.policy_file.parent.parent),
            patch("mcuops.serial_io.list_ports.comports", side_effect=lambda: self.ports),
            patch("mcuops.serial_io.open_serial", side_effect=self.open_port),
            patch("mcuops.serial_io.serial.Serial", side_effect=AssertionError("No real serial access")),
            patch("mcuops.keil.run_process", side_effect=self.build_runner),
            patch("mcuops.flash.run_process", side_effect=self.flash_runner),
            patch("mcuops.windows_usb.inventory", return_value=(self.devices, ProcessResult("ok", 0))),
            patch("mcuops.verify.secrets.token_hex", return_value=NONCE) as token
        ):
            code = main(["verify", "--workspace", str(self.workspace), "--uv4", str(self.uv4),
                         "--port", "COM7", "--baudrate", "115200", "--response-timeout", "0.08", "--json", *args])
        if "build" in self.events:
            token.assert_called_once_with(16)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        return code, json.loads(output.getvalue())

    def test_complete_pipeline_real_receipts_single_lock_and_raw_evidence(self):
        self.reply = b"TICK 1\r\n" + RESPONSE
        self.fragments = [2, 5, 9]
        code, out = self.cli()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.events, ["build", "open", "version", "flash", "send", "close"])
        r = out["verify"]
        self.assertEqual(r, json.loads(Path(out["receipt"]).read_bytes()))
        self.assertNotEqual(r["build"]["build_id"], self.legacy_id)
        f = json.loads(Path(r["flash"]["receipt"]).read_bytes())
        self.assertEqual(f["build_id"], r["build"]["build_id"])
        self.assertEqual(f["firmware_sha256"], r["build"]["firmware_sha256"])
        self.assertEqual(f["build_receipt_sha256"], r["build"]["receipt_sha256"])
        self.assertEqual(r["assertion"]["response"], RESPONSE.decode())
        self.assertTrue(r["function_verified"])
        self.assertEqual(r["assertion"]["freshness"], "nonce_matched")
        evidence = r["serial"]["raw"]
        raw = Path(evidence["path"]).read_bytes()
        self.assertEqual((raw, sha256(raw).hexdigest()), (self.reply, evidence["sha256"]))
        with workspace_lock(self.workspace, timeout=0):
            pass

    def test_failed_build_never_opens_or_flashes(self):
        self.plan_build(errors=1)
        code, result = self.cli()
        self.assertEqual((code, result["stage_failed"], self.events), (4, "build", ["build"]))

    def test_serial_open_failure_never_flashes(self):
        self.open_error = OSError(errno.EBUSY, "busy")
        code, result = self.cli()
        self.assertEqual((code, result["stage_failed"], self.events), (6, "serial_open", ["build", "open"]))

    def test_flash_failure_in_write_verify_or_reset_never_sends(self):
        for stage, lines in (("write", flash_fixture.OK[:7]), ("verify", flash_fixture.OK[:9]),
                             ("reset", flash_fixture.OK[:-1])):
            with self.subTest(stage=stage):
                self.events.clear()
                self.plan([*lines, f"MCUOPS FAILED {stage}"], code=1)
                code, result = self.cli()
                self.assertEqual((code, result["verify"]["flash"]["stage_failed"]), (5, stage), result)
                self.assertNotIn("send", self.events)
                self.assertEqual(self.events[-1], "close")

    def test_wrong_latest_build_cannot_dispatch(self):
        self.after_open = self.publish_build
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (3, "build_receipt_untrusted"))
        self.assertNotIn("version", self.events)
        self.assertNotIn("flash", self.events)

    def test_index_invalidated_before_dispatch_cannot_flash(self):
        def invalidate():
            entries = load_index(self.state)
            entries[self.key]["status"] = "failed"
            save_index(self.state, entries)
        self.after_version = invalidate
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (3, "build_receipt_untrusted"))
        self.assertNotIn("flash", self.events)
        self.assertFalse(result["verify"]["hardware_may_be_partial"])

    def test_legacy_scope_fixed_payload_or_no_grant_blocks_workflow(self):
        for scope in (None, {"hex": REQUEST.hex()}, False):
            with self.subTest(scope=scope):
                self.grant(scope) if scope is not False else self.revoke()
                code, result = self.cli()
                self.assertEqual((code, result["stage_failed"], self.events), (3, "preflight", []))

    def test_revocation_during_flash_preflight_blocks_hardware(self):
        self.after_version = self.revoke
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (3, "serial_send_denied"))
        self.assertNotIn("flash", self.events)

    def test_revocation_after_flash_blocks_challenge(self):
        self.after_flash = self.revoke
        code, result = self.cli()
        self.assertEqual((code, result["stage_failed"]), (3, "challenge_send"))
        self.assertEqual(result["verify"]["flash"]["phases"]["reset"], "ok")
        self.assertNotIn("send", self.events)

    def test_no_data_wrong_old_nonce_and_truncated_response(self):
        for reply in (b"", b"PONG\r\nPONG " + b"2" * 32 + b"\r\n", RESPONSE[:-1]):
            self.events.clear()
            self.reply = reply
            code, result = self.cli()
            self.assertEqual((code, result["status"], result["stage_failed"]), (6, "timeout", "challenge_receive"))
            self.assertFalse(result["verify"]["function_verified"])
            self.assertEqual(result["verify"]["serial"]["received_bytes"], len(reply))

    def test_device_disconnect_closes_and_releases_lock(self):
        self.read_error = OSError(errno.ENODEV, "gone")
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (6, "serial_disconnected"))
        self.assertEqual(self.events[-1], "close")
        with workspace_lock(self.workspace, timeout=0):
            pass

    def test_evidence_write_failure_never_reports_verified(self):
        with patch("mcuops.serial_io.save_capture", side_effect=OSError("disk full")):
            code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (1, "verify_evidence_failed"))
        self.assertFalse(result["verify"]["function_verified"])
        self.assertEqual(self.events[-1], "close")
        self.assertTrue(result["verify"]["assertion"]["matched"])

    def test_scoped_manual_send_payload_validation_and_legacy_shadowing(self):
        self.policy["serial_send"].append({k: v for k, v in self.policy["serial_send"][0].items() if k != "scope"})
        write_json_atomic(self.policy_file, self.policy)
        with patch("mcuops.config.Path.home", return_value=self.policy_file.parent.parent), \
                patch("mcuops.serial_io.list_ports.comports", return_value=self.ports):
            ports = serial_io.enumerate_ports()
            for invalid in (b"PING\n", b"PING " + b"A" * 32 + b"\n", REQUEST + b"\n", REQUEST[:-1]):
                with self.assertRaises(serial_io.SerialFailure):
                    serial_io.require_send(ports[0], ports, invalid)
            self.assertEqual(serial_io.require_send(ports[0], ports, REQUEST), DEVICE_SCOPE)
            self.grant({"hex": "4142"})
            self.assertEqual(serial_io.require_send(ports[0], ports, b"AB"), {"hex": "4142"})
            with self.assertRaises(serial_io.SerialFailure):
                serial_io.require_send(ports[0], ports, b"A")
            self.grant({"hex": "0"})
            with self.assertRaises(ConfigurationError):
                load_user_policy()

    def test_lock_contention_cannot_start_build(self):
        with workspace_lock(self.workspace, timeout=0), patch("mcuops.keil.LOCK_TIMEOUT", 0.02):
            code, result = self.cli()
        self.assertEqual((code, result["error"]["code"], self.events), (3, "workspace_busy", []))

    def test_final_receipt_failure_is_not_success(self):
        def fail_final(path, receipt):
            if receipt["status"] != "pending":
                raise OSError("could not commit")
            write_json_atomic(path, receipt)
        with patch("mcuops.verify.write_json_atomic", side_effect=fail_final):
            code, result = self.cli()
        self.assertEqual((code, result["error"]["code"]), (1, "verify_receipt_write_failed"))
        self.assertFalse(result["verify"]["function_verified"])
        pending = json.loads(Path(result["receipt"]).read_bytes())
        self.assertEqual(pending["status"], "pending")
        self.assertTrue(pending["hardware_may_be_partial"])
        self.assertEqual(self.events[-1], "close")

    def test_external_build_hook_denied_before_dispatch(self):
        text = self.project.read_text()
        self.project.write_text(text.replace("<OutputDirectory>", "<BeforeMake><RunUserProg1>1</RunUserProg1>"
                                                               "<UserProg1Name>fixture</UserProg1Name></BeforeMake>"
                                                               "<OutputDirectory>"))
        code, result = self.cli()
        self.assertEqual((code, result["error"]["code"], self.events), (3, "verify_build_hooks_blocked", []))

    def test_shared_deadline_blocks_late_flash_dispatch(self):
        from mcuops.state import time_left

        def limit(deadline, maximum):
            self.assertIsNotNone(deadline)
            if maximum == 60:
                raise TimeoutError("fixture deadline elapsed")
            return time_left(deadline, maximum)

        with patch("mcuops.flash.time_left", side_effect=limit):
            code, result = self.cli()
        self.assertEqual((code, result["status"], result["stage_failed"]), (5, "timeout", "flash"))
        self.assertNotIn("flash", self.events)
        self.assertNotIn("send", self.events)
        self.assertEqual(self.events[-1], "close")
