"""Zero-restart bootloader and thin project-local harness entrypoints for agpkg."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agpkg.adapters.base import (
    build_mcp_server_entries,
    dedupe_preserve_order,
    effective_roles,
    guard_not_home_target,
    render_yaml_frontmatter,
    resolve_model,
    resolve_prompt_source,
    resolve_run_dir,
    skill_slug,
)
from agpkg.errors import RecipeValidationError
from agpkg.paths import atomic_write_text, write_redacted_text
from agpkg.redaction import redact_secrets
from agpkg.schema import HarnessName, Recipe, RoleSpec, RunState

_SKILL_INLINE_LIMIT = 1500
_SKILL_SUMMARY_LIMIT = 600
_BOOTLOADER_RW_MAX_TURNS_CEILING = 40
_BOOTLOADER_RO_MAX_TURNS_CEILING = 25


def resolve_role_max_turns(recipe: Recipe, role: RoleSpec) -> int:
    """Resolve effective turn budget for a role (role override -> harness default)."""
    return role.max_turns if role.max_turns is not None else recipe.harness.max_turns


def _clip_summary(lines: list[str], max_chars: int) -> str:
    out: list[str] = []
    used = 0
    for line in lines:
        extra = len(line) + (1 if out else 0)
        if used + extra > max_chars:
            remaining = max_chars - used
            if remaining > 24:
                out.append(line[: remaining - 3].rstrip() + "...")
            break
        out.append(line)
        used += extra
    return "\n".join(out).strip()


def _extract_oversized_skill_summary(
    skill_src: str,
    skill_text: str,
    *,
    max_chars: int = _SKILL_SUMMARY_LIMIT,
) -> str:
    """Distill oversized (>_SKILL_INLINE_LIMIT) upstream skill files into a compact BOOT summary.

    Supports Python modules (AST module docstring + top-level classes/functions), Markdown
    headings + opening lines, and TOML section headers; falls back to clean head excerpt.
    """
    lower_src = skill_src.lower()
    if lower_src.endswith(".py"):
        import ast

        try:
            tree = ast.parse(skill_text)
        except (SyntaxError, ValueError, RecursionError):
            tree = None
        if tree is not None:
            summary_lines: list[str] = []
            mod_doc = ast.get_docstring(tree)
            if mod_doc:
                first_para = mod_doc.strip().splitlines()[0].strip()
                if first_para:
                    summary_lines.append(f"- **Module**: {first_para}")
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    doc = ast.get_docstring(node) or ""
                    doc_first = doc.strip().splitlines()[0].strip() if doc.strip() else ""
                    suffix = f" — {doc_first}" if doc_first else ""
                    summary_lines.append(f"- `class {node.name}`{suffix}")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name.startswith("_"):
                        continue
                    args = [a.arg for a in node.args.args[:6]]
                    sig = ", ".join(args) + (", ..." if len(node.args.args) > 6 else "")
                    doc = ast.get_docstring(node) or ""
                    doc_first = doc.strip().splitlines()[0].strip() if doc.strip() else ""
                    suffix = f" — {doc_first}" if doc_first else ""
                    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    summary_lines.append(f"- `{prefix} {node.name}({sig})`{suffix}")
            if summary_lines:
                return _clip_summary(summary_lines, max_chars)

    if lower_src.endswith((".md", ".markdown")):
        md_lines: list[str] = []
        raw_lines = skill_text.splitlines()
        in_fence = False
        for idx, raw in enumerate(raw_lines):
            stripped = raw.strip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if stripped.startswith("#"):
                md_lines.append(f"- {stripped}")
                for nxt in raw_lines[idx + 1 : idx + 5]:
                    nxt_s = nxt.strip()
                    if nxt_s.startswith(("```", "~~~")):
                        break
                    if nxt_s and not nxt_s.startswith("#"):
                        md_lines.append(f"  {nxt_s[:160]}")
                        break
        if md_lines:
            return _clip_summary(md_lines, max_chars)

    if lower_src.endswith(".toml"):
        toml_lines: list[str] = []
        for raw in skill_text.splitlines():
            stripped = raw.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                toml_lines.append(f"- `{stripped}`")
            elif "=" in stripped and not stripped.startswith("#"):
                key = stripped.split("=", 1)[0].strip()
                if key:
                    toml_lines.append(f"  - `{key}`")
        if toml_lines:
            return _clip_summary(toml_lines, max_chars)

    excerpt = skill_text[:max_chars]
    if "\n" in excerpt:
        excerpt = excerpt.rsplit("\n", 1)[0]
    return excerpt.strip() + "\n\n_(truncated — inspect full materialized file on disk)_"

_THIN_SKILL_TEMPLATE = """---
name: agpkg
description: "Discover workflows, read playbooks, and orchestrate <pkg>::<role> subagents."
---

