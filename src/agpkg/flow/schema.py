"""Declarative Flow IR (Pydantic v2) and unified FlowRef / ConditionSpec grammar."""

from __future__ import annotations

import fnmatch
import re
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agpkg.errors import RecipeValidationError
from agpkg.lineage import RegistryEntry, list_registry
from agpkg.schema import NAME_RE, HarnessName

FLOW_SCHEMA_VERSION = 1
DEFAULT_MAIN_ENTRY = "主代理规划、拆解任务并动态路由"
DEFAULT_MAIN_EXIT = "主代理汇总成果、裁决冲突并最终交付"


class FlowValidationError(RecipeValidationError):
    """Raised when a FLOW.md or FlowDocument fails structural/DAG validation."""

PrimitiveKind = Literal["agent", "workflow", "tool"]
ToolKind = Literal["gate", "loop", "hook", "parallel"]
GateOp = Literal["freeze", "verify", "checkpoint", "rollback"]
HookTrigger = Literal["after_step", "after_loop_iter", "before_promote", "on_diff_changed"]
ConditionCombinator = Literal["and", "or", "single"]
ParallelMergeStrategy = Literal["disjoint-patch", "readonly-only"]
ExecutionMode = Literal["auto", "cross-harness", "native-subagent"]

VALID_PRIMITIVES: frozenset[str] = frozenset({"agent", "workflow", "tool"})
VALID_TOOL_KINDS: frozenset[str] = frozenset({"gate", "loop", "hook", "parallel"})
VALID_GATE_OPS: frozenset[str] = frozenset({"freeze", "verify", "checkpoint", "rollback"})
VALID_HOOK_TRIGGERS: frozenset[str] = frozenset(
    {"after_step", "after_loop_iter", "before_promote", "on_diff_changed"}
)
VALID_EXECUTION_MODES: tuple[ExecutionMode, ...] = ("auto", "cross-harness", "native-subagent")
VALID_HARNESSES: tuple[HarnessName, ...] = ("claude", "agy", "codex", "dsh", "opencode")

_LIKELY_RAW_SECRET_RE = re.compile(
    r"(?i)^(sk-|gh[opusr]_|github_pat_|AIza[0-9A-Za-z_-]{10}|AKIA[0-9A-Z]{16}|hf_|xox[baprs]-|bearer\s+)"
)

KNOWN_PROVENANCE_KINDS: frozenset[str] = frozenset(
    {
        "optimize",
        "simplify",
        "verify",
        "review",
        "repair",
        "plan",
        "build",
        "debug",
        "security",
        "evolve",
        "research",
        "science",
        "smoke",
        "general",
        "flow",
    }
)

_BRACKET_REF_RE = re.compile(r"^\[([^\]]*)\](.*)$")
_GATE_CALL_RE = re.compile(r"^([a-z0-9_-]+)(?:\((.*)\))?$")
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GLOB_CHARS_RE = re.compile(r"[*?\[\]]")

_DET_METRIC_RE = re.compile(
    r"^(diff_lines|files_changed|every_n_iters|iter|iterations|exit_code|"
    r"tests_failed_count|changed_files|added_lines|deleted_lines)"
    r"\s*(==|!=|>=|<=|>|<)\s*(-?\d+)$"
)

_DET_BOOL_RE = re.compile(
    r"^(?:(?:not\s+|!)\s*)?"
    r"(?:tests_failed|tests_passed|verify_passed|verify_failed|diff_changed|"
    r"always|true|false|"
    r"(?:all\s+)?(?:pytest|tests|build|lint|ruff)\s+(?:pass(?:es)?|fail(?:s|ed)?))$",
    re.IGNORECASE,
)

_NL_PREFIX_RE = re.compile(r"^(?:main_agent|judge)\s*:\s*(.+)$", re.IGNORECASE)
_UPPER_AND_SPLIT_RE = re.compile(r"\s+AND\s+|\s*&&\s*")
_UPPER_OR_SPLIT_RE = re.compile(r"\s+OR\s+|\s*\|\|\s*")
_LOWER_AND_SPLIT_RE = re.compile(r"\s+and\s+")
_LOWER_OR_SPLIT_RE = re.compile(r"\s+or\s+")


def _validate_name_segment(value: str, label: str) -> str:
    if not NAME_RE.match(value):
        raise ValueError(f"Invalid {label} {value!r}: must match {NAME_RE.pattern}")
    return value


def _validate_optional_harness(value: str | None, label: str = "harness") -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    return _validate_name_segment(cleaned, label)


def _validate_harness_list(values: list[str], label: str = "fallback_harnesses") -> list[str]:
    seen: list[str] = []
    for raw in values:
        item = _validate_name_segment(raw.strip().lower(), label)
        if item not in seen:
            seen.append(item)
    return seen


def _validate_optional_profile(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _PROFILE_NAME_RE.match(cleaned):
        raise ValueError(
            f"Invalid model_profile {value!r}: must match {_PROFILE_NAME_RE.pattern}"
        )
    return cleaned


def validate_optional_model_name(value: str | None) -> str | None:
    """Validate optional model identifier with the same security guards as ModelProfileSpec."""
    if value is None:
        return None
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
    ):
        raise ValueError(
            f"Invalid model identifier {value!r}: must be non-empty without spaces, "
            "leading '-', or control characters"
        )
    if _LIKELY_RAW_SECRET_RE.match(cleaned):
        raise ValueError("Refusing to store a raw secret token as a model name")
    return cleaned


def _validate_write_scope(scope: str) -> str:
    if not scope or not scope.strip():
        raise ValueError("write_scopes entries must not be empty")
    if "\x00" in scope or "\n" in scope or "\r" in scope:
        raise ValueError(f"Invalid control character in write_scope {scope!r}")
    cleaned = scope
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or ".." in [p for p in cleaned.split("/") if p]:
        raise ValueError(
            f"Unsafe write_scope {scope!r}: must be a relative path/glob without '..'"
        )
    return cleaned.rstrip("/") or "."


def _validate_write_scopes(values: list[str]) -> list[str]:
    seen: list[str] = []
    for raw in values:
        norm = _validate_write_scope(raw)
        if norm not in seen:
            seen.append(norm)
    return seen


def _validate_after_deps(values: list[str]) -> list[str]:
    seen: list[str] = []
    for raw in values:
        clean = _validate_name_segment(raw.strip().lower(), "after dependency")
        if clean not in seen:
            seen.append(clean)
    return seen


