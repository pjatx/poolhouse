import asyncio
import errno
import io
import json
import os
import secrets
import socket
import stat
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, redirect_stderr, suppress
from pathlib import Path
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
        grants = {path: set(grants.values()) for path, (_, grants, _) in plans.items()}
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
            blocked["/servers/docs/mcp"].grants, {"editor": bearer["POOLHOUSE_EDITOR"]}
        )
        self.assertEqual(blocked["/servers/wiki/mcp"].grants, {})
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


FIXTURE = Path(__file__).parent / "fixtures/audit_server.py"
RESULT = "result-sentinel-5d1c"
ERROR = "error-sentinel-77ab"
FIELDS = ["time", "client", "route", "tool", "elapsed_ms", "outcome"]


@asynccontextmanager
async def connect(transport, route, token, **headers):
    async with (
        httpx.AsyncClient(
            transport=transport,
            headers={"Authorization": f"Bearer {token}", **headers},
        ) as http,
        streamable_http_client(
            f"http://{poolhouse.AUTHORITY}/servers/{route}/mcp",
            http_client=http,
            terminate_on_close=False,
        ) as (rx, tx, _),
        ClientSession(rx, tx) as client,
    ):
        await client.initialize()
        yield client


def read_records(path):
    lines = []
    for suffix in (".2", ".1", ""):
        file = Path(f"{path}{suffix}")
        if file.exists():
            lines += file.read_text().splitlines()
    return [json.loads(line) for line in lines]


