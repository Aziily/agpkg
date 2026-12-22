"""High-fidelity integration helpers for NVlabs/nanolize under agpkg.

Preserves upstream's four-role architecture (Controller, Author, Test Designer/Reviewer,
deterministic Verifier) and bubblewrap (bwrap) confinement without patching upstream code:

- Installs a non-shell Python shim (`agpkg-nanolize-runner-env`) that injects allowed LLM
  credentials from a 0600 JSON file hidden inside bwrap, working around upstream's SYSTEM_ENV
  whitelist without placing secrets on argv or in config.json.
- Generates strictly schema-compliant `claude-runners.json` for upstream `_claude_session.py`.
- Probes `nanolize serve` over stdio MCP JSON-RPC with isolated XDG_CACHE_HOME/CODEX_HOME.
- Deterministically verifies completed nanolize job artifacts and cleans up run state.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agpkg.adapters.base import dedupe_preserve_order, resolve_run_dir
from agpkg.errors import AgpkgError
from agpkg.paths import (
    atomic_write_private_text,
    atomic_write_text,
    run_dir_for,
    validate_run_id,
    write_redacted_json,
    write_redacted_text,
)
from agpkg.redaction import redact_secrets
from agpkg.runner import (
    _load_and_guard_non_terminal_run,
    _run_state_lock,
    _save_run_state_locked,
    append_audit_log,
    load_run_state,
)
from agpkg.schema import EnvMetadata, RunState, RunStatus
from agpkg.store import isolated_git_env

NANOLIZE_UPSTREAM_SHA = "7924214e0b423096f5aa33aa61e98450fb0cdc4a"
RUNNER_ENV_SHIM_NAME = "agpkg-nanolize-runner-env"
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_nanolize_job_id(job_id: str) -> str:
    """Validate a nanolize job_id to prevent path traversal outside state_root/jobs/jobs/."""
    if (
        not isinstance(job_id, str)
        or not job_id
        or job_id in (".", "..")
        or "/" in job_id
        or "\\" in job_id
        or "\x00" in job_id
        or ".." in job_id
        or not _JOB_ID_RE.match(job_id)
    ):
        raise AgpkgError(
            f"Invalid nanolize job_id {job_id!r}: must match {_JOB_ID_RE.pattern} "
            "without path separators"
        )
    return job_id


# Environment variables allowed into runner-env.json (never written to argv or redacted logs).
RUNNER_ENV_KEYS: tuple[str, ...] = (
    "DEEPSEEK_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)

_DEEPSEEK_TEST_DEFAULTS: dict[str, str] = {
    "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
    "ANTHROPIC_MODEL": "deepseek-flash",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-flash",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-flash",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash",
    "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek-flash",
}

_SHIM_MODE = stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH

_RUNNER_ENV_SHIM_BODY = """import json
import os
import sys

PROTECTED_KEYS = frozenset({
    "NANOLIZE_PRIVATE_PATHS",
    "NANOLIZE_PRIVATE_PATHS_JSON",
    "NANOLIZE_RUNNER_DEADLINE",
    "PYTHONPATH",
    "PATH",
})


def _parse_args(argv: list[str]) -> tuple[str, list[str]]:
    env_file: str | None = None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            cmd = argv[idx + 1 :]
            if not env_file or not cmd:
                raise SystemExit(
                    "usage: agpkg-nanolize-runner-env --env-file <path> -- <cmd...>"
                )
            return env_file, cmd
        if arg == "--env-file":
            if idx + 1 >= len(argv):
                raise SystemExit("missing value for --env-file")
            env_file = argv[idx + 1]
            idx += 2
            continue
        if arg.startswith("--env-file="):
            env_file = arg.split("=", 1)[1]
            idx += 1
            continue
        raise SystemExit(f"unknown option: {arg}")
    raise SystemExit("usage: agpkg-nanolize-runner-env --env-file <path> -- <cmd...>")


def _prepend_path(extra: object) -> None:
    if isinstance(extra, str):
        parts = [p for p in extra.split(os.pathsep) if p]
    elif isinstance(extra, list):
        parts = [str(p) for p in extra if str(p)]
    else:
        return
    if not parts:
        return
    existing = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    merged: list[str] = []
    for entry in [*parts, *existing]:
        if entry not in merged:
            merged.append(entry)
    os.environ["PATH"] = os.pathsep.join(merged)


