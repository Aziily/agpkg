"""Self-authoring & validation helpers for creating agpkg Agent Recipes from scratch."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from agpkg._toml import toml_basic_string, toml_string_list
from agpkg.errors import AgpkgError, MissingDependencyError, RecipeValidationError
from agpkg.paths import has_symlink_ancestor, write_redacted_text
from agpkg.recipe_store import install_recipe
from agpkg.redaction import redact_secrets
from agpkg.schema import NAME_RE, SHA40_RE, Recipe, load_recipe
from agpkg.store import isolated_git_env

CANONICAL_RECIPE_KINDS: tuple[str, ...] = (
    "plan",
    "build",
    "optimize",
    "verify",
    "research",
)

_GITHUB_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_REMOTE_SCHEMES: tuple[str, ...] = ("https://", "http://", "ssh://", "git://", "file://")
_DARWIN_SYSTEM_SYMLINKS: frozenset[Path] = frozenset(
    {Path("/tmp"), Path("/var"), Path("/etc")}
)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_slug(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not NAME_RE.match(value):
        raise RecipeValidationError(
            f"Invalid {field_name} {value!r}: must match {NAME_RE.pattern}"
        )
    return value


def _normalize_slug(raw: str) -> str | None:
    """Normalize an owner/directory label into a NAME_RE-compatible lowercase slug."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower()).strip("_-")
    if len(cleaned) > 64:
        cleaned = cleaned[:64].rstrip("_-")
    if cleaned and NAME_RE.match(cleaned):
        return cleaned
    return None


def _is_git_repo_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    if (path / ".git").exists():
        return True
    return (path / "HEAD").is_file() and (path / "objects").is_dir()


