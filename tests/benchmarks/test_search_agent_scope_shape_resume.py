"""A copied 400 with one exact nested schema error can recover without replay."""

from __future__ import annotations

import json
import sqlite3
import urllib.request

from tests.benchmarks import test_search_agent_wrong_type_resume as fixture
from tests.benchmarks.test_search_agent_runner import response, runner
from tests.mission.test_scope_completion_shape_recovery import DRAFT, ERROR
from tests.mission.test_service import answer


def test_copied_scope_shape_repair_keeps_unknown_charge(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(fixture, "ERROR", {"error": {
        **ERROR, "failed_generation": DRAFT,
    }})
    source, request = fixture._stopped(tmp_path, monkeypatch)
    prior_budget = (source / "budget.json").read_bytes()
    prior_state = runner._state_digest(source / "state")
    options = fixture._resume_options()
    lineage = runner._resume_source(
        tmp_path, source, request, "offline_test",
        **{key: value for key, value in options.items() if key != "execution_mode"},
    )
    assert lineage["source_boundary"] == "provider_rejection_pending_local_repair"
    assert lineage["pending_type_repair"]["expected_feedback"] == {
        "status": "provider_rejected_scope_completion_shape",
    }
    prior_charge = json.loads(prior_budget)["planned_tokens"]
    assert lineage["next_phase_limits"]["tokens"] == 30_000 - prior_charge
    sent = []

    def corrected(_handler, _class, outgoing, **_kwargs):
        packet = json.loads(outgoing.data)
        sent.append(packet)
        payload = answer("Synthetic finding remains uncertain.", 2).payload
        payload["model"] = packet["model"]
        return response(outgoing, json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", corrected)
    output = tmp_path / ".local/search-validation/scope-shape-resumed"
    result = runner.run_case(tmp_path, output, resume_case=source,
                             start_request=request, **options)
    assert len(sent) == 1
    assert "provider_rejected_scope_completion_shape" in json.dumps(sent[0])
    assert "Synthetic pending check" not in json.dumps(sent[0])
    assert runner._state_digest(source / "state") == prior_state
    assert (output / "prior-cumulative-budget.json").read_bytes() == prior_budget
    assert result["resume_integrity_complete"] is True
    assert result["cumulative_accounting"]["unknown_model_reservations"] >= (
        prior_charge
    )


def test_legacy_output_charge_shape_still_validates_exact_rejection(
    tmp_path, monkeypatch,
) -> None:
    monkeypatch.setattr(fixture, "ERROR", {"error": {
        **ERROR, "failed_generation": DRAFT,
    }})
    source, request = fixture._stopped(tmp_path, monkeypatch)
    with sqlite3.connect(source / "state/state.sqlite3") as db:
        for kind in ("executor_work", "capacity_operation"):
            row = db.execute(
                "SELECT r.id,r.version,r.body FROM records r JOIN heads h "
                "USING(kind,id,version) WHERE r.kind=? LIMIT 1", (kind,),
            ).fetchone()
            assert row is not None
            identifier, version, raw = row
            body = json.loads(raw)
            if kind == "executor_work":
                body["spec"].pop("output_reservation_tokens", None)
            else:
                body["attempts"][-1].pop("charged_output_tokens", None)
                body["attempts"][-1].pop("reserved_output_tokens", None)
            db.execute(
                "UPDATE records SET body=? WHERE kind=? AND id=? AND version=?",
                (json.dumps(body), kind, identifier, version),
            )
    options = fixture._resume_options()
    lineage = runner._resume_source(
        tmp_path, source, request, "offline_test",
        **{key: value for key, value in options.items() if key != "execution_mode"},
    )
    assert lineage["pending_type_repair"]["expected_feedback"] == {
        "status": "provider_rejected_scope_completion_shape",
    }
