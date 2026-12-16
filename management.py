"""Manage a user's local Poolhouse registry and optional macOS LaunchAgent."""

import argparse
import asyncio
import hashlib
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
LABEL = "wtf.poolhouse.gateway"
COMMANDS = (
    "init",
    "config",
    "add",
    "remove",
    "list",
    "status",
    "serve",
    "install",
    "start",
    "stop",
    "restart",
    "uninstall",
)


def load(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate registry key")
        return obj

    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise TypeError("Expected a registry object")
    return data


def write_private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def save_changes(path, incoming, remove, validate):
    import fcntl

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = load(path) if path.exists() else {}
        if incoming:
            validate(incoming)
            if entries.keys() & incoming.keys():
                raise ValueError(
                    "Name already in use. Choose a new name or remove the old entry first."
                )
            entries.update(incoming)
        else:
            if remove not in entries:
                raise ValueError("Unknown server. See ./poolhouse list.")
            del entries[remove]
        if entries:
            validate(entries)
        write_private(path, (json.dumps(entries, indent=2) + "\n").encode())


def edit(path, args, validate):
    if args.action == "add":
        incoming = load(args.file)
        validate(incoming)
        if args.client:
            for entry in incoming.values():
                entry["clients"] = list(dict.fromkeys(args.client))
        save_changes(path, incoming, None, validate)
        names = ", ".join(incoming)
    else:
        save_changes(path, None, args.name, validate)
        names = args.name
    print(f"Saved {path} ({names}). Restart the gateway to apply the change.")
    if args.action == "remove":
        print(
            "Until restart the old route remains active. Remove its HTTP entry from each client too."
        )


def revision(entries):
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def status(authority, entries):
    try:
        response = httpx.get(f"http://{authority}/healthz", timeout=2, trust_env=False)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        print(f"No Poolhouse response on {authority}.")
        return 1
    if not isinstance(data, dict) or data.get("service") != "poolhouse":
        print(f"A different service is listening on {authority}.")
        return 1
    live = data["servers"]
    pending = data.get("registry") != revision(entries)
    if pending:
        print(
            "Live settings differ from this file. Check the registry and restart to apply it."
        )
    print(f"Poolhouse running on {authority}")
    for name in sorted(entries.keys() | live.keys()):
        record = live.get(name)
        if record is None:
            print(name, "pending addition")
        else:
            suffix = " (absent from saved registry)" if name not in entries else ""
            print(f"{name}  {record['state']}  restarts={record['restarts']}{suffix}")
    return int(
        pending
        or entries.keys() != live.keys()
        or any(v["state"] != "up" for v in live.values())
    )


def make_agent(registry, env_file, wrapper):
    python = Path(sys.executable)
    args = [str(python), str(ROOT / "poolhouse.py"), "serve", str(registry)]
    if wrapper:
        launcher = wrapper.expanduser().resolve(strict=True)
        if not launcher.is_file() or not os.access(launcher, os.X_OK):
            raise ValueError("Wrapper must be executable")
        args.insert(0, str(launcher))
    else:
        source = env_file.expanduser().resolve(strict=True)
        stat = source.stat()
        if not source.is_file() or stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise ValueError("Use a private environment file owned by you (chmod 600)")
        uv = shutil.which("uv")
        if not uv:
            raise ValueError("Install uv before setting up automatic startup")
        args = [uv, "run", "--locked", "--env-file", str(source), *args]
    return {
        "Label": LABEL,
        "ProgramArguments": args,
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "EnvironmentVariables": {"PATH": os.environ["PATH"]},
    }


def launchctl(*args, check=True):
    result = subprocess.run(["/bin/launchctl", *args], capture_output=True, check=False)
    if check and result.returncode:
        raise ValueError(
            f"launchctl {args[0]} failed ({result.returncode}). Check your macOS login session."
        )
    return result.returncode == 0


def check_port(authority):
    host, port = authority.split(":")
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, int(port)))
        except OSError as exc:
            raise ValueError(
                f"{authority} is already in use. No running service was changed."
            ) from exc


