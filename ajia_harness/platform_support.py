"""Keep file and process isolation when using native Windows Python."""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def _bind(name, result, *args):
        function = getattr(_kernel, name)
        function.restype = result
        function.argtypes = args
        return function

    _close_handle = _bind("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    _create_file = _bind(
        "CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    _file_info = _bind(
        "GetFileInformationByHandleEx", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
        wintypes.LPVOID, wintypes.DWORD,
    )
    _open_process = _bind("OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _wait = _bind("WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    _create_job = _bind("CreateJobObjectW", wintypes.HANDLE, wintypes.LPVOID, wintypes.LPCWSTR)
    _open_job = _bind("OpenJobObjectW", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    _assign_job = _bind("AssignProcessToJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE)
    _current_process = _bind("GetCurrentProcess", wintypes.HANDLE)
    _terminate_job = _bind("TerminateJobObject", wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    _job_lock = threading.Lock()
else:
    import fcntl


def open_without_following(path: Path, *, create: bool = False) -> int:
    """Open a copy source or companion lock without traversing its final link."""
    if os.name != "nt":
        flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY | os.O_NONBLOCK
        return os.open(path, flags | os.O_NOFOLLOW, 0o600)

    generic_read, generic_write = 0x80000000, 0x40000000
    open_existing, open_always = 3, 4
    file_flag_open_reparse_point, file_attribute_reparse_point = 0x00200000, 0x400
    access = generic_read | generic_write if create else generic_read
    disposition = open_always if create else open_existing
    handle = _create_file(str(path), access, 7, None, disposition, file_flag_open_reparse_point, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = (wintypes.DWORD * 2)()
        file_attribute_tag_info = 9
        if not _file_info(handle, file_attribute_tag_info, attributes, ctypes.sizeof(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
        if attributes[0] & file_attribute_reparse_point:
            raise OSError(errno.ELOOP, "Refusing to open a Windows reparse point", str(path))
        flags = os.O_BINARY | (os.O_RDWR if create else os.O_RDONLY)
        return msvcrt.open_osfhandle(handle, flags)
    except BaseException:
        _close_handle(handle)
        raise


def lock_exclusive(fd: int) -> None:
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    try:
        # Windows can lock a byte past EOF. Closing the descriptor releases it.
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if exc.errno == errno.EACCES:
            raise BlockingIOError(exc.errno, exc.strerror) from exc
        raise


def is_pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        # On Windows os.kill(pid, 0) terminates the process.
        synchronize = 0x00100000
        handle = _open_process(synchronize, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied.
        try:
            return _wait(handle, 0) == 258  # A live process handle is not signalled.
        finally:
            _close_handle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def start_isolated_process(command, *, shell: bool = False, **kwargs) -> subprocess.Popen:
    if os.name != "nt":
        return subprocess.Popen(command, shell=shell, start_new_session=True, **kwargs)

    job_name = f"AjiaHarness-{uuid.uuid4()}"
    job = _create_job(None, job_name)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    arguments = [command] if isinstance(command, str) else list(command)
    # A Windows venv python.exe can itself redirect to the base interpreter.
    interpreter = getattr(sys, "_base_executable", None) or sys.executable
    launcher = [interpreter, str(Path(__file__).resolve()), job_name, str(shell), *arguments]
    try:
        proc = subprocess.Popen(launcher, **kwargs)
    except BaseException:
        _close_handle(job)
        raise
    proc._ajia_job = job

    def reap_job() -> None:
        proc.wait()
        _finish_job(proc)

    threading.Thread(target=reap_job, daemon=True).start()
    return proc


def _finish_job(proc: subprocess.Popen) -> None:
    with _job_lock:
        job = getattr(proc, "_ajia_job", None)
        if job is not None:
            proc._ajia_job = None
            _terminate_job(job, 1)
            _close_handle(job)


def terminate_process_group(proc: subprocess.Popen) -> None:
    """Stop the whole execution, including descendants after its leader exits."""
    if os.name == "nt":
        try:
            # Stop the launcher before closing the job, so it cannot start more work.
            proc.kill()
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        finally:
            _finish_job(proc)
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _run_in_windows_job(name: str, shell: str, arguments: list[str]) -> int:
    job_object_assign_process = 1
    job = _open_job(job_object_assign_process, False, name)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # Join before starting the command, so even its earliest children inherit the job.
        if not _assign_job(job, _current_process()):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _close_handle(job)
    use_shell = shell == "True"
    return subprocess.call(arguments[0] if use_shell else arguments, shell=use_shell)


if __name__ == "__main__":
    raise SystemExit(_run_in_windows_job(sys.argv[1], sys.argv[2], sys.argv[3:]))
