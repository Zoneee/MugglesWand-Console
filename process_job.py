"""Stop background tools and their compiler descendants on cancellation."""
from contextlib import contextmanager
import os
import signal
import subprocess

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE


def _stop_posix(process):
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=3)
    except ProcessLookupError:
        process.wait()


@contextmanager
def tool_process(command, **options):
    if os.name != "nt":
        process = subprocess.Popen(command, start_new_session=True, **options)
        try:
            yield process
        finally:
            _stop_posix(process)
        return

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        process = subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW, **options)
        assigned = False
        try:
            # PROCESS_SET_QUOTA | PROCESS_TERMINATE are required by AssignProcessToJobObject.
            handle = kernel.OpenProcess(0x0100 | 0x0001, False, process.pid)
            if not handle:
                if process.poll() is None:
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                try:
                    assigned = kernel.AssignProcessToJobObject(job, handle)
                    if not assigned:
                        error = ctypes.get_last_error()
                        if process.poll() is None:
                            raise ctypes.WinError(error)
                finally:
                    kernel.CloseHandle(handle)
            yield process
        finally:
            if assigned:
                kernel.TerminateJobObject(job, 1)
            elif process.poll() is None:
                process.kill()
            process.wait(timeout=3)
    finally:
        kernel.CloseHandle(job)
