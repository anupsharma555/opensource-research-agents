"""Deferred board-action failures reach the next peer without leaking foreign work."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.state import StateConflict, StateError
from tests.mission.test_service import answer, drain, service, tool


def _tool_result(packet: dict, name: str) -> dict:
    return json.loads(next(
        message["content"] for message in reversed(packet["messages"])
        if message["role"] == "tool" and message.get("name") == name
    ))


def test_stale_same_run_proposal_gives_safe_current_ref_in_next_input(
    tmp_path, monkeypatch,
) -> None:
    packets = []
    proposal_id = "synthetic-alternative"

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "revise_work"}, step)
        if step == 2:
            return tool("revise_work", {
                "proposal_id": proposal_id, "proposal_version": 1,
                "reason": "Check the current alternative",
            }, step)
        assert step == 3
        result = _tool_result(packet, "revise_work")
        assert result["status"] == "rejected"
        assert result["code"] == "stale_proposal_version"
        assert result["field"] == "proposal_version"
        assert result["effect"] == "none"
        assert result["external_action"] == "none"
        assert result["current_proposal_ref"] == {
            "kind": "board_proposal", "id": proposal_id, "version": 2,
        }
        assert "current proposal" in result["next_action"]
        return answer("The current alternative version was inspected.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="deferred-stale-proposal-feedback",
            question="Review a synthetic alternative branch.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        mission_id = control["body"]["mission_id"]
        actor_id = control["body"]["actor_id"]
        created = host.board.propose(
            "synthetic-alternative-create", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id,
            objective="Check an alternative explanation",
            expected_artifact="A bounded appraisal",
            next_action="Inspect the alternative",
            prerequisite_refs=[ref(control)],
        )
        assert created["status"] == "accepted"
        revised = host.board.revise(
            "synthetic-alternative-current", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id, expected_version=1,
            reason="New context arrived",
        )
        assert revised["proposal_ref"]["version"] == 2
        drain(host, run.run_id)
        assert len(packets) == 3
        assert host.store.get("board_proposal", proposal_id)["version"] == 2
    finally:
        host.close()


def test_saved_rejection_replays_exact_feedback_after_board_head_changes(
    tmp_path, monkeypatch,
) -> None:
    packets = []
    proposal_id = "synthetic-replay-alternative"

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "revise_work"}, step)
        if step == 2:
            return tool("revise_work", {
                "proposal_id": proposal_id, "proposal_version": 1,
                "reason": "Review the saved alternative",
            }, step)
        assert step == 3
        result = _tool_result(packet, "revise_work")
        assert result["code"] == "stale_proposal_version"
        assert result["current_proposal_ref"]["version"] == 2
        assert host.store.get("board_proposal", proposal_id)["version"] == 3
        return answer("Saved rejection was replayed without changing it.", step)

    host = service(tmp_path, monkeypatch, transport)
    original_finish = host._finish_attempt
    crashed = False

    def crash_after_result(control, *args, **kwargs):
        nonlocal crashed
        if (not crashed
                and (control["body"].get("tool_call") or {}).get("name")
                == "revise_work"):
            crashed = True
            raise StateError("Synthetic stop after saved tool result")
        return original_finish(control, *args, **kwargs)

    try:
        run = host.start(LiveStartRequest(
            request_id="deferred-result-replay-after-stale-head",
            question="Review a synthetic alternative with replay-safe feedback.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        mission_id = control["body"]["mission_id"]
        actor_id = control["body"]["actor_id"]
        created = host.board.propose(
            "synthetic-replay-create", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id,
            objective="Check a saved alternative", expected_artifact="A short note",
            next_action="Inspect the alternative", prerequisite_refs=[ref(control)],
        )
        assert created["status"] == "accepted"
        revised = host.board.revise(
            "synthetic-replay-v2", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id, expected_version=1,
            reason="Make v2 current",
        )
        assert revised["proposal_ref"]["version"] == 2
        monkeypatch.setattr(host, "_finish_attempt", crash_after_result)
        for _ in range(30):
            try:
                host._drive_run(host._run(run.run_id))
            except StateError:
                pass
            if crashed:
                break
        assert crashed
        current = host._control(run.run_id, "agent-synthesis")
        saved = host.store.get(
            "context_tool_result", f"tool-result:{current['body']['response_ref']['id']}",
        )
        assert saved is not None
        saved_blob = host.store.read_blob(saved["body"]["blob"]["sha256"])
        revised_again = host.board.revise(
            "synthetic-replay-v3", mission_id=mission_id,
            proposal_id=proposal_id, actor_id=actor_id, expected_version=2,
            reason="Advance after the tool result was saved",
        )
        assert revised_again["proposal_ref"]["version"] == 3
        monkeypatch.setattr(host, "_finish_attempt", original_finish)
        host._advance_tool(current, host._work_for(current))
        drain(host, run.run_id)
        assert len(packets) == 3
        replayed = host.store.get("context_tool_result", saved["id"])
        assert replayed == saved
        assert host.store.read_blob(replayed["body"]["blob"]["sha256"]) == saved_blob
    finally:
        host.close()


def test_foreign_proposal_rejection_does_not_reveal_current_ref(
    tmp_path, monkeypatch,
) -> None:
    packets = []
    phase = "foreign"
    foreign_id = "private-foreign-proposal"

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        if phase == "foreign":
            return answer("Foreign synthetic task completed.", 1)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "revise_work"}, step)
        if step == 2:
            return tool("revise_work", {
                "proposal_id": foreign_id, "proposal_version": 1,
                "reason": "Attempt to revise another mission",
            }, step)
        assert step == 3
        result = _tool_result(packet, "revise_work")
        assert result["status"] == "rejected"
        assert result["effect"] == "unknown"
        assert "current_proposal_ref" not in result
        assert foreign_id not in json.dumps(result)
        return answer("Foreign work was not inspected.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        first = host.start(LiveStartRequest(
            request_id="deferred-foreign-owner",
            question="Complete a separate synthetic task.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, first.run_id)
        control = host._control(first.run_id, "agent-synthesis")
        created = host.board.propose(
            "foreign-proposal-create",
            mission_id=control["body"]["mission_id"],
            proposal_id=foreign_id, actor_id=control["body"]["actor_id"],
            objective="Private synthetic work", expected_artifact="Private note",
            next_action="Keep in first mission", prerequisite_refs=[ref(control)],
        )
        assert created["status"] == "accepted"
        phase = "current"
        second = host.start(LiveStartRequest(
            request_id="deferred-foreign-caller",
            question="Review only this current synthetic task.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, second.run_id)
        assert len(packets) == 3
        assert host.store.get("board_proposal", foreign_id)["version"] == 1
    finally:
        host.close()


def test_same_run_other_peer_proposal_does_not_leak_current_version(
    tmp_path, monkeypatch,
) -> None:
    packets = []
    target_id = "other-peer-private-work"

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "revise_work"}, step)
        if step == 2:
            return tool("revise_work", {
                "proposal_id": target_id, "proposal_version": 1,
                "reason": "Attempt to revise another peer's work",
            }, step)
        assert step == 3
        result = _tool_result(packet, "revise_work")
        assert result["status"] == "rejected"
        assert result["effect"] == "unknown"
        assert "current_proposal_ref" not in result
        assert "current_proposal_status" not in result
        assert target_id not in json.dumps(result)
        return answer("Other peer work was not disclosed.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="deferred-same-run-other-peer",
            question="Review only my synthetic task.",
            agent_ids=["agent-synthesis"],
        ))
        owner = host._control(run.run_id, "agent-synthesis")
        mission_id = owner["body"]["mission_id"]
        peer = host.registry.register(
            "synthetic-other-peer", mission_id=mission_id, run_id=run.run_id,
            role_id=host.role_choices["agent-critique"][1],
            display_name="Synthetic Other Peer",
        )
        target = host.board.propose(
            "other-peer-private-work-create", mission_id=mission_id,
            proposal_id=target_id, actor_id=peer["id"],
            objective="Peer-only next step", expected_artifact="Private peer note",
            next_action="Keep with peer", prerequisite_refs=[ref(owner)],
        )
        assert target["status"] == "accepted"
        updated = host.board.revise(
            "other-peer-private-work-current", mission_id=mission_id,
            proposal_id=target_id, actor_id=peer["id"], expected_version=1,
            reason="Peer revised its own plan",
        )
        assert updated["proposal_ref"]["version"] == 2
        drain(host, run.run_id)
        assert len(packets) == 3
        assert host.store.get("board_proposal", target_id)["version"] == 2
    finally:
        host.close()


def test_changed_replay_feedback_preserves_prior_operation_and_next_input(
    tmp_path, monkeypatch,
) -> None:
    packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "propose_work"}, step)
        if step == 2:
            return tool("propose_work", {
                "objective": "Check an alternative",
                "expected_artifact": "A synthetic note",
                "next_action": "Inspect a source", "deferred": False,
            }, step)
        assert step == 3
        result = _tool_result(packet, "propose_work")
        assert result["status"] == "rejected"
        assert result["code"] == "changed_replay"
        assert result["field"] == "operation"
        assert result["effect"] == "unknown"
        assert result["prior_operation_exists"] is True
        assert "do not submit changed arguments" in result["next_action"]
        return answer("The prior operation was not replayed.", step)

    host = service(tmp_path, monkeypatch, transport)
    original_apply = host._apply_work_action

    def changed_replay(control, work, pending):
        operation_id = f"mission-agent-action:{work['id']}"
        host.store.transact(operation_id, {"prior": True},
                            lambda _tx: {"prior_result": "preserved"},
                            mission_id=control["body"]["mission_id"])
        raise StateConflict("Operation ID was already used with different inputs")

    monkeypatch.setattr(host, "_apply_work_action", changed_replay)
    try:
        run = host.start(LiveStartRequest(
            request_id="deferred-changed-replay-feedback",
            question="Check a synthetic alternative without replay.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id)
        assert len(packets) == 3
        assert not host.store.records("board_invitation")
        assert not any(item["id"].startswith("agent-proposal-")
                       for item in host.store.records("board_proposal"))
    finally:
        monkeypatch.setattr(host, "_apply_work_action", original_apply)
        host.close()


@pytest.mark.parametrize("failure", ["closed_proposal", "unavailable_recipient"])
def test_invite_error_guides_current_work_without_saving_offer(
    tmp_path, monkeypatch, failure,
) -> None:
    packets = []
    selected = {}

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "invite_peer"}, step)
        if step == 2:
            return tool("invite_peer", {
                "proposal_id": selected["id"], "proposal_version": 1,
                "recipient_alias": selected["recipient"],
                "objective": "Check a synthetic interpretation",
                "expected_artifact": "A bounded peer note",
            }, step)
        assert step == 3
        result = _tool_result(packet, "invite_peer")
        assert result["status"] == "rejected"
        assert result["code"] == failure
        assert result["effect"] == "none"
        assert result["external_action"] == "none"
        assert result["field"] == (
            "proposal_id" if failure == "closed_proposal" else "recipient_alias"
        )
        assert result["current_proposal_ref"]["id"] == selected["id"]
        return answer("The rejected invitation did not save an offer.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id=f"deferred-invite-{failure}",
            question="Check this synthetic peer route.",
            agent_ids=["agent-synthesis"],
        ))
        control = host._control(run.run_id, "agent-synthesis")
        selected["id"] = control["body"]["task_id"]
        selected["recipient"] = "agent-critique"
        if failure == "closed_proposal":
            created = host.board.propose(
                "deferred-invite-closed-proposal",
                mission_id=control["body"]["mission_id"],
                proposal_id="synthetic-deferred-invite",
                actor_id=control["body"]["actor_id"],
                objective="A deferred synthetic branch",
                expected_artifact="A future note",
                next_action="Wait", status="deferred",
                prerequisite_refs=[ref(control)],
            )
            assert created["status"] == "accepted"
            selected["id"] = created["proposal_ref"]["id"]
        else:
            selected["recipient"] = "unconfigured-role"
        drain(host, run.run_id)
        assert len(packets) == 3
        assert not host.store.records("board_invitation")
    finally:
        host.close()


def test_partial_saved_invitation_does_not_claim_no_effect_or_replay(
    tmp_path, monkeypatch,
) -> None:
    packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {"tool_id": "invite_peer"}, step)
        if step == 2:
            control = host._control(run.run_id, "agent-synthesis")
            return tool("invite_peer", {
                "proposal_id": control["body"]["task_id"],
                "proposal_version": 1, "recipient_alias": "agent-critique",
                "objective": "Check a synthetic statement",
                "expected_artifact": "A short peer note",
            }, step)
        assert step == 3
        result = _tool_result(packet, "invite_peer")
        assert result["status"] == "rejected"
        assert result["effect"] == "unknown"
        assert result["prior_operation_exists"] is True
        assert "do not blindly replay" in result["next_action"]
        return answer("The saved offer needs inspection, not replay.", step)

    host = service(tmp_path, monkeypatch, transport)

    def accepted_offer_then_local_failure(control, work, _pending):
        actor = host.registry.register(
            "synthetic-partial-invitee",
            mission_id=control["body"]["mission_id"],
            run_id=control["body"]["run_id"],
            role_id=host.role_choices["agent-critique"][1],
            display_name="Synthetic Invited Peer",
        )
        result = host.board.invite(
            f"mission-agent-action:{work['id']}",
            mission_id=control["body"]["mission_id"],
            invitation_id="synthetic-partial-offer",
            proposal_id=control["body"]["task_id"],
            sender_id=control["body"]["actor_id"],
            recipient_id=actor["id"],
            objective="Check a synthetic statement",
            expected_artifact="A short peer note",
            prerequisite_refs=[ref(control)],
        )
        assert result["status"] == "accepted"
        raise StateError("Synthetic activation failure after accepted offer")

    monkeypatch.setattr(host, "_apply_work_action", accepted_offer_then_local_failure)
    try:
        run = host.start(LiveStartRequest(
            request_id="deferred-partial-invitation-feedback",
            question="Ask a peer for a synthetic check.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id)
        assert len(packets) == 3
        offers = host.store.records("board_invitation")
        assert len(offers) == 1
        assert offers[0]["id"] == "synthetic-partial-offer"
    finally:
        host.close()


def test_stale_optional_decision_points_to_current_scoped_list(
    tmp_path, monkeypatch,
) -> None:
    packets = []
    selected = {}

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        if step == 1:
            return tool("request_capability", {
                "tool_id": "propose_scope_completion",
            }, step)
        if step == 2:
            return tool("propose_scope_completion", {
                "reason": "The optional branch was already deferred",
                "decisions": [{
                    "control_id": selected["id"],
                    "control_version": selected["version"],
                    "disposition": "continue",
                }],
            }, step)
        assert step == 3
        result = _tool_result(packet, "propose_scope_completion")
        assert result["status"] == "rejected"
        assert result["code"] == "stale_optional_work"
        assert result["field"] == "decisions"
        assert result["effect"] == "none"
        assert "list_optional_work" in result["next_action"]
        assert selected["id"] not in json.dumps(result)
        return answer("Optional work was not silently decided.", step)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="deferred-stale-optional-work-feedback",
            question="Make a bounded synthetic scope decision.",
            agent_ids=["agent-synthesis"],
        ))
        owner = host._control(run.run_id, "agent-synthesis")
        optional = host.work.propose(
            "synthetic-optional-before-stale-decision",
            run_ref=ref(host._run(run.run_id)),
            actor_id=owner["body"]["actor_id"],
            source_control_ref=ref(owner),
            proposal_id="synthetic-optional-decision",
            objective="Check an optional explanation",
            expected_artifact="Optional note",
            next_action="Inspect later", deferred=False,
        )
        assert optional["status"] == "accepted"
        old = optional["control_ref"]
        selected.update(id=old["id"], version=old["version"])
        host.work._set_control(
            host.store.get(**old), phase="deferred", scope_status="deferred",
        )
        drain(host, run.run_id)
        assert len(packets) == 3
        assert not host.store.records("mission_scope_disposition")
    finally:
        host.close()
