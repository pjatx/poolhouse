"""Compare direct stdio launches with one pooled Poolhouse gateway on a local fixture."""

import argparse
import asyncio
import json
import logging
import math
import os
import platform
import runpy
import secrets
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from fixture import guard, process_start, reply

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from management import revision  # noqa: E402
from poolhouse import AUTHORITY, HOST, PORT  # noqa: E402

SCHEMA_VERSION = 1
SAMPLE_INTERVAL = 0.05
HEALTH_INTERVAL = 0.02
GATEWAY_STOP = 10
SETTLE = 10
PS = ["-ww", "-A", "-o", "pid=,ppid=,rss=,stat=,lstart=,args="]
METRICS = ("peak_rss_mib", "processes", "cold_median_s", "warm_median_s")
MODES = ("direct", "pooled")

METHODOLOGY = {
    "workload": "Each of N clients opens one MCP session, calls initialize and "
    "list_tools, then calls lookup(guest=clientNN, call=i) for i = 0..warm_calls "
    "in order. All N clients run concurrently inside the runner process.",
    "direct": "Each client launches its own fixture over stdio: N fixture processes.",
    "pooled": "The runner starts the released gateway (poolhouse.py serve, "
    f"unchanged) on {AUTHORITY} through a shim mode of run.py that installs the "
    "network guard. Its fresh registry lists exactly the N clients, each with a "
    "fresh pass. Once /healthz reports the trial registry and bench up, each "
    "client connects over streamable HTTP with its own pass. One gateway and one "
    "fixture serve every client.",
    "cold": "Per client, from trial start (before any process launch) to the first "
    "lookup result. Direct includes fixture spawn and initialize. Pooled includes "
    "gateway start to healthy, session setup and initialize.",
    "warm": "Per call, latency of each lookup after the first on the same session.",
    "gateway_start": "Pooled only, from just before gateway launch to the first matching "
    f"health reply, polled every {HEALTH_INTERVAL} s.",
    "processes": "Every process whose command line carries the trial marker or "
    "whose (pid, start time) identity the trial registered (gateway at launch, "
    "fixtures from their guard line, anything the sampler saw), plus "
    "descendants, excluding zombies, sampled with ps every "
    f"{SAMPLE_INTERVAL} s from before trial start until cleanup ends, plus one "
    "snapshot while every session is held open at a cohort barrier outside the "
    "timers. Pooled counts the gateway and its fixture; direct counts the N "
    "fixtures. Clients run inside the runner and are excluded in both modes. The "
    "gateway shim also imports the runner's client modules, which is counted "
    "against pooled.",
    "rss": "Resident set size from ps in KiB, summed per snapshot and reported in "
    "MiB. Peak count and peak RSS are separate maxima over valid snapshots. "
    "Shared pages are counted once per process. Each ps call takes time, so the "
    "achieved cadence per trial is sampled_s / snapshots.",
    "comparison": "Per metric, pooled minus direct on per-trial values; latency "
    "uses per-trial medians. Process count and peak RSS use only trials whose "
    "barrier snapshot saw the expected process count; the raw peaks of other "
    "trials stay in trials and summary. Lower is better. Neutral when the absolute "
    "difference of means is at most twice the larger per-trial stdev, at most 5% "
    "of the direct mean, or either mode has fewer than 2 valid trials.",
    "trial_order": "Each trial runs both modes back to back. The first mode "
    "alternates between trials and flips between workload sizes.",
    "failures": "A client exception, error result, unexpected reply or the "
    "per-trial deadline fails that client; the trial continues. A wrong process "
    "count at the barrier, a missing guard or a cleanup leftover also counts.",
    "cleanup": f"The gateway gets SIGINT and up to {GATEWAY_STOP} s before a kill. "
    f"Then up to {SETTLE} s for no marker process to remain and for {AUTHORITY} "
    "to refuse connections. Leftovers are terminated and fail the check.",
    "guard": "A Python audit hook in the runner, the gateway and every fixture "
    "blocks and logs socket connect, sendto, sendmsg, getaddrinfo and "
    "gethostbyname to anything but loopback or Unix sockets. Native code that "
    "bypasses Python sockets is outside its scope.",
    "inputs": "Synthetic only: a fresh temporary registry, guard log and passes "
    "per trial. No user registry or environment file is read.",
}


