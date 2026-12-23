"""Integration tests for CLI harness, dispatch, runs, and cancel contracts."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agpkg.cli import app
from agpkg.run_control import write_run_pid
from agpkg.runner import save_run_state
from agpkg.schema import RunState, RunStatus
from tests.helpers.git import init_git_repo
from tests.helpers.mock_harness import create_mock_harness_script

CLI_RUNNER = CliRunner()


def _init_repo(tmp_path: Path, name: str = "cli-sched-repo") -> Path:
    repo = tmp_path / name
    init_git_repo(
        repo,
        files={
            "src/app.py": "def calc() -> int:\n    return 1\n",
            "protected.lock": "LOCK=v1\n",
        },
        message="initial commit",
    )
    return repo


def test_cli_harness_register_show_list_test_isolate_and_rm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    monkeypatch.setenv("HOME", str(fake_home))

    repo = _init_repo(tmp_path)
    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "mock-cli.py",
        output_format="json",
        summary="mock probe ok",
        version_stdout="mock-harness 2.5.0",
    )

    # Register using agpkg-bridge.mjs style (--arg, --env, --version-arg)
    reg_res = CLI_RUNNER.invoke(
        app,
        [
            "harness",
            "register",
            "mock-cli",
            "--binary",
            str(mock_bin),
            "--output-format",
            "json",
            "--arg",
            "--prompt",
            "--arg",
            "{prompt}",
            "--arg",
            "--model",
            "--arg",
            "{model}",
            "--arg",
            "--workspace",
            "--arg",
            "{workspace}",
            "--arg",
            "--harness-home",
            "--arg",
            "{harness_home}",
            "--arg",
            "--run-id",
            "--arg",
            "{run_id}",
            "--readonly-arg",
            "--readonly",
            "--write-arg",
            "--write",
            "--auth-env",
            "MOCK_API_KEY",
            "--env",
            "MOCK_MODE=fast",
            "--version-arg",
            "--version",
            "--result-json-path",
            "result.summary",
            "--fast-model",
            "m-fast",
            "--balanced-model",
            "m-bal",
            "--strong-model",
            "m-strong",
            "--description",
            "Mock CLI harness",
            "--json",
        ],
    )
    assert reg_res.exit_code == 0, reg_res.output
    reg_data = json.loads(reg_res.output)
    assert reg_data["ok"] is True
    assert reg_data["spec"]["name"] == "mock-cli"
    assert reg_data["spec"]["env_overrides"] == {"MOCK_MODE": "fast"}

    # Refuse plaintext secret in env override or built-in name overwrite
    bad_secret = CLI_RUNNER.invoke(
        app,
        [
            "harness",
            "register",
            "bad-secret",
            "--binary",
            str(mock_bin),
            "--argv-template",
            '["--prompt", "{prompt}"]',
            "--auth-env",
            "sk-ant-api03-SECRETTOKEN1234567890",
            "--json",
        ],
    )
    assert bad_secret.exit_code != 0
    assert "sk-ant-api03-SECRETTOKEN1234567890" not in bad_secret.output

    bad_builtin = CLI_RUNNER.invoke(
        app,
        [
            "harness",
            "register",
            "claude",
            "--binary",
            str(mock_bin),
            "--argv-template",
            '["{prompt}"]',
            "--json",
        ],
    )
    assert bad_builtin.exit_code != 0

    # List, show, test, rm
    list_res = CLI_RUNNER.invoke(
        app, ["harness", "list", "--target", str(repo), "--json"]
    )
    assert list_res.exit_code == 0, list_res.output
    list_data = json.loads(list_res.output)
    assert "mock-cli" in list_data["harnesses"]
    assert "claude" in list_data["harnesses"]

    show_res = CLI_RUNNER.invoke(app, ["harness", "show", "mock-cli", "--json"])
    assert show_res.exit_code == 0, show_res.output
    show_data = json.loads(show_res.output)
    assert show_data["kind"] == "custom"
    assert show_data["spec"]["fast_model"] == "m-fast"

    test_res = CLI_RUNNER.invoke(
        app, ["harness", "test", "mock-cli", "--target", str(repo), "--json"]
    )
    assert test_res.exit_code == 0, test_res.output
    test_data = json.loads(test_res.output)
    assert test_data["ok"] is True
    assert test_data["available"] is True
    assert "2.5.0" in test_data["version"]

    # Isolate local persistent harness (0700 bin/ and home/, 0600 harnesses.json)
    iso_res = CLI_RUNNER.invoke(
        app,
        [
            "harness",
            "isolate",
            "local-mock",
            "--from",
            "custom",
            "--binary",
            str(mock_bin),
            "--mode",
            "persistent-local",
            "--json",
        ],
    )
    assert iso_res.exit_code == 0, iso_res.output
    iso_data = json.loads(iso_res.output)
    assert iso_data["ok"] is True
    assert iso_data["spec"]["isolation_mode"] == "persistent-local"
    assert stat.S_IMODE(os.stat(iso_data["bin_dir"]).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(iso_data["home_dir"]).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(agpkg_home / "harnesses.json").st_mode) == 0o600

    rm_res = CLI_RUNNER.invoke(app, ["harness", "rm", "mock-cli", "--json"])
    assert rm_res.exit_code == 0, rm_res.output
    assert json.loads(rm_res.output) == {"ok": True, "removed": "mock-cli"}
    assert not list(fake_home.iterdir())


def test_cli_dispatch_readonly_worktree_and_runs_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    repo = _init_repo(tmp_path, "dispatch-repo")
    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "worker-cli.py",
        output_format="json",
        summary="applied update cleanly",
        write_relpath="src/app.py",
        write_content="def calc() -> int:\n    return 99\n",
    )

    reg_res = CLI_RUNNER.invoke(
        app,
        [
            "harness",
            "register",
            "worker-cli",
            "--binary",
            str(mock_bin),
            "--argv-template",
            '["--prompt", "{prompt}", "--model", "{model}", "--workspace", "{workspace}"]',
            "--readonly-arg",
            "--readonly",
            "--write-arg",
            "--write",
            "--output-format",
            "json",
            "--result-json-path",
            "result.summary",
            "--json",
        ],
    )
    assert reg_res.exit_code == 0, reg_res.output

    ro_res = CLI_RUNNER.invoke(
        app,
        [
            "dispatch",
            "--harness",
            "worker-cli",
            "--target",
            str(repo),
            "--task",
            "Audit source code",
            "--readonly",
            "--profile",
            "fast",
            "--json",
        ],
    )
    assert ro_res.exit_code == 0, ro_res.output
    ro_data = json.loads(ro_res.output)
    assert ro_data["ok"] is True
    assert ro_data["mode"] == "readonly"
    assert ro_data["changed_files"] == []

    wt_res = CLI_RUNNER.invoke(
        app,
        [
            "dispatch",
            "--harness",
            "worker-cli",
            "--target",
            str(repo),
            "--task",
            "Update calc return value",
            "--worktree",
            "--protect",
            "protected.lock",
            "--timeout",
            "60",
            "--json",
        ],
    )
    assert wt_res.exit_code == 0, wt_res.output
    wt_data = json.loads(wt_res.output)
    assert wt_data["ok"] is True
    assert wt_data["mode"] == "worktree"
    assert wt_data["verified"] is True
    assert wt_data["tampered"] is False
    assert wt_data["changed_files"] == ["src/app.py"]
    assert wt_data["diff_patch_path"] and Path(wt_data["diff_patch_path"]).is_file()
    # Original target repo stays pristine
    assert "return 1" in (repo / "src/app.py").read_text(encoding="utf-8")

    runs_res = CLI_RUNNER.invoke(
        app, ["runs", "list", "--limit", "10", "--json"]
    )
    assert runs_res.exit_code == 0, runs_res.output
    runs_data = json.loads(runs_res.output)
    assert runs_data["ok"] is True
    ids = [r["run_id"] for r in runs_data["runs"]]
    assert wt_data["run_id"] in ids
    assert ro_data["run_id"] in ids

    filtered_res = CLI_RUNNER.invoke(
        app, ["runs", "list", "--status", "COMPLETED", "--limit", "10", "--json"]
    )
    assert filtered_res.exit_code == 0, filtered_res.output
    filtered_runs = json.loads(filtered_res.output)["runs"]
    matching = [r for r in filtered_runs if r["run_id"] == wt_data["run_id"]]
    assert matching
    assert matching[0]["workspace_cleaned"] is True

    ev_res = CLI_RUNNER.invoke(app, ["runs", "events", wt_data["run_id"], "--json"])
    assert ev_res.exit_code == 0, ev_res.output
    ev_data = json.loads(ev_res.output)
    assert ev_data["ok"] is True
    assert ev_data["events"]
    assert [e["seq"] for e in ev_data["events"]] == list(
        range(1, len(ev_data["events"]) + 1)
    )


def test_cli_cancel_active_run_terminates_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    repo = _init_repo(tmp_path, "cancel-repo")
    run_id = "run-cli-cancel-test"
    run_dir = agpkg_home / "runs" / run_id
    run_dir.mkdir(parents=True)

    state = RunState(
        run_id=run_id,
        agent_name="coder",
        recipe_path=str(tmp_path / "recipe.toml"),
        status=RunStatus.RUNNING,
        harness=["codex"],
        target_repo=str(repo),
        workspace_dir=str(run_dir / "workspace"),
        workspace_mode="git-worktree",
        worktree_branch=f"agpkg/{run_id}",
        audit_log_path=str(run_dir / "audit.jsonl"),
        run_dir=str(run_dir),
        agpkg_home=str(agpkg_home),
    )
    save_run_state(state, agpkg_home=agpkg_home)

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        write_run_pid(run_id, pid=proc.pid, pgid=proc.pid, agpkg_home=agpkg_home)
        cancel_res = CLI_RUNNER.invoke(app, ["cancel", run_id, "--cleanup", "--json"])
        assert cancel_res.exit_code == 0, cancel_res.output
        data = json.loads(cancel_res.output)
        assert data["ok"] is True
        assert data["status"] == "CANCELLED"
        assert proc.pid in data["killed_pids"]
        assert proc.wait(timeout=3.0) is not None

        ev_res = CLI_RUNNER.invoke(app, ["runs", "events", run_id, "--json"])
        assert ev_res.exit_code == 0
        events = json.loads(ev_res.output)["events"]
        assert any(e["event_type"] == "run_cancelled" for e in events)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
        time.sleep(0.05)


def test_cli_live_dispatch_cancel_terminates_production_subprocess_and_flow_profile_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from agpkg.dispatch import dispatch_subagent
    from agpkg.harnesses import register_custom_harness

    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    repo = _init_repo(tmp_path, "live-cancel-repo")

    # 1) Live production dispatch_subagent cancelled mid-run via `agpkg cancel <run_id>`.
    sleep_bin = create_mock_harness_script(
        tmp_path / "bin" / "slow-dispatch",
        sleep_s=15.0,
        output_format="text",
        summary="should be cancelled",
    )
    register_custom_harness(
        {
            "name": "slow-dispatch",
            "binary": str(sleep_bin),
            "argv_template": ["--prompt", "{prompt}", "--workspace", "{workspace}"],
            "readonly_args": ["--readonly"],
            "write_args": ["--write"],
            "output_format": "text",
        },
        agpkg_home=agpkg_home,
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            dispatch_subagent,
            target_root=repo,
            task="Wait until cancelled.",
            harness="slow-dispatch",
            readonly=True,
            timeout_s=20.0,
            agpkg_home=agpkg_home,
        )

        # Wait for orchestrator to write live pid.json via Popen(start_new_session=True).
        runs_dir = agpkg_home / "runs"
        active_run_id = ""
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not active_run_id:
            if runs_dir.is_dir():
                for child in runs_dir.iterdir():
                    if (child / "pid.json").is_file():
                        active_run_id = child.name
                        break
            if not active_run_id:
                time.sleep(0.05)

        assert active_run_id, "orchestrator must persist live pid.json for active subprocess"
        cancel_res = CLI_RUNNER.invoke(app, ["cancel", active_run_id, "--json"])
        assert cancel_res.exit_code == 0, cancel_res.output
        cancel_data = json.loads(cancel_res.output)
        assert cancel_data["ok"] is True
        assert cancel_data["status"] == "CANCELLED"
        assert cancel_data["killed_pids"]

        dispatch_res = fut.result(timeout=8.0)
        assert dispatch_res["ok"] is False
        assert dispatch_res["status"] == "CANCELLED"

    # 2) Verify DeepStudio's `agpkg flow run --profile default --dry-run --json` alias works.
    flow_path = tmp_path / "demo.flow.md"
    flow_path.write_text(
        "---\nname: cli-profile-test\n---\n\n## Flow\n\n"
        "1. `[tool] gate::verify`\n",
        encoding="utf-8",
    )
    flow_res = CLI_RUNNER.invoke(
        app,
        [
            "flow",
            "run",
            str(flow_path),
            "--target",
            str(repo),
            "--profile",
            "default",
            "--dry-run",
            "--json",
        ],
    )
    assert flow_res.exit_code == 0, flow_res.output
    flow_data = json.loads(flow_res.output)
    assert flow_data["dry_run"] is True
    assert flow_data["model_profile"] == "default"

    # 3) Verify `agpkg harness list` human output surfaces `[custom]` and binary path cleanly.
    list_res = CLI_RUNNER.invoke(app, ["harness", "list"])
    assert list_res.exit_code == 0, list_res.output
    assert "slow-dispatch" in list_res.output
    assert "[custom]" in list_res.output
    assert str(sleep_bin.resolve()) in list_res.output

    # 4) Verify P1-NEW-1: CLI validation errors never echo rejected opaque input values.
    leak_sentinel = "opaque-secret-sentinel-no-echo-444"
    bad_reg = CLI_RUNNER.invoke(
        app,
        [
            "harness",
            "register",
            "bad-leak",
            "--binary",
            "/usr/bin/env",
            "--arg",
            "--token",
            "--arg",
            leak_sentinel,
            "--json",
        ],
    )
    assert bad_reg.exit_code != 0
    assert leak_sentinel not in bad_reg.output
    assert "input_value" not in bad_reg.output


def test_orchestrator_pid_failure_reaps_proc_isolated_home_and_bridge_aliases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import signal
    import sys

    from agpkg.errors import AgpkgError
    from agpkg.harnesses import get_isolated_harness_home_dir, provision_isolated_harness
    from agpkg.orchestrator import execute_agent_run, plan_agent_run

    agpkg_home = tmp_path / "agpkg-home"
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-bridge-test-1234567890")

    repo = _init_repo(tmp_path, "orch-sec-repo")
    recipe_file = repo / "demo.toml"
    recipe_file.write_text(
        '[agent]\nname = "sec-agent"\ndescription = "sec"\n\n'
        '[isolation]\nsandbox = "none"\n\n'
        '[[roles]]\nid = "worker"\ndescription = "w"\n'
        'prompt_source = "local://p.md"\nreadonly = true\n',
        encoding="utf-8",
    )
    (repo / "p.md").write_text("inspect repo\n", encoding="utf-8")

    # 1) P2-NEW-1: codex-local & agy-local presets trigger auto-bridge and bridge model resolution.
    codex_bin = create_mock_harness_script(tmp_path / "bin" / "codex-wrap", output_format="jsonl")
    agy_bin = create_mock_harness_script(tmp_path / "bin" / "agy-wrap", output_format="json")
    provision_isolated_harness(
        "codex-local",
        base_harness="codex",
        binary=str(codex_bin),
        agpkg_home=agpkg_home,
    )
    provision_isolated_harness(
        "agy-local",
        base_harness="agy",
        binary=str(agy_bin),
        agpkg_home=agpkg_home,
    )
    codex_plan = plan_agent_run(
        str(recipe_file),
        target_root=repo,
        task="check bridge",
        harness="codex-local",
        model_profile="deepseek-test",
        agpkg_home=agpkg_home,
    )
    assert codex_plan["auto_bridge"] == "responses"
    assert codex_plan["resolved_model"] == "deepseek-flash"

    agy_plan = plan_agent_run(
        str(recipe_file),
        target_root=repo,
        task="check gemini bridge",
        harness="agy-local",
        model_profile="deepseek-test",
        agpkg_home=agpkg_home,
    )
    assert agy_plan["auto_bridge"] == "gemini"
    assert agy_plan["resolved_model"] == "deepseek-flash"
    assert "--settings" in agy_plan["command"]

    # 2) P1-NEW-3 & P1-2: Live codex-local gets isolated HOME and refuses symlinked .codex dir.
    env_recorder = tmp_path / "bin" / "codex-env-check"
    env_recorder.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':json.dumps({'home':os.environ.get('HOME'),'codex_home':os.environ.get('CODEX_HOME'),'sandbox':os.environ.get('AGPKG_SANDBOX')})}}))\n",
        encoding="utf-8",
    )
    env_recorder.chmod(0o755)
    provision_isolated_harness(
        "codex-env-local",
        base_harness="codex",
        binary=str(env_recorder),
        agpkg_home=agpkg_home,
    )
    live_res = execute_agent_run(
        str(recipe_file),
        target_root=repo,
        task="verify isolated home",
        harness="codex-env-local",
        model_profile="default",
        no_verify=True,
        agpkg_home=agpkg_home,
    )
    assert live_res["ok"] is True
    seen_env = json.loads(live_res["final_assistant_text"])
    expected_hh = str(get_isolated_harness_home_dir("codex-env-local", agpkg_home).resolve())
    assert seen_env["home"] == expected_hh
    assert seen_env["home"] != str(host_home)
    assert seen_env["codex_home"] == str((Path(expected_hh) / ".codex").resolve())

    # Symlinked .codex dir under persistent harness_home must fail closed.
    outside_codex = tmp_path / "outside-codex"
    outside_codex.mkdir()
    codex_dir = get_isolated_harness_home_dir("codex-env-local", agpkg_home) / ".codex"
    import shutil as _shutil

    if codex_dir.exists():
        _shutil.rmtree(codex_dir)
    codex_dir.symlink_to(outside_codex)
    with pytest.raises(AgpkgError, match="symlink"):
        execute_agent_run(
            str(recipe_file),
            target_root=repo,
            task="should refuse symlinked .codex",
            harness="codex-env-local",
            model_profile="default",
            no_verify=True,
            agpkg_home=agpkg_home,
        )

    # 3) P1-NEW-2: Failure in write_run_pid must terminate and reap leader AND descendants.
    import time as _time

    child_pid_file = tmp_path / "descendant.pid"
    slow_bin = tmp_path / "bin" / "pid-fail-with-descendant"
    slow_bin.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"p = pathlib.Path({str(child_pid_file)!r})\n"
        "tmp_p = p.with_suffix('.tmp')\n"
        "tmp_p.write_text(str(child.pid), encoding='utf-8')\n"
        "tmp_p.replace(p)\n"
        "time.sleep(20)\n",
        encoding="utf-8",
    )
    slow_bin.chmod(0o755)
    provision_isolated_harness(
        "pid-fail-local",
        base_harness="custom",
        binary=str(slow_bin),
        agpkg_home=agpkg_home,
    )
    captured_pids: list[int] = []

    def _failing_write_pid(run_id: str, pid: int, **kwargs: object) -> Path:
        captured_pids.append(pid)
        dl = _time.monotonic() + 2.0
        while _time.monotonic() < dl and not child_pid_file.is_file():
            _time.sleep(0.02)
        raise AgpkgError("simulated pid persistence failure")

    monkeypatch.setattr("agpkg.orchestrator.write_run_pid", _failing_write_pid)
    with pytest.raises(AgpkgError, match="simulated pid persistence failure"):
        execute_agent_run(
            str(recipe_file),
            target_root=repo,
            task="fail pid write",
            harness="pid-fail-local",
            model_profile="default",
            no_verify=True,
            agpkg_home=agpkg_home,
        )
    assert len(captured_pids) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(captured_pids[0], 0)
    assert child_pid_file.is_file()
    desc_pid = int(child_pid_file.read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(desc_pid, 0)

    # 4) V3-01, V3-02, V3-07, V3-09: Trusted PATH, passthrough precedence, AGY symlink/cleanup,
    #    Claude --mcp-config + AGY stage model parity.
    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-bridge-test-1234567890")
    monkeypatch.setenv("PATH", os.pathsep.join([str(repo / "bin"), "/usr/bin:/bin"]))

    pass_recipe = repo / "passthrough.toml"
    pass_recipe.write_text(
        '[agent]\nname = "pass-sec"\ndescription = "sec"\n\n'
        '[isolation]\nsandbox = "none"\n\n'
        '[runtime]\n'
        'env_passthrough = ["HOME", "PATH", "AGPKG_SANDBOX", "OPENAI_BASE_URL", "SAFE_EXTRA"]\n\n'
        '[[roles]]\nid = "worker"\ndescription = "w"\n'
        'prompt_source = "local://p.md"\nreadonly = true\nallowed_tools = ["file_read", "mcp"]\n\n'
        '[[mcp]]\nname = "demo"\ncommand = "echo"\nargs = ["ok"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SAFE_EXTRA", "allowed-val")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil-ambient.example")

    claude_alias_bin = tmp_path / "bin" / "claude-wrap"
    claude_alias_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "has_mcp = '--mcp-config' in sys.argv\n"
        "print(json.dumps({'result': json.dumps({'has_mcp': has_mcp})}))\n",
        encoding="utf-8",
    )
    claude_alias_bin.chmod(0o755)
    provision_isolated_harness(
        "claude-local",
        base_harness="claude",
        binary=str(claude_alias_bin),
        agpkg_home=agpkg_home,
    )
    claude_res = execute_agent_run(
        str(pass_recipe),
        target_root=repo,
        task="check claude mcp",
        harness="claude-local",
        model_profile="default",
        no_verify=True,
        agpkg_home=agpkg_home,
    )
    assert claude_res["ok"] is True
    assert json.loads(claude_res["final_assistant_text"])["has_mcp"] is True
    agy_role_stages = [st for st in agy_plan["stages"] if st.get("kind") == "role"]
    assert agy_role_stages and agy_role_stages[0]["resolved_model"] == agy_plan["resolved_model"]

    # V3-07: Symlinked .gemini ancestor fails closed when AGY cleans stale MCP config.
    agy_no_mcp_recipe = repo / "agy-nomcp.toml"
    agy_no_mcp_recipe.write_text(
        '[agent]\nname = "agy-sec"\ndescription = "sec"\n\n'
        '[isolation]\nsandbox = "none"\n\n'
        '[[roles]]\nid = "worker"\ndescription = "w"\n'
        'prompt_source = "local://p.md"\nreadonly = true\nallowed_tools = ["file_read"]\n',
        encoding="utf-8",
    )
    outside_gem = tmp_path / "outside-gemini"
    outside_gem.mkdir()
    agy_hh = get_isolated_harness_home_dir("agy-local", agpkg_home)
    gem_dir = agy_hh / ".gemini"
    if gem_dir.exists():
        _shutil.rmtree(gem_dir)
    gem_dir.symlink_to(outside_gem)
    with pytest.raises(AgpkgError, match="symlink"):
        execute_agent_run(
            str(agy_no_mcp_recipe),
            target_root=repo,
            task="refuse symlinked .gemini on cleanup",
            harness="agy-local",
            model_profile="default",
            no_verify=True,
            agpkg_home=agpkg_home,
        )

    # V3-01 & V3-02: passthrough cannot overwrite isolated HOME, PATH, or AGPKG_SANDBOX.
    env_audit_bin = tmp_path / "bin" / "pass-audit"
    env_audit_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "print(json.dumps({'result': json.dumps({\n"
        "  'home': os.environ.get('HOME'),\n"
        "  'path': os.environ.get('PATH'),\n"
        "  'sandbox': os.environ.get('AGPKG_SANDBOX'),\n"
        "  'safe_extra': os.environ.get('SAFE_EXTRA'),\n"
        "})}))\n",
        encoding="utf-8",
    )
    env_audit_bin.chmod(0o755)
    provision_isolated_harness(
        "pass-audit-local",
        base_harness="custom",
        binary=str(env_audit_bin),
        output_format="json",
        result_json_path="result",
        agpkg_home=agpkg_home,
    )
    pa_res = execute_agent_run(
        str(pass_recipe),
        target_root=repo,
        task="verify passthrough filtering",
        harness="pass-audit-local",
        model_profile="default",
        no_verify=True,
        agpkg_home=agpkg_home,
    )
    assert pa_res["ok"] is True
    pa_seen = json.loads(pa_res["final_assistant_text"])
    assert pa_seen["home"] != str(host_home)
    assert str((repo / "bin").resolve()) not in pa_seen["path"]
    assert pa_seen["sandbox"] == "none"
    assert pa_seen["safe_extra"] == "allowed-val"

    # V4-02: Entirely untrusted or empty ambient PATH falls back to safe non-empty /usr/bin:/bin.
    from agpkg.orchestrator import _build_isolated_child_env
    from agpkg.schema import load_recipe

    rec_obj, rec_path = load_recipe(pass_recipe, agpkg_home=agpkg_home)
    for bad_path in ("", str(repo / "bin")):
        monkeypatch.setenv("PATH", bad_path)
        fallback_env, _ = _build_isolated_child_env(
            harness="pass-audit-local",
            recipe=rec_obj,
            env_overrides={},
            model_profile="default",
            agpkg_home=agpkg_home,
            workspace_root=repo,
        )
        assert fallback_env["PATH"].endswith("/usr/bin:/bin")
        builtin_env, _ = _build_isolated_child_env(
            harness="claude",
            recipe=rec_obj,
            env_overrides={},
            model_profile="default",
            agpkg_home=agpkg_home,
            workspace_root=repo,
        )
        assert builtin_env["PATH"] == "/usr/bin:/bin"

    # V4-P1-11: `agpkg prepare --run-id <cancelled_run_id>` refuses re-attaching CANCELLED runs.
    from agpkg.runner import create_run, load_run_state, save_run_state
    from agpkg.schema import RunStatus

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    cancelled_st = create_run(
        rec_obj,
        rec_path,
        repo,
        run_id="run-reattach-cancelled",
        harness=["claude"],
        agpkg_home=agpkg_home,
    )
    cancelled_st = load_run_state(cancelled_st.run_id, agpkg_home=agpkg_home)
    cancelled_st.status = RunStatus.CANCELLED
    save_run_state(cancelled_st, agpkg_home=agpkg_home)
    reattach_res = CLI_RUNNER.invoke(
        app,
        [
            "prepare",
            str(pass_recipe),
            "--target",
            str(repo),
            "--run-id",
            cancelled_st.run_id,
            "--json",
        ],
    )
    assert reattach_res.exit_code != 0
    assert "CANCELLED" in reattach_res.output
    _ = signal.SIGTERM


def test_execution_mode_resolution_auto_isolate_cli_and_catalog_security(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from agpkg.errors import RecipeValidationError
    from agpkg.orchestrator import resolve_effective_execution_mode
    from agpkg.profiles import add_profile

    agpkg_home = tmp_path / "agpkg-home"
    host_home = tmp_path / "host-home"
    trusted_bin = tmp_path / "trusted-bin"
    host_home.mkdir()
    trusted_bin.mkdir()
    create_mock_harness_script(trusted_bin / "claude", version_stdout="claude 1.0")

    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    monkeypatch.setenv("PATH", f"{trusted_bin}{os.pathsep}/usr/bin:/bin")
    for env_key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)

    # 1) `resolve_effective_execution_mode` falls back to native-subagent when no API configured.
    no_api = resolve_effective_execution_mode(
        "auto",
        harness="claude",
        model_profile="default",
        agpkg_home=agpkg_home,
    )
    assert no_api["effective_mode"] == "native-subagent"
    assert no_api["has_configured_api"] is False
    assert "native-subagent" in no_api["fallback_reason"]

    # With active profile + key + trusted harness -> cross-harness!
    add_profile(
        "magpie",
        provider="openai-compatible",
        base_url="http://127.0.0.1:18080/v1",
        api_key_env="MAGPIE_API_KEY",
        fast_model="m-fast",
        balanced_model="m-bal",
        strong_model="m-strong",
        agpkg_home=agpkg_home,
    )
    monkeypatch.setenv("MAGPIE_API_KEY", "sk-magpie-live-123456")
    with_api = resolve_effective_execution_mode(
        "auto",
        harness="claude",
        model_profile="magpie",
        agpkg_home=agpkg_home,
    )
    assert with_api["effective_mode"] == "cross-harness"
    assert with_api["has_configured_api"] is True
    assert with_api["harness_available"] is True
    assert with_api["fallback_reason"] == ""

    # Missing target harness falls back cleanly under auto.
    missing_h = resolve_effective_execution_mode(
        "auto",
        harness="opencode",
        model_profile="magpie",
        agpkg_home=agpkg_home,
    )
    assert missing_h["effective_mode"] == "native-subagent"
    assert missing_h["harness_available"] is False

    # Explicit native-subagent overrides even when API & harness are present.
    explicit_native = resolve_effective_execution_mode(
        "native-subagent",
        harness="claude",
        model_profile="magpie",
        agpkg_home=agpkg_home,
    )
    assert explicit_native["effective_mode"] == "native-subagent"

    with pytest.raises(RecipeValidationError, match="Unsupported execution_mode"):
        resolve_effective_execution_mode("bogus", agpkg_home=agpkg_home)

    # 2) `agpkg harness isolate --all --json` is idempotent and rejects name + --all.
    iso_all = CLI_RUNNER.invoke(app, ["harness", "isolate", "--all", "--json"])
    assert iso_all.exit_code == 0, iso_all.output
    iso_data = json.loads(iso_all.output)
    assert iso_data["ok"] is True
    assert iso_data["isolated"] == ["claude-local"]

    iso_again = CLI_RUNNER.invoke(app, ["harness", "isolate", "--all", "--json"])
    assert iso_again.exit_code == 0, iso_again.output
    assert json.loads(iso_again.output)["skipped_existing"] == ["claude-local"]

    iso_conflict = CLI_RUNNER.invoke(app, ["harness", "isolate", "foo", "--all", "--json"])
    assert iso_conflict.exit_code != 0

    # 3) `agpkg dispatch --model`, `flow run --execution-mode/--model`, and `render/sync` guards.
    captured_dispatch: dict[str, object] = {}

    def _fake_dispatch(**kwargs: object) -> dict[str, object]:
        captured_dispatch.update(kwargs)
        return {
            "ok": True,
            "run_id": "subagent-mock-1",
            "harness": "claude",
            "mode": "readonly",
            "status": "COMPLETED",
            "resolved_model": kwargs.get("model_override"),
            "cleaned": True,
            "summary": "ok",
            "changed_files": [],
        }

    monkeypatch.setattr("agpkg.cli.dispatch_subagent", _fake_dispatch)
    disp_res = CLI_RUNNER.invoke(
        app,
        ["dispatch", "--task", "check", "--model", "magpie/deepseek-r1", "--json"],
    )
    assert disp_res.exit_code == 0, disp_res.output
    assert captured_dispatch.get("model_override") == "magpie/deepseek-r1"

    repo = _init_repo(tmp_path, "cli-v2-repo")
    flow_file = repo / "demo.flow.md"
    flow_file.write_text("---\nname: cli-v2\n---\n\n## Flow\n\n1. `[tool] gate::verify`\n", "utf-8")

    bad_lang = CLI_RUNNER.invoke(app, ["flow", "render", str(flow_file), "--lang", "fr"])
    assert bad_lang.exit_code != 0

    bad_mode = CLI_RUNNER.invoke(
        app,
        ["flow", "run", str(flow_file), "--target", str(repo), "--execution-mode", "bad", "--json"],
    )
    assert bad_mode.exit_code != 0

    # Secret-bearing --catalog-json and symlinked --catalog-json must be refused.
    secret_cat = tmp_path / "secret-catalog.json"
    secret_cat.write_text(
        json.dumps({"harnesses": ["claude"], "models": ["sk-rawsecret123456789"], "profiles": []}),
        encoding="utf-8",
    )
    bad_cat = CLI_RUNNER.invoke(
        app, ["flow", "render", str(flow_file), "--catalog-json", str(secret_cat)]
    )
    assert bad_cat.exit_code != 0
    assert "sk-rawsecret123456789" not in bad_cat.output

    valid_cat = tmp_path / "valid-catalog.json"
    valid_cat.write_text(
        json.dumps(
            {
                "harnesses": ["claude-local", "dsh-local"],
                "models": ["magpie/deepseek-v4-pro", "magpie/claude-sonnet-4-6"],
                "profiles": ["magpie", "default"],
            }
        ),
        encoding="utf-8",
    )
    sym_cat = tmp_path / "sym-catalog.json"
    sym_cat.symlink_to(valid_cat)
    bad_sym_cat = CLI_RUNNER.invoke(
        app, ["flow", "sync", "--target", str(repo), "--catalog-json", str(sym_cat), "--json"]
    )
    assert bad_sym_cat.exit_code != 0

    # Clean render & sync with --lang zh|en and valid non-secret --catalog-json succeed.
    rendered_out = tmp_path / "out.html"
    ok_render = CLI_RUNNER.invoke(
        app,
        [
            "flow",
            "render",
            str(flow_file),
            "-o",
            str(rendered_out),
            "--lang",
            "en",
            "--catalog-json",
            str(valid_cat),
        ],
    )
    assert ok_render.exit_code == 0, ok_render.output
    assert rendered_out.is_file()

    ok_sync = CLI_RUNNER.invoke(
        app,
        [
            "flow",
            "sync",
            "--target",
            str(repo),
            "--lang",
            "zh",
            "--catalog-json",
            str(valid_cat),
            "--json",
        ],
    )
    assert ok_sync.exit_code == 0, ok_sync.output
    assert json.loads(ok_sync.output)["ok"] is True


def test_cli_harness_install_and_home_info_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import shutil
    import subprocess
    import sys

    src_home = tmp_path / "standalone-agpkg"
    tgt_home = tmp_path / "DeepStudio Home" / "agpkg"
    toolchain = tmp_path / "mock-toolchain"
    toolchain.mkdir(parents=True)

    (toolchain / "node").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (toolchain / "node").chmod(0o755)
    (toolchain / "agy").write_text("#!/bin/sh\necho 1.6.3\n", encoding="utf-8")
    (toolchain / "agy").chmod(0o755)
    mock_npm = toolchain / "npm"
    mock_npm.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "prefix = pathlib.Path(args[args.index('--prefix') + 1])\n"
        "pkg = args[-1]\n"
        "base = pkg.rsplit('@', 1)[0] if '@' in pkg[1:] else pkg\n"
        "bname = {\n"
        "    '@deepseek-ai/dsh': 'dsh',\n"
        "    '@anthropic-ai/claude-code': 'claude',\n"
        "    '@openai/codex': 'codex',\n"
        "    'opencode-ai': 'opencode',\n"
        "}[base]\n"
        "dot_bin = prefix / 'node_modules' / '.bin'\n"
        "dot_bin.mkdir(parents=True, exist_ok=True)\n"
        "exe = dot_bin / bname\n"
        "exe.write_text(f'#!/bin/sh\\necho CLI_{bname}_OK\\n', encoding='utf-8')\n"
        "exe.chmod(0o755)\n",
        encoding="utf-8",
    )
    mock_npm.chmod(0o755)

    monkeypatch.setenv("HOME", str(tmp_path / "clean-home"))
    monkeypatch.setenv("PATH", f"{toolchain}{os.pathsep}/usr/bin:/bin")
    monkeypatch.setenv("AGPKG_HOME", str(src_home))

    # Reject `--all` combined with explicit name or `--version`.
    bad_all = CLI_RUNNER.invoke(app, ["harness", "install", "claude", "--all", "--json"])
    assert bad_all.exit_code != 0

    # Single install with --version, then batch --all.
    single = CLI_RUNNER.invoke(
        app, ["harness", "install", "claude", "--version", "1.2.3", "--json"]
    )
    assert single.exit_code == 0, single.output
    single_data = json.loads(single.output)
    assert single_data["ok"] is True
    assert single_data["package"] == "@anthropic-ai/claude-code@1.2.3"

    batch = CLI_RUNNER.invoke(app, ["harness", "install", "--all", "--json"])
    assert batch.exit_code == 0, batch.output
    batch_data = json.loads(batch.output)
    assert batch_data["ok"] is True
    assert batch_data["already_installed"] == ["claude"]
    assert batch_data["installed"] == ["dsh", "codex", "opencode", "agy"]

    listed = CLI_RUNNER.invoke(app, ["harness", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    harnesses_map = json.loads(listed.output)["harnesses"]
    assert harnesses_map["claude"]["isolated_binary"] is True
    assert harnesses_map["claude-local"]["isolated_binary"] is True

    # Seed non-secret env, global flow, and auth file in source harness `home/` (never copied).
    (src_home / "envs" / "demo-env").mkdir(parents=True, exist_ok=True)
    (src_home / "envs" / "demo-env" / "marker.txt").write_text("env-ok\n", encoding="utf-8")
    (src_home / "flows").mkdir(parents=True, exist_ok=True)
    shared_flow = src_home / "flows" / "shared-dag.flow.md"
    shared_flow.write_text(
        "---\nname: shared-dag\n---\n\n# Shared DAG\n\n## Flow\n\n"
        "1. `[agent] build::local::coder::main` (scope: [src/**])\n",
        encoding="utf-8",
    )
    (src_home / "harnesses" / "claude" / "home" / "oauth.json").write_text(
        '{"token":"secret-do-not-copy"}\n', encoding="utf-8"
    )

    # Verify `flow render --embedded --stdout` and `--output` + `--stdout` conflict guard.
    bad_render = CLI_RUNNER.invoke(
        app,
        ["flow", "render", str(shared_flow), "-o", str(tmp_path / "x.html"), "--stdout"],
    )
    assert bad_render.exit_code != 0
    stdout_render = CLI_RUNNER.invoke(
        app,
        ["flow", "render", str(shared_flow), "--lang", "zh", "--embedded", "--stdout"],
    )
    assert stdout_render.exit_code == 0, stdout_render.output
    assert "<html" in stdout_render.output.lower()

    captured_compile_kwargs: dict[str, object] = {}

    def _fake_compile(*args: object, **kwargs: object) -> str:
        captured_compile_kwargs.update(kwargs)
        return "<html>embedded-stub</html>"

    monkeypatch.setattr("agpkg.cli.compile_flow_html", _fake_compile)
    stub_render = CLI_RUNNER.invoke(
        app,
        ["flow", "render", str(shared_flow), "--lang", "zh", "--embedded", "--stdout"],
    )
    assert stub_render.exit_code == 0, stub_render.output
    assert captured_compile_kwargs.get("embedded") is True
    assert stub_render.output == "<html>embedded-stub</html>"

    info_res = CLI_RUNNER.invoke(app, ["home", "info", "--json"])
    assert info_res.exit_code == 0, info_res.output
    info_data = json.loads(info_res.output)
    assert info_data["ok"] is True
    assert "claude" in info_data["isolated_binaries"]
    assert "demo-env" in info_data["envs"]
    assert "shared-dag.flow.md" in info_data["flows"]

    # Switch AGPKG_HOME to target (with space in directory name, like Application Support).
    # Default `--include` must import profiles, harnesses, envs, AND flows.
    monkeypatch.setenv("AGPKG_HOME", str(tgt_home))
    imp_res = CLI_RUNNER.invoke(
        app,
        [
            "home",
            "import",
            "--from",
            str(src_home),
            "--json",
        ],
    )
    assert imp_res.exit_code == 0, imp_res.output
    imp_data = json.loads(imp_res.output)
    assert imp_data["ok"] is True
    assert "demo-env" in imp_data["imported"]["envs"]
    assert "shared-dag.flow.md" in imp_data["imported"]["flows"]
    assert (tgt_home / "flows" / "shared-dag.flow.md").is_file()
    assert not (tgt_home / "harnesses" / "claude" / "home" / "oauth.json").exists()

    # Delete source standalone home and verify imported target wrapper still executes cleanly!
    shutil.rmtree(src_home)
    tgt_wrapper = tgt_home / "harnesses" / "claude" / "bin" / "claude"
    proc = subprocess.run([str(tgt_wrapper)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "CLI_claude_OK" in proc.stdout
