"""A source-heavy archived rejection keeps a scoped, fresh correction route."""

from __future__ import annotations

import json

import pytest

from ora.coordination.board import ref
from ora.models.token_estimate import estimate_request_tokens
from tests.mission.test_selected_window_admission import _saved_tool_request
from tests.mission.test_service import service
from tests.mission.test_source_rich_preparation import _prepared, _three_source_host


@pytest.mark.parametrize("foreign", [False, True])
def test_stale_action_feedback_survives_source_heavy_restart_without_foreign_ref(
    tmp_path, monkeypatch, foreign,
):
    """Injected saved tool result tests packing, not natural model correction."""
    host, run, sources, _texts = _three_source_host(tmp_path, monkeypatch, limit=6800)
    proposal_id = ("foreign-alternative" if foreign else
                   "owned-alternative-xxxxxxxxxxxxxxxx")
    try:
        sage = host._control(run.run_id, "agent-synthesis")
        owner = (host._control(run.run_id, "agent-critique") if foreign else sage)
        mission_id = sage["body"]["mission_id"]
        actor_id = owner["body"]["actor_id"]
        created = host.board.propose(
            f"create-{proposal_id}", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id,
            objective="Inspect an alternative synthetic comparison",
            expected_artifact="Short appraisal", next_action="Check the source",
            prerequisite_refs=[ref(owner)],
        )
        assert created["status"] == "accepted"
        revised = host.board.revise(
            f"revise-{proposal_id}-v2", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id,
            expected_version=1, reason="Advance the alternative",
        )
        assert revised["proposal_ref"]["version"] == 2
        prepared, _call, _intent, _packet, _budget = _prepared(
            host, run.run_id, "agent-synthesis",
        )
        response, _result = _saved_tool_request(
            host, prepared, response_id=f"synthetic-{proposal_id}-rejection",
            tool_id=f"synthetic-{proposal_id}-tool", name="revise_work",
            arguments={"proposal_id": proposal_id, "proposal_version": 1,
                       "reason": "Check the old version"},
            result={"status": "rejected", "code": "stale_proposal_version",
                    "field": "proposal_version", "effect": "none",
                    "external_action": "none",
                    "current_proposal_ref": revised["proposal_ref"],
                    "next_action": "Review the current proposal status and version"},
        )
        host._update_control(prepared, phase="ready_model", response_ref=response,
                             tool_turn_refs=[response])
        newer = host.board.revise(
            f"revise-{proposal_id}-v3", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id,
            expected_version=2, reason="Advance after the saved rejection",
        )
        assert newer["proposal_ref"]["version"] == 3
    finally:
        host.close()

    def no_provider(*_args, **_kwargs):
        raise AssertionError("This test inspects preparation without a provider call")

    reopened = service(tmp_path, monkeypatch, no_provider)
    try:
        current = reopened._control(run.run_id, "agent-synthesis")
        assert reopened._schedule_model(current)
        current = reopened._control(run.run_id, "agent-synthesis")
        call = reopened.store.get(**current["body"]["call_ref"])
        intent = reopened.store.get(
            "model_request_intent", f"model-intent:{call['id']}:{call['version']}",
        )
        request = reopened.store.read_blob(intent["body"]["blob"]["sha256"])
        packet = json.loads(request)
        index = json.loads(packet["messages"][-1]["content"])
        budget = reopened.store.get("mission_call_budget", call["id"])["body"]
        assert budget["source_turn_mode"] == "source_free_recovery"
        assert response in budget["compacted_tool_turn_refs"]
        assert not any(message["role"] == "tool" for message in packet["messages"])
        assert estimate_request_tokens(request).tokens <= 6800
        assert all(pointer["id"] in request.decode() for pointer in sources)
        if foreign:
            assert proposal_id not in request.decode()
            assert index.get("current_tool_feedback") is None
        else:
            feedback = index.get("current_tool_feedback")
            if feedback is not None:
                assert feedback["current_proposal_ref"] == newer["proposal_ref"]
                assert "board_read" in feedback["next_action"]
            else:
                next_action = index["task"]["next_action"]
                assert proposal_id in next_action
                assert "v3" in next_action
                assert "board_read" in next_action
            assert "request_capability" in call["body"]["exposed_tools"]
            assert "board_read" in call["body"]["permitted_tools"]
        assert not reopened.store.records("model_dispatch_attempt")
    finally:
        reopened.close()


def test_already_attached_tool_correction_survives_source_heavy_restart(
    tmp_path, monkeypatch,
):
    host, run, sources, _texts = _three_source_host(tmp_path, monkeypatch, limit=8000)
    try:
        control = host._control(run.run_id, "agent-synthesis")
        host._update_control(control, requested_capabilities=["peer_request"])
        prepared, _call, _intent, _packet, _budget = _prepared(
            host, run.run_id, "agent-synthesis",
        )
        response, _result = _saved_tool_request(
            host, prepared, response_id="synthetic-attached-selection",
            tool_id="synthetic-attached-tool", name="request_capability",
            arguments={"tool_id": "peer_request"},
            result={"status": "selected_for_next_turn", "tool_id": "peer_request",
                    "already_attached": True,
                    "next_action": "Call the already attached function directly."},
        )
        host._update_control(prepared, phase="ready_model", response_ref=response,
                             tool_turn_refs=[response])
    finally:
        host.close()

    def no_provider(*_args, **_kwargs):
        raise AssertionError("This test inspects preparation without a provider call")

    reopened = service(tmp_path, monkeypatch, no_provider)
    try:
        current = reopened._control(run.run_id, "agent-synthesis")
        assert reopened._schedule_model(current)
        current = reopened._control(run.run_id, "agent-synthesis")
        call = reopened.store.get(**current["body"]["call_ref"])
        intent = reopened.store.get(
            "model_request_intent", f"model-intent:{call['id']}:{call['version']}",
        )
        request = reopened.store.read_blob(intent["body"]["blob"]["sha256"])
        packet = json.loads(request)
        index = json.loads(packet["messages"][-1]["content"])
        budget = reopened.store.get("mission_call_budget", call["id"])["body"]
        assert response in budget["compacted_tool_turn_refs"]
        assert not any(message["role"] == "tool" for message in packet["messages"])
        assert "peer_request" in call["body"]["exposed_tools"]
        feedback = index.get("current_tool_feedback")
        correction = (feedback["next_action"] if feedback is not None
                      else index["task"]["next_action"])
        assert "Call attached peer_request directly" in correction
        assert "do not request_capability again" in correction
        assert estimate_request_tokens(request).tokens <= 8000
        assert all(pointer["id"] in request.decode() for pointer in sources)
        assert reopened.context._recent_attached_selection_feedback(
            response, {**call, "body": {**call["body"], "exposed_tools": []}},
            mission_id=current["body"]["mission_id"],
            actor_id=current["body"]["actor_id"], task_id=current["body"]["task_id"],
        ) is None
        assert not reopened.store.records("model_dispatch_attempt")
    finally:
        reopened.close()
