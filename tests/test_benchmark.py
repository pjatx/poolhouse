import asyncio
import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tracemalloc
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BENCH = Path(__file__).resolve().parents[1] / "examples/benchmark"
sys.path.insert(0, str(BENCH))

import fixture  # noqa: E402
import run as bench  # noqa: E402

MARKER = "bench-0123456789abcdef0123456789abcdef"
T = "Thu Dec 17 12:00:00 2026"
PS = f"""\
  100     1  50000 S {T}     /venv/bin/python examples/benchmark/run.py
  200   100  20000 S {T}     /venv/bin/python fixture.py --guard-log /tmp/{MARKER}-x/guard.log --trial {MARKER}
  300   100  60000 S {T}     /venv/bin/python run.py --gateway-shim /tmp/{MARKER}-x/registry.json /tmp/{MARKER}-x/guard.log
  301   300  21000 S {T}     /venv/bin/python fixture.py --trial {MARKER}
  302   301   1000 S {T}     /bin/sh -c helper
  400     1  22000 S Thu Dec  3 06:59:12 2026     /venv/bin/python fixture.py --trial {MARKER}
  500   100    900 S {T}     ps -ww -A -o pid=,ppid=,rss=,stat=,lstart=,args=
  600   100  23000 S {T}     /venv/bin/python fixture.py --trial bench-ffffffffffffffffffffffffffffffff
  700     1    400 S {T}
  900   100      0 Z    {T}     <defunct>
"""


def pids(found):
    return sorted(pid for pid, _ in found)


