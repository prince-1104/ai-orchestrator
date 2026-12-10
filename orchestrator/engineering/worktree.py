"""Git worktree manager: one dedicated, orchestrator-owned worktree per writing task.

Isolation here is *Git-level only*: a worktree separates branches, index and working files. It is not an
operating-system boundary; a worker process can still reach anything the operator's account can reach.

Guarantees: validated ids and canonical paths, explicit base commit, unique branch + directory, ownership
tracking, never touching the user's checkout, never stashing/discarding/overwriting user changes, and
preserving any worktree that holds unreviewed changes.
"""

from __future__ import annotations

import hashlib
import os
import stat
import re
import shutil
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gitutil import GitError, git, porcelain
from .paths import PathPolicyError, contained, canonical, is_link
from .tasks import EngStore

BRANCH_PREFIX = "ai/task-"
_SAFE = re.compile(r"[^A-Za-z0-9._-]")
HASH_CHUNK = 1 << 20          # streaming read size: memory use is bounded by this, never by file size
HASH_RETRIES = 2
MAX_FILES = 60000


class WorktreeError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


@dataclass
class Snapshot:
    files: dict[str, tuple[str, int, str]] = field(default_factory=dict)   # rel -> (kind, size, digest)
    complete: bool = True
    problems: list[str] = field(default_factory=list)       # files that could not be verified (bounded)

    def note(self, rel: str, why: str) -> None:
        self.complete = False
        if len(self.problems) < 20:
            self.problems.append(f"{rel}: {why}")

    def diff(self, after: "Snapshot") -> dict[str, list[str]]:
        added = sorted(set(after.files) - set(self.files))
        deleted = sorted(set(self.files) - set(after.files))
        modified = sorted(p for p in set(self.files) & set(after.files) if self.files[p] != after.files[p])
        return {"added": added, "modified": modified, "deleted": deleted}


def branch_name(task_id: str) -> str:
    safe = _SAFE.sub("-", task_id).strip(".-")
    if not safe or ".." in safe or safe.endswith(".lock"):
        raise WorktreeError("invalid_task_id", f"task id {task_id!r} cannot form a branch name")
    return BRANCH_PREFIX + safe


def _hash_file(p: Path) -> tuple[str, int, str]:
    """Streaming SHA-256 of a regular file, regardless of size, with bounded memory.

    Raises OSError for inaccessible files and ``_Unstable`` when the file changed (size, mtime, identity) or was
    swapped for a link while it was being read, so the caller never records a digest that does not describe a
    single consistent state."""
    before = os.lstat(p)
    if not stat.S_ISREG(before.st_mode):
        raise _Unstable("not a regular file")
    h = hashlib.sha256()
    binary = False
    first = True
    total = 0
    with open(p, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK)
            if not chunk:
                break
            if first:
                binary = b"\x00" in chunk[:8192]
                first = False
            total += len(chunk)
            h.update(chunk)
    after = os.lstat(p)
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino)             or total != after.st_size or is_link(p):
        raise _Unstable("file changed while it was being hashed")
    return ("binary" if binary else "text"), total, h.hexdigest()


class _Unstable(Exception):
    pass


