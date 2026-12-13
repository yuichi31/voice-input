import threading
import time
from types import SimpleNamespace

import pytest

from voice_input.app import ALLOWED, Controller, State
from voice_input.delivery import Deliverer, DeliveryKind, DeliveryResult, get_clipboard_text, set_clipboard_text
from voice_input.recorder import Recording, RecorderError
from voice_input.transcriber import TranscribeError, TranscriptResult


# ------------------------------------------------------------------ fakes
class FakeRecorder:
    def __init__(self, rec=None, fail=False):
        self.rec = rec or Recording(b"wav", 2.0, 9000, 2000.0)
        self.fail, self.started, self.aborted = fail, 0, 0
        self.level = 0.0

    def start(self):
        if self.fail:
            raise RecorderError("No microphone available")
        self.started += 1

    def stop(self):
        return self.rec

    def abort(self):
        self.aborted += 1


class FakeTranscriber:
    def __init__(self, text="Hello there.", error=None, delay=0.0):
        self.text, self.error, self.delay, self.calls = text, error, delay, []

    def warm(self):
        pass

    def transcribe(self, wav, *, cleanup=True, tone_hint=None, on_partial=None):
        self.calls.append(cleanup)
        time.sleep(self.delay)
        if self.error:
            raise self.error
        if on_partial:
            on_partial(self.text)
        return TranscriptResult(self.text, "m1", 0.1)


class FakeDeliverer:
    def __init__(self, kind=DeliveryKind.INSERTED):
        self.kind, self.calls, self.active, self.overlap = kind, [], 0, False

    def deliver(self, text, target):
        self.active += 1
        self.overlap |= self.active > 1
        time.sleep(0.05)
        self.calls.append((text, target))
        self.active -= 1
        return DeliveryResult(self.kind)


def make(rec=None, tr=None, dl=None, cleanup=True, max_seconds=120):
    events = []
    c = Controller(recorder=rec or FakeRecorder(), transcriber=tr or FakeTranscriber(),
                   deliverer=dl or FakeDeliverer(), capture=lambda: SimpleNamespace(process="notepad.exe"),
                   get_cleanup=lambda: cleanup, on_event=events.append, max_seconds=max_seconds)
    return c, events


def wait(c, *states, timeout=3):
    end = time.time() + timeout
    while time.time() < end:
        if c.state in states:
            return
        time.sleep(0.01)
    raise AssertionError(f"stuck in {c.state}")


def states(events):
    return [e.state for e in events if e.kind != "partial"]


# ------------------------------------------------------------------ state machine
def test_happy_path_sequence():
    c, ev = make()
    assert c.toggle() and c.state is State.RECORDING
    assert c.toggle()
    wait(c, State.DONE)
    assert states(ev) == [State.RECORDING, State.TRANSCRIBING, State.CLEANING, State.INSERTING, State.DONE]
    assert ev[-1].kind == "inserted" and ev[-1].text == "Hello there." and ev[-1].app == "notepad.exe"


def test_cleanup_off_skips_cleaning_state_and_passes_flag():
    tr = FakeTranscriber()
    c, ev = make(tr=tr, cleanup=False)
    c.toggle(); c.toggle(); wait(c, State.DONE)
    assert State.CLEANING not in states(ev) and tr.calls == [False]


def test_esc_cancels_recording_and_discards_audio():
    rec = FakeRecorder()
    c, ev = make(rec=rec)
    c.toggle()
    assert c.cancel() and c.state is State.IDLE and rec.aborted == 1
    assert ev[-1].kind == "cancelled" and not c.cancel()


def test_silent_recording_gives_message_and_no_api_call():
    tr = FakeTranscriber()
    c, ev = make(rec=FakeRecorder(Recording(b"w", 2.0, 10, 1.0)), tr=tr)
    c.toggle(); c.toggle()
    assert c.state is State.ERROR and ev[-1].message == "Didn't catch that" and tr.calls == []


