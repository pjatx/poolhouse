# Unattended run escalation

Reason: review launch limit: two launches failed before a verdict

Private artifact root: /Users/homemini/.hermes/shipper/runs/DEV-1069/helper.14

## Open severe findings

### run

- carried epoch 11 dispatches/0008.json: critical 1, findings 1
- review artifact: reviews/integration-0004-reverify-2.json
- source report: /Users/homemini/.hermes/shipper/runs/DEV-1069/attempts/0004/output/reviews/integration-0004-reverify-2.md

# DEV-1069 integration re-verification 2 (correction)

## Summary

Reviewed HEAD `cf1f02712e534c2be54d73ba6acb3dc49c5661ee` in the Poolhouse checkout and the complete change range from `3eb149e8e63fb9565c5a2e12f275fd0c069cce26`. The checkout was clean before and after review, and `git diff --check` passed. Testing used synthetic records, scratch-local temporary directories, the synthetic child fixtures and the existing mocked service tests. The checkout was read-only for this review.

All three findings from integration re-verification 1 are closed. The new tail repair handles the original rollback/restart failure, but a short read during that repair can discard valid records without reporting a failure. This is one Critical finding.

The complete suite ran from the checkout using its existing virtual environment and a scratch-local `TMPDIR`.

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m unittest discover -s tests
```

Exit status 0.

```text
Ran 51 tests in 53.925s

