"""Credentials and user settings.

The API key is only ever held in a ``Credentials`` object whose repr hides it, and is
only sent in the Authorization header to ``API_BASE_URL``.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

log = logging.getLogger("voice_input.config")

APP_NAME = "voice-input"
DEFAULT_MODELS = [
    "google/gemini-3.5-flash",
    "google/gemini-3.1-flash-lite",
    "openai/gpt-audio-mini",
]
DEFAULT_HOTKEY = "ctrl+alt+x"


class ConfigError(Exception):
    pass


def app_dir() -> Path:
    """Settings/log folder: %APPDATA%\\voice-input (override with VOICE_INPUT_HOME)."""
    override = os.environ.get("VOICE_INPUT_HOME")
    base = Path(override) if override else Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base


# --------------------------------------------------------------------------- .env
def parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def candidate_env_paths(explicit: str | os.PathLike | None = None) -> list[Path]:
    paths: list[Path] = []
    if explicit:
        paths.append(Path(explicit))
    if os.environ.get("VOICE_INPUT_ENV"):
        paths.append(Path(os.environ["VOICE_INPUT_ENV"]))
    pkg_root = Path(__file__).resolve().parent.parent
    paths.append(pkg_root.parent / ".env")  # workspace root (..\.env)
    paths.append(pkg_root / ".env")
    paths.append(app_dir() / ".env")
    return paths


@dataclass(frozen=True)
class Credentials:
    api_key: str
    base_url: str

    def __repr__(self) -> str:  # never leak the key through logs/tracebacks
        return f"Credentials(api_key=<hidden>, base_url={self.base_url!r})"

    __str__ = __repr__


def validate_base_url(url: str) -> str:
    parsed = urlparse(url)
    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ConfigError("API_BASE_URL must use https (http is only allowed for localhost)")
    if not parsed.hostname:
        raise ConfigError("API_BASE_URL has no host")
    return url.rstrip("/")


def load_credentials(explicit: str | os.PathLike | None = None,
                     environ: Mapping[str, str] | None = None) -> Credentials:
    """Environment variables win over the .env file. Error messages never contain the key."""
    environ = os.environ if environ is None else environ
    values: dict[str, str] = {}
    for path in candidate_env_paths(explicit):
        try:
            if path.is_file():
                values = parse_env_text(path.read_text(encoding="utf-8"))
                log.info("loaded credentials file: %s", path.name)
                break
        except OSError:
            continue
    key = environ.get("API_KEY") or values.get("API_KEY", "")
    base = environ.get("API_BASE_URL") or values.get("API_BASE_URL", "")
    if not key:
        raise ConfigError("API_KEY not found (set it in the environment or in a .env file)")
    if not base:
        raise ConfigError("API_BASE_URL not found (set it in the environment or in a .env file)")
    return Credentials(api_key=key, base_url=validate_base_url(base))


# ----------------------------------------------------------------------- settings
@dataclass
class Settings:
    cleanup: bool = True
    auto_stop: bool = True            # stop recording after a pause in speech
    auto_stop_silence_s: float = 4.0
    hotkey: str = DEFAULT_HOTKEY
    models: list[str] = field(default_factory=lambda: list(DEFAULT_MODELS))
    reasoning_effort: str = "minimal"
    request_timeout_s: float = 8.0
    max_record_seconds: int = 120
    bubble_pos: list[int] | None = None
    path: Path | None = field(default=None, repr=False, compare=False)

    # -- persistence
    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or (app_dir() / "settings.json")
        s = cls(path=path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return s
        if not isinstance(data, dict):
            return s
        s.apply(data)
        if s.hotkey == "ctrl+alt+space":  # old default; collides with other apps, move to the new default
            s.hotkey = DEFAULT_HOTKEY
        return s

    def apply(self, data: dict) -> None:
        """Validate hand-editable JSON; ignore anything malformed instead of crashing."""
        if isinstance(data.get("cleanup"), bool):
            self.cleanup = data["cleanup"]
        if isinstance(data.get("hotkey"), str):
            from .hotkey import parse_hotkey, HotkeyError
            try:
                parse_hotkey(data["hotkey"])
                self.hotkey = data["hotkey"]
            except HotkeyError:
                pass
        if isinstance(data.get("auto_stop"), bool):
            self.auto_stop = data["auto_stop"]
        a = data.get("auto_stop_silence_s")
        if isinstance(a, (int, float)) and not isinstance(a, bool) and 0.5 <= a <= 10:
            # 2.0 was the previous default (saved verbatim by older versions): move those users to the new 4 s default
            self.auto_stop_silence_s = 4.0 if a == 2.0 else float(a)
        models = data.get("models")
        if isinstance(models, list) and models and all(isinstance(m, str) and m for m in models):
            self.models = models
        if data.get("reasoning_effort") in ("minimal", "low", "medium", "high", "none"):
            self.reasoning_effort = data["reasoning_effort"]
        t = data.get("request_timeout_s")
        if isinstance(t, (int, float)) and not isinstance(t, bool) and 1 <= t <= 60:
            self.request_timeout_s = float(t)
        m = data.get("max_record_seconds")
        if isinstance(m, int) and not isinstance(m, bool) and 5 <= m <= 600:
            self.max_record_seconds = m
        pos = data.get("bubble_pos")
        if (isinstance(pos, list) and len(pos) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) for v in pos)):
            self.bubble_pos = pos

    def save(self) -> None:
        if not self.path:
            return
        data = {
            "cleanup": self.cleanup, "auto_stop": self.auto_stop,
            "auto_stop_silence_s": self.auto_stop_silence_s, "hotkey": self.hotkey, "models": self.models,
            "reasoning_effort": self.reasoning_effort, "request_timeout_s": self.request_timeout_s,
            "max_record_seconds": self.max_record_seconds, "bubble_pos": self.bubble_pos,
        }
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            log.warning("could not save settings")