class TestAudit(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root / "audit/calls.log"
        self.env = guest_passes()
        self.servers = {
            "tools": {
                "command": sys.executable,
                "args": [str(FIXTURE)],
                "clients": ["builder"],
            },
        }

    async def test_records_outcomes_without_content(self):
        builder = self.env["POOLHOUSE_BUILDER"]
        reviewer = self.env["POOLHOUSE_REVIEWER"]
        stranger = secrets.token_hex(32)
        argument = "argument-sentinel-31f0"
        header = "header-sentinel-c2e9"
        invented = "invented_sentinel_tool_9b4e"
        self.servers["tools"]["args"].append(reviewer)
        self.servers["tools"]["call_timeout"] = 2
        self.servers["shared"] = dict(self.servers["tools"], clients=["reviewer"])
        self.servers["blocked"] = dict(self.servers["tools"], env=["ABSENT_SETTING"])
        audit = poolhouse.AuditLog(self.log, max_bytes=600)
        async with (
            asyncio.timeout(30),
            poolhouse.gateway(self.servers, self.env, audit=audit) as app,
        ):
            transport = httpx.ASGITransport(app=app)
            async with connect(
                transport, "tools", builder, x_sentinel=header
            ) as client:
                listed = {tool.name for tool in (await client.list_tools()).tools}
                self.assertIn("leak_" + reviewer, listed)
                ok = await client.call_tool("ok", {"value": argument})
                self.assertIn(RESULT, ok.content[0].text)
                fail = await client.call_tool("fail", {"value": argument})
                self.assertIn(ERROR, fail.content[0].text)
                for name in (
                    "slow",
                    "busy",
                    "leak_" + reviewer,
                    reviewer,
                    invented,
                ):
                    await client.call_tool(name, {"value": argument})
            async with httpx.AsyncClient(
                transport=transport, base_url="http://" + poolhouse.AUTHORITY
            ) as http:
                for route, token, expected in [
                    ("tools", reviewer, 401),
                    ("tools", stranger, 401),
                    ("tools", None, 401),
                    ("blocked", builder, 503),
                ]:
                    headers = {"Authorization": f"Bearer {token}"} if token else {}
                    reply = await http.post(
                        f"/servers/{route}/mcp", headers=headers
                    )
                    self.assertEqual(reply.status_code, expected)
        self.assertGreater(Path(f"{self.log}.1").stat().st_size, 0)
        records = read_records(self.log)
        for record in records:
            self.assertEqual(list(record), FIELDS)
            self.assertRegex(record["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertIs(type(record["elapsed_ms"]), int)
        self.assertEqual(
            [(r["client"], r["route"], r["tool"], r["outcome"]) for r in records],
            [
                ("builder", "tools", "ok", "success"),
                ("builder", "tools", "fail", "failure"),
                ("builder", "tools", "slow", "timeout"),
                ("builder", "tools", "busy", "failure"),
                ("builder", "tools", "unknown", "success"),
                ("builder", "tools", "unknown", "failure"),
                ("builder", "tools", "unknown", "failure"),
                ("reviewer", "tools", None, "denied"),
                (None, "tools", None, "denied"),
                (None, "tools", None, "denied"),
                ("builder", "blocked", None, "failure"),
            ],
        )
        self.assertGreaterEqual(records[2]["elapsed_ms"], 2000)
        text = "".join(
            Path(f"{self.log}{suffix}").read_text()
            for suffix in ("", ".1", ".2")
            if Path(f"{self.log}{suffix}").exists()
        )
        for secret in (
            builder,
            reviewer,
            stranger,
            argument,
            header,
            invented,
            RESULT,
            ERROR,
            "Timed out",
            "Bearer",
        ):
            self.assertNotIn(secret, text)

    async def test_overlapping_calls_from_two_clients(self):
        builder = self.env["POOLHOUSE_BUILDER"]
        reviewer = self.env["POOLHOUSE_REVIEWER"]
        self.servers["tools"]["call_timeout"] = 2
        self.servers["shared"] = dict(self.servers["tools"], clients=["reviewer"])
        audit = poolhouse.AuditLog(self.log)
        async with (
            asyncio.timeout(30),
            poolhouse.gateway(self.servers, self.env, audit=audit) as app,
        ):
            transport = httpx.ASGITransport(app=app)
            async with (
                connect(transport, "tools", builder) as first,
                connect(transport, "shared", reviewer) as second,
            ):
                for client in (first, second):
                    await client.list_tools()
                await asyncio.gather(
                    first.call_tool("slow"),
                    second.call_tool("slow"),
                    first.call_tool("ok", {"value": "x"}),
                    second.call_tool("fail", {"value": "x"}),
                    second.call_tool("ok", {"value": "x"}),
                )
        self.assertEqual(audit.failures, 0)
        records = [
            (r["client"], r["route"], r["tool"], r["outcome"])
            for r in read_records(self.log)
        ]
        # The quick calls finished while both slow calls were still running.
        self.assertCountEqual(
            records[:3],
            [
                ("builder", "tools", "ok", "success"),
                ("reviewer", "shared", "fail", "failure"),
                ("reviewer", "shared", "ok", "success"),
            ],
        )
        self.assertCountEqual(
            records[3:],
            [
                ("builder", "tools", "slow", "timeout"),
                ("reviewer", "shared", "slow", "timeout"),
            ],
        )

    async def test_redacts_duplicated_client_passes(self):
        builder = self.env["POOLHOUSE_BUILDER"]
        duplicated = secrets.token_hex(32)
        env = dict(self.env, POOLHOUSE_DUP_ONE=duplicated, POOLHOUSE_DUP_TWO=duplicated)
        entry = dict(self.servers["tools"], args=[str(FIXTURE), duplicated])
        servers = {"tools": entry, "blocked": dict(entry, clients=["dup-one", "dup-two"])}
        async with (
            asyncio.timeout(20),
            poolhouse.gateway(servers, env, audit=poolhouse.AuditLog(self.log)) as app,
        ):
            transport = httpx.ASGITransport(app=app)
            async with connect(transport, "tools", builder) as client:
                listed = {tool.name for tool in (await client.list_tools()).tools}
                self.assertIn("leak_" + duplicated, listed)
                result = await client.call_tool("leak_" + duplicated)
                self.assertFalse(result.isError)
        records = read_records(self.log)
        self.assertEqual([r["tool"] for r in records], ["unknown"])
        for suffix in ("", ".1", ".2"):
            file = Path(f"{self.log}{suffix}")
            if file.exists():
                self.assertNotIn(duplicated, file.read_text())

    async def exercise(self, audit):
        """Call a tool, get denied, and use a second route; return statuses."""
        builder = self.env["POOLHOUSE_BUILDER"]
        self.servers["other"] = {
            "command": sys.executable,
            "args": [str(demo.ROOT / "examples/float.py")],
            "clients": ["builder"],
        }
        async with (
            asyncio.timeout(20),
            poolhouse.gateway(self.servers, self.env, audit=audit) as app,
        ):
            transport = httpx.ASGITransport(app=app)
            async with connect(transport, "tools", builder) as client:
                ok = await client.call_tool("ok", {"value": "x"})
            async with connect(transport, "other", builder) as client:
                other = await client.call_tool("check_in", {"guest": "x"})
            async with httpx.AsyncClient(
                transport=transport, base_url="http://" + poolhouse.AUTHORITY
            ) as http:
                denied = await http.post("/servers/tools/mcp")
        return ok.isError, other.isError, denied.status_code

    async def test_write_failures_leave_calls_alone(self):
        locked = self.root / "locked"
        locked.mkdir(mode=0o500)
        self.addCleanup(locked.chmod, 0o700)
        target = self.root / "target"
        target.write_text("kept\n")
        link = self.root / "link.log"
        link.symlink_to(target)
        fifo = self.root / "fifo.log"
        os.mkfifo(fifo)
        # Root ignores directory permissions, so the locked case proves nothing.
        root = os.geteuid() == 0
        for path, reader in [
            *([] if root else [(locked / "calls.log", False)]),
            (link, False),
            (fifo, False),
            (fifo, True),
        ]:
            with self.subTest(path=path.name, reader=reader):
                if reader:
                    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                    self.addCleanup(os.close, fd)
                audit = poolhouse.AuditLog(path)
                with redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(await self.exercise(audit), (False, False, 401))
                self.assertEqual(audit.failures, 3)
                self.assertEqual(
                    errors.getvalue().count(
                        "Poolhouse: audit log write failed; calls continue unrecorded.\n"
                    ),
                    1,
                )
                self.assertEqual(errors.getvalue().count("audit log"), 1)
                if reader:
                    try:
                        self.assertEqual(os.read(fd, 100), b"")
                    except BlockingIOError:
                        pass
        self.assertEqual(target.read_text(), "kept\n")
        if not root:
            self.assertEqual(os.listdir(locked), [])

    async def test_failed_warning_keeps_status(self):
        class Full(io.StringIO):
            def write(self, _):
                raise OSError(errno.ENOSPC, "stderr")

        routes = {"/servers/tools/mcp": poolhouse.Route({"builder": b"Bearer x"})}
        audit = poolhouse.AuditLog(self.log)
        app = poolhouse.make_app(routes, "rev", audit)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://" + poolhouse.AUTHORITY,
        ) as http:
            with (
                patch.object(audit, "open", side_effect=OSError(errno.ENOSPC, "x")),
                redirect_stderr(Full()),
            ):
                for _ in range(2):
                    reply = await http.post("/servers/tools/mcp")
                    self.assertEqual(reply.status_code, 401)
        self.assertEqual(audit.failures, 2)

    async def test_disabled_by_default(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            self.assertEqual(await self.exercise(None), (False, False, 401))
        self.assertEqual(os.listdir(self.root), [])


class TestAuditFile(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root / "audit/calls.log"

    def write(self, audit, start, stop):
        for n in range(start, stop):
            audit.record(
                client="builder",
                route="r",
                tool=str(n),
                elapsed_ms=n,
                outcome="success",
            )

    def test_rotation_keeps_newest_within_bound(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 40)
        files = sorted(p.name for p in self.log.parent.iterdir())
        self.assertEqual(files, ["calls.log", "calls.log.1", "calls.log.2"])
        sizes = [Path(f"{self.log}{s}").stat().st_size for s in ("", ".1", ".2")]
        self.assertTrue(all(0 < size <= 400 for size in sizes), sizes)
        self.assertLessEqual(sum(sizes), 400 * 3)
        tools = [int(r["tool"]) for r in read_records(self.log)]
        self.assertEqual(tools, list(range(40 - len(tools), 40)))
        active = [
            json.loads(line)["tool"] for line in self.log.read_text().splitlines()
        ]
        self.assertEqual(active[-1], "39")
        self.write(audit, 40, 41)
        self.assertEqual(
            json.loads(self.log.read_text().splitlines()[-1])["tool"], "40"
        )
        self.assertEqual(audit.failures, 0)
        before = {s: Path(f"{self.log}{s}").read_bytes() for s in ("", ".1", ".2")}
        with redirect_stderr(io.StringIO()):
            audit.record(
                client="builder",
                route="r" * 500,
                tool=None,
                elapsed_ms=0,
                outcome="success",
            )
        self.assertEqual(audit.failures, 1)
        after = {s: Path(f"{self.log}{s}").read_bytes() for s in ("", ".1", ".2")}
        self.assertEqual(before, after)

    def test_files_stay_private(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        self.assertEqual(self.log.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        self.write(audit, 1, 2)
        backup = Path(f"{self.log}.1")
        backup.write_text("{}\n")
        backup.chmod(0o644)
        self.write(audit, 2, 4)
        self.assertEqual(Path(f"{self.log}.2").read_text(), "{}\n")
        for suffix in ("", ".1", ".2"):
            mode = Path(f"{self.log}{suffix}").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600, suffix)

    def test_backups_tidied_without_rotation(self):
        self.log.parent.mkdir()
        wide, large = Path(f"{self.log}.1"), Path(f"{self.log}.2")
        wide.write_text("{}\n")
        wide.chmod(0o644)
        large.write_bytes(b"x" * 1000)
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        self.assertEqual(wide.stat().st_mode & 0o777, 0o600)
        self.assertFalse(large.exists())
        self.write(audit, 1, 3)
        wide.chmod(0o644)
        with (
            patch.object(poolhouse.os, "fchmod", side_effect=PermissionError),
            patch.object(poolhouse.os, "unlink", side_effect=PermissionError),
            redirect_stderr(io.StringIO()),
        ):
            self.write(audit, 3, 4)
        self.assertEqual(audit.failures, 1)
        self.assertEqual(large.read_text(), "{}\n")
        self.assertEqual(large.stat().st_mode & 0o777, 0o644)
        self.write(audit, 4, 5)
        self.assertEqual(large.stat().st_mode & 0o777, 0o600)
        self.assertEqual(audit.failures, 1)

    def test_failed_chmod_during_rotation_leaves_backups_private(self):
        self.write(poolhouse.AuditLog(self.log, max_bytes=400), 0, 3)
        oversized, wide = Path(f"{self.log}.1"), Path(f"{self.log}.2")
        oversized.write_bytes(b"x" * 1000)
        wide.write_text("{}\n")
        for backup in (oversized, wide):
            backup.chmod(0o644)
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=3)
        with patch.object(poolhouse.os, "fchmod", side_effect=PermissionError):
            self.write(audit, 3, 4)
        self.assertFalse(Path(f"{self.log}.2").exists())
        self.assertFalse(Path(f"{self.log}.3").exists())
        for generation in self.log.parent.iterdir():
            info = generation.stat()
            self.assertEqual(info.st_mode & 0o777, 0o600, generation)
            self.assertLessEqual(info.st_size, audit.max_bytes, generation)
        self.assertEqual(
            [r["tool"] for r in read_records(self.log)], ["0", "1", "2", "3"]
        )
        self.assertEqual(audit.failures, 0)

    def test_refuses_active_file_that_is_not_private(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        kept = self.log.read_bytes()
        for mode in (0o640, 0o604):
            with self.subTest(mode=oct(mode)):
                self.log.chmod(mode)
                with redirect_stderr(io.StringIO()):
                    self.write(audit, 1, 2)
                self.assertEqual(self.log.read_bytes(), kept)
                self.assertEqual(self.log.stat().st_mode & 0o777, mode)
        self.assertEqual(audit.failures, 2)
        self.log.chmod(0o600)
        self.write(audit, 2, 3)
        self.assertEqual([r["tool"] for r in read_records(self.log)], ["0", "2"])

    def test_swapped_backup_is_not_followed(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        target = self.root / "wrapper"
        target.write_text("#!/bin/sh\n")
        target.chmod(0o755)
        backup = Path(f"{self.log}.1")
        backup.write_text("{}\n")
        backup.chmod(0o644)
        real = os.lstat

        def swap(name, *args, **kwargs):
            info = real(name, *args, **kwargs)
            if name == backup.name and not backup.is_symlink():
                # Replace the checked backup before its permissions change.
                backup.unlink()
                backup.symlink_to(target)
            return info

        audit.untidy = True
        with patch.object(poolhouse.os, "lstat", side_effect=swap):
            self.write(audit, 1, 2)
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        self.assertEqual(target.read_text(), "#!/bin/sh\n")
        self.assertFalse(os.path.lexists(backup))
        self.assertEqual(audit.failures, 0)

    def test_oversize_fragment_rotates_without_repair_read(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400)
        self.write(audit, 0, 1)
        self.log.write_bytes(b"x" * 401)
        with patch.object(poolhouse.os, "pread") as read:
            self.write(audit, 1, 2)
        read.assert_not_called()
        self.assertEqual(audit.failures, 0)
        self.assertEqual([r["tool"] for r in read_records(self.log)], ["1"])

    def test_backup_inspection_error_keeps_records_and_retries(self):
        for operation in ("open", "fstat"):
            with self.subTest(operation=operation):
                audit = poolhouse.AuditLog(self.log, max_bytes=400)
                self.log.parent.mkdir(exist_ok=True)
                backup = Path(f"{self.log}.1")
                backup.write_bytes(b"{}\n")
                backup.chmod(0o600)
                original = getattr(os, operation)

                def inspect(arg, *args, **kwargs):
                    if operation == "open" and arg == backup.name:
                        raise OSError(errno.EIO, "temporary read failure")
                    result = original(arg, *args, **kwargs)
                    if operation == "fstat" and result.st_ino == backup.stat().st_ino:
                        raise OSError(errno.EIO, "temporary read failure")
                    return result

                with patch.object(poolhouse.os, operation, side_effect=inspect), redirect_stderr(io.StringIO()):
                    self.write(audit, 0, 1)
                self.assertEqual(audit.failures, 1)
                self.assertTrue(audit.untidy)
                self.assertEqual(backup.read_bytes(), b"{}\n")
                self.write(audit, 1, 2)
                self.assertFalse(audit.untidy)
                self.assertEqual(backup.read_bytes(), b"{}\n")

    def test_rejects_zero_backups(self):
        with self.assertRaises(ValueError):
            poolhouse.AuditLog(self.log, backups=0)

    def test_short_write_leaves_no_fragment(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        real = os.write
        with (
            patch.object(poolhouse.os, "write", lambda fd, b: real(fd, b[:10])),
            redirect_stderr(io.StringIO()),
        ):
            self.write(audit, 1, 2)
        self.write(audit, 2, 3)
        self.assertEqual(audit.failures, 1)
        self.assertEqual([r["tool"] for r in read_records(self.log)], ["0", "2"])

    def short_write_without_rollback(self, audit, start):
        real = os.write
        with (
            patch.object(poolhouse.os, "write", lambda fd, b: real(fd, b[:10])),
            patch.object(
                poolhouse.os, "ftruncate", side_effect=OSError(errno.EIO, "x")
            ),
            redirect_stderr(io.StringIO()),
        ):
            self.write(audit, start, start + 1)

    def test_failed_rollback_is_repaired_on_next_record(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        self.short_write_without_rollback(audit, 1)
        self.assertEqual(audit.failures, 1)
        self.assertFalse(self.log.read_bytes().endswith(b"\n"))
        self.write(audit, 2, 3)
        self.assertEqual(audit.failures, 1)
        lines = self.log.read_text().splitlines()
        self.assertEqual([json.loads(line)["tool"] for line in lines], ["0", "2"])

    def test_fresh_log_repairs_fragment_after_restart(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        self.short_write_without_rollback(audit, 1)
        self.assertEqual(audit.failures, 1)
        restarted = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(restarted, 2, 3)
        self.assertEqual(restarted.failures, 0)
        lines = self.log.read_text().splitlines()
        self.assertEqual([json.loads(line)["tool"] for line in lines], ["0", "2"])

    def test_pending_repair_leaves_replaced_active_file_intact(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        self.short_write_without_rollback(audit, 1)
        self.assertEqual(audit.failures, 1)
        replacement = self.log.parent / "replacement"
        records = [
            {"time": "2026-01-01T00:00:00Z", "tool": "a", "outcome": "success"},
            {"time": "2026-01-01T00:00:01Z", "tool": "b", "outcome": "success"},
        ]
        fd = os.open(replacement, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.writelines(json.dumps(r) + "\n" for r in records)
        os.replace(replacement, self.log)
        self.write(audit, 2, 3)
        self.assertEqual(audit.failures, 1)
        lines = self.log.read_text().splitlines()
        parsed = [json.loads(line) for line in lines]
        self.assertEqual(parsed[:2], records)
        self.assertEqual([r["tool"] for r in parsed], ["a", "b", "2"])

    def test_failing_repair_skips_record_until_it_succeeds(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        self.short_write_without_rollback(audit, 1)
        with (
            patch.object(
                poolhouse.os, "ftruncate", side_effect=OSError(errno.EIO, "x")
            ),
            redirect_stderr(io.StringIO()),
        ):
            self.write(audit, 2, 3)
        self.assertEqual(audit.failures, 2)
        self.assertNotIn(b'"2"', self.log.read_bytes())
        self.assertFalse(self.log.read_bytes().endswith(b"\n"))
        self.write(audit, 3, 4)
        self.assertEqual(audit.failures, 2)
        lines = self.log.read_text().splitlines()
        self.assertEqual([json.loads(line)["tool"] for line in lines], ["0", "3"])

    def check_short_read_keeps_records(self, short):
        audit = poolhouse.AuditLog(self.log, max_bytes=800, backups=2)
        self.write(audit, 0, 2)
        self.short_write_without_rollback(audit, 2)
        self.assertEqual(audit.failures, 1)
        before = self.log.read_bytes()
        self.assertFalse(before.endswith(b"\n"))
        restarted = poolhouse.AuditLog(self.log, max_bytes=800, backups=2)
        real = os.pread

        def pread(fd, length, offset):
            return short(real, fd, length, offset)

        with (
            patch.object(poolhouse.os, "pread", side_effect=pread),
            redirect_stderr(io.StringIO()) as errors,
        ):
            self.write(restarted, 3, 4)
        self.assertEqual(restarted.failures, 1)
        self.assertEqual(
            errors.getvalue(),
            "Poolhouse: audit log write failed; calls continue unrecorded.\n",
        )
        self.assertEqual(self.log.read_bytes(), before)
        self.write(restarted, 4, 5)
        self.assertEqual(restarted.failures, 1)
        lines = self.log.read_text().splitlines()
        self.assertEqual([json.loads(line)["tool"] for line in lines], ["0", "1", "4"])
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        self.assertLessEqual(self.log.stat().st_size, 800)

    def test_short_full_read_during_repair_keeps_complete_records(self):
        self.check_short_read_keeps_records(
            lambda real, fd, length, offset: (
                real(fd, 10, offset) if length > 1 else real(fd, length, offset)
            )
        )

    def test_empty_tail_read_during_repair_keeps_complete_records(self):
        self.check_short_read_keeps_records(
            lambda real, fd, length, offset: (
                b"" if length == 1 else real(fd, length, offset)
            )
        )

    def test_refuses_directory_others_can_write(self):
        shared = self.root / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        audit = poolhouse.AuditLog(shared / "calls.log")
        with redirect_stderr(io.StringIO()) as errors:
            self.write(audit, 0, 2)
        self.assertEqual(audit.failures, 2)
        self.assertEqual(
            errors.getvalue(),
            "Poolhouse: audit log write failed; calls continue unrecorded.\n",
        )
        self.assertEqual(os.listdir(shared), [])
        shared.chmod(0o770)
        self.write(audit, 2, 3)
        self.assertEqual(audit.failures, 2)
        self.assertEqual([r["tool"] for r in read_records(audit.path)], ["2"])

    def test_operations_stay_in_opened_directory(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 3)
        moved, real, swapped = self.root / "moved", os.lstat, []

        def swap_then_lstat(name, *args, **kwargs):
            # Replace the log's directory after record has opened it.
            if not swapped:
                swapped.append(name)
                os.rename(self.log.parent, moved)
                self.log.parent.mkdir(mode=0o700)
            return real(name, *args, **kwargs)

        with patch.object(poolhouse.os, "lstat", side_effect=swap_then_lstat):
            self.write(audit, 3, 4)
        self.assertEqual(len(swapped), 1)
        self.assertEqual(audit.failures, 0)
        self.assertEqual(os.listdir(self.log.parent), [])
        self.assertEqual(
            [r["tool"] for r in read_records(moved / "calls.log")],
            ["0", "1", "2", "3"],
        )
        self.assertEqual(
            (moved / "calls.log").read_text().count("\n"), 1, "rotated in place"
        )

    def test_replaced_directory_is_tidied(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 1)
        self.log.parent.rename(self.root / "moved")
        self.log.parent.mkdir(mode=0o700)
        wide, large = Path(f"{self.log}.1"), Path(f"{self.log}.2")
        wide.write_text("{}\n")
        wide.chmod(0o644)
        large.write_bytes(b"x" * 1000)
        large.chmod(0o600)
        self.write(audit, 1, 2)
        self.assertEqual(audit.failures, 0)
        self.assertEqual(wide.stat().st_mode & 0o777, 0o600)
        self.assertFalse(large.exists())
        lines = self.log.read_text().splitlines()
        self.assertEqual([json.loads(line)["tool"] for line in lines], ["1"])

    def test_setup_failure_closes_descriptor(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        real, opened = os.open, []

        def capture(*args, **kwargs):
            opened.append(real(*args, **kwargs))
            return opened[-1]

        self.log.parent.mkdir(mode=0o700)
        self.log.touch(mode=0o600)
        self.log.chmod(0o640)
        with (
            patch.object(poolhouse.os, "open", capture),
            redirect_stderr(io.StringIO()),
        ):
            self.write(audit, 0, 2)
        # Each record opens the directory and then the file.
        self.assertEqual(len(opened), 2 * audit.failures)
        self.assertEqual(audit.failures, 2)
        for fd in opened:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_rotation_drops_unsafe_backups(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        target = self.root / "elsewhere"
        target.write_text("kept\n")
        self.write(audit, 0, 1)
        Path(f"{self.log}.1").symlink_to(target)
        self.write(audit, 1, 4)
        self.assertFalse(Path(f"{self.log}.2").is_symlink())
        self.assertEqual(target.read_text(), "kept\n")
        Path(f"{self.log}.1").write_bytes(b"x" * 1000)
        self.write(audit, 4, 7)
        self.assertFalse(Path(f"{self.log}.2").exists())
        self.assertEqual(len(read_records(self.log)), 4)
        self.assertEqual(audit.failures, 0)

    def record_fixed(self, audit):
        audit.record(
            client="builder",
            route="tools",
            tool="ok",
            elapsed_ms=0,
            outcome="success",
        )

    def record_with_backup_lookup_error(self, audit):
        moved, real, injected = Path(f"{self.log}.2"), os.lstat, []

        def fail_once(name, *args, **kwargs):
            if name == moved.name and not injected:
                injected.append(name)
                raise OSError(errno.EIO, "transient metadata failure")
            return real(name, *args, **kwargs)

        with (
            patch.object(poolhouse.os, "lstat", side_effect=fail_once),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.record_fixed(audit)
        self.assertEqual(len(injected), 1)
        self.assertEqual(audit.failures, 1)
        self.assertTrue(audit.untidy)
        warning = stderr.getvalue()
        self.assertEqual(
            warning, "Poolhouse: audit log write failed; calls continue unrecorded.\n"
        )
        for data in ("builder", "tools", "ok", "success"):
            self.assertNotIn(data, warning)
        self.record_fixed(audit)
        self.assertFalse(audit.untidy)
        self.assertEqual(audit.failures, 1)
        for name in audit.names:
            with suppress(FileNotFoundError):
                info = os.lstat(self.log.parent / name)
                self.assertTrue(stat.S_ISREG(info.st_mode), name)
                self.assertLessEqual(info.st_size, audit.max_bytes, name)
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o600, name)
        lines = self.log.read_text().splitlines()
        self.assertEqual([json.loads(line)["tool"] for line in lines], ["ok"])

    def test_backup_lookup_error_retries_oversized_backup(self):
        prior = poolhouse.AuditLog(self.log, max_bytes=1000)
        for _ in range(11):
            self.record_fixed(prior)
        self.assertEqual(Path(f"{self.log}.1").stat().st_size, 1000)
        self.assertEqual(self.log.stat().st_size, 375)
        self.assertFalse(Path(f"{self.log}.2").exists())
        audit = poolhouse.AuditLog(self.log, max_bytes=400)
        self.record_with_backup_lookup_error(audit)
        self.assertFalse(Path(f"{self.log}.2").exists())

    def test_backup_lookup_error_retries_wide_backup(self):
        audit = poolhouse.AuditLog(self.log, max_bytes=400)
        for _ in range(6):
            self.record_fixed(audit)
        wide = Path(f"{self.log}.1")
        self.assertEqual(wide.stat().st_size, 375)
        self.assertEqual(self.log.stat().st_size, 375)
        wide.chmod(0o644)
        self.record_with_backup_lookup_error(audit)
        self.assertEqual(Path(f"{self.log}.2").stat().st_size, 375)

    def generations(self):
        kept = {}
        for suffix in ("", ".1", ".2"):
            with suppress(FileNotFoundError):
                lines = Path(f"{self.log}{suffix}").read_text().splitlines()
                kept[suffix] = [json.loads(line)["tool"] for line in lines]
        return kept

    def rotate_with_lookup_error(self, suffix):
        audit = poolhouse.AuditLog(self.log, max_bytes=400, backups=2)
        self.write(audit, 0, 9)
        before = {"": ["6", "7", "8"], ".1": ["3", "4", "5"], ".2": ["0", "1", "2"]}
        self.assertEqual(self.generations(), before)
        target, real, injected = Path(f"{self.log}{suffix}"), os.lstat, []

        def rotating():
            frame = sys._getframe(2)
            while frame:
                if frame.f_code is poolhouse.AuditLog.rotate.__code__:
                    return True
                frame = frame.f_back
            return False

        def fail_once(name, *args, **kwargs):
            if name == target.name and not injected and rotating():
                injected.append(name)
                raise OSError(errno.EIO, "transient metadata failure")
            return real(name, *args, **kwargs)

        with (
            patch.object(poolhouse.os, "lstat", side_effect=fail_once),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.write(audit, 9, 10)
        self.assertEqual(len(injected), 1)
        self.assertEqual(audit.failures, 1)
        self.assertTrue(audit.untidy)
        warning = stderr.getvalue()
        self.assertEqual(
            warning, "Poolhouse: audit log write failed; calls continue unrecorded.\n"
        )
        for data in ("builder", '"r"', "9", "success"):
            self.assertNotIn(data, warning)
        failed = self.generations()
        self.write(audit, 10, 11)
        self.assertEqual(audit.failures, 1)
        self.assertFalse(audit.untidy)
        after = {"": ["10"], ".1": ["6", "7", "8"], ".2": ["3", "4", "5"]}
        self.assertEqual(self.generations(), after)
        for name in audit.names:
            info = os.lstat(self.log.parent / name)
            self.assertTrue(stat.S_ISREG(info.st_mode), name)
            self.assertLessEqual(info.st_size, audit.max_bytes, name)
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o600, name)
        return failed

    def test_active_lookup_error_during_rotation_keeps_records(self):
        # Rotation moved .1 to .2, dropping the oldest copy as usual, then stopped.
        failed = self.rotate_with_lookup_error("")
        self.assertEqual(failed, {"": ["6", "7", "8"], ".2": ["3", "4", "5"]})

    def test_backup_lookup_error_during_rotation_keeps_records(self):
        failed = self.rotate_with_lookup_error(".1")
        before = {"": ["6", "7", "8"], ".1": ["3", "4", "5"], ".2": ["0", "1", "2"]}
        self.assertEqual(failed, before)
