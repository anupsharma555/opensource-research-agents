"""Captured server errors need exact local recovery before offline continuation."""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.request
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from ora.state import StateStore
from tests.benchmarks.test_search_agent_runner import project, response, runner
from tests.mission.test_service import tool


def _stopped_server_error(tmp_path, monkeypatch, *, status=503, token_limit=20_000):
    project(tmp_path, monkeypatch)
    request = {
        "request_id": f"synthetic-captured-server-{status}",
        "question": "Summarize the supplied synthetic observation.",
        "scope": "Use only the supplied note; no external retrieval.",
        "evidence_text": "Synthetic observation with uncertain attribution.",
        "agent_ids": ["agent-synthesis"],
        "credential_profile": "primary",
        "allow_vision": False,
    }

    def server_error(_handler, _class, outgoing, **_kwargs):
        return response(outgoing, json.dumps({"error": {
            "type": "server_error", "message": "Synthetic provider unavailable",
        }}).encode(), status=status)

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", server_error)
    source = tmp_path / f".local/search-validation/synthetic-captured-{status}"
    result = runner.run_case(
        tmp_path, source, execution_mode="offline_test",
        start_request=request, model_limit=None, token_limit=token_limit,
        retrieval_limit=0, deadline_seconds=1800,
    )
    assert result["outcome"] == "model_http_error", result
    assert result["dispatch_drain_status"] == "settled"
    assert result["model_attempts"] == 1
    assert result["private_profile_disabled"] is True
    budget = json.loads((source / "budget.json").read_text())
    terminal = budget["model_attempts"][-1]
    assert terminal["status"] == status and terminal["state"] == "observed"
    assert terminal.get("actual_tokens") is None
    assert budget["planned_tokens"] == terminal["planned_tokens"]
    assert terminal["planned_tokens"] == (
        terminal["estimated_input_tokens"] + terminal["output_reservation"]
    )
    return source, request


def _resume(source: Path, request: dict, tmp_path: Path, *, token_limit=20_000):
    return runner._resume_source(
        tmp_path, source, request, "offline_test", model_limit=None,
        token_limit=token_limit, retrieval_limit=0, deadline_seconds=1800,
        accounting_only=False, until_complete=False,
    )


def _change_head(source: Path, kind: str, record_id: str, change):
    store = StateStore(source / "state")
    prior = store.get(kind, record_id)
    store.transact(
        f"synthetic-503-tamper:{kind}:{record_id}", {},
        lambda tx: tx.put(kind, record_id, change(deepcopy(prior["body"])),
                          expected_version=prior["version"]),
    )


