"""Track A: Main-Agent Protocol Compiler for composable agpkg FLOW.md documents.

Compiles a validated `FlowDocument` into ultra-compact, token-efficient orchestration
bootloaders for each supported harness (`claude`, `agy`, `codex`, `dsh`). Each bootloader
instructs the Main Agent to follow exact step ordering, loop bounds/exit conditions,
event-driven hooks, and safety gates without polluting its own context or host global dirs.
"""

from __future__ import annotations

from typing import Literal

from agpkg.errors import RecipeValidationError
from agpkg.flow.schema import (
    VALID_HARNESSES,
    AgentStep,
    ChainStep,
    ConditionSpec,
    FlowDocument,
    FlowRef,
    FlowStep,
    GateStep,
    HookSpec,
    LoopStep,
    WorkflowStep,
)
from agpkg.redaction import redact_secrets
from agpkg.schema import HarnessName

_HARNESS_DISPATCH_HINTS: dict[HarnessName, dict[str, str]] = {
    "claude": {
        "label": "Claude Code",
        "delegate": (
            "Spawn isolated subagents (or run `agpkg run <coord> --target . --harness claude`) "
            "so specialist tool output never bloats the Main Agent context."
        ),
        "run_flag": "--harness claude",
    },
    "agy": {
        "label": "Antigravity (agy)",
        "delegate": (
            "Delegate via isolated subagent / `agpkg run <coord> --target . --harness agy` "
            "keeping `~/.gemini` untouched."
        ),
        "run_flag": "--harness agy",
    },
    "codex": {
        "label": "Codex CLI",
        "delegate": (
            "Delegate via isolated `agpkg run <coord> --target . --harness codex` "
            "keeping `~/.codex` untouched."
        ),
        "run_flag": "--harness codex",
    },
    "dsh": {
        "label": "DeepSeek Shell (dsh)",
        "delegate": (
            "Delegate via isolated `agpkg run <coord> --target . --harness dsh` "
            "keeping `~/.dsh` untouched."
        ),
        "run_flag": "--harness dsh",
    },
    "opencode": {
        "label": "OpenCode",
        "delegate": (
            "Delegate via isolated `agpkg run <coord> --target . --harness opencode` "
            "keeping `~/.config/opencode` untouched."
        ),
        "run_flag": "--harness opencode",
    },
    "cursor": {
        "label": "Cursor Agent",
        "delegate": (
            "Delegate via isolated `agpkg run <coord> --target . --harness cursor` "
            "keeping `~/.cursor` untouched."
        ),
        "run_flag": "--harness cursor",
    },
}


def _format_ref_invocation(ref: FlowRef, run_flag: str) -> str:
    """Render concise invocation instruction for a single FlowRef."""
    if ref.primitive == "tool":
        if ref.gate_op == "freeze":
            targets = ", ".join(ref.gate_args) if ref.gate_args else "protected globs"
            return f"`{ref.canonical}` (lock SHA-256 freeze manifest on {targets})"
        if ref.gate_op == "verify":
            extra = f" ({', '.join(ref.gate_args)})" if ref.gate_args else ""
            return f"`{ref.canonical}` (independent verify{extra}; rollback on fail)"
        if ref.gate_op == "checkpoint":
            label = f" {ref.gate_args[0]}" if ref.gate_args else ""
            return f"`{ref.canonical}` (git checkpoint commit{label})"
        return f"`{ref.canonical}` (rollback to prior checkpoint)"
    if ref.is_nested_flow and ref.nested_flow_path is not None:
        return (
            f"`{ref.canonical}` -> `agpkg flow run {ref.nested_flow_path} "
            f"--target . {run_flag}`"
        )
    coord = ref.coord_with_role or ref.target
    return f"`{ref.canonical}` -> `agpkg run {coord} --target . {run_flag}`"


def _format_condition_compact(cond: ConditionSpec) -> str:
    parts: list[str] = []
    if cond.deterministic_exprs:
        parts.append("det[" + "; ".join(cond.deterministic_exprs) + "]")
    if cond.nl_clauses:
        parts.append("nl[" + "; ".join(cond.nl_clauses) + "]")
    if cond.combinator != "single" and len(cond.deterministic_exprs) + len(cond.nl_clauses) > 1:
        joiner = f" {cond.combinator.upper()} "
        return f"`{cond.raw}` ({joiner.join(parts)})"
    return f"`{cond.raw}`"


