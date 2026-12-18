import asyncio
import io
import json
import os
import plistlib
import secrets
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from mcp.types import ErrorData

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
