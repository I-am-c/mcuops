"""Win32 Job Object support for the subprocess runner."""

import ctypes as ct
from ctypes import wintypes as wt
from time import monotonic, sleep

kernel = ct.WinDLL("kernel32", use_last_error=True)


class BasicLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_longlong), ("job_time", ct.c_longlong),
        ("flags", wt.DWORD), ("min_working_set", ct.c_size_t),
        ("max_working_set", ct.c_size_t), ("active_process_limit", wt.DWORD),
        ("affinity", ct.c_size_t), ("priority", wt.DWORD),
        ("scheduling", wt.DWORD),
    ]


class ExtendedLimits(ct.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io", ct.c_ulonglong * 6),
        ("memory", ct.c_size_t * 4),
    ]


class Accounting(ct.Structure):
    _fields_ = [
        ("times", ct.c_longlong * 4), ("faults", wt.DWORD),
        ("total", wt.DWORD), ("active", wt.DWORD), ("terminated", wt.DWORD),
    ]


kernel.CreateJobObjectW.argtypes = (ct.c_void_p, wt.LPCWSTR)
kernel.CreateJobObjectW.restype = wt.HANDLE
kernel.SetInformationJobObject.argtypes = (wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
kernel.SetInformationJobObject.restype = wt.BOOL
kernel.QueryInformationJobObject.argtypes = (
    wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD, ct.c_void_p,
)
kernel.QueryInformationJobObject.restype = wt.BOOL
kernel.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
kernel.OpenProcess.restype = wt.HANDLE
kernel.AssignProcessToJobObject.argtypes = (wt.HANDLE, wt.HANDLE)
kernel.AssignProcessToJobObject.restype = wt.BOOL
kernel.TerminateJobObject.argtypes = (wt.HANDLE, wt.UINT)
kernel.TerminateJobObject.restype = wt.BOOL
kernel.CloseHandle.argtypes = (wt.HANDLE,)
kernel.CloseHandle.restype = wt.BOOL

JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
SYNCHRONIZE = 0x00100000
ERROR_INVALID_PARAMETER = 87
ERROR_MORE_DATA = 234
WAIT_TIMEOUT = 258
CLEANUP_TIMEOUT = 3

kernel.WaitForSingleObject.argtypes = (wt.HANDLE, wt.DWORD)
kernel.WaitForSingleObject.restype = wt.DWORD


def checked(result):
    if not result:
        raise ct.WinError(ct.get_last_error())
    return result


class Job:
    def __enter__(self):
        self.handle = checked(kernel.CreateJobObjectW(None, None))
        limits = ExtendedLimits()
        limits.basic.flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            checked(kernel.SetInformationJobObject(
                self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ct.byref(limits), ct.sizeof(limits),
            ))
        except OSError:
            kernel.CloseHandle(self.handle)
            raise
        return self

    def __exit__(self, *exc_info):
        kernel.CloseHandle(self.handle)

    def assign(self, pid):
        process = checked(kernel.OpenProcess(PROCESS_TERMINATE | PROCESS_SET_QUOTA, False, pid))
        try:
            checked(kernel.AssignProcessToJobObject(self.handle, process))
        finally:
            kernel.CloseHandle(process)

    def active(self):
        info = Accounting()
        checked(kernel.QueryInformationJobObject(
            self.handle, JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
            ct.byref(info), ct.sizeof(info), None,
        ))
        return info.active

    def members(self, deadline):
        capacity = max(8, self.active() * 2)
        while True:
            buffer = ct.create_string_buffer(8 + capacity * ct.sizeof(ct.c_size_t))
            if kernel.QueryInformationJobObject(
                self.handle, JOB_OBJECT_BASIC_PROCESS_ID_LIST, buffer, ct.sizeof(buffer), None,
            ):
                count = wt.DWORD.from_buffer(buffer, 4).value
                return list((ct.c_size_t * count).from_buffer(buffer, 8))
            error = ct.get_last_error()
            if error != ERROR_MORE_DATA:
                raise ct.WinError(error)
            if monotonic() >= deadline:
                raise TimeoutError("Could not enumerate the Windows Job Object before cleanup.")
            capacity = max(capacity * 2, wt.DWORD.from_buffer(buffer).value)

    def terminate(self):
        deadline = monotonic() + CLEANUP_TIMEOUT
        handles = []
        errors = []
        try:
            try:
                try:
                    members = self.members(deadline)
                except OSError as exc:
                    members = []
                    errors.append(f"enumerate job members: {exc}")

                for pid in members:
                    try:
                        handles.append(checked(kernel.OpenProcess(SYNCHRONIZE, False, pid)))
                    except OSError as exc:
                        if getattr(exc, "winerror", None) != ERROR_INVALID_PARAMETER:
                            errors.append(f"open job member {pid}: {exc}")
            finally:
                # Verification failures must not prevent the Job-wide termination attempt.
                if not kernel.TerminateJobObject(self.handle, 1):
                    errors.append(f"terminate job: {ct.WinError(ct.get_last_error())}")

            # Accounting can reach zero before all process handles are signalled.
            for process in handles:
                result = kernel.WaitForSingleObject(process, max(0, int((deadline - monotonic()) * 1000)))
                if result == WAIT_TIMEOUT:
                    errors.append("a Windows job member did not exit in time")
                elif result != 0:
                    errors.append(f"wait for job member: {ct.WinError(ct.get_last_error())}")

            try:
                while self.active():
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Windows Job Object still has active processes.")
                    sleep(min(0.02, remaining))
            except OSError as exc:
                errors.append(f"check active job members: {exc}")
        finally:
            for process in handles:
                kernel.CloseHandle(process)

        if errors:
            raise OSError("Windows Job cleanup could not be confirmed: " + " | ".join(errors))
