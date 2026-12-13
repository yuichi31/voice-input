"""Global hotkey via Win32 RegisterHotKey (no keyboard hook, no admin rights).

RegisterHotKey delivers WM_HOTKEY to the registering thread, so a dedicated thread owns a
message loop; callbacks are invoked from that thread (the UI marshals them with Qt signals).
Esc is only registered while recording so it never breaks Esc in other apps otherwise.
"""
from __future__ import annotations

import ctypes
import logging
import queue
import threading
from ctypes import wintypes as wt
from typing import Callable

log = logging.getLogger("voice_input.hotkey")

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MODS = {"alt": MOD_ALT, "ctrl": MOD_CONTROL, "control": MOD_CONTROL, "shift": MOD_SHIFT,
         "win": MOD_WIN, "super": MOD_WIN}
_KEYS = {"space": 0x20, "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
         "backspace": 0x08, "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
         "pageup": 0x21, "pagedown": 0x22, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28}
_KEYS.update({f"f{i}": 0x6F + i for i in range(1, 25)})
_KEYS.update({c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"})

WM_HOTKEY, WM_APP, WM_QUIT = 0x0312, 0x8000, 0x0012
ERROR_HOTKEY_ALREADY_REGISTERED = 1409
ID_MAIN, ID_ESC = 1, 2


class HotkeyError(Exception):
    pass


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+alt+space' -> (modifiers, virtual-key). Needs at least one modifier."""
    if not isinstance(spec, str) or not spec.strip():
        raise HotkeyError("empty hotkey")
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    mods, vk = 0, None
    for p in parts:
        if p in _MODS:
            mods |= _MODS[p]
        elif p in _KEYS and vk is None:
            vk = _KEYS[p]
        else:
            raise HotkeyError(f"unknown or duplicate key '{p}' in hotkey '{spec}'")
    if vk is None:
        raise HotkeyError(f"hotkey '{spec}' has no main key")
    if not mods:
        raise HotkeyError(f"hotkey '{spec}' needs a modifier (ctrl/alt/shift/win)")
    return mods, vk


def format_hotkey(spec: str) -> str:
    return "+".join(p.strip().capitalize() for p in spec.split("+") if p.strip())


user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
user32.RegisterHotKey.restype = wt.BOOL
user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wt.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostThreadMessageW.restype = wt.BOOL
kernel32.GetCurrentThreadId.restype = wt.DWORD


class HotkeyManager(threading.Thread):
    def __init__(self, on_toggle: Callable[[], None], on_cancel: Callable[[], None]):
        super().__init__(name="hotkey", daemon=True)
        self._on_toggle, self._on_cancel = on_toggle, on_cancel
        self._tid = 0
        self._ready = threading.Event()
        self._cmds: "queue.Queue[tuple[Callable, threading.Event, list]]" = queue.Queue()
        self._registered: set[int] = set()

    # -- thread body
    def run(self) -> None:
        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, WM_APP, WM_APP, 0)  # create the message queue
        self._tid = kernel32.GetCurrentThreadId()
        self._ready.set()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r <= 0:
                break
            if msg.message == WM_HOTKEY:
                try:
                    (self._on_toggle if msg.wParam == ID_MAIN else self._on_cancel)()
                except Exception:  # never let a callback kill the loop
                    log.exception("hotkey callback failed")
            elif msg.message == WM_APP:
                while not self._cmds.empty():
                    fn, done, out = self._cmds.get_nowait()
                    try:
                        out.append(fn())
                    except Exception as e:  # returned to caller
                        out.append(e)
                    done.set()
        for hid in list(self._registered):
            user32.UnregisterHotKey(None, hid)

    def _invoke(self, fn: Callable):
        if not self._ready.wait(2):
            raise HotkeyError("hotkey thread did not start")
        done, out = threading.Event(), []
        self._cmds.put((fn, done, out))
        user32.PostThreadMessageW(self._tid, WM_APP, 0, 0)
        if not done.wait(3):
            raise HotkeyError("hotkey thread is not responding")
        if isinstance(out[0], Exception):
            raise out[0]
        return out[0]

    # -- public API
    def register(self, spec: str) -> None:
        mods, vk = parse_hotkey(spec)

        def _do():
            if not user32.RegisterHotKey(None, ID_MAIN, mods | MOD_NOREPEAT, vk):
                err = ctypes.get_last_error()
                if err == ERROR_HOTKEY_ALREADY_REGISTERED:
                    raise HotkeyError(f"{format_hotkey(spec)} is already used by another app")
                raise HotkeyError(f"could not register {format_hotkey(spec)} (error {err})")
            self._registered.add(ID_MAIN)
        self._invoke(_do)
        log.info("hotkey registered")

    def set_cancel_enabled(self, enabled: bool) -> None:
        """Register/unregister the global Esc while a recording is in progress."""
        def _do():
            if enabled and ID_ESC not in self._registered:
                if user32.RegisterHotKey(None, ID_ESC, MOD_NOREPEAT, 0x1B):
                    self._registered.add(ID_ESC)
                else:
                    log.warning("could not register Esc (another app owns it)")
            elif not enabled and ID_ESC in self._registered:
                user32.UnregisterHotKey(None, ID_ESC)
                self._registered.discard(ID_ESC)
        try:
            self._invoke(_do)
        except HotkeyError:
            log.warning("cancel-key update failed")

    def stop(self) -> None:
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
