"""Save a task-owned report draft beside exact checked passages for model review.

This local aid does not publish a report or decide whether a passage supports a
claim. The caller must still deliver the returned packet in a later model turn.
"""

from __future__ import annotations

import hashlib
import json

from ora.coordination.board import ref
from ora.state import StateConflict, StateError, StateStore
from ora.state.source_lineage import scoped_note_source_input
from ora.state.store import canonical

from .context import WorkingContext
from .memory import WorkingNotes

_SCHEMA = "ora.mission_draft_review.v1"
_MAX_DRAFT_CHARS = 48_000
_MAX_PASSAGES = 16
_MAX_PASSAGE_CHARS = 64_000


class DraftReviewError(StateError):
    """The draft or selected passages need a scoped local repair."""


def _exact_ref(pointer: object, kind: str) -> bool:
    return (
        type(pointer) is dict and set(pointer) == {"kind", "id", "version"}
        and pointer["kind"] == kind and type(pointer["id"]) is str
        and bool(pointer["id"]) and type(pointer["version"]) is int
        and pointer["version"] > 0
    )


def _draft_id(mission_id: str, actor_id: str, task_id: str) -> str:
    digest = hashlib.sha256(
        canonical([mission_id, actor_id, task_id]).encode("utf-8")
    ).hexdigest()[:32]
    return f"draft-review-{digest}"


def _validate_draft(title: str, text: str, citations: list[dict],
                    limitations: list[str], review_passage_refs: list[dict]) -> None:
    if (not isinstance(title, str) or not title.strip() or len(title) > 200
            or not isinstance(text, str) or not text.strip()
            or len(text) > _MAX_DRAFT_CHARS):
        raise DraftReviewError("Draft needs a short title and 1-48,000 characters of text")
    if (type(limitations) is not list or len(limitations) > 16
            or any(not isinstance(item, str) or not item.strip() or len(item) > 1000
                   for item in limitations)):
        raise DraftReviewError("Draft limitations need at most 16 short nonempty items")
    if (type(citations) is not list or len(citations) > _MAX_PASSAGES
            or any(type(item) is not dict or set(item) != {"source_id", "span_id"}
                   or any(not isinstance(item[key], str) or not item[key]
                          for key in ("source_id", "span_id"))
                   for item in citations)):
        raise DraftReviewError("Draft citations need exact source_id/span_id pairs")
    if (type(review_passage_refs) is not list
            or len(review_passage_refs) > _MAX_PASSAGES
            or any(not _exact_ref(item, "source_passage")
                   for item in review_passage_refs)):
        raise DraftReviewError("Review passages need exact source_passage references")


def _checked_passages(reader, *, control: dict, mission_id: str, run_id: str,
                      actor_id: str, task_id: str, citations: list[dict],
                      review_passage_refs: list[dict]) -> list[dict]:
    """Resolve only already-inspected passages in this exact current task."""
    source_refs = control["body"].get("source_refs", [])
    if type(source_refs) is not list or any(
        not _exact_ref(pointer, "source_copy") for pointer in source_refs
    ):
        raise DraftReviewError("Task source references are invalid")
    by_source: dict[str, list[dict]] = {}
    for pointer in source_refs:
        by_source.setdefault(pointer["id"], []).append(pointer)
    candidates = []
    for pointer in source_refs:
        copy = reader.get(**pointer)
        if copy is None or copy["body"].get("inspection_state") != "checked":
            raise DraftReviewError("An exact checked task source is unavailable")
        for passage_id in copy["body"].get("passage_ids", []):
            passage = reader.get("source_passage", passage_id)
            if passage is not None:
                candidates.append((pointer, passage))
    for window_ref in control["body"].get("read_window_refs", []):
        window = reader.get(**window_ref) if _exact_ref(window_ref, "source_read_window") else None
        if window is None or window["body"].get("copy_ref") not in source_refs:
            continue
        for pointer in window["body"].get("passage_refs", []):
            passage = reader.get(**pointer) if _exact_ref(pointer, "source_passage") else None
            if passage is not None:
                candidates.append((window["body"]["copy_ref"], passage))

    selected = []
    for citation in citations:
        matches = [
            (copy_ref, passage) for copy_ref, passage in candidates
            if copy_ref in by_source.get(citation["source_id"], [])
            and passage["body"].get("span_id") == citation["span_id"]
        ]
        identities = {(passage["id"], passage["version"]) for _, passage in matches}
        if len(identities) != 1:
            raise DraftReviewError(
                "Citation is missing or ambiguous; use an exact inspected source/span pair"
            )
        selected.append(matches[0])
    for pointer in review_passage_refs:
        matches = [(copy_ref, passage) for copy_ref, passage in candidates
                   if ref(passage) == pointer]
        if len({(copy_ref["id"], copy_ref["version"]) for copy_ref, _ in matches}) != 1:
            raise DraftReviewError("Review passage is outside this task's inspected sources")
        selected.append(matches[0])
    unique = {}
    for copy_ref, passage in selected:
        unique[(passage["id"], passage["version"])] = (copy_ref, passage)
    if len(unique) > _MAX_PASSAGES:
        raise DraftReviewError("Review needs at most 16 distinct passages")
    checked = []
    total_chars = 0
    for copy_ref, passage in unique.values():
        pointer = ref(passage)
        copy_record = reader.get(**copy_ref)
        if (passage["body"].get("copy_ref") != copy_ref
                or copy_record is None
                or not isinstance(copy_record["body"].get("content_sha256"), str)
                or passage["body"].get("inspection_state") != "checked"
                or scoped_note_source_input(
                    reader, mission_id=mission_id, run_id=run_id,
                    actor_id=actor_id, task_id=task_id, pointer=pointer,
                ) is None):
            raise DraftReviewError("Review passage lacks checked task lineage")
        content = passage["body"].get("text")
        if not isinstance(content, str) or not content:
            raise DraftReviewError("Review passage has no exact checked text")
        total_chars += len(content)
        if total_chars > _MAX_PASSAGE_CHARS:
            raise DraftReviewError("Selected passages exceed 64,000 characters; review fewer exact windows")
        checked.append({
            "passage_ref": pointer, "copy_ref": copy_ref,
            "source_id": copy_ref["id"], "source_version": copy_ref["version"],
            "copy_sha256": copy_record["body"]["content_sha256"],
            "span_id": passage["body"]["span_id"],
            "locator": passage["body"].get("locator"),
            "text": content,
        })
    return checked


