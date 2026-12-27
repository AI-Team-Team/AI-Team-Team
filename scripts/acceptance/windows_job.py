"""Own Windows workers and descendants with a Job Object."""

from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import msvcrt
import os
import subprocess


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
_kernel.CreateJobObjectW.restype = wintypes.HANDLE
_kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
_kernel.SetInformationJobObject.restype = wintypes.BOOL
_kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
_kernel.AssignProcessToJobObject.restype = wintypes.BOOL
_kernel.QueryInformationJobObject.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
)
_kernel.QueryInformationJobObject.restype = wintypes.BOOL
_kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
_kernel.TerminateJobObject.restype = wintypes.BOOL
_kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel.OpenProcess.restype = wintypes.HANDLE
_kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel.CloseHandle.restype = wintypes.BOOL

_JOB_BASIC_ACCOUNTING = 1
_JOB_EXTENDED_LIMITS = 9
_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100


def _checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


class WindowsJob:
    def __enter__(self):
        self.handle = _checked(_kernel.CreateJobObjectW(None, None))
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        try:
            _checked(_kernel.SetInformationJobObject(self.handle, _JOB_EXTENDED_LIMITS,
                                                     ctypes.byref(limits), ctypes.sizeof(limits)))
        except BaseException:
            _kernel.CloseHandle(self.handle)
            raise
        return self

    def __exit__(self, *_error):
        _checked(_kernel.CloseHandle(self.handle))

    def launch(self, command, **options):
        # The worker waits on this private handle before discovering or running tests.
        with ExitStack() as stack:
            reader, writer = os.pipe()
            stack.callback(os.close, reader)
            stack.callback(os.close, writer)
            gate = msvcrt.get_osfhandle(reader)
            os.set_handle_inheritable(gate, True)
            startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [gate]})
            process = subprocess.Popen(
                [*command, str(gate)], startupinfo=startup, close_fds=True,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP, **options,
            )
            try:
                handle = _checked(_kernel.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, process.pid))
                try:
                    _checked(_kernel.AssignProcessToJobObject(self.handle, handle))
                finally:
                    _kernel.CloseHandle(handle)
                os.write(writer, b"1")
            except BaseException:
                process.kill()
                process.wait()
                raise
            return process

    def active(self):
        info = _Accounting()
        _checked(_kernel.QueryInformationJobObject(self.handle, _JOB_BASIC_ACCOUNTING,
                                                   ctypes.byref(info), ctypes.sizeof(info), None))
        return bool(info.ActiveProcesses)

    def terminate(self):
        _checked(_kernel.TerminateJobObject(self.handle, 1))


def wait_for_assignment(handle):
    descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(descriptor, "rb") as gate:
        if gate.read(1) != b"1":
            raise RuntimeError("The acceptance worker was not assigned to its Windows job.")
