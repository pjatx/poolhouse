---
ticket: DEV-1068
mode: Lightweight
verification: none
---

# DEV-1068 — Measure direct launches against shared MCP with a reproducible workload

Mode: Lightweight — one task, four new files, no schema/API change, no edits to existing files.

## Outcome (verbatim)

Build an offline comparison of direct and pooled sessions that anyone can rerun on their own machine.

## Acceptance

- P1. Run matching 1, 5 and 10 client workloads with the same local fixture. Include gateway overhead and record process counts, peak total RSS, cold and warm latency, failures and sample counts.
- P2. Repeat trials and retain machine-readable output with versions, methodology and variance. Verify equal responses, cleanup and no live provider calls.
- P3. Report regressions and neutral results. Avoid token, context, cost or speed claims unless directly measured.

Constraints: runner, fixture and instructions live in `examples/benchmark/`; `poolhouse.py` and `demo.py` are read-only references; count the gateway and every child process; synthetic disposable inputs only; no production config (never read `~/.config/poolhouse`); no edits to `poolhouse`, `poolhouse.py`, `demo.py`, `management.py`, `pyproject.toml`, `README.md` or other root docs. The gateway runs on its released default `127.0.0.1:18790`.

## Task 1 — Benchmark runner, fixture, instructions and tests

Files: `examples/benchmark/run.py`, `examples/benchmark/fixture.py`, `examples/benchmark/README.md`, `examples/benchmark/.gitignore`, `tests/test_benchmark.py`.

### Fixture (`fixture.py`)

A FastMCP stdio server named `bench` with one tool `lookup(guest: str, call: int) -> str` returning `f"{guest} {call} {sha256(f'{guest}:{call}')[:16]}"`. The reply carries no PID, time or randomness, so direct and pooled replies must be byte-identical. It takes `--guard-log PATH`: at import it installs a `sys.addaudithook` that, on `socket.connect`/`socket.getaddrinfo` to any host that is not loopback (127.0.0.0/8, ::1, `localhost`) or on a non-INET family other than AF_UNIX, appends one JSON line to the guard log and raises `PermissionError`.

### Runner (`run.py`)

`uv run --locked python examples/benchmark/run.py [--clients 1,5,10] [--trials 5] [--warm-calls 10] [--output PATH]`.

- Shared guard module code (in `run.py`, imported by `fixture.py` via path, or duplicated minimal function) installs the same audit hook in the runner process. The gateway is launched through `run.py --gateway-shim REGISTRY GUARD_LOG` (a mode of the same file) that installs the hook and then runs `poolhouse.py serve REGISTRY` via `runpy.run_path(..., run_name="__main__")` with `sys.argv` set accordingly, so the released gateway is used unchanged.
- Synthetic inputs: per trial a fresh `tempfile.TemporaryDirectory` holding the registry `{"bench": {"command": sys.executable, "args": [fixture, "--guard-log", log], "clients": ["client01".."client10"]}}` and the guard log. Passes are fresh `secrets.token_hex(32)` per client, passed only in the gateway's env. Gateway env is a minimal allow-list (`PATH`, `HOME`, `TMPDIR`/`LANG` if set, the passes); no proxy variables. `httpx.AsyncClient(trust_env=False)`.
- Workload, identical in both modes for N clients: each client opens one MCP session, `initialize`, `list_tools` (asserts `lookup`), then `1 + warm_calls` calls `lookup(guest=clientNN, call=i)`. All N clients run concurrently.
  - **direct**: each client launches its own fixture with `mcp.client.stdio.stdio_client` (N children).
  - **pooled**: the runner starts the gateway subprocess, polls `GET /healthz` (Host `127.0.0.1:18790`) until `servers.bench.state == "up"`, then each client connects with `streamable_http_client` to `/servers/bench/mcp` with its own bearer pass.