def parse(text):
    """Rows of (pid, ppid, rss KiB, start time, args), without zombies."""
    rows = []
    for line in text.splitlines():
        parts = line.split(None, 9)
        if len(parts) >= 9 and not parts[3].startswith("Z"):
            start = " ".join(parts[4:9])
            args = parts[9] if len(parts) == 10 else ""
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), start, args))
    return rows


def guard_identities(guards):
    """Exact (pid, start) identities that guard lines recorded at startup."""
    return {
        (line["pid"], line["start"])
        for line in guards
        if isinstance(line.get("pid"), int) and isinstance(line.get("start"), str)
    }


def owned(rows, marker, known=()):
    """Map (pid, start) to RSS KiB for every process the trial owns.

    Roots are marker rows and registered identities still alive with the same
    start time. Descendants of any root are owned too, and the caller
    registers them.
    """
    children = {}
    by_pid = {}
    for row in rows:
        children.setdefault(row[1], []).append(row[0])
        by_pid[row[0]] = row
    stack = [
        pid
        for pid, _, _, start, args in rows
        if marker in args or (pid, start) in known
    ]
    found = {}
    while stack:
        pid, _, kib, start, _ = by_pid[stack.pop()]
        if (pid, start) not in found:
            found[(pid, start)] = kib
            stack.extend(children.get(pid, []))
    return found


