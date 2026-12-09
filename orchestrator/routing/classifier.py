"""Keyword-based task classifier: a low-confidence *suggestion* mechanism only.

Semantic classification is the master orchestrator's job. This module exists so a
human or script can get a starting point without invoking any model. Its output is
always marked ``authoritative: false``, ``confidence: "low"`` (or ``"none"``), and a
draft task built from it carries ``classification_source: "keyword_suggestion"``,
which the router refuses to treat as final for anything above low-risk simple work.

Keyword matching errs towards *higher* risk: a single risky keyword raises the
suggested risk, because under-classifying risk is the dangerous failure mode.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from .schema import COMPLEXITIES, RISK_LEVELS, TASK_TYPES, rank

# Order matters for tie-breaking: earlier entries win on equal scores.
TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "security_review": ("security", "vulnerability", "vulnerabilities", "cve", "xss", "csrf", "sql injection",
                        "threat model", "pentest", "auth bypass", "privilege escalation", "owasp"),
    "architecture": ("architecture", "system design", "design the", "scalability", "microservice",
                     "microservices", "re-architect", "rearchitect", "high-level design"),
    "debugging": ("debug", "bug", "fix", "error", "exception", "crash", "traceback", "stack trace", "failing",
                  "regression"),
    "testing": ("test", "tests", "unit test", "integration test", "coverage", "pytest", "unittest", "jest"),
    "refactoring": ("refactor", "clean up", "cleanup", "restructure", "extract method", "deduplicate", "rename"),
    "code_review": ("review", "pull request", "code review", "diff"),
    "frontend": ("frontend", "front-end", "ui", "css", "react", "component", "html", "layout", "tailwind", "vue",
                 "svelte", "accessibility"),
    "backend": ("backend", "back-end", "api", "endpoint", "server", "database", "query", "service", "handler",
                "middleware", "table", "schema", "sql"),
    "documentation": ("document", "documentation", "readme", "docstring", "docs", "changelog", "comment"),
    "shell_operation": ("run the command", "execute the command", "shell", "git status", "git log", "npm run",
                        "pip install", "ls ", "dir "),
    "exploration": ("find", "search", "where is", "locate", "explore", "list", "look up", "understand",
                    "explain", "read"),
}

TRIVIAL_PATTERNS = (
    r"^\s*(read|open|show|cat|print) (the )?(file )?\S+\.\w+\s*$",
    r"^\s*list (the )?(files|directory|folder|contents)",
    r"^\s*(search|grep|find) (for )?(the )?(symbol|function|class|definition|usages?|references?)\b",
    r"^\s*run `[^`]+`\s*$",
    r"^\s*(git status|git log)\s*$",
)
COMPLEX_KEYWORDS = ("entire", "whole codebase", "across", "redesign", "architecture", "migrate", "migration",
                    "multiple services", "end-to-end", "concurrency", "distributed", "performance")
SIMPLE_KEYWORDS = ("typo", "small", "single", "one-line", "rename", "minor", "quick")

SENSITIVE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "production_infrastructure": ("production", "prod ", "deploy", "kubernetes", "terraform", "infrastructure",
                                  "dns", "load balancer"),
    "destructive_operation": ("delete", "drop", "drop table", "drop database", "rm -rf", "truncate",
                              "force push", "wipe", "purge", "destroy", "overwrite"),
    "database_migration": ("migration", "migrate the database", "schema change", "alter table"),
    "security_sensitive_change": ("authentication", "authorization", "permissions", "encryption", "crypto",
                                  "access control", "oauth", "session handling"),
    "credential_handling": ("credential", "secret", "api key", "password", "private key", "token rotation"),
}


def _contains(text: str, keyword: str) -> bool:
    kw = keyword.strip()
    pattern = r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])"
    return re.search(pattern, text) is not None


def classify(objective: str, workspace: str | None = None, task_id: str | None = None) -> dict[str, Any]:
    if not isinstance(objective, str) or not objective.strip():
        raise ValueError("objective must be a non-empty string")
    text = objective.lower()
    matches: dict[str, list[str]] = {}
    for ttype, kws in TYPE_KEYWORDS.items():
        found = [k.strip() for k in kws if _contains(text, k)]
        if found:
            matches[ttype] = found
    if matches:
        order = list(TYPE_KEYWORDS)
        task_type = sorted(matches, key=lambda t: (-len(matches[t]), order.index(t)))[0]
        confidence = "low"
    else:
        task_type, confidence = "exploration", "none"

    sensitive = sorted(op for op, kws in SENSITIVE_KEYWORDS.items() if any(_contains(text, k) for k in kws))

    if any(re.search(p, text) for p in TRIVIAL_PATTERNS) and not sensitive:
        complexity = "trivial"
    elif any(_contains(text, k) for k in COMPLEX_KEYWORDS) or task_type == "architecture":
        complexity = "complex"
    elif any(_contains(text, k) for k in SIMPLE_KEYWORDS):
        complexity = "simple"
    else:
        complexity = "moderate"  # unknown → assume more work, not less

    risk = "low" if complexity in ("trivial", "simple") else "medium"
    if task_type in ("security_review", "architecture"):
        risk = "high"
    if sensitive:
        risk = "critical" if {"destructive_operation", "production_infrastructure",
                              "credential_handling"} & set(sensitive) else "high"
    if rank(RISK_LEVELS, risk) >= rank(RISK_LEVELS, "high") and rank(COMPLEXITIES, complexity) < rank(COMPLEXITIES, "moderate"):
        complexity = "moderate"

    needs_confirmation = (risk in ("high", "critical") or bool(sensitive)
                          or task_type in ("security_review", "architecture") or confidence == "none")
    suggestion = {"task_type": task_type, "complexity": complexity, "risk_level": risk,
                  "sensitive_operations": sensitive}
    draft_id = task_id or "task-kw-" + hashlib.sha256(objective.encode("utf-8")).hexdigest()[:12]
    return {
        "authoritative": False,
        "confidence": confidence,
        "method": "keyword matching (no model invoked)",
        "suggestion": suggestion,
        "matched_keywords": matches,
        "requires_orchestrator_confirmation": needs_confirmation,
        "notes": [
            "This is a low-confidence suggestion. The master orchestrator is responsible for semantic "
            "classification; set classification_source to 'orchestrator' only after it has confirmed the fields.",
            "The router will not delegate a keyword-classified task above low-risk simple work without "
            "explicit approval.",
        ],
        "draft_task": {
            "task_id": draft_id,
            "objective": objective,
            **{k: v for k, v in suggestion.items()},
            "required_capabilities": [],
            "recommended_effort": None,
            "execution_mode": "analysis",
            "relevant_files": [],
            "acceptance_criteria": [],
            "workspace": workspace or ".",
            "classification_source": "keyword_suggestion",
        },
        "supported_values": {"task_type": list(TASK_TYPES), "complexity": list(COMPLEXITIES),
                             "risk_level": list(RISK_LEVELS)},
    }
