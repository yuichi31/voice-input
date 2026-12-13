"""Remember which window the user was typing into, and bring it back before pasting."""
from __future__ import annotations

import ctypes
import logging
import os
import time
from ctypes import wintypes as wt
from dataclasses import dataclass

log = logging.getLogger("voice_input.target")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.IsIconic.argtypes = [wt.HWND]
user32.IsIconic.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.AttachThreadInput.restype = wt.BOOL
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.GetCurrentThreadId.restype = wt.DWORD
advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
advapi32.OpenProcessToken.restype = wt.BOOL
advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD,
                                         ctypes.POINTER(wt.DWORD)]
advapi32.GetTokenInformation.restype = wt.BOOL

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x8
TokenElevation = 20
ERROR_ACCESS_DENIED = 5
SW_RESTORE = 9
_OWN_PID = os.getpid()


@dataclass(frozen=True)
class Target:
    hwnd: int
    pid: int
    process: str  # lower-case exe name, e.g. "notepad.exe"


def foreground_hwnd() -> int:
    return user32.GetForegroundWindow() or 0


def pid_of(hwnd: int) -> int:
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def process_name(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wt.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
    finally:
        kernel32.CloseHandle(h)
    return ""


def capture() -> Target | None:
    """The current foreground window, or None if there is none / it is our own bubble."""
    hwnd = foreground_hwnd()
    if not hwnd:
        return None
    pid = pid_of(hwnd)
    if pid == _OWN_PID:
        return None
    return Target(hwnd, pid, process_name(pid))


def is_alive(t: Target) -> bool:
    """Window still exists and still belongs to the same process (handles hwnd reuse)."""
    return bool(user32.IsWindow(t.hwnd)) and pid_of(t.hwnd) == t.pid


def _we_are_elevated() -> bool:
    try:
        return bool(shell32.IsUserAnAdmin())
    except OSError:
        return False


def is_elevated_target(t: Target) -> bool:
    """True if the target runs elevated while we do not (Windows UIPI blocks our input then)."""
    if _we_are_elevated():
        return False
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, t.pid)
    if not h:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        tok = wt.HANDLE()
        if not advapi32.OpenProcessToken(h, TOKEN_QUERY, ctypes.byref(tok)):
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            elev = wt.DWORD(0)
            ret = wt.DWORD(0)
            if advapi32.GetTokenInformation(tok, TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev),
                                            ctypes.byref(ret)):
                return bool(elev.value)
            return False
        finally:
            kernel32.CloseHandle(tok)
    finally:
        kernel32.CloseHandle(h)


def _wait_foreground(hwnd: int, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if foreground_hwnd() == hwnd:
            return True
        time.sleep(0.01)
    return foreground_hwnd() == hwnd


def restore(t: Target) -> bool:
    """Bring the target back to the foreground. Returns True only if it is verified foreground."""
    if foreground_hwnd() == t.hwnd:
        return True
    if user32.IsIconic(t.hwnd):
        user32.ShowWindow(t.hwnd, SW_RESTORE)
    if user32.SetForegroundWindow(t.hwnd) and _wait_foreground(t.hwnd, 0.3):
        return True
    # Fallback: share input state with the current foreground thread so Windows allows the switch.
    fg = foreground_hwnd()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    me = kernel32.GetCurrentThreadId()
    attached = bool(fg_tid and fg_tid != me and user32.AttachThreadInput(me, fg_tid, True))
    try:
        user32.BringWindowToTop(t.hwnd)
        user32.SetForegroundWindow(t.hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(me, fg_tid, False)
    return _wait_foreground(t.hwnd, 0.5)


def find_by_process(name: str) -> Target | None:
    """First visible, titled top-level window of a process (test helper for --target-process)."""
    found: list[Target] = []
    proto = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
            pid = pid_of(hwnd)
            if process_name(pid) == name.lower():
                found.append(Target(int(hwnd), pid, name.lower()))
                return False
        return True

    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.EnumWindows.argtypes = [proto, wt.LPARAM]
    user32.EnumWindows(proto(cb), 0)
    return found[0] if found else None


class ForegroundTracker:
    """Remembers the last foreground window that is not ours (used if the bubble menu had focus)."""

    def __init__(self):
        self.last: Target | None = None

    def poll(self) -> None:
        t = capture()
        if t is not None:
            self.last = t