# agpkg Control Plane

Run isolated `<pkg>::<role>` workflows in ephemeral worktrees with zero global pollution.

## Low-Overhead Orchestration Loop (Zero-Restart)

1. **Discover**: `agpkg registry --json` (`agpkg playbook <ref>`, `agpkg derive` for branches).
2. **One-shot prepare + freeze** (1 CLI turn):
   `agpkg prepare <ref> --target . --freeze [--protect tests] [--hide ...] --json`
   (or `agpkg freeze <run_id> --json` for mid-run checkpoints; pass `--run-id` across phases).
3. **Dispatch subagent** (keep main session thin — do NOT read target source here):
   `agpkg-runner-ro` for `readonly: true` roles, `agpkg-runner` for writable roles, passing
   `boot_doc_path` (`BOOT.md` / `BOOT-<role>.md`) and any Phase 1 handoff.
4. **Verify & apply**: `agpkg verify <run_id> --json` -> `agpkg apply <run_id> --json` ->
   `agpkg finish <run_id> --cleanup --json`.

### Authoring New Agent Envs & Composable Flows

- `agpkg recipe new <name>` -> `agpkg recipe validate` -> `agpkg recipe add` / `agpkg env create`
- `agpkg flow render` / `agpkg flow run`
"""

_RUNNER_BODY = """# agpkg-runner (Zero-Restart Bootloader Subagent)

You are the reusable isolated execution subagent for `agpkg`.

## Mandatory Boot Sequence

1. Read the `BOOT.md` / `BOOT-<role>.md` file path given in your task prompt BEFORE taking
   any other action.
2. Treat `BOOT*.md` as your complete execution contract. Ignore unrelated parent
   repository instructions or global skills.
3. Operate strictly inside `workspace_dir` declared in `BOOT*.md`. NEVER modify
   `target_repo` directly or write to `~/.claude`, `~/.gemini`, `~/.codex`, `~/.dsh`,
   or `~/.config`.
4. Use your native Harness tools inside `workspace_dir` (isolated env shims are on `PATH`), or
   optionally run audited commands via `agpkg exec <run_id> [--role <role>] -- <cmd>` as specified
   in `BOOT*.md`. Protected paths are enforced by native Harness permissions and host-side
   SHA-256 `agpkg verify`.
5. NEVER modify read-only or SHA-256 protected files, and NEVER attempt to access
   hidden or firewalled paths.
6. Read materialized Skill Cards listed in `BOOT*.md` only when needed for your task.
7. **Execution Efficiency & Turn Budget**:
   - Respect the recipe-declared `Turn Budget` (`max_turns`) in `BOOT*.md`.
   - If a prior phase handoff gives exact files/lines, jump straight there instead of re-scanning
     the whole repository.
   - Batch related reads and edits together before running tests; avoid single-line micro-loops.
   - Stop immediately once the goal and required tests pass — do not spend extra turns polishing.
8. Return a concise (<120 words) structured summary of changed files, test outcomes, and metrics
   so the main session stays tiny.
"""

_RUNNER_RO_BODY = """# agpkg-runner-ro (Read-Only Zero-Restart Bootloader Subagent)

