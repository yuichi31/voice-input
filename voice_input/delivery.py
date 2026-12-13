"""Insert text into the active field: clipboard first, restore focus, Ctrl+V via SendInput.

The text is deliberately LEFT on the clipboard afterwards (user's decision) so a missed paste
can always be repeated by hand.
"""
from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes as wt
from dataclasses import dataclass
from enum import Enum

from . import target as target_mod
from .cleanup import to_windows_newlines
from .target import Target

log = logging.getLogger("voice_input.delivery")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
user32.OpenClipboard.argtypes = [wt.HWND]
user32.OpenClipboard.restype = wt.BOOL
user32.CloseClipboard.restype = wt.BOOL
user32.EmptyClipboard.restype = wt.BOOL
user32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short


# ----------------------------------------------------------------------- clipboard
def _open_clipboard(retries: int = 15) -> bool:
    for _ in range(retries):  # another app may hold the clipboard for a few ms
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.03)
    return False


def set_clipboard_text(text: str) -> bool:
    data = text.encode("utf-16-le") + b"\x00\x00"
    if not _open_clipboard():
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        p = kernel32.GlobalLock(h)
        if not p:
            kernel32.GlobalFree(h)
            return False
        ctypes.memmove(p, data, len(data))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            kernel32.GlobalFree(h)  # ownership only transfers on success
            return False
        return True
    finally:
        user32.CloseClipboard()


def get_clipboard_text() -> str | None:
    if not _open_clipboard():
        return None
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p)
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


# ------------------------------------------------------------------------ SendInput
INPUT_KEYBOARD, KEYEVENTF_KEYUP = 1, 0x0002
VK_CONTROL, VK_V = 0x11, 0x56
_MOD_VKS = (0x10, 0x11, 0x12, 0x5B, 0x5C)  # shift ctrl alt lwin rwin


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
user32.SendInput.restype = wt.UINT


def _key(vk: int, up: bool) -> _INPUT:
    i = _INPUT(type=INPUT_KEYBOARD)
    i.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP if up else 0, time=0, dwExtraInfo=0)
    return i


def wait_modifiers_released(timeout: float = 1.5) -> None:
    """The hotkey's own Ctrl/Alt may still be down; pasting then would send Ctrl+Alt+V."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in _MOD_VKS):
            return
        time.sleep(0.02)


def send_ctrl_v() -> bool:
    seq = (_INPUT * 4)(_key(VK_CONTROL, False), _key(VK_V, False), _key(VK_V, True), _key(VK_CONTROL, True))
    sent = user32.SendInput(4, seq, ctypes.sizeof(_INPUT))
    if sent != 4:
        log.warning("SendInput injected %d/4 events (error %d)", sent, ctypes.get_last_error())
    return sent == 4


# ------------------------------------------------------------------------ pipeline
class DeliveryKind(str, Enum):
    INSERTED = "inserted"
    NO_TARGET = "no_target"            # nothing to paste into; text is on the clipboard
    TARGET_GONE = "target_gone"        # the window was closed
    BLOCKED = "blocked"                # elevated window / UIPI
    FOCUS_FAILED = "focus_failed"      # could not bring the window back
    CLIPBOARD_FAILED = "clipboard_failed"


@dataclass(frozen=True)
class DeliveryResult:
    kind: DeliveryKind

    @property
    def inserted(self) -> bool:
        return self.kind is DeliveryKind.INSERTED

    @property
    def on_clipboard(self) -> bool:
        return self.kind is not DeliveryKind.CLIPBOARD_FAILED

    @property
    def message(self) -> str:
        return {
            DeliveryKind.INSERTED: "Inserted",
            DeliveryKind.NO_TARGET: "Copied - no active field, press Ctrl+V",
            DeliveryKind.TARGET_GONE: "Window closed - text copied, press Ctrl+V",
            DeliveryKind.BLOCKED: "Copied - press Ctrl+V (that app is running as admin)",
            DeliveryKind.FOCUS_FAILED: "Copied - press Ctrl+V (couldn't refocus the app)",
            DeliveryKind.CLIPBOARD_FAILED: "Couldn't access the clipboard",
        }[self.kind]


class Deliverer:
    """Dependencies are injectable so the decision logic is unit-testable without a desktop."""

    def __init__(self, set_clipboard=set_clipboard_text, targets=target_mod,
                 paste=send_ctrl_v, wait_mods=wait_modifiers_released, settle_s: float = 0.04):
        self._set_clipboard, self._t, self._paste = set_clipboard, targets, paste
        self._wait_mods, self._settle = wait_mods, settle_s

    def deliver(self, text: str, target: Target | None) -> DeliveryResult:
        if not self._set_clipboard(to_windows_newlines(text)):
            return DeliveryResult(DeliveryKind.CLIPBOARD_FAILED)
        if target is None:
            return DeliveryResult(DeliveryKind.NO_TARGET)
        if not self._t.is_alive(target):
            return DeliveryResult(DeliveryKind.TARGET_GONE)
        if self._t.is_elevated_target(target):
            return DeliveryResult(DeliveryKind.BLOCKED)
        if not self._t.restore(target):
            return DeliveryResult(DeliveryKind.FOCUS_FAILED)
        self._wait_mods()
        time.sleep(self._settle)  # let the target process WM_SETFOCUS before the keystroke
        if not self._paste():
            return DeliveryResult(DeliveryKind.BLOCKED)
        return DeliveryResult(DeliveryKind.INSERTED)
