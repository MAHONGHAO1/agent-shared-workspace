---
name: shared-workspace
description: >-
  Shared plain-text memory hub for multiple coding agents (Codex, Claude Code,
  DeepSeek Harness, Antigravity). Use to initialize a workspace, search/add/update
  tagged pitfalls and reusable lessons (EXP), create SOP-compliant projects,
  record structured multi-agent handoffs, guard uncommitted changes, and commit
  safely to Git with cross-process file locking.
---

# Shared Workspace Skill

Keep a single plain-text Markdown memory across all coding agents, guarded by a zero-dependency CLI with cross-process file locking (`.workspace.lock`).

## Tool Location

This skill ships with a self-contained Python stdlib CLI right next to this file:

```bash
python <this-skill-dir>/scripts/workspace_tool.py <command>
```

If installed via PyPI / `uvx`, you can also invoke `agent-workspace <command>` directly (or attach the MCP server via `uvx agent-shared-workspace`).

Workspace root resolution: `AGENT_WORKSPACE_ROOT` environment variable, otherwise the current working directory. Machine-generated local copies may also pin `DEFAULT_WORKSPACE_ROOT`; portable distributions keep it as `None`.

## When to Use Each Command

| Trigger | Command |
| --- | --- |
| First time setting up a workspace | `init --lang zh` (or `init --lang en` for English filenames) |
| Before debugging, adding a library, or changing config | `exp search "keyword"` / `exp recommend --project 001` / `exp get EXP-001` |
| Staging an unconfirmed candidate lesson (two-stage governance) | `inbox add --title "..." --source "<agent>" --tag "t1,t2" --phenomenon "..." --cause "..." --solution "..."` |
| Reviewing staged inbox candidates (`promote`, `dismiss`, or `archive`) | `inbox list --status pending` (or `--status dismissed`), `inbox promote INBOX-001 INBOX-002 --tag "t1,t2"`, `inbox dismiss INBOX-003 --reason "..."`, or `inbox archive` |
| Read-only project disk, cache & duplicate large-file audit | `project audit` (overview) or `project audit <id>` |
| Cold-start context packet for Agents (privacy-safe) | `brief [--project 001] [--budget 3000] [--json]` |
| Human-readable workspace overview & topic pitfall map | `digest [--write] [--days 7]` |
| Workspace health check (config, EXP consistency, tags, bloat, index sync, Git) | `doctor` (or `doctor --strict`) |
| Preview or write client MCP/rule/hook configs | `setup --client all` (preview) or `setup --client claude --hooks --write` |
| Install or inspect local Git pre-commit red-line guard | `hook install`, `hook status`, `hook uninstall`, or `check-staged` |
| After verifying a confirmed fix or reusable pattern directly | `exp add --title "..." --tag "t1,t2" --phenomenon "..." --cause "..." --solution "..." --criteria "..."` |
| New evidence on an existing pitfall (never duplicate) | `exp update EXP-001 --note "..." --agent "<name>"` |
| Starting a new project | `project new "<name>" --owner "<agent>"` (never mkdir manually) |
| Finishing a phase or handing off to another agent | `handoff <id> --agent "<name>" --status "..." --done "..." --evidence "..." --todo "..."` |
| Migrating a legacy append-only handoff to current-block + archive | `handoff migrate <id>` |
| Before ending the session | `guard` (or `guard --warn-only`) to check dirty files, then `commit -m "..."` |

## Operating Rules

1. Always read/write shared memory through `workspace_tool.py` so cross-process locking (`msvcrt`/`fcntl`) prevents concurrent Markdown corruption and ID collisions.
2. Prefer `inbox add` for unconfirmed findings and `inbox promote` (supports multi-ID condensation, `--tag` override, and `--merge-into EXP-XXX`) after review; use `inbox archive` to keep the inbox lean; prefer `exp update` over creating duplicate entries for the same root cause.
3. Supports both compact (`Project_XXX_`) and configurable five-folder (`ProjectXXX_`) layouts, plus `governance.tag_policy` (`normalize` or `ascii-lower`) via `workspace.config.json`.
4. For project-specific troubleshooting details, pass `--sink <project-id>` to keep the global index compact.
5. `project audit` is strictly read-only — it never deletes caches or duplicates automatically.
6. Supports dual-mode `handoff` (`project.handoff_mode`: `auto` | `compact` | `append`); migrated files (`<!-- CURRENT:START -->`) and `compact` workspaces keep only the latest block in `当前状态与交接.md` and archive full history under `交接归档/`.
7. Never leave uncommitted changes at task exit — run `guard` and `commit -m "..."`.
8. Never record secrets, tokens, passwords, or personal credentials in workspace docs.

## Quick Command Reference

```bash
export AGENT_WORKSPACE_ROOT=/path/to/workspace
python scripts/workspace_tool.py init --lang en
python scripts/workspace_tool.py brief --project 001 --budget 3000
python scripts/workspace_tool.py digest --write
python scripts/workspace_tool.py status --guard --json
python scripts/workspace_tool.py exp search "docker" --tag linux
python scripts/workspace_tool.py exp search --list-tags
python scripts/workspace_tool.py exp recommend --project 001 --top 5
python scripts/workspace_tool.py exp get EXP-001
python scripts/workspace_tool.py exp add --title "Non-root bind mount EACCES" --tag "docker,linux" --phenomenon "..." --cause "..." --solution "..." --criteria "..." --agent "claude-code"
python scripts/workspace_tool.py exp update EXP-001 --note "Verified on Ubuntu 24.04" --agent "codex"
python scripts/workspace_tool.py inbox add --title "Candidate pitfall" --source "antigravity" --tag "windows" --solution "..."
python scripts/workspace_tool.py inbox list --status pending
python scripts/workspace_tool.py inbox promote INBOX-001 --agent "user"
python scripts/workspace_tool.py inbox promote INBOX-002 INBOX-003 --tag "remotion,tts" --sink 001 --agent "user"
python scripts/workspace_tool.py inbox dismiss INBOX-004 --reason "one-off"
python scripts/workspace_tool.py inbox archive --dry-run
python scripts/workspace_tool.py doctor
python scripts/workspace_tool.py project new "ApiGateway" --owner "codex"
python scripts/workspace_tool.py project audit 001
python scripts/workspace_tool.py setup --client claude --hooks
python scripts/workspace_tool.py hook install
python scripts/workspace_tool.py handoff 001 --agent "codex" --status "Rate limiter verified" --done "12 tests passing" --evidence "tests/test_rl.py" --todo "Canary deploy"
python scripts/workspace_tool.py handoff migrate 001
python scripts/workspace_tool.py guard
python scripts/workspace_tool.py commit -m "docs: record EXP-001 and P001 handoff"
```
