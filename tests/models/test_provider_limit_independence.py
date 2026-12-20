"""A transient combined-limit read must not erase independently verified ITPM."""

from __future__ import annotations

import sqlite3
import time

from ora.models import provider_limits
from ora.models.profiles import QWEN_MODEL
from ora.models.provider_limits import TTL_SECONDS, ProviderLimitCache
from tests.mission.test_mixed_model_scheduling import request
from tests.mission.test_service import service
from tests.models.test_provider_limits import _receipt


def _cache_with_separate_observations(tmp_path):
    now = time.time()
    kwargs = {
        "profile": "backup",
        "quota": "groq-selected",
        "endpoint": "https://api.groq.com/openai/v1/chat/completions",
        "model": QWEN_MODEL,
    }
    refused, refused_ref, scope = _receipt(
        tmp_path / "input-refusal", at=now - 30,
        input_limit=7000, input_requested=7030, **kwargs,
    )
    success, success_ref, _ = _receipt(
        tmp_path / "newer-success", at=now - 10,
        status="complete", http_status=200, **kwargs,
    )
    cache = ProviderLimitCache(tmp_path / "cache")
    assert cache.record(refused, refused_ref)["observed_input_limit_tokens"] == 7000
    assert cache.record(success, success_ref)["receipt_ref"] == success_ref
    return cache, scope, refused, refused_ref, success


def _unavailable_combined_snapshot(monkeypatch, success):
    original = provider_limits._verified_from_snapshot

    def verify(path, receipt_ref, *, now, input_limit=False):
        if path == success.root and not input_limit:
            return None  # A changing source DB/WAL cannot supply a coherent snapshot.
        return original(path, receipt_ref, now=now, input_limit=input_limit)

    monkeypatch.setattr(provider_limits, "_verified_from_snapshot", verify)
    return original


def test_independent_input_evidence_survives_transient_combined_snapshot(
    tmp_path, monkeypatch,
):
    cache, scope, refused, refused_ref, success = _cache_with_separate_observations(tmp_path)
    assert cache.latest(scope)["observed_limit_tokens"] == 8000
    original = _unavailable_combined_snapshot(monkeypatch, success)

    hint = cache.latest(scope)
    assert hint is not None
    assert hint["scope"] == scope
    assert hint["observed_input_limit_tokens"] == 7000
    assert hint["input_limit_receipt_ref"] == refused_ref
    assert hint["input_limit_source_state_path"] == str(refused.root)
    assert "observed_limit_tokens" not in hint  # The failed 8K proof cannot be reused.
    assert "receipt_ref" not in hint
    assert cache.latest({**scope, "model": "other/model"}) is None
    assert cache.latest(scope, now=time.time() + TTL_SECONDS + 1) is None
    monkeypatch.setattr(provider_limits, "_verified_from_snapshot", original)
    assert cache.latest(scope)["observed_limit_tokens"] == 8000


def test_transient_combined_failure_does_not_accept_tampered_input_row(
    tmp_path, monkeypatch,
):
    cache, scope, _refused, _refused_ref, success = _cache_with_separate_observations(tmp_path)
    _unavailable_combined_snapshot(monkeypatch, success)
    with sqlite3.connect(cache.path) as db:
        db.execute("UPDATE input_observations SET observed_input_limit_tokens=7100")
    assert cache.latest(scope) is None


def test_host_still_packs_under_independent_input_limit_when_combined_is_unavailable(
    tmp_path, monkeypatch,
):
    cache, scope, _refused, refused_ref, success = _cache_with_separate_observations(tmp_path)
    _unavailable_combined_snapshot(monkeypatch, success)
    host = service(tmp_path / "mission", monkeypatch, lambda *_a, **_kw: None)
    try:
        selected = request("input-survives-changing-combined", cap=960)
        selected.credential_profile = "backup"
        run_id = host.start(selected).run_id
        host.provider_limit_cache = cache
        control = host._control(run_id, "agent-critique")
        assert cache.latest(scope)["observed_input_limit_tokens"] == 7000
        budget = host._effective_input_budget(control)
        assert budget["observed_input_limit_tokens"] == 7000
        assert "observed_limit_tokens" not in budget
        assert budget["input_limit_receipt_ref"] == refused_ref

        assert host._schedule_model(control)
        call = host._control(run_id, "agent-critique")["body"]["call_ref"]
        prepared = host.store.get("mission_call_budget", call["id"])["body"]
        stage = prepared["request_stage_token_estimate"]
        assert stage["observed_input_limit_tokens"] == 7000
        assert prepared["request_token_estimate"]["tokens"] + stage[
            "input_limit_headroom_tokens"
        ] <= 7000
        assert not host.store.records("model_response_receipt")
    finally:
        host.close()
