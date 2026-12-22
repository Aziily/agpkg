"""Unit tests for Schema v1.1, 4-level coordinates, lineage management, and derivative drift."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agpkg.errors import RecipeValidationError
from agpkg.lineage import (
    check_derivative_drift,
    derive_recipe,
    get_lineage_tree,
    list_registry,
    resolve_coord,
)
from agpkg.schema import (
    AgentCoord,
    AgentMeta,
    LineageSpec,
    McpServerSpec,
    Recipe,
    RunState,
    load_recipe,
    parse_agent_coord,
    parse_agent_ref,
    resolve_recipe_path,
)
from tests.helpers.env import REPO_ROOT

RBA_SHA = "f55512babed53dbe80f81c76eebcbf94b439b44a"
NEW_SHA = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
ALT_SHA = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _write_base_rba(recipes_root: Path, *, upstream_ref: str = RBA_SHA) -> Path:
    rba_dir = recipes_root / "researchboost"
    rba_dir.mkdir(parents=True, exist_ok=True)
    toml_path = rba_dir / "agpkg.toml"
    toml_path.write_text(
        f'schema_version = "1.1"\n[agent]\nname = "researchboost"\ndescription = "RBA"\n'
        f'upstream_repo = "https://github.com/DAGroup-PKU/ResearchBoost-Agent"\n'
        f'upstream_ref = "{upstream_ref}"\n[lineage]\nkind = "optimize"\nsource = "dagroup-pku"\n'
        'branch = "main"\n[isolation]\nworkspace_mode = "git-worktree"\nsandbox = "native"\n'
        'readonly_paths = ["targets"]\nhidden_paths = ["prep"]\n'
        '[fidelity]\nhash_protected_globs = ["bench/**"]\n'
        'verify_command = "python bench/bench.py"\n'
        '[[mcp]]\nname = "rba_helper"\ncommand = "python"\nargs = ["-m", "rba.mcp"]\n'
        '[[roles]]\nid = "optimizer"\nphase = 2\nprompt_source = "upstream://tasks/dmd2/GOAL.md"\n'
        'readonly_paths = ["bench"]\nhidden_paths = ["formulation"]\n'
        'skill_sources = ["upstream://skills/m/SKILL.md"]\n',
        encoding="utf-8",
    )
    return toml_path


def test_schema_v11_harnesses_ssh_pinning_mcp_names_and_lineage_spec() -> None:
    st = RunState(
        run_id="r1",
        agent_name="rba",
        recipe_path="/tmp/a.toml",
        harness=["claude", "agy", "codex", "dsh"],
        target_repo="/tmp/r",
        workspace_dir="/tmp/w",
        workspace_mode="git-worktree",
        audit_log_path="/tmp/a.jsonl",
    )
    assert st.harness == ["claude", "agy", "codex", "dsh"]
    custom_st = RunState(
        run_id="r1-custom",
        agent_name="rba",
        recipe_path="/tmp/a.toml",
        harness=["my-custom-cli"],
        target_repo="/tmp/r",
        workspace_dir="/tmp/w",
        workspace_mode="git-worktree",
        audit_log_path="/tmp/a.jsonl",
    )
    assert custom_st.harness == ["my-custom-cli"]
    with pytest.raises(ValidationError):
        RunState(
            run_id="r2",
            agent_name="rba",
            recipe_path="/tmp/a.toml",
            harness=["bad harness!"],  # type: ignore[list-item]
            target_repo="/tmp/r",
            workspace_dir="/tmp/w",
            workspace_mode="git-worktree",
            audit_log_path="/tmp/a.jsonl",
        )

    for url in ("ssh://git@github.com/o/r.git", "git://github.com/o/r.git"):
        assert (
            AgentMeta(
                name="s", description="d", upstream_repo=url, upstream_ref=RBA_SHA
            ).upstream_ref
            == RBA_SHA
        )
        with pytest.raises(ValidationError, match="40-char commit SHA"):
            AgentMeta(name="s", description="d", upstream_repo=url, upstream_ref="main")


def test_mcp_server_name_and_lineage_spec_validation() -> None:
    for good in ("nanolize", "serena_mcp", "mcp-1"):
        assert McpServerSpec(name=good, command="s").name == good
    for bad in ("", "BadUpper", "has space", "inject: yaml", "line\nbreak", "-dash"):
        with pytest.raises(ValidationError, match="Invalid MCP server name"):
            McpServerSpec(name=bad, command="s")

    assert (
        Recipe(agent=AgentMeta(name="p", description="d")).canonical_coord()
        == "general::local::p::main"
    )
    for bad_kw, msg in (
        ({"kind": "BadKind"}, "Invalid lineage coordinate segment"),
        ({"parent": "only::three::parts"}, "Invalid lineage parent"),
        ({"parent_upstream_ref": "--upload-pack=evil"}, "Invalid parent_upstream_ref"),
    ):
        with pytest.raises(ValidationError, match=msg):
            LineageSpec(**bad_kw)  # type: ignore[arg-type]


def test_parse_agent_coord_all_forms_and_rejections() -> None:
    assert parse_agent_coord("nanolize") == ("nanolize", None, None)
    assert parse_agent_coord("researchboost::optimizer") == ("researchboost", "optimizer", None)

    pkg, role, coord = parse_agent_coord("optimize::local::researchboost::asm-opt@optimizer")
    assert pkg == "optimize::local::researchboost::asm-opt" and role == "optimizer"
    assert coord == AgentCoord(
        kind="optimize",
        source="local",
        agent_name="researchboost",
        branch="asm-opt",
        role="optimizer",
    )
    assert coord.derivative_slug == "researchboost--asm-opt"
    assert parse_agent_ref("optimize::local::researchboost::asm-opt@optimizer") == (
        pkg,
        "optimizer",
    )


def test_parse_agent_coord_rejects_malformed_inputs() -> None:
    for bad in (
        "",
        "nanolize::",
        "::disc",
        "a::b::c",
        "Optimize::local::r::m",
        "o::l::r::m@BadRole",
        "o::l::r::m@a@b",
    ):
        with pytest.raises(RecipeValidationError):
            parse_agent_coord(bad)


def test_builtin_asm_opt_derivative_and_derive_roundtrip() -> None:
    expected = (
        REPO_ROOT / "recipes" / "derivatives" / "researchboost--asm-opt" / "agpkg.toml"
    ).resolve()
    by_coord, p1 = load_recipe("optimize::local::researchboost::asm-opt")
    by_slug, p2 = load_recipe("researchboost--asm-opt")
    assert p1 == p2 == expected and by_coord == by_slug
    assert by_coord.lineage.parent == "optimize::dagroup-pku::researchboost::main"
    assert check_derivative_drift("optimize::local::researchboost::asm-opt")[0].status == "in_sync"


def test_derive_recipe_inherits_fields_and_refuses_overwrite(tmp_path: Path) -> None:
    recipes_root = tmp_path / "recipes"
    _write_base_rba(recipes_root)
    derived = derive_recipe(
        "optimize::dagroup-pku::researchboost::main",
        branch="avx512-asm",
        overlay_notes="AVX-512",
        prompt_overlay="Use gcc -O3 -mavx512f",
        verify_command="python bench/bench.py --avx512",
        recipes_dir=recipes_root,
    )
    assert derived.coord == "optimize::local::researchboost::avx512-asm"
    loaded, resolved = load_recipe(derived.coord, recipes_dir=recipes_root)
    assert resolved == resolve_recipe_path("researchboost--avx512-asm", recipes_dir=recipes_root)
    assert loaded.agent.upstream_ref == RBA_SHA and loaded.mcp[0].name == "rba_helper"
    assert "local://prompts/overlay.md" in loaded.get_role("optimizer").skill_sources
    with pytest.raises(RecipeValidationError, match="already exists"):
        derive_recipe("researchboost", branch="avx512-asm", recipes_dir=recipes_root)


def test_lineage_tree_drift_detection_ambiguity_and_orphans(tmp_path: Path) -> None:
    recipes_root = tmp_path / "recipes"
    base_toml = _write_base_rba(recipes_root)
    d_asm = derive_recipe(
        "optimize::dagroup-pku::researchboost::main", branch="asm-opt", recipes_dir=recipes_root
    )
    d_cuda = derive_recipe(
        "optimize::dagroup-pku::researchboost::main", branch="cuda-opt", recipes_dir=recipes_root
    )
    d_arm = derive_recipe(d_asm.coord, branch="arm64-neon", recipes_dir=recipes_root)

    assert len(list_registry(recipes_dir=recipes_root)) == 4
    focused = get_lineage_tree(d_arm.coord, recipes_dir=recipes_root)
    assert d_arm.coord in focused.nodes and d_cuda.coord not in focused.nodes

    # Bump parent SHA -> direct children drift while grandchild stays in_sync with asm-opt
    base_toml.write_text(
        base_toml.read_text(encoding="utf-8").replace(RBA_SHA, NEW_SHA), encoding="utf-8"
    )
    drift = {d.coord: d for d in check_derivative_drift(recipes_dir=recipes_root)}
    assert drift[d_asm.coord].status == "drifted" and drift[d_cuda.coord].status == "drifted"
    assert drift[d_arm.coord].status == "in_sync"


def test_orphaned_derivatives_and_ambiguous_coord_rejection(tmp_path: Path) -> None:
    orphan_root = tmp_path / "orphans"
    for br, sha in (("a", RBA_SHA), ("b", ALT_SHA)):
        d = orphan_root / "derivatives" / f"orphan--{br}"
        d.mkdir(parents=True)
        (d / "agpkg.toml").write_text(
            f'schema_version = "1.1"\n[agent]\nname = "orphan"\ndescription = "o"\n'
            f'upstream_repo = "https://github.com/o/orphan"\nupstream_ref = "{sha}"\n'
            f'[lineage]\nkind = "optimize"\nsource = "local"\nbranch = "{br}"\n'
            f'parent = "optimize::o::orphan::main"\nparent_upstream_ref = "{sha}"\n'
            '[[roles]]\nid = "worker"\nprompt_source = "inline://w"\n',
            encoding="utf-8",
        )
    assert resolve_coord("orphan--b", recipes_dir=orphan_root).branch == "b"
    with pytest.raises(RecipeValidationError, match="Ambiguous"):
        resolve_coord("orphan", recipes_dir=orphan_root)
    with pytest.raises(RecipeValidationError, match="Unknown role"):
        resolve_coord("optimize::local::orphan::a@missing", recipes_dir=orphan_root)
    assert len(get_lineage_tree(recipes_dir=orphan_root).orphaned_coords) == 2