def test_empty_transcript_is_didnt_catch_that():
    c, ev = make(tr=FakeTranscriber(text="  "))
    c.toggle(); c.toggle(); wait(c, State.ERROR)
    assert ev[-1].kind == "silent"


def test_api_failure_keeps_audio_for_retry_and_retry_works():
    tr = FakeTranscriber(error=TranscribeError("timeout", "m1"))
    dl = FakeDeliverer()
    c, ev = make(tr=tr, dl=dl)
    c.toggle(); c.toggle(); wait(c, State.ERROR)
    assert "retry" in ev[-1].message and c.can_retry
    tr.error = None
    assert c.retry()
    wait(c, State.DONE)
    assert len(dl.calls) == 1 and not c.can_retry


def test_unexpected_exception_does_not_crash_and_logs_no_content():
    c, ev = make(tr=FakeTranscriber(error=RuntimeError("boom secret text")))
    c.toggle(); c.toggle(); wait(c, State.ERROR)
    assert ev[-1].kind == "unexpected" and "secret" not in ev[-1].message


def test_no_microphone_is_a_message_not_a_crash():
    c, ev = make(rec=FakeRecorder(fail=True))
    assert c.toggle() or True
    assert c.state is State.ERROR and "microphone" in ev[-1].message.lower()
    assert c.toggle() or True  # user can try again


def test_toggle_while_processing_is_ignored_and_never_interleaves():
    dl = FakeDeliverer()
    c, ev = make(tr=FakeTranscriber(delay=0.2), dl=dl)
    c.toggle(); c.toggle()
    assert c.state in (State.TRANSCRIBING, State.CLEANING)
    assert c.toggle() is False and c.toggle() is False and c.cancel() is False
    wait(c, State.DONE)
    assert len(dl.calls) == 1 and not dl.overlap


