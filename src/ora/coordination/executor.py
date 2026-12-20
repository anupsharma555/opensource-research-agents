"""Run independent work chosen by research agents at the same time.

Check each task and its resource allowance, record the planned execution, and
call its registered host handler. Save accepted results, peer messages and
execution records together in one database transaction, while retaining failed
or uncertain outcomes for recovery. The executor manages when work can run and
how results are recorded; agents remain responsible for scientific choices.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import threading
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping

from ora.agents.capabilities import content_hash
from ora.agents.json_shapes import finite_json
from ora.models.profiles import model_quota_scope
from ora.state import StateConflict, StateError, StateStore
from ora.state.source_lineage import inherited_public_source
from ora.state.store import Transaction, canonical

from .board import ProposalBoard, ref, require_ref
from .capacity import KINDS, CapacityScheduler
from .mailbox import PeerMailbox
from .traces import TraceContext, TraceJournal

_WORK_LISTENERS: dict[tuple[str, str], set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
_WORK_LISTENERS_LOCK = threading.Lock()


def _id(prefix: str, value: Any) -> str:
    return prefix + hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class WorkSpec:
    """Exact, caller-selected work and handler identity; no callback is serialized."""

    work_id: str
    mission_id: str
    run_id: str
    proposal_ref: dict
    actor_id: str
    configuration_ref: dict
    input_refs: tuple[dict, ...]
    handler_id: str
    handler_version: str
    kind: str
    lane: str
    quota_scopes: tuple[str, ...] = ()
    estimated_tokens: int = 0
    attempt_id: str = ""
    call_id: str = ""
    call_version: int | None = None
    invitation_id: str | None = None
    review: bool = False
    output_reservation_tokens: int | None = None

    def intent(self) -> dict:
        body = asdict(self)
        if self.output_reservation_tokens is None:
            body.pop("output_reservation_tokens")
        return json.loads(canonical(body))


@dataclass(frozen=True)
class WorkResult:
    """A callback's observed operation result, not a scientific truth claim."""

    disposition: str = "completed"
    payload: dict | None = None
    output_refs: tuple[dict, ...] = ()
    messages: tuple[dict, ...] = ()
    used_tokens: int | None = None
    cached_tokens: int = 0
    retry_after: float = 0
    rate_scope: str | None = None
    used_output_tokens: int | None = None

    def intent(self) -> dict:
        body = asdict(self)
        if self.used_output_tokens is None:
            body.pop("used_output_tokens")
        return json.loads(canonical(body))


