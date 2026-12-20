"""Offline MCP SDK and fault-boundary checks; no server process or network."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ora.mcp import AdapterError, InvocationIntent, MCPAdapter, ServerBinding


def _binding(*names: str) -> ServerBinding:
    return ServerBinding(
        "synthetic", "streamable_http", approved_read_only_tools=names,
        url="http://127.0.0.1/mcp",
    )


def _tool(name: str = "echo", schema: dict | None = None,
          output_schema: dict | None = None) -> dict:
    result = {
        "name": name, "description": "Return synthetic text",
        "inputSchema": schema or {
            "type": "object", "properties": {"text": {"type": "string"}},
            "required": ["text"], "additionalProperties": False,
        },
    }
    if output_schema is not None:
        result["outputSchema"] = output_schema
    return result


class FakeSession:
    def __init__(self, result: dict | Exception) -> None:
        self.result = result
        self.calls: list[tuple] = []

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, arguments, kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        if self.result == {"sleep": True}:
            await asyncio.sleep(30)
        return self.result


class FakeClient:
    protocol_version = "2026-07-28"
    server_info = None

    def __init__(self, pages: dict[str | None, tuple[list[dict], str | None]],
                 result: dict | Exception) -> None:
        self.pages = pages
        self.session = FakeSession(result)
        self.cursors: list[str | None] = []

    async def list_tools(self, *, cursor=None, cache_mode=None):
        assert cache_mode == "refresh"
        self.cursors.append(cursor)
        tools, next_cursor = self.pages[cursor]
        return SimpleNamespace(tools=tools, next_cursor=next_cursor)


def _factory(client: FakeClient, visits: list[str] | None = None):
    @asynccontextmanager
    async def open_client(_binding):
        if visits is not None:
            visits.append("open")
        yield client

    return open_client


def _intent(snapshot, name="echo", arguments=None):
    return InvocationIntent(
        "operation-1", name, snapshot.sha256, snapshot.tool(name).definition_sha256,
        {"text": "hello"} if arguments is None else arguments,
    )


def test_official_sdk_in_process_discovery_and_structured_result():
    pytest.importorskip("mcp", reason="Optional MCP SDK is installed with setup --mcp")
    from mcp import Client
    from mcp.server import MCPServer

    server = MCPServer("Synthetic")

    @server.tool()
    def echo(text: str) -> dict[str, str]:
        """Return synthetic text."""
        return {"echo": text}

    adapter = MCPAdapter(_binding("echo"), client_factory=lambda _binding: Client(server))
    markers = []

    async def mark(intent):
        markers.append(intent.operation_id)

    async def scenario():
        snapshot = await adapter.discover()
        assert snapshot.tool("echo").callable
        result = await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)
        assert result.status == "returned"
        assert result.result["structuredContent"] == {"echo": "hello"}
        assert result.result["content"][0]["type"] == "text"
        assert markers == ["operation-1"]

    asyncio.run(scenario())


def test_pagination_and_unsupported_schema_are_explicit():
    unsupported = _tool("complex", {
        "type": "object", "properties": {"x": {"$ref": "#/$defs/x"}},
    })
    client = FakeClient({None: ([_tool()], "next"), "next": ([unsupported], None)},
                        {"content": [], "isError": False})
    adapter = MCPAdapter(_binding("echo", "complex"), client_factory=_factory(client))
    snapshot = asyncio.run(adapter.discover())
    assert client.cursors == [None, "next"]
    assert snapshot.tool("echo").callable
    assert not snapshot.tool("complex").callable
    assert snapshot.tool("complex").unavailable_reason.startswith("unsupported_argument_schema")


def test_invalid_catalog_cursor_and_mutated_snapshot_fail_closed():
    client = FakeClient({None: ([_tool()], "repeat"),
                         "repeat": ([], "repeat")}, {"content": []})
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client))
    with pytest.raises(AdapterError, match="cursor"):
        asyncio.run(adapter.discover())

    good = FakeClient({None: ([_tool()], None)}, {"content": []})
    snapshot = asyncio.run(MCPAdapter(_binding("echo"), client_factory=_factory(good)).discover())
    snapshot.tools[0].definition["description"] = "Changed after pinning"
    with pytest.raises(AdapterError, match="definition changed"):
        snapshot.verify()


def test_no_call_on_argument_or_catalog_drift_and_marker_order():
    client = FakeClient({None: ([_tool()], None)}, {"content": [], "isError": False})
    visits: list[str] = []
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client, visits))
    snapshot = asyncio.run(adapter.discover())
    visits.clear()

    async def mark(intent):
        visits.append("marker")

    with pytest.raises(AdapterError, match="arguments"):
        asyncio.run(adapter.invoke(_intent(snapshot, arguments={"text": 1}),
                                   snapshot, mark_dispatch=mark))
    assert visits == []

    client.pages = {None: ([_tool("echo", {
        "type": "object", "properties": {"text": {"type": "integer"}},
        "required": ["text"], "additionalProperties": False,
    })], None)}
    observed = asyncio.run(adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark))
    assert observed.status == "catalog_drift" and observed.tool_effect == "not_called"
    assert visits == ["marker", "open"]
    assert client.session.calls == []


def test_marker_failure_and_removed_tool_never_call_sdk():
    client = FakeClient({None: ([_tool()], None)}, {"content": []})
    visits: list[str] = []
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client, visits))
    snapshot = asyncio.run(adapter.discover())
    visits.clear()

    async def fail_marker(_intent):
        raise RuntimeError("persistence unavailable")

    with pytest.raises(RuntimeError, match="persistence unavailable"):
        asyncio.run(adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=fail_marker))
    assert visits == [] and client.session.calls == []

    async def mark(_intent):
        visits.append("marker")

    client.pages = {None: ([], None)}
    result = asyncio.run(adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark))
    assert result.status == "catalog_drift" and result.tool_effect == "not_called"
    assert visits == ["marker", "open"] and client.session.calls == []


@pytest.mark.parametrize(("payload", "status"), [
    ({"content": [{"type": "text", "text": "failed"}], "isError": True}, "tool_error"),
    ({"resultType": "input_required", "inputRequests": {}, "requestState": "opaque"},
     "input_required"),
    ({"content": [{"type": "text", "text": "ok"}],
      "structuredContent": {"value": 1}, "isError": False}, "returned"),
])
def test_low_level_one_call_and_result_shapes(payload, status):
    client = FakeClient({None: ([_tool()], None)}, payload)
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client))

    async def mark(_intent):
        pass

    async def scenario():
        snapshot = await adapter.discover()
        return await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)

    observed = asyncio.run(scenario())
    assert observed.status == status
    assert observed.result == payload
    assert len(client.session.calls) == 1
    assert client.session.calls[0][2]["allow_input_required"] is True


def test_protocol_error_timeout_and_cancel_leave_unknown_effect():
    class ProtocolFailure(Exception):
        code = -32603

    async def mark(_intent):
        markers.append("marker")

    markers: list[str] = []
    protocol_client = FakeClient({None: ([_tool()], None)}, ProtocolFailure())
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(protocol_client))

    async def protocol_scenario():
        snapshot = await adapter.discover()
        return await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)

    protocol = asyncio.run(protocol_scenario())
    assert protocol.status == "protocol_error"
    assert protocol.protocol_code == -32603 and protocol.tool_effect == "unknown"
    assert markers == ["marker"]

    sleeping = FakeClient({None: ([_tool()], None)}, {"sleep": True})
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(sleeping))

    async def timeout_scenario():
        snapshot = await adapter.discover()
        return await adapter.invoke(_intent(snapshot), snapshot,
                                    mark_dispatch=mark, timeout_seconds=0.01)

    timed = asyncio.run(timeout_scenario())
    assert timed.status == "transport_uncertain" and timed.tool_effect == "unknown"
    assert len(sleeping.session.calls) == 1

    async def cancel_scenario():
        snapshot = await adapter.discover()
        task = asyncio.create_task(adapter.invoke(_intent(snapshot), snapshot,
                                                  mark_dispatch=mark))
        while not sleeping.session.calls or len(markers) < 3:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_scenario())
    assert len(sleeping.session.calls) == 2
    assert markers == ["marker", "marker", "marker"]


def test_bounded_or_malformed_result_is_not_exposed():
    client = FakeClient({None: ([_tool()], None)}, {
        "content": [{"type": "text", "text": "x" * 300}], "isError": False,
    })
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client),
                         max_result_bytes=100)

    async def mark(_intent):
        pass

    async def scenario():
        snapshot = await adapter.discover()
        return await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)

    observed = asyncio.run(scenario())
    assert observed.status == "result_rejected" and observed.result is None
    assert observed.tool_effect == "unknown"

    client.session.result = {"content": [42], "isError": False}
    observed = asyncio.run(scenario())
    assert observed.status == "result_rejected" and observed.result is None


def test_declared_output_schema_requires_conforming_structured_content():
    pytest.importorskip("jsonschema", reason="Installed with the optional MCP SDK")
    output_schema = {
        "type": "object", "properties": {"value": {"type": "integer"}},
        "required": ["value"], "additionalProperties": False,
    }
    client = FakeClient({None: ([_tool(output_schema=output_schema)], None)},
                        {"content": [{"type": "text", "text": "done"}]})
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client))

    async def mark(_intent):
        pass

    async def scenario():
        snapshot = await adapter.discover()
        assert snapshot.tool("echo").callable
        return await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)

    missing = asyncio.run(scenario())
    assert missing.status == "result_rejected" and missing.result is None
    client.session.result = {"content": [], "structuredContent": {"value": "wrong"}}
    invalid = asyncio.run(scenario())
    assert invalid.status == "result_rejected" and invalid.result is None
    client.session.result = {"content": [], "structuredContent": {"value": 2}}
    valid = asyncio.run(scenario())
    assert valid.status == "returned"
    assert valid.result["structuredContent"] == {"value": 2}
    client.session.result = {"content": [], "isError": True}
    tool_error = asyncio.run(scenario())
    assert tool_error.status == "tool_error"


def test_nullable_output_and_invalid_output_schema():
    pytest.importorskip("mcp", reason="Optional MCP SDK is installed with setup --mcp")
    from mcp.types import CallToolResult

    client = FakeClient({None: ([_tool(output_schema={"type": ["null", "string"]})], None)},
                        CallToolResult(content=[], structured_content=None))
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client))

    async def mark(_intent):
        pass

    async def scenario():
        snapshot = await adapter.discover()
        return await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)

    nullable = asyncio.run(scenario())
    assert nullable.status == "returned"
    assert "structuredContent" in nullable.result and nullable.result["structuredContent"] is None

    client.pages = {None: ([_tool(output_schema={"type": "not-a-json-type"})], None)}
    invalid = asyncio.run(adapter.discover())
    assert not invalid.tool("echo").callable
    assert invalid.tool("echo").unavailable_reason == "invalid_output_schema"


def test_real_sdk_rejects_missing_declared_output():
    pytest.importorskip("mcp", reason="Optional MCP SDK is installed with setup --mcp")
    from mcp import Client
    from mcp.server import Server
    from mcp.types import CallToolResult, ListToolsResult, Tool

    async def list_tools(_ctx, _params):
        return ListToolsResult(tools=[Tool(
            name="echo", inputSchema=_tool()["inputSchema"],
            outputSchema={"type": "null"},
        )])

    async def call_tool(_ctx, _params):
        return CallToolResult(content=[])

    server = Server("Synthetic", on_list_tools=list_tools, on_call_tool=call_tool)
    adapter = MCPAdapter(_binding("echo"), client_factory=lambda _binding: Client(server))

    async def mark(_intent):
        pass

    async def scenario():
        snapshot = await adapter.discover()
        return await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)

    missing = asyncio.run(scenario())
    assert missing.status == "result_rejected" and missing.tool_effect == "unknown", missing


def test_sdk_output_validation_exception_is_result_rejection():
    pytest.importorskip("jsonschema", reason="Installed with the optional MCP SDK")
    output_schema = {"type": "object"}
    client = FakeClient({None: ([_tool(output_schema=output_schema)], None)},
                        RuntimeError("Tool echo has an output schema but did not return structured content"))
    adapter = MCPAdapter(_binding("echo"), client_factory=_factory(client))

    async def mark(_intent):
        pass

    async def scenario():
        snapshot = await adapter.discover()
        return await adapter.invoke(_intent(snapshot), snapshot, mark_dispatch=mark)

    rejected = asyncio.run(scenario())
    assert rejected.status == "result_rejected"
    assert rejected.tool_effect == "unknown"


def test_binding_rejects_unapproved_endpoint_or_command():
    with pytest.raises(AdapterError, match="HTTPS"):
        ServerBinding("synthetic", "streamable_http", url="http://example.test/mcp")
    with pytest.raises(AdapterError, match="absolute executable"):
        ServerBinding("synthetic", "stdio", command="python", args=("server.py",))
    with pytest.raises(AdapterError, match="nonsecret slugs"):
        replace(_binding(), auth_context_id="secret@example.test")
