# Unattended run escalation

Reason: severe finding open after two fix rounds; END

Private artifact root: /Users/homemini/.hermes/shipper/runs/DEV-1069/helper.5

## Open severe findings

### poolhouse-ghx

- dispatches/0002.json: critical 1, findings 1
- review artifact: reviews/t1-reverify-3.json
- source report: /Users/homemini/.hermes/shipper/runs/DEV-1069/attempts/0002/output/reviews/t1-reverify-3.md

# DEV-1069 T1 — S1 retry re-verification

Reviewed `b7d5ae2d7ab0758a966cb6d3c65e8d0bd4d3b5f2..345693e31e2c3f94c95a296cd28614079d32818e`, with `54394dd..345693e` as task context. HEAD resolved to the expected SHA and the source worktree remained clean. The retry diff modifies only `poolhouse.py` and `tests/test_poolhouse.py`. The wider context range also includes the earlier addition of `tests/fixtures/audit_server.py` and changes to `tests/test_management.py` and `tests/test_systemd.py`, which the plan contemplated. No source edits were made during re-verification.

## Closure table

| Item | Status | Evidence |
| --- | --- | --- |
| #1 A backup metadata error silently leaves an oversized generation after rotation | **Closed** | The exact previous size-only reviewer repro exited 1 at line 39, the assertion `audit.failures == 0 and not audit.untidy and not stderr.getvalue()`, as expected. Both new tests passed. Independent probes using valid previously rotated records confirmed that the moved 1,000-byte `.2` is removed and the moved mode-`0644`, 375-byte `.2` is retained at `0600` on the next ordinary append. In each case, the first append counted one failure, left cleanup pending, emitted exactly the generic warning, and wrote no record. The retry wrote a 125-byte record, cleared pending cleanup, kept the counter at one, and satisfied the 400-byte and `0600` checks. |

The fix at `poolhouse.py:199–216` implements the owner's instruction. Each backup gets one direct `os.lstat` during tidy. Only `FileNotFoundError` skips its entry. Other errors enter the existing per-backup failure handling, which checks later backups before raising and leaves `untidy` set. `record` closes its descriptor, increments the failure counter and emits its first-failure constant warning (`poolhouse.py:232–247`). An independent three-backup rotation probe injected one EIO on the moved `.2`, observed exactly one tidy lookup apiece for `.1`, `.2` and `.3`, and verified that the existing mode-`0644` `.3` was narrowed during that failed operation. The next append narrowed `.2` and recovered without another failure.

The regression tests are `tests/test_poolhouse.py:577–586` and `tests/test_poolhouse.py:588–597`. Their common helper at lines 542–575 checks the counter, pending flag, exact warning, absence of call data in the warning, ordinary-append recovery, all retained file sizes and modes, and the single newly recorded line.

## Regressions in the fix diff

No regression found in the tidy change. Ordinary rotation kept the newest records and wrote to the reopened active file. Missing backups were skipped, initial cleanup without rotation succeeded, and symlinked, oversized and unnarrowable backup cleanup passed. All ten `TestAuditFile` tests passed both in the required full module run and in a separate focused run.

## Additional counted finding in the ticket outcome

### An active-file metadata error during rotation silently exceeds the size bound and loses recent records

**Critical (severe). Confidence 100%.** Location `poolhouse.py:186–190` (`rotate`), `poolhouse.py:227–236` (`record`).

This was already present at the pre-fix commit and is outside the changed tidy hunk. It is the same metadata-error handling issue in the adjacent rotation step and directly affects the bounded-log outcome and PL-2. Rotation still uses `os.path.lexists(older)`, which collapses an EIO into a missing-source result. On the active filename a single EIO skips the active-to-`.1` rename. The subsequent open succeeds on the original file and the unchecked append pushes it over the limit. Tidy checks only backups, so it clears `untidy`. No failure is counted or warned about.

Using only synthetic valid records through ordinary appends, a 400-byte log held three 125-byte records. One EIO on the active path's rotation lookup caused the fourth append to leave a 500-byte active file, zero failures and cleared cleanup state. The next ordinary append removed that 500-byte generation as an oversized backup, leaving only the newest 125-byte record. Thus the fault silently exceeds the per-generation bound and loses four recent valid records that ordinary rotation would have retained. The executable repro below completed successfully at both `345693e` and `b7d5ae2`.

**Concrete fix.** Apply the same direct metadata/error handling to the source checks in `rotate`. Skip only a genuinely missing source (`FileNotFoundError`) and propagate any other filesystem error to `record` before reopening or writing. Keep `untidy` set on rotation failure, preserve the one constant warning and failure counter, and add a deterministic temporary-directory test of a single active-source EIO with a populated active file. The retry should rotate the original generation and append normally within the size limit.

**Executable repro.** Save the following as `repro.py` in writable scratch space. From the pinned worktree, run `PYTHONPATH="$PWD" .venv/bin/python -B /path/to/repro.py "$(mktemp -d "$TMPDIR/x.XXXXXX")"`. The assertions describe the observed bug.

