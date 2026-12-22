"""Reusable helper for creating temporary executable mock CLI harnesses in tests."""

from __future__ import annotations

import stat
import sys
from pathlib import Path
from typing import Any

from agpkg.harnesses import CustomHarnessSpec, register_custom_harness

_DEFAULT_MOCK_SCRIPT = """#!{python}
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--prompt", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--workspace", default="")
    parser.add_argument("--harness-home", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--boot-doc", default="")
    parser.add_argument("--readonly", action="store_true")
    parser.add_argument("--write", action="store_true")
    args, _ = parser.parse_known_args()

    cfg = {config_json}
    if args.version:
        sleep_s = float(cfg.get("version_sleep_s", 0.0))
        if sleep_s > 0:
            time.sleep(sleep_s)
        err_msg = str(cfg.get("version_stderr", ""))
        if err_msg:
            sys.stderr.write(err_msg + "\\n")
        out_msg = str(cfg.get("version_stdout", "mock-harness 1.2.3"))
        if out_msg:
            sys.stdout.write(out_msg + "\\n")
        return int(cfg.get("version_exit_code", 0))

    exec_sleep_s = float(cfg.get("sleep_s", 0.0))
    if exec_sleep_s > 0:
        time.sleep(exec_sleep_s)

    ws = Path(args.workspace or os.getcwd())
    write_rel = cfg.get("write_relpath")
    write_content = cfg.get("write_content", "")
    if write_rel and (args.write or bool(cfg.get("write_even_if_readonly", False))):
        target = ws / str(write_rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(write_content), encoding="utf-8")

    summary = str(cfg.get("summary", "mock run completed"))
    echo_env = cfg.get("echo_env_var")
    if echo_env:
        val = os.environ.get(str(echo_env), "<unset>")
        summary = f"{{summary}} env={{val}}"

    blocked_env = cfg.get("check_blocked_env_var")
    if blocked_env:
        val = os.environ.get(str(blocked_env), "<unset>")
        summary = f"{{summary}} blocked={{val}}"

    stderr_text = str(cfg.get("stderr", ""))
    if stderr_text:
        sys.stderr.write(stderr_text + "\\n")

    fmt = str(cfg.get("output_format", "text"))
    if fmt == "json":
        sys.stdout.write(
            json.dumps(
                {{
                    "meta": {{
                        "run_id": args.run_id,
                        "model": args.model,
                        "readonly": args.readonly,
                    }},
                    "result": {{"summary": summary}},
                }}
            )
            + "\\n"
        )
    elif fmt == "jsonl":
        sys.stdout.write(json.dumps({{"type": "status", "run_id": args.run_id}}) + "\\n")
        sys.stdout.write(
            json.dumps({{"type": "result", "result": {{"summary": summary}}}}) + "\\n"
        )
    else:
        sys.stdout.write(summary + "\\n")

    return int(cfg.get("exit_code", 0))


if __name__ == "__main__":
    raise SystemExit(main())
"""


def create_mock_harness_script(
    script_path: Path,
    *,
    output_format: str = "text",
    summary: str = "mock run completed",
    write_relpath: str | None = None,
    write_content: str = "",
    write_even_if_readonly: bool = False,
    exit_code: int = 0,
    stderr: str = "",
    sleep_s: float = 0.0,
    version_stdout: str = "mock-harness 1.2.3",
    version_stderr: str = "",
    version_exit_code: int = 0,
    version_sleep_s: float = 0.0,
    echo_env_var: str | None = None,
    check_blocked_env_var: str | None = None,
) -> Path:
    """Create an executable mock CLI harness script at ``script_path``."""
    cfg: dict[str, Any] = {
        "output_format": output_format,
        "summary": summary,
        "write_relpath": write_relpath,
        "write_content": write_content,
        "write_even_if_readonly": write_even_if_readonly,
        "exit_code": exit_code,
        "stderr": stderr,
        "sleep_s": sleep_s,
        "version_stdout": version_stdout,
        "version_stderr": version_stderr,
        "version_exit_code": version_exit_code,
        "version_sleep_s": version_sleep_s,
        "echo_env_var": echo_env_var,
        "check_blocked_env_var": check_blocked_env_var,
    }
    script_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = _DEFAULT_MOCK_SCRIPT.format(
        python=sys.executable,
        config_json=repr(cfg),
    )
    script_path.write_text(rendered, encoding="utf-8")
    current_mode = script_path.stat().st_mode
    script_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


def register_mock_custom_harness(
    *,
    name: str,
    binary: Path,
    agpkg_home: Path,
    output_format: str = "json",
    result_json_path: str = "result.summary",
    auth_env_vars: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
) -> CustomHarnessSpec:
    """Register a mock CLI harness under ``agpkg_home/harnesses.json``."""
    spec = CustomHarnessSpec(
        name=name,
        binary=str(binary),
        argv_template=[
            "--prompt",
            "{prompt}",
            "--model",
            "{model}",
            "--workspace",
            "{workspace}",
            "--harness-home",
            "{harness_home}",
            "--run-id",
            "{run_id}",
            "--boot-doc",
            "{boot_doc}",
        ],
        readonly_args=["--readonly"],
        write_args=["--write"],
        auth_env_vars=list(auth_env_vars or []),
        env_overrides=dict(env_overrides or {}),
        output_format=output_format,
        result_json_path=result_json_path,
        fast_model="mock-fast",
        balanced_model="mock-balanced",
        strong_model="mock-strong",
        description="Temporary test harness",
    )
    return register_custom_harness(spec, agpkg_home=agpkg_home)
