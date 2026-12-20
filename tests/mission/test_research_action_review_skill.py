"""Optional action-review guidance changes selected requests, not host effects."""

from __future__ import annotations

import copy
import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.state import StateError
from tests.mission.test_service import answer, drain, service, tool


def test_action_review_activates_handles_error_and_releases_in_exact_requests(
    tmp_path, monkeypatch,
) -> None:
    requests = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        requests.append(packet)
        step = len(requests)
        instructions = packet["messages"][0]["content"]
        names = {item["function"]["name"] for item in packet["tools"]}
        assert "request_capability" in names
        if step == 1:
            assert '"research-action-review"' in instructions
            assert "# Research action review" not in instructions
            return tool("activate_skill", {"skill_id": "research-action-review"}, step)
        if step == 2:
            assert "# Research action review" in instructions
            assert "choose one useful action" in instructions
            return tool("request_capability", {"tool_id": "synthetic-unknown-tool"}, step)
        if step == 3:
            assert "# Research action review" in instructions
            result = json.loads(next(message for message in reversed(packet["messages"])
                                     if message["role"] == "tool")["content"])
            assert result["status"] == "rejected"
            return tool("release_skill", {"skill_id": "research-action-review"}, step)
        assert step == 4
        assert "# Research action review" not in instructions
        return answer("A limited synthetic answer after checking the tool feedback.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="action-review-selection", question="Review a synthetic source gap",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id, limit=16)
        assert len(requests) == 4
        assert host.state(run.run_id).snapshot.mission.status == "completed"
        calls = sorted(host.store.records("agent_call"), key=lambda item: item["created_at"])
        assert len(calls) == 4
        for call, packet in zip(calls, requests, strict=True):
            intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
            assert json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"])) == packet
        assert not host._control(run.run_id, "agent-synthesis")["body"]["active_skill_ids"]
    finally:
        host.close()


def test_older_pin_does_not_gain_action_review_on_resume(tmp_path, monkeypatch) -> None:
    host = service(tmp_path, monkeypatch, lambda request, *, timeout: answer("Unused", 1))
    try:
        run = host.start(LiveStartRequest(
            request_id="old-action-review-pin", question="Synthetic question",
            agent_ids=["agent-synthesis"],
        ))
        saved = host._run(run.run_id)
        old_body = copy.deepcopy(saved["body"])
        old_body["skill_catalog"]["evidence_preparation_synthesis"].pop(
            "research-action-review"
        )
        host._save("mission_run", saved["id"], old_body,
                   mission_id=old_body["mission_id"], operation_id="older-action-pin")
        control = host._control(run.run_id, "agent-synthesis")
        config = host._configuration(control)
        assert '"research-action-review"' not in config["body"]["instructions"]
        assert "# Research action review" not in config["body"]["instructions"]
        changed = {**control, "body": {
            **control["body"], "active_skill_ids": ["research-action-review"],
        }}
        with pytest.raises(StateError, match="not pinned"):
            host._configuration(changed)
    finally:
        host.close()
