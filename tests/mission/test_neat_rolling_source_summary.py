"""Offline Neat diagnostic for rolling summaries over a long retained source."""

from __future__ import annotations

import json
import socket
import time

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.evidence.windows import read_source_window
from ora.mission import MissionService
from ora.mission.context import ContextError, WorkingContext
from ora.mission.conversation import read_history
from ora.models.openrouter_profiles import OPENROUTER_MODEL, OpenRouterCredentialProfiles
from ora.models.router import SelectedModelAdapter
from ora.models.session import ModelSession
from ora.state import StateStore
from tests.mission.test_neat_actor_route import _Response
from tests.mission.test_service import ROOT
from tests.mission.test_three_actor_routes import _gemini_profiles

FIRST = "Full-sample early-response summary: medication alone improved fastest."
LATE = ("Appendix Section 117: within the combined exercise-plus-medication arm, "
        "lower-severity participants improved faster initially than higher-severity participants.")
FIRST_NOTE = "The full-sample medication comparison is read; Appendix Section 117 remains to inspect."
SECOND_NOTE = "Section 117 compares severity groups within the combined arm; it is not the full-sample arm comparison."
FIRST_SUMMARY = "Read the full-sample early response: medication alone improved fastest. Need Appendix Section 117."
SECOND_SUMMARY = "Retain the prior full-sample finding; Section 117 instead compares severity within the combined arm."


def _long_source() -> str:
    sections = []
    for section in range(120):
        detail = " ".join(
            f"method-{section:03d}-{item:03d} measure={section * 317 + item * 409} "
            f"visit={item * 613 % 997} allocation={section * 73 + item * 29}"
            for item in range(58)
        )
        special = FIRST if section == 4 else LATE if section == 117 else ""
        sections.append(f"Section {section:03d}. {special}\n{detail}")
    return "\n\n".join(sections)


def _tool_result(packet: dict, name: str) -> dict:
    return next(
        json.loads(message["content"])
        for message in reversed(packet["messages"])
        if message.get("role") == "tool" and message.get("name") == name
    )


