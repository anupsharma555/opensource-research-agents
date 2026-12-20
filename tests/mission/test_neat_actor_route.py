"""Neat keeps a separate OpenRouter route in the ordinary mission host."""

import asyncio
import io
import json
import urllib.error

import pytest

from ora.contracts.models import LiveStartRequest, LiveUserInputRequest
from ora.coordination.board import ref
from ora.evidence import read_source_window
from ora.evidence.intake import default_exact_submitted_passage
from ora.mission import MissionService
from ora.mission.model_recovery import ModelRecovery
from ora.mission.source_context import plan_source_turn
from ora.models.openrouter_profiles import (
    OPENROUTER_ENDPOINT,
    OPENROUTER_MODEL,
    OpenRouterCredentialProfiles,
)
from ora.models.router import SelectedModelAdapter
from ora.models.session import ModelSession
from ora.state import StateStore
from tests.mission.test_selected_window_admission import _saved_tool_request
from tests.mission.test_service import ROOT
from tests.mission.test_three_actor_routes import _gemini_profiles
from tests.mission.test_user_input_delivery import _until


class _Response:
    headers = {}

    def __init__(self, index, *, tool_name=None, arguments=None):
        message = {"role": "assistant", "content": "Initial review."}
        finish = "stop"
        if tool_name:
            finish = "tool_calls"
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"synthetic-tool-{index}", "type": "function",
                "function": {"name": tool_name,
                             "arguments": json.dumps(arguments, separators=(",", ":"))},
            }]}
        self.body = io.BytesIO(json.dumps({
            "id": f"synthetic-response-{index}", "model": OPENROUTER_MODEL,
            "choices": [{"finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 50,
                      "total_tokens": 1050},
        }).encode())

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, count):
        return self.body.read(count)


