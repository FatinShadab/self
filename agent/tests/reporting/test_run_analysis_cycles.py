"""Token and cycle attribution in the run-log analyser."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent.reporting.run_analysis import analyze_run


def cycle(number: int, tokens: int, **extra: Any) -> list[dict[str, Any]]:
    """A cycle as the harness logs it: token events carry no cycle number."""
    return [
        {"event": "cycle_started", "cycle": number},
        {"event": "llm_call_completed", "call_input_tokens": tokens, "call_output_tokens": 0},
        {"event": "token_spend", "input_tokens": tokens, "output_tokens": 0, "total_tokens": tokens},
        {"event": "cycle_completed", "cycle": number, **extra},
    ]


class RunAnalysisCycleTests(unittest.TestCase):
    def analyse(self, events: list[dict[str, Any]], **options: Any) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "actions.jsonl"
            path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
            return analyze_run(temp, log_file_override=path, **options)

    def test_restarted_numbering_and_unnumbered_tokens(self) -> None:
        events = [
            {"event": "run_started"}, *cycle(1, 100), *cycle(2, 200),
            {"event": "run_started"}, *cycle(1, 1000),
        ]
        result = self.analyse(events)
        rows = result["tokens"]["by_cycle"]
        self.assertEqual([(r["run"], r["cycle"], r["total_tokens"]) for r in rows],
                         [(1, 1, 100), (1, 2, 200), (2, 1, 1000)])
        self.assertEqual(result["tokens"]["total_spent"], 1300, "each call must be counted once")

    def test_calls_through_the_brain_router_are_counted(self) -> None:
        events = [{"event": "run_started"}, *cycle(1, 100)]
        events.insert(2, {"event": "provider_call_completed", "input_tokens": 30, "output_tokens": 5})
        self.assertEqual(self.analyse(events)["tokens"]["total_spent"], 135)

    def test_only_the_latest_cycles_are_analysed(self) -> None:
        events = [{"event": "run_started"}]
        for number in range(1, 6):
            events += cycle(number, number)
        result = self.analyse(events, max_cycles=2)
        self.assertEqual([r["cycle"] for r in result["tokens"]["by_cycle"]], [4, 5])
        self.assertEqual(result["cycles_in_log"], 5)

    def test_late_reflection_does_not_reopen_a_cycle(self) -> None:
        events = [
            {"event": "run_started"}, *cycle(1, 10),
            {"event": "reflection_completed", "cycle": 1},
            {"event": "llm_call_completed", "call_input_tokens": 7, "call_output_tokens": 0},
            *cycle(2, 20),
        ]
        result = self.analyse(events)
        self.assertEqual([r["total_tokens"] for r in result["tokens"]["by_cycle"]], [10, 20])
        self.assertEqual(result["tokens"]["outside_cycles"], 7)


if __name__ == "__main__":
    unittest.main()
