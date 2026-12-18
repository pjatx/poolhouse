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
   which passes them to `supervise()`. One startup budget, measured from before the
   spawn, covers entering `stdio_client`, entering the session, `initialize` (inside
   `create_proxy_server`) and manager readiness. It is a single cancel scope or
   `asyncio.timeout` owned by the supervisor task itself (never `wait_for` on a
   separate task, which would break AnyIO cancel-scope ownership), and it is disarmed
   at publication (`route.state = "up"`) so it never cancels a running child.
   Missing it counts as a failed start: the route goes `down` -> `retrying` with the
   existing backoff, and the SDK's normal context exit cleans the child up before a
   replacement starts. Requests sent during startup are bounded by the startup
   budget, not the call deadline.
4. **Call deadline (phase-aware, full request).** The session's SDK
   `read_timeout_seconds` is disabled; Poolhouse owns every deadline locally in
   `WatchedSession.send_request`, around the whole child request including the write
   handoff (the SDK only starts its own timer after the write, so a child that stops
   reading stdin could otherwise block a request forever). Budgets by phase: startup
   requests use the remaining startup budget; the liveness `ping` uses the 10 s ping
   budget; every other request uses `call_timeout`. On local expiry it raises a
   Poolhouse-specific `McpError` subclass (request-timeout code, message naming the
   deadline), so a local deadline is never confused with an error the child sent.
   Poolhouse never resends the request. Caller-visible contract (mcp_proxy 0.13):
   `tools/call` returns a normal result with `isError: true` carrying the timeout
   text; list/read requests return a JSON-RPC error. Both are "an error to that
   caller". `call_timeout` bounds each request Poolhouse sends to the child; a first
   tool call on a cold schema cache can be followed by one `tools/list` request, so
   the worst case for that call is two budgets. OPERATIONS.md states this.
5. **Retired response streams (late replies).** A reply that arrives as its request
   is retired by the deadline must not close the session: response routing for that
   one request tolerates `anyio.ClosedResourceError`/`BrokenResourceError` from the
   retired stream and drops the late reply, while real transport errors and other
   in-flight replies are unaffected.
6. **Slow vs unresponsive.** A local call-deadline expiry sets a "suspect" signal
   owned by that child generation (the session), and the caller gets its error at
   once without waiting for any probe. The supervisor's `monitor` wakes on that signal
   even while `child.active > 0`, coalesces concurrent signals, and sends one probe
   `ping` under the ping budget. Any correlated reply from the child (a result, -32601
   or any other JSON-RPC error) means slow but responsive: the child stays `up` and
   its other in-flight calls continue. A local ping deadline expiry or transport
   failure means unresponsive: the route is cleared (503) and the child is torn down
   and restarted with the existing backoff, even while new calls keep arriving. Only
   that route is affected; siblings keep serving. A signal from an old generation
   can never affect a replacement child. The idle ping cadence and its
   skip-while-busy rule in `monitor` stay as they are: idle health-probing policy
   belongs to DEV-1062 and is not changed here.
7. **Docs.** `OPERATIONS.md` documents the two fields with defaults and range, a
   registry snippet, and failure-table rows: slow startup, a call past its deadline
   (error to that caller, no replay, child kept if it answers a ping), and an
   unresponsive child (restarted even under traffic).

## Task T1 (heavy): deadlines, probe-on-timeout, tests and docs

Files: `poolhouse.py`, `tests/test_management.py`, `OPERATIONS.md`.
Keep the diff small: PR #5 (DEV-1062) also edits `supervise`, `make_app` and
`gateway` signatures, so do not reformat or reorder unrelated code.

Tests (by behaviour, isolated fixtures in temp dirs, accelerated clock, no network,
never touching a live gateway or `~/.config`; timing margins include real subprocess
start and the SDK's unscaled 2 s stdin-close teardown wait):

- Validation: defaults apply when fields are absent; explicit 60/120 and the
  endpoints 1 and 3600 accepted; zero, negative, float, string, bool, null and
  above-range values are rejected in both fields, and an `edit` with an invalid value
  leaves the saved registry bytes unchanged.
- Startup: the same slow-initialising fixture comes up with `startup_timeout: 60`
  and ends `retrying` with the default 30; mixed settings (long startup, short call)
  show the budgets are independent.
- Calls: the same long-running tool (~100 scaled seconds) returns its result with
  `call_timeout: 120` and returns a timeout error with the default 60.
- P2 slow responsive: the fixture's long tool yields (async sleep) and the test
  shows a ping was answered while the call was in progress. The caller gets an
  error at the deadline; the fixture records the tool ran exactly once (no replay);
  the late result arrives and is dropped without closing the session; the child
  keeps its PID, stays `up` with `restarts` 0, and later calls succeed.
- P2 silent: a fixture that blocks its own event loop, while the test keeps sending
  calls, is restarted (`restarts` 1, back `up`, new PID) and serves afterwards.
- PL-1: a fixture that completes initialisation and then stops reading stdin, with
  enough queued data to block the writer, still gets bounded errors and recovery.
- PL-2: a reply arriving after its request was retired, and one already being routed
  at the expiry boundary, leave the session open and an unrelated in-flight request
  succeeds.
- P2 sibling: while one child times out or restarts, a sibling route keeps answering.
- Tool timeouts and list/read timeouts each checked at the HTTP/MCP level.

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

Bound plan-review corrections (must-pass), from plan review 0001:

Critical PL-1: Phase-aware full-request deadline
Critical PL-2: Tolerate retired response streams locally

PL-1 means design item 4 plus its fixture test; PL-2 means design item 5 plus its tests.

Advisory (plan review 0001, not acceptance criteria), already folded into the design
and tests above: PL-3 error contract per request kind and a supervisor-owned,
coalesced, generation-scoped probe; PL-4 same-task startup scope disarmed at
publication, cleanup budgeted separately; PL-5 per-request bound documented with
the cold-cache `tools/list` case; PL-6 boundary values, same-behaviour default vs
explicit runs, and an observable ping during a long call.
