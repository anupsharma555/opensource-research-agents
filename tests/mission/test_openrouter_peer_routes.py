"""Exercise a directed handoff with two roles sharing the native OpenRouter route."""

import json
import socket

import pytest

from ora.contracts.models import LiveFollowupRequest, LiveStartRequest
from ora.mission import MissionService
from ora.mission.model_bindings import resolve_agent_model
from ora.mission.service import MissionError
from ora.models.openrouter_profiles import (
    OPENROUTER_ENDPOINT,
    OPENROUTER_MODEL,
    OpenRouterCredentialProfiles,
)
from ora.models.router import SelectedModelAdapter
from ora.models.session import ModelSession
from ora.state import StateError, StateStore
from tests.mission.test_neat_actor_route import _Response
from tests.mission.test_service import ROOT, drain, serialized_peer_name
from tests.mission.test_three_actor_routes import _gemini_profiles

SAGE = "agent-synthesis"
MXRA = "agent-critique"
SOURCE = "Synthetic source: the evaluation counted attendance at original appointments only."
APPRAISAL = "The source measures original appointments. Attendance at replacement visits is unreported."
QUESTION = "Does the result include attendance at replacement appointments?"
SCOPE = f"model:openrouter-primary:{OPENROUTER_MODEL}"


def test_openrouter_peers_share_quota_and_complete_a_scripted_wait_and_handoff(tmp_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("This offline test must use only the injected OpenRouter transport")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr("ora.mission.service.bheb_settings", lambda *_a, **_k: {})
    gemini_profiles = _gemini_profiles(tmp_path)
    (tmp_path / ".local/openrouter-credential-profiles.json").write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    state = tmp_path / "state"
    calls = []
    errors = []

    def scripted(http, *, timeout):
        assert http.full_url == OPENROUTER_ENDPOINT
        native = json.loads(http.data)
        role = serialized_peer_name(native)
        calls.append(role)
        assert native["model"] == OPENROUTER_MODEL
        assert native["reasoning"] == {"effort": "medium"}
        assert native["provider"] == {"ignore": ["groq"]}
        assert native["max_tokens"] == 10000
        assert SOURCE in json.dumps(native)
        view = json.loads(native["messages"][-1]["content"])
        tools = {item["function"]["name"] for item in native["tools"]}
        assert "browser_search" not in tools
        control = host._control(run_id, SAGE if role == "Sage" else MXRA)
        assert host.executor._spec_from(host._work_for(control)).quota_scopes == (SCOPE,)
        source_ref, = control["body"]["source_refs"]
        citations = [{"source_id": source_ref["id"], "span_id": "supplied-1"}]
        requests = host.store.records("mail_request")

        def choose(name, args):
            if name not in tools:
                assert "request_capability" in tools
                name, args = "request_capability", {"tool_id": name}
            return _Response(len(calls), tool_name=name, arguments=args)

        if role == "Mxra":
            sage = host._control(run_id, SAGE)
            assert sage["body"]["phase"] == "waiting" and sage["body"]["wait_for"]
            request, = requests
            incoming = view["incoming_request"]
            assert incoming["question"] == QUESTION
            assert incoming["reply"]["answer_request_id"] == request["id"]
            return choose("publish_result", {
                "title": "Independent synthetic methods check", "text": APPRAISAL,
                "citations": citations, "limitations": ["Replacement visits are unreported."],
                "answer_request_id": request["id"],
            })

        if not requests:
            return choose("peer_request", {"target_instance_id": MXRA, "question": QUESTION})
        request, = requests
        if not request["body"]["answer_refs"]:
            target = host._control(run_id, MXRA)
            return choose("wait_for_dependencies", {"dependencies": [{
                "kind": "peer_request", "request_id": request["id"],
                "request_version": request["version"], "target_control_id": target["id"],
                "target_control_version": target["version"],
            }], "reason": "Wait for the exact independent appraisal."})
        if not request["body"]["accepted_answer_ref"]:
            answer_ref, = request["body"]["answer_refs"]
            preview, = view["peer_answer_previews"]
            assert preview["answer_ref"] == answer_ref
            assert preview["report"]["body"] == APPRAISAL
            assert preview["report_delivery"] == "complete_in_input"
            return choose("review_peer_answer", {
                "request_id": request["id"], "answer_id": answer_ref["id"],
                "disposition": "answered", "reason": "The source confirms the appraisal’s limit.",
            })
        return choose("publish_result", {
            "title": "Synthetic attendance brief", "text": f"The independent check qualifies the result. {APPRAISAL}",
            "citations": citations, "limitations": ["Replacement visits are unreported."],
        })

    def transport(request, *, timeout):
        try:
            return scripted(request, timeout=timeout)
        except Exception as exc:
            errors.append(exc)
            raise

    def make_host():
        adapter = SelectedModelAdapter(tmp_path)
        adapter.openrouter.transport = transport
        adapter.groq.transport = forbidden
        adapter.gemini.transport = forbidden
        return MissionService(
            ROOT, state, model_session=ModelSession(StateStore(state), ROOT, adapter=adapter),
            openrouter_profiles=OpenRouterCredentialProfiles(tmp_path), gemini_profiles=gemini_profiles,
            discovery_transport=forbidden, vision_transport=forbidden,
            execution_mode="offline_test", start_supervisor=False,
        )

    start = LiveStartRequest(
        request_id="synthetic-openrouter-peers", question="With an independent check, explain the attendance result.",
        evidence_text=SOURCE, agent_ids=[SAGE, MXRA], required_agent_ids=[SAGE, MXRA],
        agent_models={alias: {"model": OPENROUTER_MODEL, "provider": "openrouter"} for alias in (SAGE, MXRA)},
    )
    host = make_host()
    try:
        host._fixture_transport_errors = errors
        run_id = host.start(start).run_id
        assert host._run(run_id)["body"]["agent_model_binding_version"] == 2
        assert host.start(start).reused
        with pytest.raises(MissionError, match="different mission settings"):
            host.start(start.model_copy(update={"agent_models": None}))
        run = host._run(run_id)["body"]
        with pytest.raises(StateError, match="provider or model changed"):
            resolve_agent_model({**run, "profile": {**run["profile"], "agentModels": {}}}, MXRA)
        for alias in (SAGE, MXRA):
            control = host._control(run_id, alias)
            config = host._configuration(control)["body"]
            assert config["provider"] == "openrouter"
            assert "browser_search" not in config["permitted_tools"]
            assert host._effective_input_budget(control)["operator_request_input_ceiling_tokens"] == 50000
        assert host.capacity.policy.quotas[SCOPE].requests == 10

        schedule = host._schedule_model

        def hold_mxra_until_wait(control):
            if control["body"]["alias"] == MXRA and not host.store.records("mission_wait_decision"):
                return False
            return schedule(control)

        monkeypatch.setattr(host, "_schedule_model", hold_mxra_until_wait)
        drain(host, run_id)
        assert not errors
        assert host._run(run_id)["body"]["status"] == "completed"
        for kind in ("mission_wait_decision", "mail_request", "mail_answer"):
            assert len(host.store.records(kind)) == 1
        request, = host.store.records("mail_request")
        assert request["body"]["answer_refs"] == [request["body"]["accepted_answer_ref"]]
        reports = host.store.records("report")
        assert len(reports) == 2
        assert sum(report["body"]["body"] == APPRAISAL for report in reports) == 1
        assert sum(report["body"]["body"].startswith("The independent check qualifies") for report in reports) == 1
        assert len(host.store.records("model_dispatch_attempt")) == len(calls)
    finally:
        host.close()

    host = make_host()
    try:
        snapshot = host.state(run_id).snapshot
        target = snapshot.artifacts[0]
        followup = host.followup(LiveFollowupRequest(
            request_id="synthetic-openrouter-followup", parent_run_id=run_id,
            parent_snapshot_id=snapshot.snapshot_id, target_id=target.id, target_version=target.version,
            question="Review the saved synthetic limitation.", agent_ids=[SAGE, MXRA],
        ))
        for alias in (SAGE, MXRA):
            config = host._configuration(host._control(followup.run_id, alias))["body"]
            assert (config["provider"], config["model_id"]) == ("openrouter", OPENROUTER_MODEL)
        assert len(host.store.records("model_dispatch_attempt")) == len(calls)
    finally:
        host.close()
