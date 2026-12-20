"""Reviewed lessons retain exact action lineage without exposing old source text."""

import json

import pytest

from ora.mission.system_memory import (
    SystemMemory,
    SystemMemoryError,
    observed_action_candidate,
)
from ora.state import StateConflict, StateStore


def ref(record):
    return {key: record[key] for key in ("kind", "id", "version")}


def saved_action(store, *, run_id="run-one", tool="read_note", report=False):
    suffix = run_id + "-" + tool
    selected = {"tool_calls": [{"id": "tool-" + suffix,
                                "function": {"name": tool, "arguments": "{}"}}]}
    response_blob = store.put_blob(json.dumps(selected).encode())
    result_blob = store.put_blob(json.dumps({
        "role": "tool", "tool_call_id": "tool-" + suffix,
        "name": tool, "content": '{"status":"rejected","private":"never project"}',
    }).encode())

    def save(tx):
        run = tx.get("mission_run", run_id)
        if run is None:
            run = tx.put("mission_run", run_id, {
                "mission_id": "mission-" + run_id, "run_id": run_id,
            })
        actor = tx.put("agent_instance", "actor-" + suffix, {
            "mission_id": run["body"]["mission_id"], "run_id": run_id,
        })
        call = tx.put("agent_call", "call-" + suffix, {
            "mission_id": run["body"]["mission_id"], "instance_id": actor["id"],
        })
        response = tx.put("model_response_receipt", "response-" + suffix, {
            "mission_id": run["body"]["mission_id"], "call_ref": ref(call),
            "status": "tool_requested", "blob": response_blob,
        })
        if report:
            attempt = tx.put("agent_attempt", "attempt-" + suffix, {
                "call_ref": ref(call), "status": "completed",
            })
            result = tx.put("report", "report-" + suffix, {
                "mission_id": run["body"]["mission_id"], "run_id": run_id,
                "producer_attempt_ref": ref(attempt),
                "body": "Private scientific source text must not reach memory projection.",
            })
            tx.put("mission_task_control", "control-" + suffix, {
                "run_id": run_id, "phase": "done", "report_ref": ref(result),
            })
        else:
            result = tx.put("context_tool_result", "result-" + suffix, {
                "mission_id": run["body"]["mission_id"],
                "response_ref": ref(response), "tool_call_id": "tool-" + suffix,
                "effect_ref": None, "blob": result_blob,
            })
        return {"run_ref": ref(run), "call_ref": ref(call),
                "response_ref": ref(response), "result_ref": ref(result)}

    return store.transact("action-" + suffix, {"run_id": run_id, "tool": tool}, save)


def candidate(memory, action, *, operation="candidate-one", trigger="A note needs detail",
              correction="Read the note through its permitted tool", tags=None):
    observation = observed_action_candidate(memory.store, **action)
    return memory.create_candidate(
        operation, trigger=trigger, correction=correction, category="tool_use",
        tags=tags or ["notes"], attribution="model_selection",
        evidence_refs=[observation],
    )


def promote(memory, pointer, *, operation="review-one"):
    return memory.review(
        operation, lesson_id=pointer["id"], expected_version=pointer["version"],
        reviewer="local_evaluator", rationale="Checked the exact saved action and result",
        decision="reviewed", evidence_checked=True,
    )


def test_candidate_requires_review_and_replay_preserves_one_version(tmp_path):
    store = StateStore(tmp_path)
    memory = SystemMemory(store)
    assert memory.store_id is None
    action = saved_action(store)
    memory.ensure_store_id()
    first = candidate(memory, action)
    assert candidate(memory, action) == first
    assert memory.search()["items"] == []
    with pytest.raises(SystemMemoryError):
        memory.read(lesson_id=first["id"], version=1)
    with pytest.raises(SystemMemoryError):
        memory.review("unverified", lesson_id=first["id"], expected_version=1,
                      reviewer="local_evaluator", rationale="No evidence check",
                      decision="reviewed")
    reviewed = promote(memory, first)
    assert promote(memory, first) == reviewed
    assert reviewed["version"] == 2
    assert memory.read(lesson_id=first["id"], version=2)["ref"] == reviewed
    assert store.get("system_memory_lesson", first["id"], 1)["body"]["status"] == "candidate"
    assert SystemMemory(StateStore(tmp_path)).store_id == memory.store_id


