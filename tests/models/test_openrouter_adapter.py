"""Neat's native request and failure boundaries without provider traffic."""

import io
import json
import urllib.error

import pytest

from ora.models.groq import CallConfiguration, ModelPreflightError
from ora.models.openrouter import OpenRouterSelectedAdapter
from ora.models.openrouter_profiles import OPENROUTER_ENDPOINT, OPENROUTER_MODEL
from ora.models.token_estimate import OPENROUTER_BASIS, estimate_request_tokens
from ora.retrieval.providers import HTTPDispatchBlocked
from ora.state.store import canonical


def _profile(root, *, enabled=True, max_input_tokens=50000):
    path = root / ".local/openrouter-credential-profiles.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": enabled, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": max_input_tokens,
                    "max_completion_tokens": 10000},
    }))


def _configuration(max_completion_tokens=512):
    return CallConfiguration(
        "config-1", "a" * 64, "Review the supplied material.",
        provider="openrouter", endpoint=OPENROUTER_ENDPOINT,
        model_id=OPENROUTER_MODEL, reasoning_effort="medium",
        include_reasoning=True, max_completion_tokens=max_completion_tokens,
        credential_profile="primary", quota_domain="openrouter-primary",
    )


def _tool():
    return {"type": "function", "function": {
        "name": "read_context_page", "description": "Read saved context",
        "parameters": {"type": "object", "properties": {
            "offset": {"type": "integer"}}, "required": ["offset"]},
    }}


class _Response:
    def __init__(self, body):
        self.body = io.BytesIO(json.dumps(body).encode())
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, count):
        return self.body.read(count)


def test_native_medium_balanced_request_and_reported_usage(tmp_path, monkeypatch):
    _profile(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    sent = []

    def transport(request, *, timeout):
        sent.append(json.loads(request.data))
        assert request.full_url == OPENROUTER_ENDPOINT
        return _Response({
            "id": "response-synthetic", "model": OPENROUTER_MODEL,
            "provider": "CoreWeave",
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "The saved note needs review."}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 20,
                      "total_tokens": 520, "cost": 0.0001},
        })

    adapter = OpenRouterSelectedAdapter(tmp_path, transport=transport)
    prepared = adapter.prepare(
        _configuration(), call_id="call-1", attempt_id="attempt-1",
        task_category="review", phase="collect",
        messages=[{"role": "user", "content": "Assess a saved note."}],
        tools=(_tool(),),
    )
    estimate = estimate_request_tokens(canonical(prepared.body).encode())
    assert estimate.basis == OPENROUTER_BASIS
    assert estimate.tokens > 0
    outcome = adapter.invoke(prepared)
    assert outcome.status == "complete"
    assert outcome.usage["total_tokens"] == 520
    assert outcome.provider_metadata["reported_cost_usd"] == 0.0001
    assert outcome.provider_metadata["reported_provider"] == "CoreWeave"
    assert sent == [prepared.body["native_request"]]
    assert sent[0]["reasoning"] == {"effort": "medium"}
    assert sent[0]["max_tokens"] == 512
    assert sent[0]["provider"] == {"ignore": ["groq"]}
    assert all(tool["type"] == "function" for tool in sent[0]["tools"])


def test_neat_rejects_groq_browser_and_paused_profile(tmp_path, monkeypatch):
    _profile(tmp_path, enabled=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    adapter = OpenRouterSelectedAdapter(tmp_path, transport=lambda *_a, **_k: pytest.fail(
        "paused profile must not send a request"))
    with pytest.raises(ModelPreflightError, match="only local function"):
        adapter.prepare(
            _configuration(), call_id="call-2", attempt_id="attempt-2",
            task_category="review", phase="collect",
            messages=[{"role": "user", "content": "Review."}],
            tools=({"type": "browser_search"},),
        )
    prepared = adapter.prepare(
        _configuration(), call_id="call-3", attempt_id="attempt-3",
        task_category="review", phase="collect",
        messages=[{"role": "user", "content": "Review."}], tools=(_tool(),),
    )
    assert adapter.invoke(prepared).error_kind == "credential_profile_paused"


def test_later_tool_result_can_fill_far_more_than_groq_minute_window(tmp_path):
    _profile(tmp_path)
    adapter = OpenRouterSelectedAdapter(tmp_path)
    later_context = "Synthetic follow-up observation M42 has no external claim. " * 1800
    history = [
        {"role": "user", "content": "Inspect the initial note."},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call-reader", "type": "function", "function": {
                "name": "read_context_page", "arguments": '{"offset":0}',
            },
        }]},
        {"role": "tool", "name": "read_context_page", "tool_call_id": "call-reader",
         "content": later_context},
        {"role": "user", "content": "Now assess the later context."},
    ]
    prepared = adapter.prepare(
        _configuration(), call_id="call-later", attempt_id="attempt-later",
        task_category="review", phase="collect", messages=history,
        tools=(_tool(),),
    )
    count = estimate_request_tokens(canonical(prepared.body).encode())
    assert 8000 < count.tokens < 50000
    assert prepared.body["native_request"]["messages"][-2]["content"] == later_context
    _profile(tmp_path, max_input_tokens=8000)
    smaller_adapter = OpenRouterSelectedAdapter(tmp_path)
    oversized = smaller_adapter.prepare(
        _configuration(), call_id="call-too-large", attempt_id="attempt-too-large",
        task_category="review", phase="collect", messages=history,
        tools=(_tool(),),
    )
    with pytest.raises(HTTPDispatchBlocked, match="local input/output ceiling"):
        smaller_adapter.invoke(oversized)


