import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from mcuops.config import ConfigurationError, WriteBlocked, load_workspace_config, require_hardware_write
from mcuops.state import WorkspaceBusy, new_run_id, sha256_file, workspace_lock, write_json_atomic


class StateTests(unittest.TestCase):
    def test_run_id_and_file_fingerprint(self):
        ids = {new_run_id() for _ in range(100)}
        self.assertEqual(len(ids), 100)
        self.assertTrue(all(len(value) == 32 and int(value, 16) >= 0 for value in ids))
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "firmware.hex"
            content = b"firmware data" * 100000
            artifact.write_bytes(content)
            self.assertEqual(sha256_file(artifact), hashlib.sha256(content).hexdigest())
            artifact.write_bytes(content + b"\x00")
            self.assertNotEqual(sha256_file(artifact), hashlib.sha256(content).hexdigest())

    def test_atomic_replace_keeps_previous_json_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "receipt.json"
            write_json_atomic(target, {"version": "旧"})
            with patch("mcuops.state.os.replace", side_effect=OSError("injected replacement failure")):
                with self.assertRaises(OSError):
                    write_json_atomic(target, {"version": "新"})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"version": "旧"})
            self.assertEqual(list(target.parent.iterdir()), [target])
            write_json_atomic(target, {"version": "新"})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"version": "新"})

    def test_cross_process_lock_conflict_and_recovery(self):
        contender = """
from pathlib import Path
import sys
from time import monotonic
from mcuops.state import WorkspaceBusy, workspace_lock
start = monotonic()
try:
    with workspace_lock(Path(sys.argv[1]), timeout=0.25):
        print("acquired")
except WorkspaceBusy as exc:
    print(exc.code, monotonic() - start)
    raise SystemExit(3)
"""
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, "-B", "-c", contender, directory]
            with workspace_lock(Path(directory), timeout=0) as state:
                self.assertEqual(state.name, ".mcuops")
                result = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 3, result.stderr)
            reason, elapsed = result.stdout.split()
            self.assertEqual(reason, "workspace_busy")
            self.assertGreaterEqual(float(elapsed), 0.24)
            self.assertLess(float(elapsed), 5)
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "acquired")

    def test_lock_released_after_error(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError, "body failed"):
                with workspace_lock(Path(directory), timeout=0):
                    raise RuntimeError("body failed")
            with workspace_lock(Path(directory), timeout=0):
                pass


class PolicyTests(unittest.TestCase):
    def test_missing_default_policy_denies_without_creating_it(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch("mcuops.config.Path.home", return_value=home):
                with self.assertRaises(WriteBlocked):
                    require_hardware_write("board-a")
            self.assertEqual(list(home.iterdir()), [])

    def test_invalid_policy_is_a_configuration_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            for content in ("{", "[]", '{"hardware_write": true}', '{"hardware_write": ["*"]}'):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaises(ConfigurationError):
                        require_hardware_write("board-a", policy_path=path)

    def test_wildcards_are_explicit_configuration_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.json"
            for pattern in ("board-*", "board-?", "board-[ab]", "board-[!ab]", "board-]", "board-["):
                with self.subTest(pattern=pattern):
                    write_json_atomic(policy, {"hardware_write": ["board-a", pattern]})
                    with self.assertRaisesRegex(ConfigurationError, "exact target identifiers.*Wildcards"):
                        require_hardware_write("board-a", policy_path=policy)

    def test_workspace_cannot_expand_user_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "mcuops.json"
            policy = root / "policy.json"
            write_json_atomic(config, {"target": "Debug", "hardware_target": "board-b"})
            write_json_atomic(policy, {"hardware_write": ["board-a"]})
            require_hardware_write("board-a", policy_path=policy)
            with self.assertRaises(WriteBlocked):
                require_hardware_write(load_workspace_config(root)["hardware_target"], policy_path=policy)
            write_json_atomic(config, {"hardware_write": ["board-b"]})
            with self.assertRaises(ConfigurationError):
                load_workspace_config(root)
