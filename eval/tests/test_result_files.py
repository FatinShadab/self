"""Selecting result files and reading damaged run logs."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from eval import ab_analyze, calibrate
from eval.ab_verify import _jsonl


class ResultFileTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        results = self.root / "results"
        results.mkdir()
        (results / "20261001T000000Z.json").write_text(
            json.dumps({"started_at": "2026-10-01T00:00:00Z", "scores": {}}), encoding="utf-8")
        # Written to the same directory by eval.scenario_runner, and sorted after the benchmark
        (results / "scenario_file-triage_20261002T000000Z.json").write_text('{"scenario": "x"}', encoding="utf-8")
        state = self.root / "workspace" / "state"
        state.mkdir(parents=True)
        (state / "models.json").write_text('{"base_model": "base", "models": []}', encoding="utf-8")

    def test_calibrate_reads_the_benchmark_not_a_scenario(self) -> None:
        out = io.StringIO()
        with patch.object(calibrate, "HERE", self.root), redirect_stdout(out):
            self.assertEqual(calibrate.main([str(self.root / "workspace")]), 0)
        self.assertIn("benchmark_started=2026-10-01T00:00:00Z", out.getvalue())

    def test_ab_analyze_reads_the_benchmark_not_a_scenario(self) -> None:
        runs = self.root / "ab"
        runs.mkdir()
        (runs / "r.json").write_text("{}", encoding="utf-8")
        with patch.object(ab_analyze, "HERE", self.root), patch.object(ab_analyze, "PLAN_PATH", self.root / "none"), \
                patch.object(ab_analyze, "render", return_value="") as render, redirect_stdout(io.StringIO()):
            ab_analyze.main(["--results", str(runs)])
        self.assertEqual(render.call_args.kwargs["calibration"]["started_at"], "2026-10-01T00:00:00Z")

    def test_a_partial_last_line_keeps_the_rest_of_the_log(self) -> None:
        log = self.root / "actions.jsonl"
        log.write_text('{"event": "a"}\n{"event": "b"}\n{"event": "c', encoding="utf-8")
        self.assertEqual([row["event"] for row in _jsonl(log)], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
