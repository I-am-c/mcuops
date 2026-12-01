"""Test generated Tcl with the local interpreter and in-process hardware stubs."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from mcuops import openocd
from test_flash import DEVICE, UID


JIM_EXE = os.environ.get("MCUOPS_JIM_OPENOCD")
BASE = openocd.FLASH_BASE


class ReadbackPlanTests(unittest.TestCase):
    def test_chunks_merge_adjacent_records_and_never_span_gaps(self):
        self.assertEqual(openocd.readback_chunks(
            [(BASE, b"\xaa" * 250), (BASE + 250, b"\xbb" * 10), (BASE + 262, b"\xcc")],
            BASE, BASE + 263,
        ), [(BASE, b"\xaa" * 250 + b"\xbb" * 6), (BASE + 256, b"\xbb" * 4), (BASE + 262, b"\xcc")])

    def test_invalid_ranges_and_fragmentation_are_rejected(self):
        for segments in ([], [(BASE - 1, b"\x00")], [(BASE + 1023, b"\x00\x01")],
                         [(BASE, b"\x00\x01"), (BASE + 1, b"\x01")]):
            with self.subTest(segments=segments), self.assertRaises(openocd.ConfigurationError):
                openocd.readback_chunks(segments, BASE, BASE + 1024)
        fragments = [(BASE + i * 2, b"\x00") for i in range(openocd.READBACK_MAX_CHUNKS + 1)]
        with self.assertRaisesRegex(openocd.ConfigurationError, "fragmented"):
            openocd.readback_chunks(fragments, BASE, openocd.FLASH_LIMIT)


@unittest.skipUnless(JIM_EXE, "Set MCUOPS_JIM_OPENOCD for no-hardware Jim Tcl tests")
class JimReadbackTests(unittest.TestCase):
    def run_jim(self, second="return {0xab}", native=r'return "verified output\r\nnext \\ line"',
                reset='echo STUB_RESET', *, readback_only=False, running="running", uid=UID):
        binary = Path(JIM_EXE)
        self.assertTrue(binary.is_absolute() and binary.is_file())
        generated = openocd.make_session(
            DEVICE, uid=UID, first_page=0, last_page=0, flash_range=(BASE, BASE + 1024),
            segments=[(BASE, b"\x12\x34"), (BASE + 16, b"\xab")], readback_only=readback_only,
        )
        definitions = generated[generated.index("proc native_result"):generated.index("checked probe {")]
        start = "checked target_gate {" if readback_only else "native_result ok [checked native_verify"
        run = generated[generated.index(start):]
        # Exclude the real init/config and replace every target-facing command in this fragment.
        stub = r"""
noinit
proc stub_read {address width length} {
    echo [format "STUB_READ %08x %d %d" $address $width $length]
    if {$address == 0x08000000 && $width == 8 && $length == 2} { return {0x12 52} }
    if {$address != 0x08000010 || $width != 8 || $length != 1} { error unexpected_address }
    SECOND
}
proc stub_native {args} { echo STUB_NATIVE; NATIVE }
proc stub_reset {args} { RESET }
proc stm32f1x.cpu {args} { return STATE }
set uid UID
set kib 64
"""
        stub = stub.replace("SECOND", second).replace("STATE", running)
        stub = stub.replace("; NATIVE }", "; " + native + " }").replace("{ RESET }", "{ " + reset + " }")
        stub = stub.replace("set uid UID", f"set uid {uid}")
        run = (run.replace("read_memory $address", "stub_read $address")
               .replace("verify_image firmware.hex", "stub_native firmware.hex")
               .replace("reset run", "stub_reset run"))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.tcl"
            path.write_text(stub + definitions + run, encoding="ascii")
            return subprocess.run([str(binary), "-f", path.name], cwd=directory, capture_output=True,
                                  encoding="utf-8", errors="replace", timeout=10)

    def test_native_result_and_sparse_comparison_precede_reset(self):
        result = self.run_jim()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = result.stderr
        markers = [r"MCUOPS NATIVE ok verified output\r\nnext \\ line",
                   "MCUOPS READBACK 08000000 2", "MCUOPS READBACK 08000010 1",
                   "MCUOPS VERIFY_OK", "STUB_RESET", "MCUOPS RESET_OK"]
        order = [log.index(line) for line in markers]
        self.assertEqual(order, sorted(order))

    def test_no_native_text_is_compatible_with_complete_readback(self):
        result = self.run_jim(native='return ""')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MCUOPS NATIVE ok \n", result.stderr)
        self.assertIn("MCUOPS VERIFY_OK", result.stderr)

    def test_malformed_or_incomplete_reads_never_enter_reset(self):
        for second, detail in (("return {0xad}", "readback_mismatch"), ("return {}", "read_length_mismatch"),
                               ("error transport_error", "read_failed"), ("return {256}", "invalid_readback"),
                               ("return {not_a_byte}", "invalid_readback"), ("return {0xab 0xab}", "read_length_mismatch")):
            with self.subTest(second=second):
                result = self.run_jim(second)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn("MCUOPS READBACK 08000000 2", result.stderr)
                self.assertIn("MCUOPS FAILED verify\n" + detail, result.stderr)
                for marker in ("MCUOPS READBACK 08000010", "MCUOPS VERIFY_OK", "STUB_RESET", "MCUOPS RESET_OK"):
                    self.assertNotIn(marker, result.stderr)

    def test_native_failure_blocks_reads_and_reset(self):
        result = self.run_jim(native="error native_error")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MCUOPS NATIVE failed native_error", result.stderr)
        self.assertIn("MCUOPS FAILED native_verify", result.stderr)
        self.assertNotIn("STUB_READ", result.stderr)
        self.assertNotIn("STUB_RESET", result.stderr)

    def test_reset_failure_is_separate_from_verified_coverage(self):
        result = self.run_jim(reset="error reset_error")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MCUOPS VERIFY_OK", result.stderr)
        self.assertIn("MCUOPS FAILED reset", result.stderr)
        self.assertNotIn("MCUOPS RESET_OK", result.stderr)

    def test_readback_only_does_not_enter_native_verify_or_reset(self):
        result = self.run_jim(readback_only=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("MCUOPS TARGET_OK", result.stderr)
        self.assertIn("MCUOPS VERIFY_OK", result.stderr)
        self.assertNotIn("STUB_NATIVE", result.stderr)
        self.assertNotIn("STUB_RESET", result.stderr)

    def test_readback_only_rejects_uid_or_core_state_before_flash_read(self):
        for options in ({"uid": "1" * 24}, {"running": "halted"}):
            with self.subTest(options=options):
                result = self.run_jim(readback_only=True, **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("MCUOPS FAILED target_gate", result.stderr)
                for marker in ("STUB_READ", "STUB_NATIVE", "STUB_RESET", "MCUOPS VERIFY_OK"):
                    self.assertNotIn(marker, result.stderr)
