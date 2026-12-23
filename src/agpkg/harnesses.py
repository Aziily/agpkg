"""Pluggable external harness registry under $AGPKG_HOME/harnesses.json.

Allows users to register any custom CLI harness (e.g. local agent wrappers,
self-hosted bridges) without editing agpkg core or storing raw secrets on disk.
All registry persistence uses 0600 atomic writes and refuses plaintext secrets.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.paths import (
    atomic_write_private_text,
    dedupe_preserve_order,
    ensure_agpkg_layout,
    get_agpkg_home,
    sanitize_json_value,
)
from agpkg.profiles import _ENV_VAR_NAME_RE, _LIKELY_RAW_SECRET_RE
from agpkg.redaction import redact_secrets
from agpkg.schema import BUILTIN_HARNESSES, NAME_RE, BuiltinHarnessName, ModelTier

ALLOWED_ARGV_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "{prompt}",
        "{model}",
        "{workspace}",
        "{harness_home}",
        "{run_id}",
        "{boot_doc}",
        "{run_dir}",
    }
)
ALLOWED_ENV_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "{harness_home}",
        "{workspace}",
        "{run_id}",
    }
)
_SHELL_META_CHARS = frozenset(";&|><$`\\!(){}[]*?~'\"")
_PLACEHOLDER_TOKEN_RE = re.compile(r"(?<!\$)\{[^{}]*\}")
_DOTTED_PATH_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")

RESERVED_ISOLATION_ENV_VARS: frozenset[str] = frozenset(
    {
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "DSH_HOME",
        "DSH_AGENTS_HOME",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "GEMINI_CLI_HOME",
        "AGY_ISOLATED_HOME",
        "PATH",
        "AGPKG_HOME",
        "AGPKG_SANDBOX",
        "AGPKG_BRIDGE_TOKEN",
    }
)
_SENSITIVE_ENV_NAME_RE = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL)(?:$|_)",
    re.IGNORECASE,
)
_PROVIDER_ENDPOINT_ENV_RE = re.compile(
    r"(?:^|_)(?:BASE_URL|API_BASE|API_URL|ENDPOINT)(?:$|_)",
    re.IGNORECASE,
)
_SENSITIVE_FLAG_NAME_RE = re.compile(
    r"^--?(?:api[-_]?key|apikey|auth[-_]?token|access[-_]?token|refresh[-_]?token|"
    r"bearer[-_]?token|token|secret|password|passwd|credential|auth)$",
    re.IGNORECASE,
)
_SENSITIVE_FLAG_KV_RE = re.compile(
    r"^(--?(?:api[-_]?key|apikey|auth[-_]?token|access[-_]?token|refresh[-_]?token|"
    r"bearer[-_]?token|token|secret|password|passwd|credential|auth))=(.+)$",
    re.IGNORECASE,
)
_SENSITIVE_HEADER_RE = re.compile(
    r"^\s*(authorization|proxy-authorization|x-api-key|x-auth-token|api-key|cookie)\s*[:=]\s*(.+)$",
    re.IGNORECASE,
)
_HEADER_ARG_PREFIX_RE = re.compile(r"^(?:-H|--header=|--header\s+)(.+)$", re.IGNORECASE)
_ENV_VAR_REF_RE = re.compile(r"^(?:\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})$")
_EMBEDDED_SECRET_RE = re.compile(
    r"(?i)(?:"
    r"\bsk-[A-Za-z0-9_-]{8,}"
    r"|\bgh[opusr]_[A-Za-z0-9_]{12,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{12,}"
    r"|\bAIza[0-9A-Za-z_-]{10,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{8,}"
    r"|\bbearer\s+[A-Za-z0-9._-]{8,}"
    r"|https?://[^/\s:@]+:[^/\s@]+@"
    r")"
)
_INLINE_SENSITIVE_ASSIGN_RE = re.compile(
    r"""(?i)(?:^|\s|["'])[A-Z0-9_]*(?:API_KEY|AUTH_TOKEN|SECRET|PASSWORD|CREDENTIAL)\s*=\s*(?!\$|\{)\S+"""
)
_PROBE_SAFE_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "COLORTERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "UV_PYTHON",
)


HARNESS_NPM_SPECS: dict[str, dict[str, str]] = {
    "dsh": {"package": "@deepseek-ai/dsh", "bin": "dsh"},
    "claude": {"package": "@anthropic-ai/claude-code", "bin": "claude"},
    "codex": {"package": "@openai/codex", "bin": "codex"},
    "opencode": {"package": "opencode-ai", "bin": "opencode"},
}
STANDALONE_HARNESSES: tuple[str, ...] = (*HARNESS_NPM_SPECS.keys(), "agy")
AGY_INSTALL_SCRIPT_URL = "https://antigravity.google/cli/install.sh"
_AGY_INSTALL_SCRIPT_MAX_BYTES = 5 * 1024 * 1024
_NPM_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_POSIX_DQ_UNSAFE_CHARS = frozenset('"$`\\\n\r\x00')


def _standard_user_bin_dirs() -> tuple[Path, ...]:
    """Trusted user/macOS standard binary directories checked even under minimal GUI PATH."""
    return (
        Path.home() / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    )


def has_likely_raw_secret(text: str) -> bool:
    """Return True when text contains raw token prefixes, bearer headers, or embedded creds."""
    stripped = text.strip()
    if not stripped:
        return False
    return bool(
        _LIKELY_RAW_SECRET_RE.match(stripped)
        or _EMBEDDED_SECRET_RE.search(stripped)
        or _INLINE_SENSITIVE_ASSIGN_RE.search(stripped)
    )


