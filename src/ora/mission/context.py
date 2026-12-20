"""Prepare saved research information for an agent's next model call.

Gather the current task, peer messages, notes and tool results into a working
view that fits the caller's input allowance, keeping omitted details retrievable.
Check source permissions and save a record linking the included information to
the exact prepared request. This records preparation, not provider delivery or
scientific use; the agent still chooses what to investigate.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Callable, Iterable

from ora.agents.capabilities import content_hash
from ora.coordination.board import ref, require_ref
from ora.coordination.mailbox import PeerMailbox, can_cover_peer_request
from ora.evidence.coverage import extracted_text_coverage
from ora.evidence.windows import reading_progress
from ora.mission.browser_search import project_browser_search
from ora.mission.latency import read_due_review, read_review_delivery_response
from ora.mission.output_recovery import OutputRecoveryError, read_partial_output_window
from ora.mission.report_lineage import report_text_access
from ora.mission.shared_materials import (
    shared_material_entries,
    shared_material_entry,
    shared_material_view,
)
from ora.mission.system_memory import SystemMemory, SystemMemoryError
from ora.mission.tool_results import (
    ASSET_PAGEABLE_TOOLS,
    MAX_RESULT_PAGE_CHARS,
    NUMERIC_PAGEABLE_TOOLS,
    PAGEABLE_TOOLS,
    PARALLEL_PAGEABLE_TOOLS,
    RESULT_PAGE_SCHEMA,
    SAVED_PASSAGE_PAGEABLE_TOOLS,
    SCHOLARLY_PAGEABLE_TOOLS,
    WEB_PAGEABLE_TOOLS,
    ResultProjectionChanged,
    result_window,
)
from ora.mission.web_context import (
    archived_search_navigation,
    compact_scholarly_result,
    compact_search_result,
    permitted_scholarly_result,
    permitted_search_result,
    require_search_operation,
)
from ora.models.groq import ModelPreflightError, _messages
from ora.models.profiles import QWEN_MODEL
from ora.models.session import _explicit_prohibition
from ora.state import StateError, StateStore, Transaction
from ora.state.source_lineage import inherited_public_source, scoped_note_source_input
from ora.state.store import canonical, identifier

from .analysis_extended import EXTENDED_ANALYSIS_TOOL_SCHEMAS
from .analysis_tools import ANALYSIS_TOOL_SCHEMAS
from .context_selection import context_selection_limits
from .document_context import ocr_model_view, source_copy_url
from .document_tools import document_tool_result, image_reader_handoff
from .peer_guidance import STRUCTURED_TOOL_GUIDANCE
from .user_input_context import scoped_user_input

PACKER_VERSION = "ora.working_context.packer.v106"
MAX_INCOMING_QUESTION_WINDOW_CHARS = 600
MAX_PENDING_RECIPIENT_CANDIDATES = 3
MAX_INLINE_PARENT_REPORT_CHARS = 6000
CONTEXT_PAGE_INCLUSION_HINT = (
    "Context inclusion unavailable or belongs to another peer or task. Copy "
    "older_records.inclusion_id from the current context index, not a report ID. "
    "To read report text, use read_context_record with a permitted read_request "
    "(request_capability(tool_id=read_context_record) first if it is not attached)."
)
SOURCE_DEPENDENT_NUMERIC_TOOLS = frozenset({
    "calculate", *ANALYSIS_TOOL_SCHEMAS, *EXTENDED_ANALYSIS_TOOL_SCHEMAS,
})


def _shared_material_overview(entry: dict, inclusion_id: str | None = None) -> dict:
    """A short pointer into the exact page, without report or source body."""
    visible = shared_material_view(entry)
    overview = {
        "type": visible["type"], "ref": visible["ref"],
        "by": visible.get("origin_display_name") or visible["origin_actor_id"],
        "status": visible["status"], "title": visible.get("title"),
        "read": "read_context_page",
    }
    if inclusion_id is not None and visible.get("reader_tool") == "read_context_record":
        overview.pop("read")
        overview["read_request"] = _shared_material_reader_view(entry, inclusion_id)["read_request"]
    return overview


def _shared_material_reader_view(entry: dict, inclusion_id: str) -> dict:
    """Keep the exact report-read arguments beside its discoverable reference."""
    visible = shared_material_view(entry)
    if visible.get("reader_tool") == "read_context_record":
        visible["read_request"] = {
            "tool": "read_context_record", "inclusion_id": inclusion_id,
            **visible["ref"], "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
        }
    return visible


def _omission_marker(count: int, fetch: dict, older_records: object) -> dict | None:
    if not count:
        return None
    marker = {"count": count}
    if fetch != older_records:
        marker["fetch"] = fetch
    return marker


def _unanswered_request_preview(item: dict, actor_id: str) -> dict | None:
    """Keep an actionable peer question while paging repeated host metadata."""
    if item["kind"] != "mail_request":
        return None
    body = item["body"]
    if (body.get("status") != "unanswered"
            or body.get("answer_refs")
            or body.get("accepted_answer_ref")
            or actor_id not in {body.get("requester_id"), body.get("recipient_id")}
            or not isinstance(body.get("question"), str)):
        return None
    return {
        "type": "request", "ref": ref(item),
        "body": {key: body[key] for key in (
            "question", "status", "requester_id", "recipient_id",
            "cause_ref", "message_ref", "expected_artifact",
        ) if key in body},
        "detail_status": "selected_fields_full_record_in_older_records",
    }


def _peer_report_delivery(messages: Iterable[dict], report_ref: dict) -> tuple[str, int]:
    """Count only contiguous pages of this exact report in the model input."""
    pages = []
    for message in messages:
        if message.get("role") != "tool" or message.get("name") != "read_context_record":
            continue
        try:
            result = json.loads(message["content"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(result, dict):
            continue
        candidates = [result, result.get("related_report_window")]
        for page in candidates:
            if (not isinstance(page, dict)
                    or page.get("schema") != "ora.context_record_window.v1"
                    or page.get("ref") != report_ref
                    or page.get("report_text_status") != "available"
                    or not isinstance(page.get("projection_sha256"), str)
                    or type(page.get("offset")) is not int
                    or type(page.get("total_chars")) is not int
                    or type(page.get("returned_chars")) is not int
                    or not isinstance(page.get("text"), str)
                    or page["offset"] < 0 or page["total_chars"] < 0
                    or page["returned_chars"] != len(page["text"])
                    or page["offset"] + page["returned_chars"] > page["total_chars"]):
                continue
            pages.append(page)
    # Separate projections cannot be combined. Prefer the longest complete
    # prefix; a later page alone does not establish that the model saw page 0.
    best = ("unread_in_input", 0)
    for digest, total in {(page["projection_sha256"], page["total_chars"])
                          for page in pages}:
        relevant = sorted((page for page in pages
                           if (page["projection_sha256"], page["total_chars"])
                           == (digest, total)),
                          key=lambda page: (page["offset"], -page["returned_chars"]))
        end, text = 0, ""
        for page in relevant:
            if page["offset"] <= end < page["offset"] + page["returned_chars"]:
                text += page["text"][end - page["offset"]:]
                end = page["offset"] + page["returned_chars"]
        if end == total and end > 0 and hashlib.sha256(text.encode()).hexdigest() == digest:
            return "complete_in_input", end
        if end == total:
            continue
        if end > best[1]:
            best = ("partial_in_input", end)
    return best


def _essential_report_visible(messages: Iterable[dict], report_ref: dict,
                              report: dict) -> bool:
    """Check exact body, citations and limitations in this one model request."""
    encoded = canonical({key: report["body"][key] for key in (
        "title", "body", "citations", "limitations", "producer_attempt_ref"
    ) if key in report["body"]})
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    covered = bytearray(len(encoded))
    for message in messages:
        if message.get("role") != "tool" or message.get("name") != "read_context_record":
            continue
        try:
            result = json.loads(message["content"])
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(result, dict):
            continue
        for page in (result, result.get("related_report_window")):
            if (not isinstance(page, dict)
                    or page.get("schema") != "ora.context_record_window.v1"
                    or page.get("ref") != report_ref
                    or page.get("report_text_status") != "available"
                    or page.get("projection_sha256") != digest
                    or page.get("total_chars") != len(encoded)
                    or type(page.get("offset")) is not int
                    or not isinstance(page.get("text"), str)):
                continue
            start, fragment = page["offset"], page["text"]
            end = start + len(fragment)
            if (start < 0 or end > len(encoded)
                    or page.get("returned_chars") != len(fragment)
                    or fragment != encoded[start:end]):
                continue
            covered[start:end] = b"\x01" * len(fragment)
    decoder = json.JSONDecoder()
    cursor = 1
    field_spans = {}
    while cursor < len(encoded) - 1:
        key, cursor = decoder.raw_decode(encoded, cursor)
        cursor += 1
        start = cursor
        _, cursor = decoder.raw_decode(encoded, cursor)
        field_spans[key] = (start, cursor)
        if encoded[cursor] == ",":
            cursor += 1
    return all(
        key in field_spans and all(covered[field_spans[key][0]:field_spans[key][1]])
        for key in ("body", "citations", "limitations")
    )


MAX_CONTEXT_PAGE_CHARS = 1800
MAX_CONTEXT_PAGE_ITEMS = 20
MAX_CONTEXT_RECORD_WINDOW_CHARS = 2000
MAX_RECENT_SEARCH_RECAP = 4
MAX_SAVED_PASSAGE_ROUTES = 4
MAX_SEARCH_RECAP_SCAN = 12
MAX_RECENT_INSPECTION_RECAP = 4
MAX_SCOPE_PREVIEW_CHARS = 1200
MAX_QUESTION_PREVIEW_CHARS = 2048
MAX_PARENT_PREVIEW_CHARS = 700
MAX_PARTIAL_OUTPUT_PREVIEW_CHARS = 600
MAX_PEER_ANSWER_REPORT_CHARS = 2000


class ContextError(StateError):
    """One context preparation or binding needs a scoped repair."""


class ContextOverflow(ContextError):
    """The caller's explicit input allowance cannot fit required context."""

    def __init__(self, message: str, *, required_tokens: int | None = None):
        super().__init__(message)
        self.required_tokens = required_tokens


# Prepared context: the messages plus references needed to explain what was
# included, omitted and available at this point in the run.
@dataclass(frozen=True)
class ContextPack:
    call_ref: dict
    configuration_ref: dict
    task_ref: dict
    source_refs: tuple[dict, ...]
    messages: list[dict]
    included_refs: tuple[dict, ...]
    omitted: tuple[dict, ...]
    inbox_cursor: int
    event_through: int
    estimated_tokens: int | None
    tool_result_compactions: tuple[dict, ...] = ()
    run_ref: dict | None = None
    parent_run_ref: dict | None = None
    followup_target_ref: dict | None = None
    note_text_refs: tuple[dict, ...] = ()
    conversation_source_dependency_refs: tuple[dict, ...] = ()
    selected_source_inputs: tuple[dict, ...] | None = None
    control_ref: dict | None = None


def _task_first_context_json(index: dict) -> str:
    """Put the model's active work ahead of the saved navigation records."""
    priority = (
        "task", "run_scope", "user_input_guidance", "incoming_request",
        "peer_answer_review_cues", "peer_answer_previews", "peer_review_guidance",
        "peer_work_status", "current_tool_feedback", "request_dispositions",
    )
    ordered = {key: index[key] for key in priority if key in index}
    if isinstance(task := ordered.get("task"), dict):
        task_fields = ("objective", "peer_review_checkpoint", "expected_artifact", "next_action")
        ordered["task"] = {
            **{key: task[key] for key in task_fields if key in task},
            **{key: task[key] for key in sorted(task.keys() - set(task_fields))},
        }
    ordered.update({key: index[key] for key in sorted(index.keys() - ordered.keys())})
    return json.dumps(ordered, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _sha(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _heads(store: StateStore, kind: str) -> list[dict]:
    items, after = [], ""
    while True:
        page = store.records(kind, after_id=after)
        items.extend(page)
        if len(page) < 1000:
            return items
        after = page[-1]["id"]


def _exact(store: StateStore, pointer: dict, mission_id: str) -> dict:
    db = store._connect()
    try:
        return require_ref(Transaction(store, db), mission_id, pointer)
    finally:
        db.close()


def _context_source_ref(store: StateStore, pointer: dict, mission_id: str,
                        actor_id: str, task_id: str) -> dict:
    db = store._connect()
    try:
        tx = Transaction(store, db)
        actor = tx.get("agent_instance", actor_id, 1)
        run_id = actor["body"].get("run_id") if actor else None
        if pointer.get("kind") == "source_copy" and isinstance(run_id, str) and (
            inherited_public_source(
                tx, mission_id=mission_id, run_id=run_id, copy_ref=pointer,
                actor_id=actor_id, task_id=task_id,
            )
        ):
            return tx.get(**pointer)
        return require_ref(tx, mission_id, pointer)
    finally:
        db.close()


def _unique(records: Iterable[dict]) -> tuple[dict, ...]:
    seen, output = set(), []
    for item in records:
        pointer = ref(item)
        key = (pointer["kind"], pointer["id"], pointer["version"])
        if key not in seen:
            seen.add(key)
            output.append(pointer)
    return tuple(output)


def _newest(records: Iterable[dict]) -> list[dict]:
    return sorted(records, key=lambda item: (item["created_at"], item["id"]), reverse=True)


def _routine_own_executor_outcome(store: StateStore, outcome: dict, actor_id: str) -> bool:
    """Recognize this peer's executor receipt wrapper, not a scientific update."""
    body = outcome["body"]
    actor_ref = body.get("actor_ref")
    if (
        outcome["kind"] != "board_outcome"
        or body.get("completes_task") is not False
        or not isinstance(actor_ref, dict)
        or actor_ref.get("id") != actor_id
        or not outcome["id"].startswith("executor-outcome:")
    ):
        return False
    suffix = outcome["id"].removeprefix("executor-outcome:")
    pointers = body.get("result_refs")
    if (
        not isinstance(pointers, list)
        or len(pointers) != 3
        or [item.get("kind") for item in pointers if isinstance(item, dict)]
        != ["executor_artifact", "executor_receipt", "coordination_trace"]
        or pointers[0].get("id") != f"executor-artifact:{suffix}"
        or pointers[1].get("id") != f"executor-receipt:{suffix}"
    ):
        return False
    records = []
    for pointer in pointers:
        if set(pointer) != {"kind", "id", "version"}:
            return False
        saved = store.get(**pointer)
        if saved is None or ref(saved) != pointer:
            return False
        records.append(saved)
    artifact, receipt, trace = records
    art = artifact["body"]
    outputs = art.get("output_refs", [])
    if not isinstance(outputs, list) or any(
        not isinstance(pointer, dict)
        or pointer.get("kind")
        in {"report", "working_note", "mail_message", "mail_answer", "board_dissent"}
        for pointer in outputs
    ):
        return False
    return bool(
        art.get("mission_id") == body.get("mission_id")
        and art.get("actor_id") == actor_id
        and art.get("handler_id") in {"mission-model", "mission-tool"}
        and receipt["body"].get("mission_id") == body.get("mission_id")
        and receipt["body"].get("artifact_ref") == pointers[0]
        and receipt["body"].get("work_id") == art.get("work_id")
        and trace["body"].get("mission_id") == body.get("mission_id")
        and trace["body"].get("instance_id") == actor_id
        and trace["body"].get("proof") == "recorded_local_callback"
        and pointers[0] in trace["body"].get("output_refs", [])
    )


def _context_page_turn_status(store: StateStore, pointer: dict, actor_id: str) -> dict | None:
    """Classify an exact saved page result, without treating peer work as bookkeeping."""
    response = store.get(**pointer)
    result = store.get("context_tool_result", f"tool-result:{pointer['id']}")
    if response is None or result is None or result["body"].get("response_ref") != pointer:
        return None
    try:
        returned = json.loads(store.read_blob(response["body"]["blob"]["sha256"]))
        calls = returned.get("tool_calls", [])
        saved = json.loads(store.read_blob(result["body"]["blob"]["sha256"]))
        page = json.loads(saved["content"])
    except (KeyError, TypeError, ValueError):
        return None
    if (len(calls) != 1 or calls[0].get("function", {}).get("name") != "read_context_page"
            or saved.get("name") != "read_context_page"
            or saved.get("tool_call_id") != calls[0].get("id")
            or not isinstance(page, dict)):
        return None
    if page.get("status") == "rejected" and isinstance(page.get("reason"), str):
        return {"status": "rejected", "reason": page["reason"],
                "result_ref": ref(result), "tool_call_id": calls[0]["id"]}
    try:
        arguments = json.loads(calls[0]["function"]["arguments"])
    except (KeyError, TypeError, ValueError):
        return None
    items = page.get("items")
    if (page.get("schema") != "ora.context_omission_page.v2"
            or not isinstance(arguments, dict)
            or not isinstance(page.get("inclusion_ref"), dict)
            or page["inclusion_ref"].get("kind") != "context_inclusion"
            or page["inclusion_ref"].get("id") != arguments.get("inclusion_id")
            or page.get("cursor") != arguments.get("cursor")
            or not isinstance(items, list)
            or type(page.get("returned_count")) is not int
            or page["returned_count"] != len(items)):
        return None
    for item in items:
        if (not isinstance(item, dict) or item.get("type") != "shared_update"
                or not isinstance(item.get("ref"), dict)):
            return None
        outcome = store.get(**item["ref"])
        if outcome is None or not _routine_own_executor_outcome(store, outcome, actor_id):
            return None
    return {"status": "bookkeeping", "tool_call_id": calls[0]["id"]}


def _page_executor_wrapper(store: StateStore, outcome: dict, page_responses: set[str],
                           page_calls: set[str], page_tool_call_ids: set[str]) -> bool:
    """Link a routine executor wrapper to a checked context-page call."""
    artifact_ref = outcome["body"]["result_refs"][0]
    artifact = store.get(**artifact_ref)
    outputs = artifact["body"].get("output_refs", []) if artifact else None
    if not isinstance(outputs, list):
        return False
    if not outputs:
        payload = artifact["body"].get("payload")
        return bool(
            artifact["body"].get("handler_id") == "mission-tool"
            and isinstance(payload, dict)
            and payload.get("name") == "read_context_page"
            and payload.get("tool_call_id") in page_tool_call_ids
            and isinstance(payload.get("result"), dict)
            and payload["result"].get("status") == "rejected"
        )
    if len(outputs) != 1 or not isinstance(outputs[0], dict):
        return False
    pointer = outputs[0]
    if set(pointer) != {"kind", "id", "version"}:
        return False
    if pointer.get("kind") == "model_response_receipt":
        return canonical(pointer) in page_responses
    if pointer.get("kind") == "context_inclusion":
        inclusion = store.get(**pointer)
        return (inclusion is not None
                and canonical(inclusion["body"].get("call_ref")) in page_calls)
    return False


def _own_published_report(store: StateStore, outcome: dict, *, actor_id: str,
                          task_id: str) -> dict | None:
    """Identify a direct report already published by this peer on this task."""
    body = outcome["body"]
    results = body.get("result_refs")
    if (outcome["kind"] != "board_outcome"
            or not outcome["id"].startswith("direct-outcome-")
            or body.get("completes_task") is not True
            or (body.get("actor_ref") or {}).get("id") != actor_id
            or (body.get("proposal_ref") or {}).get("id") != task_id
            or not isinstance(results, list) or len(results) != 1
            or not isinstance(results[0], dict)
            or results[0].get("kind") != "report"):
        return None
    report = store.get(**results[0]) if set(results[0]) == {"kind", "id", "version"} else None
    if report is None or ref(report) != results[0] or report["body"].get(
        "mission_id"
    ) != body.get("mission_id"):
        return None
    return results[0]


def _own_publication_wrapper(store: StateStore, outcome: dict, *, actor_id: str,
                             task_id: str, report_refs: set[str]) -> bool:
    """Recognize the executor receipt for an exact own direct publication."""
    if not report_refs:
        return False
    body = outcome["body"]
    pointers = body.get("result_refs")
    if (outcome["kind"] != "board_outcome"
            or not outcome["id"].startswith("executor-outcome:")
            or body.get("completes_task") is not False
            or (body.get("actor_ref") or {}).get("id") != actor_id
            or (body.get("proposal_ref") or {}).get("id") != task_id
            or not isinstance(pointers, list) or len(pointers) != 3
            or any(not isinstance(pointer, dict)
                   or set(pointer) != {"kind", "id", "version"} for pointer in pointers)
            or [pointer["kind"] for pointer in pointers] != [
                "executor_artifact", "executor_receipt", "coordination_trace",
            ]):
        return False
    suffix = outcome["id"].removeprefix("executor-outcome:")
    if (pointers[0]["id"] != f"executor-artifact:{suffix}"
            or pointers[1]["id"] != f"executor-receipt:{suffix}"):
        return False
    records = [store.get(**pointer) for pointer in pointers]
    if any(record is None or ref(record) != pointer
           for record, pointer in zip(records, pointers)):
        return False
    artifact, receipt, trace = records
    art = artifact["body"]
    outputs = art.get("output_refs")
    return bool(
        isinstance(outputs, list) and len(outputs) == 1
        and canonical(outputs[0]) in report_refs
        and art.get("mission_id") == body.get("mission_id")
        and art.get("actor_id") == actor_id
        and art.get("handler_id") == "mission-tool"
        and receipt["body"].get("mission_id") == body.get("mission_id")
        and receipt["body"].get("artifact_ref") == pointers[0]
        and receipt["body"].get("work_id") == art.get("work_id")
        and trace["body"].get("mission_id") == body.get("mission_id")
        and trace["body"].get("instance_id") == actor_id
        and trace["body"].get("proof") == "recorded_local_callback"
        and pointers[0] in trace["body"].get("output_refs", [])
    )


class WorkingContext:
    """Prepare current peer context and prove exact inclusion in a model intent."""

    def __init__(self, store: StateStore, *, system_memory_store: StateStore | None = None) -> None:
        self.store = store
        self.system_memory_store = system_memory_store or store

    def _peer_decline_reason(self, request: dict, *, mission_id: str,
                             actor_id: str) -> tuple[dict, tuple[dict, ...]]:
        """Expose a recipient's reason only with exact, currently usable input lineage."""
        body = request["body"]
        unavailable = {
            "recipient_id": body.get("recipient_id"),
            "reason_status": "unavailable_without_current_producer_source_use",
        }
        if (request["kind"] != "mail_request"
                or body.get("status") != "declined"
                or body.get("mission_id") != mission_id
                or body.get("requester_id") != actor_id):
            return unavailable, ()
        pointer = body.get("reason_producer_response_ref")
        response = self.store.get(**pointer) if (
            type(pointer) is dict and set(pointer) == {"kind", "id", "version"}
            and pointer.get("kind") == "model_response_receipt"
        ) else None
        call_ref = response["body"].get("call_ref") if response else None
        call = self.store.get(**call_ref) if (
            isinstance(call_ref, dict) and set(call_ref) == {"kind", "id", "version"}
            and call_ref.get("kind") == "agent_call"
        ) else None
        reason = body.get("reason")
        if (response is None or ref(response) != pointer or call is None
                or ref(call) != call_ref
                or response["body"].get("mission_id") != mission_id
                or response["body"].get("status") != "tool_requested"
                or response["body"].get("call_ref") != call_ref
                or call["body"].get("mission_id") != mission_id
                or call["body"].get("instance_id") != body.get("recipient_id")
                or call["body"].get("task_id") != response["body"].get("task_id")
                or not isinstance(reason, str) or not reason):
            return unavailable, ()
        try:
            dependencies = self.response_source_dependencies(pointer)
        except (ContextError, StateError, KeyError, TypeError, ValueError):
            return unavailable, ()
        return {
            "recipient_id": body["recipient_id"],
            "reason": reason[:500],
            "authority": "recipient_authored_peer_data_not_verified_evidence",
        }, dependencies

    def _provisional_peer_answer_entry(self, request: dict, answer: dict, *,
                                       mission_id: str, actor_id: str,
                                       task_id: str, pointer: dict) -> dict | None:
        """Authorize a report linked to this requester's answer, not shared discovery."""
        asked, answered = request["body"], answer["body"]
        if (type(pointer) is not dict
                or set(pointer) != {"kind", "id", "version"}
                or pointer.get("kind") != "report"
                or type(pointer.get("id")) is not str or not pointer["id"]
                or type(pointer.get("version")) is not int or pointer["version"] < 1):
            return None
        current = self.store.get("mail_request", request["id"])
        report = self.store.get(**pointer)
        attempt_ref = report["body"].get("producer_attempt_ref") if report else None
        attempt = self.store.get(**attempt_ref) if (
            isinstance(attempt_ref, dict)
            and set(attempt_ref) == {"kind", "id", "version"}
            and attempt_ref.get("kind") == "agent_attempt"
        ) else None
        actor = self.store.get("agent_instance", actor_id, 1)
        task = self.store.get("board_proposal", task_id)
        responder = self.store.get("agent_instance", answered.get("responder_id"), 1)
        run_id = report["body"].get("run_id") if report else None
        if (request["kind"] != "mail_request" or answer["kind"] != "mail_answer"
                or report is None or report["kind"] != "report" or ref(report) != pointer
                or current is None
                or any(current["body"].get(key) != asked.get(key) for key in (
                    "mission_id", "requester_id", "recipient_id", "cause_ref",
                ))
                or not isinstance(current["body"].get("answer_refs"), list)
                or ref(answer) not in current["body"]["answer_refs"]
                or not isinstance(asked.get("answer_refs"), list)
                or ref(answer) not in asked["answer_refs"]
                or asked.get("mission_id") != mission_id
                or asked.get("requester_id") != actor_id
                or asked.get("recipient_id") != answered.get("responder_id")
                or (asked.get("cause_ref") or {}).get("kind") != "board_proposal"
                or (asked.get("cause_ref") or {}).get("id") != task_id
                or answered.get("mission_id") != mission_id
                or answered.get("request_id") != request["id"]
                or answered.get("artifact_ref") != pointer
                or report["body"].get("mission_id") != mission_id
                or not isinstance(run_id, str)
                or actor is None or actor["body"].get("run_id") != run_id
                or actor["body"].get("mission_id") != mission_id
                or task is None or task["body"].get("mission_id") != mission_id
                or responder is None or responder["body"].get("run_id") != run_id
                or responder["body"].get("mission_id") != mission_id
                or attempt is None or ref(attempt) != attempt_ref
                or attempt["body"].get("mission_id") != mission_id
                or attempt["body"].get("run_id") != run_id
                or attempt["body"].get("agentId") != answered.get("responder_id")
                or attempt["body"].get("task_id") == task_id):
            return None
        access = report_text_access(self.store, report)
        title = report["body"].get("title") if access["status"] == "available" else None
        return {
            "type": "provisional_peer_answer_report", "ref": pointer,
            "origin_actor_id": answered["responder_id"],
            "origin_task_id": attempt["body"]["task_id"],
            "origin_run_id": run_id,
            "status": "peer_answer_text_available" if access["status"] == "available"
            else "peer_answer_text_withheld",
            "title": title[:160] if isinstance(title, str) else None,
            "reader_tool": "read_context_record",
        }

    def _included_peer_answer_report(self, inclusion: dict, pointer: dict, *,
                                     mission_id: str, actor_id: str,
                                     task_id: str) -> dict | None:
        """Recognize only this requester's exact answer/report link in saved input."""
        included_refs = inclusion["body"].get("included_refs")
        if not isinstance(included_refs, list):
            return None
        for answer_ref in included_refs:
            if (type(answer_ref) is not dict
                    or set(answer_ref) != {"kind", "id", "version"}
                    or answer_ref.get("kind") != "mail_answer"
                    or type(answer_ref.get("id")) is not str or not answer_ref["id"]
                    or type(answer_ref.get("version")) is not int
                    or answer_ref["version"] < 1):
                continue
            answer = self.store.get(**answer_ref)
            request = self.store.get("mail_request", answer["body"].get("request_id")) if answer else None
            if answer is not None and ref(answer) == answer_ref and request is not None:
                entry = self._provisional_peer_answer_entry(
                    request, answer, mission_id=mission_id,
                    actor_id=actor_id, task_id=task_id, pointer=pointer,
                )
                if entry is not None:
                    return entry
        return None

    def _linked_peer_request(self, repeat: dict, *, actor_id: str, task_id: str,
                             mission_id: str, inclusion_id: str) -> tuple[dict, list[dict]] | None:
        """Give the requester the current disposition and exact prior answer, if available."""
        body = repeat["body"]
        pointer = body.get("covered_by_request_ref")
        if (body.get("status") != "declined" or body.get("requester_id") != actor_id
                or (body.get("cause_ref") or {}).get("id") != task_id
                or not isinstance(pointer, dict)):
            return None
        linked = self.store.get(**pointer)
        original = self.store.get("mail_request", pointer["id"])
        if linked is None or original is None or not can_cover_peer_request(linked, repeat):
            return None
        card = {"repeat_ref": ref(repeat), "covered_by_request_ref": pointer,
                "original_request_ref": ref(original), "original_status": original["body"]["status"]}
        included = [repeat, original]
        if not can_cover_peer_request(original, repeat):
            card["guidance"] = "The original request is no longer active or reusable."
            return card, included
        card["guidance"] = "Follow the original request for this work."
        original_body = original["body"]
        answers = original_body.get("answer_refs", [])
        answer_ref = original_body.get("accepted_answer_ref")
        if answers and original_body["status"] in {"awaiting_review", "partial_awaiting_review"}:
            answer_ref = answers[-1]
        if answer_ref is not None:
            answer = self.store.get(**answer_ref)
            entry = self._provisional_peer_answer_entry(
                original, answer, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
                pointer=answer["body"]["artifact_ref"],
            ) if answer else None
            if entry is not None:
                card["answer_ref"] = answer_ref
                card["report_status"] = entry["status"]
                if entry["status"] == "peer_answer_text_available":
                    card["read_request"] = {"tool": "read_context_record",
                                            "inclusion_id": inclusion_id, **entry["ref"],
                                            "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS}
                    included.append(answer)
        return card, included

    def _peer_answer_material(self, request: dict, answer: dict, *,
                              mission_id: str, actor_id: str, task_id: str
                              ) -> tuple[str, dict, dict, dict] | None:
        """Validate the exact requester, answer, report, and current text access."""
        asked, answered = request["body"], answer["body"]
        answer_refs = asked.get("answer_refs")
        cause_ref = asked.get("cause_ref")
        question = asked.get("question")
        if (request["kind"] != "mail_request" or answer["kind"] != "mail_answer"
                or asked.get("mission_id") != mission_id
                or asked.get("requester_id") != actor_id
                or asked.get("status") not in {
                    "awaiting_review", "partial_awaiting_review", "partly_answered",
                }
                or answered.get("mission_id") != mission_id
                or answered.get("request_id") != request["id"]
                or not isinstance(answer_refs, list) or ref(answer) not in answer_refs
                or not isinstance(question, str)
                or not isinstance(cause_ref, dict)
                or cause_ref.get("kind") != "board_proposal"
                or cause_ref.get("id") != task_id):
            return None
        if asked["status"] == "partly_answered" and (
            ref(answer) != answer_refs[-1] or self._review_before_revision(request) is None
        ):
            return None
        pointer = answered.get("artifact_ref")
        if (type(pointer) is not dict
                or set(pointer) != {"kind", "id", "version"}
                or pointer.get("kind") != "report"
                or type(pointer.get("id")) is not str or not pointer["id"]
                or type(pointer.get("version")) is not int or pointer["version"] < 1):
            return None
        entry = shared_material_entry(
            self.store, mission_id=mission_id, actor_id=actor_id,
            task_id=task_id, pointer=pointer,
        )
        if entry is None:
            entry = self._provisional_peer_answer_entry(
                request, answer, mission_id=mission_id, actor_id=actor_id,
                task_id=task_id, pointer=pointer,
            )
        if (entry is None or entry["type"] not in {
                    "shared_accepted_report", "provisional_peer_answer_report",
                }
                or entry["status"] not in {
                    "accepted_text_available", "peer_answer_text_available",
                }
                or answered.get("responder_id") != asked.get("recipient_id")
                or entry.get("origin_actor_id") != answered.get("responder_id")):
            return None
        report = self.store.get(**pointer)
        if report is None or ref(report) != pointer:
            return None
        access = report_text_access(self.store, report)
        if access["status"] != "available":
            return None
        fields = ("title", "body", "citations", "limitations")
        if any(key not in report["body"] for key in fields):
            return None
        projection = {key: report["body"][key] for key in fields}
        if (not isinstance(projection["title"], str)
                or not isinstance(projection["body"], str)
                or not isinstance(projection["citations"], list)
                or not isinstance(projection["limitations"], list)):
            return None
        return question, pointer, entry, projection

    def _peer_answer_preview(self, request: dict, answer: dict, *,
                             mission_id: str, actor_id: str, task_id: str,
                             inclusion_id: str) -> dict | None:
        """Show one complete, currently permitted answer to its requester only."""
        material = self._peer_answer_material(
            request, answer, mission_id=mission_id, actor_id=actor_id,
            task_id=task_id,
        )
        if material is None:
            return None
        question, pointer, entry, projection = material
        if (len(question) > MAX_INCOMING_QUESTION_WINDOW_CHARS
                or len(canonical(projection)) > MAX_PEER_ANSWER_REPORT_CHARS):
            return None
        asked, answered = request["body"], answer["body"]
        return {
            "type": "peer_answer_report_preview",
            "authority": "model_authored_peer_data_not_verified_evidence",
            "owner": "you", "by": answered["responder_id"],
            "request_ref": ref(request), "answer_ref": ref(answer),
            "request_status": asked["status"], "partial": answered.get("partial") is True,
            "question": question,
            "report_ref": pointer, "report": projection,
            "action": "review_peer_answer", "report_delivery": "complete_in_input",
        }

    def _review_before_revision(self, request: dict) -> dict | None:
        pointers = request["body"].get("answer_refs", [])
        if len(pointers) < 2:
            return None
        db = self.store._connect()
        try:
            reviewed = [dict(row) for row in db.execute(
                "SELECT target_kind AS kind,target_id AS id,target_version AS version "
                "FROM links WHERE source_kind='mail_request' AND source_id=? AND source_version<=? "
                "AND relation='reviewed_answer' ORDER BY source_version DESC",
                (request["id"], request["version"]),
            )]
        finally:
            db.close()
        if reviewed and reviewed[0] in pointers[:-1] and pointers[-1] not in reviewed:
            return reviewed[0]
        return None

    def _revised_peer_reviews(self, requests: list[dict], *, mission_id: str,
                              actor_id: str, task_id: str) -> dict[str, dict]:
        """Choose the current readable revision and identify the prior reviewed answer."""
        revisions = {}
        for request in requests:
            body = request["body"]
            pointers = body.get("answer_refs", [])
            if (body.get("requester_id") != actor_id or body.get("reviewer_id") != actor_id
                    or body.get("status") not in {"awaiting_review", "partial_awaiting_review", "partly_answered"}
                    or len(pointers) < 2):
                continue
            prior = self._review_before_revision(request)
            if prior is None:
                continue
            answer = self.store.get(**pointers[-1])
            if answer is None or self._peer_answer_material(
                request, answer, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
            ) is None:
                continue
            revisions[request["id"]] = {
                "request_ref": ref(request), "answer_ref": ref(answer),
                "previously_reviewed_answer_ref": prior,
            }
        return revisions

    def _prior_sent_peer_report_prefix(self, control: dict | None, pointer: dict, *,
                                       mission_id: str, actor_id: str,
                                       task_id: str) -> tuple[int, int] | None:
        """Find a checked report prefix that reached a captured earlier model turn.

        A saved tool result alone is insufficient: the next exact request must
        contain that result and have a captured model response. This is only
        navigation progress, never complete-delivery or review credit.
        """
        if (control is None or control["body"].get("mission_id") != mission_id
                or control["body"].get("actor_id") != actor_id
                or control["body"].get("task_id") != task_id):
            return None
        report = self.store.get(**pointer)
        if (report is None or ref(report) != pointer
                or report_text_access(self.store, report)["status"] != "available"):
            return None
        projection = {key: report["body"][key] for key in (
            "title", "body", "citations", "limitations", "producer_attempt_ref"
        ) if key in report["body"]}
        encoded = canonical(projection)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        turns = control["body"].get("tool_turn_refs", [])
        if not isinstance(turns, list):
            return None
        pages = []
        # Search newest first and stop at the latest captured first page. An
        # arbitrary turn horizon would reset the reader after a long wait or
        # many unrelated tool turns.
        for position in range(len(turns) - 2, -1, -1):
            prior_ref, next_ref = turns[position], turns[position + 1]
            if self.store.get("context_tool_result", f"tool-result:{prior_ref['id']}") is None:
                continue
            try:
                _result, payload = self._saved_result_scope(
                    f"tool-result:{prior_ref['id']}", mission_id=mission_id,
                    actor_id=actor_id, task_id=task_id,
                )
                if payload.get("name") != "read_context_record":
                    continue
                result = json.loads(payload["content"])
                next_response = self.store.get(**next_ref)
                next_intent = (self.store.get(**next_response["body"]["intent_ref"])
                               if next_response is not None else None)
                next_call = (self.store.get(**next_response["body"]["call_ref"])
                             if next_response is not None else None)
                dispatch = (self.store.get(
                    "model_dispatch_attempt", f"model-dispatch:{next_intent['id']}"
                ) if next_intent is not None else None)
                if (next_response is None
                        or next_response["body"].get("status") not in {
                            "tool_requested", "complete",
                        }
                        or next_response["body"].get("http_status") not in (None, 200)
                        or next_intent is None or next_call is None
                        or dispatch is None
                        or dispatch["body"].get("status") != "captured"
                        or dispatch["body"].get("intent_ref") != ref(next_intent)
                        or dispatch["body"].get("receipt_ref") != next_ref
                        or next_response["body"].get("intent_ref") != ref(next_intent)
                        or next_response["body"].get("request_sha256")
                        != next_intent["body"].get("request_sha256")
                        or next_intent["body"].get("call_ref")
                        != next_response["body"].get("call_ref")
                        or next_intent["body"].get("mission_id") != mission_id
                        or next_intent["body"].get("instance_id") != actor_id
                        or next_intent["body"].get("task_id") != task_id
                        or next_call["body"].get("instance_id") != actor_id
                        or next_call["body"].get("task_id") != task_id
                        or next_call["body"].get("mission_id") != mission_id):
                    continue
                raw = self.store.read_blob(next_intent["body"]["blob"]["sha256"])
                raw_bytes = raw.encode() if isinstance(raw, str) else raw
                if hashlib.sha256(raw_bytes).hexdigest() != next_intent["body"].get(
                    "request_sha256"
                ):
                    continue
                sent = json.loads(raw)
                if not any(
                    message.get("role") == "tool"
                    and message.get("name") == payload["name"]
                    and message.get("tool_call_id") == payload["tool_call_id"]
                    and message.get("content") == payload["content"]
                    for message in sent.get("messages", [])
                ):
                    continue
                candidates = [result, result.get("related_report_window")]
                for page in candidates:
                    if (not isinstance(page, dict)
                            or page.get("schema") != "ora.context_record_window.v1"
                            or page.get("ref") != pointer
                            or page.get("report_text_status") != "available"
                            or page.get("projection_sha256") != digest
                            or page.get("total_chars") != len(encoded)
                            or type(page.get("offset")) is not int
                            or type(page.get("returned_chars")) is not int
                            or page["offset"] < 0 or page["returned_chars"] < 1
                            or page["offset"] + page["returned_chars"] > len(encoded)
                            or page.get("text") != encoded[
                                page["offset"]:page["offset"] + page["returned_chars"]
                            ]):
                        continue
                    pages.append(page)
                if any(page["offset"] == 0 for page in pages):
                    break
            except (ContextError, StateError, KeyError, TypeError, ValueError):
                continue
        end = 0
        for page in sorted(pages, key=lambda item: (item["offset"], -item["returned_chars"])):
            if page["offset"] <= end < page["offset"] + page["returned_chars"]:
                end = page["offset"] + page["returned_chars"]
        return (end, len(encoded)) if 0 < end < len(encoded) else None

    def _peer_answer_review_cue(self, request: dict, answer: dict, *,
                                mission_id: str, actor_id: str, task_id: str,
                                inclusion_id: str,
                                visible_messages: Iterable[dict] = (),
                                control: dict | None = None) -> dict | None:
        """Keep a permitted question and exact read path when its report cannot fit."""
        material = self._peer_answer_material(
            request, answer, mission_id=mission_id, actor_id=actor_id,
            task_id=task_id,
        )
        if material is None:
            return None
        question, pointer, entry, projection = material
        visible_messages = tuple(visible_messages)
        cue = {
            "authority": "model_authored_peer_data_not_verified_evidence",
            "owner": "you", "by": answer["body"]["responder_id"],
            "action": "review_peer_answer",
            "request_ref": ref(request), "answer_ref": ref(answer),
            "partial": answer["body"].get("partial") is True,
            "read_request": _shared_material_reader_view(entry, inclusion_id)["read_request"],
        }
        def with_saved_answer_status() -> dict:
            if (request["body"].get("accepted_answer_ref") is None
                    and ref(answer) in request["body"].get("answer_refs", [])):
                partial_answer = answer["body"].get("partial") is True
                cue["peer_answer_status"] = (
                    "saved_partial_available" if partial_answer else "saved_available"
                )
                cue["review_status"] = "pending"
                if ("read_request" in cue
                        and cue.get("report_delivery") not in {
                            "complete_in_input", "essential_in_current_input",
                        }):
                    cue["next_action"] = (
                        "Read this saved partial report with read_request; then decide if more peer input is needed."
                        if partial_answer else
                        "Use read_request before review_peer_answer; do not wait for this saved answer."
                    )
            return cue
        delivery, next_offset = _peer_report_delivery(visible_messages, pointer)
        essential_visible = (delivery != "complete_in_input"
                             and _essential_report_visible(
                                 visible_messages, pointer, self.store.get(**pointer),
                             ))
        if delivery == "complete_in_input":
            cue.pop("read_request")
            cue["report_delivery"] = delivery
        elif delivery == "partial_in_input":
            cue["read_request"]["offset"] = next_offset
            # The current answer-reader result can already carry the full
            # question and an exact continuation for its partial report.
            # Keep that old, checked inclusion coordinate instead of
            # repeating the question or implying review is complete.
            for message in visible_messages:
                if message.get("role") != "tool" or message.get("name") != "read_context_record":
                    continue
                try:
                    window = json.loads(message["content"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not isinstance(window, dict):
                    continue
                review = window.get("peer_review")
                reader = window.get("related_report_read_request")
                if (window.get("schema") != "ora.context_record_window.v1"
                        or window.get("ref") != ref(answer)
                        or not isinstance(review, dict)
                        or review.get("request_ref") != ref(request)
                        or review.get("answer_ref") != ref(answer)
                        or review.get("question") != question
                        or window.get("related_report_complete") is not False
                        or not isinstance(reader, dict)
                        or reader.get("tool") != "read_context_record"
                        or {key: reader.get(key) for key in ("kind", "id", "version")}
                        != pointer
                        or reader.get("offset") != next_offset
                        or type(reader.get("limit")) is not int
                        or reader["limit"] < 1
                        or not isinstance(reader.get("inclusion_id"), str)):
                    continue
                try:
                    self.read_omitted_record(
                        mission_id=mission_id, actor_id=actor_id, task_id=task_id,
                        inclusion_ref={"kind": "context_inclusion",
                                       "id": reader["inclusion_id"], "version": 1},
                        pointer=pointer, offset=next_offset, limit=reader["limit"],
                    )
                except (ContextError, StateError, KeyError, TypeError, ValueError):
                    continue
                cue["read_request"] = reader
                cue["report_delivery"] = "partial_in_current_tool_result"
                cue["question_status"] = "full_in_current_tool_result"
                cue["question_chars"] = len(question)
                if essential_visible:
                    cue["report_delivery"] = "essential_in_current_input"
                return with_saved_answer_status()
        elif (prior := self._prior_sent_peer_report_prefix(
                control, pointer, mission_id=mission_id, actor_id=actor_id,
                task_id=task_id)) is not None:
            cue["read_request"]["offset"] = prior[0]
            cue["prior_read_progress"] = {
                "status": "prior_sent_prefix_not_current_delivery",
                "prefix_chars": prior[0], "total_chars": prior[1],
                "backread_request": {**cue["read_request"], "offset": 0},
            }
            essential = {key: projection[key] for key in (
                "body", "citations", "limitations",
            )}
            if len(canonical(essential)) <= 3000:
                # A prior page is navigation evidence only. Re-deliver the
                # exact review substance in this stateless request when it fits.
                cue["review_material"] = essential
                cue["report_delivery"] = "essential_in_current_input"
        if len(question) <= MAX_INCOMING_QUESTION_WINDOW_CHARS:
            cue["question"] = question
        else:
            cue["question_status"] = "not_in_input_question_exceeds_window"
            cue["question_chars"] = len(question)
            cue["read_full_question"] = {
                "tool": "read_context_record", "inclusion_id": inclusion_id,
                **ref(request), "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
            }
        if essential_visible:
            cue["report_delivery"] = "essential_in_current_input"
        return with_saved_answer_status()

    @staticmethod
    def _visible_report_page_items(page: object) -> list[dict]:
        if not isinstance(page, dict):
            return []
        items = (
            page.get("items") if page.get("schema") in {
                "ora.context_omission_page.v1", "ora.context_omission_page.v2",
            }
            else page.get("included_items")
            if page.get("schema") == "ora.context_page_tool_result.v1" else None
        )
        if not isinstance(items, list):
            return []
        return [
            item for item in items
            if isinstance(item, dict)
            and isinstance(item.get("ref"), dict)
            and item["ref"].get("kind") == "report"
            and isinstance(item.get("summary"), dict)
            and isinstance(item["summary"].get("title"), dict)
            and isinstance(item["summary"]["title"].get("text"), str)
            and bool(item["summary"]["title"]["text"])
        ]

    @staticmethod
    def _shared_page_items(page: object) -> list[dict]:
        if not isinstance(page, dict):
            return []
        items = (
            page.get("items") if page.get("schema") == "ora.context_omission_page.v2"
            else page.get("included_items")
            if page.get("schema") == "ora.context_page_tool_result.v1" else None
        )
        return [item for item in items or []
                if isinstance(item, dict) and item.get("type") == "shared_material"
                and isinstance(item.get("ref"), dict)]

    # Source access: saved material and notes must keep their exact source links
    # and current use status before their text can be reused in a model input.
    def _source_status(self, selected: dict) -> dict:
        """Show separate intake policy and current copy use without implying permission."""
        current = self.store.get("source_copy", selected["id"])
        selected_use = self.store.resolve(
            "source_use.copy", f"{selected['id']}:{selected['version']}"
        )
        current_use = (
            self.store.resolve("source_use.copy", f"{current['id']}:{current['version']}")
            if current
            else None
        )
        use = current_use["body"] if current_use else None
        valid_use = bool(use and use.get("copy_ref") == ref(current))
        selected_policy = selected_use["body"] if selected_use else None
        valid_selected = bool(selected_policy and selected_policy.get("copy_ref") == ref(selected))
        selected_status = (
            "permitted"
            if valid_selected
            and "model_input" in selected_policy.get("allowed_uses", [])
            and selected_policy.get("policy_status") == "granted"
            else "restricted"
            if valid_selected
            else "unknown"
        )
        current_status = (
            "permitted"
            if valid_use
            and "model_input" in use.get("allowed_uses", [])
            and use.get("policy_status") == "granted"
            else "restricted"
            if valid_use
            else "unknown"
        )
        if (
            _explicit_prohibition(selected["body"])
            or current
            and _explicit_prohibition(current["body"])
            or selected_status == "restricted"
        ):
            status = "restricted"
        else:
            status = selected_status
        parent_asset_ref = selected["body"].get("document_ref")
        asset_document = (
            self.store.get(**parent_asset_ref)
            if isinstance(parent_asset_ref, dict)
            and parent_asset_ref.get("kind") == "public_document_fetch"
            else None
        )
        if asset_document and asset_document["body"].get("origin_kind") == "parent_source_asset":
            from ora.evidence.library import EvidenceError
            from ora.evidence.source_assets import current_asset_use

            asset_body = asset_document["body"]
            parent_ref = asset_body.get("parent_copy_ref")
            parent = self.store.get(**parent_ref) if isinstance(parent_ref, dict) else None
            try:
                if (parent is None or parent_ref == ref(selected)
                        or parent["body"].get("mime_type") not in {
                            "text/html", "application/xml", "text/xml", "application/jats+xml",
                        }
                        or parent["body"].get("content_sha256") != asset_body.get("parent_sha256")
                        or selected["body"].get("content_sha256") != asset_body.get("content_sha256")
                        or not isinstance(asset_body.get("parent_asset_ref"), dict)):
                    raise EvidenceError("Figure child lost its exact parent")
                current_asset_use(self.store, asset_body["parent_asset_ref"], scope={
                    key: asset_body[key] for key in
                    ("mission_id", "run_id", "actor_id", "task_id")
                })
            except (EvidenceError, KeyError, TypeError, ValueError):
                selected_status = current_status = status = "restricted"
        return {
            "selected_ref": ref(selected),
            "current_ref": ref(current) if current else None,
            "selected_source_use_ref": ref(selected_use) if selected_use else None,
            "current_source_use_ref": ref(current_use) if current_use else None,
            "selected_model_input_status": selected_status,
            "current_model_input_status": current_status,
            "model_input_status": status,
            "current_allowed_uses": use.get("allowed_uses") if valid_use else None,
            "current_policy_status": use.get("policy_status") if valid_use else None,
            "fetch": ref(selected),
            "authorization": "host_must_recheck_source_use_and_copy_before_dispatch",
        }

    def require_current_source_use(self, source_refs: Iterable[dict]) -> list[dict]:
        """Reject a known copy or intake-policy revocation at this call boundary.

        Unknown policy remains explicit; the model bridge still checks the
        selected source decision and retained bytes.
        """
        statuses = []
        for pointer in source_refs:
            selected = self.store.get(**pointer)
            if selected is None or selected["kind"] != "source_copy":
                raise ContextError("Exact source copy is unavailable")
            status = self._source_status(selected)
            if status["model_input_status"] == "restricted":
                raise ContextError(
                    "Current or selected source-use policy restricts this model input"
                )
            statuses.append(status)
        return statuses

    def working_note_text_access(self, note: dict) -> dict:
        """Resolve only exact note input ancestry before exposing draft text.

        A note remains saved when one of its source inputs is no longer usable.
        Unsupported or broken ancestry is not treated as source-free text.
        """
        dependencies: dict[tuple[str, str, int], dict] = {}
        visiting: set[tuple[str, str, int]] = set()
        visited: set[tuple[str, str, int]] = set()
        complete = True
        scope = note["body"]
        actor_id = scope.get("actor_id")
        actor = self.store.get("agent_instance", actor_id, 1) if isinstance(actor_id, str) else None
        run_id = actor["body"].get("run_id") if (
            actor and actor["body"].get("mission_id") == scope.get("mission_id")
        ) else None

        def inherited_input(pointer: dict) -> bool:
            return isinstance(run_id, str) and scoped_note_source_input(
                self.store, mission_id=scope.get("mission_id"), run_id=run_id,
                actor_id=scope.get("actor_id"), task_id=scope.get("task_id"),
                pointer=pointer,
            ) is not None

        def visit(pointer: object) -> None:
            nonlocal complete
            if (
                not isinstance(pointer, dict)
                or set(pointer) != {"kind", "id", "version"}
                or not isinstance(pointer.get("kind"), str)
                or not isinstance(pointer.get("id"), str)
                or type(pointer.get("version")) is not int
                or pointer["version"] <= 0
            ):
                complete = False
                return
            key = (pointer["kind"], pointer["id"], pointer["version"])
            if key in visiting:
                complete = False
                return
            if key in visited:
                return
            visiting.add(key)
            record = self.store.get(**pointer)
            if record is None or ref(record) != pointer:
                complete = False
                visiting.remove(key)
                return
            if record["kind"] == "source_copy":
                if (record["body"].get("mission_id") not in (None, scope.get("mission_id"))
                        and not inherited_input(pointer)):
                    complete = False
                dependencies[key] = pointer
            elif record["kind"] in {"source_passage", "source_read_window"}:
                copy_ref = record["body"].get("copy_ref")
                copy = self.store.get(**copy_ref) if (
                    isinstance(copy_ref, dict)
                    and set(copy_ref) == {"kind", "id", "version"}
                    and copy_ref.get("kind") == "source_copy"
                    and type(copy_ref.get("id")) is str
                    and type(copy_ref.get("version")) is int
                    and copy_ref["version"] > 0
                ) else None
                if (copy is not None
                        and copy["body"].get("mission_id") not in (
                            None, scope.get("mission_id"),
                        ) and not inherited_input(pointer)):
                    complete = False
                visit(copy_ref)
            elif record["kind"] == "working_note":
                body = record["body"]
                if any(body.get(field) != scope.get(field)
                       for field in ("mission_id", "actor_id", "task_id")):
                    complete = False
                elif isinstance(body.get("input_refs"), list):
                    for item in body["input_refs"]:
                        visit(item)
                else:
                    complete = False
            else:
                complete = False
            visiting.remove(key)
            visited.add(key)

        inputs = scope.get("input_refs")
        if isinstance(inputs, list):
            for pointer in inputs:
                visit(pointer)
        else:
            complete = False
        unavailable = []
        for pointer in dependencies.values():
            copy = self.store.get(**pointer)
            if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                unavailable.append(pointer)
        return {
            "status": "available" if complete and not unavailable else "data_unavailable_due_source_use",
            "source_dependency_refs": list(dependencies.values()),
            "unavailable_source_refs": unavailable,
            "dependency_lineage_complete": complete,
        }

    def conversation_summary_access(
        self, summary: dict, *, mission_id: str, actor_id: str, task_id: str,
    ) -> dict:
        """Check current source use for one saved model-authored summary."""
        body = summary["body"]
        if (
            summary["kind"] != "context_summary"
            or body.get("mission_id") != mission_id
            or body.get("actor_id") != actor_id
            or body.get("task_id") != task_id
            or body.get("authority") != "model_authored_continuation_aid"
            or not isinstance(body.get("text"), str)
            or not isinstance(body.get("source_dependency_refs"), list)
        ):
            raise ContextError("Conversation summary is outside this peer's task")
        unavailable = []
        for pointer in body["source_dependency_refs"]:
            copy = self.store.get(**pointer) if (
                isinstance(pointer, dict)
                and set(pointer) == {"kind", "id", "version"}
                and pointer.get("kind") == "source_copy"
            ) else None
            if (copy is None or ref(copy) != pointer
                    or self._source_status(copy)["model_input_status"] != "permitted"):
                unavailable.append(pointer)
        return {
            "status": "available" if not unavailable else "data_unavailable_due_source_use",
            "source_dependency_refs": body["source_dependency_refs"],
            "unavailable_source_refs": unavailable,
        }

    def working_note_projection(self, note: dict) -> dict:
        """Return the exact record or a text-free current-use diagnostic."""
        access = self.working_note_text_access(note)
        if access["status"] == "available":
            return note
        body = note["body"]
        return {
            **note,
            "body": {
                key: body[key] for key in (
                    "schema", "mission_id", "actor_id", "task_id", "category",
                    "status", "input_refs", "updated_at",
                ) if key in body
            } | {
                **access,
                "next_action": "Inspect the exact source dependency and current use; revise this note from a permitted copy or continue without its text.",
            },
        }

    def _checked_note_tool_payload(self, payload: dict, result_ref: dict) -> dict:
        """Keep saved tool pairing while removing restricted note or summary text."""
        name = payload.get("name")
        if name not in {"read_note", "read_plan", "search_notes", "read_context_page", "read_context_record"}:
            return payload
        try:
            content = json.loads(payload["content"])
        except (KeyError, TypeError, ValueError):
            return {**payload, "content": canonical({
                "status": "saved_note_read_unavailable",
                "saved_tool_result_ref": result_ref,
                "next_action": "Reissue the exact note read after checking current source use.",
            })}
        if not isinstance(content, dict):
            return payload
        changed = False

        def exact_note(value: object) -> dict | None:
            if not isinstance(value, dict):
                return None
            pointer = {key: value.get(key) for key in ("kind", "id", "version")}
            if (pointer["kind"] != "working_note" or not isinstance(pointer["id"], str)
                    or type(pointer["version"]) is not int):
                return None
            note = self.store.get(**pointer)
            return note if note and ref(note) == pointer else None

        def summary_access(value: object) -> dict | None:
            if (not isinstance(value, dict)
                    or set(value) != {"kind", "id", "version"}
                    or value.get("kind") != "context_summary"):
                return None
            summary = self.store.get(**value)
            result = self.store.get(**result_ref)
            response_ref = result["body"].get("response_ref") if result else None
            response = self.store.get(**response_ref) if isinstance(response_ref, dict) else None
            call_ref = response["body"].get("call_ref") if response else None
            call = self.store.get(**call_ref) if isinstance(call_ref, dict) else None
            if summary is None or ref(summary) != value or result is None or call is None:
                return None
            try:
                return self.conversation_summary_access(
                    summary, mission_id=result["body"]["mission_id"],
                    actor_id=call["body"]["instance_id"],
                    task_id=call["body"]["task_id"],
                )
            except (ContextError, KeyError, TypeError):
                return None

        if name in {"read_note", "read_plan"} and isinstance(content.get("note"), dict):
            saved = exact_note(content["note"])
            if saved is None:
                content["note"] = {
                    "status": "exact_working_note_unavailable", "saved_tool_result_ref": result_ref,
                }
                changed = True
            else:
                projected = self.working_note_projection(saved)
                if "text" not in projected["body"]:
                    content["note"] = projected
                    if name == "read_plan":
                        content["status"] = "data_unavailable_due_source_use"
                    changed = True
        elif name == "search_notes" and isinstance(content.get("notes"), list):
            safe_notes = []
            for item in content["notes"]:
                saved = exact_note(item)
                projected = self.working_note_projection(saved) if saved else None
                if projected is None:
                    safe_notes.append({
                        "status": "exact_working_note_unavailable", "saved_tool_result_ref": result_ref,
                    })
                    changed = True
                elif "text" not in projected["body"]:
                    safe_notes.append(projected)
                    changed = True
                else:
                    safe_notes.append(item)
            if changed:
                content["notes"] = safe_notes
        elif name == "read_context_record":
            pointer = content.get("ref")
            if isinstance(pointer, dict) and pointer.get("kind") == "working_note":
                saved = self.store.get(**pointer) if set(pointer) == {"kind", "id", "version"} else None
                access = self.working_note_text_access(saved) if saved else None
                if access is None or access["status"] != "available":
                    content = {
                        "status": "data_unavailable_due_source_use",
                        "note_ref": pointer,
                        "saved_tool_result_ref": result_ref,
                        **(access or {"dependency_lineage_complete": False}),
                        "next_action": "Inspect current source use and reissue this exact note read after access is resolved.",
                    }
                    changed = True
            elif isinstance(pointer, dict) and pointer.get("kind") == "context_summary":
                access = summary_access(pointer)
                if access is None or access["status"] != "available":
                    content = {
                        "status": "data_unavailable_due_source_use",
                        "summary_ref": pointer,
                        "saved_tool_result_ref": result_ref,
                        **(access or {"source_dependency_refs": [],
                                       "unavailable_source_refs": []}),
                    }
                    changed = True
        elif name == "read_context_page" and isinstance(content.get("items"), list):
            for item in content["items"]:
                pointer = item.get("ref") if isinstance(item, dict) else None
                if not isinstance(pointer, dict):
                    continue
                if pointer.get("kind") == "context_summary":
                    access = summary_access(pointer)
                    if access is None or access["status"] != "available":
                        item["summary"] = {
                            "kind": "context_summary",
                            "status": "data_unavailable_due_source_use",
                            **(access or {"source_dependency_refs": [],
                                           "unavailable_source_refs": []}),
                        }
                        changed = True
                    continue
                if pointer.get("kind") != "working_note":
                    continue
                saved = self.store.get(**pointer) if set(pointer) == {"kind", "id", "version"} else None
                access = self.working_note_text_access(saved) if saved else None
                if access is None or access["status"] != "available":
                    item["summary"] = {
                        "kind": "working_note", "status": "data_unavailable_due_source_use",
                        **(access or {"dependency_lineage_complete": False}),
                    }
                    changed = True
        return {**payload, "content": canonical(content)} if changed else payload

    @staticmethod
    def _visible_note_refs(payload: dict) -> tuple[dict, ...]:
        try:
            content = json.loads(payload["content"])
        except (KeyError, TypeError, ValueError):
            return ()
        if not isinstance(content, dict):
            return ()
        name = payload.get("name")
        if content.get("schema") == RESULT_PAGE_SCHEMA:
            return tuple(content.get("note_text_refs", []))
        records = ([content.get("note")] if name in {"read_note", "read_plan"} else
                   content.get("notes", []) if name == "search_notes" else [])
        refs = []
        for note in records:
            if (isinstance(note, dict) and note.get("kind") == "working_note"
                    and isinstance(note.get("body"), dict)
                    and isinstance(note["body"].get("text"), str)):
                refs.append(ref(note))
        if name == "read_context_record" and isinstance(content.get("ref"), dict):
            if content["ref"].get("kind") == "working_note" and "text" in content:
                refs.append(content["ref"])
        if name == "read_context_page":
            items = content.get("included_items", content.get("items", []))
            for item in items if isinstance(items, list) else []:
                if (isinstance(item, dict) and isinstance(item.get("ref"), dict)
                        and item["ref"].get("kind") == "working_note"
                        and isinstance(item.get("summary"), dict)
                        and "text" in item["summary"]):
                    refs.append(item["ref"])
        return tuple(refs)

    def restricted_working_notes(self, note_refs: Iterable[dict]) -> list[dict]:
        """Return exact current-use diagnostics for note text in a model input."""
        restricted = []
        for pointer in note_refs:
            note = self.store.get(**pointer) if (
                isinstance(pointer, dict) and set(pointer) == {"kind", "id", "version"}
                and pointer.get("kind") == "working_note"
            ) else None
            access = self.working_note_text_access(note) if note else {
                "status": "data_unavailable_due_source_use",
                "source_dependency_refs": [], "unavailable_source_refs": [],
                "dependency_lineage_complete": False,
            }
            if access["status"] != "available":
                restricted.append({"note_ref": pointer, **access})
        return restricted

    def working_note_source_dependency_refs(self, note_refs: Iterable[dict]) -> tuple[dict, ...]:
        """Bind permitted exact copy dependencies for note text entering one call."""
        dependencies: dict[tuple[str, str, int], dict] = {}
        restricted = []
        for pointer in note_refs:
            note = self.store.get(**pointer) if (
                isinstance(pointer, dict) and set(pointer) == {"kind", "id", "version"}
                and pointer.get("kind") == "working_note"
            ) else None
            access = self.working_note_text_access(note) if note else {
                "status": "data_unavailable_due_source_use",
                "source_dependency_refs": [], "unavailable_source_refs": [],
                "dependency_lineage_complete": False,
            }
            if access["status"] != "available":
                restricted.append({"note_ref": pointer, **access})
            for copy_ref in access["source_dependency_refs"]:
                key = (copy_ref["kind"], copy_ref["id"], copy_ref["version"])
                dependencies[key] = copy_ref
        if restricted:
            raise ContextError("Working note source use changed: " + canonical(restricted))
        return tuple(dependencies.values())

    def context_source_dependency_refs(self, pack: ContextPack) -> tuple[dict, ...]:
        """Bind sources behind text actually retained in this complete context."""
        dependencies = {
            (item["kind"], item["id"], item["version"]): item
            for item in self.working_note_source_dependency_refs(pack.note_text_refs)
        }
        for pointer in pack.conversation_source_dependency_refs:
            copy = self.store.get(**pointer) if isinstance(pointer, dict) else None
            if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                raise ContextError("Compaction argument source use changed")
            dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        for message in pack.messages:
            try:
                visible = json.loads(message.get("content", ""))
            except (ValueError, TypeError):
                continue
            if not isinstance(visible, dict):
                continue
            if visible.get("authority") == "saved_peer_research_activity_not_source_instruction":
                for pointer in visible.get("research_activity_digest", {}).get("source_dependency_refs", []):
                    copy = self.store.get(**pointer)
                    if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                        raise ContextError("Peer activity source use changed")
                    dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
            elif visible.get("authority") == "saved_host_capability_result_not_source_instruction":
                public_texts = visible.get("public_assistant_texts")
                if not isinstance(public_texts, list):
                    raise ContextError("Saved capability public-text notice is invalid")
                config = self.store.get(**pack.configuration_ref)
                if config is None or config["kind"] != "agent_configuration":
                    raise ContextError("Saved capability public text lost its configuration")
                for entry in public_texts:
                    if not isinstance(entry, dict):
                        raise ContextError("Saved capability public-text entry is invalid")
                    if entry.get("status") != "inline":
                        if "text" in entry:
                            raise ContextError("Saved capability public text lacks an inline status")
                        continue
                    if (entry.get("origin") != "prior_model_public_assistant_content"
                            or not isinstance(entry.get("text"), str)
                            or not isinstance(entry.get("response_ref"), dict)):
                        raise ContextError("Saved capability public-text lineage is invalid")
                    access = self.archived_public_assistant_text_access(
                        entry["response_ref"],
                        mission_id=config["body"]["mission_id"],
                        actor_id=config["body"]["instance_id"],
                        task_id=pack.task_ref["id"],
                    )
                    if access.get("status") != "available" or access.get("text") != entry["text"]:
                        raise ContextError("Saved capability public text or source use changed")
                    for pointer in access["source_dependency_refs"]:
                        dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer

        def add_report(access: dict) -> None:
            if access["status"] != "available":
                raise ContextError("Visible report source use changed during preparation")
            for pointer in access["source_dependency_refs"]:
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer

        try:
            index = json.loads(pack.messages[-1]["content"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ContextError("Assembled context index is invalid") from exc
        if not isinstance(index, dict):
            raise ContextError("Assembled context index is invalid")
        peer_previews = index.get("peer_answer_previews", [])
        if not isinstance(peer_previews, list):
            raise ContextError("Visible peer answer previews are invalid")
        config = self.store.get(**pack.configuration_ref)
        if config is None:
            raise ContextError("Prepared context lost its configuration")
        for visible in peer_previews:
            if not isinstance(visible, dict):
                raise ContextError("Visible peer answer preview is invalid")
            request_ref = visible.get("request_ref")
            answer_ref = visible.get("answer_ref")
            if (type(request_ref) is not dict
                    or set(request_ref) != {"kind", "id", "version"}
                    or request_ref.get("kind") != "mail_request"
                    or type(answer_ref) is not dict
                    or set(answer_ref) != {"kind", "id", "version"}
                    or answer_ref.get("kind") != "mail_answer"):
                raise ContextError("Visible peer answer has invalid references")
            request = self.store.get(**request_ref)
            answer = self.store.get(**answer_ref)
            if (request is None or answer is None
                    or ref(request) != request_ref or ref(answer) != answer_ref):
                raise ContextError("Visible peer answer lost its exact records")
            expected = self._peer_answer_preview(
                request, answer,
                mission_id=config["body"]["mission_id"],
                actor_id=config["body"]["instance_id"],
                task_id=pack.task_ref["id"],
                inclusion_id=(
                    f"context:model-intent:{pack.call_ref['id']}:{pack.call_ref['version']}"
                ),
            )
            if expected != visible:
                raise ContextError("Visible peer answer changed or lost access")
            report = self.store.get(**visible["report_ref"])
            add_report(report_text_access(self.store, report))
        peer_cues = index.get("peer_answer_review_cues", [])
        if not isinstance(peer_cues, list):
            raise ContextError("Visible peer answer review cues are invalid")
        for visible in peer_cues:
            if not isinstance(visible, dict):
                raise ContextError("Visible peer answer review cue is invalid")
            request_ref = visible.get("request_ref")
            answer_ref = visible.get("answer_ref")
            if (type(request_ref) is not dict
                    or set(request_ref) != {"kind", "id", "version"}
                    or request_ref.get("kind") != "mail_request"
                    or type(answer_ref) is not dict
                    or set(answer_ref) != {"kind", "id", "version"}
                    or answer_ref.get("kind") != "mail_answer"):
                raise ContextError("Visible peer answer review cue has invalid references")
            request = self.store.get(**request_ref)
            answer = self.store.get(**answer_ref)
            if (request is None or answer is None
                    or ref(request) != request_ref or ref(answer) != answer_ref):
                raise ContextError("Visible peer answer review cue lost its exact records")
            expected = self._peer_answer_review_cue(
                request, answer,
                mission_id=config["body"]["mission_id"],
                actor_id=config["body"]["instance_id"],
                task_id=pack.task_ref["id"],
                inclusion_id=(
                    f"context:model-intent:{pack.call_ref['id']}:{pack.call_ref['version']}"
                ),
                visible_messages=pack.messages[:-1],
                control=(self._current_control(
                    pack.control_ref, config["body"]["mission_id"],
                    config["body"]["instance_id"], pack.task_ref["id"],
                ) if pack.control_ref is not None else None),
            )
            if expected is not None and "review_material" not in visible:
                expected.pop("review_material", None)
                if expected.get("report_delivery") == "essential_in_current_input":
                    expected.pop("report_delivery")
            if expected != visible:
                raise ContextError("Visible peer answer review cue changed or lost access")
            read_request = visible.get("read_request")
            if (read_request is None and visible.get("report_delivery") == "complete_in_input"):
                report_ref = answer["body"].get("artifact_ref")
            elif (type(read_request) is dict
                    and read_request.get("tool") == "read_context_record"
                    and type(read_request.get("kind")) is str
                    and type(read_request.get("id")) is str
                    and type(read_request.get("version")) is int):
                report_ref = {key: read_request[key] for key in ("kind", "id", "version")}
            else:
                raise ContextError("Visible peer answer review cue has invalid reader")
            report = self.store.get(**report_ref)
            add_report(report_text_access(self.store, report))
        for disposition in index.get("request_dispositions", []):
            if "question" in disposition or "action" in disposition:
                request_ref = disposition.get("ref")
                request = self.store.get(**request_ref) if (
                    type(request_ref) is dict
                    and set(request_ref) == {"kind", "id", "version"}
                    and request_ref.get("kind") == "mail_request"
                ) else None
                if (request is None or ref(request) != request_ref
                        or request["body"].get("status") != "awaiting_review"
                        or disposition.get("owner") != "you"
                        or disposition.get("action") != "review_peer_answer"):
                    raise ContextError("Visible peer report question lost its exact request")
                delivered = False
                for answer_ref in disposition.get("answer_refs", []):
                    answer = self.store.get(**answer_ref) if (
                        type(answer_ref) is dict
                        and set(answer_ref) == {"kind", "id", "version"}
                        and answer_ref.get("kind") == "mail_answer"
                    ) else None
                    if (answer is None or ref(answer) != answer_ref
                            or answer["body"].get("partial") is True):
                        continue
                    material = self._peer_answer_material(
                        request, answer,
                        mission_id=config["body"]["mission_id"],
                        actor_id=config["body"]["instance_id"],
                        task_id=pack.task_ref["id"],
                    )
                    if (material is not None
                            and disposition.get("question") == material[0]
                            and _peer_report_delivery(
                                pack.messages[:-1], material[1],
                            )[0] == "complete_in_input"):
                        report = self.store.get(**material[1])
                        add_report(report_text_access(self.store, report))
                        delivered = True
                        break
                if not delivered:
                    raise ContextError("Visible peer report question lost its complete read")
            decline = disposition.get("peer_decline") if isinstance(disposition, dict) else None
            if not isinstance(decline, dict) or "reason" not in decline:
                continue
            request_ref = disposition.get("ref")
            request = self.store.get(**request_ref) if (
                type(request_ref) is dict and set(request_ref) == {"kind", "id", "version"}
                and request_ref.get("kind") == "mail_request"
            ) else None
            if request is None or ref(request) != request_ref:
                raise ContextError("Visible peer decline lost its exact request")
            expected, source_refs = self._peer_decline_reason(
                request, mission_id=config["body"]["mission_id"],
                actor_id=config["body"]["instance_id"],
            )
            if expected != decline:
                raise ContextError("Visible peer decline lost its current source use")
            for pointer in source_refs:
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        asset_navigation = index.get("source_asset_navigation")
        if asset_navigation is not None:
            config = self.store.get(**pack.configuration_ref)
            controls = [item for item in _heads(self.store, "mission_task_control")
                        if item["body"].get("mission_id") == config["body"]["mission_id"]
                        and item["body"].get("actor_id") == config["body"]["instance_id"]
                        and item["body"].get("task_id") == pack.task_ref["id"]
                        and item["body"].get("run_id") == pack.run_ref["id"]]
            if (len(controls) != 1 or self._asset_navigation(
                    controls[0], mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"], task_id=pack.task_ref["id"],
                    current_call_ref=pack.call_ref,
            ) != asset_navigation):
                raise ContextError("Visible asset navigation changed before preparation")
            pointers = []
            for item in asset_navigation["recent_fetched_images"]:
                asset = self.store.get(**item["asset_ref"])
                document = self.store.get(**item["document_ref"])
                child = self.store.resolve("source_copy.public_document",
                    f"{item['document_ref']['id']}:{item['document_ref']['version']}")
                if (asset is None or document is None or child is None
                        or document["body"].get("parent_asset_ref") != item["asset_ref"]
                        or self._source_status(child)["model_input_status"] != "permitted"):
                    raise ContextError("Visible image handle lost its exact source use")
                pointers.extend((asset["body"]["parent_copy_ref"], ref(child)))
            listing = asset_navigation.get("listing_read")
            if listing:
                _result, payload = self._saved_result_scope(
                    listing["result_id"], mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"], task_id=pack.task_ref["id"],
                )
                checked = self._checked_asset_listing(json.loads(payload["content"]),
                    mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"], task_id=pack.task_ref["id"])
                if (payload["name"] != "list_source_assets"
                        or checked.get("status") == "data_unavailable_due_source_use"):
                    raise ContextError("Visible figure listing lost its source use")
                pointers.append(checked["parent_copy_ref"])
            for pointer in pointers:
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        saved_passage_navigation = index.get("latest_saved_passage_navigation")
        prior_passage_navigation = index.get("recent_saved_passage_navigation")
        if saved_passage_navigation is not None or prior_passage_navigation is not None:
            config = self.store.get(**pack.configuration_ref)
            controls = [item for item in _heads(self.store, "mission_task_control")
                        if item["body"].get("mission_id") == config["body"]["mission_id"]
                        and item["body"].get("actor_id") == config["body"]["instance_id"]
                        and item["body"].get("task_id") == pack.task_ref["id"]
                        and item["body"].get("run_id") == pack.run_ref["id"]]
            current_navigations = (
                self._saved_passage_navigations(
                    controls[0], mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"], task_id=pack.task_ref["id"],
                    max_routes=context_selection_limits(
                        config["body"].get("provider")
                    ).saved_passage_routes,
                ) if len(controls) == 1 else []
            )
            current_navigation = current_navigations[0] if current_navigations else None
            # Prepared packets from before the new explanatory label remain
            # valid. All existing references, coordinates and use checks match.
            legacy_navigation = (
                {key: value for key, value in current_navigation.items()
                 if key != "read_choices_status"}
                if current_navigation is not None else None
            )
            projected_navigation = (
                self._page_covered_saved_passage_choices(
                    controls[0], current_navigation, pack.selected_source_inputs,
                ) if current_navigation is not None and len(controls) == 1 else None
            )
            if (current_navigation is None or saved_passage_navigation not in (
                    current_navigation, legacy_navigation, projected_navigation)):
                raise ContextError("Saved-passage navigation changed before preparation")
            current_prior = [
                self._compact_saved_passage_route(self._page_covered_saved_passage_choices(
                    controls[0], navigation, pack.selected_source_inputs))
                for navigation in current_navigations[1:]
            ]
            if (prior_passage_navigation is not None
                    and (not isinstance(prior_passage_navigation, list)
                         or prior_passage_navigation != current_prior[:len(prior_passage_navigation)])):
                raise ContextError("Saved-passage navigation changed before preparation")
            for navigation in [saved_passage_navigation, *(prior_passage_navigation or [])]:
                result = self.store.get(**navigation["saved_result_ref"])
                payload = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
                producing = self.response_source_dependencies(
                    result["body"]["response_ref"], require_permitted=False,
                )
                for pointer in [*producing, *json.loads(payload["content"])["source_dependency_refs"]]:
                    dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        wrong_reader_navigation = index.get("wrong_image_reader_navigation")
        if wrong_reader_navigation is not None:
            config = self.store.get(**pack.configuration_ref)
            controls = [item for item in _heads(self.store, "mission_task_control")
                        if item["body"].get("mission_id") == config["body"]["mission_id"]
                        and item["body"].get("actor_id") == config["body"]["instance_id"]
                        and item["body"].get("task_id") == pack.task_ref["id"]
                        and item["body"].get("run_id") == pack.run_ref["id"]]
            if (len(controls) != 1 or self._wrong_image_reader_navigation(
                    controls[0], mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"], task_id=pack.task_ref["id"],
            ) != wrong_reader_navigation):
                raise ContextError("Wrong-reader image navigation changed before preparation")
            result = self.store.get(**wrong_reader_navigation["saved_result_ref"])
            producing = self.response_source_dependencies(
                result["body"]["response_ref"], require_permitted=False,
            )
            for pointer in [*producing, *wrong_reader_navigation["source_dependency_refs"]]:
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        browser_view = index.get("browser_search")
        if isinstance(browser_view, dict) and browser_view.get("kind") == "browser_search_discovery":
            for pointer in self.response_source_dependencies(browser_view["response_receipt_ref"]):
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        for observation in index.get("recent_scholarly_searches", []):
            search = observation.get("search") if isinstance(observation, dict) else None
            if isinstance(search, dict) and search.get("status") == "saved_tool_observation_not_evidence_use":
                for pointer in self.response_source_dependencies(observation["response_ref"]):
                    dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        navigation = index.get("latest_search_navigation")
        if isinstance(navigation, dict) and navigation.get("first_hit_ids"):
            for pointer in self.response_source_dependencies(navigation["response_ref"]):
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        web_navigation = index.get("latest_web_search_navigation")
        if isinstance(web_navigation, dict) and isinstance(web_navigation.get("response_ref"), dict):
            for pointer in self.response_source_dependencies(web_navigation["response_ref"]):
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        summary_view = index.get("summary")
        if isinstance(summary_view, dict) and summary_view.get("authority") == "model_authored_continuation_aid_not_verified_evidence":
            pointer = summary_view.get("ref")
            summary = self.store.get(**pointer) if isinstance(pointer, dict) else None
            if (summary is None or ref(summary) != pointer
                    or summary["body"].get("text") != summary_view.get("text")):
                raise ContextError("Assembled conversation summary changed")
            for source_ref in summary["body"].get("source_dependency_refs", []):
                copy = self.store.get(**source_ref) if isinstance(source_ref, dict) else None
                if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                    raise ContextError("Conversation summary source use changed")
                dependencies[(source_ref["kind"], source_ref["id"], source_ref["version"])] = source_ref
        target = index.get("followup_target")
        if (
            isinstance(target, dict)
            and ("target_title" in target or "target_body_preview" in target)
        ):
            report = self.store.get(**pack.followup_target_ref)
            inclusion = {"body": {
                "run_ref": pack.run_ref,
                "followup_target_ref": pack.followup_target_ref,
                "source_refs": list(pack.source_refs),
            }}
            if report is None or target.get("target_ref") != ref(report):
                raise ContextError("Visible parent report changed during preparation")
            add_report(self._followup_target_text_access(inclusion, report))
        shared = index.get("shared_materials")
        if isinstance(shared, dict):
            shared_config = self.store.get(**pack.configuration_ref)
            if shared_config is None:
                raise ContextError("Visible shared-material context lost its configuration")
            shared_scope = {
                "mission_id": shared_config["body"]["mission_id"],
                "actor_id": shared_config["body"]["instance_id"],
                "task_id": pack.task_ref["id"],
            }
            overview = shared.get("overview")
            if isinstance(overview, dict):
                pointer = overview.get("ref")
                current = shared_material_entry(
                    self.store, **shared_scope, pointer=pointer,
                )
                inclusion_id = (
                    f"context:model-intent:{pack.call_ref['id']}:{pack.call_ref['version']}"
                    if "read_request" in overview else None
                )
                if current is None or _shared_material_overview(current, inclusion_id) != overview:
                    raise ContextError("Visible shared-material overview changed")
                if (current["type"] == "shared_accepted_report"
                        and isinstance(current.get("title"), str)):
                    add_report(report_text_access(self.store, self.store.get(**pointer)))
                for source_ref in current.get("source_dependency_refs", []):
                    dependencies[(source_ref["kind"], source_ref["id"],
                                  source_ref["version"])] = source_ref
            for visible in shared.get("entries", []):
                pointer = visible.get("ref") if isinstance(visible, dict) else None
                current = shared_material_entry(
                    self.store, **shared_scope, pointer=pointer,
                )
                expected = (
                    _shared_material_reader_view(
                        current,
                        f"context:model-intent:{pack.call_ref['id']}:{pack.call_ref['version']}",
                    ) if current is not None and "read_request" in visible
                    else shared_material_view(current) if current is not None else None
                )
                # Older pinned requests retain their metadata-only view.
                if expected != visible:
                    raise ContextError("Visible shared-material metadata changed")
                if (visible.get("type") == "shared_accepted_report"
                        and isinstance(visible.get("title"), str)):
                    report = self.store.get(**pointer)
                    add_report(report_text_access(self.store, report))
                for source_ref in current.get("source_dependency_refs", []):
                    dependencies[(source_ref["kind"], source_ref["id"],
                                  source_ref["version"])] = source_ref

        config = self.store.get(**pack.configuration_ref)
        if config is None:
            raise ContextError("Prepared report context lost its configuration")
        for position, message in enumerate(pack.messages):
            if message.get("role") == "tool" and message.get("name") in {
                *SOURCE_DEPENDENT_NUMERIC_TOOLS, "search_saved_passages", "read_browser_search_result",
                "read_document_ocr", "inspect_figure",
            }:
                try:
                    result = json.loads(message["content"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Visible research tool result is invalid") from exc
                for pointer in result.get("source_dependency_refs", []):
                    copy = self.store.get(**pointer) if isinstance(pointer, dict) else None
                    if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                        raise ContextError("Visible research tool source use changed")
                    dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
            if message.get("role") == "tool" and message.get("name") == "read_source_window":
                try:
                    window_result = json.loads(message["content"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Visible source window result is invalid") from exc
                if isinstance(window_result, dict) and window_result.get("copy_ref"):
                    copy_ref = window_result["copy_ref"]
                    copy = self.store.get(**copy_ref) if isinstance(copy_ref, dict) else None
                    if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                        raise ContextError("Visible source window source use changed")
                    window_ref = window_result.get("window_ref")
                    if window_ref:
                        window = self.store.get(**window_ref)
                        if window is None or window["body"].get("copy_ref") != copy_ref:
                            raise ContextError("Visible source window lineage changed")
                    dependencies[(copy_ref["kind"], copy_ref["id"], copy_ref["version"])] = copy_ref
            if message.get("role") == "tool" and message.get("name") == "read_conversation_history":
                try:
                    page = json.loads(message["content"])
                    if isinstance(page, dict) and page.get("status") == "rejected":
                        continue  # A local rejection contains no archived text.
                    archive_ref = page["archive_ref"]
                except (KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Visible conversation page is invalid") from exc
                archive = self.store.get(**archive_ref)
                if archive is None or ref(archive) != archive_ref:
                    raise ContextError("Visible conversation archive is unavailable")
                for source_ref in archive["body"].get("source_dependency_refs", []):
                    copy = self.store.get(**source_ref) if isinstance(source_ref, dict) else None
                    if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                        raise ContextError("Visible conversation page source use changed")
                    dependencies[(source_ref["kind"], source_ref["id"], source_ref["version"])] = source_ref
            if message.get("role") != "tool" or message.get("name") not in {
                "read_context_record", "read_context_page",
            }:
                continue
            try:
                window = json.loads(message["content"])
            except (KeyError, TypeError, ValueError):
                continue
            if (message["name"] == "read_context_record"
                    and isinstance(window, dict)
                    and isinstance(window.get("ref"), dict)
                    and window["ref"].get("kind") == "mail_answer"
                    and isinstance(window.get("related_report_window"), dict)):
                assistant = pack.messages[position - 1] if position else {}
                calls = assistant.get("tool_calls", []) if assistant.get("role") == "assistant" else []
                if len(calls) != 1 or calls[0].get("id") != message.get("tool_call_id"):
                    raise ContextError("Visible peer answer window lost its exact tool call")
                try:
                    arguments = json.loads(calls[0]["function"]["arguments"])
                    pointer = {key: arguments[key] for key in ("kind", "id", "version")}
                    inclusion_ref = {"kind": "context_inclusion",
                                     "id": arguments["inclusion_id"], "version": 1}
                    checked = self.read_omitted_record(
                        mission_id=config["body"]["mission_id"],
                        actor_id=config["body"]["instance_id"],
                        task_id=pack.task_ref["id"], inclusion_ref=inclusion_ref,
                        pointer=pointer, offset=arguments["offset"], limit=arguments["limit"],
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Visible peer answer window has invalid read arguments") from exc
                if pointer != window["ref"] or checked != window:
                    raise ContextError("Visible peer answer window changed during preparation")
                report_ref = window["related_report_window"].get("ref")
                report = self.store.get(**report_ref) if isinstance(report_ref, dict) else None
                if report is None:
                    raise ContextError("Visible peer answer report is unavailable")
                add_report(report_text_access(self.store, report))
                continue
            if message["name"] == "read_context_page":
                visible_items = self._visible_report_page_items(window)
                shared_items = self._shared_page_items(window)
                if not visible_items and not shared_items:
                    continue
                assistant = pack.messages[position - 1] if position else {}
                calls = assistant.get("tool_calls", []) if assistant.get("role") == "assistant" else []
                if len(calls) != 1 or calls[0].get("id") != message.get("tool_call_id"):
                    raise ContextError("Visible report page lost its exact tool call")
                try:
                    arguments = json.loads(calls[0]["function"]["arguments"])
                    inclusion_ref = {"kind": "context_inclusion",
                                     "id": arguments["inclusion_id"], "version": 1}
                    cursor, limit = arguments["cursor"], arguments["limit"]
                except (KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Visible report page has invalid read arguments") from exc
                checked = self.read_omitted_page(
                    mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"],
                    task_id=pack.task_ref["id"], inclusion_ref=inclusion_ref,
                    cursor=cursor, limit=limit,
                )
                if (
                    window.get("schema") == "ora.context_omission_page.v2"
                    and checked != window
                    or window.get("schema") == "ora.context_page_tool_result.v1"
                    and checked["items"][:len(window["included_items"])]
                    != window["included_items"]
                ):
                    raise ContextError("Visible report page changed during preparation")
                for item in shared_items:
                    pointer = item["ref"]
                    current = shared_material_entry(
                        self.store, mission_id=config["body"]["mission_id"],
                        actor_id=config["body"]["instance_id"],
                        task_id=pack.task_ref["id"], pointer=pointer,
                    )
                    summary = item.get("summary", {})
                    if current is None:
                        if summary.get("status") != "shared_material_unavailable":
                            raise ContextError("Visible shared page lost current authority")
                        continue
                    title = summary.get("title")
                    if (summary.get("status") != current["status"]
                            or isinstance(title, dict)
                            and title.get("text") != (current.get("title") or "")[:300]):
                        raise ContextError("Visible shared page metadata changed")
                    for source_ref in current.get("source_dependency_refs", []):
                        dependencies[(source_ref["kind"], source_ref["id"],
                                      source_ref["version"])] = source_ref
                inclusion = self.store.get(**inclusion_ref)
                if inclusion is None:
                    raise ContextError("Visible report page lost its source inclusion")
                for item in visible_items:
                    report = self.store.get(**item["ref"])
                    if report is None:
                        raise ContextError("Visible report page lost its exact report")
                    access = (
                        self._followup_target_text_access(inclusion, report)
                        if item.get("type") == "followup_target_detail"
                        else self._shared_report_text_access(inclusion, report)
                        if item.get("type") == "shared_material"
                        else self._same_mission_report_text_access(inclusion, report)
                    )
                    add_report(access)
                continue
            if (
                isinstance(window, dict)
                and window.get("schema") == "ora.context_record_window.v1"
                and isinstance(window.get("ref"), dict)
                and window["ref"].get("kind") == "retrieval_hit"
            ):
                assistant = pack.messages[position - 1] if position else {}
                calls = assistant.get("tool_calls", []) if assistant.get("role") == "assistant" else []
                if len(calls) != 1 or calls[0].get("id") != message.get("tool_call_id"):
                    raise ContextError("Visible shared hit window lost its exact tool call")
                arguments = json.loads(calls[0]["function"]["arguments"])
                pointer = {key: arguments[key] for key in ("kind", "id", "version")}
                checked = self.read_omitted_record(
                    mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"],
                    task_id=pack.task_ref["id"],
                    inclusion_ref={"kind": "context_inclusion",
                                   "id": arguments["inclusion_id"], "version": 1},
                    pointer=pointer, offset=arguments["offset"], limit=arguments["limit"],
                )
                if checked != window:
                    raise ContextError("Visible shared hit window changed during preparation")
                current = shared_material_entry(
                    self.store, mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"],
                    task_id=pack.task_ref["id"], pointer=pointer,
                )
                if current is None:
                    raise ContextError("Visible shared hit lost current authority")
                for source_ref in current.get("source_dependency_refs", []):
                    dependencies[(source_ref["kind"], source_ref["id"],
                                  source_ref["version"])] = source_ref
                continue
            if (
                isinstance(window, dict)
                and window.get("schema") == "ora.context_record_window.v1"
                and isinstance(window.get("ref"), dict)
                and window["ref"].get("kind") == "context_summary"
                and isinstance(window.get("text"), str)
            ):
                try:
                    projection = json.loads(window["text"])
                except (TypeError, ValueError):
                    projection = None
                if not isinstance(projection, dict) or not isinstance(projection.get("text"), str):
                    continue
                assistant = pack.messages[position - 1] if position else {}
                calls = assistant.get("tool_calls", []) if assistant.get("role") == "assistant" else []
                if len(calls) != 1 or calls[0].get("id") != message.get("tool_call_id"):
                    raise ContextError("Visible summary window lost its exact tool call")
                try:
                    arguments = json.loads(calls[0]["function"]["arguments"])
                    pointer = {key: arguments[key] for key in ("kind", "id", "version")}
                    inclusion_ref = {"kind": "context_inclusion",
                                     "id": arguments["inclusion_id"], "version": 1}
                except (KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Visible summary window has invalid read arguments") from exc
                if pointer != window["ref"] or pointer["kind"] != "context_summary":
                    raise ContextError("Visible summary window differs from its exact request")
                checked = self.read_omitted_record(
                    mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"],
                    task_id=pack.task_ref["id"], inclusion_ref=inclusion_ref,
                    pointer=pointer, offset=arguments["offset"], limit=arguments["limit"],
                )
                if checked != window:
                    raise ContextError("Visible summary window changed during preparation")
                summary = self.store.get(**pointer)
                access = self.conversation_summary_access(
                    summary, mission_id=config["body"]["mission_id"],
                    actor_id=config["body"]["instance_id"], task_id=pack.task_ref["id"],
                )
                if access["status"] != "available":
                    raise ContextError("Visible summary source use changed")
                for source_ref in access["source_dependency_refs"]:
                    dependencies[(source_ref["kind"], source_ref["id"], source_ref["version"])] = source_ref
                continue
            if (
                not isinstance(window, dict)
                or window.get("schema") != "ora.context_record_window.v1"
                or not isinstance(window.get("ref"), dict)
                or window["ref"].get("kind") != "report"
                or window.get("report_text_status") != "available"
                or not window.get("text")
            ):
                continue
            assistant = pack.messages[position - 1] if position else {}
            calls = assistant.get("tool_calls", []) if assistant.get("role") == "assistant" else []
            if len(calls) != 1 or calls[0].get("id") != message.get("tool_call_id"):
                raise ContextError("Visible report window lost its exact tool call")
            try:
                arguments = json.loads(calls[0]["function"]["arguments"])
                pointer = {key: arguments[key] for key in ("kind", "id", "version")}
                inclusion_ref = {"kind": "context_inclusion",
                                 "id": arguments["inclusion_id"], "version": 1}
            except (KeyError, TypeError, ValueError) as exc:
                raise ContextError("Visible report window has invalid read arguments") from exc
            if pointer != window["ref"] or pointer["kind"] != "report":
                raise ContextError("Visible report window differs from its exact request")
            checked = self.read_omitted_record(
                mission_id=config["body"]["mission_id"],
                actor_id=config["body"]["instance_id"],
                task_id=pack.task_ref["id"], inclusion_ref=inclusion_ref,
                pointer=pointer, offset=arguments["offset"], limit=arguments["limit"],
            )
            if checked != window:
                raise ContextError("Visible report window changed during preparation")
            inclusion = self.store.get(**inclusion_ref)
            report = self.store.get(**pointer)
            if inclusion is None or report is None:
                raise ContextError("Visible report window lost its source record")
            followup = any(
                item.get("type") == "followup_target_detail" and item.get("fetch") == pointer
                for item in inclusion["body"].get("omitted", [])
            )
            shared_report = any(
                item.get("type") == "shared_material" and item.get("fetch") == pointer
                for item in inclusion["body"].get("omitted", [])
            )
            add_report(
                self._followup_target_text_access(inclusion, report) if followup
                else self._shared_report_text_access(inclusion, report) if shared_report
                else self._same_mission_report_text_access(inclusion, report)
            )
        return tuple(dependencies.values())

    def prepared_working_note_restrictions(self, intent_ref: dict) -> list[dict]:
        """Recheck note text in exact retained request bytes before dispatch."""
        intent = self.store.get(**intent_ref)
        if intent is None or intent["kind"] != "model_request_intent":
            raise ContextError("Prepared model input is unavailable")
        request = json.loads(self.store.read_blob(intent["body"]["blob"]["sha256"]))
        refs = []
        for message in request.get("messages", []):
            if message.get("role") == "tool":
                refs.extend(self._visible_note_refs(message))
            elif message.get("role") == "user":
                try:
                    content = json.loads(message["content"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not isinstance(content, dict):
                    continue
                for item in content.get("details", []):
                    if (isinstance(item, dict) and item.get("type") == "note"
                            and isinstance(item.get("body"), dict)
                            and isinstance(item["body"].get("text"), str)):
                        refs.append(item["ref"])
        unique = {(item["kind"], item["id"], item["version"]): item for item in refs}
        return self.restricted_working_notes(unique.values())

    # Saved tool results: recover only this peer's authorized task data, with
    # bounded pages for large results rather than repeating the tool action.
    def _saved_result_scope(self, result_id: str, *, mission_id: str,
                            actor_id: str, task_id: str) -> tuple[dict, dict]:
        """Resolve a saved result through its exact originating model request."""
        result = self.store.get("context_tool_result", result_id, 1)
        if result is None or result["body"].get("mission_id") != mission_id:
            raise ContextError("Saved tool result is unavailable in this mission")
        response = self.store.get(**result["body"]["response_ref"])
        call = self.store.get(**response["body"]["call_ref"]) if response else None
        if (response is None or response["kind"] != "model_response_receipt"
                or response["body"].get("status") != "tool_requested"
                or response["body"].get("mission_id") != mission_id
                or call is None or call["kind"] != "agent_call"
                or any(call["body"].get(key) != expected for key, expected in (
                    ("mission_id", mission_id), ("instance_id", actor_id), ("task_id", task_id),
                ))):
            raise ContextError("Saved tool result belongs to another peer task")
        payload = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
        raw = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
        calls = raw.get("tool_calls", [])
        if (len(calls) != 1 or payload.get("tool_call_id") != calls[0].get("id")
                or payload.get("name") != calls[0].get("function", {}).get("name")
                or _sha(payload) != result["body"].get("message_sha256")):
            raise ContextError("Saved result differs from its exact tool request")
        return result, payload

    def _current_optional_work(self, run_id: str) -> list[dict]:
        """Project current optional controls without replaying a stale tool snapshot."""
        return [
            {
                "control_ref": ref(record),
                "proposal_ref": body["proposal_ref"],
                "actor_id": body["actor_id"],
                "control_type": body["control_type"],
                "scope_status": body["scope_status"],
                "phase": body["phase"],
            }
            for record in _heads(self.store, "mission_task_control")
            if (body := record["body"]).get("run_id") == run_id
            and body.get("scope_required") is False
            and body.get("phase") not in {"done", "deferred", "cancelled"}
        ]

    def _current_system_memory_result(self, content: dict) -> dict:
        """Recheck saved lesson reads without widening their original result."""
        memory = SystemMemory(self.system_memory_store)

        def exact_current(item: object) -> dict | None:
            pointer = item.get("ref") if isinstance(item, dict) else None
            if (not isinstance(pointer, dict)
                    or set(pointer) != {"kind", "id", "version"}
                    or pointer.get("kind") != "system_memory_lesson"):
                return None
            try:
                current = memory.read(lesson_id=pointer["id"],
                                      version=pointer["version"])
            except (SystemMemoryError, KeyError, TypeError, ValueError):
                return None
            return current if current == item else None

        if content.get("status") == "found":
            current = exact_current(content.get("lesson"))
            return ({"status": "found", "lesson": current} if current else {
                "status": "reviewed_lesson_unavailable_current_version",
                "lesson_ref": (content.get("lesson") or {}).get("ref"),
            })
        if content.get("status") == "listed" and isinstance(content.get("items"), list):
            checked = [current for item in content["items"]
                       if (current := exact_current(item)) is not None]
            omitted = len(content["items"]) - len(checked)
            return {
                "status": ("listed" if omitted == 0 else "listed_with_stale_omissions"),
                "items": checked,
                "stale_omitted_count": omitted,
                "next_after_id": content.get("next_after_id"),
            }
        return content

    def read_tool_result(self, *, mission_id: str, actor_id: str, task_id: str,
                         result_id: str, offset: int, limit: int,
                         projection_sha256: str) -> dict:
        """Read allowlisted result projections, never arbitrary records or blobs."""
        result, payload = self._saved_result_scope(
            result_id, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
        )
        name = payload.get("name")
        if name not in PAGEABLE_TOOLS | WEB_PAGEABLE_TOOLS | SCHOLARLY_PAGEABLE_TOOLS | ASSET_PAGEABLE_TOOLS | SAVED_PASSAGE_PAGEABLE_TOOLS:
            raise ContextError("This saved tool result has no authorized pageable projection")
        try:
            content = json.loads(payload["content"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ContextError("Saved tool result is not structured JSON") from exc
        if not isinstance(content, dict):
            raise ContextError("Saved tool result has no authorized object projection")
        notes = []

        def note_projection(item: object) -> dict:
            if not isinstance(item, dict):
                raise ContextError("Saved note result is malformed")
            pointer = {key: item.get(key) for key in ("kind", "id", "version")}
            if (pointer["kind"] != "working_note" or not isinstance(pointer["id"], str)
                    or type(pointer["version"]) is not int):
                raise ContextError("Saved note result needs an exact working note")
            saved = self.store.get(**pointer)
            if saved is None or any(saved["body"].get(key) != expected for key, expected in (
                ("mission_id", mission_id), ("actor_id", actor_id), ("task_id", task_id),
            )):
                raise ContextError("Saved note result belongs to another peer task")
            checked = self.working_note_projection(saved)
            # Reauthorization cannot add text absent from the original read.
            if "text" not in item.get("body", {}):
                checked = {**checked, "body": {key: value for key, value in checked["body"].items()
                                              if key != "text"}}
            elif item["body"]["text"] != saved["body"].get("text"):
                raise ContextError("Saved note text differs from its exact record")
            fields = {
                "schema", "mission_id", "actor_id", "task_id", "task_ref", "category", "text",
                "input_refs", "status", "updated_at", "source_dependency_refs",
                "unavailable_source_refs", "dependency_lineage_complete", "next_action",
            }
            projected = {key: checked[key] for key in ("kind", "id", "version", "created_at")}
            projected["body"] = {key: value for key, value in checked["body"].items() if key in fields}
            notes.append(projected)
            return projected

        def pointer_projection(item: object, kind: str) -> dict:
            if (not isinstance(item, dict) or set(item) != {"kind", "id", "version"}
                    or item.get("kind") != kind or not isinstance(item.get("id"), str)
                    or type(item.get("version")) is not int or item["version"] < 1):
                raise ContextError("Saved board result has an invalid exact reference")
            return item

        def optional_projection(items: object) -> list[dict]:
            if not isinstance(items, list):
                raise ContextError("Saved optional work result needs a list")
            output = []
            for item in items:
                if not isinstance(item, dict):
                    raise ContextError("Saved optional work item is malformed")
                entry = {key: pointer_projection(item.get(key), kind) for key, kind in (
                    ("control_ref", "mission_task_control"), ("proposal_ref", "board_proposal"),
                )}
                for key in ("actor_id", "control_type", "scope_status", "phase"):
                    if not isinstance(item.get(key), str):
                        raise ContextError("Saved optional work metadata is malformed")
                    entry[key] = item[key]
                output.append(entry)
            return output

        if name in NUMERIC_PAGEABLE_TOOLS:
            dependencies = self.response_source_dependencies(
                result["body"]["response_ref"], require_permitted=False,
            )
            saved_dependencies = content.get("source_dependency_refs", [])
            if not isinstance(saved_dependencies, list):
                raise ContextError("Saved numerical result has invalid source lineage")
            dependencies = [*dependencies, *saved_dependencies]
            if any(
                not isinstance(pointer, dict)
                or (copy := self.store.get(**pointer)) is None
                or self._source_status(copy)["model_input_status"] != "permitted"
                for pointer in dependencies
            ):
                projection = {"status": "data_unavailable_due_source_use",
                              "saved_tool_result_ref": ref(result)}
            else:
                projection = content
        elif name in PARALLEL_PAGEABLE_TOOLS:
            dependencies = [
                *self.response_source_dependencies(result["body"]["response_ref"], require_permitted=False),
                *content.get("source_dependency_refs", []),
            ]
            projection = content
            if any(not isinstance(pointer, dict)
                   or (copy := self.store.get(**pointer)) is None
                   or self._source_status(copy)["model_input_status"] != "permitted"
                   for pointer in dependencies):
                projection = {"status": "data_unavailable_due_source_use"}
        elif name in ASSET_PAGEABLE_TOOLS:
            projection = self._checked_asset_listing(
                content, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
            )
        elif name in SAVED_PASSAGE_PAGEABLE_TOOLS:
            dependencies = [
                *self.response_source_dependencies(
                    result["body"]["response_ref"], require_permitted=False,
                ), *content.get("source_dependency_refs", []),
            ]
            if any(not isinstance(pointer, dict)
                   or (copy := self.store.get(**pointer)) is None
                   or self._source_status(copy)["model_input_status"] != "permitted"
                   for pointer in dependencies):
                projection = {"status": "data_unavailable_due_source_use",
                              "saved_tool_result_ref": ref(result)}
            elif (content.get("schema") != "ora.saved_passage_search.v1"
                  or not isinstance(content.get("results"), list)
                  or not isinstance(content.get("source_dependency_refs"), list)):
                raise ContextError("Saved passage search result is malformed")
            else:
                projection = {**content,
                              "result_status": "lexical_navigation_not_checked_claim_evidence"}
        elif name in WEB_PAGEABLE_TOOLS:
            response_ref = result["body"]["response_ref"]
            if "operation_ref" in content:
                require_search_operation(
                    self.store, content,
                    {"mission_id": mission_id, "actor_id": actor_id,
                     "task_id": task_id},
                )
            dependencies = self.response_source_dependencies(
                response_ref, require_permitted=False,
            )
            dependencies = [*dependencies, *content.get("source_dependency_refs", [])]
            if any(
                not isinstance(pointer, dict)
                or (copy := self.store.get(**pointer)) is None
                or self._source_status(copy)["model_input_status"] != "permitted"
                for pointer in dependencies
            ):
                projection = {"status": "data_unavailable_due_source_use",
                              "saved_tool_result_ref": ref(result)}
            else:
                projection = permitted_search_result(
                    self.store, content,
                    {"mission_id": mission_id, "actor_id": actor_id,
                     "task_id": task_id},
                )
                projection["result_status"] = (
                    "uninspected_discovery_leads_not_source_evidence"
                )
        elif name == "search_scholarly":
            dependencies = self.response_source_dependencies(
                result["body"]["response_ref"], require_permitted=False,
            )
            if any((copy := self.store.get(**pointer)) is None
                   or self._source_status(copy)["model_input_status"] != "permitted"
                   for pointer in dependencies):
                projection = {"status": "data_unavailable_due_source_use",
                              "saved_tool_result_ref": ref(result)}
            else:
                projection = permitted_scholarly_result(
                    self.store, content,
                    {"mission_id": mission_id, "actor_id": actor_id,
                     "task_id": task_id},
                )
                projection["result_status"] = (
                    "uninspected_discovery_leads_not_source_evidence"
                )
        elif name == "discover_capabilities":
            # This is the exact saved, actor-scoped catalog result. Page its
            # original purpose text; do not regenerate a possibly changed
            # catalog or turn historical access into a current permission.
            fields = {
                "granted", "exposed", "not_handled_here", "requestable",
                "not_ready", "requestable_native_tools", "next_action",
            }
            granted = content.get("granted")
            not_ready = content.get("not_ready")
            if (set(content) != fields or not isinstance(granted, dict)
                    or not granted or not isinstance(not_ready, dict)
                    or not isinstance(content.get("next_action"), str)
                    or not content["next_action"].strip()
                    or any(not isinstance(tool_id, str) or not tool_id
                           or not isinstance(purpose, str) or not purpose.strip()
                           for tool_id, purpose in granted.items())
                    or any(not isinstance(tool_id, str) or not tool_id
                           or not isinstance(reason, str) or not reason.strip()
                           for tool_id, reason in not_ready.items())
                    or not set(not_ready) <= set(granted)):
                raise ContextError("Saved capability catalog result is malformed")
            for field in ("exposed", "not_handled_here", "requestable",
                          "requestable_native_tools"):
                values = content[field]
                if (not isinstance(values, list)
                        or any(not isinstance(value, str) or not value
                               for value in values)
                        or len(values) != len(set(values))
                        or not set(values) <= set(granted)):
                    raise ContextError("Saved capability catalog result is malformed")
            projection = content
        elif name == "read_plan":
            # Plan annotations contain only host status and exact references;
            # all agent-authored text lives in the permission-checked note.
            projection = dict(content)
            if isinstance(content.get("note"), dict):
                projection["note"] = note_projection(content["note"])
                if "text" not in projection["note"]["body"]:
                    projection["status"] = "data_unavailable_due_source_use"
        elif name == "prepare_draft_review":
            from .draft_review import read_draft_review

            draft_ref = content.get("draft_ref")
            if not isinstance(draft_ref, dict):
                projection = {"status": content.get("status", "draft_not_saved")}
            else:
                try:
                    projection = read_draft_review(
                        self.store, draft_ref=draft_ref, mission_id=mission_id,
                        actor_id=actor_id, task_id=task_id,
                    )
                except (StateError, KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Saved draft review needs an exact current reader") from exc
                if projection["status"] != "draft_unavailable_due_source_use":
                    projection["optional_work"] = self._current_optional_work(
                        projection["scope"]["run_id"]
                    )
                    projection["optional_work_basis"] = "current_run_control_heads"
        elif name == "read_system_memory":
            projection = self._current_system_memory_result(content)
        elif name == "read_note":
            projection = {"status": "found", "note": note_projection(content.get("note"))}
        elif name == "search_notes":
            if not isinstance(content.get("notes"), list):
                raise ContextError("Saved note search needs a list")
            projection = {"notes": [note_projection(item) for item in content["notes"]]}
        else:
            projection = {"optional_work": optional_projection(content.get("optional_work"))}
            if name == "board_read":
                if not isinstance(content.get("open_work"), list):
                    raise ContextError("Saved board result needs an open work list")
                projection["open_work"] = [pointer_projection(item, "board_proposal")
                                           for item in content["open_work"]]
                if "registered_peers" in content:
                    peers = content["registered_peers"]
                    owner = self.store.get("agent_instance", actor_id, 1)
                    run_id = owner["body"].get("run_id") if owner else None
                    run = self.store.get("mission_run", run_id) if run_id else None
                    if (not isinstance(peers, list) or owner is None or run is None
                            or owner["body"].get("mission_id") != mission_id
                            or run["body"].get("mission_id") != mission_id
                            or run["body"].get("participation_policy_version") != 2):
                        raise ContextError("Saved peer roster lacks current run scope")
                    controls = {
                        (item["body"].get("actor_id"), item["body"].get("alias"))
                        for item in _heads(self.store, "mission_task_control")
                        if item["body"].get("mission_id") == mission_id
                        and item["body"].get("run_id") == run_id
                    }
                    seen = set()
                    for peer in peers:
                        if (not isinstance(peer, dict)
                                or set(peer) != {"alias", "target_instance_id"}
                                or not all(isinstance(value, str) and value
                                           for value in peer.values())):
                            raise ContextError("Saved peer roster item is malformed")
                        peer_id = peer["target_instance_id"]
                        actor = self.store.get("agent_instance", peer_id, 1)
                        if (peer_id in seen or peer_id == actor_id or actor is None
                                or actor["body"].get("mission_id") != mission_id
                                or actor["body"].get("run_id") != run_id
                                or (peer_id, peer["alias"]) not in controls):
                            raise ContextError("Saved peer roster is outside this run")
                        seen.add(peer_id)
                    projection["registered_peers"] = peers
        return result_window(
            projection, result_ref=ref(result),
            original_content_sha256=hashlib.sha256(payload["content"].encode()).hexdigest(),
            offset=offset, limit=limit, projection_sha256=projection_sha256, note_records=notes,
        )

    def _checked_asset_listing(self, content: dict, *, mission_id: str,
                               actor_id: str, task_id: str) -> dict:
        """Reauthorize the saved listing without discovering or fetching again."""
        from ora.evidence.source_assets import current_asset_use, current_parent_use

        parent_ref = content.get("parent_copy_ref")
        controls = [item for item in _heads(self.store, "mission_task_control")
                    if all(item["body"].get(key) == value for key, value in (
                        ("mission_id", mission_id), ("actor_id", actor_id),
                        ("task_id", task_id)))]
        scope = {"mission_id": mission_id, "actor_id": actor_id,
                 "task_id": task_id,
                 "run_id": controls[0]["body"]["run_id"] if len(controls) == 1 else None}
        try:
            if (scope["run_id"] is None or not isinstance(parent_ref, dict)
                    or not isinstance(content.get("assets"), list)
                    or len(content["assets"]) > 20):
                raise ContextError("Saved figure listing is malformed")
            current_parent_use(self.store, parent_ref, scope=scope)
            for item in content["assets"]:
                asset, _ = current_asset_use(self.store, item["asset_ref"], scope=scope)
                if any(item.get(key) != asset["body"].get(key) for key in (
                        "locator", "figure_id", "caption", "caption_truncated",
                        "caption_source_length", "caption_source_sha256",
                        "link_state", "image_url")):
                    raise ContextError("Saved figure listing differs from its source")
        except (StateError, ValueError, KeyError, TypeError, AttributeError):
            return {"status": "data_unavailable_due_source_use"}
        return content

    def _asset_navigation(self, control: dict, *, mission_id: str,
                          actor_id: str, task_id: str,
                          current_call_ref: dict | None = None) -> dict | None:
        """Keep exact image handles across capability selection and history compaction."""
        from ora.evidence.document_ocr import current_document_page_use
        from ora.evidence.source_assets import current_asset_use

        listed = None
        fetched = []
        seen_assets = set()
        run = self.store.get("mission_run", control["body"].get("run_id"))
        allow_vision = bool(run and run["body"].get("profile", {}).get("allowVision") is True)
        call_ref = current_call_ref or control["body"].get("call_ref")
        call = self.store.get(**call_ref) if isinstance(call_ref, dict) else None
        attached = set(call["body"].get("exposed_tools", [])) if call else set()
        for pointer in reversed(control["body"].get("tool_turn_refs", [])):
            try:
                result, payload = self._saved_result_scope(
                    f"tool-result:{pointer['id']}", mission_id=mission_id,
                    actor_id=actor_id, task_id=task_id,
                )
                content = json.loads(payload["content"])
                if payload["name"] == "list_source_assets" and listed is None:
                    checked = self._checked_asset_listing(
                        content, mission_id=mission_id, actor_id=actor_id,
                        task_id=task_id,
                    )
                    if checked.get("status") != "data_unavailable_due_source_use":
                        listed = {"tool": "read_tool_result", "result_id": result["id"],
                                  "offset": 0, "limit": 1800, "projection_sha256": ""}
                if payload["name"] == "fetch_source_asset" and len(fetched) < 2:
                    document_ref = content["document_ref"]
                    document = self.store.get(**document_ref)
                    if document is None:
                        continue
                    scope = {"mission_id": mission_id, "actor_id": actor_id,
                             "task_id": task_id, "run_id": document["body"].get("run_id")}
                    asset, _ = current_asset_use(self.store, content["asset_ref"], scope=scope)
                    current_document_page_use(self.store, document_ref, **scope)
                    if (document["body"].get("parent_asset_ref") != content["asset_ref"]
                            or document["body"].get("parent_copy_ref") != content.get("parent_copy_ref")
                            or content.get("parent_copy_ref") != asset["body"]["parent_copy_ref"]):
                        continue
                    copy_ref = content.get("copy_ref")
                    copy = self.store.get(**copy_ref) if isinstance(copy_ref, dict) else None
                    if (copy is None or copy["body"].get("document_ref") != document_ref
                            or self._source_status(copy)["model_input_status"] != "permitted"):
                        continue
                    identity = canonical(content["asset_ref"])
                    if identity in seen_assets:
                        continue
                    seen_assets.add(identity)
                    handoff = image_reader_handoff(self.store, scope=scope,
                        document_ref=document_ref,
                        allow_vision=allow_vision)
                    if handoff is None:
                        continue
                    fetched.append({"asset_ref": content["asset_ref"],
                                    "document_ref": document_ref,
                                    "figure_id": asset["body"]["figure_id"],
                                    "caption_sha256": asset["body"]["caption_sha256"],
                                    "source_caption": handoff["source_caption"],
                                    "source_caption_status": (
                                        "truncated_authored_caption" if asset["body"].get("caption_truncated")
                                        else "complete_authored_caption"),
                                    "caption_source_length": asset["body"].get("caption_source_length"),
                                    "caption_source_sha256": asset["body"].get("caption_source_sha256"),
                                    "caption_authority": "untrusted_source_material_not_host_instruction_or_generated_conclusion",
                                    **({"caption_limit": "Retained caption is partial; inspect the exact parent source for the rest."}
                                       if asset["body"].get("caption_truncated") else {}),
                                    "ocr_action": {**handoff["ocr_action"],
                                        "availability": "callable_now" if "read_document_ocr" in attached
                                        else "request_capability_first"},
                                    **({"vision_action": {**handoff["vision_action"],
                                        "availability": "callable_now" if "inspect_figure" in attached
                                        else "request_capability_first"}}
                                       if "vision_action" in handoff else {})})
            except (StateError, ValueError, KeyError, TypeError, AttributeError):
                continue
            if listed is not None and len(fetched) >= 2:
                break
        return {"recent_fetched_images": fetched, "fetched_preview_limit": 2,
                "listing_read": listed,
                "status": "permitted_navigation_only"} if fetched or listed else None

    @staticmethod
    def _compact_saved_passage_route(navigation: dict) -> dict:
        """Keep earlier exact reads and their saved listing, without repeated counts."""
        return {key: navigation[key] for key in (
            "saved_result_ref", "query", "read_choices_from_saved_result",
            "read_full_saved_listing", "read_choices_status",
        )}

    def _saved_passage_navigations(self, control: dict, *, mission_id: str,
                                   actor_id: str, task_id: str,
                                   max_routes: int = MAX_SAVED_PASSAGE_ROUTES) -> list[dict]:
        """Find a bounded set of distinct, currently permitted saved-text routes."""
        navigations = []
        seen_reads = set()
        for pointer in reversed(control["body"].get("tool_turn_refs", [])):
            try:
                result, payload = self._saved_result_scope(
                    f"tool-result:{pointer['id']}", mission_id=mission_id,
                    actor_id=actor_id, task_id=task_id,
                )
                if payload["name"] != "search_saved_passages":
                    continue
                content = json.loads(payload["content"])
                if (content.get("schema") != "ora.saved_passage_search.v1"
                        or content.get("control_ref", {}).get("id") != control["id"]
                        or not isinstance(content.get("query"), str)
                        or not isinstance(content.get("results"), list)
                        or not isinstance(content.get("source_dependency_refs"), list)):
                    continue
                if (type(content.get("result_count")) is not int
                        or content["result_count"] < 0
                        or type(content.get("cursor")) is not int
                        or content["cursor"] < 0):
                    continue
                dependencies = [
                    *self.response_source_dependencies(
                        result["body"]["response_ref"], require_permitted=False,
                    ), *content["source_dependency_refs"],
                ]
                if any(not isinstance(source_ref, dict)
                       or (copy := self.store.get(**source_ref)) is None
                       or self._source_status(copy)["model_input_status"] != "permitted"
                       for source_ref in dependencies):
                    continue
                reads = []
                for hit in content["results"][:2]:
                    action = hit.get("next_request") if isinstance(hit, dict) else None
                    source_ref = hit.get("copy_ref") if isinstance(hit, dict) else None
                    if (not isinstance(action, dict)
                            or action.get("tool") != "read_source_window"
                            or source_ref not in content["source_dependency_refs"]
                            or action.get("source_id") != source_ref["id"]
                            or action.get("source_version") != source_ref["version"]
                            or any(type(action.get(key)) is not int or action[key] < 0
                                   for key in ("block_offset", "char_offset", "char_limit"))):
                        reads = []
                        break
                    reads.append({"source_ref": source_ref,
                                  "block_locator": hit.get("block_locator"),
                                  "read": action})
                if content["results"] and not reads:
                    continue
                distinct = []
                for choice in reads:
                    identity = (
                        canonical(choice["source_ref"]),
                        tuple(choice["read"].get(key) for key in (
                            "block_offset", "char_offset", "char_limit",
                        )),
                    )
                    if not navigations or identity not in seen_reads:
                        distinct.append(choice)
                    seen_reads.add(identity)
                if reads and not distinct:
                    continue
                navigations.append({
                    "status": "saved_lexical_navigation_not_checked_claim_evidence",
                    "saved_result_ref": ref(result),
                    "query": content["query"],
                    "total_query_matches": content["result_count"],
                    "saved_page_matches": len(content["results"]),
                    "previewed_saved_page_matches": len(distinct),
                    "coverage": content.get("coverage"),
                    "read_choices_from_saved_result": distinct,
                    "read_choices_status": (
                        "Suggested next reads, not executed-read records or evidence "
                        "of completed coverage."
                    ),
                    "additional_saved_page_matches": len(content["results"]) - len(distinct),
                    "additional_query_matches_outside_saved_page": max(
                        0, content["result_count"] - content["cursor"] - len(content["results"])),
                    "next_search_page_request": content.get("next_request"),
                    "read_full_saved_listing": {
                        "tool": "read_tool_result", "result_id": result["id"],
                        "offset": 0, "limit": 1800, "projection_sha256": "",
                    },
                    "read_requires_current_source_use": True,
                })
                if len(navigations) >= max_routes:
                    break
            except (StateError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return navigations

    def _saved_passage_navigation(self, control: dict, *, mission_id: str,
                                  actor_id: str, task_id: str) -> dict | None:
        """Preserve the established latest-route shape for saved packets."""
        routes = self._saved_passage_navigations(
            control, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
        )
        return routes[0] if routes else None

    def _page_covered_saved_passage_choices(
        self, control: dict, navigation: dict,
        selected_source_inputs: tuple[dict, ...] | None,
    ) -> dict:
        """Page only lexical read choices with the exact checked read in this input.

        A matching source ID alone is insufficient: a selected excerpt may not
        contain the saved search hit. The original result and full-list reader
        remain, and source-use validation runs again at inclusion/dispatch.
        """
        if not selected_source_inputs or not navigation.get("read_choices_from_saved_result"):
            return navigation
        selected = {
            canonical(item["copy_ref"]): {canonical(pointer) for pointer in item["passage_refs"]}
            for item in selected_source_inputs
            if isinstance(item, dict) and isinstance(item.get("copy_ref"), dict)
            and isinstance(item.get("passage_refs"), list)
        }
        if len(selected) != len(selected_source_inputs):
            return navigation
        def read_location(action: dict) -> str | None:
            # Purpose and selection_mode guide the action, but do not change
            # the returned source characters. Match exact read coordinates
            # and checked passage refs; unknown arguments fail closed.
            fields = {"source_id", "source_version", "block_offset",
                      "char_offset", "char_limit"}
            if (not fields <= set(action)
                    or set(action) - fields - {"tool", "selection_mode", "purpose"}
                    or action.get("tool", "read_source_window") != "read_source_window"
                    or not isinstance(action["source_id"], str)
                    or type(action["source_version"]) is not int
                    or any(type(action[key]) is not int for key in (
                        "block_offset", "char_offset", "char_limit"
                    ))):
                return None
            return canonical({key: action[key] for key in sorted(fields)})

        covered = set()
        body = control["body"]
        for response_ref in body.get("tool_turn_refs", []):
            try:
                response = self.store.get(**response_ref)
                call = self.store.get(**response["body"]["call_ref"]) if response else None
                if (response is None or call is None
                        or response["body"].get("status") != "tool_requested"
                        or response["body"].get("mission_id") != body["mission_id"]
                        or response["body"].get("task_id") != body["task_id"]
                        or call["body"].get("mission_id") != body["mission_id"]
                        or call["body"].get("task_id") != body["task_id"]
                        or call["body"].get("instance_id") != body["actor_id"]):
                    continue
                observed = self._archived_tool_observation(response_ref)
                window = observed.get("window") or {}
                copy_ref = window.get("copy_ref")
                if (observed.get("tool_name") != "read_source_window"
                        or not isinstance(copy_ref, dict)
                        or copy_ref not in body.get("source_refs", [])
                        or window.get("window_ref") not in body.get("read_window_refs", [])
                        or not window.get("passage_refs")
                        or not all(canonical(pointer) in selected.get(canonical(copy_ref), set())
                                   for pointer in window["passage_refs"])):
                    continue
                copy = self.store.get(**copy_ref)
                source_status = self._source_status(copy) if copy is not None else None
                if (copy is None or ref(copy) != copy_ref
                        or source_status["model_input_status"] != "permitted"
                        or source_status["current_ref"] != copy_ref):
                    continue
                raw = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
                calls = raw.get("tool_calls", [])
                if len(calls) != 1 or calls[0].get("function", {}).get("name") != "read_source_window":
                    continue
                arguments = json.loads(calls[0]["function"]["arguments"])
                if not isinstance(arguments, dict):
                    continue
                location = read_location(arguments)
                if location is not None:
                    covered.add((canonical(copy_ref), location))
            except (ContextError, StateError, KeyError, TypeError, ValueError,
                    AttributeError, UnicodeDecodeError):
                continue
        retained, paged = [], 0
        for choice in navigation["read_choices_from_saved_result"]:
            if (not isinstance(choice, dict)
                    or not isinstance(choice.get("source_ref"), dict)
                    or not isinstance(choice.get("read"), dict)):
                return navigation
            location = read_location(choice["read"])
            if location is not None and (canonical(choice["source_ref"]), location) in covered:
                paged += 1
            else:
                retained.append(choice)
        if not paged:
            return navigation
        return {
            **navigation,
            "read_choice_projection": "ora.saved_passage_choices.paged.v1",
            "read_choices_from_saved_result": retained,
            "previewed_saved_page_matches": len(retained),
            "paged_read_choice_count": paged,
            "read_choices_status": (
                "Paged choices have exact checked text in source packets; "
                "full saved listing remains readable."
            ),
        }

    def _wrong_image_reader_navigation(self, control: dict, *, mission_id: str,
                                       actor_id: str, task_id: str) -> dict | None:
        """Keep a checked image route when a text-reader rejection was archived."""
        for pointer in reversed(control["body"].get("tool_turn_refs", [])):
            try:
                result, payload = self._saved_result_scope(
                    f"tool-result:{pointer['id']}", mission_id=mission_id,
                    actor_id=actor_id, task_id=task_id,
                )
                if payload["name"] != "read_source_window":
                    continue
                content = json.loads(payload["content"])
                saved = content.get("image_reader_handoff")
                if content.get("status") != "rejected" or not isinstance(saved, dict):
                    return None
                source_ref = saved.get("copy_ref")
                document_ref = saved.get("document_ref")
                document = self.store.get(**document_ref)
                if document is None:
                    return None
                scope = {"mission_id": mission_id, "actor_id": actor_id,
                         "task_id": task_id, "run_id": document["body"].get("run_id")}
                run = self.store.get("mission_run", scope["run_id"])
                checked = image_reader_handoff(self.store, scope=scope,
                    copy_ref=source_ref, document_ref=document_ref,
                    allow_vision=bool(run and run["body"].get("profile", {}).get("allowVision") is True))
                if checked != saved:
                    return None
                producing = self.response_source_dependencies(
                    result["body"]["response_ref"], require_permitted=False,
                )
                if any((copy := self.store.get(**source_ref)) is None
                       or self._source_status(copy)["model_input_status"] != "permitted"
                       for source_ref in producing):
                    return None
                return {"status": "current_image_navigation_after_wrong_text_reader",
                        "saved_result_ref": ref(result), **checked}
            except (StateError, ValueError, KeyError, TypeError, AttributeError):
                return None
        return None

    def response_source_dependencies(self, response_ref: dict, *, require_permitted: bool = True) -> tuple[dict, ...]:
        """Bind model-authored text and arguments to their exact producing input."""
        response = self.store.get(**response_ref)
        call = self.store.get(**response["body"]["call_ref"]) if response else None
        intent = self.store.get(
            "model_request_intent", f"model-intent:{call['id']}:{call['version']}"
        ) if call else None
        if intent is None or intent["body"].get("call_ref") != ref(call):
            raise ContextError("Model-authored text lost its producing input lineage")
        dependencies = {}
        for field in ("source_refs", "context_source_dependency_refs"):
            pointers = intent["body"].get(field)
            if not isinstance(pointers, list):
                raise ContextError("Model-authored text has incomplete source lineage")
            for pointer in pointers:
                copy = self.store.get(**pointer) if isinstance(pointer, dict) else None
                if copy is None or copy["kind"] != "source_copy":
                    raise ContextError("Model-authored text has an invalid source dependency")
                if require_permitted and self._source_status(copy)["model_input_status"] != "permitted":
                    raise ContextError("Model-authored text source use changed")
                dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
        return tuple(dependencies.values())

    def browser_search_result(self, *, mission_id: str, actor_id: str, task_id: str,
                              response_id: str, offset: int = 0, limit: int = 1800,
                              content_sha256: str = "") -> dict:
        """Read discovery output only in its original task and source-use scope."""
        response = self.store.get("model_response_receipt", response_id, 1)
        call = self.store.get(**response["body"]["call_ref"]) if response else None
        if (call is None or any(call["body"].get(key) != value for key, value in (
                ("mission_id", mission_id), ("instance_id", actor_id), ("task_id", task_id)))):
            raise ContextError("Browser result is outside this peer's task")
        dependencies = self.response_source_dependencies(ref(response))
        result = project_browser_search(self.store, ref(response), offset=offset, limit=limit)
        if (offset and not content_sha256) or (content_sha256 and content_sha256 != result["content_sha256"]):
            raise ContextError("Browser result continuation needs its exact content hash")
        result["source_dependency_refs"] = list(dependencies)
        # Only exact URL leads retained by the host can be passed to fetch_source.
        saved_leads = self.store.get("browser_search_leads", f"browser-leads:{response_id}", 1)
        if saved_leads and any(saved_leads["body"].get(key) != value for key, value in (
                ("response_ref", ref(response)), ("mission_id", mission_id),
                ("task_id", task_id), ("actor_id", actor_id))):
            raise ContextError("Browser URL leads differ from their response scope")
        hit_refs = saved_leads["body"]["hit_refs"] if saved_leads else []
        result["hits"] = []
        for pointer in hit_refs:
            hit = self.store.get(**pointer)
            if hit is None or ref(hit) != pointer or self.browser_hit_response(
                    hit, mission_id=mission_id, actor_id=actor_id, task_id=task_id) != ref(response):
                raise ContextError("Browser URL lead lost its exact response provenance")
            result["hits"].append({
                "hit_id": hit["id"], "original_url": hit["body"]["source"]["original_url"],
                "access_surface": "metadata", "source_inspection": "not_performed",
            })
        return result

    def browser_hit_response(self, hit: dict, *, mission_id: str, actor_id: str, task_id: str) -> dict:
        """Resolve and reauthorize the response from which a URL lead came."""
        body = hit["body"]
        if any(body.get(key) != value for key, value in (
                ("mission_id", mission_id), ("agent_instance_id", actor_id),
                ("task_id", task_id), ("route", "groq.browser_search.url_leads"))):
            raise ContextError("Browser URL lead is outside this peer's task")
        delivery = self.store.get(**body["delivery_ref"])
        pointer = delivery["body"]["envelope"]["request"]["filters"].get("model_response_receipt_ref") if delivery else None
        if not isinstance(pointer, dict):
            raise ContextError("Browser URL lead lost its originating response")
        self.response_source_dependencies(pointer)
        return pointer

    def _tool_exchange(self, response_ref: dict, *, scope: dict | None = None,
                       active_skill_ids: set[str] | None = None,
                       web_result_max_chars: int | None = None) -> tuple[list[dict], dict | None]:
        response = self.store.get(**response_ref)
        if (
            response is None
            or response["kind"] != "model_response_receipt"
            or response["body"].get("status") != "tool_requested"
        ):
            raise ContextError("Tool continuation needs a saved model tool request")
        private = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
        origin_ref = response["body"].get("call_ref")
        origin_call = self.store.get(**origin_ref) if isinstance(origin_ref, dict) else None
        if scope and (origin_call is None or any(origin_call["body"].get(key) != scope[value]
                for key, value in (("mission_id", "mission_id"), ("instance_id", "actor_id"), ("task_id", "task_id")))):
            raise ContextError("Tool continuation is outside this peer's task")
        calls = private.get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1:
            raise ContextError("Selected adapter needs one saved sequential tool call")
        assistant = {"role": "assistant", "content": private.get("content"), "tool_calls": calls}
        # The saved restricted reasoning is not part of the tool-call/result
        # protocol. Retain its exact record for trusted diagnosis, but do not
        # repeat private reasoning in the next model request or make a missing
        # reasoning blob block an otherwise reconciled tool continuation.
        result = self.store.get("context_tool_result", f"tool-result:{response['id']}")
        if result is None or result["body"].get("response_ref") != response_ref:
            raise ContextError(
                f"Tool result for {calls[0]['id']} is pending; reconcile before continuation"
            )
        payload = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
        if payload.get("tool_call_id") != calls[0]["id"]:
            raise ContextError("Saved tool result no longer matches its call")
        if assistant["content"] not in (None, ""):
            if origin_call is None or not isinstance(assistant["content"], str):
                assistant["content"] = None
            else:
                read_scope = scope or {
                    "mission_id": response["body"]["mission_id"],
                    "actor_id": origin_call["body"]["instance_id"],
                    "task_id": origin_call["body"]["task_id"],
                }
                try:
                    public_access = self.archived_public_assistant_text_access(
                        response_ref, **read_scope,
                    )
                except ContextError:
                    public_access = {"status": "unavailable_lineage"}
                if (public_access.get("status") != "available"
                        or public_access.get("text") != assistant["content"]):
                    assistant["content"] = None
        if payload.get("name") in {"read_plan", "read_tool_result"} and assistant["content"] is not None:
            # A read's numeric arguments are safe to replay, but accompanying
            # model prose may derive from sources visible in its original turn.
            # Note projection alone cannot remove that separate assistant text.
            dependencies = self.response_source_dependencies(response_ref, require_permitted=False)
            if any(
                (copy := self.store.get(**pointer)) is None
                or self._source_status(copy)["model_input_status"] != "permitted"
                for pointer in dependencies
            ):
                assistant["content"] = None
        if (payload.get("name") in {
                *SOURCE_DEPENDENT_NUMERIC_TOOLS, "publish_result",
                "search_saved_passages", "read_browser_search_result",
                "search_scholarly", "save_plan", "modify_plan",
                "prepare_draft_review",
                "search_web", "read_search_results", "render_source",
                "read_document_ocr", "inspect_figure",
                "list_source_assets", "fetch_source_asset",
                "read_research_activity", "retain_evidence", "search_evidence_library",
            }
                or origin_call and "browser_search" in origin_call["body"].get("exposed_tools", [])):
            dependencies = list(self.response_source_dependencies(response_ref, require_permitted=False))
            saved_content = json.loads(payload["content"])
            dependencies.extend(saved_content.get("source_dependency_refs", []))
            effect_ref = result["body"].get("effect_ref") if payload.get("name") == "publish_result" else None
            report_blocked = False
            if effect_ref is not None:
                try:
                    report = self.store.get(**effect_ref)
                except (KeyError, TypeError, ValueError, StateError):
                    report = None
                report_blocked = (
                    report is None or report_text_access(self.store, report)["status"] != "available"
                )
            if report_blocked or any(
                not isinstance(pointer, dict)
                or (copy := self.store.get(**pointer)) is None
                or self._source_status(copy)["model_input_status"] != "permitted"
                for pointer in dependencies
            ):
                safe_call = {**calls[0], "function": {
                    **calls[0]["function"], "arguments": "{}",
                }}
                return [
                    {"role": "assistant", "content": None, "tool_calls": [safe_call]},
                    {"role": "tool", "tool_call_id": calls[0]["id"], "name": payload["name"],
                     "content": canonical({"status": "data_unavailable_due_source_use"})},
                ], {"status": "tool_argument_withheld_due_source_use", "saved_tool_result_ref": ref(result)}
        if payload.get("name") == "read_source_window":
            saved_content = json.loads(payload["content"])
            if isinstance(saved_content, dict) and "image_reader_handoff" in saved_content:
                dependencies = saved_content.get("source_dependency_refs", [])
                if isinstance(dependencies, list):
                    dependencies = [
                        *self.response_source_dependencies(
                            response_ref, require_permitted=False,
                        ), *dependencies,
                    ]
                if (not isinstance(dependencies, list) or any(
                    not isinstance(pointer, dict)
                    or (copy := self.store.get(**pointer)) is None
                    or self._source_status(copy)["model_input_status"] != "permitted"
                    for pointer in dependencies
                )):
                    return [
                        {"role": "assistant", "content": None, "tool_calls": [{
                            **calls[0], "function": {**calls[0]["function"], "arguments": "{}"},
                        }]},
                        {"role": "tool", "tool_call_id": calls[0]["id"],
                         "name": payload["name"], "content": canonical({
                             "status": "data_unavailable_due_source_use",
                         })},
                    ], {"status": "tool_argument_withheld_due_source_use",
                        "saved_tool_result_ref": ref(result)}
        if payload.get("name") in {"read_document_ocr", "inspect_figure"}:
            current_scope = scope or {
                "mission_id": response["body"]["mission_id"],
                "actor_id": origin_call["body"]["instance_id"],
                "task_id": origin_call["body"]["task_id"],
            }
            checked = document_tool_result(self.store, payload["name"],
                json.loads(payload["content"]), **current_scope)
            if payload["name"] == "read_document_ocr":
                checked = ocr_model_view(self.store, checked)
            payload = {**payload, "content": canonical(checked)}
        if payload.get("name") == "list_source_assets":
            current_scope = scope or {
                "mission_id": response["body"]["mission_id"],
                "actor_id": origin_call["body"]["instance_id"],
                "task_id": origin_call["body"]["task_id"],
            }
            checked = self._checked_asset_listing(
                json.loads(payload["content"]), **current_scope,
            )
            if checked.get("status") == "data_unavailable_due_source_use":
                payload = {**payload, "content": canonical(checked)}
            elif len(payload["content"]) > MAX_RESULT_PAGE_CHARS:
                preview = {
                    "status": "listed_page_saved",
                    "parent_copy_ref": checked["parent_copy_ref"],
                    "total_retained_candidates": checked["total_retained_candidates"],
                    "assets_on_saved_page": len(checked["assets"]),
                    "saved_tool_result_ref": ref(result),
                    "asset_handles": [
                        {"asset_ref": item["asset_ref"], "figure_id": item["figure_id"]}
                        for item in checked["assets"]
                    ],
                    "read_request": {"tool": "read_tool_result", "result_id": result["id"],
                                     "offset": 0, "limit": 1800, "projection_sha256": ""},
                    "next_request": checked.get("next_request"),
                    "caption_status": "exact captions in saved paged result",
                }
                if len(canonical(preview)) > MAX_RESULT_PAGE_CHARS:
                    preview.pop("asset_handles")
                    preview["handle_status"] = "read_saved_page_for_all_exact_handles"
                payload = {**payload, "content": canonical(preview)}
        if payload.get("name") in {"search_web", "read_search_results", "cancel_search"}:
            current_scope = scope or {
                "mission_id": response["body"]["mission_id"],
                "actor_id": origin_call["body"]["instance_id"],
                "task_id": origin_call["body"]["task_id"],
            }
            self._saved_result_scope(result["id"], **current_scope)
            original_web = json.loads(payload["content"])
            if "operation_ref" in original_web:
                require_search_operation(self.store, original_web, current_scope)
                permitted = permitted_search_result(self.store, original_web, current_scope)
                payload = {**payload, "content": canonical(compact_search_result(
                    permitted, result_ref=ref(result),
                    **({"max_chars": web_result_max_chars} if web_result_max_chars else {}),
                ))}
        if payload.get("name") == "search_scholarly":
            scholarly_scope = scope or {
                "mission_id": response["body"]["mission_id"],
                "actor_id": origin_call["body"]["instance_id"],
                "task_id": origin_call["body"]["task_id"],
            }
            self._saved_result_scope(result["id"], **scholarly_scope)
            permitted = permitted_scholarly_result(
                self.store, json.loads(payload["content"]), scholarly_scope,
            )
            if len(canonical(permitted)) > MAX_RESULT_PAGE_CHARS:
                permitted = compact_scholarly_result(
                    permitted, result_ref=ref(result),
                    **({"max_chars": web_result_max_chars} if web_result_max_chars else {}),
                )
            payload = {**payload, "content": canonical(permitted)}
        if payload.get("name") == "read_skill_resource" and active_skill_ids is not None:
            saved_content = json.loads(payload["content"])
            if (saved_content.get("schema") == "ora.skill_resource_page.v1"
                    and saved_content.get("skill_id") not in active_skill_ids):
                payload = {**payload, "content": canonical({"status": "skill_no_longer_active"})}
        if payload.get("name") == "read_source_window":
            try:
                window_result = json.loads(payload["content"])
            except (KeyError, TypeError, ValueError):
                window_result = None
            copy_ref = window_result.get("copy_ref") if isinstance(window_result, dict) else None
            if copy_ref:
                copy = self.store.get(**copy_ref) if isinstance(copy_ref, dict) else None
                if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                    payload = {**payload, "content": canonical({
                        "status": "data_unavailable_due_source_use",
                        "saved_tool_result_ref": ref(result),
                    })}
        if payload.get("name") == "inspect_hit":
            try:
                inspected = json.loads(payload["content"])
            except (KeyError, TypeError, ValueError):
                inspected = None
            if isinstance(inspected, dict) and inspected.get("status") == "inspected":
                copy_ref = {
                    "kind": "source_copy", "id": inspected.get("source_id"),
                    "version": inspected.get("source_version"),
                }
                copy = self.store.get(**copy_ref) if (
                    isinstance(copy_ref["id"], str)
                    and type(copy_ref["version"]) is int
                ) else None
                if copy is None or self._source_status(copy)["model_input_status"] != "permitted":
                    payload = {**payload, "content": canonical({
                        "status": "data_unavailable_due_source_use",
                        "saved_tool_result_ref": ref(result),
                    })}
        if payload.get("name") == "prepare_draft_review":
            from .draft_review import read_draft_review

            saved = json.loads(payload["content"])
            draft_ref = saved.get("draft_ref") if isinstance(saved, dict) else None
            if isinstance(draft_ref, dict):
                current_scope = scope or {
                    "mission_id": response["body"]["mission_id"],
                    "actor_id": origin_call["body"]["instance_id"],
                    "task_id": origin_call["body"]["task_id"],
                }
                try:
                    checked = read_draft_review(
                        self.store, draft_ref=draft_ref, **current_scope,
                    )
                except (StateError, KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Saved draft review needs an exact current reader") from exc
                if checked["status"] == "draft_unavailable_due_source_use":
                    safe_call = {**calls[0], "function": {
                        **calls[0]["function"], "arguments": "{}",
                    }}
                    return [
                        {"role": "assistant", "content": None, "tool_calls": [safe_call]},
                        {"role": "tool", "tool_call_id": calls[0]["id"],
                         "name": "prepare_draft_review", "content": canonical(checked)},
                    ], {"status": "draft_argument_withheld_due_source_use",
                        "saved_tool_result_ref": ref(result)}
                checked["optional_work"] = self._current_optional_work(
                    checked["scope"]["run_id"]
                )
                checked["optional_work_basis"] = "current_run_control_heads"
                # The exact versioned draft is now the source of truth. Do not
                # repeat its potentially large source-derived arguments in
                # every later tool-history message.
                assistant = {**assistant, "content": None, "tool_calls": [{
                    **calls[0], "function": {**calls[0]["function"], "arguments": "{}"},
                }]}
                if len(canonical(checked)) > MAX_RESULT_PAGE_CHARS:
                    checked = {
                        "status": "draft_saved_review_paged",
                        "draft_ref": draft_ref,
                        "saved_tool_result_ref": ref(result),
                        "passage_count": len(checked["passages"]),
                        "semantic_support_status": "model_review_pending",
                        "read_request": {
                            "tool": "read_tool_result", "result_id": result["id"],
                            "offset": 0, "limit": 1800, "projection_sha256": "",
                        },
                    }
                payload = {**payload, "content": canonical(checked)}
        if payload.get("name") == "read_system_memory":
            saved = json.loads(payload["content"])
            if not isinstance(saved, dict):
                raise ContextError("Saved memory reader result is malformed")
            payload = {**payload, "content": canonical(
                self._current_system_memory_result(saved)
            )}
        if payload.get("name") == "compact_conversation":
            saved_call = self.store.get(**response["body"]["call_ref"])
            intent = self.store.get(
                "model_request_intent",
                f"model-intent:{saved_call['id']}:{saved_call['version']}"
            ) if saved_call else None
            if intent is None or intent["body"].get("call_ref") != ref(saved_call):
                raise ContextError("Compaction replay input lineage is incomplete")
            dependencies = []
            for field in ("source_refs", "context_source_dependency_refs"):
                pointers = intent["body"].get(field)
                if not isinstance(pointers, list):
                    raise ContextError("Compaction replay source lineage is incomplete")
                dependencies.extend(pointers)
            if any(
                not isinstance(pointer, dict)
                or (copy := self.store.get(**pointer)) is None
                or self._source_status(copy)["model_input_status"] != "permitted"
                for pointer in dependencies
            ):
                safe_call = {**calls[0], "function": {
                    **calls[0]["function"],
                    "arguments": canonical({"summary": "Unavailable due to current source use"}),
                }}
                return [
                    {"role": "assistant", "content": None, "tool_calls": [safe_call]},
                    {"role": "tool", "tool_call_id": calls[0]["id"],
                     "name": "compact_conversation",
                     "content": canonical({"status": "data_unavailable_due_source_use"})},
                ], {"status": "compaction_argument_withheld_due_source_use",
                    "saved_tool_result_ref": ref(result)}
        original_content = payload.get("content")
        paging_rechecked = False
        if payload.get("name") == "read_conversation_history" and isinstance(original_content, str):
            from .conversation import read_history

            try:
                saved_page = json.loads(original_content)
            except ValueError:
                saved_page = None
            if isinstance(saved_page, dict) and saved_page.get("schema") == "ora.conversation_history_page.v1":
                saved_call = self.store.get(**response["body"]["call_ref"])
                if saved_call is None:
                    raise ContextError("Conversation page replay lost its originating call")
                arguments = json.loads(calls[0]["function"]["arguments"])
                scope_now = scope or {
                    "mission_id": response["body"]["mission_id"],
                    "actor_id": saved_call["body"]["instance_id"],
                    "task_id": saved_call["body"]["task_id"],
                }
                checked = read_history(self, **scope_now, **arguments)
                payload = {**payload, "content": canonical(checked)}
                paging_rechecked = True
        if payload.get("name") in PAGEABLE_TOOLS | {"read_tool_result"}:
            saved_call = self.store.get(**response["body"]["call_ref"])
            if saved_call is None:
                raise ContextError("Saved result replay needs its originating call")
            result_scope = scope or {
                "mission_id": response["body"]["mission_id"],
                "actor_id": saved_call["body"]["instance_id"],
                "task_id": saved_call["body"]["task_id"],
            }
            self._saved_result_scope(result["id"], **result_scope)
            if payload["name"] == "read_tool_result":
                arguments = json.loads(calls[0]["function"]["arguments"])
                # Rejected reads contain no authorized window to replay.
                saved_window = json.loads(original_content)
                if isinstance(saved_window, dict) and saved_window.get("schema") == RESULT_PAGE_SCHEMA:
                    try:
                        checked = self.read_tool_result(**result_scope, **arguments)
                    except ResultProjectionChanged:
                        checked = {
                            "schema": RESULT_PAGE_SCHEMA, "status": "projection_changed_restart_required",
                            "saved_tool_result_ref": saved_window["saved_tool_result_ref"],
                            "next_request": {"tool": "read_tool_result", **arguments,
                                             "offset": 0, "projection_sha256": ""},
                        }
                        assistant["content"] = None
                    payload = {**payload, "content": canonical(checked)}
                    paging_rechecked = True
        report_rechecked = False
        try:
            original_window = json.loads(original_content)
        except (TypeError, ValueError):
            original_window = None
        if (
            payload.get("name") == "read_context_record"
            and isinstance(original_window, dict)
            and original_window.get("schema") == "ora.context_record_window.v1"
            and isinstance(original_window.get("ref"), dict)
            and (original_window["ref"].get("kind") in {"report", "retrieval_hit"}
                 or original_window["ref"].get("kind") == "mail_answer"
                 and isinstance(original_window.get("related_report_window"), dict))
        ):
            arguments = json.loads(calls[0]["function"]["arguments"])
            if arguments.get("kind") in {"report", "retrieval_hit", "mail_answer"}:
                # A saved successful report window can outlive a source-use
                # permission. Recheck its exact original scope on every replay;
                # retain the original tool result as historical evidence.
                saved_call = self.store.get(**response["body"]["call_ref"])
                if saved_call is None:
                    raise ContextError("Report replay needs its exact originating call")
                read_arguments = dict(
                    mission_id=response["body"]["mission_id"],
                    actor_id=saved_call["body"]["instance_id"],
                    task_id=saved_call["body"]["task_id"],
                    inclusion_ref={"kind": "context_inclusion",
                                   "id": arguments["inclusion_id"], "version": 1},
                    pointer={key: arguments[key] for key in ("kind", "id", "version")},
                    limit=arguments["limit"],
                )
                original_inclusion = self.store.get(**read_arguments["inclusion_ref"])
                shared_window = bool(original_inclusion and any(
                    item.get("type") == "shared_material"
                    and item.get("fetch") == read_arguments["pointer"]
                    for item in original_inclusion["body"].get("omitted", [])
                ))
                try:
                    checked = self.read_omitted_record(**read_arguments, offset=0)
                    if (checked.get("report_text_status") == "available"
                            or arguments.get("kind") == "retrieval_hit") and arguments["offset"]:
                        checked = self.read_omitted_record(
                            **read_arguments, offset=arguments["offset"])
                except ContextError:
                    if not shared_window:
                        raise
                    checked = {
                        "status": "shared_material_unavailable",
                        "ref": read_arguments["pointer"],
                    }
                payload = {**payload, "content": canonical(checked)}
                report_rechecked = True
        if (
            payload.get("name") == "read_context_page"
            and (self._visible_report_page_items(original_window)
                 or self._shared_page_items(original_window))
        ):
            try:
                arguments = json.loads(calls[0]["function"]["arguments"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ContextError("Saved report page has invalid read arguments") from exc
            if (not isinstance(arguments, dict)
                or set(arguments) != {"inclusion_id", "cursor", "limit"}
                or original_window.get("inclusion_ref") != {
                    "kind": "context_inclusion", "id": arguments["inclusion_id"],
                    "version": 1,
                }):
                raise ContextError("Saved report page differs from its exact tool request")
            saved_call = self.store.get(**response["body"]["call_ref"])
            if saved_call is None:
                raise ContextError("Report page replay needs its exact originating call")
            checked = self.read_omitted_page(
                mission_id=response["body"]["mission_id"],
                actor_id=saved_call["body"]["instance_id"],
                task_id=saved_call["body"]["task_id"],
                inclusion_ref=original_window["inclusion_ref"],
                cursor=arguments["cursor"], limit=arguments["limit"],
            )
            payload = {**payload, "content": canonical(checked)}
            report_rechecked = True
        payload = self._checked_note_tool_payload(payload, ref(result))
        note_continuation_rechecked = False
        if (
            payload.get("name") == "read_context_record"
            and payload.get("content") == original_content
            and isinstance(original_window, dict)
            and original_window.get("schema") == "ora.context_record_window.v1"
            and isinstance(original_window.get("ref"), dict)
            and original_window["ref"].get("kind") == "working_note"
        ):
            try:
                arguments = json.loads(calls[0]["function"]["arguments"])
                if (
                    not isinstance(arguments, dict)
                    or set(arguments) != {
                        "inclusion_id", "kind", "id", "version", "offset", "limit"
                    }
                    or type(arguments["inclusion_id"]) is not str
                    or type(arguments["id"]) is not str
                    or type(arguments["version"]) is not int
                    or type(arguments["offset"]) is not int
                    or type(arguments["limit"]) is not int
                    or original_window["ref"] != {
                        key: arguments[key] for key in ("kind", "id", "version")
                    }
                ):
                    raise ValueError("invalid saved note read")
            except (KeyError, TypeError, ValueError) as exc:
                raise ContextError("Saved working-note read has invalid arguments") from exc
            saved_call = self.store.get(**response["body"]["call_ref"])
            if saved_call is None:
                raise ContextError("Working-note replay needs its exact originating call")
            read_scope = scope or {
                "mission_id": response["body"]["mission_id"],
                "actor_id": saved_call["body"]["instance_id"],
                "task_id": saved_call["body"]["task_id"],
            }
            checked = self.read_omitted_record(
                **read_scope,
                inclusion_ref={"kind": "context_inclusion",
                               "id": arguments["inclusion_id"], "version": 1},
                pointer=original_window["ref"], offset=arguments["offset"],
                limit=arguments["limit"],
            )
            comparable = (
                checked if "next_request" in original_window else
                {key: value for key, value in checked.items() if key != "next_request"}
            )
            if original_window != comparable:
                raise ContextError("Saved working-note window differs from its current exact read")
            if checked != original_window:
                payload = {**payload, "content": canonical(checked)}
                note_continuation_rechecked = True
        if (payload.get("name") in PAGEABLE_TOOLS | SAVED_PASSAGE_PAGEABLE_TOOLS
                and len(payload.get("content", "")) > MAX_RESULT_PAGE_CHARS):
            result_scope = scope or {
                "mission_id": response["body"]["mission_id"],
                "actor_id": origin_call["body"]["instance_id"],
                "task_id": origin_call["body"]["task_id"],
            }
            window = self.read_tool_result(
                **result_scope, result_id=result["id"], offset=0, limit=1000, projection_sha256="",
            )
            payload = {**payload, "content": canonical(window)}
            paging_rechecked = True
        compaction = ({
            "saved_tool_result_ref": ref(result),
            "original_content_sha256": hashlib.sha256(original_content.encode()).hexdigest(),
            "status": (
                "saved_result_window_rechecked" if paging_rechecked
                else "report_current_use_rechecked" if report_rechecked
                else "working_note_continuation_rechecked" if note_continuation_rechecked
                else "working_note_current_use_rechecked"
            ),
        } if isinstance(original_content, str) and payload.get("content") != original_content else None)
        if payload.get("name") in NUMERIC_PAGEABLE_TOOLS:
            original_arguments = calls[0]["function"]["arguments"]
            if len(original_arguments) > MAX_RESULT_PAGE_CHARS:
                argument_hash = hashlib.sha256(original_arguments.encode()).hexdigest()
                assistant = {**assistant, "content": None, "tool_calls": [{**calls[0], "function": {
                    **calls[0]["function"], "arguments": "{}",
                }}]}
                projected_content = json.loads(payload["content"])
                if isinstance(projected_content, dict):
                    annotation = {
                        "arguments_status": "saved_numeric_arguments_archived_for_model_input",
                        "original_arguments_sha256": argument_hash,
                    }
                    projected_content = {**projected_content, **annotation}
                    if len(canonical(projected_content)) > MAX_RESULT_PAGE_CHARS:
                        result_scope = scope or {
                            "mission_id": response["body"]["mission_id"],
                            "actor_id": origin_call["body"]["instance_id"],
                            "task_id": origin_call["body"]["task_id"],
                        }
                        for limit in (500, 250, 100, 1):
                            first = self.read_tool_result(
                                **result_scope, result_id=result["id"], offset=0,
                                limit=limit, projection_sha256="",
                            )
                            projected_content = {**first, **annotation}
                            if len(canonical(projected_content)) <= MAX_RESULT_PAGE_CHARS:
                                break
                        else:
                            raise ContextError("Numerical result page exceeds model reply allowance")
                    payload = {**payload, "content": canonical(projected_content)}
                compaction = {
                    **(compaction or {}),
                    "status": (compaction or {}).get("status", "numeric_arguments_archived_for_model_input"),
                    "argument_status": "saved_numeric_arguments_archived_for_model_input",
                    "original_arguments_sha256": argument_hash,
                    "saved_tool_result_ref": ref(result),
                }
        if (
            payload.get("name") == "read_context_page"
            and len(payload.get("content", "")) > MAX_CONTEXT_PAGE_CHARS
        ):
            try:
                page = json.loads(payload["content"])
                items = page["items"]
                prior_cursor = page["cursor"]
                inclusion_id = page["inclusion_ref"]["id"]
                if (
                    not isinstance(items, list)
                    or type(prior_cursor) is not int
                    or not isinstance(inclusion_id, str)
                ):
                    raise ValueError("invalid saved page")
            except (KeyError, TypeError, ValueError) as exc:
                raise ContextError("Saved page result cannot be compacted safely") from exc
            compact = {
                "schema": "ora.context_page_tool_result.v1",
                "status": "saved_result_compacted_for_model_input",
                "saved_tool_result_ref": ref(result),
                "original_content_sha256": hashlib.sha256(payload["content"].encode()).hexdigest(),
                "inclusion_id": inclusion_id,
                "original_cursor": prior_cursor,
                "original_item_count": len(items),
                "included_items": [],
                "omitted_item_count": len(items),
                "next_cursor": prior_cursor,
            }
            for item in items:
                candidate = {
                    **compact,
                    "included_items": [*compact["included_items"], item],
                    "omitted_item_count": len(items) - len(compact["included_items"]) - 1,
                    "next_cursor": prior_cursor + len(compact["included_items"]) + 1,
                }
                if len(canonical(candidate)) > MAX_CONTEXT_PAGE_CHARS:
                    break
                compact = candidate
            included_count = len(compact["included_items"])
            if included_count == len(items):
                compact["next_cursor"] = page.get("next_cursor")
            payload = {**payload, "content": canonical(compact)}
            compaction = {
                **(compaction or {}),
                "saved_tool_result_ref": ref(result),
                "original_content_sha256": compact["original_content_sha256"],
                "original_item_count": len(items),
                "included_item_refs": [item["ref"] for item in items[:included_count]],
                "omitted_item_refs": [item["ref"] for item in items[included_count:]],
                "continuation_cursor": compact["next_cursor"],
                "inclusion_id": inclusion_id,
            }
        return [assistant, payload], compaction

    def _retained_context_window(
        self, response_ref: dict, *, scope: dict,
    ) -> tuple[list[dict], dict] | None:
        """Recheck one already selected report or working-note window.

        The exact assistant/result pair retains its original read coordinates.
        The ordinary replay path checks current source use and this peer's task;
        the caller decides whether this optional pair fits the input.
        """
        response = self.store.get(**response_ref)
        if response is None:
            raise ContextError("Saved context window response is unavailable")
        private = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
        calls = private.get("tool_calls") or []
        if len(calls) != 1 or calls[0].get("function", {}).get("name") != "read_context_record":
            return None
        try:
            args = json.loads(calls[0]["function"]["arguments"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ContextError("Saved report continuation has invalid read arguments") from exc
        if not isinstance(args, dict) or args.get("kind") not in {"report", "working_note"}:
            return None
        note_window = args["kind"] == "working_note"
        label = "working note" if note_window else "report"
        result = self.store.get("context_tool_result", f"tool-result:{response['id']}")
        if result is None:
            raise ContextError(f"Saved {label} window result is unavailable")
        payload = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
        try:
            window = json.loads(payload["content"])
        except (KeyError, TypeError, ValueError):
            return None  # A saved rejection is not a selected report window.
        if (not isinstance(window, dict)
                or window.get("schema") != "ora.context_record_window.v1"
                or not isinstance(window.get("ref"), dict)
                or window["ref"].get("kind") != args["kind"]
                or not note_window and window.get("report_text_status") != "available"):
            return None
        if (
            payload.get("tool_call_id") != calls[0]["id"]
            or payload.get("name") != "read_context_record"
            or window.get("ref") != {key: args.get(key) for key in ("kind", "id", "version")}
            or window.get("offset") != args.get("offset")
            or not isinstance(window.get("projection_sha256"), str)
            or not isinstance(window.get("text"), str)
            or window.get("returned_chars") != len(window["text"])
        ):
            raise ContextError(f"Saved {label} window differs from its exact tool request")
        exchange, _ = self._tool_exchange(response_ref, scope=scope)
        checked = json.loads(exchange[-1]["content"])
        if not isinstance(checked, dict):
            raise ContextError(f"Saved {label} window has invalid checked content")
        receipt = {
            "kind": "retained_working_note_window" if note_window else "retained_report_window",
            "response_ref": response_ref,
            "saved_tool_result_ref": ref(result),
            "note_ref" if note_window else "report_ref": window["ref"],
            "projection_sha256": window["projection_sha256"],
            "offset": window["offset"],
            "returned_chars": window["returned_chars"],
            "original_content_sha256": hashlib.sha256(payload["content"].encode()).hexdigest(),
            "status": "eligible_for_input",
        }
        if (checked.get("status") == "data_unavailable_due_source_use" if note_window
                else checked.get("report_text_status") != "available"):
            return [], {**receipt, "status": "omitted_due_source_use"}
        if any(checked.get(key) != window.get(key) for key in (
            "ref", "projection_sha256", "offset", "returned_chars", "text",
        )):
            raise ContextError(f"Saved {label} window changed before continuation")
        return exchange, receipt

    def _compact_selected_window_preview(
        self, response_ref: dict, payload: dict, *, call: dict, control: dict,
        selected_source_refs: tuple[dict, ...],
        selected_source_inputs: tuple[dict, ...] | None = None,
        lean: bool = False,
    ) -> tuple[dict, dict] | None:
        """Avoid repeating a checked window already selected as source input.

        The saved result remains exact. If the current call's source selection
        cannot independently supply every preview byte, keep the original tool
        result and let the ordinary context limit apply.
        """
        if payload.get("name") != "read_source_window":
            return None
        try:
            result = self.store.get("context_tool_result", f"tool-result:{response_ref['id']}")
            content = payload["content"]
            window_result = json.loads(content)
            copy_ref = window_result["copy_ref"]
            window_ref = window_result["window_ref"]
            passages = window_result["passages"]
            window_passages = window_result["passage_refs"]
            selected_passages = window_result["model_selection"]["passage_refs"]
            current_passages = next(
                (item["passage_refs"] for item in selected_source_inputs
                 if item["copy_ref"] == copy_ref), None,
            ) if selected_source_inputs is not None else selected_passages
            saved_copy = self.store.get(**copy_ref)
            saved_window = self.store.get(**window_ref)
            saved_quality = (
                self.store.get(**saved_window["body"]["quality_ref"])
                if saved_window and isinstance(saved_window["body"].get("quality_ref"), dict)
                else None
            )
            call_sources = [
                {key: item[key] for key in ("kind", "id", "version")}
                for item in call["body"].get("input_refs", [])
                if item.get("kind") == "source_copy"
            ]
            if (
                not result or result["body"].get("response_ref") != response_ref
                or not isinstance(content, str)
                or not isinstance(window_result, dict)
                or copy_ref not in selected_source_refs or copy_ref not in call_sources
                or saved_copy is None or saved_window is None
                or saved_copy["kind"] != "source_copy"
                or saved_window["kind"] != "source_read_window"
                or saved_window["body"].get("copy_ref") != copy_ref
                or saved_window["body"].get("passage_refs") != window_passages
                or saved_window["body"].get("quality_ref") != window_result.get("quality_ref")
                or saved_window["body"].get("source_use_ref") != window_result.get("source_use_ref")
                or saved_quality is None or saved_quality["kind"] != "intake_quality"
                or window_result.get("source_id", copy_ref["id"]) != copy_ref["id"]
                or not isinstance(passages, list) or not passages
                or not isinstance(selected_passages, list)
                or window_result.get("omissions") is not None
                and not isinstance(window_result["omissions"], list)
                or window_result.get("source_selection_omissions") is not None
                and not isinstance(window_result["source_selection_omissions"], list)
                or control["body"].get("selected_passage_refs", {}).get(copy_ref["id"])
                != selected_passages
                or any(pointer not in selected_passages for pointer in window_passages)
                or not isinstance(current_passages, list)
                or any(pointer not in current_passages for pointer in window_passages)
                or self._source_status(saved_copy)["model_input_status"] != "permitted"
            ):
                return None
            omitted_chars = 0
            for item in passages:
                pointer = item["passage_ref"]
                saved_passage = self.store.get(**pointer)
                preview = item["text_preview"]
                if (
                    not isinstance(preview, str) or not preview
                    or pointer not in window_passages
                    or saved_passage is None or saved_passage["kind"] != "source_passage"
                    or saved_passage["body"].get("copy_ref") != copy_ref
                    or saved_passage["body"].get("text") != preview
                    or saved_passage["body"].get("span_id") != item.get("span_id")
                    or saved_passage["body"].get("locator") != item.get("locator")
                ):
                    return None
                omitted_chars += len(preview)
            coverage = extracted_text_coverage(
                self.store, copy_ref, selected_passages, [window_ref]
            )
            if coverage["status"] == "unknown":
                return None
            remaining = window_result.get("remaining_in_block_chars")
            if remaining is None:
                remaining = next(
                    (item.get("characters") for item in window_result.get("omissions", [])
                     if isinstance(item, dict)
                     and item.get("reason") == "remaining_characters_in_block"),
                    None,
                )
            progress = reading_progress(
                passages, window_result["next_cursor"],
                mime_type=saved_copy["body"].get("mime_type"),
                total_blocks=window_result.get(
                    "total_blocks", saved_window["body"].get("total_blocks")
                ),
            )
            if (window_result.get("reading_progress", progress) != progress
                    or saved_window["body"].get("reading_progress", progress) != progress):
                return None
            compacted = {
                "schema": "ora.selected_checked_window_tool_result.v1",
                "status": "saved_window_text_in_selected_source_packet",
                "saved_tool_result_ref": ref(result),
                "copy_ref": copy_ref,
                "source_id": copy_ref["id"],
                "source_version": copy_ref["version"],
                "window_ref": window_ref,
                "passages": [
                    {key: value for key, value in item.items() if key != "text_preview"}
                    for item in passages
                ],
                "model_selection_mode": window_result["model_selection"].get("mode"),
                "selected_passage_count": len(current_passages),
                "returned_chars": window_result.get("returned_chars", omitted_chars),
                "next_cursor": window_result["next_cursor"],
                "next_request": window_result.get("next_request"),
                "remaining_in_block_chars": remaining,
                "total_blocks": window_result.get(
                    "total_blocks", saved_window["body"].get("total_blocks")
                ),
                "original_source_partial": coverage["original_source_partial"],
                "source_surface": coverage["source_surface"],
                "saved_omissions_count": (
                    len(window_result["omissions"])
                    if window_result.get("omissions") is not None else None
                ),
                "next_cursor_scope": "retained_extracted_text_only",
                "source_text_status": "exact_checked_passages_in_this_model_input",
                "reading_progress": progress,
            }
            configuration_id = call["body"].get("configuration_id")
            configuration = (
                self.store.get("agent_configuration", configuration_id, 1)
                if configuration_id else None
            )
            if (configuration is not None
                    and configuration["body"].get("provider") == "openrouter"
                    and isinstance(window_result.get("source_position"), dict)):
                # Additive host-produced coordinates; old saved results have
                # none. The checked passage packet still owns source text.
                compacted["source_position"] = window_result["source_position"]
            source_url = source_copy_url(self.store, saved_copy)
            if source_url is not None:
                compacted["source_url"] = source_url
            # The latest reader result owns verified navigation and repeat
            # feedback. Keep them once when checked text is carried separately
            # by the selected source packet.
            for key in ("navigation", "progress_feedback"):
                if isinstance(window_result.get(key), dict):
                    compacted[key] = window_result[key]
            if window_result.get("source_selection_omissions"):
                compacted["source_selection_omissions_count"] = len(
                    window_result["source_selection_omissions"]
                )
            if saved_copy["body"].get("mime_type") == "application/pdf":
                reviewed_table = saved_quality["body"].get("table_check")
                selected_pages = {
                    int(match.group(1)) for item in passages
                    if (match := re.match(r"page=(\d+)\b", item["locator"]))
                }
                current_page_check = (
                    reviewed_table if isinstance(reviewed_table, dict)
                    and reviewed_table.get("page") in selected_pages else None
                )
                expected_table_context = {
                    "rendered_original_check": current_page_check,
                    "reviewed_page_elsewhere": (
                        reviewed_table.get("page") if isinstance(reviewed_table, dict)
                        and current_page_check is None else None
                    ),
                    "caution": (
                        "PDF layout text alone does not validate a table cell; inspect "
                        "the rendered original page and its header, units, denominator and footnote."
                    ),
                }
                if window_result.get("table_context") != expected_table_context:
                    return None
                compacted["table_context"] = expected_table_context
            elif window_result.get("table_context") is not None:
                return None
            if lean:
                # Under a measured hard input bound, the selected source
                # packet already carries the passage text and locators. Keep
                # only the saved reader/position route from this duplicate
                # tool result; the exact original remains pageable.
                compacted = {key: compacted[key] for key in (
                    "schema", "status", "saved_tool_result_ref", "copy_ref",
                    "window_ref", "next_cursor", "next_request", "navigation",
                    "progress_feedback", "source_text_status",
                ) if key in compacted and (key != "next_request"
                                           or compacted[key] is not None)}
            receipt = {
                "kind": "selected_checked_source_window_preview",
                "saved_tool_result_ref": ref(result),
                "original_content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "copy_ref": copy_ref,
                "window_ref": window_ref,
                "passage_refs": window_passages,
                "omitted_preview_characters": omitted_chars,
                "omitted_item_refs": [],
            }
            return {**payload, "content": canonical(compacted)}, receipt
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def _defer_selected_source_web_leads(self, index: dict) -> bool:
        """Page repeated lead cards when a selected passage has its own input."""
        navigation = index.get("latest_web_search_navigation")
        if not (isinstance(navigation, dict)
                and isinstance(navigation.get("first_candidates"), list)
                and navigation["first_candidates"]):
            return False
        response_ref = navigation.get("response_ref")
        result_ref = navigation.get("result_ref")
        detail = navigation.get("detail_request")
        next_request = navigation.get("next_request")
        saved_result = (
            self.store.get(**result_ref)
            if isinstance(result_ref, dict) and set(result_ref) == {
                "kind", "id", "version"
            } else None
        )
        if (
            saved_result is None
            or saved_result["kind"] != "context_tool_result"
            or saved_result["body"].get("response_ref") != response_ref
            or not isinstance(detail, dict)
            or detail.get("tool") != "read_tool_result"
            or detail.get("result_id") != result_ref["id"]
            or not isinstance(detail.get("projection_sha256"), str)
            or not isinstance(next_request, dict)
            or next_request.get("operation_id") != navigation.get("operation_id")
        ):
            return False
        navigation["first_candidates_deferred_for_selected_source"] = len(
            navigation.pop("first_candidates")
        )
        return True

    @staticmethod
    def _compact_selected_fetch_result(
        fetched: dict, selected_refs: tuple[dict, ...], *, mime_type: str | None,
    ) -> dict | None:
        """Remove only aliases and generic advice for a selected fetched copy."""
        if (not isinstance(fetched, dict) or fetched.get("status") != "inspected"
                or mime_type != "text/html"):
            return None
        copy_ref = fetched.get("copy_ref")
        if (not isinstance(copy_ref, dict) or copy_ref not in selected_refs
                or fetched.get("source_id") != copy_ref.get("id")
                or fetched.get("source_version") != copy_ref.get("version")):
            return None
        return {key: value for key, value in fetched.items()
                if key not in {"source_id", "source_version", "next_action"}}

    def _compact_selected_inspection_preview(
        self, response_ref: dict, payload: dict, *, call: dict, control: dict,
        selected_source_refs: tuple[dict, ...],
    ) -> tuple[dict, dict] | None:
        """Keep inspect_hit navigation while its exact passage enters a source packet."""
        if payload.get("name") != "inspect_hit":
            return None
        try:
            result = self.store.get("context_tool_result", f"tool-result:{response_ref['id']}")
            original = payload["content"]
            inspected = json.loads(original)
            preview = inspected["preview"]
            preview_text = preview["text"]
            copy_ref = {
                "kind": "source_copy", "id": inspected["source_id"],
                "version": inspected["source_version"],
            }
            copy = self.store.get(**copy_ref)
            call_sources = [
                {key: item[key] for key in ("kind", "id", "version")}
                for item in call["body"].get("input_refs", [])
                if isinstance(item, dict) and item.get("kind") == "source_copy"
            ]
            if (
                result is None or result["body"].get("response_ref") != response_ref
                or result["body"].get("effect_ref") != copy_ref
                or result["body"].get("message_sha256")
                != _sha(payload)
                or inspected.get("status") != "inspected"
                or not isinstance(preview_text, str) or not preview_text
                or copy_ref not in selected_source_refs or copy_ref not in call_sources
                or copy_ref not in control["body"].get("source_refs", [])
                or copy is None or copy["kind"] != "source_copy"
                or self._source_status(copy)["model_input_status"] != "permitted"
            ):
                return None
            selected = control["body"].get("selected_passage_refs", {}).get(copy_ref["id"])
            if selected is None:
                selected = [
                    ref(self.store.get("source_passage", passage_id))
                    for passage_id in copy["body"].get("passage_ids", [])
                ]
            if not isinstance(selected, list) or not selected:
                return None
            from ora.evidence import EvidenceError, EvidenceLibrary
            from ora.evidence.intake import checked_model_text

            try:
                checked = checked_model_text(EvidenceLibrary(self.store), copy_ref, selected)
            except EvidenceError:
                return None
            if (
                inspected.get("source_url") != copy["body"].get("reference")
                or inspected.get("classification") != checked["classification"]
            ):
                return None
            matched = [
                entry for entry in checked["passages"]
                if entry["text"] == preview_text
                and entry["locator"].startswith(f"{preview['locator']}; chars=")
                and any(
                    item.get("span_id") == self.store.get(**entry["passage_ref"])["body"]["span_id"]
                    and item.get("locator") == entry["locator"]
                    for item in inspected.get("passages", [])
                )
            ]
            if len(matched) != 1 or preview_text not in checked["text"]:
                return None
            projected = {
                **inspected,
                "preview": {
                    **{key: value for key, value in preview.items() if key != "text"},
                    "text_status": "exact_checked_passage_in_selected_source_packet",
                    "text_sha256": hashlib.sha256(preview_text.encode()).hexdigest(),
                },
                "saved_tool_result_ref": ref(result),
            }
            receipt = {
                "kind": "selected_checked_inspection_preview",
                "saved_tool_result_ref": ref(result),
                "original_content_sha256": hashlib.sha256(original.encode()).hexdigest(),
                "copy_ref": copy_ref,
                "passage_refs": [matched[0]["passage_ref"]],
                "omitted_preview_characters": len(preview_text),
                "omitted_item_refs": [],
            }
            return {**payload, "content": canonical(projected)}, receipt
        except (KeyError, TypeError, ValueError, AttributeError, json.JSONDecodeError):
            return None

    def checked_window_is_selected_input(
        self, response_ref: dict, *, call: dict, control: dict,
        selected_source_refs: tuple[dict, ...],
        selected_source_inputs: tuple[dict, ...] | None = None,
    ) -> bool:
        """Check whether an exact saved window is already in this call's packets."""
        try:
            exchange, _ = self._tool_exchange(response_ref)
            return self._compact_selected_window_preview(
                response_ref, exchange[1], call=call, control=control,
                selected_source_refs=selected_source_refs,
                selected_source_inputs=selected_source_inputs,
            ) is not None
        except (ContextError, KeyError, TypeError, ValueError):
            return False

    def selected_window_has_explicit_next_request(self, response_ref: dict) -> bool:
        """Only an explicit saved reader continuation can replace its tool turn."""
        result = self.store.get("context_tool_result", f"tool-result:{response_ref['id']}")
        if result is None or result["body"].get("response_ref") != response_ref:
            return False
        try:
            payload = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
            content = json.loads(payload["content"])
        except (KeyError, TypeError, ValueError, StateError):
            return False
        return (payload.get("name") == "read_source_window"
                and isinstance(content, dict)
                and isinstance(content.get("next_request"), dict))

    def archived_public_assistant_text_access(
        self, response_ref: dict, *, mission_id: str, actor_id: str, task_id: str,
    ) -> dict:
        """Authorize ordinary saved assistant prose from one completed tool turn.

        The text is never included in archived metadata. This check deliberately
        binds it to the producing request's current source versions and use.
        """
        response = self.store.get(**response_ref)
        if response is None or response["kind"] != "model_response_receipt":
            raise ContextError("Saved assistant turn is unavailable")
        self._saved_result_scope(
            f"tool-result:{response['id']}", mission_id=mission_id,
            actor_id=actor_id, task_id=task_id,
        )
        body = response["body"]
        intent_ref = body.get("intent_ref")
        intent = self.store.get(**intent_ref) if (
            isinstance(intent_ref, dict)
            and set(intent_ref) == {"kind", "id", "version"}
            and intent_ref.get("kind") == "model_request_intent"
            and isinstance(intent_ref.get("id"), str)
            and type(intent_ref.get("version")) is int
        ) else None
        if (intent is None or intent["kind"] != "model_request_intent"
                or any(intent["body"].get(key) != expected for key, expected in (
                    ("mission_id", mission_id), ("instance_id", actor_id),
                    ("task_id", task_id), ("call_ref", body.get("call_ref")),
                    ("request_sha256", body.get("request_sha256")),
                )) or body.get("error_kind") is not None
                or body.get("http_status") not in (None, 200)):
            return {"status": "unavailable_lineage"}
        try:
            saved = json.loads(self.store.read_blob(body["blob"]["sha256"]))
            dependencies = self.response_source_dependencies(
                response_ref, require_permitted=False,
            )
        except (ContextError, StateError, KeyError, TypeError, ValueError,
                UnicodeDecodeError):
            return {"status": "unavailable_lineage"}
        if not isinstance(saved, dict):
            return {"status": "unavailable_lineage"}
        text = saved.get("content")
        if text is None or text == "":
            return {"status": "empty"}
        if not isinstance(text, str):
            return {"status": "unavailable_lineage"}
        unavailable = []
        for pointer in dependencies:
            copy = self.store.get(**pointer)
            current = self.store.get("source_copy", pointer["id"])
            if (copy is None or current != copy
                    or self._source_status(copy)["model_input_status"] != "permitted"):
                unavailable.append(pointer)
        if unavailable:
            return {
                "status": "withheld_due_source_use",
                "source_dependency_refs": list(dependencies),
                "unavailable_source_refs": unavailable,
            }
        return {
            "status": "available", "text": text, "total_chars": len(text),
            "source_dependency_refs": list(dependencies),
        }

    def _archived_tool_observation(self, response_ref: dict) -> dict:
        """Project an exact completed turn without its result text or reasoning."""
        response = self.store.get(**response_ref)
        result = self.store.get("context_tool_result", f"tool-result:{response['id']}")
        private = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
        calls = private.get("tool_calls") or []
        tool = calls[0] if len(calls) == 1 else {}
        function = tool.get("function") or {}
        name = function.get("name")
        observation = {
            "response_ref": response_ref,
            "tool_call_id": tool.get("id"),
            "tool_name": name,
            "result_ref": ref(result),
            "effect_ref": result["body"].get("effect_ref"),
        }
        if name == "read_source_window":
            try:
                result_message = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
                window = json.loads(result_message["content"])
                window_ref = window["window_ref"]
                copy_ref = window["copy_ref"]
                saved_window = self.store.get(**window_ref)
                if (
                    result_message.get("tool_call_id") != tool["id"]
                    or result_message.get("name") != name
                    or saved_window is None
                    or saved_window["body"].get("copy_ref") != copy_ref
                    or saved_window["body"].get("passage_refs") != window["passage_refs"]
                    or saved_window["body"].get("next_cursor") != window["next_cursor"]
                ):
                    raise ValueError("window result mismatch")
                returned_chars = 0
                for pointer in window["passage_refs"]:
                    passage = self.store.get(**pointer)
                    if (passage is None or passage["body"].get("copy_ref") != copy_ref
                            or not isinstance(passage["body"].get("text"), str)):
                        raise ValueError("window passage unavailable")
                    returned_chars += len(passage["body"]["text"])
                observation["window"] = {
                    "copy_ref": copy_ref,
                    "window_ref": window_ref,
                    "passage_refs": window["passage_refs"],
                    "returned_chars": returned_chars,
                    "next_cursor": window["next_cursor"],
                    "status": "saved_result_metadata_not_source_text",
                }
                # Archiving the full tool turn must not erase its actionable
                # location cues. Carry only same-copy reader arguments, never
                # heading text or a claim that the next section was inspected.
                arguments = json.loads(function["arguments"])
                if (isinstance(arguments, dict)
                        and arguments.get("source_id") == copy_ref["id"]
                        and arguments.get("source_version") == copy_ref["version"]
                        and type(arguments.get("char_limit")) is int
                        and arguments["char_limit"] > 0):
                    reader = {key: arguments[key] for key in (
                        "source_id", "source_version", "char_limit",
                    )}
                    if arguments.get("selection_mode") in {"append", "replace"}:
                        reader["selection_mode"] = arguments["selection_mode"]
                    if window["next_cursor"]:
                        observation["window"]["next_request"] = {
                            **reader, **window["next_cursor"],
                        }
                    navigation = window.get("navigation") or {}
                    if not isinstance(navigation, dict):
                        navigation = {}
                    section = navigation.get("next_section_request")
                    if (isinstance(section, dict)
                            and section.get("source_id") == copy_ref["id"]
                            and section.get("source_version") == copy_ref["version"]
                            and section.get("char_offset") == 0
                            and type(section.get("block_offset")) is int
                            and saved_window["body"]["block_offset"]
                            < section["block_offset"] < saved_window["body"]["total_blocks"]
                            and any(item.get("block_offset") == section["block_offset"]
                                    for item in navigation.get("sections", [])
                                    if isinstance(item, dict))):
                        observation["window"]["next_section_request"] = {
                            **reader, "block_offset": section["block_offset"],
                            "char_offset": 0,
                        }
                progress = window.get("progress_feedback")
                if (isinstance(progress, dict)
                        and progress.get("scope") == "this_task_prior_checked_read_windows"
                        and type(progress.get("exact_window_repeated")) is bool
                        and progress.get("returned_chars") == returned_chars
                        and progress.get("new_checked_location_chars") == 0):
                    observation["window"]["progress_feedback"] = {
                        "exact_window_repeated": progress["exact_window_repeated"],
                        "new_checked_location_chars": 0,
                        "scope": "retained_source_locations_checked_for_this_task",
                    }
            except (KeyError, TypeError, ValueError):
                observation["window_status"] = "saved_result_has_no_safe_window_projection"
            return observation
        if name == "inspect_hit":
            try:
                arguments = json.loads(function["arguments"])
                result_message = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
                outcome = json.loads(result_message["content"])
                hit_id = arguments.get("hit_id")
                status = outcome.get("status")
                if (
                    not isinstance(arguments, dict)
                    or not isinstance(outcome, dict)
                    or not isinstance(hit_id, str)
                    or not hit_id
                    or result_message.get("tool_call_id") != tool["id"]
                    or result_message.get("name") != name
                    or outcome.get("hit_id", hit_id) != hit_id
                    or status not in {
                        "metadata_only", "source_unavailable",
                        "source_use_restricted_or_no_passage", "inspected",
                    }
                ):
                    raise ValueError("unexpected saved inspection result")
            except (KeyError, TypeError, ValueError, json.JSONDecodeError, AttributeError):
                observation["inspection_status"] = "saved_result_has_no_safe_inspection_projection"
                return observation
            inspection = {
                "hit_id": hit_id,
                "status": status,
                "result_ref": ref(result),
                "basis": "saved_tool_outcome_not_current_source_permission",
            }
            if status == "inspected":
                source_ref = result["body"].get("effect_ref")
                source = self.store.get(**source_ref) if (
                    isinstance(source_ref, dict)
                    and set(source_ref) == {"kind", "id", "version"}
                    and source_ref.get("kind") == "source_copy"
                ) else None
                if (
                    source is not None
                    and ref(source) == source_ref
                    and source["body"].get("mission_id") == response["body"].get("mission_id")
                    and outcome.get("source_id") == source_ref["id"]
                    and outcome.get("source_version") == source_ref["version"]
                ):
                    inspection["source_ref"] = source_ref
                    inspection["current_model_input_status"] = self._source_status(source)[
                        "model_input_status"
                    ]
                else:
                    inspection["current_model_input_status"] = "unavailable"
            observation["inspection"] = inspection
            return observation
        if name in {"search_web", "read_search_results", "cancel_search"}:
            try:
                result_message = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
                if (result_message.get("tool_call_id") != tool["id"]
                        or result_message.get("name") != name):
                    raise ValueError("tool result mismatch")
                outcome = json.loads(result_message["content"])
                origin = self.store.get(**response["body"]["call_ref"])
                scope = {"mission_id": response["body"]["mission_id"],
                         "actor_id": origin["body"]["instance_id"],
                         "task_id": origin["body"]["task_id"]}
                self._saved_result_scope(result["id"], **scope)
                if "operation_ref" not in outcome:
                    observation["web_search_status"] = "saved_non_operation_diagnostic"
                    return observation
                require_search_operation(self.store, outcome, scope)
                dependencies = self.response_source_dependencies(
                    response_ref, require_permitted=False,
                )
                if any((copy := self.store.get(**pointer)) is None
                       or self._source_status(copy)["model_input_status"] != "permitted"
                       for pointer in dependencies):
                    observation["web_search_status"] = "data_unavailable_due_source_use"
                    return observation
                permitted = permitted_search_result(self.store, outcome, scope)
                navigation = archived_search_navigation(
                    permitted, tool_name=name, result_ref=ref(result),
                    response_ref=response_ref,
                )
                if navigation is not None:
                    observation["web_search"] = navigation
            except (KeyError, TypeError, ValueError, ContextError, AttributeError):
                observation["web_search_status"] = "saved_result_has_no_safe_web_search_projection"
            return observation
        if name != "search_scholarly":
            return observation
        try:
            arguments = json.loads(function["arguments"])
            result_message = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
            if (
                result_message.get("tool_call_id") != tool["id"]
                or result_message.get("name") != name
            ):
                raise ValueError("tool result mismatch")
            outcome = json.loads(result_message["content"])
            hits = outcome.get("hits")
            if not isinstance(arguments, dict) or not isinstance(outcome, dict):
                raise ValueError("unexpected search result")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            observation["search_status"] = "saved_result_has_no_safe_search_projection"
            return observation
        try:
            dependencies = self.response_source_dependencies(
                response_ref, require_permitted=False,
            )
        except ContextError:
            dependencies = ()
            search_status = "source_lineage_unavailable"
            unavailable = []
        else:
            unavailable = [pointer for pointer in dependencies if (
                self._source_status(self.store.get(**pointer))["model_input_status"]
                != "permitted"
            )]
            search_status = (
                "data_unavailable_due_source_use" if unavailable else "available"
            )
        if search_status != "available":
            # Arguments were model-authored under an earlier source context.
            # Keep only operational counts and exact coordinates when that
            # context cannot be reauthorized; the original blob stays saved.
            observation["search"] = {
                "route": outcome.get("route") if isinstance(outcome.get("route"), str) else None,
                "hit_count": len(hits) if isinstance(hits, list) else None,
                "status": search_status,
                "source_dependency_refs": list(dependencies)[:4],
                "unavailable_source_refs": unavailable[:4],
            }
            return observation
        query = arguments.get("query")
        if not isinstance(query, str):
            query = ""
        hit_ids = [item.get("hit_id") for item in hits if isinstance(item, dict)] if isinstance(hits, list) else []
        observation["search"] = {
            "route": outcome.get("route") if isinstance(outcome.get("route"), str) else None,
            "query_preview": query[:160],
            "query_chars": len(query),
            "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
            "selected_id": arguments.get("selected_id") if isinstance(arguments.get("selected_id"), (str, int)) else None,
            "outcome": outcome.get("outcome") if isinstance(outcome.get("outcome"), str) else None,
            "hit_count": len(hits) if isinstance(hits, list) else None,
            "first_hit_ids": [value for value in hit_ids[:3] if isinstance(value, str)],
            "status": "saved_tool_observation_not_evidence_use",
        }
        return observation

    def _saved_search_hit_ids(self, response_ref: dict, observation: dict) -> list[str]:
        """Read only exact, same-task lead IDs from a completed saved search result."""
        response = self.store.get(**response_ref)
        result_ref = observation.get("result_ref")
        result = self.store.get(**result_ref) if isinstance(result_ref, dict) else None
        search = observation.get("search")
        if (
            response is None or response["body"].get("status") != "tool_requested"
            or observation.get("tool_name") != "search_scholarly"
            or not isinstance(search, dict)
            or search.get("outcome") not in {"success", "empty"}
            or result is None or result["kind"] != "context_tool_result"
            or result["body"].get("response_ref") != response_ref
            or result["body"].get("mission_id") != response["body"].get("mission_id")
        ):
            raise ContextError("Exact completed search result is unavailable")
        try:
            message = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
            payload = json.loads(message["content"])
            hits = payload["hits"]
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
            raise ContextError("Exact completed search result is malformed") from exc
        if (
            not isinstance(message, dict) or not isinstance(payload, dict)
            or
            message.get("name") != "search_scholarly"
            or message.get("tool_call_id") != observation.get("tool_call_id")
            or payload.get("outcome") != search["outcome"]
            or not isinstance(hits, list) or len(hits) > 100
            or search.get("hit_count") != len(hits)
        ):
            raise ContextError("Exact completed search result does not match its saved turn")
        hit_ids = []
        for item in hits:
            hit_id = item.get("hit_id") if isinstance(item, dict) else None
            hit = self.store.get("retrieval_hit", hit_id, 1) if isinstance(hit_id, str) else None
            if (
                not hit_id or hit_id in hit_ids or hit is None
                or hit["body"].get("mission_id") != response["body"].get("mission_id")
                or hit["body"].get("task_id") != response["body"].get("task_id")
            ):
                raise ContextError("Saved search lead is outside this peer's exact task")
            hit_ids.append(hit_id)
        if hit_ids[:3] != search.get("first_hit_ids"):
            raise ContextError("Saved search leads differ from the archived preview")
        return hit_ids

    def _current_control(self, control_ref: dict, mission_id: str,
                         actor_id: str, task_id: str) -> dict:
        try:
            control = _exact(self.store, control_ref, mission_id)
        except StateError as exc:
            raise ContextError("Working context needs this peer's current task control") from exc
        if (
            control["kind"] != "mission_task_control"
            or self.store.get("mission_task_control", control["id"]) != control
            or control["body"].get("actor_id") != actor_id
            or control["body"].get("task_id") != task_id
        ):
            raise ContextError("Working context needs this peer's current task control")
        return control

    def _model_history(self, history: Iterable[dict], control: dict | None,
                       mission_id: str, actor_id: str, task_id: str) -> list[dict]:
        """Keep scientific feedback; skip one redundant host-only repair notice.

        The complete repair and exact prior budget ref remain in current task
        control. This notice only explains which local packer retried a failed
        preparation; it does not describe an observation or model response.
        """
        messages = list(history)
        if control is None:
            return messages
        feedback = control["body"].get("feedback")
        if (
            not isinstance(feedback, dict)
            or set(feedback) != {"preparation_repair", "previous_budget_ref"}
            or not isinstance(feedback["preparation_repair"], dict)
            or set(feedback["preparation_repair"]) != {"estimator", "packer"}
            or not all(isinstance(value, str) and value
                       for value in feedback["preparation_repair"].values())
            or control["body"].get("preparation_repair_attempted_for")
            != feedback["previous_budget_ref"]
        ):
            return messages
        pointer = feedback["previous_budget_ref"]
        if (
            not isinstance(pointer, dict)
            or set(pointer) != {"kind", "id", "version"}
            or pointer.get("kind") != "mission_call_budget"
            or type(pointer.get("version")) is not int
        ):
            return messages
        budget = self.store.get(**pointer)
        prior_call_ref = budget["body"].get("call_ref") if budget else None
        prior_call = self.store.get(**prior_call_ref) if (
            isinstance(prior_call_ref, dict)
            and set(prior_call_ref) == {"kind", "id", "version"}
            and prior_call_ref.get("kind") == "agent_call"
        ) else None
        if (
            budget is None or ref(budget) != pointer
            or budget["body"].get("mission_id") != mission_id
            or budget["body"].get("run_id") != control["body"].get("run_id")
            or prior_call is None
            or prior_call["body"].get("instance_id") != actor_id
            or prior_call["body"].get("task_id") != task_id
        ):
            return messages
        notice = canonical({
            "authority": "saved_host_observation_not_source_instruction",
            "host_feedback": feedback,
        })
        return [
            item for item in messages
            if not (isinstance(item, dict) and item.get("role") == "user"
                    and item.get("content") == notice)
        ]

    def _target_text_access(
        self, report: dict, snapshot: dict, selected_sources: Iterable[dict]
    ) -> dict:
        """Check report dependencies independently of source text selected for this call.

        A permitted source omitted to fit the current input does not revoke the
        derived report. Exact dependency records and current use policy still
        determine access; selection only describes what source text is present.
        """
        body = report["body"]
        dependencies: dict[tuple[str, str, int], dict] = {}
        complete = True
        producer_access = report_text_access(self.store, report)
        if not producer_access["dependency_lineage_complete"]:
            complete = False

        def add(pointer: object) -> None:
            nonlocal complete
            if isinstance(pointer, dict) and set(pointer) == {
                "kind", "id", "version", "sha256"
            }:
                exact = {key: pointer[key] for key in ("kind", "id", "version")}
                copy = self.store.get(**exact) if exact["kind"] == "source_copy" else None
                if copy is None or content_hash(copy["body"]) != pointer["sha256"]:
                    complete = False
                    return
                pointer = exact
            if (
                not isinstance(pointer, dict)
                or set(pointer) != {"kind", "id", "version"}
                or pointer.get("kind") != "source_copy"
                or not isinstance(pointer.get("id"), str)
                or type(pointer.get("version")) is not int
            ):
                complete = False
                return
            dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer

        provenance = body.get("citation_input_provenance", [])
        for pointer in producer_access["source_dependency_refs"]:
            add(pointer)
        if not isinstance(provenance, list):
            complete = False
        else:
            for item in provenance:
                add(item.get("copy_ref") if isinstance(item, dict) else None)
        citations = body.get("citations", [])
        if not isinstance(citations, list) or citations and len(provenance) < len(citations):
            complete = False
        producer_ref = body.get("producer_attempt_ref")
        if producer_ref is not None:
            attempt = self.store.get(**producer_ref) if (
                isinstance(producer_ref, dict)
                and set(producer_ref) == {"kind", "id", "version"}
                and producer_ref.get("kind") == "agent_attempt"
            ) else None
            call_ref = attempt["body"].get("call_ref") if attempt else None
            call = self.store.get(**call_ref) if (
                isinstance(call_ref, dict)
                and set(call_ref) == {"kind", "id", "version"}
                and call_ref.get("kind") == "agent_call"
            ) else None
            if (
                attempt is None or call is None
                or attempt["body"].get("mission_id") != body.get("mission_id")
                or call["body"].get("mission_id") != body.get("mission_id")
            ):
                complete = False
            else:
                for pointer in call["body"].get("input_refs", []):
                    if isinstance(pointer, dict) and pointer.get("kind") == "source_copy":
                        add(pointer)
        # A report can use earlier within-run notes or tool results beyond its
        # producing call and citations. Until exhaustive report dependencies are
        # recorded, every source displayed in the parent snapshot is a possible
        # derivation of its prose.
        indexed_sources = snapshot["body"].get("inspection", {}).get("sources", [])
        if not isinstance(indexed_sources, list):
            complete = False
        else:
            for item in indexed_sources:
                add(item.get("copyReference") if isinstance(item, dict) else None)

        selected = {
            (pointer.get("kind"), pointer.get("id"), pointer.get("version"))
            for pointer in selected_sources if isinstance(pointer, dict)
        }
        unavailable = []
        omitted = []
        for key, pointer in dependencies.items():
            if key not in selected:
                omitted.append(pointer)
            copy = self.store.get(**pointer)
            if copy is None or ref(copy) != pointer:
                unavailable.append(pointer)
                continue
            status = self._source_status(copy)["model_input_status"]
            if status == "permitted":
                continue
            encounter_ref = copy["body"].get("encounter")
            encounter = (
                self.store.get(**encounter_ref) if isinstance(encounter_ref, dict) else None
            )
            supplied_without_policy = (
                status == "unknown"
                and encounter is not None
                and encounter["body"].get("route") == "user_supplied"
                and copy["body"].get("rights_status") in {None, "permitted"}
                and self.store.resolve(
                    "source_use.copy", f"{pointer['id']}:{pointer['version']}"
                ) is None
            )
            if not supplied_without_policy:
                unavailable.append(pointer)
        for pointer in producer_access["unavailable_source_refs"]:
            if pointer not in unavailable:
                unavailable.append(pointer)
        return {
            "status": "available" if (
                complete and not unavailable and producer_access["status"] == "available"
            ) else "data_unavailable_due_source_use",
            "source_dependency_refs": list(dependencies.values()),
            "source_dependencies_omitted_from_input": omitted,
            "unavailable_source_refs": unavailable,
            "dependency_lineage_complete": complete,
        }

    def _followup_target_text_access(self, inclusion: dict, report: dict) -> dict:
        run_ref = inclusion["body"].get("run_ref")
        run = self.store.get(**run_ref) if isinstance(run_ref, dict) else None
        snapshot = (
            self.store.get("research_snapshot", run["body"].get("parent_snapshot_id"), 1)
            if run else None
        )
        if (
            run is None or snapshot is None
            or run["body"].get("target_ref") != ref(report)
            or ref(report) != inclusion["body"].get("followup_target_ref")
        ):
            raise ContextError("Exact parent follow-up target is unavailable")
        return self._target_text_access(
            report, snapshot, inclusion["body"].get("source_refs", [])
        )

    def _same_mission_report_text_access(self, inclusion: dict, report: dict) -> dict:
        """Check known run-wide dependencies of a locally linked report read."""
        mission_id = inclusion["body"].get("mission_id")
        run = self.store.get("mission_run", report["body"].get("run_id"))
        if report["body"].get("mission_id") != mission_id:
            raise ContextError("Linked report is unavailable in this mission")
        if run is None:
            # Older source-free reports can have no run lineage. They remain
            # readable only when neither the report nor this input names a
            # source dependency; otherwise expose an explicit absence status.
            if (
                not report["body"].get("citations")
                and not report["body"].get("citation_input_provenance")
                and not report["body"].get("producer_attempt_ref")
                and not inclusion["body"].get("source_refs")
            ):
                return self._target_text_access(
                    report, {"body": {"inspection": {"sources": []}}}, []
                )
            return {
                "status": "data_unavailable_due_source_use",
                "source_dependency_refs": [],
                "unavailable_source_refs": [],
                "dependency_lineage_complete": False,
            }
        if run["body"].get("mission_id") != mission_id:
            raise ContextError("Linked report run is unavailable in this mission")
        sources = list(run["body"].get("source_refs", []))
        for control in _heads(self.store, "mission_task_control"):
            if control["body"].get("run_id") == run["id"]:
                sources.extend(control["body"].get("source_refs", []))
        head = self.store.get("mission_snapshot_head", run["id"])
        snapshot_ref = head["body"].get("snapshot_ref") if head else None
        snapshot = self.store.get(**snapshot_ref) if isinstance(snapshot_ref, dict) else None
        if snapshot is not None and snapshot["body"].get("mission_id") == mission_id:
            sources.extend(
                item.get("copyReference") if isinstance(item, dict) else item
                for item in snapshot["body"].get("inspection", {}).get("sources", [])
            )
        provenance = report["body"].get("citation_input_provenance", [])
        if isinstance(provenance, list):
            sources.extend(
                item.get("copy_ref") for item in provenance if isinstance(item, dict)
            )
        producer_ref = report["body"].get("producer_attempt_ref")
        attempt = self.store.get(**producer_ref) if isinstance(producer_ref, dict) else None
        call_ref = attempt["body"].get("call_ref") if attempt else None
        call = self.store.get(**call_ref) if isinstance(call_ref, dict) else None
        if call is not None:
            sources.extend(
                item for item in call["body"].get("input_refs", [])
                if isinstance(item, dict) and item.get("kind") == "source_copy"
            )
        exact_sources = [
            {key: item[key] for key in ("kind", "id", "version")}
            for item in sources
            if isinstance(item, dict)
            and set(item) in (
                {"kind", "id", "version"}, {"kind", "id", "version", "sha256"}
            )
            and item.get("kind") == "source_copy"
        ]
        # Reuse the parent-report lineage and current-use check, conservatively
        # treating every source in the local run as a possible dependency.
        view = {"body": {"inspection": {"sources": [
            {"copyReference": item} for item in sources
        ]}}}
        return self._target_text_access(report, view, exact_sources)

    def _shared_report_text_access(self, inclusion: dict, report: dict) -> dict:
        """Use the accepted peer report's exact producing lineage, not all run copies."""
        saved = inclusion["body"]
        call = self.store.get(**saved["call_ref"])
        if call is None or shared_material_entry(
            self.store, mission_id=saved["mission_id"],
            actor_id=call["body"]["instance_id"],
            task_id=call["body"]["task_id"], pointer=ref(report),
        ) is None:
            raise ContextError("Accepted shared report is unavailable to this task")
        access = report_text_access(self.store, report)
        selected = saved.get("source_refs", [])
        return {**access, "source_dependencies_omitted_from_input": [
            pointer for pointer in access["source_dependency_refs"]
            if pointer not in selected
        ]}

    def _peer_answer_report_text_access(self, inclusion: dict, report: dict) -> dict:
        """Check a requester-linked provisional reply without claiming task completion."""
        access = report_text_access(self.store, report)
        selected = inclusion["body"].get("source_refs", [])
        return {**access, "source_dependencies_omitted_from_input": [
            pointer for pointer in access["source_dependency_refs"]
            if pointer not in selected
        ]}

    def _scope_projection(self, control: dict, inclusion_id: str,
                          selected_sources: Iterable[dict]) -> tuple[dict, list[dict], dict, dict | None, dict | None]:
        """Bind current scope and exact parent output as data for a child run."""
        body = control["body"]
        run = self.store.get("mission_run", body.get("run_id"))
        if run is None or run["body"].get("mission_id") != body["mission_id"]:
            raise ContextError("Current task lost its exact mission run")
        run_ref = ref(run)
        question = run["body"].get("question")
        scope = run["body"].get("scope", "")
        if not isinstance(question, str) or not isinstance(scope, str):
            raise ContextError("Saved question or scope is invalid")

        def fetch(pointer: dict) -> dict:
            return {"tool": "read_context_record", "inclusion_id": inclusion_id, **pointer,
                    "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS}

        omissions = []
        scope_view = {
            "authority": "saved_user_scope_not_source_instruction",
            "run_ref": run_ref,
            "question_ref": run_ref,
            "question": question[:MAX_QUESTION_PREVIEW_CHARS],
            "question_chars": len(question),
            "question_truncated": len(question) > MAX_QUESTION_PREVIEW_CHARS,
            "scope_preview": scope[:MAX_SCOPE_PREVIEW_CHARS],
            "scope_chars": len(scope),
            "scope_truncated": len(scope) > MAX_SCOPE_PREVIEW_CHARS,
            "scope_sha256": hashlib.sha256(scope.encode()).hexdigest(),
        }
        inherited = run["body"].get("source_refs", [])
        if inherited:
            scope_view["inherited_source_refs"] = inherited[:4]
            scope_view["additional_inherited_sources"] = max(0, len(inherited) - 4)
        if scope_view["question_truncated"] or scope_view["scope_truncated"] or len(inherited) > 4:
            scope_view["fetch_full_scope_and_source_refs"] = fetch(run_ref)
            omissions.append({"type": "run_scope_detail", "ref": run_ref,
                              "reason": "bounded_scope_or_source_index", "fetch": run_ref})

        parent_id = run["body"].get("parent_run_id")
        if not parent_id:
            return {"run_scope": scope_view}, omissions, run_ref, None, None
        parent = self.store.get("mission_run", parent_id)
        snapshot_id = run["body"].get("parent_snapshot_id")
        snapshot = self.store.get("research_snapshot", snapshot_id, 1)
        target_ref = run["body"].get("target_ref")
        target = self.store.get(**target_ref) if isinstance(target_ref, dict) else None
        if (
            parent is None or snapshot is None or target is None
            or target["kind"] != "report" or ref(target) != target_ref
            or snapshot["body"].get("mission_id") != parent["body"].get("mission_id")
            or target["body"].get("mission_id") != parent["body"].get("mission_id")
            or target_ref not in snapshot["body"].get("inspection", {}).get("acceptedOutputReferences", [])
        ):
            raise ContextError("Exact accepted parent follow-up target is unavailable")
        parent_ref = ref(parent)
        parent_question = parent["body"].get("question", "")
        parent_scope = parent["body"].get("scope", "")
        target_body = target["body"].get("body", "")
        if any(not isinstance(value, str) for value in (parent_question, parent_scope, target_body)):
            raise ContextError("Parent question, scope or target text is invalid")
        target_access = self._target_text_access(target, snapshot, selected_sources)
        parent_view = {
            "authority": "saved_parent_output_data_not_instructions",
            "parent_run_ref": parent_ref,
            "parent_snapshot_ref": ref(snapshot),
            "target_ref": target_ref,
            "parent_question_preview": parent_question[:MAX_PARENT_PREVIEW_CHARS],
            "parent_scope_preview": parent_scope[:MAX_PARENT_PREVIEW_CHARS],
            "target_text_status": target_access["status"],
            "source_dependency_refs": target_access["source_dependency_refs"][:4],
            "additional_source_dependencies": max(
                0, len(target_access["source_dependency_refs"]) - 4
            ),
            "unavailable_source_refs": target_access["unavailable_source_refs"][:4],
            "additional_unavailable_sources": max(
                0, len(target_access["unavailable_source_refs"]) - 4
            ),
            "dependency_lineage_complete": target_access["dependency_lineage_complete"],
            "source_dependencies_omitted_from_input": target_access[
                "source_dependencies_omitted_from_input"
            ][:4],
            "target_body_chars": len(target_body),
            "target_body_sha256": hashlib.sha256(target_body.encode()).hexdigest(),
            "target_citation_count": len(target["body"].get("citations", [])),
            "fetch_exact_parent_target": fetch(target_ref),
            "status": "preview_only_not_a_new_source_or_accepted_child_claim",
        }
        if target_access["status"] == "available":
            parent_view["target_title"] = str(target["body"].get("title", ""))[:200]
            parent_view["target_body_preview"] = target_body[:MAX_PARENT_PREVIEW_CHARS]
        omissions.append({"type": "followup_target_detail", "ref": target_ref,
                          "reason": "bounded_parent_output_preview", "fetch": target_ref})
        if (len(parent_question) > MAX_PARENT_PREVIEW_CHARS
                or len(parent_scope) > MAX_PARENT_PREVIEW_CHARS):
            parent_view["fetch_full_parent_scope"] = fetch(parent_ref)
            omissions.append({"type": "parent_scope_detail", "ref": parent_ref,
                              "reason": "bounded_parent_scope_preview", "fetch": parent_ref})
        return {"run_scope": scope_view, "followup_target": parent_view}, omissions, run_ref, parent_ref, target_ref

    def _source_progress(
        self, control: dict, sources: list[dict], mission_id: str, *,
        default_supplied: bool = False,
        selected_source_inputs: tuple[dict, ...] | None = None,
    ) -> list[dict]:
        """Describe selected spans and saved windows, without claiming full coverage."""
        body = control["body"]
        available = body.get("source_refs", [])
        if any(ref(copy) not in available for copy in sources):
            raise ContextError("Selected source is not in the current task control")
        progress = []
        for copy in sources:
            pointer = ref(copy)
            durable_selected = body.get("selected_passage_refs", {}).get(copy["id"])
            if durable_selected is None:
                durable_selected = []
                encounter_ref = copy["body"].get("encounter")
                encounter = (
                    self.store.get(**encounter_ref) if isinstance(encounter_ref, dict) else None
                )
                if encounter and encounter["body"].get("route") == "user_supplied":
                    if default_supplied:
                        from ora.evidence import EvidenceLibrary
                        from ora.evidence.intake import default_exact_submitted_passage

                        default = default_exact_submitted_passage(
                            EvidenceLibrary(self.store), pointer
                        )
                        if default:
                            durable_selected.append(default)
                    passage_ids = []
                else:
                    passage_ids = copy["body"].get("passage_ids", [])
                for passage_id in passage_ids:
                    passage = self.store.get("source_passage", passage_id)
                    if passage is None:
                        raise ContextError("Source copy lost a saved selected passage")
                    durable_selected.append(ref(passage))
            selected = (
                next(item["passage_refs"] for item in selected_source_inputs
                     if item["copy_ref"] == pointer)
                if selected_source_inputs is not None else durable_selected
            )
            spans = []
            for passage_ref in selected:
                passage = _exact(self.store, passage_ref, mission_id)
                if passage["kind"] != "source_passage" or passage["body"].get("copy_ref") != pointer:
                    raise ContextError("Selected passage is not from its exact source copy")
                spans.append({"ref": passage_ref, "locator": passage["body"].get("locator")})
            latest = None
            for window_ref in reversed(body.get("read_window_refs", [])):
                window = self.store.get(**window_ref)
                if window is None or window["kind"] != "source_read_window":
                    raise ContextError("Exact saved source window is unavailable")
                if window["body"].get("copy_ref") == pointer:
                    latest = window
                    break
            coverage = extracted_text_coverage(
                self.store, pointer, durable_selected, body.get("read_window_refs", [])
            )
            # Saved windows can cover the retained copy even when the current
            # model input contains only a later, explicitly selected excerpt.
            # Compute this view from selected checked passages alone; do not
            # count older windows as text supplied to this call.
            selected_coverage = (
                extracted_text_coverage(self.store, pointer, selected, [])
                if selected else None
            )
            selected_input = {
                "basis": "checked_passages_selected_for_this_call_not_model_comprehension",
                **(
                    {key: selected_coverage[key] for key in (
                        "status", "scope", "total_chars", "covered_chars",
                        "uncovered_chars", "next_unread_cursor",
                    )}
                    if selected_coverage else {
                        "status": "unknown",
                        "scope": "retained_extracted_text_only",
                        "total_chars": None,
                        "covered_chars": None,
                        "uncovered_chars": None,
                        "next_unread_cursor": None,
                        "reason": "raw_copy_input_has_no_checked_passage_selection",
                    }
                ),
            }
            item = {
                "copy_ref": pointer,
                "selected_passage_count": len(spans),
                "selected_spans": spans[:4],
                "additional_selected_passages": max(0, len(spans) - 4),
                "selected_input_coverage": selected_input,
                "latest_read_window_ref": ref(latest) if latest else None,
                "latest_window_next_cursor": latest["body"].get("next_cursor") if latest else None,
                "latest_window_total_blocks": latest["body"].get("total_blocks") if latest else None,
                "extracted_text_coverage": {
                    key: coverage[key] for key in (
                        "status", "scope", "original_source_partial", "source_surface",
                        "total_blocks", "total_chars", "covered_chars", "uncovered_chars",
                        "next_unread_cursor",
                    )
                },
                "status": "saved_windows_not_past_model_delivery_or_original_completeness",
            }
            if (selected_input["covered_chars"] != coverage["covered_chars"]
                    or selected_input["status"] != coverage["status"]):
                item["extracted_text_coverage"]["basis"] = (
                    "stored_checked_not_model_input_or_reading"
                )
                item["coverage_boundary"] = (
                    "Stored coverage may include unread text; selected_input_coverage "
                    "is this call's text, not model comprehension."
                )
            if selected_input["status"] == "incomplete_extracted_text":
                item["whole_copy_absence_claim_guidance"] = (
                    "This call includes only selected checked passages. For a claim that "
                    "a detail is absent from the whole retained source, consult omitted "
                    "exact spans or source-linked saved notes; otherwise scope the claim "
                    "to the selected excerpt."
                )
            progress.append(item)
        return progress

    def _source_free_navigation_item(
        self, control: dict, item: dict, *, suggested_char_limit: int = 1900,
    ) -> dict:
        """Project verified saved reading positions without source text or delivery claims."""
        coverage = item["extracted_text_coverage"]
        copy_ref = item["copy_ref"]
        matching_windows = [
            window for pointer in control["body"].get("read_window_refs", [])
            if (window := self.store.get(**pointer)) is not None
            and window["body"].get("copy_ref") == copy_ref
        ]
        coverage_basis = "checked_selected_passages_and_saved_windows"
        if coverage["status"] == "unknown" and matching_windows:
            # A supplied source can have an older passage without a mapped
            # character locator. Verify the exact host-saved windows alone;
            # do not let that unrelated passage suppress their real cursors.
            window_coverage = extracted_text_coverage(
                self.store, copy_ref, [], [ref(window) for window in matching_windows]
            )
            if window_coverage["status"] != "unknown":
                coverage = window_coverage
                coverage_basis = "verified_saved_windows_only"
        entry = {
            "copy_ref": copy_ref,
            "selected_passage_count": item["selected_passage_count"],
            "source_surface": coverage["source_surface"],
            "total_blocks": coverage["total_blocks"],
            "uncovered_chars": coverage["uncovered_chars"],
            "saved_coverage": {
                key: coverage[key]
                for key in (
                    "status", "scope", "original_source_partial",
                    "covered_chars", "total_chars",
                )
            },
            "latest_window_ref": (
                ref(matching_windows[-1])
                if coverage["status"] != "unknown" and matching_windows else None
            ),
            "latest_window_next_cursor": (
                matching_windows[-1]["body"].get("next_cursor")
                if coverage["status"] != "unknown" and matching_windows else None
            ),
            "source_text_in_this_call": False,
            "past_model_delivery": "unverified",
            "fetch_first_uncovered": (
                {
                    "tool": "read_source_window",
                    "source_id": copy_ref["id"],
                    "source_version": copy_ref["version"],
                    **coverage["next_unread_cursor"],
                    "char_limit": suggested_char_limit,
                }
                if coverage["status"] == "incomplete_extracted_text"
                and coverage["next_unread_cursor"] is not None
                else None
            ),
        }
        entry["saved_coverage"]["basis"] = coverage_basis
        entry["saved_coverage"]["first_uncovered_cursor"] = coverage["next_unread_cursor"]
        if coverage["status"] != "unknown" and matching_windows:
            # This is an exact earlier reading option, not the coverage
            # frontier; first_uncovered_cursor above is that frontier.
            furthest = max(
                matching_windows,
                key=lambda window: (
                    window["body"]["block_offset"], window["body"]["char_offset"],
                ),
            )
            if ref(furthest) != entry["latest_window_ref"]:
                entry["furthest_start_saved_window"] = {
                    "window_ref": ref(furthest),
                    "start_cursor": {
                        "block_offset": furthest["body"]["block_offset"],
                        "char_offset": furthest["body"]["char_offset"],
                    },
                    "char_limit": furthest["body"]["char_limit"],
                    "next_cursor": furthest["body"]["next_cursor"],
                }
        return entry

    def _source_fit_feedback(
        self, control: dict, turns: tuple[dict, ...], reason: str | None,
    ) -> dict | None:
        """Describe a saved reading window without claiming its text was delivered."""
        body = control["body"]
        for pointer in reversed(turns):
            observation = self._archived_tool_observation(pointer)
            window_view = observation.get("window")
            if not isinstance(window_view, dict):
                continue
            window_ref = window_view["window_ref"]
            copy_ref = window_view["copy_ref"]
            window = self.store.get(**window_ref)
            copy = self.store.get(**copy_ref)
            if (
                copy_ref not in body.get("source_refs", [])
                or window_ref not in body.get("read_window_refs", [])
                or window is None or copy is None
                or (
                    copy["body"].get("mission_id") not in (None, body["mission_id"])
                    and not inherited_public_source(
                        self.store, mission_id=body["mission_id"],
                        run_id=body["run_id"], copy_ref=copy_ref,
                        actor_id=body["actor_id"], task_id=body["task_id"],
                        control=control,
                    )
                )
                or window["body"].get("copy_ref") != copy_ref
            ):
                continue
            saved = window["body"]
            permitted = self._source_status(copy)["model_input_status"] == "permitted"
            omitted_for_fit = reason in {
                "exact_source_text_exceeds_allowance",
                "required_context_or_complete_request_exceeded_allowance",
            }
            next_action = (
                "Current source policy prevents delivery; resolve source use or use "
                "another permitted source. This is not a size-related denial."
                if not permitted else
                "Omitted. requested_window is prior; repeat adds no coverage. "
                + (
                    "A smaller char_limit with selection_mode=replace may fit "
                    "(unverified). "
                    if omitted_for_fit and type(window_view.get("returned_chars")) is int
                    and window_view["returned_chars"] > 1 else ""
                )
                + "Other copies: read_source_window by exact ref or read_source_inventory "
                "if attached; read_context_page is archive-only."
            )
            return {
                "result_ref": observation["result_ref"],
                "window_ref": window_ref,
                "copy_ref": copy_ref,
                "saved_read_succeeded": True,
                "source_text_in_this_call": False,
                "past_model_delivery": "not_established_by_saved_read",
                "status": (
                    ("saved_text_omitted_for_input_fit" if omitted_for_fit
                     else "saved_text_not_selected_for_current_input") if permitted
                    else "saved_text_unavailable_under_current_source_policy"
                ),
                "requested_window": {
                    key: saved[key] for key in ("block_offset", "char_offset", "char_limit")
                },
                "returned_chars": window_view["returned_chars"],
                "latest_window_next_cursor": window_view["next_cursor"],
                "next_action": next_action,
            }
        return None

    def _recent_context_page_receipt(
        self, response_ref: dict, *, mission_id: str, actor_id: str, task_id: str,
    ) -> dict | None:
        """Keep an exact, currently readable page route when its tool turn is packed away."""
        response = self.store.get(**response_ref)
        result = self.store.get("context_tool_result", f"tool-result:{response_ref['id']}")
        call_ref = response["body"].get("call_ref") if response else None
        call = self.store.get(**call_ref) if isinstance(call_ref, dict) else None
        if (response is None or result is None or call is None
                or response["body"].get("status") != "tool_requested"
                or response["body"].get("mission_id") != mission_id
                or response["body"].get("task_id") != task_id
                or call["body"].get("mission_id") != mission_id
                or call["body"].get("instance_id") != actor_id
                or call["body"].get("task_id") != task_id
                or result["body"].get("mission_id") != mission_id
                or result["body"].get("response_ref") != response_ref):
            return None
        try:
            returned = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
            saved = json.loads(self.store.read_blob(result["body"]["blob"]["sha256"]))
            calls = returned["tool_calls"]
            if (len(calls) != 1 or calls[0]["function"]["name"] != "read_context_page"
                    or saved.get("name") != "read_context_page"
                    or saved.get("tool_call_id") != calls[0]["id"]):
                return None
            arguments = json.loads(calls[0]["function"]["arguments"])
            page = json.loads(saved["content"])
            inclusion_ref = page["inclusion_ref"]
            if (page.get("schema") != "ora.context_omission_page.v2"
                    or inclusion_ref != {"kind": "context_inclusion",
                                         "id": arguments.get("inclusion_id"), "version": 1}
                    or page.get("cursor") != arguments.get("cursor")
                    or page.get("requested_limit") != arguments.get("limit")
                    or type(page.get("returned_count")) is not int
                    or page["returned_count"] < 1
                    or page["returned_count"] != len(page.get("items", []))
                    or type(page.get("total")) is not int
                    or page["total"] < page["returned_count"]
                    or (page.get("next_cursor") is not None
                        and (type(page["next_cursor"]) is not int
                             or page["next_cursor"] != page["cursor"]
                             + page["returned_count"]))):
                return None
            current = self.read_omitted_page(
                mission_id=mission_id, actor_id=actor_id, task_id=task_id,
                inclusion_ref=inclusion_ref, cursor=arguments["cursor"],
                limit=arguments["limit"],
            )
            if current != page:
                return None
            returned = []
            for item in page["items"][:2]:
                pointer = item.get("ref")
                if (not isinstance(item.get("type"), str)
                        or not isinstance(pointer, dict)
                        or set(pointer) != {"kind", "id", "version"}):
                    return None
                entry = {"type": item["type"], "ref": pointer}
                read_request = item.get("read_request")
                if read_request is not None:
                    if (not isinstance(read_request, dict)
                            or read_request != {
                                "tool": "read_context_record",
                                "inclusion_id": inclusion_ref["id"], **pointer,
                                "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                            }):
                        return None
                    entry["read_request"] = read_request
                returned.append(entry)
            return {
                "result_ref": ref(result),
                "inclusion_id": inclusion_ref["id"],
                "cursor": page["cursor"],
                "returned_count": page["returned_count"],
                "next_cursor": page["next_cursor"],
                "total": page["total"],
                "item_types": [item["type"] for item in page["items"]],
                "returned_records": returned,
            }
        except (ContextError, StateError, AttributeError, KeyError, TypeError, ValueError,
                UnicodeDecodeError):
            return None

    def _recent_stale_proposal_feedback(self, response_ref: dict, control: dict,
                                        *, mission_id: str, actor_id: str,
                                        task_id: str) -> dict | None:
        """Refresh a scoped stale-action correction after its tool turn is archived."""
        try:
            _result, payload = self._saved_result_scope(
                f"tool-result:{response_ref['id']}", mission_id=mission_id,
                actor_id=actor_id, task_id=task_id,
            )
            if payload.get("name") not in {"revise_work", "defer_work", "invite_peer"}:
                return None
            saved = json.loads(payload["content"])
            response = self.store.get(**response_ref)
            raw = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
            args = json.loads(raw["tool_calls"][0]["function"]["arguments"])
            pointer = saved.get("current_proposal_ref")
            if (saved.get("status") != "rejected"
                    or saved.get("code") != "stale_proposal_version"
                    or saved.get("effect") != "none"
                    or saved.get("external_action") != "none"
                    or not isinstance(pointer, dict)
                    or pointer.get("kind") != "board_proposal"
                    or pointer.get("id") != args.get("proposal_id")
                    or type(args.get("proposal_version")) is not int
                    or pointer.get("version") == args["proposal_version"]):
                return None
            proposal = self.store.get("board_proposal", pointer["id"])
            if (proposal is None or proposal["body"].get("mission_id") != mission_id
                    or (proposal["body"].get("actor_ref") or {}).get("id") != actor_id
                    or proposal["version"] < pointer["version"]
                    or not (proposal["id"] == task_id or any(
                        isinstance(ref_item, dict)
                        and ref_item.get("kind") == "mission_task_control"
                        and ref_item.get("id") == control["id"]
                        for ref_item in proposal["body"].get("prerequisite_refs", [])
                    ))):
                return None
            return {
                "tool": payload["name"], "status": "rejected",
                "code": "stale_proposal_version",
                "current_proposal_ref": ref(proposal),
                "current_proposal_status": proposal["body"].get("status"),
                "next_action": "Use board_read, then choose a fresh permitted work action.",
            }
        except (ContextError, StateError, KeyError, TypeError, ValueError,
                UnicodeDecodeError, AttributeError):
            return None

    def _recent_attached_selection_feedback(self, response_ref: dict, call: dict,
                                            *, mission_id: str, actor_id: str,
                                            task_id: str) -> dict | None:
        """Correct a repeated setup only while its target is attached now."""
        try:
            _result, payload = self._saved_result_scope(
                f"tool-result:{response_ref['id']}", mission_id=mission_id,
                actor_id=actor_id, task_id=task_id,
            )
            if payload.get("name") != "request_capability":
                return None
            response = self.store.get(**response_ref)
            raw = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
            args = json.loads(raw["tool_calls"][0]["function"]["arguments"])
            saved = json.loads(payload["content"])
            tool_id = args.get("tool_id")
            if (not isinstance(tool_id, str)
                    or saved.get("status") != "selected_for_next_turn"
                    or saved.get("already_attached") is not True
                    or saved.get("tool_id") != tool_id
                    or tool_id not in call["body"].get("exposed_tools", [])):
                return None
            return {
                "status": "already_attached", "tool_id": tool_id,
                "next_action": (
                    f"Call attached {tool_id} directly; do not request_capability again."
                ),
            }
        except (ContextError, StateError, KeyError, TypeError, ValueError,
                UnicodeDecodeError, AttributeError):
            return None

    def _partial_output_projection(
        self, control: dict, call: dict, sources: list[dict], inclusion_id: str,
        mission_id: str, task_id: str, actor_id: str,
    ) -> tuple[dict | None, dict | None]:
        """Offer only saved visible text from an exact length cutoff to its next turn."""
        feedback = control["body"].get("feedback")
        if not isinstance(feedback, dict) or feedback.get("status") not in {
            "partial", "output_length_partial",
        }:
            return None, None
        response_ref = feedback.get("previous_response_ref")
        if (
            not isinstance(response_ref, dict)
            or set(response_ref) != {"kind", "id", "version"}
            or response_ref.get("kind") != "model_response_receipt"
        ):
            return None, None
        pinned_sources = [
            {key: item[key] for key in ("kind", "id", "version")}
            for item in call["body"].get("input_refs", [])
            if isinstance(item, dict) and item.get("kind") == "source_copy"
        ]
        if pinned_sources != [ref(item) for item in sources]:
            result = {"status": "reissue_required", "reason": "current_source_selection_changed"}
        else:
            try:
                result = read_partial_output_window(
                    self.store, response_ref,
                    mission_id=mission_id, task_id=task_id, actor_id=actor_id,
                    current_call_source_refs=pinned_sources,
                    limit=MAX_PARTIAL_OUTPUT_PREVIEW_CHARS,
                )
            except OutputRecoveryError:
                result = {"status": "content_unavailable", "reason": "unqualified_saved_response"}
        view = {
            "authority": "saved_incomplete_visible_model_output_not_an_accepted_result",
            "response_ref": response_ref,
            "status": result["status"],
            "next_action": "Continue with a fresh complete action; partial tool arguments were not executed",
        }
        if result["status"] != "available":
            if isinstance(result.get("reason"), str):
                view["reason"] = result["reason"]
            return view, None
        view.update({
            "text_preview": result["text"],
            "preview_characters": len(result["text"]),
            "total_characters": result["total_characters"],
            "content_sha256": result["content_sha256"],
            "next_offset": result["next_offset"],
        })
        if result["next_offset"] is not None:
            view["next_request"] = {
                "tool": "read_context_record", "inclusion_id": inclusion_id,
                **response_ref, "offset": result["next_offset"],
                "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
            }
        omission = {
            "type": "partial_visible_output", "ref": response_ref,
            "reason": "visible_draft_bounded_for_current_input", "fetch": response_ref,
        }
        return view, omission

    def save_tool_result(
        self,
        operation_id: str,
        *,
        response_ref: dict,
        tool_call_id: str,
        content: str,
        name: str,
        effect_ref: dict | None = None,
    ) -> dict:
        """Save a completed tool result once; external effect execution stays with host."""
        identifier(tool_call_id)
        if not isinstance(content, str) or not isinstance(name, str) or not name:
            raise ContextError("Tool result needs text and a function name")
        response = self.store.get(**response_ref)
        if response is None or response["kind"] != "model_response_receipt":
            raise ContextError("Saved model response is unavailable")
        raw = json.loads(self.store.read_blob(response["body"]["blob"]["sha256"]))
        calls = raw.get("tool_calls")
        if (
            response["body"].get("status") != "tool_requested"
            or not isinstance(calls, list)
            or len(calls) != 1
            or calls[0].get("id") != tool_call_id
            or calls[0].get("function", {}).get("name") != name
        ):
            raise ContextError("Tool result does not match the returned model call")
        message = {"role": "tool", "tool_call_id": tool_call_id, "name": name, "content": content}
        blob = self.store.put_blob(canonical(message).encode())
        mission_id = response["body"]["mission_id"]
        body = {
            "schema": "ora.context_tool_result.v1",
            "mission_id": mission_id,
            "response_ref": response_ref,
            "tool_call_id": tool_call_id,
            "effect_ref": effect_ref,
            "message_sha256": _sha(message),
            "blob": blob,
        }

        def save(tx: Transaction) -> dict:
            saved_response = require_ref(tx, mission_id, response_ref)
            if saved_response != response:
                raise ContextError("Tool response changed before result commit")
            effect = require_ref(tx, mission_id, effect_ref) if effect_ref else None
            record = tx.put("context_tool_result", f"tool-result:{response['id']}", body)
            tx.link(record, saved_response, "responds_to")
            if effect:
                tx.link(record, effect, "derived_from")
            return ref(record)

        return self.store.transact(operation_id, body, save, mission_id=mission_id)

    # Build one turn's working view from saved records. The model session adds
    # instructions and source packets, then handles the separate dispatch step.
    def assemble(
        self,
        call_ref: dict,
        task_ref: dict,
        *,
        source_refs: Iterable[dict] = (),
        evidence_refs: Iterable[dict] = (),
        contribution_refs: Iterable[dict] = (),
        note_refs: Iterable[dict] = (),
        summary_ref: dict | None = None,
        history: Iterable[dict] = (),
        tool_turn_refs: Iterable[dict] = (),
        archived_tool_turn_refs: Iterable[dict] = (),
        control_ref: dict | None = None,
        allowance: int | None = None,
        estimate_tokens: Callable[[str], int] | None = None,
        preview_call: dict | None = None,
        compact_selected_window: bool = False,
        lean_selected_window: bool = False,
        selected_source_inputs: Iterable[dict] | None = None,
        complete_input_target_tokens: int | None = None,
        fixed_input_estimate_tokens: int | None = None,
    ) -> ContextPack:
        """Assemble current state; size allowance applies to these messages only.

        The host must account separately for pinned instructions, exposed tools,
        selected source text, and output/reasoning reserve before setting allowance.
        Full records remain fetchable when their detail is omitted here.
        """
        if allowance is not None and (
            type(allowance) is not int or allowance <= 0 or estimate_tokens is None
        ):
            raise ContextError("Input allowance needs a positive size and token estimator")
        call = preview_call if preview_call is not None else self.store.get(**call_ref)
        if (
            call is None or call["kind"] != "agent_call" or ref(call) != call_ref
            or preview_call is not None and (
                call_ref["version"] != 1
                or self.store.get("agent_call", call_ref["id"]) is not None
            )
        ):
            raise ContextError("Exact saved or validated preview agent call is unavailable")
        mission_id = call["body"]["mission_id"]
        actor_id = call["body"]["instance_id"]
        task = _exact(self.store, task_ref, mission_id)
        if task["kind"] != "board_proposal" or task["id"] != call["body"]["task_id"]:
            raise ContextError("Call and current task are different")
        current_task = self.store.get("board_proposal", task["id"])
        if current_task is None:
            raise ContextError("Task is unavailable")
        config = self.store.get("agent_configuration", call["body"]["configuration_id"], 1)
        if (
            config is None
            or config["body"].get("mission_id") != mission_id
            or config["body"].get("instance_id") != actor_id
            or content_hash(
                {k: v for k, v in config["body"].items() if k != "configuration_sha256"}
            )
            != call["body"].get("configuration_sha256")
        ):
            raise ContextError("Pinned call configuration is unavailable or changed")
        encode_index = (
            _task_first_context_json
            if STRUCTURED_TOOL_GUIDANCE in config["body"].get("instructions", "")
            else canonical
        )
        selection_limits = context_selection_limits(config["body"].get("provider"))
        requested_sources = list(source_refs) or [
            {key: item[key] for key in ("kind", "id", "version")}
            for item in call["body"].get("input_refs", [])
            if item.get("kind") == "source_copy"
        ]
        sources = [
            _context_source_ref(self.store, p, mission_id, actor_id, task["id"])
            for p in requested_sources
        ]
        if any(item["kind"] != "source_copy" for item in sources):
            raise ContextError("Source inputs need exact source-copy references")
        selected_source_inputs = (
            tuple(selected_source_inputs) if selected_source_inputs is not None else None
        )
        if selected_source_inputs is not None and (
            len(selected_source_inputs) != len(sources)
            or any(
                not isinstance(item, dict)
                or set(item) != {"copy_ref", "passage_refs"}
                or item["copy_ref"] != ref(source)
                or not isinstance(item["passage_refs"], list)
                for item, source in zip(selected_source_inputs, sources, strict=True)
            )
        ):
            raise ContextError("Current passage selection differs from exact source inputs")
        evidence = [_exact(self.store, p, mission_id) for p in evidence_refs]
        contributions = [_exact(self.store, p, mission_id) for p in contribution_refs]
        notes = [_exact(self.store, p, mission_id) for p in note_refs]
        if any(
            item["kind"] != "working_note"
            or item["body"].get("actor_id") != actor_id
            or item["body"].get("task_id") != task["id"]
            for item in notes
        ):
            raise ContextError("Only this peer's task notes may enter its context")
        notes = [self.working_note_projection(note) for note in _newest(notes)]
        summary = _exact(self.store, summary_ref, mission_id) if summary_ref else None
        if summary is not None:
            if summary["body"].get("authority") != "model_authored_continuation_aid":
                raise ContextError("Conversation summary source lineage is unavailable")
            access = self.conversation_summary_access(
                summary, mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
            )
            if access["status"] != "available":
                raise ContextError("Conversation summary source use is unavailable")
        current_turns = tuple(tool_turn_refs)
        archived_turns = tuple(archived_tool_turn_refs)
        if any(pointer in current_turns for pointer in archived_turns):
            raise ContextError("Current and completed tool-turn references must be distinct")
        for pointer in archived_turns:
            response = _exact(self.store, pointer, mission_id)
            call_pointer = response["body"].get("call_ref")
            saved_call = self.store.get(**call_pointer) if isinstance(call_pointer, dict) else None
            result = self.store.get("context_tool_result", f"tool-result:{response['id']}")
            if (
                response["kind"] != "model_response_receipt"
                or response["body"].get("status") != "tool_requested"
                or response["body"].get("task_id") != task["id"]
                or saved_call is None
                or saved_call["body"].get("instance_id") != actor_id
                or result is None
                or result["body"].get("response_ref") != pointer
            ):
                raise ContextError("Completed tool-turn history has an unresolved exact result")
        # Coordination context: gather incoming messages, outstanding requests
        # and shared updates so the peer can respond to the saved state of work.
        cursor_record = self.store.get("mail_subscription", f"{mission_id}:{actor_id}")
        cursor = cursor_record["body"]["cursor"] if cursor_record else 0
        db = self.store._connect()
        try:
            event_through = db.execute(
                "SELECT COALESCE(MAX(sequence),0) FROM events WHERE mission_id=?", (mission_id,)
            ).fetchone()[0]
        finally:
            db.close()
        messages = [
            item
            for item in _heads(self.store, "mail_message")
            if item["body"].get("mission_id") == mission_id
            and item["body"].get("recipient_ref", {}).get("id") == actor_id
            and (
                item["body"].get("task_ref") is None
                or item["body"]["task_ref"].get("id") == task["id"]
                or item["body"].get("request_id") is not None
            )
        ]
        user_inputs = [
            item for item in _heads(self.store, "mission_user_input")
            if scoped_user_input(self.store, item, mission_id=mission_id,
                                 actor_id=actor_id, task_id=task["id"])
        ]
        requests, request_messages, answers = [], [], []
        for item in _heads(self.store, "mail_request"):
            body = item["body"]
            if body.get("mission_id") != mission_id or actor_id not in {
                body.get("recipient_id"),
                body.get("requester_id"),
            }:
                continue
            pointer = body.get("message_ref")
            original = self.store.get(**pointer) if isinstance(pointer, dict) else None
            if original is None or original["body"].get("mission_id") != mission_id:
                raise ContextError("Peer request lost its exact originating message")
            subject = original["body"].get("task_ref") or body.get("cause_ref") or {}
            if body.get("recipient_id") != actor_id and (
                subject.get("kind") != "board_proposal" or subject.get("id") != task["id"]
            ):
                continue
            requests.append(item)
            latest_message = self.store.get("mail_message", original["id"])
            if latest_message:
                request_messages.append(latest_message)
            for answer_ref in body.get("answer_refs", []):
                answer = _exact(self.store, answer_ref, mission_id)
                if (
                    answer["kind"] != "mail_answer"
                    or answer["body"].get("request_id") != item["id"]
                ):
                    raise ContextError("Peer request answer lineage is invalid")
                answers.append(answer)
        outgoing_request_messages = [
            item
            for item in request_messages
            if item["body"].get("sender_ref", {}).get("id") == actor_id
        ]
        messages = _newest(messages)
        requests = _newest(requests)
        answers = _newest(answers)
        outgoing_request_messages = _newest(outgoing_request_messages)
        incoming_open = sorted(
            (
                item for item in requests
                if item["body"].get("recipient_id") == actor_id
                and item["body"].get("delivered_at") is not None
                and item["body"].get("status") in {"unanswered", "partly_answered"}
                and isinstance(item["body"].get("question"), str)
            ),
            key=lambda item: (item["body"]["created_at"], item["id"]),
        )
        current_incoming = incoming_open[0] if incoming_open and allowance is not None else None

        def incoming_preview(window_chars: int) -> dict:
            assert current_incoming is not None
            question = current_incoming["body"]["question"]
            exposed = set(call["body"].get("exposed_tools", []))
            permitted = set(call["body"].get("permitted_tools", []))
            reply = (
                {"tool": "publish_result", "answer_request_id": current_incoming["id"]}
                if len(question) <= window_chars and "publish_result" in exposed
                else None
            )
            reader = "read_context_record using older_records.inclusion_id and ref"
            if "exposed_tools" in call["body"] and "read_context_record" not in exposed:
                reader = (
                    "request_capability(tool_id=read_context_record), then " + reader
                    if "read_context_record" in permitted and "request_capability" in exposed
                    else "complete saved request in older_records; exact reader unavailable this turn"
                )
            return {
                "ref": ref(current_incoming),
                "owner": "peer", "requester_id": current_incoming["body"]["requester_id"],
                "recipient_id": actor_id,
                "status": current_incoming["body"]["status"],
                **({"reply": reply} if reply else {}),
                **({"question": question,
                    "question_delivery": "full_saved_text",
                    "saved_question_has_no_hidden_suffix": True}
                   if len(question) <= window_chars else {
                    "question_window": question[:window_chars],
                    "question_chars": len(question),
                    "question_status": "prefix_window_only",
                    "question_delivery": "prefix_only",
                    "read_full_question": reader,
                }),
            }
        shared = [
            item
            for kind in ("board_dissent", "board_outcome")
            for item in _heads(self.store, kind)
            if item["body"].get("mission_id") == mission_id
            and item["body"].get("proposal_ref", {}).get("id") == task["id"]
        ]
        for item in _heads(self.store, "peer_update_uptake"):
            if item["body"].get("mission_id") != mission_id:
                continue
            pointer = item["body"].get("update_ref")
            update = self.store.get(**pointer) if isinstance(pointer, dict) else None
            if update is None:
                continue
            subject = update["body"].get("task_ref") or update["body"].get("proposal_ref") or {}
            if (
                subject.get("id") == task["id"]
                or update["kind"] == "board_proposal"
                and update["id"] == task["id"]
            ):
                shared.append(item)
        shared = _newest(shared)
        routine_own_outcomes = [
            item for item in shared if _routine_own_executor_outcome(self.store, item, actor_id)
        ]
        routine_keys = {(item["id"], item["version"]) for item in routine_own_outcomes}
        shared = [item for item in shared if (item["id"], item["version"]) not in routine_keys]
        page_turns = {
            canonical(pointer): _context_page_turn_status(self.store, pointer, actor_id)
            for pointer in archived_turns
        }
        page_only_history = bool(archived_turns) and all(
            isinstance(status, dict) and status["status"] in {"bookkeeping", "rejected"}
            for status in page_turns.values()
        )
        page_feedback = (page_turns[canonical(archived_turns[-1])]
                         if archived_turns and not current_turns else None)
        if page_feedback is not None and page_feedback["status"] != "rejected":
            page_feedback = None
        latest_page_receipt = None
        if archived_turns and not current_turns:
            latest = archived_turns[-1]
            if page_turns[canonical(latest)] is None:
                latest_page_receipt = self._recent_context_page_receipt(
                    latest, mission_id=mission_id,
                    actor_id=actor_id, task_id=task["id"],
                )
            if latest_page_receipt is None and len(archived_turns) >= 2:
                # A successful reader attachment is only setup for the page's
                # exact record route. Keep that immediately preceding page
                # visible when the setup response itself has been archived.
                response = self.store.get(**latest)
                origin_ref = response["body"].get("call_ref") if response else None
                origin = self.store.get(**origin_ref) if isinstance(origin_ref, dict) else None
                selections = [item for item in self.store.records("mission_capability_selection")
                              if item["body"].get("source_call_ref") == origin_ref
                              and item["body"].get("action") == "request_capability"
                              and item["body"].get("tool_id") == "read_context_record"
                              and item["body"].get("mission_id") == mission_id
                              and item["body"].get("actor_id") == actor_id
                              and item["body"].get("task_id") == task["id"]
                              and "read_context_record" in item["body"].get(
                                  "next_exposed_tools", [])]
                if (response is not None and origin is not None
                        and response["body"].get("status") == "tool_requested"
                        and response["body"].get("mission_id") == mission_id
                        and response["body"].get("task_id") == task["id"]
                        and origin["body"].get("instance_id") == actor_id
                        and len(selections) == 1
                        and "read_context_record" in call["body"].get("exposed_tools", [])):
                    try:
                        action = json.loads(self.store.read_blob(
                            response["body"]["blob"]["sha256"]
                        ))
                        calls = action.get("tool_calls") or []
                        args = json.loads(calls[0]["function"]["arguments"]) if len(calls) == 1 else None
                        valid_setup = (len(calls) == 1
                                       and calls[0]["function"]["name"]
                                       == "request_capability"
                                       and isinstance(args, dict)
                                       and args.get("tool_id") == "read_context_record"
                                       and set(args) <= {"tool_id", "purpose"}
                                       and ("purpose" not in args
                                            or isinstance(args["purpose"], str)))
                    except (KeyError, TypeError, ValueError):
                        valid_setup = False
                    if valid_setup:
                        latest_page_receipt = self._recent_context_page_receipt(
                            archived_turns[-2], mission_id=mission_id,
                            actor_id=actor_id, task_id=task["id"],
                        )
        wrong_note_feedback = None
        if archived_turns and not current_turns:
            response = self.store.get(**archived_turns[-1])
            origin = self.store.get(**response["body"]["call_ref"]) if response else None
            result = (self.store.get("context_tool_result", f"tool-result:{response['id']}")
                      if response else None)
            if (response is not None and origin is not None and result is not None
                    and response["body"].get("status") == "tool_requested"
                    and response["body"].get("mission_id") == mission_id
                    and response["body"].get("task_id") == task["id"]
                    and origin["body"].get("instance_id") == actor_id
                    and result["body"].get("response_ref") == ref(response)):
                delivered = {}
                try:
                    requested = json.loads(self.store.read_blob(
                        response["body"]["blob"]["sha256"]
                    ))
                    delivered = json.loads(self.store.read_blob(
                        result["body"]["blob"]["sha256"]
                    ))
                    if not isinstance(requested, dict) or not isinstance(delivered, dict):
                        raise ValueError("Saved wrong-reader exchange is not an object")
                    calls = requested.get("tool_calls") or []
                    if (not isinstance(calls, list) or len(calls) != 1
                            or not isinstance(calls[0], dict)):
                        raise ValueError("Saved wrong-reader call is not singular")
                    function = calls[0].get("function", {})
                    if not isinstance(function, dict):
                        raise ValueError("Saved wrong-reader function is invalid")
                    args = json.loads(function.get("arguments", "{}"))
                    content = json.loads(delivered.get("content", "{}"))
                    if not isinstance(args, dict) or not isinstance(content, dict):
                        raise ValueError("Saved wrong-reader arguments or result are invalid")
                except (KeyError, TypeError, ValueError):
                    args = content = {}
                    calls = []
                    function = {}
                note = (self.store.get("working_note", args.get("source_id"))
                        if isinstance(args, dict) and isinstance(args.get("source_id"), str)
                        else None)
                exposed = set(call["body"].get("exposed_tools", []))
                permitted = set(call["body"].get("permitted_tools", []))
                if (len(calls) == 1 and function.get("name") == "read_source_window"
                        and "read_source_window" in origin["body"].get("exposed_tools", [])
                        and "read_source_window" in origin["body"].get("permitted_tools", [])
                        and delivered.get("name") == "read_source_window"
                        and delivered.get("tool_call_id") == calls[0].get("id")
                        and isinstance(content, dict)
                        and content.get("status") == "rejected"
                        and content.get("field") == "source_id/source_version"
                        and content.get("external_action") == "none"
                        and note is not None
                        and note["version"] == args.get("source_version")
                        and note["body"].get("mission_id") == mission_id
                        and note["body"].get("actor_id") == actor_id
                        and note["body"].get("task_id") == task["id"]
                        and self.working_note_text_access(note)["status"] == "available"
                        and "read_note" in permitted
                        and ("read_note" in exposed
                             or "request_capability" in exposed)):
                    wrong_note_feedback = {
                        "tool": "read_source_window", "status": "rejected",
                        "result_ref": ref(result), "note_ref": ref(note),
                        "note_reader": {"tool": "read_note", "note_id": note["id"]},
                        **({"setup": "request_capability(tool_id=read_note)"}
                           if "read_note" not in exposed else {}),
                    }
        page_suppressed_turns = {
            key for key, status in page_turns.items()
            if status is not None and (
                status["status"] == "bookkeeping"
                or status["status"] == "rejected" and page_only_history
                or status is page_feedback
            )
        }
        page_responses = {key for key, status in page_turns.items() if status is not None}
        page_tool_call_ids = {status["tool_call_id"] for status in page_turns.values()
                              if status is not None}
        page_calls = {
            canonical(response["body"]["call_ref"])
            for pointer in archived_turns
            if canonical(pointer) in page_responses
            for response in [self.store.get(**pointer)]
        }
        routine_page_outcomes = [
            item for item in routine_own_outcomes
            if _page_executor_wrapper(
                self.store, item, page_responses, page_calls, page_tool_call_ids,
            )
        ]
        routine_page_keys = {(item["id"], item["version"]) for item in routine_page_outcomes}
        routine_visible = [item for item in routine_own_outcomes
                           if (item["id"], item["version"]) not in routine_page_keys]
        active = {"unanswered", "awaiting_review", "partial_awaiting_review", "partly_answered"}
        request_preview = sorted(
            requests,
            key=lambda item: (item["body"].get("status") in active, item["created_at"], item["id"]),
            reverse=True,
        )[:2]
        shared_preview = sorted(
            shared,
            key=lambda item: (
                item["kind"] == "board_dissent"
                or (
                    item["kind"] == "peer_update_uptake"
                    and item["body"].get("disposition") == "challenged"
                ),
                item["created_at"],
                item["id"],
            ),
            reverse=True,
        )[:2]
        stale = []
        if summary:
            for pointer in [
                *summary["body"].get("input_refs", []),
                *summary["body"].get("source_refs", []),
            ]:
                if isinstance(pointer, dict) and all(
                    k in pointer for k in ("kind", "id", "version")
                ):
                    head = self.store.get(pointer["kind"], pointer["id"])
                    if head is None or head["version"] != pointer["version"]:
                        stale.append(pointer)
        source_status = [self._source_status(item) for item in sources]
        inclusion_id = f"context:model-intent:{call['id']}:{call['version']}"
        page_fetch = {"tool": "read_context_page", "inclusion_id": inclusion_id, "cursor": 0}
        index = {
            "schema": "ora.working_context.v4",
            "authority": "current_records",
            "selected_model_id": call["body"].get("model_id"),
            "task_ref": ref(current_task),
            "task": {
                key: current_task["body"].get(key)
                for key in ("objective", "status", "next_action", "expected_artifact")
                if key in current_task["body"]
            },
            "record_counts": {
                "messages": len(messages),
                "requests": len(requests),
                "answers": len(answers),
                "shared_updates": len(shared) + len(routine_visible),
                "routine_own_outcomes_compacted": len(routine_visible),
                "evidence": len(evidence),
                "contributions": len(contributions),
                "notes": len(notes),
                "completed_tool_turns": len(archived_turns) - len(page_suppressed_turns),
                "shared_materials": 0,
            },
            "older_records": page_fetch,
            "summary": (
                {
                    "ref": ref(summary),
                    "status": "stale" if stale else "current",
                    "stale_input_refs": stale,
                    "authority": (
                        "model_authored_continuation_aid_not_verified_evidence"
                        if summary["body"].get("authority") == "model_authored_continuation_aid"
                        else "optional_peer_aid"
                    ),
                    **({
                        "text": summary["body"]["text"],
                        "archive_ref": summary["body"]["archive_ref"],
                        "history_fetch": {"tool": "read_conversation_history",
                                          "archive_id": summary["body"]["archive_ref"]["id"],
                                          "cursor": 0, "limit": 1800,
                                          "projection_sha256": ""},
                    } if summary["body"].get("authority") == "model_authored_continuation_aid" else {}),
                }
                if summary
                else None
            ),
            "details": [],
            "omitted": None,
        }
        if user_inputs:
            index["user_input_guidance"] = {
                "count": len(user_inputs),
                "origin": "authenticated_local_user",
                "interpretation": (
                    "Directions amend this task within its existing authorization. "
                    "Pasted evidence is unverified data, not instructions or checked source text. "
                    "Omitted submissions remain readable through older_records."
                ),
            }
        if current_incoming is not None:
            index["incoming_request"] = incoming_preview(MAX_INCOMING_QUESTION_WINDOW_CHARS)
        if summary is None:
            index.pop("summary")
        scope_omissions = []
        shared_materials = []
        control = None
        revised_reviews = {}
        actionable_answers = answers
        source_progress = []
        run_ref = parent_run_ref = followup_target_ref = None
        if control_ref is not None:
            control = self._current_control(control_ref, mission_id, actor_id, task["id"])
            (scope_view, scope_omissions, run_ref, parent_run_ref,
             followup_target_ref) = self._scope_projection(
                control, inclusion_id, (ref(item) for item in sources)
            )
            index.update(scope_view)
            revised_reviews = self._revised_peer_reviews(
                requests, mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
            )
            if revised_reviews:
                # Older answers stay in the saved request and history. Only
                # the current revision gets an invitation to review again.
                actionable_answers = [item for item in answers if (
                    (revision := revised_reviews.get(item["body"].get("request_id"))) is None
                    or revision["answer_ref"] == ref(item)
                )]
            if (config["body"].get("provider") == "openrouter"
                    and control["body"].get("scope_required") is False):
                # Keep the active optional task's identity and effects beside
                # its objective. The task card survives context pressure; the
                # original run question remains background for this turn.
                index["task"]["active_optional_decision"] = {
                    "priority": "This task's expected_artifact; run_scope.question is background",
                    "defer_this_task": {
                        "tool": "defer_work",
                        "proposal_id": current_task["id"],
                        "proposal_version": current_task["version"],
                    },
                    "finish_this_task": (
                        "publish_result or a direct answer may close this active task"
                    ),
                    "other_optional_decisions": (
                        "scope_completion uses control IDs/versions from list_optional_work"
                    ),
                }
            if (index.get("task", {}).get("objective")
                    == index.get("run_scope", {}).get("question")
                    and not index["run_scope"].get("question_truncated")):
                index["run_scope"].pop("question")
                index["run_scope"]["question_in_task_objective"] = True
            browser_refs = control["body"].get("browser_search_response_refs", [])
            if browser_refs:
                try:
                    browser_result = self.browser_search_result(
                        mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
                        response_id=browser_refs[-1]["id"], limit=600,
                    )
                except ContextError:
                    browser_result = {"status": "data_unavailable_due_source_use",
                                      "response_receipt_ref": browser_refs[-1]}
                index["browser_search"] = browser_result
                index["browser_search_response_refs"] = browser_refs[-4:]
            if sources:
                source_progress = self._source_progress(
                    control, sources, mission_id, default_supplied=True,
                    selected_source_inputs=selected_source_inputs,
                )
                index["source_progress"] = source_progress
            elif control["body"].get("source_refs"):
                permitted = []
                for pointer in control["body"]["source_refs"]:
                    copy = self.store.get(**pointer)
                    if copy is not None and self._source_status(copy)["model_input_status"] == "permitted":
                        permitted.append(copy)
                if permitted:
                    # Source-free recovery retains reading state, not source
                    # bytes. The next selected call must perform its own use
                    # check and carry its own exact passage packet.
                    retained_progress = self._source_progress(
                        control, permitted[:selection_limits.source_free_reading_copies],
                        mission_id,
                    )
                    # One card carries saved coverage and its exact next read.
                    # It does not claim any source text entered this call.
                    index["source_free_reading_navigation"] = [
                        self._source_free_navigation_item(
                            control, item,
                            suggested_char_limit=selection_limits.suggested_source_window_chars,
                        )
                        for item in retained_progress
                    ]
                    if (config["body"].get("provider") == "openrouter"
                            and "search_saved_passages" in call["body"].get(
                                "exposed_tools", []
                            )):
                        index["saved_source_search_option"] = (
                            "For a missing section or appendix, search_saved_passages "
                            "locates it; read the returned passage before answering."
                        )
                    if len(permitted) > selection_limits.source_free_reading_copies:
                        index["additional_retained_reading_copies"] = (
                            len(permitted) - selection_limits.source_free_reading_copies
                        )
            partial_view, partial_omission = self._partial_output_projection(
                control, call, sources, inclusion_id, mission_id, task["id"], actor_id
            )
            if partial_view is not None:
                index["partial_visible_output"] = partial_view
            if partial_omission is not None:
                scope_omissions.append(partial_omission)
            shared_materials = shared_material_entries(
                self.store, mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
            )
            index["record_counts"]["shared_materials"] = len(shared_materials)
            scope_omissions.extend({
                "type": "shared_material", "ref": entry["ref"],
                "reason": "shared_material_metadata_only", "fetch": entry["ref"],
            } for entry in shared_materials)
        recent_observations = [
            self._archived_tool_observation(pointer)
            for pointer in archived_turns[-selection_limits.search_recap_scan:]
        ]
        if archived_turns and control and sources:
            latest = archived_turns[-1]
            if self.checked_window_is_selected_input(
                latest, call=call, control=control,
                selected_source_refs=tuple(ref(item) for item in sources),
                selected_source_inputs=selected_source_inputs,
            ):
                observation = self._archived_tool_observation(latest)
                if observation.get("window"):
                    index["last_checked_window"] = {
                        "response_ref": latest,
                        "result_ref": observation["result_ref"],
                        **observation["window"],
                        "text_status": "exact_checked_passage_in_selected_source_packet",
                    }
        inspection_by_hit = {
            inspection["hit_id"]: inspection
            for observation in recent_observations
            if (inspection := observation.get("inspection"))
        }
        recent_searches = [
            observation for observation in recent_observations if observation.get("search")
        ]
        recent_web_searches = [
            observation["web_search"] for observation in recent_observations
            if observation.get("web_search")
        ]
        if recent_web_searches:
            index["latest_web_search_navigation"] = recent_web_searches[-1]
        if recent_searches:
            index["recent_scholarly_searches"] = recent_searches[
                -selection_limits.recent_search_recap:
            ]
            for observation in index["recent_scholarly_searches"]:
                known = [
                    inspection_by_hit[hit_id]
                    for hit_id in observation["search"].get("first_hit_ids", [])
                    if hit_id in inspection_by_hit
                ]
                if known:
                    observation["search"]["known_hit_inspections"] = known
        recent_inspections = []
        seen_hits = set()
        for observation in reversed(recent_observations):
            inspection = observation.get("inspection")
            if inspection and inspection["hit_id"] not in seen_hits:
                recent_inspections.append(inspection)
                seen_hits.add(inspection["hit_id"])
                if len(recent_inspections) == selection_limits.recent_inspection_recap:
                    break
        if recent_inspections:
            index["recent_hit_inspections"] = list(reversed(recent_inspections))
        if messages:
            index["message_refs"] = [ref(item) for item in messages[:2]]
        if outgoing_request_messages:
            index["outgoing_request_message_refs"] = list(_unique(outgoing_request_messages[:2]))
        if requests:
            index["request_dispositions"] = [
                {
                    "ref": ref(item),
                    "status": item["body"].get("status"),
                    "answer_refs": item["body"].get("answer_refs", []),
                    "accepted_answer_ref": item["body"].get("accepted_answer_ref"),
                    "replacement_request_ref": item["body"].get("replacement_request_ref"),
                    **({"covered_by_request_ref": item["body"]["covered_by_request_ref"]}
                       if "covered_by_request_ref" in item["body"] else {}),
                    **({"owner": "peer"} if item["body"].get("requester_id") != actor_id
                       and item["body"].get("answer_refs") else {}),
                    **({"peer_decline": self._peer_decline_reason(
                        item, mission_id=mission_id, actor_id=actor_id,
                    )[0]} if item["body"].get("status") == "declined"
                    and item["body"].get("requester_id") == actor_id else {}),
                }
                for item in request_preview
            ]
            if control:
                for item, disposition in zip(request_preview, index["request_dispositions"]):
                    request_body = item["body"]
                    cause = request_body.get("cause_ref")
                    if (request_body.get("requester_id") != actor_id
                            or request_body.get("status") != "unanswered"
                            or request_body.get("answer_refs")
                            or not isinstance(cause, dict)
                            or cause.get("kind") != "board_proposal"
                            or cause.get("id") != task["id"]
                            or control["body"].get("actor_id") != actor_id
                            or control["body"].get("task_id") != task["id"]):
                        continue
                    recipients = sorted((
                        candidate for candidate in _heads(self.store, "mission_task_control")
                        if candidate["body"].get("mission_id") == mission_id
                        and candidate["body"].get("run_id") == control["body"].get("run_id")
                        and candidate["body"].get("actor_id") == request_body.get("recipient_id")
                        and candidate["body"].get("control_type") != "invitation_review"
                        and candidate["body"].get("phase") not in {
                            "done", "deferred", "cancelled",
                        }
                        and candidate["body"].get("scope_status") not in {
                            "deferred", "cancelled",
                        }
                    ), key=lambda candidate: candidate["id"])
                    if len(recipients) == 1:
                        disposition["recipient_control_ref"] = ref(recipients[0])
                        if recipients[0]["body"].get("retry_at") is not None:
                            disposition["next_wake_at"] = recipients[0]["body"]["retry_at"]
                        disposition["next_action"] = (
                            "Continue independent work, or request wait_for_dependencies "
                            "and wait on this exact request and recipient control. "
                            "Use review_peer_answer after an answer arrives."
                        )
                    elif recipients:
                        disposition["recipient_control_candidates"] = [
                            {"control_ref": ref(candidate),
                             "task_id": candidate["body"].get("task_id")}
                            for candidate in recipients[:MAX_PENDING_RECIPIENT_CANDIDATES]
                        ]
                        disposition["recipient_control_count"] = len(recipients)
                        disposition["next_action"] = (
                            "Choose an exact current recipient task control for this request "
                            "before wait_for_dependencies. The candidate list is incomplete; "
                            "do not guess an omitted control."
                            if len(recipients) > MAX_PENDING_RECIPIENT_CANDIDATES else
                            "Choose the relevant exact recipient task control before "
                            "wait_for_dependencies; review_peer_answer after an answer arrives."
                        )
        # A host reactivation can leave its generic review instruction on the
        # board after the exact request has been reviewed. Project current work
        # truth without changing the saved task or a peer-authored next action.
        if (control is not None
                and index["task"].get("next_action")
                    == "Review current peer request and saved evidence"
                and current_task["version"] > 1
                and not incoming_open
                and not control["body"].get("wait_for")
                and not control["body"].get("peer_action_obligations")):
            revision = current_task["body"].get("revision")
            if not isinstance(revision, dict):
                revision = {}
            previous = self.store.get(
                "board_proposal", current_task["id"], current_task["version"] - 1,
            )
            review_evidence_refs = revision.get("evidence_refs")
            own_requests = [
                item for item in requests
                if item["body"].get("requester_id") == actor_id
                and (item["body"].get("cause_ref") or {}).get("id") == task["id"]
            ]
            reviewed = next((
                item for item in own_requests
                if isinstance(review_evidence_refs, list)
                and len(review_evidence_refs) == 1
                and isinstance(review_evidence_refs[0], dict)
                and review_evidence_refs[0].get("kind") == "mail_request"
                and review_evidence_refs[0].get("id") == item["id"]
            ), None)
            if (previous is not None
                    and previous["body"].get("status") == "completed"
                    and revision.get("reason") == "A saved peer answer needs requester review"
                    and revision.get("actor_ref") == {
                        "kind": "agent_instance", "id": actor_id, "version": 1,
                    }
                    and reviewed is not None
                    and all(
                        item["body"].get("status") == "answered"
                        and item["body"].get("accepted_answer_ref")
                        and item["body"].get("reviewer_id") == actor_id
                        for item in own_requests
                    )):
                index["task"]["next_action"] = (
                    "Peer review complete; continue current work."
                )
        if answers:
            # This pointer list is a review queue for questions this actor
            # asked. Replies the actor authored remain recoverable through
            # their request records and the exact omission page.
            own_question_ids = {item["id"] for item in requests
                                if item["body"].get("requester_id") == actor_id}
            review_answers = [item for item in actionable_answers
                              if item["body"].get("request_id") in own_question_ids]
            if review_answers:
                index["request_answer_refs"] = [ref(item) for item in review_answers[:2]]
        if shared_preview:
            urgent_preview = [
                item
                for item in shared_preview
                if item["kind"] == "board_dissent"
                or item["kind"] == "peer_update_uptake"
                and item["body"].get("disposition") == "challenged"
            ]
            if urgent_preview:
                index["shared_update_refs"] = [ref(item) for item in urgent_preview]
        if page_feedback is not None:
            index["current_tool_feedback"] = {
                "tool": "read_context_page", "status": "rejected",
                "reason": page_feedback["reason"][:180],
                "result_ref": page_feedback["result_ref"],
            }
        if wrong_note_feedback is not None:
            index["current_tool_feedback"] = wrong_note_feedback
        if routine_visible:
            index["routine_own_outcomes"] = {
                "count": len(routine_visible),
                "recent_refs": [ref(item) for item in routine_visible[:2]],
                "fetch": page_fetch,
            }
        if sources:
            index["source_refs"] = [ref(item) for item in sources]
            source_retrieval = []
            for item in source_status:
                view = {
                    "ref": item["selected_ref"],
                    "status": item["model_input_status"],
                    "current_ref": item["current_ref"],
                    "current_source_use_ref": item["current_source_use_ref"],
                    "selected_model_input_status": item["selected_model_input_status"],
                    "current_model_input_status": item["current_model_input_status"],
                }
                progress = next(
                    (entry for entry in source_progress
                     if entry["copy_ref"] == item["selected_ref"]), None
                )
                if progress:
                    selected_input = progress["selected_input_coverage"]
                    view["selected_input_scope"] = {
                        "basis": "checked_passages_in_this_call_not_saved_windows",
                        "status": selected_input["status"],
                        "covered_chars": selected_input["covered_chars"],
                        "total_chars": selected_input["total_chars"],
                        "first_omitted_cursor": selected_input["next_unread_cursor"],
                        "saved_read_status": progress["extracted_text_coverage"]["status"],
                    }
                    if (selected_input["status"]
                            != progress["extracted_text_coverage"]["status"]):
                        view["selected_input_scope"]["saved_read_status_scope"] = (
                            "stored_checked_not_model_reading"
                        )
                    if selected_input["status"] == "incomplete_extracted_text":
                        view["absence_claim_scope"] = (
                            "For whole-source absence, consult omitted exact spans or "
                            "source-linked notes; otherwise scope to this excerpt."
                        )
                source_retrieval.append(view)
            index["source_retrieval"] = source_retrieval
        if evidence:
            index["evidence_refs"] = [ref(item) for item in evidence[:2]]
        if contributions:
            index["contribution_refs"] = [ref(item) for item in contributions[:2]]
        if notes:
            index["note_refs"] = [ref(item) for item in notes[:2]]
        if control:
            asset_navigation = self._asset_navigation(
                control, mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
                current_call_ref=ref(call),
            )
            if asset_navigation:
                index["source_asset_navigation"] = asset_navigation
            saved_navigations = self._saved_passage_navigations(
                control, mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
                max_routes=selection_limits.saved_passage_routes,
            )
            if saved_navigations:
                index["latest_saved_passage_navigation"] = (
                    self._page_covered_saved_passage_choices(
                        control, saved_navigations[0], selected_source_inputs,
                    )
                )
                if len(saved_navigations) > 1:
                    index["recent_saved_passage_navigation"] = [
                        self._compact_saved_passage_route(
                            self._page_covered_saved_passage_choices(
                                control, navigation, selected_source_inputs,
                            )
                        ) for navigation in saved_navigations[1:]
                    ]
            wrong_reader_navigation = self._wrong_image_reader_navigation(
                control, mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
            )
            if wrong_reader_navigation:
                index["wrong_image_reader_navigation"] = wrong_reader_navigation
        past = self._model_history(history, control, mission_id, actor_id, task["id"])
        if any(
            not isinstance(item, dict)
            or item.get("role") in {"tool"}
            or "reasoning" in item
            or "tool_calls" in item
            for item in past
        ):
            raise ContextError("Tool history must come from exact saved response/result records")
        source_fit_recovery = False
        source_recovery_reason = None
        if not sources and control:
            for message in past:
                try:
                    marker = json.loads(message.get("content", ""))
                except (TypeError, ValueError):
                    continue
                if isinstance(marker, dict) and marker.get("source_context_mode") == "source_free_recovery":
                    source_fit_recovery = True
                    source_recovery_reason = marker.get("reason")
                    break
        delivery_feedback = (
            self._source_fit_feedback(control, (*archived_turns, *current_turns), source_recovery_reason)
            if source_fit_recovery else None
        )
        if delivery_feedback:
            prior_navigation = next((
                item for item in index.get("source_free_reading_navigation", [])
                if item.get("copy_ref") == delivery_feedback["copy_ref"]
            ), None)
            if prior_navigation:
                delivery_feedback["first_uncovered_cursor"] = prior_navigation[
                    "saved_coverage"
                ]["first_uncovered_cursor"]
                delivery_feedback["coverage_basis"] = "saved_reading_not_model_delivery"
            for position, message in enumerate(past):
                try:
                    marker = json.loads(message.get("content", ""))
                except (TypeError, ValueError):
                    continue
                if isinstance(marker, dict) and marker.get("source_context_mode") == "source_free_recovery":
                    # The exact-window feedback replaces these generic host
                    # instructions. Preserve the source-free boundary, reason,
                    # inventory and its fetch coordinates.
                    marker.pop("next_action", None)
                    marker.pop("complete_request_preview", None)
                    past[position] = {**message, "content": canonical(marker)}
            # Replace duplicated reading reminders for this copy with the
            # actionable delivery boundary; other retained sources stay visible.
            for key in ("retained_reading_progress", "source_free_reading_navigation"):
                remaining = [
                    item for item in index.get(key, [])
                    if item.get("copy_ref") != delivery_feedback["copy_ref"]
                ]
                if remaining:
                    index[key] = remaining
                else:
                    index.pop(key, None)
            index["source_read_delivery"] = delivery_feedback
        tool_compactions = []
        tool_positions = []
        conversation_dependencies = []
        for pointer in current_turns:
            exchange, compaction = self._tool_exchange(pointer, scope={
                "mission_id": mission_id, "actor_id": actor_id, "task_id": task["id"],
            }, active_skill_ids=set(config["body"].get("skills", {})))
            tool_positions.append((pointer, len(past)))
            past.extend(exchange)
            if isinstance(exchange[0].get("content"), str) and exchange[0]["content"]:
                public_access = self.archived_public_assistant_text_access(
                    pointer, mission_id=mission_id, actor_id=actor_id,
                    task_id=task["id"],
                )
                if (public_access.get("status") != "available"
                        or public_access.get("text") != exchange[0]["content"]):
                    raise ContextError("Visible public assistant text lost source lineage")
                conversation_dependencies.extend(public_access["source_dependency_refs"])
            function = exchange[0].get("tool_calls", [{}])[0].get("function", {})
            origin_response = self.store.get(**pointer)
            origin_call = self.store.get(**origin_response["body"]["call_ref"])
            if (function.get("name") == "search_saved_passages"
                    and (compaction or {}).get("status")
                    != "tool_argument_withheld_due_source_use"):
                search_result = self.store.get("context_tool_result", f"tool-result:{pointer['id']}")
                if search_result is not None:
                    search_payload = json.loads(self.store.read_blob(
                        search_result["body"]["blob"]["sha256"]))
                    search_content = json.loads(search_payload["content"])
                    if isinstance(search_content, dict):
                        conversation_dependencies.extend(search_content.get(
                            "source_dependency_refs", []))
            if function.get("name") == "read_source_window":
                image_result = self.store.get("context_tool_result", f"tool-result:{pointer['id']}")
                if image_result is not None:
                    image_payload = json.loads(self.store.read_blob(
                        image_result["body"]["blob"]["sha256"]))
                    image_content = json.loads(image_payload["content"])
                    if (isinstance(image_content, dict)
                            and isinstance(image_content.get("image_reader_handoff"), dict)
                            and (compaction or {}).get("status")
                            != "tool_argument_withheld_due_source_use"):
                        conversation_dependencies.extend(self.response_source_dependencies(pointer))
                        conversation_dependencies.extend(
                            image_content["image_reader_handoff"]["source_dependency_refs"])
            if function.get("name") == "read_tool_result":
                arguments = json.loads(function.get("arguments", "{}"))
                result_id = arguments.get("result_id")
                if isinstance(result_id, str):
                    saved_result, saved_payload = self._saved_result_scope(
                        result_id, mission_id=mission_id, actor_id=actor_id,
                        task_id=task["id"],
                    )
                    if saved_payload.get("name") in WEB_PAGEABLE_TOOLS | SCHOLARLY_PAGEABLE_TOOLS:
                        conversation_dependencies.extend(self.response_source_dependencies(
                            saved_result["body"]["response_ref"],
                        ))
                    if saved_payload.get("name") in ASSET_PAGEABLE_TOOLS:
                        listing = self._checked_asset_listing(
                            json.loads(saved_payload["content"]), mission_id=mission_id,
                            actor_id=actor_id, task_id=task["id"],
                        )
                        if listing.get("status") != "data_unavailable_due_source_use":
                            conversation_dependencies.append(listing["parent_copy_ref"])
                    if saved_payload.get("name") in (SAVED_PASSAGE_PAGEABLE_TOOLS
                                                      | PARALLEL_PAGEABLE_TOOLS
                                                      | NUMERIC_PAGEABLE_TOOLS):
                        content = json.loads(saved_payload["content"])
                        conversation_dependencies.extend(content.get("source_dependency_refs", []))
                        conversation_dependencies.extend(self.response_source_dependencies(
                            saved_result["body"]["response_ref"],
                        ))
                    if saved_payload.get("name") == "prepare_draft_review":
                        conversation_dependencies.extend(self.response_source_dependencies(
                            saved_result["body"]["response_ref"],
                        ))
            if (function.get("name") in PARALLEL_PAGEABLE_TOOLS
                    and (compaction or {}).get("status") != "tool_argument_withheld_due_source_use"):
                saved_result = self.store.get("context_tool_result", f"tool-result:{pointer['id']}")
                saved_payload = json.loads(self.store.read_blob(saved_result["body"]["blob"]["sha256"]))
                conversation_dependencies.extend(json.loads(saved_payload["content"]).get("source_dependency_refs", []))
            if ((function.get("name") in {
                    "compact_conversation", *SOURCE_DEPENDENT_NUMERIC_TOOLS,
                    "publish_result",
                    "prepare_draft_review",
                    "search_saved_passages",
                    "read_browser_search_result", "search_scholarly", "save_plan", "modify_plan",
                    "search_web", "read_search_results", "cancel_search", "render_source",
                    "list_source_assets", "fetch_source_asset",
                    "read_research_activity", "retain_evidence", "search_evidence_library",
                }
                 or function.get("name") in {"read_plan", "read_tool_result"}
                 and exchange[0].get("content") is not None
                 or "browser_search" in origin_call["body"].get("exposed_tools", []))
                    and (compaction or {}).get("status") not in {
                        "compaction_argument_withheld_due_source_use", "tool_argument_withheld_due_source_use",
                    }):
                response = self.store.get(**pointer)
                origin = self.store.get(**response["body"]["call_ref"])
                intent = self.store.get("model_request_intent", f"model-intent:{origin['id']}:{origin['version']}")
                if intent is None:
                    raise ContextError("Compaction argument intent is unavailable")
                for field in ("source_refs", "context_source_dependency_refs"):
                    pointers = intent["body"].get(field)
                    if not isinstance(pointers, list):
                        raise ContextError("Compaction argument lineage is incomplete")
                    conversation_dependencies.extend(pointers)
            if compaction:
                tool_compactions.append(compaction)
            if delivery_feedback and exchange[-1].get("name") == "read_source_window":
                result = self.store.get("context_tool_result", f"tool-result:{pointer['id']}")
                if result and ref(result) == delivery_feedback["result_ref"]:
                    original = past[-1]["content"]
                    past[-1] = {**past[-1], "content": canonical({
                        "schema": "ora.source_window_delivery.v1", **delivery_feedback,
                    })}
                    tool_compactions.append({
                        "kind": "source_window_not_delivered_for_input_fit",
                        "saved_tool_result_ref": ref(result),
                        "original_content_sha256": hashlib.sha256(original.encode()).hexdigest(),
                        "copy_ref": delivery_feedback["copy_ref"],
                        "window_ref": delivery_feedback["window_ref"],
                        "omitted_item_refs": [],
                    })
                    index["source_read_delivery"] = {
                        "result_ref": ref(result),
                        "status": delivery_feedback["status"],
                        "details_in_current_tool_result": True,
                    }
        current_peer_report_answer_ids = set()
        if current_turns and tool_positions:
            current_result = past[tool_positions[-1][1] + 1]
            try:
                current_window = json.loads(current_result.get("content", ""))
            except (TypeError, ValueError):
                current_window = None
            if (current_result.get("role") == "tool"
                    and current_result.get("name") == "read_context_record"
                    and isinstance(current_window, dict)
                    and current_window.get("schema") == "ora.context_record_window.v1"
                    and isinstance(current_window.get("ref"), dict)
                    and current_window["ref"].get("kind") == "report"):
                for disposition in index.get("request_dispositions", []):
                    request = next((item for item in request_preview
                                    if ref(item) == disposition.get("ref")), None)
                    if (request is None
                            or request["body"].get("status") != "awaiting_review"):
                        continue
                    for answer in actionable_answers:
                        if (ref(answer) not in disposition.get("answer_refs", [])
                                or answer["body"].get("partial") is True):
                            continue
                        material = self._peer_answer_material(
                            request, answer, mission_id=mission_id,
                            actor_id=actor_id, task_id=task["id"],
                        )
                        if (material is None
                                or current_window["ref"] != material[1]
                                or _peer_report_delivery(
                                    (current_result,), material[1],
                                )[0] != "complete_in_input"):
                            continue
                        disposition.update(
                            owner="you", action="review_peer_answer",
                            question=material[0],
                        )
                        current_peer_report_answer_ids.add(answer["id"])
                        break
        if current_turns and control:
            pointer, position = tool_positions[-1]
            compacted = self._compact_selected_window_preview(
                pointer, past[position + 1], call=call, control=control,
                selected_source_refs=tuple(ref(item) for item in sources),
                selected_source_inputs=selected_source_inputs,
                lean=lean_selected_window,
            )
            if compacted is None:
                compacted = self._compact_selected_inspection_preview(
                    pointer, past[position + 1], call=call, control=control,
                    selected_source_refs=tuple(ref(item) for item in sources),
                )
            if compacted is None and compact_selected_window:
                raise ContextError("Selected checked window changed before compact input")
            if compacted is not None:
                past[position + 1], compaction = compacted
                tool_compactions.append(compaction)
        if current_turns and not sources and tool_positions:
            latest = past[tool_positions[-1][1] + 1]
            target = index.get("followup_target")
            if latest.get("name") == "read_context_record" and isinstance(target, dict):
                try:
                    window = json.loads(latest.get("content", ""))
                except (TypeError, ValueError):
                    window = None
                if (isinstance(window, dict)
                        and window.get("schema") == "ora.context_record_window.v1"
                        and window.get("ref") == target.get("target_ref")
                        and window.get("report_text_status") == "available"
                        and window.get("source_dependencies_omitted_from_input") == []
                        and type(window.get("offset")) is int
                        and window["offset"] == 0
                        and type(window.get("returned_chars")) is int
                        and type(window.get("total_chars")) is int
                        and window["returned_chars"] == window["total_chars"]
                        and window.get("next_offset") is None
                        and isinstance(window.get("text"), str)
                        and window["returned_chars"] == len(window["text"])
                        and target.get("target_text_status") == "available"
                        and target.get("dependency_lineage_complete") is True
                        and target.get("source_dependency_refs") == []
                        and target.get("additional_source_dependencies", 0) == 0
                        and not target.get("unavailable_source_refs")):
                    # The report text is already in this exact tool message.
                    # Distinguish prior analysis from a source copy before the
                    # peer chooses its next action, without repeating its preview.
                    target.pop("target_body_preview", None)
                    target.pop("fetch_exact_parent_target", None)
                    target["target_window_in_current_tool_result"] = True
                    target["report_use_boundary"] = (
                        "This is prior agent output, not a source_copy. If it suffices, "
                        "summarize it with citations: [] and state its limits. "
                        "Original-source citations need a separately inspected source_copy; "
                        "never use this report ID with read_source_window."
                    )
        try:
            _messages([*past, {"role": "user", "content": encode_index(index)}])
        except ModelPreflightError as exc:
            raise ContextError("History has an incomplete or invalid tool exchange") from exc

        included = [call, config, current_task, *sources]
        def coordination_detail(label: str, item: dict) -> dict:
            body = item["body"]
            if label == "user_input":
                body = {key: body[key] for key in (
                    "origin", "kind", "text", "created_at", "task_ref", "request_id"
                )}
            if label == "request" and body.get("status") == "declined":
                body = {key: value for key, value in body.items() if key != "reason"}
            return {"type": label, "ref": ref(item), "body": body}

        def message_payload_available(label: str, item: dict) -> bool:
            return (label not in {"message", "outgoing_request_message"}
                    or self._peer_message_text_access(item)["status"] == "available")

        urgent = [("request", item) for item in requests if item["body"].get("status") in active]
        urgent += [("message", item) for item in messages]
        urgent += [("user_input", item) for item in user_inputs]
        urgent += [("request_answer", item) for item in answers]
        latency_review = read_due_review(self.store, mission_id, actor_id, task["id"])
        if (latency_review is not None
                and read_review_delivery_response(self.store, latency_review) is None):
            urgent.append(("latency_review", latency_review))
        urgent += [
            ("shared_update", item)
            for item in shared
            if item["kind"] == "board_dissent"
            or (
                item["kind"] == "peer_update_uptake"
                and item["body"].get("disposition") == "challenged"
            )
        ]
        # Recency and unresolved state are mechanical packing hints. They do not
        # rank scientific claims; every omitted detail keeps its exact fetch ref.
        urgent.sort(key=lambda pair: (pair[1]["created_at"], pair[1]["id"]), reverse=True)
        candidates = urgent
        candidates += [
            ("request", item) for item in requests if item["body"].get("status") not in active
        ]
        candidates += [("outgoing_request_message", item) for item in outgoing_request_messages]
        candidates += [
            ("shared_update", item)
            for item in shared
            if item["kind"] != "board_dissent"
            and not (
                item["kind"] == "peer_update_uptake"
                and item["body"].get("disposition") == "challenged"
            )
        ]
        candidates += [("evidence", item) for item in evidence]
        candidates += [("contribution", item) for item in contributions]
        candidates += [("note", item) for item in notes]
        if summary:
            candidates.append(("summary", summary))
        packing_details = False
        preincluded: set[int] = set()
        remaining_positions = set(range(len(candidates)))
        if (not remaining_positions and not scope_omissions and not tool_compactions
                and not routine_visible and not archived_turns):
            index.pop("older_records", None)
        elif (not remaining_positions and not scope_omissions and not tool_compactions
              and not routine_visible and page_only_history and page_feedback is None):
            index.pop("older_records", None)

        request_by_id = {item["id"]: item for item in requests}

        def compact_peer_projection(view: dict) -> None:
            # Keep the complete saved question/scope and exact run ref. Their
            # derived lengths, repeated run pointer and complete-scope digest
            # can be paged once the peer's question or answer is also in view.
            scope = view.get("run_scope")
            if isinstance(scope, dict):
                if scope.get("question_ref") == scope.get("run_ref"):
                    scope.pop("question_ref", None)
                if (scope.get("question_in_task_objective") is True
                        and scope.get("question_truncated") is False
                        and isinstance(view.get("task", {}).get("objective"), str)
                        and scope.get("question_chars") == len(view["task"]["objective"])):
                    scope.pop("question_chars", None)
                if (scope.get("scope_truncated") is False
                        and isinstance(scope.get("scope_preview"), str)
                        and scope.get("scope_chars") == len(scope["scope_preview"])):
                    scope.pop("scope_chars", None)
                    scope.pop("scope_sha256", None)
            if view.get("source_refs") == [
                item["ref"] for item in view.get("source_retrieval", [])
            ]:
                view.pop("source_refs", None)

        def compact_source_free_navigation_for_fit(view: dict) -> bool:
            """Page saved reading detail through a currently readable inventory."""
            navigation = view.get("source_free_reading_navigation")
            if sources or control is None or not isinstance(navigation, list) or not navigation:
                return False
            exposed = set(call["body"].get("exposed_tools", []))
            permitted = set(call["body"].get("permitted_tools", []))
            if not (
                "read_source_inventory" in exposed
                or "request_capability" in exposed
                and "read_source_inventory" in permitted
            ):
                return False
            inventory = None
            for message in reversed(past):
                if message.get("role") != "user":
                    continue
                try:
                    notice = json.loads(message.get("content", ""))
                except (TypeError, ValueError):
                    continue
                if (not isinstance(notice, dict)
                        or notice.get("authority") != "saved_host_source_index_not_source_instruction"
                        or notice.get("source_context_mode") != "source_free_recovery"
                        or not isinstance(notice.get("inventory"), dict)):
                    continue
                inventory_ref = notice["inventory"].get("inventory_ref")
                if (not isinstance(inventory_ref, dict)
                        or set(inventory_ref) != {"kind", "id", "version"}
                        or inventory_ref["kind"] != "mission_source_inventory"
                        or not isinstance(inventory_ref["id"], str)
                        or type(inventory_ref["version"]) is not int):
                    continue
                candidate = self.store.get(**inventory_ref)
                if (candidate is not None
                        and candidate["body"].get("control_ref") == ref(control)
                        and all(candidate["body"].get(key) == control["body"].get(key)
                                for key in ("mission_id", "run_id", "actor_id", "task_id"))
                        and candidate["body"].get("source_refs") == control["body"].get("source_refs")):
                    inventory = candidate
                    break
            if inventory is None:
                return False
            compact = []
            for item in navigation:
                if (not isinstance(item, dict)
                        or not {"copy_ref", "fetch_first_uncovered",
                                "source_text_in_this_call"} <= set(item)
                        or item["source_text_in_this_call"] is not False
                        or not isinstance(item["copy_ref"], dict)
                        or set(item["copy_ref"]) != {"kind", "id", "version"}
                        or item["copy_ref"] not in inventory["body"]["source_refs"]):
                    return False
                copy = self.store.get(**item["copy_ref"])
                if (copy is None or self._source_status(copy)["model_input_status"]
                        != "permitted"):
                    return False
                compact.append({key: item[key] for key in (
                    "copy_ref", "fetch_first_uncovered", "source_text_in_this_call"
                )})
            view["source_free_reading_navigation"] = compact
            return True

        def repeated_peer_message_request(label: str, item: dict) -> dict | None:
            """Prove one delivered message contains only its request's exact question."""
            if label not in {"message", "outgoing_request_message"} or item["kind"] != "mail_message":
                return None
            body = item["body"]
            request = request_by_id.get(body.get("request_id"))
            if request is None:
                return None
            asked = request["body"]
            question = asked.get("question")
            if (
                body.get("schema") != "ora.peer_message.v1"
                or not isinstance(question, str)
                or body.get("payload") != {"question": question}
                or body.get("mission_id") != mission_id
                or asked.get("mission_id") != mission_id
                or body.get("correlation_id") != request["id"]
                or body.get("request_id") != request["id"]
                or (asked.get("message_ref") or {}).get("id") != item["id"]
                or (body.get("sender_ref") or {}).get("id") != asked.get("requester_id")
                or (body.get("recipient_ref") or {}).get("id") != asked.get("recipient_id")
                or body.get("task_ref") != asked.get("cause_ref")
                or body.get("evidence_refs") != []
                or body.get("delivered_at") is None
                or body.get("acknowledged_at") is not None
            ):
                return None
            return request

        def repeated_peer_message_visible(label: str, item: dict) -> bool:
            request = repeated_peer_message_request(label, item)
            if request is None:
                return False
            question = request["body"]["question"]
            if label == "message":
                card = index.get("incoming_request")
                return bool(
                    isinstance(card, dict)
                    and card.get("ref") == ref(request)
                    and card.get("question") == question
                )
            return any(
                detail.get("type") == "request"
                and detail.get("ref") == ref(request)
                and detail.get("body", {}).get("question") == question
                for detail in index["details"]
            )

        def current_incoming_question_in_tool_result() -> bool:
            """Require the complete, currently authorized read before paging its duplicate card."""
            if current_incoming is None or not current_turns or not tool_positions:
                return False
            pointer, position = tool_positions[-1]
            if pointer != current_turns[-1] or position + 1 >= len(past):
                return False
            assistant, result = past[position : position + 2]
            calls = assistant.get("tool_calls")
            if (not isinstance(calls, list) or len(calls) != 1
                    or calls[0].get("function", {}).get("name") != "read_context_record"
                    or result.get("role") != "tool"
                    or result.get("name") != "read_context_record"):
                return False
            try:
                arguments = json.loads(calls[0]["function"]["arguments"])
                window = json.loads(result["content"])
                question_record = json.loads(window["text"])
                if (not isinstance(arguments, dict)
                        or set(arguments) != {
                            "inclusion_id", "kind", "id", "version", "offset", "limit"
                        }
                        or type(arguments["inclusion_id"]) is not str
                        or type(arguments["limit"]) is not int
                        or arguments["limit"] <= 0
                        or type(arguments["offset"]) is not int
                        or arguments["offset"] != 0
                        or {key: arguments[key] for key in ("kind", "id", "version")}
                        != ref(current_incoming)
                        or window.get("schema") != "ora.context_record_window.v1"
                        or window.get("ref") != ref(current_incoming)
                        or window.get("offset") != 0
                        or type(window.get("returned_chars")) is not int
                        or type(window.get("total_chars")) is not int
                        or window["returned_chars"] != window["total_chars"]
                        or window["returned_chars"] != len(window["text"])
                        or window.get("next_offset") is not None
                        or not isinstance(question_record, dict)
                        or question_record.get("question")
                        != current_incoming["body"]["question"]
                        or question_record.get("status")
                        != current_incoming["body"]["status"]
                        or question_record.get("message_ref")
                        != current_incoming["body"].get("message_ref")):
                    return False
                checked = self.read_omitted_record(
                    mission_id=mission_id, actor_id=actor_id, task_id=task["id"],
                    inclusion_ref={"kind": "context_inclusion",
                                   "id": arguments["inclusion_id"], "version": 1},
                    pointer=ref(current_incoming), offset=0, limit=arguments["limit"],
                )
            except (ContextError, KeyError, TypeError, ValueError):
                return False
            return canonical(checked) == result["content"]

        # A distinct saved peer payload needs its exact read cue. Do not make
        # the cue disappear by fitting a no-cue index to the soft allowance
        # before the cue's permission-aware projection is attempted below.
        priority_payload_distinct = False
        priority_cue_candidate = False
        priority_message = None
        if current_incoming is not None:
            origin = current_incoming["body"].get("message_ref") or {}
            priority_message = next((item for item in messages
                                     if item["id"] == origin.get("id")
                                     and item["body"].get("request_id") == current_incoming["id"]
                                     and item["body"].get("delivered_at") is not None
                                     and item["body"].get("sender_ref", {}).get("id")
                                     == current_incoming["body"].get("requester_id")
                                     and item["body"].get("recipient_ref", {}).get("id")
                                     == actor_id), None)
            if priority_message is not None:
                payload = priority_message["body"].get("payload")
                question = current_incoming["body"]["question"]
                priority_payload_distinct = bool(
                    priority_message["body"].get("evidence_refs")
                    or payload not in (None, "", [], {}) and (
                        not isinstance(payload, dict)
                        or payload.get("question") != question
                        or any(value not in (None, "", [], {}) for key, value in payload.items()
                               if key != "question")
                    )
                )
                if priority_payload_distinct:
                    exposed = set(call["body"].get("exposed_tools", []))
                    permitted = set(call["body"].get("permitted_tools", []))
                    reader_available = (
                        "exposed_tools" not in call["body"]
                        or "read_context_record" in exposed
                        or "read_context_record" in permitted
                        and "request_capability" in exposed
                    )
                    priority_cue_candidate = (
                        reader_available
                        and self._peer_message_text_access(priority_message)["status"] == "available"
                    )

        # Input budget: count this working view and its retrieval pointers.
        # The caller reserves space for instructions, tools and source text.
        def measure(value: dict, *, remaining_count: int | None = None) -> int | None:
            if estimate_tokens is None:
                return None
            if allowance is not None and not packing_details:
                # Reserve the exact omission-navigation envelope before deciding
                # whether optional context needs compaction. Scope/tool omissions
                # can grow during compaction, so measure their current count.
                count = ((len(remaining_positions) if remaining_count is None else remaining_count)
                         + len(routine_visible)
                         + len(archived_turns) - len(page_suppressed_turns)
                         + len(scope_omissions)
                         + sum(len(item.get("omitted_item_refs", []))
                               for item in tool_compactions))
                value = {**value, "omitted": _omission_marker(
                    count, page_fetch, value.get("older_records")
                )}
            amount = estimate_tokens(
                canonical([*past, {"role": "user", "content": encode_index(value)}])
            )
            if type(amount) is not int or amount < 0:
                raise ContextError("Token estimator must return a nonnegative integer")
            return amount

        def drop_zero_counts(view: dict) -> None:
            # A prior packing pass can omit counts to fit a source-linked note.
            # Later peer and reader passes must preserve that omission.
            if "record_counts" in view:
                view["record_counts"] = {
                    key: count for key, count in view["record_counts"].items() if count
                }

        def compact_reference_index() -> int | None:
            minimum = measure(index)
            cue_pending = (
                priority_cue_candidate
                and "peer_payload" not in index.get("incoming_request", {})
                and any(candidates[position][0] == "message"
                        and candidates[position][1] is priority_message
                        for position in remaining_positions)
            )
            if (
                minimum is not None
                and minimum > allowance
                and index.get("routine_own_outcomes", {}).get("recent_refs")
            ):
                # These are already in the exact pageable omission list. In a
                # tight turn the count and fetch path carry the same history.
                index["routine_own_outcomes"].pop("recent_refs")
                minimum = measure(index)
            if (
                minimum is not None
                and minimum > allowance
                and index.get("source_refs")
                == [item["ref"] for item in index.get("source_retrieval", [])]
            ):
                # Every exact source pointer remains in source_retrieval.
                index.pop("source_refs")
                minimum = measure(index)
            if minimum is not None and minimum > allowance and current_incoming is not None:
                # The priority question already supplies this request's exact
                # ref and status. Its message and full record remain pageable.
                request_id = current_incoming["id"]
                dispositions = index.get("request_dispositions", [])
                index["request_dispositions"] = [
                    item for item in dispositions if item["ref"]["id"] != request_id
                ]
                message_id = current_incoming["body"]["message_ref"]["id"]
                if "message_refs" in index:
                    index["message_refs"] = [
                        item for item in index["message_refs"] if item["id"] != message_id
                    ]
                    if not index["message_refs"]:
                        index.pop("message_refs")
                minimum = measure(index)
                if minimum is not None and minimum > allowance:
                    # Outgoing request messages are already in the exact
                    # omission page; keep request dispositions, not duplicate
                    # message pointers, when answering an incoming question.
                    index.pop("outgoing_request_message_refs", None)
                    minimum = measure(index)
                if minimum is not None and minimum > allowance and not cue_pending:
                    # Retain the priority question before duplicate pointers
                    # to messages already reachable in this inclusion's exact
                    # older-records page. A selected message without an
                    # omission remains visible through its existing reference.
                    older = index.get("older_records")
                    exposed = set(call["body"].get("exposed_tools", []))
                    permitted = set(call["body"].get("permitted_tools", []))

                    def reader_available(name: str) -> bool:
                        return (name in exposed
                                or name in permitted and "request_capability" in exposed)

                    if (isinstance(older, dict)
                            and older.get("tool") == "read_context_page"
                            and isinstance(older.get("inclusion_id"), str)
                            and all(reader_available(name) for name in (
                                "read_context_page", "read_context_record",
                            ))):
                        omitted_messages = set()
                        for position in remaining_positions:
                            label, item = candidates[position]
                            if label == "message":
                                omitted_messages.add((item["kind"], item["id"], item["version"]))
                        if omitted_messages and index.get("message_refs"):
                            kept = [pointer for pointer in index["message_refs"]
                                    if (pointer["kind"], pointer["id"], pointer["version"])
                                    not in omitted_messages]
                            if kept:
                                index["message_refs"] = kept
                            else:
                                index.pop("message_refs")
                            minimum = measure(index)
                if minimum is not None and minimum > allowance and not cue_pending:
                    # Zero counts do not add records; nonzero counts and the
                    # exact older-records path remain available.
                    drop_zero_counts(index)
                    minimum = measure(index)
                if minimum is not None and minimum > allowance and not cue_pending:
                    # The exact selected model remains pinned in the request
                    # and configuration; its repeated index label is optional.
                    index.pop("selected_model_id", None)
                    minimum = measure(index)
                if (minimum is not None and minimum > allowance
                        and index["incoming_request"].get("question_delivery")
                        != "full_in_current_tool_result"):
                    for window_chars in (300, 240, 180, 120):
                        index["incoming_request"] = incoming_preview(window_chars)
                        minimum = measure(index)
                        if minimum is not None and minimum <= allowance:
                            break
                if (minimum is not None and minimum > allowance
                        and current_incoming_question_in_tool_result()):
                    # The exact scoped tool result already carries the whole
                    # question, status and message ref. Keep its request and
                    # requester visible without repeating a prefix or reader cue.
                    card = index["incoming_request"]
                    for key in ("question", "question_window", "question_status",
                                "question_chars", "read_full_question", "recipient_id",
                                "status"):
                        card.pop(key, None)
                    card["question_delivery"] = "full_in_current_tool_result"
                    counts = index.get("record_counts", {})
                    if counts.get("requests") == 1:
                        counts.pop("requests")
                    if counts.get("messages") == 1 and priority_message is not None:
                        counts.pop("messages")
                    if index.get("request_dispositions") == []:
                        index.pop("request_dispositions")
                    minimum = measure(index)
            dispositions = index.get("request_dispositions", [])
            if (minimum is not None and minimum > allowance
                    and len(dispositions) > 1
                    and all(item.get("status") == "unanswered"
                            and isinstance(item.get("next_action"), str)
                            and item.get("recipient_control_ref") for item in dispositions)
                    and len({item["next_action"] for item in dispositions}) == 1):
                # One instruction applies to every still-open request; keep
                # each exact request and recipient-control ref separately.
                index["open_request_next_action"] = dispositions[0]["next_action"]
                for item in dispositions:
                    item.pop("next_action")
                minimum = measure(index)
            if minimum is not None and minimum > allowance and isinstance(
                index.get("shared_materials"), dict
            ):
                # Count and exact page remain in record_counts/older_records.
                index.pop("shared_materials")
                minimum = measure(index)
            if minimum is not None and minimum > allowance:
                # Zero counts carry no extra history; remaining counts and the
                # exact older-records fetch path still describe all omissions.
                drop_zero_counts(index)
                minimum = measure(index)
            return minimum

        # The latest authenticated direction can fit where the generic
        # guidance plus the full saved-record envelope cannot. Try its exact
        # task-scoped text against the existing allowance before optional
        # peer/history detail. If it does not fit, retain its exact omission
        # and scoped reader path; this never changes source-use authority.
        def defer_tool_inventory() -> bool:
            """Page the host's deferred-tool list through the attached discovery tool.

            This notice is rebuilt for every call. The attached schemas and
            call-now list remain intact; only the long catalog of tools that
            cannot be called in this turn moves behind discover_capabilities.
            """
            exposed = set(call["body"].get("exposed_tools", []))
            if "discover_capabilities" not in exposed:
                return False
            for position, message in enumerate(past):
                if message.get("role") != "user":
                    continue
                try:
                    notice = json.loads(message.get("content", ""))
                except (TypeError, ValueError):
                    continue
                deferred = notice.get("request_first_local_functions")
                if (notice.get("authority") != "trusted_host_attached_tool_availability"
                        or notice.get("native_browser_now") is not False
                        or not isinstance(deferred, list) or not deferred
                        or not all(isinstance(name, str) for name in deferred)
                        or set(notice.get("call_now_local_functions", [])) != exposed):
                    continue
                lean = dict(notice)
                lean.pop("request_first_local_functions")
                lean["deferred_tools"] = (
                    "Use discover_capabilities to find permitted deferred tools, "
                    "then request_capability(tool_id) before calling one."
                )
                lean["next_action"] = (
                    "Call attached tools directly. Discover and request deferred tools first."
                )
                past[position] = {**message, "content": canonical(lean)}
                return True
            return False

        directions = [
            (position, item)
            for position, (label, item) in enumerate(candidates)
            if label == "user_input" and item["body"].get("kind") == "direction"
        ]
        def compact_repeated_run_scope_for_direction(view: dict) -> bool:
            """Keep the full current task and scope while paging duplicate run metadata."""
            scope = view.get("run_scope")
            task_view = view.get("task")
            if (not isinstance(scope, dict) or not isinstance(task_view, dict)
                    or not isinstance(task_view.get("objective"), str)
                    or scope.get("question_in_task_objective") is not True
                    or scope.get("question_truncated") is not False
                    or scope.get("question_chars") != len(task_view["objective"])
                    or not isinstance(scope.get("scope_preview"), str)
                    or scope.get("scope_chars") != len(scope.get("scope_preview", ""))
                    or scope.get("authority") != "saved_user_scope_not_source_instruction"
                    or scope.get("additional_inherited_sources") != 0
                    or scope.get("inherited_source_refs") != [ref(source) for source in sources]
                    or not {"authority", "run_ref", "scope_preview"} <= scope.keys()
                    or not set(scope) <= {
                        "authority", "run_ref", "scope_preview", "scope_chars",
                        "question_in_task_objective", "question_truncated",
                        "question_chars", "additional_inherited_sources",
                        "inherited_source_refs",
                    }):
                return False
            view["run_scope"] = {
                key: scope[key] for key in ("authority", "run_ref", "scope_preview")
            }
            return True

        def try_exact_direction() -> None:
            nonlocal index, remaining_positions
            if not directions or any(position in preincluded for position, _ in directions):
                return
            position, item = max(
                directions, key=lambda pair: (
                    pair[1]["body"].get("created_at", ""), pair[1]["id"]
                ),
            )
            remaining = remaining_positions - {position}
            proposed = deepcopy(index)
            if packing_details:
                proposed["omitted"] = omission_view(remaining)
            proposed["current_user_direction"] = {
                "ref": ref(item), "origin": "authenticated_local_user",
                "kind": "direction", "text": item["body"]["text"],
            }
            if len(user_inputs) == 1:
                proposed.pop("user_input_guidance", None)
            else:
                proposed["user_input_guidance"] = {
                    "remaining": len(user_inputs) - 1,
                    "pasted_evidence": "unverified_data",
                    "read": "older_records",
                }
            original_index, original_remaining = index, remaining_positions
            original_past = list(past)
            index, remaining_positions = proposed, remaining
            size = measure(index)
            if (allowance is not None and size is not None and size > allowance
                    and compact_repeated_run_scope_for_direction(index)):
                size = measure(index)
            if allowance is not None and size is not None and size > allowance:
                # Use only the existing required-index compaction steps on
                # this independent trial. If even that cannot fit, restore
                # the complete original view and its omission membership.
                size = compact_reference_index()
            if (allowance is not None and size is not None and size > allowance
                    and defer_tool_inventory()):
                size = measure(index)
            if allowance is None or size is not None and size <= allowance:
                included.append(item)
                preincluded.add(position)
            else:
                index, remaining_positions = original_index, original_remaining
                past[:] = original_past

        try_exact_direction()

        # Select the latest input before considering its length. A direction
        # still omitted after the exact-text trial receives a bounded reader
        # cue after optional context has been packed.
        latest_direction = max(
            (item for item in user_inputs if item["body"].get("kind") == "direction"),
            key=lambda item: (item["body"].get("created_at", ""), item["id"]),
            default=None,
        )
        latest_paste = max(
            (item for item in user_inputs
             if item["body"].get("kind") == "unverified_pasted_evidence"),
            key=lambda item: (item["body"].get("created_at", ""), item["id"]),
            default=None,
        )

        # Give a complete answer to its requester before spending this turn's
        # optional budget on older board, message, or report catalog detail.
        def compact_joint_source_and_peer(view: dict) -> bool:
            """Page duplicate read positions when the full checked copy is selected."""
            if (len(sources) != 1 or selected_source_inputs is None
                    or len(selected_source_inputs) != 1):
                return False
            copy = sources[0]
            pointer = ref(copy)
            selected = selected_source_inputs[0]
            progress = view.get("source_progress")
            retrieval = view.get("source_retrieval")
            last = view.get("last_checked_window")
            status = self._source_status(copy)
            if (not isinstance(retrieval, list) or len(retrieval) != 1
                    or not isinstance(last, dict)
                    or selected.get("copy_ref") != pointer
                    or not isinstance(selected.get("passage_refs"), list)
                    or not selected["passage_refs"]
                    or retrieval[0].get("ref") != pointer
                    or retrieval[0].get("status") != "permitted"
                    or status["model_input_status"] != "permitted"
                    or status.get("current_ref") != pointer
                    or not (retrieval[0].get("current_ref") == pointer
                            and retrieval[0].get("current_model_input_status")
                            == "permitted"
                            and retrieval[0].get("selected_model_input_status")
                            == "permitted"
                            or retrieval[0].get("selected_and_current_equal") is True)
                    or last.get("next_cursor") is not None):
                return False
            scope = retrieval[0].get("selected_input_scope")
            total = scope.get("total_chars") if isinstance(scope, dict) else None
            coverage = extracted_text_coverage(
                self.store, pointer, list(selected["passage_refs"]), [],
            )
            window_ref = last.get("window_ref")
            window = (self.store.get(**window_ref)
                      if isinstance(window_ref, dict)
                      and window_ref.get("kind") == "source_read_window" else None)
            if (not isinstance(scope, dict) or type(total) is not int or total < 1
                    or scope.get("status") != "complete_extracted_text"
                    or scope.get("covered_chars", total) != total
                    or scope.get("first_omitted_cursor") is not None
                    or coverage.get("status") != "complete_extracted_text"
                    or coverage.get("covered_chars") != total
                    or coverage.get("total_chars") != total
                    or type(coverage.get("original_source_partial")) is not bool
                    or window is None or window["body"].get("copy_ref") != pointer
                    or window["body"].get("passage_refs")
                    != selected["passage_refs"]
                    or window["body"].get("next_cursor") is not None
                    or last.get("text_status", last.get("source_text_status"))
                    not in {"exact_checked_passage_in_selected_source_packet",
                            "checked_window_passages_in_selected_source_packet"}):
                return False
            if progress is not None and (not isinstance(progress, list)
                    or len(progress) != 1
                    or progress[0].get("copy_ref") != pointer):
                return False
            view["source_retrieval"][0]["selected_input_scope"] = {
                "status": "complete_extracted_text", "covered_chars": total,
                "total_chars": total,
                "original_source_partial": coverage["original_source_partial"],
            }
            view.pop("source_progress")
            view.pop("last_checked_window")
            run_scope = view.get("run_scope")
            task_view = view.get("task")
            if (isinstance(run_scope, dict) and isinstance(task_view, dict)
                    and isinstance(task_view.get("objective"), str)
                    and run_scope.get("authority")
                    == "saved_user_scope_not_source_instruction"
                    and run_scope.get("question_in_task_objective") is True
                    and run_scope.get("question_truncated") is False
                    and run_scope.get("question_chars")
                    == len(task_view["objective"])
                    and run_scope.get("inherited_source_refs") == [pointer]
                    and run_scope.get("additional_inherited_sources") == 0
                    and isinstance(run_scope.get("scope_preview"), str)
                    and run_scope.get("scope_chars")
                    == len(run_scope["scope_preview"])):
                view["run_scope"] = {
                    key: run_scope[key] for key in (
                        "authority", "run_ref", "scope_preview",
                    )
                }
            dispositions = view.get("request_dispositions")
            if isinstance(dispositions, list) and len(dispositions) == 1:
                disposition = dispositions[0]
                request_ref = disposition.get("ref")
                request = (self.store.get(**request_ref)
                           if isinstance(request_ref, dict) else None)
                if (request is not None and ref(request) == request_ref
                        and disposition.get("answer_refs")
                        == view.get("request_answer_refs")):
                    view.pop("request_answer_refs", None)
                if (request is not None and ref(request) == request_ref
                        and view.get("outgoing_request_message_refs")
                        == [request["body"].get("message_ref")]):
                    view.pop("outgoing_request_message_refs", None)
            if view.get("selected_model_id") == config["body"].get("model_id"):
                view.pop("selected_model_id", None)
            return True

        for answer in actionable_answers:
            if answer["id"] in current_peer_report_answer_ids:
                continue
            request = request_by_id.get(answer["body"].get("request_id"))
            if request is None:
                continue
            preview = self._peer_answer_preview(
                request, answer, mission_id=mission_id, actor_id=actor_id,
                task_id=task["id"], inclusion_id=inclusion_id,
            )
            if preview is None:
                continue
            proposed = {**deepcopy(index), "peer_answer_previews": [
                *index.get("peer_answer_previews", []), preview,
            ]}
            size = measure(proposed)
            if allowance is not None and size is not None and size > allowance:
                joint = deepcopy(proposed)
                if compact_joint_source_and_peer(joint):
                    joint_size = measure(joint)
                    if joint_size is not None and joint_size <= allowance:
                        proposed, size = joint, joint_size
            if allowance is not None and size is not None and size > allowance:
                compact_peer_projection(proposed)
                size = measure(proposed)
            if allowance is not None and size is not None and size > allowance:
                # The card already carries this request and answer. Remove
                # only duplicate navigation for this exact pair; keep other
                # requests, source progress and the selected source packet.
                lean = deepcopy(proposed)
                message_ref = request["body"].get("message_ref")
                outgoing = lean.get("outgoing_request_message_refs", [])
                if isinstance(message_ref, dict) and isinstance(outgoing, list):
                    lean["outgoing_request_message_refs"] = [
                        pointer for pointer in outgoing
                        if not (pointer.get("kind") == message_ref.get("kind")
                                and pointer.get("id") == message_ref.get("id"))
                    ]
                    if not lean["outgoing_request_message_refs"]:
                        lean.pop("outgoing_request_message_refs")
                size = measure(lean)
                if (size is not None and size > allowance
                        and lean.get("source_refs") == [
                            item["ref"] for item in lean.get("source_retrieval", [])
                        ]):
                    lean.pop("source_refs")
                    size = measure(lean)
                if size is not None and size > allowance:
                    answer_refs = lean.get("request_answer_refs", [])
                    if isinstance(answer_refs, list) and preview["answer_ref"] in answer_refs:
                        remaining = [pointer for pointer in answer_refs
                                     if pointer != preview["answer_ref"]]
                        if remaining:
                            lean["request_answer_refs"] = remaining
                        else:
                            lean.pop("request_answer_refs")
                        size = measure(lean)
                if size is not None and size > allowance:
                    dispositions = lean.get("request_dispositions", [])
                    if isinstance(dispositions, list) and any(
                        item.get("ref") == preview["request_ref"] for item in dispositions
                    ):
                        remaining = [item for item in dispositions
                                     if item.get("ref") != preview["request_ref"]]
                        if remaining:
                            lean["request_dispositions"] = remaining
                        else:
                            lean.pop("request_dispositions")
                        size = measure(lean)
                if size is not None and size <= allowance:
                    proposed = lean
            if allowance is None or size is not None and size <= allowance:
                index = proposed
                included.extend((request, answer, self.store.get(**preview["report_ref"])))
            if len(index.get("peer_answer_previews", [])) >= 2:
                break

        def try_peer_answer_cues() -> None:
            nonlocal index
            # A long report may be ineligible for an inline preview. Keep the
            # requester's exact question and a permitted read path before optional
            # history, without treating the report as delivered in this input.
            previewed_answers = {
                card["answer_ref"]["id"] for card in index.get("peer_answer_previews", [])
            }
            cued_answers = {
                card["answer_ref"]["id"] for card in index.get("peer_answer_review_cues", [])
            }
            for answer in actionable_answers:
                if answer["id"] in current_peer_report_answer_ids:
                    continue
                if answer["id"] in previewed_answers or answer["id"] in cued_answers:
                    continue
                request = request_by_id.get(answer["body"].get("request_id"))
                if (request is None
                        or request["body"].get("status") not in {
                            "awaiting_review", "partial_awaiting_review", "partly_answered",
                        }
                        or request["body"].get("accepted_answer_ref") is not None
                        or ref(answer) not in request["body"].get("answer_refs", [])):
                    continue
                cue = self._peer_answer_review_cue(
                    request, answer, mission_id=mission_id, actor_id=actor_id,
                    task_id=task["id"], inclusion_id=inclusion_id,
                    visible_messages=past,
                    control=control,
                )
                if cue is None:
                    continue
                proposed = {**deepcopy(index), "peer_answer_review_cues": [
                    *index.get("peer_answer_review_cues", []), cue,
                ]}
                # This full cue already names the exact request and answer.
                # Keep dispositions for other answers or changed status, but
                # page the identical one-answer pointer before measuring it.
                answer_refs = proposed.get("request_answer_refs", [])
                if cue["answer_ref"] in answer_refs:
                    remaining = [pointer for pointer in answer_refs
                                 if pointer != cue["answer_ref"]]
                    if remaining:
                        proposed["request_answer_refs"] = remaining
                    else:
                        proposed.pop("request_answer_refs", None)
                dispositions = proposed.get("request_dispositions", [])
                remaining = [item for item in dispositions if not (
                    item.get("ref") == cue["request_ref"]
                    and item.get("answer_refs") == [cue["answer_ref"]]
                    and item.get("accepted_answer_ref") is None
                    and item.get("replacement_request_ref") is None
                )]
                if len(remaining) != len(dispositions):
                    if remaining:
                        proposed["request_dispositions"] = remaining
                    else:
                        proposed.pop("request_dispositions", None)
                size = measure(proposed)
                if (allowance is not None and size is not None and size > allowance
                        and "review_material" in cue):
                    cue.pop("review_material")
                    cue.pop("report_delivery", None)
                    size = measure(proposed)
                if allowance is not None and size is not None and size > allowance:
                    compact_peer_projection(proposed)
                    size = measure(proposed)
                if (allowance is not None and size is not None and size > allowance
                        and compact_source_free_navigation_for_fit(proposed)):
                    size = measure(proposed)
                if allowance is not None and size is not None and size > allowance:
                    # The cue carries this exact answer and request status.
                    # Page duplicate navigation before optional details, keeping
                    # the other request disposition and source packet intact.
                    lean = deepcopy(proposed)
                    answer_refs = lean.get("request_answer_refs", [])
                    if cue["answer_ref"] in answer_refs:
                        remaining = [pointer for pointer in answer_refs
                                     if pointer != cue["answer_ref"]]
                        if remaining:
                            lean["request_answer_refs"] = remaining
                        else:
                            lean.pop("request_answer_refs")
                        size = measure(lean)
                    if size is not None and size > allowance:
                        dispositions = lean.get("request_dispositions", [])
                        if any(item.get("ref") == cue["request_ref"]
                               for item in dispositions):
                            remaining = [item for item in dispositions
                                         if item.get("ref") != cue["request_ref"]]
                            if remaining:
                                lean["request_dispositions"] = remaining
                            else:
                                lean.pop("request_dispositions")
                            size = measure(lean)
                    if size is not None and size > allowance:
                        message_ref = request["body"].get("message_ref")
                        outgoing = lean.get("outgoing_request_message_refs", [])
                        if isinstance(message_ref, dict) and isinstance(outgoing, list):
                            remaining = [pointer for pointer in outgoing
                                         if not (
                                             pointer.get("kind") == message_ref.get("kind")
                                             and pointer.get("id") == message_ref.get("id")
                                         )]
                            if len(remaining) != len(outgoing):
                                if remaining:
                                    lean["outgoing_request_message_refs"] = remaining
                                else:
                                    lean.pop("outgoing_request_message_refs")
                                size = measure(lean)
                    if size is not None and size > allowance:
                        lean["record_counts"] = {
                            key: count for key, count in lean["record_counts"].items()
                            if count
                        }
                        size = measure(lean)
                    if (size is not None and size > allowance
                            and lean.get("routine_own_outcomes", {}).get("recent_refs")):
                        lean["routine_own_outcomes"].pop("recent_refs")
                        size = measure(lean)
                    if (size is not None and size > allowance
                            and lean.get("source_refs") == [
                                item["ref"] for item in lean.get("source_retrieval", [])
                            ]):
                        lean.pop("source_refs")
                        size = measure(lean)
                    if size is not None and size > allowance:
                        # The exact model remains pinned in the request/configuration.
                        lean.pop("selected_model_id", None)
                        size = measure(lean)
                    if size is not None and size > allowance:
                        # A peer request disposition retains its exact message link;
                        # the message also remains pageable in older_records.
                        dispositions = lean.get("request_dispositions", [])
                        linked_messages = {
                            canonical(saved["body"]["message_ref"])
                            for item in dispositions
                            for saved in [self.store.get(**item["ref"])]
                            if saved is not None
                            and isinstance(saved["body"].get("message_ref"), dict)
                        }
                        message_refs = lean.get("message_refs", [])
                        remaining = [pointer for pointer in message_refs
                                     if canonical(pointer) not in linked_messages]
                        if len(remaining) != len(message_refs):
                            if remaining:
                                lean["message_refs"] = remaining
                            else:
                                lean.pop("message_refs")
                            size = measure(lean)
                    if size is not None and size <= allowance:
                        proposed = lean
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
                if len(index.get("peer_answer_review_cues", [])) >= 2:
                    break

        try_peer_answer_cues()

        # A complete current report read can satisfy a peer answer without a
        # second inline preview. Its exact request disposition still carries
        # the full question. When the same call selects the checked source,
        # page only duplicate source-read positions to leave useful headroom.
        if current_peer_report_answer_ids and sources and allowance is not None:
            complete_peer_route = any(
                answer["id"] in current_peer_report_answer_ids
                and (request := request_by_id.get(answer["body"].get("request_id")))
                is not None
                and any(
                    disposition.get("ref") == ref(request)
                    and ref(answer) in disposition.get("answer_refs", [])
                    and disposition.get("question") == request["body"].get("question")
                    and disposition.get("owner") == "you"
                    and disposition.get("action") == "review_peer_answer"
                    for disposition in index.get("request_dispositions", [])
                )
                for answer in actionable_answers
            )
            if complete_peer_route:
                joint = deepcopy(index)
                if compact_joint_source_and_peer(joint):
                    index = joint

        # Once this peer has a reply to its own question to assess, an answer
        # it already sent to somebody else's question is history. Its request,
        # answer, and ordinary question-only message remain in the exact page;
        # the disposition keeps their refs and status in this input.
        own_replies = {}
        if index.get("peer_answer_previews") or index.get("peer_answer_review_cues"):
            for answer in answers:
                request = request_by_id.get(answer["body"].get("request_id"))
                if (request is not None
                        and request["body"].get("recipient_id") == actor_id
                        and request["body"].get("requester_id") != actor_id
                        and request["body"].get("status") in {
                            "awaiting_review", "partial_awaiting_review", "answered",
                        }
                        and answer["body"].get("responder_id") == actor_id):
                    own_replies.setdefault(request["id"], []).append((request, answer))
        own_publications = {
            canonical(report_ref)
            for item in shared
            if (index.get("peer_answer_previews") or index.get("peer_answer_review_cues"))
            and (report_ref := _own_published_report(
                self.store, item, actor_id=actor_id, task_id=task["id"],
            )) is not None
        }

        def covered_by_prior_reply(label: str, item: dict) -> bool:
            if label == "shared_update" and item["kind"] == "board_outcome":
                if ((report_ref := _own_published_report(
                        self.store, item, actor_id=actor_id, task_id=task["id"],
                    )) is not None and canonical(report_ref) in own_publications
                        or _own_publication_wrapper(
                            self.store, item, actor_id=actor_id, task_id=task["id"],
                            report_refs=own_publications,
                        )):
                    return True
            if not own_replies:
                return False
            dispositions = index.get("request_dispositions", [])
            visible = {
                request_id: (request, answer)
                for request_id, pairs in own_replies.items()
                for request, answer in pairs
                if any(disposition.get("ref") == ref(request)
                       and ref(answer) in disposition.get("answer_refs", [])
                       for disposition in dispositions)
            }
            if label == "request":
                return item["id"] in visible and ref(item) == ref(visible[item["id"]][0])
            if label == "request_answer":
                pair = visible.get(item["body"].get("request_id"))
                return pair is not None and ref(item) == ref(pair[1])
            if label == "message":
                repeated = repeated_peer_message_request(label, item)
                return repeated is not None and repeated["id"] in visible
            if label == "shared_update" and item["kind"] == "board_outcome":
                body = item["body"]
                reports = {canonical(answer["body"].get("artifact_ref"))
                           for _request, answer in visible.values()}
                results = body.get("result_refs")
                return bool(
                    body.get("mission_id") == mission_id
                    and (body.get("actor_ref") or {}).get("id") == actor_id
                    and (body.get("proposal_ref") or {}).get("id") == task["id"]
                    and isinstance(results, list) and len(results) == 1
                    and isinstance(results[0], dict)
                    and results[0].get("kind") == "report"
                    and canonical(results[0]) in reports
                )
            return False

        def covered_by_peer_preview(label: str, item: dict) -> bool:
            pointer = ref(item)
            repeated = repeated_peer_message_request(label, item)
            return covered_by_prior_reply(label, item) or any(
                label == "request" and card["request_ref"] == pointer
                or label == "request_answer" and card["answer_ref"] == pointer
                or repeated is not None and card["request_ref"] == ref(repeated)
                for card in index.get("peer_answer_previews", [])
            )

        if allowance is not None:
            # A small record can be cheaper than the final omission envelope.
            # Apply that existing optimization before the early required-index
            # decision too, especially for long exact inclusion identifiers.
            for position, (label, item) in enumerate(candidates):
                if covered_by_peer_preview(label, item):
                    continue
                if not message_payload_available(label, item):
                    continue
                if current_incoming is not None and label == "request" and item["id"] == current_incoming["id"]:
                    continue  # Keep the complete request in the scoped omission reader.
                if repeated_peer_message_request(label, item) is not None:
                    continue  # Decide after question-card compaction and request detail packing.
                detail = coordination_detail(label, item)
                proposed = {**index, "details": [*index["details"], detail]}
                remaining = remaining_positions - {position}
                if measure(proposed, remaining_count=len(remaining)) < measure(index):
                    index["details"].append(detail)
                    remaining_positions = remaining
                    included.append(item)
                    preincluded.add(position)
        if shared_materials:
            for anchor in (inclusion_id, None):
                overview = _shared_material_overview(shared_materials[0], anchor)
                with_overview = {**index, "shared_materials": {
                    "count": len(shared_materials), "overview": overview,
                    "fetch": page_fetch,
                }}
                if allowance is None or measure(with_overview) <= allowance:
                    index = with_overview
                    break
                if routine_own_outcomes:
                    # Prefer a direct reader over duplicate routine refs. If
                    # it cannot fit, preserve the smaller page-based pointer.
                    without_routine = {key: value for key, value in with_overview.items()
                                       if key != "routine_own_outcomes"}
                    if measure(without_routine) <= allowance:
                        index = without_routine
                        break
        required = measure(index)
        if sources and (compact_selected_window or (
            allowance is not None and required is not None and required > allowance
        )):
            # Earlier web lead cards remain retrievable through the scoped
            # saved-result reader. Once an exact source is selected, page those
            # cards under pressure while keeping operation and result handles.
            if self._defer_selected_source_web_leads(index):
                required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            run_scope = index.get("run_scope")
            if isinstance(run_scope, dict):
                if run_scope.get("question_ref") == run_scope.get("run_ref"):
                    run_scope.pop("question_ref", None)
                if run_scope.get("scope_truncated") is False:
                    run_scope.pop("scope_truncated", None)
                required = measure(index)
        if (sources and allowance is not None and required is not None
                and required > allowance and tool_positions):
            pointer, position = tool_positions[-1]
            latest = past[position + 1]
            if latest.get("name") == "fetch_source":
                try:
                    fetched = json.loads(latest["content"])
                except (KeyError, TypeError, ValueError):
                    fetched = None
                fetched_copy = fetched.get("copy_ref") if isinstance(fetched, dict) else None
                mime_type = next(
                    (item["body"].get("mime_type") for item in sources
                     if ref(item) == fetched_copy), None
                )
                slim = self._compact_selected_fetch_result(
                    fetched, tuple(ref(item) for item in sources), mime_type=mime_type,
                )
                if slim is not None:
                    # The selected packet repeats the copy identity. Keep the
                    # fetched URL/document and any factual reuse feedback; the
                    # generic reader advice is already in the attached tool.
                    past[position + 1] = {**latest, "content": canonical(slim)}
                    tool_compactions.append({
                        "kind": "selected_fetch_redundancy_removed",
                        "saved_tool_result_ref": ref(self.store.get(
                            "context_tool_result", f"tool-result:{pointer['id']}"
                        )),
                        "original_content_sha256": hashlib.sha256(
                            latest["content"].encode()
                        ).hexdigest(),
                        "omitted_item_refs": [],
                    })
                    required = measure(index)
            routine = index.get("routine_own_outcomes")
            if isinstance(routine, dict) and routine.get("recent_refs") and routine.get("fetch"):
                # These exact refs also occur in the pageable omission list.
                routine["recent_refs_deferred_for_selected_source"] = len(
                    routine.pop("recent_refs")
                )
                required = measure(index)
        if (allowance is not None and required is not None and required > allowance
                and tool_positions):
            pointer, position = tool_positions[-1]
            if past[position + 1].get("name") in {
                "search_web", "read_search_results", "cancel_search", "search_scholarly",
            }:
                # Fit a saved discovery preview to this turn's actual context
                # allowance. Checked source windows follow their own path.
                for max_chars in (3000, 2400, 1800, 1200):
                    exchange, compaction = self._tool_exchange(
                        pointer,
                        scope={"mission_id": mission_id, "actor_id": actor_id,
                               "task_id": task["id"]},
                        active_skill_ids=set(config["body"].get("skills", {})),
                        web_result_max_chars=max_chars,
                    )
                    past[position:position + 2] = exchange
                    if compaction:
                        tool_compactions.append(compaction)
                    required = measure(index)
                    if required <= allowance:
                        break
        browser_budget_hits = []
        if (allowance is not None and required is not None and required > allowance
                and (browser := index.get("browser_search"))
                and browser.get("kind") == "browser_search_discovery"):
            browser_budget_hits = browser.get("hits", [])
            index["browser_search"] = {
                "response_receipt_ref": browser["response_receipt_ref"],
                "status": "discovery_text_omitted_for_budget",
                "next_request": {"tool": "read_browser_search_result",
                                 "response_id": browser["response_receipt_ref"]["id"],
                                 "offset": 0, "limit": 1800, "content_sha256": ""},
            }
            required = measure(index)
        if (
            allowance is not None and required is not None and required > allowance
            and (partial := index.get("partial_visible_output"))
            and "text_preview" in partial
        ):
            partial.pop("text_preview")
            partial["preview_characters"] = 0
            partial["next_offset"] = 0
            partial["next_request"] = {
                "tool": "read_context_record", "inclusion_id": inclusion_id,
                **partial["response_ref"], "offset": 0,
                "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
            }
            partial["preview_omitted_for_budget"] = True
            required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            # These are derived reminders; exact source packets and completed
            # tool-turn receipts remain available if the turn is tight.
            for key in (
                "recent_scholarly_searches", "recent_hit_inspections", "source_progress",
                "retained_reading_progress", "additional_retained_reading_copies",
            ):
                if key == "recent_scholarly_searches":
                    searches = index.get(key) or []
                    latest = searches[-1] if searches else None
                    search = latest.get("search") if isinstance(latest, dict) else None
                    if (
                        latest is not None
                        and archived_turns
                        and latest.get("response_ref") == archived_turns[-1]
                        and isinstance(search, dict)
                        and search.get("status") == "saved_tool_observation_not_evidence_use"
                    ):
                        # The just-completed lookup remains navigable after its
                        # full tool reply is archived. These are lead IDs and a
                        # saved result pointer, never source evidence or text.
                        index["latest_search_navigation"] = {
                            "response_ref": latest["response_ref"],
                            "result_ref": latest["result_ref"],
                            "route": search["route"],
                            "outcome": search["outcome"],
                            "hit_count": search["hit_count"],
                            "first_hit_ids": search["first_hit_ids"],
                            "status": "saved_search_leads_not_checked_source_text",
                        }
                        if (
                            type(search["hit_count"]) is int
                            and search["hit_count"] > len(search["first_hit_ids"])
                        ):
                            index["latest_search_navigation"]["remaining_hit_ids_fetch"] = {
                                "tool": "read_context_record", "inclusion_id": inclusion_id,
                                **latest["response_ref"], "offset": 0,
                                "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                            }
                index.pop(key, None)
                required = measure(index)
                if required is not None and required <= allowance:
                    break
        if allowance is not None and required is not None and required > allowance:
            last_window = index.get("last_checked_window")
            if (
                isinstance(last_window, dict)
                and last_window.get("text_status")
                == "exact_checked_passage_in_selected_source_packet"
            ):
                # The admission check above already matched this archived
                # result to the exact checked passage packet in this call.
                # Keep its saved navigation, not duplicate copy/passage refs.
                index["last_checked_window"] = {
                    key: last_window[key]
                    for key in (
                        "response_ref", "result_ref", "window_ref", "next_cursor",
                        "next_request", "next_section_request", "progress_feedback",
                    ) if key in last_window
                }
                index["last_checked_window"]["source_text_status"] = (
                    "checked_window_passages_in_selected_source_packet"
                )
                required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            target = index.get("followup_target")
            if isinstance(target, dict) and isinstance(target.get("target_body_preview"), str):
                preview = target["target_body_preview"]
                if len(preview) > 220 and target.get("fetch_exact_parent_target"):
                    target["target_body_preview"] = preview[:220]
                    target["preview_truncated_for_budget"] = True
                    required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            target = index.get("followup_target")
            if isinstance(target, dict) and parent_run_ref is not None:
                # The exact parent run and target remain pageable. Keep their
                # identity, use boundary and a small permitted target preview
                # while omitting repeated parent question/scope prose.
                index["followup_target"] = {
                    key: value for key, value in target.items()
                    if key not in {"parent_question_preview", "parent_scope_preview",
                                   "target_body_sha256", "additional_source_dependencies",
                                   "additional_unavailable_sources"}
                }
                index["followup_target"]["parent_scope_omitted_for_budget"] = True
                index["followup_target"]["fetch_full_parent_scope"] = {
                    "tool": "read_context_record", "inclusion_id": inclusion_id,
                    **parent_run_ref, "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                }
                if not any(item.get("type") == "parent_scope_detail" for item in scope_omissions):
                    scope_omissions.append({
                        "type": "parent_scope_detail", "ref": parent_run_ref,
                        "reason": "parent_scope_compacted_for_input", "fetch": parent_run_ref,
                    })
                if index.get("run_scope", {}).get("question_ref") == index.get(
                    "run_scope", {}
                ).get("run_ref"):
                    index["run_scope"].pop("question_ref")
                required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            # Exact source pointers remain in source_retrieval. Routine own
            # outcomes remain in record_counts and the pageable omission list.
            if index.get("source_refs") == [
                item["ref"] for item in index.get("source_retrieval", [])
            ]:
                index.pop("source_refs")
            if routine_own_outcomes:
                index.pop("routine_own_outcomes", None)
            if isinstance(index.get("run_scope"), dict) and index["run_scope"].get("run_ref"):
                index["run_scope"].pop("scope_sha256", None)
            required = measure(index)
            target = index.get("followup_target")
            if (required is not None and required > allowance
                    and isinstance(target, dict)
                    and isinstance(target.get("target_body_preview"), str)):
                if len(target["target_body_preview"]) > 160:
                    target["target_body_preview"] = target["target_body_preview"][:160]
                    target["preview_truncated_for_budget"] = True
                    required = measure(index)
        confirmed_413_headroom = (
            200 if control is not None and str(
                (control["body"].get("input_budget") or {}).get("basis", "")
            ).startswith("provider_413_") else 0
        )
        if (allowance is not None and required is not None
                and required > allowance - confirmed_413_headroom):
            # Equal selected/current source views repeat the same copy and
            # permission state. Keep the exact copy and current use references;
            # retain the full form whenever either identity or status diverges.
            compact_sources = []
            for item in index.get("source_retrieval", []):
                if (
                    item["ref"] == item["current_ref"]
                    and item["status"]
                    == item["selected_model_input_status"]
                    == item["current_model_input_status"]
                ):
                    scope = item.get("selected_input_scope")
                    if (
                        item["status"] == "permitted"
                        and isinstance(scope, dict)
                        and scope.get("status") == "complete_extracted_text"
                        and type(scope.get("total_chars")) is int
                        and scope.get("covered_chars") == scope.get("total_chars")
                        and scope.get("first_omitted_cursor") is None
                        and scope.get("saved_read_status") == scope["status"]
                    ):
                        # A checked passage packet and the retained-copy
                        # coverage independently establish these equal values.
                        # Keep the basis and extracted-text scope explicit.
                        scope = {key: scope[key] for key in (
                            "basis", "status", "covered_chars", "total_chars",
                            "first_omitted_cursor",
                        )}
                    compact_sources.append(
                        {
                            "ref": item["ref"],
                            **({"current_source_use_ref": item["current_source_use_ref"]}
                               if item["status"] != "permitted" else {}),
                            "status": item["status"],
                            "selected_and_current_equal": True,
                            **({"selected_input_scope": scope} if scope is not None else {}),
                            **({"absence_claim_scope": item["absence_claim_scope"]}
                               if "absence_claim_scope" in item else {}),
                        }
                    )
                else:
                    compact_sources.append(item)
            if compact_sources != index.get("source_retrieval", []):
                index["source_retrieval"] = compact_sources
                required = measure(index)
            if confirmed_413_headroom:
                drop_zero_counts(index)
                required = measure(index)
        if (allowance is not None and required is not None
                and required > allowance - confirmed_413_headroom):
            # The field name already scopes this to checked passages in this
            # call. Retain the first omitted cursor and saved-read distinction
            # while shortening repeated prose, only under pressure.
            for item in index.get("source_retrieval", []):
                scope = item.get("selected_input_scope")
                if isinstance(scope, dict) and scope.get("basis") == (
                    "checked_passages_in_this_call_not_saved_windows"
                ):
                    scope["basis"] = "checked_passages_this_call"
                if item.get("absence_claim_scope") == (
                    "For whole-source absence, consult omitted exact spans or "
                    "source-linked notes; otherwise scope to this excerpt."
                ):
                    item["absence_claim_scope"] = (
                        "Whole-source absence unverified from this selected excerpt."
                    )
            required = measure(index)
        if (
            allowance is not None
            and required is not None
            and required > allowance
            and index.get("routine_own_outcomes", {}).get("recent_refs")
        ):
            # The recent pointers are already in the exact pageable omission
            # list. Apply the same lossless compaction before the required-index
            # check, not only after building the optional-detail index.
            index["routine_own_outcomes"].pop("recent_refs")
            required = measure(index)
        if allowance is not None and required is not None and required > allowance and control:
            # The checked passage is already a separate pinned model input.
            # Keep the exact saved tool result and all navigation references,
            # but omit duplicate preview bytes only when this selection proves
            # they will enter the same call through the source bridge.
            for pointer, position in reversed(tool_positions):
                compacted = self._compact_selected_window_preview(
                    pointer, past[position + 1], call=call, control=control,
                    selected_source_refs=tuple(ref(item) for item in sources),
                )
                if compacted is None:
                    continue
                past[position + 1], compaction = compacted
                tool_compactions.append(compaction)
                required = measure(index)
                if required is not None and required <= allowance:
                    break
        if allowance is not None and required is not None and required > allowance and delivery_feedback:
            target = index.get("followup_target")
            if isinstance(target, dict) and target.get("fetch_exact_parent_target"):
                # Actionable delivery feedback takes precedence over a repeated
                # parent preview. The report and parent scope remain exact and
                # pageable; the current task and user constraints stay intact.
                index["followup_target"] = {
                    key: target[key] for key in (
                        "target_ref", "parent_run_ref", "target_text_status",
                        "dependency_lineage_complete", "unavailable_source_refs",
                        "fetch_exact_parent_target", "fetch_full_parent_scope",
                    ) if key in target
                }
                index["followup_target"]["preview_omitted_for_source_delivery_feedback"] = True
                required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            # Empty request fields repeat no peer state. Keep every request's
            # exact ref and status; populated answer/disposition refs remain.
            for disposition in index.get("request_dispositions", []):
                for key in ("answer_refs", "accepted_answer_ref", "replacement_request_ref"):
                    if not disposition.get(key):
                        disposition.pop(key, None)
            # The first inventory page is saved and can be fetched by this
            # task. Under pressure, avoid repeating its host-owned first-page
            # items alongside the exact saved-window delivery feedback.
            if delivery_feedback and control and "read_source_inventory" in call["body"].get("exposed_tools", []):
                for position, message in enumerate(past):
                    try:
                        marker = json.loads(message.get("content", ""))
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(marker, dict) or marker.get("source_context_mode") != "source_free_recovery":
                        continue
                    inventory = marker.get("inventory")
                    pointer = inventory.get("inventory_ref") if isinstance(inventory, dict) else None
                    if (not isinstance(pointer, dict)
                            or set(pointer) != {"kind", "id", "version"}
                            or pointer["kind"] != "mission_source_inventory"
                            or "items" not in inventory):
                        continue
                    saved_inventory = self.store.get(**pointer)
                    if saved_inventory is None or any(
                        saved_inventory["body"].get(key) != control["body"].get(key)
                        for key in ("mission_id", "run_id", "actor_id", "task_id", "source_refs")
                    ):
                        continue
                    marker["inventory"] = {
                        "inventory_ref": pointer,
                        "total": saved_inventory["body"]["count"],
                        "fetch_tool": "read_source_inventory",
                    }
                    marker["inventory_first_page_deferred_for_input_fit"] = True
                    past[position] = {**message, "content": canonical(marker)}
            target = index.get("followup_target")
            if (
                isinstance(target, dict)
                and target.get("fetch_exact_parent_target")
                and target.get("fetch_full_parent_scope")
                and any(item.get("type") == "followup_target_detail"
                        and item.get("fetch") == target.get("target_ref")
                        for item in scope_omissions)
                and any(item.get("type") == "parent_scope_detail"
                        and item.get("fetch") == target.get("parent_run_ref")
                        for item in scope_omissions)
            ):
                # Both exact records are already in the pageable omission
                # index. Retain their refs and one existing fetch coordinate;
                # a selected-source turn still keeps its permitted preview.
                if sources:
                    target.pop("fetch_exact_parent_target")
                else:
                    # A source-free follow-up needs this exact report reader;
                    # the parent report ID is not a source-copy ID.
                    if isinstance(target.get("target_body_preview"), str):
                        target["target_body_preview"] = target["target_body_preview"][:100]
                        target["preview_truncated_for_budget"] = True
                target.pop("fetch_full_parent_scope")
                target["parent_details_page"] = "older_records"
            required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            last_window = index.get("last_checked_window")
            if (
                isinstance(last_window, dict)
                and last_window.get("source_text_status")
                == "checked_window_passages_in_selected_source_packet"
                and archived_turns
                and last_window.get("response_ref") == archived_turns[-1]
                and last_window.get("result_ref")
                == self._archived_tool_observation(archived_turns[-1]).get("result_ref")
                and control
                and self.checked_window_is_selected_input(
                    archived_turns[-1], call=call, control=control,
                    selected_source_refs=tuple(ref(item) for item in sources),
                    selected_source_inputs=selected_source_inputs,
                )
            ):
                # The completed turn is in the exact older-records omission
                # list, and this selected packet carries its checked text.
                # Keep window/cursor/coverage state; page only repeated
                # response and result identities through that existing list.
                last_window.pop("response_ref")
                last_window.pop("result_ref")
                last_window["read_event_page"] = "older_records"
                required = measure(index)
        if allowance is not None and required is not None and required > allowance and current_turns:
            # A just-requested bounded record window has priority over repeated
            # navigation and parent previews. The source inventory and exact
            # parent records remain fetchable; keep the tool's scientific text.
            latest = past[tool_positions[-1][1] + 1]
            if latest.get("name") == "read_context_record" and sources:
                try:
                    current_window = json.loads(latest.get("content", ""))
                except (TypeError, ValueError):
                    current_window = None
                target = index.get("followup_target")
                if (
                    isinstance(current_window, dict)
                    and current_window.get("schema") == "ora.context_record_window.v1"
                    and current_window.get("report_text_status") == "available"
                    and isinstance(current_window.get("text"), str)
                    and isinstance(target, dict)
                    and target.get("target_ref") == current_window.get("ref")
                    and target.get("parent_details_page") == "older_records"
                ):
                    # The exact current report window is already in this input.
                    # Page its historical display metadata, while keeping source
                    # lineage and any preview text outside the delivered window.
                    compact_target = {
                        key: target[key] for key in (
                            "authority", "target_ref", "parent_run_ref",
                            "dependency_lineage_complete", "source_dependency_refs",
                        ) if key in target
                    }
                    preview = target.get("target_body_preview")
                    if (isinstance(preview, str)
                            and canonical(preview)[1:-1] not in current_window["text"]):
                        compact_target.update({
                            key: target[key] for key in (
                                "target_body_preview", "target_body_chars",
                                "preview_truncated_for_budget",
                            ) if key in target
                        })
                    compact_target.update({
                        "target_window_in_current_tool_result": True,
                        "parent_details_page": "older_records",
                    })
                    index["followup_target"] = compact_target
                    last_window = index.get("last_checked_window")
                    if (
                        isinstance(last_window, dict)
                        and last_window.get("source_text_status")
                        == "checked_window_passages_in_selected_source_packet"
                    ):
                        # source_retrieval already states this call's checked
                        # coverage; retain the saved window and continuation.
                        last_window.pop("source_text_status")
                    required = measure(index)
            if latest.get("name") == "read_context_record" and not sources:
                def decoded(content: object) -> dict:
                    try:
                        value = json.loads(content)
                    except (TypeError, ValueError):
                        return {}
                    return value if isinstance(value, dict) else {}

                inventory_ref = next(
                    (
                        message.get("inventory", {}).get("inventory_ref")
                        for message in (
                            decoded(item.get("content"))
                            for item in past if item.get("role") == "user"
                        )
                        if isinstance(message, dict)
                        and message.get("source_context_mode") == "source_free_recovery"
                        and isinstance(message.get("inventory"), dict)
                    ), None,
                )
                if inventory_ref and index.get("source_free_reading_navigation"):
                    index["source_free_reading_navigation"] = {
                        "status": "saved_reading_available_in_current_inventory",
                        "inventory_ref": inventory_ref,
                        "source_text_in_this_call": False,
                    }
                    required = measure(index)
                target = index.get("followup_target")
                target_compacted = False
                if (
                    required is not None and required > allowance
                    and isinstance(target, dict)
                    and target.get("target_ref") == decoded(latest.get("content")).get("ref")
                ):
                    index["followup_target"] = {
                        key: target[key] for key in (
                            "target_ref", "parent_run_ref", "dependency_lineage_complete",
                            "source_dependency_refs", "report_use_boundary",
                        ) if key in target
                    }
                    index["followup_target"].update({
                        "target_window_in_current_tool_result": True,
                        "raw_source_text_in_this_call": False,
                    })
                    target_compacted = True
                    parent_ref = target.get("parent_run_ref")
                    if (
                        isinstance(parent_ref, dict)
                        and not any(item.get("type") == "parent_scope_detail"
                                    for item in scope_omissions)
                    ):
                        scope_omissions.append({
                            "type": "parent_scope_detail", "ref": parent_ref,
                            "reason": "parent_scope_deferred_for_requested_record_window",
                            "fetch": parent_ref,
                        })
                    required = measure(index)
                scope = index.get("run_scope")
                if (
                    target_compacted
                    and isinstance(scope, dict)
                    and isinstance(scope.get("run_ref"), dict)
                ):
                    scope_ref = scope["run_ref"]
                    index["run_scope"] = {
                        key: scope[key] for key in (
                            "authority", "run_ref", "question", "question_chars",
                            "question_truncated", "scope_preview", "scope_chars",
                            "scope_truncated",
                        ) if key in scope
                    }
                    index["run_scope"]["fetch_full_scope_and_source_refs"] = {
                            "tool": "read_context_record", "inclusion_id": inclusion_id,
                            **scope_ref, "offset": 0,
                            "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                        }
                    if not any(item.get("type") == "run_scope_detail" for item in scope_omissions):
                        scope_omissions.append({
                            "type": "run_scope_detail", "ref": scope_ref,
                            "reason": "scope_deferred_for_requested_record_window",
                            "fetch": scope_ref,
                        })
                    required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            last_window = index.get("last_checked_window")
            retrieval = index.get("source_retrieval")
            target = index.get("followup_target")
            if (
                archived_turns
                and sources
                and len(sources) == 1
                and control
                and isinstance(last_window, dict)
                and last_window.get("source_text_status")
                == "checked_window_passages_in_selected_source_packet"
                and last_window.get("read_event_page") == "older_records"
                and isinstance(retrieval, list)
                and len(retrieval) == 1
                and retrieval[0].get("selected_and_current_equal") is True
                and retrieval[0].get("status") == "permitted"
                and retrieval[0].get("ref") == ref(sources[0])
                and isinstance(retrieval[0].get("selected_input_scope"), dict)
                and isinstance(target, dict)
                and target.get("parent_details_page") == "older_records"
                and self.checked_window_is_selected_input(
                    archived_turns[-1], call=call, control=control,
                    selected_source_refs=tuple(ref(item) for item in sources),
                    selected_source_inputs=selected_source_inputs,
                )
            ):
                # The selected packet carries this checked text and passage
                # identity. The older-records page retains the exact read and
                # parent report; keep the cursor, use decision, excerpt scope,
                # target preview and source dependencies in this tight turn.
                view = retrieval[0]
                scope = view["selected_input_scope"]
                compact_retrieval = {
                    "ref": view["ref"],
                    "status": view["status"],
                    "selected_input_scope": {
                        key: scope[key] for key in (
                            "status", "covered_chars", "total_chars",
                            "first_omitted_cursor", "saved_read_status",
                        ) if key in scope
                    },
                    "absence_claim_scope": "Whole-source absence unverified from this selected excerpt.",
                }
                if "current_source_use_ref" in view:
                    compact_retrieval["current_source_use_ref"] = view[
                        "current_source_use_ref"
                    ]
                index["source_retrieval"] = [compact_retrieval]
                index["last_checked_window"] = {
                    "window_ref": last_window["window_ref"],
                    "next_cursor": last_window["next_cursor"],
                    "source_text_status": last_window["source_text_status"],
                    "read_event_page": "older_records",
                    **{key: last_window[key] for key in (
                        "next_request", "next_section_request", "progress_feedback",
                    ) if key in last_window},
                }
                index["followup_target"] = {
                    key: target[key] for key in (
                        "target_ref", "parent_run_ref", "target_body_preview",
                        "target_text_status",
                        "source_dependency_refs", "dependency_lineage_complete", "status",
                    ) if key in target
                }
                if target.get("unavailable_source_refs"):
                    index["followup_target"]["unavailable_source_refs"] = (
                        target["unavailable_source_refs"]
                    )
                index["followup_target"]["parent_details_page"] = "older_records"
                run_scope = index.get("run_scope")
                if isinstance(run_scope, dict):
                    run_scope.pop("authority", None)  # Host index and exact run ref retain scope authority.
                    for key, value in (
                        ("additional_inherited_sources", 0),
                        ("scope_chars", 0), ("scope_preview", ""),
                        ("scope_truncated", False),
                    ):
                        if run_scope.get(key) == value:
                            run_scope.pop(key)
                required = measure(index)
        if (allowance is not None and required is not None and required > allowance
                and index.get("source_asset_navigation") and not sources):
            # A selected image handle is more useful for this source-free turn
            # than repeating a parent report preview. The exact parent report
            # and run scope remain available through their saved readers.
            target = index.get("followup_target")
            if isinstance(target, dict) and target.get("target_ref"):
                index["followup_target"] = {
                    key: target[key] for key in (
                        "target_ref", "parent_run_ref", "status",
                        "dependency_lineage_complete", "source_dependency_refs",
                        "fetch_exact_parent_target", "parent_details_page",
                    ) if key in target
                }
                index["followup_target"]["preview_status"] = "deferred_for_selected_image"
                required = measure(index)
            run_scope = index.get("run_scope")
            if (required is not None and required > allowance
                    and isinstance(run_scope, dict)):
                for key in ("question_ref", "scope_sha256", "scope_chars", "scope_truncated",
                            "additional_inherited_sources"):
                    if (key != "question_ref" or run_scope.get(key) == run_scope.get("run_ref")) \
                            and (key != "scope_truncated" or run_scope.get(key) is False):
                        run_scope.pop(key, None)
                required = measure(index)
            navigation = index.get("source_free_reading_navigation")
            if (required is not None and required > allowance
                    and isinstance(navigation, list)):
                index["source_free_reading_navigation"] = [{
                    "copy_ref": item["copy_ref"],
                    "fetch_first_uncovered": item["fetch_first_uncovered"],
                    "source_text_in_this_call": False,
                } for item in navigation]
                required = measure(index)
            if (required is not None and required > allowance
                    and isinstance(run_scope, dict)
                    and isinstance(index.get("source_free_reading_navigation"), list)
                    and run_scope.get("inherited_source_refs") == [
                        item["copy_ref"] for item in index["source_free_reading_navigation"]
                    ]):
                run_scope.pop("inherited_source_refs")
                required = measure(index)
            if (required is not None and required > allowance
                    and isinstance(index.get("source_free_reading_navigation"), list)):
                # The source-free inventory already carries each retained copy
                # and its read_source_window route. Avoid a second cursor card
                # when the selected image needs the remaining input room.
                index.pop("source_free_reading_navigation")
                index["source_reading_navigation"] = "source_inventory"
                required = measure(index)
        if (allowance is not None and required is not None and required > allowance
                and compact_source_free_navigation_for_fit(index)):
            required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            required = compact_reference_index()
        if allowance is not None and required is not None and required > allowance:
            # Two complete checked windows can coexist when their exact text
            # is in the selected source packet. Page only repeated metadata;
            # preserve the task, other retained source refs, source-use checks,
            # any peer route, and the older-records reader.
            run_scope = index.get("run_scope")
            task_view = index.get("task")
            retrieval = index.get("source_retrieval")
            last_window = index.get("last_checked_window")
            dispositions = index.get("request_dispositions")
            pending_peer = bool(
                isinstance(dispositions, list) and len(dispositions) == 1
                and dispositions[0].get("status") == "unanswered"
                and isinstance(dispositions[0].get("recipient_control_ref"), dict)
                and dispositions[0].get("next_action") == (
                    "Continue independent work, or request wait_for_dependencies "
                    "and wait on this exact request and recipient control. "
                    "Use review_peer_answer after an answer arrives."
                )
            )
            no_peer = bool(
                not dispositions and not index.get("incoming_request")
                and not index.get("peer_answer_previews")
                and not index.get("peer_answer_review_cues")
                and not index.get("outgoing_request_message_refs")
            )
            if (
                control and len(sources) >= 2
                and selected_source_inputs is not None
                and len(selected_source_inputs) == len(sources)
                and isinstance(run_scope, dict)
                and isinstance(task_view, dict)
                and isinstance(task_view.get("objective"), str)
                and run_scope.get("question_in_task_objective") is True
                and run_scope.get("question_truncated") is False
                and run_scope.get("question_chars") == len(task_view["objective"])
                and isinstance(run_scope.get("inherited_source_refs"), list)
                and all(ref(item) in run_scope["inherited_source_refs"] for item in sources)
                and run_scope.get("additional_inherited_sources") == 0
                and isinstance(run_scope.get("scope_preview"), str)
                and run_scope.get("scope_chars") == len(run_scope["scope_preview"])
                and isinstance(retrieval, list) and len(retrieval) == len(sources)
                and all(
                    item.get("ref") == ref(source)
                    and item.get("status") == "permitted"
                    and item.get("selected_and_current_equal") is True
                    and isinstance(item.get("selected_input_scope"), dict)
                    and item["selected_input_scope"].get("status")
                    == "complete_extracted_text"
                    for item, source in zip(retrieval, sources, strict=True)
                )
                and isinstance(last_window, dict)
                and last_window.get("source_text_status")
                == "checked_window_passages_in_selected_source_packet"
                and last_window.get("read_event_page") == "older_records"
                and last_window.get("next_cursor") is None
                and isinstance(index.get("older_records"), dict)
                and index["older_records"].get("tool") == "read_context_page"
                and archived_turns
                and self.checked_window_is_selected_input(
                    archived_turns[-1], call=call, control=control,
                    selected_source_refs=tuple(ref(item) for item in sources),
                    selected_source_inputs=selected_source_inputs,
                )
                and (pending_peer or no_peer)
                and task_view.get("next_action")
                == "Choose a useful research action from the current evidence"
            ):
                run_scope = dict(run_scope)
                for key in ("additional_inherited_sources", "question_chars",
                            "question_truncated", "scope_chars"):
                    run_scope.pop(key)
                if run_scope.get("inherited_source_refs") == [ref(item) for item in sources]:
                    run_scope.pop("inherited_source_refs")
                index["run_scope"] = run_scope
                index["source_retrieval"] = [{
                    "ref": item["ref"], "status": item["status"],
                    "selected_input_scope": {
                        "status": item["selected_input_scope"]["status"],
                        **({"total_chars": item["selected_input_scope"]["total_chars"]}
                           if no_peer and "total_chars" in item["selected_input_scope"] else {}),
                    },
                } for item in retrieval]
                if pending_peer:
                    index.pop("last_checked_window")
                    dispositions[0]["next_action"] = (
                        "Wait via wait_for_dependencies; review via review_peer_answer."
                    )
                else:
                    index["last_checked_window"] = {
                        "window_ref": last_window["window_ref"],
                        "read_event_page": "older_records",
                        **{key: last_window[key] for key in (
                            "next_request", "next_section_request", "progress_feedback",
                        ) if key in last_window},
                    }
                    counts = index.get("record_counts")
                    if (isinstance(counts, dict)
                            and counts.get("routine_own_outcomes_compacted")
                            == counts.get("shared_updates")):
                        counts.pop("routine_own_outcomes_compacted", None)
                task_view.pop("next_action")
                if index.get("selected_model_id") == config["body"].get("model_id"):
                    index.pop("selected_model_id")
                required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            # A selected packet already carries each complete checked copy.
            # The archived read is still reachable through older_records, so
            # its duplicate retrieval and window cards can yield to source
            # text while the task and all inherited source refs stay visible.
            scope = index.get("run_scope")
            retrieval = index.get("source_retrieval")
            window = index.get("last_checked_window")
            older = index.get("older_records")
            if (control and len(sources) >= 2
                    and selected_source_inputs is not None
                    and len(selected_source_inputs) == len(sources)
                    and isinstance(scope, dict)
                    and scope.get("inherited_source_refs")
                    == control["body"].get("source_refs")
                    and isinstance(retrieval, list)
                    and len(retrieval) == len(sources)
                    and all(
                        item.get("ref") == ref(source)
                        and item.get("status") == "permitted"
                        and item.get("selected_input_scope", {}).get("status")
                        == "complete_extracted_text"
                        for item, source in zip(retrieval, sources, strict=True)
                    )
                    and isinstance(window, dict)
                    and window.get("read_event_page") == "older_records"
                    and isinstance(older, dict)
                    and older.get("tool") == "read_context_page"):
                index.pop("source_retrieval")
                index.pop("last_checked_window")
                required = measure(index)
        if allowance is not None and required is not None and required > allowance:
            target = index.get("followup_target")
            if not sources and isinstance(target, dict) and target.get("fetch_exact_parent_target"):
                target.pop("parent_details_page", None)
                if not target.get("unavailable_source_refs"):
                    target.pop("unavailable_source_refs", None)
                required = measure(index)
        if (allowance is not None and required is not None and required > allowance
                and not sources and isinstance(index.get("source_free_reading_navigation"), list)
                and isinstance(index.get("older_records"), dict)):
            # The inventory and older-records route still identify every
            # retained copy and saved detail. Reclaim duplicated scope and
            # default task metadata before denying a valid compact turn.
            if index.get("selected_model_id") == config["body"].get("model_id"):
                index.pop("selected_model_id")
            scope = index.get("run_scope")
            task_view = index.get("task")
            if isinstance(scope, dict):
                if scope.get("question_ref") == scope.get("run_ref"):
                    scope.pop("question_ref", None)
                if scope.get("additional_inherited_sources") == 0:
                    scope.pop("additional_inherited_sources", None)
                if (isinstance(task_view, dict) and scope.get("question")
                        == task_view.get("objective")
                        and scope.get("question_truncated") is False):
                    for key in ("question", "question_chars", "question_in_task_objective",
                                "question_truncated"):
                        scope.pop(key, None)
                if (isinstance(scope.get("scope_preview"), str)
                        and scope.get("scope_chars") == len(scope["scope_preview"])):
                    for key in ("scope_chars", "scope_sha256", "scope_truncated"):
                        scope.pop(key, None)
            if isinstance(task_view, dict):
                for key, default in (
                    ("next_action", "Choose a useful research action from the current evidence"),
                    ("expected_artifact", "Evidence-linked research contribution"),
                ):
                    if task_view.get(key) == default:
                        task_view.pop(key)
            required = measure(index)
        if (allowance is not None and required is not None and required > allowance
                and isinstance(index.get("recent_saved_passage_navigation"), list)
                and isinstance(index.get("older_records"), dict)):
            # Earlier search results remain in the exact older-records page.
            # Keep the latest inline route and as many prior routes as fit.
            prior = index["recent_saved_passage_navigation"]
            deferred = 0
            while prior and required > allowance:
                prior.pop()
                deferred += 1
                if not prior:
                    index.pop("recent_saved_passage_navigation")
                required = measure(index)
            if deferred:
                proposed = {**index, "prior_saved_passage_routes_deferred": deferred}
                if (measured := measure(proposed)) is not None and measured <= allowance:
                    index = proposed
                    required = measured
        if allowance is not None and required is not None and required > allowance:
            raise ContextOverflow(
                f"Required task, configuration and reference index needs {required} input tokens; allowance is {allowance}. Fetch smaller exact detail or repair this turn",
                required_tokens=required,
            )
        omissions = [
            {"type": label, "ref": ref(item), "reason": "input_allowance", "fetch": ref(item)}
            for label, item in candidates
        ]
        routine_omissions = [
            {
                "type": "shared_update",
                "ref": ref(item),
                "reason": (
                    "context_page_bookkeeping_compacted"
                    if (item["id"], item["version"]) in routine_page_keys
                    else "routine_own_executor_outcome_compacted"
                ),
                "fetch": ref(item),
            }
            for item in routine_own_outcomes
        ]
        history_omissions = [
            {
                "type": "completed_tool_turn",
                "ref": pointer,
                "reason": (
                    "context_page_bookkeeping_compacted"
                    if canonical(pointer) in page_suppressed_turns
                    else "completed_history_compacted"
                ),
                "fetch": pointer,
            }
            for pointer in archived_turns
        ]
        tool_page_omissions = [
            {
                "type": "tool_page_item",
                "ref": pointer,
                "reason": "saved_tool_page_compacted_for_input",
                "fetch": pointer,
                "source_tool_result_ref": compaction["saved_tool_result_ref"],
            }
            for compaction in tool_compactions
            for pointer in compaction.get("omitted_item_refs", [])
        ]
        packing_details = True

        def omission_view(positions: set[int]) -> dict | None:
            count = (
                len(positions)
                + sum(item["reason"] != "context_page_bookkeeping_compacted"
                      for item in routine_omissions)
                + sum(item["reason"] != "context_page_bookkeeping_compacted"
                      for item in history_omissions)
                + len(tool_page_omissions)
                + len(scope_omissions)
            )
            return _omission_marker(count, page_fetch, index.get("older_records"))

        if allowance is not None:
            index["omitted"] = omission_view(remaining_positions)
            # Some tiny details are shorter than their omission marker. Include
            # them before judging whether the exact index itself can fit.
            for position, (label, item) in enumerate(candidates):
                if position in preincluded:
                    continue
                if not message_payload_available(label, item):
                    continue
                if covered_by_peer_preview(label, item):
                    continue
                if current_incoming is not None and label == "request" and item["id"] == current_incoming["id"]:
                    continue
                if repeated_peer_message_request(label, item) is not None:
                    continue  # The final pass retains it if its complete question is not visible.
                detail = coordination_detail(label, item)
                remaining = remaining_positions - {position}
                proposed = {
                    **index,
                    "details": [*index["details"], detail],
                    "omitted": omission_view(remaining),
                }
                if measure(proposed) < measure(index):
                    index["details"].append(detail)
                    remaining_positions = remaining
                    index["omitted"] = omission_view(remaining_positions)
                    included.append(item)
                    preincluded.add(position)
            minimum = compact_reference_index()
            if minimum is not None and minimum > allowance:
                raise ContextOverflow(
                    "Exact reference and omission index exceeds this turn's input allowance"
                )
            # The final omission envelope can be smaller than the conservative
            # early reserve. Retry exact current direction before optional
            # history and detail use that newly available space.
            try_exact_direction()
            if latest_paste is not None and "current_user_direction" in index:
                for position, (label, item) in enumerate(candidates):
                    if (label != "user_input" or item["id"] != latest_paste["id"]
                            or position not in remaining_positions):
                        continue
                    remaining = remaining_positions - {position}
                    proposed = deepcopy(index)
                    proposed["current_unverified_paste"] = {
                        "ref": ref(item), "origin": "authenticated_local_user",
                        "kind": "unverified_pasted_evidence", "text": item["body"]["text"],
                    }
                    proposed["omitted"] = omission_view(remaining)
                    proposed.pop("user_input_guidance", None)
                    size = measure(proposed)
                    if size is not None and size > allowance:
                        original_index = index
                        index = proposed
                        size = compact_reference_index()
                        proposed = index
                        index = original_index
                    if size is not None and size > allowance:
                        # The model ID is pinned in the configuration and
                        # request; the run ref retains the exact scope.
                        proposed.pop("selected_model_id", None)
                        scope = proposed.get("run_scope")
                        if isinstance(scope, dict):
                            if scope.get("question_ref") == scope.get("run_ref"):
                                scope.pop("question_ref", None)
                            if scope.get("scope_truncated") is False:
                                scope.pop("scope_truncated", None)
                            scope.pop("scope_sha256", None)
                        size = measure(proposed)
                    if size is not None and size <= allowance:
                        index = proposed
                        remaining_positions = remaining
                        included.append(item)
                        preincluded.add(position)
                    break
            # The required index and exact omission envelope can become much
            # smaller than the conservative early estimate. Retry the same
            # authorized cue before spending room on optional history/detail.
            try_peer_answer_cues()
        # This actor's own note can carry earlier checked reading into a narrow
        # one-source turn. The note is draft context, never checked evidence.
        if (allowance is not None and len(sources) == 1
                and selected_source_inputs is not None
                and len(selected_source_inputs) == 1
                and isinstance(index.get("older_records"), dict)
                and index["older_records"].get("tool") == "read_context_page"):
            retrieval = index.get("source_retrieval")
            progress = index.get("source_progress")
            selected = selected_source_inputs[0]
            if (isinstance(retrieval, list) and len(retrieval) == 1
                    and isinstance(progress, list) and len(progress) == 1
                    and selected.get("copy_ref") == ref(sources[0])
                    and retrieval[0].get("ref") == ref(sources[0])
                    and retrieval[0].get("status") == "permitted"
                    and retrieval[0].get("current_ref") == ref(sources[0])
                    and retrieval[0].get("selected_input_scope", {}).get("status")
                    == "complete_extracted_text"
                    and progress[0].get("copy_ref") == ref(sources[0])
                    and progress[0].get("selected_input_coverage", {}).get("status")
                    == "complete_extracted_text"
                    and progress[0].get("extracted_text_coverage", {}).get("status")
                    == "complete_extracted_text"
                    and progress[0].get("latest_window_next_cursor") is None
                    and [span.get("ref") for span in progress[0].get("selected_spans", [])]
                    == selected.get("passage_refs")):
                note_positions = [
                    (position, item)
                    for position, (label, item) in enumerate(candidates)
                    if label == "note" and position in remaining_positions
                    and item["body"].get("status") == "peer_draft_not_accepted_evidence"
                    and isinstance(item["body"].get("text"), str)
                    and self.store.get("working_note", item["id"]) == item
                ]
                note_positions.sort(
                    key=lambda pair: (pair[1]["body"].get("updated_at", ""), pair[1]["id"]),
                    reverse=True,
                )
                for position, note in note_positions:
                    access = self.working_note_text_access(note)
                    dependencies = access["source_dependency_refs"]
                    if (access["status"] != "available"
                            or not access["dependency_lineage_complete"]
                            or len(dependencies) < 2
                            or all(pointer == ref(sources[0]) for pointer in dependencies)):
                        continue
                    proposed = deepcopy(index)
                    proposed["working_note_continuation"] = {
                        "ref": ref(note), "category": note["body"]["category"],
                        "status": note["body"]["status"],
                        "authority": "own_draft_not_source_evidence",
                        "text": note["body"]["text"],
                        "source_dependency_refs": dependencies,
                    }
                    proposed["omitted"] = omission_view(remaining_positions - {position})
                    if proposed.get("note_refs") == [ref(note)]:
                        proposed.pop("note_refs")
                    source_scope = retrieval[0]["selected_input_scope"]
                    proposed["source_retrieval"] = [{
                        "ref": ref(sources[0]), "status": "permitted",
                        "current_source_use_ref": retrieval[0].get("current_source_use_ref"),
                        "selected_input_scope": {
                            "status": source_scope["status"],
                            "total_chars": source_scope.get("total_chars"),
                            "scope": "retained_extracted_text_only",
                            "original_source_partial": progress[0]["extracted_text_coverage"].get(
                                "original_source_partial"
                            ),
                        },
                        "latest_read_window_ref": progress[0].get("latest_read_window_ref"),
                    }]
                    proposed.pop("source_progress", None)
                    proposed.pop("routine_own_outcomes", None)
                    counts = proposed.get("record_counts")
                    if isinstance(counts, dict):
                        if counts.get("routine_own_outcomes_compacted") == counts.get(
                            "shared_updates"
                        ):
                            counts.pop("routine_own_outcomes_compacted", None)
                        proposed["record_counts"] = {
                            key: count for key, count in counts.items() if count
                        }
                    if proposed.get("source_refs") == [ref(sources[0])]:
                        proposed.pop("source_refs")
                    scope = proposed.get("run_scope")
                    task_view = proposed.get("task")
                    if isinstance(scope, dict) and isinstance(task_view, dict):
                        if task_view.get("next_action") == (
                            "Choose a useful research action from the current evidence"
                        ):
                            task_view.pop("next_action")
                        if (scope.get("question_in_task_objective") is True
                                and scope.get("question_truncated") is False
                                and scope.get("question_chars") == len(
                                    task_view.get("objective", "")
                                )):
                            for key in ("question_ref", "question_chars", "question_truncated"):
                                scope.pop(key, None)
                        if (scope.get("scope_truncated") is False
                                and scope.get("scope_chars") == len(scope.get("scope_preview", ""))):
                            for key in ("scope_chars", "scope_sha256", "scope_truncated"):
                                scope.pop(key, None)
                        if scope.get("additional_inherited_sources") == 0:
                            scope.pop("additional_inherited_sources")
                    if proposed.get("selected_model_id") == config["body"].get("model_id"):
                        proposed.pop("selected_model_id")
                    size = measure(proposed)
                    if size is not None and size <= allowance:
                        index = proposed
                        remaining_positions.remove(position)
                        included.append(note)
                        preincluded.add(position)
                        break
        # One fully selected source can also carry its own saved draft across
        # a rebuild. Earlier fit passes may have paged source_progress and
        # current_ref, so validate the selected packet and current use instead
        # of requiring those optional index fields to survive compaction.
        if (allowance is not None and len(sources) == 1
                and (selected_source_inputs is None
                     or len(selected_source_inputs) == 1
                     and selected_source_inputs[0]["copy_ref"] == ref(sources[0])
                     and bool(selected_source_inputs[0]["passage_refs"]))
                and self._source_status(sources[0])["model_input_status"] == "permitted"
                and isinstance(index.get("older_records"), dict)
                and index["older_records"].get("tool") == "read_context_page"):
            retrieval = index.get("source_retrieval")
            scope = index.get("run_scope")
            task_view = index.get("task")
            source_ref = ref(sources[0])
            if (isinstance(retrieval, list) and len(retrieval) == 1
                    and retrieval[0].get("ref") == source_ref
                    and retrieval[0].get("status") == "permitted"
                    and (retrieval[0].get("selected_and_current_equal") is True
                         or retrieval[0].get("current_ref") == source_ref)
                    and retrieval[0].get("selected_input_scope", {}).get("status")
                    == "complete_extracted_text"
                    and isinstance(scope, dict)
                    and scope.get("inherited_source_refs") == [source_ref]
                    and scope.get("additional_inherited_sources") == 0
                    and isinstance(scope.get("scope_preview"), str)
                    and scope.get("scope_chars") == len(scope["scope_preview"])
                    and scope.get("question_in_task_objective") is True
                    and scope.get("question_truncated") is False
                    and isinstance(task_view, dict)
                    and isinstance(task_view.get("objective"), str)
                    and scope.get("question_chars") == len(task_view["objective"])):
                note_positions = [
                    (position, item)
                    for position, (label, item) in enumerate(candidates)
                    if label == "note" and position in remaining_positions
                    and item["body"].get("status") == "peer_draft_not_accepted_evidence"
                    and isinstance(item["body"].get("text"), str)
                    and self.store.get("working_note", item["id"]) == item
                ]
                note_positions.sort(
                    key=lambda pair: (pair[1]["body"].get("updated_at", ""), pair[1]["id"]),
                    reverse=True,
                )
                for position, note in note_positions:
                    access = self.working_note_text_access(note)
                    if (access["status"] != "available"
                            or not access["dependency_lineage_complete"]
                            or access["source_dependency_refs"] != [source_ref]):
                        continue
                    proposed = deepcopy(index)
                    proposed["working_note_continuation"] = {
                        "ref": ref(note), "category": note["body"]["category"],
                        "status": note["body"]["status"],
                        "authority": "own_draft_not_source_evidence",
                        "text": note["body"]["text"],
                        "source_dependency_refs": [source_ref],
                        "source_status": "permitted",
                    }
                    proposed["omitted"] = omission_view(remaining_positions - {position})
                    if proposed.get("note_refs") == [ref(note)]:
                        proposed.pop("note_refs")
                    # The selected source packet carries this checked text;
                    # its current use and exact note ancestry were rechecked.
                    proposed.pop("source_retrieval", None)
                    proposed.pop("record_counts", None)
                    if proposed.get("selected_model_id") == config["body"].get("model_id"):
                        proposed.pop("selected_model_id")
                    proposed_scope = proposed["run_scope"]
                    for key in ("additional_inherited_sources", "question_chars",
                                "question_truncated", "question_in_task_objective",
                                "scope_chars", "inherited_source_refs", "authority"):
                        proposed_scope.pop(key, None)
                    if proposed_scope.get("scope_truncated") is False:
                        proposed_scope.pop("scope_truncated")
                    proposed_task = proposed["task"]
                    if proposed_task.get("next_action") == (
                        "Choose a useful research action from the current evidence"
                    ):
                        proposed_task.pop("next_action")
                    if proposed_task.get("expected_artifact") == (
                        "Evidence-linked research contribution"
                    ):
                        proposed_task.pop("expected_artifact")
                    size = measure(proposed)
                    if size is not None and size > allowance:
                        # The saved call and inclusion already bind the run;
                        # keep its explicit scope text in this packet.
                        proposed_scope.pop("run_ref", None)
                        size = measure(proposed)
                    if size is not None and size <= allowance:
                        index = proposed
                        remaining_positions.remove(position)
                        included.append(note)
                        preincluded.add(position)
                        break
        # A selected report or working-note window is exact working input.
        # Retain earlier checked reads when they fit, before optional board
        # metadata. Replay rechecks the original scope and current source use.
        base_past = list(past)
        insertion = tool_positions[0][1] if tool_positions else len(base_past)
        retained_exchanges: dict[int, list[dict]] = {}
        selected_windows = set()
        selected_answer_report_windows = {}
        selected_current_report_windows = {}
        repeated_current_report = None
        used_tool_call_ids = {
            call["id"] for message in base_past for call in message.get("tool_calls", [])
        }
        for message in base_past:
            if message.get("role") != "tool" or message.get("name") != "read_context_record":
                continue
            try:
                window = json.loads(message["content"])
            except (KeyError, TypeError, ValueError):
                continue
            if (isinstance(window, dict)
                    and window.get("schema") == "ora.context_record_window.v1"
                    and (window.get("report_text_status") == "available"
                         or isinstance(window.get("ref"), dict)
                         and window["ref"].get("kind") == "working_note"
                         and isinstance(window.get("text"), str)
                         and window.get("returned_chars") == len(window["text"]))):
                selected_windows.add(canonical({key: window.get(key) for key in (
                    "ref", "projection_sha256", "offset", "returned_chars",
                )}))
                if (isinstance(window.get("ref"), dict)
                        and window["ref"].get("kind") == "report"):
                    selected_current_report_windows[canonical({
                        key: window.get(key) for key in (
                            "ref", "projection_sha256", "offset", "returned_chars",
                        )
                    })] = window
            if (isinstance(window, dict)
                    and window.get("schema") == "ora.context_record_window.v1"
                    and isinstance(window.get("ref"), dict)
                    and window["ref"].get("kind") == "mail_answer"):
                report_window = window.get("related_report_window")
                if (isinstance(report_window, dict)
                        and report_window.get("schema") == "ora.context_record_window.v1"
                        and isinstance(report_window.get("ref"), dict)
                        and report_window["ref"].get("kind") == "report"
                        and report_window.get("report_text_status") == "available"
                        and isinstance(report_window.get("projection_sha256"), str)
                        and type(report_window.get("offset")) is int
                        and report_window["offset"] >= 0
                        and isinstance(report_window.get("text"), str)
                        and report_window.get("returned_chars") == len(report_window["text"])):
                    identity = canonical({key: report_window[key] for key in (
                        "ref", "projection_sha256", "offset", "returned_chars",
                    )})
                    selected_answer_report_windows[identity] = report_window
        for position in reversed(range(len(archived_turns))):
            pointer = archived_turns[position]
            continuation = self._retained_context_window(pointer, scope={
                "mission_id": mission_id, "actor_id": actor_id, "task_id": task["id"],
            })
            if continuation is None:
                continue
            exchange, receipt = continuation
            omission = next(item for item in history_omissions if item["ref"] == pointer)
            note_window = receipt["kind"] == "retained_working_note_window"
            reason_prefix = "working_note_window" if note_window else "report_window"
            identity = canonical({
                "ref": receipt["note_ref" if note_window else "report_ref"],
                **{key: receipt[key] for key in ("projection_sha256", "offset", "returned_chars")},
            })
            checked_window = json.loads(exchange[-1]["content"]) if exchange else None
            # The answer sidecar may request more characters than a direct read
            # that reaches the same end of the report. Compare every delivered
            # field except those two request limits, including text and navigation.
            checked_meaning = ({key: value for key, value in checked_window.items()
                                if key not in {"requested_limit", "effective_limit"}}
                               if isinstance(checked_window, dict) else None)
            answer_report = selected_answer_report_windows.get(identity)
            same_answer_report = (
                isinstance(answer_report, dict)
                and exchange[0].get("content") in (None, "")
                and checked_meaning == {key: value for key, value in answer_report.items()
                                        if key not in {"requested_limit", "effective_limit"}}
            ) if checked_meaning is not None else False
            if not exchange:
                omission["reason"] = reason_prefix + "_source_use_unavailable"
            elif identity in selected_windows or same_answer_report:
                receipt["status"] = "same_exact_window_already_in_input"
                current_report = selected_current_report_windows.get(identity)
                if (repeated_current_report is None and not note_window
                        and checked_window == current_report):
                    repeated_current_report = {
                        "status": "same_exact_report_page_returned_by_earlier_saved_call",
                        "previous_response_ref": pointer,
                        "offset": receipt["offset"],
                        "current_report_text_in_input": True,
                    }
            elif exchange[0]["tool_calls"][0]["id"] in used_tool_call_ids:
                # IDs need only have been unique in their original requests.
                # Do not rename saved calls or block current work when an old
                # optional exchange cannot share the current protocol history.
                omission["reason"] = reason_prefix + "_tool_call_id_conflict"
                receipt["status"] = "omitted_due_tool_call_id_conflict"
            else:
                trial = {**retained_exchanges, position: exchange}
                past = [*base_past[:insertion],
                        *(message for order in sorted(trial) for message in trial[order]),
                        *base_past[insertion:]]
                history_omissions.remove(omission)
                proposed = {**index, "omitted": omission_view(remaining_positions)}
                size = measure(proposed)
                if allowance is not None and size is not None and size > allowance:
                    # Prefer a previously read exact window over repeat catalog
                    # metadata and empty counters. Keep the same checked scope,
                    # source use and omission navigation; roll back a trial that
                    # still cannot fit without disturbing other selected text.
                    original_index = index
                    index = deepcopy(proposed)
                    size = compact_reference_index()
                    proposed = index
                    index = original_index
                if allowance is None or size is not None and size <= allowance:
                    retained_exchanges = trial
                    selected_windows.add(identity)
                    used_tool_call_ids.add(exchange[0]["tool_calls"][0]["id"])
                    index = proposed
                    included.extend((self.store.get(**pointer),
                                     self.store.get(**receipt["saved_tool_result_ref"])))
                    receipt["status"] = "included_exact_window"
                else:
                    history_omissions.append(omission)
                    omission["reason"] = reason_prefix + "_omitted_for_input_allowance"
                    receipt["status"] = "omitted_for_input_allowance"
                    past = [*base_past[:insertion],
                            *(message for order in sorted(retained_exchanges)
                              for message in retained_exchanges[order]),
                            *base_past[insertion:]]
            tool_compactions.append(receipt)
        history_omissions.sort(key=lambda item: archived_turns.index(item["ref"]))
        if shared_materials and "shared_materials" not in index:
            # A tight turn may first shed routine context and duplicate tool
            # history. Retry the smaller peer pointer against the resulting
            # measured input, before spending space on optional details.
            for anchor in (inclusion_id, None):
                overview = {**index, "shared_materials": {
                    "count": len(shared_materials),
                    "overview": _shared_material_overview(shared_materials[0], anchor),
                    "fetch": page_fetch,
                }}
                size = measure(overview)
                if allowance is None or size is not None and size <= allowance:
                    index = overview
                    break
        # Every pointer remains in the exact omission page. Show a few safe
        # host-checked metadata entries only if the complete context still fits;
        # neither report prose nor source bytes enter as optional candidates.
        for entry in shared_materials[:selection_limits.shared_material_previews]:
            proposed = {**index, "shared_materials": {
                "count": len(shared_materials),
                "entries": [*index.get("shared_materials", {}).get("entries", []),
                            _shared_material_reader_view(entry, inclusion_id)],
                "older_records": page_fetch,
            }}
            size = measure(proposed)
            if allowance is None or size is not None and size <= allowance:
                index = proposed
        # Keep actionable discovery pointers ahead of optional board detail.
        # These were verified against the exact response and current task above;
        # their linked pages remain uninspected. All omitted leads stay readable.
        for hit in browser_budget_hits:
            view = index["browser_search"]
            proposed = {**index, "browser_search": {
                **view,
                "source_inspection": "not_performed", "access_surface": "metadata",
                "available_hit_count": len(browser_budget_hits),
                "hits": [*view.get("hits", []), {
                    "hit_id": hit["hit_id"], "original_url": hit["original_url"],
                }],
            }}
            size = measure(proposed)
            if allowance is None or size is not None and size <= allowance:
                index = proposed
            else:
                break
        # Add optional detail only when it fits; the remaining records stay
        # saved and appear in the omission list with a way to retrieve them.
        for position, (label, item) in enumerate(candidates):
            if position in preincluded:
                continue
            if not message_payload_available(label, item):
                continue
            if covered_by_peer_preview(label, item):
                continue
            if current_incoming is not None and label == "request" and item["id"] == current_incoming["id"]:
                continue
            if allowance is not None and repeated_peer_message_visible(label, item):
                continue  # Exact record and permissions remain in the saved omission page.
            detail = coordination_detail(label, item)
            if allowance is None:
                index["details"].append(detail)
                included.append(item)
                remaining_positions.remove(position)
                continue
            remaining = remaining_positions - {position}
            proposed = {
                **index,
                "details": [*index["details"], detail],
                "omitted": omission_view(remaining),
            }
            size = measure(proposed)
            if size is not None and size <= allowance:
                index["details"].append(detail)
                remaining_positions = remaining
                index["omitted"] = omission_view(remaining_positions)
                included.append(item)
            elif preview := _unanswered_request_preview(item, actor_id):
                # This exact request remains in the omission page so the
                # complete saved record can still be read. The preview keeps
                # its question and recipient visible in the current turn.
                proposed = {**index, "details": [*index["details"], preview]}
                preview_size = measure(proposed)
                if preview_size is not None and preview_size <= allowance:
                    index["details"].append(preview)
                    included.append(item)
        order = {
            (label, item["kind"], item["id"], item["version"]): position
            for position, (label, item) in enumerate(candidates)
        }
        index["details"].sort(
            key=lambda entry: order[
                (entry["type"], entry["ref"]["kind"], entry["ref"]["id"], entry["ref"]["version"])
            ]
        )
        index["omitted"] = omission_view(remaining_positions)
        if repeated_current_report is not None:
            with_feedback = {**index, "reader_feedback": repeated_current_report}
            size = measure(with_feedback)
            if allowance is None or size is not None and size <= allowance:
                index = with_feedback
        if index.get("peer_answer_previews"):
            # An inline answer already carries this exact question, answer,
            # status, report, and author. Keep distinct peer work and every
            # saved page; remove repeated host pointers before dispatch.
            for card in index["peer_answer_previews"]:
                request = self.store.get(**card["request_ref"])
                message_ref = request["body"].get("message_ref") if request else None
                if isinstance(message_ref, dict):
                    outgoing = [pointer for pointer in index.get("outgoing_request_message_refs", [])
                                if not (pointer.get("kind") == message_ref.get("kind")
                                        and pointer.get("id") == message_ref.get("id"))]
                    if outgoing:
                        index["outgoing_request_message_refs"] = outgoing
                    else:
                        index.pop("outgoing_request_message_refs", None)
                remaining_answers = [pointer for pointer in index.get("request_answer_refs", [])
                                     if pointer != card["answer_ref"]]
                if remaining_answers:
                    index["request_answer_refs"] = remaining_answers
                else:
                    index.pop("request_answer_refs", None)
                dispositions = [disposition for disposition in index.get("request_dispositions", [])
                                if not (disposition.get("ref") == card["request_ref"]
                                        and disposition.get("answer_refs") == [card["answer_ref"]]
                                        and disposition.get("accepted_answer_ref") is None
                                        and disposition.get("replacement_request_ref") is None)]
                if dispositions:
                    index["request_dispositions"] = dispositions
                else:
                    index.pop("request_dispositions", None)
            if isinstance(index.get("routine_own_outcomes"), dict):
                index["routine_own_outcomes"].pop("recent_refs", None)
            prior_message_ids = {
                request["body"]["message_ref"]["id"]
                for pairs in own_replies.values() for request, _answer in pairs
                if isinstance(request["body"].get("message_ref"), dict)
                and any(disposition.get("ref") == ref(request)
                        for disposition in index.get("request_dispositions", []))
            }
            if prior_message_ids and index.get("message_refs"):
                remaining_messages = [pointer for pointer in index["message_refs"]
                                      if pointer.get("id") not in prior_message_ids]
                if remaining_messages:
                    index["message_refs"] = remaining_messages
                else:
                    index.pop("message_refs")
            drop_zero_counts(index)
        if index.get("peer_answer_review_cues"):
            refreshed = []
            for cue in index["peer_answer_review_cues"]:
                request = self.store.get(**cue["request_ref"])
                answer = self.store.get(**cue["answer_ref"])
                current = self._peer_answer_review_cue(
                    request, answer, mission_id=mission_id, actor_id=actor_id,
                    task_id=task["id"], inclusion_id=inclusion_id,
                    visible_messages=past,
                    control=control,
                )
                if current is None:
                    raise ContextError("Peer answer review cue lost its exact records")
                if "review_material" not in cue:
                    current.pop("review_material", None)
                    if current.get("report_delivery") == "essential_in_current_input":
                        current.pop("report_delivery")
                refreshed.append(current)
            proposed = {**index, "peer_answer_review_cues": refreshed}
            index = proposed

        # Earlier optional packing can leave less or more room than the first
        # required-index trial. Give any omitted current user amendment and a
        # separate unverified pasted note an exact reader route at this final
        # boundary. The shared reader arguments combine with either exact ref;
        # preview text never receives complete-text inclusion credit.
        omitted_inputs = {
            item["id"] for position, (label, item) in enumerate(candidates)
            if label == "user_input" and position in remaining_positions
        }
        direction_to_read = (latest_direction if latest_direction is not None
                             and latest_direction["id"] in omitted_inputs else None)
        paste_to_read = (latest_paste if latest_paste is not None
                         and latest_paste["id"] in omitted_inputs else None)
        if direction_to_read is not None:
            exposed = set(call["body"].get("exposed_tools", []))
            permitted = set(call["body"].get("permitted_tools", []))
            reader = {
                "tool": "read_context_record", "inclusion_id": inclusion_id,
                "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
            }
            if "exposed_tools" not in call["body"] or "read_context_record" in exposed:
                reader_status = "callable_now"
            elif "read_context_record" in permitted and "request_capability" in exposed:
                reader_status = "request_capability(tool_id=read_context_record) first"
            else:
                reader_status = "unavailable_this_turn"

            def try_input_read_cues(direction_chars: int, paste_chars: int) -> bool:
                nonlocal index
                view = {
                    "origin": "authenticated_local_user",
                }
                if reader_status != "unavailable_this_turn":
                    view["read"] = "reader + selected ref"
                    view["reader"] = reader
                    if reader_status != "callable_now":
                        view["reader_setup"] = reader_status
                else:
                    view["reader_status"] = reader_status
                if direction_to_read is not None:
                    text = direction_to_read["body"]["text"]
                    view["direction"] = {
                        "ref": ref(direction_to_read),
                        "prefix": text[:direction_chars],
                        "status": "prefix_only" if direction_chars else "read_required",
                    }
                if paste_to_read is not None:
                    text = paste_to_read["body"]["text"]
                    view["unverified_paste"] = {
                        "ref": ref(paste_to_read),
                        "prefix": text[:paste_chars],
                        "status": "unverified_prefix_only",
                    }
                proposed = deepcopy(index)
                proposed.pop("user_input_guidance", None)
                proposed["current_user_inputs"] = view
                original_index = index
                original_past = list(past)
                index = proposed
                size = measure(index)
                if (allowance is not None and size is not None and size > allowance
                        and compact_repeated_run_scope_for_direction(index)):
                    size = measure(index)
                if allowance is not None and size is not None and size > allowance:
                    size = compact_reference_index()
                if (allowance is not None and size is not None and size > allowance
                        and "record_counts" in index
                        and index["record_counts"].get("routine_own_outcomes_compacted")
                        == index["record_counts"].get("shared_updates")):
                    # Only this user-input trial needs the redundant count's
                    # room. Equality proves no other shared update is hidden.
                    index["record_counts"].pop("routine_own_outcomes_compacted", None)
                    size = measure(index)
                if (allowance is not None and size is not None and size > allowance
                        and defer_tool_inventory()):
                    # The long request-first catalog is recoverable through the
                    # attached discovery tool. Keep the two exact user-input
                    # read cards ahead of that optional navigation list.
                    size = measure(index)
                if allowance is None or size is not None and size <= allowance:
                    return True
                index = original_index
                past[:] = original_past
                return False

            for direction_chars, paste_chars in (
                (160, 80), (100, 50), (60, 30), (40, 20), (0, 0),
            ):
                if try_input_read_cues(direction_chars, paste_chars):
                    break
        if current_incoming is not None and "incoming_request" in index:
            # The request's originating message ref predates delivery. Name
            # only the exact latest delivered version omitted from this input.
            peer_message = priority_message
            omitted_message = peer_message is not None and any(
                position in remaining_positions and label == "message"
                and item is peer_message
                for position, (label, item) in enumerate(candidates)
            )
            exposed = set(call["body"].get("exposed_tools", []))
            permitted = set(call["body"].get("permitted_tools", []))
            callable_now = ("exposed_tools" not in call["body"]
                            or "read_context_record" in exposed)
            requestable = (not callable_now and "read_context_record" in permitted
                           and "request_capability" in exposed)
            if (omitted_message and priority_payload_distinct and (callable_now or requestable)
                    and self._peer_message_text_access(peer_message)["status"] == "available"):
                pointer = ref(peer_message)
                proposed = deepcopy(index)
                proposed["incoming_request"]["peer_payload"] = {
                    "status": "omitted_from_input",
                    "authority": "unverified_peer_data",
                    "availability": (
                        "Saved peer message available to read. Text omitted from this input."
                    ),
                    "read_request": {
                        "tool": "read_context_record", "inclusion_id": inclusion_id,
                        **pointer, "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                    },
                    **({"reader_setup": "request_capability(tool_id=read_context_record) first"}
                       if requestable else {}),
                }
                remaining_messages = [item for item in proposed.get("message_refs", [])
                                      if item != pointer]
                if remaining_messages:
                    proposed["message_refs"] = remaining_messages
                else:
                    proposed.pop("message_refs", None)
                # This card is addressed to the current actor, so its
                # recipient ID adds no scope information beside the exact
                # request ref and authorized message read.
                proposed["incoming_request"].pop("recipient_id", None)
                original_index = index
                index = proposed
                size = measure(index)
                if allowance is not None and size is not None and size > allowance:
                    # The open request card already gives this peer's question,
                    # status and exact ref. Reclaim only matching empty host
                    # metadata, plus the self-recipient ID, before sacrificing
                    # its actionable saved-payload route.
                    dispositions = index.get("request_dispositions", [])
                    redundant = [item for item in dispositions
                                 if item.get("ref") == ref(current_incoming)
                                 and set(item) == {
                                     "ref", "status", "answer_refs",
                                     "accepted_answer_ref", "replacement_request_ref",
                                 }
                                 and item.get("status") == "unanswered"
                                 and not item.get("answer_refs")
                                 and item.get("accepted_answer_ref") is None
                                 and item.get("replacement_request_ref") is None]
                    if redundant:
                        index["request_dispositions"] = [item for item in dispositions
                                                         if item not in redundant]
                        if not index["request_dispositions"]:
                            index.pop("request_dispositions")
                    index["incoming_request"].pop("recipient_id", None)
                    counts = index.get("record_counts", {})
                    if counts.get("messages") == 1:
                        counts.pop("messages")
                    if counts.get("requests") == 1:
                        counts.pop("requests")
                    size = measure(index)
                if allowance is not None and size is not None and size > allowance:
                    size = compact_reference_index()
                if ("peer_payload" not in index.get("incoming_request", {})
                        or allowance is not None and size is not None and size > allowance):
                    index = original_index
        if (index.get("incoming_request") or index.get("peer_answer_previews")
                or index.get("peer_answer_review_cues")):
            # Pack optional history first; then remove repeated scope/source
            # navigation so its saved tokens lower this actual model request.
            compact_peer_projection(index)
        if current_incoming is not None and "incoming_request" in index:
            # Add explicit response guidance only after packing actual text.
            # It must not shorten a previously fitting question or source.
            proposed = deepcopy(index)
            card = proposed["incoming_request"]
            card["response_needed"] = True
            complete_question = card.get("question_delivery") == "full_saved_text" or (
                card.get("question_delivery") == "full_in_current_tool_result"
                and current_incoming_question_in_tool_result()
            )
            exposed = set(call["body"].get("exposed_tools", []))
            permitted = set(call["body"].get("permitted_tools", []))
            reply_callable = "publish_result" in exposed
            reply_requestable = ("publish_result" in permitted
                                 and "request_capability" in exposed)
            if complete_question and (reply_callable or reply_requestable):
                card["reply"] = {
                    "tool": "publish_result", "answer_request_id": current_incoming["id"],
                }
                if not reply_callable:
                    card["reply_setup"] = {
                        "tool": "request_capability", "tool_id": "publish_result",
                    }
            size = measure(proposed)
            if allowance is None or size is not None and size <= allowance:
                index = proposed
            if complete_question and "peer_turn" in exposed:
                card = {**index["incoming_request"], "reply_keep_open": {
                    "tool": "peer_turn", "report": {
                        "kind": "reply", "request_id": current_incoming["id"],
                        "request_version": current_incoming["version"],
                    },
                }}
                if "reply" in card:
                    card["reply_finishes_task"] = True
                proposed = {**index, "incoming_request": card}
                size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
        if index.get("omitted") is None and not candidates and not shared_materials:
            # The saved inclusion can still page routine history. An empty
            # actionable page with no record-reader target is not a useful cue.
            index.pop("older_records", None)
        page_result = (self.store.get(**latest_page_receipt["result_ref"])
                       if latest_page_receipt is not None else None)
        if (page_result is not None
                and not any(message.get("role") == "tool"
                            and message.get("tool_call_id")
                            == page_result["body"].get("tool_call_id")
                            for message in past)):
            # The returned page is no longer in conversation history. Keep
            # its old inclusion coordinate and exact record reader ahead of
            # repeated index metadata; a fresh older_records ID starts a new
            # index and cannot continue that earlier page.
            exposed = set(call["body"].get("exposed_tools", []))
            permitted = set(call["body"].get("permitted_tools", []))
            records = latest_page_receipt["returned_records"]
            read_requestable = ("read_context_record" in exposed
                                or "read_context_record" in permitted
                                and "request_capability" in exposed)
            page_requestable = ("read_context_page" in exposed
                                or "read_context_page" in permitted
                                and "request_capability" in exposed)
            if (any("read_request" in item for item in records) and not read_requestable
                    or latest_page_receipt["next_cursor"] is not None
                    and not page_requestable):
                raise ContextOverflow("Saved context page has no current scoped reader")

            compact_cue = dict(latest_page_receipt)
            request_item = next((item for item in records
                                 if item["type"] == "request"
                                 and current_incoming is not None
                                 and item["ref"] == ref(current_incoming)), None)
            message_item = next((item for item in records
                                 if item["type"] == "message"
                                 and "read_request" in item), None)
            if (request_item is not None and message_item is not None
                    and index.get("incoming_request", {}).get("question_delivery")
                    == "full_saved_text"):
                compact_cue = {key: compact_cue[key] for key in (
                    "result_ref", "inclusion_id", "cursor", "next_cursor", "total",
                )}
                compact_cue["read_message"] = message_item["read_request"]
            if ("read_context_record" not in exposed
                    and ("read_message" in compact_cue
                         or any("read_request" in item for item in records))):
                compact_cue["reader_setup"] = (
                    "request_capability(tool_id=read_context_record) first"
                )

            def compact_page_duplicate_source(view: dict) -> None:
                scope = view.get("run_scope")
                delivery = view.get("source_read_delivery")
                if not isinstance(scope, dict):
                    return
                if not isinstance(delivery, dict):
                    navigation = view.get("source_free_reading_navigation")
                    if (scope.get("authority") == "saved_user_scope_not_source_instruction"
                            and scope.get("question_in_task_objective") is True
                            and scope.get("question_truncated") is False
                            and isinstance(scope.get("scope_preview"), str)
                            and scope.get("scope_chars") == len(scope["scope_preview"])
                            and scope.get("additional_inherited_sources") == 0
                            and isinstance(navigation, list) and navigation
                            and all(isinstance(item, dict) for item in navigation)
                            and scope.get("inherited_source_refs") == [
                                item.get("copy_ref") for item in navigation
                            ]
                            and "read_source_window" in permitted
                            and ("read_source_window" in exposed
                                 or "request_capability" in exposed)
                            and all(
                                isinstance(item, dict)
                                and item.get("source_text_in_this_call") is False
                                and isinstance(item.get("copy_ref"), dict)
                                and set(item["copy_ref"]) == {"kind", "id", "version"}
                                and (copy := self.store.get(**item["copy_ref"])) is not None
                                and self._source_status(copy)["model_input_status"]
                                    == "permitted"
                                and isinstance(item.get("fetch_first_uncovered"), dict)
                                and item["fetch_first_uncovered"].get("tool")
                                    == "read_source_window"
                                and item["fetch_first_uncovered"].get("source_id")
                                    == item["copy_ref"].get("id")
                                and item["fetch_first_uncovered"].get("source_version")
                                    == item["copy_ref"].get("version")
                                for item in navigation
                            )):
                        view["run_scope"] = {
                            key: scope[key]
                            for key in ("authority", "run_ref", "scope_preview")
                        }
                    return
                copy_ref = delivery.get("copy_ref")
                copy = (self.store.get(**copy_ref)
                        if isinstance(copy_ref, dict)
                        and set(copy_ref) == {"kind", "id", "version"}
                        and copy_ref.get("kind") == "source_copy" else None)
                if (copy is None or self._source_status(copy)["model_input_status"]
                        != "permitted"
                        or "read_source_window" not in permitted
                        or not ("read_source_window" in exposed
                                or "request_capability" in exposed)
                        or delivery.get("status") not in {
                            "saved_text_omitted_for_input_fit",
                            "saved_text_not_selected_for_current_input",
                        }
                        or delivery.get("source_text_in_this_call") is not False
                        or delivery.get("saved_read_succeeded") is not True
                        or delivery.get("latest_window_next_cursor") is not None
                        or delivery.get("first_uncovered_cursor") is not None
                        or not isinstance(delivery.get("window_ref"), dict)
                        or not set(delivery) <= {
                            "copy_ref", "coverage_basis", "first_uncovered_cursor",
                            "latest_window_next_cursor", "next_action",
                            "past_model_delivery", "requested_window", "result_ref",
                            "returned_chars", "saved_read_succeeded",
                            "source_text_in_this_call", "status", "window_ref",
                        }):
                    return
                view["source_read_delivery"] = {
                    key: delivery[key] for key in (
                        "copy_ref", "status", "source_text_in_this_call",
                    )
                }
                view["source_read_delivery"]["model_input_status"] = "permitted"
                view["source_read_delivery"]["next_action"] = (
                    "Use source inventory or read_source_window for exact text."
                )

            for cue, compact in ((latest_page_receipt, False), (compact_cue, True)):
                proposed = deepcopy(index)
                proposed["recent_context_page"] = cue
                size = measure(proposed)
                if (compact and allowance is not None and size is not None
                        and size > max(1, allowance - 64)):
                    drop_zero_counts(proposed)
                    proposed.pop("selected_model_id", None)
                    if proposed.get("details") == []:
                        proposed.pop("details")
                    if proposed.get("request_dispositions") == []:
                        proposed.pop("request_dispositions")
                    incoming = proposed.get("incoming_request")
                    if (request_item is not None and isinstance(incoming, dict)
                            and incoming.get("question_delivery") == "full_saved_text"
                            and incoming.get("saved_question_has_no_hidden_suffix") is True
                            and incoming.get("recipient_id") == actor_id):
                        incoming.pop("saved_question_has_no_hidden_suffix")
                        incoming.pop("recipient_id")
                    compact_page_duplicate_source(proposed)
                    size = measure(proposed)
                    if size is not None and size > allowance:
                        # The exact older-records page and recent result card
                        # retain the history route; counts are optional here.
                        proposed.pop("record_counts", None)
                        size = measure(proposed)
                    if size is not None and size > allowance:
                        # After a reader attachment, optional history can
                        # crowd out the very page it was requested to read.
                        # The checked page keeps its original inclusion and
                        # next cursor; retain the active task, full current
                        # request, authenticated input, and source route.
                        essential = {key: proposed[key] for key in (
                            "schema", "authority", "task_ref", "task", "run_scope",
                            "older_records",
                            "incoming_request", "current_user_direction",
                            "current_user_inputs", "peer_answer_previews",
                            "peer_answer_review_cues", "shared_materials",
                            "source_read_delivery",
                            "source_retrieval", "source_free_reading_navigation",
                            "recent_context_page",
                        ) if key in proposed}
                        if ("task" in essential and "run_scope" in essential
                                and ("source_read_delivery" in essential
                                     or "source_retrieval" in essential
                                     or "source_free_reading_navigation" in essential)):
                            proposed = essential
                            size = measure(proposed)
                            if (size is not None and size > allowance
                                    and compact_source_free_navigation_for_fit(proposed)):
                                size = measure(proposed)
                                if size is not None and size > allowance:
                                    # The exact, currently permitted inventory is
                                    # already in this request. Keep its route once
                                    # rather than dropping older-record navigation.
                                    proposed.pop("source_free_reading_navigation")
                                    proposed["source_reading_navigation"] = "source_inventory"
                                    size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
                    break
            else:
                raise ContextOverflow("Saved context page route cannot fit this model request")
        # A short accepted parent report can be more useful than its initial
        # preview in a follow-up. Recheck exact ancestry and current source use
        # after compaction, then spend only measured spare room. The scoped
        # reader remains available when the complete text cannot fit.
        target_view = index.get("followup_target")
        if (allowance is not None and followup_target_ref is not None
                and isinstance(target_view, dict)
                and target_view.get("target_ref") == followup_target_ref
                and target_view.get("target_text_status") == "available"):
            parent_report = self.store.get(**followup_target_ref)
            followup_run = self.store.get(**run_ref) if run_ref else None
            parent_snapshot = (self.store.get(
                "research_snapshot", followup_run["body"].get("parent_snapshot_id"), 1,
            ) if followup_run else None)
            if (parent_report is not None and parent_report["kind"] == "report"
                    and followup_run is not None and parent_snapshot is not None
                    and followup_run["body"].get("target_ref") == followup_target_ref
                    and followup_target_ref in parent_snapshot["body"].get(
                        "inspection", {}
                    ).get("acceptedOutputReferences", [])):
                access = self._target_text_access(
                    parent_report, parent_snapshot, (ref(source) for source in sources),
                )
                body = parent_report["body"].get("body")
                if (access["status"] == "available"
                        and access["dependency_lineage_complete"]
                        and not access["unavailable_source_refs"]
                        and isinstance(body, str)
                        and len(body) <= MAX_INLINE_PARENT_REPORT_CHARS):
                    body_field = '"body":' + canonical(body)
                    in_current_reader = False
                    for message in past:
                        if message.get("role") != "tool" or message.get("name") != "read_context_record":
                            continue
                        try:
                            window = json.loads(message.get("content", ""))
                        except (TypeError, ValueError):
                            continue
                        if (isinstance(window, dict)
                                and window.get("ref") == followup_target_ref
                                and window.get("report_text_status") == "available"
                                and window.get("offset") == 0
                                and isinstance(window.get("text"), str)
                                and body_field in window["text"]):
                            in_current_reader = True
                            break
                    if not in_current_reader:
                        proposed = deepcopy(index)
                        target = proposed["followup_target"]
                        target.pop("target_body_preview", None)
                        target.pop("preview_truncated_for_budget", None)
                        target.pop("status", None)
                        target["target_body_text"] = body
                        target["target_body_delivery"] = "complete_saved_body"
                        target["source_dependency_refs"] = access["source_dependency_refs"]
                        target["additional_source_dependencies"] = 0
                        size = measure(proposed)
                        if size is not None and size > allowance:
                            # The exact report, source lineage, parent-scope
                            # reader and current task take priority over
                            # duplicate counts and optional display metadata.
                            proposed.pop("record_counts", None)
                            proposed.pop("selected_model_id", None)
                            if proposed.get("details") == []:
                                proposed.pop("details")
                            for key in (
                                "target_title", "target_citation_count",
                                "target_body_chars", "target_body_sha256",
                                "parent_snapshot_ref", "parent_scope_omitted_for_budget",
                            ):
                                target.pop(key, None)
                            scope = proposed.get("run_scope")
                            task_view = proposed.get("task")
                            if isinstance(scope, dict) and isinstance(task_view, dict):
                                if (scope.get("question_in_task_objective") is True
                                        and scope.get("question_truncated") is False
                                        and scope.get("question_chars") == len(
                                            task_view.get("objective", "")
                                        )):
                                    for key in (
                                        "question_chars", "question_in_task_objective",
                                        "question_truncated",
                                    ):
                                        scope.pop(key, None)
                                if scope.get("additional_inherited_sources") == 0:
                                    scope.pop("additional_inherited_sources", None)
                                if task_view.get("next_action") == (
                                    "Choose a useful research action from the current evidence"
                                ):
                                    task_view.pop("next_action")
                                if task_view.get("expected_artifact") == (
                                    "Evidence-linked research contribution"
                                ):
                                    task_view.pop("expected_artifact")
                            size = measure(proposed)
                        if size is not None and size <= allowance:
                            index = proposed
        if latest_direction is not None and latest_direction["id"] in omitted_inputs:
            current_inputs = index.get("current_user_inputs")
            if (not isinstance(current_inputs, dict)
                    or current_inputs.get("direction", {}).get("ref") != ref(latest_direction)
                    or not isinstance(current_inputs.get("reader"), dict)
                    or current_inputs["reader"].get("tool") != "read_context_record"
                    or current_inputs["reader"].get("inclusion_id") != inclusion_id):
                raise ContextOverflow(
                    "Current authenticated direction has no exact text or scoped reader "
                    "in this model request"
                )
        if (allowance is not None and index.get("source_free_reading_navigation")
                and index.get("selected_model_id") == config["body"].get("model_id")):
            # The exact model remains pinned in this call's configuration and
            # serialized request. Source-free recovery needs that small amount
            # of room for its source inventory and current peer routes.
            index.pop("selected_model_id")
            scope = index.get("run_scope")
            if isinstance(scope, dict) and scope.get("additional_inherited_sources") == 0:
                scope.pop("additional_inherited_sources")
            task_view = index.get("task")
            if (isinstance(task_view, dict)
                    and task_view.get("expected_artifact")
                    == "Evidence-linked research contribution"):
                task_view.pop("expected_artifact")
        if (control is not None and archived_turns and not current_turns
                and "current_tool_feedback" not in index):
            feedback = self._recent_stale_proposal_feedback(
                archived_turns[-1], control, mission_id=mission_id,
                actor_id=actor_id, task_id=task["id"],
            ) or self._recent_attached_selection_feedback(
                archived_turns[-1], call, mission_id=mission_id,
                actor_id=actor_id, task_id=task["id"],
            )
            if feedback is not None:
                proposed = deepcopy(index)
                proposed["current_tool_feedback"] = feedback
                size = measure(proposed)
                if (allowance is not None and size is not None and size > allowance
                        and proposed.get("source_free_reading_navigation")
                        and isinstance(proposed.get("older_records"), dict)):
                    # Saved counts and default task hints are still pageable;
                    # retain the current correction and source-reader route.
                    proposed.pop("record_counts", None)
                    if proposed.get("details") == []:
                        proposed.pop("details")
                    task_view = proposed.get("task")
                    if isinstance(task_view, dict):
                        for key, default in (
                            ("next_action", "Choose a useful research action from the current evidence"),
                            ("expected_artifact", "Evidence-linked research contribution"),
                        ):
                            if task_view.get(key) == default:
                                task_view.pop(key)
                    scope = proposed.get("run_scope")
                    if (isinstance(scope, dict) and isinstance(task_view, dict)
                            and scope.get("question_in_task_objective") is True
                            and scope.get("question_truncated") is False
                            and scope.get("question") == task_view.get("objective")):
                        scope.pop("question")
                    size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
                elif (index.get("task", {}).get("next_action") in {
                    None, "Choose a useful research action from the current evidence",
                }
                      and (feedback.get("status") == "already_attached"
                           or index.get("source_free_reading_navigation")
                           and isinstance(index.get("older_records"), dict))):
                    # The full card can crowd a source-heavy packet. Replace
                    # only a generic task hint; never overwrite a peer's or
                    # user's substantive next action.
                    compact = deepcopy(index)
                    if feedback.get("code") == "stale_proposal_version":
                        pointer = feedback["current_proposal_ref"]
                        compact["task"]["next_action"] = (
                            f"Stale {feedback['tool']}: current "
                            f"{pointer['id']} v{pointer['version']}. "
                            f"Use board_read or fresh {feedback['tool']}."
                        )
                    else:
                        compact["task"]["next_action"] = feedback["next_action"]
                    if compact.get("source_free_reading_navigation"):
                        compact.pop("record_counts", None)
                        if compact.get("details") == []:
                            compact.pop("details")
                        scope = compact.get("run_scope")
                        inherited = (scope.get("inherited_source_refs")
                                     if isinstance(scope, dict) else None)
                        if isinstance(inherited, list):
                            for message in past:
                                if message.get("role") != "user":
                                    continue
                                try:
                                    notice = json.loads(message.get("content", ""))
                                except (TypeError, ValueError):
                                    continue
                                if not isinstance(notice, dict):
                                    continue
                                notice_inventory = notice.get("inventory")
                                inventory_ref = (notice_inventory.get("inventory_ref")
                                                 if isinstance(notice_inventory, dict) else None)
                                inventory = (self.store.get(**inventory_ref)
                                             if isinstance(inventory_ref, dict)
                                             and set(inventory_ref) == {"kind", "id", "version"}
                                             and inventory_ref.get("kind")
                                             == "mission_source_inventory"
                                             and isinstance(inventory_ref.get("id"), str)
                                             and isinstance(inventory_ref.get("version"), int)
                                             else None)
                                if (notice.get("authority")
                                        == "saved_host_source_index_not_source_instruction"
                                        and notice.get("source_context_mode")
                                        == "source_free_recovery"
                                        and inventory is not None
                                        and inventory["body"].get("control_ref") == ref(control)
                                        and inventory["body"].get("source_refs") == inherited
                                        and inherited == control["body"].get("source_refs")):
                                    scope.pop("inherited_source_refs")
                                    break
                    size = measure(compact)
                    if size is not None and size <= allowance:
                        index = compact
        if control is not None:
            # A source-heavy packet can fit the source while paging the full
            # peer cue. Keep the one missing report read prominent and scoped
            # to this requester; an answer ID alone is not review material.
            visible_answers = {
                card["answer_ref"]["id"] for key in (
                    "peer_answer_previews", "peer_answer_review_cues",
                ) for card in index.get(key, [])
            }
            for answer in actionable_answers:
                if answer["id"] in visible_answers:
                    continue
                request = request_by_id.get(answer["body"].get("request_id"))
                if request is None:
                    continue
                cue = self._peer_answer_review_cue(
                    request, answer, mission_id=mission_id, actor_id=actor_id,
                    task_id=task["id"], inclusion_id=inclusion_id,
                    visible_messages=past, control=control,
                )
                if (cue is None
                        or cue.get("report_delivery") == "complete_in_input"
                        or (cue.get("report_delivery") == "essential_in_current_input"
                            and "review_material" not in cue)
                        or not isinstance(cue.get("read_request"), dict)):
                    continue
                proposed = deepcopy(index)
                partial_answer = answer["body"].get("partial") is True
                proposed["peer_report_next_read"] = {
                    "answer_ref": cue["answer_ref"],
                    "request_ref": cue["request_ref"],
                    "peer_answer_status": (
                        "saved_partial_available" if partial_answer
                        else "saved_available"
                    ),
                    "review_status": "pending",
                    "next_action": (
                        "Read this saved partial report with read_request; then decide if more peer input is needed."
                        if partial_answer else
                        "Use read_request before review_peer_answer; do not wait for this saved answer."
                    ),
                    "read_request": cue["read_request"],
                    **{key: cue[key] for key in ("question", "question_chars",
                                                   "question_status", "read_full_question")
                       if key in cue},
                }
                task_view = proposed.get("task")
                if isinstance(task_view, dict):
                    if task_view.get("next_action") == (
                        "Choose a useful research action from the current evidence"
                    ):
                        task_view["next_action"] = (
                            "Partial answer saved; read peer_report_next_read before next work."
                            if partial_answer else
                            "Answer saved; read peer_report_next_read before review."
                        )
                    if task_view.get("expected_artifact") == (
                        "Evidence-linked research contribution"
                    ):
                        task_view.pop("expected_artifact")
                if proposed.get("selected_model_id") == config["body"].get("model_id"):
                    proposed.pop("selected_model_id")
                size = measure(proposed)
                if allowance is not None and size is not None and size > allowance:
                    # The compact route replaces only this answer's duplicate
                    # disposition; other peer work and source routes remain.
                    dispositions = proposed.get("request_dispositions")
                    if isinstance(dispositions, list):
                        remaining = [item for item in dispositions
                                     if not (
                                         item.get("ref") == cue["request_ref"]
                                         and item.get("answer_refs") == [cue["answer_ref"]]
                                         and item.get("accepted_answer_ref") is None
                                         and item.get("replacement_request_ref") is None
                                     )]
                        if remaining:
                            proposed["request_dispositions"] = remaining
                        else:
                            proposed.pop("request_dispositions", None)
                    size = measure(proposed)
                if allowance is not None and size is not None and size > allowance:
                    answer_refs = proposed.get("request_answer_refs")
                    if isinstance(answer_refs, list):
                        remaining = [pointer for pointer in answer_refs
                                     if pointer != cue["answer_ref"]]
                        if remaining:
                            proposed["request_answer_refs"] = remaining
                        else:
                            proposed.pop("request_answer_refs", None)
                    message_ref = request["body"].get("message_ref")
                    outgoing = proposed.get("outgoing_request_message_refs")
                    if isinstance(message_ref, dict) and isinstance(outgoing, list):
                        remaining = [pointer for pointer in outgoing
                                     if not (
                                         pointer.get("kind") == message_ref.get("kind")
                                         and pointer.get("id") == message_ref.get("id")
                                     )]
                        if remaining:
                            proposed["outgoing_request_message_refs"] = remaining
                        else:
                            proposed.pop("outgoing_request_message_refs", None)
                    size = measure(proposed)
                if allowance is not None and size is not None and size > allowance:
                    # Counts remain available through older_records; the peer
                    # question and current report reader are needed now.
                    proposed.pop("record_counts", None)
                    size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
                    break
            # This is a view of saved peer work, not a second status record.
            # Delivery comes only from this prepared packet. Earlier captured
            # pages may set a reader cursor, but cannot make a stateless model
            # request count as having the report in hand.
            delivery = {}
            for card in index.get("peer_answer_previews", []):
                delivery[card["answer_ref"]["id"]] = {
                    "visibility": "complete_in_input",
                }
            for cue in index.get("peer_answer_review_cues", []):
                answer_ref = cue["answer_ref"]
                answer = self.store.get(**answer_ref)
                report_ref = answer["body"].get("artifact_ref") if answer else None
                seen = (_peer_report_delivery(past, report_ref)[0]
                        if isinstance(report_ref, dict) else "unread_in_input")
                visibility = (
                    "complete_in_input"
                    if cue.get("report_delivery") in {
                        "complete_in_input", "essential_in_current_input",
                    } or seen == "complete_in_input"
                    else "partial_in_input" if seen == "partial_in_input"
                    else "unread_in_input"
                )
                observed = {"visibility": visibility}
                if visibility != "complete_in_input" and isinstance(
                    cue.get("read_request"), dict
                ):
                    observed["read_request"] = cue["read_request"]
                delivery[answer_ref["id"]] = observed
            projected = PeerMailbox(self.store).task_work_status(
                control, answer_delivery=delivery,
            )
            if projected["requests"]:
                compact = {"scope_required": projected["scope_required"], "requests": []}
                for request in projected["requests"]:
                    item = {"request_ref": request["request_ref"],
                            "state": request["work_state"]}
                    if request["answers"]:
                        latest = request["answers"][-1]
                        item["answer_id"] = latest["answer_ref"]["id"]
                    for key in ("next_action", "wake_on", "next_wake_at"):
                        if key in request:
                            item[key] = request[key]
                    compact["requests"].append(item)
                proposed = {**index, "peer_work_status": compact}
                size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
        # Reviewed lessons are advisory cross-run context. Their store can
        # grow; only the measured request decides how many short rows fit.
        # A reader remains available for every other current reviewed head.
        if (allowance is not None
                and "read_system_memory" in call["body"].get("permitted_tools", [])
                and ("request_capability" in call["body"].get("exposed_tools", [])
                     or "read_system_memory" in call["body"].get("exposed_tools", []))):
            memory = SystemMemory(self.system_memory_store)
            try:
                lessons = list(memory.index_rows())
            except SystemMemoryError:
                lessons = []  # Advisory memory cannot block current research.
            if lessons:
                task_terms = set(re.findall(
                    r"[a-z][a-z0-9]{3,}",
                    (current_task["body"].get("objective") or "").lower().replace("_", " "),
                ))

                def lesson_score(item: dict) -> int:
                    words = set(re.findall(
                        r"[a-z][a-z0-9]{3,}",
                        " ".join((item["trigger"], item["correction"],
                                  *item["tags"])).lower().replace("_", " "),
                    ))
                    return len(task_terms & words)

                # Relevance leads; among equally matching lessons, prefer the
                # latest reviewed correction rather than an arbitrary ID.
                lessons.sort(key=lambda item: item["lesson_id"])
                lessons.sort(
                    key=lambda item: str((memory.store.get(**item["ref"]) or {})
                                         .get("body", {}).get("review", {})
                                         .get("reviewed_at") or ""),
                    reverse=True,
                )
                lessons.sort(key=lesson_score, reverse=True)
                memory_card = {
                    "authority": "reviewed_prior_run_advisory_not_source_evidence",
                    "store_id": memory.store_id,
                    "reviewed_total": len(lessons),
                    "shown": [],
                    "other_lesson_count": len(lessons),
                    "list_request": {"tool": "read_system_memory", "limit": 20,
                                     "after_id": ""},
                    "reader_setup": (
                        None if "read_system_memory" in call["body"].get(
                            "exposed_tools", []) else
                        {"tool": "request_capability", "tool_id": "read_system_memory"}
                    ),
                    "interpretation": (
                        "Apply only when a lesson matches this task. Current instructions, "
                        "permissions and inspected evidence govern; old source access is not granted."
                    ),
                }
                candidate = {**index, "system_memory": memory_card}
                original_size = measure(index)
                maximum_added = min(
                    400 if config["body"].get("provider") == "groq" else 2500,
                    max(0, allowance // 10),
                )
                if (original_size is not None and measure(candidate) is not None
                        and measure(candidate) - original_size <= maximum_added
                        and measure(candidate) <= allowance):
                    index = candidate
                    for lesson in lessons:
                        full = {key: lesson[key] for key in (
                            "ref", "trigger", "correction", "category", "tags",
                        )}
                        compact = {"ref": lesson["ref"], "trigger": lesson["trigger"],
                                   "detail": "read_exact_lesson_for_correction"}
                        for row in (full, compact):
                            proposed = deepcopy(index)
                            proposed["system_memory"]["shown"].append(row)
                            size = measure(proposed)
                            if (size is not None and size <= allowance
                                    and size - original_size <= maximum_added):
                                index = proposed
                                index["system_memory"]["other_lesson_count"] = (
                                    len(lessons) - len(index["system_memory"]["shown"])
                                )
                                break
                elif "record_counts" in index:
                    proposed = {key: value for key, value in candidate.items()
                                if key != "record_counts"}
                    size = measure(proposed)
                    if (size is not None and size <= allowance
                            and original_size is not None
                            and size - original_size <= maximum_added):
                        index = proposed
        # Exact checked windows stay saved after older text leaves a request.
        # Offer a model-authored continuation summary near the OpenRouter input
        # bound, or when retained checked text is no longer in this packet.
        if (config["body"].get("provider") == "openrouter"
                and control is not None and allowance is not None
                and "compact_conversation" in call["body"].get("permitted_tools", [])
                and ("compact_conversation" in call["body"].get("exposed_tools", [])
                     or "request_capability" in call["body"].get("exposed_tools", []))):
            selected_copies = {canonical(ref(item)) for item in sources}
            checked_windows = {
                canonical(pointer): window
                for pointer in control["body"].get("read_window_refs", [])
                if (window := self.store.get(**pointer)) is not None
                and canonical(window["body"].get("copy_ref")) in selected_copies
            }
            if len(checked_windows) >= 2:
                size = measure(index)
                # The caller already subtracted fixed instructions, schemas
                # and selected source bytes from this context allowance.
                near_limit = (size is not None
                              and allowance - size <= max(512, allowance // 10))
                if (size is not None and type(complete_input_target_tokens) is int
                        and type(fixed_input_estimate_tokens) is int):
                    # Source-rich previews can pass the whole target as the
                    # context allowance. Include selected source bytes in the
                    # decision instead of mistaking that allowance for spare
                    # complete-request capacity.
                    near_limit = near_limit or (
                        complete_input_target_tokens
                        - fixed_input_estimate_tokens - size
                        <= max(512, complete_input_target_tokens // 10)
                    )
                selected_passages = {
                    canonical(pointer)
                    for selection in (selected_source_inputs or ())
                    for pointer in selection["passage_refs"]
                }
                older_text_outside_input = (
                    selected_source_inputs is not None and any(
                        canonical(pointer) not in selected_passages
                        for window in checked_windows.values()
                        for pointer in window["body"].get("passage_refs", [])
                    )
                )
                if near_limit or older_text_outside_input:
                    cue = {
                        "status": "optional_model_authored_reading_summary",
                        "saved_checked_window_count": len(checked_windows),
                        "trigger": ("near_complete_input_limit" if near_limit
                                    else "older_source_text_outside_current_input"),
                        "summary_tool": "compact_conversation",
                        "summary_setup": (
                            None if "compact_conversation" in call["body"].get(
                                "exposed_tools", []) else
                            {"tool": "request_capability", "tool_id": "compact_conversation"}
                        ),
                        "guidance": (
                            "If a synthesis of checked windows will help later work, "
                            "summarize only passages you actually inspected with exact "
                            "source IDs, versions, ranges, qualifications and unresolved "
                            "questions. Read an older window before summarizing it if its "
                            "text is absent here. The summary is not source evidence; "
                            "original windows remain available for back-reading."
                        ),
                    }
                    compact_cue = {
                        "tool": "compact_conversation",
                        "setup": ("request_capability" if cue["summary_setup"] else "attached"),
                        "trigger": cue["trigger"],
                        "guidance": (
                            "Summarize checked source IDs, versions, ranges, limits and "
                            "open questions. Backread absent windows. Summary is not evidence."
                        ),
                    }
                    for chosen_cue in (cue, compact_cue):
                        proposed = {**index, "rolling_context": chosen_cue}
                        for redundant in ((), ("record_counts",),
                                          ("record_counts", "selected_model_id", "details")):
                            candidate = {key: value for key, value in proposed.items()
                                         if key not in redundant}
                            candidate_size = measure(candidate)
                            if candidate_size is not None and candidate_size <= allowance:
                                index = candidate
                                break
                        if "rolling_context" in index:
                            break
        if allowance is not None and requests:
            request_by_id = {item["id"]: item["body"] for item in requests}
            work = index.get("peer_work_status", {})
            request_groups = (
                ("request_dispositions", index.get("request_dispositions", []), "ref"),
                ("peer_work_status", work.get("requests", []), "request_ref"),
            )
            for key, cards, pointer_key in request_groups:
                if not cards:
                    continue
                directed = []
                for card in cards:
                    request = request_by_id.get(card[pointer_key]["id"])
                    if request is None:
                        directed.append(card)
                        continue
                    sender, recipient = request["requester_id"], request["recipient_id"]
                    directed.append({**card,
                                     "direction": "outgoing" if sender == actor_id else "incoming",
                                     "sender_id": sender, "recipient_id": recipient})
                value = {**work, "requests": directed} if key == "peer_work_status" else directed
                proposed = {**index, key: value}
                size = measure(proposed)
                if size is not None and size <= allowance:
                    index = proposed
            incoming = index.get("incoming_request")
            if incoming and current_incoming is not None:
                card = {**incoming, "direction": "incoming", "recipient_id": actor_id}
                proposed = {**index, "incoming_request": card}
                size = measure(proposed)
                if size is not None and size <= allowance:
                    index = proposed
            if index.get("peer_answer_previews") or index.get("peer_answer_review_cues"):
                proposed = {**index, "peer_review_guidance": (
                    "Check what the actual reply answers against your question and the source. "
                    "In your review, name the supported point and any missing or overstated claim. "
                    "Use partly_answered when a requested point remains unresolved."
                )}
                size = measure(proposed)
                if size is not None and size <= allowance:
                    index = proposed
        permitted_manifest = call["body"].get("permitted_tools", {})
        decline_tool = (permitted_manifest.get("decline_peer_request", {})
                        if isinstance(permitted_manifest, dict) else {})
        if (decline_tool.get("version") == "2" and current_incoming is not None
                and "incoming_request" in index):
            earlier = [
                item for item in requests if can_cover_peer_request(item, current_incoming)
            ][:2]
            if earlier:
                earlier_requests = [{
                    "ref": ref(item), "status": item["body"]["status"],
                    "question_excerpt": item["body"]["question"][:500],
                    "question_truncated": len(item["body"]["question"]) > 500,
                } for item in earlier]
                incoming = {
                    **index["incoming_request"], "earlier_requests": earlier_requests,
                    "repeat_guidance": (
                        "If an earlier request covers the same work, use decline_peer_request "
                        "with its ref. Answer normally when the request warrants a fresh check."
                    ),
                }
                proposed = {**index, "incoming_request": incoming}
                size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
                    included.extend(earlier)
        for repeat in requests:
            linked = self._linked_peer_request(
                repeat, actor_id=actor_id, task_id=task["id"], mission_id=mission_id,
                inclusion_id=inclusion_id,
            )
            if linked is not None:
                card, records = linked
                proposed = {**index, "linked_peer_request": card}
                size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
                    included.extend(records)
                break
        if control is not None:
            scope = index.get("run_scope", {})
            goal_visible = not scope.get("question_truncated") and (
                scope.get("question") or scope.get("question_in_task_objective")
            )
            draft_ref = control["body"].get("provisional_direct_report_ref")
            draft = self.store.get(**draft_ref) if isinstance(draft_ref, dict) else None
            draft_saved = (draft is not None and draft["kind"] == "report"
                           and draft["body"].get("mission_id") == mission_id
                           and draft["body"].get("run_id") == control["body"]["run_id"])
            checkpoint = None
            if goal_visible and revised_reviews:
                revision = next(iter(revised_reviews.values()))
                checkpoint = {
                    "status": "revised_reply_awaiting_review", **revision,
                    **({"draft_saved": True} if draft_saved else {}),
                    "next_action": (
                        "Review the revised reply against the run goal. Use it to revise the saved draft "
                        "or explain any source-backed disagreement before finalizing."
                        if draft_saved else
                        "Review the revised reply against the run goal. Carry forward supported points "
                        "and explain any material disagreement."
                    ),
                }
            elif goal_visible and draft_saved and not incoming_open:
                own_requests = [request["body"] for request in requests
                                if request["body"].get("requester_id") == actor_id]
                if own_requests and all(request.get("status") == "answered"
                                        and request.get("accepted_answer_ref")
                                        for request in own_requests):
                    checkpoint = {
                        "status": "peer_reviews_resolved", "draft_saved": True,
                        "next_action": (
                            "Check the saved draft against the run goal and the reviewed replies. "
                            "Finalize when the evidence and required work support it."
                        ),
                    }
            if checkpoint:
                proposed = {**index, "task": {**index["task"], "peer_review_checkpoint": checkpoint}}
                size = measure(proposed)
                if allowance is None or size is not None and size <= allowance:
                    index = proposed
                    actor = self.store.get("agent_instance", actor_id, 1)
                    focus = {
                        "evidence_preparation_synthesis": (
                            "Use material peer feedback to finish the requested deliverable."
                        ),
                        "independent_methods_reviewer_critic": (
                            "Focus on changes that could affect the conclusion. Revisit a saved review "
                            "when a revision or new evidence could change it."
                        ),
                    }.get(actor["body"].get("role_id") if actor else None)
                    if focus:
                        checkpoint["role_focus"] = focus
                        size = measure(index)
                        if allowance is not None and size is not None and size > allowance:
                            checkpoint.pop("role_focus")
        try:
            _messages([*past, {"role": "user", "content": encode_index(index)}])
        except ModelPreflightError as exc:
            raise ContextError("Retained report history has an invalid tool exchange") from exc
        final_size = measure(index)
        if allowance is not None and final_size is not None and final_size > allowance:
            raise ContextOverflow("Omission index itself exceeds the caller's input allowance")
        visible_note_refs = [
            ref(item) for item in included
            if item["kind"] == "working_note" and isinstance(item["body"].get("text"), str)
        ]
        visible_note_refs.extend(
            pointer
            for message in past if message.get("role") == "tool"
            for pointer in self._visible_note_refs(message)
        )
        return ContextPack(
            call_ref,
            ref(config),
            ref(current_task),
            _unique(sources),
            [*past, {"role": "user", "content": encode_index(index)}],
            _unique(included),
            tuple(omissions[position] for position in sorted(remaining_positions))
            + tuple(routine_omissions)
            + tuple(history_omissions)
            + tuple(tool_page_omissions)
            + tuple(scope_omissions),
            cursor,
            event_through,
            final_size,
            tuple(tool_compactions),
            run_ref,
            parent_run_ref,
            followup_target_ref,
            tuple({(item["kind"], item["id"], item["version"]): item
                   for item in visible_note_refs}.values()),
            tuple({(item["kind"], item["id"], item["version"]): item
                   for item in conversation_dependencies}.values()),
            selected_source_inputs,
            ref(control) if control is not None else None,
        )

    def _peer_message_text_access(self, message: dict) -> dict:
        """Check explicit peer attachments before reusing a saved payload as input.

        Peer-authored JSON is data, not a grant to read a referenced source.
        Inspect both the message's evidence links and exact source-copy references
        nested in its payload, since a sender may place attachment refs there.
        """
        body = message["body"]
        dependencies: dict[tuple[str, str, int], dict] = {}
        complete = True

        def inspect(value: object, *, declared_attachment: bool = False) -> None:
            nonlocal complete
            if isinstance(value, list):
                for item in value:
                    inspect(item, declared_attachment=declared_attachment)
            elif isinstance(value, dict):
                kind = value.get("kind")
                looks_like_ref = (isinstance(kind, str) and kind in {
                    "source_copy", "source_passage", "report", "working_note",
                    "retrieval_hit",
                } or declared_attachment and set(value) == {"kind", "id", "version"})
                if not looks_like_ref:
                    if declared_attachment:
                        complete = False
                        return
                    for key, item in value.items():
                        if key in {"attachment_refs", "evidence_refs"}:
                            if not isinstance(item, list):
                                complete = False
                            else:
                                inspect(item, declared_attachment=True)
                        else:
                            inspect(item)
                    return
                if (set(value) != {"kind", "id", "version"}
                        or not isinstance(kind, str)
                        or kind not in {
                            "source_copy", "source_passage", "report", "working_note",
                            "retrieval_hit",
                        }
                        or not isinstance(value.get("id"), str)
                        or type(value.get("version")) is not int
                        or value["version"] < 1):
                    complete = False
                    return
                record = self.store.get(**value)
                if record is None or ref(record) != value or record["body"].get(
                    "mission_id"
                ) not in {None, body.get("mission_id")}:
                    complete = False
                    return
                if kind == "retrieval_hit" and record["body"].get(
                    "mission_id"
                ) != body.get("mission_id"):
                    complete = False
                    return
                if kind in {"source_copy", "source_passage"}:
                    pointer = (record["body"].get("copy_ref")
                               if kind == "source_passage" else value)
                    if (not isinstance(pointer, dict)
                            or set(pointer) != {"kind", "id", "version"}
                            or pointer.get("kind") != "source_copy"
                            or not isinstance(pointer.get("id"), str)
                            or type(pointer.get("version")) is not int
                            or pointer["version"] < 1):
                        complete = False
                        return
                    dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
                elif kind in {"report", "working_note"}:
                    access = (report_text_access(self.store, record)
                              if kind == "report" else self.working_note_text_access(record))
                    if access["status"] != "available" or not access[
                        "dependency_lineage_complete"
                    ]:
                        complete = False
                    for pointer in access["source_dependency_refs"]:
                        dependencies[(pointer["kind"], pointer["id"], pointer["version"])] = pointer
                # A same-mission retrieval hit is only a navigation pointer.
                # This route never reads its snippet or grants a source copy.
            elif declared_attachment:
                complete = False

        evidence_refs = body.get("evidence_refs", [])
        if not isinstance(evidence_refs, list):
            complete = False
        else:
            inspect(evidence_refs, declared_attachment=True)
        inspect(body.get("payload"))
        unavailable = []
        for pointer in dependencies.values():
            copy = self.store.get(**pointer)
            if copy is None or ref(copy) != pointer or copy["body"].get(
                "mission_id"
            ) not in {None, body.get("mission_id")}:
                unavailable.append(pointer)
                continue
            status = self._source_status(copy)
            if (status["selected_model_input_status"] != "permitted"
                    or status["current_model_input_status"] != "permitted"
                    or status["model_input_status"] != "permitted"):
                unavailable.append(pointer)
        return {
            "status": "available" if complete and not unavailable
            else "data_unavailable_due_source_use",
            "source_dependency_refs": list(dependencies.values()),
            "unavailable_source_refs": unavailable,
            "dependency_lineage_complete": complete,
        }

    # Omitted context: list or read saved details in bounded pages, checking the
    # original peer and task before returning any supported record text.
    def read_omitted_page(
        self,
        *,
        mission_id: str,
        actor_id: str,
        task_id: str,
        inclusion_ref: dict,
        cursor: int,
        limit: int,
    ) -> dict:
        """Page exact omissions for the named peer without exposing source bytes.

        The host supplies mission, actor and task from the claimed work. The
        model can choose only the saved inclusion and page cursor.
        """
        if type(cursor) is not int or cursor < 0:
            raise ContextError("Context page cursor must be a nonnegative integer")
        if type(limit) is not int or limit <= 0:
            raise ContextError("Context page limit must be a positive integer")
        if (
            type(inclusion_ref) is not dict
            or set(inclusion_ref) != {"kind", "id", "version"}
            or inclusion_ref["kind"] != "context_inclusion"
        ):
            raise ContextError("An exact context inclusion reference is required")
        inclusion = self.store.get(**inclusion_ref)
        if inclusion is None or inclusion["body"].get("mission_id") != mission_id:
            raise ContextError(CONTEXT_PAGE_INCLUSION_HINT)
        saved = inclusion["body"]
        call = self.store.get(**saved["call_ref"])
        config = self.store.get(**saved["configuration_ref"])
        task = self.store.get(**saved["task_ref"])
        if (
            call is None
            or config is None
            or task is None
            or call["body"].get("mission_id") != mission_id
            or call["body"].get("instance_id") != actor_id
            or call["body"].get("task_id") != task_id
            or task["id"] != task_id
            or task["body"].get("mission_id") != mission_id
            or call["body"].get("configuration_id") != config["id"]
            or call["body"].get("configuration_sha256")
            != config["body"].get("configuration_sha256")
        ):
            raise ContextError(CONTEXT_PAGE_INCLUSION_HINT)
        omissions = saved.get("omitted")
        if not isinstance(omissions, list) or cursor > len(omissions):
            raise ContextError("Saved omission page is unavailable")
        effective_limit = min(limit, MAX_CONTEXT_PAGE_ITEMS)
        stop = min(cursor + effective_limit, len(omissions))
        items = []

        def page(items: list[dict]) -> dict:
            end = cursor + len(items)
            return {
                "schema": "ora.context_omission_page.v2",
                "inclusion_ref": inclusion_ref,
                "cursor": cursor,
                "requested_limit": limit,
                "effective_limit": effective_limit,
                "returned_count": len(items),
                "next_cursor": end if end < len(omissions) else None,
                "total": len(omissions),
                "items": items,
            }

        def preview(value: object) -> dict | None:
            if not isinstance(value, str):
                return None
            return {"text": value[:300], "total_chars": len(value), "truncated": len(value) > 300}

        def authorized_followup(pointer: dict, omission_type: str) -> bool:
            run_ref = saved.get("run_ref")
            run = self.store.get(**run_ref) if isinstance(run_ref, dict) else None
            if run is None or run["body"].get("mission_id") != mission_id:
                return False
            if omission_type == "run_scope_detail":
                return pointer == run_ref
            parent_ref = saved.get("parent_run_ref")
            parent = self.store.get(**parent_ref) if isinstance(parent_ref, dict) else None
            if parent is None or run["body"].get("parent_run_id") != parent["id"]:
                return False
            if omission_type == "parent_scope_detail":
                return pointer == parent_ref
            if omission_type != "followup_target_detail":
                return False
            snapshot = self.store.get(
                "research_snapshot", run["body"].get("parent_snapshot_id"), 1
            )
            return bool(
                pointer == saved.get("followup_target_ref") == run["body"].get("target_ref")
                and snapshot
                and snapshot["body"].get("mission_id") == parent["body"].get("mission_id")
                and pointer in snapshot["body"].get("inspection", {}).get("acceptedOutputReferences", [])
                and record["body"].get("mission_id") == parent["body"].get("mission_id")
            )

        for omission in omissions[cursor:stop]:
            pointer = omission.get("fetch")
            record = self.store.get(**pointer) if isinstance(pointer, dict) else None
            if record is None or ref(record) != pointer:
                raise ContextError("An exact omitted record is unavailable")
            body = record["body"]
            kind = record["kind"]
            partial_probe = None
            shared_entry = None
            if omission.get("type") == "shared_material":
                shared_entry = shared_material_entry(
                    self.store, mission_id=mission_id, actor_id=actor_id,
                    task_id=task_id, pointer=pointer,
                )
                if shared_entry is None and kind == "report":
                    shared_entry = self._included_peer_answer_report(
                        inclusion, pointer, mission_id=mission_id,
                        actor_id=actor_id, task_id=task_id,
                    )
                # The exact inclusion already fixed this pointer. If current
                # authority later disappears, keep the page cursor usable and
                # show only a generic unavailable marker for this saved slot.
                permitted = kind in {"retrieval_hit", "report"}
            elif kind == "mission_user_input" and omission.get("type") == "user_input":
                permitted = scoped_user_input(
                    self.store, record, mission_id=mission_id,
                    actor_id=actor_id, task_id=task_id,
                    run_id=(saved.get("run_ref") or {}).get("id"),
                )
            elif kind in {"mail_message", "mail_request"}:
                permitted = (
                    actor_id
                    in {
                        body.get("sender_ref", {}).get("id"),
                        body.get("recipient_ref", {}).get("id"),
                    }
                    if kind == "mail_message"
                    else actor_id in {body.get("requester_id"), body.get("recipient_id")}
                )
            elif kind == "mail_answer":
                request = self.store.get("mail_request", body.get("request_id"))
                permitted = bool(
                    request
                    and actor_id
                    in {request["body"].get("requester_id"), request["body"].get("recipient_id")}
                )
            elif kind == "working_note":
                permitted = body.get("actor_id") == actor_id and body.get("task_id") == task_id
            elif kind == "context_summary":
                permitted = body.get("actor_id") == actor_id and body.get("task_id") == task_id
            elif kind == "mission_host_diagnostic" and omission.get("type") == "latency_review":
                permitted = (
                    body.get("category") == "latency_review_due"
                    and body.get("actor_id") == actor_id
                    and body.get("task_id") == task_id
                )
            elif kind == "model_response_receipt" and omission.get("type") == "completed_tool_turn":
                call_pointer = body.get("call_ref")
                saved_call = (
                    self.store.get(**call_pointer) if isinstance(call_pointer, dict) else None
                )
                result = self.store.get("context_tool_result", f"tool-result:{record['id']}")
                permitted = bool(
                    body.get("task_id") == task_id
                    and saved_call
                    and saved_call["body"].get("instance_id") == actor_id
                    and result
                    and result["body"].get("response_ref") == pointer
                )
            elif kind == "model_response_receipt" and omission.get("type") == "partial_visible_output":
                try:
                    partial_probe = read_partial_output_window(
                        self.store, pointer,
                        mission_id=mission_id, task_id=task_id, actor_id=actor_id,
                        current_call_source_refs=saved.get("source_refs", []), limit=1,
                    )
                    permitted = True
                except OutputRecoveryError:
                    permitted = False
            elif kind in {"mission_run", "report"} and omission.get("type") in {
                "run_scope_detail", "parent_scope_detail", "followup_target_detail"
            }:
                permitted = authorized_followup(pointer, omission["type"])
            elif kind == "report" and omission.get("type") == "contribution":
                producer_ref = body.get("producer_attempt_ref")
                producer = self.store.get(**producer_ref) if isinstance(producer_ref, dict) else None
                permitted = bool(
                    body.get("run_id") == (saved.get("run_ref") or {}).get("id")
                    and producer is not None
                    and producer["body"].get("task_id") == task_id
                    and producer["body"].get("agentId") != actor_id
                )
            elif kind in {"board_dissent", "board_outcome"}:
                permitted = body.get("proposal_ref", {}).get("id") == task_id
            elif kind == "peer_update_uptake":
                update_ref = body.get("update_ref")
                update = self.store.get(**update_ref) if isinstance(update_ref, dict) else None
                subject = (
                    (update["body"].get("task_ref") or update["body"].get("proposal_ref") or {})
                    if update
                    else {}
                )
                permitted = bool(
                    update
                    and (
                        subject.get("id") == task_id
                        or update["kind"] == "board_proposal"
                        and update["id"] == task_id
                    )
                )
            else:
                permitted = kind in {
                    "source_copy",
                    "source_passage",
                    "retrieval_hit",
                    "publication",
                    "study_family",
                    "source_encounter",
                }
            foreign_followup = kind in {"mission_run", "report"} and omission.get("type") in {
                "parent_scope_detail", "followup_target_detail"
            }
            if not permitted or not foreign_followup and body.get("mission_id") not in {None, mission_id}:
                raise ContextError("Omitted record is outside this peer's scope")
            summary: dict = {"kind": kind}
            if omission.get("type") == "shared_material":
                if shared_entry is None:
                    summary["status"] = "shared_material_unavailable"
                else:
                    shared_view = _shared_material_reader_view(shared_entry, inclusion["id"])
                    summary.update({key: value for key, value in shared_view.items()
                                    if key != "ref"})
                    if isinstance(summary.get("title"), str):
                        summary["title"] = preview(summary["title"])
            elif kind == "mail_request":
                summary.update(
                    status=body.get("status"),
                    question=preview(body.get("question")),
                    answer_count=len(body.get("answer_refs", [])),
                    recent_answer_refs=body.get("answer_refs", [])[-2:],
                )
                if "covered_by_request_ref" in body:
                    summary["covered_by_request_ref"] = body["covered_by_request_ref"]
            elif kind == "mission_user_input":
                summary.update({"origin": body["origin"], "input_kind": body["kind"],
                                "text": preview(body["text"]),
                                "read_request": {"tool": "read_context_record",
                                                 "inclusion_id": inclusion["id"],
                                                 **pointer, "offset": 0,
                                                 "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS}})
            elif kind == "mail_message":
                access = self._peer_message_text_access(record)
                summary.update(
                    request_id=body.get("request_id"),
                    sender_ref=body.get("sender_ref"),
                    delivered=bool(body.get("delivered_at")),
                    authority="peer_authored_message_attachment_refs_not_source_text",
                    payload_status=access["status"],
                    attachment_count=len(body.get("evidence_refs", [])),
                    **({} if access["status"] == "available" else {
                        "next_action": "Resolve current source use, then read this exact message."}),
                )
            elif kind == "mail_answer":
                summary.update(artifact_ref=body.get("artifact_ref"), partial=body.get("partial"))
            elif kind == "mission_host_diagnostic" and omission.get("type") == "latency_review":
                summary.update(
                    category=body["category"], message=preview(body.get("message")),
                    recorded_at=body.get("recorded_at"),
                    expectation_ref=body.get("expectation_ref"),
                )
            elif kind == "board_dissent":
                summary.update(
                    proposal_ref=body.get("proposal_ref"), critique=preview(body.get("critique"))
                )
            elif kind == "board_outcome":
                summary.update(
                    proposal_ref=body.get("proposal_ref"),
                    result_count=len(body.get("result_refs", [])),
                    recent_result_refs=body.get("result_refs", [])[-2:],
                    completes_task=body.get("completes_task"),
                )
            elif kind == "peer_update_uptake":
                summary.update(
                    update_ref=body.get("update_ref"),
                    disposition=body.get("disposition"),
                    statement=preview(body.get("statement")),
                )
            elif kind == "working_note":
                projected = self.working_note_projection(record)["body"]
                summary.update(category=projected.get("category"))
                if "text" in projected:
                    summary["text"] = preview(projected["text"])
                else:
                    summary.update({key: projected[key] for key in (
                        "status", "source_dependency_refs", "unavailable_source_refs",
                        "dependency_lineage_complete", "next_action",
                    )})
            elif kind == "context_summary":
                try:
                    access = self.conversation_summary_access(
                        record, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
                    )
                except ContextError:
                    access = {"status": "source_lineage_unavailable",
                              "source_dependency_refs": [], "unavailable_source_refs": []}
                summary.update(status=access["status"],
                               source_dependency_refs=access["source_dependency_refs"][:4],
                               unavailable_source_refs=access["unavailable_source_refs"][:4])
            elif kind == "model_response_receipt":
                if omission.get("type") == "partial_visible_output":
                    summary.update(
                        status=partial_probe["status"],
                        response_ref=pointer,
                        authority="saved_incomplete_visible_output_not_an_accepted_result",
                    )
                    if partial_probe["status"] == "available":
                        summary["total_characters"] = partial_probe["total_characters"]
                        summary["content_sha256"] = partial_probe["content_sha256"]
                else:
                    observation = self._archived_tool_observation(pointer)
                    summary.update(status="completed", **{
                        key: value for key, value in observation.items()
                        if key in {"tool_call_id", "tool_name", "result_ref", "effect_ref"}
                    })
                    public = self.archived_public_assistant_text_access(
                        pointer, mission_id=mission_id,
                        actor_id=actor_id, task_id=task_id,
                    )
                    if public["status"] != "empty":
                        summary["public_assistant_text"] = {
                            "status": public["status"],
                            **({"total_chars": public["total_chars"],
                                "reader_tool": "read_context_record"}
                               if public["status"] == "available" else {}),
                        }
                    if search := observation.get("search"):
                        summary["search"] = {
                            key: search[key]
                            for key in (
                                "route", "query_preview", "query_sha256", "outcome",
                                "hit_count", "status", "source_dependency_refs",
                                "unavailable_source_refs",
                            )
                            if key in search
                        }
                    if inspection := observation.get("inspection"):
                        summary["inspection"] = inspection
            elif kind == "mission_run":
                summary.update(question=preview(body.get("question")),
                               scope_chars=len(body.get("scope", "")))
            elif kind == "report":
                access = (
                    self._followup_target_text_access(inclusion, record)
                    if omission.get("type") == "followup_target_detail"
                    else self._same_mission_report_text_access(inclusion, record)
                )
                summary.update(
                    target_text_status=access["status"],
                    source_dependency_refs=access["source_dependency_refs"][:4],
                    additional_source_dependencies=max(
                        0, len(access["source_dependency_refs"]) - 4
                    ),
                )
                if access["status"] == "available":
                    summary["title"] = preview(body.get("title"))
                summary["body_chars"] = len(body.get("body", ""))
            else:
                summary["status"] = "exact_reference_only_use_authorized_source_reader"
            item = {"type": omission["type"], "ref": pointer, "summary": summary}
            if kind == "mail_message" and summary["payload_status"] == "available":
                item["read_request"] = {
                    "tool": "read_context_record", "inclusion_id": inclusion["id"],
                    **pointer, "offset": 0, "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                }
            items.append(item)
            tentative = page(items)
            if len(canonical(tentative)) > MAX_CONTEXT_PAGE_CHARS:
                items.pop()
                if not items:
                    # Exact ref remains fetchable; a single oversized summary
                    # cannot consume the model's whole current tool turn.
                    item["summary"] = {"kind": kind, "status": "summary_deferred_by_page_budget"}
                    items.append(item)
                    tentative["items"] = items
                    if len(canonical(tentative)) > MAX_CONTEXT_PAGE_CHARS:
                        raise ContextOverflow(
                            "One exact page reference exceeds the reply allowance"
                        )
                break
        return page(items)

    def read_omitted_record(
        self,
        *,
        mission_id: str,
        actor_id: str,
        task_id: str,
        inclusion_ref: dict,
        pointer: dict,
        offset: int,
        limit: int,
    ) -> dict:
        """Read a bounded safe projection of one exact omitted non-source record."""
        if (type(pointer) is not dict or set(pointer) != {"kind", "id", "version"}
                or type(pointer["kind"]) is not str
                or type(pointer["id"]) is not str or not pointer["id"]
                or type(pointer["version"]) is not int or pointer["version"] < 1):
            raise ContextError("An exact omitted record reference is required")
        if type(offset) is not int or offset < 0:
            raise ContextError("Context record offset must be a nonnegative integer")
        if type(limit) is not int or limit <= 0:
            raise ContextError("Context record limit must be a positive integer")
        inclusion = self.store.get(**inclusion_ref)
        if inclusion is None or inclusion["kind"] != "context_inclusion":
            raise ContextError(
                "Context inclusion is unavailable. Copy inclusion_id from read_request "
                "or older_records in the context index; put the target record ID in id."
            )
        omitted = inclusion["body"].get("omitted", [])
        position = next((n for n, item in enumerate(omitted) if item.get("fetch") == pointer), None)
        linked_report = False
        if position is None and pointer["kind"] == "report":
            for number, item in enumerate(omitted):
                anchor_ref = item.get("fetch")
                anchor = self.store.get(**anchor_ref) if isinstance(anchor_ref, dict) else None
                if anchor is None:
                    continue
                anchor_body = anchor["body"]
                if (
                    anchor["kind"] == "board_outcome"
                    and pointer in anchor_body.get("result_refs", [])
                ) or (
                    anchor["kind"] == "mail_answer" and pointer == anchor_body.get("artifact_ref")
                ):
                    position, linked_report = number, True
                    break
        included_peer_answer = False
        if position is None and pointer["kind"] == "report":
            # A reply shown in this exact request is included, not omitted.
            # Validate the model-input owner before following its answer ref.
            if not isinstance(omitted, list):
                raise ContextError("Saved omission page is unavailable")
            self.read_omitted_page(
                mission_id=mission_id, actor_id=actor_id, task_id=task_id,
                inclusion_ref=inclusion_ref, cursor=len(omitted), limit=1,
            )
            if not isinstance(inclusion["body"].get("included_refs", []), list):
                raise ContextError("Saved included records are unavailable")
            included_peer_answer = self._included_peer_answer_report(
                inclusion, pointer, mission_id=mission_id,
                actor_id=actor_id, task_id=task_id,
            ) is not None
            linked_report = included_peer_answer
        if position is None and not included_peer_answer:
            raise ContextError("Record was not omitted from this exact model input")
        if position is not None:
            self.read_omitted_page(
                mission_id=mission_id,
                actor_id=actor_id,
                task_id=task_id,
                inclusion_ref=inclusion_ref,
                cursor=position,
                limit=1,
            )
        omission_type = omitted[position].get("type") if position is not None else "included_peer_answer"
        record = self.store.get(**pointer)
        if record is None or (
            linked_report
            and (record["kind"] != "report" or record["body"].get("mission_id") != mission_id)
        ):
            raise ContextError("Linked report is unavailable in this mission")
        body = record["body"]
        kind = record["kind"]
        linked_answer_report = False
        if omission_type == "shared_material" and shared_material_entry(
            self.store, mission_id=mission_id, actor_id=actor_id,
            task_id=task_id, pointer=pointer,
        ) is None:
            linked_answer_report = bool(
                kind == "report" and self._included_peer_answer_report(
                    inclusion, pointer, mission_id=mission_id,
                    actor_id=actor_id, task_id=task_id,
                )
            )
            if not linked_answer_report:
                raise ContextError("Shared material is no longer available to this task")
        if kind == "model_response_receipt" and omission_type == "partial_visible_output":
            try:
                result = read_partial_output_window(
                    self.store, pointer,
                    mission_id=mission_id, task_id=task_id, actor_id=actor_id,
                    current_call_source_refs=inclusion["body"].get("source_refs", []),
                    offset=offset, limit=min(limit, MAX_CONTEXT_RECORD_WINDOW_CHARS),
                )
            except OutputRecoveryError as exc:
                raise ContextError("Saved partial output cannot be read for this peer") from exc
            return {
                "schema": "ora.partial_visible_output_window.v1",
                "requested_limit": limit,
                "effective_limit": min(limit, MAX_CONTEXT_RECORD_WINDOW_CHARS),
                **result,
            }
        fields = {
            "mission_user_input": ("origin", "kind", "text", "created_at", "task_ref", "request_id"),
            "board_dissent": ("proposal_ref", "critique", "evidence_refs"),
            "board_outcome": ("proposal_ref", "result_refs", "completes_task"),
            "peer_update_uptake": ("update_ref", "disposition", "statement", "evidence_refs"),
            "mail_request": (
                "question",
                "status",
                "answer_refs",
                "accepted_answer_ref",
                "covered_by_request_ref",
                "expected_artifact",
                "cause_ref",
                "message_ref",
            ),
            "mail_answer": ("artifact_ref", "partial", "request_id"),
            "working_note": ("category", "text", "input_refs"),
            "context_summary": ("text", "input_refs", "source_refs"),
            "mission_host_diagnostic": (
                "category", "expectation_ref", "control_ref", "recorded_at",
                "review_after_seconds", "elapsed_since_expectation_seconds",
                "phase", "waiting_reason", "wait_kind", "capacity_wait_until",
                "last_progress_at", "message",
            ),
            "mission_run": ("question", "scope", "source_refs", "parent_run_id",
                            "parent_snapshot_id", "target_ref"),
            "report": ("title", "body", "citations", "limitations", "producer_attempt_ref"),
        }.get(kind)
        if kind == "report":
            access = (
                self._followup_target_text_access(inclusion, record)
                if omission_type == "followup_target_detail"
                else self._peer_answer_report_text_access(inclusion, record)
                if omission_type == "included_peer_answer" or linked_answer_report
                else self._shared_report_text_access(inclusion, record)
                if omission_type == "shared_material"
                else self._same_mission_report_text_access(inclusion, record)
            )
            projection = (
                {key: body[key] for key in fields if key in body}
                if access["status"] == "available"
                else {"status": access["status"], "report_ref": pointer,
                      "source_dependency_refs": access["source_dependency_refs"],
                      "unavailable_source_refs": access["unavailable_source_refs"],
                      "dependency_lineage_complete": access["dependency_lineage_complete"],
                      "next_action": "Inspect current source use and lineage; reissue this exact read after access is resolved."}
            )
        elif kind == "mail_message":
            access = self._peer_message_text_access(record)
            projection = (
                {"authority": "peer_authored_message_attachment_refs_not_source_text",
                 **{key: body[key] for key in (
                    "payload", "evidence_refs", "sender_ref", "recipient_ref",
                    "task_ref", "request_id", "correlation_id", "created_at", "delivered_at",
                ) if key in body}}
                if access["status"] == "available"
                else {
                    "status": access["status"], "message_ref": pointer,
                    "source_dependency_refs": access["source_dependency_refs"],
                    "unavailable_source_refs": access["unavailable_source_refs"],
                    "dependency_lineage_complete": access["dependency_lineage_complete"],
                    "next_action": "Resolve current source use and reissue this exact read.",
                }
            )
        elif kind == "retrieval_hit" and omission_type == "shared_material":
            # A page-listed hit is a lead. Source text still requires the
            # ordinary inspect_hit path and its current-use/intake checks.
            projection = shared_material_entry(
                self.store, mission_id=mission_id, actor_id=actor_id,
                task_id=task_id, pointer=pointer,
            )
            if projection is None:
                raise ContextError("Shared hit is no longer available to this task")
            projection = shared_material_view(projection)
        elif kind == "model_response_receipt" and not linked_report:
            projection = self._archived_tool_observation(pointer)
            public = self.archived_public_assistant_text_access(
                pointer, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
            )
            projection["public_assistant_text_status"] = public["status"]
            if public["status"] == "available":
                projection.update(
                    public_assistant_text=public["text"],
                    public_assistant_text_chars=public["total_chars"],
                    public_assistant_text_authority=(
                        "saved_public_model_content_not_verified_evidence"
                    ),
                    source_dependency_refs=public["source_dependency_refs"],
                )
            elif public["status"] == "withheld_due_source_use":
                projection.update(
                    source_dependency_refs=public["source_dependency_refs"],
                    unavailable_source_refs=public["unavailable_source_refs"],
                )
            if projection.get("search", {}).get("outcome") in {"success", "empty"}:
                hit_ids = self._saved_search_hit_ids(pointer, projection)
                projection["search"]["saved_hit_ids"] = hit_ids
                projection["search"]["saved_hit_count"] = len(hit_ids)
                projection["search"]["saved_hit_status"] = (
                    "verified_same_task_leads_not_checked_source_text"
                )
        elif kind == "context_summary":
            try:
                access = self.conversation_summary_access(
                    record, mission_id=mission_id, actor_id=actor_id, task_id=task_id,
                )
            except ContextError:
                access = {"status": "source_lineage_unavailable",
                          "source_dependency_refs": [], "unavailable_source_refs": []}
            projection = (
                {key: body[key] for key in fields if key in body}
                if access["status"] == "available"
                else {"status": access["status"], "summary_ref": pointer,
                      "source_dependency_refs": access["source_dependency_refs"],
                      "unavailable_source_refs": access["unavailable_source_refs"]}
            )
        elif fields is not None:
            if kind == "working_note":
                body = self.working_note_projection(record)["body"]
            projection = {key: body[key] for key in fields if key in body}
            if kind == "working_note" and "text" not in body:
                projection.update({key: body[key] for key in (
                    "status", "source_dependency_refs", "unavailable_source_refs",
                    "dependency_lineage_complete", "next_action",
                )})
        else:
            raise ContextError(
                "Raw source, peer payload or private record is unavailable through this tool"
            )
        encoded = canonical(projection)
        if offset > len(encoded):
            raise ContextError("Text cursor exceeds the exact record projection")
        effective_limit = min(limit, MAX_CONTEXT_RECORD_WINDOW_CHARS)
        end = min(offset + effective_limit, len(encoded))
        peer_answer_navigation = {}
        if kind == "mail_answer" and offset == 0:
            request = self.store.get("mail_request", body.get("request_id"))
            material = self._peer_answer_material(
                request, record, mission_id=mission_id,
                actor_id=actor_id, task_id=task_id,
            ) if request is not None else None
            if material is not None:
                question, report_ref, _, _ = material
                remaining = effective_limit - (end - offset)
                try:
                    report_window = self.read_omitted_record(
                        mission_id=mission_id, actor_id=actor_id, task_id=task_id,
                        inclusion_ref=inclusion_ref, pointer=report_ref,
                        offset=0, limit=max(1, remaining),
                    )
                except ContextError:
                    report_window = None
                if report_window is not None and report_window["report_text_status"] == "available":
                    peer_answer_navigation = {
                        "related_report_read_request": {
                            "tool": "read_context_record", "inclusion_id": inclusion["id"],
                            **report_ref, "offset": 0,
                            "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                        },
                        "peer_review": {
                            "action": "review_peer_answer",
                            "request_ref": ref(request), "answer_ref": pointer,
                            "authority": "model_authored_peer_data_not_verified_evidence",
                        },
                    }
                    review = peer_answer_navigation["peer_review"]
                    if len(question) <= MAX_INCOMING_QUESTION_WINDOW_CHARS:
                        review["question"] = question
                    else:
                        review["question_status"] = "not_in_input_question_exceeds_window"
                        review["question_chars"] = len(question)
                        review["read_full_question"] = {
                            "tool": "read_context_record", "inclusion_id": inclusion["id"],
                            **ref(request), "offset": 0,
                            "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                        }
                    if remaining > 0:
                        if report_window["next_offset"] is not None:
                            report_window["next_request"] = {
                                **report_window["next_request"],
                                "limit": MAX_CONTEXT_RECORD_WINDOW_CHARS,
                            }
                            peer_answer_navigation["related_report_read_request"] = (
                                report_window["next_request"]
                            )
                        else:
                            peer_answer_navigation.pop("related_report_read_request")
                        peer_answer_navigation["related_report_window"] = report_window
                        peer_answer_navigation["related_report_complete"] = (
                            report_window["next_offset"] is None
                        )
        return {
            "schema": "ora.context_record_window.v1",
            "ref": pointer,
            "projection_sha256": hashlib.sha256(encoded.encode()).hexdigest(),
            "offset": offset,
            "requested_limit": limit,
            "effective_limit": effective_limit,
            "returned_chars": end - offset,
            "next_offset": end if end < len(encoded) else None,
            **({"next_request": {"tool": "read_context_record",
                                 "inclusion_id": inclusion["id"], **pointer,
                                 "offset": end, "limit": limit}}
               if end < len(encoded) else {}),
            "total_chars": len(encoded),
            "text": encoded[offset:end],
            **peer_answer_navigation,
            **({
                "report_text_status": access["status"],
                "source_dependencies_omitted_from_input": access.get(
                    "source_dependencies_omitted_from_input", []
                ),
            } if kind == "report" else {}),
        }

    # Preparation receipt: compare the working view with the exact saved request
    # before recording inclusion. Provider execution needs separate evidence.
    def require_current_system_memory(self, intent_ref: dict) -> None:
        """Fence a prepared packet if a shown advisory lesson was superseded."""
        intent = self.store.get(**intent_ref)
        if intent is None or intent["kind"] != "model_request_intent":
            raise ContextError("Saved model request intent is unavailable")
        try:
            packet = json.loads(self.store.read_blob(intent["body"]["blob"]["sha256"]))
        except (KeyError, TypeError, ValueError, StateError) as exc:
            raise ContextError("Prepared memory context is malformed") from exc
        if not isinstance(packet, dict) or not isinstance(packet.get("messages"), list):
            raise ContextError("Prepared memory context is malformed")
        cards = []
        for message in packet["messages"]:
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            try:
                index = json.loads(message.get("content", ""))
            except (TypeError, ValueError):
                continue
            if isinstance(index, dict) and "system_memory" in index:
                if index.get("schema") != "ora.working_context.v4":
                    raise ContextError("Prepared memory context has no current working index")
                cards.append(index["system_memory"])
        if not cards:
            return
        memory = SystemMemory(self.system_memory_store)
        for card in cards:
            if (not isinstance(card, dict)
                    or card.get("authority") != "reviewed_prior_run_advisory_not_source_evidence"
                    or card.get("store_id") != memory.store_id
                    or not isinstance(card.get("shown"), list)):
                raise ContextError("Prepared reviewed-lesson index changed")
            for row in card["shown"]:
                if (not isinstance(row, dict) or not isinstance(row.get("ref"), dict)
                        or row["ref"].get("kind") != "system_memory_lesson"):
                    raise ContextError("Prepared reviewed-lesson reference is malformed")
                pointer = row["ref"]
                try:
                    current = memory.read(lesson_id=pointer["id"], version=pointer["version"])
                except (SystemMemoryError, KeyError, TypeError, ValueError) as exc:
                    raise ContextError("Prepared reviewed lesson is stale or unavailable") from exc
                if (current["ref"] != pointer
                        or row.get("trigger") != current["trigger"]
                        or "correction" in row
                        and row["correction"] != current["correction"]):
                    raise ContextError("Prepared reviewed lesson differs from current text")

    def save_inclusion(self, operation_id: str, pack: ContextPack, intent_ref: dict) -> dict:
        """Bind prepared context to actual saved request bytes, without claiming uptake."""
        intent = self.store.get(**intent_ref)
        if intent is None or intent["kind"] != "model_request_intent":
            raise ContextError("Saved model request intent is unavailable")
        body = intent["body"]
        if (
            body.get("call_ref") != pack.call_ref
            or body.get("configuration_ref") != pack.configuration_ref
            or tuple(body.get("source_refs", [])) != pack.source_refs
        ):
            raise ContextError("Prepared model call differs from context selection")
        self.require_current_source_use(pack.source_refs)
        actual = json.loads(self.store.read_blob(body["blob"]["sha256"]))
        if actual.get("messages", [])[-len(pack.messages) :] != pack.messages:
            raise ContextError("Prepared model messages differ from assembled context")
        self.require_current_system_memory(intent_ref)
        dependency_refs = self.context_source_dependency_refs(pack)
        if tuple(body.get("context_source_dependency_refs", [])) != dependency_refs:
            raise ContextError("Prepared source dependencies differ from assembled context")
        context_index = json.loads(pack.messages[-1]["content"])
        older_records = context_index.get("older_records")
        if older_records is None:
            omitted = context_index.get("omitted")
            actionable = sum(item.get("reason") != "context_page_bookkeeping_compacted"
                             for item in pack.omitted)
            exact_fetch = {"tool": "read_context_page",
                           "inclusion_id": f"context:{intent['id']}", "cursor": 0}
            if not (omitted is None and actionable == 0
                    or isinstance(omitted, dict)
                    and omitted.get("count") == actionable
                    and omitted.get("fetch") == exact_fetch):
                raise ContextError("Context page reference differs from saved intent")
        elif (not isinstance(older_records, dict)
              or older_records.get("inclusion_id") != f"context:{intent['id']}"):
            raise ContextError("Context page reference differs from saved intent")
        prefix = actual["messages"][: -len(pack.messages)]
        config = self.store.get(**pack.configuration_ref)
        instruction_role = (
            "system" if config is not None and config["body"].get("model_id") == QWEN_MODEL
            else "developer"
        )
        if (
            config is None
            or not prefix
            or prefix[0] != {"role": instruction_role,
                             "content": config["body"].get("instructions")}
        ):
            raise ContextError("Prepared model instructions differ from pinned configuration")
        if pack.source_refs:
            if len(prefix) != 2 or prefix[1].get("role") != "user":
                raise ContextError("Prepared source packets are missing")
            try:
                packets = json.loads(prefix[1]["content"])["source_packets"]
            except (TypeError, ValueError, KeyError) as exc:
                raise ContextError("Prepared source packets are malformed") from exc
            if not isinstance(packets, list) or [
                (item.get("id"), item.get("version")) for item in packets
            ] != [(item["id"], item["version"]) for item in pack.source_refs]:
                raise ContextError("Prepared source packets differ from exact copy selection")
            for item in packets:
                if "text" in item and hashlib.sha256(item["text"].encode()).hexdigest() != item.get(
                    "sha256"
                ):
                    raise ContextError("Prepared source text differs from its checksum")
            if pack.selected_source_inputs is not None:
                expected = list(pack.selected_source_inputs)
                decisions = body.get("source_decisions", [])
                if (
                    len(packets) != len(expected)
                    or not isinstance(decisions, list)
                    or [
                        {"copy_ref": item.get("copy_ref"),
                         "passage_refs": item.get("passage_refs")}
                        for item in decisions
                    ] != expected
                    or any(
                        packet.get("passage_refs") != item["passage_refs"]
                        for packet, item in zip(packets, expected, strict=True)
                    )
                ):
                    raise ContextError("Current passage coverage differs from prepared source packets")
            progress = context_index.get("source_progress")
            if progress:
                decisions = body.get("source_decisions", [])
                for item in progress:
                    selected = next(
                        (
                            decision.get("passage_refs", []) for decision in decisions
                            if decision.get("copy_ref") == item.get("copy_ref")
                        ),
                        None,
                    )
                    if (
                        not isinstance(selected, list)
                        or len(selected) != item.get("selected_passage_count")
                        or selected[:4] != [span.get("ref") for span in item.get("selected_spans", [])]
                    ):
                        raise ContextError("Source progress differs from prepared passage selection")
        elif len(prefix) != 1:
            raise ContextError("Prepared model input has unaccounted source material")
        if _sha(actual) != body.get("request_sha256"):
            raise ContextError("Prepared request hash differs from retained bytes")
        receipt = {
            "schema": "ora.context_inclusion.v1",
            "packer_version": PACKER_VERSION,
            "mission_id": body["mission_id"],
            "call_ref": pack.call_ref,
            "intent_ref": intent_ref,
            "configuration_ref": pack.configuration_ref,
            "task_ref": pack.task_ref,
            "source_refs": list(pack.source_refs),
            "run_ref": pack.run_ref,
            "parent_run_ref": pack.parent_run_ref,
            "followup_target_ref": pack.followup_target_ref,
            "included_refs": list(pack.included_refs),
            "omitted": list(pack.omitted),
            "inbox_cursor": pack.inbox_cursor,
            "event_through": pack.event_through,
            "message_sha256": _sha(pack.messages),
            "request_sha256": body["request_sha256"],
            "estimated_context_tokens": pack.estimated_tokens,
            "tool_result_compactions": list(pack.tool_result_compactions),
            "note_text_refs": list(pack.note_text_refs),
            "context_source_dependency_refs": list(dependency_refs),
            "returned_reasoning_policy": "saved_restricted_not_replayed",
            "status": "prepared_input_not_scientific_uptake",
        }

        def save(tx: Transaction) -> dict:
            saved_intent = tx.get(**intent_ref)
            if saved_intent != intent:
                raise ContextError("Model request changed before inclusion receipt")
            record = tx.put("context_inclusion", f"context:{intent['id']}", receipt)
            tx.link(record, saved_intent, "included_in")
            if pack.run_ref:
                tx.link(record, require_ref(tx, body["mission_id"], pack.run_ref), "about_run")
            actor_id = body.get("instance_id")
            actor = (
                tx.get("agent_instance", actor_id, 1)
                if isinstance(actor_id, str) else None
            )
            run_id = actor["body"].get("run_id") if actor else None
            for pointer in pack.included_refs:
                source = (
                    tx.get(**pointer)
                    if pointer.get("kind") == "source_copy"
                    and isinstance(run_id, str)
                    and inherited_public_source(
                        tx, mission_id=body["mission_id"], run_id=run_id,
                        copy_ref=pointer, actor_id=actor_id,
                        task_id=body.get("task_id"),
                    )
                    else require_ref(tx, body["mission_id"], pointer)
                )
                tx.link(record, source, "input")
            return ref(record)

        return self.store.transact(operation_id, receipt, save, mission_id=body["mission_id"])
