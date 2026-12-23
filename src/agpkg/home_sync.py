"""Cross-AGPKG_HOME inspection and secret-safe import engine.

Supports inspecting any standalone or application-scoped ``$AGPKG_HOME`` directory
without touching secrets, and safely importing non-secret ``profiles``, isolated
``harnesses`` (rewriting wrapper and registry paths while excluding auth/token
cache files under ``home/``), and ``envs`` into a target ``$AGPKG_HOME``.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agpkg.errors import AgpkgError, RecipeValidationError
from agpkg.flow.parser import parse_flow_md
from agpkg.harnesses import (
    CustomHarnessSpec,
    _assert_no_symlink_components,
    _ensure_private_dir,
    _harnesses_file_lock,
    _read_harnesses_store_unlocked,
    _save_harnesses_store,
    format_sanitized_validation_error,
    has_likely_raw_secret,
)
from agpkg.paths import atomic_write_private_text, ensure_agpkg_layout, sanitize_json_value
from agpkg.profiles import (
    BUILTIN_PROFILES,
    ModelProfileSpec,
    ProfilesStore,
    _save_profiles_store,
    load_profiles_store,
)
from agpkg.redaction import redact_secrets
from agpkg.schema import NAME_RE

VALID_IMPORT_SECTIONS: tuple[str, ...] = ("profiles", "harnesses", "envs", "flows")
_WRAPPER_TEXT_MAX_BYTES = 2 * 1024 * 1024
_FLOW_SUFFIX = ".flow.md"


def _normalize_include_sections(include: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    for raw in include:
        sec = str(raw).strip().lower()
        if not sec:
            continue
        if sec not in VALID_IMPORT_SECTIONS:
            allowed = ", ".join(VALID_IMPORT_SECTIONS)
            raise RecipeValidationError(
                f"Unknown import section {raw!r}; expected one of: {allowed}"
            )
        if sec not in out:
            out.append(sec)
    if not out:
        raise RecipeValidationError(
            "At least one import section must be selected (profiles, harnesses, envs)"
        )
    return tuple(out)


def _validate_home_path(raw_path: Path, *, label: str) -> Path:
    """Validate an AGPKG_HOME candidate without following a symlink root or allowing $HOME."""
    raw = Path(raw_path).expanduser()
    if "\x00" in str(raw) or ".." in raw.parts:
        raise AgpkgError(f"Invalid {label} path {raw}: traversal segments disallowed")
    if raw.is_symlink():
        raise AgpkgError(f"Refusing symlinked {label}: {raw}")
    resolved = raw.resolve()
    real_home = Path.home().resolve()
    if resolved == real_home or resolved == Path("/"):
        raise AgpkgError(
            f"Refusing unsafe {label} path {resolved}: must be a dedicated directory, "
            "not user home or filesystem root"
        )
    if resolved.exists() and not resolved.is_dir():
        raise AgpkgError(f"{label} exists but is not a directory: {resolved}")
    return resolved


def _assert_not_symlink_file(path: Path, *, label: str) -> None:
    if path.is_symlink():
        raise AgpkgError(f"Refusing symlinked {label}: {path}")


def _make_rw_on_rmtree_error(func: Any, path: str, exc: BaseException) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
        func(path)


def _safe_rmtree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
        return
    if path.exists():
        shutil.rmtree(path, onexc=_make_rw_on_rmtree_error)


def _safe_copy_tree(
    src_dir: Path,
    dst_dir: Path,
    *,
    allowed_target_root: Path,
    dir_mode: int = 0o700,
    exclude_top_level: frozenset[str] = frozenset(),
) -> None:
    """Recursively copy ``src_dir`` to ``dst_dir`` while rejecting escaping symlinks."""
    if src_dir.is_symlink() or not src_dir.is_dir():
        raise AgpkgError(f"Refusing non-directory or symlinked source tree: {src_dir}")
    resolved_allowed = allowed_target_root.resolve()
    _ensure_private_dir(dst_dir)
    os.chmod(dst_dir, dir_mode)

    def _walk(cur_src: Path, cur_dst: Path, depth: int) -> None:
        for entry in sorted(cur_src.iterdir(), key=lambda p: p.name):
            name = entry.name
            if depth == 0 and name in exclude_top_level:
                continue
            dst_entry = cur_dst / name
            if entry.is_symlink():
                raw_link = os.readlink(entry)
                try:
                    resolved_target = entry.resolve(strict=True)
                except OSError as exc:
                    raise AgpkgError(
                        f"Refusing dangling or unreadable symlink in {src_dir}: {entry}"
                    ) from exc
                if not resolved_target.is_relative_to(resolved_allowed):
                    raise AgpkgError(
                        f"Refusing symlink escaping source boundary {resolved_allowed}: {entry}"
                    )
                if os.path.isabs(raw_link):
                    rel_from_parent = os.path.relpath(resolved_target, entry.parent)
                    os.symlink(rel_from_parent, dst_entry)
                else:
                    os.symlink(raw_link, dst_entry)
                continue

            st = entry.lstat()
            if stat.S_ISDIR(st.st_mode):
                dst_entry.mkdir(mode=dir_mode, exist_ok=True)
                os.chmod(dst_entry, dir_mode)
                _walk(entry, dst_entry, depth + 1)
                continue
            if stat.S_ISREG(st.st_mode):
                shutil.copyfile(entry, dst_entry, follow_symlinks=False)
                is_exec = bool(st.st_mode & 0o111)
                file_mode = 0o700 if is_exec else 0o600
                os.chmod(dst_entry, file_mode)
                continue
            raise AgpkgError(f"Refusing special filesystem node during import: {entry}")

    _walk(src_dir, dst_dir, 0)


def _rewrite_harnesses_prefix(
    text: str,
    *,
    src_root: Path,
    tgt_root: Path,
    src_raw: Path | None = None,
) -> str:
    """Rewrite source ``$AGPKG_HOME/harnesses`` references inside strings/scripts to target."""
    src_harnesses = f"{src_root}/harnesses"
    tgt_harnesses = f"{tgt_root}/harnesses"
    updated = text.replace(src_harnesses, tgt_harnesses)
    if src_raw is not None:
        raw_harnesses = f"{src_raw}/harnesses"
        if raw_harnesses != src_harnesses:
            updated = updated.replace(raw_harnesses, tgt_harnesses)
    return updated


def _rewrite_bin_wrappers(
    bin_dir: Path,
    *,
    src_root: Path,
    tgt_root: Path,
    src_raw: Path | None = None,
) -> None:
    if not bin_dir.is_dir() or bin_dir.is_symlink():
        return
    for item in sorted(bin_dir.iterdir(), key=lambda p: p.name):
        if item.is_symlink():
            raise AgpkgError(f"Refusing symlinked harness wrapper in bin/: {item}")
        if not item.is_file():
            continue
        raw_bytes = item.read_bytes()
        if len(raw_bytes) <= _WRAPPER_TEXT_MAX_BYTES and b"\x00" not in raw_bytes:
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                text = ""
            if text:
                rewritten = _rewrite_harnesses_prefix(
                    text,
                    src_root=src_root,
                    tgt_root=tgt_root,
                    src_raw=src_raw,
                )
                if rewritten != text:
                    item.write_text(rewritten, encoding="utf-8")
        os.chmod(item, 0o700)


def _discover_isolated_binary_names(home_dir: Path) -> list[str]:
    harnesses_dir = home_dir / "harnesses"
    if harnesses_dir.is_symlink() or not harnesses_dir.is_dir():
        return []
    found: list[str] = []
    for entry in sorted(harnesses_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not NAME_RE.match(entry.name):
            continue
        bin_dir = entry / "bin"
        if bin_dir.is_symlink() or not bin_dir.is_dir():
            continue
        has_exec = any(
            exe.is_file() and not exe.is_symlink() and os.access(exe, os.X_OK)
            for exe in bin_dir.iterdir()
        )
        if has_exec:
            found.append(entry.name)
    return found


def _list_valid_flow_filenames(home_dir: Path) -> list[str]:
    flows_dir = home_dir / "flows"
    _assert_not_symlink_file(flows_dir, label="flows directory")
    if not flows_dir.is_dir():
        return []
    flows: list[str] = []
    for entry in sorted(flows_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file():
            continue
        if not entry.name.endswith(_FLOW_SUFFIX):
            continue
        stem = entry.name[: -len(_FLOW_SUFFIX)]
        if stem and NAME_RE.match(stem):
            flows.append(entry.name)
    return flows


def inspect_agpkg_home(home_dir: Path) -> dict[str, Any]:
    """Read-only inspection of an ``$AGPKG_HOME`` directory (never reads or exposes secrets)."""
    resolved = _validate_home_path(home_dir, label="AGPKG_HOME")
    if not resolved.exists():
        return {
            "exists": False,
            "path": str(resolved),
            "envs": [],
            "harnesses": [],
            "isolated_binaries": [],
            "profiles": [],
            "flows": [],
            "active_profile": "default",
        }

    envs_dir = resolved / "envs"
    _assert_not_symlink_file(envs_dir, label="envs directory")
    envs: list[str] = []
    if envs_dir.is_dir():
        for entry in sorted(envs_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if NAME_RE.match(entry.name):
                envs.append(entry.name)

    profiles_path = resolved / "profiles.json"
    _assert_not_symlink_file(profiles_path, label="profiles.json")
    profiles: list[str] = []
    active_profile = "default"
    if profiles_path.is_file():
        pstore = load_profiles_store(resolved)
        profiles = sorted(pstore.profiles.keys())
        active_profile = pstore.active_profile

    harnesses_path = resolved / "harnesses.json"
    _assert_not_symlink_file(harnesses_path, label="harnesses.json")
    harnesses: list[str] = []
    if harnesses_path.is_file():
        try:
            raw_h = json.loads(harnesses_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AgpkgError(f"Failed to read {harnesses_path}: {exc}") from exc
        if isinstance(raw_h, dict) and isinstance(raw_h.get("harnesses"), dict):
            harnesses = sorted(str(k) for k in raw_h["harnesses"])

    isolated_binaries = _discover_isolated_binary_names(resolved)
    flows = _list_valid_flow_filenames(resolved)
    return sanitize_json_value(
        {
            "exists": True,
            "path": str(resolved),
            "envs": envs,
            "harnesses": harnesses,
            "isolated_binaries": isolated_binaries,
            "profiles": profiles,
            "flows": flows,
            "active_profile": active_profile,
        }
    )


def _import_profiles_section(
    src_resolved: Path,
    tgt_resolved: Path,
    *,
    overwrite: bool,
    imported: list[str],
    skipped: list[str],
    warnings: list[str],
) -> None:
    src_profiles_path = src_resolved / "profiles.json"
    _assert_not_symlink_file(src_profiles_path, label="source profiles.json")
    if not src_profiles_path.is_file():
        return

    try:
        raw_obj = json.loads(src_profiles_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AgpkgError(f"Failed to read source profiles {src_profiles_path}: {exc}") from exc
    if not isinstance(raw_obj, dict):
        raise AgpkgError(f"Invalid source profiles payload in {src_profiles_path}")

    raw_profiles = raw_obj.get("profiles") or {}
    if not isinstance(raw_profiles, dict):
        raise AgpkgError(f"Invalid 'profiles' mapping in {src_profiles_path}")

    validated_specs: list[ModelProfileSpec] = []
    for pname, praw in sorted(raw_profiles.items(), key=lambda kv: str(kv[0])):
        try:
            spec = ModelProfileSpec.model_validate(praw)
        except ValidationError as exc:
            msg = redact_secrets(str(exc)).strip()
            raise AgpkgError(f"Invalid profile {pname!r} in source profiles.json: {msg}") from exc
        if spec.name != pname:
            raise AgpkgError(
                f"Mismatched profile key {pname!r} vs spec.name {spec.name!r} in profiles.json"
            )
        validated_specs.append(spec)

    tgt_profiles_path = tgt_resolved / "profiles.json"
    _assert_not_symlink_file(tgt_profiles_path, label="target profiles.json")
    tgt_store = (
        load_profiles_store(tgt_resolved)
        if tgt_profiles_path.is_file()
        else ProfilesStore()
    )

    changed = False
    for spec in validated_specs:
        if spec.name in BUILTIN_PROFILES:
            skipped.append(spec.name)
            warnings.append(f"Skipped reserved built-in profile name {spec.name!r}")
            continue
        if spec.name in tgt_store.profiles and not overwrite:
            skipped.append(spec.name)
            continue
        tgt_store.profiles[spec.name] = spec
        imported.append(spec.name)
        changed = True

    src_active = str(raw_obj.get("active_profile") or "default").strip() or "default"
    if (
        tgt_store.active_profile == "default"
        and src_active != "default"
        and (src_active in BUILTIN_PROFILES or src_active in tgt_store.profiles)
    ):
        tgt_store.active_profile = src_active
        changed = True

    if changed:
        _save_profiles_store(tgt_store, tgt_resolved)


def _rewrite_harness_spec(
    spec: CustomHarnessSpec,
    *,
    src_resolved: Path,
    tgt_resolved: Path,
    src_raw: Path | None,
) -> CustomHarnessSpec:
    payload = spec.model_dump(mode="json")
    payload["binary"] = _rewrite_harnesses_prefix(
        str(payload["binary"]),
        src_root=src_resolved,
        tgt_root=tgt_resolved,
        src_raw=src_raw,
    )
    payload["argv_template"] = [
        _rewrite_harnesses_prefix(
            str(arg),
            src_root=src_resolved,
            tgt_root=tgt_resolved,
            src_raw=src_raw,
        )
        for arg in payload.get("argv_template", [])
    ]
    payload["env_overrides"] = {
        str(k): _rewrite_harnesses_prefix(
            str(v),
            src_root=src_resolved,
            tgt_root=tgt_resolved,
            src_raw=src_raw,
        )
        for k, v in (payload.get("env_overrides") or {}).items()
    }
    try:
        return CustomHarnessSpec.model_validate(payload)
    except ValidationError as exc:
        raise AgpkgError(format_sanitized_validation_error(exc)) from exc


def _create_empty_harness_home(harness_dir: Path) -> None:
    harness_home = harness_dir / "home"
    _ensure_private_dir(harness_home, root=harness_dir)
    for xdg_sub in ("config", "cache", "data", "state"):
        _ensure_private_dir(harness_home / ".xdg" / xdg_sub, root=harness_home)


def _copy_harness_payload_dir(
    src_h_dir: Path,
    tgt_h_dir: Path,
    *,
    src_resolved: Path,
    tgt_resolved: Path,
    src_raw: Path | None,
    overwrite: bool,
) -> bool:
    """Copy `{pkg,bin}` for one harness into target without copying auth/session `home/`."""
    if src_h_dir.is_symlink() or not src_h_dir.is_dir():
        raise AgpkgError(f"Refusing symlinked or non-directory harness folder: {src_h_dir}")
    if not NAME_RE.match(src_h_dir.name):
        raise AgpkgError(f"Invalid harness directory name {src_h_dir.name!r}")

    _assert_no_symlink_components(tgt_h_dir, root=tgt_resolved / "harnesses")
    has_existing = tgt_h_dir.exists() and (
        (tgt_h_dir / "pkg").exists() or (tgt_h_dir / "bin").exists()
    )
    if has_existing and not overwrite:
        _create_empty_harness_home(tgt_h_dir)
        return False

    tgt_harnesses_root = tgt_resolved / "harnesses"
    _ensure_private_dir(tgt_harnesses_root, root=tgt_resolved)
    stage_dir = (
        tgt_harnesses_root
        / f".tmp-import-{src_h_dir.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    )
    try:
        _ensure_private_dir(stage_dir, root=tgt_harnesses_root)
        for sub_name in ("pkg", "bin"):
            src_sub = src_h_dir / sub_name
            _assert_not_symlink_file(src_sub, label=f"source harness {sub_name}")
            if not src_sub.exists():
                continue
            _safe_copy_tree(
                src_sub,
                stage_dir / sub_name,
                allowed_target_root=src_sub,
                dir_mode=0o700,
            )
            if sub_name == "bin":
                _rewrite_bin_wrappers(
                    stage_dir / "bin",
                    src_root=src_resolved,
                    tgt_root=tgt_resolved,
                    src_raw=src_raw,
                )
        _create_empty_harness_home(stage_dir)

        if tgt_h_dir.exists():
            _safe_rmtree(tgt_h_dir)
        stage_dir.replace(tgt_h_dir)
        os.chmod(tgt_h_dir, 0o700)
        return True
    except BaseException:
        with contextlib.suppress(OSError):
            _safe_rmtree(stage_dir)
        raise


def _linked_harness_dir_name(spec: CustomHarnessSpec, src_resolved: Path) -> str | None:
    try:
        bin_path = Path(spec.binary)
    except OSError:
        return None
    if not bin_path.is_absolute():
        return None
    src_harnesses_root = src_resolved / "harnesses"
    with contextlib.suppress(ValueError):
        rel = bin_path.relative_to(src_harnesses_root)
        if rel.parts and NAME_RE.match(rel.parts[0]):
            return rel.parts[0]
    return None


def _import_harnesses_section(
    src_resolved: Path,
    tgt_resolved: Path,
    *,
    src_raw: Path | None,
    overwrite: bool,
    imported: list[str],
    skipped: list[str],
    warnings: list[str],
) -> None:
    src_harnesses_root = src_resolved / "harnesses"
    _assert_not_symlink_file(src_harnesses_root, label="source harnesses directory")
    src_harnesses_json = src_resolved / "harnesses.json"
    _assert_not_symlink_file(src_harnesses_json, label="source harnesses.json")

    src_specs: dict[str, CustomHarnessSpec] = {}
    if src_harnesses_json.is_file():
        src_store = _read_harnesses_store_unlocked(src_harnesses_json)
        src_specs = dict(src_store.harnesses)

    src_dirs: dict[str, Path] = {}
    if src_harnesses_root.is_dir():
        for entry in sorted(src_harnesses_root.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            if entry.is_symlink():
                raise AgpkgError(f"Refusing symlinked harness directory in source: {entry}")
            if not entry.is_dir():
                continue
            if not NAME_RE.match(entry.name):
                warnings.append(f"Ignored invalid harness directory name {entry.name!r}")
                continue
            src_dirs[entry.name] = entry

    if not src_specs and not src_dirs:
        return

    tgt_harnesses_root = tgt_resolved / "harnesses"
    _ensure_private_dir(tgt_harnesses_root, root=tgt_resolved)
    copied_dirs: set[str] = set()

    with _harnesses_file_lock(tgt_resolved):
        tgt_json_path = tgt_resolved / "harnesses.json"
        _assert_not_symlink_file(tgt_json_path, label="target harnesses.json")
        tgt_store = _read_harnesses_store_unlocked(tgt_json_path)
        store_changed = False

        for h_name in sorted(src_specs.keys()):
            spec = src_specs[h_name]
            linked_dir = _linked_harness_dir_name(spec, src_resolved)
            dir_key = (
                linked_dir
                if linked_dir in src_dirs
                else (h_name if h_name in src_dirs else None)
            )

            if h_name in tgt_store.harnesses and not overwrite:
                skipped.append(h_name)
                if dir_key:
                    copied_dirs.add(dir_key)
                continue

            if dir_key is not None:
                _copy_harness_payload_dir(
                    src_dirs[dir_key],
                    tgt_harnesses_root / dir_key,
                    src_resolved=src_resolved,
                    tgt_resolved=tgt_resolved,
                    src_raw=src_raw,
                    overwrite=overwrite,
                )
                copied_dirs.add(dir_key)

            rewritten_spec = _rewrite_harness_spec(
                spec,
                src_resolved=src_resolved,
                tgt_resolved=tgt_resolved,
                src_raw=src_raw,
            )
            tgt_store.harnesses[h_name] = rewritten_spec
            imported.append(h_name)
            store_changed = True

        # Copy standalone directory-only harnesses (e.g. harnesses/dsh without registry entry)
        for dir_name in sorted(src_dirs.keys()):
            if dir_name in copied_dirs:
                continue
            tgt_h_dir = tgt_harnesses_root / dir_name
            copied = _copy_harness_payload_dir(
                src_dirs[dir_name],
                tgt_h_dir,
                src_resolved=src_resolved,
                tgt_resolved=tgt_resolved,
                src_raw=src_raw,
                overwrite=overwrite,
            )
            if dir_name not in imported and dir_name not in skipped:
                if copied:
                    imported.append(dir_name)
                else:
                    skipped.append(dir_name)

        if store_changed:
            _save_harnesses_store(tgt_store, tgt_resolved)


def _import_envs_section(
    src_resolved: Path,
    tgt_resolved: Path,
    *,
    overwrite: bool,
    imported: list[str],
    skipped: list[str],
    warnings: list[str],
) -> None:
    src_envs_root = src_resolved / "envs"
    _assert_not_symlink_file(src_envs_root, label="source envs directory")
    if not src_envs_root.is_dir():
        return

    tgt_envs_root = tgt_resolved / "envs"
    _ensure_private_dir(tgt_envs_root, root=tgt_resolved)

    for entry in sorted(src_envs_root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            raise AgpkgError(f"Refusing symlinked env directory in source: {entry}")
        if not entry.is_dir():
            continue
        if not NAME_RE.match(entry.name):
            warnings.append(f"Ignored invalid env slug {entry.name!r}")
            continue

        dst_env = tgt_envs_root / entry.name
        _assert_not_symlink_file(dst_env, label=f"target env {entry.name}")
        if dst_env.exists() and not overwrite:
            skipped.append(entry.name)
            continue

        stage_env = (
            tgt_envs_root / f".tmp-import-{entry.name}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        try:
            _safe_copy_tree(
                entry,
                stage_env,
                allowed_target_root=entry,
                dir_mode=0o700,
            )
            if dst_env.exists():
                _safe_rmtree(dst_env)
            stage_env.replace(dst_env)
            os.chmod(dst_env, 0o700)
            imported.append(entry.name)
        except BaseException:
            with contextlib.suppress(OSError):
                _safe_rmtree(stage_env)
            raise


def _read_private_text_nofollow(path: Path, *, max_bytes: int = _WRAPPER_TEXT_MAX_BYTES) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise AgpkgError(f"Failed to open source flow {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        raise AgpkgError(f"Failed to read source flow {path}: {exc}") from exc
    if len(raw) > max_bytes:
        raise AgpkgError(f"Source flow exceeds {max_bytes} byte limit: {path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AgpkgError(f"Source flow is not valid UTF-8: {path}") from exc


def _import_flows_section(
    src_resolved: Path,
    tgt_resolved: Path,
    *,
    overwrite: bool,
    imported: list[str],
    skipped: list[str],
    warnings: list[str],
) -> None:
    src_flows_dir = src_resolved / "flows"
    _assert_not_symlink_file(src_flows_dir, label="source flows directory")
    if not src_flows_dir.is_dir():
        return

    tgt_flows_dir = tgt_resolved / "flows"
    _ensure_private_dir(tgt_flows_dir, root=tgt_resolved)

    for entry in sorted(src_flows_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            raise AgpkgError(f"Refusing symlinked flow file in source: {entry}")
        if not entry.is_file():
            continue
        if not entry.name.endswith(_FLOW_SUFFIX):
            warnings.append(f"Ignored non-flow file in flows/: {entry.name}")
            continue
        stem = entry.name[: -len(_FLOW_SUFFIX)]
        if not stem or not NAME_RE.match(stem):
            warnings.append(f"Ignored invalid flow filename {entry.name!r}")
            continue

        dst_file = tgt_flows_dir / entry.name
        _assert_not_symlink_file(dst_file, label=f"target flow {entry.name}")
        if dst_file.exists() and not overwrite:
            skipped.append(entry.name)
            continue

        flow_text = _read_private_text_nofollow(entry)
        if has_likely_raw_secret(flow_text):
            raise AgpkgError(f"Refusing to import flow containing plaintext secret: {entry.name}")
        try:
            parse_flow_md(flow_text, resolve_recipes=False)
        except AgpkgError as exc:
            raise AgpkgError(
                redact_secrets(f"Invalid flow {entry.name} in source AGPKG_HOME: {exc}")
            ) from exc

        atomic_write_private_text(dst_file, flow_text)
        imported.append(entry.name)


def import_agpkg_home(
    source_home: Path,
    target_home: Path,
    *,
    include: tuple[str, ...] | list[str] = ("profiles", "harnesses", "envs", "flows"),
    overwrite: bool = False,
) -> dict[str, Any]:
    """Safely import non-secret profiles, harnesses, envs, and flows across AGPKG_HOME."""
    sections = _normalize_include_sections(include)
    src_raw_exp = Path(source_home).expanduser()
    src_resolved = _validate_home_path(source_home, label="source AGPKG_HOME")
    tgt_resolved = _validate_home_path(target_home, label="target AGPKG_HOME")

    if not src_resolved.exists() or not src_resolved.is_dir():
        raise AgpkgError(f"Source AGPKG_HOME directory does not exist: {src_resolved}")
    if src_resolved == tgt_resolved:
        raise AgpkgError(f"Refusing self-import: source and target match ({tgt_resolved})")
    if tgt_resolved.is_relative_to(src_resolved) or src_resolved.is_relative_to(tgt_resolved):
        raise AgpkgError(
            f"Refusing nested AGPKG_HOME import between {src_resolved} and {tgt_resolved}"
        )

    ensure_agpkg_layout(tgt_resolved)
    with contextlib.suppress(OSError):
        os.chmod(tgt_resolved, 0o700)

    imported: dict[str, list[str]] = {
        "profiles": [],
        "harnesses": [],
        "envs": [],
        "flows": [],
    }
    skipped: dict[str, list[str]] = {
        "profiles": [],
        "harnesses": [],
        "envs": [],
        "flows": [],
    }
    warnings: list[str] = []

    if "profiles" in sections:
        _import_profiles_section(
            src_resolved,
            tgt_resolved,
            overwrite=overwrite,
            imported=imported["profiles"],
            skipped=skipped["profiles"],
            warnings=warnings,
        )

    if "harnesses" in sections:
        _import_harnesses_section(
            src_resolved,
            tgt_resolved,
            src_raw=src_raw_exp,
            overwrite=overwrite,
            imported=imported["harnesses"],
            skipped=skipped["harnesses"],
            warnings=warnings,
        )

    if "envs" in sections:
        _import_envs_section(
            src_resolved,
            tgt_resolved,
            overwrite=overwrite,
            imported=imported["envs"],
            skipped=skipped["envs"],
            warnings=warnings,
        )

    if "flows" in sections:
        _import_flows_section(
            src_resolved,
            tgt_resolved,
            overwrite=overwrite,
            imported=imported["flows"],
            skipped=skipped["flows"],
            warnings=warnings,
        )

    return sanitize_json_value(
        {
            "ok": True,
            "source": str(src_resolved),
            "target": str(tgt_resolved),
            "include": list(sections),
            "overwrite": overwrite,
            "imported": imported,
            "skipped": skipped,
            "warnings": warnings,
        }
    )
