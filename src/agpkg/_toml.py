"""Shared minimal TOML serialization helpers for agpkg."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from agpkg.errors import RecipeValidationError

_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def toml_key(key: str) -> str:
    """Format a TOML key as bare when legal, otherwise as a basic string."""
    return key if _TOML_BARE_KEY_RE.match(key) else toml_basic_string(key)


def toml_basic_string(value: str) -> str:
    """Serialize a single-line TOML basic string (including U+007F DEL escape)."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def toml_string_list(values: Sequence[str], *, multiline: bool = False) -> str:
    """Serialize a sequence of strings as an inline or multiline TOML array."""
    if not values:
        return "[]"
    if multiline:
        inner = ",\n".join(f"  {toml_basic_string(item)}" for item in values)
        return f"[\n{inner},\n]"
    return "[" + ", ".join(toml_basic_string(item) for item in values) + "]"


def toml_value(
    value: Any,
    *,
    wrap_long_lists: bool = False,
    strict: bool = False,
) -> str:
    """Serialize a Python primitive, list, or dict into a valid TOML value."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return toml_basic_string(value)
    if isinstance(value, list):
        if not value:
            return "[]"
        items = [toml_value(item, wrap_long_lists=wrap_long_lists, strict=strict) for item in value]
        inline = f"[{', '.join(items)}]"
        if wrap_long_lists and len(inline) > 88:
            return "[\n" + "".join(f"  {item},\n" for item in items) + "]"
        return inline
    if isinstance(value, dict):
        if not value:
            return "{}"
        pairs = ", ".join(
            f"{toml_key(str(k))} = {toml_value(v, wrap_long_lists=wrap_long_lists, strict=strict)}"
            for k, v in value.items()
        )
        return f"{{ {pairs} }}"
    if strict:
        raise RecipeValidationError(f"Unsupported TOML value type: {type(value).__name__}")
    return toml_basic_string(str(value))