def main() -> None:
    env_file, cmd = _parse_args(sys.argv[1:])
    with open(env_file, encoding="utf-8") as fh:
        payload = json.load(fh)
    if not isinstance(payload, dict):
        raise SystemExit("runner env file must contain a JSON object")

    extra_path = payload.get("AGPKG_EXTRA_PATH")
    if extra_path:
        _prepend_path(extra_path)

    for key, value in payload.items():
        if key == "AGPKG_EXTRA_PATH" or key in PROTECTED_KEYS:
            continue
        if value is None:
            continue
        os.environ[str(key)] = str(value)

    if os.sep in cmd[0]:
        os.execv(cmd[0], cmd)
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
"""


def _resolve_agpkg_home(run_state: RunState) -> Path:
    return resolve_run_dir(run_state).parent.parent


def _temp_roots() -> list[Path]:
    raw_roots = ["/tmp", "/var/tmp", tempfile.gettempdir()]
    for var in ("TMPDIR", "TEMP", "TMP"):
        val = os.environ.get(var, "").strip()
        if val and os.path.isabs(val):
            raw_roots.append(val)
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_roots:
        for candidate in (Path(os.path.normpath(raw)), Path(raw).resolve()):
            if candidate not in seen:
                seen.add(candidate)
                roots.append(candidate)
    return roots


def _can_safely_expose(candidate: Path, hide_paths: Sequence[Path]) -> bool:
    """Return True iff exposing `candidate` violates no upstream bwrap hide/tmp invariants."""
    norm = Path(os.path.normpath(str(candidate)))
    try:
        real = candidate.resolve()
    except OSError:
        real = norm

    # Never expose filesystem root, home root, or /home.
    home = Path.home()
    forbidden_ancestors = [
        Path("/"),
        Path("/home"),
        home,
        home.resolve(),
        *_temp_roots(),
    ]
    for check_path in (norm, real):
        if not check_path.is_absolute():
            return False
        for forbidden in forbidden_ancestors:
            if forbidden == check_path or forbidden.is_relative_to(check_path):
                return False

    # Never expose a path that equals or is an ancestor of any hidden path.
    for hidden in hide_paths:
        hidden_norm = Path(os.path.normpath(str(hidden)))
        try:
            hidden_real = hidden.resolve()
        except OSError:
            hidden_real = hidden_norm
        for check_path in (norm, real):
            for h_path in (hidden_norm, hidden_real):
                if h_path == check_path or h_path.is_relative_to(check_path):
                    return False
    return True


def _is_unsafe_claude_wrapper(candidate: Path) -> bool:
    """Reject local shell wrappers (like claude-local) that source files outside bwrap."""
    if candidate.name == "claude-local":
        return True
    try:
        if candidate.is_file() and candidate.stat().st_size < 16384:
            head = candidate.read_bytes()[:2048]
            if head.startswith(b"#!") and (b"/sh" in head[:64] or b"bash" in head[:64]):
                text = head.decode("utf-8", errors="ignore")
                if ".env.local" in text or "claude-local" in text:
                    return True
    except OSError:
        return False
    return False


def _resolve_claude_bin(explicit: Path | None = None) -> Path | None:
    """Locate the actual Claude Code binary, avoiding shell wrappers that break under bwrap."""
    if explicit is not None:
        return explicit.expanduser()

    candidates: list[Path] = [
        Path.home() / ".harness" / "claude-code" / "node_modules" / ".bin" / "claude",
    ]
    which_claude = shutil.which("claude")
    if which_claude:
        candidates.append(Path(which_claude))

    for candidate in candidates:
        if (
            candidate.exists()
            and os.access(candidate, os.X_OK)
            and not _is_unsafe_claude_wrapper(candidate)
        ):
            return candidate
    return None


def _detect_site_packages(test_env_dir: Path) -> Path:
    """Locate or derive the site-packages directory inside `test_env_dir`."""
    lib_dir = test_env_dir / "lib"
    if lib_dir.is_dir():
        for entry in sorted(lib_dir.glob("python*/site-packages")):
            if entry.is_dir():
                return entry
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    return lib_dir / py_ver / "site-packages"


def _write_secret_json_0600(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write secret JSON with 0600 permissions and without logging values."""
    text = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    atomic_write_private_text(path, text)


def _choose_shebang(python_bin: Path | None, env_dir: Path) -> str:
    """Choose a safe Python shebang line within Linux's 127-byte interpreter limit."""
    candidates: list[Path] = []
    if python_bin is not None:
        candidates.append(python_bin.expanduser().resolve())
    venv_py = (env_dir / ".venv" / "bin" / "python").resolve()
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        candidates.append(venv_py)
    candidates.append(Path(sys.executable))

    for candidate in candidates:
        text = str(candidate)
        if " " not in text and len(f"#!{text}\n".encode()) < 120:
            return f"#!{text}"
    return "#!/usr/bin/env python3"


def install_runner_env_shim(env_dir: Path, python_bin: Path | None = None) -> Path:
    """Install the executable non-shell Python shim `agpkg-nanolize-runner-env`.

    The shim loads environment variables from `--env-file <json>` (prepending `AGPKG_EXTRA_PATH`
    to `PATH` and preserving `NANOLIZE_PRIVATE_PATHS*`, `NANOLIZE_RUNNER_DEADLINE`, `PYTHONPATH`,
    and existing `PATH`), then `os.execv`s the target Python runner command.
    """
    resolved_env_dir = Path(env_dir).expanduser().resolve()
    shims_dir = resolved_env_dir / "shims"
    shims_dir.mkdir(parents=True, exist_ok=True)
    shim_path = shims_dir / RUNNER_ENV_SHIM_NAME

    shebang = _choose_shebang(python_bin, resolved_env_dir)
    script = f"{shebang}\n{_RUNNER_ENV_SHIM_BODY}"

    atomic_write_text(shim_path, script)
    shim_path.chmod(_SHIM_MODE)
    return shim_path


