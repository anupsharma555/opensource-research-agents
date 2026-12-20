"""Open peer requests retain current, scoped recipient controls across context rebuilds."""

from __future__ import annotations

import json

from ora.coordination.board import ref
from ora.coordination.mailbox import PeerMailbox
from ora.mission.context import MAX_PENDING_RECIPIENT_CANDIDATES, WorkingContext
from ora.state import StateStore
from tests.mission.test_context_window_compaction import _window_turn
from tests.mission.test_peer_context_packing import _two_outgoing_requests


def _dispositions(store, call, task, own_control, *, allowance=None):
    pack = WorkingContext(store).assemble(
        call, task, control_ref=own_control, allowance=allowance,
        estimate_tokens=len if allowance is not None else None,
    )
    view = json.loads(pack.messages[-1]["content"])
    return view["request_dispositions"], pack


def test_invitation_control_does_not_hide_current_research_wait_target_after_reopen(tmp_path):
    store = StateStore(tmp_path)
    call, task, own, recipients, sent = _two_outgoing_requests(store)
    research = recipients["sender"]
    research_body = store.get(**research)["body"]

    def add_invitation(tx):
        tx.put("mission_task_control", "past-invitation-review", {
            **research_body, "task_id": "past-invitation-task",
            "control_type": "invitation_review", "phase": "done",
        })
        tx.put("mission_task_control", "other-run-control", {
            **research_body, "run_id": "unrelated-run", "task_id": "unrelated-task",
            "control_type": "research_work", "phase": "ready_model",
        })
        return {"added": True}
    store.transact("add-unrelated-recipient-controls", {}, add_invitation, mission_id="m")

    for allowance in (None, 1900):
        dispositions, pack = _dispositions(store, call, task, own, allowance=allowance)
        assert {item["ref"]["id"] for item in dispositions} == {pointer["id"] for pointer, _, _ in sent}
        assert all(item["recipient_control_ref"] == research for item in dispositions)
        assert all("recipient_control_candidates" not in item for item in dispositions)
        if allowance is not None:
            assert pack.estimated_tokens <= allowance

    def advance_research(tx):
        current = store.get(**research)
        updated = tx.put("mission_task_control", research["id"], {
            **current["body"], "phase": "pending_model",
        }, expected_version=current["version"])
        return {"control_ref": ref(updated)}
    updated = store.transact("advance-exact-recipient-control", {}, advance_research,
                             mission_id="m")["control_ref"]
    reopened = StateStore(tmp_path)
    dispositions, _ = _dispositions(reopened, call, task, own, allowance=1900)
    assert updated != research
    assert all(item["recipient_control_ref"] == updated for item in dispositions)


def test_multiple_current_recipient_tasks_are_bounded_and_never_guessed(tmp_path):
    store = StateStore(tmp_path)
    call, task, own, recipients, sent = _two_outgoing_requests(store)
    original = recipients["sender"]
    original_body = store.get(**original)["body"]

    def add_tasks(tx):
        for number in range(MAX_PENDING_RECIPIENT_CANDIDATES + 2):
            tx.put("mission_task_control", f"peer-research-{number}", {
                **original_body, "task_id": f"peer-task-{number}",
                "control_type": "research_work", "phase": "ready_model",
            })
        tx.put("mission_task_control", "peer-cancelled", {
            **original_body, "task_id": "cancelled-task",
            "control_type": "research_work", "phase": "cancelled",
        })
        tx.put("mission_task_control", "other-actor", {
            **original_body, "actor_id": "foreign-peer", "task_id": "foreign-task",
            "control_type": "research_work", "phase": "ready_model",
        })
        return {"added": True}
    store.transact("add-many-current-recipient-controls", {}, add_tasks, mission_id="m")
    dispositions, _ = _dispositions(store, call, task, own)
    assert {item["ref"]["id"] for item in dispositions} == {pointer["id"] for pointer, _, _ in sent}
    for item in dispositions:
        assert "recipient_control_ref" not in item
        assert item["recipient_control_count"] == MAX_PENDING_RECIPIENT_CANDIDATES + 3
        assert len(item["recipient_control_candidates"]) == MAX_PENDING_RECIPIENT_CANDIDATES
        assert "incomplete" in item["next_action"]
        assert all(candidate["control_ref"]["id"] not in {
            "past-invitation-review", "peer-cancelled", "other-actor",
        } for candidate in item["recipient_control_candidates"])


def test_source_free_window_continuation_keeps_outgoing_wait_target(tmp_path):
    store, context, task, copy_ref, _window, refs, _result = _window_turn(tmp_path)

    def add_recipient(tx):
        research = tx.put("mission_task_control", "window-recipient", {
            "mission_id": "m", "run_id": "window-run", "actor_id": "sender",
            "task_id": task["id"], "control_type": "research_work",
            "phase": "ready_model", "source_refs": [copy_ref],
        })
        tx.put("mission_task_control", "window-invitation", {
            "mission_id": "m", "run_id": "window-run", "actor_id": "sender",
            "task_id": "invitation-task", "control_type": "invitation_review",
            "phase": "done", "source_refs": [copy_ref],
        })
        return {"research_ref": ref(research)}
    recipient = store.transact("window-recipient-controls", {}, add_recipient,
                               mission_id="m")["research_ref"]
    sent = PeerMailbox(store).send_request(
        "window-peer-request", mission_id="m", request_id="window-peer-request",
        message_id="window-peer-message", requester_id="peer", recipient_id="sender",
        question="Check the retained source's limit before answering.",
        expected_artifact="A source-grounded check", cause_ref=task,
        payload={}, task_ref=task,
    )
    assert sent["status"] == "accepted"

    pack = context.assemble(
        refs["source_free_call"], task, source_refs=[],
        control_ref=refs["control"], tool_turn_refs=[refs["response"]],
        allowance=1800, estimate_tokens=lambda messages: len(messages) // 4,
    )
    view = json.loads(pack.messages[-1]["content"])
    disposition = next(item for item in view["request_dispositions"]
                       if item["ref"] == sent["request_ref"])
    assert disposition["recipient_control_ref"] == recipient
    assert pack.estimated_tokens <= 1800
    assert store.get(**refs["source_free_call"])["body"]["input_refs"] == []
    assert any(copy_ref["id"] in (message.get("content") or "") for message in pack.messages)
