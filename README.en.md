# Agent Shared Workspace

[![Tests](https://github.com/MAHONGHAO1/agent-shared-workspace/actions/workflows/tests.yml/badge.svg)](https://github.com/MAHONGHAO1/agent-shared-workspace/actions/workflows/tests.yml)
[![PyPI version](https://img.shields.io/pypi/v/agent-shared-workspace.svg)](https://pypi.org/project/agent-shared-workspace/)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[中文](README.md) | **English**

**A dependency-free shared memory hub for multiple coding agents: plain-text Markdown SSOT + concurrency-safe CLI + Git versioning.**

> **Status: Beta (`v0.4.0`).** Zero-dependency local shared memory hardened across Windows and Linux (atomic writes, cross-process file locking, dual Human/Agent views, zero-cache BM25 + bilingual synonym ranking, `pre-commit` red-line guard, Claude Code hook onboarding, and binary UTF-8 dual-framing MCP with Tools/Resources/Prompts). Built for single-machine multi-agent workflows, not multi-tenant cloud sync — see "When Not to Use" below.

---

## Why This Exists

If you run Codex, Claude Code, DeepSeek Harness, Antigravity, or other coding agents on the same codebase, each agent keeps its own isolated memory:

- Three agents hit the exact same bug three times.
- Yesterday's root-cause analysis disappears in today's session.
- Passing current project status between agents turns into repetitive copy-pasting.
- Vector-DB memory feels like a black box: hard to inspect, hard to edit, and easy to pollute silently.

This tool takes a simpler route: **shared memory lives in plain Markdown files inside a local workspace, every agent reads/writes through one stdlib-only CLI guarded by a cross-process file lock, and Git handles history and rollback.**

## When Not to Use

- You run a single agent and a plain `AGENTS.md` already works.
- You need cross-machine sync, permissions, or audit logs; use a server or database.
- You want semantic recall rather than human-readable, diffable text.

Compared with a plain `AGENTS.md`, this adds a cross-process lock, tagged experience search, project registration, and handoff records. If you only need a static instruction file, you do not need it.

## Architecture

```mermaid
flowchart LR
    subgraph Agents["Multiple Coding Agents (Thin Entry Pointers / Skill)"]
        A1["Codex\n~/.codex/AGENTS.md"]
        A2["Claude Code\n~/.claude/CLAUDE.md"]
        A3["DeepSeek Harness\n~/.dsh/AGENTS.md"]
        A4["Antigravity\n.agents/skills/"]
    end

    subgraph CLI["Unified Memory CLI (Python Stdlib Only)"]
        TOOL["workspace_tool.py\ninit · exp · project · handoff · guard · commit"]
        LOCK[".workspace.lock\nmsvcrt / fcntl exclusive lock"]
        TOOL --- LOCK
    end

    subgraph SSOT["Plain-Text Single Source of Truth + Git"]
        M1["AGENTS.md / NEW_PROJECT_SOP.md"]
        M2["WORKSPACE.md"]
        M3["EXPERIENCES.md"]
        M4["Project_XXX/docs/当前状态与交接.md"]
        GIT[("Local Git\nAuditable · Reversible")]
    end

    A1 & A2 & A3 & A4 --> TOOL
    TOOL --> M1 & M2 & M3 & M4
    M1 & M2 & M3 & M4 --> GIT
```

## Real CLI Output

![Real CLI Demo](docs/assets/cli-demo.png)

## One-Line Install (4 Distribution Channels)

### 1. Agent Skill (`skills.sh` / Codex / Claude Code / Antigravity / Cursor)
```bash
npx skills add MAHONGHAO1/agent-shared-workspace
```
Ships with a self-contained stdlib `scripts/workspace_tool.py` inside the skill folder.

### 2. Claude Code Plugin (Skill + MCP Server)
```text
/plugin marketplace add MAHONGHAO1/agent-shared-workspace
/plugin install agent-shared-workspace
```

### 3. MCP Server (Zero Dependencies — Cursor / Claude Desktop / Antigravity)
No git clone required — run directly via `uvx`:
```json
{
  "mcpServers": {
    "agent-shared-workspace": {
      "command": "uvx",
      "args": ["agent-shared-workspace"],
      "env": {
        "AGENT_WORKSPACE_ROOT": "/path/to/your-workspace"
      }
    }
  }
}
```
> Or install globally via `pip install agent-shared-workspace` to expose `agent-workspace` (CLI) and `agent-workspace-mcp` (MCP stdio server).

### 4. DeepSeek Harness Plugin Bundle
Ready-to-publish DSH bundle lives in [`integrations/deepseek-harness/`](integrations/deepseek-harness/) (`dsh-agent-shared-workspace`, mounts the skill via `@deepseek-ai/dsh-skill-filesystem`).

## Quick Start

Runtime has zero third-party dependencies (Python 3.9+ stdlib). Install the CLI first:

```bash
uv tool install agent-shared-workspace   # or pip install agent-shared-workspace
agent-workspace --help
```

Then, in your workspace directory:

```bash
# 1. Point to your workspace directory (defaults to cwd if unset)
export AGENT_WORKSPACE_ROOT=~/agent-workspace
# Windows PowerShell: $env:AGENT_WORKSPACE_ROOT="D:\agent-workspace"

# 2. Initialize skeleton files, workspace.config.json, .gitignore, and Git
agent-workspace init --lang en

# 3. Create and register a project by SOP
agent-workspace project new "ApiGateway" --owner codex

# 4. Record a tagged pitfall/experience
agent-workspace exp add \
  --title "Non-root container fails with EACCES on bind mount" \
  --tag "docker,linux" \
  --phenomenon "Container process gets Permission denied writing to mounted volume" \
  --cause "Host directory is owned by root while container runs as uid 10001" \
  --solution "Set user: in compose or chown in entrypoint" \
  --criteria "Container successfully writes a 1 KB test file" \
  --agent "claude-code"

# 5. Search by keyword and/or tag
agent-workspace exp search --tag docker
agent-workspace exp search "EACCES" --tag linux
agent-workspace exp get EXP-001

# 6. Record a structured handoff (syncs handoff doc, project README, and board)
agent-workspace handoff 001 --agent "codex" \
  --status "Rate limiter verified" \
  --done "Implemented token bucket and 12 unit tests" \
  --evidence "tests/test_ratelimit.py 12/12" \
  --todo "Canary rollout"

# 7. Check for uncommitted changes and commit
agent-workspace guard
agent-workspace commit -m "docs: initialize workspace and log EXP-001"
```

> To try it from a clone without installing, replace `agent-workspace` with `python src/workspace_tool.py`. The skill and DSH copies of `scripts/workspace_tool.py` are generated by `python scripts/sync_cli.py`; `--check` verifies they have not drifted.

## Commands

| Command | Purpose |
| --- | --- |
| `--version` | Print the CLI version |
| `init [--lang zh\|en] [--no-git]` | Idempotently scaffold docs, `workspace.config.json`, `.gitignore`, and Git |
| `brief [--project id] [--budget 3000] [--json]` | **Agent View**: single-hop privacy-safe cold-start brief (preferences + active projects + target handoff + relevant EXPs; excludes private profile docs) |
| `digest [--write] [--days 7] [--json]` | **Human View**: clean domain-grouped pitfall map & workspace overview (`WORKSPACE_OVERVIEW.md` / `工作空间可读总览.md`) |
| `status [--guard] [--json]` | Show active projects and Git status; `--guard` exits with code 1 if dirty |
| `guard [--warn-only]` | Lightweight dirty-tree check (exit 0 when clean, exit 1 when dirty; `--warn-only` always exits 0) |
| `hook install\|uninstall\|status [--force]` | Install, uninstall, or inspect repo-local `.git/hooks/pre-commit` red-line guard (blocks EXP corruption, tag violations, or secrets only) |
| `check-staged [--json]` | Lock-free read-only staged check invoked by `pre-commit` hook |
| `doctor [--strict] [--json]` | Read-only health check for config, core docs, EXP consistency, tag hygiene, log bloat, inbox backlog/archive, index sync, malformed subdirs, and `.workspace.lock` guard |
| `exp search [query] [--tag t] [--list-tags] [--json]` | Zero-cache in-memory BM25 + bilingual tokenizer + CN/EN synonym search, or list all tags with counts |
| `exp recommend [--project id] [--query "..."] [--top 5] [--json]` | Recommend top relevant historical EXPs using project context (spec + latest handoff) and/or query |
| `exp get EXP-001 [--json]` | Inspect index metadata and full entry body (or sink path) |
| `exp add --title ... [--tag a,b] [--sink 001]` | Append a new experience with clean human-readable title (tags stored in body `- Tags:` / `- 标签：`) |
| `exp update EXP-001 --note ...` | Append new evidence to an existing experience instead of duplicating |
| `inbox add --title ... [--source ...] [--tag ...]` | Stage an unconfirmed candidate lesson in `INBOX.md` / `记忆收件箱.md` (`INBOX-XXX`) |
| `inbox list [--status pending\|promoted\|dismissed\|all] [--json]` | List staged inbox candidates filtered by status |
| `inbox promote <INBOX-ID...> [--tag ...] [--merge-into EXP-XXX] [--sink ...]` | Atomically promote one or more confirmed inbox items into a formal `EXP-XXX` (or merge into an existing one) |
| `inbox dismiss <INBOX-ID> [--reason ...]` | Dismiss a low-value or obsolete inbox item while keeping audit trail |
| `inbox archive [--dry-run]` | Move promoted/dismissed entries into a sibling archive file while reserving ID numbers |
| `project list [--json]` | List all `Project_XXX_*` and `ProjectXXX_*` directories and highest ID |
| `project new <name> --owner <agent>` | Create a project directory (supports `compact` or `five_folders` layout), initialize docs, and register it |
| `project update <id> --status ...` | Sync status to both project metadata and workspace board |
| `project audit [id] [--top 10] [--min-dup-mb 5] [--json]` | Read-only disk audit: report project sizes, rebuildable caches, and SHA-256 duplicate large files |
| `handoff <id> --agent ... --status ... --done ...` | Append a handoff record and atomically update project metadata and board |
| `setup [--client all\|claude\|codex\|cursor\|antigravity\|dsh] [--hooks] [--write]` | Onboarding wizard: previews MCP JSON, thin snippets, and Claude Code `SessionStart`/`Stop` hooks; `--write` updates configs idempotently with `.bak` backup |
| `commit -m <message>` | Stage and commit workspace changes (automatically excludes `.workspace.lock`) |

## Built-in Safeguards

- **Cross-process Reentrant File Lock**: All write commands (`init`, `exp`, `inbox`, `project`, `handoff`, `commit`) acquire `.workspace.lock` using `msvcrt.locking` on Windows and `fcntl.flock` on Linux/macOS. Concurrent agents serialize cleanly with zero ID collisions or torn Markdown. Timeout defaults to 10s (`AGENT_WORKSPACE_LOCK_TIMEOUT` to override).
- **Two-stage Memory Inbox, Archive & Health Check (`inbox` + `doctor`)**: Agents stage unconfirmed findings via `inbox add`, review and promote (`inbox promote`, supporting multi-ID condensation, `--tag` override, and `--merge-into`), dismiss (`inbox dismiss`), and run `inbox archive` to keep the active inbox lean. Tags normalize to lowercase automatically (set `governance.tag_policy: "ascii-lower"` in `workspace.config.json` to enforce strict ASCII lowercase tags). `doctor` catches index drift, tag issues, log bloat, missing project index entries, and lock ignore gaps.
- **Configurable Layout (`workspace.config.json`)**: Customize filenames (`files.inbox`, `files.index`, etc.) and project structure (`project.prefix`, `project.layout: "compact" | "five_folders"`, `handoff_relpath`, `sink_relpath`).
- **Dirty-Tree Guard**: `guard` and `status --guard` return exit code `1` whenever uncommitted edits remain, suitable for shell hooks or end-of-session checks.

## Wiring Into Your Agents

Copy the short snippets from [`examples/AGENTS-snippet.md`](examples/AGENTS-snippet.md) into each agent's native instruction file (or attach `agent-workspace-mcp`):

| Agent | Entry File |
| --- | --- |
| Codex | `~/.codex/AGENTS.md` |
| Claude Code | `~/.claude/CLAUDE.md` |
| DeepSeek Harness | `~/.dsh/AGENTS.md` |
| Antigravity | `~/.gemini/config/GEMINI.md` or `<workspace>/.agents/skills/shared-workspace/SKILL.md` |
| WorkBuddy | `~/.workbuddy/MEMORY.md` + `~/.workbuddy/mcp.json` |

Keep agent entry files thin (commands & triggers only). Do not paste full workspace docs into every system prompt.

## Why Not a Vector Database?

| Aspect | Vector RAG | This Approach |
| --- | --- | --- |
| Readability | Retrieved chunks, opaque ranking | Plain Markdown humans read and edit directly |
| Correctability | Requires re-embedding / re-indexing | Edit a paragraph or run `exp update` |
| Versioning | Separate snapshot tooling | Native Git diff, blame, and revert |
| Dependencies | Vector store + embedding service | Python stdlib only |
| Failure mode | Silently retrieves irrelevant memory | Explicit miss — visible and debuggable |

Trade-off: keyword, tag, and ID lookup only (no semantic similarity). Ideal for solo developers or small teams managing dozens to hundreds of verified lessons across multiple local agents.

## Tests & CI

```bash
python -m unittest discover -s tests -v
cd integrations/deepseek-harness && npm run check
```

**47 Python unittest end-to-end tests + 4 Node.js DSH bundle checks** run in isolated temp directories on both **Ubuntu** and **Windows** in GitHub Actions, including an **8-process concurrent write stress test**, **lock-timeout verification**, **dual-view `digest`/`brief` + privacy boundary checks**, **zero-cache BM25 + bilingual synonym search & `exp recommend` checks**, **Git `pre-commit` red-line guard & Claude Code hook safe-merge checks**, **unified `--json` output checks**, **two-stage inbox + archive + `tag_policy` checks**, **read-only `project audit` (cache + SHA-256 duplicates)**, **`setup` preview/backup-write checks**, **`doctor` health checks**, and a full **MCP stdio JSON-RPC lifecycle test** (`tools`, `resources`, `prompts` over both NDJSON and `Content-Length` framing).

## License

[MIT](LICENSE)
