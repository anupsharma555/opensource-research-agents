"""Recipients can acknowledge repeats and point back to useful saved work."""

from __future__ import annotations

import json
import time

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.mission import MissionService
from ora.models.openrouter_profiles import (
    OPENROUTER_ENDPOINT,
    OPENROUTER_MODEL,
    OpenRouterCredentialProfiles,
)
from ora.models.router import SelectedModelAdapter
from ora.models.session import ModelSession
from ora.state import StateStore
from tests.mission.test_neat_actor_route import _Response
from tests.mission.test_peer_request_decline import _drive_until, _last_tool, _role
from tests.mission.test_peer_request_decline import no_network as no_network
from tests.mission.test_service import ROOT, service
from tests.mission.test_three_actor_routes import _gemini_profiles


def _start(host, *, agent_models=None):
    run = host.start(LiveStartRequest(
        request_id="linked-peer-decline", question="Review attendance in a synthetic study.",
        evidence_text="Synthetic study counted attendance at the first scheduled visit.",
        agent_ids=["agent-synthesis", "agent-critique"],
        required_agent_ids=["agent-synthesis", "agent-critique"],
        agent_models=agent_models,
    ))
    sage = host._control(run.run_id, "agent-synthesis")
    mxra = host._control(run.run_id, "agent-critique")
    return run, sage, mxra


def _ask(host, requester, recipient, request_id, question, *, cause=None, deliver=True):
    body = requester["body"]
    message_id = f"message-{request_id}"
    saved = host.mailbox.send_request(
        f"send-{request_id}", mission_id=body["mission_id"],
        request_id=request_id, message_id=message_id, requester_id=body["actor_id"],
        recipient_id=recipient["body"]["actor_id"], question=question,
        expected_artifact="Synthetic appraisal", cause_ref=cause or body["proposal_ref"],
        payload={"question": question}, task_ref=cause or body["proposal_ref"],
    )
    assert saved["status"] == "accepted"
    if deliver:
        host.mailbox.mark_delivered(f"deliver-{request_id}", mission_id=body["mission_id"],
                                    message_id=message_id)
    return host.store.get("mail_request", request_id)


def test_pending_original_remains_open_and_links_require_current_matching_requests(
    tmp_path, monkeypatch,
):
    host = service(tmp_path, monkeypatch, lambda *_a, **_k: pytest.fail("No model expected"))
    try:
        run, sage, mxra = _start(host)
        mission_id = sage["body"]["mission_id"]
        new_catalog, _ = host._tool_registry(mxra)
        assert new_catalog.tools["decline_peer_request"].version == "2"
        run_body = host._run(run.run_id)["body"]
        host._save("mission_run", run.run_id, {**run_body, "peer_request_decline_tool_version": 1},
                   mission_id=mission_id)
        legacy_catalog, _ = host._tool_registry(mxra)
        assert legacy_catalog.tools["decline_peer_request"].version == "1"
        assert "covered_by_request_ref" not in legacy_catalog.tools["decline_peer_request"].schema[
            "properties"
        ]
        original = _ask(host, sage, mxra, "original", "Check attendance.", deliver=False)
        host.mailbox.mark_delivered("deliver-original", mission_id=mission_id,
                                    message_id="message-original")
        current = host.store.get("mail_request", original["id"])
        separate = host.board.propose(
            "other-task", mission_id=mission_id, proposal_id="other-task",
            actor_id=sage["body"]["actor_id"], objective="Review recruitment",
            expected_artifact="Check", next_action="Read the methods",
        )
        cross_task = _ask(host, sage, mxra, "cross-task", "Check attendance.",
                          cause=separate["proposal_ref"])
        reverse = _ask(host, mxra, sage, "reverse", "Check attendance.")
        repeat = _ask(host, sage, mxra, "repeat", "Verify who attended.")
        recheck = _ask(host, sage, mxra, "recheck", "Check the newly added follow-up visits.")
        args = dict(mission_id=mission_id, request_id=repeat["id"],
                    recipient_id=mxra["body"]["actor_id"], expected_version=repeat["version"],
                    reason="The original attendance check already covers this question.")
        for bad in (original, cross_task, reverse, repeat, recheck):
            assert host.mailbox.decline(
                f"reject-{bad['id']}", **args, covered_by_request_ref=ref(bad),
            )["status"] == "rejected"
        assert host.store.get("mail_request", repeat["id"]) == repeat
        saved = host.mailbox.decline("link-repeat", **args, covered_by_request_ref=ref(current))
        assert saved["status"] == "accepted"
        declined = host.store.get(**saved["request_ref"])
        assert declined["body"]["covered_by_request_ref"] == ref(current)
        assert declined["body"]["status"] == "declined"
        assert declined["body"]["answer_refs"] == []
        assert host.store.get("mail_request", current["id"]) == current
        assert host.store.get("mail_request", recheck["id"]) == recheck
        assert current["body"]["status"] == recheck["body"]["status"] == "unanswered"
        assert host.mailbox.decline(
            "link-repeat", **args, covered_by_request_ref=ref(current),
        ) == saved
    finally:
        host.close()


