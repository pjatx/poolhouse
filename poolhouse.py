"""One local stdio child per named route, shared over loopback HTTP."""

import argparse
import asyncio
import hmac
import json
import logging
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path

import anyio
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp_proxy.proxy_server import create_proxy_server
from starlette.datastructures import Headers
from starlette.responses import Response

HOST = "127.0.0.1"
PORT = 18790
AUTHORITY = f"{HOST}:{PORT}"


def validate(servers):
    if not isinstance(servers, dict) or not servers:
        raise ValueError("Expected at least one named server")
    for name, entry in servers.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name):
            raise ValueError("Use lowercase server names")
        allowed = {"command", "args", "env", "clients"}
        if not isinstance(entry, dict) or entry.keys() - allowed:
            raise ValueError(f"Invalid fields for {name}")
        if not isinstance(entry.get("command"), str) or not entry["command"]:
            raise ValueError(f"Missing command for {name}")
        for key in ("args", "env", "clients"):
            values = entry.get(key, [])
            if not isinstance(values, list) or not all(
                isinstance(v, str) for v in values
            ):
                raise ValueError(f"Expected a list of strings for {name}.{key}")
        if not entry.get("clients") or not all(
            re.fullmatch(r"[a-z][a-z0-9_]{0,62}", c) for c in entry["clients"]
        ):
            raise ValueError(f"List at least one lowercase client for {name}")
        for key in entry.get("env", []):
            if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or key.startswith(
                "POOLHOUSE_"
            ):
                raise ValueError(f"Invalid or reserved environment name for {name}")


def prepare(servers, environ):
    validate(servers)
    callers = {client for entry in servers.values() for client in entry["clients"]}
    tokens = {}
    for caller in sorted(callers):
        key = f"POOLHOUSE_{caller.upper()}"
        value = environ.get(key, "")
        if not re.fullmatch(r"[0-9a-f]{64}", value) or value in tokens.values():
            raise ValueError(
                f"Set {key} to a distinct random 32-byte token in lowercase hex"
            )
        tokens[caller] = value

    plans = {}
    for name, entry in servers.items():
        env = {}
        for key in entry.get("env", []):
            if not environ.get(key):
                raise ValueError(f"Set {key} before starting {name}")
            env[key] = environ[key]
        process = StdioServerParameters(
            command=entry["command"], args=entry.get("args", []), env=env
        )
        grants = [f"Bearer {tokens[c]}".encode("ascii") for c in entry["clients"]]
        plans[f"/servers/{name}/mcp"] = process, grants
    return plans


@asynccontextmanager
async def gateway(servers, environ):
    plans = prepare(servers, environ)
    routes = {}
    async with AsyncExitStack() as stack:
        errors = await stack.enter_async_context(await anyio.open_file(os.devnull, "w"))
        enter = stack.enter_async_context
        for path, (process, grants) in plans.items():
            reader, writer = await enter(stdio_client(process, errlog=errors.wrapped))
            client = await enter(
                ClientSession(
                    reader, writer, read_timeout_seconds=timedelta(seconds=60)
                )
            )
            proxy = await create_proxy_server(client)
            manager = StreamableHTTPSessionManager(
                proxy,
                stateless=True,
                json_response=True,
                security_settings=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=[AUTHORITY],
                    allowed_origins=[],
                ),
            )
            await enter(manager.run())
            routes[path] = manager, grants

        async def app(scope, receive, send):
            headers = Headers(scope=scope)
            path = scope["path"]
            if headers.getlist("host") != [AUTHORITY] or "origin" in headers:
                status = 403
            elif path not in routes or scope["query_string"]:
                status = 404
            elif scope["method"] != "POST":
                status = 405
            else:
                manager, grants = routes[path]
                auth = headers.getlist("authorization")
                if len(auth) == 1 and any(
                    hmac.compare_digest(auth[0].encode("latin-1"), grant)
                    for grant in grants
                ):
                    await manager.handle_request(scope, receive, send)
                    return
                status = 401
            await Response(status_code=status)(scope, receive, send)

        yield app


async def serve(servers):
    async with gateway(servers, os.environ) as app:
        config = uvicorn.Config(
            app,
            host=HOST,
            port=PORT,
            lifespan="off",
            ws="none",
            proxy_headers=False,
            access_log=False,
            log_level="warning",
        )
        print(
            f"Poolhouse on http://{AUTHORITY} · {len(servers)} server(s) · Ctrl-C to stop",
            flush=True,
        )
        await uvicorn.Server(config).serve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path, help="Trusted local JSON file")
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    try:
        asyncio.run(serve(json.loads(args.registry.read_text(encoding="utf-8"))))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError) as error:
        parser.exit(1, f"Poolhouse configuration error. {error}\n")
    except (ExceptionGroup, RuntimeError, TimeoutError):
        parser.exit(
            1,
            "Poolhouse stopped. Check the server commands and required environment variables.\n",
        )
