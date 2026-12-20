"""Synthetic multi-boundary resume keeps historical effects and local denials exact."""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
import urllib.request
from pathlib import Path

import pytest

from ora.contracts.models import LiveUserInputRequest
from ora.coordination.board import ref
from ora.mission import MissionService
from ora.retrieval.agent_validation_budget import AgentBudget
from ora.state import StateStore
from tests.benchmarks.test_search_agent_runner import project, response, runner


def _synthetic_chain(tmp_path: Path, monkeypatch):
    """Build two genuine finite phases without any external network transport."""
    project(tmp_path, monkeypatch)
    request = {
        "request_id": "synthetic-multi-boundary-cap",
        "question": "Compare the synthetic observation and independently check its limitation.",
        "scope": "Use only the supplied synthetic observation.",
        "evidence_text": "Synthetic observation: two meters showed a bounded change.",
        "agent_ids": ["agent-synthesis", "agent-critique"],
        "required_agent_ids": ["agent-synthesis", "agent-critique"],
        "credential_profile": "primary", "allow_vision": False,
    }
    original_start = MissionService.start

    def start_with_two_scoped_directions(host, start_request):
        saved = original_start(host, start_request)
        if saved.reused:
            # Prepare both peer candidates before the later high-usage response.
            # The diagnostic drive advances only elapsed backoff; it cannot
            # dispatch while the synthetic controller is arranging this edge.
            due = [host._control(saved.run_id, alias)["body"].get("retry_at")
                   for alias in request["agent_ids"]]
            deadline = time.monotonic() + 5
            while any(isinstance(at, (int, float)) and time.time() < at for at in due):
                if time.monotonic() >= deadline:
                    pytest.fail("Synthetic saved 503 backoff did not expire")
                time.sleep(.01)
            poll = host.dispatch.poll
            host.dispatch.poll = lambda *_a, **_kw: {
                "active": False, "completed_refs": [], "observed": [], "next_wake": None,
            }
            try:
                host._drive_run(host._run(saved.run_id))
            finally:
                host.dispatch.poll = poll
            for alias in request["agent_ids"]:
                control = host._control(saved.run_id, alias)
                if control["body"]["phase"] == "ready_model":
                    assert host._schedule_model(control)
            assert all(host._control(saved.run_id, alias)["body"]["phase"]
                       == "pending_model" for alias in request["agent_ids"])
        else:
            for alias in request["agent_ids"]:
                assert host._schedule_model(host._control(saved.run_id, alias))
            # Enqueue real capacity records without dispatch. The subsequent
            # user input supersessions must cancel these exact no-attempt
            # reservations, as they do in an ordinary queued mission.
            mission_id = host._run(saved.run_id)["body"]["mission_id"]
            assert len(host.executor._prepare(mission_id)) == 2
            for alias in request["agent_ids"]:
                control = host._control(saved.run_id, alias)
                task = host.store.get("board_proposal", control["body"]["task_id"])
                receipt = host.submit_user_input(LiveUserInputRequest(
                    request_id=f"synthetic-direction-{alias}",
                    run_id=saved.run_id, task_id=task["id"],
                    target_agent_id=control["body"]["actor_id"],
                    expected_task_version=task["version"],
                    kind="direction",
                    text="Keep a short source-attributed checkpoint as you compare.",
                ))
                assert receipt.status == "queued_for_next_boundary"
        return saved

    monkeypatch.setattr(MissionService, "start", start_with_two_scoped_directions)
    state_init, budget_init = StateStore.__init__, AgentBudget.__init__

    def aligned_store(self, *args, **kwargs):
        kwargs.setdefault("clock", lambda: runner.time.time())
        return state_init(self, *args, **kwargs)

    def aligned_budget(self, *args, **kwargs):
        kwargs.setdefault("clock", lambda: runner.time.time())
        return budget_init(self, *args, **kwargs)

    monkeypatch.setattr(StateStore, "__init__", aligned_store)
    monkeypatch.setattr(AgentBudget, "__init__", aligned_budget)
    seen = []

    def first_phase_http(_handler, _class, outgoing, **_kwargs):
        seen.append(outgoing)
        if len(seen) == 1:
            payload = {
                "id": "synthetic-empty-stop", "model": "openai/gpt-oss-120b",
                "choices": [{"message": {"role": "assistant", "content": None,
                                         "tool_calls": []}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5_000,
                          "completion_tokens": 100, "total_tokens": 5_100},
            }
            return response(outgoing, json.dumps(payload).encode())
        if len(seen) == 2:
            return response(outgoing, json.dumps({"error": {
                "type": "server_error", "message": "Synthetic unavailable",
            }}).encode(), status=503)
        pytest.fail("First phase must stop at the captured synthetic 503")

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", first_phase_http)
    first = tmp_path / ".local/search-validation/synthetic-multi-boundary-first"
    phase1 = runner.run_case(
        tmp_path, first, execution_mode="offline_test", start_request=request,
        model_limit=None, token_limit=50_000, retrieval_limit=0,
        deadline_seconds=1800,
    )
    assert phase1["outcome"] == "model_http_error", phase1
    assert len(seen) == 2
    return first, request


def test_synthetic_multi_boundary_cap_resume(tmp_path, monkeypatch):
    first, request = _synthetic_chain(tmp_path, monkeypatch)
    store = StateStore(first / "state", read_only=True)
    assert len(store.records("mission_user_input")) == 2
    assert sum(event["type"] == "mission_prepared_model_replanned"
               for event in store.events(store.records("mission_run")[0]["body"]["mission_id"])) == 2
    ledger = json.loads((first / "budget.json").read_text())
    assert [item["status"] for item in ledger["model_attempts"]] == [200, 503]
    partial = next(item for item in store.records("model_response_receipt")
                   if item["body"]["status"] == "partial")
    assert partial["body"]["finish_reason"] == "stop"
    assert partial["body"]["usage"]["total_tokens"] == ledger["model_attempts"][0]["actual_tokens"]
    rejected = next(item for item in store.records("model_response_receipt")
                    if item["body"].get("http_status") == 503)
    assert rejected["body"]["usage"] == {}
    old_works = [item for item in store.records("executor_work")
                 if item["body"].get("status_basis") == "new_user_input_before_dispatch"]
    assert len(old_works) == 2
    for work in old_works:
        capacity = store.get("capacity_operation", work["id"].replace(
            "executor-work:", "executor-cap:", 1))
        assert capacity["body"]["phase"] == "canceled"
        assert capacity["body"]["attempts"] == []
    lineage = runner._resume_source(
        tmp_path, first, request, "offline_test", model_limit=None,
        token_limit=50_000, retrieval_limit=0, deadline_seconds=1800,
        accounting_only=False, until_complete=False,
    )
    assert lineage["source_boundary"] == "provider_rejection"
    assert lineage["prior_cumulative"]["unknown_model_reservations"] > 0

    later_http = []

    def second_phase_http(_handler, _class, outgoing, **_kwargs):
        later_http.append(outgoing)
        if len(later_http) != 1:
            pytest.fail("Later peers must stop locally before a second HTTP attempt")
        payload = {
            "id": "synthetic-later-empty-stop", "model": "openai/gpt-oss-120b",
            "choices": [{"message": {"role": "assistant", "content": None,
                                     "tool_calls": []}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40_000,
                      "completion_tokens": 1_000, "total_tokens": 41_000},
        }
        return response(outgoing, json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", second_phase_http)
    second = tmp_path / ".local/search-validation/synthetic-multi-boundary-cap"
    result = runner.run_case(
        tmp_path, second, execution_mode="offline_test", start_request=request,
        resume_case=first, model_limit=None, token_limit=50_000,
        token_ceiling_increase=15_000, retrieval_limit=0,
        deadline_seconds=1800,
    )
    assert result["outcome"] == "token_cap", result
    assert len(later_http) == 1
    second_budget = json.loads((second / "cumulative-budget.json").read_text())
    assert [item["status"] for item in second_budget["model_attempts"]] == [200, 503, 200]
    assert second_budget["planned_tokens"] == ledger["planned_tokens"] + 41_000
    second_store = StateStore(second / "state", read_only=True)
    blocked = [item for item in second_store.records("model_dispatch_attempt")
               if item["body"].get("status") == "blocked_before_external_effect"]
    # This minimal controller stops on its first local denial. The separate
    # two-denial contract test covers concurrently pending sibling denials.
    assert len(blocked) == 1
    assert second_store.get(
        "model_response_receipt",
        f"model-response:{blocked[0]['body']['intent_ref']['id']}",
    ) is None
    next_lineage = runner._resume_source(
        tmp_path, second, request, "offline_test", model_limit=None,
        token_limit=65_000, retrieval_limit=0, deadline_seconds=1800,
        accounting_only=False, until_complete=False,
        token_ceiling_increase=5_000,
    )
    assert next_lineage["source_boundary"] == "clean_token_cap_stop"
    assert next_lineage["prior_cumulative"]["unknown_model_reservations"] > 0
    assert next_lineage["prior_cumulative"]["model_http_attempts"] == 3

    for tamper in ("partial_effect", "missing_replan", "transient_work", "cap_order"):
        bad = tmp_path / ".local/search-validation" / f"synthetic-multi-{tamper}"
        shutil.copytree(second, bad, symlinks=True)
        changed = StateStore(bad / "state")
        if tamper == "partial_effect":
            old_partial = next(item for item in changed.records("model_response_receipt")
                               if item["body"]["status"] == "partial")
            changed.transact("synthetic-forged-partial-effect", {}, lambda tx: tx.put(
                "context_tool_result", "synthetic-forged-partial-effect", {
                    "response_ref": ref(old_partial), "name": "read_source_window",
                    "content": "Synthetic effect that the empty response never selected.",
                },
            ))
        elif tamper == "missing_replan":
            with sqlite3.connect(bad / "state/state.sqlite3") as db:
                row = next((row for row in db.execute(
                    "SELECT sequence,body FROM events "
                    "WHERE event_type='mission_prepared_model_replanned'"
                ) if json.loads(row[1]).get("reason")
                    == "new_user_input_before_dispatch"), None)
                assert row is not None
                db.execute("DELETE FROM events WHERE sequence=?", (row[0],))
        elif tamper == "transient_work":
            failure = next(item for item in changed.records("model_response_receipt")
                           if item["body"].get("http_status") == 503)
            work = next(item for item in changed.records("executor_work")
                        if item["body"]["spec"].get("call_id")
                        == failure["body"]["call_ref"]["id"])
            changed.transact("synthetic-forged-503-acceptance", {}, lambda tx: tx.put(
                "executor_work", work["id"],
                {**work["body"], "phase": "completed"},
                expected_version=work["version"],
            ))
        else:
            marker = next(item for item in changed.records("model_dispatch_attempt")
                          if item["body"].get("status") == "blocked_before_external_effect")
            work = next(item for item in changed.records("executor_work")
                        if item["body"].get("superseded_intent_ref")
                        == marker["body"]["intent_ref"])
            cap = changed.get("capacity_operation", work["id"].replace(
                "executor-work:", "executor-cap:", 1))
            segments = json.loads((bad / "observation.json").read_text())[
                "controller_segments"]
            attempts = [dict(item) for item in cap["body"]["attempts"]]
            attempts[0]["at"] = segments[0]["started_at"] + 1
            changed.transact("synthetic-cap-in-prior-phase", {}, lambda tx: tx.put(
                "capacity_operation", cap["id"],
                {**cap["body"], "attempts": attempts},
                expected_version=cap["version"],
            ))
        with pytest.raises(ValueError, match="exact active run"):
            runner._resume_source(
                tmp_path, bad, request, "offline_test", model_limit=None,
                token_limit=65_000, retrieval_limit=0, deadline_seconds=1800,
                accounting_only=False, until_complete=False,
                token_ceiling_increase=5_000,
            )
