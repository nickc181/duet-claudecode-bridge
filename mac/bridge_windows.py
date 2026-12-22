"""Duet Bridge runner, Windows only: what macOS and Linux do with lsof, process groups and file modes. Imported on every
OS (the tests replace the system calls), but nothing here runs outside Windows."""
import ctypes
import mmap
import os
import re
import stat
import subprocess
from ctypes import POINTER, byref, c_int, c_long, c_size_t, c_ulong, c_void_p, sizeof
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR
from functools import lru_cache
from pathlib import Path

INVALID_HANDLE = c_void_p(-1).value
SHARING_VIOLATION = 32
STILL_ACTIVE = 259
NO_SUCH_PROCESS = 0xC000000B  # STATUS_INVALID_CID
CREATE_SUSPENDED = 0x4


@lru_cache(maxsize=1)
def _dlls():
    k, n = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll")
    for f, result, *args in (
            (k.CloseHandle, BOOL, HANDLE),
            (k.CreateFileW, HANDLE, LPCWSTR, DWORD, DWORD, c_void_p, DWORD, DWORD, HANDLE),
            (k.K32EnumProcesses, BOOL, c_void_p, DWORD, POINTER(DWORD)),
            (k.OpenProcess, HANDLE, DWORD, BOOL, DWORD),
            (k.GetExitCodeProcess, BOOL, HANDLE, POINTER(DWORD)),
            (k.ReadProcessMemory, BOOL, HANDLE, c_void_p, c_void_p, c_size_t, c_void_p),
            (k.CreateJobObjectW, HANDLE, c_void_p, LPCWSTR),
            (k.AssignProcessToJobObject, BOOL, HANDLE, HANDLE),
            (k.TerminateJobObject, BOOL, HANDLE, c_ulong),
            (n.NtQueryInformationProcess, c_long, HANDLE, c_int, c_void_p, c_ulong, c_void_p),
            (n.NtQuerySystemInformation, c_ulong, c_int, c_void_p, c_ulong, c_void_p),
            (n.NtResumeProcess, c_long, HANDLE)):
        f.restype, f.argtypes = result, args
    return k, n


def _system(name: str) -> str:
    """A tool of Windows by its full path: Git for Windows puts its own whoami on PATH."""
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name)


# ---- is a folder in use? ----

