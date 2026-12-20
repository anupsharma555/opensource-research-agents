"""An invited peer's accepted report does not close its requester's task."""

from __future__ import annotations

import json
import time

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from tests.mission.test_service import revoke_source, service, tool


def _drive_until(host, run_id: str, predicate) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        host._drive_run(host._run(run_id))
        if errors := host._fixture_transport_errors:
            raise errors[0]
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError("Invited contribution did not reach its saved boundary")


def _staged_contribution(tmp_path, monkeypatch, *, legacy: bool = False):
    requests = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        identity = next(part for part in packet["messages"][0]["content"].split("\n\n")
                        if part.startswith("You are "))
        role = "Mxra" if identity.startswith("You are Mxra") else "Sage"
        requests.append(role)
        return tool("publish_result", {
            "title": f"{role} result", "text": f"Synthetic {role} contribution.",
            "citations": [], "limitations": ["Synthetic fixture"],
        }, len(requests))

    host = service(tmp_path, monkeypatch, transport)
    run = host.start(LiveStartRequest(
            request_id="invited-report-branch-scope",
            question="Ask a peer to check a synthetic claim, then prepare a result.",
            evidence_text="Synthetic source: the two groups were measured at different times.",
            agent_ids=["agent-synthesis"],
            required_agent_ids=["agent-synthesis"],
    ))
    try:
        sage = host._control(run.run_id, "agent-synthesis")
        original_proposal = sage["body"]["proposal_ref"]
        assert host._schedule_model(sage)
        sage = host._control(run.run_id, "agent-synthesis")
        assert sage["body"]["phase"] == "pending_model"
        pending_work = host._work_for(sage)
        pending_intent = host.store.get(
            "model_request_intent",
            f"model-intent:{sage['body']['call_ref']['id']}:1",
        )
        assert pending_work is not None and pending_intent is not None
        invited = host.work.invite(
            "invite-synthetic-peer", run_ref=ref(host._run(run.run_id)),
            actor_id=sage["body"]["actor_id"], source_control_ref=ref(sage),
            proposal_ref=original_proposal, recipient_alias="agent-critique",
            objective="Independently check the synthetic claim",
            expected_artifact="Short independent note",
            invitation_id="synthetic-invitation",
        )
        assert invited["status"] == "accepted"
        review = host.store.get(**invited["review_control_ref"])
        accepted = host.work.respond_invitation(
            "accept-synthetic-invitation", run_ref=ref(host._run(run.run_id)),
            recipient_id=review["body"]["actor_id"],
            review_control_ref=ref(review), invitation_ref=invited["invitation_ref"],
            decision="accepted",
        )
        assert accepted["status"] == "accepted"
        peer_id = accepted["work_control_ref"]["id"]
        if legacy:
            original_accept = host.board.accept_result

            def old_completion(*args, **kwargs):
                if kwargs.get("outcome_id", "").startswith("direct-outcome-"):
                    kwargs["complete_task"] = True
                return original_accept(*args, **kwargs)

            host.board.accept_result = old_completion
        # Hold only the already prepared requester call in this diagnostic so
        # the invited peer can publish first; the saved work remains untouched.
        original_prepare = host.executor._prepare
        host.executor._prepare = lambda mission_id: {
            key: spec for key, spec in original_prepare(mission_id).items()
            if spec.actor_id != sage["body"]["actor_id"]
        }
        _drive_until(host, run.run_id, lambda: (
            host.store.get("mission_task_control", peer_id)["body"]["phase"] == "done"
        ))
        peer = host.store.get("mission_task_control", peer_id)
        peer_report = peer["body"]["report_ref"]
        outcome = next(item for item in host.store.records("board_outcome")
                       if peer_report in item["body"].get("result_refs", []))
        return host, run, sage, original_proposal, pending_work, pending_intent, peer, outcome, requests, transport
    except Exception:
        host.close()
        raise


