"""State machine: idle -> recording -> transcribing -> cleaning -> inserting -> done | error.

Qt-free on purpose: the bubble, the hotkey and the --wav mode all drive this same object, and every
dependency is injected so it can be unit-tested without a microphone, network or desktop.
Only one pipeline can run at a time; extra toggles while busy are ignored (never interleaved).
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .delivery import DeliveryKind
from .recorder import RecorderError, Recording
from .transcriber import TranscribeError

log = logging.getLogger("voice_input.app")


class State(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"
    CLEANING = "cleaning"
    INSERTING = "inserting"
    DONE = "done"
    ERROR = "error"


S = State
ALLOWED: dict[State, set[State]] = {
    S.IDLE: {S.RECORDING, S.TRANSCRIBING, S.ERROR},  # TRANSCRIBING from idle = retry; ERROR = no mic
    S.RECORDING: {S.IDLE, S.TRANSCRIBING, S.ERROR},  # IDLE = cancelled
    S.TRANSCRIBING: {S.CLEANING, S.INSERTING, S.ERROR},
    S.CLEANING: {S.INSERTING, S.ERROR},
    S.INSERTING: {S.DONE, S.ERROR},
    S.DONE: {S.IDLE, S.RECORDING, S.ERROR},
    S.ERROR: {S.IDLE, S.RECORDING, S.TRANSCRIBING},
}
BUSY = {S.TRANSCRIBING, S.CLEANING, S.INSERTING}


@dataclass
class Event:
    state: State
    message: str = ""
    kind: str = ""          # machine-readable sub-type: silent, cancelled, clipboard, partial, ...
    app: str = ""           # detected foreground process (e.g. "notepad.exe")
    text: str = ""          # transcript preview; only ever shown in the bubble, never logged


class Controller:
    def __init__(self, *, recorder, transcriber, deliverer, capture: Callable[[], object],
                 get_cleanup: Callable[[], bool], on_event: Callable[[Event], None] = lambda e: None,
                 max_seconds: int = 120, tone_for: Callable[[str], str | None] = lambda p: None,
                 fallback_target: Callable[[], object] = lambda: None,
                 silence_limit: Callable[[], float] = lambda: 0.0):
        self.recorder, self.transcriber, self.deliverer = recorder, transcriber, deliverer
        self._capture, self._fallback_target = capture, fallback_target
        self._get_cleanup, self._on_event, self._tone_for = get_cleanup, on_event, tone_for
        self._silence_limit = silence_limit  # seconds of silence after speech that ends a recording (0 = off)
        self.max_seconds = max_seconds
        self.state = State.IDLE
        self._lock = threading.RLock()
        self._target = None
        self._gen = 0                   # recording generation, for the max-length timer
        self._retry: tuple[Recording, object] | None = None
        self._rec_t0 = 0.0
        self._worker: threading.Thread | None = None

    # ------------------------------------------------------------------ helpers
    @property
    def can_retry(self) -> bool:
        return self._retry is not None and self.state in (S.IDLE, S.ERROR)

    def _set(self, new: State, message: str = "", kind: str = "", text: str = "") -> bool:
        with self._lock:
            if new not in ALLOWED[self.state]:
                log.warning("ignored transition %s -> %s", self.state.value, new.value)
                return False
            self.state = new
            app = getattr(self._target, "process", "") if self._target else ""
        log.info("state=%s%s", new.value, f" kind={kind}" if kind else "")
        try:
            self._on_event(Event(new, message, kind, app, text))
        except Exception:
            log.exception("event listener failed")
        return True

    # ------------------------------------------------------------------ user actions
    def toggle(self) -> bool:
        """Hotkey / bubble click. Returns False if ignored because a job is in flight."""
        try:
            return self._toggle()
        except Exception as e:
            log.error("toggle failed: %s", type(e).__name__)
            try:
                self.recorder.abort()
            except Exception:
                pass
            with self._lock:
                if self.state is S.RECORDING:
                    self._set(S.ERROR, "Something went wrong - try again", "unexpected")
                elif self.state in (S.IDLE, S.DONE, S.ERROR):
                    self._set(S.ERROR, "Something went wrong - try again", "unexpected")
            return False

    def _toggle(self) -> bool:
        with self._lock:
            if self.state in BUSY:
                return False
            if self.state is S.RECORDING:
                return self._stop()
            return self._start()

    def cancel(self) -> bool:
        with self._lock:
            if self.state is not S.RECORDING:
                return False
            self._gen += 1
            self.recorder.abort()
            return self._set(S.IDLE, "Cancelled", "cancelled")

    def reset(self) -> None:
        """UI calls this when a done/error message has been shown long enough."""
        with self._lock:
            if self.state in (S.DONE, S.ERROR):
                self._set(S.IDLE)

    def retry(self) -> bool:
        with self._lock:
            if not self.can_retry:
                return False
            rec, target = self._retry
            return self._begin_processing(rec, target)

    # ------------------------------------------------------------------ recording
    def _start(self) -> bool:
        target = self._capture() or self._fallback_target()
        try:
            self.recorder.start()
        except RecorderError as e:
            self._target = target
            return self._set(S.ERROR, str(e), "no_mic")
        self._target, self._retry = target, None
        self._rec_t0 = time.monotonic()
        self._gen += 1
        gen = self._gen
        if not self._set(S.RECORDING):
            self.recorder.abort()
            return False
        threading.Thread(target=self._safe_warm, daemon=True).start()
        timer = threading.Timer(self.max_seconds, self._auto_stop, args=(gen,))
        timer.daemon = True
        timer.start()
        threading.Thread(target=self._watch_silence, args=(gen,), daemon=True).start()
        return True

    def _watch_silence(self, gen: int) -> None:
        """Auto-stop once the user has spoken and then paused for the configured time."""
        while True:
            time.sleep(0.1)
            with self._lock:
                if self.state is not S.RECORDING or gen != self._gen:
                    return
                limit = self._silence_limit()
                if (limit > 0 and getattr(self.recorder, "heard_voice", False)
                        and time.monotonic() - getattr(self.recorder, "last_voice", 0.0) > limit):
                    log.info("auto-stop after %.1fs of silence", limit)
                    self._stop()
                    return

    def _safe_warm(self) -> None:
        try:
            self.transcriber.warm()
        except Exception:
            pass

    def _auto_stop(self, gen: int) -> None:
        with self._lock:
            if self.state is S.RECORDING and gen == self._gen:
                log.info("max recording length reached")
                self._stop()

    def _stop(self) -> bool:
        self._gen += 1
        rec = self.recorder.stop()
        if rec.is_silent():
            self._set(S.ERROR, "Didn't catch that", "silent")
            return True
        return self._begin_processing(rec, self._target)

    # ------------------------------------------------------------------ processing
    def _begin_processing(self, rec: Recording, target) -> bool:
        self._target = target
        self._retry = None
        if not self._set(S.TRANSCRIBING):
            return False
        self._worker = threading.Thread(target=self._process, args=(rec, target), daemon=True)
        self._worker.start()
        return True

    def _process(self, rec: Recording, target) -> None:
        t0 = time.monotonic()
        cleanup = self._get_cleanup()
        proc = getattr(target, "process", "") if target else ""
        try:
            def partial(txt: str) -> None:
                if cleanup and self.state is S.TRANSCRIBING:
                    self._set(S.CLEANING, kind="first_token")
                if txt:
                    try:
                        self._on_event(Event(self.state, kind="partial", text=txt, app=proc))
                    except Exception:
                        pass

            res = self.transcriber.transcribe(rec.wav, cleanup=cleanup, tone_hint=self._tone_for(proc),
                                              on_partial=partial)
            if not res.text.strip():
                self._set(S.ERROR, "Didn't catch that", "silent")
                return
            if not self._set(S.INSERTING):
                return
            d = self.deliverer.deliver(res.text, target)
            log.info("delivery=%s total_s=%.2f", d.kind.value, time.monotonic() - t0)
            preview = res.text if len(res.text) <= 90 else res.text[:87] + "..."
            if d.kind is DeliveryKind.CLIPBOARD_FAILED:
                self._retry = (rec, target)
                self._set(S.ERROR, d.message, "clipboard_failed")
            elif d.inserted:
                self._set(S.DONE, d.message, "inserted", preview)
            else:
                self._set(S.DONE, d.message, "clipboard", preview)
        except TranscribeError as e:
            self._retry = (rec, target)  # audio stays in memory only so the user can retry
            self._set(S.ERROR, f"{e.user_message} - click to retry", e.kind)
        except Exception as e:  # last resort: never crash the app, never log content
            log.error("pipeline failed: %s", type(e).__name__)
            self._retry = (rec, target)
            self._set(S.ERROR, "Something went wrong - click to retry", "unexpected")
