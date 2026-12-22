"""Fixed Flow Registry Workspace (`built-in/` + `custom/{markdown,webui}/`) and bidirectional sync.

Provides a deterministic, project-local (``<target>/.agpkg/``) or user-scoped
(``$AGPKG_HOME/registry/``) workspace layout:

- ``built-in/index.json``: auto-generated catalog of the 6 upstream-maintained
  integrated specialist agents (``NVlabs/nanolize``, ``DAGroup-PKU/ResearchBoost-Agent``,
  ``codelion/openevolve``, ``OpenAutoCoder/Agentless``, ``trailofbits/skills``,
  ``oraios/serena``) with pinned 4-level coordinates and 40-char upstream Git SHAs.
- ``custom/markdown/*.flow.md``: user- or agent-authored declarative FLOW.md files.
- ``custom/webui/*.html``: corresponding interactive Flow Studio HTML canvases.
- ``.sync-state.json``: SHA-256 content-hash tracking for both sides so ``auto``
  sync detects which side actually changed, skips unchanged pairs (``noop``), and
  fails closed on two-sided conflicts unless ``--direction`` is explicitly chosen.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Literal

from agpkg.adapters.base import guard_not_home_target
from agpkg.errors import FlowSyncConflictError, RecipeValidationError
from agpkg.flow.html_compiler import compile_flow_html, decompile_flow_html
from agpkg.flow.parser import format_flow_md, load_flow_md
from agpkg.lineage import RegistryEntry, list_registry
from agpkg.paths import (
    atomic_write_text,
    has_symlink_ancestor,
    sanitize_json_value,
    sha256_bytes,
    write_redacted_text,
)
from agpkg.schema import load_recipe

SyncDirection = Literal["auto", "md-to-html", "html-to-md"]
VALID_SYNC_DIRECTIONS: tuple[SyncDirection, ...] = ("auto", "md-to-html", "html-to-md")

BUILTIN_INDEX_SCHEMA_VERSION = "1.0"
SYNC_STATE_SCHEMA_VERSION = "1.0"
SYNC_STATE_FILENAME = ".sync-state.json"

_FLOW_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MTIME_TIEBREAK_NS = 1_000_000  # 1 ms margin when no prior .sync-state.json baseline exists

# Canonical 6 upstream-maintained integrated specialist agents (ordered for built-in/index.json).
BUILTIN_UPSTREAM_AGENTS: tuple[dict[str, Any], ...] = (
    {
        "name": "nanolize",
        "coord": "optimize::nvlabs::nanolize::main",
        "kind": "optimize",
        "source": "nvlabs",
        "branch": "main",
        "tier": "verified_live",
        "version": "1.0.0",
        "integration_mode": "mcp_orchestrated",
        "upstream_repo": "https://github.com/NVlabs/nanolize",
        "upstream_slug": "NVlabs/nanolize",
        "upstream_ref": "7924214e0b423096f5aa33aa61e98450fb0cdc4a",
        "platforms": ["linux"],
        "roles": ["discover", "run", "verify"],
        "description": (
            "High-fidelity NVlabs/nanolize codebase simplification and "
            "capability-scoped rewrite engine."
        ),
    },
    {
        "name": "researchboost",
        "coord": "optimize::dagroup-pku::researchboost::main",
        "kind": "optimize",
        "source": "dagroup-pku",
        "branch": "main",
        "tier": "verified_live",
        "version": "0.1.0",
        "integration_mode": "multi_phase_subagent",
        "upstream_repo": "https://github.com/DAGroup-PKU/ResearchBoost-Agent",
        "upstream_slug": "DAGroup-PKU/ResearchBoost-Agent",
        "upstream_ref": "f55512babed53dbe80f81c76eebcbf94b439b44a",
        "platforms": ["linux", "darwin"],
        "roles": ["formulator", "optimizer"],
        "description": (
            "High-fidelity multi-phase AI training optimization agent "
            "(Formulator -> Frozen Judge -> Optimizer -> Accept Gate)."
        ),
    },
    {
        "name": "openevolve",
        "coord": "optimize::codelion::openevolve::main",
        "kind": "optimize",
        "source": "codelion",
        "branch": "main",
        "tier": "verified_live",
        "version": "0.4.1",
        "integration_mode": "hybrid",
        "upstream_repo": "https://github.com/codelion/openevolve",
        "upstream_slug": "codelion/openevolve",
        "upstream_ref": "a183518d99c37c27024f459e644eafda492645f8",
        "platforms": ["linux", "darwin"],
        "roles": ["evolver", "evaluator_auditor"],
        "description": (
            "AlphaEvolve-style evolutionary coding agent combining MAP-Elites "
            "island populations, LLM diff mutations, and frozen evaluator verification."
        ),
    },
    {
        "name": "agentless",
        "coord": "build::openautocoder::agentless::main",
        "kind": "build",
        "source": "openautocoder",
        "branch": "main",
        "tier": "verified_live",
        "version": "1.5.0",
        "integration_mode": "multi_phase_subagent",
        "upstream_repo": "https://github.com/OpenAutoCoder/Agentless",
        "upstream_slug": "OpenAutoCoder/Agentless",
        "upstream_ref": "5ce5888b9f149beaace393957a55ea8ee46c9f71",
        "platforms": ["linux", "darwin"],
        "roles": ["localizer", "repairer", "validator"],
        "description": (
            "Structured 3-phase SWE fault-repair pipeline: hierarchical Localization -> "
            "Patch Generation -> Reproduction/Regression Validation."
        ),
    },
    {
        "name": "trailofbits-skills",
        "coord": "verify::trailofbits::trailofbits-skills::main",
        "kind": "verify",
        "source": "trailofbits",
        "branch": "main",
        "tier": "verified_live",
        "version": "0.1.0",
        "integration_mode": "native_subagent",
        "upstream_repo": "https://github.com/trailofbits/skills",
        "upstream_slug": "trailofbits/skills",
        "upstream_ref": "c8b882174a4a67ef0ff56ea9eb1f02fd62e764e5",
        "platforms": ["linux", "darwin"],
        "roles": ["auditor", "triage"],
        "description": (
            "Trail of Bits read-only security auditing and vulnerability triage "
            "subagent suite powered by verified upstream SKILL.md security analysis cards."
        ),
    },
    {
        "name": "serena",
        "coord": "code-nav::oraios::serena::main",
        "kind": "code-nav",
        "source": "oraios",
        "branch": "main",
        "tier": "install_tested",
        "version": "2.1.1",
        "integration_mode": "mcp_orchestrated",
        "upstream_repo": "https://github.com/oraios/serena",
        "upstream_slug": "oraios/serena",
        "upstream_ref": "09b14b9bdb688bb911d7084b729283fe38de913c",
        "platforms": ["linux", "darwin"],
        "roles": [],
        "description": (
            "Semantic LSP-backed code navigation, symbol search, reference analysis, "
            "and surgical symbol-level editing MCP agent (oraios/serena)."
        ),
    },
)

STARTER_EXAMPLE_NAME = "starter"
STARTER_EXAMPLE_FLOW_MD = """---
agpkg_flow: 1
name: starter
description: Starter custom flow combining planning, frozen test gates, coding, and verification.
provenance: flow::local::starter::main
harnesses: [claude, agy, codex, dsh]
---