def test_revisions_and_supersession_hide_old_heads(tmp_path):
    store = StateStore(tmp_path)
    memory = SystemMemory(store)
    action = saved_action(store)
    memory.ensure_store_id()
    reviewed = promote(memory, candidate(memory, action))
    evidence = [observed_action_candidate(store, **action)]
    revised = memory.revise(
        "revise", lesson_id=reviewed["id"], expected_version=2,
        trigger="A saved note needs detail", correction="Use the note reader",
        category="tool_use", tags=["notes"], attribution="model_selection",
        evidence_refs=evidence,
    )
    assert memory.search()["items"] == []
    with pytest.raises(SystemMemoryError):
        memory.read(lesson_id=reviewed["id"], version=2)
    with pytest.raises(StateConflict):
        memory.revise(
            "stale", lesson_id=reviewed["id"], expected_version=2,
            trigger="A saved note needs detail", correction="Use the note reader",
            category="tool_use", tags=["notes"], attribution="model_selection",
            evidence_refs=evidence,
        )
    newest = promote(memory, revised, operation="review-revision")
    replacement = promote(memory, candidate(
        memory, action, operation="candidate-two", trigger="A note is available",
        correction="Inspect it before deciding", tags=["notes", "reading"],
    ), operation="review-two")
    superseded = memory.supersede(
        "supersede", lesson_id=newest["id"], expected_version=newest["version"],
        replacement_ref=replacement, reviewer="local_evaluator",
        rationale="New reviewed lesson is narrower",
    )
    assert superseded["version"] == 5
    assert [row["lesson_id"] for row in memory.search()["items"]] == [replacement["id"]]
    with pytest.raises(SystemMemoryError):
        memory.read(lesson_id=newest["id"], version=newest["version"])


def test_growth_cross_run_and_private_projection(tmp_path):
    store = StateStore(tmp_path)
    memory = SystemMemory(store)
    memory.ensure_store_id()
    actions = [saved_action(store, run_id=f"run-{index}", tool="read_note")
               for index in range(5)]
    for index, action in enumerate(actions):
        promote(memory, candidate(
            memory, action, operation=f"candidate-{index}",
            trigger=f"Condition {index}", correction=f"Use safe step {index}",
        ), operation=f"review-{index}")
    reopened = SystemMemory(StateStore(tmp_path))
    rows = list(reopened.index_rows(tags=["notes"]))
    assert len(rows) == 5
    first = reopened.search(tags=["notes"], limit=2)
    second = reopened.search(tags=["notes"], limit=2,
                             after_id=first["next_after_id"])
    third = reopened.search(tags=["notes"], limit=2,
                            after_id=second["next_after_id"])
    assert len(first["items"] + second["items"] + third["items"]) == 5
    projected = json.dumps(rows)
    assert "run-" not in projected
    assert "response-" not in projected
    assert "Private scientific source text" not in projected
    assert "never project" not in projected


def test_malformed_and_foreign_evidence_never_auto_promotes(tmp_path):
    store = StateStore(tmp_path)
    memory = SystemMemory(store)
    action = saved_action(store)
    memory.ensure_store_id()
    observation = observed_action_candidate(store, **action)
    malformed = {**observation, "response_ref": {**observation["response_ref"],
                                                "version": 2}}
    with pytest.raises(SystemMemoryError):
        memory.create_candidate(
            "malformed", trigger="A note needs detail", correction="Use its reader",
            category="tool_use", tags=["notes"], attribution="model_selection",
            evidence_refs=[malformed],
        )
    foreign = {**observation, "source_store_id": "store-" + "f" * 32}
    candidate_ref = memory.create_candidate(
        "foreign", trigger="A note needs detail", correction="Use its reader",
        category="tool_use", tags=["notes"], attribution="model_selection",
        evidence_refs=[foreign],
    )
    with pytest.raises(SystemMemoryError):
        promote(memory, candidate_ref, operation="foreign-review")
    assert memory.search()["items"] == []
    with pytest.raises(SystemMemoryError):
        memory.create_candidate(
            "private-text", trigger="Look at https://private.example", correction="Use its reader",
            category="tool_use", tags=["notes"], attribution="model_selection",
            evidence_refs=[observation],
        )


def test_accepted_report_observation_needs_saved_completion(tmp_path):
    store = StateStore(tmp_path)
    memory = SystemMemory(store)
    action = saved_action(store, tool="publish_result", report=True)
    memory.ensure_store_id()
    observed = observed_action_candidate(store, **action)
    assert observed["execution_outcome"] == "accepted_report"
    reviewed = promote(memory, candidate(memory, action))
    assert memory.read(lesson_id=reviewed["id"], version=2)["evidence_summary"][
        "observed_actions"
    ] == 1


