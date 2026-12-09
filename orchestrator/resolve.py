"""Windows-compatible executable resolution.

On Windows, npm-style ``.cmd`` shims run through ``cmd.exe``, whose argument parsing
cannot be made injection-safe for arbitrary text (the "BatBadBut" class of bugs).
We therefore *unwrap* known shims to the real native executable (or ``node.exe`` +
script) so prompts never pass through ``cmd.exe``. If a shim cannot be unwrapped the
result is marked ``via_shell=True`` and the execution engine applies a strict
argument character allowlist instead.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ExecutableNotFoundError

IS_WINDOWS = os.name == "nt"
SHELL_SUFFIXES = (".cmd", ".bat")


@dataclass
class ResolvedCommand:
    argv_prefix: list[str]
    shim_path: str | None
    target_path: str
    kind: str  # "native" | "node" | "shell-shim" | "override"
    env: dict[str, str] = field(default_factory=dict)

    @property
    def via_shell(self) -> bool:
        return self.kind == "shell-shim"

    def describe(self) -> dict[str, object]:
        return {"shim": self.shim_path, "target": self.target_path, "kind": self.kind}


_NPM_EXE_RE = re.compile(r'"%dp0%\\([^"]+?\.exe)"', re.IGNORECASE)
_NPM_JS_RE = re.compile(r'"%dp0%\\([^"]+?\.(?:c|m)?js)"', re.IGNORECASE)
_CURSOR_VERSION_RE = re.compile(r"^\d{4}\.\d{1,2}\.\d{1,2}(-\d{2}-\d{2}-\d{2})?-[a-f0-9]+$")


def _which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    if IS_WINDOWS and not os.path.splitext(name)[1]:
        for ext in (".exe", ".cmd", ".bat"):
            found = shutil.which(name + ext)
            if found:
                return found
    return None


def _cursor_version_key(name: str) -> tuple[int, ...]:
    date_part = name.split("-")[0]
    parts = [int(p) for p in date_part.split(".")]
    rest = name.split("-")[1:-1]  # optional HH-MM-SS
    return tuple(parts + [int(p) for p in rest if p.isdigit()])


def _unwrap_cursor_shim(shim: Path) -> ResolvedCommand | None:
    """Mirror cursor-agent.ps1: run versions/<latest>/node.exe versions/<latest>/index.js."""
    base = shim.parent
    if (base / "node.exe").is_file() and (base / "index.js").is_file():
        vdir = base
    else:
        versions = base / "versions"
        if not versions.is_dir():
            return None
        candidates = [d for d in versions.iterdir() if d.is_dir() and _CURSOR_VERSION_RE.match(d.name)]
        if not candidates:
            return None
        vdir = max(candidates, key=lambda d: _cursor_version_key(d.name))
    node, script = vdir / "node.exe", vdir / "index.js"
    if not (node.is_file() and script.is_file()):
        return None
    env = {"CURSOR_INVOKED_AS": shim.stem + shim.suffix.lower()}
    if not os.environ.get("NODE_COMPILE_CACHE") and os.environ.get("LOCALAPPDATA"):
        env["NODE_COMPILE_CACHE"] = str(Path(os.environ["LOCALAPPDATA"]) / "cursor-compile-cache")
    return ResolvedCommand([str(node), str(script)], str(shim), str(script), "node", env)


def _unwrap_npm_shim(shim: Path) -> ResolvedCommand | None:
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _NPM_EXE_RE.search(text)
    if m:
        exe = (shim.parent / m.group(1)).resolve()
        if exe.is_file():
            return ResolvedCommand([str(exe)], str(shim), str(exe), "native")
    m = _NPM_JS_RE.search(text)
    if m:
        script = (shim.parent / m.group(1)).resolve()
        node = shim.parent / "node.exe"
        node_path = str(node) if node.is_file() else _which("node")
        if script.is_file() and node_path:
            return ResolvedCommand([node_path, str(script)], str(shim), str(script), "node")
    return None


def resolve_executable(name: str, provider: str | None = None) -> ResolvedCommand:
    """Resolve ``name`` on PATH to a command that does not need ``cmd.exe`` where possible."""
    if os.sep in name or (os.altsep and os.altsep in name):
        path = name if os.path.isfile(name) else None
    else:
        path = _which(name)
    if not path:
        raise ExecutableNotFoundError(f"executable {name!r} not found on PATH")
    p = Path(path)
    if not IS_WINDOWS or p.suffix.lower() not in SHELL_SUFFIXES:
        return ResolvedCommand([str(p)], None, str(p), "native")

    resolved = None
    if provider == "cursor":
        resolved = _unwrap_cursor_shim(p)
    if resolved is None:
        resolved = _unwrap_npm_shim(p)
    if resolved is not None:
        return resolved
    return ResolvedCommand([str(p)], str(p), str(p), "shell-shim")


def override_command(argv: list[str]) -> ResolvedCommand:
    """Used by tests: run a fixed argv prefix (e.g. a fake provider script)."""
    if not argv or not all(isinstance(a, str) for a in argv):
        raise ValueError("command_override must be a non-empty list of strings")
    first = sys.executable if argv[0] == "{python}" else argv[0]
    return ResolvedCommand([first] + list(argv[1:]), None, first, "override")
