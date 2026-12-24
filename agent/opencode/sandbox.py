"""Sandbox creation, scope checks, environment isolation, and safeguard enforcement.

Creates isolated copies of the repository for delegated coding tasks, verifies that
changes remain strictly within allowed roots, and executes subprocesses under an
unprivileged user when running in a privileged container.
"""
from __future__ import annotations

import hashlib
import logging
import os
import posixpath
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("agent.opencode.sandbox")

# Default allowed write roots for opencode delegations.
DEFAULT_ALLOWED_ROOTS = [
    "workspace/tools",
    "workspace/plugin_dev",
    "workspace/plugins",
    "workspace/scratch",
    "tools",
    "plugin_dev",
    "plugins",
    "scratch",
]

# Patterns and directories excluded when copying repository into the sandbox.
SANDBOX_EXCLUDED_DIRS = {
    ".git",
    "vendor",
    "state",
    "sandboxes",
    "__pycache__",
    ".pytest_cache",
}

SANDBOX_EXCLUDED_REL_PATHS = {
    "scripts/opencode",
    "agent/opencode",
    "workspace/state",
    "workspace/memory",
    "workspace/logs",
    "workspace/self",
}

# Interpreter caches appear as a side effect of running code; they are never part of a change.
IGNORED_CHANGE_DIRS = {"__pycache__", ".pytest_cache"}

SYMLINK_PREFIX = "symlink:"
STOPPED_EXIT_CODE = 130

# Protected paths that Self's own file writing tools must refuse.
PROTECTED_WRITE_PATHS = [
    ".env",
    "scripts/opencode",
    "agent/opencode",
    "config",
]


def is_protected_path(path: str | Path, workspace: Path | None = None) -> bool:
    """Return True if *path* matches any protected file or directory pattern."""
    p = Path(path)
    # Check normalized string representation
    norm = str(p).replace("\\", "/").strip()
    norm_lower = norm.lower()

    # 1. Any .env file
    name = p.name.lower()
    if name == ".env" or name.startswith(".env."):
        return True

    # 2. Any lock files or human request pause files
    if (
        name.endswith(".lock")
        or name.endswith(".lock.json")
        or name == "human_request.md"
        or name == "pending_human_request.json"
        or ".self_harness" in norm_lower
    ):
        return True

    # 3. Opencode scripts and wrapper subpackage
    if "scripts/opencode" in norm_lower or "agent/opencode" in norm_lower:
        return True

    # 4. Config directory
    parts = p.parts
    if "config" in parts:
        return True

    # 5. Opencode status state files
    if "opencode_status.json" in name or "opencode_delegations.json" in name:
        return True

    # 6. Check relative to workspace if given
    if workspace:
        try:
            rel = p.resolve().relative_to(workspace.resolve())
            rel_str = str(rel).replace("\\", "/").lower()
            if any(rel_str == prot or rel_str.startswith(f"{prot}/") for prot in ("scripts/opencode", "agent/opencode", "config")):
                return True
        except (ValueError, OSError):
            pass

    return False


def build_opencode_env(
    provider: str | None = None,
    base_env: dict[str, str] | None = None,
    config_dir: str | Path = "/opt/opencode/config",
    opencode_home: str | Path = "/home/opencode",
) -> dict[str, str]:
    """Construct a minimal, sanitized environment for the opencode subprocess.

    Passes ONLY PATH, LANG, HOME, OPENCODE_CONFIG_DIR, and the mapped
    API keys. Never passes Self's own provider keys or other parent variables.
    """
    source = base_env if base_env is not None else os.environ

    # Resolve home directory for opencode
    home_dir = str(opencode_home) if Path(str(opencode_home)).is_dir() else str(Path.home())

    clean_env: dict[str, str] = {
        "PATH": source.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": source.get("LANG", "C.UTF-8"),
        "HOME": home_dir,
        "OPENCODE_CONFIG_DIR": str(config_dir),
    }

    # Pass test simulation mode if present
    if "FAKE_OPENCODE_MODE" in source:
        clean_env["FAKE_OPENCODE_MODE"] = source["FAKE_OPENCODE_MODE"]

    # Map the 3 namespaced keys to standard names
    key_mappings = {
        "groq": ("OPENCODE_GROQ_API_KEY", "GROQ_API_KEY"),
        "google": ("OPENCODE_GOOGLE_API_KEY", "GEMINI_API_KEY"),
        "huggingface": ("OPENCODE_HF_TOKEN", "HF_TOKEN"),
    }

    if provider:
        mapping = key_mappings.get(provider.lower())
        if mapping:
            namespaced_var, standard_var = mapping
            val = source.get(namespaced_var, "").strip()
            if val:
                clean_env[standard_var] = val
    else:
        for namespaced_var, standard_var in key_mappings.values():
            val = source.get(namespaced_var, "").strip()
            if val:
                clean_env[standard_var] = val

    return clean_env


