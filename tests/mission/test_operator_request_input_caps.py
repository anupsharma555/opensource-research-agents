"""Operator request sizing stays separate from provider observations and quota."""

import json
import time

import pytest

from ora.contracts.models import LiveStartRequest
from ora.credentials import GroqCredentialProfiles
from ora.mission.context import ContextOverflow
from ora.models.profiles import GPT_OSS_MODEL, QWEN_MODEL
from tests.mission.test_service import serialized_peer_name, service, tool
from tests.mission.test_three_actor_routes import _gemini_profiles


def _profiles(tmp_path, caps):
    root = tmp_path / "profiles"
    config = root / ".local/groq-credential-profiles.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"version": 1, "profiles": {
        "primary": {"request_input_caps": caps},
    }}))
    return GroqCredentialProfiles(root)


def _case(tmp_path, monkeypatch, *, caps, transport=None, source_repetitions=45):
    if transport is None:
        def no_dispatch(*_args, **_kwargs):
            raise AssertionError("Offline request sizing must not dispatch a model")

        transport = no_dispatch
    host = service(tmp_path / "mission", monkeypatch, transport)
    host.credential_profiles = _profiles(tmp_path, caps)
    host.gemini_profiles = _gemini_profiles(tmp_path)
    run = host.start(LiveStartRequest(
        request_id="operator-capped-synthetic-collaboration",
        question="Compare a synthetic intervention and control, then ask for independent methods review.",
        scope="Keep treatment arms, initial response and final outcome distinct.",
        evidence_text=(
            "Synthetic trial: intervention and control were randomized. "
            "An early response differed, while the final score comparison was uncertain. "
        ) * source_repetitions,
        agent_ids=["agent-synthesis", "agent-critique"],
        required_agent_ids=["agent-synthesis", "agent-critique"],
        actor_routes=True,
        agent_models={"agent-critique": {
            "model": QWEN_MODEL, "reasoning_effort": "medium",
            "max_completion_tokens": 960,
        }},
    ))
    return host, run.run_id


def test_fresh_actor_packets_use_scoped_operator_caps_without_provider_headroom(
    tmp_path, monkeypatch,
):
    host, run_id = _case(tmp_path, monkeypatch, caps={
        GPT_OSS_MODEL: 7400, QWEN_MODEL: 6800,
    })
    try:
        for alias, model, cap in (
            ("agent-synthesis", GPT_OSS_MODEL, 7400),
            ("agent-critique", QWEN_MODEL, 6800),
        ):
            control = host._control(run_id, alias)
            budget = host._effective_input_budget(control)
            assert budget["operator_request_input_ceiling_tokens"] == cap
            assert "observed_limit_tokens" not in budget
            assert host._schedule_model(control)
            call_ref = host._control(run_id, alias)["body"]["call_ref"]
            call = host.store.get(**call_ref)
            intent = host.store.get(
                "model_request_intent", f"model-intent:{call_ref['id']}:{call_ref['version']}",
            )
            packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
            saved_budget = host.store.get("mission_call_budget", call_ref["id"])["body"]
            assert packet["model"] == model
            assert packet["max_completion_tokens"] == call["body"]["settings"][
                "max_completion_tokens"
            ]
            assert saved_budget["operator_request_input_ceiling_tokens"] == cap
            assert saved_budget["observed_account_limit"] is None
            assert saved_budget["exact_complete_request_estimate_tokens"] <= cap
            assert saved_budget["request_stage_token_estimate"][
                "operator_request_input_ceiling_tokens"
            ] == cap
            serialized = json.dumps(packet)
            assert "Keep treatment arms, initial response and final outcome distinct" in serialized
            assert "Synthetic trial: intervention and control were randomized" in serialized
            assert "peer_request" in serialized
        assert host.store.records("model_dispatch_attempt") == []
        assert host.store.records("model_response_receipt") == []
    finally:
        host.close()


