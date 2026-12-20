"""Pinned OpenRouter Chat Completions route for Neat's GPT-OSS peer."""

from __future__ import annotations

import hashlib
import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from ora.live.provider import MAX_RESPONSE_BYTES, _retry_after
from ora.retrieval.providers import HTTPDispatchBlocked
from ora.retrieval.redact import redact_text

from .groq import (
    URL,
    CallConfiguration,
    GroqSelectedAdapter,
    ModelOutcome,
    ModelPreflightError,
    PreparedCall,
    SourceUse,
    _encoded,
    _safe_headers,
    _sha,
)
from .openrouter_profiles import (
    OPENROUTER_ENDPOINT,
    OPENROUTER_MODEL,
    OpenRouterCredentialProfiles,
    OpenRouterProfileError,
)
from .token_estimate import estimate_request_tokens


class OpenRouterSelectedAdapter:
    """One native request; no Groq browser tool, implicit retry or route substitution."""

    def __init__(self, root: Path, *, transport: Callable[..., Any] | None = None,
                 timeout_seconds: float = 120) -> None:
        self.profiles = OpenRouterCredentialProfiles(root)
        self.transport = transport or urllib.request.urlopen
        self.timeout_seconds = timeout_seconds
        # The existing Chat Completions validator owns source and tool-history
        # checks. Its preparation is local and never reads a Groq credential.
        self.chat = GroqSelectedAdapter(root)

    def prepare(
        self, configuration: CallConfiguration, *, call_id: str, attempt_id: str,
        task_category: str, phase: str, messages: list[dict[str, Any]],
        sources: tuple[SourceUse, ...] = (), tools: tuple[dict[str, Any], ...] = (),
        schema_name: str | None = None, schema: dict[str, Any] | None = None,
        parent_call_id: str | None = None,
    ) -> PreparedCall:
        limits = self.profiles.limits()
        if (configuration.provider != "openrouter"
                or configuration.endpoint != OPENROUTER_ENDPOINT
                or configuration.model_id != OPENROUTER_MODEL
                or configuration.reasoning_effort != "medium"
                or configuration.include_reasoning is not True
                or configuration.stream is not False
                or type(configuration.max_completion_tokens) is not int
                or not 1 <= configuration.max_completion_tokens <= limits["max_completion_tokens"]):
            raise ModelPreflightError("Selected call needs pinned OpenRouter OSS medium settings")
        try:
            self.profiles.validate_binding(configuration.credential_profile,
                                           configuration.quota_domain)
        except OpenRouterProfileError as exc:
            raise ModelPreflightError(str(exc)) from exc
        if any(tool.get("type") != "function" for tool in tools):
            raise ModelPreflightError("OpenRouter Neat permits only local function tools")
        checked = self.chat.prepare(
            replace(configuration, provider="groq", endpoint=URL,
                    credential_profile="primary", quota_domain="groq-selected"),
            call_id=call_id, attempt_id=attempt_id, task_category=task_category,
            phase=phase, messages=messages, sources=sources, tools=tools,
            schema_name=schema_name, schema=schema, parent_call_id=parent_call_id,
        )
        native = {
            "model": OPENROUTER_MODEL, "messages": checked.body["messages"],
            "reasoning": {"effort": "medium"},
            "max_tokens": configuration.max_completion_tokens,
            "stream": False,
            # Keep default balanced selection across non-Groq endpoints. This
            # route is intended to test capacity unavailable on direct Groq.
            "provider": {"ignore": ["groq"]},
        }
        if phase == "collect":
            native.update(tools=checked.body["tools"], tool_choice="auto",
                          parallel_tool_calls=False)
        else:
            native["response_format"] = checked.body["response_format"]
        # The native packet is retained verbatim inside the hashed intent. The
        # outer shape keeps the existing reasoning and final-schema receipts.
        body = {**checked.body, "provider": "openrouter", "native_request": native}
        return replace(
            checked, body=body, request_sha256=_sha(body), provider="openrouter",
            endpoint=OPENROUTER_ENDPOINT,
            credential_profile=configuration.credential_profile,
            quota_domain=configuration.quota_domain,
        )

    def _failed(self, prepared: PreparedCall, kind: str, started: float,
                status: int | None = None, *, raw: bytes | None = None,
                retry_after: float | None = None,
                headers: dict[str, str] | None = None,
                error: dict[str, Any] | None = None) -> ModelOutcome:
        base = self.chat._failed(prepared, kind, started, status, retry_after, headers)
        return replace(base, response_sha256=hashlib.sha256(raw).hexdigest() if raw else None,
                       provider_error=error)

    def invoke_with_raw(self, prepared: PreparedCall) -> tuple[ModelOutcome, bytes | None]:
        captured: list[bytes] = []
        outcome = self.invoke(prepared, _raw_success_sink=captured.append)
        return outcome, captured[0] if captured else None

    def invoke(self, prepared: PreparedCall, *,
               _raw_success_sink: Callable[[bytes], None] | None = None) -> ModelOutcome:
        if (prepared.provider != "openrouter" or prepared.endpoint != OPENROUTER_ENDPOINT
                or _sha(prepared.body) != prepared.request_sha256
                or prepared.body.get("provider") != "openrouter"
                or not isinstance(prepared.body.get("native_request"), dict)
                or prepared.body["native_request"].get("model") != OPENROUTER_MODEL
                or prepared.body["native_request"].get("reasoning") != {"effort": "medium"}
                or prepared.body["native_request"].get("provider") != {"ignore": ["groq"]}
                or prepared.body["native_request"].get("messages") != prepared.body.get("messages")
                or prepared.body["native_request"].get("max_tokens")
                != prepared.body.get("max_completion_tokens")):
            raise ModelPreflightError("Saved OpenRouter request changed before dispatch")
        started = time.monotonic()
        limits = self.profiles.limits()
        if (prepared.body["max_completion_tokens"] > limits["max_completion_tokens"]
                or estimate_request_tokens(_encoded(prepared.body)).tokens
                > limits["max_input_tokens"]):
            raise HTTPDispatchBlocked("OpenRouter request exceeds the selected local input/output ceiling")
        try:
            self.profiles.validate_binding(prepared.credential_profile,
                                           prepared.quota_domain)
        except OpenRouterProfileError:
            return self._failed(prepared, "credential_profile_mismatch", started, 503)
        if not self.profiles.is_run_enabled(prepared.credential_profile, prepared.call_id):
            return self._failed(prepared, "credential_profile_paused", started, 503)
        key = self.profiles.key()
        if not key:
            return self._failed(prepared, "credential_unavailable", started, 503)
        packet = _encoded(prepared.body["native_request"])
        request = urllib.request.Request(
            OPENROUTER_ENDPOINT, data=packet, method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        headers: dict[str, str] = {}
        try:
            with self.transport(request, timeout=self.timeout_seconds) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                headers = _safe_headers(response.headers)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(65_537)
                detail = json.loads(raw).get("error") if len(raw) <= 65_536 else None
            except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
                raw, detail = b"", None
            error = ({field: redact_text(value)[0][:2048]
                      for field in ("code", "type", "message")
                      if isinstance(value := detail.get(field), str)}
                     if isinstance(detail, dict) else None)
            failed_generation = None
            failed_generation_status = "not_applicable"
            if (exc.code == 400 and isinstance(detail, dict)
                    and detail.get("type") == "invalid_request_error"
                    and detail.get("code") == "tool_use_failed"):
                candidate = detail.get("failed_generation")
                failed_generation_status = (
                    "absent" if "failed_generation" not in detail else
                    "returned" if isinstance(candidate, str) else "non_string"
                )
                if isinstance(candidate, str):
                    try:
                        candidate.encode("utf-8")
                    except UnicodeEncodeError:
                        failed_generation_status = "invalid_unicode"
                    else:
                        failed_generation = candidate
            return replace(
                self._failed(prepared, "http_error", started, exc.code, raw=raw,
                             retry_after=_retry_after(exc.headers),
                             headers=_safe_headers(exc.headers), error=error),
                failed_generation=failed_generation,
                failed_generation_status=failed_generation_status,
            )
        except (urllib.error.URLError, TimeoutError, OSError):
            return self._failed(prepared, "transport_error", started)
        if len(raw) > MAX_RESPONSE_BYTES:
            return self._failed(prepared, "response_too_large", started, 502)
        try:
            payload = json.loads(raw)
        except (UnicodeError, ValueError):
            return self._failed(prepared, "invalid_json", started, 502, raw=raw)
        outcome = self.chat.decode(
            prepared, payload, started=started,
            response_sha256=hashlib.sha256(raw).hexdigest(), headers=headers,
        )
        if isinstance(payload, dict):
            metadata = dict(outcome.provider_metadata or {})
            if isinstance(payload.get("usage"), dict):
                cost = payload["usage"].get("cost")
                if type(cost) in {int, float} and math.isfinite(cost) and cost >= 0:
                    metadata["reported_cost_usd"] = cost
            if isinstance(payload.get("provider"), str) and payload["provider"]:
                metadata["reported_provider"] = payload["provider"]
            if metadata:
                outcome = replace(outcome, provider_metadata=metadata)
        if _raw_success_sink is not None and outcome.status != "failed":
            _raw_success_sink(raw)
        return outcome
