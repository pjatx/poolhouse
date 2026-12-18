"""One local stdio child per named route, shared over loopback HTTP."""

import asyncio
import contextvars
import errno
import hmac
import json
import logging
import os
import re
import stat
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

import anyio
import httpx
import uvicorn
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import McpError
from mcp_proxy.proxy_server import create_proxy_server
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response

from management import NAME, aliases, main, pass_name, revision

HOST = "127.0.0.1"
PORT = 18790
AUTHORITY = f"{HOST}:{PORT}"
DEADLINES = {"startup_timeout": 30, "call_timeout": 60}
PING_TIMEOUT = 10
# Seconds per second for every supervision delay. Tests shrink it.
TIME_SCALE = 1.0


def validate(servers):
    if not isinstance(servers, dict) or not servers:
        raise ValueError("Expected at least one named server")
    routes = {}
    passes = {}
    for name, entry in servers.items():
        if not re.fullmatch(NAME, name):
            raise ValueError("Use lowercase server names")
        allowed = {"command", "args", "env", "clients", *DEADLINES}
        if not isinstance(entry, dict) or entry.keys() - allowed:
            raise ValueError(f"Invalid fields for {name}")
        if not isinstance(entry.get("command"), str) or not entry["command"]:
            raise ValueError(f"Missing command for {name}")
        clients = entry.get("clients", [])
        for key in ("args", "env", "clients"):
            values = entry.get(key, [])
            if key == "clients" and isinstance(values, dict):
                # A map names the alias each profile uses for this server.
                if not all(
                    isinstance(a, str) and re.fullmatch(NAME, a)
                    for a in values.values()
                ):
                    raise ValueError(f"Use lowercase aliases for {name}")
            elif not isinstance(values, list) or not all(
                isinstance(v, str) for v in values
            ):
                raise ValueError(f"Expected a list of strings for {name}.{key}")
        if not clients or not all(
            isinstance(c, str) and re.fullmatch(NAME, c) for c in clients
        ):
            raise ValueError(f"List at least one lowercase client for {name}")
        for key in entry.get("env", []):
            if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or key.startswith(
                "POOLHOUSE_"
            ):
                raise ValueError(f"Invalid or reserved environment name for {name}")
        for profile, alias in aliases(name, entry).items():
            if routes.setdefault((profile, alias), name) != name:
                raise ValueError(
                    f"Profile {profile} uses the alias {alias} for more than one server"
                )
            key = pass_name(profile)
            if passes.setdefault(key, profile) != profile:
                raise ValueError(f"Two profiles share the pass name {key}. Rename one.")
        for key in DEADLINES:
            value = entry.get(key, 1)
            if type(value) is not int or not 1 <= value <= 3600:
                raise ValueError(
                    f"Expected whole seconds from 1 to 3600 for {name}.{key}"
                )


def prepare(servers, environ, *, blocked=None):
    validate(servers)
    callers = {client for entry in servers.values() for client in entry["clients"]}
    tokens = {}
    invalid = set()
    for caller in sorted(callers):
        value = environ.get(pass_name(caller), "")
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            invalid.add(caller)
        tokens[caller] = value
    invalid.update(
        caller
        for caller, value in tokens.items()
        if list(tokens.values()).count(value) > 1
    )
    if invalid and blocked is None:
        raise ValueError(
            f"Set {pass_name(min(invalid))} to a distinct random 32-byte token in lowercase hex"
        )

    plans = {}
    for name, entry in servers.items():
        missing = [key for key in entry.get("env", []) if not environ.get(key)]
        missing.extend(pass_name(c) for c in entry["clients"] if c in invalid)
        grants = {
            c: f"Bearer {tokens[c]}".encode("ascii")
            for c in entry["clients"]
            if c not in invalid
        }
        if missing:
            if blocked is None:
                raise ValueError(f"Set {missing[0]} before starting {name}")
            blocked[f"/servers/{name}/mcp"] = Route(grants, state="check environment")
            continue
        env = {key: environ[key] for key in entry.get("env", [])}
        process = StdioServerParameters(
            command=entry["command"], args=entry.get("args", []), env=env
        )
        deadlines = {key: entry.get(key, value) for key, value in DEADLINES.items()}
        plans[f"/servers/{name}/mcp"] = process, grants, deadlines
    return plans


@dataclass
class Call:
    passes: frozenset = frozenset()
    tool: str | None = None
    outcome: str | None = None


CALL = contextvars.ContextVar("call")


class DeadlineError(McpError):
    """Poolhouse stopped waiting for the child. The child didn't send this."""


