"""Append-only JSONL usage/execution log.

Records metadata only: never prompts, source code, provider output or credentials.
Unreported metrics are written as the string ``"unknown"``; nothing is estimated.
"""

from __future__ import annotations

import json
import threading
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .redaction import redact_obj

UNKNOWN = "unknown"
LOG_FIELDS = (
    "timestamp", "task_id", "provider", "requested_model", "actual_model", "mode", "status",
    "error_category", "exit_code", "duration_s", "input_tokens", "output_tokens", "prompt_chars",
    "output_bytes", "output_truncated", "kind",
    # Phase 4C: logical task vs attempt telemetry (metadata only; never prompts or output)
    "logical_task_id", "attempt_id", "attempt_number", "requested_effort", "quota_groups",
    "quota_snapshot_refs", "failure_kind", "fallback_reason",
)
_lock = threading.Lock()


def _norm(value: Any) -> Any:
    return UNKNOWN if value is None else value


class UsageLog:
    def __init__(self, path: Path):
        self.path = Path(path)

    def record(self, entry: dict[str, Any]) -> dict[str, Any]:
        row = {key: _norm(entry.get(key)) for key in LOG_FIELDS}
        if row["timestamp"] == UNKNOWN:
            row["timestamp"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        row = redact_obj(row)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(row, ensure_ascii=False, sort_keys=True)
        with _lock, open(self.path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return row

    def read(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows = []
        with open(self.path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    rows.append({"status": "corrupt_log_line"})
        return rows

    def summary(self) -> dict[str, Any]:
        rows = self.read()
        per: dict[str, dict[str, Any]] = defaultdict(lambda: {
            "tasks": 0, "by_status": defaultdict(int), "by_error_category": defaultdict(int),
            "input_tokens_reported": 0, "output_tokens_reported": 0,
            "tasks_with_unknown_tokens": 0, "total_duration_s": 0.0,
        })
        for row in rows:
            p = per[row.get("provider", UNKNOWN)]
            p["tasks"] += 1
            p["by_status"][row.get("status", UNKNOWN)] += 1
            p["by_error_category"][row.get("error_category", UNKNOWN)] += 1
            it, ot = row.get("input_tokens"), row.get("output_tokens")
            if isinstance(it, int) and isinstance(ot, int):
                p["input_tokens_reported"] += it
                p["output_tokens_reported"] += ot
            else:
                p["tasks_with_unknown_tokens"] += 1
            if isinstance(row.get("duration_s"), (int, float)):
                p["total_duration_s"] = round(p["total_duration_s"] + row["duration_s"], 3)
        return {
            "log_path": str(self.path),
            "entries": len(rows),
            "providers": {k: {kk: dict(vv) if isinstance(vv, defaultdict) else vv for kk, vv in v.items()}
                          for k, v in per.items()},
            "note": "token totals include only tasks where the provider reported counts; costs are never estimated",
        }
