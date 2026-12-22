"""Ephemeral recipe-free subagent dispatch on top of the 5-stage agpkg pipeline."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from agpkg.adapters.base import guard_not_home_target
from agpkg.errors import AgpkgError, MissingDependencyError, RecipeValidationError
from agpkg.harnesses import (
    get_custom_harness,
    has_likely_raw_secret,
    is_trusted_executable_path,
    validate_model_identifier,
)
from agpkg.orchestrator import execute_agent_run
from agpkg.paths import (
    atomic_write_private_text,
    ensure_agpkg_layout,
    get_agpkg_home,
    run_dir_for,
)
from agpkg.quickstart import ALL_HARNESSES, detect_installed_harnesses
from agpkg.redaction import redact_secrets
from agpkg.run_control import append_run_event
from agpkg.runner import load_run_state
from agpkg.schema import Recipe, RunStatus

_DIFF_GIT_UNQUOTED_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_DIFF_GIT_QUOTED_RE = re.compile(r'^diff --git "a/((?:\\.|[^"\\])*)" "b/((?:\\.|[^"\\])*)"$')


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_str_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_str(str(item)) for item in values) + "]"


def _build_ephemeral_recipe_toml(
    *,
    readonly: bool,
    protect_globs: Sequence[str],
    verify_command: str,
) -> str:
    workspace_mode = "ro-snapshot" if readonly else "git-worktree"
    capabilities = (
        ["file_read", "search"]
        if readonly
        else ["file_read", "file_write", "shell_exec", "search"]
    )
    system_bins = [] if readonly else ["git"]
    lines = [
        'schema_version = "1.1"',
        "",
        "[agent]",
        'name = "subagent-dispatch"',
        'version = "0.1.0"',
        'description = "Ephemeral isolated subagent dispatch"',
        'integration_mode = "native_subagent"',
        "",
        "[runtime]",
        f"system_bins = {_toml_str_list(system_bins)}",
        'platforms = ["linux", "darwin"]',
        "",
        "[isolation]",
        f"workspace_mode = {_toml_str(workspace_mode)}",
        'sandbox = "native"',
        "",
        "[fidelity]",
        f"hash_protected_globs = {_toml_str_list([str(g) for g in protect_globs])}",
        f"verify_command = {_toml_str(verify_command.strip())}",
        "",
        "[harness]",
        f"capabilities = {_toml_str_list(capabilities)}",
        "isolate_parent_context = true",
        'model_tier = "balanced"',
        "max_turns = 20",
        "",
        "[[roles]]",
        'id = "subagent"',
        'description = "Ephemeral isolated subagent worker"',
        'prompt_source = "local://prompt.md"',
        f"readonly = {'true' if readonly else 'false'}",
        f"allowed_tools = {_toml_str_list(capabilities)}",
        "",
    ]
    return "\n".join(lines)


def _is_trusted_probe(
    probe: dict[str, Any] | None,
    *,
    workspace_root: Path,
    agpkg_home: Path,
) -> bool:
    if not isinstance(probe, dict) or not bool(probe.get("available")):
        return False
    if bool(probe.get("workspace_local", False)):
        return False
    binary_raw = probe.get("binary")
    if not isinstance(binary_raw, str) or not binary_raw.strip():
        return False
    return is_trusted_executable_path(
        Path(binary_raw),
        workspace_root=workspace_root,
        agpkg_home=agpkg_home,
        trust_workspace_bins=False,
    )


def _resolve_dispatch_harness(
    harness: str,
    *,
    workspace_root: Path,
    agpkg_home: Path,
) -> str:
    requested = (harness or "").strip().lower()
    if not requested:
        raise RecipeValidationError("Harness must be 'auto', a built-in name, or a custom name.")

    detected = detect_installed_harnesses(
        workspace_root=workspace_root,
        agpkg_home=agpkg_home,
        trust_workspace_bins=False,
    )
    if requested == "auto":
        ordered_candidates = list(ALL_HARNESSES) + sorted(
            name for name in detected if name not in ALL_HARNESSES
        )
        for candidate in ordered_candidates:
            probe = detected.get(candidate)
            if _is_trusted_probe(probe, workspace_root=workspace_root, agpkg_home=agpkg_home):
                return candidate
        raise MissingDependencyError(
            "No trusted built-in or registered custom harness is available for auto dispatch."
        )

    probe = detected.get(requested)
    if probe is None:
        raise RecipeValidationError(
            f"Unknown or unregistered harness {harness!r}; register it in harnesses.json first."
        )
    if not bool(probe.get("available")):
        raise MissingDependencyError(
            f"Harness {requested!r} is registered/supported but its executable was not found."
        )
    if not _is_trusted_probe(probe, workspace_root=workspace_root, agpkg_home=agpkg_home):
        raise AgpkgError(
            f"Refusing untrusted workspace executable for harness {requested!r}; "
            "install it on a trusted PATH or via `agpkg harness isolate`."
        )
    return requested


def _collect_extra_secrets(harness: str, agpkg_home: Path) -> list[str]:
    secrets: list[str] = []
    spec = get_custom_harness(harness, agpkg_home=agpkg_home)
    if spec is not None:
        for var_name in spec.auth_env_vars:
            val = os.environ.get(var_name, "")
            if val:
                secrets.append(val)
    return secrets


def _emit_dispatch_event(
    run_id: str,
    event_type: str,
    *,
    harness: str,
    status: str,
    detail: dict[str, Any] | None,
    agpkg_home: Path,
    emit_stdout: bool,
) -> None:
    with contextlib.suppress(OSError):
        append_run_event(
            run_id,
            event_type,
            harness=harness,
            status=status,
            detail=detail,
            agpkg_home=agpkg_home,
            emit_stdout=emit_stdout,
        )


def _unquote_git_path(escaped: str) -> str:
    raw = bytearray()
    i = 0
    n = len(escaped)
    escapes = {
        "a": 7,
        "b": 8,
        "t": 9,
        "n": 10,
        "v": 11,
        "f": 12,
        "r": 13,
        '"': 34,
        "\\": 92,
    }
    while i < n:
        ch = escaped[i]
        if ch != "\\":
            raw.extend(ch.encode("utf-8"))
            i += 1
            continue
        i += 1
        if i >= n:
            raw.append(92)
            break
        nxt = escaped[i]
        if nxt in escapes:
            raw.append(escapes[nxt])
            i += 1
        elif i + 2 < n and all(c in "01234567" for c in escaped[i : i + 3]):
            raw.append(int(escaped[i : i + 3], 8))
            i += 3
        else:
            raw.extend(nxt.encode("utf-8"))
            i += 1
    return raw.decode("utf-8", errors="replace")


def _parse_numstat_z(raw_bytes: bytes) -> list[str]:
    tokens = raw_bytes.split(b"\x00")
    changed: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        parts = tok.split(b"\t", 2)
        if len(parts) < 3:
            continue
        path_bytes = parts[2]
        if not path_bytes:
            # Rename/copy format in `--numstat -z`: `adds\tdels\t\0old\0new\0`
            if i + 1 < len(tokens):
                new_path = tokens[i + 1].decode("utf-8", errors="replace")
                i += 2
            elif i < len(tokens):
                new_path = tokens[i].decode("utf-8", errors="replace")
                i += 1
            else:
                new_path = ""
        else:
            new_path = path_bytes.decode("utf-8", errors="replace")
        if new_path and new_path != "/dev/null" and new_path not in seen:
            seen.add(new_path)
            changed.append(new_path)
    return changed


def _parse_changed_files_from_patch(
    patch_path: Path | None,
    *,
    target_root: Path | None = None,
) -> list[str]:
    if patch_path is None or not patch_path.is_file():
        return []
    try:
        raw_bytes = patch_path.read_bytes()
    except OSError:
        return []
    if not raw_bytes.strip():
        return []

    if target_root is not None and (target_root / ".git").exists():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc = subprocess.run(
                ["git", "apply", "--numstat", "-z", str(patch_path)],
                cwd=str(target_root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10.0,
                shell=False,
                check=False,
            )
            if proc.returncode == 0:
                return _parse_numstat_z(proc.stdout)

    text = raw_bytes.decode("utf-8", errors="replace")
    changed: list[str] = []
    seen: set[str] = set()
    in_hunk = False
    for line in text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            q_match = _DIFF_GIT_QUOTED_RE.match(line)
            if q_match:
                candidate = _unquote_git_path(q_match.group(2)).strip()
            else:
                u_match = _DIFF_GIT_UNQUOTED_RE.match(line)
                candidate = u_match.group(2).strip() if u_match else ""
            if candidate and candidate != "/dev/null" and candidate not in seen:
                seen.add(candidate)
                changed.append(candidate)
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk and line.startswith("+++ "):
            raw_b = line[4:].strip()
            if raw_b.startswith('"b/') and raw_b.endswith('"'):
                candidate = _unquote_git_path(raw_b[3:-1]).strip()
            elif raw_b.startswith("b/"):
                candidate = raw_b[2:].strip()
            else:
                candidate = ""
            if candidate and candidate != "/dev/null" and candidate not in seen:
                seen.add(candidate)
                changed.append(candidate)
    return changed


def _format_failure_error(
    result: dict[str, Any],
    verification: dict[str, Any],
    extra_secrets: Sequence[str],
) -> str:
    verify_status = str(verification.get("status") or "")
    parts: list[str] = []
    if verify_status == "FAIL_TAMPERED":
        touched = (
            list(verification.get("tampered_files") or [])
            + list(verification.get("missing_files") or [])
            + list(verification.get("unexpected_files") or [])
        )
        suffix = f" ({', '.join(touched)})" if touched else ""
        parts.append(f"Protected files tampered{suffix}")
    elif verify_status == "FAIL_VERIFY_CMD":
        rc = verification.get("verify_returncode")
        stderr = str(verification.get("verify_stderr") or "").strip()
        msg = f"Verify command failed (exit={rc})"
        if stderr:
            msg += f": {stderr}"
        parts.append(msg)
    elif verify_status and verify_status != "PASS":
        parts.append(f"Verification failed ({verify_status})")

    harness_rc = result.get("harness_returncode")
    if isinstance(harness_rc, int) and harness_rc != 0:
        stderr_excerpt = str(result.get("stderr_excerpt") or "").strip()
        msg = f"Harness exited with code {harness_rc}"
        if stderr_excerpt:
            msg += f": {stderr_excerpt}"
        parts.append(msg)

    raw_error = "; ".join(parts) if parts else "Subagent dispatch failed verification."
    return redact_secrets(raw_error, extra_secrets)


def dispatch_subagent(
    *,
    target_root: Path | str,
    task: str,
    harness: str = "auto",
    readonly: bool = True,
    model_profile: str = "default",
    model_override: str | None = None,
    protect_globs: Sequence[str] = (),
    verify_command: str = "",
    timeout_s: float = 300.0,
    agpkg_home: Path | None = None,
    emit_events_stdout: bool = False,
) -> dict[str, Any]:
    """Run an ephemeral subagent inside agpkg's 5-stage isolation and verify pipeline.

    Creates ephemeral recipe files strictly inside ``$AGPKG_HOME/runs/<run_id>/`` without
    writing any configuration files into ``target_root``.
    """
    clean_model_override = validate_model_identifier(
        model_override, field_name="model_override"
    )
    resolved_target = guard_not_home_target(Path(target_root))
    if not resolved_target.is_dir():
        raise AgpkgError(f"Target root directory does not exist: {resolved_target}")

    cleaned_task = task.strip()
    if not cleaned_task:
        raise RecipeValidationError("Subagent task must be non-empty.")

    if timeout_s <= 0:
        raise AgpkgError(f"timeout_s must be > 0, got {timeout_s}")

    if has_likely_raw_secret(verify_command):
        raise RecipeValidationError(
            "Refusing to persist raw secret or embedded credentials inside verify_command; "
            "reference environment variables by name instead."
        )

    resolved_home = ensure_agpkg_layout(get_agpkg_home(agpkg_home))
    selected_harness = _resolve_dispatch_harness(
        harness,
        workspace_root=resolved_target,
        agpkg_home=resolved_home,
    )
    extra_secrets = _collect_extra_secrets(selected_harness, resolved_home)
    mode = "readonly" if readonly else "worktree"

    run_id = f"subagent-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:8]}"
    run_dir = run_dir_for(run_id, resolved_home)
    run_dir.mkdir(parents=True, exist_ok=True)

    prompt_path = run_dir / "prompt.md"
    atomic_write_private_text(
        prompt_path,
        (
            "You are an isolated ephemeral subagent managed by agpkg.\n"
            "Inspect only the assigned workspace and complete the task accurately.\n"
        ),
    )

    recipe_toml = _build_ephemeral_recipe_toml(
        readonly=readonly,
        protect_globs=protect_globs,
        verify_command=verify_command,
    )
    if redact_secrets(recipe_toml, extra_secrets) != recipe_toml:
        raise RecipeValidationError(
            "Generated ephemeral recipe contains sensitive secret material; aborting persistence."
        )
    recipe_path = run_dir / "agpkg.toml"
    atomic_write_private_text(recipe_path, recipe_toml)

    # Validate our generated TOML eagerly before dispatching execution.
    import tomllib

    Recipe.model_validate(tomllib.loads(recipe_toml))

    _emit_dispatch_event(
        run_id,
        "dispatch.started",
        harness=selected_harness,
        status="RUNNING",
        detail={"mode": mode, "target_root": str(resolved_target)},
        agpkg_home=resolved_home,
        emit_stdout=emit_events_stdout,
    )

    try:
        result = execute_agent_run(
            str(recipe_path),
            target_root=resolved_target,
            task=cleaned_task,
            harness=selected_harness,
            model_profile=model_profile,
            keep_workspace=False,
            all_stages=False,
            timeout_s=float(timeout_s),
            run_id=run_id,
            agpkg_home=resolved_home,
            disallow_shell=readonly,
            preserve_outcome=True,
            model_override=clean_model_override,
        )
    except AgpkgError as exc:
        redacted_err = redact_secrets(str(exc), extra_secrets)
        report_candidate = run_dir / "report.json"
        diff_candidate = run_dir / "diff.patch"
        diff_path = diff_candidate if diff_candidate.is_file() else None
        changed_files = _parse_changed_files_from_patch(diff_path, target_root=resolved_target)

        state_obj = None
        with contextlib.suppress(AgpkgError):
            state_obj = load_run_state(run_id, agpkg_home=resolved_home)
        is_cancelled = state_obj is not None and state_obj.status == RunStatus.CANCELLED
        cleaned = bool(
            (state_obj is not None and getattr(state_obj, "workspace_cleaned", False))
            or (state_obj is not None and state_obj.status == RunStatus.CLEANED)
        )
        state_status = RunStatus.CANCELLED.value if is_cancelled else RunStatus.FAILED.value
        event_type = "dispatch.cancelled" if is_cancelled else "dispatch.failed"

        _emit_dispatch_event(
            run_id,
            event_type,
            harness=selected_harness,
            status=state_status,
            detail={
                "error": redacted_err,
                "cleaned": cleaned,
                "changed_files": changed_files,
            },
            agpkg_home=resolved_home,
            emit_stdout=emit_events_stdout,
        )
        return {
            "ok": False,
            "run_id": run_id,
            "harness": selected_harness,
            "mode": mode,
            "status": state_status,
            "cleaned": cleaned,
            "verified": False,
            "tampered": False,
            "summary": "",
            "changed_files": changed_files,
            "diff_patch_path": str(diff_path) if diff_path is not None else None,
            "report_path": str(report_candidate) if report_candidate.is_file() else None,
            "error": redacted_err,
        }

    verification = result.get("verification")
    verify_dict = verification if isinstance(verification, dict) else {}
    verify_status = str(verify_dict.get("status") or "")
    verified = bool(verify_dict.get("ok"))
    tampered = verify_status == "FAIL_TAMPERED"
    ok = bool(result.get("ok"))
    state_obj = None
    with contextlib.suppress(AgpkgError):
        state_obj = load_run_state(run_id, agpkg_home=resolved_home)

    cleanup_info = result.get("cleanup") if isinstance(result.get("cleanup"), dict) else {}
    cleaned = bool(
        cleanup_info.get("workspace_cleaned")
        or (state_obj is not None and getattr(state_obj, "workspace_cleaned", False))
        or cleanup_info.get("cleaned")
        or cleanup_info.get("status") == RunStatus.CLEANED.value
    )

    is_cancelled = bool(result.get("cancelled")) or result.get("status") == "CANCELLED"
    if not is_cancelled and state_obj is not None and state_obj.status == RunStatus.CANCELLED:
        is_cancelled = True

    if is_cancelled:
        state_status = RunStatus.CANCELLED.value
        ok = False
    elif ok:
        state_status = RunStatus.COMPLETED.value
    else:
        state_status = RunStatus.FAILED.value

    diff_raw = verify_dict.get("diff_path")
    diff_path: Path | None = None
    if isinstance(diff_raw, str) and diff_raw.strip():
        candidate = Path(diff_raw)
        if candidate.is_file():
            diff_path = candidate
    elif (run_dir / "diff.patch").is_file():
        diff_path = run_dir / "diff.patch"

    report_candidate = run_dir / "report.json"
    report_path = str(report_candidate) if report_candidate.is_file() else None
    changed_files = _parse_changed_files_from_patch(diff_path, target_root=resolved_target)

    raw_summary = str(result.get("final_assistant_text") or "").strip()
    if not raw_summary:
        raw_summary = str(result.get("stdout_excerpt") or "").strip()
    summary = redact_secrets(raw_summary, extra_secrets)
    if is_cancelled:
        error = "Run cancelled"
    elif ok:
        error = None
    else:
        error = _format_failure_error(result, verify_dict, extra_secrets)

    dispatch_event_type = (
        "dispatch.cancelled"
        if is_cancelled
        else ("dispatch.completed" if ok else "dispatch.failed")
    )
    _emit_dispatch_event(
        run_id,
        dispatch_event_type,
        harness=selected_harness,
        status=state_status,
        detail={
            "verified": verified,
            "tampered": tampered,
            "cleaned": cleaned,
            "changed_files": changed_files,
            "error": error,
        },
        agpkg_home=resolved_home,
        emit_stdout=emit_events_stdout,
    )

    return {
        "ok": ok,
        "run_id": run_id,
        "harness": selected_harness,
        "mode": mode,
        "status": state_status,
        "resolved_model": result.get("resolved_model"),
        "model_override": clean_model_override,
        "cleaned": cleaned,
        "verified": verified,
        "tampered": tampered,
        "summary": summary,
        "changed_files": changed_files,
        "diff_patch_path": str(diff_path) if diff_path is not None else None,
        "report_path": report_path,
        "error": error,
    }
