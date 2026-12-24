"""What a delegation may touch, see and leave behind."""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.opencode.sandbox import SandboxManager
from agent.opencode.status import classify_failure, parse_reset_time
from agent.opencode.wrapper import OpencodeDelegator


class DelegationSafetyTests(unittest.TestCase):
    """Drive the delegator with small shell scripts in place of opencode."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        os.chmod(temp.name, 0o755)  # the unprivileged opencode user has to reach the sandbox
        self.workspace = Path(temp.name) / "workspace"
        (self.workspace / "tools").mkdir(parents=True)
        (self.workspace / "tools" / "old.py").write_text("v = 1\n", encoding="utf-8")
        self.binary = Path(temp.name) / "fake_opencode"
        env = {
            "PATH": os.environ["PATH"],
            "OPENCODE_GROQ_API_KEY": "gsk_test",
            "SELF_TEST_API_KEY": "own-secret",
        }
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.delegator = OpencodeDelegator(self.workspace, binary_path=str(self.binary))

    def delegate(self, script: str, check: str = "true", targets: tuple[str, ...] = ("tools",), **options):
        self.binary.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        self.binary.chmod(0o755)
        return self.delegator.delegate_coding("task", "reason", list(targets), check, **options)

    def test_changes_outside_target_dirs_are_rejected(self) -> None:
        result = self.delegate("mkdir -p scratch; echo 1 > scratch/x.py", targets=("tools",))
        self.assertEqual(result["status"], "rejected_scope")

    def test_target_dirs_may_carry_the_workspace_prefix(self) -> None:
        result = self.delegate("mkdir -p tools/new; echo 1 > tools/new/x.py", targets=("workspace/tools/new",))
        self.assertEqual(result["status"], "completed")

    def test_target_dirs_cannot_climb_out(self) -> None:
        result = self.delegate("true", targets=("tools/../state",))
        self.assertEqual(result["status"], "rejected_scope")

    def test_symbolic_links_are_rejected(self) -> None:
        for target in ("/etc/shadow", "/etc", "/nowhere"):
            with self.subTest(target=target):
                self.assertEqual(self.delegate(f"ln -s {target} tools/link")["status"], "rejected_scope")

    def test_links_leaving_the_workspace_are_not_copied_in(self) -> None:
        secret = self.workspace.parent / "secret.txt"
        secret.write_text("secret", encoding="utf-8")
        (self.workspace / "tools" / "link.txt").symlink_to(secret)
        sandbox, _ = SandboxManager(self.workspace, self.workspace / "sandboxes").create_sandbox("a")
        self.assertFalse((sandbox / "tools" / "link.txt").exists())

    def test_timeout_after_output_is_recorded(self) -> None:
        result = self.delegate("echo working; sleep 30", timeout_seconds=1)
        self.assertEqual(result["status"], "timeout")
        self.assertIn("working", result["opencode_log_tail"])
        self.assertIsNotNone(self.delegator.get_delegation(result["delegation_id"]))

    def test_timeout_kills_child_processes(self) -> None:
        started = time.monotonic()
        self.delegate("(sleep 3; echo late > tools/late.py) & sleep 30", timeout_seconds=1)
        time.sleep(max(0.0, 4.5 - (time.monotonic() - started)))
        self.assertEqual(list(self.workspace.rglob("late.py")), [])

    def test_stop_file_ends_a_delegation(self) -> None:
        timer = threading.Timer(0.5, (self.workspace / "STOP").touch)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        result = self.delegate("sleep 30", timeout_seconds=12)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(result["status"], "stopped")

    def test_applied_check_does_not_see_own_keys(self) -> None:
        check = "test -z \"$SELF_TEST_API_KEY\" && test -z \"$OPENCODE_GROQ_API_KEY\""
        result = self.delegate("echo 1 > tools/new.py", check=check)
        self.assertEqual(result["status"], "completed")
        applied = self.delegator.apply_delegation(result["delegation_id"])
        self.assertTrue(applied["ok"], applied)
        self.assertTrue((self.workspace / "tools" / "new.py").exists())
        sandbox = Path(self.delegator.get_delegation(result["delegation_id"])["sandbox_path"])
        self.assertFalse(sandbox.exists(), "the sandbox is removed once its changes are applied")

    def test_apply_refuses_to_overwrite_newer_work(self) -> None:
        result = self.delegate("echo 'v = 2' > tools/old.py; echo 1 > tools/new.py")
        self.assertEqual(result["status"], "completed")
        (self.workspace / "tools" / "old.py").write_text("v = 3\n", encoding="utf-8")
        applied = self.delegator.apply_delegation(result["delegation_id"])
        self.assertFalse(applied["ok"])
        self.assertEqual((self.workspace / "tools" / "old.py").read_text(encoding="utf-8"), "v = 3\n")
        self.assertFalse((self.workspace / "tools" / "new.py").exists())

    def test_apply_refuses_a_sandbox_altered_after_the_check(self) -> None:
        result = self.delegate("echo 1 > tools/new.py")
        sandbox = Path(self.delegator.get_delegation(result["delegation_id"])["sandbox_path"])
        (sandbox / "tools" / "new.py").write_text("other\n", encoding="utf-8")
        self.assertFalse(self.delegator.apply_delegation(result["delegation_id"])["ok"])
        self.assertFalse((self.workspace / "tools" / "new.py").exists())

    def test_model_list_falls_back_to_the_shipped_config(self) -> None:
        self.assertTrue(self.delegator.config_path.is_file(), self.delegator.config_path)

    def test_digits_inside_larger_numbers_are_not_status_codes(self) -> None:
        self.assertEqual(classify_failure(1, "used 1403 tokens, then the network failed"), "transient")
        self.assertEqual(classify_failure(1, "took 4290 ms"), "transient")
        self.assertEqual(classify_failure(1, "HTTP 403."), "invalid_key")
        self.assertEqual(classify_failure(1, "status=429"), "throttled")

    def test_reset_times_with_several_units(self) -> None:
        self.assertEqual(parse_reset_time("try again in 500ms"), 0.5)
        self.assertEqual(parse_reset_time("Please try again in 7m30.5s."), 450.5)
        self.assertEqual(parse_reset_time("retry after 1h2m"), 3720.0)
        self.assertEqual(parse_reset_time("retry in 5 minutes"), 300.0)


if __name__ == "__main__":
    unittest.main()
