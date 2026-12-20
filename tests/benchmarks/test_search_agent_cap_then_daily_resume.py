"""A prior local token denial survives a later captured daily refusal."""

from __future__ import annotations

import json
import shutil
import sqlite3
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from ora.mission import MissionService, model_bindings
from ora.retrieval.agent_validation_budget import AgentBudget
from ora.state import StateStore
from tests.benchmarks.test_search_agent_runner import project, response, runner
from tests.mission.test_service import answer, tool


def test_daily_hold_stop_accepts_waiting_model_work_only_without_active_dispatch(
    monkeypatch,
):
    models = {"agent-synthesis": "synthetic-model",
              "agent-critique": "synthetic-model"}
    monkeypatch.setattr(model_bindings, "resolve_agent_model", lambda _run, alias: {
        "model_id": models[alias],
    })
    now = 100.0
    pending = {"body": {
        "phase": "pending_model", "alias": "agent-synthesis", "actor_id": "sage",
        "work_id": "pending-work", "capacity_wait_until": 120.0,
        "waiting_reason": "Waiting for the provider's saved capacity or retry interval",
    }}
    held = {"body": {
        "phase": "retry_at", "alias": "agent-critique", "actor_id": "mxra",
        "work_id": None, "retry_at": 200.0,
        "waiting_reason": "Both credential lanes reached a confirmed daily model limit",
    }}
    controls = [pending, held]
    capacity = {"phase": "waiting", "wake_at": 120.0, "reservation": False,
                "local_active": False, "external_active": False}
    holds = {"primary": 210.0, "backup": 200.0}
    spec = SimpleNamespace(kind="model", run_id="synthetic-run", actor_id="sage",
                           work_id="pending-work", configuration_ref={"id": "config"})
    work = {"body": {"phase": "pending"}}
    host = SimpleNamespace(
        _run=lambda _run_id: {"body": {}},
        _credential_failover_policy=lambda _run_id: {"body": {}},
        _controls=lambda _run_id: controls,
        _effective_credential=lambda _run, _model: {
            "credential_profile": "primary", "quota_domain": "primary",
        },
        credential_profiles=SimpleNamespace(
            verified_failover_target=lambda _profile, _run_id: {
                "credential_profile": "backup", "quota_domain": "backup",
            },
        ),
        _daily_exhaustion=lambda domain, model: ({
            "body": {"eligible_after": holds[domain]},
        } if model == "synthetic-model" else None),
        _work_for=lambda _control: work,
        executor=SimpleNamespace(_spec_from=lambda _work: spec,
                                 _capacity_id=lambda _spec: "capacity"),
        store=SimpleNamespace(get=lambda **_ref: {"body": {
            "model_id": "synthetic-model",
        }}),
        capacity=SimpleNamespace(get=lambda _id: capacity),
    )

    assert runner._all_open_model_work_daily_held(host, "synthetic-run", now)
    capacity["external_active"] = True
    assert not runner._all_open_model_work_daily_held(host, "synthetic-run", now)
    capacity["external_active"] = False
    capacity["reservation"] = True
    assert not runner._all_open_model_work_daily_held(host, "synthetic-run", now)
    capacity["reservation"] = False
    pending["body"]["capacity_wait_until"] = None
    assert not runner._all_open_model_work_daily_held(host, "synthetic-run", now)
    pending["body"]["capacity_wait_until"] = 120.0
    controls.append({"body": {"phase": "pending_tool", "alias": "agent-critique"}})
    assert not runner._all_open_model_work_daily_held(host, "synthetic-run", now)
    controls.pop()
    models["agent-critique"] = "other-model"
    assert not runner._all_open_model_work_daily_held(host, "synthetic-run", now)
    models["agent-critique"] = "synthetic-model"
    holds["backup"] = now
    assert not runner._all_open_model_work_daily_held(host, "synthetic-run", now)