class ConcurrentExecutor:
    """Drive ready submissions while independent callbacks overlap in asyncio."""

    KIND = "executor_work"

    def __init__(
        self,
        store: StateStore,
        board: ProposalBoard,
        mailbox: PeerMailbox,
        capacity: CapacityScheduler,
        traces: TraceJournal,
        handlers: Mapping[tuple[str, str], Callable],
        *,
        owner: str,
        lease_seconds: float = 60,
        validate_output_tx: Callable[[Transaction, WorkSpec, WorkResult], None] | None = None,
    ):
        if not owner or not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise StateError("Executor needs a host owner and positive lease")
        self.store, self.board, self.mailbox = store, board, mailbox
        self.capacity, self.traces = capacity, traces
        self.handlers = dict(handlers)
        self.owner, self.lease_seconds = owner, lease_seconds
        self.validate_output_tx = validate_output_tx

    @staticmethod
    def _capacity_id(spec: WorkSpec) -> str:
        return _id("executor-cap:", [spec.mission_id, spec.work_id])

    @staticmethod
    def _work_record_id(spec: WorkSpec) -> str:
        return _id("executor-work:", [spec.mission_id, spec.work_id])

    @staticmethod
    def _spec_from(record: dict) -> WorkSpec:
        body = record["body"]["spec"]
        return WorkSpec(
            **{
                **body,
                "input_refs": tuple(body["input_refs"]),
                "quota_scopes": tuple(body["quota_scopes"]),
            }
        )

    def _validate_tx(self, tx: Transaction, spec: WorkSpec) -> None:
        if spec.kind not in KINDS or not all(
            isinstance(value, str) and value
            for value in (
                spec.work_id,
                spec.mission_id,
                spec.run_id,
                spec.actor_id,
                spec.handler_id,
                spec.handler_version,
                spec.lane,
                spec.attempt_id,
            )
        ):
            raise StateError("Work needs exact mission, actor, handler and attempt identities")
        if spec.kind != "model" and spec.estimated_tokens:
            raise StateError("Only model work reserves tokens")
        if spec.output_reservation_tokens is not None and (
                spec.kind != "model" or type(spec.output_reservation_tokens) is not int
                or spec.output_reservation_tokens < 1):
            raise StateError("Only model work reserves a positive output cap")
        actor = tx.get("agent_instance", spec.actor_id, version=1)
        if (
            actor is None
            or actor["body"].get("mission_id") != spec.mission_id
            or actor["body"].get("run_id") != spec.run_id
        ):
            raise StateError("Work actor is unavailable in this run")
        config = require_ref(tx, spec.mission_id, spec.configuration_ref)
        if (
            config["kind"] != "agent_configuration"
            or config["body"].get("instance_id") != spec.actor_id
        ):
            raise StateError("Work configuration belongs to another actor")
        for pointer in spec.input_refs:
            if (
                type(pointer) is dict and pointer.get("kind") == "source_copy"
                and (spec.call_id or spec.kind == "model" and spec.handler_id == "mission-figure")
                and inherited_public_source(
                    tx, mission_id=spec.mission_id, run_id=spec.run_id,
                    copy_ref=pointer, actor_id=spec.actor_id,
                    task_id=spec.proposal_ref["id"],
                )
            ):
                continue
            require_ref(tx, spec.mission_id, pointer)
        if spec.call_id:
            if type(spec.call_version) is not int or spec.call_version < 1:
                raise StateError("Pinned call needs an exact positive version")
            call = tx.get("agent_call", spec.call_id, spec.call_version)
            if call is None or any(
                call["body"].get(key) != value
                for key, value in (
                    ("mission_id", spec.mission_id),
                    ("instance_id", spec.actor_id),
                    ("task_id", spec.proposal_ref["id"]),
                    ("attempt_id", spec.attempt_id),
                    ("configuration_id", spec.configuration_ref["id"]),
                )
            ):
                raise StateError("Pinned call does not match work actor, task and configuration")
            pinned_sources = [
                {key: item[key] for key in ("kind", "id", "version")}
                for item in call["body"].get("input_refs", [])
                if item.get("kind") == "source_copy"
            ]
            work_sources = [
                pointer for pointer in spec.input_refs if pointer.get("kind") == "source_copy"
            ]
            if sorted(canonical(pointer) for pointer in pinned_sources) != sorted(
                canonical(pointer) for pointer in work_sources
            ):
                raise StateConflict("Work source copies differ from the pinned call manifest")
        elif spec.call_version is not None:
            raise StateError("Call version requires a call ID")
        if spec.handler_id == "mission-model" and spec.output_reservation_tokens is not None:
            run = tx.get("mission_run", spec.run_id)
            intent = tx.get("model_request_intent",
                            f"model-intent:{spec.call_id}:{spec.call_version}")
            saved = intent["body"] if intent else {}
            blob = saved.get("blob")
            model = config["body"].get("model_id")
            settings = config["body"].get("settings")
            try:
                expected_scope = model_quota_scope(saved.get("quota_domain"), model)
            except (ValueError, TypeError) as exc:
                raise StateConflict("Output reservation lacks a supported model scope") from exc
            if (run is None or run["body"].get("agent_model_binding_version") != 1
                    or call is None or call["body"].get("model_id") != model
                    or not isinstance(settings, dict)
                    or call["body"].get("settings") != settings
                    or not isinstance(model, str)
                    or saved.get("schema") != "ora.model_request_intent.v1"
                    or saved.get("call_ref") != {"kind": "agent_call", "id": spec.call_id,
                                                   "version": spec.call_version}
                    or saved.get("configuration_ref") != spec.configuration_ref
                    or saved.get("configuration_sha256") !=
                    config["body"].get("configuration_sha256")
                    or saved.get("credential_profile") != settings.get("credential_profile")
                    or saved.get("quota_domain") != settings.get("quota_domain")
                    or any(saved.get(key) != value for key, value in (
                        ("mission_id", spec.mission_id),
                        ("task_id", spec.proposal_ref["id"]),
                        ("instance_id", spec.actor_id),
                        ("attempt_id", spec.attempt_id),
                    ))
                    or not isinstance(blob, dict)
                    or blob.get("sha256") != saved.get("request_sha256")
                    or type(blob.get("size")) is not int
                    or spec.quota_scopes != (expected_scope,)):
                raise StateConflict("Output reservation differs from pinned model request")
            try:
                raw = self.store.read_blob(saved["request_sha256"])
                request = json.loads(raw)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise StateConflict("Pinned model request bytes are unavailable") from exc
            if (len(raw) != blob["size"]
                    or hashlib.sha256(raw).hexdigest() != saved["request_sha256"]
                    or not isinstance(request, dict)
                    or request.get("model") != model
                    or request.get("max_completion_tokens") !=
                    spec.output_reservation_tokens):
                raise StateConflict("Output reservation differs from pinned model request")
        proposal = require_ref(tx, spec.mission_id, spec.proposal_ref)
        if proposal["kind"] != ProposalBoard.KIND or proposal["body"].get("status") != "open":
            raise StateConflict("Work proposal is not open at its pinned version")
        if ref(tx.get(proposal["kind"], proposal["id"])) != spec.proposal_ref:
            raise StateConflict("Work proposal was revised")

    def submit_tx(self, tx: Transaction, spec: WorkSpec) -> dict:
        """Persist exact work within a caller-owned transaction, without waking runners."""
        if (
            not isinstance(spec, WorkSpec)
            or (spec.handler_id, spec.handler_version) not in self.handlers
        ):
            raise StateError("Work needs a registered, version-pinned host callback")
        intent = spec.intent()
        finite_json(intent)
        self._validate_tx(tx, spec)
        record_id = self._work_record_id(spec)
        if spec.call_id and spec.kind == "model":
            rows = tx.db.execute(
                "SELECT r.id,r.body FROM records r JOIN heads h USING(kind,id,version) "
                "WHERE r.kind=?",
                (self.KIND,),
            ).fetchall()
            for row in rows:
                other = json.loads(row["body"])["spec"]
                if (
                    row["id"] != record_id
                    and other["kind"] == "model"
                    and other["mission_id"] == spec.mission_id
                    and other["call_id"] == spec.call_id
                    and other["call_version"] == spec.call_version
                ):
                    raise StateConflict("Exact call manifest is already assigned to other work")
        existing = tx.get(self.KIND, record_id)
        if existing:
            if existing["body"]["spec"] != intent:
                raise StateConflict("Work ID already names different inputs")
            return ref(existing)
        saved = tx.put(
            self.KIND,
            record_id,
            {
                "mission_id": spec.mission_id,
                "spec": intent,
                "phase": "pending",
                "created_at": self.store.now(),
                "result_ref": None,
            },
        )
        tx.emit(spec.mission_id, "executor_work_submitted", {"work_ref": ref(saved)})
        return ref(saved)

    def submit(self, spec: WorkSpec) -> dict:
        """Persist exact intent; replay after a later clock reading is harmless."""
        if not isinstance(spec, WorkSpec):
            raise StateError("Work needs a registered, version-pinned host callback")
        intent = spec.intent()

        def save(tx):
            return self.submit_tx(tx, spec)

        self.store.transact(
            _id("executor-submit:", [spec.mission_id, spec.work_id]),
            intent,
            save,
            mission_id=spec.mission_id,
        )
        self.notify(spec.mission_id)
        return self.store.get(self.KIND, self._work_record_id(spec))

    def notify(self, mission_id: str) -> None:
        """Wake in-process runners after durable work or board state changes."""
        key = (str(self.store.db_path), mission_id)
        with _WORK_LISTENERS_LOCK:
            listeners = tuple(_WORK_LISTENERS.get(key, ()))
        for loop, event in listeners:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # The loop closed after durable submission; a later scan can recover it.

    def _records(self, kind: str) -> list[dict]:
        after, result = "", []
        while True:
            page = self.store.records(kind, limit=500, after_id=after)
            result.extend(page)
            if len(page) < 500:
                return result
            after = page[-1]["id"]

    def _work(self, mission_id: str) -> list[dict]:
        return [
            record
            for record in self._records(self.KIND)
            if record["body"]["mission_id"] == mission_id
        ]

    def _prepare(self, mission_id: str) -> dict[str, WorkSpec]:
        ready_refs = {
            item["proposal_ref"]["id"]: item["proposal_ref"]
            for item in self.board.ready_work(mission_id)
        }
        work = self._work(mission_id)
        uncertain_proposals = set()
        for record in work:
            spec = self._spec_from(record)
            cap = self.capacity.get(self._capacity_id(spec))
            if cap and cap["phase"] == "uncertain":
                uncertain_proposals.add(spec.proposal_ref["id"])
        eligible = {}
        for record in work:
            if record["body"]["phase"] != "pending":
                continue
            spec = self._spec_from(record)
            if (spec.handler_id, spec.handler_version) not in self.handlers:
                continue  # Pinned implementation must be restored, not silently replaced.
            if ready_refs.get(spec.proposal_ref["id"]) != spec.proposal_ref:
                continue
            if spec.proposal_ref["id"] in uncertain_proposals:
                continue
            db = self.store._connect()
            try:
                self._validate_tx(Transaction(self.store, db), spec)
            except (StateError, StateConflict):
                continue
            finally:
                db.close()
            cap_id = self._capacity_id(spec)
            capacity = self.capacity.get(cap_id)
            if spec.kind == "model" and spec.call_id and capacity is not None:
                response = self.store.get(
                    "model_response_receipt",
                    f"model-response:model-intent:{spec.call_id}:{spec.call_version}",
                )
                if response and response["body"].get("http_status") == 429:
                    # A captured 429 belongs to this exact intent. The mission
                    # host must create a fresh call after the saved retry time;
                    # admitting this work again would only replay that 429.
                    continue
            if capacity is None:
                request_estimate = None
                if spec.kind == "model" and spec.call_id:
                    intent = self.store.get(
                        "model_request_intent",
                        f"model-intent:{spec.call_id}:{spec.call_version}",
                    )
                    if intent and "request_token_estimate" in intent["body"]:
                        saved = intent["body"]
                        if (saved.get("call_ref") != {
                                "kind": "agent_call", "id": spec.call_id,
                                "version": spec.call_version,
                            } or saved.get("configuration_ref") != spec.configuration_ref
                                or saved.get("mission_id") != spec.mission_id
                                or saved.get("task_id") != spec.proposal_ref["id"]
                                or saved.get("attempt_id") != spec.attempt_id):
                            raise StateError("Capacity estimate differs from saved model lineage")
                        request_estimate = {
                            **saved["request_token_estimate"],
                            "intent_ref": ref(intent),
                            "request_sha256": saved["request_sha256"],
                        }
                self.capacity.enqueue(
                    cap_id,
                    task_id=spec.proposal_ref["id"],
                    lane=spec.lane,
                    kind=spec.kind,
                    quota_scopes=spec.quota_scopes,
                    estimated_tokens=spec.estimated_tokens,
                    review=spec.review,
                    mission_id=spec.mission_id,
                    run_id=spec.run_id,
                    attempt_id=spec.attempt_id,
                    call_id=spec.call_id,
                    budget_version=spec.configuration_ref["id"],
                    request_token_estimate=request_estimate,
                    output_reservation_tokens=spec.output_reservation_tokens,
                )
            elif capacity["phase"] not in {"queued", "waiting"}:
                continue
            eligible[cap_id] = spec
        return eligible

    def _renew_board(self, spec: WorkSpec, fence: dict) -> None:
        def save(tx):
            tx.db.execute(
                "UPDATE leases SET expires_at=? WHERE mission_id=? AND task_id=? "
                "AND owner=? AND generation=?",
                (
                    self.store.clock() + self.lease_seconds,
                    spec.mission_id,
                    spec.proposal_ref["id"],
                    spec.actor_id,
                    fence["generation"],
                ),
            )
            return {"renewed": True}

        self.store.transact(
            _id("executor-board-heartbeat:", [spec.work_id, uuid.uuid4().hex]),
            {"work_id": spec.work_id},
            save,
            mission_id=spec.mission_id,
            fence=fence,
        )

    def _release_board(self, spec: WorkSpec, fence: dict) -> None:
        def save(tx):
            changed = tx.db.execute(
                "UPDATE leases SET owner='__revoked__',generation=generation+1,expires_at=0 "
                "WHERE mission_id=? AND task_id=? AND owner=? AND generation=? AND expires_at>?",
                (
                    spec.mission_id,
                    spec.proposal_ref["id"],
                    spec.actor_id,
                    fence["generation"],
                    self.store.clock(),
                ),
            )
            if changed.rowcount != 1:
                raise StateConflict("Board claim changed before release")
            return {"released": True}

        self.store.transact(
            _id("executor-board-release:", [spec.work_id, fence["generation"]]),
            {"work_id": spec.work_id, "generation": fence["generation"]},
            save,
            mission_id=spec.mission_id,
        )

    async def _keepalive(self, spec: WorkSpec, cap: dict, fence: dict) -> None:
        while True:
            await asyncio.sleep(max(0.05, self.lease_seconds / 3))
            self._renew_board(spec, fence)
            self.capacity.heartbeat(
                self._capacity_id(spec),
                self.owner,
                cap["generation"],
                lease_seconds=self.lease_seconds,
            )

    async def _invoke(self, spec: WorkSpec) -> WorkResult:
        handler = self.handlers[(spec.handler_id, spec.handler_version)]
        # Nested reference dictionaries are copied so callbacks cannot alter
        # the executor's pinned acceptance inputs through a frozen dataclass.
        callback_spec = self._spec_from({"body": {"spec": spec.intent()}})
        if inspect.iscoroutinefunction(handler):
            result = await handler(callback_spec)
        else:
            result = await asyncio.to_thread(handler, callback_spec)
            if inspect.isawaitable(result):
                result = await result
        if not isinstance(result, WorkResult):
            raise StateError("Registered callback must return WorkResult")
        finite_json(result.intent())
        return result

    @staticmethod
    def _model_receipt_tx(
        tx: Transaction, spec: WorkSpec, result: WorkResult, *, check_work_lineage: bool = True
    ) -> dict | None:
        if spec.kind != "model" or not spec.call_id:
            return None
        model_receipts = [
            pointer
            for pointer in result.output_refs
            if isinstance(pointer, dict) and pointer.get("kind") == "model_response_receipt"
        ]
        if len(model_receipts) != 1:
            raise StateError("Pinned model call needs one exact response receipt")
        observed = require_ref(tx, spec.mission_id, model_receipts[0])
        call_ref = {"kind": "agent_call", "id": spec.call_id, "version": spec.call_version}
        if (
            observed["body"].get("schema") != "ora.model_response_receipt.v1"
            or observed["body"].get("call_ref") != call_ref
            or observed["body"].get("configuration_ref") != spec.configuration_ref
        ):
            raise StateConflict("Model response receipt differs from pinned call")
        intent = require_ref(tx, spec.mission_id, observed["body"].get("intent_ref"))
        if (
            intent["kind"] != "model_request_intent"
            or intent["body"].get("call_ref") != call_ref
            or intent["body"].get("configuration_ref") != spec.configuration_ref
            or intent["body"].get("request_sha256") != observed["body"].get("request_sha256")
        ):
            raise StateConflict("Model response does not match its saved request intent")
        saved_sources = intent["body"].get("source_refs", [])
        call = tx.get("agent_call", spec.call_id, spec.call_version)
        if call is None:
            raise StateConflict("Pinned model call is unavailable")
        pinned_sources = [
            {key: item[key] for key in ("kind", "id", "version")}
            for item in call["body"].get("input_refs", [])
            if item.get("kind") == "source_copy"
        ]
        work_sources = [
            pointer for pointer in spec.input_refs if pointer.get("kind") == "source_copy"
        ]
        if type(saved_sources) is not list or sorted(
            canonical(pointer) for pointer in saved_sources
        ) != sorted(canonical(pointer) for pointer in pinned_sources):
            raise StateConflict("Saved model request differs from its pinned source copies")
        if check_work_lineage and sorted(canonical(pointer) for pointer in saved_sources) != sorted(
            canonical(pointer) for pointer in work_sources
        ):
            raise StateConflict("Work source lineage differs from the saved model request")
        usage = observed["body"].get("usage")
        if type(usage) is not dict:
            raise StateConflict("Model response receipt lacks usage accounting")
        total = usage.get("total_tokens")
        if (
            total is not None and (type(total) is not int or total < 0)
        ) or result.used_tokens != total:
            raise StateConflict("Callback usage differs from the saved provider receipt")
        return observed

    @staticmethod
    def _output_usage_tx(
        tx: Transaction, spec: WorkSpec, result: WorkResult | None,
        model_receipt: dict | None = None,
    ) -> int | None:
        """Charge exact saved completion usage for newly output-bound model work."""
        if spec.output_reservation_tokens is None:
            if result is not None and result.used_output_tokens is not None:
                raise StateConflict("Legacy work has no output reservation")
            return None
        receipt = model_receipt
        if receipt is None and spec.handler_id == "mission-figure" and result is not None:
            pointers = [pointer for pointer in result.output_refs
                        if isinstance(pointer, dict)
                        and pointer.get("kind") == "figure_response_receipt"]
            if len(pointers) == 1:
                receipt = require_ref(tx, spec.mission_id, pointers[0])
                body = receipt["body"]
                intent = require_ref(tx, spec.mission_id, body.get("intent_ref"))
                if (body.get("schema") != "ora.figure_response_receipt.v1"
                        or intent["kind"] != "figure_request_intent"
                        or intent["body"].get("operation_id") != spec.work_id
                        or body.get("operation_id") != spec.work_id
                        or body.get("request_sha256") != intent["body"].get("request_sha256")
                        or any(body.get(key) != value or intent["body"].get(key) != value
                               for key, value in (("mission_id", spec.mission_id),
                                                  ("run_id", spec.run_id),
                                                  ("actor_id", spec.actor_id),
                                                  ("task_id", spec.proposal_ref["id"])))):
                    raise StateConflict("Figure completion usage lacks exact work lineage")
            elif pointers:
                raise StateConflict("Figure work needs one exact response receipt")
        if receipt is not None:
            usage = receipt["body"].get("usage")
            count = usage.get("completion_tokens") if type(usage) is dict else None
            total = usage.get("total_tokens") if type(usage) is dict else None
            if (count is not None and (type(count) is not int or count < 0)
                    or result is not None and result.used_tokens != total
                    or result is not None and result.used_output_tokens is not None
                    and result.used_output_tokens != count):
                raise StateConflict("Completion usage differs from exact provider receipt")
            return count
        if result is not None and result.used_output_tokens is not None:
            if (spec.handler_id == "mission-figure"
                    and result.used_output_tokens == 0 and result.used_tokens == 0):
                return 0  # A locally completed no-provider figure branch.
            raise StateConflict("Output usage needs an exact saved response receipt")
        return None

    @staticmethod
    def _saved_model_receipt_tx(tx: Transaction, spec: WorkSpec) -> dict | None:
        if spec.kind != "model" or not spec.call_id:
            return None
        receipt = tx.get(
            "model_response_receipt",
            f"model-response:model-intent:{spec.call_id}:{spec.call_version}",
        )
        if receipt is None:
            return None
        pointer = ref(receipt)
        usage = receipt["body"].get("usage")
        probe = WorkResult(
            output_refs=(pointer,),
            used_tokens=usage.get("total_tokens") if type(usage) is dict else None,
        )
        ConcurrentExecutor._model_receipt_tx(tx, spec, probe, check_work_lineage=False)
        return receipt

    @staticmethod
    def _model_receipt_effect(receipt: dict) -> str:
        """Classify an exact receipt without assuming every capture ended a call."""
        body = receipt["body"]
        if (
            body.get("status") == "failed"
            and body.get("error_kind") == "http_error"
            and body.get("http_status") == 429
        ):
            return "known_rejection"
        if body.get("status") == "failed" and body.get("error_kind") == "credential_unavailable":
            return "no_request"
        digest = body.get("response_sha256")
        total = body.get("usage", {}).get("total_tokens")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or not isinstance(body.get("returned_model"), str)
            or type(total) is not int
            or total < 0
        ):
            return "unverified"
        status, finish, error = (
            body.get("status"),
            body.get("finish_reason"),
            body.get("error_kind"),
        )
        if status == "complete":
            return "known" if finish == "stop" and error is None else "unverified"
        if status == "tool_requested":
            return "known" if finish == "tool_calls" and error is None else "unverified"
        if status == "partial":
            return (
                "known"
                if (
                    (finish == "length" and error is None)
                    or (finish == "stop" and error == "invalid_final_schema")
                )
                else "unverified"
            )
        if (
            status == "failed"
            and finish in {"stop", "tool_calls", "length"}
            and error
            in {"invalid_tool_calls", "unsupported_parallel_tool_calls", "unexpected_tool_call"}
        ):
            return "known"
        return "unverified"

    def _cancelled_saved_model_tx(
        self, tx: Transaction, spec: WorkSpec,
    ) -> tuple[dict, dict, dict, int] | None:
        """Find one captured response whose cancelled work and dispatch still match."""
        work = tx.get(self.KIND, self._work_record_id(spec))
        cap = tx.get("capacity_operation", self._capacity_id(spec))
        run = tx.get("mission_run", spec.run_id)
        task = tx.get("board_proposal", spec.proposal_ref["id"])
        if not all((work, cap, run, task)):
            return None
        body = cap["body"]
        cancelled = run["body"].get("status") == "cancelled" or (
            task["body"].get("status") == "cancelled"
            and body.get("cancel_requested") is True
        )
        attempts = body.get("attempts")
        if (
            not cancelled
            or run["body"].get("mission_id") != spec.mission_id
            or task["body"].get("mission_id") != spec.mission_id
            or work["body"].get("spec") != spec.intent()
            or work["body"].get("phase") not in {"pending", "result_unaccepted"}
            or body.get("phase") not in {"dispatched", "uncertain"}
            or body.get("reservation") is not True
            or any(body.get(key) != value for key, value in (
                ("mission_id", spec.mission_id), ("run_id", spec.run_id),
                ("task_id", spec.proposal_ref["id"]), ("kind", "model"),
                ("attempt_id", spec.attempt_id), ("call_id", spec.call_id),
                ("budget_version", spec.configuration_ref["id"]),
            ))
            or tuple(body.get("quota_scopes", ())) != spec.quota_scopes
            or not isinstance(attempts, list) or not attempts
            or attempts[-1].get("status") not in {"dispatched", "uncertain"}
            or attempts[-1].get("usage_known") is not False
        ):
            return None
        try:
            receipt = self._saved_model_receipt_tx(tx, spec)
        except (StateConflict, StateError, KeyError, TypeError, ValueError):
            return None
        if receipt is None or self._model_receipt_effect(receipt) != "known":
            return None
        intent_id = f"model-intent:{spec.call_id}:{spec.call_version}"
        intent = tx.get("model_request_intent", intent_id)
        marker = tx.get("model_dispatch_attempt", f"model-dispatch:{intent_id}")
        call = tx.get("agent_call", spec.call_id, spec.call_version)
        if not all((intent, marker, call)):
            return None
        binding_version = run["body"].get("agent_model_binding_version")
        if binding_version is None and spec.output_reservation_tokens is None:
            expected_scopes = (intent["body"].get("quota_domain"),)
        elif binding_version == 1 and spec.output_reservation_tokens is not None:
            config = tx.get(**spec.configuration_ref)
            model = call["body"].get("model_id")
            if (config is None or config["body"].get("model_id") != model
                    or type(model) is not str):
                return None
            try:
                request_body = json.loads(self.store.read_blob(
                    intent["body"]["blob"]["sha256"]))
                expected_scopes = (model_quota_scope(intent["body"]["quota_domain"], model),)
            except (KeyError, TypeError, ValueError, OSError):
                return None
            if (request_body.get("model") != model
                    or request_body.get("max_completion_tokens") !=
                    spec.output_reservation_tokens):
                return None
        else:
            return None
        call_ref = {"kind": "agent_call", "id": spec.call_id,
                    "version": spec.call_version}
        intent_body, marker_body, response = (
            intent["body"], marker["body"], receipt["body"]
        )
        request_sha = intent_body.get("request_sha256")
        total = response.get("usage", {}).get("total_tokens")
        if (
            type(total) is not int or total < 0
            or not isinstance(request_sha, str) or not request_sha
            or (intent_body.get("blob") or {}).get("sha256") != request_sha
            or any(intent_body.get(key) != value for key, value in (
                ("mission_id", spec.mission_id), ("task_id", spec.proposal_ref["id"]),
                ("instance_id", spec.actor_id), ("attempt_id", spec.attempt_id),
                ("call_ref", call_ref), ("configuration_ref", spec.configuration_ref),
            ))
            or tuple(intent_body.get("source_refs", ())) != spec.input_refs
            or any(call["body"].get(key) != value for key, value in (
                ("mission_id", spec.mission_id), ("task_id", spec.proposal_ref["id"]),
                ("instance_id", spec.actor_id), ("attempt_id", spec.attempt_id),
                ("configuration_id", spec.configuration_ref["id"]),
            ))
            or marker_body.get("schema") != "ora.model_dispatch_attempt.v1"
            or marker_body.get("status") != "captured"
            or any(marker_body.get(key) != value for key, value in (
                ("mission_id", spec.mission_id), ("intent_ref", ref(intent)),
                ("call_ref", call_ref), ("request_sha256", request_sha),
                ("receipt_ref", ref(receipt)),
                ("credential_profile", intent_body.get("credential_profile")),
                ("quota_domain", intent_body.get("quota_domain")),
            ))
            or any(response.get(key) != value for key, value in (
                ("mission_id", spec.mission_id), ("task_id", spec.proposal_ref["id"]),
                ("attempt_id", spec.attempt_id),
                ("credential_profile", intent_body.get("credential_profile")),
                ("quota_domain", intent_body.get("quota_domain")),
            ))
            or spec.quota_scopes != expected_scopes
            or (body.get("request_token_estimate") or {}).get("intent_ref") not in (None, ref(intent))
            or (body.get("request_token_estimate") or {}).get("request_sha256") not in (None, request_sha)
        ):
            return None
        if work["body"].get("result_ref") is not None:
            prior = tx.get(**work["body"]["result_ref"])
            if (
                prior is None or prior["kind"] != "executor_unaccepted_result"
                or prior["body"].get("observed_receipt_ref") != ref(receipt)
                or prior["body"].get("external_effect") != "known"
                or prior["body"].get("capacity_reconciled") is True
            ):
                return None
        return work, cap, receipt, total

    def reconcile_cancelled_saved_model_responses(self, run_id: str) -> int:
        """Account for exact captured cancelled responses without accepting their work."""
        run = self.store.get("mission_run", run_id)
        if run is None:
            return 0
        reconciled = 0
        for work in self._work(run["body"]["mission_id"]):
            spec = self._spec_from(work)
            if (
                spec.run_id != run_id or spec.kind != "model" or not spec.call_id
                or work["body"].get("phase") not in {"pending", "result_unaccepted"}
            ):
                continue
            db = self.store._connect()
            try:
                candidate = self._cancelled_saved_model_tx(Transaction(self.store, db), spec)
            finally:
                db.close()
            if candidate is None:
                continue

            def save(tx: Transaction) -> dict:
                exact = self._cancelled_saved_model_tx(tx, spec)
                if exact is None:
                    return {"reconciled": False}
                current_work, current_cap, receipt, total = exact
                used_output_tokens = self._output_usage_tx(
                    tx, spec, WorkResult(used_tokens=total), receipt,
                )
                cap_body = current_cap["body"]
                generation = cap_body["generation"]
                observation_id = _id(
                    "executor-unaccepted:", [spec.mission_id, spec.work_id, generation]
                )
                prior_ref = current_work["body"].get("result_ref")
                prior = tx.get(**prior_ref) if prior_ref else None
                if prior is not None:
                    observation_id = prior["id"]
                    observation_body = {**prior["body"], "capacity_reconciled": True}
                    if used_output_tokens is not None:
                        observation_body["used_output_tokens"] = used_output_tokens
                    observation = tx.put(
                        "executor_unaccepted_result", observation_id, observation_body,
                        expected_version=prior["version"],
                    )
                else:
                    observation_body = {
                        "mission_id": spec.mission_id, "work_id": spec.work_id,
                        "proposal_ref": spec.proposal_ref,
                        "configuration_ref": spec.configuration_ref,
                        "input_refs": list(spec.input_refs),
                        "handler_id": spec.handler_id,
                        "handler_version": spec.handler_version,
                        "capacity_operation_id": self._capacity_id(spec),
                        "capacity_generation": generation,
                        "reason_code": "saved_response_after_cancel",
                        "result": None, "result_sha256": None,
                        "observed_receipt_ref": ref(receipt),
                        "external_effect": "known", "used_tokens": total,
                        "cached_tokens": 0, "capacity_reconciled": True,
                        "created_at": self.store.clock(),
                    }
                    if used_output_tokens is not None:
                        observation_body["used_output_tokens"] = used_output_tokens
                    observation = tx.put("executor_unaccepted_result", observation_id,
                                         observation_body)
                now = self.store.clock()
                claimed = tx.put("capacity_operation", current_cap["id"], {
                    **cap_body, "phase": "uncertain", "owner": self.owner,
                    "generation": generation + 1,
                    "lease_until": now + self.lease_seconds,
                    "local_active": False, "external_active": True,
                }, expected_version=current_cap["version"])
                self.capacity.settle_known_uncertain_tx(
                    tx, self._capacity_id(spec), self.owner,
                    claimed["body"]["generation"], outcome="known_unaccepted",
                    output_ref=observation_id, used_tokens=total,
                    used_output_tokens=used_output_tokens,
                )
                tx.put(self.KIND, current_work["id"], {
                    **current_work["body"], "phase": "result_unaccepted",
                    "result_ref": ref(observation),
                }, expected_version=current_work["version"])
                tx.emit(spec.mission_id, "executor_result_unaccepted", {
                    "work_ref": ref(tx.get(self.KIND, current_work["id"])),
                    "observation_ref": ref(observation),
                    "external_effect": "known", "capacity_reconciled": True,
                })
                return {"reconciled": True}

            result = self.store.transact(
                _id("executor-cancelled-response:", [spec.mission_id, spec.work_id, uuid.uuid4().hex]),
                {"run_id": run_id, "work_id": spec.work_id}, save,
                mission_id=spec.mission_id,
            )
            reconciled += bool(result["reconciled"])
        return reconciled

    def _mark_external_unknown(self, spec: WorkSpec, generation: int) -> None:
        try:
            self.capacity.timeout(self._capacity_id(spec), self.owner, generation)
        except (StateError, StateConflict):
            self.capacity.expire()

    def _record_runtime_segment(self, spec: WorkSpec, generation: int, fence: dict) -> dict:
        """Pin this dispatch's asyncio bounds before the callback can run.

        The capacity dispatch marker is saved first. An interrupted metadata
        write therefore cannot be mistaken for a completed callback; older work
        without this field remains unknown rather than acquiring today's limits.
        """
        descriptor = {
            "schema": "ora.executor_runtime_segment.v1",
            "runtime": "custom_asyncio",
            "capacity_operation_id": self._capacity_id(spec),
            "capacity_generation": generation,
            "attempt_id": spec.attempt_id,
            "executor_lease_seconds": self.lease_seconds,
            "executor_callback_timeout_seconds": None,
            "executor_callback_timeout_applicability": "none_configured",
            "sdk_step_limit": None,
            "sdk_step_limit_applicability": "not_applicable",
            "sdk_recursion_limit": None,
            "sdk_recursion_limit_applicability": "not_applicable",
        }
        work_id = self._work_record_id(spec)

        def save(tx: Transaction) -> dict:
            capacity = self.capacity._owned(
                tx, self._capacity_id(spec), self.owner, generation, self.store.clock()
            )
            work = tx.get(self.KIND, work_id)
            if (
                capacity["body"].get("phase") != "dispatched"
                or capacity["body"].get("lease_until") is None
                or not capacity["body"].get("attempts")
                or capacity["body"]["attempts"][-1].get("status") != "dispatched"
                or work is None
                or work["body"].get("spec") != spec.intent()
                or work["body"].get("phase") != "pending"
            ):
                raise StateConflict("Runtime segment changed before callback")
            segments = work["body"].get("runtime_segments", [])
            if any(item["capacity_generation"] == generation for item in segments):
                raise StateConflict("Runtime segment generation was already recorded")
            updated = tx.put(
                self.KIND,
                work_id,
                {
                    **work["body"],
                    "runtime_segments": [
                        *segments,
                        {
                            **descriptor,
                            "capacity_attempt_number": len(capacity["body"]["attempts"]),
                            "capacity_dispatch_ref": ref(capacity),
                            "recorded_at": self.store.now(),
                        },
                    ],
                },
                expected_version=work["version"],
            )
            return ref(updated)

        return self.store.transact(
            _id("executor-runtime-segment:", [spec.mission_id, spec.work_id, generation]),
            descriptor,
            save,
            mission_id=spec.mission_id,
            fence=fence,
        )

    def supersede_uncertain_model_tx(
        self, tx: Transaction, spec: WorkSpec, *, recovery_ref: dict
    ) -> dict:
        """Fence a lost local-function model reply without claiming a known outcome.

        The mission recovery helper verifies the exact prepared request before
        calling this inside its receipt transaction. Only the local permit is
        released: unknown usage stays conservatively charged for its quota window,
        and an old response can be retained but cannot accept work under its lease.
        """
        if (
            spec.kind != "model"
            or not spec.call_id
            or (spec.handler_id, spec.handler_version) != ("mission-model", "1")
        ):
            raise StateError("Only an uncertain local-function model response can be superseded")
        self._validate_tx(tx, spec)
        work = tx.get(self.KIND, self._work_record_id(spec))
        recovery = require_ref(tx, spec.mission_id, recovery_ref)
        if (
            work is None
            or work["body"]["spec"] != spec.intent()
            or work["body"].get("phase") != "pending"
            or work["body"].get("result_ref") is not None
            or recovery["kind"] != "model_response_lost"
            or recovery["body"].get("work_ref") != ref(work)
            or recovery["body"].get("configuration_ref") != spec.configuration_ref
            or recovery["body"].get("call_ref")
            != {
                "kind": "agent_call",
                "id": spec.call_id,
                "version": spec.call_version,
            }
        ):
            raise StateConflict("Model recovery no longer names this exact unresolved work")
        intent_id = f"model-intent:{spec.call_id}:{spec.call_version}"
        if (
            tx.get("model_response_receipt", f"model-response:{intent_id}")
            or tx.get("board_outcome", _id("executor-outcome:", [spec.mission_id, spec.work_id]))
            or tx.get(
                "executor_artifact", _id("executor-artifact:", [spec.mission_id, spec.work_id])
            )
        ):
            raise StateConflict("A captured or accepted result needs result reconciliation")
        cap_id = self._capacity_id(spec)
        cap = tx.get("capacity_operation", cap_id)
        now = self.store.clock()
        if (
            cap is None
            or cap["body"].get("phase") != "uncertain"
            or cap["body"].get("kind") != "model"
            or cap["body"].get("call_id") != spec.call_id
            or cap["body"].get("reservation") is not True
            or cap["body"].get("cancel_requested")
            or cap["body"].get("lease_until") is not None
            and cap["body"]["lease_until"] > now
        ):
            raise StateConflict("Unknown model capacity changed or has a reconciliation owner")
        body = cap["body"]
        attempts = body.get("attempts") or []
        if (
            not attempts
            or attempts[-1].get("status") != "dispatched"
            or attempts[-1].get("usage_known") is not False
        ):
            raise StateConflict("Model attempt no longer has unknown dispatched usage")

        # Recover the exact original board claim from the saved dispatch generation,
        # not from whichever peer may currently hold the same proposal.
        rows = tx.db.execute(
            "SELECT body FROM records WHERE kind='capacity_operation' AND id=? "
            "ORDER BY version DESC",
            (cap_id,),
        ).fetchall()
        dispatched = next(
            (
                record
                for row in rows
                if (record := json.loads(row["body"])).get("phase") == "dispatched"
            ),
            None,
        )
        if dispatched is None:
            raise StateError("The model dispatch generation is unavailable")
        claim_operation = _id(
            "executor-claim:", [spec.mission_id, spec.work_id, dispatched["generation"]]
        )
        row = tx.db.execute(
            "SELECT result FROM operations WHERE id=?", (claim_operation,)
        ).fetchone()
        claim = json.loads(row["result"]) if row else {}
        fence = claim.get("fence") or {}
        if (
            fence.get("mission_id") != spec.mission_id
            or fence.get("task_id") != spec.proposal_ref["id"]
            or fence.get("owner") != spec.actor_id
            or type(fence.get("generation")) is not int
        ):
            raise StateError("The original model work claim is unavailable")
        lease = tx.db.execute(
            "SELECT * FROM leases WHERE mission_id=? AND task_id=?",
            (spec.mission_id, spec.proposal_ref["id"]),
        ).fetchone()
        if lease and lease["generation"] < fence["generation"]:
            raise StateConflict("Board claim generation moved behind the dispatched work")
        if lease and lease["generation"] == fence["generation"] and lease["owner"] == spec.actor_id:
            self.board._revoke_claim_tx(tx, spec.mission_id, spec.proposal_ref["id"])
        updated_cap = tx.put(
            "capacity_operation",
            cap_id,
            {
                **body,
                "phase": "model_response_lost",
                "reservation": False,
                "local_active": False,
                "external_active": True,
                "external_outcome": "unknown",
                "owner": None,
                "lease_until": None,
                "wake_at": None,
                "generation": body["generation"] + 1,
                "recovery_ref": recovery_ref,
                "diagnostic": "model_response_lost_superseded",
                "attempts": [
                    *attempts[:-1],
                    {
                        **attempts[-1],
                        "status": "superseded_unknown",
                        "usage_known": False,
                        "cached_tokens": None,
                        "locally_superseded_at": now,
                    },
                ],
            },
            expected_version=cap["version"],
        )
        updated_work = tx.put(
            self.KIND,
            work["id"],
            {
                **work["body"],
                "phase": "model_response_lost",
                "recovery_ref": recovery_ref,
                "superseded_claim_ref": claim.get("claim_ref"),
            },
            expected_version=work["version"],
        )
        tx.emit(
            spec.mission_id,
            "executor_model_response_superseded",
            {
                "work_ref": ref(updated_work),
                "capacity_ref": ref(updated_cap),
                "recovery_ref": recovery_ref,
                "remote_outcome": "unknown",
            },
        )
        return {"work_ref": ref(updated_work), "capacity_ref": ref(updated_cap)}

    def _record_unaccepted(
        self, spec: WorkSpec, generation: int, result: WorkResult | None, reason_code: str,
        *, recovered_uncertain: bool = False,
    ) -> dict | None:
        """Save a known callback/receipt without claiming board acceptance.

        Only the current capacity owner may release its reservation. An old
        callback can still preserve its observation for later reconciliation.
        """
        result_data = result.intent() if result else None
        observation_id = _id("executor-unaccepted:", [spec.mission_id, spec.work_id, generation])
        request = {
            "spec": spec.intent(),
            "generation": generation,
            "result": result_data,
            "reason_code": reason_code,
        }

        def save(tx: Transaction) -> dict:
            work = tx.get(self.KIND, self._work_record_id(spec))
            if work is None:
                raise StateConflict("Work intent vanished before result observation")
            if work["body"]["phase"] == "completed":
                return {"status": "completed"}
            if work["body"]["phase"] == "result_unaccepted" and work["body"].get("result_ref"):
                saved = tx.get(**work["body"]["result_ref"])
                if saved is not None and saved["body"].get("capacity_reconciled") is True:
                    return {
                        "status": "result_unaccepted",
                        "observation_ref": ref(saved),
                        "capacity_reconciled": True,
                    }
            prior = tx.get("executor_unaccepted_result", observation_id)
            if prior is not None:
                return {
                    "status": "result_unaccepted",
                    "observation_ref": ref(prior),
                    "capacity_reconciled": prior["body"]["capacity_reconciled"],
                }
            receipt = None
            if spec.kind == "model" and spec.call_id:
                try:
                    if result is not None:
                        receipt = self._model_receipt_tx(tx, spec, result)
                except (StateConflict, StateError, KeyError, TypeError):
                    receipt = None
                if receipt is None:
                    try:
                        receipt = self._saved_model_receipt_tx(tx, spec)
                    except (StateConflict, StateError, KeyError, TypeError):
                        receipt = None
            if spec.kind == "model" and spec.call_id:
                external_effect = self._model_receipt_effect(receipt) if receipt else "unverified"
                known = external_effect != "unverified"
            else:
                known = result is not None
                external_effect = "known" if known else "unverified"
            if not known and result is None:
                return {"status": "uncertain"}
            usage = receipt["body"].get("usage", {}) if receipt else {}
            used_tokens = (
                0
                if external_effect == "no_request"
                else usage.get("total_tokens")
                if receipt
                else result.used_tokens
                if result is not None
                else None
            )
            if used_tokens is not None and (type(used_tokens) is not int or used_tokens < 0):
                known = False
                used_tokens = None
            cached_tokens = (
                result.cached_tokens
                if result is not None
                and known
                and (receipt is None or result.used_tokens == used_tokens)
                else 0
            )
            if used_tokens is None:
                cached_tokens = 0
            if (
                type(cached_tokens) is not int
                or cached_tokens < 0
                or (used_tokens is not None and cached_tokens > used_tokens)
            ):
                cached_tokens = 0
            try:
                used_output_tokens = self._output_usage_tx(tx, spec, result, receipt)
            except (StateConflict, StateError, KeyError, TypeError):
                used_output_tokens = None  # Preserve the output reservation.
            cap_record = tx.get("capacity_operation", self._capacity_id(spec))
            cap_body = cap_record["body"] if cap_record else {}
            current_owner = (
                cap_body.get("phase") == ("uncertain" if recovered_uncertain else "dispatched")
                and cap_body.get("owner") == self.owner
                and cap_body.get("generation") == generation
                and cap_body.get("lease_until", 0) > self.store.clock()
            )
            reconciled = bool(known and current_owner)
            observation_body = {
                    "mission_id": spec.mission_id,
                    "work_id": spec.work_id,
                    "proposal_ref": spec.proposal_ref,
                    "configuration_ref": spec.configuration_ref,
                    "input_refs": list(spec.input_refs),
                    "handler_id": spec.handler_id,
                    "handler_version": spec.handler_version,
                    "capacity_operation_id": self._capacity_id(spec),
                    "capacity_generation": generation,
                    "reason_code": reason_code,
                    "result": result_data,
                    "result_sha256": hashlib.sha256(canonical(result_data).encode()).hexdigest()
                    if result_data is not None
                    else None,
                    "observed_receipt_ref": ref(receipt) if receipt else None,
                    "external_effect": external_effect,
                    "used_tokens": used_tokens,
                    "cached_tokens": cached_tokens,
                    "capacity_reconciled": reconciled,
                    "created_at": self.store.clock(),
                }
            if used_output_tokens is not None:
                observation_body["used_output_tokens"] = used_output_tokens
            observation = tx.put(
                "executor_unaccepted_result",
                observation_id,
                observation_body,
            )
            observation_ref = ref(observation)
            self.traces.append_tx(
                tx,
                _id("executor-unaccepted-event:", [spec.mission_id, spec.work_id, generation]),
                context=TraceContext(
                    spec.mission_id,
                    spec.run_id,
                    spec.proposal_ref["id"],
                    spec.attempt_id,
                    spec.actor_id,
                    self._capacity_id(spec),
                    call_id=spec.call_id or None,
                    call_version=spec.call_version,
                    configuration_ref=spec.configuration_ref,
                ),
                category=spec.kind,
                status="result_unaccepted",
                action="Record unaccepted callback observation",
                summary="A callback or saved model receipt was observed, but board acceptance did not complete.",
                inputs=[spec.proposal_ref],
                outputs=[observation_ref],
                proof="recorded_local_event",
            )
            if reconciled:
                if recovered_uncertain:
                    self.capacity.settle_known_uncertain_tx(
                        tx, self._capacity_id(spec), self.owner, generation,
                        outcome="known_unaccepted", output_ref=observation_id,
                        used_tokens=used_tokens, cached_tokens=cached_tokens,
                        used_output_tokens=used_output_tokens,
                    )
                else:
                    self.capacity.record_unaccepted_tx(
                        tx, self._capacity_id(spec), self.owner, generation,
                        used_tokens=used_tokens, cached_tokens=cached_tokens,
                        used_output_tokens=used_output_tokens,
                        output_ref=observation_id,
                    )
            updated_work = tx.put(
                self.KIND,
                self._work_record_id(spec),
                {**work["body"], "phase": "result_unaccepted", "result_ref": observation_ref},
                expected_version=work["version"],
            )
            tx.emit(
                spec.mission_id,
                "executor_result_unaccepted",
                {
                    "work_ref": ref(updated_work),
                    "observation_ref": observation_ref,
                    "external_effect": external_effect,
                    "capacity_reconciled": reconciled,
                },
            )
            return {
                "status": "result_unaccepted",
                "observation_ref": observation_ref,
                "capacity_reconciled": reconciled,
            }

        saved = self.store.transact(
            _id(
                "executor-observe:",
                [
                    spec.mission_id,
                    spec.work_id,
                    generation,
                    hashlib.sha256(canonical(request).encode()).hexdigest(),
                ],
            ),
            request,
            save,
            mission_id=spec.mission_id,
        )
        if saved["status"] == "result_unaccepted" and not saved["capacity_reconciled"]:
            self._mark_external_unknown(spec, generation)
        return saved

    def _observe_or_unknown(
        self,
        spec: WorkSpec,
        generation: int,
        fence: dict,
        result: WorkResult | None,
        reason_code: str,
    ) -> dict:
        try:
            observed = self._record_unaccepted(spec, generation, result, reason_code)
        except Exception:
            observed = None
            try:
                work = self.store.get(self.KIND, self._work_record_id(spec))
                if work is not None and work["body"]["phase"] == "completed":
                    observed = {"status": "completed"}
                elif work is not None and work["body"]["phase"] == "result_unaccepted":
                    saved = self.store.get(**work["body"]["result_ref"])
                    if saved is not None:
                        observed = {
                            "status": "result_unaccepted",
                            "observation_ref": ref(saved),
                            "capacity_reconciled": saved["body"]["capacity_reconciled"],
                        }
            except Exception:
                pass
        if (
            observed is not None
            and observed["status"] == "result_unaccepted"
            and observed["capacity_reconciled"]
        ):
            try:
                self._release_board(spec, fence)
            except (StateError, StateConflict):
                pass  # Another owner or revised proposal has already superseded this fence.
        if observed is not None and observed["status"] != "uncertain":
            return {"work_id": spec.work_id, **observed}
        self._mark_external_unknown(spec, generation)
        return {"work_id": spec.work_id, "status": "uncertain"}

    @staticmethod
    def _trace_call_binding(tx: Transaction, spec: WorkSpec) -> tuple[str | None, int | None]:
        """Pin an auxiliary figure trace to its selecting call without changing usage accounting."""
        if spec.kind != "model" or spec.handler_id != "mission-figure":
            return spec.call_id or None, spec.call_version
        attempt = tx.get("agent_attempt", spec.attempt_id)
        call_ref = attempt["body"].get("call_ref") if attempt else None
        call = tx.get(**call_ref) if isinstance(call_ref, dict) else None
        if (attempt is None or call is None or call_ref != ref(call)
                or any(attempt["body"].get(key) != value for key, value in (
                    ("mission_id", spec.mission_id), ("run_id", spec.run_id),
                    ("task_id", spec.proposal_ref["id"]), ("agentId", spec.actor_id)))
                or any(call["body"].get(key) != value for key, value in (
                    ("mission_id", spec.mission_id), ("task_id", spec.proposal_ref["id"]),
                    ("instance_id", spec.actor_id), ("attempt_id", spec.attempt_id)))
                or any(not any(
                    {key: item.get(key) for key in ("kind", "id", "version")} == pointer
                    and item.get("sha256") == content_hash(tx.get(**pointer)["body"])
                    for item in call["body"].get("input_refs", [])
                ) for pointer in spec.input_refs)):
            raise StateError("Figure trace lost its exact selecting model call")
        return call_ref["id"], call_ref["version"]

    def _accept(
        self, spec: WorkSpec, cap: dict, fence: dict, result: WorkResult, *,
        recovered_uncertain: bool = False,
        accounted_observation_ref: dict | None = None,
        validate_current_tx: Callable[[Transaction], None] | None = None,
    ) -> dict:
        result_data = result.intent()
        result_hash = hashlib.sha256(canonical(result_data).encode()).hexdigest()
        artifact_id = _id("executor-artifact:", [spec.mission_id, spec.work_id])
        receipt_id = _id("executor-receipt:", [spec.mission_id, spec.work_id])
        work_intent = spec.intent()
        related_request = {
            "work_id": spec.work_id,
            "proposal_ref": spec.proposal_ref,
            "configuration_ref": spec.configuration_ref,
            "input_refs": list(spec.input_refs),
            "handler_id": spec.handler_id,
            "handler_version": spec.handler_version,
            "work_sha256": hashlib.sha256(canonical(work_intent).encode()).hexdigest(),
            "result_sha256": result_hash,
        }

        def save_related(tx: Transaction) -> list[dict]:
            self._validate_tx(tx, spec)
            if accounted_observation_ref is not None:
                work = tx.get(self.KIND, self._work_record_id(spec))
                capacity = tx.get("capacity_operation", self._capacity_id(spec))
                observation = tx.get(**accounted_observation_ref)
                if (
                    work is None or work["body"].get("phase") != "result_unaccepted"
                    or work["body"].get("result_ref") != accounted_observation_ref
                    or capacity is None or capacity["body"].get("phase") != "known_unaccepted"
                    or capacity["body"].get("cancel_requested") is True
                    or capacity["body"].get("output_ref") != accounted_observation_ref["id"]
                    or observation is None or observation["kind"] != "executor_unaccepted_result"
                    or observation["body"].get("observed_receipt_ref") != result.output_refs[0]
                    or observation["body"].get("external_effect") != "known"
                    or observation["body"].get("capacity_reconciled") is not True
                    or observation["body"].get("used_tokens") != result.used_tokens
                ):
                    raise StateConflict("Captured model response is no longer unaccepted work")
            if validate_current_tx is not None:
                validate_current_tx(tx)
            if self.validate_output_tx is not None:
                self.validate_output_tx(tx, spec, result)
            model_receipt = self._model_receipt_tx(tx, spec, result)
            if model_receipt is not None and (
                model_receipt["body"].get("status") not in {"complete", "tool_requested"}
                or self._model_receipt_effect(model_receipt) != "known"
            ):
                raise StateConflict("Callback completion differs from saved model outcome")
            used_output_tokens = self._output_usage_tx(tx, spec, result, model_receipt)
            capacity_record = tx.get("capacity_operation", self._capacity_id(spec))
            capacity_body = capacity_record["body"]
            now = self.store.clock()
            timing = {
                "timing_basis": "store_clock",
                "elapsed_seconds": max(0, now - capacity_body["submitted_at"]),
                "queue_wait_seconds": capacity_body["queue_wait_seconds"],
                "quota_wait_seconds": capacity_body["quota_wait_seconds"],
                "provider_wait_seconds": capacity_body["provider_wait_seconds"],
                "retry_wait_seconds": capacity_body["retry_wait_seconds"],
                "active_seconds": capacity_body["active_seconds"]
                + (0 if accounted_observation_ref is not None else
                   max(0, now - capacity_body["attempts"][-1]["at"])),
                "peer_wait": "not_measured_by_executor",
            }
            artifact = tx.put(
                "executor_artifact",
                artifact_id,
                {
                    "mission_id": spec.mission_id,
                    "work_id": spec.work_id,
                    "actor_id": spec.actor_id,
                    "configuration_ref": spec.configuration_ref,
                    "input_refs": list(spec.input_refs),
                    "output_refs": list(result.output_refs),
                    "handler_id": spec.handler_id,
                    "handler_version": spec.handler_version,
                    "payload": result_data["payload"],
                    "result_sha256": result_hash,
                    "proof": (
                        "recovered_saved_callback_effect"
                        if recovered_uncertain else "recorded_callback_result"
                    ),
                },
            )
            for pointer in result.output_refs:
                source = require_ref(tx, spec.mission_id, pointer)
                tx.link(artifact, source, "derived_from")
            receipt_body = {
                    "mission_id": spec.mission_id,
                    "work_id": spec.work_id,
                    "artifact_ref": ref(artifact),
                    "capacity_operation_id": self._capacity_id(spec),
                    "used_tokens": result.used_tokens,
                    "cached_tokens": result.cached_tokens,
                    "result_sha256": result_hash,
                    "handler_version": spec.handler_version,
                    "timing": timing,
                }
            if used_output_tokens is not None:
                receipt_body["used_output_tokens"] = used_output_tokens
            receipt = tx.put(
                "executor_receipt",
                receipt_id,
                receipt_body,
            )
            pointers = [ref(artifact), ref(receipt)]
            for index, message in enumerate(result.messages):
                if (
                    type(message) is not dict
                    or set(message) - {"recipient_id", "payload", "correlation_id", "evidence_refs"}
                    or not {"recipient_id", "payload"} <= set(message)
                ):
                    raise StateError("Callback message needs recipient and payload")
                sent = self.mailbox.send_message_tx(
                    tx,
                    mission_id=spec.mission_id,
                    message_id=_id("executor-message:", [spec.mission_id, spec.work_id, index]),
                    sender_id=spec.actor_id,
                    recipient_id=message["recipient_id"],
                    correlation_id=message.get("correlation_id", spec.proposal_ref["id"]),
                    payload=message["payload"],
                    task_ref=spec.proposal_ref,
                    evidence_refs=message.get("evidence_refs", []),
                )
                pointers.append(sent["message_ref"])
            trace_call_id, trace_call_version = self._trace_call_binding(tx, spec)
            trace = self.traces.append_tx(
                tx,
                _id("executor-event:", [spec.mission_id, spec.work_id]),
                context=TraceContext(
                    spec.mission_id,
                    spec.run_id,
                    spec.proposal_ref["id"],
                    spec.attempt_id,
                    spec.actor_id,
                    self._capacity_id(spec),
                    call_id=trace_call_id,
                    call_version=trace_call_version,
                    configuration_ref=spec.configuration_ref,
                ),
                category=spec.kind,
                status="completed",
                action="Execute peer-selected work",
                summary=(
                    "A saved callback effect was recovered and accepted under a new fence."
                    if recovered_uncertain else
                    "The registered callback returned and its local result was accepted."
                ),
                inputs=list(spec.input_refs),
                outputs=[ref(artifact)],
                timing=timing,
                proof=(
                    "recovered_saved_callback_effect"
                    if recovered_uncertain else "recorded_local_callback"
                ),
            )
            pointers.append(trace)
            if accounted_observation_ref is not None:
                pass  # Its known provider usage was settled with the unaccepted observation.
            elif recovered_uncertain:
                self.capacity.settle_known_uncertain_tx(
                    tx, self._capacity_id(spec), self.owner, cap["generation"],
                    outcome="completed", output_ref=artifact_id,
                    used_tokens=result.used_tokens, cached_tokens=result.cached_tokens,
                    used_output_tokens=used_output_tokens,
                )
            else:
                self.capacity.settle_tx(
                    tx,
                    self._capacity_id(spec),
                    self.owner,
                    cap["generation"],
                    used_tokens=result.used_tokens,
                    cached_tokens=result.cached_tokens,
                    used_output_tokens=used_output_tokens,
                    outcome="completed",
                    output_ref=artifact_id,
                )
            work = tx.get(self.KIND, self._work_record_id(spec))
            tx.put(
                self.KIND,
                self._work_record_id(spec),
                {
                    **work["body"],
                    "phase": "completed",
                    "result_ref": ref(artifact),
                    "receipt_ref": ref(receipt),
                },
                expected_version=work["version"],
            )
            return pointers

        return self.board.accept_result(
            _id("executor-accept-captured:" if accounted_observation_ref is not None
                else "executor-accept:", [spec.mission_id, spec.work_id]),
            mission_id=spec.mission_id,
            proposal_id=spec.proposal_ref["id"],
            actor_id=spec.actor_id,
            fence=fence,
            outcome_id=_id("executor-outcome:", [spec.mission_id, spec.work_id]),
            save_related=save_related,
            related_request=related_request,
            complete_task=result.disposition == "completed",
        )

    def accept_captured_model_response(
        self, spec: WorkSpec, response_ref: dict, observation_ref: dict, *,
        validate_current_tx: Callable[[Transaction], None],
    ) -> dict:
        """Accept one already-accounted model reply under a fresh task claim.

        The provider and callback are never invoked. The existing capacity charge
        stays attached to the unaccepted observation; board acceptance creates
        only the missing local artifact and advances the original work.
        """
        if (spec.kind, spec.handler_id, spec.handler_version) != ("model", "mission-model", "1"):
            raise StateError("Captured recovery needs pinned mission model work")
        work = self.store.get(self.KIND, self._work_record_id(spec))
        if work is None or work["body"].get("spec") != spec.intent():
            raise StateConflict("Captured model work changed")
        if work["body"].get("phase") == "completed":
            return {"status": "already_completed"}
        if (work["body"].get("phase") != "result_unaccepted"
                or work["body"].get("result_ref") != observation_ref):
            return {"status": "not_unaccepted"}
        db = self.store._connect()
        try:
            tx = Transaction(self.store, db)
            receipt = self._saved_model_receipt_tx(tx, spec)
            observation = tx.get(**observation_ref)
            cap = tx.get("capacity_operation", self._capacity_id(spec))
            run = tx.get("mission_run", spec.run_id)
            proposal = tx.get("board_proposal", spec.proposal_ref["id"])
            if (
                receipt is None or ref(receipt) != response_ref
                or self._model_receipt_effect(receipt) != "known"
                or receipt["body"].get("status") not in {"complete", "tool_requested"}
                or observation is None or observation["kind"] != "executor_unaccepted_result"
                or observation["body"].get("observed_receipt_ref") != response_ref
                or observation["body"].get("capacity_reconciled") is not True
                or cap is None or cap["body"].get("phase") != "known_unaccepted"
                or cap["body"].get("output_ref") != observation_ref["id"]
                or cap["body"].get("cancel_requested") is True
                or run is None or run["body"].get("status") == "cancelled"
                or proposal is None or ref(proposal) != spec.proposal_ref
                or proposal["body"].get("status") != "open"
            ):
                return {"status": "not_eligible"}
            validate_current_tx(tx)
        finally:
            db.close()
        current = next((item for item in self.board.open_work(spec.mission_id)
                        if item["proposal_ref"] == spec.proposal_ref), None)
        if current is None or current["current_claim"] is not None:
            return {"status": "claimed_elsewhere"}
        try:
            claim = self.board.claim(
                f"executor-captured-claim:{uuid.uuid4().hex}",
                mission_id=spec.mission_id, proposal_id=spec.proposal_ref["id"],
                actor_id=spec.actor_id, ttl=self.lease_seconds,
                expected_version=spec.proposal_ref["version"],
                invitation_id=spec.invitation_id,
            )
        except (StateConflict, StateError):
            return {"status": "claim_unavailable"}
        if claim.get("status") != "accepted":
            return {"status": "claim_unavailable"}
        fence = claim["fence"]
        result = WorkResult(
            disposition="continue_task", output_refs=(response_ref,),
            payload={"response_ref": response_ref, "status": receipt["body"]["status"]},
            used_tokens=receipt["body"]["usage"]["total_tokens"],
        )
        try:
            accepted = self._accept(
                spec, cap["body"], fence, result,
                accounted_observation_ref=observation_ref,
                validate_current_tx=validate_current_tx,
            )
        finally:
            try:
                self._release_board(spec, fence)
            except (StateError, StateConflict):
                pass
        return accepted

    def accept_saved_navigation_result(
        self, spec: WorkSpec, result: WorkResult, navigation_ref: dict,
    ) -> dict:
        """Accept one previously saved navigation after its callback was lost.

        The caller validates the original tool operation and reconstructs the
        result from its immutable navigation. This method fences the old
        executor generation; it never calls the navigation handler or HTTP.
        """
        return self._accept_saved_local_result(
            spec, result, tool_name="navigate_venue", navigation_ref=navigation_ref,
        )

    def accept_saved_inspection_result(
        self, spec: WorkSpec, result: WorkResult, navigation_ref: dict,
    ) -> dict:
        """Fence a recovered local inspection without replaying its venue fetch."""
        return self._accept_saved_local_result(
            spec, result, tool_name="inspect_navigation_document",
            navigation_ref=navigation_ref,
        )

    def accept_saved_public_document_result(
        self, spec: WorkSpec, result: WorkResult, document_ref: dict,
    ) -> dict:
        """Fence a recovered browser fetch using its retained original bytes."""
        return self._accept_saved_local_result(
            spec, result, tool_name="fetch_source", navigation_ref=document_ref,
        )

    def accept_saved_web_query_result(
        self, spec: WorkSpec, result: WorkResult, page_ref: dict,
    ) -> dict:
        """Fence one completed, saved discovery page without another provider call."""
        return self._accept_saved_local_result(
            spec, result, tool_name="web-query", navigation_ref=page_ref,
        )

    def _accept_saved_local_result(
        self, spec: WorkSpec, result: WorkResult, *, tool_name: str,
        navigation_ref: dict,
    ) -> dict:
        payload = result.payload if isinstance(result.payload, dict) else {}
        saved_result = payload.get("result")
        web_query = tool_name == "web-query"
        expected_outputs = (
            (navigation_ref,) if tool_name == "navigate_venue" else
            (saved_result["copy_ref"],) if isinstance(saved_result, dict)
            and saved_result.get("copy_ref") else ()
        )
        if (
            tool_name not in {"navigate_venue", "inspect_navigation_document", "fetch_source", "web-query"}
            or spec.handler_id != ("web-query" if web_query else "mission-tool")
            or result.disposition != ("completed" if web_query else "continue_task")
            or result.messages
            or result.used_tokens is not None
            or result.output_refs != expected_outputs
            or (not web_query and payload.get("name") != tool_name)
            or not isinstance(saved_result, dict)
            or (saved_result.get("page_ref") if web_query else saved_result.get(
                "document_ref" if tool_name == "fetch_source" else "navigation_ref"
            )) != navigation_ref
        ):
            raise StateError("Recovered local tool needs one exact saved effect")
        work = self.store.get(self.KIND, self._work_record_id(spec))
        if work is None or self._spec_from(work) != spec:
            raise StateConflict("Recovered navigation work identity changed")
        if work["body"]["phase"] == "completed":
            return {"status": "already_completed"}
        if work["body"]["phase"] != "pending":
            return {"status": "not_pending"}
        cap_id = self._capacity_id(spec)
        cap = self.capacity.get(cap_id)
        if cap is None or cap["phase"] != "uncertain":
            return {"status": "not_uncertain"}

        def release_exact(fence: dict | None) -> None:
            if fence is None:
                return
            try:
                self._release_board(spec, fence)
            except (StateError, StateConflict):
                pass  # A newer claim must never be released by this recovery.

        current = next(
            (
                item for item in self.board.open_work(spec.mission_id)
                if item["proposal_ref"] == spec.proposal_ref
            ),
            None,
        )
        current_claim = current["current_claim"] if current else None
        original_fence = None
        if current_claim is not None and current_claim["owner"] == spec.actor_id:
            segments = work["body"].get("runtime_segments") or []
            claim_record = self.store.get(
                "board_claim",
                f"{spec.mission_id}:{spec.proposal_ref['id']}:{current_claim['generation']}",
            )
            if (
                segments
                and claim_record is not None
                and claim_record["body"].get("proposal_ref") == spec.proposal_ref
                and claim_record["created_at"] <= segments[-1]["recorded_at"]
            ):
                original_fence = current_claim
        proposal = self.store.get(spec.proposal_ref["kind"], spec.proposal_ref["id"])
        cancelled = cap.get("cancel_requested") is True
        stale = (
            cancelled or proposal is None or ref(proposal) != spec.proposal_ref
            or proposal["body"].get("status") != "open"
        )
        fence = None
        obtained_fence = False
        if not stale:
            if current is None:
                stale = True
            elif current_claim is not None:
                if original_fence is None:
                    # A newer lease, even for the same actor, may own different
                    # work. Wait until this host can claim the task itself.
                    return {"status": "claimed_elsewhere"}
                fence = original_fence
            else:
                claimed = self.board.claim(
                    f"executor-recovery-claim:{uuid.uuid4().hex}",
                    mission_id=spec.mission_id,
                    proposal_id=spec.proposal_ref["id"],
                    actor_id=spec.actor_id,
                    ttl=self.lease_seconds,
                    expected_version=spec.proposal_ref["version"],
                    invitation_id=spec.invitation_id,
                )
                if claimed["status"] != "accepted":
                    return {"status": "claim_unavailable"}
                fence = claimed["fence"]
                obtained_fence = True
        try:
            claimed_cap = self.capacity.claim_uncertain(
                cap_id, self.owner, lease_seconds=self.lease_seconds,
            )
        except StateConflict:
            if obtained_fence:
                release_exact(fence)
            return {"status": "capacity_claim_unavailable"}
        if claimed_cap.get("cancel_requested") is True:
            cancelled = stale = True

        def record_unaccepted(reason: str) -> dict:
            observed = self._record_unaccepted(
                spec, claimed_cap["generation"], result, reason,
                recovered_uncertain=True,
            )
            if observed["status"] in {"result_unaccepted", "completed"}:
                release_exact(fence or original_fence)
            return observed

        if stale:
            return record_unaccepted(
                "saved_local_tool_after_cancel" if cancelled else
                "saved_local_tool_after_task_revision"
            )
        accepted = self._accept(
            spec, claimed_cap, fence, result, recovered_uncertain=True,
        )
        if accepted["status"] == "accepted":
            release_exact(fence)
        else:
            latest = self.store.get(spec.proposal_ref["kind"], spec.proposal_ref["id"])
            latest_cap = self.capacity.get(cap_id)
            cancelled = latest_cap is not None and latest_cap.get("cancel_requested") is True
            if cancelled or latest is None or ref(latest) != spec.proposal_ref:
                return record_unaccepted(
                    "saved_local_tool_after_cancel" if cancelled else
                    "saved_local_tool_after_task_revision"
                )
            if obtained_fence:
                release_exact(fence)
        return accepted

    async def _execute(self, spec: WorkSpec, cap: dict, fence: dict) -> dict:
        cap_id = self._capacity_id(spec)
        try:
            self.capacity.dispatched(cap_id, self.owner, cap["generation"])
        except (StateError, StateConflict):
            return {"work_id": spec.work_id, "status": "not_dispatched"}
        try:
            self._record_runtime_segment(spec, cap["generation"], fence)
        except Exception as exc:
            # No callback has run. Reconcile this dispatch as a known local
            # no-effect failure so a missing metadata write never permits an
            # unrecorded callback or leaves an invented scientific outcome.
            try:
                state = self.capacity.transport_failure(
                    cap_id,
                    self.owner,
                    cap["generation"],
                    classification="temporary_no_effect",
                )
                try:
                    self._release_board(spec, fence)
                except (StateError, StateConflict):
                    pass
                return {
                    "work_id": spec.work_id,
                    "status": state["phase"],
                    "error_class": type(exc).__name__,
                }
            except (StateError, StateConflict):
                self._mark_external_unknown(spec, cap["generation"])
                return {
                    "work_id": spec.work_id,
                    "status": "uncertain",
                    "error_class": type(exc).__name__,
                }
        keepalive = asyncio.create_task(self._keepalive(spec, cap, fence))
        try:
            try:
                result = await self._invoke(spec)
            except asyncio.CancelledError:
                self._observe_or_unknown(
                    spec, cap["generation"], fence, None, "callback_cancelled_after_dispatch"
                )
                raise
            except Exception as exc:
                observed = self._observe_or_unknown(
                    spec, cap["generation"], fence, None, "callback_failed_after_dispatch"
                )
                return {**observed, "error_class": type(exc).__name__}
            if result.disposition in {"completed", "continue_task"}:
                if spec.handler_id == "web-query":
                    latest = self.capacity.get(cap_id)
                    if latest is not None and latest["cancel_requested"]:
                        return self._observe_or_unknown(
                            spec, cap["generation"], fence, result,
                            "web_query_result_after_cancel",
                        )
                try:
                    accepted = self._accept(spec, cap, fence, result)
                except Exception as exc:
                    observed = self._observe_or_unknown(
                        spec, cap["generation"], fence, result, "acceptance_failed"
                    )
                    return {**observed, "error_class": type(exc).__name__}
                if accepted["status"] == "accepted":
                    if result.disposition == "continue_task":
                        try:
                            self._release_board(spec, fence)
                        except (StateError, StateConflict):
                            # The accepted segment is durable. Expiry still makes
                            # the open proposal available after an interrupted release.
                            pass
                    return {"work_id": spec.work_id, "status": result.disposition, **accepted}
                observed = self._observe_or_unknown(
                    spec, cap["generation"], fence, result, "board_rejected"
                )
                return {**observed, "board_rejection": accepted["code"]}
            if result.disposition == "rate_limited":
                try:
                    state = self.capacity.rate_limited(
                        cap_id,
                        self.owner,
                        cap["generation"],
                        scope=result.rate_scope or "",
                        retry_after=result.retry_after,
                        used_tokens=result.used_tokens,
                    )
                except (StateError, StateConflict):
                    self._mark_external_unknown(spec, cap["generation"])
                    return {"work_id": spec.work_id, "status": "uncertain"}
                try:
                    self._release_board(spec, fence)
                except (StateError, StateConflict):
                    return {
                        "work_id": spec.work_id,
                        "status": state["phase"],
                        "board_claim_release": "pending_expiry",
                    }
                return {"work_id": spec.work_id, "status": state["phase"]}
            if result.disposition == "invalid_model_tool_call" and (
                spec.kind, spec.handler_id, spec.handler_version
            ) == ("model", "mission-model", "1"):
                return self._observe_or_unknown(
                    spec, cap["generation"], fence, result, "invalid_model_tool_call",
                )
            if result.disposition in {
                "temporary_no_effect", "terminal_no_effect", "terminal", "uncertain",
            }:
                try:
                    state = self.capacity.transport_failure(
                        cap_id,
                        self.owner,
                        cap["generation"],
                        classification=result.disposition,
                        retry_after=result.retry_after,
                    )
                except (StateError, StateConflict):
                    self._mark_external_unknown(spec, cap["generation"])
                    return {"work_id": spec.work_id, "status": "uncertain"}
                if result.disposition != "uncertain":
                    try:
                        self._release_board(spec, fence)
                    except (StateError, StateConflict):
                        return {
                            "work_id": spec.work_id,
                            "status": state["phase"],
                            "board_claim_release": "pending_expiry",
                        }
                return {"work_id": spec.work_id, "status": state["phase"]}
            self._mark_external_unknown(spec, cap["generation"])
            return {
                "work_id": spec.work_id,
                "status": "uncertain",
                "error_class": "InvalidDisposition",
            }
        finally:
            keepalive.cancel()
            try:
                await keepalive
            except asyncio.CancelledError:
                pass
            except Exception:
                pass  # The result fence still determines whether acceptance is safe.

    async def run_ready(self, mission_id: str) -> dict:
        """Drain eligible callbacks; return durable waits without mission completion."""
        self.capacity.expire()
        active: set[asyncio.Task] = set()
        observed = []
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()
        key = (str(self.store.db_path), mission_id)
        with _WORK_LISTENERS_LOCK:
            _WORK_LISTENERS.setdefault(key, set()).add((loop, wake))
        try:
            while True:
                wake.clear()
                eligible = self._prepare(mission_id)
                for kind in KINDS:
                    ids = frozenset(
                        cap_id for cap_id, spec in eligible.items() if spec.kind == kind
                    )
                    while ids:
                        admitted = self.capacity.admit(
                            self.owner,
                            kind,
                            mission_id=mission_id,
                            eligible_operation_ids=ids,
                            lease_seconds=self.lease_seconds,
                        )
                        if admitted is None:
                            break
                        cap_id = admitted["operation_id"]
                        spec = eligible.pop(cap_id)
                        ids = ids - {cap_id}
                        claim = self.board.claim(
                            _id(
                                "executor-claim:",
                                [spec.mission_id, spec.work_id, admitted["generation"]],
                            ),
                            mission_id=mission_id,
                            proposal_id=spec.proposal_ref["id"],
                            actor_id=spec.actor_id,
                            ttl=self.lease_seconds,
                            invitation_id=spec.invitation_id,
                        )
                        if claim["status"] != "accepted":
                            self.capacity.yield_admission(
                                cap_id, self.owner, admitted["generation"]
                            )
                            continue
                        active.add(
                            asyncio.create_task(self._execute(spec, admitted, claim["fence"]))
                        )
                if not active:
                    break
                wake_task = asyncio.create_task(wake.wait())
                try:
                    done, pending = await asyncio.wait(
                        active | {wake_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    wake_task.cancel()
                    await asyncio.gather(wake_task, return_exceptions=True)
                active = pending - {wake_task}
                for task in done - {wake_task}:
                    try:
                        observed.append(task.result())
                    except Exception as exc:
                        observed.append(
                            {"status": "runner_error", "error_class": type(exc).__name__}
                        )
        finally:
            with _WORK_LISTENERS_LOCK:
                listeners = _WORK_LISTENERS.get(key)
                if listeners is not None:
                    listeners.discard((loop, wake))
                    if not listeners:
                        _WORK_LISTENERS.pop(key, None)
            if active:
                for task in active:
                    task.cancel()
                await asyncio.gather(*active, return_exceptions=True)
        work = self._work(mission_id)
        states = {}
        wakes = []
        open_proposals = self.board.open_work(mission_id)
        claim_expiry = {
            item["proposal_ref"]["id"]: item["current_claim"]["expires_at"]
            for item in open_proposals
            if item["current_claim"] is not None
        }
        for record in work:
            spec = self._spec_from(record)
            cap = self.capacity.get(self._capacity_id(spec))
            phase = (
                record["body"]["phase"]
                if record["body"]["phase"] in {"completed", "result_unaccepted"}
                else (cap["phase"] if cap else "pending")
            )
            states[spec.work_id] = phase
            if cap and cap["phase"] == "waiting" and cap["wake_at"] is not None:
                wakes.append(max(cap["wake_at"], claim_expiry.get(spec.proposal_ref["id"], 0)))
            if (
                cap
                and cap["phase"] in {"admitted", "dispatched"}
                and cap["lease_until"] is not None
            ):
                wakes.append(cap["lease_until"])
        peer_requests = [
            record["id"]
            for record in self._records("mail_request")
            if record["body"].get("mission_id") == mission_id
            and record["body"].get("status")
            in {"unanswered", "awaiting_review", "partial_awaiting_review", "partly_answered"}
        ]
        wakes.extend(claim_expiry.values())
        return {
            "mission_status": "open",
            "work": states,
            "observed": observed,
            "next_wake": min(wakes) if wakes else None,
            "open_proposals": [item["proposal_ref"] for item in open_proposals],
            "pending_peer_requests": peer_requests,
        }