def ps(*args):
    done = subprocess.run(
        ["ps", *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
        env={**os.environ, "LC_ALL": "C"},
    )
    return done.stdout


def start_time(pid):
    """The process start time for pid, or None if it is not running."""
    return process_start(pid)


def tolerant_guard(log):
    lines = []
    if log is not None and log.exists():
        for line in log.read_text().splitlines():
            try:
                lines.append(json.loads(line))
            except ValueError:
                pass
    return lines


class Ownership:
    """Process identities (pid, start time) a trial has ever owned."""

    def __init__(self, marker, log=None):
        self.marker = marker
        self.log = log
        self.lock = threading.Lock()
        self.known = set()

    def update(self, rows, guards=()):
        with self.lock:
            self.known.update(guard_identities(guards))
            found = owned(rows, self.marker, self.known)
            self.known.update(found)
        return found

    def adopt(self):
        """Register every launch or restart the guard log records, exactly."""
        identities = guard_identities(tolerant_guard(self.log))
        with self.lock:
            self.known.update(identities)
        return identities

    def scan(self):
        return self.update(parse(ps(*PS)), tolerant_guard(self.log))

    def register(self, pid):
        start = start_time(pid)
        if start is not None:
            with self.lock:
                self.known.add((pid, start))

    def alive(self):
        """Fallback when a full scan fails: registered identities still alive."""
        self.adopt()
        with self.lock:
            known = list(self.known)
        return {ident: 0 for ident in known if start_time(ident[0]) == ident[1]}


def signal_identity(identity, sig):
    """Signal pid only if it is still the same process instance."""
    pid, start = identity
    if start_time(pid) != start:
        return False
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return False
    return True


class Sampler(threading.Thread):
    def __init__(self, ownership):
        super().__init__(daemon=True)
        self.ownership = ownership
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.snapshots = self.failed = self.processes = self.rss_kib = 0
        self.seconds = None

    def run(self):
        self.began = time.monotonic()
        self.take()
        while not self.stopped.wait(SAMPLE_INTERVAL):
            self.take()
        self.seconds = time.monotonic() - self.began

    def take(self):
        try:
            found = self.ownership.scan()
        except (OSError, ValueError, subprocess.SubprocessError):
            with self.lock:
                self.failed += 1
            return None
        with self.lock:
            self.snapshots += 1
            self.processes = max(self.processes, len(found))
            self.rss_kib = max(self.rss_kib, sum(found.values()))
        return found

    def stop(self, timeout=None):
        self.stopped.set()
        if self.is_alive():
            self.join(timeout)


class Cohort:
    """Barrier where every successful client holds its session for one snapshot.

    Failed clients arrive without waiting. Waiters run inside the workload
    deadline, and the barrier is released in a finally whatever happens to the
    snapshot, which is then recorded as unavailable.
    """

    def __init__(self, size, take):
        self.size = size
        self.take = take
        self.arrived = 0
        self.failed = 0
        self.processes = None
        self.unavailable = None
        self.released = asyncio.Event()

    async def hold(self):
        self.arrived += 1
        if self.arrived == self.size:
            await self.snapshot()
        await self.released.wait()

    def leave(self):
        self.arrived += 1
        self.failed += 1
        if self.arrived == self.size:
            self.unavailable = f"{self.failed} client(s) failed before the barrier"
            self.released.set()

    async def snapshot(self):
        try:
            if self.failed:
                self.unavailable = f"{self.failed} client(s) failed before the barrier"
                return
            found = await asyncio.to_thread(self.take)
            if found is None:
                self.unavailable = "snapshot failed"
            else:
                self.processes = len(found)
        except BaseException as error:
            self.unavailable = f"snapshot interrupted: {type(error).__name__}"
            raise
        finally:
            self.released.set()


class Client:
    def __init__(self, name):
        self.name = name
        self.cold = None
        self.warm = []
        self.replies = []
        self.error = None


async def visit(client, session_for, t0, deadline, cohort, warm_calls):
    held = False
    try:
        async with asyncio.timeout_at(deadline):
            async with session_for(client.name) as session:
                await session.initialize()
                tools = await session.list_tools()
                if "lookup" not in {tool.name for tool in tools.tools}:
                    raise RuntimeError("lookup tool missing")
                for call in range(warm_calls + 1):
                    start = time.perf_counter()
                    result = await session.call_tool(
                        "lookup", {"guest": client.name, "call": call}
                    )
                    end = time.perf_counter()
                    text = getattr(result.content[0], "text", None)
                    client.replies.append((client.name, call, text))
                    if result.isError or text != reply(client.name, call):
                        raise RuntimeError(f"unexpected reply to call {call}")
                    if call == 0:
                        client.cold = end - t0
                    else:
                        client.warm.append(end - start)
                held = True
                await cohort.hold()
    except Exception as error:
        client.error = f"{type(error).__name__}: {error}"[:300]
        if not held:
            cohort.leave()


def direct_sessions(fixture_args, errors):
    @asynccontextmanager
    async def session_for(name):
        params = StdioServerParameters(command=sys.executable, args=fixture_args)
        async with (
            stdio_client(params, errlog=errors) as (rx, tx),
            ClientSession(rx, tx) as session,
        ):
            yield session

    return session_for


def pooled_sessions(passes):
    @asynccontextmanager
    async def session_for(name):
        async with (
            httpx.AsyncClient(
                trust_env=False, headers={"Authorization": f"Bearer {passes[name]}"}
            ) as http,
            streamable_http_client(
                f"http://{AUTHORITY}/servers/bench/mcp",
                http_client=http,
                terminate_on_close=False,
            ) as (rx, tx, _),
            ClientSession(rx, tx) as session,
        ):
            yield session

    return session_for


def port_open():
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((HOST, PORT)) == 0


async def wait_ready(gateway, registry_revision, deadline):
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(trust_env=False, timeout=2) as http:
        while gateway.poll() is None:
            if loop.time() > deadline:
                raise TimeoutError("gateway not healthy before the trial deadline")
            try:
                data = (await http.get(f"http://{AUTHORITY}/healthz")).json()
            except (httpx.HTTPError, ValueError):
                data = None
            if (
                isinstance(data, dict)
                and data.get("service") == "poolhouse"
                and data.get("registry") == registry_revision
                and data.get("servers", {}).get("bench", {}).get("state") == "up"
            ):
                return
            await asyncio.sleep(HEALTH_INTERVAL)
    raise RuntimeError(f"gateway exited with status {gateway.returncode}")


def stop_gateway(gateway):
    if gateway.poll() is None:
        gateway.send_signal(signal.SIGINT)
    try:
        gateway.wait(GATEWAY_STOP)
        return False
    except subprocess.TimeoutExpired:
        gateway.kill()
        gateway.wait()
        return True


def scan_or_alive(ownership):
    try:
        return ownership.scan()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ownership.alive()


async def settle(ownership):
    end = time.monotonic() + SETTLE
    while True:
        try:
            found = await asyncio.to_thread(ownership.scan)
        except (OSError, ValueError, subprocess.SubprocessError):
            found = None
        free = not port_open()
        if found == {} and free:
            return [], True
        if time.monotonic() > end:
            return None if found is None else sorted(pid for pid, _ in found), free
        await asyncio.sleep(0.1)


def terminate(ownership):
    """Signal every owned identity, revalidating each just before its signal."""
    found = {}
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
        found = scan_or_alive(ownership)
        for identity in found:
            signal_identity(identity, sig)
        end = time.monotonic() + wait
        while found and time.monotonic() < end:
            time.sleep(0.1)
            found = scan_or_alive(ownership)
        if not found:
            return []
    return sorted(pid for pid, _ in found)


def abort(gateway, sampler, ownership):
    """Bounded cleanup when a trial is interrupted; never raises."""
    for step in (
        lambda: gateway is not None and stop_gateway(gateway),
        lambda: sampler.stop(timeout=5),
        lambda: terminate(ownership),
    ):
        try:
            step()
        except Exception as error:
            print(f"trial cleanup step failed: {error!r}", file=sys.stderr)


def guard_evidence(lines):
    installed = Counter(line["installed"] for line in lines if "installed" in line)
    return dict(installed), sum("blocked" in line for line in lines)


def read_guard(log):
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line]


