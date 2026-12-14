#!/usr/bin/env python3
"""Keep the standalone CLI and skill copies in sync with canonical sources.

The skill and DeepSeek Harness packages ship a standalone ``workspace_tool.py``
(and ``SKILL.md``) so they can run without installing the Python package. Those
copies must stay identical to ``src/agent_shared_workspace/cli.py`` and
``skills/shared-workspace/SKILL.md``; this script is the single writer and
``--check`` is the CI guard.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "agent_shared_workspace" / "cli.py"
TARGETS = [
    ROOT / "src" / "workspace_tool.py",
    ROOT / "skills" / "shared-workspace" / "scripts" / "workspace_tool.py",
    ROOT
    / "integrations"
    / "deepseek-harness"
    / "skills"
    / "shared-workspace"
    / "scripts"
    / "workspace_tool.py",
]

SKILL_SOURCE = ROOT / "skills" / "shared-workspace" / "SKILL.md"
SKILL_TARGETS = [
    ROOT / "examples" / "SKILL.md",
    ROOT
    / "integrations"
    / "deepseek-harness"
    / "skills"
    / "shared-workspace"
    / "SKILL.md",
]

SYNC_GROUPS: list[tuple[Path, list[Path]]] = [
    (SOURCE, TARGETS),
    (SKILL_SOURCE, SKILL_TARGETS),
]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(check: bool = False) -> int:
    if check:
        drift: list[tuple[Path, Path]] = []
        for src, targets in SYNC_GROUPS:
            src_digest = _digest(src)
            for target in targets:
                if not target.exists() or _digest(target) != src_digest:
                    drift.append((src, target))
        if drift:
            print("Bundled copies are out of sync:")
            for src, target in drift:
                print(f"  {target.relative_to(ROOT)} (expected match with {src.relative_to(ROOT)})")
            print("Run: python scripts/sync_cli.py")
            return 1
        print("CLI and skill copies are in sync.")
        return 0

    total = 0
    for src, targets in SYNC_GROUPS:
        payload = src.read_bytes()
        for target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            total += 1
    print(f"Synced {total} bundled copies (CLI + SKILL.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(check="--check" in sys.argv[1:]))
