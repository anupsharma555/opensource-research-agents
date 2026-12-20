"""Joined virtual-time recovery of a waiting branch and an unaffected sibling."""

from collections import Counter
from pathlib import Path

from ora.agents import AgentRegistry
from ora.coordination.board import ProposalBoard, ref
from ora.coordination.capacity import CapacityPolicy, CapacityScheduler, QuotaLimit
from ora.coordination.mailbox import PeerMailbox
from ora.state import StateStore

ROOT = Path(__file__).resolve().parents[2]
MISSION = "synthetic-long-run"


def test_peer_answer_and_quota_timer_survive_restart_while_sibling_completes(tmp_path):
    now = [1000.0]

    def clock():
        return now[0]

    policy = CapacityPolicy(
        permits={"model": 2, "retrieval": 1, "compute": 1},
        quotas={
            "limited": QuotaLimit(60, requests=10, tokens=100),
            "healthy": QuotaLimit(60, requests=10, tokens=100),
        },
    )

    def reopen():
        store = StateStore(tmp_path, clock=clock)
        return store, CapacityScheduler(store, policy), PeerMailbox(store)

    store, capacity, mail = reopen()
    registry = AgentRegistry(store, ROOT)
    requester, recipient = [
        registry.register(
            f"register-{index}",
            mission_id=MISSION,
            run_id="synthetic-run",
            role_id="evidence_preparation_synthesis",
            display_name=f"Synthetic peer {index}",
        )["id"]
        for index in range(2)
    ]
    proposal = ProposalBoard(store).propose(
        "propose",
        mission_id=MISSION,
        proposal_id="methods",
        actor_id=requester,
        objective="Inspect a synthetic comparator",
        expected_artifact="Methods note",
        next_action="Ask a peer",
    )["proposal_ref"]
    opened = mail.send_request(
        "ask",
        mission_id=MISSION,
        request_id="peer-check",
        message_id="peer-message",
        requester_id=requester,
        recipient_id=recipient,
        question="Does the synthetic outcome have a comparator?",
        expected_artifact="Methods note",
        cause_ref=proposal,
        task_ref=proposal,
        payload={"synthetic": True},
    )
    assert opened["status"] == "accepted"
    capacity.enqueue(
        "waiting-model",
        task_id="waiting-task",
        lane="waiting",
        kind="model",
        mission_id=MISSION,
        quota_scopes=("limited",),
        estimated_tokens=3,
    )
    first = capacity.admit("old-host", "model", mission_id=MISSION)
    assert first["operation_id"] == "waiting-model"
    capacity.dispatched("waiting-model", "old-host", first["generation"])

    now[0] = 1002.0
    waiting = capacity.rate_limited(
        "waiting-model",
        "old-host",
        first["generation"],
        scope="limited",
        retry_after=20,
    )
    assert waiting["phase"] == "waiting"
    assert waiting["wake_at"] == 1022.0
    assert waiting["attempts"][0]["usage_known"] is False
    assert waiting["attempts"][0]["charged_tokens"] == 3
    assert (
        mail.mark_delivered("deliver", mission_id=MISSION, message_id="peer-message")["status"]
        == "accepted"
    )

    # A new process can continue an independent quota domain during both waits.
    now[0] = 1005.0
    store, capacity, mail = reopen()
    capacity.enqueue(
        "sibling-model",
        task_id="sibling-task",
        lane="sibling",
        kind="model",
        mission_id=MISSION,
        quota_scopes=("healthy",),
        estimated_tokens=4,
    )
    sibling = capacity.admit("new-host", "model", mission_id=MISSION)
    assert sibling["operation_id"] == "sibling-model"
    capacity.dispatched("sibling-model", "new-host", sibling["generation"])
    now[0] = 1007.0
    completed = capacity.settle(
        "sibling-model",
        "new-host",
        sibling["generation"],
        used_tokens=2,
        outcome="completed",
    )
    assert completed["phase"] == "completed"
    assert completed["active_seconds"] == 2
    assert completed["attempts"][0]["charged_tokens"] == 2
    assert capacity.due() == []

    # An answer saved after the requester started waiting is durable but is not
    # a scientific review or proof that a model saw its content.
    now[0] = 1010.0
    artifact = ref(
        store.transact(
            "save-answer",
            {},
            lambda tx: tx.put(
                "artifact",
                "methods-answer",
                {
                    "mission_id": MISSION,
                    "synthetic": True,
                    "body": "The fixture has no comparator.",
                },
            ),
            mission_id=MISSION,
        )
    )
    answer = mail.record_answer(
        "answer",
        mission_id=MISSION,
        request_id="peer-check",
        answer_id="peer-answer",
        responder_id=recipient,
        artifact_ref=artifact,
    )
    assert answer["status"] == "accepted"
    assert mail.request_view("peer-check")["status"] == "awaiting_review"

    now[0] = 1021.0
    store, capacity, mail = reopen()
    assert capacity.due() == []
    assert (
        mail.send_request(
            "ask",
            mission_id=MISSION,
            request_id="peer-check",
            message_id="peer-message",
            requester_id=requester,
            recipient_id=recipient,
            question="Does the synthetic outcome have a comparator?",
            expected_artifact="Methods note",
            cause_ref=proposal,
            task_ref=proposal,
            payload={"synthetic": True},
        )
        == opened
    )
    assert (
        mail.mark_delivered("deliver-again", mission_id=MISSION, message_id="peer-message")[
            "status"
        ]
        == "accepted"
    )
    assert (
        mail.record_answer(
            "answer",
            mission_id=MISSION,
            request_id="peer-check",
            answer_id="peer-answer",
            responder_id=recipient,
            artifact_ref=artifact,
        )
        == answer
    )
    assert len(store.records("mail_answer")) == 1
    assert len(mail.pending_outbox(MISSION)) == 0

    now[0] = 1022.0
    assert capacity.due() == ["waiting-model"]
    assert capacity.due() == ["waiting-model"]
    retried = capacity.admit("new-host", "model", mission_id=MISSION)
    assert retried["operation_id"] == "waiting-model"
    assert retried["provider_wait_seconds"] == 20
    assert retried["quota_wait_seconds"] == 0
    assert retried["active_seconds"] == 2
    assert len(retried["attempts"]) == 1
    capacity.dispatched("waiting-model", "new-host", retried["generation"])
    now[0] = 1025.0
    finished = capacity.settle(
        "waiting-model",
        "new-host",
        retried["generation"],
        used_tokens=1,
        outcome="completed",
    )
    assert finished["active_seconds"] == 5
    assert finished["provider_wait_seconds"] == 20
    assert finished["quota_wait_seconds"] == 0
    assert [attempt["charged_tokens"] for attempt in finished["attempts"]] == [3, 1]
    assert [attempt["usage_known"] for attempt in finished["attempts"]] == [False, True]
    assert clock() - finished["submitted_at"] == 25
    assert (
        capacity.settle(
            "waiting-model",
            "new-host",
            retried["generation"],
            used_tokens=1,
            outcome="completed",
        )
        == finished
    )

    store, capacity, mail = reopen()
    assert capacity.due() == []
    assert capacity.get("sibling-model") == completed
    assert capacity.get("waiting-model") == finished
    assert mail.request_view("peer-check")["status"] == "awaiting_review"
    events = Counter(event["type"] for event in store.events(MISSION))
    assert events["peer_request_opened"] == 1
    assert events["peer_message_delivered"] == 1
    assert events["peer_answer_submitted"] == 1