def _two_phase_case(tmp_path, monkeypatch, *, verified_domains=False,
                    initial_profile="primary", legacy_primary=False):
    policy_path = project(tmp_path, monkeypatch)
    if verified_domains:
        policy = json.loads(policy_path.read_text())
        for name in (("backup",) if legacy_primary else ("primary", "backup")):
            policy["profiles"][name].update(
                quota_domain=f"groq-synthetic-{name}", quota_domain_verified=True,
            )
        policy_path.write_text(json.dumps(policy))
        monkeypatch.setenv("GROQ_API_KEY_BACKUP", "synthetic-backup-groq")
    request = {
        "request_id": "synthetic-cap-then-daily-refusal",
        "question": "Summarize a synthetic observation and its uncertainty.",
        "scope": "Use only the supplied synthetic observation.",
        "evidence_text": "Synthetic observation: one site recorded 3 units.",
        "agent_ids": ["agent-synthesis"], "credential_profile": initial_profile,
        "allow_vision": False,
    }
    sent = []

    def injected_http(_handler, _class, outgoing, **_kwargs):
        sent.append(outgoing)
        if len(sent) == 1:
            payload = tool("discover_capabilities", {}, 1).payload
            payload["usage"] = {
                "prompt_tokens": 11_000, "completion_tokens": 1_000,
                "total_tokens": 12_000,
            }
            return response(outgoing, json.dumps(payload).encode())
        if len(sent) == 2:
            refusal = response(outgoing, json.dumps({"error": {
                "type": "tokens", "code": "rate_limit_exceeded",
                "message": "Synthetic on tokens per day (TPD): Limit 200000, Used 199000, Requested 6000",
            }}).encode(), status=429)
            refusal.headers["retry-after"] = "1"
            refusal.headers["x-ratelimit-limit-tokens"] = "8000"
            return refusal
        pytest.fail("Daily refusal must stop before a second phase-two HTTP request")

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", injected_http)
    state_init = StateStore.__init__
    budget_init = AgentBudget.__init__

    def aligned_store(self, *args, **kwargs):
        kwargs.setdefault("clock", lambda: runner.time.time())
        return state_init(self, *args, **kwargs)

    def aligned_budget(self, *args, **kwargs):
        kwargs.setdefault("clock", lambda: runner.time.time())
        return budget_init(self, *args, **kwargs)

    monkeypatch.setattr(StateStore, "__init__", aligned_store)
    monkeypatch.setattr(AgentBudget, "__init__", aligned_budget)
    common = dict(
        execution_mode="offline_test", start_request=request, model_limit=None,
        retrieval_limit=0, deadline_seconds=30, accounting_only=False,
        until_complete=False,
    )
    first = tmp_path / ".local/search-validation/cap-then-daily-first"
    first_result = runner.run_case(tmp_path, first, token_limit=20_000, **common)
    assert first_result["outcome"] == "token_cap"
    assert len(sent) == 1
    first_store = StateStore(first / "state")
    assert sum(item["body"].get("status") == "blocked_before_external_effect"
               for item in first_store.records("model_dispatch_attempt")) == 1
    assert json.loads((first / "budget.json").read_text())["planned_tokens"] == 12_000

    original_open = AgentBudget.open

    def stop_after_captured_daily(self, *args, **kwargs):
        try:
            return original_open(self, *args, **kwargs)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                error = json.loads(exc.fp.getvalue())["error"]
                assert error["type"] == "tokens"
                assert error["code"] == "rate_limit_exceeded"
                assert "TPD" in error["message"]
                with self._mutex:
                    self.data["stop_reason"] = "observation_window_ended"
                    self._save()
            raise

    monkeypatch.setattr(AgentBudget, "open", stop_after_captured_daily)
    second = tmp_path / ".local/search-validation/cap-then-daily-second"
    second_result = runner.run_case(
        tmp_path, second, resume_case=first, token_limit=20_000,
        token_ceiling_increase=20_000, **common,
    )
    assert second_result["outcome"] == "observation_window_ended"
    assert second_result["dispatch_drain_status"] == "settled"
    assert len(sent) == 2
    budget = json.loads((second / "cumulative-budget.json").read_text())
    assert len(budget["model_attempts"]) == 2
    daily = budget["model_attempts"][-1]
    assert daily["status"] == 429 and daily["state"] == "rate_limited"
    assert daily.get("actual_tokens") is None
    assert daily["usage_status"] == "unreported_reservation_retained"
    assert budget["planned_tokens"] == 12_000 + daily["planned_tokens"]
    second_store = StateStore(second / "state")
    assert sum(item["body"].get("status") == "blocked_before_external_effect"
               for item in second_store.records("model_dispatch_attempt")) == 1
    return second, request


