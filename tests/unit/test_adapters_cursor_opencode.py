"""Comprehensive unit & contract tests for OpenCodeAdapter and CursorAdapter."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agpkg.adapters import (
    CursorAdapter,
    OpenCodeAdapter,
    build_cursor_exec_command,
    build_opencode_run_command,
    discover_cursor_bin,
    discover_opencode_bin,
    get_adapter,
    map_opencode_permissions,
    merge_cursor_mcp_config,
    merge_opencode_mcp_config,
    probe_cursor_status,
    render_cursor_bootloader_files,
    render_opencode_bootloader_files,
    resolve_cursor_model,
    resolve_model,
    resolve_opencode_model,
    restore_cursor_mcp_config,
    restore_mcp_config,
    restore_opencode_mcp_config,
    scoped_cursor_mcp_config,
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


def test_adapter_factory_and_model_resolution(tmp_path: Path) -> None:
    oc = get_adapter("opencode")
    cur = get_adapter("cursor")
    assert isinstance(oc, OpenCodeAdapter) and oc.name == "opencode" and oc.harness == "opencode"
    assert isinstance(cur, CursorAdapter) and cur.name == "cursor" and cur.harness == "cursor"

    assert resolve_model("fast", "opencode", "deepseek-test") == "deepseek/deepseek-flash"
    assert resolve_model("strong", "opencode", "deepseek-test") == "deepseek/deepseek-v4-pro"
    assert resolve_opencode_model("balanced", "default") == "anthropic/claude-sonnet-4-5"

    assert resolve_model("fast", "cursor", "default") == "auto"
    assert resolve_model("balanced", "cursor", "default") == "sonnet-4"
    assert resolve_cursor_model("strong", "deepseek-test") == "deepseek-v4-pro"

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
    assert resolve_cursor_model("strong", "my-ds", agpkg_home=agpkg_home) == "deepseek-v4-pro"

    with pytest.raises(RecipeValidationError, match="Unknown model_profile"):
        resolve_opencode_model("fast", "does-not-exist", agpkg_home=agpkg_home)
    with pytest.raises(RecipeValidationError, match="Unknown model_profile"):
        resolve_cursor_model("fast", "does-not-exist", agpkg_home=agpkg_home)


def test_binary_discovery_env_overrides_and_cursor_status_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_oc = _make_fake_exe(
        tmp_path / "bins" / "my-opencode",
        "#!/usr/bin/env bash\necho 1.19.6\n",
    )
    fake_cur = _make_fake_exe(
        tmp_path / "bins" / "my-cursor-agent",
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "--version" ]; then\n'
        '  echo "Tip: You can start the Cursor CLI with agent"\n'
        '  echo "2026.10.16-e3cb207"\n'
        'elif [ "$1" = "status" ]; then\n'
        '  echo "Not logged in"\n'
        "fi\n",
    )

    monkeypatch.setenv("AGPKG_OPENCODE_BIN", str(fake_oc))
    monkeypatch.setenv("AGPKG_CURSOR_BIN", str(fake_cur))
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)

    assert discover_opencode_bin() == str(fake_oc.resolve())
    assert OpenCodeAdapter.discover_binary() == str(fake_oc.resolve())
    assert discover_cursor_bin() == str(fake_cur.resolve())
    assert CursorAdapter.discover_binary() == str(fake_cur.resolve())

    st = probe_cursor_status(binary=str(fake_cur))
    assert st["available"] is True
    assert st["version"] == "2026.10.16-e3cb207"
    assert st["authenticated"] is False
    assert st["auth_status"] == "not_logged_in"

    monkeypatch.setenv("CURSOR_API_KEY", "cursor-test-token")
    st_env = probe_cursor_status(binary=str(fake_cur))
    assert st_env["authenticated"] is True
    assert st_env["auth_status"] == "api_key_env"

    monkeypatch.delenv("AGPKG_CURSOR_BIN", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "empty-home")
    assert probe_cursor_status(binary=None)["auth_status"] == "binary_not_found"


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


def test_cursor_build_command(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    cmd_ro = CursorAdapter.build_command(
        prompt="Audit code",
        workspace_dir=ws,
        cursor_bin="/usr/local/bin/cursor-agent",
        readonly=True,
        model="sonnet-4",
        approve_mcps=False,
    )
    assert cmd_ro == [
        "/usr/local/bin/cursor-agent",
        "-p",
        "--output-format",
        "stream-json",
        "--workspace",
        str(ws),
        "--trust",
        "--sandbox",
        "enabled",
        "--mode",
        "plan",
        "--model",
        "sonnet-4",
        "Audit code",
    ]
    assert "--force" not in cmd_ro
    assert "--approve-mcps" not in cmd_ro

    cmd_rw = build_cursor_exec_command(
        prompt="Apply patch",
        workspace_dir=ws,
        cursor_bin="/usr/local/bin/cursor-agent",
        readonly=False,
        approve_mcps=True,
        model="opus-4",
    )
    assert "--force" in cmd_rw
    assert "--mode" not in cmd_rw
    assert "--approve-mcps" in cmd_rw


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

    with pytest.raises(RecipeValidationError, match=r"\$HOME"):
        render_opencode_bootloader_files(Path.home())


def test_cursor_bootloader_project_local_and_home_guard(tmp_path: Path) -> None:
    proj = tmp_path / "repo"
    proj.mkdir()

    written = render_cursor_bootloader_files(proj, bootloader=True)
    assert len(written) == 3
    assert (proj / ".cursor" / "rules" / "agpkg.mdc").is_file()
    assert (proj / ".cursor" / "agents" / "agpkg-runner.md").is_file()
    assert (proj / ".cursor" / "agents" / "agpkg-runner-ro.md").is_file()

    ro_text = (proj / ".cursor" / "agents" / "agpkg-runner-ro.md").read_text(encoding="utf-8")
    assert "readonly: true" in ro_text

    proj2 = tmp_path / "repo-no-boot"
    proj2.mkdir()
    written2 = init_harness(proj2, ["cursor", "opencode"], bootloader=False)
    assert not (proj2 / ".cursor" / "agents" / "agpkg-runner.md").exists()
    assert not (proj2 / ".opencode" / "agents" / "agpkg-runner.md").exists()
    assert (proj2 / ".cursor" / "rules" / "agpkg.mdc").is_file()
    assert (proj2 / ".opencode" / "skills" / "agpkg" / "SKILL.md").is_file()
    assert set(written2.keys()) == {"cursor", "opencode"}

    with pytest.raises(RecipeValidationError, match=r"\$HOME"):
        render_cursor_bootloader_files(Path.home())


def test_mcp_0600_backup_and_verbatim_restore_opencode_and_cursor(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    run_dir = tmp_path / "run"
    proj.mkdir()
    run_dir.mkdir()

    # 1. OpenCode pre-existing config: 0600 manifest + verbatim restore even on exception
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

    # 2. OpenCode newly created config: removed on restore via unified restore_mcp_config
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

    # 3. Cursor pre-existing .cursor/mcp.json: 0600 backup + verbatim restore
    cur_dir = proj / ".cursor"
    cur_dir.mkdir()
    orig_cur = (
        '{\n  "mcpServers": {\n    "user-srv": {"command": "node", "args": ["srv.js"]}\n  }\n}\n'
    )
    cur_cfg = cur_dir / "mcp.json"
    cur_cfg.write_text(orig_cur, encoding="utf-8")

    with scoped_cursor_mcp_config(
        proj,
        run_dir,
        {"agpkg-srv": {"command": "python3", "args": ["-m", "agpkg_mcp"]}},
    ) as cpath:
        merged_c = json.loads(cpath.read_text(encoding="utf-8"))
        assert "user-srv" in merged_c["mcpServers"]
        assert "agpkg-srv" in merged_c["mcpServers"]
        c_manifest = run_dir / "cursor_mcp_restore.json"
        assert stat.S_IMODE(c_manifest.stat().st_mode) == 0o600

    assert cur_cfg.read_text(encoding="utf-8") == orig_cur

    # 4. Cursor newly created .cursor/mcp.json: file and newly created .cursor dir cleaned up
    cur_path2, cur_manifest2, c_created2 = merge_cursor_mcp_config(
        proj_new, run_dir2, {"agpkg-srv": {"command": "echo", "args": ["ok"]}}
    )
    assert c_created2 is True and cur_path2.is_file()
    assert restore_mcp_config(cur_manifest2) is True
    assert not cur_path2.exists()
    assert not (proj_new / ".cursor").exists()

    # 5. Symlink rejection
    sym_proj = tmp_path / "sym-proj"
    sym_proj.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (sym_proj / "opencode.json").symlink_to(outside)
    with pytest.raises(RecipeValidationError, match="symlink"):
        merge_opencode_mcp_config(sym_proj, run_dir, {"s": {"command": "echo", "args": []}})

    (sym_proj / ".cursor").mkdir()
    (sym_proj / ".cursor" / "mcp.json").symlink_to(outside)
    with pytest.raises(RecipeValidationError, match="symlink"):
        merge_cursor_mcp_config(sym_proj, run_dir, {"s": {"command": "echo", "args": []}})


def test_mount_orchestrator_handoff_and_flow_compiler_for_opencode_and_cursor(
    tmp_path: Path,
) -> None:
    run_state, target, recipe_dir, _run_dir = _make_run_state(
        tmp_path,
        run_id="run-oc-cur",
        harness=["opencode", "cursor"],
        model_profile="deepseek-test",
    )
    recipe = _make_sample_recipe(recipe_dir, with_mcp=True)

    oc_art = OpenCodeAdapter().mount(recipe, run_state, target, recipe_dir)
    assert set(oc_art.agent_names) == {"agpkg-demo-agent-auditor", "agpkg-demo-agent-worker"}
    assert (target / ".opencode" / "agents" / "agpkg-demo-agent-auditor.md").is_file()
    assert (target / "opencode.json").is_file()
    assert restore_opencode_mcp_config(oc_art.mcp_restore_manifests[str(target / "opencode.json")])
    assert not (target / "opencode.json").exists()

    cur_art = CursorAdapter().mount(recipe, run_state, target, recipe_dir)
    assert set(cur_art.agent_names) == {"agpkg-demo-agent-auditor", "agpkg-demo-agent-worker"}
    assert (target / ".cursor" / "agents" / "agpkg-demo-agent-worker.md").is_file()
    assert (target / ".cursor" / "mcp.json").is_file()
    assert restore_cursor_mcp_config(
        cur_art.mcp_restore_manifests[str(target / ".cursor" / "mcp.json")]
    )
    assert not (target / ".cursor" / "mcp.json").exists()

    # Assistant text extraction for OpenCode JSON events & Cursor stream-json events
    oc_stdout = "\n".join(
        [
            json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
            json.dumps({"type": "text", "part": {"type": "text", "text": "Fixed bug in calc.py"}}),
            json.dumps({"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}}),
        ]
    )
    text_oc, from_env_oc = extract_harness_assistant_text("opencode", oc_stdout)
    assert from_env_oc is True and text_oc == "Fixed bug in calc.py"

    cur_stdout = "\n".join(
        [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Plan ready"}]},
                }
            ),
            json.dumps({"type": "result", "result": "Audit complete: 2 findings"}),
        ]
    )
    text_cur, from_env_cur = extract_harness_assistant_text("cursor", cur_stdout)
    assert from_env_cur is True and text_cur == "Audit complete: 2 findings"

    # Orchestrator dry-run planning for opencode and cursor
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

    plan_cur = plan_agent_run(
        "trailofbits-skills::auditor",
        target_root=target,
        harness="cursor",
        model_profile="default",
        agpkg_home=tmp_path / "agpkg-home",
    )
    assert plan_cur["harness"] == "cursor"
    assert "--mode" in plan_cur["command"] and "plan" in plan_cur["command"]
    assert "--sandbox" in plan_cur["command"] and "enabled" in plan_cur["command"]

    # Flow compiler supports opencode & cursor
    flow = FlowDocument(
        name="demo-flow",
        steps=[AgentStep(id="audit", ref=parse_flow_ref("[agent] trailofbits-skills@auditor"))],
    )
    for h in ("opencode", "cursor"):
        compiled = compile_flow_for_harness(flow, harness=h)
        assert f"--harness {h}" in compiled[h]

    # Quickstart & templates cover all 6 harnesses
    assert set(ALL_HARNESSES) == {"claude", "agy", "codex", "dsh", "opencode", "cursor"}
    tpls = build_one_prompt_templates(target, harnesses=["opencode", "cursor"])
    assert "opencode" in tpls and "cursor" in tpls
    qs = run_quickstart(
        tmp_path / "qs-6",
        harnesses=["opencode", "cursor"],
        agpkg_home=tmp_path / "agpkg-home",
    )
    assert qs["ok"] is True and qs["selected_harnesses"] == ["opencode", "cursor"]

    # CLI prepare --harness opencode|cursor works cleanly (offline local recipe)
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
            "opencode,cursor",
            "--json",
        ],
        env=env,
    )
    assert r_prep.exit_code == 0, r_prep.output
    prep_data = json.loads(r_prep.output)
    assert prep_data["ok"] is True
    assert Path(prep_data["boot_doc_path"]).is_file()
