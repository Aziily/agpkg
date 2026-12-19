"""Unit and CLI tests for the fixed Flow Registry Workspace and bidirectional sync."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agpkg.cli import app
from agpkg.errors import FlowSyncConflictError, RecipeValidationError
from agpkg.flow.html_compiler import compile_flow_html, decompile_flow_html
from agpkg.flow.parser import format_flow_md, load_flow_md, parse_flow_md
from agpkg.flow.runtime import execute_flow
from agpkg.flow.schema import FlowRef
from agpkg.flow.workspace import (
    SYNC_STATE_FILENAME,
    auto_sync_flow_file_if_workspace,
    init_flow_workspace,
    sync_flow_workspace,
)
from agpkg.paths import get_flow_workspace_dir, get_registry_dir
from agpkg.quickstart import run_quickstart
from tests.helpers.git import init_git_repo

CLI_RUNNER = CliRunner()

EXPECTED_UPSTREAM_SLUGS = {
    "NVlabs/nanolize",
    "DAGroup-PKU/ResearchBoost-Agent",
    "codelion/openevolve",
    "OpenAutoCoder/Agentless",
    "trailofbits/skills",
    "oraios/serena",
}

SAMPLE_FLOW_V1 = """---
agpkg_flow: 1
name: custom-ship
description: Initial custom flow v1.
provenance: flow::local::custom-ship::main
harnesses: [claude, agy, codex, dsh]
---

## Flow

1. `[agent] plan::local::brainstorm::main`
2. `[tool] gate::freeze(tests/**)`
3. `[agent] build::local::coder::main`
4. `[tool] gate::verify`
"""

SAMPLE_FLOW_V2 = """---
agpkg_flow: 1
name: custom-ship
description: Updated custom flow v2 with verifier step.
provenance: flow::local::custom-ship::main
harnesses: [claude, agy, codex, dsh]
---

## Flow

