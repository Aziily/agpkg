"""OpenCode (`opencode`) native subagent & project-local config adapter.

Schema verified against real `opencode@1.19.6`:
- Project-local agents: `<target_root>/.opencode/agents/<name>.md` (Markdown with YAML
  frontmatter supporting `description`, `mode`, `model`, `permission`).
- User-isolated config fallback (for detached worktrees / ro-snapshots):
  `$XDG_CONFIG_HOME/opencode/agents/<name>.md` (never writes to host `~/.config/opencode`).
- Project-local config & scoped MCP: `<target_root>/opencode.json` with top-level `"mcp"`
  mapping (`{"type": "local", "command": [...], "environment": {...}, "enabled": true}`)
  and `"instructions": ["AGENTS.md"]`.
- Headless execution:
  `opencode run --dir <ws> --agent <role_agent> --format json --auto --pure [-m <model>] <prompt>`
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from agpkg.adapters.base import (
    HarnessAdapter,
    MountArtifacts,
    build_mcp_server_entries,
    build_system_prompt_body,
    dedupe_preserve_order,
    effective_roles,
    format_agent_name,
    guard_not_home_target,
    render_yaml_frontmatter,
    resolve_run_dir,
    upsert_agents_md_block,
)
from agpkg.errors import RecipeValidationError
from agpkg.paths import (
    atomic_write_private_text,
    atomic_write_text,
    sanitize_json_value,
    write_redacted_text,
)
from agpkg.schema import Capability, HarnessName, ModelTier, Recipe, RunState

OPENCODE_SCHEMA_URL = "https://opencode.ai/config.json"

_OPENCODE_MODEL_MAP: dict[str, dict[ModelTier, str]] = {
    "default": {
        "fast": "anthropic/claude-haiku-4-5",
        "balanced": "anthropic/claude-sonnet-4-5",
        "strong": "anthropic/claude-opus-4-5",
    },
    "deepseek-test": {
        "fast": "deepseek/deepseek-flash",
        "balanced": "deepseek/deepseek-flash",
        "strong": "deepseek/deepseek-v4-pro",
    },
}

_PROVIDER_PREFIX_MAP: dict[str, str] = {
    "deepseek": "deepseek",
    "anthropic": "anthropic",
    "openai": "openai",
    "gemini": "google",
    "ollama": "ollama",
    "openai-compatible": "openai",
}

_OPENCODE_THIN_SKILL_TEMPLATE = """---
name: agpkg
description: "Discover workflows, read playbooks, and orchestrate <pkg>::<role> subagents."
---

# agpkg Control Plane (OpenCode)

Run isolated `<pkg>::<role>` workflows in ephemeral worktrees with zero global pollution.

## Low-Overhead Orchestration Loop (Zero-Restart)

1. **Discover**: `agpkg registry --json`, `agpkg playbook <ref>`, `agpkg roles <pkg> --json`.
2. **Prepare + freeze**:
   `agpkg prepare <ref> --target . --harness opencode --freeze [--protect tests] --json`
3. **Dispatch subagent**:
   Use `agpkg-runner-ro` for `readonly: true` roles (strictly read-only permissions) or
   `agpkg-runner` for writable roles, passing ONLY `boot_doc_path` (`BOOT.md` / `BOOT-<role>.md`).
4. **Verify, apply & clean**:
   `agpkg verify <run_id> --json` -> `agpkg apply <run_id> --json` ->
   `agpkg finish <run_id> --cleanup --json`.
"""

_OPENCODE_RUNNER_BODY = """# agpkg-runner (Zero-Restart OpenCode Bootloader Subagent)

You are the reusable isolated execution subagent for `agpkg` running inside OpenCode.

## Mandatory Boot Sequence

1. Read the `BOOT.md` / `BOOT-<role>.md` file path given in your task prompt BEFORE taking
   any other action.
2. Treat `BOOT*.md` as your complete execution contract. Ignore unrelated parent repository
   instructions or global skills.
3. Operate strictly inside `workspace_dir` declared in `BOOT*.md`. NEVER modify `target_repo`
   directly or write to `~/.config/opencode`, `~/.local/share/opencode`, `~/.claude`,
   `~/.codex`, `~/.cursor`, `~/.dsh`, or `~/.gemini`.
