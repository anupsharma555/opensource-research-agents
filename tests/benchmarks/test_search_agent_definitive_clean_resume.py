"""A captured tool-call 400 stays inert through a later clean stop."""

from __future__ import annotations

import json
import shutil
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from ora.mission import MissionService
from ora.state import StateStore
from tests.benchmarks.test_search_agent_definitive_rejection_multi_resume import _chain
from tests.benchmarks.test_search_agent_runner import response, runner
from tests.mission.test_service import tool


def _clean_after_400(tmp_path, monkeypatch):
    first, request = _chain(tmp_path, monkeypatch)
    sent = []
    settled = False

    def next_http(_handler, _class, outgoing, **_kwargs):
        sent.append(outgoing.data)
        return response(outgoing, json.dumps(tool(
            "discover_capabilities", {}, 2,
        ).payload).encode())

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", next_http)
    real_time = time.time
    second = tmp_path / ".local/search-validation/synthetic-400-then-clean"
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: real_time() + 120)

        # The chain prepares both peers before resuming. Finish that batch
        # before advancing the shared clock so no lease expires mid-callback.
        start = MissionService.start

        def resume_and_settle(host, start_request):
            nonlocal settled
            receipt = start(host, start_request)
            host._drive_run(host._run(receipt.run_id))
            settled = host.dispatch.drain_active(timeout=30)
            assert settled
            return receipt

        clock.setattr(MissionService, "start", resume_and_settle)
        clock.setattr(runner, "time", SimpleNamespace(
            time=lambda: real_time() + (2120 if settled else 120),
            sleep=time.sleep,
        ))
        result = runner.run_case(
            tmp_path, second, execution_mode="offline_test",
            start_request=request, model_limit=None, token_limit=50_000,
            retrieval_limit=0, deadline_seconds=1800, resume_case=first,
        )
    assert result["outcome"] == "observation_window_ended", result
    assert result["dispatch_drain_status"] == "settled"
    assert len(sent) == 2
    return first, second, request


def _resume(tmp_path, source: Path, request: dict):
    return runner._resume_source(
        tmp_path, source, request, "offline_test", model_limit=None,
        token_limit=50_000, retrieval_limit=0, deadline_seconds=1800,
        accounting_only=False, until_complete=False,
    )


def test_historical_definitive_400_preserves_unknown_across_clean_reopen(
    tmp_path, monkeypatch,
):
    first, second, request = _clean_after_400(tmp_path, monkeypatch)
    assert _resume(tmp_path, first, request)["source_boundary"] == "provider_rejection"
    old = json.loads((first / "budget.json").read_text())["model_attempts"][-1]
    lineage = _resume(tmp_path, second, request)
    assert lineage["source_boundary"] == "clean_observation_stop"
    assert lineage["prior_cumulative"]["unknown_model_reservations"] >= old[
        "planned_tokens"
    ] > 0
    assert lineage["prior_cumulative"]["known_model_tokens"] > 0


@pytest.mark.parametrize("tamper", [
    "receipt_usage", "dispatch_status", "capacity_active", "work_result",
    "lost_reservation", "missing_work",
])
def test_historical_definitive_400_rejects_unsafe_clean_reopen(
    tmp_path, monkeypatch, tamper,
):
    _first, second, request = _clean_after_400(tmp_path, monkeypatch)
    assert _resume(tmp_path, second, request)["source_boundary"] == "clean_observation_stop"
    changed = tmp_path / ".local/search-validation" / f"synthetic-400-{tamper}"
    shutil.copytree(second, changed, symlinks=True)
    store = StateStore(changed / "state")
    rejected = next(row for row in store.records("model_response_receipt")
                    if row["body"].get("http_status") == 400)
    call_id = rejected["body"]["call_ref"]["id"]
    if tamper == "lost_reservation":
        ledger_path = changed / "cumulative-budget.json"
        ledger = json.loads(ledger_path.read_text())
        old = next(item for item in ledger["model_attempts"]
                   if item.get("status") == 400)
        ledger["planned_tokens"] -= old["planned_tokens"]
        old["planned_tokens"] = 0
        ledger_path.write_text(json.dumps(ledger))
    else:
        kind, record = {
            "receipt_usage": ("model_response_receipt", rejected),
            "dispatch_status": ("model_dispatch_attempt", next(
                row for row in store.records("model_dispatch_attempt")
                if row["body"].get("request_sha256")
                == rejected["body"]["request_sha256"])),
            "capacity_active": ("capacity_operation", next(
                row for row in store.records("capacity_operation")
                if row["body"].get("call_id") == call_id)),
            "work_result": ("executor_work", next(
                row for row in store.records("executor_work")
                if row["body"].get("spec", {}).get("call_id") == call_id)),
            "missing_work": ("executor_work", next(
                row for row in store.records("executor_work")
                if row["body"].get("spec", {}).get("call_id") == call_id)),
        }[tamper]
        field, value = {
            "receipt_usage": ("usage", {"total_tokens": 1}),
            "dispatch_status": ("status", "attempted_external_effect"),
            "capacity_active": ("external_active", True),
            "work_result": ("result_ref", {"kind": "model_response_receipt",
                                         "id": rejected["id"], "version": 1}),
            "missing_work": ("mission_id", "synthetic-other-mission"),
        }[tamper]
        store.transact(f"synthetic-400-tamper-{tamper}", {}, lambda tx: tx.put(
            kind, record["id"], {**record["body"], field: value},
            expected_version=record["version"],
        ))
    with pytest.raises(ValueError):
        _resume(tmp_path, changed, request)
