"""Preview local stdio imports without running launch commands or editing clients."""

import json
import os
import re
import tomllib
from pathlib import Path

import yaml

from management import NAME, ROOT, aliases, load, pass_name


def sources(specs):
    home = Path.home()
    if not specs:
        defaults = {
            "claude": home / ".claude.json",
            "codex": Path(os.getenv("CODEX_HOME") or home / ".codex") / "config.toml",
            "hermes": Path(os.getenv("HERMES_HOME") or home / ".hermes")
            / "config.yaml",
        }
        return {k: v for k, v in defaults.items() if v.is_file()}
    paths = {}
    for spec in specs:
        client, sep, value = spec.partition("=")
        if not sep or not value or not re.fullmatch(NAME, client) or client in paths:
            raise ValueError("Use --source client=path once per lowercase client name")
        paths[client] = Path(value).expanduser()
    return paths


def read_servers(path):
    if not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError("Expected a regular file up to 8 MB")
    if path.suffix == ".json":
        doc = load(path)
    elif path.suffix == ".toml":
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    elif path.suffix in (".yml", ".yaml"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    else:
        raise ValueError("Unsupported config format")
    if isinstance(doc, dict):
        servers = doc.get("mcpServers", doc.get("mcp_servers", {}))
        if isinstance(servers, dict):
            return servers
    raise ValueError("Invalid client config")


def local(entry):
    """Only migrate simple launches. Never copy literal environment values."""
    if (
        not isinstance(entry, dict)
        or entry.get("type", "stdio") != "stdio"
        or entry.get("enabled", True) is not True
    ):
        return None
    if entry.keys() - {"command", "args", "env", "env_vars", "type", "enabled"}:
        return None
    command = entry.get("command")
    args = entry.get("args", [])
    if not isinstance(command, str) or not re.fullmatch(
        r"(?:(?:/[\w. +@-]+)*/)?[\w.+-]+", command
    ):
        return None
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return None
    exe = Path(command).name
    if exe in ("npx", "uvx") and not args:
        return None
    # Free-form flags, scripts and positional arguments can contain private data.
    if args:
        if exe in ("npx", "uvx"):
            packages = args[1:] if exe == "npx" and args[0] in ("-y", "--yes") else args
            if len(packages) != 1 or not re.fullmatch(
                r"(?:@[\w.-]+/)?[\w][\w.-]*(?:@[\w.-]+|==[\w.-]+)?", packages[0]
            ):
                return None
        elif exe == "github-mcp-server":
            if args not in (
                ["stdio"],
                ["stdio", "--read-only"],
                load(ROOT / "examples/github.json")["github"]["args"],
            ):
                return None
        elif exe != "sentry" or args != ["mcp"]:
            return None
    env = entry.get("env", {})
    names = entry.get("env_vars", [])
    if (
        not isinstance(env, dict)
        or not isinstance(names, list)
        or not all(isinstance(n, str) for n in names)
    ):
        return None
    if any(not isinstance(k, str) or v != "${" + k + "}" for k, v in env.items()):
        return None
    result = {"command": command, "args": args}
    if env or names:
        result["env"] = sorted(set(names).union(env))
    return result


def discover(specs, existing, validate):
    choices = {}
    skipped = 0
    for client, path in sources(specs).items():
        try:
            items = read_servers(path)
        except (OSError, TypeError, ValueError, yaml.YAMLError, RecursionError):
            print(f"Skipped {client}. Check its file, format and permissions.")
            continue
        for name, item in items.items():
            entry = local(item)
            if not isinstance(name, str) or name in existing or not entry:
                skipped += 1
                continue
            try:
                validate({name: dict(entry, clients=[client])})
            except ValueError:
                skipped += 1
                continue
            key = (name, json.dumps(entry, sort_keys=True))
            choices.setdefault(key, dict(entry, clients=[]))["clients"].append(client)
    if skipped:
        print(
            f"Skipped {skipped} existing, remote or unsupported entries. See OPERATIONS.md."
        )
    return [(name, entry) for (name, _), entry in choices.items()]


def default_format(client):
    kind = client.partition("-")[0]
    return {"codex": "toml", "hermes": "yaml"}.get(kind, "json")


def render(entries, client, authority, fmt=None, command="./poolhouse"):
    routes = {
        aliases(name, e)[client]: f"http://{authority}/servers/{name}/mcp"
        for name, e in entries.items()
        if client in e["clients"]
    }
    if not routes:
        raise ValueError(f"No servers for that client. See {command} list.")
    # A profile such as hermes-work takes the default of the client before the hyphen.
    fmt = fmt or default_format(client)
    key = pass_name(client)
    if fmt == "toml":
        return "\n\n".join(
            f'[mcp_servers.{name}]\nurl = "{url}"\nbearer_token_env_var = "{key}"'
            for name, url in routes.items()
        )
    servers = {
        name: {"url": url, "headers": {"Authorization": "Bearer ${" + key + "}"}}
        for name, url in routes.items()
    }
    if fmt == "yaml":
        return yaml.safe_dump({"mcp_servers": servers}, sort_keys=False).rstrip()
    return json.dumps(
        {"mcpServers": {k: {"type": "http", **v} for k, v in servers.items()}}, indent=2
    )


def clients(entries):
    return sorted({c for e in entries.values() for c in e["clients"]})


def instructions(entries, command="./poolhouse"):
    print(
        f"New gateway? Run {command} setup to generate passes and client files.\n"
        "Or supply a different random 32-byte hex pass for each client to the gateway and the matching client."
    )
    for client in clients(entries):
        print(f"  {pass_name(client)}   {command} config {client}")
    required = sorted({k for e in entries.values() for k in e.get("env", [])})
    if required:
        print("Gateway environment also needs", ", ".join(required))
    print(
        f"Run {command} serve or restart the installed service with {command} restart. Check {command} status."
    )
    print(
        "Then replace each selected local launch entry with its HTTP settings and reconnect. See OPERATIONS.md."
    )


def choose(specs, existing, validate, authority, command="./poolhouse"):
    print("Share only trusted, stateless commands that can use the same account.")
    choices = discover(specs, existing, validate)
    for example in ("custom", "context7", "github", "linear", "sentry"):
        if example not in existing:
            entry = load(ROOT / f"examples/{example}.json")[example]
            choices.append((example, dict(entry, clients=[])))
    if not choices:
        print(f"No new servers available. Use {command} list to see saved servers.")
        return
    for i, (name, entry) in enumerate(choices, 1):
        origin = ", ".join(entry["clients"]) or "bundled example"
        print(f"{i}. {name} ({origin})", json.dumps([entry["command"], *entry["args"]]))
    numbers = {str(i): item for i, item in enumerate(choices, 1)}
    print(
        "Use lowercase client names such as editor, terminal or codex. Enter accepts detected clients."
    )
    try:
        selection = input(
            "Server numbers, separated by spaces (Enter cancels) > "
        ).split()
        if not selection:
            return
        changes = {}
        for number in selection:
            if number not in numbers:
                raise ValueError("Choose numbers from the list. Nothing saved.")
            name, entry = numbers[number]
            if name in changes:
                raise ValueError("Choose one launch per server name. Nothing saved.")
            default = entry["clients"]
            hint = ", ".join(default) or "required"
            chosen = (
                input(f"Clients for {name} [{hint}] > ").replace(",", " ").split()
                or default
            )
            changes[name] = dict(entry, clients=list(dict.fromkeys(chosen)))
        # Check against saved profiles too, so collisions fail before the preview.
        validate({**existing, **changes})
        print("Proposed registry additions")
        print(json.dumps(changes, indent=2))
        for client in clients(changes):
            print(f"HTTP settings for {client}")
            print(render(changes, client, authority, command=command))
        if input(
            "Save these additions to the Poolhouse registry only? [y/N] > "
        ).strip().lower() in ("y", "yes"):
            return changes
    except (EOFError, KeyboardInterrupt):
        print()
    print("Nothing saved.")
