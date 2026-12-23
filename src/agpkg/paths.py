"""Isolated path resolution and secret-safe persistence helpers for agpkg."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agpkg.errors import AgpkgError, RecipeValidationError, RunStateError
from agpkg.redaction import (
    collect_sorted_env_secrets,
    redact_secrets,
    redact_text_with_secrets,
)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_run_id(run_id: str) -> str:
    """Validate run_id to prevent path traversal outside $AGPKG_HOME/runs/."""
    if not isinstance(run_id, str):
        raise RunStateError(f"Invalid run_id {run_id!r}: must be a string")
    if (
        not run_id
        or run_id in (".", "..")
        or "/" in run_id
        or "\\" in run_id
        or "\x00" in run_id
        or ".." in run_id
        or not RUN_ID_RE.match(run_id)
    ):
        raise RunStateError(
            f"Invalid run_id {run_id!r}: must match {RUN_ID_RE.pattern} without path separators"
        )
    return run_id


def get_agpkg_home(override: Path | None = None) -> Path:
    """Resolve AGPKG_HOME without touching ~/.claude, ~/.gemini, or ~/.config."""
    if override is not None:
        return override.expanduser().resolve()
    env_val = os.environ.get("AGPKG_HOME", "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return (Path.home() / ".agpkg").resolve()


def get_store_dir(agpkg_home: Path | None = None) -> Path:
    return get_agpkg_home(agpkg_home) / "store"


def get_envs_dir(agpkg_home: Path | None = None) -> Path:
    return get_agpkg_home(agpkg_home) / "envs"


def get_runs_dir(agpkg_home: Path | None = None) -> Path:
    return get_agpkg_home(agpkg_home) / "runs"


def run_dir_for(run_id: str, agpkg_home: Path | None = None) -> Path:
    """Resolve a validated run directory strictly inside $AGPKG_HOME/runs/."""
    cleaned = validate_run_id(run_id)
    runs_root = get_runs_dir(agpkg_home).resolve()
    target = (runs_root / cleaned).resolve()
    if target.parent != runs_root:
        raise RunStateError(f"Invalid run_id {run_id!r}: escapes runs directory")
    return target


def get_cache_dir(agpkg_home: Path | None = None) -> Path:
    return get_agpkg_home(agpkg_home) / "cache"


def installed_recipes_dir(agpkg_home: Path | None = None) -> Path:
    """Return the user-installed remote/third-party recipes directory under $AGPKG_HOME."""
    return get_agpkg_home(agpkg_home) / "recipes" / "installed"


def get_registry_dir(agpkg_home: Path | None = None) -> Path:
    """Return the user-scoped flow/agent registry directory under $AGPKG_HOME/registry."""
    return get_agpkg_home(agpkg_home) / "registry"


def get_flows_dir(agpkg_home: Path | None = None) -> Path:
    """Return the shared global workflows directory under $AGPKG_HOME/flows."""
    return get_agpkg_home(agpkg_home) / "flows"


def get_flow_workspace_dir(target_root: Path) -> Path:
    """Return the project-local fixed registry workspace root (``<target>/.agpkg``)."""
    raw_target = Path(target_root).expanduser()
    if raw_target.is_symlink():
        raise RecipeValidationError(f"Refusing symlinked flow workspace target: {raw_target}")
    if raw_target.name != ".agpkg" and (raw_target / ".agpkg").is_symlink():
        raise RecipeValidationError(
            f"Refusing symlinked flow workspace root: {raw_target / '.agpkg'}"
        )
    resolved = raw_target.resolve()
    if resolved.name == ".agpkg":
        return resolved
    candidate = resolved / ".agpkg"
    if candidate.is_symlink():
        raise RecipeValidationError(f"Refusing symlinked flow workspace root: {candidate}")
    return candidate


def sha256_bytes(data: bytes) -> str:
    """Return the lowercase hex SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def ensure_agpkg_layout(agpkg_home: Path | None = None) -> Path:
    """Ensure store/, envs/, runs/, cache/, flows/ exist under AGPKG_HOME."""
    root = get_agpkg_home(agpkg_home)
    for sub in ("store", "envs", "runs", "cache", "flows"):
        sub_dir = root / sub
        if sub_dir.is_symlink():
            raise AgpkgError(f"Refusing symlinked AGPKG_HOME directory: {sub_dir}")
        sub_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if sub == "flows":
            os.chmod(sub_dir, 0o700)
    return root


def dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    """Deduplicate non-empty strings while preserving insertion order."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def sanitize_json_value(value: Any) -> Any:
    """Recursively redact secrets in any JSON-serializable structure (including dict keys)."""
    sorted_secrets = collect_sorted_env_secrets()

    def _walk(item: Any) -> Any:
        if isinstance(item, str):
            return redact_text_with_secrets(item, sorted_secrets)
        if isinstance(item, list):
            return [_walk(x) for x in item]
        if isinstance(item, tuple):
            return [_walk(x) for x in item]
        if isinstance(item, dict):
            return {
                redact_text_with_secrets(str(k), sorted_secrets): _walk(v)
                for k, v in item.items()
            }
        return item

    return _walk(value)


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file and replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
    except BaseException:
        if tmp_path.exists() or tmp_path.is_symlink():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise


def atomic_write_private_bytes(path: Path, data: bytes) -> None:
    """Atomically write raw bytes with mode 0600 from creation (refusing symlinks)."""
    if path.is_symlink():
        raise RunStateError(f"Refusing symlinked destination path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_path: Path | None = None
    fd = -1
    for _ in range(8):
        cand = path.parent / f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:16]}"
        try:
            fd = os.open(cand, flags, 0o600)
            tmp_path = cand
            break
        except FileExistsError:
            continue
    if tmp_path is None or fd < 0:
        raise OSError(f"Failed to create unique private temp file for {path}")
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(data)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            if tmp_path.exists() or tmp_path.is_symlink():
                tmp_path.unlink()
        raise


def atomic_write_private_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text with mode 0600 from creation (no 0644 -> 0600 window)."""
    atomic_write_private_bytes(path, text.encode("utf-8"))


def is_same_or_parent(parent: Path, child: Path) -> bool:
    """Return True if child equals parent or is strictly inside parent."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def has_symlink_ancestor(base: Path, target: Path) -> bool:
    """Return True if target or any intermediate component under base is a symlink."""
    try:
        rel = target.relative_to(base)
    except ValueError:
        return True
    current = base
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def validate_run_artifact_path(
    path: Path,
    run_dir: Path,
    *,
    label: str = "artifact",
) -> Path:
    """Resolve a run artifact path strictly inside ``run_dir`` without following symlinks."""
    resolved_run_dir = run_dir.resolve()
    if path.is_symlink():
        raise RunStateError(f"Refusing symlinked {label}: {path}")
    resolved = path.resolve()
    if not is_same_or_parent(resolved_run_dir, resolved):
        raise RunStateError(
            f"Refusing {label} outside run directory {resolved_run_dir}: {resolved}"
        )
    check_target = path
    with contextlib.suppress(ValueError):
        check_target = resolved_run_dir / path.relative_to(run_dir)
    if has_symlink_ancestor(resolved_run_dir, check_target):
        raise RunStateError(f"Refusing symlinked {label}: {path}")
    return resolved


def write_redacted_json(path: Path, data: Any) -> None:
    """Atomically write 0600 JSON after applying secret redaction (refusing symlinks)."""
    sanitized = sanitize_json_value(data)
    payload = json.dumps(sanitized, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    atomic_write_private_text(path, payload)


def current_host_platform() -> str:
    """Return normalized host platform identifier ('darwin', 'linux', or sys.platform.lower())."""
    if sys.platform.startswith("darwin"):
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    return sys.platform.lower()


def write_redacted_text(path: Path, content: str) -> None:
    """Atomically write 0600 text file after applying secret redaction (refusing symlinks)."""
    atomic_write_private_text(path, redact_secrets(content))
