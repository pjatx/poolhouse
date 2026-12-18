"""Two independent clients, one local tool server. No listener or account needed."""

import asyncio
import json
import logging
import os
import secrets
import sys
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from management import pass_name
from poolhouse import AUTHORITY, gateway

ROOT = Path(__file__).resolve().parent


async def visit(guest, token, transport=None):
    async with httpx.AsyncClient(
        transport=transport,
        trust_env=False,
        headers={"Authorization": f"Bearer {token}"},
    ) as http:
        url = f"http://{AUTHORITY}/servers/poolside/mcp"
        async with (
            streamable_http_client(url, http_client=http, terminate_on_close=False) as (
                rx,
                tx,
                _,
            ),
            ClientSession(rx, tx) as client,
        ):
            await client.initialize()
            tools = await client.list_tools()
            assert any(tool.name == "check_in" for tool in tools.tools)
            result = await client.call_tool("check_in", {"guest": guest})
            assert not result.isError
            label, pid = result.content[0].text.split()
            assert label == guest
            return int(pid)


async def main():
    servers = json.loads((ROOT / "examples/local.json").read_text())
    servers["poolside"].update(
        command=sys.executable, args=[str(ROOT / "examples/float.py")]
    )
    guests = servers["poolside"]["clients"]
    env = {pass_name(g): secrets.token_hex(32) for g in guests}
    async with gateway(servers, env) as app:
        transport = httpx.ASGITransport(app=app)
        results = await asyncio.gather(
            *(visit(g, env[pass_name(g)], transport) for g in guests)
        )
        for guest, pid in zip(guests, results):
            print(f"{guest}  →  MCP server PID {pid}")
        assert results[0] == results[1] != os.getpid()
        print("Two clients. One MCP server. Separate replies.")


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    asyncio.run(asyncio.wait_for(main(), 45))