def reply_problems(replies, clients, warm_calls):
    seen = Counter((guest, call) for guest, call, _ in replies)
    planned = {
        (f"client{i:02d}", call)
        for i in range(1, clients + 1)
        for call in range(warm_calls + 1)
    }
    return {
        "missing": len(planned - seen.keys()),
        "duplicate": sum(count - 1 for count in seen.values() if count > 1),
        "mismatched": sum(
            (guest, call) not in planned or text != reply(guest, call)
            for guest, call, text in replies
        ),
    }


async def run_trial(mode, clients, trial, order, args):
    marker = f"bench-{uuid.uuid4().hex}"
    names = [f"client{i:02d}" for i in range(1, clients + 1)]
    expected = clients if mode == "direct" else 2
    gateway_start = None
    killed = False
    with (
        tempfile.TemporaryDirectory(prefix=f"{marker}-") as tmp,
        open(os.devnull, "w") as errors,
    ):
        log = Path(tmp) / "guard.log"
        fixture_args = [str(HERE / "fixture.py"), "--guard-log", str(log)]
        fixture_args += ["--trial", marker]
        records = [Client(name) for name in names]
        ownership = Ownership(marker, log)
        sampler = Sampler(ownership)
        cohort = Cohort(clients, sampler.take)
        gateway = None
        if mode == "direct":
            session_for = direct_sessions(fixture_args, errors)
        else:
            passes = {name: secrets.token_hex(32) for name in names}
            servers = {
                "bench": {
                    "command": sys.executable,
                    "args": fixture_args,
                    "clients": names,
                }
            }
            registry = Path(tmp) / "registry.json"
            registry.write_text(json.dumps(servers))
            env = {
                key: os.environ[key]
                for key in ("PATH", "HOME", "TMPDIR", "LANG")
                if key in os.environ
            }
            env.update({f"POOLHOUSE_{n.upper()}": p for n, p in passes.items()})
            session_for = pooled_sessions(passes)
        measured = False
        try:
            sampler.start()
            deadline = asyncio.get_running_loop().time() + args.timeout
            t0 = time.perf_counter()
            if mode == "pooled":
                try:
                    if port_open():
                        raise RuntimeError(f"{AUTHORITY} in use before launch")
                    launch = time.perf_counter()
                    gateway = subprocess.Popen(
                        [
                            sys.executable,
                            str(Path(__file__).resolve()),
                            "--gateway-shim",
                            str(registry),
                            str(log),
                        ],
                        env=env,
                        cwd=tmp,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=errors,
                    )
                    ownership.register(gateway.pid)
                    await wait_ready(gateway, revision(servers), deadline)
                    gateway_start = time.perf_counter() - launch
                except (OSError, RuntimeError, TimeoutError) as error:
                    for record in records:
                        record.error = f"gateway not ready: {error}"
            if not any(record.error for record in records):
                await asyncio.gather(
                    *(
                        visit(
                            record, session_for, t0, deadline, cohort, args.warm_calls
                        )
                        for record in records
                    )
                )
            elif cohort.unavailable is None:
                cohort.unavailable = "no client reached the barrier"
            if gateway is not None:
                killed = await asyncio.to_thread(stop_gateway, gateway)
            leftovers, port_free = await settle(ownership)
            sampler.stop()
            remaining = (
                [] if leftovers == [] else await asyncio.to_thread(terminate, ownership)
            )
            measured = True
        finally:
            if not measured:
                # Synchronous so a repeated cancel cannot skip it; bounded by
                # GATEWAY_STOP plus the terminate waits.
                abort(gateway, sampler, ownership)
        installed, blocked = guard_evidence(read_guard(log))
    wanted = {"fixture": clients} if mode == "direct" else {"gateway": 1, "fixture": 1}
    guard_ok = all(installed.get(role, 0) >= n for role, n in wanted.items())
    failures = [{"client": r.name, "error": r.error} for r in records if r.error]
    if not failures and cohort.processes != expected:
        seen = cohort.unavailable or f"saw {cohort.processes} processes"
        failures.append(
            {"client": None, "error": f"barrier {seen}, expected {expected}"}
        )
    if not guard_ok:
        failures.append({"client": None, "error": f"guard not installed: {installed}"})
    if leftovers != [] or not port_free:
        failures.append(
            {
                "client": None,
                "error": f"cleanup left processes {leftovers}, port free {port_free}",
            }
        )
    replies = [item for record in records for item in record.replies]
    return {
        "mode": mode,
        "clients": clients,
        "trial": trial,
        "order": order,
        "marker": marker,
        "processes": sampler.processes if sampler.snapshots else None,
        "peak_rss_mib": sampler.rss_kib / 1024 if sampler.snapshots else None,
        "snapshots": sampler.snapshots,
        "failed_snapshots": sampler.failed,
        "sampled_s": sampler.seconds,
        "owned_pids": sorted({pid for pid, _ in ownership.known}),
        "barrier": {
            "processes": cohort.processes,
            "expected": expected,
            "unavailable": cohort.unavailable,
        },
        "gateway_start_s": gateway_start,
        "cold_s": [r.cold for r in records if r.cold is not None],
        "warm_s": [sample for r in records for sample in r.warm],
        "attempts": clients,
        "calls_planned": clients * (args.warm_calls + 1),
        "calls_completed": len(replies),
        "failures": failures,
        "replies": reply_problems(replies, clients, args.warm_calls),
        "guard": {"installed": installed, "blocked": blocked, "ok": guard_ok},
        "cleanup": {
            "ok": leftovers == [] and port_free and not killed,
            "leftover_pids": leftovers,
            "remaining_after_terminate": remaining,
            "gateway_exit": None if gateway is None else gateway.returncode,
            "gateway_killed": killed,
            "port_free": port_free,
        },
    }


