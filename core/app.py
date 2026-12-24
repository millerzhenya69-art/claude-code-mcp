"""
The single FastMCP instance. All modules in tools/ import `mcp` from here
and register their tools with @mcp.tool(...).
"""

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("claude-code-mcp")
