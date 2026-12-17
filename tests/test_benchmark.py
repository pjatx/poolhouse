import contextlib
import io
import json
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

BENCH = Path(__file__).resolve().parents[1] / "examples/benchmark"
sys.path.insert(0, str(BENCH))

import fixture  # noqa: E402
import run as bench  # noqa: E402

MARKER = "bench-0123456789abcdef0123456789abcdef"
PS = f"""\
  100     1  50000 /venv/bin/python examples/benchmark/run.py
  200   100  20000 /venv/bin/python fixture.py --guard-log /tmp/{MARKER}-x/guard.log --trial {MARKER}
  300   100  60000 /venv/bin/python run.py --gateway-shim /tmp/{MARKER}-x/registry.json /tmp/{MARKER}-x/guard.log
  301   300  21000 /venv/bin/python fixture.py --trial {MARKER}
  302   301   1000 /bin/sh -c helper
  400     1  22000 /venv/bin/python fixture.py --trial {MARKER}
  500   100    900 ps -ww -A -o pid=,ppid=,rss=,args=
  600   100  23000 /venv/bin/python fixture.py --trial bench-ffffffffffffffffffffffffffffffff
  700     1    400
"""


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
        self.assertEqual(len(rows), 9)
        owned = bench.owned(rows, MARKER)
        self.assertEqual(sorted(owned), [200, 300, 301, 302, 400])
        self.assertEqual(sum(owned.values()), 124000)

    def test_ignores_sampler_and_other_trials(self):
        owned = bench.owned(bench.parse(PS), MARKER)
        self.assertNotIn(500, owned)
        self.assertNotIn(600, owned)
        self.assertNotIn(100, owned)


def trial(mode, rss, processes, cold, warm, clients=2):
    return {
        "mode": mode,
        "clients": clients,
        "peak_rss_mib": rss,
        "processes": processes,
        "cold_s": cold,
        "warm_s": warm,
        "gateway_start_s": 0.5 if mode == "pooled" else None,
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
        ):
            with (
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                bench.arguments(argv)
        self.assertEqual(bench.arguments([]).clients, [1, 5, 10])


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
            done = subprocess.run(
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
                capture_output=True,
                text=True,
                timeout=90,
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
