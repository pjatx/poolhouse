# Unattended run escalation

Reason: severe finding open after two fix rounds; END

Private artifact root: /Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2

## Open severe findings

### poolhouse-ghx

- dispatches/0007.json: critical 1, findings 1
- review artifact: reviews/t1-reverify-2.json
- source report: /Users/homemini/.hermes/shipper/runs/DEV-1069/attempts/0001/output/reviews/t1-reverify-2.md

# DEV-1069 T1 re-verification of review fix round 2

Reviewed `3777609..b7d5ae2d7ab0758a966cb6d3c65e8d0bd4d3b5f2`, with `54394dd..b7d5ae2d7ab0758a966cb6d3c65e8d0bd4d3b5f2` as task context. The worktree was clean at the pinned head.

## Closure table

| Item | Status | Evidence |
| --- | --- | --- |
| Round-2 #1 Failed rotation cleanup could retain a wide or oversized backup | **Open** | The exact prior chmod fault probe now leaves a 125-byte active file and a 375-byte `.1`, both at `0600`, and removes `.2`. A single metadata error still leaves a 1,000-byte `.2` under the 400-byte limit, silently and across the next append. PL-2 remains unverified. |
| Original #2 Synchronous audit I/O on the event loop | Limitation | Coordinator accepted that slow synchronous file operations can delay responses. |
| Round-2 #3 Failed short-write rollback | Limitation | Coordinator accepted that if a short append and its rollback both fail, the next record can join the fragment. |
| Original #7 Early-status elapsed timing | Limitation | Coordinator skipped this Minor issue. The 401 and 503 paths sample elapsed time before ASGI send. |

## Open selected finding

### #1. A backup metadata error silently leaves an oversized generation after rotation

**Critical (severe). Confidence 100%.** After rotation moves the old `.1` to `.2`, cleanup calls `os.path.lexists` before `os.lstat`. On a transient `EIO`, `lexists` returns false and the backup is skipped. Cleanup clears `untidy`, the current record is written, and the next append skips cleanup even after I/O recovers. A backup created by ordinary rotation under a prior bound still exceeds the current bound. The same fault also preserved mode `0644` in a separate run using the prior review’s wider-file setup. The gateway emits no warning and its audit failure counter stays at zero. The size-only repro uses valid audit output and a single filesystem error. [poolhouse.py:186](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/poolhouse.py:186) [poolhouse.py:201](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/poolhouse.py:201) [poolhouse.py:215](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/poolhouse.py:215) [poolhouse.py:231](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/poolhouse.py:231)

Look up each numbered path with one `os.lstat` and treat only `FileNotFoundError` as absence. On any other metadata error, remove the unverified backup while continuing to check the remaining generations. If removal also fails, keep `untidy` set and let `record` count and warn about the failure, so the next append retries cleanup. Add a rotation test that injects a single `lstat` error on the moved backup.

Save this script as `repro.py` in a writable probe directory and run it with the task worktree’s interpreter and import path.

```sh
PYTHONPATH="/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx" \
  "/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/.venv/bin/python" \
  -B /path/to/repro.py "$(mktemp -d "$TMPDIR/x.XXXXXX")"
```

```python
import errno
import io
import os
import sys
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from poolhouse import AuditLog

path = Path(sys.argv[1]) / "retention.log"
first, second = Path(f"{path}.1"), Path(f"{path}.2")
fields = dict(client="builder", route="tools", tool="ok",
              elapsed_ms=0, outcome="success")

prior = AuditLog(path, max_bytes=1000)
for _ in range(11):
    prior.record(**fields)
assert first.stat().st_size == 1000 and path.stat().st_size == 375
assert not second.exists()

real_lstat = os.lstat
injected = []

def fail_one_backup_lookup(name, *args, **kwargs):
    if Path(name) == second and not injected:
        injected.append(name)
        raise OSError(errno.EIO, "transient metadata failure")
    return real_lstat(name, *args, **kwargs)

audit = AuditLog(path, max_bytes=400)
with (
    patch("poolhouse.os.lstat", side_effect=fail_one_backup_lookup),
    redirect_stderr(io.StringIO()) as stderr,
):
    audit.record(**fields)

assert len(injected) == 1
assert audit.failures == 0 and not audit.untidy and not stderr.getvalue()
assert second.stat().st_size == 1000
audit.record(**fields)
assert audit.failures == 0 and path.stat().st_size == 250
assert second.stat().st_size == 1000
print("One metadata error left a 1000-byte backup under a 400-byte limit across two successful appends.")
```

