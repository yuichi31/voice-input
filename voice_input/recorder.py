"""Microphone capture -> 16 kHz mono WAV, entirely in memory (nothing is written to disk)."""
from __future__ import annotations

import io
import logging
import threading
import time
import wave
from dataclasses import dataclass

import numpy as np

log = logging.getLogger("voice_input.recorder")
SAMPLE_RATE = 16000


class RecorderError(Exception):
    pass


@dataclass
class Recording:
    wav: bytes
    seconds: float
    peak: int  # int16 peak amplitude
    rms: float

    def is_silent(self, min_seconds: float = 0.3, min_peak: int = 500) -> bool:
        return self.seconds < min_seconds or self.peak < min_peak


def pcm_to_wav(pcm: np.ndarray, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.astype("<i2").tobytes())
    return buf.getvalue()


def resample_linear(pcm: np.ndarray, src: int, dst: int = SAMPLE_RATE) -> np.ndarray:
    if src == dst or len(pcm) == 0:
        return pcm
    n = int(len(pcm) * dst / src)
    x = np.linspace(0, len(pcm) - 1, n)
    return np.interp(x, np.arange(len(pcm)), pcm.astype(np.float32)).astype(np.int16)


def make_recording(pcm: np.ndarray, rate: int = SAMPLE_RATE) -> Recording:
    pcm = resample_linear(pcm, rate)
    if len(pcm) == 0:
        return Recording(pcm_to_wav(pcm), 0.0, 0, 0.0)
    f = pcm.astype(np.float32)
    return Recording(pcm_to_wav(pcm), len(pcm) / SAMPLE_RATE, int(np.abs(pcm).max()),
                     float(np.sqrt(np.mean(f * f))))


def load_wav_file(path: str) -> Recording:
    """For the --wav debug mode: any PCM16 WAV, downmixed/resampled to 16 kHz mono."""
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            raise RecorderError("only 16-bit PCM WAV files are supported")
        rate, ch = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1).astype(np.int16)
    return make_recording(pcm, rate)


class Recorder:
    """Records only between start() and stop()/abort(); the mic stream is closed in every path."""

    def __init__(self, max_seconds: int = 120):
        self.max_seconds = max_seconds
        self._stream = None
        self._chunks: list[np.ndarray] = []
        self._frames = 0
        self._rate = SAMPLE_RATE
        self._lock = threading.Lock()
        self.level = 0.0  # 0..1, polled by the UI
        self.started_at = 0.0
        self.voice_threshold = 0.02  # peak (0..1) that counts as speech
        self.heard_voice = False
        self.last_voice = 0.0  # monotonic time of the last speech-level audio

    @property
    def recording(self) -> bool:
        return self._stream is not None

    def _callback(self, indata, frames, time_info, status):  # audio thread: keep it cheap
        data = indata[:, 0].copy()
        with self._lock:
            if self._frames < self.max_seconds * self._rate:
                self._chunks.append(data)
                self._frames += len(data)
        peak = float(np.abs(data).max()) / 32768.0 if len(data) else 0.0
        self.level = max(peak, self.level * 0.6)
        if peak > self.voice_threshold:
            self.heard_voice = True
            self.last_voice = time.monotonic()

    def start(self) -> None:
        if self._stream is not None:
            raise RecorderError("already recording")
        try:
            import sounddevice as sd
        except Exception as e:  # missing PortAudio / blocked DLL
            log.error("sounddevice import failed: %s: %s", type(e).__name__, e)
            raise RecorderError(f"Audio library could not be loaded ({type(e).__name__})") from e
        self._chunks, self._frames, self.level = [], 0, 0.0
        self.heard_voice, self.last_voice = False, 0.0
        last_err = None
        for rate in (SAMPLE_RATE, None):
            try:
                if rate is None:
                    rate = int(sd.query_devices(kind="input")["default_samplerate"])
                self._rate = rate
                self._stream = sd.InputStream(samplerate=rate, channels=1, dtype="int16",
                                              callback=self._callback, blocksize=0)
                self._stream.start()
                self.started_at = time.monotonic()
                log.info("recording started rate=%s", rate)
                return
            except Exception as e:
                last_err = e
                self._close()
        raise RecorderError("No microphone available or access to it is blocked") from last_err

    def _close(self) -> None:
        s, self._stream = self._stream, None
        if s is not None:
            try:
                s.stop()
            finally:
                s.close()

    def stop(self) -> Recording:
        self._close()
        with self._lock:
            chunks, self._chunks = self._chunks, []
        self.level = 0.0
        pcm = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
        rec = make_recording(pcm, self._rate)
        log.info("recording stopped seconds=%.1f", rec.seconds)
        return rec

    def abort(self) -> None:
        self._close()
        with self._lock:
            self._chunks = []
        self.level = 0.0
        log.info("recording cancelled")