def test_concurrent_hotkey_mashing_yields_single_insertion():
    dl = FakeDeliverer()
    c, ev = make(tr=FakeTranscriber(delay=0.1), dl=dl)
    c.toggle()
    threads = [threading.Thread(target=c.toggle) for _ in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    time.sleep(0.6)
    assert len(dl.calls) <= 1 and not dl.overlap


def test_clipboard_only_result_is_done_with_notice():
    c, ev = make(dl=FakeDeliverer(DeliveryKind.BLOCKED))
    c.toggle(); c.toggle(); wait(c, State.DONE)
    assert ev[-1].kind == "clipboard" and "Ctrl+V" in ev[-1].message


def test_max_length_auto_stops_recording():
    c, ev = make(max_seconds=0.2)
    c.toggle()
    wait(c, State.DONE)
    assert State.TRANSCRIBING in states(ev)


def test_reset_returns_to_idle_and_invalid_transitions_rejected():
    c, ev = make()
    c.toggle(); c.toggle(); wait(c, State.DONE)
    c.reset()
    assert c.state is State.IDLE
    assert State.INSERTING not in ALLOWED[State.IDLE] and State.DONE not in ALLOWED[State.RECORDING]


# ------------------------------------------------------------------ delivery decisions
class FakeTargets:
    def __init__(self, alive=True, elevated=False, restored=True):
        self.alive, self.elevated, self.restored, self.log = alive, elevated, restored, []

    def is_alive(self, t): return self.alive
    def is_elevated_target(self, t): return self.elevated
    def restore(self, t): self.log.append("restore"); return self.restored


def deliverer(targets=None, clip_ok=True, paste_ok=True):
    log = {"clip": [], "paste": 0}

    def setclip(text):
        log["clip"].append(text); return clip_ok

    def paste():
        log["paste"] += 1; return paste_ok

    d = Deliverer(setclip, targets or FakeTargets(), paste, lambda: None, 0)
    return d, log


def test_deliver_order_clipboard_then_restore_then_paste():
    t = FakeTargets()
    d, log = deliverer(t)
    r = d.deliver("a\nb", object())
    assert r.kind is DeliveryKind.INSERTED and log["clip"] == ["a\r\nb"] and log["paste"] == 1
    assert t.log == ["restore"]


@pytest.mark.parametrize("targets,kind", [
    (FakeTargets(alive=False), DeliveryKind.TARGET_GONE),
    (FakeTargets(elevated=True), DeliveryKind.BLOCKED),
    (FakeTargets(restored=False), DeliveryKind.FOCUS_FAILED),
])
def test_deliver_never_pastes_when_unsafe_but_text_stays_on_clipboard(targets, kind):
    d, log = deliverer(targets)
    r = d.deliver("hi", object())
    assert r.kind is kind and log["paste"] == 0 and log["clip"] == ["hi"] and r.on_clipboard


def test_deliver_no_target_and_paste_failure_and_clipboard_failure():
    d, log = deliverer()
    assert d.deliver("x", None).kind is DeliveryKind.NO_TARGET and log["paste"] == 0
    d, log = deliverer(paste_ok=False)
    assert d.deliver("x", object()).kind is DeliveryKind.BLOCKED  # SendInput refused (UIPI)
    d, log = deliverer(clip_ok=False)
    r = d.deliver("x", object())
    assert r.kind is DeliveryKind.CLIPBOARD_FAILED and not r.on_clipboard and log["paste"] == 0


def test_real_clipboard_roundtrip_unicode():
    text = "caf\u00e9 \u4f60\u597d - two beach towels"
    previous = get_clipboard_text()
    try:
        assert set_clipboard_text(text)
        assert get_clipboard_text() == text
    finally:
        if previous is not None:  # be polite to whoever runs the tests
            set_clipboard_text(previous)


def test_unexpected_exception_in_toggle_becomes_error_state_not_crash():
    class Exploding(FakeRecorder):
        def start(self):
            raise OSError("PortAudio library not found")  # not a RecorderError

    c, ev = make(rec=Exploding())
    assert c.toggle() is False          # must not raise into the Qt event handler
    assert c.state is State.ERROR and ev[-1].kind == "unexpected"
    assert "PortAudio" not in ev[-1].message


# ------------------------------------------------------------------ auto-stop on silence
class VoiceRecorder(FakeRecorder):
    def __init__(self, heard=True, silent_for=5.0):
        super().__init__()
        self.heard_voice = heard
        self.last_voice = time.monotonic() - silent_for


def make_auto(rec, limit=0.3):
    events = []
    c = Controller(recorder=rec, transcriber=FakeTranscriber(), deliverer=FakeDeliverer(),
                   capture=lambda: SimpleNamespace(process="notepad.exe"), get_cleanup=lambda: True,
                   on_event=events.append, silence_limit=lambda: limit)
    return c, events


def test_auto_stop_after_pause_following_speech():
    c, ev = make_auto(VoiceRecorder(heard=True, silent_for=5.0))
    c.toggle()
    wait(c, State.DONE)
    assert State.TRANSCRIBING in states(ev)


def test_no_auto_stop_before_the_user_has_spoken():
    c, ev = make_auto(VoiceRecorder(heard=False))
    c.toggle()
    time.sleep(0.6)
    assert c.state is State.RECORDING


def test_no_auto_stop_while_still_talking():
    rec = VoiceRecorder(heard=True)
    c, ev = make_auto(rec)
    c.toggle()
    for _ in range(8):
        rec.last_voice = time.monotonic()  # keeps talking
        time.sleep(0.1)
    assert c.state is State.RECORDING
    c.cancel()


def test_auto_stop_disabled_when_limit_is_zero():
    c, ev = make_auto(VoiceRecorder(heard=True), limit=0.0)
    c.toggle()
    time.sleep(0.5)
    assert c.state is State.RECORDING
    c.cancel()
