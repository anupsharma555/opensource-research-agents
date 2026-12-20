"""Native Gemini packets and same-project quota boundaries, with no API calls."""

import io
import json
import urllib.error

from ora.models.gemini import GeminiSelectedAdapter
from ora.models.gemini_profiles import (
    GEMINI_ENDPOINT,
    GEMINI_MODEL,
    GeminiCredentialProfiles,
    GeminiProfileError,
)
from ora.models.groq import CallConfiguration


def _profiles(root):
    path = root / ".local" / "gemini-credential-profiles.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "version": 1, "model": GEMINI_MODEL,
        "profiles": {
            name: {
                "project_id": f"synthetic-{name}",
                "project_number": number,
                "quota_domain": f"gemini-synthetic-{name}",
                "project_verified": True, "free_tier_verified": True,
                "enabled": True,
                "limits": {"requests_per_minute": 15,
                           "input_tokens_per_minute": 250000,
                           "requests_per_day": 500},
            } for name, number in (("primary", "123456"), ("backup", "987654"))
        },
    }))
    return path


def _configuration():
    return CallConfiguration(
        "configuration-1", "a" * 64, "Use permitted evidence.",
        provider="gemini", endpoint=GEMINI_ENDPOINT, model_id=GEMINI_MODEL,
        reasoning_effort="minimal", include_reasoning=None,
        max_completion_tokens=512,
        credential_profile="primary", quota_domain="gemini-synthetic-primary",
    )


def _tool():
    return {"type": "function", "function": {
        "name": "read_saved_note", "description": "Read a saved note",
        "parameters": {"type": "object", "properties": {
            "note_id": {"type": "string"}}, "required": ["note_id"]},
    }}


class _Response:
    def __init__(self, body):
        self.body = io.BytesIO(json.dumps(body).encode())

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, count):
        return self.body.read(count)


def test_native_tool_round_trip_keeps_exact_id_and_thought_signature(tmp_path, monkeypatch):
    _profiles(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    sent = []

    def transport(request, *, timeout):
        sent.append(json.loads(request.data))
        return _Response({
            "modelVersion": GEMINI_MODEL,
            "candidates": [{"content": {"parts": [{
                "functionCall": {"id": "call-1", "name": "read_saved_note",
                                 "args": {"note_id": "n1"}},
                "thoughtSignature": "opaque-signature",
            }]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20,
                              "totalTokenCount": 120},
        })

    adapter = GeminiSelectedAdapter(tmp_path, transport=transport)
    first = adapter.prepare(
        _configuration(), call_id="call-1", attempt_id="attempt-1",
        task_category="research mission", phase="collect",
        messages=[{"role": "user", "content": "Review this note."}], tools=(_tool(),),
    )
    outcome = adapter.invoke(first)
    assert outcome.status == "tool_requested"
    assert outcome.usage["prompt_tokens"] == 100
    assert outcome.tool_calls[0]["gemini_thought_signature"] == "opaque-signature"
    second = adapter.prepare(
        _configuration(), call_id="call-2", attempt_id="attempt-2",
        task_category="research mission", phase="collect",
        messages=[{"role": "user", "content": "Review this note."},
                  outcome.assistant_tool_message(),
                  outcome.tool_result_message(content="Note text", name="read_saved_note")],
        tools=(_tool(),),
    )
    assert second.body["native_request"]["contents"][-2]["parts"][0][
        "thoughtSignature"
    ] == "opaque-signature"
    assert second.body["native_request"]["contents"][-1]["parts"][0][
        "functionResponse"
    ]["id"] == "call-1"
    assert sent[0]["tools"][0]["functionDeclarations"][0]["name"] == "read_saved_note"
    assert "parametersJsonSchema" in sent[0]["tools"][0]["functionDeclarations"][0]


def test_only_a_distinct_verified_project_is_a_failover_target(tmp_path):
    path = _profiles(tmp_path)
    profiles = GeminiCredentialProfiles(tmp_path)
    assert profiles.verified_failover_target("primary") == profiles.selection("backup")
    saved = json.loads(path.read_text())
    saved["profiles"]["backup"]["project_number"] = "123456"
    path.write_text(json.dumps(saved))
    try:
        GeminiCredentialProfiles(tmp_path)
    except GeminiProfileError:
        pass
    else:
        raise AssertionError("two keys on one project cannot create failover")


def test_daily_refusal_is_distinct_from_minute_refusal(tmp_path, monkeypatch):
    _profiles(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-key")
    error = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                       "message": "quota exceeded", "details": [{"violations": [{
                           "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                           "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                       }]}]}}

    def transport(_request, *, timeout):
        raise urllib.error.HTTPError(GEMINI_ENDPOINT, 429, "quota", {},
                                     io.BytesIO(json.dumps(error).encode()))

    adapter = GeminiSelectedAdapter(tmp_path, transport=transport)
    prepared = adapter.prepare(
        _configuration(), call_id="call-1", attempt_id="attempt-1",
        task_category="research mission", phase="collect",
        messages=[{"role": "user", "content": "Review this note."}], tools=(_tool(),),
    )
    outcome = adapter.invoke(prepared)
    assert outcome.status == "failed"
    assert outcome.error_kind == "gemini_free_daily_requests"