def _pids() -> list[int]:
    k, _ = _dlls()
    size, got = 4096, DWORD()
    while True:
        found = (DWORD * size)()
        if not k.K32EnumProcesses(found, sizeof(found), byref(got)):
            raise ctypes.WinError(ctypes.get_last_error())
        if got.value < sizeof(found):
            return [p for p in found[:got.value // sizeof(DWORD)] if p]
        size *= 2


def _read(process: int, address: int, size: int) -> bytes:
    out = ctypes.create_string_buffer(size)
    if not _dlls()[0].ReadProcessMemory(process, address, out, size, None):
        raise ctypes.WinError(ctypes.get_last_error())
    return out.raw


def _cwd(process: int) -> str | None:
    """The working folder in a process's own memory; None for a system process that has none. Windows has no call for it.
    The 64-bit layout: PEB + 0x20 is the process parameters; there, 0x38 is the folder's length and 0x40 its address."""
    basic = (c_void_p * 6)()  # PROCESS_BASIC_INFORMATION; [1] is the PEB
    if _dlls()[1].NtQueryInformationProcess(process, 0, basic, sizeof(basic), None) < 0:
        raise OSError("no basic information")
    if not basic[1]:
        return None
    parameters = int.from_bytes(_read(process, basic[1] + 0x20, 8), "little")
    text = _read(process, parameters + 0x38, 16)
    return _read(process, int.from_bytes(text[8:], "little"), int.from_bytes(text[:2], "little")).decode("utf-16-le")


def _program(pid: int) -> str | None:
    """The program file of any process, also one this user may not open: \\Device\\HarddiskVolume3\\... '' for a part of
    Windows itself that has no file (System, Registry), None when the process has ended."""
    text = ctypes.create_unicode_buffer(32766)
    ask = (c_void_p * 3)(pid, (sizeof(text) - 2) << 16, ctypes.addressof(text))  # pid; UNICODE_STRING: size, room, address
    status = _dlls()[1].NtQuerySystemInformation(88, ask, sizeof(ask), None)  # SystemProcessIdInformation
    if status == NO_SUCH_PROCESS:
        return None
    if status:
        raise OSError(f"process {pid} hides its program: {status:#x}")
    name = text[:((ask[1] or 0) & 0xFFFF) // 2]
    return name if "\\" in name else ""


@lru_cache(maxsize=1024)
def _like_git_bash(program: str) -> bool:
    """True when program is built on MSYS2 or Cygwin, as Git Bash and its tools are: those open their working folder so
    that it can be deleted, and held_open cannot see it. The program file names the library. Raises OSError when it
    cannot be read."""
    if not re.match(r"\\(Device\\HarddiskVolume\d+|SystemRoot)\\", program, re.I):  # a server's: do not contact it
        raise OSError(f"{program} is not on a local disk")
    with open("\\\\?\\GLOBALROOT" + program, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return re.search(rb"msys-2\.0\.dll|cygwin1\.dll", data, re.I) is not None


def _may_hide(pid: int) -> str:
    """Why process pid, whose working folder cannot be read, might work in a folder without held_open seeing it; '' when
    it cannot."""
    try:
        program = _program(pid)
        return f"process {pid} may work anywhere ({program})" if program and _like_git_bash(program) else ""
    except (OSError, ValueError) as e:
        return f"process {pid} may work anywhere ({e})"


def process_cwds() -> tuple[dict[int, str], list[str]]:
    """{pid: working folder} of every process that shows it, and _may_hide's reason for each other one that has one.
    Another user's process cannot be opened; a few of Windows' own open but cannot be read."""
    if sizeof(c_void_p) != 8:
        raise OSError("this needs a 64-bit Python")
    k, _ = _dlls()
    found, unsure, code = {}, [], DWORD()
    for pid in _pids():
        process = k.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFORMATION | VM_READ
        if not process:
            unsure.append(_may_hide(pid))
            continue
        try:
            cwd = _cwd(process)
            if cwd is not None:
                found[pid] = cwd
        except (OSError, UnicodeDecodeError):
            if not k.GetExitCodeProcess(process, byref(code)) or code.value == STILL_ACTIVE:
                unsure.append(_may_hide(pid))
        finally:
            k.CloseHandle(process)
    return found, [why for why in unsure if why]


def _open_error(path: str) -> int:
    """0 when path can be opened the way a delete opens it, else Windows' error. Changes nothing."""
    k, _ = _dlls()
    h = k.CreateFileW(path, 0x00010000, 7, None, 3, 0x02000000 | 0x00200000, None)  # DELETE; share all; the link itself
    if h == INVALID_HANDLE:
        return ctypes.get_last_error()
    k.CloseHandle(h)
    return 0


def held_open(root: str) -> str:
    """The first file or folder under root that a process holds so that it cannot be deleted, '' when none. Raises
    OSError when it cannot tell."""
    todo = ["\\\\?\\" + root if re.match(r"[A-Za-z]:\\", root) else root]  # \\?\: paths longer than 260 characters
    while todo:
        path = todo.pop()
        error = _open_error(path)
        if error == SHARING_VIOLATION:
            return path.removeprefix("\\\\?\\")
        if error:
            raise OSError(f"cannot check {path}: Windows error {error}")
        if _is_folder(path):
            todo += [e.path for e in os.scandir(path)]
    return ""


def _is_folder(path: str) -> bool:
    """A real folder, not a link or junction to one elsewhere."""
    s = os.lstat(path)
    return stat.S_ISDIR(s.st_mode) and getattr(s, "st_reparse_tag", 0) != 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT


def _plain(path: str) -> str:
    """One spelling per folder, for comparing."""
    if re.match(r"\\\\\?\\[A-Za-z]:", path):
        path = path[4:]
    if not path.startswith("\\\\"):  # a server's path stays as it is: resolving it would contact the server
        path = os.path.realpath(path)
    return os.path.normcase(path).rstrip(os.sep)


def in_use(d: Path) -> str:
    """Who uses folder d: pids that work inside it, or what is held open there; 'unknown: ...' when that cannot be told
    for sure, '' when nothing does. Two checks, because each misses something: Git Bash opens its working folder so that
    it can be deleted, and other users' processes do not show theirs. One that both would miss makes it unknown."""
    root = _plain(str(d))
    try:
        cwds, unsure = process_cwds()
        mine = cwds.get(os.getpid())
        if not mine or _plain(mine) != _plain(os.getcwd()):  # the layout _cwd reads is not promised by Microsoft
            return "unknown: this process's own working folder was not read correctly"
        pids = [str(pid) for pid, cwd in cwds.items() if (_plain(cwd) + os.sep).startswith(root + os.sep)]
        if pids:
            return ", ".join(pids)
        # Git Bash shows this in place of a folder Windows programs cannot use (too long, for one).
        hidden = [str(pid) for pid, cwd in cwds.items() if cwd.upper().startswith("\\\\?\\PIPE\\")]
        if hidden:
            return f"unknown: {', '.join(hidden)} may work anywhere"
        held = held_open(os.path.realpath(d))
        if held:
            return f"unknown: {held} is held open"
        more = f" and {len(unsure) - 3} more" if len(unsure) > 3 else ""
        return f"unknown: {'; '.join(unsure[:3])}{more}" if unsure else ""
    except OSError as e:
        return f"unknown: {e}"


# ---- a job's processes ----

def job_of(pid: int) -> int | None:
    """A job object holding process pid and everything it starts from now on, or None. Closing it stops nothing."""
    k, _ = _dlls()
    job = k.CreateJobObjectW(None, None)
    process = k.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
    ok = job and process and k.AssignProcessToJobObject(job, process)
    if process:
        k.CloseHandle(process)
    if ok:
        return job
    close(job)
    return None


def start_in_job(proc: subprocess.Popen) -> int | None:
    """Put a process made with CREATE_SUSPENDED in a job, then let it run, so nothing it starts can miss the job."""
    k, n = _dlls()
    job = job_of(proc.pid)
    process = k.OpenProcess(0x0800, False, proc.pid)  # SUSPEND_RESUME
    started = process and n.NtResumeProcess(process) >= 0
    if process:
        k.CloseHandle(process)
    if not started:
        proc.kill()
        close(job)
        raise OSError(f"process {proc.pid} could not be started")
    return job


def close(job: int | None) -> None:
    if job:
        _dlls()[0].CloseHandle(job)


def kill_tree(proc: subprocess.Popen, job: int | None) -> None:
    """Stop proc and all it started. Only without a job: taskkill /T, which follows parent pids, so it misses a child
    whose parent has ended. Windows reuses pids; proc holds its process handle until here, so its own pid is still its own."""
    if not (job and _dlls()[0].TerminateJobObject(job, 1)):
        try:
            subprocess.run([_system("taskkill.exe"), "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            pass
    proc.kill()


# ---- a file only this user may read ----

@lru_cache(maxsize=1)
def _my_sid() -> str:
    out = subprocess.run([_system("whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True, encoding="utf-8",
                         errors="replace", timeout=30, check=True).stdout
    return re.search(r'"(S-1-[0-9-]+)"', out)[1]


def _replace_access(path: str, sddl: str) -> None:
    """Make sddl the whole access list of path, with nothing taken over from its folder."""
    a, k = ctypes.WinDLL("advapi32", use_last_error=True), ctypes.WinDLL("kernel32")
    convert, get = a.ConvertStringSecurityDescriptorToSecurityDescriptorW, a.GetSecurityDescriptorDacl
    convert.argtypes, convert.restype = (LPCWSTR, DWORD, POINTER(c_void_p), c_void_p), BOOL
    get.argtypes, get.restype = (c_void_p, POINTER(BOOL), POINTER(c_void_p), POINTER(BOOL)), BOOL
    a.SetNamedSecurityInfoW.argtypes = LPCWSTR, c_int, DWORD, c_void_p, c_void_p, c_void_p, c_void_p
    a.SetNamedSecurityInfoW.restype = DWORD
    k.LocalFree.argtypes, k.LocalFree.restype = (c_void_p,), c_void_p
    descriptor, acl, present, default = c_void_p(), c_void_p(), BOOL(), BOOL()
    if not convert(sddl, 1, byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not get(descriptor, byref(present), byref(acl), byref(default)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not (present and acl):  # no list at all would mean access for everyone
            raise OSError("no access list")
        error = a.SetNamedSecurityInfoW(path, 1, 0x80000004, None, None, acl, None)  # a file; PROTECTED_DACL | DACL
        if error:
            raise ctypes.WinError(error)
    finally:
        k.LocalFree(descriptor)


def only_this_user(path: Path) -> str:
    """Mode 0600: this user is the only one on path's access list. Returns what went wrong, '' when nothing did. The list
    is replaced, not edited: a folder Python made with mode 0700 hands down entries that icacls /inheritance:r leaves."""
    try:
        _replace_access(str(path), f"D:P(A;;FA;;;{_my_sid()})")
    except (OSError, subprocess.SubprocessError, TypeError) as e:
        return str(e)
    return ""
