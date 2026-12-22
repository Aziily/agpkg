"""Unit tests for step-level heterogeneous Harness routing, fallback, and run_control."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agpkg.errors import AgpkgError, RecipeValidationError, RunStateError
from agpkg.flow.html_compiler import compile_flow_html, decompile_flow_html
from agpkg.flow.parser import format_flow_md, load_flow_md, parse_flow_md
from agpkg.flow.runtime import (
    _probe_harness_available,
    _resolve_runtime_settings,
    execute_flow,
    plan_flow_run,
)
from agpkg.flow.schema import FlowDocument, FlowRef
from agpkg.harnesses import get_isolated_harness_bin_dir, provision_isolated_harness
from agpkg.run_control import (
    _is_pid_alive,
    append_run_event,
    cancel_run,
    list_runs,
    read_run_events,
    write_run_pid,
)
from agpkg.runner import (
    dispatch_freeze_run,
    dispatch_verify_run,
    exec_in_run,
    finish_run,
    freeze_run,
    load_run_state,
    save_run_state,
    verify_run,
)
from agpkg.schema import RunState, RunStatus
from tests.helpers.git import init_git_repo

REPO_ROOT = Path(__file__).resolve().parents[2]
FLOWS_DIR = REPO_ROOT / "flows"


def _init_sample_repo(tmp_path: Path, name: str = "het-repo") -> Path:
    repo = tmp_path / name
    init_git_repo(
        repo,
        files={
            "src/app.py": "def value() -> int:\n    return 1\n",
            "tests/test_app.py": (
                "from src.app import value\n\ndef test_val() -> None:\n    assert value() == 1\n"
            ),
        },
        message="initial commit",
    )
    return repo


def test_step_harness_routing_parser_and_html_roundtrip() -> None:
    flow_md = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: hetero-flow\n"
        "provenance: build::local::hetero::main\n"
        "harnesses: [claude, codex, dsh]\n"
        "---\n\n"
        "# hetero-flow\n\n"
        "## Flow\n"
        "1. **step-1**: `[agent] build::local::coder::main` "
        "(harness: codex, profile: quality, fallback: [dsh, claude], scope: [src/**])\n"
        "2. **step-2**: `[workflow] verify::local::check::main` "
        "(harness: my-custom, profile: fast, when: `diff_changed`)\n\n"
        "## Hooks\n"
    )
    doc = parse_flow_md(flow_md)
    s1 = doc.steps[0]
    assert s1.harness == "codex"
    assert s1.model_profile == "quality"
    assert s1.fallback_harnesses == ["dsh", "claude"]
    assert s1.write_scopes == ["src/**"]

    formatted = format_flow_md(doc)
    reparsed = parse_flow_md(formatted)
    assert reparsed.to_ir_dict() == doc.to_ir_dict()

    html_text = compile_flow_html(doc)
    decomp = decompile_flow_html(html_text)
    assert decomp.to_ir_dict() == doc.to_ir_dict()

    # Legacy repository flows remain 100% compatible
    for legacy_name in ("dev-ship-loop.flow.md", "optimize-and-simplify.flow.md"):
        loaded = load_flow_md(FLOWS_DIR / legacy_name)
        assert loaded.steps

    # Gates cannot declare harness routing attributes
    bad_gate = """---
agpkg_flow: 1
name: bad-gate
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. `[tool] gate::verify` (harness: codex)
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="cannot set harness"):
        parse_flow_md(bad_gate)

    # write_scopes rejects absolute or parent-traversing paths
    bad_scope = """---
agpkg_flow: 1
name: bad-scope
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. `[agent] build::local::coder::main` (scope: [../etc/passwd])
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="Unsafe write_scope"):
        parse_flow_md(bad_scope)


def test_runtime_step_harness_routing_and_automatic_fallback(tmp_path: Path) -> None:
    repo = _init_sample_repo(tmp_path)
    agpkg_home = tmp_path / "agpkg-home"

    flow_md = """---
agpkg_flow: 1
name: fallback-flow
provenance: build::local::test::main
harnesses: [claude, codex, dsh]
---

# fallback-flow

## Flow
1. **code**: `[agent] build::local::coder::main` (harness: codex, profile: fast, fallback: [dsh])
2. **review**: `[agent] verify::local::reviewer::main`