def test_historical_read_only_store_can_supply_pinned_foreign_candidate(tmp_path):
    old_path = tmp_path / "old"
    old = StateStore(old_path)
    action = saved_action(old, run_id="historical-run")
    assert SystemMemory(old).store_id is None
    old_read_only = StateStore(old_path, read_only=True)
    observation = observed_action_candidate(
        old_read_only, source_store_id="store-" + "a" * 32, **action,
    )
    assert observation["source_identity_basis"] == "explicit_snapshot_identity"
    assert len(observation["source_snapshot_sha256"]) == 64
    assert SystemMemory(old_read_only).store_id is None
    memory = SystemMemory(StateStore(tmp_path / "shared"))
    candidate_ref = memory.create_candidate(
        "historical-candidate", trigger="An old action needs review",
        correction="Check the exact accepted outcome", category="workflow",
        tags=["review"], attribution="evaluation_only",
        evidence_refs=[observation],
    )
    with pytest.raises(SystemMemoryError):
        promote(memory, candidate_ref, operation="historical-promote")


def test_rejected_and_restricted_heads_are_never_delivered(tmp_path):
    store = StateStore(tmp_path)
    memory = SystemMemory(store)
    action = saved_action(store)
    memory.ensure_store_id()
    rejected_candidate = candidate(memory, action)
    rejected = memory.review(
        "reject", lesson_id=rejected_candidate["id"], expected_version=1,
        reviewer="local_evaluator", rationale="Correction does not generalize",
        decision="rejected",
    )
    assert rejected["version"] == 2
    with pytest.raises(SystemMemoryError):
        memory.read(lesson_id=rejected["id"], version=2)
    reviewed = promote(memory, candidate(
        memory, action, operation="restricted-candidate",
        trigger="A different note needs detail",
    ), operation="restricted-review")

    def restrict(tx):
        current = tx.get("system_memory_lesson", reviewed["id"])
        saved = tx.put("system_memory_lesson", reviewed["id"], {
            **current["body"], "visibility_class": "restricted",
        }, expected_version=reviewed["version"])
        return ref(saved)

    restricted = store.transact("restrict-fixture", {}, restrict)
    assert memory.search()["items"] == []
    with pytest.raises(SystemMemoryError):
        memory.read(lesson_id=restricted["id"], version=restricted["version"])


def test_direct_reviewed_put_cannot_bypass_review_receipt(tmp_path):
    store = StateStore(tmp_path)
    memory = SystemMemory(store)
    action = saved_action(store)
    memory.ensure_store_id()
    candidate_ref = candidate(memory, action)

    def forge(tx):
        saved = tx.get(**candidate_ref)
        reviewed = tx.put("system_memory_lesson", saved["id"], {
            **saved["body"], "status": "reviewed", "version": 2,
            "review": {
                "reviewer": "local_evaluator", "rationale": "Forged direct transition",
                "evidence_checked": True, "reviewed_at": store.now(),
                "candidate_ref": candidate_ref, "reviewed_version": 2,
                "receipt_ref": {"kind": "system_memory_review_receipt",
                                "id": f"system-memory-review:{saved['id']}:2",
                                "version": 1},
            },
        }, expected_version=1)
        tx.link(reviewed, saved, "derived_from")
        return ref(reviewed)

    forged = store.transact("forged-review", {}, forge)
    assert memory.search()["items"] == []
    assert list(memory.index_rows()) == []
    with pytest.raises(SystemMemoryError):
        memory.read(lesson_id=forged["id"], version=forged["version"])


def test_missing_identity_and_malformed_reviewed_head_are_hidden(tmp_path):
    store = StateStore(tmp_path)
    forged_id = "lesson-" + "a" * 32

    def forge(tx):
        saved = tx.put("system_memory_lesson", forged_id, {
            "schema": "ora.system_memory_lesson.v1", "lesson_id": forged_id,
            "version": 1, "status": "reviewed", "visibility_class": "general",
            "trigger": "Look at https://private.example", "correction": "Unverified",
            "category": "tool_use", "tags": ["notes"],
            "attribution": "model_selection", "evidence_refs": [],
            "review": {"evidence_checked": True},
        })
        return ref(saved)

    store.transact("forged-head", {}, forge)
    memory = SystemMemory(store)
    assert memory.store_id is None
    assert memory.search()["items"] == []
    memory.ensure_store_id()
    assert memory.search()["items"] == []
    with pytest.raises(SystemMemoryError):
        memory.read(lesson_id=forged_id, version=1)


