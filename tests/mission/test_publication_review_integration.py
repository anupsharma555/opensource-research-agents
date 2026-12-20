"""Prove optional review reaches the next native model request with exact text."""

from __future__ import annotations

import json

from ora.contracts.models import LiveStartRequest
from ora.coordination.board import ref
from ora.mission.draft_review import read_draft_review
from tests.mission.test_service import answer, drain, service, tool


def test_requested_review_delivers_exact_draft_and_passage_then_allows_publication(
    tmp_path, monkeypatch,
):
    packets = []
    draft_text = "Group A was equivalent to Group B at week 16."
    source_text = (
        "Synthetic abstract: Group A improved; the between-group difference "
        "was not statistically significant at week 16."
    )

    def transport(request, *, timeout):
        packet = json.loads(request.data)
        packets.append(packet)
        names = {item["function"]["name"] for item in packet["tools"]}
        if len(packets) == 1:
            assert "prepare_draft_review" not in names
            assert "publication-review" in packet["messages"][0]["content"]
            return tool("request_capability", {"tool_id": "prepare_draft_review"}, 1)
        if len(packets) == 2:
            assert "prepare_draft_review" in names
            control = host._control(run.run_id, "agent-synthesis")
            source_ref = control["body"]["source_refs"][0]
            source = host.store.get(**source_ref)
            passage = host.store.get("source_passage", source["body"]["passage_ids"][0])
            assert passage["body"]["text"] == source_text
            return tool("prepare_draft_review", {
                "title": "Draft comparison", "text": draft_text,
                "citations": [{"source_id": source_ref["id"],
                               "span_id": passage["body"]["span_id"]}],
                "limitations": ["Synthetic abstract only."],
                "expected_version": 0,
            }, 2)
        assert len(packets) == 3
        assert "publish_result" in names
        result = json.loads(next(message["content"] for message in reversed(packet["messages"])
                                 if message["role"] == "tool"
                                 and message.get("name") == "prepare_draft_review"))
        assert result["status"] == "draft_saved_for_model_review"
        assert result["draft"]["text"] == draft_text
        assert result["passages"][0]["text"] == source_text
        assert result["semantic_support_status"] == "model_review_pending"
        assert all(item["control_ref"]["kind"] == "mission_task_control"
                   for item in result["optional_work"])
        return tool("publish_result", {
            "title": "Qualified comparison",
            "text": "The supplied abstract reports no statistically significant between-group difference at week 16.",
            "citations": result["draft"]["citations"],
            "limitations": ["The abstract does not establish equivalence."],
        }, 3)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="optional-draft-review-integration",
            question="Assess the supplied synthetic comparison.",
            evidence_text=source_text,
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id)
        assert len(packets) == 3
        assert len(host.store.records("working_note")) == 1
        reports = host.store.records("report")
        assert len(reports) == 1
        assert reports[0]["body"]["body"] != draft_text

        # A saved tool exchange is reprojected under current permissions, even
        # after the task has finished. Its historical receipt stays private.
        control = host._control(run.run_id, "agent-synthesis")
        source_ref = control["body"]["source_refs"][0]
        use = host.store.resolve(
            "source_use.copy", f"{source_ref['id']}:{source_ref['version']}"
        )
        draft_note = host.store.records("working_note")[0]
        review_response = next(
            item for item in host.store.records("model_response_receipt")
            if item["body"]["status"] == "tool_requested"
            and json.loads(host.store.read_blob(item["body"]["blob"]["sha256"]))[
                "tool_calls"][0]["function"]["name"] == "prepare_draft_review"
        )

        def revoke(tx):
            return ref(tx.put("source_use", use["id"], {
                **use["body"], "allowed_uses": [], "policy_status": "revoked",
            }, expected_version=use["version"]))

        host.store.transact("revoke-review-integration", {}, revoke,
                            mission_id=control["body"]["mission_id"])
        exchange, _ = host.context._tool_exchange(
            ref(review_response), scope={
                "mission_id": control["body"]["mission_id"],
                "actor_id": control["body"]["actor_id"],
                "task_id": control["body"]["task_id"],
            },
        )
        assert draft_text not in json.dumps(exchange)
        assert source_text not in json.dumps(exchange)
        assert exchange[0]["tool_calls"][0]["function"]["arguments"] == "{}"
        assert read_draft_review(
            host.store, draft_ref=ref(draft_note),
            mission_id=control["body"]["mission_id"],
            actor_id=control["body"]["actor_id"],
            task_id=control["body"]["task_id"],
        )["status"] == "draft_unavailable_due_source_use"
    finally:
        host.close()