class TestFixture(unittest.TestCase):
    def test_reply_is_deterministic(self):
        self.assertEqual(fixture.reply("client01", 0), "client01 0 7a30d47336674c0c")
        self.assertEqual(fixture.reply("client02", 3), fixture.reply("client02", 3))
        self.assertNotEqual(fixture.reply("client02", 3), fixture.reply("client02", 4))

    def test_guard_blocks_remote_and_allows_loopback(self):
        code = textwrap.dedent(
            """
            import socket, sys
            sys.path.insert(0, sys.argv[1])
            import fixture
            fixture.guard(sys.argv[2], "test")
            results = []
            for target in (("192.0.2.1", 9), ("example.invalid", 9)):
                try:
                    socket.create_connection(target, timeout=1)
                    results.append("open")
                except PermissionError:
                    results.append("blocked")
            raw = socket.socket()
            raw.settimeout(1)
            try:
                raw.connect(("192.0.2.1", 9))
                results.append("open")
            except PermissionError:
                results.append("blocked")
            finally:
                raw.close()
            with socket.socket() as server:
                server.bind(("127.0.0.1", 0))
                server.listen()
                with socket.create_connection(server.getsockname(), timeout=1):
                    results.append("loopback")
            socket.getaddrinfo("localhost", 80)
            print(" ".join(results))
            """
        )
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "guard.log"
            done = subprocess.run(
                [sys.executable, "-c", code, str(BENCH), str(log)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.split(), ["blocked"] * 3 + ["loopback"])
            lines = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(lines[0]["installed"], "test")
        self.assertEqual(len([line for line in lines if "blocked" in line]), 3)
        self.assertEqual(bench.guard_evidence(lines), ({"test": 1}, 3))


class TestProcesses(unittest.TestCase):
    def test_counts_marker_processes_and_descendants(self):
        rows = bench.parse(PS)
        self.assertEqual(len(rows), 9)  # the zombie row is dropped
        self.assertEqual(rows[5][3], "Thu Dec 3 06:59:12 2026")
        owned = bench.owned(rows, MARKER)
        self.assertEqual(pids(owned), [200, 300, 301, 302, 400])
        self.assertIn((302, T), owned)
        self.assertEqual(sum(owned.values()), 124000)

    def test_ignores_sampler_and_other_trials(self):
        owned = pids(bench.owned(bench.parse(PS), MARKER))
        self.assertNotIn(500, owned)
        self.assertNotIn(600, owned)
        self.assertNotIn(100, owned)

    def test_registry_keeps_identities_across_snapshots(self):
        ownership = bench.Ownership(MARKER)
        self.assertIn(302, pids(ownership.update(bench.parse(PS))))
        # The fixture exits; its helper is reparented and has no marker anywhere.
        orphan = f"  302     1   1000 S {T}     /bin/sh -c helper\n"
        self.assertEqual(pids(ownership.update(bench.parse(orphan))), [302])
        # Its PID is reused by an unrelated process with another start time.
        reused = "  302     1   1000 S Thu Dec 17 12:05:00 2026     /bin/sh -c other\n"
        self.assertEqual(ownership.update(bench.parse(reused)), {})
        self.assertIn((302, T), ownership.known)
        self.assertNotIn((302, "Thu Dec 17 12:05:00 2026"), ownership.known)

    def test_guard_log_registers_exact_identity_between_scans(self):
        row = bench.parse(f"  800     1   5000 S {T}     /venv/bin/python fixture.py\n")
        ownership = bench.Ownership(MARKER)
        line = {"installed": "fixture", "pid": 800, "start": T}
        # The launch exited before any scan saw it; it is still registered.
        self.assertEqual(ownership.update([], [line]), {})
        self.assertIn((800, T), ownership.known)
        self.assertEqual(pids(ownership.update(row)), [800])
        # A line without an exact start never claims a process.
        timed = {"installed": "fixture", "pid": 800, "at": 0.0}
        self.assertEqual(bench.Ownership(MARKER).update(row, [timed]), {})

    def test_stale_guard_line_never_reclaims_a_reused_pid(self):
        old, new = "Thu Dec 17 12:00:00 2026", "Thu Dec 17 12:00:01 2026"
        replacement = f"  4242     1   8192 S {new}     sleep 30\n"
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "guard.log"
            line = {"installed": "fixture", "pid": 4242, "start": old}
            log.write_text(json.dumps(line) + "\n")
            ownership = bench.Ownership(MARKER, log)
            first = f"  4242     1   8192 S {old}     fixture.py --trial {MARKER}\n"
            self.assertEqual(pids(ownership.update(bench.parse(first))), [4242])
            with (
                patch.object(bench, "ps", return_value=replacement),
                patch.object(bench, "start_time", return_value=new),
                patch.object(bench.os, "kill") as kill,
            ):
                self.assertEqual(ownership.scan(), {})
                self.assertNotIn((4242, new), ownership.known)
                self.assertEqual(bench.terminate(ownership), ([], []))
                self.assertEqual(ownership.alive(), {})
            kill.assert_not_called()

    def test_direct_fixture_launch_is_registered_from_guard_log(self):
        async def probe(log):
            # Another marker, so only the guard log can identify the fixture.
            ownership = bench.Ownership("bench-other", log)
            args = [str(BENCH / "fixture.py"), "--guard-log", str(log)]
            args += ["--trial", MARKER]
            with open(os.devnull, "w") as errors:
                async with bench.direct_sessions(args, errors)("client01") as client:
                    await client.initialize()
                    row = json.loads(log.read_text().splitlines()[0])
                    live = bench.start_time(row["pid"])
                    # No process scan: the guard line alone registers it.
                    ownership.adopt()
            return row, live, ownership.known

        with tempfile.TemporaryDirectory() as tmp:
            row, live, known = asyncio.run(probe(Path(tmp) / "guard.log"))
        self.assertEqual(row["installed"], "fixture")
        self.assertIsNotNone(row["start"])
        self.assertEqual(row["start"], live)
        self.assertEqual(known, {(row["pid"], row["start"])})

    def test_terminate_never_signals_a_reused_pid(self):
        child = subprocess.Popen(["sleep", "30"])
        try:
            ownership = bench.Ownership(MARKER)
            stale = (child.pid, "Mon Jan 1 00:00:00 2001")
            ownership.known.add(stale)
            self.assertFalse(bench.signal_identity(stale, signal.SIGTERM))
            self.assertEqual(bench.terminate(ownership), ([], []))
            self.assertIsNone(child.poll())
            ownership.register(child.pid)
            self.assertEqual(bench.terminate(ownership), ([], []))
            self.assertEqual(child.wait(5), -signal.SIGTERM)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


    def test_identity_lookups_ignore_the_caller_time_zone(self):
        # Review item: the same time zone for every process identity lookup.
        child = subprocess.Popen(["sleep", "30"])
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import fixture; "
            "print(fixture.process_start(int(sys.argv[2])))"
        )
        try:
            starts = set()
            for zone in ("JST-9", "EST5EDT", None):
                env = {k: v for k, v in os.environ.items() if k != "TZ"}
                if zone:
                    env["TZ"] = zone
                # The fixture's guard line, as a stdio or gateway launch writes it.
                done = subprocess.run(
                    [sys.executable, "-c", code, str(BENCH), str(child.pid)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=True,
                )
                starts.add(done.stdout.strip())
                with patch.dict(os.environ, env, clear=True):
                    starts.add(bench.start_time(child.pid))
                    rows = bench.parse(bench.ps(*bench.PS))
                    starts.add(next(r[3] for r in rows if r[0] == child.pid))
            self.assertEqual(len(starts), 1, starts)
            self.assertIsInstance(starts.pop(), str)
        finally:
            child.kill()
            child.wait()

    def test_launch_without_start_identity_is_reported(self):
        # Review item: report fixture launches that could not be registered.
        lines = [
            {"installed": "fixture", "pid": 801, "start": None},
            {"installed": "fixture", "pid": 802, "start": T},
            {"installed": "gateway", "pid": 803, "start": None},
            {"blocked": "socket.connect", "target": "x", "role": "fixture"},
        ]
        ownership = bench.Ownership(MARKER)
        # A scan saw 803 through its marker, so that launch is accounted for.
        shim = f"  803     1   5000 S {T}     python run.py /tmp/{MARKER}-x/r.json\n"
        ownership.update(bench.parse(shim), lines)
        self.assertEqual(
            bench.unregistered_launches(lines, ownership.seen), [("fixture", 801)]
        )
        # A launch without a start is never adopted by pid alone.
        self.assertNotIn(801, pids(ownership.known))
        self.assertEqual(bench.guard_evidence(lines), ({"fixture": 2, "gateway": 1}, 1))

    def test_failed_lookup_is_not_a_confirmed_exit(self):
        # Review item: keep failed process lookups distinct from confirmed exits.
        child = subprocess.Popen(["sleep", "30"])
        ps_fails = patch.object(
            fixture.subprocess, "run", side_effect=subprocess.TimeoutExpired("ps", 5)
        )
        ownership = bench.Ownership(MARKER)
        try:
            start = bench.start_time(child.pid)
            self.assertIsInstance(start, str)
            with ps_fails:
                self.assertIs(bench.start_time(child.pid), bench.UNKNOWN)
            ownership.known.add((child.pid, start))
            with (
                patch.object(
                    bench, "ps", side_effect=subprocess.TimeoutExpired("ps", 5)
                ),
                patch.object(bench, "start_time", return_value=bench.UNKNOWN),
                patch.object(bench.os, "kill") as kill,
            ):
                self.assertEqual(ownership.alive(), {(child.pid, start): None})
                self.assertEqual(
                    bench.terminate(ownership, budget=0.5), ([child.pid], [child.pid])
                )
            kill.assert_not_called()
            self.assertIsNone(child.poll())
        finally:
            child.kill()
            child.wait()
        # Once the kernel confirms the exit, the identity clears even if ps fails.
        with ps_fails:
            self.assertIsNone(bench.start_time(child.pid))
        with patch.object(bench, "ps", side_effect=OSError("no ps")):
            self.assertEqual(bench.terminate(ownership), ([], []))

    def test_slow_term_scan_preserves_kill_reserve(self):
        owner = bench.Ownership(MARKER)
        clock = [0.0]
        def advance(dt):
            clock[0] += dt
        def scan(timeout):
            if clock[0] >= 7:
                return {} if kill.called else {(12, T): 1}
            advance(timeout)
            return {(12, T): 1}
        def send(identity, sig, timeout):
            if sig == signal.SIGKILL:
                kill(identity, timeout)
        with (
            patch.object(bench.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(bench.time, "sleep", side_effect=advance),
            patch.object(owner, "scan", side_effect=scan),
            patch.object(bench, "signal_identity", side_effect=send),
            patch.object(bench.os, "kill") as kill,
        ):
            self.assertEqual(bench.terminate(owner), ([], []))
        kill.assert_called_once_with((12, T), 3.0)

    def test_retry_newly_verified_fixture_in_final_phase(self):
        clock = [0.0]
        identity = (12, T)
        def advance(dt):
            clock[0] += dt

        def scan(owner, end):
            if clock[0] < 7.05:
                return {identity: None}
            return {} if clock[0] >= 7.5 else {identity: 1}

        # The first recheck after recovery is inconclusive. Once verified,
        # send exactly one KILL even if the fixture appears on later scans.
        with (
            patch.object(bench.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(bench.time, "sleep", side_effect=advance),
            patch.object(bench, "scan_or_alive", side_effect=scan),
            patch.object(bench, "start_time", side_effect=[bench.UNKNOWN, T]),
            patch.object(bench.os, "kill") as kill,
        ):
            self.assertEqual(bench.terminate(bench.Ownership(MARKER)), ([], []))
        kill.assert_called_once_with(12, signal.SIGKILL)
        self.assertLess(clock[0], 10)

    def test_terminate_budget_covers_inspection(self):
        # Review item: include process inspection in the cleanup budget.
        ownership = bench.Ownership(MARKER)
        ownership.known.update((pid, T) for pid in (11, 12, 13))
        timeouts = []

        def slow_lookup(pid, timeout=bench.PS_TIMEOUT):
            timeouts.append(timeout)
            time.sleep(min(timeout, 0.4))
            return bench.UNKNOWN

        with (
            patch.object(bench, "ps", side_effect=subprocess.TimeoutExpired("ps", 5)),
            patch.object(bench, "start_time", slow_lookup),
            patch.object(bench.os, "kill") as kill,
        ):
            began = time.monotonic()
            result = bench.terminate(ownership, budget=1.0)
            elapsed = time.monotonic() - began
        self.assertLess(elapsed, 1.5)
        self.assertTrue(timeouts and all(t <= 1.0 for t in timeouts), timeouts)
        # Nothing is claimed gone and nothing unverified is signalled.
        self.assertEqual(result, ([11, 12, 13], [11, 12, 13]))
        kill.assert_not_called()


def text_item(text):
    return SimpleNamespace(type="text", text=text)


class Session:
    async def initialize(self):
        pass

    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(name="lookup")])

    async def call_tool(self, _, data):
        text = bench.reply(**data)
        return SimpleNamespace(isError=False, content=[text_item(text)])


class TestSampler(unittest.TestCase):
    def test_scan_finishing_after_stop_does_not_move_peaks(self):
        # Review item: late barrier scans can update peaks after sampling stops.
        entered, release = threading.Event(), threading.Event()
        found = {(1, T): 4096, (2, T): 4096}

        class Slow:
            def scan(self):
                entered.set()
                release.wait(5)
                return found

        sampler = bench.Sampler(Slow())
        returned = []
        worker = threading.Thread(target=lambda: returned.append(sampler.take()))
        worker.start()
        self.assertTrue(entered.wait(5))
        sampler.stop()
        release.set()
        worker.join(5)
        self.assertEqual(returned, [found])  # the barrier still gets its count
        self.assertEqual((sampler.snapshots, sampler.processes, sampler.rss_kib), (0, 0, 0))
        open_window = bench.Sampler(Slow())
        open_window.take()
        self.assertEqual((open_window.snapshots, open_window.processes), (1, 2))


class TestCohort(unittest.TestCase):
    def run_cohort(self, fail_first):
        finish = threading.Event()

        async def probe():
            failed = asyncio.Event()

            @contextlib.asynccontextmanager
            async def session(name):
                if fail_first and name == "client01":
                    failed.set()
                    raise OSError("fixture launch failed")
                if fail_first:
                    await failed.wait()
                yield Session()

            def sample():
                finish.wait(2)
                return {(123, T): 10}

            loop = asyncio.get_running_loop()
            cohort = bench.Cohort(2, sample)
            clients = [bench.Client("client01"), bench.Client("client02")]
            deadline = loop.time() + 0.2
            tasks = [
                asyncio.create_task(
                    bench.visit(c, session, time.perf_counter(), deadline, cohort, 1)
                )
                for c in clients
            ]
            done, _ = await asyncio.wait(tasks, timeout=1)
            for task in tasks:
                task.cancel()
            return len(done), cohort, clients

        try:
            return asyncio.run(probe())
        finally:
            finish.set()

    def test_failed_client_does_not_wait_at_barrier(self):
        done, cohort, clients = self.run_cohort(fail_first=True)
        self.assertEqual(done, 2)
        self.assertTrue(cohort.released.is_set())
        self.assertIn("failed before the barrier", cohort.unavailable)
        self.assertIn("fixture launch failed", clients[0].error)

    def test_snapshot_past_deadline_releases_every_client(self):
        done, cohort, clients = self.run_cohort(fail_first=False)
        self.assertEqual(done, 2)
        self.assertIsNone(cohort.processes)
        self.assertIn("snapshot interrupted", cohort.unavailable)
        self.assertTrue(all(c.error.startswith("TimeoutError") for c in clients))


class TestTrialCleanup(unittest.TestCase):
    def run_pooled(self, wait_ready, session_for, port_open, cancel_on):
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        real_popen = subprocess.Popen

        def gateway_popen(command, **kwargs):
            if "--gateway-shim" in command:
                return child
            return real_popen(command, **kwargs)

        async def probe():
            with (
                patch.object(bench, "port_open", port_open),
                patch.object(bench, "wait_ready", wait_ready),
                patch.object(bench, "pooled_sessions", lambda *_: session_for),
                patch.object(bench.subprocess, "Popen", gateway_popen),
            ):
                args = SimpleNamespace(timeout=20, warm_calls=1)
                task = asyncio.create_task(bench.run_trial("pooled", 1, 1, 1, args))
                if cancel_on is None:
                    return await task
                await asyncio.wait_for(cancel_on.wait(), 10)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                return None

        try:
            return asyncio.run(probe()), child.poll()
        finally:
            if child.poll() is None:
                child.kill()
            child.stdin.close()
            child.wait(5)

    def test_cancel_during_readiness_stops_gateway(self):
        ready = asyncio.Event()

        async def wait_ready(*args):
            ready.set()
            await asyncio.Future()

        _, status = self.run_pooled(wait_ready, None, lambda *_: False, ready)
        self.assertIsNotNone(status)

    def test_cancel_during_clients_stops_gateway(self):
        started = asyncio.Event()

        async def wait_ready(*args):
            pass

        @contextlib.asynccontextmanager
        async def session_for(name):
            started.set()
            await asyncio.Future()
            yield

        _, status = self.run_pooled(wait_ready, session_for, lambda *_: False, started)
        self.assertIsNotNone(status)

    def test_gateway_start_excludes_port_probe(self):
        now = [1000.0]
        clock = SimpleNamespace(
            perf_counter=lambda: now[0], monotonic=time.monotonic, sleep=time.sleep
        )

        def slow_port_open(*_):
            now[0] += 5.0
            return False

        async def wait_ready(*args):
            now[0] += 0.25

        @contextlib.asynccontextmanager
        async def session_for(name):
            raise OSError("no session")
            yield

        with patch.object(bench, "time", clock):
            result, _ = self.run_pooled(wait_ready, session_for, slow_port_open, None)
        self.assertEqual(result["gateway_start_s"], 0.25)
        self.assertEqual(result["barrier"]["unavailable"].split()[0], "1")


HEALTH = {"service": "poolhouse", "registry": "rev", "servers": {"bench": {"state": "up"}}}


class TestReadiness(unittest.TestCase):
    def serve_health(self, body, delay=0.0):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(delay)
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"127.0.0.1:{server.server_address[1]}"

    def wait(self, authority, budget, instance=None):
        gateway = SimpleNamespace(poll=lambda: None, returncode=None)

        async def probe():
            loop = asyncio.get_running_loop()
            began = loop.time()
            try:
                await bench.wait_ready(
                    gateway, "rev", began + budget, authority, instance
                )
                return "ready", loop.time() - began
            except TimeoutError:
                return "timeout", loop.time() - began

        return asyncio.run(probe())

    def test_timely_matching_reply_starts_clients(self):
        self.assertEqual(self.wait(self.serve_health(HEALTH), 5)[0], "ready")

    def test_deadline_bounds_the_health_request(self):
        # Review item: apply the trial deadline to the health request itself.
        # The reply matches but lands after the deadline; it must not count.
        authority = self.serve_health(HEALTH, delay=1.0)
        outcome, elapsed = self.wait(authority, 0.3)
        self.assertEqual(outcome, "timeout")
        self.assertLess(elapsed, 0.8)

    def test_health_must_name_the_selected_instance(self):
        named = self.serve_health({**HEALTH, "instance": "bench"})
        self.assertEqual(self.wait(named, 5, instance="bench")[0], "ready")
        self.assertEqual(self.wait(named, 0.3)[0], "timeout")


def trial(mode, rss, processes, cold, warm, clients=2):
    return {
        "mode": mode,
        "clients": clients,
        "peak_rss_mib": rss,
        "processes": processes,
        "cold_s": cold,
        "warm_s": warm,
        "gateway_start_s": 0.5 if mode == "pooled" else None,
        "barrier": {"processes": processes, "expected": processes},
        "attempts": clients,
        "calls_planned": clients + len(warm),
        "failures": [],
    }


class TestStatistics(unittest.TestCase):
    def test_summary(self):
        trials = [
            trial("direct", 10.0, 2, [1.0, 3.0], [0.1, 0.2, 0.3]),
            trial("direct", 14.0, 2, [2.0, 4.0], [0.2, 0.4]),
            trial("pooled", 20.0, 2, [5.0, 5.0], [0.1]),
        ]
        summary = bench.summarize(trials)
        direct = summary["2"]["direct"]
        self.assertEqual(direct["trials"], 2)
        self.assertEqual(direct["cold_samples"], 4)
        self.assertEqual(direct["warm_samples"], 5)
        self.assertEqual(direct["failures"], 0)
        self.assertEqual(direct["peak_rss_mib"]["mean"], 12.0)
        self.assertAlmostEqual(direct["peak_rss_mib"]["stdev"], 2.8284271, places=6)
        self.assertEqual(direct["peak_rss_mib"]["min"], 10.0)
        self.assertEqual(direct["cold_s"]["median"], 2.5)
        self.assertAlmostEqual(direct["cold_s"]["p95"], 3.85)
        self.assertAlmostEqual(direct["cold_s"]["stdev_of_trial_medians"], 0.7071068)
        pooled = summary["2"]["pooled"]
        self.assertIsNone(pooled["peak_rss_mib"]["stdev"])
        self.assertEqual(pooled["gateway_start_s"]["mean"], 0.5)

    def test_improvement_and_regression(self):
        down = bench.verdict([100.0, 102.0, 98.0], [50.0, 51.0, 49.0])
        self.assertEqual(down["verdict"], "improvement")
        self.assertEqual(down["difference"], -50.0)
        self.assertEqual(down["relative_change"], -0.5)
        up = bench.verdict([1, 1, 1], [2, 2, 2])
        self.assertEqual(up["verdict"], "regression")
        self.assertEqual(up["relative_change"], 1.0)

    def test_neutral_by_variance(self):
        result = bench.verdict([1.0, 2.0, 3.0], [2.0, 3.0, 4.0])
        self.assertEqual(result["verdict"], "neutral")
        self.assertEqual(result["reason"], "within variance")

    def test_neutral_by_threshold(self):
        result = bench.verdict([100.0, 100.0], [104.0, 104.0])
        self.assertEqual(result["verdict"], "neutral")
        self.assertEqual(result["reason"], "within 5% of direct")

    def test_insufficient_trials(self):
        result = bench.verdict([1.0], [5.0])
        self.assertEqual(result["verdict"], "neutral")
        self.assertEqual(result["reason"], "insufficient trials")
        result = bench.verdict([1.0, None], [5.0, 6.0])
        self.assertEqual(result["reason"], "insufficient trials")

    def test_zero_direct_mean_has_no_relative_change(self):
        result = bench.verdict([0, 0], [1, 1])
        self.assertIsNone(result["relative_change"])
        self.assertEqual(result["verdict"], "regression")

    def test_unregistered_launch_excludes_a_matching_barrier(self):
        sample = trial("pooled", 5.0, 2, [1.0], [0.1])
        sample["unregistered_launches"] = [("fixture", 42)]
        for field in ("peak_rss_mib", "processes"):
            self.assertIsNone(bench.metric(sample, field))
        self.assertEqual(sample["peak_rss_mib"], 5.0)

    def test_resource_verdicts_skip_trials_without_workload(self):
        direct = [trial("direct", 100.0, 2, [1.0], [0.1]) for _ in range(2)]
        failed = [trial("pooled", 5.0, 1, [], []) for _ in range(2)]
        for t in failed:
            t["barrier"] = {"processes": None, "expected": 2}
        comparison = bench.compare(direct + failed)["2"]
        for name in ("peak_rss_mib", "processes"):
            self.assertEqual(comparison[name]["verdict"], "neutral")
            self.assertEqual(comparison[name]["reason"], "insufficient trials")
            self.assertIsNone(comparison[name]["pooled_mean"])
        self.assertEqual(
            bench.summarize(failed)["2"]["pooled"]["peak_rss_mib"]["mean"], 5.0
        )
        ran = [trial("pooled", 50.0, 2, [1.0], [0.1]) for _ in range(2)]
        comparison = bench.compare(direct + ran)["2"]
        self.assertEqual(comparison["peak_rss_mib"]["verdict"], "improvement")
        self.assertEqual(comparison["peak_rss_mib"]["pooled_mean"], 50.0)


    def test_latency_verdicts_need_the_whole_workload(self):
        # Review item: exclude incomplete workloads from latency verdicts.
        direct = [trial("direct", 100.0, 2, [1.0, 1.0], [0.5] * 4) for _ in range(2)]
        partial = [trial("pooled", 50.0, 2, [0.2, 0.2], [0.01]) for _ in range(2)]
        for t in partial:
            t["calls_planned"] = 6  # 2 clients x (1 cold + 2 warm); 1 warm ran
        comparison = bench.compare(direct + partial)["2"]
        self.assertEqual(comparison["warm_median_s"]["reason"], "insufficient trials")
        self.assertIsNone(comparison["warm_median_s"]["pooled_mean"])
        # Its cold samples are complete, so cold still compares.
        self.assertEqual(comparison["cold_median_s"]["verdict"], "improvement")
        no_cold = [trial("pooled", 50.0, 2, [0.2], [0.4] * 4) for _ in range(2)]
        for t in no_cold:
            t["calls_planned"] = 6
        comparison = bench.compare(direct + no_cold)["2"]
        self.assertEqual(comparison["cold_median_s"]["reason"], "insufficient trials")
        self.assertEqual(comparison["warm_median_s"]["verdict"], "improvement")
        self.assertEqual(comparison["warm_median_s"]["pooled_mean"], 0.4)
        # Partial samples stay in the diagnostic summary.
        self.assertEqual(bench.summarize(partial)["2"]["pooled"]["warm_samples"], 2)


class TestReplies(unittest.TestCase):
    def test_reports_missing_duplicate_and_mismatched(self):
        replies = [
            ("client01", 0, fixture.reply("client01", 0)),
            ("client01", 1, fixture.reply("client01", 1)),
            ("client01", 1, fixture.reply("client01", 1)),
            ("client02", 0, "client02 0 wrong"),
        ]
        problems = bench.reply_problems(replies, clients=2, warm_calls=1)
        self.assertEqual(problems, {"missing": 1, "duplicate": 1, "mismatched": 1})
        exact = [
            (g, c, fixture.reply(g, c))
            for g in ("client01", "client02")
            for c in (0, 1)
        ]
        self.assertEqual(
            bench.reply_problems(exact, clients=2, warm_calls=1),
            {"missing": 0, "duplicate": 0, "mismatched": 0},
        )


    def test_large_plan_is_never_built(self):
        # Review item: count missing replies without building the full call plan.
        replies = [("client01", c, fixture.reply("client01", c)) for c in range(3)]
        replies += [("client09", 0, "x"), ("client01", -1, "y")]
        tracemalloc.start()
        try:
            problems = bench.reply_problems(replies, clients=1, warm_calls=10**6)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(
            problems, {"missing": 10**6 + 1 - 3, "duplicate": 0, "mismatched": 2}
        )
        self.assertLess(peak, 1 << 20)

    def visit(self, content, is_error=False):
        class Odd(Session):
            async def call_tool(self, _, data):
                return SimpleNamespace(isError=is_error, content=content(data))

        @contextlib.asynccontextmanager
        async def session(name):
            yield Odd()

        client = bench.Client("client01")

        async def probe():
            deadline = asyncio.get_running_loop().time() + 5
            cohort = bench.Cohort(1, lambda: {})
            await bench.visit(client, session, time.perf_counter(), deadline, cohort, 1)

        asyncio.run(probe())
        return client, bench.reply_problems(client.replies, clients=1, warm_calls=1)

    def test_only_exactly_one_text_item_is_a_reply(self):
        # Review item: validate the complete lookup result.
        def expected(data):
            return text_item(bench.reply(**data))

        client, problems = self.visit(lambda d: [expected(d)])
        self.assertIsNone(client.error)
        self.assertEqual(problems, {"missing": 0, "duplicate": 0, "mismatched": 0})
        for content, is_error in (
            (lambda d: [expected(d), text_item("extra")], False),
            (lambda d: [], False),
            (lambda d: [SimpleNamespace(type="image", data="", text=None)], False),
            (lambda d: [expected(d)], True),
        ):
            client, problems = self.visit(content, is_error)
            self.assertIn("unexpected reply to call 0", client.error)
            # The JSON check agrees with the client failure.
            self.assertEqual(problems, {"missing": 1, "duplicate": 0, "mismatched": 1})


class TestArguments(unittest.TestCase):
    def test_rejects_out_of_range_values(self):
        for argv in (
            ["--clients", "0"],
            ["--clients", "100"],
            ["--clients", "1,x"],
            ["--trials", "0"],
            ["--warm-calls", "0"],
            ["--timeout", "0"],
            ["--timeout", "inf"],
            ["--timeout", "nan"],
        ):
            with (
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                bench.arguments(argv)
        self.assertEqual(bench.arguments([]).clients, [1, 5, 10])
        self.assertEqual(bench.arguments(["--timeout", "20"]).timeout, 20.0)

    def test_instance_and_port_select_another_gateway_address(self):
        for argv in (["--port", "80"], ["--port", "x"], ["--instance", "Bad"]):
            with (
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                bench.arguments(argv)
        self.assertEqual(bench.endpoint(bench.arguments([])), (bench.AUTHORITY, None))
        args = bench.arguments(["--instance", "bench", "--port", "18791"])
        self.assertEqual(bench.endpoint(args), ("127.0.0.1:18791", "bench"))


class TestGatewayShim(unittest.TestCase):
    def test_shim_reaches_released_cli_from_any_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "registry.json"
            registry.write_text(json.dumps({"Bad": {}}))
            done = subprocess.run(
                [
                    sys.executable,
                    str(BENCH / "run.py"),
                    "--gateway-shim",
                    str(registry),
                    str(Path(tmp) / "guard.log"),
                ],
                cwd=tmp,
                env={"PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                timeout=60,
            )
            installed = (Path(tmp) / "guard.log").read_text()
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("Poolhouse: Use lowercase server names", done.stderr)
        self.assertIn('"installed": "gateway"', installed)

    def test_shim_passes_instance_and_port_to_the_released_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            done = subprocess.run(
                [
                    sys.executable,
                    str(BENCH / "run.py"),
                    "--gateway-shim",
                    str(Path(tmp) / "registry.json"),
                    str(Path(tmp) / "guard.log"),
                    "--instance",
                    "bench",
                    "--port",
                    "80",
                ],
                cwd=tmp,
                env={"PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("Use a port number from 1024 to 65535", done.stderr)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def port_in_use(port):
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def fixture_identities(tmpdir):
    """Verified (pid, start) identities the trial guard logs under tmpdir record."""
    return {
        (line["pid"], line["start"])
        for log in Path(tmpdir).glob("bench-*/guard.log")
        for line in bench.tolerant_guard(log)
        if line.get("installed") == "fixture"
        and isinstance(line.get("pid"), int)
        and isinstance(line.get("start"), str)
    }


def reap_fixtures(tmpdir, end):
    identities = fixture_identities(tmpdir)
    # A fixture can be between launch and recording its start time. Match its
    # private trial log argument, never an unqualified PID or a shared prefix.
    logs = {str(p / "guard.log") for p in Path(tmpdir).glob("bench-*") if p.is_dir()}
    left = bench.remaining(end)
    if logs and left > bench.MIN_LOOKUP:
        try:
            rows = bench.parse(bench.ps(*bench.PS, timeout=min(bench.PS_TIMEOUT, left / 2)))
        except (OSError, ValueError, subprocess.SubprocessError):
            rows = []
        for pid, _, _, start, args in rows:
            if any(f" {log} " in f" {args} " for log in logs):
                identities.add((pid, start))
    for identity in identities:
        left = bench.remaining(end)
        if left <= bench.MIN_LOOKUP:
            break
        bench.signal_identity(identity, signal.SIGKILL, min(bench.PS_TIMEOUT, left))


def run_bounded(command, tmpdir, timeout, teardown=5):
    """Run a benchmark command whose trial directories land in tmpdir.

    On timeout, kill the runner's process group (the gateway inherits it) and
    every fixture identity the guard logs recorded, before waiting for anything:
    MCP stdio launches start their own session, so the group kill misses them,
    and a survivor holding an inherited pipe would block the read. The wait
    after that is bounded too; if a pipe is still held, it is closed unread.
    """
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env={**os.environ, "TMPDIR": str(tmpdir)},
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        end = time.monotonic() + teardown
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        reap_fixtures(tmpdir, end)
        proc.stdout.close()
        proc.stderr.close()
        proc.wait(timeout=max(0, bench.remaining(end)))
        raise
    reap_fixtures(tmpdir, time.monotonic() + teardown)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


HUNG_RUNNER = textwrap.dedent(
    """
    import os, subprocess, sys, tempfile, time
    directory = tempfile.mkdtemp(prefix="bench-")
    log = os.path.join(directory, "guard.log")
    # A fixture that ignores EOF, launched in its own session like MCP stdio.
    code = (
        "import sys, time; sys.path.insert(0, sys.argv[1]); import fixture; "
        "fixture.guard(sys.argv[2], 'fixture'); sys.stdin.read(); time.sleep(300)"
    )
    subprocess.Popen(
        [sys.executable, "-c", code, sys.argv[1], log],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    time.sleep(300)
    """
)


class TestEndToEnd(unittest.TestCase):
    def test_detached_fixture_without_guard_uses_private_log_marker(self):
        with tempfile.TemporaryDirectory(prefix="benchmark runs ") as tmp:
            folder = Path(tmp) / "bench-detached"
            folder.mkdir()
            log = folder / "guard.log"
            with subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(12)", str(log)],
                start_new_session=True,
            ) as child:
                try:
                    self.assertFalse(fixture_identities(tmp))
                    reap_fixtures(tmp, time.monotonic() + 3)
                    self.assertEqual(child.wait(timeout=3), -signal.SIGKILL)
                finally:
                    if child.poll() is None:
                        child.kill()

    def test_teardown_accounts_for_all_identity_lookups(self):
        deadlines = []
        clock = [0.0]
        def inspect(identity, sig, timeout):
            deadlines.append(timeout)
            clock[0] += min(timeout, 0.4)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(bench.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(bench, "signal_identity", side_effect=inspect),
            patch(__name__ + ".fixture_identities", return_value={(i, T) for i in range(10)}),
        ):
            reap_fixtures(tmp, 1.0)
        self.assertEqual(len(deadlines), 3)
        self.assertAlmostEqual(clock[0], 1.0)

    def test_timeout_cleanup_reaps_fixtures_outside_the_runner_group(self):
        # Review item: include stdio fixtures in the integration test's timeout cleanup.
        with tempfile.TemporaryDirectory() as tmp:
            began = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                run_bounded([sys.executable, "-c", HUNG_RUNNER, str(BENCH)], tmp, 6)
            # The fixture holds the runner's inherited pipes; teardown is bounded.
            self.assertLess(time.monotonic() - began, 20)
            identities = fixture_identities(tmp)
            self.assertEqual(len(identities), 1, "the fixture never wrote its guard line")
            (pid, _), = identities
            end = time.monotonic() + 5
            while bench.start_time(pid) is not None and time.monotonic() < end:
                time.sleep(0.1)
            self.assertIsNone(bench.start_time(pid))

    def test_short_run(self):
        # An ephemeral port and a named instance, so a running gateway on the
        # released address is never touched or measured.
        port = free_port()
        if port_in_use(port):
            self.skipTest(f"127.0.0.1:{port} is in use")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "result.json"
            done = run_bounded(
                [
                    sys.executable,
                    str(BENCH / "run.py"),
                    "--clients",
                    "1,2",
                    "--trials",
                    "1",
                    "--warm-calls",
                    "2",
                    "--timeout",
                    "20",
                    "--instance",
                    "bench",
                    "--port",
                    str(port),
                    "--output",
                    str(output),
                ],
                tmp,
                90,
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            result = json.loads(output.read_text())
        for key in (
            "schema_version",
            "generated_at",
            "versions",
            "methodology",
            "parameters",
            "trials",
            "summary",
            "comparison",
            "checks",
        ):
            self.assertIn(key, result)
        self.assertEqual(result["parameters"]["authority"], f"127.0.0.1:{port}")
        self.assertEqual(result["parameters"]["instance"], "bench")
        self.assertEqual(len(result["trials"]), 4)
        self.assertEqual(
            {(t["mode"], t["clients"]) for t in result["trials"]},
            {("direct", 1), ("pooled", 1), ("direct", 2), ("pooled", 2)},
        )
        checks = result["checks"]
        self.assertTrue(checks["responses_equal"])
        self.assertTrue(checks["cleanup_ok"])
        self.assertTrue(checks["guards_installed"])
        self.assertEqual(checks["live_provider_calls"], 0)
        self.assertEqual(checks["failures"], 0)
        for trial in result["trials"]:
            self.assertEqual(len(trial["cold_s"]), trial["clients"])
            self.assertEqual(len(trial["warm_s"]), trial["clients"] * 2)
            self.assertEqual(
                trial["barrier"]["processes"], trial["barrier"]["expected"]
            )
            self.assertEqual(trial["unregistered_launches"], [])
            self.assertEqual(trial["cleanup"]["unverified_pids"], [])
        self.assertEqual(
            result["comparison"]["2"]["processes"]["reason"], "insufficient trials"
        )
        self.assertIn("neutral (insufficient trials)", done.stdout)


if __name__ == "__main__":
    unittest.main()