def _validate_endpoint_label(value: str, *, default: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return default
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError(f"Invalid control character in {field_name}")
    if _LIKELY_RAW_SECRET_RE.match(cleaned):
        raise ValueError(f"Refusing raw secret token inside {field_name}")
    return cleaned


def _normalize_repo_rel_path(rel_path: str) -> tuple[str, tuple[str, ...]] | None:
    """Normalize a repo-relative POSIX path without stripping leading dots or whitespace."""
    if (
        not rel_path
        or rel_path.startswith("/")
        or "\x00" in rel_path
        or "\n" in rel_path
        or "\r" in rel_path
    ):
        return None
    cleaned = rel_path
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        return None
    parts = PurePosixPath(cleaned).parts
    if not parts or ".." in parts:
        return None
    norm = "/".join(parts)
    return norm, parts


def _match_scope_parts(path_parts: tuple[str, ...], scope_parts: tuple[str, ...]) -> bool:
    """Anchored component-level glob matcher supporting '**' (0 or more path segments)."""

    @cache
    def _dp(pi: int, si: int) -> bool:
        if si == len(scope_parts):
            return pi == len(path_parts)
        sp = scope_parts[si]
        if sp == "**":
            if _dp(pi, si + 1):
                return True
            return pi < len(path_parts) and _dp(pi + 1, si)
        if pi == len(path_parts):
            return False
        return fnmatch.fnmatchcase(path_parts[pi], sp) and _dp(pi + 1, si + 1)

    return _dp(0, 0)


def _expand_scope_variants(norm_scope: str) -> list[tuple[str, ...]]:
    """Expand a validated scope into anchored component tuple variants."""
    parts = PurePosixPath(norm_scope).parts
    if not _GLOB_CHARS_RE.search(norm_scope):
        return [parts, (*parts, "**")]
    return [parts]


_MAX_CODEPOINT = 0x10FFFF


def _merge_char_intervals(intervals: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    if not intervals:
        return ()
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return tuple(merged)


def _complement_char_intervals(
    intervals: tuple[tuple[int, int], ...],
) -> tuple[tuple[int, int], ...]:
    if not intervals:
        return ((0, _MAX_CODEPOINT),)
    comp: list[tuple[int, int]] = []
    cursor = 0
    for lo, hi in intervals:
        if cursor < lo:
            comp.append((cursor, lo - 1))
        cursor = max(cursor, hi + 1)
    if cursor <= _MAX_CODEPOINT:
        comp.append((cursor, _MAX_CODEPOINT))
    return tuple(comp)


def _char_intervals_intersect(
    a: tuple[tuple[int, int], ...],
    b: tuple[tuple[int, int], ...],
) -> bool:
    ia = 0
    ib = 0
    while ia < len(a) and ib < len(b):
        alo, ahi = a[ia]
        blo, bhi = b[ib]
        if max(alo, blo) <= min(ahi, bhi):
            return True
        if ahi < bhi:
            ia += 1
        else:
            ib += 1
    return False


def _tokenize_fnmatch_segment(
    pat: str,
) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    """Compile a single-segment fnmatch pattern into STAR and CHAR interval tokens."""
    tokens: list[tuple[str, tuple[tuple[int, int], ...]]] = []
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if not tokens or tokens[-1][0] != "STAR":
                tokens.append(("STAR", ()))
            i += 1
            continue
        if ch == "?":
            tokens.append(("CHAR", ((0, _MAX_CODEPOINT),)))
            i += 1
            continue
        if ch == "[":
            j = i + 1
            negated = False
            if j < n and pat[j] == "!":
                negated = True
                j += 1
            items_start = j
            if j < n and pat[j] == "]":
                j += 1
            close_idx = pat.find("]", j)
            if close_idx != -1:
                inner = pat[items_start:close_idx]
                raw_ivs: list[tuple[int, int]] = []
                idx_c = 0
                m = len(inner)
                while idx_c < m:
                    if idx_c + 2 < m and inner[idx_c + 1] == "-":
                        lo = ord(inner[idx_c])
                        hi = ord(inner[idx_c + 2])
                        if lo <= hi:
                            raw_ivs.append((lo, hi))
                        idx_c += 3
                    else:
                        code = ord(inner[idx_c])
                        raw_ivs.append((code, code))
                        idx_c += 1
                merged = _merge_char_intervals(raw_ivs)
                ivs = _complement_char_intervals(merged) if negated else merged
                tokens.append(("CHAR", ivs))
                i = close_idx + 1
                continue
        code = ord(ch)
        tokens.append(("CHAR", ((code, code),)))
        i += 1
    return tokens


def _single_segment_glob_intersects(g1: str, g2: str) -> bool:
    """Return True if two single-path-segment fnmatch patterns can match a common name."""
    has_glob_1 = bool(_GLOB_CHARS_RE.search(g1))
    has_glob_2 = bool(_GLOB_CHARS_RE.search(g2))
    if not has_glob_1 and not has_glob_2:
        return g1 == g2
    if not has_glob_1:
        return fnmatch.fnmatchcase(g1, g2)
    if not has_glob_2:
        return fnmatch.fnmatchcase(g2, g1)

    t1 = _tokenize_fnmatch_segment(g1)
    t2 = _tokenize_fnmatch_segment(g2)

    @cache
    def _dp(i1: int, i2: int) -> bool:
        if i1 == len(t1) and i2 == len(t2):
            return True
        if i1 < len(t1) and t1[i1][0] == "STAR":
            if _dp(i1 + 1, i2):
                return True
            return i2 < len(t2) and (t2[i2][0] == "STAR" or bool(t2[i2][1])) and _dp(i1, i2 + 1)
        if i2 < len(t2) and t2[i2][0] == "STAR":
            if _dp(i1, i2 + 1):
                return True
            return i1 < len(t1) and (t1[i1][0] == "STAR" or bool(t1[i1][1])) and _dp(i1 + 1, i2)
        if i1 == len(t1) or i2 == len(t2):
            return False
        return _char_intervals_intersect(t1[i1][1], t2[i2][1]) and _dp(i1 + 1, i2 + 1)

    return _dp(0, 0)


def _scope_parts_intersect(pa: tuple[str, ...], pb: tuple[str, ...]) -> bool:
    """Return True if two component-level scope patterns can match a common repo path."""

    @cache
    def _dp(ia: int, ib: int) -> bool:
        if ia == len(pa) and ib == len(pb):
            return True
        if ia < len(pa) and pa[ia] == "**":
            if _dp(ia + 1, ib):
                return True
            return ib < len(pb) and _dp(ia, ib + 1)
        if ib < len(pb) and pb[ib] == "**":
            if _dp(ia, ib + 1):
                return True
            return ia < len(pa) and _dp(ia + 1, ib)
        if ia == len(pa) or ib == len(pb):
            return False
        return _single_segment_glob_intersects(pa[ia], pb[ib]) and _dp(ia + 1, ib + 1)

    return _dp(0, 0)


def path_matches_scope(rel_path: str, scope: str) -> bool:
    """Return True if repo-relative file path falls under anchored scope prefix or glob."""
    parsed = _normalize_repo_rel_path(rel_path)
    if parsed is None:
        return False
    _, path_parts = parsed
    norm_scope = _validate_write_scope(scope)
    if norm_scope in (".", "*", "**"):
        return True
    return any(
        _match_scope_parts(path_parts, variant) for variant in _expand_scope_variants(norm_scope)
    )


def _single_scope_overlaps(a: str, b: str) -> bool:
    norm_a = _validate_write_scope(a)
    norm_b = _validate_write_scope(b)
    if norm_a == norm_b or norm_a in (".", "*", "**") or norm_b in (".", "*", "**"):
        return True
    variants_a = _expand_scope_variants(norm_a)
    variants_b = _expand_scope_variants(norm_b)
    return any(_scope_parts_intersect(va, vb) for va in variants_a for vb in variants_b)


def scopes_overlap(scopes_a: str | list[str], scopes_b: str | list[str]) -> bool:
    """Static pairwise overlap check between two branches' write_scopes declarations."""
    list_a = [scopes_a] if isinstance(scopes_a, str) else scopes_a
    list_b = [scopes_b] if isinstance(scopes_b, str) else scopes_b
    return any(
        _single_scope_overlaps(sa, sb)
        for sa in list_a
        for sb in list_b
    )


def _validate_gate_arg(arg: str, gate_op: str) -> str:
    cleaned = arg.strip()
    if not cleaned:
        raise ValueError(f"Empty argument in [tool] gate::{gate_op}(...)")
    if "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
        raise ValueError(f"Invalid control character in [tool] gate::{gate_op} arg {arg!r}")
    if gate_op == "freeze":
        normalized = cleaned.replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/"):
            raise ValueError(
                f"Unsafe path/glob {cleaned!r} in [tool] gate::freeze(...): "
                "must be a relative path without '..'"
            )
    return cleaned


def _validate_nested_flow_path(target: str) -> str:
    if not target or not target.strip():
        raise ValueError("nested_flow_path must not be empty")
    if "\x00" in target or any(ch.isspace() for ch in target):
        raise ValueError(f"Invalid nested flow path {target!r}: must not contain whitespace or NUL")
    if Path(target).is_absolute() or target.startswith("/"):
        raise ValueError(f"Absolute nested flow path is disallowed: {target!r}")
    if not target.endswith(".flow.md"):
        raise ValueError(f"Nested workflow path {target!r} must end with '.flow.md'")
    return target


def _format_gate_canonical(gate_op: str, gate_args: list[str]) -> str:
    if gate_args:
        return f"[tool] gate::{gate_op}({', '.join(gate_args)})"
    return f"[tool] gate::{gate_op}"


def _format_coord_canonical(
    primitive: Literal["agent", "workflow"],
    *,
    provenance_kind: str | None,
    source: str | None,
    name: str | None,
    branch: str | None,
    role: str | None,
    nested_flow_path: str | None = None,
) -> str:
    if nested_flow_path is not None:
        return f"[{primitive}] {nested_flow_path}"
    if not name:
        raise ValueError(f"{primitive} FlowRef requires either name or nested_flow_path")
    if provenance_kind and source and branch:
        base = f"{provenance_kind}::{source}::{name}::{branch}"
    elif provenance_kind:
        base = f"{provenance_kind}::{name}"
    else:
        base = name
    if role:
        base = f"{base}@{role}"
    return f"[{primitive}] {base}"


class FlowRef(BaseModel):
    """Unified orthogonal reference combining primitive kind and 4-level provenance coordinate."""

    model_config = ConfigDict(extra="forbid")

    raw: str
    primitive: PrimitiveKind
    tool_kind: ToolKind | None = None
    provenance_kind: str | None = None
    source: str | None = None
    name: str | None = None
    branch: str | None = None
    role: str | None = None
    gate_op: GateOp | None = None
    gate_args: list[str] = Field(default_factory=list)
    nested_flow_path: str | None = None
    canonical: str

    @property
    def coord(self) -> str | None:
        """Canonical 4-level provenance coordinate '<kind>::<source>::<name>::<branch>'."""
        if self.provenance_kind and self.source and self.name and self.branch:
            return f"{self.provenance_kind}::{self.source}::{self.name}::{self.branch}"
        return None

    @property
    def coord_with_role(self) -> str | None:
        """Canonical 4-level provenance coordinate with optional '@<role>' suffix."""
        base = self.coord
        if base is None:
            return None
        return f"{base}@{self.role}" if self.role else base

    @property
    def is_nested_flow(self) -> bool:
        """True when this ref targets a nested '.flow.md' workflow file."""
        return self.primitive == "workflow" and self.nested_flow_path is not None

    @property
    def target(self) -> str:
        """Target payload stripped of the leading '[<primitive>] ' tag."""
        prefix = f"[{self.primitive}] "
        if self.canonical.startswith(prefix):
            return self.canonical[len(prefix) :]
        return self.canonical

    @property
    def compact(self) -> str:
        """Human-compact representation keeping domain classification separated from primitive."""
        if self.primitive == "tool":
            return self.canonical
        if self.nested_flow_path is not None:
            return f"[workflow] {self.nested_flow_path}"
        if self.name:
            kind_prefix = f"{self.provenance_kind}::" if self.provenance_kind else ""
            role_suffix = f"@{self.role}" if self.role else ""
            return f"[{self.primitive}] {kind_prefix}{self.name}{role_suffix}"
        return self.canonical

    @model_validator(mode="after")
    def _validate_consistency(self) -> FlowRef:
        if not self.raw.strip():
            raise ValueError("FlowRef.raw must not be empty")
        if not self.canonical.strip():
            raise ValueError("FlowRef.canonical must not be empty")
        if any(ch in self.raw for ch in ("\x00", "\n", "\r")) or any(
            ch in self.canonical for ch in ("\x00", "\n", "\r")
        ):
            raise ValueError("FlowRef raw/canonical must not contain control characters")
        prefix = f"[{self.primitive}] "
        if not self.raw.startswith(prefix):
            raise ValueError(f"FlowRef.raw {self.raw!r} must start with {prefix!r}")
        if not self.canonical.startswith(prefix):
            raise ValueError(f"FlowRef.canonical {self.canonical!r} must start with {prefix!r}")

        if self.primitive == "tool":
            if self.tool_kind == "gate":
                if self.gate_op is None:
                    raise ValueError("Gate tool FlowRef requires gate_op")
                if any(
                    val is not None
                    for val in (
                        self.provenance_kind,
                        self.source,
                        self.name,
                        self.branch,
                        self.role,
                        self.nested_flow_path,
                    )
                ):
                    raise ValueError(
                        "Gate tool FlowRef cannot carry agent/workflow provenance fields"
                    )
                validated_args = [_validate_gate_arg(arg, self.gate_op) for arg in self.gate_args]
                self.gate_args = validated_args
                expected_gate_canonical = _format_gate_canonical(self.gate_op, self.gate_args)
                if self.canonical != expected_gate_canonical:
                    raise ValueError(
                        f"Gate tool FlowRef.canonical {self.canonical!r} does not match "
                        f"{expected_gate_canonical!r}"
                    )
                return self
            raise ValueError(
                f"Tool FlowRef requires tool_kind='gate' (got {self.tool_kind!r})"
            )

        if self.tool_kind is not None:
            raise ValueError(f"{self.primitive} FlowRef cannot specify tool_kind")
        if self.gate_op is not None or self.gate_args:
            raise ValueError(f"{self.primitive} FlowRef cannot specify gate_op or gate_args")

        if self.nested_flow_path is not None:
            if self.primitive != "workflow":
                raise ValueError("Only [workflow] refs may reference nested .flow.md files")
            _validate_nested_flow_path(self.nested_flow_path)
            if self.name is not None:
                _validate_name_segment(self.name, "nested flow name")
            expected_nested_canonical = f"[workflow] {self.nested_flow_path}"
            if self.canonical != expected_nested_canonical:
                raise ValueError(
                    f"Nested workflow FlowRef.canonical {self.canonical!r} does not match "
                    f"{expected_nested_canonical!r}"
                )
            return self

        if self.name is None:
            raise ValueError(f"{self.primitive} FlowRef requires name")
        _validate_name_segment(self.name, "name")
        if self.provenance_kind is not None:
            _validate_name_segment(self.provenance_kind, "provenance_kind")
        if self.source is not None:
            _validate_name_segment(self.source, "source")
        if self.branch is not None:
            _validate_name_segment(self.branch, "branch")
        if self.role is not None:
            _validate_name_segment(self.role, "role")
        if (self.source is None) != (self.branch is None):
            raise ValueError("FlowRef source and branch must either both be set or both be None")
        if self.source is not None and self.provenance_kind is None:
            raise ValueError("FlowRef with source/branch must also set provenance_kind")
        expected_canonical = _format_coord_canonical(
            self.primitive,
            provenance_kind=self.provenance_kind,
            source=self.source,
            name=self.name,
            branch=self.branch,
            role=self.role,
        )
        if self.canonical != expected_canonical:
            raise ValueError(
                f"FlowRef.canonical {self.canonical!r} does not match {expected_canonical!r}"
            )
        return self


def _parse_gate_call_ref(target: str, raw_ref: str) -> FlowRef:
    match = _GATE_CALL_RE.match(target)
    if not match:
        raise RecipeValidationError(
            f"Invalid gate syntax {raw_ref!r}: "
            "expected '[tool] gate::<op>' or '[tool] gate::<op>(args)'"
        )
    op_raw, args_raw = match.group(1), match.group(2)
    if op_raw not in VALID_GATE_OPS:
        allowed = ", ".join(sorted(VALID_GATE_OPS))
        raise RecipeValidationError(
            f"Unknown gate op {op_raw!r} in {raw_ref!r} (allowed: {allowed})"
        )
    gate_op: GateOp = op_raw  # type: ignore[assignment]
    gate_args: list[str] = []
    if args_raw is not None:
        if not args_raw.strip():
            raise RecipeValidationError(
                f"Empty argument list in {raw_ref!r}: omit '()' or supply arguments"
            )
        try:
            gate_args = [_validate_gate_arg(part, gate_op) for part in args_raw.split(",")]
        except ValueError as exc:
            raise RecipeValidationError(str(exc)) from exc
    canonical = _format_gate_canonical(gate_op, gate_args)
    return FlowRef(
        raw=canonical,
        primitive="tool",
        tool_kind="gate",
        gate_op=gate_op,
        gate_args=gate_args,
        canonical=canonical,
    )


def parse_flow_ref(raw_ref: str) -> FlowRef:
    """Parse a pure 3-pillar FlowRef: `[agent]`, `[workflow]`, or `[tool]`.

    - `[agent] <coord-or-name>[@<role>]` — isolated atomic agent (self-contains its `env`).
    - `[workflow] <coord-or-name>` or `[workflow] ./sub.flow.md` — multi-stage or nested flow.
    - `[tool] gate::<op>[(args)]` (or `[tool] <op>[(args)]`) — deterministic host guardrail.
    """
    cleaned = raw_ref.strip()
    if not cleaned:
        raise RecipeValidationError("Empty FlowRef")

    if not cleaned.startswith("["):
        raise RecipeValidationError(
            f"Invalid FlowRef {raw_ref!r}: must start with '[agent] ', '[workflow] ', or '[tool] '"
        )

    bracket_match = _BRACKET_REF_RE.match(cleaned)
    if not bracket_match:
        raise RecipeValidationError(
            f"Invalid FlowRef {raw_ref!r}: unclosed '[' primitive prefix"
        )
    primitive_clean = bracket_match.group(1).strip()
    if primitive_clean not in VALID_PRIMITIVES:
        raise RecipeValidationError(
            f"Invalid FlowRef primitive {primitive_clean!r} in {raw_ref!r}: "
            "expected 'agent', 'workflow', or 'tool'"
        )
    rest = bracket_match.group(2)
    if not rest or not rest.strip():
        raise RecipeValidationError(f"Empty target in FlowRef {raw_ref!r}")
    if not rest[0].isspace():
        raise RecipeValidationError(
            f"Invalid FlowRef {raw_ref!r}: expected whitespace after '[{primitive_clean}]'"
        )
    target = rest.strip()
    if target.startswith(":"):
        raise RecipeValidationError(
            f"Invalid FlowRef target in {raw_ref!r}: unexpected leading ':'"
        )

    if primitive_clean == "tool":
        if target.startswith("gate::"):
            gate_target = target[len("gate::") :].strip()
            if not gate_target:
                raise RecipeValidationError(f"Empty gate op in {raw_ref!r}")
            return _parse_gate_call_ref(gate_target, raw_ref)
        # Shorthand `[tool] freeze(tests/**)` / `[tool] verify` -> `[tool] gate::<op>`
        match = _GATE_CALL_RE.match(target)
        if match and match.group(1) in VALID_GATE_OPS:
            return _parse_gate_call_ref(target, raw_ref)
        allowed_gates = ", ".join(sorted(VALID_GATE_OPS))
        raise RecipeValidationError(
            f"Invalid [tool] target {target!r} in {raw_ref!r}: expected "
            f"'gate::<op>' (ops: {allowed_gates}) or gate shorthand '<op>'"
        )

    primitive: Literal["agent", "workflow"] = primitive_clean  # type: ignore[assignment]

    # Check nested workflow file path (e.g. [workflow] ./sub.flow.md)
    is_path_like = (
        target.endswith((".flow.md", ".md"))
        or target.startswith(("./", "../"))
        or "/" in target
    )
    if is_path_like:
        if primitive != "workflow":
            raise RecipeValidationError(
                f"Nested flow path {target!r} is only allowed with '[workflow]' (got {raw_ref!r})"
            )
        try:
            _validate_nested_flow_path(target)
        except ValueError as exc:
            raise RecipeValidationError(str(exc)) from exc
        stem = Path(target).name.removesuffix(".flow.md")
        inferred_name = stem if NAME_RE.match(stem) else None
        canonical = f"[workflow] {target}"
        return FlowRef(
            raw=canonical,
            primitive="workflow",
            name=inferred_name,
            nested_flow_path=target,
            canonical=canonical,
        )

    # Parse optional @<role> suffix
    role: str | None = None
    body = target
    if "@" in target:
        body, role_raw = target.split("@", 1)
        body = body.strip()
        role_clean = role_raw.strip()
        if not body or not role_clean or "@" in role_clean or not NAME_RE.match(role_clean):
            raise RecipeValidationError(
                f"Invalid '@<role>' suffix in FlowRef {raw_ref!r}: "
                f"role must match {NAME_RE.pattern}"
            )
        role = role_clean

    parts = [p.strip() for p in body.split("::")]
    if any(not p for p in parts):
        raise RecipeValidationError(f"Empty coordinate segment in FlowRef {raw_ref!r}")

    provenance_kind: str | None = None
    source: str | None = None
    name: str
    branch: str | None = None

    if len(parts) == 1:
        name = parts[0]
        if not NAME_RE.match(name):
            raise RecipeValidationError(
                f"Invalid FlowRef name {name!r} in {raw_ref!r}: must match {NAME_RE.pattern}"
            )
    elif len(parts) == 2:
        provenance_kind, name = parts
        for label, seg in (("provenance kind", provenance_kind), ("name", name)):
            if not NAME_RE.match(seg):
                raise RecipeValidationError(
                    f"Invalid {label} {seg!r} in FlowRef {raw_ref!r}: must match {NAME_RE.pattern}"
                )
    elif len(parts) == 4:
        provenance_kind, source, name, branch = parts
        for label, seg in (
            ("provenance kind", provenance_kind),
            ("source", source),
            ("name", name),
            ("branch", branch),
        ):
            if not NAME_RE.match(seg):
                raise RecipeValidationError(
                    f"Invalid {label} {seg!r} in FlowRef {raw_ref!r}: must match {NAME_RE.pattern}"
                )
    else:
        raise RecipeValidationError(
            f"Invalid FlowRef coordinate {raw_ref!r}: expected '<name>', '<kind>::<name>', "
            "or '<kind>::<source>::<name>::<branch>[@<role>]'"
        )

    normalized_raw = _format_coord_canonical(
        primitive,
        provenance_kind=provenance_kind,
        source=source,
        name=name,
        branch=branch,
        role=role,
    )
    return FlowRef(
        raw=normalized_raw,
        primitive=primitive,
        provenance_kind=provenance_kind,
        source=source,
        name=name,
        branch=branch,
        role=role,
        canonical=normalized_raw,
    )


def _pick_unique_entry(
    matches: list[RegistryEntry],
    raw_ref: str,
    *,
    preferred_name: str | None = None,
) -> RegistryEntry | None:
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    if preferred_name is not None:
        by_dir = [e for e in matches if Path(e.recipe_path).parent.name == preferred_name]
        if len(by_dir) == 1:
            return by_dir[0]
    non_derivs = [e for e in matches if not e.is_derivative]
    if len(non_derivs) == 1:
        return non_derivs[0]
    joined = ", ".join(e.coord for e in matches)
    raise RecipeValidationError(f"Ambiguous FlowRef {raw_ref!r}: matched {joined}")


def resolve_flow_ref(
    ref: str | FlowRef,
    *,
    recipes_dir: Path | None = None,
    agpkg_home: Path | None = None,
    registry: list[RegistryEntry] | None = None,
    strict: bool = False,
) -> FlowRef:
    """Resolve short FlowRef forms against recipes/ to populate 4-level provenance fields."""
    parsed = parse_flow_ref(ref) if isinstance(ref, str) else ref
    if parsed.primitive == "tool" or parsed.is_nested_flow:
        return parsed

    # Fast path: full 4-part coordinate already parsed and non-strict mode needs no registry scan.
    if not strict and parsed.coord is not None:
        return parsed

    entries = (
        registry
        if registry is not None
        else list_registry(recipes_dir=recipes_dir, agpkg_home=agpkg_home)
    )

    matched: RegistryEntry | None = None

    # 1. Full 4-part coordinate already specified
    if parsed.coord is not None:
        exact = [e for e in entries if e.coord == parsed.coord]
        matched = _pick_unique_entry(exact, parsed.raw)
        if matched is None:
            if strict:
                raise RecipeValidationError(
                    f"Recipe not found for FlowRef coordinate: {parsed.canonical!r}"
                )
            return parsed
        if strict and parsed.role is not None and parsed.role not in matched.roles:
            available = ", ".join(matched.roles) or "none"
            raise RecipeValidationError(
                f"Unknown role {parsed.role!r} for {matched.coord!r} (available: {available})"
            )
        return parsed

    assert parsed.name is not None  # validated by FlowRef

    # 2. Kind-qualified 2-part form: <kind>::<name>
    if parsed.provenance_kind is not None:
        candidates = [
            e
            for e in entries
            if e.kind == parsed.provenance_kind
            and (
                Path(e.recipe_path).parent.name == parsed.name
                or e.agent_name == parsed.name
                or f"{e.agent_name}--{e.branch}" == parsed.name
            )
        ]
        matched = _pick_unique_entry(candidates, parsed.raw, preferred_name=parsed.name)
    else:
        # 3. 1-part short form: <name> or <agent>--<branch>
        by_dir = [e for e in entries if Path(e.recipe_path).parent.name == parsed.name]
        if by_dir:
            matched = _pick_unique_entry(by_dir, parsed.raw, preferred_name=parsed.name)
        elif "--" in parsed.name:
            by_slug = [e for e in entries if f"{e.agent_name}--{e.branch}" == parsed.name]
            matched = _pick_unique_entry(by_slug, parsed.raw, preferred_name=parsed.name)
        if matched is None:
            by_name = [e for e in entries if e.agent_name == parsed.name]
            matched = _pick_unique_entry(by_name, parsed.raw, preferred_name=parsed.name)

    if matched is None:
        if strict:
            raise RecipeValidationError(f"Recipe not found for FlowRef: {parsed.raw!r}")
        return parsed

    if strict and parsed.role is not None and parsed.role not in matched.roles:
        available = ", ".join(matched.roles) or "none"
        raise RecipeValidationError(
            f"Unknown role {parsed.role!r} for {matched.coord!r} (available: {available})"
        )

    canonical = _format_coord_canonical(
        parsed.primitive,
        provenance_kind=matched.kind,
        source=matched.source,
        name=matched.agent_name,
        branch=matched.branch,
        role=parsed.role,
    )
    return FlowRef(
        raw=parsed.raw,
        primitive=parsed.primitive,
        provenance_kind=matched.kind,
        source=matched.source,
        name=matched.agent_name,
        branch=matched.branch,
        role=parsed.role,
        canonical=canonical,
    )


def _is_deterministic_clause(clause: str) -> bool:
    cleaned = clause.strip()
    if not cleaned:
        return False
    return bool(_DET_METRIC_RE.match(cleaned) or _DET_BOOL_RE.match(cleaned))


def _is_structured_clause(clause: str) -> bool:
    cleaned = clause.strip()
    return _is_deterministic_clause(cleaned) or bool(_NL_PREFIX_RE.match(cleaned))


class ConditionSpec(BaseModel):
    """Hybrid condition cleanly separating deterministic metrics from natural-language clauses."""

    model_config = ConfigDict(extra="forbid")

    raw: str
    deterministic_exprs: list[str] = Field(default_factory=list)
    nl_clauses: list[str] = Field(default_factory=list)
    combinator: ConditionCombinator = "single"

    @property
    def is_deterministic_only(self) -> bool:
        return bool(self.deterministic_exprs) and not self.nl_clauses

    @property
    def has_nl(self) -> bool:
        return bool(self.nl_clauses)

    @model_validator(mode="after")
    def _validate_clauses(self) -> ConditionSpec:
        if not self.raw.strip():
            raise ValueError("ConditionSpec.raw must not be empty")
        total = len(self.deterministic_exprs) + len(self.nl_clauses)
        if total == 0:
            raise ValueError("ConditionSpec must contain at least one clause")
        if total == 1 and self.combinator != "single":
            raise ValueError(
                "Single-clause ConditionSpec must use combinator='single' "
                f"(got {self.combinator!r})"
            )
        if total > 1 and self.combinator == "single":
            raise ValueError("Multi-clause ConditionSpec must use combinator='and' or 'or'")
        return self


def parse_condition(raw: str) -> ConditionSpec:
    """Parse a deterministic, natural-language, or hybrid condition into ConditionSpec."""
    cleaned = raw.strip()
    if not cleaned:
        raise RecipeValidationError("Condition expression must not be empty")

    has_upper_and = bool(_UPPER_AND_SPLIT_RE.search(cleaned))
    has_upper_or = bool(_UPPER_OR_SPLIT_RE.search(cleaned))
    if has_upper_and and has_upper_or:
        raise RecipeValidationError(
            f"Ambiguous mixed AND/OR condition {raw!r}: use a single combinator"
        )

    combinator: ConditionCombinator = "single"
    clauses: list[str]

    if has_upper_and:
        clauses = [c.strip() for c in _UPPER_AND_SPLIT_RE.split(cleaned)]
        combinator = "and"
    elif has_upper_or:
        clauses = [c.strip() for c in _UPPER_OR_SPLIT_RE.split(cleaned)]
        combinator = "or"
    else:
        # Only split lowercase 'and'/'or' when every resulting clause is structured
        # (deterministic or prefixed with main_agent:/judge:), so natural-language prose
        # like "architecture feels over-engineered or duplicated" stays intact.
        lower_and_parts = [c.strip() for c in _LOWER_AND_SPLIT_RE.split(cleaned)]
        lower_or_parts = [c.strip() for c in _LOWER_OR_SPLIT_RE.split(cleaned)]
        if len(lower_and_parts) > 1 and len(lower_or_parts) == 1 and all(
            _is_structured_clause(p) for p in lower_and_parts
        ):
            clauses = lower_and_parts
            combinator = "and"
        elif len(lower_or_parts) > 1 and len(lower_and_parts) == 1 and all(
            _is_structured_clause(p) for p in lower_or_parts
        ):
            clauses = lower_or_parts
            combinator = "or"
        else:
            clauses = [cleaned]
            combinator = "single"

    if any(not c for c in clauses):
        raise RecipeValidationError(f"Empty clause in condition {raw!r}")

    deterministic_exprs: list[str] = []
    nl_clauses: list[str] = []

    for clause in clauses:
        if _is_deterministic_clause(clause):
            deterministic_exprs.append(clause)
            continue
        nl_match = _NL_PREFIX_RE.match(clause)
        if nl_match:
            nl_text = nl_match.group(1).strip()
            if not nl_text:
                raise RecipeValidationError(f"Empty natural-language clause in {raw!r}")
            nl_clauses.append(nl_text)
        else:
            nl_clauses.append(clause)

    if len(deterministic_exprs) + len(nl_clauses) == 1:
        combinator = "single"

    return ConditionSpec(
        raw=cleaned,
        deterministic_exprs=deterministic_exprs,
        nl_clauses=nl_clauses,
        combinator=combinator,
    )


class AgentStep(BaseModel):
    """Atomic single-role subagent step."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["agent"] = "agent"
    id: str
    ref: FlowRef
    harness: str | None = None
    model: str | None = None
    model_profile: str | None = None
    fallback_harnesses: list[str] = Field(default_factory=list)
    write_scopes: list[str] = Field(default_factory=list)
    after: list[str] = Field(default_factory=list)
    when: ConditionSpec | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        return _validate_name_segment(v, "step id")

    @field_validator("harness")
    @classmethod
    def _validate_harness(cls, v: str | None) -> str | None:
        return _validate_optional_harness(v, "step harness")

    @field_validator("model")
    @classmethod
    def _validate_model(cls, v: str | None) -> str | None:
        return validate_optional_model_name(v)

    @field_validator("model_profile")
    @classmethod
    def _validate_profile(cls, v: str | None) -> str | None:
        return _validate_optional_profile(v)

    @field_validator("fallback_harnesses")
    @classmethod
    def _validate_fallbacks(cls, v: list[str]) -> list[str]:
        return _validate_harness_list(v, "fallback harness")

    @field_validator("write_scopes")
    @classmethod
    def _validate_scopes(cls, v: list[str]) -> list[str]:
        return _validate_write_scopes(v)

    @field_validator("after")
    @classmethod
    def _validate_after(cls, v: list[str]) -> list[str]:
        return _validate_after_deps(v)

    @model_validator(mode="after")
    def _validate_ref_primitive(self) -> AgentStep:
        if self.ref.primitive != "agent":
            raise ValueError(f"AgentStep requires [agent] ref (got {self.ref.raw!r})")
        return self


class WorkflowStep(BaseModel):
    """Composable multi-stage workflow or nested .flow.md step."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["workflow"] = "workflow"
    id: str
    ref: FlowRef
    harness: str | None = None
    model: str | None = None
    model_profile: str | None = None
    fallback_harnesses: list[str] = Field(default_factory=list)
    write_scopes: list[str] = Field(default_factory=list)
    after: list[str] = Field(default_factory=list)
    when: ConditionSpec | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        return _validate_name_segment(v, "step id")

    @field_validator("harness")
    @classmethod
    def _validate_harness(cls, v: str | None) -> str | None:
        return _validate_optional_harness(v, "step harness")

    @field_validator("model")
    @classmethod
    def _validate_model(cls, v: str | None) -> str | None:
        return validate_optional_model_name(v)

    @field_validator("model_profile")
    @classmethod
    def _validate_profile(cls, v: str | None) -> str | None:
        return _validate_optional_profile(v)

    @field_validator("fallback_harnesses")
    @classmethod
    def _validate_fallbacks(cls, v: list[str]) -> list[str]:
        return _validate_harness_list(v, "fallback harness")

    @field_validator("write_scopes")
    @classmethod
    def _validate_scopes(cls, v: list[str]) -> list[str]:
        return _validate_write_scopes(v)

    @field_validator("after")
    @classmethod
    def _validate_after(cls, v: list[str]) -> list[str]:
        return _validate_after_deps(v)

    @model_validator(mode="after")
    def _validate_ref_primitive(self) -> WorkflowStep:
        if self.ref.primitive != "workflow":
            raise ValueError(f"WorkflowStep requires [workflow] ref (got {self.ref.raw!r})")
        return self


class GateStep(BaseModel):
    """Deterministic safety/fidelity gate step (freeze, verify, checkpoint, rollback)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["gate"] = "gate"
    id: str
    ref: FlowRef
    after: list[str] = Field(default_factory=list)
    when: ConditionSpec | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        return _validate_name_segment(v, "step id")

    @field_validator("after")
    @classmethod
    def _validate_after(cls, v: list[str]) -> list[str]:
        return _validate_after_deps(v)

    @model_validator(mode="after")
    def _validate_ref_primitive(self) -> GateStep:
        if (
            self.ref.primitive != "tool"
            or self.ref.tool_kind != "gate"
            or self.ref.gate_op is None
        ):
            raise ValueError(f"GateStep requires [tool] gate:: ref (got {self.ref.raw!r})")
        return self


class ChainStep(BaseModel):
    """Inline sequential chain ('a -> b -> c') executing in one shared isolated workspace."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["chain"] = "chain"
    id: str
    refs: list[FlowRef] = Field(min_length=2)
    after: list[str] = Field(default_factory=list)
    when: ConditionSpec | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        return _validate_name_segment(v, "step id")

    @field_validator("after")
    @classmethod
    def _validate_after(cls, v: list[str]) -> list[str]:
        return _validate_after_deps(v)


class LoopStep(BaseModel):
    """Bounded iterative loop ('max_iters' in 1..50, 'until' exit condition, nested steps)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["loop"] = "loop"
    id: str
    max_iters: int = Field(ge=1, le=50)
    until: ConditionSpec
    steps: list[FlowStep] = Field(min_length=1)
    after: list[str] = Field(default_factory=list)
    when: ConditionSpec | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        return _validate_name_segment(v, "step id")

    @field_validator("after")
    @classmethod
    def _validate_after(cls, v: list[str]) -> list[str]:
        return _validate_after_deps(v)


class ParallelStep(BaseModel):
    """Concurrent multi-branch step executed across isolated sub-worktrees."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["parallel"] = "parallel"
    id: str
    max_concurrency: int = Field(default=4, ge=1, le=16)
    fail_fast: bool = False
    merge_strategy: ParallelMergeStrategy = "disjoint-patch"
    steps: list[FlowStep] = Field(min_length=1)
    after: list[str] = Field(default_factory=list)
    when: ConditionSpec | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        return _validate_name_segment(v, "step id")

    @field_validator("after")
    @classmethod
    def _validate_after(cls, v: list[str]) -> list[str]:
        return _validate_after_deps(v)


FlowStep = Annotated[
    AgentStep | WorkflowStep | GateStep | ChainStep | LoopStep | ParallelStep,
    Field(discriminator="kind"),
]

LoopStep.model_rebuild()
ParallelStep.model_rebuild()


class HookSpec(BaseModel):
    """Event-driven conditional hook invoking one or more chained FlowRefs."""

    model_config = ConfigDict(extra="forbid")

    id: str
    on: HookTrigger
    when: ConditionSpec
    run: list[FlowRef] = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        return _validate_name_segment(v, "hook id")


def _walk_steps(steps: list[FlowStep]) -> list[FlowStep]:
    out: list[FlowStep] = []
    for step in steps:
        out.append(step)
        if isinstance(step, (LoopStep, ParallelStep)):
            out.extend(_walk_steps(step.steps))
    return out


def _collect_step_refs(steps: list[FlowStep]) -> list[FlowRef]:
    refs: list[FlowRef] = []
    for step in steps:
        if isinstance(step, (AgentStep, WorkflowStep, GateStep)):
            refs.append(step.ref)
        elif isinstance(step, ChainStep):
            refs.extend(step.refs)
        elif isinstance(step, (LoopStep, ParallelStep)):
            refs.extend(_collect_step_refs(step.steps))
    return refs


def collect_branch_write_scopes(branch: FlowStep) -> list[str]:
    """Return recursive write_scopes for a ParallelStep branch, enforcing non-mixed loops."""
    if isinstance(branch, (AgentStep, WorkflowStep)):
        return list(branch.write_scopes)
    if isinstance(branch, LoopStep):
        descendants = _walk_steps(branch.steps)
        mutable = [d for d in descendants if isinstance(d, (AgentStep, WorkflowStep))]
        scoped = [d for d in mutable if d.write_scopes]
        unscoped = [d for d in mutable if not d.write_scopes]
        if scoped and unscoped:
            raise ValueError(
                f"Loop branch {branch.id!r} inside parallel step cannot mix scoped step "
                f"{scoped[0].id!r} and unscoped step {unscoped[0].id!r}"
            )
        combined: list[str] = []
        for item in scoped:
            for sc in item.write_scopes:
                if sc not in combined:
                    combined.append(sc)
        return combined
    return []


def has_dag_dependencies(steps: list[FlowStep]) -> bool:
    """Return True when any step in ``steps`` declares explicit ``after`` edges."""
    return any(bool(s.after) for s in steps)


def compute_dag_waves(steps: list[FlowStep]) -> list[list[FlowStep]]:
    """Compute Kahn topological waves for ``steps`` (or sequential 1-step waves if no ``after``)."""
    if not steps:
        return []
    step_by_id = {s.id: s for s in steps}
    in_degree: dict[str, int] = {s.id: 0 for s in steps}
    dependents: dict[str, list[str]] = {s.id: [] for s in steps}
    order_idx = {s.id: idx for idx, s in enumerate(steps)}

    for s in steps:
        for dep in s.after:
            if dep == s.id:
                raise ValueError(f"Step {s.id!r} cannot depend on itself in after")
            if dep not in step_by_id:
                raise ValueError(
                    f"Step {s.id!r} declares unknown sibling dependency after={dep!r}"
                )
            in_degree[s.id] += 1
            dependents[dep].append(s.id)

    if not has_dag_dependencies(steps):
        return [[s] for s in steps]

    waves: list[list[FlowStep]] = []
    ready = sorted((sid for sid, deg in in_degree.items() if deg == 0), key=lambda k: order_idx[k])
    visited = 0
    while ready:
        waves.append([step_by_id[sid] for sid in ready])
        visited += len(ready)
        next_ready: list[str] = []
        for sid in ready:
            for child_id in dependents[sid]:
                in_degree[child_id] -= 1
                if in_degree[child_id] == 0:
                    next_ready.append(child_id)
        ready = sorted(next_ready, key=lambda k: order_idx[k])

    if visited != len(steps):
        remaining = [s.id for s in steps if in_degree[s.id] > 0]
        raise ValueError(
            f"Cycle detected in step 'after' dependencies involving: {', '.join(remaining)}"
        )

    return waves


def _validate_dag_block(steps: list[FlowStep]) -> None:
    waves = compute_dag_waves(steps)
    if has_dag_dependencies(steps):
        for wave in waves:
            if len(wave) <= 1:
                continue
            scoped_steps = [
                (item.id, item_scopes)
                for item in wave
                if (item_scopes := collect_branch_write_scopes(item))
            ]
            for i, (left_id, left_scopes) in enumerate(scoped_steps):
                for right_id, right_scopes in scoped_steps[i + 1 :]:
                    if scopes_overlap(left_scopes, right_scopes):
                        raise ValueError(
                            f"Overlapping write_scopes in parallel DAG wave: "
                            f"{left_id!r} ({left_scopes}) and {right_id!r} ({right_scopes})"
                        )
    for step in steps:
        if isinstance(step, LoopStep):
            _validate_dag_block(step.steps)
        elif isinstance(step, ParallelStep):
            compute_dag_waves(step.steps)


class FlowDocument(BaseModel):
    """Canonical Intermediate Representation (IR) for a composable agpkg FLOW.md document."""

    model_config = ConfigDict(extra="forbid")

    agpkg_flow: int = 1
    name: str
    description: str = ""
    provenance: str = ""
    harnesses: list[HarnessName] = Field(
        default_factory=lambda: ["claude", "agy", "codex", "dsh", "opencode"],
        min_length=1,
    )
    execution_mode: ExecutionMode = "auto"
    main_entry: str = DEFAULT_MAIN_ENTRY
    main_exit: str = DEFAULT_MAIN_EXIT
    steps: list[FlowStep] = Field(min_length=1)
    hooks: list[HookSpec] = Field(default_factory=list)

    @field_validator("main_entry", mode="before")
    @classmethod
    def _validate_main_entry(cls, v: Any) -> str:
        if v is None:
            return DEFAULT_MAIN_ENTRY
        return _validate_endpoint_label(
            str(v), default=DEFAULT_MAIN_ENTRY, field_name="main_entry"
        )

    @field_validator("main_exit", mode="before")
    @classmethod
    def _validate_main_exit(cls, v: Any) -> str:
        if v is None:
            return DEFAULT_MAIN_EXIT
        return _validate_endpoint_label(
            str(v), default=DEFAULT_MAIN_EXIT, field_name="main_exit"
        )

    @field_validator("execution_mode", mode="before")
    @classmethod
    def _normalize_execution_mode(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip().lower()
        return v

    @field_validator("agpkg_flow")
    @classmethod
    def _validate_schema_version(cls, v: int) -> int:
        if v != FLOW_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported agpkg_flow schema version {v!r}: expected {FLOW_SCHEMA_VERSION}"
            )
        return v

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        return _validate_name_segment(v, "flow name")

    @field_validator("harnesses")
    @classmethod
    def _dedupe_harnesses(cls, v: list[HarnessName]) -> list[HarnessName]:
        seen: list[HarnessName] = []
        for item in v:
            clean = _validate_name_segment(item.strip().lower(), "flow harness")
            if clean not in seen:
                seen.append(clean)
        if not seen:
            raise ValueError("FlowDocument.harnesses must declare at least one harness")
        return seen

    @model_validator(mode="after")
    def _validate_document(self) -> FlowDocument:
        if not self.provenance:
            self.provenance = f"flow::local::{self.name}::main"
        else:
            parts = self.provenance.split("::")
            if len(parts) != 4 or not all(NAME_RE.match(p) for p in parts):
                raise ValueError(
                    f"Invalid flow provenance {self.provenance!r}: "
                    "expected 4-part '<kind>::<source>::<name>::<branch>'"
                )

        all_flow_steps = _walk_steps(self.steps)
        seen_steps: set[str] = set()
        for step in all_flow_steps:
            if step.id in seen_steps:
                raise ValueError(f"Duplicate step id {step.id!r}")
            seen_steps.add(step.id)

        for step in all_flow_steps:
            if not isinstance(step, ParallelStep):
                continue
            for nested_child in _walk_steps(step.steps):
                if isinstance(nested_child, ParallelStep):
                    raise ValueError(
                        f"Nested parallel step {nested_child.id!r} inside parallel step "
                        f"{step.id!r} is unsupported"
                    )
            scoped_branches = [
                (child.id, branch_scopes)
                for child in step.steps
                if (branch_scopes := collect_branch_write_scopes(child))
            ]
            for i, (left_id, left_scopes) in enumerate(scoped_branches):
                for right_id, right_scopes in scoped_branches[i + 1 :]:
                    if scopes_overlap(left_scopes, right_scopes):
                        raise ValueError(
                            f"Overlapping write_scopes in parallel step {step.id!r}: "
                            f"{left_id!r} ({left_scopes}) and "
                            f"{right_id!r} ({right_scopes})"
                        )

        seen_hooks: set[str] = set()
        for hook in self.hooks:
            if hook.id in seen_hooks:
                raise ValueError(f"Duplicate hook id {hook.id!r}")
            seen_hooks.add(hook.id)

        _validate_dag_block(self.steps)

        return self

    def all_steps(self) -> list[FlowStep]:
        """Return all steps in pre-order traversal (including nested loop steps)."""
        return _walk_steps(self.steps)

    def all_refs(self) -> list[FlowRef]:
        """Return every FlowRef referenced across all steps and hooks."""
        refs = _collect_step_refs(self.steps)
        for hook in self.hooks:
            refs.extend(hook.run)
        return refs

    def to_ir_dict(self) -> dict[str, Any]:
        """Serialize FlowDocument to a JSON-compatible IR dictionary."""
        return self.model_dump(mode="json")

    @classmethod
    def from_ir_dict(cls, data: dict[str, Any]) -> FlowDocument:
        """Validate and hydrate a FlowDocument from a JSON IR dictionary."""
        if not isinstance(data, dict):
            raise FlowValidationError("Flow IR payload must be a JSON object")
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            raise FlowValidationError(f"Flow IR validation failed:\n{exc}") from exc