def test_large_review_packet_pages_exact_draft_then_revocation_withholds_pages(
    tmp_path, monkeypatch,
):
    packets = []
    source_text = "Synthetic source: the comparison was not statistically significant."
    draft_text = "Candidate comparison. " + "Detailed claim. " * 400
    first_page_request = None

    def transport(request, *, timeout):
        nonlocal first_page_request
        packet = json.loads(request.data)
        packets.append(packet)
        if len(packets) == 1:
            return tool("request_capability", {"tool_id": "prepare_draft_review"}, 1)
        if len(packets) == 2:
            control = host._control(run.run_id, "agent-synthesis")
            source_ref = control["body"]["source_refs"][0]
            source = host.store.get(**source_ref)
            passage = host.store.get("source_passage", source["body"]["passage_ids"][0])
            return tool("prepare_draft_review", {
                "title": "Long draft", "text": draft_text,
                "citations": [{"source_id": source_ref["id"],
                               "span_id": passage["body"]["span_id"]}],
                "limitations": ["Synthetic source only."],
            }, 2)
        assert len(packets) == 3
        messages = [item for item in packet["messages"] if item["role"] == "tool"
                    and item.get("name") == "prepare_draft_review"]
        assert len(messages) == 1
        manifest = json.loads(messages[0]["content"])
        assert manifest["status"] == "draft_saved_review_paged"
        assert draft_text not in messages[0]["content"]
        first_page_request = manifest["read_request"]
        assert first_page_request["tool"] == "read_tool_result"
        assert any(
            message["role"] == "assistant"
            and any(call["function"]["name"] == "prepare_draft_review"
                    and call["function"]["arguments"] == "{}"
                    for call in message.get("tool_calls", []))
            for message in packet["messages"]
        )
        return answer("A bounded synthetic result after reviewing the saved draft.", 3)

    host = service(tmp_path, monkeypatch, transport)
    try:
        run = host.start(LiveStartRequest(
            request_id="large-optional-draft-review",
            question="Review a longer synthetic report.", evidence_text=source_text,
            agent_ids=["agent-synthesis"],
        ))
        drain(host, run.run_id)
        assert len(packets) == 3
        control = host._control(run.run_id, "agent-synthesis")
        scope = {"mission_id": control["body"]["mission_id"],
                 "actor_id": control["body"]["actor_id"],
                 "task_id": control["body"]["task_id"]}
        request = {key: value for key, value in first_page_request.items()
                   if key != "tool"}
        parts = []
        while True:
            page = host.context.read_tool_result(**scope, **request)
            parts.append(page["text"])
            if page["next_request"] is None:
                break
            request = {key: value for key, value in page["next_request"].items()
                       if key != "tool"}
        recovered = json.loads("".join(parts))
        assert recovered["draft"]["text"] == draft_text
        assert recovered["passages"][0]["text"] == source_text

        source_ref = control["body"]["source_refs"][0]
        use = host.store.resolve(
            "source_use.copy", f"{source_ref['id']}:{source_ref['version']}"
        )

        def revoke(tx):
            return ref(tx.put("source_use", use["id"], {
                **use["body"], "allowed_uses": [], "policy_status": "revoked",
            }, expected_version=use["version"]))

        host.store.transact("revoke-large-review", {}, revoke,
                            mission_id=scope["mission_id"])
        page_after = host.context.read_tool_result(**scope, **{
            key: value for key, value in first_page_request.items() if key != "tool"
        })
        assert draft_text not in json.dumps(page_after)
        assert source_text not in json.dumps(page_after)
        review_response = next(
            item for item in host.store.records("model_response_receipt")
            if item["body"]["status"] == "tool_requested"
            and json.loads(host.store.read_blob(item["body"]["blob"]["sha256"]))[
                "tool_calls"][0]["function"]["name"] == "prepare_draft_review"
        )
        exchange, _ = host.context._tool_exchange(ref(review_response), scope=scope)
        assert exchange[0]["tool_calls"][0]["function"]["arguments"] == "{}"
        assert draft_text not in json.dumps(exchange)
    finally:
        host.close()
