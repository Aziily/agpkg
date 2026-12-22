"""5-stage run lifecycle state machine: PREPARED -> RUNNING -> VERIFYING -> DONE -> CLEANED."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from agpkg.adapters.base import (
    dedupe_preserve_order as _dedup_preserve,
)
from agpkg.adapters.base import (
    restore_mcp_config,
)
from agpkg.errors import AgpkgError, RunStateError, SandboxError
from agpkg.exec_env import (
    VALID_SANDBOX_MODES,
    resolve_effective_sandbox,
    run_isolated_command,
)
from agpkg.fidelity import build_freeze_manifest, verify_freeze_manifest
from agpkg.paths import (
    ensure_agpkg_layout,
    get_cache_dir,
    get_envs_dir,
    has_symlink_ancestor,
    is_same_or_parent,
    run_dir_for,
    sanitize_json_value,
    validate_run_artifact_path,
    validate_run_id,
    write_redacted_json,
)
from agpkg.redaction import redact_secrets
from agpkg.run_control import (
    _interprocess_lock,
    _validate_cleanup_workspace,
    append_run_event,
    clear_run_pid,
    safe_cleanup_run_workspace,
    terminate_verified_run_processes,
)
from agpkg.run_control import (
    _terminate_pid as _terminate_pid,
)
from agpkg.schema import (
    FreezeManifest,
    HarnessName,
    Recipe,
    RunState,
    RunStatus,
    VerifyResult,
    load_recipe,
)
from agpkg.workspace import (
    _rmtree_force,
    capture_git_diff,
    cleanup_workspace,
    prepare_workspace,
    seal_workspace_for_hidden_paths,
)

_SAFE_BASELINE_ENV_VARS: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "TERM",
        "TMPDIR",
        "TZ",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTEST_ADDOPTS",
        "PYTHONDONTWRITEBYTECODE",
        "XDG_CACHE_HOME",
        "CODEX_HOME",
        "DSH_HOME",
        "DSH_AGENTS_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)


def _run_state_lock(run_id: str, agpkg_home: Path | None = None):
    validated_id = validate_run_id(run_id)
    rdir = run_dir_for(validated_id, agpkg_home)
    return _interprocess_lock(rdir / ".state.lock")


def _load_and_guard_non_terminal_run(
    validated_id: str,
    *,
    action: str,
    state: RunState | None = None,
    agpkg_home: Path | None = None,
) -> RunState:
    """Enforce centralized CLEANED/CANCELLED terminal-state guard against fresh disk state."""
    if state is not None and state.status in (RunStatus.CLEANED, RunStatus.CANCELLED):
        raise RunStateError(
            f"Cannot {action} {state.status.value.lower()} run {validated_id!r}"
        )
    rdir = run_dir_for(validated_id, agpkg_home)
    if (rdir / ".cancelled").exists() or (rdir / ".cancelled").is_symlink():
        raise RunStateError(f"Cannot {action} cancelled run {validated_id!r}")
    disk_state: RunState | None = None
    state_path = rdir / "state.json"
    if state_path.is_file():
        disk_state = load_run_state(validated_id, agpkg_home=agpkg_home)
    if disk_state is not None and disk_state.status in (RunStatus.CLEANED, RunStatus.CANCELLED):
        raise RunStateError(
            f"Cannot {action} {disk_state.status.value.lower()} run {validated_id!r}"
        )
    if state is not None:
        return state
    if disk_state is not None:
        return disk_state
    return load_run_state(validated_id, agpkg_home=agpkg_home)


def _generate_run_id(agent_name: str) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    return f"{agent_name}-{stamp}-{suffix}"


def load_run_state(run_id: str, agpkg_home: Path | None = None) -> RunState:
    """Load persisted RunState from $AGPKG_HOME/runs/<run_id>/state.json."""
    rdir = run_dir_for(run_id, agpkg_home)
    state_path = rdir / "state.json"
    if state_path.is_symlink():
        raise RunStateError(f"Refusing symlinked run state {state_path}")
    if not state_path.is_file():
        raise RunStateError(f"Run state not found for run_id={run_id!r} ({state_path})")
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return RunState.model_validate(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise RunStateError(f"Failed to load run state {state_path}: {exc}") from exc


def _save_run_state_locked(
    state: RunState,
    *,
    agpkg_home: Path | None = None,
    preserve_terminal: bool = True,
) -> Path:
    """Write RunState atomically with 0600 perms while preserving terminal state on disk."""
    validated_id = validate_run_id(state.run_id)
    rdir = run_dir_for(validated_id, agpkg_home)
    state_path = rdir / "state.json"
    validate_run_artifact_path(state_path, rdir, label="run state")
    if preserve_terminal:
        if (rdir / ".cancelled").exists():
            state.status = RunStatus.CANCELLED
        elif state_path.is_file():
            with contextlib.suppress(RunStateError):
                disk = load_run_state(validated_id, agpkg_home=agpkg_home)
                if disk.status == RunStatus.CANCELLED:
                    state.status = RunStatus.CANCELLED
                elif disk.status == RunStatus.CLEANED and state.status != RunStatus.CANCELLED:
                    state.status = RunStatus.CLEANED
                if disk.workspace_cleaned:
                    state.workspace_cleaned = True
                    state.metadata["cleaned"] = True
    state.updated_at = datetime.now(UTC).isoformat()
    write_redacted_json(state_path, state.model_dump(mode="json"))
    return state_path


def commit_run_state(
    run_id: str,
    mutate_fn: Callable[[RunState], None],
    *,
    agpkg_home: Path | None = None,
    reject_terminal: bool = False,
    action: str = "update",
) -> RunState:
    """Atomically read-modify-write RunState under .state.lock, preserving cancellation."""
    validated_id = validate_run_id(run_id)
    with _run_state_lock(validated_id, agpkg_home):
        if reject_terminal:
            latest = _load_and_guard_non_terminal_run(
                validated_id, action=action, agpkg_home=agpkg_home
            )
        else:
            latest = load_run_state(validated_id, agpkg_home=agpkg_home)
        mutate_fn(latest)
        _save_run_state_locked(latest, agpkg_home=agpkg_home, preserve_terminal=True)
        return latest


def save_run_state(state: RunState, agpkg_home: Path | None = None) -> Path:
    """Persist RunState atomically under .state.lock with 0600 permissions and redaction."""
    validated_id = validate_run_id(state.run_id)
    with _run_state_lock(validated_id, agpkg_home):
        return _save_run_state_locked(state, agpkg_home=agpkg_home, preserve_terminal=True)


def append_audit_log(state: RunState, entry: dict[str, Any]) -> None:
    """Append a secret-redacted JSONL record to the run's audit log without following symlinks."""
    audit_path = Path(state.audit_log_path)
    if audit_path.is_symlink():
        raise RunStateError(f"Refusing symlinked audit log: {audit_path}")
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(entry)
    record.setdefault("timestamp", datetime.now(UTC).isoformat())
    sanitized = sanitize_json_value(record)
    line = json.dumps(sanitized, ensure_ascii=False, sort_keys=True) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(audit_path, flags, 0o600)
    try:
        fh = os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    with fh:
        fh.write(line)


def _resolve_requested_sandbox(state: RunState, sandbox_override: str | None) -> str:
    """Resolve effective requested sandbox mode from explicit override, env, or run state."""
    if sandbox_override is not None:
        return sandbox_override.strip()
    env_sandbox = os.environ.get("AGPKG_SANDBOX", "").strip()
    return env_sandbox if env_sandbox in VALID_SANDBOX_MODES else state.sandbox


