"""Generate a private, opt-in setup for one saved Poolhouse registry."""

import os
import re
import secrets
import stat
import tempfile
from pathlib import Path

from management import check_settings_dir, pass_name, write_private
from onboarding import clients, default_format, render


def private_file(path, limit):
    """Read only a bounded, private, single-owner file without following links."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > limit):
            raise ValueError(f"Expected a private generated file at {path}")
        return f.read(limit + 1)


def saved_passes(folder, profiles):
    check_settings_dir(folder.parent)
    info = folder.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise ValueError(f"Expected a private directory at {folder}")
    keys = [pass_name(profile) for profile in profiles]
    content = private_file(folder / "gateway.env", sum(len(k) + 66 for k in keys))
    lines = content.splitlines()
    if len(lines) != len(keys):
        raise ValueError("The generated passes do not match the saved clients")
    passes = {}
    for key, line in zip(keys, lines):
        if not re.fullmatch(key.encode() + rb"=[0-9a-f]{64}", line):
            raise ValueError("The generated passes do not match the saved clients")
        passes[key] = line[-64:].decode("ascii")
    if len(set(passes.values())) != len(passes):
        raise ValueError("Each client needs a different pass")
    return passes


def setup(folder, entries, authority, formats, command):
    profiles = clients(entries)
    if not profiles:
        raise ValueError(f"Choose servers first with {command} init")
    overrides = {}
    for spec in formats:
        name, _, fmt = spec.partition("=")
        if name not in profiles or name in overrides or fmt not in ("json", "toml", "yaml"):
            raise ValueError("Use --format client=json, toml or yaml once per saved client")
        overrides[name] = fmt

    check_settings_dir(folder.parent)
    try:
        folder.lstat()
    except FileNotFoundError:
        new = True
        passes = {pass_name(c): secrets.token_hex(32) for c in profiles}
    else:
        new = False
        passes = saved_passes(folder, profiles)

    files = {"gateway.env": "".join(f"{k}={v}\n" for k, v in passes.items())}
    for client in profiles:
        key = pass_name(client)
        fmt = overrides.get(client, default_format(client))
        files[f"client-{client}.env"] = f"{key}={passes[key]}\n"
        files[f"{client}.{fmt}"] = render(entries, client, authority, fmt) + "\n"

    if new:
        # Publish only after all settings are ready. A second concurrent setup
        # cannot replace a populated directory with rename on macOS or Linux.
        with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
            stage = Path(tmp)
            for name, data in files.items():
                write_private(stage / name, data.encode())
            stage.rename(folder)
    else:
        # Never rotate passes or overwrite edits on a repeat invocation.
        for name, data in files.items():
            expected = data.encode()
            if private_file(folder / name, len(expected)) != expected:
                raise ValueError(f"Settings changed at {folder / name}. See OPERATIONS.md")

    print("Created" if new else "Reusing", folder)
    print(f"Start the gateway with {command} serve --setup")
    print("For a user service use", folder / "gateway.env")
    required = sorted({key for entry in entries.values() for key in entry.get("env", [])})
    if required:
        print("Gateway environment also needs", ", ".join(required))
    for client in profiles:
        fmt = overrides.get(client, default_format(client))
        print(f"  {client}: {client}.{fmt} and client-{client}.env")
    print("Give each client only its own files. Existing client settings are unchanged.")
