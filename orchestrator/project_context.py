"""Shared, per-project context for Claude, Cursor and Antigravity: four plain files in ``<workspace>/.ai/``.

* ``PROJECT_CONTEXT.md``: architecture, stack, requirements, conventions. Written by the lead engineer.
* ``DECISIONS.md``: technical decisions with reasoning. Append-only, never compacted.
* ``HANDOFF.md``: verified findings, blockers and next steps. Older entries are compacted to one line.
* ``TASKS.json``: a generated snapshot of the orchestrator's own task state (SQLite stays the source of truth).

Only the lead engineer (Claude, through ``record_context``) writes decisions and findings, after validating them.
Raw worker output is never stored here. Workers receive a selection: the sections, decisions and findings that
share files or keywords with their task, within a fixed character budget.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .redaction import redact

DIR = ".ai"
PROJECT, DECISIONS, HANDOFF, TASKS = "PROJECT_CONTEXT.md", "DECISIONS.md", "HANDOFF.md", "TASKS.json"
KINDS = ("finding", "decision", "blocker", "next_step")
MAX_SUMMARY, MAX_DETAILS, MAX_FILES = 300, 2000, 20
BUDGET = 2400                       # characters of context per worker prompt
COMPACT_AFTER_ENTRIES, KEEP_FULL = 24, 8
ALWAYS_SECTIONS = ("stack", "conventions")

TEMPLATES = {
    PROJECT: "# Project context\n\n<!-- Lead engineer maintains this. Workers receive only the sections relevant to "
             "their task, plus Stack and Conventions. Keep each section short. -->\n\n## Stack\n\n## Architecture\n\n"
             "## Requirements\n\n## Conventions\n",
    DECISIONS: "# Decisions\n\n<!-- Append-only, written through record_context. Never compacted. -->\n",
    HANDOFF: "# Handoff\n\n<!-- Verified findings, blockers and next steps, written through record_context. Older "
             "entries are compacted into the Archive section. -->\n\n## Archive\n",
    # TASKS.json is a generated snapshot: never committed, and invisible to the main-checkout guard of writing runs
    ".gitignore": "TASKS.json\n",
}

_lock = threading.Lock()
_WORD = re.compile(r"[a-z][a-z0-9_]{3,}")
_STOP = frozenset("this that with from into have will when then than were what which them they their there these "
                  "those should would could does done make made only also after before task file files code line "
                  "lines tests test explain identify minimal root cause modify without".split())


def _clean(text: Any, limit: int) -> str:
    t = redact(str(text or "")).replace("\x00", "").replace("\r", "").strip()
    return t if len(t) <= limit else t[: limit - 3] + "..."


def _one_line(text: Any, limit: int) -> str:
    return " ".join(_clean(text, limit).split())


def _norm_file(f: str) -> str:
    return f.strip().replace("\\", "/").lstrip("./").lower()


def _keywords(*texts: str) -> set[str]:
    words: set[str] = set()
    for t in texts:
        words.update(w for w in _WORD.findall(t.lower()) if w not in _STOP)
    return words


def _file_overlap(a: Iterable[str], b: Iterable[str]) -> int:
    na, nb = {_norm_file(x) for x in a if x}, {_norm_file(x) for x in b if x}
    base = lambda s: {p.rsplit("/", 1)[-1] for p in s}      # noqa: E731
    return len(na & nb) or len(base(na) & base(nb))


@dataclass
class Entry:
    header: str
    task_id: str = ""
    kind: str = ""
    date: str = ""
    files: list[str] = field(default_factory=list)
    summary: str = ""
    body: str = ""
    archived: bool = False

    def full(self, limit: int = 600) -> str:
        text = f"- [{self.kind or 'decision'}] {self.summary}"
        if self.files:
            text += f" (files: {', '.join(self.files)})"
        if self.body:
            text += "\n  " + self.body.replace("\n", "\n  ")
        return text if len(text) <= limit else text[: limit - 3] + "..."

    def line(self) -> str:
        return f"- [{self.kind or 'decision'}] {self.summary}"


def _sections(text: str) -> list[tuple[str, str]]:
    """``## heading`` sections with HTML comments removed; empty sections are dropped."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    out, title, buf = [], None, []
    for line in text.splitlines():
        if line.startswith("## "):
            if title is not None:
                out.append((title, "\n".join(buf).strip()))
            title, buf = line[3:].strip(), []
        elif title is not None:
            buf.append(line)
    if title is not None:
        out.append((title, "\n".join(buf).strip()))
    return [(t, b) for t, b in out if b or t.lower() == "archive"]


