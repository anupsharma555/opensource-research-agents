"""A review checkpoint preserves exact task passages without certifying claims."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.mission.draft_review import (
    DraftReviewError,
    prepare_draft_review,
    read_draft_review,
)
from ora.state import StateConflict, StateStore
from tests.mission.test_service import answer, service


def _case(tmp_path, monkeypatch):
    host = service(tmp_path, monkeypatch,
                   lambda request, *, timeout: answer("Not dispatched", 1))
    run = host.start(LiveStartRequest(
        request_id="draft-review-source", question="Review a synthetic result.",
        evidence_text=("Synthetic abstract: Group A improved; the between-group "
                       "difference was not statistically significant at week 16."),
        agent_ids=["agent-synthesis"],
    ))
    control = host._control(run.run_id, "agent-synthesis")
    copy_ref = control["body"]["source_refs"][0]
    copy = host.store.get(**copy_ref)
    passage = host.store.get("source_passage", copy["body"]["passage_ids"][0])
    kwargs = {
        "control_ref": ref(control), "mission_id": control["body"]["mission_id"],
        "run_id": run.run_id, "actor_id": control["body"]["actor_id"],
        "task_ref": control["body"]["proposal_ref"],
        "title": "Synthetic draft", "text": "Group A was equivalent to Group B.",
        "citations": [{"source_id": copy_ref["id"],
                       "span_id": passage["body"]["span_id"]}],
        "limitations": ["Only the supplied synthetic abstract was inspected."],
    }
    return host, kwargs, passage


def test_draft_review_saves_exact_passage_without_publishing_and_replays(tmp_path, monkeypatch):
    host, kwargs, passage = _case(tmp_path, monkeypatch)
    try:
        first = prepare_draft_review(host.store, "draft-review-first", **kwargs)
        assert first["status"] == "draft_saved_for_model_review"
        assert first["semantic_support_status"] == "model_review_pending"
        assert first["draft"]["text"] == kwargs["text"]
        assert first["scope"]["run_id"] == kwargs["run_id"]
        assert first["passages"][0]["text"] == passage["body"]["text"]
        assert first["passages"][0]["passage_ref"] == ref(passage)
        assert first["draft_ref"]["version"] == 1
        assert host.store.records("report") == []
        assert host.store.records("mission_scope_disposition") == []
        assert prepare_draft_review(host.store, "draft-review-first", **kwargs) == first
        assert host.store.get(**first["draft_ref"])["body"]["status"] == (
            "peer_draft_not_accepted_evidence"
        )
        assert passage["body"]["copy_ref"] in host.store.get(**first["draft_ref"])[
            "body"
        ]["input_refs"]
        reopened = StateStore(tmp_path)
        assert read_draft_review(
            reopened, draft_ref=first["draft_ref"],
            mission_id=kwargs["mission_id"], actor_id=kwargs["actor_id"],
            task_id=kwargs["task_ref"]["id"],
        )["passages"][0]["text"] == passage["body"]["text"]
        revised = prepare_draft_review(
            host.store, "draft-review-revised",
            **{**kwargs, "text": "The supplied abstract reports no detected difference.",
               "expected_version": 1},
        )
        assert revised["draft_ref"]["version"] == 2
        assert read_draft_review(
            host.store, draft_ref=first["draft_ref"],
            mission_id=kwargs["mission_id"], actor_id=kwargs["actor_id"],
            task_id=kwargs["task_ref"]["id"],
        )["draft"]["text"] == kwargs["text"]
        with pytest.raises(StateConflict):
            prepare_draft_review(host.store, "draft-review-stale", **kwargs)
    finally:
        host.close()


def test_draft_review_rejects_uninspected_or_foreign_passage(tmp_path, monkeypatch):
    host, kwargs, _passage = _case(tmp_path, monkeypatch)
    try:
        with pytest.raises(DraftReviewError, match="missing or ambiguous"):
            prepare_draft_review(
                host.store, "draft-review-invented",
                **{**kwargs, "citations": [{"source_id": kwargs["citations"][0]["source_id"],
                                            "span_id": "invented-span"}]},
            )
        with pytest.raises(StateConflict, match="another actor"):
            prepare_draft_review(
                host.store, "draft-review-foreign", **{**kwargs, "actor_id": "foreign"},
            )
        assert host.store.records("working_note") == []
    finally:
        host.close()


def test_draft_without_checked_passages_does_not_claim_source_review(tmp_path, monkeypatch):
    host, kwargs, _passage = _case(tmp_path, monkeypatch)
    try:
        packet = prepare_draft_review(
            host.store, "draft-review-no-passages",
            **{**kwargs, "citations": []},
        )
        assert packet["status"] == "draft_saved_without_checked_passages"
        assert packet["passages"] == []
        assert "read exact source text" in packet["next_action"]
    finally:
        host.close()


def test_source_revocation_withholds_draft_and_passage_text(tmp_path, monkeypatch):
    host, kwargs, passage = _case(tmp_path, monkeypatch)
    try:
        saved = prepare_draft_review(host.store, "draft-review-before-revoke", **kwargs)
        copy_ref = passage["body"]["copy_ref"]
        use = host.store.resolve("source_use.copy", f"{copy_ref['id']}:{copy_ref['version']}")

        def revoke(tx):
            return ref(tx.put("source_use", use["id"], {
                **use["body"], "allowed_uses": [], "policy_status": "revoked",
            }, expected_version=use["version"]))

        host.store.transact("revoke-draft-source", {}, revoke,
                            mission_id=kwargs["mission_id"])
        hidden = read_draft_review(
            host.store, draft_ref=saved["draft_ref"],
            mission_id=kwargs["mission_id"], actor_id=kwargs["actor_id"],
            task_id=kwargs["task_ref"]["id"],
        )
        assert hidden["status"] == "draft_unavailable_due_source_use"
        assert kwargs["text"] not in json.dumps(hidden)
        assert passage["body"]["text"] not in json.dumps(hidden)
        with pytest.raises(DraftReviewError, match="Current source use"):
            prepare_draft_review(host.store, "draft-review-after-revoke", **kwargs)
    finally:
        host.close()
