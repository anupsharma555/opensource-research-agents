"""Check that a peer's answer text reached this task's captured model inputs."""

from __future__ import annotations

import hashlib
import json

from ora.coordination.board import ref
from ora.mission.context import ContextError, _essential_report_visible, _peer_report_delivery
from ora.state import StateError
from ora.state.store import canonical

UNREAD_PEER_ANSWER = "Peer answer report was not fully delivered to this reviewer before review"


class PeerReviewDeliveryError(StateError):
    """A new scientific review lacks the complete answer it purports to assess."""

    def __init__(self) -> None:
        super().__init__(UNREAD_PEER_ANSWER)


def _captured_messages(service, scope: dict, response: dict) -> list[dict] | None:
    """Return only a captured same-peer input with intact intent and permissions."""
    try:
        response_ref = ref(response)
        response_body = response["body"]
        call_ref = response_body["call_ref"]
        call = service.store.get(**call_ref)
        intent = service.store.get(**response_body["intent_ref"])
        inclusion = service.store.get(
            "context_inclusion", f"context:{intent['id']}", 1,
        ) if intent else None
        marker = service.store.get("model_dispatch_attempt", f"model-dispatch:{intent['id']}") if intent else None
        if (response_body.get("status") not in {"complete", "tool_requested"}
                or response_body.get("http_status") not in (None, 200)
                or not isinstance(response_body.get("response_sha256"), str)
                or not response_body["response_sha256"]
                or call is None or ref(call) != call_ref
                or any(call["body"].get(key) != expected for key, expected in (
                    ("mission_id", scope["mission_id"]),
                    ("task_id", scope["task_id"]),
                    ("instance_id", scope["actor_id"]),
                ))
                or intent is None or intent["body"].get("call_ref") != call_ref
                or inclusion is None or inclusion["body"].get("intent_ref") != ref(intent)
                or inclusion["body"].get("call_ref") != call_ref
                or inclusion["body"].get("request_sha256")
                != intent["body"].get("request_sha256")
                or response_body.get("request_sha256")
                != intent["body"].get("request_sha256")
                or marker is None or marker["body"].get("status") != "captured"
                or marker["body"].get("intent_ref") != ref(intent)
                or marker["body"].get("receipt_ref") != response_ref):
            return None
        raw = service.store.read_blob(intent["body"]["blob"]["sha256"])
        if hashlib.sha256(raw).hexdigest() != intent["body"]["request_sha256"]:
            return None
        messages = json.loads(raw)["messages"]
        if not isinstance(messages, list):
            return None
        prefix_length = 2 if intent["body"].get("source_refs") else 1
        if (len(messages) <= prefix_length
                or hashlib.sha256(canonical(messages[prefix_length:]).encode()).hexdigest()
                != inclusion["body"].get("message_sha256")):
            return None
        service.context.response_source_dependencies(response_ref)
        return messages
    except (ContextError, StateError, KeyError, TypeError, ValueError,
            UnicodeDecodeError, AttributeError):
        return None


def _peer_index(messages: list[dict]) -> dict:
    """Only the last host-created context index may claim a full peer preview."""
    if not messages or messages[-1].get("role") != "user":
        return {}
    try:
        value = json.loads(messages[-1].get("content") or "")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) and value.get("authority") == "current_records" else {}


def review_delivery(service, control: dict, request: dict, answer: dict) -> dict:
    """Inspect captured same-task inputs and current use; cues are read routes."""
    body = control["body"]
    unavailable = {"status": "unavailable", "next_action": (
        "Captured input lineage or current peer report access is unavailable. "
        "Refresh the task from permitted evidence before reviewing; if access cannot "
        "be restored, explain the limitation through the ordinary scope path."
    )}
    try:
        response_ref = body["response_ref"]
        response = service.store.get(**response_ref)
        call_ref = body["call_ref"]
        if (response is None or ref(response) != response_ref
                or response["body"].get("call_ref") != call_ref
                or response["body"].get("status") != "tool_requested"):
            return unavailable
        messages = _captured_messages(service, body, response)
        if messages is None:
            return unavailable
        material = service.context._peer_answer_material(
            request, answer, mission_id=body["mission_id"],
            actor_id=body["actor_id"], task_id=body["task_id"],
        )
        if material is None:
            return unavailable
        question, report_ref, _entry, projection = material
        cue_reader = None
        view = _peer_index(messages)
        for preview in view.get("peer_answer_previews", []):
            if (isinstance(preview, dict)
                    and preview.get("answer_ref") == ref(answer)
                    and preview.get("request_ref", {}).get("id") == request["id"]
                    and preview.get("question") == question
                    and preview.get("report_ref") == report_ref
                    and preview.get("report") == projection
                    and preview.get("report_delivery") == "complete_in_input"):
                return {"status": "complete"}
        for cue in view.get("peer_answer_review_cues", []):
            if (isinstance(cue, dict)
                    and cue.get("answer_ref") == ref(answer)
                    and cue.get("request_ref", {}).get("id") == request["id"]
                    and isinstance(cue.get("read_request"), dict)
                    and all(cue["read_request"].get(key) == report_ref[key]
                            for key in ("kind", "id", "version"))):
                if (cue.get("question") == question
                        and cue.get("report_delivery") == "essential_in_current_input"
                        and cue.get("review_material") == {
                            key: projection[key] for key in (
                                "body", "citations", "limitations",
                            )
                        }):
                    return {"status": "complete"}
                cue_reader = cue["read_request"]
        if (_peer_report_delivery(messages, report_ref)[0] == "complete_in_input"
                or _essential_report_visible(
                    messages, report_ref, service.store.get(**report_ref)
                )):
            return {"status": "complete"}
        # Prior captured requests establish a checked continuation coordinate,
        # never what the stateless reviewer can see in this request.
        return {
            "status": "needs_read",
            "next_action": ("Read the complete peer answer with the exact read_context_record "
                            "request, then review its substance. A cue or answer ID alone "
                            "does not show the report text."),
            **({"read_request": cue_reader} if cue_reader else {}),
        }
    except (ContextError, StateError, KeyError, TypeError, ValueError,
            UnicodeDecodeError, AttributeError):
        return unavailable
