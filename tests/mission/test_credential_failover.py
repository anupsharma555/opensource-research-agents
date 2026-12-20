"""Keep a research run on its pinned model when a verified Groq lane runs out."""

from __future__ import annotations

import json
import time
import urllib.error
from io import BytesIO

import pytest

import ora.mission.service as service_module
from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.credentials import GroqCredentialProfiles
from ora.mission import MissionService
from ora.models import GroqSelectedAdapter, ModelSession
from ora.models.profiles import GPT_OSS_MODEL, QWEN_MODEL
from ora.state import StateStore
from tests.mission.test_service import ROOT, serialized_peer_name, tool


def _host(tmp_path, monkeypatch, request_id: str, transport, *, other_request_ids=(),
          backup_enabled=True, backup_allowed=True, shared_domain=False):
    run_ids = [service_module._key("run-", item)
               for item in (request_id, *other_request_ids)]
    config_root = tmp_path / "profiles"
    config_file = config_root / ".local/groq-credential-profiles.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(json.dumps({"version": 1, "profiles": {
        "primary": {
            "enabled": True, "quota_domain": "groq-test-primary",
            "quota_domain_verified": True, "allowed_run_ids": run_ids,
        },
        "backup": {
            "enabled": backup_enabled,
            "quota_domain": ("groq-test-primary" if shared_domain else "groq-test-backup"),
            "quota_domain_verified": True,
            "allowed_run_ids": run_ids if backup_allowed else [],
        },
    }}))
    profiles = GroqCredentialProfiles(config_root)
    monkeypatch.setattr(service_module, "GroqCredentialProfiles", lambda _root: profiles)
    monkeypatch.setenv("GROQ_API_KEY", "synthetic-primary-token")
    monkeypatch.setenv("GROQ_API_KEY_BACKUP", "synthetic-backup-token")
    state_dir = tmp_path / "state"
    adapter = GroqSelectedAdapter(ROOT, transport=transport)
    adapter.credential_profiles = profiles
    session = ModelSession(StateStore(state_dir), ROOT, adapter=adapter)
    return MissionService(
        ROOT, state_dir, model_session=session,
        execution_mode="offline_test", start_supervisor=False,
    )


def _request(request_id: str, profile: str, model: str) -> LiveStartRequest:
    return LiveStartRequest(
        request_id=request_id,
        question="Summarize the supplied synthetic observation.",
        evidence_text="Synthetic source: group A recorded one observation.",
        agent_ids=["agent-synthesis"],
        credential_profile=profile,
        agent_models={"agent-synthesis": {"model": model}},
    )


def _daily_error(request, model: str, *, bucket: str = "TPD"):
    unit = "tokens" if bucket == "TPD" else "requests"
    name = "tokens per day" if bucket == "TPD" else "requests per day"
    message = (
        f"Synthetic on {name} ({bucket}): Limit 200000, Used 195000, Requested 6000."
    )
    raise urllib.error.HTTPError(
        request.full_url, 429, "synthetic daily limit", {"Retry-After": "3600"},
        BytesIO(json.dumps({"error": {
            "type": unit, "code": "rate_limit_exceeded", "message": message,
        }}).encode()),
    )


