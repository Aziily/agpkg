"""CLI contract tests covering all public `agpkg` commands and JSON outputs."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agpkg import __version__
from agpkg.cli import _emit_json, app
from agpkg.errors import RecipeValidationError
from agpkg.schema import parse_agent_ref
from tests.helpers.git import init_git_repo

runner = CliRunner()
RBA_SHA = "f55512babed53dbe80f81c76eebcbf94b439b44a"
NEW_SHA = "cccccccccccccccccccccccccccccccccccccccc"


def _init_git_repo(repo: Path) -> None:
    init_git_repo(repo, files={"README.md": "demo\n"}, message="init")


def test_version_doctor_and_cross_platform_isolation_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    v_res = runner.invoke(app, ["version"])
    assert v_res.exit_code == 0 and __version__ in v_res.stdout

    # Real doctor JSON probes all 4 harnesses and global pollution guards
    doc_res = runner.invoke(app, ["doctor", "--json"])
    assert doc_res.exit_code == 0, doc_res.output
    data = json.loads(doc_res.output)
    assert data["ok"] is True
    for h in ("claude", "agy", "codex", "dsh"):
        assert "available" in data["binaries"][h]
    for g in ("host_dot_claude_exists", "host_dot_codex_exists", "host_dot_dsh_exists"):
        assert g in data["global_pollution_guard"]

    # Simulated darwin isolation_runtime + missing required binary fails closed (exit 1)
    monkeypatch.setattr(
        "agpkg.cli.probe_isolation_runtime",
        lambda: {
            "platform": "darwin",
            "mode": "native",
            "git_worktree": {"available": True, "path": "/usr/bin/git"},
            "sha256_verify": True,
            "hidden_path_stripping": True,
            "native_harness_sandbox": True,
            "recommended": "native",
        },
    )
    monkeypatch.setattr(
        "agpkg.cli._probe_binary",
        lambda name: (
            {"available": True, "path": f"/usr/bin/{name}"}
            if name in ("git", "uv")
            else {"available": False, "path": None}
        ),
    )
    mac_res = runner.invoke(app, ["doctor", "--json"])
    assert mac_res.exit_code == 0 and json.loads(mac_res.output)["platform"] == "darwin"
    assert "native harness subagent" in runner.invoke(app, ["doctor"]).output

    monkeypatch.setattr(
        "agpkg.cli._probe_binary",
        lambda name: (
            {"available": True, "path": "/usr/bin/uv"}
            if name == "uv"
            else {"available": False, "path": None}
        ),
    )
    fail_res = runner.invoke(app, ["doctor", "--json"])
    assert fail_res.exit_code == 1 and json.loads(fail_res.output)["ok"] is False


def test_registry_lineage_derive_rebase_and_sync_check_cli(tmp_path: Path) -> None:
    # 1. Built-in registry, kind/tier filters, and strict sync-check
    reg = json.loads(runner.invoke(app, ["registry", "--json"]).output)
    assert reg["ok"] is True and reg["count"] >= 11
    coords = {r["coord"] for r in reg["recipes"]}
    assert "optimize::dagroup-pku::researchboost::main" in coords
    assert "optimize::local::researchboost::asm-opt" in coords

    opt_reg = json.loads(runner.invoke(app, ["registry", "--kind", "optimize", "--json"]).output)
    assert opt_reg["recipes"] and all(r["kind"] == "optimize" for r in opt_reg["recipes"])
    assert runner.invoke(app, ["registry", "--tier", "invalid_tier"]).exit_code == 2

    sync_res = runner.invoke(app, ["sync-check", "--strict", "--json"])
    assert sync_res.exit_code == 0 and json.loads(sync_res.output)["drifted_count"] == 0

    # 2. Isolated recipes_dir: derive -> lineage -> drift -> rebase -> clean sync-check
    recipes_root = tmp_path / "recipes"
    base_dir = recipes_root / "my-opt"
    base_dir.mkdir(parents=True)
    base_toml = base_dir / "agpkg.toml"
    base_toml.write_text(
        f'schema_version = "1.1"\n[agent]\nname = "my-opt"\ndescription = "Base"\n'
        f'upstream_repo = "https://github.com/example/my-opt"\nupstream_ref = "{RBA_SHA}"\n'
        '[lineage]\nkind = "optimize"\nsource = "example"\n'
        'branch = "main"\ntier = "verified_live"\n'
        '[[roles]]\nid = "optimizer"\nprompt_source = "inline://Optimize."\n',
        encoding="utf-8",
    )
    overlay_file = tmp_path / "overlay.md"
    overlay_file.write_text("Use SIMD intrinsics.", encoding="utf-8")

    r_der = runner.invoke(
        app,
        [
            "derive",
            "optimize::example::my-opt::main",
            "--branch",
            "simd",
            "--overlay-notes",
            "SIMD",
            "--prompt-overlay",
            str(overlay_file),
            "--recipes-dir",
            str(recipes_root),
            "--json",
        ],
    )
    assert r_der.exit_code == 0, r_der.output
    deriv_coord = json.loads(r_der.output)["coord"]
    assert deriv_coord == "optimize::local::my-opt::simd"

    lin = json.loads(
        runner.invoke(app, ["lineage", "--recipes-dir", str(recipes_root), "--json"]).output
    )
    assert deriv_coord in lin["in_sync_coords"]

    # Bump parent SHA -> drift detected -> rebase clears drift -> second rebase no-op
    base_toml.write_text(
        base_toml.read_text(encoding="utf-8").replace(RBA_SHA, NEW_SHA), encoding="utf-8"
    )
    assert (
        runner.invoke(
            app, ["sync-check", "--strict", "--recipes-dir", str(recipes_root), "--json"]
        ).exit_code
        == 1
    )

    rb = json.loads(
        runner.invoke(
            app, ["rebase", deriv_coord, "--recipes-dir", str(recipes_root), "--json"]
        ).output
    )
    assert rb["ok"] is True and rb["changed"] is True and rb["after_upstream_ref"] == NEW_SHA
    assert (
        runner.invoke(
            app, ["sync-check", "--strict", "--recipes-dir", str(recipes_root), "--json"]
        ).exit_code
        == 0
    )
    assert (
        "already in sync"
        in runner.invoke(app, ["rebase", deriv_coord, "--recipes-dir", str(recipes_root)]).output
    )
    assert (
        runner.invoke(
            app,
            [
                "rebase",
                "optimize::example::my-opt::main",
                "--recipes-dir",
                str(recipes_root),
                "--json",
            ],
        ).exit_code
        == 2
    )


def test_quickstart_and_init_all_four_harnesses_cli(tmp_path: Path) -> None:
    proj = tmp_path / "qs-proj"
    r_qs = runner.invoke(app, ["quickstart", "--target", str(proj), "--harness", "all", "--json"])
    assert r_qs.exit_code == 0, r_qs.output
    qs = json.loads(r_qs.output)
    assert qs["selected_harnesses"] == ["claude", "agy", "codex", "dsh", "opencode", "cursor"]
    assert (proj / ".claude" / "agents" / "agpkg-runner-ro.md").is_file()
    assert (proj / ".agents" / "agents" / "agpkg-runner-ro" / "agent.md").is_file()
    assert (proj / ".codex" / "agents" / "agpkg-runner-ro.toml").is_file()
    assert (proj / ".opencode" / "agents" / "agpkg-runner-ro.md").is_file()
    assert (proj / ".cursor" / "agents" / "agpkg-runner-ro.md").is_file()
    assert "preset-agpkg-runner-ro" in (proj / ".dsh" / "agpkg-runner.yml").read_text(
        encoding="utf-8"
    )

    # Refuses $HOME cleanly
    r_home = runner.invoke(
        app, ["quickstart", "--target", str(Path.home()), "--harness", "claude", "--json"]
    )
    assert r_home.exit_code == 2 and json.loads(r_home.output)["ok"] is False

    # init --no-bootloader omits runners across all 6 harnesses
    proj2 = tmp_path / "init-nb"
    proj2.mkdir()
    assert (
        runner.invoke(
            app, ["init", "--target", str(proj2), "--harness", "all", "--no-bootloader", "--json"]
        ).exit_code
        == 0
    )
    assert not (proj2 / ".claude" / "agents" / "agpkg-runner-ro.md").exists()
    assert not (proj2 / ".codex" / "agents" / "agpkg-runner-ro.toml").exists()
    assert not (proj2 / ".dsh" / "agpkg-runner.yml").exists()
    assert not (proj2 / ".opencode" / "agents" / "agpkg-runner-ro.md").exists()
    assert not (proj2 / ".cursor" / "agents" / "agpkg-runner-ro.md").exists()


def test_roles_prepare_max_turns_mount_and_finish_mcp_restore_cli(tmp_path: Path) -> None:
    # 1. `roles` with 4-level coordinate
    r_roles = runner.invoke(app, ["roles", "optimize::local::researchboost::asm-opt", "--json"])
    assert r_roles.exit_code == 0
    assert any(
        r["coord_ref"] == "optimize::local::researchboost::asm-opt@optimizer"
        for r in json.loads(r_roles.output)["roles"]
    )

    # 2. Traversal run_id rejected across commands
    repo = tmp_path / "repo"
    init_git_repo(
        repo,
        files={
            "src/app.py": "X = 1\n",
            "tests/test_ok.py": "def test_ok():\n    assert True\n",
            "secret/hint.md": "CANARY\n",
        },
        message="init",
    )
    env = {"AGPKG_HOME": str(tmp_path / "agpkg-home")}
    for args in (
        ["prepare", "coder", "--target", str(repo), "--run-id", "../evil", "--json"],
        ["exec", "../evil", "--json", "--", "true"],
        ["freeze", "../evil", "--json"],
        ["verify", "../evil", "--json"],
        ["finish", "../evil", "--json"],
        ["inspect-run", "../evil", "--json"],
    ):
        assert runner.invoke(app, args, env=env).exit_code != 0

    # 3. One-shot `prepare --freeze --protect --hide` + per-role max_turns + RO/RW reattach
    r_one = runner.invoke(
        app,
        [
            "prepare",
            "coder",
            "--target",
            str(repo),
            "--freeze",
            "--protect",
            "tests",
            "--hide",
            "secret",
            "--json",
        ],
        env=env,
    )
    assert r_one.exit_code == 0, r_one.output
    one = json.loads(r_one.output)
    assert one["max_turns"] == 30 and one["protected_file_count"] >= 1
    assert not (Path(one["workspace_dir"]) / "secret").exists()
    assert (
        runner.invoke(app, ["finish", one["run_id"], "--cleanup", "--json"], env=env).exit_code == 0
    )

    d_ro = json.loads(
        runner.invoke(
            app, ["prepare", "deep-code-review::triage", "--target", str(repo), "--json"], env=env
        ).output
    )
    assert d_ro["max_turns"] == 16 and d_ro["agent_names"] == ["agpkg-runner-ro"]
    d_rw = json.loads(
        runner.invoke(
            app,
            [
                "prepare",
                "deep-code-review::fixer",
                "--target",
                str(repo),
                "--run-id",
                d_ro["run_id"],
                "--json",
            ],
            env=env,
        ).output
    )
    assert d_rw["max_turns"] == 25 and d_rw["agent_names"] == ["agpkg-runner"]
    assert (
        runner.invoke(app, ["finish", d_ro["run_id"], "--cleanup", "--json"], env=env).exit_code
        == 0
    )

    # 4. `mount --harness all` merges & `finish --cleanup` restores user Codex TOML config
    mcp_dir = tmp_path / "mcp-demo"
    mcp_dir.mkdir()
    (mcp_dir / "agpkg.toml").write_text(
        'schema_version = "1.1"\n[agent]\nname = "mcp-demo"\ndescription = "d"\n'
        '[[mcp]]\nname = "demo_srv"\ncommand = "demo-cli"\nargs = ["serve"]\n'
        '[[roles]]\nid = "worker"\nprompt_source = "inline://Use MCP."\n'
        'allowed_tools = ["file_read", "mcp"]\n',
        encoding="utf-8",
    )
    (repo / ".codex").mkdir()
    codex_cfg = repo / ".codex" / "config.toml"
    codex_cfg.write_text('[mcp_servers.user_keep]\ncommand = "keep-me"\n', encoding="utf-8")

    r_mount = runner.invoke(
        app,
        ["mount", str(mcp_dir / "agpkg.toml"), "--target", str(repo), "--harness", "all", "--json"],
        env=env,
    )
    assert r_mount.exit_code == 0, r_mount.output
    assert "demo_srv" in codex_cfg.read_text(encoding="utf-8")
    run_id = json.loads(r_mount.output)["run_id"]
    assert runner.invoke(app, ["finish", run_id, "--cleanup", "--json"], env=env).exit_code == 0
    restored = codex_cfg.read_text(encoding="utf-8")
    assert "user_keep" in restored and "demo_srv" not in restored


def test_exec_inspect_run_sandbox_validation_and_emit_json_redaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # _emit_json redacts secrets while producing valid JSON
    tok = "sk-secret1234567890abcdef"
    _emit_json({"ok": True, "header": f"Bearer {tok}", f"k_{tok}": "v"})
    out = capsys.readouterr().out
    assert json.loads(out)["ok"] is True and tok not in out and "REDACTED" in out

    # Invalid --sandbox rejected cleanly (exit 2) on exec and verify
    assert (
        runner.invoke(app, ["exec", "run-abc", "--sandbox", "bwrap", "--", "true"]).exit_code == 2
    )
    assert runner.invoke(app, ["verify", "run-abc", "--sandbox", "bwrap"]).exit_code == 2

    # exec --sandbox none + inspect-run JSON & human output
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    env = {"AGPKG_HOME": str(tmp_path / "agpkg-home")}
    run_id = json.loads(
        runner.invoke(
            app, ["prepare", "coder::coder", "--target", str(repo), "--json"], env=env
        ).output
    )["run_id"]
    r_exec = runner.invoke(
        app,
        ["exec", run_id, "--role", "coder", "--sandbox", "none", "--json", "--", "echo", "OK_EXEC"],
        env=env,
    )
    assert r_exec.exit_code == 0 and "OK_EXEC" in json.loads(r_exec.output)["stdout"]

    insp = json.loads(runner.invoke(app, ["inspect-run", run_id, "--json"], env=env).output)
    assert insp["status"] == "RUNNING" and insp["exec_summary"]["total_calls"] == 1
    assert "1 call(s)" in runner.invoke(app, ["inspect-run", run_id], env=env).output
    assert runner.invoke(app, ["finish", run_id, "--cleanup", "--json"], env=env).exit_code == 0


def test_recipe_add_list_rm_and_prepare_cli(tmp_path: Path) -> None:
    env = {"AGPKG_HOME": str(tmp_path / "agpkg-home")}
    assert (
        json.loads(runner.invoke(app, ["recipe", "list", "--json"], env=env).output)["count"] == 0
    )

    ext_dir = tmp_path / "ext-flow"
    (ext_dir / "prompts").mkdir(parents=True)
    (ext_dir / "prompts" / "auditor.md").write_text("Audit read-only.\n", encoding="utf-8")
    (ext_dir / "agpkg.toml").write_text(
        'schema_version = "1.1"\n[agent]\nname = "ext-audit"\ndescription = "Ext"\n'
        '[lineage]\nkind = "audit"\nsource = "community"\nbranch = "main"\n'
        '[[roles]]\nid = "auditor"\nreadonly = true\nprompt_source = "local://prompts/auditor.md"\n'
        'allowed_tools = ["file_read"]\n',
        encoding="utf-8",
    )
    r_add = runner.invoke(app, ["recipe", "add", str(ext_dir), "--json"], env=env)
    assert (
        r_add.exit_code == 0
        and json.loads(r_add.output)["coord"] == "audit::community::ext-audit::main"
    )
    assert runner.invoke(app, ["recipe", "add", str(ext_dir), "--json"], env=env).exit_code != 0

    repo = tmp_path / "target"
    _init_git_repo(repo)
    r_prep = runner.invoke(
        app, ["prepare", "ext-audit::auditor", "--target", str(repo), "--json"], env=env
    )
    assert r_prep.exit_code == 0 and json.loads(r_prep.output)["agent_names"] == ["agpkg-runner-ro"]
    runner.invoke(
        app, ["finish", json.loads(r_prep.output)["run_id"], "--cleanup", "--json"], env=env
    )

    # Git file:// + //subpath + --ref + --name + --force + rm
    git_src = tmp_path / "git-src"
    init_git_repo(
        git_src,
        files={
            "recipes/sub/agpkg.toml": (ext_dir / "agpkg.toml").read_text(encoding="utf-8"),
            "recipes/sub/prompts/auditor.md": "Git auditor.\n",
        },
        message="add sub",
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=git_src, capture_output=True, text=True, check=True
    ).stdout.strip()
    git_url = f"file://{git_src.resolve()}//recipes/sub"
    r_ga = runner.invoke(
        app, ["recipe", "add", git_url, "--ref", sha, "--name", "git-alias", "--json"], env=env
    )
    assert r_ga.exit_code == 0 and json.loads(r_ga.output)["source_commit"] == sha
    assert (
        runner.invoke(
            app,
            ["recipe", "add", git_url, "--ref", sha, "--name", "git-alias", "--force", "--json"],
            env=env,
        ).exit_code
        == 0
    )
    assert runner.invoke(app, ["recipe", "rm", "git-alias", "--json"], env=env).exit_code == 0
    assert runner.invoke(app, ["recipe", "rm", "ext-audit", "--json"], env=env).exit_code == 0
    assert (
        json.loads(runner.invoke(app, ["recipe", "list", "--json"], env=env).output)["count"] == 0
    )


def test_bridge_responses_and_gemini_cli_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    r_help = runner.invoke(
        app, ["bridge", "responses", "--help"], env={"NO_COLOR": "1", "COLUMNS": "140"}
    )
    plain = re.sub(r"\x1b\[[0-9;]*m", "", r_help.output)
    for flag in ("--upstream-base-url", "--host", "--port", "--model"):
        assert flag in plain

    cap_resp: dict[str, object] = {}
    cap_gem: dict[str, object] = {}
    monkeypatch.setattr("agpkg.cli.run_responses_bridge", lambda **kw: cap_resp.update(kw))
    monkeypatch.setattr("agpkg.cli.run_gemini_bridge", lambda **kw: cap_gem.update(kw))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-bridge-test-key-000")

    assert (
        runner.invoke(
            app,
            [
                "bridge",
                "responses",
                "--upstream-base-url",
                "https://api.deepseek.com",
                "--host",
                "127.0.0.1",
                "--port",
                "18999",
                "--model",
                "deepseek-flash",
            ],
        ).exit_code
        == 0
    )
    assert cap_resp == {
        "upstream_base_url": "https://api.deepseek.com",
        "api_key": "sk-bridge-test-key-000",
        "host": "127.0.0.1",
        "port": 18999,
        "default_model": "deepseek-flash",
        "override_model": "deepseek-flash",
    }

    assert (
        runner.invoke(
            app,
            [
                "bridge",
                "gemini",
                "--upstream-base-url",
                "https://api.deepseek.com/v1",
                "--host",
                "127.0.0.1",
                "--port",
                "19001",
                "--model",
                "deepseek-flash",
            ],
        ).exit_code
        == 0
    )
    assert cap_gem == {
        "upstream_base_url": "https://api.deepseek.com/v1",
        "api_key": "sk-bridge-test-key-000",
        "host": "127.0.0.1",
        "port": 19001,
        "default_model": "deepseek-flash",
        "override_model": "deepseek-flash",
    }

    # Non-loopback host rejection surfaces as exit code 2
    monkeypatch.setattr(
        "agpkg.cli.run_responses_bridge",
        lambda **_kw: (_ for _ in ()).throw(ValueError("loopback hosts only")),
    )
    monkeypatch.setattr(
        "agpkg.cli.run_gemini_bridge",
        lambda **_kw: (_ for _ in ()).throw(ValueError("loopback hosts only")),
    )
    assert runner.invoke(app, ["bridge", "responses", "--host", "0.0.0.0"]).exit_code == 2
    assert runner.invoke(app, ["bridge", "gemini", "--host", "0.0.0.0"]).exit_code == 2


def test_parse_agent_ref_valid_and_invalid() -> None:
    assert parse_agent_ref("coder") == ("coder", None)
    assert parse_agent_ref("deep-code-review::reviewer") == ("deep-code-review", "reviewer")
    assert parse_agent_ref("optimize::local::researchboost::asm-opt@optimizer") == (
        "optimize::local::researchboost::asm-opt",
        "optimizer",
    )
    for bad in ("", "deep-code-review::", "::reviewer", "a::b::c"):
        with pytest.raises(RecipeValidationError):
            parse_agent_ref(bad)