def test_verified_input_hint_remains_separate_and_tighter_than_operator_cap(
    tmp_path, monkeypatch,
):
    host, run_id = _case(tmp_path, monkeypatch, caps={QWEN_MODEL: 6800})

    class Cache:
        def latest(self, selection):
            if selection["model"] != QWEN_MODEL:
                return None
            return {
                "scope": selection,
                "observed_input_limit_tokens": 6700,
                "input_admission_discrepancy_tokens": 58,
                "input_limit_basis": "verified_saved_provider_itpm_413",
                "receipt_ref": {"kind": "model_response_receipt", "id": "fixture", "version": 1},
                "source_state_path": str(tmp_path / "fixture"),
            }

    try:
        host.provider_limit_cache = Cache()
        sage = host._effective_input_budget(host._control(run_id, "agent-synthesis"))
        assert "operator_request_input_ceiling_tokens" not in sage
        mxra = host._effective_input_budget(host._control(run_id, "agent-critique"))
        assert mxra["operator_request_input_ceiling_tokens"] == 6800
        assert mxra["observed_input_limit_tokens"] == 6700
        assert "observed_limit_tokens" not in mxra
        assert host._schedule_model(host._control(run_id, "agent-critique"))
        call_ref = host._control(run_id, "agent-critique")["body"]["call_ref"]
        budget = host.store.get("mission_call_budget", call_ref["id"])["body"]
        assert budget["exact_complete_request_estimate_tokens"] <= 6700 - 128
        assert budget["operator_request_input_ceiling_tokens"] == 6800
        assert budget["observed_account_limit"] is None
    finally:
        host.close()


@pytest.mark.parametrize("probe", [False, True])
def test_provider_token_hint_and_probe_cannot_relax_operator_cap(
    tmp_path, monkeypatch, probe,
):
    host, run_id = _case(tmp_path, monkeypatch, caps={QWEN_MODEL: 6800})

    class Cache:
        def latest(self, selection):
            if selection["model"] != QWEN_MODEL:
                return None
            return {
                "scope": selection, "observed_limit_tokens": 8000,
                "basis": "verified_saved_provider_limit_header",
                "receipt_ref": {
                    "kind": "model_response_receipt", "id": "synthetic", "version": 1,
                },
                "source_state_path": "synthetic",
            }

    try:
        host.provider_limit_cache = Cache()
        control = host._control(run_id, "agent-critique")
        assert host._prepare_model(control, allow_rate_probe=probe)
        call_ref = host._control(run_id, "agent-critique")["body"]["call_ref"]
        budget = host.store.get("mission_call_budget", call_ref["id"])["body"]
        assert budget["operator_request_input_ceiling_tokens"] == 6800
        assert budget["observed_account_limit"] == 8000
        assert budget["exact_complete_request_estimate_tokens"] <= 6800
        assert budget["rate_admission_policy"] == (
            "provider_feedback_probe" if probe else "estimate_pacing"
        )
        assert host.store.records("model_dispatch_attempt") == []
    finally:
        host.close()


def test_unconfigured_profile_keeps_ordinary_budget_shape(tmp_path, monkeypatch):
    host, run_id = _case(tmp_path, monkeypatch, caps={QWEN_MODEL: 6800})
    try:
        host.credential_profiles = GroqCredentialProfiles(tmp_path / "unconfigured")
        assert "operator_request_input_ceiling_tokens" not in host._effective_input_budget(
            host._control(run_id, "agent-synthesis")
        )
        assert host._schedule_model(host._control(run_id, "agent-synthesis"))
        call_ref = host._control(run_id, "agent-synthesis")["body"]["call_ref"]
        budget = host.store.get("mission_call_budget", call_ref["id"])["body"]
        assert "operator_request_input_ceiling_tokens" not in budget
        assert "operator_request_input_ceiling_tokens" not in budget[
            "request_stage_token_estimate"
        ]
    finally:
        host.close()