def compute_file_hash(path: Path) -> str:
    """Compute SHA-256 digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_manifest(root: Path) -> dict[str, str]:
    """Walk *root* and return a mapping of normalized relative path to sha256.

    Links are recorded as links and never followed: the harness runs as root and
    would otherwise read files the unprivileged coding agent cannot.
    """
    manifest: dict[str, str] = {}
    for p in root.rglob("*"):
        try:
            rel_path = p.relative_to(root)
            if IGNORED_CHANGE_DIRS.intersection(rel_path.parts):
                continue
            if p.is_symlink():
                manifest[rel_path.as_posix()] = f"{SYMLINK_PREFIX}{os.readlink(p)}"
            elif p.is_file():
                manifest[rel_path.as_posix()] = compute_file_hash(p)
        except (OSError, ValueError):
            pass
    return manifest


def normalize_scope_path(path: str) -> str:
    """Normalize a repository path; "workspace/tools" and "tools" name the same root."""
    norm = posixpath.normpath(str(path).replace("\\", "/").strip("/") or ".")
    return norm.removeprefix("workspace/")


def is_within_roots(path: str, roots: list[str]) -> bool:
    """Return True if *path* is one of *roots* or lies below one of them."""
    norm = normalize_scope_path(path)
    return any(
        norm == root or norm.startswith(f"{root}/")
        for root in map(normalize_scope_path, roots)
    )


def opencode_user_kwargs() -> dict[str, Any]:
    """Return subprocess arguments that drop root to the opencode user, or {} if not possible."""
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return {}
    try:
        import pwd
        pw = pwd.getpwnam("opencode")
    except (KeyError, ImportError):
        return {}
    return {"user": pw.pw_uid, "group": pw.pw_gid, "extra_groups": []}


def _should_exclude(rel_path: str) -> bool:
    """Return True if relative path should be excluded from sandbox copy."""
    norm = rel_path.replace("\\", "/").strip("/")
    parts = norm.split("/")

    # Exclude .env and any .env.*
    filename = parts[-1].lower()
    if filename == ".env" or filename.startswith(".env."):
        return True

    # Exclude blacklisted directory names anywhere in path
    for excluded_dir in SANDBOX_EXCLUDED_DIRS:
        if excluded_dir in parts:
            return True

    # Exclude specific relative path prefixes
    for excluded_prefix in SANDBOX_EXCLUDED_REL_PATHS:
        if norm == excluded_prefix or norm.startswith(f"{excluded_prefix}/"):
            return True

    return False


class SandboxManager:
    """Manages creation, execution, scope verification, and cleanup of sandboxes."""

    def __init__(
        self,
        repo_root: str | Path | None = None,
        sandboxes_dir: str | Path | None = None,
        allowed_roots: list[str] | None = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root else Path.cwd()
        self.sandboxes_dir = (
            Path(sandboxes_dir)
            if sandboxes_dir
            else self.repo_root / "workspace" / "sandboxes"
        )
        self.stop_file = self.repo_root / "STOP"
        self.allowed_roots = list(allowed_roots) if allowed_roots is not None else list(DEFAULT_ALLOWED_ROOTS)

    def create_sandbox(self, delegation_id: str) -> tuple[Path, dict[str, str]]:
        """Create a sandbox copy of repo_root, excluding sensitive paths.

        Returns (sandbox_path, initial_manifest).
        """
        self.sandboxes_dir.mkdir(parents=True, exist_ok=True)
        sandbox_path = self.sandboxes_dir / f"sandbox_{delegation_id}"
        if sandbox_path.exists():
            shutil.rmtree(sandbox_path, ignore_errors=True)
        sandbox_path.mkdir(parents=True, exist_ok=True)

        # Copy allowed files from repo_root
        resolved_sandboxes = self.sandboxes_dir.resolve()
        resolved_root = self.repo_root.resolve()
        for src_path in self.repo_root.rglob("*"):
            if not src_path.is_file():
                continue
            try:
                if src_path.resolve().is_relative_to(resolved_sandboxes):
                    continue
            except (ValueError, OSError):
                pass
            try:
                rel = src_path.relative_to(self.repo_root).as_posix()
            except ValueError:
                continue

            if _should_exclude(rel):
                continue
            if src_path.is_symlink():
                # Copying follows the link, so its target must be allowed as well
                target = src_path.resolve()
                if not target.is_relative_to(resolved_root) or _should_exclude(
                    target.relative_to(resolved_root).as_posix()
                ):
                    continue

            dest_path = sandbox_path / rel
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src_path, dest_path)
            except OSError as exc:
                logger.warning("Could not copy %s into sandbox: %s", src_path, exc)

        # Compute initial manifest
        manifest = compute_manifest(sandbox_path)

        # Attempt to set ownership to unprivileged opencode user if running as root
        self._chown_to_opencode_if_root(sandbox_path)

        return sandbox_path, manifest

    def _chown_to_opencode_if_root(self, path: Path) -> str:
        """If root on POSIX, chown *path* to opencode:opencode."""
        if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
            return "none"
        try:
            import pwd
            pw = pwd.getpwnam("opencode")
            uid, gid = pw.pw_uid, pw.pw_gid
            for root_dir, dirnames, filenames in os.walk(str(path)):
                os.chown(root_dir, uid, gid)
                for f in filenames:
                    os.chown(os.path.join(root_dir, f), uid, gid)
            return "user:opencode"
        except (KeyError, OSError, ImportError):
            return "none"

    def check_scope(
        self,
        sandbox_path: Path,
        initial_manifest: dict[str, str],
        allowed_roots: list[str] | None = None,
    ) -> tuple[bool, dict[str, list[str]]]:
        """Compare sandbox files against manifest.

        Returns (is_clean, {"added": [...], "modified": [...], "deleted": [...]}).
        If any changed file is outside allowed_roots or is a symbolic link, is_clean is False.
        """
        effective_allowed = self.allowed_roots if allowed_roots is None else allowed_roots
        current_manifest = compute_manifest(sandbox_path)

        added: list[str] = []
        modified: list[str] = []
        deleted: list[str] = []

        # Check added and modified
        for path_rel, new_hash in current_manifest.items():
            if path_rel not in initial_manifest:
                added.append(path_rel)
            elif initial_manifest[path_rel] != new_hash:
                modified.append(path_rel)

        # Check deleted
        for path_rel in initial_manifest:
            if path_rel not in current_manifest:
                deleted.append(path_rel)

        all_changes = added + modified + deleted
        is_clean = True

        for changed in all_changes:
            if not is_within_roots(changed, effective_allowed):
                is_clean = False
                logger.warning("Scope violation: file changed outside allowed roots: %s", changed)
            elif current_manifest.get(changed, "").startswith(SYMLINK_PREFIX):
                is_clean = False
                logger.warning("Scope violation: symbolic link created: %s", changed)

        return is_clean, {
            "added": sorted(added),
            "modified": sorted(modified),
            "deleted": sorted(deleted),
        }

    def run_in_sandbox(
        self,
        cmd: list[str] | str,
        sandbox_path: Path,
        env: dict[str, str],
        timeout_seconds: int = 1800,
        shell: bool = False,
    ) -> tuple[subprocess.CompletedProcess, str]:
        """Execute a command inside the sandbox as unprivileged user if possible.

        Returns (completed_process, isolation_level). The exit code is 124 on timeout and
        STOPPED_EXIT_CODE when the STOP file appears; either way every descendant is killed.
        """
        user_kwargs = opencode_user_kwargs()
        isolation = "user:opencode" if user_kwargs else "none"
        process = subprocess.Popen(
            cmd,
            cwd=str(sandbox_path),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            shell=shell,
            start_new_session=True,
            **user_kwargs,
        )

        def kill_all() -> None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except (ProcessLookupError, PermissionError):
                pass

        deadline = time.monotonic() + timeout_seconds
        halted: tuple[int, str] | None = None
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if self.stop_requested():
                        halted = (STOPPED_EXIT_CODE, "Stopped: STOP file detected.")
                    elif time.monotonic() >= deadline:
                        halted = (124, f"Timed out after {timeout_seconds} seconds.")
                    if halted is None:
                        continue
                    kill_all()
                    try:
                        stdout, stderr = process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        stdout, stderr = "", ""
                    break
        finally:
            kill_all()

        if halted is not None:
            code, note = halted
            return subprocess.CompletedProcess(cmd, code, stdout, f"{stderr}\n{note}".strip()), isolation
        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr), isolation

    def stop_requested(self) -> bool:
        """Return True if the operator's STOP file is present."""
        return self.stop_file.exists()

    def cleanup_old_sandboxes(self, max_age_days: int = 7) -> int:
        """Delete sandboxes older than max_age_days. Returns count of removed sandboxes."""
        if not self.sandboxes_dir.exists():
            return 0

        cutoff = time.time() - (max_age_days * 86400)
        removed = 0

        for item in self.sandboxes_dir.iterdir():
            if item.is_dir() and item.name.startswith("sandbox_"):
                try:
                    mtime = item.stat().st_mtime
                    if mtime < cutoff:
                        shutil.rmtree(item, ignore_errors=True)
                        removed += 1
                except (OSError, FileNotFoundError):
                    pass

        return removed
