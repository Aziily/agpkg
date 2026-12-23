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
    FLOW_RUNTIME_CATALOG_SCRIPT_ID,
    _extract_catalog_script_payload,
    _extract_ir_script_payload,
    _extract_runtime_catalog_script_payload,
    compile_flow_html,
    decompile_flow_html,
    render_flow_html,
)
from agpkg.flow.parser import format_flow_md, load_flow_md, parse_flow_md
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
from agpkg.flow.workspace import sync_flow_workspace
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
    "rel",
    [
        "flows/dev-ship-loop.flow.md",
        "flows/optimize-and-simplify.flow.md",
        "flows/research-parallel.flow.md",
        "flows/nanolize-simplify.flow.md",
        "flows/rba-accelerate.flow.md",
    ],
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


def test_html_studio_bilingual_zh_default_runtime_catalog_and_model_roundtrip(
    tmp_path: Path,
) -> None:
    assert render_flow_html is compile_flow_html

    flow_md = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: bilingual-studio\n"
        "provenance: flow::local::bilingual-studio::main\n"
        "harnesses: [claude, codex]\n"
        "execution_mode: native-subagent\n"
        "---\n\n"
        "# bilingual-studio\n\n"
        "## Flow\n"
        "1. `[agent] build::local::coder::main` "
        "(harness: claude, model: cursor/gpt-6.3-astra@1m, profile: magpie-main)\n"
        "2. `[tool] gate::verify`\n"
    )
    doc = parse_flow_md(flow_md, resolve_recipes=False)

    # Default lang="zh" + secret-sanitized runtime_catalog
    html_zh = render_flow_html(
        doc,
        runtime_catalog={
            "harnesses": ["my-isolated", "-bad"],
            "models": [
                "cursor/gpt-6.3-astra@1m",
                "cursor/gemini-4-neon@300k",
                "sk-secret-do-not-embed1234",
                "bad model with space",
            ],
            "profiles": ["magpie-main", "sk-bad-profile"],
        },
    )
    assert '<html lang="zh-CN" data-default-lang="zh">' in html_zh
    assert "编辑" in html_zh and "模式: 原生子代理" in html_zh
    assert "sk-secret-do-not-embed1234" not in html_zh
    assert "sk-bad-profile" not in html_zh
    assert f'<script id="{FLOW_RUNTIME_CATALOG_SCRIPT_ID}" type="application/json">' in html_zh

    rt_payload = json.loads(_extract_runtime_catalog_script_payload(html_zh))
    assert "native-subagent" in rt_payload["harnesses"]
    assert "my-isolated" in rt_payload["harnesses"]
    assert rt_payload["models"] == [
        "cursor/gpt-6.3-astra@1m",
        "cursor/gemini-4-neon@300k",
    ]
    assert rt_payload["profiles"] == ["magpie-main"]

    # Lossless roundtrip via decompile_flow_html preserves execution_mode + step.model
    assert decompile_flow_html(html_zh) == doc

    # Explicit lang="en" renders English chrome while keeping runtime catalog list format safe
    html_en = render_flow_html(
        doc,
        lang="en",
        catalog={
            "recipes": [],
            "harnesses": ["codex"],
            "models": ["cursor/gpt-6.3-astra@1m"],
            "profiles": ["default"],
        },
    )
    assert '<html lang="en" data-default-lang="en">' in html_en
    assert ">Edit<" in html_en
    assert json.loads(_extract_catalog_script_payload(html_en)) == []
    assert "cursor/gpt-6.3-astra@1m" in _extract_runtime_catalog_script_payload(html_en)

    with pytest.raises(RecipeValidationError, match="Unsupported UI language"):
        render_flow_html(doc, lang="fr")

    # Verify flow workspace sync forwards lang & runtime_catalog cleanly
    ws_repo = tmp_path / "ws-repo"
    (ws_repo / ".agpkg" / "custom" / "markdown").mkdir(parents=True)
    (ws_repo / ".agpkg" / "custom" / "markdown" / "demo.flow.md").write_text(
        flow_md, encoding="utf-8"
    )
    sync_res = sync_flow_workspace(
        ws_repo / ".agpkg",
        direction="md-to-html",
        resolve_recipes=False,
        agpkg_home=tmp_path / "home",
        lang="zh",
        runtime_catalog={"models": ["cursor/gpt-6.3-astra@1m"], "profiles": ["magpie-main"]},
    )
    assert sync_res["counts"]["md_to_html"] == 1
    synced_html = (ws_repo / ".agpkg" / "custom" / "webui" / "demo.html").read_text(
        encoding="utf-8"
    )
    assert '<html lang="zh-CN" data-default-lang="zh">' in synced_html
    assert "cursor/gpt-6.3-astra@1m" in _extract_runtime_catalog_script_payload(synced_html)

    # Verify JS I18N parity, formatFlowMd roundtrip with execution_mode/model, & validateModelJS
    node = shutil.which("node")
    assert node is not None, "node is required for JS compiler parity verification"
    match = re.search(r"</script>\s*<script>\s*(.*?)\s*</script>", html_zh, re.DOTALL)
    assert match is not None
    js_src = match.group(1)

    const_m = re.search(
        r"(const SVG_NS = .*?const GATE_OPS = new Set\([^\n]+\);)", js_src, re.DOTALL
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

    harness = (
        f"{const_m.group(1)}\n{parser_m.group(1)}\n{helper_m.group(1)}\n"
        f"const doc = {_extract_ir_script_payload(html_zh)};\n"
        "const zhKeys = Object.keys(I18N.zh).sort();\n"
        "const enKeys = Object.keys(I18N.en).sort();\n"
        "let secretRejected = false;\n"
        "try { validateModelJS('sk-secret-token-123'); } catch (e) { secretRejected = true; }\n"
        "let spaceRejected = false;\n"
        "try { validateModelJS('bad model'); } catch (e) { spaceRejected = true; }\n"
        "console.log(JSON.stringify({\n"
        "  raw: formatFlowMd(doc, false, false),\n"
        "  canon: formatFlowMd(doc, true, false),\n"
        "  zhKeys,\n"
        "  enKeys,\n"
        "  secretRejected,\n"
        "  spaceRejected,\n"
        "  validModel: validateModelJS(' cursor/gpt-6.3-astra@1m ')\n"
        "}));\n"
    )
    js_test = tmp_path / "bilingual_check.js"
    js_test.write_text(harness, encoding="utf-8")
    out = json.loads(subprocess.check_output([node, str(js_test)], text=True))
    assert out["raw"] == format_flow_md(doc, canonical_refs=False)
    assert out["canon"] == format_flow_md(doc, canonical_refs=True)
    assert out["zhKeys"] == out["enKeys"] and len(out["zhKeys"]) >= 45
    assert out["secretRejected"] is True and out["spaceRejected"] is True
    assert out["validModel"] == "cursor/gpt-6.3-astra@1m"


def test_html_studio_dag_endpoints_lang_placement_and_embedded_postmessage(
    tmp_path: Path,
) -> None:
    dag_md = (
        "---\n"
        "agpkg_flow: 1\n"
        "name: research-dag\n"
        "provenance: flow::local::research-dag::main\n"
        "harnesses: [claude, codex]\n"
        'main_entry: "主代理拆解并并发扇出"\n'
        'main_exit: "主代理审校汇聚结果"\n'
        "---\n\n"
        "# research-dag\n\n"
        "## Flow\n"
        "1. **coder**: `[agent] build::local::coder::main` (scope: [src/**])\n"
        "2. **verifier**: `[agent] verify::local::verifier::main` (scope: [tests/**])\n"
        "3. **join**: `[tool] gate::verify` (after: [coder, verifier])\n"
    )
    doc = parse_flow_md(dag_md, resolve_recipes=False)

    html_emb = compile_flow_html(doc, lang="zh", embedded=True)
    assert 'data-embedded="true"' in html_emb
    assert "主代理拆解并并发扇出" in html_emb
    assert "主代理审校汇聚结果" in html_emb
    assert "起点 · 主代理" in html_emb and "终点 · 主代理" in html_emb
    assert decompile_flow_html(html_emb) == doc

    # #btn-lang must reside inside #pill-title (always clickable even when right drawer opens)
    pill_title_m = re.search(
        r'<div id="pill-title"[^>]*>(.*?)</div>\s*<div id="pill-actions"',
        html_emb,
        re.DOTALL,
    )
    assert pill_title_m is not None and 'id="btn-lang"' in pill_title_m.group(1)
    pill_actions_m = re.search(
        r'<div id="pill-actions"[^>]*>(.*?)</div>\s*<div id="pill-zoom"',
        html_emb,
        re.DOTALL,
    )
    assert pill_actions_m is not None and 'id="btn-lang"' not in pill_actions_m.group(1)

    node = shutil.which("node")
    assert node is not None
    js_match = re.search(r"</script>\s*<script>\s*(.*?)\s*</script>", html_emb, re.DOTALL)
    assert js_match is not None
    js_src = js_match.group(1)

    const_m = re.search(
        r"(const SVG_NS = .*?const GATE_OPS = new Set\([^\n]+\);)", js_src, re.DOTALL
    )
    parser_m = re.search(
        r"(function parseFlowRefJS\(.*?)(\n\s*function isDetClause)", js_src, re.DOTALL
    )
    helper_m = re.search(
        r"(/\* Deterministic Canonical FLOW\.md Serializer.*?)(\n\s*/\* Live Condition Simulator)",
        js_src,
        re.DOTALL,
    )
    dag_m = re.search(
        r"(function computeDagWavesJS\(steps\) \{.*?\n  \})", js_src, re.DOTALL
    )
    post_m = re.search(
        r"(function postEmbeddedChange\(\) \{.*?\n  \})", js_src, re.DOTALL
    )
    assert const_m and parser_m and helper_m and dag_m and post_m

    harness = (
        f"{const_m.group(1)}\n{parser_m.group(1)}\n{helper_m.group(1)}\n"
        f"{dag_m.group(1)}\n{post_m.group(1)}\n"
        f"const doc = {_extract_ir_script_payload(html_emb)};\n"
        "const waves = computeDagWavesJS(doc.steps).map((w) => w.map((s) => s.id));\n"
        "let cycleCaught = false;\n"
        "try {\n"
        "  computeDagWavesJS([\n"
        "    { id: 'a', after: ['b'] },\n"
        "    { id: 'b', after: ['a'] }\n"
        "  ]);\n"
        "} catch (e) { cycleCaught = /Cycle/i.test(e.message); }\n"
        "const posted = [];\n"
        "const state = { doc, embedded: true };\n"
        "const window = {\n"
        "  parent: { postMessage(msg, target) { posted.push({ msg, target }); } }\n"
        "};\n"
        "postEmbeddedChange();\n"
        "console.log(JSON.stringify({\n"
        "  md: formatFlowMd(doc, false, false),\n"
        "  waves,\n"
        "  cycleCaught,\n"
        "  posted,\n"
        "}));\n"
    )
    js_file = tmp_path / "dag_embedded_check.js"
    js_file.write_text(harness, encoding="utf-8")
    res = json.loads(subprocess.check_output([node, str(js_file)], text=True))
    assert res["waves"] == [["coder", "verifier"], ["join"]]
    assert res["cycleCaught"] is True
    assert res["md"] == format_flow_md(doc, canonical_refs=False)
    assert len(res["posted"]) == 1
    assert res["posted"][0]["target"] == "*"
    msg = res["posted"][0]["msg"]
    assert msg["type"] == "agpkg-flow-studio:change"
    assert msg["flowName"] == "research-dag"
    assert parse_flow_md(msg["markdown"], resolve_recipes=False) == doc


def test_embedded_webui_chrome_minimization_and_theme_sync(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    for name in ("nanolize-simplify", "rba-accelerate", "optimize-and-simplify"):
        doc = load_flow_md(repo_root / "flows" / f"{name}.flow.md")
        html_emb = compile_flow_html(doc, lang="zh", embedded=True)
        html_standalone = compile_flow_html(doc, lang="zh", embedded=False)

        html_tag_emb = re.match(r"<!DOCTYPE html>\s*<html([^>]*)>", html_emb)
        html_tag_standalone = re.match(r"<!DOCTYPE html>\s*<html([^>]*)>", html_standalone)
        assert html_tag_emb is not None and 'data-embedded="true"' in html_tag_emb.group(1)
        assert (
            html_tag_standalone is not None
            and 'data-embedded="true"' not in html_tag_standalone.group(1)
        )
        assert decompile_flow_html(html_emb) == doc

        # Embedded CSS hides redundant outer chrome while retaining lang/edit/mode/zoom controls
        css_m = re.search(r"<style>(.*?)</style>", html_emb, re.DOTALL)
        assert css_m is not None
        css_text = css_m.group(1)
        for sel in (
            'html[data-embedded="true"] #pill-title .title-dot',
            'html[data-embedded="true"] #flow-name',
            'html[data-embedded="true"] #pill-title .pill-sep',
            'html[data-embedded="true"] #btn-prov-mode',
            'html[data-embedded="true"] #btn-theme',
            'html[data-embedded="true"] #btn-exec-mode ~ .pill-sep',
        ):
            assert sel in css_text
        for ctrl_id in ('id="btn-lang"', 'id="btn-edit"', 'id="btn-exec-mode"', 'id="pill-zoom"'):
            assert ctrl_id in html_emb

    node = shutil.which("node")
    assert node is not None
    doc_nano = load_flow_md(repo_root / "flows" / "nanolize-simplify.flow.md")
    html_nano = compile_flow_html(doc_nano, lang="zh", embedded=True)
    js_src = re.search(r"</script>\s*<script>\s*(.*?)\s*</script>", html_nano, re.DOTALL)
    assert js_src is not None
    js_body = js_src.group(1)

    apply_m = re.search(r"(function applyTheme\(nextTheme\) \{.*?\n  \})", js_body, re.DOTALL)
    msg_m = re.search(
        r'(window\.addEventListener\("message", function \(ev\) \{.*?\n  \}\);)',
        js_body,
        re.DOTALL,
    )
    assert apply_m and msg_m

    harness = (
        "const attrs = new Map();\n"
        "const state = { theme: 'light' };\n"
        "let iconUpdates = 0;\n"
        "let topoRenders = 0;\n"
        "function updateThemeIcon() { iconUpdates += 1; }\n"
        "function renderTopology() { topoRenders += 1; }\n"
        "const document = {\n"
        "  documentElement: {\n"
        "    setAttribute(k, v) { attrs.set(k, v); },\n"
        "    removeAttribute(k) { attrs.delete(k); }\n"
        "  }\n"
        "};\n"
        "const listeners = {};\n"
        "const parentWin = { id: 'host' };\n"
        "const window = {\n"
        "  parent: parentWin,\n"
        "  addEventListener(type, fn) { listeners[type] = fn; }\n"
        "};\n"
        f"{apply_m.group(1)}\n"
        f"{msg_m.group(1)}\n"
        "const onMsg = listeners.message;\n"
        "// 1. Untrusted ev.source must be rejected\n"
        "onMsg({ source: { id: 'other' }, data: "
        "{ type: 'agpkg-flow-studio:theme', theme: 'dark' } });\n"
        "const afterUntrusted = state.theme;\n"
        "// 2. Non-whitelisted theme value must be rejected\n"
        "onMsg({ source: parentWin, data: { type: 'agpkg-flow-studio:theme', theme: 'neon' } });\n"
        "const afterInvalid = state.theme;\n"
        "// 3. Valid parent dark -> light transitions\n"
        "onMsg({ source: parentWin, data: { type: 'agpkg-flow-studio:theme', theme: 'dark' } });\n"
        "const darkTheme = state.theme;\n"
        "const darkAttr = attrs.get('data-theme') || null;\n"
        "onMsg({ source: parentWin, data: { type: 'agpkg-flow-studio:theme', theme: 'light' } });\n"
        "const lightTheme = state.theme;\n"
        "const lightHasAttr = attrs.has('data-theme');\n"
        "console.log(JSON.stringify({\n"
        "  afterUntrusted, afterInvalid, darkTheme, darkAttr,\n"
        "  lightTheme, lightHasAttr, iconUpdates, topoRenders\n"
        "}));\n"
    )
    js_file = tmp_path / "embedded_theme_sync_check.js"
    js_file.write_text(harness, encoding="utf-8")
    res = json.loads(subprocess.check_output([node, str(js_file)], text=True))
    assert res == {
        "afterUntrusted": "light",
        "afterInvalid": "light",
        "darkTheme": "dark",
        "darkAttr": "dark",
        "lightTheme": "light",
        "lightHasAttr": False,
        "iconUpdates": 2,
        "topoRenders": 2,
    }
