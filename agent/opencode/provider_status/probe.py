"""Trivial headless probe execution for opencode providers."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from agent.opencode.provider_status.classification import (
    classify_failure,
    parse_reset_time,
)
from agent.opencode.provider_status.constants import PROVIDER_ENV_VARS
from agent.opencode.provider_status.storage import load_config
from agent.opencode.sandbox import build_opencode_env, opencode_user_kwargs


def execute_probe(
    provider: str,
    binary_path: str,
    config_path: Path | None,
    runner_fn: Callable[..., subprocess.CompletedProcess],
    on_success: Callable[[str], None],
    on_failure: Callable[[str, str, str, float | None], None],
) -> bool:
    """Run a trivial headless opencode probe for *provider*.

    Probes are the ONLY way a throttled provider returns to available.
    Returns True if probe succeeded, False otherwise.
    """
    env_var = PROVIDER_ENV_VARS.get(provider, "")
    key = os.environ.get(env_var, "").strip() if env_var else ""
    if not key:
        on_failure(provider, "invalid_key", f"No API key in {env_var}", None)
        return False

    config = load_config(config_path)
    models = config.get("models", [])
    chosen_model = None
    for m in models:
        if isinstance(m, str) and m.startswith(f"{provider}/") and not m.startswith("_PLACEHOLDER"):
            chosen_model = m
            break

    cmd = [binary_path, "run", "--auto", "--standalone"]
    if chosen_model:
        cmd.extend(["--model", chosen_model])
    cmd.append("reply with the single word OK")

    # The probe is a full coding agent as well: give it an empty directory and no privileges
    try:
        with tempfile.TemporaryDirectory(prefix="opencode_probe_", ignore_cleanup_errors=True) as probe_dir:
            user_kwargs = opencode_user_kwargs()
            if user_kwargs:
                os.chown(probe_dir, user_kwargs["user"], user_kwargs["group"])
            res = runner_fn(
                cmd,
                capture_output=True,
                text=True,
                timeout=45,
                env=build_opencode_env(provider=provider),
                cwd=probe_dir,
                **user_kwargs,
            )
        output = (res.stdout or "") + " " + (res.stderr or "")
        category = classify_failure(res.returncode, output)
        if category == "ok":
            on_success(provider)
            return True
        else:
            reset_sec = parse_reset_time(output)
            on_failure(provider, category, output[:200], reset_sec)
            return False
    except subprocess.TimeoutExpired:
        on_failure(provider, "transient", "Probe timed out after 45s", None)
        return False
    except (OSError, Exception) as exc:
        on_failure(provider, "transient", f"Probe execution error: {exc}", None)
        return False
