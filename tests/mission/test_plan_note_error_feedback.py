"""Stale plan and note edits get actor-scoped refresh routes in the next input."""

from __future__ import annotations

import json

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from tests.mission.test_planning_integration import _plan
from tests.mission.test_service import answer, drain, service, tool


def _last_tool(packet: dict) -> tuple[str, dict]:
    message = next(item for item in reversed(packet["messages"])
                   if item["role"] == "tool")
    return message["name"], json.loads(message["content"])


def _attached(packet: dict) -> set[str]:
    return {item["function"]["name"] for item in packet["tools"]}


def test_stale_plan_version_reads_current_then_revises_once(tmp_path, monkeypatch):
    packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "modify_plan"}, step)
        if step == 2:
            assert "modify_plan" in _attached(packet)
            return tool("modify_plan", {
                "expected_version": 1,
                "revision_reason": "Attempted stale synthetic edit",
                "changes": {"goal": "Stale goal"},
            }, step)
        if step == 3:
            name, result = _last_tool(packet)
            assert name == "modify_plan" and result["status"] == "rejected"
            assert result["field"] == "expected_version"
            assert result["effect"] == "unknown"
            assert "read_plan" in result["next_action"]
            assert "request_capability(tool_id=read_plan)" in result["next_action"]
            return (tool("read_plan", {}, step) if "read_plan" in _attached(packet) else
                    tool("request_capability", {"tool_id": "read_plan"}, step))
        if step == 4 and _last_tool(packet)[0] == "request_capability":
            return tool("read_plan", {}, step)
        name, result = _last_tool(packet)
        if name == "read_plan":
            assert result["status"] == "available"
            assert result["plan_ref"]["version"] == 2
            return tool("modify_plan", {
                "expected_version": result["plan_ref"]["version"],
                "revision_reason": "Use exact current synthetic revision",
                "changes": {"goal": "Current goal"},
            }, step)
        assert name == "modify_plan" and result["status"] == "saved"
        assert result["plan_ref"]["version"] == 3
        return answer("The current synthetic plan was revised once.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="stale-plan-feedback",
            question="Revise a synthetic plan using its current version.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        scope = {
            "mission_id": control["body"]["mission_id"],
            "actor_id": control["body"]["actor_id"],
            "task_ref": control["body"]["proposal_ref"],
            "run_ref": ref(host._run(run.run_id)),
            "control_ref": ref(control),
        }
        host.plans.create("seed-plan-v1", **scope, plan=_plan(), expected_version=0)
        host.plans.modify("seed-plan-v2", **scope, expected_version=1,
                          revision_reason="Seed a second version",
                          changes={"goal": "Seeded current goal"})
        drain(host, run.run_id)
        assert host.plans.read(**{k: scope[k] for k in (
            "mission_id", "actor_id", "run_ref", "control_ref")},
            task_id=control["body"]["task_id"])["plan_ref"]["version"] == 3
        assert host.state(run.run_id).snapshot.mission.status == "completed"
    finally:
        host.close()


