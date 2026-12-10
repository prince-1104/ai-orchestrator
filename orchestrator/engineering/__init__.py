"""Phase 4E: controlled multi-agent software-engineering execution.

Reuses the Phase 4A-4D harness (adapters, router, quota manager, circuit breakers, budgets, MCP store).
This package adds: task lifecycle + DAG scheduling, Git worktree isolation, write authorization,
process-tree lifecycle, boundary enforcement, deterministic verification and integration proposals.

Nothing here is an operating-system sandbox. Worktrees isolate *Git state*; a provider process still runs
with the operator's OS permissions. See docs/MULTI_AGENT_EXECUTION.md.
"""

ENGINEERING_VERSION = "4e.1"