class WatchedSession(ClientSession):
    """Own each request's deadline and tell the supervisor about stalls and closes."""

    def __init__(self, reader, writer):
        super().__init__(reader, writer)
        self.closed = asyncio.Event()
        self.suspect = asyncio.Event()
        self.tools = set()
        # None while starting: the supervisor's startup deadline bounds requests.
        self.call_timeout = None

    async def send_request(self, request, *args, **kwargs):
        # Covers the write too: a child that stops reading stdin blocks it.
        ping = isinstance(request.root, types.PingRequest)
        limit = PING_TIMEOUT if ping else self.call_timeout
        with anyio.move_on_after(limit and limit * TIME_SCALE):
            return await super().send_request(request, *args, **kwargs)
        if ping:
            message = f"Server did not answer a ping within {limit} seconds"
        else:
            self.suspect.set()
            message = f"Server did not reply within its {limit}-second call_timeout"
        raise DeadlineError(
            types.ErrorData(code=httpx.codes.REQUEST_TIMEOUT, message=message)
        )

    async def _handle_response(self, message):
        try:
            await super()._handle_response(message)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            pass  # Its request was retired by a deadline. Drop the late reply.

    async def _receive_loop(self):
        try:
            await super()._receive_loop()
        finally:
            self.closed.set()

    async def list_tools(self, *args, **kwargs):
        result = await super().list_tools(*args, **kwargs)
        self.tools.update(tool.name for tool in result.tools)
        return result

    async def call_tool(self, name, *args, **kwargs):
        call = CALL.get(Call())
        call.outcome = "failure"
        try:
            result = await super().call_tool(name, *args, **kwargs)
            if not result.isError:
                call.outcome = "success"
            return result
        except DeadlineError:
            call.outcome = "timeout"
            raise
        finally:
            trusted = name in self.tools and not any(p in name for p in call.passes)
            call.tool = name if trusted else "unknown"


class AuditLog:
    """Append call outcomes as JSON lines to a private, size-bounded file."""

    def __init__(self, path, max_bytes=1_048_576, backups=2):
        if backups < 1:
            raise ValueError("Keep at least one backup")
        self.path = Path(path)
        self.max_bytes = max_bytes
        base = self.path.name
        self.names = [base, *(f"{base}.{n}" for n in range(1, backups + 1))]
        self.failures = 0
        self.untidy = True
        self.seen = None

    def directory(self):
        """Open the log's directory once so later steps can't be redirected."""
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        fd = os.open(self.path.parent, flags)
        try:
            info = os.fstat(fd)
            private = info.st_uid == os.geteuid() and not info.st_mode & 0o002
            if not stat.S_ISDIR(info.st_mode) or not private:
                raise OSError("Audit directory is not private")
        except BaseException:
            os.close(fd)
            raise
        return fd, (info.st_dev, info.st_ino)

    def open(self, directory):
        """Open the active file, trimming an incomplete last line."""
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.names[0], flags, 0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Not a regular file")
            # Narrowing could not revoke a reader who opened it while it was wide.
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise OSError("Audit file is not private")
            size = info.st_size
            # Oversized files rotate without repair. Never allocate their size.
            if size > self.max_bytes:
                return fd, size
            tail = os.pread(fd, 1, size - 1) if size else b"\n"
            if len(tail) != 1:
                raise OSError("Short read of the audit log's last byte")
            if tail != b"\n":
                # A failed write left a fragment, perhaps before a restart.
                content = os.pread(fd, size, 0)
                if len(content) != size:
                    raise OSError("Short read of the audit log")
                size = content.rfind(b"\n") + 1
                os.ftruncate(fd, size)
        except BaseException:
            os.close(fd)
            raise
        return fd, size

    def rotate(self, directory):
        self.untidy = True
        for older, newer in reversed(list(pairwise(self.names))):
            try:
                os.lstat(older, dir_fd=directory)
            except FileNotFoundError:
                continue
            os.replace(older, newer, src_dir_fd=directory, dst_dir_fd=directory)

    def tidy(self, directory):
        """Keep every backup a private regular file within the size limit.

        A backup that cannot be narrowed is removed. Permissions change only
        through a descriptor opened without following symlinks, so a name
        swapped after the check can't redirect them. Every backup is examined
        even after a failure; any failure leaves the log untidy for a retry.
        """
        failure = None
        for name in self.names[1:]:
            try:
                try:
                    info = os.lstat(name, dir_fd=directory)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or not self.narrow(
                    name, directory, info
                ):
                    os.unlink(name, dir_fd=directory)
            except OSError as error:
                failure = error
        if failure:
            raise failure
        self.untidy = False

    def narrow(self, name, directory, seen):
        """Return whether a backup is, or is now, private and within the limit."""
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(name, flags, dir_fd=directory)
        except OSError as error:
            if error.errno == errno.ELOOP:
                return False
            raise
        try:
            info = os.fstat(fd)
            same = (info.st_dev, info.st_ino) == (seen.st_dev, seen.st_ino)
            if not same or not stat.S_ISREG(info.st_mode):
                return False
            if info.st_size > self.max_bytes:
                return False
            if stat.S_IMODE(info.st_mode) != 0o600:
                try:
                    os.fchmod(fd, 0o600)
                except PermissionError:
                    return False
            return True
        finally:
            os.close(fd)

    def record(self, **fields):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        line = (json.dumps({"time": stamp, **fields}) + "\n").encode()
        try:
            if len(line) > self.max_bytes:
                raise OSError("Record too long")
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory, identity = self.directory()
            if identity != self.seen:
                # A replaced directory may hold backups that were never tidied.
                self.seen = identity
                self.untidy = True
            fd = None
            try:
                fd, size = self.open(directory)
                if size and size + len(line) > self.max_bytes:
                    os.close(fd)
                    fd = None
                    self.rotate(directory)
                    fd, size = self.open(directory)
                if self.untidy:
                    self.tidy(directory)
                if os.write(fd, line) != len(line):
                    os.ftruncate(fd, size)
                    raise OSError("Short write")
            finally:
                try:
                    if fd is not None:
                        os.close(fd)
                finally:
                    os.close(directory)
        except OSError:
            self.failures += 1
            if self.failures == 1:
                with suppress(OSError, ValueError):
                    print(
                        "Poolhouse: audit log write failed; calls continue unrecorded.",
                        file=sys.stderr,
                    )


