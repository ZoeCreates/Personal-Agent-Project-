"""Tiny stdio MCP server used by tests/test_mcp_client.py."""

import os
import time

from mcp.server.fastmcp import FastMCP

server = FastMCP("fake")


@server.tool()
def whoami() -> str:
    """Return this server process's pid."""
    return str(os.getpid())


@server.tool()
def slow(seconds: float) -> str:
    """Sleep, then answer."""
    time.sleep(seconds)
    return "done"


@server.tool()
def crash() -> str:
    """Kill the server process."""
    os._exit(1)


if __name__ == "__main__":
    server.run()
