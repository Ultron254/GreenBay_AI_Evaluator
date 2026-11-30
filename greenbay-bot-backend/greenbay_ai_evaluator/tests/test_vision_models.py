"""Vision runs on models that still exist, and reads their replies correctly.

claude-sonnet-4-5 retired on 30 Nov 2026. It was the fallback for photo
analysis and, hard-coded, the only model the label reader used. Separately,
current Claude models think before they answer, so a reply can start with a
thinking block: reading ``content[0].text`` either raised or returned nothing.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from types import SimpleNamespace

import pytest

from greenbay_ai_evaluator.services import vision_service as vs

PACKAGE = pathlib.Path(vs.__file__).resolve().parents[1]
BACKEND = PACKAGE.parent
RETIRED = ("claude-sonnet-4-5", "claude-sonnet-4-2", "claude-3-")


def _text(text: str):
    return SimpleNamespace(type="text", text=text)


def _thinking():
    return SimpleNamespace(type="thinking", thinking="")


def _response(*blocks, stop_reason="end_turn"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason)


class _FakeAnthropic:
    """Stands in for anthropic.Anthropic; answers per model from a script."""

    script: dict = {}
    calls: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.messages = self

    def create(self, **kwargs):
        type(self).calls.append({**kwargs, "_client": self.kwargs})
        outcome = type(self).script[kwargs["model"]]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def fake(monkeypatch):
    _FakeAnthropic.script, _FakeAnthropic.calls = {}, []
    monkeypatch.setattr(vs, "HAS_ANTHROPIC", True)
    monkeypatch.setattr(vs, "anthropic", SimpleNamespace(Anthropic=_FakeAnthropic), raising=False)
    monkeypatch.setattr(vs, "_configured_models", lambda: ("claude-opus-5-5", "claude-sonnet-5-5"))
    return _FakeAnthropic


GOOD = {"condition_grade": "B", "condition_score": 70, "defects": [], "brand_detected": "Samsung"}


def test_no_retired_model_is_named_in_shipped_code():
    offenders = []
    for path in list(PACKAGE.rglob("*.py")) + list((BACKEND / "app").rglob("*.py")) + [BACKEND / "env.example"]:
        if "tests" in path.parts or "__pycache__" in path.parts:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if any(r in line for r in RETIRED) and "retired" not in line.lower() and "left on" not in line.lower():
                offenders.append(f"{path.relative_to(BACKEND)}:{n}: {line.strip()[:80]}")
    assert not offenders, "retired Claude model IDs are still named:\n" + "\n".join(offenders)


def test_configured_defaults_are_current_models():
    from app.config import Settings
    fields = Settings.model_fields
    assert fields["anthropic_primary_model"].default == "claude-opus-5-5"
    assert fields["anthropic_fallback_model"].default == "claude-sonnet-5-5"
    assert (vs.PRIMARY_MODEL, vs.FALLBACK_MODEL) == ("claude-opus-5-5", "claude-sonnet-5-5")


def test_reply_is_read_past_a_leading_thinking_block():
    reply = _response(_thinking(), _text('{"a": 1}'))
    assert vs.response_text(reply) == '{"a": 1}'


def test_refusal_and_cut_off_replies_are_errors_not_answers():
    with pytest.raises(RuntimeError, match="declined"):
        vs.response_text(_response(stop_reason="refusal"))
    with pytest.raises(RuntimeError, match="cut off"):
        vs.response_text(_response(_text('{"a": '), stop_reason="max_tokens"))
    with pytest.raises(RuntimeError, match="no text"):
        vs.response_text(_response(_thinking()))


@pytest.mark.parametrize("reply", [
    '{"a": 1}',
    '```json\n{"a": 1}\n```',
    'Here is the evaluation:\n{"a": 1}\nLet me know if you need more.',
])
def test_json_is_found_with_or_without_fences_or_prose(reply):
    assert vs.parse_json_reply(reply) == {"a": 1}


def test_analysis_uses_the_primary_and_sizes_the_request_for_thinking(fake):
    fake.script = {"claude-opus-5-5": _response(_thinking(), _text(json.dumps(GOOD)))}
    result = asyncio.run(vs.analyze_images(["aGVsbG8="], category="refrigerator", api_key="k"))
    assert result["condition_grade"] == "B"
    call = fake.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["max_tokens"] >= 4000, "thinking counts toward max_tokens"
    assert call["output_config"] == {"effort": "medium"}
    assert "thinking" not in call and "temperature" not in call
    assert call["_client"]["timeout"] <= 80 and call["_client"]["max_retries"] == 0


def test_analysis_falls_back_when_the_primary_fails_or_declines(fake):
    fake.script = {
        "claude-opus-5-5": _response(stop_reason="refusal"),
        "claude-sonnet-5-5": _response(_text(json.dumps(GOOD))),
    }
    result = asyncio.run(vs.analyze_images(["aGVsbG8="], api_key="k"))
    assert result["brand_detected"] == "Samsung"
    assert [c["model"] for c in fake.calls] == ["claude-opus-5-5", "claude-sonnet-5-5"]
    # the two attempts together fit inside the route's 120 s
    assert sum(c["_client"]["timeout"] for c in fake.calls) <= 120


def test_analysis_raises_when_both_models_fail(fake):
    fake.script = {"claude-opus-5-5": RuntimeError("404"), "claude-sonnet-5-5": RuntimeError("404")}
    with pytest.raises(vs.VisionUnavailableError):
        asyncio.run(vs.analyze_images(["aGVsbG8="], api_key="k"))


def test_label_reader_follows_the_same_model_chain(fake):
    label = {"model_number": "RT22HAR4DSA", "model_verified": False, "brand_from_label": "Samsung"}
    fake.script = {
        "claude-opus-5-5": RuntimeError("overloaded"),
        "claude-sonnet-5-5": _response(_thinking(), _text(json.dumps(label))),
    }
    result = vs.analyze_model_label("data:image/jpeg;base64,aGVsbG8=", api_key="k")
    assert result["model_number"] == "RT22HAR4DSA"
    assert [c["model"] for c in fake.calls] == ["claude-opus-5-5", "claude-sonnet-5-5"]
    assert fake.calls[0]["output_config"] == {"effort": "low"}


def test_label_reader_reports_unverified_when_nothing_can_be_read(fake):
    fake.script = {"claude-opus-5-5": RuntimeError("x"), "claude-sonnet-5-5": RuntimeError("x")}
    result = vs.analyze_model_label("data:image/jpeg;base64,aGVsbG8=", typed_model="ABC", api_key="k")
    assert result["model_verified"] is False


def test_health_probe_checks_the_fallback_while_the_primary_is_healthy(monkeypatch):
    from greenbay_ai_evaluator.services import live_healthcheck_service as hc

    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(
        anthropic_api_key="k", anthropic_primary_model="claude-opus-5-5",
        anthropic_fallback_model="claude-sonnet-5-5"))
    monkeypatch.setattr(hc, "_anthropic_model_call",
                        lambda key, model: (model == "claude-opus-5-5", "HTTP 404: retired"))
    ok, detail = hc._probe_anthropic()
    assert ok and "NO SAFETY NET" in detail and "claude-sonnet-5-5" in detail


def test_vertex_endpoint_serves_the_global_location_from_the_bare_host(monkeypatch):
    from greenbay_ai_evaluator.services import vertex_ai_service as vx

    def settings(region):
        return SimpleNamespace(google_vertex_region=region, google_vertex_project="p",
                               google_vertex_model="gemini-3.8-flash")

    monkeypatch.setattr("app.config.get_settings", lambda: settings("global"))
    assert vx.vertex_endpoint() == (
        "https://aiplatform.googleapis.com/v1/projects/p/locations/global/"
        "publishers/google/models/gemini-3.8-flash:generateContent")
    monkeypatch.setattr("app.config.get_settings", lambda: settings("us-central1"))
    assert vx.vertex_endpoint().startswith("https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/")


def test_gemini_defaults_name_a_current_model_and_its_location():
    from app.config import Settings
    assert Settings.model_fields["google_vertex_model"].default == "gemini-3.8-flash"
    assert Settings.model_fields["google_vertex_region"].default == "global"
