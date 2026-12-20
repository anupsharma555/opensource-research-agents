"""Plain model text stays provisional while this task's peer question is open."""

from __future__ import annotations

import json
import time

from ora.contracts.models import LiveStartRequest
from tests.mission.test_service import answer, serialized_peer_name, service, tool


def _drive_until(host, run_id, condition):
    for _ in range(400):
        host._drive_run(host._run(run_id))
        if errors := host._fixture_transport_errors:
            raise errors[0]
        if condition():
            return
        time.sleep(.005)
    raise AssertionError("The expected peer boundary did not advance")


def _hold_peer(host, run_id):
    peer = host._control(run_id, "agent-critique")
    host._update_control(
        peer, phase="retry_at", retry_at=time.time() + 3600,
        waiting_reason="Offline fixture holds the peer until inspection",
    )


def _release_peer(host, run_id):
    peer = host._control(run_id, "agent-critique")
    host._update_control(peer, phase="ready_model", retry_at=None, waiting_reason=None)


def test_plain_wait_text_stays_provisional_until_peer_answer_is_reviewed(
    tmp_path, monkeypatch,
):
    turns = {"Sage": 0, "Mxra": 0}
    observed = {}

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        role = serialized_peer_name(packet)
        turns[role] += 1
        if role == "Mxra":
            return answer("The synthetic comparison has a stated limit.", 20)
        turn = turns[role]
        if turn == 1:
            return tool("peer_request", {
                "target_instance_id": "agent-critique",
                "question": "Check the synthetic comparison independently.",
            }, turn)
        if turn == 2:
            return answer("I will await that appraisal before finalizing.", turn)
        if turn == 3:
            feedback = [
                json.loads(item["content"])["host_feedback"]
                for item in packet["messages"]
                if item.get("role") == "user" and '"host_feedback"' in item.get("content", "")
            ]
            assert feedback[-1]["status"] == "direct_answer_provisional_pending_peer_review"
            assert "I will await" not in json.dumps(packet["messages"])
            current = json.loads(packet["messages"][-1]["content"])[
                "request_dispositions"
            ][0]
            assert current["status"] == "unanswered"
            return tool("request_capability", {
                "tool_id": "wait_for_dependencies",
            }, turn)
        if turn == 4:
            current = json.loads(packet["messages"][-1]["content"])[
                "request_dispositions"
            ][0]
            assert current["status"] == "unanswered"
            recipient = current["recipient_control_ref"]
            return tool("wait_for_dependencies", {
                "dependencies": [{
                    "kind": "peer_request",
                    "request_id": current["ref"]["id"],
                    "request_version": current["ref"]["version"],
                    "target_control_id": recipient["id"],
                    "target_control_version": recipient["version"],
                }],
                "reason": "Await the independent appraisal before finalizing.",
            }, turn)
        if turn == 5:
            context = json.loads(packet["messages"][-1]["content"])
            preview = context["peer_answer_previews"][0]
            assert preview["report"]["body"] == "The synthetic comparison has a stated limit."
            observed["preview"] = preview
            return tool("review_peer_answer", {
                "request_id": preview["request_ref"]["id"],
                "answer_id": preview["answer_ref"]["id"],
                "disposition": "answered",
                "reason": "The peer identified the stated limit.",
            }, turn)
        assert turn == 6
        return answer("Final synthesis includes the peer's stated limit.", turn)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="pending-direct-peer-cycle",
            question="Assess a synthetic comparison after an independent check.",
            agent_ids=["agent-synthesis", "agent-critique"],
        ))
        _hold_peer(host, run.run_id)
        _drive_until(host, run.run_id, lambda: bool(host._control(
            run.run_id, "agent-synthesis",
        )["body"].get("provisional_direct_report_ref")))
        sage = host._control(run.run_id, "agent-synthesis")
        candidate = sage["body"]["provisional_direct_report_ref"]
        assert sage["body"]["phase"] == "ready_model"
        assert host.store.get(**candidate)["body"]["body"] == (
            "I will await that appraisal before finalizing."
        )
        assert host.store.get("board_proposal", sage["body"]["task_id"])["body"][
            "status"
        ] == "open"
        assert not any(
            outcome["body"].get("completes_task") is True
            or candidate in outcome["body"].get("result_refs", [])
            for outcome in host.store.records("board_outcome")
        )
        request = host.store.records("mail_request")[0]
        assert request["body"]["status"] == "unanswered"

        _drive_until(host, run.run_id, lambda: bool(host._control(
            run.run_id, "agent-synthesis",
        )["body"].get("wait_for")))
        assert host.store.records("mission_wait_decision")
        _release_peer(host, run.run_id)
        _drive_until(host, run.run_id, lambda: host.store.get(
            "mail_request", request["id"],
        )["body"]["status"] == "awaiting_review")
        _drive_until(host, run.run_id, lambda: host.store.get(
            "mail_request", request["id"],
        )["body"]["status"] == "answered")
        _drive_until(host, run.run_id, lambda: host._control(
            run.run_id, "agent-synthesis",
        )["body"]["phase"] == "done")
        sage = host._control(run.run_id, "agent-synthesis")
        assert sage["body"]["report_ref"] != candidate
        assert observed["preview"]["report_delivery"] == "complete_in_input"
        assert host.store.get("mail_request", request["id"])["body"][
            "accepted_answer_ref"
        ] == observed["preview"]["answer_ref"]
    finally:
        host.close()


