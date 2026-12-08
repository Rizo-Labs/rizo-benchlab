"""Windows process control for benchmark steps: every step runs inside its own Job Object.

The job is created with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (closing the handle, including when the agent process dies,
terminates every process in it), an active-process cap and a per-process committed-memory cap. The child is created
suspended, assigned to the job and only then resumed, so it can never run or spawn outside the job.

This replaces the Linux process-group handling (os.killpg) and the post-crash orphan reaping (/proc): on Windows a
crashed agent's benchmark processes are killed by the kernel when the agent's handles close.
"""
import ctypes
import subprocess
from ctypes import wintypes

CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                               "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION), ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_k32.CreateJobObjectW.restype = wintypes.HANDLE
_k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
_k32.OpenEventW.restype = wintypes.HANDLE
_k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
SYNCHRONIZE = 0x00100000
INFINITE = 0xFFFFFFFF


def _check(ok, what):
    if not ok:
        raise OSError(ctypes.get_last_error(), f"{what} failed")
    return ok


class StepJob:
    """One Job Object per benchmark step. Use as a context manager; leaving it always terminates and closes the job."""

    def __init__(self, memory_limit_bytes=None, max_processes=4):
        self.h = _check(_k32.CreateJobObjectW(None, None), "CreateJobObject")
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        info.BasicLimitInformation.ActiveProcessLimit = max_processes
        if memory_limit_bytes:
            flags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY
            info.ProcessMemoryLimit = int(memory_limit_bytes)
        info.BasicLimitInformation.LimitFlags = flags
        _check(_k32.SetInformationJobObject(self.h, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)),
               "SetInformationJobObject")

    def popen(self, argv, **kw):
        """subprocess.Popen created suspended, placed in the job, then resumed."""
        flags = kw.pop("creationflags", 0) | CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        proc = subprocess.Popen(argv, creationflags=flags, **kw)
        try:
            _check(_k32.AssignProcessToJobObject(self.h, int(proc._handle)), "AssignProcessToJobObject")
        except OSError:
            proc.kill()
            proc.wait()
            raise
        if _ntdll.NtResumeProcess(int(proc._handle)) != 0:
            self.terminate()
            proc.wait()
            raise OSError("NtResumeProcess failed")
        return proc

    def terminate(self, code=1):
        if self.h:
            _k32.TerminateJobObject(self.h, code)

    def close(self):
        if self.h:
            _k32.CloseHandle(self.h)          # kill-on-close: anything still in the job dies here
            self.h = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.terminate()
        self.close()
        return False


def watch_stop_event(name, on_stop):
    """Run on_stop() when the service host signals its named stop event (Windows has no SIGTERM for a child).
    Returns the watcher thread, or None if the event cannot be opened (agent started outside the service host)."""
    import threading
    h = _k32.OpenEventW(SYNCHRONIZE, False, name)
    if not h:
        return None

    def wait():
        if _k32.WaitForSingleObject(h, INFINITE) == 0:
            on_stop()
        _k32.CloseHandle(h)
    t = threading.Thread(target=wait, name="stop-event", daemon=True)
    t.start()
    return t
