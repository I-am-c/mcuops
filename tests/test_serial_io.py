import contextlib
import errno
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import serial
from mcuops.cli import main
from mcuops.serial_io import collect


def device(port="COM7", serial_number="UART-007", location="1-3"):
    return SimpleNamespace(device=port, vid=0x1a86, pid=0x7523, serial_number=serial_number,
                           location=location, hwid="USB VID:PID=1A86:7523", description="Fixture adapter",
                           product="USB UART", manufacturer="Fixture", interface=None)


class FakeSerial:
    def __init__(self, clock):
        self.clock = clock
        self.port = None
        self.pending = bytearray()
        self.read_error = None
        self.open_error = None
        self.close_error = None
        self.write_error = None
        self.written = []
        self.timeouts = []
        self.open_count = self.close_count = 0

    @property
    def in_waiting(self):
        return len(self.pending)

    def open(self):
        self.open_count += 1
        assert self.dtr is False and self.rts is False
        if self.open_error:
            raise self.open_error

    def close(self):
        self.close_count += 1
        if self.close_error:
            raise self.close_error

    def write(self, payload):
        self.written.append(payload)
        if self.write_error:
            raise self.write_error
        return len(payload)

    def read(self, size):
        self.timeouts.append(self.timeout)
        if not self.pending and self.read_error:
            raise self.read_error
        if not self.pending:
            self.clock.now += self.timeout
        result = bytes(self.pending[:size])
        del self.pending[:size]
        return result


class SerialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.home = self.workspace / "home"
        self.policy = self.home / ".mcuops" / "policy.json"
        self.policy.parent.mkdir(parents=True)
        self.devices = [device()]
        self.clock = SimpleNamespace(now=1.0)
        self.link = FakeSerial(self.clock)

    def invoke(self, *options, inventory=None, json_output=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        options = list(options)
        if "--list" not in options:
            options.extend(["--workspace", str(self.workspace)])
        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            patch("mcuops.config.Path.home", return_value=self.home),
            patch("mcuops.serial_io.list_ports.comports", side_effect=inventory or (lambda: self.devices)),
            patch("mcuops.serial_io.serial.Serial", return_value=self.link) as self.factory,
            patch("mcuops.serial_io.monotonic", side_effect=lambda: self.clock.now),
            patch("mcuops.result.monotonic", side_effect=lambda: self.clock.now),
            patch("mcuops.cli.monotonic", side_effect=lambda: self.clock.now),
        ):
            code = main(["serial", *options, *(["--json"] if json_output else [])])
        if not json_output:
            return code, stdout.getvalue(), stderr.getvalue()
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        return code, json.loads(stdout.getvalue())

    def session(self, *options, **kwargs):
        return self.invoke("--port", "COM7", "--baudrate", "115200", *options, **kwargs)

    def grant(self, **override):
        port = self.devices[0]
        grant = {"port": port.device, **{k: getattr(port, k)
                                       for k in ("vid", "pid", "serial_number", "location")}}
        self.policy.write_text(json.dumps({"serial_send": [dict(grant, **override)]}), encoding="utf-8")

    def test_list_metadata_without_open_and_missing_usb_serial(self):
        self.devices += [device("COM8", None, "1-4")]
        code, result = self.invoke("--list")
        self.assertEqual((code, result["serial"]["completion_reason"]), (0, "enumerated"))
        first, second = result["serial"]["ports"]
        self.assertEqual((first["port"], first["vid"], first["pid"], first["serial_number"]),
                         ("COM7", 0x1a86, 0x7523, "UART-007"))
        self.assertEqual((second["port"], second["serial_number"], second["location"]), ("COM8", None, "1-4"))
        self.factory.assert_not_called()

    def test_empty_list_and_missing_device(self):
        self.devices.clear()
        self.assertEqual(self.invoke("--list")[1]["serial"]["completion_reason"], "no_devices")
        code, outcome = self.session()
        self.assertEqual((code, outcome["error"]["code"]), (6, "no_serial_devices"))
        self.factory.assert_not_called()

    def test_port_is_never_auto_selected(self):
        code, result = self.invoke("--baudrate", "115200")
        self.assertEqual((code, result["error"]["code"]), (2, "serial_port_required"))
        self.devices.append(device("COM8"))
        code, result = self.invoke("--baudrate", "115200")
        self.assertEqual((code, result["error"]["code"]), (2, "serial_port_ambiguous"))
        self.factory.assert_not_called()

    def test_open_failure_busy_and_permission(self):
        for error, expected in ((serial.SerialException("cannot configure"), "serial_open_failed"),
                                (OSError(errno.EBUSY, "busy"), "serial_port_busy"),
                                (PermissionError(errno.EACCES, "permission"), "serial_permission_denied")):
            with self.subTest(expected=expected):
                self.link.open_error = error
                code, result = self.session()
                self.assertEqual((code, result["error"]["code"]), (6, expected))
                self.assertTrue(result["serial"]["control_line_side_effects_possible"])
                self.assertFalse(result["serial"]["opened"])
        self.assertEqual(self.link.close_count, 3)

    def test_window_access_denied_does_not_claim_known_busy(self):
        error = serial.SerialException("could not open port 'COM7': PermissionError(13, 'denied', None, 5)")
        self.link.open_error = error
        if not hasattr(OSError(), "winerror"):
            error.winerror = 5
        code, result = self.session()
        self.assertEqual((code, result["error"]["code"]), (6, "serial_access_denied_or_busy"))

    def test_normal_receive_partial_deadline_and_raw_hash(self):
        payload = b"RUN OK\r\n"
        self.link.pending += payload
        code, result = self.session("--encoding", "utf-8")
        data = result["serial"]
        self.assertEqual((code, data["completion_reason"]), (0, "deadline_with_data"))
        self.assertEqual((data["sent_bytes"], data["received_bytes"]), (0, len(payload)))
        self.assertEqual(data["decode"], {"encoding": "utf-8", "text": payload.decode(), "status": "ok"})
        self.assertEqual(Path(data["raw"]["path"]).read_bytes(), payload)
        self.assertEqual(data["raw"]["sha256"], sha256(payload).hexdigest())
        self.assertEqual(result["artifacts"], [{"type": "serial_rx", **data["raw"]}])
        self.assertEqual(data["receive_freshness"], "unknown")
        self.assertFalse(data["function_verified"])
        self.assertEqual(self.link.written, [])
        self.assertIsNone(self.factory.call_args.kwargs["port"])
        self.assertEqual(self.link.close_count, 1)

    def test_no_data_timeout(self):
        code, result = self.session("--timeout", "0.25")
        self.assertEqual((code, result["status"]), (6, "timeout"))
        self.assertEqual(result["serial"]["completion_reason"], "no_data_timeout")
        self.assertEqual(result["artifacts"], [])
        self.assertEqual(self.link.close_count, 1)

    def test_max_bytes_leaves_excess_in_driver(self):
        self.link.pending += b"abcde"
        code, result = self.session("--max-bytes", "3")
        self.assertEqual((code, result["serial"]["completion_reason"]), (0, "byte_limit"))
        self.assertEqual(Path(result["serial"]["raw"]["path"]).read_bytes(), b"abc")
        self.assertEqual(self.link.pending, b"de")

    def test_invalid_encoding_and_binary_data(self):
        for encoding in ("wrong-codec", "base64_codec"):
            code, result = self.session("--encoding", encoding)
            self.assertEqual((code, result["stage_failed"]), (2, "prepare"))
            self.factory.assert_not_called()
        self.link.pending += b"\xff\x00"
        code, result = self.session("--encoding", "utf-8", "--max-bytes", "2")
        self.assertEqual((code, result["serial"]["decode"]["status"]), (0, "invalid_data"))
        self.assertEqual(Path(result["serial"]["raw"]["path"]).read_bytes(), b"\xff\x00")

    def test_disconnect_preserves_partial_data_and_closes(self):
        self.link.pending += b"prefix"
        self.link.read_error = OSError(errno.ENODEV, "removed")
        code, result = self.session()
        self.assertEqual((code, result["error"]["code"]), (6, "serial_disconnected"))
        self.assertEqual(result["serial"]["received_bytes"], 6)
        self.assertEqual(Path(result["serial"]["raw"]["path"]).read_bytes(), b"prefix")
        self.assertEqual(self.link.close_count, 1)

    def test_send_denied_before_open_even_with_project_grant(self):
        (self.workspace / "mcuops.json").write_text('{"serial_send":["COM7"]}', encoding="ascii")
        code, result = self.session("--send-hex", "4142")
        self.assertEqual((code, result["error"]["code"]), (3, "serial_send_denied"))
        self.factory.assert_not_called()
        self.grant(serial_number="different")
        self.assertEqual(self.session("--send-hex", "4142")[0], 3)
        self.factory.assert_not_called()

    def test_send_once_with_policy_even_without_serial_number(self):
        self.devices[0].serial_number = None
        self.grant()
        self.link.pending += b"ok"
        code, result = self.session("--send-hex", "41 42", "--max-bytes", "2")
        self.assertEqual((code, result["serial"]["sent_bytes"]), (0, 2))
        self.assertTrue(result["serial"]["send_completed"])
        self.assertEqual(self.link.written, [b"AB"])
        self.assertEqual(self.link.close_count, 1)

    def test_identity_ambiguous_or_changes_before_send(self):
        self.grant()
        clone = device("COM8")
        code, result = self.session("--send-hex", "41", inventory=lambda: self.devices + [clone])
        self.assertEqual((code, result["error"]["code"]), (3, "serial_send_denied"))
        self.factory.assert_not_called()
        inventories = iter([self.devices, [device(location="7-2")]])
        code, result = self.session("--send-hex", "41", inventory=lambda: next(inventories))
        self.assertEqual((code, result["error"]["code"]), (6, "serial_device_changed"))
        self.assertFalse(result["serial"]["send_authorized"])
        self.assertEqual(self.link.written, [])
        self.assertEqual(self.link.close_count, 1)

    def test_write_timeout_reports_unknown_transmitted_count(self):
        self.grant()
        self.link.write_error = serial.SerialTimeoutException("fixture")
        code, result = self.session("--send-hex", "41")
        self.assertEqual((code, result["status"]), (6, "timeout"))
        self.assertTrue(result["serial"]["send_attempted"])
        self.assertFalse(result["serial"]["send_completed"])
        self.assertIsNone(result["serial"]["sent_bytes"])
        self.assertEqual(self.link.close_count, 1)

    def test_monotonic_deadline_is_not_restarted(self):
        capture = bytearray()
        self.link.pending += b"A"
        with patch("mcuops.serial_io.monotonic", side_effect=lambda: self.clock.now):
            reason = collect(self.link, deadline=1.23, max_bytes=10, capture=capture)
        self.assertEqual((reason, capture), ("deadline_with_data", b"A"))
        self.assertAlmostEqual(self.clock.now, 1.23)
        self.assertAlmostEqual(self.link.timeouts[-1], 0.03)
        self.assertLessEqual(max(self.link.timeouts), 0.1)

    def test_text_rendering_does_not_emit_device_escape_sequences(self):
        self.link.pending += b"\x1b[2J"
        code, output, stderr = self.session("--encoding", "ascii", "--max-bytes", "4", json_output=False)
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(r"\x1b[2J", output)
        self.assertNotIn("\x1b", output)

    def test_invalid_bounds_and_hex_fail_before_open(self):
        for options in (("--timeout", "nan"), ("--max-bytes", "0"), ("--baudrate", "0"), ("--send-hex", "foo")):
            with self.subTest(options=options):
                self.assertEqual(self.session(*options)[0], 2)
                self.factory.assert_not_called()

    def test_close_failure_does_not_replace_primary_error(self):
        self.link.close_error = OSError("close failed")
        self.link.read_error = OSError(errno.ENODEV, "removed")
        code, result = self.session()
        self.assertEqual((code, result["error"]["code"]), (6, "serial_disconnected"))
        self.assertEqual(self.link.close_count, 1)

    def test_device_missing_at_deadline_is_not_a_no_data_timeout(self):
        inventories = iter([self.devices, []])
        code, result = self.session("--timeout", "0.1", inventory=lambda: next(inventories))
        self.assertEqual((code, result["error"]["code"]), (6, "serial_disconnected"))
        self.assertEqual(self.link.close_count, 1)

    def test_no_serial_or_location_cannot_create_a_send_grant(self):
        self.devices[0].serial_number = self.devices[0].location = None
        self.grant()
        code, result = self.session("--send-hex", "41")
        self.assertEqual((code, result["error"]["code"]), (2, "invalid_configuration"))
        self.factory.assert_not_called()
        self.link.pending += b"A"
        self.assertEqual(self.session("--max-bytes", "1")[0], 0)
        self.assertEqual(self.link.written, [])

    def test_revocation_after_open_prevents_send(self):
        self.grant()
        def reenumerate():
            if self.link.open_count:
                self.policy.write_text('{"serial_send":[]}', encoding="ascii")
            return self.devices
        code, result = self.session("--send-hex", "41", inventory=reenumerate)
        self.assertEqual((code, result["stage_failed"]), (3, "send"))
        self.assertFalse(result["serial"]["send_attempted"])
        self.assertFalse(result["serial"]["send_authorized"])
        self.assertEqual(self.link.close_count, 1)