def test_configured_output_cap_is_enforced(tmp_path):
    _profile(tmp_path)
    adapter = OpenRouterSelectedAdapter(tmp_path)
    prepared = adapter.prepare(
        _configuration(10000), call_id="call-max-output", attempt_id="attempt-max-output",
        task_category="research", phase="collect",
        messages=[{"role": "user", "content": "Investigate the supplied material."}],
        tools=(_tool(),),
    )
    assert prepared.body["native_request"]["max_tokens"] == 10000
    with pytest.raises(ModelPreflightError, match="pinned OpenRouter"):
        adapter.prepare(
            _configuration(10001), call_id="call-over-output", attempt_id="attempt-over-output",
            task_category="research", phase="collect",
            messages=[{"role": "user", "content": "Investigate the supplied material."}],
            tools=(_tool(),),
        )


def test_openrouter_http_refusal_is_captured_without_retry(tmp_path, monkeypatch):
    _profile(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    attempts = []

    def transport(request, *, timeout):
        attempts.append(request)
        raise urllib.error.HTTPError(
            request.full_url, 429, "limited", {"Retry-After": "30"}, io.BytesIO(json.dumps({
                "error": {"message": "synthetic limit", "code": 429},
            }).encode()),
        )

    adapter = OpenRouterSelectedAdapter(tmp_path, transport=transport)
    prepared = adapter.prepare(
        _configuration(), call_id="call-4", attempt_id="attempt-4",
        task_category="review", phase="collect",
        messages=[{"role": "user", "content": "Review."}], tools=(_tool(),),
    )
    outcome = adapter.invoke(prepared)
    assert len(attempts) == 1
    assert outcome.http_status == 429
    assert outcome.retry_after_seconds == 30
    assert outcome.status == "failed"
    assert outcome.response_sha256


@pytest.mark.parametrize(
    ("status", "code", "retry_after"),
    [(400, "tool_use_failed", None), (503, "upstream_unavailable", "4")],
)
def test_openrouter_model_failure_keeps_its_http_class_without_tool_effect(
    tmp_path, monkeypatch, status, code, retry_after,
):
    _profile(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    attempts = []

    def transport(request, *, timeout):
        attempts.append(request)
        headers = {"Retry-After": retry_after} if retry_after else {}
        error = {
            "code": code, "type": (
                "invalid_request_error" if status == 400 else "upstream_error"),
            "message": "Synthetic provider failure before any tool result",
        }
        if status == 400:
            error["failed_generation"] = (
                '<tool_call><function=publish_result><parameter=text>Incomplete'
            )
        raise urllib.error.HTTPError(
            request.full_url, status, "synthetic refusal", headers,
            io.BytesIO(json.dumps({"error": error}).encode()),
        )

    adapter = OpenRouterSelectedAdapter(tmp_path, transport=transport)
    prepared = adapter.prepare(
        _configuration(), call_id=f"call-http-{status}",
        attempt_id=f"attempt-http-{status}", task_category="review",
        phase="collect", messages=[{"role": "user", "content": "Review."}],
        tools=(_tool(),),
    )
    outcome = adapter.invoke(prepared)
    assert len(attempts) == 1
    assert outcome.status == "failed"
    assert outcome.error_kind == "http_error"
    assert outcome.http_status == status
    assert outcome.provider_error["code"] == code
    assert outcome.response_sha256
    assert outcome.usage == {}
    assert outcome.tool_calls == ()
    assert outcome.retry_after_seconds == (4 if retry_after else None)
    assert outcome.failed_generation_status == (
        "returned" if status == 400 else "not_applicable")
    assert bool(outcome.failed_generation) is (status == 400)
    assert "failed_generation" not in outcome.provider_error


def test_openrouter_length_cutoff_does_not_execute_partial_tool_arguments(
    tmp_path, monkeypatch,
):
    _profile(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    attempts = []

    def transport(request, *, timeout):
        attempts.append(request)
        return _Response({
            "id": "synthetic-length-cutoff", "model": OPENROUTER_MODEL,
            "choices": [{"finish_reason": "length", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "partial-call", "type": "function", "function": {
                    "name": "publish_result", "arguments": '{"title":"unfinished"',
                }}],
            }}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 512,
                      "total_tokens": 612},
        })

    adapter = OpenRouterSelectedAdapter(tmp_path, transport=transport)
    prepared = adapter.prepare(
        _configuration(), call_id="call-length", attempt_id="attempt-length",
        task_category="review", phase="collect",
        messages=[{"role": "user", "content": "Review."}], tools=(_tool(),),
    )
    outcome = adapter.invoke(prepared)
    assert len(attempts) == 1
    assert outcome.status == "partial"
    assert outcome.finish_reason == "length"
    assert outcome.tool_calls == ()
    assert outcome.usage["total_tokens"] == 612