4. Use your native OpenCode tools inside `workspace_dir` (isolated env shims are on `PATH`),
   or run audited commands via `agpkg exec <run_id> [--role <role>] -- <cmd>` as specified in
   `BOOT*.md`.
5. NEVER modify read-only or SHA-256 protected files, and NEVER attempt to access hidden or
   firewalled paths.
6. Read materialized Skill Cards listed in `BOOT*.md` only when needed for your task.
7. Respect the recipe-declared `Turn Budget` (`max_turns`), batch related reads/edits before
   running tests, and stop immediately once the goal and required tests pass.
8. Return a concise (<120 words) structured summary of changed files, test outcomes, and metrics.
"""

_OPENCODE_RUNNER_RO_BODY = """# agpkg-runner-ro (Read-Only OpenCode Bootloader Subagent)

You are the reusable **strictly read-only** execution subagent for `agpkg` running inside
OpenCode (`readonly: true` roles such as `reviewer`, `triage`, `localizer`, and `auditor`).

## Mandatory Read-Only Boot Sequence

1. Read the `BOOT.md` / `BOOT-<role>.md` file path given in your task prompt BEFORE taking
   any other action.
2. Treat `BOOT*.md` as your complete read-only execution contract. Ignore unrelated parent
   repository instructions or global skills.
3. **STRICT READ-ONLY CONTRACT**: NEVER edit, write, patch, create, or delete files inside
   `workspace_dir`, `target_repo`, or any host path (`~/.config/opencode`, `~/.cursor`,
   `~/.claude`, `~/.codex`, `~/.dsh`, `~/.gemini`). File writes, edits, patches, and bash
   execution are explicitly denied on this agent.
4. NEVER attempt to access hidden or firewalled paths.
5. Read materialized Skill Cards listed in `BOOT*.md` only when needed for your task.
6. Respect the recipe-declared `Turn Budget` (`max_turns`) and stop as soon as you have
   verified evidence. Return a concise (<150 words) structured handoff listing exact
   `file:line` citations, root cause or verdict, and a minimal action plan.
"""

_OPENCODE_AGENTS_MD_BODY = """## agpkg Isolated Agent Dispatch (OpenCode)

This workspace supports `agpkg` isolated specialized agents via OpenCode (`opencode`).
To invoke a specialized agent or role without polluting `~/.config/opencode` or the main branch:

1. Run `agpkg prepare <pkg>::<role> --target . --harness opencode --freeze --json` to create
   an isolated worktree, freeze protected contracts, and generate `BOOT*.md`.
2. Dispatch using project-local `.opencode/agents/agpkg-runner.md` (writable roles) or
   `.opencode/agents/agpkg-runner-ro.md` (read-only roles with `edit`/`write`/`patch`/`bash`
   denied), passing `boot_doc_path` (`BOOT*.md`).
