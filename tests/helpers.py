"""Shared test helpers: temp configs wired to the fake provider CLI."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from orchestrator.config import load_config
from orchestrator.providers import get_adapter

FAKES = Path(__file__).resolve().parent / "fakes"
FAKE_CLI = str(FAKES / "fake_cli.py")
FLAVOR = {"claude_code": "claude", "cursor": "cursor", "antigravity": "agy"}
FAKE_MODELS = {
    "claude_code": ["sonnet"],
    "cursor": ["auto", "composer-2.5"],
    "antigravity": ["model-a-low", "model-a-high"],
}


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="orch-test-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_config(self, provider: str, scenario: str = "success", record: str | None = None,
                    provider_extra: dict | None = None, execution: dict | None = None):
        providers = {}
        for name in FLAVOR:
            providers[name] = {
                "command_override": ["{python}", FAKE_CLI, FLAVOR[name], scenario if name == provider else "success",
                                     record or "-"],
                "verified_models": FAKE_MODELS[name],
                "timeout_seconds": 20,
                "discovery_timeout_seconds": 20,
            }
        providers["cursor"]["bedrock_check_timeout_seconds"] = 3
        if provider_extra:
            providers[provider].update(provider_extra)
        raw = {
            "logging": {"path": str(self.tmp / "logs" / "usage.jsonl")},
            "workspace": {"root": str(self.tmp / "ws")},
            "providers": providers,
        }
        if execution:
            raw["execution"] = execution
        path = self.tmp / "config.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return load_config(path)

    def adapter(self, provider: str, scenario: str = "success", **kw):
        return get_adapter(provider, self.make_config(provider, scenario, **kw))

    def workspace(self) -> Path:
        from orchestrator.workspace import MARKER

        ws = Path(tempfile.mkdtemp(dir=self.tmp, prefix="ws-"))
        (ws / MARKER).write_text("test", encoding="utf-8")
        (ws / "sample.txt").write_text("The verification word is ORCH-TEST1234\n", encoding="utf-8")
        return ws

    def read_log(self) -> list[dict]:
        path = self.tmp / "logs" / "usage.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


PYTHON = sys.executable
