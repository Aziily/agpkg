"""Declarative agpkg.toml Schema v1 (1.0 / 1.1) and run lifecycle Pydantic models."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agpkg.errors import RecipeValidationError
from agpkg.paths import get_agpkg_home, installed_recipes_dir

SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REMOTE_REPO_PREFIXES = ("http://", "https://", "git@", "ssh://", "git://")

Capability = Literal["file_read", "file_write", "shell_exec", "search", "mcp"]
IntegrationMode = Literal[
    "native_subagent",
    "mcp_orchestrated",
    "multi_phase_subagent",
    "external_orchestrator",
    "hybrid",
]
WorkspaceMode = Literal["git-worktree", "ro-snapshot", "dedicated-dir"]
SandboxMode = Literal["native", "none"]
ModelTier = Literal["fast", "balanced", "strong"]
BuiltinHarnessName = Literal["claude", "agy", "codex", "dsh", "opencode"]
BUILTIN_HARNESSES: tuple[BuiltinHarnessName, ...] = (
    "claude",
    "agy",
    "codex",
    "dsh",
    "opencode",
)
HarnessName = str
RecipeTier = Literal["verified_live", "install_tested", "experimental"]


class RunStatus(StrEnum):
    """Standard run lifecycle (SPEC.md Section 3.2)."""

    PREPARED = "PREPARED"
    RUNNING = "RUNNING"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    CLEANED = "CLEANED"


class AgentMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    version: str = "0.1.0"
    description: str
    upstream_repo: str = ""
    upstream_ref: str = ""
    integration_mode: IntegrationMode = "native_subagent"

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(
                f"Invalid agent name {v!r}: must match ^[a-z0-9][a-z0-9_-]{{0,63}}$"
            )
        return v

    @model_validator(mode="after")
    def _validate_upstream_ref(self) -> AgentMeta:
        # Remote GitHub/HTTPS/SSH/Git upstream repos must pin a 40-char commit SHA.
        if self.upstream_repo.startswith(REMOTE_REPO_PREFIXES) and not SHA40_RE.match(
            self.upstream_ref
        ):
            raise ValueError(
                "Production recipes with remote upstream_repo must pin a 40-char commit SHA "
                f"in upstream_ref (got {self.upstream_ref!r})"
            )
        return self


class LineageSpec(BaseModel):
    """Optional 4-level coordinate and derivative lineage metadata (Schema v1.1)."""

    model_config = ConfigDict(extra="forbid")

    kind: str = "general"
    source: str = "local"
    branch: str = "main"
    tier: RecipeTier = "experimental"
    parent: str = ""
    parent_upstream_ref: str = ""
    overlay_notes: str = ""

    @field_validator("kind", "source", "branch")
    @classmethod
    def _validate_coord_segment(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(
                f"Invalid lineage coordinate segment {v!r}: must match {NAME_RE.pattern}"
            )
        return v

    @field_validator("parent")
    @classmethod
    def _validate_parent(cls, v: str) -> str:
        if not v:
            return v
        if "::" in v:
            parts = v.split("::")
            if len(parts) != 4 or not all(NAME_RE.match(part) for part in parts):
                raise ValueError(
                    f"Invalid lineage parent {v!r}: expected agent name or 4-part "
                    "'<kind>::<source>::<agent_name>::<branch>'"
                )
            return v
        if not NAME_RE.match(v):
            raise ValueError(
                f"Invalid lineage parent {v!r}: must match {NAME_RE.pattern} or 4-part coordinate"
            )
        return v

    @field_validator("parent_upstream_ref")
    @classmethod
    def _validate_parent_upstream_ref(cls, v: str) -> str:
        if not v:
            return v
        if v.startswith("-") or any(ch.isspace() for ch in v):
            raise ValueError(f"Invalid parent_upstream_ref {v!r}")
        return v


PlatformName = Literal["linux", "darwin"]


class RuntimeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    python: str = ">=3.11"
    node: str | None = None
    system_bins: list[str] = Field(default_factory=lambda: ["git"])
    install_steps: list[str] = Field(default_factory=list)
    shims: list[str] = Field(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list)
    platforms: list[PlatformName] = Field(
        default_factory=lambda: ["linux", "darwin"],
        min_length=1,
    )
    requires_linux_bwrap_internal: bool = False
    platform_notes: str = ""

    @field_validator("platforms")
    @classmethod
    def _dedupe_platforms(cls, v: list[PlatformName]) -> list[PlatformName]:
        seen: list[PlatformName] = []
        for item in v:
            if item not in seen:
                seen.append(item)
        if not seen:
            raise ValueError("runtime.platforms must declare at least one platform")
        return seen


class IsolationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_mode: WorkspaceMode = "git-worktree"
    sandbox: SandboxMode = "native"
    readonly_paths: list[str] = Field(default_factory=list)
    hidden_paths: list[str] = Field(default_factory=list)
    extra_expose_paths: list[str] = Field(default_factory=list)
    gpu_passthrough: bool = False


class FidelitySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hash_protected_globs: list[str] = Field(default_factory=list)
    verify_command: str = ""
    cleanup_command: str = ""
    preserve_roles: bool = True


class HarnessSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capabilities: list[Capability] = Field(
        default_factory=lambda: ["file_read", "file_write", "shell_exec", "search"]
    )
    isolate_parent_context: bool = True
    model_tier: ModelTier = "balanced"
    max_turns: int = Field(default=40, ge=1, le=500)


class McpServerSpec(BaseModel):
    """Env-scoped external MCP tool server packaged inside an agent's isolated environment.

    Mounted strictly per run inside ``run_dir`` / ``harness_home`` across all 4 harnesses
    without modifying host global dotfiles. Not used for ``agpkg``'s own control plane,
    which is 100% native Harness subagents + CLI.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    startup_timeout_s: float = Field(default=15.0, gt=0)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(
                f"Invalid MCP server name {v!r}: must match {NAME_RE.pattern}"
            )
        return v


class RoleSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    description: str = ""
    prompt_source: str
    readonly: bool = False
    readonly_paths: list[str] = Field(default_factory=list)
    hidden_paths: list[str] = Field(default_factory=list)
    allowed_tools: list[Capability] = Field(
        default_factory=lambda: ["file_read", "file_write", "shell_exec"]
    )
    phase: int = Field(default=1, ge=1)
    model_tier: ModelTier | None = None
    max_turns: int | None = Field(default=None, ge=1, le=500)
    skill_sources: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(f"Invalid role id {v!r}")
        return v


class WorkflowSpec(BaseModel):
    """Optional advisory workflow playbook metadata for main-agent orchestration."""

    model_config = ConfigDict(extra="forbid")

    guide: str = ""
    recommended_flow: list[str] = Field(default_factory=list)
    notes: str = ""


class Recipe(BaseModel):
    """Top-level parsed representation of recipes/<name>/agpkg.toml (Schema v1.0 / v1.1)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0", "1.1"] = "1.0"
    agent: AgentMeta
    lineage: LineageSpec = Field(default_factory=LineageSpec)
    workflow: WorkflowSpec = Field(default_factory=WorkflowSpec)
    runtime: RuntimeSpec = Field(default_factory=RuntimeSpec)
    isolation: IsolationSpec = Field(default_factory=IsolationSpec)
    fidelity: FidelitySpec = Field(default_factory=FidelitySpec)
    harness: HarnessSpec = Field(default_factory=HarnessSpec)
    mcp: list[McpServerSpec] = Field(default_factory=list)
    roles: list[RoleSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_roles(self) -> Recipe:
        seen: set[str] = set()
        for role in self.roles:
            if role.id in seen:
                raise ValueError(f"Duplicate role id {role.id!r}")
            seen.add(role.id)
        return self

    def canonical_coord(self) -> str:
        """Return canonical 4-level coordinate '<kind>::<source>::<agent_name>::<branch>'."""
        return (
            f"{self.lineage.kind}::{self.lineage.source}::"
            f"{self.agent.name}::{self.lineage.branch}"
        )

    def role_ids(self) -> list[str]:
        return [role.id for role in self.roles]

    def get_role(self, role_id: str) -> RoleSpec:
        for role in self.roles:
            if role.id == role_id:
                return role
        available = ", ".join(self.role_ids()) or "none"
        raise RecipeValidationError(
            f"Unknown role {role_id!r} for agent {self.agent.name!r} (available: {available})"
        )


class EnvMetadata(BaseModel):
    """Persisted metadata for an installed environment under $AGPKG_HOME/envs/<name>/env.json."""

    name: str
    version: str
    recipe_path: str
    upstream_repo: str = ""
    upstream_ref: str = ""
    store_dir: str | None = None
    env_dir: str
    venv_dir: str | None = None
    shims_dir: str
    shims: list[str] = Field(default_factory=list)
    mcp_servers: list[str] = Field(default_factory=list)
    installed_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class FreezeManifest(BaseModel):
    """SHA-256 snapshot of protected paths captured at PREPARED / freeze time."""

    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    globs: list[str] = Field(default_factory=list)
    protected_dirs: list[str] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)
    symlinks: dict[str, str] = Field(default_factory=dict)


class VerifyResult(BaseModel):
    """Structured output of deterministic agpkg verify."""

    run_id: str
    ok: bool
    status: Literal["PASS", "FAIL_TAMPERED", "FAIL_VERIFY_CMD", "FAIL_ERROR"]
    tampered_files: list[str] = Field(default_factory=list)
    missing_files: list[str] = Field(default_factory=list)
    unexpected_files: list[str] = Field(default_factory=list)
    verify_command: str = ""
    verify_returncode: int | None = None
    verify_stdout: str = ""
    verify_stderr: str = ""
    diff_path: str | None = None
    error: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    verified_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class RunState(BaseModel):
    """Persisted state machine record under $AGPKG_HOME/runs/<run_id>/state.json."""

    run_id: str
    agent_name: str
    recipe_path: str
    status: RunStatus = RunStatus.PREPARED
    harness: list[HarnessName] = Field(default_factory=list)
    model_profile: str = "default"
    mode: Literal["static", "bootloader"] = "static"
    target_repo: str
    workspace_dir: str
    workspace_mode: WorkspaceMode
    worktree_branch: str | None = None
    sandbox: SandboxMode = "native"
    readonly_paths: list[str] = Field(default_factory=list)
    hidden_paths: list[str] = Field(default_factory=list)
    extra_expose_paths: list[str] = Field(default_factory=list)
    frozen_manifest_path: str | None = None
    boot_doc_path: str | None = None
    generated_files: list[str] = Field(default_factory=list)
    mcp_configs: list[str] = Field(default_factory=list)
    background_pids: list[int] = Field(default_factory=list)
    audit_log_path: str
    report_path: str | None = None
    workspace_cleaned: bool = False
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    active_phase: int = 1
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("harness")
    @classmethod
    def _validate_harnesses(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v:
            cleaned = raw.strip().lower()
            if not NAME_RE.match(cleaned):
                raise ValueError(
                    f"Invalid harness name {raw!r}: must match {NAME_RE.pattern}"
                )
            out.append(cleaned)
        return out


@dataclass(frozen=True)
class AgentCoord:
    """Structured 4-level agent coordinate: <kind>::<source>::<agent_name>::<branch>[@<role>]."""

    kind: str
    source: str
    agent_name: str
    branch: str
    role: str | None = None

    def __post_init__(self) -> None:
        for field_name, value in (
            ("kind", self.kind),
            ("source", self.source),
            ("agent_name", self.agent_name),
            ("branch", self.branch),
        ):
            if not NAME_RE.match(value):
                raise RecipeValidationError(
                    f"Invalid {field_name} segment {value!r} in agent coordinate: "
                    f"must match {NAME_RE.pattern}"
                )
        if self.role is not None and not NAME_RE.match(self.role):
            raise RecipeValidationError(
                f"Invalid role segment {self.role!r} in agent coordinate: "
                f"must match {NAME_RE.pattern}"
            )

    @property
    def canonical(self) -> str:
        """Canonical 4-level coordinate without any '@<role>' suffix."""
        return f"{self.kind}::{self.source}::{self.agent_name}::{self.branch}"

    @property
    def full_ref(self) -> str:
        """Canonical coordinate with optional '@<role>' suffix."""
        return f"{self.canonical}@{self.role}" if self.role else self.canonical

    @property
    def derivative_slug(self) -> str:
        """Directory slug '<agent_name>--<branch>' for derivatives."""
        return f"{self.agent_name}--{self.branch}"

    def __str__(self) -> str:
        return self.full_ref


def parse_agent_coord(ref: str | Path) -> tuple[str, str | None, AgentCoord | None]:
    """Parse 1-part, 2-part, or 4-part agent references into (pkg_ref, role_id, coord).

    Supported forms:
      - 1-part: ``<pkg>`` -> ``(pkg_ref, None, None)``
      - 2-part: ``<pkg>::<role>`` -> ``(pkg_ref, role_id, None)``
      - 4-part: ``<kind>::<source>::<agent_name>::<branch>[@<role>]``
        -> ``("<kind>::<source>::<agent_name>::<branch>", role_id, AgentCoord(...))``
    """
    raw = str(ref)
    if not raw.strip():
        raise RecipeValidationError(f"Invalid empty agent ref: {raw!r}")

    if "::" not in raw:
        return raw, None, None

    parts = raw.split("::")
    if len(parts) == 2:
        pkg_clean = parts[0].strip()
        role_clean = parts[1].strip()
        if not pkg_clean or not role_clean:
            raise RecipeValidationError(
                f"Invalid hierarchical agent ref {raw!r}: expected '<pkg>::<role>'"
            )
        if not NAME_RE.match(role_clean):
            raise RecipeValidationError(
                f"Invalid role segment {role_clean!r} in {raw!r}: must match {NAME_RE.pattern}"
            )
        return pkg_clean, role_clean, None

    if len(parts) == 4:
        kind, source, agent_name, branch_part = (part.strip() for part in parts)
        role_id: str | None = None
        if "@" in branch_part:
            branch, role_raw = branch_part.split("@", 1)
            branch = branch.strip()
            role_raw = role_raw.strip()
            if not role_raw or "@" in role_raw or not NAME_RE.match(role_raw):
                raise RecipeValidationError(
                    f"Invalid role suffix in agent coordinate {raw!r}: "
                    f"expected '@<role>' matching {NAME_RE.pattern}"
                )
            role_id = role_raw
        else:
            branch = branch_part

        coord = AgentCoord(
            kind=kind,
            source=source,
            agent_name=agent_name,
            branch=branch,
            role=role_id,
        )
        return coord.canonical, role_id, coord

    raise RecipeValidationError(
        f"Invalid agent coordinate {raw!r}: expected '<pkg>', '<pkg>::<role>', "
        "or '<kind>::<source>::<agent_name>::<branch>[@<role>]'"
    )


def parse_agent_ref(ref: str | Path) -> tuple[str, str | None]:
    """Parse '<pkg>', '<pkg>::<role>', or 4-part coord into (pkg_ref, role_id)."""
    pkg_ref, role_id, _ = parse_agent_coord(ref)
    return pkg_ref, role_id


def _iter_recipe_toml_paths(
    root: Path,
    *,
    include_derivatives: bool = True,
) -> list[Path]:
    """Return sorted non-symlinked agpkg.toml paths strictly inside ``root``."""
    if root.is_symlink() or not root.is_dir():
        return []
    resolved_root = root.resolve()
    found: list[Path] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir() or entry.name == "derivatives":
            continue
        toml_path = entry / "agpkg.toml"
        if (
            not toml_path.is_symlink()
            and toml_path.is_file()
            and toml_path.resolve().is_relative_to(resolved_root)
        ):
            found.append(toml_path)
    if include_derivatives:
        derivatives_dir = root / "derivatives"
        if not derivatives_dir.is_symlink() and derivatives_dir.is_dir():
            for entry in sorted(derivatives_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                toml_path = entry / "agpkg.toml"
                if (
                    not toml_path.is_symlink()
                    and toml_path.is_file()
                    and toml_path.resolve().is_relative_to(resolved_root)
                ):
                    found.append(toml_path)
    return found


def _read_recipe_coord_tuple(toml_path: Path) -> tuple[str, str, str, str] | None:
    """Read (kind, source, agent_name, branch) from an agpkg.toml without full validation."""
    try:
        raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    agent_tbl = raw.get("agent")
    if not isinstance(agent_tbl, dict):
        return None
    agent_name = agent_tbl.get("name")
    if not isinstance(agent_name, str) or not agent_name:
        return None
    lineage_tbl = raw.get("lineage")
    if not isinstance(lineage_tbl, dict):
        lineage_tbl = {}
    kind = str(lineage_tbl.get("kind", "general"))
    source = str(lineage_tbl.get("source", "local"))
    branch = str(lineage_tbl.get("branch", "main"))
    return (kind, source, agent_name, branch)


def get_bundled_recipes_dir() -> Path:
    """Return the wheel-bundled recipes directory (agpkg/_bundled_recipes)."""
    return Path(__file__).resolve().parent / "_bundled_recipes"


def get_bundled_tools_dir() -> Path:
    """Return the wheel-bundled env-scoped tool packs directory (agpkg/_bundled_tools)."""
    return Path(__file__).resolve().parent / "_bundled_tools"


def _dedupe_resolved_roots(candidates: list[Path | None]) -> list[Path]:
    """Deduplicate non-None search root directories while preserving priority order."""
    search_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for root in candidates:
        if root is None:
            continue
        resolved_root = root.resolve()
        if resolved_root not in seen_roots:
            seen_roots.add(resolved_root)
            search_roots.append(resolved_root)
    return search_roots


def get_tool_search_roots(*, agpkg_home: Path | None = None) -> list[Path]:
    """Return deduplicated env-scoped tool pack search roots in priority order."""
    parents = Path(__file__).resolve().parents
    repo_tools = (parents[2] / "tools") if len(parents) > 2 else None
    return _dedupe_resolved_roots(
        [
            get_agpkg_home(agpkg_home) / "tools",
            repo_tools,
            Path.cwd() / "tools",
            get_bundled_tools_dir(),
        ]
    )


def get_recipe_search_roots(
    recipes_dir: Path | None = None,
    *,
    agpkg_home: Path | None = None,
) -> list[Path]:
    """Return deduplicated recipe search roots in priority order.

    Search order:
      1. Explicit ``recipes_dir`` if passed
      2. User-writable ``$AGPKG_HOME/recipes``
      3. User-installed third-party recipes ``$AGPKG_HOME/recipes/installed``
      4. Repo-local ``<repo>/recipes``
      5. ``Path.cwd() / "recipes"``
      6. Wheel-bundled ``agpkg/_bundled_recipes``
    """
    parents = Path(__file__).resolve().parents
    repo_recipes = (parents[2] / "recipes") if len(parents) > 2 else None
    return _dedupe_resolved_roots(
        [
            recipes_dir,
            get_agpkg_home(agpkg_home) / "recipes",
            installed_recipes_dir(agpkg_home),
            repo_recipes,
            Path.cwd() / "recipes",
            get_bundled_recipes_dir(),
        ]
    )


def _resolve_direct_candidate_path(name_or_path: str | Path) -> Path | None:
    """Resolve an explicit local file/dir path if it exists and is not symlinked."""
    candidate = Path(name_or_path)
    if candidate.is_symlink():
        raise RecipeValidationError(f"Refusing symlinked recipe path: {candidate}")
    if candidate.is_file():
        return candidate.resolve()
    if candidate.is_dir():
        toml_path = candidate / "agpkg.toml"
        if toml_path.is_symlink():
            raise RecipeValidationError(f"Refusing symlinked agpkg.toml: {toml_path}")
        if toml_path.is_file():
            return toml_path.resolve()
    return None


def _resolve_toml_in_roots(
    raw: str,
    roots: list[Path],
    *,
    coord: AgentCoord | None,
    include_derivatives: bool,
) -> Path | None:
    """Search ``roots`` for a non-symlinked ``agpkg.toml`` matching ``coord`` or short name."""
    if coord is not None:
        target = (coord.kind, coord.source, coord.agent_name, coord.branch)
        for root in roots:
            matches = [
                toml_path.resolve()
                for toml_path in _iter_recipe_toml_paths(
                    root, include_derivatives=include_derivatives
                )
                if _read_recipe_coord_tuple(toml_path) == target
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                joined = ", ".join(str(m) for m in matches)
                raise RecipeValidationError(
                    f"Ambiguous agent coordinate {coord.canonical!r}: matched {joined}"
                )
        return None

    for root in roots:
        entry = root / raw
        toml_path = entry / "agpkg.toml"
        if (
            not entry.is_symlink()
            and not toml_path.is_symlink()
            and toml_path.is_file()
            and toml_path.resolve().is_relative_to(root)
        ):
            return toml_path.resolve()
        if include_derivatives:
            deriv_entry = root / "derivatives" / raw
            deriv_path = deriv_entry / "agpkg.toml"
            if (
                not deriv_entry.is_symlink()
                and not deriv_path.is_symlink()
                and deriv_path.is_file()
                and deriv_path.resolve().is_relative_to(root)
            ):
                return deriv_path.resolve()
    return None


def resolve_recipe_path(
    name_or_path: str | Path,
    recipes_dir: Path | None = None,
    *,
    agpkg_home: Path | None = None,
) -> Path:
    """Resolve a recipe name, 4-part coordinate, derivative slug, or file/dir path to agpkg.toml."""
    direct = _resolve_direct_candidate_path(name_or_path)
    if direct is not None:
        return direct

    raw = str(name_or_path).strip()
    coord: AgentCoord | None = None
    if "::" in raw:
        _, _, coord = parse_agent_coord(raw)

    search_roots = get_recipe_search_roots(recipes_dir=recipes_dir, agpkg_home=agpkg_home)
    matched = _resolve_toml_in_roots(raw, search_roots, coord=coord, include_derivatives=True)
    if matched is not None:
        return matched
    if coord is not None:
        raise RecipeValidationError(f"Recipe not found for coordinate: {coord.canonical!r}")
    raise RecipeValidationError(f"Recipe not found: {name_or_path!r}")


def resolve_package_path(
    name_or_path: str | Path,
    recipes_dir: Path | None = None,
    *,
    agpkg_home: Path | None = None,
) -> Path:
    """Resolve any curated recipe, derivative, env-scoped tool pack, or path to ``agpkg.toml``."""
    direct = _resolve_direct_candidate_path(name_or_path)
    if direct is not None:
        return direct

    raw = str(name_or_path).strip()
    coord: AgentCoord | None = None
    if "::" in raw:
        _, _, coord = parse_agent_coord(raw)

    recipe_roots = get_recipe_search_roots(recipes_dir=recipes_dir, agpkg_home=agpkg_home)
    matched = _resolve_toml_in_roots(raw, recipe_roots, coord=coord, include_derivatives=True)
    if matched is not None:
        return matched

    tool_roots = get_tool_search_roots(agpkg_home=agpkg_home)
    matched_tool = _resolve_toml_in_roots(raw, tool_roots, coord=coord, include_derivatives=False)
    if matched_tool is not None:
        return matched_tool

    if coord is not None:
        raise RecipeValidationError(f"Package not found for coordinate: {coord.canonical!r}")
    raise RecipeValidationError(f"Package not found in recipes/ or tools/: {name_or_path!r}")


def load_recipe(
    name_or_path: str | Path,
    recipes_dir: Path | None = None,
    *,
    agpkg_home: Path | None = None,
) -> tuple[Recipe, Path]:
    """Load and validate an agpkg.toml file against Schema v1 (1.0 / 1.1)."""
    toml_path = resolve_recipe_path(
        name_or_path,
        recipes_dir=recipes_dir,
        agpkg_home=agpkg_home,
    )
    try:
        raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RecipeValidationError(f"Failed to parse TOML {toml_path}: {exc}") from exc

    try:
        recipe = Recipe.model_validate(raw)
    except ValidationError as exc:
        raise RecipeValidationError(f"Schema validation failed for {toml_path}:\n{exc}") from exc

    return recipe, toml_path
