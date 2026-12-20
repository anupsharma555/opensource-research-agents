"""Offline MissionService recovery of a saved peer wait beside useful sibling work."""

from __future__ import annotations

import json
import socket
import time

from ora.contracts.models import LiveStartRequest
from tests.mission.test_service import serialized_peer_name, service, tool


def _drive_until(host, run_id: str, predicate) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        host._drive_run(host._run(run_id))
        if errors := getattr(host, "_fixture_transport_errors", []):
            raise errors[0]
        if predicate():
            return
        time.sleep(.005)
    raise AssertionError("Saved peer wait did not reach the expected boundary")


def test_late_peer_answer_wakes_reopened_requester_after_sibling_progress(
    tmp_path, monkeypatch,
) -> None:
    def no_socket(*_args, **_kwargs):
        raise AssertionError("Offline recovery attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", no_socket)
    monkeypatch.setattr(socket.socket, "connect_ex", no_socket)
    turns = {"Sage": 0, "Mxra": 0, "Remy": 0}
    observed = {}
    host = None
    run_id = None
    citation = None

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        role = serialized_peer_name(packet, names=tuple(turns))
        turns[role] += 1
        step = turns[role]
        if role == "Remy":
            assert step == 1
            return tool("publish_result", {
                "title": "Independent data check",
                "text": "The synthetic comparator is recorded with a bounded data limit.",
                "citations": [citation], "limitations": ["Synthetic fixture"],
            }, 101)
        if role == "Mxra":
            assert step == 1
            current = host.store.get("mail_request", observed["request_id"])
            index = json.loads(packet["messages"][-1]["content"])
            assert index["incoming_request"]["question"] == (
                "Check the synthetic comparator limitation independently."
            )
            return tool("publish_result", {
                "title": "Independent methods appraisal",
                "text": "The synthetic comparator has an unresolved limitation.",
                "citations": [citation], "limitations": ["Synthetic fixture"],
                "answer_request_id": current["id"],
            }, 201)
        if step == 1:
            return tool("peer_request", {
                "target_instance_id": "agent-critique",
                "question": "Check the synthetic comparator limitation independently.",
            }, 1)
        if step == 2:
            result = next(json.loads(message["content"])
                          for message in packet["messages"]
                          if message.get("role") == "tool"
                          and message.get("name") == "peer_request")
            assert result["status"] == "request_saved"
            observed["request_id"] = result["request_id"]
            return tool("request_capability", {"tool_id": "wait_for_dependencies"}, 2)
        if step == 3:
            request_record = host.store.get("mail_request", observed["request_id"])
            target = host._control(run_id, "agent-critique")
            assert "wait_for_dependencies" in {
                item["function"]["name"] for item in packet["tools"]
            }
            return tool("wait_for_dependencies", {
                "dependencies": [{
                    "kind": "peer_request", "request_id": request_record["id"],
                    "request_version": request_record["version"],
                    "target_control_id": target["id"],
                    "target_control_version": target["version"],
                }],
                "reason": "Await the independent methods check after useful work.",
            }, 3)
        if step == 4:
            request_record = host.store.get("mail_request", observed["request_id"])
            assert request_record["body"]["status"] == "awaiting_review"
            index = json.loads(packet["messages"][-1]["content"])
            preview = index["peer_answer_previews"][0]
            assert preview["report_delivery"] == "complete_in_input"
            assert preview["report"]["body"] == (
                "The synthetic comparator has an unresolved limitation."
            )
            assert preview["answer_ref"] == request_record["body"]["answer_refs"][0]
            observed["review_input"] = True
            return tool("review_peer_answer", {
                "request_id": request_record["id"],
                "answer_id": preview["answer_ref"]["id"],
                "disposition": "answered",
                "reason": "The complete methods appraisal identifies the comparator limit.",
            }, 4)
        assert step == 5
        request_record = host.store.get("mail_request", observed["request_id"])
        assert request_record["body"]["status"] == "answered"
        assert request_record["body"]["accepted_answer_ref"] is not None
        return tool("publish_result", {
            "title": "Synthetic joint interpretation",
            "text": "Mxra identified the comparator limit; Remy's data check also completed.",
            "citations": [citation], "limitations": ["Synthetic fixture"],
        }, 5)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="saved-peer-wait-with-sibling",
            question="Review one synthetic comparator with independent methods and data checks.",
            evidence_text="Synthetic source: the comparator has a bounded limitation.",
            agent_ids=["agent-synthesis", "agent-critique", "agent-data-management"],
            required_agent_ids=["agent-synthesis", "agent-critique",
                                "agent-data-management"],
        ))
        run_id = run.run_id
        source_ref = host._control(run_id, "agent-synthesis")["body"]["source_refs"][0]
        source = host.store.get(**source_ref)
        passage = host.store.get("source_passage", source["body"]["passage_ids"][0])
        citation = {"source_id": source_ref["id"],
                    "span_id": passage["body"]["span_id"]}
        for alias in ("agent-critique", "agent-data-management"):
            current = host._control(run_id, alias)
            host._update_control(current, phase="retry_at", retry_at=time.time() + 3600,
                                 waiting_reason="Fixture holds this branch")
        _drive_until(host, run_id, lambda: bool(
            host._control(run_id, "agent-synthesis")["body"].get("wait_for")
        ))
        requester = host._control(run_id, "agent-synthesis")
        assert requester["body"]["phase"] == "waiting"
        assert requester["body"]["wait_for"][0]["request_ref"]["id"] == observed[
            "request_id"
        ]
        assert len(host.store.records("mission_wait_decision")) == 1
        host._update_control(host._control(run_id, "agent-data-management"),
                             phase="ready_model", retry_at=None, waiting_reason=None)
        _drive_until(host, run_id, lambda: host._control(
            run_id, "agent-data-management"
        )["body"]["phase"] == "done")
        sibling_report = host._control(run_id, "agent-data-management")["body"]["report_ref"]
        assert sibling_report is not None
        assert host._control(run_id, "agent-synthesis")["body"]["phase"] == "waiting"
        assert turns == {"Sage": 3, "Mxra": 0, "Remy": 1}
        assert host._run(run_id)["body"]["status"] == "active"
    finally:
        host.close()

    host = service(tmp_path, monkeypatch, transport)
    try:
        assert host._control(run_id, "agent-synthesis")["body"]["phase"] == "waiting"
        assert host._control(run_id, "agent-data-management")["body"]["report_ref"] == (
            sibling_report
        )
        host._update_control(host._control(run_id, "agent-critique"),
                             phase="ready_model", retry_at=None, waiting_reason=None)
        _drive_until(host, run_id, lambda: bool(host.store.get(
            "mail_request", observed["request_id"]
        )["body"]["answer_refs"]))
        _drive_until(host, run_id, lambda: host._run(run_id)["body"]["status"] == (
            "completed"
        ))
        request_record = host.store.get("mail_request", observed["request_id"])
        assert request_record["body"]["accepted_answer_ref"] == (
            request_record["body"]["answer_refs"][0]
        )
        assert observed["review_input"] is True
        assert host._control(run_id, "agent-data-management")["body"]["report_ref"] == (
            sibling_report
        )
        assert host.store.get(**sibling_report)["body"]["body"] == (
            "The synthetic comparator is recorded with a bounded data limit."
        )
        assert turns == {"Sage": 5, "Mxra": 1, "Remy": 1}
        assert len(host.store.records("mail_answer")) == 1
        assert len(host.store.records("mission_wait_decision")) == 1
    finally:
        host.close()
