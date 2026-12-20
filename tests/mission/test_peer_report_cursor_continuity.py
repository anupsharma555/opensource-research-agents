"""A captured prior report page keeps its exact continuation after compaction."""

from __future__ import annotations

import hashlib
import json

from ora.coordination.board import ref
from ora.mission.context import WorkingContext
from ora.state import StateStore
from ora.state.store import canonical
from tests.mission.test_context import bind_no_source_pack
from tests.mission.test_peer_answer_preview import _fixture, _pack


def _captured_read(store, context, saved, window, label, *, delivered=True,
                   dispatch_captured=True):
    tool_id = f"{label}-tool"
    response_blob = store.put_blob(canonical({"content": None, "tool_calls": [{
        "id": tool_id, "type": "function", "function": {
            "name": "read_context_record", "arguments": "{}",
        },
    }]}).encode())
    prior = store.transact(f"{label}-read", {}, lambda tx: ref(tx.put(
        "model_response_receipt", f"{label}-read", {
            "mission_id": "m", "task_id": "requester-task",
            "call_ref": saved["call_ref"], "status": "tool_requested",
            "blob": response_blob,
        },
    )), mission_id="m")
    context.save_tool_result(
        f"{label}-result", response_ref=prior, tool_call_id=tool_id,
        name="read_context_record", content=canonical(window),
    )
    messages = ([{"role": "tool", "name": "read_context_record",
                 "tool_call_id": tool_id, "content": canonical(window)}]
                if delivered else [{"role": "user", "content": "Page not delivered"}])
    request_bytes = canonical({"messages": messages}).encode()
    intent = store.transact(f"{label}-intent", {}, lambda tx: ref(tx.put(
        "model_request_intent", f"{label}-intent", {
            "mission_id": "m", "task_id": "requester-task",
            "instance_id": "requester",
            "call_ref": saved["call_ref"],
            "blob": store.put_blob(request_bytes),
            "request_sha256": hashlib.sha256(request_bytes).hexdigest(),
        },
    )), mission_id="m")
    captured = store.transact(f"{label}-captured", {}, lambda tx: ref(tx.put(
        "model_response_receipt", f"{label}-captured", {
            "mission_id": "m", "task_id": "requester-task",
            "call_ref": saved["call_ref"], "intent_ref": intent,
            "request_sha256": hashlib.sha256(request_bytes).hexdigest(),
            "status": "complete", "blob": store.put_blob(b'{}'),
        },
    )), mission_id="m")
    store.transact(f"{label}-dispatch", {}, lambda tx: ref(tx.put(
        "model_dispatch_attempt", f"model-dispatch:{intent['id']}", {
            "status": "captured" if dispatch_captured else "submitted",
            "intent_ref": intent,
            "receipt_ref": captured if dispatch_captured else None,
        },
    )), mission_id="m")
    return prior, captured


