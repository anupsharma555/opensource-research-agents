"""A private pre-HTTP guard accepts valid host packet alternatives offline."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import urllib.request

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.live.provider import URL
from ora.mission.service import TOOL_SCHEMAS
from ora.models import GroqSelectedAdapter, SourceUse
from ora.models.profiles import QWEN_MODEL
from ora.retrieval.agent_validation_budget import AgentBudget, BudgetAdmissionStop, BudgetStop
from ora.state.store import canonical
from tests.mission.test_report_window_continuity import continuation, packed
from tests.mission.test_service import service
from tests.mission.test_source_rich_preparation import _prepared, _three_source_host
from tests.models.test_groq import config


class _Response(io.BytesIO):
    status = 200
    code = 200


def _invited_actor_packet(tmp_path, monkeypatch):
    host = service(tmp_path, monkeypatch, lambda *_a, **_kw: pytest.fail(
        "Invited actor packet must be prepared without model dispatch",
    ))
    try:
        run = host.start(LiveStartRequest(
            request_id="synthetic-invited-packet",
            question="Ask a peer to appraise the synthetic claim.",
            evidence_text="Synthetic source: the groups were measured at different times.",
            agent_ids=["agent-synthesis"], required_agent_ids=["agent-synthesis"],
        ))
        sage = host._control(run.run_id, "agent-synthesis")
        invited = host.work.invite(
            "invite-packet-peer", run_ref=ref(host._run(run.run_id)),
            actor_id=sage["body"]["actor_id"], source_control_ref=ref(sage),
            proposal_ref=sage["body"]["proposal_ref"],
            recipient_alias="agent-critique",
            objective="Independently check the synthetic claim",
            expected_artifact="Short independent note",
            invitation_id="synthetic-packet-invitation",
        )
        assert invited["status"] == "accepted"
        review = host.store.get(**invited["review_control_ref"])
        accepted = host.work.respond_invitation(
            "accept-packet-invitation", run_ref=ref(host._run(run.run_id)),
            recipient_id=review["body"]["actor_id"],
            review_control_ref=ref(review), invitation_ref=invited["invitation_ref"],
            decision="accepted",
        )
        assert accepted["status"] == "accepted"
        peer = host.store.get("mission_task_control", accepted["work_control_ref"]["id"])
        assert host._schedule_model(peer)
        peer = host.store.get("mission_task_control", accepted["work_control_ref"]["id"])
        assert host._run(run.run_id)["body"]["agent_ids"] == ["agent-synthesis"]
        call = host.store.get(**peer["body"]["call_ref"])
        intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:1")
        raw = host.store.read_blob(intent["body"]["blob"]["sha256"])
        assert hashlib.sha256(raw).hexdigest() == intent["body"]["request_sha256"]
        assert call["body"]["instance_id"] == peer["body"]["actor_id"]
        return raw, intent["body"]["request_sha256"]
    finally:
        host.close()


def _source_free_packet(tmp_path, monkeypatch):
    host, run, sources, texts = _three_source_host(tmp_path, monkeypatch, items=70)
    try:
        _control, _call, intent, packet, budget = _prepared(
            host, run.run_id, "agent-synthesis",
        )
        assert budget["source_turn_mode"] == "source_free_recovery"
        current = [json.loads(message["content"]) for message in packet["messages"]
                   if message["role"] == "user" and message["content"].startswith("{")]
        assert any(item.get("source_free_reading_navigation") for item in current)
        assert all(text not in canonical(packet) for text in texts)
        raw = host.store.read_blob(intent["body"]["blob"]["sha256"])
        return raw, intent["body"]["request_sha256"]
    finally:
        host.close()


def _reader_packet(tmp_path, _monkeypatch):
    saved, later = continuation(tmp_path)
    store, _context, _task, copy_ref, refs, _parent, _text, _response, window, _result = saved
    pack = packed(saved, later)
    selected = store.get(**refs["control"])["body"]["selected_passage_refs"][copy_ref["id"]]
    source_text = "\n".join(store.get(**pointer)["body"]["text"] for pointer in selected)
    adapter = GroqSelectedAdapter(tmp_path)
    prepared = adapter.prepare(
        config(), call_id="reader-variant", attempt_id="reader-variant-attempt",
        task_category="collect", phase="collect", messages=pack.messages,
        tools=tuple({"type": "function", "function": {
            "name": name, "parameters": TOOL_SCHEMAS[name],
        }} for name in ("read_context_record", "read_source_window")),
        sources=(SourceUse(
            copy_ref["id"], copy_ref["version"],
            hashlib.sha256(source_text.encode()).hexdigest(),
            "permitted", True, text=source_text, route="direct",
        ),),
    )
    assert any(message.get("name") == "read_context_record"
               and json.loads(message["content"])["text"] == window["text"]
               for message in prepared.body["messages"])
    return canonical(prepared.body).encode(), prepared.request_sha256


@pytest.mark.parametrize("variant", ["invited_actor", "source_free", "reader"])
def test_real_packet_variants_pass_safety_guard_and_preserve_no_effect_identity(
    tmp_path, monkeypatch, variant,
):
    raw, expected_sha = {
        "invited_actor": _invited_actor_packet,
        "source_free": _source_free_packet,
        "reader": _reader_packet,
    }[variant](tmp_path / "fixture", monkeypatch)
    packet = json.loads(raw)
    outgoing = urllib.request.Request(URL, data=raw, method="POST")
    calls = []

    def safety_guard(candidate):
        assert candidate is outgoing
        assert hashlib.sha256(candidate.data).hexdigest() == expected_sha
        assert packet["model"] in {"openai/gpt-oss-120b", QWEN_MODEL}
        assert packet["stream"] is False

    def opener(_handler, _request, **_kwargs):
        calls.append(1)
        return _Response(b'{"usage":{"total_tokens":20}}')

    options = {"model_limit": 1, "token_limit": 30_000, "retrieval_limit": 0,
               "allow_qwen_text": packet["model"] == QWEN_MODEL,
               "qwen_estimate_policy": "native_when_supported"}
    with AgentBudget(tmp_path / "accepted.json", **options) as budget:
        budget.open(opener, object(), outgoing, pre_http_guard=safety_guard)
        assert budget.data["model_attempts"][0]["state"] == "observed"
        assert budget.data["planned_tokens"] == 20
    assert calls == [1]

    def rejected(candidate):
        safety_guard(candidate)
        raise AssertionError("private evaluator expected a different packet shape")

    path = tmp_path / "no-effect.json"
    with AgentBudget(path, **options) as budget:
        with pytest.raises(BudgetAdmissionStop, match="pre_http_no_effect"):
            budget.open(opener, object(), outgoing, pre_http_guard=rejected)
        entry = budget.data["model_attempts"][0]
        assert entry["request_sha256"] == expected_sha
        assert entry["no_effect_receipt"]["request_sha256"] == expected_sha
        assert entry["no_effect_receipt"]["opener_entered"] is False
        assert entry["no_effect_receipt"]["released_reservation_tokens"] == (
            entry["estimated_input_tokens"] + entry["output_reservation"]
        )
        assert budget.data["planned_tokens"] == 0
    assert calls == [1]
    copied = tmp_path / "copied-no-effect.json"
    shutil.copyfile(path, copied)
    with pytest.raises(BudgetStop, match="pre_http_no_effect"):
        with AgentBudget(copied, **options):
            pytest.fail("copied no-effect request was replayed")
