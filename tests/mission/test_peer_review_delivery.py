"""A peer review needs the answer text in its exact producing model input."""

from __future__ import annotations

import hashlib
import json
import socket
import time

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.mailbox import PeerMailbox
from ora.credentials import GroqCredentialProfiles
from ora.mission.context import WorkingContext, _peer_report_delivery
from ora.mission.peer_review_delivery import (
    PeerReviewDeliveryError,
    _captured_messages,
    _essential_report_visible,
)
from ora.state import StateStore
from ora.state.store import canonical
from tests.mission.test_peer_answer_preview import _fixture
from tests.mission.test_service import revoke_source, serialized_peer_name, service, tool


def _drive_until(host, run_id: str, predicate) -> None:
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        host._drive_run(host._run(run_id))
        if errors := getattr(host, "_fixture_transport_errors", []):
            raise errors[0]
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError("Peer review did not reach its saved boundary")


def test_current_split_pages_need_body_citations_and_limitations(tmp_path):
    store = StateStore(tmp_path)
    saved = _fixture(store, body="Synthetic appraisal " + "x" * 2000)
    report = store.get(**saved["report_ref"])
    encoded = canonical({key: report["body"][key] for key in (
        "title", "body", "citations", "limitations", "producer_attempt_ref"
    ) if key in report["body"]})
    essential_end = encoded.index(',"title":')
    assert 2000 < essential_end < len(encoded)

    def page(start, end, *, pointer=None, text=None):
        fragment = encoded[start:end] if text is None else text
        return {"role": "tool", "name": "read_context_record", "content": canonical({
            "schema": "ora.context_record_window.v1",
            "ref": pointer or saved["report_ref"],
            "report_text_status": "available",
            "projection_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
            "total_chars": len(encoded), "offset": start,
            "returned_chars": len(fragment), "text": fragment,
        })}

    first = page(0, 2000)
    rest = page(2000, essential_end)
    assert not _essential_report_visible([first], saved["report_ref"], report)
    assert _essential_report_visible([first, rest], saved["report_ref"], report)
    cue = WorkingContext(store)._peer_answer_review_cue(
        store.get(**saved["request_ref"]), store.get(**saved["answer_ref"]),
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_id="context:synthetic-review", visible_messages=[first, rest],
    )
    assert cue["report_delivery"] == "essential_in_current_input"
    assert cue["read_request"]["offset"] == essential_end
    assert not _essential_report_visible(
        [first, page(2000, essential_end - 1)], saved["report_ref"], report,
    )
    incomplete_cue = WorkingContext(store)._peer_answer_review_cue(
        store.get(**saved["request_ref"]), store.get(**saved["answer_ref"]),
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_id="context:synthetic-review",
        visible_messages=[first, page(2000, essential_end - 1)],
    )
    assert incomplete_cue.get("report_delivery") != "essential_in_current_input"
    assert not _essential_report_visible(
        [first, page(2000, essential_end, text="?" + encoded[2001:essential_end])],
        saved["report_ref"], report,
    )
    assert not _essential_report_visible(
        [first, page(2000, essential_end, pointer={
            "kind": "report", "id": "other", "version": 1,
        })], saved["report_ref"], report,
    )


