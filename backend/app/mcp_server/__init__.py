"""MCP (Model Context Protocol) endpoint at ``/mcp`` (#3818).

Off unless the ``mcp_enabled`` setting is on. Tools are generated from the
REST routes and every call goes back through the REST API with the caller's
own API key, so the routes' permission and printer-scope checks apply as they
do for any other client.
"""

from backend.app.mcp_server.endpoint import MCP_PATH, MCPEndpoint, install_mcp_endpoint

__all__ = ["MCP_PATH", "MCPEndpoint", "install_mcp_endpoint"]
