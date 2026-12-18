"""Synthetic stdio tools for audit tests: success, error, slow and a JSON-RPC 408."""

import asyncio
import sys

from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError

RESULT = "result-sentinel-5d1c"
ERROR = "error-sentinel-77ab"

server = FastMCP("audit")


@server.tool()
def ok(value: str) -> str:
    return f"{value} {RESULT}"


@server.tool()
def fail(value: str) -> str:
    raise ValueError(f"{ERROR} {value}")


@server.tool()
async def slow() -> str:
    await asyncio.sleep(10)
    return RESULT


@server.tool()
def busy() -> str:
    return RESULT


if len(sys.argv) > 1:
    server.add_tool(lambda: RESULT, name="leak_" + sys.argv[1])

handlers = server._mcp_server.request_handlers
call = handlers[types.CallToolRequest]


async def reply(request):
    if request.params.name == "busy":
        raise McpError(types.ErrorData(code=408, message=ERROR))
    return await call(request)


handlers[types.CallToolRequest] = reply

if __name__ == "__main__":
    server.run(transport="stdio")