@dataclass
class Child:
    manager: StreamableHTTPSessionManager
    active: int = 0


@dataclass
class Route:
    grants: dict[str, bytes]
    state: str = "starting"
    child: Child | None = None
    restarts: int = 0
    ready: asyncio.Event = field(default_factory=asyncio.Event)


async def monitor(client, child, ping_interval=60):
    while True:
        try:
            await asyncio.wait_for(client.closed.wait(), ping_interval * TIME_SCALE)
            return
        except TimeoutError:
            if child.active:
                continue
        try:
            await asyncio.wait_for(client.send_ping(), PING_TIMEOUT * TIME_SCALE)
        except McpError as error:
            if error.error.code != -32601:
                raise


async def probe(client):
    """Ping once per burst of call timeouts. Any reply from the child keeps it.

    A child may send any error code, including the SDK's connection-closed one, so
    an error reply never ends it here. A closed transport ends it through `closed`.
    """
    while True:
        await client.suspect.wait()
        try:
            await client.send_ping()
        except DeadlineError:
            raise
        except McpError:
            pass
        client.suspect.clear()


async def watch(client, child):
    """Run the idle monitor and the timeout probe until either ends the child."""
    async with anyio.create_task_group() as group:
        group.start_soon(probe, client)
        await monitor(client, child)
        group.cancel_scope.cancel()


async def supervise(
    process,
    route,
    errors,
    *,
    retry_base=2,
    retry_limit=60,
    startup_timeout=30,
    call_timeout=60,
    authority=None,
):
    authority = authority or AUTHORITY
    delay = retry_base
    while True:
        route.state = "starting"
        started = None
        try:
            async with AsyncExitStack() as stack:
                # Exited before the stack unwinds, so a missed startup deadline
                # never cuts short the SDK's teardown of the child it spawned.
                async with asyncio.timeout(startup_timeout * TIME_SCALE):
                    reader, writer = await stack.enter_async_context(
                        stdio_client(process, errlog=errors)
                    )
                    client = await stack.enter_async_context(
                        WatchedSession(reader, writer)
                    )
                    proxy = await create_proxy_server(client)
                    manager = StreamableHTTPSessionManager(
                        proxy,
                        stateless=True,
                        json_response=True,
                        security_settings=TransportSecuritySettings(
                            enable_dns_rebinding_protection=True,
                            allowed_hosts=[authority],
                            allowed_origins=[],
                        ),
                    )
                    await stack.enter_async_context(manager.run())
                client.call_timeout = call_timeout
                child = Child(manager)
                route.child = child
                route.state = "up"
                started = time.monotonic()
                route.ready.set()
                try:
                    await watch(client, child)
                finally:
                    route.child = None
                    route.state = "down"
        except (
            OSError,
            TimeoutError,
            McpError,
            ExceptionGroup,
            RuntimeError,
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
        ):
            # SDK exception details can contain child output. Report state only.
            route.state = "down"
        if asyncio.current_task().cancelling():
            # A shutdown that met a failing child can surface as that failure.
            raise asyncio.CancelledError
        route.ready.set()
        uptime = None if started is None else time.monotonic() - started
        if uptime is not None and uptime >= retry_limit * TIME_SCALE:
            delay = retry_base
        route.state = "retrying"
        await asyncio.sleep(delay * TIME_SCALE)
        route.restarts += 1
        delay = min(retry_limit, delay * 2)