## Hooks
"""
    attempts: list[dict[str, Any]] = []

    def executor(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        attempts.append(
            {
                "step_id": ctx["step_id"],
                "harness": ctx["harness"],
                "model_profile": ctx["model_profile"],
                "dirty_present": (ws / "src/dirty.py").exists(),
            }
        )
        if ctx["step_id"] == "code" and ctx["harness"] == "codex":
            (ws / "src/dirty.py").write_text("BROKEN = True\n", encoding="utf-8")
            return {
                "ok": False,
                "returncode": 127,
                "stderr": "codex missing sk-supersecretvalue123456",
            }
        if ctx["step_id"] == "code" and ctx["harness"] == "dsh":
            assert not (ws / "src/dirty.py").exists(), "prior attempt changes must roll back"
            (ws / "src/clean.py").write_text("CLEAN = 1\n", encoding="utf-8")
            return {"ok": True, "returncode": 0, "stdout": "fallback succeeded"}
        return {"ok": True, "returncode": 0, "stdout": "reviewed ok"}

    result = execute_flow(
        parse_flow_md(flow_md),
        target_root=repo,
        harness="claude",
        model_profile="balanced",
        sandbox="none",
        agpkg_home=agpkg_home,
        keep_workspace=True,
        step_executor=executor,
    )

    assert result["ok"] is True
    assert [a["harness"] for a in attempts] == ["codex", "dsh", "claude"]
    assert attempts[0]["model_profile"] == "fast"
    assert attempts[2]["model_profile"] == "balanced"
    assert attempts[1]["dirty_present"] is False

    step1, step2 = result["steps"]
    assert step1["requested_harness"] == "codex"
    assert step1["executed_harness"] == "dsh"
    assert "sk-supersecretvalue123456" not in step1["fallback_reason"]
    assert "[REDACTED" in step1["fallback_reason"]
    assert step2["requested_harness"] == "claude"
    assert step2["executed_harness"] == "claude"

    ws_final = Path(result["workspace_dir"])
    assert (ws_final / "src/clean.py").exists()
    assert not (ws_final / "src/dirty.py").exists()

    events_file = agpkg_home / "runs" / result["flow_run_id"] / "events.jsonl"
    assert events_file.is_file()
    mode = stat.S_IMODE(os.stat(events_file).st_mode)
    assert mode == 0o600

    events = read_run_events(result["flow_run_id"], agpkg_home=agpkg_home)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    types = [e["event_type"] for e in events]
    assert "flow_started" in types
    assert "step_fallback" in types
    assert "flow_finished" in types
    fb_event = next(e for e in events if e["event_type"] == "step_fallback")
    assert fb_event["detail"]["from_harness"] == "codex"
    assert fb_event["detail"]["to_harness"] == "dsh"
    assert "sk-supersecretvalue123456" not in json.dumps(events)


def test_run_control_events_list_and_live_cancel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_sample_repo(tmp_path)

    now = datetime.now(UTC)
    older_state = RunState(
        run_id="run-older-done",
        agent_name="coder",
        recipe_path=str(tmp_path / "r1.toml"),
        status=RunStatus.COMPLETED,
        harness=["claude"],
        target_repo=str(repo),
        workspace_dir=str(tmp_path / "ws-old"),
        workspace_mode="git-worktree",
        worktree_branch="agpkg/run-older-done",
        audit_log_path=str(agpkg_home / "runs" / "run-older-done" / "audit.jsonl"),
        run_dir=str(agpkg_home / "runs" / "run-older-done"),
        agpkg_home=str(agpkg_home),
        created_at=(now - timedelta(minutes=5)).isoformat(),
    )
    save_run_state(older_state, agpkg_home=agpkg_home)

    live_run_id = "run-live-cancel"
    live_dir = agpkg_home / "runs" / live_run_id
    live_state = RunState(
        run_id=live_run_id,
        agent_name="coder",
        recipe_path=str(tmp_path / "r2.toml"),
        status=RunStatus.RUNNING,
        harness=["codex"],
        target_repo=str(repo),
        workspace_dir=str(live_dir / "workspace"),
        workspace_mode="git-worktree",
        worktree_branch=f"agpkg/{live_run_id}",
        audit_log_path=str(live_dir / "audit.jsonl"),
        run_dir=str(live_dir),
        agpkg_home=str(agpkg_home),
        created_at=now.isoformat(),
    )
    save_run_state(live_state, agpkg_home=agpkg_home)

    listed_all = list_runs(agpkg_home=agpkg_home)
    assert [r["run_id"] for r in listed_all] == [live_run_id, "run-older-done"]
    assert [r["run_id"] for r in list_runs(status="RUNNING", agpkg_home=agpkg_home)] == [
        live_run_id
    ]
    assert len(list_runs(limit=1, agpkg_home=agpkg_home)) == 1

    ev1 = append_run_event(
        live_run_id,
        "heartbeat",
        detail={"token": "ghp_1234567890abcdef1234567890abcdef1234"},
        agpkg_home=agpkg_home,
        emit_stdout=True,
    )
    captured = capsys.readouterr().out.strip()
    assert json.loads(captured)["seq"] == 1
    assert "ghp_1234567890" not in captured
    assert ev1["seq"] == 1

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        pid_file = write_run_pid(
            live_run_id,
            pid=proc.pid,
            pgid=proc.pid,
            agpkg_home=agpkg_home,
        )
        assert stat.S_IMODE(os.stat(pid_file).st_mode) == 0o600

        cancel_res = cancel_run(
            live_run_id, cleanup=False, grace_s=2.0, agpkg_home=agpkg_home
        )
        assert cancel_res["ok"] is True
        assert cancel_res["status"] == "CANCELLED"
        assert proc.wait(timeout=3.0) is not None
        assert not pid_file.exists()

        events_after = read_run_events(live_run_id, since=1, agpkg_home=agpkg_home)
        assert any(e["event_type"] == "run_cancelled" for e in events_after)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
        time.sleep(0.05)


def test_probe_custom_harness_binary_and_exception_fallback(tmp_path: Path) -> None:
    repo = _init_sample_repo(tmp_path, "custom-probe-repo")
    agpkg_home = tmp_path / "agpkg-home"

    provision_isolated_harness(
        "local-tool",
        base_harness="custom",
        binary="custom-agent-shim",
        isolation_mode="persistent-local",
        agpkg_home=agpkg_home,
    )
    ok_missing, reason_missing = _probe_harness_available("local-tool", repo, agpkg_home)
    assert ok_missing is False
    assert "custom-agent-shim" in (reason_missing or "")

    shim_dir = get_isolated_harness_bin_dir("local-tool", agpkg_home)
    shim_bin = shim_dir / "custom-agent-shim"
    shim_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(shim_bin, 0o755)
    ok_found, reason_found = _probe_harness_available("local-tool", repo, agpkg_home)
    assert ok_found is True
    assert reason_found is None

    flow_md = """---
agpkg_flow: 1
name: exc-fallback
provenance: build::local::test::main
harnesses: [claude, codex, dsh]
---

# exc-fallback

## Flow
1. **step-a**: `[agent] build::local::coder::main` (harness: codex, fallback: [dsh])

