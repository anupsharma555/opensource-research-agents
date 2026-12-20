"""Use a verified same-setting TPM refusal to bound later model preparation."""

from __future__ import annotations

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from tests.mission.test_service import answer, service


def test_combined_admission_hint_bounds_a_fresh_request_and_capacity(tmp_path, monkeypatch):
    host = service(
        tmp_path, monkeypatch,
        lambda request, *, timeout: answer("Synthetic result.", 1),
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="fresh-combined-admission-budget",
            question="Assess supplied synthetic material.",
            evidence_text="A synthetic comparison has an uncertain result.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")

        class VerifiedCache:
            def __init__(self, *, cap=8192, effort="medium", scope_matches=True):
                self.cap = cap
                self.effort = effort
                self.scope_matches = scope_matches

            def latest(self, scope):
                selected = scope if self.scope_matches else {**scope, "model": "other-model"}
                return {"combined_admission_hints": [{
                    "scope": selected,
                    "observed_limit_tokens": 8000,
                    "combined_admission_overhead_tokens": 446,
                    "max_completion_tokens": self.cap,
                    "reasoning_effort": self.effort,
                    "receipt_ref": {"kind": "model_response_receipt", "id": "verified-413",
                                    "version": 1},
                    "source_state_path": str(tmp_path / "prior"),
                    "admission_basis": "verified_saved_provider_tpm_413",
                }]}

        host.provider_limit_cache = VerifiedCache()
        selected = host._effective_input_budget(control)
        assert selected["combined_admission_limit_tokens"] == 8000
        assert selected["combined_admission_overhead_tokens"] == 446
        assert selected["combined_admission_basis"] == "verified_saved_provider_tpm_413"

        assert host._schedule_model(control)
        call = host._control(run.run_id, "agent-synthesis")["body"]["call_ref"]
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        stage = budget["request_stage_token_estimate"]
        local = budget["request_token_estimate"]["tokens"]
        assert stage["combined_admission_limit_tokens"] == 8000
        assert stage["combined_admission_headroom_tokens"] == 574
        assert stage["admission_target_tokens"] <= 7426
        assert local + stage["combined_admission_headroom_tokens"] <= 8000
        assert stage["estimated_demand_tokens"] == local + 574
        assert budget["estimated_tokens_with_completion_reservation"] == local
    finally:
        host.close()


def test_combined_admission_hint_requires_same_scope_cap_and_effort(tmp_path, monkeypatch):
    host = service(
        tmp_path, monkeypatch,
        lambda request, *, timeout: answer("Synthetic result.", 1),
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="combined-hint-setting-boundary",
            question="Assess a synthetic claim.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")

        class MismatchedCache:
            def __init__(self, *, field):
                self.field = field

            def latest(self, scope):
                hint = {
                    "scope": scope,
                    "observed_limit_tokens": 8000,
                    "combined_admission_overhead_tokens": 446,
                    "max_completion_tokens": 8192,
                    "reasoning_effort": "medium",
                    "receipt_ref": {"kind": "model_response_receipt", "id": "verified-413",
                                    "version": 1},
                    "source_state_path": str(tmp_path / "prior"),
                    "admission_basis": "verified_saved_provider_tpm_413",
                }
                if self.field == "scope":
                    hint["scope"] = {**scope, "credential_profile": "other-profile"}
                elif self.field == "cap":
                    hint["max_completion_tokens"] = 4096
                else:
                    hint["reasoning_effort"] = "low"
                return {"combined_admission_hints": [hint]}

        for field in ("scope", "cap", "effort"):
            host.provider_limit_cache = MismatchedCache(field=field)
            assert "combined_admission_limit_tokens" not in host._effective_input_budget(control)
    finally:
        host.close()


def test_large_prior_completion_changes_pacing_not_current_packet_fit(
    tmp_path, monkeypatch,
):
    host = service(
        tmp_path, monkeypatch,
        lambda request, *, timeout: answer("Synthetic result.", 1),
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="prior-output-combined-budget",
            question="Assess supplied synthetic material.",
            evidence_text="A synthetic source has a bounded uncertainty.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        prior = host.store.transact(
            "saved-large-prior-completion", {},
            lambda tx: ref(tx.put("model_response_receipt", "saved-large-prior-completion", {
                "mission_id": control["body"]["mission_id"],
                "task_id": control["body"]["task_id"],
                "status": "complete", "usage": {"completion_tokens": 7900},
            })), mission_id=control["body"]["mission_id"],
        )
        host._update_control(control, response_ref=prior)

        class VerifiedCache:
            def latest(self, scope):
                return {"combined_admission_hints": [{
                    "scope": scope, "observed_limit_tokens": 8000,
                    "combined_admission_overhead_tokens": 446,
                    "max_completion_tokens": 8192, "reasoning_effort": "medium",
                    "receipt_ref": {"kind": "model_response_receipt", "id": "verified-413",
                                    "version": 1},
                    "source_state_path": str(tmp_path / "prior"),
                    "admission_basis": "verified_saved_provider_tpm_413",
                }]}

        host.provider_limit_cache = VerifiedCache()
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        call = host._control(run.run_id, "agent-synthesis")["body"]["call_ref"]
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        stage = budget["request_stage_token_estimate"]
        local = budget["request_token_estimate"]["tokens"]
        assert local + 574 <= 8000
        assert stage["admission_target_tokens"] <= 7426
        assert stage["prior_completion_reservation"] == 7900
        assert stage["estimated_demand_tokens"] == local + 7900 + 574
    finally:
        host.close()


def test_indexed_verified_cache_avoids_receipt_history_scan(tmp_path, monkeypatch):
    host = service(
        tmp_path, monkeypatch,
        lambda request, *, timeout: answer("Synthetic result.", 1),
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="bounded-combined-evidence-lookup",
            question="Assess a synthetic claim.", agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")

        class IndexedCache:
            def latest(self, scope):
                return {
                    "scope": scope, "observed_limit_tokens": 8000,
                    "observed_at": 1.0, "source_state_path": str(tmp_path / "prior"),
                    "receipt_ref": {"kind": "model_response_receipt", "id": "header",
                                    "version": 1},
                    "request_sha256": "synthetic-header-hash",
                    "basis": "verified_saved_provider_limit_header",
                    "combined_admission_hints": [{
                        "scope": scope, "observed_limit_tokens": 8000,
                        "combined_admission_overhead_tokens": 446,
                        "max_completion_tokens": 8192,
                        "reasoning_effort": "medium",
                        "receipt_ref": {"kind": "model_response_receipt", "id": "verified-413",
                                        "version": 1},
                        "source_state_path": str(tmp_path / "prior"),
                        "admission_basis": "verified_saved_provider_tpm_413",
                    }],
                }

        host.provider_limit_cache = IndexedCache()
        original_heads = host._heads

        def no_receipt_scan(kind, *args, **kwargs):
            if kind == "model_response_receipt":
                raise AssertionError("Indexed cache must not scan every model response")
            return original_heads(kind, *args, **kwargs)

        monkeypatch.setattr(host, "_heads", no_receipt_scan)
        budget = host._effective_input_budget(control)
        assert budget["observed_limit_tokens"] == 8000
        assert budget["combined_admission_limit_tokens"] == 8000
        assert budget["combined_admission_overhead_tokens"] == 446
    finally:
        host.close()