class _Answer:
    headers = {"x-request-id": "synthetic-answer"}

    def __init__(self, model: str):
        self.model = model

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _limit):
        return json.dumps({
            "id": "synthetic-answer", "model": self.model,
            "choices": [{"message": {"role": "assistant", "content": "One observation."},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11},
        }).encode()


def _drive_until(host: MissionService, run_id: str, predicate, *, seconds: float = 5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        host._drive_run(host._run(run_id))
        if predicate():
            return
        time.sleep(0.01)
    pytest.fail("Expected saved failover state was not reached")


@pytest.mark.parametrize("initial,other", [("primary", "backup"), ("backup", "primary")])
@pytest.mark.parametrize("model", [GPT_OSS_MODEL, QWEN_MODEL])
def test_confirmed_daily_limit_uses_other_credential_for_same_model_and_run(
    tmp_path, monkeypatch, initial, other, model,
):
    request_id = f"daily-{initial}-{model.split('/')[-1]}"
    seen = []

    def transport(request, *, timeout):
        key = request.get_header("Authorization")
        packet = json.loads(request.data)
        seen.append((key, packet["model"]))
        if key == f"Bearer synthetic-{initial}-token":
            _daily_error(request, model)
        return _Answer(model)

    host = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        run = host.start(_request(request_id, initial, model))
        enabled = host.enable_credential_failover(
            run.run_id, f"synthetic-opt-in-{request_id}",
        )
        assert host.enable_credential_failover(
            run.run_id, f"synthetic-opt-in-{request_id}",
        ) == enabled
        _drive_until(host, run.run_id,
                     lambda: len(host._heads("model_response_receipt")) >= 2)
        assert seen[:2] == [
            (f"Bearer synthetic-{initial}-token", model),
            (f"Bearer synthetic-{other}-token", model),
        ]
        receipts = [item for item in host._heads("model_response_receipt")
                    if item["body"].get("mission_id") == host._run(run.run_id)["body"]["mission_id"]]
        assert len(receipts) == 2
        assert {(item["body"]["credential_profile"], item["body"]["status"],
                 item["body"]["http_status"]) for item in receipts} == {
            (initial, "failed", 429), (other, "complete", None),
        }
        transitions = host._heads("mission_credential_transition")
        assert len(transitions) == 1
        transition = transitions[0]["body"]
        assert transition["run_id"] == run.run_id
        assert transition["model_id"] == model
        assert transition["from_credential"] == {
            "credential_profile": initial, "quota_domain": f"groq-test-{initial}",
        }
        assert transition["to_credential"] == {
            "credential_profile": other, "quota_domain": f"groq-test-{other}",
        }
        intents = [item for item in host._heads("model_request_intent")
                   if item["body"].get("mission_id") == host._run(run.run_id)["body"]["mission_id"]]
        assert {item["body"]["credential_profile"] for item in intents} == {initial, other}
        assert {item["body"]["quota_domain"] for item in intents} == {
            f"groq-test-{initial}", f"groq-test-{other}",
        }
        assert len({item["body"]["request_sha256"] for item in intents}) == 2
        operations = [item for item in host._heads("capacity_operation")
                      if item["body"].get("run_id") == run.run_id
                      and item["body"].get("kind") == "model"]
        assert len(operations) == 2
        assert len({tuple(item["body"]["quota_scopes"]) for item in operations}) == 2
        assert host._saved_credential(host._run(run.run_id))["credential_profile"] == initial
        assert host.start(_request(request_id, initial, model)).reused is True
        assert len(host._heads("mission_credential_transition")) == 1
    finally:
        host.close()


@pytest.mark.parametrize("message,error_type", [
    ("Synthetic on tokens per minute (TPM): Limit 20000, Used 19000, Requested 6000.",
     "tokens"),
    ("Synthetic rate limit without a verified daily bucket.", "tokens"),
    ("Synthetic on requests per day (RPD): Limit 1000, Used 999, Requested 1.",
     "requests"),
])
def test_unconfirmed_or_non_token_daily_429_does_not_change_credential(
    tmp_path, monkeypatch, message, error_type,
):
    request_id = "no-switch-" + str(len(message))
    seen = []

    def transport(request, *, timeout):
        seen.append(request.get_header("Authorization"))
        raise urllib.error.HTTPError(
            request.full_url, 429, "synthetic limit", {"Retry-After": "3600"},
            BytesIO(json.dumps({"error": {
                "type": error_type, "code": "rate_limit_exceeded", "message": message,
            }}).encode()),
        )

    host = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        run = host.start(_request(request_id, "primary", GPT_OSS_MODEL))
        host.enable_credential_failover(run.run_id, f"synthetic-opt-in-{request_id}")
        _drive_until(host, run.run_id, lambda: bool(host._heads("model_response_receipt")))
        for _ in range(5):
            host._drive_run(host._run(run.run_id))
        assert seen == ["Bearer synthetic-primary-token"]
        assert host._selected_credential(host._run(run.run_id))["credential_profile"] == "primary"
    finally:
        host.close()


@pytest.mark.parametrize("alternate", ["disabled", "unallowed", "shared_domain"])
def test_daily_limit_holds_when_other_credential_is_not_independently_usable(
    tmp_path, monkeypatch, alternate,
):
    request_id = f"unusable-alternate-{alternate}"
    seen = []

    def transport(request, *, timeout):
        seen.append(request.get_header("Authorization"))
        _daily_error(request, GPT_OSS_MODEL)

    host = _host(
        tmp_path, monkeypatch, request_id, transport,
        backup_enabled=alternate != "disabled",
        backup_allowed=alternate != "unallowed",
        shared_domain=alternate == "shared_domain",
    )
    try:
        run = host.start(_request(request_id, "primary", GPT_OSS_MODEL))
        host.enable_credential_failover(run.run_id, f"synthetic-opt-in-{request_id}")
        _drive_until(host, run.run_id,
                     lambda: bool(host._heads("credential_daily_exhaustion")))
        for _ in range(5):
            host._drive_run(host._run(run.run_id))
        assert seen == ["Bearer synthetic-primary-token"]
        assert host._heads("mission_credential_transition") == []
        control = host._control(run.run_id, "agent-synthesis")["body"]
        assert control["phase"] == "retry_at"
        assert control["retry_at"] > time.time() + 3600
    finally:
        host.close()


@pytest.mark.parametrize("failure", ["size", "timeout"])
def test_size_or_uncertain_transport_failure_never_switches_credentials(
    tmp_path, monkeypatch, failure,
):
    request_id = f"not-daily-{failure}"
    seen = []

    def transport(request, *, timeout):
        seen.append(request.get_header("Authorization"))
        if failure == "timeout":
            raise urllib.error.URLError(TimeoutError("synthetic timeout"))
        raise urllib.error.HTTPError(
            request.full_url, 413, "synthetic request size", {},
            BytesIO(json.dumps({"error": {
                "type": "invalid_request_error", "code": "request_too_large",
                "message": "Synthetic input exceeds the selected model limit.",
            }}).encode()),
        )

    host = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        run = host.start(_request(request_id, "primary", GPT_OSS_MODEL))
        host.enable_credential_failover(run.run_id, f"synthetic-opt-in-{request_id}")
        _drive_until(host, run.run_id, lambda: bool(host._heads("model_response_receipt"))
                     or bool(host._heads("model_response_lost")))
        for _ in range(5):
            host._drive_run(host._run(run.run_id))
        assert seen
        assert set(seen) == {"Bearer synthetic-primary-token"}
        assert host._heads("credential_daily_exhaustion") == []
        assert host._heads("mission_credential_transition") == []
    finally:
        host.close()


def test_failover_keeps_saved_reader_result_and_pending_peer_review_in_next_input(
    tmp_path, monkeypatch,
):
    request_id = "reader-and-peer-review-continuity"
    sage_packets = []
    source_ref = None
    host = None

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        if serialized_peer_name(packet) == "Mxra":
            return tool("publish_result", {
                "title": "Synthetic peer check",
                "text": "The retained observation is narrow and needs a stated limit.",
                "citations": [], "limitations": ["Synthetic source only"],
                "answer_request_id": "pending-review-request",
            }, 1)
        sage_packets.append((request.get_header("Authorization"), packet))
        if len(sage_packets) == 1:
            assert source_ref is not None
            return tool("read_source_window", {
                "source_id": source_ref["id"],
                "source_version": source_ref["version"],
                "block_offset": 0, "char_offset": 0, "char_limit": 200,
            }, 2)
        if len(sage_packets) == 2:
            _daily_error(request, GPT_OSS_MODEL)
        return _Answer(GPT_OSS_MODEL)

    host = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id=request_id,
            question="Review a synthetic observation and the peer's methods note.",
            evidence_text="Synthetic source: group A recorded one narrow observation.",
            agent_ids=["agent-synthesis", "agent-critique"],
            credential_profile="primary",
        ))
        host.enable_credential_failover(run.run_id, "synthetic-opt-in-reader-peer")
        sage = host._control(run.run_id, "agent-synthesis")
        mxra = host._control(run.run_id, "agent-critique")
        source_ref = sage["body"]["source_refs"][0]
        host._update_control(sage, phase="retry_at", retry_at=time.time() + 3600,
                             waiting_reason="Stage peer answer before Sage's continuation")
        mission_id = host._run(run.run_id)["body"]["mission_id"]
        sent = host.mailbox.send_request(
            "synthetic-review-send", mission_id=mission_id,
            request_id="pending-review-request", message_id="pending-review-message",
            requester_id=sage["body"]["actor_id"],
            recipient_id=mxra["body"]["actor_id"],
            question="What limit follows from the synthetic observation?",
            expected_artifact="A narrow methods note",
            cause_ref=sage["body"]["proposal_ref"],
            payload={"question": "What limit follows from the synthetic observation?"},
            task_ref=sage["body"]["proposal_ref"],
        )
        assert sent["status"] == "accepted"
        assert host.mailbox.mark_delivered(
            "synthetic-review-deliver", mission_id=mission_id,
            message_id="pending-review-message",
        )["status"] == "accepted"
        _drive_until(host, run.run_id, lambda: (
            (request := host.store.get("mail_request", "pending-review-request")) is not None
            and request["body"]["status"] == "awaiting_review"
        ))
        request = host.store.get("mail_request", "pending-review-request")
        answer_ref = request["body"]["answer_refs"][0]
        host._update_control(host._control(run.run_id, "agent-synthesis"),
                             phase="ready_model", retry_at=None, waiting_reason=None)
        _drive_until(host, run.run_id, lambda: len(sage_packets) >= 3)
        assert [item[0] for item in sage_packets[:3]] == [
            "Bearer synthetic-primary-token", "Bearer synthetic-primary-token",
            "Bearer synthetic-backup-token",
        ]
        before, after = sage_packets[1][1], sage_packets[2][1]
        def reader_result(packet):
            return next(message["content"] for message in packet["messages"]
                        if message.get("role") == "tool"
                        and message.get("name") == "read_source_window")

        assert reader_result(after) == reader_result(before)
        assert len(host._heads("source_read_window")) == 1
        assert host.store.get("mail_request", request["id"])["body"]["status"] == "awaiting_review"
        serialized = json.dumps(after, ensure_ascii=False)
        assert request["id"] in serialized and answer_ref["id"] in serialized
        sage_calls = [item for item in host._heads("agent_call")
                      if item["body"].get("mission_id") == mission_id
                      and item["body"].get("instance_id") == sage["body"]["actor_id"]]
        assert len(sage_calls) == 3
        assert {(item["body"]["task_id"], item["body"]["instance_id"],
                 item["body"]["mission_id"]) for item in sage_calls} == {
            (sage["body"]["task_id"], sage["body"]["actor_id"], mission_id),
        }
        intents = [item for item in host._heads("model_request_intent")
                   if item["body"].get("call_ref", {}).get("id")
                   in {call["id"] for call in sage_calls}]
        assert len(intents) == 3
        assert all(source_ref in item["body"]["source_refs"] for item in intents)
        assert ref(host.store.get("mail_answer", answer_ref["id"])) == answer_ref
    finally:
        host.close()


