"""A tiny, read-only stdio tool to demonstrate process sharing."""

import os

from mcp.server.fastmcp import FastMCP

server = FastMCP("poolside")


@server.tool()
def check_in(guest: str) -> str:
    """Return the guest's label and the process ID serving this request."""
    return f"{guest} {os.getpid()}"


if __name__ == "__main__":
    server.run(transport="stdio")
