import asyncio
import io
import json
import os
import plistlib
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import (
    ExitStack,
    contextmanager,
    nullcontext,
    redirect_stderr,
    redirect_stdout,
)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from mcp.types import ErrorData

import demo
import management
import onboarding
import poolhouse

FLAKY = (
    "import os,threading,time,runpy,sys\n"
    "def watch():\n"
    "    while not os.path.exists(sys.argv[1]): time.sleep(.03)\n"
    "    os.unlink(sys.argv[1])\n"
    "    os._exit(4)\n"
    "threading.Thread(target=watch,daemon=True).start()\n"
    "runpy.run_path(sys.argv[2],run_name='__main__')\n"
)


def report(body, entries, instance=None):
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "http://localhost"),
        headers={"Content-Type": "application/json"},
        stream=httpx.ByteStream(body),
    )
    with (
        patch.object(httpx, "stream", return_value=nullcontext(response)),
        redirect_stdout(io.StringIO()) as output,
    ):
        code = management.status(poolhouse.AUTHORITY, entries, instance)
    return code, output.getvalue()


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://" + poolhouse.AUTHORITY,
    )


class TestRegistry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.path = self.home / ".config/poolhouse/servers.json"
        self.example = demo.ROOT / "examples/context7.json"

    def edit(self, **kwargs):
        with redirect_stdout(io.StringIO()) as output:
            management.edit(self.path, SimpleNamespace(**kwargs), poolhouse.validate)
        return output.getvalue()

    def test_add_and_remove(self):
        self.edit(action="add", file=self.example, client=["editor", "terminal"])
        self.assertEqual(
            management.load(self.path)["context7"]["clients"], ["editor", "terminal"]
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.edit(action="add", file=demo.ROOT / "examples/github.json", client=None)
        self.assertIn(
            "old route remains active", self.edit(action="remove", name="context7")
        )
        self.assertEqual(list(management.load(self.path)), ["github"])
        self.edit(action="remove", name="github")
        self.assertEqual(management.load(self.path), {})

    def test_bad_edits_keep_registry(self):
        self.edit(action="add", file=self.example, client=None)
        original = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.edit(action="add", file=self.example, client=["editor"])
        with self.assertRaises(ValueError):
            self.edit(action="remove", name="absent")
        other = self.home / "bad.json"
        for value in ['{"one":', '{"a":1,"a":2}', '{"a":{"command":"x","clients":[]}}']:
            other.write_text(value)
            with self.assertRaises(ValueError):
                self.edit(action="add", file=other, client=None)
        self.assertEqual(original, self.path.read_bytes())

    def test_status_is_not_fooled_by_another_gateway(self):
        saved = {"docs": {}}

        def check(payload, entries=saved):
            payload.setdefault("registry", management.revision(entries))
            return report(json.dumps(payload).encode(), entries)[0]

        up = {"docs": {"state": "up", "restarts": 0}}
        self.assertEqual(check({"status": "ok", "servers": {}}), 1)
        self.assertEqual(check({"service": "poolhouse"}), 1)
        for servers in ([], {"docs": None}, {"docs": {}},
                        {"docs": {"state": "up"}}, {"docs": {"restarts": 1}},
                        {"docs": {"state": "up", "restarts": True}}):
            with self.subTest(servers=servers):
                self.assertEqual(check({"service": "poolhouse", "servers": servers}), 1)
        valid = management.revision(saved)
        for registry in (None, 7, "changed", valid.upper(), valid[:-1], valid + "0"):
            with self.subTest(registry=registry):
                self.assertEqual(
                    check({"service": "poolhouse", "servers": up, "registry": registry}), 1
                )
        self.assertEqual(
            report(json.dumps({"service": "poolhouse", "servers": up}).encode(), saved)[0], 1
        )
        for state, expected in [("retrying", 2), ("up", 0), ("check environment", 2),
                                ("starting", 2), ("down", 2)]:
            with self.subTest(state=state):
                self.assertEqual(
                    check({"service": "poolhouse",
                           "servers": {"docs": {"state": state, "restarts": 0}}}),
                    expected,
                )
        other = management.revision({"docs": {"command": "other"}})
        self.assertEqual(
            check({"service": "poolhouse", "servers": up, "registry": other}), 2
        )
        self.assertEqual(
            check({"service": "poolhouse", "servers": {}}), 2
        )
        self.assertEqual(
            check({"service": "poolhouse", "servers": up}, {"docs": {}, "more": {}}), 2
        )

    @unittest.skipUnless(sys.platform == "darwin", "macOS login agent")
    def test_launch_agent_lifecycle(self):
        env = self.home / "service.env"
        env.write_text("")
        env.chmod(0o600)
        args = SimpleNamespace(env_file=env, wrapper=None)
        label = management.LABEL
        domain = f"gui/{os.getuid()}"
        plist = self.home / "Library/LaunchAgents" / (label + ".plist")

        def run(action, loaded):
            args.action = action
            launch.return_value = loaded
            management.service(args, self.path, poolhouse.AUTHORITY)

        with (
            patch.object(Path, "home", return_value=self.home),
            patch.object(management, "launchctl") as launch,
            patch.object(management, "check_port"),
            redirect_stdout(io.StringIO()) as output,
        ):
            run("install", False)
            self.assertIn(
                "Login service loaded. Check ./poolhouse status for server readiness.",
                output.getvalue(),
            )
            launch.assert_called_with("bootstrap", domain, str(plist))
            data = plistlib.loads(plist.read_bytes())
            self.assertTrue(data["KeepAlive"] and data["RunAtLoad"])
            self.assertEqual(set(data["EnvironmentVariables"]), {"PATH"})
            self.assertIn(str(env.resolve()), data["ProgramArguments"])
            run("restart", True)
            launch.assert_called_with("kickstart", "-k", domain + "/" + label)
            run("stop", True)
            launch.assert_called_with("bootout", domain + "/" + label)
            self.assertTrue(plist.exists())
            run("start", False)
            launch.assert_called_with("bootstrap", domain, str(plist))
            run("uninstall", True)
            self.assertFalse(plist.exists())
            self.assertTrue(env.exists())


class TestRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_monitor_retries_on_stalled_ping(self):
        client = AsyncMock()
        client.closed.wait.side_effect = TimeoutError
        client.send_ping.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await poolhouse.monitor(client, SimpleNamespace(active=0))
        client.send_ping.assert_awaited_once()

    async def test_monitor_accepts_unsupported_ping_and_skips_busy_child(self):
        for active in (0, 1):
            client = AsyncMock()
            client.closed.wait.side_effect = [TimeoutError, True]
            client.send_ping.side_effect = poolhouse.McpError(
                ErrorData(code=-32601, message="Unsupported")
            )
            await poolhouse.monitor(client, SimpleNamespace(active=active))
            self.assertEqual(client.send_ping.await_count, 0 if active else 1)

    async def test_old_request_does_not_suppress_replacement_ping(self):
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def hold(*args):
            entered.set()
            await finish.wait()

        old = poolhouse.Child(SimpleNamespace(handle_request=hold))
        route = poolhouse.Route([b"test"], child=old)
        app = poolhouse.make_app({"/servers/docs/mcp": route}, "rev")
        scope = {
            "type": "http", "method": "POST", "path": "/servers/docs/mcp",
            "query_string": b"",
            "headers": [(b"host", poolhouse.AUTHORITY.encode()), (b"authorization", b"test")],
        }
        task = asyncio.create_task(app(scope, None, None))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            self.assertEqual(old.active, 1)
            route.child = poolhouse.Child(AsyncMock())
            client = AsyncMock()
            client.closed.wait.side_effect = [TimeoutError, True]
            await poolhouse.monitor(client, route.child)
            client.send_ping.assert_awaited_once()
        finally:
            finish.set()
            await task
        self.assertEqual((old.active, route.child.active), (0, 0))

    async def test_one_child_restarts_without_disturbing_others(self):
        entry = {
            "command": sys.executable,
            "args": [str(demo.ROOT / "examples/float.py")],
            "clients": ["builder"],
        }
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "stop"
            script = Path(directory) / "flaky.py"
            script.write_text(FLAKY)
            flaky = dict(entry, args=[str(script), str(marker), entry["args"][0]])
            servers = {
                "poolside": entry,
                "flaky": flaky,
                "missing": dict(entry, command=str(Path(directory) / "absent")),
                "unconfigured": dict(entry, env=["REQUIRED_SETTING"]),
            }
            token = secrets.token_hex(32)
            async with (
                asyncio.timeout(30),
                poolhouse.gateway(servers, {"POOLHOUSE_BUILDER": token}) as app,
            ):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://" + poolhouse.AUTHORITY
                ) as http:

                    async def health():
                        result = await http.get("/healthz")
                        self.assertEqual(result.status_code, 200)
                        self.assertNotIn(token, result.text)
                        return result.json()["servers"]

                    initial = await health()
                    self.assertEqual(initial["flaky"]["state"], "up")
                    self.assertEqual(initial["missing"]["state"], "retrying")
                    self.assertEqual(
                        initial["unconfigured"]["state"], "check environment"
                    )
                    self.assertEqual(
                        (
                            await http.get(
                                "/healthz", headers={"Origin": "https://example.org"}
                            )
                        ).status_code,
                        403,
                    )
                    pid = await demo.visit("before", token, transport)
                    marker.touch()
                    while (await health())["flaky"]["state"] == "up":
                        await asyncio.sleep(0.03)
                    unavailable = await http.post(
                        "/servers/flaky/mcp",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    self.assertEqual(unavailable.status_code, 503)
                    self.assertEqual(await demo.visit("during", token, transport), pid)
                    while (current := await health())["flaky"]["state"] != "up":
                        await asyncio.sleep(0.05)
                    self.assertEqual(current["flaky"]["restarts"], 1)
                    self.assertEqual(current["poolside"]["restarts"], 0)
                    self.assertEqual(await demo.visit("after", token, transport), pid)


class TestReadiness(unittest.IsolatedAsyncioTestCase):
    def float_entry(self, **changes):
        return {
            "command": sys.executable,
            "args": [str(demo.ROOT / "examples/float.py")],
            "clients": ["builder"],
        } | changes

    async def probe(self, http):
        ready = await http.get("/readyz")
        health = await http.get("/healthz")
        for result in (ready, health):
            self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(list(health.json()), ["service", "registry", "servers"])
        self.assertEqual(health.json()["servers"], ready.json()["servers"])
        return ready, health

    async def test_readyz_reports_each_route_state(self):
        registry = management.revision({"docs": {}})
        states = {
            "docs": ("starting", 0),
            "later": ("starting", 2),
            "notes": ("up", 0),
            "search": ("check environment", 0),
            "tasks": ("retrying", 1),
            "files": ("down", 3),
        }
        routes = {
            f"/servers/{name}/mcp": poolhouse.Route([b"x"], state=state, restarts=count)
            for name, (state, count) in states.items()
        }
        servers = {
            name: {"state": state, "restarts": count}
            for name, (state, count) in states.items()
        }
        async with client(poolhouse.make_app(routes, registry)) as http:
            ready, health = await self.probe(http)
            self.assertEqual(ready.status_code, 503)
            self.assertEqual(
                ready.json(),
                {
                    "service": "poolhouse",
                    "registry": registry,
                    "ready": False,
                    "unavailable": ["docs", "files", "later", "search", "tasks"],
                    "servers": servers,
                },
            )
            self.assertEqual(
                health.json(),
                {"service": "poolhouse", "registry": registry, "servers": servers},
            )
            for route in routes.values():
                route.state = "up"
            ready, _ = await self.probe(http)
            self.assertEqual(ready.status_code, 200)
            self.assertEqual(
                (ready.json()["ready"], ready.json()["unavailable"]), (True, [])
            )
            self.assertEqual(ready.json()["servers"]["files"], {"state": "up", "restarts": 3})
            self.assertEqual(
                (await http.get("/readyz", headers={"Origin": "https://example.org"})).status_code,
                403,
            )
            self.assertEqual(
                (await http.get("/readyz", headers={"Host": "localhost"})).status_code, 403
            )
            self.assertEqual((await http.get("/readyz?full=1")).status_code, 404)
            for method in ("POST", "PUT", "DELETE"):
                self.assertEqual((await http.request(method, "/readyz")).status_code, 404)
        async with client(poolhouse.make_app({}, registry)) as http:
            ready, _ = await self.probe(http)
            self.assertEqual(ready.status_code, 200)
            self.assertEqual(
                ready.json(),
                {"service": "poolhouse", "registry": registry, "ready": True,
                 "unavailable": [], "servers": {}},
            )

    async def test_one_failing_child_degrades_only_itself(self):
        token = secrets.token_hex(32)
        setting = secrets.token_hex(16)
        guest = "guest" + secrets.token_hex(8)
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "stop"
            script = Path(directory) / "flaky.py"
            script.write_text(FLAKY)
            float_path = str(demo.ROOT / "examples/float.py")
            servers = {
                "poolside": self.float_entry(),
                "calm": self.float_entry(env=["CALM_SETTING"]),
                "flaky": self.float_entry(args=[str(script), str(marker), float_path]),
            }
            environ = {"POOLHOUSE_BUILDER": token, "CALM_SETTING": setting}
            async with (
                asyncio.timeout(30),
                poolhouse.gateway(servers, environ) as app,
                client(app) as http,
            ):

                async def flaky_state():
                    return (await http.get("/healthz")).json()["servers"]["flaky"]

                ready, health = await self.probe(http)
                self.assertEqual(ready.status_code, 200)
                self.assertEqual(ready.json()["unavailable"], [])
                self.assertEqual(report(health.content, servers)[0], 0)
                await demo.visit(guest, token, http._transport)
                marker.touch()
                while (await flaky_state())["state"] != "retrying":
                    await asyncio.sleep(0.03)
                ready, health = await self.probe(http)
                self.assertEqual(ready.status_code, 503)
                self.assertFalse(ready.json()["ready"])
                self.assertEqual(ready.json()["unavailable"], ["flaky"])
                self.assertEqual(
                    ready.json()["servers"],
                    {
                        "calm": {"state": "up", "restarts": 0},
                        "flaky": {"state": "retrying", "restarts": 0},
                        "poolside": {"state": "up", "restarts": 0},
                    },
                )
                code, output = report(health.content, servers)
                self.assertEqual(code, 2)
                lines = output.splitlines()
                self.assertIn("calm  up  restarts=0", lines)
                self.assertIn("poolside  up  restarts=0", lines)
                self.assertIn("flaky  retrying  restarts=0", lines)
                for secret in (token, setting, guest):
                    for text in (ready.text, health.text, output):
                        self.assertNotIn(secret, text)
                while (await flaky_state())["state"] != "up":
                    await asyncio.sleep(0.05)
                ready, health = await self.probe(http)
                self.assertEqual(ready.status_code, 200)
                self.assertEqual(ready.json()["unavailable"], [])
                self.assertEqual(
                    ready.json()["servers"]["flaky"], {"state": "up", "restarts": 1}
                )
                code, output = report(health.content, servers)
                self.assertEqual(code, 0)
                self.assertIn("flaky  up  restarts=1", output.splitlines())

    async def test_missing_setting_is_not_ready(self):
        token = secrets.token_hex(32)
        servers = {"unconfigured": self.float_entry(env=["REQUIRED_SETTING"])}
        async with (
            asyncio.timeout(10),
            poolhouse.gateway(servers, {"POOLHOUSE_BUILDER": token}) as app,
            client(app) as http,
        ):
            ready, health = await self.probe(http)
        self.assertEqual(ready.status_code, 503)
        self.assertEqual(ready.json()["unavailable"], ["unconfigured"])
        self.assertEqual(
            ready.json()["servers"],
            {"unconfigured": {"state": "check environment", "restarts": 0}},
        )
        code, output = report(health.content, servers)
        self.assertEqual(code, 2)
        self.assertIn("unconfigured  check environment  restarts=0", output.splitlines())
        self.assertNotIn(token, ready.text + output)

    async def test_pending_registry_change_keeps_live_readiness(self):
        live = {"docs": self.float_entry()}
        saved = {"docs": self.float_entry(args=["-c", "pass"])}
        routes = {"/servers/docs/mcp": poolhouse.Route([b"x"], state="up")}
        async with client(poolhouse.make_app(routes, management.revision(live))) as http:
            ready, health = await self.probe(http)
        self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.json()["registry"], management.revision(live))
        self.assertTrue(ready.json()["ready"])
        code, output = report(health.content, saved)
        self.assertEqual(code, 2)
        self.assertIn("Live settings differ", output)
        self.assertIn("docs  up  restarts=0", output.splitlines())
        self.assertEqual(report(health.content, live)[0], 0)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def full_wildcard_holder(port=0):
    """Listen on 0.0.0.0 with a full accept queue. Yield the port.

    macOS resets further loopback connections and Linux lets them time out,
    while a reusable loopback bind beside the listener still succeeds on macOS.
    """
    with ExitStack() as stack:
        holder = stack.enter_context(socket.socket())
        # Like the test HTTP servers, so a port just in TIME_WAIT can be reused.
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("0.0.0.0", port))
        holder.listen(1)
        port = holder.getsockname()[1]
        for _ in range(64):
            try:
                conn = socket.create_connection(("127.0.0.1", port), timeout=0.2)
            except OSError:
                break
            stack.enter_context(conn)
        else:
            raise AssertionError("The accept queue never filled")
        yield port


