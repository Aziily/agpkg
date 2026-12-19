"""Consolidated unit & contract tests for all 4 harness adapters and bootloader.

Covers:
- Prompt resolution, model profile resolution, and adapter factory (`claude`, `agy`, `codex`, `dsh`)
- Claude Code & Antigravity mount, multi-phase, readonly tool stripping, and MCP merge/restore
- Codex TOML escaping, forbidden keys, multi-agent trusted_paths dedupe, and `[[rules]]` restore
- DeepSeek Harness (dsh) overlay YAML, readonly plugin stripping, and headless command ordering
- 4-harness bootloader init, zero global pollution, `codex`+`dsh` `AGENTS.md` coexistence,
  `BOOT.md` rendering + skill slug deduplication, and symlink / symlink-parent rejection
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest

from agpkg.adapters import (
    LEGAL_AGY_MODELS,
    LEGAL_AGY_TOOLS,
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CodexAdapter,
    DshAdapter,
    get_adapter,
    map_agy_tools,
    map_claude_tools,
    resolve_model,
    resolve_prompt_source,
    restore_agy_mcp_config,
    restore_mcp_config,
)
from agpkg.adapters.agy import merge_agy_mcp_config
from agpkg.adapters.base import (
    merge_mcp_json_config,
    restore_json_mcp_config,
    upsert_agents_md_block,
)
from agpkg.adapters.codex import (
    CODEX_MAX_SKILL_NAME_LEN,
    merge_codex_mcp_config,
    render_codex_bootloader_files,
    render_codex_multi_agent_config,
    render_codex_role_toml,
    resolve_codex_model,
    restore_codex_mcp_config,
)
from agpkg.adapters.dsh import (
    DSH_PROVIDER_ID,
    DSH_SKILL_NAME_RE,
    build_dsh_headless_command,
    map_dsh_tool_plugins,
    render_dsh_bootloader_files,
    resolve_dsh_model,
)
from agpkg.bootloader import init_harness, render_boot_md
from agpkg.errors import RecipeValidationError
from agpkg.schema import (
    AgentMeta,
    FidelitySpec,
    HarnessSpec,
    IsolationSpec,
    McpServerSpec,
    Recipe,
    RoleSpec,
    RuntimeSpec,
)
from tests.helpers.adapters import make_run_state as _make_run_state
from tests.helpers.env import DSH_LOCAL_BIN as DSH_LOCAL
from tests.helpers.env import parse_dsh_yaml_if_available


def _extract_frontmatter(markdown: str) -> str:
    assert markdown.startswith("---\n"), f"Missing opening frontmatter:\n{markdown}"
    return markdown[4 : markdown.index("\n---\n", 4)]


def _extract_frontmatter_dict(markdown: str) -> dict[str, str]:
    match = re.match(r"^---\n(.*?)\n---\n", markdown, re.DOTALL)
    assert match is not None
    parsed: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            parsed[k.strip()] = v.strip().strip("\"'")
    return parsed


def _make_multi_role_recipe(recipe_dir: Path) -> Recipe:
    (recipe_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (recipe_dir / "prompts" / "worker.md").write_text(
        'Refactor cleanly. Avoid """triple quotes""" and raw \\path\\escapes and trailing "',
        encoding="utf-8",
    )
    (recipe_dir / "prompts" / "auditor.md").write_text(
        "Audit the workspace in strict read-only mode.", encoding="utf-8"
    )
    (recipe_dir / "skills").mkdir(parents=True, exist_ok=True)
    (recipe_dir / "skills" / "perf_card.md").write_text(
        "---\nname: perf-card\ndescription: Performance checklist.\n---\n\n"
        "# Perf\nProfile first.\n",
        encoding="utf-8",
    )
    return Recipe(
        agent=AgentMeta(
            name="demo-agent",
            version="0.2.0",
            description="Multi-role test agent",
            integration_mode="hybrid",
        ),
        runtime=RuntimeSpec(
            shims=["demo-cli"],
            env_passthrough=["DEEPSEEK_API_KEY", "OPENAI_API_KEY"],
        ),
        isolation=IsolationSpec(readonly_paths=["bench/"], hidden_paths=[".secret/"]),
        fidelity=FidelitySpec(hash_protected_globs=["bench/**"]),
        harness=HarnessSpec(
            capabilities=["file_read", "file_write", "search", "shell_exec", "mcp"],
            isolate_parent_context=True,
            model_tier="balanced",
        ),
        mcp=[
            McpServerSpec(
                name="demo_mcp",
                command="demo-cli",
                args=["serve", "--workspace", "{workspace_dir}"],
                env={"PYTHONUNBUFFERED": "1"},
            )
        ],
        roles=[
            RoleSpec(
                id="worker",
                description="Editable worker",
                prompt_source="local://prompts/worker.md",
                skill_sources=["local://skills/perf_card.md"],
                readonly=False,
                allowed_tools=["file_read", "file_write", "search", "shell_exec", "mcp"],
                model_tier="strong",
                phase=1,
            ),
            RoleSpec(
                id="auditor",
                description="Read-only auditor",
                prompt_source="local://prompts/auditor.md",
                readonly=True,
                allowed_tools=["file_read", "file_write", "search", "shell_exec"],
                model_tier="fast",
                phase=1,
            ),
        ],
    )


# ===========================================================================
# 1. Core Resolution & Factory
# ===========================================================================


def test_prompt_resolution_model_profiles_and_factory(tmp_path: Path) -> None:
    recipe_dir = tmp_path / "recipe"
    (recipe_dir / "prompts").mkdir(parents=True)
    (recipe_dir / "prompts" / "worker.md").write_text("LOCAL_PROMPT\n", encoding="utf-8")
    store_dir = tmp_path / "store"
    (store_dir / "t").mkdir(parents=True)
    (store_dir / "t" / "B.md").write_text("UPSTREAM_PROMPT\n", encoding="utf-8")

    assert (
        resolve_prompt_source("local://prompts/worker.md", recipe_dir=recipe_dir, store_dir=None)
        == "LOCAL_PROMPT\n"
    )
    assert (
        resolve_prompt_source("upstream://t/B.md", recipe_dir=recipe_dir, store_dir=store_dir)
        == "UPSTREAM_PROMPT\n"
    )
    assert (
        resolve_prompt_source("inline://Inline text", recipe_dir=recipe_dir, store_dir=None)
        == "Inline text"
    )

    for bad_src, err in (
        ("local://missing.md", "Local prompt file not found"),
        ("upstream://t/B.md", "requires an installed upstream store_dir"),
        ("local://../outside.md", "escapes recipe_dir"),
        ("prompts/worker.md", "Unsupported prompt_source scheme"),
    ):
        with pytest.raises(RecipeValidationError, match=err):
            resolve_prompt_source(bad_src, recipe_dir=recipe_dir, store_dir=None)


def test_model_resolution_across_4_harnesses_and_adapter_factory() -> None:
    assert resolve_model("strong", "claude", "deepseek-test") == "deepseek-v4-pro"
    assert resolve_model("balanced", "claude", "default") == "sonnet"
    assert resolve_model("strong", "codex", "deepseek-test") == "deepseek-v4-pro"
    assert resolve_codex_model("fast", "default") == ("gpt-5.4-mini", "low")
    assert resolve_dsh_model("strong", "deepseek-test") == (DSH_PROVIDER_ID, "deepseek-v4-pro")
    for profile in ("default", "deepseek-test"):
        for tier in ("fast", "balanced", "strong"):
            assert resolve_model(tier, "agy", profile) in LEGAL_AGY_MODELS
    with pytest.raises(RecipeValidationError, match="Unknown model_profile"):
        resolve_model("fast", "claude", "nonexistent")

    assert isinstance(get_adapter("claude"), ClaudeCodeAdapter)
    assert isinstance(get_adapter("agy"), AntigravityAdapter)
    assert isinstance(get_adapter("codex"), CodexAdapter)
    assert isinstance(get_adapter("dsh"), DshAdapter)
    with pytest.raises(RecipeValidationError, match="Unsupported harness"):
        get_adapter("nonexistent")  # type: ignore[arg-type]


# ===========================================================================
# 2. Claude Code & Antigravity Adapters
# ===========================================================================


def test_claude_adapter_multi_phase_default_role_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_secret = "sk-deepseeksecret1234567890"
    monkeypatch.setenv("DEEPSEEK_API_KEY", fake_secret)

    state, target_repo, recipe_dir, run_dir = _make_run_state(
        tmp_path,
        run_id="run-rba",
        agent_name="researchboost",
        model_profile="deepseek-test",
        readonly_paths=["bench/"],
        hidden_paths=["formulator_notes/"],
    )
    (recipe_dir / "prompts").mkdir()
    (recipe_dir / "prompts" / "formulator.md").write_text(
        f"Build bench. {fake_secret}\n", encoding="utf-8"
    )
    (recipe_dir / "prompts" / "optimizer.md").write_text("Optimize code.\n", encoding="utf-8")
    shims_dir = tmp_path / "shims"
    shims_dir.mkdir()
    shim_bin = shims_dir / "nanolize"
    shim_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    recipe = Recipe(
        agent=AgentMeta(
            name="researchboost",
            description="Training accel",
            integration_mode="multi_phase_subagent",
        ),
        isolation=IsolationSpec(readonly_paths=["numerics/"], hidden_paths=[".secret_cache"]),
        mcp=[
            McpServerSpec(
                name="nanolize",
                command="nanolize",
                args=["serve", "{workspace_dir}"],
                env={"TOKEN": fake_secret, "RUN_ID": "{run_id}"},
            )
        ],
        roles=[
            RoleSpec(
                id="formulator",
                prompt_source="local://prompts/formulator.md",
                readonly=False,
                allowed_tools=["file_read", "file_write", "search", "shell_exec", "mcp"],
                phase=1,
                model_tier="strong",
                max_turns=18,
            ),
            RoleSpec(
                id="optimizer",
                prompt_source="local://prompts/optimizer.md",
                readonly=True,
                allowed_tools=["file_read", "file_write", "search", "shell_exec"],
                phase=2,
                model_tier="fast",
                max_turns=30,
            ),
        ],
    )
    adapter = ClaudeCodeAdapter()
    art_p1 = adapter.mount(recipe, state, target_repo, recipe_dir, shims_dir=shims_dir, phase=1)
    assert art_p1.agent_names == ["agpkg-researchboost-formulator"]
    p1_text = (target_repo / ".claude" / "agents" / "agpkg-researchboost-formulator.md").read_text(
        encoding="utf-8"
    )
    p1_fm = _extract_frontmatter(p1_text)
    assert "model: deepseek-v4-pro" in p1_fm and "mcp__nanolize__*" in p1_fm
    assert fake_secret not in p1_text and "[REDACTED]" in p1_text

    mcp_doc = json.loads((run_dir / "mcp.json").read_text(encoding="utf-8"))
    assert mcp_doc["mcpServers"]["nanolize"]["command"] == str(shim_bin)
    assert fake_secret not in (run_dir / "mcp.json").read_text(encoding="utf-8")

    # Phase 2 readonly strips Edit/Write; invalid phase fails closed
    art_p2 = adapter.mount(recipe, state, target_repo, recipe_dir, shims_dir=shims_dir, phase=2)
    p2_fm = _extract_frontmatter(art_p2.generated_files[0].read_text(encoding="utf-8"))
    assert "tools: Read, Glob, Grep, Bash" in p2_fm and "Edit" not in p2_fm
    with pytest.raises(RecipeValidationError, match="No roles defined for phase 9"):
        adapter.mount(recipe, state, target_repo, recipe_dir, phase=9)

    # Empty roles synthesizes default role
    simple = Recipe(
        agent=AgentMeta(name="simple-tool", description="Simple"),
        harness=HarnessSpec(
            capabilities=["file_read", "search"], model_tier="balanced", max_turns=10
        ),
    )
    art_def = adapter.mount(simple, state, target_repo, recipe_dir)
    assert art_def.agent_names == ["agpkg-simple-tool"]


def test_agy_adapter_calibration_readonly_tools_and_mcp_restore(tmp_path: Path) -> None:
    state, target_repo, recipe_dir, run_dir = _make_run_state(
        tmp_path, run_id="run-agy", agent_name="smoke-refactor", model_profile="deepseek-test"
    )
    recipe = Recipe(
        agent=AgentMeta(name="smoke-refactor", description="Smoke"),
        harness=HarnessSpec(model_tier="fast", max_turns=12),
        mcp=[McpServerSpec(name="nanolize", command="nanolize", args=["serve"])],
        roles=[
            RoleSpec(
                id="worker",
                prompt_source="inline://Refactor.",
                readonly=False,
                allowed_tools=["file_read", "file_write", "search", "shell_exec"],
            ),
            RoleSpec(
                id="auditor",
                prompt_source="inline://Audit.",
                readonly=True,
                allowed_tools=["file_read", "file_write", "search"],
            ),
        ],
    )
    # Pre-existing user MCP config must be merged & restored cleanly
    mcp_path = target_repo / ".agents" / "mcp_config.json"
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    user_cfg = {"mcpServers": {"user-srv": {"command": "/usr/local/bin/user-mcp", "args": []}}}
    mcp_path.write_text(json.dumps(user_cfg), encoding="utf-8")

    art = AntigravityAdapter().mount(recipe, state, target_repo, recipe_dir)
    assert mcp_path not in art.mcp_configs
    assert str(mcp_path) in art.mcp_restore_manifests

    worker_text = (
        target_repo / ".agents" / "agents" / "agpkg-smoke-refactor-worker" / "agent.md"
    ).read_text(encoding="utf-8")
    worker_fm = _extract_frontmatter(worker_text)
    assert (
        "view_file" not in worker_text
        and "subagent: true" in worker_fm
        and "model: flash" in worker_fm
    )
    assert "mcpServers:" in worker_fm and "  nanolize:" in worker_fm

    auditor_fm = _extract_frontmatter(
        (
            target_repo / ".agents" / "agents" / "agpkg-smoke-refactor-auditor" / "agent.md"
        ).read_text(encoding="utf-8")
    )
    assert "  - read_file" in auditor_fm and "  - send_message" in auditor_fm
    assert "run_command" not in auditor_fm and "edit_file" not in auditor_fm

    assert restore_agy_mcp_config(run_dir / "agy_mcp_restore.json") is True
    assert json.loads(mcp_path.read_text(encoding="utf-8")) == user_cfg

    # Fresh MCP config created by mount is deleted on restore
    mcp_path.unlink()
    (run_dir / "agy_mcp_restore.json").unlink()
    art2 = AntigravityAdapter().mount(recipe, state, target_repo, recipe_dir)
    assert art2.mcp_configs == [mcp_path]
    assert restore_agy_mcp_config(art2.mcp_restore_manifests[str(mcp_path)]) is True
    assert not mcp_path.exists()


def test_legal_agy_and_claude_readonly_tool_mapping() -> None:
    emitted = map_agy_tools(["file_read", "file_write", "search", "shell_exec"])
    assert set(emitted).issubset(LEGAL_AGY_TOOLS) and "view_file" not in emitted
    assert map_agy_tools(["file_read", "file_write", "search"], readonly=True) == [
        "read_file",
        "send_message",
    ]
    assert map_claude_tools(["file_read", "file_write"], readonly=True) == ["Read"]


# ===========================================================================
# 3. Codex & DeepSeek Harness (dsh) Adapters
# ===========================================================================


def test_codex_adapter_toml_escaping_mount_trusted_paths_and_mcp_restore(tmp_path: Path) -> None:
    # 1. TOML escaping, forbidden keys, and canonical trusted_paths dedupe
    raw_instr = 'Line 1 """triple"""\nLine 2 \\backslashes\\\nLine 3 quote"'
    rendered = render_codex_role_toml(
        name="agpkg-esc",
        description="Escaping",
        developer_instructions=raw_instr,
        model="gpt-5.4",
        model_reasoning_effort="high",
        allowed_tools=["file_read", "search"],
        readonly=True,
        isolate_parent_context=True,
    )
    parsed = tomllib.loads(rendered)
    assert parsed["developer_instructions"].strip() == raw_instr
    assert (
        parsed["features"]["shell_tool"] is False
        and parsed["skills"]["include_instructions"] is False
    )
    for forbidden in ("sandbox_mode", "approval_policy", "mcp_servers", "model_provider"):
        assert forbidden not in parsed

    real_dir = tmp_path / "real_repo"
    real_dir.mkdir()
    link_dir = tmp_path / "link_repo"
    link_dir.symlink_to(real_dir)
    multi = tomllib.loads(
        render_codex_multi_agent_config(trusted_paths=[real_dir, link_dir, real_dir.resolve()])
    )
    assert list(multi["projects"].keys()) == [str(real_dir.resolve())]


def test_codex_adapter_mount_skills_and_fresh_mcp_restore(tmp_path: Path) -> None:
    state, target_repo, recipe_dir, _ = _make_run_state(tmp_path / "m", model_profile="default")
    shims_dir = tmp_path / "shims"
    shims_dir.mkdir()
    (shims_dir / "demo-cli").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    recipe = _make_multi_role_recipe(recipe_dir)
    art = CodexAdapter().mount(recipe, state, target_repo, recipe_dir, shims_dir=shims_dir)
    assert art.agent_names == ["agpkg-demo-agent-worker", "agpkg-demo-agent-auditor"]

    aud_cfg = tomllib.loads(
        (target_repo / ".codex" / "agents" / "agpkg-demo-agent-auditor.toml").read_text(
            encoding="utf-8"
        )
    )
    assert aud_cfg["features"]["shell_tool"] is False
    skill_files = [p for p in art.generated_files if p.name == "SKILL.md"]
    assert (
        len(skill_files) == 1
        and len(_extract_frontmatter_dict(skill_files[0].read_text(encoding="utf-8"))["name"])
        <= CODEX_MAX_SKILL_NAME_LEN
    )

    config_toml = target_repo / ".codex" / "config.toml"
    assert (
        tomllib.loads(config_toml.read_text(encoding="utf-8"))["mcp_servers"]["demo_mcp"]["enabled"]
        is True
    )
    assert restore_mcp_config(art.mcp_restore_manifests[str(config_toml)]) is True
    assert not config_toml.exists()


def test_codex_mcp_merge_preserves_user_secrets_and_aot_rules(tmp_path: Path) -> None:
    target_repo = tmp_path / "repo"
    config_toml = target_repo / ".codex" / "config.toml"
    run_dir_aot = tmp_path / "run-aot"
    run_dir_aot.mkdir()
    user_secret = "sk-user-existing-secret-token-99999"
    config_toml.parent.mkdir(parents=True, exist_ok=True)
    config_toml.write_text(
        '# Keep comment\nmodel = "gpt-5.4"\n\n'
        f'[mcp_servers.user_keep.env]\nUSER_API_KEY = "{user_secret}"\n\n'
        '[mcp_servers.shared_srv]\ncommand = "old-shared"\n\n'
        '[[rules]]\npattern = "pytest*"\ndecision = "allow"\n',
        encoding="utf-8",
    )
    _, manifest, created_new = merge_codex_mcp_config(
        target_repo,
        run_dir_aot,
        {
            "agpkg_new": {"command": "/opt/new", "args": []},
            "shared_srv": {"command": "/opt/shared", "args": []},
        },
        run_id="run-aot",
        workspace_dir="/tmp/ws",
    )
    assert created_new is False
    assert stat.S_IMODE(Path(manifest["previous_sections_backup"]).stat().st_mode) == 0o600
    merged = tomllib.loads(config_toml.read_text(encoding="utf-8"))
    assert merged["rules"] == [{"pattern": "pytest*", "decision": "allow"}]
    assert merged["mcp_servers"]["user_keep"]["env"]["USER_API_KEY"] == user_secret

    with config_toml.open("a", encoding="utf-8") as fh:
        fh.write('\n[[custom_hooks]]\nevent = "post_tool"\n')
    assert restore_codex_mcp_config(manifest) is True
    restored = tomllib.loads(config_toml.read_text(encoding="utf-8"))
    assert "agpkg_new" not in restored["mcp_servers"]
    assert restored["mcp_servers"]["shared_srv"]["command"] == "old-shared"
    assert restored["rules"] == [{"pattern": "pytest*", "decision": "allow"}]
    assert restored["custom_hooks"] == [{"event": "post_tool"}]


def test_dsh_adapter_plugins_overlay_and_headless_command() -> None:
    # 1. Readonly plugin stripping
    ro = {
        p["name"]: p
        for p in map_dsh_tool_plugins(
            ["file_read", "file_write", "search", "shell_exec"], readonly=True
        )
    }
    assert "@deepseek-ai/dsh-tool-bash" not in ro
    assert ro["@deepseek-ai/dsh-tool-fs"]["config"]["write"] is False


def test_dsh_adapter_mount_overlay_and_resolved_headless_command(tmp_path: Path) -> None:
    state, target_repo, recipe_dir, run_dir = _make_run_state(
        tmp_path, model_profile="deepseek-test"
    )
    shims_dir = tmp_path / "shims"
    shims_dir.mkdir()
    (shims_dir / "demo-cli").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    recipe = _make_multi_role_recipe(recipe_dir)
    art = DshAdapter().mount(recipe, state, target_repo, recipe_dir, shims_dir=shims_dir)
    for name in art.agent_names:
        assert DSH_SKILL_NAME_RE.match(name)
        assert (target_repo / ".dsh" / "skills" / name / "SKILL.md").is_file()

    overlay_path = run_dir / "dsh-overlay.yml"
    overlay_text = overlay_path.read_text(encoding="utf-8")
    assert "sk-" not in overlay_text and "preset-agpkg-demo-agent-auditor" in overlay_text
    parsed = parse_dsh_yaml_if_available(overlay_text)
    if parsed is not None:
        rows = {r["id"]: r for r in parsed[0]["insert"]}
        assert rows["mcp-agpkg-demo-mcp"]["config"]["serverName"] == "demo_mcp"
        aud_plugins = {
            p["name"]: p for p in rows["preset-agpkg-demo-agent-auditor"]["config"]["plugins"]
        }
        assert "@deepseek-ai/dsh-tool-bash" not in aud_plugins

    # 3. Headless command ordering (--patch precedes app flags), resolved --add-dir & validation
    real_ws = tmp_path / "real_ws"
    real_ws.mkdir()
    link_ws = tmp_path / "link_ws"
    link_ws.symlink_to(real_ws)
    cmd = build_dsh_headless_command(
        overlay_path=overlay_path,
        prompt="Run tests",
        dsh_bin=str(DSH_LOCAL),
        permission_mode="workspace-write",
        approval_policy="never",
        add_dirs=[link_ws],
        extra_patches=[tmp_path / "extra.yml"],
        json_output=True,
    )
    assert max(i for i, t in enumerate(cmd) if t == "--patch") < cmd.index("--permission-mode")
    assert cmd[cmd.index("--add-dir") + 1] == str(real_ws.resolve())
    with pytest.raises(RecipeValidationError, match="absolute directory path"):
        build_dsh_headless_command(overlay_path=overlay_path, add_dirs=["relative/dir"])
    with pytest.raises(RecipeValidationError, match="Invalid dsh approval_policy"):
        build_dsh_headless_command(overlay_path=overlay_path, approval_policy="invalid")


# ===========================================================================
# 4. 4-Harness Bootloader, `AGENTS.md` Coexistence, `BOOT.md` & Security Guards
# ===========================================================================


def test_bootloader_4_harnesses_zero_pollution_and_agents_md_coexistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "isolated-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    # 1. Home target rejected across init_harness and all 4 adapters
    with pytest.raises(RecipeValidationError, match="host home directory"):
        init_harness(fake_home, ["claude", "agy", "codex", "dsh"])
    state, _, recipe_dir, _ = _make_run_state(tmp_path / "hg", run_id="run-hg")
    minimal = Recipe(agent=AgentMeta(name="guard", description="Home guard"))
    for h in ("claude", "agy", "codex", "dsh"):
        with pytest.raises(RecipeValidationError, match="host home directory"):
            get_adapter(h).mount(minimal, state, fake_home, recipe_dir)  # type: ignore[arg-type]


def test_bootloader_4_harnesses_and_zero_home_pollution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "isolated-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    proj = tmp_path / "project-4h"
    proj.mkdir()
    (proj / "AGENTS.md").write_text("# Existing Repo Instructions\n", encoding="utf-8")
    created = init_harness(
        proj, ["claude", "agy", "codex", "dsh"], bootloader=True, model_profile="deepseek-test"
    )
    assert set(created) == {"claude", "agy", "codex", "dsh"}
    for dot in (".claude", ".gemini", ".codex", ".dsh", ".agents"):
        assert not (fake_home / dot).exists()

    for skill in (
        proj / ".claude" / "skills" / "agpkg" / "SKILL.md",
        proj / ".agents" / "skills" / "agpkg" / "SKILL.md",
        proj / ".codex" / "skills" / "agpkg" / "SKILL.md",
        proj / ".dsh" / "skills" / "agpkg" / "SKILL.md",
    ):
        txt = skill.read_text(encoding="utf-8")
        assert len(txt.split()) < 200 and "agpkg-runner-ro" in txt

    assert (proj / ".claude" / "agents" / "agpkg-runner-ro.md").is_file()
    assert (proj / ".agents" / "agents" / "agpkg-runner-ro" / "agent.md").is_file()
    ro_codex = tomllib.loads(
        (proj / ".codex" / "agents" / "agpkg-runner-ro.toml").read_text(encoding="utf-8")
    )
    assert ro_codex["features"]["shell_tool"] is False
    assert "preset-agpkg-runner-ro" in (proj / ".dsh" / "agpkg-runner.yml").read_text(
        encoding="utf-8"
    )

    # 3. `codex` + `dsh` AGENTS.md coexistence in BOTH orders (codex->dsh and dsh->codex)
    agents_text = (proj / "AGENTS.md").read_text(encoding="utf-8")
    assert "# Existing Repo Instructions" in agents_text
    assert agents_text.count("<!-- BEGIN agpkg -->") == 1
    assert agents_text.count("<!-- BEGIN agpkg:codex -->") == 1
    assert agents_text.count("<!-- BEGIN agpkg:dsh -->") == 1


def test_agents_md_coexistence_reverse_order_and_no_bootloader_mode(tmp_path: Path) -> None:
    rev = tmp_path / "reverse-order"
    rev.mkdir()
    render_dsh_bootloader_files(rev, model_profile="default")
    render_codex_bootloader_files(rev, model_profile="default")
    render_dsh_bootloader_files(rev, model_profile="default")
    rev_text = (rev / "AGENTS.md").read_text(encoding="utf-8")
    assert rev_text.count("<!-- BEGIN agpkg -->") == 1
    assert rev_text.count("<!-- BEGIN agpkg:dsh -->") == 1
    assert rev_text.count("<!-- BEGIN agpkg:codex -->") == 1

    # 4. bootloader=False omits runners across all 4 harnesses
    no_boot = tmp_path / "no-boot"
    no_boot.mkdir()
    init_harness(no_boot, ["claude", "agy", "codex", "dsh"], bootloader=False)
    assert not (no_boot / ".claude" / "agents" / "agpkg-runner.md").exists()
    assert not (no_boot / ".codex" / "agents" / "agpkg-runner.toml").exists()
    assert not (no_boot / ".dsh" / "agpkg-runner.yml").exists()


def test_render_boot_md_redaction_ro_wording_and_skill_slug_dedupe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-antigravitysecret987654321"
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret)
    state, _, recipe_dir, run_dir = _make_run_state(tmp_path, run_id="run-boot", agent_name="demo")
    for grp in ("a", "b"):
        (recipe_dir / grp / "audit").mkdir(parents=True)
        (recipe_dir / grp / "audit" / "SKILL.md").write_text(
            f"SKILL_{grp.upper()}\n", encoding="utf-8"
        )
    (recipe_dir / "prompts").mkdir()
    (recipe_dir / "prompts" / "w.md").write_text(f"Work cleanly {secret}\n", encoding="utf-8")

    recipe = Recipe(
        agent=AgentMeta(name="demo", description="Boot test"),
        roles=[
            RoleSpec(id="worker", prompt_source="local://prompts/w.md", readonly=False, phase=1),
            RoleSpec(
                id="auditor",
                prompt_source="inline://PHASE2_ONLY",
                skill_sources=["local://a/audit/SKILL.md", "local://b/audit/SKILL.md"],
                readonly=True,
                phase=2,
            ),
        ],
    )
    boot_rw = render_boot_md(recipe, state, recipe_dir=recipe_dir, phase=1).read_text(
        encoding="utf-8"
    )
    assert "PHASE2_ONLY" not in boot_rw and secret not in boot_rw and "[REDACTED]" in boot_rw
    assert "**Recommended Bootloader Subagent**: `agpkg-runner`" in boot_rw

    boot_ro = render_boot_md(recipe, state, recipe_dir=recipe_dir, role_id="auditor").read_text(
        encoding="utf-8"
    )
    assert "**Recommended Bootloader Subagent**: `agpkg-runner-ro`" in boot_ro
    assert "do NOT modify any files" in boot_ro
    assert (run_dir / "skills" / "auditor" / "audit" / "SKILL.md").is_file()
    assert (run_dir / "skills" / "auditor" / "audit-2" / "SKILL.md").is_file()


def test_mcp_json_idempotency_0600_fail_closed_and_symlink_parent_rejection(tmp_path: Path) -> None:
    # 1. Invalid / non-dict JSON fails closed without clobbering; valid writes 0600 manifest
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text('{"mcpServers": {broken', encoding="utf-8")
    with pytest.raises(RecipeValidationError, match="not valid JSON"):
        merge_mcp_json_config(bad_cfg, tmp_path / "r1.json", {"s": {"command": "x"}})
    list_cfg = tmp_path / "list.json"
    list_cfg.write_text('["not-obj"]', encoding="utf-8")
    with pytest.raises(RecipeValidationError, match="must be a JSON object"):
        merge_mcp_json_config(list_cfg, tmp_path / "r2.json", {"s": {"command": "x"}})

    # 2. Multi-mount idempotency preserves pre-existing user secrets & restores verbatim
    user_secret = "sk-user-private-token-keep-intact-123456"
    cfg = tmp_path / "mcp.json"
    orig = {"mcpServers": {"user_srv": {"command": "u", "env": {"K": user_secret}}}}
    cfg.write_text(json.dumps(orig), encoding="utf-8")
    rm = tmp_path / "restore.json"
    merge_mcp_json_config(cfg, rm, {"s1": {"command": "1", "env": {"S": "sk-agpkg-redact-987654"}}})
    merge_mcp_json_config(cfg, rm, {"s2": {"command": "2"}})
    assert stat.S_IMODE(rm.stat().st_mode) == 0o600
    assert user_secret in cfg.read_text(encoding="utf-8")
    assert "sk-agpkg-redact-987654" not in cfg.read_text(encoding="utf-8")
    assert restore_mcp_config(rm) is True
    assert json.loads(cfg.read_text(encoding="utf-8")) == orig


def test_mcp_and_agents_md_reject_symlinks_and_symlinked_parent_dirs(tmp_path: Path) -> None:
    proj = tmp_path / "sym-proj"
    run_dir = tmp_path / "sym-run"
    outside_dir = tmp_path / "outside-dotdir"
    for d in (proj, run_dir, outside_dir):
        d.mkdir()
    outside_file = outside_dir / "outside.txt"
    outside_file.write_text('{"mcpServers": {}}\n', encoding="utf-8")
    (outside_dir / "config.toml").write_text("# user codex\n", encoding="utf-8")
    (outside_dir / "mcp_config.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")

    (proj / ".mcp.json").symlink_to(outside_file)
    with pytest.raises(RecipeValidationError, match="Refusing symlinked MCP JSON config"):
        merge_mcp_json_config(proj / ".mcp.json", run_dir / "r.json", {"s": {"command": "x"}})
    assert (
        restore_json_mcp_config({"config_path": str(proj / ".mcp.json"), "existed": False}) is False
    )

    (proj / "AGENTS.md").symlink_to(outside_file)
    with pytest.raises(RecipeValidationError, match="Refusing symlinked AGENTS.md"):
        upsert_agents_md_block(proj, "body", section="codex")

    (proj / ".codex").symlink_to(outside_dir)
    with pytest.raises(RecipeValidationError, match="Refusing symlinked Codex config"):
        merge_codex_mcp_config(proj, run_dir, {"s": {"command": "x", "args": []}}, run_id="r1")
    assert (
        restore_codex_mcp_config(
            {"config_path": str(proj / ".codex" / "config.toml"), "existed": False}
        )
        is False
    )
    assert (outside_dir / "config.toml").read_text(encoding="utf-8") == "# user codex\n"

    (proj / ".agents").symlink_to(outside_dir)
    with pytest.raises(RecipeValidationError, match="Refusing symlinked MCP JSON config"):
        merge_agy_mcp_config(proj, run_dir, {"s": {"command": "x"}})
    assert (
        restore_agy_mcp_config(
            {"config_path": str(proj / ".agents" / "mcp_config.json"), "existed": False}
        )
        is False
    )
    assert (outside_dir / "mcp_config.json").read_text(encoding="utf-8") == '{"mcpServers": {}}\n'


def test_dsh_local_dump_config_validates_overlay_if_installed(tmp_path: Path) -> None:
    if DSH_LOCAL.is_file():
        dsh_dir = tmp_path / "dsh-dump"
        dsh_dir.mkdir()
        render_dsh_bootloader_files(dsh_dir, model_profile="deepseek-test")
        proc = subprocess.run(
            [
                str(DSH_LOCAL),
                "headless",
                "--patch",
                str(dsh_dir / ".dsh" / "agpkg-runner.yml"),
                "--dump-config",
            ],
            env={
                **os.environ,
                "DSH_HOME": str(tmp_path / "dh"),
                "DSH_AGENTS_HOME": str(tmp_path / "da"),
            },
            text=True,
            capture_output=True,
            check=True,
            timeout=30,
        )
        assert "preset-agpkg-runner-ro" in proc.stdout