@pytest.mark.parametrize("initial,other", [("primary", "backup"), ("backup", "primary")])
def test_both_daily_lanes_exhausted_hold_without_bouncing_or_replaying(
    tmp_path, monkeypatch, initial, other,
):
    request_id = f"both-daily-lanes-{initial}"
    seen = []
    source_ref = None

    def transport(request, *, timeout):
        seen.append(request.get_header("Authorization"))
        if len(seen) == 1:
            assert source_ref is not None
            return tool("read_source_window", {
                "source_id": source_ref["id"],
                "source_version": source_ref["version"],
                "block_offset": 0, "char_offset": 0, "char_limit": 200,
            }, 1)
        _daily_error(request, GPT_OSS_MODEL)

    host = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        run = host.start(_request(request_id, initial, GPT_OSS_MODEL))
        source_ref = host._control(run.run_id, "agent-synthesis")["body"]["source_refs"][0]
        host.enable_credential_failover(run.run_id, "synthetic-opt-in-both-lanes")
        _drive_until(host, run.run_id,
                     lambda: len(host._heads("credential_daily_exhaustion")) == 2)
        for _ in range(10):
            host._drive_run(host._run(run.run_id))
        assert seen == [
            f"Bearer synthetic-{initial}-token",
            f"Bearer synthetic-{initial}-token",
            f"Bearer synthetic-{other}-token",
        ]
        receipts = host._heads("model_response_receipt")
        assert len(receipts) == 3
        assert {item["body"]["credential_profile"] for item in receipts} == {
            "primary", "backup",
        }
        assert {item["body"]["status"] for item in receipts} == {
            "tool_requested", "failed",
        }
        saved_window = host._heads("source_read_window")
        assert len(saved_window) == 1
        assert source_ref in host._control(run.run_id, "agent-synthesis")["body"]["source_refs"]
        assert len(host._heads("credential_daily_exhaustion")) == 2
        assert len(host._heads("mission_credential_failover")) == 1
    finally:
        host.close()

    reopened = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        assert reopened.start(_request(request_id, initial, GPT_OSS_MODEL)).reused is True
        for _ in range(10):
            reopened._drive_run(reopened._run(run.run_id))
        assert len(seen) == 3
        assert len(reopened._heads("credential_daily_exhaustion")) == 2
        assert len(reopened._heads("mission_credential_failover")) == 1
        assert reopened._heads("source_read_window") == saved_window
        assert reopened._heads("model_response_receipt") == receipts
    finally:
        reopened.close()