@pytest.mark.parametrize(("split", "backread"), [
    (False, False), (True, False), (True, True),
])
def test_review_is_accepted_only_after_essential_report_reaches_current_captured_input(
    tmp_path, monkeypatch, split, backread,
):
    monkeypatch.setattr(socket.socket, "connect", lambda *_a, **_k: (
        (_ for _ in ()).throw(AssertionError("No network expected"))))
    monkeypatch.setattr(socket.socket, "connect_ex", lambda *_a, **_k: (
        (_ for _ in ()).throw(AssertionError("No network expected"))))
    monkeypatch.setattr(GroqCredentialProfiles, "is_enabled", lambda *_a: True)
    monkeypatch.setattr(GroqCredentialProfiles, "is_run_enabled", lambda *_a: True)
    request_id = "essential-review-request"
    question = "Does the synthetic peer appraisal resolve the bounded question?"
    report_text = "Synthetic appraisal. " + ("x" * 2100 if split else "Short supported answer.")
    sent_reviews = []
    reader_offsets = []
    host = None

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        view = json.loads(packet["messages"][-1]["content"])
        if serialized_peer_name(packet) == "Mxra":
            incoming = view["incoming_request"]
            return tool("publish_result", {
                "title": "Synthetic appraisal", "text": report_text,
                "citations": [{"source_id": host._control(
                    run.run_id, "agent-critique")["body"]["source_refs"][0]["id"],
                    "span_id": "supplied-1"}],
                "limitations": ["Synthetic source only"],
                "answer_request_id": incoming["reply"]["answer_request_id"],
            }, 1)
        assert serialized_peer_name(packet) == "Sage"
        previews = view.get("peer_answer_previews", [])
        cues = view.get("peer_answer_review_cues", [])
        preview = previews[0] if previews else None
        cue = cues[0] if cues else None
        report_ref = (preview["report_ref"] if preview else
                      host.store.get(**cue["answer_ref"])["body"]["artifact_ref"])
        report = host.store.get(**report_ref)
        assert report is not None
        complete = bool(preview and preview.get("report_delivery") == "complete_in_input")
        essential = _essential_report_visible(packet["messages"], report_ref, report)
        cue_material = bool(cue and cue.get("report_delivery") == "essential_in_current_input"
                            and cue.get("review_material") == {
                                key: report["body"][key]
                                for key in ("body", "citations", "limitations")
                            })
        if backread and len(reader_offsets) == 2:
            prior = (cue or {}).get("prior_read_progress") or {}
            read = dict(prior.get("backread_request") or cue["read_request"])
            assert read.pop("tool") == "read_context_record"
            assert read["offset"] == 0
            reader_offsets.append(0)
            return tool("read_context_record", read, 10 + len(reader_offsets))
        if complete or essential or cue_material:
            assert report["body"]["body"] == report_text
            assert report["body"]["citations"] and report["body"]["limitations"]
            sent_reviews.append({"messages": packet["messages"],
                                 "report_ref": report_ref, "complete": complete,
                                 "essential": essential, "cue_material": cue_material})
            pointer = preview or cue
            return tool("review_peer_answer", {
                "request_id": pointer["request_ref"]["id"],
                "answer_id": pointer["answer_ref"]["id"],
                "disposition": "answered",
                "reason": "The checked appraisal and its limitations resolve the question.",
            }, 100 + len(reader_offsets))
        assert cue is not None
        read = dict(cue["read_request"])
        assert read.pop("tool") == "read_context_record"
        reader_offsets.append(read["offset"])
        return tool("read_context_record", read, 10 + len(reader_offsets))

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id=f"essential-review-{'split' if split else 'one-page'}",
            question="Review a synthetic peer appraisal.",
            evidence_text="Synthetic permitted source text for the peer appraisal.",
            agent_ids=["agent-synthesis", "agent-critique"],
            required_agent_ids=["agent-synthesis", "agent-critique"],
        ))
        sage = host._control(run.run_id, "agent-synthesis")
        mxra = host._control(run.run_id, "agent-critique")
        host._update_control(sage, phase="retry_at", retry_at=time.time() + 86400,
                             waiting_reason="Fixture waits for answer")
        sent = host.mailbox.send_request(
            "essential-review-send", mission_id=sage["body"]["mission_id"],
            request_id=request_id, message_id="essential-review-message",
            requester_id=sage["body"]["actor_id"],
            recipient_id=mxra["body"]["actor_id"], question=question,
            expected_artifact="Synthetic appraisal", cause_ref=sage["body"]["proposal_ref"],
            payload={"question": question}, task_ref=sage["body"]["proposal_ref"],
        )
        assert sent["status"] == "accepted"
        host.mailbox.mark_delivered(
            "essential-review-deliver", mission_id=sage["body"]["mission_id"],
            message_id="essential-review-message",
        )
        _drive_until(host, run.run_id, lambda: bool(host.store.get(
            "mail_request", request_id)["body"]["answer_refs"]))
        if backread:
            completed_reads = []
            advance_tool = host._advance_tool

            def omit_first_page_after_second(control, work):
                is_read = (control["body"].get("tool_call") or {}).get("name") == (
                    "read_context_record"
                )
                advanced = advance_tool(control, work)
                if is_read:
                    completed_reads.append(control["body"]["response_ref"])
                    if len(completed_reads) == 2:
                        current = host._control(run.run_id, "agent-synthesis")
                        host._update_control(
                            current, tool_turn_refs=current["body"]["tool_turn_refs"][-1:],
                        )
                return advanced

            host._advance_tool = omit_first_page_after_second
        host._update_control(host._control(run.run_id, "agent-synthesis"),
                             phase="ready_model", waiting_reason=None, retry_at=None)
        def review_result_saved():
            return any(
                item.get("name") == "review_peer_answer"
                and json.loads(item["content"]).get("status") == "review_saved"
                for record in host.store.records("context_tool_result")
                for item in [json.loads(host.store.read_blob(
                    record["body"]["blob"]["sha256"],
                ))]
            )

        _drive_until(host, run.run_id, review_result_saved)
        assert len(sent_reviews) == 1
        assert bool(reader_offsets) is split
        if backread:
            assert reader_offsets == [0, 2000, 0]
        if split:
            assert sent_reviews[0]["essential"] or sent_reviews[0]["cue_material"]
            assert sent_reviews[0]["complete"] is False
        else:
            assert sent_reviews[0]["complete"] is True
        saved_request = host.store.get("mail_request", request_id)
        assert saved_request["body"]["status"] == "answered"
        assert saved_request["body"]["accepted_answer_ref"]
        results = [json.loads(host.store.read_blob(item["body"]["blob"]["sha256"]))
                   for item in host.store.records("context_tool_result")]
        assert any(item.get("name") == "review_peer_answer"
                   and json.loads(item["content"])["status"] == "review_saved"
                   for item in results)
    finally:
        host.close()