def _normalize_and_validate_repo_url(repo_url: str) -> tuple[str, str | None]:
    """Validate and normalize a repo_url; return ``(normalized_url, inferred_source)``."""
    if not isinstance(repo_url, str):
        raise RecipeValidationError(f"Invalid repo_url {repo_url!r}: must be a string")

    raw = repo_url.strip()
    if not raw:
        raise RecipeValidationError("Repository URL must not be empty")
    if raw.startswith("-"):
        raise RecipeValidationError(
            f"Invalid repo_url {redact_secrets(raw)!r}: must not start with '-'"
        )
    if any(ch.isspace() for ch in raw) or _has_control_chars(raw):
        raise RecipeValidationError(
            f"Invalid repo_url {redact_secrets(raw)!r}: "
            "must not contain whitespace or control chars"
        )
    if "::" in raw:
        raise RecipeValidationError(
            f"Invalid repo_url {redact_secrets(raw)!r}: remote helper syntax '::' is disallowed"
        )

    # 1. GitHub shorthand: github:owner/repo[.git]
    if raw.startswith("github:"):
        body = raw[len("github:") :].rstrip("/")
        segments = body.split("/")
        if len(segments) != 2:
            raise RecipeValidationError(
                f"Invalid GitHub shorthand {raw!r}: expected 'github:owner/repo'"
            )
        owner, repo = segments
        repo_clean = repo[:-4] if repo.endswith(".git") else repo
        for label, seg in (("owner", owner), ("repo", repo_clean)):
            if seg in ("", ".", "..") or not _GITHUB_SEGMENT_RE.match(seg):
                raise RecipeValidationError(
                    f"Invalid GitHub {label} segment {seg!r} in {raw!r}"
                )
        return f"https://github.com/{owner}/{repo_clean}.git", _normalize_slug(owner)

    # 2. Standard Git URL schemes: https://, http://, ssh://, git://, file://
    for scheme in _REMOTE_SCHEMES:
        if raw.startswith(scheme):
            rest = raw[len(scheme) :]
            if not rest or rest == "/":
                raise RecipeValidationError(
                    f"Invalid repo_url {redact_secrets(raw)!r}: missing repository path"
                )
            if scheme == "file://":
                local_target = Path(rest)
                return raw, _normalize_slug(local_target.parent.name)

            authority = rest.split("/", 1)[0]
            if not authority or authority.startswith("-"):
                raise RecipeValidationError(
                    f"Invalid repo_url {redact_secrets(raw)!r}: "
                    "authority must not be empty or start with '-'"
                )
            if "@" in authority:
                userinfo, host_port = authority.rsplit("@", 1)
                if scheme in ("http://", "https://") or ":" in userinfo:
                    raise RecipeValidationError(
                        f"Invalid repo_url {redact_secrets(raw)!r}: "
                        "embedded credentials in repository URLs are not allowed"
                    )
                if not userinfo or userinfo.startswith("-"):
                    raise RecipeValidationError(
                        f"Invalid repo_url {redact_secrets(raw)!r}: "
                        "userinfo must not be empty or start with '-'"
                    )
            else:
                host_port = authority
            hostname = (
                host_port.split("]", 1)[0] + "]"
                if host_port.startswith("[")
                else host_port.split(":", 1)[0]
            )
            if not hostname or hostname.startswith("-"):
                raise RecipeValidationError(
                    f"Invalid repo_url {redact_secrets(raw)!r}: "
                    "hostname must not be empty or start with '-'"
                )
            path_part = rest.split("/", 1)[1] if "/" in rest else ""
            segments = [seg for seg in path_part.strip("/").split("/") if seg]
            inferred = _normalize_slug(segments[-2]) if len(segments) >= 2 else None
            return raw, inferred

    # 3. SCP-like SSH Git syntax: git@host:owner/repo[.git]
    if raw.startswith("git@"):
        if ":" not in raw:
            raise RecipeValidationError(
                f"Invalid SSH repo_url {redact_secrets(raw)!r}: expected 'git@host:owner/repo'"
            )
        host_part, path_part = raw.split(":", 1)
        hostname = host_part[len("git@") :]
        if not hostname or hostname.startswith("-") or not path_part.strip("/"):
            raise RecipeValidationError(
                f"Invalid SSH repo_url {redact_secrets(raw)!r}: "
                "expected 'git@host:owner/repo' without leading '-' on host"
            )
        segments = [seg for seg in path_part.strip("/").split("/") if seg]
        inferred = _normalize_slug(segments[-2]) if len(segments) >= 2 else None
        return raw, inferred

    # 4. Reject unknown URL schemes fail-closed
    if _SCHEME_RE.match(raw):
        raise RecipeValidationError(
            f"Unsupported repo_url scheme in {redact_secrets(raw)!r}"
        )

    # 5. Existing local Git repository directory
    local_path = Path(raw).expanduser()
    if _is_git_repo_dir(local_path):
        resolved = local_path.resolve()
        return str(resolved), _normalize_slug(resolved.parent.name)

    raise RecipeValidationError(
        f"Unsupported repo_url or non-git directory: {redact_secrets(raw)!r}"
    )