## Flow

1. `[agent] plan::local::brainstorm::main`
2. `[tool] gate::freeze(tests/**)`
3. `[agent] build::local::coder::main` -> `[agent] verify::local::verifier::main`
4. `[tool] gate::verify`
"""


def _bundled_tools_roots() -> list[Path]:
    """Return candidate bundled `tools/` directories (repo checkout and wheel package)."""
    pkg_dir = Path(__file__).resolve().parents[1]
    roots: list[Path] = []
    for cand in (pkg_dir.parents[1] / "tools", pkg_dir / "_bundled_tools"):
        if cand.is_dir():
            resolved = cand.resolve()
            if resolved not in roots:
                roots.append(resolved)
    return roots


def _upstream_slug_from_repo(repo_url: str, fallback: str) -> str:
    cleaned = repo_url.strip().rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    prefix = "https://github.com/"
    if cleaned.startswith(prefix):
        slug = cleaned[len(prefix) :]
        if slug.count("/") == 1:
            return slug
    return fallback


def _load_tool_entries_by_coord() -> dict[str, dict[str, Any]]:
    """Load bundled MCP tool recipes (such as `tools/serena/agpkg.toml`) keyed by coord."""
    found: dict[str, dict[str, Any]] = {}
    for tools_root in _bundled_tools_roots():
        for toml_path in sorted(tools_root.glob("*/agpkg.toml")):
            if toml_path.is_symlink():
                continue
            try:
                recipe, _ = load_recipe(toml_path)
            except Exception:
                continue
            coord = recipe.canonical_coord()
            if coord in found:
                continue
            found[coord] = {
                "name": recipe.agent.name,
                "coord": coord,
                "kind": recipe.lineage.kind,
                "source": recipe.lineage.source,
                "branch": recipe.lineage.branch,
                "tier": recipe.lineage.tier,
                "version": recipe.agent.version,
                "integration_mode": recipe.agent.integration_mode,
                "upstream_repo": recipe.agent.upstream_repo,
                "upstream_ref": recipe.agent.upstream_ref,
                "platforms": list(recipe.runtime.platforms),
                "roles": recipe.role_ids(),
                "description": recipe.agent.description,
            }
    return found


def build_builtin_catalog(
    *,
    recipes_dir: Path | None = None,
    agpkg_home: Path | None = None,
    registry: list[RegistryEntry] | None = None,
    lang: str = "zh",
    runtime_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build deterministic `built-in/index.json` metadata for the 6 upstream specialist agents."""
    entries = (
        list(registry)
        if registry is not None
        else list_registry(recipes_dir=recipes_dir, agpkg_home=agpkg_home)
    )
    by_coord: dict[str, RegistryEntry] = {
        e.coord: e for e in entries if not e.is_derivative and e.upstream_repo
    }

    # If a custom recipes_dir omitted bundled upstream recipes, backfill from default roots.
    if recipes_dir is not None and len(by_coord) < 5:
        for e in list_registry(recipes_dir=None, agpkg_home=agpkg_home):
            if not e.is_derivative and e.upstream_repo and e.coord not in by_coord:
                by_coord[e.coord] = e

    tools_by_coord = _load_tool_entries_by_coord()

    agents: list[dict[str, Any]] = []
    for default_spec in BUILTIN_UPSTREAM_AGENTS:
        coord = default_spec["coord"]
        if coord in by_coord:
            entry = by_coord[coord]
            agents.append(
                {
                    "name": entry.agent_name,
                    "coord": entry.coord,
                    "kind": entry.kind,
                    "source": entry.source,
                    "branch": entry.branch,
                    "tier": entry.tier,
                    "version": entry.version,
                    "integration_mode": entry.integration_mode,
                    "upstream_repo": entry.upstream_repo,
                    "upstream_slug": _upstream_slug_from_repo(
                        entry.upstream_repo, default_spec["upstream_slug"]
                    ),
                    "upstream_ref": entry.upstream_ref,
                    "platforms": list(entry.platforms),
                    "roles": list(entry.roles),
                    "description": entry.description,
                }
            )
        elif coord in tools_by_coord:
            tool_row = tools_by_coord[coord]
            agents.append(
                {
                    **tool_row,
                    "upstream_slug": _upstream_slug_from_repo(
                        tool_row["upstream_repo"], default_spec["upstream_slug"]
                    ),
                }
            )
        else:
            agents.append(dict(default_spec))

    return {
        "schema_version": BUILTIN_INDEX_SCHEMA_VERSION,
        "layout": "fixed-registry-workspace",
        "count": len(agents),
        "agents": agents,
    }


