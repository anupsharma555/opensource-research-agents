"""One long synthetic HTML copy can carry a checked window into Qwen's next input."""

from __future__ import annotations

import hashlib
import json

import pytest

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.evidence import read_source_window
from ora.evidence.intake import extract_copy_blocks
from ora.models.profiles import QWEN_MODEL
from ora.models.token_estimate import estimate_request_tokens
from tests.mission.test_selected_window_admission import _saved_tool_request
from tests.mission.test_service import service

MARKER = "SYNTHETIC_CHECKED_HEAT_PARAGRAPH"
TARGET = (MARKER + " describes a local heat observation, its input conditions, "
          "and a limited interpretation for one synthetic setting. "
          + "Checked evidence must not become a broad outcome claim.")
HTML = ("<html><body><main><h1>Synthetic heat note</h1>"
        + "".join(f"<p>Section {i}: " + "Context on local measurement and uncertainty. " * 5
                  + "</p>" for i in range(16))
        + f"<p>{TARGET}</p>"
        + "".join(f"<p>Section {i}: " + "Further synthetic context and caveats. " * 5
                  + "</p>" for i in range(17, 235))
        + "</main></body></html>").encode()


class _SyntheticLimit:
    """Inject numeric limit advice only; this fixture is not a provider receipt."""

    def latest(self, scope):
        return {
            "scope": scope, "observed_limit_tokens": 8000,
            "observed_input_limit_tokens": 7000,
            "input_admission_discrepancy_tokens": 58,
            "input_limit_receipt_ref": {"kind": "model_response_receipt",
                                        "id": "synthetic-input-limit", "version": 1},
            "input_limit_source_state_path": "synthetic-test-only",
            "input_limit_basis": "synthetic_limit_fixture",
            "receipt_ref": {"kind": "model_response_receipt",
                            "id": "synthetic-combined-limit", "version": 1},
            "source_state_path": "synthetic-test-only",
            "request_sha256": "a" * 64,
            "basis": "synthetic_limit_fixture",
        }


def _stage_html(host, run_id):
    run = host._run(run_id)
    control = host._control(run_id, "agent-synthesis")
    assert not run["body"]["source_refs"] and not control["body"]["source_refs"]
    digest = hashlib.sha256(HTML).hexdigest()
    publication = host.evidence.register_publication(
        f"synthetic-html-publication:{run_id}", identifiers={},
        title="Synthetic long HTML evidence", verification="Test fixture bytes",
    )["publication_ref"]
    encounter = host.evidence.record_encounter(
        f"synthetic-html-encounter:{run_id}", publication_ref=publication,
        retrieval_hit_ref=None, status="accepted", access_surface="passage",
        retrieved_at=run["body"]["created_at"], route="user_supplied",
    )["encounter_ref"]
    saved = host.evidence.add_copy(
        f"synthetic-html-copy:{run_id}", publication, encounter,
        content=HTML, content_sha256=digest, mime_type="text/html",
        source_version="synthetic-html-v1", access_surface="passage",
        retrieved_at=run["body"]["created_at"], rights_basis="Synthetic local test input",
        retain_bytes=True, reference="https://example.org/synthetic-heat",
        passages=[], inspection_state="checked",
        validation_record=f"ora-intake-v1:stdlib-htmlparser-structured-v5:source-sha256={digest}",
        mapping_version="ora-intake-v1:stdlib-htmlparser-structured-v5",
    )
    copy_ref = saved["copy_ref"]
    blocks, parser = extract_copy_blocks(HTML, host.store.get(**copy_ref)["body"])
    assert parser == "stdlib-htmlparser-structured-v5" and len(blocks) >= 235

    def grant(tx):
        copy = tx.get(**copy_ref)
        quality = tx.put("intake_quality", f"synthetic-html-quality:{run_id}", {
            "schema": "ora.evidence.intake_quality.v1", "copy_ref": copy_ref,
            "source_sha256": digest, "byte_length": len(HTML),
            "source_version": "synthetic-html-v1",
            "stored_content_type": "text/html",
            "source_url": "https://example.org/synthetic-heat",
            "classification": "passage", "parser": "stdlib-htmlparser-structured-v5",
            "parser_version": "ora-intake-v1", "rights_status": "permitted",
            "rights_basis": "Synthetic local test input", "truncated": False,
            "selected_locators": [],
            "inspected_text_length": sum(len(block.text) for block in blocks),
        })
        use = tx.put("source_use", f"synthetic-html-use:{run_id}", {
            "schema": "ora.evidence.source_use.v1", "copy_ref": copy_ref,
            "source_sha256": digest, "rights_status": "permitted",
            "rights_basis": "Synthetic local test input",
            "allowed_uses": ["storage", "model_input", "factual_synthesis"],
            "export_allowed": False, "policy_status": "granted",
            "quality_ref": ref(quality),
            "source_url": "https://example.org/synthetic-heat",
        })
        tx.link(quality, copy, "depends_on")
        tx.link(use, quality, "depends_on")
        tx.bind("source_use.copy", f"{copy_ref['id']}:{copy_ref['version']}",
                "source_use", use["id"])
        return ref(use)

    use_ref = host.store.transact(f"synthetic-html-grant:{run_id}", {}, grant,
                                  mission_id=run["body"]["mission_id"])

    def link(tx):
        current_run = tx.get("mission_run", run_id)
        current_control = tx.get("mission_task_control", control["id"])
        tx.put("mission_run", run_id, {
            **current_run["body"], "source_refs": [copy_ref],
        }, expected_version=current_run["version"])
        tx.put("mission_task_control", control["id"], {
            **current_control["body"], "source_refs": [copy_ref],
        }, expected_version=current_control["version"])
        return copy_ref

    host.store.transact(f"synthetic-html-link:{run_id}", {}, link,
                        mission_id=run["body"]["mission_id"])
    assert host.context._source_status(host.store.get(**copy_ref))["model_input_status"] == "permitted"
    target_offset = next(i for i, block in enumerate(blocks) if MARKER in block.text)
    return copy_ref, use_ref, target_offset