## Hooks
"""

    def crashing_executor(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        if ctx["harness"] == "codex":
            raise AgpkgError("transient crash sk-secretkey998877")
        return {"ok": True, "returncode": 0, "stdout": "recovered by dsh"}

    res = execute_flow(
        parse_flow_md(flow_md),
        target_root=repo,
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=crashing_executor,
    )
    assert res["ok"] is True
    assert res["steps"][0]["executed_harness"] == "dsh"
    assert "sk-secretkey998877" not in res["steps"][0]["fallback_reason"]
    assert "[REDACTED" in res["steps"][0]["fallback_reason"]


def test_cancel_run_security_ownership_descendants_and_durable_status(tmp_path: Path) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_sample_repo(tmp_path, "cancel-sec-repo")

    # 1. Terminal states must be rejected fail-closed; external workspace symlink/escape refused.
    outside_dir = tmp_path / "outside-victim"
    outside_dir.mkdir()
    (outside_dir / "keep.txt").write_text("safe\n", encoding="utf-8")

    cleaned_id = "run-terminal-cleaned"
    cleaned_dir = agpkg_home / "runs" / cleaned_id
    save_run_state(
        RunState(
            run_id=cleaned_id,
            agent_name="coder",
            recipe_path=str(tmp_path / "r.toml"),
            status=RunStatus.CLEANED,
            harness=["claude"],
            target_repo=str(repo),
            workspace_dir=str(outside_dir),
            workspace_mode="git-worktree",
            audit_log_path=str(cleaned_dir / "audit.jsonl"),
        ),
        agpkg_home=agpkg_home,
    )
    with pytest.raises(RunStateError, match="non-active status"):
        cancel_run(cleaned_id, cleanup=True, agpkg_home=agpkg_home)
    assert (outside_dir / "keep.txt").is_file()

    # Active run pointing outside run_dir must refuse cleanup_workspace fail-closed.
    escape_id = "run-escape-ws"
    escape_dir = agpkg_home / "runs" / escape_id
    save_run_state(
        RunState(
            run_id=escape_id,
            agent_name="coder",
            recipe_path=str(tmp_path / "r.toml"),
            status=RunStatus.RUNNING,
            harness=["claude"],
            target_repo=str(repo),
            workspace_dir=str(outside_dir),
            workspace_mode="git-worktree",
            audit_log_path=str(escape_dir / "audit.jsonl"),
        ),
        agpkg_home=agpkg_home,
    )
    with pytest.raises(RunStateError, match="outside run directory"):
        cancel_run(escape_id, cleanup=True, agpkg_home=agpkg_home)
    assert (outside_dir / "keep.txt").is_file()

    # 2. Stale start_time mismatch must refuse to signal unrelated PID.
    innocent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        stale_id = "run-stale-pid"
        stale_dir = agpkg_home / "runs" / stale_id
        save_run_state(
            RunState(
                run_id=stale_id,
                agent_name="coder",
                recipe_path=str(tmp_path / "r.toml"),
                status=RunStatus.RUNNING,
                harness=["claude"],
                target_repo=str(repo),
                workspace_dir=str(stale_dir / "workspace"),
                workspace_mode="git-worktree",
                audit_log_path=str(stale_dir / "audit.jsonl"),
            ),
            agpkg_home=agpkg_home,
        )
        write_run_pid(
            stale_id,
            innocent.pid,
            pgid=innocent.pid,
            start_time="Thu Jan 1 00:00:00 1970",
            agpkg_home=agpkg_home,
        )
        with pytest.raises(RunStateError, match="start_time mismatch"):
            cancel_run(stale_id, agpkg_home=agpkg_home)
        assert innocent.poll() is None
    finally:
        if innocent.poll() is None:
            innocent.kill()
            innocent.wait(timeout=2.0)

    # 3. Process group termination kills surviving grandchild/descendant and preserves CANCELLED.
    child_pid_file = tmp_path / "descendant.pid"
    parent_script = (
        "import os, pathlib, subprocess, sys, time; "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid)); "
        "time.sleep(30)"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", parent_script],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    descendant_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not child_pid_file.is_file():
            time.sleep(0.05)
        assert child_pid_file.is_file()
        descendant_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        assert _is_pid_alive(descendant_pid)

        grp_id = "run-group-cancel"
        grp_dir = agpkg_home / "runs" / grp_id
        recipe_p = tmp_path / "mini.toml"
        recipe_p.write_text(
            '[agent]\nname = "mini"\ndescription = "test"\n'
            '[[roles]]\nid = "main"\nprompt_source = "local://p.md"\n',
            encoding="utf-8",
        )
        (tmp_path / "p.md").write_text("hi\n", encoding="utf-8")
        save_run_state(
            RunState(
                run_id=grp_id,
                agent_name="mini",
                recipe_path=str(recipe_p),
                status=RunStatus.RUNNING,
                harness=["claude"],
                target_repo=str(repo),
                workspace_dir=str(grp_dir / "workspace"),
                workspace_mode="ro-snapshot",
                audit_log_path=str(grp_dir / "audit.jsonl"),
            ),
            agpkg_home=agpkg_home,
        )
        (grp_dir / "workspace").mkdir(parents=True, exist_ok=True)
        write_run_pid(grp_id, leader.pid, pgid=leader.pid, agpkg_home=agpkg_home)

        res = cancel_run(grp_id, cleanup=True, grace_s=1.0, agpkg_home=agpkg_home)
        assert res["ok"] is True
        assert res["status"] == "CANCELLED"
        assert res["cleaned_up"] is True
        assert leader.wait(timeout=3.0) is not None
        assert leader.pid in res["killed_pids"]
        assert descendant_pid in res["killed_pids"]

        wait_desc = time.monotonic() + 2.0
        while time.monotonic() < wait_desc and _is_pid_alive(descendant_pid):
            time.sleep(0.05)
        assert not _is_pid_alive(descendant_pid)

        # verify_run must reject CANCELLED, and finish_run(cleanup=True) must NOT overwrite it.
        with pytest.raises(RunStateError, match="cancelled run"):
            verify_run(grp_id, agpkg_home=agpkg_home)
        fin = finish_run(grp_id, cleanup=True, agpkg_home=agpkg_home)
        assert fin["status"] == "CANCELLED"
        assert load_run_state(grp_id, agpkg_home=agpkg_home).status == RunStatus.CANCELLED
    finally:
        if leader.poll() is None:
            leader.kill()
            leader.wait(timeout=2.0)


def test_cross_process_event_seq_nested_routing_rollback_and_comma_nl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agpkg_home = tmp_path / "agpkg-home"
    repo = _init_sample_repo(tmp_path, "nested-repo")

    # 1. Cross-process event append yields strictly unique monotonic sequences 1..12.
    ev_run_id = "run-multiproc-events"
    (agpkg_home / "runs" / ev_run_id).mkdir(parents=True, exist_ok=True)
    worker_code = (
        "import sys; from pathlib import Path; from agpkg.run_control import append_run_event; "
        "rid, h, start = sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]); "
        "[append_run_event(rid, 'tick', detail={'i': start + k}, agpkg_home=h) for k in range(4)]"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, ev_run_id, str(agpkg_home), str(i * 4)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for i in range(3)
    ]
    for p in procs:
        assert p.wait(timeout=15.0) == 0
    ev_list = read_run_events(ev_run_id, agpkg_home=agpkg_home)
    assert [e["seq"] for e in ev_list] == list(range(1, 13))

    # 2. Legacy unquoted natural-language conditions with commas parse cleanly.
    nl_md = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: legacy-comma-nl\n"
        "provenance: build::local::test::main\n"
        "harnesses: [claude]\n"
        "---\n\n"
        "## Flow\n"
        "1. **s1**: `[agent] build::local::coder::main` "
        "(when: diff is clean, exit_code == 0)\n"
        "2. **s2**: `[tool] loop` (max=2, until: diff is clean, tests pass):\n"
        "   - `[agent] build::local::fixer::main`\n\n"
        "## Hooks\n"
        "- **hk1** `[tool] hook` (on: after_step, when: diff is clean, no warnings): "
        "run `[agent] verify::local::check::main`\n"
    )
    nl_doc = parse_flow_md(nl_md)
    assert nl_doc.steps[0].when is not None
    assert nl_doc.steps[0].when.raw == "diff is clean, exit_code == 0"
    assert nl_doc.steps[1].until.raw == "diff is clean, tests pass"
    assert nl_doc.hooks[0].when.raw == "diff is clean, no warnings"

    # 3. Nested workflow propagates harness/profile/fallback + records parent flow in list_runs.
    nested_dir = repo / "flows"
    nested_dir.mkdir(parents=True, exist_ok=True)
    nested_flow = nested_dir / "child.flow.md"
    nested_flow.write_text(
        "---\n"
        "agpkg_flow: 1\n"
        "name: child-subflow\n"
        "provenance: build::local::child::main\n"
        "harnesses: [claude, codex, dsh]\n"
        "---\n"
        "## Flow\n"
        "1. **sub-step**: `[agent] build::local::worker::main`\n"
        "## Hooks\n",
        encoding="utf-8",
    )
    parent_flow = nested_dir / "parent.flow.md"
    parent_flow.write_text(
        "---\n"
        "agpkg_flow: 1\n"
        "name: parent-flow\n"
        "provenance: build::local::parent::main\n"
        "harnesses: [claude, codex, dsh]\n"
        "---\n"
        "## Flow\n"
        "1. **nested**: `[workflow] ./child.flow.md` "
        "(harness: codex, profile: fast, fallback: [dsh])\n"
        "## Hooks\n",
        encoding="utf-8",
    )

    seen_nested: list[tuple[str, str, bool]] = []

    def nested_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        seen_nested.append((ctx["harness"], ctx["model_profile"], (ws / "bad.txt").exists()))
        if ctx["harness"] == "codex":
            (ws / "bad.txt").write_text("bad\n", encoding="utf-8")
            return {"ok": False, "returncode": 1, "stderr": "codex nested fail"}
        (ws / "good.bin").write_bytes(b"\x00\x01\x02\xffbin")
        return {"ok": True, "returncode": 0, "stdout": "nested ok"}

    res = execute_flow(
        parent_flow,
        target_root=repo,
        harness="claude",
        model_profile="balanced",
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=nested_exec,
    )
    assert res["ok"] is True
    assert seen_nested == [("codex", "fast", False), ("dsh", "fast", False)]
    assert res["steps"][0]["executed_harness"] == "dsh"
    assert any(r["run_id"] == res["flow_run_id"] for r in list_runs(agpkg_home=agpkg_home))
    assert "GIT binary patch" in Path(res["diff_path"]).read_text(
        encoding="utf-8", errors="replace"
    )

    # 4. Final uncaught step exception rolls back dirty changes before propagating.
    crash_md = """---
