"""A permitted accepted parent report uses spare follow-up input space."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveFollowupRequest, LiveStartRequest
from ora.coordination.board import ref
from ora.mission.context import ContextError
from tests.mission.test_service import answer, drain, service, tool

SOURCE = "Synthetic supplied abstract with one measured result and a limit."


def _index(packet: dict) -> dict:
    views = []
    for message in packet["messages"]:
        try:
            value = json.loads(message.get("content") or "")
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and "followup_target" in value:
            views.append(value)
    assert len(views) == 1
    return views[0]


def _case(tmp_path, monkeypatch, *, report_body: str, read_report: bool = False):
    packets = []
    state = {"child_calls": 0}

    def model(request, *, timeout):
        packet = json.loads(request.data)
        if "child_run" not in state:
            source = host._run(state["parent_run"])["body"]["source_refs"][0]
            return tool("publish_result", {
                "title": "Synthetic working report", "text": report_body,
                "citations": [{"source_id": source["id"], "span_id": "supplied-1"}],
                "limitations": ["Synthetic only"],
            }, 1)
        packets.append(packet)
        state["child_calls"] += 1
        number = state["child_calls"]
        if read_report and number == 1:
            state["reader"] = _index(packet)["followup_target"][
                "fetch_exact_parent_target"
            ]
            return tool("request_capability", {"tool_id": "read_context_record"}, number + 1)
        if read_report and number == 2:
            return tool("read_context_record", {
                key: value for key, value in state["reader"].items() if key != "tool"
            }, number + 1)
        return answer("Synthetic follow-up decision.", number + 1)

    host = service(tmp_path, monkeypatch, model)
    host.credential_profiles.is_run_enabled = lambda _profile, _run: True
    host.session.adapter.credential_profiles.is_enabled = lambda _profile: True
    parent = host.start(LiveStartRequest(
        request_id="synthetic-inline-parent", question="Save a source-linked report.",
        evidence_text=SOURCE, agent_ids=["agent-synthesis"],
    ))
    state["parent_run"] = parent.run_id
    drain(host, parent.run_id)
    snapshot = host.state(parent.run_id).snapshot
    assert len(snapshot.artifacts) == 1
    report = host.store.get("report", snapshot.artifacts[0].id)
    child = host.followup(LiveFollowupRequest(
        request_id="synthetic-inline-child", parent_run_id=parent.run_id,
        parent_snapshot_id=snapshot.snapshot_id,
        target_id=report["id"], target_version=report["version"],
        question="Use the accepted prior report in a supported decision.",
        agent_ids=["agent-synthesis"],
    ))
    state["child_run"] = child.run_id
    drain(host, child.run_id)
    return host, report, packets


def test_small_permitted_parent_report_is_full_in_serialized_followup(tmp_path, monkeypatch):
    body = "Synthetic retained finding and limitation. " * 18
    host, report, packets = _case(tmp_path, monkeypatch, report_body=body)
    try:
        target = _index(packets[0])["followup_target"]
        assert target["target_ref"] == {
            "kind": "report", "id": report["id"], "version": report["version"],
        }
        assert target["target_body_text"] == body
        assert target["target_body_delivery"] == "complete_saved_body"
        assert "target_body_preview" not in target
        assert target["target_text_status"] == "available"
        assert len(target["source_dependency_refs"]) == 1
        assert target["fetch_exact_parent_target"]["tool"] == "read_context_record"
    finally:
        host.close()


def test_large_parent_report_keeps_exact_reader_fallback(tmp_path, monkeypatch):
    body = "Long synthetic report sentence. " * 250
    host, report, packets = _case(tmp_path, monkeypatch, report_body=body)
    try:
        target = _index(packets[0])["followup_target"]
        assert target["target_ref"]["id"] == report["id"]
        assert "target_body_text" not in target
        assert body not in json.dumps(packets[0], ensure_ascii=False)
        assert target["fetch_exact_parent_target"]["tool"] == "read_context_record"
        assert target["target_text_status"] == "available"
    finally:
        host.close()


def test_current_reader_result_does_not_duplicate_parent_body(tmp_path, monkeypatch):
    body = "Distinct saved parent report text. " * 12
    host, report, packets = _case(
        tmp_path, monkeypatch, report_body=body, read_report=True,
    )
    try:
        assert len(packets) == 3
        target = _index(packets[-1])["followup_target"]
        result = next(json.loads(message["content"])
                      for message in packets[-1]["messages"]
                      if message.get("name") == "read_context_record")
        assert result["ref"]["id"] == report["id"]
        assert result["report_text_status"] == "available"
        assert '"body":' + json.dumps(body, ensure_ascii=False) in result["text"]
        assert "target_body_text" not in target
    finally:
        host.close()


@pytest.mark.parametrize("invalid_target", ["foreign", "unaccepted_version"])
def test_inline_parent_report_rejects_foreign_or_unaccepted_target(
    tmp_path, monkeypatch, invalid_target,
):
    host, report, _packets = _case(
        tmp_path, monkeypatch, report_body="Exact saved parent text.",
    )
    try:
        child = next(item for item in host.store.records("mission_run")
                     if item["body"].get("request_id") == "synthetic-inline-child")
        control = host._control(child["id"], "agent-synthesis")
        call = host.store.get(**control["body"]["call_ref"])
        task = host.store.get("board_proposal", control["body"]["task_id"])

        def change(tx):
            if invalid_target == "foreign":
                target = tx.put("report", "unrelated-report", {
                    "mission_id": "unrelated", "title": "Foreign",
                    "body": "PRIVATE_FOREIGN_REPORT", "citations": [],
                    "limitations": [],
                })
            else:
                target = tx.put("report", report["id"], report["body"],
                                expected_version=report["version"])
            current = tx.get("mission_run", child["id"])
            return ref(tx.put("mission_run", child["id"], {
                **current["body"], "target_ref": ref(target),
            }, expected_version=current["version"]))

        host.store.transact("invalid-followup-target", {}, change,
                            mission_id=child["body"]["mission_id"])
        with pytest.raises(ContextError, match="Exact accepted parent follow-up target"):
            host.context.assemble(
                ref(call), ref(task), control_ref=ref(control),
                source_refs=child["body"]["source_refs"],
                allowance=10000, estimate_tokens=len,
            )
    finally:
        host.close()
