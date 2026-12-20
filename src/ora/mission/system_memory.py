"""Reviewed cross-run lessons backed by exact, private action records.

The store may grow without a lesson-count limit. Only reviewed current heads have
a model-facing projection; evidence references and review notes stay private.
This module does not decide that an observed action was a mistake.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping

from ora.state import IntegrityFault, StateConflict, StateError, StateStore, Transaction
from ora.state.store import canonical

KIND = "system_memory_lesson"
SCHEMA = "ora.system_memory_lesson.v1"
IDENTITY_KIND = "system_memory_store_identity"
IDENTITY_ID = "system-memory-store"
REVIEW_KIND = "system_memory_review_receipt"
IMPORT_KIND = "system_memory_import_receipt"
CATEGORIES = frozenset({
    "tool_use", "tool_selection", "task_continuity", "scientific_interpretation",
    "source_use", "scope_management", "workflow", "other",
})
ATTRIBUTIONS = frozenset({
    "model_selection", "host_acceptance", "provider_failure",
    "context_delivery", "evaluation_only", "mixed",
    "model_tool_selection", "model_tool_selection_and_host_rejection",
    "model_tool_selection_then_host_control_closure",
    "model_published_claim_and_host_artifact_acceptance",
})
_SLUG = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_PRIVATE_TEXT = re.compile(r"https?://|www\.|\b\S+@\S+\.\S+\b", re.IGNORECASE)


class SystemMemoryError(StateError):
    """A lesson or its evidence fails the reviewed-memory contract."""


def _text(value: str, label: str, maximum: int) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(ord(char) < 32 for char in value) or _PRIVATE_TEXT.search(value)):
        raise SystemMemoryError(f"{label} needs short, source-neutral text")
    return value.strip()


def _slug(value: str, label: str) -> str:
    if not isinstance(value, str) or _SLUG.fullmatch(value) is None:
        raise SystemMemoryError(f"{label} needs a short controlled label")
    return value


def _ref(value: dict, kind: str | None = None) -> dict:
    if (type(value) is not dict or set(value) != {"kind", "id", "version"}
            or not isinstance(value["kind"], str) or not value["kind"]
            or not isinstance(value["id"], str) or not value["id"]
            or any(ord(char) < 32 for char in value["id"])
            or type(value["version"]) is not int or value["version"] < 1
            or kind is not None and value["kind"] != kind):
        raise SystemMemoryError("An exact saved record reference is required")
    return value


def _pointer(record: dict) -> dict:
    return {key: record[key] for key in ("kind", "id", "version")}


def _digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _source_verifications(evidence_refs: list[dict]) -> list[dict]:
    return [{key: item[key] for key in (
        "source_store_id", "source_identity_basis", "source_snapshot_sha256",
    )} for item in evidence_refs]


def _foreign_evidence_shape(item: dict) -> None:
    if (type(item) is not dict or set(item) != {
            "source_store_id", "run_ref", "call_ref", "response_ref",
            "result_ref", "tool_name", "execution_outcome",
            "source_identity_basis", "source_snapshot_sha256",
        } or item.get("source_identity_basis") not in {
            "durable_store_identity", "explicit_snapshot_identity",
        }
            or not isinstance(item.get("source_store_id"), str)
            or re.fullmatch(r"store-[0-9a-f]{32}", item["source_store_id"]) is None
            or not isinstance(item.get("source_snapshot_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", item["source_snapshot_sha256"]) is None
            or not isinstance(item.get("tool_name"), str)
            or _SLUG.fullmatch(item["tool_name"]) is None
            or item.get("execution_outcome") not in {
                "accepted_report", "effect_recorded", "tool_feedback_saved",
            }):
        raise SystemMemoryError("Foreign action evidence lacks a pinned source snapshot")
    for key, kind in (("run_ref", "mission_run"), ("call_ref", "agent_call"),
                      ("response_ref", "model_response_receipt"),
                      ("result_ref", None)):
        _ref(item.get(key), kind)
    if item["result_ref"]["kind"] not in {"context_tool_result", "report"}:
        raise SystemMemoryError("Foreign action result kind is unsupported")


def _store_identity(store: StateStore, *, create: bool = False,
                    requested_id: str | None = None) -> str | None:
    saved = store.get(IDENTITY_KIND, IDENTITY_ID)
    if saved is not None:
        identity = saved["body"].get("store_id")
        if (saved["version"] != 1 or saved["body"].get("schema") != "ora.system_memory_store.v1"
                or not isinstance(identity, str)
                or requested_id is not None and requested_id != identity):
            raise SystemMemoryError("Saved memory store identity changed")
        return identity
    if not create:
        return None
    if store.read_only:
        raise SystemMemoryError("Read-only state cannot create a memory store identity")
    identity = requested_id or f"store-{uuid.uuid4().hex}"
    if re.fullmatch(r"store-[0-9a-f]{32}", identity) is None:
        raise SystemMemoryError("Store identity must be opaque")

    def save(tx: Transaction) -> dict:
        current = tx.get(IDENTITY_KIND, IDENTITY_ID)
        if current is not None:
            if current["body"].get("store_id") != identity:
                raise StateConflict("Memory store identity changed concurrently")
            return {"store_id": identity}
        tx.put(IDENTITY_KIND, IDENTITY_ID, {
            "schema": "ora.system_memory_store.v1", "store_id": identity,
            "created_at": store.now(),
        })
        return {"store_id": identity}

    try:
        return store.transact("system-memory-store-identity:v1", {"store_id": identity}, save)[
            "store_id"
        ]
    except StateConflict:
        # A competing writer may have established the singleton first.
        return _store_identity(store, requested_id=requested_id)


def _evidence(reader: StateStore | Transaction, item: dict, store_id: str) -> None:
    required = {
        "source_store_id", "run_ref", "call_ref", "response_ref", "result_ref",
        "tool_name", "execution_outcome", "source_identity_basis",
        "source_snapshot_sha256",
    }
    if type(item) is not dict or set(item) != required:
        raise SystemMemoryError("Action evidence needs exact run, call, response and result refs")
    if item["source_store_id"] != store_id:
        raise SystemMemoryError("Foreign action evidence needs a verified import before review")
    if item["source_identity_basis"] not in {"durable_store_identity", "explicit_snapshot_identity"}:
        raise SystemMemoryError("Action evidence needs a known store identity basis")
    run_ref = _ref(item["run_ref"], "mission_run")
    call_ref = _ref(item["call_ref"], "agent_call")
    response_ref = _ref(item["response_ref"], "model_response_receipt")
    result_ref = _ref(item["result_ref"])
    if result_ref["kind"] not in {"context_tool_result", "report"}:
        raise SystemMemoryError("Action result must be saved tool feedback or a report")
    run, call, response, result = (
        reader.get(**pointer) for pointer in (run_ref, call_ref, response_ref, result_ref)
    )
    if any(record is None for record in (run, call, response, result)):
        raise SystemMemoryError("Action evidence references a missing saved version")
    snapshot = hashlib.sha256(canonical([
        {"ref": pointer, "body": record["body"]}
        for pointer, record in zip(
            (run_ref, call_ref, response_ref, result_ref),
            (run, call, response, result),
        )
    ]).encode()).hexdigest()
    if item["source_snapshot_sha256"] != snapshot:
        raise SystemMemoryError("Action evidence snapshot changed")
    mission_id = run["body"].get("mission_id")
    instance = reader.get("agent_instance", call["body"].get("instance_id"), 1)
    if (not isinstance(mission_id, str) or not mission_id
            or run["body"].get("run_id") != run["id"]
            or instance is None or instance["body"].get("run_id") != run["id"]
            or instance["body"].get("mission_id") != mission_id
            or call["body"].get("mission_id") != mission_id
            or response["body"].get("mission_id") != mission_id
            or response["body"].get("call_ref") != call_ref
            or response["body"].get("status") != "tool_requested"
            or result["body"].get("mission_id") != mission_id):
        raise SystemMemoryError("Action evidence crosses a run or model turn")
    store = reader.store if isinstance(reader, Transaction) else reader
    try:
        selected = json.loads(store.read_blob(response["body"]["blob"]["sha256"]))
        calls = selected.get("tool_calls")
        chosen = calls[0] if isinstance(calls, list) and len(calls) == 1 else None
    except (KeyError, ValueError, TypeError) as exc:
        raise SystemMemoryError("Saved action bytes are unavailable or malformed") from exc
    tool_name = chosen.get("function", {}).get("name") if isinstance(chosen, dict) else None
    if (not isinstance(tool_name, str) or not tool_name or len(tool_name) > 100
            or _PRIVATE_TEXT.search(tool_name) or item["tool_name"] != tool_name):
        raise SystemMemoryError("Saved tool selection and action observation disagree")
    if result_ref["kind"] == "context_tool_result":
        try:
            message = json.loads(store.read_blob(result["body"]["blob"]["sha256"]))
        except (KeyError, ValueError, TypeError) as exc:
            raise SystemMemoryError("Saved tool feedback bytes are unavailable") from exc
        if (result["body"].get("response_ref") != response_ref
                or chosen.get("id") != result["body"].get("tool_call_id")
                or message.get("role") != "tool"
                or message.get("tool_call_id") != chosen["id"]
                or message.get("name") != tool_name):
            raise SystemMemoryError("Saved tool selection and tool result disagree")
        effect_ref = result["body"].get("effect_ref")
        if effect_ref is not None and reader.get(**_ref(effect_ref)) is None:
            raise SystemMemoryError("Saved tool effect reference is unavailable")
        outcome = "effect_recorded" if effect_ref else "tool_feedback_saved"
    else:
        attempt_ref = result["body"].get("producer_attempt_ref")
        attempt = reader.get(**_ref(attempt_ref, "agent_attempt"))
        if (tool_name != "publish_result" or attempt is None
                or attempt["body"].get("call_ref") != call_ref
                or result["body"].get("run_id") != run["id"]
                or not _accepted_report(reader, run["id"], result_ref)):
            raise SystemMemoryError("Report is not an accepted result of this model action")
        outcome = "accepted_report"
    if item["execution_outcome"] != outcome:
        raise SystemMemoryError("Action outcome differs from the saved result")


def _accepted_report(reader: StateStore | Transaction, run_id: str,
                     report_ref: dict) -> bool:
    store = reader.store if isinstance(reader, Transaction) else reader
    db = reader.db if isinstance(reader, Transaction) else store._connect()
    try:
        rows = db.execute(
            "SELECT r.body FROM records r JOIN heads h USING(kind,id,version) "
            "WHERE r.kind='mission_task_control'"
        ).fetchall()
        return any(
            (body := json.loads(row["body"])).get("run_id") == run_id
            and body.get("phase") == "done"
            and body.get("report_ref") == report_ref
            for row in rows
        )
    finally:
        if not isinstance(reader, Transaction):
            db.close()


def observed_action_candidate(
    source_store: StateStore, *, source_store_id: str | None = None, run_ref: dict,
    call_ref: dict, response_ref: dict, result_ref: dict,
) -> dict:
    """Return a source-neutral observation; a reviewer supplies any correction."""
    durable_id = _store_identity(source_store)
    if durable_id is not None and source_store_id not in (None, durable_id):
        raise SystemMemoryError("Source store ID disagrees with its durable identity")
    actual_store_id = durable_id or source_store_id
    if (actual_store_id is None or re.fullmatch(r"store-[0-9a-f]{32}", actual_store_id) is None):
        raise SystemMemoryError("Historical source needs an explicit opaque store identity")
    response = source_store.get(**_ref(response_ref, "model_response_receipt"))
    result = source_store.get(**_ref(result_ref))
    if response is None or result is None:
        raise SystemMemoryError("Saved action result is unavailable")
    records = [source_store.get(**_ref(pointer)) for pointer in (
        run_ref, call_ref, response_ref, result_ref,
    )]
    if any(record is None for record in records):
        raise SystemMemoryError("Saved action references are unavailable")
    snapshot = hashlib.sha256(canonical([
        {"ref": pointer, "body": record["body"]}
        for pointer, record in zip(
            (run_ref, call_ref, response_ref, result_ref), records,
        )
    ]).encode()).hexdigest()
    try:
        selected = json.loads(source_store.read_blob(response["body"]["blob"]["sha256"]))
        calls = selected.get("tool_calls")
        tool_name = calls[0]["function"]["name"] if len(calls) == 1 else None
    except (KeyError, ValueError, TypeError, IndexError) as exc:
        raise SystemMemoryError("Saved response has no single selected tool") from exc
    item = {
        "source_store_id": actual_store_id,
        "run_ref": _ref(run_ref, "mission_run"),
        "call_ref": _ref(call_ref, "agent_call"),
        "response_ref": response_ref,
        "result_ref": result_ref,
        "tool_name": tool_name,
        "source_identity_basis": (
            "durable_store_identity" if durable_id else "explicit_snapshot_identity"
        ),
        "source_snapshot_sha256": snapshot,
        "execution_outcome": (
            "accepted_report" if result["kind"] == "report" else
            "effect_recorded" if result["body"].get("effect_ref") else
            "tool_feedback_saved"
        ),
    }
    _evidence(source_store, item, actual_store_id)
    return item


class SystemMemory:
    """Write candidate lessons and deliver only reviewed current versions."""

    def __init__(self, store: StateStore, *, store_id: str | None = None) -> None:
        self.store = store
        if store_id is not None and re.fullmatch(r"store-[0-9a-f]{32}", store_id) is None:
            raise SystemMemoryError("Store identity must be opaque")
        self._requested_store_id = store_id
        _store_identity(store, requested_id=store_id)

    @property
    def store_id(self) -> str | None:
        return _store_identity(self.store, requested_id=self._requested_store_id)

    def ensure_store_id(self) -> str:
        """Create the store's stable identity only at an explicit write boundary."""
        identity = _store_identity(
            self.store, create=True, requested_id=self._requested_store_id,
        )
        assert identity is not None
        return identity

    @staticmethod
    def _fields(trigger: str, correction: str, category: str, tags: list[str],
                attribution: str, evidence_refs: list[dict]) -> dict:
        if (not isinstance(category, str) or category not in CATEGORIES
                or not isinstance(attribution, str) or attribution not in ATTRIBUTIONS):
            raise SystemMemoryError("Lesson needs a known category and attribution")
        if (type(tags) is not list or not 1 <= len(tags) <= 12
                or any(not isinstance(tag, str) for tag in tags)
                or len(tags) != len(set(tags))):
            raise SystemMemoryError("Lesson needs distinct, bounded tags")
        if type(evidence_refs) is not list or not evidence_refs:
            raise SystemMemoryError("Lesson needs saved action evidence")
        return {
            "trigger": _text(trigger, "Trigger", 240),
            "correction": _text(correction, "Correction", 400),
            "category": category,
            "tags": [_slug(tag, "Tag") for tag in tags],
            "attribution": attribution,
            "evidence_refs": evidence_refs,
        }

    def create_candidate(
        self, operation_id: str, *, trigger: str, correction: str,
        category: str, tags: list[str], attribution: str,
        evidence_refs: list[dict], lesson_id: str | None = None,
    ) -> dict:
        fields = self._fields(trigger, correction, category, tags, attribution, evidence_refs)
        store_id = self.ensure_store_id()
        lesson_id = lesson_id or f"lesson-{hashlib.sha256(operation_id.encode()).hexdigest()[:32]}"
        if not re.fullmatch(r"lesson-[0-9a-f]{32}", lesson_id):
            raise SystemMemoryError("Lesson ID must be opaque")
        request = {"lesson_id": lesson_id, **fields}

        def save(tx: Transaction) -> dict:
            if tx.get(KIND, lesson_id) is not None:
                raise StateConflict("Lesson ID already exists")
            for item in evidence_refs:
                if not isinstance(item, dict):
                    raise SystemMemoryError("Action evidence must be a structured observation")
                if item.get("source_store_id") == store_id:
                    _evidence(tx, item, store_id)
                else:
                    # A foreign-store candidate may be retained for later import
                    # review, but this module cannot certify its source records.
                    _foreign_evidence_shape(item)
            saved = tx.put(KIND, lesson_id, {
                "schema": SCHEMA, "lesson_id": lesson_id, "status": "candidate",
                "version": 1,
                "visibility_class": "general",
                **fields, "review": None, "supersedes": None,
                "superseded_by": None, "created_at": self.store.now(),
                "updated_at": self.store.now(),
            })
            return _pointer(saved)

        return self.store.transact(operation_id, request, save)

    def import_reviewed(
        self, operation_id: str, *, lesson_id: str, expected_version: int,
        reviewer: str, rationale: str,
        source_stores: Mapping[str, StateStore],
    ) -> dict:
        """Operator-only review of a candidate against read-only source stores.

        The target lesson, review transition and import proof commit together.
        No model tool calls this writer, and no source content is copied.
        """
        reviewer = _text(reviewer, "Reviewer", 100)
        rationale = _text(rationale, "Review rationale", 500)
        if (not isinstance(source_stores, Mapping) or not source_stores
                or any(not isinstance(key, str) or not isinstance(value, StateStore)
                       or not value.read_only for key, value in source_stores.items())):
            raise SystemMemoryError("Import needs mapped read-only source stores")
        target_store_id = self.ensure_store_id()
        request = {
            "lesson_id": lesson_id, "expected_version": expected_version,
            "reviewer": reviewer, "rationale": rationale,
            "source_store_ids": sorted(source_stores),
        }

        def save(tx: Transaction) -> dict:
            current = tx.get(KIND, lesson_id)
            if current is None or current["version"] != expected_version:
                raise StateConflict("Lesson version changed before import review")
            body = current["body"]
            if (body.get("schema") != SCHEMA or body.get("lesson_id") != lesson_id
                    or body.get("version") != expected_version
                    or body.get("status") != "candidate"
                    or body.get("visibility_class") != "general"):
                raise SystemMemoryError("Only a current candidate can be imported")
            evidence_refs = body.get("evidence_refs")
            if type(evidence_refs) is not list or not evidence_refs:
                raise SystemMemoryError("Import needs saved action evidence")
            fields = self._fields(
                body.get("trigger"), body.get("correction"), body.get("category"),
                body.get("tags"), body.get("attribution"), evidence_refs,
            )
            if any(body.get(key) != fields[key] for key in fields):
                raise SystemMemoryError("Candidate lesson fields changed before import")
            for item in evidence_refs:
                _foreign_evidence_shape(item)
            source_ids = {item["source_store_id"] for item in evidence_refs}
            if (target_store_id in source_ids or source_ids != set(source_stores)
                    or len(source_ids) == 0):
                raise SystemMemoryError("Import source mapping differs from candidate evidence")
            for item in evidence_refs:
                observed = observed_action_candidate(
                    source_stores[item["source_store_id"]],
                    source_store_id=item["source_store_id"],
                    run_ref=item["run_ref"], call_ref=item["call_ref"],
                    response_ref=item["response_ref"], result_ref=item["result_ref"],
                )
                if observed != item:
                    raise SystemMemoryError("Source action changed since candidate extraction")
            next_version = expected_version + 1
            receipt_ref = {
                "kind": IMPORT_KIND,
                "id": f"system-memory-import:{lesson_id}:{next_version}",
                "version": 1,
            }
            reviewed_at = self.store.now()
            saved = tx.put(KIND, lesson_id, {
                **body, "status": "reviewed", "version": next_version,
                "review": {
                    "reviewer": reviewer, "rationale": rationale,
                    "evidence_checked": True, "reviewed_at": reviewed_at,
                    "candidate_ref": _pointer(current),
                    "reviewed_version": next_version,
                    "receipt_ref": receipt_ref,
                    "mode": "verified_import",
                },
                "updated_at": reviewed_at,
            }, expected_version=expected_version)
            receipt = tx.put(IMPORT_KIND, receipt_ref["id"], {
                "schema": "ora.system_memory_import.v1",
                "lesson_ref": _pointer(saved), "candidate_ref": _pointer(current),
                "target_store_id": target_store_id,
                "source_verifications": _source_verifications(evidence_refs),
                "verification_sha256": _digest(evidence_refs),
                "reviewer": reviewer,
                "rationale_sha256": hashlib.sha256(rationale.encode()).hexdigest(),
                "evidence_checked": True, "verified_at": reviewed_at,
            })
            tx.link(saved, current, "derived_from")
            tx.link(saved, receipt, "reviewed_by")
            return _pointer(saved)

        return self.store.transact(operation_id, request, save)

    def review(
        self, operation_id: str, *, lesson_id: str, expected_version: int,
        reviewer: str, rationale: str, decision: str,
        evidence_checked: bool = False,
    ) -> dict:
        if decision not in {"reviewed", "rejected"}:
            raise SystemMemoryError("Review decision must be reviewed or rejected")
        reviewer = _text(reviewer, "Reviewer", 100)
        rationale = _text(rationale, "Review rationale", 500)
        if type(evidence_checked) is not bool or decision == "reviewed" and not evidence_checked:
            raise SystemMemoryError("Promotion needs explicit evidence review")
        request = dict(lesson_id=lesson_id, expected_version=expected_version,
                       reviewer=reviewer, rationale=rationale, decision=decision,
                       evidence_checked=evidence_checked)
        store_id = self.ensure_store_id()

        def save(tx: Transaction) -> dict:
            current = tx.get(KIND, lesson_id)
            if current is None or current["version"] != expected_version:
                raise StateConflict("Lesson version changed before review")
            body = current["body"]
            if (body.get("schema") != SCHEMA or body.get("status") != "candidate"
                    or body.get("lesson_id") != lesson_id
                    or body.get("version") != expected_version
                    or body.get("visibility_class") != "general"):
                raise SystemMemoryError("Only a current candidate can be reviewed")
            fields = self._fields(
                body.get("trigger"), body.get("correction"), body.get("category"),
                body.get("tags"), body.get("attribution"), body.get("evidence_refs"),
            )
            if any(body.get(key) != fields[key] for key in fields):
                raise SystemMemoryError("Candidate lesson fields changed before review")
            if decision == "reviewed":
                for item in body["evidence_refs"]:
                    _evidence(tx, item, store_id)
            receipt_ref = {
                "kind": REVIEW_KIND,
                "id": f"system-memory-review:{lesson_id}:{expected_version + 1}",
                "version": 1,
            } if decision == "reviewed" else None
            saved = tx.put(KIND, lesson_id, {
                **body, "status": decision, "version": expected_version + 1,
                "review": {"reviewer": reviewer, "rationale": rationale,
                           "evidence_checked": evidence_checked,
                           "reviewed_at": self.store.now(),
                           "candidate_ref": _pointer(current),
                           "reviewed_version": expected_version + 1,
                           "receipt_ref": receipt_ref, "mode": "local"},
                "updated_at": self.store.now(),
            }, expected_version=expected_version)
            tx.link(saved, current, "derived_from")
            if receipt_ref is not None:
                receipt = tx.put(REVIEW_KIND, receipt_ref["id"], {
                    "schema": "ora.system_memory_review.v1",
                    "lesson_ref": _pointer(saved), "candidate_ref": _pointer(current),
                    "source_store_id": store_id, "reviewer": reviewer,
                    "rationale_sha256": hashlib.sha256(rationale.encode()).hexdigest(),
                    "evidence_checked": True, "reviewed_at": self.store.now(),
                })
                tx.link(saved, receipt, "reviewed_by")
            return _pointer(saved)

        return self.store.transact(operation_id, request, save)

    def revise(
        self, operation_id: str, *, lesson_id: str, expected_version: int,
        trigger: str, correction: str, category: str, tags: list[str],
        attribution: str, evidence_refs: list[dict],
    ) -> dict:
        fields = self._fields(trigger, correction, category, tags, attribution, evidence_refs)
        store_id = self.ensure_store_id()
        request = {"lesson_id": lesson_id, "expected_version": expected_version, **fields}

        def save(tx: Transaction) -> dict:
            current = tx.get(KIND, lesson_id)
            if current is None or current["version"] != expected_version:
                raise StateConflict("Lesson version changed before revision")
            if current["body"].get("status") not in {"candidate", "reviewed"}:
                raise SystemMemoryError("This lesson cannot be revised")
            for item in evidence_refs:
                _evidence(tx, item, store_id)
            saved = tx.put(KIND, lesson_id, {
                **current["body"], **fields, "status": "candidate", "review": None,
                "version": expected_version + 1,
                "supersedes": _pointer(current), "superseded_by": None,
                "updated_at": self.store.now(),
            }, expected_version=expected_version)
            tx.link(saved, current, "derived_from")
            return _pointer(saved)

        return self.store.transact(operation_id, request, save)

    def supersede(self, operation_id: str, *, lesson_id: str, expected_version: int,
                  replacement_ref: dict, reviewer: str, rationale: str) -> dict:
        replacement_ref = _ref(replacement_ref, KIND)
        reviewer = _text(reviewer, "Reviewer", 100)
        rationale = _text(rationale, "Supersession rationale", 500)
        request = dict(lesson_id=lesson_id, expected_version=expected_version,
                       replacement_ref=replacement_ref, reviewer=reviewer, rationale=rationale)

        def save(tx: Transaction) -> dict:
            current = tx.get(KIND, lesson_id)
            replacement = tx.get(**replacement_ref)
            if current is None or current["version"] != expected_version:
                raise StateConflict("Lesson version changed before supersession")
            if (current["body"].get("status") != "reviewed"
                    or replacement is None or replacement["id"] == lesson_id
                    or tx.get(KIND, replacement["id"]) != replacement
                    or replacement["body"].get("status") != "reviewed"):
                raise SystemMemoryError("Supersession needs another current reviewed lesson")
            saved = tx.put(KIND, lesson_id, {
                **current["body"], "status": "superseded",
                "version": expected_version + 1,
                "superseded_by": replacement_ref,
                "supersession_review": {"reviewer": reviewer, "rationale": rationale,
                                         "reviewed_at": self.store.now()},
                "updated_at": self.store.now(),
            }, expected_version=expected_version)
            tx.link(saved, current, "derived_from")
            tx.link(saved, replacement, "superseded_by")
            return _pointer(saved)

        return self.store.transact(operation_id, request, save)

    @staticmethod
    def _projection(record: dict) -> dict:
        body = record["body"]
        return {
            "schema": SCHEMA, "lesson_id": record["id"], "version": record["version"],
            "ref": _pointer(record),
            "trigger": body["trigger"], "correction": body["correction"],
            "category": body["category"], "tags": body["tags"],
            "attribution": body["attribution"],
            "evidence_summary": {"observed_actions": len(body["evidence_refs"]),
                                 "source_detail": "private_not_authorized_by_lesson"},
        }

    def _deliverable(self, record: dict, store_id: str | None) -> bool:
        """Revalidate the review transition and exact evidence before display."""
        if store_id is None:
            return False
        body = record["body"]
        if (body.get("schema") != SCHEMA or body.get("lesson_id") != record["id"]
                or body.get("version") != record["version"]
                or record["version"] < 2 or body.get("status") != "reviewed"
                or body.get("visibility_class") != "general"):
            return False
        review = body.get("review")
        if not isinstance(review, dict) or review.get("evidence_checked") is not True:
            return False
        if type(body.get("evidence_refs")) is not list or not body["evidence_refs"]:
            return False
        candidate_ref = {"kind": KIND, "id": record["id"],
                         "version": record["version"] - 1}
        if (review.get("candidate_ref") != candidate_ref
                or review.get("reviewed_version") != record["version"]):
            return False
        mode = review.get("mode")
        if mode == "local":
            receipt_ref = {
                "kind": REVIEW_KIND,
                "id": f"system-memory-review:{record['id']}:{record['version']}",
                "version": 1,
            }
            receipt_schema = "ora.system_memory_review.v1"
        elif mode == "verified_import":
            receipt_ref = {
                "kind": IMPORT_KIND,
                "id": f"system-memory-import:{record['id']}:{record['version']}",
                "version": 1,
            }
            receipt_schema = "ora.system_memory_import.v1"
        else:
            return False
        receipt = self.store.get(**receipt_ref)
        if (review.get("receipt_ref") != receipt_ref or receipt is None
                or receipt["body"].get("schema") != receipt_schema
                or receipt["body"].get("lesson_ref") != _pointer(record)
                or receipt["body"].get("candidate_ref") != candidate_ref
                or receipt["body"].get("reviewer") != review.get("reviewer")
                or receipt["body"].get("rationale_sha256") != hashlib.sha256(
                    str(review.get("rationale")).encode()
                ).hexdigest()
                or receipt["body"].get("evidence_checked") is not True):
            return False
        if mode == "local":
            if receipt["body"].get("source_store_id") != store_id:
                return False
        else:
            try:
                if (receipt["body"].get("target_store_id") != store_id
                        or receipt["body"].get("verification_sha256") != _digest(
                            body["evidence_refs"]
                        )
                        or receipt["body"].get("source_verifications")
                        != _source_verifications(body["evidence_refs"])):
                    return False
            except (KeyError, TypeError, ValueError):
                return False
        candidate = self.store.get(**candidate_ref)
        if (candidate is None or candidate["body"].get("schema") != SCHEMA
                or candidate["body"].get("lesson_id") != record["id"]
                or candidate["body"].get("version") != candidate["version"]
                or candidate["body"].get("status") != "candidate"
                or candidate["body"].get("evidence_refs") != body.get("evidence_refs")
                or not any(
                    link["relation"] == "derived_from" and link["target"] == candidate_ref
                    for link in self.store.links(record)
                ) or not any(
                    link["relation"] == "reviewed_by" and link["target"] == receipt_ref
                    for link in self.store.links(record)
                )):
            return False
        try:
            _text(review.get("reviewer"), "Reviewer", 100)
            _text(review.get("rationale"), "Review rationale", 500)
            _text(body.get("trigger"), "Trigger", 240)
            _text(body.get("correction"), "Correction", 400)
            fields = self._fields(
                body["trigger"], body["correction"], body.get("category"),
                body.get("tags"), body.get("attribution"), body.get("evidence_refs"),
            )
            if any(body[key] != fields[key] for key in fields):
                return False
            for item in body["evidence_refs"]:
                if mode == "local":
                    _evidence(self.store, item, store_id)
                else:
                    _foreign_evidence_shape(item)
                    if item["source_store_id"] == store_id:
                        return False
        except (IntegrityFault, StateError, AttributeError, KeyError, TypeError, ValueError):
            return False
        return True

    def read(self, *, lesson_id: str, version: int) -> dict:
        """Read one exact reviewed head without source refs or private review notes."""
        if type(version) is not int or version < 1:
            raise SystemMemoryError("Exact lesson version is required")
        record = self.store.get(KIND, lesson_id)
        if (record is None or record["version"] != version
                or not self._deliverable(record, self.store_id)):
            raise SystemMemoryError("Reviewed current lesson version is unavailable")
        return self._projection(record)

    def index_rows(self, *, tags: list[str] | None = None,
                   category: str | None = None, after_id: str = ""):
        """Yield every matching reviewed head as a compact, source-neutral row."""
        tags = tags or []
        if (type(tags) is not list or any(
                not isinstance(tag, str) or _SLUG.fullmatch(tag) is None for tag in tags
        ) or category is not None and category not in CATEGORIES
                or not isinstance(after_id, str)):
            raise SystemMemoryError("Search needs valid labels and cursor")
        cursor = after_id
        store_id = self.store_id
        while True:
            page = self.store.records(KIND, limit=1000, after_id=cursor)
            for record in page:
                cursor = record["id"]
                body = record["body"]
                if (self._deliverable(record, store_id)
                        and (category is None or body.get("category") == category)
                        and set(tags).issubset(body.get("tags", []))):
                    yield self._projection(record)
            if len(page) < 1000:
                return

    def search(self, *, tags: list[str] | None = None, category: str | None = None,
               limit: int = 20, after_id: str = "") -> dict:
        """Page reviewed heads by exact labels; no store-cardinality cutoff."""
        tags = tags or []
        if (type(tags) is not list or any(
                not isinstance(tag, str) or _SLUG.fullmatch(tag) is None for tag in tags
        )
                or category is not None and category not in CATEGORIES
                or type(limit) is not int or limit < 1 or limit > 100
                or not isinstance(after_id, str)):
            raise SystemMemoryError("Search needs valid labels, cursor and page size")
        rows = self.index_rows(tags=tags, category=category, after_id=after_id)
        results = []
        for row in rows:
            results.append(row)
            if len(results) == limit:
                return {"items": results, "next_after_id": row["lesson_id"]}
        return {"items": results, "next_after_id": None}