def _helper_inputs(source: Path):
    store = StateStore(source / "state", read_only=True)
    kinds = {
        name: [(record["id"], record["body"]) for record in store.records(name)]
        for name in (
            "model_response_receipt", "model_dispatch_attempt", "model_request_intent",
            "agent_call", "agent_configuration", "executor_work", "capacity_operation",
            "agent_attempt", "mission_task_control", "context_tool_result",
        )
    }
    receipt = store.records("model_response_receipt")[0]
    control_heads = {record["id"]: (record["version"], record["created_at"])
                     for record in store.records("mission_task_control")}
    run = store.records("mission_run")[0]
    db = sqlite3.connect((source / "state/state.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        server_recoveries = [
            (operation_id, json.loads(result), record_id, version,
             json.loads(body), created_at)
            for operation_id, result, record_id, version, body, created_at
            in db.execute(
                "SELECT o.id,o.result,r.id,r.version,r.body,r.created_at "
                "FROM operations o JOIN record_origins ro ON ro.operation_id=o.id "
                "JOIN records r ON r.kind=ro.kind AND r.id=ro.id "
                "AND r.version=ro.version "
                "WHERE o.id LIKE 'mission-provider-server-recovery:%' "
                "AND r.kind='mission_task_control'"
            )
        ]
    finally:
        db.close()
    return dict(
        run_id=run["id"],
        mission_id=run["body"]["mission_id"], credential_profile="primary",
        responses=kinds["model_response_receipt"],
        dispatches=kinds["model_dispatch_attempt"],
        intents=kinds["model_request_intent"], calls=kinds["agent_call"],
        configurations=kinds["agent_configuration"], works=kinds["executor_work"],
        capacities=kinds["capacity_operation"], attempts=kinds["agent_attempt"],
        controls=kinds["mission_task_control"],
        server_recoveries=server_recoveries,
        control_heads=control_heads,
        response_created_at={receipt["id"]: receipt["created_at"]},
        tool_results=kinds["context_tool_result"], terminal=True,
    )


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_reconciled_local_function_server_error_is_eligible_for_fresh_resume(
    tmp_path, monkeypatch, status,
):
    source, request = _stopped_server_error(tmp_path, monkeypatch, status=status)
    state = StateStore(source / "state", read_only=True)
    controls = state.records("mission_task_control")
    assert len(controls) == 1
    control = controls[0]["body"]
    assert control["feedback"]["status"] == "provider_transient_failure"
    assert control["feedback"]["remote_browser_effect"] == "not_selected"
    assert control["work_id"] is None
    assert control["phase"] in {"retry_at", "ready_model"}
    lineage = _resume(source, request, tmp_path)
    assert lineage["source_boundary"] == "provider_rejection"
    assert lineage["last_rejection_status"] == status
    assert lineage["prior_cumulative"]["known_model_tokens"] == 0
    assert lineage["prior_cumulative"]["unknown_model_reservations"] > 0
    assert lineage["next_phase_limits"]["tokens"] == (
        20_000 - lineage["prior_cumulative"]["settled_or_reserved_tokens"]
    )


@pytest.mark.parametrize("tamper", ["unreconciled", "receipt_profile", "capacity_usage",
                                    "tool_result"])
def test_captured_server_error_rejects_missing_or_unsafe_recovery(
    tmp_path, monkeypatch, tamper,
):
    source, request = _stopped_server_error(tmp_path, monkeypatch)
    store = StateStore(source / "state", read_only=True)
    if tamper == "unreconciled":
        control = store.records("mission_task_control")[0]
        _change_head(source, "mission_task_control", control["id"],
                     lambda body: {**body, "feedback": None})
    elif tamper == "receipt_profile":
        receipt = store.records("model_response_receipt")[0]
        _change_head(source, "model_response_receipt", receipt["id"],
                     lambda body: {**body, "credential_profile": "backup"})
    elif tamper == "capacity_usage":
        capacity = store.records("capacity_operation")[0]
        def known_usage(body):
            body["attempts"][-1]["usage_known"] = True
            return body
        _change_head(source, "capacity_operation", capacity["id"], known_usage)
    else:
        receipt = store.records("model_response_receipt")[0]
        store = StateStore(source / "state")
        store.transact(
            "synthetic-503-fake-tool-effect", {},
            lambda tx: tx.put("context_tool_result", "synthetic-503-fake-effect", {
                "response_ref": {"kind": "model_response_receipt",
                                 "id": receipt["id"], "version": 1},
                "name": "read_source_window", "content": "synthetic",
            }),
        )
    with pytest.raises(ValueError, match="recovered rejection"):
        _resume(source, request, tmp_path)


@pytest.mark.parametrize("too_early", [False, True])
def test_saved_backoff_timer_advance_preserves_exact_recovery_boundary(
    tmp_path, monkeypatch, too_early,
):
    source, request = _stopped_server_error(tmp_path, monkeypatch)
    prior = StateStore(source / "state", read_only=True).records("mission_task_control")[0]
    assert prior["body"]["phase"] == "retry_at"
    clock_at = prior["body"]["retry_at"] + (-1 if too_early else 1)
    store = StateStore(source / "state", clock=lambda: clock_at)
    store.transact(
        "synthetic-503-timer-advance", {},
        lambda tx: tx.put("mission_task_control", prior["id"], {
            **prior["body"], "phase": "ready_model", "work_id": None,
            "waiting_reason": None,
        }, expected_version=prior["version"]),
    )
    if too_early:
        with pytest.raises(ValueError, match="recovered rejection"):
            _resume(source, request, tmp_path)
    else:
        lineage = _resume(source, request, tmp_path)
        assert lineage["last_rejection_status"] == 503


def test_server_recovery_rejects_native_or_mismatched_saved_request(
    tmp_path, monkeypatch,
):
    source, _request = _stopped_server_error(tmp_path, monkeypatch)
    item = json.loads((source / "budget.json").read_text())["model_attempts"][-1]
    kwargs = _helper_inputs(source)
    assert runner._captured_server_failure_ok(source / "state", item, **kwargs)
    assert not runner._captured_server_failure_ok(
        source / "state", item, **{**kwargs, "responses": []},
    )
    assert not runner._captured_server_failure_ok(
        source / "state", {**item, "native_browser_search": True}, **kwargs,
    )
    changed = deepcopy(kwargs)
    changed["intents"] = deepcopy(kwargs["intents"])
    changed["intents"][0][1]["request_sha256"] = "0" * 64
    assert not runner._captured_server_failure_ok(source / "state", item, **changed)
    malformed_ref = deepcopy(kwargs)
    malformed_ref["responses"][0][1]["intent_ref"] = {
        "kind": "model_request_intent", "version": 1,
    }
    assert not runner._captured_server_failure_ok(
        source / "state", item, **malformed_ref,
    )
    malformed_feedback = deepcopy(kwargs)
    record = list(malformed_feedback["server_recoveries"][0])
    record[4]["feedback"] = "invalid feedback"
    malformed_feedback["server_recoveries"] = [tuple(record)]
    assert not runner._captured_server_failure_ok(
        source / "state", item, **malformed_feedback,
    )
    undercharged = {**item, "estimated_input_tokens": item["estimated_input_tokens"] - 1,
                    "planned_tokens": item["planned_tokens"] - 1}
    assert not runner._captured_server_failure_ok(
        source / "state", undercharged, **kwargs,
    )
    forged_recovery = deepcopy(kwargs)
    record = list(forged_recovery["server_recoveries"][0])
    record[1]["version"] += 1
    forged_recovery["server_recoveries"] = [tuple(record)]
    assert not runner._captured_server_failure_ok(
        source / "state", item, **forged_recovery,
    )
    earlier_recovery = deepcopy(kwargs)
    record = list(earlier_recovery["server_recoveries"][0])
    record[-1] = "2000-01-01T00:00:00+00:00"
    earlier_recovery["server_recoveries"] = [tuple(record)]
    assert not runner._captured_server_failure_ok(
        source / "state", item, **earlier_recovery,
    )
    hidden_capacity_attempt = deepcopy(kwargs)
    hidden_capacity_attempt["capacities"][0][1]["attempts"].append(
        deepcopy(hidden_capacity_attempt["capacities"][0][1]["attempts"][0])
    )
    assert not runner._captured_server_failure_ok(
        source / "state", item, **hidden_capacity_attempt,
    )


def test_historical_captured_server_error_survives_later_clean_stop(
    tmp_path, monkeypatch,
):
    source, request = _stopped_server_error(tmp_path, monkeypatch, token_limit=50_000)
    sent = []

    def next_http(_handler, _class, outgoing, **_kwargs):
        sent.append(json.loads(outgoing.data))
        time.sleep(.15)
        return response(outgoing, json.dumps(tool(
            "discover_capabilities", {}, 2,
        ).payload).encode())

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", next_http)
    actual_time = time.time
    output = tmp_path / ".local/search-validation/synthetic-after-503"
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: actual_time() + 120)
        clock.setattr(runner, "time", SimpleNamespace(
            time=lambda: actual_time() + (2120 if sent else 120),
            sleep=time.sleep,
        ))
        result = runner.run_case(
            tmp_path, output, execution_mode="offline_test",
            start_request=request, model_limit=None, token_limit=50_000,
            retrieval_limit=0, deadline_seconds=1800,
            resume_case=source,
        )
    assert result["outcome"] == "observation_window_ended", result
    assert len(sent) == 1
    lineage = _resume(output, request, tmp_path, token_limit=50_000)
    assert lineage["source_boundary"] == "clean_observation_stop"
    assert lineage["prior_cumulative"]["unknown_model_reservations"] > 0
    assert lineage["prior_cumulative"]["known_model_tokens"] > 0


