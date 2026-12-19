"""Unit tests for deterministic FlowDocument <-> Interactive HTML Studio compiler."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agpkg.cli import app
from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.flow.html_compiler import (
    FLOW_CATALOG_SCRIPT_ID,
    FLOW_IR_SCRIPT_ID,
    _extract_catalog_script_payload,
    _extract_ir_script_payload,
    compile_flow_html,
    decompile_flow_html,
)
from agpkg.flow.parser import format_flow_md, parse_flow_md
from agpkg.flow.schema import (
    AgentStep,
    ChainStep,
    FlowDocument,
    GateStep,
    HookSpec,
    LoopStep,
    WorkflowStep,
    parse_condition,
    parse_flow_ref,
)
from agpkg.lineage import list_registry


def _sample_flow() -> FlowDocument:
    return FlowDocument(
        name="dev-ship-loop",
        description="Brainstorm, freeze tests, iterate build/debug loop, verify & optimize.",
        provenance="flow::local::dev-ship-loop::main",
        harnesses=["claude", "agy", "codex", "dsh"],
        steps=[
            AgentStep(id="plan", ref=parse_flow_ref("[agent] plan::local::brainstorm::main")),
            GateStep(
                id="freeze-tests",
                ref=parse_flow_ref("[tool] gate::freeze(tests/**, pyproject.toml)"),
            ),
            LoopStep(
                id="dev-loop",
                max_iters=5,
                until=parse_condition("pytest passes AND main_agent: architecture is clean"),
                steps=[
                    AgentStep(
                        id="dev-loop-1", ref=parse_flow_ref("[agent] build::local::coder::main")
                    ),
                    AgentStep(
                        id="dev-loop-2",
                        ref=parse_flow_ref("[agent] build::local::debugger::main"),
                        when=parse_condition("tests_failed"),
                    ),
                ],
            ),
            ChainStep(
                id="opt-chain",
                refs=[
                    parse_flow_ref("[workflow] optimize::dagroup-pku::researchboost::main"),
                    parse_flow_ref("[workflow] optimize::nvlabs::nanolize::main"),
                ],
            ),
            WorkflowStep(
                id="nested-check",
                ref=parse_flow_ref("[workflow] ./sub-check.flow.md"),
                when=parse_condition("diff_lines >= 40"),
            ),
            GateStep(id="final-gate", ref=parse_flow_ref("[tool] gate::verify")),
        ],
        hooks=[
            HookSpec(
                id="quality-guard",
                on="after_loop_iter",
                when=parse_condition("diff_lines >= 120 OR main_agent: code feels duplicated"),
                run=[parse_flow_ref("[workflow] verify::local::deep-code-review::main@reviewer")],
            ),
        ],
    )


def test_html_roundtrip_zero_cdn_and_studio_chrome() -> None:
    doc = _sample_flow()
    html_out = compile_flow_html(doc, title="Custom <Title> & View")
    assert "Custom &lt;Title&gt; &amp; View" in html_out
    assert html_out == compile_flow_html(doc, title="Custom <Title> & View")
    assert decompile_flow_html(html_out) == doc
    assert (
        parse_flow_md(format_flow_md(decompile_flow_html(html_out)), resolve_recipes=False) == doc
    )


def test_html_reordered_script_attrs_zero_cdn_and_studio_chrome() -> None:
    doc = _sample_flow()
    html_out = compile_flow_html(doc)
    reordered = html_out.replace(
        f'<script id="{FLOW_IR_SCRIPT_ID}" type="application/json">',
        f"<script type='application/json' id='{FLOW_IR_SCRIPT_ID}'>",
        1,
    )
    assert decompile_flow_html(reordered) == doc

    # Self-contained: zero CDN scripts/links/imports & clean minimal canvas chrome
    assert html_out.startswith("<!DOCTYPE html>") and "<style>" in html_out
    assert not re.search(r"<script[^>]+src\s*=", html_out, re.IGNORECASE)
    assert not re.search(r"<link[^>]+href\s*=\s*[\"']?https?://", html_out, re.IGNORECASE)
    assert 'id="edit-drawer" class="edit-drawer" aria-hidden="true"' in html_out
    for marker in (
        'id="canvas-viewport"',
        'id="topology-svg"',
        "function createRefPicker(",
        "DOMAIN_ORDER",
    ):
        assert marker in html_out


def test_xss_and_script_breakout_escaping_for_ir_and_catalog() -> None:
    xss = "</script><img src=x onerror=alert(1)><!-- & \u2028 \u2029"
    doc = FlowDocument(
        name="xss-hardening",
        description=f"Untrusted: {xss}",
        provenance="flow::local::xss-hardening::main",
        steps=[
            LoopStep(
                id="step-1",
                max_iters=3,
                until=parse_condition(
                    "pytest passes AND main_agent: no </script><img onerror=alert(1)>"
                ),
                steps=[
                    AgentStep(
                        id="step-1-1", ref=parse_flow_ref("[agent] verify::local::verifier::main")
                    )
                ],
            )
        ],
        hooks=[],
    )
    evil_cat = [
        {
            "coord": "plan::local::evil::main",
            "name": "evil",
            "kind": "plan",
            "source": "local",
            "branch": "main",
            "description": xss,
            "roles": ["p"],
            "default_primitive": "agent",
        }
    ]
    html_out = compile_flow_html(doc, title=xss, catalog=evil_cat)
    assert "</script><img" not in html_out and "innerHTML" not in html_out

    for raw in (_extract_ir_script_payload(html_out), _extract_catalog_script_payload(html_out)):
        for forbidden in ("<", ">", "&", "\u2028", "\u2029"):
            assert forbidden not in raw
        assert "\\u003c/script\\u003e" in raw

    assert decompile_flow_html(html_out) == doc
    assert json.loads(_extract_catalog_script_payload(html_out))[0]["description"] == xss


def test_decompile_and_compile_fail_closed_on_corrupt_or_legacy_ir() -> None:
    with pytest.raises(RecipeValidationError):
        compile_flow_html({"not": "a FlowDocument"})  # type: ignore[arg-type]

    legacy_ir = {
        "agpkg_flow": 1,
        "name": "legacy-gate",
        "steps": [
            {
                "kind": "gate",
                "id": "s1",
                "ref": {
                    "raw": "[gate] verify",
                    "primitive": "gate",
                    "gate_op": "verify",
                    "gate_args": [],
                    "canonical": "[gate] verify",
                },
            }
        ],
        "hooks": [],
    }
    for bad_html in (
        "",
        "<html><body>No IR</body></html>",
        f'<script id="{FLOW_IR_SCRIPT_ID}" type="application/json">{{bad-json}}</script>',
        f'<script id="{FLOW_IR_SCRIPT_ID}" type="text/javascript">{{"agpkg_flow": 1}}</script>',
        (
            f'<script id="{FLOW_IR_SCRIPT_ID}" type="application/json">'
            '{"agpkg_flow": 99, "name": "b", "steps": []}</script>'
        ),
        (
            f'<script id="{FLOW_IR_SCRIPT_ID}" type="application/json">'
            f"{json.dumps(legacy_ir)}</script>"
        ),
    ):
        with pytest.raises((RecipeValidationError, AgpkgError)):
            decompile_flow_html(bad_html)


def test_embedded_catalog_5_domains_and_unavailable_registry_fallback() -> None:
    doc = _sample_flow()
    html_out = compile_flow_html(doc)
    assert f'<script id="{FLOW_CATALOG_SCRIPT_ID}" type="application/json">' in html_out
    catalog = json.loads(_extract_catalog_script_payload(html_out))
    registry = list_registry()
    assert len(catalog) == len(registry) == 11
    assert {c["coord"] for c in catalog} == {e.coord for e in registry}
    assert "catalog" not in json.loads(_extract_ir_script_payload(html_out))

    counts: dict[str, int] = {}
    for item in catalog:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    assert counts == {"plan": 1, "build": 3, "optimize": 4, "verify": 3}


def test_compile_html_falls_back_gracefully_when_registry_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = _sample_flow()
    import agpkg.lineage as lineage_mod

    monkeypatch.setattr(
        lineage_mod, "list_registry", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("down"))
    )
    fallback_html = compile_flow_html(doc)
    assert json.loads(_extract_catalog_script_payload(fallback_html)) == []
    assert decompile_flow_html(fallback_html) == doc


def test_embedded_js_syntax_and_python_serializer_parity(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not available")

    doc = _sample_flow()
    html_out = compile_flow_html(doc)
    match = re.search(r"</script>\s*<script>\s*(.*?)\s*</script>", html_out, re.DOTALL)
    assert match is not None
    js_src = match.group(1)
    js_file = tmp_path / "studio.js"
    js_file.write_text(js_src, encoding="utf-8")
    assert (
        subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True).returncode
        == 0
    )

    const_m = re.search(
        r"(const NAME_RE = .*?const GATE_OPS = new Set\([^\n]+\);)", js_src, re.DOTALL
    )
    parser_m = re.search(
        r"(function parseFlowRefJS\(.*?)(\n\s*function isDetClause)", js_src, re.DOTALL
    )
    helper_m = re.search(
        r"(/\* Deterministic Canonical FLOW\.md Serializer.*?)(\n\s*/\* Live Condition Simulator)",
        js_src,
        re.DOTALL,
    )
    assert const_m and parser_m and helper_m

    samples = [
        "[agent] plan::local::brainstorm::main",
        "[workflow] optimize::dagroup-pku::researchboost::main",
        "[tool] gate::freeze(tests/**, pyproject.toml)",
        "[tool] verify",
        "[workflow] ./sub-check.flow.md",
    ]
    harness = (
        f"{const_m.group(1)}\n{parser_m.group(1)}\n{helper_m.group(1)}\n"
        f"const doc = {_extract_ir_script_payload(html_out)};\n"
        f"const samples = {json.dumps(samples)};\n"
        "console.log(JSON.stringify({\n"
        "  raw: formatFlowMd(doc, false, false), canon: formatFlowMd(doc, true, false),\n"
        "  compact: formatFlowMd(doc, false, true),\n"
        "  parsed: samples.map((s) => parseFlowRefJS(s))\n"
        "}));\n"
    )
    hfile = tmp_path / "parity.js"
    hfile.write_text(harness, encoding="utf-8")
    res = json.loads(
        subprocess.run([node, str(hfile)], capture_output=True, text=True, check=True).stdout
    )
    assert res["raw"] == format_flow_md(doc, canonical_refs=False)
    assert res["canon"] == format_flow_md(doc, canonical_refs=True)
    assert res["compact"] == format_flow_md(doc, compact_refs=True)
    for s, js_ref in zip(samples, res["parsed"], strict=True):
        assert js_ref == parse_flow_ref(s).model_dump(mode="json")


@pytest.mark.parametrize(
    "rel", ["flows/dev-ship-loop.flow.md", "flows/optimize-and-simplify.flow.md"]
)
def test_cli_byte_for_byte_roundtrip_builtin_flows(
    rel: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.setenv("AGPKG_HOME", str(tmp_path / "agpkg-home"))
    runner = CliRunner()
    src = repo_root / rel
    out_html = tmp_path / f"{src.stem}.html"
    out_md = tmp_path / f"{src.stem}.rt.flow.md"
    assert runner.invoke(app, ["flow", "render", str(src), "-o", str(out_html)]).exit_code == 0
    assert (
        runner.invoke(
            app, ["flow", "decompile", str(out_html), "--canonical", "-o", str(out_md)]
        ).exit_code
        == 0
    )
    assert out_md.read_bytes() == src.read_bytes()