agpkg_flow: 1
name: final-crash
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **c1**: `[agent] build::local::coder::main`
## Hooks
"""
    ws_holder: list[Path] = []

    def final_crash_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        ws_holder.append(ws)
        (ws / "leaked.txt").write_text("dirty\n", encoding="utf-8")
        raise AgpkgError("final crash")

    with pytest.raises(AgpkgError, match="final crash"):
        execute_flow(
            parse_flow_md(crash_md),
            target_root=repo,
            sandbox="none",
            agpkg_home=agpkg_home,
            keep_workspace=True,
            step_executor=final_crash_exec,
        )
    assert ws_holder and not (ws_holder[0] / "leaked.txt").exists()

    # 5. _resolve_runtime_settings falls back to registered custom harness when built-ins absent.
    import shutil as _shutil

    real_which = _shutil.which
    builtins = ("claude", "agy", "codex", "dsh", "opencode")
    monkeypatch.setattr(
        "agpkg.quickstart.shutil.which",
        lambda cmd, *a, **kw: None if cmd in builtins else real_which(cmd),
    )
    shim_bin = get_isolated_harness_bin_dir("only-custom", agpkg_home) / "only-custom-bin"
    shim_bin.parent.mkdir(parents=True, exist_ok=True)
    shim_bin.write_text("#!/bin/sh\necho 1.0\n", encoding="utf-8")
    os.chmod(shim_bin, 0o755)
    provision_isolated_harness(
        "only-custom",
        binary=str(shim_bin),
        agpkg_home=agpkg_home,
    )
    settings = _resolve_runtime_settings(
        target_root=repo,
        harness=None,
        model_profile=None,
        sandbox="none",
        agpkg_home=agpkg_home,
    )
    assert settings["harness"] == "only-custom"


def test_finish_run_containment_preserve_outcome_terminal_guards_and_tail_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_sample_repo(tmp_path, "ctrl-repo")
    agpkg_home = tmp_path / "home"
    from agpkg.paths import run_dir_for
    from agpkg.runner import create_run
    from agpkg.schema import load_recipe

    rec, rec_path = load_recipe("build::local::coder::main")

    # 1. preserve_outcome=True preserves COMPLETED + exposes workspace_cleaned=True
    created = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid = created.run_id
    st = load_run_state(rid, agpkg_home=agpkg_home)
    st.status = RunStatus.COMPLETED
    save_run_state(st, agpkg_home=agpkg_home)
    finished_preserved = finish_run(rid, cleanup=True, preserve_outcome=True, agpkg_home=agpkg_home)
    assert finished_preserved["status"] == "COMPLETED"
    assert finished_preserved["workspace_cleaned"] is True
    assert not Path(created.workspace_dir).exists()
    listed = {r["run_id"]: r for r in list_runs(agpkg_home=agpkg_home)}
    assert listed[rid]["status"] == "COMPLETED"
    assert listed[rid]["workspace_cleaned"] is True

    # 2. Centralized terminal-state guards reject CLEANED and CANCELLED across mutators
    created2 = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid2 = created2.run_id
    finished_cleaned = finish_run(rid2, cleanup=True, agpkg_home=agpkg_home)
    assert finished_cleaned["status"] == "CLEANED"
    assert finished_cleaned["workspace_cleaned"] is True

    created_c = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid_cancel = created_c.run_id
    cancel_run(rid_cancel, agpkg_home=agpkg_home)

    for terminal_rid in (rid2, rid_cancel):
        with pytest.raises(RunStateError, match="cleaned|cancelled"):
            exec_in_run(terminal_rid, command=["true"], agpkg_home=agpkg_home)
        with pytest.raises(RunStateError, match="cleaned|cancelled"):
            freeze_run(terminal_rid, extra_protect=["src/app.py"], agpkg_home=agpkg_home)
        with pytest.raises(RunStateError, match="cleaned|cancelled"):
            verify_run(terminal_rid, agpkg_home=agpkg_home)
        with pytest.raises(RunStateError, match="cleaned|cancelled"):
            dispatch_freeze_run(terminal_rid, protect=["src/app.py"], agpkg_home=agpkg_home)
        with pytest.raises(RunStateError, match="cleaned|cancelled"):
            dispatch_verify_run(terminal_rid, agpkg_home=agpkg_home)

    # 3. External/non-child unverified background PID & missing start_time fail closed
    ext_out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "import subprocess, sys; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
                "stderr=subprocess.DEVNULL, start_new_session=True); "
                "print(p.pid)"
            ),
        ],
        text=True,
    ).strip()
    ext_pid = int(ext_out)
    created3 = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid3 = created3.run_id
    try:
        st3 = load_run_state(rid3, agpkg_home=agpkg_home)
        st3.background_pids = [ext_pid]
        save_run_state(st3, agpkg_home=agpkg_home)
        rdir3 = run_dir_for(rid3, agpkg_home)
        pid_file = rdir3 / "pid.json"
        pid_file.write_text(
            json.dumps({"pid": ext_pid, "pgid": ext_pid}),
            encoding="utf-8",
        )
        with pytest.raises(RunStateError, match="unverified|start_time|ownership"):
            finish_run(rid3, cleanup=False, agpkg_home=agpkg_home)
        assert _is_pid_alive(ext_pid)
    finally:
        with contextlib.suppress(OSError):
            os.kill(ext_pid, signal.SIGKILL)

    # 4. Unsafe workspace containment + unmanaged worktree branch blocked before cleanup
    created4 = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid4 = created4.run_id
    st4 = load_run_state(rid4, agpkg_home=agpkg_home)
    st4.worktree_branch = "main"
    save_run_state(st4, agpkg_home=agpkg_home)
    with pytest.raises(RunStateError, match="unmanaged worktree_branch"):
        finish_run(rid4, cleanup=True, agpkg_home=agpkg_home)

    outside_dir = tmp_path / "outside-victim"
    outside_dir.mkdir()
    st4.worktree_branch = None
    st4.workspace_dir = str(outside_dir)
    save_run_state(st4, agpkg_home=agpkg_home)
    with pytest.raises(RunStateError, match="outside run directory"):
        finish_run(rid4, cleanup=True, agpkg_home=agpkg_home)
    assert outside_dir.exists()

    # 5. Truncated/corrupt events.jsonl tail is repaired cleanly and OSError fails closed
    ev1 = append_run_event(rid3, "first_ok", agpkg_home=agpkg_home)
    events_file = run_dir_for(rid3, agpkg_home) / "events.jsonl"
    with events_file.open("ab") as fh:
        fh.write(b'{"seq": 999, "partial": true')  # no newline, corrupt tail
    ev2 = append_run_event(rid3, "second_ok", agpkg_home=agpkg_home)
    assert ev2["seq"] == ev1["seq"] + 1
    assert [e["event_type"] for e in read_run_events(rid3, agpkg_home=agpkg_home)] == [
        "run_created",
        "first_ok",
        "second_ok",
    ]
    events_file.chmod(0o000)
    try:
        if os.geteuid() != 0:
            with pytest.raises(RunStateError, match="Failed to read or repair events log"):
                append_run_event(rid3, "blocked", agpkg_home=agpkg_home)
    finally:
        events_file.chmod(0o600)

    # 6. cancel_run checks missing start_time on pid.json AND propagates active child errors
    with pytest.raises(RunStateError, match="Missing start_time identity"):
        cancel_run(rid3, agpkg_home=agpkg_home)

    created5 = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid5 = created5.run_id
    bad_child = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    (run_dir_for(bad_child.run_id, agpkg_home) / "state.json").write_text(
        "{corrupt-child-json", encoding="utf-8"
    )
    st5 = load_run_state(rid5, agpkg_home=agpkg_home)
    st5.metadata["active_child_run_ids"] = [bad_child.run_id]
    (run_dir_for(rid5, agpkg_home) / "state.json").write_text(
        st5.model_dump_json(indent=2), encoding="utf-8"
    )
    with pytest.raises(RunStateError, match="child"):
        cancel_run(rid5, agpkg_home=agpkg_home)


def test_flow_cancel_meta_restore_binary_patch_and_html_gate_strip(
    tmp_path: Path,
) -> None:
    repo = _init_sample_repo(tmp_path, "flow-cov-repo")
    binary_payload_orig = b"\x89PNG\r\n\x1a\n\x00\x01original\xff\xfe"
    binary_payload_new = b"\x89PNG\r\n\x1a\n\x00\x02updated-binary\x00\xff\xfd\x0a"
    (repo / "assets").mkdir()
    (repo / "assets" / "logo.bin").write_bytes(binary_payload_orig)
    subprocess.run(["git", "-C", str(repo), "add", "assets/logo.bin"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "add binary"], check=True)

    agpkg_home = tmp_path / "home"

    # 1. Binary patch + untracked comment roundtrips losslessly via real git apply
    bin_md = """---