- Timing (`time.perf_counter`): trial `t0` is taken before any process launch. **cold** = per client, `t0` → first `lookup` result (direct: includes child spawn + initialize; pooled: includes gateway start to healthy + session initialize). Gateway start-to-healthy is also recorded separately. **warm** = per call latency of each subsequent `lookup` on the open session.
- Processes: a sampler thread runs `ps -A -o pid=,ppid=,rss=,comm=` every 50 ms from before `t0` until the trial's processes exit, builds the descendant tree of the runner PID (excluding the sampler's own `ps` processes) and records peak process count and peak summed RSS (KiB→MiB). In pooled mode the tree is gateway + its fixture; in direct mode it is the N fixtures. Clients live in the runner process in both modes and are excluded from both totals; this is stated in the methodology.
- Failures: any client exception, `isError` result, unexpected reply, timeout (per trial 60 s) counts as a failure for that client; the trial continues and records it.
- Cleanup check after each trial: gateway sent SIGINT then waited (kill after 10 s); then up to 10 s for the runner's descendant tree to be empty and for TCP connect to 127.0.0.1:18790 to be refused. Records `cleanup_ok` and leftover PIDs; leftovers are killed and counted as failures.
- Preflight: if 127.0.0.1:18790 already accepts connections, exit 2 with a clear message (never benchmark someone's live gateway).
- Trial order alternates `direct`/`pooled` per N and trial to spread drift.
- Equal responses: for each N, every reply string from every trial is compared across modes per (client, call); `responses_equal` true only if all match the expected deterministic value.
- No live provider calls: after the run the guard logs from every trial are read; `live_provider_calls` is the number of blocked attempts (must be 0) and the report states the guard scope (Python-level sockets in runner, gateway and fixture).

### Output

JSON (default `examples/benchmark/results/<UTC timestamp>.json`, directory gitignored) with:
`schema_version`, `generated_at`, `versions` (python, platform, machine, mcp, mcp-proxy, uvicorn, httpx, poolhouse project version, git commit if available), `methodology` (workload text, timing definitions, sampler interval, what is counted, guard scope, trial order), `parameters`, `trials` (every raw trial: mode, clients, process peak count, peak RSS MiB, gateway start s, cold samples, warm samples, failures, cleanup), `summary[N][mode]` (trials, sample counts for cold and warm, failures, mean/stdev/min/max of peak RSS and process count, median and p95 of cold and warm, stdev of per-trial medians), `comparison[N]` per metric (`peak_rss_mib`, `processes`, `cold_median_s`, `warm_median_s`): pooled vs direct difference, relative change and a verdict `improvement`, `regression` or `neutral`, plus `checks` (`responses_equal`, `cleanup_ok`, `live_provider_calls`, `failures`).

Verdict rule: lower is better for every metric. A metric is `neutral` when the absolute difference of the means of per-trial values is ≤ 2 × the larger of the two modes' per-trial stdevs, or ≤ 5% of the direct mean, or with fewer than 2 trials per mode (`neutral` with reason `insufficient trials`); otherwise `improvement`/`regression`. The runner prints a plain table listing every verdict, including regressions and neutral results. It makes no token, context, cost or speed claims: the only words it prints are the measured metric names and verdicts.

### Instructions (`README.md` in the benchmark dir)

How to run, what is measured, the methodology above, how to read verdicts, limits (sampler interval, Python-level guard, fixture is a tiny Python server so absolute numbers depend on it, port 18790 must be free), and that it never touches production config.

### Tests (`tests/test_benchmark.py`, stdlib unittest)

By behaviour: the deterministic fixture reply; the descendant-tree aggregation from canned `ps` rows (excludes sampler `ps`, sums RSS, counts processes); summary statistics and the verdict rule (improvement, regression, neutral by variance, neutral by threshold, insufficient trials); the guard blocks a non-loopback connect and logs it while loopback passes; and an end-to-end run with `--clients 1,2 --trials 1 --warm-calls 2` to a temp output that checks the JSON shape, `responses_equal`, `cleanup_ok`, zero live calls and zero failures (skipped when 127.0.0.1:18790 is in use).

Proof: `uv run --locked python -m unittest discover -s tests -v` passes; a full default run (1, 5, 10 clients, 5 trials) completes locally with zero failures, equal responses, clean cleanup and zero live provider calls.

## Carried findings

(none yet)