def test_model_links_repeat_to_original_and_requester_reads_its_exact_answer(
    tmp_path, monkeypatch,
):
    original_question = "Did the study count attendance at the first scheduled visit?"
    answer_text = "The count covers attendance at the first scheduled visit only."
    repeat_id = "repeat"
    held_sage = None
    report_ref = None
    read_results = []
    errors = []

    def tool(name, arguments, index):
        return _Response(index, tool_name=name, arguments=arguments)

    def scripted(request):
        assert request.full_url == OPENROUTER_ENDPOINT
        packet = json.loads(request.data)
        assert packet["model"] == OPENROUTER_MODEL
        view = json.loads(packet["messages"][-1]["content"])
        name, last_result = _last_tool(packet)
        if _role(packet) == "Mxra":
            incoming = view.get("incoming_request")
            if incoming and incoming["ref"]["id"] == "original":
                return tool("publish_result", {
                    "title": "Attendance methods", "text": answer_text,
                    "citations": [{"source_id": host._control(
                        run.run_id, "agent-critique")["body"]["source_refs"][0]["id"],
                        "span_id": "supplied-1"}], "limitations": ["Synthetic study only"],
                    "answer_request_id": "original",
                }, 1)
            if incoming:
                assert incoming["ref"]["id"] == repeat_id
                earlier, = incoming["earlier_requests"]
                assert earlier["question_excerpt"] == original_question
                assert earlier["status"] == "answered"
                if name != "request_capability":
                    return tool("request_capability", {"tool_id": "decline_peer_request"}, 2)
                schema = next(t["function"]["parameters"] for t in packet["tools"]
                              if t["function"]["name"] == "decline_peer_request")
                assert "covered_by_request_ref" in schema["properties"]
                return tool("decline_peer_request", {
                    "request_id": repeat_id, "request_version": incoming["ref"]["version"],
                    "covered_by_request_ref": earlier["ref"],
                    "reason": "My earlier appraisal answered the same attendance question.",
                }, 3)
            assert name == "decline_peer_request" and last_result["status"] == "decline_saved"
            return tool("publish_result", {
                "title": "Independent follow-up", "text": "Separate synthetic work.",
                "citations": [], "limitations": ["Synthetic only"],
            }, 4)

        assert held_sage is not None
        linked = view["linked_peer_request"]
        assert linked["repeat_ref"]["id"] == repeat_id
        assert linked["original_status"] == "answered"
        if name == "read_context_record":
            assert last_result["ref"] == report_ref
            assert answer_text in last_result["text"]
            read_results.append(last_result)
            return tool("publish_result", {
                "title": "Synthesis with source scope", "text": answer_text,
                "citations": [], "limitations": ["Original appraisal of the synthetic study"],
            }, 12)
        attached = {t["function"]["name"] for t in packet["tools"]}
        if "read_context_record" not in attached:
            return tool("request_capability", {"tool_id": "read_context_record"}, 10)
        read = dict(linked["read_request"])
        assert read.pop("tool") == "read_context_record"
        assert {key: read[key] for key in report_ref} == report_ref
        return tool("read_context_record", read, 11)

    def transport(request, *, timeout):
        try:
            return scripted(request)
        except Exception as exc:
            errors.append(exc)
            raise

    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-key")
    monkeypatch.setattr("ora.mission.service.bheb_settings", lambda *_a, **_k: {})
    gemini_profiles = _gemini_profiles(tmp_path)
    config = tmp_path / ".local/openrouter-credential-profiles.json"
    config.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    state = tmp_path / "state"
    adapter = SelectedModelAdapter(tmp_path)
    adapter.openrouter.transport = transport
    host = MissionService(
        ROOT, state, model_session=ModelSession(StateStore(state), ROOT, adapter=adapter),
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path), gemini_profiles=gemini_profiles,
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        sage_alias = "agent-synthesis"
        mxra_alias = "agent-critique"
        run, sage, mxra = _start(host, agent_models={
            alias: {"model": OPENROUTER_MODEL, "provider": "openrouter"}
            for alias in (sage_alias, mxra_alias)
        })
        held = dict(phase="retry_at", waiting_reason="Hold requester for setup",
                    retry_at=time.time() + 3600)
        host._update_control(sage, **held)
        _ask(host, sage, mxra, "original", original_question)
        _drive_until(host, run.run_id, lambda: bool(host.store.get(
            "mail_request", "original")["body"]["answer_refs"]))
        original = host.store.get("mail_request", "original")
        answer, = original["body"]["answer_refs"]
        report_ref = host.store.get(**answer)["body"]["artifact_ref"]
        accepted = host.mailbox.review_answer(
            "fixture-reviewed-original", mission_id=sage["body"]["mission_id"],
            request_id="original", reviewer_id=sage["body"]["actor_id"], answer_id=answer["id"],
            disposition="answered", reason="The saved appraisal answers the original question.",
        )
        assert accepted["status"] == "accepted"
        _ask(host, sage, mxra, repeat_id, "Was only first-visit attendance counted?")
        _drive_until(host, run.run_id, lambda: host.store.get(
            "mail_request", repeat_id)["body"]["status"] == "declined")
        _drive_until(host, run.run_id, lambda: host._control(
            run.run_id, mxra_alias)["body"]["report_ref"] != report_ref)
        held_sage = host._control(run.run_id, sage_alias)
        host._update_control(held_sage, phase="ready_model", waiting_reason=None, retry_at=None)
        _drive_until(host, run.run_id, lambda: bool(read_results))
        assert not errors
        assert not host.store.get("mail_request", repeat_id)["body"]["answer_refs"]
        assert host.store.get("mail_request", "original")["body"]["accepted_answer_ref"] == answer
        assert len(host.store.records("mail_answer")) == 1
    finally:
        host.close()
