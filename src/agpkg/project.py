"""Conda-style declarative project environment manifests, lockfiles, sync, status, and shell hooks.

Provides reproducible project-level agent & MCP tool composition via:
- ``agpkg.project.toml``: declarative manifest of workflows, reusable MCP tools, community
  recipes, target harnesses, model profile, and sandbox policy.
- ``agpkg.lock.json``: deterministic lockfile pinning resolved 4-level coordinates, exact
  40-char upstream Git SHAs, full recipe-tree SHA-256 digests, community recipe commits,
  and platform requirements.
- ``sync_project()``: idempotent reconciliation (`--frozen` verifies lockfile parity fail-closed).
- ``project_status()``: single-glance workspace & environment health dashboard.
- ``export_env_manifest()``, ``render_env_activate_script()``, and
  ``render_env_deactivate_script()``: reproducible export & zero-pollution subshell activation.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agpkg._toml import toml_basic_string, toml_string_list
from agpkg.adapters.base import dedupe_preserve_order, guard_not_home_target
from agpkg.bootloader import init_harness
from agpkg.env_manager import ENV_NAME_RE, create_env, env_name_for_recipe, inspect_env, list_envs
from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.exec_env import probe_isolation_runtime
from agpkg.paths import (
    atomic_write_text,
    current_host_platform,
    get_agpkg_home,
    get_runs_dir,
    has_symlink_ancestor,
    sha256_bytes,
    write_redacted_json,
)
from agpkg.profiles import get_active_profile_name, validate_profile_exists
from agpkg.quickstart import ALL_HARNESSES, detect_installed_harnesses
from agpkg.recipe_store import install_recipe, list_installed_recipes
from agpkg.redaction import redact_secrets
from agpkg.schema import (
    NAME_RE,
    HarnessName,
    Recipe,
    SandboxMode,
    load_recipe,
    parse_agent_coord,
)

DEFAULT_MANIFEST_FILENAME = "agpkg.project.toml"
DEFAULT_LOCK_FILENAME = "agpkg.lock.json"


class ProjectMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned or any(ch in cleaned for ch in ("\x00", "\n", "\r")):
            raise ValueError(f"Invalid project name: {v!r}")
        return cleaned


class ProjectDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    harnesses: list[HarnessName] = Field(default_factory=lambda: ["claude"])
    model_profile: str = "default"
    sandbox: SandboxMode = "native"


class ProjectRefsSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refs: list[str] = Field(default_factory=list)


class ProjectCommunityRecipesSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[str] = Field(default_factory=list)

    @field_validator("sources")
    @classmethod
    def _reject_credentialed_sources(cls, v: list[str]) -> list[str]:
        cleaned_list: list[str] = []
        for raw in v:
            cleaned = raw.strip()
            if not cleaned:
                continue
            if "://" in cleaned:
                parsed = urlparse(cleaned)
                if parsed.username or parsed.password:
                    raise ValueError(
                        "Refusing to store embedded credentials in [recipes].sources URL"
                    )
            cleaned_list.append(cleaned)
        return cleaned_list


class ProjectManifest(BaseModel):
    """Declarative project-level agent environment specification (`agpkg.project.toml`)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    project: ProjectMeta
    defaults: ProjectDefaults = Field(default_factory=ProjectDefaults)
    workflows: ProjectRefsSection = Field(default_factory=ProjectRefsSection)
    tools: ProjectRefsSection = Field(default_factory=ProjectRefsSection)
    recipes: ProjectCommunityRecipesSection = Field(
        default_factory=ProjectCommunityRecipesSection
    )


class LockedRecipeEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str
    kind_group: Literal["workflow", "tool"]
    name: str
    coord: str
    version: str
    tier: str
    integration_mode: str
    upstream_repo: str = ""
    upstream_ref: str = ""
    recipe_sha256: str
    recipe_tree_sha256: str = ""
    platforms: list[str] = Field(default_factory=lambda: ["linux", "darwin"])
    requires_linux_bwrap_internal: bool = False
    shims: list[str] = Field(default_factory=list)
    mcp_servers: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)


class LockedCommunityRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    name: str
    coord: str
    source_commit: str = ""
    recipe_tree_sha256: str = ""


class ProjectLockfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    project_name: str
    manifest_sha256: str
    defaults: ProjectDefaults
    entries: list[LockedRecipeEntry] = Field(default_factory=list)
    community_recipes: list[LockedCommunityRecipe] = Field(default_factory=list)


def _hash_recipe_tree(recipe_dir: Path) -> str:
    """Compute a deterministic SHA-256 digest over all regular files in a recipe directory.

    Detects tampering in `agpkg.toml`, `prompts/*.md`, `workflow.md`, overlays, and local
    skill files. Refuses symlinks escaping `recipe_dir`.
    """
    root = recipe_dir.resolve()
    digest = hashlib.sha256()
    entries: list[tuple[str, str, Path | str]] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", ".git"))
        cur = Path(dirpath)
        for d in dirnames:
            dpath = cur / d
            if dpath.is_symlink():
                resolved_d = dpath.resolve(strict=False)
                if not resolved_d.is_relative_to(root):
                    raise RecipeValidationError(
                        f"Symlink escapes recipe directory while hashing: {dpath}"
                    )
                rel_d = dpath.relative_to(root).as_posix()
                entries.append((rel_d, "symlink", os.readlink(dpath)))
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")) or fname == "source.json":
                continue
            fpath = cur / fname
            if fpath.is_symlink():
                resolved_f = fpath.resolve(strict=False)
                if not resolved_f.is_relative_to(root):
                    raise RecipeValidationError(
                        f"Symlink escapes recipe directory while hashing: {fpath}"
                    )
                rel_f = fpath.relative_to(root).as_posix()
                entries.append((rel_f, "symlink", os.readlink(fpath)))
                continue
            if fpath.is_file():
                rel = fpath.relative_to(root).as_posix()
                entries.append((rel, "file", fpath))

    for rel, kind, payload in sorted(entries, key=lambda item: item[0]):
        if kind == "symlink":
            digest.update(f"{rel}\0SYMLINK:{payload}\n".encode())
        else:
            assert isinstance(payload, Path)
            file_sha = sha256_bytes(payload.read_bytes())
            digest.update(f"{rel}\0{file_sha}\n".encode())
    return digest.hexdigest()


