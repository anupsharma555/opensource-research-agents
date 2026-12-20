"""Native Gemini GenerateContent bridge for an explicitly selected free-tier peer.

The host keeps the exact native packet inside its durable request body. This
adapter makes one network attempt and never changes project, model or key.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from ora.live.provider import MAX_RESPONSE_BYTES

from .gemini_profiles import (
    GEMINI_CREDENTIAL_ENV_NAMES,
    GEMINI_ENDPOINT,
    GEMINI_MODEL,
    GeminiCredentialProfiles,
    GeminiProfileError,
)
from .groq import (
    CallConfiguration,
    ModelOutcome,
    ModelPreflightError,
    PreparedCall,
    SourceUse,
    _encoded,
    _messages,
    _sha,
    _strict_schema,
)


def _contents(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    pending: dict[str, str] = {}
    for message in messages:
        role = message["role"]
        if role == "user":
            result.append({"role": "user", "parts": [{"text": message["content"]}]})
        elif role == "assistant":
            parts = []
            if message["content"]:
                parts.append({"text": message["content"]})
            for call in message.get("tool_calls", []):
                name = call["function"]["name"]
                part = {"functionCall": {
                    "id": call["id"], "name": name,
                    "args": json.loads(call["function"]["arguments"]),
                }}
                if call.get("gemini_thought_signature"):
                    part["thoughtSignature"] = call["gemini_thought_signature"]
                pending[call["id"]] = name
                parts.append(part)
            result.append({"role": "model", "parts": parts})
        elif role == "tool":
            call_id = message["tool_call_id"]
            name = pending.pop(call_id, None)
            if name is None or message.get("name", name) != name:
                raise ModelPreflightError("Gemini tool result needs its exact saved function call")
            result.append({"role": "user", "parts": [{"functionResponse": {
                "id": call_id, "name": name,
                "response": {"result": message["content"]},
            }}]})
        else:
            raise ModelPreflightError("Gemini history needs user, model or tool turns")
    if pending:
        raise ModelPreflightError("Gemini function call lacks its saved result")
    return result


def _quota_error(error: dict | None) -> str:
    if not isinstance(error, dict):
        return "http_error"
    details = error.get("details")
    if not isinstance(details, list):
        return "http_error"
    for detail in details:
        if not isinstance(detail, dict):
            continue
        violations = detail.get("violations")
        if not isinstance(violations, list):
            continue
        for violation in violations:
            if not isinstance(violation, dict):
                continue
            metric = str(violation.get("quotaMetric", ""))
            quota_id = str(violation.get("quotaId", ""))
            if "generate_content_free_tier_requests" in metric:
                if "PerDay" in quota_id:
                    return "gemini_free_daily_requests"
                if "PerMinute" in quota_id:
                    return "gemini_free_minute_requests"
            if "input_token" in metric.lower() and "PerMinute" in quota_id:
                return "gemini_free_minute_input_tokens"
    return "http_error"


class GeminiSelectedAdapter:
    """One native free-tier Gemini request with exact tool-history preservation."""

    def __init__(self, root: Path, *, transport: Callable[..., Any] | None = None,
                 timeout_seconds: float = 120) -> None:
        self.root = Path(root)
        self.profiles = GeminiCredentialProfiles(self.root)
        self.transport = transport or urllib.request.urlopen
        self.timeout_seconds = timeout_seconds

    def _key(self, profile: str) -> str | None:
        name = GEMINI_CREDENTIAL_ENV_NAMES[profile]
        value = os.environ.get(name, "").strip()
        if not value:
            try:
                lines = (self.root / ".env").read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                lines = []
            for line in lines:
                field, separator, candidate = line.partition("=")
                if separator and field.strip() == name:
                    value = candidate.strip().strip('"').strip("'")
                    break
        return value if value and all(33 <= ord(c) <= 126 for c in value) else None

    def prepare(
        self, configuration: CallConfiguration, *, call_id: str, attempt_id: str,
        task_category: str, phase: str, messages: list[dict[str, Any]],
        sources: tuple[SourceUse, ...] = (), tools: tuple[dict[str, Any], ...] = (),
        schema_name: str | None = None, schema: dict[str, Any] | None = None,
        parent_call_id: str | None = None,
    ) -> PreparedCall:
        if (configuration.provider != "gemini" or configuration.endpoint != GEMINI_ENDPOINT
                or configuration.model_id != GEMINI_MODEL or configuration.stream
                or configuration.reasoning_effort not in {"minimal", "low", "medium", "high"}
                or type(configuration.max_completion_tokens) is not int
                or not 1 <= configuration.max_completion_tokens <= 65536):
            raise ModelPreflightError("Gemini model and settings must be pinned and supported")
        try:
            self.profiles.validate_binding(configuration.credential_profile,
                                           configuration.quota_domain)
        except GeminiProfileError as exc:
            raise ModelPreflightError(str(exc)) from exc
        if (not all((call_id, attempt_id, task_category, configuration.configuration_id,
                     configuration.configuration_sha256, configuration.instructions))
                or len(configuration.configuration_sha256) != 64):
            raise ModelPreflightError("Gemini call needs exact saved configuration identity")
        cleaned = _messages(messages, replay_reasoning=False)
        source_lines = []
        refs = []
        for source in sources:
            if (not isinstance(source, SourceUse) or not source.allowed_for_model
                    or source.use != "permitted" or source.text is None
                    or hashlib.sha256(source.text.encode()).hexdigest() != source.sha256):
                raise ModelPreflightError("Gemini source copy needs exact permitted text")
            source_lines.append({"id": source.source_id, "version": source.version,
                                 "sha256": source.sha256, "text": source.text})
            refs.append({"id": source.source_id, "version": source.version,
                         "sha256": source.sha256, "use": source.use,
                         "allowed_for_model": True, "unknown_policy": source.unknown_policy,
                         "route": source.route})
        if source_lines:
            cleaned.insert(0, {"role": "user", "content": json.dumps(
                {"source_packets": source_lines}, ensure_ascii=False,
                separators=(",", ":"),
            )})
        native: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": configuration.instructions}]},
            "contents": _contents(cleaned),
            "generationConfig": {
                "maxOutputTokens": configuration.max_completion_tokens,
                "thinkingConfig": {"thinkingLevel": configuration.reasoning_effort},
            },
        }
        if phase == "collect":
            if not tools or schema is not None or schema_name is not None:
                raise ModelPreflightError("Gemini collection needs tools and no final schema")
            declarations = []
            for tool in tools:
                if not isinstance(tool, dict) or tool.get("type") != "function":
                    raise ModelPreflightError("Gemini supports only local function declarations")
                function = tool.get("function")
                if not isinstance(function, dict) or not isinstance(function.get("parameters"), dict):
                    raise ModelPreflightError("Gemini function declaration is incomplete")
                declarations.append({"name": function["name"],
                                     "description": function.get("description", ""),
                                     "parametersJsonSchema": function["parameters"]})
            native["tools"] = [{"functionDeclarations": declarations}]
            native["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        elif phase == "final":
            if tools or not schema_name or schema is None:
                raise ModelPreflightError("Gemini final phase needs only its saved schema")
            _strict_schema(schema)
            native["generationConfig"].update(
                responseMimeType="application/json", responseJsonSchema=schema,
            )
        else:
            raise ModelPreflightError("Gemini phase must be collect or final")
        body = {
            "provider": "gemini", "model": GEMINI_MODEL,
            "messages": [{"role": "developer", "content": configuration.instructions},
                         *cleaned], "tools": list(tools),
            "reasoning_effort": configuration.reasoning_effort,
            "max_completion_tokens": configuration.max_completion_tokens,
            "native_request": native,
        }
        return PreparedCall(
            call_id, attempt_id, parent_call_id, task_category, phase,
            configuration.configuration_id, configuration.configuration_sha256,
            tuple(refs), body, _sha(body),
            configuration.credential_profile, configuration.quota_domain,
            provider="gemini", endpoint=GEMINI_ENDPOINT,
        )

    def _failed(self, prepared: PreparedCall, kind: str, started: float,
                status: int | None = None, *, error: dict | None = None,
                response_sha256: str | None = None) -> ModelOutcome:
        return ModelOutcome(
            status="failed", call_id=prepared.call_id, attempt_id=prepared.attempt_id,
            request_sha256=prepared.request_sha256, response_sha256=response_sha256,
            response_id=None, provider_request_id=None, returned_model=None,
            finish_reason=None, content=None, tool_calls=(), reasoning=None,
            reasoning_status="unknown", usage={}, rate_headers={},
            timings={"elapsed_seconds": max(0.0, time.monotonic() - started)},
            error_kind=kind, http_status=status, provider_error=error,
        )

    def invoke_with_raw(self, prepared: PreparedCall) -> tuple[ModelOutcome, bytes | None]:
        captured: list[bytes] = []
        outcome = self.invoke(prepared, _raw_success_sink=captured.append)
        return outcome, captured[0] if captured else None

    def invoke(self, prepared: PreparedCall, *,
               _raw_success_sink: Callable[[bytes], None] | None = None) -> ModelOutcome:
        if (prepared.provider != "gemini" or prepared.endpoint != GEMINI_ENDPOINT
                or _sha(prepared.body) != prepared.request_sha256):
            raise ModelPreflightError("Saved Gemini request changed before dispatch")
        try:
            self.profiles.validate_binding(prepared.credential_profile,
                                           prepared.quota_domain)
        except GeminiProfileError:
            return self._failed(prepared, "credential_profile_mismatch", time.monotonic(), 503)
        key = self._key(prepared.credential_profile)
        if not key:
            return self._failed(prepared, "credential_unavailable", time.monotonic(), 503)
        payload = _encoded(prepared.body["native_request"])
        request = urllib.request.Request(GEMINI_ENDPOINT, data=payload, method="POST",
                                         headers={"x-goog-api-key": key,
                                                  "Content-Type": "application/json"})
        started = time.monotonic()
        try:
            with self.transport(request, timeout=self.timeout_seconds) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(65_537)
                parsed = json.loads(raw) if len(raw) <= 65_536 else {}
                error = parsed.get("error") if isinstance(parsed, dict) else None
            except (OSError, ValueError, TypeError):
                raw, error = b"", None
            kind = _quota_error(error) if exc.code == 429 else "http_error"
            safe = ({"status": error.get("status"), "code": error.get("code"),
                     "message": str(error.get("message", ""))[:512]}
                    if isinstance(error, dict) else None)
            return self._failed(prepared, kind, started, exc.code, error=safe,
                                response_sha256=hashlib.sha256(raw).hexdigest() if raw else None)
        except (urllib.error.URLError, TimeoutError, OSError):
            return self._failed(prepared, "transport_error", started)
        if len(raw) > MAX_RESPONSE_BYTES:
            return self._failed(prepared, "oversized_response", started)
        try:
            data = json.loads(raw)
            candidate = data["candidates"][0]
            parts = candidate["content"]["parts"]
            if not isinstance(parts, list):
                raise ValueError
            tool_calls = []
            text_parts = []
            for part in parts:
                if not isinstance(part, dict):
                    raise ValueError
                if isinstance(part.get("text"), str) and not part.get("thought"):
                    text_parts.append(part["text"])
                if isinstance(part.get("functionCall"), dict):
                    call = part["functionCall"]
                    if not isinstance(call.get("id"), str) or not call["id"]:
                        raise ValueError
                    item = {"id": call["id"], "type": "function",
                            "function": {"name": call["name"],
                                         "arguments": json.dumps(call.get("args", {}),
                                                                 ensure_ascii=False)}}
                    if isinstance(part.get("thoughtSignature"), str):
                        item["gemini_thought_signature"] = part["thoughtSignature"]
                    tool_calls.append(item)
            if len(tool_calls) > 1:
                raise ValueError  # Sequential host contract; never execute a partial set.
            provider_finish = candidate.get("finishReason")
            finish = (
                "tool_calls" if tool_calls and provider_finish == "STOP" else
                "stop" if provider_finish == "STOP" else
                "length" if provider_finish == "MAX_TOKENS" else
                str(provider_finish).lower() if isinstance(provider_finish, str) else None
            )
            usage = data.get("usageMetadata", {})
            metrics = {"prompt_tokens": usage.get("promptTokenCount"),
                       "completion_tokens": usage.get("candidatesTokenCount"),
                       "reasoning_tokens": usage.get("thoughtsTokenCount"),
                       "total_tokens": usage.get("totalTokenCount")}
            metrics = {k: v for k, v in metrics.items()
                       if type(v) is int and v >= 0}
            if _raw_success_sink is not None:
                _raw_success_sink(raw)
            return ModelOutcome(
                status="tool_requested" if tool_calls else "complete",
                call_id=prepared.call_id, attempt_id=prepared.attempt_id,
                request_sha256=prepared.request_sha256,
                response_sha256=hashlib.sha256(raw).hexdigest(),
                response_id=data.get("responseId"), provider_request_id=None,
                returned_model=data.get("modelVersion", GEMINI_MODEL),
                finish_reason=finish,
                content="\n".join(text_parts) if text_parts else None,
                tool_calls=tuple(tool_calls), reasoning=None,
                reasoning_status="unsupported", usage=metrics,
                rate_headers={},
                timings={"elapsed_seconds": max(0.0, time.monotonic() - started)},
                provider_metadata={"native_request_sha256": hashlib.sha256(payload).hexdigest(),
                                   "provider_finish_reason": provider_finish},
            )
        except (KeyError, IndexError, TypeError, ValueError):
            return self._failed(prepared, "malformed_response", started,
                                response_sha256=hashlib.sha256(raw).hexdigest())
