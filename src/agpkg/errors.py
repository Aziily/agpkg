"""Typed exception hierarchy for agpkg."""

from __future__ import annotations


class AgpkgError(Exception):
    """Base exception for all agpkg operational errors."""

    exit_code: int = 1


class RecipeValidationError(AgpkgError):
    """Raised when an agpkg.toml recipe fails schema or invariant validation."""

    exit_code: int = 2


class MissingDependencyError(AgpkgError):
    """Raised when a required system binary or runtime dependency is missing."""

    exit_code: int = 3


class SandboxError(AgpkgError):
    """Raised when sandbox setup or execution fails (never silently downgraded)."""

    exit_code: int = 4


class TamperDetectedError(AgpkgError):
    """Raised when SHA-256 protected files were modified, deleted, or added."""

    exit_code: int = 5


class RunStateError(AgpkgError):
    """Raised on invalid run_id lookup or disallowed state machine transition."""

    exit_code: int = 6


class FlowSyncConflictError(AgpkgError):
    """Raised when both Markdown and WebUI HTML changed since the last workspace sync."""

    exit_code: int = 7

    def __init__(self, message: str, *, conflicts: list[str] | None = None) -> None:
        super().__init__(message)
        self.conflicts: list[str] = list(conflicts or [])