agpkg_flow: 1
name: bin-patch-flow
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **edit-bin**: `[agent] build::local::coder::main`
## Hooks
"""

    def bin_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        (ws / "assets" / "logo.bin").write_bytes(binary_payload_new)
        (ws / "untracked_note.txt").write_text("extra untracked note\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    bin_res = execute_flow(
        parse_flow_md(bin_md),
        target_root=repo,
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=bin_exec,
    )
    assert bin_res["ok"] is True
    patch_file = Path(bin_res["diff_path"])
    patch_bytes = patch_file.read_bytes()
    assert b"GIT binary patch" in patch_bytes
    assert b"untracked_note.txt" in patch_bytes

    check_repo = tmp_path / "apply-clone"
    subprocess.run(
        ["git", "clone", str(repo), str(check_repo)],
        check=True,
        capture_output=True,
    )
    chk = subprocess.run(
        ["git", "-C", str(check_repo), "apply", "--check", "--binary", str(patch_file)],
        capture_output=True,
        text=True,
    )
    assert chk.returncode == 0, chk.stderr
    subprocess.run(
        ["git", "-C", str(check_repo), "apply", "--binary", str(patch_file)],
        check=True,
        capture_output=True,
    )
    assert (check_repo / "assets" / "logo.bin").read_bytes() == binary_payload_new

    # Also verify _capture_flow_diff directly preserves binary patch + untracked comment
    from agpkg.flow.runtime import _capture_flow_diff

    base_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    raw_ws = tmp_path / "raw-bin-ws"
    subprocess.run(["git", "clone", str(repo), str(raw_ws)], check=True, capture_output=True)
    (raw_ws / "assets" / "logo.bin").write_bytes(binary_payload_new)
    (raw_ws / "unstaged_extra.txt").write_text("untracked\n", encoding="utf-8")
    raw_patch = _capture_flow_diff(raw_ws, base_sha, tmp_path / "raw_diff.patch")
    raw_bytes = raw_patch.read_bytes()
    assert b"GIT binary patch" in raw_bytes and b"# Untracked files:" in raw_bytes
    apply_raw = subprocess.run(
        ["git", "-C", str(repo), "apply", "--check", "--binary", str(raw_patch)],
        capture_output=True,
        text=True,
    )
    assert apply_raw.returncode == 0, apply_raw.stderr

    # 2. Live cancellation mid-flow aborts next step, fallback retry, and hooks
    cancel_md = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: cancel-mid-flow\n"
        "provenance: build::local::test::main\n"
        "harnesses: [claude, codex]\n"
        "---\n"
        "## Flow\n"
        "1. **s1**: `[agent] build::local::coder::main` (harness: claude, fallback: [codex])\n"
        "2. **s2**: `[agent] verify::local::tester::main`\n"
        "## Hooks\n"
        "- **promote-hook** `[tool] hook` (on: `before_promote`, when: `always`): "
        "`[agent] optimize::local::cleaner::main`\n"
    )
    calls: list[str] = []

    def cancelling_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        calls.append(f"{ctx['step_id']}:{ctx['harness']}")
        cancel_run(ctx["flow_run_id"], agpkg_home=agpkg_home)
        return {"ok": False, "returncode": 1, "retryable": True}

    cancel_res = execute_flow(
        parse_flow_md(cancel_md),
        target_root=repo,
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=cancelling_exec,
    )
    assert cancel_res["ok"] is False
    assert cancel_res["status"] == "CANCELLED"
    assert calls == ["s1:claude"]
    assert load_run_state(cancel_res["flow_run_id"], agpkg_home=agpkg_home).status == (
        RunStatus.CANCELLED
    )

    # 3. Attempt-scoped metadata restore on nested exception fallback
    nested_dir = tmp_path / "nested-meta-restore"
    nested_dir.mkdir()
    (nested_dir / "child.flow.md").write_text(
        "---\n"
        "agpkg_flow: 1\n"
        "name: child-restore\n"
        "provenance: build::local::test::main\n"
        "harnesses: [codex, dsh]\n"
        "---\n"
        "## Flow\n"
        "1. **mutate**: `[agent] build::local::coder::main`\n"
        "## Hooks\n",
        encoding="utf-8",
    )
    parent_flow = nested_dir / "parent.flow.md"
    parent_flow.write_text(
        "---\n"
        "agpkg_flow: 1\n"
        "name: parent-restore\n"
        "provenance: build::local::test::main\n"
        "harnesses: [claude, codex, dsh]\n"
        "---\n"
        "## Flow\n"
        "1. **seed**: `[agent] build::local::coder::main`\n"
        "2. **verified**: `[tool] gate::verify`\n"
        "3. **nested**: `[workflow] ./child.flow.md` (harness: codex, fallback: [dsh])\n"
        "4. **post**: `[agent] verify::local::reviewer::main` (when: `verify_passed`)\n"
        "## Hooks\n",
        encoding="utf-8",
    )
    meta_calls: list[tuple[str, str, str]] = []

    def meta_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        meta_calls.append((ctx["step_id"], ctx["harness"], ctx.get("handoff", "")))
        ws = Path(ctx["workspace_dir"])
        if ctx["step_id"] == "seed":
            return {"ok": True, "returncode": 0, "tests_passed": True, "stdout": "seed-handoff"}
        if ctx["step_id"] == "mutate" and ctx["harness"] == "codex":
            (ws / "bad.txt").write_text("bad", encoding="utf-8")
            raise AgpkgError("nested codex exploded")
        if ctx["step_id"] == "mutate" and ctx["harness"] == "dsh":
            return {"ok": True, "returncode": 0}
        return {"ok": True, "returncode": 0}

    restore_res = execute_flow(
        parent_flow,
        target_root=repo,
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=meta_exec,
    )
    assert restore_res["ok"] is True
    assert ("mutate", "dsh", "seed-handoff") in meta_calls
    assert any(c[0] == "post" for c in meta_calls)

    # 4. HTML Studio step conversion to gate deletes routing/scope fields cleanly
    node = shutil.which("node")
    if node:
        from agpkg.flow.schema import AgentStep, parse_flow_ref

        doc_html = FlowDocument(
            name="gate-strip",
            provenance="flow::local::gate-strip::main",
            harnesses=["claude", "codex"],
            steps=[
                AgentStep(
                    id="s1",
                    ref=parse_flow_ref("[agent] build::local::coder::main"),
                    harness="codex",
                    model="cursor/gpt-6.3-astra@1m",
                    model_profile="fast",
                    fallback_harnesses=["claude"],
                    write_scopes=["src/**"],
                )
            ],
        )
        compiled = compile_flow_html(doc_html)
        m = re.search(r"</script>\s*<script>\s*(.*?)\s*</script>", compiled, re.DOTALL)
        assert m is not None
        js_src = m.group(1)
        const_m = re.search(
            r"(const NAME_RE = .*?const GATE_OPS = new Set\([^\n]+\);)", js_src, re.DOTALL
        )
        parser_m = re.search(
            r"(function parseFlowRefJS\(.*?)(\n\s*function isDetClause)", js_src, re.DOTALL
        )
        apply_m = re.search(
            r"const parsedRef = refPicker\.getParsedRef\(\);.*?"
            r"step\.when = newWhen;\s*if \(step\.kind === \"gate\"\) \{.*?\}\s*\}",
            js_src,
            re.DOTALL,
        )
        assert const_m and parser_m and apply_m
        js_check = tmp_path / "gate_strip_check.js"
        js_check.write_text(
            const_m.group(1)
            + "\n"
            + parser_m.group(1)
            + "\n"
            + """
