"""Workspace isolation helpers: git-worktree, ro-snapshot, dedicated-dir, and diff capture."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from agpkg.errors import AgpkgError, RunStateError
from agpkg.paths import (
    has_symlink_ancestor,
    is_same_or_parent,
    validate_run_artifact_path,
    validate_run_id,
    write_redacted_text,
)
from agpkg.redaction import redact_secrets
from agpkg.schema import WorkspaceMode
from agpkg.store import isolated_git_env, run_git


def _run_git(
    repo: Path,
    args: list[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = run_git(["-C", str(repo), *args], env=isolated_git_env())
    if check and proc.returncode != 0:
        raw_detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        detail = redact_secrets(raw_detail)
        raise AgpkgError(f"git {' '.join(args)} failed in {repo}: {detail}")
    return proc


def _is_git_repo(path: Path) -> bool:
    if not path.is_dir():
        return False
    proc = _run_git(path, ["rev-parse", "--is-inside-work-tree"], check=False)
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _handle_remove_readonly(
    func: Callable[..., object],
    path: str,
    _exc_info: object,
) -> None:
    with contextlib.suppress(OSError):
        parent = os.path.dirname(path)
        if parent and os.path.isdir(parent) and not os.path.islink(parent):
            os.chmod(parent, os.stat(parent).st_mode | stat.S_IRWXU)
        if not os.path.islink(path):
            os.chmod(path, stat.S_IRWXU)
        func(path)


def _rmtree_force(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
        return
    if path.exists():
        # Ensure read-only directories (e.g. 0500) are traversable before rmtree walks them.
        for root, dirs, _files in os.walk(path, topdown=True, followlinks=False):
            root_path = Path(root)
            if not root_path.is_symlink():
                with contextlib.suppress(OSError):
                    os.chmod(root_path, os.stat(root_path).st_mode | stat.S_IRWXU)
            for d in dirs:
                d_path = root_path / d
                if not d_path.is_symlink():
                    with contextlib.suppress(OSError):
                        os.chmod(d_path, os.stat(d_path).st_mode | stat.S_IRWXU)
        shutil.rmtree(path, onerror=_handle_remove_readonly)


def prepare_workspace(
    target_repo: Path,
    run_dir: Path,
    mode: WorkspaceMode,
    run_id: str,
) -> tuple[Path, str | None]:
    """Prepare an isolated workspace for a run without mutating the target repo working tree."""
    validated_run_id = validate_run_id(run_id)
    resolved_target = target_repo.expanduser().resolve()
    resolved_run_dir = run_dir.expanduser().resolve()
    resolved_run_dir.mkdir(parents=True, exist_ok=True)
    workspace_dir = resolved_run_dir / "workspace"

    if workspace_dir.exists() or workspace_dir.is_symlink():
        raise AgpkgError(f"Workspace directory already exists: {workspace_dir}")

    if mode == "git-worktree":
        check = _run_git(
            resolved_target,
            ["rev-parse", "--is-inside-work-tree", "--verify", "HEAD"],
            check=False,
        )
        if check.returncode != 0:
            if not _is_git_repo(resolved_target):
                raise AgpkgError(
                    f"Target path is not a git repository (required for git-worktree): "
                    f"{resolved_target}"
                )
            raise AgpkgError(
                f"Target git repository has no HEAD commit (cannot create worktree): "
                f"{resolved_target}"
            )
        branch = f"agpkg-run/{validated_run_id}"
        _run_git(
            resolved_target,
            ["worktree", "add", "-b", branch, str(workspace_dir), "HEAD"],
            check=True,
        )
        return workspace_dir.resolve(), branch

    if mode == "ro-snapshot":
        if not resolved_target.is_dir():
            raise AgpkgError(f"Target repository directory does not exist: {resolved_target}")
        if workspace_dir.resolve().is_relative_to(resolved_target):
            raise AgpkgError(
                f"Cannot create ro-snapshot workspace inside target_repo: "
                f"{workspace_dir} is inside {resolved_target}"
            )

        target_git_is_file = (resolved_target / ".git").is_file()

        def _ignore_git_temp(directory: str, names: list[str]) -> set[str]:
            ignored: set[str] = set()
            dir_path = Path(directory)
            if dir_path == resolved_target and target_git_is_file and ".git" in names:
                # Never copy a worktree .git pointer file that points back to the original repo.
                ignored.add(".git")
            is_inside_git = ".git" in dir_path.relative_to(resolved_target).parts
            if is_inside_git:
                for name in names:
                    if name.endswith(".lock") or name in {"worktrees", "FETCH_HEAD", "ORIG_HEAD"}:
                        ignored.add(name)
            return ignored

        shutil.copytree(
            resolved_target,
            workspace_dir,
            symlinks=True,
            ignore_dangling_symlinks=True,
            ignore=_ignore_git_temp,
        )
        return workspace_dir.resolve(), None

    if mode == "dedicated-dir":
        workspace_dir.mkdir(parents=True, exist_ok=True)
        return workspace_dir.resolve(), None

    raise AgpkgError(f"Unsupported workspace mode: {mode!r}")


def _git_worktree_entries(target_repo: Path) -> list[tuple[Path, str | None]]:
    """Return list of (resolved_worktree_path, attached_branch_ref_or_None)."""
    proc = _run_git(target_repo, ["worktree", "list", "--porcelain"], check=False)
    if proc.returncode != 0:
        return []
    entries: list[tuple[Path, str | None]] = []
    cur_path: Path | None = None
    cur_branch: str | None = None
    for line in proc.stdout.split("\n"):
        if not line.strip():
            if cur_path is not None:
                entries.append((cur_path, cur_branch))
            cur_path = None
            cur_branch = None
            continue
        if line.startswith("worktree "):
            raw_wt = line[len("worktree ") :].strip()
            if raw_wt:
                cur_path = Path(raw_wt).expanduser().resolve(strict=False)
        elif line.startswith("branch "):
            cur_branch = line[len("branch ") :].strip() or None
    if cur_path is not None:
        entries.append((cur_path, cur_branch))
    return entries


def cleanup_workspace(
    target_repo: Path,
    workspace_dir: Path,
    mode: WorkspaceMode,
    worktree_branch: str | None,
) -> None:
    """Clean up a temporary run workspace and any run-owned isolated git worktree/branch."""
    raw_ws = workspace_dir.expanduser()
    if raw_ws.is_symlink():
        raise RunStateError(f"Refusing symlinked workspace cleanup path: {raw_ws}")
    raw_target = target_repo.expanduser()
    if raw_target.is_symlink():
        raise RunStateError(f"Refusing symlinked target_repo during cleanup: {raw_target}")
    resolved_target = raw_target.resolve()
    resolved_workspace = raw_ws.resolve()

    if mode == "git-worktree":
        target_is_git = _is_git_repo(resolved_target)
        wt_entries = _git_worktree_entries(resolved_target) if target_is_git else []
        matched_entry = next(
            ((p, b) for p, b in wt_entries if p == resolved_workspace),
            None,
        )
        if target_is_git and matched_entry is not None and resolved_workspace.exists():
            _run_git(
                resolved_target,
                ["worktree", "remove", "--force", str(resolved_workspace)],
                check=False,
            )
        if resolved_workspace.exists():
            _rmtree_force(resolved_workspace)
        if target_is_git:
            _run_git(resolved_target, ["worktree", "prune"], check=False)
            if (
                worktree_branch
                and worktree_branch.startswith(("agpkg-run/", "agpkg/"))
                and matched_entry is not None
                and matched_entry[1] == f"refs/heads/{worktree_branch}"
            ):
                branch_ref = f"refs/heads/{worktree_branch}"
                other_holders = [
                    p
                    for p, b in wt_entries
                    if p != resolved_workspace and b == branch_ref
                ]
                if not other_holders:
                    current_branch_proc = _run_git(
                        resolved_target,
                        ["rev-parse", "--abbrev-ref", "HEAD"],
                        check=False,
                    )
                    current_branch = current_branch_proc.stdout.strip()
                    if current_branch != worktree_branch:
                        _run_git(
                            resolved_target,
                            ["branch", "-D", worktree_branch],
                            check=False,
                        )
        return

    if mode in ("ro-snapshot", "dedicated-dir"):
        _rmtree_force(resolved_workspace)
        return

    raise AgpkgError(f"Unsupported workspace mode: {mode!r}")


def strip_hidden_paths(
    workspace_dir: Path,
    hidden_paths: Sequence[str],
) -> list[str]:
    """Physically remove hidden_paths from an ephemeral workspace so subagents cannot read them.

    Validates every relative path stays strictly inside workspace_dir (no absolute paths or
    symlink traversal). Returns normalized workspace-relative paths that were removed.
    """
    resolved_ws = workspace_dir.expanduser().resolve()
    stripped: list[str] = []
    seen: set[str] = set()
    for raw in hidden_paths:
        raw_clean = raw.strip()
        if not raw_clean:
            continue
        if Path(raw_clean).is_absolute():
            raise AgpkgError(f"Invalid hidden path {raw!r}: must be relative to workspace")
        rel = raw_clean.strip("/")
        if not rel or rel in seen:
            continue
        p = Path(rel)
        if ".." in p.parts:
            raise AgpkgError(
                f"Invalid hidden path {raw!r}: parent traversal '..' is not allowed"
            )
        candidate = resolved_ws / p
        if not candidate.exists() and not candidate.is_symlink():
            continue
        # Ensure parent ancestors do not symlink outside workspace
        cur = resolved_ws
        for part in p.parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise AgpkgError(f"Refusing symlink ancestor for hidden path: {raw!r}")
        if not candidate.is_symlink() and not candidate.resolve().is_relative_to(resolved_ws):
            raise AgpkgError(f"Hidden path {raw!r} escapes workspace {resolved_ws}")
        if candidate.is_symlink() or candidate.is_file():
            with contextlib.suppress(OSError):
                if not candidate.is_symlink():
                    os.chmod(candidate, stat.S_IRWXU)
            candidate.unlink()
        else:
            _rmtree_force(candidate)
        seen.add(rel)
        stripped.append(rel)
    return stripped


def seal_workspace_for_hidden_paths(
    workspace_dir: Path,
    hidden_paths: Sequence[str],
    *,
    target_repo: Path | None = None,
    worktree_branch: str | None = None,
) -> tuple[list[str], bool]:
    """Strip hidden_paths AND detach/re-init workspace .git so git history cannot leak them.

    Without detaching a git-worktree from its parent repository's `.git` object database,
    `git show HEAD:<hidden_path>` or reading the `.git` gitdir pointer file can recover
    committed blobs of hidden files. Sealing converts the ephemeral workspace into a
    standalone, single-commit git repository whose HEAD contains only non-hidden files,
    while preserving `git status`, `git diff HEAD`, `agpkg verify`, and `agpkg apply`.
    """
    resolved_ws = workspace_dir.expanduser().resolve()
    stripped = strip_hidden_paths(resolved_ws, hidden_paths)
    if not hidden_paths:
        return stripped, False

    git_entry = resolved_ws / ".git"
    is_git_symlink = git_entry.is_symlink()
    was_worktree_pointer = git_entry.is_file() and not is_git_symlink
    has_git_dir = git_entry.is_dir() and not is_git_symlink
    if not was_worktree_pointer and not has_git_dir and not is_git_symlink:
        return stripped, False

    excludes = [p.strip().strip("/") for p in hidden_paths if p and p.strip().strip("/")]

    # If already sealed as a standalone single-commit agpkg-isolated repo, nothing new was
    # stripped, AND HEAD contains none of the hidden paths, skip redundant re-sealing.
    # Otherwise re-seal so git history cannot leak hidden paths even when deleted from worktree.
    if has_git_dir and not stripped:
        branch_proc = _run_git(resolved_ws, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        count_proc = _run_git(resolved_ws, ["rev-list", "--count", "HEAD"], check=False)
        if (
            branch_proc.returncode == 0
            and branch_proc.stdout.strip() == "agpkg-isolated"
            and count_proc.returncode == 0
            and count_proc.stdout.strip() == "1"
        ):
            if not excludes:
                return stripped, False
            ls_proc = _run_git(
                resolved_ws,
                ["ls-tree", "-r", "--name-only", "HEAD", "--", *excludes],
                check=False,
            )
            if ls_proc.returncode == 0 and not ls_proc.stdout.strip():
                return stripped, False

    # Preserve any in-progress Phase-1 edits (tracked diffs + untracked files) as unstaged
    # working-tree changes on top of the new isolated baseline rather than baking them into HEAD.
    # Never run git diff/reset against a symlinked .git pointer (unlink and re-init directly).
    pre_seal_patch = ""
    pre_seal_untracked: list[str] = []
    if not is_git_symlink:
        diff_args = ["diff", "--binary", "HEAD"]
        if excludes:
            diff_args.extend(["--", "."])
            diff_args.extend(f":(exclude){ex}" for ex in excludes)
        pre_seal_patch = _run_git(resolved_ws, diff_args, check=False).stdout
        pre_seal_untracked = [
            ln
            for ln in _run_git(
                resolved_ws,
                ["ls-files", "-z", "--others", "--exclude-standard"],
                check=False,
            ).stdout.split("\0")
            if ln
            and not any(ln == ex or ln.startswith(ex + "/") for ex in excludes)
        ]

    staged_backup_dir: Path | None = None
    saved_untracked: list[tuple[str, Path]] = []
    if pre_seal_patch or pre_seal_untracked:
        import tempfile

        staged_backup_dir = Path(tempfile.mkdtemp(prefix="agpkg-seal-stash-"))
        try:
            for idx, rel in enumerate(pre_seal_untracked):
                src = resolved_ws / rel
                if not src.exists() and not src.is_symlink():
                    continue
                dst = staged_backup_dir / f"u{idx}"
                shutil.move(str(src), str(dst))
                saved_untracked.append((rel, dst))
            if pre_seal_patch:
                # Reset BOTH index and working tree to HEAD so staged edits/additions/deletions
                # are not baked into the new isolated baseline commit.
                _run_git(resolved_ws, ["reset", "--hard", "-q", "HEAD"], check=True)
                # Re-strip hidden_paths in case reset restored a tracked hidden path.
                strip_hidden_paths(resolved_ws, hidden_paths)
        except Exception:
            for rel, dst in saved_untracked:
                orig = resolved_ws / rel
                orig.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists() or dst.is_symlink():
                    shutil.move(str(dst), str(orig))
            _rmtree_force(staged_backup_dir)
            raise

    try:
        if is_git_symlink:
            git_entry.unlink()
        elif was_worktree_pointer:
            git_entry.unlink()
            if target_repo is not None:
                resolved_target = target_repo.expanduser().resolve()
                if _is_git_repo(resolved_target):
                    _run_git(resolved_target, ["worktree", "prune"], check=False)
                    if worktree_branch:
                        cur = _run_git(
                            resolved_target,
                            ["rev-parse", "--abbrev-ref", "HEAD"],
                            check=False,
                        ).stdout.strip()
                        if cur != worktree_branch:
                            _run_git(
                                resolved_target,
                                ["branch", "-D", worktree_branch],
                                check=False,
                            )
        elif has_git_dir:
            _rmtree_force(git_entry)

        _run_git(resolved_ws, ["init", "-q", "-b", "agpkg-isolated"])
        _run_git(resolved_ws, ["config", "user.name", "agpkg"])
        _run_git(resolved_ws, ["config", "user.email", "agpkg@local"])
        _run_git(resolved_ws, ["add", "-A"])
        _run_git(
            resolved_ws,
            [
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-q",
                "--no-verify",
                "--allow-empty",
                "-m",
                "agpkg isolated baseline",
            ],
        )

        if pre_seal_patch and staged_backup_dir is not None:
            patch_tmp = staged_backup_dir / "pre_seal.patch"
            patch_tmp.write_text(pre_seal_patch, encoding="utf-8")
            _run_git(resolved_ws, ["apply", "--binary", str(patch_tmp)], check=True)
        for rel, dst in saved_untracked:
            orig = resolved_ws / rel
            orig.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                shutil.move(str(dst), str(orig))
    finally:
        if staged_backup_dir is not None and staged_backup_dir.exists():
            _rmtree_force(staged_backup_dir)
    return stripped, True


def capture_git_diff(
    workspace_dir: Path,
    diff_path: Path,
    *,
    exclude_paths: Sequence[str] = (),
    run_dir: Path | None = None,
) -> Path | None:
    """Capture redacted git diff HEAD plus unified diffs for new untracked files to diff_path."""
    raw_diff = diff_path.expanduser()
    if raw_diff.is_symlink():
        raise RunStateError(f"Refusing symlinked diff path: {raw_diff}")
    if run_dir is not None:
        resolved_diff = validate_run_artifact_path(raw_diff, run_dir, label="diff.patch")
    else:
        trusted_parent = raw_diff.parent.resolve()
        if raw_diff.parent.is_symlink():
            raise RunStateError(f"Refusing symlinked diff parent directory: {raw_diff.parent}")
        if has_symlink_ancestor(trusted_parent, trusted_parent / raw_diff.name):
            raise RunStateError(f"Refusing symlinked diff path: {raw_diff}")
        resolved_diff = raw_diff.resolve(strict=False)
        if not is_same_or_parent(trusted_parent, resolved_diff):
            raise RunStateError(f"Refusing diff path outside parent {trusted_parent}: {raw_diff}")

    resolved_ws = workspace_dir.expanduser().resolve()
    if not _is_git_repo(resolved_ws):
        return None

    diff_args = ["diff", "--binary", "HEAD"]
    excludes = [p.strip().strip("/") for p in exclude_paths if p and p.strip().strip("/")]
    if excludes:
        diff_args.append("--")
        diff_args.append(".")
        for ex in excludes:
            diff_args.append(f":(exclude){ex}")
    diff_proc = _run_git(resolved_ws, diff_args, check=False)
    untracked_proc = _run_git(
        resolved_ws,
        ["ls-files", "-z", "--others", "--exclude-standard"],
        check=False,
    )

    parts: list[str] = []
    if diff_proc.stdout:
        parts.append(diff_proc.stdout)

    untracked_lines = [line for line in untracked_proc.stdout.split("\0") if line]
    if excludes:
        untracked_lines = [
            ln
            for ln in untracked_lines
            if not any(ln == ex or ln.startswith(ex + "/") for ex in excludes)
        ]
    for rel in untracked_lines:
        candidate = resolved_ws / rel
        if candidate.is_symlink() or not candidate.is_file():
            continue
        new_proc = _run_git(
            resolved_ws,
            ["diff", "--no-index", "--binary", "--", "/dev/null", rel],
            check=False,
        )
        if new_proc.stdout:
            parts.append(new_proc.stdout)

    # Preserve each chunk's trailing blank lines verbatim (GIT binary patches require them).
    content = "".join(p if p.endswith("\n") else p + "\n" for p in parts) if parts else ""
    write_redacted_text(resolved_diff, content)
    return resolved_diff
