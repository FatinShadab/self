"""Human-owned plugin configuration read/write and enablement operations."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent.plugins.lifecycle.hashing import compute_plugin_hash
from agent.plugins.lifecycle.models import Plugin


def resolve_config_dir(workspace: Path) -> Path:
    """Locate the human-owned config directory for a workspace."""
    env_cfg = os.environ.get("SELF_CONFIG_DIR")
    if env_cfg:
        return Path(env_cfg).resolve()
    for candidate in (Path("/config"), workspace.parent / "config"):
        if candidate.is_dir():
            return candidate.resolve()
    return (workspace / "config").resolve()


def _read_config_for_update(config_file: Path) -> dict[str, Any]:
    """Read the config, refusing to replace a file that exists but cannot be parsed."""
    if config_file.exists():
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{config_file} is not valid JSON ({exc}); correct it first.") from exc
        if not isinstance(data, dict) or not isinstance(data.get("plugins", {}), dict):
            raise ValueError(f"{config_file} must hold an object with a 'plugins' object; correct it first.")
        return data
    return {"plugins": {}}


def read_config(config_file: Path) -> dict[str, Any]:
    """Read plugins.json from human config directory."""
    if not config_file.exists():
        return {"plugins": {}}
    try:
        data = json.loads(config_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"plugins": {}}
    except (OSError, json.JSONDecodeError):
        return {"plugins": {}}


def write_config(config_dir: Path, config_file: Path, data: dict[str, Any]) -> None:
    """Write plugins.json to human config directory.

    Raises PermissionError if mounted read-only.
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    tmp = config_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(config_file)


def enable_by_human(
    config_dir: Path,
    config_file: Path,
    name: str,
    plugin: Plugin | None,
) -> dict[str, Any]:
    """Enable a plugin on behalf of human operator, computing and recording hash."""
    if plugin is None:
        raise ValueError(f"Plugin '{name}' not found in shipped or workspace plugin directories.")

    plugin_hash = compute_plugin_hash(plugin.plugin_dir)
    cfg = _read_config_for_update(config_file)
    plugins_cfg = cfg.setdefault("plugins", {})
    previous = plugins_cfg.get(name, {})
    plugins_cfg[name] = {
        **(previous if isinstance(previous, dict) else {}),
        "enabled": True,
        "hash": plugin_hash,
        "enabled_at": datetime.now(timezone.utc).isoformat(),
    }
    write_config(config_dir, config_file, cfg)
    return {"name": name, "enabled": True, "hash": plugin_hash}


def disable_by_human(
    config_dir: Path,
    config_file: Path,
    name: str,
) -> dict[str, Any]:
    """Disable a plugin on behalf of human operator."""
    cfg = _read_config_for_update(config_file)
    plugins_cfg = cfg.setdefault("plugins", {})
    if name in plugins_cfg:
        plugins_cfg[name]["enabled"] = False
        plugins_cfg[name]["disabled_at"] = datetime.now(timezone.utc).isoformat()
    else:
        plugins_cfg[name] = {"enabled": False}
    write_config(config_dir, config_file, cfg)
    return {"name": name, "enabled": False}