def _render_steps(
    steps: list[FlowStep],
    *,
    run_flag: str,
    indent: int = 0,
    numbered: bool = True,
) -> list[str]:
    lines: list[str] = []
    pad = " " * indent
    for idx, step in enumerate(steps, start=1):
        marker = f"{idx}." if numbered else "-"
        when_note = f" [if {_format_condition_compact(step.when)}]" if step.when else ""
        if isinstance(step, LoopStep):
            lines.append(
                f"{pad}{marker} **{step.id}** `[tool] loop` "
                f"(max={step.max_iters}, until={_format_condition_compact(step.until)})"
                f"{when_note}:"
            )
            lines.extend(
                _render_steps(step.steps, run_flag=run_flag, indent=indent + 3, numbered=False)
            )
        elif isinstance(step, ChainStep):
            chain_str = " -> ".join(f"`{r.canonical}`" for r in step.refs)
            lines.append(
                f"{pad}{marker} **{step.id}** chain (shared worktree): {chain_str}{when_note}"
            )
            for ref in step.refs:
                lines.append(f"{pad}   - {_format_ref_invocation(ref, run_flag)}")
        elif isinstance(step, (AgentStep, WorkflowStep, GateStep)):
            lines.append(
                f"{pad}{marker} **{step.id}** {_format_ref_invocation(step.ref, run_flag)}"
                f"{when_note}"
            )
    return lines


def _render_hooks(hooks: list[HookSpec], *, run_flag: str) -> list[str]:
    lines: list[str] = []
    for hook in hooks:
        chain_str = " -> ".join(f"`{r.canonical}`" for r in hook.run)
        lines.append(
            f"- **{hook.id}** `[tool] hook` on=`{hook.on}` "
            f"when={_format_condition_compact(hook.when)} => {chain_str}"
        )
        for ref in hook.run:
            lines.append(f"  - {_format_ref_invocation(ref, run_flag)}")
    return lines


def _compile_single_harness(doc: FlowDocument, harness: HarnessName) -> str:
    hint = _HARNESS_DISPATCH_HINTS[harness]
    run_flag = hint["run_flag"]

    all_refs = doc.all_refs()
    provenance_coords: list[str] = []
    seen_coords: set[str] = set()
    for ref in all_refs:
        if ref.primitive in ("agent", "workflow") and not ref.is_nested_flow:
            key = ref.canonical
            if key not in seen_coords:
                seen_coords.add(key)
                provenance_coords.append(key)

    lines: list[str] = [
        f"# AGPKG FLOW PROTOCOL ({hint['label']}): `{doc.name}`",
        f"- provenance: `{doc.provenance}` | schema: `agpkg_flow={doc.agpkg_flow}` | "
        f"harness: `{harness}`",
    ]
    if doc.description:
        compact_desc = " ".join(
            part.strip() for part in doc.description.splitlines() if part.strip()
        )
        lines.append(f"- goal: {compact_desc}")

    lines.extend(
        [
            "",
            "## Isolation Rules (Non-Negotiable)",
            f"- {hint['delegate']}",
            "- NEVER touch host global dirs (`~/.claude`, `~/.codex`, `~/.dsh`, `~/.gemini`, "
            "`~/.agpkg`) or edit the source repo outside the isolated git-worktree.",
            "- Preserve full 4-level provenance coordinates (`kind::source::name::branch[@role]`) "
            "on every invocation; checkpoint after each step and rollback on failed "
            "`[tool] gate::verify`.",
            "",
            "## Steps",
        ]
    )
    lines.extend(_render_steps(doc.steps, run_flag=run_flag, indent=0, numbered=True))

    if doc.hooks:
        lines.extend(["", "## Hooks (Event Triggers)"])
        lines.extend(_render_hooks(doc.hooks, run_flag=run_flag))

    if provenance_coords:
        lines.extend(["", "## Provenance Roster"])
        lines.append("- " + ", ".join(f"`{c}`" for c in provenance_coords))

    return redact_secrets("\n".join(lines).rstrip() + "\n")


def compile_flow_for_harness(
    doc: FlowDocument,
    *,
    harness: HarnessName | Literal["all"] = "all",
) -> dict[str, str]:
    """Compile a FlowDocument into compact Main-Agent orchestration protocol(s).

    Args:
        doc: Validated FlowDocument IR.
        harness: Target harness name (`claude`, `agy`, `codex`, `dsh`) or `"all"`.

    Returns:
        Mapping from harness name to compiled Markdown protocol string.
    """
    normalized = harness.strip().lower() if isinstance(harness, str) else str(harness)
    if normalized == "all":
        targets: list[HarnessName] = [h for h in doc.harnesses if h in VALID_HARNESSES]
        if not targets:
            targets = list(VALID_HARNESSES)
    elif normalized in VALID_HARNESSES:
        targets = [normalized]  # type: ignore[list-item]
    else:
        allowed = ", ".join((*VALID_HARNESSES, "all"))
        raise RecipeValidationError(
            f"Unsupported flow compiler harness {harness!r}; expected one of: {allowed}"
        )

    return {target: _compile_single_harness(doc, target) for target in targets}