def prepare_nanolize_run_assets(
    run_state: RunState,
    env_meta: EnvMetadata,
    *,
    model_profile: str = "deepseek-test",
    claude_bin: Path | None = None,
    state_root: Path | None = None,
    working_root: Path | None = None,
    test_env_dir: Path | None = None,
    target_pkg_name: str | None = None,
    source_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Prepare isolated runner-env.json (0600), claude-runners.json, and runner argv templates."""
    run_dir = resolve_run_dir(run_state)
    run_dir.mkdir(parents=True, exist_ok=True)

    resolved_state_root = (state_root or (run_dir / "nanolize-state")).expanduser().resolve()
    resolved_working_root = (working_root or (run_dir / "nanolize-work")).expanduser().resolve()
    resolved_test_env_dir = (
        (test_env_dir or (resolved_working_root / "test-env")).expanduser().resolve()
    )
    record_dir = resolved_working_root / "model-calls"

    resolved_state_root.mkdir(parents=True, exist_ok=True)
    resolved_working_root.mkdir(parents=True, exist_ok=True)
    record_dir.mkdir(parents=True, exist_ok=True)

    venv_dir = Path(env_meta.venv_dir).expanduser().resolve() if env_meta.venv_dir else None
    venv_python = venv_dir / "bin" / "python" if venv_dir is not None else Path(sys.executable)
    shim_path = install_runner_env_shim(
        Path(env_meta.env_dir),
        python_bin=venv_python if venv_python.is_file() else None,
    )

    resolved_claude_bin = _resolve_claude_bin(claude_bin)
    node_which = shutil.which("node")
    resolved_node_bin = Path(node_which) if node_which else None

    # Build 0600 runner-env.json with allowed LLM vars + AGPKG_EXTRA_PATH.
    env_source: Mapping[str, str] = os.environ if source_env is None else source_env
    runner_env: dict[str, str] = {}
    for key in RUNNER_ENV_KEYS:
        val = env_source.get(key)
        if val:
            runner_env[key] = val

    if model_profile == "deepseek-test":
        if "ANTHROPIC_AUTH_TOKEN" not in runner_env and "DEEPSEEK_API_KEY" in runner_env:
            runner_env["ANTHROPIC_AUTH_TOKEN"] = runner_env["DEEPSEEK_API_KEY"]
        for key, default_val in _DEEPSEEK_TEST_DEFAULTS.items():
            runner_env.setdefault(key, default_val)

    extra_path_entries: list[str] = []
    if resolved_claude_bin is not None:
        extra_path_entries.append(str(resolved_claude_bin.parent))
    if resolved_node_bin is not None:
        extra_path_entries.append(str(resolved_node_bin.parent))
    extra_path_entries = dedupe_preserve_order(os.path.normpath(p) for p in extra_path_entries)
    if extra_path_entries:
        runner_env["AGPKG_EXTRA_PATH"] = os.pathsep.join(extra_path_entries)

    env_file = (run_dir / "runner-env.json").resolve()
    _write_secret_json_0600(env_file, runner_env)

    # Build strict upstream `_claude_session.py` hide & expose lists.
    target_repo_path = Path(run_state.target_repo).expanduser().resolve()
    code_index_path = (resolved_state_root / "code-index").resolve()
    hide_path_objs: list[Path] = [
        target_repo_path,
        resolved_working_root,
        code_index_path,
        env_file,
    ]
    hide_paths = dedupe_preserve_order(os.path.normpath(str(p)) for p in hide_path_objs)

    expose_candidates: list[Path] = []
    if venv_dir is not None:
        expose_candidates.append(venv_dir)
    expose_candidates.append(resolved_test_env_dir)
    if resolved_claude_bin is not None:
        expose_candidates.append(resolved_claude_bin.parent)
        try:
            claude_real_parent = resolved_claude_bin.resolve().parent
        except OSError:
            claude_real_parent = resolved_claude_bin.parent
        if claude_real_parent != resolved_claude_bin.parent:
            expose_candidates.append(claude_real_parent)
    if resolved_node_bin is not None:
        expose_candidates.append(resolved_node_bin.parent)
        try:
            node_real_parent = resolved_node_bin.resolve().parent
        except OSError:
            node_real_parent = resolved_node_bin.parent
        if node_real_parent != resolved_node_bin.parent:
            expose_candidates.append(node_real_parent)

    expose_paths = dedupe_preserve_order(
        os.path.normpath(str(candidate))
        for candidate in expose_candidates
        if _can_safely_expose(candidate, hide_path_objs)
    )

    author_block: dict[str, Any] = {
        "base_python": str(resolved_test_env_dir / "bin" / "python"),
        "dependencies": str(_detect_site_packages(resolved_test_env_dir)),
        "tools": "Bash,Read,Edit,Write",
        "attempts": 2,
        "retry_pause": 5,
    }
    if target_pkg_name:
        author_block["forbidden_in_dependencies"] = [target_pkg_name]

    controller_prefix_file = (run_dir / "controller-prompt-prefix.txt").resolve()
    write_redacted_text(
        controller_prefix_file,
        (
            "Controller JSON schema reminder: your final message MUST be a single JSON object "
            'with top-level keys "calls" (array of call objects, each having "tool", '
            '"arguments_json", "request_id", "background", "when"), "reason" (string), and '
            '"follow" (null or object).\n'
        ),
    )

    settings_payload: dict[str, Any] = {
        "model": "deepseek-flash" if model_profile == "deepseek-test" else None,
        "effort": None,
        "sandbox": "bwrap",
        "hide": hide_paths,
        "expose": expose_paths,
        "record_dir": str(record_dir),
        "author": author_block,
        "controller": {
            "tools": "Bash,Read",
            "prompt_prefix": [str(controller_prefix_file)],
        },
        "role": {
            "path": [str(resolved_test_env_dir / "bin")],
            "tools": "Bash,Read,Write",
        },
    }

    settings_path = (run_dir / "claude-runners.json").resolve()
    write_redacted_json(settings_path, settings_payload)

    base_prefix = [
        str(shim_path),
        "--env-file",
        str(env_file),
        "--",
        str(venv_python),
        "-P",
        "-m",
    ]
    runner_argv = [
        *base_prefix,
        "nanolize.runners.claude_author",
        "--settings",
        str(settings_path),
    ]
    controller_policy: dict[str, Any] = {
        "runner_argv": [
            *base_prefix,
            "nanolize.runners.claude_controller",
            "--settings",
            str(settings_path),
            "{result_path}",
            "{schema_path}",
        ],
    }
    check_validation: dict[str, Any] = {
        "runner_argv": [
            *base_prefix,
            "nanolize.runners.claude_role",
            "--settings",
            str(settings_path),
            "{result_path}",
            "{schema_path}",
        ],
    }

    return {
        "shim_path": str(shim_path),
        "env_file": str(env_file),
        "settings_path": str(settings_path),
        "state_root": str(resolved_state_root),
        "working_root": str(resolved_working_root),
        "test_env_dir": str(resolved_test_env_dir),
        "claude_bin": str(resolved_claude_bin) if resolved_claude_bin is not None else None,
        "strategy": "controller",
        "runner_argv": runner_argv,
        "controller_policy": controller_policy,
        "check_validation": check_validation,
    }


def _find_nanolize_bin(env_meta: EnvMetadata) -> Path | None:
    candidates: list[Path] = [Path(env_meta.shims_dir) / "nanolize"]
    if env_meta.venv_dir:
        candidates.append(Path(env_meta.venv_dir) / "bin" / "nanolize")
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("nanolize")
    return Path(found) if found else None


def _isolated_nanolize_env(env_meta: EnvMetadata, run_state: RunState) -> dict[str, str]:
    run_dir = resolve_run_dir(run_state)
    agpkg_home = _resolve_agpkg_home(run_state)
    cache_dir = agpkg_home / "cache"
    codex_home = run_dir / "codex-home"
    cache_dir.mkdir(parents=True, exist_ok=True)
    codex_home.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["XDG_CACHE_HOME"] = str(cache_dir)
    env["CODEX_HOME"] = str(codex_home)

    path_prefix: list[str] = [env_meta.shims_dir]
    if env_meta.venv_dir:
        path_prefix.append(str(Path(env_meta.venv_dir) / "bin"))
    existing_path = env.get("PATH", "")
    if existing_path:
        path_prefix.append(existing_path)
    env["PATH"] = os.pathsep.join(path_prefix)
    return env


def _read_jsonrpc_response(
    fd: int,
    buf: bytearray,
    *,
    expected_id: int,
    deadline: float,
) -> dict[str, Any]:
    """Read newline-delimited JSON-RPC messages until the response with `expected_id` arrives."""
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while True:
            while b"\n" in buf:
                nl = buf.index(b"\n")
                raw_line = bytes(buf[:nl]).strip()
                del buf[: nl + 1]
                if not raw_line:
                    continue
                try:
                    msg = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(msg, dict) and msg.get("id") == expected_id:
                    return msg

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for MCP JSON-RPC response id={expected_id}"
                )

            events = selector.select(timeout=min(remaining, 0.25))
            if not events:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EOFError(
                    f"MCP server closed stdout before replying to JSON-RPC id={expected_id}"
                )
            buf.extend(chunk)
    finally:
        with contextlib.suppress(Exception):
            selector.unregister(fd)
        selector.close()


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGTERM)
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2.0)
    else:
        with contextlib.suppress(OSError):
            proc.wait(timeout=1.0)


def probe_nanolize_mcp_stdio(
    env_meta: EnvMetadata,
    run_state: RunState,
    *,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Spawn `nanolize serve` via stdio, complete MCP handshake, and list available tools."""
    nanolize_bin = _find_nanolize_bin(env_meta)
    if nanolize_bin is None:
        raise AgpkgError("nanolize executable not found in env shims, venv, or PATH")

    env = _isolated_nanolize_env(env_meta, run_state)
    cwd = (
        run_state.workspace_dir
        if Path(run_state.workspace_dir).is_dir()
        else str(resolve_run_dir(run_state))
    )

    # Redirect stderr to a TemporaryFile instead of a PIPE so verbose server stderr (>64KB)
    # can never deadlock the child process while we read JSON-RPC messages on stdout.
    with tempfile.TemporaryFile() as stderr_sink:
        try:
            proc = subprocess.Popen(
                [str(nanolize_bin), "serve"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_sink,
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            raise AgpkgError(
                f"Failed to start nanolize MCP server: {redact_secrets(str(exc))}"
            ) from exc

        deadline = time.monotonic() + timeout_s
        stdout_buf = bytearray()

        try:
            if proc.stdin is None or proc.stdout is None:
                raise AgpkgError("Failed to open stdio pipes for nanolize MCP server")

            init_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "agpkg-probe", "version": "0.1.0"},
                },
            }
            proc.stdin.write((json.dumps(init_req) + "\n").encode("utf-8"))
            proc.stdin.flush()

            init_resp = _read_jsonrpc_response(
                proc.stdout.fileno(), stdout_buf, expected_id=1, deadline=deadline
            )
            if "error" in init_resp:
                raise AgpkgError(
                    f"MCP initialize failed: {redact_secrets(str(init_resp['error']))}"
                )

            initialized_notif = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            proc.stdin.write((json.dumps(initialized_notif) + "\n").encode("utf-8"))
            proc.stdin.flush()

            list_req = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {},
            }
            proc.stdin.write((json.dumps(list_req) + "\n").encode("utf-8"))
            proc.stdin.flush()

            list_resp = _read_jsonrpc_response(
                proc.stdout.fileno(), stdout_buf, expected_id=2, deadline=deadline
            )
            if "error" in list_resp:
                raise AgpkgError(
                    f"MCP tools/list failed: {redact_secrets(str(list_resp['error']))}"
                )

            raw_tools = list_resp.get("result", {}).get("tools", [])
            tool_names = [
                str(entry["name"])
                for entry in raw_tools
                if isinstance(entry, dict) and entry.get("name")
            ]
            return {
                "ok": True,
                "tool_count": len(tool_names),
                "tools": tool_names,
            }
        except (TimeoutError, EOFError, OSError) as exc:
            stderr_tail = ""
            with contextlib.suppress(OSError):
                stderr_sink.seek(0)
                stderr_bytes = stderr_sink.read()[-4096:]
                stderr_tail = redact_secrets(stderr_bytes.decode("utf-8", errors="replace")).strip()
            detail = f"{redact_secrets(str(exc))}"
            if stderr_tail:
                detail = f"{detail} (stderr: {stderr_tail})"
            raise AgpkgError(f"nanolize MCP probe failed: {detail}") from exc
        finally:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            _terminate_process_group(proc)
            if proc.stdout is not None:
                with contextlib.suppress(OSError):
                    proc.stdout.close()


