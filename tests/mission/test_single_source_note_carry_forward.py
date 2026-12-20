"""A permitted single-source draft reaches a rebuilt Qwen input under pressure."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.models.profiles import QWEN_MODEL
from ora.models.token_estimate import estimate_request_tokens
from ora.state.store import canonical
from tests.mission.test_selected_window_admission import _saved_tool_request
from tests.mission.test_service import service

SOURCE = ("Synthetic trial abstract: three groups were compared at an early visit and "
          "a later visit. The early result is descriptive, while the later contrast "
          "does not establish equivalence. Sampling and follow-up limit inference. " * 11)
NOTE = ("Synthetic source-linked draft: retain the early observation, later contrast, "
        "population, comparator, timepoint, and limitations. " * 4)[:496]


def _prepared(tmp_path, monkeypatch, *, revoke=False, input_refs=None):
    def no_provider(_request, *, timeout):
        pytest.fail("Offline note preparation attempted a provider request")

    host = service(tmp_path, monkeypatch, no_provider)
    run = host.start(LiveStartRequest(
        request_id="single-source-note-carry-forward",
        question="Prepare a reusable source-linked note for this synthetic trial abstract.",
        scope="Use only the supplied retained abstract; no external retrieval.",
        evidence_text=SOURCE, agent_ids=["agent-synthesis"],
        agent_models={"agent-synthesis": {
            "model": QWEN_MODEL, "reasoning_effort": "low",
            "max_completion_tokens": 1000,
        }},
    ))
    control = host._control(run.run_id, "agent-synthesis")
    source_ref = control["body"]["source_refs"][0]
    host._update_control(control, input_budget={
        "basis": "qualification_imposed_limit", "observed_limit_tokens": 6872,
        "target_fraction": 1.0,
    })
    control = host._control(run.run_id, "agent-synthesis")
    assert host._schedule_model(control)
    control = host._control(run.run_id, "agent-synthesis")
    task = host.store.get("board_proposal", control["body"]["task_id"])
    note_ref = host.notes.write(
        "single-source-note", mission_id=control["body"]["mission_id"],
        actor_id=control["body"]["actor_id"], task_ref=ref(task),
        note_id="single-source-note", category="checkpoint", text=NOTE,
        input_refs=[source_ref] if input_refs is None else input_refs,
    )
    response, _ = _saved_tool_request(
        host, control, response_id="synthetic-note-response",
        tool_id="synthetic-note-tool", name="write_note",
        arguments={"note_id": note_ref["id"], "category": "checkpoint", "text": NOTE},
        result={"status": "saved", "note_ref": note_ref},
    )
    host._update_control(control, phase="ready_model", response_ref=response,
                         tool_turn_refs=[response])
    if revoke:
        use = host.store.resolve("source_use.copy", f"{source_ref['id']}:{source_ref['version']}")
        host.store.transact("synthetic-note-revoke", {}, lambda tx: tx.put(
            "source_use", use["id"],
            {**use["body"], "allowed_uses": [], "policy_status": "revoked"},
            expected_version=use["version"],
        ), mission_id=control["body"]["mission_id"])
    host.close()
    return run.run_id, source_ref, note_ref, no_provider


def _resumed(tmp_path, monkeypatch, run_id, no_provider):
    host = service(tmp_path, monkeypatch, no_provider)
    control = host._control(run_id, "agent-synthesis")
    assert host._schedule_model(control)
    control = host._control(run_id, "agent-synthesis")
    call = host.store.get(**control["body"]["call_ref"])
    intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
    raw = host.store.read_blob(intent["body"]["blob"]["sha256"])
    return host, call, intent, raw


def test_single_source_note_reaches_rebuilt_qwen_request(tmp_path, monkeypatch):
    run_id, source_ref, note_ref, no_provider = _prepared(tmp_path, monkeypatch)
    host, call, intent, raw = _resumed(tmp_path, monkeypatch, run_id, no_provider)
    try:
        request = json.loads(raw)
        index = json.loads(request["messages"][-1]["content"])
        card = index["working_note_continuation"]
        assert card["text"] == NOTE
        assert card["source_dependency_refs"] == [source_ref]
        assert card["source_status"] == "permitted"
        assert card["authority"] == "own_draft_not_source_evidence"
        assert index["task"]["objective"] == (
            "Prepare a reusable source-linked note for this synthetic trial abstract."
        )
        assert index["run_scope"]["scope_preview"] == (
            "Use only the supplied retained abstract; no external retrieval."
        )
        assert note_ref in host.store.get(
            "context_inclusion", f"context:{intent['id']}"
        )["body"]["note_text_refs"]
        assert source_ref in intent["body"]["context_source_dependency_refs"]
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        assert request["model"] == QWEN_MODEL
        assert request["reasoning_effort"] == "low"
        assert request["max_completion_tokens"] == 1000
        assert estimate_request_tokens(raw).tokens <= budget["observed_account_limit"]
        assert {item["function"]["name"] for item in request["tools"]} == set(
            call["body"]["exposed_tools"]
        )
        assert {"request_capability", "write_note"} <= set(
            call["body"]["permitted_tools"]
        )
        assert source_ref["id"] in canonical(request["messages"])
    finally:
        host.close()


def test_revoked_single_source_note_text_stays_out_of_rebuilt_request(
    tmp_path, monkeypatch,
):
    run_id, _source_ref, note_ref, no_provider = _prepared(
        tmp_path, monkeypatch, revoke=True,
    )
    host, _call, intent, raw = _resumed(tmp_path, monkeypatch, run_id, no_provider)
    try:
        assert NOTE not in raw.decode()
        inclusion = host.store.get("context_inclusion", f"context:{intent['id']}")
        assert note_ref not in inclusion["body"]["note_text_refs"]
    finally:
        host.close()