## New regressions in the fix diff

None reproduced. The residual metadata-error path above also reproduces at `3777609` and belongs to the selected PL-2 finding.

## Verification

- The exact prior chmod probe passed. The 400-byte rotation case that injects a chmod failure on a retained wide backup checks that the backup is removed and that valid records stay readable. [tests/test_poolhouse.py:460](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/tests/test_poolhouse.py:460)
- P1 and PL-1 passed the gateway outcome and content-exclusion test and the two-route catalog probe. The integration test asserted the exact 11 records, including local timeout versus upstream 408 failure, and scanned the active file and populated backups for sentinels. [tests/test_poolhouse.py:188](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/tests/test_poolhouse.py:188)
- Ordinary PL-2 rotation writes the newest record to the reopened active file. The focused tests verify size, file count, private modes, unsafe-generation removal, and unchanged file bytes when a single record exceeds the limit. The metadata-error repro leaves the retention guarantee open. [tests/test_poolhouse.py:386](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/tests/test_poolhouse.py:386) [tests/test_poolhouse.py:418](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/tests/test_poolhouse.py:418) [tests/test_poolhouse.py:517](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/tests/test_poolhouse.py:517)
- The real FIFO probes verified the PL-3 descriptor behavior with and without a reader. A separate gateway probe reused two live child routes and tested unwritable paths, symlinks, and FIFOs both with and without readers. Both routes kept succeeding, denial returned 401, and each audit object counted three failures and printed one warning. [poolhouse.py:173](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/poolhouse.py:173) [tests/test_poolhouse.py:301](/Users/homemini/.hermes/shipper/runs/DEV-1069/helper.2/worktrees/poolhouse-ghx/tests/test_poolhouse.py:301)
- The full focused `tests.test_poolhouse` run passed `test_disabled_by_default`, `test_failed_warning_keeps_status` and `test_records_outcomes_without_content`, then stalled during `test_write_failures_leave_calls_alone` after sandbox-denied subprocess group termination. Separate runs passed all eight `TestAuditFile` tests, all five `TestConfiguration`/`TestSharing` tests (including loopback), and both serve/install CLI plumbing tests. The independent gateway write-failure probe completed successfully. The run used writable scratch space for the uv cache and test files, with bytecode writes disabled.

## Limitations (one line each)

- Original #2 is the accepted event-loop delay from synchronous file I/O.
- Round-2 #3 is the accepted possible JSON fragment when both a short write and its rollback fail.
- Original #7 is the skipped Minor issue concerning ASGI send time in 401 and 503 records.
- If both narrowing and removing a wide backup fail, the failed write is warned about and cleanup retries on the next record.

VERIFIED 0001/PL-1 2abe08d625d241ecb1657e2a1771e9efb612bb0a3e909100fc3277832406a7e6: The two-route gateway probe logged check_in on its advertising route and unknown on the other route. It also logged unknown for a catalog name containing the other route’s configured pass, and the pass was absent from the file.
VERIFIED 0001/PL-3 2abe08d625d241ecb1657e2a1771e9efb612bb0a3e909100fc3277832406a7e6: Initial opens and rotation reopens share O_NONBLOCK, O_NOFOLLOW and descriptor fstat before fchmod or write. Real FIFOs with and without a reader were refused before chmod or write. The reader-present case reached fstat and closed the descriptor. A two-route gateway probe preserved successful calls on both routes, status 401, and exactly one warning for each unwritable, symlinked or FIFO audit path.
FINDINGS: 1
CRITICAL: 1
VERDICT: FAIL

## Artifact paths

- run.json
- tasks/
- dispatches/

Human decision required before a new authorized run. No further dispatches are permitted.
