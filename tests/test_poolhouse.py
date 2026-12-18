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
import yaml
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

import demo
import management
import onboarding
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


def route(clients):
    return {"command": "run", "clients": clients}


class TestProfiles(unittest.TestCase):
    def rejects(self, servers, *names):
        with self.assertRaises(ValueError) as caught:
            poolhouse.validate(servers)
        for name in names:
            self.assertIn(name, str(caught.exception))
        return str(caught.exception)

    def test_rejects_ambiguous_aliases(self):
        self.rejects(
            {
                "docs": route({"hermes-work": "reference"}),
                "wiki": route({"hermes-work": "reference"}),
            },
            "hermes-work",
            "reference",
        )
        self.rejects(
            {"docs": route(["editor"]), "wiki": route({"editor": "docs"})},
            "editor",
            "docs",
        )

    def test_rejects_malformed_maps(self):
        for clients in (
            {"editor": "Docs"},
            {"editor": "-docs"},
            {"editor": ""},
            {"editor": 1},
            {"editor": None},
            {"Editor": "docs"},
            {},
            "editor",
        ):
            with self.subTest(clients=clients), self.assertRaises(ValueError):
                poolhouse.validate({"docs": route(clients)})

    def test_rejects_colliding_pass_names(self):
        message = self.rejects(
            {"docs": route(["hermes-work"]), "wiki": route({"hermes_work": "wiki"})},
            "POOLHOUSE_HERMES_WORK",
        )
        self.assertEqual(message.count("hermes"), 0)
        self.rejects({"docs": route(["a-b", "a_b"])}, "POOLHOUSE_A_B")

    def test_accepts_valid_boundaries(self):
        for servers in (
            {"docs": route(["editor", "editor"])},
            {"docs": route({"editor": "reference", "hermes-work": "reference"})},
            {
                "docs": route({"hermes-work": "reference"}),
                "wiki": route({"hermes-work": "notes"}),
                "pages": route(["hermes-work", "editor"]),
            },
            {"docs": route({"hermes-work": "docs", "codex-ci": "docs-ci"})},
        ):
            with self.subTest(servers=servers):
                poolhouse.validate(servers)

    def test_pass_names(self):
        self.assertEqual(management.pass_name("editor"), "POOLHOUSE_EDITOR")
        self.assertEqual(management.pass_name("hermes-work"), "POOLHOUSE_HERMES_WORK")
        self.assertEqual(management.pass_name("a_b-c"), "POOLHOUSE_A_B_C")

    def test_map_grants_and_errors(self):
        servers = {
            "docs": route({"editor": "docs", "hermes-work": "reference"}),
            "wiki": route(["hermes-work"]),
            "vault": route(["codex-ci"]),
        }
        env = {
            "POOLHOUSE_EDITOR": secrets.token_hex(32),
            "POOLHOUSE_HERMES_WORK": secrets.token_hex(32),
            "POOLHOUSE_CODEX_CI": secrets.token_hex(32),
        }
        servers["docs"]["call_timeout"] = 300
        plans = poolhouse.prepare(servers, env)
        self.assertEqual(plans["/servers/docs/mcp"][2]["call_timeout"], 300)
        self.assertEqual(plans["/servers/wiki/mcp"][2]["call_timeout"], 60)
        grants = {path: set(grants) for path, (_, grants, _) in plans.items()}
        bearer = {k: f"Bearer {v}".encode() for k, v in env.items()}
        self.assertEqual(
            grants,
            {
                "/servers/docs/mcp": {
                    bearer["POOLHOUSE_EDITOR"],
                    bearer["POOLHOUSE_HERMES_WORK"],
                },
                "/servers/wiki/mcp": {bearer["POOLHOUSE_HERMES_WORK"]},
                "/servers/vault/mcp": {bearer["POOLHOUSE_CODEX_CI"]},
            },
        )
        self.assertNotIn(bearer["POOLHOUSE_CODEX_CI"], grants["/servers/docs/mcp"])
        for environ in (
            {"POOLHOUSE_EDITOR": env["POOLHOUSE_EDITOR"]},
            dict(env, POOLHOUSE_HERMES_WORK=env["POOLHOUSE_EDITOR"]),
            dict(env, POOLHOUSE_HERMES_WORK="not-hex"),
        ):
            with self.subTest(environ=environ):
                with self.assertRaises(ValueError) as caught:
                    poolhouse.prepare(servers, environ)
                message = str(caught.exception)
                self.assertTrue(any(name in message for name in env))
                for value in environ.values():
                    self.assertNotIn(value, message)
        blocked = {}
        environ = {"POOLHOUSE_EDITOR": env["POOLHOUSE_EDITOR"]}
        plans = poolhouse.prepare(servers, environ, blocked=blocked)
        self.assertEqual(
            set(blocked),
            {"/servers/docs/mcp", "/servers/wiki/mcp", "/servers/vault/mcp"},
        )
        self.assertEqual(
            blocked["/servers/docs/mcp"].grants, [bearer["POOLHOUSE_EDITOR"]]
        )
        self.assertEqual(blocked["/servers/wiki/mcp"].grants, [])
        self.assertEqual(plans, {})