def test_invited_report_preserves_required_task_and_pending_work_across_restart(
    tmp_path, monkeypatch,
) -> None:
    (host, run, _sage, original_proposal, pending_work, pending_intent,
     peer, outcome, requests, transport) = _staged_contribution(tmp_path, monkeypatch)
    peer_report = peer["body"]["report_ref"]
    try:
        # The report has an accepted board outcome, while the shared proposal
        # and the requester's exact proposal version remain open.
        assert outcome["body"]["completes_task"] is False
        assert host.store.get("board_proposal", original_proposal["id"]) == host.store.get(
            **original_proposal
        )
        assert host.store.get("executor_work", pending_work["id"]) == pending_work
        assert host.store.get("model_request_intent", pending_intent["id"]) == pending_intent
        assert host._accepted_contributor_refs(
            host._control(run.run_id, "agent-synthesis"),
            host.store.get(**original_proposal),
        ) == (peer_report,)
        assert host._accepted_contributor_refs(peer, host.store.get(**original_proposal)) == ()
        unrelated = next(item for item in host.store.records("board_proposal")
                         if item["id"] != original_proposal["id"])
        assert host._accepted_contributor_refs(
            host._control(run.run_id, "agent-synthesis"), unrelated,
        ) == ()
        assert host._complete_direct(peer, peer_report, original_proposal)
        assert host.store.get("board_outcome", outcome["id"]) == outcome
        assert host._run(run.run_id)["body"]["status"] == "active"
        assert requests == ["Mxra"]
    finally:
        host.close()

    resumed = service(tmp_path, monkeypatch, transport)
    try:
        _drive_until(resumed, run.run_id, lambda: (
            resumed._control(run.run_id, "agent-synthesis")["body"]["phase"] == "done"
        ))
        assert requests == ["Mxra", "Sage"]
        assert resumed.store.get("board_outcome", outcome["id"]) == outcome
        assert resumed.store.get(**peer_report) is not None
        assert resumed._run(run.run_id)["body"]["status"] == "completed"
    finally:
        resumed.close()


def test_reinvited_peer_keeps_actor_and_prior_accepted_report_unchanged(
    tmp_path, monkeypatch,
) -> None:
    (host, run, _sage, proposal, _pending_work, _pending_intent,
     peer, _outcome, _requests, _transport) = _staged_contribution(
         tmp_path, monkeypatch,
     )
    try:
        sage = host._control(run.run_id, "agent-synthesis")
        offer = host.work.invite(
            "reinvite-synthetic-peer", run_ref=ref(host._run(run.run_id)),
            actor_id=sage["body"]["actor_id"], source_control_ref=ref(sage),
            proposal_ref=proposal, recipient_alias="agent-critique",
            objective="Check a distinct detail in the synthetic source",
            expected_artifact="Short follow-up note",
            invitation_id="second-synthetic-invitation",
        )
        assert offer["status"] == "accepted"
        assert offer["recipient_ref"]["id"] == peer["body"]["actor_id"]
        review = host.store.get(**offer["review_control_ref"])
        decided = host.work.respond_invitation(
            "accept-second-synthetic-invitation",
            run_ref=ref(host._run(run.run_id)),
            recipient_id=review["body"]["actor_id"],
            review_control_ref=ref(review),
            invitation_ref=offer["invitation_ref"], decision="accepted",
        )
        assert decided["status"] == "accepted"
        work = host.store.get(**decided["work_control_ref"])
        assert work["body"]["actor_id"] == peer["body"]["actor_id"]
        assert work["id"] != peer["id"]
        prior = host.store.get(**peer["body"]["report_ref"])
        assert host._schedule_model(work)
        work = host.store.get("mission_task_control", work["id"])
        call = host.store.get(**work["body"]["call_ref"])
        assert call["body"]["instance_id"] == peer["body"]["actor_id"]
        assert host.store.get(**peer["body"]["report_ref"]) == prior
    finally:
        host.close()


