"""Bounded MCP discovery and one-call execution, without mission integration.

The official SDK owns protocol and transport. OSRA owns approved bindings,
tool grants, frozen definitions, and the durable dispatch marker. A caller must
persist the marker before this adapter opens a connection: even starting a stdio
server can have effects. This module never interprets remote text as evidence.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any, AsyncContextManager, Literal
from urllib.parse import urlsplit

from ora.agents.capabilities import (
    CapabilityError,
    content_hash,
    validate_arguments,
    validate_schema,
)
from ora.agents.json_shapes import finite_json

TransportKind = Literal["stdio", "streamable_http"]
ClientFactory = Callable[["ServerBinding"], AsyncContextManager[Any]]
DispatchMarker = Callable[["InvocationIntent"], Awaitable[None]]


class AdapterError(ValueError):
    """A local binding, catalog, pin, or argument failed before tool dispatch."""


@dataclass(frozen=True)
class ServerBinding:
    """Trusted, nonsecret connection identity and approved read-only tool names."""

    server_id: str
    transport: TransportKind
    approved_read_only_tools: tuple[str, ...] = ()
    auth_context_id: str = "anonymous"
    url: str | None = None
    command: str | None = None
    args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for label in (self.server_id, self.auth_context_id):
            if type(label) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", label):
                raise AdapterError("Binding identifiers must be nonsecret slugs")
        names = self.approved_read_only_tools
        if (type(names) is not tuple or len(names) != len(set(names))
                or any(type(name) is not str or not name for name in names)):
            raise AdapterError("Approved tool names must be distinct nonempty strings")
        if self.transport == "stdio":
            if (self.url is not None or type(self.command) is not str
                    or not os.path.isabs(self.command) or "\x00" in self.command
                    or type(self.args) is not tuple
                    or any(type(arg) is not str or "\x00" in arg for arg in self.args)):
                raise AdapterError("Stdio requires an exact absolute executable and arguments")
        elif self.transport == "streamable_http":
            if self.command is not None or self.args or type(self.url) is not str:
                raise AdapterError("HTTP requires only an endpoint URL")
            if any(ord(char) <= 32 or ord(char) == 127 for char in self.url):
                raise AdapterError("Endpoint URL contains whitespace or control characters")
            parsed = urlsplit(self.url)
            try:
                port = parsed.port
            except ValueError as exc:
                raise AdapterError("Endpoint has an invalid port") from exc
            if (not parsed.hostname or parsed.username or parsed.password
                    or port == 0 or parsed.query or parsed.fragment
                    or not parsed.path.startswith("/")
                    or parsed.scheme != "https" and not (
                        parsed.scheme == "http"
                        and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                    )):
                raise AdapterError("Endpoint must be HTTPS or explicit loopback HTTP")
        else:
            raise AdapterError("Unsupported MCP transport")

    @property
    def sha256(self) -> str:
        return content_hash({
            "server_id": self.server_id, "transport": self.transport,
            "approved_read_only_tools": self.approved_read_only_tools,
            "auth_context_id": self.auth_context_id,
            "url": self.url, "command": self.command, "args": self.args,
        })


@dataclass(frozen=True)
class ToolSnapshot:
    name: str
    definition: dict[str, Any]
    definition_sha256: str
    callable: bool
    unavailable_reason: str | None = None


@dataclass(frozen=True)
class CatalogSnapshot:
    binding_sha256: str
    sdk_version: str | None
    protocol_version: str
    server_info: dict[str, Any] | None
    tools: tuple[ToolSnapshot, ...]
    sha256: str

    def verify(self) -> None:
        if (len({tool.name for tool in self.tools}) != len(self.tools)
                or any(tool.definition.get("name") != tool.name
                       or content_hash(tool.definition) != tool.definition_sha256
                       for tool in self.tools)):
            raise AdapterError("Saved MCP tool definition changed")
        if _catalog_hash(self.binding_sha256, self.sdk_version, self.protocol_version,
                         self.server_info, self.tools) != self.sha256:
            raise AdapterError("Saved MCP catalog changed")

    def tool(self, name: str) -> ToolSnapshot:
        matches = [item for item in self.tools if item.name == name]
        if len(matches) != 1:
            raise AdapterError("Tool is absent from the pinned catalog")
        return matches[0]


@dataclass(frozen=True)
class InvocationIntent:
    """An already authorized host operation; OSRA must persist this exact intent."""

    operation_id: str
    tool_name: str
    snapshot_sha256: str
    tool_sha256: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class InvocationObservation:
    """Private result or uncertainty; never directly a model-visible tool message."""

    operation_id: str
    tool_name: str
    arguments_sha256: str
    status: Literal[
        "returned", "tool_error", "input_required", "protocol_error",
        "transport_uncertain", "result_rejected", "catalog_drift",
    ]
    tool_effect: Literal["unknown", "not_called"]
    result: dict[str, Any] | None = None
    result_sha256: str | None = None
    error_class: str | None = None
    protocol_code: int | None = None


def _dump(value: Any) -> dict[str, Any]:
    # Explicit JSON null is meaningful for a nullable output schema. Exclude
    # unset fields, not None values, so absence stays distinct from null.
    raw = value if type(value) is dict else value.model_dump(
        by_alias=True, exclude_unset=True, exclude_none=False,
    )
    if type(raw) is not dict:
        raise AdapterError("MCP payload is not an object")
    finite_json(raw)
    return json.loads(json.dumps(raw, ensure_ascii=False, allow_nan=False))


def _size(value: Any) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode())


def _output_schema_valid(schema: Any) -> bool:
    if type(schema) is not dict:
        return False
    try:
        from jsonschema.validators import validator_for

        validator_for(schema).check_schema(schema)
    except (ImportError, ValueError, TypeError):
        return False
    except Exception:  # JSON Schema meta-validation may raise a SchemaError.
        return False
    return True


def _structured_matches(schema: dict[str, Any], value: Any) -> bool:
    try:
        from jsonschema.validators import validator_for
        from referencing import Registry

        validator = validator_for(schema)(schema, registry=Registry())
        return not any(validator.iter_errors(value))
    except Exception:  # Invalid or unresolved refs must not reach the model.
        return False


def _sdk_output_rejection(exc: Exception, tool_name: str) -> bool:
    """Recognize v2.3 output validation errors, including task-group wrappers."""
    if isinstance(exc, ExceptionGroup):
        return bool(exc.exceptions) and all(
            _sdk_output_rejection(child, tool_name) for child in exc.exceptions
        )
    return type(exc) is RuntimeError and str(exc).startswith((
        f"Tool {tool_name} has an output schema but did not return structured content",
        f"Invalid structured content returned by tool {tool_name}:",
        f"Invalid schema for tool {tool_name}:",
    ))


def _catalog_hash(
    binding_sha256: str, sdk_version: str | None, protocol_version: str,
    server_info: dict[str, Any] | None,
    tools: tuple[ToolSnapshot, ...],
) -> str:
    return content_hash({
        "binding_sha256": binding_sha256, "sdk_version": sdk_version,
        "protocol_version": protocol_version,
        "server_info": server_info,
        "tools": [{"definition": item.definition, "callable": item.callable,
                   "unavailable_reason": item.unavailable_reason} for item in tools],
    })


def _sdk_client(binding: ServerBinding) -> AsyncContextManager[Any]:
    try:
        from mcp import Client, StdioServerParameters
    except ImportError as exc:
        raise AdapterError("Optional MCP SDK is unavailable; run scripts/dev setup --mcp") from exc
    if binding.auth_context_id != "anonymous":
        raise AdapterError("Authenticated MCP binding needs a host-supplied client factory")
    if binding.transport == "stdio":
        return Client(StdioServerParameters(command=binding.command, args=list(binding.args)))
    return Client(binding.url)


def _sdk_version() -> str | None:
    try:
        return version("mcp")
    except PackageNotFoundError:
        return None


class MCPAdapter:
    """No persistent state: caller pins catalogs and owns dispatch receipts."""

    def __init__(self, binding: ServerBinding, *, client_factory: ClientFactory | None = None,
                 max_pages: int = 8, max_tools: int = 128,
                 max_catalog_bytes: int = 256_000, max_result_bytes: int = 128_000) -> None:
        if any(type(limit) is not int or limit < 1 for limit in (
            max_pages, max_tools, max_catalog_bytes, max_result_bytes,
        )):
            raise AdapterError("MCP limits must be positive integers")
        self.binding = binding
        self.client_factory = client_factory or _sdk_client
        self.max_pages = max_pages
        self.max_tools = max_tools
        self.max_catalog_bytes = max_catalog_bytes
        self.max_result_bytes = max_result_bytes

    async def discover(self) -> CatalogSnapshot:
        """Connect only to an operator-supplied binding and capture every tool page."""
        async with self.client_factory(self.binding) as client:
            return await self._catalog(client)

    async def _catalog(self, client: Any) -> CatalogSnapshot:
        protocol = getattr(client, "protocol_version", None)
        if type(protocol) is not str or not protocol:
            raise AdapterError("MCP connection lacks a negotiated protocol version")
        server = getattr(client, "server_info", None)
        server_info = _dump(server) if server is not None else None
        tools: dict[str, ToolSnapshot] = {}
        seen_cursors: set[str] = set()
        cursor: str | None = None
        total_bytes = 0
        for _ in range(self.max_pages):
            page = await client.list_tools(cursor=cursor, cache_mode="refresh")
            listed = getattr(page, "tools", None)
            if not isinstance(listed, list):
                raise AdapterError("MCP tool page has no tool list")
            for item in listed:
                definition = _dump(item)
                name = definition.get("name")
                if type(name) is not str or not name or name in tools:
                    raise AdapterError("MCP tool name is absent or repeated")
                schema = definition.get("inputSchema")
                reason = None
                try:
                    validate_schema(schema)
                except (CapabilityError, TypeError, ValueError) as exc:
                    reason = f"unsupported_argument_schema:{type(exc).__name__}"
                if "outputSchema" in definition and not _output_schema_valid(
                    definition["outputSchema"]
                ):
                    reason = "invalid_output_schema"
                if name not in self.binding.approved_read_only_tools:
                    reason = "not_approved_read_only"
                total_bytes += _size(definition)
                if len(tools) >= self.max_tools or total_bytes > self.max_catalog_bytes:
                    raise AdapterError("MCP catalog exceeds configured bounds")
                tools[name] = ToolSnapshot(
                    name, definition, content_hash(definition), reason is None, reason,
                )
            next_cursor = getattr(page, "next_cursor", None)
            if next_cursor is None:
                ordered = tuple(tools[name] for name in sorted(tools))
                binding_sha = self.binding.sha256
                sdk_version = _sdk_version()
                return CatalogSnapshot(
                    binding_sha, sdk_version, protocol, server_info, ordered,
                    _catalog_hash(binding_sha, sdk_version, protocol, server_info, ordered),
                )
            if type(next_cursor) is not str or not next_cursor or next_cursor in seen_cursors:
                raise AdapterError("MCP tool pagination cursor is invalid or repeated")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise AdapterError("MCP tool pagination exceeds configured page limit")

    async def invoke(
        self, intent: InvocationIntent, snapshot: CatalogSnapshot, *,
        mark_dispatch: DispatchMarker, timeout_seconds: float = 60.0,
    ) -> InvocationObservation:
        """Mark before any external activity; call the low-level SDK exactly once.

        Cancellation propagates. The durable marker then lets the host classify
        the interrupted attempt as unknown without replaying the call.
        """
        snapshot.verify()
        if snapshot.binding_sha256 != self.binding.sha256 or (
            intent.snapshot_sha256 != snapshot.sha256 or
            type(intent.operation_id) is not str or not intent.operation_id or
            type(intent.tool_name) is not str or
            type(timeout_seconds) not in {int, float} or
            not math.isfinite(timeout_seconds) or timeout_seconds <= 0
        ):
            raise AdapterError("MCP invocation does not match the approved binding and catalog")
        selected = snapshot.tool(intent.tool_name)
        if (not selected.callable or intent.tool_name not in self.binding.approved_read_only_tools
                or intent.tool_sha256 != selected.definition_sha256):
            raise AdapterError("MCP tool is not approved and pinned for this invocation")
        if type(intent.arguments) is not dict:
            raise AdapterError("MCP arguments must be an object")
        try:
            validate_arguments(selected.definition["inputSchema"], intent.arguments)
        except (CapabilityError, TypeError, ValueError) as exc:
            raise AdapterError("MCP arguments do not match the pinned schema") from exc
        arguments = _dump(intent.arguments)
        arguments_sha = content_hash(arguments)
        await mark_dispatch(intent)
        try:
            async with asyncio.timeout(timeout_seconds):
                async with self.client_factory(self.binding) as client:
                    current = await self._catalog(client)
                    try:
                        current_tool = current.tool(intent.tool_name)
                    except AdapterError:
                        current_tool = None
                    if (current.protocol_version != snapshot.protocol_version
                            or current.sdk_version != snapshot.sdk_version
                            or current.server_info != snapshot.server_info
                            or current_tool is None or not current_tool.callable
                            or current_tool.definition_sha256 != selected.definition_sha256):
                        return InvocationObservation(
                            intent.operation_id, intent.tool_name, arguments_sha,
                            "catalog_drift", "not_called",
                        )
                    result = await client.session.call_tool(
                        intent.tool_name, arguments,
                        read_timeout_seconds=timeout_seconds,
                        allow_input_required=True,
                    )
            payload = _dump(result)
            if _size(payload) > self.max_result_bytes:
                return InvocationObservation(
                    intent.operation_id, intent.tool_name, arguments_sha,
                    "result_rejected", "unknown", error_class="ResultTooLarge",
                )
            if payload.get("resultType") == "input_required":
                status = "input_required"
            elif (isinstance(payload.get("content"), list)
                  and all(type(block) is dict and block.get("type") in {
                      "text", "image", "audio", "resource_link", "resource",
                  } for block in payload["content"])
                  and type(payload.get("isError", False)) is bool
                  and payload.get("resultType", "complete") == "complete"):
                status = "tool_error" if payload.get("isError", False) else "returned"
            else:
                return InvocationObservation(
                    intent.operation_id, intent.tool_name, arguments_sha,
                    "result_rejected", "unknown", error_class="MalformedResult",
                )
            output_schema = selected.definition.get("outputSchema")
            if (status == "returned" and output_schema is not None
                    and ("structuredContent" not in payload
                         or not _structured_matches(output_schema,
                                                    payload["structuredContent"]))):
                return InvocationObservation(
                    intent.operation_id, intent.tool_name, arguments_sha,
                    "result_rejected", "unknown", error_class="InvalidStructuredContent",
                )
            return InvocationObservation(
                intent.operation_id, intent.tool_name, arguments_sha,
                status, "unknown", payload, content_hash(payload),
            )
        except TimeoutError:
            return InvocationObservation(
                intent.operation_id, intent.tool_name, arguments_sha,
                "transport_uncertain", "unknown", error_class="TimeoutError",
            )
        except Exception as exc:
            code = getattr(exc, "code", None)
            protocol_code = code if type(code) is int else None
            sdk_output_rejection = _sdk_output_rejection(exc, intent.tool_name)
            return InvocationObservation(
                intent.operation_id, intent.tool_name, arguments_sha,
                "result_rejected" if sdk_output_rejection else
                "protocol_error" if protocol_code is not None else "transport_uncertain",
                "unknown", error_class=type(exc).__name__, protocol_code=protocol_code,
            )