def _require_current_use(store, copy_refs: list[dict]) -> None:
    context = WorkingContext(store)
    for pointer in {canonical(item): item for item in copy_refs}.values():
        copy = store.get(**pointer)
        if copy is None:
            raise DraftReviewError("Review source copy is unavailable")
        status = context._source_status(copy)
        if not all(status[key] == "permitted" for key in (
            "model_input_status", "selected_model_input_status",
            "current_model_input_status",
        )):
            raise DraftReviewError("Current source use does not permit this review packet")


def read_draft_review(store: StateStore, *, draft_ref: dict, mission_id: str,
                      actor_id: str, task_id: str) -> dict:
    """Recover an exact saved draft, withholding all prose after source revocation."""
    if (not _exact_ref(draft_ref, "working_note")
            or draft_ref["id"] != _draft_id(mission_id, actor_id, task_id)):
        raise DraftReviewError("Exact draft working-note reference is required")
    note = WorkingNotes(store).read(
        mission_id=mission_id, actor_id=actor_id, task_id=task_id,
        note_id=draft_ref["id"], version=draft_ref["version"],
    )
    if "text" not in note["body"]:
        return {"status": "draft_unavailable_due_source_use", "draft_ref": draft_ref,
                "unavailable_source_refs": note["body"].get("unavailable_source_refs", [])}
    try:
        body = json.loads(note["body"]["text"])
    except (TypeError, ValueError) as exc:
        raise DraftReviewError("Saved draft review content is invalid") from exc
    if (type(body) is not dict or body.get("schema") != _SCHEMA
            or note["body"].get("category") != "checkpoint"):
        raise DraftReviewError("Saved draft review content is invalid")
    control = store.get(**body["control_ref"])
    current = store.get("mission_task_control", body["control_ref"]["id"])
    if (control is None or current is None
            or current["body"].get("mission_id") != mission_id
            or current["body"].get("actor_id") != actor_id
            or current["body"].get("task_id") != task_id
            or current["body"].get("run_id") != body.get("run_id")):
        raise DraftReviewError("Saved draft is outside this current task")
    passages = _checked_passages(
        store, control=current, mission_id=mission_id, run_id=body["run_id"],
        actor_id=actor_id, task_id=task_id, citations=body["citations"],
        review_passage_refs=body["review_passage_refs"],
    )
    try:
        _require_current_use(store, current["body"].get("source_refs", []))
    except DraftReviewError:
        return {"status": "draft_unavailable_due_source_use", "draft_ref": draft_ref,
                "unavailable_source_refs": current["body"].get("source_refs", [])}
    return {
        "status": ("draft_saved_for_model_review" if passages
                   else "draft_saved_without_checked_passages"),
        "draft_ref": draft_ref,
        "draft": {key: body[key] for key in (
            "title", "text", "citations", "limitations", "intended_scope_completion",
        )},
        "passages": passages,
        "scope": {key: current["body"].get(key) for key in (
            "run_id", "scope_required", "scope_status", "control_type", "phase",
        )},
        "semantic_support_status": "model_review_pending",
        "next_action": (
            "Compare consequential draft claims with these exact passages; revise, read more, publish, or defer as warranted"
            if passages else
            "No checked passage was selected; read exact source text before treating source claims as reviewed"
        ),
    }