def _window_turn(host, control, copy_ref, offset, number):
    window = read_source_window(host.evidence, f"synthetic-html-window-{number}",
                                copy_ref, block_offset=offset, block_limit=1,
                                char_offset=0, char_limit=1200)
    window.update(
        requested_char_limit=1200, effective_char_limit=1200,
        returned_chars=sum(len(item["text_preview"]) for item in window["passages"]),
        remaining_in_block_chars=next((item["characters"] for item in window["omissions"]
                                       if item["reason"] == "remaining_characters_in_block"), 0),
        next_request={"source_id": copy_ref["id"], "source_version": copy_ref["version"],
                      **window["next_cursor"], "char_limit": 1200,
                      "selection_mode": "replace"},
    )
    window["passages"] = [
        {**item, "span_id": host.store.get(**item["passage_ref"])["body"]["span_id"]}
        for item in window["passages"]
    ]
    window["model_selection"] = {
        "mode": "replace", "passage_refs": window["passage_refs"],
        "prior_passage_refs": control["body"]["selected_passage_refs"].get(copy_ref["id"], []),
    }
    response, _ = _saved_tool_request(
        host, control, response_id=f"synthetic-html-response-{number}",
        tool_id=f"synthetic-html-tool-{number}", name="read_source_window",
        arguments={"source_id": copy_ref["id"], "source_version": 1,
                   "block_offset": offset, "char_offset": 0, "char_limit": 1200,
                   "selection_mode": "replace"},
        result=window, completion_tokens=300,
    )
    return window, response