def test_one_runs_opt_in_does_not_authorize_another_run(tmp_path, monkeypatch):
    first_id, second_id = "opted-daily-run", "separate-unopted-run"
    seen = []

    def transport(request, *, timeout):
        key = request.get_header("Authorization")
        seen.append(key)
        if key == "Bearer synthetic-primary-token":
            _daily_error(request, GPT_OSS_MODEL)
        return _Answer(GPT_OSS_MODEL)

    host = _host(tmp_path, monkeypatch, first_id, transport,
                 other_request_ids=(second_id,))
    try:
        first = host.start(_request(first_id, "primary", GPT_OSS_MODEL))
        host.enable_credential_failover(first.run_id, "synthetic-opt-in-only-first")
        _drive_until(host, first.run_id,
                     lambda: len(host._heads("model_response_receipt")) >= 2)
        second = host.start(_request(second_id, "primary", GPT_OSS_MODEL))
        for _ in range(10):
            host._drive_run(host._run(second.run_id))
        assert host.store.get(
            "mission_credential_failover", f"credential-failover:{second.run_id}",
        ) is None
        assert host._saved_credential(host._run(second.run_id))["credential_profile"] == "primary"
        assert seen == ["Bearer synthetic-primary-token", "Bearer synthetic-backup-token"]
    finally:
        host.close()


