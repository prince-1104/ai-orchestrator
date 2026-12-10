"""OPERATOR script: merge config/claude-permissions.proposed.json into the user's Claude Code settings.

Dry run unless --apply. Backs the file up first, unions allow/deny (existing rules are never removed), sets
defaultMode=auto and disableBypassPermissionsMode=disable, and drops skipDangerousModePermissionPrompt.
"""

from __future__ import annotations

import argparse
import json
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROPOSED = ROOT / "config" / "claude-permissions.proposed.json"


def merge(current: dict, proposed: dict, keep_skip: bool = False) -> dict:
    out = {k: v for k, v in current.items() if keep_skip or k != "skipDangerousModePermissionPrompt"}
    perms = dict(out.get("permissions") or {})
    for key, value in proposed["permissions"].items():
        perms[key] = list(dict.fromkeys([*perms.get(key, []), *value])) if isinstance(value, list) else value
    out["permissions"] = perms
    return out


def load(path: Path) -> tuple[dict, int]:
    """Parse the settings file. Several concatenated JSON objects (a paste appended to the file) make it invalid for
    Claude Code; they are combined here, lists unioned, and the count is returned so the operator is told."""
    text = path.read_text(encoding="utf-8-sig").strip() if path.is_file() else ""
    decoder, merged, count = json.JSONDecoder(), {}, 0
    while text:
        doc, end = decoder.raw_decode(text)
        perms = doc.pop("permissions", None)
        merged.update(doc)
        if perms:
            merged = merge(merged, {"permissions": perms}, keep_skip=True)
        text, count = text[end:].strip(), count + 1
    return merged, count


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--settings", type=Path, default=Path.home() / ".claude" / "settings.json")
    args = ap.parse_args(argv)
    current, documents = load(args.settings)
    if documents > 1:
        print(f"WARNING: {args.settings} is not valid JSON ({documents} concatenated objects). --apply rewrites it "
              "as one object.")
    new = merge(current, json.loads(PROPOSED.read_text(encoding="utf-8")))
    p = new["permissions"]
    print(f"{args.settings}: defaultMode={p['defaultMode']}, bypass={p['disableBypassPermissionsMode']}, "
          f"allow={len(p['allow'])}, deny={len(p['deny'])}, ask={p.get('ask', [])}")
    if not args.apply:
        print("Dry run: nothing changed. Re-run with --apply.")
        return 0
    args.settings.parent.mkdir(parents=True, exist_ok=True)
    if args.settings.is_file():
        backup = args.settings.with_name(f"{args.settings.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        shutil.copy2(args.settings, backup)
        print(f"Backup: {backup}")
    args.settings.write_text(json.dumps(new, indent=2) + "\n", encoding="utf-8")
    print("Applied. Restart Claude Code and check /permissions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