def test_prior_sent_report_prefix_survives_compaction_and_restart(tmp_path, monkeypatch):
    store = StateStore(tmp_path)
    saved = _fixture(store, body="Long synthetic methods appraisal. " * 70)
    context, pack, _ = _pack(store, saved, allowance=1800)
    inclusion = bind_no_source_pack(store, context, pack, "peer-cursor")
    window = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=inclusion, pointer=saved["report_ref"],
        offset=0, limit=2000,
    )
    assert window["next_offset"] == 2000
    prior, captured = _captured_read(store, context, saved, window, "first")
    control = {"body": {"mission_id": "m", "actor_id": "requester",
                        "task_id": "requester-task",
                        "tool_turn_refs": [prior, captured]}}
    request = store.get(**saved["request_ref"])
    answer = store.get(**saved["answer_ref"])

    def cue(working, current_control=control):
        return working._peer_answer_review_cue(
            request, answer, mission_id="m", actor_id="requester",
            task_id="requester-task", inclusion_id=inclusion["id"],
            visible_messages=[], control=current_control,
        )

    current = cue(context)
    assert current["read_request"]["offset"] == 2000
    assert current["read_request"]["inclusion_id"] == inclusion["id"]
    assert current["prior_read_progress"] == {
        "status": "prior_sent_prefix_not_current_delivery",
        "prefix_chars": 2000, "total_chars": window["total_chars"],
        "backread_request": {**current["read_request"], "offset": 0},
    }
    assert current["report_delivery"] == "essential_in_current_input"
    assert current["review_material"] == {
        "body": store.get(**saved["report_ref"])["body"]["body"],
        "citations": store.get(**saved["report_ref"])["body"]["citations"],
        "limitations": store.get(**saved["report_ref"])["body"]["limitations"],
    }
    saved_control = store.get("mission_task_control", "requester-control")
    store.transact("peer-cursor-current-control", {}, lambda tx: tx.put(
        "mission_task_control", saved_control["id"], {
            **saved_control["body"], "tool_turn_refs": [prior, captured],
        }, expected_version=saved_control["version"],
    ), mission_id="m")
    _, current_pack, current_index = _pack(store, saved, allowance=5000)
    assert current_index["peer_answer_review_cues"][0]["review_material"] == (
        current["review_material"]
    )
    assert current_pack.messages[-1]["role"] == "user"
    _, tight_pack, tight_index = _pack(store, saved, allowance=3500)
    tight = tight_index["peer_answer_review_cues"][0]
    assert tight["read_request"]["offset"] == 2000
    assert tight["prior_read_progress"]["backread_request"]["offset"] == 0
    assert "review_material" not in tight
    assert tight_pack.estimated_tokens <= 3500
    assert current.get("report_delivery") != "complete_in_input"
    backread = {key: value for key, value in current["prior_read_progress"]["backread_request"].items()
                if key != "tool"}
    reopened = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=inclusion, pointer={key: backread[key] for key in (
            "kind", "id", "version"
        )}, offset=backread["offset"], limit=backread["limit"],
    )
    assert reopened["text"] == window["text"]
    assert cue(WorkingContext(store)) == current  # same saved state after restart

    repeated, recaptured = _captured_read(store, context, saved, window, "repeat")
    control["body"]["tool_turn_refs"].extend((repeated, recaptured))
    assert cue(context)["read_request"]["offset"] == 2000
    unrelated = store.transact("seventy-later-turns", {}, lambda tx: {"refs": [
        ref(tx.put("model_response_receipt", f"later-{number}", {
            "mission_id": "m", "task_id": "requester-task",
            "call_ref": saved["call_ref"], "status": "complete",
            "blob": store.put_blob(b'{}'),
        })) for number in range(70)
    ]}, mission_id="m")
    control["body"]["tool_turn_refs"].extend(unrelated["refs"])
    assert cue(WorkingContext(store))["read_request"]["offset"] == 2000

    with monkeypatch.context() as revoked:
        revoked.setattr("ora.mission.context.report_text_access", lambda *_a: {
            "status": "data_unavailable_due_source_use",
        })
        assert cue(context) is None
    assert cue(context)["read_request"]["offset"] == 2000

    suffix = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=inclusion, pointer=saved["report_ref"],
        offset=2000, limit=2000,
    )
    suffix_read, suffix_captured = _captured_read(store, context, saved, suffix, "suffix")
    control["body"]["tool_turn_refs"].extend((suffix_read, suffix_captured))
    complete_prior = cue(context)
    assert complete_prior.get("report_delivery") != "complete_in_input"
    assert "prior_read_progress" not in complete_prior


def test_current_partial_answer_page_keeps_valid_prior_reader_after_invalid_tool(
    tmp_path, monkeypatch,
):
    store = StateStore(tmp_path)
    saved = _fixture(store, body="A source-pinned synthetic methods appraisal. " * 70)
    context, pack, _index = _pack(store, saved, allowance=1800)
    prior_inclusion = bind_no_source_pack(store, context, pack, "partial-answer-prior")
    answer_window = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=prior_inclusion, pointer=saved["answer_ref"],
        offset=0, limit=2000,
    )
    assert answer_window["related_report_complete"] is False
    old_reader = answer_window["related_report_read_request"]
    assert old_reader["inclusion_id"] == prior_inclusion["id"]
    invalid = {"role": "tool", "name": "read_context_record",
               "content": canonical({"status": "rejected", "effect": "none"})}
    messages = [
        {"role": "tool", "name": "read_context_record",
         "content": canonical(answer_window)},
        invalid,
    ]
    request = store.get(**saved["request_ref"])
    answer = store.get(**saved["answer_ref"])
    current_inclusion_id = "context:model-intent:new-current-call:1"

    def cue(reader: WorkingContext):
        return reader._peer_answer_review_cue(
            request, answer, mission_id="m", actor_id="requester",
            task_id="requester-task", inclusion_id=current_inclusion_id,
            visible_messages=messages, control={"body": {"tool_turn_refs": []}},
        )

    current = cue(context)
    assert current["report_delivery"] == "partial_in_current_tool_result"
    assert current["read_request"] == old_reader
    assert current["read_request"]["inclusion_id"] != current_inclusion_id
    tail = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=prior_inclusion, pointer=saved["report_ref"],
        offset=old_reader["offset"], limit=old_reader["limit"],
    )
    assert tail["text"] and tail["next_offset"] is None
    assert cue(WorkingContext(StateStore(tmp_path, read_only=True))) == current
    with monkeypatch.context() as revoked:
        revoked.setattr("ora.mission.context.report_text_access", lambda *_a: {
            "status": "data_unavailable_due_source_use",
        })
        assert cue(context) is None


