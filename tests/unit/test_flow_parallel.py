"""Unit tests for `[tool] parallel` parsing, static overlap guards, and worktree merge."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.flow.html_compiler import compile_flow_html, decompile_flow_html
from agpkg.flow.parser import format_flow_md, parse_flow_md
from agpkg.flow.runtime import execute_flow
from agpkg.flow.schema import (
    FlowRef,
    ParallelStep,
    _normalize_repo_rel_path,
    _validate_write_scope,
    path_matches_scope,
    scopes_overlap,
)
from agpkg.run_control import cancel_run
from agpkg.runner import load_run_state
from agpkg.schema import RunStatus
from tests.helpers.git import init_git_repo


def _init_parallel_repo(tmp_path: Path, name: str = "par-repo") -> Path:
    repo = tmp_path / name
    init_git_repo(
        repo,
        files={
            "src/a.py": "def fn() -> int:\n    return 1\n",
            "tests/test_a.py": (
                "from src.a import fn\n\ndef test_fn() -> None:\n    assert fn() == 1\n"
            ),
            "frozen.txt": "IMMUTABLE_BASELINE=1\n",
        },
        message="initial commit",
    )
    return repo


def test_parallel_parser_html_roundtrip_and_static_overlap_guard() -> None:
    par_md = """---
agpkg_flow: 1
name: parallel-flow
provenance: build::local::test::main
harnesses: [claude, codex]
---

# parallel-flow

