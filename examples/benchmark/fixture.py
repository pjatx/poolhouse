"""Deterministic stdio tool for the benchmark, with a loopback-only network guard."""

import argparse
import hashlib
import ipaddress
import json
import os
import socket
import subprocess
import sys

GUARDED = {
    "socket.connect",
    "socket.sendto",
    "socket.sendmsg",
    "socket.getaddrinfo",
    "socket.gethostbyname",
}


def reply(guest, call):
    digest = hashlib.sha256(f"{guest}:{call}".encode("utf-8")).hexdigest()[:16]
    return f"{guest} {call} {digest}"


def loopback(host):
    if host in (None, "", b""):
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host).lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def target(event, args):
    if event in ("socket.getaddrinfo", "socket.gethostbyname"):
        return None if loopback(args[0]) else args[0]
    sock, address = args[0], args[-1]
    if address is None or sock.family == socket.AF_UNIX:
        return None
    if sock.family in (socket.AF_INET, socket.AF_INET6) and loopback(address[0]):
        return None
    return address


def ps_env():
    """The environment for every ps call that reads a process start time.

    `lstart` prints local time, and the gateway and stdio launches do not pass
    the caller's TZ on, so every identity lookup pins the same zone.
    """
    return {**os.environ, "LC_ALL": "C", "TZ": "UTC0"}


def read_start(pid, timeout=5):
    """The kernel start time of pid as `ps -o lstart=` prints it.

    This is the start half of every (pid, start) process identity the runner
    registers, so the fixture and the runner must both use it. Raises OSError
    or SubprocessError when ps fails, including when pid is not running.
    """
    done = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
        env=ps_env(),
    )
    return " ".join(done.stdout.split()) or None


def process_start(pid):
    """The start time of pid, or None when it cannot be read."""
    try:
        return read_start(pid)
    except (OSError, subprocess.SubprocessError):
        return None


def guard(log, role):
    def write(record):
        with open(log, "a", encoding="utf-8") as file:
            file.write(json.dumps(record) + "\n")

    def hook(event, args):
        if event not in GUARDED:
            return
        blocked = target(event, args)
        if blocked is None:
            return
        write({"blocked": event, "target": repr(blocked), "role": role})
        raise PermissionError(f"Benchmark guard blocked {event} to {blocked!r}")

    sys.addaudithook(hook)
    # The exact identity of this launch, so the runner owns it even if it exits
    # before the next process scan. A null start installs the guard but
    # registers nothing; the runner reports it unless a scan saw this pid.
    pid = os.getpid()
    write({"installed": role, "pid": pid, "start": process_start(pid)})


def main():
    parser = argparse.ArgumentParser(description="Benchmark stdio fixture")
    parser.add_argument("--guard-log", required=True)
    parser.add_argument("--trial", required=True)
    args = parser.parse_args()
    guard(args.guard_log, "fixture")
    # Imported after the guard so the server's own imports run under it.
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("bench", log_level="WARNING")

    @server.tool()
    def lookup(guest: str, call: int) -> str:
        """Return a fixed reply for the guest and call number."""
        return reply(guest, call)

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