def mean(values):
    return statistics.fmean(values) if values else None


def stdev(values):
    return statistics.stdev(values) if len(values) >= 2 else None


def median(values):
    return statistics.median(values) if values else None


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def spread(values):
    values = [v for v in values if v is not None]
    return {
        "mean": mean(values),
        "stdev": stdev(values),
        "min": min(values, default=None),
        "max": max(values, default=None),
    }


def latency(trials, key):
    samples = [s for t in trials for s in t[key]]
    medians = [median(t[key]) for t in trials if t[key]]
    return {
        "median": median(samples),
        "p95": percentile(samples, 0.95),
        "stdev_of_trial_medians": stdev(medians),
    }


def summarize(trials):
    groups = {}
    for t in trials:
        groups.setdefault(str(t["clients"]), {}).setdefault(t["mode"], []).append(t)
    return {
        size: {
            mode: {
                "trials": len(group),
                "attempts": sum(t["attempts"] for t in group),
                "cold_samples": sum(len(t["cold_s"]) for t in group),
                "warm_samples": sum(len(t["warm_s"]) for t in group),
                "failures": sum(len(t["failures"]) for t in group),
                "peak_rss_mib": spread([t["peak_rss_mib"] for t in group]),
                "processes": spread([t["processes"] for t in group]),
                "gateway_start_s": spread([t["gateway_start_s"] for t in group]),
                "cold_s": latency(group, "cold_s"),
                "warm_s": latency(group, "warm_s"),
            }
            for mode, group in modes.items()
        }
        for size, modes in groups.items()
    }