def prepare_draft_review(
    store: StateStore, operation_id: str, *, control_ref: dict,
    mission_id: str, run_id: str, actor_id: str, task_ref: dict,
    title: str, text: str, citations: list[dict], limitations: list[str],
    review_passage_refs: list[dict] | None = None,
    intended_scope_completion: dict | None = None,
    expected_version: int = 0,
    producing_input_refs: list[dict] | None = None,
) -> dict:
    """Save one candidate, then reconstruct the permitted exact review packet.

    The service integration must pass its verified producing-input source refs
    and carry the returned packet into the next serialized model request; this
    helper does not inspect model intents or schedule a model.
    """
    selected_refs = review_passage_refs or []
    _validate_draft(title, text, citations, limitations, selected_refs)
    if (producing_input_refs is not None
            and (type(producing_input_refs) is not list
                 or any(not _exact_ref(item, "source_copy")
                        for item in producing_input_refs))):
        raise DraftReviewError("Producing input refs need exact source copies")
    if (not _exact_ref(control_ref, "mission_task_control")
            or not _exact_ref(task_ref, "board_proposal")
            or type(expected_version) is not int or expected_version < 0
            or intended_scope_completion is not None
            and (type(intended_scope_completion) is not dict
                 or set(intended_scope_completion) != {"reason", "decisions"})):
        raise DraftReviewError("Draft needs exact task/control refs and a valid version")
    control = store.get(**control_ref)
    current = store.get("mission_task_control", control_ref["id"])
    if (control is None or current is None or ref(current) != control_ref
            or any(control["body"].get(key) != value for key, value in (
                ("mission_id", mission_id), ("run_id", run_id),
                ("actor_id", actor_id), ("task_id", task_ref["id"]),
                ("proposal_ref", task_ref),
            ))):
        raise StateConflict("Draft task control changed or belongs to another actor")
    passages = _checked_passages(
        store, control=control, mission_id=mission_id, run_id=run_id,
        actor_id=actor_id, task_id=task_ref["id"], citations=citations,
        review_passage_refs=selected_refs,
    )
    dependent_copies = [*control["body"].get("source_refs", []),
                        *(producing_input_refs or [])]
    _require_current_use(store, dependent_copies)
    note_id = _draft_id(mission_id, actor_id, task_ref["id"])
    content = {
        "schema": _SCHEMA, "run_id": run_id, "control_ref": control_ref,
        "title": title, "text": text, "citations": citations,
        "limitations": limitations, "review_passage_refs": selected_refs,
        "intended_scope_completion": intended_scope_completion,
    }
    input_refs = [*dependent_copies,
                  *(item["passage_ref"] for item in passages)]
    input_refs = list({canonical(pointer): pointer for pointer in input_refs}.values())
    request = {"control_ref": control_ref, "task_ref": task_ref,
               "draft": content, "expected_version": expected_version,
               "producing_input_refs": producing_input_refs}

    def save(tx) -> dict:
        head = tx.get("mission_task_control", control_ref["id"])
        if head is None or ref(head) != control_ref:
            raise StateConflict("Draft task control changed before save")
        checked = _checked_passages(
            tx, control=head, mission_id=mission_id, run_id=run_id,
            actor_id=actor_id, task_id=task_ref["id"], citations=citations,
            review_passage_refs=selected_refs,
        )
        if [item["passage_ref"] for item in checked] != [
            item["passage_ref"] for item in passages
        ]:
            raise StateConflict("Draft passage set changed before save")
        _require_current_use(tx, dependent_copies)
        note_ref = WorkingNotes(store).write_in_transaction(
            tx, mission_id=mission_id, actor_id=actor_id,
            task_ref=task_ref, note_id=note_id, category="checkpoint",
            text=canonical(content), input_refs=input_refs,
            expected_version=expected_version,
        )
        return {"draft_ref": note_ref}

    result = store.transact(operation_id, request, save, mission_id=mission_id)
    return read_draft_review(
        store, draft_ref=result["draft_ref"], mission_id=mission_id,
        actor_id=actor_id, task_id=task_ref["id"],
    )
