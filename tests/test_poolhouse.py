import asyncio
import json
import os
import secrets
import socket
import sys
import unittest
from unittest.mock import patch

import httpx
import uvicorn

import demo
import poolhouse


def guest_passes():
    return {
        f"POOLHOUSE_{key}": secrets.token_hex(32) for key in ("BUILDER", "REVIEWER")
    }


def registry():
    servers = json.loads((demo.ROOT / "examples/local.json").read_text())
    servers["poolside"]["command"] = sys.executable
    return servers


class TestConfiguration(unittest.TestCase):
    def test_requires_distinct_passes(self):
        env = guest_passes()
        env["POOLHOUSE_REVIEWER"] = env["POOLHOUSE_BUILDER"]
        with self.assertRaises(ValueError):
            poolhouse.prepare(registry(), env)
        with self.assertRaises(ValueError):
            poolhouse.prepare(registry(), {})

    def test_selects_only_requested_variables(self):
        env = guest_passes()
        env["EXAMPLE_REGION"] = "north"
        servers = registry()
        servers["poolside"]["env"] = ["EXAMPLE_REGION"]
        plans = poolhouse.prepare(servers, env)
        command, _, _ = plans["/servers/poolside/mcp"]
        self.assertEqual(command.env, {"EXAMPLE_REGION": "north"})
        servers["poolside"]["env"] = ["POOLHOUSE_BUILDER"]
        with self.assertRaises(ValueError):
            poolhouse.prepare(servers, env)

    def test_checks_examples(self):
        for file in (demo.ROOT / "examples").glob("*.json"):
            poolhouse.validate(json.loads(file.read_text()))


class TestSharing(unittest.IsolatedAsyncioTestCase):
    async def test_two_clients_on_loopback(self):
        env = guest_passes()
        servers = registry()
        servers["private"] = dict(servers["poolside"], clients=["builder"])
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr = "127.0.0.1:" + str(sock.getsockname()[1])
            with (
                patch.object(poolhouse, "AUTHORITY", addr),
                patch.object(demo, "AUTHORITY", addr),
            ):
                async with poolhouse.gateway(servers, env) as app:
                    config = uvicorn.Config(
                        app,
                        lifespan="off",
                        ws="none",
                        log_level="error",
                        access_log=False,
                    )
                    server = uvicorn.Server(config)
                    task = asyncio.create_task(server.serve(sockets=[sock]))
                    try:
                        async with asyncio.timeout(20):
                            while not server.started:
                                if task.done():
                                    await task
                                    self.fail("Server did not start")
                                await asyncio.sleep(0.01)
                            a, b = await asyncio.gather(
                                demo.visit("builder", env["POOLHOUSE_BUILDER"]),
                                demo.visit("reviewer", env["POOLHOUSE_REVIEWER"]),
                            )
                            self.assertEqual(a, b)
                            self.assertNotEqual(a, os.getpid())
                            async with httpx.AsyncClient(
                                base_url="http://" + addr, trust_env=False
                            ) as http:
                                reply = await http.post(
                                    "/servers/private/mcp",
                                    headers={
                                        "Authorization": "Bearer "
                                        + env["POOLHOUSE_REVIEWER"]
                                    },
                                )
                                self.assertEqual(reply.status_code, 401)
                                self.assertEqual(
                                    (
                                        await http.post("/servers/poolside/mcp")
                                    ).status_code,
                                    401,
                                )
                    finally:
                        server.should_exit = True
                        await task

    async def test_blocked_route_still_checks_passes(self):
        servers = {
            "github": {
                "command": "github-mcp-server",
                "env": ["GITHUB_PERSONAL_ACCESS_TOKEN"],
                "clients": ["editor"],
            }
        }
        token = secrets.token_hex(32)
        async with poolhouse.gateway(servers, {"POOLHOUSE_EDITOR": token}) as app:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://" + poolhouse.AUTHORITY,
            ) as http:
                for value, expected in [(token, 503), (secrets.token_hex(32), 401)]:
                    reply = await http.post(
                        "/servers/github/mcp",
                        headers={"Authorization": f"Bearer {value}"},
                    )
                    self.assertEqual(reply.status_code, expected)
