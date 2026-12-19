"""Compact FLOW.md parser, canonical Markdown formatter, and nested flow cycle detector."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agpkg.errors import RecipeValidationError
from agpkg.flow.schema import (
    FLOW_SCHEMA_VERSION,
    VALID_HARNESSES,
    VALID_HOOK_TRIGGERS,
    AgentStep,
    ChainStep,
    ConditionSpec,
    FlowDocument,
    FlowRef,
    FlowStep,
    GateStep,
    HookSpec,
    HookTrigger,
    LoopStep,
    WorkflowStep,
    parse_condition,
    parse_flow_ref,
    resolve_flow_ref,
)
from agpkg.lineage import RegistryEntry, list_registry
from agpkg.schema import HarnessName

_FRONTMATTER_ALLOWED_KEYS = frozenset(
    {"agpkg_flow", "name", "provenance", "description", "harnesses"}
)
_NUMBERED_ITEM_RE = re.compile(r"^(\d+)\.\s+(.*)$")
_BULLET_ITEM_RE = re.compile(r"^[-*]\s+(.*)$")
_EXPLICIT_ID_RE = re.compile(r"^\*\*([a-z0-9][a-z0-9_-]{0,63})\*\*\s*:\s*(.*)$")
_HOOK_PREFIX_RE = re.compile(
    r"^\*\*([a-z0-9][a-z0-9_-]{0,63})\*\*\s+"
    r"(?:`\[tool\]\s+hook`|\[tool\]\s+hook)\s*\(",
    re.IGNORECASE,
)
_LOOP_TOKEN_PAT = r"\[tool\]\s+(?:loop|while)"
_LOOP_HEAD_RE = re.compile(
    rf"^(?:`{_LOOP_TOKEN_PAT}`|{_LOOP_TOKEN_PAT})\s*\(",
    re.IGNORECASE,
)
_LOOP_TUPLE_HEAD_RE = re.compile(
    rf"^\(\s*(?:`{_LOOP_TOKEN_PAT}`|{_LOOP_TOKEN_PAT})\s*,",
    re.IGNORECASE,
)
_LOOP_TUPLE_KEYWORDS = frozenset({"[tool] loop", "[tool] while"})


def _format_code_span(text: str) -> str:
    """Wrap text in a CommonMark-safe code span (using extra backticks if text contains '`')."""
    if "`" not in text:
        return f"`{text}`"
    ticks = "``"
    while ticks in text:
        ticks += "`"
    if text.startswith(("`", " ")) or text.endswith(("`", " ")):
        return f"{ticks} {text} {ticks}"
    return f"{ticks}{text}{ticks}"


def _read_code_span(text: str, start: int) -> tuple[str, int]:
    """Read a backtick code span starting at text[start] == '`', returning (content, next_pos)."""
    n = len(text)
    tick_end = start
    while tick_end < n and text[tick_end] == "`":
        tick_end += 1
    tick_len = tick_end - start
    ticks = "`" * tick_len

    i = tick_end
    while i < n:
        if text[i] == "`":
            run_end = i
            while run_end < n and text[run_end] == "`":
                run_end += 1
            if run_end - i == tick_len:
                inner = text[tick_end:i]
                if (
                    len(inner) >= 2
                    and inner.startswith(" ")
                    and inner.endswith(" ")
                    and inner.strip()
                ):
                    inner = inner[1:-1]
                return inner, run_end
            i = run_end
        else:
            i += 1
    raise RecipeValidationError(f"Unclosed code span starting with {ticks!r} in {text!r}")


def _unwrap_code_span(raw: str) -> str:
    """Return inner content if raw is a single complete backtick span; else raw.strip()."""
    cleaned = raw.strip()
    if cleaned.startswith("`"):
        content, end_pos = _read_code_span(cleaned, 0)
        if end_pos == len(cleaned):
            return content
    return cleaned


def _find_matching_paren(text: str, open_idx: int) -> int:
    """Find matching ')' for text[open_idx] == '(', skipping code spans and nested parens."""
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "`":
            _, i = _read_code_span(text, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise RecipeValidationError(f"Unclosed '(' in {text!r}")


def _split_top_level(text: str, delimiter: str) -> list[str]:
    """Split text on delimiter outside backtick spans and parentheses."""
    parts: list[str] = []
    depth = 0
    i = 0
    start = 0
    n = len(text)
    dlen = len(delimiter)
    while i < n:
        ch = text[i]
        if ch == "`":
            _, i = _read_code_span(text, i)
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and text[i : i + dlen] == delimiter:
            parts.append(text[start:i])
            i += dlen
            start = i
            continue
        i += 1
    parts.append(text[start:])
    return parts


_YAML_ESCAPE_RE = re.compile(r'\\([nt"\\])')
_YAML_ESCAPE_MAP = {"n": "\n", "t": "\t", '"': '"', "\\": "\\"}


def _parse_yaml_scalar(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        inner = cleaned[1:-1]
        return _YAML_ESCAPE_RE.sub(lambda m: _YAML_ESCAPE_MAP[m.group(1)], inner)
    if len(cleaned) >= 2 and cleaned[0] == "'" and cleaned[-1] == "'":
        return cleaned[1:-1].replace("''", "'")
    return cleaned


def _parse_frontmatter(lines: list[str]) -> tuple[dict[str, Any], int]:
    """Parse optional YAML frontmatter at top of FLOW.md. Returns (data, next_line_idx)."""
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines) or lines[idx].strip() != "---":
        return {}, 0

    end_idx = -1
    for j in range(idx + 1, len(lines)):
        if lines[j].strip() == "---":
            end_idx = j
            break
    if end_idx == -1:
        raise RecipeValidationError("Unterminated YAML frontmatter (missing closing '---')")

    meta: dict[str, Any] = {}
    i = idx + 1
    while i < end_idx:
        raw_line = lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if ":" not in stripped:
            raise RecipeValidationError(
                f"Malformed YAML frontmatter line {i + 1}: {raw_line!r}"
            )
        key, val_part = stripped.split(":", 1)
        key = key.strip()
        val_str = val_part.strip()
        if key not in _FRONTMATTER_ALLOWED_KEYS:
            allowed = ", ".join(sorted(_FRONTMATTER_ALLOWED_KEYS))
            raise RecipeValidationError(
                f"Unknown frontmatter key {key!r} at line {i + 1} (allowed: {allowed})"
            )

        if key == "agpkg_flow":
            try:
                meta[key] = int(val_str)
            except ValueError as exc:
                raise RecipeValidationError(
                    f"Frontmatter 'agpkg_flow' must be an integer at line {i + 1} (got {val_str!r})"
                ) from exc
            i += 1
            continue

        if key == "harnesses":
            if val_str:
                if not (val_str.startswith("[") and val_str.endswith("]")):
                    raise RecipeValidationError(
                        f"Frontmatter 'harnesses' must be a YAML list at line {i + 1}"
                    )
                inner = val_str[1:-1].strip()
                items = (
                    [_parse_yaml_scalar(p) for p in inner.split(",") if p.strip()]
                    if inner
                    else []
                )
                meta[key] = items
                i += 1
                continue
            # Block list
            block_items: list[str] = []
            i += 1
            while i < end_idx:
                sub = lines[i].strip()
                if not sub or sub.startswith("#"):
                    i += 1
                    continue
                if sub.startswith("- "):
                    block_items.append(_parse_yaml_scalar(sub[2:]))
                    i += 1
                else:
                    break
            meta[key] = block_items
            continue

        meta[key] = _parse_yaml_scalar(val_str)
        i += 1

    return meta, end_idx + 1


def _extract_kv(segment: str) -> tuple[str, str]:
    """Extract (key, value) from a param segment like `on: `after_loop_iter`` or `` `on: x` ``."""
    cleaned = segment.strip()
    if cleaned.startswith("`"):
        content, end_pos = _read_code_span(cleaned, 0)
        if end_pos == len(cleaned):
            cleaned = content.strip()

    # Find first ':' or '=' outside backticks
    sep_idx = -1
    for i, ch in enumerate(cleaned):
        if ch == "`":
            break
        if ch in (":", "="):
            sep_idx = i
            break
    if sep_idx == -1:
        raise RecipeValidationError(
            f"Expected 'key: value' or 'key=value' parameter, got {segment!r}"
        )
    key = cleaned[:sep_idx].strip().lower()
    raw_val = cleaned[sep_idx + 1 :].strip()
    val = _unwrap_code_span(raw_val)
    return key, val


def _extract_trailing_when(text: str) -> tuple[str, ConditionSpec | None]:
    """Split an optional trailing `(when: ...)` clause from a step expression."""
    cleaned = text.strip()
    if not cleaned.endswith(")"):
        return cleaned, None

    # Find all top-level '(' positions (outside backticks) and pick the one whose matching ')'
    # lands at len(cleaned) - 1.
    i = 0
    n = len(cleaned)
    candidate_open: int | None = None
    while i < n:
        ch = cleaned[i]
        if ch == "`":
            _, i = _read_code_span(cleaned, i)
            continue
        if ch == "(":
            close_idx = _find_matching_paren(cleaned, i)
            if close_idx == n - 1:
                candidate_open = i
                break
            i = close_idx + 1
            continue
        i += 1

    if candidate_open is None:
        return cleaned, None

    # Trailing '(when: ...)' must be separated from the preceding ref by whitespace.
    if candidate_open == 0 or not cleaned[candidate_open - 1].isspace():
        return cleaned, None

    inner = cleaned[candidate_open + 1 : -1].strip()
    key_check = _unwrap_code_span(inner) if inner.startswith("`") and inner.endswith("`") else inner
    if not re.match(r"^when\s*[:=]", key_check, re.IGNORECASE):
        return cleaned, None

    _, cond_raw = _extract_kv(inner)
    cond = parse_condition(cond_raw)
    body = cleaned[:candidate_open].strip()
    return body, cond


def _parse_refs_chain(
    expr: str,
    *,
    resolve_recipes: bool,
    registry: list[RegistryEntry] | None,
) -> list[FlowRef]:
    parts = _split_top_level(expr.strip(), "->")
    refs: list[FlowRef] = []
    for part in parts:
        token = _unwrap_code_span(part.strip())
        if not token:
            raise RecipeValidationError(f"Empty ref in chain expression {expr!r}")
        ref = parse_flow_ref(token)
        if resolve_recipes:
            ref = resolve_flow_ref(ref, registry=registry)
        refs.append(ref)
    if not refs:
        raise RecipeValidationError(f"No FlowRef found in {expr!r}")
    return refs


def _parse_loop_header(text: str, line_no: int) -> tuple[int, ConditionSpec, ConditionSpec | None]:
    """Parse loop header into (max_iters, until_cond, optional_when_cond)."""
    cleaned = text.strip()
    if cleaned.endswith(":"):
        cleaned = cleaned[:-1].strip()

    # Handle optional trailing `(when: ...)` outside loop parens
    cleaned, outer_when = _extract_trailing_when(cleaned)
    if cleaned.endswith(":"):
        cleaned = cleaned[:-1].strip()

    open_idx = cleaned.find("(")
    if open_idx == -1:
        raise RecipeValidationError(f"Malformed loop header at line {line_no}: {text!r}")
    close_idx = _find_matching_paren(cleaned, open_idx)
    if close_idx != len(cleaned) - 1:
        raise RecipeValidationError(
            f"Unexpected trailing text after loop header at line {line_no}: {text!r}"
        )

    inner = cleaned[open_idx + 1 : close_idx].strip()
    segments = [s.strip() for s in _split_top_level(inner, ",") if s.strip()]

    max_iters: int | None = None
    until_cond: ConditionSpec | None = None
    inner_when: ConditionSpec | None = None

    for idx, seg in enumerate(segments):
        unwrapped = _unwrap_code_span(seg).lower()
        if idx == 0 and unwrapped in _LOOP_TUPLE_KEYWORDS:
            continue
        key, val = _extract_kv(seg)
        if key in ("max", "max_iters"):
            try:
                max_iters = int(val)
            except ValueError as exc:
                raise RecipeValidationError(
                    f"Loop 'max' must be an integer at line {line_no} (got {val!r})"
                ) from exc
        elif key == "until":
            until_cond = parse_condition(val)
        elif key == "when":
            inner_when = parse_condition(val)
        else:
            raise RecipeValidationError(
                f"Unknown loop parameter {key!r} at line {line_no} "
                "(allowed: max, max_iters, until, when)"
            )

    if max_iters is None:
        raise RecipeValidationError(f"Loop header at line {line_no} is missing 'max=N'")
    if until_cond is None:
        raise RecipeValidationError(f"Loop header at line {line_no} is missing 'until: ...'")
    if inner_when is not None and outer_when is not None:
        raise RecipeValidationError(f"Duplicate 'when' clause on loop at line {line_no}")

    return max_iters, until_cond, inner_when or outer_when


def _is_loop_header(text: str) -> bool:
    stripped = text.strip()
    return bool(_LOOP_HEAD_RE.match(stripped) or _LOOP_TUPLE_HEAD_RE.match(stripped))


def _line_indent(line: str) -> int:
    expanded = line.expandtabs(2)
    return len(expanded) - len(expanded.lstrip(" "))


def _parse_step_block(
    indexed_lines: list[tuple[int, str]],
    start: int,
    *,
    parent_indent: int,
    id_prefix: str,
    allow_bullets: bool,
    resolve_recipes: bool,
    registry: list[RegistryEntry] | None,
) -> tuple[list[FlowStep], int]:
    steps: list[FlowStep] = []
    i = start
    block_indent: int | None = None

    while i < len(indexed_lines):
        line_no, raw_line = indexed_lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("<!--"):
            i += 1
            continue

        indent = _line_indent(raw_line)
        if indent <= parent_indent:
            break

        if block_indent is None:
            block_indent = indent
        elif indent < block_indent:
            break
        elif indent > block_indent:
            raise RecipeValidationError(
                f"Unexpected indentation at line {line_no}: {raw_line!r}"
            )

        num_match = _NUMBERED_ITEM_RE.match(stripped)
        bul_match = _BULLET_ITEM_RE.match(stripped) if allow_bullets else None

        if num_match:
            content = num_match.group(2).strip()
        elif bul_match:
            content = bul_match.group(1).strip()
        else:
            expected = "bullet ('- ') or numbered ('1. ')" if allow_bullets else "numbered ('1. ')"
            raise RecipeValidationError(
                f"Invalid step syntax at line {line_no}: expected {expected} item, got {stripped!r}"
            )

        step_num = len(steps) + 1
        default_id = f"{id_prefix}-{step_num}"
        step_id = default_id

        id_match = _EXPLICIT_ID_RE.match(content)
        if id_match:
            step_id = id_match.group(1)
            content = id_match.group(2).strip()

        if _is_loop_header(content):
            max_iters, until_cond, when_cond = _parse_loop_header(content, line_no)
            child_steps, next_i = _parse_step_block(
                indexed_lines,
                i + 1,
                parent_indent=indent,
                id_prefix=step_id,
                allow_bullets=True,
                resolve_recipes=resolve_recipes,
                registry=registry,
            )
            if not child_steps:
                raise RecipeValidationError(
                    f"Loop at line {line_no} must contain at least one indented child step"
                )
            try:
                steps.append(
                    LoopStep(
                        id=step_id,
                        max_iters=max_iters,
                        until=until_cond,
                        steps=child_steps,
                        when=when_cond,
                    )
                )
            except ValidationError as exc:
                raise RecipeValidationError(f"Invalid loop at line {line_no}: {exc}") from exc
            i = next_i
            continue

        ref_expr, when_cond = _extract_trailing_when(content)
        if not ref_expr:
            raise RecipeValidationError(f"Missing step reference at line {line_no}: {stripped!r}")
        refs = _parse_refs_chain(ref_expr, resolve_recipes=resolve_recipes, registry=registry)

        try:
            if len(refs) == 1:
                ref = refs[0]
                if ref.primitive == "agent":
                    steps.append(AgentStep(id=step_id, ref=ref, when=when_cond))
                elif ref.primitive == "workflow":
                    steps.append(WorkflowStep(id=step_id, ref=ref, when=when_cond))
                elif ref.primitive == "tool" and ref.tool_kind == "gate":
                    steps.append(GateStep(id=step_id, ref=ref, when=when_cond))
                else:
                    raise RecipeValidationError(
                        f"Unsupported tool ref {ref.canonical!r} as standalone step at line "
                        f"{line_no}"
                    )
            else:
                steps.append(ChainStep(id=step_id, refs=refs, when=when_cond))
        except ValidationError as exc:
            raise RecipeValidationError(f"Invalid step at line {line_no}: {exc}") from exc

        i += 1

    return steps, i


def _parse_hook_line(
    line_no: int,
    raw_line: str,
    *,
    resolve_recipes: bool,
    registry: list[RegistryEntry] | None,
) -> HookSpec:
    stripped = raw_line.strip()
    bul_match = _BULLET_ITEM_RE.match(stripped)
    if not bul_match:
        raise RecipeValidationError(
            f"Invalid hook item at line {line_no}: expected '- **id** (...): run ...'"
        )
    content = bul_match.group(1).strip()

    head_match = _HOOK_PREFIX_RE.match(content)
    if not head_match:
        raise RecipeValidationError(
            f"Invalid hook header at line {line_no}: expected '**<id>** (on: ..., when: ...): ...'"
        )
    hook_id = head_match.group(1)
    open_idx = head_match.end() - 1
    close_idx = _find_matching_paren(content, open_idx)
    params_raw = content[open_idx + 1 : close_idx].strip()
    rest = content[close_idx + 1 :].strip()

    if not rest.startswith(":"):
        raise RecipeValidationError(
            f"Expected ':' after hook parameters at line {line_no}: {raw_line!r}"
        )
    action = rest[1:].strip()
    if re.match(r"^run\s+", action, re.IGNORECASE):
        action = re.sub(r"^run\s+", "", action, count=1, flags=re.IGNORECASE).strip()
    if not action:
        raise RecipeValidationError(f"Hook {hook_id!r} at line {line_no} has empty run target")

    on_raw: str | None = None
    when_raw: str | None = None
    for seg in _split_top_level(params_raw, ","):
        if not seg.strip():
            continue
        key, val = _extract_kv(seg)
        if key == "on":
            on_raw = val
        elif key == "when":
            when_raw = val
        else:
            raise RecipeValidationError(
                f"Unknown hook parameter {key!r} at line {line_no} (allowed: on, when)"
            )

    if on_raw is None:
        raise RecipeValidationError(f"Hook {hook_id!r} at line {line_no} is missing 'on: ...'")
    if on_raw not in VALID_HOOK_TRIGGERS:
        allowed = ", ".join(sorted(VALID_HOOK_TRIGGERS))
        raise RecipeValidationError(
            f"Invalid hook trigger {on_raw!r} at line {line_no} (allowed: {allowed})"
        )
    if when_raw is None:
        raise RecipeValidationError(f"Hook {hook_id!r} at line {line_no} is missing 'when: ...'")

    on_val: HookTrigger = on_raw  # type: ignore[assignment]
    when_cond = parse_condition(when_raw)
    run_refs = _parse_refs_chain(action, resolve_recipes=resolve_recipes, registry=registry)

    try:
        return HookSpec(id=hook_id, on=on_val, when=when_cond, run=run_refs)
    except ValidationError as exc:
        raise RecipeValidationError(f"Invalid hook {hook_id!r} at line {line_no}: {exc}") from exc


def parse_flow_md(
    text: str,
    *,
    resolve_recipes: bool = True,
    agpkg_home: Path | None = None,
    recipes_dir: Path | None = None,
    registry: list[RegistryEntry] | None = None,
) -> FlowDocument:
    """Parse a compact FLOW.md document into a validated FlowDocument IR."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    frontmatter, body_start = _parse_frontmatter(lines)

    title: str | None = None
    blockquote_lines: list[str] = []
    flow_lines: list[tuple[int, str]] = []
    hook_lines: list[tuple[int, str]] = []

    section: str = "header"
    seen_flow_section = False

    for idx in range(body_start, len(lines)):
        line_no = idx + 1
        line = lines[idx]
        stripped = line.strip()

        if stripped.startswith("## "):
            heading = stripped[3:].strip().lower()
            if heading == "flow":
                section = "flow"
                seen_flow_section = True
                continue
            if heading == "hooks":
                section = "hooks"
                continue
            raise RecipeValidationError(
                f"Unknown section '## {stripped[3:].strip()}' at line {line_no} "
                "(expected '## Flow' or '## Hooks')"
            )

        if section == "header":
            if not stripped or stripped.startswith("<!--"):
                continue
            if stripped.startswith("# ") and title is None:
                title = stripped[2:].strip()
                continue
            if stripped.startswith(">"):
                bq = stripped[1:]
                if bq.startswith(" "):
                    bq = bq[1:]
                blockquote_lines.append(bq)
                continue
            raise RecipeValidationError(
                f"Unexpected content before '## Flow' at line {line_no}: {line!r}"
            )
        elif section == "flow":
            flow_lines.append((line_no, line))
        elif section == "hooks":
            hook_lines.append((line_no, line))

    if not seen_flow_section:
        raise RecipeValidationError("FLOW.md is missing required '## Flow' section")

    resolved_registry = registry
    if resolve_recipes and resolved_registry is None:
        resolved_registry = list_registry(recipes_dir=recipes_dir, agpkg_home=agpkg_home)

    steps, next_idx = _parse_step_block(
        flow_lines,
        0,
        parent_indent=-1,
        id_prefix="step",
        allow_bullets=False,
        resolve_recipes=resolve_recipes,
        registry=resolved_registry,
    )
    for rem_idx in range(next_idx, len(flow_lines)):
        rem_line_no, rem_line = flow_lines[rem_idx]
        if rem_line.strip() and not rem_line.strip().startswith("<!--"):
            raise RecipeValidationError(
                f"Unexpected trailing content in '## Flow' at line {rem_line_no}: {rem_line!r}"
            )

    if not steps:
        raise RecipeValidationError("'## Flow' section must declare at least one step")

    hooks: list[HookSpec] = []
    for line_no, line in hook_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("<!--"):
            continue
        hooks.append(
            _parse_hook_line(
                line_no,
                line,
                resolve_recipes=resolve_recipes,
                registry=resolved_registry,
            )
        )

    name = frontmatter.get("name") or title or ""
    if not name:
        raise RecipeValidationError(
            "FLOW.md must declare 'name' in frontmatter or a '# <name>' heading"
        )

    description = (
        "\n".join(blockquote_lines) if blockquote_lines else frontmatter.get("description", "")
    )
    provenance = frontmatter.get("provenance", "")
    agpkg_flow = frontmatter.get("agpkg_flow", FLOW_SCHEMA_VERSION)
    harnesses_raw = frontmatter.get("harnesses", list(VALID_HARNESSES))
    harnesses: list[HarnessName] = harnesses_raw  # validated by Pydantic

    try:
        return FlowDocument(
            agpkg_flow=agpkg_flow,
            name=name,
            description=description,
            provenance=provenance,
            harnesses=harnesses,
            steps=steps,
            hooks=hooks,
        )
    except ValidationError as exc:
        raise RecipeValidationError(f"FlowDocument validation failed:\n{exc}") from exc