def metric(trial, name):
    if name in ("peak_rss_mib", "processes"):
        # A trial whose cohort never reached the snapshot with the expected
        # process count did not run the workload; its raw peaks stay on the
        # trial for diagnosis but give no resource comparison sample.
        seen = (trial.get("barrier") or {}).get("processes")
        if seen is None or seen != trial["barrier"]["expected"]:
            return None
        return trial[name]
    if name == "cold_median_s":
        return median(trial["cold_s"])
    if name == "warm_median_s":
        return median(trial["warm_s"])
    return trial[name]


def verdict(direct, pooled):
    direct = [v for v in direct if v is not None]
    pooled = [v for v in pooled if v is not None]
    base, other = mean(direct), mean(pooled)
    difference = None if base is None or other is None else other - base
    result = {
        "direct_mean": base,
        "pooled_mean": other,
        "direct_stdev": stdev(direct),
        "pooled_stdev": stdev(pooled),
        "difference": difference,
        "relative_change": difference / base
        if difference is not None and base
        else None,
        "verdict": "neutral",
        "reason": None,
    }
    if len(direct) < 2 or len(pooled) < 2:
        result["reason"] = "insufficient trials"
    elif abs(difference) <= 2 * max(result["direct_stdev"], result["pooled_stdev"]):
        result["reason"] = "within variance"
    elif abs(difference) <= 0.05 * abs(base):
        result["reason"] = "within 5% of direct"
    else:
        result["verdict"] = "improvement" if difference < 0 else "regression"
    return result


def compare(trials):
    sizes = sorted({t["clients"] for t in trials})
    return {
        str(size): {
            name: verdict(
                *(
                    [
                        metric(t, name)
                        for t in trials
                        if t["clients"] == size and t["mode"] == mode
                    ]
                    for mode in MODES
                )
            )
            for name in METRICS
        }
        for size in sizes
    }


def versions():
    def git(*command):
        try:
            done = subprocess.run(
                ["git", "-C", str(ROOT), *command], capture_output=True, text=True
            )
        except OSError:
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    status = git("status", "--porcelain")
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "packages": {
            name: metadata.version(name)
            for name in ("mcp", "mcp-proxy", "uvicorn", "httpx", "anyio")
        },
        "poolhouse": tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
            "version"
        ],
        "git_commit": git("rev-parse", "HEAD"),
        "git_dirty": None if status is None else bool(status),
    }


def counts(text):
    values = list(dict.fromkeys(int(v) for v in text.split(",")))
    if not all(1 <= v <= 99 for v in values):
        raise argparse.ArgumentTypeError("client counts must be from 1 to 99")
    return values


def positive(kind):
    def check(text):
        value = kind(text)
        if not math.isfinite(value):
            raise argparse.ArgumentTypeError("must be a finite number")
        if value < 1:
            raise argparse.ArgumentTypeError("must be at least 1")
        return value

    return check


def arguments(argv):
    parser = argparse.ArgumentParser(
        description="Compare direct stdio launches with one pooled gateway."
    )
    parser.add_argument("--clients", type=counts, default=[1, 5, 10])
    parser.add_argument("--trials", type=positive(int), default=5)
    parser.add_argument("--warm-calls", type=positive(int), default=10)
    parser.add_argument(
        "--timeout", type=positive(float), default=60, help="seconds per trial"
    )
    parser.add_argument("--output", type=Path)
    return parser.parse_args(argv)


def schedule(sizes, trials):
    plan = []
    for index, size in enumerate(sizes):
        for trial in range(1, trials + 1):
            modes = MODES if (index + trial) % 2 else MODES[::-1]
            plan.extend((mode, size, trial) for mode in modes)
    return plan


