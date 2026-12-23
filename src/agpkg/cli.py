"""Control-plane CLI entrypoint for agpkg."""

from __future__ import annotations

import contextlib
import importlib
import inspect
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path
from typing import Annotated, Any, Literal

import typer

from agpkg import __version__
from agpkg.errors import AgpkgError, RecipeValidationError, RunStateError
from agpkg.paths import (
    atomic_write_text,
    dedupe_preserve_order,
    get_agpkg_home,
    get_flow_workspace_dir,
    run_dir_for,
    sanitize_json_value,
    validate_run_id,
    write_redacted_text,
)
from agpkg.redaction import redact_secrets

HarnessName = Literal["claude", "agy", "codex", "dsh", "opencode"]
ProviderKind = Literal[
    "anthropic",
    "openai",
    "deepseek",
    "gemini",
    "openai-compatible",
    "ollama",
]
ALL_HARNESSES: tuple[HarnessName, ...] = ("claude", "agy", "codex", "dsh", "opencode")
VALID_SANDBOX_MODES: frozenset[str] = frozenset({"native", "none"})


_LAZY_CALLABLE_IDS: set[int] = set()


def _lazy_callable(module_name: str, attr_name: str) -> Any:
    """Defer heavy module imports until a CLI command actually invokes them.

    Preserves ``monkeypatch.setattr("agpkg.cli.<name>", fake)`` because the proxy
    already lives in ``globals()[attr_name]``.
    """

    def _wrapper(*args: Any, **kwargs: Any) -> Any:
        fn = getattr(importlib.import_module(module_name), attr_name)
        globals()[attr_name] = fn
        return fn(*args, **kwargs)

    _wrapper.__name__ = attr_name
    _LAZY_CALLABLE_IDS.add(id(_wrapper))
    return _wrapper


get_adapter = _lazy_callable("agpkg.adapters", "get_adapter")
guard_not_home_target = _lazy_callable("agpkg.adapters.base", "guard_not_home_target")
init_harness = _lazy_callable("agpkg.bootloader", "init_harness")
render_boot_md = _lazy_callable("agpkg.bootloader", "render_boot_md")
resolve_role_max_turns = _lazy_callable("agpkg.bootloader", "resolve_role_max_turns")
run_gemini_bridge = _lazy_callable("agpkg.bridges.gemini_proxy", "run_gemini_bridge")
run_responses_bridge = _lazy_callable("agpkg.bridges.responses_proxy", "run_responses_bridge")
create_env = _lazy_callable("agpkg.env_manager", "create_env")
inspect_env = _lazy_callable("agpkg.env_manager", "inspect_env")
install_package = _lazy_callable("agpkg.env_manager", "install_package")
list_envs = _lazy_callable("agpkg.env_manager", "list_envs")
remove_env = _lazy_callable("agpkg.env_manager", "remove_env")
resolve_recipe_env_paths = _lazy_callable("agpkg.env_manager", "resolve_recipe_env_paths")
compile_flow_for_harness = _lazy_callable("agpkg.flow.compiler", "compile_flow_for_harness")
compile_flow_html = _lazy_callable("agpkg.flow.html_compiler", "compile_flow_html")
decompile_flow_html = _lazy_callable("agpkg.flow.html_compiler", "decompile_flow_html")
detect_flow_cycles = _lazy_callable("agpkg.flow.parser", "detect_flow_cycles")
format_flow_md = _lazy_callable("agpkg.flow.parser", "format_flow_md")
load_flow_md = _lazy_callable("agpkg.flow.parser", "load_flow_md")
execute_flow = _lazy_callable("agpkg.flow.runtime", "execute_flow")
sync_flow_workspace = _lazy_callable("agpkg.flow.workspace", "sync_flow_workspace")
check_derivative_drift = _lazy_callable("agpkg.lineage", "check_derivative_drift")
derive_recipe = _lazy_callable("agpkg.lineage", "derive_recipe")
get_lineage_tree = _lazy_callable("agpkg.lineage", "get_lineage_tree")
list_registry = _lazy_callable("agpkg.lineage", "list_registry")
load_workflow_playbook = _lazy_callable("agpkg.lineage", "load_workflow_playbook")
rebase_derivative = _lazy_callable("agpkg.lineage", "rebase_derivative")
execute_agent_run = _lazy_callable("agpkg.orchestrator", "execute_agent_run")
add_profile = _lazy_callable("agpkg.profiles", "add_profile")
check_profile = _lazy_callable("agpkg.profiles", "check_profile")
get_active_profile_name = _lazy_callable("agpkg.profiles", "get_active_profile_name")
list_profiles = _lazy_callable("agpkg.profiles", "list_profiles")
remove_profile = _lazy_callable("agpkg.profiles", "remove_profile")
use_profile = _lazy_callable("agpkg.profiles", "use_profile")
export_env_manifest = _lazy_callable("agpkg.project", "export_env_manifest")
init_project_manifest = _lazy_callable("agpkg.project", "init_project_manifest")
project_status = _lazy_callable("agpkg.project", "project_status")
render_env_activate_script = _lazy_callable("agpkg.project", "render_env_activate_script")
render_env_deactivate_script = _lazy_callable("agpkg.project", "render_env_deactivate_script")
sync_project = _lazy_callable("agpkg.project", "sync_project")
probe_opencode_version = _lazy_callable("agpkg.adapters.opencode", "probe_opencode_version")
detect_installed_harnesses = _lazy_callable("agpkg.quickstart", "detect_installed_harnesses")
run_quickstart = _lazy_callable("agpkg.quickstart", "run_quickstart")
scaffold_recipe = _lazy_callable("agpkg.recipe_authoring", "scaffold_recipe")
validate_recipe_dir = _lazy_callable("agpkg.recipe_authoring", "validate_recipe_dir")
install_recipe = _lazy_callable("agpkg.recipe_store", "install_recipe")
list_installed_recipes = _lazy_callable("agpkg.recipe_store", "list_installed_recipes")
remove_installed_recipe = _lazy_callable("agpkg.recipe_store", "remove_installed_recipe")
apply_run_patch = _lazy_callable("agpkg.runner", "apply_run_patch")
create_run = _lazy_callable("agpkg.runner", "create_run")
dispatch_freeze_run = _lazy_callable("agpkg.runner", "dispatch_freeze_run")
dispatch_verify_run = _lazy_callable("agpkg.runner", "dispatch_verify_run")
exec_in_run = _lazy_callable("agpkg.runner", "exec_in_run")
finish_run = _lazy_callable("agpkg.runner", "finish_run")
inspect_run = _lazy_callable("agpkg.runner", "inspect_run")
load_run_state = _lazy_callable("agpkg.runner", "load_run_state")
maybe_cleanup_run_assets = _lazy_callable("agpkg.runner", "maybe_cleanup_run_assets")
maybe_provision_run_assets = _lazy_callable("agpkg.runner", "maybe_provision_run_assets")
save_run_state = _lazy_callable("agpkg.runner", "save_run_state")
probe_isolation_runtime = _lazy_callable("agpkg.exec_env", "probe_isolation_runtime")
load_recipe = _lazy_callable("agpkg.schema", "load_recipe")
parse_agent_coord = _lazy_callable("agpkg.schema", "parse_agent_coord")
wrap_repository = _lazy_callable("agpkg.wrap", "wrap_repository")
dispatch_subagent = _lazy_callable("agpkg.dispatch", "dispatch_subagent")
auto_isolate_local_harnesses = _lazy_callable(
    "agpkg.harnesses", "auto_isolate_local_harnesses"
)
get_custom_harness = _lazy_callable("agpkg.harnesses", "get_custom_harness")
get_isolated_harness_bin_dir = _lazy_callable(
    "agpkg.harnesses", "get_isolated_harness_bin_dir"
)
get_isolated_harness_dir = _lazy_callable("agpkg.harnesses", "get_isolated_harness_dir")
get_isolated_harness_home_dir = _lazy_callable(
    "agpkg.harnesses", "get_isolated_harness_home_dir"
)
has_likely_raw_secret = _lazy_callable("agpkg.harnesses", "has_likely_raw_secret")
install_all_isolated_harnesses = _lazy_callable(
    "agpkg.harnesses", "install_all_isolated_harnesses"
)
install_isolated_harness = _lazy_callable("agpkg.harnesses", "install_isolated_harness")
list_all_harnesses = _lazy_callable("agpkg.harnesses", "list_all_harnesses")
provision_isolated_harness = _lazy_callable("agpkg.harnesses", "provision_isolated_harness")
register_custom_harness = _lazy_callable("agpkg.harnesses", "register_custom_harness")
remove_custom_harness = _lazy_callable("agpkg.harnesses", "remove_custom_harness")
test_custom_harness = _lazy_callable("agpkg.harnesses", "test_custom_harness")
validate_model_identifier = _lazy_callable("agpkg.harnesses", "validate_model_identifier")
inspect_agpkg_home = _lazy_callable("agpkg.home_sync", "inspect_agpkg_home")
import_agpkg_home = _lazy_callable("agpkg.home_sync", "import_agpkg_home")
cancel_run = _lazy_callable("agpkg.run_control", "cancel_run")
list_runs = _lazy_callable("agpkg.run_control", "list_runs")
read_run_events = _lazy_callable("agpkg.run_control", "read_run_events")

_VALID_RECIPE_TIERS: tuple[str, ...] = ("verified_live", "install_tested", "experimental")

app = typer.Typer(
    name="agpkg",
    help=(
        "Isolated agent environment manager, native 6-harness subagent builder, "
        "worktree isolation, SHA-256 verification, and composable FLOW.md runtime."
    ),
    no_args_is_help=True,
)
env_app = typer.Typer(
    name="env",
    help="Manage isolated agent environments under $AGPKG_HOME.",
    no_args_is_help=True,
)
recipe_app = typer.Typer(
    name="recipe",
    help="Scaffold (new), validate, install (add), list, and remove agent recipes.",
    no_args_is_help=True,
)
bridge_app = typer.Typer(
    name="bridge",
    help="Run local loopback API compatibility bridges.",
    no_args_is_help=True,
)
profile_app = typer.Typer(
    name="profile",
    help="Manage non-secret model & provider routing profiles under $AGPKG_HOME/profiles.json.",
    no_args_is_help=True,
)
project_app = typer.Typer(
    name="project",
    help="Initialize and manage conda-style declarative project manifests (agpkg.project.toml).",
    no_args_is_help=True,
)
flow_app = typer.Typer(
    name="flow",
    help=(
        "Validate, format, render, decompile, compile, sync, "
        "and run composable FLOW.md workflows."
    ),
    no_args_is_help=True,
)
harness_app = typer.Typer(
    name="harness",
    help="List, register, install, isolate, probe, and remove custom or local harnesses.",
    no_args_is_help=True,
)
home_app = typer.Typer(
    name="home",
    help="Inspect and safely import $AGPKG_HOME profiles, isolated harnesses, and envs.",
    no_args_is_help=True,
)
runs_app = typer.Typer(
    name="runs",
    help="List active/historical runs and stream or inspect JSONL events.",
    no_args_is_help=True,
)
_PANEL_CORE = "Core Workflow (Start Here)"
_PANEL_CATALOG = "Catalog & Authoring"
_PANEL_PROJECT = "Project, Profiles & Health"
_PANEL_PRIMITIVES = "Low-Level Subagent Primitives"
_PANEL_OPTIONAL = "Optional Bridges & Tools"

app.add_typer(env_app, name="env", rich_help_panel=_PANEL_CORE)
app.add_typer(flow_app, name="flow", rich_help_panel=_PANEL_CORE)
app.add_typer(runs_app, name="runs", rich_help_panel=_PANEL_CORE)
app.add_typer(recipe_app, name="recipe", rich_help_panel=_PANEL_CATALOG)
app.add_typer(project_app, name="project", rich_help_panel=_PANEL_PROJECT)
app.add_typer(profile_app, name="profile", rich_help_panel=_PANEL_PROJECT)
app.add_typer(harness_app, name="harness", rich_help_panel=_PANEL_PROJECT)
app.add_typer(home_app, name="home", rich_help_panel=_PANEL_PROJECT)
app.add_typer(bridge_app, name="bridge", rich_help_panel=_PANEL_OPTIONAL)


def _emit_json(payload: Any) -> None:
    sanitized = sanitize_json_value(payload)
    typer.echo(json.dumps(sanitized, indent=2, ensure_ascii=False))


def _sanitize_error_text(raw: str) -> str:
    cleaned = re.sub(
        r"\s*\[type=[^\]]*?input_value=[^\]]*?\]",
        "",
        raw,
        flags=re.DOTALL,
    )
    cleaned = re.sub(
        r"\s*For further information visit https://errors\.pydantic\.dev/\S+",
        "",
        cleaned,
    )
    return redact_secrets(cleaned).strip()


def _handle_error(exc: AgpkgError, *, json_output: bool) -> None:
    msg = _sanitize_error_text(str(exc))
    if json_output:
        _emit_json({"ok": False, "error": type(exc).__name__, "message": msg})
    else:
        typer.echo(f"[ERROR] {type(exc).__name__}: {msg}", err=True)
    raise typer.Exit(code=exc.exit_code) from exc


def _parse_harnesses(raw: str) -> list[HarnessName]:
    items = [part.strip().lower() for part in raw.split(",") if part.strip()]
    if not items:
        return ["claude"]
    valid: list[HarnessName] = []
    for item in items:
        if item == "all":
            for h in ALL_HARNESSES:
                if h not in valid:
                    valid.append(h)
            continue
        if item not in ALL_HARNESSES:
            allowed = ", ".join(ALL_HARNESSES)
            raise typer.BadParameter(
                f"Unsupported harness {item!r}; expected one of {allowed}, or 'all'."
            )
        if item not in valid:
            valid.append(item)  # type: ignore[arg-type]
    return valid


def _validate_sandbox_opt(sandbox: str | None) -> str | None:
    """Validate optional CLI ``--sandbox`` parameter against ``VALID_SANDBOX_MODES``."""
    if sandbox is None:
        return None
    sandbox_clean = sandbox.strip()
    if sandbox_clean not in VALID_SANDBOX_MODES:
        allowed = ", ".join(sorted(VALID_SANDBOX_MODES))
        raise typer.BadParameter(
            f"Unsupported sandbox {sandbox!r}; expected one of: {allowed}.",
            param_hint="'--sandbox'",
        )
    return sandbox_clean


def _run_bridge_cli(runner_fn: Any, *, api_key_env: str, **kwargs: Any) -> None:
    """Shared CLI launcher wrapper for loopback compatibility bridges."""
    fallback_key = os.environ.get(api_key_env, "").strip() or None
    try:
        runner_fn(api_key=fallback_key, **kwargs)
    except ValueError as exc:
        typer.echo(f"[ERROR] {redact_secrets(str(exc))}", err=True)
        raise typer.Exit(code=2) from exc
    except AgpkgError as exc:
        _handle_error(exc, json_output=False)


def _probe_binary(name: str) -> dict[str, object]:
    found = shutil.which(name)
    return {"available": found is not None, "path": found}