def _load_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, f"Missing required artifact: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Failed to parse {path}: {exc}"
    if not isinstance(data, dict):
        return None, f"Expected JSON object in {path}"
    return data, None


def _first_int(*candidates: Any) -> int | None:
    for val in candidates:
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def _extract_token_counts(
    verification: Mapping[str, Any],
    baseline: Mapping[str, Any],
    state_doc: Mapping[str, Any] | None,
) -> tuple[int | None, int | None, float | None]:
    actual_size = (
        verification.get("actual_size")
        if isinstance(verification.get("actual_size"), Mapping)
        else {}
    )
    size_obj = verification.get("size") if isinstance(verification.get("size"), Mapping) else {}
    base_sm = (
        baseline.get("size_measurement")
        if isinstance(baseline.get("size_measurement"), Mapping)
        else {}
    )
    res_block = (
        state_doc.get("result")
        if (state_doc and isinstance(state_doc.get("result"), Mapping))
        else {}
    )
    res_size = res_block.get("size") if isinstance(res_block.get("size"), Mapping) else {}

    original_tokens = _first_int(
        actual_size.get("baseline_tokens"),
        size_obj.get("baseline_tokens"),
        size_obj.get("original_tokens"),
        verification.get("original_tokens"),
        baseline.get("original_tokens"),
        base_sm.get("total_tokens"),
        res_size.get("baseline_tokens"),
    )
    delivered_tokens = _first_int(
        actual_size.get("total_tokens"),
        actual_size.get("comparison_tokens"),
        size_obj.get("total_tokens"),
        size_obj.get("delivered_tokens"),
        verification.get("delivered_tokens"),
        res_size.get("total_tokens"),
    )
    reduction_pct: float | None = None
    if original_tokens is not None and delivered_tokens is not None and original_tokens > 0:
        reduction_pct = round(((original_tokens - delivered_tokens) / original_tokens) * 100.0, 2)
    return original_tokens, delivered_tokens, reduction_pct