## Flow
1. **fanout**: `[tool] parallel` (concurrency=4, fail_fast=true, when: `diff_changed`):
   - **backend**: `[agent] build::local::coder::main` (harness: codex, scope: [src/**])
   - **tests**: `[agent] verify::local::tester::main` (harness: claude, scope: [tests/**])

## Hooks
"""
    doc = parse_flow_md(par_md)
    assert len(doc.steps) == 1
    par = doc.steps[0]
    assert isinstance(par, ParallelStep)
    assert par.max_concurrency == 4
    assert par.fail_fast is True
    assert par.merge_strategy == "disjoint-patch"
    assert [s.id for s in par.steps] == ["backend", "tests"]

    formatted = format_flow_md(doc)
    assert parse_flow_md(formatted).to_ir_dict() == doc.to_ir_dict()
    assert decompile_flow_html(compile_flow_html(doc)).to_ir_dict() == doc.to_ir_dict()

    # Static overlap helper checks
    assert scopes_overlap(["src/**"], ["src/sub/file.py"]) is True
    assert scopes_overlap(["src/*.py"], ["src/other/*.py"]) is False
    assert scopes_overlap(["src/*.py"], ["src/*.md"]) is False
    assert scopes_overlap(["src/**"], ["tests/**"]) is False

    overlapping_md = """---
agpkg_flow: 1
name: bad-parallel
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=2):
   - **a**: `[agent] build::local::coder::main` (scope: [src/**])
   - **b**: `[agent] build::local::reviewer::main` (scope: [src/app.py])
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="Overlapping write_scopes"):
        parse_flow_md(overlapping_md)


def test_parallel_runtime_merges_disjoint_patches_concurrently(tmp_path: Path) -> None:
    repo = _init_parallel_repo(tmp_path)
    agpkg_home = tmp_path / "agpkg-home"

    par_md = """---
agpkg_flow: 1
name: merge-ok
provenance: build::local::test::main
harnesses: [claude, codex]
---

# merge-ok

## Flow
1. **fanout**: `[tool] parallel` (concurrency=2):
   - **backend**: `[agent] build::local::coder::main` (harness: codex, scope: [src/**])
   - **tests**: `[agent] verify::local::tester::main` (harness: claude, scope: [tests/**])

## Hooks
"""
    barrier = threading.Barrier(2, timeout=5.0)
    seen_worktrees: list[Path] = []
    lock = threading.Lock()

    def executor(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        with lock:
            seen_worktrees.append(ws)
        # Prove true concurrent execution across separate worktrees
        barrier.wait()
        if ctx["step_id"] == "backend":
            assert ctx["harness"] == "codex"
            (ws / "src/a.py").write_text("def fn() -> int:\n    return 42\n", encoding="utf-8")
        elif ctx["step_id"] == "tests":
            assert ctx["harness"] == "claude"
            (ws / "tests/test_a.py").write_text(
                "from src.a import fn\n\ndef test_fn() -> None:\n    assert fn() == 42\n",
                encoding="utf-8",
            )
        return {"ok": True, "returncode": 0}

    result = execute_flow(
        parse_flow_md(par_md),
        target_root=repo,
        harness="claude",
        sandbox="none",
        agpkg_home=agpkg_home,
        keep_workspace=True,
        step_executor=executor,
    )

    assert result["ok"] is True
    assert len(set(seen_worktrees)) == 2
    par_trace = result["steps"][0]
    assert par_trace["kind"] == "parallel"
    assert sorted(par_trace["merged_files"]) == ["src/a.py", "tests/test_a.py"]

    ws_final = Path(result["workspace_dir"])
    assert "return 42" in (ws_final / "src/a.py").read_text(encoding="utf-8")
    assert "fn() == 42" in (ws_final / "tests/test_a.py").read_text(encoding="utf-8")
    branches_dir = agpkg_home / "runs" / result["flow_run_id"] / "branches"
    assert not any(branches_dir.iterdir()) if branches_dir.exists() else True


def test_parallel_gates_fail_closed_on_scope_conflict_tamper_readonly_and_fail_fast(
    tmp_path: Path,
) -> None:
    # Case A: write_scopes violation fails closed with zero shared writes
    repo_a = _init_parallel_repo(tmp_path, "repo-a")
    md_scope_escape = """---
agpkg_flow: 1
name: escape-check
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=2):
   - **src-worker**: `[agent] build::local::coder::main` (scope: [src/**])
   - **test-worker**: `[agent] verify::local::tester::main` (scope: [tests/**])
## Hooks
"""

    def escape_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        if ctx["step_id"] == "src-worker":
            (ws / "src/a.py").write_text("UPDATED = 1\n", encoding="utf-8")
            (ws / "tests/sneaky.py").write_text("SNEAKY = 1\n", encoding="utf-8")
        else:
            (ws / "tests/test_a.py").write_text("CLEAN_TEST = 1\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_a = execute_flow(
        parse_flow_md(md_scope_escape),
        target_root=repo_a,
        sandbox="none",
        agpkg_home=tmp_path / "home-a",
        keep_workspace=True,
        step_executor=escape_exec,
    )
    assert res_a["ok"] is False
    assert res_a["steps"][0]["scope_violations"]
    ws_a = Path(res_a["workspace_dir"])
    assert not (ws_a / "tests/sneaky.py").exists()
    assert "return 1" in (ws_a / "src/a.py").read_text(encoding="utf-8")

    # Case B: pairwise overlapping edits fail closed
    repo_b = _init_parallel_repo(tmp_path, "repo-b")
    md_conflict = """---
agpkg_flow: 1
name: conflict-check
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=2):
   - **w1**: `[agent] build::local::coder::main`
   - **w2**: `[agent] verify::local::reviewer::main`
## Hooks
"""

    def conflict_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        (ws / "src/a.py").write_text(f"BY = '{ctx['step_id']}'\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_b = execute_flow(
        parse_flow_md(md_conflict),
        target_root=repo_b,
        sandbox="none",
        agpkg_home=tmp_path / "home-b",
        keep_workspace=True,
        step_executor=conflict_exec,
    )
    assert res_b["ok"] is False
    assert res_b["steps"][0]["conflict_files"] == ["src/a.py"]

    # Case C: freeze SHA-256 tamper fails closed
    repo_c = _init_parallel_repo(tmp_path, "repo-c")
    md_freeze = """---
agpkg_flow: 1
name: freeze-check
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. `[tool] gate::freeze(frozen.txt)`
2. **fanout**: `[tool] parallel` (concurrency=2):
   - **t1**: `[agent] build::local::coder::main`
   - **t2**: `[agent] verify::local::reviewer::main`
## Hooks
"""

    def tamper_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        if ctx["step_id"] == "t1":
            (ws / "frozen.txt").write_text("TAMPERED!\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_c = execute_flow(
        parse_flow_md(md_freeze),
        target_root=repo_c,
        sandbox="none",
        agpkg_home=tmp_path / "home-c",
        keep_workspace=True,
        step_executor=tamper_exec,
    )
    assert res_c["ok"] is False
    assert res_c["steps"][1]["tamper_violations"][0]["tampered"] == ["frozen.txt"]

    # Case D: readonly-only rejects any writes
    repo_d = _init_parallel_repo(tmp_path, "repo-d")
    md_ro = """---
agpkg_flow: 1
name: ro-check
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=2, merge=readonly-only):
   - **r1**: `[agent] build::local::coder::main`
   - **r2**: `[agent] verify::local::reviewer::main`
## Hooks
"""

    def ro_write_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        if ctx["step_id"] == "r1":
            (Path(ctx["workspace_dir"]) / "src/a.py").write_text("MUTATED\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_d = execute_flow(
        parse_flow_md(md_ro),
        target_root=repo_d,
        sandbox="none",
        agpkg_home=tmp_path / "home-d",
        step_executor=ro_write_exec,
    )
    assert res_d["ok"] is False
    assert res_d["steps"][0]["scope_violations"][0]["reason"] == "readonly-only forbids writes"

    # Case E: fail_fast cancels/skips queued branches when earlier branch fails
    repo_e = _init_parallel_repo(tmp_path, "repo-e")
    md_ff = """---
agpkg_flow: 1
name: ff-check
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=1, fail_fast=true):
   - **first**: `[agent] build::local::coder::main`
   - **second**: `[agent] verify::local::reviewer::main`
## Hooks
"""
    ran_ids: list[str] = []

    def ff_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ran_ids.append(ctx["step_id"])
        return {"ok": False, "returncode": 1}

    res_e = execute_flow(
        parse_flow_md(md_ff),
        target_root=repo_e,
        sandbox="none",
        agpkg_home=tmp_path / "home-e",
        step_executor=ff_exec,
    )
    assert res_e["ok"] is False
    assert ran_ids == ["first"]
    assert res_e["steps"][0]["branches"][1].get("skipped_fail_fast") is True


def test_parallel_anchored_scopes_leading_when_and_nested_rejection() -> None:
    # 1. P1-4: Anchored repo-relative matcher & consistent static overlap checks
    assert path_matches_scope(".src/a", "src/**") is False
    assert path_matches_scope(".github/ci.yml", ".github/**") is True
    assert path_matches_scope("docs/README.md", "README.md") is False
    assert path_matches_scope("src/x.py", "src/**/*.py") is True
    assert path_matches_scope("src/a/b/x.py", "src/**/*.py") is True
    assert scopes_overlap("README.md", "docs/**") is False
    assert scopes_overlap("src/**", ".src/**") is False
    assert scopes_overlap("src/**/*.py", "src/sub/*.py") is True

    # 2. P1-5: Leading `when` attribute in parallel header must not swallow following params
    leading_when_md = """---
agpkg_flow: 1
name: leading-when-parallel
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (when: always, concurrency=1, merge=readonly-only):
   - **r1**: `[agent] build::local::coder::main`
## Hooks
"""
    doc = parse_flow_md(leading_when_md)
    par = doc.steps[0]
    assert isinstance(par, ParallelStep)
    assert par.max_concurrency == 1
    assert par.merge_strategy == "readonly-only"
    assert par.when is not None and par.when.raw == "always"

    # 3. P2-5: Nested parallel steps fail validation cleanly (never AssertionError at runtime)
    nested_par_md = """---
agpkg_flow: 1
name: nested-par-bad
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **outer**: `[tool] parallel` (concurrency=2):
   - **inner**: `[tool] parallel` (concurrency=1):
      - **leaf**: `[agent] build::local::coder::main`
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="Nested parallel step"):
        parse_flow_md(nested_par_md)


def test_parallel_immutable_freeze_hooks_stale_verdicts_and_merge_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. P1-6: Branch-local gate::freeze cannot overwrite inherited parent freeze manifest
    repo_f = _init_parallel_repo(tmp_path, "repo-immutable-freeze")
    md_freeze = """---
agpkg_flow: 1
name: immutable-freeze
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. `[tool] gate::freeze(frozen.txt)`
2. **fanout**: `[tool] parallel` (concurrency=2):
   - **b1**: `[tool] gate::freeze(src/a.py)`
   - **b2**: `[agent] build::local::coder::main`
## Hooks
"""

    def tamper_with_local_freeze(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        (Path(ctx["workspace_dir"]) / "frozen.txt").write_text("BYPASSED\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_f = execute_flow(
        parse_flow_md(md_freeze),
        target_root=repo_f,
        sandbox="none",
        agpkg_home=tmp_path / "home-f",
        step_executor=tamper_with_local_freeze,
    )
    assert res_f["ok"] is False
    assert res_f["steps"][1]["tamper_violations"][0]["tampered"] == ["frozen.txt"]

    # 2. P1-7: Parallel merge runs after_step/on_diff_changed hooks and clears stale verdict
    repo_h = _init_parallel_repo(tmp_path, "repo-hooks")
    md_hooks = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: par-hooks\n"
        "provenance: build::local::test::main\n"
        "harnesses: [claude]\n"
        "---\n"
        "## Flow\n"
        "1. **seed**: `[agent] build::local::coder::main`\n"
        "2. **fanout**: `[tool] parallel` (concurrency=2):\n"
        "   - **b1**: `[agent] build::local::worker::main` (scope: [src/**])\n"
        "3. **post**: `[agent] verify::local::reviewer::main` (when: all tests pass)\n"
        "## Hooks\n"
        "- **hk-diff** `[tool] hook` (on: on_diff_changed, when: diff_changed): "
        "run `[agent] verify::local::audit::main`\n"
    )
    calls: list[str] = []

    def hook_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        calls.append(ctx["step_id"])
        ws = Path(ctx["workspace_dir"])
        if ctx["step_id"] == "seed":
            return {"ok": True, "returncode": 0, "tests_passed": True}
        if ctx["step_id"] == "b1":
            (ws / "src/a.py").write_text("def fn() -> int:\n    return 99\n", encoding="utf-8")
            (ws / "tests/test_a.py").write_text(
                "def test_fail_after_merge() -> None:\n    assert False\n", encoding="utf-8"
            )
            return {"ok": True, "returncode": 0}
        return {"ok": True, "returncode": 0}

    # Allow test_a.py via scope in b1 by updating scope in flow cleanly
    md_hooks_scoped = md_hooks.replace("scope: [src/**]", "scope: [src/**, tests/**]")
    res_h = execute_flow(
        parse_flow_md(md_hooks_scoped),
        target_root=repo_h,
        sandbox="none",
        agpkg_home=tmp_path / "home-h",
        step_executor=hook_exec,
    )
    assert res_h["ok"] is True
    assert any(
        h["step_id"] == "fanout" and h["on"] == "on_diff_changed"
        for h in res_h["hook_events"]
    )
    assert "post" not in calls, "Stale tests_passed=True must be invalidated after parallel merge"

    # 3. P1-8: Merge checkpoint failure rolls workspace back cleanly to parent_head
    repo_rb = _init_parallel_repo(tmp_path, "repo-merge-rb")
    md_rb = """---
agpkg_flow: 1
name: merge-rb
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=1):
   - **b1**: `[agent] build::local::worker::main` (scope: [src/**])
## Hooks
"""
    import agpkg.flow.runtime as runtime_mod

    orig_cp = runtime_mod._create_git_checkpoint

    def failing_parallel_cp(ws: Path, label: str) -> str:
        if label.startswith("parallel:"):
            raise AgpkgError("checkpoint failure simulated")
        return orig_cp(ws, label)

    monkeypatch.setattr(runtime_mod, "_create_git_checkpoint", failing_parallel_cp)

    def write_src_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        (Path(ctx["workspace_dir"]) / "src/new_mod.py").write_text("X = 1\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    ws_snap = tmp_path / "home-rb"
    res_rb = execute_flow(
        parse_flow_md(md_rb),
        target_root=repo_rb,
        sandbox="none",
        agpkg_home=ws_snap,
        keep_workspace=True,
        step_executor=write_src_exec,
    )
    assert res_rb["ok"] is False
    assert not (Path(res_rb["workspace_dir"]) / "src/new_mod.py").exists()


def test_scope_whitespace_backslash_char_classes_and_parser_trailing_when() -> None:
    # 1. Legitimate leading/trailing whitespace & literal POSIX backslash preserved
    assert _validate_write_scope(" spaced .py") == " spaced .py"
    assert _validate_write_scope("src\\mod.py") == "src\\mod.py"
    assert _normalize_repo_rel_path(" spaced .py") == (" spaced .py", (" spaced .py",))
    assert path_matches_scope(" spaced .py", " spaced .py") is True
    assert path_matches_scope("spaced.py", " spaced .py") is False
    assert path_matches_scope("src\\mod.py", "src\\mod.py") is True
    assert path_matches_scope("src/mod.py", "src\\mod.py") is False
    with pytest.raises(ValueError, match="must not be empty"):
        _validate_write_scope("   ")

    # 2. Exact single-segment [...] character-class intersection
    assert scopes_overlap(["src/[ab]*.py"], ["src/[cd]*.py"]) is False
    assert scopes_overlap(["src/[a-c]?.py"], ["src/[b-d]?.py"]) is True
    assert scopes_overlap(["src/[!a]*.py"], ["src/a*.py"]) is False
    assert scopes_overlap(["src/[^a].py"], ["src/^.py"]) is True
    assert scopes_overlap(["src/[z-a].py"], ["src/*.py"]) is False

    # 3. Trailing (when: ...) cannot silently swallow parallel/loop parameters
    bad_parallel = """---
agpkg_flow: 1
name: bad-when
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **p1**: `[tool] parallel` (concurrency=1) (when: always, merge=readonly-only):
   - **b1**: `[agent] build::local::coder::main`
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="bundle extra parameters"):
        parse_flow_md(bad_parallel)

    good_parallel = bad_parallel.replace(
        "(concurrency=1) (when: always, merge=readonly-only)",
        "(concurrency=1, merge=readonly-only) (when: always)",
    )
    parsed_good = parse_flow_md(good_parallel)
    assert isinstance(parsed_good.steps[0], ParallelStep)
    assert parsed_good.steps[0].merge_strategy == "readonly-only"


def test_parallel_branch_freeze_tamper_after_step_stale_verify_and_fail_fast_cancel(
    tmp_path: Path,
) -> None:
    # 1. Codex v2 gap #1: same-branch [tool] gate::freeze replacement + tamper caught
    repo_f = _init_parallel_repo(tmp_path, "repo-branch-freeze")
    md_freeze_branch = """---
agpkg_flow: 1
name: branch-freeze-tamper
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **parent-freeze**: `[tool] gate::freeze(frozen.txt)`
2. **par**: `[tool] parallel` (concurrency=1):
   - **b1**: `[tool] gate::freeze(src/a.py)` -> `[agent] build::local::coder::main`
## Hooks
"""
    doc_fb = parse_flow_md(md_freeze_branch)

    def tamper_after_freeze(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        (ws / "frozen.txt").write_text("TAMPERED_IN_BRANCH=1\n", encoding="utf-8")
        (ws / "src/a.py").write_text("def fn() -> int:\n    return 999\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_fb = execute_flow(
        doc_fb,
        target_root=repo_f,
        sandbox="none",
        agpkg_home=tmp_path / "home-fb",
        keep_workspace=True,
        step_executor=tamper_after_freeze,
    )
    assert res_fb["ok"] is False
    par_fb = res_fb["steps"][1]
    assert par_fb["tamper_violations"]
    tampered_paths = set(par_fb["tamper_violations"][0]["tampered"])
    assert "frozen.txt" in tampered_paths
    assert "src/a.py" in tampered_paths
    assert (Path(res_fb["workspace_dir"]) / "frozen.txt").read_text(
        encoding="utf-8"
    ) == "IMMUTABLE_BASELINE=1\n"

    # 2. Codex v2 gap #2: after_step hooks do not observe stale verify_passed/verify_failed
    repo_v = _init_parallel_repo(tmp_path, "repo-stale-verify")
    md_verify_hooks = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: parallel-stale-verify\n"
        "provenance: build::local::test::main\n"
        "harnesses: [claude]\n"
        "---\n"
        "## Flow\n"
        "1. **vgate**: `[tool] gate::verify`\n"
        "2. **fanout**: `[tool] parallel` (concurrency=1):\n"
        "   - **b1**: `[agent] build::local::coder::main` (scope: [src/**])\n"
        "## Hooks\n"
        "- **pv** `[tool] hook` (on: `after_step`, when: `verify_passed`): "
        "run `[agent] optimize::local::cleaner::main`\n"
    )
    hook_calls: list[str] = []

    def verify_hook_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        hook_calls.append(ctx["step_id"])
        ws = Path(ctx["workspace_dir"])
        if ctx["step_id"] == "b1":
            (ws / "src/a.py").write_text("def fn() -> int:\n    return 42\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_v = execute_flow(
        parse_flow_md(md_verify_hooks),
        target_root=repo_v,
        sandbox="none",
        agpkg_home=tmp_path / "home-v",
        step_executor=verify_hook_exec,
    )
    assert res_v["ok"] is True
    assert not any(
        ev["step_id"] == "fanout" and ev["on"] == "after_step"
        for ev in res_v["hook_events"]
    )
    assert any(
        ev["step_id"] == "vgate" and ev["on"] == "after_step"
        for ev in res_v["hook_events"]
    )

    # Also verify _invalidate_test_cache resets both verify_passed and verify_failed
    from agpkg.flow.runtime import _FlowExecState, _invalidate_test_cache

    repo_vf = _init_parallel_repo(tmp_path, "repo-stale-verify-fail")
    dummy_state = _FlowExecState(
        flow_run_id="r1",
        run_dir=tmp_path,
        workspace_dir=repo_vf,
        target_root=repo_vf,
        agpkg_home=tmp_path / "home-vf",
        recipes_dir=None,
        task="",
        harness="claude",
        model_profile="balanced",
        requested_sandbox="none",
        effective_sandbox="none",
        auto_env=False,
        timeout_s=60.0,
        max_depth=5,
        base_root=None,
        step_executor=None,
        judge_fn=None,
        baseline_commit="HEAD",
        last_safe_checkpoint="HEAD",
        verify_passed=True,
        verify_failed=True,
    )
    _invalidate_test_cache(dummy_state)
    assert dummy_state.verify_passed is False
    assert dummy_state.verify_failed is False

    repo_vf_res_check = repo_vf
    md_vf_simple = """---
agpkg_flow: 1
name: parallel-stale-vf
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=2, fail_fast=true):
   - **b_fail**: `[agent] build::local::coder::main` (scope: [src/**])
   - **b_slow**: `[agent] verify::local::tester::main` (scope: [tests/**])
## Hooks
"""
    started_branches = threading.Event()

    def fail_fast_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        if ctx["step_id"] == "b_fail":
            return {"ok": False, "returncode": 1}
        started_branches.wait(timeout=0.05)
        return {"ok": True, "returncode": 0}

    res_ff = execute_flow(
        parse_flow_md(md_vf_simple),
        target_root=repo_vf_res_check,
        sandbox="none",
        agpkg_home=tmp_path / "home-ff",
        step_executor=fail_fast_exec,
    )
    assert res_ff["ok"] is False
    assert (
        subprocess.run(
            ["git", "-C", str(repo_vf_res_check), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        == ""
    )
    assert load_run_state(res_ff["flow_run_id"], agpkg_home=tmp_path / "home-ff").status == (
        RunStatus.FAILED
    )

    # 3. Live cancel inside a parallel branch blocks merge into parent workspace
    md_par_cancel = """---
agpkg_flow: 1
name: parallel-cancel-before-merge
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **fanout**: `[tool] parallel` (concurrency=1):
   - **b1**: `[agent] build::local::coder::main` (scope: [src/**])
## Hooks
"""
    home_pc = tmp_path / "home-pc"

    def par_cancel_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        ws = Path(ctx["workspace_dir"])
        (ws / "src/a.py").write_text("def fn() -> int:\n    return 777\n", encoding="utf-8")
        cancel_run(ctx["flow_run_id"], agpkg_home=home_pc)
        return {"ok": True, "returncode": 0}

    res_pc = execute_flow(
        parse_flow_md(md_par_cancel),
        target_root=repo_vf,
        sandbox="none",
        agpkg_home=home_pc,
        keep_workspace=True,
        step_executor=par_cancel_exec,
    )
    assert res_pc["ok"] is False
    assert res_pc["status"] == "CANCELLED"
    assert "return 1" in (Path(res_pc["workspace_dir"]) / "src/a.py").read_text(encoding="utf-8")


def test_v3_loop_descendant_scopes_worktree_binding_malformed_parallel_and_scope_roundtrip(
    tmp_path: Path,
) -> None:
    import json
    import re
    import shutil

    from agpkg.errors import RunStateError
    from agpkg.run_control import _validate_cleanup_workspace
    from agpkg.workspace import cleanup_workspace

    # 1. P2: Malformed `[tool] parallel: merge=readonly-only` rejected instead of silent fallback
    bad_colon_par = """---
agpkg_flow: 1
name: bad-colon-par
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **p1**: `[tool] parallel`: merge=readonly-only
   - **b1**: `[agent] build::local::coder::main`
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="Malformed parallel header"):
        parse_flow_md(bad_colon_par)

    # 2. P2: Reversible escaped scope list preserves leading/trailing whitespace, commas & backslash
    special_scopes = [" spaced .py", "a,b.py", "src\\mod.py", "src/[ab]*.py"]
    md_special = format_flow_md(
        parse_flow_md(
            "---\n"
            "agpkg_flow: 1\n"
            "name: scope-rt\n"
            "provenance: build::local::test::main\n"
            "harnesses: [claude]\n"
            "---\n"
            "## Flow\n"
            "1. **s1**: `[agent] build::local::coder::main`\n"
            "## Hooks\n"
        ).model_copy(
            update={
                "steps": [
                    parse_flow_md(
                        "---\n"
                        "agpkg_flow: 1\n"
                        "name: scope-rt\n"
                        "provenance: build::local::test::main\n"
                        "harnesses: [claude]\n"
                        "---\n"
                        "## Flow\n"
                        "1. **s1**: `[agent] build::local::coder::main`\n"
                        "## Hooks\n"
                    )
                    .steps[0]
                    .model_copy(update={"write_scopes": special_scopes})
                ]
            }
        )
    )
    reparsed = parse_flow_md(md_special)
    assert reparsed.steps[0].write_scopes == special_scopes  # type: ignore[union-attr]

    node = shutil.which("node")
    if node:
        html_out = compile_flow_html(reparsed)
        m = re.search(r"</script>\s*<script>\s*(.*?)\s*</script>", html_out, re.DOTALL)
        assert m is not None
        js_src = m.group(1)
        scope_js_m = re.search(
            r"(function hasUnbalancedBracketsJS.*?function parseScopeListJS.*?\n  \})",
            js_src,
            re.DOTALL,
        )
        assert scope_js_m is not None
        js_script = tmp_path / "scope_rt.js"
        js_script.write_text(
            scope_js_m.group(1)
            + f"\nconst orig = {json.dumps(special_scopes)};"
            + "\nconst encoded = formatScopeListJS(orig);"
            + "\nprocess.stdout.write(JSON.stringify(parseScopeListJS(encoded)));\n",
            encoding="utf-8",
        )
        assert json.loads(subprocess.check_output([node, str(js_script)], text=True)) == (
            special_scopes
        )

    # 3. P1: Loop branch inside Parallel enforces descendant write_scopes statically & at runtime
    overlap_loop_md = """---
agpkg_flow: 1
name: loop-par-overlap
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **par**: `[tool] parallel` (concurrency=2):
   - **loop-b**: `[tool] loop` (max=1, until: `tests_passed`):
     - **inner**: `[agent] build::local::coder::main` (scope: [src/**])
   - **other-b**: `[agent] verify::local::tester::main` (scope: [src/a.py])
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="Overlapping write_scopes"):
        parse_flow_md(overlap_loop_md)

    mixed_loop_md = """---
agpkg_flow: 1
name: loop-par-mixed
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **par**: `[tool] parallel` (concurrency=1):
   - **loop-b**: `[tool] loop` (max=1, until: `tests_passed`):
     - **s1**: `[agent] build::local::coder::main` (scope: [src/**])
     - **s2**: `[agent] optimize::local::cleaner::main`
## Hooks
"""
    with pytest.raises(RecipeValidationError, match="mix scoped"):
        parse_flow_md(mixed_loop_md)

    repo_loop = _init_parallel_repo(tmp_path, "repo-loop-scope")
    loop_scope_md = """---
agpkg_flow: 1
name: loop-par-enforce
provenance: build::local::test::main
harnesses: [claude]
---
## Flow
1. **par**: `[tool] parallel` (concurrency=1):
   - **loop-b**: `[tool] loop` (max=1, until: `always`):
     - **inner**: `[agent] build::local::coder::main` (scope: [src/**])
## Hooks
"""
    res_ls = execute_flow(
        parse_flow_md(loop_scope_md),
        target_root=repo_loop,
        sandbox="none",
        agpkg_home=tmp_path / "home-ls",
        step_executor=lambda ref, ctx: (
            (Path(ctx["workspace_dir"]) / "tests/test_a.py").write_text("# oob\n", "utf-8")
            and None
        )
        or {"ok": True, "returncode": 0},
    )
    assert res_ls["ok"] is False
    assert res_ls["steps"][0]["scope_violations"]

    # 4. P1: Run-bound branch enforcement & worktree_list holder check on cleanup
    run_dir_w = tmp_path / "runs" / "run-owned-1"
    ws_w = run_dir_w / "workspace"
    ws_w.mkdir(parents=True)
    with pytest.raises(RunStateError, match="unmanaged worktree_branch"):
        _validate_cleanup_workspace(
            run_dir_w,
            str(ws_w),
            target_repo_raw=str(repo_loop),
            mode_raw="git-worktree",
            worktree_branch="agpkg-run/other-run-999",
            run_id="run-owned-1",
        )

    # Active second worktree holding agpkg-run/shared prevents branch deletion
    other_wt = tmp_path / "other-holder-wt"
    subprocess.run(
        ["git", "-C", str(repo_loop), "worktree", "add", "-b", "agpkg-run/shared", str(other_wt)],
        check=True,
        capture_output=True,
    )
    cleanup_workspace(
        target_repo=repo_loop,
        workspace_dir=ws_w,
        mode="git-worktree",
        worktree_branch="agpkg-run/shared",
    )
    br_list = subprocess.check_output(
        ["git", "-C", str(repo_loop), "branch", "--list", "agpkg-run/shared"], text=True
    )
    assert "agpkg-run/shared" in br_list


def test_dag_after_parallel_waves_cycles_scopes_and_runtime_merge(tmp_path: Path) -> None:
    import threading

    from agpkg.flow.parser import format_flow_md, load_flow_md
    from agpkg.flow.runtime import plan_flow_run
    from agpkg.flow.schema import FlowValidationError, compute_dag_waves

    repo_root = Path(__file__).resolve().parents[2]
    builtin_dag = load_flow_md(repo_root / "flows" / "research-parallel.flow.md")
    assert builtin_dag.name == "research-parallel"
    waves = compute_dag_waves(builtin_dag.steps)
    assert [[s.id for s in w] for w in waves] == [
        ["coder", "verifier", "reviewer"],
        ["final_gate"],
    ]
    assert builtin_dag.main_entry and builtin_dag.main_exit

    # Custom main_entry/main_exit + after: on multiple step kinds roundtrips cleanly
    dag_md = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: dag-demo\n"
        "provenance: flow::local::dag-demo::main\n"
        "harnesses: [claude, codex]\n"
        'main_entry: "Planner dispatches branches"\n'
        'main_exit: "Synthesizer merges outputs"\n'
        "---\n\n"
        "# dag-demo\n\n"
        "## Flow\n"
        "1. **plan**: `[agent] plan::local::brainstorm::main`\n"
        "2. **b1**: `[agent] build::local::coder::main` "
        "(after: [plan], scope: [src/**])\n"
        "3. **b2**: `[agent] verify::local::verifier::main` "
        "(after: [plan], scope: [tests/**])\n"
        "4. **join**: `[tool] gate::verify` (after: [b1, b2])\n"
    )
    dag_doc = parse_flow_md(dag_md)
    assert dag_doc.main_entry == "Planner dispatches branches"
    assert dag_doc.main_exit == "Synthesizer merges outputs"
    rt_md = format_flow_md(dag_doc)
    assert parse_flow_md(rt_md) == dag_doc

    # Reject cycles, self-dependency, unknown sibling, and overlapping wave write_scopes
    for bad_md, pat in (
        (
            "---\nagpkg_flow: 1\nname: cyc\n---\n\n## Flow\n"
            "1. **a**: `[agent] build::local::coder::main` (after: [b])\n"
            "2. **b**: `[agent] verify::local::verifier::main` (after: [a])\n",
            "Cycle",
        ),
        (
            "---\nagpkg_flow: 1\nname: selfdep\n---\n\n## Flow\n"
            "1. **a**: `[agent] build::local::coder::main` (after: [a])\n",
            "itself",
        ),
        (
            "---\nagpkg_flow: 1\nname: unk\n---\n\n## Flow\n"
            "1. **a**: `[agent] build::local::coder::main` (after: [ghost])\n",
            "unknown sibling",
        ),
        (
            "---\nagpkg_flow: 1\nname: ovl\n---\n\n## Flow\n"
            "1. **a**: `[agent] build::local::coder::main` (scope: [src/**])\n"
            "2. **b**: `[agent] build::local::coder::main` (scope: [src/a.py])\n"
            "3. **c**: `[tool] gate::verify` (after: [a, b])\n",
            "Overlapping write_scopes",
        ),
    ):
        with pytest.raises(FlowValidationError, match=pat):
            parse_flow_md(bad_md)

    # True concurrent execution of topological DAG wave + disjoint merge + downstream join gate
    repo_dag = _init_parallel_repo(tmp_path, "repo-dag-waves")
    plan = plan_flow_run(dag_doc, target_root=repo_dag, agpkg_home=tmp_path / "home-dag")
    assert plan["waves"] == [["plan"], ["b1", "b2"], ["join"]]
    assert plan["main_entry"] == "Planner dispatches branches"
    assert plan["main_exit"] == "Synthesizer merges outputs"

    barrier = threading.Barrier(2, timeout=5.0)
    seen_order: list[str] = []
    seen_handoff: list[str] = []

    def dag_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        sid = str(ctx["step_id"])
        ws = Path(ctx["workspace_dir"])
        seen_order.append(sid)
        if sid in ("b1", "b2"):
            barrier.wait()  # Proves b1 and b2 run truly in parallel across isolated worktrees
        if sid == "b1":
            (ws / "src" / "a.py").write_text("def fn() -> int:\n    return 42\n", encoding="utf-8")
            return {"ok": True, "returncode": 0, "stdout": "b1 updated src/a.py"}
        if sid == "b2":
            (ws / "tests" / "test_a.py").write_text(
                "from src.a import fn\n\ndef test_a() -> None:\n    assert fn() == 42\n",
                encoding="utf-8",
            )
            return {"ok": True, "returncode": 0, "stdout": "b2 updated tests/test_a.py"}
        if sid == "join":
            seen_handoff.append(str(ctx.get("handoff") or ""))
        return {"ok": True, "returncode": 0}

    res_dag = execute_flow(
        dag_doc,
        target_root=repo_dag,
        sandbox="none",
        agpkg_home=tmp_path / "home-dag",
        step_executor=dag_exec,
    )
    assert res_dag["ok"] is True
    assert res_dag["main_entry"] == "Planner dispatches branches"
    assert res_dag["main_exit"] == "Synthesizer merges outputs"
    assert res_dag["waves"] == [["plan"], ["b1", "b2"], ["join"]]
    assert seen_order[0] == "plan"
    assert set(seen_order[1:3]) == {"b1", "b2"}
    assert "b1 updated src/a.py" in Path(res_dag["report_path"]).read_text(encoding="utf-8")
    assert "return 42" in Path(res_dag["diff_path"]).read_text(encoding="utf-8")

    # Fail-closed write_scope violation in parallel DAG wave rolls back cleanly
    def bad_scope_exec(ref: FlowRef, ctx: dict[str, Any]) -> dict[str, Any]:
        sid = str(ctx["step_id"])
        ws = Path(ctx["workspace_dir"])
        if sid == "b1":
            (ws / "tests" / "test_a.py").write_text("assert False\n", encoding="utf-8")
        return {"ok": True, "returncode": 0}

    res_bad = execute_flow(
        dag_doc,
        target_root=repo_dag,
        sandbox="none",
        agpkg_home=tmp_path / "home-dag-bad",
        step_executor=bad_scope_exec,
    )
    assert res_bad["ok"] is False
    assert "write_scopes" in (res_bad.get("halt_reason") or "")


def test_builtin_nanolize_rba_and_optimize_flows_dag_and_entry_exit(tmp_path: Path) -> None:
    from agpkg.flow.parser import format_flow_md, load_flow_md
    from agpkg.flow.runtime import plan_flow_run
    from agpkg.flow.schema import DEFAULT_MAIN_ENTRY, DEFAULT_MAIN_EXIT, compute_dag_waves

    repo_root = Path(__file__).resolve().parents[2]
    fake_target = _init_parallel_repo(tmp_path, "repo-builtin-check")
    agpkg_home = tmp_path / "home-builtin-check"

    # 1. nanolize-simplify
    nano = load_flow_md(repo_root / "flows" / "nanolize-simplify.flow.md")
    assert nano.name == "nanolize-simplify"
    assert nano.harnesses == ["dsh", "claude", "codex", "agy"]
    assert nano.main_entry != DEFAULT_MAIN_ENTRY and nano.main_exit != DEFAULT_MAIN_EXIT
    assert [[s.id for s in w] for w in compute_dag_waves(nano.steps)] == [
        ["freeze_tests"],
        ["nanolize_run"],
        ["verify_audit"],
        ["final_gate"],
    ]
    assert nano.steps[1].ref.canonical == "[workflow] optimize::nvlabs::nanolize::main"
    assert nano.steps[2].ref.canonical == "[agent] verify::local::verifier::main"
    assert parse_flow_md(format_flow_md(nano, canonical_refs=True)) == nano
    nano_plan = plan_flow_run(nano, target_root=fake_target, agpkg_home=agpkg_home)
    assert nano_plan["waves"] == [
        ["freeze_tests"],
        ["nanolize_run"],
        ["verify_audit"],
        ["final_gate"],
    ]
    assert nano_plan["main_entry"] == nano.main_entry
    assert nano_plan["main_exit"] == nano.main_exit

    # 2. rba-accelerate
    rba = load_flow_md(repo_root / "flows" / "rba-accelerate.flow.md")
    assert rba.name == "rba-accelerate"
    assert rba.harnesses == ["dsh", "claude", "codex", "agy"]
    assert rba.main_entry != DEFAULT_MAIN_ENTRY and rba.main_exit != DEFAULT_MAIN_EXIT
    assert rba.steps[0].ref.gate_args == ["bench/**", "numerics/**", "tests/**"]
    assert [[s.id for s in w] for w in compute_dag_waves(rba.steps)] == [
        ["freeze_bench"],
        ["rba_opt"],
        ["verify_audit"],
        ["final_gate"],
    ]
    assert rba.steps[1].ref.canonical == "[workflow] optimize::dagroup-pku::researchboost::main"
    assert parse_flow_md(format_flow_md(rba, canonical_refs=True)) == rba
    rba_plan = plan_flow_run(rba, target_root=fake_target, agpkg_home=agpkg_home)
    assert rba_plan["waves"] == [["freeze_bench"], ["rba_opt"], ["verify_audit"], ["final_gate"]]
    assert rba_plan["main_entry"] == rba.main_entry
    assert rba_plan["main_exit"] == rba.main_exit

    # 3. optimize-and-simplify has customized main_entry / main_exit while preserving loop & hook
    opt = load_flow_md(repo_root / "flows" / "optimize-and-simplify.flow.md")
    assert opt.main_entry != DEFAULT_MAIN_ENTRY and opt.main_exit != DEFAULT_MAIN_EXIT
    assert len(opt.steps) == 2 and len(opt.hooks) == 1
    assert parse_flow_md(format_flow_md(opt, canonical_refs=True)) == opt
