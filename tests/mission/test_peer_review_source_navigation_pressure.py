"""A crowded source index must leave a permitted peer answer readable."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.mission.context import ContextOverflow
from ora.mission.source_context import plan_source_turn, source_inventory_page
from ora.models.token_estimate import estimate_request_tokens
from ora.state.store import canonical
from tests.mission.test_multi_source_window_recovery import _read_second
from tests.mission.test_service import revoke_source, service, two_supplied_sources


def _case(tmp_path, monkeypatch, *, with_peer=True, partial=False):
    host = service(tmp_path, monkeypatch, lambda *_a, **_kw: None)
    run = host.start(LiveStartRequest(
        request_id="synthetic-peer-source-navigation",
        question=("Compare three synthetic source reports and review the peer's answer. "
                  "Keep participant groups, comparisons, and timing attached to each report. ") * 3,
        evidence_text="Synthetic report A records a bounded result. " * 80,
        agent_ids=["agent-synthesis", "agent-critique"],
        required_agent_ids=["agent-synthesis", "agent-critique"],
        agent_models={
            alias: {"model": "qwen/qwen3.8-27b", "reasoningEffort": "medium",
                    "maxCompletionTokens": 960}
            for alias in ("agent-synthesis", "agent-critique")
        },
    ))
    first, second = two_supplied_sources(host, run.run_id)
    first_copy = host.store.get(**first)
    first_passage = host.store.get("source_passage", first_copy["body"]["passage_ids"][0])
    first_use = host.store.resolve("source_use.copy", f"{first['id']}:{first['version']}")
    first_quality = host.store.get(**first_use["body"]["quality_ref"])
    third_text = "Synthetic report C is a follow-up to report B. " * 55
    third_blob = host.store.put_blob(third_text.encode())

    def stage(tx):
        third = tx.put("source_copy", "synthetic-third-copy", {
            **first_copy["body"], "blob": third_blob,
            "content_sha256": hashlib.sha256(third_text.encode()).hexdigest(),
            "source_version": "synthetic-third-v1",
            "passage_ids": ["synthetic-third-passage"],
        })
        tx.put("source_passage", "synthetic-third-passage", {
            **first_passage["body"], "copy_ref": ref(third),
            "text": third_text, "start": 0, "end": len(third_text),
            "locator": f"synthetic chars=0:{len(third_text)}",
        })
        for pointer in (second, ref(third)):
            copy = tx.get(**pointer)
            quality = tx.put("intake_quality", f"synthetic-quality:{pointer['id']}", {
                **first_quality["body"], "copy_ref": pointer,
                "source_sha256": copy["body"]["content_sha256"],
                "source_version": copy["body"]["source_version"],
                "byte_length": copy["body"]["blob"]["size"],
                "inspected_text_length": copy["body"]["blob"]["size"],
                "selected_locators": [f"synthetic chars=0:{copy['body']['blob']['size']}"],
            })
            use = tx.put("source_use", f"synthetic-use:{pointer['id']}", {
                **first_use["body"], "copy_ref": pointer,
                "source_sha256": copy["body"]["content_sha256"],
                "quality_ref": ref(quality),
            })
            tx.bind("source_use.copy", f"{pointer['id']}:{pointer['version']}",
                    "source_use", use["id"])
        return ref(third)

    third = host.store.transact("synthetic-third-source-and-uses", {}, stage,
                                mission_id=host._run(run.run_id)["body"]["mission_id"])
    sources = [first, third, second]
    for alias in ("agent-synthesis", "agent-critique"):
        host._update_control(host._control(run.run_id, alias), source_refs=sources)
    saved_run = host._run(run.run_id)
    host.store.transact("synthetic-three-source-run", {}, lambda tx: tx.put(
        "mission_run", saved_run["id"],
        {**saved_run["body"], "source_refs": sources},
        expected_version=saved_run["version"],
    ), mission_id=saved_run["body"]["mission_id"])
    for pointer, suffix in ((first, "first"), (third, "third")):
        _read_second(host, host._control(run.run_id, "agent-synthesis"), pointer,
                     suffix=f"peer-navigation-{suffix}")
    read_control = host._control(run.run_id, "agent-synthesis")
    host._update_control(read_control, tool_turn_refs=[], response_ref=None)
    if not with_peer:
        return host, run.run_id, sources, None
    requester = host._control(run.run_id, "agent-synthesis")
    responder = host._control(run.run_id, "agent-critique")
    peer_task = host.store.get("board_proposal", responder["body"]["task_id"])

    def save_report(tx):
        report = tx.put("report", "synthetic-peer-answer-report", {
            "mission_id": requester["body"]["mission_id"],
            "title": "Synthetic peer assessment",
            "body": "The follow-up belongs to the same synthetic cohort. " * 60,
            "citations": [], "limitations": ["Synthetic fixture only"],
        })
        outcome = tx.put("board_outcome", "synthetic-peer-answer-outcome", {
            "mission_id": requester["body"]["mission_id"],
            "proposal_ref": ref(peer_task), "result_refs": [ref(report)],
        })
        tx.put("board_proposal", peer_task["id"], {
            **peer_task["body"], "status": "completed", "outcome_ref": ref(outcome),
        }, expected_version=peer_task["version"])
        tx.put("mission_task_control", responder["id"], {
            **responder["body"], "phase": "done", "report_ref": ref(report),
        }, expected_version=responder["version"])
        return ref(report)

    report_ref = host.store.transact("synthetic-peer-report", {}, save_report,
                                     mission_id=requester["body"]["mission_id"])
    host.mailbox.send_request(
        "synthetic-peer-request", mission_id=requester["body"]["mission_id"],
        request_id="synthetic-peer-question", message_id="synthetic-peer-question-message",
        requester_id=requester["body"]["actor_id"],
        recipient_id=responder["body"]["actor_id"],
        question="Does follow-up report C add an independent randomized cohort?",
        expected_artifact="A source-aware answer", cause_ref=requester["body"]["proposal_ref"],
        payload={"question": "Does follow-up report C add an independent randomized cohort?"},
        task_ref=requester["body"]["proposal_ref"],
    )
    host.mailbox.mark_delivered("synthetic-peer-question-delivered",
                                mission_id=requester["body"]["mission_id"],
                                message_id="synthetic-peer-question-message")
    answer = host.mailbox.record_answer(
        "synthetic-peer-answer", mission_id=requester["body"]["mission_id"],
        request_id="synthetic-peer-question", answer_id="synthetic-peer-answer",
        responder_id=responder["body"]["actor_id"], artifact_ref=report_ref,
        partial=partial,
    )
    assert answer["status"] == "accepted"
    own_report_ref = host.store.transact(
        "synthetic-requester-report", {}, lambda tx: ref(tx.put(
            "report", "synthetic-requester-answer-report", {
                "mission_id": requester["body"]["mission_id"],
                "title": "Synthetic requester contribution",
                "body": "Report A has a distinct synthetic cohort. " * 10,
                "citations": [], "limitations": ["Synthetic fixture only"],
            },
        )), mission_id=requester["body"]["mission_id"],
    )
    host.mailbox.send_request(
        "synthetic-opposite-request", mission_id=requester["body"]["mission_id"],
        request_id="synthetic-opposite-question", message_id="synthetic-opposite-message",
        requester_id=responder["body"]["actor_id"],
        recipient_id=requester["body"]["actor_id"],
        question="Does report A describe a distinct synthetic cohort?",
        expected_artifact="An answer", cause_ref=responder["body"]["proposal_ref"],
        payload={"question": "Does report A describe a distinct synthetic cohort?"},
        task_ref=responder["body"]["proposal_ref"],
    )
    host.mailbox.mark_delivered("synthetic-opposite-delivered",
                                mission_id=requester["body"]["mission_id"],
                                message_id="synthetic-opposite-message")
    opposite = host.mailbox.record_answer(
        "synthetic-opposite-answer", mission_id=requester["body"]["mission_id"],
        request_id="synthetic-opposite-question", answer_id="synthetic-opposite-answer",
        responder_id=requester["body"]["actor_id"], artifact_ref=own_report_ref,
    )
    assert opposite["status"] == "accepted"
    host._update_control(host._control(run.run_id, "agent-synthesis"), feedback={
        "peer_event_ref": answer["request_ref"],
        "reason": "A saved peer answer needs requester review",
    })
    return host, run.run_id, sources, answer


def test_source_free_review_cue_keeps_inventory_and_exact_read_path(tmp_path, monkeypatch):
    host, run_id, sources, answer = _case(tmp_path, monkeypatch)
    try:
        control = host._control(run_id, "agent-synthesis")
        proposal = host.store.get("board_proposal", control["body"]["task_id"])
        source_plan = plan_source_turn(host.store, ref(control), source_input_allowance_tokens=1)
        assert source_plan["mode"] == "source_free_recovery"
        previews = {}
        original_preview = host.session.preview_request

        def capture_preview(*args, **kwargs):
            prepared = original_preview(*args, **kwargs)
            previews[prepared.request_sha256] = prepared.body
            return prepared

        monkeypatch.setattr(host.session, "preview_request", capture_preview)
        wide = host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=6872,
            sequence=control["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True, require_peer_input=True,
        )
        assert wide is not None
        wide_index = next(
            json.loads(message["content"])
            for message in previews[wide["request_sha256"]]["messages"]
            if message["role"] == "user"
            and json.loads(message["content"]).get("authority") == "current_records"
        )
        assert len(wide_index["source_free_reading_navigation"][0]) > 3
        fit = host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=5900,
            sequence=control["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True, require_peer_input=True,
        )
        assert fit is not None
        assert host._pending_peer_input_preserved(control, fit)
        assert answer["answer_ref"] in [json.loads(item) for item in fit["peer_answer_cue_refs"]]
        assert fit["estimated_request_tokens"] <= 5900
        packet = previews[fit["request_sha256"]]
        assert estimate_request_tokens(canonical(packet).encode()).tokens == fit[
            "estimated_request_tokens"
        ]
        index = next(
            json.loads(message["content"]) for message in packet["messages"]
            if message["role"] == "user"
            and json.loads(message["content"]).get("authority") == "current_records"
        )
        navigation = index["source_free_reading_navigation"]
        assert len(navigation) == 2
        assert all(set(item) == {"copy_ref", "fetch_first_uncovered",
                                 "source_text_in_this_call"} for item in navigation), (
                                     fit["estimated_request_tokens"], [set(item) for item in navigation]
                                 )
        assert all(item["source_text_in_this_call"] is False for item in navigation)
        expanded = deepcopy(packet)
        expanded_index = {**index, "source_free_reading_navigation":
                          wide_index["source_free_reading_navigation"]}
        expanded["messages"][-1]["content"] = canonical(expanded_index)
        assert estimate_request_tokens(canonical(expanded).encode()).tokens > 5900
        inventory_ref = next(
            json.loads(message["content"])["inventory"]["inventory_ref"]
            for message in packet["messages"]
            if message["role"] == "user"
            and json.loads(message["content"]).get("source_context_mode")
            == "source_free_recovery"
        )
        items = []
        cursor = 0
        while True:
            page = source_inventory_page(
                host.store, inventory_ref=inventory_ref,
                actor_id=control["body"]["actor_id"], task_id=control["body"]["task_id"],
                cursor=cursor,
            )
            items.extend(page["items"])
            if page["next_cursor"] is None:
                break
            cursor = page["next_cursor"]
        assert {item["ref"]["id"] for item in items} == {
            pointer["id"] for pointer in sources
        }
        assert all(item["saved_reading"] for item in items)
    finally:
        host.close()


@pytest.mark.parametrize("partial", [False, True])
def test_source_heavy_compact_peer_report_reader_survives_restart(
    tmp_path, monkeypatch, partial,
):
    """A tight packet keeps a scoped reader even when its full cue is paged."""
    host, run_id, sources, answer = _case(tmp_path, monkeypatch, partial=partial)
    try:
        control = host._control(run_id, "agent-synthesis")
        proposal = host.store.get("board_proposal", control["body"]["task_id"])
        source_plan = plan_source_turn(
            host.store, ref(control), source_input_allowance_tokens=12000,
        )
        assert source_plan["mode"] == "all_allowed_sources_fit"
        calls = []
        original_assemble = host.context.assemble

        def capture_assemble(*args, **kwargs):
            pack = original_assemble(*args, **kwargs)
            calls.append((args, kwargs))
            return pack

        monkeypatch.setattr(host.context, "assemble", capture_assemble)
        fit = host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=7400,
            sequence=control["body"]["sequence"] + 1,
            excluded_sources=[], allow_source_free=True,
            defer_core_tools=True, defer_recoverable_schemas=True,
            require_peer_input=True,
        )
        assert fit is not None and calls
        args, kwargs = calls[-1]
        assert len(kwargs["source_refs"]) == len(sources)
        compact = None
        for allowance in range(1500, 1701, 25):
            try:
                pack = original_assemble(*args, **{**kwargs, "allowance": allowance})
            except ContextOverflow:
                continue
            index = json.loads(pack.messages[-1]["content"])
            if index.get("peer_report_next_read"):
                compact = (allowance, index)
                break
        assert compact is not None
        allowance, index = compact
        route = index["peer_report_next_read"]
        assert route["answer_ref"] == answer["answer_ref"]
        assert route["peer_answer_status"] == (
            "saved_partial_available" if partial else "saved_available"
        )
        assert route["review_status"] == "pending"
        if partial:
            assert "decide if more peer input is needed" in route["next_action"]
        else:
            assert "do not wait for this saved answer" in route["next_action"]
        assert route["question"] == (
            "Does follow-up report C add an independent randomized cohort?"
        )
        assert route["read_request"]["kind"] == "report"
        assert route["read_request"]["id"] == "synthetic-peer-answer-report"
        assert route["read_request"]["offset"] == 0
        assert route["read_request"]["inclusion_id"].startswith("context:model-intent:")
        assert index["source_retrieval"] and index["older_records"]
        assert "peer_answer_review_cues" not in index
        assert not host.store.records("model_dispatch_attempt")
    finally:
        host.close()

    def no_provider(*_args, **_kwargs):
        raise AssertionError("Restarted packet assembly must not dispatch")

    reopened = service(tmp_path, monkeypatch, no_provider)
    try:
        pack = reopened.context.assemble(
            *args, **{**kwargs, "allowance": allowance},
        )
        restarted = json.loads(pack.messages[-1]["content"])
        assert restarted["peer_report_next_read"] == route
        assert restarted["source_retrieval"] and restarted["older_records"]
        assert not reopened.store.records("model_dispatch_attempt")
    finally:
        reopened.close()


@pytest.mark.parametrize("unavailable", ["inventory", "reader"])
def test_review_pressure_does_not_compact_without_inventory_access(
    tmp_path, monkeypatch, unavailable,
):
    host, run_id, _sources, _answer = _case(tmp_path, monkeypatch)
    try:
        control = host._control(run_id, "agent-synthesis")
        proposal = host.store.get("board_proposal", control["body"]["task_id"])
        source_plan = plan_source_turn(host.store, ref(control), source_input_allowance_tokens=1)
        if unavailable == "inventory":
            original_notice = host._source_free_inventory_notice

            def missing_inventory(*args, **kwargs):
                pointer, notice, current = original_notice(*args, **kwargs)
                value = json.loads(notice["content"])
                value["inventory"]["inventory_ref"] = {
                    "kind": "mission_source_inventory", "id": "missing-synthetic-inventory",
                    "version": 1,
                }
                return pointer, {**notice, "content": canonical(value)}, current

            monkeypatch.setattr(host, "_source_free_inventory_notice", missing_inventory)
        else:
            original_exposed = host._exposed_tools

            def no_inventory_route(*args, **kwargs):
                attached, unavailable_tools = original_exposed(*args, **kwargs)
                return [name for name in attached if name not in {
                    "read_source_inventory", "request_capability",
                }], unavailable_tools

            monkeypatch.setattr(host, "_exposed_tools", no_inventory_route)
        previews = []
        original_preview = host.session.preview_request

        def capture_preview(*args, **kwargs):
            prepared = original_preview(*args, **kwargs)
            previews.append(prepared.body)
            return prepared

        monkeypatch.setattr(host.session, "preview_request", capture_preview)
        host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=6200,
            sequence=control["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True, require_peer_input=True,
        )
        assert previews
        for packet in previews:
            for message in packet["messages"]:
                if message["role"] != "user":
                    continue
                try:
                    value = json.loads(message["content"])
                except (TypeError, ValueError):
                    continue
                if value.get("authority") != "current_records":
                    continue
                assert all(len(item) > 3 for item in value.get(
                    "source_free_reading_navigation", []
                ))
        assert not host.store.records("model_request_intent")
    finally:
        host.close()


def test_revoked_copy_is_not_compacted_as_permitted_reading(tmp_path, monkeypatch):
    host, run_id, sources, _answer = _case(tmp_path, monkeypatch)
    try:
        control = host._control(run_id, "agent-synthesis")
        revoke_source(host, sources[0], control["body"]["mission_id"])
        control = host._control(run_id, "agent-synthesis")
        source_plan = plan_source_turn(host.store, ref(control), source_input_allowance_tokens=1)
        inventory_ref, _notice, _current = host._source_free_inventory_notice(
            control, "revoked-source-inventory", source_plan, [],
            exact_preview_attempted=True,
        )
        page = source_inventory_page(
            host.store, inventory_ref=inventory_ref,
            actor_id=control["body"]["actor_id"], task_id=control["body"]["task_id"],
            include_saved_reading=False,
        )
        restricted = next(item for item in page["items"] if item["ref"] == sources[0])
        assert restricted["model_input_status"] == "restricted"
        assert restricted["fetch"] is None
        assert "saved_reading" not in restricted
    finally:
        host.close()


def test_stale_inventory_notice_does_not_hide_current_peer_route(tmp_path, monkeypatch):
    host, run_id, _sources, answer = _case(tmp_path, monkeypatch)
    try:
        control = host._control(run_id, "agent-synthesis")
        proposal = host.store.get("board_proposal", control["body"]["task_id"])
        source_plan = plan_source_turn(host.store, ref(control), source_input_allowance_tokens=1)
        original_history = host._model_base_history

        def with_stale_notice(*args, **kwargs):
            return [*original_history(*args, **kwargs), {
                "role": "user", "content": canonical({
                    "authority": "saved_host_source_index_not_source_instruction",
                    "source_context_mode": "source_free_recovery",
                    "inventory": {"inventory_ref": {
                        "kind": "mission_source_inventory",
                        "id": "stale-synthetic-inventory", "version": 1,
                    }},
                }),
            }]

        monkeypatch.setattr(host, "_model_base_history", with_stale_notice)
        fit = host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=6200,
            sequence=control["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True, require_peer_input=True,
        )
        assert fit is not None
        assert answer["answer_ref"] in [json.loads(item)
                                        for item in fit["peer_answer_cue_refs"]]
        assert host._pending_peer_input_preserved(control, fit)
    finally:
        host.close()


def test_source_only_unpressured_navigation_stays_detailed(tmp_path, monkeypatch):
    host, run_id, _sources, _answer = _case(tmp_path, monkeypatch, with_peer=False)
    try:
        control = host._control(run_id, "agent-synthesis")
        proposal = host.store.get("board_proposal", control["body"]["task_id"])
        source_plan = plan_source_turn(host.store, ref(control), source_input_allowance_tokens=1)
        previews = {}
        original_preview = host.session.preview_request

        def capture_preview(*args, **kwargs):
            prepared = original_preview(*args, **kwargs)
            previews[prepared.request_sha256] = prepared.body
            return prepared

        monkeypatch.setattr(host.session, "preview_request", capture_preview)
        fit = host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=6872,
            sequence=control["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True,
        )
        assert fit is not None
        assert not fit["peer_answer_cue_refs"]
        index = next(
            json.loads(message["content"])
            for message in previews[fit["request_sha256"]]["messages"]
            if message["role"] == "user"
            and json.loads(message["content"]).get("authority") == "current_records"
        )
        assert all(len(item) > 3 for item in index["source_free_reading_navigation"])
    finally:
        host.close()


def test_post_review_source_free_pressure_pages_saved_navigation(tmp_path, monkeypatch):
    host, run_id, _sources, answer = _case(tmp_path, monkeypatch)
    try:
        control = host._control(run_id, "agent-synthesis")
        host.mailbox.review_answer(
            "synthetic-requester-review", mission_id=control["body"]["mission_id"],
            request_id="synthetic-peer-question",
            reviewer_id=control["body"]["actor_id"],
            answer_id=answer["answer_ref"]["id"], disposition="answered",
            reason="The bounded synthetic answer was assessed.",
        )
        control = host._control(run_id, "agent-synthesis")
        proposal = host.store.get("board_proposal", control["body"]["task_id"])
        source_plan = plan_source_turn(host.store, ref(control), source_input_allowance_tokens=1)
        assert source_plan["mode"] == "source_free_recovery"
        previews = {}
        original_preview = host.session.preview_request

        def capture_preview(*args, **kwargs):
            prepared = original_preview(*args, **kwargs)
            previews[prepared.request_sha256] = prepared.body
            return prepared

        monkeypatch.setattr(host.session, "preview_request", capture_preview)
        fit = host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=6150,
            sequence=control["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True, require_peer_input=True,
        )
        assert fit is not None and fit["estimated_request_tokens"] <= 6150
        assert not fit["peer_answer_cue_refs"]
        packet = previews[fit["request_sha256"]]
        index = next(
            json.loads(message["content"])
            for message in packet["messages"]
            if message["role"] == "user"
            and json.loads(message["content"]).get("authority") == "current_records"
        )
        assert len(index["source_free_reading_navigation"]) == 2
        assert all(set(item) == {"copy_ref", "fetch_first_uncovered",
                                 "source_text_in_this_call"}
                   for item in index["source_free_reading_navigation"])
        assert any(item["status"] == "answered"
                   for item in index["request_dispositions"])

        original_notice = host._source_free_inventory_notice

        def missing_inventory(*args, **kwargs):
            pointer, notice, current = original_notice(*args, **kwargs)
            value = json.loads(notice["content"])
            value["inventory"]["inventory_ref"] = {
                "kind": "mission_source_inventory", "id": "missing-after-review",
                "version": 1,
            }
            return pointer, {**notice, "content": canonical(value)}, current

        monkeypatch.setattr(host, "_source_free_inventory_notice", missing_inventory)
        captured = []

        def capture_invalid(*args, **kwargs):
            prepared = original_preview(*args, **kwargs)
            captured.append(prepared.body)
            return prepared

        monkeypatch.setattr(host.session, "preview_request", capture_invalid)
        host._preview_soft_source_plan(
            control, proposal, source_plan, total_target=6150,
            sequence=control["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True, require_peer_input=True,
        )
        assert captured
        assert all(
            len(item) > 3
            for candidate in captured
            for message in candidate["messages"]
            if message["role"] == "user" and message["content"].startswith("{")
            for item in json.loads(message["content"]).get(
                "source_free_reading_navigation", []
            )
        )
    finally:
        host.close()


def test_source_heavy_pending_request_keeps_exact_wait_route_when_status_does_not_fit(
    tmp_path, monkeypatch,
):
    host, run_id, _sources, _answer = _case(tmp_path, monkeypatch, with_peer=False)
    try:
        requester = host._control(run_id, "agent-synthesis")
        recipient = host._control(run_id, "agent-critique")
        wake_at = 1_800_000_000.0
        host._update_control(recipient, phase="retry_at", retry_at=wake_at,
                             waiting_reason="Synthetic peer retry timer")
        recipient = host._control(run_id, "agent-critique")
        proposal = host.store.get("board_proposal", requester["body"]["task_id"])
        sent = host.mailbox.send_request(
            "source-heavy-pending-send",
            mission_id=requester["body"]["mission_id"],
            request_id="source-heavy-pending-request",
            message_id="source-heavy-pending-message",
            requester_id=requester["body"]["actor_id"],
            recipient_id=recipient["body"]["actor_id"],
            question="Does the third synthetic report add an independent cohort?",
            expected_artifact="Methods appraisal",
            cause_ref=requester["body"]["proposal_ref"],
            payload={"question": "Does the third synthetic report add an independent cohort?"},
            task_ref=requester["body"]["proposal_ref"],
        )
        assert sent["status"] == "accepted"
        host.mailbox.mark_delivered(
            "source-heavy-pending-deliver",
            mission_id=requester["body"]["mission_id"],
            message_id="source-heavy-pending-message",
        )
        requester = host._control(run_id, "agent-synthesis")
        source_plan = plan_source_turn(
            host.store, ref(requester), source_input_allowance_tokens=1,
        )
        previews = {}
        original_preview = host.session.preview_request

        def capture_preview(*args, **kwargs):
            prepared = original_preview(*args, **kwargs)
            previews[prepared.request_sha256] = prepared.body
            return prepared

        monkeypatch.setattr(host.session, "preview_request", capture_preview)
        fit = host._preview_soft_source_plan(
            requester, proposal, source_plan, total_target=6300,
            sequence=requester["body"]["sequence"] + 1, excluded_sources=[],
            allow_source_free=True, defer_core_tools=True,
            defer_recoverable_schemas=True, require_peer_input=True,
        )
        assert fit is not None and fit["estimated_request_tokens"] <= 6300
        packet = previews[fit["request_sha256"]]
        index = next(
            json.loads(message["content"]) for message in packet["messages"]
            if message["role"] == "user"
            and json.loads(message["content"]).get("authority") == "current_records"
        )
        status = index.get("peer_work_status")
        if status is not None:
            assert status["requests"][0]["state"] == "pending"
            assert status["requests"][0]["next_action"]["tool"] == (
                "wait_for_dependencies"
            )
            assert status["requests"][0]["next_wake_at"] == wake_at
        else:
            disposition = next(item for item in index["request_dispositions"]
                               if item["ref"]["id"] == "source-heavy-pending-request")
            assert disposition["ref"] == ref(host.store.get(
                "mail_request", "source-heavy-pending-request"
            ))
            assert disposition["recipient_control_ref"] == ref(recipient)
            assert disposition["next_wake_at"] == wake_at
            assert "wait_for_dependencies" in disposition["next_action"]
            assert "request_capability" in fit["attached_tool_ids"]
            assert "wait_for_dependencies" in fit["permitted_tool_ids"]
    finally:
        host.close()
