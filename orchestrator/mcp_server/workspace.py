"""Workspace path validation for MCP requests (Windows-aware, fail closed).

A workspace must be an absolute, existing, local directory. It is resolved to its canonical form
(symlinks and directory junctions followed) *before* any authorization decision, then compared
case-insensitively against the operator allowlist. Anything ambiguous is refused.

Rejected outright: empty / NUL paths, relative paths, ``..`` components, UNC and device paths
(``\\\\server\\share``, ``\\\\?\\``, ``//host``), alternate data streams, missing directories, drive
roots, and links whose *target* resolves to a UNC path.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


class WorkspaceError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _is_unc(path: str) -> bool:
    p = path.replace("/", "\\")
    return p.startswith("\\\\")


def _check_lexical(raw: str) -> None:
    if not isinstance(raw, str) or not raw.strip():
        raise WorkspaceError("workspace_invalid", "workspace path must be a non-empty string")
    if "\x00" in raw:
        raise WorkspaceError("workspace_invalid", "workspace path contains a NUL character")
    if len(raw) > 1024:
        raise WorkspaceError("workspace_invalid", "workspace path is too long")
    if _is_unc(raw):
        raise WorkspaceError("workspace_unc_rejected", "UNC, network and device paths are not allowed")
    if os.name == "nt":
        if not _DRIVE_RE.match(raw):
            raise WorkspaceError("workspace_not_absolute",
                                 "workspace must be an absolute local path such as C:\\projects\\repo")
        if ":" in raw[2:]:
            raise WorkspaceError("workspace_invalid", "alternate data streams are not allowed in paths")
    elif not raw.startswith("/"):
        raise WorkspaceError("workspace_not_absolute", "workspace must be an absolute path")
    parts = re.split(r"[\\/]+", raw)
    if ".." in parts:
        raise WorkspaceError("workspace_traversal", "path traversal ('..') is not allowed")
    for part in parts[1:] if os.name == "nt" else parts:
        if os.name == "nt" and part and (part.endswith((".", " ")) and part not in (".",)):
            raise WorkspaceError("workspace_invalid", "path components may not end with a dot or a space")
        if os.name == "nt" and part.split(".")[0].upper() in _DEVICE_NAMES:
            raise WorkspaceError("workspace_invalid", "reserved device names are not allowed")


def canonicalize(raw: str) -> str:
    """Resolve to a canonical directory path or raise :class:`WorkspaceError`."""
    _check_lexical(raw)
    try:
        resolved = os.path.realpath(raw, strict=True) if hasattr(os.path, "realpath") else raw
    except (OSError, ValueError):
        raise WorkspaceError("workspace_missing", "workspace directory does not exist or cannot be resolved") from None
    if resolved.startswith("\\\\?\\"):
        resolved = resolved[4:]
    if _is_unc(resolved):
        raise WorkspaceError("workspace_unc_rejected", "the workspace resolves to a network (UNC) location")
    if not os.path.isdir(resolved):
        raise WorkspaceError("workspace_missing", "workspace is not an existing directory")
    p = Path(resolved)
    if p.parent == p:
        raise WorkspaceError("workspace_invalid", "a drive or filesystem root cannot be a workspace")
    return str(p)


def is_within(child: str, root: str) -> bool:
    c, r = _norm(child), _norm(root)
    if c == r:
        return True
    try:
        return os.path.commonpath([c, r]) == r
    except ValueError:      # different drives
        return False


@dataclass(frozen=True)
class WorkspaceDecision:
    canonical: str
    allowlisted_root: str


def authorize_workspace(raw: str, allowlist: Iterable[str]) -> WorkspaceDecision:
    """Canonicalise ``raw`` and require it to be inside an allowlisted root (re-resolved now)."""
    canonical = canonicalize(raw)
    roots = list(allowlist)
    if not roots:
        raise WorkspaceError("workspace_not_authorized",
                             "no workspaces are allowlisted; the operator must run `mcp-auth allow-workspace`")
    for root in roots:
        try:
            current = canonicalize(root)      # a junction re-pointed since it was allowlisted is re-resolved
        except WorkspaceError:
            continue
        if is_within(canonical, current):
            return WorkspaceDecision(canonical, current)
    raise WorkspaceError("workspace_not_authorized", "the workspace is not inside an operator-allowlisted directory")


def check_relevant_files(workspace_canonical: str, files: Iterable[str]) -> list[str]:
    """Existing relevant files must not escape the workspace through links. Nothing is read."""
    problems = []
    for f in files:
        full = f if os.path.isabs(f) else os.path.join(workspace_canonical, f)
        try:
            real = os.path.realpath(full)
        except (OSError, ValueError):
            problems.append(f"{f}: cannot be resolved")
            continue
        if real.startswith("\\\\?\\"):
            real = real[4:]
        if _is_unc(real) or not is_within(real, workspace_canonical):
            problems.append(f"{f}: resolves outside the workspace")
    return problems
