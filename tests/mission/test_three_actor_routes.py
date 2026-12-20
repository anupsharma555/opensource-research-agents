"""Three optional peers retain their own provider and quota identities offline."""

import io
import json
import time
import urllib.error

import pytest

from ora.contracts.models import LiveStartRequest
from ora.credentials import GroqCredentialProfiles
from ora.mission import MissionService
from ora.models.gemini_profiles import GEMINI_MODEL, GeminiCredentialProfiles
from ora.models.router import SelectedModelAdapter
from ora.models.session import ModelSession
from ora.state import StateStore
from tests.mission.test_credential_failover import _Answer, _daily_error, _drive_until
from tests.mission.test_service import ROOT


class _GeminiReply:
    def __init__(self, parts=None):
        self.parts = parts or [{"text": "Saved review."}]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _count):
        return json.dumps({
            "modelVersion": GEMINI_MODEL,
            "candidates": [{"content": {"parts": self.parts},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 100,
                              "candidatesTokenCount": 20, "totalTokenCount": 120},
        }).encode()


def _gemini_profiles(tmp_path):
    path = tmp_path / ".local/gemini-credential-profiles.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "model": GEMINI_MODEL, "profiles": {
        name: {
            "project_id": f"synthetic-{name}", "project_number": number,
            "quota_domain": f"gemini-synthetic-{name}",
            "project_verified": True, "free_tier_verified": True, "enabled": True,
            "limits": {"requests_per_minute": 15,
                       "input_tokens_per_minute": 250000,
                       "requests_per_day": 500},
        } for name, number in (("primary", "123456"), ("backup", "987654"))
    }}))
    return GeminiCredentialProfiles(tmp_path)


def test_mixed_start_prepares_pinned_native_baxt_packet(tmp_path, monkeypatch):
    profiles = _gemini_profiles(tmp_path)
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-groq-key")
    state = tmp_path / "state"
    session = ModelSession(StateStore(state), ROOT,
                           adapter=SelectedModelAdapter(tmp_path))
    host = MissionService(ROOT, state, model_session=session,
                          gemini_profiles=profiles,
                          execution_mode="offline_test", start_supervisor=False)
    try:
        run_id = host.start(LiveStartRequest(
            request_id="three-actor-synthetic", question="Review a synthetic note.",
            agent_ids=["agent-synthesis", "agent-critique", "agent-baxt"],
            required_agent_ids=["agent-synthesis", "agent-critique"],
        )).run_id
        run = host._run(run_id)["body"]
        assert run["agent_model_binding_version"] == 2
        assert host._credential_failover_policy(run_id)["body"]["schema"] == (
            "ora.mission_credential_failover.v2"
        )
        expected = {
            "agent-synthesis": ("groq", "openai/gpt-oss-120b"),
            "agent-critique": ("groq", "qwen/qwen3.8-27b"),
            "agent-baxt": ("gemini", GEMINI_MODEL),
        }
        for alias, (provider, model) in expected.items():
            control = host._control(run_id, alias)
            config = host._configuration(control)["body"]
            assert (config["provider"], config["model_id"]) == (provider, model)
            assert host._schedule_model(control)
            current = host._control(run_id, alias)
            call = host.store.get(**current["body"]["call_ref"])
            intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
            packet = json.loads(host.store.read_blob(intent["body"]["blob"]["sha256"]))
            assert packet["model"] == model
            assert ("native_request" in packet) == (provider == "gemini")
            work = host._work_for(current)
            if provider == "gemini":
                assert len(host.executor._spec_from(work).quota_scopes) == 2
        assert "agent-baxt" not in run["required_agent_ids"]
    finally:
        host.close()


def test_baxt_can_start_on_its_separate_backup_project(tmp_path):
    profiles = _gemini_profiles(tmp_path)
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT,
                                   adapter=SelectedModelAdapter(tmp_path)),
        gemini_profiles=profiles,
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run_id = host.start(LiveStartRequest(
            request_id="baxt-backup-start", question="Review a synthetic note.",
            agent_ids=["agent-baxt"],
            agent_models={"agent-baxt": {"model": GEMINI_MODEL,
                                         "credential_profile": "backup"}},
        )).run_id
        control = host._control(run_id, "agent-baxt")
        assert host._configuration(control)["body"]["settings"]["quota_domain"] == (
            profiles.selection("backup")["quota_domain"]
        )
        assert host._effective_credential(host._run(run_id), GEMINI_MODEL) == (
            profiles.selection("backup")
        )
    finally:
        host.close()


