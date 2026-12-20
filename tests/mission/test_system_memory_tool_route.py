"""Exercise the deferred reviewed-lesson reader through saved model tool turns."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

from ora.contracts.models import LiveStartRequest
from ora.mission import MissionService
from ora.mission.system_memory import SystemMemory, observed_action_candidate
from ora.mission.tool_catalog import TOOL_SCHEMAS
from ora.state import StateStore
from tests.mission.test_service import ROOT, answer, drain, service, tool
from tests.mission.test_system_memory import saved_action


def _lesson(host, lesson_id: str, *, status: str = "reviewed") -> dict:
    memory = SystemMemory(host.store)
    action = saved_action(host.store, run_id="source-" + lesson_id[-1])
    memory.ensure_store_id()
    candidate = memory.create_candidate(
        "test-candidate-" + lesson_id, lesson_id=lesson_id,
        trigger="A saved note needs more detail",
        correction="Read the note using its own reader.",
        category="tool_use", tags=["notes"], attribution="model_selection",
        evidence_refs=[observed_action_candidate(host.store, **action)],
    )
    reviewed = memory.review(
        "test-review-" + lesson_id, lesson_id=lesson_id,
        expected_version=candidate["version"], reviewer="synthetic_evaluator",
        rationale="Checked saved action and result", evidence_checked=True,
        decision="rejected" if status == "rejected" else "reviewed",
    )
    if status == "superseded":
        replacement_id = "lesson-" + "f" * 32
        replacement = memory.create_candidate(
            "test-candidate-" + replacement_id, lesson_id=replacement_id,
            trigger="A note is available", correction="Read permitted detail",
            category="tool_use", tags=["replacement"],
            attribution="model_selection",
            evidence_refs=[observed_action_candidate(host.store, **action)],
        )
        replacement = memory.review(
            "test-review-" + replacement_id, lesson_id=replacement_id,
            expected_version=replacement["version"], reviewer="synthetic_evaluator",
            rationale="Checked saved action and result", evidence_checked=True,
            decision="reviewed",
        )
        memory.supersede(
            "test-supersede-" + lesson_id, lesson_id=lesson_id,
            expected_version=reviewed["version"], replacement_ref=replacement,
            reviewer="synthetic_evaluator", rationale="Narrower correction",
        )
    return reviewed


def _tool_result(packet: dict, name: str) -> dict:
    return json.loads(next(message["content"] for message in reversed(packet["messages"])
                           if message["role"] == "tool" and message.get("name") == name))


def test_reader_is_deferred_paged_and_exact_after_restart(tmp_path, monkeypatch):
    packets = []
    lesson_id = "lesson-" + "a" * 32

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        names = {item["function"]["name"] for item in packet["tools"]}
        if len(packets) == 1:
            assert "read_system_memory" not in names
            instructions = packet["messages"][0]["content"]
            catalog, _ = json.JSONDecoder().raw_decode(
                instructions.split("Role capability catalog: ", 1)[1])
            assert catalog["schema"] == "ora.role_capability_catalog.purposes.v2"
            assert catalog["tools"]["read_system_memory"]
            assert "## Reviewed prior-run lessons" in instructions
            return tool("request_capability", {"tool_id": "read_system_memory"}, 1)
        assert "read_system_memory" in names
        reader = next(item["function"] for item in packet["tools"]
                      if item["function"]["name"] == "read_system_memory")
        assert reader["parameters"] == TOOL_SCHEMAS["read_system_memory"]
        if len(packets) == 2:
            assert _tool_result(packet, "request_capability")["status"] == "selected_for_next_turn"
            return tool("read_system_memory", {"tags": ["notes"], "limit": 1}, 2)
        if len(packets) == 3:
            listing = _tool_result(packet, "read_system_memory")
            assert listing["status"] == "listed"
            assert [(item["lesson_id"], item["version"]) for item in listing["items"]] == [
                (lesson_id, 2)]
            assert "evidence_refs" not in json.dumps(listing)
            return tool("read_system_memory", {"lesson_id": lesson_id, "version": 2}, 3)
        if len(packets) == 4:
            found = _tool_result(packet, "read_system_memory")
            assert found["status"] == "found"
            assert found["lesson"]["correction"] == "Read the note using its own reader."
            body = host.store.get("system_memory_lesson", lesson_id)["body"]
            host.system_memory.revise(
                "test-revise-after-delivery", lesson_id=lesson_id,
                expected_version=2, trigger=body["trigger"],
                correction="Use the current permitted note reader.",
                category=body["category"], tags=body["tags"],
                attribution=body["attribution"], evidence_refs=body["evidence_refs"],
            )
            return tool("read_system_memory", {"lesson_id": lesson_id, "version": 1}, 4)
        assert "Read the note using its own reader." not in json.dumps(packet)
        rejected = _tool_result(packet, "read_system_memory")
        assert rejected["status"] == "rejected"
        assert rejected["external_action"] == "none"
        assert rejected["field"] == "lesson_id"
        if len(packets) == 5:
            return tool("read_system_memory", {
                "lesson_id": "lesson-" + "b" * 32, "version": 2,
            }, 5)
        if len(packets) == 6:
            return tool("read_system_memory", {
                "lesson_id": "lesson-" + "d" * 32, "version": 2,
            }, 6)
        return answer("The prior lesson is guidance only.", 7)

    host = service(tmp_path, monkeypatch, transport)
    _lesson(host, lesson_id)
    _lesson(host, "lesson-" + "b" * 32, status="rejected")
    _lesson(host, "lesson-" + "d" * 32, status="superseded")
    run = host.start(LiveStartRequest(
        request_id="reviewed-memory-route", question="Inspect a saved note",
        agent_ids=["agent-synthesis"],
    ))
    try:
        for _ in range(100):
            host._drive_run(host._run(run.run_id))
            control = host._control(run.run_id, "agent-synthesis")
            if (len(packets) >= 1 and control["body"]["phase"] == "ready_model"
                    and control["body"]["tool_turn_refs"]):
                break
            time.sleep(.005)
        assert len(packets) == 1
    finally:
        host.close()
    resumed = service(tmp_path, monkeypatch, transport)
    try:
        drain(resumed, run.run_id)
        assert len(packets) == 7
        assert resumed._run(run.run_id)["body"]["status"] == "completed"
    finally:
        resumed.close()


def test_old_run_cannot_request_new_reader(tmp_path, monkeypatch):
    packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        assert "read_system_memory" not in {item["function"]["name"]
                                            for item in packet["tools"]}
        if len(packets) == 1:
            return tool("request_capability", {"tool_id": "read_system_memory"}, 1)
        result = _tool_result(packet, "request_capability")
        assert result["status"] == "rejected"
        return answer("The saved run has no memory reader.", 2)

    host = service(tmp_path, monkeypatch, transport)
    _lesson(host, "lesson-" + "c" * 32)
    try:
        run = host.start(LiveStartRequest(
            request_id="old-memory-run", question="Inspect existing state",
            agent_ids=["agent-synthesis"],
        ))

        def old_pin(tx):
            current = tx.get("mission_run", run.run_id)
            body = dict(current["body"])
            body.pop("system_memory_tool_version")
            return tx.put("mission_run", run.run_id, body,
                          expected_version=current["version"])

        host.store.transact("test-old-memory-pin", {}, old_pin)
        control = host._control(run.run_id, "agent-synthesis")
        config = host._configuration(control)
        assert "read_system_memory" not in config["body"]["permitted_tools"]
        assert "Reviewed prior-run lessons" not in config["body"]["instructions"]
        drain(host, run.run_id)
        assert len(packets) == 2
    finally:
        host.close()


def test_explicit_companion_store_is_available_without_copying_lessons(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-token")
    companion = StateStore(tmp_path / "shared-memory")
    lesson_id = "lesson-" + "e" * 32
    _lesson(SimpleNamespace(store=companion), lesson_id)
    host = MissionService(
        ROOT, tmp_path / "mission", system_memory_store=companion,
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="companion-memory-store", question="Inspect a saved note",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        assert host.store.get("system_memory_lesson", lesson_id) is None
        assert host.system_memory.read(lesson_id=lesson_id, version=2)["lesson_id"] == lesson_id
        assert "read_system_memory" in host._configuration(control)["body"]["permitted_tools"]
        assert host.context.system_memory_store is companion
    finally:
        host.close()


def test_review_change_blocks_prepared_packet_before_provider_dispatch(tmp_path, monkeypatch):
    calls = []

    def no_transport(*_args, **_kwargs):
        calls.append(True)
        raise AssertionError("A stale reviewed lesson must not reach the provider")

    host = service(tmp_path, monkeypatch, no_transport)
    lesson_id = "lesson-" + "9" * 32
    reviewed = _lesson(host, lesson_id)
    try:
        run = host.start(LiveStartRequest(
            request_id="stale-prepared-memory", question="A saved note needs more detail",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        assert host._schedule_model(control)
        control = host._control(run.run_id, "agent-synthesis")
        call = host.store.get(**control["body"]["call_ref"])
        intent = host.store.get("model_request_intent",
                                f"model-intent:{call['id']}:{call['version']}")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        cards = [json.loads(message["content"]) for message in packet["messages"]
                 if message["role"] == "user" and message["content"].startswith("{")]
        shown = [row for card in cards for row in card.get("system_memory", {}).get("shown", [])]
        assert [row["ref"] for row in shown] == [reviewed]

        body = host.store.get("system_memory_lesson", lesson_id)["body"]
        host.system_memory.revise(
            "test-stale-before-dispatch", lesson_id=lesson_id,
            expected_version=reviewed["version"], trigger=body["trigger"],
            correction="Use the current permitted note reader.",
            category=body["category"], tags=body["tags"],
            attribution=body["attribution"], evidence_refs=body["evidence_refs"],
        )
        drain(host, run.run_id)
        assert calls == []
        assert host.store.records("model_dispatch_attempt") == []
        assert any(item["body"].get("status") == "system_memory_changed_before_dispatch"
                   for item in host.store.records("mission_host_diagnostic"))
    finally:
        host.close()