function isGateRef(ref) {
  return Boolean(ref && ref.primitive === "tool" && ref.tool_kind === "gate");
}
const step = {
  id: "s1",
  kind: "agent",
  ref: {
    raw: "[agent] build::local::coder::main",
    canonical: "[agent] build::local::coder::main",
    primitive: "agent",
    tool_kind: null
  },
  harness: "codex",
  model: "cursor/gpt-6.3-astra@1m",
  model_profile: "fast",
  fallback_harnesses: ["claude"],
  write_scopes: ["src/**"],
  when: null
};
const newId = "s1";
const newWhen = null;
const refPicker = { getParsedRef: () => parseFlowRefJS("[tool] gate::verify(pytest)") };
const harnessInput = { value: "codex" };
const modelInput = { value: "cursor/gpt-6.3-astra@1m" };
const profileInput = { value: "fast" };
const fallbackInput = { value: "claude" };
const scopesInput = { value: "src/**" };
"""
            + apply_m.group(0)
            + "\nprocess.stdout.write(JSON.stringify(step));\n",
            encoding="utf-8",
        )
        out_json = subprocess.check_output([node, str(js_check)], text=True)
        updated_step = json.loads(out_json)
        assert updated_step["kind"] == "gate"
        for forbidden_key in (
            "harness",
            "model",
            "model_profile",
            "fallback_harnesses",
            "write_scopes",
        ):
            assert forbidden_key not in updated_step
        doc_html_payload = doc_html.model_dump(mode="json")
        doc_html_payload["steps"] = [updated_step]
        FlowDocument.model_validate(doc_html_payload)


def test_v3_security_containment_verify_cancel_0600_and_jsonl_resilience(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agpkg.flow.runtime import _capture_flow_diff
    from agpkg.paths import run_dir_for
    from agpkg.run_control import _verify_pid_ownership
    from agpkg.runner import apply_run_patch, commit_run_state, create_run
    from agpkg.schema import load_recipe
    from agpkg.workspace import capture_git_diff

    repo = _init_sample_repo(tmp_path, "v3-sec-repo")
    agpkg_home = tmp_path / "home"
    rec, rec_path = load_recipe("build::local::coder::main")

    # 1. V3-04: Concurrent cancel during verify_run sets VerifyResult.error & details without crash
    created_v = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid_v = created_v.run_id

    def cancel_mid_verify(st: RunState, ws: Path) -> None:
        cancel_run(st.run_id, agpkg_home=agpkg_home)

    vres = verify_run(rid_v, agpkg_home=agpkg_home, pre_verify_hook=cancel_mid_verify)
    assert vres.ok is False
    assert vres.status == "FAIL_ERROR"
    assert vres.error and "cancelled" in vres.error.lower()
    assert vres.details.get("cancelled") is True
    assert load_run_state(rid_v, agpkg_home=agpkg_home).status == RunStatus.CANCELLED

    # 2. V3-05: commit_run_state preserves CANCELLED/workspace_cleaned & rejects terminal freeze
    created_c = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid_c = created_c.run_id
    cancel_run(rid_c, cleanup=True, agpkg_home=agpkg_home)
    committed = commit_run_state(
        rid_c,
        lambda s: s.metadata.__setitem__("probe", True),
        agpkg_home=agpkg_home,
    )
    assert committed.status == RunStatus.CANCELLED
    assert committed.workspace_cleaned is True
    with pytest.raises(RunStateError, match="cancelled"):
        commit_run_state(
            rid_c,
            lambda s: None,
            agpkg_home=agpkg_home,
            reject_terminal=True,
            action="freeze",
        )

    # 3. P0: finish_run refuses cleanup_command fallback outside owned workspace & escaping files
    created_f = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    rid_f = created_f.run_id
    rdir_f = run_dir_for(rid_f, agpkg_home)
    outside_victim = tmp_path / "victim.txt"
    outside_victim.write_text("KEEP\n", encoding="utf-8")
    st_f = load_run_state(rid_f, agpkg_home=agpkg_home)
    st_f.generated_files = [str(outside_victim)]
    save_run_state(st_f, agpkg_home=agpkg_home)
    with pytest.raises(RunStateError, match="outside owned scope"):
        finish_run(rid_f, cleanup=True, agpkg_home=agpkg_home)
    assert outside_victim.read_text(encoding="utf-8") == "KEEP\n"

    # V4-P0-01: finish_run rejects repo source paths & leaves MCP intact when generated_files fails
    source_victim = repo / "src" / "app.py"
    st_f.generated_files = [str(source_victim)]
    save_run_state(st_f, agpkg_home=agpkg_home)
    with pytest.raises(RunStateError, match="outside owned scope"):
        finish_run(rid_f, cleanup=True, agpkg_home=agpkg_home)
    assert source_victim.exists()

    marker_target = repo / "should_not_run.txt"
    fake_rec = tmp_path / "cleanup_cmd.toml"
    raw_rec_text = rec_path.read_text(encoding="utf-8")
    if re.search(r"(?m)^cleanup_command\s*=", raw_rec_text):
        cleaned_rec_text = re.sub(
            r'(?m)^cleanup_command\s*=.*$',
            f'cleanup_command = "touch {marker_target.name}"',
            raw_rec_text,
        )
    else:
        cleaned_rec_text = raw_rec_text.replace(
            'verify_command = "pytest -q"',
            f'verify_command = "pytest -q"\ncleanup_command = "touch {marker_target.name}"',
        )
    fake_rec.write_text(cleaned_rec_text, encoding="utf-8")
    load_recipe(fake_rec)  # Ensure TOML is valid (V4-P2-04)
    shutil.rmtree(created_f.workspace_dir)
    st_f.generated_files = []
    st_f.recipe_path = str(fake_rec)
    save_run_state(st_f, agpkg_home=agpkg_home)
    finish_run(rid_f, cleanup=False, agpkg_home=agpkg_home)
    assert not marker_target.exists()

    # 4. P0: _capture_flow_diff and capture_git_diff refuse symlinked destination before resolve
    sym_target = tmp_path / "sym-secret-target.patch"
    sym_target.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
    sym_diff = rdir_f / "sym_diff.patch"
    sym_diff.symlink_to(sym_target)
    with pytest.raises(AgpkgError, match="symlink"):
        _capture_flow_diff(repo, "HEAD", sym_diff, run_dir=rdir_f)
    with pytest.raises(RunStateError, match="symlink"):
        capture_git_diff(repo, sym_diff, run_dir=rdir_f)
    assert sym_target.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

    # 5. Atomic 0o600 artifact creation even under permissive umask(0o000)
    old_umask = os.umask(0o000)
    try:
        umask_home = tmp_path / "umask-home"
        u_run = create_run(rec, rec_path, repo, agpkg_home=umask_home)
        u_rdir = run_dir_for(u_run.run_id, umask_home)
        assert stat.S_IMODE((u_rdir / "state.json").stat().st_mode) == 0o600
        if (u_rdir / "freeze_manifest.json").exists():
            assert stat.S_IMODE((u_rdir / "freeze_manifest.json").stat().st_mode) == 0o600
        (Path(u_run.workspace_dir) / "src/app.py").write_text("def value():\n    return 2\n")
        dp = _capture_flow_diff(
            Path(u_run.workspace_dir), "HEAD", u_rdir / "u.patch", run_dir=u_rdir
        )
        assert stat.S_IMODE(dp.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)

    # 6. P1: apply_run_patch rejects CANCELLED & conflicting flow_report/state target metadata
    md_ok = """---