@pytest.mark.parametrize("blocked", [
    None, "dispatch_marker", "owner_done", "cancel_requested", "revoked_source",
])
def test_guarded_legacy_repair_preserves_peer_outcome_and_replans_only_unsent_owner(
    tmp_path, monkeypatch, blocked,
) -> None:
    (host, run, sage, original_proposal, pending_work, pending_intent,
     peer, outcome, requests, transport) = _staged_contribution(
         tmp_path, monkeypatch, legacy=True,
     )
    try:
        proposal = host.store.get("board_proposal", original_proposal["id"])
        assert proposal["version"] == original_proposal["version"] + 1
        assert proposal["body"]["status"] == "completed"
        assert proposal["body"]["outcome_ref"] == ref(outcome)
        assert outcome["body"]["completes_task"] is True
        if blocked == "dispatch_marker":
            host._save("model_dispatch_attempt", f"model-dispatch:{pending_intent['id']}",
                       {"status": "attempted"}, mission_id=sage["body"]["mission_id"],
                       operation_id="synthetic-dispatched-marker")
        if blocked == "owner_done":
            host._update_control(host._control(run.run_id, "agent-synthesis"), phase="done")
        if blocked == "cancel_requested":
            spec = host.executor._spec_from(pending_work)
            capacity_id = host.executor._capacity_id(spec)
            capacity = host.store.get("capacity_operation", capacity_id)
            host.store.transact(
                "fixture-cancel-pending-capacity", {"capacity_id": capacity_id},
                lambda tx: tx.put(
                    "capacity_operation", capacity_id,
                    {**capacity["body"], "cancel_requested": True},
                    expected_version=capacity["version"],
                ), mission_id=sage["body"]["mission_id"],
            )
        if blocked == "revoked_source":
            revoke_source(host, sage["body"]["source_refs"][0],
                          sage["body"]["mission_id"])
            assert host._accepted_contributor_refs(
                host._control(run.run_id, "agent-synthesis"), proposal,
            ) == ()
        kwargs = {
            "operation_id": "repair-legacy-shared-proposal",
            "run_id": run.run_id,
            "owner_control_id": sage["id"],
            "outcome_ref": ref(outcome),
            "intent_ref": ref(pending_intent),
        }
        if blocked:
            with pytest.raises(ValueError, match="guarded repair|external effect|source"):
                host._repair_legacy_contributor_completion(**kwargs)
            assert host.store.get("board_proposal", proposal["id"]) == proposal
            assert host.store.get("executor_work", pending_work["id"]) == pending_work
            return
        repaired = host._repair_legacy_contributor_completion(**kwargs)
        assert repaired["status"] == "repaired"
        assert host._repair_legacy_contributor_completion(**kwargs) == repaired
        reopened = host.store.get("board_proposal", proposal["id"])
        assert reopened["version"] == proposal["version"] + 1
        assert reopened["body"]["status"] == "open"
        assert reopened["body"]["outcome_ref"] == ref(outcome)
        assert host.store.get("board_outcome", outcome["id"]) == outcome
        assert host.store.get("executor_work", pending_work["id"])["body"][
            "phase"] == "superseded"
        assert host.store.get("model_request_intent", pending_intent["id"]) == pending_intent
        assert host.store.get("model_dispatch_attempt", f"model-dispatch:{pending_intent['id']}") is None
        assert host._control(run.run_id, "agent-synthesis")["body"]["phase"] == "ready_model"
        assert requests == ["Mxra"]
    finally:
        host.close()
    if blocked:
        return
    resumed = service(tmp_path, monkeypatch, transport)
    try:
        _drive_until(resumed, run.run_id, lambda: (
            resumed._control(run.run_id, "agent-synthesis")["body"]["phase"] == "done"
        ))
        assert requests == ["Mxra", "Sage"]
        assert resumed.store.get("board_outcome", outcome["id"]) == outcome
        assert resumed.store.get("model_request_intent", pending_intent["id"]) == pending_intent
        assert resumed._run(run.run_id)["body"]["status"] == "completed"
    finally:
        resumed.close()