def _admit(tmp_path, case, request):
    return runner._resume_source(
        tmp_path, case, request, "offline_test", model_limit=None,
        token_limit=40_000, retrieval_limit=0, deadline_seconds=30,
        accounting_only=False, until_complete=False,
    )


def test_cap_then_daily_refusal_preserves_local_denial_and_unknown_reservation(
    tmp_path, monkeypatch,
):
    second, request = _two_phase_case(tmp_path, monkeypatch)
    before = runner._state_digest(second / "state")
    lineage = _admit(tmp_path, second, request)
    assert lineage["source_boundary"] == "clean_observation_stop"
    assert lineage["terminal_observation_429"] is True
    assert lineage["prior_cumulative"]["model_http_attempts"] == 2
    assert lineage["prior_cumulative"]["unknown_model_reservations"] > 0
    assert runner._state_digest(second / "state") == before


@pytest.mark.parametrize("initial,other,legacy_primary,stop_after_switch", [
    ("primary", "backup", False, False),
    ("backup", "primary", True, False),
    ("backup", "primary", True, True),
])
def test_daily_refusal_resume_opts_in_and_switches_future_call_only(
    tmp_path, monkeypatch, initial, other, legacy_primary, stop_after_switch,
):
    original_budget_open = AgentBudget.open
    second, request = _two_phase_case(
        tmp_path, monkeypatch, verified_domains=True,
        initial_profile=initial, legacy_primary=legacy_primary,
    )
    source_digest = runner._state_digest(second / "state")
    monkeypatch.setattr(AgentBudget, "open", original_budget_open)
    sent = []

    def backup_http(_handler, _class, outgoing, **_kwargs):
        sent.append(outgoing)
        payload = (tool("discover_capabilities", {}, len(sent) + 2).payload
                   if stop_after_switch else answer(
                       "The synthetic observation is limited to one site; attribution is uncertain.",
                       len(sent) + 2,
                   ).payload)
        return response(outgoing, json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", backup_http)
    if stop_after_switch:
        budget_instances = []
        budget_init = AgentBudget.__init__
        original_schedule = MissionService._schedule_model

        def capture_budget(self, *args, **kwargs):
            budget_init(self, *args, **kwargs)
            budget_instances.append(self)

        def stop_before_next_model(self, control, **kwargs):
            if sent:
                current = budget_instances[-1]
                with current._mutex:
                    current.data["stop_reason"] = "observation_window_ended"
                    current._save()
                return False
            return original_schedule(self, control, **kwargs)

        monkeypatch.setattr(AgentBudget, "__init__", capture_budget)
        monkeypatch.setattr(MissionService, "_schedule_model", stop_before_next_model)
    third = tmp_path / ".local/search-validation/cap-then-daily-failover"
    result = runner.run_case(
        tmp_path, third, execution_mode="offline_test", start_request=request,
        resume_case=second, model_limit=None, token_limit=40_000,
        token_ceiling_increase=40_000, retrieval_limit=0, deadline_seconds=30,
        enable_credential_failover=True,
    )
    assert result["dispatch_drain_status"] == "settled", result
    assert sent
    store = StateStore(third / "state")
    child = [row for row in store.records("mission_run")
             if row["id"] == result["run_id"]][0]
    assert child["body"]["profile"]["credentialProfile"] == initial
    transitions = store.records("mission_credential_transition")
    assert len(transitions) == 1
    assert transitions[0]["body"]["from_credential"]["credential_profile"] == initial
    assert transitions[0]["body"]["to_credential"]["credential_profile"] == other
    receipts = [row["body"] for row in store.records("model_response_receipt")]
    assert any(row["credential_profile"] == initial and row["http_status"] == 429
               for row in receipts)
    assert any(row["credential_profile"] == other and row["http_status"] in {None, 200}
               for row in receipts)
    assert runner._state_digest(second / "state") == source_digest
    if stop_after_switch:
        assert result["outcome"] == "observation_window_ended"
        lineage = runner._resume_source(
            tmp_path, third, request, "offline_test", model_limit=None,
            token_limit=80_000, retrieval_limit=0, deadline_seconds=30,
            accounting_only=False, until_complete=False,
            enable_credential_failover=True,
        )
        assert lineage["source_boundary"] == "clean_observation_stop"
        assert lineage["prior_cumulative"]["model_http_attempts"] == 3
        bad = tmp_path / ".local/search-validation/forged-transition"
        shutil.copytree(third, bad, symlinks=True)
        with sqlite3.connect(bad / "state/state.sqlite3") as db:
            row = db.execute(
                "SELECT id,body FROM records WHERE kind='mission_credential_transition'"
            ).fetchone()
            forged = json.loads(row[1])
            forged["to_credential"]["quota_domain"] = "groq-forged"
            db.execute(
                "UPDATE records SET body=? WHERE kind='mission_credential_transition' AND id=?",
                (json.dumps(forged), row[0]),
            )
        with pytest.raises(ValueError, match="credential transition"):
            runner._resume_source(
                tmp_path, bad, request, "offline_test", model_limit=None,
                token_limit=80_000, retrieval_limit=0, deadline_seconds=30,
                accounting_only=False, until_complete=False,
                enable_credential_failover=True,
            )


def test_both_daily_credential_lanes_stop_finitely_and_remain_resumable(
    tmp_path, monkeypatch,
):
    original_budget_open = AgentBudget.open
    second, request = _two_phase_case(
        tmp_path, monkeypatch, verified_domains=True,
        initial_profile="backup", legacy_primary=True,
    )
    monkeypatch.setattr(AgentBudget, "open", original_budget_open)
    sent = []

    def daily_primary(_handler, _class, outgoing, **_kwargs):
        sent.append(outgoing)
        refused = response(outgoing, json.dumps({"error": {
            "type": "tokens", "code": "rate_limit_exceeded",
            "message": "Synthetic on tokens per day (TPD): Limit 200000, Used 199000, Requested 6000",
        }}).encode(), status=429)
        refused.headers["retry-after"] = "1"
        return refused

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", daily_primary)
    third = tmp_path / ".local/search-validation/both-daily-exhausted"
    result = runner.run_case(
        tmp_path, third, execution_mode="offline_test", start_request=request,
        resume_case=second, model_limit=None, token_limit=40_000,
        token_ceiling_increase=40_000, retrieval_limit=0, deadline_seconds=30,
        enable_credential_failover=True,
    )
    assert len(sent) == 1
    assert result["outcome"] == "all_credentials_daily_exhausted"
    assert result["dispatch_drain_status"] == "settled"
    lineage = runner._resume_source(
        tmp_path, third, request, "offline_test", model_limit=None,
        token_limit=80_000, retrieval_limit=0, deadline_seconds=30,
        accounting_only=False, until_complete=False,
        enable_credential_failover=True,
    )
    assert lineage["source_boundary"] == "clean_observation_stop"
    assert lineage["prior_cumulative"]["model_http_attempts"] == 3


@pytest.mark.parametrize("tamper", ["missing_daily_receipt", "old_denial_in_new_phase"])
def test_cap_then_daily_refusal_rejects_broken_saved_lineage(
    tmp_path, monkeypatch, tamper,
):
    second, request = _two_phase_case(tmp_path, monkeypatch)
    bad = tmp_path / ".local/search-validation" / f"cap-then-daily-{tamper}"
    shutil.copytree(second, bad, symlinks=True)
    store = StateStore(bad / "state")
    if tamper == "missing_daily_receipt":
        receipt = next(item for item in store.records("model_response_receipt")
                       if item["body"].get("http_status") == 429)
        with sqlite3.connect(bad / "state/state.sqlite3") as db:
            db.execute(
                "DELETE FROM heads WHERE kind='model_response_receipt' AND id=?",
                (receipt["id"],),
            )
    else:
        marker = next(item for item in store.records("model_dispatch_attempt")
                      if item["body"].get("status") == "blocked_before_external_effect")
        work = next(item for item in store.records("executor_work")
                    if item["body"].get("superseded_intent_ref") == marker["body"]["intent_ref"])
        cap_id = work["id"].replace("executor-work:", "executor-cap:", 1)
        capacity = store.get("capacity_operation", cap_id)
        segments = json.loads((bad / "observation.json").read_text())["controller_segments"]
        attempts = [dict(item) for item in capacity["body"]["attempts"]]
        attempts[0]["at"] = segments[1]["started_at"] + 1

        def move_denial(tx):
            return tx.put("capacity_operation", cap_id, {
                **capacity["body"], "attempts": attempts,
            }, expected_version=capacity["version"])

        store.transact("move-old-denial-to-daily-phase", {}, move_denial)
    with pytest.raises(ValueError, match="exact active run"):
        _admit(tmp_path, bad, request)
