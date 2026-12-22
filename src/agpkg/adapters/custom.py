"""Pluggable custom CLI harness adapter driven by $AGPKG_HOME/harnesses.json."""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import Any

from agpkg.adapters.base import (
    HarnessAdapter,
    MountArtifacts,
    build_system_prompt_body,
    effective_roles,
    format_agent_name,
    guard_not_home_target,
    resolve_model,
    resolve_run_dir,
)
from agpkg.harnesses import (
    _PROVIDER_ENDPOINT_ENV_RE,
    _SENSITIVE_ENV_NAME_RE,
    RESERVED_ISOLATION_ENV_VARS,
    CustomHarnessSpec,
)
from agpkg.paths import write_redacted_text
from agpkg.profiles import resolve_custom_profile_spec
from agpkg.schema import ModelTier, Recipe, RunState


def extract_dotted_json_value(doc: Any, dotted_path: str) -> str:
    """Walk a dotted field path across nested dicts/lists and return stripped string text."""
    cur: Any = doc
    for seg in dotted_path.split("."):
        if isinstance(cur, dict):
            if seg not in cur:
                return ""
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit():
            idx = int(seg)
            if idx < 0 or idx >= len(cur):
                return ""
            cur = cur[idx]
        else:
            return ""
    if isinstance(cur, str):
        return cur.strip()
    if isinstance(cur, (int, float, bool)):
        return str(cur)
    return ""


_ARGV_TOKEN_RE = re.compile(
    r"(?<!\$)\{(?:prompt|model|workspace|harness_home|run_id|boot_doc|run_dir)\}"
)
_ENV_TOKEN_RE = re.compile(r"\{(?:harness_home|workspace|run_id)\}")


def _expand_placeholders(
    template: str,
    mapping: dict[str, str],
    *,
    pattern: re.Pattern[str] = _ARGV_TOKEN_RE,
) -> str:
    return pattern.sub(lambda match: mapping.get(match.group(0), match.group(0)), template)