def resolve_project_defaults(target_root: Path) -> dict[str, Any]:
    """Read optional `agpkg.project.toml` defaults (fails closed if file exists and is invalid)."""
    manifest_path = target_root / DEFAULT_MANIFEST_FILENAME
    if not manifest_path.exists() and not manifest_path.is_symlink():
        return {}
    manifest = load_project_manifest(manifest_path)
    return {
        "manifest_path": str(manifest_path),
        "harnesses": list(manifest.defaults.harnesses),
        "model_profile": manifest.defaults.model_profile,
        "sandbox": manifest.defaults.sandbox,
    }


def render_project_manifest_toml(manifest: ProjectManifest) -> str:
    """Serialize a ProjectManifest into clean, deterministic TOML (stdlib only)."""
    lines = [
        f"schema_version = {toml_basic_string(manifest.schema_version)}",
        "",
        "[project]",
        f"name = {toml_basic_string(manifest.project.name)}",
        f"description = {toml_basic_string(manifest.project.description)}",
        "",
        "[defaults]",
        f"harnesses = {toml_string_list(list(manifest.defaults.harnesses), multiline=True)}",
        f"model_profile = {toml_basic_string(manifest.defaults.model_profile)}",
        f"sandbox = {toml_basic_string(manifest.defaults.sandbox)}",
        "",
        "[workflows]",
        f"refs = {toml_string_list(list(manifest.workflows.refs), multiline=True)}",
        "",
        "[tools]",
        f"refs = {toml_string_list(list(manifest.tools.refs), multiline=True)}",
        "",
        "[recipes]",
        f"sources = {toml_string_list(list(manifest.recipes.sources), multiline=True)}",
        "",
    ]
    return "\n".join(lines)


def load_project_manifest(manifest_path: Path) -> ProjectManifest:
    """Load and strictly validate an `agpkg.project.toml` file (rejects symlinks)."""
    raw_path = manifest_path.expanduser()
    if raw_path.is_symlink():
        raise AgpkgError(f"Refusing to load symlinked project manifest: {raw_path}")
    path = raw_path.resolve()
    if not path.is_file():
        raise AgpkgError(f"Project manifest not found: {path}")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        return ProjectManifest.model_validate(raw)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValidationError) as exc:
        raise AgpkgError(f"Invalid project manifest {path}: {exc}") from exc


