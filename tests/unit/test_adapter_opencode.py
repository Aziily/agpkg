"""Comprehensive unit & contract tests for OpenCodeAdapter."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agpkg.adapters import (
    OpenCodeAdapter,
    build_opencode_run_command,
    discover_opencode_bin,
    get_adapter,
    map_opencode_permissions,
    merge_opencode_mcp_config,
    render_opencode_bootloader_files,
    resolve_model,
    resolve_opencode_model,
    restore_mcp_config,
    restore_opencode_mcp_config,
    scoped_opencode_mcp_config,
)
from agpkg.adapters.codex import render_codex_bootloader_files
from agpkg.bootloader import init_harness
from agpkg.cli import app
from agpkg.errors import RecipeValidationError
from agpkg.flow.compiler import compile_flow_for_harness
from agpkg.flow.schema import AgentStep, FlowDocument, parse_flow_ref
from agpkg.orchestrator import extract_harness_assistant_text, plan_agent_run
from agpkg.profiles import add_profile
from agpkg.quickstart import ALL_HARNESSES, build_one_prompt_templates, run_quickstart
from agpkg.schema import (
    AgentMeta,
    HarnessSpec,
    McpServerSpec,
    Recipe,
    RoleSpec,
)
from tests.helpers.adapters import make_run_state as _make_run_state

runner = CliRunner()


def _make_fake_exe(path: Path, body: str = "#!/usr/bin/env bash\necho ok\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _make_sample_recipe(recipe_dir: Path, *, with_mcp: bool = True) -> Recipe:
    (recipe_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (recipe_dir / "prompts" / "worker.md").write_text("Fix the bug cleanly.\n", encoding="utf-8")
    (recipe_dir / "prompts" / "auditor.md").write_text("Audit read-only.\n", encoding="utf-8")
    mcp_specs = (
        [
            McpServerSpec(
                name="demo-mcp",
                command="python3",
                args=["-m", "demo_mcp", "{workspace_dir}"],
                env={"RUN_ID": "{run_id}"},
            )
        ]
        if with_mcp
        else []
    )
    return Recipe(
        schema_version="1.1",
        agent=AgentMeta(name="demo-agent", version="1.0.0", description="Demo specialist"),
        harness=HarnessSpec(
            capabilities=["file_read", "file_write", "search", "shell_exec"],
            model_tier="balanced",
            max_turns=12,
        ),
        mcp=mcp_specs,
        roles=[
            RoleSpec(
                id="auditor",
                description="Read-only auditor role",
                prompt_source="local://prompts/auditor.md",
                readonly=True,
                allowed_tools=["file_read", "search"],
                phase=1,
                model_tier="fast",
            ),
            RoleSpec(
                id="worker",
                description="Writable repair worker",
                prompt_source="local://prompts/worker.md",
                readonly=False,
                allowed_tools=["file_read", "file_write", "search", "shell_exec", "mcp"],
                phase=2,
                model_tier="strong",
            ),
        ],
    )


def test_opencode_adapter_factory_and_model_resolution(tmp_path: Path) -> None:
    oc = get_adapter("opencode")
    assert isinstance(oc, OpenCodeAdapter) and oc.name == "opencode" and oc.harness == "opencode"

    assert resolve_model("fast", "opencode", "deepseek-test") == "deepseek/deepseek-flash"
    assert resolve_model("strong", "opencode", "deepseek-test") == "deepseek/deepseek-v4-pro"
    assert resolve_opencode_model("balanced", "default") == "anthropic/claude-sonnet-4-5"

    agpkg_home = tmp_path / "agpkg-home"
    add_profile(
        "my-ds",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        api_key_env="DEEPSEEK_API_KEY",
        fast_model="deepseek-flash",
        balanced_model="deepseek-flash",
        strong_model="deepseek-v4-pro",
        agpkg_home=agpkg_home,
    )
    assert (
        resolve_opencode_model("fast", "my-ds", agpkg_home=agpkg_home) == "deepseek/deepseek-flash"
    )

    with pytest.raises(RecipeValidationError, match="Unknown model_profile"):
        resolve_opencode_model("fast", "does-not-exist", agpkg_home=agpkg_home)


def test_opencode_binary_discovery_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_oc = _make_fake_exe(
        tmp_path / "bins" / "my-opencode",
        "#!/usr/bin/env bash\necho 1.19.6\n",
    )
    monkeypatch.setenv("AGPKG_OPENCODE_BIN", str(fake_oc))

    assert discover_opencode_bin() == str(fake_oc.resolve())
    assert OpenCodeAdapter.discover_binary() == str(fake_oc.resolve())


def test_opencode_permissions_and_build_command(tmp_path: Path) -> None:
    ro_perms = map_opencode_permissions(
        ["file_read", "file_write", "search", "shell_exec"],
        readonly=True,
    )
    assert ro_perms == {"edit": "deny", "write": "deny", "patch": "deny", "bash": "deny"}

    rw_perms = map_opencode_permissions(
        ["file_read", "file_write", "search", "shell_exec"],
        readonly=False,
    )
    assert rw_perms == {"*": "allow"}

    no_shell_perms = map_opencode_permissions(["file_read", "file_write"], readonly=False)
    assert no_shell_perms["bash"] == "deny"

    ws = tmp_path / "ws"
    cmd_rw = OpenCodeAdapter.build_command(
        prompt="Fix bug",
        workspace_dir=ws,
        readonly=False,
        model="deepseek/deepseek-flash",
        opencode_bin="/usr/local/bin/opencode",
    )
    assert cmd_rw == [
        "/usr/local/bin/opencode",
        "run",
        "--dir",
        str(ws),
        "--agent",
        "agpkg-runner",
        "--format",
        "json",
        "--auto",
        "--pure",
        "-m",
        "deepseek/deepseek-flash",
        "Fix bug",
    ]

    cmd_ro = build_opencode_run_command(
        prompt="Audit repo",
        workspace_dir=ws,
        readonly=True,
        opencode_bin="/usr/local/bin/opencode",
    )
    assert cmd_ro[cmd_ro.index("--agent") + 1] == "agpkg-runner-ro"
    assert "-m" not in cmd_ro


def test_opencode_bootloader_coexistence_and_non_destructive_config(tmp_path: Path) -> None:
    proj = tmp_path / "repo"
    proj.mkdir()
    existing_cfg = {
        "$schema": "https://opencode.ai/config.json",
        "instructions": ["CUSTOM.md"],
        "theme": "light",
    }
    (proj / "opencode.json").write_text(json.dumps(existing_cfg, indent=2), encoding="utf-8")

    # Codex + OpenCode coexist cleanly in AGENTS.md
    render_codex_bootloader_files(proj, bootloader=True)
    written = render_opencode_bootloader_files(proj, bootloader=True)
    assert (proj / ".opencode" / "agents" / "agpkg-runner.md").is_file()
    assert (proj / ".opencode" / "agents" / "agpkg-runner-ro.md").is_file()
    assert (proj / ".opencode" / "skills" / "agpkg" / "SKILL.md").is_file()
    assert any(p.name == "opencode.json" for p in written)

    ro_text = (proj / ".opencode" / "agents" / "agpkg-runner-ro.md").read_text(encoding="utf-8")
    assert "edit: deny" in ro_text and "write: deny" in ro_text and "bash: deny" in ro_text

    agents_md = (proj / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- BEGIN agpkg:codex -->" in agents_md
    assert "<!-- BEGIN agpkg:opencode -->" in agents_md

    oc_doc = json.loads((proj / "opencode.json").read_text(encoding="utf-8"))
    assert oc_doc["theme"] == "light"
    assert oc_doc["instructions"] == ["CUSTOM.md", "AGENTS.md"]

    proj2 = tmp_path / "repo-no-boot"
    proj2.mkdir()
    written2 = init_harness(proj2, ["opencode"], bootloader=False)
    assert not (proj2 / ".opencode" / "agents" / "agpkg-runner.md").exists()
    assert (proj2 / ".opencode" / "skills" / "agpkg" / "SKILL.md").is_file()
    assert set(written2.keys()) == {"opencode"}

    with pytest.raises(RecipeValidationError, match=r"\$HOME"):
        render_opencode_bootloader_files(Path.home())


def test_opencode_mcp_0600_backup_and_verbatim_restore(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    run_dir = tmp_path / "run"
    proj.mkdir()
    run_dir.mkdir()

    # 1. Pre-existing opencode.json: 0600 manifest + verbatim restore even on exception
    orig_oc = (
        '{\n  "theme": "solarized",\n  "mcp": {\n'
        '    "keep_me": {"type": "local", "command": ["echo", "ok"]}\n  }\n}\n'
    )
    oc_cfg = proj / "opencode.json"
    oc_cfg.write_text(orig_oc, encoding="utf-8")

    with (
        pytest.raises(RuntimeError, match="boom"),
        scoped_opencode_mcp_config(
            proj,
            run_dir,
            {"scoped-srv": {"command": "python3", "args": ["-m", "srv"], "env": {"FOO": "bar"}}},
        ) as cfg_path,
    ):
        merged = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "keep_me" in merged["mcp"]
        assert merged["mcp"]["scoped-srv"]["type"] == "local"
        assert merged["mcp"]["scoped-srv"]["command"] == ["python3", "-m", "srv"]
        assert merged["mcp"]["scoped-srv"]["environment"] == {"FOO": "bar"}
        manifest_path = run_dir / "opencode_mcp_restore.json"
        assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600
        raise RuntimeError("boom")

    assert oc_cfg.read_text(encoding="utf-8") == orig_oc

    # 2. Newly created config: removed on restore via unified restore_mcp_config
    proj_new = tmp_path / "proj-new"
    run_dir2 = tmp_path / "run2"
    proj_new.mkdir()
    run_dir2.mkdir()
    oc_path2, oc_manifest2, created2 = merge_opencode_mcp_config(
        proj_new, run_dir2, {"tmp-srv": {"command": "echo", "args": ["1"]}}
    )
    assert created2 is True and oc_path2.is_file()
    assert restore_mcp_config(oc_manifest2) is True
    assert not oc_path2.exists()

    # 3. Symlink rejection
    sym_proj = tmp_path / "sym-proj"
    sym_proj.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (sym_proj / "opencode.json").symlink_to(outside)
    with pytest.raises(RecipeValidationError, match="symlink"):
        merge_opencode_mcp_config(sym_proj, run_dir, {"s": {"command": "echo", "args": []}})


def test_mount_orchestrator_handoff_and_flow_compiler_for_opencode(tmp_path: Path) -> None:
    run_state, target, recipe_dir, _run_dir = _make_run_state(
        tmp_path,
        run_id="run-oc",
        harness=["opencode"],
        model_profile="deepseek-test",
    )
    recipe = _make_sample_recipe(recipe_dir, with_mcp=True)

    oc_art = OpenCodeAdapter().mount(recipe, run_state, target, recipe_dir)
    assert set(oc_art.agent_names) == {"agpkg-demo-agent-auditor", "agpkg-demo-agent-worker"}
    assert (target / ".opencode" / "agents" / "agpkg-demo-agent-auditor.md").is_file()
    assert (target / "opencode.json").is_file()
    assert restore_opencode_mcp_config(oc_art.mcp_restore_manifests[str(target / "opencode.json")])
    assert not (target / "opencode.json").exists()

    # Assistant text extraction for OpenCode JSON events
    oc_stdout = "\n".join(
        [
            json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
            json.dumps({"type": "text", "part": {"type": "text", "text": "Fixed bug in calc.py"}}),
            json.dumps({"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}}),
        ]
    )
    text_oc, from_env_oc = extract_harness_assistant_text("opencode", oc_stdout)
    assert from_env_oc is True and text_oc == "Fixed bug in calc.py"

    # Orchestrator dry-run planning for opencode
    plan_oc = plan_agent_run(
        "agentless::repairer",
        target_root=target,
        harness="opencode",
        model_profile="deepseek-test",
        agpkg_home=tmp_path / "agpkg-home",
    )
    assert plan_oc["harness"] == "opencode"
    assert "--agent" in plan_oc["command"] and "agpkg-runner" in plan_oc["command"]
    assert plan_oc["resolved_model"] == "deepseek/deepseek-flash"

    # Flow compiler supports opencode
    flow = FlowDocument(
        name="demo-flow",
        steps=[AgentStep(id="audit", ref=parse_flow_ref("[agent] trailofbits-skills@auditor"))],
    )
    compiled = compile_flow_for_harness(flow, harness="opencode")
    assert "--harness opencode" in compiled["opencode"]

    # Quickstart & templates cover all 5 harnesses
    assert set(ALL_HARNESSES) == {"claude", "agy", "codex", "dsh", "opencode"}
    tpls = build_one_prompt_templates(target, harnesses=["opencode"])
    assert "opencode" in tpls
    qs = run_quickstart(
        tmp_path / "qs-5",
        harnesses=["opencode"],
        agpkg_home=tmp_path / "agpkg-home",
    )
    assert qs["ok"] is True and qs["selected_harnesses"] == ["opencode"]

    # CLI prepare --harness opencode works cleanly (offline local recipe)
    git_repo = tmp_path / "git-target"
    git_repo.mkdir()
    (git_repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=git_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=git_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=git_repo, check=True)
    subprocess.run(["git", "add", "app.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=git_repo, check=True)
    env = {**os.environ, "AGPKG_HOME": str(tmp_path / "agpkg-home")}
    r_prep = runner.invoke(
        app,
        [
            "prepare",
            "coder",
            "--target",
            str(git_repo),
            "--harness",
            "opencode",
            "--json",
        ],
        env=env,
    )
    assert r_prep.exit_code == 0, r_prep.output
    prep_data = json.loads(r_prep.output)
    assert prep_data["ok"] is True
    assert Path(prep_data["boot_doc_path"]).is_file()
