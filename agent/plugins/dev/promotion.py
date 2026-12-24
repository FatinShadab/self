"""Human-only plugin promotion from draft directory to installed plugins."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Callable

from agent.infra.event_log import EventLogger
from agent.plugins.dev.environment import now_utc
from agent.plugins.lifecycle.configuration import (
    _read_config_for_update,
    resolve_config_dir,
    write_config,
)


def promote_draft_by_human(
    dev_dir: Path,
    plugins_dir: Path,
    workspace: Path,
    logger: EventLogger,
    validate_fn: Callable[[str], dict[str, Any]],
    name: str,
) -> dict[str, Any]:
    """Human-only promotion: copies validated draft to workspace/plugins/ as DISABLED."""
    clean_name = str(name).strip()
    draft_dir = dev_dir / clean_name
    target_dir = plugins_dir / clean_name

    if not draft_dir.exists():
        return {"ok": False, "error": f"Draft '{clean_name}' does not exist in workspace/plugin_dev/."}

    val_res = validate_fn(clean_name)
    if not val_res.get("valid"):
        return {
            "ok": False,
            "error": f"Cannot promote plugin '{clean_name}': validation failed:\n" + "\n".join(val_res.get("errors", [])),
        }

    config_dir = resolve_config_dir(workspace)
    cfg_file = config_dir / "plugins.json"
    try:
        cfg_data = _read_config_for_update(cfg_file)
    except ValueError as exc:
        return {"ok": False, "error": f"Cannot promote plugin '{clean_name}': {exc}"}

    # Replace the code of an earlier version but keep the data it has saved in state/
    if target_dir.exists():
        for entry in target_dir.iterdir():
            if entry.name == "state":
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()

    def ignored(directory: str, names: list[str]) -> set[str]:
        skip = set(shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".git*")(directory, names))
        if Path(directory) == draft_dir and (target_dir / "state").exists():
            skip.add("state")
        return skip

    shutil.copytree(draft_dir, target_dir, ignore=ignored, dirs_exist_ok=True)

    plugins_entry = cfg_data.setdefault("plugins", {})
    plugins_entry[clean_name] = {
        "enabled": False,
        "promoted_at": now_utc(),
        "status": "DISABLED",
    }

    try:
        write_config(config_dir, cfg_file, cfg_data)
    except OSError:
        pass  # Read-only in the container; a changed hash keeps the new code from loading anyway

    diff_text = ""
    packet_file = draft_dir / "review_packet.json"
    if packet_file.exists():
        try:
            packet = json.loads(packet_file.read_text(encoding="utf-8"))
            diff_text = packet.get("diff", "")
        except Exception:
            pass

    logger.log("plugin_promoted", name=clean_name, target=str(target_dir))

    return {
        "ok": True,
        "name": clean_name,
        "target": str(target_dir),
        "status": "DISABLED",
        "diff": diff_text,
        "permission_summary": val_res.get("permission_summary"),
    }