3. Run `agpkg verify <run_id> --json`, then `agpkg apply <run_id> --json`, followed by
   `agpkg finish <run_id> --cleanup --json`."""


def _is_executable(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def discover_opencode_bin(workspace_root: Path | None = None) -> str | None:
    """Locate the `opencode` binary safely (env override -> workspace -> PATH -> user local)."""
    env_override = os.environ.get("AGPKG_OPENCODE_BIN", "").strip()
    if env_override:
        env_path = Path(env_override).expanduser()
        if _is_executable(env_path):
            return str(env_path.resolve())

    rel_candidates = (
        "bin/opencode-local",
        ".harness/opencode/node_modules/.bin/opencode",
    )
    if workspace_root is not None:
        ws = workspace_root.expanduser().resolve()
        for rel in rel_candidates:
            cand = ws / rel
            if _is_executable(cand):
                return str(cand.resolve())

    for bin_name in ("opencode", "opencode-local"):
        found = shutil.which(bin_name)
        if found:
            return str(Path(found).resolve())

    home = Path.home()
    for rel in (*rel_candidates, ".opencode/bin/opencode"):
        cand = home / rel
        if _is_executable(cand):
            return str(cand.resolve())
    return None


def probe_opencode_version(binary: str | None = None, *, timeout_s: float = 25.0) -> str | None:
    """Read `opencode --version` using a disposable isolated HOME/XDG dir (zero host writes)."""
    exe = binary or discover_opencode_bin()
    if not exe:
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="agpkg-oc-ver-") as tmp_str:
            tmp = Path(tmp_str)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmp_str,
                "XDG_CONFIG_HOME": str(tmp / ".config"),
                "XDG_DATA_HOME": str(tmp / ".local" / "share"),
                "XDG_CACHE_HOME": str(tmp / ".cache"),
                "XDG_STATE_HOME": str(tmp / ".local" / "state"),
            }
            proc = subprocess.run(
                [exe, "--version"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode != 0:
                return None
            for line in (proc.stdout or "").splitlines():
                cleaned = line.strip()
                if cleaned and re.match(r"^\d+\.\d+", cleaned):
                    return cleaned
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def resolve_opencode_model(
    tier: ModelTier,
    model_profile: str,
    *,
    agpkg_home: Path | None = None,
) -> str:
    """Resolve an abstract agpkg ModelTier to OpenCode's `provider/model` string."""
    if model_profile in _OPENCODE_MODEL_MAP:
        mapping = _OPENCODE_MODEL_MAP[model_profile]
        if tier not in mapping:
            raise RecipeValidationError(f"Unknown model tier {tier!r}")
        return mapping[tier]

    from agpkg.profiles import resolve_custom_profile_spec

    custom = resolve_custom_profile_spec(model_profile, agpkg_home=agpkg_home)
    if custom is not None:
        raw_model = custom.model_for_tier(tier).strip()
        if "/" in raw_model:
            return raw_model
        prefix = _PROVIDER_PREFIX_MAP.get(custom.provider, custom.provider)
        return f"{prefix}/{raw_model}"

    valid = ", ".join(sorted(_OPENCODE_MODEL_MAP))
    raise RecipeValidationError(
        f"Unknown model_profile {model_profile!r} for harness 'opencode' "
        f"(expected one of: {valid}, or a profile configured via `agpkg profile add`)"
    )


def map_opencode_permissions(
    capabilities: list[Capability],
    *,
    readonly: bool = False,
) -> dict[str, str]:
    """Map abstract agpkg capabilities and `readonly` flag to OpenCode agent `permission` rules."""
    if readonly:
        return {
            "edit": "deny",
            "write": "deny",
            "patch": "deny",
            "bash": "deny",
        }

    caps = set(capabilities)
    perms: dict[str, str] = {"*": "allow"}
    if "file_write" not in caps:
        perms["edit"] = "deny"
        perms["write"] = "deny"
        perms["patch"] = "deny"
    if "shell_exec" not in caps:
        perms["bash"] = "deny"
    return perms


def render_opencode_runner_markdown(
    model_profile: str = "default",
    *,
    agpkg_home: Path | None = None,
    readonly: bool = False,
    include_model: bool = False,
) -> str:
    """Render `.opencode/agents/agpkg-runner[-ro].md` frontmatter and instructions."""
    if readonly:
        desc = (
            "Reusable read-only agpkg bootloader subagent for readonly: true roles "
            "(reviewer, triage, localizer, auditor); edit/write/patch/bash denied."
        )
        permission = map_opencode_permissions(["file_read", "search"], readonly=True)
        body = _OPENCODE_RUNNER_RO_BODY
    else:
        desc = (
            "Reusable agpkg bootloader subagent that reads a run-scoped BOOT*.md "
            "and executes strictly inside its isolated workspace and <pkg>::<role> contract."
        )
        permission = map_opencode_permissions(
            ["file_read", "file_write", "search", "shell_exec"],
            readonly=False,
        )
        body = _OPENCODE_RUNNER_BODY

    fields: dict[str, Any] = {
        "description": desc,
        "mode": "all",
        "permission": permission,
    }
    if include_model:
        fields["model"] = resolve_opencode_model("balanced", model_profile, agpkg_home=agpkg_home)

    frontmatter = render_yaml_frontmatter(fields)
    return f"{frontmatter}\n\n{body}"


