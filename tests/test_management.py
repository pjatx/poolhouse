import asyncio
import io
import json
import logging
import os
import plistlib
import secrets
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import httpx
from mcp.shared.message import SessionMessage
from mcp.types import ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCResponse

import demo
import management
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


def report(body, entries):
    response = httpx.Response(
        200, request=httpx.Request("GET", "http://localhost"), content=body
    )
    with (
        patch.object(httpx, "get", return_value=response),
        redirect_stdout(io.StringIO()) as output,
    ):
        code = management.status(poolhouse.AUTHORITY, entries)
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

    def test_deadline_fields(self):
        entry = {"command": "x", "clients": ["editor"]}
        env = {"POOLHOUSE_EDITOR": secrets.token_hex(32)}
        _, _, deadlines = poolhouse.prepare({"docs": entry}, env)["/servers/docs/mcp"]
        self.assertEqual(deadlines, {"startup_timeout": 30, "call_timeout": 60})
        for startup, call in [(60, 120), (1, 1), (3600, 3600)]:
            servers = {
                "docs": dict(entry, startup_timeout=startup, call_timeout=call)
            }
            _, _, deadlines = poolhouse.prepare(servers, env)["/servers/docs/mcp"]
            self.assertEqual(
                deadlines, {"startup_timeout": startup, "call_timeout": call}
            )
        for key in ("startup_timeout", "call_timeout"):
            for value in (0, -5, 1.5, 60.0, "60", True, False, None, 3601):
                with (
                    self.subTest(key=key, value=value),
                    self.assertRaisesRegex(ValueError, f"docs.{key}"),
                ):
                    poolhouse.validate({"docs": dict(entry, **{key: value})})

        self.edit(action="add", file=self.example, client=None)
        original = self.path.read_bytes()
        other = self.home / "slow.json"
        other.write_text(
            '{"slow": {"command": "x", "clients": ["a"], "call_timeout": 0}}'
        )
        with self.assertRaisesRegex(ValueError, "slow.call_timeout"):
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

    def test_audit_log_option_reaches_serve_and_install(self):
        registry = self.home / "servers.json"
        registry.write_text(self.example.read_text())
        received = []

        async def serve(entries, audit_log=None):
            received.append(audit_log)

        def main(*argv):
            with patch.object(sys, "argv", ["poolhouse", *argv]):
                management.main(poolhouse.validate, serve, poolhouse.AUTHORITY)

        with (
            patch.dict(os.environ, {"HOME": str(self.home)}),
            patch.object(Path, "home", return_value=self.home),
            patch.object(management, "check_port"),
            patch.object(management, "service") as service,
        ):
            main("serve", str(registry))
            main("serve", str(registry), "--audit-log", "~/audit/calls.log")
            self.assertEqual(received, [None, self.home.resolve() / "audit/calls.log"])
            self.path.parent.mkdir(parents=True)
            self.path.write_text(self.example.read_text())
            env = self.home / "service.env"
            main("install", "--env-file", str(env), "--audit-log", "~/calls.log")
            args = service.call_args.args[0]
            self.assertEqual(args.audit_log, self.home.resolve() / "calls.log")

    @unittest.skipUnless(sys.platform == "darwin", "macOS login agent")
    def test_launch_agent_lifecycle(self):
        env = self.home / "service.env"
        env.write_text("")
        env.chmod(0o600)
        args = SimpleNamespace(env_file=env, wrapper=None, audit_log=None)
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
            redirect_stdout(io.StringIO()),
        ):
            run("install", False)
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
        route = poolhouse.Route({"test": b"test"}, child=old)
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

    async def test_shutdown_during_a_failing_teardown_still_stops(self):
        started = asyncio.Event()

        @asynccontextmanager
        async def transport(process, errlog):
            # Cancelling a task group's host while one of its tasks fails gives a
            # plain ExceptionGroup, as the SDK's stdio reader can on teardown.
            writer, sink = anyio.create_memory_object_stream(10)
            source, reader = anyio.create_memory_object_stream(10)
            started.set()
            try:
                yield reader, writer
            except asyncio.CancelledError:
                raise ExceptionGroup("teardown", [anyio.BrokenResourceError()])
            finally:
                sink.close()
                source.close()

        with patch.object(poolhouse, "stdio_client", transport):
            route = poolhouse.Route([b"test"])
            task = asyncio.create_task(poolhouse.supervise(None, route, None))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            await asyncio.wait({task}, timeout=2)
            self.assertTrue(task.cancelled())

    async def test_failed_start_cleans_up_before_retrying(self):
        # The child rejects initialize, then ignores stdin EOF. The SDK's teardown
        # waits 2 real seconds for it to leave, then terminates it; the startup
        # deadline (1 real second) must not cut that short.
        child = (
            "import json,os,sys,time\n"
            "open(sys.argv[1],'w').write(str(os.getpid()))\n"
            "request=json.loads(sys.stdin.readline())\n"
            "error={'code':-32603,'message':'Initialization failed'}\n"
            "print(json.dumps({'jsonrpc':'2.0','id':request['id'],'error':error}),"
            "flush=True)\n"
            "time.sleep(30)\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            pidfile = Path(directory) / "pid"
            process = poolhouse.StdioServerParameters(
                command=sys.executable, args=["-c", child, str(pidfile)]
            )
            route = poolhouse.Route([b"test"])
            errors = open(os.devnull, "w")
            self.addCleanup(errors.close)
            # The SDK warns when macOS refuses its process-group kill and falls back.
            logging.disable(logging.WARNING)
            self.addCleanup(logging.disable, logging.NOTSET)
            with patch.object(poolhouse, "TIME_SCALE", 0.1):
                began = time.monotonic()
                task = asyncio.create_task(
                    poolhouse.supervise(
                        process, route, errors, retry_base=3600, startup_timeout=10
                    )
                )
                try:
                    async with asyncio.timeout(10):
                        while route.state != "retrying":
                            await asyncio.sleep(0.02)
                    # The SDK's 2-second wait plus termination; not the child's 30.
                    self.assertLess(time.monotonic() - began, 6)
                    self.assertGreater(time.monotonic() - began, 1.5)
                    pid = int(pidfile.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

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
            f"/servers/{name}/mcp": poolhouse.Route(
                {"builder": b"x"}, state=state, restarts=count
            )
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
        route = poolhouse.Route({"builder": b"x"}, state="up")
        routes = {"/servers/docs/mcp": route}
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


class TestDeadlines(unittest.IsolatedAsyncioTestCase):
    """Deadlines on an accelerated clock: a scaled second is TIME_SCALE seconds."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.token = secrets.token_hex(32)
        # Restarts cut in-flight requests on purpose; the SDK logs each one.
        logging.disable(logging.ERROR)
        self.addCleanup(logging.disable, logging.NOTSET)

    def child(self, name, *options, **fields):
        args = [str(Path(__file__).with_name("child.py")), str(self.dir / name)]
        return {
            "command": sys.executable,
            "args": args + [str(option) for option in options],
            "clients": ["builder"],
            # A busy machine can't squeeze a launch into a scaled default.
            "startup_timeout": 3600,
            **fields,
        }

    def events(self, name):
        path = self.dir / name
        return path.read_text().splitlines() if path.exists() else []

    @asynccontextmanager
    async def serve(self, scale, servers):
        with patch.object(poolhouse, "TIME_SCALE", scale):
            env = {"POOLHOUSE_BUILDER": self.token}
            async with (
                asyncio.timeout(30),
                poolhouse.gateway(servers, env) as app,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://" + poolhouse.AUTHORITY,
                ) as http,
            ):
                yield http

    async def health(self, http):
        return (await http.get("/healthz")).json()["servers"]

    async def rpc(self, http, name, method, params):
        reply = await http.post(
            f"/servers/{name}/mcp",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
        )
        return reply.json() if reply.status_code == 200 else reply.status_code

    async def call(self, http, name, tool, **arguments):
        """Return (is_error, text) for a tool call, or the HTTP status."""
        reply = await self.rpc(
            http, name, "tools/call", {"name": tool, "arguments": arguments}
        )
        if isinstance(reply, int):
            return reply
        result = reply["result"]
        return result.get("isError", False), result["content"][0]["text"]

    async def test_startup_deadline(self):
        # The sleep alone outlasts the default, and leaves the launch about
        # 1.3 real seconds under the longer budget.
        scale = 0.05
        slow = ("--startup", 32 * scale)
        hasty = self.child("hasty", *slow)
        del hasty["startup_timeout"]
        servers = {
            # Long startup, short call: each budget applies only to its phase.
            "patient": self.child(
                "patient", *slow, startup_timeout=60, call_timeout=10
            ),
            "hasty": hasty,
        }
        async with self.serve(scale, servers) as http:
            seen = set()
            while "retrying" not in seen:
                seen.add((await self.health(http))["hasty"]["state"])
                await asyncio.sleep(0.01)
            self.assertNotIn("up", seen)
            self.assertEqual(await self.call(http, "hasty", "pid"), 503)
            self.assertEqual((await self.health(http))["patient"]["state"], "up")
            pid = await self.call(http, "patient", "pid")
            self.assertFalse(pid[0])
            error, text = await self.call(
                http, "patient", "wait", seconds=20 * scale
            )
            self.assertTrue(error)
            self.assertIn("10-second call_timeout", text)
            self.assertEqual(await self.call(http, "patient", "pid"), pid)

    async def test_slow_call_keeps_a_responsive_child(self):
        scale = 0.02
        servers = {
            "patient": self.child("patient", call_timeout=120),
            "hasty": self.child("hasty"),
        }
        async with self.serve(scale, servers) as http:
            # Start at once: the idle ping skips the busy child, so a ping
            # during the call can only be the probe that followed its timeout.
            began = time.monotonic()

            async def timed():
                result = await self.call(http, "hasty", "wait", seconds=100 * scale)
                return result, time.monotonic() - began

            uri = f"wait:{100 * scale}"
            patient, (hasty, waited), read = await asyncio.gather(
                self.call(http, "patient", "wait", seconds=100 * scale),
                timed(),
                self.rpc(http, "hasty", "resources/read", {"uri": uri}),
            )
            pid = self.events("hasty")[0].removeprefix("init ")
            self.assertEqual(patient[0], False)
            self.assertTrue(patient[1].startswith("done "))
            message = "Server did not reply within its 60-second call_timeout"
            self.assertEqual(hasty, (True, message))
            self.assertLess(waited, 90 * scale)
            self.assertEqual(read["error"], {"code": 408, "message": message})

            while "end wait" not in self.events("hasty"):
                await asyncio.sleep(0.01)
            await asyncio.sleep(10 * scale)  # the late reply is routed and dropped
            events = self.events("hasty")
            self.assertEqual(events.count("start wait"), 1)
            during = events[events.index("start wait") : events.index("end wait")]
            self.assertIn("ping", during)
            self.assertEqual(
                (await self.health(http))["hasty"], {"state": "up", "restarts": 0}
            )
            self.assertEqual(await self.call(http, "hasty", "pid"), (False, pid))
            done = await self.call(http, "hasty", "wait", seconds=1 * scale)
            self.assertEqual(done, (False, f"done {pid}"))

    async def test_silent_child_restarts_under_traffic(self):
        scale = 0.02
        servers = {"silent": self.child("silent"), "sibling": self.child("sibling")}
        async with self.serve(scale, servers) as http:
            _, before = await self.call(http, "silent", "pid")
            sibling = await self.call(http, "sibling", "pid")
            freeze = asyncio.create_task(
                self.call(http, "silent", "freeze", seconds=3600)
            )
            # Overlapping calls keep the child busy, so the idle ping never runs.
            traffic = []
            while (await self.health(http))["silent"]["restarts"] == 0:
                traffic.append(asyncio.create_task(self.call(http, "silent", "pid")))
                self.assertEqual(await self.call(http, "sibling", "pid"), sibling)
                await asyncio.sleep(0.05)
            self.assertNotIn("ping", self.events("silent"))
            message = "Server did not reply within its 60-second call_timeout"
            self.assertEqual(await freeze, (True, message))
            outcomes = await asyncio.gather(*traffic, return_exceptions=True)
            self.assertIn(503, outcomes)
            while (await self.health(http))["silent"]["state"] != "up":
                await asyncio.sleep(0.01)
            error, after = await self.call(http, "silent", "pid")
            self.assertFalse(error)
            self.assertNotEqual(after, before)
            self.assertEqual(
                await self.health(http),
                {
                    "silent": {"state": "up", "restarts": 1},
                    "sibling": {"state": "up", "restarts": 0},
                },
            )

    async def test_child_that_stops_reading_gets_bounded_errors(self):
        scale = 0.02
        marker = self.dir / "deaf.once"
        marker.touch()
        servers = {
            "deaf": self.child("deaf", "--deaf", marker),
            "sibling": self.child("sibling"),
        }
        async with self.serve(scale, servers) as http:
            while "deaf" not in self.events("deaf"):
                await asyncio.sleep(0.01)
            before = self.events("deaf")[0]
            sibling = await self.call(http, "sibling", "pid")
            # More than the pipe and the writer's buffer hold: the writer blocks
            # and later requests wait to be handed to it.
            padding = "x" * 100_000
            began = time.monotonic()
            *calls, listed = await asyncio.gather(
                *(self.call(http, "deaf", "pid", padding=padding) for _ in range(6)),
                self.rpc(http, "deaf", "tools/list", {}),
            )
            # Bounded, not hung: about one deadline plus the time to relay.
            self.assertLess(time.monotonic() - began, 120 * scale)
            message = "Server did not reply within its 60-second call_timeout"
            self.assertEqual(calls, [(True, message)] * 6)
            self.assertEqual(listed["error"], {"code": 408, "message": message})
            self.assertEqual(await self.call(http, "sibling", "pid"), sibling)
            recovered = {"state": "up", "restarts": 1}
            while (await self.health(http))["deaf"] != recovered:
                await asyncio.sleep(0.01)
            error, pid = await self.call(http, "deaf", "pid")
            self.assertFalse(error)
            self.assertEqual(self.events("deaf")[-1], f"init {pid}")
            self.assertNotEqual(before, f"init {pid}")


    async def test_probe_that_meets_a_closed_pipe_restarts_the_child(self):
        scale = 0.02
        servers = {"brittle": self.child("brittle", "--ping-exit", "yes")}
        async with self.serve(scale, servers) as http:
            _, before = await self.call(http, "brittle", "pid")
            # The call outlasts its deadline; the probe's ping makes the child exit.
            message = "Server did not reply within its 60-second call_timeout"
            self.assertEqual(
                await self.call(http, "brittle", "wait", seconds=100 * scale),
                (True, message),
            )
            while (await self.health(http))["brittle"] != {"state": "up", "restarts": 1}:
                await asyncio.sleep(0.01)
            self.assertIn("ping", self.events("brittle"))
            error, after = await self.call(http, "brittle", "pid")
            self.assertFalse(error)
            self.assertNotEqual(after, before)


class TestLateReplies(unittest.IsolatedAsyncioTestCase):
    """A reply to a request Poolhouse already gave up on can't end the session."""

    @asynccontextmanager
    async def session(self):
        self.child, reader = anyio.create_memory_object_stream(10)
        writer, self.requests = anyio.create_memory_object_stream(10)
        with patch.object(poolhouse, "TIME_SCALE", 0.01):
            async with poolhouse.WatchedSession(reader, writer) as session:
                session.call_timeout = 200
                yield session
                self.assertFalse(session.closed.is_set())

    async def received(self):
        return (await self.requests.receive()).message.root.id

    async def reply(self, id):
        response = JSONRPCResponse(jsonrpc="2.0", id=id, result={"tools": []})
        await self.child.send(SessionMessage(JSONRPCMessage(response)))

    async def test_reply_after_its_request_was_retired(self):
        async with self.session() as session:
            session.call_timeout = 5
            with self.assertRaises(poolhouse.DeadlineError):
                await session.list_tools()
            session.call_timeout = 200
            retired = await self.received()
            other = asyncio.create_task(session.list_tools())
            await self.reply(retired)
            await self.reply(await self.received())
            self.assertEqual((await other).tools, [])

    async def test_reply_routed_as_its_request_is_retired(self):
        async with self.session() as session:
            retiring = asyncio.create_task(session.list_tools())
            other = asyncio.create_task(session.list_tools())
            first, second = await self.received(), await self.received()
            # The reply is mid-routing when its request goes away.
            await self.reply(first)
            retiring.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await retiring
            await self.reply(second)
            self.assertEqual((await other).tools, [])


class TestProbe(unittest.IsolatedAsyncioTestCase):
    async def test_error_reply_to_the_probe_keeps_the_child(self):
        # -32000 is also the SDK's own connection-closed code; the child sent it.
        child, reader = anyio.create_memory_object_stream(10)
        writer, requests = anyio.create_memory_object_stream(10)
        with patch.object(poolhouse, "TIME_SCALE", 0.01):
            async with poolhouse.WatchedSession(reader, writer) as session:
                session.call_timeout = 5
                probe = asyncio.create_task(poolhouse.probe(session))
                try:
                    with self.assertRaises(poolhouse.DeadlineError):
                        await session.list_tools()
                    self.assertEqual(
                        (await requests.receive()).message.root.method, "tools/list"
                    )
                    ping = (await requests.receive()).message.root
                    self.assertEqual(ping.method, "ping")
                    error = ErrorData(code=-32000, message="Server busy")
                    reply = JSONRPCError(jsonrpc="2.0", id=ping.id, error=error)
                    await child.send(SessionMessage(JSONRPCMessage(reply)))
                    async with asyncio.timeout(2):
                        while session.suspect.is_set() and not probe.done():
                            await asyncio.sleep(0.01)
                    await asyncio.sleep(0.05)
                    self.assertFalse(probe.done())
                    self.assertFalse(session.suspect.is_set())
                    self.assertFalse(session.closed.is_set())
                finally:
                    probe.cancel()
                    await asyncio.gather(probe, return_exceptions=True)