def test_request_from_another_task_does_not_block_direct_completion(tmp_path, monkeypatch):
    def transport(request, *, timeout):
        assert serialized_peer_name(json.loads(request.data)) == "Sage"
        return answer("A complete synthetic task result.", 1)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="foreign-task-direct-result",
            question="Complete this synthetic task.",
            agent_ids=["agent-synthesis", "agent-critique"],
        ))
        _hold_peer(host, run.run_id)
        sage = host._control(run.run_id, "agent-synthesis")
        mxra = host._control(run.run_id, "agent-critique")
        other = host.board.propose(
            "other-task-for-peer-guard", mission_id=sage["body"]["mission_id"],
            proposal_id="other-task-for-peer-guard",
            actor_id=sage["body"]["actor_id"],
            objective="A different synthetic task", expected_artifact="A separate check",
            next_action="Assess the separate check",
        )
        assert other["status"] == "accepted"
        sent = host.mailbox.send_request(
            "other-task-peer-question", mission_id=sage["body"]["mission_id"],
            request_id="other-task-peer-question", message_id="other-task-peer-message",
            requester_id=sage["body"]["actor_id"],
            recipient_id=mxra["body"]["actor_id"],
            question="Assess a different task.", expected_artifact="A reply",
            cause_ref=other["proposal_ref"], payload={}, task_ref=other["proposal_ref"],
        )
        assert sent["status"] == "accepted"
        _drive_until(host, run.run_id, lambda: host._control(
            run.run_id, "agent-synthesis",
        )["body"]["phase"] == "done")
        sage = host._control(run.run_id, "agent-synthesis")
        assert sage["body"].get("provisional_direct_report_ref") is None
        assert host.store.get("board_proposal", sage["body"]["task_id"])["body"][
            "status"
        ] == "completed"
    finally:
        host.close()


def test_new_question_at_board_acceptance_cannot_complete_direct_text(
    tmp_path, monkeypatch,
):
    host = service(
        tmp_path, monkeypatch,
        lambda request, *, timeout: answer("A synthetic direct result.", 1),
    )
    try:
        run = host.start(LiveStartRequest(
            request_id="direct-peer-acceptance-race",
            question="Assess a synthetic claim.",
            agent_ids=["agent-synthesis", "agent-critique"],
        ))
        _hold_peer(host, run.run_id)
        original_accept = host.board.accept_result
        observed = {}

        def request_before_accept(*args, **kwargs):
            if kwargs.get("outcome_id", "").startswith("direct-outcome-") and "direct" not in observed:
                sage = host._control(run.run_id, "agent-synthesis")
                mxra = host._control(run.run_id, "agent-critique")
                sent = host.mailbox.send_request(
                    "question-during-direct-accept", mission_id=sage["body"]["mission_id"],
                    request_id="question-during-direct-accept",
                    message_id="message-during-direct-accept",
                    requester_id=sage["body"]["actor_id"],
                    recipient_id=mxra["body"]["actor_id"],
                    question="Check this synthetic claim.", expected_artifact="A check",
                    cause_ref=sage["body"]["proposal_ref"], payload={},
                    task_ref=sage["body"]["proposal_ref"],
                )
                assert sent["status"] == "accepted"
                observed["direct"] = original_accept(*args, **kwargs)
                return observed["direct"]
            return original_accept(*args, **kwargs)

        # Isolate the board transaction fence from the earlier new-message
        # check; the separate cycle test exercises the ordinary model path.
        monkeypatch.setattr(host, "_new_task_message_after_input", lambda *_a, **_k: None)
        monkeypatch.setattr(host.board, "accept_result", request_before_accept)
        _drive_until(host, run.run_id, lambda: bool(host._control(
            run.run_id, "agent-synthesis",
        )["body"].get("provisional_direct_report_ref")))
        assert observed["direct"]["status"] == "rejected"
        assert "Same-task peer request remains open" in observed["direct"]["reason"]
        sage = host._control(run.run_id, "agent-synthesis")
        assert sage["body"]["phase"] == "ready_model"
        assert host.store.get("board_proposal", sage["body"]["task_id"])["body"][
            "status"
        ] == "open"
    finally:
        host.close()


def test_explicit_scope_completion_can_publish_while_question_is_open(
    tmp_path, monkeypatch,
):
    sage_turns = 0

    def transport(request, *, timeout):
        nonlocal sage_turns
        packet = json.loads(request.data)
        assert serialized_peer_name(packet) == "Sage"
        sage_turns += 1
        if sage_turns == 1:
            return tool("peer_request", {
                "target_instance_id": "agent-critique",
                "question": "Check a synthetic limitation.",
            }, sage_turns)
        if sage_turns == 2:
            return answer("A provisional statement pending the check.", sage_turns)
        assert sage_turns == 3
        return tool("publish_result", {
            "title": "Scoped synthetic conclusion",
            "text": "The conclusion is limited because the peer check is pending.",
            "citations": [], "limitations": ["The requested check was not received."],
            "scope_completion": {
                "reason": "The pending check is outside this bounded conclusion.",
                "decisions": [],
            },
        }, sage_turns)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="pending-direct-explicit-deferral",
            question="Assess a synthetic claim with a peer check.",
            agent_ids=["agent-synthesis", "agent-critique"],
        ))
        _hold_peer(host, run.run_id)
        _drive_until(host, run.run_id, lambda: host._control(
            run.run_id, "agent-synthesis",
        )["body"]["phase"] == "done")
        sage = host._control(run.run_id, "agent-synthesis")
        assert sage["body"]["report_ref"] != sage["body"][
            "provisional_direct_report_ref"
        ]
        assert host.store.records("mission_scope_disposition")
        assert host.store.get("board_proposal", sage["body"]["task_id"])["body"][
            "status"
        ] == "completed"
        assert host.store.records("mail_request")[0]["body"]["status"] == "unanswered"
    finally:
        host.close()