def ensure_opencode_instructions_config(target_root: Path) -> Path:
    """Non-destructively ensure `<target_root>/opencode.json` points `instructions` to AGENTS.md."""
    config_path = target_root / "opencode.json"
    if config_path.is_symlink() or config_path.parent.is_symlink():
        raise RecipeValidationError(f"Refusing symlinked OpenCode config: {config_path}")

    doc: dict[str, Any]
    if config_path.exists():
        raw_text = config_path.read_text(encoding="utf-8")
        if raw_text.strip():
            try:
                loaded = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise RecipeValidationError(
                    f"Existing OpenCode config at {config_path} is not valid JSON: {exc}"
                ) from exc
            if not isinstance(loaded, dict):
                raise RecipeValidationError(
                    f"Existing OpenCode config at {config_path} must be a JSON object"
                )
            doc = dict(loaded)
        else:
            doc = {"$schema": OPENCODE_SCHEMA_URL}
    else:
        doc = {"$schema": OPENCODE_SCHEMA_URL}

    raw_instructions = doc.get("instructions")
    if isinstance(raw_instructions, list):
        instructions = [str(item) for item in raw_instructions]
    elif isinstance(raw_instructions, str) and raw_instructions.strip():
        instructions = [raw_instructions.strip()]
    else:
        instructions = []

    if "AGENTS.md" not in instructions:
        instructions.append("AGENTS.md")
    doc["instructions"] = instructions
    atomic_write_text(config_path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return config_path


def render_opencode_bootloader_files(
    target_root: Path,
    model_profile: str = "default",
    *,
    bootloader: bool = True,
    agpkg_home: Path | None = None,
) -> list[Path]:
    """Generate strictly project-local OpenCode files without touching `~/.config/opencode`."""
    root = guard_not_home_target(target_root)
    written: list[Path] = []

    skill_path = root / ".opencode" / "skills" / "agpkg" / "SKILL.md"
    write_redacted_text(skill_path, _OPENCODE_THIN_SKILL_TEMPLATE)
    written.append(skill_path)

    if bootloader:
        runner_path = root / ".opencode" / "agents" / "agpkg-runner.md"
        write_redacted_text(
            runner_path,
            render_opencode_runner_markdown(
                model_profile,
                agpkg_home=agpkg_home,
                readonly=False,
            ),
        )
        written.append(runner_path)

        runner_ro_path = root / ".opencode" / "agents" / "agpkg-runner-ro.md"
        write_redacted_text(
            runner_ro_path,
            render_opencode_runner_markdown(
                model_profile,
                agpkg_home=agpkg_home,
                readonly=True,
            ),
        )
        written.append(runner_ro_path)

    written.append(upsert_agents_md_block(root, _OPENCODE_AGENTS_MD_BODY, section="opencode"))
    written.append(ensure_opencode_instructions_config(root))
    return written


def _to_opencode_mcp_entry(cfg: dict[str, Any]) -> dict[str, Any]:
    """Convert canonical agpkg MCP entry `{command, args, env}` to OpenCode `mcp` local schema."""
    cmd = str(cfg.get("command", "")).strip()
    raw_args = cfg.get("args") or []
    command_list = [cmd, *[str(a) for a in raw_args]] if cmd else [str(a) for a in raw_args]
    entry: dict[str, Any] = {
        "type": "local",
        "command": command_list,
        "enabled": True,
    }
    raw_env = cfg.get("env")
    if isinstance(raw_env, dict) and raw_env:
        entry["environment"] = {str(k): str(v) for k, v in raw_env.items()}
    return entry


def merge_opencode_mcp_config(
    target_root: Path,
    run_dir: Path,
    mcp_servers: dict[str, dict[str, Any]],
) -> tuple[Path, dict[str, Any], bool]:
    """Merge run-scoped MCP servers into `<target_root>/opencode.json` with 0600 backup."""
    config_path = target_root / "opencode.json"
    restore_manifest_path = run_dir / "opencode_mcp_restore.json"

    if config_path.is_symlink() or config_path.parent.is_symlink():
        raise RecipeValidationError(f"Refusing symlinked OpenCode config: {config_path}")

    existed = config_path.exists()
    original_text: str | None = None
    existing_doc: dict[str, Any] = {}
    if existed:
        original_text = config_path.read_text(encoding="utf-8")
        if original_text.strip():
            try:
                loaded = json.loads(original_text)
            except json.JSONDecodeError as exc:
                raise RecipeValidationError(
                    f"Existing OpenCode config at {config_path} is not valid JSON: {exc}"
                ) from exc
            if not isinstance(loaded, dict):
                raise RecipeValidationError(
                    f"Existing OpenCode config at {config_path} must be a JSON object"
                )
            existing_doc = loaded

    raw_mcp = existing_doc.get("mcp")
    existing_mcp: dict[str, Any] = dict(raw_mcp) if isinstance(raw_mcp, dict) else {}

    original_existed = existed
    saved_original_text = original_text
    previous_servers: dict[str, Any] = {}
    added_servers: list[str] = []
    if not restore_manifest_path.is_symlink() and restore_manifest_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            prior = json.loads(restore_manifest_path.read_text(encoding="utf-8"))
            if isinstance(prior, dict) and prior.get("config_path") == str(config_path):
                original_existed = bool(prior.get("existed", existed))
                if "original_text" in prior:
                    saved_original_text = prior.get("original_text")
                raw_prev = prior.get("previous_servers")
                if isinstance(raw_prev, dict):
                    previous_servers = dict(raw_prev)
                raw_added = prior.get("added_servers")
                if isinstance(raw_added, list):
                    added_servers = dedupe_preserve_order(
                        [str(s) for s in raw_added if str(s) not in previous_servers]
                    )

    sanitized_new = sanitize_json_value(mcp_servers)
    for name, cfg in sanitized_new.items():
        if name not in added_servers and name not in previous_servers:
            if name in existing_mcp:
                previous_servers[name] = existing_mcp[name]
            else:
                added_servers.append(name)
        existing_mcp[name] = _to_opencode_mcp_entry(cfg)

    merged_doc = dict(existing_doc)
    merged_doc.setdefault("$schema", OPENCODE_SCHEMA_URL)
    merged_doc["mcp"] = existing_mcp
    atomic_write_text(config_path, json.dumps(merged_doc, indent=2, ensure_ascii=False) + "\n")

    manifest: dict[str, Any] = {
        "format": "opencode_json",
        "harness": "opencode",
        "config_path": str(config_path),
        "manifest_path": str(restore_manifest_path),
        "existed": original_existed,
        "original_text": saved_original_text,
        "added_servers": added_servers,
        "previous_servers": previous_servers,
    }
    atomic_write_private_text(
        restore_manifest_path,
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
    )
    return config_path, manifest, not original_existed


def restore_opencode_mcp_config(manifest_or_path: dict[str, Any] | Path) -> bool:
    """Restore `<target_root>/opencode.json` verbatim (or unlink if newly created)."""
    if isinstance(manifest_or_path, Path):
        if manifest_or_path.is_symlink() or not manifest_or_path.is_file():
            return False
        manifest = json.loads(manifest_or_path.read_text(encoding="utf-8"))
    else:
        manifest = manifest_or_path

    config_path = Path(manifest["config_path"])
    if config_path.is_symlink() or config_path.parent.is_symlink():
        return False

    existed = bool(manifest.get("existed", False))
    if not existed:
        if config_path.exists():
            config_path.unlink()
            return True
        return False

    original_text = manifest.get("original_text")
    if isinstance(original_text, str):
        atomic_write_text(config_path, original_text)
        return True

    if not config_path.is_file():
        return False

    current_doc = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(current_doc, dict):
        return False

    raw_mcp = current_doc.get("mcp")
    mcp_map: dict[str, Any] = dict(raw_mcp) if isinstance(raw_mcp, dict) else {}
    for name in manifest.get("added_servers", []):
        mcp_map.pop(name, None)
    for name, prev_cfg in (manifest.get("previous_servers") or {}).items():
        mcp_map[name] = prev_cfg

    if mcp_map:
        current_doc["mcp"] = mcp_map
    else:
        current_doc.pop("mcp", None)
    atomic_write_text(config_path, json.dumps(current_doc, indent=2, ensure_ascii=False) + "\n")
    return True


@contextlib.contextmanager
def scoped_opencode_mcp_config(
    target_root: Path,
    run_dir: Path,
    mcp_servers: dict[str, dict[str, Any]],
) -> Iterator[Path]:
    """Context manager injecting scoped OpenCode MCP config and restoring verbatim in `finally`."""
    config_path, manifest, _ = merge_opencode_mcp_config(target_root, run_dir, mcp_servers)
    try:
        yield config_path
    finally:
        restore_opencode_mcp_config(manifest)


def build_opencode_run_command(
    *,
    prompt: str,
    workspace_dir: Path | str,
    agent: str | None = None,
    readonly: bool = False,
    model: str | None = None,
    opencode_bin: str | None = None,
    json_output: bool = True,
    auto_approve: bool = True,
    pure: bool = True,
) -> list[str]:
    """Build headless `opencode run` CLI argv."""
    binary = opencode_bin or discover_opencode_bin() or "opencode"
    role_agent = agent or ("agpkg-runner-ro" if readonly else "agpkg-runner")
    argv: list[str] = [
        binary,
        "run",
        "--dir",
        str(workspace_dir),
        "--agent",
        role_agent,
    ]
    if json_output:
        argv.extend(["--format", "json"])
    if auto_approve:
        argv.append("--auto")
    if pure:
        argv.append("--pure")
    if model and model.strip():
        argv.extend(["-m", model.strip()])
    if prompt.startswith("-"):
        argv.append("--")
    argv.append(prompt)
    return argv


class OpenCodeAdapter(HarnessAdapter):
    """Compile agpkg recipes into OpenCode native subagent Markdown definitions & MCP config."""

    name: str = "opencode"
    harness: HarnessName = "opencode"

    @staticmethod
    def discover_binary(workspace_root: Path | None = None) -> str | None:
        return discover_opencode_bin(workspace_root=workspace_root)

    @staticmethod
    def build_command(
        *,
        prompt: str,
        workspace_dir: Path | str,
        agent: str | None = None,
        readonly: bool = False,
        model: str | None = None,
        opencode_bin: str | None = None,
        json_output: bool = True,
        auto_approve: bool = True,
        pure: bool = True,
    ) -> list[str]:
        return build_opencode_run_command(
            prompt=prompt,
            workspace_dir=workspace_dir,
            agent=agent,
            readonly=readonly,
            model=model,
            opencode_bin=opencode_bin,
            json_output=json_output,
            auto_approve=auto_approve,
            pure=pure,
        )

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
        target_root = guard_not_home_target(target_root)
        artifacts = MountArtifacts()
        roles = effective_roles(recipe, phase=phase)
        run_dir = resolve_run_dir(run_state)

        mcp_config_path: Path | None = None
        if recipe.mcp:
            mcp_servers = build_mcp_server_entries(
                recipe,
                run_state,
                shims_dir=shims_dir,
                store_dir=store_dir,
            )
            mcp_config_path, manifest, created_new = merge_opencode_mcp_config(
                target_root,
                run_dir,
                mcp_servers,
            )
            artifacts.mcp_restore_manifests[str(mcp_config_path)] = manifest
            if created_new:
                artifacts.mcp_configs.append(mcp_config_path)

        agents_dir = target_root / ".opencode" / "agents"
        for role, explicit_role in roles:
            agent_name = format_agent_name(recipe, role, explicit_role=explicit_role)
            description = role.description.strip() or recipe.agent.description.strip()
            tier = role.model_tier or recipe.harness.model_tier
            model = resolve_opencode_model(
                tier,
                run_state.model_profile,
                agpkg_home=run_dir.parent.parent,
            )
            permissions = map_opencode_permissions(
                list(role.allowed_tools),
                readonly=role.readonly,
            )
            frontmatter_fields: dict[str, Any] = {
                "description": description,
                "mode": "all",
                "model": model,
                "permission": permissions,
            }
            frontmatter = render_yaml_frontmatter(frontmatter_fields)
            body = build_system_prompt_body(
                recipe=recipe,
                role=role,
                run_state=run_state,
                recipe_dir=recipe_dir,
                store_dir=store_dir,
                shims_dir=shims_dir,
                mcp_config_path=mcp_config_path,
            )
            rendered = f"{frontmatter}\n\n{body}"

            agent_path = agents_dir / f"{agent_name}.md"
            write_redacted_text(agent_path, rendered)
            artifacts.generated_files.append(agent_path)
            artifacts.agent_names.append(agent_name)

        return artifacts
