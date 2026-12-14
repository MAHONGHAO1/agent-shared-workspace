#!/usr/bin/env python3
"""Generate a machine-local shared-workspace skill copy with pinned workspace root."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "agent_shared_workspace" / "cli.py"
SKILL_SOURCE = ROOT / "skills" / "shared-workspace" / "SKILL.md"
PORTABLE_DEFAULT = "DEFAULT_WORKSPACE_ROOT: Path | None = None"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync portable CLI & SKILL.md into <workspace>/.agents/skills/shared-workspace with pinned DEFAULT_WORKSPACE_ROOT."
    )
    parser.add_argument(
        "--workspace",
        default=os.environ.get("AGENT_WORKSPACE_ROOT", "").strip() or None,
        help="Target workspace root path (defaults to AGENT_WORKSPACE_ROOT).",
    )
    args = parser.parse_args(argv)
    if not args.workspace:
        parser.error("Provide --workspace <path> or set AGENT_WORKSPACE_ROOT.")

    workspace = Path(args.workspace).expanduser().resolve()
    target = workspace / ".agents" / "skills" / "shared-workspace" / "scripts" / "workspace_tool.py"
    skill_target = workspace / ".agents" / "skills" / "shared-workspace" / "SKILL.md"

    source_text = SOURCE.read_text(encoding="utf-8")
    if source_text.count(PORTABLE_DEFAULT) != 1:
        raise SystemExit("Portable DEFAULT_WORKSPACE_ROOT marker drifted; refusing to generate local copy.")

    local_default = f"DEFAULT_WORKSPACE_ROOT: Path | None = Path({str(workspace)!r})"
    local_text = source_text.replace(PORTABLE_DEFAULT, local_default, 1)
    _atomic_write(target, local_text.encode("utf-8"))
    _atomic_write(skill_target, SKILL_SOURCE.read_bytes())

    expected = hashlib.sha256(local_text.encode("utf-8")).hexdigest()
    actual = hashlib.sha256(target.read_bytes()).hexdigest()
    if expected != actual:
        raise SystemExit("Generated local script hash mismatch.")
    print(f"Generated {target}")
    print(f"SHA-256 {actual}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
