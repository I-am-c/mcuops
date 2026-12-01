import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from mcuops.cli import main
from mcuops.result import Status, envelope


def cli(*args):
    return subprocess.run(
        [sys.executable, "-B", "-m", "mcuops", *args],
        cwd=Path(__file__).resolve().parent.parent, capture_output=True,
        text=True, timeout=10, check=False, encoding="utf-8",
    )


class CliTests(unittest.TestCase):
    def test_help_and_module_entry_point(self):
        result = cli("--help")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, cli().stdout)
        for command in ("doctor", "build", "flash", "serial", "verify"):
            self.assertIn(command, result.stdout)

    def test_version_and_installed_entry_point(self):
        self.assertEqual(cli("--version").stdout.strip(), "mcuops 0.1.0")
        launcher = Path(sys.executable).with_name("mcuops.exe" if os.name == "nt" else "mcuops")
        result = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "mcuops 0.1.0")

    def test_doctor_has_a_dispatch_and_preserves_run_ids(self):
        ids = set()
        for _ in range(2):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch("mcuops.cli.doctor_command", side_effect=lambda args, started: (
                    0, envelope("doctor", Status.OK, started))):
                self.assertEqual(main(["doctor", "--json"]), 0)
            value = json.loads(out.getvalue())
            self.assertEqual(value["command"], "doctor")
            self.assertTrue(value["ok"])
            self.assertRegex(value["run_id"], r"^[0-9a-f]{32}$")
            self.assertNotIn(value["run_id"], ids)
            ids.add(value["run_id"])

    def test_text_diagnostic_only_uses_stderr(self):
        result = cli("doctor", "--not-an-option")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("unrecognized arguments", result.stderr)

    def test_json_help_version_and_argument_error(self):
        for args, expected in [
            (("--json", "--help"), 0), (("--version", "--json"), 0),
            (("flash", "--help", "--json"), 0), (("--json", "no-such-command"), 2),
            (("--json", "flash", "--unexpected"), 2),
        ]:
            with self.subTest(args=args):
                result = cli(*args)
                self.assertEqual(result.returncode, expected)
                self.assertEqual(result.stderr, "")
                self.assertIs(json.loads(result.stdout)["ok"], expected == 0)
                if "--unexpected" in args:
                    self.assertEqual(json.loads(result.stdout)["command"], "flash")

    def test_json_option_before_or_after_subcommand(self):
        for args in (("--json", "doctor"), ("doctor", "--json"), ("--json", "--", "doctor")):
            with self.subTest(args=args):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), patch("mcuops.cli.doctor_command", side_effect=lambda parsed, started: (
                        0, envelope("doctor", Status.OK, started))):
                    self.assertEqual(main(args), 0)
                self.assertEqual(json.loads(out.getvalue())["status"], "ok")

    def test_json_literal_after_option_terminator(self):
        for args in (
            ("build", "--", "--json"),
            ("--", "build", "--json"),
            ("--", "--json"),
            ("invalid", "--", "--json"),
        ):
            with self.subTest(args=args):
                result = cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("invalid choice" if args[0] == "invalid" else "--json", result.stderr)

    def test_real_json_option_still_controls_errors_after_terminator(self):
        for args in (("--json", "build", "--", "--json"), ("build", "--json", "--", "--unexpected")):
            with self.subTest(args=args):
                result = cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout)["error"]["code"], "invalid_arguments")
        self.assertEqual(cli("doctor", "--help", "--").returncode, 0)

    def test_root_terminator_never_reinterprets_literals_as_subcommand_flags(self):
        result = cli("--json", "--", "doctor", "--help")
        self.assertEqual((result.returncode, result.stderr), (2, ""))
        value = json.loads(result.stdout)
        self.assertEqual(value["command"], "doctor")
        self.assertEqual(value["error"]["code"], "invalid_arguments")
        self.assertIn("--help", value["error"]["message"])
