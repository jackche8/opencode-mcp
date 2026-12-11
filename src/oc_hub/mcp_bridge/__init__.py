"""Cross-project stdio MCP bridge calling the local Daemon over HTTP."""

from __future__ import annotations

from oc_hub.mcp_bridge.server import build_mcp_server, file_uri_to_path, main

__all__ = ["build_mcp_server", "file_uri_to_path", "main"]
