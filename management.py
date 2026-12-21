"""Manage a user's local Poolhouse registry and optional macOS or Linux user service."""

import argparse
import asyncio
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
LABEL = "wtf.poolhouse.gateway"
UNIT = "poolhouse.service"
DEFAULT_PORT = 18790
HEALTH_DEADLINE = 2
HEALTH_LIMIT = 64 * 1024
# Room for one route record: a 63-character name, its state and restart count.
HEALTH_ROUTE_LIMIT = 256
COMMANDS = (
    "init",
    "prepare-env",
    "setup",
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


def label(instance):
    return f"{LABEL}.{instance}" if instance else LABEL


def unit(instance):
    return f"poolhouse-{instance}.service" if instance else UNIT


def registry_path(instance):
    config = Path.home() / ".config/poolhouse"
    if instance:
        return config / "instances" / instance / "servers.json"
    return config / "servers.json"


def options(instance, port):
    """Global options that select a non-default instance or port."""
    selected = ["--instance", instance] if instance else []
    if port and port != DEFAULT_PORT:
        selected += ["--port", str(port)]
    return selected


def prefix(instance, port):
    """The command to print in hints so copied commands reach the same instance."""
    return " ".join(["./poolhouse", *options(instance, port)])


def global_options(argv):
    """Consume leading --instance and --port options. Return them and the rest."""
    argv = list(argv)
    found = {}
    while argv and argv[0].partition("=")[0] in ("--instance", "--port"):
        flag, sep, value = argv.pop(0).partition("=")
        if not sep:
            if not argv:
                raise ValueError(f"{flag} needs a value")
            value = argv.pop(0)
        if flag in found:
            raise ValueError(f"Use {flag} once")
        found[flag] = value
    instance = found.get("--instance")
    if instance is not None and not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", instance):
        raise ValueError(
            "Instance names start with a lowercase letter and use up to 32 lowercase letters, digits or hyphens"
        )
    port = found.get("--port")
    if port is not None:
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1024 <= int(port) <= 65535:
            raise ValueError("Use a port number from 1024 to 65535")
        port = int(port)
    return instance, port, argv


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


def make_registry_dir(folder):
    # Path.mkdir(parents=True) uses the default mode for intermediate folders.
    if not folder.parent.exists():
        make_registry_dir(folder.parent)
    folder.mkdir(mode=0o700, exist_ok=True)


def save_changes(path, incoming, remove, validate, command="./poolhouse"):
    import fcntl

    make_registry_dir(path.parent)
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
                raise ValueError(f"Unknown server. See {command} list.")
            del entries[remove]
        if entries:
            validate(entries)
        write_private(path, (json.dumps(entries, indent=2) + "\n").encode())


def edit(path, args, validate, command="./poolhouse"):
    if args.action == "add":
        incoming = load(args.file)
        validate(incoming)
        if args.client:
            for entry in incoming.values():
                entry["clients"] = list(dict.fromkeys(args.client))
        save_changes(path, incoming, None, validate, command)
        names = ", ".join(incoming)
    else:
        save_changes(path, None, args.name, validate, command)
        names = args.name
    print(f"Saved {path} ({names}). Restart the gateway to apply the change.")
    if args.action == "remove":
        print(
            "Until restart the old route remains active. Remove its HTTP entry from each client too."
        )


def revision(entries):
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def health(authority, routes=0):
    """Read a JSON /healthz within a total deadline and size cap, or raise ValueError.

    The cap grows with the number of routes the caller expects, so a large valid
    registry still reports. A worker thread bounds the whole exchange, headers
    included, because httpx timeouts only bound each single wait.
    """
    limit = HEALTH_LIMIT + HEALTH_ROUTE_LIMIT * routes
    result = {}

    def probe():
        try:
            result["body"] = read_health(authority, limit)
        except BaseException as exc:  # handed to the caller below
            result["error"] = exc

    worker = threading.Thread(target=probe, daemon=True)
    worker.start()
    worker.join(HEALTH_DEADLINE)
    if worker.is_alive():
        raise ValueError("Health response is too slow")
    if "error" in result:
        raise result["error"]
    try:
        return json.loads(result["body"])
    except (RecursionError, ValueError) as exc:
        raise ValueError("Health response is not valid JSON") from exc


def read_health(authority, limit):
    url = f"http://{authority}/healthz"
    with httpx.stream(
        "GET",
        url,
        headers={"Accept-Encoding": "identity"},
        timeout=HEALTH_DEADLINE,
        trust_env=False,
    ) as response:
        response.raise_for_status()
        if response.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise ValueError("Health response is not JSON")
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise ValueError("Health response is compressed")
        body = b""
        # Count raw bytes, so nothing is decoded before the cap applies.
        for chunk in response.iter_raw():
            body += chunk
            if len(body) > limit:
                raise ValueError("Health response is too large")
    return body


def same_instance(data, instance):
    """A named instance reports its name. The default instance reports none."""
    if instance:
        return data.get("instance") == instance
    return "instance" not in data


def status(authority, entries, instance=None):
    try:
        data = health(authority, len(entries))
    except (httpx.HTTPError, ValueError):
        print(f"No Poolhouse response on {authority}.")
        return 1
    if not isinstance(data, dict) or data.get("service") != "poolhouse":
        print(f"A different service is listening on {authority}.")
        return 1
    if not same_instance(data, instance):
        print(f"A different Poolhouse instance is listening on {authority}.")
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


def check_settings_dir(folder):
    current = Path.home()
    for part in folder.relative_to(current).parts:
        current /= part
        current.mkdir(mode=0o700, exist_ok=True)
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError(f"Check ownership and permissions on {current}")


def prepare_env(folder):
    """Create a private service file without reading or replacing its contents."""
    check_settings_dir(folder)
    path = folder / "service.env"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        existing = path.lstat()
        if (not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid()
                or existing.st_nlink != 1):
            raise ValueError(f"Expected a regular file owned only by you at {path}")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except PermissionError:
            # An owner can change mode even when no read or write bits are set.
            # Linux O_PATH pins the file without requiring read access.
            if sys.platform.startswith("linux"):
                handle = os.open(path, os.O_PATH | os.O_NOFOLLOW)
                try:
                    info = os.fstat(handle)
                    if not os.path.samestat(existing, info) or info.st_nlink != 1:
                        raise ValueError(f"File changed at {path}")
                    os.chmod(f"/proc/self/fd/{handle}", 0o600)
                finally:
                    os.close(handle)
            elif os.chmod in os.supports_follow_symlinks:
                os.chmod(path, 0o600, follow_symlinks=False)
            else:
                raise
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    else:
        existing = os.fstat(fd)
    try:
        info = os.fstat(fd)
        if (not os.path.samestat(existing, info) or info.st_nlink != 1
                or not os.path.samestat(info, path.lstat())):
            raise ValueError(f"File changed at {path}")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return path


def service_command(registry, env_file, wrapper, instance=None, port=None, audit_log=None):
    python = Path(sys.executable)
    args = [
        str(python),
        str(ROOT / "poolhouse.py"),
        *options(instance, port),
        "serve",
        str(registry),
    ]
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


def make_agent(registry, env_file, wrapper, instance=None, port=None, audit_log=None):
    return {
        "Label": label(instance),
        "ProgramArguments": service_command(registry, env_file, wrapper, instance, port, audit_log),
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
    in_use = ValueError(f"{authority} is already in use. No running service was changed.")
    # A wildcard listener accepts loopback connections, yet on macOS a reusable
    # bind to the loopback address still succeeds beside it. Try to connect first.
    # Only a refusal means nobody listens. A full accept queue resets or times out.
    try:
        socket.create_connection((host, int(port)), timeout=0.5).close()
    except ConnectionRefusedError:
        pass
    except OSError as exc:
        raise in_use from exc
    else:
        raise in_use
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, int(port)))
        except OSError as exc:
            raise in_use from exc