def create_run(
    recipe: Recipe,
    recipe_path: Path,
    target_repo: Path,
    *,
    agpkg_home: Path | None = None,
    run_id: str | None = None,
    harness: list[HarnessName] | None = None,
    model_profile: str = "default",
    mode: Literal["static", "bootloader"] = "static",
    phase: int = 1,
    skip_initial_freeze: bool = False,
    defer_hidden_seal: bool = False,
) -> RunState:
    """Create a new isolated run, prepare its workspace and initial freeze manifest."""
    ensure_agpkg_layout(agpkg_home)
    resolved_run_id = (
        validate_run_id(run_id) if run_id is not None else _generate_run_id(recipe.agent.name)
    )
    run_dir = run_dir_for(resolved_run_id, agpkg_home)
    run_dir_existed = run_dir.exists()
    try:
        with _run_state_lock(resolved_run_id, agpkg_home):
            if (run_dir / ".cancelled").exists() or (run_dir / ".cancelled").is_symlink():
                raise RunStateError(
                    f"Cannot create run {resolved_run_id!r}: parent cancellation already recorded"
                )
            if (run_dir / "state.json").exists():
                raise RunStateError(f"Run already exists: {resolved_run_id!r}")

            run_dir.mkdir(parents=True, exist_ok=True)
            workspace_dir: Path | None = None
            worktree_branch: str | None = None
            try:
                workspace_dir, worktree_branch = prepare_workspace(
                    target_repo=target_repo,
                    run_dir=run_dir,
                    mode=recipe.isolation.workspace_mode,
                    run_id=resolved_run_id,
                )
                if recipe.isolation.hidden_paths and not defer_hidden_seal:
                    _, sealed = seal_workspace_for_hidden_paths(
                        workspace_dir,
                        recipe.isolation.hidden_paths,
                        target_repo=target_repo,
                        worktree_branch=worktree_branch,
                    )
                    if sealed:
                        worktree_branch = None

                frozen_manifest_path: str | None = None
                if not skip_initial_freeze and (
                    recipe.fidelity.hash_protected_globs or recipe.isolation.readonly_paths
                ):
                    manifest = build_freeze_manifest(
                        workspace_dir,
                        globs=recipe.fidelity.hash_protected_globs,
                        protected_dirs=recipe.isolation.readonly_paths,
                    )
                    manifest_file = run_dir / "freeze_manifest.json"
                    write_redacted_json(manifest_file, manifest.model_dump(mode="json"))
                    frozen_manifest_path = str(manifest_file)

                audit_log_path = str(run_dir / "audit.jsonl")
                state = RunState(
                    run_id=resolved_run_id,
                    agent_name=recipe.agent.name,
                    recipe_path=str(recipe_path.expanduser().resolve()),
                    status=RunStatus.PREPARED,
                    harness=list(harness) if harness else [],
                    model_profile=model_profile,
                    mode=mode,
                    target_repo=str(target_repo.expanduser().resolve()),
                    workspace_dir=str(workspace_dir),
                    workspace_mode=recipe.isolation.workspace_mode,
                    worktree_branch=worktree_branch,
                    sandbox=recipe.isolation.sandbox,
                    readonly_paths=list(recipe.isolation.readonly_paths),
                    hidden_paths=list(recipe.isolation.hidden_paths),
                    extra_expose_paths=list(recipe.isolation.extra_expose_paths),
                    frozen_manifest_path=frozen_manifest_path,
                    audit_log_path=audit_log_path,
                    active_phase=phase,
                )
                _save_run_state_locked(state, agpkg_home=agpkg_home, preserve_terminal=False)
                append_audit_log(
                    state,
                    {
                        "event": "run_created",
                        "run_id": state.run_id,
                        "agent_name": state.agent_name,
                        "workspace_mode": state.workspace_mode,
                        "sandbox": state.sandbox,
                        "phase": phase,
                    },
                )
                with contextlib.suppress(AgpkgError, OSError):
                    append_run_event(
                        state.run_id,
                        "run_created",
                        harness=",".join(state.harness),
                        status=state.status.value,
                        detail={"agent_name": state.agent_name, "phase": phase},
                        agpkg_home=agpkg_home,
                    )
                return state
            except BaseException:
                if workspace_dir is not None:
                    with contextlib.suppress(Exception):
                        cleanup_workspace(
                            target_repo=target_repo,
                            workspace_dir=workspace_dir,
                            mode=recipe.isolation.workspace_mode,
                            worktree_branch=worktree_branch,
                        )
                raise
    except BaseException:
        if not run_dir_existed and run_dir.exists() and not (run_dir / ".cancelled").exists():
            with contextlib.suppress(Exception):
                _rmtree_force(run_dir)
        raise


def _build_exec_env(
    state: RunState,
    agpkg_home: Path | None,
    extra_env: dict[str, str] | None = None,
    *,
    env_passthrough: Sequence[str] = (),
    isolate_caches: bool = False,
    recipe: Recipe | None = None,
) -> dict[str, str]:
    """Build a minimal allowlisted subprocess environment enforcing runtime.env_passthrough."""
    allowed_passthrough = {key.strip() for key in env_passthrough if key and key.strip()}
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        if (
            key in _SAFE_BASELINE_ENV_VARS
            or key.startswith(("LC_", "AGPKG_"))
            or key in allowed_passthrough
        ):
            env[key] = val

    env["AGPKG_RUN_ID"] = state.run_id
    env["AGPKG_WORKSPACE"] = state.workspace_dir
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")

    if isolate_caches:
        cache_dir = get_cache_dir(agpkg_home)
        run_dir = run_dir_for(state.run_id, agpkg_home)
        codex_home = run_dir / "codex-home"
        dsh_home = run_dir / "dsh-home"
        cache_dir.mkdir(parents=True, exist_ok=True)
        codex_home.mkdir(parents=True, exist_ok=True)
        env["XDG_CACHE_HOME"] = str(cache_dir)
        env["CODEX_HOME"] = str(codex_home)
        env["DSH_HOME"] = str(dsh_home)

    from agpkg.env_manager import resolve_env_dir_for_run_state

    env_dir = resolve_env_dir_for_run_state(state, agpkg_home, recipe=recipe)
    shims_dir = env_dir / "shims"
    if env_dir.is_dir() and shims_dir.is_dir():
        current_path = env.get("PATH", "")
        env["PATH"] = (
            f"{shims_dir}{os.pathsep}{current_path}" if current_path else str(shims_dir)
        )

    if extra_env:
        env.update(extra_env)

    return env


def resolve_allowed_git_root(target_repo: Path | str) -> Path | None:
    """Resolve the pinned common ``.git`` directory for a repo or git-worktree target.

    Supports normal repositories (``<target_repo>/.git`` is a directory), worktree
    targets (``<target_repo>/.git`` is a regular file with ``gitdir:`` and optional
    ``commondir``), and subdirectories of a git repository via ``git rev-parse
    --git-common-dir``. Returns ``None`` on symlinked/malformed pointers or non-git dirs.
    """
    try:
        repo_path = Path(target_repo).expanduser().resolve(strict=True)
    except OSError:
        return None
    if not repo_path.is_dir():
        return None

    dot_git = repo_path / ".git"
    if dot_git.is_symlink():
        return None
    if dot_git.is_dir():
        try:
            return dot_git.resolve(strict=True)
        except OSError:
            return None

    if dot_git.is_file():
        try:
            lines = dot_git.read_text(encoding="utf-8", errors="strict").splitlines()
        except (OSError, UnicodeDecodeError):
            return None
        first_line = lines[0].strip() if lines else ""
        if not first_line.startswith("gitdir:"):
            return None
        raw_gitdir = first_line[len("gitdir:") :].strip()
        if not raw_gitdir or "\x00" in raw_gitdir:
            return None
        gitdir_raw = Path(raw_gitdir)
        gitdir_candidate = gitdir_raw if gitdir_raw.is_absolute() else repo_path / gitdir_raw
        try:
            gitdir_real = gitdir_candidate.resolve(strict=True)
        except OSError:
            return None
        if not gitdir_real.is_dir():
            return None

        commondir_file = gitdir_real / "commondir"
        if commondir_file.is_symlink():
            return None
        if commondir_file.is_file():
            try:
                common_lines = commondir_file.read_text(
                    encoding="utf-8", errors="strict"
                ).splitlines()
            except (OSError, UnicodeDecodeError):
                return None
            raw_common = common_lines[0].strip() if common_lines else ""
            if not raw_common or "\x00" in raw_common:
                return None
            common_raw = Path(raw_common)
            common_candidate = (
                common_raw if common_raw.is_absolute() else gitdir_real / common_raw
            )
            try:
                common_real = common_candidate.resolve(strict=True)
            except OSError:
                return None
            return common_real if common_real.is_dir() else None
        return gitdir_real

    # Fallback for subdirectories inside a git repository / worktree.
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(repo_path),
            env={
                **os.environ,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
            },
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    raw_common_dir = proc.stdout.strip()
    if not raw_common_dir or "\x00" in raw_common_dir:
        return None
    common_path = Path(raw_common_dir)
    candidate = common_path if common_path.is_absolute() else repo_path / common_path
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def exec_in_run(
    run_id: str,
    command: list[str],
    *,
    agpkg_home: Path | None = None,
    role_id: str | None = None,
    timeout_s: float = 180.0,
    extra_env: dict[str, str] | None = None,
    sandbox_override: str | None = None,
) -> dict[str, Any]:
    """Execute a command inside the run's sandbox and record redacted audit logs."""
    validated_id = validate_run_id(run_id)
    with _run_state_lock(validated_id, agpkg_home):
        state = _load_and_guard_non_terminal_run(
            validated_id, action="execute command in", agpkg_home=agpkg_home
        )

        recipe, _ = load_recipe(state.recipe_path)

        if role_id is not None:
            role = next((r for r in recipe.roles if r.id == role_id), None)
            if role is None:
                raise RunStateError(
                    f"Role {role_id!r} not found in recipe {state.agent_name!r}"
                )

        requested_sandbox = _resolve_requested_sandbox(state, sandbox_override)

        effective_sandbox, _ = resolve_effective_sandbox(requested_sandbox)

        if state.status == RunStatus.PREPARED:
            state.status = RunStatus.RUNNING
            save_run_state(state, agpkg_home=agpkg_home)

    env = _build_exec_env(
        state,
        agpkg_home,
        extra_env=extra_env,
        env_passthrough=recipe.runtime.env_passthrough,
        isolate_caches=True,
        recipe=recipe,
    )

    started = time.monotonic()
    proc = run_isolated_command(
        command,
        workspace_dir=Path(state.workspace_dir),
        env=env,
        timeout_s=timeout_s,
    )
    duration_s = round(time.monotonic() - started, 4)

    extra_secrets = [
        val
        for key, val in (extra_env or {}).items()
        if val and any(tok in key.upper() for tok in ("KEY", "TOKEN", "SECRET", "PASSWORD"))
    ]
    result: dict[str, Any] = {
        "run_id": state.run_id,
        "role_id": role_id,
        "command": [redact_secrets(part, extra_secrets=extra_secrets) for part in command],
        "sandbox": effective_sandbox,
        "returncode": proc.returncode,
        "duration_s": duration_s,
        "stdout": redact_secrets(proc.stdout, extra_secrets=extra_secrets),
        "stderr": redact_secrets(proc.stderr, extra_secrets=extra_secrets),
    }
    if requested_sandbox != effective_sandbox or requested_sandbox != state.sandbox:
        result["sandbox_requested"] = requested_sandbox
    append_audit_log(state, {"event": "exec", **result})
    return result