def make_app(routes, registry_revision, audit=None, passes=None, *, authority=None, instance=None):
    authority = authority or AUTHORITY
    # The default instance keeps the original health shape without an instance key.
    identity = {"instance": instance} if instance else {}
    everyone = [pair for route in routes.values() for pair in route.grants.items()]
    if passes is None:
        passes = frozenset(g.removeprefix(b"Bearer ").decode() for _, g in everyone)

    def owner(presented, grants):
        return next((c for c, g in grants if hmac.compare_digest(presented, g)), None)

    async def app(scope, receive, send):
        started = time.monotonic()
        headers = Headers(scope=scope)
        path = scope["path"]
        if headers.getlist("host") != [authority] or "origin" in headers:
            status = 403
        elif scope["query_string"]:
            status = 404
        elif path in ("/healthz", "/readyz") and scope["method"] == "GET":
            servers = {
                route.split("/")[2]: {"state": entry.state, "restarts": entry.restarts}
                for route, entry in routes.items()
            }
            body = {"service": "poolhouse", **identity, "registry": registry_revision}
            status = 200
            if path == "/readyz":
                unavailable = sorted(
                    name for name, record in servers.items() if record["state"] != "up"
                )
                body |= {"ready": not unavailable, "unavailable": unavailable}
                status = 503 if unavailable else 200
            response = JSONResponse(
                body | {"servers": servers},
                status_code=status,
                headers={"Cache-Control": "no-store"},
            )
            return await response(scope, receive, send)
        elif path not in routes:
            status = 404
        elif scope["method"] != "POST":
            status = 405
        else:
            route = routes[path]

            def note(client, tool, outcome):
                if audit:
                    elapsed = int((time.monotonic() - started) * 1000)
                    audit.record(
                        client=client,
                        route=path.split("/")[2],
                        tool=tool,
                        elapsed_ms=elapsed,
                        outcome=outcome,
                    )

            auth = headers.getlist("authorization")
            presented = auth[0].encode("latin-1") if len(auth) == 1 else b""
            client = owner(presented, route.grants.items())
            if client is None:
                status = 401
                note(owner(presented, everyone), None, "denied")
            elif (child := route.child) is None:
                status = 503
                note(client, None, "failure")
            else:
                child.active += 1
                call = Call(passes)
                token = CALL.set(call)
                try:
                    await child.manager.handle_request(scope, receive, send)
                    return
                finally:
                    CALL.reset(token)
                    child.active -= 1
                    if call.tool:
                        note(client, call.tool, call.outcome)
        await Response(status_code=status)(scope, receive, send)

    return app


@asynccontextmanager
async def gateway(servers, environ, *, wait_ready=True, audit=None, authority=None, instance=None):
    authority = authority or AUTHORITY
    routes = {}
    plans = prepare(servers, environ, blocked=routes) if servers else {}
    # Redact every configured pass, including clients disabled as duplicates.
    passes = frozenset(
        value
        for entry in servers.values()
        for client in entry["clients"]
        if re.fullmatch(
            r"[0-9a-f]{64}", value := environ.get(pass_name(client), "")
        )
    )
    for blocked in routes.values():
        blocked.ready.set()
    async with (
        await anyio.open_file(os.devnull, "w") as errors,
        asyncio.TaskGroup() as group,
    ):
        tasks = []
        for path, (process, grants, deadlines) in plans.items():
            route = routes[path] = Route(grants)
            supervisor = supervise(process, route, errors.wrapped, authority=authority, **deadlines)
            tasks.append(group.create_task(supervisor))
        try:
            if wait_ready:
                await asyncio.gather(*(route.ready.wait() for route in routes.values()))
            yield make_app(
                routes, revision(servers), audit, passes, authority=authority, instance=instance
            )
        finally:
            for task in tasks:
                task.cancel()


async def serve(servers, audit_log=None, *, authority=None, instance=None):
    authority = authority or AUTHORITY
    audit = AuditLog(audit_log) if audit_log else None
    host, port = authority.rsplit(":", 1)
    async with gateway(
        servers, os.environ, wait_ready=False, audit=audit, authority=authority, instance=instance
    ) as app:
        config = uvicorn.Config(
            app,
            host=host,
            port=int(port),
            lifespan="off",
            ws="none",
            proxy_headers=False,
            access_log=False,
            log_level="warning",
        )
        print(
            f"Poolhouse on http://{authority} · {len(servers)} server(s) · Ctrl-C to stop",
            flush=True,
        )
        await uvicorn.Server(config).serve()


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    main(validate, serve, AUTHORITY)
