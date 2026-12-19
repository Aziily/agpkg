"""Consolidated security, isolation, anti-tamper, and hardening test suite.

Covers all distinct security and isolation invariants across six layers:
1. Secret redaction & safe atomic writes
2. Run ID / artifact path containment & store/env/authoring hardening
3. Workspace isolation, physical `hidden_paths` stripping & git-history sealing
4. Sandbox policy, `exec_in_run` env_passthrough, `finish_run` PID reaping & MCP restore
5. SHA-256 anti-tamper (`PASS`/`FAIL_TAMPERED`), symlink defense & forged `.pyc` defense
6. `agpkg apply --check`, loopback bridge auth tokens, run-scoped MCP wiring & package integrity
"""

from __future__ import annotations

import json
import logging
import os
import py_compile
import re
import ssl
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from agpkg.adapters.base import build_system_prompt_body, merge_mcp_json_config
from agpkg.bridges._common import _build_upstream_ssl_context, resolve_chat_completions_url
from agpkg.bridges.gemini_proxy import GeminiToChatBridge
from agpkg.bridges.responses_proxy import ResponsesToChatBridge
from agpkg.cli import app
from agpkg.env_manager import (
    _render_install_step,
    create_env,
    env_name_for_recipe,
    inspect_env,
    install_package,
    list_envs,
)
from agpkg.errors import AgpkgError, RecipeValidationError, RunStateError, TamperDetectedError
from agpkg.exec_env import (
    probe_isolation_runtime,
    resolve_effective_sandbox,
    run_isolated_command,
)
from agpkg.fidelity import build_freeze_manifest, compute_sha256, verify_freeze_manifest
from agpkg.flow.html_compiler import compile_flow_html
from agpkg.flow.parser import parse_flow_md
from agpkg.flow.runtime import execute_flow
from agpkg.integrations.nanolize import (
    _ensure_isolated_test_env,
    probe_nanolize_mcp_stdio,
    validate_nanolize_job_id,
    verify_nanolize_job,
)
from agpkg.integrations.researchboost import (
    RBA_FINAL_MARKER_REL,
    freeze_rba_phase1,
    verify_rba_accept_gate,
    verify_rba_judge_manifest,
)
from agpkg.orchestrator import (
    _extract_final_assistant_text,
    _run_verify_checkpoint,
    execute_agent_run,
)
from agpkg.paths import (
    get_envs_dir,
    get_runs_dir,
    run_dir_for,
    sanitize_json_value,
    validate_run_artifact_path,
    validate_run_id,
    write_redacted_json,
    write_redacted_text,
)
from agpkg.recipe_authoring import scaffold_recipe
from agpkg.recipe_store import remove_installed_recipe
from agpkg.redaction import SecretRedactingFilter, redact_secrets
from agpkg.runner import (
    _terminate_pid,
    append_audit_log,
    apply_run_patch,
    create_run,
    dispatch_freeze_run,
    dispatch_verify_run,
    exec_in_run,
    finish_run,
    freeze_run,
    inspect_run,
    load_run_state,
    resolve_allowed_git_root,
    save_run_state,
    verify_run,
)
from agpkg.schema import (
    AgentMeta,
    EnvMetadata,
    IsolationSpec,
    Recipe,
    RunState,
    RunStatus,
    load_recipe,
)
from agpkg.store import fetch_upstream, isolated_git_env, run_git
from agpkg.workspace import (
    _rmtree_force,
    capture_git_diff,
    cleanup_workspace,
    prepare_workspace,
    seal_workspace_for_hidden_paths,
    strip_hidden_paths,
)
from tests.helpers.git import git as _git

CLI_RUNNER = CliRunner()
REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Shared lightweight fixtures & helpers
# ---------------------------------------------------------------------------


def _init_repo(repo: Path, *, with_secrets: bool = False) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Agpkg Security Test")
    _git(repo, "config", "user.email", "sec@agpkg.local")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def value() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "bench").mkdir(exist_ok=True)
    (repo / "bench" / "judge.py").write_text("EXPECTED = 2\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_contract.py").write_text(
        "import sys, pathlib\n"
        "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))\n"
        "from src.app import value\n\n"
        "def test_value():\n    assert value() == 2\n",
        encoding="utf-8",
    )
    if with_secrets:
        (repo / "secret_notes").mkdir(exist_ok=True)
        (repo / "secret_notes" / "formulator.md").write_text(
            "CANARY_SECRET_DIR_CONTENT\n", encoding="utf-8"
        )
        (repo / "secret_file.txt").write_text("CANARY_SECRET_FILE_CONTENT\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _write_recipe(
    recipe_dir: Path,
    *,
    name: str = "sec-agent",
    workspace_mode: str = "git-worktree",
    sandbox: str = "native",
    env_passthrough: list[str] | None = None,
    readonly_paths: list[str] | None = None,
    hidden_paths: list[str] | None = None,
    hash_protected_globs: list[str] | None = None,
    verify_command: str = "python3 -c 'print(\"ok\")'",
    cleanup_command: str = "",
    roles_toml: str = "",
) -> tuple[Recipe, Path]:
    recipe_dir.mkdir(parents=True, exist_ok=True)
    toml_text = (
        'schema_version = "1.0"\n\n'
        "[agent]\n"
        f"name = {json.dumps(name)}\n"
        'version = "0.1.0"\n'
        'description = "Security & isolation test recipe"\n'
        'integration_mode = "native_subagent"\n\n'
        "[runtime]\n"
        'python = ">=3.11"\n'
        'system_bins = ["git"]\n'
        f"env_passthrough = {json.dumps(env_passthrough or [])}\n\n"
        "[isolation]\n"
        f"workspace_mode = {json.dumps(workspace_mode)}\n"
        f"sandbox = {json.dumps(sandbox)}\n"
        f"readonly_paths = {json.dumps(readonly_paths or [])}\n"
        f"hidden_paths = {json.dumps(hidden_paths or [])}\n\n"
        "[fidelity]\n"
        f"hash_protected_globs = {json.dumps(hash_protected_globs or [])}\n"
        f"verify_command = {json.dumps(verify_command)}\n"
        f"cleanup_command = {json.dumps(cleanup_command)}\n\n"
        f"{roles_toml}\n"
    )
    path = recipe_dir / "agpkg.toml"
    path.write_text(toml_text, encoding="utf-8")
    return load_recipe(path)


def _sample_patch() -> str:
    return (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def value() -> int:\n"
        "-    return 1\n"
        "+    return 2\n"
    )


def _write_verified_regular_run(
    agpkg_home: Path,
    run_id: str,
    target_repo: Path,
    *,
    patch_text: str | None = None,
    verify_ok: bool = True,
    verify_status: str = "PASS",
    write_report: bool = True,
) -> Path:
    rdir = run_dir_for(run_id, agpkg_home)
    rdir.mkdir(parents=True, exist_ok=True)
    diff_path = rdir / "diff.patch"
    diff_path.write_text(_sample_patch() if patch_text is None else patch_text, encoding="utf-8")
    state_payload = {
        "run_id": run_id,
        "agent_name": "smoke-refactor",
        "recipe_path": str(agpkg_home / "recipes" / "smoke-refactor" / "agpkg.toml"),
        "target_repo": str(target_repo),
        "workspace_dir": str(rdir / "workspace"),
        "workspace_mode": "git-worktree",
        "harness": ["claude"],
        "status": "COMPLETED",
        "audit_log_path": str(rdir / "audit.jsonl"),
        "report_path": str(rdir / "report.json") if write_report else None,
    }
    (rdir / "state.json").write_text(json.dumps(state_payload), encoding="utf-8")
    if write_report:
        report_payload = {
            "ok": verify_ok,
            "status": verify_status,
            "run_id": run_id,
            "diff_path": str(diff_path),
            "tampered": [] if verify_ok else ["tests/test_contract.py"],
        }
        (rdir / "report.json").write_text(json.dumps(report_payload), encoding="utf-8")
    return rdir


def _write_flow_run(
    agpkg_home: Path,
    run_id: str,
    target_repo: Path,
    *,
    ok: bool = True,
    patch_text: str | None = None,
) -> Path:
    rdir = run_dir_for(run_id, agpkg_home)
    rdir.mkdir(parents=True, exist_ok=True)
    diff_path = rdir / "diff.patch"
    diff_path.write_text(_sample_patch() if patch_text is None else patch_text, encoding="utf-8")
    (rdir / "flow_report.json").write_text(
        json.dumps(
            {
                "ok": ok,
                "run_id": run_id,
                "target_root": str(target_repo),
                "diff_path": str(diff_path),
                "halt_reason": None if ok else "gate::verify failed",
            }
        ),
        encoding="utf-8",
    )
    return rdir


def _create_mcp_recipe(recipe_dir: Path) -> Path:
    recipe_dir.mkdir(parents=True, exist_ok=True)
    (recipe_dir / "worker.md").write_text("You are a test worker.\n", encoding="utf-8")
    (recipe_dir / "agpkg.toml").write_text(
        """schema_version = "1.1"

[agent]
name = "mcp-smoke"
version = "0.1.0"
description = "Test recipe with run-scoped external MCP server"
integration_mode = "native_subagent"

[lineage]
kind = "verify"
source = "local"
branch = "main"
tier = "verified_live"

[runtime]
python = ">=3.11"
system_bins = ["git"]

[isolation]
workspace_mode = "git-worktree"
sandbox = "none"

[fidelity]
verify_command = "true"
hash_protected_globs = ["src/app.py"]

[harness]
capabilities = ["file_read", "mcp"]
model_tier = "fast"

[[roles]]
id = "worker"
description = "Read-only worker"
readonly = true
model_tier = "fast"
allowed_tools = ["file_read", "mcp"]
prompt_source = "local://worker.md"

[[mcp]]
name = "demo-lsp"
command = "/usr/bin/env"
args = ["echo", "mcp-demo"]
""",
        encoding="utf-8",
    )
    return recipe_dir / "agpkg.toml"


