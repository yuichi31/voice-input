"""Checkpoint: clicking the bubble must not steal focus from the app being typed into.

Starts Notepad, shows the real Bubble, makes Notepad the foreground window, clicks the bubble with a REAL
OS mouse event (SetCursorPos + mouse_event), right-clicks it (menu), and verifies Notepad is still foreground.
Uses a stub recorder/transcriber so no microphone or network is needed.

    python tools/focus_check.py
"""
import ctypes
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
deps = os.path.join(ROOT, ".libs")
if os.path.isfile(os.path.join(deps, "PySide6", "__init__.py")):
    sys.path.insert(0, deps)

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from voice_input import target as T
from voice_input.app import Controller
from voice_input.config import Settings
from voice_input.recorder import Recording
from voice_input.ui import Bubble, has_no_activate

user32 = ctypes.windll.user32


class StubRecorder:
    level = 0.2
    def start(self): pass
    def stop(self): return Recording(b"", 0.1, 0, 0.0)   # silent -> "Didn't catch that", no network
    def abort(self): pass


class Stub:
    def warm(self): pass


def click(x, y, right=False):
    user32.SetCursorPos(x, y)
    down, up = (0x0008, 0x0010) if right else (0x0002, 0x0004)
    user32.mouse_event(down, 0, 0, 0, 0)
    time.sleep(0.05)
    user32.mouse_event(up, 0, 0, 0, 0)


def main():
    app = QApplication([])
    np = subprocess.Popen(["notepad.exe"])
    time.sleep(2.5)
    notepad = T.find_by_process("notepad.exe")
    assert notepad, "notepad window not found"
    settings = Settings(path=None)
    settings.bubble_pos = None
    ctl = Controller(recorder=StubRecorder(), transcriber=Stub(), deliverer=None,
                     capture=T.capture, get_cleanup=lambda: True)
    bubble = Bubble(ctl, settings)
    ctl._on_event = lambda ev: bubble.event_signal.emit(ev)
    bubble.show_bubble()
    results = {}

    def step1():
        T.restore(notepad)
        results["fg_before"] = T.foreground_hwnd() == notepad.hwnd
        g = bubble.geometry()
        dpr = bubble.devicePixelRatioF()
        cx, cy = int((g.x() + g.width() / 2) * dpr), int((g.y() + g.height() / 2) * dpr)
        click(cx, cy)                      # left click: toggles recording (stub)
        QTimer.singleShot(600, step2)
        results["xy"] = (cx, cy)

    def step2():
        results["fg_after_left_click"] = T.foreground_hwnd() == notepad.hwnd
        results["state_after_click"] = ctl.state.value
        click(*results["xy"], right=True)  # right click opens the QMenu
        QTimer.singleShot(700, step3)

    def step3():
        results["fg_after_right_click"] = T.foreground_hwnd() == notepad.hwnd
        user32.keybd_event(0x1B, 0, 0, 0); user32.keybd_event(0x1B, 0, 2, 0)  # Esc closes the menu
        QTimer.singleShot(400, finish)

    def finish():
        results["fg_after_menu_closed"] = T.foreground_hwnd() == notepad.hwnd
        results["WS_EX_NOACTIVATE"] = has_no_activate(bubble)
        np.terminate()
        for k, v in results.items():
            print(f"{k}: {v}")
        # Left click, and right click (pins the glass settings panel), must never steal focus.
        ok = all(results[k] for k in ("fg_before", "fg_after_left_click", "fg_after_right_click",
                                      "fg_after_menu_closed", "WS_EX_NOACTIVATE"))
        print("RESULT:", "PASS - clicking the bubble never took focus" if ok else "FAIL")
        app.exit(0 if ok else 1)

    QTimer.singleShot(500, step1)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