def test_saved_but_unsent_report_page_does_not_advance_cursor(tmp_path):
    store = StateStore(tmp_path)
    saved = _fixture(store, body="Long synthetic methods appraisal. " * 100)
    context, pack, _ = _pack(store, saved, allowance=1800)
    inclusion = bind_no_source_pack(store, context, pack, "unsent-peer-cursor")
    window = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=inclusion, pointer=saved["report_ref"],
        offset=0, limit=2000,
    )
    prior, captured = _captured_read(
        store, context, saved, window, "unsent", delivered=False,
    )
    control = {"body": {"mission_id": "m", "actor_id": "requester",
                        "task_id": "requester-task",
                        "tool_turn_refs": [prior, captured]}}
    cue = context._peer_answer_review_cue(
        store.get(**saved["request_ref"]), store.get(**saved["answer_ref"]),
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_id="context:next-turn", visible_messages=[], control=control,
    )
    assert cue["read_request"]["offset"] == 0
    assert "prior_read_progress" not in cue
    assert "review_material" not in cue
    assert cue["read_request"]["kind"] == "report"


def test_unconfirmed_dispatch_does_not_advance_report_cursor(tmp_path):
    store = StateStore(tmp_path)
    saved = _fixture(store, body="Long synthetic methods appraisal. " * 100)
    context, pack, _ = _pack(store, saved, allowance=1800)
    inclusion = bind_no_source_pack(store, context, pack, "unconfirmed-peer-cursor")
    window = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=inclusion, pointer=saved["report_ref"],
        offset=0, limit=2000,
    )
    prior, response = _captured_read(
        store, context, saved, window, "unconfirmed", dispatch_captured=False,
    )
    control = {"body": {"mission_id": "m", "actor_id": "requester",
                        "task_id": "requester-task",
                        "tool_turn_refs": [prior, response]}}
    cue = context._peer_answer_review_cue(
        store.get(**saved["request_ref"]), store.get(**saved["answer_ref"]),
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_id=inclusion["id"], visible_messages=[], control=control,
    )
    assert cue["read_request"]["offset"] == 0
    assert "prior_read_progress" not in cue


def test_serialized_peer_work_status_tracks_only_current_read_after_restart(tmp_path):
    store = StateStore(tmp_path)
    saved = _fixture(store, body="Long synthetic methods appraisal. " * 70)
    context, packed, _ = _pack(store, saved, allowance=1800)
    inclusion = bind_no_source_pack(store, context, packed, "peer-status")
    window = context.read_omitted_record(
        mission_id="m", actor_id="requester", task_id="requester-task",
        inclusion_ref=inclusion, pointer=saved["report_ref"],
        offset=0, limit=2000,
    )
    first, captured = _captured_read(store, context, saved, window, "first")
    control = store.get("mission_task_control", "requester-control")

    def prepared(*, current_turns=(), current_control=control):
        packet = WorkingContext(store).assemble(
            saved["call_ref"], saved["task_ref"],
            control_ref=ref(current_control), tool_turn_refs=current_turns,
            allowance=9000, estimate_tokens=len,
        )
        return json.loads(packet.messages[-1]["content"])

    unread = prepared()
    assert unread["peer_work_status"]["requests"][0]["state"] == "answer_saved"
    assert unread["peer_work_status"]["requests"][0]["next_action"]["arguments"][
        "offset"] == 0

    partial = prepared(current_turns=[first])
    status = partial["peer_work_status"]["requests"][0]
    assert status["state"] == "partial_read"
    assert status["next_action"]["arguments"]["offset"] == 2000
    assert partial["peer_answer_review_cues"][0]["read_request"]["offset"] == 2000

    store.transact("saved-peer-status-turns", {}, lambda tx: tx.put(
        "mission_task_control", control["id"], {
            **control["body"], "tool_turn_refs": [first, captured],
        }, expected_version=control["version"],
    ), mission_id="m")
    restarted_control = store.get("mission_task_control", control["id"])
    restarted = prepared(current_control=restarted_control)
    assert restarted["peer_answer_review_cues"][0]["prior_read_progress"][
        "prefix_chars"] == 2000
    assert restarted["peer_answer_review_cues"][0]["review_material"]["body"] == (
        store.get(**saved["report_ref"])["body"]["body"]
    )
    assert restarted["peer_work_status"]["requests"][0]["state"] == (
        "fully_delivered"
    )
