"""Optional model-led work remains authenticated, versioned and non-blocking."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from ora.agents import AgentRegistry
from ora.coordination.board import ProposalBoard, ref
from ora.mission.work import MissionWork, WorkError
from ora.state import StateConflict, StateStore

ROOT = Path(__file__).resolve().parents[2]
ROLES = {
    "agent-synthesis": ("Sage", "evidence_preparation_synthesis"),
    "agent-critique": ("Mira", "independent_methods_reviewer_critic"),
}


def setup(tmp_path):
    store = StateStore(tmp_path)
    mission_id, run_id = "synthetic-mission", "synthetic-run"
    run_body = {
        "schema": "ora.mission_run.v1",
        "mission_id": mission_id,
        "run_id": run_id,
        "agent_ids": ["agent-synthesis"],
        "status": "active",
    }
    run_ref = store.transact(
        "synthetic-run-init",
        run_body,
        lambda tx: ref(tx.put("mission_run", run_id, run_body)),
        mission_id=mission_id,
    )
    registry = AgentRegistry(store, ROOT)
    actor = registry.register(
        "synthetic-actor",
        mission_id=mission_id,
        run_id=run_id,
        role_id="evidence_preparation_synthesis",
        display_name="Sage",
    )
    board = ProposalBoard(store)
    root = board.propose(
        "synthetic-root",
        mission_id=mission_id,
        proposal_id="root-task",
        actor_id=actor["id"],
        objective="Compare interpretations",
        expected_artifact="Supported contribution",
        next_action="Inspect evidence",
    )
    assert root["status"] == "accepted"
    control_body = {
        "schema": "ora.mission_task.v1",
        "mission_id": mission_id,
        "run_id": run_id,
        "alias": "agent-synthesis",
        "actor_id": actor["id"],
        "task_id": "root-task",
        "proposal_ref": root["proposal_ref"],
        "phase": "pending_tool",
        "source_refs": [],
        "scope_status": "open",
    }
    control_ref = store.transact(
        "synthetic-control-init",
        control_body,
        lambda tx: ref(tx.put("mission_task_control", "root-control", control_body)),
        mission_id=mission_id,
    )
    work = MissionWork(store, board, registry, ROLES)
    return store, board, registry, work, run_ref, actor, control_ref, root["proposal_ref"]


def propose(work, run_ref, actor, control_ref, root_ref, *, label="child"):
    return work.propose(
        "propose-" + label,
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        proposal_id=label,
        objective="Investigate a competing explanation",
        expected_artifact="Evidence-linked appraisal",
        next_action="Search contrary evidence",
        branch_of_ref=root_ref,
    )


def test_agent_proposal_creates_distinct_optional_control_without_changing_requested_roles(
    tmp_path,
):
    store, board, _registry, work, run_ref, actor, control_ref, root_ref = setup(tmp_path)
    child = propose(work, run_ref, actor, control_ref, root_ref)
    assert child["status"] == "accepted"
    control = store.get(**child["control_ref"])
    assert control["body"]["phase"] == "ready_model"
    assert control["body"]["scope_required"] is False
    assert control["body"]["actor_id"] == actor["id"]
    assert control["id"] != control_ref["id"]
    assert store.get(**child["proposal_ref"])["body"]["branch_of"] == root_ref
    assert store.get("mission_run", run_ref["id"])["body"]["agent_ids"] == ["agent-synthesis"]
    assert [item["proposal_ref"]["id"] for item in work.open_optional_work(run_ref["id"])] == [
        "child"
    ]
    reopened = MissionWork(
        StateStore(tmp_path),
        ProposalBoard(StateStore(tmp_path)),
        AgentRegistry(StateStore(tmp_path), ROOT),
        ROLES,
    )
    assert reopened.open_optional_work(run_ref["id"])[0]["control_ref"] == child["control_ref"]
    assert board.open_work("synthetic-mission")


def test_exact_actor_and_proposal_versions_guard_revision_and_defer(tmp_path):
    store, _board, registry, work, run_ref, actor, control_ref, root_ref = setup(tmp_path)
    child = propose(work, run_ref, actor, control_ref, root_ref)
    foreign = registry.register(
        "foreign-actor",
        mission_id="other-mission",
        run_id="other-run",
        role_id="evidence_preparation_synthesis",
        display_name="Foreign Peer",
    )
    with pytest.raises(WorkError, match="belong together"):
        work.revise(
            "foreign-revise",
            run_ref=run_ref,
            actor_id=foreign["id"],
            source_control_ref=control_ref,
            proposal_ref=child["proposal_ref"],
            reason="Different view",
        )
    revised = work.revise(
        "revision",
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        proposal_ref=child["proposal_ref"],
        reason="Evidence changed",
        objective="Check a different mechanism",
    )
    assert revised["status"] == "accepted" and revised["proposal_ref"]["version"] == 2
    replay = work.revise(
        "revision",
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        proposal_ref=child["proposal_ref"],
        reason="Evidence changed",
        objective="Check a different mechanism",
    )
    assert replay["proposal_ref"] == revised["proposal_ref"]
    with pytest.raises(WorkError, match="version changed"):
        work.defer(
            "stale-defer",
            run_ref=run_ref,
            actor_id=actor["id"],
            source_control_ref=control_ref,
            proposal_ref=child["proposal_ref"],
            reason="Pause",
        )
    deferred = work.defer(
        "defer",
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        proposal_ref=revised["proposal_ref"],
        reason="Wait for a relevant source",
    )
    assert deferred["status"] == "accepted"
    assert (
        work.defer(
            "defer",
            run_ref=run_ref,
            actor_id=actor["id"],
            source_control_ref=control_ref,
            proposal_ref=revised["proposal_ref"],
            reason="Wait for a relevant source",
        )["proposal_ref"]
        == deferred["proposal_ref"]
    )
    assert store.get("board_proposal", "child")["body"]["status"] == "deferred"
    assert store.get("board_proposal", "root-task")["body"]["status"] == "open"
    assert work.open_optional_work(run_ref["id"]) == []


def test_invited_unrequested_peer_gets_review_turn_before_explicit_acceptance(tmp_path):
    store, board, _registry, work, run_ref, actor, control_ref, root_ref = setup(tmp_path)
    child = propose(work, run_ref, actor, control_ref, root_ref)
    offer = work.invite(
        "offer",
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        proposal_ref=child["proposal_ref"],
        recipient_alias="agent-critique",
        objective="Independent methods review",
        expected_artifact="Critical appraisal",
        invitation_id="invite-critique",
    )
    assert offer["status"] == "accepted"
    assert offer["requested_participant"] is False
    review = store.get(**offer["review_control_ref"])
    assert review["body"]["control_type"] == "invitation_review"
    assert review["body"]["phase"] == "ready_model"
    assert review["body"]["task_id"] == offer["review_proposal_ref"]["id"]
    assert review["body"]["task_id"] != child["proposal_ref"]["id"]
    assert review["body"]["proposal_ref"] == offer["review_proposal_ref"]
    assert review["body"]["feedback"]["invitation_offer"] == {
        "objective": "Independent methods review",
        "expected_artifact": "Critical appraisal",
    }
    review_proposal = store.get(**offer["review_proposal_ref"])
    assert review_proposal["body"]["actor_ref"]["id"] == offer["recipient_ref"]["id"]
    assert review_proposal["body"]["status"] == "open"
    assert any(
        item["proposal_ref"]["id"] == review["body"]["task_id"]
        for item in board.ready_work("synthetic-mission")
    )
    assert (
        work.claim(
            "review-claim-before-acceptance",
            run_ref=run_ref,
            actor_id=offer["recipient_ref"]["id"],
            source_control_ref=offer["review_control_ref"],
            proposal_ref=offer["review_proposal_ref"],
            ttl=1,
        )["status"]
        == "accepted"
    )
    original_clock = store.clock
    store.clock = lambda: original_clock() + 2
    assert store.get(**offer["invitation_ref"])["body"]["status"] == "offered"
    assert store.get("mission_run", run_ref["id"])["body"]["agent_ids"] == ["agent-synthesis"]
    with pytest.raises(WorkError, match="belong together"):
        work.respond_invitation(
            "forged",
            run_ref=run_ref,
            recipient_id=actor["id"],
            review_control_ref=offer["review_control_ref"],
            invitation_ref=offer["invitation_ref"],
            decision="accepted",
        )
    accepted = work.respond_invitation(
        "recipient-accept",
        run_ref=run_ref,
        recipient_id=offer["recipient_ref"]["id"],
        review_control_ref=offer["review_control_ref"],
        invitation_ref=offer["invitation_ref"],
        decision="accepted",
    )
    assert accepted["status"] == "accepted"
    assert accepted["review_completion"]["status"] == "accepted"
    assert store.get("board_proposal", review_proposal["id"])["body"]["status"] == "completed"
    assert store.get(**accepted["work_control_ref"])["body"]["phase"] == "ready_model"
    assert store.get("mission_task_control", review["id"])["body"]["phase"] == "done"
    claim = work.claim(
        "recipient-claim",
        run_ref=run_ref,
        actor_id=offer["recipient_ref"]["id"],
        source_control_ref=accepted["work_control_ref"],
        proposal_ref=child["proposal_ref"],
    )
    assert claim["status"] == "accepted"
    assert claim["fence"]["owner"] == offer["recipient_ref"]["id"]
    replay = work.respond_invitation(
        "recipient-accept",
        run_ref=run_ref,
        recipient_id=offer["recipient_ref"]["id"],
        review_control_ref=offer["review_control_ref"],
        invitation_ref=offer["invitation_ref"],
        decision="accepted",
    )
    assert replay["work_control_ref"] == accepted["work_control_ref"]


def test_repeated_optional_invitations_reuse_one_run_actor_across_restart(tmp_path):
    store, board, registry, work, run_ref, sender, control_ref, root_ref = setup(tmp_path)

    def invite(work, number):
        return work.invite(
            f"offer-{number}", run_ref=run_ref, actor_id=sender["id"],
            source_control_ref=control_ref, proposal_ref=root_ref,
            recipient_alias="agent-critique", objective=f"Check claim {number}",
            expected_artifact=f"Appraisal {number}", invitation_id=f"invite-{number}",
        )

    first = invite(work, 1)
    second = invite(work, 2)
    assert first["status"] == second["status"] == "accepted"
    assert first["recipient_ref"] == second["recipient_ref"]
    assert first["invitation_ref"] != second["invitation_ref"]
    assert first["review_control_ref"] != second["review_control_ref"]
    assert store.get(**first["review_control_ref"])["body"]["task_id"] != (
        store.get(**second["review_control_ref"])["body"]["task_id"]
    )
    assert store.get("mission_run", run_ref["id"])["body"]["agent_ids"] == [
        "agent-synthesis"
    ]
    assert len({item["id"] for item in store.records("agent_instance")
                if item["body"].get("role_id") == ROLES["agent-critique"][1]}) == 1

    reopened_store = StateStore(tmp_path)
    renamed_roles = {**ROLES, "agent-critique": ("Renamed Mira", ROLES["agent-critique"][1])}
    reopened = MissionWork(
        reopened_store, ProposalBoard(reopened_store),
        AgentRegistry(reopened_store, ROOT), renamed_roles,
    )
    assert invite(reopened, 1)["recipient_ref"] == first["recipient_ref"]
    third = invite(reopened, 3)
    assert third["recipient_ref"] == first["recipient_ref"]
    assert reopened_store.get(**second["invitation_ref"])["body"]["recipient_ref"] == (
        first["recipient_ref"]
    )
    assert reopened_store.get(**third["recipient_ref"])["body"]["display_name"] == (
        store.get(**first["recipient_ref"])["body"]["display_name"]
    )


def test_legacy_optional_invitations_keep_own_recipients_and_new_work_reuses_first(
    tmp_path,
):
    store, board, registry, work, run_ref, sender, control_ref, root_ref = setup(tmp_path)
    legacy = []
    for number in (1, 2):
        invitation_id = f"legacy-invite-{number}"
        recipient = registry.register(
            f"mission-invited-actor:{invitation_id}",
            mission_id="synthetic-mission", run_id=run_ref["id"],
            role_id=ROLES["agent-critique"][1],
            display_name=f"Mira (invited {number})",
        )
        offer = board.invite(
            f"legacy-offer-{number}", mission_id="synthetic-mission",
            invitation_id=invitation_id, proposal_id=root_ref["id"],
            sender_id=sender["id"], recipient_id=recipient["id"],
            objective=f"Check legacy claim {number}",
            expected_artifact=f"Legacy appraisal {number}",
        )
        control_body = {
            "run_id": run_ref["id"], "mission_id": "synthetic-mission",
            "alias": "agent-critique", "actor_id": recipient["id"],
            "task_id": root_ref["id"], "control_type": "invitation_review",
            "requested_participant": False,
            "invitation_ref": offer["invitation_ref"],
        }
        store.transact(
            f"legacy-control-{number}", control_body,
            lambda tx, number=number, body=control_body: ref(tx.put(
                "mission_task_control", f"legacy-control-{number}", body,
            )), mission_id="synthetic-mission",
        )
        legacy.append((recipient, offer))

    current = store.get(**run_ref)
    for number, (recipient, offer) in enumerate(legacy, 1):
        replayed, requested = work._recipient(
            current, "agent-critique", f"legacy-invite-{number}",
        )
        assert not requested and replayed["id"] == recipient["id"]
        assert store.get(**offer["invitation_ref"])["body"]["recipient_ref"] == ref(
            recipient
        )
    future, requested = work._recipient(current, "agent-critique", "future-invite")
    assert not requested and future["id"] == legacy[0][0]["id"]
    assert future["id"] != legacy[1][0]["id"]


def test_legacy_registration_without_offer_replays_same_actor(tmp_path):
    _store, _board, registry, work, run_ref, _sender, _control_ref, _root_ref = setup(tmp_path)
    invitation_id = "crashed-old-offer"
    suffix = hashlib.sha256(invitation_id.encode()).hexdigest()[:8]
    actor = registry.register(
        f"mission-invited-actor:{invitation_id}",
        mission_id="synthetic-mission", run_id=run_ref["id"],
        role_id=ROLES["agent-critique"][1],
        display_name=f"Mira (invited {suffix})",
    )
    work.role_choices["agent-critique"] = (
        "Renamed Mira", ROLES["agent-critique"][1],
    )
    selected, requested = work._recipient(
        work.store.get(**run_ref), "agent-critique", invitation_id,
    )
    assert not requested and selected["id"] == actor["id"]
    later, requested = work._recipient(
        work.store.get(**run_ref), "agent-critique", "different-new-invite",
    )
    assert not requested and later["id"] == actor["id"]


def test_optional_actor_replacement_changes_future_offers_only(tmp_path):
    store, _board, registry, work, run_ref, sender, control_ref, root_ref = setup(tmp_path)

    def invite(number):
        return work.invite(
            f"replacement-offer-{number}", run_ref=run_ref,
            actor_id=sender["id"], source_control_ref=control_ref,
            proposal_ref=root_ref, recipient_alias="agent-critique",
            objective=f"Check replacement claim {number}",
            expected_artifact=f"Replacement appraisal {number}",
            invitation_id=f"replacement-invite-{number}",
        )

    first = invite(1)
    successor = registry.register(
        "replace-optional-reviewer", mission_id="synthetic-mission",
        run_id=run_ref["id"], role_id=ROLES["agent-critique"][1],
        display_name="Mira successor", predecessor_id=first["recipient_ref"]["id"],
    )
    second = invite(2)
    assert second["recipient_ref"] == ref(successor)
    assert invite(1)["recipient_ref"] == first["recipient_ref"]
    assert store.get(**first["invitation_ref"])["body"]["recipient_ref"] == (
        first["recipient_ref"]
    )


def test_unrelated_same_role_actor_is_not_reused_as_optional_invitee(tmp_path):
    _store, _board, registry, work, run_ref, _sender, _control_ref, _root_ref = setup(tmp_path)
    unrelated = registry.register(
        "unrelated-reviewer", mission_id="synthetic-mission", run_id=run_ref["id"],
        role_id=ROLES["agent-critique"][1], display_name="Other reviewer",
    )
    invited, requested = work._recipient(
        work.store.get(**run_ref), "agent-critique", "new-optional-invite",
    )
    assert not requested and invited["id"] != unrelated["id"]


def test_participating_optional_actor_wins_over_older_orphan_registration(tmp_path):
    store, _board, registry, work, run_ref, _sender, _control_ref, root_ref = setup(tmp_path)
    orphan_id = "old-unoffered-invite"
    orphan_suffix = hashlib.sha256(orphan_id.encode()).hexdigest()[:8]
    orphan = registry.register(
        f"mission-invited-actor:{orphan_id}",
        mission_id="synthetic-mission", run_id=run_ref["id"],
        role_id=ROLES["agent-critique"][1],
        display_name=f"Mira (invited {orphan_suffix})",
    )
    participant = registry.register(
        "mission-invited-actor:later-participant",
        mission_id="synthetic-mission", run_id=run_ref["id"],
        role_id=ROLES["agent-critique"][1],
        display_name="Mira (invited later)",
    )
    control_body = {
        "run_id": run_ref["id"], "mission_id": "synthetic-mission",
        "alias": "agent-critique", "actor_id": participant["id"],
        "task_id": root_ref["id"], "control_type": "research_work",
        "requested_participant": False,
    }
    store.transact(
        "participating-optional-control", control_body,
        lambda tx: ref(tx.put("mission_task_control", "participating-optional-control",
                              control_body)),
        mission_id="synthetic-mission",
    )
    run = store.get(**run_ref)
    future, requested = work._recipient(run, "agent-critique", "future-after-participant")
    assert not requested and future["id"] == participant["id"]
    replay, requested = work._recipient(run, "agent-critique", orphan_id)
    assert not requested and replay["id"] == orphan["id"]


def test_declined_invitation_completes_review_without_opening_research_work(tmp_path):
    store, _board, _registry, work, run_ref, actor, control_ref, root_ref = setup(tmp_path)
    child = propose(work, run_ref, actor, control_ref, root_ref)
    offer = work.invite(
        "offer-decline",
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        proposal_ref=child["proposal_ref"],
        recipient_alias="agent-critique",
        objective="Independent methods review",
        expected_artifact="Critical appraisal",
        invitation_id="invite-decline",
    )
    result = work.respond_invitation(
        "recipient-decline",
        run_ref=run_ref,
        recipient_id=offer["recipient_ref"]["id"],
        review_control_ref=offer["review_control_ref"],
        invitation_ref=offer["invitation_ref"],
        decision="declined",
    )
    assert result["status"] == "accepted"
    assert (
        store.get("board_proposal", offer["review_proposal_ref"]["id"])["body"]["status"]
        == "completed"
    )
    assert all(
        item["control_type"] != "research_work" or item["actor_id"] != offer["recipient_ref"]["id"]
        for item in work.open_optional_work(run_ref["id"])
    )


def test_invitation_decision_replay_repairs_crash_after_board_claim(tmp_path):
    store, board, _registry, work, run_ref, actor, control_ref, root_ref = setup(tmp_path)
    child = propose(work, run_ref, actor, control_ref, root_ref)
    offer = work.invite(
        "offer-replay",
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        proposal_ref=child["proposal_ref"],
        recipient_alias="agent-critique",
        objective="Independent review",
        expected_artifact="Review decision",
        invitation_id="invite-replay",
    )
    original_accept_result = board.accept_result
    crashed = False

    def fail_once(*args, **kwargs):
        nonlocal crashed
        if not crashed:
            crashed = True
            raise RuntimeError("synthetic crash after review claim")
        return original_accept_result(*args, **kwargs)

    board.accept_result = fail_once
    decision = dict(
        operation_id="respond-replay",
        run_ref=run_ref,
        recipient_id=offer["recipient_ref"]["id"],
        review_control_ref=offer["review_control_ref"],
        invitation_ref=offer["invitation_ref"],
        decision="accepted",
    )
    with pytest.raises(RuntimeError, match="synthetic crash"):
        work.respond_invitation(**decision)
    assert store.get("board_invitation", "invite-replay")["body"]["status"] == "accepted"
    assert (
        store.get("board_proposal", offer["review_proposal_ref"]["id"])["body"]["status"] == "open"
    )
    resumed = work.respond_invitation(**decision)
    assert resumed["status"] == "accepted"
    assert resumed["review_completion"]["status"] == "accepted"
    assert (
        store.get("board_proposal", offer["review_proposal_ref"]["id"])["body"]["status"]
        == "completed"
    )
    assert store.get(**resumed["work_control_ref"])["body"]["phase"] == "ready_model"


def test_scope_disposition_tracks_exact_optional_set_and_detects_new_work(tmp_path):
    store, _board, _registry, work, run_ref, actor, control_ref, root_ref = setup(tmp_path)
    first = propose(work, run_ref, actor, control_ref, root_ref)
    decision = work.record_scope_disposition(
        "scope-one",
        run_ref=run_ref,
        actor_id=actor["id"],
        source_control_ref=control_ref,
        decisions=[{"control_ref": first["control_ref"], "disposition": "continue"}],
        reason="Selected contribution is supported while this branch remains useful",
    )
    assert decision["status"] == "recorded"
    assert work.disposition_is_current(decision["disposition_ref"])
    propose(work, run_ref, actor, control_ref, root_ref, label="second")
    assert not work.disposition_is_current(decision["disposition_ref"])
    with pytest.raises(StateConflict, match="Open optional work changed"):
        work.record_scope_disposition(
            "stale-scope",
            run_ref=run_ref,
            actor_id=actor["id"],
            source_control_ref=control_ref,
            decisions=[{"control_ref": first["control_ref"], "disposition": "continue"}],
            reason="This is now incomplete",
        )
    assert store.get("board_proposal", "second") is not None


def test_scope_close_race_retains_new_proposal_for_future_scope(tmp_path):
    store, board, _registry, work, run_ref, actor, control_ref, root_ref = setup(tmp_path)
    original = board.propose

    def race(*args, **kwargs):
        result = original(*args, **kwargs)
        body = {**store.get("mission_run", run_ref["id"])["body"], "status": "completed"}
        store.transact(
            "synthetic-close",
            body,
            lambda tx: ref(
                tx.put("mission_run", run_ref["id"], body, expected_version=run_ref["version"])
            ),
            mission_id="synthetic-mission",
        )
        return result

    board.propose = race
    result = propose(work, run_ref, actor, control_ref, root_ref)
    optional = store.get(**result["control_ref"])["body"]
    assert optional["scope_status"] == "pending_next_scope"
    assert optional["phase"] == "waiting"
    assert store.get("board_proposal", "child")["body"]["status"] == "open"