def freeze_run(
    run_id: str,
    *,
    agpkg_home: Path | None = None,
    extra_protect: Sequence[str] = (),
    extra_hide: Sequence[str] = (),
    state: RunState | None = None,
    recipe: Recipe | None = None,
) -> FreezeManifest:
    """Update protected/hidden paths on a run and snapshot SHA-256 freeze_manifest.json."""
    validated_id = validate_run_id(run_id)
    with _run_state_lock(validated_id, agpkg_home):
        run_state = _load_and_guard_non_terminal_run(
            validated_id, action="freeze", state=state, agpkg_home=agpkg_home
        )

    loaded_recipe = recipe if recipe is not None else load_recipe(run_state.recipe_path)[0]
    run_state.readonly_paths = _dedup_preserve([*run_state.readonly_paths, *extra_protect])
    run_state.hidden_paths = _dedup_preserve([*run_state.hidden_paths, *extra_hide])

    workspace_dir = Path(run_state.workspace_dir)
    if run_state.hidden_paths:
        _, sealed = seal_workspace_for_hidden_paths(
            workspace_dir,
            run_state.hidden_paths,
            target_repo=Path(run_state.target_repo),
            worktree_branch=run_state.worktree_branch,
        )
        if sealed:
            run_state.worktree_branch = None
            run_state.metadata["history_sealed_hidden_paths"] = list(run_state.hidden_paths)
    manifest = build_freeze_manifest(
        workspace_dir,
        globs=loaded_recipe.fidelity.hash_protected_globs,
        protected_dirs=run_state.readonly_paths,
    )

    run_dir = run_dir_for(validated_id, agpkg_home)
    manifest_file = run_dir / "freeze_manifest.json"
    validate_run_artifact_path(manifest_file, run_dir, label="freeze manifest")
    write_redacted_json(manifest_file, manifest.model_dump(mode="json"))

    sealed_hidden = bool(run_state.hidden_paths and run_state.worktree_branch is None)
    new_readonly = list(run_state.readonly_paths)
    new_hidden = list(run_state.hidden_paths)

    def _apply_freeze(latest: RunState) -> None:
        latest.readonly_paths = _dedup_preserve([*latest.readonly_paths, *new_readonly])
        latest.hidden_paths = _dedup_preserve([*latest.hidden_paths, *new_hidden])
        if sealed_hidden:
            latest.worktree_branch = None
            latest.metadata["history_sealed_hidden_paths"] = list(latest.hidden_paths)
        latest.frozen_manifest_path = str(manifest_file)

    run_state = commit_run_state(
        validated_id,
        _apply_freeze,
        agpkg_home=agpkg_home,
        reject_terminal=True,
        action="freeze",
    )
    append_audit_log(
        run_state,
        {
            "event": "freeze",
            "run_id": run_state.run_id,
            "frozen_manifest_path": run_state.frozen_manifest_path,
            "protected_file_count": len(manifest.files),
            "readonly_paths": run_state.readonly_paths,
            "hidden_paths": run_state.hidden_paths,
        },
    )
    return manifest


