"""Publication guidance reaches the model without imposing a peer exchange."""

from __future__ import annotations

import json

import pytest

from ora.contracts.models import LiveStartRequest
from tests.mission.test_service import answer, drain, serialized_peer_name, service, tool


@pytest.mark.parametrize("publication_mode", ["direct_text", "publish_tool"])
def test_prepared_guidance_explains_shared_outcome_and_keeps_direct_completion(
    tmp_path, monkeypatch, publication_mode,
):
    packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        instructions = packet["messages"][0]["content"]
        assert "publish_result saves your contribution and closes current work" in instructions
        assert "required work governs run closure" in instructions
        assert "Keep your saved role" in instructions
        assert "When the task explicitly requires peer or reciprocal assessment" in instructions
        assert "complementary perspective" in instructions
        assert "assumptions, alternatives and counterevidence" in instructions
        assert "ask a focused question first" in instructions
        assert "exact refs" in instructions
        assert "Review peer replies with review_peer_answer and exact IDs" in instructions
        assert "Titles alone establish no findings" in instructions
        assert "attribute peer input" in instructions
        assert "credit the peer only for claims in its answer or linked report" in instructions
        assert "fact found only in the source as your own source finding" in instructions
        review_tool = next(item["function"] for item in packet["tools"]
                           if item["function"]["name"] == "review_peer_answer")
        assert "mark missing requested content partly_answered even if the source contains it" in (
            review_tool["description"])
        assert "Finish directly when peer work is not required and adds no value" in instructions
        attached = {item["function"]["name"] for item in packet["tools"]}
        assert {"peer_request", "read_context_record", "publish_result"} <= attached
        text = "An independent synthetic contribution with no peer review claimed."
        if publication_mode == "publish_tool":
            return tool("publish_result", {
                "title": "Independent synthetic note", "text": text,
                "citations": [], "limitations": ["Synthetic source-free control"],
            }, len(packets))
        return answer(text, len(packets))

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="publication-guidance-independent-control",
            question="Give two independent preliminary views; no joint review is needed.",
            agent_ids=["agent-synthesis", "agent-critique"],
            required_agent_ids=["agent-synthesis", "agent-critique"],
        ))
        drain(host, run.run_id)
        assert len(packets) == 2
        assert {serialized_peer_name(packet) for packet in packets} == {"Sage", "Mxra"}
        assert host._run(run.run_id)["body"]["status"] == "completed"
        assert all(item["body"]["phase"] == "done" for item in host._controls(run.run_id))
        assert len(host.store.records("report")) == 2
        assert not host.store.records("mail_request")
        assert not host.store.records("mission_scope_disposition")
    finally:
        host.close()


def test_source_free_summary_repairs_record_id_used_as_source_citation(tmp_path, monkeypatch):
    packets = []

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        instructions = packet["messages"][0]["content"]
        assert "Reading a peer report does not inspect its sources" in instructions
        publication = next(item["function"] for item in packet["tools"]
                           if item["function"]["name"] == "publish_result")
        citation_schema = publication["parameters"]["properties"]["citations"]
        assert "Peer-report and note IDs are not source IDs" in citation_schema["description"]
        arguments = {
            "title": "Synthetic memo summary", "text": "The task memo reports 8 complete records.",
            "citations": [], "limitations": ["Task memo only; no original source was inspected."],
        }
        if len(packets) == 1:
            arguments["citations"] = [{"source_id": "report-synthetic-memo", "span_id": "full"}]
        else:
            rejected = json.loads(next(message["content"] for message in reversed(packet["messages"])
                                       if message["role"] == "tool"))
            assert rejected["status"] == "rejected"
            assert rejected["eligible_citations"] == []
            assert "use citations: []" in rejected["next_action"]
            assert rejected["external_action"] == "none"
            assert host.store.records("report") == []
        return tool("publish_result", arguments, len(packets))

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="source-free-citation-repair",
            question="Summarize this synthetic task memo: 8 records are complete. State the evidence limit.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id)
        assert len(packets) == 2
        reports = host.store.records("report")
        assert len(reports) == 1 and reports[0]["body"]["citations"] == []
        assert host._run(run.run_id)["body"]["status"] == "completed"
    finally:
        host.close()