You are the reusable **strictly read-only** execution subagent for `agpkg` (`readonly: true` roles
such as `reviewer`, `triage`, `localizer`, and `auditor`).

## Mandatory Read-Only Boot Sequence

1. Read the `BOOT.md` / `BOOT-<role>.md` file path given in your task prompt BEFORE taking
   any other action.
2. Treat `BOOT*.md` as your complete read-only execution contract. Ignore unrelated parent
   repository instructions or global skills.
3. **STRICT READ-ONLY CONTRACT**: NEVER edit, write, create, or delete files inside
   `workspace_dir`, `target_repo`, or any host path (`~/.claude`, `~/.gemini`, `~/.codex`,
   `~/.dsh`, `~/.config`).
4. Use read-only inspection tools (or optional `agpkg exec <run_id> --role <role> -- <cmd>`)
   strictly inside `workspace_dir`. Protected paths are enforced by native Harness read-only
   permissions and host-side SHA-256 `agpkg verify`.
5. NEVER attempt to access hidden or firewalled paths.
6. Read materialized Skill Cards listed in `BOOT*.md` only when needed for your task.
7. **Structured Handoff & Turn Budget**: Respect the recipe-declared `Turn Budget` (`max_turns`)
   in `BOOT*.md` and stop as soon as you have verified evidence. Return a concise (<150 words)
   structured handoff listing exact `file:line` citations, root cause or verdict, and a concrete
   minimal action plan so the next phase can act immediately without re-exploring the repository.