def resolve_remote_head_sha(
    repo_url: str,
    *,
    ref: str = "HEAD",
    timeout_s: float = 20.0,
    agpkg_home: Path | None = None,
) -> str:
    """Resolve an upstream Git ref to an exact 40-char commit SHA via ``git ls-remote``.

    Rejects option injection, control characters, and whitespace in ``repo_url`` / ``ref``.
    Supports ``github:owner/repo``, ``https://...``, ``git@...``, ``file://...``, and
    existing local Git repository directories.
    """
    normalized_url, _ = _normalize_and_validate_repo_url(repo_url)

    if not isinstance(ref, str):
        raise RecipeValidationError(f"Invalid git ref {ref!r}: must be a string")
    clean_ref = ref.strip()
    if (
        not clean_ref
        or clean_ref.startswith("-")
        or any(ch.isspace() for ch in clean_ref)
        or _has_control_chars(clean_ref)
    ):
        raise RecipeValidationError(
            f"Invalid git ref {ref!r}: must not be empty, start with '-', "
            "or contain whitespace/control chars"
        )
    if timeout_s <= 0:
        raise RecipeValidationError(f"timeout_s must be positive (got {timeout_s!r})")

    git_bin = shutil.which("git")
    if not git_bin:
        raise MissingDependencyError("Missing required system binary: git")

    env = isolated_git_env(agpkg_home)
    env["GIT_TERMINAL_PROMPT"] = "0"

    try:
        proc = subprocess.run(
            [
                git_bin,
                "-c",
                "protocol.ext.allow=never",
                "ls-remote",
                "--",
                normalized_url,
                clean_ref,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AgpkgError(
            f"git ls-remote timed out after {timeout_s}s for "
            f"{redact_secrets(normalized_url)} ({clean_ref})"
        ) from exc

    if proc.returncode != 0:
        detail = (
            redact_secrets((proc.stderr or proc.stdout).strip())
            or f"exit status {proc.returncode}"
        )
        raise AgpkgError(
            f"git ls-remote failed for {redact_secrets(normalized_url)} ({clean_ref}): {detail}"
        )

    candidates: list[tuple[str, str]] = []
    for raw_line in proc.stdout.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        sha = parts[0]
        refname = parts[1].strip() if len(parts) > 1 else ""
        if SHA40_RE.match(sha):
            candidates.append((sha.lower(), refname))

    if not candidates:
        raise AgpkgError(
            f"No 40-char commit SHA returned by git ls-remote for "
            f"{redact_secrets(normalized_url)} ({clean_ref})"
        )

    # Prefer peeled tag commit (^{}), then exact ref match, then suffix match, then first entry.
    peeled_exact = f"{clean_ref}^{{}}"
    peeled_suffix = f"/{clean_ref}^{{}}"
    for sha, refname in candidates:
        if refname == peeled_exact or refname.endswith(peeled_suffix):
            return sha
    for sha, refname in candidates:
        if refname == clean_ref:
            return sha
    suffix = f"/{clean_ref}"
    for sha, refname in candidates:
        if refname.endswith(suffix):
            return sha

    chosen_sha = candidates[0][0]
    if not SHA40_RE.match(chosen_sha):  # pragma: no cover - defensive invariant
        raise AgpkgError(f"Invalid SHA parsed from git ls-remote output: {chosen_sha!r}")
    return chosen_sha


def _walk_check_no_symlinks(candidate: Path, *, label: str, original: Path) -> None:
    if candidate.is_symlink():
        raise RecipeValidationError(f"{label} must not be a symlink: {original}")
    current = Path(candidate.anchor) if candidate.anchor else Path(".")
    for part in candidate.parts:
        if part == candidate.anchor:
            continue
        current = current / part
        if sys.platform == "darwin" and current in _DARWIN_SYSTEM_SYMLINKS:
            continue
        if current.is_symlink():
            raise RecipeValidationError(
                f"{label} traverses a symlink component ({current}): {original}"
            )


def _check_no_symlink_components(path: Path, *, label: str) -> None:
    """Reject path if itself or any non-system ancestor component is a symlink.

    Walks both raw components (catching ``sym/..``) and lexically normalized
    components (catching ``nonexistent/../sym``).
    """
    raw_str = str(path)
    if "\x00" in raw_str:
        raise RecipeValidationError(f"{label} must not contain NUL bytes")

    if path.is_symlink():
        raise RecipeValidationError(f"{label} must not be a symlink: {path}")

    abs_unnormalized = path if path.is_absolute() else (Path.cwd() / path)
    _walk_check_no_symlinks(abs_unnormalized, label=label, original=path)

    abs_normalized = Path(os.path.normpath(str(abs_unnormalized)))
    if abs_normalized != abs_unnormalized:
        _walk_check_no_symlinks(abs_normalized, label=label, original=path)


def _validate_local_asset_strict(
    uri: str,
    *,
    recipe_root: Path,
    field_name: str,
) -> str | None:
    """Validate an asset URI; return an error message string if invalid, else None."""
    cleaned = uri.strip()
    if not cleaned:
        return None
    if cleaned.startswith("inline://"):
        return None
    if cleaned.startswith("upstream://"):
        rel = cleaned[len("upstream://") :].strip()
        if not rel or "\x00" in rel or "\\" in rel:
            return f"Invalid upstream path in {field_name}: {uri!r}"
        rel_posix = PurePosixPath(rel)
        if rel_posix.is_absolute() or ".." in rel_posix.parts:
            return f"Upstream path traversal rejected in {field_name}: {uri!r}"
        return None
    if cleaned.startswith("local://"):
        rel = cleaned[len("local://") :].strip()
        if not rel or "\x00" in rel or "\\" in rel:
            return f"Invalid local path in {field_name}: {uri!r}"
        rel_posix = PurePosixPath(rel)
        if rel_posix.is_absolute() or ".." in rel_posix.parts:
            return f"Local path escapes recipe directory in {field_name}: {uri!r}"
        raw_target = recipe_root / rel
        if raw_target.is_symlink() or has_symlink_ancestor(recipe_root, raw_target):
            return f"Local asset must not be or traverse a symlink in {field_name}: {uri!r}"
        resolved_target = raw_target.resolve(strict=False)
        if not resolved_target.is_relative_to(recipe_root):
            return (
                f"Local asset escapes recipe directory in {field_name}: "
                f"{uri!r} -> {resolved_target}"
            )
        if not resolved_target.is_file():
            return (
                f"Local asset file not found in {field_name}: {uri!r} "
                f"(expected {resolved_target})"
            )
        return None
    return (
        f"Unsupported URI scheme in {field_name}: {uri!r}; "
        "expected 'local://', 'upstream://', or 'inline://'"
    )


def validate_recipe_dir(
    path: str | Path,
    *,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Validate a recipe directory (or ``agpkg.toml`` file) and all local asset contracts.

    Returns a structured dictionary:
    ``{ok, coord, name, kind, source, branch, roles, recipe_path, warnings, errors}``.
    """
    result: dict[str, Any] = {
        "ok": False,
        "coord": "",
        "name": "",
        "kind": "",
        "source": "",
        "branch": "",
        "roles": [],
        "recipe_path": "",
        "warnings": [],
        "errors": [],
    }
    errors: list[str] = result["errors"]
    warnings: list[str] = result["warnings"]

    raw_str = str(path)
    if "\x00" in raw_str:
        errors.append("Recipe path must not contain NUL bytes")
        return result

    raw_path = Path(raw_str).expanduser()
    try:
        _check_no_symlink_components(raw_path, label="Recipe path")
    except RecipeValidationError as exc:
        errors.append(str(exc))
        return result

    if not raw_path.exists():
        errors.append(f"Recipe path does not exist: {raw_path}")
        return result

    if raw_path.is_file():
        if raw_path.name != "agpkg.toml":
            errors.append(
                f"Expected a recipe directory or 'agpkg.toml' file (got {raw_path.name!r})"
            )
            return result
        recipe_dir = raw_path.parent.resolve()
        toml_raw = raw_path
    elif raw_path.is_dir():
        recipe_dir = raw_path.resolve()
        toml_raw = recipe_dir / "agpkg.toml"
    else:
        errors.append(f"Unsupported recipe path: {raw_path}")
        return result

    result["recipe_path"] = str(toml_raw)

    if toml_raw.is_symlink():
        errors.append(f"agpkg.toml must not be a symlink: {toml_raw}")
        return result
    if not toml_raw.is_file():
        errors.append(f"agpkg.toml not found in recipe directory: {recipe_dir}")
        return result

    resolved_toml = toml_raw.resolve()
    if not resolved_toml.is_relative_to(recipe_dir):
        errors.append(f"agpkg.toml escapes recipe directory: {resolved_toml}")
        return result
    result["recipe_path"] = str(resolved_toml)

    try:
        recipe: Recipe
        recipe, _ = load_recipe(resolved_toml, agpkg_home=agpkg_home)
    except AgpkgError as exc:
        errors.append(str(exc))
        return result

    result["coord"] = recipe.canonical_coord()
    result["name"] = recipe.agent.name
    result["kind"] = recipe.lineage.kind
    result["source"] = recipe.lineage.source
    result["branch"] = recipe.lineage.branch
    result["roles"] = recipe.role_ids()

    if recipe.lineage.kind not in CANONICAL_RECIPE_KINDS:
        warnings.append(
            f"Non-canonical lineage.kind {recipe.lineage.kind!r}; "
            f"canonical kinds are: {', '.join(CANONICAL_RECIPE_KINDS)}"
        )

    if recipe.workflow.guide.strip():
        err = _validate_local_asset_strict(
            recipe.workflow.guide,
            recipe_root=recipe_dir,
            field_name="workflow.guide",
        )
        if err:
            errors.append(err)

    for role in recipe.roles:
        if role.readonly and "file_write" in role.allowed_tools:
            errors.append(
                f"roles[{role.id}] declares readonly = true but includes 'file_write' "
                "in allowed_tools"
            )
        err = _validate_local_asset_strict(
            role.prompt_source,
            recipe_root=recipe_dir,
            field_name=f"roles[{role.id}].prompt_source",
        )
        if err:
            errors.append(err)
        for idx, skill_uri in enumerate(role.skill_sources):
            skill_err = _validate_local_asset_strict(
                skill_uri,
                recipe_root=recipe_dir,
                field_name=f"roles[{role.id}].skill_sources[{idx}]",
            )
            if skill_err:
                errors.append(skill_err)

    valid_flow_tokens = set(recipe.role_ids()) | {"freeze", "verify"}
    for idx, token in enumerate(recipe.workflow.recommended_flow):
        if token not in valid_flow_tokens:
            allowed_fmt = ", ".join(sorted(valid_flow_tokens))
            errors.append(
                f"workflow.recommended_flow[{idx}] contains invalid token {token!r} "
                f"(expected a declared role id or 'freeze'/'verify'; valid: {allowed_fmt})"
            )

    if not recipe.roles:
        warnings.append(
            "Recipe declares no [[roles]] entries; add at least one role for subagent dispatch."
        )

    result["ok"] = len(errors) == 0
    return result


def _render_scaffold_toml(
    *,
    name: str,
    kind: str,
    source: str,
    branch: str,
    description: str,
    upstream_repo: str,
    upstream_ref: str,
    readonly: bool,
    role_ids: Sequence[str],
    verify_command: str,
    install_steps: Sequence[str],
    system_bins: Sequence[str],
    shims: Sequence[str],
) -> str:
    integration_mode = "multi_phase_subagent" if len(role_ids) > 1 else "native_subagent"
    if readonly:
        recommended_flow = [*role_ids, "verify"] if verify_command.strip() else list(role_ids)
        capabilities = ["file_read", "shell_exec", "search"]
        role_tools = ["file_read", "shell_exec", "search"]
        iso_ro: list[str] = []
        hash_globs: list[str] = []
        workflow_notes = (
            f"Run {name} strictly read-only in an isolated worktree without modifying files."
        )
    else:
        recommended_flow = ["freeze", *role_ids, "verify"]
        capabilities = ["file_read", "file_write", "shell_exec", "search"]
        role_tools = ["file_read", "file_write", "shell_exec", "search"]
        iso_ro = ["tests"]
        hash_globs = ["tests/**"]
        workflow_notes = (
            f"Freeze tests/** before executing {name} phases inside agpkg exec, "
            "then run deterministic agpkg verify."
        )

    lines: list[str] = [
        f"schema_version = {toml_basic_string('1.1')}",
        "",
        "[agent]",
        f"name = {toml_basic_string(name)}",
        f"version = {toml_basic_string('0.1.0')}",
        f"description = {toml_basic_string(description)}",
        f"upstream_repo = {toml_basic_string(upstream_repo)}",
        f"upstream_ref = {toml_basic_string(upstream_ref)}",
        f"integration_mode = {toml_basic_string(integration_mode)}",
        "",
        "[lineage]",
        f"kind = {toml_basic_string(kind)}",
        f"source = {toml_basic_string(source)}",
        f"branch = {toml_basic_string(branch)}",
        f"tier = {toml_basic_string('experimental')}",
        "",
        "[workflow]",
        f"guide = {toml_basic_string('local://workflow.md')}",
        f"recommended_flow = {toml_string_list(recommended_flow)}",
        f"notes = {toml_basic_string(workflow_notes)}",
        "",
        "[runtime]",
        f"python = {toml_basic_string('>=3.11')}",
        f"system_bins = {toml_string_list(system_bins)}",
        f"install_steps = {toml_string_list(install_steps)}",
        f"shims = {toml_string_list(shims)}",
        "env_passthrough = []",
        "",
        "[isolation]",
        f"workspace_mode = {toml_basic_string('git-worktree')}",
        f"sandbox = {toml_basic_string('native')}",
        f"readonly_paths = {toml_string_list(iso_ro)}",
        "hidden_paths = []",
        "gpu_passthrough = false",
        "",
        "[fidelity]",
        f"hash_protected_globs = {toml_string_list(hash_globs)}",
        f"verify_command = {toml_basic_string(verify_command)}",
        f"cleanup_command = {toml_basic_string('')}",
        "preserve_roles = true",
        "",
        "[harness]",
        f"capabilities = {toml_string_list(capabilities)}",
        "isolate_parent_context = true",
        f"model_tier = {toml_basic_string('balanced')}",
        "max_turns = 30",
    ]

    for phase_idx, role_id in enumerate(role_ids, start=1):
        role_desc = (
            f"Read-only {role_id} role for {name}: inspect workspace and report findings."
            if readonly
            else (
                f"Phase {phase_idx} {role_id} role for {name}: "
                "execute scoped changes inside agpkg exec."
            )
        )
        lines.extend(
            [
                "",
                "[[roles]]",
                f"id = {toml_basic_string(role_id)}",
                f"phase = {phase_idx}",
                f"description = {toml_basic_string(role_desc)}",
                f"prompt_source = {toml_basic_string(f'local://prompts/{role_id}.md')}",
                f"readonly = {'true' if readonly else 'false'}",
                f"readonly_paths = {toml_string_list(iso_ro)}",
                f"allowed_tools = {toml_string_list(role_tools)}",
            ]
        )

    return "\n".join(lines) + "\n"


def _render_role_prompt_md(
    *,
    name: str,
    role_id: str,
    kind: str,
    readonly: bool,
    verify_command: str,
    upstream_repo: str,
) -> str:
    mode_label = "strictly read-only" if readonly else "scoped writable"
    upstream_note = (
        f"- **Pinned Upstream Store**: inspect `$AGPKG_STORE_DIR` (from `{upstream_repo}`) "
        "read-only for reference code or tooling.\n"
        if upstream_repo
        else ""
    )
    edit_rule = (
        "- **STRICT READ-ONLY**: do NOT create, edit, or delete any files in `workspace_dir`.\n"
        if readonly
        else "- Keep edits minimal, focused, and never modify read-only or hash-protected paths.\n"
    )
    verify_line = (
        f"- Expected verification command: `{verify_command}`.\n"
        if verify_command.strip()
        else ""
    )
    return (
        f"# Role: `{name}::{role_id}` ({kind}, {mode_label})\n\n"
        "## Objective\n\n"
        f"Execute the `{role_id}` role for `{name}` strictly inside the isolated `agpkg` "
        "workspace described in your `BOOT*.md` contract.\n\n"
        "## Operating Rules\n\n"
        f"{edit_rule}"
        "- Run all shell commands via `agpkg exec <run_id> --role "
        f"{role_id} -- <cmd>`.\n"
        f"{upstream_note}"
        f"{verify_line}"
        "- Report concise, evidence-backed findings, changed files, and command results.\n"
    )


def _render_workflow_md(
    *,
    coord: str,
    name: str,
    description: str,
    readonly: bool,
    role_ids: Sequence[str],
    verify_command: str,
    upstream_repo: str,
    upstream_ref: str,
) -> str:
    role_rows = "\n".join(
        f"| `{role_id}` | {idx} | `{'true' if readonly else 'false'}` | "
        f"`local://prompts/{role_id}.md` |"
        for idx, role_id in enumerate(role_ids, start=1)
    )
    flow_steps = (
        " -> ".join(f"`{r}`" for r in [*role_ids, "verify"])
        if readonly
        else " -> ".join(f"`{r}`" for r in ["freeze", *role_ids, "verify"])
    )
    upstream_section = (
        f"\n## Pinned Upstream\n\n- Repo: `{upstream_repo}`\n- Commit: `{upstream_ref}`\n"
        if upstream_repo
        else ""
    )
    return (
        f"# Workflow Playbook — `{name}`\n\n"
        f"- **Coordinate**: `{coord}`\n"
        f"- **Description**: {description}\n"
        f"- **Recommended Flow**: {flow_steps}\n"
        f"- **Verify Command**: `{verify_command or '(none)'}`\n"
        f"{upstream_section}\n"
        "## Roles\n\n"
        "| Role | Phase | Readonly | Prompt |\n"
        "| --- | --- | --- | --- |\n"
        f"{role_rows}\n\n"
        "## Authoring Checklist\n\n"
        "1. Refine role instructions in `prompts/<role>.md`.\n"
        "2. Add runtime dependencies to `[runtime].install_steps` in `agpkg.toml` if needed.\n"
        "3. Validate via `agpkg recipe validate <dir>` and install via `agpkg recipe add <dir>`.\n"
    )


def scaffold_recipe(
    name: str,
    *,
    kind: str = "build",
    source: str | None = None,
    branch: str = "main",
    description: str = "",
    from_repo: str | None = None,
    repo_ref: str = "HEAD",
    readonly: bool = False,
    roles: Sequence[str] | None = None,
    verify_command: str | None = None,
    out_dir: str | Path | None = None,
    install: bool = False,
    force: bool = False,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Scaffold, validate, and optionally install a Schema v1.1 ``agpkg`` recipe."""
    clean_name = _validate_slug(name, field_name="name")
    clean_kind = _validate_slug(kind, field_name="kind")
    clean_branch = _validate_slug(branch, field_name="branch")
    clean_source_opt = (
        _validate_slug(source, field_name="source") if source is not None else None
    )
    resolved_verify_command = (
        verify_command if verify_command is not None else ("" if readonly else "pytest -q")
    )

    if roles is None or len(roles) == 0:
        role_ids = [clean_name]
    else:
        role_ids = []
        seen_roles: set[str] = set()
        for raw_role in roles:
            clean_role = _validate_slug(raw_role, field_name="role")
            if clean_role in seen_roles:
                raise RecipeValidationError(f"Duplicate role id {clean_role!r}")
            seen_roles.add(clean_role)
            role_ids.append(clean_role)

    upstream_repo = ""
    upstream_ref = ""
    if from_repo is not None and from_repo.strip():
        normalized_url, inferred_source = _normalize_and_validate_repo_url(from_repo)
        upstream_ref = resolve_remote_head_sha(
            from_repo,
            ref=repo_ref,
            agpkg_home=agpkg_home,
        )
        upstream_repo = normalized_url
        effective_source = clean_source_opt or inferred_source or "external"
        install_steps = ["uv venv .venv --python 3.11"]
        system_bins = ["git", "uv"]
        shims = ["python"]
    else:
        effective_source = clean_source_opt or "local"
        install_steps = []
        system_bins = ["git"]
        shims = []

    raw_out = (
        Path(out_dir).expanduser()
        if out_dir is not None
        else (Path.cwd() / "recipes" / clean_name)
    )
    _check_no_symlink_components(raw_out, label="Output directory")
    if raw_out.exists() and not raw_out.is_dir():
        raise RecipeValidationError(
            f"Output path exists and is not a directory: {raw_out}"
        )

    target_dir = raw_out.resolve()
    if target_dir == Path.home().resolve():
        raise RecipeValidationError(
            "Refusing to scaffold recipe directly inside $HOME; pass a subdirectory via --out."
        )

    toml_path = target_dir / "agpkg.toml"
    if toml_path.is_symlink():
        raise RecipeValidationError(f"Refusing to overwrite symlink: {toml_path}")
    if toml_path.exists() and not force:
        raise RecipeValidationError(
            f"Recipe already exists at {toml_path}; pass force=True (--force) to overwrite"
        )

    prompts_dir = target_dir / "prompts"
    if prompts_dir.is_symlink():
        raise RecipeValidationError(f"Refusing to write through symlink: {prompts_dir}")
    workflow_path = target_dir / "workflow.md"
    if workflow_path.is_symlink():
        raise RecipeValidationError(f"Refusing to overwrite symlink: {workflow_path}")
    for role_id in role_ids:
        role_prompt = prompts_dir / f"{role_id}.md"
        if role_prompt.is_symlink():
            raise RecipeValidationError(f"Refusing to overwrite symlink: {role_prompt}")
    if upstream_repo:
        for extra_p in (target_dir / "upstream.lock", target_dir / "install.sh"):
            if extra_p.is_symlink():
                raise RecipeValidationError(f"Refusing to overwrite symlink: {extra_p}")

    effective_description = (
        description.strip()
        if isinstance(description, str) and description.strip()
        else f"Custom {clean_kind} agent recipe for {clean_name}."
    )
    coord = f"{clean_kind}::{effective_source}::{clean_name}::{clean_branch}"

    toml_content = _render_scaffold_toml(
        name=clean_name,
        kind=clean_kind,
        source=effective_source,
        branch=clean_branch,
        description=effective_description,
        upstream_repo=upstream_repo,
        upstream_ref=upstream_ref,
        readonly=readonly,
        role_ids=role_ids,
        verify_command=resolved_verify_command,
        install_steps=install_steps,
        system_bins=system_bins,
        shims=shims,
    )
    workflow_content = _render_workflow_md(
        coord=coord,
        name=clean_name,
        description=effective_description,
        readonly=readonly,
        role_ids=role_ids,
        verify_command=resolved_verify_command,
        upstream_repo=upstream_repo,
        upstream_ref=upstream_ref,
    )

    files_written: list[str] = []
    write_redacted_text(toml_path, toml_content)
    files_written.append(str(toml_path))
    write_redacted_text(workflow_path, workflow_content)
    files_written.append(str(workflow_path))

    for role_id in role_ids:
        prompt_path = prompts_dir / f"{role_id}.md"
        prompt_text = _render_role_prompt_md(
            name=clean_name,
            role_id=role_id,
            kind=clean_kind,
            readonly=readonly,
            verify_command=resolved_verify_command,
            upstream_repo=upstream_repo,
        )
        write_redacted_text(prompt_path, prompt_text)
        files_written.append(str(prompt_path))

    if upstream_repo:
        lock_path = target_dir / "upstream.lock"
        install_sh_path = target_dir / "install.sh"
        lock_payload = {
            "schema_version": 1,
            "package": clean_name,
            "coord": coord,
            "version": "0.1.0",
            "upstream_repo": upstream_repo,
            "upstream_ref": upstream_ref,
            "store_subdir": f"{clean_name}-{upstream_ref[:12]}",
            "shims": list(shims),
            "mcp_servers": [],
        }
        write_redacted_text(
            lock_path,
            json.dumps(lock_payload, indent=2, ensure_ascii=False) + "\n",
        )
        files_written.append(str(lock_path))
        install_sh_text = (
            "#!/usr/bin/env bash\n"
            "# Zero-pollution Conda-style one-command installer for this agpkg package.\n"
            "# Usage: bash install.sh [--dry-run] [--force] [--json]\n"
            "set -euo pipefail\n\n"
            'PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n\n'
            "if command -v agpkg >/dev/null 2>&1; then\n"
            '  exec agpkg install "${PKG_DIR}" "$@"\n'
            "elif command -v uv >/dev/null 2>&1; then\n"
            '  exec uv run agpkg install "${PKG_DIR}" "$@"\n'
            "else\n"
            "  echo \"[ERROR] Neither 'agpkg' nor 'uv' found on PATH.\" >&2\n"
            "  exit 127\n"
            "fi\n"
        )
        write_redacted_text(install_sh_path, install_sh_text)
        install_sh_path.chmod(
            install_sh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        files_written.append(str(install_sh_path))

    validation = validate_recipe_dir(target_dir, agpkg_home=agpkg_home)
    if not validation["ok"]:
        raise RecipeValidationError(
            "Scaffolded recipe failed validation: " + "; ".join(validation["errors"])
        )

    installed_record_dict: dict[str, Any] | None = None
    if install:
        record = install_recipe(
            str(target_dir),
            name=clean_name,
            force=force,
            agpkg_home=agpkg_home,
        )
        installed_record_dict = record.model_dump(mode="json")

    return {
        "ok": True,
        "coord": validation["coord"],
        "name": clean_name,
        "kind": clean_kind,
        "source": effective_source,
        "branch": clean_branch,
        "tier": "experimental",
        "readonly": readonly,
        "roles": role_ids,
        "upstream_repo": redact_secrets(upstream_repo),
        "upstream_ref": upstream_ref,
        "recipe_dir": str(target_dir),
        "recipe_path": str(toml_path),
        "files_written": files_written,
        "validation": validation,
        "warnings": list(validation["warnings"]),
        "installed": install,
        "installed_record": installed_record_dict,
    }
