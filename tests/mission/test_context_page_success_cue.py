"""A tight continuation retains the latest successful context-page route."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveUserInputRequest
from ora.coordination.board import ref
from ora.models.profiles import QWEN_MODEL
from ora.models.token_estimate import estimate_request_tokens
from tests.mission.test_selected_window_admission import _saved_tool_request
from tests.mission.test_service import service
from tests.mission.test_wrong_note_source_reader import _host


def _page_case(tmp_path, monkeypatch, *, page_change=None):
    host, run_id, source_ref, note_ref, no_provider = _host(tmp_path, monkeypatch)
    control = host._control(run_id, "agent-synthesis")
    task = host.store.get("board_proposal", control["body"]["task_id"])
    actor_id = control["body"]["actor_id"]
    for suffix, text in (
        ("old", "Earlier synthetic detail " * 180),
        ("current", "Answer the synthetic comparison briefly."),
    ):
        host.submit_user_input(LiveUserInputRequest(
            request_id=f"synthetic-page-{suffix}", run_id=run_id,
            task_id=task["id"], target_agent_id=actor_id,
            expected_task_version=task["version"], kind="direction", text=text,
        ))
    host._update_control(control, phase="ready_model")
    control = host._control(run_id, "agent-synthesis")
    assert host._schedule_model(control)
    control = host._control(run_id, "agent-synthesis")
    call = host.store.get(**control["body"]["call_ref"])
    inclusion = host.store.get(
        "context_inclusion", f"context:model-intent:{call['id']}:1",
    )
    page = host.context.read_omitted_page(
        mission_id=control["body"]["mission_id"], actor_id=actor_id,
        task_id=task["id"], inclusion_ref=ref(inclusion), cursor=0, limit=2,
    )
    assert page["returned_count"] >= 1
    if page_change is not None:
        page = page_change(page)
    response, result_ref = _saved_tool_request(
        host, control, response_id="synthetic-success-page-response",
        tool_id="synthetic-success-page-call", name="read_context_page",
        arguments={"inclusion_id": inclusion["id"], "cursor": 0, "limit": 2},
        result=page,
    )
    return host, run_id, source_ref, note_ref, no_provider, response, result_ref, inclusion


def test_successful_page_receipt_reaches_tight_serialized_qwen_request(
    tmp_path, monkeypatch,
) -> None:
    host, run_id, source_ref, note_ref, no_provider, response, result_ref, inclusion = (
        _page_case(tmp_path, monkeypatch)
    )
    try:
        control = host._control(run_id, "agent-synthesis")
        host._update_control(control, phase="ready_model", response_ref=response,
                             tool_turn_refs=[response])
        host.close()
        rebuilt = service(tmp_path, monkeypatch, no_provider)
        try:
            control = rebuilt._control(run_id, "agent-synthesis")
            assert rebuilt._schedule_model(control)
            control = rebuilt._control(run_id, "agent-synthesis")
            call = rebuilt.store.get(**control["body"]["call_ref"])
            intent = rebuilt.store.get(
                "model_request_intent", f"model-intent:{call['id']}:1",
            )
            raw = rebuilt.store.read_blob(intent["body"]["blob"]["sha256"])
            packet = json.loads(raw)
            index = json.loads(packet["messages"][-1]["content"])
            cue = index["recent_context_page"]
            assert cue["result_ref"] == result_ref
            assert cue["inclusion_id"] == inclusion["id"]
            assert cue["cursor"] == 0
            assert cue["returned_count"] >= 1
            saved_result = rebuilt.store.get(**result_ref)
            saved_page = json.loads(json.loads(rebuilt.store.read_blob(
                saved_result["body"]["blob"]["sha256"],
            ))["content"])
            assert cue["item_types"] == [item["type"] for item in saved_page["items"]]
            assert "user_input" in cue["item_types"]
            assert cue["returned_count"] == len(cue["item_types"])
            assert index["current_user_direction"]["text"] == (
                "Answer the synthetic comparison briefly."
            )
            assert source_ref["id"] in raw.decode()
            assert note_ref["id"] in raw.decode()
            assert not any(message["role"] == "tool" for message in packet["messages"])
            assert packet["model"] == QWEN_MODEL
            assert packet["max_completion_tokens"] == 1000
            budget = rebuilt.store.get("mission_call_budget", call["id"])["body"]
            assert response in budget["compacted_tool_turn_refs"]
            assert estimate_request_tokens(raw).tokens <= budget["observed_account_limit"]
        finally:
            rebuilt.close()
    finally:
        host.close()


@pytest.mark.parametrize("boundary", ["foreign", "stale", "malformed"])
def test_page_receipt_requires_exact_current_scoped_result(
    tmp_path, monkeypatch, boundary,
) -> None:
    def changed(page):
        if boundary == "stale":
            return {**page, "next_cursor": 999}
        if boundary == "malformed":
            return {**page, "schema": "wrong-page-schema"}
        return page

    host, run_id, _source, _note, _transport, response, _result, _inclusion = (
        _page_case(tmp_path, monkeypatch, page_change=changed)
    )
    try:
        control = host._control(run_id, "agent-synthesis")
        actor_id = ("different-actor" if boundary == "foreign"
                    else control["body"]["actor_id"])
        assert host.context._recent_context_page_receipt(
            response, mission_id=control["body"]["mission_id"],
            actor_id=actor_id, task_id=control["body"]["task_id"],
        ) is None
    finally:
        host.close()


def test_newer_tool_turn_makes_page_receipt_stale(tmp_path, monkeypatch) -> None:
    host, run_id, _source, _note, _transport, response, _result, _inclusion = (
        _page_case(tmp_path, monkeypatch)
    )
    try:
        control = host._control(run_id, "agent-synthesis")
        later, _ = _saved_tool_request(
            host, control, response_id="synthetic-later-response",
            tool_id="synthetic-later-call", name="request_capability",
            arguments={"tool_id": "read_note"},
            result={"status": "selected_for_next_turn"},
        )
        host._update_control(control, phase="ready_model", response_ref=later,
                             tool_turn_refs=[response, later])
        control = host._control(run_id, "agent-synthesis")
        assert host._schedule_model(control)
        control = host._control(run_id, "agent-synthesis")
        call = host.store.get(**control["body"]["call_ref"])
        intent = host.store.get(
            "model_request_intent", f"model-intent:{call['id']}:1",
        )
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        index = json.loads(packet["messages"][-1]["content"])
        assert "recent_context_page" not in index
    finally:
        host.close()


def test_roomy_serialized_request_keeps_page_result_without_duplicate_cue(
    tmp_path, monkeypatch,
) -> None:
    host, run_id, _source, _note, _transport, response, _result, _inclusion = (
        _page_case(tmp_path, monkeypatch)
    )
    try:
        control = host._control(run_id, "agent-synthesis")
        host._update_control(
            control, phase="ready_model", response_ref=response,
            tool_turn_refs=[response], input_budget={
                "basis": "qualification_imposed_limit",
                "observed_limit_tokens": 20000, "target_fraction": 1.0,
            },
        )
        control = host._control(run_id, "agent-synthesis")
        assert host._schedule_model(control)
        control = host._control(run_id, "agent-synthesis")
        call = host.store.get(**control["body"]["call_ref"])
        intent = host.store.get(
            "model_request_intent", f"model-intent:{call['id']}:1",
        )
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        index = json.loads(packet["messages"][-1]["content"])
        assert any(message.get("role") == "tool"
                   and message.get("name") == "read_context_page"
                   for message in packet["messages"])
        assert "recent_context_page" not in index
        assert not host.store.get("mission_call_budget", call["id"])["body"][
            "compacted_tool_turn_refs"
        ]
    finally:
        host.close()
