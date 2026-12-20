"""A rejected context-page read tells the peer how to retry without granting data."""

from __future__ import annotations

import json

from ora.contracts.models import LiveStartRequest
from tests.mission.test_service import answer, drain, service, tool


def _index(packet: dict) -> dict:
    return next(
        value for message in packet["messages"]
        if message["role"] == "user"
        for value in [json.loads(message["content"])]
        if isinstance(value, dict) and value.get("schema") == "ora.working_context.v4"
    )


def _last_tool(packet: dict) -> dict:
    return json.loads(next(
        message["content"] for message in reversed(packet["messages"])
        if message["role"] == "tool" and message.get("name") == "read_context_page"
    ))


def test_report_id_in_page_inclusion_gives_safe_retry_and_next_input(tmp_path, monkeypatch):
    packets = []
    wrong_id = "report-synthetic-looking-id"

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            assert "read_context_page" in {
                item["function"]["name"] for item in packet["tools"]
            }
            return tool("read_context_page", {
                "inclusion_id": wrong_id, "cursor": 0, "limit": 1,
            }, step)
        if step == 2:
            result = _last_tool(packet)
            assert result["status"] == "rejected"
            assert result["external_action"] == "none"
            assert result["effect"] == "none"
            assert "Use next_request" in result["next_action"]
            assert "older_records.inclusion_id" in result["reason"]
            assert "not a report ID" in result["reason"]
            assert "read_context_record" in result["reason"]
            assert "request_capability(tool_id=read_context_record)" in result[
                "reason"
            ]
            assert wrong_id not in json.dumps(result)
            assert result["next_request"]["tool"] == "read_context_page"
            assert result["next_request"]["inclusion_id"].startswith(
                "context:model-intent:"
            )
            assert result["next_request"]["inclusion_id"] != wrong_id
            assert result["next_request"]["cursor"] == 0
            assert result["next_request"]["limit"] == 1
            return tool("read_context_page", {
                key: value for key, value in result["next_request"].items()
                if key != "tool"
            }, step)
        assert step == 3
        page = _last_tool(packet)
        assert page["schema"] == "ora.context_omission_page.v2"
        assert page["inclusion_ref"]["id"] == _last_tool(packets[1])[
            "next_request"
        ]["inclusion_id"]
        return answer("Synthetic context listing completed.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="wrong-context-page-inclusion",
            question="Review this synthetic saved context.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id)
        assert len(packets) == 3
        assert host.state(run.run_id).snapshot.mission.status == "completed"
    finally:
        host.close()


def test_foreign_inclusion_error_does_not_expose_its_id(tmp_path, monkeypatch):
    stage = "first"
    foreign_id = None
    child_packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        if stage == "first":
            return answer("First synthetic run completed.", 1)
        child_packets.append(packet)
        if len(child_packets) == 1:
            assert foreign_id is not None
            return tool("read_context_page", {
                "inclusion_id": foreign_id, "cursor": 0, "limit": 1,
            }, 2)
        assert len(child_packets) == 2
        result = _last_tool(packet)
        assert result["status"] == "rejected"
        assert result["external_action"] == "none"
        assert result["effect"] == "none"
        assert foreign_id not in json.dumps(result)
        assert "older_records.inclusion_id" in result["reason"]
        assert result["next_request"]["inclusion_id"].startswith(
            "context:model-intent:"
        )
        assert result["next_request"]["inclusion_id"] != foreign_id
        return answer("Foreign context was not inspected.", 3)

    host = service(tmp_path, monkeypatch, transport)
    try:
        first = host.start(LiveStartRequest(
            request_id="foreign-context-first",
            question="Complete a first synthetic task.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, first.run_id)
        first_call = host.store.get(**host._control(
            first.run_id, "agent-synthesis",
        )["body"]["call_ref"])
        foreign_id = f"context:model-intent:{first_call['id']}:{first_call['version']}"
        assert host.store.get("context_inclusion", foreign_id) is not None
        stage = "second"
        second = host.start(LiveStartRequest(
            request_id="foreign-context-second",
            question="Complete a separate synthetic task.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, second.run_id)
        assert len(child_packets) == 2
        assert host.state(second.run_id).snapshot.mission.status == "completed"
    finally:
        host.close()