@pytest.mark.parametrize(("combined", "revoke_before_review"), [
    (False, False), (True, False), (False, True),
])
def test_cue_only_peer_review_does_not_dispose_unread_answer(
    tmp_path, monkeypatch, combined, revoke_before_review,
):
    monkeypatch.setattr(socket.socket, "connect", lambda *_a, **_k: (
        (_ for _ in ()).throw(AssertionError("No network expected"))))
    monkeypatch.setattr(socket.socket, "connect_ex", lambda *_a, **_k: (
        (_ for _ in ()).throw(AssertionError("No network expected"))))
    monkeypatch.setattr(GroqCredentialProfiles, "is_enabled", lambda *_a: True)
    monkeypatch.setattr(GroqCredentialProfiles, "is_run_enabled", lambda *_a: True)
    request_id = "unread-peer-review"
    question = "Does this long synthetic report resolve the question?"
    report_text = "A source-free synthetic peer answer. " + "x" * 3100
    seen = []
    host = None

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        role = serialized_peer_name(packet)
        index = json.loads(packet["messages"][-1]["content"])
        if role == "Mxra":
            incoming = index["incoming_request"]
            assert incoming["question"] == question
            return tool("publish_result", {
                "title": "Long synthetic answer", "text": report_text,
                "citations": [{"source_id": host._control(
                    run.run_id, "agent-critique")["body"]["source_refs"][0]["id"],
                    "span_id": "supplied-1"}], "limitations": [],
                "answer_request_id": incoming["reply"]["answer_request_id"],
            }, 1)
        assert role == "Sage" and not seen
        assert not index.get("peer_answer_previews")
        cue = index["peer_answer_review_cues"][0]
        assert cue["question"] == question
        assert cue["read_request"]["tool"] == "read_context_record"
        assert cue.get("report_delivery") != "complete_in_input"
        seen.append(cue)
        review = {
            "request_id": cue["request_ref"]["id"],
            "answer_id": cue["answer_ref"]["id"],
            "disposition": "partly_answered",
            "reason": "Details appear to be missing.",
        }
        if combined:
            assert "peer_turn" in {item["function"]["name"] for item in packet["tools"]}
            review.update(request_version=cue["request_ref"]["version"],
                          answer_version=cue["answer_ref"]["version"])
            return tool("peer_turn", {"review": review, "report": {
                "kind": "revision", "title": "Premature revision",
                "text": "This should not be accepted.",
                "citations": [], "limitations": [],
            }}, 2)
        return tool("review_peer_answer", review, 2)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="unread-peer-review-case", question="Review a peer answer.",
            evidence_text="Synthetic permitted source text for the peer answer.",
            agent_ids=["agent-synthesis", "agent-critique"],
            required_agent_ids=["agent-synthesis", "agent-critique"],
        ))
        sage = host._control(run.run_id, "agent-synthesis")
        mxra = host._control(run.run_id, "agent-critique")
        host._update_control(sage, phase="retry_at", retry_at=time.time() + 86400,
                             waiting_reason="Fixture waits for answer")
        sent = host.mailbox.send_request(
            "unread-review-send", mission_id=sage["body"]["mission_id"],
            request_id=request_id, message_id="unread-review-message",
            requester_id=sage["body"]["actor_id"],
            recipient_id=mxra["body"]["actor_id"], question=question,
            expected_artifact="Long synthetic answer",
            cause_ref=sage["body"]["proposal_ref"], payload={"question": question},
            task_ref=sage["body"]["proposal_ref"],
        )
        assert sent["status"] == "accepted"
        host.mailbox.mark_delivered(
            "unread-review-deliver", mission_id=sage["body"]["mission_id"],
            message_id="unread-review-message",
        )
        _drive_until(host, run.run_id, lambda: bool(host.store.get(
            "mail_request", request_id)["body"]["answer_refs"]))
        if revoke_before_review:
            original_tool_work = host.executor.handlers[("mission-tool", "1")]
            revoked = []

            def revoke_before_tool(spec):
                control = host._control_for_spec(spec)
                if (control["body"].get("tool_call") or {}).get("name") == (
                    "review_peer_answer"
                ) and not revoked:
                    revoke_source(host, sage["body"]["source_refs"][0],
                                  sage["body"]["mission_id"])
                    revoked.append(True)
                return original_tool_work(spec)

            host.executor.handlers[("mission-tool", "1")] = revoke_before_tool
        prior_results = len(host.store.records("context_tool_result"))
        changes = {"phase": "ready_model", "waiting_reason": None, "retry_at": None}
        if not combined:
            changes["input_budget"] = {
                "basis": "qualification_imposed_limit",
                "observed_limit_tokens": 6900, "target_fraction": 1.0,
            }
        host._update_control(host._control(run.run_id, "agent-synthesis"), **changes)
        _drive_until(host, run.run_id, lambda: bool(seen) and (
            len(host.store.records("context_tool_result")) > prior_results
            or host.store.get("mail_request", request_id)["body"]["status"]
            == "partly_answered"))
        saved = host.store.get("mail_request", request_id)
        assert saved["body"]["status"] == "awaiting_review"
        assert saved["body"].get("reviewer_id") is None
        results = [json.loads(host.store.read_blob(item["body"]["blob"]["sha256"]))
                   for item in host.store.records("context_tool_result")]
        reviewed_result = next(item for item in results
                               if item.get("name") == (
                                   "peer_turn" if combined else "review_peer_answer"))
        feedback = json.loads(reviewed_result["content"])
        if revoke_before_review:
            assert revoked == [True]
            assert feedback["status"] == "rejected"
            assert "current peer report access is unavailable" in feedback["next_action"]
            assert "read_request" not in feedback
        if combined:
            assert not any(report["body"].get("body") == "This should not be accepted."
                           for report in host.store.records("report"))
            assert feedback["operations"]["review"]["status"] == "rejected"
            assert feedback["operations"]["report"]["status"] == "blocked_dependency"
        elif not revoke_before_review:
            assert feedback["status"] == "rejected"
            assert feedback["read_request"] == seen[0]["read_request"]
    finally:
        host.close()


