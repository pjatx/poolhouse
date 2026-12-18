"""A stdio MCP test child whose speed and silence the tests control.

Usage: child.py LOG [--startup SECONDS] [--deaf MARKER] [--ping-exit yes]

LOG collects one event per line. --startup sleeps before reading anything.
--deaf stops reading stdin after initialisation while MARKER exists (once).
--ping-exit exits, closing stdout, when a ping arrives.
Tools: pid, wait {seconds} (runs aside so pings are still answered) and
freeze {seconds} (blocks the whole child). resources/read of wait:SECONDS
replies after that delay.
"""

import json
import os
import sys
import threading
import time

LOG = sys.argv[1]
OPTIONS = dict(zip(sys.argv[2::2], sys.argv[3::2]))
TOOLS = [
    {"name": name, "inputSchema": {"type": "object"}}
    for name in ("pid", "wait", "freeze")
]
lock = threading.Lock()


def log(event):
    with lock, open(LOG, "a") as file:
        file.write(event + "\n")


def reply(id, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": id}
    message.update({"error": error} if error else {"result": result})
    with lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def text(value):
    return {"content": [{"type": "text", "text": value}]}


def later(id, name, seconds, result):
    log(f"start {name}")
    time.sleep(seconds)
    log(f"end {name}")
    reply(id, result)


def aside(*args):
    threading.Thread(target=later, args=args, daemon=True).start()


def handle(message):
    method, id = message.get("method"), message.get("id")
    params = message.get("params") or {}
    if id is None:
        marker = OPTIONS.get("--deaf")
        if method == "notifications/initialized" and marker and os.path.exists(marker):
            os.unlink(marker)
            log("deaf")
            time.sleep(3600)
    elif method == "initialize":
        log(f"init {os.getpid()}")
        reply(
            id,
            {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "child", "version": "1"},
            },
        )
    elif method == "ping":
        log("ping")
        if "--ping-exit" in OPTIONS:
            os._exit(0)
        reply(id, {})
    elif method == "tools/list":
        reply(id, {"tools": TOOLS})
    elif method == "tools/call":
        name, arguments = params["name"], params.get("arguments") or {}
        if name == "pid":
            reply(id, text(str(os.getpid())))
        elif name == "wait":
            aside(id, "wait", arguments["seconds"], text(f"done {os.getpid()}"))
        elif name == "freeze":
            log("freeze")
            time.sleep(arguments["seconds"])
    elif method == "resources/read":
        seconds = float(params["uri"].removeprefix("wait:"))
        contents = [{"uri": params["uri"], "text": "read"}]
        aside(id, "read", seconds, {"contents": contents})
    else:
        reply(id, error={"code": -32601, "message": "Method not found"})


time.sleep(float(OPTIONS.get("--startup", 0)))
while line := sys.stdin.readline():
    handle(json.loads(line))
