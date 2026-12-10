"""Repository-relative path policy: glob matching, ownership overlap, protected paths, link/escape checks.

All task paths are *repository-relative POSIX globs*. They are validated lexically (no absolute paths,
drive letters, ``..``, NUL, alternate data streams, reserved device names) and, where a filesystem path is
involved, canonically (symlinks and junctions followed) before containment is decided.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Iterable

_DEVICE = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
MAX_PATTERN = 260
IS_WINDOWS = os.name == "nt"

# Always protected, for every task and session. Operators may add more, never remove these.
DEFAULT_PROTECTED: tuple[str, ...] = (
    ".git/**", ".git", ".gitmodules", ".gitattributes", ".githooks/**", ".husky/**",
    ".env", ".env.*", "**/.env", "**/.env.*", "*.pem", "**/*.pem", "*.key", "**/*.key", "*.pfx", "**/*.pfx",
    "*.p12", "**/*.p12", "id_rsa*", "**/id_rsa*", "id_ed25519*", "**/id_ed25519*", "**/credentials*",
    "**/secrets/**", "**/secret.*", "**/.npmrc", "**/.pypirc", "**/.netrc", "**/.aws/**", "**/.ssh/**",
    ".claude/**", "**/.claude/**", "CLAUDE.md", ".cursor/**", "**/.cursor/**", ".agents/**", "**/.agents/**",
    ".gemini/**", "**/.gemini/**", ".antigravity/**",
    "config/orchestrator*.json", "config/mcp*.json", "config/quota.json", "config/model_registry.json",
    "config/routing_policies.json", "config/verification*.json", "runtime/**", "logs/**",
    ".github/workflows/**", "deploy/**", "**/deploy/**", "infra/**", "terraform/**", "**/*.tfstate",
    "**/docker-compose.prod*", "**/Dockerfile.prod*", "k8s/**", "helm/**",
)


class PathPolicyError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def norm_rel(raw: str) -> str:
    """Validate and normalise a repository-relative path or glob to POSIX form."""
    if not isinstance(raw, str) or not raw.strip():
        raise PathPolicyError("path_invalid", "path must be a non-empty string")
    if "\x00" in raw or len(raw) > MAX_PATTERN:
        raise PathPolicyError("path_invalid", "path contains NUL or is too long")
    p = raw.replace("\\", "/").strip()
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p) or p.startswith("~"):
        raise PathPolicyError("path_absolute", f"paths must be repository-relative: {raw!r}")
    if ":" in p:
        raise PathPolicyError("path_invalid", f"alternate data streams / drive syntax not allowed: {raw!r}")
    parts = [s for s in p.split("/") if s not in ("", ".")]
    if not parts:
        raise PathPolicyError("path_invalid", "path is empty after normalisation")
    for s in parts:
        if s == "..":
            raise PathPolicyError("path_traversal", f"'..' is not allowed: {raw!r}")
        if s.rstrip(". ").split(".")[0].upper() in _DEVICE:
            raise PathPolicyError("path_invalid", f"reserved device name in {raw!r}")
        if s != s.rstrip(" ") or (s.endswith(".") and s not in ("...",)):
            raise PathPolicyError("path_invalid", f"trailing dot/space segment in {raw!r}")
    out = "/".join(parts)
    if p.endswith("/"):
        out += "/**"
    return out


@lru_cache(maxsize=2048)
def _regex(pattern: str) -> re.Pattern[str]:
    i, out = 0, []
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE if IS_WINDOWS else 0)


def match(pattern: str, rel_path: str) -> bool:
    """Does ``rel_path`` (POSIX, repo-relative) fall under ``pattern``? A bare directory name covers its contents."""
    if _regex(pattern).match(rel_path):
        return True
    return not any(ch in pattern for ch in "*?") and _regex(pattern + "/**").match(rel_path) is not None


def matches_any(patterns: Iterable[str], rel_path: str) -> str | None:
    for p in patterns:
        if match(p, rel_path):
            return p
    return None


def _literal_prefix(pattern: str) -> list[str]:
    segs = []
    for s in pattern.split("/"):
        if any(ch in s for ch in "*?"):
            break
        segs.append(s.lower() if IS_WINDOWS else s)
    return segs


def patterns_overlap(a: str, b: str) -> bool:
    """Conservative: True when the two globs could match a common path (literal-prefix containment)."""
    pa, pb = _literal_prefix(a), _literal_prefix(b)
    n = min(len(pa), len(pb))
    if pa[:n] != pb[:n]:
        return False
    fa, fb = len(pa) == len(a.split("/")), len(pb) == len(b.split("/"))      # fully literal paths
    if fa and fb:
        return pa == pb or match(a, b) or match(b, a)
    return True


def sets_overlap(xs: Iterable[str], ys: Iterable[str]) -> list[tuple[str, str]]:
    return [(x, y) for x in xs for y in ys if patterns_overlap(x, y)]


# --------------------------------------------------------------------------- filesystem checks
def is_link(path: Path) -> bool:
    """Symlink or Windows reparse point (junction / mount point)."""
    try:
        if path.is_symlink():
            return True
        if IS_WINDOWS:
            st = os.lstat(path)
            return bool(getattr(st, "st_file_attributes", 0) & 0x400)      # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False
    return False


def canonical(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.realpath(str(path)))


def contained(child: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    c, r = os.path.normcase(str(canonical(child))), os.path.normcase(str(canonical(root)))
    return c == r or c.startswith(r.rstrip("\\/") + os.sep)


def safe_join(root: Path, rel: str) -> Path:
    """Join and prove the result (links resolved) stays inside ``root``; raises PathPolicyError otherwise."""
    rel = norm_rel(rel)
    target = root.joinpath(*rel.split("/"))
    if not contained(target, root):
        raise PathPolicyError("path_escape", f"{rel!r} resolves outside {root}")
    return target