def foreign_candidate(memory, source_store, *, operation="foreign-candidate",
                      source_store_id="store-" + "a" * 32):
    action = saved_action(source_store, run_id="historical-run")
    source = StateStore(source_store.root, read_only=True)
    observation = observed_action_candidate(
        source, source_store_id=source_store_id, **action,
    )
    candidate_ref = memory.create_candidate(
        operation, trigger="A prior action needs correction",
        correction="Use the permitted reader for saved notes",
        category="tool_use", tags=["notes"], attribution="model_selection",
        evidence_refs=[observation],
    )
    return candidate_ref, observation, source


def test_operator_import_reviews_exact_foreign_action_without_source_text(tmp_path):
    source_store = StateStore(tmp_path / "source")
    memory = SystemMemory(StateStore(tmp_path / "shared"))
    candidate_ref, observation, source = foreign_candidate(memory, source_store)
    assert memory.search()["items"] == []
    imported = memory.import_reviewed(
        "operator-import", lesson_id=candidate_ref["id"], expected_version=1,
        reviewer="local_evaluator", rationale="Inspected exact saved selection and feedback",
        source_stores={observation["source_store_id"]: source},
    )
    assert memory.import_reviewed(
        "operator-import", lesson_id=candidate_ref["id"], expected_version=1,
        reviewer="local_evaluator", rationale="Inspected exact saved selection and feedback",
        source_stores={observation["source_store_id"]: source},
    ) == imported
    view = memory.read(lesson_id=imported["id"], version=imported["version"])
    assert view["ref"] == imported
    assert memory.search(tags=["notes"])["items"] == [view]
    encoded = json.dumps(view)
    assert "historical-run" not in encoded
    assert "never project" not in encoded
    assert observation["source_snapshot_sha256"] not in encoded
    receipt = memory.store.get("system_memory_import_receipt",
                               f"system-memory-import:{imported['id']}:2")
    assert receipt["body"]["source_verifications"] == [{
        "source_store_id": observation["source_store_id"],
        "source_identity_basis": "explicit_snapshot_identity",
        "source_snapshot_sha256": observation["source_snapshot_sha256"],
    }]
    assert "never project" not in json.dumps(receipt["body"])
    with pytest.raises(StateConflict):
        memory.import_reviewed(
            "stale-import", lesson_id=candidate_ref["id"], expected_version=1,
            reviewer="local_evaluator", rationale="Stale candidate",
            source_stores={observation["source_store_id"]: source},
        )


def test_import_rejects_wrong_source_mapping_and_changed_evidence(tmp_path):
    source_store = StateStore(tmp_path / "source")
    other_store = StateStore(tmp_path / "other")
    saved_action(other_store, run_id="different-run")
    memory = SystemMemory(StateStore(tmp_path / "shared"))
    candidate_ref, observation, source = foreign_candidate(memory, source_store)
    source_id = observation["source_store_id"]
    with pytest.raises(SystemMemoryError):
        memory.import_reviewed(
            "wrong-map", lesson_id=candidate_ref["id"], expected_version=1,
            reviewer="local_evaluator", rationale="Wrong source mapping",
            source_stores={source_id: StateStore(other_store.root, read_only=True)},
        )
    with pytest.raises(SystemMemoryError):
        memory.import_reviewed(
            "not-read-only", lesson_id=candidate_ref["id"], expected_version=1,
            reviewer="local_evaluator", rationale="Mutable source is unsafe",
            source_stores={source_id: source_store},
        )
    forged = {**observation, "result_ref": {**observation["result_ref"], "version": 2}}
    forged_ref = memory.create_candidate(
        "forged-foreign", trigger="A prior action needs correction",
        correction="Use the permitted reader", category="tool_use",
        tags=["notes"], attribution="model_selection", evidence_refs=[forged],
    )
    with pytest.raises(SystemMemoryError):
        memory.import_reviewed(
            "forged-import", lesson_id=forged_ref["id"], expected_version=1,
            reviewer="local_evaluator", rationale="Forged reference is invalid",
            source_stores={source_id: source},
        )
    changed_digest = {**observation, "source_snapshot_sha256": "0" * 64}
    changed_ref = memory.create_candidate(
        "changed-foreign", trigger="A prior action needs correction",
        correction="Use the permitted reader", category="tool_use",
        tags=["notes"], attribution="model_selection", evidence_refs=[changed_digest],
    )
    with pytest.raises(SystemMemoryError):
        memory.import_reviewed(
            "changed-import", lesson_id=changed_ref["id"], expected_version=1,
            reviewer="local_evaluator", rationale="Snapshot digest changed",
            source_stores={source_id: source},
        )
    assert memory.search()["items"] == []
