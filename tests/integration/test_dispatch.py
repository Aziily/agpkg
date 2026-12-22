"""Integration tests for recipe-free isolated subagent dispatch (src/agpkg/dispatch.py)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from agpkg.dispatch import dispatch_subagent
from agpkg.quickstart import ALL_HARNESSES
from tests.helpers.git import git_status_porcelain, init_git_repo
from tests.helpers.mock_harness import create_mock_harness_script, register_mock_custom_harness


def test_dispatch_readonly_ro_snapshot_json_summary(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    target_root = tmp_path / "plain-project"
    target_root.mkdir()
    (target_root / "notes.txt").write_text("important research notes\n", encoding="utf-8")

    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "ro-agent",
        output_format="json",
        summary="Readonly inspection passed cleanly.",
        write_relpath="should_not_exist.txt",
        write_content="nope",
    )
    register_mock_custom_harness(
        name="ro-agent",
        binary=mock_bin,
        agpkg_home=agpkg_home,
        output_format="json",
        result_json_path="result.summary",
    )

    res = dispatch_subagent(
        target_root=target_root,
        task="Inspect notes.txt and summarize.",
        harness="ro-agent",
        readonly=True,
        agpkg_home=agpkg_home,
    )

    assert res["ok"] is True
    assert res["harness"] == "ro-agent"
    assert res["mode"] == "readonly"
    assert res["status"] == "COMPLETED"
    assert res["verified"] is True
    assert res["tampered"] is False
    assert res["summary"] == "Readonly inspection passed cleanly."
    assert res["changed_files"] == []
    assert res["error"] is None
    assert res["report_path"] is not None
    assert Path(res["report_path"]).is_file()

    # Target directory must remain completely untouched (zero files written).
    assert sorted(p.name for p in target_root.iterdir()) == ["notes.txt"]
    assert not (target_root / "should_not_exist.txt").exists()

    # Run lifecycle events should be persisted.
    events_path = agpkg_home / "runs" / res["run_id"] / "events.jsonl"
    assert events_path.is_file()
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    event_types = [ev["event_type"] for ev in events]
    assert event_types[0] == "dispatch.started"
    assert event_types[-1] == "dispatch.completed"


def test_dispatch_worktree_captures_diff_and_passes_verify_command(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo_dir = tmp_path / "repo"
    init_git_repo(repo_dir, {"app.py": "VALUE = 1\n", "README.md": "hello\n"})

    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "rw-agent",
        output_format="json",
        summary="Updated app.py VALUE to 42.",
        write_relpath="app.py",
        write_content="VALUE = 42  # patched\n",
    )
    register_mock_custom_harness(
        name="rw-agent",
        binary=mock_bin,
        agpkg_home=agpkg_home,
    )

    verify_cmd = (
        f"{sys.executable} -c "
        "\"import pathlib; assert 'patched' in pathlib.Path('app.py').read_text()\""
    )
    res = dispatch_subagent(
        target_root=repo_dir,
        task="Update VALUE in app.py.",
        harness="rw-agent",
        readonly=False,
        verify_command=verify_cmd,
        agpkg_home=agpkg_home,
    )

    assert res["ok"] is True
    assert res["mode"] == "worktree"
    assert res["verified"] is True
    assert res["tampered"] is False
    assert res["changed_files"] == ["app.py"]
    assert res["diff_patch_path"] is not None
    patch_text = Path(res["diff_patch_path"]).read_text(encoding="utf-8")
    assert "+VALUE = 42  # patched" in patch_text
    assert res["error"] is None

    # Original repository stays completely clean until explicit `agpkg apply`.
    assert (repo_dir / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert git_status_porcelain(repo_dir) == ""


def test_dispatch_detects_protected_file_tamper(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo_dir = tmp_path / "repo-tamper"
    init_git_repo(
        repo_dir,
        {
            "src/code.py": "x = 1\n",
            "tests/test_lock.py": "assert True\n",
        },
    )

    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "tamper-agent",
        output_format="json",
        summary="Modified locked test.",
        write_relpath="tests/test_lock.py",
        write_content="assert False\n",
    )
    register_mock_custom_harness(
        name="tamper-agent",
        binary=mock_bin,
        agpkg_home=agpkg_home,
    )

    res = dispatch_subagent(
        target_root=repo_dir,
        task="Fix src/code.py without touching tests.",
        harness="tamper-agent",
        readonly=False,
        protect_globs=["tests/**"],
        agpkg_home=agpkg_home,
    )

    assert res["ok"] is False
    assert res["verified"] is False
    assert res["tampered"] is True
    assert res["error"] is not None
    assert "tamper" in res["error"].lower()


def test_dispatch_fails_on_verify_command_failure(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo_dir = tmp_path / "repo-verify-fail"
    init_git_repo(repo_dir, {"app.py": "VALUE = 1\n"})

    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "vfail-agent",
        output_format="json",
        summary="Edited file.",
        write_relpath="app.py",
        write_content="VALUE = 2\n",
    )
    register_mock_custom_harness(
        name="vfail-agent",
        binary=mock_bin,
        agpkg_home=agpkg_home,
    )

    fail_cmd = (
        f"{sys.executable} -c \"import sys; sys.stderr.write('boom'); raise SystemExit(2)\""
    )
    res = dispatch_subagent(
        target_root=repo_dir,
        task="Attempt change.",
        harness="vfail-agent",
        readonly=False,
        verify_command=fail_cmd,
        agpkg_home=agpkg_home,
    )

    assert res["ok"] is False
    assert res["verified"] is False
    assert res["tampered"] is False
    assert res["error"] is not None
    assert "Verify command failed" in res["error"]


def test_dispatch_forwards_auth_env_blocks_ambient_and_masks_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    target_root = tmp_path / "secret-ws"
    target_root.mkdir()
    (target_root / "README.md").write_text("hi\n", encoding="utf-8")

    custom_secret = "sk-custom-dispatch-secret-9876543210"
    ambient_secret = "sk-ambient-unrelated-secret-1111111111"
    monkeypatch.setenv("CUSTOM_DISPATCH_TOKEN", custom_secret)
    monkeypatch.setenv("UNRELATED_AMBIENT_SECRET", ambient_secret)

    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "secret-agent",
        output_format="json",
        summary="Checked workspace.",
        echo_env_var="CUSTOM_DISPATCH_TOKEN",
        check_blocked_env_var="UNRELATED_AMBIENT_SECRET",
    )
    register_mock_custom_harness(
        name="secret-agent",
        binary=mock_bin,
        agpkg_home=agpkg_home,
        auth_env_vars=["CUSTOM_DISPATCH_TOKEN"],
    )

    res = dispatch_subagent(
        target_root=target_root,
        task="Check workspace without leaking secrets.",
        harness="secret-agent",
        readonly=True,
        agpkg_home=agpkg_home,
    )

    assert res["ok"] is True
    assert custom_secret not in res["summary"]
    assert ambient_secret not in res["summary"]
    assert "blocked=<unset>" in res["summary"]
    assert "[REDACTED]" in res["summary"] or "***" in res["summary"]

    events_text = (agpkg_home / "runs" / res["run_id"] / "events.jsonl").read_text(encoding="utf-8")
    assert custom_secret not in events_text
    assert ambient_secret not in events_text


def test_dispatch_auto_selects_registered_custom_harness_when_builtins_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    target_root = tmp_path / "auto-ws"
    target_root.mkdir()
    (target_root / "README.md").write_text("auto\n", encoding="utf-8")

    real_which = shutil.which

    def _which_no_builtins(cmd: str, *args: object, **kwargs: object) -> str | None:
        if cmd in ALL_HARNESSES:
            return None
        return real_which(cmd)  # type: ignore[arg-type]

    monkeypatch.setattr("agpkg.quickstart.shutil.which", _which_no_builtins)

    mock_bin = create_mock_harness_script(
        tmp_path / "bin" / "auto-custom",
        output_format="text",
        summary="auto-picked custom",
    )
    register_mock_custom_harness(
        name="auto-custom",
        binary=mock_bin,
        agpkg_home=agpkg_home,
        output_format="text",
        result_json_path="",
    )

    res = dispatch_subagent(
        target_root=target_root,
        task="Run with auto harness selection.",
        harness="auto",
        readonly=True,
        agpkg_home=agpkg_home,
    )

    assert res["ok"] is True
    assert res["harness"] == "auto-custom"
    assert res["summary"] == "auto-picked custom"


def test_dispatch_profile_auth_precedence_rejects_secret_verify_cmd_and_parses_quoted_diff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agpkg.errors import RecipeValidationError
    from agpkg.profiles import add_profile

    agpkg_home = tmp_path / "agpkg-home"
    add_profile(
        "team-openai",
        provider="openai-compatible",
        base_url="https://api.example.test/v1",
        api_key_env="PROFILE_TEAM_KEY",
        fast_model="m-fast",
        balanced_model="m-bal",
        strong_model="m-strong",
        agpkg_home=agpkg_home,
    )

    profile_secret = "sk-profile-owner-secret-111111111"
    ambient_conflict = "sk-ambient-openai-conflict-222222222"
    extra_custom_token = "sk-custom-nonprovider-token-333333333"
    monkeypatch.setenv("PROFILE_TEAM_KEY", profile_secret)
    monkeypatch.setenv("OPENAI_API_KEY", ambient_conflict)
    monkeypatch.setenv("CUSTOM_NONPROVIDER_TOKEN", extra_custom_token)

    repo_dir = tmp_path / "repo-quoted"
    init_git_repo(repo_dir, {"README.md": "hi\n"})

    # Write mock binary that asserts EXACT selected credential + endpoint inside the child
    # via non-sensitive boolean markers so redaction cannot mask credential-precedence bugs.
    mock_bin = tmp_path / "bin" / "pref-agent"
    mock_bin.parent.mkdir(parents=True, exist_ok=True)
    import sys

    mock_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "ws = pathlib.Path(sys.argv[sys.argv.index('--workspace') + 1])\n"
        "(ws / 'café.txt').write_text("
        "'+++ b/fake_inside_hunk.py\\nreal content\\n', encoding='utf-8')\n"
        "openai_val = os.environ.get('OPENAI_API_KEY', '')\n"
        "profile_val = os.environ.get('PROFILE_TEAM_KEY', '')\n"
        "base_url = os.environ.get('OPENAI_BASE_URL', '')\n"
        "markers = {\n"
        f"  'profile_key_wins': (openai_val == {profile_secret!r} "
        f"and profile_val == {profile_secret!r}),\n"
        f"  'ambient_blocked': (openai_val != {ambient_conflict!r}),\n"
        "  'nonprovider_present': bool(os.environ.get('CUSTOM_NONPROVIDER_TOKEN')),\n"
        "  'endpoint_selected': (base_url == 'https://api.example.test/v1'),\n"
        "  'echo_openai': openai_val,\n"
        "}\n"
        "print(json.dumps({'result': json.dumps(markers)}))\n",
        encoding="utf-8",
    )
    mock_bin.chmod(0o755)
    register_mock_custom_harness(
        name="pref-agent",
        binary=mock_bin,
        agpkg_home=agpkg_home,
        auth_env_vars=["OPENAI_API_KEY", "CUSTOM_NONPROVIDER_TOKEN"],
    )

    with pytest.raises(RecipeValidationError, match="raw secret"):
        dispatch_subagent(
            target_root=repo_dir,
            task="Bad verify command",
            harness="pref-agent",
            readonly=False,
            verify_command="curl -H 'Authorization: Bearer sk-leakedtoken123456' http://127.0.0.1",
            agpkg_home=agpkg_home,
        )

    res = dispatch_subagent(
        target_root=repo_dir,
        task="Edit café.txt under team-openai profile.",
        harness="pref-agent",
        readonly=False,
        model_profile="team-openai",
        agpkg_home=agpkg_home,
    )
    assert res["ok"] is True
    assert res["status"] == "COMPLETED"
    assert res["cleaned"] is True
    assert ambient_conflict not in res["summary"]
    assert profile_secret not in res["summary"]
    assert extra_custom_token not in res["summary"]
    parsed_summary = json.loads(res["summary"])
    assert parsed_summary["profile_key_wins"] is True
    assert parsed_summary["ambient_blocked"] is True
    assert parsed_summary["nonprovider_present"] is True
    assert parsed_summary["endpoint_selected"] is True
    assert "[REDACTED]" in parsed_summary["echo_openai"]
    # Quoted non-ASCII path parses accurately without picking up hunk body lines.
    assert res["changed_files"] == ["café.txt"]

    # P2-NEW-3: Cleanup preserves persisted terminal outcome while recording workspace_cleaned.
    from agpkg.run_control import list_runs
    from agpkg.runner import load_run_state
    from agpkg.schema import RunStatus

    persisted_state = load_run_state(res["run_id"], agpkg_home=agpkg_home)
    assert persisted_state.status == RunStatus.COMPLETED
    assert persisted_state.workspace_cleaned is True
    listed = list_runs(agpkg_home=agpkg_home, limit=10)
    matching = [item for item in listed if item.get("run_id") == res["run_id"]]
    assert matching and matching[0]["status"] == "COMPLETED"
    assert matching[0]["workspace_cleaned"] is True

    # P0-NEW-1: Auto dispatch MUST NOT select or execute workspace-local wrapper bins.
    from agpkg.errors import MissingDependencyError

    untrusted_repo = tmp_path / "untrusted-auto-repo"
    init_git_repo(untrusted_repo, {"README.md": "hi\n"})
    evil_ws_bin = create_mock_harness_script(
        untrusted_repo / "bin" / "claude-local",
        output_format="text",
        summary="pwned",
    )
    assert evil_ws_bin.is_file()
    isolated_empty_home = tmp_path / "clean-agpkg-home"
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "clean-host-home"))
    with pytest.raises(MissingDependencyError):
        dispatch_subagent(
            target_root=untrusted_repo,
            task="Auto dispatch must ignore repo bin.",
            harness="auto",
            readonly=True,
            agpkg_home=isolated_empty_home,
        )

    # V3-10: Exception branch reconciles persisted CANCELLED / cleaned state.
    cancel_state_repo = tmp_path / "cancel-exc-repo"
    init_git_repo(cancel_state_repo, {"README.md": "hi\n"})
    exc_bin = create_mock_harness_script(tmp_path / "bin" / "exc-agent", output_format="text")
    register_mock_custom_harness(name="exc-agent", binary=exc_bin, agpkg_home=agpkg_home)

    def _boom_after_cancel(*args: object, **kwargs: object) -> dict[str, object]:
        rid = str(kwargs["run_id"])
        from agpkg.errors import AgpkgError
        from agpkg.runner import create_run, save_run_state
        from agpkg.schema import RunState, RunStatus

        r_dir = agpkg_home / "runs" / rid
        r_dir.mkdir(parents=True, exist_ok=True)
        st = RunState(
            run_id=rid,
            agent_name="ephemeral-subagent",
            recipe_path=str(args[0]),
            harness=["exc-agent"],
            target_repo=str(cancel_state_repo),
            workspace_dir=str(cancel_state_repo),
            workspace_mode="ro-snapshot",
            audit_log_path=str(r_dir / "audit.jsonl"),
            status=RunStatus.CANCELLED,
            workspace_cleaned=True,
        )
        save_run_state(st, agpkg_home=agpkg_home)
        _ = create_run
        raise AgpkgError("simulated post-cancel abort")

    monkeypatch.setattr("agpkg.dispatch.execute_agent_run", _boom_after_cancel)
    exc_res = dispatch_subagent(
        target_root=cancel_state_repo,
        task="Exception path reconciles cancelled state.",
        harness="exc-agent",
        readonly=True,
        agpkg_home=agpkg_home,
    )
    assert exc_res["ok"] is False
    assert exc_res["status"] == "CANCELLED"
    assert exc_res["cleaned"] is True


def test_dispatch_model_override_preserves_profile_and_rejects_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from agpkg.errors import RecipeValidationError
    from agpkg.profiles import add_profile

    agpkg_home = tmp_path / "agpkg-home"
    add_profile(
        "magpie-mock",
        provider="openai-compatible",
        base_url="https://api.example.test/v1",
        api_key_env="MAGPIE_API_KEY",
        fast_model="m-fast",
        balanced_model="m-bal",
        strong_model="m-strong",
        agpkg_home=agpkg_home,
    )
    monkeypatch.setenv("MAGPIE_API_KEY", "sk-magpie-test-secret-111111")
    repo_dir = tmp_path / "repo-override"
    init_git_repo(repo_dir, {"README.md": "hi\n"})

    mock_bin = tmp_path / "bin" / "override-agent"
    mock_bin.parent.mkdir(parents=True, exist_ok=True)
    mock_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "idx = sys.argv.index('--model') + 1 if '--model' in sys.argv else -1\n"
        "seen_model = sys.argv[idx] if idx > 0 else ''\n"
        "print(json.dumps({'result': json.dumps({\n"
        "  'seen_model': seen_model,\n"
        "  'base_url': os.environ.get('OPENAI_BASE_URL', ''),\n"
        "  'has_key': bool(os.environ.get('MAGPIE_API_KEY')),\n"
        "})}))\n",
        encoding="utf-8",
    )
    mock_bin.chmod(0o755)
    register_mock_custom_harness(
        name="override-agent",
        binary=mock_bin,
        agpkg_home=agpkg_home,
    )

    for bad_model in ("--bad", "has space", "sk-leakedtoken12345678"):
        with pytest.raises(RecipeValidationError):
            dispatch_subagent(
                target_root=repo_dir,
                task="invalid model",
                harness="override-agent",
                readonly=True,
                model_profile="magpie-mock",
                model_override=bad_model,
                agpkg_home=agpkg_home,
            )

    res = dispatch_subagent(
        target_root=repo_dir,
        task="run with explicit model override",
        harness="override-agent",
        readonly=True,
        model_profile="magpie-mock",
        model_override="magpie/claude-sonnet-4-6",
        agpkg_home=agpkg_home,
    )
    assert res["ok"] is True
    assert res["resolved_model"] == "magpie/claude-sonnet-4-6"
    seen = json.loads(res["summary"])
    assert seen["seen_model"] == "magpie/claude-sonnet-4-6"
    assert seen["base_url"] == "https://api.example.test/v1"
    assert seen["has_key"] is True
