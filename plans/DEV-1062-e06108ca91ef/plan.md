---
ticket: DEV-1062
branch: philip/dev-1062-run-two-gateway-instances-side-by-side
base: 3eb149e8e63fb9565c5a2e12f275fd0c069cce26
mode: Full
verification: none
---

# DEV-1062: Run two gateway instances side by side without sharing state

## Outcome

Allow a second local instance to select a loopback port and separate registry and
service identity while preserving existing defaults.

Mode: **Full**. One task, five files, but it adds a public CLI option pair and changes
how the gateway, the service definitions and the generated client settings learn the
port. Not High-stakes: nothing installs or restarts the live gateway, and the merge is
attended.

## Design (resolved from repo conventions)

1. **Selection is by two global options placed before the command**:
   `./poolhouse [--instance NAME] [--port PORT] <command> ...`. Both are optional.
   No environment variable is added, because `POOLHOUSE_<CLIENT>` is already the
   client-pass namespace (a client named `port` would collide). Options before the
   command keep one shell alias per instance possible
   (`alias poolhouse-b='./poolhouse --instance b --port 18791'`).
2. **Defaults are unchanged.** With neither option: registry
   `~/.config/poolhouse/servers.json`, launchd label `wtf.poolhouse.gateway`
   (plist `~/Library/LaunchAgents/wtf.poolhouse.gateway.plist`), systemd unit
   `poolhouse.service`, authority `127.0.0.1:18790`. The generated plist and unit for
   the default instance on the default port are byte-for-byte what base generates, so
   an already-installed default service is still recognised by stop, start, restart
   and uninstall.
3. **Named instance `NAME`** (`[a-z][a-z0-9-]{0,31}`; anything else exits 1 before any
   action): registry `~/.config/poolhouse/instances/NAME/servers.json` (its lock file
   sits beside it), launchd label `wtf.poolhouse.gateway.NAME`, systemd unit
   `poolhouse-NAME.service`. Every registry command (`init`, `add`, `remove`, `list`,
   `config`, `status`, `serve`, `install`) uses the instance registry by default.
4. **Port** is an integer 1024-65535; the host stays `127.0.0.1`. Anything else
   (non-number, 0, 80, 65536) exits 1 with a clear message before any service,
   registry or file is touched. The selected authority `127.0.0.1:PORT` is used by
   `serve` (uvicorn bind), the Host-header check and the MCP SDK's DNS-rebinding
   `allowed_hosts`, `status` (healthz URL), `list` and `config` URLs, and the `init`
   preview. An occupied port is refused by the existing `check_port` before `serve`,
   `install` and a start of a stopped service, with no service change.
5. **Service command.** When the instance is named or the port is not 18790, the
   recorded command is `poolhouse.py --instance NAME --port PORT serve REGISTRY`
   (each option only when non-default), so the installed service binds the port and
   uses the registry it was installed with. Otherwise the command is unchanged.
6. **Isolation of service actions.** `stop`, `start`, `restart` and `uninstall` act
   only on the selected instance's label or unit and its own plist or unit file; the
   existing "belongs to this checkout" checks stay, applied to that instance's file.
   The "already installed" check for `install` looks only at the selected instance.
7. **Gateway threading.** `poolhouse.py` keeps `HOST`, `PORT` and `AUTHORITY` as
   defaults. `gateway()`, `make_app()`, `supervise()` and `serve()` take the authority
   (keyword with the default, so `demo.py` and existing tests keep working). `main()`
   computes the authority from `--port` and passes it to `serve`.
8. **Onboarding.** `onboarding.instructions()` and the "See ./poolhouse list" hints
   print the command prefix with the selected options
   (for example `./poolhouse --instance b --port 18791 config editor`), so copied
   commands address the same instance. Default output is unchanged.
9. **Docs.** `OPERATIONS.md` gains a short "Run a second instance" section: the two
   options, the paths and service names they select, that every command for that
   instance needs the same two options (suggest an alias), that the default instance
   is untouched, and how to remove a second instance (`uninstall`, then delete its
   registry directory).