def systemd_quoted(value):
    """Quote one unit-file value the way systemd reads it back."""
    escaped = value.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def write_registry(path):
    servers = {
        "poolside": {
            "command": sys.executable,
            "args": [str(demo.ROOT / "examples/float.py")],
            "clients": ["builder"],
        }
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(servers))
    return servers


def cli(*argv, serve=None):
    """Run the real CLI in process. Return its exit code and output."""
    output = io.StringIO()
    with (
        patch("sys.argv", ["poolhouse", *map(str, argv)]),
        redirect_stdout(output),
        redirect_stderr(output),
    ):
        try:
            management.main(poolhouse.validate, serve or AsyncMock(), poolhouse.AUTHORITY)
            code = 0
        except SystemExit as exit:
            code = exit.code
    return code, output.getvalue()


class TestInstances(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.wrapper = self.home / "wrapper"
        self.wrapper.touch(mode=0o700)
        self.registry = self.home / "servers.json"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "xdg")})
        )
        self.launch = self.enterContext(patch.object(management, "launchctl"))
        self.ctl = self.enterContext(patch.object(management, "systemctl"))
        self.serve = AsyncMock()

    def write(self, path):
        return write_registry(path)

    def cli(self, *argv):
        return cli(*argv, serve=self.serve)

    def files(self):
        return sorted(p for p in self.home.rglob("*") if p.is_file())

    def program(self, *options):
        return [
            str(self.wrapper.resolve()),
            sys.executable,
            str(management.ROOT / "poolhouse.py"),
            *options,
            "serve",
            str(self.registry),
        ]

    def test_default_selection_is_unchanged(self):
        self.assertEqual(management.label(None), "wtf.poolhouse.gateway")
        self.assertEqual(management.unit(None), "poolhouse.service")
        self.assertEqual(
            management.registry_path(None), self.home / ".config/poolhouse/servers.json"
        )
        self.assertEqual(poolhouse.AUTHORITY, "127.0.0.1:18790")
        expected = {
            "Label": "wtf.poolhouse.gateway",
            "ProgramArguments": self.program(),
            "WorkingDirectory": str(management.ROOT),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "ProcessType": "Background",
            "EnvironmentVariables": {"PATH": os.environ["PATH"]},
        }
        for port in (None, 18790):
            agent = management.make_agent(self.registry, None, self.wrapper, None, port)
            self.assertEqual(plistlib.dumps(agent), plistlib.dumps(expected))
            unit = management.make_unit(self.registry, None, self.wrapper, None, port)
            self.assertEqual(
                unit,
                "[Unit]\nDescription=Poolhouse local MCP gateway\n\n[Service]\n"
                f"Type=exec\nWorkingDirectory={str(management.ROOT).replace('%', '%%')}\n"
                f"Environment={systemd_quoted('PATH=' + os.environ['PATH'])}\n"
                "ExecStart=:" + " ".join(map(systemd_quoted, self.program())) + "\n"
                "SuccessExitStatus=143\nRestart=always\nRestartSec=30s\n\n"
                "[Install]\nWantedBy=default.target\n",
            )

    def test_unit_escapes_percent_in_path(self):
        with patch.dict(os.environ, {"PATH": "/opt/tools%dev/bin:/usr/bin"}):
            unit = management.make_unit(self.registry, None, self.wrapper, None, None)
        self.assertIn('\nEnvironment="PATH=/opt/tools%%dev/bin:/usr/bin"\n', unit)
        self.assertNotIn("tools%dev", unit)

    def test_named_instance_has_its_own_identity(self):
        self.assertEqual(management.label("b"), "wtf.poolhouse.gateway.b")
        self.assertEqual(management.unit("b"), "poolhouse-b.service")
        self.assertEqual(
            management.registry_path("b"),
            self.home / ".config/poolhouse/instances/b/servers.json",
        )
        agent = management.make_agent(self.registry, None, self.wrapper, "b", 18791)
        self.assertEqual(agent["Label"], "wtf.poolhouse.gateway.b")
        self.assertEqual(
            agent["ProgramArguments"],
            self.program("--instance", "b", "--port", "18791"),
        )
        unit = management.make_unit(self.registry, None, self.wrapper, "b", None)
        self.assertIn('"--instance" "b" "serve"', unit)
        self.assertNotIn("--port", unit)
        agent = management.make_agent(self.registry, None, self.wrapper, None, 18791)
        self.assertEqual(agent["Label"], management.LABEL)
        self.assertEqual(agent["ProgramArguments"], self.program("--port", "18791"))

    def test_global_options_parse_before_the_command(self):
        port = free_port()
        servers = self.write(self.registry)
        named = self.write(management.registry_path("b"))
        authority = f"127.0.0.1:{port}"
        agent = management.make_agent(self.registry, None, self.wrapper, "b", port)
        command = agent["ProgramArguments"]
        generated = command[command.index(str(management.ROOT / "poolhouse.py")) + 1 :]
        cases = [
            (("--instance", "b", "--port", port, self.registry), servers, authority, "b"),
            (("--port", port, "--instance", "b", self.registry), servers, authority, "b"),
            ((f"--port={port}", "--instance=b", "serve"), named, authority, "b"),
            (("--instance", "b", "serve"), named, poolhouse.AUTHORITY, "b"),
            ((self.registry,), servers, poolhouse.AUTHORITY, None),
            (("serve", self.registry), servers, poolhouse.AUTHORITY, None),
            (generated, servers, authority, "b"),
        ]
        with patch.object(management, "check_port") as check:
            for argv, entries, address, instance in cases:
                with self.subTest(argv=argv):
                    self.serve.reset_mock()
                    self.assertEqual(self.cli(*argv)[0], 0)
                    check.assert_called_with(address)
                    self.serve.assert_awaited_once_with(
                        entries, authority=address, instance=instance
                    )
        self.write(management.registry_path("serve"))
        code, output = self.cli("--port", port, "--instance", "serve", "list")
        self.assertEqual(code, 0)
        self.assertEqual(
            output.splitlines(),
            [
                str(management.registry_path("serve")),
                f"poolside  builder  http://{authority}/servers/poolside/mcp",
            ],
        )
        code, output = self.cli("--instance", "b", "--port", port, "config", "builder")
        self.assertIn(f"http://{authority}/servers/poolside/mcp", output)

    def test_invalid_instance_or_port_changes_nothing(self):
        self.write(management.registry_path(None))
        before = self.files()
        bad = [
            ("--instance", "B"),
            ("--instance", "-b"),
            ("--instance", "b_c"),
            ("--instance", "a" * 33),
            ("--instance=",),
            ("--port", "80"),
            ("--port", "0"),
            ("--port", "1023"),
            ("--port", "65536"),
            ("--port", "abc"),
            ("--port", "-1"),
            ("--port=",),
            ("--port", "18791", "--port", "18792"),
            ("--instance", "a", "--instance", "b"),
        ]
        for platform in ("darwin", "linux"):
            for options in bad:
                for action in (
                    ["install", "--wrapper", self.wrapper],
                    ["start"], ["restart"], ["stop"], ["uninstall"], ["serve"],
                    ["status"], ["add", demo.ROOT / "examples/custom.json"],
                ):
                    with (
                        self.subTest(platform=platform, argv=options + tuple(action)),
                        patch.object(management.sys, "platform", platform),
                    ):
                        code, output = self.cli(*options, *action)
                        self.assertEqual(code, 1)
                        self.assertIn("Poolhouse:", output)
            code, output = self.cli("--port")
            self.assertEqual(code, 1)
        self.assertEqual(self.files(), before)
        self.launch.assert_not_called()
        self.ctl.assert_not_called()
        self.serve.assert_not_awaited()

    def test_occupied_port_refuses_serve_and_install(self):
        self.write(management.registry_path("x"))
        before = self.files()
        # A wildcard listener also takes loopback connections. On macOS a
        # reusable bind on 127.0.0.1 succeeds beside it, so it needs its own case,
        # and a full accept queue resets the connect probe instead of accepting.
        for host in ("127.0.0.1", "0.0.0.0", "full"):
            with ExitStack() as stack:
                if host == "full":
                    port = stack.enter_context(full_wildcard_holder())
                else:
                    holder = stack.enter_context(socket.socket())
                    holder.bind((host, 0))
                    holder.listen()
                    port = holder.getsockname()[1]
                for platform in ("darwin", "linux"):
                    with patch.object(management.sys, "platform", platform):
                        for action in (["serve"], ["install", "--wrapper", self.wrapper]):
                            with self.subTest(host=host, platform=platform, action=action):
                                code, output = self.cli(
                                    "--instance", "x", "--port", port, *action
                                )
                                self.assertEqual(code, 1)
                                self.assertIn("already in use", output)
        self.assertEqual(self.files(), before)
        self.launch.assert_not_called()
        self.ctl.assert_not_called()
        self.serve.assert_not_awaited()

    def test_hints_address_the_selected_instance(self):
        self.write(management.registry_path("b"))
        code, output = self.cli("--instance", "b", "--port", 18791, "config", "nobody")
        self.assertEqual(code, 1)
        self.assertIn("See ./poolhouse --instance b --port 18791 list.", output)
        entries = {"docs": {"command": "x", "clients": ["editor"]}}
        for command, expected in [
            ("./poolhouse", "./poolhouse config editor"),
            (
                management.prefix("b", 18791),
                "./poolhouse --instance b --port 18791 config editor",
            ),
        ]:
            with redirect_stdout(io.StringIO()) as output:
                onboarding.instructions(entries, command)
            self.assertIn(expected, output.getvalue())
            self.assertIn(f"Check {command} status.", output.getvalue())
        self.assertEqual(management.prefix(None, 18790), "./poolhouse")