agpkg_flow: 1
name: apply-meta-check
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **s1**: `[agent] build::local::coder::main`
## Hooks
"""
    res_app = execute_flow(
        parse_flow_md(md_ok),
        target_root=repo,
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=lambda ref, ctx: (
            (Path(ctx["workspace_dir"]) / "note.txt").write_text("hi\n", encoding="utf-8")
            and None
        )
        or {"ok": True, "returncode": 0},
    )
    app_rid = res_app["flow_run_id"]
    app_rdir = run_dir_for(app_rid, agpkg_home)
    report_file = app_rdir / "flow_report.json"
    orig_report = json.loads(report_file.read_text(encoding="utf-8"))
    bad_repo = tmp_path / "other-repo"
    bad_repo.mkdir()
    conflicting = {**orig_report, "target_repo": str(bad_repo)}
    report_file.write_text(json.dumps(conflicting), encoding="utf-8")
    with pytest.raises(RunStateError, match="Conflicting"):
        apply_run_patch(app_rid, agpkg_home=agpkg_home)
    report_file.write_text(json.dumps({**orig_report, "status": "CANCELLED"}), encoding="utf-8")
    with pytest.raises(RunStateError, match="cancelled"):
        apply_run_patch(app_rid, agpkg_home=agpkg_home)

    # 7. P1: Pre-launch child .cancelled marker stops create_run
    parent_run = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    child_reserved_id = "flowstep-pre-cancelled-01"
    st_p = load_run_state(parent_run.run_id, agpkg_home=agpkg_home)
    st_p.metadata["active_child_run_ids"] = [child_reserved_id]
    save_run_state(st_p, agpkg_home=agpkg_home)
    cancel_run(parent_run.run_id, agpkg_home=agpkg_home)
    assert (run_dir_for(child_reserved_id, agpkg_home) / ".cancelled").is_file()
    with pytest.raises(RunStateError, match="cancelled"):
        create_run(rec, rec_path, repo, agpkg_home=agpkg_home, run_id=child_reserved_id)

    # 8. P1: Dead-leader PGID verification rejects older unverified group member PID
    monkeypatch.setattr("agpkg.run_control._is_pid_alive", lambda _pid: False)
    monkeypatch.setattr("agpkg.run_control._list_pgid_pids", lambda _pgid: [88801])
    monkeypatch.setattr(
        "agpkg.run_control._read_process_start_time",
        lambda _pid: "Mon Dec 22 01:00:00 2026",
    )
    ok_dead, _, err_dead = _verify_pid_ownership(
        88800,
        expected_pgid=88800,
        expected_start_time="Mon Dec 22 02:00:00 2026",
    )
    assert ok_dead is False and err_dead and "start_time ownership" in err_dead

    # 9. P1: Fallback rollback restores overwritten freeze_manifest.json on disk
    n_dir = tmp_path / "fm-restore"
    n_dir.mkdir()
    (n_dir / "child_fm.flow.md").write_text(
        "---\n"
        "agpkg_flow: 1\n"
        "name: child-fm\n"
        "provenance: build::local::test::main\n"
        "harnesses: [codex, dsh]\n"
        "---\n"
        "## Flow\n"
        "1. **check**: `[agent] verify::local::reviewer::main`\n"
        "2. **refreeze**: `[tool] gate::freeze(tests/test_app.py)`\n"
        "3. **boom**: `[agent] build::local::coder::main`\n"
        "## Hooks\n",
        encoding="utf-8",
    )
    parent_fm_md = n_dir / "parent_fm.flow.md"
    parent_fm_md.write_text(
        "---\n"
        "agpkg_flow: 1\n"
        "name: parent-fm\n"
        "provenance: build::local::test::main\n"
        "harnesses: [claude, codex, dsh]\n"
        "---\n"
        "## Flow\n"
        "1. **f0**: `[tool] gate::freeze(src/app.py)`\n"
        "2. **nested**: `[workflow] ./child_fm.flow.md` (harness: codex, fallback: [dsh])\n"
        "## Hooks\n",
        encoding="utf-8",
    )
    manifest_seen_by_dsh: list[dict[str, Any]] = []

    def fm_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        if ctx["step_id"] == "check" and ctx["harness"] == "dsh":
            fm_file = Path(ctx["run_dir"]) / "freeze_manifest.json"
            manifest_seen_by_dsh.append(json.loads(fm_file.read_text(encoding="utf-8")))
            return {"ok": True, "returncode": 0}
        if ctx["step_id"] == "boom" and ctx["harness"] == "codex":
            raise AgpkgError("codex crashed after refreeze")
        return {"ok": True, "returncode": 0}

    fm_res = execute_flow(
        parent_fm_md,
        target_root=repo,
        sandbox="none",
        agpkg_home=agpkg_home,
        step_executor=fm_exec,
    )
    assert fm_res["ok"] is True
    assert manifest_seen_by_dsh
    assert list(manifest_seen_by_dsh[0]["files"]) == ["src/app.py"]

    # 10. P2: Valid unterminated JSONL tail preserved + \u2028 does not split event records
    ev_run = create_run(rec, rec_path, repo, agpkg_home=agpkg_home)
    ev_file = run_dir_for(ev_run.run_id, agpkg_home) / "events.jsonl"
    unterm = json.dumps(
        {"seq": 2, "event_type": "u2028", "detail": "a\u2028b"},
        ensure_ascii=False,
    )
    with ev_file.open("ab") as fh:
        fh.write(unterm.encode("utf-8"))  # valid JSON without trailing \n
    ev3 = append_run_event(ev_run.run_id, "after_unterm", agpkg_home=agpkg_home)
    assert ev3["seq"] == 3
    events_loaded = read_run_events(ev_run.run_id, agpkg_home=agpkg_home)
    assert [e["event_type"] for e in events_loaded] == [
        "run_created",
        "u2028",
        "after_unterm",
    ]
    assert events_loaded[1]["detail"] == "a\u2028b"

    # 11. V4-P0-02 & V4-P1-05: cleanup_workspace refuses symlinks; workspace_cleaned is monotonic
    from agpkg.flow.runtime import _persist_flow_run_state
    from agpkg.workspace import cleanup_workspace

    sym_ws = tmp_path / "sym-ws"
    sym_ws.symlink_to(repo)
    with pytest.raises(RunStateError, match="symlinked workspace"):
        cleanup_workspace(repo, sym_ws, mode="git-worktree", worktree_branch=None)

    _persist_flow_run_state(
        flow_run_id=app_rid,
        agpkg_home=agpkg_home,
        flow_name="apply-meta-check",
        recipe_path="inline://apply-meta-check",
        target_root=repo,
        workspace_dir=app_rdir / "workspace",
        worktree_branch=None,
        harness="claude",
        model_profile="default",
        sandbox="none",
        status=RunStatus.COMPLETED,
        report_path=str(report_file),
        cleaned=False,
    )
    assert load_run_state(app_rid, agpkg_home=agpkg_home).workspace_cleaned is True


def test_v5_dual_execution_mode_model_routing_and_native_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agpkg.flow.schema import AgentStep, parse_flow_ref

    repo = _init_sample_repo(tmp_path, "dual-mode-repo")
    agpkg_home = tmp_path / "agpkg-home"

    # 1. Schema & parser validation for execution_mode + per-step model
    flow_md = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: dual-mode-flow\n"
        "provenance: build::local::test::main\n"
        "harnesses: [claude, codex]\n"
        "execution_mode: native-subagent\n"
        "---\n\n"
        "# dual-mode-flow\n\n"
        "## Flow\n"
        "1. **plan**: `[agent] plan::local::brainstorm::main` "
        "(harness: claude, model: cursor/gpt-6.3-astra@1m)\n"
        "2. **code**: `[agent] build::local::coder::main` "
        "(harness: codex, scope: [src/**])\n"
        "3. `[tool] gate::verify`\n"
    )
    doc = parse_flow_md(flow_md)
    assert doc.execution_mode == "native-subagent"
    assert isinstance(doc.steps[0], AgentStep)
    assert doc.steps[0].model == "cursor/gpt-6.3-astra@1m"
    assert isinstance(doc.steps[1], AgentStep)
    assert doc.steps[1].model is None

    formatted = format_flow_md(doc)
    assert "execution_mode: native-subagent\n" in formatted
    assert "model: cursor/gpt-6.3-astra@1m" in formatted
    assert parse_flow_md(formatted) == doc

    # Default execution_mode="auto" is omitted cleanly from frontmatter for byte-for-byte compat
    auto_doc = parse_flow_md(
        "---\nagpkg_flow: 1\nname: auto-flow\n---\n\n## Flow\n"
        "1. `[agent] build::local::coder::main`\n"
    )
    assert auto_doc.execution_mode == "auto"
    assert "execution_mode:" not in format_flow_md(auto_doc)

    # Reject invalid model names & raw secrets (and disallow model on gates)
    for bad_model in (
        "",
        "   ",
        "bad model",
        "-leading-dash",
        "line\nbreak",
        "sk-ant-api03-SECRETTOKEN123456",
        "ghp_secretvalue123456789",
        "AIzaSyDummyGoogleKey12345",
    ):
        with pytest.raises((ValueError, RecipeValidationError)):
            AgentStep(
                id="bad",
                ref=parse_flow_ref("[agent] build::local::coder::main"),
                model=bad_model,
            )

    with pytest.raises(RecipeValidationError, match="Gate step"):
        parse_flow_md(
            "---\nagpkg_flow: 1\nname: bad-gate\n---\n\n## Flow\n"
            "1. `[tool] gate::verify` (model: cursor/gpt-6.3-astra@1m)\n"
        )

    # 2. plan_flow_run exposes execution_mode, effective_execution_mode, model_override & step model
    plan = plan_flow_run(
        doc,
        target_root=repo,
        model_override="ollama/qwen2.5:32b",
        agpkg_home=agpkg_home,
    )
    assert plan["execution_mode"] == "native-subagent"
    assert plan["effective_execution_mode"] == "native-subagent"
    assert plan["model_override"] == "ollama/qwen2.5:32b"
    assert plan["steps"][0]["model"] == "cursor/gpt-6.3-astra@1m"

    with pytest.raises(RecipeValidationError, match="Invalid model|secret"):
        execute_flow(
            doc,
            target_root=repo,
            model_override="sk-secret-value-should-fail",
            agpkg_home=agpkg_home,
        )

    # 3. execute_flow with step_executor propagates step.model or flow-level model_override
    seen_models: list[tuple[str, str | None]] = []

    def model_probe_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        seen_models.append((str(ctx["step_id"]), ctx.get("model")))
        return {"ok": True, "returncode": 0}

    exec_res = execute_flow(
        doc,
        target_root=repo,
        sandbox="none",
        model_override="claude-sonnet-4-6",
        step_executor=model_probe_exec,
        agpkg_home=agpkg_home,
    )
    assert exec_res["ok"] is True
    assert exec_res["model_override"] == "claude-sonnet-4-6"
    assert seen_models == [
        ("plan", "cursor/gpt-6.3-astra@1m"),
        ("code", "claude-sonnet-4-6"),
    ]
    assert exec_res["steps"][0]["model"] == "cursor/gpt-6.3-astra@1m"
    assert exec_res["steps"][1]["model"] == "claude-sonnet-4-6"

    # 4. Native-subagent fallback returns structured protocol without external CLI/API
    for env_var in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENCODE_API_KEY",
    ):
        monkeypatch.delenv(env_var, raising=False)
    monkeypatch.setattr("agpkg.quickstart.shutil.which", lambda _name, **_kw: None)

    native_res = execute_flow(
        doc,
        target_root=repo,
        task="Implement dual mode",
        model_override="cursor/gemini-4-neon@300k",
        agpkg_home=agpkg_home,
    )
    assert native_res["ok"] is True
    assert native_res["status"] == "NATIVE_SUBAGENT_FALLBACK"
    assert native_res["execution_mode"] == "native-subagent"
    proto = native_res["delegation_protocol"]
    assert proto["protocol"] == "agpkg.native-subagent/v1"
    assert proto["steps"][0]["model"] == "cursor/gpt-6.3-astra@1m"
    assert proto["steps"][1]["model"] == "cursor/gemini-4-neon@300k"
    assert proto["steps"][1]["write_scopes"] == ["src/**"]
    assert proto["steps"][2]["kind"] == "gate"

    # Auto mode also falls back cleanly to NATIVE_SUBAGENT_FALLBACK when no API/CLI is present
    auto_res = execute_flow(
        auto_doc,
        target_root=repo,
        task="Auto fallback check",
        agpkg_home=agpkg_home,
    )
    assert auto_res["ok"] is True
    assert auto_res["status"] == "NATIVE_SUBAGENT_FALLBACK"
    assert auto_res["execution_mode"] == "native-subagent"
    assert auto_res["requested_execution_mode"] == "auto"
    assert auto_res["fallback_reason_zh"]
    assert auto_res["fallback_reason_en"]
