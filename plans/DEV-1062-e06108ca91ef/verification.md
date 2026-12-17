# DEV-1062 verification

Head verified: `4b21152` (task T1 after two review fix rounds). Every check used synthetic
registries, random throwaway passes, disposable instance names (`verify-<random>-a/b/c`,
checked absent first), OS-assigned free ports and a temporary home written as `$TMP_HOME`.
No host paths, account names, credentials or logs from the operator's machine are recorded.

**Live gateway.** A gateway was already listening on 127.0.0.1:18790. Its listener PID was
read before and after the macOS run and was the same. Nothing stopped, restarted or
reconfigured it. No checkout copy was patched: the new `--instance` and `--port` options
did the isolation.

The registry for each instance held one route, `custom`, running the bundled check-in
server (`examples/float.py`), allowed for one client `editor`. Each instance had its own
random pass. Tool calls used a real MCP Streamable HTTP client over loopback.

## P1. Two instances running at the same time (macOS host, foreground)

Two `./poolhouse --instance <name> --port <port> serve` processes ran side by side from
`$TMP_HOME`.

| Step | Observation | Result |
| --- | --- | --- |
| setup | disposable instances A,B,C with random suffix; ports A=49300 B=49301 C=49302; labels checked absent; live 18790 listener pid(s) ['1174'] | PASS |
| add to A registry | exit 0; registry at $TMP_HOME/.config/poolhouse/instances/<name>/servers.json exists=True | PASS |
| add to B registry | exit 0; registry at $TMP_HOME/.config/poolhouse/instances/<name>/servers.json exists=True | PASS |
| default registry untouched | $TMP_HOME/.config/poolhouse/servers.json exists=False | PASS |
| P1 both foreground gateways up | A pid 6183, B pid 6189 | PASS |
| P1 A status | exit 0; 'Poolhouse running on 127.0.0.1:49300' ... names port 49300: True | PASS |
| P1 A status pointed at B's port | exit 1; 'A different Poolhouse instance is listening on 127.0.0.1:49301.' | PASS |
| P1 A config URL | exit 0; http://127.0.0.1:49300/servers/custom/mcp | PASS |
| P1 A list URL | custom  editor  http://127.0.0.1:49300/servers/custom/mcp | PASS |
| P1 A Host check | own Host -> 200; B's Host -> 403 | PASS |
| P1 A client call via its config URL | check_in answered by child pid 8100; B's pass on A's route -> rejected | PASS |
| P1 B status | exit 0; 'Poolhouse running on 127.0.0.1:49301' ... names port 49301: True | PASS |
| P1 B status pointed at A's port | exit 1; 'A different Poolhouse instance is listening on 127.0.0.1:49300.' | PASS |
| P1 B config URL | exit 0; http://127.0.0.1:49301/servers/custom/mcp | PASS |
| P1 B list URL | custom  editor  http://127.0.0.1:49301/servers/custom/mcp | PASS |
| P1 B Host check | own Host -> 200; A's Host -> 403 | PASS |
| P1 B client call via its config URL | check_in answered by child pid 8097; A's pass on B's route -> rejected | PASS |
| P1 children distinct per instance | A child 8100, B child 8097 | PASS |
| P1 stop foreground A, B unaffected | A status exit 1 ('No Poolhouse response on 127.0.0.1:49300.'); B status exit 0; B child pid 8097 (was 8097); B gateway still running=True | PASS |

The same P1 sequence also passed inside the Linux container below (15 of 15 checks).

## P2. Service lifecycle isolation

### macOS launchd (host GUI session, disposable labels)

Instances A and B were installed with `--wrapper` scripts that set `HOME=$TMP_HOME` and
each instance's pass, so the LaunchAgents did not depend on the invoking shell. The plists
lived under `$TMP_HOME/Library/LaunchAgents` and were bootstrapped as
`wtf.poolhouse.gateway.verify-<random>-a/b`. "B intact" compares B's launchd PID, plist
SHA-256, registry SHA-256 and the child PID answering a tool call on B's route against the
baseline taken after both installs. Port-holder refusals ran while A was stopped and B was
serving, before A was uninstalled.

| Step | Observation | Result |
| --- | --- | --- |
| P2 install A | exit 0; launchd pid 35463; plist mode 0o600; ready=True; last line 'Login service loaded. Check ./poolhouse --instance verify-1aab04-a --port 49300 status for server readiness.' | PASS |
| P2 install B | exit 0; launchd pid 36944; plist mode 0o600; ready=True; last line 'Login service loaded. Check ./poolhouse --instance verify-1aab04-b --port 49301 status for server readiness.' | PASS |
| P2 B baseline | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| P2 stop A | exit 0; A not loaded; A plist kept=True; port A free=True | PASS |
| after stop A: B intact | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| P2 start A while 127.0.0.1:49300 held by another program | exit 1; 'Poolhouse: 127.0.0.1:49300 is already in use. No running service was changed.'; A not loaded; A plist unchanged=True | PASS |
| after refused start (127.0.0.1): B intact | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| P2 start A while 0.0.0.0:49300 held by another program | exit 1; 'Poolhouse: 127.0.0.1:49300 is already in use. No running service was changed.'; A not loaded; A plist unchanged=True | PASS |
| after refused start (0.0.0.0): B intact | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| P2 start A with a conflicting --port | exit 1; 'Poolhouse: This service is installed on port 49300. Omit --port or use --port 49300.'; A not loaded | PASS |
| P2 start A with invalid --port 80 | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 start A with invalid --port 70000 | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 start A with invalid --port abc | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 start A with invalid --port 0 | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 install C with invalid port | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; C plist exists=False; C not loaded | PASS |
| P2 install C on an occupied port | exit 1; 'Poolhouse: 127.0.0.1:49302 is already in use. No running service was changed.'; C plist exists=False; C not loaded | PASS |
| after refusals: B intact | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| P2 start A | exit 0; 'Login service loaded. Check ./poolhouse --instance verify-1aab04-a --port 49300 status for server readiness.'; A pid 58229; A tool call child 59163 | PASS |
| after start A: B intact | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| P2 restart A | exit 0; A pid 58229 -> 74804; A tool call child 75642 | PASS |
| after restart A: B intact | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| P2 uninstall A | exit 0; 'Removed login service. Kept registry and environment files.'; A not loaded; A plist exists=False; A registry kept=True; port A free=True | PASS |
| after uninstall A: B intact | {"gateway_pid": 36944, "plist": "0bf90ad3f3a345d3", "registry": "f2f07dce854e2580", "child": 37459} | PASS |
| cleanup uninstall B | exit 0; not loaded; plist exists=False | PASS |
| live gateway untouched | 18790 listener pid(s) before ['1174'], after ['1174'] | PASS |
| no disposable labels left | labels with suffix present: False | PASS |