def _prepare(tmp_path, monkeypatch, *, old_gate=False, revoke=False):
    def no_provider(_request, *, timeout):
        pytest.fail("Synthetic preparation attempted a provider request")

    host = service(tmp_path, monkeypatch, no_provider)
    host.provider_limit_cache = _SyntheticLimit()
    run = host.start(LiveStartRequest(
        request_id="synthetic-one-html-qwen", question="Summarize the checked synthetic heat passage.",
        agent_ids=["agent-synthesis"], agent_models={"agent-synthesis": {
            "model": QWEN_MODEL, "max_completion_tokens": 960,
            "reasoning_effort": "medium",
        }},
    ))
    copy_ref, use_ref, offset = _stage_html(host, run.run_id)
    control = host._control(run.run_id, "agent-synthesis")
    assert host._schedule_model(control)
    control = host._control(run.run_id, "agent-synthesis")
    first_window, first = _window_turn(host, control, copy_ref, 0, 1)
    second, _ = _saved_tool_request(
        host, control, response_id="synthetic-html-response-2",
        tool_id="synthetic-html-tool-2", name="request_capability",
        arguments={"tool_id": "search_saved_passages"},
        result={"status": "selected_for_next_turn", "tool_id": "search_saved_passages"},
        completion_tokens=300,
    )
    third, _ = _saved_tool_request(
        host, control, response_id="synthetic-html-response-3",
        tool_id="synthetic-html-tool-3", name="search_saved_passages",
        arguments={"query": "synthetic heat passage", "limit": 5},
        result={"result_count": 0, "results": []}, completion_tokens=300,
    )
    selected_window, fourth = _window_turn(host, control, copy_ref, offset, 4)
    assert MARKER in selected_window["passages"][0]["text_preview"]
    host._update_control(
        control, phase="ready_model", response_ref=fourth,
        tool_turn_refs=[first, second, third, fourth],
        requested_capabilities=["search_saved_passages"],
        selected_passage_refs={copy_ref["id"]: selected_window["passage_refs"]},
        read_window_refs=[first_window["window_ref"], selected_window["window_ref"]],
    )
    control = host._control(run.run_id, "agent-synthesis")
    if revoke:
        use = host.store.get(**use_ref)
        host.store.transact("synthetic-html-revoke", {},
                            lambda tx: tx.put("source_use", use["id"], {
                                **use["body"], "policy_status": "revoked", "allowed_uses": [],
                            }, expected_version=use["version"]),
                            mission_id=control["body"]["mission_id"])
    if old_gate:
        original = host._requested_window_source_plan
        host._requested_window_source_plan = (
            lambda current, plan: None if len(current["body"]["source_refs"]) < 2
            else original(current, plan)
        )
    assert host._schedule_model(control)
    next_control = host._control(run.run_id, "agent-synthesis")
    call = host.store.get(**next_control["body"]["call_ref"])
    intent = host.store.get("model_request_intent", f"model-intent:{call['id']}:{call['version']}")
    raw = host.store.read_blob(intent["body"]["blob"]["sha256"])
    return host, copy_ref, intent, raw


def test_single_source_checked_html_window_reaches_exact_qwen_request(tmp_path, monkeypatch):
    host, copy_ref, intent, raw = _prepare(tmp_path, monkeypatch)
    try:
        request = json.loads(raw)
        sent = json.dumps(request["messages"], ensure_ascii=False)
        estimate = estimate_request_tokens(raw)
        assert request["model"] == QWEN_MODEL
        assert request["max_completion_tokens"] == 960
        assert estimate.tokens + 128 <= 7000
        assert MARKER in sent and "saved_text_omitted_for_input_fit" not in sent
        assert intent["body"]["source_refs"] == [copy_ref]
        assert intent["body"]["context_source_dependency_refs"] == [copy_ref]
        included = host.store.get("context_inclusion", f"context:{intent['id']}")
        assert included["body"]["source_refs"] == [copy_ref]
        budget = host.store.get("mission_call_budget", intent["body"]["call_ref"]["id"])
        assert budget["body"]["source_turn_mode"] == "requested_window_recovery"
        tools = {item["function"]["name"] for item in request["tools"]}
        assert {"read_source_window", "request_capability", "publish_result"} <= tools
    finally:
        host.close()


def test_old_gate_omits_checked_text_under_same_synthetic_pressure(tmp_path, monkeypatch):
    host, copy_ref, intent, raw = _prepare(tmp_path, monkeypatch, old_gate=True)
    try:
        sent = json.dumps(json.loads(raw)["messages"], ensure_ascii=False)
        assert MARKER not in sent
        assert "saved_text_omitted_for_input_fit" in sent
        assert intent["body"]["source_refs"] == []
    finally:
        host.close()


def test_revoked_one_source_cannot_enter_qwen_request(tmp_path, monkeypatch):
    host, copy_ref, intent, raw = _prepare(tmp_path, monkeypatch, revoke=True)
    try:
        sent = json.dumps(json.loads(raw)["messages"], ensure_ascii=False)
        assert MARKER not in sent
        assert intent["body"]["source_refs"] == []
        assert intent["body"]["context_source_dependency_refs"] == []
        use = host.store.resolve("source_use.copy", f"{copy_ref['id']}:{copy_ref['version']}")
        assert use["body"]["policy_status"] == "revoked"
    finally:
        host.close()