1. `[agent] plan::local::brainstorm::main`
2. `[tool] gate::freeze(tests/**)`
3. `[agent] build::local::coder::main` -> `[agent] verify::local::verifier::main`
4. `[tool] gate::verify`
"""


def _snapshot_host_dotfile_mtimes() -> dict[str, tuple[bool, int | None]]:
    home = Path.home()
    out: dict[str, tuple[bool, int | None]] = {}
    for rel in (".claude", ".codex", ".dsh", ".gemini", ".agpkg"):
        p = home / rel
        out[rel] = (p.exists(), p.stat().st_mtime_ns if p.exists() else None)
    return out


def test_init_flow_workspace_creates_fixed_layout_and_six_upstreams(tmp_path: Path) -> None:
    ws_root = tmp_path / "proj" / ".agpkg"
    info = init_flow_workspace(ws_root, agpkg_home=tmp_path / "agpkg-home")

    assert info["ok"] is True
    assert info["built_in_agents_count"] == 6
    assert info["example_flow"] is None

    index_path = ws_root / "built-in" / "index.json"
    markdown_dir = ws_root / "custom" / "markdown"
    webui_dir = ws_root / "custom" / "webui"
    assert index_path.is_file()
    assert markdown_dir.is_dir() and list(markdown_dir.iterdir()) == []
    assert webui_dir.is_dir() and list(webui_dir.iterdir()) == []

    catalog = json.loads(index_path.read_text(encoding="utf-8"))
    assert catalog["count"] == 6
    assert len(catalog["agents"]) == 6
    assert {a["upstream_slug"] for a in catalog["agents"]} == EXPECTED_UPSTREAM_SLUGS
    for agent in catalog["agents"]:
        assert "::" in agent["coord"] and agent["coord"].count("::") == 3
        assert len(agent["upstream_ref"]) == 40
        assert agent["upstream_repo"].startswith("https://github.com/")

    # Also works cleanly under $AGPKG_HOME/registry/ and with optional --with-example seeding.
    reg_root = get_registry_dir(tmp_path / "agpkg-home")
    seeded = init_flow_workspace(reg_root, with_example=True, agpkg_home=tmp_path / "agpkg-home")
    assert seeded["example_flow"] == str(reg_root / "custom" / "markdown" / "starter.flow.md")
    assert (reg_root / "custom" / "markdown" / "starter.flow.md").is_file()

    # $HOME guard
    with pytest.raises(RecipeValidationError, match=r"\$HOME"):
        init_flow_workspace(Path.home())


def test_bidirectional_sync_noop_roundtrip_and_conflict_detection(tmp_path: Path) -> None:
    ws_root = tmp_path / "workspace" / ".agpkg"
    agpkg_home = tmp_path / "agpkg-home"
    init_flow_workspace(ws_root, agpkg_home=agpkg_home)

    md_path = ws_root / "custom" / "markdown" / "custom-ship.flow.md"
    html_path = ws_root / "custom" / "webui" / "custom-ship.html"
    state_path = ws_root / SYNC_STATE_FILENAME

    # 1. MD -> WebUI auto-compilation
    md_path.write_text(SAMPLE_FLOW_V1, encoding="utf-8")
    r1 = sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)
    assert r1["ok"] is True
    assert r1["counts"] == {
        "md_to_html": 1,
        "html_to_md": 0,
        "noop": 0,
        "skipped": 0,
        "conflicts": 0,
    }
    assert html_path.is_file() and state_path.is_file()
    assert decompile_flow_html(html_path.read_text(encoding="utf-8")).name == "custom-ship"

    # 2. Idempotent no-op second sync (must not rewrite HTML or Markdown)
    md_mtime = md_path.stat().st_mtime_ns
    html_mtime = html_path.stat().st_mtime_ns
    r2 = sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)
    assert r2["counts"]["noop"] == 1
    assert r2["counts"]["md_to_html"] == 0 and r2["counts"]["html_to_md"] == 0
    assert md_path.stat().st_mtime_ns == md_mtime
    assert html_path.stat().st_mtime_ns == html_mtime

    # 3. WebUI edit -> MD auto-decompilation round-trip
    edited_doc = decompile_flow_html(html_path.read_text(encoding="utf-8")).model_copy(
        update={"description": "Edited visually inside Flow Studio WebUI."}
    )
    html_path.write_text(compile_flow_html(edited_doc), encoding="utf-8")

    r3 = sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)
    assert r3["counts"]["html_to_md"] == 1
    assert r3["counts"]["md_to_html"] == 0
    reloaded = load_flow_md(md_path, resolve_recipes=True, agpkg_home=agpkg_home)
    assert reloaded.description == "Edited visually inside Flow Studio WebUI."
    assert reloaded.to_ir_dict() == edited_doc.to_ir_dict()

    # Follow-up auto sync is immediately noop again
    r4 = sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)
    assert r4["counts"]["noop"] == 1

    # 4. Two-sided conflict: edit BOTH markdown and webui html independently
    md_path.write_text(SAMPLE_FLOW_V2, encoding="utf-8")
    conflict_doc = edited_doc.model_copy(
        update={"description": "Conflicting WebUI edit while Markdown also changed."}
    )
    html_path.write_text(compile_flow_html(conflict_doc), encoding="utf-8")
    md_before_conflict = md_path.read_text(encoding="utf-8")
    html_before_conflict = html_path.read_text(encoding="utf-8")

    with pytest.raises(FlowSyncConflictError, match="custom-ship") as exc_info:
        sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)
    assert exc_info.value.conflicts == ["custom-ship"]
    # Fail-closed: neither side is overwritten on conflict
    assert md_path.read_text(encoding="utf-8") == md_before_conflict
    assert html_path.read_text(encoding="utf-8") == html_before_conflict

    # 5. Explicit --direction md-to-html resolves the conflict cleanly
    r5 = sync_flow_workspace(ws_root, direction="md-to-html", agpkg_home=agpkg_home)
    assert r5["counts"]["md_to_html"] == 1
    resolved_doc = decompile_flow_html(html_path.read_text(encoding="utf-8"))
    assert resolved_doc.description == "Updated custom flow v2 with verifier step."
    assert (
        sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)["counts"]["noop"]
        == 1
    )

    # 6. Explicit --direction html-to-md resolves in reverse direction
    rev_doc = parse_flow_md(SAMPLE_FLOW_V1, resolve_recipes=True, agpkg_home=agpkg_home)
    html_path.write_text(compile_flow_html(rev_doc), encoding="utf-8")
    r6 = sync_flow_workspace(ws_root, direction="html-to-md", agpkg_home=agpkg_home)
    assert r6["counts"]["html_to_md"] == 1
    assert load_flow_md(md_path, resolve_recipes=True, agpkg_home=agpkg_home).description == (
        "Initial custom flow v1."
    )
    assert format_flow_md(rev_doc) == md_path.read_text(encoding="utf-8")


def test_cli_flow_sync_json_home_guard_and_symlink_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    project = tmp_path / "demo-repo"
    project.mkdir()

    # Initial CLI sync with --with-example initializes layout & compiles starter flow
    res = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(project), "--with-example", "--json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["built_in_agents_count"] == 6
    assert payload["counts"]["md_to_html"] == 1
    assert (project / ".agpkg" / "built-in" / "index.json").is_file()
    assert (project / ".agpkg" / "custom" / "markdown" / "starter.flow.md").is_file()
    assert (project / ".agpkg" / "custom" / "webui" / "starter.html").is_file()

    # Second CLI sync is noop
    res2 = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(project), "--json"],
    )
    assert res2.exit_code == 0, res2.output
    payload2 = json.loads(res2.stdout)
    assert payload2["counts"]["noop"] == 1

    # Refuses $HOME cleanly with non-zero exit code
    res_home = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(Path.home()), "--json"],
    )
    assert res_home.exit_code != 0
    assert json.loads(res_home.stdout)["ok"] is False

    # Refuses symlinked flow files inside custom/markdown/
    outside = tmp_path / "outside.flow.md"
    outside.write_text(SAMPLE_FLOW_V1, encoding="utf-8")
    (project / ".agpkg" / "custom" / "markdown" / "evil.flow.md").symlink_to(outside)
    res_sym = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(project), "--json"],
    )
    assert res_sym.exit_code != 0
    assert "symlink" in json.loads(res_sym.stdout)["message"].lower()


def test_quickstart_initializes_flow_workspace_with_zero_host_dotfile_writes(
    tmp_path: Path,
) -> None:
    before = _snapshot_host_dotfile_mtimes()
    target = tmp_path / "qs-proj"
    agpkg_home = tmp_path / "agpkg-home"

    res = run_quickstart(
        target,
        harnesses=["claude"],
        model_profile="default",
        bootloader=True,
        agpkg_home=agpkg_home,
    )
    after = _snapshot_host_dotfile_mtimes()
    assert before == after

    ws_root = get_flow_workspace_dir(target)
    assert ws_root == (target / ".agpkg").resolve()
    assert res["flow_workspace"]["workspace_root"] == str(ws_root)
    assert res["flow_workspace"]["built_in_agents_count"] == 6
    assert (ws_root / "built-in" / "index.json").is_file()
    assert (ws_root / "custom" / "markdown").is_dir()
    assert (ws_root / "custom" / "webui").is_dir()
    assert list((ws_root / "custom" / "markdown").iterdir()) == []


def test_flow_run_auto_syncs_custom_markdown_and_keeps_dry_run_clean(tmp_path: Path) -> None:
    repo = tmp_path / "git-proj"
    init_git_repo(
        repo,
        files={
            "app.py": "def inc(x: int) -> int:\n    return x + 1\n",
            "tests/test_app.py": (
                "from app import inc\n\ndef test_inc() -> None:\n    assert inc(1) == 2\n"
            ),
        },
        message="initial commit",
    )
    agpkg_home = tmp_path / "agpkg-home"
    ws_root = get_flow_workspace_dir(repo)
    init_flow_workspace(ws_root, agpkg_home=agpkg_home)

    md_path = ws_root / "custom" / "markdown" / "ship.flow.md"
    html_path = ws_root / "custom" / "webui" / "ship.html"
    md_path.write_text(SAMPLE_FLOW_V1, encoding="utf-8")

    # Dry-run stays side-effect-free (does not create HTML)
    plan = execute_flow(
        md_path,
        target_root=repo,
        harness="claude",
        sandbox="none",
        dry_run=True,
        agpkg_home=agpkg_home,
    )
    assert plan["ok"] is True and plan["dry_run"] is True
    assert not html_path.exists()

    # Real run auto-syncs custom/markdown/ship.flow.md -> custom/webui/ship.html
    def fake_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "stdout": f"executed {ref.canonical}"}

    run_res = execute_flow(
        md_path,
        target_root=repo,
        harness="claude",
        sandbox="none",
        step_executor=fake_exec,
        agpkg_home=agpkg_home,
    )
    assert run_res["ok"] is True
    assert html_path.is_file()
    assert decompile_flow_html(html_path.read_text(encoding="utf-8")).name == "custom-ship"


def test_auto_sync_skips_symlinked_ancestors_and_non_workspaces(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"

    # (a) Symlinked custom/markdown ancestor must be skipped before .resolve() (never write outside)
    outside = tmp_path / "outside"
    outside_md = outside / "custom" / "markdown"
    outside_md.mkdir(parents=True)
    (outside_md / "escape.flow.md").write_text(SAMPLE_FLOW_V1, encoding="utf-8")

    repo = tmp_path / "repo"
    (repo / ".agpkg" / "custom").mkdir(parents=True)
    (repo / ".agpkg" / "custom" / "markdown").symlink_to(outside_md)

    res_sym_md = auto_sync_flow_file_if_workspace(
        repo / ".agpkg" / "custom" / "markdown" / "escape.flow.md",
        agpkg_home=agpkg_home,
    )
    assert res_sym_md is None
    assert not (outside / "built-in").exists()
    assert not (outside / SYNC_STATE_FILENAME).exists()
    assert not (outside / "custom" / "webui").exists()

    # Also skip when .agpkg itself is a symlink
    outside_ws = tmp_path / "outside-ws" / ".agpkg"
    (outside_ws / "custom" / "markdown").mkdir(parents=True)
    (outside_ws / "custom" / "markdown" / "escape2.flow.md").write_text(
        SAMPLE_FLOW_V1, encoding="utf-8"
    )
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    (repo2 / ".agpkg").symlink_to(outside_ws)
    res_sym_ws = auto_sync_flow_file_if_workspace(
        repo2 / ".agpkg" / "custom" / "markdown" / "escape2.flow.md",
        agpkg_home=agpkg_home,
    )
    assert res_sym_ws is None
    assert not (outside_ws / "built-in").exists()
    assert not (outside_ws / SYNC_STATE_FILENAME).exists()

    # (b) Non-workspace <tmp>/custom/markdown/demo.flow.md must NEVER pollute <tmp>/
    unrelated = tmp_path / "unrelated-dir"
    unrelated_md = unrelated / "custom" / "markdown"
    unrelated_md.mkdir(parents=True)
    demo_md = unrelated_md / "demo.flow.md"
    demo_md.write_text(SAMPLE_FLOW_V1, encoding="utf-8")

    res_non_ws = auto_sync_flow_file_if_workspace(demo_md, agpkg_home=agpkg_home)
    assert res_non_ws is None
    assert not (unrelated / "built-in").exists()
    assert not (unrelated / SYNC_STATE_FILENAME).exists()
    assert not (unrelated / "custom" / "webui").exists()

    # Uninitialized directory literally named "registry" without built-in/ or .sync-state.json
    fake_reg = tmp_path / "some-app" / "registry"
    (fake_reg / "custom" / "markdown").mkdir(parents=True)
    fake_reg_md = fake_reg / "custom" / "markdown" / "demo.flow.md"
    fake_reg_md.write_text(SAMPLE_FLOW_V1, encoding="utf-8")
    assert auto_sync_flow_file_if_workspace(fake_reg_md, agpkg_home=agpkg_home) is None
    assert not (fake_reg / "built-in").exists()


def test_symlinked_agpkg_direct_target_rejected_before_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    outside_ws = tmp_path / "outside" / ".agpkg"
    outside_ws.mkdir(parents=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    symlink_ws = repo / ".agpkg"
    symlink_ws.symlink_to(outside_ws)

    # Direct helper rejects both <repo>/.agpkg and <repo> when .agpkg is a symlink
    with pytest.raises(RecipeValidationError, match="symlink"):
        get_flow_workspace_dir(symlink_ws)
    with pytest.raises(RecipeValidationError, match="symlink"):
        get_flow_workspace_dir(repo)

    # CLI --target <repo>/.agpkg must fail cleanly with JSON error and never write outside
    res_direct = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(symlink_ws), "--json"],
    )
    assert res_direct.exit_code != 0
    payload_direct = json.loads(res_direct.stdout)
    assert payload_direct["ok"] is False
    assert payload_direct["error"] == "RecipeValidationError"
    assert "symlink" in payload_direct["message"].lower()
    assert not (outside_ws / "built-in").exists()
    assert not (outside_ws / SYNC_STATE_FILENAME).exists()

    # CLI --target <repo> where <repo>/.agpkg is a symlink must also reject cleanly
    res_parent = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(repo), "--json"],
    )
    assert res_parent.exit_code != 0
    payload_parent = json.loads(res_parent.stdout)
    assert payload_parent["ok"] is False
    assert payload_parent["error"] == "RecipeValidationError"
    assert "symlink" in payload_parent["message"].lower()
    assert not (outside_ws / "built-in").exists()


def test_file_dir_collisions_return_structured_json_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    # Case 1: regular file colliding with .agpkg/built-in
    repo1 = tmp_path / "repo-file-collision"
    (repo1 / ".agpkg").mkdir(parents=True)
    (repo1 / ".agpkg" / "built-in").write_text("not a directory", encoding="utf-8")

    res1 = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(repo1), "--json"],
    )
    assert res1.exit_code != 0
    assert res1.exception is None or isinstance(res1.exception, SystemExit)
    payload1 = json.loads(res1.stdout)
    assert payload1["ok"] is False
    assert payload1["error"] == "RecipeValidationError"

    # Case 2: regular file colliding with .agpkg root itself
    repo_root_file = tmp_path / "repo-root-file"
    repo_root_file.mkdir()
    (repo_root_file / ".agpkg").write_text("not a directory", encoding="utf-8")

    res_root = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(repo_root_file), "--json"],
    )
    assert res_root.exit_code != 0
    payload_root = json.loads(res_root.stdout)
    assert payload_root["ok"] is False
    assert payload_root["error"] == "RecipeValidationError"

    # Case 3: directory colliding with custom/webui/demo.html partner path
    repo2 = tmp_path / "repo-dir-collision"
    ws2 = repo2 / ".agpkg"
    init_flow_workspace(ws2, agpkg_home=agpkg_home)
    (ws2 / "custom" / "markdown" / "demo.flow.md").write_text(SAMPLE_FLOW_V1, encoding="utf-8")
    (ws2 / "custom" / "webui" / "demo.html").mkdir()

    res2 = CLI_RUNNER.invoke(
        app,
        ["flow", "sync", "--target", str(repo2), "--json"],
    )
    assert res2.exit_code != 0
    assert res2.exception is None or isinstance(res2.exception, SystemExit)
    payload2 = json.loads(res2.stdout)
    assert payload2["ok"] is False
    assert payload2["error"] == "RecipeValidationError"


def test_noop_sync_preserves_sync_state_mtime(tmp_path: Path) -> None:
    ws_root = tmp_path / "noop-proj" / ".agpkg"
    agpkg_home = tmp_path / "agpkg-home"
    init_flow_workspace(ws_root, agpkg_home=agpkg_home)

    md_path = ws_root / "custom" / "markdown" / "custom-ship.flow.md"
    state_path = ws_root / SYNC_STATE_FILENAME
    md_path.write_text(SAMPLE_FLOW_V1, encoding="utf-8")

    r1 = sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)
    assert r1["counts"]["md_to_html"] == 1
    assert state_path.is_file()

    # Pin mtime in the past so any rewrite is guaranteed to change st_mtime_ns
    pinned_ns = 1_700_000_000_000_000_000
    os.utime(state_path, ns=(pinned_ns, pinned_ns))
    assert state_path.stat().st_mtime_ns == pinned_ns

    r2 = sync_flow_workspace(ws_root, direction="auto", agpkg_home=agpkg_home)
    assert r2["counts"]["noop"] == 1
    assert r2["counts"]["md_to_html"] == 0 and r2["counts"]["html_to_md"] == 0
    assert state_path.stat().st_mtime_ns == pinned_ns