def _parse_entry(title: str, body: str) -> Entry:
    parts = [p.strip() for p in title.split("|")]
    e = Entry(header=title)
    if len(parts) >= 3:                                   # "<task_id> | <kind> | <date>"
        e.task_id, e.kind, e.date = parts[0], parts[1], parts[2]
    else:                                                 # "D-001: <summary>"
        e.summary = title.split(":", 1)[-1].strip()
    rest = []
    for line in body.splitlines():
        low = line.lower()
        if low.startswith("files:") or low.startswith("- files:"):
            e.files = [f.strip() for f in line.split(":", 1)[1].split(",") if f.strip()]
        elif low.startswith("summary:"):
            e.summary = line.split(":", 1)[1].strip()
        elif low.startswith("- task:"):
            e.task_id = line.split(":", 1)[1].strip()
        elif low.startswith("- date:"):
            e.date = line.split(":", 1)[1].strip()
        else:
            rest.append(line)
    e.body = "\n".join(rest).strip()
    return e


def _archive_entries(body: str) -> list[Entry]:
    """Archive lines: ``- <task_id> | <kind> | <date>: <summary> [files: a, b]``."""
    out = []
    for line in body.splitlines():
        m = re.match(r"- (.+?) \| (.+?) \| (.+?): (.*?)(?: \[files: (.*)\])?$", line.strip())
        if m:
            out.append(Entry(header="", task_id=m[1], kind=m[2], date=m[3], summary=m[4],
                             files=[f.strip() for f in (m[5] or "").split(",") if f.strip()], archived=True))
    return out


