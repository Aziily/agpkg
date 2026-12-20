# Harness Adapter Authoring Guide

This guide explains how to implement a new `HarnessAdapter` in `agpkg` so any coding agent harness (for example **Windsurf**, **Aider**, or **Gemini CLI**) can run `agpkg` Workflow Agents with zero host dotfile pollution, role-scoped tool isolation, and deterministic cleanup.

---

## 1. Architecture Overview

`agpkg` compiles declarative Schema v1.0 / v1.1 `agpkg.toml` recipes into **project-local** native subagent definitions and scoped MCP configurations. Every harness integration touches six clean integration points:

| Module | Responsibility |
| --- | --- |
| `src/agpkg/schema.py` | Add the new harness identifier to `HarnessName = Literal[...]` |
| `src/agpkg/adapters/<name>.py` | Implement `HarnessAdapter` subclass (`mount()`), tool/model mapping, MCP merge & restore helpers, and bootloader file rendering |
| `src/agpkg/adapters/__init__.py` | Register the adapter in `get_adapter()` and export public helpers |
| `src/agpkg/bootloader.py` | Wire zero-restart bootloader generation (`agpkg-runner`, `agpkg-runner-ro`, thin `agpkg` skill) in `init_harness()` |
| `src/agpkg/quickstart.py` | Add binary detection probes in `ALL_HARNESSES` / `_HARNESS_PROBES` |
| `src/agpkg/runner.py` & `src/agpkg/sandbox.py` | Allow project-local directory pruning in `_prune_empty_harness_parents()`, register restore manifest filenames in `_FORBIDDEN_SECRET_FILENAMES`, and mask the harness's global host dotdir in `_HOST_HIDDEN_DOTDIRS` |

Use the six built-in adapters as reference implementations:
- **Markdown + YAML frontmatter + JSON MCP**: `src/agpkg/adapters/claude.py` (`.claude/agents/*.md`, `.mcp.json`)
- **OpenCode Markdown + YAML `permission` rules + `opencode.json` local MCP**: `src/agpkg/adapters/opencode.py` (`.opencode/agents/*.md`, `opencode.json`, `AGENTS.md`)
- **Cursor Markdown + MDC rules + `.cursor/mcp.json`**: `src/agpkg/adapters/cursor.py` (`.cursor/agents/*.md`, `.cursor/rules/agpkg.mdc`, `.cursor/mcp.json`)
- **Per-agent directories + strict tool allowlist + JSON MCP**: `src/agpkg/adapters/agy.py` (`.agents/agents/<name>/agent.md`, `.agents/mcp_config.json`)
- **TOML role definitions + TOML MCP section merge/restore**: `src/agpkg/adapters/codex.py` (`.codex/agents/*.toml`, `.codex/config.toml`)
- **Overlay YAML + headless runner command**: `src/agpkg/adapters/dsh.py` (`.dsh/`)

---

## 2. Implementing `HarnessAdapter.mount()` and Cleanup (`unmount`)

### Required `mount()` Contract

Subclass `HarnessAdapter` from `src/agpkg/adapters/base.py`:

```python
from pathlib import Path
from agpkg.adapters.base import (
    HarnessAdapter,
    MountArtifacts,
    build_mcp_server_entries,
    build_system_prompt_body,
    effective_roles,
    format_agent_name,
    guard_not_home_target,
    merge_mcp_json_config,
    resolve_model,
    resolve_run_dir,
)
from agpkg.paths import write_redacted_text
from agpkg.schema import Capability, HarnessName, Recipe, RunState


class OpenCodeAdapter(HarnessAdapter):
    harness: HarnessName = "opencode"  # add "opencode" to HarnessName in schema.py

    def mount(
        self,
        recipe: Recipe,
        run_state: RunState,
        target_root: Path,
        recipe_dir: Path,
        store_dir: Path | None = None,
        shims_dir: Path | None = None,
        phase: int | None = None,
    ) -> MountArtifacts:
        # 1. MANDATORY: Never allow mounting project-local files into $HOME
        target_root = guard_not_home_target(target_root)
        artifacts = MountArtifacts()
        roles = effective_roles(recipe, phase=phase)
        run_dir = resolve_run_dir(run_state)

        # 2. Optional: Merge scoped MCP servers safely and record restore manifest
        mcp_config_path: Path | None = None
        if recipe.mcp:
            mcp_servers = build_mcp_server_entries(
                recipe,
                run_state,
                shims_dir=shims_dir,
                store_dir=store_dir,
            )
            mcp_config_path, manifest, created_new = merge_mcp_json_config(
                target_root / ".opencode" / "mcp.json",
                run_dir / "opencode_mcp_restore.json",
                mcp_servers,
            )
            artifacts.mcp_restore_manifests[str(mcp_config_path)] = manifest
            if created_new:
                artifacts.mcp_configs.append(mcp_config_path)

        # 3. Render one native subagent artifact per active role
        agents_dir = target_root / ".opencode" / "agents"
        for role, explicit_role in roles:
            agent_name = format_agent_name(recipe, role, explicit_role=explicit_role)
            tools = map_opencode_tools(role.allowed_tools, readonly=role.readonly)
            tier = role.model_tier or recipe.harness.model_tier
            model = resolve_model(tier, self.harness, run_state.model_profile)

            body = build_system_prompt_body(
                recipe=recipe,
                role=role,
                run_state=run_state,
                recipe_dir=recipe_dir,
                store_dir=store_dir,
                shims_dir=shims_dir,
                mcp_config_path=mcp_config_path,
            )
            rendered = render_opencode_agent_file(
                name=agent_name,
                description=role.description.strip() or recipe.agent.description.strip(),
                tools=tools,
                model=model,
                body=body,
            )

            agent_path = agents_dir / f"{agent_name}.md"
            write_redacted_text(agent_path, rendered)
            artifacts.generated_files.append(agent_path)
            artifacts.agent_names.append(agent_name)

        return artifacts
```

