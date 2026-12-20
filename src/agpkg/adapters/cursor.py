"""Cursor (`cursor-agent` / `agent`) native subagent & project-local config adapter.

Schema verified against real `cursor-agent@2026.10.16-e3cb207`:
- Strictly project-local agents & rules (never touches `~/.cursor/`):
  - `<target_root>/.cursor/agents/<name>.md` (Markdown with YAML frontmatter)
  - `<target_root>/.cursor/rules/agpkg.mdc` (Cursor MDC rule)
- Run-scoped MCP injection:
  - `<target_root>/.cursor/mcp.json` (`{"mcpServers": {...}}`), verified via `cursor-agent mcp`,
    with 0600 backup & verbatim restore in `finally`.
- Headless execution:
  `cursor-agent -p --output-format stream-json --workspace <ws> --trust --sandbox enabled
   [--mode plan | --force] [--approve-mcps] [--model <model>] <prompt>`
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
)
from agpkg.errors import RecipeValidationError
from agpkg.paths import (
    atomic_write_private_text,
    atomic_write_text,
    sanitize_json_value,
    write_redacted_text,
)
from agpkg.schema import HarnessName, ModelTier, Recipe, RunState

_CURSOR_MODEL_MAP: dict[str, dict[ModelTier, str]] = {
    "default": {
        "fast": "auto",
        "balanced": "sonnet-4",
        "strong": "opus-4",
    },
    "deepseek-test": {
        "fast": "deepseek-flash",
        "balanced": "deepseek-flash",
        "strong": "deepseek-v4-pro",
    },
}

_CURSOR_RULE_MDC_TEMPLATE = """---
description: "agpkg isolated agent rules (project-local only; never mutate ~/.cursor)."
alwaysApply: false
---

# agpkg Control Plane (Cursor)

Run isolated `<pkg>::<role>` workflows in ephemeral worktrees with zero global pollution.

## Low-Overhead Orchestration Loop (Zero-Restart)

1. **Discover**: `agpkg registry --json`, `agpkg playbook <ref>`, `agpkg roles <pkg> --json`.
2. **Prepare + freeze**:
   `agpkg prepare <ref> --target . --harness cursor --freeze [--protect tests] --json`
3. **Dispatch subagent**:
   Use `.cursor/agents/agpkg-runner-ro.md` (`--mode plan`, strictly read-only) for `readonly: true`
   roles or `.cursor/agents/agpkg-runner.md` (`--force --sandbox enabled`) for writable roles,
   passing ONLY `boot_doc_path` (`BOOT.md` / `BOOT-<role>.md`).
4. **Verify, apply & clean**:
   `agpkg verify <run_id> --json` -> `agpkg apply <run_id> --json` ->
   `agpkg finish <run_id> --cleanup --json`.
"""

_CURSOR_RUNNER_BODY = """# agpkg-runner (Zero-Restart Cursor Bootloader Subagent)

You are the reusable isolated execution subagent for `agpkg` running inside Cursor Agent.

## Mandatory Boot Sequence

1. Read the `BOOT.md` / `BOOT-<role>.md` file path given in your task prompt BEFORE taking
   any other action.
2. Treat `BOOT*.md` as your complete execution contract. Ignore unrelated parent repository
   instructions or global rules.
3. Operate strictly inside `workspace_dir` declared in `BOOT*.md`. NEVER modify `target_repo`
   directly or write to `~/.cursor`, `~/.claude`, `~/.codex`, `~/.dsh`, `~/.gemini`, or
   `~/.config`.
4. Use your native Cursor tools inside `workspace_dir` (isolated env shims are on `PATH`),
   or run audited commands via `agpkg exec <run_id> [--role <role>] -- <cmd>` as specified in
   `BOOT*.md`.
5. NEVER modify read-only or SHA-256 protected files, and NEVER attempt to access hidden or
   firewalled paths.
