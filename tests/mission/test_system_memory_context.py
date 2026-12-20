"""Reviewed cross-run lessons fit the next packet without replacing task context."""

from __future__ import annotations

import json
from itertools import count

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.mission import MissionService
from ora.mission.context import ContextError
from ora.mission.system_memory import SystemMemory, observed_action_candidate
from ora.state import StateStore
from tests.mission.test_service import ROOT, answer, service
from tests.mission.test_system_memory import saved_action


def _reviewed_lessons(store, count: int, *, tags_by_number=None) -> list[dict]:
    memory = SystemMemory(store)
    memory.ensure_store_id()
    reviewed = []
    for number in range(count):
        action = saved_action(store, run_id=f"prior-run-{number}")
        observation = observed_action_candidate(store, **action)
        candidate = memory.create_candidate(
            f"memory-candidate-{number}",
            trigger=f"A saved note needs detail in task {number}",
            correction="Read that note with its permitted note reader before drawing a conclusion.",
            category="tool_use", tags=(tags_by_number or {}).get(
                number, ["notes", "reading"]),
            attribution="model_selection", evidence_refs=[observation],
        )
        reviewed.append(memory.review(
            f"memory-review-{number}", lesson_id=candidate["id"],
            expected_version=candidate["version"], reviewer="local_evaluator",
            rationale="Checked the selected action and saved result",
            decision="reviewed", evidence_checked=True,
        ))
    return reviewed


def test_groq_packet_shows_fitting_lesson_index_and_reader_without_store_cap(
    tmp_path, monkeypatch,
) -> None:
    host = service(tmp_path, monkeypatch, lambda request, *, timeout: answer("Unused", 1))
    try:
        reviewed = _reviewed_lessons(host.store, 12)
        run = host.start(LiveStartRequest(
            request_id="memory-groq-fit", question="Inspect a saved note before concluding",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        host._update_control(control, input_budget={
            "observed_limit_tokens": 8000, "target_fraction": 1.0,
            "basis": "qualification_imposed_limit",
        })
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        prepared = host._control(run.run_id, "agent-synthesis")
        call = host.store.get(**prepared["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        index = json.loads(packet["messages"][-1]["content"])
        card = index["system_memory"]
        assert card["reviewed_total"] == len(reviewed) == 12
        assert card["shown"]
        assert card["other_lesson_count"] == 12 - len(card["shown"])
        assert card["reader_setup"] == {
            "tool": "request_capability", "tool_id": "read_system_memory",
        }
        assert card["list_request"] == {"tool": "read_system_memory",
                                        "limit": 20, "after_id": ""}
        assert "source_store_id" not in json.dumps(card)
        assert "prior-run-" not in json.dumps(card)
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        assert budget["exact_complete_request_estimate_tokens"] <= 8000
        assert not host.store.records("model_dispatch_attempt")
        host.context.require_current_system_memory(ref(intent))
    finally:
        host.close()


def test_superseded_shown_lesson_invalidates_prepared_packet(tmp_path, monkeypatch) -> None:
    host = service(tmp_path, monkeypatch, lambda request, *, timeout: answer("Unused", 1))
    try:
        reviewed = _reviewed_lessons(host.store, 2)
        run = host.start(LiveStartRequest(
            request_id="memory-stale-packet", question="Inspect a saved note",
            agent_ids=["agent-synthesis"],
        ))
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        control = host._control(run.run_id, "agent-synthesis")
        call = host.store.get(**control["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        shown = json.loads(packet["messages"][-1]["content"])["system_memory"]["shown"]
        assert shown
        memory = SystemMemory(host.store)
        old = next(pointer for pointer in reviewed if pointer["id"] == shown[0]["ref"]["id"])
        replacement = next(pointer for pointer in reviewed if pointer["id"] != old["id"])
        memory.supersede(
            "memory-supersede-after-prepare", lesson_id=old["id"],
            expected_version=old["version"], replacement_ref=replacement,
            reviewer="local_evaluator", rationale="Narrower reviewed correction",
        )
        with pytest.raises(ContextError, match="stale or unavailable"):
            host.context.require_current_system_memory(ref(intent))
        assert not host.store.records("model_dispatch_attempt")
    finally:
        host.close()


def test_separate_shared_store_lessons_enter_another_run_packet(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-token")
    ticks = count(1_700_000_000)
    companion = StateStore(tmp_path / "shared-lessons", clock=lambda: next(ticks))
    reviewed = _reviewed_lessons(companion, 4)
    host = MissionService(
        ROOT, tmp_path / "mission", system_memory_store=companion,
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="memory-companion-packet",
            question="Inspect a saved note before concluding",
            agent_ids=["agent-synthesis"],
        ))
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        control = host._control(run.run_id, "agent-synthesis")
        call = host.store.get(**control["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        card = json.loads(packet["messages"][-1]["content"])["system_memory"]
        assert card["reviewed_total"] == 4
        assert card["shown"]
        assert card["shown"][0]["ref"]["id"] == reviewed[-1]["id"]
        assert host.store.records("system_memory_lesson") == []
        assert len(companion.records("system_memory_lesson")) == 4
        host.context.require_current_system_memory(ref(intent))
        assert not host.store.records("model_dispatch_attempt")
    finally:
        host.close()


def test_task_words_match_underscore_lesson_tags_before_recency(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-token")
    ticks = count(1_700_000_000)
    companion = StateStore(tmp_path / "tagged-lessons", clock=lambda: next(ticks))
    reviewed = _reviewed_lessons(companion, 2, tags_by_number={
        0: ["peer_review"], 1: ["weather_station"],
    })
    host = MissionService(
        ROOT, tmp_path / "tagged-mission", system_memory_store=companion,
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="memory-tag-ranking", question="Review the peer report",
            agent_ids=["agent-synthesis"],
        ))
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        control = host._control(run.run_id, "agent-synthesis")
        call = host.store.get(**control["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        card = json.loads(packet["messages"][-1]["content"])["system_memory"]
        assert card["shown"][0]["ref"]["id"] == reviewed[0]["id"]
        assert not host.store.records("model_dispatch_attempt")
    finally:
        host.close()
