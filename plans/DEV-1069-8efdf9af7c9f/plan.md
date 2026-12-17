---
ticket: DEV-1069
branch: philip/dev-1069-record-call-outcomes-without-retaining
base: 3eb149e8e63fb9565c5a2e12f275fd0c069cce26
mode: Full
verification: none
---

# DEV-1069: Record call outcomes without retaining requests or results

## Outcome

Provide optional bounded local audit records for client, route, tool, elapsed time
and outcome.

Mode: **Full**. One task, four files, but it has real design choices (where to observe
tool names and outcomes, how logging is enabled, how failures stay contained) and it
touches pass handling, so it gets a plan review and an integration-level review. Not
High-stakes: logging is off by default and nothing runs on a live gateway.

Phil's intake note: synthetic records only in tests, logging **off by default**.
Merge, release and Mini cutover stay separate. Deadline and alias changes (other
tickets) are rechecked before release, not here.

## Design

### Enabling

- `./poolhouse serve [file] --audit-log PATH` turns logging on for that process.
  Without the flag nothing is written and no file is created (default off).
- `./poolhouse install ... --audit-log PATH` records the same flag in the launchd /
  systemd start command (`service_command` appends `--audit-log <absolute path>`
  after the registry). Reinstall to change it, like the other install options.
- The path is resolved to an absolute path (`expanduser().resolve()` of the parent).
  No new environment variable: `POOLHOUSE_*` names are reserved for client passes.
- `management.main(validate, serve, authority)` passes the option through:
  `serve(entries, audit_log=path_or_None)`. `poolhouse.serve` and `gateway` take an
  optional `audit` argument (an `AuditLog` or `None`); `gateway(servers, environ)`
  keeps working unchanged for tests and `demo.py`.

### Record format

One JSON object per line, UTF-8, fields exactly:

```json
{"time": "2026-12-17T22:00:00Z", "client": "builder", "route": "poolside", "tool": "check_in", "elapsed_ms": 12, "outcome": "success"}
```

- `time`: UTC, whole seconds. `route`: the server name from `/servers/<name>/mcp`.
- `client`: the client name whose pass matched. On a denial, the name of the client
  whose pass was presented if it belongs to any configured client, else `null`.
- `tool`: the tool name for `tools/call`, only if the name is in that route's trusted
  catalog (names the child itself returned from `tools/list`, collected by
  `WatchedSession.list_tools`) and contains no configured client pass; otherwise the
  fixed label `"unknown"`. `null` when no tool call was seen (denials, 503). A
  client-supplied name is never written unless the child advertised it (PL-1).
- `elapsed_ms`: integer milliseconds from request arrival to handler return.
- `outcome`: one of `success`, `denied`, `timeout`, `failure`.

Nothing else is ever written: no arguments, results, headers, pass values, request
or response bodies, child output, or exception text.

### What gets a record

- A POST to a known route whose pass is missing or not allowed (401): `denied`.
- An authorized POST to a route with no live child (503): `failure`, tool `null`.
- An authorized POST that performs a `tools/call`: `success`, `timeout` or `failure`.
- Other authorized MCP traffic (initialize, tools/list, notifications), `/healthz`,
  unknown paths, 403/404/405: no record.

### How tool and outcome are observed (no body parsing)

- A module-level `contextvars.ContextVar` holds a small mutable `Call` object
  (`tool`, `outcome`). `make_app` sets it for each authorized request before
  `child.manager.handle_request(...)`. The stateless session manager and the MCP
  server spawn their tasks from that request's context, so the object is visible
  inside the proxy's tool handler.
