"""A saved source read and policy change do not strand another mission branch."""

import json
import time

from ora.contracts.models import LiveStartRequest
from tests.mission.test_service import (
    answer,
    revoke_source,
    serialized_peer_name,
    service,
    tool,
)


def test_restart_rechecks_source_use_after_saved_cursor_and_sibling_publishes(
    tmp_path,
    monkeypatch,
):
    turns = {"Sage": 0, "Mxra": 0}
    source_ref = None
    sent_after_restart = []

    def transport(request, *, timeout):
        body = json.loads(request.data)
        role = serialized_peer_name(body)
        turns[role] += 1
        if role == "Mxra":
            assert turns[role] == 1
            return tool(
                "publish_result",
                {
                    "title": "Independent synthetic methods note",
                    "text": "The independent branch retains a bounded synthetic observation.",
                    "citations": [],
                    "limitations": ["Synthetic input only"],
                },
                80,
            )
        if turns[role] == 1:
            return tool(
                "read_source_window",
                {
                    "source_id": source_ref["id"],
                    "source_version": source_ref["version"],
                    "block_offset": 0,
                    "char_offset": 0,
                    "char_limit": 1200,
                    "selection_mode": "replace",
                },
                1,
            )
        sent_after_restart.append(body)
        return answer("The earlier source is unavailable under the current use policy.", 2)

    original = service(tmp_path, monkeypatch, transport)
    try:
        run = original.start(
            LiveStartRequest(
                request_id="synthetic-source-restart-sibling",
                question="Read the synthetic methods and retain an independent note.",
                evidence_text="Synthetic source passage. " * 180,
                agent_ids=["agent-synthesis", "agent-critique"],
                required_agent_ids=["agent-synthesis", "agent-critique"],
            )
        )
        source_ref = original._control(run.run_id, "agent-synthesis")["body"]["source_refs"][0]
        original._update_control(
            original._control(run.run_id, "agent-critique"),
            phase="retry_at",
            retry_at=time.time() + 3600,
            waiting_reason="Synthetic hold until restart",
        )
        for _ in range(300):
            original._drive_run(original._run(run.run_id))
            sage = original._control(run.run_id, "agent-synthesis")
            if sage["body"]["phase"] == "ready_model" and sage["body"]["tool_turn_refs"]:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("The first source page was not accepted")
        assert turns == {"Sage": 1, "Mxra": 0}
        prior_response = sage["body"]["tool_turn_refs"][-1]
        result = original.store.get("context_tool_result", f"tool-result:{prior_response['id']}")
        saved = json.loads(original.store.read_blob(result["body"]["blob"]["sha256"]))
        page = json.loads(saved["content"])
        assert page["next_cursor"] == {"block_offset": 0, "char_offset": 1200}
        assert page["next_request"]["source_id"] == source_ref["id"]
        mission_id = original._run(run.run_id)["body"]["mission_id"]
    finally:
        original.close()

    resumed = service(tmp_path, monkeypatch, transport)
    try:
        assert (
            resumed._control(run.run_id, "agent-synthesis")["body"]["tool_turn_refs"][-1]
            == prior_response
        )
        revoke_source(resumed, source_ref, mission_id)
        resumed._update_control(
            resumed._control(run.run_id, "agent-critique"),
            phase="ready_model",
            waiting_reason=None,
            retry_at=None,
        )
        for _ in range(400):
            resumed._drive_run(resumed._run(run.run_id))
            mxra = resumed._control(run.run_id, "agent-critique")
            if mxra["body"].get("report_ref") and sent_after_restart:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("Sibling contribution or resumed request was not accepted")
        assert turns == {"Sage": 2, "Mxra": 1}
        assert mxra["body"]["report_ref"] is not None
        assert resumed.store.get(**mxra["body"]["report_ref"])["body"]["body"] == (
            "The independent branch retains a bounded synthetic observation."
        )
        assert any(
            mxra["body"]["report_ref"] in item["body"]["result_refs"]
            for item in resumed.store.records("board_outcome")
        )
        assert "Synthetic source passage." not in json.dumps(sent_after_restart[0])
        assert any(
            item["body"]["model_input_status"] == "restricted"
            for item in resumed.store.records("mission_source_exclusion")
        )
    finally:
        resumed.close()
