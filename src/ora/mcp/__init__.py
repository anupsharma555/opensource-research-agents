"""Optional, host-owned Model Context Protocol client boundary.

Importing this package never connects to a server or requires the optional SDK.
"""

from .adapter import (
    AdapterError,
    CatalogSnapshot,
    InvocationIntent,
    InvocationObservation,
    MCPAdapter,
    ServerBinding,
    ToolSnapshot,
)

__all__ = [
    "AdapterError",
    "CatalogSnapshot",
    "InvocationIntent",
    "InvocationObservation",
    "MCPAdapter",
    "ServerBinding",
    "ToolSnapshot",
]