def test_stale_note_version_reads_own_note_then_writes_once(tmp_path, monkeypatch):
    packets = []
    note_id = "current-synthetic-note"

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "write_note"}, step)
        if step == 2:
            return tool("write_note", {
                "note_id": note_id, "category": "hypothesis",
                "text": "A stale attempted revision.", "expected_version": 0,
            }, step)
        if step == 3:
            name, result = _last_tool(packet)
            assert name == "write_note" and result["status"] == "rejected"
            assert result["field"] == "expected_version"
            assert result["effect"] == "unknown"
            assert "request_capability(tool_id=read_note)" in result["next_action"]
            return (tool("read_note", {"note_id": note_id}, step)
                    if "read_note" in _attached(packet) else
                    tool("request_capability", {"tool_id": "read_note"}, step))
        if step == 4 and _last_tool(packet)[0] == "request_capability":
            return tool("read_note", {"note_id": note_id}, step)
        name, result = _last_tool(packet)
        if name == "read_note":
            assert result["status"] == "found"
            assert result["note"]["version"] == 1
            return tool("write_note", {
                "note_id": note_id, "category": "contradiction",
                "text": "A current exact revision.",
                "expected_version": result["note"]["version"],
            }, step)
        assert name == "write_note" and result["status"] == "saved"
        assert result["note_ref"]["version"] == 2
        return answer("The current synthetic note was revised once.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="stale-note-feedback",
            question="Revise a synthetic note using its current version.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        scope = {
            "mission_id": control["body"]["mission_id"],
            "actor_id": control["body"]["actor_id"],
            "task_ref": control["body"]["proposal_ref"],
        }
        host.notes.write("seed-note", **scope, note_id=note_id, category="hypothesis",
                         text="The current first note.", expected_version=0)
        drain(host, run.run_id)
        assert host.store.get("working_note", note_id)["version"] == 2
        assert host.state(run.run_id).snapshot.mission.status == "completed"
    finally:
        host.close()


def test_foreign_note_id_gets_own_task_search_without_disclosure(tmp_path, monkeypatch):
    stage = "first"
    foreign_id = "private-synthetic-note"
    second_packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        if stage == "first":
            return answer("First synthetic task completed.", 1)
        second_packets.append(packet)
        step = len(second_packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "write_note"}, step)
        if step == 2:
            return tool("write_note", {
                "note_id": foreign_id, "category": "note",
                "text": "Attempt to overwrite a separate task note.",
                "expected_version": 0,
            }, step)
        if step == 3:
            name, result = _last_tool(packet)
            assert name == "write_note" and result["status"] == "rejected"
            assert result["field"] == "note_id"
            assert result["reason"] == "Working note is unavailable in this peer task"
            assert result["effect"] == "unknown"
            assert foreign_id not in json.dumps(result)
            assert "request_capability(tool_id=search_notes)" in result["next_action"]
            return (tool("search_notes", {"query": ""}, step)
                    if "search_notes" in _attached(packet) else
                    tool("request_capability", {"tool_id": "search_notes"}, step))
        if step == 4 and _last_tool(packet)[0] == "request_capability":
            return tool("search_notes", {"query": ""}, step)
        name, result = _last_tool(packet)
        if name == "search_notes":
            assert result["notes"] == []
            return (tool("read_note", {"note_id": foreign_id}, step)
                    if "read_note" in _attached(packet) else
                    tool("request_capability", {"tool_id": "read_note"}, step))
        if name == "request_capability":
            assert "read_note" in _attached(packet)
            return tool("read_note", {"note_id": foreign_id}, step)
        assert name == "read_note" and result["status"] == "rejected"
        assert result["reason"] == "Working note is unavailable in this peer task"
        assert result["field"] == "note_id"
        assert result["effect"] == "none"
        assert "search_notes" in result["next_action"]
        assert "choose a new note ID" not in result["next_action"]
        assert foreign_id not in json.dumps(result)
        return answer("Only this task's own notes were searched.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        first = host.start(LiveStartRequest(
            request_id="foreign-note-first",
            question="Complete a first synthetic note task.",
            agent_ids=["agent-synthesis"],
        ))
        first_control = host._control(first.run_id, "agent-synthesis")
        host.notes.write(
            "seed-foreign-note", mission_id=first_control["body"]["mission_id"],
            actor_id=first_control["body"]["actor_id"],
            task_ref=first_control["body"]["proposal_ref"],
            note_id=foreign_id, category="note", text="First task's private note.",
            expected_version=0,
        )
        drain(host, first.run_id)
        stage = "second"
        second = host.start(LiveStartRequest(
            request_id="foreign-note-second",
            question="Inspect only this synthetic task's notes.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, second.run_id)
        assert host.store.get("working_note", foreign_id)["version"] == 1
        assert len(second_packets) in {6, 7}
        assert host.state(second.run_id).snapshot.mission.status == "completed"
    finally:
        host.close()
