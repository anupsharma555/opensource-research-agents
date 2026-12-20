"""Keep model-facing task guidance current after an exact peer review."""

from __future__ import annotations

import json

import pytest

from ora.coordination.board import ref
from tests.mission.test_peer_reactivation_replay import (
    REASON,
    _complete_sage,
    _fixture,
)
from tests.mission.test_service import service

GENERIC = "Review current peer request and saved evidence"
REVIEWED = "Peer review complete; continue current work."


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("awaiting_review", GENERIC),
        ("partly_answered", GENERIC),
        ("answered", REVIEWED),
        ("another_outbound_open", GENERIC),
        ("incoming_open", GENERIC),
        ("custom_next_action", "Investigate a separate synthetic uncertainty"),
        ("peer_authored_generic", GENERIC),
    ],
)
def test_reactivation_guidance_follows_current_request_state(
    tmp_path, monkeypatch, case: str, expected: str,
) -> None:
    def no_model(*_args, **_kwargs):
        raise AssertionError("Context projection test must not call a provider")

    host = service(tmp_path, monkeypatch, no_model)
    try:
        run_id, cause = _fixture(host)
        done = _complete_sage(host, run_id, "complete-before-review")
        assert host._reactivate(done, cause, REASON)
        sage = host._control(run_id, "agent-synthesis")
        mxra = host._control(run_id, "agent-critique")
        mission_id = sage["body"]["mission_id"]
        request = host.store.get("mail_request", cause["id"])
        answer_id = request["body"]["answer_refs"][0]["id"]

        if case not in {"awaiting_review"}:
            disposition = "partly_answered" if case == "partly_answered" else "answered"
            reviewed = host.mailbox.review_answer(
                f"review-{case}", mission_id=mission_id,
                request_id=request["id"], reviewer_id=sage["body"]["actor_id"],
                answer_id=answer_id, disposition=disposition,
                reason="A synthetic source check was assessed.",
            )
            assert reviewed["status"] == "accepted"
        if case == "another_outbound_open":
            sent = host.mailbox.send_request(
                "second-outbound", mission_id=mission_id,
                request_id="second-outbound", message_id="second-outbound-message",
                requester_id=sage["body"]["actor_id"],
                recipient_id=mxra["body"]["actor_id"],
                question="Check another synthetic limit.",
                expected_artifact="A second check",
                cause_ref=sage["body"]["proposal_ref"],
                payload={"question": "Check another synthetic limit."},
                task_ref=sage["body"]["proposal_ref"],
            )
            assert sent["status"] == "accepted"
        if case == "incoming_open":
            sent = host.mailbox.send_request(
                "incoming-after-review", mission_id=mission_id,
                request_id="incoming-after-review", message_id="incoming-message",
                requester_id=mxra["body"]["actor_id"],
                recipient_id=sage["body"]["actor_id"],
                question="Can you check another synthetic limit?",
                expected_artifact="A reply",
                cause_ref=mxra["body"]["proposal_ref"],
                payload={"question": "Can you check another synthetic limit?"},
                task_ref=mxra["body"]["proposal_ref"],
            )
            assert sent["status"] == "accepted"
            host.mailbox.mark_delivered(
                "deliver-incoming-after-review", mission_id=mission_id,
                message_id="incoming-message",
            )
        if case in {"custom_next_action", "peer_authored_generic"}:
            proposal = host.store.get("board_proposal", sage["body"]["task_id"])
            chosen = expected if case == "custom_next_action" else GENERIC
            revised = host.board.revise(
                f"peer-chosen-next-action-{case}", mission_id=mission_id,
                proposal_id=proposal["id"], actor_id=sage["body"]["actor_id"],
                expected_version=proposal["version"],
                reason="Peer selected a further step", next_action=chosen,
                status="open", evidence_refs=[],
            )
            assert revised["status"] == "accepted"
            host._update_control(sage, proposal_ref=revised["proposal_ref"])
            sage = host._control(run_id, "agent-synthesis")

        config = host._configuration(sage, [])
        call = host.store.transact(
            f"context-call-{case}", {},
            lambda tx: ref(tx.put("agent_call", f"context-call-{case}", {
                "mission_id": mission_id,
                "instance_id": sage["body"]["actor_id"],
                "task_id": sage["body"]["task_id"],
                "configuration_id": config["id"],
                "configuration_sha256": config["body"]["configuration_sha256"],
                "model_id": config["body"]["model_id"],
                "settings": config["body"]["settings"],
                "reasoning_settings": config["body"]["reasoning_settings"],
                "permitted_tools": [], "exposed_tools": [],
            })), mission_id=mission_id,
        )
        task = host.store.get("board_proposal", sage["body"]["task_id"])
        pack = host.context.assemble(call, ref(task), control_ref=ref(sage))
        index = json.loads(pack.messages[-1]["content"])
        assert index["task"]["next_action"] == expected
        assert host.store.get("board_proposal", task["id"])["body"]["next_action"] == (
            expected if case == "custom_next_action" else GENERIC
        )
    finally:
        host.close()
