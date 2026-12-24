"""Headless wake execution loop without terminal UI."""
from __future__ import annotations

import time
from typing import Any

from agent.llm.llm import LLMConfigurationError

# End reasons caused by a limit the operator set for this run
RUN_LIMIT_REASONS = frozenset({"max_iterations", "wall_clock_budget"})


def run_headless(coordinator: Any) -> int:
    """Run wake sessions in the foreground until a stop, or until a limit set for the run is reached."""
    try:
        while True:
            try:
                result = coordinator.run()
            except LLMConfigurationError as exc:
                coordinator.logger.narrate(f"I cannot start: {exc}")
                return 1
            except Exception as exc:
                if coordinator.stop_requested or (coordinator.workspace / "STOP").exists():
                    break
                coordinator.logger.narrate(f"Wake coordinator failed: {type(exc).__name__}; retrying automatically.")
                time.sleep(3.0)
                continue
            if (
                (coordinator.workspace / "STOP").exists()
                or coordinator.stop_requested
                or (hasattr(coordinator, "broker") and getattr(coordinator.broker, "in_panic", False))
            ):
                break
            if getattr(result, "reason", "") in RUN_LIMIT_REASONS:
                coordinator.logger.narrate("The limit set for this run is reached; not starting another session.")
                break
            if (
                coordinator.has_pending_human_request()
                and hasattr(coordinator, "has_runnable_goals")
                and not coordinator.has_runnable_goals()
            ):
                coordinator.logger.narrate(
                    "Waiting for the human request to be resolved because no runnable goals remain; the next session will start automatically afterward."
                )
                while (
                    coordinator.has_pending_human_request()
                    and not coordinator.has_runnable_goals()
                    and not (coordinator.workspace / "STOP").exists()
                    and not coordinator.stop_requested
                ):
                    if not (coordinator.workspace / "HUMAN_REQUEST.md").exists():
                        coordinator.clear_human_request()
                        break
                    time.sleep(2.0)
                continue
            delay = 3.0 if result is not None and getattr(result, "reason", "") == "provider_error" else 0.8
            coordinator.logger.narrate("Session ended; starting the next session automatically.")
            time.sleep(delay)
    finally:
        coordinator.close()
    return 0


__all__ = [
    "RUN_LIMIT_REASONS",
    "run_headless",
]
