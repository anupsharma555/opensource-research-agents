"""A source reader given an owned note ID points to the note reader safely."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.coordination.executor import WorkSpec
from ora.models.profiles import QWEN_MODEL
from ora.models.token_estimate import estimate_request_tokens
from ora.state.store import canonical
from tests.mission.test_selected_window_admission import _saved_tool_request
from tests.mission.test_service import service

SOURCE = ("Synthetic retained abstract: early response differed, while the later "
          "scores did not differ statistically. That finding does not establish "
          "equivalence. Scope and timing limit inference. " * 51)
NOTE_TEXT = "Synthetic private note: compare timing and limits against the retained abstract."


def _host(tmp_path, monkeypatch):
    def no_provider(_request, *, timeout):
        pytest.fail("Offline wrong-reader test attempted a provider request")

    host = service(tmp_path, monkeypatch, no_provider)
    run = host.start(LiveStartRequest(
        request_id="synthetic-wrong-note-reader",
        question="Prepare a source-linked note, then answer a concise decision question.",
        scope="Use only the retained synthetic abstract.",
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
        "synthetic-wrong-reader-note", mission_id=control["body"]["mission_id"],
        actor_id=control["body"]["actor_id"], task_ref=ref(task),
        note_id="synthetic-working-note", category="checkpoint",
        text=NOTE_TEXT, input_refs=[source_ref],
    )
    host._update_control(control, phase="ready_model",
                         requested_capabilities=["read_source_window"])
    control = host._control(run.run_id, "agent-synthesis")
    assert host._schedule_model(control)
    return host, run.run_id, source_ref, note_ref, no_provider


def _wrong_read(host, run_id, note_id, version):
    control = host._control(run_id, "agent-synthesis")
    call = host.store.get(**control["body"]["call_ref"])
    requested = {"id": "synthetic-wrong-note-read", "name": "read_source_window",
                 "arguments": {"source_id": note_id, "source_version": version,
                               "block_offset": 0, "char_offset": 0,
                               "char_limit": 1000, "selection_mode": "replace"}}
    host._update_control(control, phase="pending_tool", tool_call=requested)
    control = host._control(run_id, "agent-synthesis")
    work_id = host._tool_id(control, requested["id"])
    host._update_control(control, work_id=work_id)
    control = host._control(run_id, "agent-synthesis")
    spec = WorkSpec(
        work_id=work_id, mission_id=control["body"]["mission_id"],
        run_id=run_id, proposal_ref=control["body"]["proposal_ref"],
        actor_id=control["body"]["actor_id"],
        configuration_ref=ref(host.store.get(
            "agent_configuration", call["body"]["configuration_id"], 1,
        )), input_refs=(), handler_id="mission-tool", handler_version="1",
        kind="tool", lane="compute", call_id=call["id"],
        call_version=call["version"],
    )
    return host._tool_work(spec).payload["result"]


def _saved_wrong_result(host, run_id, note_ref):
    control = host._control(run_id, "agent-synthesis")
    response, result_ref = _saved_tool_request(
        host, control, response_id="synthetic-wrong-note-response",
        tool_id="synthetic-wrong-note-tool", name="read_source_window",
        arguments={"source_id": note_ref["id"], "source_version": note_ref["version"],
                   "block_offset": 0, "char_offset": 0,
                   "char_limit": 1000, "selection_mode": "replace"},
        result={"status": "rejected", "field": "source_id/source_version",
                "external_action": "none",
                "reason": "not an inspected current task input"},
    )
    host._update_control(control, phase="ready_model", response_ref=response,
                         tool_turn_refs=[response])
    return response, result_ref


def test_owned_note_wrong_source_reader_gives_typed_route_without_text(
    tmp_path, monkeypatch,
):
    host, run_id, _source, note_ref, _ = _host(tmp_path, monkeypatch)
    try:
        result = _wrong_read(host, run_id, note_ref["id"], note_ref["version"])
        assert result["status"] == "rejected"
        assert result["external_action"] == "none"
        assert result["note_reader_request"] == {
            "tool": "read_note", "arguments": {"note_id": note_ref["id"]},
        }
        assert "request_capability(tool_id=read_note)" in result["next_action"]
        assert NOTE_TEXT not in canonical(result)
    finally:
        host.close()


@pytest.mark.parametrize("boundary", ["revoked", "stale", "foreign"])
def test_wrong_source_reader_withholds_note_route_outside_current_access(
    tmp_path, monkeypatch, boundary,
):
    host, run_id, source_ref, note_ref, _ = _host(tmp_path, monkeypatch)
    try:
        if boundary == "revoked":
            use = host.store.resolve("source_use.copy", f"{source_ref['id']}:1")
            host.store.transact("synthetic-note-revoke", {}, lambda tx: tx.put(
                "source_use", use["id"],
                {**use["body"], "allowed_uses": [], "policy_status": "revoked"},
                expected_version=use["version"],
            ))
        elif boundary == "foreign":
            current = host.store.get(**note_ref)
            foreign = host.store.transact("synthetic-note-foreign", {}, lambda tx: ref(tx.put(
                "working_note", "synthetic-foreign-note",
                {**current["body"], "actor_id": "other-actor"},
            )))
            note_ref = foreign
        else:
            control = host._control(run_id, "agent-synthesis")
            task = host.store.get("board_proposal", control["body"]["task_id"])
            host.notes.write(
                "synthetic-note-revision", mission_id=control["body"]["mission_id"],
                actor_id=control["body"]["actor_id"], task_ref=ref(task),
                note_id=note_ref["id"], category="checkpoint",
                text="New synthetic revision.", input_refs=[source_ref],
                expected_version=1,
            )
        result = _wrong_read(host, run_id, note_ref["id"], 1)
        assert result["status"] == "rejected"
        assert "note_reader_request" not in result
        assert "read_note" not in canonical(result)
        assert NOTE_TEXT not in canonical(result)
    finally:
        host.close()


def test_archived_wrong_note_result_cue_reaches_tight_qwen_packet(
    tmp_path, monkeypatch,
):
    host, run_id, source_ref, note_ref, no_provider = _host(tmp_path, monkeypatch)
    try:
        response, result_ref = _saved_wrong_result(host, run_id, note_ref)
        host.close()
        resumed = service(tmp_path, monkeypatch, no_provider)
        try:
            control = resumed._control(run_id, "agent-synthesis")
            assert resumed._schedule_model(control)
            control = resumed._control(run_id, "agent-synthesis")
            call = resumed.store.get(**control["body"]["call_ref"])
            intent = resumed.store.get("model_request_intent", f"model-intent:{call['id']}:1")
            request = resumed.store.read_blob(intent["body"]["blob"]["sha256"])
            packet = json.loads(request)
            index = json.loads(packet["messages"][-1]["content"])
            cue = index["current_tool_feedback"]
            assert cue["result_ref"] == result_ref
            assert cue["note_ref"] == note_ref
            assert cue["note_reader"] == {"tool": "read_note", "note_id": note_ref["id"]}
            assert cue["setup"] == "request_capability(tool_id=read_note)"
            assert NOTE_TEXT not in canonical(cue)
            assert source_ref["id"] in request.decode()
            budget = resumed.store.get("mission_call_budget", call["id"])["body"]
            assert budget["source_turn_mode"] == "source_free_recovery"
            assert budget["compacted_tool_turn_refs"] == [response]
            assert not any(message["role"] == "tool" for message in packet["messages"])
            assert "read_note" in call["body"]["permitted_tools"]
            assert "read_note" not in call["body"]["exposed_tools"]
            assert estimate_request_tokens(request).tokens <= budget["observed_account_limit"]
            assert packet["model"] == QWEN_MODEL
            assert packet["max_completion_tokens"] == 1000
        finally:
            resumed.close()
    finally:
        host.close()


@pytest.mark.parametrize("boundary", ["revoked", "stale", "foreign"])
def test_archived_wrong_note_cue_rechecks_current_access(
    tmp_path, monkeypatch, boundary,
):
    host, run_id, source_ref, note_ref, no_provider = _host(tmp_path, monkeypatch)
    try:
        requested = note_ref
        if boundary == "revoked":
            use = host.store.resolve("source_use.copy", f"{source_ref['id']}:1")
            host.store.transact("synthetic-archived-note-revoke", {}, lambda tx: tx.put(
                "source_use", use["id"],
                {**use["body"], "allowed_uses": [], "policy_status": "revoked"},
                expected_version=use["version"],
            ))
        elif boundary == "stale":
            control = host._control(run_id, "agent-synthesis")
            task = host.store.get("board_proposal", control["body"]["task_id"])
            host.notes.write(
                "synthetic-archived-note-revision",
                mission_id=control["body"]["mission_id"],
                actor_id=control["body"]["actor_id"], task_ref=ref(task),
                note_id=note_ref["id"], category="checkpoint",
                text="A newer synthetic draft.", input_refs=[source_ref],
                expected_version=1,
            )
        else:
            current = host.store.get(**note_ref)
            requested = host.store.transact(
                "synthetic-archived-foreign-note", {},
                lambda tx: ref(tx.put("working_note", "synthetic-foreign-note", {
                    **current["body"], "actor_id": "other-actor",
                })),
            )
        _saved_wrong_result(host, run_id, requested)
        host.close()
        resumed = service(tmp_path, monkeypatch, no_provider)
        try:
            control = resumed._control(run_id, "agent-synthesis")
            assert resumed._schedule_model(control)
            control = resumed._control(run_id, "agent-synthesis")
            call = resumed.store.get(**control["body"]["call_ref"])
            intent = resumed.store.get("model_request_intent", f"model-intent:{call['id']}:1")
            packet = json.loads(resumed.store.read_blob(intent["body"]["blob"]["sha256"]))
            index = json.loads(packet["messages"][-1]["content"])
            assert "current_tool_feedback" not in index
            assert "note_reader" not in canonical(index)
        finally:
            resumed.close()
    finally:
        host.close()
