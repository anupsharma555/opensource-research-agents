"""A copied reader cue gets a safe, schema-shaped correction without a read."""

from __future__ import annotations

import json

from ora.contracts.models import LiveStartRequest
from tests.mission.test_service import answer, drain, service, tool


def test_cue_tool_label_rejects_without_effect_and_offers_exact_retry(
    tmp_path, monkeypatch,
):
    sent = []
    arguments = {
        "tool": "read_context_record",
        "inclusion_id": "context:synthetic-inclusion",
        "kind": "report", "id": "synthetic-report", "version": 1,
        "offset": 0, "limit": 2000,
    }

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        sent.append(packet)
        if len(sent) == 1:
            reader = next(item["function"] for item in packet["tools"]
                          if item["function"]["name"] == "read_context_record")
            assert "omit tool itself" in reader["description"]
            assert "tool" not in reader["parameters"]["properties"]
            return tool("read_context_record", arguments, 1)
        correction = json.loads(next(
            message["content"] for message in reversed(packet["messages"])
            if message.get("role") == "tool"
            and message.get("name") == "read_context_record"
        ))
        assert correction["status"] == "rejected"
        assert correction["external_action"] == "none"
        assert correction["retry_arguments"] == {
            key: value for key, value in arguments.items() if key != "tool"
        }
        assert "tool is the cue's function label" in correction["next_action"]
        return answer("No report content was read in this diagnostic.", 2)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="synthetic-reader-cue-argument-feedback",
            question="Give a bounded status of the supplied task without external retrieval.",
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id, limit=20)
        assert len(sent) == 2
        assert len(host.store.records("context_tool_result")) == 1
        assert host.store.records("source_read_window") == []
    finally:
        host.close()