def test_one_models_daily_limit_does_not_reroute_another_model_in_same_run(
    tmp_path, monkeypatch,
):
    request_id = "oss-daily-qwen-independent"
    seen = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        role = serialized_peer_name(packet)
        key = request.get_header("Authorization")
        model = packet["model"]
        seen.append((role, key, model))
        if role == "Sage" and key == "Bearer synthetic-primary-token":
            _daily_error(request, model)
        return _Answer(model)

    host = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id=request_id,
            question="Prepare two independent synthetic observations.",
            evidence_text="Synthetic source: one observation and a stated limit.",
            agent_ids=["agent-synthesis", "agent-critique"],
            required_agent_ids=["agent-synthesis", "agent-critique"],
            credential_profile="primary",
            agent_models={"agent-critique": {"model": QWEN_MODEL}},
        ))
        host.enable_credential_failover(run.run_id, "synthetic-opt-in-mixed-model")
        mxra = host._control(run.run_id, "agent-critique")
        host._update_control(mxra, phase="retry_at", retry_at=time.time() + 3600,
                             waiting_reason="Stage Qwen after OSS daily failover")
        _drive_until(host, run.run_id, lambda: host._control(
            run.run_id, "agent-synthesis",
        )["body"]["phase"] == "done")
        assert seen[:2] == [
            ("Sage", "Bearer synthetic-primary-token", GPT_OSS_MODEL),
            ("Sage", "Bearer synthetic-backup-token", GPT_OSS_MODEL),
        ]
        host._update_control(host._control(run.run_id, "agent-critique"),
                             phase="ready_model", retry_at=None, waiting_reason=None)
        _drive_until(host, run.run_id, lambda: any(role == "Mxra" for role, *_ in seen))
        assert next(item for item in seen if item[0] == "Mxra") == (
            "Mxra", "Bearer synthetic-primary-token", QWEN_MODEL,
        )
        policy = host.store.get("mission_credential_failover", f"credential-failover:{run.run_id}")
        assert policy["body"]["routes"] == {
            GPT_OSS_MODEL: {
                "credential_profile": "backup", "quota_domain": "groq-test-backup",
            },
        }
    finally:
        host.close()