def test_neat_prepares_native_later_context_route_without_groq_browser(tmp_path, monkeypatch):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.parent.mkdir(exist_ok=True)
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    state = tmp_path / "state"
    session = ModelSession(StateStore(state), ROOT,
                           adapter=SelectedModelAdapter(tmp_path))
    host = MissionService(
        ROOT, state, model_session=session,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        gemini_profiles=gemini_profiles,
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        source_text = (
            "Synthetic source: cohort A had a measured outcome at week six; "
            "cohort B had a different baseline and an uncertain comparison. "
        ) * 650
        run_id = host.start(LiveStartRequest(
            request_id="neat-route-synthetic", question="Investigate an older finding.",
            evidence_text=source_text, agent_ids=["agent-neat"],
        )).run_id
        run = host._run(run_id)["body"]
        assert run["agent_model_binding_version"] == 2
        assert run["profile"]["agentModelBindings"]["agent-neat"]["provider"] == "openrouter"
        assert host.role_choices["agent-neat"] == (
            "Neat", "evidence_preparation_synthesis",
        )
        control = host._control(run_id, "agent-neat")
        config = host._configuration(control)["body"]
        assert (config["provider"], config["endpoint"], config["model_id"]) == (
            "openrouter", OPENROUTER_ENDPOINT, OPENROUTER_MODEL,
        )
        assert config["settings"]["max_completion_tokens"] == 10000
        assert "browser_search" not in config["permitted_tools"]
        assert host._effective_input_budget(control)[
            "operator_request_input_ceiling_tokens"] == 50000
        assert host._schedule_model(control)
        current = host._control(run_id, "agent-neat")
        call = host.store.get(**current["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        native = packet["native_request"]
        assert native["reasoning"] == {"effort": "medium"}
        assert native["provider"] == {"ignore": ["groq"]}
        assert native["max_tokens"] == 10000
        assert "You are Neat" in native["messages"][0]["content"]
        assert "Before publish_result, check each material claim" in (
            native["messages"][0]["content"]
        )
        assert "section or appendix you have not read" in native["messages"][0][
            "content"
        ]
        assert "answer_request_id only for that incoming request" in (
            native["messages"][0]["content"]
        )
        publication = next(item["function"] for item in native["tools"]
                           if item["function"]["name"] == "publish_result")
        assert "outgoing peer request" in publication["parameters"]["properties"][
            "answer_request_id"
        ]["description"]
        reader = next(item["function"] for item in native["tools"]
                      if item["function"]["name"] == "read_context_record")
        assert "omit tool itself" in reader["description"]
        assert source_text in json.dumps(packet)
        assert all(tool["type"] == "function" for tool in packet["native_request"]["tools"])
        work = host._work_for(current)
        scope = f"model:openrouter-primary:{OPENROUTER_MODEL}"
        assert host.executor._spec_from(work).quota_scopes == (scope,)
        assert host.capacity.policy.quotas[scope].requests == 10
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        assert 8000 < budget["exact_complete_request_estimate_tokens"] <= 50000
    finally:
        host.close()


def test_neat_optional_task_packet_names_active_deliverable_and_deferral(tmp_path, monkeypatch):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.parent.mkdir(exist_ok=True)
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run_id = host.start(LiveStartRequest(
            request_id="neat-optional-active-task", question="Summarize the supplied finding.",
            agent_ids=["agent-neat"], required_agent_ids=["agent-neat"],
        )).run_id
        root = host._control(run_id, "agent-neat")
        optional = host.work.propose(
            "neat-optional-proposal", run_ref=ref(host._run(run_id)),
            actor_id=root["body"]["actor_id"], source_control_ref=ref(root),
            proposal_id="neat-optional-methods",
            objective="Appraise full-text methods if separately permitted",
            expected_artifact="Optional methods appraisal",
            next_action="Defer if the full text is not available",
            branch_of_ref=root["body"]["proposal_ref"],
        )
        control = host.store.get(**optional["control_ref"])
        assert control["body"]["scope_required"] is False
        assert host._schedule_model(control)
        current = host.store.get("mission_task_control", control["id"])
        call = host.store.get(**current["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        native = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))[
            "native_request"
        ]
        developer = native["messages"][0]["content"]
        assert "active optional task objective and expected artifact" in developer
        assert "defer_work(proposal_id, proposal_version, reason)" in developer
        assert "scope_completion uses control IDs from list_optional_work" in developer
        attached = {item["function"]["name"]: item["function"]
                    for item in native["tools"]}
        assert "defer_work" in attached
        defer_fields = attached["defer_work"]["parameters"]["properties"]
        assert "board_proposal ID" in defer_fields["proposal_id"]["description"]
        assert "not a control version" in defer_fields[
            "proposal_version"
        ]["description"]
        publication_fields = attached["publish_result"]["parameters"]["properties"]
        scope = publication_fields["scope_completion"]
        assert "To defer this active optional task, use defer_work" in scope[
            "description"
        ]
        decision_fields = scope["properties"]["decisions"]["items"]["properties"]
        assert "mission_task_control ID" in decision_fields[
            "control_id"
        ]["description"]
        assert "not the proposal version" in decision_fields[
            "control_version"
        ]["description"]
        assert "Before publish_result, check each material claim" in developer
        assert "Appraise full-text methods if separately permitted" in json.dumps(native)
        index = json.loads(native["messages"][-1]["content"])
        orientation = index["task"]["active_optional_decision"]
        assert orientation["defer_this_task"] == {
            "tool": "defer_work",
            "proposal_id": "neat-optional-methods",
            "proposal_version": host.store.get(
                "board_proposal", "neat-optional-methods",
            )["version"],
        }
        assert "expected_artifact" in orientation["priority"]
        assert "may close this active task" in orientation["finish_this_task"]
        assert "control IDs/versions" in orientation["other_optional_decisions"]
    finally:
        host.close()


def test_neat_receives_later_task_direction_in_a_saved_continuation(tmp_path, monkeypatch):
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
    packets = []
    later = "Later task direction: compare the saved initial review with the new caveat."
    state = tmp_path / "state"
    adapter = SelectedModelAdapter(tmp_path)
    session = ModelSession(StateStore(state), ROOT, adapter=adapter)
    host = MissionService(
        ROOT, state, model_session=session,
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        if len(packets) == 1:
            control = host._control(run_id, "agent-neat")
            task = host.store.get("board_proposal", control["body"]["task_id"])
            host.submit_user_input(LiveUserInputRequest(
                request_id="neat-later-update", run_id=run_id, task_id=task["id"],
                target_agent_id=control["body"]["actor_id"],
                expected_task_version=task["version"], kind="direction", text=later,
            ))
            return _Response(1, tool_name="publish_result", arguments={
                "title": "Initial review", "text": "A provisional observation.",
                "citations": [], "limitations": [],
            })
        return _Response(2, tool_name="publish_result", arguments={
            "title": "Updated review", "text": "The caveat changes the review.",
            "citations": [], "limitations": [],
        })

    adapter.openrouter.transport = transport
    try:
        run_id = host.start(LiveStartRequest(
            request_id="neat-later-direction", question="Assess an initial finding.",
            agent_ids=["agent-neat"],
        )).run_id
        _until(host, run_id, lambda: len(packets) >= 2)
        visible = json.dumps(packets[1], ensure_ascii=False)
        assert later in visible
        assert packets[1]["reasoning"] == {"effort": "medium"}
        assert packets[1]["max_tokens"] == 10000
    finally:
        host.close()


def test_neat_optional_orientation_survives_oversized_source_packing(
    tmp_path, monkeypatch,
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
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        source_text = "Synthetic methods appendix and exact reading position. " * 6000
        run_id = host.start(LiveStartRequest(
            request_id="neat-optional-large-source-orientation",
            question="Summarize the supplied methods packet.",
            evidence_text=source_text, agent_ids=["agent-neat"],
        )).run_id
        root = host._control(run_id, "agent-neat")
        optional = host.work.propose(
            "neat-optional-large-proposal", run_ref=ref(host._run(run_id)),
            actor_id=root["body"]["actor_id"], source_control_ref=ref(root),
            proposal_id="neat-optional-large-methods",
            objective="Appraise a later methods section if it can be read",
            expected_artifact="Methods appraisal with exact support",
            next_action="Inspect the relevant section or defer this task",
            branch_of_ref=root["body"]["proposal_ref"],
        )
        control = host.store.get(**optional["control_ref"])
        assert host._schedule_model(control)
        current = host.store.get("mission_task_control", control["id"])
        call = host.store.get(**current["body"]["call_ref"])
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        native = json.loads(host.store.read_blob(intent["body"]["blob"][
            "sha256"
        ]))["native_request"]
        index = json.loads(native["messages"][-1]["content"])
        assert budget["source_turn_mode"] == "source_free_recovery"
        assert source_text not in json.dumps(native)
        assert index["task"]["active_optional_decision"]["defer_this_task"] == {
            "tool": "defer_work", "proposal_id": "neat-optional-large-methods",
            "proposal_version": 1,
        }
        assert budget["exact_complete_request_estimate_tokens"] <= 50000
    finally:
        host.close()


def test_neat_oversized_source_keeps_exact_inventory_and_reader(tmp_path, monkeypatch):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        source_text = (
            "Synthetic long source: cohort A and cohort B differ at week six; "
            "the method and uncertainty need exact reading. "
        ) * 2500
        run_id = host.start(LiveStartRequest(
            request_id="neat-oversized-source", question="Investigate both cohorts.",
            evidence_text=source_text, agent_ids=["agent-neat"],
        )).run_id
        control = host._control(run_id, "agent-neat")
        assert host._schedule_model(control)
        current = host._control(run_id, "agent-neat")
        call = host.store.get(**current["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        assert budget["source_turn_mode"] == "source_free_recovery"
        assert budget["exact_complete_request_estimate_tokens"] <= 50000
        assert source_text not in json.dumps(packet)
        assert "read_source_window" in call["body"]["permitted_tools"]
        assert {item["function"]["name"] for item in packet["native_request"]["tools"]} >= {
            "read_source_window", "search_saved_passages",
        }
        inventory = next(
            json.loads(message["content"])
            for message in packet["native_request"]["messages"]
            if message["role"] == "user" and message["content"].startswith("{")
            and json.loads(message["content"]).get("source_context_mode")
            == "source_free_recovery"
        )
        assert inventory["inventory"]["items"][0]["ref"] == (
            host._run(run_id)["body"]["source_refs"][0]
        )
        index = json.loads(packet["messages"][-1]["content"])
        assert index["source_free_reading_navigation"][0]["fetch_first_uncovered"][
            "char_limit"
        ] == 12000
        assert "search_saved_passages" in index["saved_source_search_option"]
        assert "missing section or appendix" in index["saved_source_search_option"]
        assert "read the returned passage before answering" in index[
            "saved_source_search_option"
        ]
    finally:
        host.close()


@pytest.mark.parametrize("window_count,window_chars", [
    (3, 12000), (8, 3000), (15, 15500),
])
def test_neat_recent_checked_windows_fit_without_oversized_submission(
    tmp_path, monkeypatch, window_count, window_chars,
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
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        seed = "Synthetic long source section and exact reading coordinate. "
        source_text = (seed * (302398 // len(seed) + 1))[:302398]
        assert len(source_text) == 302398
        run_id = host.start(LiveStartRequest(
            request_id="neat-recent-checked-windows",
            question="Compare the checked portions of this synthetic source.",
            evidence_text=source_text, agent_ids=["agent-neat"],
        )).run_id
        control = host._control(run_id, "agent-neat")
        assert host._schedule_model(control)
        control = host._control(run_id, "agent-neat")
        copy_ref = control["body"]["source_refs"][0]
        submitted_ref = default_exact_submitted_passage(host.evidence, copy_ref)
        assert submitted_ref is not None
        selected = [submitted_ref]
        window_refs = []
        for number in range(window_count):
            window = read_source_window(
                host.evidence, f"neat-checked-window-{number}", copy_ref,
                block_offset=0, block_limit=1,
                char_offset=number * window_chars, char_limit=window_chars,
            )
            before = selected
            selected = [*before, *window["passage_refs"]]
            window.update(
                requested_char_limit=window_chars, effective_char_limit=window_chars,
                returned_chars=sum(len(item["text_preview"]) for item in window["passages"]),
                model_selection={"mode": "append", "passage_refs": selected,
                                 "prior_passage_refs": before},
            )
            response, _ = _saved_tool_request(
                host, control, response_id=f"neat-window-response-{number}",
                tool_id=f"neat-window-tool-{number}", name="read_source_window",
                arguments={"source_id": copy_ref["id"],
                           "source_version": copy_ref["version"],
                           "block_offset": 0, "char_offset": number * window_chars,
                           "char_limit": window_chars, "selection_mode": "append"},
                result=window,
            )
            window_refs.append(window["window_ref"])
            host._update_control(
                control, phase="ready_model", response_ref=response,
                tool_turn_refs=[*control["body"]["tool_turn_refs"], response],
                read_window_refs=window_refs,
                selected_passage_refs={copy_ref["id"]: selected},
            )
            control = host._control(run_id, "agent-neat")
        assert host._suggested_source_window_chars(run_id, "agent-neat") == 12000
        source_plan = plan_source_turn(host.store, ref(control), source_input_allowance_tokens=1)
        latest = host._requested_window_source_plan(control, source_plan)
        assert latest is not None
        whole = host._current_copy_append_source_plan(control, latest)
        assert whole is not None
        assert whole["source_inputs"][0]["passage_refs"] == [submitted_ref]
        recent = host._current_copy_append_source_plan(
            control, latest, recent_window_limit=window_count,
        )
        assert recent is not None
        assert recent["reason"] == "recent_checked_windows_without_whole_submission"
        assert recent["source_inputs"][0]["passage_refs"] == selected[1:]
        assert sum(len(host.store.get(**pointer)["body"]["text"])
                   for pointer in selected[1:]) == window_count * window_chars
        proposal = host.store.get("board_proposal", control["body"]["task_id"])
        assert host._preview_soft_source_plan(
            control, proposal, whole, total_target=50000,
            sequence=control["body"]["sequence"] + 1,
        ) is None
        fit = host._preview_soft_source_plan(
            control, proposal, recent, total_target=50000,
            sequence=control["body"]["sequence"] + 1,
        )
        assert fit is not None
        assert fit["estimated_request_tokens"] <= 50000
        assert host._schedule_model(control)
        prepared = host._control(run_id, "agent-neat")
        call = host.store.get(**prepared["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        assert intent["body"]["source_decisions"][0]["passage_refs"] == selected[1:]
        assert host.store.get("mission_call_budget", call["id"])["body"][
            "exact_complete_request_estimate_tokens"
        ] <= 50000
        if window_count == 15:
            complete_tokens = host.store.get("mission_call_budget", call["id"])[
                "body"
            ]["exact_complete_request_estimate_tokens"]
            assert 45_000 <= complete_tokens <= 50_000
            packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
            index = json.loads(packet["messages"][-1]["content"])
            assert "rolling_context" in index, (
                complete_tokens, sorted(index)
            )
            cue = index["rolling_context"]
            assert cue["trigger"] == "near_complete_input_limit"
            assert cue.get("tool", cue.get("summary_tool")) == "compact_conversation"
            assert "not evidence" in cue["guidance"] or "not source evidence" in cue["guidance"]
            if "setup" in cue:
                assert cue["setup"] == "request_capability"
            else:
                assert cue["summary_setup"] == {
                    "tool": "request_capability", "tool_id": "compact_conversation",
                }
        assert control["body"]["selected_passage_refs"][copy_ref["id"]] == selected
        assert not host.store.records("model_dispatch_attempt")
    finally:
        host.close()


def test_neat_source_free_turn_keeps_multiple_reading_routes(tmp_path, monkeypatch):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        source_text = "Synthetic distinct section and reading coordinate. " * 2100
        run_id = host.start(LiveStartRequest(
            request_id="neat-multiple-source-navigation",
            question="Compare the retained sections and their qualifications.",
            evidence_text=source_text + "COPY 1", agent_ids=["agent-neat"],
        )).run_id
        run = host._run(run_id)
        control = host._control(run_id, "agent-neat")
        refs = list(control["body"]["source_refs"])
        for number in range(2, 5):
            additional = host._supplied_source({
                **run,
                "id": f"{run_id}-copy-{number}",
                "body": {**run["body"], "profile": {
                    **run["body"]["profile"],
                    "evidenceText": source_text + f"COPY {number}",
                }},
            })
            refs.append(additional)
        host._update_control(control, source_refs=refs)
        assert host._schedule_model(host._control(run_id, "agent-neat"))
        current = host._control(run_id, "agent-neat")
        call = host.store.get(**current["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        index = json.loads(packet["messages"][-1]["content"])
        routes = index["source_free_reading_navigation"]
        assert len(routes) == 4
        assert {item["copy_ref"]["id"] for item in routes} == {
            pointer["id"] for pointer in refs
        }
        assert all(item["source_text_in_this_call"] is False for item in routes)
        budget = host.store.get("mission_call_budget", call["id"])["body"]
        assert budget["source_turn_mode"] == "source_free_recovery"
        assert budget["exact_complete_request_estimate_tokens"] <= 50000
    finally:
        host.close()


def test_neat_continuation_keeps_more_than_four_saved_search_routes(tmp_path, monkeypatch):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run_id = host.start(LiveStartRequest(
            request_id="neat-six-saved-searches",
            question="Review six distinct retained source locations.",
            evidence_text="Synthetic retained source with six sections. " * 50,
            agent_ids=["agent-neat"],
        )).run_id
        control = host._control(run_id, "agent-neat")
        assert host._schedule_model(control)
        for number in range(6):
            control = host._control(run_id, "agent-neat")
            response, _ = _saved_tool_request(
                host, control, response_id=f"neat-saved-search-{number}",
                tool_id=f"neat-saved-search-tool-{number}",
                name="search_saved_passages", arguments={"query": f"section {number}"},
                result={
                    "schema": "ora.saved_passage_search.v1",
                    "control_ref": ref(control), "query": f"section {number}",
                    "results": [], "source_dependency_refs": [],
                    "result_count": 0, "cursor": 0,
                },
            )
            host._update_control(
                control, phase="ready_model", response_ref=response,
                tool_turn_refs=[*control["body"]["tool_turn_refs"], response],
            )
        assert host._schedule_model(host._control(run_id, "agent-neat"))
        current = host._control(run_id, "agent-neat")
        call = host.store.get(**current["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        index = json.loads(packet["messages"][-1]["content"])
        routes = [index["latest_saved_passage_navigation"],
                  *index["recent_saved_passage_navigation"]]
        assert [route["query"] for route in routes] == [
            f"section {number}" for number in reversed(range(6))
        ]
        assert host.store.get("mission_call_budget", call["id"])["body"][
            "exact_complete_request_estimate_tokens"
        ] <= 50000
    finally:
        host.close()


def test_neat_unknown_response_can_continue_without_replaying_old_call(
    tmp_path, monkeypatch,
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
    attempts = []

    def transport(request, *, timeout):
        attempts.append(request)
        raise RuntimeError("Synthetic response lost after dispatch")

    adapter.openrouter.transport = transport
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT, adapter=adapter),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run_id = host.start(LiveStartRequest(
            request_id="neat-unknown-response", question="Investigate a synthetic claim.",
            agent_ids=["agent-neat"],
        )).run_id
        _until(host, run_id, lambda: any(
            item["body"]["phase"] == "uncertain"
            for item in host.store.records("capacity_operation")
        ))
        control = host._control(run_id, "agent-neat")
        work = host._work_for(control)
        original_call = control["body"]["call_ref"]
        result = ModelRecovery(host.store, host.executor, host.session).supersede_unknown_response(
            "neat-unknown-supersede", control_ref={
                "kind": control["kind"], "id": control["id"], "version": control["version"],
            }, work_ref={"kind": work["kind"], "id": work["id"], "version": work["version"]},
        )
        assert result["old_call_ref"] == original_call
        assert result["pinned_model_id"] == OPENROUTER_MODEL
        assert result["pinned_configuration_ref"]
        assert len(attempts) == 1
        assert not host.store.records("model_response_receipt")
    finally:
        host.close()


def test_neat_openrouter_rejected_partial_tool_stays_private_then_reopens(
    tmp_path, monkeypatch,
):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-openrouter-key")
    state = tmp_path / "state"
    adapter = SelectedModelAdapter(tmp_path)
    sent = []
    rejected_draft = "<tool_call><function=publish_result><parameter=text>Incomplete"

    def transport(request, *, timeout):
        sent.append(json.loads(request.data))
        if len(sent) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 400, "synthetic rejected tool", {},
                io.BytesIO(json.dumps({"error": {
                    "type": "invalid_request_error", "code": "tool_use_failed",
                    "message": "Failed to call a function. Please adjust your prompt. See "
                               "'failed_generation' for more details.",
                    "failed_generation": rejected_draft,
                }}).encode()),
            )
        assert rejected_draft not in json.dumps(sent[-1])
        return _Response(2)

    adapter.openrouter.transport = transport

    def open_host():
        return MissionService(
            ROOT, state,
            model_session=ModelSession(StateStore(state), ROOT, adapter=adapter),
            openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
            gemini_profiles=gemini_profiles,
            execution_mode="offline_test", start_supervisor=False,
        )

    host = open_host()
    try:
        run_id = host.start(LiveStartRequest(
            request_id="neat-rejected-partial-tool", question="Give a short review.",
            agent_ids=["agent-neat"],
        )).run_id
        assert host._schedule_model(host._control(run_id, "agent-neat"))
        mission_id = host._run(run_id)["body"]["mission_id"]
        asyncio.run(host.executor.run_ready(mission_id))
        assert len(sent) == 1
        responses = host.store.records("model_response_receipt")
        assert len(responses) == 1 and responses[0]["body"]["status"] == "failed"
        assert responses[0]["body"]["failed_generation_status"] == "returned"
        assert responses[0]["body"]["failed_generation_ref"]
        assert host.store.records("report") == []
        assert host.store.records("context_tool_result") == []
        for _ in range(6):
            control = host._control(run_id, "agent-neat")
            if control["body"]["phase"] == "ready_model":
                break
            host._drive_run(host._run(run_id))
        else:
            raise AssertionError("Captured 400 did not reach a fresh decision")
        assert control["body"]["feedback"]["status"] == (
            "provider_rejected_malformed_tool_generation")
    finally:
        host.close()

    host = open_host()
    try:
        assert host._control(run_id, "agent-neat")["body"]["phase"] == "ready_model"
        assert host._schedule_model(host._control(run_id, "agent-neat"))
        asyncio.run(host.executor.run_ready(mission_id))
        assert len(sent) == 2
        assert host._advance(host._control(run_id, "agent-neat"))
        host._drive_run(host._run(run_id))
        assert host._run(run_id)["body"]["status"] == "completed"
        assert len(host.store.records("report")) == 1
        assert len(host.store.records("context_tool_result")) == 0
    finally:
        host.close()


def test_sage_and_neat_share_a_mission_but_not_a_provider_lane(tmp_path, monkeypatch):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=gemini_profiles,
        openrouter_profiles=OpenRouterCredentialProfiles(tmp_path),
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run_id = host.start(LiveStartRequest(
            request_id="sage-neat-synthetic", question="Investigate a synthetic result.",
            agent_ids=["agent-synthesis", "agent-neat"],
            required_agent_ids=["agent-synthesis", "agent-neat"],
        )).run_id
        assert host._run(run_id)["body"]["agent_model_binding_version"] == 2
        routes = {}
        for alias in ("agent-synthesis", "agent-neat"):
            control = host._control(run_id, alias)
            config = host._configuration(control)["body"]
            assert config["model_id"] == OPENROUTER_MODEL
            assert host._schedule_model(control)
            current = host._control(run_id, alias)
            spec = host.executor._spec_from(host._work_for(current))
            routes[alias] = config["provider"], spec.quota_scopes
        assert routes["agent-synthesis"][0] == "groq"
        assert routes["agent-neat"] == (
            "openrouter", (f"model:openrouter-primary:{OPENROUTER_MODEL}",),
        )
        assert routes["agent-synthesis"][1] != routes["agent-neat"][1]
    finally:
        host.close()
