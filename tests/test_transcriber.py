import json

import httpx
import pytest

from voice_input.transcriber import TranscribeError, Transcriber

SECRET = "sk-test-secret"


def sse(*pieces):
    lines = [": OPENROUTER PROCESSING"]
    for p in pieces:
        lines.append("data: " + json.dumps({"choices": [{"delta": {"content": p}}]}))
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


def make(handler, models=("m1", "m2", "m3"), **kw):
    client = httpx.Client(base_url="https://api.test/v1", headers={"Authorization": f"Bearer {SECRET}"},
                          transport=httpx.MockTransport(handler), timeout=5)
    return Transcriber("https://api.test/v1", SECRET, list(models), client=client, **kw)


def test_happy_path_streams_and_normalises():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, content=sse("* Sunscreen\n", "* Two beach towels"))

    parts = []
    t = make(handler)
    res = t.transcribe(b"RIFFxxxx", cleanup=True, on_partial=parts.append)
    assert res.text == "- Sunscreen\n- Two beach towels" and res.model == "m1"
    b = seen["body"]
    assert b["stream"] is True and b["temperature"] == 0 and b["reasoning"] == {"effort": "minimal"}
    assert b["messages"][1]["content"][0]["input_audio"]["format"] == "wav"
    assert parts and parts[-1] == res.text


def test_openai_model_gets_no_reasoning_param():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, content=sse("hi"))

    make(handler, models=["openai/gpt-audio-mini"]).transcribe(b"x")
    assert "reasoning" not in seen["body"]


def test_404_guardrail_falls_through_without_using_up_retries():
    calls = []

    def handler(req):
        m = json.loads(req.content)["model"]
        calls.append(m)
        return httpx.Response(404, json={"error": {"message": "blocked"}}) if m != "m3" else \
            httpx.Response(200, content=sse("ok"))

    res = make(handler).transcribe(b"x")
    assert calls == ["m1", "m2", "m3"] and res.text == "ok"
    assert res.attempts == [("m1", "blocked"), ("m2", "blocked"), ("m3", "ok")]


def test_one_retry_on_next_model_then_fail():
    calls = []

    def handler(req):
        calls.append(json.loads(req.content)["model"])
        return httpx.Response(500, json={})

    with pytest.raises(TranscribeError) as e:
        make(handler).transcribe(b"x")
    assert calls == ["m1", "m2"] and e.value.kind == "server"  # initial + exactly one retry


def test_timeout_then_success_on_fallback():
    def handler(req):
        if json.loads(req.content)["model"] == "m1":
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, content=sse("fine"))

    assert make(handler).transcribe(b"x").model == "m2"


def test_auth_error_stops_immediately_and_does_not_leak_key():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401, json={"error": f"bad key {SECRET}"})

    with pytest.raises(TranscribeError) as e:
        make(handler).transcribe(b"x")
    assert len(calls) == 1 and e.value.kind == "auth"
    assert SECRET not in str(e.value) and SECRET not in e.value.user_message


def test_empty_output_is_empty_text():
    assert make(lambda r: httpx.Response(200, content=sse(""))).transcribe(b"x").text == ""


def test_midstream_error_object_is_an_error():
    body = ('data: {"error": {"code": 502, "message": "upstream"}}\n\n').encode()
    with pytest.raises(TranscribeError):
        make(lambda r: httpx.Response(200, content=body), models=["m1"]).transcribe(b"x")