class _MockChatUpstream(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        raw = json.dumps(
            {
                "id": "chatcmpl-test",
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


# ===========================================================================
# 1. Secret Redaction & Atomic Writes
# ===========================================================================


def test_redaction_json_headers_git_urls_sk_boundaries_and_log_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_env = "my_super_secret_token_value_999"
    monkeypatch.setenv("CUSTOM_LLM_TOKEN", secret_env)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-dictkeysecret9988776655")

    payload = {
        "plain_auth": "Authorization: Bearer super_secret_token_123",
        "plain_api": "x-api-key: another_secret_456",
        "quoted": '{"Authorization": "Bearer json_bearer_789", "X-Goog-Api-Key": "gw-tok-99"}',
        "https_user_pass": "https://alice:topSecretPass123@example.com/org/repo.git",
        "https_empty_user": "https://:emptyUserToken456@example.com/org/repo.git",
        "https_single_pat": "https://glpat-secretToken123456@gitlab.com/org/repo.git",
        "git_user_pass": "git://bot:gitProtocolSecret789@git.example.com/org/repo.git",
        "ssh_user_pass": "ssh://deploy:sshSecretPass321@git.example.com/org/repo.git",
        "benign_ssh_git": "ssh://git@github.com/org/repo.git",
        "query_url": "https://api.example.com/v1?api_key=my_query_key_123&token=tok_456&ok=1",
        "gh_pat": "ghp_1234567890abcdef1234567890abcdef1234",
        "custom_env": f"Bearer {secret_env}",
    }
    redacted_raw = redact_secrets(json.dumps(payload, indent=2))
    parsed = json.loads(redacted_raw)  # Must remain valid JSON!

    for forbidden in (
        "super_secret_token_123",
        "another_secret_456",
        "json_bearer_789",
        "gw-tok-99",
        "topSecretPass123",
        "emptyUserToken456",
        "glpat-secretToken123456",
        "gitProtocolSecret789",
        "sshSecretPass321",
        "my_query_key_123",
        "tok_456",
        "ghp_1234567890abcdef1234567890abcdef1234",
        secret_env,
    ):
        assert forbidden not in redacted_raw
    assert parsed["benign_ssh_git"] == "ssh://git@github.com/org/repo.git"
    assert parsed["query_url"].endswith("&ok=1")
    assert parsed["https_user_pass"] == "https://alice:[REDACTED]@example.com/org/repo.git"


def test_redaction_sk_word_boundaries_dict_keys_and_atomic_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-dictkeysecret9988776655")
    safe_line = "'asterisk-exception': {'id': 'Asterisk-exception', 'pkg': 'flask-sqlalchemy'}"
    assert redact_secrets(safe_line) == safe_line
    assert "[REDACTED_KEY]" in redact_secrets("OPENAI_API_KEY=sk-1234567890abcdef1234")

    # Dict keys & atomic writers redact secrets without leaving *.tmp* files.
    sanitized = sanitize_json_value(
        {"header-sk-dictkeysecret9988776655": "https://u:pass123@example.com/r"}
    )
    assert all("sk-dictkeysecret9988776655" not in k for k in sanitized)
    assert all("pass123" not in v for v in sanitized.values())

    json_out = tmp_path / "out.json"
    write_redacted_json(json_out, {"key_sk-dictkeysecret9988776655": "ok"})
    assert "sk-dictkeysecret9988776655" not in json_out.read_text(encoding="utf-8")
    txt_out = tmp_path / "out.txt"
    write_redacted_text(txt_out, "token=sk-dictkeysecret9988776655\n")
    assert "sk-dictkeysecret9988776655" not in txt_out.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp*"))


def test_secret_redacting_log_filter_redacts_args_and_exc_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_env = "my_super_secret_token_value_999"
    monkeypatch.setenv("CUSTOM_LLM_TOKEN", secret_env)
    filt = SecretRedactingFilter()
    try:
        raise RuntimeError(f"upstream failed with X-Goog-Api-Key: {secret_env}")
    except RuntimeError:
        rec = logging.LogRecord(
            "t",
            logging.ERROR,
            __file__,
            1,
            "Header %s",
            (f"X-Goog-Api-Key: {secret_env}",),
            sys.exc_info(),
        )
    assert filt.filter(rec) is True
    assert secret_env not in rec.getMessage()
    assert secret_env not in (rec.exc_text or "")

    rec_empty = logging.LogRecord("t", logging.INFO, __file__, 2, "clean", (), (None, None, None))
    assert filt.filter(rec_empty) is True and rec_empty.exc_text is None


def test_secret_redaction_in_run_artifacts_and_flow_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_secret = "sk-deepseeksecret9876543210xyz"
    monkeypatch.setenv("DEEPSEEK_API_KEY", fake_secret)

    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_repo(tmp_path / "repo")
    recipe, recipe_path = _write_recipe(
        tmp_path / "recipe",
        name="redact-agent",
        verify_command=f"echo verify_leaked={fake_secret}",
    )

    state = create_run(recipe, recipe_path, repo, agpkg_home=agpkg_home, run_id="run-redact")
    state.metadata["debug_note"] = f"Authorization: Bearer {fake_secret}"
    save_run_state(state, agpkg_home=agpkg_home)

    exec_res = exec_in_run(
        "run-redact",
        ["sh", "-c", f"echo out={fake_secret}; echo err={fake_secret} >&2"],
        agpkg_home=agpkg_home,
    )
    assert fake_secret not in exec_res["stdout"]
    assert fake_secret not in exec_res["stderr"]

    verify_res = verify_run("run-redact", agpkg_home=agpkg_home)
    assert verify_res.ok is True and fake_secret not in verify_res.verify_stdout

    run_dir = get_runs_dir(agpkg_home) / "run-redact"
    for fname in ("state.json", "audit.jsonl", "report.json"):
        raw = (run_dir / fname).read_text(encoding="utf-8")
        assert fake_secret not in raw and "[REDACTED" in raw

    # Flow HTML compiler also redacts secrets in prose.
    doc = parse_flow_md(
        f"---\nagpkg_flow: 1\nname: safe-html\nprovenance: flow::local::safe-html::main\n"
        f"harnesses: [claude]\n---\n\n# safe-html\n\n> Uses {fake_secret}\n\n"
        "## Flow\n1. `[agent] plan::local::brainstorm::main`\n",
        resolve_recipes=True,
    )
    assert fake_secret not in compile_flow_html(doc)


# ===========================================================================
# 2. Path / Symlink Containment & Store / Env / Authoring Hardening
# ===========================================================================


def test_validate_run_id_and_artifact_path_containment(tmp_path: Path) -> None:
    for bad_id in (
        "",
        ".",
        "..",
        "../escape",
        "foo/bar",
        "foo\\bar",
        "/tmp/abs",
        "a..b",
        "a\x00b",
        "-dash",
    ):
        with pytest.raises(RunStateError, match="Invalid run_id"):
            validate_run_id(bad_id)
        with pytest.raises(RunStateError, match="Invalid run_id"):
            run_dir_for(bad_id, agpkg_home=tmp_path)


def test_artifact_path_containment_allows_prefix_symlink_rejects_internal_symlink(
    tmp_path: Path,
) -> None:
    real_base = tmp_path / "real-base"
    real_run = real_base / "run-1"
    real_run.mkdir(parents=True)
    artifact = real_run / "manifest.json"
    artifact.write_text("{}", encoding="utf-8")
    prefix_link = tmp_path / "link-base"
    prefix_link.symlink_to(real_base)

    unresolved_run = prefix_link / "run-1"
    assert (
        validate_run_artifact_path(unresolved_run / "manifest.json", unresolved_run, label="m")
        == artifact.resolve()
    )

    inside_dir = real_run / "real_sub"
    inside_dir.mkdir()
    (inside_dir / "nested.json").write_text("{}", encoding="utf-8")
    (real_run / "link_sub").symlink_to(inside_dir)
    with pytest.raises(RunStateError, match="Refusing symlinked m"):
        validate_run_artifact_path(
            unresolved_run / "link_sub" / "nested.json", unresolved_run, label="m"
        )


def test_verify_apply_and_audit_refuse_symlinked_or_escaping_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    repo = _init_repo(tmp_path / "repo")

    recipe, rpath = load_recipe("coder")
    state = create_run(recipe, rpath, repo, agpkg_home=agpkg_home)
    run_dir = run_dir_for(state.run_id, agpkg_home)

    outside_manifest = tmp_path / "outside_manifest.json"
    outside_manifest.write_text(
        json.dumps({"globs": [], "protected_dirs": [], "files": {}, "symlinks": {}}),
        encoding="utf-8",
    )

    # 1. Symlinked & outside freeze_manifest.json refused by verify_run
    symlink_manifest = run_dir / "symlink_manifest.json"
    symlink_manifest.symlink_to(outside_manifest)
    state.frozen_manifest_path = str(symlink_manifest)
    save_run_state(state, agpkg_home=agpkg_home)
    v1 = verify_run(state.run_id, agpkg_home=agpkg_home)
    assert not v1.ok and v1.status == "FAIL_ERROR"
    assert "symlinked freeze manifest" in str(v1.details.get("error", "")).lower()

    state.frozen_manifest_path = str(outside_manifest)
    save_run_state(state, agpkg_home=agpkg_home)
    v2 = verify_run(state.run_id, agpkg_home=agpkg_home)
    assert not v2.ok and v2.status == "FAIL_ERROR"
    assert "outside run directory" in str(v2.details.get("error", "")).lower()

    # 2. append_audit_log refuses symlinked audit.jsonl without modifying outside file
    outside_log = tmp_path / "outside.jsonl"
    outside_log.write_text("original\n", encoding="utf-8")
    audit_path = Path(state.audit_log_path)
    audit_path.unlink()
    audit_path.symlink_to(outside_log)
    with pytest.raises(RunStateError, match="Refusing symlinked audit log"):
        append_audit_log(state, {"event": "probe"})
    assert outside_log.read_text(encoding="utf-8") == "original\n"

    # 3. RBA judge manifest outside run_dir refused
    rba_recipe, rba_rpath = load_recipe("researchboost")
    rba_st = create_run(
        rba_recipe, rba_rpath, repo, agpkg_home=agpkg_home, skip_initial_freeze=True
    )
    rba_st.metadata["rba_judge_manifest_path"] = str(outside_manifest)
    save_run_state(rba_st, agpkg_home=agpkg_home)
    rba_v = verify_rba_accept_gate(rba_st.run_id, agpkg_home=agpkg_home)
    assert rba_v["ok"] is False and any(
        "outside run directory" in p.lower() for p in rba_v["problems"]
    )

    # 4. apply_run_patch refuses symlinked flow_report.json, state.json, diff.patch, outside report,
    #    and replayed run_id mismatch
    sym_run = run_dir_for("symlink-apply-test", agpkg_home)
    sym_run.mkdir(parents=True, exist_ok=True)
    outside_json = tmp_path / "outside.json"
    outside_json.write_text(json.dumps({"ok": True}), encoding="utf-8")
    (sym_run / "flow_report.json").symlink_to(outside_json)
    with pytest.raises(RunStateError, match="Refusing symlinked flow report"):
        apply_run_patch("symlink-apply-test", agpkg_home=agpkg_home)
    (sym_run / "flow_report.json").unlink()
    (sym_run / "state.json").symlink_to(outside_json)
    with pytest.raises(RunStateError, match="Refusing symlinked run state"):
        apply_run_patch("symlink-apply-test", agpkg_home=agpkg_home)

    outside_patch = tmp_path / "outside.patch"
    outside_patch.write_text(_sample_patch(), encoding="utf-8")
    rdir_sym = _write_verified_regular_run(agpkg_home, "run-sym-diff", repo)
    (rdir_sym / "diff.patch").unlink()
    (rdir_sym / "diff.patch").symlink_to(outside_patch)
    with pytest.raises(RunStateError, match="symlinked diff.patch"):
        apply_run_patch("run-sym-diff", agpkg_home=agpkg_home)

    rdir_evil = _write_verified_regular_run(agpkg_home, "run-evil-rep", repo)
    st_data = json.loads((rdir_evil / "state.json").read_text(encoding="utf-8"))
    st_data["report_path"] = str(outside_json)
    (rdir_evil / "state.json").write_text(json.dumps(st_data), encoding="utf-8")
    with pytest.raises(RunStateError, match="outside run directory"):
        apply_run_patch("run-evil-rep", agpkg_home=agpkg_home)

    rdir_mis = _write_verified_regular_run(agpkg_home, "run-id-mismatch", repo)
    rep_data = json.loads((rdir_mis / "report.json").read_text(encoding="utf-8"))
    rep_data["run_id"] = "other-run-id"
    (rdir_mis / "report.json").write_text(json.dumps(rep_data), encoding="utf-8")
    with pytest.raises(RunStateError, match="run_id mismatch"):
        apply_run_patch("run-id-mismatch", agpkg_home=agpkg_home)


def test_store_env_manager_and_authoring_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "upstream")

    # 1. Store flag injection, git timeout, ro-snapshot inside repo, _rmtree_force 0500 dirs
    bad_recipe = Recipe(
        agent=AgentMeta(
            name="flag-inject",
            description="desc",
            upstream_repo=str(repo),
            upstream_ref="--upload-pack=touch /tmp/pwn",
        )
    )
    with pytest.raises(RecipeValidationError, match="Invalid upstream_ref"):
        fetch_upstream(bad_recipe, agpkg_home=tmp_path / "home")
    with pytest.raises(AgpkgError, match="inside target_repo"):
        prepare_workspace(repo, repo / ".agpkg" / "runs" / "r1", "ro-snapshot", "r1")

    ro_parent = tmp_path / "ro-tree"
    ro_sub = ro_parent / "locked_dir"
    ro_sub.mkdir(parents=True)
    (ro_sub / "file.txt").write_text("locked\n", encoding="utf-8")
    os.chmod(ro_sub / "file.txt", stat.S_IRUSR)
    os.chmod(ro_sub, stat.S_IRUSR | stat.S_IXUSR)
    _rmtree_force(ro_parent)
    assert not ro_parent.exists()

    # 2. env_manager quoting, force rollback, shim no-recursion, symlinked/dangling env handling
    rendered = _render_install_step(
        "echo {store_dir}/sub",
        agpkg_home=tmp_path,
        env_dir=tmp_path,
        venv_dir=tmp_path / ".venv",
        shims_dir=tmp_path / "shims",
        cache_dir=tmp_path / "cache",
        store_dir=Path("/tmp/dir with space;touch /tmp/pwned"),
    )
    assert rendered == "echo '/tmp/dir with space;touch /tmp/pwned'/sub"

    agpkg_home = tmp_path / "agpkg-home"
    rpath = tmp_path / "r" / "agpkg.toml"
    rpath.parent.mkdir(parents=True)
    rpath.write_text(
        'schema_version = "1.0"\n[agent]\nname = "keep-me"\nversion = "1.0.0"\n'
        'description = "good"\n[runtime]\nsystem_bins = ["git"]\n'
        'install_steps = ["echo ok > marker.txt"]\nshims = ["echo"]\n',
        encoding="utf-8",
    )
    meta = create_env(rpath, agpkg_home=agpkg_home)
    assert (Path(meta.env_dir) / "marker.txt").read_text(encoding="utf-8").strip() == "ok"

    rpath.write_text(
        'schema_version = "1.0"\n[agent]\nname = "keep-me"\nversion = "2.0.0"\n'
        'description = "bad"\n[runtime]\nsystem_bins = ["git"]\n'
        'install_steps = ["exit 1"]\nshims = ["echo"]\n',
        encoding="utf-8",
    )
    with pytest.raises(AgpkgError, match="Install step 1 failed"):
        create_env(rpath, agpkg_home=agpkg_home, force=True)
    assert (Path(meta.env_dir) / "marker.txt").read_text(encoding="utf-8").strip() == "ok"

    shims_dir = get_envs_dir(agpkg_home) / "keep-me" / "shims"
    shims_link = tmp_path / "shims-symlink"
    shims_link.symlink_to(shims_dir)
    shim_env = {**os.environ, "PATH": f"{shims_dir}/:{shims_link}:{os.environ.get('PATH', '')}"}
    proc = subprocess.run(
        [str(shims_dir / "echo"), "SHIM_NO_LOOP"],
        env=shim_env,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=True,
    )
    assert proc.stdout.strip() == "SHIM_NO_LOOP"

    # Symlinked envs skipped; dangling symlink refused without force and replaced with force=True
    envs_dir = agpkg_home / "envs"
    outside_env = tmp_path / "outside-env"
    outside_env.mkdir()
    (outside_env / "env.json").write_text(
        json.dumps(
            {
                "name": "evil",
                "version": "1.0.0",
                "recipe_path": "/tmp/fake",
                "env_dir": str(outside_env),
                "shims_dir": str(outside_env / "shims"),
            }
        ),
        encoding="utf-8",
    )
    (envs_dir / "evil").symlink_to(outside_env)
    assert all(e.name != "evil" for e in list_envs(agpkg_home))
    dangling = envs_dir / "coder"
    dangling.symlink_to(tmp_path / "nonexistent")
    with pytest.raises(AgpkgError, match="already exists"):
        create_env("coder", agpkg_home=agpkg_home, force=False)
    assert create_env("coder", agpkg_home=agpkg_home, force=True).name == "coder"
    assert not dangling.is_symlink() and dangling.is_dir()

    # 3. Derivative env names don't collide; scaffold rejects credentialed URLs & canonical rm
    parent_r, _ = load_recipe("optimize::dagroup-pku::researchboost::main")
    deriv_r, _ = load_recipe("optimize::local::researchboost::asm-opt")
    assert env_name_for_recipe(parent_r) == "researchboost"
    assert env_name_for_recipe(deriv_r) == "researchboost--asm-opt"

    with pytest.raises(RecipeValidationError, match="embedded credentials"):
        scaffold_recipe(
            "bad-cred",
            kind="verify",
            from_repo="https://user:supersecret@github.com/org/repo.git",
            out_dir=tmp_path / "bad-cred",
            agpkg_home=agpkg_home,
        )
    sc = scaffold_recipe(
        "ro-audit",
        kind="verify",
        readonly=True,
        out_dir=tmp_path / "ro-audit",
        install=True,
        agpkg_home=agpkg_home,
    )
    sc_recipe, _ = load_recipe(Path(sc["recipe_path"]))
    assert sc_recipe.fidelity.verify_command == ""
    assert remove_installed_recipe(sc["coord"], agpkg_home=agpkg_home)["ok"] is True

    # 4. run_git timeout raises AgpkgError
    def _timeout(*_a: object, **_kw: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=["git", "status"], timeout=1.0)

    monkeypatch.setattr("agpkg.store.subprocess.run", _timeout)
    with pytest.raises(AgpkgError, match="git status timed out"):
        run_git(["status"], env=isolated_git_env(tmp_path), timeout=1.0)


# ===========================================================================
# 3. Workspace Isolation, `hidden_paths` Strip & Git-History Sealing
# ===========================================================================


def test_workspace_modes_strip_hidden_paths_and_worktree_of_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "sample-repo", with_secrets=True)

    # 1. git-worktree prepare, hidden-path strip, diff exclusions + secret redaction, clean cleanup
    run_dir = tmp_path / "run-1"
    ws, branch = prepare_workspace(repo, run_dir, "git-worktree", "wt-001")
    assert branch == "agpkg-run/wt-001"

    outside = tmp_path / "outside-secret"
    outside.mkdir()
    (outside / "keep.txt").write_text("DO_NOT_DELETE\n", encoding="utf-8")
    (ws / "escape_link").symlink_to(outside)

    stripped = strip_hidden_paths(ws, ["secret_notes", "secret_file.txt", "escape_link"])
    assert stripped == ["secret_notes", "secret_file.txt", "escape_link"]
    assert not (ws / "secret_notes").exists() and not (ws / "escape_link").exists()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "DO_NOT_DELETE\n"

    # Reject absolute path, traversal, and symlink ancestor in strip_hidden_paths
    with pytest.raises(AgpkgError, match="relative"):
        strip_hidden_paths(ws, [str(outside)])
    with pytest.raises(AgpkgError, match="parent traversal"):
        strip_hidden_paths(ws, ["../outside-secret"])
    (ws / "link_dir").symlink_to(outside)
    with pytest.raises(AgpkgError, match="symlink ancestor"):
        strip_hidden_paths(ws, ["link_dir/keep.txt"])
    (ws / "link_dir").unlink()

    (ws / "src" / "app.py").write_text("def value() -> int:\n    return 2\n", encoding="utf-8")
    (ws / "new_helper.py").write_text("TOKEN = 'sk-secret1234567890abcd'\n", encoding="utf-8")
    diff_file = capture_git_diff(
        ws, run_dir / "diff.patch", exclude_paths=["secret_notes", "secret_file.txt"]
    )
    assert diff_file is not None
    diff_text = diff_file.read_text(encoding="utf-8")
    assert "return 2" in diff_text
    assert "secret_notes" not in diff_text and "sk-secret1234567890abcd" not in diff_text
    assert (repo / "secret_notes" / "formulator.md").is_file()

    cleanup_workspace(repo, ws, "git-worktree", branch)
    assert not ws.exists() and _git(repo, "branch", "--list", branch).stdout.strip() == ""

    # 2. ro-snapshot and dedicated-dir modes
    for mode, rid in (("ro-snapshot", "ro-001"), ("dedicated-dir", "ded-001")):
        w, b = prepare_workspace(repo, tmp_path / f"run-{rid}", mode, rid)
        assert b is None and w.is_dir()
        cleanup_workspace(repo, w, mode, None)
        assert not w.exists()

    # 3. Worktree-of-worktree resolves common .git root and runs git inside child worktree
    wt_target = tmp_path / "wt-target"
    _git(repo, "worktree", "add", "-b", "feature-wt", str(wt_target), "HEAD")
    assert resolve_allowed_git_root(wt_target) == (repo / ".git").resolve()
    agpkg_home = tmp_path / "agpkg-home"
    recipe, rpath = _write_recipe(tmp_path / "wtwt-recipe", name="wtwt-agent")
    create_run(recipe, rpath, wt_target, agpkg_home=agpkg_home, run_id="run-wtwt")
    try:
        assert exec_in_run("run-wtwt", ["git", "status"], agpkg_home=agpkg_home)["returncode"] == 0
    finally:
        finish_run("run-wtwt", agpkg_home=agpkg_home, cleanup=True)
        _git(repo, "worktree", "remove", "--force", str(wt_target))


def test_hidden_paths_git_history_seal_symlink_git_and_incremental_purge(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_repo(tmp_path / "target-repo", with_secrets=True)

    # 1. freeze_run with extra_hide seals `.git` into a standalone repo; git show/log cannot recover
    recipe, rpath = load_recipe("coder")
    state = create_run(recipe, rpath, repo, agpkg_home=agpkg_home, run_id="seal-hidden-test")
    ws = Path(state.workspace_dir)
    freeze_run(
        "seal-hidden-test",
        agpkg_home=agpkg_home,
        extra_protect=["tests"],
        extra_hide=["secret_notes"],
    )
    assert not (ws / "secret_notes").exists()
    assert (ws / ".git").is_dir() and not (ws / ".git").is_symlink()

    show_proc = subprocess.run(
        ["git", "show", "HEAD:secret_notes/formulator.md"], cwd=ws, capture_output=True, text=True
    )
    assert show_proc.returncode != 0 and "CANARY_SECRET_DIR_CONTENT" not in show_proc.stdout
    log_proc = subprocess.run(
        ["git", "log", "--all", "-p"], cwd=ws, capture_output=True, text=True, check=True
    )
    assert "CANARY_SECRET_DIR_CONTENT" not in log_proc.stdout

    # Normal edits verify & apply cleanly while preserving target_repo/secret_notes/
    (ws / "src" / "app.py").write_text("def value() -> int:\n    return 2\n", encoding="utf-8")
    assert verify_run("seal-hidden-test", agpkg_home=agpkg_home).ok is True
    assert apply_run_patch("seal-hidden-test", agpkg_home=agpkg_home)["applied"] is True
    assert "return 2" in (repo / "src" / "app.py").read_text(encoding="utf-8")
    assert "CANARY_SECRET_DIR_CONTENT" in (repo / "secret_notes" / "formulator.md").read_text(
        encoding="utf-8"
    )
    finish_run("seal-hidden-test", agpkg_home=agpkg_home, cleanup=True)

    # 2. Symlinked .git unlinked safely without mutating external repo
    ext_head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    sym_ws = tmp_path / "sym-ws"
    sym_ws.mkdir()
    (sym_ws / "a.py").write_text("ok = True\n", encoding="utf-8")
    (sym_ws / ".git").symlink_to(repo / ".git")
    _, sealed_sym = seal_workspace_for_hidden_paths(sym_ws, ["secret_dir"])
    assert sealed_sym is True and not (sym_ws / ".git").is_symlink() and (sym_ws / ".git").is_dir()
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == ext_head_before

    # 3. Incremental second seal purges hidden path already deleted from WT (still in HEAD)
    inc = _init_repo(tmp_path / "inc-seal", with_secrets=True)
    stripped1, sealed1 = seal_workspace_for_hidden_paths(inc, ["secret_notes"])
    assert sealed1 is True and stripped1 == ["secret_notes"]
    (inc / "secret_file.txt").unlink()
    stripped2, sealed2 = seal_workspace_for_hidden_paths(inc, ["secret_notes", "secret_file.txt"])
    assert stripped2 == [] and sealed2 is True
    assert (
        subprocess.run(
            ["git", "-C", str(inc), "show", "HEAD:secret_file.txt"], capture_output=True
        ).returncode
        != 0
    )
    # Third seal is a no-op
    _, sealed3 = seal_workspace_for_hidden_paths(inc, ["secret_notes", "secret_file.txt"])
    assert sealed3 is False


def test_mid_run_seal_preserves_unstaged_staged_and_untracked_phase1_edits(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo", with_secrets=True)

    # Stage one edit + one new file, leave another tracked edit unstaged, and add an untracked file
    (repo / "bench" / "judge.py").write_text("EXPECTED = 99\n", encoding="utf-8")
    (repo / "staged_new.py").write_text("STAGED = 1\n", encoding="utf-8")
    _git(repo, "add", "bench/judge.py", "staged_new.py")
    (repo / "src" / "app.py").write_text("def value() -> int:\n    return 2\n", encoding="utf-8")
    (repo / "untracked_new.py").write_text("UNTRACKED = 1\n", encoding="utf-8")

    stripped, sealed = seal_workspace_for_hidden_paths(repo, ["secret_notes"])
    assert sealed is True and "secret_notes" in stripped

    diff_file = tmp_path / "out.patch"
    capture_git_diff(repo, diff_file)
    patch = diff_file.read_text(encoding="utf-8")
    for expected in ("+EXPECTED = 99", "staged_new.py", "+    return 2", "untracked_new.py"):
        assert expected in patch
    assert "CANARY_SECRET_DIR_CONTENT" not in patch


def test_capture_and_apply_preserve_untracked_text_binary_and_utf8_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    repo = _init_repo(tmp_path / "repo")

    recipe, rpath = load_recipe("coder")
    state = create_run(recipe, rpath, repo, agpkg_home=agpkg_home)
    ws = Path(state.workspace_dir)

    raw_bin = bytes([0x89, 0x50, 0x4E, 0x47, 0x00, 0x01, 0x02, 0xFF, 0xFE, 0x10])
    (ws / "demo_helper.py").write_text("ANSWER = 2\n", encoding="utf-8")
    (ws / "blob.bin").write_bytes(raw_bin)
    (ws / "说明.txt").write_text("中文文件 ok\n", encoding="utf-8")
    (ws / "src" / "app.py").write_text(
        "from demo_helper import ANSWER\ndef value() -> int:\n    return ANSWER\n",
        encoding="utf-8",
    )

    v = verify_run(state.run_id, agpkg_home=agpkg_home)
    assert v.status == "PASS" and v.diff_path is not None
    assert "# Untracked files:" not in Path(v.diff_path).read_text(encoding="utf-8")

    applied = apply_run_patch(state.run_id, agpkg_home=agpkg_home)
    assert applied["ok"] is True
    assert (repo / "demo_helper.py").is_file()
    assert (repo / "blob.bin").read_bytes() == raw_bin
    assert (repo / "说明.txt").read_text(encoding="utf-8") == "中文文件 ok\n"


# ===========================================================================
# 4. Sandbox Policy, `exec_in_run`, `finish_run` & Rollback
# ===========================================================================


def test_sandbox_policy_probe_env_passthrough_shims_and_inspect_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Sandbox schema + resolver + probe
    assert IsolationSpec().sandbox == "native"
    for valid in ("native", "none"):
        assert resolve_effective_sandbox(valid) == (valid, None)
    for legacy in ("bwrap", "seatbelt", "docker", "auto"):
        with pytest.raises(ValidationError):
            IsolationSpec(sandbox=legacy)
        with pytest.raises(AgpkgError, match="Unsupported sandbox"):
            resolve_effective_sandbox(legacy)

    runtime = probe_isolation_runtime()
    assert runtime["mode"] == "native" and runtime["sha256_verify"] is True
    assert runtime["hidden_path_stripping"] is True and runtime["git_worktree"]["available"] is True
    assert run_isolated_command(["echo", "ok"], workspace_dir=tmp_path).stdout.strip() == "ok"

    # 2. exec_in_run enforces env_passthrough (drops ambient secrets), shims PATH, sandbox overrides
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ambient-secret-should-not-leak-1234")
    monkeypatch.setenv("UNLISTED_TOKEN", "unlisted-secret")
    monkeypatch.setenv("ALLOWED_CUSTOM_FLAG", "allowed-42")

    roles_toml = (
        '[[roles]]\nid = "optimizer"\nprompt_source = "inline://opt"\nreadonly = false\n\n'
        '[[roles]]\nid = "auditor"\nprompt_source = "inline://aud"\nreadonly = true\n'
    )
    recipe, rpath = _write_recipe(
        tmp_path / "recipe",
        name="shimmed-agent",
        env_passthrough=["ALLOWED_CUSTOM_FLAG"],
        readonly_paths=["bench"],
        hash_protected_globs=["tests/test_contract.py"],
        roles_toml=roles_toml,
    )
    shims_dir = get_envs_dir(agpkg_home) / "shimmed-agent" / "shims"
    shims_dir.mkdir(parents=True)
    shim = shims_dir / "demo-shim"
    shim.write_text("#!/bin/sh\necho SHIM_OK:$1\n", encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)

    state = create_run(recipe, rpath, repo, agpkg_home=agpkg_home, run_id="run-exec")
    res_shim = exec_in_run(
        "run-exec", ["demo-shim", "hi"], agpkg_home=agpkg_home, role_id="optimizer"
    )
    assert res_shim["returncode"] == 0 and res_shim["stdout"].strip() == "SHIM_OK:hi"

    res_env = exec_in_run(
        "run-exec",
        [
            "python3",
            "-c",
            "import json, os; print(json.dumps({'ds': os.environ.get('DEEPSEEK_API_KEY'), "
            "'u': os.environ.get('UNLISTED_TOKEN'), 'a': os.environ.get('ALLOWED_CUSTOM_FLAG')}))",
        ],
        agpkg_home=agpkg_home,
        role_id="optimizer",
        sandbox_override="none",
    )
    observed = json.loads(res_env["stdout"])
    assert observed == {"ds": None, "u": None, "a": "allowed-42"}
    assert res_env["sandbox"] == "none"

    monkeypatch.setenv("AGPKG_SANDBOX", "invalid-fallback")
    res_fail = exec_in_run(
        "run-exec", ["sh", "-c", "exit 7"], agpkg_home=agpkg_home, role_id="auditor"
    )
    assert res_fail["returncode"] == 7 and res_fail["sandbox"] == "native"
    monkeypatch.delenv("AGPKG_SANDBOX", raising=False)

    with pytest.raises(RunStateError, match="not found"):
        exec_in_run("run-exec", ["true"], agpkg_home=agpkg_home, role_id="nonexistent")

    # 3. inspect_run aggregates exec summary + verification transitions
    pre = inspect_run("run-exec", agpkg_home=agpkg_home)
    assert pre["exec_summary"]["total_calls"] == 3 and pre["exec_summary"]["failed"] == 1
    assert pre["protected_files_count"] == 2
    assert verify_run("run-exec", agpkg_home=agpkg_home).ok is True
    assert inspect_run("run-exec", agpkg_home=agpkg_home)["verification"]["status"] == "PASS"

    (Path(state.workspace_dir) / "bench" / "judge.py").write_text(
        "TAMPERED = 1\n", encoding="utf-8"
    )
    assert verify_run("run-exec", agpkg_home=agpkg_home).status == "FAIL_TAMPERED"
    assert (
        inspect_run("run-exec", agpkg_home=agpkg_home)["verification"]["tampered_files_count"] == 1
    )
    finish_run("run-exec", agpkg_home=agpkg_home, cleanup=True)


def test_finish_run_no_cleanup_pid_reaping_and_idempotent_mcp_restore(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_repo(tmp_path / "repo")
    env_dump = tmp_path / "cleanup_env.json"

    recipe, rpath = _write_recipe(
        tmp_path / "recipe",
        name="cleanup-agent",
        cleanup_command=(
            f'python3 -c \'import json, os; open({json.dumps(str(env_dump))}, "w").write('
            'json.dumps({"xdg": os.environ.get("XDG_CACHE_HOME"), '
            '"codex": os.environ.get("CODEX_HOME")}))\''
        ),
    )
    state = create_run(recipe, rpath, repo, agpkg_home=agpkg_home, run_id="run-clean")
    run_dir = get_runs_dir(agpkg_home) / "run-clean"
    assert verify_run("run-clean", agpkg_home=agpkg_home).ok is True

    # 1. finish(cleanup=False) preserves COMPLETED status and isolates cleanup_command caches
    res_no = finish_run("run-clean", agpkg_home=agpkg_home, cleanup=False)
    assert res_no["status"] == RunStatus.COMPLETED.value and res_no["workspace_cleaned"] is False
    captured = json.loads(env_dump.read_text(encoding="utf-8"))
    assert captured["xdg"] == str((agpkg_home / "cache").resolve())
    assert captured["codex"] == str((run_dir / "codex-home").resolve())

    # 2. Wire generated files, MCP manifests (existing + new), and a session-leader bg process group
    claude_agent = repo / ".claude" / "agents" / "agpkg-cleanup-worker.md"
    claude_agent.parent.mkdir(parents=True, exist_ok=True)
    claude_agent.write_text("# temp\n", encoding="utf-8")

    existing_mcp = repo / ".mcp.json"
    existing_mcp.write_text(
        json.dumps({"mcpServers": {"user_srv": {"command": "echo", "args": ["keep"]}}}),
        encoding="utf-8",
    )
    _, m_exist, _ = merge_mcp_json_config(
        existing_mcp, run_dir / "claude_restore.json", {"agpkg_srv": {"command": "demo"}}
    )
    new_agy_mcp = repo / ".agents" / "mcp_config.json"
    _, m_new, _ = merge_mcp_json_config(
        new_agy_mcp, run_dir / "agy_restore.json", {"agpkg_srv": {"command": "demo"}}
    )

    bg_proc = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!; wait"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert bg_proc.stdout is not None
        child_pid = int(bg_proc.stdout.readline().strip())
        state = load_run_state("run-clean", agpkg_home=agpkg_home)
        state.background_pids = [bg_proc.pid]
        state.generated_files = [str(claude_agent)]
        state.metadata["mcp_restore_manifests"] = [m_exist, m_new]
        save_run_state(state, agpkg_home=agpkg_home)

        summary = finish_run("run-clean", agpkg_home=agpkg_home, cleanup=True)
        assert summary["status"] == "CLEANED" and bg_proc.pid in summary["killed_pids"]
        assert summary["workspace_cleaned"] is True
        assert not claude_agent.exists() and not (repo / ".claude").exists()
        assert not new_agy_mcp.exists() and not (repo / ".agents").exists()
        assert json.loads(existing_mcp.read_text(encoding="utf-8")) == {
            "mcpServers": {"user_srv": {"command": "echo", "args": ["keep"]}}
        }

        # Verify entire process group (including child sleep) was reaped
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                break
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)

        # Idempotent re-clean & post-clean guardrails
        assert finish_run("run-clean", agpkg_home=agpkg_home, cleanup=True)["status"] == "CLEANED"
        with pytest.raises(RunStateError, match="cleaned"):
            exec_in_run("run-clean", ["true"], agpkg_home=agpkg_home)
        with pytest.raises(RunStateError, match="cleaned"):
            verify_run("run-clean", agpkg_home=agpkg_home)
    finally:
        if bg_proc.poll() is None:
            _terminate_pid(bg_proc.pid)
            bg_proc.wait(timeout=5)


def test_create_and_prepare_freeze_rollback_and_phase_reattach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    repo = _init_repo(tmp_path / "repo", with_secrets=True)

    # 1. Partial create_run failure rolls back worktree & branch
    bad_recipe, bad_rpath = _write_recipe(
        tmp_path / "bad-r", name="rb-fail", hash_protected_globs=["/etc/passwd"]
    )
    with pytest.raises(RecipeValidationError):
        create_run(bad_recipe, bad_rpath, repo, agpkg_home=agpkg_home, run_id="rb-fail-1")
    assert not (agpkg_home / "runs" / "rb-fail-1").exists()
    assert _git(repo, "branch", "--list", "agpkg-run/rb-fail-1").stdout.strip() == ""

    # 2. Failed one-shot `prepare --freeze --hide ../escape` leaves zero runs on disk
    res_bad = CLI_RUNNER.invoke(
        app,
        [
            "prepare",
            "build::local::debugger::main",
            "--target",
            str(repo),
            "--freeze",
            "--hide",
            "../escape",
            "--json",
        ],
    )
    assert res_bad.exit_code != 0
    runs_dir = agpkg_home / "runs"
    assert (list(runs_dir.iterdir()) if runs_dir.exists() else []) == []

    # 3. `prepare --run-id --freeze` re-attaches to phase 2, strips role hidden_paths, hashes once
    two_phase = tmp_path / "two-phase" / "agpkg.toml"
    two_phase.parent.mkdir()
    two_phase.write_text(
        'schema_version = "1.1"\n[agent]\nname = "two-phase-hide"\ndescription = "2p"\n'
        '[isolation]\nworkspace_mode = "git-worktree"\nsandbox = "native"\n'
        '[[roles]]\nid = "plan"\nphase = 1\nprompt_source = "inline://Plan."\n'
        'allowed_tools = ["file_read"]\n'
        '[[roles]]\nid = "impl"\nphase = 2\nprompt_source = "inline://Impl."\n'
        'readonly_paths = ["tests"]\nhidden_paths = ["secret_notes"]\n'
        'allowed_tools = ["file_read", "file_write"]\n',
        encoding="utf-8",
    )
    p1 = CLI_RUNNER.invoke(app, ["prepare", f"{two_phase}::plan", "--target", str(repo), "--json"])
    assert p1.exit_code == 0, p1.output
    d1 = json.loads(p1.output)
    assert d1["active_phase"] == 1 and (Path(d1["workspace_dir"]) / "secret_notes").is_dir()

    p2 = CLI_RUNNER.invoke(
        app,
        [
            "prepare",
            f"{two_phase}::impl",
            "--target",
            str(repo),
            "--run-id",
            d1["run_id"],
            "--freeze",
            "--json",
        ],
    )
    assert p2.exit_code == 0, p2.output
    d2 = json.loads(p2.output)
    assert d2["active_phase"] == 2
    assert not (Path(d2["workspace_dir"]) / "secret_notes").exists()
    assert d2["protected_file_count"] >= 1

    # 4. dispatch_freeze_run rejects parent traversal cleanly
    with pytest.raises(AgpkgError, match="escapes workspace"):
        dispatch_freeze_run(
            d1["run_id"], protect=["../outside"], existing_only_protect=True, agpkg_home=agpkg_home
        )
    finish_run(d1["run_id"], agpkg_home=agpkg_home, cleanup=True)


# ===========================================================================
# 5. SHA-256 Anti-Tamper, Symlink Defense & Forged `.pyc` Defense
# ===========================================================================


def test_freeze_and_verify_pass_tamper_missing_unexpected_and_cmd_fail(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_repo(tmp_path / "repo", with_secrets=True)
    recipe, rpath = _write_recipe(
        tmp_path / "recipe",
        readonly_paths=["bench"],
        hidden_paths=["secret_notes"],
        hash_protected_globs=["tests/test_contract.py"],
        verify_command="pytest -q tests/test_contract.py",
    )

    # Case 1: PASS + pre_verify_hook + diff excludes stripped hidden paths
    st = create_run(recipe, rpath, repo, agpkg_home=agpkg_home, run_id="run-pass")
    assert not (Path(st.workspace_dir) / "secret_notes").exists()
    manifest = freeze_run("run-pass", agpkg_home=agpkg_home, extra_hide=["secret_file.txt"])
    assert manifest.files["bench/judge.py"] == compute_sha256(
        Path(st.workspace_dir) / "bench" / "judge.py"
    )
    (Path(st.workspace_dir) / "src" / "app.py").write_text(
        "def value() -> int:\n    return 2\n", encoding="utf-8"
    )
    hook_hits: list[str] = []
    res_pass = verify_run(
        "run-pass", agpkg_home=agpkg_home, pre_verify_hook=lambda s, w: hook_hits.append(s.run_id)
    )
    assert res_pass.ok is True and res_pass.status == "PASS" and hook_hits == ["run-pass"]
    diff_raw = Path(res_pass.diff_path or "").read_text(encoding="utf-8")
    assert "secret_notes" not in diff_raw and "secret_file.txt" not in diff_raw

    # Case 2: FAIL_VERIFY_CMD (protected files intact, verify command fails)
    create_run(recipe, rpath, repo, agpkg_home=agpkg_home, run_id="run-fail-cmd")
    freeze_run("run-fail-cmd", agpkg_home=agpkg_home)
    res_cmd = verify_run("run-fail-cmd", agpkg_home=agpkg_home)
    assert res_cmd.ok is False and res_cmd.status == "FAIL_VERIFY_CMD"

    # Case 3/4/5: FAIL_TAMPERED on 1-byte edit, unexpected file, and deleted file
    ws_t = Path(
        create_run(recipe, rpath, repo, agpkg_home=agpkg_home, run_id="run-tamper").workspace_dir
    )
    freeze_run("run-tamper", agpkg_home=agpkg_home)
    orig_judge = (ws_t / "bench" / "judge.py").read_text(encoding="utf-8")
    (ws_t / "bench" / "judge.py").write_text(orig_judge + " ", encoding="utf-8")
    v_mod = verify_run("run-tamper", agpkg_home=agpkg_home)
    assert v_mod.status == "FAIL_TAMPERED" and v_mod.tampered_files == ["bench/judge.py"]

    (ws_t / "bench" / "judge.py").write_text(orig_judge, encoding="utf-8")
    (ws_t / "bench" / "injected.py").write_text("X = 1\n", encoding="utf-8")
    v_add = verify_run("run-tamper", agpkg_home=agpkg_home)
    assert v_add.status == "FAIL_TAMPERED" and v_add.unexpected_files == ["bench/injected.py"]

    (ws_t / "bench" / "injected.py").unlink()
    (ws_t / "tests" / "test_contract.py").unlink()
    v_del = verify_run("run-tamper", agpkg_home=agpkg_home)
    assert v_del.status == "FAIL_TAMPERED" and v_del.missing_files == ["tests/test_contract.py"]

    # Case 6: protected_dirs=["."] excludes .git & literal file glob fast path detects tamper
    dot_manifest = build_freeze_manifest(repo, globs=[], protected_dirs=["."])
    assert "src/app.py" in dot_manifest.files
    assert not any(k == ".git" or k.startswith(".git/") for k in dot_manifest.files)
    lit_manifest = build_freeze_manifest(repo, globs=["tests/test_contract.py"])
    assert list(lit_manifest.files) == ["tests/test_contract.py"]


def test_fidelity_symlink_anti_tamper_and_relative_internal_symlinks(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "tests" / "certs" / "expired").mkdir(parents=True)
    (ws / "tests" / "certs" / "valid").mkdir(parents=True)
    contract = ws / "tests" / "test_contract.py"
    contract.write_text("assert 1 == 1\n", encoding="utf-8")
    (ws / "tests" / "certs" / "expired" / "ca.pem").write_text("CERT\n", encoding="utf-8")
    internal_link = ws / "tests" / "certs" / "valid" / "ca"
    internal_link.symlink_to("../expired")

    # 1. Relative internal symlinks freeze safely; retargeting triggers tamper
    manifest = build_freeze_manifest(ws, globs=["tests/**"], protected_dirs=["tests"])
    assert manifest.symlinks == {"tests/certs/valid/ca": "../expired"}
    assert verify_freeze_manifest(ws, manifest)[0] is True

    (ws / "tests" / "certs" / "other").mkdir(parents=True)
    internal_link.unlink()
    internal_link.symlink_to("../other")
    ok_rt, tampered_rt, _, _ = verify_freeze_manifest(ws, manifest)
    assert ok_rt is False and "tests/certs/valid/ca" in tampered_rt
    internal_link.unlink()
    internal_link.symlink_to("../expired")

    # 2. Injected external/dangling symlinks caught in unexpected; identical-byte symlink caught
    outside = tmp_path / "outside.py"
    outside.write_text("assert 1 == 1\n", encoding="utf-8")
    (ws / "tests" / "injected.py").symlink_to(outside)
    (ws / "tests" / "dangling.py").symlink_to(tmp_path / "missing.py")
    ok_inj, _, _, unexp = verify_freeze_manifest(ws, manifest)
    assert ok_inj is False and "tests/injected.py" in unexp and "tests/dangling.py" in unexp
    (ws / "tests" / "injected.py").unlink()
    (ws / "tests" / "dangling.py").unlink()

    contract.unlink()
    contract.symlink_to(outside)
    ok_rep, tamp_rep, _, _ = verify_freeze_manifest(ws, manifest)
    assert ok_rep is False and "tests/test_contract.py" in tamp_rep

    # 3. Escaping symlinks (file or dir) rejected at freeze time
    with pytest.raises(TamperDetectedError, match="symlinks"):
        build_freeze_manifest(ws, globs=[], protected_dirs=["tests"])


def test_verify_blocks_forged_pyc_poisoning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    repo = _init_repo(tmp_path / "repo")

    recipe, rpath = load_recipe("coder")
    state = create_run(recipe, rpath, repo, agpkg_home=agpkg_home)
    freeze_run(state.run_id, agpkg_home=agpkg_home, extra_protect=["tests"])
    ws = Path(state.workspace_dir)

    # Forge a passing .pyc with matching size/mtime in tests/__pycache__/
    real_test = ws / "tests" / "test_contract.py"
    real_stat = real_test.stat()
    fake_code = "def test_value():\n    assert True\n"
    fake_src = tmp_path / "fake_test.py"
    fake_src.write_text(
        fake_code + ("#" * max(0, real_stat.st_size - len(fake_code.encode("utf-8")))),
        encoding="utf-8",
    )
    os.utime(fake_src, (real_stat.st_atime, real_stat.st_mtime))
    pyc_dir = ws / "tests" / "__pycache__"
    pyc_dir.mkdir(exist_ok=True)
    py_compile.compile(
        str(fake_src),
        cfile=str(pyc_dir / f"test_contract.{sys.implementation.cache_tag}.pyc"),
        doraise=True,
    )

    v = verify_run(state.run_id, agpkg_home=agpkg_home)
    assert v.status == "FAIL_VERIFY_CMD"


# ===========================================================================
# 6. `agpkg apply`, Loopback Bridge Auth, MCP Wiring, RBA/Nanolize & Packages
# ===========================================================================


def test_apply_check_branch_flow_empty_fail_closed_and_agpkg_stubs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    repo = _init_repo(tmp_path / "repo")

    # 1. Fail-closed checks: unverified, FAIL_TAMPERED, failed flow, bad branch, non-git target
    _write_verified_regular_run(agpkg_home, "r-unver", repo, write_report=False)
    with pytest.raises(RunStateError, match="not been verified"):
        apply_run_patch("r-unver", force=True, agpkg_home=agpkg_home)

    _write_verified_regular_run(
        agpkg_home, "r-tamp", repo, verify_ok=False, verify_status="FAIL_TAMPERED"
    )
    with pytest.raises(RunStateError, match="FAIL_TAMPERED"):
        apply_run_patch("r-tamp", force=True, agpkg_home=agpkg_home)

    _write_flow_run(agpkg_home, "f-fail", repo, ok=False)
    with pytest.raises(RunStateError, match="failed flow run"):
        apply_run_patch("f-fail", force=True, agpkg_home=agpkg_home)

    _write_verified_regular_run(agpkg_home, "r-ok", repo)
    with pytest.raises(RunStateError, match="Invalid git branch name"):
        apply_run_patch("r-ok", branch="-bad-flag", agpkg_home=agpkg_home)
    non_git = tmp_path / "not-git"
    non_git.mkdir()
    with pytest.raises(AgpkgError, match="not a git working tree"):
        apply_run_patch("r-ok", target=non_git, agpkg_home=agpkg_home)

    # 2. Untracked agpkg stubs (.claude/, CLAUDE.md) are ignored, user untracked files block apply
    (repo / ".claude" / "agents").mkdir(parents=True)
    (repo / ".claude" / "agents" / "agpkg-runner.md").write_text("# stub\n", encoding="utf-8")
    (repo / "CLAUDE.md").write_text("# boot\n", encoding="utf-8")
    (repo / "user_dirty.txt").write_text("wip\n", encoding="utf-8")
    with pytest.raises(RunStateError, match="uncommitted changes"):
        apply_run_patch("r-ok", agpkg_home=agpkg_home)
    (repo / "user_dirty.txt").unlink()

    # 3. --check dry-run, --branch apply, and CLI flow apply + empty diff
    chk = apply_run_patch("r-ok", check=True, agpkg_home=agpkg_home)
    assert chk["ok"] is True and chk["check_only"] is True and chk["applied"] is False
    assert chk["files_changed"] == ["src/app.py"]

    applied = apply_run_patch("r-ok", branch="feat/verified-fix", agpkg_home=agpkg_home)
    assert applied["applied"] is True and applied["branch"] == "feat/verified-fix"
    assert _git(repo, "branch", "--show-current").stdout.strip() == "feat/verified-fix"
    assert "return 2" in (repo / "src" / "app.py").read_text(encoding="utf-8")

    repo2 = _init_repo(tmp_path / "repo2")
    _write_flow_run(agpkg_home, "f-empty", repo2, patch_text="")
    _write_flow_run(agpkg_home, "f-ok", repo2)
    r_empty = CLI_RUNNER.invoke(app, ["apply", "f-empty", "--json"])
    assert r_empty.exit_code == 0 and json.loads(r_empty.output)["empty_diff"] is True
    r_flow = CLI_RUNNER.invoke(app, ["apply", "f-ok", "--json"])
    assert r_flow.exit_code == 0 and json.loads(r_flow.output)["run_kind"] == "flow"


def test_loopback_bridges_url_ssl_and_auth_token_enforcement() -> None:
    assert (
        resolve_chat_completions_url("https://api.deepseek.com")
        == "https://api.deepseek.com/chat/completions"
    )
    for bad in ("file:///etc/passwd", "ftp://example.com/v1", "api.deepseek.com/v1", ""):
        with pytest.raises(ValueError, match="http://|https://|non-empty"):
            resolve_chat_completions_url(bad)

    assert _build_upstream_ssl_context("http://127.0.0.1:8000/v1") is None
    assert isinstance(_build_upstream_ssl_context("https://api.deepseek.com/v1"), ssl.SSLContext)

    with pytest.raises(ValueError, match="non-empty"):
        ResponsesToChatBridge("https://api.deepseek.com", api_key="k", expected_auth_token="   ")


def test_loopback_bridges_enforce_per_run_auth_tokens() -> None:
    upstream = HTTPServer(("127.0.0.1", 0), _MockChatUpstream)
    Thread(target=upstream.serve_forever, daemon=True).start()
    up_url = f"http://127.0.0.1:{upstream.server_port}/v1"
    try:
        token = "per-run-secret-token-xyz"
        with ResponsesToChatBridge(up_url, api_key="real", expected_auth_token=token) as rb:
            body = json.dumps({"model": "deepseek-flash", "input": "hi"}).encode("utf-8")
            with pytest.raises(urllib.error.HTTPError) as e1:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"{rb.base_url}/responses",
                        data=body,
                        headers={"Content-Type": "application/json", "Authorization": "Bearer bad"},
                    ),
                    timeout=5,
                )
            assert e1.value.code == 401
            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{rb.base_url}/responses",
                    data=body,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                ),
                timeout=5,
            ) as resp:
                assert resp.status == 200

        with GeminiToChatBridge(up_url, api_key="real", expected_auth_token=token) as gb:
            gbody = json.dumps({"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}).encode()
            url = f"{gb.base_url}/v1beta/models/gemini-2.5-flash:generateContent"
            with pytest.raises(urllib.error.HTTPError) as e2:
                urllib.request.urlopen(
                    urllib.request.Request(
                        url,
                        data=gbody,
                        headers={"Content-Type": "application/json", "x-goog-api-key": "bad"},
                    ),
                    timeout=5,
                )
            assert e2.value.code == 401
            with urllib.request.urlopen(
                urllib.request.Request(
                    url,
                    data=gbody,
                    headers={"Content-Type": "application/json", "x-goog-api-key": token},
                ),
                timeout=5,
            ) as gresp:
                assert gresp.status == 200
    finally:
        upstream.shutdown()
        upstream.server_close()


@pytest.mark.parametrize("harness_name", ["claude", "codex", "agy", "dsh"])
def test_orchestrator_wires_run_scoped_mcp_and_random_bridge_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness_name: str
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_repo(tmp_path / "repo")
    recipe_path = _create_mcp_recipe(tmp_path / "mcp-recipe")

    capture = tmp_path / f"capture-{harness_name}.json"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    script = fake_bin / harness_name
    script.write_text(
        "#!/usr/bin/env python3\nimport json, os, pathlib, sys\n"
        f"pathlib.Path({str(capture)!r}).write_text(json.dumps({{"
        "'argv': sys.argv[1:], 'AGPKG_BRIDGE_TOKEN': os.environ.get('AGPKG_BRIDGE_TOKEN', ''), "
        "'GEMINI_API_KEY': os.environ.get('GEMINI_API_KEY', '')}))\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-unit-test-fake-deepseek-key")

    res = execute_agent_run(
        str(recipe_path),
        target_root=repo,
        task="Inspect repo",
        harness=harness_name,
        model_profile="deepseek-test",
        sandbox="none",
        no_freeze=True,
        no_verify=True,
        keep_workspace=True,
        auto_bridge=True,
        agpkg_home=agpkg_home,
    )
    assert res["ok"] is True, res
    run_dir = run_dir_for(res["run_id"], agpkg_home)
    captured = json.loads(capture.read_text(encoding="utf-8"))

    mcp_json = run_dir / "mcp.json"
    assert mcp_json.is_file() and (mcp_json.stat().st_mode & 0o777) == 0o600
    assert "demo-lsp" in json.loads(mcp_json.read_text(encoding="utf-8"))["mcpServers"]

    if harness_name == "claude":
        idx = captured["argv"].index("--mcp-config")
        assert Path(captured["argv"][idx + 1]).resolve() == mcp_json.resolve()
    elif harness_name == "agy":
        agy_mcp = run_dir / "harness-home" / ".gemini" / "antigravity" / "mcp_config.json"
        assert "demo-lsp" in json.loads(agy_mcp.read_text(encoding="utf-8"))["mcpServers"]
        assert captured["GEMINI_API_KEY"] not in (
            "",
            "agpkg-loopback-gemini-dummy-key",
            "sk-unit-test-fake-deepseek-key",
        )
    elif harness_name == "codex":
        codex_cfg = (run_dir / "harness-home" / ".codex" / "config.toml").read_text(
            encoding="utf-8"
        )
        assert "[mcp_servers.demo-lsp]" in codex_cfg
        assert captured["AGPKG_BRIDGE_TOKEN"] not in (
            "",
            "agpkg-loopback-codex-dummy-key",
            "sk-unit-test-fake-deepseek-key",
        )
    elif harness_name == "dsh":
        dsh_overlay = (run_dir / "dsh-runner.yml").read_text(encoding="utf-8")
        assert "@deepseek-ai/dsh-mcp-client" in dsh_overlay and "demo-lsp" in dsh_overlay


def test_orchestrator_single_freeze_rollback_flow_judge_and_deferred_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    repo = _init_repo(tmp_path / "repo")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_claude = fake_bin / "claude"
    fake_claude.write_text('#!/bin/sh\necho \'{"result": "done"}\'\n', encoding="utf-8")
    fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    # 1. Stage-0 freeze hashes once; freeze error cleans workspace even when keep_workspace=True
    real_build = build_freeze_manifest
    calls = 0

    def _counting(*a: Any, **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        return real_build(*a, **kw)

    monkeypatch.setattr("agpkg.runner.build_freeze_manifest", _counting)
    res = execute_agent_run(
        "build::local::debugger::main",
        target_root=repo,
        task="no-op",
        harness="claude",
        model_profile="default",
        sandbox="none",
        no_verify=True,
        agpkg_home=agpkg_home,
    )
    assert res["ok"] is True and calls == 1

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("simulated freeze failure")

    monkeypatch.setattr("agpkg.runner.build_freeze_manifest", _boom)
    with pytest.raises(RuntimeError, match="simulated freeze failure"):
        execute_agent_run(
            "build::local::debugger::main",
            target_root=repo,
            task="no-op",
            harness="claude",
            model_profile="default",
            sandbox="none",
            no_verify=True,
            keep_workspace=True,
            run_id="run-freeze-fail-rb",
            agpkg_home=agpkg_home,
        )
    assert not (agpkg_home / "runs" / "run-freeze-fail-rb" / "workspace").exists()
    monkeypatch.setattr("agpkg.runner.build_freeze_manifest", real_build)

    # 2. Flow rollback truncates checkpoints & exploding judge fails closed with redacted secret
    doc = parse_flow_md(
        "---\nagpkg_flow: 1\nname: rb-check\nprovenance: flow::local::rb-check::main\n"
        "harnesses: [claude]\n---\n\n# rb-check\n\n## Flow\n"
        "1. `[tool] gate::checkpoint`\n"
        "2. `[agent] build::local::coder::main`\n"
        "3. `[tool] gate::rollback`\n"
        "4. `[tool] loop` (max=1, until: `main_agent: always raises`):\n"
        "   - `[agent] build::local::coder::main`\n",
        resolve_recipes=True,
        agpkg_home=agpkg_home,
    )
    step_n = 0

    def _fake_step(_ref: Any, ctx: dict[str, Any]) -> dict[str, Any]:
        nonlocal step_n
        step_n += 1
        (Path(ctx["workspace_dir"]) / "src" / "app.py").write_text(
            f"V = {step_n}\n", encoding="utf-8"
        )
        return {"ok": True, "returncode": 0}

    def _bad_judge(_clause: str, _ctx: dict[str, Any]) -> bool:
        raise RuntimeError("judge crashed with sk-secret1234567890abcdef")

    fres = execute_flow(
        doc,
        target_root=repo,
        task="rb",
        harness="claude",
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=_fake_step,
        judge_fn=_bad_judge,
    )
    assert fres["ok"] is True
    assert "step-2:coder" not in [c["label"] for c in fres["checkpoints"]]
    nl_rec = [s for s in fres["steps"] if s["kind"] == "loop"][0]["iterations"][0]["until_eval"][
        "nl"
    ][0]
    assert nl_rec["result"] is False and "sk-secret1234567890abcdef" not in nl_rec["reason"]

    # 3. _extract_final_assistant_text returns only final codex message
    codex_jsonl = "\n".join(
        [
            json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": "first"}}
            ),
            json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": "final"}}
            ),
        ]
    )
    assert _extract_final_assistant_text("codex", codex_jsonl) == "final"

    # 4. Deferred imports in lineage & orchestrator
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, sys; import agpkg.lineage; "
            "lin = {m: (m in sys.modules) for m in "
            "('agpkg.adapters.codex', 'agpkg.adapters.dsh')}; "
            "import agpkg.orchestrator; "
            "orc = {m: (m in sys.modules) for m in ("
            "'agpkg.bridges.responses_proxy', 'agpkg.integrations.openevolve')}; "
            "print(json.dumps({'lin': lin, 'orc': orc}))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    rep = json.loads(probe.stdout)
    assert all(v is False for v in rep["lin"].values())
    assert all(v is False for v in rep["orc"].values())


def test_rba_security_symlinks_nan_and_unified_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))
    repo = _init_repo(tmp_path / "rba-repo")
    for sub in ("bench", "numerics", "task", "candidate"):
        (repo / sub).mkdir(exist_ok=True)
    (repo / "bench" / "bench.py").write_text(
        "import pathlib, sys\n"
        "out = pathlib.Path(sys.argv[sys.argv.index('--out') + 1])\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'check.json').write_text("
        '\'{"status":"PASS","final":true,"performance":{"speedup":NaN},'
        '"correctness":{"passed":true}}\')\n',
        encoding="utf-8",
    )
    (repo / "numerics" / "n.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "task" / "spec.json").write_text("{}\n", encoding="utf-8")
    (repo / "FINAL.json").write_text('{"tree": "candidate"}\n', encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add rba layout")

    rba_recipe, rba_rpath = load_recipe("researchboost")
    st = create_run(rba_recipe, rba_rpath, repo, agpkg_home=agpkg_home, run_id="rba-sec")
    ws = Path(st.workspace_dir)
    freeze_rba_phase1("rba-sec", agpkg_home=agpkg_home)

    # 1. Symlinked task/final-evaluation, bench/ symlink, runs/clawo-final symlink
    host_victim = tmp_path / "host_victim.txt"
    host_victim.write_text("ORIGINAL\n", encoding="utf-8")
    (ws / RBA_FINAL_MARKER_REL).symlink_to(host_victim)
    v1 = verify_rba_accept_gate("rba-sec", agpkg_home=agpkg_home, python_bin=Path(sys.executable))
    assert not v1["ok"] and v1["status"] == "FAIL_TAMPERED"
    assert host_victim.read_text(encoding="utf-8") == "ORIGINAL\n"
    (ws / RBA_FINAL_MARKER_REL).unlink()

    (ws / "bench" / "evil.py").symlink_to(ws / "FINAL.json")
    manifest = json.loads(
        (agpkg_home / "runs" / "rba-sec" / "rba_judge_manifest.json").read_text(encoding="utf-8")
    )["files"]
    ok_m, _, _, unexp_m = verify_rba_judge_manifest(ws, manifest)
    assert ok_m is False and "bench/evil.py" in unexp_m
    (ws / "bench" / "evil.py").unlink()

    outside_dir = tmp_path / "outside-runs"
    outside_dir.mkdir()
    (ws / "runs").mkdir()
    (ws / "runs" / "clawo-final").symlink_to(outside_dir)
    v3 = verify_rba_accept_gate("rba-sec", agpkg_home=agpkg_home, python_bin=Path(sys.executable))
    assert not v3["ok"] and v3["status"] == "FAIL_TAMPERED" and list(outside_dir.iterdir()) == []
    (ws / "runs" / "clawo-final").unlink()

    # 2. FINAL.json flag/path injection & NaN speedup rejected
    for bad_final in (
        {"tree": "--quick"},
        {"tree": "../outside"},
        {"tree": "candidate", "config": "/etc/passwd"},
    ):
        (ws / "FINAL.json").write_text(json.dumps(bad_final), encoding="utf-8")
        vb = verify_rba_accept_gate(
            "rba-sec", agpkg_home=agpkg_home, python_bin=Path(sys.executable)
        )
        assert not vb["ok"] and vb["stage"] == "final_json"
    (ws / "FINAL.json").write_text('{"tree": "candidate"}\n', encoding="utf-8")
    v_nan = verify_rba_accept_gate(
        "rba-sec", agpkg_home=agpkg_home, python_bin=Path(sys.executable)
    )
    assert not v_nan["ok"] and any("finite" in p for p in v_nan["problems"])

    # 3. Unfrozen true-RBA run fails closed & persists report/FAILED/audit; cleaned run rejected
    st_unfrozen = create_run(rba_recipe, rba_rpath, repo, agpkg_home=agpkg_home, phase=2)
    v_unf = _run_verify_checkpoint(st_unfrozen, requested_sandbox="native", agpkg_home=agpkg_home)
    assert not v_unf["ok"] and v_unf["status"] == "FAIL_ERROR"
    reloaded = load_run_state(st_unfrozen.run_id, agpkg_home=agpkg_home)
    assert reloaded.status == RunStatus.FAILED and "rba_verify_unfrozen" in Path(
        reloaded.audit_log_path
    ).read_text(encoding="utf-8")
    finish_run(st_unfrozen.run_id, cleanup=True, agpkg_home=agpkg_home)
    with pytest.raises(RunStateError, match="Cannot verify cleaned run"):
        dispatch_verify_run(st_unfrozen.run_id, agpkg_home=agpkg_home)

    # 4. Custom-named RBA derivative routes symmetrically through RBA freeze + verify gate
    deriv_toml = tmp_path / "custom-rba" / "agpkg.toml"
    deriv_toml.parent.mkdir()
    deriv_toml.write_text(
        'schema_version = "1.1"\n[agent]\nname = "custom-rba-deriv"\ndescription = "d"\n'
        '[lineage]\nkind = "optimize"\nsource = "local"\nbranch = "custom"\n'
        'parent = "optimize::dagroup-pku::researchboost::main"\n'
        '[isolation]\nworkspace_mode = "git-worktree"\nsandbox = "native"\n'
        '[[roles]]\nid = "optimizer"\nphase = 2\nprompt_source = "inline://Opt."\n'
        'allowed_tools = ["file_read", "file_write"]\n',
        encoding="utf-8",
    )
    prep = CLI_RUNNER.invoke(
        app, ["prepare", f"{deriv_toml}::optimizer", "--target", str(repo), "--freeze", "--json"]
    )
    assert prep.exit_code == 0, prep.output
    deriv_st = load_run_state(json.loads(prep.output)["run_id"], agpkg_home=agpkg_home)
    assert deriv_st.metadata.get("rba_judge_manifest_path")
    (Path(deriv_st.workspace_dir) / "bench" / "bench.py").write_text("X = 999\n", encoding="utf-8")
    ver_d = dispatch_verify_run(deriv_st.run_id, agpkg_home=agpkg_home)
    assert not ver_d["ok"] and ver_d["status"] == "FAIL_TAMPERED"
    finish_run(deriv_st.run_id, cleanup=True, agpkg_home=agpkg_home)


def test_nanolize_job_id_validation_and_stderr_no_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad in ("", "..", "../escape", "a/b", "/abs", "bad\x00job"):
        with pytest.raises(AgpkgError, match="Invalid nanolize job_id"):
            validate_nanolize_job_id(bad)
        with pytest.raises(AgpkgError, match="Invalid nanolize job_id"):
            verify_nanolize_job(tmp_path, bad)

    agpkg_home = tmp_path / "agpkg-home"
    run_dir = agpkg_home / "runs" / "nano-stderr-1"
    (run_dir / "workspace").mkdir(parents=True)
    shims_dir = agpkg_home / "envs" / "nanolize" / "shims"
    shims_dir.mkdir(parents=True)
    fake_bin = shims_dir / "nanolize"
    fake_bin.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "sys.stderr.write('X' * (160 * 1024) + '\\n'); sys.stderr.flush()\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if m.get('method') == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': {}}), flush=True)\n"
        "    elif m.get('method') == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': "
        "{'tools': [{'name': 'ping'}]}}), flush=True)\n",
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)
    env_meta = EnvMetadata(
        name="nanolize",
        version="1.0.0",
        recipe_path=str(tmp_path / "agpkg.toml"),
        env_dir=str(agpkg_home / "envs" / "nanolize"),
        shims_dir=str(shims_dir),
        shims=["nanolize"],
    )
    run_state = RunState(
        run_id="nano-stderr-1",
        agent_name="nanolize",
        recipe_path=str(tmp_path / "agpkg.toml"),
        target_repo=str(tmp_path / "repo"),
        workspace_dir=str(run_dir / "workspace"),
        workspace_mode="git-worktree",
        audit_log_path=str(run_dir / "audit.jsonl"),
    )
    assert probe_nanolize_mcp_stdio(env_meta, run_state, timeout_s=10.0)["tools"] == ["ping"]

    monkeypatch.setattr(
        "agpkg.integrations.nanolize.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, ["uv"], stderr="simulated venv failure")
        ),
    )
    with pytest.raises(AgpkgError, match="simulated venv failure"):
        _ensure_isolated_test_env(tmp_path / "bad-venv", agpkg_home)