def load_flow_md(
    path: str | Path,
    *,
    resolve_recipes: bool = True,
    agpkg_home: Path | None = None,
    recipes_dir: Path | None = None,
    registry: list[RegistryEntry] | None = None,
) -> FlowDocument:
    """Read and parse a .flow.md file from disk."""
    flow_path = Path(path)
    if flow_path.is_symlink():
        raise RecipeValidationError(f"Flow symlink is disallowed for security: {flow_path}")
    if not flow_path.is_file():
        raise RecipeValidationError(f"Flow file not found: {flow_path}")
    try:
        text = flow_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RecipeValidationError(f"Failed to read flow file {flow_path}: {exc}") from exc
    return parse_flow_md(
        text,
        resolve_recipes=resolve_recipes,
        agpkg_home=agpkg_home,
        recipes_dir=recipes_dir,
        registry=registry,
    )


def _format_ref(ref: FlowRef, *, canonical_refs: bool, compact_refs: bool = False) -> str:
    if canonical_refs:
        text = ref.canonical
    elif compact_refs:
        text = ref.compact
    else:
        text = ref.raw
    return _format_code_span(text)


def _format_step_lines(
    steps: list[FlowStep],
    *,
    indent: int,
    numbered: bool,
    id_prefix: str,
    canonical_refs: bool,
    compact_refs: bool = False,
) -> list[str]:
    out: list[str] = []
    pad = " " * indent
    for idx, step in enumerate(steps, start=1):
        marker = f"{idx}." if numbered else "-"
        default_id = f"{id_prefix}-{idx}"
        id_tag = "" if step.id == default_id else f"**{step.id}**: "

        if isinstance(step, LoopStep):
            params = [
                f"max={step.max_iters}",
                f"until: {_format_code_span(step.until.raw)}",
            ]
            if step.when is not None:
                params.append(f"when: {_format_code_span(step.when.raw)}")
            out.append(f"{pad}{marker} {id_tag}`[tool] loop` ({', '.join(params)}):")
            out.extend(
                _format_step_lines(
                    step.steps,
                    indent=indent + 3,
                    numbered=False,
                    id_prefix=step.id,
                    canonical_refs=canonical_refs,
                    compact_refs=compact_refs,
                )
            )
            continue

        if isinstance(step, ChainStep):
            body = " -> ".join(
                _format_ref(r, canonical_refs=canonical_refs, compact_refs=compact_refs)
                for r in step.refs
            )
        else:
            body = _format_ref(
                step.ref,
                canonical_refs=canonical_refs,
                compact_refs=compact_refs,
            )

        when_suffix = (
            f" (when: {_format_code_span(step.when.raw)})" if step.when is not None else ""
        )
        out.append(f"{pad}{marker} {id_tag}{body}{when_suffix}")
    return out


