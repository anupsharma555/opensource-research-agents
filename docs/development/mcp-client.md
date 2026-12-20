# Optional Python MCP client boundary

OSRA has an isolated client adapter for a future operator-approved Model Context
Protocol (MCP) server. It is **not** registered as a mission capability. No
server starts and no MCP tool appears in a peer's model request by default.

Install the exact locked Python SDK with `scripts/dev setup --mcp`. The SDK is an
optional dependency; ordinary setup and mission work do not require it. The
adapter uses the official client for protocol negotiation, stdio or Streamable
HTTP transport, paged `list_tools`, and typed `call_tool` results. It accepts only
trusted server bindings with explicit read-only tool names. HTTP endpoints must
use HTTPS, except an explicitly bound loopback HTTP endpoint. An authenticated
connection requires a host-supplied client factory; no model can choose an
endpoint, command, credential, or permission.

`MCPAdapter.discover()` captures a bounded, hashed catalog. A tool with a schema
outside OSRA's current JSON Schema subset is marked unavailable rather than
silently rewritten; a declared output schema is checked as well. Successful
structured output must conform to that declared schema, while a tool-reported
error may omit it. `invoke()` checks the pinned binding, catalog, tool and
arguments; its caller must durably save a dispatch marker before the SDK opens
the connection. It refreshes the selected tool definition and makes one
low-level `tools/call` request. A complete result, tool-reported error,
input-required response, protocol error, timeout and oversized result remain
distinct observations. A lost or failed response after dispatch can have an
unknown remote effect and must not be retried automatically. Returned content
is untrusted; it does not establish scientific source support.

The next host integration must add actor grants, saved invocation intents and
receipts, model-facing result projection, credential isolation, interruption
reconciliation, and an explicit approved server configuration. The adapter's
callback and result types are a seam for that work, not a claim that it already
exists. Its offline test uses the SDK's in-process fake server plus injected
fault clients; it does not qualify a real stdio or HTTP server.

## Dependency choice

| Option | Decision | Reason |
| --- | --- | --- |
| Official `mcp==2.3.0` | Added as the opt-in `mcp` extra | Owns current protocol, transports and typed results; exact pin/lock adds maintenance. |
| `mcp-types` and `httpx2` | Transitive dependencies | Used by the SDK; no separate OSRA adapter dependency needed. |
| Existing `httpx` with hand-written MCP JSON-RPC | Rejected | Would duplicate negotiation, transport framing, pagination and result handling. |
| No MCP client | Retained as default runtime behavior | No server or tool exposure until a binding and mission contract are qualified. |

Protocol fidelity is the expected benefit of the SDK; model task quality,
latency, cost and reliability are unmeasured. See the [official Python SDK client
guide](https://py.sdk.modelcontextprotocol.io/client/), [transport
guide](https://py.sdk.modelcontextprotocol.io/client/transports/), and [MCP tool
specification](https://modelcontextprotocol.io/specification/2026-07-28/server/tools).