class TestStatusIdentity(unittest.TestCase):
    def check(self, payload, instance):
        entries = {"docs": {}}
        payload = {
            "service": "poolhouse",
            "registry": management.revision(entries),
            "servers": {"docs": {"state": "up", "restarts": 0}},
            **payload,
        }
        response = httpx.Response(
            200, request=httpx.Request("GET", "http://localhost"), headers={"Content-Type": "application/json"},
            stream=httpx.ByteStream(json.dumps(payload).encode()),
        )
        with (
            patch.object(httpx, "stream", return_value=nullcontext(response)),
            redirect_stdout(io.StringIO()) as output,
        ):
            code = management.status("127.0.0.1:18791", entries, instance)
        return code, output.getvalue()

    def test_named_status_rejects_another_instance_with_the_same_registry(self):
        for payload in ({}, {"instance": "b"}, {"instance": None}, {"instance": ""}):
            with self.subTest(payload=payload):
                code, output = self.check(payload, "a")
                self.assertEqual(code, 1)
                self.assertIn(
                    "A different Poolhouse instance is listening on 127.0.0.1:18791.",
                    output,
                )
        self.assertEqual(self.check({"instance": "a"}, "a")[0], 0)

    def test_default_status_accepts_only_the_legacy_shape(self):
        self.assertEqual(self.check({}, None)[0], 0)
        for payload in ({"instance": "b"}, {"instance": None}):
            with self.subTest(payload=payload):
                self.assertEqual(self.check(payload, None)[0], 1)

    def test_health_names_only_a_named_instance(self):
        async def fetch(instance):
            app = poolhouse.make_app(
                {}, "rev", authority="127.0.0.1:18791", instance=instance
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18791"
            ) as http:
                return (await http.get("/healthz")).json()

        self.assertEqual(
            asyncio.run(fetch(None)), {"service": "poolhouse", "registry": "rev", "servers": {}}
        )
        self.assertEqual(asyncio.run(fetch("b"))["instance"], "b")


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(self.server.payload).encode()
        self.send_response(200 if self.server.payload else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Stream(BaseHTTPRequestHandler):
    """A foreign app whose catch-all route keeps sending bytes."""

    def do_GET(self):
        content_type, delay = self.server.payload
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        try:
            for _ in range(2000):
                self.wfile.write(b"data: tick\n\n" * (1 if delay else 1000))
                self.wfile.flush()
                time.sleep(delay)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class TestInstanceServices(unittest.TestCase):
    """Service actions with launchctl and systemctl replaced by in-memory fakes."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.wrapper = self.home / "wrapper"
        self.wrapper.touch(mode=0o700)
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "xdg")})
        )
        self.enterContext(
            patch.object(management, "launchctl", side_effect=self.launchctl)
        )
        self.enterContext(
            patch.object(management, "systemctl", side_effect=self.systemctl)
        )
        self.calls = []
        self.loaded = set()
        self.ports = {"a": free_port(), "b": free_port()}
        for name in self.ports:
            write_registry(management.registry_path(name))

    def launchctl(self, *args, check=True):
        self.calls.append(args)
        if args[0] == "print":
            return args[1].rsplit("/", 1)[1] in self.loaded
        if args[0] == "bootstrap":
            self.loaded.add(plistlib.loads(Path(args[2]).read_bytes())["Label"])
        if args[0] == "bootout":
            self.loaded.discard(args[1].rsplit("/", 1)[1])
        return True

    def systemctl(self, *args):
        self.calls.append(args)
        if args[0] == "show":
            path = self.home / "xdg/systemd/user" / args[-1]
            return {
                "LoadState": "loaded" if path.exists() else "not-found",
                "FragmentPath": str(path),
                "ActiveState": "inactive",
            }[args[2]]
        return ""

    def file(self, platform, name):
        if platform == "darwin":
            return self.home / "Library/LaunchAgents" / (management.label(name) + ".plist")
        return self.home / "xdg/systemd/user" / management.unit(name)

    def ident(self, platform, name):
        return management.label(name) if platform == "darwin" else management.unit(name)

    def run_cli(self, name, *argv, port=None):
        options = ["--instance", name] + (["--port", port] if port else [])
        return cli(*options, *argv)

    def ready(self, name):
        return f"Check ./poolhouse --instance {name} --port {self.ports[name]} status for server readiness."

    def install(self, name):
        code, output = self.run_cli(
            name, "install", "--wrapper", self.wrapper, port=self.ports[name]
        )
        self.assertEqual(code, 0, output)
        self.assertIn(self.ready(name), output)

    def mutations(self):
        return [c for c in self.calls if c[0] not in ("print", "show")]

    def listener(self, payload, host="127.0.0.1", handler=Health):
        server = ThreadingHTTPServer((host, self.ports["a"]), handler)
        server.payload = payload
        thread = threading.Thread(
            target=server.serve_forever, args=(0.05,), daemon=True
        )
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join()

        return close

    def test_actions_on_one_instance_leave_the_other_alone(self):
        for platform in ("darwin", "linux"):
            with (
                self.subTest(platform=platform),
                patch.object(management.sys, "platform", platform),
            ):
                self.install("a")
                self.install("b")
                other = self.file(platform, "b").read_bytes()
                registry = management.registry_path("b").read_bytes()
                self.assertIn(b"--port", self.file(platform, "a").read_bytes())
                self.calls.clear()
                for action in ("stop", "start", "restart", "uninstall"):
                    code, output = self.run_cli("a", action)
                    self.assertEqual(code, 0, output)
                self.assertFalse(self.file(platform, "a").exists())
                mutations = [" ".join(c) for c in self.mutations()]
                self.assertTrue(mutations)
                for joined in [" ".join(c) for c in self.calls]:
                    self.assertNotIn(self.ident(platform, "b"), joined)
                for joined in mutations:
                    if joined != "daemon-reload":
                        self.assertIn(self.ident(platform, "a"), joined)
                self.assertEqual(self.file(platform, "b").read_bytes(), other)
                self.assertEqual(management.registry_path("b").read_bytes(), registry)
                self.assertEqual(self.run_cli("b", "uninstall")[0], 0)

    def test_start_uses_the_installed_port(self):
        for platform in ("darwin", "linux"):
            with (
                self.subTest(platform=platform),
                patch.object(management.sys, "platform", platform),
            ):
                self.install("a")
                self.assertEqual(self.run_cli("a", "stop")[0], 0)
                installed = self.file(platform, "a").read_bytes()
                self.calls.clear()
                for action in ("start", "restart", "stop", "uninstall"):
                    code, output = self.run_cli("a", action, port=self.ports["b"])
                    self.assertEqual(code, 1)
                    self.assertIn(f"installed on port {self.ports['a']}", output)
                self.assertEqual(self.mutations(), [])
                foreign = (
                    None,
                    {"service": "other"},
                    {"service": "poolhouse", "servers": {}},
                    {"service": "poolhouse", "instance": "b", "servers": {}},
                )
                listeners = [(payload, "127.0.0.1") for payload in foreign]
                listeners.append((None, "0.0.0.0"))
                for payload, host in listeners:
                    close = self.listener(payload, host)
                    try:
                        for action in ("start", "restart"):
                            code, output = self.run_cli("a", action)
                            self.assertEqual(code, 1, (payload, host, action))
                            self.assertIn("already in use", output)
                    finally:
                        close()
                # A wildcard holder whose accept queue is full resets the probe.
                with full_wildcard_holder(self.ports["a"]):
                    for action in ("start", "restart"):
                        code, output = self.run_cli("a", action)
                        self.assertEqual(code, 1, ("full", action))
                        self.assertIn("already in use", output)
                self.assertEqual(self.mutations(), [])
                self.assertNotIn(management.label("a"), self.loaded)
                self.assertEqual(self.file(platform, "a").read_bytes(), installed)
                # Its own gateway may hold the port. Restart a stopped service,
                # then restart it again while loaded.
                close = self.listener({"service": "poolhouse", "instance": "a", "servers": {}})
                try:
                    first = self.run_cli("a", "restart")
                    started = self.mutations()[-1]
                    second = self.run_cli("a", "restart")
                finally:
                    close()
                for code, output in (first, second):
                    self.assertEqual(code, 0, output)
                    self.assertIn(self.ready("a"), output)
                if platform == "darwin":
                    self.assertEqual(started[0], "bootstrap")
                    self.assertEqual(
                        self.mutations()[-1][:2], ("kickstart", "-k")
                    )
                else:
                    self.assertEqual(started[0], "restart")
                    self.assertEqual(self.mutations()[-1][0], "restart")
                self.assertEqual(self.run_cli("a", "uninstall")[0], 0)

    def test_streaming_listener_on_the_installed_port_is_refused_quickly(self):
        # An event stream is refused from its headers, a JSON flood by the size cap
        # and a JSON trickle by the total deadline (shortened here to keep it fast).
        streams = (
            ("text/event-stream", 0.05, 2),
            ("application/json", 0, 2),
            ("application/json", 0.05, 0.3),
        )
        for platform in ("darwin", "linux"):
            with (
                self.subTest(platform=platform),
                patch.object(management.sys, "platform", platform),
            ):
                self.install("a")
                self.assertEqual(self.run_cli("a", "stop")[0], 0)
                installed = self.file(platform, "a").read_bytes()
                self.calls.clear()
                for content_type, delay, deadline in streams:
                    close = self.listener((content_type, delay), handler=Stream)
                    try:
                        with patch.object(management, "HEALTH_DEADLINE", deadline):
                            for action in ("start", "restart"):
                                began = time.monotonic()
                                code, output = self.run_cli("a", action)
                                elapsed = time.monotonic() - began
                                case = (content_type, delay, action)
                                self.assertEqual(code, 1, case)
                                self.assertIn("already in use", output)
                                self.assertLess(elapsed, 1.5, case)
                    finally:
                        close()
                self.assertEqual(self.mutations(), [])
                self.assertNotIn(management.label("a"), self.loaded)
                self.assertEqual(self.file(platform, "a").read_bytes(), installed)
                self.assertEqual(self.run_cli("a", "uninstall")[0], 0)

    def test_unit_with_a_unicode_line_separator_in_a_path(self):
        # str.splitlines() breaks on U+2028. systemd and the unit reader must not.
        self.wrapper = self.home / "wrapper\u2028test"
        self.wrapper.touch(mode=0o700)
        with patch.object(management.sys, "platform", "linux"):
            self.install("a")
            self.assertIn(
                str(self.wrapper.resolve()), self.file("linux", "a").read_text()
            )
            code, output = self.run_cli("a", "uninstall")
        self.assertEqual(code, 0, output)
        self.assertFalse(self.file("linux", "a").exists())


class TestHealthProbe(unittest.TestCase):
    def respond(self, body, **headers):
        response = httpx.Response(
            200,
            request=httpx.Request("GET", "http://localhost"),
            headers={"Content-Type": "application/json", **headers},
            stream=httpx.ByteStream(body),
        )
        return patch.object(httpx, "stream", return_value=nullcontext(response))

    def test_slow_headers_stop_at_the_total_deadline(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            authority = "127.0.0.1:%d" % server.getsockname()[1]
            done = threading.Event()

            def trickle():
                conn, _ = server.accept()
                with conn:
                    for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 100:
                        if done.wait(0.05):
                            return
                        conn.sendall(bytes([byte]))

            threading.Thread(target=trickle, daemon=True).start()
            began = time.monotonic()
            with (
                patch.object(management, "HEALTH_DEADLINE", 0.3),
                self.assertRaisesRegex(ValueError, "too slow"),
            ):
                management.health(authority)
            done.set()
        self.assertLess(time.monotonic() - began, 1)

    def test_compressed_response_is_refused_before_decoding(self):
        with self.respond(b"\x1f\x8b" + b"\0" * 32, **{"Content-Encoding": "gzip"}) as stream:
            with self.assertRaisesRegex(ValueError, "compressed"):
                management.health(poolhouse.AUTHORITY)
        self.assertEqual(
            stream.call_args.kwargs["headers"], {"Accept-Encoding": "identity"}
        )

    def test_deeply_nested_json_takes_the_failure_path(self):
        depth = 20000
        body = b"[" * depth + b"]" * depth
        self.assertLess(len(body), management.HEALTH_LIMIT)
        with self.respond(body), self.assertRaises(ValueError):
            management.health(poolhouse.AUTHORITY)
        code, output = report(body, {"docs": {}})
        self.assertEqual(code, 1)
        self.assertIn("No Poolhouse response", output)

    def test_large_valid_registry_still_reports(self):
        names = [f"s{i:03d}" + "x" * 59 for i in range(800)]
        entries = {name: {} for name in names}
        body = json.dumps(
            {
                "service": "poolhouse",
                "registry": management.revision(entries),
                "servers": {n: {"state": "check environment", "restarts": 0} for n in names},
            },
            separators=(",", ":"),
        ).encode()
        self.assertGreater(len(body), management.HEALTH_LIMIT)
        code, output = report(body, entries)
        self.assertEqual(code, 2, output[:200])
        self.assertIn(f"{names[-1]}  check environment  restarts=0", output)
        with self.respond(body), self.assertRaisesRegex(ValueError, "too large"):
            management.health(poolhouse.AUTHORITY)


class TestSideBySide(unittest.IsolatedAsyncioTestCase):
    async def test_two_gateways_keep_their_own_port_registry_and_child(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.enterContext(patch.object(Path, "home", return_value=home))
        base = {k: v for k, v in os.environ.items() if not k.startswith("POOLHOUSE_")}
        base.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
        async def ready(gateway):
            async with httpx.AsyncClient(trust_env=False) as http:
                while True:
                    self.assertIsNone(gateway.process.poll(), "gateway exited")
                    try:
                        reply = await http.get(f"http://{gateway.authority}/healthz")
                        if reply.json()["servers"]["poolside"]["state"] == "up":
                            return reply.json()
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.05)

        async def run(*argv):
            # The CLI blocks, so keep it off the event loop that runs the clients.
            return await asyncio.to_thread(cli, *argv)

        async def visit(gateway):
            with patch.object(demo, "AUTHORITY", gateway.authority):
                return await demo.visit("guest", gateway.token)

        async with asyncio.timeout(40):
            gateways = {}
            for name in ("side-a", "side-b"):
                port = free_port()
                token = secrets.token_hex(32)
                write_registry(management.registry_path(name))
                process = subprocess.Popen(
                    [
                        sys.executable, str(management.ROOT / "poolhouse.py"),
                        "--instance", name, "--port", str(port), "serve",
                    ],
                    env=dict(base, POOLHOUSE_BUILDER=token),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.addCleanup(stop, process)
                gateways[name] = SimpleNamespace(
                    port=port, token=token, process=process, authority=f"127.0.0.1:{port}"
                )
                # Wait before the next free_port(), which could return this port
                # again until the gateway binds it.
                await ready(gateways[name])
            for name, gateway in gateways.items():
                self.assertEqual((await ready(gateway))["instance"], name)
            pids = {}
            for name, gateway in gateways.items():
                other = next(g for n, g in gateways.items() if n != name)
                selected = ("--instance", name, "--port", gateway.port)
                code, output = await run(*selected, "status")
                self.assertEqual(code, 0, output)
                self.assertIn(f"Poolhouse running on {gateway.authority}", output)
                code, output = await run("--instance", name, "--port", other.port, "status")
                self.assertEqual(code, 1)
                self.assertIn("A different Poolhouse instance", output)
                url = f"http://{gateway.authority}/servers/poolside/mcp"
                code, output = await run(*selected, "config", "builder")
                self.assertIn(url, output)
                code, output = await run(*selected, "list")
                self.assertIn(str(management.registry_path(name)), output)
                self.assertIn(url, output)
                async with httpx.AsyncClient(trust_env=False) as http:
                    health = f"http://{gateway.authority}/healthz"
                    self.assertEqual((await http.get(health)).status_code, 200)
                    crossed = await http.get(health, headers={"Host": other.authority})
                    self.assertEqual(crossed.status_code, 403)
                pids[name] = await visit(gateway)
            self.assertNotEqual(pids["side-a"], pids["side-b"])
            a, b = gateways["side-a"], gateways["side-b"]
            stop(a.process)
            self.assertEqual(await visit(b), pids["side-b"])
            code, output = await run("--instance", "side-b", "--port", b.port, "status")
            self.assertEqual(code, 0, output)
            code, output = await run("--instance", "side-a", "--port", a.port, "status")
            self.assertEqual(code, 1)
            self.assertIn("No Poolhouse response", output)


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