### Linux systemd (disposable container)

A disposable Ubuntu 24.04 container with systemd as PID 1, its own network namespace and
no published ports. A synthetic user `tester` had lingering enabled, and an unrelated
`sentinel.service` user unit was enabled and running first. The checkout came from
`git archive` of the run branch and its dependencies from `uv sync --locked`. Commands ran
as `tester` against the real user manager; units were written to
`~/.config/systemd/user/poolhouse-verify-<random>-a/b.service`. The container and image
were removed afterwards.

| Step | Observation | Result |
| --- | --- | --- |
| P2 install A | exit 0; MainPID 339; unit file mode 0o600; ready=True; last line 'User service started. Check ./poolhouse --instance verify-cae7ce-a --port 35517 status for server readiness.' | PASS |
| P2 install B | exit 0; MainPID 376; unit file mode 0o600; ready=True; last line 'User service started. Check ./poolhouse --instance verify-cae7ce-b --port 49719 status for server readiness.' | PASS |
| P2 B baseline | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| P2 stop A | exit 0; A not loaded; A unit file kept=True; port A free=True | PASS |
| after stop A: B intact | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| P2 start A while 127.0.0.1:35517 held by another program | exit 1; 'Poolhouse: 127.0.0.1:35517 is already in use. No running service was changed.'; A not loaded; A unit file unchanged=True | PASS |
| after refused start (127.0.0.1): B intact | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| P2 start A while 0.0.0.0:35517 held by another program | exit 1; 'Poolhouse: 127.0.0.1:35517 is already in use. No running service was changed.'; A not loaded; A unit file unchanged=True | PASS |
| after refused start (0.0.0.0): B intact | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| P2 start A with a conflicting --port | exit 1; 'Poolhouse: This service is installed on port 35517. Omit --port or use --port 35517.'; A not loaded | PASS |
| P2 start A with invalid --port 80 | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 start A with invalid --port 70000 | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 start A with invalid --port abc | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 start A with invalid --port 0 | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; A not loaded | PASS |
| P2 install C with invalid port | exit 1; 'Poolhouse: Use a port number from 1024 to 65535'; C unit file exists=False; C not loaded | PASS |
| P2 install C on an occupied port | exit 1; 'Poolhouse: 127.0.0.1:39339 is already in use. No running service was changed.'; C unit file exists=False; C not loaded | PASS |
| after refusals: B intact | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| P2 start A | exit 0; 'User service started. Check ./poolhouse --instance verify-cae7ce-a --port 35517 status for server readiness.'; A pid 505; A tool call child 514 | PASS |
| after start A: B intact | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| P2 restart A | exit 0; A pid 505 -> 536; A tool call child 538 | PASS |
| after restart A: B intact | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| P2 uninstall A | exit 0; 'Removed user service. Kept registry and environment files.'; A not loaded; A unit file exists=False; A registry kept=True; port A free=True | PASS |
| after uninstall A: B intact | {"gateway_pid": 376, "unit file": "40cd111e47d78ded", "registry": "b0a9cdd41cf578fb", "child": 385} | PASS |
| cleanup uninstall B | exit 0; not loaded; unit file exists=False | PASS |
| no disposable units left | LoadState ['not-found', 'not-found', 'not-found'] | PASS |

## P3. Locked unit suite and demo

Fresh clone of the run branch at `4b21152`:

| Check | Result |
| --- | --- |
| `uv run --locked python -m unittest discover -s tests -v` | exit 0, **Ran 37 tests, OK** (24 existing unchanged, 13 new in `tests/test_management.py`) |
| `uv run --locked demo.py` | exit 0, builder and reviewer got the same MCP server PID |

All unit-test fixtures are local and synthetic: temporary `HOME`/`XDG_CONFIG_HOME`, mocked
`launchctl`/`systemctl`, OS-assigned ports and random passes. The side-by-side unit test
starts two real gateways on free loopback ports and cleans them up.

## Default compatibility

The default instance with the default port generates the same plist and unit bytes as
base `3eb149e` (unit test `test_default_selection_is_unchanged`; the task reviewer also
compared both launchers byte for byte). The default registry path, label, unit name and
port are unchanged, a default `/healthz` keeps its response shape, and an installed default
service without `--port` in its command is read as port 18790.

## Not exercised

- A real macOS logout/login or reboot with a second instance installed.
- A Linux host (non-container) reboot.
