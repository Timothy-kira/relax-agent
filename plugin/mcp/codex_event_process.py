"""Bound the lifetime of one official stdio MCP process tree, without private IPC."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import signal
import subprocess

from background_process import cli_interpreter


class _IO(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("ReadOperationCount", "WriteOperationCount",
        "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _Basic(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _Extended(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _IO),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class OwnedMcpProcess:
    def __init__(self, command, gate, **options):
        self.handle = None
        self.process = None
        self.closed = False
        if os.name != "nt":
            self.process = subprocess.Popen(command, start_new_session=True, **options)
            return
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = _Extended()
            limits.BasicLimitInformation.LimitFlags = 0x00002000
            if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            gate = Path(gate)
            if gate.exists():
                raise ValueError("Official MCP gate already exists")
            gate.parent.mkdir(parents=True, exist_ok=True)
            self.process = subprocess.Popen([cli_interpreter(), "-B", str(Path(__file__).with_name("codex_event_gate.py")),
                str(gate), *command], creationflags=subprocess.CREATE_NO_WINDOW, **options)
            if not self.api.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(self.process._handle))):
                code = ctypes.get_last_error()
                self.process.kill()
                self.process.wait(timeout=5)
                raise ctypes.WinError(code)
            gate.write_text("owned", encoding="ascii")
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            if not self.api.CloseHandle(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        elif os.name != "nt" and self.process is not None:
            # Kill the owned process group before reaping its leader, so its PID is
            # not reused between identifying the group and terminating descendants.
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self.process is not None:
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                if stream and not stream.closed:
                    stream.close()
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()