def verify_run(
    run_id: str,
    *,
    agpkg_home: Path | None = None,
    pre_verify_hook: Callable[[RunState, Path], None] | None = None,
    sandbox_override: str | None = None,
    state: RunState | None = None,
    recipe: Recipe | None = None,
) -> VerifyResult:
    """Independently verify freeze manifest integrity and run recipe verify_command."""
    validated_id = validate_run_id(run_id)
    with _run_state_lock(validated_id, agpkg_home):
        run_state = _load_and_guard_non_terminal_run(
            validated_id, action="verify", state=state, agpkg_home=agpkg_home
        )

        loaded_recipe = recipe if recipe is not None else load_recipe(run_state.recipe_path)[0]
        run_state.status = RunStatus.VERIFYING
        save_run_state(run_state, agpkg_home=agpkg_home)

    run_dir = run_dir_for(validated_id, agpkg_home)
    workspace_dir = Path(run_state.workspace_dir)
    report_path = run_dir / "report.json"

    def _finalize_verify(
        result: VerifyResult,
        *,
        audit_payload: dict[str, Any],
    ) -> VerifyResult:
        with _run_state_lock(validated_id, agpkg_home):
            latest = load_run_state(validated_id, agpkg_home=agpkg_home)
            cancelled_on_disk = (
                latest.status == RunStatus.CANCELLED
                or run_state.status == RunStatus.CANCELLED
                or (run_dir / ".cancelled").exists()
            )
            if cancelled_on_disk:
                err_msg = (
                    result.error
                    or result.details.get("error")
                    or "Run was cancelled during verification"
                )
                result = result.model_copy(
                    update={
                        "ok": False,
                        "status": "FAIL_ERROR",
                        "error": err_msg,
                        "details": {
                            **result.details,
                            "error": err_msg,
                            "cancelled": True,
                        },
                    }
                )
                latest.status = RunStatus.CANCELLED
            else:
                latest.status = RunStatus.COMPLETED if result.ok else RunStatus.FAILED
            write_redacted_json(report_path, result.model_dump(mode="json"))
            latest.report_path = str(report_path)
            _save_run_state_locked(latest, agpkg_home=agpkg_home, preserve_terminal=True)
        append_audit_log(latest, audit_payload)
        with contextlib.suppress(AgpkgError, OSError):
            append_run_event(
                validated_id,
                "run_verified",
                harness=",".join(latest.harness),
                status=latest.status.value,
                detail={"ok": result.ok, "verify_status": result.status},
                agpkg_home=agpkg_home,
            )
        return result

    # 1. Check SHA-256 freeze manifest FIRST before executing any verify command.
    if run_state.frozen_manifest_path:
        manifest_path = Path(run_state.frozen_manifest_path)
        try:
            resolved_manifest = validate_run_artifact_path(
                manifest_path, run_dir, label="freeze manifest"
            )
        except RunStateError as exc:
            result = VerifyResult(
                run_id=validated_id,
                ok=False,
                status="FAIL_ERROR",
                verify_command=loaded_recipe.fidelity.verify_command,
                details={"error": str(exc)},
            )
            return _finalize_verify(
                result,
                audit_payload={
                    "event": "verify",
                    "status": result.status,
                    "details": result.details,
                },
            )
        if not resolved_manifest.is_file():
            result = VerifyResult(
                run_id=validated_id,
                ok=False,
                status="FAIL_ERROR",
                verify_command=loaded_recipe.fidelity.verify_command,
                details={"error": f"Freeze manifest missing: {resolved_manifest}"},
            )
            return _finalize_verify(
                result,
                audit_payload={
                    "event": "verify",
                    "status": result.status,
                    "details": result.details,
                },
            )

        try:
            manifest = FreezeManifest.model_validate(
                json.loads(resolved_manifest.read_text(encoding="utf-8"))
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
            result = VerifyResult(
                run_id=validated_id,
                ok=False,
                status="FAIL_ERROR",
                verify_command=loaded_recipe.fidelity.verify_command,
                details={"error": f"Failed to load freeze manifest: {redact_secrets(str(exc))}"},
            )
            return _finalize_verify(
                result,
                audit_payload={
                    "event": "verify",
                    "status": result.status,
                    "details": result.details,
                },
            )

        ok, tampered, missing, unexpected = verify_freeze_manifest(workspace_dir, manifest)
        if not ok:
            diff_path = capture_git_diff(
                workspace_dir,
                run_dir / "diff.patch",
                exclude_paths=run_state.hidden_paths,
                run_dir=run_dir,
            )
            result = VerifyResult(
                run_id=validated_id,
                ok=False,
                status="FAIL_TAMPERED",
                tampered_files=tampered,
                missing_files=missing,
                unexpected_files=unexpected,
                verify_command=loaded_recipe.fidelity.verify_command,
                diff_path=str(diff_path) if diff_path else None,
            )
            return _finalize_verify(
                result,
                audit_payload={
                    "event": "verify",
                    "status": "FAIL_TAMPERED",
                    "tampered_files": tampered,
                    "missing_files": missing,
                    "unexpected_files": unexpected,
                },
            )

    # 2. Optional pre-verify hook (e.g., creating final-evaluation marker outside sandbox).
    if pre_verify_hook is not None:
        pre_verify_hook(run_state, workspace_dir)

    # 3. Execute recipe verify_command independently outside any subagent.
    # Resolve sandbox fail-closed (supports explicit sandbox_override / AGPKG_SANDBOX just like
    # exec_in_run) and NEVER forward ambient LLM API keys to untrusted verify commands.
    requested_verify_sandbox = _resolve_requested_sandbox(run_state, sandbox_override)
    resolve_effective_sandbox(requested_verify_sandbox)

    verify_cmd = loaded_recipe.fidelity.verify_command.strip()
    verify_env = _build_exec_env(
        run_state,
        agpkg_home,
        env_passthrough=(),
        isolate_caches=True,
        recipe=loaded_recipe,
    )
    # Redirect __pycache__ lookups to an empty run-local dir so forged .pyc files
    # inside protected directories can never bypass SHA-256 verification.
    verify_pycache = run_dir / ".verify_pycache"
    if verify_pycache.exists():
        shutil.rmtree(verify_pycache, ignore_errors=True)
    verify_pycache.mkdir(parents=True, exist_ok=True)
    verify_env["PYTHONPYCACHEPREFIX"] = str(verify_pycache)

    verify_returncode: int | None = 0
    verify_stdout = ""
    verify_stderr = ""
    details: dict[str, Any] = {}
    status: Literal["PASS", "FAIL_TAMPERED", "FAIL_VERIFY_CMD", "FAIL_ERROR"] = "PASS"
    cmd_ok = True

    if verify_cmd:
        try:
            proc = run_isolated_command(
                ["/bin/sh", "-c", verify_cmd],
                workspace_dir=workspace_dir,
                env=verify_env,
                timeout_s=180.0,
            )
            verify_returncode = proc.returncode
            verify_stdout = redact_secrets(proc.stdout)
            verify_stderr = redact_secrets(proc.stderr)
            cmd_ok = proc.returncode == 0
            status = "PASS" if cmd_ok else "FAIL_VERIFY_CMD"
        except (subprocess.TimeoutExpired, OSError, SandboxError) as exc:
            cmd_ok = False
            verify_returncode = None
            status = "FAIL_ERROR"
            details["error"] = redact_secrets(str(exc))

    diff_path = capture_git_diff(
        workspace_dir,
        run_dir / "diff.patch",
        exclude_paths=run_state.hidden_paths,
        run_dir=run_dir,
    )
    result = VerifyResult(
        run_id=validated_id,
        ok=cmd_ok,
        status=status,
        verify_command=loaded_recipe.fidelity.verify_command,
        verify_returncode=verify_returncode,
        verify_stdout=verify_stdout,
        verify_stderr=verify_stderr,
        diff_path=str(diff_path) if diff_path else None,
        error=details.get("error"),
        details=details,
    )
    return _finalize_verify(
        result,
        audit_payload={
            "event": "verify",
            "status": status,
            "ok": cmd_ok,
            "verify_returncode": verify_returncode,
            "diff_path": result.diff_path,
        },
    )


def _prune_empty_harness_parents(file_path: Path, target_repo: Path) -> None:
    """Prune empty parent harness directories inside target_repo (never host global dirs)."""
    import pwd

    resolved_target = target_repo.expanduser().resolve()
    homes: list[Path] = [Path.home().resolve()]
    with contextlib.suppress(KeyError, OSError):
        pw_home = Path(pwd.getpwuid(os.getuid()).pw_dir).expanduser().resolve()
        if pw_home not in homes:
            homes.append(pw_home)
    forbidden_roots: set[Path] = {resolved_target}
    for h in homes:
        for dot in (".claude", ".gemini", ".codex", ".dsh", ".agents", ".config"):
            forbidden_roots.add(h / dot)

    current = file_path.parent
    while True:
        try:
            resolved_current = current.resolve()
        except OSError:
            break
        if resolved_current in forbidden_roots:
            break
        try:
            rel = resolved_current.relative_to(resolved_target)
        except ValueError:
            break
        if not rel.parts or rel.parts[0] not in {".claude", ".agents", ".codex", ".dsh"}:
            break
        if not resolved_current.is_dir():
            break
        if any(resolved_current.iterdir()):
            break
        try:
            resolved_current.rmdir()
        except OSError:
            break
        current = resolved_current.parent


def _load_mcp_restore_entry(entry: Any) -> tuple[dict[str, Any] | None, Path | None]:
    """Load an MCP restore manifest dict and optional non-symlink file path."""
    manifest_dict: dict[str, Any] | None = entry if isinstance(entry, dict) else None
    raw_path = (
        entry.get("manifest_path")
        if isinstance(entry, dict)
        else (entry if isinstance(entry, (str, Path)) else None)
    )
    manifest_path: Path | None = None
    if isinstance(raw_path, Path) or (isinstance(raw_path, str) and raw_path.strip()):
        candidate = Path(raw_path).expanduser()
        if not candidate.is_symlink() and candidate.is_file():
            manifest_path = candidate
            with contextlib.suppress(OSError, json.JSONDecodeError):
                loaded = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    manifest_dict = loaded
    return manifest_dict, manifest_path


def finish_run(
    run_id: str,
    *,
    agpkg_home: Path | None = None,
    cleanup: bool = True,
    preserve_outcome: bool = False,
) -> dict[str, Any]:
    """Terminate verified background processes, run cleanup_command, and clean workspace safely."""
    validated_id = validate_run_id(run_id)
    rdir = run_dir_for(validated_id, agpkg_home)
    with _run_state_lock(validated_id, agpkg_home):
        state = load_run_state(validated_id, agpkg_home=agpkg_home)
        killed_pids, remaining_pids, _ = terminate_verified_run_processes(
            rdir,
            validated_id,
            state_data=state.model_dump(mode="json"),
            grace_s=2.0,
            allow_direct_children=True,
        )

    recipe: Recipe | None = None
    try:
        recipe, _ = load_recipe(state.recipe_path)
    except AgpkgError:
        recipe = None

    cleanup_command_rc: int | None = None
    if recipe is not None and recipe.fidelity.cleanup_command.strip():
        validated_ws_for_cmd: Path | None = None
        try:
            ws_cand, _, _, _ = _validate_cleanup_workspace(
                rdir,
                str(state.workspace_dir or "").strip(),
                target_repo_raw=str(state.target_repo or "").strip(),
                mode_raw=str(state.workspace_mode or "git-worktree"),
                worktree_branch=state.worktree_branch,
                run_id=validated_id,
            )
            if ws_cand.is_dir():
                validated_ws_for_cmd = ws_cand
        except RunStateError:
            validated_ws_for_cmd = None
        if validated_ws_for_cmd is not None:
            cleanup_env = _build_exec_env(
                state,
                agpkg_home,
                env_passthrough=recipe.runtime.env_passthrough,
                isolate_caches=True,
                recipe=recipe,
            )
            try:
                proc = subprocess.run(
                    ["/bin/sh", "-c", recipe.fidelity.cleanup_command],
                    cwd=str(validated_ws_for_cmd),
                    env=cleanup_env,
                    capture_output=True,
                    text=True,
                    timeout=30.0,
                    check=False,
                )
                cleanup_command_rc = proc.returncode
            except (subprocess.TimeoutExpired, OSError):
                cleanup_command_rc = -1

    def _is_safe_cleanup_artifact(candidate: Path, allowed_roots: Sequence[Path]) -> bool:
        if candidate.is_symlink():
            return False
        resolved_cand = candidate.resolve(strict=False)
        for root in allowed_roots:
            if resolved_cand == root or not is_same_or_parent(root, resolved_cand):
                continue
            cur = candidate
            symlinked_ancestor = False
            while cur != cur.parent:
                if cur.is_symlink():
                    symlinked_ancestor = True
                    break
                if cur.resolve(strict=False) == root:
                    break
                cur = cur.parent
            if not symlinked_ancestor:
                return True
        return False

    removed_files: list[str] = []
    restored_existing_paths: set[Path] = set()
    restore_manifests: list[Any] = []
    target_repo = Path(state.target_repo)
    if cleanup:
        ws_checked, repo_checked, _, _ = _validate_cleanup_workspace(
            rdir,
            str(state.workspace_dir or "").strip(),
            target_repo_raw=str(state.target_repo or "").strip(),
            mode_raw=str(state.workspace_mode or "git-worktree"),
            worktree_branch=state.worktree_branch,
            run_id=validated_id,
        )
        allowed_cleanup_roots: list[Path] = [
            rdir.resolve(),
            ws_checked.resolve(strict=False),
        ]
        allowed_exact_files: set[Path] = set()
        if repo_checked is not None:
            for dotdir in (".claude", ".agents", ".codex", ".dsh", ".gemini", ".opencode"):
                allowed_cleanup_roots.append(repo_checked / dotdir)
            for exact_cfg in (".mcp.json", "opencode.json"):
                allowed_exact_files.add(repo_checked / exact_cfg)

        def _is_owned_cleanup_target(candidate: Path) -> bool:
            if _is_safe_cleanup_artifact(candidate, allowed_cleanup_roots):
                return True
            if candidate.is_symlink():
                return False
            resolved_cand = candidate.resolve(strict=False)
            return resolved_cand in allowed_exact_files and not candidate.parent.is_symlink()

        # Phase 1: Validate ALL restore manifests & generated artifacts BEFORE any mutation.
        restore_manifests = list(state.metadata.get("mcp_restore_manifests", []))
        already_restored = bool(state.metadata.get("mcp_restored"))
        validated_restore_items: list[
            tuple[dict[str, Any] | None, Path | None, Path | None]
        ] = []
        for entry in restore_manifests:
            manifest_dict, manifest_path = _load_mcp_restore_entry(entry)
            if manifest_dict is None and manifest_path is None:
                continue
            if manifest_path is not None and not _is_safe_cleanup_artifact(
                manifest_path, [rdir.resolve()]
            ):
                raise RunStateError(
                    f"Refusing unsafe MCP restore manifest outside run dir: {manifest_path}"
                )
            raw_cfg = manifest_dict.get("config_path") if isinstance(manifest_dict, dict) else None
            cfg_path = Path(raw_cfg).expanduser() if isinstance(raw_cfg, str) and raw_cfg else None
            if cfg_path is not None and not _is_owned_cleanup_target(cfg_path):
                raise RunStateError(
                    f"Refusing unsafe MCP config cleanup path outside owned scope: {cfg_path}"
                )
            validated_restore_items.append((manifest_dict, manifest_path, cfg_path))

        generated_candidates = [
            Path(raw_path).expanduser()
            for raw_path in _dedup_preserve([*state.generated_files, *state.mcp_configs])
        ]
        for file_path in generated_candidates:
            if not _is_owned_cleanup_target(file_path):
                raise RunStateError(
                    f"Refusing unsafe generated artifact cleanup outside owned scope: {file_path}"
                )

        # Phase 2: Perform MCP restores and unlink validated artifacts.
        for manifest_dict, manifest_path, cfg_path in validated_restore_items:
            existed_in_manifest = bool(
                manifest_dict.get("existed", False) if isinstance(manifest_dict, dict) else False
            )
            if cfg_path is not None and existed_in_manifest:
                restored_existing_paths.add(cfg_path.resolve(strict=False))

            existed_before = cfg_path is not None and (cfg_path.exists() or cfg_path.is_symlink())
            if not already_restored:
                with contextlib.suppress(OSError, json.JSONDecodeError, KeyError, ValueError):
                    if manifest_path is not None:
                        restore_mcp_config(manifest_path)
                    elif manifest_dict is not None:
                        restore_mcp_config(manifest_dict)

            if cfg_path is not None and not cfg_path.exists() and not cfg_path.is_symlink():
                if existed_before and str(cfg_path) not in removed_files:
                    removed_files.append(str(cfg_path))
                _prune_empty_harness_parents(cfg_path, target_repo)

        if restore_manifests:
            state.metadata["mcp_restored"] = True

        for file_path in generated_candidates:
            if file_path.resolve(strict=False) in restored_existing_paths:
                continue
            if file_path.is_file() or file_path.is_symlink():
                try:
                    file_path.unlink()
                    if str(file_path) not in removed_files:
                        removed_files.append(str(file_path))
                    _prune_empty_harness_parents(file_path, target_repo)
                except OSError:
                    pass
            elif not file_path.exists() and not file_path.is_symlink():
                _prune_empty_harness_parents(file_path, target_repo)

    workspace_cleaned = False
    with _run_state_lock(validated_id, agpkg_home):
        latest_state = load_run_state(validated_id, agpkg_home=agpkg_home)
        if cleanup:
            workspace_cleaned = safe_cleanup_run_workspace(
                rdir,
                target_repo_raw=str(latest_state.target_repo or "").strip(),
                workspace_raw=str(latest_state.workspace_dir or "").strip(),
                mode_raw=str(latest_state.workspace_mode or "git-worktree"),
                worktree_branch=latest_state.worktree_branch,
            )

        state = latest_state
        state.background_pids = remaining_pids
        if restore_manifests and cleanup:
            state.metadata["mcp_restored"] = True
        if workspace_cleaned:
            state.workspace_cleaned = True
            state.metadata["cleaned"] = True
        if state.status == RunStatus.CANCELLED:
            state.status = RunStatus.CANCELLED
        elif cleanup and not preserve_outcome:
            state.status = RunStatus.CLEANED
        _save_run_state_locked(state, agpkg_home=agpkg_home, preserve_terminal=True)

    summary: dict[str, Any] = {
        "run_id": state.run_id,
        "status": state.status.value,
        "cleanup": cleanup,
        "killed_pids": killed_pids,
        "cleanup_command_rc": cleanup_command_rc,
        "removed_files": removed_files,
        "workspace_cleaned": workspace_cleaned,
    }
    append_audit_log(state, {"event": "finish", **summary})
    with contextlib.suppress(AgpkgError, OSError):
        clear_run_pid(state.run_id, agpkg_home=agpkg_home)
        append_run_event(
            state.run_id,
            "run_finished",
            harness=",".join(state.harness),
            status=state.status.value,
            detail=summary,
            agpkg_home=agpkg_home,
        )
    return summary


def inspect_run(
    run_id: str,
    *,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Read state.json, audit.jsonl, freeze manifest, and report.json into a redacted summary."""
    validated_id = validate_run_id(run_id)
    state = load_run_state(validated_id, agpkg_home=agpkg_home)
    run_dir = run_dir_for(validated_id, agpkg_home)

    total_calls = 0
    succeeded = 0
    failed = 0
    by_role: dict[str, dict[str, int]] = {}
    sandboxes_raw: list[str] = []

    audit_path = Path(state.audit_log_path)
    if audit_path.is_file():
        with contextlib.suppress(OSError):
            for raw_line in audit_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict) or entry.get("event") != "exec":
                    continue
                total_calls += 1
                is_ok = entry.get("returncode") == 0
                if is_ok:
                    succeeded += 1
                else:
                    failed += 1
                raw_role = entry.get("role_id")
                role_key = str(raw_role) if raw_role else "default"
                bucket = by_role.setdefault(
                    role_key, {"calls": 0, "succeeded": 0, "failed": 0}
                )
                bucket["calls"] += 1
                if is_ok:
                    bucket["succeeded"] += 1
                else:
                    bucket["failed"] += 1
                sandbox_used = entry.get("sandbox")
                if isinstance(sandbox_used, str) and sandbox_used.strip():
                    sandboxes_raw.append(sandbox_used.strip())

    protected_files_count = 0
    manifest_path = (
        Path(state.frozen_manifest_path)
        if state.frozen_manifest_path
        else (run_dir / "freeze_manifest.json")
    )
    with contextlib.suppress(RunStateError, OSError, json.JSONDecodeError):
        resolved_manifest = validate_run_artifact_path(
            manifest_path, run_dir, label="freeze manifest"
        )
        if resolved_manifest.is_file():
            manifest_data = json.loads(resolved_manifest.read_text(encoding="utf-8"))
            if isinstance(manifest_data, dict):
                files_map = manifest_data.get("files")
                if isinstance(files_map, dict):
                    protected_files_count = len(files_map)

    verification: dict[str, Any] | None = None
    report_path = (
        Path(state.report_path) if state.report_path else (run_dir / "report.json")
    )
    with contextlib.suppress(RunStateError, OSError, json.JSONDecodeError):
        resolved_report = validate_run_artifact_path(
            report_path, run_dir, label="verify report"
        )
        if resolved_report.is_file():
            report_data = json.loads(resolved_report.read_text(encoding="utf-8"))
            if isinstance(report_data, dict):
                tampered_list = report_data.get("tampered_files")
                tampered_count = (
                    len(tampered_list) if isinstance(tampered_list, list) else 0
                )
                verification = {
                    "status": report_data.get("status"),
                    "ok": bool(report_data.get("ok", False)),
                    "tampered_files_count": tampered_count,
                    "verify_returncode": report_data.get("verify_returncode"),
                }

    summary: dict[str, Any] = {
        "run_id": state.run_id,
        "agent_name": state.agent_name,
        "status": state.status.value,
        "sandbox": state.sandbox,
        "workspace_mode": state.workspace_mode,
        "workspace_dir": state.workspace_dir,
        "created_at": state.created_at,
        "updated_at": state.updated_at,
        "exec_summary": {
            "total_calls": total_calls,
            "succeeded": succeeded,
            "failed": failed,
            "by_role": by_role,
            "sandboxes_used": _dedup_preserve(sandboxes_raw),
        },
        "protected_files_count": protected_files_count,
        "verification": verification,
        "generated_files_count": len(state.generated_files),
        "mcp_configs_count": len(state.mcp_configs),
    }
    return sanitize_json_value(summary)


def apply_run_patch(
    run_id: str,
    *,
    target: Path | None = None,
    check: bool = False,
    branch: str | None = None,
    force: bool = False,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Safely apply a verified run's or flow run's ``diff.patch`` onto its target git repo.

    Fail-closed guarantees:
    - Refuses unverified, failed, or tampered (``FAIL_TAMPERED``) runs unconditionally (even
      with ``force=True``).
    - Refuses symlinked ``diff.patch`` or patches outside ``$AGPKG_HOME/runs/<run_id>/``.
    - Validates ``git apply --check --binary`` BEFORE creating any branch or mutating files.
    - Refuses dirty target repositories unless ``check=True`` or ``force=True``.
    """
    from agpkg.store import isolated_git_env, run_git

    validated_id = validate_run_id(run_id)
    run_dir = run_dir_for(validated_id, agpkg_home).resolve()
    if not run_dir.is_dir():
        raise RunStateError(f"Run directory not found for run_id={validated_id!r} ({run_dir})")

    flow_report_path = run_dir / "flow_report.json"
    state_path = run_dir / "state.json"

    run_kind: Literal["flow", "run"]
    recorded_target = ""
    diff_path = run_dir / "diff.patch"

    with _run_state_lock(validated_id, agpkg_home):
        if flow_report_path.is_symlink():
            raise RunStateError(f"Refusing symlinked flow report: {flow_report_path}")
        if state_path.is_symlink():
            raise RunStateError(f"Refusing symlinked run state: {state_path}")

        disk_state: RunState | None = None
        if state_path.is_file():
            disk_state = load_run_state(validated_id, agpkg_home=agpkg_home)
            if disk_state.status == RunStatus.CANCELLED:
                raise RunStateError(
                    f"Refusing to apply patch from cancelled run {validated_id!r}"
                )
        if (rdir_cancel := (run_dir / ".cancelled")).exists() or rdir_cancel.is_symlink():
            raise RunStateError(f"Refusing to apply patch from cancelled run {validated_id!r}")

        if flow_report_path.is_file():
            run_kind = "flow"
            try:
                flow_report = json.loads(flow_report_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RunStateError(
                    f"Failed to read flow report {flow_report_path}: {exc}"
                ) from exc
            if not isinstance(flow_report, dict):
                raise RunStateError(f"Invalid flow report structure in {flow_report_path}")
            if str(flow_report.get("status") or "").strip().upper() == RunStatus.CANCELLED.value:
                raise RunStateError(
                    f"Refusing to apply patch from cancelled flow run {validated_id!r}"
                )
            if not bool(flow_report.get("ok")):
                halt = flow_report.get("halt_reason") or "flow did not pass verification"
                raise RunStateError(
                    f"Refusing to apply patch from failed flow run {validated_id!r}: {halt}"
                )
            rec_flow_id = str(
                flow_report.get("flow_run_id") or flow_report.get("run_id") or ""
            ).strip()
            if rec_flow_id and rec_flow_id != validated_id:
                raise RunStateError(
                    f"Flow report run_id mismatch: expected {validated_id!r}, got {rec_flow_id!r}"
                )
            flow_target_root = str(flow_report.get("target_root") or "").strip()
            flow_target_repo = str(flow_report.get("target_repo") or "").strip()
            if (
                flow_target_root
                and flow_target_repo
                and Path(flow_target_root).expanduser().resolve(strict=False)
                != Path(flow_target_repo).expanduser().resolve(strict=False)
            ):
                raise RunStateError(
                    f"Conflicting target_root vs target_repo in flow report for {validated_id!r}"
                )
            if disk_state is not None and disk_state.target_repo.strip():
                state_repo_resolved = Path(disk_state.target_repo).expanduser().resolve(
                    strict=False
                )
                meta_target_root = str(disk_state.metadata.get("target_root") or "").strip()
                if (
                    meta_target_root
                    and Path(meta_target_root).expanduser().resolve(strict=False)
                    != state_repo_resolved
                ):
                    raise RunStateError(
                        f"Conflicting target metadata inside state.json for {validated_id!r}"
                    )
                if not flow_target_root:
                    raise RunStateError(
                        f"Flow report missing authoritative target_root for {validated_id!r}"
                    )
                if state_repo_resolved != Path(flow_target_root).expanduser().resolve(strict=False):
                    raise RunStateError(
                        f"Conflicting target metadata between state.json and flow_report.json "
                        f"for {validated_id!r}"
                    )
            recorded_target = flow_target_root
            if isinstance(flow_report.get("diff_path"), str) and flow_report["diff_path"].strip():
                diff_path = Path(flow_report["diff_path"])
        elif disk_state is not None:
            run_kind = "run"
            state = disk_state
            recorded_target = state.target_repo
            report_path = (
                Path(state.report_path) if state.report_path else (run_dir / "report.json")
            )
            resolved_report = validate_run_artifact_path(
                report_path, run_dir, label="verify report"
            )
            if not resolved_report.is_file():
                raise RunStateError(
                    f"Run {validated_id!r} has not been verified (missing report.json). "
                    f"Run `agpkg verify {validated_id}` first."
                )
            try:
                report_data = json.loads(resolved_report.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RunStateError(
                    f"Failed to read verify report {resolved_report}: {exc}"
                ) from exc
            if not isinstance(report_data, dict):
                raise RunStateError(f"Invalid verify report in {report_path}")
            status = str(report_data.get("status") or "")
            rec_run_id = str(report_data.get("run_id") or "").strip()
            if rec_run_id and rec_run_id != validated_id:
                raise RunStateError(
                    f"Verify report run_id mismatch: expected {validated_id!r}, got {rec_run_id!r}"
                )
            if not bool(report_data.get("ok")) or status != "PASS":
                raise RunStateError(
                    f"Refusing to apply patch from run {validated_id!r} with verify status "
                    f"{status or 'UNKNOWN'!r} (must be PASS)."
                )
            if isinstance(report_data.get("diff_path"), str) and report_data["diff_path"].strip():
                diff_path = Path(report_data["diff_path"])
        else:
            raise RunStateError(
                f"Run {validated_id!r} has neither flow_report.json nor state.json in {run_dir}"
            )

        resolved_diff = validate_run_artifact_path(diff_path, run_dir, label="diff.patch")
        if not resolved_diff.is_file():
            raise RunStateError(f"Patch file not found for run {validated_id!r}: {resolved_diff}")
        patch_bytes = resolved_diff.read_bytes()

    if target is None and not recorded_target.strip():
        raise RunStateError(
            f"Run {validated_id!r} does not record a target repository; pass --target."
        )
    target_repo = (
        target.expanduser().resolve()
        if target is not None
        else Path(recorded_target).expanduser().resolve()
    )
    if not target_repo.is_dir():
        raise RunStateError(f"Target repository does not exist: {target_repo}")

    git_env = isolated_git_env(agpkg_home)
    inside = run_git(["rev-parse", "--is-inside-work-tree"], cwd=target_repo, env=git_env)
    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        raise RunStateError(f"Target path is not a git working tree: {target_repo}")

    if not patch_bytes.strip():
        return sanitize_json_value(
            {
                "ok": True,
                "applied": False,
                "check_only": check,
                "empty_diff": True,
                "run_id": validated_id,
                "run_kind": run_kind,
                "target_repo": str(target_repo),
                "branch": None,
                "diff_path": str(resolved_diff),
                "stat": "",
                "files_changed": [],
            }
        )

    branch_clean: str | None = None
    if branch is not None and branch.strip():
        branch_clean = branch.strip()
        if branch_clean.startswith("-") or "\x00" in branch_clean:
            raise RunStateError(f"Invalid git branch name: {branch!r}")
        fmt_chk = run_git(
            ["check-ref-format", "--branch", branch_clean],
            cwd=target_repo,
            env=git_env,
        )
        if fmt_chk.returncode != 0:
            raise RunStateError(f"Invalid git branch name: {branch_clean!r}")

    if not check and not force:
        status_proc = run_git(["status", "--porcelain"], cwd=target_repo, env=git_env)
        if status_proc.returncode != 0:
            raise RunStateError(
                f"Failed to inspect git status in {target_repo}: "
                f"{redact_secrets((status_proc.stderr or status_proc.stdout).strip())}"
            )
        _agpkg_untracked_prefixes = (
            ".claude/",
            ".agents/",
            ".codex/",
            ".dsh/",
            ".gemini/",
            ".agpkg/",
        )
        _agpkg_untracked_files = frozenset(
            {
                "CLAUDE.md",
                "AGENTS.md",
                "GEMINI.md",
                "agpkg.project.toml",
            }
        )
        dirty_lines = []
        for raw_line in status_proc.stdout.splitlines():
            if not raw_line.strip():
                continue
            if raw_line.startswith("?? "):
                rel_path = raw_line[3:].strip().strip('"')
                if rel_path in _agpkg_untracked_files or any(
                    rel_path == p.rstrip("/") or rel_path.startswith(p)
                    for p in _agpkg_untracked_prefixes
                ):
                    continue
            dirty_lines.append(raw_line)
        if dirty_lines:
            raise RunStateError(
                f"Target repository {target_repo} has uncommitted changes; "
                "commit/stash them first, pass --check to preview, or pass --force."
            )

    stat_proc = run_git(
        ["apply", "--stat", "--", str(resolved_diff)],
        cwd=target_repo,
        env=git_env,
    )
    stat_text = (stat_proc.stdout or "").strip()
    numstat_proc = run_git(
        ["apply", "--numstat", "--", str(resolved_diff)],
        cwd=target_repo,
        env=git_env,
    )
    files_changed: list[str] = []
    if numstat_proc.returncode == 0:
        for line in numstat_proc.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3 and parts[2].strip():
                files_changed.append(parts[2].strip())

    chk_proc = run_git(
        ["apply", "--check", "--binary", "--", str(resolved_diff)],
        cwd=target_repo,
        env=git_env,
    )
    if chk_proc.returncode != 0:
        detail = redact_secrets((chk_proc.stderr or chk_proc.stdout).strip())
        raise RunStateError(
            f"Patch {resolved_diff.name} does not apply cleanly to {target_repo}: {detail}"
        )

    if check:
        return sanitize_json_value(
            {
                "ok": True,
                "applied": False,
                "check_only": True,
                "empty_diff": False,
                "run_id": validated_id,
                "run_kind": run_kind,
                "target_repo": str(target_repo),
                "branch": branch_clean,
                "diff_path": str(resolved_diff),
                "stat": stat_text,
                "files_changed": files_changed,
            }
        )

    prev_branch: str | None = None
    prev_head: str | None = None
    if branch_clean is not None:
        cur_br = run_git(["symbolic-ref", "--short", "HEAD"], cwd=target_repo, env=git_env)
        if cur_br.returncode == 0 and cur_br.stdout.strip():
            prev_branch = cur_br.stdout.strip()
        else:
            cur_head = run_git(["rev-parse", "HEAD"], cwd=target_repo, env=git_env)
            if cur_head.returncode == 0 and cur_head.stdout.strip():
                prev_head = cur_head.stdout.strip()
        br_proc = run_git(["checkout", "-b", branch_clean], cwd=target_repo, env=git_env)
        if br_proc.returncode != 0:
            detail = redact_secrets((br_proc.stderr or br_proc.stdout).strip())
            raise RunStateError(
                f"Failed to create branch {branch_clean!r} in {target_repo}: {detail}"
            )

    try:
        apply_proc = run_git(
            ["apply", "--binary", "--", str(resolved_diff)],
            cwd=target_repo,
            env=git_env,
        )
    except BaseException:
        if branch_clean is not None:
            with contextlib.suppress(Exception):
                if prev_branch:
                    run_git(["checkout", prev_branch], cwd=target_repo, env=git_env)
                elif prev_head:
                    run_git(["checkout", "--detach", prev_head], cwd=target_repo, env=git_env)
                run_git(["branch", "-D", branch_clean], cwd=target_repo, env=git_env)
        raise
    if apply_proc.returncode != 0:
        if branch_clean is not None:
            if prev_branch:
                run_git(["checkout", prev_branch], cwd=target_repo, env=git_env)
            elif prev_head:
                run_git(["checkout", "--detach", prev_head], cwd=target_repo, env=git_env)
            run_git(["branch", "-D", branch_clean], cwd=target_repo, env=git_env)
        detail = redact_secrets((apply_proc.stderr or apply_proc.stdout).strip())
        raise RunStateError(f"Failed to apply patch to {target_repo}: {detail}")

    return sanitize_json_value(
        {
            "ok": True,
            "applied": True,
            "check_only": False,
            "empty_diff": False,
            "run_id": validated_id,
            "run_kind": run_kind,
            "target_repo": str(target_repo),
            "branch": branch_clean,
            "diff_path": str(resolved_diff),
            "stat": stat_text,
            "files_changed": files_changed,
        }
    )


# ---------------------------------------------------------------------------
# Unified lifecycle dispatch helpers (shared by CLI and orchestrator)
# ---------------------------------------------------------------------------


def is_rba_workspace_layout(workspace_dir: Path | str) -> bool:
    """Return True iff workspace_dir matches the upstream ResearchBoost layout."""
    ws = Path(workspace_dir).expanduser().resolve()
    return (ws / "bench").is_dir() and (ws / "numerics").is_dir() and (ws / "task").is_dir()


def is_researchboost_run(state: RunState, *, recipe: Recipe | None = None) -> bool:
    """Return True iff the run belongs to researchboost or a researchboost derivative."""
    if state.agent_name == "researchboost":
        return True
    if state.metadata.get("rba_judge_manifest_path"):
        return True
    effective_recipe = recipe
    if effective_recipe is None and state.recipe_path:
        rpath = Path(state.recipe_path)
        if rpath.is_file():
            with contextlib.suppress(AgpkgError):
                effective_recipe, _ = load_recipe(rpath)
    if effective_recipe is not None:
        parent = effective_recipe.lineage.parent
        if parent == "researchboost" or parent.endswith("::researchboost::main"):
            return True
    return False


def _record_verify_failure(
    state: RunState,
    *,
    status: Literal["FAIL_VERIFY_CMD", "FAIL_ERROR"],
    detail: str,
    event: str,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    run_dir = run_dir_for(state.run_id, agpkg_home).resolve()
    payload: dict[str, Any] = {
        "run_id": state.run_id,
        "ok": False,
        "status": status,
        "detail": detail,
    }
    report_path = run_dir / "report.json"
    with _run_state_lock(state.run_id, agpkg_home):
        latest = load_run_state(state.run_id, agpkg_home=agpkg_home)
        cancelled_on_disk = (
            latest.status == RunStatus.CANCELLED
            or state.status == RunStatus.CANCELLED
            or (run_dir / ".cancelled").exists()
        )
        if cancelled_on_disk:
            payload["status"] = RunStatus.CANCELLED.value
            latest.status = RunStatus.CANCELLED
        else:
            latest.status = RunStatus.FAILED
        write_redacted_json(report_path, payload)
        latest.report_path = str(report_path)
        _save_run_state_locked(latest, agpkg_home=agpkg_home, preserve_terminal=True)
    append_audit_log(
        state,
        {
            "event": event,
            "run_id": state.run_id,
            "ok": False,
            "status": status,
            "detail": detail,
        },
    )
    return payload


def dispatch_freeze_run(
    run_id: str,
    *,
    protect: Sequence[str] = (),
    hide: Sequence[str] = (),
    state: RunState | None = None,
    recipe: Recipe | None = None,
    allow_rba_freeze: bool = True,
    existing_only_protect: bool = False,
    mid_flow: bool = False,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Route freeze checkpoint uniformly across CLI (`prepare --freeze`/`freeze`) & orchestrator."""
    validated_id = validate_run_id(run_id)
    run_state = _load_and_guard_non_terminal_run(
        validated_id, action="freeze", state=state, agpkg_home=agpkg_home
    )
    ws_resolved = Path(run_state.workspace_dir).expanduser().resolve()
    protect_list = _dedup_preserve(list(protect))
    hide_list = _dedup_preserve(list(hide))

    loaded_recipe = recipe
    if loaded_recipe is None and run_state.recipe_path:
        rpath = Path(run_state.recipe_path)
        if rpath.is_file():
            with contextlib.suppress(AgpkgError):
                loaded_recipe, _ = load_recipe(rpath)

    if (
        allow_rba_freeze
        and is_researchboost_run(run_state, recipe=loaded_recipe)
        and is_rba_workspace_layout(ws_resolved)
    ):
        from agpkg.integrations.researchboost import freeze_rba_phase1

        rba_hide = tuple(_dedup_preserve(["formulation", "prep", *hide_list]))
        rba_summary = dict(
            freeze_rba_phase1(
                validated_id,
                agpkg_home=agpkg_home,
                hide_dirs=rba_hide,
                extra_protect=protect_list,
            )
        )
        if protect_list:
            rba_summary["extra_protected"] = list(protect_list)
        rba_count = int(
            rba_summary.get("protected_file_count", len(rba_summary.get("files", {})))
        )
        return {
            "mode": "rba",
            "ok": True,
            "run_id": validated_id,
            "extra_protect": ["bench", "numerics", "task"],
            "protected_file_count": rba_count,
            "payload": rba_summary,
        }

    effective_protect = list(protect_list)
    if existing_only_protect:
        existing_extra: list[str] = []
        for raw_rel in protect_list:
            rel_path = Path(raw_rel)
            if rel_path.is_absolute():
                raise AgpkgError(f"Freeze protect path must be relative: {raw_rel!r}")
            if ".." in rel_path.parts:
                raise AgpkgError(f"Freeze protect path escapes workspace: {raw_rel!r}")
            cand = ws_resolved / rel_path
            if cand.is_symlink() or has_symlink_ancestor(ws_resolved, cand):
                raise AgpkgError(f"Refusing to freeze symlinked path: {raw_rel!r}")
            resolved_cand = cand.resolve()
            if not is_same_or_parent(ws_resolved, resolved_cand):
                raise AgpkgError(f"Freeze protect path escapes workspace: {raw_rel!r}")
            if resolved_cand.exists():
                existing_extra.append(resolved_cand.relative_to(ws_resolved).as_posix())
        if mid_flow and protect_list and not existing_extra:
            return {
                "mode": "generic",
                "ok": False,
                "run_id": validated_id,
                "extra_protect": [],
                "protected_file_count": 0,
                "error": (
                    "Mid-flow freeze expected prior-stage artifacts "
                    f"{protect_list}, but none existed in workspace."
                ),
                "payload": {},
            }
        effective_protect = existing_extra

    manifest = freeze_run(
        validated_id,
        agpkg_home=agpkg_home,
        extra_protect=effective_protect,
        extra_hide=hide_list,
        state=run_state,
        recipe=loaded_recipe,
    )
    return {
        "mode": "generic",
        "ok": True,
        "run_id": validated_id,
        "extra_protect": effective_protect,
        "protected_file_count": len(manifest.files),
        "payload": manifest.model_dump(mode="json"),
    }


def dispatch_verify_run(
    run_id: str,
    *,
    state: RunState | None = None,
    recipe: Recipe | None = None,
    min_speedup: float = 1.10,
    sandbox_override: str | None = None,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Route verification uniformly across CLI (`verify`) and orchestrator."""
    validated_id = validate_run_id(run_id)
    run_state = _load_and_guard_non_terminal_run(
        validated_id, action="verify", state=state, agpkg_home=agpkg_home
    )

    loaded_recipe = recipe
    if loaded_recipe is None and run_state.recipe_path:
        rpath = Path(run_state.recipe_path)
        if rpath.is_file():
            with contextlib.suppress(AgpkgError):
                loaded_recipe, _ = load_recipe(rpath)

    # 1. ResearchBoost deterministic 4-gate Accept Gate dispatch (fail-closed if unfrozen)
    if is_researchboost_run(run_state, recipe=loaded_recipe):
        has_rba_layout = is_rba_workspace_layout(run_state.workspace_dir)
        has_generic_frozen_files = False
        if run_state.frozen_manifest_path:
            run_dir = run_dir_for(validated_id, agpkg_home)
            with contextlib.suppress(RunStateError, OSError, json.JSONDecodeError):
                fm_path = validate_run_artifact_path(
                    Path(run_state.frozen_manifest_path), run_dir, label="freeze manifest"
                )
                if fm_path.is_file():
                    fm_doc = json.loads(fm_path.read_text(encoding="utf-8"))
                    has_generic_frozen_files = bool(
                        isinstance(fm_doc, dict) and fm_doc.get("files")
                    )
        if (
            run_state.metadata.get("rba_judge_manifest_path")
            or has_rba_layout
            or not has_generic_frozen_files
        ):
            if not run_state.metadata.get("rba_judge_manifest_path"):
                return _record_verify_failure(
                    run_state,
                    status="FAIL_ERROR",
                    detail=(
                        "ResearchBoost run has not been frozen "
                        "(missing rba_judge_manifest_path); "
                        "run 'agpkg freeze <run_id>' before verify."
                    ),
                    event="rba_verify_unfrozen",
                    agpkg_home=agpkg_home,
                )
            from agpkg.integrations.researchboost import verify_rba_accept_gate

            return verify_rba_accept_gate(
                validated_id,
                min_speedup=min_speedup,
                sandbox_override=sandbox_override,
                agpkg_home=agpkg_home,
            )

    # 2. Nanolize deterministic job verification dispatch (fail-closed, run_dir-contained)
    if run_state.agent_name == "nanolize":
        from agpkg.integrations.nanolize import verify_nanolize_run

        return verify_nanolize_run(validated_id, run_state, agpkg_home=agpkg_home)

    # 3. Generic SHA-256 anti-tamper + verify_command verification
    result = verify_run(
        validated_id,
        sandbox_override=sandbox_override,
        agpkg_home=agpkg_home,
        state=run_state,
        recipe=loaded_recipe,
    )
    return result.model_dump(mode="json")


def maybe_provision_run_assets(
    state: RunState,
    *,
    agpkg_home: Path | None = None,
    persist: bool = False,
) -> dict[str, Any] | None:
    """Auto-provision integration-specific run assets (e.g. nanolize CLI/runner configs) once."""
    if (
        state.agent_name != "nanolize"
        or "provisioned_assets" in state.metadata
        or not (get_envs_dir(agpkg_home) / "nanolize" / "env.json").is_file()
    ):
        return state.metadata.get("provisioned_assets")
    from agpkg.env_manager import inspect_env
    from agpkg.integrations.nanolize import provision_nanolize_cli_run

    env_meta = inspect_env("nanolize", agpkg_home=agpkg_home)
    assets = provision_nanolize_cli_run(
        state,
        env_meta,
        model_profile=state.model_profile,
    )
    state.metadata["provisioned_assets"] = assets
    if persist:
        committed = commit_run_state(
            state.run_id,
            lambda s: s.metadata.__setitem__("provisioned_assets", assets),
            agpkg_home=agpkg_home,
            reject_terminal=True,
            action="provision assets for",
        )
        state.metadata["provisioned_assets"] = committed.metadata["provisioned_assets"]
    return assets


def maybe_cleanup_run_assets(
    state: RunState,
    *,
    agpkg_home: Path | None = None,
) -> None:
    """Best-effort cleanup of integration-specific run assets (e.g. nanolize stop & runner-env)."""
    if (
        state.agent_name != "nanolize"
        or not (get_envs_dir(agpkg_home) / "nanolize" / "env.json").is_file()
    ):
        return
    from agpkg.env_manager import inspect_env
    from agpkg.integrations.nanolize import cleanup_nanolize_run

    with contextlib.suppress(AgpkgError):
        cleanup_nanolize_run(inspect_env("nanolize", agpkg_home=agpkg_home), state)