OK
```

## Previous finding closure

The independent synthetic checks used `AuditLog` with a 400-byte limit and two backups for the first two scenarios, and a user-owned group-writable directory for the third. All checks completed successfully.

| Previous finding | Status | Command output and evidence |
| --- | --- | --- |
| #1 Critical — Cleanup state survives replacement of the audit directory | CLOSED | `Directory replacement: untidy= False failures= 0 size/mode= [('calls.log', 128, '0o600'), ('calls.log.1', 3, '0o600')] total= 131 limit= 1200 tools= ['second']`. After moving the original directory aside, a new directory seeded with a 0644 backup and a 2,000-byte backup was cleaned on the next append with the same logger. The oversized file was removed, the wide file narrowed, and the new record parsed. The directory device/inode check at `poolhouse.py:187,250-254` makes cleanup state follow the opened directory. |
| #2 Critical — Restart after a failed short-write rollback corrupts the next record | CLOSED | `After failure: failures= 1 ends_in_newline= False warning= 'Poolhouse: audit log write failed; calls continue unrecorded.\\n'`<br>`After restart: failures= 0 tools= ['first', 'second']`. An injected short write of ten bytes followed by failed rollback left an incomplete tail. A fresh logger trimmed the fragment and preserved the earlier complete record before appending the next one (`poolhouse.py:189-206`). |
| #3 Minor — Directory-permission documentation overstates the implemented restriction | CLOSED | `Group directory: mode= 0o770 same_owner= True failures= 0 file_created= True`. `OPERATIONS.md:147` now explicitly permits group write and requires user ownership and absence of world write, matching `poolhouse.py:181`. The suite also rejects an owned 0777 directory and accepts 0770. |

## Full-range acceptance and regression checks

- **P1.** `test_records_outcomes_without_content` exercises a real synthetic gateway with successful and failed tools, a true local read timeout, a child-produced 408 classified as failure, allowed/unknown/missing passes producing 401, and an authorized unavailable route producing 503. It checks exact fields, timestamps, elapsed milliseconds, expected outcomes and absence of synthetic argument, result, header, pass, invented tool-name and exception sentinels in all retained files. `test_overlapping_calls_from_two_clients` checks outcome attribution for requests overlapping across routes. Both passed.
- **PL-1.** The catalog is session-local (`poolhouse.py:135-158,325`), and each new child starts with an empty set. Only advertised names can be written, with `unknown` substituted for unadvertised names and names containing configured passes. The pass set includes valid configured pass values even when their clients are disabled as duplicates (`poolhouse.py:447-459`). The synthetic advertised-pass and duplicate-pass tests passed. Registry validation restricts route and client labels to at most 63 characters, while passes are 64 characters.
- **P2 and PL-2.** The file tests cover repeated rotation, newest records retained and appended to the newly opened active path, an oversized line rejected without modifying existing files, total size capped at three generations, 0700 creation and 0600 permissions for retained files. They cover old-format backups, unsafe backup removal, failed chmod with cleanup fallback, lookup errors and retry. The rotation and tidy loops perform one direct `lstat` per inspected name, skipping only `FileNotFoundError` (`poolhouse.py:208-241`). The write path closes and reopens the active descriptor after rotation (`poolhouse.py:257-267`). Directory replacement cleanup now passes. Tail recovery has the Critical defect described below.
- **PL-3.** `poolhouse.py:189-206` opens with `O_RDWR | O_APPEND | O_CREAT | O_NOFOLLOW | O_NONBLOCK`, checks the opened descriptor with `fstat`, and rejects non-regular files before chmod or reading/writing file data. The gateway test exercises symlink and FIFO refusal with and without a FIFO reader. A supplemental instrumented check on a real synthetic FIFO at mode 0640 recorded the flags and descriptor type on each of two attempts, and counted chmod and write calls. A device-type descriptor is rejected by the same regular-file predicate. No real device was opened.

```text
FIFO: events= [('fstat', False), ('open', True, True, True), ('fstat', True), ('fstat', False), ('open', True, True, True), ('fstat', True)] chmod_calls= 0 write_calls= 0 mode= 0o640 failures= 2 leaks= [] warning= 'Poolhouse: audit log write failed; calls continue unrecorded.\\n'
```

The three open booleans represent read/write access, nonblocking and no-follow respectively. The fstat boolean indicates whether the descriptor is a FIFO. The check confirmed EBADF for each opened descriptor after both attempts.

- **Call continuity and configuration.** The gateway tests cover an unwritable path, symlink and FIFO paths, failed warning output, and disabled logging. They confirm successful calls on both the affected route and another route plus normal denial status, one warning, correct failure counts, and zero files when disabled. Foreground option forwarding and the launchd/systemd command arguments are tested. All passed.
- **Descriptor lifetime and failure handling.** On normal paths, on setup failures and on rotation, descriptors are closed in `open()`, `directory()` and the nested `finally` blocks of `record()` (`poolhouse.py:175-206,255-273`). Unrecovered filesystem `OSError`s are counted once per failed record and the first emits only the fixed warning (`poolhouse.py:274-281`). The suite covers short writes, failed rollback and retry, backup metadata errors, backup cleanup failure and failed warning output. A supplemental fault-injection check raised EIO twice at each stage, then retried with the real operation. Each stage produced exactly the fixed warning once, two failures, no leaked opened descriptors, and retained the initial complete record and the successful retry.

```text
directory fstat: injections= 2 failures= 2 warnings= 1 open_fds= 0 retained= ['first', 'retry']
active fstat: injections= 2 failures= 2 warnings= 1 open_fds= 0 retained= ['first', 'retry']
active chmod: injections= 2 failures= 2 warnings= 1 open_fds= 0 retained= ['first', 'retry']
tail pread: injections= 2 failures= 2 warnings= 1 open_fds= 0 retained= ['first', 'retry']
tail truncate: injections= 2 failures= 2 warnings= 1 open_fds= 0 retained= ['first', 'retry']
append write: injections= 2 failures= 2 warnings= 1 open_fds= 0 retained= ['first', 'retry']
```

- **Documentation.** `OPERATIONS.md:123-149,160` documents the optional path, default-off behavior, field semantics, rotation and byte limits, permission rules, regular-file restriction, synchronous I/O, fixed warning and retries. The correction accurately describes directory replacement cleanup and the group-write rule. The new tail-trimming description requires reliable preservation of complete lines, addressed in finding #1.

### #1. Short read during tail repair silently discards complete records

**Severity — Critical.** Recovering from an incomplete trailing line can delete previously valid audit records and report a successful append.

**Evidence**

- At `poolhouse.py:198-202`, the active file's size is taken from `fstat`. After detecting an unterminated tail, the code calls `os.pread(fd, size, 0)` once and immediately uses the last newline in the returned bytes as the truncation offset. A positioned read can return a short result, for example when only part of a requested read completes. The code never checks that the requested bytes were read. A prefix with no newline yields offset zero, even when the remaining unread bytes contain complete lines. The same code also treats an empty last-byte read as proof of an incomplete line.
- Unlike an exception raised by `pread`, a short return never reaches the failure handler at `poolhouse.py:274-281`. The repair truncates the file and the next successful record is appended normally. Tests at `tests/test_poolhouse.py:579-639` cover failed rollback, restart, replacement and an exception during repair. They omit a short read.
- A synthetic fault-injection check used an 800-byte limit, two completed records (tools `first` and `second`) and an incomplete JSON fragment appended to the same regular file. The first positioned read of one byte worked normally. During the whole-file recovery read, a patched `os.pread` returned only the first ten actual bytes of the file, modeling a partially completed read. No other I/O operation was patched. The next append resulted in the following output.

```text
Short pread: before bytes= 263 before complete lines= 2 after tools= ['third'] failures= 0 warning= ''
```

The active file was below the size limit, so rotation was unnecessary. Both valid historical records disappeared, while the success record for `third` remained.

**Fix**

Require the tail-byte read to return exactly one byte before relying on it. For the complete-file read, accumulate positioned reads until all of the size observed by `fstat` has been read, or treat an incomplete read as an OSError through the existing counter and warning path without truncating. Only compute a truncation offset from a complete, validated read. Add a synthetic regression that injects a short read during tail recovery and asserts that existing complete records survive, followed by a successful retry that removes only the trailing fragment.

FINDINGS: 1
CRITICAL: 1
VERDICT: FAIL

## Artifact paths

- run.json
- tasks/
- dispatches/

Human decision required before a new authorized run. No further dispatches are permitted.
