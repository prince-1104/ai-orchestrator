"""Provider adapter registry."""

from __future__ import annotations

from ..config import Config
from .antigravity import AntigravityAdapter
from .base import ProviderAdapter, TaskRequest, TaskResult
from .claude_code import ClaudeCodeAdapter
from .cursor import CursorAdapter

ADAPTERS: dict[str, type[ProviderAdapter]] = {
    "claude_code": ClaudeCodeAdapter,
    "cursor": CursorAdapter,
    "antigravity": AntigravityAdapter,
}


def get_adapter(name: str, config: Config, **kwargs) -> ProviderAdapter:
    try:
        cls = ADAPTERS[name]
    except KeyError:
        raise KeyError(f"unknown provider {name!r}; choose from {sorted(ADAPTERS)}") from None
    return cls(config, **kwargs)


__all__ = ["ADAPTERS", "get_adapter", "ProviderAdapter", "TaskRequest", "TaskResult"]