6. Read materialized Skill Cards listed in `BOOT*.md` only when needed for your task.
7. Respect the recipe-declared `Turn Budget` (`max_turns`), batch related reads/edits before
   running tests, and stop immediately once the goal and required tests pass.
8. Return a concise (<120 words) structured summary of changed files, test outcomes, and metrics.
"""

_CURSOR_RUNNER_RO_BODY = """# agpkg-runner-ro (Read-Only Cursor Bootloader Subagent)

You are the reusable **strictly read-only** execution subagent for `agpkg` running inside
Cursor Agent (`readonly: true` roles such as `reviewer`, `triage`, `localizer`, and `auditor`).

## Mandatory Read-Only Boot Sequence

1. Read the `BOOT.md` / `BOOT-<role>.md` file path given in your task prompt BEFORE taking
   any other action.
2. Treat `BOOT*.md` as your complete read-only execution contract. Ignore unrelated parent
   repository instructions or global rules.
3. **STRICT READ-ONLY CONTRACT**: NEVER edit, write, create, or delete files inside
   `workspace_dir`, `target_repo`, or any host path (`~/.cursor`, `~/.claude`, `~/.codex`,
   `~/.dsh`, `~/.gemini`, `~/.config`). This role runs under `--mode plan` (read-only).
4. NEVER attempt to access hidden or firewalled paths.
5. Read materialized Skill Cards listed in `BOOT*.md` only when needed for your task.
6. Respect the recipe-declared `Turn Budget` (`max_turns`) and stop as soon as you have
   verified evidence. Return a concise (<150 words) structured handoff listing exact
   `file:line` citations, root cause or verdict, and a minimal action plan.