### Unmount / Cleanup Lifecycle

`agpkg` performs deterministic unmounting inside `agpkg finish <run_id> --cleanup` (`src/agpkg/runner.py:finish_run()`):

1. **MCP restoration**: Iterates over `state.metadata["mcp_restore_manifests"]` and invokes `restore_mcp_config()` (`src/agpkg/adapters/base.py`).
   - If the harness config file did **not** exist before mounting, `restore_mcp_config()` deletes it.
   - If it **did** exist before mounting, `restore_mcp_config()` removes only the keys `agpkg` added and restores any overwritten server blocks (preserving pre-existing user entries and secrets verbatim).
2. **Generated artifact removal**: Unlinks every path tracked in `MountArtifacts.generated_files` and newly created `MountArtifacts.mcp_configs`, skipping pre-existing configs that were restored in step 1.
3. **Empty parent directory pruning**: `_prune_empty_harness_parents()` removes empty project-local directories inside `target_root` (add your harness's project-local folder name, e.g. `".opencode"`, to the allowlist in `runner.py` — never allow global `$HOME` dotdirs).

If your harness requires custom unmount logic beyond file unlinking and JSON/TOML MCP restoration (for example removing an injected block from a shared project file), expose a dedicated `unmount(run_state: RunState, target_root: Path)` helper on the adapter and wire its restore manifest into `restore_mcp_config()` / `finish_run()`.

---

## 3. Zero-Restart Bootloader Files (`agpkg-runner` & `agpkg-runner-ro`)

Instead of restarting a coding harness whenever a new recipe is mounted, `agpkg init --target . --harness <name> --bootloader` writes **three reusable project-local files** once per repository:

1. **Thin control-plane skill (`agpkg`)**: Teaches the host main agent the 4-step playbook orchestration loop (`agpkg registry`, `agpkg playbook <ref>`, `agpkg prepare`, `agpkg verify`, `agpkg finish --cleanup`).
2. **`agpkg-runner` (writable subagent)**:
   - Granted file read/edit/write, search, and shell execution tools.
   - Instructed to read `BOOT.md` / `BOOT-<role>.md` first, stay strictly inside `workspace_dir`, and run all shell commands via `agpkg exec <run_id> --role <role> -- <cmd>`.
3. **`agpkg-runner-ro` (read-only subagent)**:
   - Granted **only** read/search/shell tools — **file write and edit tools MUST be omitted** at the harness schema level.
   - Used for all `readonly: true` roles (`reviewer`, `triage`, `localizer`, `auditor`, `verify`).

Follow `render_codex_bootloader_files()` in `src/agpkg/adapters/codex.py` or `_render_claude_runner()` / `_render_claude_runner_ro()` in `src/agpkg/bootloader.py` when implementing your harness's bootloader generator, and wire it into `init_harness()`.

---

## 4. Tool Capability Mapping & Model Profiles

### Capability Mapping

Recipes declare abstract capabilities (`Capability = Literal["file_read", "file_write", "shell_exec", "search", "mcp"]`). Your adapter must translate them to verified native tool names:

```python
LEGAL_OPENCODE_TOOLS: frozenset[str] = frozenset(
    {"read", "edit", "write", "glob", "grep", "bash"}
)

OPENCODE_TOOL_MAP: dict[Capability, tuple[str, ...]] = {
    "file_read": ("read",),
    "file_write": ("edit", "write"),
    "search": ("glob", "grep"),
    "shell_exec": ("bash",),
    "mcp": (),
}


def map_opencode_tools(
    capabilities: list[Capability],
    *,
    readonly: bool = False,
) -> list[str]:
    mapped: list[str] = []
    for cap in capabilities:
        if readonly and cap == "file_write":
            continue
        mapped.extend(OPENCODE_TOOL_MAP.get(cap, ()))
    tools = dedupe_preserve_order(mapped)
    illegal = [t for t in tools if t not in LEGAL_OPENCODE_TOOLS]
    if illegal:
        raise RecipeValidationError(f"Illegal tool name(s): {illegal!r}")
    return tools
```

**Critical invariant**: Always enforce an explicit `LEGAL_*_TOOLS` allowlist if the target harness rejects or hangs on unknown tool names (see `LEGAL_AGY_TOOLS` in `src/agpkg/adapters/agy.py`).

### Model Tier Resolution

Map `ModelTier` (`"fast"`, `"balanced"`, `"strong"`) for both `"default"` and `"deepseek-test"` profiles in `resolve_model()` (or a dedicated `resolve_<harness>_model()` helper dispatched from `base.py:resolve_model()`). Raise `RecipeValidationError` on unknown profiles or model tiers rather than silently guessing.

---

## 5. Safe MCP Config Merge & Secret Hygiene

When a recipe declares `[[mcp]]` servers:

1. **JSON configs** (e.g., `.mcp.json`, `.cursor/mcp.json`, `.opencode/mcp.json`): reuse `merge_mcp_json_config()` and `restore_json_mcp_config()` from `src/agpkg/adapters/base.py`. They automatically preserve pre-existing servers and write restore manifests atomically with mode `0600` (`atomic_write_private_text` with `O_NOFOLLOW`).
2. **Non-JSON configs** (e.g., TOML or YAML): follow `merge_codex_mcp_config()` / `restore_codex_mcp_config()` in `src/agpkg/adapters/codex.py` and register the format dispatch in `base.py:restore_mcp_config()`.
3. **Sandbox masking**: Add every restore manifest filename your adapter writes to `_FORBIDDEN_SECRET_FILENAMES` in `src/agpkg/sandbox.py` so `bwrap`, `seatbelt`, and `docker` sandboxes cannot read backed-up host MCP credentials.
4. **Redacted writes**: Always write generated subagent Markdown/TOML/YAML files with `write_redacted_text()` or `write_redacted_json()` from `src/agpkg/paths.py`.

---

## 6. Adapter Unit & Contract Test Checklist

Add a dedicated test module under `tests/unit/test_<harness>_adapter.py` (and update existing multi-adapter parametrized tests) verifying every item below:

- [ ] **Home-directory guard**: `adapter.mount(..., target_root=Path.home())` raises `RecipeValidationError` without writing any files.
- [ ] **Tool mapping**: Every `Capability` maps to verified legal tool names; `readonly=True` strips all write/edit tools.
- [ ] **Model resolution**: `"fast"`, `"balanced"`, and `"strong"` resolve for supported profiles; unknown `model_profile` fails closed with `RecipeValidationError`.
- [ ] **Bootloader generation**: `agpkg init --target <tmp> --harness <name> --bootloader` creates `agpkg-runner`, `agpkg-runner-ro` (with zero write tools), and the thin `agpkg` control-plane skill strictly inside `<tmp>`.
- [ ] **Prompt & skill safety**: `local://` and `upstream://` path traversal (`../`) raises `RecipeValidationError`.
- [ ] **MCP merge & restore**:
  - Newly created config is deleted on `finish_run(cleanup=True)` and empty parent harness dirs are pruned.
  - Pre-existing config with user servers/secrets preserves unrelated entries during mount and restores overwritten entries verbatim on cleanup.
  - Restore manifest is created with `0600` permissions inside `run_dir` and masked inside sandboxes.
- [ ] **Secret redaction**: Dummy secrets in `os.environ` never leak into rendered agent files, `BOOT*.md`, or `state.json`.
- [ ] **Zero host dotfile pollution**: Assert host `$HOME` harness dotdirs are untouched before and after mount/init/finish.
- [ ] **Lint & offline suite**: `uv run ruff check .` and `uv run pytest -m "not live_llm and not docker_cleanroom" -q` pass 100%.