async def call(url, token, guest):
    async with httpx.AsyncClient(
        trust_env=False, headers={"Authorization": f"Bearer {token}"}
    ) as http:
        async with (
            streamable_http_client(url, http_client=http, terminate_on_close=False) as (
                rx,
                tx,
                _,
            ),
            ClientSession(rx, tx) as client,
        ):
            await client.initialize()
            result = await client.call_tool("check_in", {"guest": guest})
            label, pid = result.content[0].text.split()
            assert label == guest
            return int(pid)


class TestSharedAliases(unittest.IsolatedAsyncioTestCase):
    async def test_two_aliases_one_child(self):
        child = registry()["poolside"]
        servers = {
            "poolside": dict(child, clients={"builder": "pool", "hermes-work": "deck"}),
            "private": dict(child, clients=["builder"]),
            "solo": dict(child, clients=["reviewer"]),
        }
        env = {
            "POOLHOUSE_BUILDER": secrets.token_hex(32),
            "POOLHOUSE_HERMES_WORK": secrets.token_hex(32),
            "POOLHOUSE_REVIEWER": secrets.token_hex(32),
        }
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr = "127.0.0.1:" + str(sock.getsockname()[1])
            builder = json.loads(onboarding.render(servers, "builder", addr))
            builder = builder["mcpServers"]
            hermes = yaml.safe_load(onboarding.render(servers, "hermes-work", addr))
            hermes = hermes["mcp_servers"]
            self.assertEqual(set(builder), {"pool", "private"})
            self.assertEqual(set(hermes), {"deck"})
            outsider = json.loads(onboarding.render(servers, "reviewer", addr))
            outsider = outsider["mcpServers"]
            self.assertEqual(set(outsider), {"solo"})
            self.assertEqual(builder["pool"]["url"], hermes["deck"]["url"])

            def credentials(entry):
                header = entry["headers"]["Authorization"]
                self.assertTrue(header.startswith("Bearer ${"))
                return entry["url"], env[header.removeprefix("Bearer ${")[:-1]]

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
                                call(*credentials(builder["pool"]), "builder"),
                                call(*credentials(hermes["deck"]), "hermes-work"),
                            )
                            self.assertEqual(a, b)
                            self.assertNotEqual(a, os.getpid())
                            own = await call(*credentials(builder["private"]), "own")
                            self.assertNotEqual(own, a)
                            alone = await call(*credentials(outsider["solo"]), "solo")
                            self.assertNotIn(alone, {a, own})
                            url = builder["private"]["url"]
                            _, token = credentials(hermes["deck"])
                            _, outsider_token = credentials(outsider["solo"])
                            async with httpx.AsyncClient(trust_env=False) as http:
                                for target, bearer in (
                                    (url, token),
                                    (builder["pool"]["url"], outsider_token),
                                ):
                                    reply = await http.post(
                                        target,
                                        headers={"Authorization": f"Bearer {bearer}"},
                                    )
                                    self.assertEqual(reply.status_code, 401)
                    finally:
                        server.should_exit = True
                        await task
