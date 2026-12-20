"""A captured nested tool shape error leads to a fresh, bounded correction."""

from __future__ import annotations

import json

import pytest

from ora.coordination.board import ref
from tests.mission.test_wrong_type_tool_recovery import _captured_failure

MESSAGE = (
    "tool call validation failed: tool call validation failed: parameters for "
    "tool publish_result did not match schema: errors: "
    "[`/scope_completion`: missing properties: 'decisions', "
    "`/scope_completion`: additionalProperties 'status' not allowed]"
)
ERROR = {"type": "invalid_request_error", "code": "tool_use_failed",
         "message": MESSAGE}
DRAFT = json.dumps({"name": "publish_result", "arguments": {
    "scope_completion": {"reason": "Synthetic pending check", "status": "pending"},
}})


def test_captured_scope_shape_gets_fresh_feedback_without_tool_effect(
    tmp_path, monkeypatch,
) -> None:
    host, run, control, work, capacity, receipt = _captured_failure(
        tmp_path, monkeypatch, error=ERROR, generated=DRAFT,
    )
    try:
        assert receipt["body"]["usage"] == {}
        assert receipt["body"]["failed_generation_status"] == "returned"
        assert host.capacity.get(host.executor._capacity_id(
            host.executor._spec_from(work),
        ))["attempts"][-1]["usage_known"] is False
        assert host._repair_tool_rejection(control, work, capacity)
        revised = host._control(run.run_id, "agent-synthesis")
        feedback = revised["body"]["feedback"]
        assert revised["body"]["phase"] == "ready_model"
        assert feedback["previous_response_ref"] == ref(receipt)
        assert feedback["status"] == "provider_rejected_scope_completion_shape"
        assert "decisions: []" in feedback["next_action"]
        assert "omit status" in feedback["next_action"]
        assert "Synthetic pending check" not in json.dumps(feedback)
        assert host.store.records("report") == []
        assert host.store.records("context_tool_result") == []
        assert host._schedule_model(revised)
        successor = host._control(run.run_id, "agent-synthesis")
        assert successor["body"]["call_ref"] != control["body"]["call_ref"]
        next_call = host.store.get(**successor["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{next_call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        assert "provider_rejected_scope_completion_shape" in json.dumps(packet)
        assert "Synthetic pending check" not in json.dumps(packet)
    finally:
        host.close()


@pytest.mark.parametrize("message", [
    MESSAGE.replace("publish_result", "unregistered_tool"),
    MESSAGE.replace("additionalProperties 'status' not allowed", "extra error"),
])
def test_unmatched_scope_shape_does_not_repair(tmp_path, monkeypatch, message) -> None:
    host, run, control, work, capacity, _ = _captured_failure(
        tmp_path, monkeypatch, error={**ERROR, "message": message}, generated=DRAFT,
    )
    try:
        assert not host._repair_tool_rejection(control, work, capacity)
        assert host._control(run.run_id, "agent-synthesis")["body"]["phase"] == (
            "pending_model"
        )
        assert host.store.records("report") == []
    finally:
        host.close()