- `WatchedSession` (already our `ClientSession` subclass, and the object
  `mcp_proxy` calls as `remote_app`) overrides `call_tool(name, *args, **kwargs)`:
  set `call.tool` to the trusted label above; on return,
  `outcome = "failure" if result.isError else "success"`; on `McpError` with
  `error.error.code == httpx.codes.REQUEST_TIMEOUT` **and** a chained `TimeoutError`
  (`__context__`/`__cause__`, the SDK's local read timeout; a child-sent 408 has none)
  `timeout`; on any other exception `failure`; always re-raise. It never reads
  arguments or results beyond `isError`.
- `WatchedSession.list_tools(...)` calls the parent and adds each returned tool name
  to the session's catalog set (all pages that pass through). The catalog lives on
  the session, so a restarted child starts with an empty one.
- After `handle_request` returns or raises, `make_app` writes a record if
  `call.tool` is set (outcome defaults to `failure` if none was recorded). If the
  context does not propagate, the tests below fail; there is no fallback path.

### Bounded, private file (`AuditLog` in `poolhouse.py`)

- `AuditLog(path, max_bytes=1_048_576, backups=2)`: at most
  `max_bytes * (backups + 1)` bytes on disk (`path`, `path.1`, `path.2`).
- Each `record(**fields)` call encodes the line first; a line longer than
  `max_bytes` is dropped (counted as a failure), never written.
- Open with `os.open(path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_NONBLOCK,
  0o600)`, then `fstat` the descriptor: anything but a regular file (FIFO, device,
  directory) is closed and treated as a write failure before any chmod or write, so a
  FIFO path can never stall the event loop (PL-3). Then `fchmod` to `0o600` (fixes a
  pre-existing wider file).
- If `fstat.st_size + len(line) > max_bytes` and the file is non-empty: **close the
  descriptor**, rotate `path.(n-1) -> path.n` down to `path -> path.1` with
  `os.replace` (oldest dropped), then **reopen a fresh active file** with the same
  open + regular-file check and write there, so new lines never land in a backup.
  During rotation every retained backup that is not a regular file or is larger than
  `max_bytes` is removed and the rest are `chmod`ed to `0o600`, so all generations
  stay private and within `max_bytes` each (PL-2).
- The parent directory is created with mode `0o700` on first use if missing.
- Writes are synchronous and tiny on the event-loop thread; no background task.
- Any `OSError` (unwritable directory, disk full, symlink refused, rotation error)
  is caught. The request is unaffected and its response is unchanged. On the first
  failure only, print one line to stderr without the exception text:
  `Poolhouse: audit log write failed; calls continue unrecorded.`
  A counter of failed writes is kept on the object (for tests); no `/healthz` change.

### Docs

`OPERATIONS.md` gets a short "Audit log (optional)" section: off by default, how to
enable for serve and install, the exact fields and outcomes, what is never recorded,
the size bound and rotation, file and directory permissions, and that a write failure
never affects calls (one stderr warning). One row in the failure table for write
failures.

## Task T1: audit records (single task)

Files: `poolhouse.py`, `management.py`, `tests/test_poolhouse.py`, `OPERATIONS.md`,
plus a synthetic test MCP server fixture if needed (e.g.
`tests/fixtures/audit_server.py`, FastMCP, tools `ok`, `fail`, `slow`).
`tests/test_management.py` may need a small update if `service_command` output or
`main`'s serve call changes.

## Acceptance

- **P1.** With synthetic data through a real gateway (the synthetic fixture server and
  synthetic passes), records for success, denial, timeout and failure are written with
  the documented fields and values. The test sends recognizable sentinel strings as
  tool arguments, in a result, in an extra header, in the pass, and in exception /
  error text, **and as tool names (a synthetic pass and a regex-valid sentinel sent as
  the tool name, which must be recorded as `"unknown"`)**, and asserts none of them
  appear in any audit file (including rotated ones). Timeout uses a short patched read
  timeout, not a 60 s wait; a child that returns a JSON-RPC 408 error immediately is
  recorded as `failure`, not `timeout`.
- **P2.** Tests exercise: rotation (small `max_bytes`, bounded file count, newest
  records kept, new lines in the active file after rotation, aggregate bytes within
  the bound, an oversized line dropped); private permissions (`0o600` file and
  backups, `0o700` created directory, a pre-existing `0o644` file or backup narrowed);
  disabled logging (no flag: no file is created and calls work); write failures
  (unwritable, symlinked and FIFO paths: calls on the same and unaffected routes still
  respond promptly with the normal status, one warning, counter increments). `OPERATIONS.md` documents the behavior. `serve --audit-log` and
  `install --audit-log` plumbing is covered (argument reaches `serve`; the service
  command contains the absolute path).
- Whole suite `uv run --locked python -m unittest discover -s tests -v` and
  `uv run --locked demo.py` pass.

## Carried findings

Plan review 0001 (FAIL, 3 Critical, approach retained). Critical corrections, applied
above and must-pass:

Critical PL-1: Use trusted per-route tool names, substitute a fixed label for unknown names, and redact configured passes even in catalog names.
Critical PL-2: Reopen the active path after rotation, reject lines larger than the byte limit, and enforce size and private permissions across retained generations.
Critical PL-3: Reject nonregular audit paths using a nonblocking open and descriptor validation before chmod or write.

Advisory (not acceptance criteria): PL-4 (Major) an upstream JSON-RPC 408 must not be
recorded as a local timeout; folded into the design above (chained `TimeoutError`).
