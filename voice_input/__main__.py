"""Entry point.   pythonw voice-input.pyw          (background, no console)
                 python -m voice_input --wav clip.wav --delay 3   (headless end-to-end test)
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
import time

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_deps = os.path.join(_root, ".libs")  # optional project-local install (dev fallback, git-ignored)
if os.path.isfile(os.path.join(_deps, "PySide6", "__init__.py")) and _deps not in sys.path:
    sys.path.insert(0, _deps)

from . import target as target_mod
from .app import Controller, Event, State
from .config import ConfigError, Settings, app_dir, load_credentials
from .delivery import Deliverer
from .hotkey import HotkeyError, HotkeyManager, format_hotkey
from .recorder import Recorder, RecorderError, load_wav_file
from .transcriber import Transcriber

log = logging.getLogger("voice_input")


def setup_logging(verbose: bool = False) -> None:
    """File log only (pythonw has no stdout/stderr). Logs hold states and timings, never content."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    h = logging.handlers.RotatingFileHandler(app_dir() / "voice-input.log", maxBytes=500_000, backupCount=2,
                                             encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(h)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs only, but keep it quiet
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    def hook(t, v, tb):
        log.error("uncaught %s", t.__name__)  # type only: no content in the log file
        if sys.__stderr__ is not None and sys.__stderr__.isatty():
            import traceback
            traceback.print_exception(t, v, tb)  # developer console only
    sys.excepthook = hook


def build_controller(settings: Settings, creds, on_event, recorder=None) -> Controller:
    tr = Transcriber(creds.base_url, creds.api_key, settings.models, reasoning_effort=settings.reasoning_effort,
                     timeout_s=settings.request_timeout_s)
    tracker = target_mod.ForegroundTracker()
    return Controller(recorder=recorder or Recorder(settings.max_record_seconds), transcriber=tr,
                      deliverer=Deliverer(), capture=target_mod.capture, fallback_target=lambda: tracker.last,
                      get_cleanup=lambda: settings.cleanup, on_event=on_event,
                      max_seconds=settings.max_record_seconds,
                      silence_limit=lambda: settings.auto_stop_silence_s if settings.auto_stop else 0.0), tracker


def run_wav(args, settings: Settings, creds) -> int:
    """Push a WAV through the same pipeline as a live recording and paste into the focused window."""
    rec = load_wav_file(args.wav)
    if args.delay:
        print(f"Focus the target field now... starting in {args.delay}s")
        time.sleep(args.delay)
    done, result = [], {}

    def on_event(ev: Event):
        if ev.kind != "partial":
            print(f"  state={ev.state.value}" + (f" ({ev.kind})" if ev.kind else ""))
        if ev.state in (State.DONE, State.ERROR):
            result["ev"] = ev
            done.append(1)

    if args.no_cleanup:
        settings.cleanup = False
    ctl, _ = build_controller(settings, creds, on_event)
    t0 = time.monotonic()
    ctl._target = (target_mod.find_by_process(args.target_process) if args.target_process
                   else target_mod.capture())
    if args.target_process and ctl._target is None:
        print(f"no visible window found for {args.target_process}")
        return 3
    ctl._begin_processing(rec, ctl._target)
    while not done:
        time.sleep(0.02)
    ev = result["ev"]
    print(f"{ev.state.value}: {ev.message}  [{time.monotonic() - t0:.2f}s total]")
    if args.print_text and ev.text:
        print("text:", ev.text)
    return 0 if ev.state is State.DONE else 1


def run_gui(args, settings: Settings, creds) -> int:
    try:
        import sounddevice  # noqa: F401  - must load before PySide6
    except Exception as e:
        log.error("sounddevice preload failed: %s: %s", type(e).__name__, e)
    from PySide6.QtCore import QObject, QTimer, Signal
    from PySide6.QtWidgets import QApplication
    from .ui import Bubble

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    class Bridge(QObject):  # hotkey thread -> GUI thread
        toggle, cancel = Signal(), Signal()

    bridge = Bridge()
    holder = {}

    def on_event(ev: Event):
        b = holder.get("bubble")
        if b is not None:
            b.event_signal.emit(ev)
        if ev.kind != "partial":
            hk.set_cancel_enabled(ev.state is State.RECORDING)  # Esc is global only while recording

    ctl, tracker = build_controller(settings, creds, on_event)
    hk = HotkeyManager(lambda: bridge.toggle.emit(), lambda: bridge.cancel.emit())
    hk.start()
    note = ""
    try:
        hk.register(settings.hotkey)
    except HotkeyError as e:
        note = f"Hotkey unavailable: {e}"
        log.error("hotkey registration failed")
    bubble = Bubble(ctl, settings, tracker, on_quit=lambda: (hk.stop(), ctl.transcriber.close()), hotkey_note=note)
    holder["bubble"] = bubble
    bridge.toggle.connect(ctl.toggle)
    bridge.cancel.connect(ctl.cancel)
    bubble.show_bubble()
    poll = QTimer()
    poll.timeout.connect(tracker.poll)
    poll.start(300)
    if note:
        bubble.say(note + ". Click the bubble to dictate, or use --hotkey.", 8000)
    log.info("started hotkey=%s", format_hotkey(settings.hotkey))
    return app.exec()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="voice-input", description="Desktop voice input")
    ap.add_argument("--wav", help="headless test: transcribe this WAV and insert into the focused window")
    ap.add_argument("--delay", type=float, default=0, help="seconds to wait before inserting (--wav)")
    ap.add_argument("--hotkey", help="override hotkey, e.g. ctrl+alt+d")
    ap.add_argument("--no-cleanup", action="store_true", help="verbatim transcript")
    ap.add_argument("--target-process", help="--wav: insert into this process's window, e.g. notepad.exe")
    ap.add_argument("--env", help="path to a .env file with API_KEY / API_BASE_URL")
    ap.add_argument("--print-text", action="store_true", help="--wav: also print the text (debug only)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)
    settings = Settings.load()
    if args.hotkey:
        from .hotkey import parse_hotkey
        try:
            parse_hotkey(args.hotkey)
            settings.hotkey = args.hotkey
        except HotkeyError as e:
            print(f"bad --hotkey: {e}")
            return 2
    try:
        creds = load_credentials(args.env)
    except ConfigError as e:
        log.error("config: %s", e)
        if args.wav or sys.stdout not in (None,) and sys.stdout.isatty():
            print(f"Configuration error: {e}")
        else:
            _fatal_box(f"voice-input: {e}")
        return 2
    return run_wav(args, settings, creds) if args.wav else run_gui(args, settings, creds)


def _fatal_box(text: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "voice-input", 0x10)
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main())