def _is_agpkg_untracked_harness_line(
    porcelain_line: str,
    repo_path: Path | None = None,
) -> bool:
    """Return True iff a git status --porcelain line is an untracked agpkg harness entry."""
    if not porcelain_line.startswith("?? "):
        return False
    rel = porcelain_line[3:].strip().strip('"')
    if rel in {
        ".claude",
        ".claude/",
        ".agents",
        ".agents/",
        ".codex",
        ".codex/",
        ".dsh",
        ".dsh/",
        ".mcp.json",
    } or rel.startswith((".claude/", ".agents/", ".codex/", ".dsh/")):
        return True
    if rel == "AGENTS.md" and repo_path is not None:
        agents_md = repo_path / "AGENTS.md"
        if not agents_md.is_symlink() and agents_md.is_file():
            try:
                content = agents_md.read_text(encoding="utf-8", errors="ignore")
                if "<!-- BEGIN agpkg -->" in content:
                    return True
            except OSError:
                return False
    return False


def _collect_sandbox_values(
    verification: Mapping[str, Any],
    baseline: Mapping[str, Any],
    checks: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any] | None = None,
) -> list[str | None]:
    found: list[str | None] = []
    for doc in (verification, baseline):
        if "sandbox" in doc:
            found.append(doc.get("sandbox"))
        env_block = doc.get("environment")
        if isinstance(env_block, Mapping) and "check_sandbox" in env_block:
            found.append(env_block.get("check_sandbox"))
    for check in checks:
        if "sandbox" in check:
            found.append(check.get("sandbox"))
        for side in ("current", "baseline"):
            sub = check.get(side)
            if isinstance(sub, Mapping) and "sandbox" in sub:
                found.append(sub.get("sandbox"))

    # Also inspect upstream runner settings file (`--settings <claude-runners.json>`) from config.
    if config is not None:
        runner_argv = config.get("runner_argv")
        if isinstance(runner_argv, list):
            for idx, tok in enumerate(runner_argv):
                if tok == "--settings" and idx + 1 < len(runner_argv):
                    settings_file = Path(str(runner_argv[idx + 1]))
                    if settings_file.is_file():
                        settings_doc, _ = _load_json_dict(settings_file)
                        if settings_doc is not None and "sandbox" in settings_doc:
                            found.append(settings_doc.get("sandbox"))
                    break
    return found


def _extract_runner_roles(config: Mapping[str, Any]) -> list[str]:
    """Extract upstream `nanolize.runners.*` module names from job `config.json`."""
    argvs: list[Any] = [config.get("runner_argv")]

    strategy = config.get("strategy")
    if isinstance(strategy, Mapping):
        argvs.append(strategy.get("runner_argv"))
        nested_policy = strategy.get("policy")
        if isinstance(nested_policy, Mapping):
            argvs.append(nested_policy.get("runner_argv"))
    controller_policy = config.get("controller_policy")
    if isinstance(controller_policy, Mapping):
        argvs.append(controller_policy.get("runner_argv"))
    check_validation = config.get("check_validation")
    if isinstance(check_validation, Mapping):
        argvs.append(check_validation.get("runner_argv"))

    role_markers = (
        "claude_author",
        "claude_controller",
        "claude_role",
        "agy_author",
        "agy_controller",
        "agy_role",
        "pi_author",
        "pi_controller",
        "pi_role",
    )
    detected: list[str] = []
    for argv in argvs:
        if not isinstance(argv, list):
            continue
        for token in argv:
            if not isinstance(token, str):
                continue
            if (
                "nanolize.runners." in token or any(marker in token for marker in role_markers)
            ) and token not in detected:
                detected.append(token)
    return detected


