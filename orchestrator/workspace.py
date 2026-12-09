"""Disposable, isolated workspaces for smoke tests and analysis tasks."""

from __future__ import annotations

import hashlib
import secrets
import shutil
import tempfile
from pathlib import Path

MARKER = ".orchestrator-disposable"


class DisposableWorkspace:
    """A fresh temp directory outside any repository, fingerprinted before and after use."""

    def __init__(self, root: Path | None = None, keep: bool = False):
        self.root = root
        self.keep = keep
        self.path: Path | None = None
        self.nonce = "ORCH-" + secrets.token_hex(4).upper()
        self._before: dict[str, str] = {}

    def __enter__(self) -> "DisposableWorkspace":
        if self.root:
            self.root.mkdir(parents=True, exist_ok=True)
        self.path = Path(tempfile.mkdtemp(prefix="orch-ws-", dir=str(self.root) if self.root else None))
        (self.path / MARKER).write_text("created by ai-orchestrator; safe to delete\n", encoding="utf-8")
        (self.path / "sample.txt").write_text(f"The verification word is {self.nonce}\n", encoding="utf-8")
        self._before = self.fingerprint()
        return self

    def __exit__(self, *exc) -> None:
        if self.path and not self.keep:
            shutil.rmtree(self.path, ignore_errors=True)

    def fingerprint(self) -> dict[str, str]:
        assert self.path is not None
        result = {}
        for p in sorted(self.path.rglob("*")):
            if p.is_file():
                try:
                    result[p.relative_to(self.path).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    result[p.relative_to(self.path).as_posix()] = "unreadable"
        return result

    def changes(self) -> dict[str, list[str]]:
        after = self.fingerprint()
        before = self._before
        return {
            "added": sorted(set(after) - set(before)),
            "removed": sorted(set(before) - set(after)),
            "modified": sorted(k for k in set(before) & set(after) if before[k] != after[k]),
        }

    @staticmethod
    def is_disposable(path: Path | str | None) -> bool:
        return bool(path) and (Path(path) / MARKER).is_file()