def test_baxt_daily_refusal_moves_only_its_actor_to_verified_backup(tmp_path, monkeypatch):
    profiles = _gemini_profiles(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-primary-key")
    monkeypatch.setenv("GEMINI_API_KEY_BACKUP", "synthetic-backup-key")
    state = tmp_path / "state"
    adapter = SelectedModelAdapter(tmp_path)
    seen = []

    def transport(request, *, timeout):
        key = request.get_header("X-goog-api-key")
        seen.append(key)
        if key == "synthetic-primary-key":
            error = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                               "message": "synthetic daily request limit",
                               "details": [{"violations": [{
                                   "quotaMetric": "generativelanguage.googleapis.com/"
                                                  "generate_content_free_tier_requests",
                                   "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                               }]}]}}
            raise urllib.error.HTTPError(
                request.full_url, 429, "synthetic daily limit", {},
                io.BytesIO(json.dumps(error).encode()),
            )
        return _GeminiReply()

    adapter.gemini.transport = transport
    session = ModelSession(StateStore(state), ROOT, adapter=adapter)
    host = MissionService(ROOT, state, model_session=session,
                          gemini_profiles=profiles,
                          execution_mode="offline_test", start_supervisor=False)
    try:
        run_id = host.start(LiveStartRequest(
            request_id="baxt-daily-failover", question="Review a synthetic note.",
            agent_ids=["agent-baxt"],
        )).run_id
        for _ in range(80):
            host._drive_run(host._run(run_id))
            if host._heads("mission_credential_transition"):
                break
        transitions = host._heads("mission_credential_transition")
        assert len(transitions) == 1
        assert transitions[0]["body"]["actor_alias"] == "agent-baxt"
        assert transitions[0]["body"]["model_id"] == GEMINI_MODEL
        assert host._effective_credential(host._run(run_id), GEMINI_MODEL) == (
            profiles.selection("backup")
        )
        for _ in range(80):
            host._drive_run(host._run(run_id))
            if "synthetic-backup-key" in seen:
                break
        assert seen == ["synthetic-primary-key", "synthetic-backup-key"]
    finally:
        host.close()


def test_baxt_host_replays_native_tool_result_with_thought_signature(tmp_path, monkeypatch):
    profiles = _gemini_profiles(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-primary-key")
    state = tmp_path / "state"
    adapter = SelectedModelAdapter(tmp_path)
    packets = []

    def transport(request, *, timeout):
        packets.append(json.loads(request.data))
        if len(packets) == 1:
            return _GeminiReply([{"functionCall": {
                "id": "tool-1", "name": "board_read", "args": {},
            }, "thoughtSignature": "opaque-tool-signature"}])
        return _GeminiReply()

    adapter.gemini.transport = transport
    session = ModelSession(StateStore(state), ROOT, adapter=adapter)
    host = MissionService(ROOT, state, model_session=session,
                          gemini_profiles=profiles,
                          execution_mode="offline_test", start_supervisor=False)
    try:
        run_id = host.start(LiveStartRequest(
            request_id="baxt-tool-roundtrip", question="Review a synthetic note.",
            agent_ids=["agent-baxt"],
        )).run_id
        for _ in range(100):
            changed, _wake = host._drive_run(host._run(run_id))
            if len(packets) == 2:
                break
            if not changed:
                time.sleep(0.01)
        assert len(packets) == 2
        assert any(
            part.get("thoughtSignature") == "opaque-tool-signature"
            for content in packets[1]["contents"]
            for part in content["parts"]
        )
        assert any(
            part.get("functionResponse", {}).get("id") == "tool-1"
            for content in packets[1]["contents"]
            for part in content["parts"]
        )
    finally:
        host.close()


@pytest.mark.parametrize("alias,model", [
    ("agent-synthesis", "openai/gpt-oss-120b"),
    ("agent-critique", "qwen/qwen3.8-27b"),
])
@pytest.mark.parametrize("initial,other", [("primary", "backup"),
                                            ("backup", "primary")])
def test_pinned_groq_actor_moves_between_its_two_keys_only_after_daily_refusal(
    tmp_path, monkeypatch, alias, model, initial, other,
):
    gemini_profiles = _gemini_profiles(tmp_path)
    profile_root = tmp_path / "groq-profiles"
    path = profile_root / ".local/groq-credential-profiles.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "profiles": {
        name: {"quota_domain": f"groq-synthetic-{name}",
               "quota_domain_verified": True, "enabled": True}
        for name in ("primary", "backup")
    }}))
    groq_profiles = GroqCredentialProfiles(profile_root)
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-primary-token")
    monkeypatch.setenv("GROQ_API_KEY_BACKUP", "synthetic-backup-token")
    seen = []

    def transport(request, *, timeout):
        credential = request.get_header("Authorization")
        seen.append((credential, json.loads(request.data)["model"]))
        if credential == f"Bearer synthetic-{initial}-token":
            _daily_error(request, model)
        return _Answer(model)

    adapter = SelectedModelAdapter(tmp_path)
    adapter.groq.credential_profiles = groq_profiles
    adapter.groq.transport = transport
    state = tmp_path / "state"
    host = MissionService(
        ROOT, state,
        model_session=ModelSession(StateStore(state), ROOT, adapter=adapter),
        credential_profiles=groq_profiles,
        gemini_profiles=gemini_profiles,
        execution_mode="offline_test", start_supervisor=False,
    )
    try:
        run_id = host.start(LiveStartRequest(
            request_id=f"{alias}-{initial}-synthetic", question="Review a synthetic note.",
            agent_ids=[alias], actor_routes=True, credential_profile=initial,
        )).run_id
        _drive_until(host, run_id,
                     lambda: len(host._heads("model_response_receipt")) >= 2)
        assert seen[:2] == [(f"Bearer synthetic-{initial}-token", model),
                            (f"Bearer synthetic-{other}-token", model)]
        transition = host._heads("mission_credential_transition")[0]["body"]
        assert transition["actor_alias"] == alias
        assert transition["model_id"] == model
        assert host._effective_credential(host._run(run_id), model) == (
            groq_profiles.selection(other)
        )
    finally:
        host.close()
