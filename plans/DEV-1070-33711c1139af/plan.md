---
ticket: DEV-1070
branch: philip/dev-1070-expose-readiness-that-distinguishes-degraded
base: 3eb149e8e63fb9565c5a2e12f275fd0c069cce26
mode: Lightweight
verification: none
---

# DEV-1070: Expose readiness that distinguishes degraded servers from a dead gateway

## Outcome

Give monitoring a reliable all-servers-ready signal while keeping individual server
states visible to operators.

Mode: **Lightweight**. One task, four files, an additive loopback endpoint and a CLI
exit code. No schema, no new subsystem, no production or monitoring change (Phil's
intake comment: keep the DEV-1062 health contract compatible, isolated fixtures only).

## Design

1. **`GET /healthz` is unchanged.** Same guards (403 on a foreign Host or any Origin,
   404 on a query string), same 200 body `{"service","registry","servers"}`, same
   `Cache-Control: no-store`. It stays the liveness signal: any answer means the
   gateway process is alive.
2. **New `GET /readyz`** behind the same Host/Origin/query guards, built from the
   same per-route snapshot as `/healthz` (share one helper so the two cannot drift):

   ```json
   {"service": "poolhouse", "registry": "<sha256>", "ready": true,
    "unavailable": [], "servers": {"docs": {"state": "up", "restarts": 0}}}
   ```

   - `ready` is true only when every configured route's state is `up`. A gateway with
     no configured servers is vacuously ready.
   - `unavailable` is the sorted list of server names whose state is not `up`.
   - HTTP **200** when `ready`, **503** otherwise. Body has the same shape either way,
     with `Cache-Control: no-store`.
   - Other methods on `/readyz` keep today's behaviour for unknown paths (404).
   - Only names, states, restart counts and the registry fingerprint are emitted: no
     passes, environment values, commands, arguments or tool-call content.
3. **`./poolhouse status` exit codes** split a dead gateway from a degraded one, with
   output lines unchanged (every server still printed with state and `restarts=N`):
   - `0`: gateway answered, every saved server is live and `up`, registry matches.
   - `1`: no Poolhouse response, a different service, or an unrecognized response.
   - `2`: Poolhouse answered but at least one server is not `up`, the saved and live
     server names differ, or the saved registry differs from the live one (pending
     registry change).
4. **Pending registry change** is a CLI-side fact: the gateway knows only the registry
   it started with. `/readyz` reports live readiness plus the live `registry`
   fingerprint; the CLI compares it with the saved file and exits 2 with the existing
   "Live settings differ" line.

## State contract (documented in OPERATIONS.md)

| State | Server `state` | `/healthz` | `/readyz` | `status` exit |
| --- | --- | --- | --- | --- |
| Startup (child launching) | `starting` | 200 | 503, name in `unavailable` | 2 |
| All up | `up` | 200 | 200, `ready: true` | 0 |
| Degraded (one child down, siblings up) | that child `retrying`/`down`, siblings `up` | 200 | 503, only that child in `unavailable` | 2 |
| Missing setting or invalid pass | `check environment` | 200 | 503 | 2 |
| Retrying after a failure | `retrying` (briefly `down`) | 200 | 503 | 2 |
| Recovered | `up`, `restarts` > 0 | 200 | 200 | 0 |
| Pending registry change | live states | 200 | live readiness; `registry` differs from saved file | 2 |
| Dead gateway | none | no connection | no connection | 1 |

## Task T1: readiness endpoint, CLI exit codes, tests and operator docs

Files: `poolhouse.py`, `management.py`, `tests/test_management.py`, `OPERATIONS.md`.

Implement the Design above. Tests use isolated fixtures only (the bundled
`examples/float.py` child, temp directories, generated passes, ASGI transport or a
fake `httpx.get` response); never the live gateway on 127.0.0.1:18790.

## Acceptance

- **P1.** Tests exercise startup, degraded, missing-setting, retrying, recovered and
  pending-registry-change states, asserting `/readyz` HTTP status and JSON (`ready`,
  `unavailable`, per-server `state`/`restarts`) and that `/healthz` keeps its existing
  200 body. OPERATIONS.md documents the HTTP status and JSON contract for each state
  and the CLI exit codes.
- **P2.** A test with one failing child among healthy siblings proves `/readyz` returns
  503 naming only that child, while `management.status` fed the same live `/healthz`
  body prints every healthy sibling as `up` with its restart count, prints the failing
  child's state and count, and exits 2. The `/readyz` body and CLI output contain no
  pass, environment value or tool-call content.
- Full suite (`uv run --python 3.13 --locked python -m unittest discover -s tests -v`)
  and `uv run --python 3.13 --locked demo.py` pass.

## Carried findings

Plan review 0001 (cycle 1): FAIL with 3 findings, 0 Critical, approach retained. Accepted
at zero Critical; the three findings below are advisory for the implementer and reviewers,
not acceptance criteria.

- **PL-1 (advisory).** `supervise()` cycles `starting` -> `up` -> `down` -> `retrying` ->
  `starting` (restart count increments before the next `starting`), so `starting` can carry
  restarts > 0. Every non-`up` state must keep the name in `unavailable` (503, CLI exit 2).
  Exercise startup deterministically: `gateway(..., wait_ready=False)` with a controlled
  launch barrier, or an isolated `Route` snapshot passed to `make_app`; the default
  `wait_ready=True` can skip the initial `starting` state.
- **PL-2 (advisory).** "All up" and "Recovered" mean 200 only when every route is `up`;
  CLI exit 0 also needs matching saved/live names and fingerprint. The existing recovery
  fixture has an absent executable and an unconfigured server, so use an isolated set with
  one recoverable failing child and healthy siblings for 200 -> 503 -> 200 and the CLI
  counts; exercise the missing setting separately (`check environment`, restarts 0).
- **PL-3 (advisory).** Before comparing fingerprints, validate the live `registry` value as
  a 64-char lowercase hex SHA-256; a missing, null or malformed fingerprint is an
  unrecognized response (exit 1), a valid differing one is a pending change (exit 2),
  including a same-name config change. Replace the artificial `"changed"` fingerprint in
  the existing test with a valid different revision. Keep `status` on `/healthz` so a
  degraded gateway's 503 is never read as an HTTP failure.
