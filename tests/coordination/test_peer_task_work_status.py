"""Peer-work navigation follows saved requests and current task scope."""

from ora.coordination.mailbox import PeerMailbox
from ora.state import StateStore
from tests.coordination.test_mailbox import ask, save_artifact, setup


def _control(store, peer, *, task_id="question", run_id="run", required=True):
    return store.transact(
        f"control-{peer}-{task_id}-{run_id}-{required}", {},
        lambda tx: tx.put("mission_task_control", f"control-{peer}-{task_id}-{run_id}", {
            "mission_id": "mission", "run_id": run_id, "actor_id": peer,
            "task_id": task_id, "control_type": "research_work",
            "scope_required": required,
            "scope_status": "required" if required else "continued",
            "phase": "ready_model",
        }), mission_id="mission",
    )


def test_task_status_tracks_wait_answer_read_review_and_restart(tmp_path):
    store, peers, task = setup(tmp_path)
    mail = PeerMailbox(store)
    owner = _control(store, peers[0])
    recipient = _control(store, peers[1], required=False)
    assert ask(mail, peers, task)["status"] == "accepted"
    pending = mail.task_work_status(owner)
    assert pending["scope_required"] is True
    assert pending["requests"][0]["work_state"] == "pending"
    assert pending["requests"][0]["next_action"] == {
        "tool": "wait_for_dependencies", "dependency": {
            "kind": "peer_request", "request_id": "request", "request_version": 1,
            "target_control_id": recipient["id"],
            "target_control_version": recipient["version"],
        },
    }
    assert pending["requests"][0]["wake_on"] == "peer_request_change"

    artifact = save_artifact(store)
    saved = mail.record_answer(
        "answer-status", mission_id="mission", request_id="request",
        answer_id="answer-one", responder_id=peers[1], artifact_ref=artifact,
    )
    assert saved["status"] == "accepted"
    reopened = PeerMailbox(StateStore(tmp_path))
    available = reopened.task_work_status(owner)["requests"][0]
    assert available["work_state"] == "answer_saved"
    assert available["answers"][0]["visibility"] == "unread_in_input"
    reader = {"tool": "read_context_record", "kind": "artifact", "id": "answer",
              "version": 1, "offset": 2000, "limit": 2000, "inclusion_id": "saved-inclusion"}
    partial = reopened.task_work_status(owner, answer_delivery={
        "answer-one": {"visibility": "partial_in_input", "read_request": reader},
    })["requests"][0]
    assert partial["work_state"] == "partial_read"
    assert partial["next_action"] == {"tool": "read_context_record", "arguments": reader}
    complete = reopened.task_work_status(owner, answer_delivery={
        "answer-one": {"visibility": "complete_in_input"},
    })["requests"][0]
    assert complete["work_state"] == "fully_delivered"
    assert complete["next_action"]["answer_id"] == saved["answer_ref"]["id"]

    reviewed = reopened.review_answer(
        "status-review", mission_id="mission", request_id="request",
        reviewer_id=peers[0], answer_id="answer-one", disposition="answered",
        reason="Synthetic review",
    )
    assert reviewed["status"] == "accepted"
    final = PeerMailbox(StateStore(tmp_path)).task_work_status(owner)["requests"][0]
    assert final["work_state"] == "reviewed"
    assert "next_action" not in final


def test_task_status_keeps_scope_and_closed_optional_work_separate(tmp_path):
    store, peers, task = setup(tmp_path)
    mail = PeerMailbox(store)
    owner = _control(store, peers[0])
    optional = _control(store, peers[1], required=False)
    _control(store, peers[2])
    assert ask(mail, peers, task)["status"] == "accepted"
    assert mail.task_work_status(optional)["requests"] == []
    assert mail.task_work_status(owner)["requests"][0]["work_state"] == "pending"

    def close_optional(tx):
        current = tx.get("mission_task_control", optional["id"])
        return tx.put("mission_task_control", optional["id"], {
            **current["body"], "phase": "deferred", "scope_status": "deferred",
        }, expected_version=current["version"])

    deferred = store.transact("defer-optional", {}, close_optional, mission_id="mission")
    assert mail.task_work_status(deferred)["actionable"] is False
    assert mail.task_work_status(deferred)["requests"] == []
    assert mail.task_work_status(optional)["actionable"] is False
    assert mail.task_work_status(owner)["requests"][0]["work_state"] == "pending"

    def close_owner(tx):
        current = tx.get("mission_task_control", owner["id"])
        return tx.put("mission_task_control", owner["id"], {
            **current["body"], "phase": "cancelled",
        }, expected_version=current["version"])

    cancelled = store.transact("cancel-owner", {}, close_owner, mission_id="mission")
    assert mail.task_work_status(cancelled)["actionable"] is False
    assert "next_action" not in mail.task_work_status(cancelled)["requests"][0]
    artifact = save_artifact(store)
    assert mail.record_answer(
        "late-after-cancel", mission_id="mission", request_id="request",
        answer_id="late", responder_id=peers[1], artifact_ref=artifact,
    )["status"] == "accepted"
    late = PeerMailbox(StateStore(tmp_path)).task_work_status(cancelled)["requests"][0]
    assert late["work_state"] == "answer_saved"
    assert "next_action" not in late


def test_partial_review_and_scope_revision_keep_original_question_open(tmp_path):
    store, peers, task = setup(tmp_path)
    mail = PeerMailbox(store)
    owner = _control(store, peers[0])
    _control(store, peers[1], required=False)
    assert ask(mail, peers, task)["status"] == "accepted"
    artifact = save_artifact(store)
    assert mail.record_answer(
        "partial-status", mission_id="mission", request_id="request",
        answer_id="first", responder_id=peers[1], artifact_ref=artifact,
        partial=True,
    )["status"] == "accepted"
    assert mail.review_answer(
        "partial-review-status", mission_id="mission", request_id="request",
        reviewer_id=peers[0], answer_id="first", disposition="partly_answered",
        reason="The synthetic answer needs a comparator",
    )["status"] == "accepted"

    def revise(tx):
        current = tx.get("mission_task_control", owner["id"])
        return tx.put("mission_task_control", owner["id"], {
            **current["body"], "sequence": 2,
        }, expected_version=current["version"])

    revised = store.transact("revise-owner-scope", {}, revise, mission_id="mission")
    state = PeerMailbox(StateStore(tmp_path)).task_work_status(revised)
    assert state["requests"][0]["work_state"] == "partial_answer_reviewed_waiting"
    assert state["requests"][0]["next_action"]["dependency"]["request_version"] == 3
    assert mail.task_work_status(owner)["actionable"] is False
    assert mail.record_answer(
        "later-status", mission_id="mission", request_id="request",
        answer_id="second", responder_id=peers[1], artifact_ref=artifact,
    )["status"] == "accepted"
    later = PeerMailbox(StateStore(tmp_path)).task_work_status(revised)["requests"][0]
    assert later["work_state"] == "answer_saved"
    assert [item["answer_ref"]["id"] for item in later["answers"]] == ["first", "second"]
