"""Manage a user's local Poolhouse registry and optional macOS or Linux user service."""

import argparse
import asyncio
import hashlib
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
LABEL = "wtf.poolhouse.gateway"
UNIT = "poolhouse.service"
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
# Server names, profile names and client aliases share one safe key format.
NAME = r"[a-z][a-z0-9_-]{0,62}"


def pass_name(profile):
    return "POOLHOUSE_" + profile.upper().replace("-", "_")


def aliases(name, entry):
    """Map each profile on a route to the server name its client config uses."""
    clients = entry["clients"]
    return dict(clients) if isinstance(clients, dict) else dict.fromkeys(clients, name)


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
    live = data.get("servers")
    registry = data.get("registry")
    if not isinstance(live, dict) or any(
        not isinstance(record, dict)
        or not isinstance(record.get("state"), str)
        or type(record.get("restarts")) is not int
        or record["restarts"] < 0
        for record in live.values()
    ) or not (isinstance(registry, str) and re.fullmatch(r"[0-9a-f]{64}", registry)):
        print(f"Unrecognized Poolhouse health response on {authority}.")
        return 1
    pending = registry != revision(entries)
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
    degraded = (
        pending
        or entries.keys() != live.keys()
        or any(v["state"] != "up" for v in live.values())
    )
    return 2 if degraded else 0


def service_command(registry, env_file, wrapper, audit_log=None):
    python = Path(sys.executable)
    args = [str(python), str(ROOT / "poolhouse.py"), "serve", str(registry)]
    if audit_log:
        args += ["--audit-log", str(audit_log)]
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
        args = [
            str(Path(uv).absolute()),
            "run",
            "--locked",
            "--env-file",
            # uv accepts multiple space-separated paths in one --env-file argument.
            str(source).replace("\\", "\\\\").replace(" ", "\\ "),
            *args,
        ]
    return args


def make_agent(registry, env_file, wrapper, audit_log=None):
    return {
        "Label": LABEL,
        "ProgramArguments": service_command(registry, env_file, wrapper, audit_log),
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


def unit_text(value):
    if any(ord(c) < 32 for c in value):
        raise ValueError("Service paths must be on one line without control characters")
    return value.replace("%", "%%")


def unit_arg(value):
    return '"' + unit_text(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def make_unit(registry, env_file, wrapper, audit_log=None):
    command = service_command(registry, env_file, wrapper, audit_log)
    # The colon prefix keeps systemd from expanding dollar signs in arguments.
    return f"""[Unit]
Description=Poolhouse local MCP gateway

[Service]
Type=exec
WorkingDirectory={unit_text(str(ROOT))}
Environment={unit_arg("PATH=" + os.environ["PATH"])}
ExecStart=:{" ".join(unit_arg(arg) for arg in command)}
SuccessExitStatus=143
Restart=always
RestartSec=30s

[Install]
WantedBy=default.target
"""


def systemctl(*args):
    try:
        result = subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True, check=False
        )
    except FileNotFoundError as exc:
        raise ValueError(
            "systemctl unavailable. Use ./poolhouse serve instead."
        ) from exc
    if result.returncode:
        raise ValueError(
            f"systemctl --user {args[0]} failed. Check your systemd user session and journalctl --user -u {UNIT}."
        )
    return result.stdout.strip()


def linux_service(args, registry, authority):
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config.is_absolute():
        raise ValueError("XDG_CONFIG_HOME must be absolute")
    path = config / "systemd/user" / UNIT
    action = args.action
    if action == "install":
        if (
            path.is_symlink()
            or path.exists()
            or systemctl("show", "-p", "LoadState", "--value", UNIT) != "not-found"
        ):
            raise ValueError(
                f"{UNIT} already exists. Use start or restart if installed."
            )
        check_port(authority)
        unit = make_unit(registry, args.env_file, args.wrapper, args.audit_log)
        write_private(path, unit.encode())
        try:
            systemctl("daemon-reload")
            check_fragment(path)
        except (ValueError, OSError):
            path.unlink(missing_ok=True)
            raise
        try:
            systemctl("enable", "--now", UNIT)
        except (ValueError, OSError):
            for step, cleanup in (
                ("disable service", lambda: systemctl("disable", "--now", UNIT)),
                ("remove unit", lambda: path.unlink(missing_ok=True)),
                ("reload units", lambda: systemctl("daemon-reload")),
            ):
                try:
                    cleanup()
                except (ValueError, OSError):
                    print(f"Rollback could not {step}.", file=sys.stderr)
            raise
    else:
        if path.is_symlink() or not path.is_file():
            raise ValueError("No managed systemd user service installed")
        lines = path.read_text(encoding="utf-8").splitlines()
        if (
            "Description=Poolhouse local MCP gateway" not in lines
            or f"WorkingDirectory={unit_text(str(ROOT))}" not in lines
        ):
            raise ValueError("This unit does not belong to this checkout")
        check_fragment(path)
        if action == "uninstall":
            systemctl("disable", "--now", UNIT)
            path.unlink()
            systemctl("daemon-reload")
            print("Removed user service. Kept registry and environment files.")
            return
        if action == "stop":
            systemctl("stop", UNIT)
            print("Stopped. Automatic startup remains enabled.")
            return
        if systemctl("show", "-p", "ActiveState", "--value", UNIT) in (
            "inactive",
            "failed",
        ):
            check_port(authority)
        systemctl(action, UNIT)
    print("User service started. Check ./poolhouse status for server readiness.")


def check_fragment(path):
    source = systemctl("show", "-p", "FragmentPath", "--value", UNIT)
    if not source or Path(source).resolve() != path.resolve():
        raise ValueError(
            f"User systemd did not load {path}. Check your unit search path."
        )


def service(args, registry, authority):
    if sys.platform == "linux":
        return linux_service(args, registry, authority)
    if sys.platform != "darwin":
        raise ValueError(
            "Automatic startup requires macOS or Linux with systemd. Use ./poolhouse serve instead."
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
        agent = make_agent(registry, args.env_file, args.wrapper, args.audit_log)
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
    serve_parser = subs.add_parser("serve", help="Run in the foreground")
    serve_parser.add_argument("file", nargs="?", type=Path, default=registry)
    install = subs.add_parser(
        "install", help="Install and start a macOS or Linux user service"
    )
    for sub in (serve_parser, install):
        sub.add_argument(
            "--audit-log",
            type=Path,
            metavar="PATH",
            help="Append call outcomes to this private file. Off by default.",
        )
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
        subs.add_parser(action, help=f"{action.capitalize()} the user service")
    argv = sys.argv[1:]
    if argv and not argv[0].startswith("-") and argv[0] not in COMMANDS:
        argv.insert(0, "serve")
    args = parser.parse_args(argv)
    if getattr(args, "audit_log", None):
        path = args.audit_log.expanduser()
        args.audit_log = path.parent.resolve() / path.name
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
                shown = entry["clients"]
                if isinstance(shown, dict):
                    shown = [
                        p if a == name else f"{p} as {a}" for p, a in shown.items()
                    ]
                print(
                    f"{name}  {', '.join(shown)}  http://{authority}/servers/{name}/mcp"
                )
        elif args.action == "status":
            sys.exit(status(authority, entries))
        elif args.action == "serve":
            if not path.exists():
                raise ValueError(
                    "No registry. Start with ./poolhouse add examples/context7.json"
                )
            check_port(authority)
            asyncio.run(serve(entries, audit_log=args.audit_log))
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