def service(args, registry, authority):
    if sys.platform != "darwin":
        raise ValueError(
            "Login service management requires macOS. Use ./poolhouse serve instead."
        )
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    loaded = launchctl("print", target, check=False)
    action = args.action
    if action == "install":
        if loaded or plist.exists():
            raise ValueError(
                "Already installed. Use start or restart, or uninstall before reinstalling."
            )
        check_port(authority)
        agent = make_agent(registry, args.env_file, args.wrapper)
        write_private(plist, plistlib.dumps(agent))
        try:
            launchctl("bootstrap", domain, str(plist))
        except (OSError, ValueError):
            plist.unlink(missing_ok=True)
            raise
    else:
        if not plist.exists():
            raise ValueError("No managed LaunchAgent installed")
        agent = plistlib.loads(plist.read_bytes())
        if agent.get("Label") != LABEL or agent.get("WorkingDirectory") != str(ROOT):
            raise ValueError("This agent belongs to a different checkout")
        if action in ("stop", "uninstall"):
            if loaded:
                launchctl("bootout", target)
            if action == "uninstall":
                plist.unlink()
                print("Removed login service. Kept registry and environment files.")
            else:
                print(
                    "Stopped for this login. Use start to resume or uninstall to disable login startup."
                )
            return
        if not loaded:
            check_port(authority)
            launchctl("bootstrap", domain, str(plist))
        elif action == "restart":
            launchctl("kickstart", "-k", target)
    print("Login service loaded. Check ./poolhouse status for server readiness.")


def main(validate, serve, authority):
    registry = Path.home() / ".config/poolhouse/servers.json"
    parser = argparse.ArgumentParser(
        prog="poolhouse", description="Manage local MCP servers"
    )
    subs = parser.add_subparsers(dest="action", required=True)
    init = subs.add_parser("init", help="Choose local servers and preview client setup")
    init.add_argument(
        "--source",
        action="append",
        metavar="CLIENT=FILE",
        help="Read only the specified JSON, TOML or YAML client files. Repeatable.",
    )
    config = subs.add_parser("config", help="Print HTTP configuration for a client")
    config.add_argument("client")
    config.add_argument("--format", choices=("json", "toml", "yaml"))
    add = subs.add_parser("add", help="Import one or more servers from a JSON file")
    add.add_argument("file", type=Path)
    add.add_argument(
        "--client",
        action="append",
        help="Override allowed clients. Repeat for each client.",
    )
    subs.add_parser("remove", help="Remove a server by registry name").add_argument(
        "name"
    )
    subs.add_parser("list", help="List saved servers and allowed clients")
    subs.add_parser(
        "status", help="Report live health and restart counts"
    ).add_argument("file", nargs="?", type=Path, default=registry)
    subs.add_parser("serve", help="Run in the foreground").add_argument(
        "file", nargs="?", type=Path, default=registry
    )
    install = subs.add_parser("install", help="Install and start a macOS login service")
    source = install.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--env-file", type=Path, help="Private file for uv to load at each startup"
    )
    source.add_argument(
        "--wrapper",
        type=Path,
        help="Executable that supplies the environment then runs its arguments",
    )
    for action in ["start", "restart", "stop", "uninstall"]:
        subs.add_parser(action, help=f"{action.capitalize()} the macOS login service")
    argv = sys.argv[1:]
    if argv and not argv[0].startswith("-") and argv[0] not in COMMANDS:
        argv.insert(0, "serve")
    args = parser.parse_args(argv)
    try:
        if args.action in ("add", "remove"):
            edit(registry, args, validate)
            return
        if args.action in ("stop", "uninstall"):
            service(args, registry, authority)
            return
        path = args.file if args.action in ("serve", "status") else registry
        entries = load(path) if path.exists() or path != registry else {}
        if entries:
            validate(entries)
        if args.action in ("init", "config"):
            import onboarding

            if args.action == "init":
                changes = onboarding.choose(args.source, entries, validate, authority)
                if changes:
                    save_changes(registry, changes, None, validate)
                    print(f"Saved {registry}. Client files are unchanged.")
                    onboarding.instructions(changes)
            else:
                print(onboarding.render(entries, args.client, authority, args.format))
        elif args.action == "list":
            print(path)
            for name, entry in entries.items():
                print(
                    f"{name}  {', '.join(entry['clients'])}  http://{authority}/servers/{name}/mcp"
                )
        elif args.action == "status":
            sys.exit(status(authority, entries))
        elif args.action == "serve":
            if not path.exists():
                raise ValueError(
                    "No registry. Start with ./poolhouse add examples/context7.json"
                )
            check_port(authority)
            asyncio.run(serve(entries))
        else:
            if args.action == "install" and not entries:
                raise ValueError("Add a server first")
            service(args, registry, authority)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, TypeError) as error:
        parser.exit(1, f"Poolhouse: {error}\n")
    except (ExceptionGroup, RuntimeError):
        parser.exit(1, "Poolhouse stopped. Check the server commands and settings.\n")