def table(comparison, summary, checks):
    lines = [
        "Pooled minus direct, lower is better.",
        f"{'clients':>7}  {'metric':<14} {'direct':>10} {'pooled':>10} {'change':>9}  verdict",
    ]
    for size, metrics in comparison.items():
        for name, result in metrics.items():
            values = [result["direct_mean"], result["pooled_mean"]]
            shown = [f"{v:10.4f}" if v is not None else f"{'-':>10}" for v in values]
            change = result["relative_change"]
            change = f"{change:+9.1%}" if change is not None else f"{'-':>9}"
            label = result["verdict"]
            if result["reason"]:
                label += f" ({result['reason']})"
            lines.append(
                f"{size:>7}  {name:<14} {shown[0]} {shown[1]} {change}  {label}"
            )
    lines.append("")
    lines.append(
        f"{'clients':>7}  {'mode':<7} {'trials':>6} {'cold':>5} {'warm':>5} {'failures':>8}"
    )
    for size, modes in summary.items():
        for mode, group in sorted(modes.items()):
            lines.append(
                f"{size:>7}  {mode:<7} {group['trials']:>6} {group['cold_samples']:>5} "
                f"{group['warm_samples']:>5} {group['failures']:>8}"
            )
    lines.append("")
    lines.append(" ".join(f"{k}={json.dumps(v)}" for k, v in checks.items()))
    return "\n".join(lines)


async def benchmark(args):
    plan = schedule(args.clients, args.trials)
    trials = []
    for order, (mode, size, trial) in enumerate(plan, 1):
        print(
            f"[{order}/{len(plan)}] {mode} clients={size} trial={trial}",
            file=sys.stderr,
        )
        trials.append(await run_trial(mode, size, trial, order, args))
    return trials


def main(argv):
    args = arguments(argv)
    if port_open():
        print(
            f"{AUTHORITY} already accepts connections. Stop that service first: "
            "this benchmark never measures a running gateway.",
            file=sys.stderr,
        )
        return 2
    started = datetime.now(UTC)
    with tempfile.TemporaryDirectory(prefix="poolhouse-runner-") as tmp:
        runner_log = Path(tmp) / "guard.log"
        guard(runner_log, "runner")
        trials = asyncio.run(benchmark(args))
        runner_installed, runner_blocked = guard_evidence(read_guard(runner_log))
    problems = Counter()
    for t in trials:
        problems.update(t["replies"])
    summary = summarize(trials)
    comparison = compare(trials)
    checks = {
        "responses_equal": not any(problems.values())
        and {(t["clients"], t["mode"]) for t in trials}
        == {(size, mode) for size in args.clients for mode in MODES},
        "reply_problems": dict(problems),
        "cleanup_ok": all(t["cleanup"]["ok"] for t in trials),
        "live_provider_calls": runner_blocked
        + sum(t["guard"]["blocked"] for t in trials),
        "guards_installed": bool(runner_installed)
        and all(t["guard"]["ok"] for t in trials),
        "failures": sum(len(t["failures"]) for t in trials),
    }
    result = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": started.isoformat().replace("+00:00", "Z"),
        "versions": versions(),
        "methodology": METHODOLOGY,
        "parameters": {
            "clients": args.clients,
            "trials": args.trials,
            "warm_calls": args.warm_calls,
            "trial_timeout_s": args.timeout,
            "sample_interval_s": SAMPLE_INTERVAL,
            "health_interval_s": HEALTH_INTERVAL,
            "authority": AUTHORITY,
        },
        "trials": trials,
        "summary": summary,
        "comparison": comparison,
        "checks": checks,
    }
    output = args.output or HERE / "results" / f"{started:%Y%m%dT%H%M%SZ}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n")
    print(table(comparison, summary, checks))
    print(f"\nResults: {output}")
    passed = (
        checks["responses_equal"]
        and checks["cleanup_ok"]
        and checks["guards_installed"]
        and not checks["live_provider_calls"]
        and not checks["failures"]
    )
    return 0 if passed else 1


def shim(registry, log):
    guard(log, "gateway")
    sys.path.insert(0, str(ROOT))
    sys.argv = [str(ROOT / "poolhouse.py"), "serve", registry]
    runpy.run_path(str(ROOT / "poolhouse.py"), run_name="__main__")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--gateway-shim"] and len(sys.argv) == 4:
        shim(sys.argv[2], sys.argv[3])
    else:
        logging.disable(logging.WARNING)
        sys.exit(main(sys.argv[1:]))