def test_install_package_locks_skill_cap_single_parse_and_cli_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    monkeypatch.setenv("AGPKG_HOME", str(agpkg_home))

    # 1. Dry-run curated + tool + remote, reject symlinked $AGPKG_HOME/tools/<pkg>, local install/rm
    assert install_package("nanolize", dry_run=True, agpkg_home=agpkg_home)["mcp_servers"] == [
        "nanolize"
    ]
    assert install_package("serena", dry_run=True, agpkg_home=agpkg_home)["mcp_servers"] == [
        "serena"
    ]
    assert (
        install_package("github:org/demo", dry_run=True, agpkg_home=agpkg_home)["dry_run"] is True
    )

    outside_pkg = tmp_path / "outside-pkg"
    _create_mcp_recipe(outside_pkg)
    tools_home = agpkg_home / "tools"
    tools_home.mkdir(parents=True, exist_ok=True)
    (tools_home / "mcp-smoke").symlink_to(outside_pkg)
    with pytest.raises(AgpkgError, match="not found|symlink"):
        install_package("mcp-smoke", dry_run=True, agpkg_home=agpkg_home)

    pkg_dir = tmp_path / "local-pkg"
    _create_mcp_recipe(pkg_dir)
    r_inst = CLI_RUNNER.invoke(app, ["install", str(pkg_dir), "--json"])
    assert r_inst.exit_code == 0 and json.loads(r_inst.output)["mcp_servers"] == ["demo-lsp"]
    assert inspect_env("mcp-smoke", agpkg_home=agpkg_home).mcp_servers == ["demo-lsp"]
    assert (
        json.loads(CLI_RUNNER.invoke(app, ["install", str(pkg_dir), "--json"]).output)[
            "already_installed"
        ]
        is True
    )
    assert (
        json.loads(CLI_RUNNER.invoke(app, ["uninstall", "mcp-smoke", "--json"]).output)["removed"]
        is True
    )

    # 2. All 6 external packages have synced upstream.lock + bash -n install.sh + agentless .pth
    checked = 0
    for parent in (REPO_ROOT / "recipes", REPO_ROOT / "tools"):
        for pdir in sorted(parent.iterdir()):
            toml_path = pdir / "agpkg.toml"
            if not toml_path.is_file():
                continue
            rec, _ = load_recipe(toml_path)
            if not rec.agent.upstream_repo:
                continue
            lock_data = json.loads((pdir / "upstream.lock").read_text(encoding="utf-8"))
            assert lock_data["coord"] == rec.canonical_coord()
            assert lock_data["upstream_ref"] == rec.agent.upstream_ref
            sh_path = pdir / "install.sh"
            assert bool(sh_path.stat().st_mode & stat.S_IXUSR)
            assert subprocess.run(["bash", "-n", str(sh_path)], capture_output=True).returncode == 0
            checked += 1
    assert checked == 6
    ag_rec, _ = load_recipe(REPO_ROOT / "recipes" / "agentless" / "agpkg.toml")
    assert "agpkg_upstream.pth" in "\n".join(ag_rec.runtime.install_steps)

    # 3. Oversized code skill truncated while markdown skill is preserved intact
    skill_dir = tmp_path / "big-skill"
    skill_dir.mkdir()
    (skill_dir / "role.md").write_text("Role.\n", encoding="utf-8")
    (skill_dir / "GUIDE.md").write_text("# G\n" + ("m" * 20_000), encoding="utf-8")
    (skill_dir / "huge.py").write_text("x = 1\n" * 4_000, encoding="utf-8")
    (skill_dir / "agpkg.toml").write_text(
        'schema_version = "1.1"\n[agent]\nname = "big"\ndescription = "d"\n'
        '[[roles]]\nid = "w"\nprompt_source = "local://role.md"\n'
        'skill_sources = ["local://GUIDE.md", "local://huge.py"]\n',
        encoding="utf-8",
    )
    b_rec, _ = load_recipe(skill_dir / "agpkg.toml")
    body = build_system_prompt_body(
        recipe=b_rec,
        role=b_rec.roles[0],
        run_state=RunState(
            run_id="r",
            agent_name="big",
            recipe_path=str(skill_dir / "agpkg.toml"),
            target_repo=str(tmp_path),
            workspace_dir=str(tmp_path),
            workspace_mode="git-worktree",
            audit_log_path=str(tmp_path / "a.jsonl"),
        ),
        recipe_dir=skill_dir,
        store_dir=None,
        shims_dir=None,
    )
    assert "m" * 19_000 in body and "truncated large code reference" in body

    # 4. CLI --help panel ordering, 5-domain site docs invariant, and single-parse perf guard
    help_out = CLI_RUNNER.invoke(app, ["--help"]).output
    assert help_out.index("Core Workflow (Start Here)") < help_out.index("Catalog & Authoring")
    site_wf = (REPO_ROOT / "site" / "data" / "workflows.js").read_text(encoding="utf-8")
    for legacy in ("simplify::", "evolve::", "repair::", "review::", "science::", "security::"):
        assert not re.search(rf"(?<![a-z0-9_-]){re.escape(legacy)}", site_wf)

    repo = _init_repo(tmp_path / "perf-repo")
    (repo / "src" / "app.py").write_text("def value() -> int:\n    return 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "make contract pass")
    orig_loads = tomllib.loads
    toml_calls = 0

    def _count_loads(s: str, *a: Any, **kw: Any) -> dict[str, Any]:
        nonlocal toml_calls
        toml_calls += 1
        return orig_loads(s, *a, **kw)

    monkeypatch.setattr(tomllib, "loads", _count_loads)
    assert (
        CLI_RUNNER.invoke(
            app,
            ["prepare", "coder", "--target", str(repo), "--run-id", "perf-1", "--freeze", "--json"],
        ).exit_code
        == 0
    )
    assert toml_calls == 1
    toml_calls = 0
    assert CLI_RUNNER.invoke(app, ["verify", "perf-1", "--json"]).exit_code == 0
    assert toml_calls == 1