class ProjectContext:
    def __init__(self, workspace: str | os.PathLike[str]):
        self.root = Path(workspace)
        self.dir = self.root / DIR

    # ------------------------------------------------------------------ files
    def exists(self) -> bool:
        return self.dir.is_dir()

    def ensure(self) -> None:
        """Create ``.ai/`` and any missing template. Never overwrites, never follows a link out of the workspace."""
        self.dir.mkdir(exist_ok=True)
        if not self.dir.resolve().is_relative_to(self.root.resolve()):
            raise ValueError(f"{DIR} resolves outside the workspace")
        for name, text in TEMPLATES.items():
            p = self.dir / name
            if not p.exists():
                self._write(p, text)

    def _read(self, name: str) -> str:
        p = self.dir / name
        try:
            return p.read_text(encoding="utf-8") if p.is_file() else ""
        except OSError:
            return ""

    @staticmethod
    def _write(path: Path, text: str) -> None:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ------------------------------------------------------------------ parsing
    def decisions(self) -> list[Entry]:
        return [_parse_entry(t, b) for t, b in _sections(self._read(DECISIONS))]

    def handoff_entries(self) -> list[Entry]:
        out: list[Entry] = []
        for title, body in _sections(self._read(HANDOFF)):
            if title.lower() == "archive":
                out = _archive_entries(body) + out
            else:
                out.append(_parse_entry(title, body))
        return out

    # ------------------------------------------------------------------ writing
    def record(self, kind: str, task_id: str, summary: str, details: str = "", files: Iterable[str] = (),
               date: str = "") -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        summary = _one_line(summary, MAX_SUMMARY)
        if not summary:
            raise ValueError("summary is required")
        details = _clean(details, MAX_DETAILS)
        files = [_one_line(f, 200) for f in list(files)[:MAX_FILES] if str(f).strip()]
        task_id = _one_line(task_id, 160).replace("|", "/")
        with _lock:
            self.ensure()
            if kind == "decision":
                n = len(self.decisions()) + 1
                ref = f"D-{n:03d}"
                text = (f"\n## {ref}: {summary}\n- Date: {date}\n- Task: {task_id}\n"
                        f"- Files: {', '.join(files)}\n\n{details}\n")
                self._write(self.dir / DECISIONS, self._read(DECISIONS).rstrip("\n") + "\n" + text)
                return {"ref": ref, "file": f"{DIR}/{DECISIONS}", "compacted": 0}
            text = (f"\n## {task_id} | {kind} | {date}\nFiles: {', '.join(files)}\nSummary: {summary}\n\n"
                    f"{details}\n")
            self._write(self.dir / HANDOFF, self._read(HANDOFF).rstrip("\n") + "\n" + text)
            compacted = self._compact()
            return {"ref": f"{task_id}/{kind}", "file": f"{DIR}/{HANDOFF}", "compacted": compacted}

    def _compact(self) -> int:
        """Fold all but the newest KEEP_FULL handoff entries into one-line archive records. Decisions are untouched."""
        secs = _sections(self._read(HANDOFF))
        archive_body = next((b for t, b in secs if t.lower() == "archive"), "")
        live = [(t, b) for t, b in secs if t.lower() != "archive"]
        if len(live) <= COMPACT_AFTER_ENTRIES:
            return 0
        old, keep = live[:-KEEP_FULL], live[-KEEP_FULL:]
        lines = [archive_body] if archive_body else []
        for t, b in old:
            e = _parse_entry(t, b)
            files = f" [files: {', '.join(e.files)}]" if e.files else ""
            lines.append(f"- {e.task_id} | {e.kind} | {e.date}: {e.summary}{files}")
        text = TEMPLATES[HANDOFF].rsplit("## Archive", 1)[0] + "## Archive\n" + "\n".join(lines) + "\n"
        for t, b in keep:
            text += f"\n## {t}\n{b}\n"
        self._write(self.dir / HANDOFF, text)
        return len(old)

    def write_tasks(self, snapshot: dict[str, Any]) -> None:
        with _lock:
            self.ensure()
            self._write(self.dir / TASKS, json.dumps(snapshot, indent=2, sort_keys=True) + "\n")

    # ------------------------------------------------------------------ selection
    def select(self, task_id: str, objective: str, files: Iterable[str] = (), acceptance: Iterable[str] = (),
               budget: int = BUDGET) -> dict[str, Any]:
        """The context a worker needs for this task, and what was chosen. Empty when ``.ai/`` does not exist."""
        empty = {"text": "", "sections": [], "decisions": [], "findings": [], "chars": 0}
        if not self.exists():
            return empty
        files = list(files)
        kw = _keywords(objective, " ".join(acceptance), " ".join(files))
        parts: list[str] = []
        picked: dict[str, list[str]] = {"sections": [], "decisions": [], "findings": []}

        def score(e: Entry) -> int:
            s = 4 * _file_overlap(e.files, files) + len(kw & _keywords(e.summary, e.body))
            return s + (6 if task_id and e.task_id == task_id else 0)

        sec_text, room = [], budget * 3 // 8
        for title, body in _sections(self._read(PROJECT)):
            if title.lower() in ALWAYS_SECTIONS or len(kw & _keywords(title, body)) >= 2:
                chunk = f"{title}: {' '.join(_clean(body, 600).split())}"
                if len(chunk) > room:
                    chunk = chunk[: max(0, room - 3)] + "..."
                if room > 40:
                    sec_text.append(chunk)
                    picked["sections"].append(title)
                    room -= len(chunk)
        if sec_text:
            parts.append("Project:\n" + "\n".join(f"- {s}" for s in sec_text))

        dec = sorted(((score(e), i, e) for i, e in enumerate(self.decisions())), key=lambda x: (-x[0], -x[1]))
        dec_text, room = [], budget * 2 // 8
        for s, _, e in dec:
            if s < 2:
                break
            line = e.line()
            if len(line) > room:
                break
            dec_text.append(line)
            picked["decisions"].append(e.header.split(":", 1)[0])
            room -= len(line)
        if dec_text:
            parts.append("Decisions:\n" + "\n".join(dec_text))

        found = sorted(((score(e), i, e) for i, e in enumerate(self.handoff_entries())), key=lambda x: (-x[0], -x[1]))
        fnd_text, room, full_left = [], budget - sum(len(p) for p in parts) - 60, 2
        for s, _, e in found:
            if s < 2:
                break
            text = e.full() if full_left and not e.archived else e.line()   # older/archived: one line only
            if len(text) > room:
                text = e.line()
                if len(text) > room:
                    break
            full_left -= 1 if text != e.line() else 0
            fnd_text.append(text)
            picked["findings"].append(f"{e.task_id}/{e.kind}")
            room -= len(text)
        if fnd_text:
            parts.append("Previous verified findings:\n" + "\n".join(fnd_text))

        text = "\n\n".join(parts)
        return {"text": text, **picked, "chars": len(text)}


def task_snapshot(workspace: str, analysis: list[dict[str, Any]], plans: list[dict[str, Any]],
                  generated_at: str) -> dict[str, Any]:
    """TASKS.json: a read-only projection of the orchestrator's task state for one workspace."""
    tasks = [{
        "task_id": s["task_id"], "kind": "analysis", "objective": s.get("objective_ref", {}).get("summary"),
        "status": s.get("final_status") or "IN_PROGRESS", "stage": s.get("current_stage"),
        "acceptance_criteria": s.get("acceptance_criteria", []), "relevant_files": s.get("artifact_refs", []),
        "attempts": [{k: a.get(k) for k in ("provider", "model", "status", "failure_kind")}
                     for a in s.get("attempts", [])],
        "pending": s.get("pending_actions", []), "updated_at": s.get("updated_at"),
    } for s in analysis]
    return {"schema": 1, "workspace": workspace, "generated_at": generated_at,
            "source": "generated from the orchestrator's task state; edits here are overwritten",
            "tasks": tasks, "plans": plans}
