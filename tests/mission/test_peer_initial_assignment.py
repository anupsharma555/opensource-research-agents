"""Check peer context before and after a directed question in saved model inputs."""

from __future__ import annotations

import json
import socket
import threading
import time

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from tests.mission.test_service import answer, drain, serialized_peer_name, service, tool


def test_early_peer_contribution_does_not_replace_later_exact_request(
    tmp_path, monkeypatch,
) -> None:
    def no_network(*_args, **_kwargs):
        raise AssertionError("Peer lifecycle test must not open a socket")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    counts = {"Sage": 0, "Mxra": 0}
    lock = threading.Lock()
    question = "Which measurement limit matters for the synthetic comparison?"
    delivered = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        role = serialized_peer_name(packet)
        with lock:
            counts[role] += 1
            turn = counts[role]
        context = json.loads(packet["messages"][-1]["content"])
        if role == "Mxra" and turn == 1:
            assert "incoming_request" not in context
            assert "answer a specific question" in context["task"]["objective"]
            assert "do not assume missing user instructions" in packet["messages"][0]["content"]
            assert host.store.records("mail_request") == []
            return answer("Provisional methods observation while the question is pending.", 1)
        if role == "Mxra" and turn == 2:
            incoming = context["incoming_request"]
            saved = host.store.records("mail_request")
            assert len(saved) == 1
            assert incoming["ref"] == ref(saved[0])
            assert incoming["question"] == question
            assert incoming["question_delivery"] == "full_saved_text"
            assert incoming["reply"]["answer_request_id"] == saved[0]["id"]
            assert context["task"]["next_action"] == "Review current peer request and saved evidence"
            delivered.append(incoming["ref"])
            return tool("publish_result", {
                "title": "Directed methods reply",
                "text": "The synthetic comparison lacks interval estimates.",
                "citations": [], "limitations": ["Synthetic fixture"],
                "answer_request_id": saved[0]["id"],
            }, 3)
        if role == "Sage":
            saved = host.store.records("mail_request")
            assert len(saved) == 1
            request_record = saved[0]
            answer_ref = request_record["body"]["answer_refs"][0]
            if request_record["body"]["status"] == "awaiting_review":
                assert any(
                    card["request_ref"] == ref(request_record)
                    and card["answer_ref"] == answer_ref
                    for card in context.get("peer_answer_previews", [])
                )
                names = {item["function"]["name"] for item in packet["tools"]}
                if "review_peer_answer" not in names:
                    return tool("request_capability", {
                        "tool_id": "review_peer_answer",
                    }, 10 + turn)
                return tool("review_peer_answer", {
                    "request_id": request_record["id"], "answer_id": answer_ref["id"],
                    "disposition": "answered", "reason": "The question was addressed.",
                }, 10 + turn)
            assert request_record["body"]["status"] == "answered"
            return answer("Final synthesis after the directed peer reply.", 20 + turn)
        raise AssertionError("Unexpected peer continuation")

    host = service(tmp_path, monkeypatch, transport)
    try:
        receipt = host.start(LiveStartRequest(
            request_id="peer-initial-assignment",
            question=(
                "Sage, choose and send Mxra a specific question about a synthetic "
                "comparison. Mxra, answer a specific question once Sage chooses it. "
                "Sage, review the reply before synthesis."
            ),
            agent_ids=["agent-synthesis", "agent-critique"],
        ))
        sage = host._control(receipt.run_id, "agent-synthesis")
        host._update_control(
            sage, phase="retry_at", retry_at=time.time() + 3600,
            waiting_reason="Fixture stages the earlier independent peer turn",
        )
        deadline = time.monotonic() + 10
        while host._control(receipt.run_id, "agent-critique")["body"]["phase"] != "done":
            host._drive_run(host._run(receipt.run_id))
            if errors := host._fixture_transport_errors:
                raise errors[0]
            if time.monotonic() >= deadline:
                raise AssertionError("Early independent contribution did not finish")
            time.sleep(.005)
        early = host._control(receipt.run_id, "agent-critique")["body"]["report_ref"]
        assert early is not None
        assert host.store.records("mail_request") == []
        sage = host._control(receipt.run_id, "agent-synthesis")
        mxra = host._control(receipt.run_id, "agent-critique")
        mission_id = host._run(receipt.run_id)["body"]["mission_id"]
        sent = host.mailbox.send_request(
            "peer-initial-question-send", mission_id=mission_id,
            request_id="peer-initial-question", message_id="peer-initial-message",
            requester_id=sage["body"]["actor_id"],
            recipient_id=mxra["body"]["actor_id"], question=question,
            expected_artifact="A directed methods reply",
            cause_ref=sage["body"]["proposal_ref"], payload={"question": question},
            task_ref=sage["body"]["proposal_ref"],
        )
        assert sent["status"] == "accepted"
        marked = host.mailbox.mark_delivered(
            "peer-initial-question-deliver", mission_id=mission_id,
            message_id="peer-initial-message",
        )
        assert marked["status"] == "accepted"
        deadline = time.monotonic() + 10
        while not host.store.records("mail_answer"):
            host._drive_run(host._run(receipt.run_id))
            if errors := host._fixture_transport_errors:
                raise errors[0]
            if time.monotonic() >= deadline:
                raise AssertionError("Directed peer answer was not saved")
            time.sleep(.005)
        host._update_control(
            host._control(receipt.run_id, "agent-synthesis"),
            phase="ready_model", retry_at=None, waiting_reason=None,
        )
        drain(host, receipt.run_id, limit=24)
        requests = host.store.records("mail_request")
        assert len(requests) == 1
        assert requests[0]["body"]["status"] == "answered"
        assert len(host.store.records("mail_answer")) == 1
        assert delivered and delivered[0]["id"] == requests[0]["id"]
        assert host.store.get(**early) is not None
        assert counts["Mxra"] == 2
        assert counts["Sage"] in {2, 3}
        assert host._run(receipt.run_id)["body"]["status"] == "completed"
    finally:
        host.close()
