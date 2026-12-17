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
- `tool`: the tool name for `tools/call`, only if it matches
  `[A-Za-z0-9_.-]{1,128}`, otherwise the literal `"invalid"`; `null` when no tool name
  was seen (denials, 503).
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
  set `call.tool`; on return, `outcome = "failure" if result.isError else "success"`;
  on `McpError` with `error.error.code == httpx.codes.REQUEST_TIMEOUT` (the SDK's
  read-timeout error) `timeout`; on any other exception `failure`; always re-raise.
  It never reads arguments or results beyond `isError`.
- After `handle_request` returns or raises, `make_app` writes a record if
  `call.tool` is set (outcome defaults to `failure` if none was recorded). If the
  context does not propagate, the tests below fail; there is no fallback path.

### Bounded, private file (`AuditLog` in `poolhouse.py`)

- `AuditLog(path, max_bytes=1_048_576, backups=2)`: at most
  `max_bytes * (backups + 1)` plus one line on disk (`path`, `path.1`, `path.2`).
- Each `record(**fields)` call opens with
  `os.open(path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW, 0o600)`, `fchmod`s to
  `0o600` (fixes a pre-existing wider file), and writes one line. Before writing, if
  `size + len(line) > max_bytes` and the file is non-empty, rotate:
  `path.(n-1) -> path.n` down to `path -> path.1` with `os.replace`, oldest dropped.
  The parent directory is created with mode `0o700` on first use if missing.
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
  error text, and asserts none of them appear in any audit file (including rotated
  ones). Timeout uses a short patched read timeout, not a 60 s wait.
- **P2.** Tests exercise: rotation (small `max_bytes`, bounded file count, newest
  records kept); private permissions (`0o600` file, `0o700` created directory, a
  pre-existing `0o644` file narrowed); disabled logging (no flag: no file is created
  and calls work); write failures (unwritable or symlinked path: calls on the same and
  unaffected routes still respond with the normal status, one warning, counter
  increments). `OPERATIONS.md` documents the behavior. `serve --audit-log` and
  `install --audit-log` plumbing is covered (argument reaches `serve`; the service
  command contains the absolute path).
- Whole suite `uv run --locked python -m unittest discover -s tests -v` and
  `uv run --locked demo.py` pass.

## Carried findings

(none yet)