def _guard_workspace_path(root: Path, path: Path, *, label: str) -> None:
    if path.is_symlink() or has_symlink_ancestor(root, path):
        raise RecipeValidationError(f"Refusing symlinked {label} in flow workspace: {path}")


def _validate_workspace_root(root: Path) -> Path:
    raw = Path(root).expanduser()
    if raw.is_symlink():
        raise RecipeValidationError(f"Refusing symlinked flow workspace root: {raw}")
    return guard_not_home_target(raw)


def _stem_from_md(path: Path) -> str | None:
    name = path.name
    if name.startswith(".") or not name.endswith(".flow.md"):
        return None
    stem = name[: -len(".flow.md")]
    return stem if _FLOW_STEM_RE.match(stem) else None


def _stem_from_html(path: Path) -> str | None:
    name = path.name
    if name.startswith(".") or not name.endswith(".html"):
        return None
    stem = name[: -len(".html")]
    return stem if _FLOW_STEM_RE.match(stem) else None


def _write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and not path.is_file():
        raise RecipeValidationError(f"Expected regular file in flow workspace: {path}")
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
    atomic_write_text(path, text)
    return True


def init_flow_workspace(
    root: Path,
    *,
    with_example: bool = False,
    recipes_dir: Path | None = None,
    agpkg_home: Path | None = None,
    registry: list[RegistryEntry] | None = None,
    lang: str = "zh",
    runtime_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Initialize fixed flow registry workspace (`built-in/` + `custom/{markdown,webui}/`)."""
    ws_root = _validate_workspace_root(root)
    if ws_root.exists() and not ws_root.is_dir():
        raise RecipeValidationError(f"Expected directory for flow workspace root: {ws_root}")
    built_in_dir = ws_root / "built-in"
    custom_dir = ws_root / "custom"
    markdown_dir = custom_dir / "markdown"
    webui_dir = custom_dir / "webui"
    index_path = built_in_dir / "index.json"

    for sub, label in (
        (built_in_dir, "built-in directory"),
        (custom_dir, "custom directory"),
        (markdown_dir, "custom/markdown directory"),
        (webui_dir, "custom/webui directory"),
    ):
        _guard_workspace_path(ws_root, sub, label=label)
        if sub.exists() and not sub.is_dir():
            raise RecipeValidationError(f"Expected directory for {label}: {sub}")
        sub.mkdir(parents=True, exist_ok=True)
        if not sub.is_dir():
            raise RecipeValidationError(f"Expected directory for {label}: {sub}")

    _guard_workspace_path(ws_root, index_path, label="built-in/index.json")
    if index_path.exists() and not index_path.is_file():
        raise RecipeValidationError(f"Expected regular file for built-in/index.json: {index_path}")
    catalog = build_builtin_catalog(
        recipes_dir=recipes_dir,
        agpkg_home=agpkg_home,
        registry=registry,
    )
    index_payload = json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"
    _write_if_changed(index_path, index_payload)

    example_path: Path | None = None
    if with_example:
        cand = markdown_dir / f"{STARTER_EXAMPLE_NAME}.flow.md"
        _guard_workspace_path(ws_root, cand, label="starter example flow")
        if cand.exists() and not cand.is_file():
            raise RecipeValidationError(f"Expected regular file for starter example flow: {cand}")
        if not cand.exists():
            atomic_write_text(cand, STARTER_EXAMPLE_FLOW_MD)
        example_path = cand

    return {
        "ok": True,
        "workspace_root": str(ws_root),
        "built_in_dir": str(built_in_dir),
        "built_in_index": str(index_path),
        "built_in_agents_count": catalog["count"],
        "custom_dir": str(custom_dir),
        "markdown_dir": str(markdown_dir),
        "webui_dir": str(webui_dir),
        "example_flow": str(example_path) if example_path is not None else None,
    }


def _load_sync_state(ws_root: Path, state_path: Path) -> dict[str, dict[str, str]]:
    _guard_workspace_path(ws_root, state_path, label=SYNC_STATE_FILENAME)
    if not state_path.exists():
        return {}
    if not state_path.is_file():
        raise RecipeValidationError(
            f"Expected regular file for {SYNC_STATE_FILENAME}: {state_path}"
        )
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecipeValidationError(
            f"Invalid {SYNC_STATE_FILENAME} at {state_path}: {exc}"
        ) from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("flows"), dict):
        raise RecipeValidationError(
            f"Invalid {SYNC_STATE_FILENAME} at {state_path}: expected object with 'flows' map"
        )
    flows: dict[str, dict[str, str]] = {}
    for name, entry in raw["flows"].items():
        if (
            isinstance(name, str)
            and isinstance(entry, dict)
            and isinstance(entry.get("md_sha256"), str)
            and isinstance(entry.get("html_sha256"), str)
        ):
            flows[name] = {
                "md_sha256": entry["md_sha256"],
                "html_sha256": entry["html_sha256"],
            }
    return flows


def _save_sync_state(ws_root: Path, state_path: Path, flows: dict[str, dict[str, str]]) -> None:
    _guard_workspace_path(ws_root, state_path, label=SYNC_STATE_FILENAME)
    if state_path.exists() and not state_path.is_file():
        raise RecipeValidationError(
            f"Expected regular file for {SYNC_STATE_FILENAME}: {state_path}"
        )
    payload = sanitize_json_value(
        {
            "schema_version": SYNC_STATE_SCHEMA_VERSION,
            "flows": {k: flows[k] for k in sorted(flows)},
        }
    )
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    _write_if_changed(state_path, serialized)


def _pair_ir_equal(
    md_path: Path,
    html_text: str,
    *,
    resolve_recipes: bool,
    recipes_dir: Path | None,
    agpkg_home: Path | None,
    registry: list[RegistryEntry] | None,
) -> bool:
    """Return True if a `.flow.md` file and `.html` file encode the exact same FlowDocument IR."""
    try:
        md_doc = load_flow_md(
            md_path,
            resolve_recipes=resolve_recipes,
            recipes_dir=recipes_dir,
            agpkg_home=agpkg_home,
            registry=registry,
        )
        html_doc = decompile_flow_html(html_text)
        return md_doc.to_ir_dict() == html_doc.to_ir_dict()
    except Exception:
        return False


def _compile_md_to_html(
    md_path: Path,
    html_path: Path,
    *,
    resolve_recipes: bool,
    recipes_dir: Path | None,
    agpkg_home: Path | None,
    registry: list[RegistryEntry] | None,
    lang: str = "zh",
    runtime_catalog: dict[str, Any] | None = None,
) -> str:
    doc = load_flow_md(
        md_path,
        resolve_recipes=resolve_recipes,
        recipes_dir=recipes_dir,
        agpkg_home=agpkg_home,
        registry=registry,
    )
    html_text = compile_flow_html(
        doc,
        lang=lang,
        runtime_catalog=runtime_catalog,
        recipes_dir=recipes_dir,
        agpkg_home=agpkg_home,
        registry=registry,
    )
    write_redacted_text(html_path, html_text)
    return sha256_bytes(html_path.read_bytes())


def _decompile_html_to_md(html_path: Path, md_path: Path) -> str:
    try:
        html_text = html_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RecipeValidationError(f"Failed to read HTML file {html_path}: {exc}") from exc
    doc = decompile_flow_html(html_text)
    md_text = format_flow_md(doc, canonical_refs=False)
    write_redacted_text(md_path, md_text)
    return sha256_bytes(md_path.read_bytes())


def sync_flow_workspace(
    root: Path,
    *,
    direction: SyncDirection = "auto",
    with_example: bool = False,
    only_names: set[str] | None = None,
    resolve_recipes: bool = True,
    recipes_dir: Path | None = None,
    agpkg_home: Path | None = None,
    registry: list[RegistryEntry] | None = None,
    lang: str = "zh",
    runtime_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synchronize `custom/markdown/*.flow.md` <-> `custom/webui/*.html` deterministically.

    Initializes `built-in/` + `custom/{markdown,webui}/` if missing. Uses SHA-256
    digests stored in `.sync-state.json` so `direction="auto"` reliably detects
    which side changed, skips unchanged pairs (`noop`), and raises
    `FlowSyncConflictError` on two-sided edits unless `--direction` is specified.
    """
    if direction not in VALID_SYNC_DIRECTIONS:
        valid = ", ".join(VALID_SYNC_DIRECTIONS)
        raise RecipeValidationError(
            f"Invalid sync direction {direction!r}: expected one of {valid}"
        )

    resolved_registry = (
        list(registry)
        if registry is not None
        else list_registry(recipes_dir=recipes_dir, agpkg_home=agpkg_home)
    )
    init_info = init_flow_workspace(
        root,
        with_example=with_example,
        recipes_dir=recipes_dir,
        agpkg_home=agpkg_home,
        registry=resolved_registry,
    )
    ws_root = Path(init_info["workspace_root"])
    markdown_dir = Path(init_info["markdown_dir"])
    webui_dir = Path(init_info["webui_dir"])
    state_path = ws_root / SYNC_STATE_FILENAME

    state_flows = _load_sync_state(ws_root, state_path)

    discovered: set[str] = set()
    for p in sorted(markdown_dir.iterdir()):
        if p.name.startswith("."):
            continue
        if p.is_symlink():
            raise RecipeValidationError(f"Refusing symlinked flow markdown file: {p}")
        stem = _stem_from_md(p)
        if stem is not None:
            if not p.is_file():
                raise RecipeValidationError(f"Expected regular file for markdown flow {stem}: {p}")
            discovered.add(stem)
    for p in sorted(webui_dir.iterdir()):
        if p.name.startswith("."):
            continue
        if p.is_symlink():
            raise RecipeValidationError(f"Refusing symlinked flow webui HTML file: {p}")
        stem = _stem_from_html(p)
        if stem is not None:
            if not p.is_file():
                raise RecipeValidationError(f"Expected regular file for webui html {stem}: {p}")
            discovered.add(stem)

    if only_names is not None:
        target_stems = sorted(name for name in only_names if _FLOW_STEM_RE.match(name))
    else:
        target_stems = sorted(discovered)

    synced: list[dict[str, Any]] = []
    conflicts: list[str] = []
    counts = {
        "md_to_html": 0,
        "html_to_md": 0,
        "noop": 0,
        "skipped": 0,
        "conflicts": 0,
    }

    for stem in target_stems:
        md_path = markdown_dir / f"{stem}.flow.md"
        html_path = webui_dir / f"{stem}.html"
        _guard_workspace_path(ws_root, md_path, label=f"markdown flow {stem}")
        _guard_workspace_path(ws_root, html_path, label=f"webui html {stem}")
        if md_path.exists() and not md_path.is_file():
            raise RecipeValidationError(
                f"Expected regular file for markdown flow {stem}: {md_path}"
            )
        if html_path.exists() and not html_path.is_file():
            raise RecipeValidationError(f"Expected regular file for webui html {stem}: {html_path}")

        md_exists = md_path.is_file()
        html_exists = html_path.is_file()
        if not md_exists and not html_exists:
            state_flows.pop(stem, None)
            continue

        md_sha = sha256_bytes(md_path.read_bytes()) if md_exists else None
        html_sha = sha256_bytes(html_path.read_bytes()) if html_exists else None
        prev = state_flows.get(stem)

        action: str
        reason = ""

        if direction == "md-to-html":
            if md_sha is None:
                action = "skipped"
                reason = "missing markdown source"
            elif (
                html_sha is not None
                and prev is not None
                and prev["md_sha256"] == md_sha
                and prev["html_sha256"] == html_sha
            ):
                action = "noop"
            else:
                new_html_sha = _compile_md_to_html(
                    md_path,
                    html_path,
                    resolve_recipes=resolve_recipes,
                    recipes_dir=recipes_dir,
                    agpkg_home=agpkg_home,
                    registry=resolved_registry,
                    lang=lang,
                    runtime_catalog=runtime_catalog,
                )
                state_flows[stem] = {"md_sha256": md_sha, "html_sha256": new_html_sha}
                action = "md-to-html"

        elif direction == "html-to-md":
            if html_sha is None:
                action = "skipped"
                reason = "missing webui html"
            elif (
                md_sha is not None
                and prev is not None
                and prev["md_sha256"] == md_sha
                and prev["html_sha256"] == html_sha
            ):
                action = "noop"
            else:
                new_md_sha = _decompile_html_to_md(html_path, md_path)
                state_flows[stem] = {"md_sha256": new_md_sha, "html_sha256": html_sha}
                action = "html-to-md"

        else:  # direction == "auto"
            if md_sha is not None and html_sha is None:
                new_html_sha = _compile_md_to_html(
                    md_path,
                    html_path,
                    resolve_recipes=resolve_recipes,
                    recipes_dir=recipes_dir,
                    agpkg_home=agpkg_home,
                    registry=resolved_registry,
                    lang=lang,
                    runtime_catalog=runtime_catalog,
                )
                state_flows[stem] = {"md_sha256": md_sha, "html_sha256": new_html_sha}
                action = "md-to-html"
            elif html_sha is not None and md_sha is None:
                new_md_sha = _decompile_html_to_md(html_path, md_path)
                state_flows[stem] = {"md_sha256": new_md_sha, "html_sha256": html_sha}
                action = "html-to-md"
            else:
                assert md_sha is not None and html_sha is not None
                if prev is not None:
                    md_changed = md_sha != prev["md_sha256"]
                    html_changed = html_sha != prev["html_sha256"]
                    if not md_changed and not html_changed:
                        action = "noop"
                    elif md_changed and not html_changed:
                        new_html_sha = _compile_md_to_html(
                            md_path,
                            html_path,
                            resolve_recipes=resolve_recipes,
                            recipes_dir=recipes_dir,
                            agpkg_home=agpkg_home,
                            registry=resolved_registry,
                            lang=lang,
                            runtime_catalog=runtime_catalog,
                        )
                        state_flows[stem] = {"md_sha256": md_sha, "html_sha256": new_html_sha}
                        action = "md-to-html"
                    elif html_changed and not md_changed:
                        new_md_sha = _decompile_html_to_md(html_path, md_path)
                        state_flows[stem] = {"md_sha256": new_md_sha, "html_sha256": html_sha}
                        action = "html-to-md"
                    else:
                        html_text = html_path.read_text(encoding="utf-8", errors="replace")
                        if _pair_ir_equal(
                            md_path,
                            html_text,
                            resolve_recipes=resolve_recipes,
                            recipes_dir=recipes_dir,
                            agpkg_home=agpkg_home,
                            registry=resolved_registry,
                        ):
                            state_flows[stem] = {"md_sha256": md_sha, "html_sha256": html_sha}
                            action = "noop"
                        else:
                            action = "conflict"
                            reason = "both markdown and webui html changed since last sync"
                            conflicts.append(stem)
                else:
                    html_text = html_path.read_text(encoding="utf-8", errors="replace")
                    if _pair_ir_equal(
                        md_path,
                        html_text,
                        resolve_recipes=resolve_recipes,
                        recipes_dir=recipes_dir,
                        agpkg_home=agpkg_home,
                        registry=resolved_registry,
                    ):
                        state_flows[stem] = {"md_sha256": md_sha, "html_sha256": html_sha}
                        action = "noop"
                    else:
                        md_mtime_ns = md_path.stat().st_mtime_ns
                        html_mtime_ns = html_path.stat().st_mtime_ns
                        if md_mtime_ns > html_mtime_ns + _MTIME_TIEBREAK_NS:
                            new_html_sha = _compile_md_to_html(
                                md_path,
                                html_path,
                                resolve_recipes=resolve_recipes,
                                recipes_dir=recipes_dir,
                                agpkg_home=agpkg_home,
                                registry=resolved_registry,
                                lang=lang,
                                runtime_catalog=runtime_catalog,
                            )
                            state_flows[stem] = {"md_sha256": md_sha, "html_sha256": new_html_sha}
                            action = "md-to-html"
                        elif html_mtime_ns > md_mtime_ns + _MTIME_TIEBREAK_NS:
                            new_md_sha = _decompile_html_to_md(html_path, md_path)
                            state_flows[stem] = {"md_sha256": new_md_sha, "html_sha256": html_sha}
                            action = "html-to-md"
                        else:
                            action = "conflict"
                            reason = (
                                "both markdown and webui html exist with differing content "
                                "and no prior sync baseline"
                            )
                            conflicts.append(stem)

        count_key = action.replace("-", "_") if action != "conflict" else "conflicts"
        counts[count_key] += 1
        row: dict[str, Any] = {
            "name": stem,
            "action": action,
            "markdown_path": str(md_path),
            "webui_path": str(html_path),
        }
        if reason:
            row["reason"] = reason
        synced.append(row)

    if only_names is None:
        for stale in list(state_flows.keys()):
            if stale not in discovered:
                state_flows.pop(stale, None)

    _save_sync_state(ws_root, state_path, state_flows)

    if conflicts:
        joined = ", ".join(conflicts)
        raise FlowSyncConflictError(
            f"Two-sided flow sync conflict for {joined}: both custom/markdown/*.flow.md "
            "and custom/webui/*.html changed since the last sync. Re-run with "
            "`--direction md-to-html` or `--direction html-to-md` to resolve.",
            conflicts=conflicts,
        )

    return {
        "ok": True,
        "workspace_root": str(ws_root),
        "built_in_index": init_info["built_in_index"],
        "built_in_agents_count": init_info["built_in_agents_count"],
        "markdown_dir": str(markdown_dir),
        "webui_dir": str(webui_dir),
        "sync_state_path": str(state_path),
        "direction": direction,
        "synced": synced,
        "counts": counts,
        "conflicts": [],
    }


def auto_sync_flow_file_if_workspace(
    flow_file: Path,
    *,
    recipes_dir: Path | None = None,
    agpkg_home: Path | None = None,
    registry: list[RegistryEntry] | None = None,
    lang: str = "zh",
    runtime_catalog: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Auto-sync a single flow if `flow_file` lives inside `<ws>/custom/markdown/*.flow.md`."""
    raw = Path(flow_file).expanduser()
    abs_raw = raw if raw.is_absolute() else Path(os.path.abspath(raw))
    for cand in (
        raw,
        raw.parent,
        raw.parent.parent,
        raw.parent.parent.parent,
        abs_raw,
        abs_raw.parent,
        abs_raw.parent.parent,
        abs_raw.parent.parent.parent,
    ):
        if cand.is_symlink():
            return None
    if not raw.is_file():
        return None
    if abs_raw.parent.name != "markdown" or abs_raw.parent.parent.name != "custom":
        return None
    resolved = raw.resolve()
    stem = _stem_from_md(resolved)
    if stem is None:
        return None
    if resolved.parent.name != "markdown" or resolved.parent.parent.name != "custom":
        return None
    ws_root = resolved.parent.parent.parent
    if ws_root == Path.home().resolve():
        return None
    is_agpkg_workspace = ws_root.name in (".agpkg", "registry") and (
        (ws_root / "built-in").is_dir()
        or (ws_root / SYNC_STATE_FILENAME).is_file()
        or ws_root.name == ".agpkg"
    )
    if not is_agpkg_workspace:
        return None
    return sync_flow_workspace(
        ws_root,
        direction="auto",
        only_names={stem},
        recipes_dir=recipes_dir,
        agpkg_home=agpkg_home,
        registry=registry,
        lang=lang,
        runtime_catalog=runtime_catalog,
    )