def format_flow_md(
    doc: FlowDocument,
    *,
    canonical_refs: bool = False,
    compact_refs: bool = False,
) -> str:
    """Render a FlowDocument IR to canonical, token-efficient FLOW.md Markdown."""
    if canonical_refs and compact_refs:
        raise RecipeValidationError("Cannot specify both canonical_refs=True and compact_refs=True")
    harnesses_str = ", ".join(doc.harnesses)
    lines: list[str] = [
        "---",
        f"agpkg_flow: {doc.agpkg_flow}",
        f"name: {doc.name}",
        f"provenance: {doc.provenance}",
        f"harnesses: [{harnesses_str}]",
        "---",
        "",
        f"# {doc.name}",
    ]

    if doc.description:
        lines.append("")
        for desc_line in doc.description.split("\n"):
            lines.append(f"> {desc_line}" if desc_line else ">")

    lines.extend(["", "## Flow"])
    lines.extend(
        _format_step_lines(
            doc.steps,
            indent=0,
            numbered=True,
            id_prefix="step",
            canonical_refs=canonical_refs,
            compact_refs=compact_refs,
        )
    )

    if doc.hooks:
        lines.extend(["", "## Hooks"])
        for hook in doc.hooks:
            run_expr = " -> ".join(
                _format_ref(r, canonical_refs=canonical_refs, compact_refs=compact_refs)
                for r in hook.run
            )
            lines.append(
                f"- **{hook.id}** `[tool] hook` "
                f"(on: {_format_code_span(hook.on)}, when: {_format_code_span(hook.when.raw)}): "
                f"run {run_expr}"
            )

    return "\n".join(lines).rstrip() + "\n"