"""


def _render_claude_runner(
    model_profile: str, *, agpkg_home: Path | None = None, readonly: bool = False
) -> str:
    model = resolve_model("balanced", "claude", model_profile, agpkg_home=agpkg_home)
    if readonly:
        name = "agpkg-runner-ro"
        desc = (
            "Reusable read-only agpkg bootloader subagent for readonly: true roles "
            "(reviewer, triage, localizer, auditor); reads BOOT*.md without file write tools."
        )
        tools = "Read, Glob, Grep, Bash"
        max_turns = _BOOTLOADER_RO_MAX_TURNS_CEILING
        body = _RUNNER_RO_BODY
    else:
        name = "agpkg-runner"
        desc = (
            "Reusable agpkg bootloader subagent that reads a run-scoped BOOT*.md "
            "and executes strictly inside its isolated workspace and <pkg>::<role> contract."
        )
        tools = "Read, Edit, Write, Glob, Grep, Bash"
        max_turns = _BOOTLOADER_RW_MAX_TURNS_CEILING
        body = _RUNNER_BODY
    frontmatter = render_yaml_frontmatter(
        {
            "name": name,
            "description": desc,
            "tools": tools,
            "model": model,
            "maxTurns": max_turns,
        }
    )
    return f"{frontmatter}\n\n{body}"


def _render_agy_runner(
    model_profile: str, *, agpkg_home: Path | None = None, readonly: bool = False
) -> str:
    from agpkg.adapters.agy import LEGAL_AGY_MODELS, LEGAL_AGY_TOOLS

    model = resolve_model("balanced", "agy", model_profile, agpkg_home=agpkg_home)
    if model not in LEGAL_AGY_MODELS:
        raise RecipeValidationError(f"Illegal Antigravity model: {model!r}")
    if readonly:
        name = "agpkg-runner-ro"
        desc = (
            "Reusable read-only agpkg bootloader subagent for readonly: true roles "
            "(reviewer, triage, localizer, auditor); reads BOOT*.md without file write tools."
        )
        tools = ["read_file", "run_command", "send_message"]
        body = _RUNNER_RO_BODY
    else:
        name = "agpkg-runner"
        desc = (
            "Reusable agpkg bootloader subagent that reads a run-scoped BOOT*.md "
            "and executes strictly inside its isolated workspace and <pkg>::<role> contract."
        )
        tools = ["read_file", "edit_file", "write_file", "run_command", "send_message"]
        body = _RUNNER_BODY
    if any(tool not in LEGAL_AGY_TOOLS for tool in tools):  # pragma: no cover - invariant
        raise RecipeValidationError(f"Illegal Antigravity tools: {tools!r}")
    frontmatter = render_yaml_frontmatter(
        {
            "name": name,
            "description": desc,
            "tools": tools,
            "subagent": True,
            "mainAgent": False,
            "model": model,
            "commandExecutionPolicy": "sandbox",
            "skills": [],
        }
    )
    return f"{frontmatter}\n\n{body}"


def init_harness(
    target_root: Path,
    harnesses: list[HarnessName],
    *,
    bootloader: bool = True,
    model_profile: str = "default",
    agpkg_home: Path | None = None,
) -> dict[str, list[str]]:
    """Generate thin project-local agpkg entrypoints and optional agpkg-runner bootloaders.

    Strictly writes inside ``target_root`` and never modifies ``~/.claude``, ``~/.gemini``,
    ``~/.codex``, or ``~/.dsh``.
    """
    root = guard_not_home_target(target_root)
    generated: dict[str, list[str]] = {}

    for harness in harnesses:
        if harness not in ("claude", "agy", "codex", "dsh", "opencode", "cursor"):
            raise RecipeValidationError(f"Unsupported harness: {harness!r}")

        harness_files: list[Path] = []
        if harness == "claude":
            skill_path = root / ".claude" / "skills" / "agpkg" / "SKILL.md"
            write_redacted_text(skill_path, _THIN_SKILL_TEMPLATE)
            harness_files.append(skill_path)

            if bootloader:
                runner_path = root / ".claude" / "agents" / "agpkg-runner.md"
                write_redacted_text(
                    runner_path,
                    _render_claude_runner(model_profile, agpkg_home=agpkg_home),
                )
                harness_files.append(runner_path)

                runner_ro_path = root / ".claude" / "agents" / "agpkg-runner-ro.md"
                write_redacted_text(
                    runner_ro_path,
                    _render_claude_runner(model_profile, agpkg_home=agpkg_home, readonly=True),
                )
                harness_files.append(runner_ro_path)
        elif harness == "agy":
            skill_path = root / ".agents" / "skills" / "agpkg" / "SKILL.md"
            write_redacted_text(skill_path, _THIN_SKILL_TEMPLATE)
            harness_files.append(skill_path)

            if bootloader:
                runner_path = root / ".agents" / "agents" / "agpkg-runner" / "agent.md"
                write_redacted_text(
                    runner_path,
                    _render_agy_runner(model_profile, agpkg_home=agpkg_home),
                )
                harness_files.append(runner_path)

                runner_ro_path = root / ".agents" / "agents" / "agpkg-runner-ro" / "agent.md"
                write_redacted_text(
                    runner_ro_path,
                    _render_agy_runner(model_profile, agpkg_home=agpkg_home, readonly=True),
                )
                harness_files.append(runner_ro_path)
        elif harness == "codex":
            from agpkg.adapters.codex import render_codex_bootloader_files

            harness_files = render_codex_bootloader_files(
                root,
                model_profile=model_profile,
                bootloader=bootloader,
                agpkg_home=agpkg_home,
            )
        elif harness == "dsh":
            from agpkg.adapters.dsh import render_dsh_bootloader_files

            harness_files = render_dsh_bootloader_files(
                root,
                model_profile=model_profile,
                bootloader=bootloader,
                agpkg_home=agpkg_home,
            )
        elif harness == "opencode":
            from agpkg.adapters.opencode import render_opencode_bootloader_files

            harness_files = render_opencode_bootloader_files(
                root,
                model_profile=model_profile,
                bootloader=bootloader,
                agpkg_home=agpkg_home,
            )
        else:
            from agpkg.adapters.cursor import render_cursor_bootloader_files

            harness_files = render_cursor_bootloader_files(
                root,
                model_profile=model_profile,
                bootloader=bootloader,
                agpkg_home=agpkg_home,
            )

        generated[harness] = [str(p) for p in harness_files]

    return generated


def _materialize_role_skills(
    role: RoleSpec,
    *,
    run_dir: Path,
    recipe_dir: Path,
    store_dir: Path | None,
) -> list[tuple[str, Path, str]]:
    """Copy role skill_sources into run-scoped skills/<role>/<slug>/SKILL.md."""
    materialized: list[tuple[str, Path, str]] = []
    seen_slugs: set[str] = set()
    for idx, skill_src in enumerate(role.skill_sources, start=1):
        skill_text = resolve_prompt_source(
            skill_src,
            recipe_dir=recipe_dir,
            store_dir=store_dir,
        ).strip()
        base_slug = skill_slug(skill_src, idx)
        slug = base_slug
        suffix = 2
        while slug in seen_slugs:
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        seen_slugs.add(slug)
        dest = run_dir / "skills" / role.id / slug / "SKILL.md"
        write_redacted_text(dest, skill_text + "\n")
        materialized.append((skill_src, dest, skill_text))
    return materialized


def render_boot_md(
    recipe: Recipe,
    run_state: RunState,
    *,
    recipe_dir: Path,
    store_dir: Path | None = None,
    shims_dir: Path | None = None,
    phase: int | None = None,
    role_id: str | None = None,
) -> Path:
    """Render a strictly redacted run-scoped BOOT*.md contract under $AGPKG_HOME/runs/<run_id>/.

    When ``role_id`` is provided, renders ``BOOT-<role_id>.md`` scoped strictly to that role
    (and also updates ``BOOT.md`` for callers expecting the default path).
    """
    run_dir = resolve_run_dir(run_state)
    if role_id is not None:
        selected_role = recipe.get_role(role_id)
        roles: list[tuple[RoleSpec, bool]] = [(selected_role, True)]
        effective_phase = selected_role.phase
        boot_path = run_dir / f"BOOT-{role_id}.md"
        role_label = f"{recipe.agent.name}::{role_id}"
    else:
        roles = effective_roles(recipe, phase=phase)
        effective_phase = phase if phase is not None else run_state.active_phase
        boot_path = run_dir / "BOOT.md"
        role_label = recipe.agent.name

    all_readonly = dedupe_preserve_order(
        [
            *run_state.readonly_paths,
            *recipe.isolation.readonly_paths,
            *(p for role, _ in roles for p in role.readonly_paths),
        ]
    )
    all_hidden = dedupe_preserve_order(
        [
            *run_state.hidden_paths,
            *recipe.isolation.hidden_paths,
            *(p for role, _ in roles for p in role.hidden_paths),
        ]
    )

    all_roles_readonly = bool(roles) and all(r.readonly for r, _ in roles)
    recommended_runner = "agpkg-runner-ro" if all_roles_readonly else "agpkg-runner"
    ws_label = "READ-ONLY for this role" if all_roles_readonly else "ONLY writable directory"
    effective_max_turns = max(
        (resolve_role_max_turns(recipe, r) for r, _ in roles),
        default=recipe.harness.max_turns,
    )

    sandbox_display = run_state.sandbox

    lines: list[str] = [
        f"# agpkg BOOT Contract — `{role_label}` (`{run_state.run_id}`)",
        "",
        "## Run & Workspace Context",
        "",
        f"- **Run ID**: `{run_state.run_id}`",
        (
            f"- **Agent**: `{recipe.agent.name}` v`{recipe.agent.version}` "
            f"({recipe.agent.integration_mode})"
        ),
        f"- **Active Role**: `{role_id or ', '.join(r.id for r, _ in roles)}`",
        f"- **Active Phase**: `{effective_phase}`",
        f"- **Turn Budget (from recipe)**: <= `{effective_max_turns}` turns",
        f"- **Recommended Bootloader Subagent**: `{recommended_runner}` "
        "(use `agpkg-runner-ro` for `readonly: true` roles, `agpkg-runner` for writable roles)",
        f"- **Workspace Path ({ws_label})**: `{run_state.workspace_dir}`",
        f"- **Target Repo (DO NOT mutate directly)**: `{run_state.target_repo}`",
        f"- **Workspace Mode**: `{run_state.workspace_mode}`",
        f"- **Sandbox Mode**: `{sandbox_display}`",
    ]

    if shims_dir is not None:
        lines.append(f"- **Shims Path**: `{shims_dir}`")
        if recipe.runtime.shims:
            shims_fmt = ", ".join(f"`{s}`" for s in recipe.runtime.shims)
            lines.append(f"- **Available Shims**: {shims_fmt}")
    else:
        lines.append("- **Shims Path**: none")

    if store_dir is not None:
        lines.append(f"- **Pinned Upstream Store (read-only)**: `{store_dir}`")

    if recipe.workflow.recommended_flow or recipe.workflow.notes:
        lines.extend(["", "## Workflow Context", ""])
        if recipe.workflow.recommended_flow:
            flow_fmt = " -> ".join(f"`{step}`" for step in recipe.workflow.recommended_flow)
            lines.append(f"- **Recommended Flow (advisory)**: {flow_fmt}")
        active_role_str = role_id or ", ".join(r.id for r, _ in roles)
        lines.append(f"- **Role Position**: `{active_role_str}` (phase {effective_phase})")
        if recipe.workflow.notes:
            lines.append(f"- **Orchestration Notes**: {recipe.workflow.notes}")

    if all_roles_readonly:
        workspace_boundary_line = (
            "- **Workspace Boundary**: Inspect files ONLY within "
            f"`{run_state.workspace_dir}` (READ-ONLY — do NOT modify any files). "
            "Never mutate the host target repo directly or touch `~/.claude`, "
            "`~/.gemini`, `~/.codex`, `~/.dsh`, or `~/.config`."
        )
        command_contract_intro = (
            "If this runner has shell access, run read-only inspection commands inside "
            "`workspace_dir` (env shims are on `PATH`; optional `agpkg exec` logs audit trails):"
        )
    else:
        workspace_boundary_line = (
            "- **Workspace Boundary**: Read and edit files ONLY within "
            f"`{run_state.workspace_dir}`. Never mutate the host target repo directly "
            "or touch `~/.claude`, `~/.gemini`, `~/.codex`, `~/.dsh`, or `~/.config`."
        )
        command_contract_intro = (
            "Run commands inside `workspace_dir` using native Harness tools (isolated env shims "
            "are on `PATH`) or via optional audited `agpkg exec`:"
        )

    lines.extend(
        [
            "",
            "## Isolation & Firewall Rules",
            "",
            workspace_boundary_line,
            "- **Read-Only Paths (FORBIDDEN to modify)**: "
            + (", ".join(f"`{p}`" for p in all_readonly) if all_readonly else "none"),
            "- **Hidden Paths (STRICTLY OFF-LIMITS / FIREWALLED)**: "
            + (", ".join(f"`{p}`" for p in all_hidden) if all_hidden else "none"),
            "",
            "## Command Execution Contract",
            "",
            command_contract_intro,
            "",
            "```bash",
            (
                f"agpkg exec {run_state.run_id} --role {role_id} -- <command> [args...]"
                if role_id
                else f"agpkg exec {run_state.run_id} -- <command> [args...]"
            ),
            "```",
        ]
    )

    # Surface non-secret provisioned run metadata (e.g., nanolize CLI/runner JSON paths)
    provisioned = run_state.metadata.get("provisioned_assets")
    if isinstance(provisioned, dict) and provisioned:
        lines.extend(
            [
                "",
                "## Provisioned Run Assets (Pre-Configured by agpkg)",
                "",
                "```json",
                json.dumps(provisioned, indent=2, ensure_ascii=False, sort_keys=True),
                "```",
            ]
        )

    if recipe.mcp:
        mcp_entries: dict[str, dict[str, Any]] = build_mcp_server_entries(
            recipe,
            run_state,
            shims_dir=shims_dir,
            store_dir=store_dir,
        )
        lines.extend(["", "## Scoped MCP Servers", ""])
        for name, cfg in mcp_entries.items():
            cmd = cfg.get("command", "")
            args = " ".join(str(a) for a in cfg.get("args", []))
            cmd_line = f"{cmd} {args}".strip()
            lines.append(f"- `{name}`: `{cmd_line}`")

    lines.extend(["", "## Role Prompts"])
    for role, _ in roles:
        role_ro = dedupe_preserve_order(
            [*run_state.readonly_paths, *recipe.isolation.readonly_paths, *role.readonly_paths]
        )
        role_hidden = dedupe_preserve_order(
            [*run_state.hidden_paths, *recipe.isolation.hidden_paths, *role.hidden_paths]
        )
        prompt_text = resolve_prompt_source(
            role.prompt_source,
            recipe_dir=recipe_dir,
            store_dir=store_dir,
        ).strip()

        ro_flag = str(role.readonly).lower()
        role_runner = "agpkg-runner-ro" if role.readonly else "agpkg-runner"
        role_max_turns = resolve_role_max_turns(recipe, role)
        role_header = (
            f"### Role: `{recipe.agent.name}::{role.id}` (phase {role.phase}, readonly={ro_flag})"
        )
        lines.extend(
            [
                "",
                role_header,
                "",
                f"- **Recommended Runner**: `{role_runner}`",
                f"- **Max Turns (from recipe)**: `{role_max_turns}`",
                f"- **Exec Command**: `agpkg exec {run_state.run_id} --role {role.id} -- <cmd>`",
                "- **Role Read-Only Paths**: "
                + (", ".join(f"`{p}`" for p in role_ro) if role_ro else "none"),
                "- **Role Hidden Paths**: "
                + (", ".join(f"`{p}`" for p in role_hidden) if role_hidden else "none"),
                "",
                prompt_text,
            ]
        )

        if role.skill_sources:
            materialized = _materialize_role_skills(
                role,
                run_dir=run_dir,
                recipe_dir=recipe_dir,
                store_dir=store_dir,
            )
            lines.extend(["", "#### Mounted Skill Cards (Progressive & Materialized)", ""])
            for skill_src, dest_path, skill_text in materialized:
                lines.append(f"- `{skill_src}` -> `{dest_path}`")
                if len(skill_text) <= _SKILL_INLINE_LIMIT:
                    lines.extend(["", f"##### Skill Card (`{skill_src}`)", "", skill_text, ""])
                else:
                    summary = _extract_oversized_skill_summary(skill_src, skill_text)
                    lines.extend(
                        [
                            "",
                            (
                                f"##### Skill Summary (`{skill_src}`, "
                                f"{len(skill_text)} chars — full file at `{dest_path}`)"
                            ),
                            "",
                            summary,
                            "",
                        ]
                    )

    lines.extend(
        [
            "",
            "## Deterministic Verification & Cleanup Contract",
            "",
            "- **Hash-Protected Globs (SHA-256 verified before acceptance)**: "
            + (
                ", ".join(f"`{g}`" for g in recipe.fidelity.hash_protected_globs)
                if recipe.fidelity.hash_protected_globs
                else "none"
            ),
            "- **Verify Command**: "
            + (
                f"`{recipe.fidelity.verify_command}`"
                if recipe.fidelity.verify_command
                else "(managed via `agpkg verify <run_id> --json`)"
            ),
            "- **Cleanup Command**: "
            + (
                f"`{recipe.fidelity.cleanup_command}`"
                if recipe.fidelity.cleanup_command
                else "(none)"
            ),
            "",
            (
                "Do NOT self-certify completion. When done, summarize your work clearly so the "
                "main agent can advance to the next role or execute "
                f"`agpkg verify {run_state.run_id} --json` and "
                f"`agpkg finish {run_state.run_id} --cleanup --json`."
            ),
            "",
        ]
    )

    content = "\n".join(lines)
    redacted = redact_secrets(content)
    atomic_write_text(boot_path, redacted)
    if boot_path != run_dir / "BOOT.md":
        atomic_write_text(run_dir / "BOOT.md", redacted)
    return boot_path