def _drive_until(host: MissionService, run_id: str, predicate) -> None:
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        host._drive_run(host._run(run_id))
        if predicate():
            return
        time.sleep(0.01)
    control = host._control(run_id, "agent-neat")
    raise AssertionError(
        "Offline rolling summary did not reach its saved boundary: "
        f"phase={control['body']['phase']} summary={control['body'].get('conversation_summary_ref')} "
        f"responses={len(host.store.records('model_response_receipt'))} "
        f"works={[(item['body'].get('phase'), item['body'].get('status')) for item in host.store.records('executor_work')]}"
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    attempts = []

    def forbidden(*_args, **_kwargs):
        attempts.append("socket")
        raise AssertionError("Rolling summary fixture attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    yield
    assert attempts == []


def test_two_neat_compactions_keep_prior_summary_and_exact_windows_after_restart(
    tmp_path, monkeypatch,
):
    source_text = _long_source()
    assert 290_000 < len(source_text) < 420_000
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-key")
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 1000, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    state = tmp_path / "state"
    packets: list[dict] = []
    current_host = None
    pending_read = None

    def transport(request, *, timeout):
        nonlocal pending_read
        packet = json.loads(request.data)
        packets.append(packet)
        step = len(packets)
        assert packet["model"] == OPENROUTER_MODEL
        assert packet["reasoning"] == {"effort": "medium"}
        assert packet["max_tokens"] == 10000
        if step == 1:
            assert source_text not in json.dumps(packet)
            return _Response(step, tool_name="search_saved_passages",
                             arguments={"query": "full-sample early-response summary"})
        if step == 2:
            found = json.loads(packet["messages"][-1]["content"])[
                "latest_saved_passage_navigation"
            ]
            assert found["coverage"] == "complete_retained_extracted_text"
            assert found["read_choices_from_saved_result"]
            pending_read = {key: value for key, value in
                            found["read_choices_from_saved_result"][0]["read"].items()
                            if key != "tool"}
            return _Response(step, tool_name="read_source_window", arguments=pending_read)
        if step == 3:
            read = _tool_result(packet, "read_source_window")
            assert read["selected_passage_count"] >= 1
            assert FIRST in json.dumps(packet)
            return _Response(step, tool_name="request_capability",
                             arguments={"tool_id": "write_note"})
        if step == 4:
            return _Response(step, tool_name="write_note", arguments={
                "note_id": "rolling-source-interpretation", "category": "checkpoint",
                "text": FIRST_NOTE, "expected_version": 0,
            })
        if step == 5:
            return _Response(step, tool_name="request_capability",
                             arguments={"tool_id": "compact_conversation"})
        if step == 6:
            assert "compact_conversation" in {
                item["function"]["name"] for item in packet["tools"]
            }
            return _Response(step, tool_name="compact_conversation",
                             arguments={"summary": FIRST_SUMMARY})
        assert current_host is not None
        if step == 7:
            assert FIRST_SUMMARY in json.dumps(packet)
            return _Response(step, tool_name="search_saved_passages",
                             arguments={"query": "Appendix Section 117"})
        if step == 8:
            found = json.loads(packet["messages"][-1]["content"])[
                "latest_saved_passage_navigation"
            ]
            assert found["read_choices_from_saved_result"]
            pending_read = {key: value for key, value in
                            found["read_choices_from_saved_result"][0]["read"].items()
                            if key != "tool"}
            return _Response(step, tool_name="read_source_window", arguments=pending_read)
        if step == 9:
            read = _tool_result(packet, "read_source_window")
            assert read["selected_passage_count"] >= 1
            assert LATE in json.dumps(packet)
            return _Response(step, tool_name="write_note", arguments={
                "note_id": "rolling-source-interpretation", "category": "checkpoint",
                "text": SECOND_NOTE, "expected_version": 1,
            })
        if step == 10:
            return _Response(step, tool_name="compact_conversation",
                             arguments={"summary": SECOND_SUMMARY})
        if step == 11:
            assert SECOND_SUMMARY in json.dumps(packet)
            return _Response(step)
        raise AssertionError("Fixture stops after second-summary delivery")

    def open_host():
        adapter = SelectedModelAdapter(tmp_path)
        adapter.openrouter.transport = transport
        return MissionService(
            ROOT, state,
            model_session=ModelSession(StateStore(state), ROOT, adapter=adapter),
            gemini_profiles=gemini_profiles,
            openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
            execution_mode="offline_test", start_supervisor=False,
        )

    host = open_host()
    current_host = host
    run_id = host.start(LiveStartRequest(
        request_id="neat-rolling-source-summary",
        question="Compare the full-sample early response with Appendix Section 117.",
        evidence_text=source_text, agent_ids=["agent-neat"],
    )).run_id
    try:
        _drive_until(host, run_id, lambda: (
            len(packets) == 6
            and bool(host._control(run_id, "agent-neat")["body"].get("conversation_summary_ref"))
            and host._control(run_id, "agent-neat")["body"]["phase"] == "ready_model"
        ))
        first_summary_ref = host._control(run_id, "agent-neat")["body"][
            "conversation_summary_ref"
        ]
        first_summary = host.store.get(**first_summary_ref)
        assert first_summary["body"]["text"] == FIRST_SUMMARY
        first_call = min(host.store.records("agent_call"), key=lambda item: item["created_at"])
        first_budget = host.store.get("mission_call_budget", first_call["id"])["body"]
        assert first_budget["source_turn_mode"] == "source_free_recovery"
        assert first_budget["exact_complete_request_estimate_tokens"] <= 50_000
        first_window = host.store.records("source_read_window")[0]
        first_passage = host.store.get(**first_window["body"]["passage_refs"][0])
        assert FIRST in first_passage["body"]["text"]
        old_packet_count = len(packets)
        host.close()
        host = open_host()
        current_host = host
        assert len(packets) == old_packet_count
        _drive_until(host, run_id, lambda: (
            len(packets) == 10
            and host._control(run_id, "agent-neat")["body"].get(
                "conversation_summary_ref") != first_summary_ref
            and host._control(run_id, "agent-neat")["body"]["phase"] == "ready_model"
        ))
        second_summary_ref = host._control(run_id, "agent-neat")["body"][
            "conversation_summary_ref"
        ]
        second_summary = host.store.get(**second_summary_ref)
        archive = host.store.get(**second_summary["body"]["archive_ref"])
        assert archive["body"]["prior_summary_ref"] == first_summary_ref
        assert second_summary["body"]["text"] == SECOND_SUMMARY
        assert first_window["body"]["copy_ref"] in second_summary["body"][
            "source_dependency_refs"
        ]
        note = host.store.get("working_note", "rolling-source-interpretation")
        assert note["version"] == 2 and note["body"]["text"] == SECOND_NOTE
        assert host.store.get("working_note", note["id"], 1)["body"]["text"] == FIRST_NOTE
        windows = host.store.records("source_read_window")
        assert len(windows) == 2
        late_window = next(item for item in windows if item["id"] != first_window["id"])
        late_passage = host.store.get(**late_window["body"]["passage_refs"][0])
        assert LATE in late_passage["body"]["text"]

        host.close()
        host = open_host()
        current_host = host
        _drive_until(host, run_id, lambda: len(packets) == 11)
        assert SECOND_SUMMARY in json.dumps(packets[10])
        latest_intent = max(host.store.records("model_request_intent"),
                            key=lambda item: item["created_at"])
        saved_packet = json.loads(host.store.read_blob(
            latest_intent["body"]["blob"]["sha256"]
        ))
        assert saved_packet["native_request"] == packets[10]
        assert host.store.get(**ref(first_window))["body"] == first_window["body"]
        assert host.store.get(**ref(late_window))["body"] == late_window["body"]
        for number, window in enumerate((first_window, late_window)):
            body = window["body"]
            reread = read_source_window(
                host.evidence, f"rolling-exact-backread-{number}", body["copy_ref"],
                block_offset=body["block_offset"], block_limit=body["block_limit"],
                char_offset=body["char_offset"], char_limit=body["char_limit"],
            )
            assert reread["passage_refs"] == body["passage_refs"]
            assert host.store.get(**reread["passage_refs"][0])["body"]["text"] == (
                first_passage if number == 0 else late_passage
            )["body"]["text"]

        control = host._control(run_id, "agent-neat")
        copy_ref = control["body"]["source_refs"][0]
        use = host.store.resolve("source_use.copy", f"{copy_ref['id']}:{copy_ref['version']}")

        def revoke(tx):
            return ref(tx.put("source_use", use["id"], {
                **use["body"], "allowed_uses": [], "policy_status": "revoked",
            }, expected_version=use["version"]))

        host.store.transact("rolling-source-revoke", {}, revoke,
                            mission_id=control["body"]["mission_id"])
        access = WorkingContext(host.store).conversation_summary_access(
            second_summary, mission_id=control["body"]["mission_id"],
            actor_id=control["body"]["actor_id"], task_id=control["body"]["task_id"],
        )
        assert access["status"] == "data_unavailable_due_source_use"
        hidden_note = host.notes.read(
            mission_id=control["body"]["mission_id"],
            actor_id=control["body"]["actor_id"], task_id=control["body"]["task_id"],
            note_id="rolling-source-interpretation",
        )
        assert "text" not in hidden_note["body"]
        with pytest.raises(ContextError, match="source use is unavailable"):
            read_history(
                host.context, archive_id=archive["id"],
                mission_id=control["body"]["mission_id"],
                actor_id=control["body"]["actor_id"], task_id=control["body"]["task_id"],
                cursor=0, limit=1800, projection_sha256="",
            )
    finally:
        host.close()
