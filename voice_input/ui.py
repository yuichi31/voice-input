"""Floating bubble (Apple-style dark material) + hover/settings panel + transcript snippet bubbles.

Nothing here may take focus, otherwise pasting would go to the wrong place. Layers of protection on every
window: Qt.WindowDoesNotAcceptFocus + Qt.Tool, WA_ShowWithoutActivating, the native WS_EX_NOACTIVATE style,
and (bubble) answering WM_MOUSEACTIVATE with MA_NOACTIVATE. The settings panel is custom-painted (no QMenu),
because a Qt popup menu does take the foreground while it is open.
"""
from __future__ import annotations

import ctypes
import math
import time
from collections import deque
from ctypes import wintypes as wt

from PySide6.QtCore import QEasingCurve, QPointF, QPropertyAnimation, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from .app import Controller, Event, State
from .config import DEFAULT_MODELS
from .delivery import set_clipboard_text
from .hotkey import format_hotkey

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST = 0x08000000, 0x00000080, 0x00000008
WM_MOUSEACTIVATE, MA_NOACTIVATE = 0x0021, 3
SIZE = 56          # window height / idle width
BASE_R = 16.8      # circle radius (was 28: -40%)
BARS = 6           # short smoothed history of the mic level; drives the recording glow
FLAGS = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t

COLORS = {  # Apple system colours (dark appearance)
    State.IDLE: QColor(255, 255, 255, 215), State.RECORDING: QColor("#ff453a"), State.TRANSCRIBING: QColor("#0a84ff"),
    State.CLEANING: QColor("#bf5af2"), State.INSERTING: QColor("#0a84ff"), State.DONE: QColor("#30d158"),
    State.ERROR: QColor("#ff9f0a"),
}
NOTICE = QColor("#ffd60a")  # done, but only copied to the clipboard
BUSY = (State.RECORDING, State.TRANSCRIBING, State.CLEANING, State.INSERTING)


FRIENDLY = {"chrome": "Chrome", "msedge": "Edge", "firefox": "Firefox", "code": "VS Code", "winword": "Word",
            "excel": "Excel", "powerpnt": "PowerPoint", "outlook": "Outlook", "notepad": "Notepad", "slack": "Slack",
            "teams": "Teams", "ms-teams": "Teams", "discord": "Discord", "windowsterminal": "Terminal",
            "explorer": "Explorer", "onenote": "OneNote", "obsidian": "Obsidian", "notion": "Notion",
            "whatsapp": "WhatsApp", "telegram": "Telegram", "cursor": "Cursor", "brave": "Brave", "opera": "Opera"}
def friendly_app(name: str) -> str:
    """'chrome.exe' -> 'Chrome', 'notepad.exe' -> 'Notepad' (display only)."""
    base = (name or "").strip()
    if base.lower().endswith(".exe"):
        base = base[:-4]
    if not base:
        return ""
    known = FRIENDLY.get(base.lower())
    if known:
        return known
    base = base.replace("_", " ").replace("-", " ")
    return base[:1].upper() + base[1:] if base.islower() else base
def make_no_activate(widget: QWidget) -> None:
    """Add the native no-activate style bits (call after the native window exists)."""
    hwnd = int(widget.winId())
    ex = _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)


def has_no_activate(widget: QWidget) -> bool:
    return bool(_user32.GetWindowLongPtrW(int(widget.winId()), GWL_EXSTYLE) & WS_EX_NOACTIVATE)


def paint_glass(p: QPainter, rect: QRectF, radius: float, boost: float = 0.0) -> None:
    """Apple-style HUD material: near-black, slightly translucent, flat, with a hairline edge. No gloss."""
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    p.fillPath(path, QColor(int(30 + 22 * boost), int(30 + 22 * boost), int(32 + 22 * boost), 242))
    p.setPen(QPen(QColor(255, 255, 255, 30), 1))
    p.setBrush(Qt.NoBrush)
    p.drawPath(path)
class FadingWindow(QWidget):
    """Frameless, never-focused window that fades in and out."""

    def __init__(self):
        super().__init__()
        self.setWindowFlags(FLAGS)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.NoFocus)
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._fade.finished.connect(self._after_fade)
        self._hiding = False

    def fade_in(self, ms: int = 160) -> None:
        self._fade.stop()
        self._hiding = False
        if not self.isVisible():
            self.setWindowOpacity(0.0)
            self.show()
            make_no_activate(self)
        self._fade.setDuration(ms)
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(1.0)
        self._fade.start()

    def fade_out(self, ms: int = 220) -> None:
        if not self.isVisible() or self._hiding:
            return
        self._hiding = True
        self._fade.stop()
        self._fade.setDuration(ms)
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.start()

    def _after_fade(self) -> None:
        if self._hiding:
            self.hide()
            self._hiding = False


