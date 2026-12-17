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