def load_project_lockfile(lock_path: Path) -> ProjectLockfile:
    raw_path = lock_path.expanduser()
    if raw_path.is_symlink():
        raise AgpkgError(f"Refusing to load symlinked project lockfile: {raw_path}")
    path = raw_path.resolve()
    if not path.is_file():
        raise AgpkgError(f"Project lockfile not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return ProjectLockfile.model_validate(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise AgpkgError(f"Invalid project lockfile {path}: {exc}") from exc


def _bundled_tools_roots() -> list[Path]:
    """Return candidate bundled `tools/` directories (repo checkout and wheel package)."""
    pkg_dir = Path(__file__).resolve().parent
    roots: list[Path] = []
    for cand in (pkg_dir.parents[1] / "tools", pkg_dir / "_bundled_tools"):
        if cand.is_dir():
            resolved = cand.resolve()
            if resolved not in roots:
                roots.append(resolved)
    return roots


def _load_contained_recipe(
    raw_path: Path,
    *,
    boundary: Path,
    raw_ref: str,
    recipes_dir: Path | None,
    agpkg_home: Path | None,
) -> tuple[Recipe, Path]:
    """Load a local recipe directory or `agpkg.toml` strictly contained under `boundary`."""
    boundary_real = boundary.resolve()
    if raw_path.is_symlink() or has_symlink_ancestor(boundary_real, raw_path):
        raise RecipeValidationError(f"Recipe ref traverses a symlink: {raw_ref!r}")
    resolved = raw_path.resolve()
    if not resolved.is_relative_to(boundary_real):
        raise RecipeValidationError(f"Recipe ref escapes allowed root {boundary_real}: {raw_ref!r}")
    if not resolved.exists():
        raise RecipeValidationError(
            f"Local recipe path not found inside {boundary_real}: {raw_ref!r}"
        )
    if resolved.is_dir():
        toml_raw = raw_path / "agpkg.toml"
        if toml_raw.is_symlink() or has_symlink_ancestor(boundary_real, toml_raw):
            raise RecipeValidationError(
                f"Recipe agpkg.toml traverses a symlink: {raw_ref!r}"
            )
        toml_real = toml_raw.resolve()
        if not toml_real.is_relative_to(boundary_real) or not toml_real.is_file():
            raise RecipeValidationError(
                f"Recipe agpkg.toml missing or escapes boundary {boundary_real}: {raw_ref!r}"
            )
        target_file = toml_real
    else:
        if resolved.name != "agpkg.toml":
            raise RecipeValidationError(
                f"Local recipe file must be named 'agpkg.toml' (got {resolved.name!r})"
            )
        target_file = resolved
    rec, rpath = load_recipe(target_file, recipes_dir=recipes_dir, agpkg_home=agpkg_home)
    if not rpath.resolve().is_relative_to(boundary_real):
        raise RecipeValidationError(
            f"Loaded recipe path escapes boundary {boundary_real}: {raw_ref!r}"
        )
    return rec, rpath


def _resolve_tool_or_workflow_ref(
    raw_ref: str,
    *,
    target_root: Path,
    recipes_dir: Path | None,
    agpkg_home: Path | None,
) -> tuple[Recipe, Path]:
    """Strictly resolve a workflow/tool reference without path traversal or symlink escapes."""
    cleaned = raw_ref.strip()
    if not cleaned:
        raise RecipeValidationError("Empty workflow/tool reference in agpkg.project.toml")
    if "\x00" in cleaned or "\\" in cleaned:
        raise RecipeValidationError(f"Invalid reference {raw_ref!r}: contains NUL or backslash")
    if cleaned.startswith(("/", "~")):
        raise RecipeValidationError(
            f"Absolute or home-relative paths are forbidden in agpkg.project.toml: {raw_ref!r}"
        )

    # 1. Explicit 4-level coordinate (strictly parsed via AgentCoord; never filesystem path)
    if "::" in cleaned:
        if "/" in cleaned or ".." in PurePosixPath(cleaned).parts:
            raise RecipeValidationError(
                f"Path separators or '..' are forbidden in coordinate ref: {raw_ref!r}"
            )
        _, role_id, coord = parse_agent_coord(cleaned)
        if coord is None or role_id is not None:
            raise RecipeValidationError(
                f"Invalid coordinate ref in agpkg.project.toml: {raw_ref!r} "
                "(expected 4-part '<kind>::<source>::<agent>::<branch>' without role suffix)"
            )
        return load_recipe(coord.canonical, recipes_dir=recipes_dir, agpkg_home=agpkg_home)

    # Reject any path-traversal segments (`..`) upfront for all non-coordinate refs.
    if ".." in PurePosixPath(cleaned).parts:
        raise RecipeValidationError(
            f"Path traversal ('..') is forbidden in agpkg.project.toml ref: {raw_ref!r}"
        )

    # 2. Bundled `tools/<name>` shorthand
    if cleaned.startswith("tools/"):
        tool_name = cleaned[len("tools/") :].rstrip("/")
        if "/" in tool_name or not NAME_RE.match(tool_name):
            raise RecipeValidationError(f"Invalid bundled tool reference: {raw_ref!r}")
        local_tool_raw = target_root / "tools" / tool_name
        if local_tool_raw.exists() or local_tool_raw.is_symlink():
            return _load_contained_recipe(
                local_tool_raw,
                boundary=target_root,
                raw_ref=raw_ref,
                recipes_dir=recipes_dir,
                agpkg_home=agpkg_home,
            )
        for tools_root in _bundled_tools_roots():
            tool_raw = tools_root / tool_name
            if tool_raw.exists() or tool_raw.is_symlink():
                return _load_contained_recipe(
                    tool_raw,
                    boundary=tools_root,
                    raw_ref=raw_ref,
                    recipes_dir=recipes_dir,
                    agpkg_home=agpkg_home,
                )
        raise RecipeValidationError(f"Bundled tool recipe not found: {raw_ref!r}")

    # 3. Repo-relative path (`./...` or containing `/` or ending in `.toml`)
    if "/" in cleaned or cleaned.startswith(".") or cleaned.endswith(".toml"):
        return _load_contained_recipe(
            target_root / cleaned,
            boundary=target_root,
            raw_ref=raw_ref,
            recipes_dir=recipes_dir,
            agpkg_home=agpkg_home,
        )

    # 4. Bare recipe/tool slug (strictly safe characters, resolved via registry roots only)
    if not NAME_RE.match(cleaned) and not (
        "--" in cleaned and all(NAME_RE.match(part) for part in cleaned.split("--", 1))
    ):
        raise RecipeValidationError(
            f"Invalid recipe identifier {raw_ref!r}: expected recipe name, "
            "'tools/<name>', relative path, or 4-level coordinate"
        )

    for tools_root in _bundled_tools_roots():
        tool_raw = tools_root / cleaned
        if tool_raw.exists() or tool_raw.is_symlink():
            return _load_contained_recipe(
                tool_raw,
                boundary=tools_root,
                raw_ref=raw_ref,
                recipes_dir=recipes_dir,
                agpkg_home=agpkg_home,
            )

    from agpkg.lineage import resolve_coord

    entry = resolve_coord(cleaned, recipes_dir=recipes_dir, agpkg_home=agpkg_home)
    return load_recipe(Path(entry.recipe_path), recipes_dir=recipes_dir, agpkg_home=agpkg_home)


def _build_locked_entry(
    ref: str,
    kind_group: Literal["workflow", "tool"],
    recipe: Recipe,
    recipe_path: Path,
) -> LockedRecipeEntry:
    recipe_sha = sha256_bytes(recipe_path.read_bytes())
    tree_sha = _hash_recipe_tree(recipe_path.parent)
    return LockedRecipeEntry(
        ref=ref,
        kind_group=kind_group,
        name=recipe.agent.name,
        coord=recipe.canonical_coord(),
        version=recipe.agent.version,
        tier=recipe.lineage.tier,
        integration_mode=recipe.agent.integration_mode,
        upstream_repo=recipe.agent.upstream_repo,
        upstream_ref=recipe.agent.upstream_ref,
        recipe_sha256=recipe_sha,
        recipe_tree_sha256=tree_sha,
        platforms=list(recipe.runtime.platforms),
        requires_linux_bwrap_internal=recipe.runtime.requires_linux_bwrap_internal,
        shims=list(recipe.runtime.shims),
        mcp_servers=[m.name for m in recipe.mcp],
        roles=recipe.role_ids(),
    )


def _detect_composition_conflicts(entries: list[LockedRecipeEntry]) -> list[str]:
    """Detect duplicate coordinates, conflicting shims, MCP servers, or upstream_refs."""
    conflicts: list[str] = []
    coord_counts: dict[str, list[str]] = {}
    shim_owners: dict[str, list[str]] = {}
    mcp_owners: dict[str, list[str]] = {}
    agent_refs: dict[str, set[str]] = {}

    for entry in entries:
        coord_counts.setdefault(entry.coord, []).append(entry.ref)
        if entry.upstream_ref:
            agent_refs.setdefault(entry.name, set()).add(entry.upstream_ref)
        for shim in entry.shims:
            if shim in ("python", "python3"):
                continue
            shim_owners.setdefault(shim, []).append(entry.coord)
        for mcp_name in entry.mcp_servers:
            mcp_owners.setdefault(mcp_name, []).append(entry.coord)

    for coord, refs in sorted(coord_counts.items()):
        if len(refs) > 1:
            conflicts.append(
                f"Duplicate coordinate {coord!r} referenced multiple times: {', '.join(refs)}"
            )
    for agent_name, refs in sorted(agent_refs.items()):
        if len(refs) > 1:
            conflicts.append(
                f"Conflicting upstream_ref SHAs for agent {agent_name!r}: {', '.join(sorted(refs))}"
            )
    for shim, owners in sorted(shim_owners.items()):
        if len(set(owners)) > 1:
            conflicts.append(
                f"Shim collision on {shim!r} declared by multiple recipes: {', '.join(owners)}"
            )
    for mcp_name, owners in sorted(mcp_owners.items()):
        if len(set(owners)) > 1:
            conflicts.append(
                f"MCP server name collision on {mcp_name!r} declared by: {', '.join(owners)}"
            )
    return conflicts


def init_project_manifest(
    target_root: Path,
    *,
    name: str | None = None,
    description: str = "Declarative agpkg workspace environment",
    harnesses: list[HarnessName] | None = None,
    workflows: list[str] | None = None,
    tools: list[str] | None = None,
    recipes: list[str] | None = None,
    model_profile: str | None = None,
    sandbox: SandboxMode = "native",
    force: bool = False,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Scaffold `agpkg.project.toml` in a project directory (never inside $HOME or /)."""
    resolved_target = guard_not_home_target(target_root)
    if not resolved_target.is_dir():
        raise AgpkgError(f"Target project directory does not exist: {resolved_target}")

    manifest_path = resolved_target / DEFAULT_MANIFEST_FILENAME
    if manifest_path.is_symlink():
        raise AgpkgError(f"Refusing to overwrite symlinked project manifest: {manifest_path}")
    if manifest_path.exists() and not force:
        raise AgpkgError(
            f"Project manifest already exists at {manifest_path}. Pass --force to overwrite."
        )

    if harnesses:
        selected_harnesses = list(harnesses)
    else:
        probes = detect_installed_harnesses(workspace_root=resolved_target)
        detected = [h for h in ALL_HARNESSES if probes[h]["available"]]
        selected_harnesses = detected or ["claude"]

    resolved_profile = validate_profile_exists(
        model_profile or get_active_profile_name(agpkg_home),
        agpkg_home=agpkg_home,
    )
    proj_name = (name or resolved_target.name or "agpkg-project").strip()
    wf_list = dedupe_preserve_order(
        workflows if workflows is not None else ["verify::local::deep-code-review::main"]
    )
    tool_list = dedupe_preserve_order(tools or [])
    recipe_sources = dedupe_preserve_order(recipes or [])

    try:
        manifest = ProjectManifest(
            project=ProjectMeta(name=proj_name, description=description),
            defaults=ProjectDefaults(
                harnesses=selected_harnesses,  # type: ignore[arg-type]
                model_profile=resolved_profile,
                sandbox=sandbox,
            ),
            workflows=ProjectRefsSection(refs=wf_list),
            tools=ProjectRefsSection(refs=tool_list),
            recipes=ProjectCommunityRecipesSection(sources=recipe_sources),
        )
    except ValidationError as exc:
        raise AgpkgError(f"Invalid project manifest specification: {exc}") from exc

    rendered = render_project_manifest_toml(manifest)
    atomic_write_text(manifest_path, rendered)
    return {
        "ok": True,
        "manifest_path": str(manifest_path),
        "project_name": proj_name,
        "harnesses": list(manifest.defaults.harnesses),
        "model_profile": manifest.defaults.model_profile,
        "sandbox": manifest.defaults.sandbox,
        "workflows": list(manifest.workflows.refs),
        "tools": list(manifest.tools.refs),
    }


def _diff_lockfile(
    existing: ProjectLockfile,
    computed: ProjectLockfile,
) -> list[str]:
    drifts: list[str] = []
    if existing.schema_version != computed.schema_version:
        drifts.append(
            f"schema_version changed: {existing.schema_version} != {computed.schema_version}"
        )
    if existing.project_name != computed.project_name:
        drifts.append(
            f"project_name changed: {existing.project_name!r} != {computed.project_name!r}"
        )
    if existing.manifest_sha256 != computed.manifest_sha256:
        drifts.append("manifest_sha256 changed (agpkg.project.toml modified since lock)")
    if existing.defaults != computed.defaults:
        drifts.append("defaults section changed since lock")

    old_map = {(e.kind_group, e.coord): e for e in existing.entries}
    new_map = {(e.kind_group, e.coord): e for e in computed.entries}
    for key in sorted(set(old_map) | set(new_map)):
        if key not in old_map:
            drifts.append(f"added entry not in lockfile: {key[1]}")
        elif key not in new_map:
            drifts.append(f"removed entry still in lockfile: {key[1]}")
        else:
            old_e = old_map[key]
            new_e = new_map[key]
            if old_e.upstream_ref != new_e.upstream_ref:
                drifts.append(
                    f"upstream_ref drift for {key[1]}: "
                    f"{old_e.upstream_ref} != {new_e.upstream_ref}"
                )
            if old_e.recipe_sha256 != new_e.recipe_sha256:
                drifts.append(f"recipe_sha256 drift for {key[1]}")
            if old_e.recipe_tree_sha256 != new_e.recipe_tree_sha256:
                drifts.append(
                    f"recipe_tree_sha256 drift for {key[1]} (prompt/skill/asset modified)"
                )
            elif old_e != new_e:
                drifts.append(f"locked metadata drift for {key[1]}")

    old_comm = {c.source: c for c in existing.community_recipes}
    new_comm = {c.source: c for c in computed.community_recipes}
    for src in sorted(set(old_comm) | set(new_comm)):
        if src not in old_comm:
            drifts.append(f"added community recipe not in lockfile: {src}")
        elif src not in new_comm:
            drifts.append(f"removed community recipe still in lockfile: {src}")
        elif old_comm[src] != new_comm[src]:
            drifts.append(f"community recipe drift for {src}")

    # Fail-closed backstop: catch any structural mismatch not covered above.
    if not drifts and existing.model_dump(mode="json") != computed.model_dump(mode="json"):
        drifts.append("lockfile content mismatch against computed state")
    return drifts


_ALLOWED_REMOTE_SOURCE_PREFIXES: tuple[str, ...] = (
    "github:",
    "https://",
    "http://",
    "ssh://",
    "git://",
    "git@",
)


def _resolve_community_source_arg(src: str, *, manifest_dir: Path) -> str:
    """Validate and resolve a `[recipes].sources` entry without traversal or symlink escapes.

    Allows remote Git sources (`github:`, `https://`, `http://`, `ssh://`, `git://`, `git@`)
    or strictly repo-contained relative local paths under `manifest_dir`. Rejects `file://`,
    absolute/home paths, `..` traversal, and symlinks escaping `manifest_dir`.
    """
    cleaned = src.strip()
    if not cleaned or "\x00" in cleaned or "\\" in cleaned:
        raise RecipeValidationError(f"Invalid community recipe source: {redact_secrets(src)!r}")
    if cleaned.startswith(_ALLOWED_REMOTE_SOURCE_PREFIXES):
        return cleaned
    if cleaned.startswith("file://") or "://" in cleaned:
        raise RecipeValidationError(
            f"Disallowed URL scheme in [recipes].sources: {redact_secrets(src)!r}"
        )
    if cleaned.startswith(("/", "~")):
        raise RecipeValidationError(
            f"Absolute or home-relative paths are forbidden in [recipes].sources: "
            f"{redact_secrets(src)!r}"
        )
    if ".." in PurePosixPath(cleaned).parts:
        raise RecipeValidationError(
            f"Path traversal ('..') is forbidden in [recipes].sources: {redact_secrets(src)!r}"
        )

    boundary = manifest_dir.resolve()
    raw_local = boundary / cleaned
    if raw_local.is_symlink() or has_symlink_ancestor(boundary, raw_local):
        raise RecipeValidationError(
            f"Community recipe source traverses a symlink: {redact_secrets(src)!r}"
        )
    candidate = raw_local.resolve()
    if not candidate.is_relative_to(boundary):
        raise RecipeValidationError(
            f"Community recipe source escapes project root: {redact_secrets(src)!r}"
        )
    if candidate.is_dir():
        toml_raw = raw_local / "agpkg.toml"
        if toml_raw.is_symlink() or has_symlink_ancestor(boundary, toml_raw):
            raise RecipeValidationError(
                f"Community recipe agpkg.toml traverses a symlink: {redact_secrets(src)!r}"
            )
    return str(candidate)


def _collect_locked_community_recipes(
    manifest: ProjectManifest,
    *,
    manifest_dir: Path,
    agpkg_home: Path | None,
) -> list[LockedCommunityRecipe]:
    if not manifest.recipes.sources:
        return []
    installed = list_installed_recipes(agpkg_home=agpkg_home)
    by_source = {r.source: r for r in installed}
    locked: list[LockedCommunityRecipe] = []
    for raw_src in manifest.recipes.sources:
        resolved_src = _resolve_community_source_arg(raw_src, manifest_dir=manifest_dir)
        rec = by_source.get(redact_secrets(resolved_src)) or by_source.get(redact_secrets(raw_src))
        if rec is None:
            continue
        rpath = Path(rec.recipe_path)
        tree_sha = _hash_recipe_tree(rpath.parent) if rpath.is_file() else ""
        locked.append(
            LockedCommunityRecipe(
                source=redact_secrets(raw_src),
                name=rec.name,
                coord=rec.coord,
                source_commit=rec.source_commit,
                recipe_tree_sha256=tree_sha,
            )
        )
    locked.sort(key=lambda c: (c.source, c.coord))
    return locked


def _resolve_manifest_and_lock_paths(
    resolved_target: Path,
    manifest_path: Path | None,
) -> tuple[Path, Path]:
    if manifest_path is None:
        mpath_raw = resolved_target / DEFAULT_MANIFEST_FILENAME
        if mpath_raw.is_symlink() or has_symlink_ancestor(resolved_target, mpath_raw):
            raise AgpkgError(f"Refusing to load symlinked project manifest: {mpath_raw}")
        mpath = mpath_raw.resolve()
        if not mpath.is_relative_to(resolved_target):
            raise AgpkgError(f"Manifest path escapes target directory: {mpath}")
    else:
        mpath_raw = manifest_path.expanduser()
        if mpath_raw.is_symlink():
            raise AgpkgError(f"Refusing to load symlinked project manifest: {mpath_raw}")
        mpath = mpath_raw.resolve()

    lock_raw = mpath.parent / DEFAULT_LOCK_FILENAME
    if lock_raw.is_symlink():
        raise AgpkgError(f"Refusing to use symlinked project lockfile: {lock_raw}")
    guard_not_home_target(mpath.parent)
    return mpath, lock_raw.resolve()


def sync_project(
    target_root: Path,
    *,
    manifest_path: Path | None = None,
    frozen: bool = False,
    install_envs: bool = False,
    init_bootloaders: bool = True,
    dry_run: bool = False,
    agpkg_home: Path | None = None,
    recipes_dir: Path | None = None,
) -> dict[str, Any]:
    """Reconcile a project against `agpkg.project.toml` and deterministic `agpkg.lock.json`."""
    resolved_target = guard_not_home_target(target_root)
    if not resolved_target.is_dir():
        raise AgpkgError(f"Target project directory does not exist: {resolved_target}")

    mpath, lock_path = _resolve_manifest_and_lock_paths(resolved_target, manifest_path)
    manifest = load_project_manifest(mpath)
    manifest_sha = sha256_bytes(mpath.read_bytes())

    # Validate model_profile eagerly (even in --dry-run) so unknown profiles fail closed.
    validate_profile_exists(manifest.defaults.model_profile, agpkg_home=agpkg_home)

    installed_community: list[dict[str, Any]] = []
    if not dry_run and not frozen and manifest.recipes.sources:
        existing_installed = list_installed_recipes(agpkg_home=agpkg_home)
        existing_by_source = {r.source: r for r in existing_installed}
        for src in manifest.recipes.sources:
            resolved_src = _resolve_community_source_arg(src, manifest_dir=mpath.parent)
            redacted_src = redact_secrets(resolved_src)
            if redacted_src in existing_by_source:
                installed_community.append(
                    {
                        **existing_by_source[redacted_src].model_dump(mode="json"),
                        "status": "already_installed",
                    }
                )
                continue
            try:
                rec_installed = install_recipe(resolved_src, force=False, agpkg_home=agpkg_home)
                existing_by_source[rec_installed.source] = rec_installed
                installed_community.append(
                    {
                        **rec_installed.model_dump(mode="json"),
                        "status": "installed",
                    }
                )
            except RecipeValidationError as exc:
                if "already installed" in str(exc):
                    installed_community.append(
                        {
                            "source": redact_secrets(src),
                            "status": "already_installed",
                            "detail": redact_secrets(str(exc)),
                        }
                    )
                else:
                    raise

    resolved_items: list[tuple[str, Literal["workflow", "tool"], Recipe, Path]] = []
    for ref in manifest.workflows.refs:
        rec, rpath = _resolve_tool_or_workflow_ref(
            ref,
            target_root=resolved_target,
            recipes_dir=recipes_dir,
            agpkg_home=agpkg_home,
        )
        resolved_items.append((ref, "workflow", rec, rpath))
    for ref in manifest.tools.refs:
        rec, rpath = _resolve_tool_or_workflow_ref(
            ref,
            target_root=resolved_target,
            recipes_dir=recipes_dir,
            agpkg_home=agpkg_home,
        )
        resolved_items.append((ref, "tool", rec, rpath))

    locked_entries = sorted(
        [
            _build_locked_entry(ref, kind_group, rec, rpath)
            for ref, kind_group, rec, rpath in resolved_items
        ],
        key=lambda e: (e.kind_group, e.coord),
    )
    conflicts = _detect_composition_conflicts(locked_entries)
    if conflicts:
        raise AgpkgError(
            "Environment composition conflicts detected:\n- " + "\n- ".join(conflicts)
        )

    locked_community = _collect_locked_community_recipes(
        manifest,
        manifest_dir=mpath.parent,
        agpkg_home=agpkg_home,
    )
    computed_lock = ProjectLockfile(
        project_name=manifest.project.name,
        manifest_sha256=manifest_sha,
        defaults=manifest.defaults,
        entries=locked_entries,
        community_recipes=locked_community,
    )

    if frozen:
        if not lock_path.is_file():
            raise AgpkgError(
                f"Frozen sync failed: lockfile missing at {lock_path}. "
                "Run `agpkg sync` first to generate agpkg.lock.json."
            )
        existing_lock = load_project_lockfile(lock_path)
        drifts = _diff_lockfile(existing_lock, computed_lock)
        if drifts:
            raise AgpkgError(
                "Frozen sync failed — workspace drifted from agpkg.lock.json:\n- "
                + "\n- ".join(drifts)
            )

    current_plat = current_host_platform()
    platform_warnings: list[dict[str, str]] = []
    for _ref, _kind, rec, _rpath in resolved_items:
        if current_plat not in rec.runtime.platforms:
            note = rec.runtime.platform_notes or (
                f"Recipe {rec.canonical_coord()} declares platforms={rec.runtime.platforms}, "
                f"current host is {current_plat}."
            )
            platform_warnings.append(
                {
                    "coord": rec.canonical_coord(),
                    "name": rec.agent.name,
                    "host_platform": current_plat,
                    "supported_platforms": ",".join(rec.runtime.platforms),
                    "note": note,
                }
            )

    provisioned_envs: list[dict[str, Any]] = []
    if install_envs and not dry_run:
        existing_env_map = {m.name: m for m in list_envs(agpkg_home)}
        for _ref, _kind, rec, rpath in resolved_items:
            needs_env = bool(rec.agent.upstream_repo or rec.runtime.install_steps)
            if not needs_env:
                continue
            target_env_name = env_name_for_recipe(rec)
            existing_meta = existing_env_map.get(target_env_name)
            if (
                existing_meta is not None
                and existing_meta.upstream_ref == rec.agent.upstream_ref
            ):
                provisioned_envs.append(
                    {
                        "name": target_env_name,
                        "coord": rec.canonical_coord(),
                        "status": "already_installed",
                        "upstream_ref": existing_meta.upstream_ref,
                    }
                )
                continue
            meta = create_env(
                rpath,
                agpkg_home=agpkg_home,
                force=existing_meta is not None,
                recipes_dir=recipes_dir,
            )
            existing_env_map[meta.name] = meta
            provisioned_envs.append(
                {
                    "name": meta.name,
                    "coord": rec.canonical_coord(),
                    "status": "installed",
                    "upstream_ref": meta.upstream_ref,
                    "env_dir": meta.env_dir,
                }
            )

    bootloader_files: dict[str, list[str]] = {}
    if init_bootloaders and not dry_run:
        bootloader_files = init_harness(
            resolved_target,
            list(manifest.defaults.harnesses),
            bootloader=True,
            model_profile=manifest.defaults.model_profile,
            agpkg_home=agpkg_home,
        )

    if not dry_run and not frozen:
        write_redacted_json(lock_path, computed_lock.model_dump(mode="json"))

    return {
        "ok": True,
        "dry_run": dry_run,
        "frozen": frozen,
        "target_root": str(resolved_target),
        "manifest_path": str(mpath),
        "lock_path": str(lock_path),
        "project_name": manifest.project.name,
        "entry_count": len(locked_entries),
        "entries": [e.model_dump(mode="json") for e in locked_entries],
        "community_recipes": [c.model_dump(mode="json") for c in locked_community],
        "installed_community_recipes": installed_community,
        "provisioned_envs": provisioned_envs,
        "bootloader_files": bootloader_files,
        "platform_warnings": platform_warnings,
    }


def project_status(
    target_root: Path,
    *,
    manifest_path: Path | None = None,
    agpkg_home: Path | None = None,
    recipes_dir: Path | None = None,
) -> dict[str, Any]:
    """Return a unified conda-like status snapshot of project manifest, lock, envs, and runs."""
    resolved_target = target_root.expanduser().resolve()
    mpath_raw = (
        manifest_path.expanduser()
        if manifest_path is not None
        else (resolved_target / DEFAULT_MANIFEST_FILENAME)
    )
    lock_raw = mpath_raw.parent / DEFAULT_LOCK_FILENAME

    manifest_status: dict[str, Any] = {
        "present": mpath_raw.exists() or mpath_raw.is_symlink(),
        "manifest_path": str(mpath_raw),
        "lock_path": str(lock_raw),
        "lock_state": "no_manifest",
        "drifts": [],
    }
    if mpath_raw.exists() or mpath_raw.is_symlink():
        try:
            manifest = load_project_manifest(mpath_raw)
        except AgpkgError as exc:
            manifest_status["lock_state"] = "invalid_manifest"
            manifest_status["drifts"] = [redact_secrets(str(exc))]
            manifest = None

        if manifest is not None:
            mpath = mpath_raw.resolve()
            manifest_status["manifest_path"] = str(mpath)
            manifest_status["lock_path"] = str(mpath.parent / DEFAULT_LOCK_FILENAME)
            manifest_status["project_name"] = manifest.project.name
            manifest_status["workflows"] = list(manifest.workflows.refs)
            manifest_status["tools"] = list(manifest.tools.refs)
            manifest_status["defaults"] = manifest.defaults.model_dump(mode="json")
            lock_candidate = mpath.parent / DEFAULT_LOCK_FILENAME
            if not lock_candidate.exists() and not lock_candidate.is_symlink():
                manifest_status["lock_state"] = "missing_lock"
            else:
                try:
                    existing_lock = load_project_lockfile(lock_candidate)
                except AgpkgError as exc:
                    manifest_status["lock_state"] = "invalid_lock"
                    manifest_status["drifts"] = [redact_secrets(str(exc))]
                    existing_lock = None

                if existing_lock is not None:
                    resolved_entries: list[LockedRecipeEntry] = []
                    resolution_errors: list[str] = []
                    for ref in manifest.workflows.refs:
                        try:
                            rec, rpath = _resolve_tool_or_workflow_ref(
                                ref,
                                target_root=resolved_target,
                                recipes_dir=recipes_dir,
                                agpkg_home=agpkg_home,
                            )
                            resolved_entries.append(
                                _build_locked_entry(ref, "workflow", rec, rpath)
                            )
                        except AgpkgError as exc:
                            resolution_errors.append(f"workflow {ref!r}: {exc}")
                    for ref in manifest.tools.refs:
                        try:
                            rec, rpath = _resolve_tool_or_workflow_ref(
                                ref,
                                target_root=resolved_target,
                                recipes_dir=recipes_dir,
                                agpkg_home=agpkg_home,
                            )
                            resolved_entries.append(_build_locked_entry(ref, "tool", rec, rpath))
                        except AgpkgError as exc:
                            resolution_errors.append(f"tool {ref!r}: {exc}")
                    if resolution_errors:
                        manifest_status["lock_state"] = "unresolved"
                        manifest_status["drifts"] = resolution_errors
                    else:
                        computed_lock = ProjectLockfile(
                            project_name=manifest.project.name,
                            manifest_sha256=sha256_bytes(mpath.read_bytes()),
                            defaults=manifest.defaults,
                            entries=sorted(
                                resolved_entries, key=lambda e: (e.kind_group, e.coord)
                            ),
                            community_recipes=_collect_locked_community_recipes(
                                manifest,
                                manifest_dir=mpath.parent,
                                agpkg_home=agpkg_home,
                            ),
                        )
                        drifts = _diff_lockfile(existing_lock, computed_lock)
                        manifest_status["lock_state"] = "in_sync" if not drifts else "drifted"
                        manifest_status["drifts"] = drifts

    harness_probes = detect_installed_harnesses(workspace_root=resolved_target)
    installed_envs = list_envs(agpkg_home)
    runs_dir = get_runs_dir(agpkg_home)
    recent_runs: list[dict[str, Any]] = []
    if runs_dir.is_dir():
        for state_file in runs_dir.glob("*/state.json"):
            try:
                raw = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            recent_runs.append(
                {
                    "run_id": raw.get("run_id"),
                    "agent_name": raw.get("agent_name"),
                    "status": raw.get("status"),
                    "target_repo": raw.get("target_repo"),
                    "sandbox": raw.get("sandbox"),
                    "updated_at": str(raw.get("updated_at") or ""),
                }
            )
        recent_runs.sort(key=lambda r: (r["updated_at"], str(r["run_id"] or "")), reverse=True)
        recent_runs = recent_runs[:10]

    return {
        "ok": True,
        "target_root": str(resolved_target),
        "agpkg_home": str(get_agpkg_home(agpkg_home)),
        "active_profile": get_active_profile_name(agpkg_home),
        "isolation_runtime": probe_isolation_runtime(),
        "manifest": manifest_status,
        "harnesses": {
            h: {
                "available": harness_probes[h]["available"],
                "bootloader_installed": harness_probes[h]["bootloader_installed"],
            }
            for h in ALL_HARNESSES
        },
        "installed_envs": [
            {
                "name": m.name,
                "version": m.version,
                "upstream_ref": m.upstream_ref,
                "shims": m.shims,
            }
            for m in installed_envs
        ],
        "recent_runs": recent_runs,
    }


def export_env_manifest(
    *,
    env_names: list[str] | None = None,
    project_name: str = "exported-agpkg-stack",
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Export installed isolated environments into a reproducible `agpkg.project.toml`."""
    all_envs = list_envs(agpkg_home)
    if env_names:
        wanted = set(env_names)
        selected = [m for m in all_envs if m.name in wanted]
        missing = sorted(wanted - {m.name for m in selected})
        if missing:
            raise AgpkgError(f"Requested env(s) not installed: {', '.join(missing)}")
    else:
        selected = all_envs

    workflows: list[str] = []
    tools: list[str] = []
    pinned: list[dict[str, Any]] = []
    for meta in selected:
        rpath = Path(meta.recipe_path)
        coord = meta.name
        is_tool = rpath.parent.parent.name in ("tools", "_bundled_tools")
        if rpath.is_file():
            try:
                rec, _ = load_recipe(rpath, agpkg_home=agpkg_home)
                coord = rec.canonical_coord()
            except AgpkgError:
                pass
        if is_tool and NAME_RE.match(meta.name):
            tools.append(f"tools/{meta.name}")
        else:
            workflows.append(coord)
        pinned.append(
            {
                "name": meta.name,
                "coord": coord,
                "version": meta.version,
                "upstream_repo": meta.upstream_repo,
                "upstream_ref": meta.upstream_ref,
                "shims": list(meta.shims),
            }
        )

    manifest = ProjectManifest(
        project=ProjectMeta(
            name=project_name,
            description="Exported from installed $AGPKG_HOME environments",
        ),
        defaults=ProjectDefaults(
            harnesses=["claude"],
            model_profile=get_active_profile_name(agpkg_home),
            sandbox="native",
        ),
        workflows=ProjectRefsSection(refs=dedupe_preserve_order(workflows)),
        tools=ProjectRefsSection(refs=dedupe_preserve_order(tools)),
    )
    return {
        "ok": True,
        "count": len(pinned),
        "envs": pinned,
        "toml": render_project_manifest_toml(manifest),
    }


def _reject_unsafe_shell_chars(value: str, label: str) -> str:
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        raise AgpkgError(f"Refusing to emit control characters in shell {label}: {value!r}")
    return value


def _fish_quote(value: str) -> str:
    """Safely quote a literal string for Fish shell single quotes (escapes \\ and ')."""
    _reject_unsafe_shell_chars(value, "value")
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def render_env_activate_script(
    env_name: str,
    *,
    shell: Literal["posix", "fish"] = "posix",
    agpkg_home: Path | None = None,
) -> str:
    """Render a zero-pollution subshell activation snippet (`eval \"$(agpkg env activate)\"`).

    Never modifies ~/.zshrc, ~/.bashrc, or fish config; saves prior PATH / VIRTUAL_ENV on
    first activation so repeated activation or switching envs never stacks stale PATH entries.
    """
    if shell not in ("posix", "fish"):
        raise AgpkgError(f"Unsupported shell {shell!r}: expected 'posix' or 'fish'")
    cleaned = env_name.strip()
    if not ENV_NAME_RE.match(cleaned) or ".." in cleaned:
        raise AgpkgError(f"Invalid environment name: {env_name!r}")
    meta = inspect_env(cleaned, agpkg_home=agpkg_home)
    if not ENV_NAME_RE.match(meta.name) or ".." in meta.name:
        raise AgpkgError(f"Corrupt environment metadata name: {meta.name!r}")

    home_dir = _reject_unsafe_shell_chars(str(get_agpkg_home(agpkg_home).resolve()), "AGPKG_HOME")
    env_dir = _reject_unsafe_shell_chars(str(Path(meta.env_dir).resolve()), "env_dir")
    shims_dir = _reject_unsafe_shell_chars(str(Path(meta.shims_dir).resolve()), "shims_dir")
    venv_path = Path(meta.venv_dir).resolve() if meta.venv_dir else None
    venv_exists = venv_path is not None and venv_path.is_dir()
    venv_bin = (venv_path / "bin") if venv_exists else None

    path_parts = [shims_dir]
    if venv_bin is not None and venv_bin.is_dir():
        path_parts.append(_reject_unsafe_shell_chars(str(venv_bin), "venv_bin"))
    prefix = ":".join(path_parts)

    if shell == "fish":
        lines = [
            "if not set -q _AGPKG_OLD_PATH",
            "  set -gx -- _AGPKG_OLD_PATH $PATH",
            "  if set -q VIRTUAL_ENV",
            "    set -gx -- _AGPKG_OLD_VIRTUAL_ENV $VIRTUAL_ENV",
            "  end",
            "else",
            "  set -gx -- PATH $_AGPKG_OLD_PATH",
            "end",
            f"set -gx -- AGPKG_HOME {_fish_quote(home_dir)}",
            f"set -gx -- AGPKG_ACTIVE_ENV {_fish_quote(cleaned)}",
            f"set -gx -- AGPKG_ENV_DIR {_fish_quote(env_dir)}",
        ]
        if venv_exists and venv_path is not None:
            lines.append(
                f"set -gx -- VIRTUAL_ENV "
                f"{_fish_quote(_reject_unsafe_shell_chars(str(venv_path), 'venv_dir'))}"
            )
        else:
            lines.append("set -e VIRTUAL_ENV")
        for part in reversed(path_parts):
            lines.append(f"set -gx -- PATH {_fish_quote(part)} $PATH")
        return "\n".join(lines) + "\n"

    lines = [
        'if [ -z "${_AGPKG_OLD_PATH+x}" ]; then',
        '  export _AGPKG_OLD_PATH="$PATH"',
        '  if [ -n "${VIRTUAL_ENV+x}" ]; then',
        '    export _AGPKG_OLD_VIRTUAL_ENV="$VIRTUAL_ENV"',
        "  fi",
        "else",
        '  export PATH="$_AGPKG_OLD_PATH"',
        "fi",
        f"export AGPKG_HOME={shlex.quote(home_dir)}",
        f"export AGPKG_ACTIVE_ENV={shlex.quote(cleaned)}",
        f"export AGPKG_ENV_DIR={shlex.quote(env_dir)}",
    ]
    if venv_exists and venv_path is not None:
        safe_venv = _reject_unsafe_shell_chars(str(venv_path), "venv_dir")
        lines.append(f"export VIRTUAL_ENV={shlex.quote(safe_venv)}")
    else:
        lines.append("unset VIRTUAL_ENV")
    lines.append(f'export PATH={shlex.quote(prefix)}"${{PATH:+:${{PATH}}}}"')
    return "\n".join(lines) + "\n"


def render_env_deactivate_script(*, shell: Literal["posix", "fish"] = "posix") -> str:
    """Render shell statements that cleanly restore PATH and unset agpkg activation vars."""
    if shell not in ("posix", "fish"):
        raise AgpkgError(f"Unsupported shell {shell!r}: expected 'posix' or 'fish'")
    if shell == "fish":
        return "\n".join(
            [
                "if set -q _AGPKG_OLD_PATH",
                "  set -gx -- PATH $_AGPKG_OLD_PATH",
                "  set -e _AGPKG_OLD_PATH",
                "  if set -q _AGPKG_OLD_VIRTUAL_ENV",
                "    set -gx -- VIRTUAL_ENV $_AGPKG_OLD_VIRTUAL_ENV",
                "    set -e _AGPKG_OLD_VIRTUAL_ENV",
                "  else",
                "    set -e VIRTUAL_ENV",
                "  end",
                "end",
                "set -e AGPKG_ACTIVE_ENV",
                "set -e AGPKG_ENV_DIR",
            ]
        ) + "\n"
    return "\n".join(
        [
            'if [ -n "${_AGPKG_OLD_PATH+x}" ]; then',
            '  export PATH="$_AGPKG_OLD_PATH"',
            "  unset _AGPKG_OLD_PATH",
            '  if [ -n "${_AGPKG_OLD_VIRTUAL_ENV+x}" ]; then',
            '    export VIRTUAL_ENV="$_AGPKG_OLD_VIRTUAL_ENV"',
            "    unset _AGPKG_OLD_VIRTUAL_ENV",
            "  else",
            "    unset VIRTUAL_ENV",
            "  fi",
            "fi",
            "unset AGPKG_ACTIVE_ENV AGPKG_ENV_DIR",
        ]
    ) + "\n"