class CustomCliAdapter(HarnessAdapter):
    """Execute and mount recipes for a user-registered custom CLI harness."""

    def __init__(self, spec: CustomHarnessSpec) -> None:
        self.spec = spec
        self.harness = spec.name

    def resolve_model(
        self,
        tier: ModelTier,
        model_profile: str = "default",
        *,
        agpkg_home: Path | None = None,
    ) -> str:
        if model_profile and model_profile not in ("default", "deepseek-test"):
            custom = resolve_custom_profile_spec(model_profile, agpkg_home=agpkg_home)
            if custom is not None:
                return custom.model_for_tier(tier)
        if self.spec.base_harness != "custom" and (
            model_profile == "deepseek-test"
            or not (
                self.spec.fast_model or self.spec.balanced_model or self.spec.strong_model
            )
        ):
            return resolve_model(
                tier,
                self.spec.base_harness,
                model_profile,
                agpkg_home=agpkg_home,
            )
        return self.spec.model_for_tier(tier)

    def build_env_overrides(
        self,
        *,
        harness_home: Path,
        workspace_dir: Path | str,
        run_id: str,
    ) -> dict[str, str]:
        mapping = {
            "{harness_home}": str(harness_home),
            "{workspace}": str(workspace_dir),
            "{run_id}": run_id,
        }
        env_overrides: dict[str, str] = {}
        for key, raw_val in self.spec.env_overrides.items():
            if (
                key.upper() in RESERVED_ISOLATION_ENV_VARS
                or _SENSITIVE_ENV_NAME_RE.search(key)
                or _PROVIDER_ENDPOINT_ENV_RE.search(key)
            ):
                continue
            env_overrides[key] = _expand_placeholders(raw_val, mapping, pattern=_ENV_TOKEN_RE)

        xdg_root = harness_home / ".xdg"
        env_overrides.update(
            {
                "HOME": str(harness_home),
                "XDG_CONFIG_HOME": str(xdg_root / "config"),
                "XDG_CACHE_HOME": str(xdg_root / "cache"),
                "XDG_DATA_HOME": str(xdg_root / "data"),
                "XDG_STATE_HOME": str(xdg_root / "state"),
            }
        )
        base = self.spec.base_harness
        if base in ("dsh", "custom"):
            env_overrides["DSH_HOME"] = str(harness_home / ".dsh")
            env_overrides["DSH_AGENTS_HOME"] = str(harness_home / ".agents")
        if base in ("claude", "custom"):
            env_overrides["CLAUDE_CONFIG_DIR"] = str(harness_home / ".claude")
        if base in ("codex", "custom"):
            env_overrides["CODEX_HOME"] = str(harness_home / ".codex")
        if base in ("agy", "custom"):
            env_overrides["GEMINI_CLI_HOME"] = str(harness_home / ".gemini")
            env_overrides["AGY_ISOLATED_HOME"] = str(harness_home)

        return env_overrides

    def build_headless_command(
        self,
        *,
        binary: str,
        prompt: str,
        model: str,
        workspace_dir: Path | str,
        harness_home: Path,
        run_id: str,
        boot_doc_path: str | Path,
        is_readonly: bool,
        run_dir: str | Path | None = None,
    ) -> list[str]:
        effective_run_dir = Path(run_dir) if run_dir is not None else Path(boot_doc_path).parent
        mapping = {
            "{prompt}": prompt,
            "{model}": model,
            "{workspace}": str(workspace_dir),
            "{harness_home}": str(harness_home),
            "{run_id}": run_id,
            "{boot_doc}": str(boot_doc_path),
            "{run_dir}": str(effective_run_dir),
        }
        extra_args = self.spec.readonly_args if is_readonly else self.spec.write_args
        template_args = [*self.spec.argv_template, *extra_args]
        expanded = [_expand_placeholders(arg, mapping) for arg in template_args]
        if (
            self.spec.base_harness == "dsh"
            and "--patch" not in expanded
            and expanded
            and expanded[0] == "headless"
        ):
            expanded = [
                "headless",
                "--patch",
                str(effective_run_dir / "dsh-runner.yml"),
                *expanded[1:],
            ]
        return [binary, *expanded]

    def extract_assistant_text(
        self,
        raw_stdout: str,
        *,
        join_messages: bool = False,
    ) -> tuple[str, bool]:
        text = (raw_stdout or "").strip()
        if not text:
            return "", False

        fmt = self.spec.output_format
        if fmt == "text":
            return text, False

        def _extract_from_doc(doc: Any) -> str:
            if not isinstance(doc, dict):
                return ""
            if self.spec.result_json_path:
                val = extract_dotted_json_value(doc, self.spec.result_json_path)
                if val:
                    return val
            if (
                self.spec.base_harness == "codex"
                and doc.get("type") == "item.completed"
                and isinstance(doc.get("item"), dict)
                and doc["item"].get("type") == "agent_message"
            ):
                msg_text = str(doc["item"].get("text") or "").strip()
                if msg_text:
                    return msg_text
            if self.spec.base_harness == "dsh" and doc.get("type") in (
                "final",
                "assistant",
                "message",
                "text",
            ):
                val = str(doc.get("text") or doc.get("content") or "").strip()
                if val:
                    return val
            if self.spec.base_harness == "opencode" and doc.get("type") == "text":
                part = doc.get("part")
                raw_val = part.get("text") if isinstance(part, dict) else doc.get("text")
                val = str(raw_val or "").strip()
                if val:
                    return val
            for key in ("result", "response", "text", "output", "content"):
                val = doc.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            msg = doc.get("message")
            if isinstance(msg, dict):
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
            return ""

        if fmt == "json":
            for cand in (text, *reversed(text.splitlines())):
                s = cand.strip()
                if not s.startswith("{"):
                    continue
                with contextlib.suppress(json.JSONDecodeError):
                    doc = json.loads(s)
                    extracted = _extract_from_doc(doc)
                    if extracted:
                        return extracted, True
            return text, False

        # fmt == "jsonl"
        msgs: list[str] = []
        for line in text.splitlines():
            s = line.strip()
            if not s.startswith("{"):
                continue
            with contextlib.suppress(json.JSONDecodeError):
                doc = json.loads(s)
                extracted = _extract_from_doc(doc)
                if extracted:
                    msgs.append(extracted)
        if msgs:
            return ("\n".join(msgs) if join_messages else msgs[-1]), True
        return text, False

    def mount(
        self,
        recipe: Recipe,
        run_state: RunState,
        target_root: Path,
        recipe_dir: Path,
        store_dir: Path | None = None,
        shims_dir: Path | None = None,
        phase: int | None = None,
    ) -> MountArtifacts:
        guard_not_home_target(target_root)
        artifacts = MountArtifacts()
        roles = effective_roles(recipe, phase=phase)
        run_dir = resolve_run_dir(run_state)

        for role, explicit_role in roles:
            agent_name = format_agent_name(recipe, role, explicit_role=explicit_role)
            body = build_system_prompt_body(
                recipe=recipe,
                role=role,
                run_state=run_state,
                recipe_dir=recipe_dir,
                store_dir=store_dir,
                shims_dir=shims_dir,
                mcp_config_path=None,
            )
            boot_filename = f"BOOT-{role.id}.md" if explicit_role else "BOOT.md"
            boot_path = run_dir / boot_filename
            write_redacted_text(boot_path, body)
            artifacts.generated_files.append(boot_path)
            artifacts.agent_names.append(agent_name)

        return artifacts