def test_historical_server_error_and_daily_wait_both_validate_at_clean_stop(
    tmp_path, monkeypatch,
):
    source, request = _stopped_server_error(tmp_path, monkeypatch, token_limit=100_000)
    sent = []

    def daily_wait(_handler, _class, outgoing, **_kwargs):
        sent.append(json.loads(outgoing.data))
        time.sleep(.15)
        rejected = response(outgoing, json.dumps({"error": {
            "type": "tokens", "code": "rate_limit_exceeded",
            "message": "Synthetic tokens per day (TPD): Limit 200,000, Used 199,800, Requested 7,000",
        }}).encode(), status=429)
        rejected.headers["retry-after"] = "120"
        return rejected

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", daily_wait)
    actual_time = time.time
    output = tmp_path / ".local/search-validation/synthetic-503-then-429"
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: actual_time() + 120)
        clock.setattr(runner, "time", SimpleNamespace(
            time=lambda: actual_time() + (2120 if sent else 120),
            sleep=time.sleep,
        ))
        result = runner.run_case(
            tmp_path, output, execution_mode="offline_test",
            start_request=request, model_limit=None, token_limit=100_000,
            retrieval_limit=0, deadline_seconds=1800,
            resume_case=source,
        )
    assert result["outcome"] == "observation_window_ended", result
    assert len(sent) == 1
    statuses = [item["status"] for item in json.loads(
        (output / "cumulative-budget.json").read_text()
    )["model_attempts"]]
    assert statuses == [503, 429]
    lineage = _resume(output, request, tmp_path, token_limit=100_000)
    assert lineage["source_boundary"] == "clean_observation_stop"
    assert lineage["prior_cumulative"]["unknown_model_reservations"] > 0
