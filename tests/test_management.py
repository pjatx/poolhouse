import asyncio
import io
import json
import logging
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
    asynccontextmanager,
    contextmanager,
    nullcontext,
    redirect_stderr,
    redirect_stdout,
)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import anyio
import httpx
from mcp.shared.message import SessionMessage
from mcp.types import ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCResponse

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

        async def serve(entries, *, authority, instance, audit_log=None):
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
            log = self.home.resolve() / "pilot.log"
            main("--instance", "pilot", "--port", "18888", "serve", str(registry), "--audit-log", str(log))
            self.assertEqual(received[-1], log)
            wrapper = self.home / "wrapper"
            wrapper.touch(mode=0o700)
            for creator in [management.make_unit, management.make_agent]:
                config = creator(registry, None, wrapper, "pilot", 18888, log)
                for flag in ("--instance", "pilot", "--port", "18888", "--audit-log", str(log)):
                    self.assertIn(flag, str(config))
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

    def test_prepare_env_after_named_add_with_group_umask(self):
        previous = os.umask(0o002)
        try:
            args = ("--instance", "b")
            code, output = self.cli(*args, "add", demo.ROOT / "examples/custom.json")
            self.assertEqual(code, 0, output)
            code, output = self.cli(*args, "prepare-env")
            self.assertEqual(code, 0, output)
        finally:
            os.umask(previous)

    def test_prepare_env_preserves_entries_and_separates_instances(self):
        path = self.home / ".config/poolhouse/service.env"
        code, output = self.cli("prepare-env")
        self.assertEqual(code, 0, output)
        self.assertIn(str(path), output)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_bytes(), b"")
        path.write_text("# preserve this line\n")
        path.chmod(0o644)
        code, output = self.cli("prepare-env")
        self.assertEqual(code, 0, output)
        self.assertNotIn("preserve this line", output)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cli("--instance", "b", "prepare-env")[0], 0)
        self.assertEqual((path.parent / "instances/b/service.env").read_bytes(), b"")
        self.assertEqual(path.read_text(), "# preserve this line\n")
        self.launch.assert_not_called()
        self.ctl.assert_not_called()
        self.serve.assert_not_called()

    def test_prepare_env_repairs_unreadable_settings_in_place(self):
        path = self.home / ".config/poolhouse/service.env"
        path.parent.mkdir(parents=True)
        path.write_text("# existing settings\n")
        original = path.stat()
        for mode in (0o200, 0o000):
            with self.subTest(mode=mode):
                path.chmod(mode)
                code, output = self.cli("prepare-env")
                self.assertEqual(code, 0, output)
                self.assertTrue(os.path.samestat(original, path.stat()))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.read_text(), "# existing settings\n")
                self.assertNotIn("existing settings", output)

    def test_prepare_env_rejects_links_special_files_and_writable_parents(self):
        path = self.home / ".config/poolhouse/service.env"
        path.parent.mkdir(parents=True)
        other = self.home / "other"
        other.write_text("# external file\n")
        other.chmod(0o644)
        path.symlink_to(other)
        self.assertEqual(self.cli("prepare-env")[0], 1)
        path.unlink()
        os.link(other, path)
        self.assertEqual(self.cli("prepare-env")[0], 1)
        self.assertEqual(other.stat().st_mode & 0o777, 0o644)
        path.unlink()
        os.mkfifo(path)
        self.assertEqual(self.cli("prepare-env")[0], 1)
        path.unlink()
        path.parent.chmod(0o777)
        self.assertEqual(self.cli("prepare-env")[0], 1)
        self.assertFalse(path.exists())
        path.parent.rmdir()
        path.parent.symlink_to(self.home)
        self.assertEqual(self.cli("prepare-env")[0], 1)
        self.assertFalse((self.home / "service.env").exists())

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

    def test_foreground_fallback_preserves_selection(self):
        for platform in ("linux", "unsupported"):
            for name, port, expected in (
                (None, None, "./poolhouse serve"),
                ("b", 18791, "./poolhouse --instance b --port 18791 serve"),
            ):
                args = SimpleNamespace(action="install", instance=name, port=port)
                with (
                    self.subTest(platform=platform, name=name),
                    patch.object(sys, "platform", platform),
                    patch.object(management, "check_port"),
                    patch.object(management, "systemctl", side_effect=management.SystemctlUnavailable),
                    self.assertRaises(ValueError) as error,
                ):
                    management.service(args, self.registry, "127.0.0.1:18790")
                self.assertIn(expected, str(error.exception))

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
                        entries, authority=address, instance=instance, audit_log=None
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
        with socket.socket() as first, socket.socket() as second:
            first.bind(("127.0.0.1", 0))
            second.bind(("127.0.0.1", 0))
            self.ports = {"a": first.getsockname()[1], "b": second.getsockname()[1]}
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
