"""Zero-friction 1-prompt quickstart, harness auto-detection, and onboarding templates."""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agpkg.errors import RecipeValidationError
from agpkg.paths import get_agpkg_home, get_flow_workspace_dir

if TYPE_CHECKING:
    from agpkg.schema import HarnessName

ALL_HARNESSES: tuple[HarnessName, ...] = ("claude", "agy", "codex", "dsh", "opencode", "cursor")

_HARNESS_PROBES: dict[HarnessName, dict[str, Any]] = {
    "claude": {
        "path_bins": ("claude", "claude-local"),
        "rel_bins": (
            "bin/claude-local",
            ".harness/claude-code/node_modules/.bin/claude",
        ),
        "bootloader_marker": ".claude/agents/agpkg-runner.md",
    },
    "agy": {
        "path_bins": ("agy", "agy-local"),
        "rel_bins": (
            "bin/agy-local",
            ".harness/agy-bin/agy",
        ),
        "bootloader_marker": ".agents/agents/agpkg-runner/agent.md",
    },
    "codex": {
        "path_bins": ("codex", "codex-local"),
        "rel_bins": (
            "bin/codex-local",
            ".harness/codex/node_modules/.bin/codex",
        ),
        "bootloader_marker": ".codex/agents/agpkg-runner.toml",
    },
    "dsh": {
        "path_bins": ("dsh", "dsh-local"),
        "rel_bins": (
            "bin/dsh-local",
            ".harness/dsh/node_modules/.bin/dsh",
        ),
        "bootloader_marker": ".dsh/agpkg-runner.yml",
    },
    "opencode": {
        "env_override": "AGPKG_OPENCODE_BIN",
        "path_bins": ("opencode", "opencode-local"),
        "rel_bins": (
            "bin/opencode-local",
            ".harness/opencode/node_modules/.bin/opencode",
            ".opencode/bin/opencode",
        ),
        "bootloader_marker": ".opencode/agents/agpkg-runner.md",
    },
    "cursor": {
        "env_override": "AGPKG_CURSOR_BIN",
        "path_bins": ("cursor-agent", "agent", "cursor-agent-local"),
        "rel_bins": (
            "bin/cursor-agent-local",
            ".harness/cursor/cursor-agent",
            ".local/bin/cursor-agent",
            ".local/bin/agent",
        ),
        "bootloader_marker": ".cursor/agents/agpkg-runner.md",
    },
}


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _probe_single_harness(
    harness: HarnessName,
    *,
    workspace_root: Path | None,
    home_dir: Path,
) -> dict[str, Any]:
    spec = _HARNESS_PROBES[harness]
    checked: list[str] = []
    seen_checked: set[str] = set()
    found_binary: str | None = None

    def _check_path(candidate: Path) -> None:
        nonlocal found_binary
        cand_str = str(candidate)
        if cand_str in seen_checked:
            return
        seen_checked.add(cand_str)
        checked.append(cand_str)
        if found_binary is None and _is_executable_file(candidate):
            found_binary = str(candidate.resolve())

    # 0. Explicit env override (e.g., AGPKG_OPENCODE_BIN / AGPKG_CURSOR_BIN)
    env_var = spec.get("env_override")
    if env_var:
        env_val = os.environ.get(str(env_var), "").strip()
        if env_val:
            _check_path(Path(env_val).expanduser())

    # 1. Workspace-local wrappers (e.g., <workspace>/bin/<harness>-local or .harness/...)
    if workspace_root is not None:
        for rel in spec["rel_bins"]:
            _check_path(workspace_root / rel)

    # 2. PATH binaries (e.g., claude, agy, codex, dsh, codex-local, dsh-local)
    for bin_name in spec["path_bins"]:
        if bin_name not in seen_checked:
            seen_checked.add(bin_name)
            checked.append(bin_name)
        if found_binary is None:
            resolved = shutil.which(bin_name)
            if resolved:
                found_binary = str(Path(resolved).resolve())

    # 3. User-local ~/bin/<harness>-local and ~/.harness/... (read-only stat; never mutates host)
    for rel in spec["rel_bins"]:
        _check_path(home_dir / rel)

    bootloader_installed = False
    if workspace_root is not None:
        marker = workspace_root / spec["bootloader_marker"]
        bootloader_installed = marker.is_file()

    return {
        "harness": harness,
        "available": found_binary is not None,
        "binary": found_binary,
        "candidates_checked": checked,
        "bootloader_installed": bootloader_installed,
    }


