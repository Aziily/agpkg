"""Declarative composable Flow IR, FlowRef grammar, FLOW.md parser, and canonical formatter."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "detect_flow_cycles": ("agpkg.flow.parser", "detect_flow_cycles"),
    "format_flow_md": ("agpkg.flow.parser", "format_flow_md"),
    "load_flow_md": ("agpkg.flow.parser", "load_flow_md"),
    "parse_flow_md": ("agpkg.flow.parser", "parse_flow_md"),
    "FLOW_SCHEMA_VERSION": ("agpkg.flow.schema", "FLOW_SCHEMA_VERSION"),
    "KNOWN_PROVENANCE_KINDS": ("agpkg.flow.schema", "KNOWN_PROVENANCE_KINDS"),
    "VALID_GATE_OPS": ("agpkg.flow.schema", "VALID_GATE_OPS"),
    "VALID_HARNESSES": ("agpkg.flow.schema", "VALID_HARNESSES"),
    "VALID_HOOK_TRIGGERS": ("agpkg.flow.schema", "VALID_HOOK_TRIGGERS"),
    "VALID_PRIMITIVES": ("agpkg.flow.schema", "VALID_PRIMITIVES"),
    "VALID_TOOL_KINDS": ("agpkg.flow.schema", "VALID_TOOL_KINDS"),
    "AgentStep": ("agpkg.flow.schema", "AgentStep"),
    "ChainStep": ("agpkg.flow.schema", "ChainStep"),
    "ConditionCombinator": ("agpkg.flow.schema", "ConditionCombinator"),
    "ConditionSpec": ("agpkg.flow.schema", "ConditionSpec"),
    "FlowDocument": ("agpkg.flow.schema", "FlowDocument"),
    "FlowRef": ("agpkg.flow.schema", "FlowRef"),
    "FlowStep": ("agpkg.flow.schema", "FlowStep"),
    "GateOp": ("agpkg.flow.schema", "GateOp"),
    "GateStep": ("agpkg.flow.schema", "GateStep"),
    "HookSpec": ("agpkg.flow.schema", "HookSpec"),
    "HookTrigger": ("agpkg.flow.schema", "HookTrigger"),
    "LoopStep": ("agpkg.flow.schema", "LoopStep"),
    "PrimitiveKind": ("agpkg.flow.schema", "PrimitiveKind"),
    "ToolKind": ("agpkg.flow.schema", "ToolKind"),
    "WorkflowStep": ("agpkg.flow.schema", "WorkflowStep"),
    "parse_condition": ("agpkg.flow.schema", "parse_condition"),
    "parse_flow_ref": ("agpkg.flow.schema", "parse_flow_ref"),
    "resolve_flow_ref": ("agpkg.flow.schema", "resolve_flow_ref"),
    "BUILTIN_UPSTREAM_AGENTS": ("agpkg.flow.workspace", "BUILTIN_UPSTREAM_AGENTS"),
    "VALID_SYNC_DIRECTIONS": ("agpkg.flow.workspace", "VALID_SYNC_DIRECTIONS"),
    "auto_sync_flow_file_if_workspace": (
        "agpkg.flow.workspace",
        "auto_sync_flow_file_if_workspace",
    ),
    "build_builtin_catalog": ("agpkg.flow.workspace", "build_builtin_catalog"),
    "init_flow_workspace": ("agpkg.flow.workspace", "init_flow_workspace"),
    "sync_flow_workspace": ("agpkg.flow.workspace", "sync_flow_workspace"),
}


def __getattr__(name: str) -> Any:
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    value = getattr(importlib.import_module(mod_name), attr_name)
    globals()[name] = value
    return value

__all__ = [
    "AgentStep",
    "BUILTIN_UPSTREAM_AGENTS",
    "ChainStep",
    "ConditionCombinator",
    "ConditionSpec",
    "FLOW_SCHEMA_VERSION",
    "FlowDocument",
    "FlowRef",
    "FlowStep",
    "GateOp",
    "GateStep",
    "HookSpec",
    "HookTrigger",
    "KNOWN_PROVENANCE_KINDS",
    "LoopStep",
    "PrimitiveKind",
    "ToolKind",
    "VALID_GATE_OPS",
    "VALID_HARNESSES",
    "VALID_HOOK_TRIGGERS",
    "VALID_PRIMITIVES",
    "VALID_SYNC_DIRECTIONS",
    "VALID_TOOL_KINDS",
    "WorkflowStep",
    "auto_sync_flow_file_if_workspace",
    "build_builtin_catalog",
    "detect_flow_cycles",
    "format_flow_md",
    "init_flow_workspace",
    "load_flow_md",
    "parse_condition",
    "parse_flow_md",
    "parse_flow_ref",
    "resolve_flow_ref",
    "sync_flow_workspace",
]
