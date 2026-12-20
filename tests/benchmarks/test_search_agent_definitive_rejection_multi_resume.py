"""A captured HTTP 400 remains inert across a later partial and token cap."""

from __future__ import annotations

import json
import shutil
import urllib.request

import pytest

from ora.coordination.board import ref
from ora.state import StateStore
from tests.benchmarks import test_search_agent_cap_multi_resume as chain
from tests.benchmarks.test_search_agent_malformed_resume import ERROR
from tests.benchmarks.test_search_agent_runner import response, runner


def _chain(tmp_path, monkeypatch):
    original_response = chain.response

    def definitive_rejection(outgoing, body, content_type="application/json", status=200):
        if status == 503:
            body = json.dumps(ERROR).encode()
            status = 400
        return original_response(outgoing, body, content_type, status)

    monkeypatch.setattr(chain, "response", definitive_rejection)
    first, request = chain._synthetic_chain(tmp_path, monkeypatch)
    ledger = json.loads((first / "budget.json").read_text())
    assert [item["status"] for item in ledger["model_attempts"]] == [200, 400]
    return first, request


def _resume(tmp_path, source, request, *, token_limit, increase):
    return runner._resume_source(
        tmp_path, source, request, "offline_test", model_limit=None,
        token_limit=token_limit, retrieval_limit=0, deadline_seconds=1800,
        accounting_only=False, until_complete=False,
        token_ceiling_increase=increase,
    )


def test_definitive_rejection_pending_work_survives_later_partial_and_token_cap(
    tmp_path, monkeypatch,
):
    first, request = _chain(tmp_path, monkeypatch)
    assert runner._resume_source(
        tmp_path, first, request, "offline_test", model_limit=None,
        token_limit=50_000, retrieval_limit=0, deadline_seconds=1800,
        accounting_only=False, until_complete=False,
    )["source_boundary"] == "provider_rejection"

    calls = []

    def partial_http(_handler, _class, outgoing, **_kwargs):
        calls.append(outgoing)
        if len(calls) != 1:
            pytest.fail("Token cap should stop later calls before HTTP")
        payload = {
            "id": "synthetic-later-partial", "model": "openai/gpt-oss-120b",
            "choices": [{"message": {"role": "assistant", "content": None,
                                     "tool_calls": []}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40_000, "completion_tokens": 1_000,
                      "total_tokens": 41_000},
        }
        return response(outgoing, json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", partial_http)
    second = tmp_path / ".local/search-validation/synthetic-definitive-cap"
    result = runner.run_case(
        tmp_path, second, execution_mode="offline_test", start_request=request,
        resume_case=first, model_limit=None, token_limit=50_000,
        token_ceiling_increase=15_000, retrieval_limit=0, deadline_seconds=1800,
    )
    assert result["outcome"] == "token_cap", result
    assert len(calls) == 1
    store = StateStore(second / "state", read_only=True)
    rejected = next(row for row in store.records("model_response_receipt")
                    if row["body"].get("http_status") == 400)
    old_work = next(row for row in store.records("executor_work")
                    if row["body"].get("spec", {}).get("call_id")
                    == rejected["body"]["call_ref"]["id"])
    assert old_work["body"]["phase"] == "pending"
    assert old_work["body"].get("receipt_ref") is None
    assert old_work["body"].get("result_ref") is None
    assert _resume(tmp_path, second, request, token_limit=65_000,
                   increase=5_000)["source_boundary"] == "clean_token_cap_stop"

    for tamper in ("work_result", "capacity_active"):
        changed_path = tmp_path / ".local/search-validation" / f"synthetic-definitive-{tamper}"
        shutil.copytree(second, changed_path, symlinks=True)
        changed = StateStore(changed_path / "state")
        if tamper == "work_result":
            current = changed.get("executor_work", old_work["id"])
            changed.transact("synthetic-forged-work-result", {}, lambda tx: tx.put(
                "executor_work", current["id"], {
                    **current["body"], "result_ref": ref(rejected),
                }, expected_version=current["version"]),
            )
        else:
            capacity_id = old_work["id"].replace("executor-work:", "executor-cap:", 1)
            current = changed.get("capacity_operation", capacity_id)
            changed.transact("synthetic-forged-active-capacity", {}, lambda tx: tx.put(
                "capacity_operation", current["id"], {
                    **current["body"], "external_active": True,
                }, expected_version=current["version"]),
            )
        with pytest.raises(ValueError, match="exact active run"):
            _resume(tmp_path, changed_path, request, token_limit=65_000,
                    increase=5_000)
