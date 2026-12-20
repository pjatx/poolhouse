# Direct vs pooled benchmark

Runs the same workload two ways against one local fixture and records what each costs on this machine:

- **direct**: every client launches its own stdio MCP server.
- **pooled**: one released Poolhouse gateway (`poolhouse.py serve`, unchanged) runs one server for all clients.

Everything is offline and synthetic. The fixture is a tiny Python server with one tool, `lookup(guest, call)`, which returns `guest call sha256("guest:call")[:16]`. Each trial gets a fresh temporary registry, guard log and passes. The runner never reads `~/.config/poolhouse` or any environment file.

## Run

```sh
uv run --locked python examples/benchmark/run.py
uv run --locked python examples/benchmark/run.py --clients 1,5,10 --trials 5 --warm-calls 10 --timeout 60 --output result.json
uv run --locked python examples/benchmark/run.py --instance bench --port 18791
```

The defaults are 1, 5 and 10 clients, 5 trials, 10 warm calls and a 60 s deadline per trial. The gateway uses its released address, `127.0.0.1:18790`, unless `--port` picks another loopback port. `--instance` and `--port` are passed to `poolhouse.py` unchanged and validated the same way, so a benchmark can run beside your own gateway. If anything is listening on the selected port, the runner exits with status 2 and measures nothing.

The runner prints a verdict table and writes JSON to `examples/benchmark/results/<UTC time>.json`, a git-ignored directory. It exits 0 only when every check passes.

## Workload

For N clients, each client opens one MCP session, calls `initialize` and `list_tools`, then calls `lookup(guest=clientNN, call=i)` for `i = 0..warm_calls`. All N clients run concurrently inside the runner process.

- direct: each client starts its own fixture over stdio, so N fixtures run.
- pooled: the runner starts the gateway, which runs one fixture. It waits for `/healthz` to report `service: poolhouse`, this trial's registry revision and `bench` up. Then each client connects to `/servers/bench/mcp` with its own pass.

Each trial runs both modes back to back. The first mode alternates between trials and flips between workload sizes.

## Measurements

- **cold**: per client, from trial start (before any process launches) to the first `lookup` result. Direct includes fixture start and `initialize`. Pooled includes gateway start, health checks, session setup and `initialize`.
- **warm**: per call, the latency of each `lookup` after the first on the same session.
- **gateway start**: pooled only, from launch to the first matching health reply. Health is polled every 20 ms.
- **processes and peak RSS**: every 50 ms, `ps -A -o pid=,ppid=,rss=,stat=,lstart=,args=` is sampled. Each trial keeps a registry of owned process identities, each a (PID, start time) pair. The gateway is registered at launch. Every fixture launch or restart is registered from the guard line it writes at startup, which carries its own PID and exact start time; a guard line never matches a process whose start time differs, and every process the sampler sees is registered as well. A snapshot counts the processes whose command line carries the trial's marker (`bench-<uuid>`), every registered identity still alive with the same start time, and all their descendants. Zombies are excluded. A process that loses its marker ancestry stays owned, and a reused PID with a different start time does not. Every start time is read with `TZ=UTC0`, so the runner, the gateway and the fixtures agree whatever time zone the caller sets. A guard line whose start time could not be read installs the guard but registers nothing; unless a scan saw that PID, the trial lists it under `unregistered_launches` and fails, because its process accounting is incomplete. A scan that finishes after sampling stops changes no peak. Sampling runs from before trial start until cleanup ends. One more snapshot is taken while every session is held open at a barrier, outside the timers. That snapshot must show N fixtures (direct) or the gateway plus one fixture (pooled). Clients that fail before the barrier do not wait there. The snapshot and every barrier wait share the workload deadline. If the snapshot cannot be taken, the trial records it as unavailable under `barrier.unavailable`. Peak count and peak summed RSS are separate maxima.
- Clients live in the runner process, so neither mode counts them. Pooled counts the gateway and its fixture. The gateway runs through a shim mode of `run.py`, which adds about 0.5 MiB of client imports to pooled RSS.
- **failures**: a client exception, an error result, a result that is not exactly one text item with the expected reply, or a missed deadline fails that client, and the trial continues. The deadline bounds every health request too: a matching health reply that arrives late fails readiness. A wrong barrier count, a missing guard, a launch without a registered identity or a cleanup leftover also counts as a failure.

## Checks

- `responses_equal`: every planned (mode, size, trial, client, call) has exactly one reply, and that reply equals the expected string. Missing, duplicate and mismatched replies are counted; an error or malformed result counts as mismatched. The count comes from the plan's size, so a long plan cut short by the deadline costs no memory.
- `cleanup_ok`: the gateway gets SIGINT and up to 10 s before a kill. Within the next 10 s, no owned process may remain and the selected port must refuse connections. Leftovers are terminated and recorded within one 10 s budget that covers every scan, identity check and wait. Before each signal, the runner checks that the PID still has its registered start time. A lookup that fails is not an exit: that process is never signalled, stays in `remaining_after_terminate` and is listed in `unverified_pids`. If a trial is interrupted or raises, the runner attempts the same shutdown sequence (gateway, sampler, then owned processes) before the trial directory is removed, and the error is re-raised. The ten-second termination budget applies to leftover processes only. It excludes waiting for the gateway to exit and the sampler to stop.
- `live_provider_calls`: a Python audit hook runs in the runner, the gateway and every fixture. It blocks and logs any socket connect, sendto, sendmsg, getaddrinfo or gethostbyname whose target is not loopback or a Unix socket. Each guarded process logs that its hook is installed, and `guards_installed` confirms those lines are present. This must be 0.

## Verdicts

Lower is better for `peak_rss_mib`, `processes`, `cold_median_s` and `warm_median_s`. Each metric compares the mean of per-trial values, pooled minus direct. Latency uses each trial's median. `peak_rss_mib` and `processes` count only trials with no unregistered launches and the expected process count at the barrier, so a trial that never ran its clients (for example, a gateway that was not ready) adds no resource sample; its raw peaks stay in the trial and summary. `cold_median_s` and `warm_median_s` count only trials with every planned sample of that metric (N cold, N × warm calls warm), so a complete cold result can still count when the warm workload is incomplete. Partial samples stay in the trial and summary.

- **neutral (insufficient trials)**: either mode has fewer than 2 valid trials.
- **neutral (within variance)**: the difference is at most twice the larger per-trial standard deviation.
- **neutral (within 5% of direct)**: the difference is at most 5% of the direct mean.
- Otherwise the verdict is **improvement** (pooled lower) or **regression** (pooled higher).

The table prints every verdict, regressions and neutral results included. The JSON holds every raw trial and sample, per-mode summaries (mean, stdev, min and max, median, p95, stdev of trial medians), versions, git commit and the methodology text.

## Limits

- The results describe this fixture on this machine. The fixture is a tiny Python server, so absolute numbers depend on it and on machine load. The runner does not measure tokens, context or cost.
- RSS counts shared pages once per process. Short-lived peaks between samples can be missed. Each `ps` call takes time, so the achieved cadence is recorded per trial as `sampled_s / snapshots`.
- The guard covers Python-level sockets only. Native code that bypasses them is out of scope.
- The selected port (18790 by default) must be free.
