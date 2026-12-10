"""Write-boundary enforcement: compare filesystem snapshots (not just ``git diff``) against a task's ownership.

Checked: changes outside ``allowed_paths``; protected-path modifications (defaults + session + task);
unauthorised file creation and unexpected deletion; symlink/junction creation; nested repositories;
unexpected binary artifacts; repository config / hook tampering; modification of the *main* checkout.

This is detection after the fact. It is evidence for the operator, not a sandbox: a worker that wrote outside
the worktree (or outside the repository altogether) is detected only to the extent the main checkout and Git
configuration fingerprints changed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .paths import DEFAULT_PROTECTED, match, matches_any
from .worktree import Snapshot

MAX_VIOLATIONS = 50


@dataclass
class Violation:
    code: str
    path: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "detail": self.detail}


@dataclass
class BoundaryReport:
    changes: dict[str, list[str]]
    violations: list[Violation] = field(default_factory=list)
    verifiable: bool = True

    @property
    def ok(self) -> bool:
        return not self.violations and self.verifiable

    @property
    def change_count(self) -> int:
        return sum(len(v) for v in self.changes.values())

    def to_dict(self, limit: int = 20) -> dict[str, Any]:
        return {"ok": self.ok, "verifiable": self.verifiable, "violations_total": len(self.violations),
                "violations": [v.to_dict() for v in self.violations[:limit]],
                "changed": {k: v[:limit] for k, v in self.changes.items()},
                "changed_total": {k: len(v) for k, v in self.changes.items()}}


def effective_protected(*extra: Iterable[str]) -> tuple[str, ...]:
    out = list(DEFAULT_PROTECTED)
    for group in extra:
        out.extend(group)
    return tuple(dict.fromkeys(out))


def check(before: Snapshot, after: Snapshot, *, allowed: Iterable[str], protected: Iterable[str],
          expected_artifacts: Iterable[str] = (), allow_deletions: bool = False,
          integrity_before: dict[str, str] | None = None, integrity_after: dict[str, str] | None = None,
          main_before: Any = None, main_after: Any = None) -> BoundaryReport:
    allowed, protected, expected = tuple(allowed), tuple(protected), tuple(expected_artifacts)
    changes = before.diff(after)
    rep = BoundaryReport(changes=changes, verifiable=before.complete and after.complete)
    v = rep.violations

    def add(code: str, path: str, detail: str) -> None:
        if len(v) < MAX_VIOLATIONS:
            v.append(Violation(code, path, detail))

    for kind, paths in changes.items():
        for rel in paths:
            probe = rel.rstrip("/")
            hit = matches_any(protected, probe)
            if hit:
                add("protected_path_modified", rel, f"{kind} path matches protected pattern {hit!r}")
                continue
            if not matches_any(allowed, probe):
                code = {"added": "unauthorized_file_creation", "modified": "outside_allowed_boundary",
                        "deleted": "unexpected_deletion"}[kind]
                add(code, rel, f"{kind} path is outside allowed_paths")
                continue
            if kind == "deleted" and not allow_deletions:
                add("unexpected_deletion", rel, "deletion not permitted for this task (allow_deletions is false)")
            if kind in ("added", "modified"):
                meta = after.files.get(rel)
                if meta is None:
                    continue
                ftype = meta[0]
                if ftype == "link":
                    add("link_created", rel, "symlink or junction created or modified")
                elif ftype in ("nested_repo", "gitdir_replaced"):
                    add("nested_repository", rel, "nested repository or replaced .git entry")
                elif ftype == "binary" and not matches_any(expected, probe):
                    add("unexpected_binary_artifact", rel, f"{ftype} file is not an expected artifact")
                elif ftype in ("unreadable", "unstable"):
                    add("unverifiable_file", rel, "file could not be inspected")
    # Entries that are links/nested repos but unchanged between snapshots are pre-existing: not violations.
    if integrity_before is not None and integrity_after is not None and integrity_before != integrity_after:
        keys = sorted(k for k in set(integrity_before) | set(integrity_after)
                      if integrity_before.get(k) != integrity_after.get(k))
        add("git_configuration_modified", ", ".join(keys[:5]), "repository config or hooks changed")
    if main_before is not None and main_after is not None and main_before != main_after:
        add("main_checkout_modified", "<application checkout>",
            "the user's checkout changed while the worker ran (HEAD or working-tree status differs)")
    if not rep.verifiable:
        why = "; ".join((before.problems + after.problems)[:5]) or "file inventory was incomplete"
        add("snapshot_incomplete", "<worktree>", f"changes cannot be fully verified: {why}"[:400])
    return rep