def _resolve_verification_artifact(job_dir: Path) -> Path:
    """Find verification.json or the latest versioned artifacts/verification-<N>.json."""
    direct = job_dir / "verification.json"
    if direct.is_file():
        return direct
    artifacts_dir = job_dir / "artifacts"
    if artifacts_dir.is_dir():
        numbered: list[tuple[int, Path]] = []
        for candidate in artifacts_dir.glob("verification-*.json"):
            suffix = candidate.stem.removeprefix("verification-")
            if suffix.isdigit():
                numbered.append((int(suffix), candidate))
        if numbered:
            numbered.sort(key=lambda item: item[0])
            return numbered[-1][1]
    return direct


def verify_nanolize_job(
    state_root: Path,
    job_id: str,
    *,
    original_repo: Path | None = None,
) -> dict[str, Any]:
    """Deterministically verify a completed nanolize job's artifacts and repository cleanliness."""
    validated_job_id = validate_nanolize_job_id(job_id)
    jobs_root = (Path(state_root).expanduser().resolve() / "jobs" / "jobs").resolve()
    job_dir = (jobs_root / validated_job_id).resolve()
    if job_dir.parent != jobs_root:
        raise AgpkgError(f"Invalid nanolize job_id {job_id!r}: escapes jobs directory")
    errors: list[str] = []

    verification_path = _resolve_verification_artifact(job_dir)
    verification, err = _load_json_dict(verification_path)
    if err:
        errors.append(err)
    config, err = _load_json_dict(job_dir / "config.json")
    if err:
        errors.append(err)
    baseline, err = _load_json_dict(job_dir / "baseline-result.json")
    if err:
        errors.append(err)

    state_doc: dict[str, Any] | None = None
    for candidate_state in (job_dir / "state.json", job_dir / "public.json"):
        if candidate_state.is_file():
            loaded_state, _ = _load_json_dict(candidate_state)
            if loaded_state is not None:
                state_doc = loaded_state
                break

    if verification is None or config is None or baseline is None:
        return {
            "ok": False,
            "job_id": validated_job_id,
            "job_dir": str(job_dir),
            "checks_passed": False,
            "retained_check_count": 0,
            "failed_checks": [],
            "sandbox": None,
            "sandbox_ok": False,
            "original_tokens": None,
            "delivered_tokens": None,
            "reduction_pct": None,
            "firewall_verified": False,
            "firewall_roles": [],
            "original_repo_clean": None,
            "errors": errors,
        }

    # 1. Retained checks must exist and all pass.
    raw_checks = verification.get("checks")
    checks: list[Mapping[str, Any]] = (
        [c for c in raw_checks if isinstance(c, Mapping)] if isinstance(raw_checks, list) else []
    )
    has_scope_field = any("scope" in c for c in checks)
    retained_checks = (
        [c for c in checks if c.get("scope") == "retained"] if has_scope_field else checks
    )
    failed_checks: list[str] = []
    for idx, check in enumerate(retained_checks):
        name = str(check.get("name") or check.get("id") or f"check_{idx}")
        top_status = check.get("status")
        current = check.get("current")
        current_ok = True
        if isinstance(current, Mapping) and "status" in current:
            current_ok = current.get("status") == "passed"
        if top_status != "passed" or not current_ok:
            failed_checks.append(name)

    ver_status = verification.get("status")
    status_bad = ver_status is not None and ver_status not in ("passed", "checks_passed")
    checks_passed = len(retained_checks) > 0 and not failed_checks and not status_bad
    if len(retained_checks) == 0:
        errors.append("No retained checks found in verification artifact")
    if failed_checks:
        errors.append(f"Failed retained checks: {', '.join(failed_checks)}")
    if status_bad:
        errors.append(f"Unexpected verification status: {ver_status!r}")

    # 2. Sandbox must be bwrap everywhere recorded.
    sandbox_values = _collect_sandbox_values(verification, baseline, retained_checks, config=config)
    non_bwrap = [val for val in sandbox_values if val != "bwrap"]
    sandbox_ok = bool(sandbox_values) and not non_bwrap
    sandbox_effective: str | None = (
        "bwrap" if sandbox_ok else (str(non_bwrap[0]) if non_bwrap else None)
    )
    if not sandbox_values:
        errors.append("No sandbox confinement evidence recorded in verification/baseline artifacts")
    elif non_bwrap:
        errors.append(f"Non-bwrap sandbox detected: {non_bwrap!r}")

    # 3. Token reduction metrics.
    original_tokens, delivered_tokens, reduction_pct = _extract_token_counts(
        verification, baseline, state_doc
    )

    # 4. Upstream firewall role proof in config.json.
    firewall_roles = _extract_runner_roles(config)
    author_argv = config.get("runner_argv")
    author_uses_upstream = isinstance(author_argv, list) and any(
        isinstance(tok, str)
        and (
            "nanolize.runners." in tok
            or "claude_author" in tok
            or "agy_author" in tok
            or "pi_author" in tok
        )
        for tok in author_argv
    )
    firewall_verified = author_uses_upstream and len(firewall_roles) >= 1
    if not firewall_verified:
        errors.append("config.json does not prove upstream nanolize.runners.* firewall roles")

    # 5. Optional original repository cleanliness check (ignoring untracked agpkg init entries).
    original_repo_clean: bool | None = None
    if original_repo is not None:
        repo_path = Path(original_repo).expanduser().resolve()
        try:
            proc = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(repo_path),
                env=isolated_git_env(),
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            original_repo_clean = False
            errors.append(f"git status failed in {repo_path}: {redact_secrets(str(exc))}")
        else:
            if proc.returncode != 0:
                original_repo_clean = False
                errors.append(
                    f"git status failed in {repo_path}: {redact_secrets(proc.stderr.strip())}"
                )
            else:
                dirty_lines = [
                    line
                    for line in proc.stdout.splitlines()
                    if line.strip()
                    and not _is_agpkg_untracked_harness_line(line, repo_path=repo_path)
                ]
                original_repo_clean = not dirty_lines
                if not original_repo_clean:
                    errors.append("Original repository is dirty:\n" + "\n".join(dirty_lines))

    ok = (
        checks_passed
        and sandbox_ok
        and firewall_verified
        and (original_repo_clean is not False)
        and not errors
    )
    return {
        "ok": ok,
        "job_id": validated_job_id,
        "job_dir": str(job_dir),
        "checks_passed": checks_passed,
        "retained_check_count": len(retained_checks),
        "failed_checks": failed_checks,
        "sandbox": sandbox_effective,
        "sandbox_ok": sandbox_ok,
        "original_tokens": original_tokens,
        "delivered_tokens": delivered_tokens,
        "reduction_pct": reduction_pct,
        "firewall_verified": firewall_verified,
        "firewall_roles": firewall_roles,
        "original_repo_clean": original_repo_clean,
        "errors": errors,
    }


