"""Operator-controlled authorization for live analysis execution.

Authorization lives in operator state (``mcp_workspaces`` / ``mcp_sessions``), written only by the
``mcp-auth`` CLI. MCP tools can *read* it to decide whether a request is permitted; none can create,
extend or widen it, and nothing a caller supplies (task text, provider hints, request ids) is ever
treated as authorization. A session binds: workspace, permitted providers, optional task-id scope,
execution mode (analysis only), a maximum number of provider attempts and an expiry.
"""

from __future__ import annotations

from typing import Any

from ..clock import Clock, parse_ts
from .settings import McpSettings
from .store import McpStore
from .workspace import WorkspaceError, authorize_workspace, canonicalize, is_within

LIVE_PROVIDERS = ("cursor", "antigravity")   # claude_code headless execution stays disabled


class AuthorizationDenied(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


class Authorizer:
    def __init__(self, store: McpStore, clock: Clock):
        self.store, self.clock = store, clock

    def authorize_workspace(self, raw: str):
        """Canonical workspace inside the operator allowlist, or WorkspaceError (fail closed)."""
        return authorize_workspace(raw, self.store.workspaces())

    def _session_problem(self, s: dict[str, Any], workspace: str, task_id: str) -> str | None:
        if s["revoked_at"]:
            return "session_revoked"
        if parse_ts(s["expires_at"]) <= self.clock.now():
            return "session_expired"
        try:
            root = canonicalize(s["workspace"])
        except WorkspaceError:
            return "session_workspace_mismatch"
        if not is_within(workspace, root):
            return "session_workspace_mismatch"
        if s["mode"] != "analysis":
            return "session_mode_mismatch"
        if s["task_ids"] is not None and not any(           # "<plan>.*" covers that plan's subtasks
                task_id == t or (t.endswith(".*") and task_id.startswith(t[:-1])) for t in s["task_ids"]):
            return "task_not_in_session_scope"
        if s["attempts_used"] >= s["max_attempts"]:
            return "session_attempts_exhausted"
        return None

    def sessions_for(self, workspace: str, task_id: str) -> tuple[list[dict[str, Any]], str | None]:
        """(usable sessions, most relevant denial code when there are none)."""
        usable, problems = [], []
        for s in self.store.sessions():
            problem = self._session_problem(s, workspace, task_id)
            if problem is None:
                usable.append(s)
            elif problem != "session_workspace_mismatch":      # a session for another workspace says nothing here
                problems.append(problem)
        usable.sort(key=lambda s: (s["max_attempts"] - s["attempts_used"], s["expires_at"]), reverse=True)
        if usable:
            return usable, None
        for code in ("session_attempts_exhausted", "task_not_in_session_scope", "session_expired", "session_revoked",
                     "session_mode_mismatch"):
            if code in problems:
                return [], code
        return [], "no_execution_session"

    def require_live(self, workspace: str, task_id: str) -> dict[str, Any]:
        usable, reason = self.sessions_for(workspace, task_id)
        if not usable:
            raise AuthorizationDenied(reason or "no_execution_session", _DETAIL.get(reason or "", "not authorized"))
        return usable[0]


_DETAIL = {
    "no_execution_session": "no operator-authorized execution session covers this workspace; live execution is "
                            "refused. The operator can grant one with `python -m orchestrator mcp-auth grant`.",
    "session_expired": "the operator's execution session has expired",
    "session_revoked": "the operator revoked the execution session",
    "session_workspace_mismatch": "no execution session covers this workspace",
    "task_not_in_session_scope": "the execution session is scoped to other task ids",
    "session_attempts_exhausted": "the execution session has no provider attempts left",
    "session_mode_mismatch": "the execution session does not permit analysis execution",
}


def grant_session(store: McpStore, settings: McpSettings, *, workspace: str, providers: list[str],
                  task_ids: list[str] | None, minutes: float | None, max_attempts: int,
                  note: str | None = None) -> dict[str, Any]:
    """Operator-side only (called by the CLI after an interactive confirmation)."""
    canonical = canonicalize(workspace)
    if not any(is_within(canonical, canonicalize(w)) for w in store.workspaces() if _ok(w)):
        raise AuthorizationDenied("workspace_not_authorized", "allowlist the workspace first (mcp-auth allow-workspace)")
    bad = [p for p in providers if p not in LIVE_PROVIDERS]
    if not providers or bad:
        raise AuthorizationDenied("provider_not_permitted",
                                  f"providers must be a non-empty subset of {list(LIVE_PROVIDERS)}; got {providers}")
    minutes = settings.auth("default_session_minutes") if minutes is None else minutes
    if not 0 < minutes <= settings.auth("max_session_minutes"):
        raise AuthorizationDenied("session_too_long",
                                  f"minutes must be in (0, {settings.auth('max_session_minutes')}]")
    if not 1 <= max_attempts <= settings.auth("max_session_attempts"):
        raise AuthorizationDenied("too_many_attempts",
                                  f"max attempts must be 1..{settings.auth('max_session_attempts')}")
    return store.create_session(workspace=canonical, providers=providers, task_ids=task_ids,
                                max_attempts=max_attempts, minutes=minutes, note=note)


def _ok(path: str) -> bool:
    try:
        canonicalize(path)
        return True
    except WorkspaceError:
        return False
