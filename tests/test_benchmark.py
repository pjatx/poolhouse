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
import unittest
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
                self.assertEqual(bench.terminate(ownership), [])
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
            self.assertEqual(bench.terminate(ownership), [])
            self.assertIsNone(child.poll())
            ownership.register(child.pid)
            self.assertEqual(bench.terminate(ownership), [])
            self.assertEqual(child.wait(5), -signal.SIGTERM)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


class Session:
    async def initialize(self):
        pass

    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(name="lookup")])

    async def call_tool(self, _, data):
        text = bench.reply(**data)
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])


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
                patch.object(bench, "pooled_sessions", lambda _: session_for),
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

        _, status = self.run_pooled(wait_ready, None, lambda: False, ready)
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

        _, status = self.run_pooled(wait_ready, session_for, lambda: False, started)
        self.assertIsNotNone(status)

    def test_gateway_start_excludes_port_probe(self):
        now = [1000.0]
        clock = SimpleNamespace(
            perf_counter=lambda: now[0], monotonic=time.monotonic, sleep=time.sleep
        )

        def slow_port_open():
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


def port_in_use():
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex((bench.HOST, bench.PORT)) == 0


class TestEndToEnd(unittest.TestCase):
    def test_short_run(self):
        if port_in_use():
            self.skipTest(f"{bench.AUTHORITY} is in use")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "result.json"
            proc = subprocess.Popen(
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
                    "--output",
                    str(output),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                out, err = proc.communicate(timeout=90)
            except subprocess.TimeoutExpired:
                # The gateway inherits the runner's process group.
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                raise
            done = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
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
        self.assertEqual(
            result["comparison"]["2"]["processes"]["reason"], "insufficient trials"
        )
        self.assertIn("neutral (insufficient trials)", done.stdout)


if __name__ == "__main__":
    unittest.main()