def snapshot(root: Path, max_files: int = MAX_FILES) -> Snapshot:
    """Filesystem inventory including untracked and ignored files (``git diff`` alone misses those).

    Every regular file is content-hashed with streaming SHA-256 (no size limit). Directory symlinks/junctions are
    recorded as links and never followed. Anything that cannot be verified (unreadable file or directory, file
    modified during hashing, unexpected file type) marks the snapshot incomplete and is listed in ``problems``;
    the boundary check turns that into REQUIRES_REVIEW. The root ``.git`` file is included, so replacing it shows
    up as a protected-path change; nested ``.git`` entries are kept so a nested repository shows up as a change."""
    snap = Snapshot()
    base = str(root)

    def walk_error(exc: OSError) -> None:
        snap.note(os.path.relpath(exc.filename or base, base).replace("\\", "/"), "directory not readable")

    for dirpath, dirnames, filenames in os.walk(base, followlinks=False, onerror=walk_error):
        rel_dir = os.path.relpath(dirpath, base).replace("\\", "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        keep = []
        for d in dirnames:
            p = Path(dirpath) / d
            rel = f"{rel_dir}/{d}" if rel_dir else d
            try:
                linked = is_link(p)
            except OSError:
                snap.note(rel, "cannot inspect directory")
                continue
            if linked:
                snap.files[rel] = ("link", 0, "")
                continue
            if d == ".git":                             # nested repository, or the worktree link replaced by a dir
                snap.files[rel + "/"] = ("nested_repo" if rel_dir else "gitdir_replaced", 0, "")
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            rel = f"{rel_dir}/{f}" if rel_dir else f
            p = Path(dirpath) / f
            if len(snap.files) >= max_files:
                snap.note(rel, "file limit reached")
                return snap
            try:
                if is_link(p):
                    snap.files[rel] = ("link", 0, "")
                    continue
                for attempt in range(HASH_RETRIES + 1):
                    try:
                        snap.files[rel] = _hash_file(p)
                        break
                    except _Unstable as exc:
                        if attempt == HASH_RETRIES:
                            snap.files[rel] = ("unstable", 0, "")
                            snap.note(rel, str(exc))
            except OSError as exc:
                snap.files[rel] = ("unreadable", 0, "")
                snap.note(rel, f"unreadable ({type(exc).__name__})")
    return snap


def git_integrity(repo: str | os.PathLike[str]) -> dict[str, str]:
    """Hashes of repository configuration and hooks (as seen from ``repo``). A worker that edits hooks or
    config - even outside its worktree - changes this fingerprint."""
    out: dict[str, str] = {}
    try:
        common = git(repo, ["rev-parse", "--git-common-dir"]).out.strip()
        gitdir = git(repo, ["rev-parse", "--git-dir"]).out.strip()
    except GitError:
        return {"error": "git-dir unavailable"}
    for label, d in (("common", common), ("gitdir", gitdir)):
        base = Path(d) if os.path.isabs(d) else Path(repo) / d
        for name in ("config", "config.worktree", "info/exclude", "info/attributes"):
            f = base / name
            if f.is_file():
                out[f"{label}:{name}"] = hashlib.sha256(f.read_bytes()).hexdigest()
        hooks = base / "hooks"
        if hooks.is_dir():
            for h in sorted(hooks.iterdir()):
                if h.is_file() and not h.name.endswith(".sample"):
                    out[f"{label}:hooks/{h.name}"] = hashlib.sha256(h.read_bytes()).hexdigest()
    return out


class WorktreeManager:
    def __init__(self, store: EngStore, root: Path):
        self.store = store
        self.root = Path(root)

    # ------------------------------------------------------------------ repository checks
    @staticmethod
    def validate_repo(path: str) -> Path:
        p = canonical(path)
        if not p.is_dir():
            raise WorktreeError("repo_missing", "repository directory does not exist")
        try:
            top = git(p, ["rev-parse", "--show-toplevel"]).out.strip()
            bare = git(p, ["rev-parse", "--is-bare-repository"]).out.strip()
        except GitError as exc:
            raise WorktreeError("not_a_repository", str(exc)) from None
        if bare == "true":
            raise WorktreeError("bare_repository", "bare repositories are not supported")
        if os.path.normcase(str(canonical(top))) != os.path.normcase(str(p)):
            raise WorktreeError("not_repository_root", "the path must be the repository root, not a subdirectory")
        return p

    @staticmethod
    def resolve_commit(repo: Path, rev: str) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}|HEAD", rev or ""):
            raise WorktreeError("base_commit_invalid", "base commit must be a hexadecimal id (or HEAD)")
        try:
            return git(repo, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"]).out.strip()
        except GitError:
            raise WorktreeError("base_commit_unknown", f"commit {rev!r} does not exist in the repository") from None

    @staticmethod
    def head(repo: Path) -> str:
        return git(repo, ["rev-parse", "HEAD"]).out.strip()

    @staticmethod
    def current_branch(repo: Path) -> str | None:
        r = git(repo, ["symbolic-ref", "--short", "-q", "HEAD"], check=False)
        return r.out.strip() or None

    @staticmethod
    def dirty_files(repo: Path) -> list[str]:
        return [p for _, p in porcelain(repo)]

    # ------------------------------------------------------------------ layout
    def repo_key(self, repo: Path) -> str:
        return hashlib.sha256(os.path.normcase(str(repo)).encode()).hexdigest()[:12]

    def worktree_path(self, repo: Path, task_id: str) -> Path:
        name = _SAFE.sub("-", task_id).strip(".-")[:80] or "task"
        suffix = hashlib.sha256(task_id.encode()).hexdigest()[:8]
        path = self.root / self.repo_key(repo) / f"{name}-{suffix}"
        if contained(path, repo) or contained(repo, path):
            raise WorktreeError("worktree_inside_repository", "worktrees must live outside the application checkout")
        return path

    # ------------------------------------------------------------------ lifecycle
    def create(self, task_id: str, repo: Path, base_commit: str, merge_branches: list[str] | None = None) -> dict[str, Any]:
        """Create the task's branch + worktree from ``base_commit``; fold in verified prerequisite branches.

        The worktree is registered *before* creation so a crash leaves an owned, discoverable record."""
        base = self.resolve_commit(repo, base_commit)
        branch = branch_name(task_id)
        path = self.worktree_path(repo, task_id)
        if self.store.get_worktree(task_id) is not None:
            raise WorktreeError("worktree_exists", f"a worktree is already registered for {task_id}")
        if path.exists():
            raise WorktreeError("worktree_path_exists", f"directory already exists: {path}")
        if git(repo, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False).code == 0:
            raise WorktreeError("branch_exists", f"branch {branch} already exists")
        if git(repo, ["check-ref-format", "--branch", branch], check=False).code != 0:
            raise WorktreeError("invalid_task_id", f"{branch!r} is not a valid branch name")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.store.put_worktree(task_id, repo=str(repo), branch=branch, path=str(path), base_commit=base,
                                state="creating", owner_pid=os.getpid(), owner_host=socket.gethostname())
        try:
            git(repo, ["worktree", "add", "-b", branch, str(path), base])
        except GitError as exc:
            self.store.update_worktree(task_id, state="failed_to_create", note=str(exc)[:200])
            raise WorktreeError("worktree_create_failed", str(exc)) from None
        for other in merge_branches or []:       # verified prerequisite artifacts, never stale base code
            r = git(path, ["merge", "--no-ff", "--no-edit", "-m", f"ai: inherit {other}", other],
                    check=False, identity=True)
            if r.code != 0:
                git(path, ["merge", "--abort"], check=False)
                self.store.update_worktree(task_id, state="merge_conflict", note=f"merging {other}")
                raise WorktreeError("prerequisite_merge_conflict",
                                    f"prerequisite branch {other} does not merge cleanly into the task base")
        head = git(path, ["rev-parse", "HEAD"]).out.strip()
        self.store.update_worktree(task_id, state="ready", head_commit=head)
        return {"task_id": task_id, "branch": branch, "path": str(path), "base_commit": base, "head_commit": head}

    def assert_owned(self, task_id: str) -> dict[str, Any]:
        wt = self.store.get_worktree(task_id)
        if wt is None:
            raise WorktreeError("worktree_unknown", f"no worktree registered for {task_id}")
        if wt["owner_host"] != socket.gethostname():
            raise WorktreeError("worktree_foreign_host", "worktree is owned by another host")
        p = Path(wt["path"])
        if not p.is_dir():
            raise WorktreeError("worktree_missing", "worktree directory no longer exists")
        if not contained(p, self.root):
            raise WorktreeError("worktree_outside_root", "worktree path is outside the managed directory")
        return wt

    def changed(self, task_id: str) -> list[tuple[str, str]]:
        return porcelain(self.assert_owned(task_id)["path"], ignored=False)

    def diff_summary(self, task_id: str, max_files: int = 50, max_patch_chars: int = 0) -> dict[str, Any]:
        wt = self.assert_owned(task_id)
        path = wt["path"]
        git(path, ["add", "-N", "--", "."], check=False)         # intent-to-add: untracked files appear in diff
        stat = git(path, ["diff", "--numstat", wt["base_commit"]]).out.splitlines()
        files = []
        for line in stat[:max_files]:
            a, d, name = (line.split("\t", 2) + ["", "", ""])[:3]
            files.append({"path": name, "added": None if a == "-" else int(a), "deleted": None if d == "-" else int(d),
                          "binary": a == "-"})
        out: dict[str, Any] = {"files": files, "files_total": len(stat), "truncated": len(stat) > max_files}
        if max_patch_chars:
            patch = git(path, ["diff", "--no-color", wt["base_commit"]]).out
            out["patch"] = patch[:max_patch_chars]
            out["patch_truncated"] = len(patch) > max_patch_chars
        return out

    def commit(self, task_id: str, message: str) -> str:
        """Commit the (already boundary-checked) changes onto the task branch. Hooks are disabled."""
        wt = self.assert_owned(task_id)
        git(wt["path"], ["add", "-A", "--", "."])
        if not git(wt["path"], ["status", "--porcelain"]).out.strip():
            head = git(wt["path"], ["rev-parse", "HEAD"]).out.strip()
        else:
            git(wt["path"], ["commit", "--no-verify", "-q", "-m", message[:200]], identity=True)
            head = git(wt["path"], ["rev-parse", "HEAD"]).out.strip()
        return head

    def has_unreviewed_changes(self, task_id: str) -> bool:
        """Uncommitted changes, or commits made after the worktree started, unless an operator marked the
        worktree integrated/discarded."""
        wt = self.store.get_worktree(task_id)
        if wt is None or not Path(wt["path"]).is_dir():
            return False
        if git(wt["path"], ["status", "--porcelain", "--untracked-files=all"]).out.strip():
            return True
        if wt["state"] in ("integrated", "discarded"):
            return False
        start = wt["head_commit"] or wt["base_commit"]
        ahead = git(wt["path"], ["rev-list", "--count", f"{start}..HEAD"]).out.strip()
        return ahead not in ("", "0")

    def remove(self, task_id: str) -> dict[str, Any]:
        """Safe cleanup. Refuses when the worktree holds unreviewed changes; never uses --force."""
        wt = self.assert_owned(task_id)
        if self.has_unreviewed_changes(task_id):
            self.store.update_worktree(task_id, state="preserved", note="unreviewed changes retained")
            raise WorktreeError("worktree_has_unreviewed_changes", "changes are preserved for review; not removed")
        repo = wt["repo"]
        git(repo, ["worktree", "remove", wt["path"]])
        git(repo, ["branch", "-d", wt["branch"]], check=False)       # -d refuses unmerged work
        self.store.update_worktree(task_id, state="removed")
        return {"removed": wt["path"], "branch": wt["branch"]}

    def discard(self, task_id: str) -> dict[str, Any]:
        """OPERATOR-ONLY, destructive: drop a worktree *including* unreviewed changes (explicit typed confirmation
        in the CLI). Never reachable from MCP."""
        wt = self.assert_owned(task_id)
        self.store.update_worktree(task_id, state="discarded")
        git(wt["repo"], ["worktree", "remove", "--force", wt["path"]])
        git(wt["repo"], ["branch", "-D", wt["branch"]], check=False)
        self.store.update_worktree(task_id, state="removed")
        return {"discarded": wt["path"], "branch": wt["branch"]}

    # ------------------------------------------------------------------ conflicts
    @staticmethod
    def merge_conflicts(repo: Path, a: str, b: str) -> list[str]:
        """Conflicting paths when merging ref ``b`` into ``a`` (read-only: ``git merge-tree --write-tree``)."""
        r = git(repo, ["merge-tree", "--write-tree", "--no-messages", "--name-only", a, b], check=False)
        if r.code == 0:
            return []
        if r.code == 1:
            lines = [ln for ln in r.out.splitlines()[1:] if ln.strip()]
            return lines or ["<unlisted conflict>"]
        raise WorktreeError("merge_tree_failed", r.err.strip()[:200])