def _has_control_or_newline(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _is_safe_credential_ref(val: str, *, allow_placeholders: bool) -> bool:
    stripped = val.strip()
    if not stripped:
        return False
    if _ENV_VAR_REF_RE.match(stripped):
        return True
    return bool(allow_placeholders and stripped in ALLOWED_ARGV_PLACEHOLDERS)


def _check_sensitive_header_arg(val: str, *, field_name: str) -> None:
    cand = val.strip()
    pref = _HEADER_ARG_PREFIX_RE.match(cand)
    if pref:
        cand = pref.group(1).strip()
    match = _SENSITIVE_HEADER_RE.match(cand)
    if not match:
        if cand.lower().startswith("authorization"):
            raise ValueError(
                f"Refusing opaque authorization header in {field_name}; "
                "reference an env var like $MY_TOKEN via auth_env_vars instead."
            )
        return
    hdr_name = match.group(1)
    hdr_val = match.group(2).strip()
    if hdr_val.lower().startswith(("bearer ", "basic ")):
        _, _, hdr_val = hdr_val.partition(" ")
        hdr_val = hdr_val.strip()
    if not _ENV_VAR_REF_RE.match(hdr_val):
        raise ValueError(
            f"Refusing opaque credential literal in {field_name} header {hdr_name!r}; "
            "reference an env var like $MY_TOKEN via auth_env_vars instead."
        )


def validate_model_identifier(
    value: str | None,
    *,
    field_name: str = "model",
) -> str | None:
    """Validate optional model ID (rejects spaces, leading '-', control chars, secrets)."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if (
        cleaned.startswith("-")
        or any(ch.isspace() for ch in cleaned)
        or _has_control_or_newline(cleaned)
    ):
        raise RecipeValidationError(
            f"Invalid {field_name}: must be non-empty without spaces, leading '-', or control chars"
        )
    if has_likely_raw_secret(cleaned):
        raise RecipeValidationError(
            f"Refusing to persist or forward a raw secret token inside {field_name}"
        )
    return cleaned


def _validate_placeholders(text: str, allowed: frozenset[str], *, field_name: str) -> None:
    if _has_control_or_newline(text):
        raise ValueError(f"{field_name} must not contain control characters or newlines")
    if has_likely_raw_secret(text):
        raise ValueError(f"Refusing to persist raw secret token inside {field_name}")
    stripped = _PLACEHOLDER_TOKEN_RE.sub("", re.sub(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}", "", text))
    if "{" in stripped or "}" in stripped:
        raise ValueError(f"Malformed or nested braces in {field_name}")
    for token in _PLACEHOLDER_TOKEN_RE.findall(text):
        if token not in allowed:
            known = ", ".join(sorted(allowed))
            raise ValueError(
                f"Unknown placeholder in {field_name}; allowed: {known}"
            )


def _validate_argv_sequence(
    items: list[str],
    *,
    field_name: str,
    check_placeholders: bool,
) -> list[str]:
    out: list[str] = []
    for idx, item in enumerate(items):
        if check_placeholders:
            _validate_placeholders(item, ALLOWED_ARGV_PLACEHOLDERS, field_name=field_name)
        else:
            if _has_control_or_newline(item):
                raise ValueError(f"{field_name} must not contain control characters or newlines")
            if has_likely_raw_secret(item):
                raise ValueError(f"Refusing to store raw secret token in {field_name}")
        _check_sensitive_header_arg(item, field_name=field_name)
        kv_match = _SENSITIVE_FLAG_KV_RE.match(item.strip())
        if kv_match:
            flag_name, flag_val = kv_match.group(1), kv_match.group(2)
            if not _is_safe_credential_ref(flag_val, allow_placeholders=check_placeholders):
                raise ValueError(
                    f"Refusing opaque credential literal in {field_name} flag {flag_name!r}; "
                    "pass credential env var names via auth_env_vars instead."
                )
        if idx > 0:
            prev = items[idx - 1].strip()
            if _SENSITIVE_FLAG_NAME_RE.match(prev):
                if not _is_safe_credential_ref(item, allow_placeholders=check_placeholders):
                    raise ValueError(
                        f"Refusing opaque credential argument after {prev!r} in {field_name}; "
                        "pass credential env var names via auth_env_vars instead."
                    )
            elif prev.lower() in ("-h", "--header"):
                hdr_match = _SENSITIVE_HEADER_RE.match(item)
                if not hdr_match:
                    stripped = item.strip()
                    if stripped.lower().startswith("authorization"):
                        raise ValueError(
                            f"Refusing opaque authorization header in {field_name}; "
                            "reference $ENV_VAR via auth_env_vars instead."
                        )
        out.append(item)
    return out


def format_sanitized_validation_error(
    exc: ValidationError,
    *,
    prefix: str = "Invalid custom harness specification",
) -> str:
    """Format Pydantic ValidationError using field locations and messages only (no input_value)."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        loc = ".".join(str(seg) for seg in err.get("loc", ())) or "spec"
        msg = redact_secrets(str(err.get("msg") or "validation failed")).strip()
        parts.append(f"{loc}: {msg}")
    if not parts:
        return prefix
    return f"{prefix}: {'; '.join(parts)}"


class CustomHarnessSpec(BaseModel):
    """Declarative custom CLI harness definition (zero plaintext secrets)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    transport: Literal["cli"] = "cli"
    isolation_mode: Literal["ephemeral-run", "persistent-local"] = "ephemeral-run"
    base_harness: BuiltinHarnessName | Literal["custom"] = "custom"
    binary: str
    argv_template: list[str]
    readonly_args: list[str] = Field(default_factory=list)
    write_args: list[str] = Field(default_factory=list)
    auth_env_vars: list[str] = Field(default_factory=list)
    env_overrides: dict[str, str] = Field(default_factory=dict)
    output_format: Literal["text", "json", "jsonl"] = "text"
    result_json_path: str = ""
    fast_model: str = ""
    balanced_model: str = ""
    strong_model: str = ""
    version_args: list[str] = Field(default_factory=lambda: ["--version"])
    description: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not NAME_RE.match(cleaned):
            raise ValueError(f"Invalid harness name: must match {NAME_RE.pattern}")
        if cleaned in BUILTIN_HARNESSES:
            raise ValueError(
                f"Harness name {cleaned!r} is reserved for a built-in harness"
            )
        return cleaned

    @field_validator("binary")
    @classmethod
    def _validate_binary(cls, v: str) -> str:
        cleaned = v.strip()
        if (
            not cleaned
            or cleaned.startswith("-")
            or _has_control_or_newline(cleaned)
            or any(ch in _SHELL_META_CHARS for ch in cleaned)
        ):
            raise ValueError(
                "Invalid harness binary: must be a clean executable name or path "
                "without spaces, leading '-', control characters, or shell metacharacters"
            )
        if any(ch.isspace() for ch in cleaned):
            cand = Path(cleaned)
            has_invalid_ws = (
                not cand.is_absolute()
                or any(ch != " " and ch.isspace() for ch in cleaned)
                or ".." in cand.parts
                or " -" in cleaned
                or any(ch.isspace() for ch in cand.name)
            )
            if has_invalid_ws:
                raise ValueError(
                    "Invalid harness binary: spaces are only permitted in directory names "
                    "of a clean absolute executable path"
                )
        if has_likely_raw_secret(cleaned):
            raise ValueError("Refusing to store a raw secret token as harness binary")
        return cleaned

    @field_validator("argv_template", "readonly_args", "write_args")
    @classmethod
    def _validate_argv_items(cls, v: list[str], info: Any) -> list[str]:
        return _validate_argv_sequence(
            v,
            field_name=str(info.field_name),
            check_placeholders=True,
        )

    @field_validator("version_args")
    @classmethod
    def _validate_version_args(cls, v: list[str]) -> list[str]:
        return _validate_argv_sequence(
            v,
            field_name="version_args",
            check_placeholders=False,
        )

    @field_validator("description")
    @classmethod
    def _validate_description(cls, v: str) -> str:
        if _has_control_or_newline(v):
            raise ValueError("description must not contain control characters or newlines")
        if has_likely_raw_secret(v):
            raise ValueError("Refusing to persist raw secret token inside description")
        return v

    @field_validator("auth_env_vars")
    @classmethod
    def _validate_auth_env_vars(cls, v: list[str]) -> list[str]:
        cleaned_list: list[str] = []
        for raw in v:
            cleaned = raw.strip()
            if not cleaned:
                continue
            if has_likely_raw_secret(cleaned):
                raise ValueError(
                    "Refusing to persist a raw secret/API key in harnesses.json; "
                    "pass the environment variable NAME (e.g. MY_AGENT_API_KEY), never the value."
                )
            if not _ENV_VAR_NAME_RE.match(cleaned):
                raise ValueError(
                    f"Invalid auth_env_vars entry: must match {_ENV_VAR_NAME_RE.pattern}"
                )
            cleaned_list.append(cleaned)
        return dedupe_preserve_order(cleaned_list)

    @field_validator("env_overrides")
    @classmethod
    def _validate_env_overrides(cls, v: dict[str, str]) -> dict[str, str]:
        cleaned_map: dict[str, str] = {}
        for raw_key, raw_val in v.items():
            key = raw_key.strip()
            if not _ENV_VAR_NAME_RE.match(key):
                raise ValueError(
                    f"Invalid env_overrides key: must match {_ENV_VAR_NAME_RE.pattern}"
                )
            if key.upper() in RESERVED_ISOLATION_ENV_VARS:
                raise ValueError(
                    f"Refusing to override isolation-reserved environment variable {key!r}"
                )
            if _SENSITIVE_ENV_NAME_RE.search(key):
                raise ValueError(
                    f"Refusing sensitive variable name {key!r} in env_overrides; "
                    "pass credential env var NAMES via auth_env_vars instead."
                )
            if _PROVIDER_ENDPOINT_ENV_RE.search(key):
                raise ValueError(
                    f"Refusing provider endpoint variable {key!r} in env_overrides; "
                    "configure provider endpoints via `agpkg profile` instead."
                )
            _validate_placeholders(
                raw_val,
                ALLOWED_ENV_PLACEHOLDERS,
                field_name=f"env_overrides[{key!r}]",
            )
            cleaned_map[key] = raw_val
        return cleaned_map

    @field_validator("result_json_path")
    @classmethod
    def _validate_result_json_path(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            return ""
        if not _DOTTED_PATH_RE.match(cleaned):
            raise ValueError(
                "Invalid result_json_path: expected dotted field path like 'result' or 'data.text'"
            )
        return cleaned

    @field_validator("fast_model", "balanced_model", "strong_model")
    @classmethod
    def _validate_optional_model(cls, v: str) -> str:
        try:
            validated = validate_model_identifier(v, field_name="model identifier")
        except RecipeValidationError as exc:
            raise ValueError(str(exc)) from exc
        return validated or ""

    @model_validator(mode="after")
    def _validate_effective_argvs(self) -> CustomHarnessSpec:
        for mode_label, extra in (
            ("readonly_args", self.readonly_args),
            ("write_args", self.write_args),
        ):
            _validate_argv_sequence(
                [*self.argv_template, *extra],
                field_name=f"effective_argv({mode_label})",
                check_placeholders=True,
            )
        return self

    def model_for_tier(self, tier: ModelTier) -> str:
        tier_map = {
            "fast": self.fast_model,
            "balanced": self.balanced_model,
            "strong": self.strong_model,
        }
        chosen = tier_map.get(tier, "")
        if chosen:
            return chosen
        return self.balanced_model or self.fast_model or self.strong_model or "default"


class HarnessesStore(BaseModel):
    """Persisted registry of user-defined custom harnesses ($AGPKG_HOME/harnesses.json)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    harnesses: dict[str, CustomHarnessSpec] = Field(default_factory=dict)


def get_harnesses_path(agpkg_home: Path | None = None) -> Path:
    root = ensure_agpkg_layout(agpkg_home)
    return root / "harnesses.json"


def _validate_custom_harness_name(name: str) -> str:
    cleaned = name.strip().lower()
    if not NAME_RE.match(cleaned):
        raise AgpkgError(f"Invalid custom harness name {name!r}: must match {NAME_RE.pattern}")
    if cleaned in BUILTIN_HARNESSES:
        raise AgpkgError(f"Harness name {cleaned!r} is reserved for a built-in harness")
    return cleaned


def get_harnesses_root_dir(agpkg_home: Path | None = None) -> Path:
    return get_agpkg_home(agpkg_home) / "harnesses"


def _get_managed_harness_dir(name: str, agpkg_home: Path | None = None) -> Path:
    cleaned = name.strip().lower()
    if not cleaned or not NAME_RE.match(cleaned):
        raise AgpkgError(f"Invalid harness directory name {name!r}: must match {NAME_RE.pattern}")
    return get_harnesses_root_dir(agpkg_home) / cleaned


def get_isolated_harness_dir(name: str, agpkg_home: Path | None = None) -> Path:
    cleaned = _validate_custom_harness_name(name)
    return get_harnesses_root_dir(agpkg_home) / cleaned


def get_isolated_harness_bin_dir(name: str, agpkg_home: Path | None = None) -> Path:
    return get_isolated_harness_dir(name, agpkg_home) / "bin"


def get_isolated_harness_home_dir(name: str, agpkg_home: Path | None = None) -> Path:
    return get_isolated_harness_dir(name, agpkg_home) / "home"


def _assert_no_symlink_components(path: Path, *, root: Path | None = None) -> None:
    if path.is_symlink():
        raise AgpkgError(f"Refusing symlinked isolated harness path: {path}")
    if root is not None:
        if root.is_symlink():
            raise AgpkgError(f"Refusing symlinked isolated harness root: {root}")
        resolved_root = root.resolve()
        try:
            rel = path.relative_to(root)
        except ValueError:
            resolved_cand = path.resolve()
            if not resolved_cand.is_relative_to(resolved_root):
                raise AgpkgError(
                    f"Isolated harness path {path} escapes root {resolved_root}"
                ) from None
            rel = resolved_cand.relative_to(resolved_root)
        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise AgpkgError(f"Refusing symlinked isolated harness component: {cur}")


def _ensure_private_dir(path: Path, *, root: Path | None = None) -> Path:
    _assert_no_symlink_components(path, root=root)
    if root is not None:
        cur = root
        _assert_no_symlink_components(cur)
        cur.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(cur, 0o700)
        for part in path.relative_to(root).parts:
            cur = cur / part
            if cur.is_symlink():
                raise AgpkgError(f"Refusing symlinked isolated harness component: {cur}")
            cur.mkdir(mode=0o700, exist_ok=True)
            os.chmod(cur, 0o700)
        resolved = path.resolve()
        if not resolved.is_relative_to(root.resolve()):
            raise AgpkgError(f"Isolated harness directory escaped root {root}: {resolved}")
        return path
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _managed_isolated_binary_candidates(
    harness_name: str,
    harnesses_root: Path,
) -> list[tuple[Path, list[str]]]:
    cleaned = harness_name.strip().lower()
    if cleaned.endswith("-local") and len(cleaned) > 6:
        base_name = cleaned[:-6]
        base_bin = HARNESS_NPM_SPECS.get(base_name, {}).get("bin", base_name)
        return [
            (harnesses_root / cleaned / "bin", [base_bin, cleaned]),
            (harnesses_root / base_name / "bin", [base_bin, cleaned]),
        ]
    base_bin = HARNESS_NPM_SPECS.get(cleaned, {}).get("bin", cleaned)
    return [
        (harnesses_root / cleaned / "bin", [base_bin]),
        (harnesses_root / f"{cleaned}-local" / "bin", [base_bin, f"{cleaned}-local"]),
    ]


def resolve_managed_isolated_binary(
    harness_name: str,
    agpkg_home: Path | None = None,
) -> Path | None:
    """Resolve $AGPKG_HOME/harnesses/<name>/bin/<name> or <name>-local/bin/<name> safely."""
    cleaned = (harness_name or "").strip().lower()
    if not cleaned or not NAME_RE.match(cleaned):
        return None
    harnesses_root = get_harnesses_root_dir(agpkg_home)
    if (
        harnesses_root.is_symlink()
        or not harnesses_root.is_dir()
        or not _has_no_symlink_ancestors(harnesses_root)
    ):
        return None

    for bin_dir, bin_names in _managed_isolated_binary_candidates(cleaned, harnesses_root):
        harness_dir = bin_dir.parent
        if not (
            _is_non_symlink_under_root(harness_dir, harnesses_root)
            and _is_non_symlink_under_root(bin_dir, harnesses_root)
            and bin_dir.is_dir()
        ):
            continue
        resolved_bin_dir = bin_dir.resolve()
        for bin_name in dedupe_preserve_order(bin_names):
            cand = bin_dir / bin_name
            if not _is_non_symlink_under_root(cand, harnesses_root) or not _is_exec(cand):
                continue
            resolved_cand = cand.resolve()
            if resolved_cand.is_relative_to(resolved_bin_dir):
                return resolved_cand
    return None


def resolve_managed_isolated_home(
    harness_name: str,
    agpkg_home: Path | None = None,
    *,
    create: bool = False,
) -> Path | None:
    """Resolve the private 0700 `home/` paired with a managed isolated binary, if installed."""
    managed_bin = resolve_managed_isolated_binary(harness_name, agpkg_home=agpkg_home)
    if managed_bin is None:
        return None
    root_dir = get_harnesses_root_dir(agpkg_home)
    harness_dir = managed_bin.parent.parent
    home_dir = harness_dir / "home"
    if not _is_non_symlink_under_root(home_dir, root_dir):
        raise AgpkgError(f"Refusing symlinked isolated harness home path: {home_dir}")
    if create:
        _ensure_private_dir(root_dir)
        _ensure_private_dir(harness_dir, root=root_dir)
        _ensure_private_dir(home_dir, root=root_dir)
        for xdg_sub in ("config", "cache", "data", "state"):
            _ensure_private_dir(home_dir / ".xdg" / xdg_sub, root=home_dir)
    return home_dir


def resolve_effective_harness_home(
    spec: CustomHarnessSpec | None,
    run_dir: Path,
    *,
    agpkg_home: Path | None = None,
    create: bool = True,
    harness_name: str | None = None,
) -> Path:
    """Resolve effective isolated HOME directory based on spec or managed isolated install."""
    if spec is not None and spec.isolation_mode == "persistent-local":
        root_dir = get_harnesses_root_dir(agpkg_home)
        harness_home = get_isolated_harness_home_dir(spec.name, agpkg_home)
        harness_dir = get_isolated_harness_dir(spec.name, agpkg_home)
        bin_dir = get_isolated_harness_bin_dir(spec.name, agpkg_home)
        # If `<name>-local` wraps a managed standalone install under harnesses/<base>/bin/,
        # share that managed install's `home/` so both `<base>` and `<base>-local` align.
        if spec.base_harness in BUILTIN_HARNESSES:
            managed_base_dir = _get_managed_harness_dir(spec.base_harness, agpkg_home)
            managed_bin_dir = managed_base_dir / "bin"
            raw_bin = Path(spec.binary).expanduser()
            if (
                raw_bin.is_absolute()
                and managed_bin_dir.is_dir()
                and _is_non_symlink_under_root(managed_bin_dir, root_dir)
                and raw_bin.resolve().is_relative_to(managed_bin_dir.resolve())
            ):
                harness_dir = managed_base_dir
                bin_dir = managed_bin_dir
                harness_home = harness_dir / "home"
        if create:
            _ensure_private_dir(root_dir)
            _ensure_private_dir(harness_dir, root=root_dir)
            _ensure_private_dir(bin_dir, root=root_dir)
            _ensure_private_dir(harness_home, root=root_dir)
            for xdg_sub in ("config", "cache", "data", "state"):
                _ensure_private_dir(harness_home / ".xdg" / xdg_sub, root=harness_home)
        return harness_home

    if spec is None and harness_name:
        managed_home = resolve_managed_isolated_home(
            harness_name, agpkg_home=agpkg_home, create=create
        )
        if managed_home is not None:
            return managed_home

    harness_home = run_dir / "harness-home"
    if create:
        _ensure_private_dir(harness_home, root=run_dir)
        for xdg_sub in ("config", "cache", "data", "state"):
            _ensure_private_dir(harness_home / ".xdg" / xdg_sub, root=harness_home)
    return harness_home


@contextlib.contextmanager
def _harnesses_file_lock(agpkg_home: Path | None = None) -> Iterator[None]:
    root = ensure_agpkg_layout(agpkg_home)
    lock_path = root / ".harnesses.lock"
    if lock_path.is_symlink():
        raise AgpkgError(f"Refusing symlinked harnesses lock file: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _read_harnesses_store_unlocked(path: Path) -> HarnessesStore:
    if path.is_symlink():
        raise AgpkgError(f"Refusing symlinked harnesses registry: {path}")
    if not path.is_file():
        return HarnessesStore()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return HarnessesStore.model_validate(raw)
    except ValidationError as exc:
        raise AgpkgError(
            format_sanitized_validation_error(
                exc,
                prefix=f"Failed to load custom harnesses from {path}",
            )
        ) from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AgpkgError(f"Failed to load custom harnesses from {path}: {exc}") from exc


def load_harnesses_store(agpkg_home: Path | None = None) -> HarnessesStore:
    """Load $AGPKG_HOME/harnesses.json safely (returns empty store if absent)."""
    path = get_agpkg_home(agpkg_home) / "harnesses.json"
    if path.is_symlink():
        raise AgpkgError(f"Refusing symlinked harnesses registry: {path}")
    if not path.is_file():
        return HarnessesStore()
    with _harnesses_file_lock(agpkg_home):
        return _read_harnesses_store_unlocked(path)


def _save_harnesses_store(store: HarnessesStore, agpkg_home: Path | None = None) -> Path:
    path = get_harnesses_path(agpkg_home)
    if path.is_symlink():
        raise AgpkgError(f"Refusing symlinked harnesses registry: {path}")
    sanitized = sanitize_json_value(store.model_dump(mode="json"))
    payload = json.dumps(sanitized, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    atomic_write_private_text(path, payload)
    return path


def register_custom_harness(
    spec: CustomHarnessSpec | dict[str, Any],
    *,
    force: bool = False,
    agpkg_home: Path | None = None,
) -> CustomHarnessSpec:
    """Validate and register a custom CLI harness in $AGPKG_HOME/harnesses.json."""
    try:
        validated = (
            spec
            if isinstance(spec, CustomHarnessSpec)
            else CustomHarnessSpec.model_validate(spec)
        )
    except ValidationError as exc:
        raise AgpkgError(format_sanitized_validation_error(exc)) from exc

    with _harnesses_file_lock(agpkg_home):
        path = get_harnesses_path(agpkg_home)
        store = _read_harnesses_store_unlocked(path)
        if validated.name in store.harnesses and not force:
            raise AgpkgError(
                f"Custom harness {validated.name!r} already exists. Pass force=True to overwrite."
            )
        store.harnesses[validated.name] = validated
        _save_harnesses_store(store, agpkg_home)
    return validated


def remove_custom_harness(name: str, *, agpkg_home: Path | None = None) -> bool:
    """Remove a custom harness from $AGPKG_HOME/harnesses.json."""
    cleaned = name.strip().lower()
    if cleaned in BUILTIN_HARNESSES:
        raise AgpkgError(f"Cannot remove built-in harness {cleaned!r}")
    with _harnesses_file_lock(agpkg_home):
        path = get_harnesses_path(agpkg_home)
        store = _read_harnesses_store_unlocked(path)
        if cleaned not in store.harnesses:
            raise AgpkgError(f"Custom harness {cleaned!r} is not registered")
        del store.harnesses[cleaned]
        _save_harnesses_store(store, agpkg_home)
    return True


def get_custom_harness(
    name: str,
    *,
    agpkg_home: Path | None = None,
) -> CustomHarnessSpec | None:
    """Return a registered CustomHarnessSpec by name, or None if not registered."""
    cleaned = name.strip().lower()
    if not cleaned or cleaned in BUILTIN_HARNESSES:
        return None
    store = load_harnesses_store(agpkg_home)
    return store.harnesses.get(cleaned)


def _is_exec(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


_SYSTEM_ROOT_SYMLINK_DIRS: frozenset[str] = frozenset({"/var", "/tmp", "/etc"})


def _has_no_symlink_ancestors(path: Path) -> bool:
    """Return True if `path` and ancestors (ignoring macOS /var,/tmp,/etc) are non-symlinks."""
    cur = Path(os.path.abspath(str(path)))
    while True:
        if str(cur) not in _SYSTEM_ROOT_SYMLINK_DIRS and cur.is_symlink():
            return False
        parent = cur.parent
        if parent == cur:
            return True
        cur = parent


def _is_non_symlink_under_root(path: Path, root: Path) -> bool:
    try:
        _assert_no_symlink_components(path, root=root)
        return True
    except AgpkgError:
        return False


def is_trusted_executable_path(
    candidate: Path,
    *,
    workspace_root: Path | None = None,
    agpkg_home: Path | None = None,
    trust_workspace_bins: bool = False,
) -> bool:
    """Return True if `candidate` is in a trusted location (never repo/cwd wrappers)."""
    cand = candidate.expanduser()
    if not cand.is_absolute() or not _is_exec(cand):
        return False
    try:
        resolved = cand.resolve()
        logical = Path(os.path.abspath(str(cand)))
    except OSError:
        return False

    harnesses_root = get_harnesses_root_dir(agpkg_home).resolve()
    in_isolated_harnesses = resolved.is_relative_to(harnesses_root) or logical.is_relative_to(
        harnesses_root
    )
    if in_isolated_harnesses:
        return (
            _is_non_symlink_under_root(cand, harnesses_root)
            and resolved.is_relative_to(harnesses_root)
        )

    if workspace_root is not None:
        ws_resolved = workspace_root.resolve()
        if resolved.is_relative_to(ws_resolved) or logical.is_relative_to(ws_resolved):
            return trust_workspace_bins

    if not trust_workspace_bins:
        cwd_resolved = Path.cwd().resolve()
        if resolved.is_relative_to(cwd_resolved) or logical.is_relative_to(cwd_resolved):
            return False
    return _has_no_symlink_ancestors(cand.parent)


_DEFAULT_SAFE_SYSTEM_PATH = "/usr/bin:/bin"


def trusted_search_path(
    *,
    workspace_root: Path | None = None,
    agpkg_home: Path | None = None,
    trust_workspace_bins: bool = False,
    raw_path: str | None = None,
    fallback_system_path: bool = True,
    include_standard_bins: bool | None = None,
) -> str:
    """Filter PATH to canonical non-symlink directories outside untrusted workspace/cwd trees."""
    source = os.environ.get("PATH", "") if raw_path is None else raw_path
    append_std = (raw_path is None) if include_standard_bins is None else include_standard_bins
    ws_resolved = workspace_root.resolve() if workspace_root is not None else None
    cwd_resolved = Path.cwd().resolve()
    harnesses_root = get_harnesses_root_dir(agpkg_home).resolve()
    kept: list[str] = []
    seen: set[str] = set()

    def _consider_dir(cand_dir: Path) -> None:
        if not cand_dir.is_absolute():
            return
        try:
            resolved = cand_dir.resolve()
        except OSError:
            return
        resolved_str = str(resolved)
        if resolved_str in seen:
            return
        if resolved.is_relative_to(harnesses_root):
            if _is_non_symlink_under_root(cand_dir, harnesses_root):
                seen.add(resolved_str)
                kept.append(resolved_str)
            return
        if not _has_no_symlink_ancestors(cand_dir):
            return
        if (
            ws_resolved is not None
            and not trust_workspace_bins
            and resolved.is_relative_to(ws_resolved)
        ):
            return
        if not trust_workspace_bins and resolved.is_relative_to(cwd_resolved):
            return
        seen.add(resolved_str)
        kept.append(resolved_str)

    for raw_entry in source.split(os.pathsep):
        entry = raw_entry.strip()
        if not entry:
            continue
        _consider_dir(Path(entry).expanduser())

    if append_std:
        for std_dir in _standard_user_bin_dirs():
            if std_dir.is_dir():
                _consider_dir(std_dir)

    if kept:
        return os.pathsep.join(kept)
    if not fallback_system_path:
        return ""
    sys_dirs = [d for d in ("/usr/bin", "/bin") if os.path.isdir(d)]
    return os.pathsep.join(sys_dirs) if sys_dirs else _DEFAULT_SAFE_SYSTEM_PATH


def resolve_custom_harness_binary(
    spec: CustomHarnessSpec,
    *,
    workspace_root: Path | None = None,
    agpkg_home: Path | None = None,
) -> tuple[str | None, list[str]]:
    """Resolve executable path for a registered custom harness without trusting workspace bins."""
    checked: list[str] = []
    raw_bin = spec.binary.strip()
    bin_basename = Path(raw_bin).name

    # 0. Highest priority: isolated per-harness local bin/ ($AGPKG_HOME/harnesses/<name>/bin/).
    harnesses_root = get_harnesses_root_dir(agpkg_home)
    local_bin_dir = get_isolated_harness_bin_dir(spec.name, agpkg_home)
    if (
        not harnesses_root.is_symlink()
        and _is_non_symlink_under_root(local_bin_dir, harnesses_root)
        and local_bin_dir.is_dir()
    ):
        local_candidates = [local_bin_dir / bin_basename]
        if spec.name != bin_basename:
            local_candidates.append(local_bin_dir / spec.name)
        for local_cand in local_candidates:
            checked.append(str(local_cand))
            if (
                _is_non_symlink_under_root(local_cand, harnesses_root)
                and _is_exec(local_cand)
            ):
                resolved_local = local_cand.resolve()
                if resolved_local.is_relative_to(local_bin_dir.resolve()):
                    return str(resolved_local), checked

    cand_path = Path(raw_bin).expanduser()
    if cand_path.is_absolute():
        checked.append(str(cand_path))
        if is_trusted_executable_path(
            cand_path,
            workspace_root=workspace_root,
            agpkg_home=agpkg_home,
        ):
            return str(cand_path.resolve()), checked
        return None, checked

    if "/" in raw_bin or "\\" in raw_bin:
        # Relative path binaries are only trusted inside the isolated harness bin dir.
        isolated_rel = local_bin_dir / raw_bin
        checked.append(str(isolated_rel))
        if (
            not harnesses_root.is_symlink()
            and _is_non_symlink_under_root(local_bin_dir, harnesses_root)
            and _is_non_symlink_under_root(isolated_rel, harnesses_root)
            and local_bin_dir.is_dir()
            and _is_exec(isolated_rel)
        ):
            resolved_rel = isolated_rel.resolve()
            if resolved_rel.is_relative_to(local_bin_dir.resolve()):
                return str(resolved_rel), checked
        return None, checked

    checked.append(raw_bin)
    safe_path = trusted_search_path(
        workspace_root=workspace_root,
        agpkg_home=agpkg_home,
        fallback_system_path=False,
    )
    resolved = shutil.which(raw_bin, path=safe_path) if safe_path else None
    if resolved and is_trusted_executable_path(
        Path(resolved),
        workspace_root=workspace_root,
        agpkg_home=agpkg_home,
    ):
        return str(Path(resolved).resolve()), checked
    return None, checked


_BUILTIN_BASE_TEMPLATES: dict[str, dict[str, Any]] = {
    "claude": {
        "argv_template": [
            "-p",
            "{prompt}",
            "--model",
            "{model}",
            "--dangerously-skip-permissions",
            "--output-format",
            "json",
        ],
        "readonly_args": ["--disallowedTools", "Edit,Write,NotebookEdit,Bash"],
        "write_args": [],
        "auth_env_vars": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"],
        "output_format": "json",
        "result_json_path": "result",
        "fast_model": "claude-haiku-4-5",
        "balanced_model": "claude-sonnet-4-6",
        "strong_model": "claude-opus-4-6",
    },
    "codex": {
        "argv_template": [
            "exec",
            "--model",
            "{model}",
            "--ask-for-approval",
            "never",
            "--ephemeral",
            "--json",
            "{prompt}",
        ],
        "readonly_args": ["--sandbox", "read-only"],
        "write_args": ["--sandbox", "workspace-write"],
        "auth_env_vars": ["OPENAI_API_KEY"],
        "output_format": "jsonl",
        "result_json_path": "item.text",
        "fast_model": "gpt-5.4-mini",
        "balanced_model": "gpt-5.4",
        "strong_model": "gpt-5.4",
    },
    "dsh": {
        "argv_template": [
            "headless",
            "--patch",
            "{run_dir}/dsh-runner.yml",
            "--approval-policy",
            "never",
            "--json",
            "{prompt}",
        ],
        "readonly_args": ["--permission-mode", "read-only"],
        "write_args": ["--permission-mode", "workspace-write"],
        "auth_env_vars": ["DEEPSEEK_API_KEY"],
        "output_format": "jsonl",
        "result_json_path": "text",
        "fast_model": "deepseek-flash",
        "balanced_model": "deepseek-flash",
        "strong_model": "deepseek-v4-pro",
    },
    "agy": {
        "argv_template": ["-p", "{prompt}", "--model", "{model}", "--output-format", "json"],
        "readonly_args": ["--mode", "plan", "--sandbox"],
        "write_args": ["--mode", "accept-edits", "--sandbox"],
        "auth_env_vars": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "output_format": "json",
        "result_json_path": "response",
        "fast_model": "gemini-2.5-flash",
        "balanced_model": "gemini-2.5-pro",
        "strong_model": "gemini-2.5-pro",
    },
    "opencode": {
        "argv_template": ["run", "--format", "json", "--model", "{model}", "{prompt}"],
        "readonly_args": ["--agent", "agpkg-runner-ro"],
        "write_args": ["--agent", "agpkg-runner"],
        "auth_env_vars": ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"],
        "output_format": "jsonl",
        "result_json_path": "part.text",
        "fast_model": "",
        "balanced_model": "",
        "strong_model": "",
    },
    "custom": {
        "argv_template": ["--prompt", "{prompt}", "--workspace", "{workspace}"],
        "readonly_args": [],
        "write_args": [],
        "auth_env_vars": [],
        "output_format": "text",
        "result_json_path": "",
        "fast_model": "",
        "balanced_model": "",
        "strong_model": "",
    },
}


def provision_isolated_harness(
    name: str,
    *,
    base_harness: BuiltinHarnessName | Literal["custom"] = "custom",
    binary: str = "",
    isolation_mode: Literal["ephemeral-run", "persistent-local"] = "persistent-local",
    argv_template: list[str] | None = None,
    readonly_args: list[str] | None = None,
    write_args: list[str] | None = None,
    auth_env_vars: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
    output_format: Literal["text", "json", "jsonl"] | None = None,
    result_json_path: str | None = None,
    fast_model: str = "",
    balanced_model: str = "",
    strong_model: str = "",
    version_args: list[str] | None = None,
    description: str = "",
    force: bool = False,
    agpkg_home: Path | None = None,
) -> CustomHarnessSpec:
    """Provision $AGPKG_HOME/harnesses/<name>/{bin,home} (0700) and register in harnesses.json."""
    cleaned = _validate_custom_harness_name(name)
    base_key = base_harness.strip().lower()
    if base_key != "custom" and base_key not in BUILTIN_HARNESSES:
        raise AgpkgError(f"Unsupported base_harness {base_harness!r}")

    template = _BUILTIN_BASE_TEMPLATES[base_key]
    raw_bin = (binary or "").strip() or (base_key if base_key != "custom" else "")
    if not raw_bin:
        raise AgpkgError(
            "binary is required when provisioning an isolated harness with base_harness='custom'"
        )

    ensure_agpkg_layout(agpkg_home)
    root_dir = _ensure_private_dir(get_harnesses_root_dir(agpkg_home))
    harness_dir = _ensure_private_dir(get_isolated_harness_dir(cleaned, agpkg_home), root=root_dir)
    bin_dir = _ensure_private_dir(harness_dir / "bin", root=root_dir)
    _ensure_private_dir(harness_dir / "home", root=root_dir)

    bin_name = Path(raw_bin).name
    local_bin = bin_dir / bin_name
    local_named_bin = bin_dir / cleaned
    resolved_bin_dir = bin_dir.resolve()
    effective_bin = ""
    for candidate_local in (local_bin, local_named_bin):
        if candidate_local.is_symlink():
            raise AgpkgError(
                f"Refusing symlinked executable inside isolated bin dir: {candidate_local}"
            )
        if _is_exec(candidate_local):
            _assert_no_symlink_components(candidate_local, root=bin_dir)
            resolved_local = candidate_local.resolve()
            if not resolved_local.is_relative_to(resolved_bin_dir):
                raise AgpkgError(
                    f"Isolated executable {candidate_local} escapes {resolved_bin_dir}"
                )
            effective_bin = str(resolved_local)
            break

    if not effective_bin:
        cand = Path(raw_bin).expanduser()
        if cand.is_absolute():
            if cand.is_symlink():
                raise AgpkgError(
                    f"Refusing symlinked executable during isolated harness provisioning: {cand}"
                )
            if not is_trusted_executable_path(cand, agpkg_home=agpkg_home):
                raise AgpkgError(
                    f"Refusing untrusted executable outside trusted/isolated paths: {cand}"
                )
            effective_bin = str(cand.resolve())
        elif "/" in raw_bin or "\\" in raw_bin:
            raise AgpkgError(
                f"Refusing relative executable path {raw_bin!r} during isolated harness "
                "provisioning; pass a bare command name or a trusted absolute executable path."
            )
        else:
            effective_bin = raw_bin

    spec_payload: dict[str, Any] = {
        "name": cleaned,
        "transport": "cli",
        "isolation_mode": isolation_mode,
        "base_harness": base_key,
        "binary": effective_bin,
        "argv_template": (
            list(argv_template) if argv_template is not None else list(template["argv_template"])
        ),
        "readonly_args": (
            list(readonly_args) if readonly_args is not None else list(template["readonly_args"])
        ),
        "write_args": (
            list(write_args) if write_args is not None else list(template["write_args"])
        ),
        "auth_env_vars": (
            list(auth_env_vars) if auth_env_vars is not None else list(template["auth_env_vars"])
        ),
        "env_overrides": dict(env_overrides or {}),
        "output_format": (
            output_format if output_format is not None else str(template["output_format"])
        ),
        "result_json_path": (
            result_json_path
            if result_json_path is not None
            else str(template["result_json_path"])
        ),
        "fast_model": fast_model or str(template["fast_model"]),
        "balanced_model": balanced_model or str(template["balanced_model"]),
        "strong_model": strong_model or str(template["strong_model"]),
        "version_args": list(version_args) if version_args is not None else ["--version"],
        "description": description or f"Isolated local harness ({base_key}, {isolation_mode})",
    }
    return register_custom_harness(spec_payload, force=force, agpkg_home=agpkg_home)


def _assert_safe_posix_dq(
    value: str,
    *,
    field_name: str,
    reject_colon: bool = False,
    reject_braces: bool = False,
) -> str:
    if (
        any(ch in _POSIX_DQ_UNSAFE_CHARS for ch in value)
        or (reject_colon and ":" in value)
        or (reject_braces and ("{" in value or "}" in value))
    ):
        raise AgpkgError(f"Unsupported unsafe character in {field_name}: {value!r}")
    return value


_NPM_WRAPPER_HOME_DEFAULTS: dict[str, tuple[tuple[str, str], ...]] = {
    "dsh": (("DSH_HOME", ".dsh"), ("DSH_AGENTS_HOME", ".agents")),
    "claude": (("CLAUDE_CONFIG_DIR", ".claude"),),
    "codex": (("CODEX_HOME", ".codex"),),
    "opencode": (),
}
_XDG_WRAPPER_DEFAULTS: tuple[tuple[str, str], ...] = (
    ("XDG_CONFIG_HOME", ".xdg/config"),
    ("XDG_DATA_HOME", ".xdg/data"),
    ("XDG_CACHE_HOME", ".xdg/cache"),
    ("XDG_STATE_HOME", ".xdg/state"),
)


def _write_isolated_npm_wrapper(
    wrapper_path: Path,
    *,
    harness_name: str,
    home_dir: Path,
    installed_cli: Path,
    node_dir: Path | None,
) -> None:
    """Write a 0700 POSIX launcher that self-isolates config/state dirs when run directly."""
    safe_home = _assert_safe_posix_dq(
        str(home_dir), field_name="harness_home_dir", reject_braces=True
    )
    safe_cli = _assert_safe_posix_dq(str(installed_cli), field_name="installed_cli")

    env_pairs = _XDG_WRAPPER_DEFAULTS + _NPM_WRAPPER_HOME_DEFAULTS.get(harness_name, ())
    env_lines: list[str] = []
    for env_var, rel_sub in env_pairs:
        _ensure_private_dir(home_dir / rel_sub, root=home_dir)
        env_lines.append(f': "${{{env_var}:={safe_home}/{rel_sub}}}"')
        env_lines.append(f"export {env_var}")

    if node_dir is not None:
        safe_node_dir = _assert_safe_posix_dq(
            str(node_dir), field_name="node_dir", reject_colon=True
        )
        env_lines.append(f'PATH="{safe_node_dir}:${{PATH:-}}"')
        env_lines.append("export PATH")

    # Double-quoted paths ensure cross-home prefix rewriting into macOS paths with spaces
    # (e.g. ~/Library/Application Support/ResearchAllinOne/agpkg) stays valid.
    wrapper_text = "#!/bin/sh\nset -eu\n" + "\n".join(env_lines) + f'\nexec "{safe_cli}" "$@"\n'
    _atomic_write_private_executable(wrapper_path, wrapper_text)


def _atomic_write_private_executable(path: Path, text: str) -> None:
    if path.is_symlink():
        raise AgpkgError(f"Refusing symlinked executable target: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o700)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _resolve_npm_and_node(
    npm_bin: str | Path | None = None,
    *,
    agpkg_home: Path | None = None,
) -> tuple[Path, Path | None]:
    safe_path = trusted_search_path(
        agpkg_home=agpkg_home,
        trust_workspace_bins=False,
        fallback_system_path=True,
    )
    if npm_bin is not None:
        raw_npm = str(npm_bin).strip()
        if not raw_npm:
            raise RecipeValidationError("npm_bin must not be empty when provided")
        cand = Path(raw_npm).expanduser()
        if cand.is_absolute() or "/" in raw_npm or "\\" in raw_npm:
            if not is_trusted_executable_path(
                cand, agpkg_home=agpkg_home, trust_workspace_bins=False
            ):
                raise AgpkgError(f"Refusing untrusted npm executable: {raw_npm}")
            npm_path = cand
        else:
            found_npm = shutil.which(raw_npm, path=safe_path)
            if not found_npm or not is_trusted_executable_path(
                Path(found_npm), agpkg_home=agpkg_home, trust_workspace_bins=False
            ):
                raise AgpkgError(f"Trusted npm executable {raw_npm!r} not found on PATH")
            npm_path = Path(found_npm)
    else:
        found_npm = shutil.which("npm", path=safe_path)
        if not found_npm or not is_trusted_executable_path(
            Path(found_npm), agpkg_home=agpkg_home, trust_workspace_bins=False
        ):
            raise AgpkgError("Trusted `npm` executable not found on PATH; install Node.js first.")
        npm_path = Path(found_npm)

    node_candidates: list[Path] = [
        npm_path.parent / "node",
        npm_path.resolve().parent / "node",
    ]
    found_node = shutil.which("node", path=safe_path)
    if found_node:
        node_candidates.append(Path(found_node))

    node_dir: Path | None = None
    for ncand in node_candidates:
        if (
            is_trusted_executable_path(ncand, agpkg_home=agpkg_home, trust_workspace_bins=False)
            and _has_no_symlink_ancestors(ncand.parent)
        ):
            node_dir = ncand.parent
            break
    return npm_path, node_dir


def _build_isolated_npm_env(
    *,
    home_dir: Path,
    npm_cache_dir: Path,
    npm_path: Path,
    node_dir: Path | None,
    agpkg_home: Path,
) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _PROBE_SAFE_ENV_KEYS:
        if key == "PATH":
            continue
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    for proxy_key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    ):
        pval = os.environ.get(proxy_key)
        if pval and not has_likely_raw_secret(pval):
            env[proxy_key] = pval

    path_parts: list[str] = [str(npm_path.parent)]
    if node_dir is not None and str(node_dir) not in path_parts:
        path_parts.append(str(node_dir))
    safe_sys = trusted_search_path(
        agpkg_home=agpkg_home,
        trust_workspace_bins=False,
        fallback_system_path=True,
    )
    for part in safe_sys.split(os.pathsep):
        if part and part not in path_parts:
            path_parts.append(part)
    env["PATH"] = os.pathsep.join(path_parts)
    env["HOME"] = str(home_dir)
    env["npm_config_cache"] = str(npm_cache_dir)
    env["npm_config_update_notifier"] = "false"
    env["npm_config_fund"] = "false"
    env["npm_config_audit"] = "false"
    env["NPM_CONFIG_CACHE"] = str(npm_cache_dir)
    return env


def _copy_trusted_executable_atomic(src_bin: Path, dst_bin: Path) -> None:
    if dst_bin.is_symlink():
        raise AgpkgError(f"Refusing symlinked executable destination: {dst_bin}")
    if not src_bin.is_file() or not os.access(src_bin, os.X_OK):
        raise AgpkgError(f"Source binary is not an executable file: {src_bin}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst_bin.name}.", dir=str(dst_bin.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o700)
        with src_bin.open("rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
            shutil.copyfileobj(src_fh, dst_fh)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        os.replace(tmp_path, dst_bin)
        os.chmod(dst_bin, 0o700)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _find_host_agy_binary(
    resolved_home: Path,
    *,
    agy_source_bin: str | Path | None = None,
) -> Path | None:
    harnesses_root = get_harnesses_root_dir(resolved_home).resolve()
    if agy_source_bin is not None:
        raw_src = str(agy_source_bin).strip()
        if not raw_src:
            raise RecipeValidationError("agy_source_bin must not be empty when provided")
        cand = Path(raw_src).expanduser()
        if (
            not is_trusted_executable_path(
                cand, agpkg_home=resolved_home, trust_workspace_bins=False
            )
            or cand.resolve().is_relative_to(harnesses_root)
        ):
            raise AgpkgError(f"Refusing untrusted agy executable: {raw_src}")
        return cand

    search_dirs: list[str] = []
    seen_dirs: set[str] = set()
    safe_path = trusted_search_path(
        agpkg_home=resolved_home,
        trust_workspace_bins=False,
        raw_path=None,
        fallback_system_path=True,
        include_standard_bins=True,
    )
    for part in safe_path.split(os.pathsep):
        if part and part not in seen_dirs:
            seen_dirs.add(part)
            search_dirs.append(part)
    for std_dir in _standard_user_bin_dirs():
        if std_dir.is_dir() and _has_no_symlink_ancestors(std_dir):
            std_str = str(std_dir.resolve())
            if std_str not in seen_dirs:
                seen_dirs.add(std_str)
                search_dirs.append(std_str)

    for d_str in search_dirs:
        d_path = Path(d_str)
        if d_path.resolve().is_relative_to(harnesses_root):
            continue
        cand = d_path / "agy"
        if (
            is_trusted_executable_path(
                cand, agpkg_home=resolved_home, trust_workspace_bins=False
            )
            and not cand.resolve().is_relative_to(harnesses_root)
        ):
            return cand
    return None


def _install_agy_from_official_script(
    pkg_dir: Path,
    *,
    home_dir: Path,
    install_url: str,
    timeout_s: float,
    agpkg_home: Path,
) -> Path:
    parsed = urllib.parse.urlparse(install_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise AgpkgError(
            f"Refusing insecure agy installer URL {install_url!r}: expected https://..."
        )
    req = urllib.request.Request(
        install_url,
        headers={"User-Agent": "agpkg-isolated-installer/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=min(30.0, max(5.0, float(timeout_s)))) as resp:
            raw_script = resp.read(_AGY_INSTALL_SCRIPT_MAX_BYTES + 1)
    except OSError as exc:
        raise AgpkgError(
            redact_secrets(f"Failed to download official agy installer ({install_url}): {exc}")
        ) from exc
    if len(raw_script) > _AGY_INSTALL_SCRIPT_MAX_BYTES or not raw_script.strip():
        raise AgpkgError("Official agy installer script is empty or exceeds size safety limit")

    fd, tmp_script_name = tempfile.mkstemp(prefix=".agy-install-", suffix=".sh", dir=str(pkg_dir))
    script_path = Path(tmp_script_name)
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_script)
            fh.flush()
            os.fsync(fh.fileno())
        env = _build_isolated_npm_env(
            home_dir=home_dir,
            npm_cache_dir=pkg_dir,
            npm_path=Path("/bin/sh"),
            node_dir=None,
            agpkg_home=agpkg_home,
        )
        proc = subprocess.run(
            ["/bin/sh", str(script_path), "-d", str(pkg_dir)],
            cwd=str(pkg_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(5.0, float(timeout_s)),
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AgpkgError(f"Official agy installer timed out after {timeout_s}s") from exc
    except OSError as exc:
        raise AgpkgError(redact_secrets(f"Failed to run official agy installer: {exc}")) from exc
    finally:
        with contextlib.suppress(OSError):
            script_path.unlink()

    if proc.returncode != 0:
        err_detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        tail = "\n".join(err_detail.splitlines()[-8:])
        raise AgpkgError(redact_secrets(f"Official agy installer failed: {tail}"))

    pkg_bin = pkg_dir / "agy"
    nested_bin = pkg_dir / "bin" / "agy"
    if not pkg_bin.exists() and nested_bin.exists():
        if nested_bin.is_symlink():
            raise AgpkgError(f"Refusing symlinked agy binary from installer: {nested_bin}")
        _copy_trusted_executable_atomic(nested_bin, pkg_bin)
    if pkg_bin.is_symlink() or not _is_exec(pkg_bin):
        raise AgpkgError(f"Official agy installer did not produce executable {pkg_bin}")
    os.chmod(pkg_bin, 0o700)
    return pkg_bin


def _probe_wrapper_version(wrapper_path: Path, *, agpkg_home: Path) -> str:
    probe_env: dict[str, str] = {}
    for key in _PROBE_SAFE_ENV_KEYS:
        if key == "PATH":
            continue
        val = os.environ.get(key)
        if val is not None:
            probe_env[key] = val
    probe_env["PATH"] = trusted_search_path(
        agpkg_home=agpkg_home,
        trust_workspace_bins=False,
        fallback_system_path=True,
    )
    try:
        proc = subprocess.run(
            [str(wrapper_path), "--version"],
            cwd=str(wrapper_path.parent),
            env=probe_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise AgpkgError(
            redact_secrets(f"Failed verifying {wrapper_path} --version: {exc}")
        ) from exc
    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        raise AgpkgError(
            redact_secrets(
                f"Isolated launcher {wrapper_path} --version exited with {proc.returncode}: {out}"
            )
        )
    return redact_secrets(out).splitlines()[0] if out else ""


def _install_isolated_agy(
    *,
    resolved_home: Path,
    mode: Literal["persistent-local", "ephemeral-run"],
    force: bool,
    timeout_s: float,
    agy_source_bin: str | Path | None = None,
    agy_install_url: str | None = None,
) -> dict[str, Any]:
    root_dir = _ensure_private_dir(get_harnesses_root_dir(resolved_home))
    harness_dir = _ensure_private_dir(
        _get_managed_harness_dir("agy", resolved_home), root=root_dir
    )
    pkg_dir = _ensure_private_dir(harness_dir / "pkg", root=root_dir)
    bin_dir = _ensure_private_dir(harness_dir / "bin", root=root_dir)
    home_dir = _ensure_private_dir(harness_dir / "home", root=root_dir)
    for xdg_sub in ("config", "cache", "data", "state"):
        _ensure_private_dir(home_dir / ".xdg" / xdg_sub, root=home_dir)

    pkg_bin = pkg_dir / "agy"
    wrapper_path = bin_dir / "agy"
    local_name = "agy-local"

    already_present = (
        not force
        and _is_non_symlink_under_root(wrapper_path, root_dir)
        and _is_exec(wrapper_path)
        and _is_non_symlink_under_root(pkg_bin, root_dir)
        and _is_exec(pkg_bin)
    )
    if already_present:
        ver_str = _probe_wrapper_version(wrapper_path, agpkg_home=resolved_home)
        spec = provision_isolated_harness(
            local_name,
            base_harness="agy",
            binary=str(wrapper_path.resolve()),
            isolation_mode=mode,
            force=True,
            description=f"Standalone isolated agy ({ver_str or 'local'}, {mode})",
            agpkg_home=resolved_home,
        )
        return {
            "ok": True,
            "status": "already_installed",
            "harness": "agy",
            "custom_harness": spec.name,
            "package": "antigravity-cli",
            "version": ver_str,
            "binary": spec.binary,
            "pkg_dir": str(pkg_dir),
            "bin_dir": str(bin_dir),
            "home_dir": str(home_dir),
            "isolation_mode": spec.isolation_mode,
            "agpkg_home": str(resolved_home),
        }

    host_agy = _find_host_agy_binary(resolved_home, agy_source_bin=agy_source_bin)
    if host_agy is not None:
        _copy_trusted_executable_atomic(host_agy, pkg_bin)
        source_label = "local-copy"
    else:
        _install_agy_from_official_script(
            pkg_dir,
            home_dir=home_dir,
            install_url=agy_install_url or AGY_INSTALL_SCRIPT_URL,
            timeout_s=timeout_s,
            agpkg_home=resolved_home,
        )
        source_label = "official-installer"

    safe_home = _assert_safe_posix_dq(str(home_dir), field_name="agy_home_dir")
    safe_pkg_bin = _assert_safe_posix_dq(str(pkg_bin), field_name="agy_pkg_bin")
    # Preserve real user macOS Keychain access (do not clobber HOME in launcher), while
    # confining AGY config/cache/state strictly inside $AGPKG_HOME/harnesses/agy/home.
    wrapper_text = (
        "#!/bin/sh\n"
        "set -eu\n"
        f'export AGY_ISOLATED_HOME="{safe_home}"\n'
        f'export XDG_CONFIG_HOME="{safe_home}/.xdg/config"\n'
        f'export XDG_CACHE_HOME="{safe_home}/.xdg/cache"\n'
        f'export XDG_DATA_HOME="{safe_home}/.xdg/data"\n'
        f'export XDG_STATE_HOME="{safe_home}/.xdg/state"\n'
        f'exec "{safe_pkg_bin}" "$@"\n'
    )
    _atomic_write_private_executable(wrapper_path, wrapper_text)
    ver_str = _probe_wrapper_version(wrapper_path, agpkg_home=resolved_home)

    spec = provision_isolated_harness(
        local_name,
        base_harness="agy",
        binary=str(wrapper_path.resolve()),
        isolation_mode=mode,
        force=True,
        description=f"Standalone isolated agy ({ver_str or source_label}, {mode})",
        agpkg_home=resolved_home,
    )
    return {
        "ok": True,
        "status": "installed",
        "harness": "agy",
        "custom_harness": spec.name,
        "package": "antigravity-cli",
        "version": ver_str,
        "source": source_label,
        "binary": spec.binary,
        "pkg_dir": str(pkg_dir),
        "bin_dir": str(bin_dir),
        "home_dir": str(home_dir),
        "isolation_mode": spec.isolation_mode,
        "agpkg_home": str(resolved_home),
    }


def install_isolated_harness(
    harness_name: str,
    *,
    agpkg_home: Path | None = None,
    version: str | None = None,
    mode: Literal["persistent-local", "ephemeral-run"] = "persistent-local",
    force: bool = False,
    npm_bin: str | Path | None = None,
    timeout_s: float = 300.0,
    agy_source_bin: str | Path | None = None,
    agy_install_url: str | None = None,
) -> dict[str, Any]:
    """Install a standalone CLI harness into $AGPKG_HOME/harnesses/<name>/{pkg,bin,home}."""
    cleaned = (harness_name or "").strip().lower()
    if cleaned not in STANDALONE_HARNESSES:
        supported = ", ".join(STANDALONE_HARNESSES)
        raise RecipeValidationError(
            f"Unsupported standalone harness {harness_name!r}; expected one of: {supported}"
        )
    if mode not in ("persistent-local", "ephemeral-run"):
        raise AgpkgError(
            f"Unsupported isolation_mode {mode!r}; expected 'persistent-local' or 'ephemeral-run'."
        )

    clean_ver: str | None = None
    if version is not None and version.strip():
        clean_ver = version.strip()
        if (
            has_likely_raw_secret(clean_ver)
            or _has_control_or_newline(clean_ver)
            or not _NPM_VERSION_RE.match(clean_ver)
        ):
            raise RecipeValidationError(
                f"Invalid package version specifier {version!r}; use a clean semver or tag."
            )

    resolved_home = ensure_agpkg_layout(agpkg_home)
    if cleaned == "agy":
        if clean_ver is not None:
            raise RecipeValidationError(
                "Passing --version is not supported for standalone `agy` installer."
            )
        return _install_isolated_agy(
            resolved_home=resolved_home,
            mode=mode,
            force=force,
            timeout_s=timeout_s,
            agy_source_bin=agy_source_bin,
            agy_install_url=agy_install_url,
        )

    npm_spec = HARNESS_NPM_SPECS[cleaned]
    pkg_name = npm_spec["package"]
    bin_name = npm_spec["bin"]
    # Always pass an explicit dist-tag (@latest) when no version is pinned so
    # prerelease-only packages (e.g. @deepseek-ai/dsh@0.3.0-rc.4) resolve cleanly.
    pkg_spec = f"{pkg_name}@{clean_ver}" if clean_ver else f"{pkg_name}@latest"

    root_dir = _ensure_private_dir(get_harnesses_root_dir(resolved_home))
    harness_dir = _ensure_private_dir(
        _get_managed_harness_dir(cleaned, resolved_home), root=root_dir
    )
    pkg_dir = _ensure_private_dir(harness_dir / "pkg", root=root_dir)
    bin_dir = _ensure_private_dir(harness_dir / "bin", root=root_dir)
    home_dir = _ensure_private_dir(harness_dir / "home", root=root_dir)
    npm_cache_dir = _ensure_private_dir(pkg_dir / ".npm-cache", root=root_dir)
    wrapper_path = bin_dir / bin_name
    local_name = f"{cleaned}-local"

    already_present = (
        not force
        and clean_ver is None
        and _is_non_symlink_under_root(wrapper_path, root_dir)
        and _is_exec(wrapper_path)
        and (pkg_dir / "node_modules" / ".bin" / bin_name).exists()
    )
    if already_present:
        spec = provision_isolated_harness(
            local_name,
            base_harness=cleaned,
            binary=str(wrapper_path.resolve()),
            isolation_mode=mode,
            force=True,
            agpkg_home=resolved_home,
        )
        return {
            "ok": True,
            "status": "already_installed",
            "harness": cleaned,
            "custom_harness": spec.name,
            "package": pkg_spec,
            "binary": spec.binary,
            "pkg_dir": str(pkg_dir),
            "bin_dir": str(bin_dir),
            "home_dir": str(home_dir),
            "isolation_mode": spec.isolation_mode,
            "agpkg_home": str(resolved_home),
        }

    npm_path, node_dir = _resolve_npm_and_node(npm_bin, agpkg_home=resolved_home)
    npm_env = _build_isolated_npm_env(
        home_dir=home_dir,
        npm_cache_dir=npm_cache_dir,
        npm_path=npm_path,
        node_dir=node_dir,
        agpkg_home=resolved_home,
    )
    cmd = [
        str(npm_path),
        "install",
        "--prefix",
        str(pkg_dir),
        "--no-audit",
        "--no-fund",
        "--cache",
        str(npm_cache_dir),
        pkg_spec,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(pkg_dir),
            env=npm_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(5.0, float(timeout_s)),
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AgpkgError(
            f"Standalone npm install timed out after {timeout_s}s for {pkg_spec}"
        ) from exc
    except OSError as exc:
        raise AgpkgError(redact_secrets(f"Failed to invoke npm for {pkg_spec}: {exc}")) from exc

    if proc.returncode != 0:
        err_detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        tail = "\n".join(err_detail.splitlines()[-8:])
        raise AgpkgError(redact_secrets(f"npm install failed for {pkg_spec}: {tail}"))

    installed_cli = pkg_dir / "node_modules" / ".bin" / bin_name
    node_modules_root = (pkg_dir / "node_modules").resolve()
    if not installed_cli.exists() or not os.access(installed_cli, os.X_OK):
        raise AgpkgError(
            f"Installed package {pkg_spec} did not provide executable {installed_cli}"
        )
    if not installed_cli.resolve().is_relative_to(node_modules_root):
        raise AgpkgError(
            f"Refusing installed binary escaping {node_modules_root}: {installed_cli}"
        )

    _write_isolated_npm_wrapper(
        wrapper_path,
        harness_name=cleaned,
        home_dir=home_dir,
        installed_cli=installed_cli,
        node_dir=node_dir,
    )

    spec = provision_isolated_harness(
        local_name,
        base_harness=cleaned,
        binary=str(wrapper_path.resolve()),
        isolation_mode=mode,
        force=True,
        description=f"Standalone isolated {cleaned} ({pkg_spec}, {mode})",
        agpkg_home=resolved_home,
    )
    return {
        "ok": True,
        "status": "installed",
        "harness": cleaned,
        "custom_harness": spec.name,
        "package": pkg_spec,
        "binary": spec.binary,
        "pkg_dir": str(pkg_dir),
        "bin_dir": str(bin_dir),
        "home_dir": str(home_dir),
        "isolation_mode": spec.isolation_mode,
        "agpkg_home": str(resolved_home),
    }


def install_all_isolated_harnesses(
    *,
    agpkg_home: Path | None = None,
    mode: Literal["persistent-local", "ephemeral-run"] = "persistent-local",
    force: bool = False,
    npm_bin: str | Path | None = None,
    timeout_s: float = 300.0,
    agy_source_bin: str | Path | None = None,
    agy_install_url: str | None = None,
) -> dict[str, Any]:
    """Install all supported standalone harnesses (`dsh`, `claude`, `codex`, `opencode`, `agy`)."""
    resolved_home = ensure_agpkg_layout(agpkg_home)
    installed: list[str] = []
    already_installed: list[str] = []
    failed: list[dict[str, str]] = []
    entries: list[dict[str, Any]] = []

    for h_name in STANDALONE_HARNESSES:
        try:
            res = install_isolated_harness(
                h_name,
                agpkg_home=resolved_home,
                mode=mode,
                force=force,
                npm_bin=npm_bin,
                timeout_s=timeout_s,
                agy_source_bin=agy_source_bin if h_name == "agy" else None,
                agy_install_url=agy_install_url if h_name == "agy" else None,
            )
            entries.append(res)
            if res.get("status") == "already_installed":
                already_installed.append(h_name)
            else:
                installed.append(h_name)
        except AgpkgError as exc:
            err_msg = redact_secrets(str(exc))
            failed.append({"harness": h_name, "error": err_msg})
            entries.append(
                {
                    "ok": False,
                    "status": "failed",
                    "harness": h_name,
                    "error": err_msg,
                }
            )

    return {
        "ok": len(failed) == 0,
        "agpkg_home": str(resolved_home),
        "mode": mode,
        "installed": installed,
        "already_installed": already_installed,
        "failed": failed,
        "entries": entries,
    }


def auto_isolate_local_harnesses(
    agpkg_home: Path | None = None,
    *,
    mode: Literal["persistent-local", "ephemeral-run"] = "persistent-local",
    force: bool = False,
) -> dict[str, Any]:
    """Detect trusted built-in harnesses and idempotently provision 0700 `<name>-local` envs."""
    if mode not in ("persistent-local", "ephemeral-run"):
        raise AgpkgError(
            f"Unsupported isolation_mode {mode!r}; expected 'persistent-local' or 'ephemeral-run'."
        )

    from agpkg.quickstart import ALL_HARNESSES, detect_installed_harnesses

    resolved_home = ensure_agpkg_layout(agpkg_home)
    root_dir = _ensure_private_dir(get_harnesses_root_dir(resolved_home))
    detected = detect_installed_harnesses(
        workspace_root=None,
        agpkg_home=resolved_home,
        trust_workspace_bins=False,
    )

    isolated: list[str] = []
    skipped_existing: list[str] = []
    missing: list[str] = []
    entries: list[dict[str, Any]] = []

    for base_name in ALL_HARNESSES:
        local_name = f"{base_name}-local"
        probe = detected.get(base_name) or {}
        existing = get_custom_harness(local_name, agpkg_home=resolved_home)
        if existing is not None and not force:
            h_dir = _ensure_private_dir(
                get_isolated_harness_dir(local_name, resolved_home), root=root_dir
            )
            _ensure_private_dir(h_dir / "bin", root=root_dir)
            _ensure_private_dir(h_dir / "home", root=root_dir)
            skipped_existing.append(local_name)
            entries.append(
                {
                    "harness": local_name,
                    "base_harness": base_name,
                    "status": "skipped_existing",
                    "isolation_mode": existing.isolation_mode,
                    "binary": existing.binary,
                    "harness_dir": str(h_dir),
                    "home_dir": str(h_dir / "home"),
                }
            )
            continue

        raw_bin = str(probe.get("binary") or "").strip()
        if not bool(probe.get("available")) or not raw_bin:
            missing.append(base_name)
            entries.append(
                {
                    "harness": local_name,
                    "base_harness": base_name,
                    "status": "missing",
                    "isolation_mode": mode,
                    "binary": None,
                }
            )
            continue

        bin_path = Path(raw_bin)
        if not is_trusted_executable_path(
            bin_path,
            agpkg_home=resolved_home,
            trust_workspace_bins=False,
        ):
            missing.append(base_name)
            entries.append(
                {
                    "harness": local_name,
                    "base_harness": base_name,
                    "status": "missing",
                    "isolation_mode": mode,
                    "binary": None,
                }
            )
            continue

        spec = provision_isolated_harness(
            local_name,
            base_harness=base_name,
            binary=str(bin_path.resolve()),
            isolation_mode=mode,
            force=force,
            agpkg_home=resolved_home,
        )
        h_dir = get_isolated_harness_dir(spec.name, resolved_home)
        isolated.append(spec.name)
        entries.append(
            {
                "harness": spec.name,
                "base_harness": base_name,
                "status": "isolated",
                "isolation_mode": spec.isolation_mode,
                "binary": spec.binary,
                "harness_dir": str(h_dir),
                "home_dir": str(h_dir / "home"),
            }
        )

    return {
        "ok": True,
        "agpkg_home": str(resolved_home),
        "mode": mode,
        "isolated": isolated,
        "skipped_existing": skipped_existing,
        "missing": missing,
        "entries": entries,
    }


def list_all_harnesses(
    *,
    workspace_root: Path | None = None,
    agpkg_home: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Return combined dictionary of all built-in and custom registered harnesses."""
    from agpkg.quickstart import detect_installed_harnesses

    return detect_installed_harnesses(workspace_root=workspace_root, agpkg_home=agpkg_home)


def _build_probe_env(
    probe_home: Path,
    *,
    workspace_root: Path | None = None,
    agpkg_home: Path | None = None,
    bin_dir: Path | None = None,
) -> dict[str, str]:
    probe_env: dict[str, str] = {}
    for key in _PROBE_SAFE_ENV_KEYS:
        if key == "PATH":
            continue
        val = os.environ.get(key)
        if val is not None:
            probe_env[key] = val
    safe_path = trusted_search_path(
        workspace_root=workspace_root,
        agpkg_home=agpkg_home,
        raw_path=os.environ.get("PATH", ""),
    )
    if safe_path:
        probe_env["PATH"] = safe_path
    xdg_root = probe_home / ".xdg"
    for xdg_sub in ("config", "cache", "data", "state"):
        _ensure_private_dir(xdg_root / xdg_sub, root=probe_home)
    probe_env.update(
        {
            "HOME": str(probe_home),
            "XDG_CONFIG_HOME": str(xdg_root / "config"),
            "XDG_CACHE_HOME": str(xdg_root / "cache"),
            "XDG_DATA_HOME": str(xdg_root / "data"),
            "XDG_STATE_HOME": str(xdg_root / "state"),
            "DSH_HOME": str(probe_home / ".dsh"),
            "DSH_AGENTS_HOME": str(probe_home / ".agents"),
            "CLAUDE_CONFIG_DIR": str(probe_home / ".claude"),
            "CODEX_HOME": str(probe_home / ".codex"),
            "GEMINI_CLI_HOME": str(probe_home / ".gemini"),
            "AGY_ISOLATED_HOME": str(probe_home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    harnesses_root = get_harnesses_root_dir(agpkg_home)
    if (
        bin_dir is not None
        and bin_dir.is_dir()
        and not harnesses_root.is_symlink()
        and _is_non_symlink_under_root(bin_dir, harnesses_root)
    ):
        bin_str = str(bin_dir.resolve())
        cur_path = probe_env.get("PATH", "")
        parts = [p for p in cur_path.split(os.pathsep) if p]
        probe_env["PATH"] = os.pathsep.join([bin_str, *[p for p in parts if p != bin_str]])
    return probe_env


def test_custom_harness(
    name_or_spec: str | CustomHarnessSpec,
    *,
    workspace_root: Path | None = None,
    timeout_s: float = 10.0,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Probe a custom harness executable safely in a minimal isolated environment."""
    if isinstance(name_or_spec, CustomHarnessSpec):
        spec = name_or_spec
    else:
        found = get_custom_harness(name_or_spec, agpkg_home=agpkg_home)
        if found is None:
            return {
                "ok": False,
                "harness": name_or_spec.strip().lower(),
                "available": False,
                "path": None,
                "version": "",
                "error": f"Custom harness {name_or_spec!r} is not registered",
            }
        spec = found

    resolved_bin, _ = resolve_custom_harness_binary(
        spec,
        workspace_root=workspace_root,
        agpkg_home=agpkg_home,
    )
    if not resolved_bin:
        return {
            "ok": False,
            "harness": spec.name,
            "available": False,
            "path": None,
            "version": "",
            "error": f"Executable {spec.binary!r} not found or not executable",
        }

    bounded_timeout = max(0.5, min(float(timeout_s), 10.0))
    cmd = [resolved_bin, *spec.version_args]
    local_bin_dir = get_isolated_harness_bin_dir(spec.name, agpkg_home)
    try:
        with tempfile.TemporaryDirectory(prefix="agpkg-probe-") as tmp_home:
            probe_home = Path(tmp_home)
            os.chmod(probe_home, 0o700)
            probe_env = _build_probe_env(
                probe_home,
                workspace_root=workspace_root,
                agpkg_home=agpkg_home,
                bin_dir=local_bin_dir,
            )
            proc = subprocess.run(
                cmd,
                cwd=str(probe_home),
                env=probe_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=bounded_timeout,
                shell=False,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "harness": spec.name,
            "available": True,
            "path": resolved_bin,
            "version": "",
            "error": f"Probe timed out after {bounded_timeout}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "harness": spec.name,
            "available": False,
            "path": resolved_bin,
            "version": "",
            "error": redact_secrets(str(exc)),
        }

    raw_out = (proc.stdout or "").strip()
    raw_err = (proc.stderr or "").strip()
    combined = raw_out or raw_err
    version_text = redact_secrets(combined).splitlines()[0] if combined else ""
    if proc.returncode != 0:
        return {
            "ok": False,
            "harness": spec.name,
            "available": True,
            "path": resolved_bin,
            "version": version_text,
            "error": redact_secrets(raw_err or raw_out or f"Exited with code {proc.returncode}"),
        }
    return {
        "ok": True,
        "harness": spec.name,
        "available": True,
        "path": resolved_bin,
        "version": version_text,
        "error": None,
    }
