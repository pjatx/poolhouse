import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import management


class TestSystemd(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = self.root / "servers.json"
        self.config = self.root / "config"
        self.unit = self.config / "systemd/user" / management.UNIT
        self.source = self.root / "service $100%.env"
        self.source.write_text("OPTION=private-setting\n")
        self.source.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config)}))
        self.enterContext(patch.object(management.sys, "platform", "linux"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.port = self.enterContext(patch.object(management, "check_port"))
        self.real_ctl = management.systemctl
        self.ctl = self.enterContext(patch.object(management, "systemctl"))
        self.ctl.side_effect = self.respond

    def respond(self, *args):
        if args[0] == "show":
            return {
                "LoadState": "not-found",
                "FragmentPath": str(self.unit),
                "ActiveState": "inactive",
            }[args[2]]
        return ""

    def service(self, action, wrapper=None, audit_log=None):
        args = SimpleNamespace(
            action=action,
            env_file=None if wrapper else self.source,
            wrapper=wrapper,
            audit_log=audit_log,
        )
        management.service(args, self.registry, "127.0.0.1:18790")

    def test_lifecycle(self):
        self.service("install")
        unit = self.unit.read_text()
        self.assertIn("Restart=always", unit)
        self.assertIn("RestartSec=30s", unit)
        self.assertIn("SuccessExitStatus=143", unit)
        self.assertIn("WantedBy=default.target", unit)
        self.assertIn(r"service\\ $100%%.env", unit)
        self.assertIn("ExecStart=:", unit)
        self.assertNotIn("private-setting", unit)
        self.ctl.assert_called_with("enable", "--now", management.UNIT)
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o600)
        for action in ("stop", "start", "restart"):
            self.service(action)
            self.ctl.assert_called_with(action, management.UNIT)
        self.service("uninstall")
        self.ctl.assert_has_calls(
            [call("disable", "--now", management.UNIT), call("daemon-reload")]
        )
        self.assertFalse(self.unit.exists())
        self.assertTrue(self.source.exists())

    def test_audit_log_in_start_command(self):
        log = self.root / "audit dir/calls.log"
        self.service("install", audit_log=log)
        self.assertIn(f'"{self.registry}" "--audit-log" "{log}"', self.unit.read_text())

    def test_wrapper_and_checkout_ownership(self):
        launcher = self.root / "run wrapper"
        launcher.touch(mode=0o700)
        self.service("install", launcher)
        self.assertIn(f'ExecStart=:"{launcher.resolve()}"', self.unit.read_text())
        with (
            patch.object(management, "ROOT", self.root / "other"),
            self.assertRaises(ValueError),
        ):
            self.service("uninstall")
        self.assertTrue(self.unit.exists())

    def test_refuses_conflicting_service_or_port(self):
        self.ctl.side_effect = None
        self.ctl.return_value = "loaded"
        with self.assertRaises(ValueError):
            self.service("install")
        self.ctl.return_value = "not-found"
        self.port.side_effect = ValueError("busy")
        with self.assertRaises(ValueError):
            self.service("install")
        self.assertFalse(self.unit.exists())

    def test_failed_start_rolls_back(self):
        def fail(*args):
            if args[0] == "enable":
                raise ValueError("could not start service")
            return self.respond(*args)

        self.ctl.side_effect = fail
        with self.assertRaisesRegex(ValueError, "could not start"):
            self.service("install")
        self.ctl.assert_any_call("disable", "--now", management.UNIT)
        self.assertFalse(self.unit.exists())

    def test_rollback_errors_preserve_original_failure(self):
        def fail(*args):
            if args[0] == "enable":
                raise ValueError("enable failed")
            if args[0] == "disable" or (args[0] == "daemon-reload" and not self.unit.exists()):
                raise OSError("cleanup failed")
            return self.respond(*args)

        self.ctl.side_effect = fail
        with self.assertRaisesRegex(ValueError, "enable failed"):
            self.service("install")
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.ctl.call_args_list[-2:], [
            call("disable", "--now", management.UNIT), call("daemon-reload")
        ])

    def test_only_user_manager(self):
        with patch.object(
            management.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout=""),
        ) as run:
            self.real_ctl("daemon-reload")
            self.assertEqual(
                run.call_args.args[0], ["systemctl", "--user", "daemon-reload"]
            )