```python
import errno
import io
import os
import sys
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from poolhouse import AuditLog

path = Path(sys.argv[1]) / "active.log"
fields = dict(client="builder", route="tools", tool="ok",
              elapsed_ms=0, outcome="success")
audit = AuditLog(path, max_bytes=400)
for _ in range(3):
    audit.record(**fields)
assert path.stat().st_size == 375

real_lstat, injected = os.lstat, []

def fail_once(name, *args, **kwargs):
    if Path(name) == path and not injected:
        injected.append(name)
        raise OSError(errno.EIO, "synthetic active metadata failure")
    return real_lstat(name, *args, **kwargs)

with (
    patch("poolhouse.os.lstat", side_effect=fail_once),
    redirect_stderr(io.StringIO()) as stderr,
):
    audit.record(**fields)

assert len(injected) == 1
assert path.stat().st_size == 500
assert audit.failures == 0 and not audit.untidy and not stderr.getvalue()
assert len(path.read_text().splitlines()) == 4

audit.record(**fields)
assert not Path(f"{path}.1").exists()
assert path.stat().st_size == 125
print("One rotation metadata error exceeded the bound without a warning; "
      "the next append discarded four valid recent records.")
```

## Acceptance and plan verification

- **P1 / PL-1 passed.** The real-gateway outcome integration test at `tests/test_poolhouse.py:189–277` passed, checking the exact eleven records and six fields, including success, denial, timeout, tool failure, immediate upstream 408 as failure, and unavailable route. It checked the active and rotated files for sentinel arguments, results, headers, passes, exception/error text, invented tool names and the catalog name containing a pass. A separate two-route gateway probe independently advertised `check_in` on one route only and verified the audit label `check_in` there and `unknown` on the other route. A tool containing the other route's configured pass also logged `unknown` and the pass was absent. `poolhouse.py:135–158`, `poolhouse.py:337–340` and `poolhouse.py:395–404` implement these checks.
- **P2 / PL-2 partially verified.** The ordinary rotation, new regression, size-and-mode, unsafe backup, oversized-line and descriptor-close tests passed (`tests/test_poolhouse.py:387–597`). The exact selected backup metadata repro is closed. PL-2 remains unverified in full because the pre-existing active-source EIO path above breaks the per-generation bound and causes valid recent records to be discarded on the next ordinary append.
- **P2 / PL-3 passed.** Initial opens and rotation reopens both use `AuditLog.open` (`poolhouse.py:173–184, 225–233`). Independent real FIFO probes with and without a reader checked the open flags, rejection, zero chmod/write calls, unchanged FIFO mode, and descriptor closure following fstat in the reader-present case. The full gateway test `tests/test_poolhouse.py:302–339` passed the unwritable directory, symlink and both FIFO cases with successful calls on two routes, a 401 denial, three counted failures per audit object and exactly one generic warning. The disabled-by-default and warning-write-failure status tests also passed.
- **P2 documentation and CLI passed.** `OPERATIONS.md:123–160` describes opt-in serve/install, fields and exclusions, rotation, limits and private permissions, and the failure behavior with a single warning. Both focused management/service-command tests passed, including absolute audit path and disabled-by-default option plumbing.

## Test results

- Exact requested module run (with temporary files rooted in a directory created by `mktemp -d "$TMPDIR/x.XXXXXX"`): `.venv/bin/python -B -m unittest tests.test_poolhouse -v` in the supplied worktree. **19 tests passed in 25.194s, exit 0.** This includes both new tests, ordinary rotation, tidy without rotation, permissions, two-route write failures, outcome/content exclusions, and loopback sharing. Asyncio emitted two slow-task warnings during the run; no tests failed and no CI-only workaround was required.
- `.venv/bin/python -B -m unittest tests.test_poolhouse.TestAuditFile -v`: **10 passed in 0.730s**.
- `.venv/bin/python -B -m unittest tests.test_management.TestRegistry.test_audit_log_option_reaches_serve_and_install tests.test_systemd.TestSystemd.test_audit_log_in_start_command -v`: **2 passed in 0.147s**.
- Independent scratch probes: previous reviewer repro extracted verbatim from `t1-reverify-2.md` (expected assertion failure); valid-record oversized and mode-0644 moved-backup EIO recovery, three-backup continuation, real FIFO descriptor checks, and two-route catalog checks all passed. The adjacent active-source metadata repro reproduced at both commits.

The three coordinator-accepted limitations/skips were excluded from findings as instructed. This was a scoped retry verification with the specified module run and focused supplemental checks.

VERIFIED 0001/PL-1 2abe08d625d241ecb1657e2a1771e9efb612bb0a3e909100fc3277832406a7e6: A real two-route synthetic gateway logged check_in only on its advertising route, substituted unknown on the other route and for an advertised name containing another configured pass, and the pass was absent from the log.
VERIFIED 0001/PL-3 2abe08d625d241ecb1657e2a1771e9efb612bb0a3e909100fc3277832406a7e6: Both initial and rotation opens share the nonblocking no-follow open and descriptor fstat guard, independent FIFO checks verified rejection before chmod or write and descriptor closure when opened, and the gateway failure-path test preserved both routes and the denial status with one warning each.

TITLE: An active-file metadata error during rotation silently exceeds the size bound and loses recent records | severity: critical
FINDINGS: 1
CRITICAL: 1
VERDICT: FAIL

## Artifact paths

- run.json
- tasks/
- dispatches/

Human decision required before a new authorized run. No further dispatches are permitted.