class Toast(FadingWindow):
    """Glass snippet bubble next to the bubble: status, live preview, inserted-text snippet, errors."""

    def __init__(self):
        super().__init__()
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._label = QLabel(self)
        self._label.setWordWrap(True)
        self._label.setMaximumWidth(270)
        self._label.setStyleSheet("color:rgba(255,255,255,235);background:transparent;font:10pt 'Segoe UI';")
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self.fade_out)

    def show_text(self, text: str, anchor: QWidget, ms: int = 0) -> None:
        self._label.setText(text)
        self._label.adjustSize()
        self._label.move(14, 10)
        self.resize(self._label.width() + 28, self._label.height() + 20)
        self.place(anchor)
        self.fade_in()
        self._timer.stop()
        if ms:
            self._timer.start(ms)

    def place(self, anchor: QWidget) -> None:
        screen = QApplication.screenAt(anchor.geometry().center()) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        x = anchor.x() - self.width() - 6
        if x < area.left():
            x = anchor.x() + anchor.width() + 6
        y = min(max(anchor.y() + (anchor.height() - self.height()) // 2, area.top()), area.bottom() - self.height())
        self.move(x, y)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        paint_glass(p, QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 10)


class Panel(FadingWindow):
    """Hover / right-click panel: toggles, hotkey, model, recent snippets, retry, quit. Custom painted."""
    W = 244

    def __init__(self, bubble: "Bubble"):
        super().__init__()
        self.b = bubble
        self.setMouseTracking(True)
        self._rows: list[dict] = []
        self._hot = -1
        self._model_open = False
        self._copied = -1
        self._copied_timer = QTimer(self, singleShot=True)
        self._copied_timer.timeout.connect(self._clear_copied)
        self.rebuild()

    # -- content
    def rebuild(self) -> None:
        s, c = self.b.settings, self.b.c
        rows = [dict(kind="title", text="Voice input", h=30)]
        rows.append(dict(kind="toggle", text="Clean up text", on=s.cleanup, key="cleanup", h=28))
        rows.append(dict(kind="toggle", text="Auto-stop on pause", on=s.auto_stop, key="auto_stop", h=28))
        rows.append(dict(kind="stepper", text="Pause length", value=s.auto_stop_silence_s, on=s.auto_stop, h=28))
        rows.append(dict(kind="info", text="Hotkey", value=format_hotkey(s.hotkey), h=26))
        rows.append(dict(kind="model", text="Model", value=s.models[0].split("/")[-1], h=26))
        if self._model_open:
            for m in DEFAULT_MODELS:
                rows.append(dict(kind="choice", text=m.split("/")[-1], key=m, on=(m == s.models[0]), h=24))
        if self.b.history:
            rows.append(dict(kind="section", text="Recent (this session only)", h=26))
            for n, snip in enumerate(list(self.b.history)[:3]):
                rows.append(dict(kind="snip", text=snip, idx=n, h=24))
        if c.can_retry:
            rows.append(dict(kind="action", text="Retry last recording", key="retry", h=28))
        rows.append(dict(kind="action", text="Quit", key="quit", h=28))
        y = 8
        for r in rows:
            r["y"] = y
            y += r["h"]
        self._rows = rows
        self.resize(self.W, y + 8)
        self.update()

    # -- painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        paint_glass(p, QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 10)
        fm_font = QFont("Segoe UI", 9)
        for i, r in enumerate(self._rows):
            rect = QRectF(10, r["y"], self.W - 20, r["h"])
            if i == self._hot and r["kind"] in ("toggle", "action", "model", "choice", "snip"):
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 22))
                p.drawRoundedRect(rect.adjusted(-2, 1, 2, -1), 6, 6)
            kind = r["kind"]
            if kind == "title":
                p.setPen(QColor(255, 255, 255, 235))
                p.setFont(QFont("Segoe UI", 10, QFont.Weight.DemiBold))
                p.drawText(rect.adjusted(4, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])
            elif kind == "section":
                p.setPen(QColor(255, 255, 255, 120))
                p.setFont(QFont("Segoe UI", 8))
                p.drawText(rect.adjusted(4, 4, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])
            elif kind == "toggle":
                p.setPen(QColor(255, 255, 255, 225))
                p.setFont(fm_font)
                p.drawText(rect.adjusted(4, 0, -48, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])
                self._switch(p, QRectF(rect.right() - 36, rect.center().y() - 8, 32, 16), r["on"])
            elif kind == "info":
                p.setFont(fm_font)
                p.setPen(QColor(255, 255, 255, 150))
                p.drawText(rect.adjusted(4, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])
                p.setPen(QColor(255, 255, 255, 220))
                p.drawText(rect.adjusted(0, 0, -4, 0), Qt.AlignVCenter | Qt.AlignRight, r["value"])
            elif kind == "stepper":
                a = 225 if r["on"] else 90
                p.setFont(fm_font)
                p.setPen(QColor(255, 255, 255, a))
                p.drawText(rect.adjusted(4, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])
                cy = rect.center().y()
                p.setPen(QPen(QColor(255, 255, 255, a), 1.6, Qt.SolidLine, Qt.RoundCap))
                mx, px = rect.right() - 62, rect.right() - 12
                p.drawLine(QPointF(mx - 4, cy), QPointF(mx + 4, cy))                       # minus
                p.drawLine(QPointF(px - 4, cy), QPointF(px + 4, cy))                       # plus
                p.drawLine(QPointF(px, cy - 4), QPointF(px, cy + 4))
                p.setPen(QColor(255, 255, 255, a))
                p.drawText(QRectF(mx + 6, rect.top(), px - mx - 12, rect.height()), Qt.AlignCenter, f"{r['value']:g}s")
            elif kind == "model":
                p.setFont(fm_font)
                p.setPen(QColor(255, 255, 255, 225))
                p.drawText(rect.adjusted(4, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])
                p.setPen(QColor(255, 255, 255, 150))
                p.drawText(rect.adjusted(0, 0, -18, 0), Qt.AlignVCenter | Qt.AlignRight, r["value"])
                self._chevron(p, rect.right() - 8, rect.center().y(), self._model_open)
            elif kind == "choice":
                p.setFont(QFont("Segoe UI", 9))
                p.setPen(QColor(255, 255, 255, 225 if r["on"] else 160))
                p.drawText(rect.adjusted(18, 0, -22, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])
                if r["on"]:
                    p.setPen(QPen(QColor("#0a84ff"), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                    cx, cy = rect.right() - 12, rect.center().y()
                    p.drawPolyline([QPointF(cx - 4, cy), QPointF(cx - 1, cy + 3), QPointF(cx + 4, cy - 3)])
            elif kind == "snip":
                p.setFont(QFont("Segoe UI", 8))
                p.setPen(QColor(255, 255, 255, 190))
                el = QFontMetrics(p.font()).elidedText(r["text"], Qt.ElideRight, int(rect.width() - 30))
                p.drawText(rect.adjusted(4, 0, -22, 0), Qt.AlignVCenter | Qt.AlignLeft, el)
                self._copy_icon(p, rect.right() - 10, rect.center().y(), self._copied == r["idx"])
            elif kind == "action":
                p.setFont(fm_font)
                p.setPen(QColor("#ff453a") if r["key"] == "quit" else QColor(255, 255, 255, 225))
                p.drawText(rect.adjusted(4, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, r["text"])

    @staticmethod
    def _chevron(p: QPainter, x: float, y: float, up: bool) -> None:
        p.setPen(QPen(QColor(255, 255, 255, 140), 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        d = -2 if up else 2
        p.drawPolyline([QPointF(x - 3, y - d), QPointF(x, y + d), QPointF(x + 3, y - d)])
    @staticmethod
    def _copy_icon(p: QPainter, x: float, y: float, done: bool) -> None:
        """Small 'copy' glyph (two overlapping rounded squares); a green tick right after copying."""
        if done:
            p.setPen(QPen(QColor("#30d158"), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPolyline([QPointF(x - 4, y), QPointF(x - 1, y + 3), QPointF(x + 4, y - 3)])
            return
        p.setPen(QPen(QColor(255, 255, 255, 150), 1.2))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(x - 5, y - 2, 7, 7), 1.5, 1.5)
        p.drawRoundedRect(QRectF(x - 2, y - 5, 7, 7), 1.5, 1.5)
    def _clear_copied(self) -> None:
        self._copied = -1
        self.update()
    @staticmethod
    def _switch(p: QPainter, rect: QRectF, on: bool) -> None:
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#30d158") if on else QColor(120, 120, 128, 120))
        p.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        d = rect.height() - 4
        x = rect.right() - d - 2 if on else rect.left() + 2
        p.setBrush(QColor("white"))
        p.drawEllipse(QRectF(x, rect.top() + 2, d, d))

    # -- interaction
    def _row_at(self, y: float) -> int:
        for i, r in enumerate(self._rows):
            if r["y"] <= y < r["y"] + r["h"]:
                return i
        return -1

    def enterEvent(self, e):
        self.b.cancel_hide()

    def leaveEvent(self, e):
        self._hot = -1
        self.update()
        self.b.schedule_hide()

    def mouseMoveEvent(self, e):
        i = self._row_at(e.position().y())
        if i != self._hot:
            self._hot = i
            self.update()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        i = self._row_at(e.position().y())
        if i < 0:
            return
        r = self._rows[i]
        if r["kind"] == "toggle":
            self.b.set_option(r["key"], not r["on"])
            self.rebuild()
        elif r["kind"] == "stepper":
            right = self.W - 10
            x = e.position().x()
            step = 1.0 if x >= right - 24 else -1.0 if right - 74 <= x <= right - 50 else 0.0
            if step:
                self.b.set_pause(self.b.settings.auto_stop_silence_s + step)
                self.rebuild()
        elif r["kind"] == "model":
            self._model_open = not self._model_open
            self.rebuild()
        elif r["kind"] == "choice":
            self.b.set_model(r["key"])
            self._model_open = False
            self.rebuild()
        elif r["kind"] == "snip":
            text = list(self.b.history)[r["idx"]]
            set_clipboard_text(text.replace("\r\n", "\n").replace("\n", "\r\n"))
            self._copied = r["idx"]
            self._copied_timer.start(1200)
            self.update()
        elif r["kind"] == "action":
            if r["key"] == "retry":
                self.b.hide_panel()
                self.b.c.retry()
            elif r["key"] == "quit":
                self.b._quit()


class Bubble(QWidget):
    event_signal = Signal(object)

    def __init__(self, controller: Controller, settings, tracker=None, on_quit=None, hotkey_note: str = ""):
        super().__init__()
        self.c, self.settings, self.on_quit = controller, settings, on_quit
        self.hotkey_note = hotkey_note
        self.setWindowFlags(FLAGS)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedSize(SIZE, SIZE)
        self.state, self.notice, self.app_name = State.IDLE, False, ""
        self.history: deque[str] = deque(maxlen=5)   # in memory only, cleared on quit
        self._rec_t0 = 0.0
        self._press = None
        self._press_global = None
        self._dragging = False
        self._pinned = False
        self._phase = 0.0
        self._levels: deque[float] = deque([0.0] * BARS, maxlen=BARS)   # mic level history
        self._tick_n = 0
        self._hover = 0.0       # 0..1 eased hover amount (only brightens the surface)
        self._hover_goal = 0.0
        self._toast = Toast()
        self._panel = Panel(self)
        self._reset_timer = QTimer(self, singleShot=True)
        self._reset_timer.timeout.connect(self.c.reset)
        self._show_timer = QTimer(self, singleShot=True)
        self._show_timer.timeout.connect(self.show_panel)
        self._hide_timer = QTimer(self, singleShot=True)
        self._hide_timer.timeout.connect(self._hide_if_unpinned)
        self._anim = QTimer(self)
        self._anim.setInterval(33)
        self._anim.timeout.connect(self._tick)
        self.event_signal.connect(self._on_event)  # cross-thread safe: queued onto the GUI thread
        self._place()

    # ---------------------------------------------------------------- window plumbing
    def _place(self) -> None:
        screen = QApplication.primaryScreen().availableGeometry()
        pos = self.settings.bubble_pos
        if pos and any(s.availableGeometry().contains(pos[0] + SIZE // 2, pos[1] + SIZE // 2)
                       for s in QApplication.screens()):
            self.move(pos[0], pos[1])  # saved position only if still on a connected monitor
        else:
            self.move(screen.right() - SIZE - 40, screen.bottom() - SIZE - 80)

    def show_bubble(self) -> None:
        self.show()
        make_no_activate(self)

    def nativeEvent(self, event_type, message):
        try:
            if event_type == b"windows_generic_MSG" or bytes(event_type) == b"windows_generic_MSG":
                msg = wt.MSG.from_address(int(message))
                if msg.message == WM_MOUSEACTIVATE:
                    return True, MA_NOACTIVATE
        except Exception:
            pass
        return super().nativeEvent(event_type, message)

    # ---------------------------------------------------------------- panel control
    def show_panel(self) -> None:
        if self.state in BUSY or self._dragging:
            return
        self._toast.fade_out(120)
        self._panel.rebuild()
        screen = QApplication.screenAt(self.geometry().center()) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        w, h = self._panel.width(), self._panel.height()
        x = self.x() - w - 6
        if x < area.left():
            x = self.x() + self.width() + 6
        y = min(max(self.y() + (self.height() - h) // 2, area.top()), area.bottom() - h)
        self._panel.move(x, y)
        self._panel.fade_in()

    def hide_panel(self) -> None:
        self._pinned = False
        self._show_timer.stop()
        self._panel.fade_out(150)

    def schedule_hide(self) -> None:
        if not self._pinned:
            self._hide_timer.start(450)

    def cancel_hide(self) -> None:
        self._hide_timer.stop()

    def _hide_if_unpinned(self) -> None:
        if not self._pinned and not self._panel.underMouse() and not self.underMouse():
            self._panel.fade_out(150)

    def set_model(self, model: str) -> None:
        """Chosen model goes first, the others stay as fallbacks. Applies to the next recording."""
        order = [model] + [m for m in DEFAULT_MODELS if m != model]
        self.settings.models = order
        self.c.transcriber.models = list(order)
        self.settings.save()
    def set_pause(self, seconds: float) -> None:
        """Silence needed before auto-stop; 1-10 s. The controller reads it live, so it applies immediately."""
        self.settings.auto_stop_silence_s = float(min(10.0, max(1.0, seconds)))
        self.settings.save()
    def set_option(self, key: str, value: bool) -> None:
        setattr(self.settings, key, value)
        self.settings.save()

    # ---------------------------------------------------------------- toast / events
    def say(self, text: str, ms: int = 0) -> None:
        if self._panel.isVisible() and not self._panel._hiding:
            return  # don't stack two glass windows on top of each other
        self._toast.show_text(text, self, ms)

    def _on_event(self, ev: Event) -> None:
        if ev.kind == "partial":
            if ev.text:
                self.say(ev.text if len(ev.text) < 140 else "..." + ev.text[-137:])
            return
        self.state = ev.state
        self.notice = ev.state is State.DONE and ev.kind == "clipboard"
        self.app_name = ev.app
        self._reset_timer.stop()
        if ev.state in BUSY:
            self._panel.fade_out(100)
            self._pinned = False
        if ev.state is State.RECORDING:
            self._rec_t0 = time.monotonic()
            self._levels.extend([0.0] * BARS)
            self.say(f"Listening... ({friendly_app(self.app_name) or 'no target'})", 0)
        elif ev.state is State.TRANSCRIBING:
            self.say("Transcribing...")
        elif ev.state is State.INSERTING:
            self.say("Inserting...")
        elif ev.state is State.DONE:
            if ev.text:
                self.history.appendleft(ev.text)
            self.say((ev.message + "\n" if ev.kind == "clipboard" else "") + ev.text, 3800)
            self._reset_timer.start(3800)
        elif ev.state is State.ERROR:
            self.say(ev.message, 5000)
            self._reset_timer.start(5000)
        elif ev.state is State.IDLE:
            if ev.message:
                self.say(ev.message, 1200)
            else:
                self._toast.fade_out()
        self._ensure_anim()
        self.update()

    # ---------------------------------------------------------------- animation
    def _ensure_anim(self) -> None:
        if (self.state in BUSY or abs(self._hover - self._hover_goal) > 0.01) and not self._anim.isActive():
            self._anim.start()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.12) % (2 * math.pi)
        self._hover += (self._hover_goal - self._hover) * 0.28
        self._tick_n += 1
        if self.state is State.RECORDING:
            if self._tick_n % 2 == 0:
                lv = min(1.0, float(getattr(self.c.recorder, "level", 0.0)) * 4.0) ** 0.8
                self._levels.append(max(lv, self._levels[-1] * 0.6))   # fast attack, soft release
        elif any(self._levels):
            self._levels.extend([0.0])
        if abs(self._hover - self._hover_goal) < 0.01:
            self._hover = self._hover_goal
        if self.state is State.RECORDING:
            left = int(self.c.max_seconds - (time.monotonic() - self._rec_t0))
            if left <= 15:
                self.say(f"Listening... auto-stops in {left}s", 0)
        if self.state not in BUSY and self._hover == self._hover_goal:
            self._anim.stop()
        self.update()

    def enterEvent(self, e):
        self._hover_goal = 1.0
        self.cancel_hide()
        if self.state not in BUSY:
            self._show_timer.start(260)
        self._ensure_anim()

    def leaveEvent(self, e):
        self._hover_goal = 0.0
        self._show_timer.stop()
        self.schedule_hide()
        self._ensure_anim()

    # ---------------------------------------------------------------- painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pressed = self._press is not None and not self._dragging
        s = self.state
        color = NOTICE if self.notice else COLORS[s]
        cy = SIZE / 2
        r = BASE_R * (1.0 + 0.14 * self._hover) * (0.93 if pressed else 1.0)   # eased hover grow, press squash
        c = QPointF(self.width() / 2, cy)
        # matte glow: flat translucent rings (no gradient, no sheen). Hover = soft glow; recording = glow that
        # breathes with your voice, which is the "I'm listening" signal.
        lv = self._levels[-1] if s is State.RECORDING else 0.0
        amount = max(self._hover, 0.55 + 0.45 * lv if s is State.RECORDING else 0.0)
        if amount > 0.01:
            p.setPen(Qt.NoPen)
            boost = 1.0 + 1.6 * lv
            for extra, a in ((7.0, 22), (3.5, 38)):
                glow = QColor(color)
                glow.setAlpha(min(255, int(a * amount)))
                p.setBrush(glow)
                rr = r + extra * amount * boost
                p.drawEllipse(c, rr, rr)
        paint_glass(p, QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r), r, 0.25 * self._hover)
        if s is State.RECORDING:
            secs = int(time.monotonic() - self._rec_t0)
            p.setPen(QColor(255, 255, 255, 235))
            p.setFont(QFont("Segoe UI", 7, QFont.Weight.DemiBold))
            p.drawText(QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r), Qt.AlignCenter, f"{secs // 60}:{secs % 60:02d}")
            return
        p.save()
        p.translate(c)
        p.scale(0.58, 0.58)
        p.setPen(QPen(color, 3.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        if s in (State.TRANSCRIBING, State.CLEANING, State.INSERTING):
            p.drawArc(QRectF(-14, -14, 28, 28), int(-self._phase * 180 / math.pi * 16), 100 * 16)
        elif s is State.DONE:
            p.drawPolyline([QPointF(-10, 0), QPointF(-3, 8), QPointF(11, -8)])
        elif s is State.ERROR:
            p.drawLine(QPointF(0, -11), QPointF(0, 2))
            p.drawPoint(QPointF(0, 10))
        else:  # idle: microphone glyph
            p.setBrush(color)
            p.drawRoundedRect(QRectF(-5, -14, 10, 18), 5, 5)
            p.setBrush(Qt.NoBrush)
            p.drawArc(QRectF(-10, -10, 20, 20), 200 * 16, 140 * 16)
            p.drawLine(QPointF(0, 10), QPointF(0, 14))
        p.restore()
    # ---------------------------------------------------------------- mouse
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._press = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._press_global = e.globalPosition().toPoint()
            self._dragging = False
            self.update()

    def mouseMoveEvent(self, e):
        if self._press is not None and e.buttons() & Qt.LeftButton:
            g = e.globalPosition().toPoint()
            if self._dragging or (g - self._press_global).manhattanLength() > 5:
                if not self._dragging:
                    self._panel.fade_out(80)
                    self._show_timer.stop()
                self._dragging = True
                self.move(g - self._press)
                if self._toast.isVisible():
                    self._toast.place(self)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.RightButton:  # right click pins / unpins the settings panel
            if self._panel.isVisible() and self._pinned:
                self.hide_panel()
            elif self.state not in BUSY:
                self._pinned = True
                self.show_panel()
            return
        if e.button() != Qt.LeftButton or self._press is None:
            return
        self._press = None
        self.update()
        if self._dragging:
            self._dragging = False
            self.settings.bubble_pos = [self.x(), self.y()]
            self.settings.save()
        elif self.c.state in (State.ERROR, State.IDLE) and self.c.can_retry:
            self.c.retry()
        else:
            self._panel.fade_out(80)
            self.c.toggle()  # click toggles recording; the bubble never took focus

    def _quit(self) -> None:
        self._toast.hide()
        self._panel.hide()
        self.history.clear()
        if self.on_quit:
            self.on_quit()
        QApplication.quit()
