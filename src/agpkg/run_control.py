"""Daemonless run event log, PID registry, run listing, and process cancellation."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agpkg.errors import RunStateError
from agpkg.paths import (
    atomic_write_private_text,
    get_runs_dir,
    is_same_or_parent,
    run_dir_for,
    sanitize_json_value,
    validate_run_artifact_path,
    validate_run_id,
    write_redacted_json,
)
from agpkg.schema import RunStatus
from agpkg.workspace import cleanup_workspace

_EVENTS_LOCKS_GUARD = threading.Lock()
_EVENTS_LOCKS: dict[Path, threading.RLock] = {}
_ACTIVE_LOCK_THREADS: dict[Path, tuple[int, int]] = {}
_STDOUT_LOCK = threading.Lock()
_ACTIVE_CANCEL_STATUSES = frozenset(
    {
        RunStatus.PREPARED.value,
        RunStatus.RUNNING.value,
        RunStatus.VERIFYING.value,
    }
)
_MANAGED_BRANCH_RE = re.compile(r"^agpkg(?:-run)?/[A-Za-z0-9._-]+$")
_VALID_CLEANUP_MODES = frozenset({"git-worktree", "ro-snapshot", "dedicated-dir"})


def _lock_for_path(lock_path: Path) -> threading.RLock:
    resolved = lock_path.resolve()
    with _EVENTS_LOCKS_GUARD:
        lock = _EVENTS_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _EVENTS_LOCKS[resolved] = lock
        return lock


@contextlib.contextmanager
def _interprocess_lock(lock_path: Path) -> Iterator[None]:
    """Serialize mutations across threads and subprocesses; reentrant within owning thread."""
    if lock_path.is_symlink():
        raise RunStateError(f"Refusing symlinked lock file: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    resolved = lock_path.resolve()
    tlock = _lock_for_path(resolved)
    tid = threading.get_ident()
    with tlock:
        with _EVENTS_LOCKS_GUARD:
            owner, depth = _ACTIVE_LOCK_THREADS.get(resolved, (None, 0))
            already_owned = owner == tid and depth > 0
            if already_owned:
                _ACTIVE_LOCK_THREADS[resolved] = (tid, depth + 1)
        if already_owned:
            try:
                yield
            finally:
                with _EVENTS_LOCKS_GUARD:
                    cur_owner, cur_depth = _ACTIVE_LOCK_THREADS.get(resolved, (None, 0))
                    if cur_owner == tid:
                        if cur_depth <= 1:
                            _ACTIVE_LOCK_THREADS.pop(resolved, None)
                        else:
                            _ACTIVE_LOCK_THREADS[resolved] = (tid, cur_depth - 1)
            return

        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            fh = os.fdopen(fd, "a+", encoding="utf-8")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            os.fchmod(fh.fileno(), 0o600)
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            with _EVENTS_LOCKS_GUARD:
                _ACTIVE_LOCK_THREADS[resolved] = (tid, 1)
            try:
                yield
            finally:
                with _EVENTS_LOCKS_GUARD:
                    _ACTIVE_LOCK_THREADS.pop(resolved, None)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _is_pid_alive(pid: int) -> bool:
    try:
        reaped, _ = os.waitpid(pid, os.WNOHANG)
        if reaped == pid:
            return False
    except ChildProcessError:
        pass
    except OSError:
        pass

    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            content = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = content.rfind(")")
            if rparen != -1:
                state_char = content[rparen + 2 : rparen + 3]
                if state_char == "Z":
                    with contextlib.suppress(ChildProcessError, ProcessLookupError):
                        os.waitpid(pid, os.WNOHANG)
                    return False
        except OSError:
            pass
    elif not Path("/proc").is_dir():
        # macOS / BSD fallback: detect zombie processes when /proc is absent.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            ps_proc = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            ps_state = ps_proc.stdout.strip()
            if ps_proc.returncode == 0 and ps_state.startswith("Z"):
                with contextlib.suppress(ChildProcessError, ProcessLookupError):
                    os.waitpid(pid, os.WNOHANG)
                return False

    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_process_pgid(pid: int) -> int | None:
    try:
        return os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        return None


def _read_process_start_time(pid: int) -> str | None:
    """Return an OS-specific process start-time token for PID reuse protection."""
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        with contextlib.suppress(OSError, IndexError):
            content = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = content.rfind(")")
            if rparen != -1:
                fields = content[rparen + 2 :].split()
                if len(fields) > 19:
                    return f"proc:{fields[19]}"

    with contextlib.suppress(OSError, subprocess.SubprocessError):
        ps_proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            shell=False,
            check=False,
        )
        raw = " ".join((ps_proc.stdout or "").split())
        if ps_proc.returncode == 0 and raw:
            return raw
    return None


def _list_pgid_pids(pgid: int) -> list[int]:
    """List live non-self PIDs currently belonging to process group ``pgid``."""
    if pgid <= 0 or pgid == os.getpgrp():
        return []
    pids: list[int] = []
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        ps_proc = subprocess.run(
            ["ps", "-eo", "pid=,pgid="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            shell=False,
            check=False,
        )
        if ps_proc.returncode == 0:
            self_pid = os.getpid()
            for line in (ps_proc.stdout or "").splitlines():
                parts = line.split()
                if len(parts) != 2:
                    continue
                with contextlib.suppress(ValueError):
                    cand_pid = int(parts[0])
                    cand_pgid = int(parts[1])
                    if (
                        cand_pgid == pgid
                        and cand_pid > 0
                        and cand_pid != self_pid
                        and _is_pid_alive(cand_pid)
                    ):
                        pids.append(cand_pid)
    return sorted(set(pids))


def _read_process_ppid(pid: int) -> int | None:
    """Return parent PID for live process identity verification."""
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        with contextlib.suppress(OSError, IndexError, ValueError):
            content = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = content.rfind(")")
            if rparen != -1:
                fields = content[rparen + 2 :].split()
                if len(fields) > 1:
                    return int(fields[1])

    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
        ps_proc = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            shell=False,
            check=False,
        )
        raw = (ps_proc.stdout or "").strip()
        if ps_proc.returncode == 0 and raw:
            return int(raw)
    return None


def _parse_lstart_timestamp(raw: str | None) -> datetime | None:
    if not raw:
        return None
    normalized = " ".join(raw.strip().split())
    if not normalized:
        return None
    for fmt in ("%a %b %d %H:%M:%S %Y", "%c"):
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    return None


def _verify_pid_ownership(
    pid: int,
    *,
    expected_pgid: int | None,
    expected_start_time: str | None,
) -> tuple[bool, int | None, str | None]:
    """Verify PID/PGID + start_time identity before sending signals; fail closed on mismatch."""
    if pid <= 0 or pid == os.getpid():
        return False, None, f"Refusing to signal invalid/self PID {pid!r}"

    if not expected_start_time:
        return (
            False,
            None,
            f"Missing start_time identity for PID {pid}; refusing signal",
        )

    alive = _is_pid_alive(pid)
    if not alive:
        if (
            expected_pgid is not None
            and expected_pgid == pid
            and expected_pgid != os.getpgrp()
        ):
            pgid_members = _list_pgid_pids(expected_pgid)
            if not pgid_members:
                return False, None, None
            leader_dt = _parse_lstart_timestamp(expected_start_time)
            if leader_dt is None:
                return (
                    False,
                    None,
                    f"Unparseable leader start_time {expected_start_time!r} "
                    f"for PGID {expected_pgid}",
                )
            for member_pid in pgid_members:
                if member_pid <= 1 or member_pid == os.getpid():
                    return (
                        False,
                        None,
                        f"Refusing unsafe PGID {expected_pgid} member PID {member_pid}",
                    )
                member_start = _read_process_start_time(member_pid)
                member_dt = _parse_lstart_timestamp(member_start)
                if member_dt is None or member_dt < leader_dt - timedelta(seconds=2):
                    return (
                        False,
                        None,
                        f"Dead-leader PGID {expected_pgid} member PID {member_pid} failed "
                        f"start_time ownership verification (leader={expected_start_time!r}, "
                        f"member={member_start!r})",
                    )
            return True, expected_pgid, None
        return False, None, None

    actual_pgid = _read_process_pgid(pid)
    actual_start = _read_process_start_time(pid)

    if not actual_start or actual_start != expected_start_time:
        return (
            False,
            None,
            f"Process start_time mismatch for PID {pid} "
            f"(expected {expected_start_time!r}, got {actual_start!r})",
        )

    if expected_pgid is not None and actual_pgid is not None and actual_pgid != expected_pgid:
        return (
            False,
            None,
            f"Process group mismatch for PID {pid} "
            f"(expected pgid={expected_pgid}, got pgid={actual_pgid})",
        )

    verified_pgid = (
        expected_pgid
        if expected_pgid is not None and expected_pgid > 0 and expected_pgid != os.getpgrp()
        else None
    )
    return True, verified_pgid, None


def _verify_direct_child_ownership(pid: int) -> tuple[bool, int | None, str | None]:
    """Verify an in-process background PID is a direct distinct-session child of os.getpid()."""
    if pid <= 0 or pid == os.getpid():
        return False, None, f"Refusing to signal invalid/self PID {pid!r}"
    if not _is_pid_alive(pid):
        return False, None, None
    actual_ppid = _read_process_ppid(pid)
    actual_pgid = _read_process_pgid(pid)
    if actual_ppid != os.getpid():
        return (
            False,
            None,
            f"Refusing to signal unverified background PID {pid} without pid.json "
            f"(ppid={actual_ppid!r} != current {os.getpid()})",
        )
    verified_pgid = (
        actual_pgid
        if actual_pgid is not None and actual_pgid == pid and actual_pgid != os.getpgrp()
        else None
    )
    return True, verified_pgid, None


def _terminate_verified_process(
    pid: int,
    *,
    pgid: int | None,
    grace_s: float = 3.0,
) -> tuple[list[int], bool]:
    """Terminate a verified process or process group (TERM -> grace -> KILL)."""
    use_pg = pgid is not None and pgid > 0 and pgid != os.getpgrp()
    initial_targets: list[int] = _list_pgid_pids(pgid) if (use_pg and pgid is not None) else []
    if _is_pid_alive(pid) and pid not in initial_targets:
        initial_targets.append(pid)
    if not initial_targets:
        return [], True

    try:
        if use_pg and pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return sorted(set(initial_targets)), True
    except PermissionError:
        return [], False

    def _survivors() -> list[int]:
        rem = _list_pgid_pids(pgid) if (use_pg and pgid is not None) else []
        if _is_pid_alive(pid) and pid not in rem:
            rem.append(pid)
        return sorted(set(rem))

    deadline = time.monotonic() + max(0.05, float(grace_s))
    while time.monotonic() < deadline:
        if not _survivors():
            return sorted(set(initial_targets)), True
        time.sleep(0.05)

    survivors = _survivors()
    if survivors:
        if use_pg and pgid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
        for s_pid in survivors:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(s_pid, signal.SIGKILL)

        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline:
            if not _survivors():
                return sorted(set(initial_targets + survivors)), True
            time.sleep(0.05)

    return sorted(set(initial_targets)), not _survivors()


def _terminate_pid(pid: int, grace_s: float = 2.0) -> bool:
    """Terminate an active PID (and distinct process group if it leads one)."""
    if pid <= 0 or pid == os.getpid():
        return False
    if not _is_pid_alive(pid):
        return False
    actual_pgid = _read_process_pgid(pid)
    distinct_pgid = (
        actual_pgid
        if actual_pgid is not None and actual_pgid == pid and actual_pgid != os.getpgrp()
        else None
    )
    killed, exited = _terminate_verified_process(pid, pgid=distinct_pgid, grace_s=grace_s)
    return bool(killed) and exited


def _events_path_for(run_id: str, agpkg_home: Path | None = None) -> Path:
    validated = validate_run_id(run_id)
    rdir = run_dir_for(validated, agpkg_home)
    candidate = rdir / "events.jsonl"
    validate_run_artifact_path(candidate, rdir, label="events log")
    return candidate


def _split_bytes_lines_lf(buf: bytes) -> list[bytes]:
    """Split bytes strictly on b'\\n' (preserving trailing b'\\n') without splitting on CR/VT/FS."""
    if not buf:
        return []
    parts = buf.split(b"\n")
    out: list[bytes] = []
    for idx, chunk in enumerate(parts):
        if idx < len(parts) - 1:
            out.append(chunk + b"\n")
        elif chunk:
            out.append(chunk)
    return out


def _repair_tail_and_next_seq(events_path: Path) -> int:
    """Repair corrupted tail in events.jsonl, preserve valid unterminated tails, return next seq."""
    if not events_path.is_file():
        return 1
    try:
        with events_path.open("rb+") as fh:
            fh.seek(0, os.SEEK_END)
            end_pos = fh.tell()
            if end_pos == 0:
                return 1

            fh.seek(0, os.SEEK_END)
            chunk_size = 16384
            pos = end_pos
            carry = b""
            valid_end_offset: int | None = None
            need_nl_append = False
            last_seq = 0
            tail_offset = end_pos

            while pos > 0 and valid_end_offset is None:
                read_len = min(chunk_size, pos)
                pos -= read_len
                fh.seek(pos, os.SEEK_SET)
                buf = fh.read(read_len) + carry
                raw_lines = _split_bytes_lines_lf(buf)
                if pos > 0 and raw_lines:
                    carry = raw_lines[0]
                    raw_lines = raw_lines[1:]
                else:
                    carry = b""

                cur_end = tail_offset
                for line_bytes in reversed(raw_lines):
                    line_start = cur_end - len(line_bytes)
                    has_nl = line_bytes.endswith(b"\n")
                    raw_no_nl = line_bytes[:-1] if has_nl else line_bytes
                    stripped = raw_no_nl.decode("utf-8", errors="replace").strip()
                    if not stripped:
                        cur_end = line_start
                        continue
                    try:
                        parsed = json.loads(stripped)
                        if isinstance(parsed, dict) and "seq" in parsed:
                            last_seq = max(0, int(parsed["seq"]))
                            valid_end_offset = cur_end
                            need_nl_append = not has_nl
                            break
                    except (json.JSONDecodeError, TypeError, ValueError):
                        pass
                    cur_end = line_start
                tail_offset = pos + len(carry) if carry else pos

            if valid_end_offset is None:
                fh.truncate(0)
                fh.flush()
                return 1
            if valid_end_offset != end_pos:
                fh.truncate(valid_end_offset)
            if need_nl_append:
                fh.seek(valid_end_offset, os.SEEK_SET)
                fh.write(b"\n")
            fh.flush()
            return last_seq + 1
    except OSError as exc:
        raise RunStateError(f"Failed to read or repair events log {events_path}: {exc}") from exc


def append_run_event(
    run_id: str,
    event_type: str,
    *,
    step_id: str = "",
    harness: str = "",
    status: str = "",
    detail: Any = None,
    agpkg_home: Path | None = None,
    emit_stdout: bool = False,
) -> dict[str, Any]:
    """Atomically append a secret-redacted event to $AGPKG_HOME/runs/<run_id>/events.jsonl."""
    validated = validate_run_id(run_id)
    rdir = run_dir_for(validated, agpkg_home)
    rdir.mkdir(parents=True, exist_ok=True)
    events_path = _events_path_for(validated, agpkg_home)
    lock_path = events_path.with_name(".events.lock")

    with _interprocess_lock(lock_path):
        seq = _repair_tail_and_next_seq(events_path)
        raw_record: dict[str, Any] = {
            "seq": seq,
            "timestamp": datetime.now(UTC).isoformat(),
            "run_id": validated,
            "event_type": str(event_type),
            "step_id": str(step_id or ""),
            "harness": str(harness or ""),
            "status": str(status or ""),
            "detail": detail,
        }
        sanitized = sanitize_json_value(raw_record)
        line = json.dumps(sanitized, ensure_ascii=False, sort_keys=True) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(events_path, flags, 0o600)
        try:
            fh = os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        with fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(line)

    if emit_stdout:
        with _STDOUT_LOCK:
            sys.stdout.write(line)
            sys.stdout.flush()

    return sanitized


def read_run_events(
    run_id: str,
    *,
    since: int = 0,
    agpkg_home: Path | None = None,
) -> list[dict[str, Any]]:
    """Read structured run events from $AGPKG_HOME/runs/<run_id>/events.jsonl with seq > since."""
    events_path = _events_path_for(run_id, agpkg_home)
    if not events_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        text = events_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RunStateError(f"Failed to read events log {events_path}: {exc}") from exc
    for raw_line in text.split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and int(item.get("seq", 0)) > since:
            out.append(item)
    return out


def write_run_pid(
    run_id: str,
    pid: int,
    *,
    pgid: int | None = None,
    start_time: str | None = None,
    agpkg_home: Path | None = None,
) -> Path:
    """Persist live subprocess PID/PGID/start_time metadata with 0600 permissions."""
    if not isinstance(pid, int) or pid <= 0:
        raise RunStateError(f"Invalid PID {pid!r}: must be a positive integer")
    validated = validate_run_id(run_id)
    rdir = run_dir_for(validated, agpkg_home)
    rdir.mkdir(parents=True, exist_ok=True)
    pid_path = rdir / "pid.json"
    validate_run_artifact_path(pid_path, rdir, label="pid file")

    resolved_pgid: int | None = pgid if pgid is not None else _read_process_pgid(pid)
    resolved_start = start_time if start_time is not None else _read_process_start_time(pid)
    payload = sanitize_json_value(
        {
            "run_id": validated,
            "pid": pid,
            "pgid": resolved_pgid,
            "start_time": resolved_start,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
    )
    atomic_write_private_text(
        pid_path,
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
    )
    return pid_path


def clear_run_pid(run_id: str, *, agpkg_home: Path | None = None) -> None:
    """Remove $AGPKG_HOME/runs/<run_id>/pid.json if present without following symlinks."""
    validated = validate_run_id(run_id)
    rdir = run_dir_for(validated, agpkg_home)
    pid_path = rdir / "pid.json"
    if pid_path.is_symlink():
        raise RunStateError(f"Refusing symlinked pid file: {pid_path}")
    if pid_path.exists():
        validate_run_artifact_path(pid_path, rdir, label="pid file")
        with contextlib.suppress(OSError):
            pid_path.unlink()


def list_runs(
    *,
    status: str | RunStatus | None = None,
    limit: int = 50,
    agpkg_home: Path | None = None,
) -> list[dict[str, Any]]:
    """Scan $AGPKG_HOME/runs/*/state.json and return newest-first run summaries."""
    runs_root = get_runs_dir(agpkg_home)
    if not runs_root.is_dir():
        return []

    target_status = (
        status.value.upper()
        if isinstance(status, RunStatus)
        else (str(status).strip().upper() if status is not None and str(status).strip() else None)
    )
    max_items = max(1, int(limit)) if limit is not None else 50

    collected: list[tuple[str, float, dict[str, Any]]] = []
    for entry in runs_root.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        state_file = entry / "state.json"
        if state_file.is_symlink() or not state_file.is_file():
            continue
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue

        raw_status = str(raw.get("status") or "").upper()
        if target_status is not None and raw_status != target_status:
            continue

        sort_ts = str(raw.get("updated_at") or raw.get("created_at") or "")
        try:
            mtime = state_file.stat().st_mtime
        except OSError:
            mtime = 0.0

        raw_meta = raw.get("metadata")
        workspace_cleaned = bool(
            raw.get("workspace_cleaned")
            or (isinstance(raw_meta, dict) and raw_meta.get("cleaned"))
            or raw_status == RunStatus.CLEANED.value
        )
        summary = sanitize_json_value(
            {
                "run_id": str(raw.get("run_id") or entry.name),
                "agent_name": str(raw.get("agent_name") or ""),
                "status": raw_status,
                "workspace_cleaned": workspace_cleaned,
                "harness": list(raw.get("harness") or []),
                "model_profile": str(raw.get("model_profile") or "default"),
                "target_repo": str(raw.get("target_repo") or ""),
                "workspace_mode": str(raw.get("workspace_mode") or ""),
                "active_phase": raw.get("active_phase"),
                "created_at": str(raw.get("created_at") or ""),
                "updated_at": str(raw.get("updated_at") or ""),
                "has_events": (entry / "events.jsonl").is_file(),
                "has_pid": (entry / "pid.json").is_file(),
            }
        )
        collected.append((sort_ts, mtime, summary))

    collected.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in collected[:max_items]]


def _validate_cleanup_workspace(
    rdir: Path,
    workspace_raw: str,
    *,
    target_repo_raw: str = "",
    mode_raw: str = "git-worktree",
    worktree_branch: str | None = None,
    run_id: str | None = None,
) -> tuple[Path, Path | None, str, str | None]:
    """Ensure cleanup workspace, target_repo, mode, and branch pass strict containment checks."""
    cleaned_mode = (mode_raw or "git-worktree").strip()
    if cleaned_mode not in _VALID_CLEANUP_MODES:
        raise RunStateError(f"Unsupported workspace_mode {mode_raw!r} during cleanup")
    if not workspace_raw:
        raise RunStateError(f"Missing workspace_dir in {rdir / 'state.json'}")
    ws_path = Path(workspace_raw).expanduser()
    rdir_resolved = rdir.resolve()
    if ws_path.is_symlink():
        raise RunStateError(f"Refusing symlinked workspace cleanup path: {ws_path}")
    cur = ws_path
    while cur != cur.parent:
        if cur.is_symlink():
            raise RunStateError(f"Refusing symlinked path component during cleanup: {cur}")
        if cur == rdir or cur.resolve(strict=False) == rdir_resolved:
            break
        cur = cur.parent
    ws_resolved = ws_path.resolve(strict=False)
    if ws_resolved == rdir_resolved or not is_same_or_parent(rdir_resolved, ws_resolved):
        raise RunStateError(
            f"Refusing workspace cleanup outside run directory {rdir_resolved}: {ws_resolved}"
        )

    validated_repo: Path | None = None
    if target_repo_raw:
        repo_cand = Path(target_repo_raw).expanduser()
        if repo_cand.is_symlink():
            raise RunStateError(f"Refusing symlinked target_repo in state: {repo_cand}")
        repo_resolved = repo_cand.resolve(strict=False)
        if repo_resolved == Path(repo_resolved.anchor):
            raise RunStateError(f"Refusing filesystem root target_repo in state: {repo_resolved}")
        validated_repo = repo_resolved
    elif cleaned_mode == "git-worktree":
        raise RunStateError(f"Missing target_repo for git-worktree cleanup in {rdir}")

    validated_branch: str | None = None
    effective_run_id = (run_id or rdir.name).strip()
    if worktree_branch is not None and str(worktree_branch).strip():
        branch_str = str(worktree_branch).strip()
        expected_branches = {f"agpkg-run/{effective_run_id}", f"agpkg/{effective_run_id}"}
        if (
            branch_str.startswith("-")
            or ".." in branch_str
            or not _MANAGED_BRANCH_RE.match(branch_str)
            or branch_str not in expected_branches
        ):
            raise RunStateError(
                f"Refusing unmanaged worktree_branch deletion {branch_str!r} during cleanup"
            )
        validated_branch = branch_str

    return ws_path, validated_repo, cleaned_mode, validated_branch


def terminate_verified_run_processes(
    rdir: Path,
    run_id: str,
    *,
    state_data: dict[str, Any],
    grace_s: float = 3.0,
    allow_direct_children: bool = False,
) -> tuple[list[int], list[int], list[str]]:
    """Verify PID/PGID/start_time ownership and terminate run processes safely.

    Returns ``(killed_pids, remaining_pids, skipped_unverified)``.
    Raises ``RunStateError`` when a tracked live process fails ownership validation
    or fails to exit when terminated.
    """
    validated = validate_run_id(run_id)
    killed_pids: list[int] = []
    remaining_pids: list[int] = []
    skipped_unverified: list[str] = []

    pid_path = rdir / "pid.json"
    if pid_path.is_symlink():
        raise RunStateError(f"Refusing symlinked pid file: {pid_path}")
    if pid_path.is_file():
        validate_run_artifact_path(pid_path, rdir, label="pid file")
        try:
            pid_doc = json.loads(pid_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RunStateError(f"Corrupted pid file {pid_path}: {exc}") from exc
        if not isinstance(pid_doc, dict) or not isinstance(pid_doc.get("pid"), int):
            raise RunStateError(f"Corrupted pid file {pid_path}: expected integer 'pid'")
        doc_run_id = pid_doc.get("run_id")
        if doc_run_id is not None and str(doc_run_id) != validated:
            raise RunStateError(
                f"PID file run_id mismatch in {pid_path}: {doc_run_id!r} != {validated!r}"
            )
        pid_val = int(pid_doc["pid"])
        pgid_raw = pid_doc.get("pgid")
        expected_pgid = int(pgid_raw) if isinstance(pgid_raw, int) else None
        start_raw = pid_doc.get("start_time")
        expected_start = str(start_raw).strip() if isinstance(start_raw, str) else None

        should_kill, verified_pgid, ownership_err = _verify_pid_ownership(
            pid_val,
            expected_pgid=expected_pgid,
            expected_start_time=expected_start or None,
        )
        if ownership_err is not None:
            raise RunStateError(ownership_err)
        if should_kill:
            terminated, all_exited = _terminate_verified_process(
                pid_val,
                pgid=verified_pgid,
                grace_s=grace_s,
            )
            for kp in terminated:
                if kp not in killed_pids:
                    killed_pids.append(kp)
            if not all_exited:
                remaining_pids.append(pid_val)

    for raw_pid in state_data.get("background_pids") or []:
        if not isinstance(raw_pid, int) or raw_pid <= 0 or raw_pid in killed_pids:
            continue
        if not _is_pid_alive(raw_pid):
            continue
        if not allow_direct_children:
            raise RunStateError(
                f"Refusing to signal unverified background PID {raw_pid} without pid.json"
            )
        should_kill, child_pgid, child_err = _verify_direct_child_ownership(raw_pid)
        if child_err is not None:
            raise RunStateError(child_err)
        if should_kill:
            terminated, all_exited = _terminate_verified_process(
                raw_pid,
                pgid=child_pgid,
                grace_s=grace_s,
            )
            for kp in terminated:
                if kp not in killed_pids:
                    killed_pids.append(kp)
            if not all_exited:
                remaining_pids.append(raw_pid)

    if remaining_pids:
        raise RunStateError(
            f"Failed to terminate active process group for run {validated!r}: {remaining_pids}"
        )
    return killed_pids, remaining_pids, skipped_unverified


def safe_cleanup_run_workspace(
    rdir: Path,
    *,
    target_repo_raw: str,
    workspace_raw: str,
    mode_raw: str,
    worktree_branch: str | None,
) -> bool:
    """Validate containment/symlinks/branch and clean up an isolated run workspace."""
    ws_path, validated_repo, cleaned_mode, validated_branch = _validate_cleanup_workspace(
        rdir,
        workspace_raw,
        target_repo_raw=target_repo_raw,
        mode_raw=mode_raw,
        worktree_branch=worktree_branch,
        run_id=rdir.name,
    )
    if validated_repo is None and cleaned_mode == "git-worktree":
        return False
    cleanup_target = validated_repo if validated_repo is not None else rdir
    cleanup_workspace(
        target_repo=cleanup_target,
        workspace_dir=ws_path,
        mode=cleaned_mode,  # type: ignore[arg-type]
        worktree_branch=validated_branch,
    )
    return True


def cancel_run(
    run_id: str,
    *,
    cleanup: bool = False,
    grace_s: float = 3.0,
    agpkg_home: Path | None = None,
) -> dict[str, Any]:
    """Terminate an active run's verified process group, persist CANCELLED, and emit event."""
    validated = validate_run_id(run_id)
    rdir = run_dir_for(validated, agpkg_home)
    state_path = rdir / "state.json"
    validate_run_artifact_path(state_path, rdir, label="run state")
    if not state_path.is_file():
        raise RunStateError(f"Run state not found for run_id={validated!r} ({state_path})")

    state_lock = rdir / ".state.lock"
    with _interprocess_lock(state_lock):
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RunStateError(f"Failed to read run state {state_path}: {exc}") from exc
        if not isinstance(state_data, dict):
            raise RunStateError(f"Corrupted run state {state_path}: expected JSON object")

        raw_status = str(state_data.get("status") or "").strip().upper()
        if raw_status not in _ACTIVE_CANCEL_STATUSES:
            raise RunStateError(
                f"Cannot cancel run {validated!r} with non-active status {raw_status!r}"
            )

        killed_pids, _, _ = terminate_verified_run_processes(
            rdir,
            validated,
            state_data=state_data,
            grace_s=grace_s,
            allow_direct_children=False,
        )

        # Propagate cancellation to active child runs (fail closed if an active child fails).
        meta_raw = state_data.get("metadata")
        child_ids: list[str] = []
        if isinstance(meta_raw, dict):
            for raw_cid in meta_raw.get("active_child_run_ids") or []:
                if isinstance(raw_cid, str) and raw_cid.strip():
                    child_ids.append(raw_cid.strip())

        for child_id in child_ids:
            validated_child = validate_run_id(child_id)
            child_rdir = run_dir_for(validated_child, agpkg_home)
            child_lock = child_rdir / ".state.lock"
            with _interprocess_lock(child_lock):
                child_state_file = child_rdir / "state.json"
                if not child_state_file.is_file():
                    cancel_marker = child_rdir / ".cancelled"
                    validate_run_artifact_path(
                        cancel_marker, child_rdir, label="child cancel marker"
                    )
                    atomic_write_private_text(
                        cancel_marker,
                        json.dumps(
                            {
                                "run_id": validated_child,
                                "cancelled_by": validated,
                                "cancelled_at": datetime.now(UTC).isoformat(),
                            },
                            sort_keys=True,
                        )
                        + "\n",
                    )
                    continue
                try:
                    child_raw = json.loads(child_state_file.read_text(encoding="utf-8"))
                    child_status = str(child_raw.get("status") or "").strip().upper()
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise RunStateError(
                        f"Failed to inspect active child run {child_id!r} during cancel: {exc}"
                    ) from exc
                if child_status not in _ACTIVE_CANCEL_STATUSES:
                    continue
                child_res = cancel_run(
                    child_id,
                    cleanup=cleanup,
                    grace_s=grace_s,
                    agpkg_home=agpkg_home,
                )
            for cpid in child_res.get("killed_pids") or []:
                if isinstance(cpid, int) and cpid not in killed_pids:
                    killed_pids.append(cpid)
            if not child_res.get("ok"):
                raise RunStateError(f"Failed to cancel active child run {child_id!r}")

        clear_run_pid(validated, agpkg_home=agpkg_home)

        cancelled_str = RunStatus.CANCELLED.value
        state_data["status"] = cancelled_str
        state_data["background_pids"] = []
        state_data["updated_at"] = datetime.now(UTC).isoformat()

        cleaned_up = False
        if cleanup:
            cleaned_up = safe_cleanup_run_workspace(
                rdir,
                target_repo_raw=str(state_data.get("target_repo") or "").strip(),
                workspace_raw=str(state_data.get("workspace_dir") or "").strip(),
                mode_raw=str(state_data.get("workspace_mode") or "git-worktree"),
                worktree_branch=state_data.get("worktree_branch"),
            )
            state_data["workspace_cleaned"] = bool(cleaned_up)

        if isinstance(meta_raw, dict):
            meta_raw["cleaned"] = bool(cleaned_up)
            meta_raw["active_child_run_ids"] = []

        write_redacted_json(state_path, state_data)
        with contextlib.suppress(OSError):
            os.chmod(state_path, 0o600)

    append_run_event(
        validated,
        "run_cancelled",
        status=cancelled_str,
        detail={"killed_pids": killed_pids, "cleanup": cleanup, "cleaned_up": cleaned_up},
        agpkg_home=agpkg_home,
    )

    return {
        "ok": True,
        "run_id": validated,
        "status": cancelled_str,
        "killed_pids": killed_pids,
        "cleaned_up": cleaned_up,
    }
