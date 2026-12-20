"""All four named actors retain shared skills and can select publication review."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.mission import MissionService
from ora.mission.skill_resources import read_skill_resource
from ora.models.openrouter_profiles import OPENROUTER_MODEL, OpenRouterCredentialProfiles
from ora.models.router import SelectedModelAdapter
from ora.models.session import ModelSession
from ora.state import StateStore
from tests.mission.test_capability_catalog import _index
from tests.mission.test_service import ROOT
from tests.mission.test_three_actor_routes import _gemini_profiles


@pytest.mark.parametrize("alias,role_id", [
    ("agent-synthesis", "evidence_preparation_synthesis"),
    ("agent-critique", "independent_methods_reviewer_critic"),
    ("agent-baxt", "independent_methods_reviewer_critic"),
    ("agent-neat", "evidence_preparation_synthesis"),
])
def test_named_actor_skill_catalog_activation_and_resource_read(
    tmp_path, monkeypatch, alias, role_id,
):
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    gemini_profiles = _gemini_profiles(tmp_path)
    profile = tmp_path / ".local/openrouter-credential-profiles.json"
    profile.parent.mkdir(exist_ok=True)
    profile.write_text(json.dumps({
        "version": 1, "model": OPENROUTER_MODEL,
        "primary": {"enabled": True, "quota_domain": "openrouter-primary",
                    "requests_per_minute": 10, "max_input_tokens": 50000,
                    "max_completion_tokens": 10000},
    }))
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
            request_id=f"four-skill-{alias}", question="Appraise a synthetic finding.",
            agent_ids=[alias],
        )).run_id
        control = host._control(run_id, alias)
        run = host._run(run_id)
        pins = run["body"]["skill_catalog"][role_id]
        assert set(pins) == {
            "general-web-discovery", "evidence-linking", "study-appraisal",
            "task-planning", "publication-review", "research-action-review",
        }
        assert pins["study-appraisal"]["optional"] is True
        assert pins["publication-review"]["optional"] is True
        assert pins["publication-review"]["tool_ids"] == ["prepare_draft_review"]
        assert set(pins["study-appraisal"]["tool_ids"]) == {
            "write_note", "read_note", "search_notes",
        }
        config = host._configuration(control)
        catalog = _index(config["body"]["instructions"])
        assert set(catalog["skills"]) == set(pins)
        assert catalog["skills"]["study-appraisal"]["state"] == "available_to_activate"
        assert catalog["skills"]["publication-review"]["state"] == "available_to_activate"
        assert "# Study appraisal" not in config["body"]["instructions"]
        assert host._schedule_model(control)
        prepared = host._control(run_id, alias)
        call = host.store.get(**prepared["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
        assert "study-appraisal" in json.dumps(packet)

        active = {**control, "body": {**control["body"],
                                      "active_skill_ids": ["study-appraisal"]}}
        active_config = host._configuration(active)
        assert "# Study appraisal" in active_config["body"]["instructions"]
        page = read_skill_resource(
            ROOT, role_id=role_id, pins=pins, active_skill_ids=["study-appraisal"],
            skill_id="study-appraisal", resource="rich_instructions",
        )
        assert "# Study appraisal" in page["text"]
    finally:
        host.close()