def test_cap_keeps_deferred_peer_route_or_source_free_reader(tmp_path, monkeypatch):
    for repetitions, expected_mode in ((45, "all_allowed_sources_fit"),
                                       (300, "source_free_recovery")):
        host, run_id = _case(
            tmp_path / str(repetitions), monkeypatch,
            caps={QWEN_MODEL: 6800}, source_repetitions=repetitions,
        )
        try:
            control = host._control(run_id, "agent-critique")
            source_id = control["body"]["source_refs"][0]["id"]
            assert host._schedule_model(control)
            call_ref = host._control(run_id, "agent-critique")["body"]["call_ref"]
            budget = host.store.get("mission_call_budget", call_ref["id"])["body"]
            intent = host.store.get(
                "model_request_intent", f"model-intent:{call_ref['id']}:{call_ref['version']}",
            )
            packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
            serialized = json.dumps(packet)
            tools = {item["function"]["name"] for item in packet["tools"]}
            assert budget["source_turn_mode"] == expected_mode
            assert budget["exact_complete_request_estimate_tokens"] <= 6800
            assert "request_capability" in tools
            assert "peer_request" in serialized  # Route remains discoverable when deferred.
            assert source_id in serialized
            if expected_mode == "source_free_recovery":
                assert "read_source_inventory" in tools
                assert "read_source_window" in tools
                assert "Synthetic trial: intervention and control were randomized" not in serialized
            else:
                assert "Synthetic trial: intervention and control were randomized" in serialized
        finally:
            host.close()


def test_impossible_operator_cap_stops_before_intent_or_dispatch(tmp_path, monkeypatch):
    host, run_id = _case(tmp_path, monkeypatch, caps={QWEN_MODEL: 1000})
    try:
        with pytest.raises(ContextOverflow, match="available input target"):
            host._schedule_model(host._control(run_id, "agent-critique"))
        diagnostics = host.store.records("mission_host_diagnostic")
        assert any(item["body"].get("operator_request_input_ceiling_tokens") == 1000
                   and item["body"].get("reason") == "required_context_not_admitted"
                   for item in diagnostics)
        assert host.store.records("model_request_intent") == []
        assert host.store.records("model_dispatch_attempt") == []
    finally:
        host.close()


def test_same_cap_reapplies_after_saved_source_read_and_restart(tmp_path, monkeypatch):
    source_ref = None
    calls = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        assert serialized_peer_name(packet) == "Sage"
        calls.append(packet)
        assert len(calls) == 1
        return tool("read_source_window", {
            "source_id": source_ref["id"], "source_version": source_ref["version"],
            "block_offset": 0, "char_offset": 0, "char_limit": 1000,
            "selection_mode": "replace",
        }, 1)

    host, run_id = _case(
        tmp_path, monkeypatch, caps={GPT_OSS_MODEL: 7400}, transport=transport,
    )
    synthetic_gemini = host.gemini_profiles
    try:
        source_ref = host._control(run_id, "agent-synthesis")["body"]["source_refs"][0]
        host._update_control(
            host._control(run_id, "agent-critique"), phase="retry_at",
            retry_at=time.time() + 3600, waiting_reason="Synthetic sibling hold",
        )
        for _ in range(300):
            host._drive_run(host._run(run_id))
            sage = host._control(run_id, "agent-synthesis")
            if sage["body"]["phase"] == "ready_model" and sage["body"]["tool_turn_refs"]:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("The first source read did not reach accepted state")
        assert len(calls) == 1
        prior_turn = sage["body"]["tool_turn_refs"][-1]
    finally:
        host.close()

    reopened = service(tmp_path / "mission", monkeypatch, transport)
    try:
        reopened.credential_profiles = _profiles(tmp_path, {GPT_OSS_MODEL: 7400})
        reopened.gemini_profiles = synthetic_gemini
        sage = reopened._control(run_id, "agent-synthesis")
        assert sage["body"]["tool_turn_refs"][-1] == prior_turn
        assert reopened._schedule_model(sage)
        current = reopened._control(run_id, "agent-synthesis")
        call_ref = current["body"]["call_ref"]
        budget = reopened.store.get("mission_call_budget", call_ref["id"])["body"]
        intent = reopened.store.get(
            "model_request_intent", f"model-intent:{call_ref['id']}:{call_ref['version']}",
        )
        packet = json.loads(reopened.store.read_blob(intent["body"]["blob"]["sha256"]))
        assert budget["operator_request_input_ceiling_tokens"] == 7400
        assert budget["exact_complete_request_estimate_tokens"] <= 7400
        assert "Synthetic trial: intervention and control were randomized" in json.dumps(packet)
        assert "read_source_window" in json.dumps(packet)
        assert len(calls) == 1  # Preparation after restart did not call the provider.
    finally:
        reopened.close()