def unit_text(value):
    if any(ord(c) < 32 for c in value):
        raise ValueError("Service paths must be on one line without control characters")
    return value.replace("%", "%%")


def unit_arg(value):
    return '"' + unit_text(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def make_unit(registry, env_file, wrapper, instance=None, port=None, audit_log=None):
    command = service_command(registry, env_file, wrapper, instance, port, audit_log)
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


class SystemctlUnavailable(ValueError):
    pass


def systemctl(*args):
    try:
        result = subprocess.run(
            ["systemctl", "--user", *args], capture_output=True, text=True, check=False
        )
    except FileNotFoundError as exc:
        raise SystemctlUnavailable("systemctl unavailable") from exc
    if result.returncode:
        name = next((a for a in args if a.endswith(".service")), UNIT)
        raise ValueError(
            f"systemctl --user {args[0]} failed. Check your systemd user session and journalctl --user -u {name}."
        )
    return result.stdout.strip()


def installed(command, authority, args):
    """Return the authority an installed service binds. Refuse a different --port."""
    script = str(ROOT / "poolhouse.py")
    rest = command[command.index(script) + 1 :] if script in command else []
    port = global_options(rest)[1] or DEFAULT_PORT
    if getattr(args, "port", None) not in (None, port):
        raise ValueError(
            f"This service is installed on port {port}. Omit --port or use --port {port}."
        )
    return f"{authority.rsplit(':', 1)[0]}:{port}"


def check_start(authority, instance, registry=None):
    """Start only on a free port or one held by this instance's own gateway."""
    try:
        check_port(authority)
    except ValueError:
        try:
            routes = len(load(registry)) if registry and registry.exists() else 0
        except (OSError, TypeError, ValueError):
            routes = 0
        try:
            data = health(authority, routes)
            ours = isinstance(data, dict) and data.get("service") == "poolhouse"
            ours = ours and same_instance(data, instance)
        except (httpx.HTTPError, ValueError):
            ours = False
        if not ours:
            raise


def linux_service(args, registry, authority):
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not config.is_absolute():
        raise ValueError("XDG_CONFIG_HOME must be absolute")
    instance = getattr(args, "instance", None)
    name = unit(instance)
    path = config / "systemd/user" / name
    action = args.action
    if action == "install":
        exists = f"{name} already exists. Use start or restart if installed."
        if path.is_symlink() or path.exists():
            raise ValueError(exists)
        check_port(authority)
        if systemctl("show", "-p", "LoadState", "--value", name) != "not-found":
            raise ValueError(exists)
        port = int(authority.rsplit(":", 1)[1])
        text = make_unit(registry, args.env_file, args.wrapper, instance, port, getattr(args, "audit_log", None))
        write_private(path, text.encode())
        try:
            systemctl("daemon-reload")
            check_fragment(path, name)
        except (ValueError, OSError):
            path.unlink(missing_ok=True)
            raise
        try:
            systemctl("enable", "--now", name)
        except (ValueError, OSError):
            for step, cleanup in (
                ("disable service", lambda: systemctl("disable", "--now", name)),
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
        # Split on newlines only. str.splitlines() also breaks on characters
        # such as U+2028, which can appear inside a quoted path argument.
        lines = path.read_text(encoding="utf-8").split("\n")
        if (
            "Description=Poolhouse local MCP gateway" not in lines
            or f"WorkingDirectory={unit_text(str(ROOT))}" not in lines
        ):
            raise ValueError("This unit does not belong to this checkout")
        start = "ExecStart=:"
        command = next(
            (shlex.split(line[len(start) :]) for line in lines if line.startswith(start)),
            [],
        )
        authority = installed([a.replace("%%", "%") for a in command], authority, args)
        check_fragment(path, name)
        if action == "uninstall":
            systemctl("disable", "--now", name)
            path.unlink()
            systemctl("daemon-reload")
            print("Removed user service. Kept registry and environment files.")
            return
        if action == "stop":
            systemctl("stop", name)
            print("Stopped. Automatic startup remains enabled.")
            return
        check_start(authority, instance, registry)
        systemctl(action, name)
    ready = prefix(instance, int(authority.rsplit(":", 1)[1]))
    print(f"User service started. Check {ready} status for server readiness.")


def check_fragment(path, name=UNIT):
    source = systemctl("show", "-p", "FragmentPath", "--value", name)
    if not source or Path(source).resolve() != path.resolve():
        raise ValueError(
            f"User systemd did not load {path}. Check your unit search path."
        )


def service(args, registry, authority):
    instance = getattr(args, "instance", None)
    command = prefix(instance, getattr(args, "port", None))
    if sys.platform == "linux":
        try:
            return linux_service(args, registry, authority)
        except SystemctlUnavailable as exc:
            raise ValueError(f"{exc}. Use {command} serve instead.") from exc
    if sys.platform != "darwin":
        raise ValueError(
            f"Automatic startup requires macOS or Linux with systemd. Use {command} serve instead."
        )
    name = label(instance)
    plist = Path.home() / "Library/LaunchAgents" / (name + ".plist")
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{name}"
    action = args.action
    if action == "install":
        exists = "Already installed. Use start or restart, or uninstall before reinstalling."
        if plist.exists():
            raise ValueError(exists)
        check_port(authority)
        if launchctl("print", target, check=False):
            raise ValueError(exists)
        port = int(authority.rsplit(":", 1)[1])
        agent = make_agent(registry, args.env_file, args.wrapper, instance, port, getattr(args, "audit_log", None))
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
        if agent.get("Label") != name or agent.get("WorkingDirectory") != str(ROOT):
            raise ValueError("This agent belongs to a different checkout")
        authority = installed(agent.get("ProgramArguments", []), authority, args)
        loaded = launchctl("print", target, check=False)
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
        check_start(authority, instance, registry)
        if not loaded:
            launchctl("bootstrap", domain, str(plist))
        elif action == "restart":
            launchctl("kickstart", "-k", target)
    ready = prefix(instance, int(authority.rsplit(":", 1)[1]))
    print(f"Login service loaded. Check {ready} status for server readiness.")


def main(validate, serve, authority):
    parser = argparse.ArgumentParser(
        prog="poolhouse",
        description="Manage local MCP servers",
        epilog="Before the command, --instance NAME selects a separate registry and "
        "service, and --port PORT selects the loopback port (default 18790).",
    )
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("prepare-env", help="Create or secure service.env without changing its contents")
    setup = subs.add_parser("setup", help="Generate a private gateway and client setup")
    setup.add_argument("--format", action="append", default=[], metavar="CLIENT=FORMAT",
                       help="Choose json, toml or yaml for a client. Repeatable.")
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
    ).add_argument("file", nargs="?", type=Path)
    serve_parser = subs.add_parser("serve", help="Run in the foreground")
    serve_parser.add_argument("file", nargs="?", type=Path)
    serve_parser.add_argument("--setup", action="store_true",
                              help="Load passes generated by setup for the saved registry")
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
    try:
        instance, port, argv = global_options(sys.argv[1:])
    except ValueError as error:
        parser.exit(1, f"Poolhouse: {error}\n")
    registry = registry_path(instance)
    host, default = authority.rsplit(":", 1)
    authority = f"{host}:{port or default}"
    command = prefix(instance, port)
    if argv and not argv[0].startswith("-") and argv[0] not in COMMANDS:
        argv.insert(0, "serve")
    args = parser.parse_args(argv)
    args.instance, args.port = instance, port
    if getattr(args, "audit_log", None):
        path = args.audit_log.expanduser()
        args.audit_log = path.parent.resolve() / path.name
    try:
        if args.action == "prepare-env":
            print(prepare_env(registry.parent))
            return
        if args.action in ("add", "remove"):
            edit(registry, args, validate, command)
            return
        if args.action in ("stop", "uninstall"):
            service(args, registry, authority)
            return
        path = getattr(args, "file", None) or registry
        entries = load(path) if path.exists() or path != registry else {}
        if entries:
            validate(entries)
        if args.action == "setup":
            import client_setup

            client_setup.setup(registry.parent / "setup", entries, authority, args.format, command)
        elif args.action in ("init", "config"):
            import onboarding

            if args.action == "init":
                changes = onboarding.choose(
                    args.source, entries, validate, authority, command
                )
                if changes:
                    save_changes(registry, changes, None, validate, command)
                    print(f"Saved {registry}. Client files are unchanged.")
                    onboarding.instructions(changes, command)
            else:
                print(
                    onboarding.render(
                        entries, args.client, authority, args.format, command
                    )
                )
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
            sys.exit(status(authority, entries, instance))
        elif args.action == "serve":
            if not path.exists():
                raise ValueError(
                    f"No registry. Start with {command} add examples/context7.json"
                )
            if args.setup:
                import client_setup

                if args.file or not entries:
                    raise ValueError("Use --setup with the saved registry only")
                passes = client_setup.saved_passes(
                    registry.parent / "setup", client_setup.clients(entries)
                )
                if any(os.getenv(k, v) != v for k, v in passes.items()):
                    raise ValueError("Unset conflicting client passes before using --setup")
                os.environ.update(passes)
            check_port(authority)
            asyncio.run(serve(entries, authority=authority, instance=instance, audit_log=args.audit_log))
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