def verify_nanolize_run(
    run_id: str,
    state: RunState | None = None,
    *,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Deterministically verify a nanolize run's receipt, job artifacts, and state persistence."""
    validated_id = validate_run_id(run_id)
    effective_home = agpkg_home
    if effective_home is None and state is not None and state.audit_log_path:
        effective_home = Path(state.audit_log_path).expanduser().resolve().parent.parent.parent
    with _run_state_lock(validated_id, effective_home):
        run_state = _load_and_guard_non_terminal_run(
            validated_id,
            action="verify",
            state=state,
            agpkg_home=effective_home,
        )

    run_dir = run_dir_for(validated_id, effective_home).resolve()
    report_path = run_dir / "report.json"

    def _fail_receipt(detail: str, event: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": validated_id,
            "ok": False,
            "status": "FAIL_VERIFY_CMD",
            "detail": detail,
        }
        with _run_state_lock(validated_id, effective_home):
            latest = load_run_state(validated_id, agpkg_home=effective_home)
            if latest.status == RunStatus.CANCELLED or (run_dir / ".cancelled").exists():
                payload["status"] = RunStatus.CANCELLED.value
                latest.status = RunStatus.CANCELLED
            else:
                latest.status = RunStatus.FAILED
            write_redacted_json(report_path, payload)
            latest.report_path = str(report_path)
            _save_run_state_locked(latest, agpkg_home=effective_home, preserve_terminal=True)
        append_audit_log(
            latest,
            {
                "event": event,
                "run_id": validated_id,
                "ok": False,
                "status": "FAIL_VERIFY_CMD",
                "detail": detail,
            },
        )
        return payload

    nanolize_receipt = run_dir / "nanolize_job.json"
    if not nanolize_receipt.is_file() or nanolize_receipt.is_symlink():
        return _fail_receipt(
            (
                f"Missing required nanolize job receipt at {nanolize_receipt}; "
                "refusing to pass unverified nanolize run."
            ),
            "nanolize_verify_missing_receipt",
        )
    try:
        receipt_doc = json.loads(nanolize_receipt.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _fail_receipt(
            f"Malformed nanolize_job.json: {exc}",
            "nanolize_verify_bad_receipt",
        )
    if not isinstance(receipt_doc, dict):
        return _fail_receipt(
            "nanolize_job.json must be a JSON object.",
            "nanolize_verify_bad_receipt",
        )

    raw_job_id = str(receipt_doc.get("job_id", "")).strip()
    try:
        job_id = validate_nanolize_job_id(raw_job_id)
    except AgpkgError as exc:
        return _fail_receipt(str(exc), "nanolize_verify_bad_job_id")

    # Never trust a subagent-written state_root outside run_dir.
    provisioned = run_state.metadata.get("provisioned_assets")
    trusted_state_root = (
        Path(provisioned["state_root"]).resolve()
        if isinstance(provisioned, dict) and provisioned.get("state_root")
        else (run_dir / "nanolize-state").resolve()
    )
    receipt_state_root_raw = str(receipt_doc.get("state_root", "")).strip()
    if receipt_state_root_raw:
        candidate_root = Path(receipt_state_root_raw).resolve()
        if not candidate_root.is_relative_to(run_dir):
            return _fail_receipt(
                f"Untrusted nanolize state_root {candidate_root} escapes run directory {run_dir}",
                "nanolize_verify_untrusted_state_root",
            )
        effective_state_root = candidate_root
    elif not trusted_state_root.is_relative_to(run_dir):
        effective_state_root = (run_dir / "nanolize-state").resolve()
    else:
        effective_state_root = trusted_state_root

    nano_verdict = verify_nanolize_job(
        effective_state_root,
        job_id,
        original_repo=Path(run_state.target_repo),
    )
    nano_payload = {
        "run_id": validated_id,
        "status": "PASS" if nano_verdict["ok"] else "FAIL_VERIFY_CMD",
        **nano_verdict,
    }
    with _run_state_lock(validated_id, effective_home):
        latest = load_run_state(validated_id, agpkg_home=effective_home)
        if latest.status == RunStatus.CANCELLED or (run_dir / ".cancelled").exists():
            nano_payload["ok"] = False
            nano_payload["status"] = "FAIL_ERROR"
            nano_payload["error"] = "Run was cancelled during verification"
            latest.status = RunStatus.CANCELLED
        else:
            latest.status = RunStatus.COMPLETED if nano_verdict["ok"] else RunStatus.FAILED
        write_redacted_json(report_path, nano_payload)
        latest.report_path = str(report_path)
        _save_run_state_locked(latest, agpkg_home=effective_home, preserve_terminal=True)
    append_audit_log(
        latest,
        {
            "event": "nanolize_verify",
            "run_id": validated_id,
            "job_id": job_id,
            "ok": nano_verdict["ok"],
            "status": nano_payload["status"],
            "reduction_pct": nano_verdict.get("reduction_pct"),
        },
    )
    return nano_payload


def cleanup_nanolize_run(env_meta: EnvMetadata, run_state: RunState) -> dict[str, Any]:
    """Remove runner-env.json and run `nanolize stop --all` with isolated cache/codex env."""
    run_dir = resolve_run_dir(run_state)
    env_file = run_dir / "runner-env.json"
    env_file_removed = False
    if env_file.exists() or env_file.is_symlink():
        with contextlib.suppress(OSError):
            env_file.unlink()
            env_file_removed = True

    nanolize_bin = _find_nanolize_bin(env_meta)
    stop_executed = False
    stop_returncode: int | None = None
    stop_stdout = ""
    stop_stderr = ""

    if nanolize_bin is not None:
        env = _isolated_nanolize_env(env_meta, run_state)
        cwd = run_state.workspace_dir if Path(run_state.workspace_dir).is_dir() else str(run_dir)
        try:
            proc = subprocess.run(
                [str(nanolize_bin), "stop", "--all"],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            stop_executed = True
            stop_returncode = proc.returncode
            stop_stdout = redact_secrets(proc.stdout)
            stop_stderr = redact_secrets(proc.stderr)
        except (subprocess.TimeoutExpired, OSError) as exc:
            stop_executed = True
            stop_returncode = -1
            stop_stderr = redact_secrets(str(exc))

    ok = (not env_file.exists()) and (stop_returncode in (None, 0))
    return {
        "ok": ok,
        "run_id": run_state.run_id,
        "env_file_removed": env_file_removed,
        "stop_executed": stop_executed,
        "stop_returncode": stop_returncode,
        "stop_stdout": stop_stdout,
        "stop_stderr": stop_stderr,
    }


def _ensure_isolated_test_env(test_env_dir: Path, agpkg_home: Path) -> Path:
    """Create a clean uv venv for nanolize checks (with pytest, never target package)."""
    test_python = test_env_dir / "bin" / "python"
    if test_python.is_file():
        return test_python

    uv_bin = shutil.which("uv")
    cache_dir = agpkg_home / "cache" / "uv"
    cache_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["UV_CACHE_DIR"] = str(cache_dir)
    env["XDG_CACHE_HOME"] = str(agpkg_home / "cache")

    try:
        if uv_bin:
            subprocess.run(
                [uv_bin, "venv", str(test_env_dir), "--python", sys.executable],
                env=env,
                capture_output=True,
                text=True,
                timeout=60.0,
                check=True,
            )
            # Best-effort pytest install for pytest checks; stdlib unittest always works.
            subprocess.run(
                [uv_bin, "pip", "install", "--python", str(test_python), "pytest"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120.0,
                check=False,
            )
        else:
            subprocess.run(
                [sys.executable, "-m", "venv", str(test_env_dir)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60.0,
                check=True,
            )
    except subprocess.CalledProcessError as exc:
        detail = redact_secrets((exc.stderr or exc.stdout or str(exc)).strip())
        raise AgpkgError(f"Failed to create isolated nanolize test environment: {detail}") from exc
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise AgpkgError(
            f"Failed to create isolated nanolize test environment: {redact_secrets(str(exc))}"
        ) from exc
    return test_python


def provision_nanolize_cli_run(
    run_state: RunState,
    env_meta: EnvMetadata,
    *,
    model_profile: str = "deepseek-test",
    source_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Provision all non-secret CLI/runner config files needed by nanolize::<role> subagents."""
    run_dir = resolve_run_dir(run_state)
    agpkg_home = run_dir.parent.parent
    state_root = (run_dir / "nanolize-state").resolve()
    working_root = (run_dir / "nanolize-work").resolve()
    notes_dir = (working_root / "notes").resolve()
    test_env_dir = (working_root / "test-env").resolve()
    codex_home = (run_dir / "codex-home").resolve()
    xdg_cache_home = (agpkg_home / "cache").resolve()

    notes_dir.mkdir(parents=True, exist_ok=True)
    codex_home.mkdir(parents=True, exist_ok=True)
    xdg_cache_home.mkdir(parents=True, exist_ok=True)

    test_python = _ensure_isolated_test_env(test_env_dir, agpkg_home)
    assets = prepare_nanolize_run_assets(
        run_state,
        env_meta,
        model_profile=model_profile,
        state_root=state_root,
        working_root=working_root,
        test_env_dir=test_env_dir,
        source_env=source_env,
    )

    runner_json = notes_dir / "runner.json"
    write_redacted_json(runner_json, assets["runner_argv"])

    controller_policy = dict(assets["controller_policy"])
    controller_policy.setdefault("run_timeout", 360.0)
    controller_policy_json = notes_dir / "controller-policy.json"
    write_redacted_json(controller_policy_json, controller_policy)

    check_validation = dict(assets["check_validation"])
    check_validation.setdefault("designer_seconds", 120.0)
    check_validation["test_template"] = {
        "argv": [
            str(test_python),
            "-B",
            "-m",
            "pytest",
            "{test_file}",
            "--junitxml={junit_path}",
        ],
        "env": {},
    }
    check_validation_json = notes_dir / "check-validation.json"
    write_redacted_json(check_validation_json, check_validation)

    nanolize_bin = _find_nanolize_bin(env_meta)
    return {
        "nanolize_bin": str(nanolize_bin) if nanolize_bin else "nanolize",
        "state_root": str(state_root),
        "working_root": str(working_root),
        "notes_dir": str(notes_dir),
        "test_python": str(test_python),
        "settings_path": str(assets["settings_path"]),
        "runner_json": str(runner_json),
        "controller_policy_json": str(controller_policy_json),
        "check_validation_json": str(check_validation_json),
        "xdg_cache_home": str(xdg_cache_home),
        "codex_home": str(codex_home),
        "discovery_receipt_path": str(run_dir / "nanolize_discovery.json"),
        "job_receipt_path": str(run_dir / "nanolize_job.json"),
    }