@app.command(rich_help_panel=_PANEL_PROJECT)
def version() -> None:
    """Show the agpkg version."""
    typer.echo(f"agpkg {__version__}")


def _discover_workspace_root() -> Path:
    """Discover the active project/repo root from CWD safely (wheel & editable installs)."""
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / ".git").exists() or (candidate / "pyproject.toml").is_file():
            return candidate
    return cwd


@app.command(rich_help_panel=_PANEL_PROJECT)
def doctor(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Verify host prerequisites and isolation invariants for agpkg development."""
    workspace_root = _discover_workspace_root()
    home = Path.home()
    harness_probes = detect_installed_harnesses(workspace_root=workspace_root)
    isolation_runtime = probe_isolation_runtime()
    platform = str(isolation_runtime["platform"])

    harness_binaries: dict[str, dict[str, Any]] = {}
    for h in ALL_HARNESSES:
        entry: dict[str, Any] = {
            "available": harness_probes[h]["available"],
            "path": harness_probes[h]["binary"],
        }
        if h == "opencode":
            entry["version"] = (
                probe_opencode_version(binary=harness_probes["opencode"]["binary"])
                if harness_probes["opencode"]["available"]
                else None
            )
        harness_binaries[h] = entry

    checks: dict[str, Any] = {
        "agpkg_version": __version__,
        "python_version": sys.version.split()[0],
        "platform": platform,
        "agpkg_home": str(get_agpkg_home()),
        "claude_config_dir": os.environ.get("CLAUDE_CONFIG_DIR"),
        "binaries": {
            "git": _probe_binary("git"),
            "uv": _probe_binary("uv"),
            "node": _probe_binary("node"),
            "rg": _probe_binary("rg"),
            **harness_binaries,
        },
        "isolation_runtime": isolation_runtime,
        "global_pollution_guard": {
            "host_dot_claude_exists": (home / ".claude").exists(),
            "host_gemini_config_exists": (home / ".gemini" / "config").exists(),
            "host_agy_cli_settings_exists": (
                home / ".gemini" / "antigravity-cli" / "settings.json"
            ).exists(),
            "host_dot_codex_exists": (home / ".codex").exists(),
            "host_dot_dsh_exists": (home / ".dsh").exists(),
            "host_opencode_config_exists": (home / ".config" / "opencode").exists(),
        },
    }

    required_bins: tuple[str, ...] = ("git", "uv")
    all_ok = all(checks["binaries"][b]["available"] for b in required_bins)
    checks["ok"] = all_ok

    if json_output:
        _emit_json(checks)
    else:
        typer.echo(f"agpkg {__version__} (Python {checks['python_version']}, {platform})")
        for name, info in checks["binaries"].items():
            status = "OK" if info["available"] else "MISSING"
            extras: list[str] = []
            if info.get("version"):
                extras.append(f"v{info['version']}")
            if "auth_status" in info and info["available"]:
                extras.append(f"auth={info['auth_status']}")
            suffix = f" ({', '.join(extras)})" if extras else ""
            typer.echo(f"  [{status}] {name}: {info['path'] or '-'}{suffix}")
        typer.echo(
            "  [OK] isolation runtime: native harness subagent + ephemeral git-worktree + "
            "host-side SHA-256 freeze/verify"
        )

    if not all_ok:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# agpkg env {create, list, inspect, rm}
# ---------------------------------------------------------------------------


@env_app.command("create")
def env_create_cmd(
    recipe: str = typer.Argument(..., help="Recipe name, 4-level coord, or path to agpkg.toml."),
    force: bool = typer.Option(False, "--force", help="Rebuild environment if it already exists."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Install an isolated agent environment under $AGPKG_HOME/envs/<name>."""
    try:
        meta = create_env(recipe, force=force)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, **meta.model_dump(mode="json")})
    else:
        typer.echo(f"Created env {meta.name!r} at {meta.env_dir}")


@env_app.command("list")
def env_list_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List installed environments under $AGPKG_HOME/envs."""
    try:
        envs = list_envs()
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, "envs": [e.model_dump(mode="json") for e in envs]})
    else:
        if not envs:
            typer.echo("No environments installed.")
        for meta in envs:
            typer.echo(f"{meta.name}\t{meta.version}\t{meta.env_dir}")


@env_app.command("inspect")
def env_inspect_cmd(
    name: str = typer.Argument(..., help="Installed environment name."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Show metadata for an installed environment."""
    try:
        meta = inspect_env(name)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, **meta.model_dump(mode="json")})
    else:
        _emit_json(meta.model_dump(mode="json"))


