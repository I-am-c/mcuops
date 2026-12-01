import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from mcuops.process import OUTPUT_LIMIT, _cleanup, run_process


class ProcessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mcuops test ")
        self.addCleanup(temporary.cleanup)
        self.cwd = Path(temporary.name)

    def python(self, source, *args, timeout=15, encoding="utf-8"):
        return run_process(
            [sys.executable, "-I", "-S", "-B", "-c", source, *args],
            cwd=self.cwd, timeout=timeout, encoding=encoding,
        )

    def test_success_uses_explicit_cwd_and_literal_arguments(self):
        result = self.python(
            "import os,sys; print(os.getcwd()); print(sys.argv[1]); print('diagnostic', file=sys.stderr)",
            "a & b | c",
        )
        self.assertEqual(result.status, "ok", result)
        self.assertEqual(result.returncode, 0)
        directory, argument = result.stdout.splitlines()
        self.assertEqual(Path(directory), self.cwd)
        self.assertEqual(argument, "a & b | c")
        self.assertEqual(result.stderr.strip(), "diagnostic")

    def test_nonzero_exit(self):
        for code in (1, 7):
            with self.subTest(code=code):
                result = self.python(f"import sys; sys.exit({code})")
                self.assertEqual((result.status, result.returncode), ("nonzero_exit", code))

    def test_start_failure_missing_executable(self):
        result = run_process([str(self.cwd / "missing-tool.exe")], cwd=self.cwd, timeout=5)
        self.assertEqual(result.status, "start_failed", result)
        self.assertTrue(result.error)
        self.assertIsNone(result.returncode)
        self.assertIsNone(result.cleanup_error)

    def test_start_failure_missing_working_directory(self):
        result = run_process([sys.executable, "-V"], cwd=self.cwd / "missing directory", timeout=5)
        self.assertEqual((result.status, result.returncode), ("start_failed", None))
        self.assertTrue(result.error)

    def test_chinese_output_with_default_and_legacy_encodings(self):
        output, diagnostic = "构建完成", "串口诊断"
        for encoding in ("utf-8", "gbk", "cp936"):
            with self.subTest(encoding=encoding):
                raw_out = output.encode(encoding)
                raw_err = diagnostic.encode(encoding)
                result = self.python(
                    f"import sys; sys.stdout.buffer.write({raw_out!r}); "
                    f"sys.stderr.buffer.write({raw_err!r})",
                    encoding=encoding,
                )
                self.assertEqual((result.status, result.returncode), ("ok", 0))
                self.assertEqual((result.stdout, result.stderr), (output, diagnostic))
                self.assertEqual((result.stdout_bytes, result.stderr_bytes), (raw_out, raw_err))

    def test_invalid_encoded_bytes_preserve_exit_code_and_evidence(self):
        raw = bytes([255, 254])
        result = self.python(f"import sys; sys.stdout.buffer.write({raw!r}); sys.exit(7)")
        self.assertEqual((result.status, result.returncode), ("nonzero_exit", 7))
        self.assertEqual(result.stdout, "\ufffd\ufffd")
        self.assertEqual(result.stdout_bytes, raw)

    def test_invalid_codec_is_rejected_before_launch(self):
        for encoding in ("not-a-codec", "base64_codec"):
            with self.subTest(encoding=encoding), patch("mcuops.process.subprocess.Popen") as launch:
                with self.assertRaises(LookupError):
                    self.python("raise SystemExit(0)", encoding=encoding)
                launch.assert_not_called()

    def test_reap_timeout_does_not_hide_termination_error(self):
        job = Mock()
        job.terminate.side_effect = OSError("original termination error")
        process = Mock(stdin=None)
        process.wait.side_effect = subprocess.TimeoutExpired("helper", 3)
        error = _cleanup(process, job, True)
        self.assertIn("original termination error", error)
        self.assertIn("reap process", error)
        process.wait.assert_called_once()

    def test_timeout_retains_output_and_is_bounded(self):
        start = monotonic()
        result = self.python("import time; print('before timeout', flush=True); time.sleep(30)", timeout=2)
        self.assertEqual(result.status, "timeout", result)
        self.assertIn("before timeout", result.stdout)
        self.assertLess(monotonic() - start, 10)
        self.assertIsNone(result.cleanup_error)

    def test_large_output_on_both_streams(self):
        result = self.python(
            "import sys; sys.stdout.buffer.write(b'o' * 4000000); sys.stderr.buffer.write(b'e' * 4000000)"
        )
        self.assertEqual(result.status, "ok", result.error)
        self.assertEqual(len(result.stdout), OUTPUT_LIMIT)
        self.assertEqual(len(result.stderr), OUTPUT_LIMIT)
        self.assertTrue(result.stdout_truncated)
        self.assertTrue(result.stderr_truncated)
        self.assertEqual(len(result.stdout_bytes), OUTPUT_LIMIT)
        self.assertEqual(len(result.stderr_bytes), OUTPUT_LIMIT)

    @unittest.skipUnless(os.name == "nt", "uses Windows Job Objects")
    def test_windows_assignment_failure_never_starts_tool(self):
        marker = self.cwd / "started"
        source = f"from pathlib import Path; Path({str(marker)!r}).touch()"
        with patch("mcuops._winjob.Job.assign", side_effect=PermissionError("job rejected")):
            result = self.python(source)
        self.assertEqual(result.status, "start_failed")
        self.assertIn("job rejected", result.error)
        self.assertIsNone(result.cleanup_error)
        self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "nt", "uses Windows process status")
    def test_windows_tree_removed_after_timeout(self):
        self.assert_windows_tree(times_out=True)

    @unittest.skipUnless(os.name == "nt", "uses Windows process status")
    def test_windows_tree_removed_after_normal_exit(self):
        self.assert_windows_tree(times_out=False)

    @unittest.skipUnless(os.name == "nt", "uses Windows Job Objects")
    def test_windows_terminates_job_when_member_handle_cannot_be_opened(self):
        from mcuops import _winjob
        import ctypes

        open_process = _winjob.kernel.OpenProcess
        failed = []

        def fail_one_member(access, inherit, pid):
            if access == _winjob.SYNCHRONIZE and not failed:
                failed.append(pid)
                ctypes.set_last_error(5)
                return None
            return open_process(access, inherit, pid)

        terminate = _winjob.kernel.TerminateJobObject
        with (
            patch.object(_winjob.kernel, "OpenProcess", side_effect=fail_one_member),
            patch.object(_winjob.kernel, "TerminateJobObject", wraps=terminate) as terminate_job,
        ):
            self.assert_windows_tree(times_out=True, cleanup_fault="open job member")
        terminate_job.assert_called_once()
        self.assertEqual(len(failed), 1)

    @unittest.skipUnless(os.name == "nt", "uses Windows Job Objects")
    def test_windows_terminates_job_when_enumeration_fails(self):
        from mcuops import _winjob

        terminate = _winjob.kernel.TerminateJobObject
        with (
            patch.object(_winjob.Job, "members", side_effect=OSError("injected enumeration error")),
            patch.object(_winjob.kernel, "TerminateJobObject", wraps=terminate) as terminate_job,
        ):
            self.assert_windows_tree(times_out=False, cleanup_fault="injected enumeration error")
        terminate_job.assert_called_once()

    def assert_windows_tree(self, *, times_out, cleanup_fault=None):
        import ctypes
        from ctypes import wintypes

        # Print each actual PID and wait for all three processes to have started.
        leaf = "import os,time; print('grandchild', os.getpid(), flush=True); time.sleep(60)"
        branch = (
            "import os,subprocess,sys,time; print('child', os.getpid(), flush=True); "
            f"subprocess.Popen([sys.executable, '-c', {leaf!r}]); time.sleep(60)"
        )
        source = (
            "import os,subprocess,sys,time; print('root', os.getpid(), flush=True); "
            f"subprocess.Popen([sys.executable, '-c', {branch!r}]); "
            f"time.sleep({60 if times_out else 2})"
        )
        result = self.python(source, timeout=3 if times_out else 10)
        if times_out:
            self.assertEqual(result.status, "timeout", result)
            self.assertIn("Process exceeded", result.error)
        else:
            self.assertEqual(result.status, "cleanup_failed" if cleanup_fault else "ok", result)
            self.assertEqual(result.returncode, 0)
        if cleanup_fault:
            self.assertIn(cleanup_fault, result.cleanup_error)
        else:
            self.assertIsNone(result.cleanup_error)
        pids = {role: int(pid) for role, pid in (line.split() for line in result.stdout.splitlines())}
        self.assertEqual(set(pids), {"root", "child", "grandchild"})

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        for role, pid in pids.items():
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if handle:
                try:
                    wait_ms = 3000 if cleanup_fault else 0
                    self.assertEqual(kernel.WaitForSingleObject(handle, wait_ms), 0, f"{role} {pid} still active")
                finally:
                    kernel.CloseHandle(handle)
            else:
                self.assertEqual(ctypes.get_last_error(), 87, f"could not inspect {role} {pid}")
        print(f"Windows tree [{result.status}] all stopped: {pids}", file=sys.stderr)