@pytest.mark.parametrize("prior_capture", ["captured", "not_captured"])
def test_prior_delivered_pages_do_not_allow_review_after_current_compaction(
    tmp_path, monkeypatch, prior_capture,
):
    """Earlier captured model inputs count even when their pages leave current context."""
    monkeypatch.setattr(socket.socket, "connect", lambda *_a, **_k: (
        (_ for _ in ()).throw(AssertionError("No network expected"))))
    monkeypatch.setattr(socket.socket, "connect_ex", lambda *_a, **_k: (
        (_ for _ in ()).throw(AssertionError("No network expected"))))
    monkeypatch.setattr(GroqCredentialProfiles, "is_enabled", lambda *_a: True)
    monkeypatch.setattr(GroqCredentialProfiles, "is_run_enabled", lambda *_a: True)
    request_id = "paged-prior-peer-review"
    question = "Review the complete synthetic answer."
    report_text = "A bounded synthetic peer answer. " + "x" * 3100
    steps = []
    review_messages = []
    host = None

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        role = serialized_peer_name(packet)
        index = json.loads(packet["messages"][-1]["content"])
        if role == "Mxra":
            incoming = index["incoming_request"]
            return tool("publish_result", {
                "title": "Paged peer answer", "text": report_text,
                "citations": [], "limitations": [],
                "answer_request_id": incoming["reply"]["answer_request_id"],
            }, 1)
        assert role == "Sage"
        cue = index["peer_answer_review_cues"][0]
        assert cue["question"] == question
        windows = [json.loads(message["content"])
                   for message in packet["messages"]
                   if message.get("role") == "tool"
                   and message.get("name") == "read_context_record"]
        if len(steps) < 2:
            read = dict(cue["read_request"])
            name = read.pop("tool")
            steps.append(("read", read["offset"], [item["offset"] for item in windows]))
            return tool(name, read, 10 + len(steps))
        assert len(steps) == 2
        assert windows and all(item["offset"] != 0 for item in windows)
        assert any(item["offset"] > 0 for item in windows)
        steps.append(("review", [item["offset"] for item in windows]))
        review_messages.append(packet["messages"])
        return tool("review_peer_answer", {
            "request_id": cue["request_ref"]["id"],
            "answer_id": cue["answer_ref"]["id"],
            "disposition": "answered",
            "reason": "Both delivered pages contain the complete synthetic assessment.",
        }, 13)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="paged-prior-review-case", question="Review a peer answer.",
            agent_ids=["agent-synthesis", "agent-critique"],
            required_agent_ids=["agent-synthesis", "agent-critique"],
        ))
        sage = host._control(run.run_id, "agent-synthesis")
        mxra = host._control(run.run_id, "agent-critique")
        host._update_control(sage, phase="retry_at", retry_at=time.time() + 86400,
                             waiting_reason="Fixture waits for answer")
        sent = host.mailbox.send_request(
            "paged-prior-send", mission_id=sage["body"]["mission_id"],
            request_id=request_id, message_id="paged-prior-message",
            requester_id=sage["body"]["actor_id"],
            recipient_id=mxra["body"]["actor_id"], question=question,
            expected_artifact="Paged answer", cause_ref=sage["body"]["proposal_ref"],
            payload={"question": question}, task_ref=sage["body"]["proposal_ref"],
        )
        assert sent["status"] == "accepted"
        host.mailbox.mark_delivered(
            "paged-prior-delivery", mission_id=sage["body"]["mission_id"],
            message_id="paged-prior-message",
        )
        _drive_until(host, run.run_id, lambda: bool(host.store.get(
            "mail_request", request_id)["body"]["answer_refs"]))
        other = next(
            response for response in host.store.records("model_response_receipt")
            if host.store.get(**response["body"]["call_ref"])["body"]["instance_id"]
            == mxra["body"]["actor_id"]
        )
        assert _captured_messages(host, sage["body"], other) is None
        completed_reads = []
        advance_tool = host._advance_tool

        def omit_first_read_after_second(control, work):
            is_read = (control["body"].get("tool_call") or {}).get("name") == (
                "read_context_record"
            )
            advanced = advance_tool(control, work)
            if is_read:
                completed_reads.append(control["body"]["response_ref"])
                if len(completed_reads) == 2:
                    current = host._control(run.run_id, "agent-synthesis")
                    host._update_control(
                        current, tool_turn_refs=current["body"]["tool_turn_refs"][-1:],
                    )
                    if prior_capture == "not_captured":
                        first = host.store.get(**completed_reads[1])
                        marker = host.store.get(
                            "model_dispatch_attempt",
                            f"model-dispatch:{first['body']['intent_ref']['id']}",
                        )
                        assert marker["body"]["status"] == "captured"
                        host.store.transact(
                            "simulate-prior-read-without-capture-proof", {},
                            lambda tx: tx.put("model_dispatch_attempt", marker["id"], {
                                **marker["body"], "status": "submitted",
                                "receipt_ref": None,
                            }, expected_version=marker["version"]),
                            mission_id=sage["body"]["mission_id"],
                        )
            return advanced

        host._advance_tool = omit_first_read_after_second
        host._update_control(host._control(run.run_id, "agent-synthesis"),
                             phase="ready_model", waiting_reason=None, retry_at=None)
        def review_saved():
            return any(
                json.loads(host.store.read_blob(result["body"]["blob"]["sha256"]))
                .get("name") == "review_peer_answer"
                for result in host.store.records("context_tool_result")
            )

        _drive_until(host, run.run_id, review_saved)
        assert [step[0] for step in steps] == ["read", "read", "review"]
        assert len(completed_reads) == 2
        prior = _captured_messages(
            host, sage["body"], host.store.get(**completed_reads[1]),
        )
        if prior_capture == "captured":
            assert prior is not None
            report_ref = host.store.get(**host.store.get(
                "mail_request", request_id)["body"]["answer_refs"][0])["body"][
                    "artifact_ref"]
            assert _peer_report_delivery([
                *prior, *review_messages[0],
            ], report_ref)[0] == "complete_in_input"
            assert _peer_report_delivery([
                *prior, *review_messages[0],
            ], {"kind": "report", "id": "different-report", "version": 1})[0] == (
                "unread_in_input"
            )
        else:
            assert prior is None
        request = host.store.get("mail_request", request_id)
        assert request["body"]["status"] == "awaiting_review"
        assert request["body"].get("accepted_answer_ref") is None
    finally:
        host.close()


def test_accepted_review_replay_does_not_recheck_later_unavailable_input(tmp_path):
    store = StateStore(tmp_path)
    saved = _fixture(store)
    mailbox = PeerMailbox(store)
    arguments = {
        "mission_id": "m", "request_id": saved["request_ref"]["id"],
        "reviewer_id": "requester", "answer_id": saved["answer_ref"]["id"],
        "disposition": "answered", "reason": "The complete synthetic answer was read.",
    }
    checked = []
    first = mailbox.review_answer(
        "review-with-exact-input", **arguments,
        require_delivered_input=lambda *_a: checked.append(True),
    )
    assert first["status"] == "accepted" and checked == [True]

    def later_unavailable(*_args):
        raise PeerReviewDeliveryError()

    replay = mailbox.review_answer(
        "review-with-exact-input", **arguments,
        require_delivered_input=later_unavailable,
    )
    assert replay == first
    assert store.get("mail_request", arguments["request_id"])["body"][
        "accepted_answer_ref"] == saved["answer_ref"]