def detect_installed_harnesses(
    workspace_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Probe claude, agy, codex, and dsh binaries read-only without touching host global dirs."""
    ws = workspace_root.resolve() if workspace_root is not None else None
    home_dir = Path.home()
    return {
        harness: _probe_single_harness(harness, workspace_root=ws, home_dir=home_dir)
        for harness in ALL_HARNESSES
    }


def _normalize_harnesses(harnesses: Sequence[str]) -> list[HarnessName]:
    normalized: list[HarnessName] = []
    seen: set[str] = set()
    for raw in harnesses:
        item = raw.strip().lower()
        if item not in ALL_HARNESSES:
            valid = ", ".join(ALL_HARNESSES)
            raise RecipeValidationError(
                f"Unsupported harness {raw!r}: expected one of {valid}"
            )
        if item not in seen:
            seen.add(item)
            normalized.append(item)  # type: ignore[arg-type]
    if not normalized:
        raise RecipeValidationError("At least one harness must be specified")
    return normalized


def build_one_prompt_templates(
    target_dir: str | Path,
    harnesses: Sequence[str] | None = None,
    recipes: Sequence[str] | None = None,
) -> dict[str, str]:
    """Generate copy-pasteable 1-Prompt Setup & Dispatch templates for supported harnesses."""
    target_str = str(Path(target_dir))
    selected = _normalize_harnesses(harnesses) if harnesses is not None else list(ALL_HARNESSES)
    sample_recipes = list(recipes) if recipes else [
        "trailofbits-skills::auditor",
        "nanolize::discover",
        "optimize::local::researchboost::asm-opt@optimizer",
    ]
    sample_inline = ", ".join(f"`{r}`" for r in sample_recipes[:4])
    derivative_example = "optimize::local::researchboost::asm-opt@optimizer"
    role_example = "trailofbits-skills::auditor"

    templates: dict[str, str] = {
        "universal": (
            f"Use `agpkg` inside `{target_str}` (project-local only; never touch `~/.claude`, "
            f"`~/.gemini`, `~/.codex`, or `~/.dsh`):\n"
            f"1. Initialize: `agpkg init --target {target_str} --harness {','.join(selected)} "
            f"--bootloader --json`.\n"
            f"2. Discover workflows (`agpkg registry --json`, e.g. {sample_inline}) and read "
            f"the chosen workflow's playbook (`agpkg playbook <workflow>`, e.g. `{role_example}` "
            f"or `{derivative_example}`).\n"
            f"3. Flexibly orchestrate its native `<pkg>::<role>` subagents: `agpkg prepare <ref> "
            f"--target {target_str} [--run-id <run_id>] --json` -> spawn `agpkg-runner-ro` "
            f"(for `readonly: true` roles) or `agpkg-runner` (for writable roles) with ONLY "
            f"`boot_doc_path` -> optional `agpkg freeze <run_id> --json` -> `agpkg verify "
            f"<run_id> --json` -> `agpkg finish <run_id> --cleanup --json`."
        ),
    }

    per_harness: dict[HarnessName, str] = {
        "claude": (
            f"Initialize `agpkg` project-locally in `{target_str}` (never touch `~/.claude`): "
            f"run `agpkg init --target {target_str} --harness claude --bootloader --json`, list "
            f"workflows (`agpkg registry --json`), and read `agpkg playbook <workflow>` (e.g. "
            f"`{role_example}` or `{derivative_example}`). Autonomously orchestrate the workflow's "
            f"roles via `agpkg prepare <ref> --target {target_str} [--run-id <run_id>] --json` "
            f"and native `Agent` (`agpkg-runner-ro` for `readonly: true` roles, `agpkg-runner` "
            f"for writable roles, falling back to `general-purpose` on turn 1 if freshly created) "
            f"passing ONLY `boot_doc_path`, with optional `agpkg freeze`, then "
            f"`agpkg verify <run_id> --json` and `agpkg finish <run_id> --cleanup --json`."
        ),
        "agy": (
            f"Initialize `agpkg` project-locally in `{target_str}` (never touch `~/.gemini`): "
            f"run `agpkg init --target {target_str} --harness agy --bootloader --json`, list "
            f"workflows (`agpkg registry --json`), and read `agpkg playbook <workflow>` (e.g. "
            f"`{role_example}` or `{derivative_example}`). Autonomously orchestrate the workflow's "
            f"roles via `agpkg prepare <ref> --target {target_str} [--run-id <run_id>] --json` "
            f"and `invoke_subagent` (`agpkg-runner-ro` for `readonly: true` roles, `agpkg-runner` "
            f"for writable roles) passing ONLY `boot_doc_path`, with optional `agpkg freeze`, "
            f"then `agpkg verify <run_id> --json` and `agpkg finish <run_id> --cleanup --json`."
        ),
        "codex": (
            f"Initialize `agpkg` project-locally in `{target_str}` (never touch `~/.codex`; "
            f"note: Codex `workspace-write` mounts `.codex/` and `.git/` read-only, so run "
            f"`agpkg init`/`agpkg prepare` in your shell while native Codex subagent permissions "
            f"and host-side SHA-256 `agpkg verify` protect your repository): "
            f"run `agpkg init --target {target_str} --harness codex --bootloader --json`, list "
            f"workflows (`agpkg registry --json`), and read `agpkg playbook <workflow>` (e.g. "
            f"`{role_example}` or `{derivative_example}`). Autonomously orchestrate roles via "
            f"`agpkg prepare <ref> --target {target_str} [--run-id <run_id>] --json`: for "
            f"writable roles spawn `.codex/agents/agpkg-runner.toml` (`shell_tool = true`) "
            f"passing `boot_doc_path` cleanly; for `readonly: true` roles spawn "
            f"`.codex/agents/agpkg-runner-ro.toml` (`shell_tool = false`, no standalone "
            f"`read_file`) by reading `BOOT-<role>.md` and target file excerpts yourself and "
            f"inlining them into the `spawn_agent` message (front Chat Completions providers "
            f"with `agpkg bridge responses`), optional `agpkg freeze`, then "
            f"`agpkg verify <run_id> --json` and `agpkg finish <run_id> --cleanup --json`."
        ),
        "dsh": (
            f"Initialize `agpkg` project-locally in `{target_str}` (never touch `~/.dsh`): "
            f"run `agpkg init --target {target_str} --harness dsh --bootloader --json`, list "
            f"workflows (`agpkg registry --json`), and read `agpkg playbook <workflow>` (e.g. "
            f"`{role_example}` or `{derivative_example}`). Autonomously orchestrate roles via "
            f"`agpkg prepare <ref> --target {target_str} [--run-id <run_id>] --json` and "
            f"`dsh headless --patch {target_str}/.dsh/agpkg-runner.yml ...` (preset "
            f"`agpkg-runner-ro` for `readonly: true` roles, `agpkg-runner` for writable roles) "
            f"passing ONLY `boot_doc_path`, optional `agpkg freeze`, then "
            f"`agpkg verify <run_id> --json` and `agpkg finish <run_id> --cleanup --json`."
        ),
        "opencode": (
            f"Initialize `agpkg` project-locally in `{target_str}` (never touch "
            f"`~/.config/opencode`): run `agpkg init --target {target_str} --harness opencode "
            f"--bootloader --json`, list workflows (`agpkg registry --json`), and read "
            f"`agpkg playbook <workflow>` (e.g. `{role_example}` or `{derivative_example}`). "
            f"Autonomously orchestrate roles via `agpkg prepare <ref> --target {target_str} "
            f"--harness opencode [--run-id <run_id>] --json` and `opencode run --dir <ws> "
            f"--agent agpkg-runner-ro|agpkg-runner --format json --auto --pure` (`agpkg-runner-ro` "
            f"for `readonly: true` roles, `agpkg-runner` for writable roles) passing ONLY "
            f"`boot_doc_path`, optional `agpkg freeze`, then `agpkg verify <run_id> --json` and "
            f"`agpkg finish <run_id> --cleanup --json`."
        ),
        "cursor": (
            f"Initialize `agpkg` project-locally in `{target_str}` (never touch `~/.cursor`): "
            f"run `agpkg init --target {target_str} --harness cursor --bootloader --json`, list "
            f"workflows (`agpkg registry --json`), and read `agpkg playbook <workflow>` (e.g. "
            f"`{role_example}` or `{derivative_example}`). Autonomously orchestrate roles via "
            f"`agpkg prepare <ref> --target {target_str} --harness cursor [--run-id <run_id>] "
            f"--json` and `cursor-agent -p --output-format stream-json --workspace <ws> --trust "
            f"--sandbox enabled` (`agpkg-runner-ro` / `--mode plan` for `readonly: true` roles, "
            f"`agpkg-runner` / `--force` for writable roles) passing ONLY `boot_doc_path`, "
            f"optional `agpkg freeze`, then `agpkg verify <run_id> --json` and "
            f"`agpkg finish <run_id> --cleanup --json`."
        ),
    }

    for harness in selected:
        templates[harness] = per_harness[harness]
    return templates


def run_quickstart(
    target_root: Path,
    *,
    harnesses: Sequence[HarnessName] | None = None,
    model_profile: str = "default",
    bootloader: bool = True,
    agpkg_home: Path | None = None,
    recipes_dir: Path | None = None,
    all_harnesses: bool = False,
) -> dict[str, Any]:
    """Initialize project-local agpkg harness entrypoints and return 1-prompt onboarding info."""
    from agpkg.adapters.base import guard_not_home_target
    from agpkg.bootloader import init_harness
    from agpkg.flow.workspace import init_flow_workspace
    from agpkg.lineage import list_registry

    root = guard_not_home_target(Path(target_root))
    root.mkdir(parents=True, exist_ok=True)

    resolved_home = Path(agpkg_home).resolve() if agpkg_home is not None else get_agpkg_home()
    detected = detect_installed_harnesses(workspace_root=root)

    if harnesses is not None:
        selected = _normalize_harnesses(harnesses)
    elif all_harnesses:
        selected = list(ALL_HARNESSES)
    else:
        auto = [h for h in ALL_HARNESSES if detected[h]["available"]]
        selected = auto if auto else ["claude"]

    generated_files = init_harness(
        root,
        selected,
        bootloader=bootloader,
        model_profile=model_profile,
        agpkg_home=resolved_home,
    )

    registry = list_registry(recipes_dir=recipes_dir, agpkg_home=resolved_home)
    flow_workspace = init_flow_workspace(
        get_flow_workspace_dir(root),
        recipes_dir=recipes_dir,
        agpkg_home=resolved_home,
        registry=registry,
    )
    recipe_coords = [entry.coord for entry in registry]
    prompts = build_one_prompt_templates(
        root,
        harnesses=selected,
        recipes=recipe_coords[:4] if recipe_coords else None,
    )

    return {
        "ok": True,
        "target_root": str(root),
        "agpkg_home": str(resolved_home),
        "model_profile": model_profile,
        "bootloader": bootloader,
        "detected_harnesses": detected,
        "selected_harnesses": list(selected),
        "generated_files": generated_files,
        "flow_workspace": flow_workspace,
        "available_recipes_count": len(registry),
        "available_recipes": recipe_coords,
        "one_prompt_templates": prompts,
    }