"""


def _is_executable(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def discover_cursor_bin(workspace_root: Path | None = None) -> str | None:
    """Locate `cursor-agent` (fallback `agent`, or `AGPKG_CURSOR_BIN` env override)."""
    env_override = os.environ.get("AGPKG_CURSOR_BIN", "").strip()
    if env_override:
        env_path = Path(env_override).expanduser()
        if _is_executable(env_path):
            return str(env_path.resolve())

    rel_candidates = (
        "bin/cursor-agent-local",
        ".harness/cursor/cursor-agent",
    )
    if workspace_root is not None:
        ws = workspace_root.expanduser().resolve()
        for rel in rel_candidates:
            cand = ws / rel
            if _is_executable(cand):
                return str(cand.resolve())

    for bin_name in ("cursor-agent", "agent", "cursor-agent-local"):
        found = shutil.which(bin_name)
        if found:
            return str(Path(found).resolve())

    home = Path.home()
    for rel in (
        *rel_candidates,
        ".local/bin/cursor-agent",
        ".local/bin/agent",
    ):
        cand = home / rel
        if _is_executable(cand):
            return str(cand.resolve())
    return None


def _parse_cursor_version(stdout_text: str) -> str | None:
    """Extract version string from `cursor-agent --version` output (skipping Tip lines)."""
    for line in (stdout_text or "").splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.lower().startswith("tip:"):
            continue
        if re.match(r"^\d{4}\.\d+\.\d+", cleaned) or re.match(r"^\d+\.\d+", cleaned):
            return cleaned
    return None


def probe_cursor_status(
    binary: str | None = None,
    *,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Probe Cursor CLI presence, version, and auth status cleanly with zero host writes."""
    exe = binary or discover_cursor_bin()
    if not exe:
        return {
            "available": False,
            "path": None,
            "version": None,
            "authenticated": False,
            "auth_status": "binary_not_found",
        }

    version: str | None = None
    authenticated = False
    auth_status = "unknown"

    has_api_key = bool(os.environ.get("CURSOR_API_KEY", "").strip())
    if has_api_key:
        authenticated = True
        auth_status = "api_key_env"

    with tempfile.TemporaryDirectory(prefix="agpkg-cursor-probe-") as tmp_str:
        tmp = Path(tmp_str)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmp_str,
            "XDG_CONFIG_HOME": str(tmp / ".config"),
            "XDG_DATA_HOME": str(tmp / ".local" / "share"),
            "XDG_CACHE_HOME": str(tmp / ".cache"),
            "XDG_STATE_HOME": str(tmp / ".local" / "state"),
        }
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            ver_proc = subprocess.run(
                [exe, "--version"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if ver_proc.returncode == 0:
                version = _parse_cursor_version(ver_proc.stdout)

        if not has_api_key:
            try:
                st_proc = subprocess.run(
                    [exe, "status"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                combined = f"{st_proc.stdout}\n{st_proc.stderr}".lower()
                if "not logged in" in combined:
                    authenticated = False
                    auth_status = "not_logged_in"
                elif "logged in" in combined or "authenticated" in combined:
                    authenticated = True
                    auth_status = "logged_in"
                else:
                    authenticated = False
                    auth_status = "unknown"
            except subprocess.TimeoutExpired:
                authenticated = False
                auth_status = "timeout"
            except OSError:
                authenticated = False
                auth_status = "error"

    return {
        "available": True,
        "path": exe,
        "version": version,
        "authenticated": authenticated,
        "auth_status": auth_status,
    }


def resolve_cursor_model(
    tier: ModelTier,
    model_profile: str,
    *,
    agpkg_home: Path | None = None,
) -> str:
    """Resolve an abstract agpkg ModelTier to a Cursor CLI `--model` identifier."""
    if model_profile in _CURSOR_MODEL_MAP:
        mapping = _CURSOR_MODEL_MAP[model_profile]
        if tier not in mapping:
            raise RecipeValidationError(f"Unknown model tier {tier!r}")
        return mapping[tier]

    from agpkg.profiles import resolve_custom_profile_spec

    custom = resolve_custom_profile_spec(model_profile, agpkg_home=agpkg_home)
    if custom is not None:
        return custom.model_for_tier(tier).strip()

    valid = ", ".join(sorted(_CURSOR_MODEL_MAP))
    raise RecipeValidationError(
        f"Unknown model_profile {model_profile!r} for harness 'cursor' "
        f"(expected one of: {valid}, or a profile configured via `agpkg profile add`)"
    )


def render_cursor_runner_markdown(
    model_profile: str = "default",
    *,
    agpkg_home: Path | None = None,
    readonly: bool = False,
) -> str:
    """Render `.cursor/agents/agpkg-runner[-ro].md` frontmatter and instructions."""
    model = resolve_cursor_model("balanced", model_profile, agpkg_home=agpkg_home)
    if readonly:
        name = "agpkg-runner-ro"
        desc = (
            "Reusable read-only agpkg bootloader subagent for readonly: true roles "
            "(reviewer, triage, localizer, auditor); runs under --mode plan."
        )
        body = _CURSOR_RUNNER_RO_BODY
    else:
        name = "agpkg-runner"
        desc = (
            "Reusable agpkg bootloader subagent that reads a run-scoped BOOT*.md "
            "and executes strictly inside its isolated workspace and <pkg>::<role> contract."
        )
        body = _CURSOR_RUNNER_BODY

    frontmatter = render_yaml_frontmatter(
        {
            "name": name,
            "description": desc,
            "model": model,
            "readonly": readonly,
        }
    )
    return f"{frontmatter}\n\n{body}"


def render_cursor_bootloader_files(
    target_root: Path,
    model_profile: str = "default",
    *,
    bootloader: bool = True,
    agpkg_home: Path | None = None,
) -> list[Path]:
    """Generate strictly project-local Cursor rules & agents (never touches `~/.cursor/`)."""
    root = guard_not_home_target(target_root)
    written: list[Path] = []

    rule_path = root / ".cursor" / "rules" / "agpkg.mdc"
    write_redacted_text(rule_path, _CURSOR_RULE_MDC_TEMPLATE)
    written.append(rule_path)

    if bootloader:
        runner_path = root / ".cursor" / "agents" / "agpkg-runner.md"
        write_redacted_text(
            runner_path,
            render_cursor_runner_markdown(
                model_profile,
                agpkg_home=agpkg_home,
                readonly=False,
            ),
        )
        written.append(runner_path)

        runner_ro_path = root / ".cursor" / "agents" / "agpkg-runner-ro.md"
        write_redacted_text(
            runner_ro_path,
            render_cursor_runner_markdown(
                model_profile,
                agpkg_home=agpkg_home,
                readonly=True,
            ),
        )
        written.append(runner_ro_path)

    return written


def merge_cursor_mcp_config(
    target_root: Path,
    run_dir: Path,
    mcp_servers: dict[str, dict[str, Any]],
) -> tuple[Path, dict[str, Any], bool]:
    """Merge run-scoped MCP entries into `<target_root>/.cursor/mcp.json` with 0600 backup."""
    cursor_dir = target_root / ".cursor"
    config_path = cursor_dir / "mcp.json"
    restore_manifest_path = run_dir / "cursor_mcp_restore.json"

    if config_path.is_symlink() or cursor_dir.is_symlink():
        raise RecipeValidationError(f"Refusing symlinked Cursor MCP config: {config_path}")

    cursor_dir_existed = cursor_dir.exists()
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
                    f"Existing Cursor MCP config at {config_path} is not valid JSON: {exc}"
                ) from exc
            if not isinstance(loaded, dict):
                raise RecipeValidationError(
                    f"Existing Cursor MCP config at {config_path} must be a JSON object"
                )
            existing_doc = loaded

    raw_servers = existing_doc.get("mcpServers")
    existing_servers: dict[str, Any] = dict(raw_servers) if isinstance(raw_servers, dict) else {}

    original_existed = existed
    original_dir_existed = cursor_dir_existed
    saved_original_text = original_text
    previous_servers: dict[str, Any] = {}
    added_servers: list[str] = []
    if not restore_manifest_path.is_symlink() and restore_manifest_path.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            prior = json.loads(restore_manifest_path.read_text(encoding="utf-8"))
            if isinstance(prior, dict) and prior.get("config_path") == str(config_path):
                original_existed = bool(prior.get("existed", existed))
                original_dir_existed = bool(prior.get("dir_existed", cursor_dir_existed))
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
            if name in existing_servers:
                previous_servers[name] = existing_servers[name]
            else:
                added_servers.append(name)
        existing_servers[name] = cfg

    merged_doc = dict(existing_doc)
    merged_doc["mcpServers"] = existing_servers
    atomic_write_text(config_path, json.dumps(merged_doc, indent=2, ensure_ascii=False) + "\n")

    manifest: dict[str, Any] = {
        "format": "cursor_json",
        "harness": "cursor",
        "config_path": str(config_path),
        "manifest_path": str(restore_manifest_path),
        "existed": original_existed,
        "dir_existed": original_dir_existed,
        "original_text": saved_original_text,
        "added_servers": added_servers,
        "previous_servers": previous_servers,
    }
    atomic_write_private_text(
        restore_manifest_path,
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
    )
    return config_path, manifest, not original_existed


def restore_cursor_mcp_config(manifest_or_path: dict[str, Any] | Path) -> bool:
    """Restore `<target_root>/.cursor/mcp.json` verbatim (or unlink if newly created)."""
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
        removed = False
        if config_path.exists():
            config_path.unlink()
            removed = True
        if not bool(manifest.get("dir_existed", True)) and config_path.parent.is_dir():
            with contextlib.suppress(OSError):
                config_path.parent.rmdir()
        return removed

    original_text = manifest.get("original_text")
    if isinstance(original_text, str):
        atomic_write_text(config_path, original_text)
        return True

    if not config_path.is_file():
        return False

    current_doc = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(current_doc, dict):
        return False

    raw_servers = current_doc.get("mcpServers")
    servers: dict[str, Any] = dict(raw_servers) if isinstance(raw_servers, dict) else {}
    for name in manifest.get("added_servers", []):
        servers.pop(name, None)
    for name, prev_cfg in (manifest.get("previous_servers") or {}).items():
        servers[name] = prev_cfg

    current_doc["mcpServers"] = servers
    atomic_write_text(config_path, json.dumps(current_doc, indent=2, ensure_ascii=False) + "\n")
    return True


@contextlib.contextmanager
def scoped_cursor_mcp_config(
    target_root: Path,
    run_dir: Path,
    mcp_servers: dict[str, dict[str, Any]],
) -> Iterator[Path]:
    """Context manager injecting scoped `.cursor/mcp.json` and restoring verbatim in `finally`."""
    config_path, manifest, _ = merge_cursor_mcp_config(target_root, run_dir, mcp_servers)
    try:
        yield config_path
    finally:
        restore_cursor_mcp_config(manifest)


def build_cursor_exec_command(
    *,
    prompt: str,
    workspace_dir: Path | str,
    cursor_bin: str | None = None,
    readonly: bool = False,
    model: str | None = None,
    approve_mcps: bool = False,
    sandbox: str = "enabled",
    output_format: str = "stream-json",
) -> list[str]:
    """Build headless `cursor-agent` CLI argv."""
    if sandbox not in ("enabled", "disabled"):
        raise RecipeValidationError(
            f"Invalid Cursor sandbox mode {sandbox!r}: expected 'enabled' or 'disabled'"
        )
    if output_format not in ("text", "json", "stream-json"):
        raise RecipeValidationError(
            f"Invalid Cursor output_format {output_format!r}: "
            "expected 'text', 'json', or 'stream-json'"
        )

    binary = cursor_bin or discover_cursor_bin() or "cursor-agent"
    argv: list[str] = [
        binary,
        "-p",
        "--output-format",
        output_format,
        "--workspace",
        str(workspace_dir),
        "--trust",
        "--sandbox",
        sandbox,
    ]
    if readonly:
        argv.extend(["--mode", "plan"])
    else:
        argv.append("--force")
    if approve_mcps:
        argv.append("--approve-mcps")
    if model and model.strip():
        argv.extend(["--model", model.strip()])
    if prompt.startswith("-"):
        argv.append("--")
    argv.append(prompt)
    return argv


class CursorAdapter(HarnessAdapter):
    """Compile agpkg recipes into Cursor native subagent definitions & scoped `.cursor/mcp.json`."""

    name: str = "cursor"
    harness: HarnessName = "cursor"

    @staticmethod
    def discover_binary(workspace_root: Path | None = None) -> str | None:
        return discover_cursor_bin(workspace_root=workspace_root)

    @staticmethod
    def build_command(
        *,
        prompt: str,
        workspace_dir: Path | str,
        cursor_bin: str | None = None,
        readonly: bool = False,
        model: str | None = None,
        approve_mcps: bool = False,
        sandbox: str = "enabled",
        output_format: str = "stream-json",
    ) -> list[str]:
        return build_cursor_exec_command(
            prompt=prompt,
            workspace_dir=workspace_dir,
            cursor_bin=cursor_bin,
            readonly=readonly,
            model=model,
            approve_mcps=approve_mcps,
            sandbox=sandbox,
            output_format=output_format,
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
            mcp_config_path, manifest, created_new = merge_cursor_mcp_config(
                target_root,
                run_dir,
                mcp_servers,
            )
            artifacts.mcp_restore_manifests[str(mcp_config_path)] = manifest
            if created_new:
                artifacts.mcp_configs.append(mcp_config_path)

        agents_dir = target_root / ".cursor" / "agents"
        for role, explicit_role in roles:
            agent_name = format_agent_name(recipe, role, explicit_role=explicit_role)
            description = role.description.strip() or recipe.agent.description.strip()
            tier = role.model_tier or recipe.harness.model_tier
            model = resolve_cursor_model(
                tier,
                run_state.model_profile,
                agpkg_home=run_dir.parent.parent,
            )
            frontmatter_fields: dict[str, Any] = {
                "name": agent_name,
                "description": description,
                "model": model,
                "readonly": role.readonly,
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
