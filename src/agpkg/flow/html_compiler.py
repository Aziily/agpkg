"""Bidirectional deterministic compiler between FlowDocument IR and self-contained HTML Studio."""

from __future__ import annotations

import html
import json
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from agpkg.errors import RecipeValidationError
from agpkg.flow.schema import (
    _LIKELY_RAW_SECRET_RE,
    VALID_HARNESSES,
    AgentStep,
    FlowDocument,
    FlowRef,
    FlowStep,
    LoopStep,
    ParallelStep,
    WorkflowStep,
    compute_dag_waves,
    validate_optional_model_name,
)

FLOW_IR_SCRIPT_ID = "agpkg-flow-ir"
FLOW_CATALOG_SCRIPT_ID = "agpkg-flow-catalog"
FLOW_RUNTIME_CATALOG_SCRIPT_ID = "agpkg-flow-runtime-catalog"
CANONICAL_DOMAIN_ORDER: tuple[str, ...] = ("plan", "build", "optimize", "verify", "research")
_CANONICAL_DOMAIN_RANK: dict[str, int] = {
    domain: idx for idx, domain in enumerate(CANONICAL_DOMAIN_ORDER)
}


def _serialize_ir_json_safe(data: Any) -> str:
    """Serialize JSON with strict escaping so </script> breakout or XSS is impossible."""
    raw = json.dumps(data, ensure_ascii=False, indent=2)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _build_recipe_catalog(
    recipes_dir: Path | None = None,
    agpkg_home: Path | None = None,
    *,
    registry: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Build deterministic read-only recipe catalog for interactive Studio pickers."""
    if registry is not None:
        entries = registry
    else:
        try:
            from agpkg.lineage import list_registry

            entries = list_registry(recipes_dir=recipes_dir, agpkg_home=agpkg_home)
        except Exception:
            return []

    catalog: list[dict[str, Any]] = []
    for entry in entries:
        roles = list(entry.roles)
        catalog.append(
            {
                "coord": entry.coord,
                "name": entry.agent_name,
                "kind": entry.kind,
                "source": entry.source,
                "branch": entry.branch,
                "description": entry.description,
                "roles": roles,
                "default_primitive": "agent" if len(roles) <= 1 else "workflow",
            }
        )
    catalog.sort(
        key=lambda item: (
            _CANONICAL_DOMAIN_RANK.get(item["kind"], len(_CANONICAL_DOMAIN_RANK)),
            item["kind"],
            item["name"],
            item["source"],
            item["branch"],
            item["coord"],
        )
    )
    return catalog


class _FlowIRHTMLParser(HTMLParser):
    """Strict HTML parser extracting an embedded application/json script block by id."""

    def __init__(self, script_id: str = FLOW_IR_SCRIPT_ID) -> None:
        super().__init__(convert_charrefs=False)
        self._script_id = script_id
        self._in_ir_script = False
        self._current_chunks: list[str] = []
        self.payloads: list[str] = []
        self.unterminated = False
        self.bad_type: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if attr_map.get("id") != self._script_id:
            return
        script_type = attr_map.get("type", "")
        if script_type and script_type.lower() != "application/json":
            self.bad_type = script_type
            return
        self._in_ir_script = True
        self._current_chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_ir_script:
            self._current_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_ir_script and tag.lower() == "script":
            self.payloads.append("".join(self._current_chunks))
            self._current_chunks = []
            self._in_ir_script = False

    def close(self) -> None:
        super().close()
        if self._in_ir_script:
            self.unterminated = True


def _extract_json_script_payload(html_text: str, script_id: str) -> str:
    """Extract and validate presence of a single embedded JSON script payload by id."""
    if not isinstance(html_text, str) or not html_text.strip():
        raise RecipeValidationError("HTML input must be a non-empty string")

    parser = _FlowIRHTMLParser(script_id=script_id)
    try:
        parser.feed(html_text)
        parser.close()
    except Exception as exc:  # pragma: no cover - defensive fail-closed guard
        raise RecipeValidationError(f"Failed to parse HTML document: {exc}") from exc

    if parser.bad_type is not None:
        raise RecipeValidationError(
            f'Invalid type {parser.bad_type!r} on <script id="{script_id}">: '
            "expected 'application/json'"
        )
    if parser.unterminated:
        raise RecipeValidationError(f'Unterminated <script id="{script_id}"> block in HTML')
    if not parser.payloads:
        raise RecipeValidationError(
            f'Missing <script id="{script_id}" type="application/json"> block in HTML'
        )
    if len(parser.payloads) > 1:
        raise RecipeValidationError(f'Duplicate <script id="{script_id}"> blocks found in HTML')

    payload = parser.payloads[0].strip()
    if not payload:
        raise RecipeValidationError(f'Empty JSON payload in <script id="{script_id}">')
    return payload


def _extract_ir_script_payload(html_text: str) -> str:
    """Extract and validate presence of the single embedded JSON IR script payload."""
    return _extract_json_script_payload(html_text, FLOW_IR_SCRIPT_ID)


def _extract_catalog_script_payload(html_text: str) -> str:
    """Extract and validate presence of the embedded read-only recipe catalog JSON payload."""
    return _extract_json_script_payload(html_text, FLOW_CATALOG_SCRIPT_ID)


def _extract_runtime_catalog_script_payload(html_text: str) -> str:
    """Extract the embedded runtime catalog JSON payload (harnesses, models, profiles)."""
    return _extract_json_script_payload(html_text, FLOW_RUNTIME_CATALOG_SCRIPT_ID)


def _normalize_ui_lang(lang: str | None) -> str:
    raw = (lang or "zh").strip().lower()
    if raw == "zh" or raw.startswith("zh-"):
        return "zh"
    if raw == "en" or raw.startswith("en-"):
        return "en"
    raise RecipeValidationError(
        f"Unsupported UI language {lang!r}: expected 'zh' or 'en'"
    )


def _sanitize_runtime_catalog(runtime_catalog: dict[str, Any] | None) -> dict[str, list[str]]:
    """Sanitize runtime harnesses, models, and profile names before embedding in HTML."""
    from agpkg.paths import sanitize_json_value
    from agpkg.redaction import redact_secrets

    src = runtime_catalog if isinstance(runtime_catalog, dict) else {}
    harnesses: list[str] = []
    for item in (*VALID_HARNESSES, "native-subagent", *(src.get("harnesses") or [])):
        if not isinstance(item, str):
            continue
        clean = redact_secrets(item).strip().lower()
        if (
            not clean
            or "[REDACTED" in clean
            or _LIKELY_RAW_SECRET_RE.match(clean)
            or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean)
            or clean.startswith("-")
        ):
            continue
        if clean not in harnesses:
            harnesses.append(clean)

    models: list[str] = []
    for item in src.get("models") or []:
        if not isinstance(item, str):
            continue
        try:
            clean_m = validate_optional_model_name(redact_secrets(item))
        except ValueError:
            continue
        if clean_m and "[REDACTED" not in clean_m and clean_m not in models:
            models.append(clean_m)

    profiles: list[str] = []
    for item in src.get("profiles") or []:
        if not isinstance(item, str):
            continue
        clean_p = redact_secrets(item).strip()
        if (
            not clean_p
            or "[REDACTED" in clean_p
            or _LIKELY_RAW_SECRET_RE.match(clean_p)
            or clean_p.startswith("-")
            or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean_p)
        ):
            continue
        if clean_p not in profiles:
            profiles.append(clean_p)

    return sanitize_json_value({"harnesses": harnesses, "models": models, "profiles": profiles})


def _collect_provenance_kinds(doc: FlowDocument) -> list[str]:
    """Return ordered unique provenance domain kinds referenced across the flow."""
    seen: list[str] = []
    if doc.provenance and "::" in doc.provenance:
        doc_kind = doc.provenance.split("::", 1)[0]
        if doc_kind and doc_kind not in seen:
            seen.append(doc_kind)
    for ref in doc.all_refs():
        if ref.provenance_kind and ref.provenance_kind not in seen:
            seen.append(ref.provenance_kind)
    return seen


def _escape_html(text: str) -> str:
    return html.escape(text, quote=True)


def _render_ssr_ref_badge(ref: FlowRef) -> str:
    """Render an escaped static provenance + ref pill for no-JS SSR fallback."""
    parts: list[str] = []
    if ref.primitive == "tool" and ref.tool_kind:
        prim_label = f"TOOL \u00b7 {ref.tool_kind.upper()}"
    else:
        prim_label = ref.primitive.upper()
    prim_esc = _escape_html(prim_label)
    parts.append(f'<span class="ssr-prim prim-{_escape_html(ref.primitive)}">{prim_esc}</span>')
    if ref.provenance_kind:
        kind_esc = _escape_html(ref.provenance_kind)
        parts.append(f'<span class="prov-pill prov-{kind_esc}">{kind_esc}</span>')
    label = ref.name or (ref.gate_op or ref.nested_flow_path or ref.target)
    parts.append(f'<span class="ssr-ref">{_escape_html(label)}</span>')
    return " ".join(parts)


def _render_ssr_steps(steps: list[FlowStep]) -> str:
    items: list[str] = []
    for step in steps:
        sid = _escape_html(step.id)
        if isinstance(step, LoopStep):
            until_esc = _escape_html(step.until.raw)
            nested = _render_ssr_steps(step.steps)
            items.append(
                f'<li class="ssr-step ssr-loop"><strong>{sid}</strong> '
                f"<span>[tool] loop (max={step.max_iters}, until: {until_esc})</span>"
                f"<ul>{nested}</ul></li>"
            )
        elif isinstance(step, ParallelStep):
            nested = _render_ssr_steps(step.steps)
            meta = f"concurrency={step.max_concurrency}, merge={_escape_html(step.merge_strategy)}"
            items.append(
                f'<li class="ssr-step ssr-parallel"><strong>{sid}</strong> '
                f"<span>[tool] parallel ({meta})</span>"
                f"<ul>{nested}</ul></li>"
            )
        elif step.kind == "chain":
            chain_html = " &rarr; ".join(_render_ssr_ref_badge(r) for r in step.refs)
            items.append(f'<li class="ssr-step"><strong>{sid}</strong> {chain_html}</li>')
        else:
            ref_html = _render_ssr_ref_badge(step.ref)
            extra_badges = ""
            if isinstance(step, (AgentStep, WorkflowStep)) and step.harness:
                h_esc = _escape_html(step.harness)
                extra_badges += f' <span class="prov-pill">{h_esc}</span>'
            items.append(
                f'<li class="ssr-step"><strong>{sid}</strong> {ref_html}{extra_badges}</li>'
            )
    return "".join(items)


def _render_ssr_summary(doc: FlowDocument) -> str:
    """Render an escaped static fallback summary shown only if JS is disabled."""
    kinds = _collect_provenance_kinds(doc)
    pills = "".join(
        f'<span class="prov-pill prov-{_escape_html(k)}">{_escape_html(k)}</span>'
        for k in kinds
    )
    steps_html = _render_ssr_steps(doc.steps)
    hooks_html = ""
    if doc.hooks:
        hook_items = []
        for hook in doc.hooks:
            hid = _escape_html(hook.id)
            hon = _escape_html(hook.on)
            hwhen = _escape_html(hook.when.raw)
            hrun = " &rarr; ".join(_render_ssr_ref_badge(r) for r in hook.run)
            hook_items.append(
                f"<li><strong>{hid}</strong> [tool] hook (on: {hon}, when: {hwhen}): {hrun}</li>"
            )
        hooks_html = f'<ul class="ssr-hooks">{"".join(hook_items)}</ul>'
    name_esc = _escape_html(doc.name)
    entry_esc = _escape_html(doc.main_entry)
    exit_esc = _escape_html(doc.main_exit)
    wave_count = len(compute_dag_waves(doc.steps))
    return (
        f'<div id="ssr-fallback" class="ssr-fallback">'
        f'<div class="ssr-head"><strong>{name_esc}</strong> ({wave_count} waves)</div>'
        f'<div class="ssr-provenance-pills">{pills}</div>'
        f'<div class="ssr-endpoint"><strong>START</strong>: {entry_esc}</div>'
        f'<ol class="ssr-steps">{steps_html}</ol>'
        f'<div class="ssr-endpoint"><strong>END</strong>: {exit_esc}</div>'
        f"{hooks_html}"
        f"</div>"
    )


_CSS_TEMPLATE = r"""
:root {
  --canvas-bg: #f8fafc;
  --canvas-dot: #cbd5e1;
  --surface: #ffffff;
  --surface-sub: #f1f5f9;
  --surface-glass: rgba(255, 255, 255, 0.84);
  --border: #e2e8f0;
  --border-strong: #cbd5e1;
  --text: #334155;
  --text-strong: #0f172a;
  --text-muted: #64748b;
  --accent: #3b82f6;
  --accent-soft: rgba(59, 130, 246, 0.10);
  --agent: #3b82f6;
  --agent-soft: rgba(59, 130, 246, 0.10);
  --workflow: #8b5cf6;
  --workflow-soft: rgba(139, 92, 246, 0.10);
  --workflow-back: #f5f3ff;
  --loop: #f59e0b;
  --loop-bg: rgba(245, 158, 11, 0.045);
  --parallel: #0284c7;
  --parallel-bg: rgba(14, 165, 233, 0.045);
  --hook: #10b981;
  --hook-hot: #f43f5e;
  --hook-bg: rgba(16, 185, 129, 0.06);
  --gate-amber: #d97706;
  --gate-amber-bg: #fffbeb;
  --gate-amber-border: #fcd34d;
  --gate-green: #059669;
  --gate-green-bg: #ecfdf5;
  --gate-green-border: #6ee7b7;
  --edge: #94a3b8;
  --edge-active: #3b82f6;
  --shadow-sm: 0 2px 8px rgba(15, 23, 42, 0.06), 0 1px 2px rgba(15, 23, 42, 0.04);
  --shadow-lg: 0 16px 40px rgba(15, 23, 42, 0.12), 0 4px 12px rgba(15, 23, 42, 0.06);
  --card-shadow: rgba(15, 23, 42, 0.07);
}

[data-theme="dark"] {
  --canvas-bg: #0b0f17;
  --canvas-dot: #1e293b;
  --surface: #131b2a;
  --surface-sub: #1a2438;
  --surface-glass: rgba(19, 27, 42, 0.84);
  --border: rgba(148, 163, 184, 0.18);
  --border-strong: rgba(148, 163, 184, 0.34);
  --text: #cbd5e1;
  --text-strong: #f8fafc;
  --text-muted: #94a3b8;
  --accent: #60a5fa;
  --accent-soft: rgba(96, 165, 250, 0.14);
  --agent: #60a5fa;
  --agent-soft: rgba(96, 165, 250, 0.14);
  --workflow: #a78bfa;
  --workflow-soft: rgba(167, 139, 250, 0.15);
  --workflow-back: #1b1730;
  --loop: #fbbf24;
  --loop-bg: rgba(251, 191, 36, 0.055);
  --parallel: #38bdf8;
  --parallel-bg: rgba(56, 189, 248, 0.06);
  --hook: #34d399;
  --hook-hot: #fb7185;
  --hook-bg: rgba(52, 211, 153, 0.08);
  --gate-amber: #fbbf24;
  --gate-amber-bg: rgba(245, 158, 11, 0.12);
  --gate-amber-border: rgba(251, 191, 36, 0.42);
  --gate-green: #34d399;
  --gate-green-bg: rgba(16, 185, 129, 0.12);
  --gate-green-border: rgba(52, 211, 153, 0.42);
  --edge: #475569;
  --edge-active: #60a5fa;
  --shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.32);
  --shadow-lg: 0 20px 48px rgba(0, 0, 0, 0.50);
  --card-shadow: rgba(0, 0, 0, 0.36);
}

* { box-sizing: border-box; }
html, body {
  width: 100%;
  height: 100%;
  margin: 0;
  padding: 0;
  overflow: hidden;
}
body {
  font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--canvas-bg);
  color: var(--text);
  line-height: 1.45;
  -webkit-font-smoothing: antialiased;
  user-select: none;
}
code, pre, .mono {
  font-family: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

/* 100vw x 100vh Infinite Interactive Canvas */
.canvas-viewport {
  position: fixed;
  inset: 0;
  width: 100vw;
  height: 100vh;
  overflow: hidden;
  background-color: var(--canvas-bg);
  background-image: radial-gradient(circle, var(--canvas-dot) 1.15px, transparent 1.15px);
  background-size: 20px 20px;
  cursor: grab;
  touch-action: none;
}
.canvas-viewport.dragging { cursor: grabbing; }

#topology-svg {
  width: 100%;
  height: 100%;
  display: block;
}

/* Floating Glass Pills */
.floating-pill {
  position: fixed;
  z-index: 30;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: var(--surface-glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid var(--border);
  border-radius: 11px;
  box-shadow: var(--shadow-sm);
  color: var(--text-strong);
}

.pill-title {
  top: 14px;
  left: 14px;
  height: 36px;
  padding: 0 6px 0 13px;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: -0.01em;
  max-width: min(310px, calc(100vw - 340px));
}
.title-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: var(--accent);
  flex-shrink: 0;
}
#flow-name {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.pill-actions {
  top: 14px;
  right: 14px;
  height: 36px;
  padding: 3px;
  gap: 2px;
  transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.18s ease;
}
body.drawer-open .pill-actions {
  opacity: 0;
  pointer-events: none;
  transform: translateX(12px);
}

.pill-btn {
  height: 28px;
  padding: 0 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--text);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  transition: background 0.14s ease, color 0.14s ease;
}
.pill-btn:hover {
  background: var(--surface-sub);
  color: var(--text-strong);
}
.pill-btn.active {
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}
.pill-btn.icon-only {
  width: 28px;
  padding: 0;
  justify-content: center;
}
.pill-btn.lang-btn {
  font-size: 11.5px;
  font-weight: 600;
  padding: 0 8px;
}
.pill-btn.mode-btn {
  font-size: 11.5px;
  font-weight: 600;
  padding: 0 9px;
  max-width: 170px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.chip-btn.compact {
  font-size: 11px;
  padding: 3px 8px;
}
.pill-sep {
  width: 1px;
  height: 16px;
  background: var(--border);
  margin: 0 2px;
}

.pill-zoom {
  bottom: 14px;
  left: 14px;
  height: 34px;
  padding: 3px;
  gap: 2px;
}
.zoom-val {
  min-width: 44px;
  text-align: center;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-muted);
  cursor: pointer;
  padding: 0 4px;
  border: none;
  background: transparent;
  font-family: inherit;
}
.zoom-val:hover { color: var(--text-strong); }

/* SVG Node & Edge Styles */
@keyframes dashFlow {
  to { stroke-dashoffset: -24; }
}
@keyframes dashFlowFast {
  to { stroke-dashoffset: -32; }
}

.edge-line {
  stroke: var(--edge);
  stroke-width: 1.75;
  fill: none;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.edge-line.edge-sim-active {
  stroke: var(--edge-active);
  stroke-width: 2.1;
  stroke-dasharray: 6 5;
  animation: dashFlow 1.4s linear infinite;
}
.edge-loop-return {
  stroke: var(--loop);
  stroke-width: 1.75;
  fill: none;
  stroke-dasharray: 5 4;
  opacity: 0.78;
}
.edge-loop-return.loop-hot {
  stroke-width: 2.3;
  opacity: 1;
  animation: dashFlow 1.1s linear infinite;
}
.edge-hook-link {
  stroke: var(--hook);
  stroke-width: 1.6;
  fill: none;
  stroke-dasharray: 5 4;
  opacity: 0.7;
  transition: stroke 0.2s, opacity 0.2s, stroke-width 0.2s;
}
.edge-hook-link.hook-fired {
  stroke: var(--hook-hot);
  stroke-width: 2.3;
  opacity: 1;
  animation: dashFlowFast 0.8s linear infinite;
}

.node-group { cursor: pointer; }
.node-card {
  transition: stroke 0.15s ease, stroke-width 0.15s ease, opacity 0.18s ease;
}
.node-group:hover .node-card-outline {
  stroke: var(--accent);
}
.node-selected .node-card-outline {
  stroke: var(--accent) !important;
  stroke-width: 2.2 !important;
}
.node-dimmed { opacity: 0.38; }

/* Slide-In Right Floating Edit Drawer (Hidden by Default) */
.edit-drawer {
  position: fixed;
  top: 14px;
  right: 14px;
  bottom: 14px;
  width: 396px;
  max-width: calc(100vw - 28px);
  z-index: 40;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  box-shadow: var(--shadow-lg);
  transform: translateX(calc(100% + 28px));
  transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
  user-select: text;
  overflow: hidden;
}
.edit-drawer.open {
  transform: translateX(0);
}

.drawer-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
  background: var(--surface);
  flex-shrink: 0;
}

.tab-bar {
  display: inline-flex;
  padding: 2px;
  border-radius: 9px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
  gap: 2px;
}
.tab-btn {
  height: 26px;
  padding: 0 11px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: var(--text-muted);
  font-family: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease;
}
.tab-btn:hover { color: var(--text-strong); }
.tab-btn.active {
  background: var(--surface);
  color: var(--text-strong);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.drawer-body {
  flex: 1;
  overflow-y: auto;
  padding: 14px;
  min-height: 0;
}
.tab-panel { display: none; }
.tab-panel.active { display: block; }

/* Form & Button Primitives inside Drawer */
.btn {
  height: 30px;
  padding: 0 10px;
  border-radius: 8px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
  color: var(--text-strong);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  transition: border-color 0.14s ease, background 0.14s ease, color 0.14s ease;
}
.btn:hover { border-color: var(--accent); color: var(--accent); }
.btn.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
  font-weight: 600;
}
.btn.primary:hover { filter: brightness(1.06); color: #ffffff; }
.btn.danger:hover { border-color: var(--hook-hot); color: var(--hook-hot); }
.btn.sm { height: 26px; padding: 0 8px; font-size: 11.5px; }

.btn-row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }

.form-field { display: flex; flex-direction: column; gap: 4px; margin-bottom: 10px; }
.form-field label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-muted);
  letter-spacing: 0.02em;
}
.form-field input, .form-field select, .form-field textarea {
  width: 100%;
  padding: 7px 9px;
  border-radius: 8px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
  color: var(--text-strong);
  font-size: 12px;
  font-family: "JetBrains Mono", ui-monospace, monospace;
}
.form-field textarea {
  min-height: 98px;
  resize: vertical;
  font-family: inherit;
  line-height: 1.48;
}
.form-field input:focus, .form-field select:focus, .form-field textarea:focus {
  outline: none;
  border-color: var(--accent);
}
.form-field select { font-family: inherit; cursor: pointer; }

/* Structured Picker & Selection Controls */
.seg-group {
  display: flex;
  padding: 2px;
  gap: 2px;
  border-radius: 9px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
}
.seg-group.grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}
.seg-btn {
  flex: 1;
  min-height: 27px;
  padding: 3px 8px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: var(--text-muted);
  font-family: inherit;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.14s ease, color 0.14s ease, box-shadow 0.14s ease;
  text-align: center;
}
.seg-btn:hover { color: var(--text-strong); }
.seg-btn.active {
  background: var(--surface);
  color: var(--text-strong);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}
.seg-btn.active.prim-agent { color: var(--agent); }
.seg-btn.active.prim-workflow { color: var(--workflow); }
.seg-btn.active.prim-tool { color: var(--gate-amber); }

.tool-add-group {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  padding: 5px 7px;
  margin-bottom: 12px;
  border-radius: 9px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
}
.tool-group-label {
  font-size: 9.5px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--gate-amber);
  padding: 0 4px 0 2px;
}

.chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}
.chip-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--surface-sub);
  color: var(--text-muted);
  font-family: inherit;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  transition: border-color 0.14s ease, background 0.14s ease, color 0.14s ease;
}
.chip-btn:hover { border-color: var(--accent); color: var(--text-strong); }
.chip-btn.active {
  background: var(--accent-soft);
  border-color: var(--accent);
  color: var(--accent);
}
.chip-btn .chip-dot {
  width: 6px;
  height: 6px;
  border-radius: 999px;
  background: currentColor;
  opacity: 0.72;
  flex-shrink: 0;
}
.chip-btn[data-domain="plan"] { --dom-fg: #0284c7; --dom-bg: rgba(2,132,199,0.11); }
.chip-btn[data-domain="build"] { --dom-fg: #4f46e5; --dom-bg: rgba(79,70,229,0.11); }
.chip-btn[data-domain="optimize"] { --dom-fg: #d97706; --dom-bg: rgba(217,119,6,0.12); }
.chip-btn[data-domain="verify"] { --dom-fg: #059669; --dom-bg: rgba(5,150,105,0.11); }
.chip-btn[data-domain="research"] { --dom-fg: #7c3aed; --dom-bg: rgba(124,58,237,0.11); }
[data-theme="dark"] .chip-btn[data-domain="plan"] { --dom-fg: #38bdf8; }
[data-theme="dark"] .chip-btn[data-domain="build"] { --dom-fg: #818cf8; }
[data-theme="dark"] .chip-btn[data-domain="optimize"] { --dom-fg: #fbbf24; }
[data-theme="dark"] .chip-btn[data-domain="verify"] { --dom-fg: #34d399; }
[data-theme="dark"] .chip-btn[data-domain="research"] { --dom-fg: #a78bfa; }
.chip-btn[data-domain] .chip-dot { background: var(--dom-fg, var(--text-muted)); opacity: 0.9; }
.chip-btn[data-domain]:hover {
  border-color: var(--dom-fg, var(--accent));
  color: var(--text-strong);
}
.chip-btn[data-domain].active {
  background: var(--dom-bg, var(--accent-soft));
  border-color: var(--dom-fg, var(--accent));
  color: var(--dom-fg, var(--accent));
}

.picker-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  border-radius: 10px;
  background: var(--surface);
  border: 1px solid var(--border);
}
.picker-sub-label {
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-muted);
  letter-spacing: 0.02em;
}
.picker-desc {
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.4;
}
.ref-preview-chip {
  padding: 6px 9px;
  border-radius: 7px;
  background: var(--surface-sub);
  border: 1px dashed var(--border-strong);
  color: var(--text-muted);
  font-size: 11px;
  line-height: 1.4;
  overflow-wrap: anywhere;
  user-select: all;
}
.cond-preview-chip {
  padding: 5px 8px;
  border-radius: 7px;
  background: var(--surface-sub);
  border: 1px dashed var(--border);
  color: var(--text-muted);
  font-size: 11px;
  overflow-wrap: anywhere;
}
.cond-det-row {
  display: flex;
  gap: 6px;
  align-items: center;
}
.cond-det-row select { flex: 1; min-width: 0; }
.cond-det-row input[type="number"] {
  width: 72px;
  flex-shrink: 0;
  text-align: center;
}
.glob-add-row {
  display: flex;
  gap: 6px;
  align-items: center;
}
.glob-add-row input { flex: 1; }

.stepper {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 3px;
  width: fit-content;
}
.stepper-btn {
  width: 28px;
  height: 28px;
  border: 1px solid var(--border);
  border-radius: 7px;
  background: var(--surface);
  color: var(--text-strong);
  font-size: 15px;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.stepper-btn:hover { border-color: var(--accent); color: var(--accent); }
.stepper input[type="number"] {
  width: 54px;
  text-align: center;
  border: none;
  background: transparent;
  padding: 4px 2px;
  font-weight: 700;
  font-size: 13px;
  color: var(--text-strong);
}

.ref-chip-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 8px;
}
.ref-chip-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 7px 9px;
  border-radius: 9px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
}
.ref-chip-card.editing {
  border-color: var(--accent);
  background: var(--accent-soft);
}
.ref-chip-info {
  min-width: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 2px;
  cursor: pointer;
}
.ref-chip-top {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}
.prim-tag {
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.06em;
  padding: 1px 5px;
  border-radius: 4px;
  text-transform: uppercase;
}
.prim-tag.agent { background: var(--agent-soft); color: var(--agent); }
.prim-tag.workflow { background: var(--workflow-soft); color: var(--workflow); }
.prim-tag.tool { background: var(--gate-amber-bg); color: var(--gate-amber); }
.ref-chip-name {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-strong);
  overflow-wrap: anywhere;
}
.ref-chip-sub {
  font-size: 10.5px;
  color: var(--text-muted);
  overflow-wrap: anywhere;
}
.ref-chip-actions {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex-shrink: 0;
}
.icon-btn {
  width: 24px;
  height: 24px;
  padding: 0;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.icon-btn:hover { border-color: var(--accent); color: var(--accent); }
.icon-btn.danger:hover { border-color: var(--hook-hot); color: var(--hook-hot); }
.icon-btn:disabled { opacity: 0.35; cursor: default; pointer-events: none; }

.hint-box {
  font-size: 11.5px;
  color: var(--text-muted);
  background: var(--surface-sub);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
  margin-bottom: 12px;
}
.field-error {
  font-size: 11.5px;
  color: var(--hook-hot);
  margin-top: 8px;
  padding: 7px 9px;
  border-radius: 8px;
  background: rgba(244, 63, 94, 0.10);
  border: 1px solid rgba(244, 63, 94, 0.28);
}

/* Simulate Tab */
.sim-grid { display: flex; flex-direction: column; gap: 11px; }
.sim-row { display: flex; flex-direction: column; gap: 4px; }
.sim-row-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-strong);
}
.sim-row input[type="range"] { width: 100%; accent-color: var(--accent); }
.toggle-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 7px 10px;
  border-radius: 8px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
  font-size: 12px;
  color: var(--text-strong);
  cursor: pointer;
}
.toggle-row input[type="checkbox"] { accent-color: var(--accent); width: 15px; height: 15px; }
.sim-trace {
  margin-top: 10px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
  font-size: 11.5px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.trace-badge {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 5px;
  font-weight: 700;
  font-size: 10px;
  margin-right: 6px;
}
.trace-fire { background: rgba(244, 63, 94, 0.16); color: var(--hook-hot); }
.trace-ok { background: rgba(16, 185, 129, 0.16); color: var(--hook); }
.trace-loop { background: rgba(245, 158, 11, 0.16); color: var(--loop); }

/* FLOW.md Tab */
.md-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
  font-size: 12px;
  color: var(--text-muted);
}
.md-pre {
  margin: 0 0 12px;
  padding: 12px;
  max-height: calc(100vh - 220px);
  overflow: auto;
  border-radius: 9px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
  color: var(--text-strong);
  font-size: 11.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.toast {
  position: fixed;
  bottom: 18px;
  left: 50%;
  transform: translateX(-50%);
  padding: 7px 14px;
  border-radius: 9px;
  background: var(--surface);
  border: 1px solid var(--accent);
  color: var(--text-strong);
  font-size: 12px;
  font-weight: 600;
  box-shadow: var(--shadow-lg);
  z-index: 90;
  display: none;
}
.toast.show { display: block; }

/* Static no-JS SSR fallback (hidden immediately on hydration) */
.ssr-fallback {
  max-width: 760px;
  margin: 64px auto 24px;
  padding: 16px 20px;
  border-radius: 12px;
  background: var(--surface);
  border: 1px solid var(--border);
  box-shadow: var(--shadow-sm);
}
.ssr-provenance-pills { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
.prov-pill {
  display: inline-flex;
  align-items: center;
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--surface-sub);
  border: 1px solid var(--border);
}
.ssr-hidden { display: none; }

@media (max-width: 760px) {
  .pill-title { top: 10px; left: 10px; max-width: calc(100vw - 270px); }
  .pill-actions { top: 10px; right: 10px; gap: 1px; }
  .pill-btn { padding: 0 7px; font-size: 11.5px; }
  .pill-btn.mode-btn { max-width: 120px; }
  .pill-zoom { bottom: 10px; left: 10px; }
  .edit-drawer { top: 10px; right: 10px; bottom: 10px; width: calc(100vw - 20px); }
}

/* Embedded host mode (iframe inside DeepStudio): hide chrome duplicated by outer frame */
html[data-embedded="true"] .pill-title {
  padding: 3px;
}
html[data-embedded="true"] #pill-title .title-dot,
html[data-embedded="true"] #flow-name,
html[data-embedded="true"] #pill-title .pill-sep,
html[data-embedded="true"] #btn-prov-mode,
html[data-embedded="true"] #btn-theme,
html[data-embedded="true"] #btn-exec-mode ~ .pill-sep {
  display: none;
}
"""


_JS_TEMPLATE = r"""
(function () {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const IR_SCRIPT_ID = "agpkg-flow-ir";
  const CATALOG_SCRIPT_ID = "agpkg-flow-catalog";
  const RUNTIME_CATALOG_SCRIPT_ID = "agpkg-flow-runtime-catalog";
  const NAME_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
  const LIKELY_SECRET_RE =
    /^(?:sk-|gh[opusr]_|github_pat_|AIza[0-9A-Za-z_-]{10}|AKIA[0-9A-Z]{16}|hf_|xox[baprs]-|bearer\s+)/i;
  const EXEC_MODES = ["auto", "cross-harness", "native-subagent"];
  const DEFAULT_MAIN_ENTRY = "主代理规划、拆解任务并动态路由";
  const DEFAULT_MAIN_EXIT = "主代理汇总成果、裁决冲突并最终交付";

  const I18N = {
    zh: {
      editBtn: "编辑",
      editBtnTitle: "打开/收起编辑抽屉",
      provFull: "完整",
      provCompact: "精简",
      provTitle: "切换完整/精简来源",
      langBtn: "中文",
      langTitle: "切换 中文 / English",
      themeTitle: "切换浅色/深色主题",
      zoomOutTitle: "缩小",
      zoomResetTitle: "重置缩放",
      zoomInTitle: "放大",
      zoomFit: "适配",
      zoomFitTitle: "自适应画布",
      tabEdit: "编辑",
      tabSim: "模拟",
      closeTitle: "关闭 (Esc)",
      simActive: "在画布上高亮模拟路径",
      simIter: "循环迭代",
      simTests: "tests_failed (pytest 失败)",
      simNl: "NL / main_agent 条件匹配",
      simNoHooks: "所有无条件步骤执行；未触发任何钩子。",
      simLinesUnit: " 行",
      simFilesUnit: " 个文件",
      mdRefStyle: "引用格式",
      mdRaw: "保留源码格式",
      mdCanonical: "标准四级坐标",
      mdCompact: "紧凑域式",
      mdCopy: "复制",
      mdDownloadMd: "下载 .flow.md",
      mdDownloadHtml: "下载 .html",
      copiedMd: "已复制 FLOW.md",
      downloadedPrefix: "已下载 ",
      execModeAuto: "自动 (auto)",
      execModeCross: "跨工具协同 (cross-harness)",
      execModeNative: "原生子代理 (native-subagent)",
      execModePillAuto: "模式: 自动",
      execModePillCross: "模式: 跨工具",
      execModePillNative: "模式: 原生子代理",
      execModeHintAuto: "自动检测已配置 API 与 CLI；无可用外部 CLI 时安全回退为原生子代理。",
      execModeHintCross: "强制使用隔离跨工具工作区 CLI/API（claude/codex/agy/dsh/opencode）。",
      execModeHintNative: "直接生成原生子代理委托计划，无需外部 API 或 CLI 配置。",
      execModeLabel: "执行模式 (execution_mode)",
      execModeSwitched: "执行模式已切换为：",
      addStep: "+ 步骤",
      addChain: "+ 串联",
      flowMeta: "流程元信息",
      toolLabel: "工具",
      addGate: "+ 闸门",
      addLoop: "+ 循环",
      addParallel: "+ 并行",
      addHook: "+ 钩子",
      metaHint: "点击画布中的任意节点即可编辑，或在下方配置流程元信息与执行模式。",
      flowName: "流程名称",
      mainEntryLabel: "起点 · 主代理职责 (main_entry)",
      mainExitLabel: "终点 · 主代理职责 (main_exit)",
      mainEntryBadge: "起点 · 主代理",
      mainExitBadge: "终点 · 主代理",
      dagWaveBadge: "并发波次",
      afterDepsLabel: "前置依赖步骤 (after，逗号分隔兄弟步骤 ID)",
      afterDepsPlaceholder: "可选，如 coder, verifier",
      provenance: "血统坐标 (kind::source::name::branch)",
      description: "流程描述",
      applyMeta: "应用元信息",
      invalidFlowName: "无效的流程名称",
      invalidProv: "血统坐标格式必须为 <kind>::<source>::<name>::<branch>",
      updatedMeta: "已更新流程元信息",
      stepId: "步骤 ID",
      maxIters: "最大迭代次数 (1..50)",
      untilCond: "退出条件 (until)",
      maxConc: "最大并发数 (1..16)",
      mergeStrategy: "合并策略",
      failFast: "分支失败时立即中止 (fail_fast)",
      chainedSteps: "串联步骤（至少 2 项）",
      stepTarget: "步骤目标",
      harnessLabel: "执行工具 / 子代理 (Harness / Subagent)",
      harnessPlaceholder: "可选（留空跟随流程默认）",
      harnessDefaultChip: "默认",
      modelLabel: "模型覆盖 (Model，可选)",
      modelPlaceholder: "输入或选择模型，如 cursor/gpt-6.3-astra@1m",
      modelProfileLabel: "模型配置档 (Model Profile，可选)",
      modelProfilePlaceholder: "可选配置档名称",
      fallbackLabel: "备选工具链 (逗号分隔)",
      writeScopesLabel: "写入范围 (Write Scopes，逗号分隔)",
      whenCondLabel: "触发条件 (When，可选)",
      applyBtn: "应用",
      deleteBtn: "删除",
      addChildBtn: "+ 子步骤",
      cannotDeleteLast: "流程或循环中至少保留一个步骤",
      savedPrefix: "已保存 ",
      movedUp: "已上移步骤",
      movedDown: "已下移步骤",
      deletedPrefix: "已删除 ",
      addedStep: "已添加步骤 ",
      addedChain: "已添加串联 ",
      addedGate: "已添加闸门 ",
      addedLoop: "已添加循环 ",
      addedParallel: "已添加并行 ",
      addedHook: "已添加钩子 ",
      hookId: "钩子 ID",
      triggerEvent: "触发时机 (on:)",
      whenCond: "触发条件 (when)",
      runSteps: "执行目标（至少 1 项）",
      recipeLabel: "配方",
      customFlowPlaceholder: "自定义或嵌套 .flow.md...",
      roleAll: "全部",
      gateFreezeHint: "在编辑前锁定匹配文件/通配符，防止测试或评测被篡改。",
      gateVerifyHint: "继续执行前运行确定性校验（测试、静态检查、锁定文件校验）。",
      gateCheckpointHint: "保存确定性工作区检查点以便安全回滚恢复。",
      gateRollbackHint: "将工作区更改恢复到上一个通过验证的检查点。",
      hookAfterIter: "每轮循环结束后触发（适合 diff 规模或质量检查）。",
      hookAfterStep: "任意顶层或嵌套步骤完成后立即触发。",
      hookBeforePromote: "在最终采纳或提交成果前触发一次。",
      hookOnDiffChanged: "当步骤修改工作树文件时触发。"
    },
    en: {
      editBtn: "Edit",
      editBtnTitle: "Toggle editor drawer",
      provFull: "Full",
      provCompact: "Compact",
      provTitle: "Toggle full/compact provenance",
      langBtn: "EN",
      langTitle: "Switch Chinese / English",
      themeTitle: "Toggle Light / Dark",
      zoomOutTitle: "Zoom out",
      zoomResetTitle: "Reset zoom",
      zoomInTitle: "Zoom in",
      zoomFit: "Fit",
      zoomFitTitle: "Fit to viewport",
      tabEdit: "Edit",
      tabSim: "Simulate",
      closeTitle: "Close (Esc)",
      simActive: "Highlight simulation on canvas",
      simIter: "loop iter",
      simTests: "tests_failed (pytest fails)",
      simNl: "NL / main_agent match",
      simNoHooks: "All unconditional steps execute; no hooks fired.",
      simLinesUnit: " lines",
      simFilesUnit: " files",
      mdRefStyle: "Ref style",
      mdRaw: "Preserve source",
      mdCanonical: "Canonical 4-level",
      mdCompact: "Compact domain",
      mdCopy: "Copy",
      mdDownloadMd: "Download .flow.md",
      mdDownloadHtml: "Download .html",
      copiedMd: "Copied FLOW.md",
      downloadedPrefix: "Downloaded ",
      execModeAuto: "Auto (auto)",
      execModeCross: "Cross-Harness (cross-harness)",
      execModeNative: "Native Subagent (native-subagent)",
      execModePillAuto: "Mode: Auto",
      execModePillCross: "Mode: Cross",
      execModePillNative: "Mode: Native",
      execModeHintAuto:
        "Uses external CLI/API when configured; falls back cleanly to native subagents otherwise.",
      execModeHintCross: "Enforces isolated cross-harness CLI/API execution.",
      execModeHintNative:
        "Emits a structured native-subagent delegation plan without external API/CLI calls.",
      execModeLabel: "Execution Mode (execution_mode)",
      execModeSwitched: "Execution mode: ",
      addStep: "+ Step",
      addChain: "+ Chain",
      flowMeta: "Flow Meta",
      toolLabel: "Tool",
      addGate: "+ Gate",
      addLoop: "+ Loop",
      addParallel: "+ Parallel",
      addHook: "+ Hook",
      metaHint:
        "Click any node on the canvas to edit it, or update flow metadata & execution mode below.",
      flowName: "Flow Name",
      mainEntryLabel: "Start · Main Agent (main_entry)",
      mainExitLabel: "End · Main Agent (main_exit)",
      mainEntryBadge: "START · MAIN AGENT",
      mainExitBadge: "END · MAIN AGENT",
      dagWaveBadge: "PARALLEL WAVE",
      afterDepsLabel: "After Dependencies (comma-separated sibling IDs)",
      afterDepsPlaceholder: "optional, e.g. coder, verifier",
      provenance: "Provenance (kind::source::name::branch)",
      description: "Description",
      applyMeta: "Apply Metadata",
      invalidFlowName: "Invalid flow name",
      invalidProv: "Provenance must be <kind>::<source>::<name>::<branch>",
      updatedMeta: "Updated flow metadata",
      stepId: "Step ID",
      maxIters: "Max Iterations (1..50)",
      untilCond: "Until Condition",
      maxConc: "Max Concurrency (1..16)",
      mergeStrategy: "Merge Strategy",
      failFast: "Fail fast on branch failure",
      chainedSteps: "Chained Steps (min 2)",
      stepTarget: "Step Target",
      harnessLabel: "Harness / Subagent (optional)",
      harnessPlaceholder: "optional (inherit flow default)",
      harnessDefaultChip: "Default",
      modelLabel: "Model (optional)",
      modelPlaceholder: "Select or enter model id (e.g. cursor/gpt-6.3-astra@1m)",
      modelProfileLabel: "Model Profile (optional)",
      modelProfilePlaceholder: "optional profile",
      fallbackLabel: "Fallback Harnesses (comma-separated)",
      writeScopesLabel: "Write Scopes (comma-separated)",
      whenCondLabel: "When Condition (optional)",
      applyBtn: "Apply",
      deleteBtn: "Delete",
      addChildBtn: "+ Child",
      cannotDeleteLast: "Cannot delete the last step in a flow or loop",
      savedPrefix: "Saved ",
      movedUp: "Moved step up",
      movedDown: "Moved step down",
      deletedPrefix: "Deleted ",
      addedStep: "Added step ",
      addedChain: "Added chain ",
      addedGate: "Added gate ",
      addedLoop: "Added loop ",
      addedParallel: "Added parallel ",
      addedHook: "Added hook ",
      hookId: "Hook ID",
      triggerEvent: "Trigger Event (on:)",
      whenCond: "When Condition",
      runSteps: "Run Steps (min 1)",
      recipeLabel: "Recipe",
      customFlowPlaceholder: "Custom / nested .flow.md...",
      roleAll: "All",
      gateFreezeHint:
        "Locks matching files/globs before edits so tests and evals stay immutable.",
      gateVerifyHint:
        "Runs deterministic verification (tests, lint, frozen-file checks) before proceeding.",
      gateCheckpointHint: "Saves a deterministic workspace checkpoint for safe recovery.",
      gateRollbackHint: "Reverts workspace changes back to the last verified checkpoint.",
      hookAfterIter: "Runs after each loop iteration (ideal for diff-size or quality guards).",
      hookAfterStep: "Runs immediately after any top-level or nested step completes.",
      hookBeforePromote: "Runs once right before promoting or shipping the final flow result.",
      hookOnDiffChanged: "Runs whenever a step modifies files in the working tree."
    }
  };

  function validateModelJS(raw) {
    if (raw === null || raw === undefined) return null;
    const cleaned = String(raw).trim();
    if (!cleaned) return null;
    if (cleaned.startsWith("-") || /[\s\x00-\x1f\x7f]/.test(cleaned)) {
      throw new Error(
        "Invalid model '" + cleaned + "' (spaces, leading '-', or control chars disallowed)"
      );
    }
    if (LIKELY_SECRET_RE.test(cleaned)) {
      throw new Error("Refusing to store a raw secret token as a model name");
    }
    return cleaned;
  }
  const BRACKET_REF_RE = /^\[([^\]]*)\](.*)$/;
  const GATE_OPS = new Set(["freeze", "verify", "checkpoint", "rollback"]);
  const GATE_OP_LIST = ["freeze", "verify", "checkpoint", "rollback"];
  function getGateHint(op) {
    if (op === "freeze") return t("gateFreezeHint");
    if (op === "verify") return t("gateVerifyHint");
    if (op === "checkpoint") return t("gateCheckpointHint");
    if (op === "rollback") return t("gateRollbackHint");
    return "";
  }
  function getHookTriggerHint(trig) {
    if (trig === "after_loop_iter") return t("hookAfterIter");
    if (trig === "after_step") return t("hookAfterStep");
    if (trig === "before_promote") return t("hookBeforePromote");
    if (trig === "on_diff_changed") return t("hookOnDiffChanged");
    return "";
  }
  const FREEZE_PRESETS = ["tests/**", "evaluator.py", "bench/**", "corpus/**"];
  const DOMAIN_ORDER = ["plan", "build", "optimize", "verify", "research"];
  const HOOK_TRIGGERS = [
    "after_loop_iter",
    "after_step",
    "before_promote",
    "on_diff_changed"
  ];
  const DET_METRIC_RE = new RegExp(
    "^(diff_lines|files_changed|every_n_iters|iter|iterations|exit_code|" +
    "tests_failed_count|changed_files|added_lines|deleted_lines)" +
    "\\s*(==|!=|>=|<=|>|<)\\s*(-?\\d+)$"
  );
  const DET_BOOL_RE = new RegExp(
    "^(?:(?:not\\s+|!)\\s*)?" +
    "(?:tests_failed|tests_passed|verify_passed|verify_failed|diff_changed|" +
    "always|true|false|" +
    "(?:all\\s+)?(?:pytest|tests|build|lint|ruff)\\s+" +
    "(?:pass(?:es)?|fail(?:s|ed)?))$",
    "i"
  );
  const NL_PREFIX_RE = /^(?:main_agent|judge)\s*:\s*(.+)$/i;

  const PROV_STYLE = {
    plan:     { fg: "#0284c7", fgDark: "#38bdf8", bg: "rgba(2,132,199,0.10)" },
    build:    { fg: "#4f46e5", fgDark: "#818cf8", bg: "rgba(79,70,229,0.10)" },
    optimize: { fg: "#d97706", fgDark: "#fbbf24", bg: "rgba(217,119,6,0.11)" },
    verify:   { fg: "#059669", fgDark: "#34d399", bg: "rgba(5,150,105,0.10)" },
    research: { fg: "#7c3aed", fgDark: "#a78bfa", bg: "rgba(124,58,237,0.10)" },
    general:  { fg: "#475569", fgDark: "#94a3b8", bg: "rgba(100,116,139,0.11)" },
    flow:     { fg: "#475569", fgDark: "#94a3b8", bg: "rgba(100,116,139,0.11)" }
  };

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== undefined && v !== null) node.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs, text) {
    const node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v !== undefined && v !== null) node.setAttribute(k, String(v));
      }
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function safeJsonForScript(obj) {
    return JSON.stringify(obj, null, 2)
      .replace(/&/g, "\\u0026")
      .replace(/</g, "\\u003c")
      .replace(/>/g, "\\u003e")
      .replace(/\u2028/g, "\\u2028")
      .replace(/\u2029/g, "\\u2029");
  }

  /* Deterministic text wrapping & width estimation (never truncates with ellipsis) */
  function estimateTextWidth(text, fontSize, isMono) {
    const factor = isMono ? 0.62 : 0.56;
    return String(text || "").length * fontSize * factor;
  }

  function wrapTextLines(text, maxChars) {
    const raw = String(text || "").trim();
    if (!raw) return [];
    const limit = Math.max(12, maxChars);
    const words = raw.split(/\s+/);
    const lines = [];
    let current = "";
    for (let i = 0; i < words.length; i++) {
      const w = words[i];
      if (!current) {
        if (w.length <= limit) {
          current = w;
        } else {
          let rem = w;
          while (rem.length > limit) {
            lines.push(rem.slice(0, limit));
            rem = rem.slice(limit);
          }
          current = rem;
        }
      } else if (current.length + 1 + w.length <= limit) {
        current += " " + w;
      } else {
        lines.push(current);
        if (w.length <= limit) {
          current = w;
        } else {
          let rem = w;
          while (rem.length > limit) {
            lines.push(rem.slice(0, limit));
            rem = rem.slice(limit);
          }
          current = rem;
        }
      }
    }
    if (current) lines.push(current);
    return lines;
  }

  function isGateRef(ref) {
    return Boolean(ref && ref.primitive === "tool" && ref.tool_kind === "gate");
  }

  function isToolRef(ref) {
    return Boolean(ref && ref.primitive === "tool");
  }

  function refBadgeLabel(ref) {
    if (isGateRef(ref)) return "TOOL \u00b7 GATE";
    return (ref && ref.primitive === "workflow") ? "WORKFLOW" : "AGENT";
  }

  function refTarget(ref) {
    const prefix = "[" + ref.primitive + "] ";
    const canon = ref.canonical || ref.raw || "";
    return canon.startsWith(prefix) ? canon.slice(prefix.length) : canon;
  }

  function refMainLabel(ref) {
    if (isGateRef(ref) && ref.gate_op) return ref.gate_op;
    if (ref.nested_flow_path) {
      return ref.name || ref.nested_flow_path.split("/").pop().replace(/\.flow\.md$/, "");
    }
    return ref.name || refTarget(ref);
  }

  function refSourceBreadcrumb(ref) {
    if (isToolRef(ref)) return "";
    if (ref.nested_flow_path) return ref.nested_flow_path;
    if (ref.source && ref.branch) return ref.source + " \u00b7 " + ref.branch;
    if (ref.source) return ref.source;
    return "";
  }

  function parseFlowRefJS(rawInput) {
    const cleaned = String(rawInput || "").trim();
    if (!cleaned) throw new Error("FlowRef cannot be empty");

    const acceptedPrimitives = ["agent", "workflow", "tool"];
    if (!cleaned.startsWith("[")) {
      throw new Error("FlowRef must start with '[agent] ', '[workflow] ', or '[tool] '");
    }
    const bm = BRACKET_REF_RE.exec(cleaned);
    if (!bm) throw new Error("Unclosed '[' primitive prefix");
    const primitive = bm[1].trim();
    if (!acceptedPrimitives.includes(primitive)) {
      throw new Error("Invalid primitive '" + primitive + "' (expected agent, workflow, or tool)");
    }
    const rest = bm[2];
    if (!rest || !rest.trim()) throw new Error("Empty target in FlowRef");
    if (!/^\s/.test(rest)) {
      throw new Error("Expected whitespace after '[" + primitive + "]'");
    }
    const target = rest.trim();
    if (target.startsWith(":")) {
      throw new Error("Unexpected leading ':' in target");
    }

    function parseGateCall(gateTarget) {
      const m = /^([a-z0-9_-]+)(?:\((.*)\))?$/.exec(gateTarget);
      if (!m || !GATE_OPS.has(m[1])) {
        throw new Error("Invalid gate op (allowed: freeze, verify, checkpoint, rollback)");
      }
      const gateOp = m[1];
      let gateArgs = [];
      if (m[2] !== undefined) {
        if (!m[2].trim()) throw new Error("Empty gate argument list");
        gateArgs = m[2].split(",").map(function (a) {
          const c = a.trim();
          if (!c) throw new Error("Empty gate argument");
          if (/[\x00\n\r]/.test(c)) {
            throw new Error("Invalid control character in gate argument");
          }
          if (gateOp === "freeze") {
            const norm = c.replace(/\\/g, "/");
            if (norm.startsWith("/") || norm.split("/").includes("..")) {
              throw new Error("Unsafe freeze path: " + c);
            }
          }
          return c;
        });
      }
      const canonical = gateArgs.length
        ? "[tool] gate::" + gateOp + "(" + gateArgs.join(", ") + ")"
        : "[tool] gate::" + gateOp;
      return {
        raw: canonical,
        primitive: "tool",
        tool_kind: "gate",
        provenance_kind: null,
        source: null,
        name: null,
        branch: null,
        role: null,
        gate_op: gateOp,
        gate_args: gateArgs,
        nested_flow_path: null,
        canonical: canonical
      };
    }

    if (primitive === "tool") {
      if (target.startsWith("gate::")) {
        const gateTarget = target.slice(6).trim();
        if (!gateTarget) throw new Error("Empty gate op in [tool] gate::");
        return parseGateCall(gateTarget);
      }
      const gm = /^([a-z0-9_-]+)(?:\((.*)\))?$/.exec(target);
      if (gm && GATE_OPS.has(gm[1])) {
        return parseGateCall(target);
      }
      throw new Error(
        "Invalid [tool] target '" + target + "' (expected gate::<op> or <op>)"
      );
    }

    const isPath = target.endsWith(".flow.md") || target.endsWith(".md") ||
      target.startsWith("./") || target.startsWith("../") || target.includes("/");
    if (isPath) {
      if (primitive !== "workflow") {
        throw new Error("Nested .flow.md path is only allowed on [workflow]");
      }
      if (
        !target.endsWith(".flow.md") ||
        target.startsWith("/") ||
        /[\s\x00]/.test(target)
      ) {
        throw new Error("Nested workflow path must be a relative .flow.md path");
      }
      const baseName = target.split("/").pop().replace(/\.flow\.md$/, "");
      const canonical = "[workflow] " + target;
      return {
        raw: canonical,
        primitive: "workflow",
        tool_kind: null,
        provenance_kind: null,
        source: null,
        name: NAME_RE.test(baseName) ? baseName : null,
        branch: null,
        role: null,
        gate_op: null,
        gate_args: [],
        nested_flow_path: target,
        canonical: canonical
      };
    }

    let role = null;
    let body = target;
    if (target.includes("@")) {
      const idx = target.indexOf("@");
      body = target.slice(0, idx).trim();
      const roleRaw = target.slice(idx + 1).trim();
      if (!body || !roleRaw || roleRaw.includes("@") || !NAME_RE.test(roleRaw)) {
        throw new Error("Invalid @role suffix");
      }
      role = roleRaw;
    }

    const parts = body.split("::").map(function (p) { return p.trim(); });
    if (parts.some(function (p) { return !p; })) {
      throw new Error("Empty coordinate segment");
    }

    let provKind = null, source = null, name = null, branch = null;
    if (parts.length === 1) {
      name = parts[0];
    } else if (parts.length === 2) {
      provKind = parts[0];
      name = parts[1];
    } else if (parts.length === 4) {
      provKind = parts[0];
      source = parts[1];
      name = parts[2];
      branch = parts[3];
    } else {
      throw new Error("Expected <name>, <kind>::<name>, or <kind>::<source>::<name>::<branch>");
    }

    for (const seg of [provKind, source, name, branch]) {
      if (seg !== null && !NAME_RE.test(seg)) {
        throw new Error("Invalid segment '" + seg + "'");
      }
    }

    let base = name;
    if (provKind && source && branch) {
      base = provKind + "::" + source + "::" + name + "::" + branch;
    } else if (provKind) {
      base = provKind + "::" + name;
    }
    if (role) base += "@" + role;
    const canonical = "[" + primitive + "] " + base;
    return {
      raw: canonical,
      primitive: primitive,
      tool_kind: null,
      provenance_kind: provKind,
      source: source,
      name: name,
      branch: branch,
      role: role,
      gate_op: null,
      gate_args: [],
      nested_flow_path: null,
      canonical: canonical
    };
  }

  function isDetClause(c) {
    const s = c.trim();
    return Boolean(s) && (DET_METRIC_RE.test(s) || DET_BOOL_RE.test(s));
  }

  function isStructuredClause(c) {
    const s = c.trim();
    return isDetClause(s) || NL_PREFIX_RE.test(s);
  }

  function parseConditionJS(rawInput) {
    const cleaned = String(rawInput || "").trim();
    if (!cleaned) throw new Error("Condition expression cannot be empty");
    const hasUAnd = /\s+AND\s+|\s*&&\s*/.test(cleaned);
    const hasUOr = /\s+OR\s+|\s*\|\|\s*/.test(cleaned);
    if (hasUAnd && hasUOr) {
      throw new Error("Mixed AND/OR combinators are not allowed");
    }

    let combinator = "single";
    let clauses = [cleaned];
    if (hasUAnd) {
      clauses = cleaned.split(/\s+AND\s+|\s*&&\s*/).map(function (c) { return c.trim(); });
      combinator = "and";
    } else if (hasUOr) {
      clauses = cleaned.split(/\s+OR\s+|\s*\|\|\s*/).map(function (c) { return c.trim(); });
      combinator = "or";
    } else {
      const lAnd = cleaned.split(/\s+and\s+/).map(function (c) { return c.trim(); });
      const lOr = cleaned.split(/\s+or\s+/).map(function (c) { return c.trim(); });
      if (lAnd.length > 1 && lOr.length === 1 && lAnd.every(isStructuredClause)) {
        clauses = lAnd;
        combinator = "and";
      } else if (lOr.length > 1 && lAnd.length === 1 && lOr.every(isStructuredClause)) {
        clauses = lOr;
        combinator = "or";
      }
    }

    if (clauses.some(function (c) { return !c; })) {
      throw new Error("Empty clause in condition");
    }

    const detExprs = [];
    const nlClauses = [];
    for (const c of clauses) {
      if (isDetClause(c)) {
        detExprs.push(c);
      } else {
        const m = NL_PREFIX_RE.exec(c);
        if (m) {
          const txt = m[1].trim();
          if (!txt) throw new Error("Empty NL clause");
          nlClauses.push(txt);
        } else {
          nlClauses.push(c);
        }
      }
    }
    if (detExprs.length + nlClauses.length === 1) combinator = "single";
    return {
      raw: cleaned,
      deterministic_exprs: detExprs,
      nl_clauses: nlClauses,
      combinator: combinator
    };
  }

  /* Deterministic Canonical FLOW.md Serializer matching agpkg.flow.parser.format_flow_md */
  function refCompact(ref) {
    if (ref.primitive === "tool") {
      return ref.canonical || ref.raw;
    }
    if (ref.nested_flow_path) return "[workflow] " + ref.nested_flow_path;
    if (ref.name) {
      const kindPrefix = ref.provenance_kind ? (ref.provenance_kind + "::") : "";
      const roleSuffix = ref.role ? ("@" + ref.role) : "";
      return "[" + ref.primitive + "] " + kindPrefix + ref.name + roleSuffix;
    }
    return ref.canonical || ref.raw;
  }

  function formatCodeSpan(text) {
    const s = String(text);
    if (!s.includes("`")) return "`" + s + "`";
    let ticks = "``";
    while (s.includes(ticks)) ticks += "`";
    if (s.startsWith("`") || s.endsWith("`") || s.startsWith(" ") || s.endsWith(" ")) {
      return ticks + " " + s + " " + ticks;
    }
    return ticks + s + ticks;
  }

  function formatRefMd(ref, canonicalRefs, compactRefs) {
    if (canonicalRefs) return formatCodeSpan(ref.canonical);
    if (compactRefs) return formatCodeSpan(refCompact(ref));
    return formatCodeSpan(ref.raw);
  }

  function hasUnbalancedBracketsJS(text) {
    let depth = 0;
    for (let i = 0; i < text.length; i++) {
      if (text[i] === "[") depth += 1;
      else if (text[i] === "]") {
        if (depth === 0) return true;
        depth -= 1;
      }
    }
    return depth !== 0;
  }

  function formatScopeTokenJS(scope) {
    const s = String(scope);
    if (
      !s ||
      s !== s.trim() ||
      s.indexOf(",") !== -1 ||
      s.indexOf('"') !== -1 ||
      s.indexOf("\\") !== -1 ||
      s.indexOf("`") !== -1 ||
      hasUnbalancedBracketsJS(s)
    ) {
      return JSON.stringify(s);
    }
    return s;
  }

  function formatScopeListJS(scopes) {
    return (scopes || []).map(formatScopeTokenJS).join(", ");
  }

  function parseScopeListJS(rawVal) {
    let cleaned = String(rawVal || "").trim();
    if (cleaned.startsWith("[") && cleaned.endsWith("]")) {
      cleaned = cleaned.slice(1, -1).trim();
    }
    if (!cleaned) return [];
    const parts = [];
    let start = 0;
    let i = 0;
    let parenDepth = 0;
    let bracketDepth = 0;
    while (i < cleaned.length) {
      const ch = cleaned[i];
      if (ch === '"') {
        i += 1;
        while (i < cleaned.length) {
          if (cleaned[i] === "\\") {
            i += 2;
            continue;
          }
          if (cleaned[i] === '"') {
            i += 1;
            break;
          }
          i += 1;
        }
        continue;
      }
      if (ch === "(") {
        parenDepth += 1;
      } else if (ch === ")") {
        parenDepth = Math.max(0, parenDepth - 1);
      } else if (ch === "[") {
        bracketDepth += 1;
      } else if (ch === "]") {
        bracketDepth = Math.max(0, bracketDepth - 1);
      } else if (ch === "," && parenDepth === 0 && bracketDepth === 0) {
        parts.push(cleaned.slice(start, i));
        start = i + 1;
      }
      i += 1;
    }
    parts.push(cleaned.slice(start));
    const out = [];
    for (let k = 0; k < parts.length; k++) {
      const tok = parts[k].trim();
      if (!tok) continue;
      if (tok.length >= 2 && tok[0] === '"' && tok[tok.length - 1] === '"') {
        const parsed = JSON.parse(tok);
        if (typeof parsed !== "string") {
          throw new Error("Expected quoted string scope item: " + tok);
        }
        out.push(parsed);
      } else {
        out.push(tok);
      }
    }
    return out;
  }

  function formatStepLines(steps, indent, numbered, idPrefix, canonicalRefs, compactRefs) {
    const out = [];
    const pad = " ".repeat(indent);
    steps.forEach(function (step, idx) {
      const n = idx + 1;
      const marker = numbered ? (n + ".") : "-";
      const defId = idPrefix + "-" + n;
      const idTag = step.id === defId ? "" : ("**" + step.id + "**: ");
      if (step.kind === "loop") {
        const params = [
          "max=" + step.max_iters,
          "until: " + formatCodeSpan(step.until.raw)
        ];
        if (step.after && step.after.length) {
          params.push("after: [" + step.after.join(", ") + "]");
        }
        if (step.when) params.push("when: " + formatCodeSpan(step.when.raw));
        out.push(pad + marker + " " + idTag + "`[tool] loop` (" + params.join(", ") + "):");
        out.push.apply(
          out,
          formatStepLines(step.steps, indent + 3, false, step.id, canonicalRefs, compactRefs)
        );
        return;
      }
      if (step.kind === "parallel") {
        const params = [
          "concurrency=" + (step.max_concurrency || 4),
          "merge=" + (step.merge_strategy || "disjoint-patch")
        ];
        if (step.fail_fast) params.push("fail_fast=true");
        if (step.after && step.after.length) {
          params.push("after: [" + step.after.join(", ") + "]");
        }
        if (step.when) params.push("when: " + formatCodeSpan(step.when.raw));
        out.push(pad + marker + " " + idTag + "`[tool] parallel` (" + params.join(", ") + "):");
        out.push.apply(
          out,
          formatStepLines(step.steps, indent + 3, false, step.id, canonicalRefs, compactRefs)
        );
        return;
      }
      let body = "";
      if (step.kind === "chain") {
        body = step.refs.map(function (r) {
          return formatRefMd(r, canonicalRefs, compactRefs);
        }).join(" -> ");
      } else {
        body = formatRefMd(step.ref, canonicalRefs, compactRefs);
      }
      const attrs = [];
      if (step.after && step.after.length) {
        attrs.push("after: [" + step.after.join(", ") + "]");
      }
      if (step.harness) attrs.push("harness: " + step.harness);
      if (step.model) {
        const needsSpan = /[(),`\[\]]/.test(step.model);
        attrs.push("model: " + (needsSpan ? formatCodeSpan(step.model) : step.model));
      }
      if (step.model_profile) attrs.push("profile: " + step.model_profile);
      if (step.fallback_harnesses && step.fallback_harnesses.length) {
        attrs.push("fallback: [" + step.fallback_harnesses.join(", ") + "]");
      }
      if (step.write_scopes && step.write_scopes.length) {
        attrs.push("scope: [" + formatScopeListJS(step.write_scopes) + "]");
      }
      if (step.when) attrs.push("when: " + formatCodeSpan(step.when.raw));
      const attrSuffix = attrs.length ? (" (" + attrs.join(", ") + ")") : "";
      out.push(pad + marker + " " + idTag + body + attrSuffix);
    });
    return out;
  }

  function formatFlowMd(doc, canonicalRefs, compactRefs) {
    const lines = [
      "---",
      "agpkg_flow: " + doc.agpkg_flow,
      "name: " + doc.name,
      "provenance: " + doc.provenance,
      "harnesses: [" + doc.harnesses.join(", ") + "]"
    ];
    if (doc.execution_mode && doc.execution_mode !== "auto") {
      lines.push("execution_mode: " + doc.execution_mode);
    }
    if (doc.main_entry && doc.main_entry !== DEFAULT_MAIN_ENTRY) {
      lines.push("main_entry: " + JSON.stringify(doc.main_entry));
    }
    if (doc.main_exit && doc.main_exit !== DEFAULT_MAIN_EXIT) {
      lines.push("main_exit: " + JSON.stringify(doc.main_exit));
    }
    lines.push(
      "---",
      "",
      "# " + doc.name
    );
    if (doc.description) {
      lines.push("");
      doc.description.split("\n").forEach(function (dl) {
        lines.push(dl ? ("> " + dl) : ">");
      });
    }
    lines.push("", "## Flow");
    lines.push.apply(
      lines,
      formatStepLines(doc.steps, 0, true, "step", Boolean(canonicalRefs), Boolean(compactRefs))
    );
    if (doc.hooks && doc.hooks.length) {
      lines.push("", "## Hooks");
      doc.hooks.forEach(function (hook) {
        const runExpr = hook.run.map(function (r) {
          return formatRefMd(r, Boolean(canonicalRefs), Boolean(compactRefs));
        }).join(" -> ");
        lines.push(
          "- **" + hook.id + "** `[tool] hook` (on: " + formatCodeSpan(hook.on) +
          ", when: " + formatCodeSpan(hook.when.raw) + "): run " + runExpr
        );
      });
    }
    return lines.join("\n").replace(/\s+$/, "") + "\n";
  }

  /* Live Condition Simulator */
  function evalDetExpr(expr, sim) {
    const s = expr.trim();
    const mm = DET_METRIC_RE.exec(s);
    if (mm) {
      const metric = mm[1];
      const op = mm[2];
      const target = parseInt(mm[3], 10);
      if (metric === "every_n_iters" && op === "==" && target > 0) {
        return sim.iter % target === 0;
      }
      const map = {
        diff_lines: sim.diff_lines,
        added_lines: sim.diff_lines,
        deleted_lines: 0,
        files_changed: sim.files_changed,
        changed_files: sim.files_changed,
        every_n_iters: sim.iter,
        iter: sim.iter,
        iterations: sim.iter,
        exit_code: sim.tests_failed ? 1 : 0,
        tests_failed_count: sim.tests_failed ? 1 : 0
      };
      const val = map[metric] !== undefined ? map[metric] : 0;
      if (op === "==") return val === target;
      if (op === "!=") return val !== target;
      if (op === ">=") return val >= target;
      if (op === "<=") return val <= target;
      if (op === ">") return val > target;
      if (op === "<") return val < target;
    }
    const lower = s.toLowerCase();
    let neg = false;
    let body = lower;
    if (body.startsWith("not ")) { neg = true; body = body.slice(4).trim(); }
    else if (body.startsWith("!")) { neg = true; body = body.slice(1).trim(); }
    let res = false;
    if (body === "always" || body === "true") res = true;
    else if (body === "false") res = false;
    else if (body === "diff_changed") res = sim.diff_lines > 0;
    else if (body.includes("fail")) res = sim.tests_failed;
    else if (body.includes("pass")) res = !sim.tests_failed;
    return neg ? !res : res;
  }

  function evalCondition(cond, sim) {
    if (!cond) return true;
    const results = [];
    (cond.deterministic_exprs || []).forEach(function (expr) {
      results.push(evalDetExpr(expr, sim));
    });
    (cond.nl_clauses || []).forEach(function () {
      results.push(Boolean(sim.nl_match));
    });
    if (!results.length) return true;
    if (cond.combinator === "or") return results.some(Boolean);
    return results.every(Boolean);
  }

  /* Application State */
  const irScriptEl = document.getElementById(IR_SCRIPT_ID);
  const catalogScriptEl = document.getElementById(CATALOG_SCRIPT_ID);
  const runtimeCatalogEl = document.getElementById(RUNTIME_CATALOG_SCRIPT_ID);
  const CATALOG = (function () {
    if (!catalogScriptEl || !catalogScriptEl.textContent) return [];
    try {
      const parsed = JSON.parse(catalogScriptEl.textContent);
      return Array.isArray(parsed) ? parsed : [];
    } catch (_err) {
      return [];
    }
  })();
  const RUNTIME_CATALOG = (function () {
    const fallback = {
      harnesses: ["claude", "agy", "codex", "dsh", "opencode", "native-subagent"],
      models: [],
      profiles: []
    };
    if (!runtimeCatalogEl || !runtimeCatalogEl.textContent) return fallback;
    try {
      const parsed = JSON.parse(runtimeCatalogEl.textContent);
      if (!parsed || typeof parsed !== "object") return fallback;
      return {
        harnesses: Array.isArray(parsed.harnesses) && parsed.harnesses.length
          ? parsed.harnesses : fallback.harnesses,
        models: Array.isArray(parsed.models) ? parsed.models : [],
        profiles: Array.isArray(parsed.profiles) ? parsed.profiles : []
      };
    } catch (_err) {
      return fallback;
    }
  })();
  const initialLangAttr = document.documentElement.getAttribute("data-default-lang");
  const initialEmbeddedAttr = document.documentElement.getAttribute("data-embedded");
  const state = {
    doc: JSON.parse(irScriptEl.textContent),
    lang: initialLangAttr === "en" ? "en" : "zh",
    embedded: initialEmbeddedAttr === "true",
    provMode: "full",
    theme: "light",
    drawerOpen: false,
    activeTab: "edit",
    selected: null,
    mdFormat: "raw",
    simActive: false,
    sim: {
      diff_lines: 140,
      files_changed: 3,
      tests_failed: true,
      iter: 2,
      nl_match: false
    },
    view: {
      tx: 0,
      ty: 0,
      scale: 1,
      userMoved: false,
      bounds: { w: 600, h: 600 }
    }
  };

  function collectAllStepIds(steps, out) {
    steps.forEach(function (st) {
      out.add(st.id);
      if (st.kind === "loop" || st.kind === "parallel") collectAllStepIds(st.steps, out);
    });
    return out;
  }

  function getMaxLoopIters(steps) {
    let maxVal = 5;
    steps.forEach(function (st) {
      if (st.kind === "loop") {
        maxVal = Math.max(maxVal, st.max_iters, getMaxLoopIters(st.steps));
      } else if (st.kind === "parallel") {
        maxVal = Math.max(maxVal, getMaxLoopIters(st.steps));
      }
    });
    return maxVal;
  }

  function findStepLocation(steps, targetId, parentLoop) {
    for (let i = 0; i < steps.length; i++) {
      if (steps[i].id === targetId) {
        return { list: steps, index: i, step: steps[i], parentLoop: parentLoop || null };
      }
      if (steps[i].kind === "loop" || steps[i].kind === "parallel") {
        const nested = findStepLocation(steps[i].steps, targetId, steps[i]);
        if (nested) return nested;
      }
    }
    return null;
  }

  function showToast(msg) {
    const t = document.getElementById("toast");
    t.textContent = msg;
    t.classList.add("show");
    clearTimeout(t._timer);
    t._timer = setTimeout(function () { t.classList.remove("show"); }, 2200);
  }

  function syncEmbeddedIR() {
    irScriptEl.textContent = "\n" + safeJsonForScript(state.doc) + "\n";
  }

  function getProvColors(provKind) {
    const entry = PROV_STYLE[provKind] || PROV_STYLE.general;
    return {
      fg: state.theme === "dark" ? entry.fgDark : entry.fg,
      bg: entry.bg
    };
  }

  /* Pan & Zoom Engine */
  const viewportEl = document.getElementById("canvas-viewport");

  function applyTransform() {
    const g = document.getElementById("viewport-transform");
    if (g) {
      g.setAttribute(
        "transform",
        "translate(" + state.view.tx.toFixed(1) + "," + state.view.ty.toFixed(1) +
        ") scale(" + state.view.scale.toFixed(4) + ")"
      );
    }
    const gridStep = Math.max(10, 20 * state.view.scale);
    viewportEl.style.backgroundSize = gridStep.toFixed(2) + "px " + gridStep.toFixed(2) + "px";
    viewportEl.style.backgroundPosition =
      state.view.tx.toFixed(1) + "px " + state.view.ty.toFixed(1) + "px";
    const pctEl = document.getElementById("zoom-pct");
    if (pctEl) pctEl.textContent = Math.round(state.view.scale * 100) + "%";
  }

  function fitToViewport(resetUserFlag) {
    const vw = window.innerWidth || 1200;
    const vh = window.innerHeight || 800;
    const drawerReserve = (state.drawerOpen && vw > 820) ? 414 : 0;
    const padX = vw < 640 ? 20 : 44;
    const padTop = 64;
    const padBottom = 60;
    const availW = Math.max(200, vw - drawerReserve - padX * 2);
    const availH = Math.max(200, vh - padTop - padBottom);
    const bw = Math.max(1, state.view.bounds.w);
    const bh = Math.max(1, state.view.bounds.h);
    const scale = Math.max(0.28, Math.min(availW / bw, availH / bh, 1.12));
    state.view.scale = scale;
    state.view.tx = (vw - drawerReserve - bw * scale) / 2;
    state.view.ty = padTop + Math.max(0, (availH - bh * scale) / 2);
    if (resetUserFlag) state.view.userMoved = false;
    applyTransform();
  }

  function zoomAt(factor, clientX, clientY) {
    const oldScale = state.view.scale;
    const nextScale = Math.max(0.25, Math.min(2.5, oldScale * factor));
    const ratio = nextScale / oldScale;
    state.view.tx = clientX - (clientX - state.view.tx) * ratio;
    state.view.ty = clientY - (clientY - state.view.ty) * ratio;
    state.view.scale = nextScale;
    state.view.userMoved = true;
    applyTransform();
  }

  /* SVG Vector Icons */
  function drawGateIconSVG(g, x, y, op, color) {
    if (op === "freeze") {
      // Crisp lock icon
      g.appendChild(svgEl("path", {
        d: "M " + (x + 4) + " " + (y + 7) + " V " + (y + 5) +
           " A 3.5 3.5 0 0 1 " + (x + 11) + " " + (y + 5) + " V " + (y + 7),
        fill: "none", stroke: color, "stroke-width": "1.6", "stroke-linecap": "round"
      }));
      g.appendChild(svgEl("rect", {
        x: x + 2.5, y: y + 7, width: 10, height: 7.5, rx: 2,
        fill: color, "fill-opacity": "0.18", stroke: color, "stroke-width": "1.5"
      }));
      return;
    }
    if (op === "verify") {
      // Crisp shield-check icon
      g.appendChild(svgEl("path", {
        d: "M " + (x + 7.5) + " " + (y + 1.5) +
           " L " + (x + 13.5) + " " + (y + 4) +
           " V " + (y + 8.5) +
           " C " + (x + 13.5) + " " + (y + 12) + " " + (x + 10.5) + " " + (y + 14) +
           " " + (x + 7.5) + " " + (y + 15) +
           " C " + (x + 4.5) + " " + (y + 14) + " " + (x + 1.5) + " " + (y + 12) +
           " " + (x + 1.5) + " " + (y + 8.5) +
           " V " + (y + 4) + " Z",
        fill: color, "fill-opacity": "0.16", stroke: color, "stroke-width": "1.45"
      }));
      g.appendChild(svgEl("path", {
        d: "M " + (x + 5) + " " + (y + 8.2) +
           " L " + (x + 6.9) + " " + (y + 10.1) +
           " L " + (x + 10.4) + " " + (y + 6.3),
        fill: "none", stroke: color, "stroke-width": "1.6",
        "stroke-linecap": "round", "stroke-linejoin": "round"
      }));
      return;
    }
    // Checkpoint / Rollback circle icon
    g.appendChild(svgEl("circle", {
      cx: x + 7.5, cy: y + 8, r: 6,
      fill: color, "fill-opacity": "0.15", stroke: color, "stroke-width": "1.5"
    }));
    g.appendChild(svgEl("circle", {
      cx: x + 7.5, cy: y + 8, r: 2.2, fill: color
    }));
  }

  function drawDomainChipSVG(g, rightX, y, provKind) {
    if (!provKind) return 0;
    const c = getProvColors(provKind);
    const w = Math.max(46, Math.ceil(estimateTextWidth(provKind, 10.5, false)) + 16);
    const x = rightX - w;
    g.appendChild(svgEl("rect", {
      x: x, y: y, width: w, height: 20, rx: 10,
      fill: c.bg, stroke: c.fg, "stroke-opacity": "0.28", "stroke-width": "1"
    }));
    g.appendChild(svgEl("text", {
      x: x + w / 2, y: y + 13.5, "text-anchor": "middle",
      fill: c.fg, "font-size": "10.5", "font-weight": "600"
    }, provKind));
    return w;
  }

  function drawInlinePillSVG(g, x, y, text, fg, bg, isMono) {
    const fs = 10;
    const w = Math.max(36, Math.ceil(estimateTextWidth(text, fs, isMono)) + 14);
    g.appendChild(svgEl("rect", {
      x: x, y: y, width: w, height: 19, rx: 6,
      fill: bg, stroke: fg, "stroke-opacity": "0.30", "stroke-width": "1"
    }));
    g.appendChild(svgEl("text", {
      x: x + w / 2, y: y + 12.8, "text-anchor": "middle",
      fill: fg, "font-size": String(fs), "font-weight": "600",
      "font-family": isMono ? "JetBrains Mono, ui-monospace, monospace" : "inherit"
    }, text));
    return w;
  }

  /* Layout Measurement (Zero Ellipsis — All Text Wraps & Expands Cleanly) */
  function measureWhenHeight(cond, cardW) {
    if (!cond) return 0;
    const maxChars = Math.max(22, Math.floor((cardW - 44) / 6.6));
    const lines = wrapTextLines("when: " + cond.raw, maxChars);
    return 10 + lines.length * 14 + 6;
  }

  function measureGateHeight(step, cardW) {
    const ref = step.ref;
    const pillW = Math.min(cardW, 408);
    let h = 46;
    if (ref.gate_args && ref.gate_args.length) {
      const argsStr = ref.gate_args.join(", ");
      const opW = estimateTextWidth(refMainLabel(ref), 14, false);
      const inlineSpace = pillW - 14 - (130 + opW);
      if (estimateTextWidth(argsStr, 11.5, true) + 18 > inlineSpace) {
        const lines = wrapTextLines(argsStr, Math.max(20, Math.floor((pillW - 44) / 7)));
        h += 8 + lines.length * 16;
      }
    }
    if (step.when) h += measureWhenHeight(step.when, pillW) + 4;
    return h;
  }

  function measureSingleCardHeight(step, cardW) {
    const ref = step.ref;
    const hasBread = state.provMode === "full" && Boolean(refSourceBreadcrumb(ref));
    let h = hasBread ? 82 : 66;
    if (
      step.harness || step.model || step.model_profile ||
      (step.write_scopes && step.write_scopes.length)
    ) {
      h += 22;
    }
    if (step.when) h += measureWhenHeight(step.when, cardW) + 4;
    return h;
  }

  function measureChainRefCardHeight(ref, miniW) {
    if (isGateRef(ref)) {
      if (ref.gate_args && ref.gate_args.length) {
        const lines = wrapTextLines(
          ref.gate_args.join(", "),
          Math.max(16, Math.floor((miniW - 24) / 6.8))
        );
        return 52 + lines.length * 15;
      }
      return 64;
    }
    const hasBread = state.provMode === "full" && Boolean(refSourceBreadcrumb(ref));
    return hasBread ? 78 : 62;
  }

  function measureChainHeight(step, cardW) {
    const cols = step.refs.length === 1 ? 1 : 2;
    const gapX = 24;
    const padX = 14;
    const miniW = (cardW - padX * 2 - (cols - 1) * gapX) / cols;
    const rows = Math.ceil(step.refs.length / cols);
    let total = 16;
    for (let r = 0; r < rows; r++) {
      let rowH = 0;
      for (let c = 0; c < cols; c++) {
        const idx = r * cols + c;
        if (idx < step.refs.length) {
          rowH = Math.max(rowH, measureChainRefCardHeight(step.refs[idx], miniW));
        }
      }
      total += rowH;
      if (r < rows - 1) total += 20;
    }
    total += 16;
    if (step.when) total += measureWhenHeight(step.when, cardW) + 6;
    return total;
  }

  function measureLoopHeaderHeight(step, boxW) {
    const maxChars = Math.max(24, Math.floor((boxW - 56) / 6.7));
    const untilLines = wrapTextLines("until: " + step.until.raw, maxChars);
    let h = 38 + (untilLines.length * 15 + 10) + 12;
    if (step.when) {
      const whenLines = wrapTextLines("when: " + step.when.raw, maxChars);
      h += (whenLines.length * 15 + 10) + 8;
    }
    return h;
  }

  function computeDagWavesJS(steps) {
    if (!steps || !steps.length) return [];
    const byId = new Map();
    const inDeg = new Map();
    const depsOut = new Map();
    const orderIdx = new Map();
    steps.forEach(function (st, idx) {
      byId.set(st.id, st);
      inDeg.set(st.id, 0);
      depsOut.set(st.id, []);
      orderIdx.set(st.id, idx);
    });
    let hasDag = false;
    steps.forEach(function (st) {
      const afterList = Array.isArray(st.after) ? st.after : [];
      if (afterList.length) hasDag = true;
      afterList.forEach(function (depId) {
        if (depId === st.id) {
          throw new Error("Step '" + st.id + "' cannot depend on itself");
        }
        if (!byId.has(depId)) {
          throw new Error("Step '" + st.id + "' depends on unknown step '" + depId + "'");
        }
        inDeg.set(st.id, (inDeg.get(st.id) || 0) + 1);
        depsOut.get(depId).push(st.id);
      });
    });
    if (!hasDag) {
      return steps.map(function (st) { return [st]; });
    }
    const waves = [];
    let ready = [];
    inDeg.forEach(function (deg, sid) {
      if (deg === 0) ready.push(sid);
    });
    ready.sort(function (a, b) { return orderIdx.get(a) - orderIdx.get(b); });
    let visited = 0;
    while (ready.length) {
      waves.push(ready.map(function (sid) { return byId.get(sid); }));
      visited += ready.length;
      const nextReady = [];
      ready.forEach(function (sid) {
        (depsOut.get(sid) || []).forEach(function (cid) {
          const nd = (inDeg.get(cid) || 0) - 1;
          inDeg.set(cid, nd);
          if (nd === 0) nextReady.push(cid);
        });
      });
      nextReady.sort(function (a, b) { return orderIdx.get(a) - orderIdx.get(b); });
      ready = nextReady;
    }
    if (visited !== steps.length) {
      throw new Error("Cycle detected in step 'after' dependencies");
    }
    return waves;
  }

  function measureParallelHeaderHeight(step, boxW) {
    const maxChars = Math.max(24, Math.floor((boxW - 56) / 6.7));
    let h = 44;
    if (step.when) {
      const whenLines = wrapTextLines("when: " + step.when.raw, maxChars);
      h += (whenLines.length * 15 + 10) + 8;
    }
    return h;
  }

  function measureStepHeight(step, boxW) {
    if (step.kind === "loop") {
      const headH = measureLoopHeaderHeight(step, boxW);
      const childW = boxW - 56;
      let inner = 0;
      step.steps.forEach(function (child, i) {
        inner += measureStepHeight(child, childW);
        if (i < step.steps.length - 1) inner += 24;
      });
      return headH + inner + 22;
    }
    if (step.kind === "parallel") {
      const headH = measureParallelHeaderHeight(step, boxW);
      const count = step.steps ? step.steps.length : 0;
      if (count >= 2 && boxW >= 540) {
        const cols = Math.min(3, count);
        const childW = Math.floor((boxW - 44 - (cols - 1) * 18) / cols);
        let rowsH = 0;
        for (let i = 0; i < count; i += cols) {
          let rowH = 0;
          for (let j = i; j < Math.min(count, i + cols); j++) {
            rowH = Math.max(rowH, measureStepHeight(step.steps[j], childW));
          }
          rowsH += rowH + (i + cols < count ? 18 : 0);
        }
        return headH + rowsH + 34;
      }
      const childW = boxW - 56;
      let inner = 0;
      step.steps.forEach(function (child, i) {
        inner += measureStepHeight(child, childW);
        if (i < step.steps.length - 1) inner += 18;
      });
      return headH + inner + 22;
    }
    if (step.kind === "chain") return measureChainHeight(step, boxW);
    if (step.kind === "gate") return measureGateHeight(step, boxW);
    return measureSingleCardHeight(step, boxW);
  }

  function measureHookHeight(hook, hookW) {
    const maxChars = Math.max(24, Math.floor((hookW - 32) / 6.7));
    const whenLines = wrapTextLines("when: " + hook.when.raw, maxChars);
    let h = 58 + whenLines.length * 15 + 12;
    hook.run.forEach(function (ref) {
      const hasBread = state.provMode === "full" && Boolean(refSourceBreadcrumb(ref));
      if (isGateRef(ref) && ref.gate_args && ref.gate_args.length) {
        const argLines = wrapTextLines(
          ref.gate_args.join(", "),
          Math.max(18, Math.floor((hookW - 48) / 6.8))
        );
        h += 46 + argLines.length * 14 + 8;
      } else {
        h += (hasBread ? 62 : 46) + 8;
      }
    });
    return h + 6;
  }

  /* Clean Topology Renderer */
  function renderTopology() {
    const svg = document.getElementById("topology-svg");
    clearNode(svg);

    const defs = svgEl("defs");

    // Soft card drop shadow
    const filter = svgEl("filter", {
      id: "card-shadow", x: "-10%", y: "-10%", width: "120%", height: "128%"
    });
    filter.appendChild(svgEl("feDropShadow", {
      dx: "0", dy: "2", stdDeviation: "4",
      "flood-color": state.theme === "dark" ? "#000000" : "#0f172a",
      "flood-opacity": state.theme === "dark" ? "0.35" : "0.065"
    }));
    defs.appendChild(filter);

    function addArrow(id, color) {
      const m = svgEl("marker", {
        id: id, viewBox: "0 0 10 10", refX: "8", refY: "5",
        markerWidth: "5.5", markerHeight: "5.5", orient: "auto-start-reverse"
      });
      m.appendChild(svgEl("path", {
        d: "M 1 1.5 L 8.5 5 L 1 8.5 z", fill: color
      }));
      defs.appendChild(m);
    }
    const edgeCol = state.theme === "dark" ? "#64748b" : "#94a3b8";
    const activeCol = state.theme === "dark" ? "#60a5fa" : "#3b82f6";
    const loopCol = state.theme === "dark" ? "#fbbf24" : "#f59e0b";
    const hookCol = state.theme === "dark" ? "#34d399" : "#10b981";
    const hotCol = state.theme === "dark" ? "#fb7185" : "#f43f5e";

    addArrow("arrow-edge", edgeCol);
    addArrow("arrow-active", activeCol);
    addArrow("arrow-loop", loopCol);
    addArrow("arrow-hook", hookCol);
    addArrow("arrow-hook-hot", hotCol);
    svg.appendChild(defs);

    const rootG = svgEl("g", { id: "viewport-transform" });
    svg.appendChild(rootG);

    const hasHooks = state.doc.hooks && state.doc.hooks.length > 0;
    let waves = [];
    try {
      waves = computeDagWavesJS(state.doc.steps || []);
    } catch (_dagErr) {
      waves = (state.doc.steps || []).map(function (st) { return [st]; });
    }
    const dagMode = (state.doc.steps || []).some(function (st) {
      return Array.isArray(st.after) && st.after.length > 0;
    });
    const maxWaveCount = waves.reduce(function (m, w) { return Math.max(m, w.length); }, 1);
    const hasWideParallelBlock = (state.doc.steps || []).some(function (st) {
      return st.kind === "parallel" && st.steps && st.steps.length >= 2;
    });
    const spineX = 24;
    const baseSpineW = hasWideParallelBlock ? 640 : 480;
    const dagColGap = 22;
    const dagCardW = maxWaveCount >= 3 ? 256 : 292;
    const spineW = maxWaveCount > 1
      ? Math.max(baseSpineW, maxWaveCount * dagCardW + (maxWaveCount - 1) * dagColGap)
      : baseSpineW;
    const hookGap = 68;
    const hookX = spineX + spineW + hookGap;
    const hookW = 340;

    const anchors = {
      after_step: null,
      after_loop_iter: null,
      before_promote: null,
      on_diff_changed: null
    };
    const traceLogs = [];

    let curY = 20;

    // Explicit Main-Agent Entry Card Node
    const cx = spineX + spineW / 2;
    function renderMainEndpointCard(isEntry, titleText, topY) {
      const cardW = Math.min(spineW, 420);
      const cardX = cx - cardW / 2;
      const maxChars = Math.max(20, Math.floor((cardW - 36) / 7.2));
      const textLines = wrapTextLines(titleText, maxChars);
      const cardH = 38 + Math.max(1, textLines.length) * 18 + 10;
      const epCol = isEntry ? "var(--accent)" : "var(--hook)";
      const epBg = isEntry
        ? (state.theme === "dark" ? "rgba(59,130,246,0.14)" : "rgba(59,130,246,0.08)")
        : (state.theme === "dark" ? "rgba(16,185,129,0.14)" : "rgba(16,185,129,0.09)");
      const epG = svgEl("g", { class: "node-group" });
      epG.addEventListener("click", function (ev) {
        ev.stopPropagation();
        state.selected = null;
        renderAll();
      });
      epG.addEventListener("dblclick", function (ev) {
        ev.stopPropagation();
        state.selected = null;
        openDrawer("edit");
      });
      epG.appendChild(svgEl("rect", {
        x: cardX, y: topY, width: cardW, height: cardH, rx: 14,
        fill: "var(--surface)", stroke: epCol, "stroke-width": "1.6",
        filter: "url(#card-shadow)", class: "node-card node-card-outline"
      }));
      epG.appendChild(svgEl("rect", {
        x: cardX, y: topY + 8, width: 4.5, height: cardH - 16, rx: 2, fill: epCol
      }));
      drawInlinePillSVG(
        epG, cardX + 14, topY + 10,
        isEntry ? t("mainEntryBadge") : t("mainExitBadge"),
        epCol, epBg, false
      );
      textLines.forEach(function (ln, idx) {
        epG.appendChild(svgEl("text", {
          x: cardX + 16, y: topY + 46 + idx * 18,
          fill: "var(--text-strong)", "font-size": "13", "font-weight": "600"
        }, ln));
      });
      rootG.appendChild(epG);
      return cardH;
    }

    const startH = renderMainEndpointCard(
      true,
      state.doc.main_entry || DEFAULT_MAIN_ENTRY,
      curY
    );
    const startPort = { x: cx, y: curY + startH };
    curY += startH;

    function drawArrowLine(x1, y1, x2, y2, simHighlighted) {
      rootG.appendChild(svgEl("line", {
        x1: x1, y1: y1, x2: x2, y2: y2 - 2,
        class: simHighlighted ? "edge-line edge-sim-active" : "edge-line",
        "marker-end": simHighlighted ? "url(#arrow-active)" : "url(#arrow-edge)"
      }));
    }

    function drawDagBezierEdge(x1, y1, x2, y2, simHighlighted) {
      if (Math.abs(x1 - x2) < 2) {
        drawArrowLine(x1, y1, x2, y2, simHighlighted);
        return;
      }
      const midY = (y1 + y2) / 2;
      const d = "M " + x1 + " " + y1 +
        " C " + x1 + " " + midY + ", " +
        x2 + " " + midY + ", " +
        x2 + " " + (y2 - 3);
      rootG.appendChild(svgEl("path", {
        d: d,
        class: simHighlighted ? "edge-line edge-sim-active" : "edge-line",
        "marker-end": simHighlighted ? "url(#arrow-active)" : "url(#arrow-edge)"
      }));
    }

    function bindNodeClicks(g, targetType, targetId) {
      g.addEventListener("click", function (ev) {
        ev.stopPropagation();
        state.selected = { type: targetType, id: targetId };
        renderAll();
      });
      g.addEventListener("dblclick", function (ev) {
        ev.stopPropagation();
        state.selected = { type: targetType, id: targetId };
        openDrawer("edit");
      });
    }

    function drawWhenStrip(g, x, y, w, cond, isActive) {
      const maxChars = Math.max(22, Math.floor((w - 26) / 6.6));
      const lines = wrapTextLines("when: " + cond.raw, maxChars);
      const bh = lines.length * 14 + 10;
      const fg = state.simActive
        ? (isActive ? "#059669" : "#64748b")
        : (state.theme === "dark" ? "#94a3b8" : "#475569");
      const bg = state.simActive && isActive
        ? "rgba(16,185,129,0.11)"
        : (state.theme === "dark" ? "rgba(148,163,184,0.10)" : "#f1f5f9");
      g.appendChild(svgEl("rect", {
        x: x, y: y, width: w, height: bh, rx: 7,
        fill: bg, stroke: fg, "stroke-opacity": "0.24", "stroke-width": "1"
      }));
      lines.forEach(function (ln, idx) {
        g.appendChild(svgEl("text", {
          x: x + 9, y: y + 14 + idx * 14,
          fill: fg, "font-size": "10.5", "font-weight": "500",
          "font-family": "JetBrains Mono, ui-monospace, monospace"
        }, ln));
      });
      return bh;
    }

    function renderMiniRefCard(parentG, ref, x, y, w, h) {
      if (isGateRef(ref)) {
        const isVerify = ref.gate_op === "verify";
        const gCol = isVerify ? "var(--gate-green)" : "var(--gate-amber)";
        const gBg = isVerify ? "var(--gate-green-bg)" : "var(--gate-amber-bg)";
        const gBdr = isVerify ? "var(--gate-green-border)" : "var(--gate-amber-border)";
        parentG.appendChild(svgEl("rect", {
          x: x, y: y, width: w, height: h, rx: 14,
          fill: gBg, stroke: gBdr, "stroke-width": "1.2"
        }));
        drawGateIconSVG(parentG, x + 10, y + 11, ref.gate_op, gCol);
        parentG.appendChild(svgEl("text", {
          x: x + 30, y: y + 21, fill: gCol,
          "font-size": "9", "font-weight": "700", "letter-spacing": "0.08em"
        }, "TOOL \u00b7 GATE"));
        parentG.appendChild(svgEl("text", {
          x: x + 12, y: y + 43, fill: "var(--text-strong)",
          "font-size": "13.5", "font-weight": "600"
        }, refMainLabel(ref)));
        if (ref.gate_args && ref.gate_args.length) {
          const lines = wrapTextLines(
            ref.gate_args.join(", "),
            Math.max(16, Math.floor((w - 24) / 6.8))
          );
          lines.forEach(function (ln, idx) {
            parentG.appendChild(svgEl("text", {
              x: x + 12, y: y + 59 + idx * 14, fill: "var(--text-muted)",
              "font-size": "10.5", "font-family": "JetBrains Mono, ui-monospace, monospace"
            }, ln));
          });
        }
        return;
      }

      const isWf = ref.primitive === "workflow";
      const accent = isWf ? "var(--workflow)" : "var(--agent)";
      if (isWf) {
        parentG.appendChild(svgEl("rect", {
          x: x + 3, y: y + 3, width: w, height: h, rx: 10,
          fill: "var(--workflow-back)", stroke: "var(--border)", "stroke-width": "1"
        }));
      }
      parentG.appendChild(svgEl("rect", {
        x: x, y: y, width: w, height: h, rx: 10,
        fill: "var(--surface)", stroke: "var(--border)", "stroke-width": "1.1"
      }));
      parentG.appendChild(svgEl("rect", {
        x: x, y: y + 8, width: 3.5, height: h - 16, rx: 1.75, fill: accent
      }));
      parentG.appendChild(svgEl("text", {
        x: x + 12, y: y + 20, fill: accent,
        "font-size": "9", "font-weight": "700", "letter-spacing": "0.08em"
      }, refBadgeLabel(ref)));
      if (ref.provenance_kind) {
        drawDomainChipSVG(parentG, x + w - 9, y + 7, ref.provenance_kind);
      }
      const label = refMainLabel(ref);
      parentG.appendChild(svgEl("text", {
        x: x + 12, y: y + 44, fill: "var(--text-strong)",
        "font-size": "13.5", "font-weight": "600"
      }, label));
      if (ref.role) {
        const lw = estimateTextWidth(label, 13.5, false);
        drawInlinePillSVG(
          parentG, x + 18 + lw, y + 30, "@" + ref.role,
          "#6366f1", "rgba(99,102,241,0.12)", true
        );
      }
      const bread = state.provMode === "full" ? refSourceBreadcrumb(ref) : "";
      if (bread) {
        parentG.appendChild(svgEl("text", {
          x: x + 12, y: y + 64, fill: "var(--text-muted)",
          "font-size": "10.5"
        }, bread));
      }
    }

    function renderStepNode(step, x, y, w, parentActive) {
      const h = measureStepHeight(step, w);
      const whenMet = evalCondition(step.when, state.sim);
      const active = parentActive && whenMet;
      const isSelected = state.selected &&
        state.selected.type === "step" && state.selected.id === step.id;
      const dimmed = state.simActive && !active;

      const anchorPt = { x: x + w, y: y + h / 2 };
      anchors.after_step = anchorPt;
      anchors.on_diff_changed = anchorPt;

      if (step.kind === "parallel") {
        const headH = measureParallelHeaderHeight(step, w);
        const parG = svgEl("g", {
          class: "node-group" + (isSelected ? " node-selected" : "") +
            (dimmed ? " node-dimmed" : "")
        });
        bindNodeClicks(parG, "step", step.id);
        parG.appendChild(svgEl("rect", {
          x: x, y: y, width: w, height: h, rx: 16,
          fill: "var(--parallel-bg)", stroke: "var(--parallel)",
          "stroke-width": isSelected ? "2.2" : "1.5",
          "stroke-dasharray": "5 3", class: "node-card node-card-outline"
        }));

        let px = x + 14;
        const parFg = state.theme === "dark" ? "#38bdf8" : "#0369a1";
        const parBg = state.theme === "dark"
          ? "rgba(56,189,248,0.16)" : "rgba(14,165,233,0.14)";
        px += drawInlinePillSVG(parG, px, y + 12, "TOOL \u00b7 PARALLEL", parFg, parBg, false) + 6;
        px += drawInlinePillSVG(
          parG, px, y + 12,
          "conc " + (step.max_concurrency || 3) + " \u00b7 " +
            (step.merge_strategy || "disjoint-patch"),
          parFg, parBg, true
        ) + 6;
        if (step.fail_fast) {
          drawInlinePillSVG(parG, px, y + 12, "fail_fast", parFg, parBg, true);
        }
        if (step.when) {
          const maxCharsP = Math.max(24, Math.floor((w - 56) / 6.7));
          const whenLinesP = wrapTextLines("when: " + step.when.raw, maxCharsP);
          const pillBackdropP = state.theme === "dark"
            ? "rgba(11, 15, 23, 0.90)" : "rgba(248, 250, 252, 0.92)";
          const boxYP = y + 40;
          const whenPillHP = whenLinesP.length * 15 + 10;
          parG.appendChild(svgEl("rect", {
            x: x + 14, y: boxYP, width: w - 28, height: whenPillHP, rx: 7,
            fill: pillBackdropP, stroke: "var(--border)", "stroke-width": "1"
          }));
          whenLinesP.forEach(function (ln, idx) {
            parG.appendChild(svgEl("text", {
              x: x + 23, y: boxYP + 15 + idx * 15, fill: "var(--text-muted)",
              "font-size": "10.5", "font-family": "JetBrains Mono, ui-monospace, monospace"
            }, ln));
          });
        }
        rootG.appendChild(parG);

        const countP = step.steps ? step.steps.length : 0;
        if (countP >= 2 && w >= 540) {
          const colsP = Math.min(3, countP);
          const gapXP = 18;
          const childWP = Math.floor((w - 44 - (colsP - 1) * gapXP) / colsP);
          let curYP = y + headH + 14;
          const forkY = y + headH - 2;
          const mergeY = y + h - 8;
          const parentMidX = x + w / 2;
          for (let i = 0; i < countP; i += colsP) {
            const rowSlice = step.steps.slice(i, i + colsP);
            const rowW = rowSlice.length * childWP + (rowSlice.length - 1) * gapXP;
            const rowStartX = x + (w - rowW) / 2;
            let rowMaxH = 0;
            rowSlice.forEach(function (chStep) {
              rowMaxH = Math.max(rowMaxH, measureStepHeight(chStep, childWP));
            });
            rowSlice.forEach(function (chStep, colIdx) {
              const cxP = rowStartX + colIdx * (childWP + gapXP);
              const childMidX = cxP + childWP / 2;
              if (i === 0) {
                drawDagBezierEdge(parentMidX, forkY, childMidX, curYP, state.simActive && active);
              }
              const actualCh = renderStepNode(chStep, cxP, curYP, childWP, active);
              if (i + colsP >= countP) {
                drawDagBezierEdge(childMidX, curYP + actualCh, parentMidX, mergeY,
                  state.simActive && active);
              }
            });
            curYP += rowMaxH + 18;
          }
          return h;
        }

        let cyP = y + headH;
        const childXP = x + 18;
        const childWP = w - 56;
        step.steps.forEach(function (child) {
          const chP = measureStepHeight(child, childWP);
          renderStepNode(child, childXP, cyP, childWP, active);
          cyP += chP + 18;
        });
        return h;
      }

      if (step.kind === "loop") {
        const headH = measureLoopHeaderHeight(step, w);
        anchors.after_loop_iter = { x: x + w, y: y + Math.min(headH + 36, h / 2) };
        const untilMet = evalCondition(step.until, state.sim);
        const loopG = svgEl("g", {
          class: "node-group" + (isSelected ? " node-selected" : "") +
            (dimmed ? " node-dimmed" : "")
        });
        bindNodeClicks(loopG, "step", step.id);

        loopG.appendChild(svgEl("rect", {
          x: x, y: y, width: w, height: h, rx: 16,
          fill: "var(--loop-bg)", stroke: "var(--loop)",
          "stroke-width": isSelected ? "2.2" : "1.5",
          "stroke-dasharray": "7 4", class: "node-card node-card-outline"
        }));

        // Loop header pills
        let lx = x + 14;
        const loopFg = state.theme === "dark" ? "#fbbf24" : "#b45309";
        const loopBg = state.theme === "dark"
          ? "rgba(251,191,36,0.16)" : "rgba(245,158,11,0.14)";
        lx += drawInlinePillSVG(loopG, lx, y + 12, "TOOL \u00b7 LOOP", loopFg, loopBg, false) + 6;
        const iterLabel = state.simActive
          ? ("iter " + Math.min(state.sim.iter, step.max_iters) + "/" + step.max_iters)
          : ("max " + step.max_iters + "\u00d7");
        lx += drawInlinePillSVG(loopG, lx, y + 12, iterLabel, loopFg, loopBg, true) + 6;
        if (state.simActive) {
          drawInlinePillSVG(
            loopG, x + w - 92, y + 12,
            untilMet ? "EXIT" : "ITERATING",
            untilMet ? "#059669" : loopFg,
            untilMet ? "rgba(16,185,129,0.16)" : loopBg,
            false
          );
        }

        // Wrapped until condition inside subtle translucent pill backdrop
        const maxChars = Math.max(24, Math.floor((w - 56) / 6.7));
        const untilLines = wrapTextLines("until: " + step.until.raw, maxChars);
        const pillBackdrop = state.theme === "dark"
          ? "rgba(11, 15, 23, 0.90)" : "rgba(248, 250, 252, 0.92)";
        let boxY = y + 38;
        const untilMaxW = untilLines.reduce(function (acc, ln) {
          return Math.max(acc, estimateTextWidth(ln, 11, true));
        }, 0);
        const untilPillW = untilLines.length > 1
          ? (w - 28)
          : Math.min(w - 28, Math.max(120, Math.ceil(untilMaxW) + 22));
        const untilPillH = untilLines.length * 15 + 10;
        loopG.appendChild(svgEl("rect", {
          x: x + 14, y: boxY, width: untilPillW, height: untilPillH, rx: 7,
          fill: pillBackdrop, stroke: "var(--loop)", "stroke-opacity": "0.24", "stroke-width": "1"
        }));
        untilLines.forEach(function (ln, idx) {
          loopG.appendChild(svgEl("text", {
            x: x + 23, y: boxY + 15 + idx * 15, fill: "var(--text)",
            "font-size": "11", "font-family": "JetBrains Mono, ui-monospace, monospace"
          }, ln));
        });
        boxY += untilPillH + 6;
        if (step.when) {
          const whenLines = wrapTextLines("when: " + step.when.raw, maxChars);
          const whenMaxW = whenLines.reduce(function (acc, ln) {
            return Math.max(acc, estimateTextWidth(ln, 10.5, true));
          }, 0);
          const whenPillW = whenLines.length > 1
            ? (w - 28)
            : Math.min(w - 28, Math.max(110, Math.ceil(whenMaxW) + 22));
          const whenPillH = whenLines.length * 15 + 10;
          loopG.appendChild(svgEl("rect", {
            x: x + 14, y: boxY, width: whenPillW, height: whenPillH, rx: 7,
            fill: pillBackdrop, stroke: "var(--border)", "stroke-width": "1"
          }));
          whenLines.forEach(function (ln, idx) {
            loopG.appendChild(svgEl("text", {
              x: x + 23, y: boxY + 15 + idx * 15, fill: "var(--text-muted)",
              "font-size": "10.5", "font-family": "JetBrains Mono, ui-monospace, monospace"
            }, ln));
          });
        }
        rootG.appendChild(loopG);

        if (active) {
          traceLogs.push({
            kind: untilMet ? "ok" : "loop",
            tag: untilMet ? "LOOP EXIT" : "LOOP ITER",
            text: step.id + " (" + Math.min(state.sim.iter, step.max_iters) + "/" +
              step.max_iters + ") -> " + (untilMet ? "until met" : "repeating")
          });
        }

        // Nested children
        let cy = y + headH;
        const childX = x + 18;
        const childW = w - 56;
        step.steps.forEach(function (child, idx) {
          const ch = measureStepHeight(child, childW);
          renderStepNode(child, childX, cy, childW, active);
          if (idx < step.steps.length - 1) {
            drawArrowLine(
              childX + childW / 2, cy + ch, childX + childW / 2, cy + ch + 24,
              state.simActive && active
            );
          }
          cy += ch + 24;
        });

        // Smooth return Bezier arc + subtle animated dot
        const arcCtrlX = x + w - 4;
        const botY = y + h - 22;
        const topY = y + headH + 12;
        const returnD = "M " + (childX + childW + 2) + " " + botY +
          " C " + arcCtrlX + " " + botY + ", " +
          arcCtrlX + " " + topY + ", " +
          (childX + childW + 4) + " " + topY;
        const loopHot = state.simActive && active && !untilMet;
        rootG.appendChild(svgEl("path", {
          d: returnD,
          class: loopHot ? "edge-loop-return loop-hot" : "edge-loop-return",
          "marker-end": "url(#arrow-loop)"
        }));
        if (!dimmed) {
          const dot = svgEl("circle", {
            r: loopHot ? "3.8" : "2.8",
            fill: (state.simActive && untilMet) ? "#10b981" : loopCol,
            opacity: loopHot ? "1" : "0.75"
          });
          dot.appendChild(svgEl("animateMotion", {
            dur: loopHot ? "1.6s" : "3.4s",
            repeatCount: "indefinite",
            path: returnD
          }));
          rootG.appendChild(dot);
        }
        return h;
      }

      const g = svgEl("g", {
        class: "node-group" + (isSelected ? " node-selected" : "") +
          (dimmed ? " node-dimmed" : "")
      });
      bindNodeClicks(g, "step", step.id);

      if (step.kind === "chain") {
        g.appendChild(svgEl("rect", {
          x: x, y: y, width: w, height: h, rx: 14,
          fill: state.theme === "dark"
            ? "rgba(255,255,255,0.025)" : "rgba(241,245,249,0.72)",
          stroke: "var(--border-strong)", "stroke-width": isSelected ? "2.2" : "1.2",
          class: "node-card node-card-outline"
        }));

        const cols = step.refs.length === 1 ? 1 : 2;
        const gapX = 24;
        const padX = 14;
        const miniW = (w - padX * 2 - (cols - 1) * gapX) / cols;
        const rows = Math.ceil(step.refs.length / cols);
        let curRowY = y + 16;

        for (let r = 0; r < rows; r++) {
          let rowH = 0;
          for (let c = 0; c < cols; c++) {
            const idx = r * cols + c;
            if (idx < step.refs.length) {
              rowH = Math.max(rowH, measureChainRefCardHeight(step.refs[idx], miniW));
            }
          }
          for (let c = 0; c < cols; c++) {
            const idx = r * cols + c;
            if (idx >= step.refs.length) break;
            const rx = x + padX + c * (miniW + gapX);
            renderMiniRefCard(g, step.refs[idx], rx, curRowY, miniW, rowH);
            if (c < cols - 1 && idx + 1 < step.refs.length) {
              const ax1 = rx + miniW + 6;
              const ax2 = rx + miniW + gapX - 3;
              const ay = curRowY + rowH / 2;
              g.appendChild(svgEl("line", {
                x1: ax1, y1: ay, x2: ax2, y2: ay,
                class: "edge-line", "marker-end": "url(#arrow-edge)"
              }));
            }
          }
          if (r < rows - 1) {
            const nextRowY = curRowY + rowH + 20;
            const fromX = x + padX + miniW + gapX + miniW / 2;
            const toX = x + padX + miniW / 2;
            const midY = curRowY + rowH + 10;
            g.appendChild(svgEl("path", {
              d: "M " + fromX + " " + (curRowY + rowH + 2) +
                 " L " + fromX + " " + midY +
                 " L " + toX + " " + midY +
                 " L " + toX + " " + (nextRowY - 3),
              class: "edge-line", "marker-end": "url(#arrow-edge)"
            }));
          }
          curRowY += rowH + 20;
        }
        if (step.when) {
          drawWhenStrip(g, x + 14, y + h - measureWhenHeight(step.when, w) - 10, w - 28,
            step.when, active);
        }
        rootG.appendChild(g);
        return h;
      }

      const ref = step.ref;

      if (step.kind === "gate") {
        const isVerify = ref.gate_op === "verify";
        const gCol = isVerify ? "var(--gate-green)" : "var(--gate-amber)";
        const gBg = isVerify ? "var(--gate-green-bg)" : "var(--gate-amber-bg)";
        const gBdr = isVerify ? "var(--gate-green-border)" : "var(--gate-amber-border)";
        const pillW = Math.min(w, 408);
        const px = x + (w - pillW) / 2;
        const rx = h <= 54 ? 23 : 16;

        g.appendChild(svgEl("rect", {
          x: px, y: y, width: pillW, height: h, rx: rx,
          fill: gBg, stroke: gBdr, "stroke-width": isSelected ? "2.2" : "1.3",
          filter: "url(#card-shadow)", class: "node-card node-card-outline"
        }));

        drawGateIconSVG(g, px + 16, y + 15, ref.gate_op, gCol);
        g.appendChild(svgEl("text", {
          x: px + 38, y: y + 27, fill: gCol,
          "font-size": "9.5", "font-weight": "700", "letter-spacing": "0.08em"
        }, "TOOL \u00b7 GATE"));
        g.appendChild(svgEl("text", {
          x: px + 118, y: y + 28, fill: "var(--text-strong)",
          "font-size": "14", "font-weight": "600"
        }, refMainLabel(ref)));

        if (ref.gate_args && ref.gate_args.length) {
          const argsStr = ref.gate_args.join(", ");
          const opW = estimateTextWidth(refMainLabel(ref), 14, false);
          const inlineX = px + 130 + opW;
          const inlineAvail = px + pillW - 14 - inlineX;
          if (estimateTextWidth(argsStr, 11.5, true) + 18 <= inlineAvail) {
            drawInlinePillSVG(
              g, inlineX, y + 13.5, argsStr, gCol,
              state.theme === "dark" ? "rgba(255,255,255,0.06)" : "rgba(255,255,255,0.75)",
              true
            );
          } else {
            const lines = wrapTextLines(argsStr, Math.max(20, Math.floor((pillW - 44) / 7)));
            lines.forEach(function (ln, idx) {
              g.appendChild(svgEl("text", {
                x: px + 38, y: y + 48 + idx * 16, fill: "var(--text-muted)",
                "font-size": "11.5", "font-family": "JetBrains Mono, ui-monospace, monospace"
              }, ln));
            });
          }
        }
        if (step.when) {
          const wh = measureWhenHeight(step.when, pillW);
          drawWhenStrip(g, px + 14, y + h - wh - 10, pillW - 28, step.when, active);
        }
        rootG.appendChild(g);
        return h;
      }

      // Agent or Workflow Node Card
      const isWf = step.kind === "workflow";
      const accent = isWf ? "var(--workflow)" : "var(--agent)";
      const cardW = Math.min(w, 408);
      const cardX = x + (w - cardW) / 2;

      if (isWf) {
        // Double-layered subtle stacked shadow card for composable Workflow
        g.appendChild(svgEl("rect", {
          x: cardX + 5, y: y + 5, width: cardW, height: h, rx: 12,
          fill: "var(--workflow-back)", stroke: "var(--border)", "stroke-width": "1.1"
        }));
      }

      g.appendChild(svgEl("rect", {
        x: cardX, y: y, width: cardW, height: h, rx: 12,
        fill: "var(--surface)", stroke: "var(--border)",
        "stroke-width": isSelected ? "2.2" : "1.15",
        filter: "url(#card-shadow)", class: "node-card node-card-outline"
      }));
      // Left accent stripe
      g.appendChild(svgEl("rect", {
        x: cardX, y: y + 10, width: 4, height: h - 20, rx: 2, fill: accent
      }));

      // Top row: Tiny uppercase primitive tag on left, Provenance domain chip on right
      g.appendChild(svgEl("text", {
        x: cardX + 16, y: y + 22, fill: accent,
        "font-size": "9.5", "font-weight": "700", "letter-spacing": "0.09em"
      }, isWf ? "WORKFLOW" : "AGENT"));

      if (ref.provenance_kind) {
        drawDomainChipSVG(g, cardX + cardW - 12, y + 9, ref.provenance_kind);
      }

      // Center main label: crisp semibold name ONLY
      const mainName = refMainLabel(ref);
      g.appendChild(svgEl("text", {
        x: cardX + 16, y: y + 48, fill: "var(--text-strong)",
        "font-size": "15", "font-weight": "600", "letter-spacing": "-0.01em"
      }, mainName));

      if (ref.role) {
        const nameW = estimateTextWidth(mainName, 15, false);
        drawInlinePillSVG(
          g, cardX + 24 + nameW, y + 33, "@" + ref.role,
          "#6366f1", "rgba(99,102,241,0.12)", true
        );
      }

      // Bottom provenance breadcrumb (Full mode only)
      const bread = state.provMode === "full" ? refSourceBreadcrumb(ref) : "";
      if (bread) {
        g.appendChild(svgEl("text", {
          x: cardX + 16, y: y + 68, fill: "var(--text-muted)",
          "font-size": "11"
        }, bread));
      }

      if (
        step.harness || step.model || step.model_profile ||
        (step.write_scopes && step.write_scopes.length)
      ) {
        let rxP = cardX + 16;
        const ryP = y + (bread ? 76 : 58);
        if (step.harness || step.model_profile) {
          const baseH = step.harness || "default";
          const hTxt = step.model_profile ? (baseH + ":" + step.model_profile) : baseH;
          rxP += drawInlinePillSVG(
            g, rxP, ryP, hTxt, accent,
            state.theme === "dark" ? "rgba(56,189,248,0.14)" : "rgba(59,130,246,0.10)",
            true
          ) + 6;
        }
        if (step.model) {
          const mCol = state.theme === "dark" ? "#c4b5fd" : "#6d28d9";
          const mBg = state.theme === "dark" ? "rgba(139,92,246,0.16)" : "rgba(124,58,237,0.10)";
          rxP += drawInlinePillSVG(g, rxP, ryP, step.model, mCol, mBg, true) + 6;
        }
        if (step.write_scopes && step.write_scopes.length) {
          drawInlinePillSVG(
            g, rxP, ryP, "scope: " + step.write_scopes.join(", "), "var(--text-muted)",
            state.theme === "dark" ? "rgba(148,163,184,0.14)" : "rgba(100,116,139,0.10)",
            true
          );
        }
      }

      // Optional when condition (wrapped, never truncated)
      if (step.when) {
        const wh = measureWhenHeight(step.when, cardW);
        drawWhenStrip(g, cardX + 14, y + h - wh - 10, cardW - 28, step.when, active);
      }

      rootG.appendChild(g);
      return h;
    }

    // Render Topological DAG Waves / Spine
    const nodeBoxes = new Map();
    const outDepCounts = new Map();
    (state.doc.steps || []).forEach(function (st) {
      outDepCounts.set(st.id, 0);
    });
    (state.doc.steps || []).forEach(function (st) {
      (st.after || []).forEach(function (depId) {
        if (outDepCounts.has(depId)) {
          outDepCounts.set(depId, outDepCounts.get(depId) + 1);
        }
      });
    });

    let prevSeqPort = startPort;
    const waveGapY = 34;

    waves.forEach(function (wave, wIdx) {
      curY += waveGapY;
      if (wave.length === 1) {
        const step = wave[0];
        const cardW = step.kind === "parallel" ? Math.min(spineW, 640) : Math.min(spineW, 480);
        const cardX = cx - cardW / 2;
        const topPort = { x: cx, y: curY };

        if (dagMode) {
          const deps = (step.after && step.after.length) ? step.after : [];
          if (!deps.length) {
            drawDagBezierEdge(startPort.x, startPort.y, topPort.x, topPort.y, state.simActive);
          } else {
            deps.forEach(function (depId) {
              const srcBox = nodeBoxes.get(depId);
              if (srcBox) {
                drawDagBezierEdge(srcBox.botX, srcBox.botY, topPort.x, topPort.y, state.simActive);
              }
            });
          }
        } else {
          drawDagBezierEdge(prevSeqPort.x, prevSeqPort.y, topPort.x, topPort.y, state.simActive);
        }

        const sh = renderStepNode(step, cardX, curY, cardW, true);
        const botPort = { x: cx, y: curY + sh };
        nodeBoxes.set(step.id, {
          topX: topPort.x, topY: topPort.y,
          botX: botPort.x, botY: botPort.y,
          rightX: cardX + cardW, midY: curY + sh / 2
        });
        prevSeqPort = botPort;
        curY += sh;
      } else {
        const n = wave.length;
        const colW = Math.min(300, Math.max(240, Math.floor((spineW - (n - 1) * dagColGap) / n)));
        const rowTotalW = n * colW + (n - 1) * dagColGap;
        const rowX = cx - rowTotalW / 2;
        let maxWaveH = 0;
        wave.forEach(function (st) {
          maxWaveH = Math.max(maxWaveH, measureStepHeight(st, colW));
        });

        // Wave backdrop band
        const waveFg = state.theme === "dark" ? "#38bdf8" : "#0369a1";
        const waveBg = state.theme === "dark"
          ? "rgba(56,189,248,0.06)" : "rgba(14,165,233,0.05)";
        const bandPadX = 12;
        const bandTopY = curY - 20;
        rootG.appendChild(svgEl("rect", {
          x: rowX - bandPadX, y: bandTopY,
          width: rowTotalW + bandPadX * 2, height: maxWaveH + 30,
          rx: 14, fill: waveBg, stroke: waveFg, "stroke-opacity": "0.28",
          "stroke-width": "1.1", "stroke-dasharray": "5 3"
        }));
        drawInlinePillSVG(
          rootG, rowX, bandTopY - 9,
          t("dagWaveBadge") + " #" + (wIdx + 1) + " (" + n + "\u00d7)",
          waveFg, state.theme === "dark" ? "#0f172a" : "#ffffff", false
        );

        wave.forEach(function (step, colIdx) {
          const sx = rowX + colIdx * (colW + dagColGap);
          const topX = sx + colW / 2;
          const topY = curY + 2;
          const deps = (step.after && step.after.length) ? step.after : [];
          if (!deps.length) {
            drawDagBezierEdge(startPort.x, startPort.y, topX, topY, state.simActive);
          } else {
            deps.forEach(function (depId) {
              const srcBox = nodeBoxes.get(depId);
              if (srcBox) {
                drawDagBezierEdge(srcBox.botX, srcBox.botY, topX, topY, state.simActive);
              }
            });
          }
          const sh = renderStepNode(step, sx, topY, colW, true);
          nodeBoxes.set(step.id, {
            topX: topX, topY: topY,
            botX: topX, botY: topY + sh,
            rightX: sx + colW, midY: topY + sh / 2
          });
        });
        curY += maxWaveH + 10;
      }
    });

    anchors.before_promote = { x: spineX + spineW, y: Math.max(60, curY - 24) };
    curY += waveGapY;
    const endTopPort = { x: cx, y: curY };

    if (dagMode) {
      const sinks = (state.doc.steps || []).filter(function (st) {
        return (outDepCounts.get(st.id) || 0) === 0;
      });
      sinks.forEach(function (st) {
        const sBox = nodeBoxes.get(st.id);
        if (sBox) {
          drawDagBezierEdge(sBox.botX, sBox.botY, endTopPort.x, endTopPort.y, state.simActive);
        }
      });
    } else {
      drawDagBezierEdge(prevSeqPort.x, prevSeqPort.y, endTopPort.x, endTopPort.y, state.simActive);
    }

    // Explicit Main-Agent Exit Card Node
    const endH = renderMainEndpointCard(
      false,
      state.doc.main_exit || DEFAULT_MAIN_EXIT,
      curY
    );
    const spineEndY = curY + endH + 24;

    // Render Floating Hook Cards on Right (only if hooks exist — zero empty clutter!)
    let maxHookY = 0;
    if (hasHooks) {
      let nextMinY = 20;
      state.doc.hooks.forEach(function (hook) {
        const fired = evalCondition(hook.when, state.sim);
        const showFired = state.simActive && fired;
        const isSelected = state.selected &&
          state.selected.type === "hook" && state.selected.id === hook.id;
        const hh = measureHookHeight(hook, hookW);
        const srcPt = anchors[hook.on] || anchors.after_step || { x: spineX + spineW, y: 120 };
        const idealY = Math.max(20, srcPt.y - 34);
        const hy = Math.max(nextMinY, idealY);
        const dstPt = { x: hookX, y: hy + 30 };
        const midX = (srcPt.x + dstPt.x) / 2;

        const pathD = "M " + srcPt.x + " " + srcPt.y +
          " C " + midX + " " + srcPt.y + ", " +
          midX + " " + dstPt.y + ", " +
          (dstPt.x - 3) + " " + dstPt.y;

        rootG.appendChild(svgEl("path", {
          d: pathD,
          class: showFired ? "edge-hook-link hook-fired" : "edge-hook-link",
          "marker-end": showFired ? "url(#arrow-hook-hot)" : "url(#arrow-hook)"
        }));

        if (showFired) {
          const pulse = svgEl("circle", { r: "3.8", fill: hotCol });
          pulse.appendChild(svgEl("animateMotion", {
            dur: "1.4s", repeatCount: "indefinite", path: pathD
          }));
          rootG.appendChild(pulse);
        }
        if (fired) {
          traceLogs.push({
            kind: "fire",
            tag: "HOOK FIRED",
            text: hook.id + " (" + hook.on + ") -> " + hook.run.map(refMainLabel).join(" -> ")
          });
        }

        const hg = svgEl("g", {
          class: "node-group" + (isSelected ? " node-selected" : "")
        });
        bindNodeClicks(hg, "hook", hook.id);

        const hAccent = showFired ? "var(--hook-hot)" : "var(--hook)";
        hg.appendChild(svgEl("rect", {
          x: hookX, y: hy, width: hookW, height: hh, rx: 12,
          fill: "var(--surface)",
          stroke: showFired ? "var(--hook-hot)" : "var(--border)",
          "stroke-width": isSelected ? "2.2" : (showFired ? "1.6" : "1.15"),
          filter: "url(#card-shadow)", class: "node-card node-card-outline"
        }));
        hg.appendChild(svgEl("rect", {
          x: hookX, y: hy + 10, width: 4, height: hh - 20, rx: 2, fill: hAccent
        }));

        // Top row: TOOL · HOOK + trigger event pill
        hg.appendChild(svgEl("text", {
          x: hookX + 14, y: hy + 22, fill: hAccent,
          "font-size": "9.5", "font-weight": "700", "letter-spacing": "0.08em"
        }, "TOOL \u00b7 HOOK"));
        drawInlinePillSVG(
          hg, hookX + 96, hy + 9, hook.on,
          showFired ? hotCol : hookCol,
          showFired ? "rgba(244,63,94,0.12)" : "rgba(16,185,129,0.11)",
          true
        );
        if (state.simActive) {
          drawInlinePillSVG(
            hg, hookX + hookW - 62, hy + 9,
            fired ? "FIRED" : "IDLE",
            fired ? hotCol : "#64748b",
            fired ? "rgba(244,63,94,0.14)" : "rgba(100,116,139,0.12)",
            false
          );
        }

        // Hook Name
        hg.appendChild(svgEl("text", {
          x: hookX + 14, y: hy + 46, fill: "var(--text-strong)",
          "font-size": "14", "font-weight": "600"
        }, hook.id));

        // Wrapped when condition (zero truncation)
        const maxChars = Math.max(24, Math.floor((hookW - 32) / 6.7));
        const whenLines = wrapTextLines("when: " + hook.when.raw, maxChars);
        let wy = hy + 64;
        whenLines.forEach(function (ln) {
          hg.appendChild(svgEl("text", {
            x: hookX + 14, y: wy, fill: "var(--text-muted)",
            "font-size": "10.5", "font-family": "JetBrains Mono, ui-monospace, monospace"
          }, ln));
          wy += 15;
        });

        // Stacked target ref cards inside hook (zero truncation, spelled-out primitive tag)
        let ry = wy + 4;
        hook.run.forEach(function (ref) {
          const isGate = isGateRef(ref);
          const isTool = isToolRef(ref);
          const isWf = ref.primitive === "workflow";
          const rAccent = isTool
            ? "var(--gate-amber)" : (isWf ? "var(--workflow)" : "var(--agent)");
          const hasBread = state.provMode === "full" && Boolean(refSourceBreadcrumb(ref));
          let rowH = hasBread ? 62 : 46;
          let gateArgLines = [];
          if (isGate && ref.gate_args && ref.gate_args.length) {
            gateArgLines = wrapTextLines(
              ref.gate_args.join(", "),
              Math.max(18, Math.floor((hookW - 48) / 6.8))
            );
            rowH = 46 + gateArgLines.length * 14;
          }

          hg.appendChild(svgEl("rect", {
            x: hookX + 14, y: ry, width: hookW - 26, height: rowH, rx: 8,
            fill: "var(--surface-sub)", stroke: "var(--border)", "stroke-width": "1"
          }));
          hg.appendChild(svgEl("rect", {
            x: hookX + 14, y: ry + 7, width: 3.5, height: rowH - 14, rx: 1.75, fill: rAccent
          }));

          const tagTxt = refBadgeLabel(ref);
          hg.appendChild(svgEl("text", {
            x: hookX + 24, y: ry + 18, fill: rAccent,
            "font-size": "9", "font-weight": "700", "letter-spacing": "0.08em"
          }, tagTxt));

          if (ref.provenance_kind) {
            drawDomainChipSVG(hg, hookX + hookW - 18, ry + 5, ref.provenance_kind);
          }

          const nameLbl = refMainLabel(ref);
          hg.appendChild(svgEl("text", {
            x: hookX + 24, y: ry + 37, fill: "var(--text-strong)",
            "font-size": "13", "font-weight": "600"
          }, nameLbl));

          if (ref.role) {
            const nameW = estimateTextWidth(nameLbl, 13, false);
            drawInlinePillSVG(
              hg, hookX + 30 + nameW, ry + 23, "@" + ref.role,
              "#6366f1", "rgba(99,102,241,0.12)", true
            );
          }

          if (hasBread) {
            hg.appendChild(svgEl("text", {
              x: hookX + 24, y: ry + 54, fill: "var(--text-muted)",
              "font-size": "10.5"
            }, refSourceBreadcrumb(ref)));
          } else if (gateArgLines.length) {
            gateArgLines.forEach(function (gl, gIdx) {
              hg.appendChild(svgEl("text", {
                x: hookX + 24, y: ry + 52 + gIdx * 14, fill: "var(--text-muted)",
                "font-size": "10.5", "font-family": "JetBrains Mono, ui-monospace, monospace"
              }, gl));
            });
          }
          ry += rowH + 8;
        });

        rootG.appendChild(hg);
        nextMinY = hy + hh + 20;
        maxHookY = Math.max(maxHookY, nextMinY);
      });
    }

    const totalW = hasHooks ? (hookX + hookW + 24) : (spineX + spineW + 24);
    const totalH = Math.max(spineEndY, maxHookY + 16, 260);
    state.view.bounds = { w: totalW, h: totalH };

    if (!state.view.userMoved) {
      fitToViewport(false);
    } else {
      applyTransform();
    }

    // Update Simulator Trace inside Simulate tab
    const traceEl = document.getElementById("sim-trace");
    clearNode(traceEl);
    if (!traceLogs.length) {
      traceEl.appendChild(el("div", null, t("simNoHooks")));
    } else {
      traceLogs.forEach(function (entry) {
        const row = el("div");
        const cls = entry.kind === "fire"
          ? "trace-badge trace-fire"
          : (entry.kind === "loop" ? "trace-badge trace-loop" : "trace-badge trace-ok");
        row.appendChild(el("span", { class: cls }, entry.tag));
        row.appendChild(el("span", { class: "mono" }, entry.text));
        traceEl.appendChild(row);
      });
    }
  }

  /* Drawer & Visual Editor */
  function openDrawer(tabName) {
    state.drawerOpen = true;
    document.getElementById("edit-drawer").classList.add("open");
    document.getElementById("edit-drawer").setAttribute("aria-hidden", "false");
    document.body.classList.add("drawer-open");
    document.getElementById("btn-edit").classList.add("active");
    if (tabName) switchTab(tabName);
    renderAll();
    if (!state.view.userMoved) fitToViewport(false);
  }

  function closeDrawer() {
    state.drawerOpen = false;
    document.getElementById("edit-drawer").classList.remove("open");
    document.getElementById("edit-drawer").setAttribute("aria-hidden", "true");
    document.body.classList.remove("drawer-open");
    document.getElementById("btn-edit").classList.remove("active");
    if (!state.view.userMoved) fitToViewport(false);
  }

  function switchTab(tabName) {
    state.activeTab = tabName;
    ["edit", "sim", "md"].forEach(function (t) {
      const btn = document.getElementById("tab-btn-" + t);
      const pnl = document.getElementById("tab-panel-" + t);
      if (btn) btn.classList.toggle("active", t === tabName);
      if (pnl) pnl.classList.toggle("active", t === tabName);
    });
  }

  function makeUniqueId(base, existingSet) {
    let candidate = base;
    let n = 1;
    while (existingSet.has(candidate)) {
      n += 1;
      candidate = base + "-" + n;
    }
    return candidate;
  }

  function t(key) {
    const dict = I18N[state.lang] || I18N.zh;
    if (Object.prototype.hasOwnProperty.call(dict, key)) return dict[key];
    if (Object.prototype.hasOwnProperty.call(I18N.en, key)) return I18N.en[key];
    return key;
  }

  function execModeLabel(mode, isPill) {
    const m = mode || "auto";
    if (isPill) {
      if (m === "cross-harness") return t("execModePillCross");
      if (m === "native-subagent") return t("execModePillNative");
      return t("execModePillAuto");
    }
    if (m === "cross-harness") return t("execModeCross");
    if (m === "native-subagent") return t("execModeNative");
    return t("execModeAuto");
  }

  function execModeHint(mode) {
    const m = mode || "auto";
    if (m === "cross-harness") return t("execModeHintCross");
    if (m === "native-subagent") return t("execModeHintNative");
    return t("execModeHintAuto");
  }

  function applyStaticI18n() {
    document.documentElement.setAttribute("lang", state.lang === "zh" ? "zh-CN" : "en");
    document.documentElement.setAttribute("data-default-lang", state.lang);
    const editBtn = document.getElementById("btn-edit");
    if (editBtn) editBtn.setAttribute("title", t("editBtnTitle"));
    const editLbl = document.getElementById("btn-edit-label");
    if (editLbl) editLbl.textContent = t("editBtn");
    const provBtn = document.getElementById("btn-prov-mode");
    if (provBtn) provBtn.setAttribute("title", t("provTitle"));
    const provLbl = document.getElementById("prov-mode-label");
    if (provLbl) provLbl.textContent = state.provMode === "full" ? t("provFull") : t("provCompact");
    const execBtn = document.getElementById("btn-exec-mode");
    if (execBtn) execBtn.setAttribute("data-exec-mode", state.doc.execution_mode || "auto");
    const execLbl = document.getElementById("exec-mode-label");
    if (execLbl) execLbl.textContent = execModeLabel(state.doc.execution_mode, true);
    const langBtn = document.getElementById("btn-lang");
    if (langBtn) {
      langBtn.setAttribute("data-lang", state.lang);
      langBtn.setAttribute("title", t("langTitle"));
    }
    const langLbl = document.getElementById("lang-label");
    if (langLbl) langLbl.textContent = t("langBtn");
    const themeBtn = document.getElementById("btn-theme");
    if (themeBtn) themeBtn.setAttribute("title", t("themeTitle"));
    const zOut = document.getElementById("btn-zoom-out");
    if (zOut) zOut.setAttribute("title", t("zoomOutTitle"));
    const zPct = document.getElementById("zoom-pct");
    if (zPct) zPct.setAttribute("title", t("zoomResetTitle"));
    const zIn = document.getElementById("btn-zoom-in");
    if (zIn) zIn.setAttribute("title", t("zoomInTitle"));
    const zFit = document.getElementById("btn-zoom-fit");
    if (zFit) {
      zFit.textContent = t("zoomFit");
      zFit.setAttribute("title", t("zoomFitTitle"));
    }
    const tabEdit = document.getElementById("tab-btn-edit");
    if (tabEdit) tabEdit.textContent = t("tabEdit");
    const tabSim = document.getElementById("tab-btn-sim");
    if (tabSim) tabSim.textContent = t("tabSim");
    const closeBtn = document.getElementById("btn-close-drawer");
    if (closeBtn) closeBtn.setAttribute("title", t("closeTitle"));
    const simAct = document.getElementById("sim-active-lbl");
    if (simAct) simAct.textContent = t("simActive");
    const simIter = document.getElementById("sim-iter-lbl");
    if (simIter) simIter.textContent = t("simIter");
    const simTests = document.getElementById("sim-tests-lbl");
    if (simTests) simTests.textContent = t("simTests");
    const simNl = document.getElementById("sim-nl-lbl");
    if (simNl) simNl.textContent = t("simNl");
    const mdLbl = document.getElementById("md-format-lbl");
    if (mdLbl) mdLbl.textContent = t("mdRefStyle");
    const mdRaw = document.getElementById("md-opt-raw");
    if (mdRaw) mdRaw.textContent = t("mdRaw");
    const mdCan = document.getElementById("md-opt-canonical");
    if (mdCan) mdCan.textContent = t("mdCanonical");
    const mdCom = document.getElementById("md-opt-compact");
    if (mdCom) mdCom.textContent = t("mdCompact");
    const copyMd = document.getElementById("btn-copy-md");
    if (copyMd) copyMd.textContent = t("mdCopy");
    const dlMd = document.getElementById("btn-dl-md");
    if (dlMd) dlMd.textContent = t("mdDownloadMd");
    const dlHtml = document.getElementById("btn-dl-html");
    if (dlHtml) dlHtml.textContent = t("mdDownloadHtml");
  }

  function addNewStep(targetList, prefix) {
    const ids = collectAllStepIds(state.doc.steps, new Set());
    const id = makeUniqueId(prefix + "-" + (targetList.length + 1), ids);
    const ref = parseFlowRefJS("[agent] verify::local::verifier::main");
    targetList.push({ kind: "agent", id: id, ref: ref, when: null });
    state.selected = { type: "step", id: id };
    commitAndRender(t("addedStep") + id);
  }

  function addNewChain(targetList, prefix) {
    const ids = collectAllStepIds(state.doc.steps, new Set());
    const id = makeUniqueId(prefix + "-" + (targetList.length + 1), ids);
    targetList.push({
      kind: "chain",
      id: id,
      refs: [
        parseFlowRefJS("[workflow] optimize::dagroup-pku::researchboost::main"),
        parseFlowRefJS("[workflow] optimize::nvlabs::nanolize::main")
      ],
      when: null
    });
    state.selected = { type: "step", id: id };
    commitAndRender(t("addedChain") + id);
  }

  function addNewGate(targetList, prefix) {
    const ids = collectAllStepIds(state.doc.steps, new Set());
    const id = makeUniqueId(prefix + "-" + (targetList.length + 1), ids);
    const ref = parseFlowRefJS("[tool] gate::verify");
    targetList.push({ kind: "gate", id: id, ref: ref, when: null });
    state.selected = { type: "step", id: id };
    commitAndRender(t("addedGate") + id);
  }

  function addNewLoop() {
    const ids = collectAllStepIds(state.doc.steps, new Set());
    const id = makeUniqueId("loop-" + (state.doc.steps.length + 1), ids);
    const childId = makeUniqueId(id + "-1", ids);
    const childRef = parseFlowRefJS("[agent] build::local::coder::main");
    state.doc.steps.push({
      kind: "loop",
      id: id,
      max_iters: 3,
      until: parseConditionJS("pytest passes"),
      steps: [{ kind: "agent", id: childId, ref: childRef, when: null }],
      when: null
    });
    state.selected = { type: "step", id: id };
    commitAndRender(t("addedLoop") + id);
  }

  function addNewParallel() {
    const ids = collectAllStepIds(state.doc.steps, new Set());
    const id = makeUniqueId("parallel-" + (state.doc.steps.length + 1), ids);
    const c1 = makeUniqueId(id + "-1", ids);
    const c2 = makeUniqueId(id + "-2", ids);
    state.doc.steps.push({
      kind: "parallel",
      id: id,
      max_concurrency: 3,
      fail_fast: false,
      merge_strategy: "disjoint-patch",
      steps: [
        {
          kind: "agent", id: c1,
          ref: parseFlowRefJS("[agent] build::local::coder::main"),
          write_scopes: ["src/**"], when: null
        },
        {
          kind: "agent", id: c2,
          ref: parseFlowRefJS("[agent] verify::local::tester::main"),
          write_scopes: ["tests/**"], when: null
        }
      ],
      when: null
    });
    state.selected = { type: "step", id: id };
    commitAndRender(t("addedParallel") + id);
  }

  function addNewHook() {
    const ids = new Set(state.doc.hooks.map(function (h) { return h.id; }));
    const id = makeUniqueId("hook-" + (state.doc.hooks.length + 1), ids);
    state.doc.hooks.push({
      id: id,
      on: "after_loop_iter",
      when: parseConditionJS("diff_lines >= 120"),
      run: [parseFlowRefJS("[workflow] optimize::nvlabs::nanolize::main")]
    });
    state.selected = { type: "hook", id: id };
    commitAndRender(t("addedHook") + id);
  }

  function renderInspector() {
    const body = document.getElementById("inspector-body");
    clearNode(body);

    const addBar = el("div", { class: "btn-row", style: "margin-top:0;margin-bottom:6px" });
    const addStepBtn = el("button", { class: "btn sm", type: "button" }, t("addStep"));
    addStepBtn.addEventListener("click", function () { addNewStep(state.doc.steps, "step"); });
    const addChainBtn = el("button", { class: "btn sm", type: "button" }, t("addChain"));
    addChainBtn.addEventListener("click", function () { addNewChain(state.doc.steps, "chain"); });
    const metaBtn = el("button", { class: "btn sm", type: "button" }, t("flowMeta"));
    metaBtn.addEventListener("click", function () {
      state.selected = null;
      renderAll();
    });
    addBar.append(addStepBtn, addChainBtn, metaBtn);
    body.appendChild(addBar);

    const toolBar = el("div", { class: "tool-add-group", role: "group", "aria-label": "Tools" });
    toolBar.appendChild(el("span", { class: "tool-group-label" }, t("toolLabel")));
    const addGateBtn = el("button", { class: "btn sm", type: "button" }, t("addGate"));
    addGateBtn.addEventListener("click", function () { addNewGate(state.doc.steps, "gate"); });
    const addLoopBtn = el("button", { class: "btn sm", type: "button" }, t("addLoop"));
    addLoopBtn.addEventListener("click", function () { addNewLoop(); });
    const addParallelBtn = el("button", { class: "btn sm", type: "button" }, t("addParallel"));
    addParallelBtn.addEventListener("click", function () { addNewParallel(); });
    const addHookBtn = el("button", { class: "btn sm", type: "button" }, t("addHook"));
    addHookBtn.addEventListener("click", function () { addNewHook(); });
    toolBar.append(addGateBtn, addLoopBtn, addParallelBtn, addHookBtn);
    body.appendChild(toolBar);

    const errBox = el("div", { class: "field-error", style: "display:none" });
    function showErr(msg) {
      errBox.textContent = msg;
      errBox.style.display = "block";
    }
    function clearErr() {
      errBox.style.display = "none";
    }

    if (!state.selected) {
      renderFlowMetaEditor(body, showErr, clearErr);
      body.appendChild(errBox);
      return;
    }

    if (state.selected.type === "step") {
      const loc = findStepLocation(state.doc.steps, state.selected.id, null);
      if (!loc) {
        state.selected = null;
        renderInspector();
        return;
      }
      renderStepEditor(body, loc, showErr, clearErr);
      body.appendChild(errBox);
      return;
    }

    if (state.selected.type === "hook") {
      const hIdx = state.doc.hooks.findIndex(function (h) {
        return h.id === state.selected.id;
      });
      if (hIdx === -1) {
        state.selected = null;
        renderInspector();
        return;
      }
      renderHookEditor(body, hIdx, showErr, clearErr);
      body.appendChild(errBox);
    }
  }

  /* Structured Catalog & Selection Picker Helpers */
  function getCatalogDomains() {
    const present = new Set();
    CATALOG.forEach(function (entry) {
      if (entry && entry.kind) present.add(entry.kind);
    });
    const ordered = [];
    DOMAIN_ORDER.forEach(function (d) {
      if (present.has(d)) {
        ordered.push(d);
        present.delete(d);
      }
    });
    Array.from(present).sort().forEach(function (d) {
      ordered.push(d);
    });
    return ordered;
  }

  function findCatalogEntryForRef(ref) {
    if (!ref || isToolRef(ref) || ref.nested_flow_path) return null;
    if (ref.provenance_kind && ref.source && ref.name && ref.branch) {
      const fullCoord = ref.provenance_kind + "::" + ref.source + "::" +
        ref.name + "::" + ref.branch;
      const exact = CATALOG.find(function (c) { return c.coord === fullCoord; });
      if (exact) return exact;
    }
    if (ref.provenance_kind && ref.name) {
      const byKindName = CATALOG.filter(function (c) {
        return c.kind === ref.provenance_kind && c.name === ref.name;
      });
      if (byKindName.length === 1) return byKindName[0];
    }
    if (ref.name) {
      const byName = CATALOG.filter(function (c) { return c.name === ref.name; });
      if (byName.length === 1) return byName[0];
    }
    return null;
  }

  function formatCatalogLabel(entry) {
    const srcPart = entry.branch && entry.branch !== "main"
      ? (entry.source + " \u00b7 " + entry.branch)
      : entry.source;
    return entry.kind + " \u203a " + entry.name + " (" + srcPart + ")";
  }

  function createStepper(initialVal, minVal, maxVal) {
    let val = Math.max(minVal, Math.min(maxVal, parseInt(initialVal, 10) || minVal));
    const wrap = el("div", { class: "stepper" });
    const decBtn = el("button", {
      class: "stepper-btn", type: "button", "aria-label": "Decrease"
    }, "\u2212");
    const numInp = el("input", {
      type: "number", min: String(minVal), max: String(maxVal), value: String(val)
    });
    const incBtn = el("button", {
      class: "stepper-btn", type: "button", "aria-label": "Increase"
    }, "+");

    function setVal(next) {
      const n = parseInt(next, 10);
      val = isNaN(n) ? minVal : Math.max(minVal, Math.min(maxVal, n));
      numInp.value = String(val);
    }

    decBtn.addEventListener("click", function () { setVal(val - 1); });
    incBtn.addEventListener("click", function () { setVal(val + 1); });
    numInp.addEventListener("change", function () { setVal(numInp.value); });
    wrap.append(decBtn, numInp, incBtn);

    return {
      element: wrap,
      getValue: function () {
        setVal(numInp.value);
        return val;
      }
    };
  }

  function createRefPicker(initialRef) {
    const matched = findCatalogEntryForRef(initialRef);
    const defaultEntry = matched || CATALOG[0] || null;
    const initIsTool = isToolRef(initialRef);
    const pState = {
      primitive: initialRef ? (initIsTool ? "tool" : initialRef.primitive) : (
        defaultEntry ? defaultEntry.default_primitive : "agent"
      ),
      domainFilter: "all",
      selectedCoord: initialRef && !initIsTool
        ? (matched ? matched.coord : "__custom__")
        : (defaultEntry ? defaultEntry.coord : "__custom__"),
      role: (initialRef && initialRef.role) ? initialRef.role : "",
      customTarget: (initialRef && !initIsTool && !matched)
        ? refTarget(initialRef)
        : "",
      gateOp: (initialRef && isGateRef(initialRef) && initialRef.gate_op)
        ? initialRef.gate_op
        : "freeze",
      gateArgs: (initialRef && isGateRef(initialRef) && initialRef.gate_args)
        ? initialRef.gate_args.slice()
        : ["tests/**"]
    };

    const box = el("div", { class: "picker-box" });
    const primGroup = el("div", { class: "seg-group", role: "group" });
    const bodyWrap = el("div", { style: "display:flex;flex-direction:column;gap:8px" });
    const previewChip = el("div", { class: "ref-preview-chip mono" });

    function computeRefString() {
      if (pState.primitive === "tool") {
        if (pState.gateArgs.length > 0) {
          return "[tool] gate::" + pState.gateOp + "(" + pState.gateArgs.join(", ") + ")";
        }
        return "[tool] gate::" + pState.gateOp;
      }
      if (pState.selectedCoord === "__custom__") {
        const raw = String(pState.customTarget || "").trim();
        if (!raw) return "[" + pState.primitive + "] ";
        if (raw.startsWith("[")) return raw;
        return "[" + pState.primitive + "] " + raw;
      }
      const roleSuffix = pState.role ? ("@" + pState.role) : "";
      return "[" + pState.primitive + "] " + pState.selectedCoord + roleSuffix;
    }

    function updatePreview() {
      previewChip.textContent = computeRefString();
    }

    function renderPrimPills() {
      clearNode(primGroup);
      [
        { id: "agent", label: "Agent" },
        { id: "workflow", label: "Workflow" },
        { id: "tool", label: "Tool" }
      ].forEach(function (item) {
        const isActive = pState.primitive === item.id;
        const btn = el("button", {
          type: "button",
          class: "seg-btn prim-" + item.id + (isActive ? " active" : "")
        }, item.label);
        btn.addEventListener("click", function () {
          if (pState.primitive === item.id) return;
          pState.primitive = item.id;
          if (item.id !== "tool" && pState.selectedCoord === "__custom__" &&
              !pState.customTarget && CATALOG.length > 0) {
            const preferred = CATALOG.find(function (c) {
              return c.default_primitive === item.id;
            }) || CATALOG[0];
            pState.selectedCoord = preferred.coord;
            pState.role = "";
          }
          renderAllPicker();
        });
        primGroup.appendChild(btn);
      });
    }

    function renderRecipePickerBody() {
      const domains = getCatalogDomains();
      if (domains.length > 0) {
        const chipRow = el("div", { class: "chip-row" });
        const allChip = el("button", {
          type: "button",
          class: "chip-btn" + (pState.domainFilter === "all" ? " active" : "")
        }, t("roleAll"));
        allChip.addEventListener("click", function () {
          pState.domainFilter = "all";
          renderRecipePickerBodyWrap();
        });
        chipRow.appendChild(allChip);

        domains.forEach(function (dom) {
          const chip = el("button", {
            type: "button",
            "data-domain": dom,
            class: "chip-btn" + (pState.domainFilter === dom ? " active" : "")
          });
          chip.append(
            el("span", { class: "chip-dot", "aria-hidden": "true" }),
            document.createTextNode(dom)
          );
          chip.addEventListener("click", function () {
            pState.domainFilter = dom;
            const filtered = CATALOG.filter(function (c) { return c.kind === dom; });
            if (pState.selectedCoord !== "__custom__" && filtered.length > 0) {
              const stillIn = filtered.some(function (c) {
                return c.coord === pState.selectedCoord;
              });
              if (!stillIn) {
                pState.selectedCoord = filtered[0].coord;
                pState.role = "";
              }
            }
            renderRecipePickerBodyWrap();
          });
          chipRow.appendChild(chip);
        });
        bodyWrap.appendChild(chipRow);
      }

      const filteredEntries = pState.domainFilter === "all"
        ? CATALOG
        : CATALOG.filter(function (c) { return c.kind === pState.domainFilter; });

      const recipeLabel = el("div", { class: "picker-sub-label" }, t("recipeLabel"));
      const recipeSelect = el("select");

      if (pState.domainFilter === "all" && domains.length > 0) {
        domains.forEach(function (dom) {
          const domEntries = filteredEntries.filter(function (c) { return c.kind === dom; });
          if (!domEntries.length) return;
          const grp = el("optgroup", { label: dom });
          domEntries.forEach(function (entry) {
            const opt = el("option", { value: entry.coord }, formatCatalogLabel(entry));
            if (pState.selectedCoord === entry.coord) opt.selected = true;
            grp.appendChild(opt);
          });
          recipeSelect.appendChild(grp);
        });
      } else {
        filteredEntries.forEach(function (entry) {
          const opt = el("option", { value: entry.coord }, formatCatalogLabel(entry));
          if (pState.selectedCoord === entry.coord) opt.selected = true;
          recipeSelect.appendChild(opt);
        });
      }

      const customOpt = el("option", { value: "__custom__" }, t("customFlowPlaceholder"));
      if (pState.selectedCoord === "__custom__" || !filteredEntries.length) {
        customOpt.selected = true;
      }
      recipeSelect.appendChild(customOpt);

      recipeSelect.addEventListener("change", function () {
        pState.selectedCoord = recipeSelect.value;
        pState.role = "";
        renderRecipePickerBodyWrap();
      });
      bodyWrap.append(recipeLabel, recipeSelect);

      if (pState.selectedCoord === "__custom__") {
        const customLbl = el("div", { class: "picker-sub-label" },
          "Custom Coordinate or Nested .flow.md Path");
        const customInp = el("input", {
          value: pState.customTarget,
          placeholder: pState.primitive === "workflow"
            ? "./sub-check.flow.md or kind::source::name::branch"
            : "kind::source::name::branch"
        });
        customInp.addEventListener("input", function () {
          pState.customTarget = customInp.value;
          updatePreview();
        });
        bodyWrap.append(customLbl, customInp);
      } else {
        const entry = CATALOG.find(function (c) { return c.coord === pState.selectedCoord; });
        if (entry) {
          if (entry.description) {
            bodyWrap.appendChild(el("div", { class: "picker-desc" }, entry.description));
          }
          const roleLbl = el("div", { class: "picker-sub-label" }, "Role Target");
          const roleSelect = el("select");
          const roles = Array.isArray(entry.roles) ? entry.roles : [];
          const defaultLbl = (pState.primitive === "workflow" || roles.length > 1)
            ? "(full workflow)"
            : (roles.length === 1 ? ("(default \u00b7 @" + roles[0] + ")") : "(full workflow)");
          const defOpt = el("option", { value: "" }, defaultLbl);
          if (!pState.role) defOpt.selected = true;
          roleSelect.appendChild(defOpt);

          if (roles.length > 1) {
            roles.forEach(function (r) {
              const opt = el("option", { value: r }, "@" + r);
              if (pState.role === r) opt.selected = true;
              roleSelect.appendChild(opt);
            });
          } else if (pState.role) {
            const extraOpt = el("option", { value: pState.role }, "@" + pState.role);
            extraOpt.selected = true;
            roleSelect.appendChild(extraOpt);
          }

          roleSelect.addEventListener("change", function () {
            pState.role = roleSelect.value;
            updatePreview();
          });
          bodyWrap.append(roleLbl, roleSelect);
        }
      }
    }

    function renderGatePickerBody() {
      bodyWrap.appendChild(el("div", { class: "picker-sub-label" }, "Gate Operation"));
      const opGroup = el("div", { class: "seg-group", role: "group" });
      GATE_OP_LIST.forEach(function (op) {
        const btn = el("button", {
          type: "button",
          class: "seg-btn" + (pState.gateOp === op ? " active" : "")
        }, op);
        btn.addEventListener("click", function () {
          pState.gateOp = op;
          renderRecipePickerBodyWrap();
        });
        opGroup.appendChild(btn);
      });
      bodyWrap.appendChild(opGroup);

      const hint = getGateHint(pState.gateOp);
      if (hint) {
        bodyWrap.appendChild(el("div", { class: "picker-desc" }, hint));
      }

      if (pState.gateOp === "freeze") {
        bodyWrap.appendChild(el("div", { class: "picker-sub-label" }, "Frozen File Globs"));
        const globRow = el("div", { class: "chip-row" });

        FREEZE_PRESETS.forEach(function (glob) {
          const active = pState.gateArgs.includes(glob);
          const chip = el("button", {
            type: "button",
            class: "chip-btn mono" + (active ? " active" : "")
          }, glob);
          chip.addEventListener("click", function () {
            const idx = pState.gateArgs.indexOf(glob);
            if (idx >= 0) pState.gateArgs.splice(idx, 1);
            else pState.gateArgs.push(glob);
            renderRecipePickerBodyWrap();
          });
          globRow.appendChild(chip);
        });

        pState.gateArgs.forEach(function (glob) {
          if (FREEZE_PRESETS.includes(glob)) return;
          const chip = el("button", {
            type: "button",
            class: "chip-btn mono active",
            title: "Click to remove glob"
          }, glob + " \u00d7");
          chip.addEventListener("click", function () {
            const idx = pState.gateArgs.indexOf(glob);
            if (idx >= 0) pState.gateArgs.splice(idx, 1);
            renderRecipePickerBodyWrap();
          });
          globRow.appendChild(chip);
        });
        bodyWrap.appendChild(globRow);

        const addRow = el("div", { class: "glob-add-row" });
        const globInp = el("input", {
          placeholder: "Custom glob (e.g. pyproject.toml)"
        });
        const globAddBtn = el("button", { class: "btn sm", type: "button" }, "+ Add");
        function addCustomGlob() {
          const g = globInp.value.trim();
          if (!g) return;
          const norm = g.replace(/\\/g, "/");
          if (norm.startsWith("/") || norm.split("/").includes("..")) {
            showToast("Glob must be relative without '..'");
            return;
          }
          if (!pState.gateArgs.includes(g)) {
            pState.gateArgs.push(g);
          }
          globInp.value = "";
          renderRecipePickerBodyWrap();
        }
        globAddBtn.addEventListener("click", addCustomGlob);
        globInp.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter") {
            ev.preventDefault();
            addCustomGlob();
          }
        });
        addRow.append(globInp, globAddBtn);
        bodyWrap.appendChild(addRow);
      }
    }

    function renderRecipePickerBodyWrap() {
      clearNode(bodyWrap);
      if (pState.primitive === "tool") {
        renderGatePickerBody();
      } else {
        renderRecipePickerBody();
      }
      updatePreview();
    }

    function renderAllPicker() {
      renderPrimPills();
      renderRecipePickerBodyWrap();
    }

    box.append(primGroup, bodyWrap, previewChip);
    renderAllPicker();

    return {
      element: box,
      getRefString: computeRefString,
      getParsedRef: function () {
        return parseFlowRefJS(computeRefString());
      }
    };
  }

  function createConditionBuilder(initialCond, opts) {
    const allowEmpty = !opts || opts.allowEmpty !== false;
    const detExprs = initialCond && Array.isArray(initialCond.deterministic_exprs)
      ? initialCond.deterministic_exprs
      : [];
    const nlClauses = initialCond && Array.isArray(initialCond.nl_clauses)
      ? initialCond.nl_clauses
      : [];
    const initComb = (initialCond && initialCond.combinator === "or") ? "OR" : "AND";

    let detPreset = "none";
    let threshold = 120;
    let customDetRaw = "";

    if (detExprs.length === 1) {
      const d = detExprs[0].trim();
      let m = null;
      if (/^pytest\s+passes$/i.test(d)) {
        detPreset = "pytest_passes";
      } else if (/^tests_failed$/i.test(d)) {
        detPreset = "tests_failed";
      } else if ((m = /^diff_lines\s*>=\s*(\d+)$/.exec(d))) {
        detPreset = "diff_lines";
        threshold = parseInt(m[1], 10);
      } else if ((m = /^files_changed\s*>=\s*(\d+)$/.exec(d))) {
        detPreset = "files_changed";
        threshold = parseInt(m[1], 10);
      } else if ((m = /^every_n_iters\s*==\s*(\d+)$/.exec(d))) {
        detPreset = "every_n_iters";
        threshold = parseInt(m[1], 10);
      } else {
        detPreset = "custom";
        customDetRaw = d;
      }
    } else if (detExprs.length > 1) {
      detPreset = "custom";
      customDetRaw = detExprs.join(" " + initComb + " ");
    }

    const cState = {
      detPreset: detPreset,
      threshold: threshold,
      customDetRaw: customDetRaw,
      combinator: initComb,
      nlText: nlClauses.length ? nlClauses.join(" " + initComb + " ") : ""
    };

    const DEFAULTS = { diff_lines: 120, files_changed: 5, every_n_iters: 2 };
    const box = el("div", { class: "picker-box" });

    const detRow = el("div", { class: "cond-det-row" });
    const detSelect = el("select");
    const presetOpts = [
      { value: "none", label: "(none)" },
      { value: "pytest_passes", label: "pytest passes" },
      { value: "tests_failed", label: "tests_failed" },
      { value: "diff_lines", label: "diff_lines >=" },
      { value: "files_changed", label: "files_changed >=" },
      { value: "every_n_iters", label: "every_n_iters ==" }
    ];
    if (cState.customDetRaw) {
      presetOpts.push({ value: "custom", label: "Custom: " + cState.customDetRaw });
    }
    presetOpts.forEach(function (o) {
      const opt = el("option", { value: o.value }, o.label);
      if (o.value === cState.detPreset) opt.selected = true;
      detSelect.appendChild(opt);
    });

    const numInp = el("input", {
      type: "number", min: "1", value: String(cState.threshold)
    });
    detRow.append(detSelect, numInp);

    const combWrap = el("div", { style: "display:none;align-items:center;gap:8px" });
    combWrap.appendChild(el("span", { class: "picker-sub-label" }, "Combine"));
    const combGroup = el("div", { class: "seg-group", style: "width:120px" });
    const andBtn = el("button", { type: "button", class: "seg-btn" }, "AND");
    const orBtn = el("button", { type: "button", class: "seg-btn" }, "OR");
    combGroup.append(andBtn, orBtn);
    combWrap.appendChild(combGroup);

    const nlLbl = el("div", { class: "picker-sub-label" },
      "Natural-Language Clause (optional main_agent:)");
    const nlInp = el("input", {
      value: cState.nlText,
      placeholder: "Optional (e.g. architecture is clean)"
    });
    const preview = el("div", { class: "cond-preview-chip mono" });

    function getDetString() {
      const n = Math.max(1, parseInt(numInp.value, 10) || DEFAULTS[cState.detPreset] || 1);
      if (cState.detPreset === "pytest_passes") return "pytest passes";
      if (cState.detPreset === "tests_failed") return "tests_failed";
      if (cState.detPreset === "diff_lines") return "diff_lines >= " + n;
      if (cState.detPreset === "files_changed") return "files_changed >= " + n;
      if (cState.detPreset === "every_n_iters") return "every_n_iters == " + n;
      if (cState.detPreset === "custom") return cState.customDetRaw;
      return "";
    }

    function getRawString() {
      const detStr = getDetString();
      const nlTrim = nlInp.value.trim();
      const nlStr = nlTrim
        ? (/^(?:main_agent|judge)\s*:/i.test(nlTrim) ? nlTrim : ("main_agent: " + nlTrim))
        : "";
      if (detStr && nlStr) return detStr + " " + cState.combinator + " " + nlStr;
      return detStr || nlStr || "";
    }

    function syncUI() {
      const needsNum = ["diff_lines", "files_changed", "every_n_iters"].includes(
        cState.detPreset
      );
      numInp.style.display = needsNum ? "block" : "none";
      const hasDet = Boolean(getDetString());
      const hasNl = Boolean(nlInp.value.trim());
      combWrap.style.display = (hasDet && hasNl) ? "flex" : "none";
      andBtn.classList.toggle("active", cState.combinator === "AND");
      orBtn.classList.toggle("active", cState.combinator === "OR");
      const raw = getRawString();
      preview.textContent = raw || (
        allowEmpty ? "(no condition)" : "(select a rule or enter criteria)"
      );
    }

    detSelect.addEventListener("change", function () {
      cState.detPreset = detSelect.value;
      if (DEFAULTS[cState.detPreset] !== undefined) {
        cState.threshold = DEFAULTS[cState.detPreset];
        numInp.value = String(cState.threshold);
      }
      syncUI();
    });
    numInp.addEventListener("input", syncUI);
    nlInp.addEventListener("input", syncUI);
    andBtn.addEventListener("click", function () {
      cState.combinator = "AND";
      syncUI();
    });
    orBtn.addEventListener("click", function () {
      cState.combinator = "OR";
      syncUI();
    });

    box.append(
      el("div", { class: "picker-sub-label" }, "Deterministic Rule"),
      detRow,
      combWrap,
      nlLbl,
      nlInp,
      preview
    );
    syncUI();

    return {
      element: box,
      getRawString: getRawString,
      getCondition: function () {
        const raw = getRawString().trim();
        if (!raw) {
          if (allowEmpty) return null;
          throw new Error("Condition requires a deterministic rule or natural-language clause");
        }
        return parseConditionJS(raw);
      }
    };
  }

  function createRefListEditor(initialRefs, opts) {
    const minItems = opts.minItems || 1;
    const refs = initialRefs.slice();
    let editingIdx = -1;
    let addingNew = false;

    const wrap = el("div", { class: "form-field" });
    wrap.appendChild(el("label", null, opts.label || "Steps"));
    const listEl = el("div", { class: "ref-chip-list" });
    const pickerHost = el("div");
    const addBtn = el("button", { class: "btn sm", type: "button" }, "+ Add Step");

    function notifyChange(msg) {
      if (opts.onChange) opts.onChange(refs.slice(), msg);
    }

    function renderPickerPanel() {
      clearNode(pickerHost);
      if (!addingNew && editingIdx === -1) {
        addBtn.style.display = "inline-flex";
        return;
      }
      addBtn.style.display = "none";
      const seedRef = editingIdx >= 0 ? refs[editingIdx] : null;
      const picker = createRefPicker(seedRef);
      const panel = el("div", {
        style: "display:flex;flex-direction:column;gap:8px;margin-top:6px"
      });
      panel.appendChild(picker.element);

      const row = el("div", { class: "btn-row", style: "margin-top:0" });
      const confirmBtn = el("button", { class: "btn primary sm", type: "button" },
        editingIdx >= 0 ? "Update Step" : "Add Step");
      confirmBtn.addEventListener("click", function () {
        try {
          const parsed = picker.getParsedRef();
          if (editingIdx >= 0) {
            refs[editingIdx] = parsed;
            editingIdx = -1;
            notifyChange("Updated step");
          } else {
            refs.push(parsed);
            addingNew = false;
            notifyChange("Added step");
          }
          renderList();
          renderPickerPanel();
        } catch (err) {
          if (opts.onError) opts.onError(err.message);
        }
      });
      const cancelBtn = el("button", { class: "btn sm", type: "button" }, "Cancel");
      cancelBtn.addEventListener("click", function () {
        editingIdx = -1;
        addingNew = false;
        renderList();
        renderPickerPanel();
      });
      row.append(confirmBtn, cancelBtn);
      panel.appendChild(row);
      pickerHost.appendChild(panel);
    }

    function renderList() {
      clearNode(listEl);
      refs.forEach(function (ref, idx) {
        const card = el("div", {
          class: "ref-chip-card" + (editingIdx === idx ? " editing" : "")
        });
        const info = el("div", { class: "ref-chip-info", title: "Click to edit step" });
        info.addEventListener("click", function () {
          addingNew = false;
          editingIdx = (editingIdx === idx) ? -1 : idx;
          renderList();
          renderPickerPanel();
        });

        const top = el("div", { class: "ref-chip-top" });
        const primText = refBadgeLabel(ref);
        const primClass = isToolRef(ref) ? "tool" : ref.primitive;
        top.appendChild(el("span", { class: "prim-tag " + primClass }, primText));
        if (ref.provenance_kind) {
          top.appendChild(el("span", { class: "prov-pill" }, ref.provenance_kind));
        }
        const titleTxt = refMainLabel(ref) + (ref.role ? (" @" + ref.role) : "");
        top.appendChild(el("span", { class: "ref-chip-name" }, titleTxt));
        info.appendChild(top);

        let subTxt = refSourceBreadcrumb(ref);
        if (isGateRef(ref) && ref.gate_args && ref.gate_args.length) {
          subTxt = ref.gate_args.join(", ");
        }
        if (subTxt) {
          info.appendChild(el("div", { class: "ref-chip-sub mono" }, subTxt));
        }

        const acts = el("div", { class: "ref-chip-actions" });
        const up = el("button", {
          class: "icon-btn", type: "button", title: "Move up"
        }, "\u2191");
        if (idx === 0) up.disabled = true;
        up.addEventListener("click", function () {
          if (idx <= 0) return;
          const tmp = refs[idx - 1];
          refs[idx - 1] = refs[idx];
          refs[idx] = tmp;
          if (editingIdx === idx) editingIdx = idx - 1;
          else if (editingIdx === idx - 1) editingIdx = idx;
          renderList();
          notifyChange("Reordered step");
        });

        const down = el("button", {
          class: "icon-btn", type: "button", title: "Move down"
        }, "\u2193");
        if (idx === refs.length - 1) down.disabled = true;
        down.addEventListener("click", function () {
          if (idx >= refs.length - 1) return;
          const tmp = refs[idx + 1];
          refs[idx + 1] = refs[idx];
          refs[idx] = tmp;
          if (editingIdx === idx) editingIdx = idx + 1;
          else if (editingIdx === idx + 1) editingIdx = idx;
          renderList();
          notifyChange("Reordered step");
        });

        const del = el("button", {
          class: "icon-btn danger", type: "button", title: "Remove step"
        }, "\u00d7");
        del.addEventListener("click", function () {
          if (refs.length <= minItems) {
            if (opts.onError) {
              opts.onError("Requires at least " + minItems + " item" + (minItems > 1 ? "s" : ""));
            }
            return;
          }
          refs.splice(idx, 1);
          if (editingIdx === idx) editingIdx = -1;
          else if (editingIdx > idx) editingIdx -= 1;
          renderList();
          renderPickerPanel();
          notifyChange("Removed step");
        });

        acts.append(up, down, del);
        card.append(info, acts);
        listEl.appendChild(card);
      });
    }

    addBtn.addEventListener("click", function () {
      editingIdx = -1;
      addingNew = true;
      renderList();
      renderPickerPanel();
    });

    wrap.append(listEl, addBtn, pickerHost);
    renderList();
    renderPickerPanel();

    return {
      element: wrap,
      getRefs: function () { return refs.slice(); }
    };
  }

  function renderFlowMetaEditor(container, showErr, clearErr) {
    container.appendChild(el("div", { class: "hint-box" }, t("metaHint")));

    let selectedMode = state.doc.execution_mode || "auto";
    const modeWrap = el("div", { class: "form-field" });
    modeWrap.appendChild(el("label", null, t("execModeLabel")));
    const modeGroup = el("div", { class: "seg-group", role: "group" });
    const modeHintEl = el("div", { class: "picker-desc" }, execModeHint(selectedMode));
    function renderModePills() {
      clearNode(modeGroup);
      EXEC_MODES.forEach(function (modeVal) {
        const btn = el("button", {
          type: "button",
          class: "seg-btn" + (selectedMode === modeVal ? " active" : "")
        }, execModeLabel(modeVal, false));
        btn.addEventListener("click", function () {
          selectedMode = modeVal;
          state.doc.execution_mode = modeVal;
          modeHintEl.textContent = execModeHint(modeVal);
          renderModePills();
          commitAndRender(t("execModeSwitched") + execModeLabel(modeVal, false));
        });
        modeGroup.appendChild(btn);
      });
    }
    renderModePills();
    modeWrap.append(modeGroup, modeHintEl);
    container.appendChild(modeWrap);

    const nameInput = el("input", { value: state.doc.name });
    const entryInput = el("input", {
      value: state.doc.main_entry || DEFAULT_MAIN_ENTRY
    });
    const exitInput = el("input", {
      value: state.doc.main_exit || DEFAULT_MAIN_EXIT
    });
    const provInput = el("input", { value: state.doc.provenance });
    const descInput = el("textarea", { rows: "5" });
    descInput.value = state.doc.description || "";

    function addField(lbl, input) {
      const wrap = el("div", { class: "form-field" });
      wrap.append(el("label", null, lbl), input);
      container.appendChild(wrap);
    }
    addField(t("flowName"), nameInput);
    addField(t("mainEntryLabel"), entryInput);
    addField(t("mainExitLabel"), exitInput);
    addField(t("provenance"), provInput);
    addField(t("description"), descInput);

    const saveBtn = el("button", { class: "btn primary", type: "button" }, t("applyMeta"));
    saveBtn.addEventListener("click", function () {
      clearErr();
      const n = nameInput.value.trim();
      const p = provInput.value.trim();
      if (!NAME_RE.test(n)) { showErr(t("invalidFlowName")); return; }
      const pParts = p.split("::");
      if (pParts.length !== 4 || !pParts.every(function (s) { return NAME_RE.test(s); })) {
        showErr(t("invalidProv"));
        return;
      }
      state.doc.name = n;
      state.doc.main_entry = entryInput.value.trim() || DEFAULT_MAIN_ENTRY;
      state.doc.main_exit = exitInput.value.trim() || DEFAULT_MAIN_EXIT;
      state.doc.provenance = p;
      state.doc.description = descInput.value.trim();
      state.doc.execution_mode = selectedMode;
      commitAndRender(t("updatedMeta"));
    });
    container.appendChild(saveBtn);
  }

  function renderStepEditor(container, loc, showErr, clearErr) {
    const step = loc.step;
    const idInput = el("input", { value: step.id });

    function addField(lbl, node) {
      const wrap = el("div", { class: "form-field" });
      wrap.append(el("label", null, lbl), node);
      container.appendChild(wrap);
    }

    addField(t("stepId"), idInput);

    let refPicker = null;
    let maxStepper = null;
    let untilBuilder = null;
    let chainEditor = null;
    let parConcStepper = null;
    let parMergeValue = step.merge_strategy || "disjoint-patch";
    let parFailFastInput = null;
    let harnessInput = null;
    let modelInput = null;
    let profileInput = null;
    let fallbackInput = null;
    let scopesInput = null;

    if (step.kind === "loop") {
      maxStepper = createStepper(step.max_iters, 1, 50);
      untilBuilder = createConditionBuilder(step.until, { allowEmpty: false });
      addField(t("maxIters"), maxStepper.element);
      addField(t("untilCond"), untilBuilder.element);
    } else if (step.kind === "parallel") {
      parConcStepper = createStepper(step.max_concurrency || 3, 1, 16);
      addField(t("maxConc"), parConcStepper.element);
      const mergeSeg = el("div", { class: "btn-row", style: "margin-top:0" });
      ["disjoint-patch", "readonly-only"].forEach(function (modeOpt) {
        const b = el("button", {
          class: "btn sm" + (parMergeValue === modeOpt ? " primary" : ""),
          type: "button"
        }, modeOpt);
        b.addEventListener("click", function () {
          parMergeValue = modeOpt;
          Array.from(mergeSeg.children).forEach(function (childBtn) {
            childBtn.className = "btn sm" + (childBtn.textContent === modeOpt ? " primary" : "");
          });
        });
        mergeSeg.appendChild(b);
      });
      addField(t("mergeStrategy"), mergeSeg);
      parFailFastInput = el("input", { type: "checkbox" });
      parFailFastInput.checked = Boolean(step.fail_fast);
      const ffWrap = el("label", { class: "toggle-row" });
      ffWrap.append(el("span", null, t("failFast")), parFailFastInput);
      container.appendChild(ffWrap);
    } else if (step.kind === "chain") {
      chainEditor = createRefListEditor(step.refs, {
        label: t("chainedSteps"),
        minItems: 2,
        onError: showErr,
        onChange: function (updatedRefs, msg) {
          clearErr();
          step.refs = updatedRefs;
          syncEmbeddedIR();
          postEmbeddedChange();
          renderTopology();
          updateMarkdownPreview();
          if (msg) showToast(msg);
        }
      });
      container.appendChild(chainEditor.element);
    } else {
      refPicker = createRefPicker(step.ref);
      addField(t("stepTarget"), refPicker.element);
      if (step.kind === "agent" || step.kind === "workflow") {
        const harnessBox = el("div", { style: "display:flex;flex-direction:column;gap:6px" });
        const harnessChips = el("div", { class: "chip-row" });
        harnessInput = el("input", {
          value: step.harness || "",
          placeholder: t("harnessPlaceholder")
        });
        function syncHarnessChips() {
          clearNode(harnessChips);
          const curH = harnessInput.value.trim().toLowerCase();
          const defChip = el("button", {
            type: "button",
            class: "chip-btn compact" + (!curH ? " active" : "")
          }, t("harnessDefaultChip"));
          defChip.addEventListener("click", function () {
            harnessInput.value = "";
            syncHarnessChips();
          });
          harnessChips.appendChild(defChip);
          RUNTIME_CATALOG.harnesses.forEach(function (hName) {
            const cBtn = el("button", {
              type: "button",
              class: "chip-btn compact mono" + (curH === hName ? " active" : "")
            }, hName);
            cBtn.addEventListener("click", function () {
              harnessInput.value = hName;
              syncHarnessChips();
            });
            harnessChips.appendChild(cBtn);
          });
        }
        harnessInput.addEventListener("input", syncHarnessChips);
        syncHarnessChips();
        harnessBox.append(harnessChips, harnessInput);
        addField(t("harnessLabel"), harnessBox);

        const modelListId = "agpkg-model-datalist";
        let modelListEl = document.getElementById(modelListId);
        if (!modelListEl) {
          modelListEl = el("datalist", { id: modelListId });
          document.body.appendChild(modelListEl);
        }
        clearNode(modelListEl);
        RUNTIME_CATALOG.models.forEach(function (mName) {
          modelListEl.appendChild(el("option", { value: mName }));
        });
        const modelBox = el("div", { style: "display:flex;flex-direction:column;gap:6px" });
        modelInput = el("input", {
          value: step.model || "",
          placeholder: t("modelPlaceholder"),
          list: modelListId
        });
        if (RUNTIME_CATALOG.models.length > 0) {
          const modelChips = el("div", { class: "chip-row" });
          function syncModelChips() {
            clearNode(modelChips);
            const curM = modelInput.value.trim();
            RUNTIME_CATALOG.models.slice(0, 10).forEach(function (mName) {
              const mBtn = el("button", {
                type: "button",
                class: "chip-btn compact mono" + (curM === mName ? " active" : "")
              }, mName);
              mBtn.addEventListener("click", function () {
                modelInput.value = (curM === mName) ? "" : mName;
                syncModelChips();
              });
              modelChips.appendChild(mBtn);
            });
          }
          modelInput.addEventListener("input", syncModelChips);
          syncModelChips();
          modelBox.append(modelChips, modelInput);
        } else {
          modelBox.append(modelInput);
        }
        addField(t("modelLabel"), modelBox);

        const profileListId = "agpkg-profile-datalist";
        let profileListEl = document.getElementById(profileListId);
        if (!profileListEl) {
          profileListEl = el("datalist", { id: profileListId });
          document.body.appendChild(profileListEl);
        }
        clearNode(profileListEl);
        RUNTIME_CATALOG.profiles.forEach(function (pName) {
          profileListEl.appendChild(el("option", { value: pName }));
        });
        profileInput = el("input", {
          value: step.model_profile || "",
          placeholder: t("modelProfilePlaceholder"),
          list: profileListId
        });
        addField(t("modelProfileLabel"), profileInput);

        fallbackInput = el("input", {
          value: (step.fallback_harnesses || []).join(", "),
          placeholder: "codex, dsh"
        });
        scopesInput = el("input", {
          value: formatScopeListJS(step.write_scopes || []),
          placeholder: "src/**, tests/**"
        });
        addField(t("fallbackLabel"), fallbackInput);
        addField(t("writeScopesLabel"), scopesInput);
      }
    }

    const whenBuilder = createConditionBuilder(step.when, { allowEmpty: true });
    addField(t("whenCondLabel"), whenBuilder.element);

    const siblingIds = (loc.list || []).map(function (s) { return s.id; }).filter(function (id) {
      return id !== step.id;
    });
    const afterInput = el("input", {
      value: (step.after || []).join(", "),
      placeholder: t("afterDepsPlaceholder")
    });
    const afterBox = el("div", { style: "display:flex;flex-direction:column;gap:6px" });
    if (siblingIds.length) {
      const afterChips = el("div", { class: "chip-row" });
      function syncAfterChips() {
        clearNode(afterChips);
        const curSet = new Set(afterInput.value.split(",").map(function (s) {
          return s.trim();
        }).filter(Boolean));
        siblingIds.forEach(function (sibId) {
          const btn = el("button", {
            type: "button",
            class: "chip-btn compact mono" + (curSet.has(sibId) ? " active" : "")
          }, sibId);
          btn.addEventListener("click", function () {
            if (curSet.has(sibId)) curSet.delete(sibId);
            else curSet.add(sibId);
            afterInput.value = Array.from(curSet).join(", ");
            syncAfterChips();
          });
          afterChips.appendChild(btn);
        });
      }
      afterInput.addEventListener("input", syncAfterChips);
      syncAfterChips();
      afterBox.append(afterChips, afterInput);
    } else {
      afterBox.append(afterInput);
    }
    addField(t("afterDepsLabel"), afterBox);

    const actions = el("div", { class: "btn-row" });
    const applyBtn = el("button", { class: "btn primary sm", type: "button" }, t("applyBtn"));
    applyBtn.addEventListener("click", function () {
      clearErr();
      try {
        const newId = idInput.value.trim();
        if (!NAME_RE.test(newId)) throw new Error("Invalid step id '" + newId + "'");
        const existing = collectAllStepIds(state.doc.steps, new Set());
        existing.delete(step.id);
        if (existing.has(newId)) throw new Error("Duplicate step id '" + newId + "'");

        const newAfter = [];
        afterInput.value.split(",").map(function (s) {
          return s.trim().toLowerCase();
        }).filter(Boolean).forEach(function (depId) {
          if (!NAME_RE.test(depId)) throw new Error("Invalid dependency id '" + depId + "'");
          if (newAfter.indexOf(depId) === -1) newAfter.push(depId);
        });
        const oldAfter = Array.isArray(step.after) ? step.after.slice() : [];
        const oldId = step.id;

        const newWhen = whenBuilder.getCondition();

        if (step.kind === "loop") {
          const m = maxStepper.getValue();
          if (isNaN(m) || m < 1 || m > 50) throw new Error("max_iters must be 1..50");
          const newUntil = untilBuilder.getCondition();
          step.id = newId;
          step.after = newAfter;
          step.max_iters = m;
          step.until = newUntil;
          step.when = newWhen;
        } else if (step.kind === "parallel") {
          const conc = parConcStepper.getValue();
          if (isNaN(conc) || conc < 1 || conc > 16) {
            throw new Error("max_concurrency must be 1..16");
          }
          step.id = newId;
          step.after = newAfter;
          step.max_concurrency = conc;
          step.merge_strategy = parMergeValue;
          step.fail_fast = Boolean(parFailFastInput.checked);
          step.when = newWhen;
        } else if (step.kind === "chain") {
          const parsedRefs = chainEditor.getRefs();
          if (parsedRefs.length < 2) throw new Error("Chain requires >= 2 refs");
          step.id = newId;
          step.after = newAfter;
          step.refs = parsedRefs;
          step.when = newWhen;
        } else {
          step.after = newAfter;
          const parsedRef = refPicker.getParsedRef();
          step.id = newId;
          step.kind = isGateRef(parsedRef) ? "gate" : parsedRef.primitive;
          step.ref = parsedRef;
          step.when = newWhen;
          if (step.kind === "gate") {
            delete step.harness;
            delete step.model;
            delete step.model_profile;
            delete step.fallback_harnesses;
            delete step.write_scopes;
          } else {
            if (harnessInput) {
              const hVal = harnessInput.value.trim().toLowerCase();
              step.harness = hVal || null;
            }
            if (modelInput) {
              step.model = validateModelJS(modelInput.value);
            }
            if (profileInput) {
              const pVal = profileInput.value.trim();
              step.model_profile = pVal || null;
            }
            if (fallbackInput) {
              step.fallback_harnesses = fallbackInput.value.split(",").map(function (s) {
                return s.trim();
              }).filter(Boolean);
            }
            if (scopesInput) {
              step.write_scopes = parseScopeListJS(scopesInput.value);
            }
          }
        }
        try {
          computeDagWavesJS(loc.list);
        } catch (dagErr) {
          step.id = oldId;
          step.after = oldAfter;
          throw dagErr;
        }
        state.selected = { type: "step", id: step.id };
        commitAndRender(t("savedPrefix") + step.id);
      } catch (e) {
        showErr(e.message);
      }
    });

    const upBtn = el("button", { class: "btn sm", type: "button" }, "\u2191");
    upBtn.addEventListener("click", function () {
      if (loc.index <= 0) return;
      const tmp = loc.list[loc.index - 1];
      loc.list[loc.index - 1] = loc.list[loc.index];
      loc.list[loc.index] = tmp;
      commitAndRender(t("movedUp"));
    });

    const downBtn = el("button", { class: "btn sm", type: "button" }, "\u2193");
    downBtn.addEventListener("click", function () {
      if (loc.index >= loc.list.length - 1) return;
      const tmp = loc.list[loc.index + 1];
      loc.list[loc.index + 1] = loc.list[loc.index];
      loc.list[loc.index] = tmp;
      commitAndRender(t("movedDown"));
    });

    const delBtn = el("button", { class: "btn sm danger", type: "button" }, t("deleteBtn"));
    delBtn.addEventListener("click", function () {
      clearErr();
      if (loc.list.length <= 1) {
        showErr(t("cannotDeleteLast"));
        return;
      }
      loc.list.splice(loc.index, 1);
      state.selected = null;
      commitAndRender(t("deletedPrefix") + step.id);
    });

    actions.append(applyBtn, upBtn, downBtn, delBtn);
    if (step.kind === "loop" || step.kind === "parallel") {
      const addChildBtn = el("button", { class: "btn sm", type: "button" }, t("addChildBtn"));
      addChildBtn.addEventListener("click", function () {
        addNewStep(step.steps, step.id);
      });
      actions.appendChild(addChildBtn);
    }
    container.appendChild(actions);
  }

  function renderHookEditor(container, hIdx, showErr, clearErr) {
    const hook = state.doc.hooks[hIdx];
    const idInput = el("input", { value: hook.id });
    let selectedTrigger = hook.on;

    function addField(lbl, node) {
      const wrap = el("div", { class: "form-field" });
      wrap.append(el("label", null, lbl), node);
      container.appendChild(wrap);
    }
    addField(t("hookId"), idInput);

    const triggerBox = el("div", { style: "display:flex;flex-direction:column;gap:6px" });
    const triggerGroup = el("div", { class: "seg-group grid-2", role: "group" });
    const triggerHint = el("div", { class: "picker-desc" },
      getHookTriggerHint(selectedTrigger));

    function renderTriggerPills() {
      clearNode(triggerGroup);
      HOOK_TRIGGERS.forEach(function (trig) {
        const btn = el("button", {
          type: "button",
          class: "seg-btn mono" + (selectedTrigger === trig ? " active" : "")
        }, trig);
        btn.addEventListener("click", function () {
          selectedTrigger = trig;
          triggerHint.textContent = getHookTriggerHint(trig);
          renderTriggerPills();
        });
        triggerGroup.appendChild(btn);
      });
    }
    renderTriggerPills();
    triggerBox.append(triggerGroup, triggerHint);
    addField(t("triggerEvent"), triggerBox);

    const whenBuilder = createConditionBuilder(hook.when, { allowEmpty: false });
    addField(t("whenCond"), whenBuilder.element);

    const runEditor = createRefListEditor(hook.run, {
      label: t("runSteps"),
      minItems: 1,
      onError: showErr,
      onChange: function (updatedRefs, msg) {
        clearErr();
        hook.run = updatedRefs;
        syncEmbeddedIR();
        postEmbeddedChange();
        renderTopology();
        updateMarkdownPreview();
        if (msg) showToast(msg);
      }
    });
    container.appendChild(runEditor.element);

    const actions = el("div", { class: "btn-row" });
    const applyBtn = el("button", { class: "btn primary sm", type: "button" }, t("applyBtn"));
    applyBtn.addEventListener("click", function () {
      clearErr();
      try {
        const newId = idInput.value.trim();
        if (!NAME_RE.test(newId)) throw new Error("Invalid hook id '" + newId + "'");
        const dup = state.doc.hooks.some(function (h, i) {
          return i !== hIdx && h.id === newId;
        });
        if (dup) throw new Error("Duplicate hook id '" + newId + "'");
        const newWhen = whenBuilder.getCondition();
        const newRun = runEditor.getRefs();
        if (!newRun.length) throw new Error("Hook requires >= 1 ref");
        hook.id = newId;
        hook.on = selectedTrigger;
        hook.when = newWhen;
        hook.run = newRun;
        state.selected = { type: "hook", id: hook.id };
        commitAndRender(t("savedPrefix") + hook.id);
      } catch (e) {
        showErr(e.message);
      }
    });

    const delBtn = el("button", { class: "btn sm danger", type: "button" }, t("deleteBtn"));
    delBtn.addEventListener("click", function () {
      state.doc.hooks.splice(hIdx, 1);
      state.selected = null;
      commitAndRender(t("deletedPrefix") + hook.id);
    });

    actions.append(applyBtn, delBtn);
    container.appendChild(actions);
  }

  function updateTitlePill() {
    document.getElementById("flow-name").textContent = state.doc.name;
  }

  function updateMarkdownPreview() {
    const pre = document.getElementById("md-preview");
    const canon = state.mdFormat === "canonical";
    const compact = state.mdFormat === "compact";
    pre.textContent = formatFlowMd(state.doc, canon, compact);
  }

  function syncSimControls() {
    const maxIters = getMaxLoopIters(state.doc.steps);
    const iterSlider = document.getElementById("sim-iter");
    iterSlider.max = String(maxIters);
    if (state.sim.iter > maxIters) state.sim.iter = maxIters;
    iterSlider.value = String(state.sim.iter);
    document.getElementById("sim-active").checked = state.simActive;
    document.getElementById("sim-iter-val").textContent =
      state.sim.iter + " / " + maxIters;
    document.getElementById("sim-diff-val").textContent =
      state.sim.diff_lines + t("simLinesUnit");
    document.getElementById("sim-files-val").textContent =
      state.sim.files_changed + t("simFilesUnit");
  }

  function postEmbeddedChange() {
    if (state.embedded && window.parent && window.parent !== window) {
      window.parent.postMessage({
        type: "agpkg-flow-studio:change",
        markdown: formatFlowMd(state.doc, false, false),
        flowName: state.doc.name
      }, "*");
    }
  }

  function commitAndRender(toastMsg) {
    syncEmbeddedIR();
    renderAll();
    postEmbeddedChange();
    if (toastMsg) showToast(toastMsg);
  }

  function renderAll() {
    applyStaticI18n();
    updateTitlePill();
    syncSimControls();
    renderTopology();
    renderInspector();
    updateMarkdownPreview();
  }

  function downloadBlob(filename, content, mime) {
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = el("a", { href: url, download: filename });
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 500);
  }

  function buildUpdatedHtml() {
    syncEmbeddedIR();
    const clone = document.documentElement.cloneNode(true);
    clone.removeAttribute("data-theme");
    clone.setAttribute("data-default-lang", state.lang);
    clone.setAttribute("data-embedded", "false");
    clone.setAttribute("lang", state.lang === "zh" ? "zh-CN" : "en");
    const cloneBody = clone.querySelector("body");
    if (cloneBody) cloneBody.classList.remove("drawer-open");
    const cloneDrawer = clone.querySelector("#edit-drawer");
    if (cloneDrawer) {
      cloneDrawer.classList.remove("open");
      cloneDrawer.setAttribute("aria-hidden", "true");
    }
    const cloneTitle = clone.querySelector("title");
    if (cloneTitle) cloneTitle.textContent = state.doc.name + " - agpkg Flow";
    const cloneIr = clone.querySelector("#" + IR_SCRIPT_ID);
    if (cloneIr) cloneIr.textContent = "\n" + safeJsonForScript(state.doc) + "\n";
    const cloneCat = clone.querySelector("#" + CATALOG_SCRIPT_ID);
    if (cloneCat) cloneCat.textContent = "\n" + safeJsonForScript(CATALOG) + "\n";
    const cloneRtCat = clone.querySelector("#" + RUNTIME_CATALOG_SCRIPT_ID);
    if (cloneRtCat) cloneRtCat.textContent = "\n" + safeJsonForScript(RUNTIME_CATALOG) + "\n";
    const cloneSvg = clone.querySelector("#topology-svg");
    if (cloneSvg) clearNode(cloneSvg);
    const cloneInsp = clone.querySelector("#inspector-body");
    if (cloneInsp) clearNode(cloneInsp);
    const cloneMd = clone.querySelector("#md-preview");
    if (cloneMd) cloneMd.textContent = "";
    const cloneToast = clone.querySelector("#toast");
    if (cloneToast) {
      cloneToast.textContent = "";
      cloneToast.classList.remove("show");
    }
    return "<!DOCTYPE html>\n" + clone.outerHTML;
  }

  /* Pointer Pan + Touch Pinch + Mouse-Wheel Zoom */
  const pointers = new Map();
  let dragStart = null;
  let pinchStart = null;
  let lastDragMoved = false;

  viewportEl.addEventListener("pointerdown", function (e) {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pointers.size === 1) {
      dragStart = {
        x: e.clientX, y: e.clientY, tx: state.view.tx, ty: state.view.ty, moved: false
      };
    } else if (pointers.size === 2) {
      const pts = Array.from(pointers.values());
      const dx = pts[0].x - pts[1].x;
      const dy = pts[0].y - pts[1].y;
      pinchStart = {
        dist: Math.hypot(dx, dy) || 1,
        scale: state.view.scale,
        cx: (pts[0].x + pts[1].x) / 2,
        cy: (pts[0].y + pts[1].y) / 2,
        tx: state.view.tx,
        ty: state.view.ty
      };
      dragStart = null;
    }
  });

  viewportEl.addEventListener("pointermove", function (e) {
    if (!pointers.has(e.pointerId)) return;
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pointers.size === 2 && pinchStart) {
      const pts = Array.from(pointers.values());
      const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1;
      const cx = (pts[0].x + pts[1].x) / 2;
      const cy = (pts[0].y + pts[1].y) / 2;
      const nextScale = Math.max(0.25, Math.min(2.5, pinchStart.scale * (dist / pinchStart.dist)));
      const ratio = nextScale / pinchStart.scale;
      state.view.scale = nextScale;
      state.view.tx = cx - (pinchStart.cx - pinchStart.tx) * ratio;
      state.view.ty = cy - (pinchStart.cy - pinchStart.ty) * ratio;
      state.view.userMoved = true;
      applyTransform();
    } else if (dragStart) {
      const dx = e.clientX - dragStart.x;
      const dy = e.clientY - dragStart.y;
      if (!dragStart.moved && Math.hypot(dx, dy) > 4) {
        dragStart.moved = true;
        viewportEl.classList.add("dragging");
      }
      if (dragStart.moved) {
        state.view.tx = dragStart.tx + dx;
        state.view.ty = dragStart.ty + dy;
        state.view.userMoved = true;
        applyTransform();
      }
    }
  });

  function endPointer(e) {
    if (dragStart && dragStart.moved) lastDragMoved = true;
    pointers.delete(e.pointerId);
    if (pointers.size < 2) pinchStart = null;
    if (pointers.size === 0) {
      dragStart = null;
      viewportEl.classList.remove("dragging");
    }
  }
  viewportEl.addEventListener("pointerup", endPointer);
  viewportEl.addEventListener("pointercancel", endPointer);

  viewportEl.addEventListener("wheel", function (e) {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.09 : (1 / 1.09);
    zoomAt(factor, e.clientX, e.clientY);
  }, { passive: false });

  viewportEl.addEventListener("click", function () {
    if (lastDragMoved) {
      lastDragMoved = false;
      return;
    }
    if (state.selected) {
      state.selected = null;
      renderAll();
    }
  });

  /* Wire Floating Pills & Drawer Controls */
  document.getElementById("btn-edit").addEventListener("click", function () {
    if (state.drawerOpen) closeDrawer();
    else openDrawer("edit");
  });

  document.getElementById("btn-close-drawer").addEventListener("click", closeDrawer);

  document.getElementById("btn-prov-mode").addEventListener("click", function () {
    state.provMode = state.provMode === "full" ? "compact" : "full";
    const btn = document.getElementById("btn-prov-mode");
    btn.setAttribute("data-mode", state.provMode);
    btn.classList.toggle("active", state.provMode === "full");
    applyStaticI18n();
    renderTopology();
  });

  document.getElementById("btn-exec-mode").addEventListener("click", function () {
    const cur = state.doc.execution_mode || "auto";
    const idx = EXEC_MODES.indexOf(cur);
    const next = EXEC_MODES[(idx + 1) % EXEC_MODES.length];
    state.doc.execution_mode = next;
    commitAndRender(t("execModeSwitched") + execModeLabel(next, false));
  });

  document.getElementById("btn-lang").addEventListener("click", function () {
    state.lang = state.lang === "zh" ? "en" : "zh";
    renderAll();
  });

  function updateThemeIcon() {
    const sun = document.getElementById("icon-sun");
    const moon = document.getElementById("icon-moon");
    if (sun && moon) {
      sun.style.display = state.theme === "dark" ? "block" : "none";
      moon.style.display = state.theme === "dark" ? "none" : "block";
    }
  }

  function applyTheme(nextTheme) {
    if (nextTheme !== "dark" && nextTheme !== "light") return false;
    state.theme = nextTheme;
    if (state.theme === "dark") {
      document.documentElement.setAttribute("data-theme", "dark");
    } else {
      document.documentElement.removeAttribute("data-theme");
    }
    updateThemeIcon();
    return true;
  }

  document.getElementById("btn-theme").addEventListener("click", function () {
    applyTheme(state.theme === "light" ? "dark" : "light");
    renderTopology();
  });

  window.addEventListener("message", function (ev) {
    if (!ev || !window.parent || ev.source !== window.parent) return;
    const msg = ev.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "agpkg-flow-studio:theme") {
      if (applyTheme(msg.theme)) {
        renderTopology();
      }
    }
  });

  document.getElementById("btn-zoom-in").addEventListener("click", function () {
    zoomAt(1.18, window.innerWidth / 2, window.innerHeight / 2);
  });
  document.getElementById("btn-zoom-out").addEventListener("click", function () {
    zoomAt(1 / 1.18, window.innerWidth / 2, window.innerHeight / 2);
  });
  document.getElementById("btn-zoom-fit").addEventListener("click", function () {
    fitToViewport(true);
  });
  document.getElementById("zoom-pct").addEventListener("click", function () {
    fitToViewport(true);
  });

  ["edit", "sim", "md"].forEach(function (t) {
    document.getElementById("tab-btn-" + t).addEventListener("click", function () {
      switchTab(t);
    });
  });

  document.getElementById("md-format-select").addEventListener("change", function (e) {
    state.mdFormat = e.target.value;
    updateMarkdownPreview();
  });

  document.getElementById("btn-copy-md").addEventListener("click", function () {
    const md = formatFlowMd(
      state.doc, state.mdFormat === "canonical", state.mdFormat === "compact"
    );
      if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(md).then(function () {
        showToast(t("copiedMd"));
      });
    } else {
      const ta = el("textarea", { style: "position:fixed;opacity:0" });
      ta.value = md;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      showToast(t("copiedMd"));
    }
  });

  document.getElementById("btn-dl-md").addEventListener("click", function () {
    const md = formatFlowMd(
      state.doc, state.mdFormat === "canonical", state.mdFormat === "compact"
    );
    downloadBlob(state.doc.name + ".flow.md", md, "text/markdown;charset=utf-8");
    showToast(t("downloadedPrefix") + state.doc.name + ".flow.md");
  });

  document.getElementById("btn-dl-html").addEventListener("click", function () {
    const htmlOut = buildUpdatedHtml();
    downloadBlob(state.doc.name + ".flow.html", htmlOut, "text/html;charset=utf-8");
    showToast(t("downloadedPrefix") + state.doc.name + ".flow.html");
  });

  document.getElementById("sim-active").addEventListener("change", function (e) {
    state.simActive = Boolean(e.target.checked);
    renderTopology();
  });

  document.getElementById("sim-diff").addEventListener("input", function (e) {
    state.sim.diff_lines = parseInt(e.target.value, 10) || 0;
    state.simActive = true;
    syncSimControls();
    renderTopology();
  });

  document.getElementById("sim-files").addEventListener("input", function (e) {
    state.sim.files_changed = parseInt(e.target.value, 10) || 0;
    state.simActive = true;
    syncSimControls();
    renderTopology();
  });

  document.getElementById("sim-iter").addEventListener("input", function (e) {
    state.sim.iter = parseInt(e.target.value, 10) || 1;
    state.simActive = true;
    syncSimControls();
    renderTopology();
  });

  document.getElementById("sim-tests-failed").addEventListener("change", function (e) {
    state.sim.tests_failed = Boolean(e.target.checked);
    state.simActive = true;
    syncSimControls();
    renderTopology();
  });

  document.getElementById("sim-nl").addEventListener("change", function (e) {
    state.sim.nl_match = Boolean(e.target.checked);
    state.simActive = true;
    syncSimControls();
    renderTopology();
  });

  window.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && state.drawerOpen) {
      closeDrawer();
    }
  });

  let resizeRaf = 0;
  window.addEventListener("resize", function () {
    cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(function () {
      if (!state.view.userMoved) fitToViewport(false);
    });
  });

  const ssrEl = document.getElementById("ssr-fallback");
  if (ssrEl) ssrEl.classList.add("ssr-hidden");

  updateThemeIcon();
  renderAll();
  fitToViewport(true);
})();
"""


def compile_flow_html(
    doc: FlowDocument,
    *,
    title: str | None = None,
    lang: str = "zh",
    embedded: bool = False,
    catalog: list[dict[str, Any]] | dict[str, Any] | None = None,
    runtime_catalog: dict[str, Any] | None = None,
    recipes_dir: Path | None = None,
    agpkg_home: Path | None = None,
    registry: list[Any] | None = None,
) -> str:
    """Compile a FlowDocument IR into a 100% self-contained interactive HTML Studio document."""
    if not isinstance(doc, FlowDocument):
        raise RecipeValidationError(
            f"compile_flow_html expected FlowDocument, got {type(doc).__name__}"
        )

    from agpkg.paths import sanitize_json_value
    from agpkg.redaction import redact_secrets

    norm_lang = _normalize_ui_lang(lang)
    html_lang_attr = "zh-CN" if norm_lang == "zh" else "en"

    ir_dict = sanitize_json_value(doc.to_ir_dict())
    ir_json_safe = _serialize_ir_json_safe(ir_dict)

    resolved_runtime_src: dict[str, Any] | None = (
        dict(runtime_catalog) if isinstance(runtime_catalog, dict) else None
    )
    if isinstance(catalog, dict):
        raw_recipes = catalog.get("recipes")
        if raw_recipes is None:
            raw_catalog = _build_recipe_catalog(
                recipes_dir=recipes_dir,
                agpkg_home=agpkg_home,
                registry=registry,
            )
        else:
            raw_catalog = list(raw_recipes) if isinstance(raw_recipes, list) else []
        if resolved_runtime_src is None:
            resolved_runtime_src = catalog
        else:
            merged_rt = dict(catalog)
            for k in ("harnesses", "models", "profiles"):
                if k in resolved_runtime_src:
                    merged_rt[k] = resolved_runtime_src[k]
            resolved_runtime_src = merged_rt
    else:
        raw_catalog = (
            _build_recipe_catalog(
                recipes_dir=recipes_dir,
                agpkg_home=agpkg_home,
                registry=registry,
            )
            if catalog is None
            else catalog
        )

    catalog_entries = sanitize_json_value(raw_catalog)
    catalog_json_safe = _serialize_ir_json_safe(catalog_entries)
    runtime_catalog_clean = _sanitize_runtime_catalog(resolved_runtime_src)
    runtime_catalog_json_safe = _serialize_ir_json_safe(runtime_catalog_clean)

    raw_title = title.strip() if title and title.strip() else f"{doc.name} — agpkg Flow"
    page_title = redact_secrets(raw_title)
    title_escaped = _escape_html(page_title)
    name_escaped = _escape_html(redact_secrets(doc.name))
    ssr_summary = redact_secrets(_render_ssr_summary(doc))

    is_zh = norm_lang == "zh"
    edit_lbl = "编辑" if is_zh else "Edit"
    prov_lbl = "完整" if is_zh else "Full"
    lang_lbl = "中文" if is_zh else "EN"
    mode_map = (
        {
            "auto": "模式: 自动",
            "cross-harness": "模式: 跨工具",
            "native-subagent": "模式: 原生子代理",
        }
        if is_zh
        else {
            "auto": "Mode: Auto",
            "cross-harness": "Mode: Cross",
            "native-subagent": "Mode: Native",
        }
    )
    mode_lbl = mode_map.get(doc.execution_mode, doc.execution_mode)
    fit_lbl = "适配" if is_zh else "Fit"
    tab_edit_lbl = "编辑" if is_zh else "Edit"
    tab_sim_lbl = "模拟" if is_zh else "Simulate"

    embedded_attr = ' data-embedded="true"' if embedded else ""
    return f"""<!DOCTYPE html>
<html lang="{html_lang_attr}" data-default-lang="{norm_lang}"{embedded_attr}>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
  <title>{title_escaped}</title>
  <style>
{_CSS_TEMPLATE}
  </style>
</head>
<body>
  <main id="canvas-viewport" class="canvas-viewport">
    {ssr_summary}
    <svg id="topology-svg" role="img" aria-label="Interactive flow diagram"></svg>
  </main>

  <div id="pill-title" class="floating-pill pill-title">
    <span class="title-dot" aria-hidden="true"></span>
    <span id="flow-name">{name_escaped}</span>
    <span class="pill-sep" aria-hidden="true"></span>
    <button id="btn-lang" class="pill-btn lang-btn" type="button"
      data-lang="{norm_lang}" title="Switch Chinese / English">
      <span id="lang-label">{lang_lbl}</span>
    </button>
  </div>

  <div id="pill-actions" class="floating-pill pill-actions">
    <button id="btn-edit" class="pill-btn" type="button" title="Toggle editor drawer">
      <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <path d="M11.5 2.5l2 2-8.2 8.2-2.6.6.6-2.6 8.2-8.2z"
          stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>
      </svg>
      <span id="btn-edit-label">{edit_lbl}</span>
    </button>
    <span class="pill-sep" aria-hidden="true"></span>
    <button id="btn-exec-mode" class="pill-btn mode-btn active" type="button"
      data-exec-mode="{_escape_html(doc.execution_mode)}" title="Cycle execution mode">
      <span id="exec-mode-label">{_escape_html(mode_lbl)}</span>
    </button>
    <span class="pill-sep" aria-hidden="true"></span>
    <button id="btn-prov-mode" class="pill-btn active" type="button"
      data-mode="full" title="Toggle full/compact provenance">
      <span id="prov-mode-label">{prov_lbl}</span>
    </button>
    <span class="pill-sep" aria-hidden="true"></span>
    <button id="btn-theme" class="pill-btn icon-only" type="button"
      aria-label="Toggle color theme" title="Toggle Light / Dark">
      <svg id="icon-moon" width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
        <path d="M13.2 9.8A5.5 5.5 0 0 1 6.2 2.8a5.5 5.5 0 1 0 7 7z"
          stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>
      </svg>
      <svg id="icon-sun" width="14" height="14" viewBox="0 0 16 16" fill="none"
        style="display:none" aria-hidden="true">
        <circle cx="8" cy="8" r="3" stroke="currentColor" stroke-width="1.4"/>
        <path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6"
          stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
        <path d="M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"
          stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
      </svg>
    </button>
  </div>

  <div id="pill-zoom" class="floating-pill pill-zoom" aria-label="Zoom controls">
    <button id="btn-zoom-out" class="pill-btn icon-only" type="button"
      title="Zoom out">&minus;</button>
    <button id="zoom-pct" class="zoom-val" type="button" title="Reset zoom">100%</button>
    <button id="btn-zoom-in" class="pill-btn icon-only" type="button" title="Zoom in">+</button>
    <span class="pill-sep" aria-hidden="true"></span>
    <button id="btn-zoom-fit" class="pill-btn" type="button"
      title="Fit to viewport">{fit_lbl}</button>
  </div>

  <aside id="edit-drawer" class="edit-drawer" aria-hidden="true" aria-label="Flow Editor">
    <div class="drawer-header">
      <div class="tab-bar" role="tablist">
        <button id="tab-btn-edit" class="tab-btn active" type="button"
          role="tab">{tab_edit_lbl}</button>
        <button id="tab-btn-sim" class="tab-btn" type="button" role="tab">{tab_sim_lbl}</button>
        <button id="tab-btn-md" class="tab-btn" type="button" role="tab">FLOW.md</button>
      </div>
      <button id="btn-close-drawer" class="pill-btn icon-only" type="button"
        aria-label="Close editor" title="Close (Esc)">&times;</button>
    </div>

    <div class="drawer-body">
      <section id="tab-panel-edit" class="tab-panel active">
        <div id="inspector-body"></div>
      </section>

      <section id="tab-panel-sim" class="tab-panel">
        <div class="sim-grid">
          <label class="toggle-row">
            <span id="sim-active-lbl">Highlight simulation on canvas</span>
            <input id="sim-active" type="checkbox">
          </label>
          <div class="sim-row">
            <div class="sim-row-head">
              <label for="sim-diff">diff_lines</label>
              <span id="sim-diff-val" class="mono">140 lines</span>
            </div>
            <input id="sim-diff" type="range" min="0" max="500" value="140">
          </div>
          <div class="sim-row">
            <div class="sim-row-head">
              <label for="sim-files">files_changed</label>
              <span id="sim-files-val" class="mono">3 files</span>
            </div>
            <input id="sim-files" type="range" min="0" max="30" value="3">
          </div>
          <div class="sim-row">
            <div class="sim-row-head">
              <label id="sim-iter-lbl" for="sim-iter">loop iter</label>
              <span id="sim-iter-val" class="mono">2 / 5</span>
            </div>
            <input id="sim-iter" type="range" min="1" max="5" value="2">
          </div>
          <label class="toggle-row">
            <span id="sim-tests-lbl">tests_failed (pytest fails)</span>
            <input id="sim-tests-failed" type="checkbox" checked>
          </label>
          <label class="toggle-row">
            <span id="sim-nl-lbl">NL / main_agent match</span>
            <input id="sim-nl" type="checkbox">
          </label>
        </div>
        <div id="sim-trace" class="sim-trace"></div>
      </section>

      <section id="tab-panel-md" class="tab-panel">
        <div class="md-toolbar">
          <label id="md-format-lbl" for="md-format-select">Ref style</label>
          <select id="md-format-select" class="btn sm">
            <option id="md-opt-raw" value="raw">Preserve source</option>
            <option id="md-opt-canonical" value="canonical">Canonical 4-level</option>
            <option id="md-opt-compact" value="compact">Compact domain</option>
          </select>
        </div>
        <pre id="md-preview" class="md-pre mono"></pre>
        <div class="btn-row">
          <button id="btn-copy-md" class="btn sm" type="button">Copy</button>
          <button id="btn-dl-md" class="btn sm" type="button">Download .flow.md</button>
          <button id="btn-dl-html" class="btn primary sm" type="button">Download .html</button>
        </div>
      </section>
    </div>
  </aside>

  <div id="toast" class="toast" role="status" aria-live="polite"></div>

  <script id="{FLOW_IR_SCRIPT_ID}" type="application/json">
{ir_json_safe}
  </script>
  <script id="{FLOW_CATALOG_SCRIPT_ID}" type="application/json">
{catalog_json_safe}
  </script>
  <script id="{FLOW_RUNTIME_CATALOG_SCRIPT_ID}" type="application/json">
{runtime_catalog_json_safe}
  </script>
  <script>
{_JS_TEMPLATE}
  </script>
</body>
</html>
"""


render_flow_html = compile_flow_html


def decompile_flow_html(html_text: str) -> FlowDocument:
    """Extract and validate a FlowDocument IR from a compiled agpkg Flow HTML document."""
    payload = _extract_ir_script_payload(html_text)
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise RecipeValidationError(
            f"Malformed JSON in <script id=\"{FLOW_IR_SCRIPT_ID}\">: {exc}"
        ) from exc
    return FlowDocument.from_ir_dict(parsed)
