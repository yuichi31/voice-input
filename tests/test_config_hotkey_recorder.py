import json
import wave
import io

import numpy as np
import pytest

from voice_input import config
from voice_input.config import ConfigError, Settings, load_credentials, parse_env_text, validate_base_url
from voice_input.hotkey import HotkeyError, format_hotkey, parse_hotkey
from voice_input.recorder import SAMPLE_RATE, load_wav_file, make_recording, pcm_to_wav, resample_linear


# ---- config
def test_parse_env_text():
    d = parse_env_text('# c\nAPI_KEY="abc"\nexport API_BASE_URL=https://x.test/api/v1\n\nBAD')
    assert d == {"API_KEY": "abc", "API_BASE_URL": "https://x.test/api/v1"}


def test_env_vars_take_precedence_over_file(tmp_path):
    f = tmp_path / ".env"
    f.write_text("API_KEY=from-file\nAPI_BASE_URL=https://file.test/v1\n")
    c = load_credentials(f, environ={"API_KEY": "from-env"})
    assert c.api_key == "from-env" and c.base_url == "https://file.test/v1"


def test_key_never_in_repr_or_errors(tmp_path):
    c = config.Credentials("sk-secret-123", "https://x.test")
    assert "sk-secret-123" not in repr(c) and "sk-secret-123" not in str(c)
    with pytest.raises(ConfigError) as e:
        load_credentials(tmp_path / "none.env", environ={"API_KEY": "sk-secret-123", "API_BASE_URL": "http://evil.test"})
    assert "sk-secret-123" not in str(e.value)


def test_base_url_must_be_https_except_localhost():
    assert validate_base_url("https://openrouter.ai/api/v1/") == "https://openrouter.ai/api/v1"
    assert validate_base_url("http://localhost:8080/v1")
    with pytest.raises(ConfigError):
        validate_base_url("http://openrouter.ai/api/v1")


def test_settings_roundtrip_and_validation(tmp_path):
    p = tmp_path / "s.json"
    s = Settings(path=p)
    s.cleanup = False
    s.bubble_pos = [10, 20]
    s.save()
    again = Settings.load(p)
    assert again.cleanup is False and again.bubble_pos == [10, 20]
    p.write_text(json.dumps({"cleanup": "yes", "hotkey": "nonsense", "models": [1], "request_timeout_s": 9999,
                             "bubble_pos": ["a", 1]}))
    bad = Settings.load(p)
    assert bad.cleanup is True and bad.hotkey == "ctrl+alt+x" and bad.request_timeout_s == 8.0
    assert bad.bubble_pos is None and bad.models[0] == "google/gemini-3.5-flash"
    p.write_text(json.dumps({"auto_stop": False, "auto_stop_silence_s": 3}))
    a = Settings.load(p)
    assert a.auto_stop is False and a.auto_stop_silence_s == 3.0
    p.write_text(json.dumps({"auto_stop": 1, "auto_stop_silence_s": 99}))
    b = Settings.load(p)
    assert b.auto_stop is True and b.auto_stop_silence_s == 4.0
    p.write_text(json.dumps({"auto_stop_silence_s": 2.0}))   # old saved default migrates to 4 s
    assert Settings.load(p).auto_stop_silence_s == 4.0
    p.write_text("{not json")
    assert Settings.load(p).cleanup is True


# ---- hotkey parsing
def test_parse_hotkey():
    assert parse_hotkey("ctrl+alt+space") == (0x2 | 0x1, 0x20)
    assert parse_hotkey("Win+Shift+F9") == (0x8 | 0x4, 0x78)
    assert format_hotkey("ctrl+alt+space") == "Ctrl+Alt+Space"
    for bad in ("", "space", "ctrl+", "ctrl+alt", "ctrl+a+b", "ctrl+bogus"):
        with pytest.raises(HotkeyError):
            parse_hotkey(bad)


# ---- recorder helpers (no microphone)
def test_wav_is_16k_mono_pcm16():
    wav = pcm_to_wav(np.zeros(1600, dtype=np.int16))
    with wave.open(io.BytesIO(wav)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()) == (16000, 1, 2, 1600)


def test_silence_detection():
    assert make_recording(np.zeros(SAMPLE_RATE, dtype=np.int16)).is_silent()
    assert make_recording(np.full(100, 9000, dtype=np.int16)).is_silent()  # too short
    loud = (np.sin(np.linspace(0, 200, SAMPLE_RATE)) * 8000).astype(np.int16)
    assert not make_recording(loud).is_silent()


def test_resample_and_load_wav(tmp_path):
    pcm = (np.sin(np.linspace(0, 100, 48000)) * 8000).astype(np.int16)
    assert abs(len(resample_linear(pcm, 48000)) - 16000) <= 1
    f = tmp_path / "t.wav"
    with wave.open(str(f), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
        w.writeframes(np.repeat(pcm, 2).tobytes())
    rec = load_wav_file(str(f))
    assert abs(rec.seconds - 1.0) < 0.01 and not rec.is_silent()
