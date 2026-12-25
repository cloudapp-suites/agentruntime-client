# -*- coding: utf-8 -*-
"""MCP adapter: lazily import the official MCP client and its transports."""
from __future__ import annotations

from types import SimpleNamespace

from ..errors import NotSupportedError

MCP_INSTALL_HINT = (
    "the 'mcp' package is required for runtime.mcp; "
    "install with: pip install 'apasara-agentruntime[mcp]'"
)


def load_mcp() -> SimpleNamespace:
    """Import the MCP client lazily so unrelated modules stay cheap to import.

    Targets the 1.x client API (``streamablehttp_client`` / ``sse_client`` /
    ``stdio_client``); the extra pins ``mcp>=1.13,<2`` because 2.x renamed the
    streamable HTTP transport and changed its signature.
    """
    try:
        from anyio import fail_after
        from anyio.from_thread import start_blocking_portal
    except ImportError as exc:  # pragma: no cover - depends on extras
        raise NotSupportedError(MCP_INSTALL_HINT) from exc
    try:
        from mcp import ClientSession
        from mcp.client.sse import sse_client
        from mcp.client.stdio import StdioServerParameters, stdio_client
        from mcp.client.streamable_http import streamablehttp_client
    except ImportError as exc:
        raise NotSupportedError(MCP_INSTALL_HINT) from exc
    return SimpleNamespace(
        start_blocking_portal=start_blocking_portal,
        fail_after=fail_after,
        ClientSession=ClientSession,
        streamablehttp_client=streamablehttp_client,
        sse_client=sse_client,
        stdio_client=stdio_client,
        StdioServerParameters=StdioServerParameters,
    )


__all__ = ["MCP_INSTALL_HINT", "load_mcp"]
