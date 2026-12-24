"""How the loop recovers when a goal stalls: broker panic, human requests and budget stops."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent.tests.test_helpers import ensure_test_base_model

ensure_test_base_model()

from agent.body.container import ContainerBody
from agent.infra.event_log import EventLogger
from agent.infra.permission_broker import ActionRequest, PermissionBroker, PermissionLevel
from agent.infra.stop_watcher import StopWatcher
from agent.learning.plan import PlanStore
from agent.llm.llm import BudgetExceeded, LLMResult
from agent.runtime.loop import AgentConfig, AgentLoop
from agent.tools.base_tools import ToolRunner


def unanswered_calls(messages: list[dict[str, Any]]) -> set[str]:
    """Return the ids of tool calls whose next message does not start with their results."""
    missing: set[str] = set()
    for index, message in enumerate(messages):
        if message["role"] != "assistant" or not isinstance(message["content"], list):
            continue
        asked = {b["id"] for b in message["content"] if b.get("type") == "tool_use"}
        reply = messages[index + 1]["content"] if index + 1 < len(messages) else []
        answered = {b.get("tool_use_id") for b in reply if isinstance(b, dict)} if isinstance(reply, list) else set()
        missing |= asked - answered
    return missing


class ScriptedLLM:
    """Return the given turns in order, then finish; keep a copy of every request."""

    def __init__(self, *turns: list[dict[str, Any]]) -> None:
        self.turns = list(turns)
        self.requests: list[list[dict[str, Any]]] = []

    def call(self, *, messages: list[dict[str, Any]], **_: Any) -> LLMResult:
        self.requests.append(copy.deepcopy(messages))
        content = self.turns.pop(0) if self.turns else [{"type": "text", "text": "Finished."}]
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        return LLMResult(content=content, input_tokens=1, output_tokens=1, stop_reason=stop, model="fake")


def reads(count: int, prefix: str = "t") -> list[dict[str, Any]]:
    return [
        {"type": "tool_use", "id": f"{prefix}{i}", "name": "read_file", "input": {"path": f"/missing/{prefix}{i}"}}
        for i in range(count)
    ]


class StalledGoalTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        (self.workspace / "state").mkdir()
        self.logger = EventLogger(self.workspace / "logs" / "actions.jsonl")
        self.broker = PermissionBroker(workspace=self.workspace, logger=self.logger, panic_threshold=5)
        self.body = ContainerBody(workspace=self.workspace, logger=self.logger)
        self.watcher = StopWatcher(
            self.workspace, body=self.body, broker=self.broker, logger=self.logger, install_signals=False
        )
        self.runner = ToolRunner(self.logger, self.workspace, broker=self.broker, body=self.body)
        self.plan = PlanStore(self.workspace, self.logger)
        for priority, goal in ((1, "first goal"), (2, "second goal"), (3, "third goal")):
            self.plan.update_plan(action="add", goal=goal, priority=priority, reason="test", cycle=1)

    def run_loop(self, llm: ScriptedLLM, cycles: int = 1) -> Any:
        loop = AgentLoop(
            AgentConfig(
                workspace=self.workspace, max_iterations=cycles, broker=self.broker,
                stop_watcher=self.watcher,
            ),
            self.logger, llm, self.runner,
        )
        self.plan = loop.plan_store
        return loop.run()

    def test_panic_answers_every_call_and_continues(self) -> None:
        llm = ScriptedLLM(reads(7))
        summary = self.run_loop(llm)

        self.assertNotEqual(summary.reason, "stop_file")
        self.assertGreaterEqual(len(llm.requests), 2, "the run must continue after a panic")
        for request in llm.requests:
            self.assertEqual(unanswered_calls(request), set())
        self.assertFalse((self.workspace / "STOP").exists(), "the panic's own STOP must be cleared")

    def test_human_stop_during_panic_is_kept(self) -> None:
        previous = self.broker.on_panic

        def panic_then_human_stop(reason: str) -> None:
            previous(reason)
            (self.workspace / "STOP").write_text("stop now", encoding="utf-8")

        self.broker.on_panic = panic_then_human_stop
        llm = ScriptedLLM(reads(7))
        summary = self.run_loop(llm)

        self.assertEqual(summary.reason, "stop_file")
        self.assertTrue((self.workspace / "STOP").exists())
        self.assertEqual(len(llm.requests), 1, "nothing may run after a human stop")

    def test_stop_command_during_panic_is_kept(self) -> None:
        self.watcher.trigger_panic("test")
        self.watcher.request_stop("human")
        self.broker.reset_panic()
        self.assertFalse(self.watcher.recover_from_panic())
        self.assertTrue(self.watcher.is_stopped())

    def test_stop_written_before_panic_is_kept(self) -> None:
        (self.workspace / "STOP").touch()
        self.watcher.trigger_panic("test")
        self.broker.reset_panic()
        self.assertFalse(self.watcher.recover_from_panic())
        self.assertTrue((self.workspace / "STOP").exists())

    def test_human_request_answers_every_call_and_names_the_paused_goal(self) -> None:
        def ask(**_: Any) -> dict[str, Any]:
            (self.workspace / "HUMAN_REQUEST.md").write_text("May I?", encoding="utf-8")
            return {"ok": True}

        self.runner.read_file = ask
        llm = ScriptedLLM(reads(3))
        self.run_loop(llm)

        self.assertGreaterEqual(len(llm.requests), 2)
        for request in llm.requests:
            self.assertEqual(unanswered_calls(request), set())
        notices = [
            block["text"] for message in llm.requests[1] if isinstance(message["content"], list)
            for block in message["content"] if block.get("type") == "text" and "System Notice" in block["text"]
        ]
        self.assertEqual(len(notices), 1)
        self.assertIn("Goal 'first goal' paused", notices[0])
        self.assertIn("next available goal: 'second goal'", notices[0])

    def test_waiting_request_does_not_pause_later_goals(self) -> None:
        asked = False

        def ask_once(**_: Any) -> dict[str, Any]:
            nonlocal asked
            if not asked:
                asked = True
                (self.workspace / "HUMAN_REQUEST.md").write_text("May I?", encoding="utf-8")
            return {"ok": True}

        self.runner.read_file = ask_once
        llm = ScriptedLLM(reads(1, "a"), reads(1, "b"), reads(1, "c"))
        self.run_loop(llm)

        paused = {item["goal"] for item in self.plan.items if item.get("status") in {"paused", "blocked"}}
        self.assertEqual(paused, {"first goal"})

    def test_call_stopped_by_the_budget_is_answered(self) -> None:
        calls = 0

        def over_budget(**_: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise BudgetExceeded("daily limit")
            return {"ok": True}

        self.runner.read_file = over_budget
        llm = ScriptedLLM(reads(2))
        loop_pause = AgentLoop._pause_until_daily_reset
        AgentLoop._pause_until_daily_reset = lambda self, *a, **k: None
        self.addCleanup(setattr, AgentLoop, "_pause_until_daily_reset", loop_pause)
        self.run_loop(llm)

        self.assertGreaterEqual(len(llm.requests), 2)
        for request in llm.requests:
            self.assertEqual(unanswered_calls(request), set())


class BrokerRecordTests(unittest.TestCase):
    def test_execution_reported_with_ok_is_logged_correctly(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            logger = EventLogger(Path(temp) / "actions.jsonl")
            broker = PermissionBroker(workspace=temp, logger=logger, panic_threshold=2)
            request = ActionRequest(action="x", source="core", level=PermissionLevel.L0, params={})
            broker.record_execution(request, ok=False)
            broker.record_execution(request, ok=False)
            events = [json.loads(line) for line in logger.path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([e["success"] for e in events if e["event"] == "action_executed"], [False, False])
            self.assertTrue(broker.in_panic)


if __name__ == "__main__":
    unittest.main()