def test_confirmed_daily_exhaustion_is_shared_but_second_run_needs_own_opt_in(
    tmp_path, monkeypatch,
):
    first_id, second_id = "daily-donor", "daily-recipient"
    seen = []

    def transport(request, *, timeout):
        key = request.get_header("Authorization")
        seen.append(key)
        if key == "Bearer synthetic-primary-token":
            _daily_error(request, GPT_OSS_MODEL)
        return _Answer(GPT_OSS_MODEL)

    host = _host(tmp_path, monkeypatch, first_id, transport,
                 other_request_ids=(second_id,))
    try:
        first = host.start(_request(first_id, "primary", GPT_OSS_MODEL))
        host.enable_credential_failover(first.run_id, "synthetic-opt-in-donor")
        _drive_until(host, first.run_id,
                     lambda: host._run(first.run_id)["body"]["status"] == "completed")
        assert seen == ["Bearer synthetic-primary-token", "Bearer synthetic-backup-token"]
        second = host.start(_request(second_id, "primary", GPT_OSS_MODEL))
        host.enable_credential_failover(second.run_id, "synthetic-opt-in-recipient")
        _drive_until(host, second.run_id,
                     lambda: host._run(second.run_id)["body"]["status"] == "completed")
        assert seen == [
            "Bearer synthetic-primary-token", "Bearer synthetic-backup-token",
            "Bearer synthetic-backup-token",
        ]
        second_receipts = [item for item in host._heads("model_response_receipt")
                           if item["body"].get("mission_id")
                           == host._run(second.run_id)["body"]["mission_id"]]
        assert len(second_receipts) == 1
        assert second_receipts[0]["body"]["credential_profile"] == "backup"
        assert len(host._heads("credential_daily_exhaustion")) == 1
        assert len(host._heads("mission_credential_transition")) == 2
    finally:
        host.close()


def test_two_model_lanes_can_transition_without_changing_each_others_model(
    tmp_path, monkeypatch,
):
    request_id = "two-model-daily-transitions"
    seen = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        key, model = request.get_header("Authorization"), packet["model"]
        seen.append((key, model))
        if key == "Bearer synthetic-primary-token":
            _daily_error(request, model)
        return _Answer(model)

    host = _host(tmp_path, monkeypatch, request_id, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id=request_id,
            question="Prepare independent synthetic observations from both roles.",
            evidence_text="Synthetic source: one observation with a limit.",
            agent_ids=["agent-synthesis", "agent-critique"],
            required_agent_ids=["agent-synthesis", "agent-critique"],
            credential_profile="primary",
            agent_models={"agent-critique": {"model": QWEN_MODEL}},
        ))
        host.enable_credential_failover(run.run_id, "synthetic-opt-in-two-models")
        _drive_until(host, run.run_id,
                     lambda: host._run(run.run_id)["body"]["status"] == "completed",
                     seconds=10)
        assert set(seen) == {
            ("Bearer synthetic-primary-token", GPT_OSS_MODEL),
            ("Bearer synthetic-backup-token", GPT_OSS_MODEL),
            ("Bearer synthetic-primary-token", QWEN_MODEL),
            ("Bearer synthetic-backup-token", QWEN_MODEL),
        }
        assert len(seen) == 4
        transitions = host._heads("mission_credential_transition")
        assert {item["body"]["model_id"] for item in transitions} == {
            GPT_OSS_MODEL, QWEN_MODEL,
        }
        assert all(item["body"]["to_credential"]["credential_profile"] == "backup"
                   for item in transitions)
    finally:
        host.close()
