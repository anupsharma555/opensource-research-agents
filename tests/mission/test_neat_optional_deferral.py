"""The OpenRouter peer can recover from self-deferral through publication."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.mission import MissionService
from ora.models.openrouter_profiles import OPENROUTER_MODEL, OpenRouterCredentialProfiles
from ora.models.router import SelectedModelAdapter
from ora.models.session import ModelSession
from ora.state import StateStore
from tests.mission.test_neat_actor_route import _Response
from tests.mission.test_service import ROOT
from tests.mission.test_three_actor_routes import _gemini_profiles
from tests.mission.test_user_input_delivery import _until


@pytest.mark.parametrize("decision_uses_proposal_id", [False, True])
def test_neat_optional_self_defer_is_rejected_then_defer_work_succeeds(
    tmp_path, monkeypatch, decision_uses_proposal_id,
):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-key")
    state = tmp_path / "state"
    adapter = SelectedModelAdapter(tmp_path)
    host = MissionService(
        ROOT, state, model_session=ModelSession(StateStore(state), ROOT, adapter=adapter),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    optional_attempts = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        visible = json.dumps(packet)
        if "Synthetic later methods review" not in visible:
            return _Response(1, tool_name="publish_result", arguments={
                "title": "Required brief", "text": "The bounded source is summarized.",
                "citations": [], "limitations": [],
            })
        optional_attempts.append(packet)
        if len(optional_attempts) == 1:
            current = host.store.get("mission_task_control", optional_control_id)
            return _Response(2, tool_name="publish_result", arguments={
                "title": "Later work", "text": "I will leave this review for later.",
                "citations": [], "limitations": [],
                "scope_completion": {
                    "reason": "The full text is not yet permitted.",
                    "decisions": [{"control_id": (
                        "neat-optional-methods-review" if decision_uses_proposal_id
                        else optional_control_id
                    ),
                                   "control_version": current["version"],
                                   "disposition": "defer"}],
                },
            })
        assert len(optional_attempts) == 2
        feedback = [json.loads(message["content"])
                    for message in packet["messages"] if message["role"] == "tool"
                    and message.get("name") == "publish_result"]
        assert feedback[-1]["status"] == "rejected"
        assert feedback[-1]["field"] == "scope_completion.decisions[].control_id"
        assert feedback[-1]["current_proposal_ref"]["id"] == "neat-optional-methods-review"
        assert feedback[-1]["current_control_ref"]["id"] == optional_control_id
        assert "defer_work" in feedback[-1]["next_action"]
        assert "defer_work" in {item["function"]["name"]
                                for item in packet["tools"]}
        proposal = host.store.get("board_proposal", "neat-optional-methods-review")
        return _Response(3, tool_name="defer_work", arguments={
            "proposal_id": proposal["id"], "proposal_version": proposal["version"],
            "reason": "Full-text permission is not available for this optional review.",
        })

    adapter.openrouter.transport = transport
    try:
        run_id = host.start(LiveStartRequest(
            request_id="neat-optional-deferral-recovery",
            question="Summarize the bounded synthetic source.",
            agent_ids=["agent-neat"], required_agent_ids=["agent-neat"],
        )).run_id
        root = host._control(run_id, "agent-neat")
        optional = host.work.propose(
            "neat-optional-review", run_ref=ref(host._run(run_id)),
            actor_id=root["body"]["actor_id"], source_control_ref=ref(root),
            proposal_id="neat-optional-methods-review",
            objective="Synthetic later methods review",
            expected_artifact="Optional full-text appraisal",
            next_action="Defer if full-text permission remains unavailable",
            branch_of_ref=root["body"]["proposal_ref"],
        )
        optional_control_id = optional["control_ref"]["id"]
        _until(host, run_id, lambda: host.store.get(
            "mission_task_control", optional_control_id,
        )["body"]["phase"] == "deferred")
        assert len(optional_attempts) == 2
        assert host.store.get("board_proposal", "neat-optional-methods-review")["body"][
            "status"
        ] == "deferred"
        assert host.store.get("mission_task_control", optional_control_id)["body"][
            "scope_status"
        ] == "deferred"
        assert len(host.store.records("report")) == 1
    finally:
        host.close()
