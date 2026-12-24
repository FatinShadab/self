"""Regression tests for plugin re-approval, hashing, promotion, validation and review."""
from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from agent.infra.event_log import EventLogger
from agent.infra.permission_broker import PermissionBroker
from agent.plugins.manager import PluginManager, compute_plugin_hash
from agent.plugins.self_dev import PluginDevManager
from agent.tools.base_tools import ToolRunner


def manifest(name: str, **changes: Any) -> dict[str, Any]:
    return {
        "name": name, "version": "0.1.0", "core_api": ">=1.0.0,<2.0.0", "kind": "skill",
        "description": "Test plugin", "tools": [{"name": "ping", "description": "ping"}],
        "sensors": [], "actions": [], "starting_goal_seeds": [], "embodiment": "Test embodiment", **changes,
    }


class PluginSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "workspace"
        self.config = self.root / "config"
        self.config.mkdir()
        self.workspace.mkdir()
        patcher = patch.dict(os.environ, {"SELF_CONFIG_DIR": str(self.config)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logger = EventLogger(self.workspace / "logs" / "actions.jsonl")
        self.manager = PluginManager(self.workspace, self.config, self.root / "none", self.logger)

    def write_plugin(self, folder: str, name: str, code: str | None, **changes: Any) -> Path:
        target = self.workspace / folder / name
        (target / "tests").mkdir(parents=True, exist_ok=True)
        (target / "plugin.json").write_text(json.dumps(manifest(name, **changes)), encoding="utf-8")
        if code is not None:
            (target / "plugin.py").write_text(code, encoding="utf-8")
        (target / "tests" / "test_x.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n", encoding="utf-8")
        return target

    def pin(self, name: str, folder: Path) -> None:
        """Approve a plugin as the documentation says: by editing the file on the host."""
        entry = {"enabled": True, "hash": compute_plugin_hash(folder)}
        (self.config / "plugins.json").write_text(json.dumps({"plugins": {name: entry}}), encoding="utf-8")

    def test_host_edit_reapproves_a_refused_plugin_without_a_restart(self) -> None:
        folder = self.write_plugin("plugins", "p", "def ping(): return {'v': 1}\n")
        self.pin("p", folder)
        self.manager.sync_at_cycle_boundary()
        (folder / "plugin.py").write_text("def ping(): return {'v': 2}\n", encoding="utf-8")
        self.manager.sync_at_cycle_boundary()
        self.manager.sync_at_cycle_boundary()
        self.assertNotIn("p", self.manager.active_plugins)
        self.assertEqual(self.logger.path.read_text(encoding="utf-8").count('"plugin_hash_mismatch"'), 1)
        self.pin("p", folder)
        self.manager.sync_at_cycle_boundary()
        self.assertEqual(self.manager.execute_plugin_tool("p.ping", {}).get("v"), 2)

    def test_mismatch_suspends_the_plugins_goals(self) -> None:
        folder = self.write_plugin("plugins", "p", "def ping(): return {}\n")
        self.pin("p", folder)
        suspended: list[str] = []
        plan = SimpleNamespace(suspend_plugin_goals=suspended.append, resume_plugin_goals=lambda name: None)
        self.manager.sync_at_cycle_boundary(plan_store=plan)
        (folder / "plugin.py").write_text("changed = 1\n", encoding="utf-8")
        self.manager.sync_at_cycle_boundary(plan_store=plan)
        self.assertIn("p", suspended)

    def test_cached_bytecode_cannot_replace_the_pinned_source(self) -> None:
        folder = self.write_plugin("plugins", "p", "def ping(): return {'v': 1}\n")
        source = folder / "plugin.py"
        self.pin("p", folder)
        stat = source.stat()
        other = self.root / "other.py"
        other.write_text("def ping(): return {'v': 6}\n", encoding="utf-8")
        os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(other.stat().st_size, stat.st_size)
        cached = Path(importlib.util.cache_from_source(str(source)))
        py_compile.compile(str(other), cfile=str(cached), doraise=True)
        self.manager.sync_at_cycle_boundary()
        self.assertEqual(self.manager.execute_plugin_tool("p.ping", {}).get("v"), 1)

    def test_tool_without_code_does_not_report_success(self) -> None:
        folder = self.write_plugin("plugins", "p", None)
        self.pin("p", folder)
        self.manager.sync_at_cycle_boundary()
        self.assertFalse(self.manager.execute_plugin_tool("p.ping", {})["ok"])

    def test_one_call_counts_once_against_the_rate_limit(self) -> None:
        action = {"name": "ping", "description": "", "risk_class": "reads", "reversible": True,
                  "required_permission_level": "L0"}
        folder = self.write_plugin("plugins", "p", "def ping(): return {}\n", actions=[action])
        self.pin("p", folder)
        broker = PermissionBroker(self.workspace, self.config, logger=self.logger)
        self.manager.broker = broker
        runner = ToolRunner(self.logger, self.workspace, broker=broker)
        runner.plugins = self.manager
        self.manager.sync_at_cycle_boundary()
        self.assertTrue(runner.execute("p.ping", {})["ok"])
        self.assertEqual(self.logger.path.read_text(encoding="utf-8").count('"action_requested"'), 1)

    def test_promoting_again_keeps_saved_state(self) -> None:
        dev = PluginDevManager(self.workspace, self.logger)
        self.write_plugin("plugin_dev", "p", "def ping(): return {}\n")
        self.assertTrue(dev.promote_draft_by_human("p")["ok"])
        installed = self.workspace / "plugins" / "p"
        (installed / "state").mkdir()
        (installed / "state" / "data.json").write_text("{}", encoding="utf-8")
        (installed / "leftover.py").write_text("", encoding="utf-8")
        self.assertTrue(dev.promote_draft_by_human("p")["ok"])
        self.assertTrue((installed / "state" / "data.json").exists())
        self.assertFalse((installed / "leftover.py").exists())

    def test_unreadable_config_is_never_overwritten(self) -> None:
        config = self.config / "plugins.json"
        config.write_text('{"plugins": {"a": {"enabled": true},}}', encoding="utf-8")
        before = config.read_text(encoding="utf-8")
        self.write_plugin("plugins", "p", "")
        self.write_plugin("plugin_dev", "q", "")
        with self.assertRaises(ValueError):
            self.manager.enable_by_human("p")
        with self.assertRaises(ValueError):
            self.manager.disable_by_human("p")
        self.assertFalse(PluginDevManager(self.workspace, self.logger).promote_draft_by_human("q")["ok"])
        self.assertEqual(config.read_text(encoding="utf-8"), before)

    def test_validator_refuses_what_the_loader_refuses(self) -> None:
        dev = PluginDevManager(self.workspace, self.logger)
        for changes in ({"version": ""}, {"embodiment": ""}, {"core_api": "abc"}, {"sensors": 5}):
            with self.subTest(changes=changes):
                self.write_plugin("plugin_dev", "p", "", **changes)
                self.assertFalse(dev.validate_plugin("p")["valid"])

    def test_validator_finds_process_calls_of_the_os_module(self) -> None:
        dev = PluginDevManager(self.workspace, self.logger)
        for code in ("import os\nos.system('id')\n", "import os as o\no.popen('id')\n", "from os import execv\n"):
            with self.subTest(code=code):
                self.write_plugin("plugin_dev", "p", code)
                self.assertFalse(dev.validate_plugin("p")["valid"])
        self.write_plugin("plugin_dev", "p", "import os\nprint(os.path.join('a', 'b'))\n")
        self.assertTrue(dev.validate_plugin("p")["valid"])

    def test_critic_sees_all_code_or_the_review_is_refused(self) -> None:
        seen: list[str] = []

        def approve(**request: Any) -> Any:
            seen.append(request["messages"][0]["content"])
            return SimpleNamespace(content=[{"type": "text", "text": '{"approved": true, "issues": []}'}])

        dev = PluginDevManager(self.workspace, self.logger, review_call=approve)
        draft = self.write_plugin("plugin_dev", "p", "x = 1\n" * 3000 + "LAST_LINE = 1\n")
        (draft / "helper.py").write_text("HELPER = 1\n", encoding="utf-8")
        self.assertTrue(dev.request_plugin_review("p")["approved"])
        self.assertIn("LAST_LINE", seen[0])
        self.assertIn("HELPER", seen[0])
        (draft / "huge.py").write_text("y = 1\n" * 20_000, encoding="utf-8")
        self.assertFalse(dev.request_plugin_review("p")["ok"])


if __name__ == "__main__":
    unittest.main()
