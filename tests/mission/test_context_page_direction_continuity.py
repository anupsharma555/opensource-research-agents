"""A checked context page remains actionable beside a late direction and long source."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest, LiveUserInputRequest
from ora.coordination.board import ref
from ora.models.profiles import QWEN_MODEL
from ora.models.token_estimate import estimate_request_tokens
from tests.mission.test_selected_window_admission import _saved_tool_request
from tests.mission.test_service import service


@pytest.mark.parametrize("source_repeats,reader_roundtrip", [
    (16, False), (45, False), (45, True),
])
def test_returned_peer_page_route_reaches_next_exact_qwen_packet(
    tmp_path, monkeypatch, source_repeats, reader_roundtrip,
):
    host = service(tmp_path, monkeypatch, lambda *_args, **_kwargs: pytest.fail(
        "Offline page-continuity test attempted provider dispatch",
    ))
    try:
        question = (
            "Compare the early and later synthetic measurements for the supplied "
            "cohort. Keep the two peers' sections distinct, cite the checked source, "
            "and explain what the measurements do not establish."
        )
        source = (
            "Synthetic retained abstract: early response differed while later scores "
            "did not differ statistically; this does not establish equivalence. "
            * source_repeats
        )
        run = host.start(LiveStartRequest(
            request_id=f"synthetic-page-direction-{source_repeats}",
            question=question, scope="Use only the supplied synthetic abstract.",
            evidence_text=source,
            agent_ids=["agent-synthesis", "agent-critique"],
            agent_models={alias: {
                "model": QWEN_MODEL, "reasoning_effort": "none",
                "max_completion_tokens": 1000,
            } for alias in ("agent-synthesis", "agent-critique")},
        ))
        sage = host._control(run.run_id, "agent-synthesis")
        mxra = host._control(run.run_id, "agent-critique")
        task = host.store.get("board_proposal", sage["body"]["task_id"])
        direction = (
            "For this same section, add the early response relationship and separate "
            "it from the later arm comparison. State what the source does not quantify."
        )
        receipt = host.submit_user_input(LiveUserInputRequest(
            request_id="synthetic-late-page-direction", run_id=run.run_id,
            task_id=task["id"], target_agent_id=sage["body"]["actor_id"],
            expected_task_version=task["version"], kind="direction", text=direction,
        ))
        peer_question = "Which synthetic cohort and comparison does this source actually support? " * 7
        sent = host.mailbox.send_request(
            "synthetic-page-peer-request", mission_id=sage["body"]["mission_id"],
            request_id="synthetic-page-peer-request",
            message_id="synthetic-page-peer-message",
            requester_id=mxra["body"]["actor_id"],
            recipient_id=sage["body"]["actor_id"], question=peer_question,
            expected_artifact="A source-aware reply", cause_ref=ref(task),
            payload={"question": peer_question}, task_ref=ref(task),
        )
        assert sent["status"] == "accepted"
        host.mailbox.mark_delivered(
            "synthetic-page-peer-delivery", mission_id=sage["body"]["mission_id"],
            message_id="synthetic-page-peer-message",
        )
        host._update_control(sage, input_budget={
            "basis": "qualification_imposed_limit", "observed_limit_tokens": 6872,
            "target_fraction": 1.0,
        }, requested_capabilities=["read_context_page"])
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        sage = host._control(run.run_id, "agent-synthesis")
        call = host.store.get(**sage["body"]["call_ref"])
        inclusion = host.store.get(
            "context_inclusion", f"context:model-intent:{call['id']}:1",
        )
        omitted = inclusion["body"]["omitted"]
        cursor = next(i for i, item in enumerate(omitted)
                      if item.get("type") == "request")
        page = host.context.read_omitted_page(
            mission_id=sage["body"]["mission_id"],
            actor_id=sage["body"]["actor_id"], task_id=task["id"],
            inclusion_ref=ref(inclusion), cursor=cursor, limit=2,
        )
        assert [item["type"] for item in page["items"]] == ["request", "message"]
        response, result_ref = _saved_tool_request(
            host, sage, response_id="synthetic-peer-page-result",
            tool_id="synthetic-peer-page-call", name="read_context_page",
            arguments={"inclusion_id": inclusion["id"], "cursor": cursor, "limit": 2},
            result=page,
        )
        host._update_control(sage, phase="ready_model", response_ref=response,
                             tool_turn_refs=[response])
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        sage = host._control(run.run_id, "agent-synthesis")
        next_call = host.store.get(**sage["body"]["call_ref"])
        intent = host.store.get(
            "model_request_intent", f"model-intent:{next_call['id']}:1",
        )
        raw = host.store.read_blob(intent["body"]["blob"]["sha256"])
        packet = json.loads(raw)
        index = json.loads(packet["messages"][-1]["content"])
        assert estimate_request_tokens(raw).tokens <= 6872
        assert index["current_user_direction"]["ref"] == receipt.input_ref.model_dump()
        assert index["current_user_direction"]["text"] == direction
        assert index["incoming_request"]["question"] == peer_question
        assert index["incoming_request"]["requester_id"] == mxra["body"]["actor_id"]
        assert index["incoming_request"]["status"] == "unanswered"
        assert index["task"]["objective"] == question
        assert index["run_scope"]["scope_preview"] == (
            "Use only the supplied synthetic abstract."
        )
        source_ref = sage["body"]["source_refs"][0]
        assert source_ref["id"] in raw.decode()
        assert host.context._source_status(host.store.get(**source_ref))[
            "model_input_status"
        ] == "permitted"
        if not any(message.get("role") == "tool"
                   and message.get("name") == "read_context_page"
                   for message in packet["messages"]):
            cue = index["recent_context_page"]
            assert cue["result_ref"] == result_ref
            assert cue["inclusion_id"] == inclusion["id"]
            assert cue["next_cursor"] == page["next_cursor"]
            assert cue["read_message"] == page["items"][1]["read_request"]
        assert sage["body"]["source_refs"] == mxra["body"]["source_refs"]
        if reader_roundtrip:
            setup, _ = _saved_tool_request(
                host, sage, response_id="synthetic-page-reader-setup",
                tool_id="synthetic-page-reader-setup-call",
                name="request_capability",
                arguments={"tool_id": "read_context_record", "purpose": "Read peer message"},
                result={"status": "selected_for_next_turn", "tool_id": "read_context_record"},
            )
            selection = host.store.transact(
                "synthetic-page-reader-selection", {},
                lambda tx: tx.put("mission_capability_selection",
                                  "synthetic-page-reader-selection", {
                                      "source_call_ref": ref(next_call),
                                      "mission_id": sage["body"]["mission_id"],
                                      "actor_id": sage["body"]["actor_id"],
                                      "task_id": sage["body"]["task_id"],
                                      "action": "request_capability",
                                      "tool_id": "read_context_record",
                                      "next_exposed_tools": ["read_context_record"],
                                  }),
                mission_id=sage["body"]["mission_id"],
            )
            host._update_control(
                sage, phase="ready_model", response_ref=setup,
                tool_turn_refs=[response, setup],
                requested_capabilities=["read_context_page", "read_context_record"],
                capability_selection_refs=[ref(selection)],
            )
            assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
            sage = host._control(run.run_id, "agent-synthesis")
            attached_call = host.store.get(**sage["body"]["call_ref"])
            attached_intent = host.store.get(
                "model_request_intent", f"model-intent:{attached_call['id']}:1",
            )
            attached_raw = host.store.read_blob(attached_intent["body"]["blob"]["sha256"])
            attached_packet = json.loads(attached_raw)
            attached_index = json.loads(attached_packet["messages"][-1]["content"])
            assert estimate_request_tokens(attached_raw).tokens <= 6872
            assert "read_context_record" in {
                item["function"]["name"] for item in attached_packet["tools"]
            }
            assert attached_index["current_user_direction"]["text"] == direction
            assert attached_index["incoming_request"]["question"] == peer_question
            card = attached_index["recent_context_page"]
            route = card.get("read_message") or next(
                item.get("read_request") for item in card.get("returned_records", [])
                if item.get("type") == "message"
            )
            assert route == page["items"][1]["read_request"]
            reader = page["items"][1]["read_request"]
            window = host.context.read_omitted_record(
                mission_id=sage["body"]["mission_id"],
                actor_id=sage["body"]["actor_id"], task_id=task["id"],
                inclusion_ref=ref(inclusion),
                pointer={key: reader[key] for key in ("kind", "id", "version")},
                offset=reader["offset"], limit=reader["limit"],
            )
            read, _ = _saved_tool_request(
                host, sage, response_id="synthetic-page-reader-result",
                tool_id="synthetic-page-reader-call", name="read_context_record",
                arguments={key: value for key, value in reader.items() if key != "tool"},
                result=window,
            )
            host._update_control(sage, phase="ready_model", response_ref=read,
                                 tool_turn_refs=[response, setup, read])
            assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
            sage = host._control(run.run_id, "agent-synthesis")
            read_call = host.store.get(**sage["body"]["call_ref"])
            read_intent = host.store.get(
                "model_request_intent", f"model-intent:{read_call['id']}:1",
            )
            read_raw = host.store.read_blob(read_intent["body"]["blob"]["sha256"])
            read_packet = json.loads(read_raw)
            assert estimate_request_tokens(read_raw).tokens <= 6872
            assert any(message.get("role") == "tool"
                       and message.get("name") == "read_context_record"
                       and peer_question in message.get("content", "")
                       for message in read_packet["messages"])
    finally:
        host.close()