def detect_flow_cycles(
    entry_flow_path: str | Path,
    *,
    max_depth: int = 5,
    base_root: Path | None = None,
    resolve_recipes: bool = False,
    agpkg_home: Path | None = None,
    recipes_dir: Path | None = None,
    entry_doc: FlowDocument | None = None,
) -> list[Path]:
    """Validate nested .flow.md references for cycles, max depth, symlinks, and path escapes.

    Returns the ordered list of resolved .flow.md paths reachable from entry_flow_path.
    """
    entry_raw = Path(entry_flow_path)
    if entry_raw.is_symlink():
        raise RecipeValidationError(
            f"Nested flow symlink is disallowed for security: {entry_raw}"
        )
    if not entry_raw.is_file():
        raise RecipeValidationError(f"Flow file not found: {entry_raw}")

    entry_resolved = entry_raw.resolve()
    effective_root = (base_root.resolve() if base_root is not None else entry_resolved.parent)
    if not entry_resolved.is_relative_to(effective_root):
        raise RecipeValidationError(
            f"Flow path {entry_resolved} escapes allowed root {effective_root}"
        )

    visited: list[Path] = []
    visited_set: set[Path] = set()
    shared_registry = (
        list_registry(recipes_dir=recipes_dir, agpkg_home=agpkg_home)
        if resolve_recipes
        else None
    )

    def _dfs(current_path: Path, stack: list[Path], depth: int) -> None:
        if depth > max_depth:
            chain = " -> ".join(p.name for p in (*stack, current_path))
            raise RecipeValidationError(
                f"Nested workflow depth exceeds max_depth={max_depth}: {chain}"
            )
        if current_path not in visited_set:
            visited_set.add(current_path)
            visited.append(current_path)

        if depth == 0 and entry_doc is not None:
            doc = entry_doc
        else:
            doc = load_flow_md(
                current_path,
                resolve_recipes=resolve_recipes,
                agpkg_home=agpkg_home,
                recipes_dir=recipes_dir,
                registry=shared_registry,
            )
        for ref in doc.all_refs():
            if not ref.is_nested_flow or ref.nested_flow_path is None:
                continue
            rel_target = Path(ref.nested_flow_path)
            if rel_target.is_absolute():
                raise RecipeValidationError(
                    f"Absolute nested flow path is disallowed: {ref.nested_flow_path!r}"
                )
            candidate_raw = current_path.parent / rel_target
            # Check every component along the relative path for symlinks
            check_path = current_path.parent
            for part in rel_target.parts:
                check_path = check_path / part
                if check_path.is_symlink():
                    raise RecipeValidationError(
                        f"Symlink nested flow path is disallowed: {ref.nested_flow_path!r}"
                    )
            candidate_resolved = candidate_raw.resolve()
            if not candidate_resolved.is_relative_to(effective_root):
                raise RecipeValidationError(
                    f"Nested flow path {ref.nested_flow_path!r} escapes allowed root "
                    f"{effective_root}"
                )
            if not candidate_resolved.is_file():
                raise RecipeValidationError(
                    f"Nested flow file not found: {ref.nested_flow_path!r} "
                    f"(resolved: {candidate_resolved})"
                )
            if candidate_resolved in stack:
                cycle_start = stack.index(candidate_resolved)
                cycle_chain = " -> ".join(
                    p.name for p in (*stack[cycle_start:], candidate_resolved)
                )
                raise RecipeValidationError(f"Nested workflow cycle detected: {cycle_chain}")
            _dfs(candidate_resolved, [*stack, candidate_resolved], depth + 1)

    _dfs(entry_resolved, [entry_resolved], 0)
    return visited