@env_app.command("rm")
def env_rm_cmd(
    name: str = typer.Argument(..., help="Installed environment name to remove."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Remove an installed environment from $AGPKG_HOME/envs."""
    try:
        result = remove_env(name)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, **result})
    else:
        typer.echo(f"Removed env {name!r}")


@env_app.command("activate")
def env_activate_cmd(
    name: str = typer.Argument(..., help="Installed environment name to activate in subshell."),
    shell: Literal["posix", "fish"] = typer.Option(
        "posix",
        "--shell",
        help="Target shell syntax: posix (bash/zsh/sh) or fish.",
    ),
) -> None:
    """Print zero-pollution shell export commands (`eval \"$(agpkg env activate <name>)\"`)."""
    try:
        script = render_env_activate_script(name, shell=shell)
    except AgpkgError as exc:
        _handle_error(exc, json_output=False)
        return
    typer.echo(script, nl=False)


@env_app.command("deactivate")
def env_deactivate_cmd(
    shell: Literal["posix", "fish"] = typer.Option(
        "posix",
        "--shell",
        help="Target shell syntax: posix (bash/zsh/sh) or fish.",
    ),
) -> None:
    """Print shell commands restoring PATH & VIRTUAL_ENV (`eval \"$(agpkg env deactivate)\"`)."""
    try:
        script = render_env_deactivate_script(shell=shell)
    except AgpkgError as exc:
        _handle_error(exc, json_output=False)
        return
    typer.echo(script, nl=False)


@env_app.command("export")
def env_export_cmd(
    name: Annotated[
        list[str] | None,
        typer.Option("--name", help="Optional specific installed env name(s) to export."),
    ] = None,
    project_name: str = typer.Option(
        "exported-agpkg-stack",
        "--project-name",
        help="Project name metadata for the exported agpkg.project.toml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Export installed $AGPKG_HOME environments to a reproducible agpkg.project.toml manifest."""
    try:
        result = export_env_manifest(
            env_names=list(name) if name else None,
            project_name=project_name,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        typer.echo(result["toml"], nl=False)


# ---------------------------------------------------------------------------
# agpkg profile {add, list, use, rm, check}
# ---------------------------------------------------------------------------


@profile_app.command("add")
def profile_add_cmd(
    name: str = typer.Argument(..., help="Profile name (e.g. local-sglang, company-claude)."),
    provider: Annotated[
        ProviderKind,
        typer.Option(
            "--provider",
            help=(
                "Provider kind: anthropic | openai | deepseek | gemini | "
                "openai-compatible | ollama."
            ),
        ),
    ] = "openai-compatible",
    fast: str = typer.Option(..., "--fast", help="Model ID for the 'fast' tier."),
    balanced: str = typer.Option(..., "--balanced", help="Model ID for the 'balanced' tier."),
    strong: str = typer.Option(..., "--strong", help="Model ID for the 'strong' tier."),
    base_url: str = typer.Option(
        "",
        "--base-url",
        help="Optional non-secret API base URL (never embed credentials).",
    ),
    api_key_env: str = typer.Option(
        "",
        "--api-key-env",
        help="Environment variable NAME holding the API key (e.g. DEEPSEEK_API_KEY), never value.",
    ),
    description: str = typer.Option("", "--description", help="Optional human-readable note."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing profile."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Create or update a non-secret model & provider routing profile."""
    try:
        spec = add_profile(
            name,
            provider=provider,
            fast_model=fast,
            balanced_model=balanced,
            strong_model=strong,
            base_url=base_url,
            api_key_env=api_key_env,
            description=description,
            force=force,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, **spec.model_dump(mode="json")})
    else:
        typer.echo(
            f"Saved profile {spec.name!r} (provider={spec.provider}, "
            f"tiers={spec.fast_model}/{spec.balanced_model}/{spec.strong_model})"
        )


@profile_app.command("list")
def profile_list_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List built-in and custom model routing profiles."""
    try:
        result = list_profiles()
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        for item in result["profiles"]:
            marker = "*" if item["active"] else " "
            kind = "builtin" if item["builtin"] else item["provider"]
            typer.echo(f"{marker} {item['name']}\t({kind})\t{item.get('description', '')}")


@profile_app.command("use")
def profile_use_cmd(
    name: str = typer.Argument(..., help="Profile name to set as active default."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Set the active default model profile under $AGPKG_HOME/profiles.json."""
    try:
        active = use_profile(name)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, "active_profile": active})
    else:
        typer.echo(f"Active model profile set to {active!r}")


@profile_app.command("rm")
def profile_rm_cmd(
    name: str = typer.Argument(..., help="Custom profile name to remove."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Remove a custom model profile."""
    cleaned = name.strip()
    try:
        remove_profile(cleaned)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, "removed": cleaned})
    else:
        typer.echo(f"Removed profile {cleaned!r}")


@profile_app.command("check")
def profile_check_cmd(
    name: str | None = typer.Argument(
        None, help="Optional profile name to check (defaults to active profile)."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Verify a profile's referenced API key env var is present (never prints secrets)."""
    try:
        result = check_profile(name)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        status = "OK" if result["ok"] else "MISSING_ENV"
        typer.echo(
            f"[{status}] profile={result['profile']} ({result['provider']}): {result['detail']}"
        )
    if not result["ok"]:
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# agpkg project init / agpkg sync / agpkg status / agpkg run
# ---------------------------------------------------------------------------


@project_app.command("init")
def project_init_cmd(
    target: Annotated[
        Path,
        typer.Option("--target", help="Target project directory (refuses $HOME)."),
    ] = Path("."),
    name: str | None = typer.Option(None, "--name", help="Optional project name."),
    description: str = typer.Option(
        "Declarative agpkg workspace environment",
        "--description",
        help="Project description.",
    ),
    harness: str | None = typer.Option(
        None,
        "--harness",
        help="Optional comma-separated harnesses (claude,agy,codex,dsh,opencode or 'all').",
    ),
    workflow: Annotated[
        list[str] | None,
        typer.Option("--workflow", "-w", help="Workflow ref(s) to declare (repeatable)."),
    ] = None,
    tool: Annotated[
        list[str] | None,
        typer.Option("--tool", "-t", help="Reusable MCP tool ref(s) to declare (repeatable)."),
    ] = None,
    recipe_source: Annotated[
        list[str] | None,
        typer.Option("--recipe", help="Optional community recipe source(s) to sync (repeatable)."),
    ] = None,
    model_profile: str | None = typer.Option(
        None,
        "--model-profile",
        help="Default model profile (defaults to active profile).",
    ),
    sandbox: Literal["native", "none"] = typer.Option(
        "native",
        "--sandbox",
        help="Default isolation mode (native | none).",
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite existing agpkg.project.toml."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Scaffold a conda-style declarative `agpkg.project.toml` manifest in a project."""
    harnesses = _parse_harnesses(harness) if harness else None
    try:
        result = init_project_manifest(
            target,
            name=name,
            description=description,
            harnesses=harnesses,
            workflows=list(workflow) if workflow is not None else None,
            tools=list(tool) if tool is not None else None,
            recipes=list(recipe_source) if recipe_source is not None else None,
            model_profile=model_profile,
            sandbox=sandbox,
            force=force,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        typer.echo(
            f"Created {result['manifest_path']} "
            f"(workflows={len(result['workflows'])}, tools={len(result['tools'])})"
        )


# ---------------------------------------------------------------------------
# agpkg recipe {new, validate, add, list, rm}
# ---------------------------------------------------------------------------


@recipe_app.command("new")
def recipe_new_cmd(
    name: str = typer.Argument(
        ...,
        help="Recipe / agent name (lowercase slug matching ^[a-z0-9][a-z0-9_-]{0,63}$).",
    ),
    kind: str = typer.Option(
        "build",
        "--kind",
        help="Lineage kind (canonical: plan, build, optimize, verify, research).",
    ),
    source: str | None = typer.Option(
        None,
        "--source",
        help="Lineage source slug (defaults to 'local', or inferred from --from-repo).",
    ),
    description: str = typer.Option(
        "",
        "--description",
        help="Human-readable description of the recipe.",
    ),
    from_repo: str | None = typer.Option(
        None,
        "--from-repo",
        help="Optional upstream Git repo (github:owner/repo, URL, or local git dir) to SHA-pin.",
    ),
    repo_ref: str = typer.Option(
        "HEAD",
        "--repo-ref",
        help="Git ref resolved via git ls-remote when --from-repo is set.",
    ),
    readonly: bool = typer.Option(
        False,
        "--readonly/--writable",
        help="Scaffold strictly read-only (--readonly) or writable (--writable) roles.",
    ),
    role: Annotated[
        list[str] | None,
        typer.Option("--role", help="Role ID(s) to scaffold (repeatable; defaults to [<name>])."),
    ] = None,
    verify_command: Annotated[
        str | None,
        typer.Option(
            "--verify-command",
            help=(
                "Deterministic verification command written to [fidelity].verify_command "
                "(defaults to '' when --readonly, otherwise 'pytest -q')."
            ),
        ),
    ] = None,
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            "--out-dir",
            help="Output directory for the new recipe (default: ./recipes/<name>).",
        ),
    ] = None,
    install: bool = typer.Option(
        False,
        "--install",
        help="Also install the recipe into $AGPKG_HOME/recipes/installed/<name>.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing agpkg.toml (and installed recipe when --install is set).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Scaffold, validate, and optionally install a new Schema v1.1 agent recipe."""
    try:
        result = scaffold_recipe(
            name,
            kind=kind,
            source=source,
            description=description,
            from_repo=from_repo,
            repo_ref=repo_ref,
            readonly=readonly,
            roles=list(role) if role else None,
            verify_command=verify_command,
            out_dir=out,
            install=install,
            force=force,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        typer.echo(
            f"Scaffolded recipe {result['name']!r} [{result['coord']}] -> {result['recipe_dir']}"
        )
        if result["upstream_ref"]:
            typer.echo(
                f"  upstream: {result['upstream_repo']} @{result['upstream_ref'][:12]}"
            )
        if result["installed"] and result["installed_record"]:
            typer.echo(f"  installed: {result['installed_record']['recipe_path']}")
        for warn in result["warnings"]:
            typer.echo(f"  [WARN] {warn}", err=True)


@recipe_app.command("validate")
def recipe_validate_cmd(
    path: Annotated[
        Path,
        typer.Argument(help="Recipe directory or agpkg.toml file to validate."),
    ],
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Validate an agpkg recipe directory and its local asset contracts."""
    result = validate_recipe_dir(path)
    if json_output:
        _emit_json(result)
    else:
        if result["ok"]:
            typer.echo(
                f"[OK] {result['coord']} ({len(result['roles'])} role(s)) — {result['recipe_path']}"
            )
        else:
            typer.echo(f"[INVALID] {path}", err=True)
            for err in result["errors"]:
                typer.echo(f"  [ERROR] {err}", err=True)
        for warn in result["warnings"]:
            typer.echo(f"  [WARN] {warn}", err=True)
    if not result["ok"]:
        raise typer.Exit(code=1)


@recipe_app.command("add")
def recipe_add_cmd(
    source: str = typer.Argument(
        ...,
        help=(
            "Recipe source: local dir/agpkg.toml, github:owner/repo[//sub], "
            "or Git URL[//sub]."
        ),
    ),
    ref: str | None = typer.Option(
        None,
        "--ref",
        help="Optional Git commit SHA, tag, or branch to checkout (Git sources only).",
    ),
    name: str | None = typer.Option(
        None,
        "--name",
        help="Optional target alias name under $AGPKG_HOME/recipes/installed/<name>.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an already-installed recipe with the same name.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Validate and install a local or remote recipe under $AGPKG_HOME/recipes/installed."""
    try:
        record = install_recipe(source, ref=ref, name=name, force=force)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, **record.model_dump(mode="json")})
    else:
        commit_suffix = f" @{record.source_commit[:12]}" if record.source_commit else ""
        typer.echo(
            f"Installed recipe {record.name!r} [{record.coord}]{commit_suffix} "
            f"-> {record.recipe_path}"
        )


@recipe_app.command("list")
def recipe_list_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List user-installed recipes under $AGPKG_HOME/recipes/installed."""
    try:
        records = list_installed_recipes()
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(
            {
                "ok": True,
                "count": len(records),
                "recipes": [r.model_dump(mode="json") for r in records],
            }
        )
    else:
        if not records:
            typer.echo("No installed recipes found.")
            return
        for rec in records:
            sha = f"\t{rec.source_commit[:12]}" if rec.source_commit else ""
            typer.echo(f"{rec.name}\t{rec.coord}\t{rec.source}{sha}")


@recipe_app.command("rm")
def recipe_rm_cmd(
    name: str = typer.Argument(..., help="Installed recipe name to remove."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Remove an installed recipe from $AGPKG_HOME/recipes/installed."""
    try:
        result = remove_installed_recipe(name)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        typer.echo(f"Removed installed recipe {result['name']!r}")


# ---------------------------------------------------------------------------
# agpkg init / mount / prepare / exec / inspect-run / freeze / verify / finish
# ---------------------------------------------------------------------------


@app.command("init", rich_help_panel=_PANEL_PROJECT)
def init_cmd(
    target: Annotated[
        Path,
        typer.Option("--target", help="Target project root to install project-local entry files."),
    ] = Path("."),
    harness: str = typer.Option(
        "claude,agy",
        "--harness",
        help="Comma-separated harnesses: claude,agy,codex,dsh,opencode or 'all'.",
    ),
    bootloader: bool = typer.Option(
        True, "--bootloader/--no-bootloader", help="Also generate reusable agpkg-runner subagent."
    ),
    model_profile: str | None = typer.Option(
        None,
        "--model-profile",
        help="Model profile (defaults to active profile from `agpkg profile use`).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Initialize thin main-agent entry guidance and optional agpkg-runner Bootloader."""
    harnesses = _parse_harnesses(harness)
    target_root = target.expanduser().resolve()
    try:
        effective_profile = model_profile or get_active_profile_name()
        created = init_harness(
            target_root,
            harnesses,
            bootloader=bootloader,
            model_profile=effective_profile,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, "target": str(target_root), "files": created})
    else:
        typer.echo(f"Initialized agpkg entry files under {target_root}")


@app.command("roles", rich_help_panel=_PANEL_CATALOG)
def roles_cmd(
    recipe: str = typer.Argument(
        ...,
        help="Recipe name, 2-part <pkg>::<role>, 4-part coord, or path to agpkg.toml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List hierarchical <pkg>::<role> sub-roles, phases, skills, and recommended dispatch order."""
    try:
        pkg_ref, _, _ = parse_agent_coord(recipe)
        loaded, recipe_path = load_recipe(pkg_ref)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    canonical_coord = loaded.canonical_coord()
    sorted_roles = sorted(loaded.roles, key=lambda r: (r.phase, r.id))
    entries = [
        {
            "ref": f"{loaded.agent.name}::{role.id}",
            "coord_ref": f"{canonical_coord}@{role.id}",
            "role_id": role.id,
            "phase": role.phase,
            "readonly": role.readonly,
            "description": role.description,
            "allowed_tools": list(role.allowed_tools),
            "readonly_paths": list(role.readonly_paths),
            "hidden_paths": list(role.hidden_paths),
            "skill_sources": list(role.skill_sources),
        }
        for role in sorted_roles
    ]
    payload = {
        "ok": True,
        "agent_name": loaded.agent.name,
        "coord": canonical_coord,
        "integration_mode": loaded.agent.integration_mode,
        "recipe_path": str(recipe_path),
        "roles": entries,
    }
    if json_output:
        _emit_json(payload)
    else:
        typer.echo(f"{loaded.agent.name} [{canonical_coord}] ({loaded.agent.integration_mode}):")
        for item in entries:
            typer.echo(f"  [phase {item['phase']}] {item['ref']}: {item['description']}")


@app.command("playbook", rich_help_panel=_PANEL_CATALOG)
def playbook_cmd(
    ref: str = typer.Argument(
        ...,
        help="Recipe ref (<pkg>, <pkg>::<role>, 4-part coord[@<role>], or path to agpkg.toml).",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Display a workflow's original playbook, role topology, and orchestration checkpoints."""
    try:
        playbook = load_workflow_playbook(ref, recipes_dir=recipes_dir)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json({"ok": True, **playbook})
    else:
        typer.echo(playbook["markdown"].rstrip("\n"))


def _existing_run_state(run_id: str | None) -> Any | None:
    if not run_id:
        return None
    validated_id = validate_run_id(run_id)
    state_file = run_dir_for(validated_id) / "state.json"
    if not state_file.is_file():
        return None
    return load_run_state(validated_id)


def _upsert_mcp_restore_manifest(
    restore_manifests: list[dict[str, Any]],
    incoming: dict[str, Any],
) -> None:
    """Upsert an MCP restore manifest by config_path, preserving original existed/backups."""
    cfg_path = incoming.get("config_path") if isinstance(incoming, dict) else None
    if not cfg_path:
        entry = dict(incoming)
        if entry.get("manifest_path"):
            entry.pop("previous_servers", None)
        restore_manifests.append(entry)
        return

    match_idx: int | None = None
    for idx, existing in enumerate(restore_manifests):
        if isinstance(existing, dict) and existing.get("config_path") == cfg_path:
            match_idx = idx
            break

    if match_idx is None:
        entry = dict(incoming)
        if entry.get("manifest_path"):
            entry.pop("previous_servers", None)
        restore_manifests.append(entry)
        return

    prior = restore_manifests[match_idx]
    merged = dict(incoming)
    if "existed" in prior:
        merged["existed"] = bool(prior["existed"])

    for backup_key in ("manifest_path", "backup_path", "previous_sections_backup"):
        if backup_key in prior or backup_key in incoming:
            merged[backup_key] = prior.get(backup_key) or incoming.get(backup_key)

    prior_added = [str(s) for s in (prior.get("added_servers") or [])]
    inc_added = [str(s) for s in (incoming.get("added_servers") or [])]
    prior_added_set = set(prior_added)

    if merged.get("manifest_path"):
        # Unredacted previous_servers live in the 0600 on-disk manifest_path;
        # never store redacted copies of user secrets in state.json.
        merged.pop("previous_servers", None)
    else:
        prior_prev = prior.get("previous_servers")
        inc_prev = incoming.get("previous_servers")
        if isinstance(prior_prev, dict) or isinstance(inc_prev, dict):
            combined_prev: dict[str, Any] = {}
            if isinstance(inc_prev, dict):
                for k, v in inc_prev.items():
                    if str(k) not in prior_added_set:
                        combined_prev[str(k)] = v
            if isinstance(prior_prev, dict):
                for k, v in prior_prev.items():
                    combined_prev[str(k)] = v
            merged["previous_servers"] = combined_prev

    prior_over = prior.get("overwritten_servers")
    inc_over = incoming.get("overwritten_servers")
    if isinstance(prior_over, list) or isinstance(inc_over, list):
        merged["overwritten_servers"] = dedupe_preserve_order(
            [*(str(s) for s in (prior_over or [])), *(str(s) for s in (inc_over or []))]
        )

    merged["added_servers"] = dedupe_preserve_order([*prior_added, *inc_added])
    restore_manifests[match_idx] = merged


def _mount_impl(
    recipe_ref: str,
    *,
    target: Path,
    harness_raw: str,
    model_profile: str | None,
    mode: Literal["static", "bootloader"],
    run_id: str | None,
    phase: int | None,
    json_output: bool,
    freeze: bool = False,
    protect: list[str] | None = None,
    hide: list[str] | None = None,
) -> None:
    harnesses = _parse_harnesses(harness_raw)
    target_root = target.expanduser().resolve()

    try:
        effective_profile = model_profile or get_active_profile_name()
        validated_run_id = validate_run_id(run_id) if run_id else None
        pkg_ref, role_id, _ = parse_agent_coord(recipe_ref)
        recipe, recipe_path = load_recipe(pkg_ref)
        store_dir, shims_dir = resolve_recipe_env_paths(recipe)

        selected_role = recipe.get_role(role_id) if role_id is not None else None
        effective_phase = selected_role.phase if selected_role is not None else (phase or 1)
        role_ro_paths = list(selected_role.readonly_paths) if selected_role is not None else []
        role_hidden_paths = list(selected_role.hidden_paths) if selected_role is not None else []
        will_run_freeze = bool(freeze or protect or hide or role_hidden_paths)

        existing_state = _existing_run_state(validated_run_id)
        if existing_state is not None:
            from agpkg.schema import RunStatus

            if existing_state.status in (
                RunStatus.CLEANED,
                RunStatus.FAILED,
                RunStatus.COMPLETED,
                RunStatus.CANCELLED,
            ):
                raise RunStateError(
                    f"Cannot re-attach to run {validated_run_id!r} in terminal state "
                    f"{existing_state.status.value}"
                )
            if Path(existing_state.target_repo).resolve() != target_root:
                raise RunStateError(
                    f"Run {validated_run_id!r} targets {existing_state.target_repo!r}, "
                    f"not {str(target_root)!r}"
                )
            if existing_state.agent_name != recipe.agent.name:
                raise RunStateError(
                    f"Run {validated_run_id!r} belongs to agent {existing_state.agent_name!r}, "
                    f"not {recipe.agent.name!r}"
                )
            state = existing_state
            state.active_phase = effective_phase
            if model_profile is not None:
                state.model_profile = model_profile
            save_run_state(state)
        else:
            state = create_run(
                recipe,
                recipe_path,
                target_root,
                run_id=validated_run_id,
                harness=harnesses,
                model_profile=effective_profile,
                mode=mode,
                phase=effective_phase,
                skip_initial_freeze=will_run_freeze,
                defer_hidden_seal=will_run_freeze,
            )

        # Optional one-shot freeze + hidden_paths sealing BEFORE rendering BOOT.md so the
        # main agent saves a full LLM round-trip and BOOT.md reflects exact frozen paths.
        extra_protect = dedupe_preserve_order([*(protect or ()), *role_ro_paths])
        extra_hide = dedupe_preserve_order([*(hide or ()), *role_hidden_paths])
        protected_file_count: int | None = None
        if will_run_freeze:
            try:
                freeze_res = dispatch_freeze_run(
                    state.run_id,
                    protect=extra_protect,
                    hide=extra_hide,
                    state=state,
                    recipe=recipe,
                    allow_rba_freeze=bool(freeze or protect or hide),
                )
                if freeze_res["mode"] == "rba":
                    state = load_run_state(state.run_id)
                protected_file_count = int(freeze_res["protected_file_count"])
            except BaseException:
                if existing_state is None:
                    from agpkg.workspace import _rmtree_force, cleanup_workspace

                    with contextlib.suppress(Exception):
                        cleanup_workspace(
                            target_repo=target_root,
                            workspace_dir=Path(state.workspace_dir),
                            mode=state.workspace_mode,
                            worktree_branch=state.worktree_branch,
                        )
                    run_dir = run_dir_for(state.run_id)
                    if run_dir.exists():
                        with contextlib.suppress(Exception):
                            _rmtree_force(run_dir)
                raise
        elif state.frozen_manifest_path:
            manifest_file = Path(state.frozen_manifest_path)
            if manifest_file.is_file():
                with contextlib.suppress(OSError, json.JSONDecodeError):
                    mdata = json.loads(manifest_file.read_text(encoding="utf-8"))
                    if isinstance(mdata, dict) and isinstance(mdata.get("files"), dict):
                        protected_file_count = len(mdata["files"])

        # Auto-provision nanolize CLI/runner assets once per run when env is installed.
        maybe_provision_run_assets(state)

        generated_files: list[str] = list(state.generated_files)
        mcp_configs: list[str] = list(state.mcp_configs)
        restore_manifests: list[dict[str, Any]] = list(
            state.metadata.get("mcp_restore_manifests", [])
        )
        agent_names: list[str] = []

        if mode == "bootloader":
            boot_path = render_boot_md(
                recipe,
                state,
                recipe_dir=recipe_path.parent,
                store_dir=store_dir,
                shims_dir=shims_dir,
                phase=phase if role_id is None else None,
                role_id=role_id,
            )
            state.boot_doc_path = str(boot_path)
            if role_id is not None:
                state.metadata["active_role"] = role_id
            if selected_role is not None:
                is_ro = selected_role.readonly
            else:
                phase_roles = [r for r in recipe.roles if phase is None or r.phase == phase]
                is_ro = bool(phase_roles) and all(r.readonly for r in phase_roles)
            agent_names.append("agpkg-runner-ro" if is_ro else "agpkg-runner")
        else:
            mount_recipe = recipe
            if selected_role is not None:
                mount_recipe = recipe.model_copy(update={"roles": [selected_role]})
            for h in harnesses:
                adapter = get_adapter(h)
                artifacts = adapter.mount(
                    mount_recipe,
                    state,
                    target_root,
                    recipe_path.parent,
                    store_dir=store_dir,
                    shims_dir=shims_dir,
                    phase=phase if role_id is None else None,
                )
                for p in artifacts.generated_files:
                    if str(p) not in generated_files:
                        generated_files.append(str(p))
                for p in artifacts.mcp_configs:
                    if str(p) not in mcp_configs:
                        mcp_configs.append(str(p))
                for manifest_entry in artifacts.mcp_restore_manifests.values():
                    if isinstance(manifest_entry, dict):
                        _upsert_mcp_restore_manifest(restore_manifests, manifest_entry)
                agent_names.extend(artifacts.agent_names)

        if selected_role is not None:
            effective_max_turns = resolve_role_max_turns(recipe, selected_role)
        else:
            active_roles = [r for r in recipe.roles if phase is None or r.phase == phase]
            effective_max_turns = max(
                (resolve_role_max_turns(recipe, r) for r in active_roles),
                default=recipe.harness.max_turns,
            )

        state.generated_files = generated_files
        state.mcp_configs = mcp_configs
        if restore_manifests:
            state.metadata["mcp_restore_manifests"] = restore_manifests
        save_run_state(state)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    payload = {
        "ok": True,
        "run_id": state.run_id,
        "status": state.status.value,
        "agent_name": state.agent_name,
        "coord": recipe.canonical_coord(),
        "role": role_id,
        "active_phase": state.active_phase,
        "max_turns": effective_max_turns,
        "mode": state.mode,
        "workspace_dir": state.workspace_dir,
        "worktree_branch": state.worktree_branch,
        "boot_doc_path": state.boot_doc_path,
        "agent_names": agent_names,
        "generated_files": state.generated_files,
        "mcp_configs": state.mcp_configs,
        "frozen_manifest_path": state.frozen_manifest_path,
        "protected_file_count": protected_file_count,
        "provisioned_assets": state.metadata.get("provisioned_assets"),
    }
    if json_output:
        _emit_json(payload)
    else:
        label = f"{state.agent_name}::{role_id}" if role_id else state.agent_name
        typer.echo(f"Prepared {label} (run_id={state.run_id}) -> workspace={state.workspace_dir}")


@app.command("mount", rich_help_panel=_PANEL_PRIMITIVES)
def mount_cmd(
    recipe: str = typer.Argument(
        ...,
        help="Recipe ref (<pkg>, <pkg>::<role>, 4-part coord[@<role>], or agpkg.toml).",
    ),
    target: Annotated[
        Path, typer.Option("--target", help="Target business repository path.")
    ] = Path("."),
    harness: str = typer.Option(
        "claude",
        "--harness",
        help="Comma-separated harnesses: claude,agy,codex,dsh,opencode or 'all'.",
    ),
    model_profile: str | None = typer.Option(
        None,
        "--model-profile",
        help="Model profile (defaults to active profile from `agpkg profile use`).",
    ),
    mode: Literal["static", "bootloader"] = typer.Option(
        "static", "--mode", help="Mount mode: static (native subagent files) or bootloader."
    ),
    run_id: str | None = typer.Option(
        None, "--run-id", help="Optional explicit or existing run_id."
    ),
    phase: int | None = typer.Option(None, "--phase", help="Optional role phase filter."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Prepare isolated workspace, freeze protected paths, and mount native subagent configs."""
    _mount_impl(
        recipe,
        target=target,
        harness_raw=harness,
        model_profile=model_profile,
        mode=mode,
        run_id=run_id,
        phase=phase,
        json_output=json_output,
    )


@app.command("prepare", rich_help_panel=_PANEL_PRIMITIVES)
def prepare_cmd(
    recipe: str = typer.Argument(
        ...,
        help="Recipe ref (<pkg>, <pkg>::<role>, 4-part coord[@<role>], or agpkg.toml).",
    ),
    target: Annotated[
        Path, typer.Option("--target", help="Target business repository path.")
    ] = Path("."),
    harness: str = typer.Option(
        "claude",
        "--harness",
        help="Comma-separated harnesses: claude,agy,codex,dsh,opencode or 'all'.",
    ),
    model_profile: str | None = typer.Option(
        None,
        "--model-profile",
        help="Model profile (defaults to active profile from `agpkg profile use`).",
    ),
    run_id: str | None = typer.Option(
        None, "--run-id", help="Optional explicit or existing run_id to attach a new phase/role."
    ),
    phase: int | None = typer.Option(None, "--phase", help="Optional role phase filter."),
    freeze: bool = typer.Option(
        False,
        "--freeze/--no-freeze",
        help="Also run SHA-256 freeze (and hidden_paths sealing) in one single call.",
    ),
    protect: Annotated[
        list[str] | None,
        typer.Option(
            "--protect",
            help="Extra read-only / SHA-256 protected paths (implies --freeze; repeatable).",
        ),
    ] = None,
    hide: Annotated[
        list[str] | None,
        typer.Option(
            "--hide",
            help=(
                "Extra hidden paths to strip & seal from git history "
                "(implies --freeze; repeatable)."
            ),
        ),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Prepare isolated workspace and render BOOT*.md for zero-restart agpkg-runner Bootloader."""
    _mount_impl(
        recipe,
        target=target,
        harness_raw=harness,
        model_profile=model_profile,
        mode="bootloader",
        run_id=run_id,
        phase=phase,
        json_output=json_output,
        freeze=freeze,
        protect=protect,
        hide=hide,
    )


@app.command(
    "exec",
    rich_help_panel=_PANEL_PRIMITIVES,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def exec_cmd(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run ID to execute command inside."),
    role: str | None = typer.Option(None, "--role", help="Optional role ID for role-scoped rules."),
    sandbox: str | None = typer.Option(
        None,
        "--sandbox",
        help="Override isolation mode: native | none.",
    ),
    timeout: float = typer.Option(180.0, "--timeout", help="Command timeout in seconds."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Run a command inside the run's isolated workspace & sandbox with audit logging."""
    sandbox_clean = _validate_sandbox_opt(sandbox)

    cmd = list(ctx.args)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        if json_output:
            _emit_json(
                {
                    "ok": False,
                    "error": "UsageError",
                    "message": "No command provided to agpkg exec (pass after --).",
                }
            )
        else:
            typer.echo("[ERROR] No command provided to agpkg exec (pass after --).", err=True)
        raise typer.Exit(code=2)

    try:
        validated_id = validate_run_id(run_id)
        result = exec_in_run(
            validated_id,
            cmd,
            role_id=role,
            timeout_s=timeout,
            sandbox_override=sandbox_clean,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json({"ok": result["returncode"] == 0, **result})
    else:
        if result["stdout"]:
            typer.echo(result["stdout"], nl=False)
        if result["stderr"]:
            typer.echo(result["stderr"], err=True, nl=False)

    if result["returncode"] != 0:
        raise typer.Exit(code=int(result["returncode"]))


@app.command("inspect-run", rich_help_panel=_PANEL_PRIMITIVES)
def inspect_run_cmd(
    run_id: str = typer.Argument(..., help="Run ID to inspect."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Inspect a run's state, sandboxed exec audit summary, protected files, and verdict."""
    try:
        validated_id = validate_run_id(run_id)
        summary = inspect_run(validated_id)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json({"ok": True, **summary})
    else:
        ex = summary["exec_summary"]
        sandboxes = ", ".join(ex["sandboxes_used"]) or "none"
        typer.echo(
            f"Run {summary['run_id']} ({summary['agent_name']}) "
            f"status={summary['status']} sandbox={summary['sandbox']} "
            f"mode={summary['workspace_mode']}"
        )
        typer.echo(f"  workspace: {summary['workspace_dir']}")
        typer.echo(
            f"  exec: {ex['total_calls']} call(s) "
            f"({ex['succeeded']} ok, {ex['failed']} failed; sandboxes={sandboxes})"
        )
        if ex["by_role"]:
            role_parts = ", ".join(
                f"{r}={counts['calls']}({counts['succeeded']}/{counts['failed']})"
                for r, counts in ex["by_role"].items()
            )
            typer.echo(f"  roles: {role_parts}")
        typer.echo(
            f"  protected_files: {summary['protected_files_count']}  "
            f"generated_files: {summary['generated_files_count']}  "
            f"mcp_configs: {summary['mcp_configs_count']}"
        )
        ver = summary.get("verification")
        if isinstance(ver, dict):
            typer.echo(
                f"  verification: {ver.get('status')} "
                f"(ok={ver.get('ok')}, tampered={ver.get('tampered_files_count', 0)})"
            )
        else:
            typer.echo("  verification: (not yet run)")


@app.command("freeze", rich_help_panel=_PANEL_PRIMITIVES)
def freeze_cmd(
    run_id: str = typer.Argument(..., help="Run ID to freeze."),
    protect: Annotated[
        list[str] | None,
        typer.Option(
            "--protect", help="Additional relative paths/dirs to mark readonly & SHA-256 locked."
        ),
    ] = None,
    hide: Annotated[
        list[str] | None,
        typer.Option("--hide", help="Additional relative paths to hide from subsequent phases."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Freeze protected files (SHA-256 manifest) and update readonly/hidden boundaries."""
    try:
        validated_id = validate_run_id(run_id)
        freeze_res = dispatch_freeze_run(
            validated_id,
            protect=protect or (),
            hide=hide or (),
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if freeze_res["mode"] == "rba":
        if json_output:
            _emit_json({"ok": True, **freeze_res["payload"]})
        else:
            typer.echo(
                f"Froze ResearchBoost judge ({freeze_res['protected_file_count']} files) "
                f"for run {validated_id}"
            )
        return
    if json_output:
        _emit_json({"ok": True, "run_id": validated_id, **freeze_res["payload"]})
    else:
        typer.echo(
            f"Froze {freeze_res['protected_file_count']} protected file(s) for run {validated_id}"
        )


@app.command("verify", rich_help_panel=_PANEL_PRIMITIVES)
def verify_cmd(
    run_id: str = typer.Argument(..., help="Run ID to verify."),
    min_speedup: float = typer.Option(
        1.10, "--min-speedup", help="Minimum speedup threshold for ResearchBoost accept gate."
    ),
    sandbox: str | None = typer.Option(
        None,
        "--sandbox",
        help="Override isolation mode: native | none.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Run independent SHA-256 anti-tamper checks and deterministic recipe verification."""
    sandbox_clean = _validate_sandbox_opt(sandbox)
    try:
        validated_id = validate_run_id(run_id)
        state = load_run_state(validated_id)
        verdict = dispatch_verify_run(
            validated_id,
            state=state,
            min_speedup=min_speedup,
            sandbox_override=sandbox_clean,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(verdict)
    else:
        status = verdict.get("status", "UNKNOWN")
        ok = bool(verdict.get("ok"))
        detail = verdict.get("detail")
        if not ok and detail:
            typer.echo(f"Verify {validated_id} ({state.agent_name}): {status} — {detail}", err=True)
        else:
            typer.echo(f"Verify {validated_id}: {status} (ok={ok})")
        tampered = verdict.get("tampered_files") or []
        unexpected = verdict.get("unexpected_files") or []
        missing = verdict.get("missing_files") or []
        if tampered:
            typer.echo(f"  Tampered: {', '.join(tampered)}", err=True)
        if unexpected:
            typer.echo(f"  Unexpected: {', '.join(unexpected)}", err=True)
        if missing:
            typer.echo(f"  Missing: {', '.join(missing)}", err=True)

    if not verdict.get("ok"):
        raise typer.Exit(code=5 if verdict.get("status") == "FAIL_TAMPERED" else 1)


@app.command("finish", rich_help_panel=_PANEL_PRIMITIVES)
def finish_cmd(
    run_id: str = typer.Argument(..., help="Run ID to finish."),
    cleanup: bool = typer.Option(
        True, "--cleanup/--no-cleanup", help="Remove temporary worktree and generated files."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Terminate background processes, run cleanup_command, and remove temporary artifacts."""
    try:
        validated_id = validate_run_id(run_id)
        if cleanup:
            state = load_run_state(validated_id)
            maybe_cleanup_run_assets(state)

        summary = finish_run(validated_id, cleanup=cleanup)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json({"ok": True, **summary})
    else:
        typer.echo(f"Finished run {validated_id} (status={summary['status']})")


@app.command("install", rich_help_panel=_PANEL_CORE)
def install_cmd(
    package: str = typer.Argument(
        ...,
        help="Package name (nanolize, researchboost, serena), coord, path, or github:org/repo.",
    ),
    ref: str | None = typer.Option(
        None, "--ref", help="Optional git SHA/tag/branch when installing from a remote source."
    ),
    force: bool = typer.Option(False, "--force", help="Rebuild environment if already installed."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview resolved config, pinned upstream SHA, shims, and env-scoped MCP servers.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Conda-style one-command install for an isolated agent or env-scoped tool package."""
    try:
        result = install_package(package, ref=ref, force=force, dry_run=dry_run)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    elif result.get("dry_run"):
        name = result.get("name") or result.get("remote_source")
        typer.echo(f"[DRY-RUN] install {name} -> {result.get('env_dir', result.get('agpkg_home'))}")
        if result.get("upstream_repo"):
            sha = str(result.get("upstream_ref") or "")[:12]
            typer.echo(f"  upstream: {result['upstream_repo']} @ {sha}")
        if result.get("shims"):
            typer.echo(f"  shims: {', '.join(result['shims'])}")
        if result.get("mcp_servers"):
            typer.echo(f"  env mcp_servers: {', '.join(result['mcp_servers'])}")
    elif result.get("already_installed"):
        typer.echo(
            f"Package {result['name']!r} is already installed at {result['env_dir']} "
            "(pass --force to rebuild)."
        )
    else:
        typer.echo(f"Installed isolated env {result['name']!r} at {result['env_dir']}")
        if result.get("shims"):
            typer.echo(f"  shims: {', '.join(result['shims'])}")
        if result.get("mcp_servers"):
            typer.echo(f"  env mcp_servers: {', '.join(result['mcp_servers'])}")


@app.command("uninstall", rich_help_panel=_PANEL_CORE)
def uninstall_cmd(
    name: str = typer.Argument(..., help="Installed environment name to remove."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Remove an installed isolated agent/tool environment from $AGPKG_HOME/envs."""
    try:
        result = remove_env(name)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json({"ok": True, **result})
    else:
        typer.echo(f"Uninstalled isolated env {result['name']!r} ({result['env_dir']})")


@app.command("apply", rich_help_panel=_PANEL_CORE)
def apply_cmd(
    run_id: str = typer.Argument(
        ..., help="Verified run_id or flow_run_id whose diff.patch to apply."
    ),
    target: Annotated[
        Path | None,
        typer.Option(
            "--target",
            help="Optional target git repo override (defaults to run's target).",
        ),
    ] = None,
    check: bool = typer.Option(
        False,
        "--check",
        help="Dry-run only: preview diff stat and verify patch applies cleanly.",
    ),
    branch: str | None = typer.Option(
        None,
        "--branch",
        help="Optional new git branch to create before applying the verified patch.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Allow applying onto a dirty working tree (never bypasses verify PASS).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Apply a verified run's or flow run's diff.patch cleanly onto its target git repository."""
    try:
        result = apply_run_patch(
            run_id,
            target=target,
            check=check,
            branch=branch,
            force=force,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    else:
        if result.get("empty_diff"):
            typer.echo(f"No changes to apply for {result['run_id']} (empty diff.patch).")
        elif result.get("check_only"):
            count = len(result["files_changed"])
            typer.echo(f"Patch check PASS for {result['run_id']} ({count} files):")
            if result.get("stat"):
                typer.echo(result["stat"])
        else:
            branch_msg = f" on branch {result['branch']!r}" if result.get("branch") else ""
            count = len(result["files_changed"])
            typer.echo(
                f"Applied verified patch from {result['run_id']} to "
                f"{result['target_repo']}{branch_msg} ({count} files)."
            )
            if result.get("stat"):
                typer.echo(result["stat"])


@app.command("wrap", rich_help_panel=_PANEL_OPTIONAL)
def wrap_cmd(
    repo: str = typer.Argument(..., help="GitHub repository URL or local git repository path."),
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Output recipe directory (defaults to recipes/<name>)."),
    ] = None,
    name: str | None = typer.Option(None, "--name", help="Optional override for agent name."),
    smoke_validate: bool = typer.Option(
        True,
        "--smoke-validate/--no-smoke-validate",
        help="Validate generated agpkg.toml and dry-render all 4 harness adapters.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Inspect and validate without writing recipe files."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Inspect a GitHub/local agent repo and scaffold a validated Schema v1 agpkg.toml draft."""
    try:
        summary = wrap_repository(
            repo,
            out_dir=out,
            name_override=name,
            smoke_validate=smoke_validate,
            dry_run=dry_run,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(summary)
    else:
        typer.echo(
            f"Wrapped {summary['agent_name']} ({summary['integration_mode']}, "
            f"sha={summary['upstream_ref'][:12]}, smoke_validated={summary['smoke_validated']})"
        )


# ---------------------------------------------------------------------------
# agpkg registry / derive / lineage / sync-check / quickstart
# ---------------------------------------------------------------------------


@app.command("registry", rich_help_panel=_PANEL_CATALOG)
def registry_cmd(
    kind: str | None = typer.Option(None, "--kind", help="Filter by lineage kind segment."),
    source: str | None = typer.Option(None, "--source", help="Filter by lineage source segment."),
    tier: str | None = typer.Option(
        None,
        "--tier",
        help="Filter by recipe maturity tier (verified_live | install_tested | experimental).",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List all base recipes and derivatives with canonical 4-level coordinates."""
    tier_clean: str | None = None
    if tier is not None:
        tier_clean = tier.strip()
        if tier_clean not in _VALID_RECIPE_TIERS:
            allowed = ", ".join(_VALID_RECIPE_TIERS)
            raise typer.BadParameter(
                f"Unsupported tier {tier!r}; expected one of: {allowed}.",
                param_hint="'--tier'",
            )

    try:
        entries = list_registry(recipes_dir=recipes_dir)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if kind is not None:
        entries = [e for e in entries if e.kind == kind.strip()]
    if source is not None:
        entries = [e for e in entries if e.source == source.strip()]
    if tier_clean is not None:
        entries = [e for e in entries if e.tier == tier_clean]

    if json_output:
        _emit_json(
            {
                "ok": True,
                "count": len(entries),
                "recipes": [e.model_dump(mode="json") for e in entries],
            }
        )
    else:
        if not entries:
            typer.echo("No recipes found.")
            return
        for entry in entries:
            tag = " [derivative]" if entry.is_derivative else ""
            plat_tag = (
                f" [{'/'.join(entry.platforms)}-only]"
                if not entry.platform_supported
                else ""
            )
            roles = ",".join(entry.roles) or "worker"
            typer.echo(
                f"{entry.coord} [{entry.tier}]{tag}{plat_tag}\t"
                f"({entry.integration_mode}; roles={roles})"
            )


@app.command("derive", rich_help_panel=_PANEL_CATALOG)
def derive_cmd(
    base_ref: str = typer.Argument(
        ...,
        help="Base recipe name, 4-level coordinate, or path to agpkg.toml.",
    ),
    branch: str = typer.Option(..., "--branch", help="Derivative branch slug (NAME_RE)."),
    kind: str | None = typer.Option(None, "--kind", help="Optional override for lineage kind."),
    source: str = typer.Option("local", "--source", help="Lineage source namespace."),
    description: str | None = typer.Option(
        None, "--description", help="Optional derivative recipe description."
    ),
    overlay_notes: str = typer.Option(
        "", "--overlay-notes", help="Concise description of the derivative domain delta."
    ),
    prompt_overlay: str = typer.Option(
        "",
        "--prompt-overlay",
        help="Inline overlay prompt text or path to a markdown file.",
    ),
    verify_command: str | None = typer.Option(
        None, "--verify-command", help="Optional override for fidelity.verify_command."
    ),
    out: Annotated[
        Path | None,
        typer.Option(
            "--out",
            help="Optional output directory (defaults to recipes/derivatives/<agent>--<branch>).",
        ),
    ] = None,
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Create a domain derivative recipe inheriting parent invariants without copying upstream."""
    overlay_text = prompt_overlay
    if prompt_overlay:
        maybe_file = Path(prompt_overlay)
        if maybe_file.is_file():
            try:
                overlay_text = maybe_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                _handle_error(
                    RecipeValidationError(f"Failed to read prompt overlay {maybe_file}: {exc}"),
                    json_output=json_output,
                )
                return

    try:
        result = derive_recipe(
            base_ref,
            branch=branch,
            kind=kind,
            source=source,
            description=description,
            overlay_notes=overlay_notes,
            prompt_overlay=overlay_text,
            verify_command=verify_command,
            out_dir=out,
            recipes_dir=recipes_dir,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json({"ok": True, **result.model_dump(mode="json")})
    else:
        typer.echo(
            f"Derived {result.coord} from {result.parent_coord} -> {result.recipe_path}"
        )


def _print_lineage_node(node: Any, indent: int = 0) -> None:
    prefix = "  " * indent + ("|- " if indent else "")
    flag = " [NEEDS REBASE]" if node.needs_rebase else ""
    typer.echo(f"{prefix}{node.coord} ({node.drift_status}){flag}")
    for child in node.children:
        _print_lineage_node(child, indent=indent + 1)


@app.command("lineage", rich_help_panel=_PANEL_CATALOG)
def lineage_cmd(
    ref: str | None = typer.Argument(
        None,
        help="Optional recipe name or 4-level coordinate to focus the ancestry graph.",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Inspect parent -> child recipe lineage graph and sync/drift status."""
    try:
        tree = get_lineage_tree(ref=ref, recipes_dir=recipes_dir)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json({"ok": True, **tree.model_dump(mode="json")})
    else:
        for root_node in tree.roots:
            _print_lineage_node(root_node)


@app.command("sync-check", rich_help_panel=_PANEL_CATALOG)
def sync_check_cmd(
    ref: str | None = typer.Argument(
        None,
        help="Optional recipe name or 4-level coordinate to check derivative drift.",
    ),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit with code 1 if any derivative is drifted or orphaned.",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Compare derivatives' parent_upstream_ref against their parent's current upstream_ref."""
    try:
        entries = check_derivative_drift(ref=ref, recipes_dir=recipes_dir)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    drifted_count = sum(1 for e in entries if e.status == "drifted")
    orphaned_count = sum(1 for e in entries if e.status == "orphaned")
    in_sync_count = sum(1 for e in entries if e.status == "in_sync")
    all_synced = drifted_count == 0 and orphaned_count == 0

    if json_output:
        _emit_json(
            {
                "ok": all_synced,
                "count": len(entries),
                "drifted_count": drifted_count,
                "orphaned_count": orphaned_count,
                "in_sync_count": in_sync_count,
                "entries": [e.model_dump(mode="json") for e in entries],
            }
        )
    else:
        if not entries:
            typer.echo("No derivatives found.")
        for entry in entries:
            typer.echo(f"[{entry.status.upper()}] {entry.coord} -> {entry.reason}")

    if strict and not all_synced:
        raise typer.Exit(code=1)


@app.command("rebase", rich_help_panel=_PANEL_CATALOG)
def rebase_cmd(
    ref: str = typer.Argument(
        ...,
        help="Derivative recipe name, slug, 4-level coordinate, or path to agpkg.toml.",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Atomically rebase a derivative recipe onto its parent's current upstream_ref SHA."""
    try:
        result = rebase_derivative(ref, recipes_dir=recipes_dir)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    else:
        before_ref = str(result.get("before_upstream_ref", ""))[:12] or "(none)"
        after_ref = str(result.get("after_upstream_ref", ""))[:12] or "(none)"
        if result.get("changed"):
            typer.echo(
                f"Rebased {result['coord']} onto {result['parent_coord']} "
                f"({before_ref} -> {after_ref})"
            )
        else:
            typer.echo(
                f"{result['coord']} is already in sync with {result['parent_coord']} ({after_ref})"
            )


@bridge_app.command("responses")
def bridge_responses_cmd(
    upstream_base_url: str = typer.Option(
        "https://api.deepseek.com",
        "--upstream-base-url",
        help="Upstream OpenAI Chat Completions base URL (e.g. https://api.deepseek.com).",
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Loopback bind host (127.0.0.1, localhost, or ::1).",
    ),
    port: int = typer.Option(
        0,
        "--port",
        help="Loopback bind port (0 selects an ephemeral port).",
    ),
    model: str = typer.Option(
        "deepseek-flash",
        "--model",
        help="Upstream Chat Completions model name (overrides requested Codex model names).",
    ),
    api_key_env: str = typer.Option(
        "DEEPSEEK_API_KEY",
        "--api-key-env",
        help="Environment variable supplying fallback upstream API key if header is absent.",
    ),
) -> None:
    """Start local OpenAI Responses API -> Chat Completions loopback bridge (for Codex CLI)."""
    _run_bridge_cli(
        run_responses_bridge,
        api_key_env=api_key_env,
        upstream_base_url=upstream_base_url,
        host=host,
        port=port,
        default_model=model,
        override_model=model,
    )


@bridge_app.command("gemini")
def bridge_gemini_cmd(
    upstream_base_url: str = typer.Option(
        "https://api.deepseek.com/v1",
        "--upstream-base-url",
        help="Upstream OpenAI Chat Completions base URL (e.g. https://api.deepseek.com/v1).",
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Loopback bind host (127.0.0.1, localhost, or ::1).",
    ),
    port: int = typer.Option(
        0,
        "--port",
        help="Loopback bind port (0 selects an ephemeral port).",
    ),
    model: str = typer.Option(
        "deepseek-flash",
        "--model",
        help="Upstream Chat Completions model name (overrides requested Gemini model names).",
    ),
    api_key_env: str = typer.Option(
        "DEEPSEEK_API_KEY",
        "--api-key-env",
        help="Environment variable supplying fallback upstream API key if header is absent.",
    ),
) -> None:
    """Start local Gemini REST -> Chat Completions loopback bridge (for Antigravity CLI)."""
    _run_bridge_cli(
        run_gemini_bridge,
        api_key_env=api_key_env,
        upstream_base_url=upstream_base_url,
        host=host,
        port=port,
        default_model=model,
        override_model=model,
    )


@app.command("quickstart", rich_help_panel=_PANEL_CORE)
def quickstart_cmd(
    target: Annotated[
        Path,
        typer.Option("--target", help="Target project root to initialize (refuses $HOME)."),
    ] = Path("."),
    harness: str = typer.Option(
        "auto",
        "--harness",
        help="Harness selection: auto | all | comma-separated harness names.",
    ),
    model_profile: str | None = typer.Option(
        None,
        "--model-profile",
        help="Model profile (defaults to active profile from `agpkg profile use`).",
    ),
    bootloader: bool = typer.Option(
        True,
        "--bootloader/--no-bootloader",
        help="Generate reusable agpkg-runner bootloader subagents.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Zero-friction project-local setup + ready-to-paste 1-prompt onboarding snippets."""
    raw_harness = harness.strip().lower()
    explicit_harnesses: list[HarnessName] | None = None
    all_harnesses = False
    if raw_harness == "auto":
        explicit_harnesses = None
    elif raw_harness == "all":
        all_harnesses = True
    else:
        explicit_harnesses = _parse_harnesses(harness)

    try:
        effective_profile = model_profile or get_active_profile_name()
        result = run_quickstart(
            target,
            harnesses=explicit_harnesses,
            model_profile=effective_profile,
            bootloader=bootloader,
            all_harnesses=all_harnesses,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    else:
        typer.echo(
            f"Quickstart initialized under {result['target_root']} "
            f"(harnesses={','.join(result['selected_harnesses'])}, "
            f"recipes={result['available_recipes_count']})"
        )
        typer.echo("\n--- Copy-Paste 1-Prompt Starter (universal) ---")
        typer.echo(result["one_prompt_templates"]["universal"])


@app.command("sync", rich_help_panel=_PANEL_PROJECT)
def sync_cmd(
    target: Annotated[
        Path | None,
        typer.Option("--target", help="Target project directory containing agpkg.project.toml."),
    ] = None,
    manifest: Annotated[
        Path | None,
        typer.Option("--manifest", help="Optional explicit path to agpkg.project.toml."),
    ] = None,
    frozen: bool = typer.Option(
        False,
        "--frozen",
        help="Fail closed if workspace drifted from agpkg.lock.json (never rewrites lockfile).",
    ),
    install_envs: bool = typer.Option(
        False,
        "--install-envs",
        help="Also provision missing upstream environments under $AGPKG_HOME/envs.",
    ),
    bootloaders: bool = typer.Option(
        True,
        "--bootloaders/--no-bootloaders",
        help="Sync project-local harness bootloaders declared in [defaults].harnesses.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate manifest, collisions, and lock parity without writing files.",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Reconcile project agent environment against agpkg.project.toml & agpkg.lock.json."""
    effective_target = (
        target
        if target is not None
        else (manifest.expanduser().resolve().parent if manifest is not None else Path("."))
    )
    try:
        result = sync_project(
            effective_target,
            manifest_path=manifest,
            frozen=frozen,
            install_envs=install_envs,
            init_bootloaders=bootloaders,
            dry_run=dry_run,
            recipes_dir=recipes_dir,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        mode_tag = " [DRY-RUN]" if dry_run else (" [FROZEN]" if frozen else "")
        typer.echo(
            f"Synced project {result['project_name']!r}{mode_tag}: "
            f"{result['entry_count']} entry(s) -> {result['lock_path']}"
        )
        for warn in result.get("platform_warnings", []):
            typer.echo(f"  [WARN] {warn['coord']}: {warn['note']}", err=True)


@app.command("status", rich_help_panel=_PANEL_PROJECT)
def status_cmd(
    target: Annotated[
        Path,
        typer.Option("--target", help="Target project directory to inspect."),
    ] = Path("."),
    manifest: Annotated[
        Path | None,
        typer.Option("--manifest", help="Optional explicit path to agpkg.project.toml."),
    ] = None,
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Show a single-glance status dashboard of project manifest, lock, envs, and recent runs."""
    try:
        result = project_status(
            target,
            manifest_path=manifest,
            recipes_dir=recipes_dir,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return
    if json_output:
        _emit_json(result)
    else:
        man = result["manifest"]
        iso_mode = result["isolation_runtime"].get("mode") or "native"
        typer.echo(
            f"agpkg status ({result['target_root']}) | "
            f"profile={result['active_profile']} | isolation={iso_mode}"
        )
        typer.echo(f"  manifest: {man['lock_state']} ({man['manifest_path']})")
        if man.get("drifts"):
            for drift in man["drifts"]:
                typer.echo(f"    drift: {drift}", err=True)
        typer.echo(f"  installed envs: {len(result['installed_envs'])}")
        for env_item in result["installed_envs"]:
            typer.echo(f"    - {env_item['name']} ({env_item['version']})")
        typer.echo(f"  recent runs: {len(result['recent_runs'])}")
        for run_item in result["recent_runs"][:5]:
            typer.echo(
                f"    - {run_item['run_id']} [{run_item['status']}] "
                f"{run_item['agent_name']} ({run_item['sandbox']})"
            )


@app.command("run", rich_help_panel=_PANEL_CORE)
def run_cmd(
    ref: str = typer.Argument(
        ...,
        help="Workflow ref (<pkg>, <pkg>::<role>, 4-part coord[@<role>], or agpkg.toml).",
    ),
    target: Annotated[
        Path,
        typer.Option("--target", help="Target project directory (refuses $HOME)."),
    ] = Path("."),
    task: str = typer.Option(
        "",
        "--task",
        help="Task prompt forwarded to the isolated harness subagent.",
    ),
    harness: str | None = typer.Option(
        None,
        "--harness",
        help="Harness CLI to invoke: claude | agy | codex | dsh (auto-detected if omitted).",
    ),
    model_profile: str | None = typer.Option(
        None,
        "--profile",
        "--model-profile",
        help="Model profile (defaults to agpkg.project.toml or active profile).",
    ),
    sandbox: str | None = typer.Option(
        None,
        "--sandbox",
        help="Isolation mode override: native | none.",
    ),
    auto_env: bool = typer.Option(
        False,
        "--auto-env",
        help="Automatically install missing upstream env before running.",
    ),
    no_freeze: bool = typer.Option(
        False,
        "--no-freeze",
        help="Skip pre-execution SHA-256 freeze checkpoint.",
    ),
    no_verify: bool = typer.Option(
        False,
        "--no-verify",
        help="Skip post-execution deterministic verification gate.",
    ),
    keep_workspace: bool = typer.Option(
        False,
        "--keep-workspace",
        help="Keep isolated worktree and artifacts after finishing.",
    ),
    strict_platform: bool = typer.Option(
        False,
        "--strict-platform",
        help="Fail closed if recipe platforms do not include the current host OS.",
    ),
    all_stages: bool | None = typer.Option(
        None,
        "--all-stages/--single-stage",
        help=(
            "Run the full multi-stage Playbook DAG when no role is specified "
            "(defaults to multi-stage for multi-role workflows)."
        ),
    ),
    auto_bridge: bool = typer.Option(
        True,
        "--auto-bridge/--no-auto-bridge",
        help=(
            "Automatically manage an ephemeral loopback Responses/Gemini bridge when "
            "codex or agy targets a Chat Completions provider (e.g. DeepSeek)."
        ),
    ),
    engine: Literal["playbook", "native"] = typer.Option(
        "playbook",
        "--engine",
        help=(
            "Execution engine: 'playbook' (multi-stage harness subagent DAG) or "
            "'native' (true upstream openevolve-run engine inside isolated worktree)."
        ),
    ),
    iterations: int = typer.Option(
        5,
        "--iterations",
        min=1,
        help="Evolution iterations for `--engine native` OpenEvolve runs.",
    ),
    timeout: float = typer.Option(
        600.0,
        "--timeout",
        help="Per-stage harness execution timeout in seconds.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Compute and display full isolated execution plan without running anything.",
    ),
    run_id: str | None = typer.Option(
        None,
        "--run-id",
        help="Optional explicit run ID.",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Run an isolated single-role or full multi-stage Playbook DAG workflow."""
    try:
        result = execute_agent_run(
            ref,
            target_root=target,
            task=task,
            harness=harness,
            model_profile=model_profile,
            sandbox=sandbox,
            auto_env=auto_env,
            no_freeze=no_freeze,
            no_verify=no_verify,
            keep_workspace=keep_workspace,
            strict_platform=strict_platform,
            all_stages=all_stages,
            auto_bridge=auto_bridge,
            engine=engine,
            engine_iterations=iterations,
            timeout_s=timeout,
            dry_run=dry_run,
            run_id=run_id,
            recipes_dir=recipes_dir,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    elif dry_run:
        mode_tag = (
            "native-engine"
            if result.get("engine") == "native"
            else ("multi-stage" if result.get("multi_stage") else "single-stage")
        )
        bridge_note = (
            f", auto_bridge={result['auto_bridge']}" if result.get("auto_bridge") else ""
        )
        typer.echo(
            f"[DRY-RUN] {result['coord']} ({mode_tag}, harness={result['harness']}, "
            f"model={result['resolved_model']}, sandbox={result['effective_sandbox']}{bridge_note})"
        )
        typer.echo(f"  steps: {' -> '.join(result['steps'])}")
        for warn in result.get("platform_warnings", []):
            typer.echo(f"  [WARN] {warn['note']}", err=True)
    else:
        for warn in result.get("platform_warnings", []):
            typer.echo(f"[WARN] {warn['note']}", err=True)
        status = "PASS" if result["ok"] else "FAIL"
        bridge_note = (
            f", auto_bridge={result['auto_bridge']}" if result.get("auto_bridge") else ""
        )
        engine_note = ", engine=native" if result.get("engine") == "native" else ""
        typer.echo(
            f"[{status}] run={result['run_id']} ({result['coord']}, "
            f"harness={result['harness']}{engine_note}, rc={result['harness_returncode']}"
            f"{bridge_note}, duration={result.get('duration_s', 0)}s)"
        )
        if result.get("multi_stage") and result.get("stages"):
            for idx, st in enumerate(result["stages"], start=1):
                st_status = "OK" if st.get("ok") else "FAIL"
                kind = st.get("kind")
                if kind == "role":
                    ro_tag = "ro" if st.get("readonly") else "rw"
                    typer.echo(
                        f"  [{idx}] role={st.get('role_id') or 'default'} ({ro_tag}) "
                        f"status={st_status} rc={st.get('returncode')} "
                        f"model={st.get('resolved_model')} ({st.get('duration_s')}s)"
                    )
                elif kind == "native_engine":
                    typer.echo(
                        f"  [{idx}] native={st.get('engine')} "
                        f"status={st_status} rc={st.get('returncode')} "
                        f"model={st.get('resolved_model')} ({st.get('duration_s')}s)"
                    )
                elif kind == "freeze":
                    err_suffix = (
                        f" error={st['error']}" if not st.get("ok") and st.get("error") else ""
                    )
                    typer.echo(
                        f"  [{idx}] freeze status={st_status} "
                        f"protected={st.get('protected_file_count', 0)} "
                        f"({st.get('duration_s')}s){err_suffix}"
                    )
                else:
                    typer.echo(
                        f"  [{idx}] {kind} status={st.get('status') or st_status} "
                        f"({st.get('duration_s')}s)"
                    )
        stdout_excerpt = str(result.get("stdout_excerpt") or "").strip()
        if stdout_excerpt:
            typer.echo(stdout_excerpt)
        if not result["ok"]:
            stderr_excerpt = str(result.get("stderr_excerpt") or "").strip()
            if stderr_excerpt:
                typer.echo(stderr_excerpt, err=True)
            ver = result.get("verification")
            if isinstance(ver, dict) and not ver.get("ok"):
                detail = ver.get("detail") or ver.get("status") or "verification failed"
                typer.echo(f"[VERIFY] {ver.get('status')}: {detail}", err=True)

    if not dry_run and not result.get("ok"):
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# agpkg flow {validate, format, render, decompile, compile, run}
# ---------------------------------------------------------------------------


@flow_app.command("validate")
def flow_validate_cmd(
    flow_file: Annotated[
        Path, typer.Argument(help="Path to a .flow.md workflow file.")
    ],
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Validate a FLOW.md document, provenance references, and nested workflow graph."""
    try:
        if flow_file.is_symlink():
            raise RecipeValidationError(
                f"Nested flow symlink is disallowed for security: {flow_file}"
            )
        doc = load_flow_md(flow_file, resolve_recipes=True, recipes_dir=recipes_dir)
        visited = detect_flow_cycles(flow_file, recipes_dir=recipes_dir, entry_doc=doc)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    resolved_coords = dedupe_preserve_order(
        [
            ref.canonical
            for ref in doc.all_refs()
            if ref.primitive in ("agent", "workflow") and not ref.is_nested_flow
        ]
    )
    payload: dict[str, Any] = {
        "ok": True,
        "name": doc.name,
        "provenance": doc.provenance,
        "agpkg_flow": doc.agpkg_flow,
        "harnesses": list(doc.harnesses),
        "steps_count": len(doc.steps),
        "total_steps": len(doc.all_steps()),
        "hooks_count": len(doc.hooks),
        "resolved_coords": resolved_coords,
        "nested_flows": [str(p) for p in visited[1:]],
    }
    if json_output:
        _emit_json(payload)
    else:
        typer.echo(
            f"[OK] {doc.name} ({doc.provenance}) — "
            f"steps={len(doc.steps)}, hooks={len(doc.hooks)}, "
            f"nested={len(visited) - 1}"
        )


@flow_app.command("format")
def flow_format_cmd(
    flow_file: Annotated[
        Path, typer.Argument(help="Path to a .flow.md workflow file.")
    ],
    canonical: bool = typer.Option(
        False,
        "--canonical",
        help="Emit full 4-level canonical provenance coordinates for all resolved refs.",
    ),
    in_place: bool = typer.Option(
        False,
        "--in-place",
        help="Atomically overwrite the input .flow.md file in place.",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
) -> None:
    """Format a FLOW.md file into canonical token-efficient Markdown."""
    try:
        if in_place and flow_file.is_symlink():
            raise RecipeValidationError(
                f"Refusing to overwrite symlinked flow file in-place: {flow_file}"
            )
        doc = load_flow_md(flow_file, resolve_recipes=True, recipes_dir=recipes_dir)
        formatted = format_flow_md(doc, canonical_refs=canonical)
        if in_place:
            atomic_write_text(flow_file, formatted)
    except AgpkgError as exc:
        _handle_error(exc, json_output=False)
        return

    if in_place:
        typer.echo(f"Formatted {flow_file} (canonical={canonical})")
    else:
        typer.echo(formatted, nl=False)


_VALID_FLOW_LANGS: frozenset[str] = frozenset({"zh", "en"})
_VALID_EXECUTION_MODES: frozenset[str] = frozenset({"auto", "cross-harness", "native-subagent"})
_CATALOG_FORBIDDEN_KEY_RE = re.compile(
    r"(?i)(?:key|token|secret|password|passwd|auth|credential)"
)
_MAX_CATALOG_JSON_BYTES = 2 * 1024 * 1024


def _normalize_flow_lang(lang: str) -> Literal["zh", "en"]:
    cleaned = (lang or "zh").strip().lower()
    if cleaned not in _VALID_FLOW_LANGS:
        raise RecipeValidationError("Unsupported --lang value; expected 'zh' or 'en'.")
    return cleaned  # type: ignore[return-value]


def _normalize_execution_mode(mode: str | None) -> str | None:
    if mode is None:
        return None
    cleaned = mode.strip().lower()
    if not cleaned:
        return None
    if cleaned not in _VALID_EXECUTION_MODES:
        allowed = ", ".join(sorted(_VALID_EXECUTION_MODES))
        raise RecipeValidationError(
            f"Unsupported --execution-mode value; expected one of: {allowed}"
        )
    return cleaned


def _validate_catalog_value(val: Any) -> Any:
    if isinstance(val, str):
        if has_likely_raw_secret(val) or redact_secrets(val) != val:
            raise RecipeValidationError(
                "Refusing secret-like value inside --catalog-json; catalog must be non-secret."
            )
        return val
    if isinstance(val, list):
        return [_validate_catalog_value(item) for item in val]
    if isinstance(val, dict):
        cleaned: dict[str, Any] = {}
        for k, v in val.items():
            key_str = str(k)
            if _CATALOG_FORBIDDEN_KEY_RE.search(key_str):
                raise RecipeValidationError(
                    f"Refusing sensitive key {key_str!r} inside --catalog-json."
                )
            cleaned[key_str] = _validate_catalog_value(v)
        return cleaned
    if val is None or isinstance(val, (bool, int, float)):
        return val
    raise RecipeValidationError("Unsupported value type inside --catalog-json.")


def _load_catalog_json(catalog_path: Path | None) -> dict[str, Any] | None:
    if catalog_path is None:
        return None
    raw_path = catalog_path.expanduser()
    cur = Path("/") if raw_path.is_absolute() else Path(".")
    for part in raw_path.parts:
        if part in ("", "/"):
            continue
        cur = cur / part
        if str(cur) not in ("/var", "/tmp", "/etc") and cur.is_symlink():
            raise RecipeValidationError(
                f"Refusing symlinked --catalog-json path component: {cur}"
            )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(raw_path, flags)
    except OSError as exc:
        raise RecipeValidationError(f"Failed to open --catalog-json {raw_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RecipeValidationError(f"--catalog-json must be a regular file: {raw_path}")
        if st.st_size > _MAX_CATALOG_JSON_BYTES:
            raise RecipeValidationError(
                f"--catalog-json exceeds max size ({_MAX_CATALOG_JSON_BYTES} bytes)"
            )
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = json.loads(fh.read())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecipeValidationError(f"Failed to read --catalog-json {raw_path}: {exc}") from exc
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)

    if not isinstance(data, dict):
        raise RecipeValidationError("--catalog-json root must be a JSON object.")
    sanitized: dict[str, Any] = {}
    for section in ("harnesses", "models", "profiles"):
        if section in data and data[section] is not None:
            sec_val = data[section]
            if not isinstance(sec_val, list):
                raise RecipeValidationError(
                    f"--catalog-json section {section!r} must be a JSON array."
                )
            sanitized[section] = _validate_catalog_value(sec_val)
        else:
            sanitized[section] = []
    return sanitized


def _call_with_supported_kwargs(
    fn: Any,
    *args: Any,
    required_kwargs: dict[str, Any] | None = None,
    optional_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Invoke `fn` forwarding `optional_kwargs` whenever accepted by the target signature."""
    kwargs = dict(required_kwargs or {})
    if optional_kwargs:
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            accepts_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if accepts_varkw:
                kwargs.update(optional_kwargs)
            else:
                for k, v in optional_kwargs.items():
                    if k in params:
                        kwargs[k] = v
        except (TypeError, ValueError):
            kwargs.update(optional_kwargs)
    return fn(*args, **kwargs)


@flow_app.command("render")
def flow_render_cmd(
    flow_file: Annotated[
        Path, typer.Argument(help="Path to a .flow.md workflow file.")
    ],
    output: Annotated[
        Path | None,
        typer.Option("-o", "--output", help="Output HTML file path (writes to stdout if omitted)."),
    ] = None,
    title: str | None = typer.Option(None, "--title", help="Optional HTML document title."),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    lang: str = typer.Option("zh", "--lang", help="Flow Studio UI language: zh | en."),
    catalog_json: Annotated[
        Path | None,
        typer.Option(
            "--catalog-json",
            help="Optional non-secret JSON catalog {harnesses, models, profiles}.",
        ),
    ] = None,
    embedded: bool = typer.Option(
        False,
        "--embedded",
        help="Render embedded iframe studio mode (posts agpkg-flow-studio:change on edits).",
    ),
    to_stdout: bool = typer.Option(
        False,
        "--stdout",
        help="Write rendered HTML directly to stdout (mutually exclusive with -o/--output).",
    ),
) -> None:
    """Render a FLOW.md document to an interactive, self-contained offline HTML Studio."""
    try:
        if to_stdout and output is not None:
            raise RecipeValidationError("Pass either -o/--output or --stdout, not both.")
        lang_norm = _normalize_flow_lang(lang)
        runtime_catalog = _load_catalog_json(catalog_json)
        registry = list_registry(recipes_dir=recipes_dir)
        doc = load_flow_md(
            flow_file,
            resolve_recipes=True,
            recipes_dir=recipes_dir,
            registry=registry,
        )
        compile_fn = (
            importlib.import_module("agpkg.flow.html_compiler").compile_flow_html
            if id(compile_flow_html) in _LAZY_CALLABLE_IDS
            else compile_flow_html
        )
        html_text = _call_with_supported_kwargs(
            compile_fn,
            doc,
            required_kwargs={"title": title, "recipes_dir": recipes_dir, "registry": registry},
            optional_kwargs={
                "lang": lang_norm,
                "runtime_catalog": runtime_catalog,
                "embedded": embedded,
            },
        )
        if output is not None:
            if output.is_symlink():
                raise RecipeValidationError(f"Refusing to overwrite symlinked output: {output}")
            write_redacted_text(output, html_text)
    except AgpkgError as exc:
        _handle_error(exc, json_output=False)
        return

    if output is not None:
        typer.echo(f"Rendered {doc.name!r} -> {output}")
    else:
        typer.echo(html_text, nl=False)


@flow_app.command("decompile")
def flow_decompile_cmd(
    html_file: Annotated[
        Path, typer.Argument(help="Path to a rendered Flow Studio .html file.")
    ],
    output: Annotated[
        Path | None,
        typer.Option("-o", "--output", help="Output .flow.md file path (stdout if omitted)."),
    ] = None,
    canonical: bool = typer.Option(
        False,
        "--canonical",
        help="Emit full 4-level canonical provenance coordinates.",
    ),
) -> None:
    """Decompile an interactive Flow Studio HTML file back to canonical FLOW.md Markdown."""
    try:
        if not html_file.is_file():
            raise RecipeValidationError(f"HTML file not found: {html_file}")
        try:
            html_text = html_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RecipeValidationError(f"Failed to read HTML file {html_file}: {exc}") from exc
        doc = decompile_flow_html(html_text)
        formatted = format_flow_md(doc, canonical_refs=canonical)
        if output is not None:
            if output.is_symlink():
                raise RecipeValidationError(f"Refusing to overwrite symlinked output: {output}")
            atomic_write_text(output, formatted)
    except AgpkgError as exc:
        _handle_error(exc, json_output=False)
        return

    if output is not None:
        typer.echo(f"Decompiled {doc.name!r} -> {output}")
    else:
        typer.echo(formatted, nl=False)


@flow_app.command("compile")
def flow_compile_cmd(
    flow_file: Annotated[
        Path, typer.Argument(help="Path to a .flow.md workflow file.")
    ],
    harness: str = typer.Option(
        "all",
        "--harness",
        help="Target harness protocol: all | claude | agy | codex | dsh.",
    ),
    out_dir: Annotated[
        Path | None,
        typer.Option("--out-dir", help="Optional directory to write compiled protocol files."),
    ] = None,
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Compile a FLOW.md workflow into compact Main-Agent orchestration protocol(s)."""
    try:
        doc = load_flow_md(flow_file, resolve_recipes=True, recipes_dir=recipes_dir)
        compiled = compile_flow_for_harness(doc, harness=harness)  # type: ignore[arg-type]
        written_files: dict[str, str] = {}
        if out_dir is not None:
            resolved_out = out_dir.expanduser()
            for h_name, proto_text in compiled.items():
                dest = resolved_out / f"{doc.name}.{h_name}.md"
                if dest.is_symlink():
                    raise RecipeValidationError(f"Refusing to overwrite symlinked file: {dest}")
                atomic_write_text(dest, proto_text)
                written_files[h_name] = str(dest)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(
            {
                "ok": True,
                "name": doc.name,
                "provenance": doc.provenance,
                "harnesses": compiled,
                "files": written_files,
            }
        )
    elif out_dir is not None:
        for h_name, dest_str in written_files.items():
            typer.echo(f"[{h_name}] {dest_str}")
    else:
        if len(compiled) == 1:
            typer.echo(next(iter(compiled.values())), nl=False)
        else:
            for h_name, proto_text in compiled.items():
                typer.echo(f"===== {h_name} =====")
                typer.echo(proto_text, nl=False)


@flow_app.command("sync")
def flow_sync_cmd(
    target: Annotated[
        Path,
        typer.Option(
            "--target",
            help="Target project directory (initializes/syncs <target>/.agpkg; refuses $HOME).",
        ),
    ] = Path("."),
    direction: str = typer.Option(
        "auto",
        "--direction",
        help="Sync direction: auto | md-to-html | html-to-md.",
    ),
    with_example: bool = typer.Option(
        False,
        "--with-example",
        help="Seed a starter flow in custom/markdown/starter.flow.md if not present.",
    ),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    lang: str = typer.Option("zh", "--lang", help="Flow Studio UI language: zh | en."),
    catalog_json: Annotated[
        Path | None,
        typer.Option(
            "--catalog-json",
            help="Optional non-secret JSON catalog {harnesses, models, profiles}.",
        ),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Initialize & bidirectionally sync custom/markdown/*.flow.md <-> custom/webui/*.html."""
    try:
        lang_norm = _normalize_flow_lang(lang)
        runtime_catalog = _load_catalog_json(catalog_json)
        raw_target = target.expanduser()
        if raw_target.is_symlink():
            raise RecipeValidationError(f"Refusing symlinked flow workspace target: {raw_target}")
        resolved_target = guard_not_home_target(raw_target)
        if raw_target.name != ".agpkg" and (raw_target / ".agpkg").is_symlink():
            raise RecipeValidationError(
                f"Refusing symlinked flow workspace root: {raw_target / '.agpkg'}"
            )
        ws_root = get_flow_workspace_dir(resolved_target)
        sync_fn = (
            importlib.import_module("agpkg.flow.workspace").sync_flow_workspace
            if id(sync_flow_workspace) in _LAZY_CALLABLE_IDS
            else sync_flow_workspace
        )
        result = _call_with_supported_kwargs(
            sync_fn,
            ws_root,
            required_kwargs={
                "direction": direction.strip().lower(),
                "with_example": with_example,
                "recipes_dir": recipes_dir,
            },
            optional_kwargs={"lang": lang_norm, "runtime_catalog": runtime_catalog},
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    else:
        counts = result["counts"]
        typer.echo(
            f"[OK] flow workspace synced at {result['workspace_root']} "
            f"(built-in={result['built_in_agents_count']}, "
            f"md->html={counts['md_to_html']}, "
            f"html->md={counts['html_to_md']}, "
            f"noop={counts['noop']})"
        )
        for item in result["synced"]:
            typer.echo(f"  [{item['action']}] {item['name']}")


@flow_app.command("run")
def flow_run_cmd(
    flow_file: Annotated[
        Path, typer.Argument(help="Path to a .flow.md workflow file.")
    ],
    target: Annotated[
        Path,
        typer.Option("--target", help="Target git project directory (refuses $HOME)."),
    ] = Path("."),
    task: str = typer.Option("", "--task", help="Task prompt forwarded to workflow steps."),
    harness: str | None = typer.Option(
        None,
        "--harness",
        help="Harness CLI to invoke: claude | agy | codex | dsh (auto-detected if omitted).",
    ),
    model_profile: str | None = typer.Option(
        None,
        "--profile",
        "--model-profile",
        help="Model profile (defaults to agpkg.project.toml or active profile).",
    ),
    sandbox: str | None = typer.Option(
        None,
        "--sandbox",
        help="Isolation mode override: native | none.",
    ),
    auto_env: bool = typer.Option(
        False,
        "--auto-env",
        help="Automatically install missing upstream environments before running.",
    ),
    keep_workspace: bool = typer.Option(
        False,
        "--keep-workspace",
        help="Keep isolated flow worktree and artifacts after finishing.",
    ),
    timeout: float = typer.Option(
        600.0,
        "--timeout",
        help="Per-step execution timeout in seconds.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Compute and display full composable flow plan without mutating anything.",
    ),
    run_id: str | None = typer.Option(None, "--run-id", help="Optional explicit flow run ID."),
    recipes_dir: Annotated[
        Path | None,
        typer.Option("--recipes-dir", help="Optional override for recipes/ root directory."),
    ] = None,
    execution_mode: str | None = typer.Option(
        None,
        "--execution-mode",
        help="Execution mode override: auto | cross-harness | native-subagent.",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        help="Optional model identifier override for workflow steps.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Execute (or dry-run) a composable FLOW.md workflow inside one isolated git worktree."""
    try:
        mode_norm = _normalize_execution_mode(execution_mode)
        clean_model = validate_model_identifier(model, field_name="--model")
        exec_fn = (
            importlib.import_module("agpkg.flow.runtime").execute_flow
            if id(execute_flow) in _LAZY_CALLABLE_IDS
            else execute_flow
        )
        result = _call_with_supported_kwargs(
            exec_fn,
            flow_file,
            required_kwargs={
                "target_root": target,
                "task": task,
                "harness": harness,
                "model_profile": model_profile,
                "sandbox": sandbox,
                "auto_env": auto_env,
                "keep_workspace": keep_workspace,
                "timeout_s": timeout,
                "dry_run": dry_run,
                "run_id": run_id,
                "recipes_dir": recipes_dir,
            },
            optional_kwargs={
                "execution_mode": mode_norm,
                "model_override": clean_model,
            },
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    elif dry_run:
        typer.echo(
            f"[DRY-RUN] flow={result['name']} ({result['provenance']}, "
            f"harness={result['harness']}, sandbox={result['effective_sandbox']})"
        )
        typer.echo(
            f"  coords={len(result['resolved_coords'])}, "
            f"gates={len(result['gates'])}, hooks={len(result['hooks'])}"
        )
    else:
        status = (
            "NATIVE_SUBAGENT_FALLBACK"
            if result.get("status") == "NATIVE_SUBAGENT_FALLBACK"
            else ("PASS" if result["ok"] else "FAIL")
        )
        typer.echo(
            f"[{status}] flow_run={result.get('flow_run_id', '-')} ({result['name']}, "
            f"checkpoints={len(result.get('checkpoints') or [])}, "
            f"rollbacks={len(result.get('rollbacks') or [])}, "
            f"hooks_fired={len(result.get('hook_events') or [])}, "
            f"duration={result.get('duration_s', 0)}s)"
        )
        if not result["ok"] and result.get("halt_reason"):
            typer.echo(f"[HALT] {result['halt_reason']}", err=True)

    if not dry_run and not result.get("ok"):
        raise typer.Exit(code=1)


def _parse_argv_template_inputs(
    argv_template: list[str] | None,
    arg_tokens: list[str] | None,
) -> list[str]:
    tokens: list[str] = []
    if argv_template:
        for item in argv_template:
            stripped = item.strip()
            if len(argv_template) == 1 and stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise AgpkgError(f"Invalid --argv-template JSON array: {exc}") from exc
                if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
                    raise AgpkgError("--argv-template JSON must be an array of strings")
                tokens.extend(parsed)
            else:
                tokens.append(item)
    if arg_tokens:
        tokens.extend(arg_tokens)
    if not tokens:
        raise AgpkgError("At least one --arg or --argv-template token is required")
    return tokens


def _parse_env_pairs(pairs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise AgpkgError("Invalid env override; expected KEY=VAL")
        k, v = pair.split("=", 1)
        out[k.strip()] = v
    return out


@harness_app.command("list")
def harness_list_cmd(
    target: Annotated[
        Path | None,
        typer.Option("--target", help="Optional target project directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List built-in and custom registered harnesses with availability probes."""
    try:
        resolved_target = guard_not_home_target(target) if target is not None else None
        harnesses_map = list_all_harnesses(workspace_root=resolved_target)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json({"ok": True, "harnesses": harnesses_map})
        return

    for h_name, info in sorted(harnesses_map.items()):
        kind = info.get("kind") or ("builtin" if info.get("builtin", True) else "custom")
        avail = "AVAILABLE" if info.get("available") else "MISSING"
        bin_path = info.get("binary") or info.get("path") or "-"
        typer.echo(f"{h_name:<16} [{kind}] {avail}  {bin_path}")


@harness_app.command("show")
def harness_show_cmd(
    name: str = typer.Argument(..., help="Registered custom or built-in harness name."),
    target: Annotated[
        Path | None,
        typer.Option("--target", help="Optional target project directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Inspect a registered custom or built-in harness configuration."""
    cleaned = name.strip().lower()
    try:
        resolved_target = guard_not_home_target(target) if target is not None else None
        custom = get_custom_harness(cleaned)
        if custom is not None:
            payload: dict[str, Any] = {
                "ok": True,
                "kind": "custom",
                "harness": cleaned,
                "spec": custom.model_dump(mode="json"),
            }
        else:
            all_map = list_all_harnesses(workspace_root=resolved_target)
            if cleaned not in all_map:
                raise AgpkgError(f"Harness {name!r} is not registered")
            payload = {
                "ok": True,
                "kind": "builtin",
                "harness": cleaned,
                "probe": all_map[cleaned],
            }
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(payload)
    else:
        typer.echo(json.dumps(sanitize_json_value(payload), indent=2, ensure_ascii=False))


@harness_app.command("register")
def harness_register_cmd(
    name: str = typer.Argument(..., help="Custom harness slug (cannot override built-in names)."),
    binary: str = typer.Option(..., "--binary", help="Executable binary name or absolute path."),
    argv_template: Annotated[
        list[str] | None,
        typer.Option("--argv-template", help="Argv template token (repeatable) or JSON array."),
    ] = None,
    arg: Annotated[
        list[str] | None,
        typer.Option("--arg", help="Single argv template token (repeatable)."),
    ] = None,
    readonly_arg: Annotated[
        list[str] | None,
        typer.Option("--readonly-arg", help="Extra read-only mode arg (repeatable)."),
    ] = None,
    write_arg: Annotated[
        list[str] | None,
        typer.Option("--write-arg", help="Extra write mode arg (repeatable)."),
    ] = None,
    auth_env: Annotated[
        list[str] | None,
        typer.Option("--auth-env", help="Required auth env var name (repeatable)."),
    ] = None,
    env_override: Annotated[
        list[str] | None,
        typer.Option("--env-override", "--env", help="Env override KEY=VAL (repeatable)."),
    ] = None,
    version_arg: Annotated[
        list[str] | None,
        typer.Option("--version-arg", help="Version probe arg (repeatable)."),
    ] = None,
    output_format: Literal["text", "json", "jsonl"] = typer.Option(
        "text", "--output-format", help="Output parser format: text | json | jsonl."
    ),
    result_json_path: str = typer.Option(
        "", "--result-json-path", help="Dotted JSON path to extract summary."
    ),
    isolation_mode: Literal["ephemeral-run", "persistent-local"] = typer.Option(
        "ephemeral-run",
        "--isolation-mode",
        help="Isolation mode: ephemeral-run | persistent-local.",
    ),
    base_harness: str = typer.Option(
        "custom",
        "--base-harness",
        help="Base harness template: custom | claude | codex | dsh | agy | opencode.",
    ),
    fast_model: str = typer.Option("", "--fast-model", help="Model id for fast profile."),
    balanced_model: str = typer.Option("", "--balanced-model", help="Model id for balanced."),
    strong_model: str = typer.Option("", "--strong-model", help="Model id for strong profile."),
    description: str = typer.Option("", "--description", help="Human description."),
    force: bool = typer.Option(False, "--force", help="Overwrite if already registered."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Validate and register a custom CLI harness in $AGPKG_HOME/harnesses.json."""
    try:
        tokens = _parse_argv_template_inputs(argv_template, arg)
        env_map = _parse_env_pairs(env_override)
        spec_dict: dict[str, Any] = {
            "name": name,
            "transport": "cli",
            "isolation_mode": isolation_mode,
            "base_harness": base_harness.strip().lower(),
            "binary": binary,
            "argv_template": tokens,
            "readonly_args": list(readonly_arg or []),
            "write_args": list(write_arg or []),
            "auth_env_vars": list(auth_env or []),
            "env_overrides": env_map,
            "output_format": output_format,
            "result_json_path": result_json_path,
            "fast_model": fast_model,
            "balanced_model": balanced_model,
            "strong_model": strong_model,
            "version_args": list(version_arg) if version_arg is not None else ["--version"],
            "description": description,
        }
        saved = register_custom_harness(spec_dict, force=force)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    payload = {"ok": True, "spec": saved.model_dump(mode="json")}
    if json_output:
        _emit_json(payload)
    else:
        typer.echo(f"[REGISTERED] harness={saved.name} ({saved.binary}, {saved.isolation_mode})")


@harness_app.command("isolate")
def harness_isolate_cmd(
    name: Annotated[
        str | None,
        typer.Argument(help="Isolated custom harness name (omit when passing --all)."),
    ] = None,
    from_base: str = typer.Option(
        "custom",
        "--from",
        help="Template harness: dsh | claude | codex | agy | opencode | custom.",
    ),
    binary: str = typer.Option("", "--binary", help="Explicit binary path or name."),
    mode: Literal["persistent-local", "ephemeral-run"] = typer.Option(
        "persistent-local",
        "--mode",
        help="Isolation mode: persistent-local | ephemeral-run.",
    ),
    description: str = typer.Option("", "--description", help="Human description."),
    force: bool = typer.Option(False, "--force", help="Overwrite if already registered."),
    all_harnesses: bool = typer.Option(
        False,
        "--all",
        help="Auto-detect and provision isolated 0700 harnesses for all available local CLIs.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Provision 0700 local isolated harness(es) under $AGPKG_HOME/harnesses/<name>/{bin,home}."""
    try:
        if all_harnesses:
            if name is not None and name.strip():
                raise RecipeValidationError("Pass either a harness name or --all, not both.")
            auto_payload = auto_isolate_local_harnesses(mode=mode, force=force)
            if json_output:
                _emit_json(auto_payload)
            else:
                iso_str = ",".join(auto_payload["isolated"]) or "-"
                skip_str = ",".join(auto_payload["skipped_existing"]) or "-"
                miss_str = ",".join(auto_payload["missing"]) or "-"
                typer.echo(
                    f"[AUTO-ISOLATED] isolated={iso_str} skipped={skip_str} missing={miss_str}"
                )
            return

        cleaned_name = (name or "").strip()
        if not cleaned_name:
            raise RecipeValidationError("Provide a harness name or pass --all.")
        spec = provision_isolated_harness(
            cleaned_name,
            base_harness=from_base.strip().lower(),
            binary=binary,
            isolation_mode=mode,
            description=description,
            force=force,
        )
        h_dir = str(get_isolated_harness_dir(spec.name))
        bin_dir = str(get_isolated_harness_bin_dir(spec.name))
        home_dir = str(get_isolated_harness_home_dir(spec.name))
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    payload = {
        "ok": True,
        "spec": spec.model_dump(mode="json"),
        "harness_dir": h_dir,
        "bin_dir": bin_dir,
        "home_dir": home_dir,
    }
    if json_output:
        _emit_json(payload)
    else:
        typer.echo(f"[ISOLATED] harness={spec.name} dir={h_dir} mode={spec.isolation_mode}")


@harness_app.command("install")
def harness_install_cmd(
    name: Annotated[
        str | None,
        typer.Argument(
            help="Standalone harness to install: dsh | claude | codex | opencode (omit with --all)."
        ),
    ] = None,
    all_harnesses: bool = typer.Option(
        False,
        "--all",
        help="Install all supported standalone harnesses into $AGPKG_HOME/harnesses/.",
    ),
    version: str | None = typer.Option(
        None,
        "--version",
        help="Optional npm package version or tag (single harness only).",
    ),
    mode: Literal["persistent-local", "ephemeral-run"] = typer.Option(
        "persistent-local",
        "--mode",
        help="Isolation mode: persistent-local | ephemeral-run.",
    ),
    force: bool = typer.Option(
        False, "--force", help="Reinstall even if managed binary already exists."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Install standalone harness(es) into $AGPKG_HOME/harnesses/<name>/{pkg,bin,home}."""
    try:
        if all_harnesses:
            if name is not None and name.strip():
                raise RecipeValidationError("Pass either a harness name or --all, not both.")
            if version is not None and version.strip():
                raise RecipeValidationError("Pass --version only for a single harness, not --all.")
            payload = install_all_isolated_harnesses(mode=mode, force=force)
        else:
            cleaned_name = (name or "").strip().lower()
            if not cleaned_name:
                raise RecipeValidationError("Provide a harness name or pass --all.")
            payload = install_isolated_harness(
                cleaned_name,
                version=version,
                mode=mode,
                force=force,
            )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(payload)
    elif all_harnesses:
        inst = ",".join(payload.get("installed") or []) or "-"
        keep = ",".join(payload.get("already_installed") or []) or "-"
        fail_names = ",".join(item.get("harness", "") for item in (payload.get("failed") or []))
        typer.echo(
            f"[HARNESS-INSTALL] installed={inst} existing={keep} failed={fail_names or '-'}"
        )
    else:
        typer.echo(
            f"[INSTALLED] harness={payload.get('harness')} "
            f"status={payload.get('status')} binary={payload.get('binary')}"
        )

    if not payload.get("ok"):
        raise typer.Exit(code=1)


@home_app.command("info")
def home_info_cmd(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Inspect active $AGPKG_HOME contents without reading or exposing secrets."""
    try:
        payload = inspect_agpkg_home(get_agpkg_home())
        payload = {"ok": True, **payload}
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(payload)
    else:
        typer.echo(
            f"agpkg_home={payload.get('path')} exists={payload.get('exists')} "
            f"envs={len(payload.get('envs') or [])} "
            f"harnesses={len(payload.get('harnesses') or [])} "
            f"isolated_binaries={len(payload.get('isolated_binaries') or [])} "
            f"profiles={len(payload.get('profiles') or [])} "
            f"flows={len(payload.get('flows') or [])} "
            f"active_profile={payload.get('active_profile')}"
        )


@home_app.command("import")
def home_import_cmd(
    from_dir: Annotated[
        Path,
        typer.Option(
            ...,
            "--from",
            help="Source $AGPKG_HOME directory to import non-secret assets from.",
        ),
    ],
    include: Annotated[
        list[str] | None,
        typer.Option(
            "--include",
            help=(
                "Sections to import: comma-separated or repeatable "
                "(profiles,harnesses,envs,flows)."
            ),
        ),
    ] = None,
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Overwrite conflicting entries in target $AGPKG_HOME.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Safely import profiles, isolated harnesses, envs, and flows from another $AGPKG_HOME."""
    try:
        raw_items = include if include else ["profiles,harnesses,envs,flows"]
        sections: list[str] = []
        for entry in raw_items:
            for part in str(entry).split(","):
                cleaned = part.strip().lower()
                if cleaned and cleaned not in sections:
                    sections.append(cleaned)
        if not sections:
            raise RecipeValidationError(
                "At least one import section must be specified "
                "(profiles, harnesses, envs, flows)."
            )
        payload = import_agpkg_home(
            from_dir.expanduser(),
            get_agpkg_home(),
            include=tuple(sections),
            overwrite=overwrite,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(payload)
    else:
        imp = payload.get("imported") or {}
        typer.echo(
            f"[IMPORTED] source={payload.get('source')} -> target={payload.get('target')} "
            f"profiles={len(imp.get('profiles') or [])} "
            f"harnesses={len(imp.get('harnesses') or [])} "
            f"envs={len(imp.get('envs') or [])} "
            f"flows={len(imp.get('flows') or [])}"
        )


@harness_app.command("test")
def harness_test_cmd(
    name: str = typer.Argument(..., help="Custom or built-in harness name to probe."),
    target: Annotated[
        Path | None,
        typer.Option("--target", help="Optional target project directory."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Safely probe a registered custom or built-in harness binary."""
    cleaned = name.strip().lower()
    try:
        resolved_target = guard_not_home_target(target) if target is not None else None
        if cleaned in ALL_HARNESSES:
            all_map = list_all_harnesses(workspace_root=resolved_target)
            info = all_map.get(cleaned, {})
            avail = bool(info.get("available"))
            probe_res: dict[str, Any] = {
                "ok": avail,
                "harness": cleaned,
                "available": avail,
                "path": info.get("binary") or info.get("path"),
                "version": str(info.get("version") or ""),
                "error": "" if avail else str(info.get("reason") or "not available"),
            }
        else:
            probe_res = test_custom_harness(cleaned, workspace_root=resolved_target)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(probe_res)
    else:
        st = "OK" if probe_res.get("ok") else "FAIL"
        typer.echo(
            f"[{st}] harness={probe_res.get('harness')} path={probe_res.get('path') or '-'} "
            f"version={probe_res.get('version') or '-'}"
        )
        if probe_res.get("error"):
            typer.echo(f"  error: {probe_res['error']}", err=True)

    if not probe_res.get("ok"):
        raise typer.Exit(code=1)


@harness_app.command("rm")
def harness_rm_cmd(
    name: str = typer.Argument(..., help="Custom harness name to remove."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Remove a registered custom harness (refuses built-in harnesses)."""
    cleaned = name.strip().lower()
    try:
        remove_custom_harness(cleaned)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    payload = {"ok": True, "removed": cleaned}
    if json_output:
        _emit_json(payload)
    else:
        typer.echo(f"[REMOVED] custom harness {cleaned!r}")


@app.command("dispatch", rich_help_panel=_PANEL_CORE)
def dispatch_cmd(
    task: str = typer.Option(..., "--task", help="Subagent task prompt."),
    harness: str = typer.Option("auto", "--harness", help="Harness name or 'auto'."),
    target: Annotated[
        Path,
        typer.Option("--target", help="Target git project directory (refuses $HOME)."),
    ] = Path("."),
    readonly: bool | None = typer.Option(
        None,
        "--readonly/--worktree",
        help="Use ro-snapshot (default) or isolated git-worktree.",
    ),
    profile: str = typer.Option("default", "--profile", "--model-profile", help="Model profile."),
    model: str | None = typer.Option(
        None, "--model", help="Optional explicit model identifier override."
    ),
    protect: Annotated[
        list[str] | None,
        typer.Option("--protect", help="Hash-protected path/glob (repeatable)."),
    ] = None,
    verify_cmd: str = typer.Option(
        "", "--verify-cmd", help="Verification shell command in isolated worktree."
    ),
    timeout: float = typer.Option(300.0, "--timeout", help="Execution timeout in seconds."),
    events_jsonl: bool = typer.Option(
        False, "--events-jsonl", help="Stream NDJSON events to stdout during execution."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Dispatch an ephemeral recipe-free subagent through agpkg's 5-stage isolation pipeline."""
    is_readonly = True if readonly is None else readonly
    try:
        result = dispatch_subagent(
            target_root=target,
            task=task,
            harness=harness,
            readonly=is_readonly,
            model_profile=profile,
            model_override=model,
            protect_globs=list(protect or []),
            verify_command=verify_cmd,
            timeout_s=timeout,
            emit_events_stdout=events_jsonl,
        )
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(result)
    else:
        st = "OK" if result.get("ok") else "FAIL"
        typer.echo(
            f"[{st}] run_id={result.get('run_id')} harness={result.get('harness')} "
            f"mode={result.get('mode')} status={result.get('status')}"
        )
        if result.get("summary"):
            typer.echo(str(result["summary"]))
        if result.get("error"):
            typer.echo(f"[ERROR] {result['error']}", err=True)

    if not result.get("ok"):
        raise typer.Exit(code=1)


@runs_app.command("list")
def runs_list_cmd(
    status: str | None = typer.Option(None, "--status", help="Filter by status (e.g. RUNNING)."),
    limit: int = typer.Option(50, "--limit", help="Maximum number of run summaries."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List active and historical runs under $AGPKG_HOME/runs (newest first)."""
    try:
        runs = list_runs(status=status, limit=limit)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    payload = {"ok": True, "runs": runs, "total": len(runs)}
    if json_output:
        _emit_json(payload)
    else:
        for item in runs:
            typer.echo(
                f"{item['run_id']}  status={item['status']}  "
                f"harness={','.join(item.get('harness') or []) or '-'}"
            )


@runs_app.command("events")
def runs_events_cmd(
    run_id: str = typer.Argument(..., help="Target run_id or flow_run_id."),
    since: int = typer.Option(0, "--since", help="Only return events with seq > since."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Read secret-redacted JSONL lifecycle events for a run."""
    try:
        validated = validate_run_id(run_id)
        events = read_run_events(validated, since=since)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    payload = {"ok": True, "run_id": validated, "since": since, "events": events}
    if json_output:
        _emit_json(payload)
    else:
        for ev in events:
            typer.echo(json.dumps(sanitize_json_value(ev), ensure_ascii=False))


@app.command("cancel", rich_help_panel=_PANEL_CORE)
def cancel_cmd(
    run_id: str = typer.Argument(..., help="Active run_id to terminate."),
    cleanup: bool = typer.Option(False, "--cleanup", help="Remove temporary worktree/assets."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Cancel an active run via SIGTERM->SIGKILL and transition its state to CANCELLED."""
    try:
        res = cancel_run(run_id, cleanup=cleanup)
    except AgpkgError as exc:
        _handle_error(exc, json_output=json_output)
        return

    if json_output:
        _emit_json(res)
    else:
        typer.echo(
            f"[CANCELLED] run_id={res['run_id']} killed={res['killed_pids']} "
            f"cleaned_up={res['cleaned_up']}"
        )


_PANEL_ORDER: dict[str, int] = {
    _PANEL_CORE: 0,
    _PANEL_CATALOG: 1,
    _PANEL_PROJECT: 2,
    _PANEL_PRIMITIVES: 3,
    _PANEL_OPTIONAL: 4,
}
app.registered_commands.sort(key=lambda cmd: _PANEL_ORDER.get(cmd.rich_help_panel or "", 99))
app.registered_groups.sort(key=lambda grp: _PANEL_ORDER.get(grp.rich_help_panel or "", 99))
