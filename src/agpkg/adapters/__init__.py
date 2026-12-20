"""Harness adapters for compiling agpkg recipes to all 6 supported harnesses."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from agpkg.errors import RecipeValidationError

if TYPE_CHECKING:
    from agpkg.adapters.base import HarnessAdapter
    from agpkg.schema import HarnessName

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "LEGAL_AGY_MODELS": ("agpkg.adapters.agy", "LEGAL_AGY_MODELS"),
    "LEGAL_AGY_TOOLS": ("agpkg.adapters.agy", "LEGAL_AGY_TOOLS"),
    "AntigravityAdapter": ("agpkg.adapters.agy", "AntigravityAdapter"),
    "map_agy_tools": ("agpkg.adapters.agy", "map_agy_tools"),
    "restore_agy_mcp_config": ("agpkg.adapters.agy", "restore_agy_mcp_config"),
    "HarnessAdapter": ("agpkg.adapters.base", "HarnessAdapter"),
    "MountArtifacts": ("agpkg.adapters.base", "MountArtifacts"),
    "guard_not_home_target": ("agpkg.adapters.base", "guard_not_home_target"),
    "resolve_model": ("agpkg.adapters.base", "resolve_model"),
    "resolve_prompt_source": ("agpkg.adapters.base", "resolve_prompt_source"),
    "restore_json_mcp_config": ("agpkg.adapters.base", "restore_json_mcp_config"),
    "restore_mcp_config": ("agpkg.adapters.base", "restore_mcp_config"),
    "ClaudeCodeAdapter": ("agpkg.adapters.claude", "ClaudeCodeAdapter"),
    "map_claude_tools": ("agpkg.adapters.claude", "map_claude_tools"),
    "CodexAdapter": ("agpkg.adapters.codex", "CodexAdapter"),
    "merge_codex_mcp_config": ("agpkg.adapters.codex", "merge_codex_mcp_config"),
    "render_codex_bootloader_files": ("agpkg.adapters.codex", "render_codex_bootloader_files"),
    "resolve_codex_model": ("agpkg.adapters.codex", "resolve_codex_model"),
    "restore_codex_mcp_config": ("agpkg.adapters.codex", "restore_codex_mcp_config"),
    "DshAdapter": ("agpkg.adapters.dsh", "DshAdapter"),
    "build_dsh_headless_command": ("agpkg.adapters.dsh", "build_dsh_headless_command"),
    "map_dsh_tool_plugins": ("agpkg.adapters.dsh", "map_dsh_tool_plugins"),
    "render_dsh_bootloader_files": ("agpkg.adapters.dsh", "render_dsh_bootloader_files"),
    "resolve_dsh_model": ("agpkg.adapters.dsh", "resolve_dsh_model"),
    "OpenCodeAdapter": ("agpkg.adapters.opencode", "OpenCodeAdapter"),
    "build_opencode_run_command": ("agpkg.adapters.opencode", "build_opencode_run_command"),
    "discover_opencode_bin": ("agpkg.adapters.opencode", "discover_opencode_bin"),
    "map_opencode_permissions": ("agpkg.adapters.opencode", "map_opencode_permissions"),
    "merge_opencode_mcp_config": ("agpkg.adapters.opencode", "merge_opencode_mcp_config"),
    "render_opencode_bootloader_files": (
        "agpkg.adapters.opencode",
        "render_opencode_bootloader_files",
    ),
    "resolve_opencode_model": ("agpkg.adapters.opencode", "resolve_opencode_model"),
    "restore_opencode_mcp_config": ("agpkg.adapters.opencode", "restore_opencode_mcp_config"),
    "scoped_opencode_mcp_config": ("agpkg.adapters.opencode", "scoped_opencode_mcp_config"),
    "CursorAdapter": ("agpkg.adapters.cursor", "CursorAdapter"),
    "build_cursor_exec_command": ("agpkg.adapters.cursor", "build_cursor_exec_command"),
    "discover_cursor_bin": ("agpkg.adapters.cursor", "discover_cursor_bin"),
    "merge_cursor_mcp_config": ("agpkg.adapters.cursor", "merge_cursor_mcp_config"),
    "probe_cursor_status": ("agpkg.adapters.cursor", "probe_cursor_status"),
    "render_cursor_bootloader_files": (
        "agpkg.adapters.cursor",
        "render_cursor_bootloader_files",
    ),
    "resolve_cursor_model": ("agpkg.adapters.cursor", "resolve_cursor_model"),
    "restore_cursor_mcp_config": ("agpkg.adapters.cursor", "restore_cursor_mcp_config"),
    "scoped_cursor_mcp_config": ("agpkg.adapters.cursor", "scoped_cursor_mcp_config"),
}


def __getattr__(name: str) -> Any:
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    value = getattr(importlib.import_module(mod_name), attr_name)
    globals()[name] = value
    return value


def get_adapter(harness: HarnessName) -> HarnessAdapter:
    """Return the HarnessAdapter instance for the requested harness."""
    if harness == "claude":
        from agpkg.adapters.claude import ClaudeCodeAdapter

        return ClaudeCodeAdapter()
    if harness == "agy":
        from agpkg.adapters.agy import AntigravityAdapter

        return AntigravityAdapter()
    if harness == "codex":
        from agpkg.adapters.codex import CodexAdapter

        return CodexAdapter()
    if harness == "dsh":
        from agpkg.adapters.dsh import DshAdapter

        return DshAdapter()
    if harness == "opencode":
        from agpkg.adapters.opencode import OpenCodeAdapter

        return OpenCodeAdapter()
    if harness == "cursor":
        from agpkg.adapters.cursor import CursorAdapter

        return CursorAdapter()
    raise RecipeValidationError(f"Unsupported harness: {harness!r}")


__all__ = [
    "AntigravityAdapter",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "CursorAdapter",
    "DshAdapter",
    "HarnessAdapter",
    "LEGAL_AGY_MODELS",
    "LEGAL_AGY_TOOLS",
    "MountArtifacts",
    "OpenCodeAdapter",
    "build_cursor_exec_command",
    "build_dsh_headless_command",
    "build_opencode_run_command",
    "discover_cursor_bin",
    "discover_opencode_bin",
    "get_adapter",
    "guard_not_home_target",
    "map_agy_tools",
    "map_claude_tools",
    "map_dsh_tool_plugins",
    "map_opencode_permissions",
    "merge_codex_mcp_config",
    "merge_cursor_mcp_config",
    "merge_opencode_mcp_config",
    "probe_cursor_status",
    "render_codex_bootloader_files",
    "render_cursor_bootloader_files",
    "render_dsh_bootloader_files",
    "render_opencode_bootloader_files",
    "resolve_codex_model",
    "resolve_cursor_model",
    "resolve_dsh_model",
    "resolve_model",
    "resolve_opencode_model",
    "resolve_prompt_source",
    "restore_agy_mcp_config",
    "restore_codex_mcp_config",
    "restore_cursor_mcp_config",
    "restore_json_mcp_config",
    "restore_mcp_config",
    "restore_opencode_mcp_config",
    "scoped_cursor_mcp_config",
    "scoped_opencode_mcp_config",
]
