import io
import json
import os
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

import management
import poolhouse


class TestInit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.registry = self.home / ".config/poolhouse/servers.json"
        self.paths = [
            self.home / name
            for name in (".claude.json", ".codex/config.toml", ".hermes/config.yaml")
        ]
        for path in self.paths:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.paths[0].write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "docs": {
                            "command": "npx",
                            "args": ["-y", "@example/docs"],
                            "env": {"DOCS_KEY": "${DOCS_KEY}"},
                        },
                        "hosted": {"url": "https://example.org/mcp"},
                        "inline": {
                            "command": "serve",
                            "env": {"OPTION": "literal-value"},
                        },
                        "private": {
                            "command": "run",
                            "args": ["--option", "literal-value"],
                        },
                        "disabled": {"command": "run", "enabled": False},
                        "sensitive": {"command": "run", "cwd": "./repo"},
                    }
                }
            )
        )
        self.paths[1].write_text(
            '[mcp_servers.docs]\ncommand="npx"\nargs=["-y","@example/docs"]\nenv_vars=["DOCS_KEY"]\n'
        )
        self.paths[2].write_text(
            "mcp_servers:\n  docs:\n    command: /usr/local/bin/another\n"
        )

    def cli(self, *args, answers=(), fail=False):
        stream = io.StringIO()
        with (
            patch.object(Path, "home", return_value=self.home),
            patch.dict(os.environ, {"HERMES_HOME": "", "CODEX_HOME": ""}),
            patch("sys.argv", ["poolhouse", *args]),
            patch("sys.stdin", io.StringIO("".join(a + "\n" for a in answers))),
            redirect_stdout(stream),
            redirect_stderr(stream),
        ):

            def call():
                management.main(
                    poolhouse.validate, poolhouse.serve, poolhouse.AUTHORITY
                )

            if fail:
                with self.assertRaises(SystemExit) as caught:
                    call()
                self.assertEqual(caught.exception.code, 1)
            else:
                call()
        output = stream.getvalue()
        self.assertNotIn("literal-value", output)
        return output

    def test_group_and_generate(self):
        before = [p.read_bytes() for p in self.paths]
        preview = self.cli("init", answers=["1", "", "yes"])
        self.assertIn("1. docs (claude, codex)", preview)
        self.assertIn("2. docs (hermes)", preview)
        self.assertIn("Skipped 5", preview)
        self.assertEqual([p.read_bytes() for p in self.paths], before)
        self.assertEqual(
            management.load(self.registry),
            {
                "docs": {
                    "command": "npx",
                    "args": ["-y", "@example/docs"],
                    "env": ["DOCS_KEY"],
                    "clients": ["claude", "codex"],
                }
            },
        )
        self.assertEqual(self.registry.stat().st_mode & 0o777, 0o600)
        claude = json.loads(self.cli("config", "claude"))["mcpServers"]["docs"]
        codex = tomllib.loads(self.cli("config", "codex"))["mcp_servers"]["docs"]
        self.assertEqual(claude["url"], codex["url"])
        self.assertEqual(
            claude["headers"]["Authorization"], "Bearer ${POOLHOUSE_CLAUDE}"
        )
        self.assertEqual(codex["bearer_token_env_var"], "POOLHOUSE_CODEX")
        self.cli("config", "hermes", fail=True)
        self.assertNotIn("docs (", self.cli("init", answers=[""]))

    def test_decline_eof_and_invalid_input(self):
        for answers in ([], [""], ["1"], ["1", "", "n"], ["1", "", ""]):
            self.cli("init", answers=answers)
        for answers in (["1 2", ""], ["0"], ["abc"], ["1", "invalid client!"]):
            self.cli("init", answers=answers, fail=True)
        self.assertFalse(self.registry.parent.exists())

    def test_explicit_source_and_custom_client(self):
        preview = self.cli(
            "init",
            "--source",
            f"editor={self.paths[2]}",
            answers=["1", "editor, hermes", "y"],
        )
        self.assertNotIn("claude, codex", preview)
        hermes = yaml.safe_load(self.cli("config", "hermes"))["mcp_servers"]["docs"]
        self.assertEqual(
            hermes["headers"]["Authorization"], "Bearer ${POOLHOUSE_HERMES}"
        )
        self.assertIn(
            "POOLHOUSE_EDITOR", self.cli("config", "editor", "--format", "toml")
        )
        self.assertEqual(
            management.load(self.registry)["docs"]["command"], "/usr/local/bin/another"
        )

    def test_malformed_config_does_not_echo(self):
        for path in self.paths:
            path.write_text("[literal-value")
        preview = self.cli("init", answers=["1", "editor terminal", "y"])
        self.assertIn("1. custom (bundled example)", preview)
        self.assertEqual(
            management.load(self.registry)["custom"]["clients"], ["editor", "terminal"]
        )

    def test_late_conflict_keeps_existing(self):
        self.cli("init", answers=["1", "", "y"])
        original = self.registry.read_bytes()
        with self.assertRaises(ValueError):
            management.save_changes(
                self.registry,
                {"docs": {"command": "other", "clients": ["new"]}},
                None,
                poolhouse.validate,
            )
        self.assertEqual(self.registry.read_bytes(), original)


    def test_setup_private_repeat_and_clients(self):
        before = [p.read_bytes() for p in self.paths]
        self.cli("init", answers=["1", "", "yes"])
        service = self.registry.parent / "service.env"
        service.write_text("# keep\n")
        output = self.cli("setup")
        folder = self.registry.parent / "setup"
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        snapshot = {p: p.read_bytes() for p in folder.iterdir()}
        gateway = (folder / "gateway.env").read_text().splitlines()
        self.assertEqual(len(gateway), 2)
        self.assertEqual(len(set(line.split("=")[1] for line in gateway)), 2)
        self.assertIn("DOCS_KEY", output)
        for profile, line in zip(("claude", "codex"), gateway):
            self.assertRegex(line, "^POOLHOUSE_" + profile.upper() + "=[0-9a-f]{64}$")
            self.assertEqual((folder / f"client-{profile}.env").read_text(), line + "\n")
            self.assertNotIn(line.split("=")[1], output)
        for p in snapshot:
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        for name, fmt in [("claude", "json"), ("codex", "toml")]:
            self.assertEqual((folder / f"{name}.{fmt}").read_text(), self.cli("config", name))
        self.assertIn("Reusing", self.cli("setup"))
        self.assertEqual(snapshot, {p: p.read_bytes() for p in folder.iterdir()})
        self.assertEqual(service.read_text(), "# keep\n")
        self.assertEqual([p.read_bytes() for p in self.paths], before)

    def test_serve_generated_passes(self):
        self.cli("init", answers=["1", "", "yes"])
        self.cli("setup")
        self.cli("serve", "--setup", str(self.registry), fail=True)
        with patch.dict(os.environ, {"POOLHOUSE_CODEX": "conflict"}):
            self.cli("serve", "--setup", fail=True)
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(management, "check_port"),
            patch.object(poolhouse, "serve") as serve,
        ):
            async def verify(*args, **kwargs):
                for profile in ("claude", "codex"):
                    key = management.pass_name(profile)
                    path = self.registry.parent / "setup" / f"client-{profile}.env"
                    self.assertTrue(path.read_text() == f"{key}={os.environ[key]}\n")
            serve.side_effect = verify
            self.cli("serve", "--setup")
            serve.assert_awaited_once()

    def test_setup_instance_alias_and_format(self):
        self.cli("setup", fail=True)
        args = ("--instance", "test", "--port", "19223")
        reg = self.registry.parent / "instances/test/servers.json"
        reg.parent.mkdir(parents=True)
        reg.write_text(json.dumps({"docs": {"command": "example", "clients":
            {"terminal": "wiki", "hermes-work": "read", "gateway": "alias"}}}))
        self.cli(*args, "setup", "--format", "unknown=json", fail=True)
        self.cli(*args, "setup", "--format", "terminal=xml", fail=True)
        folder = reg.parent / "setup"
        self.assertFalse(folder.exists())
        output = self.cli(*args, "setup", "--format", "terminal=toml")
        self.assertIn("--instance test --port 19223 serve --setup", output)
        route = tomllib.loads((folder / "terminal.toml").read_text())["mcp_servers"]["wiki"]
        self.assertEqual(route["url"], "http://127.0.0.1:19223/servers/docs/mcp")
        self.assertIn("POOLHOUSE_HERMES_WORK", (folder / "hermes-work.yaml").read_text())
        self.assertEqual(len((folder / "gateway.env").read_text().splitlines()), 3)
        self.assertEqual(len((folder / "client-gateway.env").read_text().splitlines()), 1)
        self.assertFalse((self.registry.parent / "setup").exists())

    def test_setup_refuses_changed_or_linked_files(self):
        self.cli("init", answers=["1", "", "yes"])
        self.cli("setup")
        folder = self.registry.parent / "setup"
        path = folder / "claude.json"
        self.cli("--port", "19998", "setup", fail=True)
        path.write_text("keep")
        self.cli("setup", fail=True)
        self.assertEqual(path.read_text(), "keep")
        path.unlink()
        path.symlink_to(self.paths[0])
        self.cli("setup", fail=True)
        path.unlink()
        path.write_text(self.cli("config", "claude"))
        path.chmod(0o600)
        gateway = folder / "gateway.env"
        gateway.chmod(0o644)
        self.cli("setup", fail=True)
        gateway.unlink()
        gateway.symlink_to(self.paths[0])
        self.cli("setup", fail=True)