Keep it simple (D-0719): no stored per-instance port file, no instance listing
command, no migration. A user who forgets `--port` on a named instance's command
addresses port 18790; `status` then reports the default gateway or nothing. This is
documented, not guarded.

## Task T1: instance and port selection (heavy)

Files: `management.py`, `poolhouse.py`, `onboarding.py`, `tests/test_management.py`,
`OPERATIONS.md`. The implementer runs `tdd` for the new logic.

Proof seams (tests named by behaviour, in `tests/test_management.py`; all fixtures
synthetic, temporary `HOME`, free ports picked by binding port 0; no real launchctl or
systemctl call in unit tests):

- Default selection is unchanged: label, unit, registry path, authority and the
  generated plist and unit bytes match base for the default instance and port.
- A named instance gets its own registry, label, unit and service command, and the
  service command carries `--instance` and `--port`.
- Invalid instance names and ports exit 1 and change nothing: no file written and no
  launchctl or systemctl call (mocked).
- An occupied port (a test socket bound to it) refuses `serve` and `install` without
  writing a plist or unit and without any service-manager call.
- Two real gateways side by side: two `poolhouse.py --instance X --port P serve`
  subprocesses from a temporary `HOME`, each with its own synthetic registry of the
  bundled check-in server and its own random passes. For each instance: CLI `status`
  exits 0 and names its own port; `config` and `list` print URLs on its own port; a
  request to one gateway carrying the other's Host header gets 403; an MCP client call
  through real loopback HTTP returns a child PID belonging to that instance (the two
  instances' child PIDs differ). Then one gateway is terminated and the other still
  answers with the same child PID and `status` 0.
- Service isolation (launchd and systemd paths, service manager mocked, temp `HOME` /
  `XDG_CONFIG_HOME`): install instances `a` and `b`; `stop`, `restart` and
  `uninstall` of `a` call the manager only for `a`'s label or unit and leave `b`'s
  plist or unit file bytes and `b`'s registry unchanged.

## Verification (orchestrator, after the task merges)

Nothing touches the live gateway on 127.0.0.1:18790: its listener PID is recorded
before and after. All runs use a temporary `HOME`, synthetic registries and passes,
and free test ports.

- **P1.** Two foreground instances (`--instance verify-a`, `--instance verify-b`) on two
  free ports run at the same time. Record for each: CLI `status` output and exit, the
  `config` URL, a cross-Host request (403) and a same-Host request, and a tool call's
  child PID.
- **P2 (macOS launchd, real).** Install both disposable instances (random
  `verify-<hex>` names, checked absent first) from the temp `HOME` with a synthetic
  env file. Stop, start, restart and finally uninstall instance A, recording after
  each step instance B's gateway PID, plist SHA-256, registry SHA-256 and a tool-call
  result; all unchanged. Then: an invalid port and an occupied port are refused for
  install and start, with both plists, both launchd targets and B's PID unchanged.
  Finally uninstall B; both labels are absent.
- **P2 (Linux systemd).** Covered by the mocked unit tests; a disposable container run
  is added only if Docker with systemd is available on the host, otherwise recorded as
  not exercised.
- **P3.** `uv run --locked python -m unittest discover -s tests -v` in a fresh clone
  of the run branch passes with a nonzero count; `uv run --locked demo.py` still
  passes.

Evidence: `plans/DEV-1062-e06108ca91ef/verification.md` (temporary paths written as
`$TMP_HOME`, no host paths or credentials) and
`plans/DEV-1062-e06108ca91ef/evidence/DEV-1062.json` (kind `other`).

## Acceptance

- **P1.** With two temporary instances running simultaneously, each CLI status,
  generated URL, Host check and client call uses the selected instance.
- **P2.** Stopping, restarting and uninstalling one leaves the other PID, files and
  route intact. Invalid or occupied ports are refused without changing a service.
- **P3.** The locked unit suite passes. All fixtures are local and synthetic.
- Default behaviour, paths, names and generated service files are unchanged.

## Carried findings
