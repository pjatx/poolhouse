---
ticket: DEV-1061
branch: philip/dev-1061-support-slow-mcp-startup-and-long-calls
base: 3eb149e8e63fb9565c5a2e12f275fd0c069cce26
mode: Full
verification: none
---

# DEV-1061: Support slow MCP startup and long calls without restarting healthy servers

## Outcome

Give each server bounded startup and call deadlines and distinguish a slow call from
an unresponsive child.

Mode: **Full**. One task, but it adds two registry fields (a saved-schema change) and
changes supervision concurrency. Not High-stakes: merge, release and the Mini cutover
are separate and attended.

## Current behaviour (base 3eb149e)

- `supervise` hard-codes a 30 s deadline on `create_proxy_server` (which sends
  `initialize`) and a 60 s session `read_timeout_seconds` on every request to the child.
  The stdio launch itself has no deadline.
- `monitor` pings the child only when idle (`child.active == 0`). A child that stops
  answering while traffic keeps arriving is never probed, so it never recovers; every
  call just hangs to the 60 s read timeout.

## Design

1. **Registry fields.** Each server entry may carry `startup_timeout` and
   `call_timeout`, whole seconds. Defaults keep today's numbers: startup 30, call 60.
   Valid values are integers (not `bool`) from 1 to 3600. `validate()` rejects
   anything else with a message naming the server and field. `validate()` already
   runs in `management.save_changes` before writing and in `edit` on the imported
   file, so invalid values never reach the saved registry. Add both names to the
   allowed field set.
2. **Clock.** Every deadline and supervision delay in `poolhouse.py` (startup, call,
   ping deadline, ping interval, retry backoff) is computed through one module
   value `TIME_SCALE = 1.0` (seconds multiplier). Production never changes it. Tests
   patch it (e.g. 0.01) as an accelerated clock, so "60-second startup" and
   "120-second call" run in well under two real seconds.
3. **Startup deadline.** `prepare()` carries each server's deadlines to `gateway()`,
   which passes them to `supervise()`. The whole startup (spawning the child,
   `initialize` and capability listing inside `create_proxy_server`) runs under one
   `startup_timeout` deadline. Missing it counts as a failed start: the route goes
   `down` -> `retrying` with the existing backoff. Requests sent during startup are
   bounded only by the startup deadline, not the call deadline.
4. **Call deadline.** After startup, each request Poolhouse forwards to the child
   (tool calls, list calls, reads) is bounded by `call_timeout`. A request that misses
   it returns an MCP error to that caller (the SDK's request-timeout `McpError`, which
   the proxy turns into a JSON-RPC error response). Poolhouse never resends it. The
   child is not restarted because of the timeout itself.
5. **Slow vs unresponsive.** A call timeout triggers one liveness probe of that child
   (a `ping` with the existing 10 s ping deadline, scaled), deduplicated so concurrent
   timeouts share one probe. If the child answers (or answers "method not found",
   -32601, as today), it is slow but responsive and stays `up`, its other in-flight
   calls continue. If the probe gets no answer, the child is unresponsive: the
   supervisor tears it down (route goes `down`, returns 503) and restarts it with the
   existing backoff, even while new calls keep arriving. Only that route is affected;
   siblings keep serving.
   The idle ping cadence and its skip-while-busy rule in `monitor` stay as they are:
   health probing policy belongs to DEV-1062 and is not changed here.
6. **Docs.** `OPERATIONS.md` documents the two fields with defaults and range, a
   registry snippet, and failure-table rows: slow startup, a call past its deadline
   (error to that caller, no replay, child kept if it answers a ping), and an
   unresponsive child (restarted even under traffic).

## Task T1 (heavy): deadlines, probe-on-timeout, tests and docs

Files: `poolhouse.py`, `tests/test_management.py`, `OPERATIONS.md`.
Keep the diff small: PR #5 (DEV-1062) also edits `supervise`, `make_app` and
`gateway` signatures, so do not reformat or reorder unrelated code.

Tests (by behaviour, isolated fixtures in temp dirs, accelerated clock, no network,
never touching a live gateway or `~/.config`):

- Validation: defaults apply when fields are absent; explicit 60/120 accepted;
  zero, negative, float, string, bool and above-range values are rejected, and an
  `edit` with an invalid value leaves the saved registry bytes unchanged.
- Startup: a fixture child that delays its `initialize` past the default deadline
  but within 60 (scaled) comes up with `startup_timeout: 60` and ends `retrying`
  with the default.
- Calls: with `call_timeout: 120`, a tool that runs for ~100 scaled seconds returns
  its result; the default 60 would have timed it out.
- P2 slow responsive: a call past its deadline returns an error to the caller; the
  fixture records the tool ran exactly once (no replay); the child keeps its PID,
  stays `up` with `restarts` 0, and a later call succeeds.
- P2 silent: a fixture that stops answering everything (event loop blocked) while
  the test keeps sending calls is restarted (`restarts` 1, back `up`, new PID) and
  serves afterwards.
- P2 sibling: while one child times out or restarts, a sibling route keeps answering.

## Acceptance

- **P1.** Test default and explicit deadlines, including 60-second startup and
  120-second calls with an accelerated clock. Reject invalid values before saving.
- **P2.** A slow responsive child stays up. A silent child recovers even under
  continuing traffic. A timed-out operation returns an error without replay and a
  sibling keeps serving.
- Gates: `uv run --locked python -m unittest discover -s tests -v` and
  `uv run --locked demo.py` pass.

## Out of scope

Instance selection and the idle health-probe policy (DEV-1062, PR #5). The combined
diff with PR #5 is checked by a trial merge before the PR is marked ready, and the
result is reported in the PR body; resolving it is the release step's job.

## Carried findings

(none yet)
