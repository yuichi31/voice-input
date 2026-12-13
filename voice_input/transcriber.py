"""Speech-to-text + cleanup in ONE streaming chat/completions call (audio as `input_audio`).

Verified route (see README): /audio/transcriptions is blocked on this account, chat/completions with an
input_audio part works. A persistent httpx.Client keeps the TLS connection warm.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable

import httpx

from .cleanup import build_system_prompt, normalize_output

log = logging.getLogger("voice_input.transcriber")

# Error kinds. "blocked" = 404 from the account's guardrail/data policy (does not count as a failure).
FALLTHROUGH = {"blocked", "timeout", "rate", "server", "network", "bad_response", "bad_request"}
USER_MESSAGES = {
    "blocked": "Model blocked by your OpenRouter privacy settings",
    "auth": "API key rejected - check API_KEY in .env",
    "credits": "OpenRouter account is out of credits",
    "rate": "Rate limited - try again in a moment",
    "timeout": "Speech service timed out",
    "network": "No connection to the speech service",
    "server": "Speech service error",
    "bad_request": "Speech service rejected the request",
    "bad_response": "Unexpected response from the speech service",
}


class TranscribeError(Exception):
    def __init__(self, kind: str, model: str | None = None, status: int | None = None):
        self.kind, self.model, self.status = kind, model, status
        super().__init__(f"{kind} model={model} status={status}")

    @property
    def user_message(self) -> str:
        return USER_MESSAGES.get(self.kind, "Couldn't transcribe")


@dataclass
class TranscriptResult:
    text: str
    model: str
    seconds: float
    attempts: list[tuple[str, str]] = field(default_factory=list)  # (model, outcome) - no content


def classify_status(status: int) -> str:
    if status in (401, 403):
        return "auth"
    if status == 402:
        return "credits"
    if status == 404:
        return "blocked"
    if status == 429:
        return "rate"
    if status == 408:
        return "timeout"
    if status >= 500:
        return "server"
    return "bad_request"


class Transcriber:
    def __init__(self, base_url: str, api_key: str, models: list[str], *, reasoning_effort: str = "minimal",
                 timeout_s: float = 8.0, max_failures: int = 2, client: httpx.Client | None = None):
        self.models = list(models)
        self.reasoning_effort = reasoning_effort
        self.timeout_s = timeout_s
        self.max_failures = max_failures
        self._key = api_key
        self._client = client or httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}", "X-Title": "voice-input"},
            timeout=httpx.Timeout(timeout_s, connect=5.0),
        )

    def close(self) -> None:
        self._client.close()

    def warm(self) -> None:
        """Cheap request so TLS/HTTP keep-alive is established before the audio call."""
        try:
            self._client.get("/auth/key", timeout=4.0)
        except Exception:
            pass

    # ------------------------------------------------------------------ request
    def _body(self, model: str, wav: bytes, system: str) -> dict:
        body: dict = {
            "model": model, "temperature": 0, "stream": True,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": [{"type": "input_audio", "input_audio": {
                    "data": base64.b64encode(wav).decode("ascii"), "format": "wav"}}]},
            ],
        }
        if self.reasoning_effort and self.reasoning_effort != "none" and not model.startswith("openai/"):
            body["reasoning"] = {"effort": self.reasoning_effort}
        return body

    def _one(self, model: str, wav: bytes, system: str, on_partial: Callable[[str], None] | None) -> str:
        deadline = time.monotonic() + self.timeout_s
        parts: list[str] = []
        try:
            with self._client.stream("POST", "/chat/completions", json=self._body(model, wav, system)) as r:
                if r.status_code >= 400:
                    r.read()
                    raise TranscribeError(classify_status(r.status_code), model, r.status_code)
                for line in r.iter_lines():
                    if time.monotonic() > deadline + self.timeout_s:
                        raise TranscribeError("timeout", model)
                    if not line.startswith("data:"):
                        continue  # SSE comments / keep-alives
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        obj = json.loads(payload)
                    except ValueError:
                        continue
                    if "error" in obj:
                        code = obj["error"].get("code") if isinstance(obj["error"], dict) else None
                        raise TranscribeError(classify_status(code) if isinstance(code, int) else "server", model)
                    choices = obj.get("choices") or []
                    delta = (choices[0].get("delta") or {}) if choices else {}
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        parts.append(piece)
                        if on_partial:
                            on_partial(normalize_output("".join(parts)))
        except TranscribeError:
            raise
        except httpx.TimeoutException:
            raise TranscribeError("timeout", model) from None
        except httpx.HTTPError:
            raise TranscribeError("network", model) from None
        return normalize_output("".join(parts))

    # ------------------------------------------------------------------ public
    def transcribe(self, wav: bytes, *, cleanup: bool = True, tone_hint: str | None = None,
                   on_partial: Callable[[str], None] | None = None) -> TranscriptResult:
        system = build_system_prompt(cleanup, tone_hint)
        t0 = time.monotonic()
        attempts: list[tuple[str, str]] = []
        failures, last = 0, None
        for model in self.models:
            try:
                text = self._one(model, wav, system, on_partial)
            except TranscribeError as e:
                attempts.append((model, e.kind))
                log.warning("model attempt failed model=%s kind=%s status=%s", model, e.kind, e.status)
                last = e
                if e.kind not in FALLTHROUGH:
                    raise
                if e.kind != "blocked":
                    failures += 1
                    if failures >= self.max_failures:
                        break
                continue
            attempts.append((model, "ok"))
            secs = time.monotonic() - t0
            log.info("transcribed model=%s seconds=%.2f chars=%d", model, secs, len(text))
            return TranscriptResult(text, model, secs, attempts)
        raise last or TranscribeError("blocked")
