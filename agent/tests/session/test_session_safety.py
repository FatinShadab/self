"""Approval, end-of-run and recovery rules of the session layer."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent.infra.event_log import EventLogger
from agent.infra.hardening import get_harness_request_path
from agent.llm.llm import LLMClient
from agent.session.coordinator import WakeCoordinator
from agent.session.handoff_builder import make_handoff
from agent.session.headless import run_headless
from agent.session.plan_recovery import recover_budget_blocked_plan
from agent.session.telemetry import RuntimeTelemetry, update_telemetry
from agent.ui.tui.commands.handlers import LifecycleCommandHandler


class AnotherSession(BaseException):
    """Ends a loop that wrongly, or as intended, starts one more session."""


class Workspace(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)


class ApprovalTests(Workspace):
    def setUp(self) -> None:
        super().setUp()
        self.coordinator = WakeCoordinator(self.root)
        self.addCleanup(self.coordinator.close)
        self.request = self.root / "HUMAN_REQUEST.md"
        self.request.write_text("# Request req-1111\n", encoding="utf-8")
        harness = get_harness_request_path(self.root)
        harness.parent.mkdir(parents=True, exist_ok=True)
        harness.write_text(json.dumps({
            "id": "req-1111", "kind": "capability", "summary": "Install a package", "reason": "needed",
        }), encoding="utf-8")

    def test_another_id_approves_nothing_and_keeps_the_request(self) -> None:
        for wrong in ("req-9999", "no such goal"):
            result = self.coordinator.approve_human_request(wrong)
            self.assertFalse(result["ok"], wrong)
            self.assertEqual(result["approved"], [])
            self.assertTrue(self.request.exists())
            self.assertTrue(self.coordinator.has_pending_human_request())

    def test_the_command_does_not_start_the_agent_after_a_wrong_id(self) -> None:
        started: list[bool] = []
        app = SimpleNamespace(
            _command_response=lambda *a: None, _write_command=lambda *a: None,
            _start_agent=lambda: started.append(True),
        )
        LifecycleCommandHandler().handle(app, self.coordinator, "/approve req-9999")
        self.assertEqual(started, [])
        LifecycleCommandHandler().handle(app, self.coordinator, "/approve req-1111")
        self.assertEqual(started, [True])

    def test_the_right_id_is_approved(self) -> None:
        result = self.coordinator.approve_human_request("REQ-1111")
        self.assertTrue(result["ok"])
        self.assertIn("capability_request:req-1111", result["approved"])


class HeadlessTests(Workspace):
    def coordinator(self, outcomes: list[Any]) -> SimpleNamespace:
        """A coordinator that yields each outcome once, then fails the test instead of looping."""
        remaining = list(outcomes)

        def run() -> Any:
            if not remaining:
                raise AnotherSession
            outcome = remaining.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return SimpleNamespace(
            run=run, workspace=self.root, stop_requested=False, broker=SimpleNamespace(in_panic=False),
            logger=EventLogger(self.root / "actions.jsonl"), close=lambda: None,
            has_pending_human_request=lambda: False, has_runnable_goals=lambda: True,
        )

    def test_a_limited_run_ends_at_its_limit(self) -> None:
        for reason in ("max_iterations", "wall_clock_budget"):
            with patch("agent.session.headless.time.sleep"):
                self.assertEqual(run_headless(self.coordinator([SimpleNamespace(reason=reason)])), 0)

    def test_other_sessions_continue(self) -> None:
        with patch("agent.session.headless.time.sleep"), self.assertRaises(AnotherSession):
            run_headless(self.coordinator([SimpleNamespace(reason="provider_error")]))

    def test_missing_credentials_end_the_run_with_the_reason(self) -> None:
        with patch.dict("os.environ", {}, clear=True), patch("agent.session.headless.time.sleep"):
            coordinator = self.coordinator([])
            coordinator.run = lambda: LLMClient(coordinator.logger)
            self.assertEqual(run_headless(coordinator), 1)
        self.assertIn("OLLAMA_API_KEY", coordinator.logger.path.read_text(encoding="utf-8"))

    def test_stop_ends_a_run_that_keeps_failing(self) -> None:
        (self.root / "STOP").touch()
        with patch("agent.session.headless.time.sleep"):
            self.assertEqual(run_headless(self.coordinator([RuntimeError("broken")])), 0)


class RecoveryTests(Workspace):
    def test_only_items_about_the_token_allowance_are_removed(self) -> None:
        logger = EventLogger(self.root / "actions.jsonl")
        ledger = SimpleNamespace(available_tokens=lambda: 100_000)
        learning = SimpleNamespace(_load_map=lambda: {"entries": {}})
        kept = ["Test the rate limit of the local API", "Write a household budget tool", "Parse JWT tokens"]
        plan = [{"step": step, "status": "todo"} for step in kept]
        plan.append({"step": "Ask for a larger daily token budget", "status": "blocked"})
        result, changed = recover_budget_blocked_plan(plan, ledger, learning, None, logger)
        self.assertTrue(changed)
        self.assertEqual([item["step"] for item in result], kept)

    def test_blocked_display_clears_when_the_allowance_returns(self) -> None:
        for event in ({"event": "daily_token_limit_resumed"},
                      {"event": "daily_token_budget_updated", "used": 5, "reserved": 0, "cap": 100}):
            telemetry = RuntimeTelemetry()
            update_telemetry(telemetry, {"event": "daily_token_budget_blocked", "used": 100, "cap": 100})
            self.assertTrue(telemetry.daily_blocked)
            update_telemetry(telemetry, event)
            self.assertFalse(telemetry.daily_blocked)

    def test_a_damaged_log_line_does_not_hide_later_failures(self) -> None:
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "actions.jsonl").write_text(
            '{"event": "run_fai\n{"event": "run_failed", "error_type": "OSError"}\n', encoding="utf-8")
        learning = SimpleNamespace(_load_map=lambda: {"entries": {}})
        handoff = make_handoff(self.root, learning, {}, [], "report", "done")
        self.assertEqual(handoff["failures_and_lessons"], ["run_failed: OSError"])

    def test_a_damaged_line_does_not_erase_the_conversation(self) -> None:
        coordinator = WakeCoordinator(self.root)
        self.addCleanup(coordinator.close)
        chat = coordinator.conversations
        chat.path.parent.mkdir(parents=True, exist_ok=True)
        chat.path.write_text('{"role": "human", "text": "first"}\n{"role": "hum\n', encoding="utf-8")
        chat._append({"role": "human", "text": "second"})
        lines = [json.loads(line) for line in chat.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([line["text"] for line in lines], ["first", "second"])


if __name__ == "__main__":
    unittest.main()
