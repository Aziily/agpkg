"""Unit tests for agpkg recipe self-authoring, SHA pinning, validation, and CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agpkg.cli import app
from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.flow.html_compiler import _extract_catalog_script_payload, compile_flow_html
from agpkg.flow.schema import AgentStep, FlowDocument, parse_flow_ref
from agpkg.lineage import list_registry
from agpkg.recipe_authoring import (
    CANONICAL_RECIPE_KINDS,
    _normalize_and_validate_repo_url,
    resolve_remote_head_sha,
    scaffold_recipe,
    validate_recipe_dir,
)
from agpkg.schema import SHA40_RE, load_recipe
from tests.helpers.git import init_git_repo

runner = CliRunner()


def _init_temp_git_repo(repo_dir: Path) -> str:
    init_git_repo(repo_dir, files={"README.md": "# Upstream\n"}, message="init")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert SHA40_RE.match(sha)
    return sha


def test_scaffold_readonly_multi_role_install_and_flow_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(home))

    # 1. Readonly single-role + install -> immediately visible in registry & flow HTML catalog
    ro_dir = tmp_path / "sec-auditor"
    res = scaffold_recipe(
        "sec-auditor",
        kind="verify",
        readonly=True,
        verify_command="pytest -q",
        out_dir=ro_dir,
        install=True,
        agpkg_home=home,
    )
    assert (
        res["ok"] is True
        and res["coord"] == "verify::local::sec-auditor::main"
        and res["installed"] is True
    )
    rec, _ = load_recipe(ro_dir)
    assert rec.roles[0].readonly is True and "file_write" not in rec.roles[0].allowed_tools
    assert validate_recipe_dir(ro_dir, agpkg_home=home)["ok"] is True
    assert any(e.coord == res["coord"] for e in list_registry(agpkg_home=home))

    doc = FlowDocument(
        name="cat",
        steps=[AgentStep(id="s1", ref=parse_flow_ref("[agent] verify::local::sec-auditor::main"))],
    )
    cat_items = json.loads(_extract_catalog_script_payload(compile_flow_html(doc)))
    assert any(i["coord"] == res["coord"] for i in cat_items)

    # 2. Multi-role writable workflow
    mr_dir = tmp_path / "bug-squad"
    mr = scaffold_recipe(
        "bug-squad",
        kind="build",
        roles=["triage", "fixer"],
        readonly=False,
        verify_command="pytest -q",
        out_dir=mr_dir,
        agpkg_home=home,
    )
    assert mr["roles"] == ["triage", "fixer"]
    mr_rec, _ = load_recipe(mr_dir)
    assert mr_rec.workflow.recommended_flow == ["freeze", "triage", "fixer", "verify"]


def test_from_repo_sha_pinning_url_normalization_and_injection_guards(tmp_path: Path) -> None:
    assert _normalize_and_validate_repo_url("github:OpenAutoCoder/Agentless") == (
        "https://github.com/OpenAutoCoder/Agentless.git",
        "openautocoder",
    )
    assert _normalize_and_validate_repo_url("git@github.com:My-Org/my-tool.git")[1] == "my-org"

    repo = tmp_path / "OpenOrg_Labs" / "cool-agent"
    sha = _init_temp_git_repo(repo)
    assert resolve_remote_head_sha(repo.as_uri(), ref="main") == sha.lower()

    out_dir = tmp_path / "recipes" / "cool-agent"
    res = scaffold_recipe(
        "cool-agent",
        kind="research",
        from_repo=str(repo),
        repo_ref="HEAD",
        out_dir=out_dir,
        agpkg_home=tmp_path / "h",
    )
    assert (
        res["upstream_ref"] == sha.lower()
        and res["coord"] == "research::openorg_labs::cool-agent::main"
    )

    # Reject option injection & malformed URLs/refs
    for bad_repo in (
        "",
        "--upload-pack=touch /tmp/pwn",
        "-oProxyCommand=id",
        "https://github.com/o/r\ninjected",
        "ext::sh -c id",
        "ftp://example.com/r.git",
        "github:only-one",
        "git@-evil:o/r.git",
        "ssh://-oProxyCommand=id@example.com/o/r.git",
    ):
        with pytest.raises((RecipeValidationError, AgpkgError)):
            resolve_remote_head_sha(bad_repo)
    for bad_ref in ("", "--upload-pack=id", "-f", "main\n--evil", "refs/heads/my branch"):
        with pytest.raises(RecipeValidationError):
            resolve_remote_head_sha(str(repo), ref=bad_ref)


def test_toml_injection_symlink_overwrite_and_validator_guards(tmp_path: Path) -> None:
    home = tmp_path / "h"
    assert CANONICAL_RECIPE_KINDS == ("plan", "build", "optimize", "verify", "research")

    # 1. TOML injection safety (quotes, newlines, DEL char) + non-canonical kind warning
    tricky = 'Line 1 "q" \\ path\x7fdel\n[agent]\nname = "pwned"'
    out = tmp_path / "safe-toml"
    res = scaffold_recipe(
        "safe-toml", kind="security", description=tricky, out_dir=out, agpkg_home=home
    )
    assert res["warnings"] and "Non-canonical" in res["warnings"][0]
    assert "\x7f" not in (out / "agpkg.toml").read_text(encoding="utf-8")
    assert load_recipe(out)[0].agent.description == tricky

    # 2. Overwrite guard & symlink out_dir / nonexistent/../sym rejection
    with pytest.raises(RecipeValidationError, match="already exists"):
        scaffold_recipe("safe-toml", out_dir=out, agpkg_home=home)
    assert scaffold_recipe("safe-toml", out_dir=out, force=True, agpkg_home=home)["ok"] is True

    real_dir = tmp_path / "real-target"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym-out"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(RecipeValidationError, match="symlink"):
        scaffold_recipe("sym-a", out_dir=sym_dir, agpkg_home=home)
    with pytest.raises(RecipeValidationError, match="symlink"):
        scaffold_recipe(
            "sym-b", out_dir=tmp_path / "nonexistent" / ".." / "sym-out" / "evil", agpkg_home=home
        )

    # 3. validate_recipe_dir rejects missing/symlinked prompt, readonly+file_write, bad flow token
    ro_out = tmp_path / "bad-guards"
    scaffold_recipe("bad-guards", kind="verify", readonly=True, out_dir=ro_out, agpkg_home=home)
    pf = ro_out / "prompts" / "bad-guards.md"
    pf.unlink()
    assert not validate_recipe_dir(ro_out)["ok"]
    outside = tmp_path / "out.md"
    outside.write_text("x\n", encoding="utf-8")
    pf.symlink_to(outside)
    assert any("symlink" in e.lower() for e in validate_recipe_dir(ro_out)["errors"])
    pf.unlink()
    pf.write_text("ok\n", encoding="utf-8")

    toml_p = ro_out / "agpkg.toml"
    orig = toml_p.read_text(encoding="utf-8")
    toml_p.write_text(
        orig.replace('["file_read", "shell_exec", "search"]', '["file_read", "file_write"]'),
        encoding="utf-8",
    )
    assert any("file_write" in e for e in validate_recipe_dir(ro_out)["errors"])
    toml_p.write_text(
        orig.replace('recommended_flow = ["bad-guards"]', 'recommended_flow = ["ghost"]'),
        encoding="utf-8",
    )
    assert any("ghost" in e for e in validate_recipe_dir(ro_out)["errors"])


def test_cli_recipe_new_and_validate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGPKG_HOME", str(tmp_path / "agpkg-home"))
    out = tmp_path / "cli-auditor"
    r_new = runner.invoke(
        app,
        [
            "recipe",
            "new",
            "cli-auditor",
            "--kind",
            "verify",
            "--readonly",
            "--out",
            str(out),
            "--install",
            "--json",
        ],
    )
    assert (
        r_new.exit_code == 0
        and json.loads(r_new.stdout)["coord"] == "verify::local::cli-auditor::main"
    )
    assert runner.invoke(app, ["recipe", "validate", str(out), "--json"]).exit_code == 0

    (out / "prompts" / "cli-auditor.md").unlink()
    assert runner.invoke(app, ["recipe", "validate", str(out), "--json"]).exit_code == 1
    assert (
        runner.invoke(
            app,
            [
                "recipe",
                "new",
                "bad",
                "--from-repo=--upload-pack=id",
                "--out",
                str(tmp_path / "b"),
                "--json",
            ],
        ).exit_code
        != 0
    )