class TestProfiles(unittest.TestCase):
    servers = {
        "docs": {
            "command": "npx",
            "args": ["-y", "@example/docs"],
            "clients": {"editor": "docs", "hermes-work": "reference", "codex-ci": "kb"},
        },
        "wiki": {"command": "wiki-mcp", "clients": ["hermes-work", "hermes-home"]},
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.registry = self.home / ".config/poolhouse/servers.json"
        self.registry.parent.mkdir(parents=True)
        self.registry.write_text(json.dumps(self.servers))
        self.passes = {
            management.pass_name(p): os.urandom(32).hex()
            for p in ("editor", "hermes-work", "hermes-home", "codex-ci")
        }

    def cli(self, *args, answers=(), fail=False):
        stream = io.StringIO()
        with (
            patch.object(Path, "home", return_value=self.home),
            patch.dict(os.environ, dict(self.passes, HERMES_HOME="", CODEX_HOME="")),
            patch("sys.argv", ["poolhouse", *args]),
            patch("sys.stdin", io.StringIO("".join(a + "\n" for a in answers))),
            redirect_stdout(stream),
            redirect_stderr(stream),
        ):
            if fail:
                with self.assertRaises(SystemExit) as caught:
                    management.main(
                        poolhouse.validate, poolhouse.serve, poolhouse.AUTHORITY
                    )
                self.assertEqual(caught.exception.code, 1)
            else:
                management.main(
                    poolhouse.validate, poolhouse.serve, poolhouse.AUTHORITY
                )
        output = stream.getvalue()
        for value in self.passes.values():
            self.assertNotIn(value, output)
        return output

    def test_renders_aliases_per_profile(self):
        url = f"http://{poolhouse.AUTHORITY}/servers/%s/mcp"
        editor = json.loads(self.cli("config", "editor"))["mcpServers"]
        self.assertEqual(
            editor,
            {
                "docs": {
                    "type": "http",
                    "url": url % "docs",
                    "headers": {"Authorization": "Bearer ${POOLHOUSE_EDITOR}"},
                }
            },
        )
        work = yaml.safe_load(self.cli("config", "hermes-work"))["mcp_servers"]
        header = {"Authorization": "Bearer ${POOLHOUSE_HERMES_WORK}"}
        self.assertEqual(
            work,
            {
                "reference": {"url": url % "docs", "headers": header},
                "wiki": {"url": url % "wiki", "headers": header},
            },
        )
        home = yaml.safe_load(self.cli("config", "hermes-home"))["mcp_servers"]
        self.assertEqual(list(home), ["wiki"])
        ci = tomllib.loads(self.cli("config", "codex-ci"))["mcp_servers"]
        self.assertEqual(
            ci,
            {"kb": {"url": url % "docs", "bearer_token_env_var": "POOLHOUSE_CODEX_CI"}},
        )
        toml = tomllib.loads(self.cli("config", "hermes-work", "--format", "toml"))
        self.assertEqual(
            toml["mcp_servers"]["reference"]["bearer_token_env_var"],
            "POOLHOUSE_HERMES_WORK",
        )
        self.assertIn("mcpServers", self.cli("config", "codex-ci", "--format", "json"))
        self.cli("config", "hermes", fail=True)

    def test_list_shows_aliases(self):
        output = self.cli("list")
        self.assertIn(
            "docs  editor, hermes-work as reference, codex-ci as kb  ", output
        )
        self.assertIn("wiki  hermes-work, hermes-home  ", output)

    def test_rejections_name_only_variables(self):
        for clients, expected in (
            ({"hermes-work": "reference"}, "hermes-work"),
            (["hermes_work"], "POOLHOUSE_HERMES_WORK"),
        ):
            with self.subTest(clients=clients):
                servers = dict(self.servers, extra={"command": "x", "clients": clients})
                self.registry.write_text(json.dumps(servers))
                self.assertIn(expected, self.cli("list", fail=True))

    def test_init_with_profile_source(self):
        source = self.home / "work.yaml"
        source.write_text("mcp_servers:\n  notes:\n    command: notes-mcp\n")
        preview = self.cli(
            "init", "--source", f"hermes-home={source}", answers=["1", "", "y"]
        )
        self.assertIn("1. notes (hermes-home)", preview)
        self.assertIn("POOLHOUSE_HERMES_HOME   ./poolhouse config hermes-home", preview)
        self.assertEqual(
            management.load(self.registry)["notes"]["clients"], ["hermes-home"]
        )

    def test_init_checks_saved_profiles_before_preview(self):
        source = self.home / "work.yaml"
        source.write_text("mcp_servers:\n  reference:\n    command: ref-mcp\n")
        before = self.registry.read_bytes()
        for answers in (["1", "hermes-work", "y"], ["1", "hermes_home", "y"]):
            with self.subTest(answers=answers):
                output = self.cli(
                    "init",
                    "--source",
                    f"hermes-work={source}",
                    answers=answers,
                    fail=True,
                )
                self.assertNotIn("Proposed registry additions", output)
                self.assertEqual(self.registry.read_bytes(), before)
