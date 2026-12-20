"""Current task direction survives a checked source read in a Qwen request."""

from __future__ import annotations

import json

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.models.profiles import QWEN_MODEL
from tests.mission.test_service import service
from tests.mission.test_single_source_qwen_window import (
    MARKER,
    _stage_html,
    _SyntheticLimit,
    _window_turn,
)
from tests.mission.test_user_input_delivery import _command


def test_short_direction_and_checked_source_reach_followup_packet(tmp_path, monkeypatch):
    direction = (
        "For this same task, explain how the synthetic heat observation changes "
        "the preliminary interpretation. Keep the original question and its "
        "source-use limits; distinguish the checked passage from any whole-source "
        "claim, and say what the passage does not establish."
    )
    assert len(direction) < 400
    host = service(tmp_path, monkeypatch, lambda *_args, **_kwargs: None)
    host.provider_limit_cache = _SyntheticLimit()
    try:
        run = host.start(LiveStartRequest(
            request_id="synthetic-qwen-late-direction",
            question="Summarize the checked synthetic heat passage.",
            scope="Use only the supplied local source.",
            agent_ids=["agent-synthesis"],
            agent_models={"agent-synthesis": {
                "model": QWEN_MODEL, "max_completion_tokens": 960,
                "reasoning_effort": "medium",
            }},
        ))
        copy_ref, _use_ref, offset = _stage_html(host, run.run_id)
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        control = host._control(run.run_id, "agent-synthesis")
        first_call = control["body"]["call_ref"]
        first_intent = host.store.get(
            "model_request_intent", f"model-intent:{first_call['id']}:{first_call['version']}",
        )
        first_raw = host.store.read_blob(first_intent["body"]["blob"]["sha256"])
        window, response = _window_turn(host, control, copy_ref, offset, 1)
        assert MARKER in window["passages"][0]["text_preview"]
        host._update_control(
            control, phase="ready_model", response_ref=response,
            tool_turn_refs=[response],
            selected_passage_refs={copy_ref["id"]: window["passage_refs"]},
            read_window_refs=[window["window_ref"]],
        )
        saved = host.submit_user_input(_command(host, run.run_id, direction))
        assert host._schedule_model(host._control(run.run_id, "agent-synthesis"))
        control = host._control(run.run_id, "agent-synthesis")
        call = control["body"]["call_ref"]
        intent = host.store.get(
            "model_request_intent", f"model-intent:{call['id']}:{call['version']}",
        )
        raw = host.store.read_blob(intent["body"]["blob"]["sha256"])
        packet = json.loads(raw)
        index = json.loads(packet["messages"][-1]["content"])
        pointer = saved.input_ref.model_dump()
        assert raw != first_raw
        assert packet["model"] == QWEN_MODEL
        assert intent["body"]["source_refs"] == [copy_ref]
        assert MARKER in raw.decode()
        assert index["task"]["objective"] == "Summarize the checked synthetic heat passage."
        assert index["run_scope"]["scope_preview"] == "Use only the supplied local source."
        assert host.context._source_status(host.store.get(**copy_ref))["model_input_status"] == "permitted"
        if exact := index.get("current_user_direction"):
            assert exact["ref"] == pointer and exact["text"] == direction
        else:
            cue = index["current_user_inputs"]
            assert cue["direction"]["ref"] == pointer
            assert cue["reader"]["tool"] == "read_context_record"
            assert cue["reader"]["inclusion_id"] == index["older_records"]["inclusion_id"]
            attached = {item["function"]["name"] for item in packet["tools"]}
            assert ("read_context_record" in attached
                    or "request_capability" in attached and
                    "read_context_record" in call["body"]["permitted_tools"])
        assert ref(host.store.get(**pointer)) == pointer
    finally:
        host.close()
