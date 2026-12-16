<!-- Copywriting note: Lead with strengths and measured numbers. State scope once, in the closing 'Where it fits' section. Do not use self-labels like honest/candid/坦诚/老实/不宣称. -->
# Agent Shared Workspace

**When you run multiple coding agents on the same projects, stop letting all of them step on the exact same bug three times.**

[简体中文（默认）](README.md) | **English**

[![Tests](https://github.com/MAHONGHAO1/agent-shared-workspace/actions/workflows/tests.yml/badge.svg)](https://github.com/MAHONGHAO1/agent-shared-workspace/actions/workflows/tests.yml)
[![PyPI version](https://img.shields.io/pypi/v/agent-shared-workspace.svg)](https://pypi.org/project/agent-shared-workspace/)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen.svg)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Interactive Showcase](https://img.shields.io/badge/interactive-mahonghao1.github.io%2Fworkspace-c43c1c.svg)](https://mahonghao1.github.io/workspace/)

I built `agent-shared-workspace` (`v0.4.1`, Python stdlib only, zero external dependencies) while juggling Codex, Claude Code, Antigravity, and DeepSeek Harness across the same local projects.

Want to see how concurrent file locking, pitfall recall, and two-stage inbox promotion work before installing? Try the [interactive showcase](https://mahonghao1.github.io/workspace/) right in your browser.

---

## 1. Why plain `AGENTS.md` and vector DBs both fall short

Once you use three or four coding agents on the same machine, the same four annoyances show up fast:

- Codex hits an environment bug yesterday; Claude Code walks straight into the same bug today.
- Handing off current progress to the next agent turns into copy-pasting long chat logs.
- Letting multiple agents edit one shared Markdown file in parallel causes ID collisions and torn edits.
- Dropping a vector database on top feels like a black box: you cannot see why a stale chunk came back, editing one sentence means re-indexing, and unverified agent notes quietly pollute retrieval.

This project takes the boring, transparent path: **memory is just a few plain Markdown files you can read and edit directly, every agent talks through one zero-dependency CLI/MCP guarded by a cross-process file lock, and Git handles history and rollback.**

| Approach | Plain `AGENTS.md` | Vector DB / Cloud RAG | **agent-shared-workspace (MIT)** |
| :--- | :--- | :--- | :--- |
| **Readable & editable by humans** | Yes, until it bloats | Opaque retrieved chunks | **Plain Markdown + Git diff & revert** |
| **Safe for concurrent agents** | No lock; ID collisions | Separate server | **`.workspace.lock` (`msvcrt` on Win / `fcntl` on Unix)** |
| **Prevents memory pollution** | Honor system | Silent auto-ingest | **Two-stage `inbox` → human confirms → `promote` to `EXP`** |
| **Cold-start token cost** | Pastes whole doc | Extra embedding stack | **`brief` trimmed packet + zero-cache in-memory BM25** |
| **Runtime dependencies** | 0 | Vector DB + embeddings | **Python 3.9+ stdlib only (0 deps)** |

---

## 2. Four practical things `v0.4.0` gives you

1. **Zero-collision concurrent writes:** Every mutating command (`init`, `exp`, `inbox`, `project`, `handoff`, `commit`) acquires `.workspace.lock` (reentrant in-process, exclusive cross-process). Verified with an 8-process parallel stress test on Windows and Linux.
2. **Two-stage anti-pollution inbox (`inbox → promote`):** Unverified lessons land in `INBOX.md` (`INBOX-XXX`) first. Once you verify them, promote them atomically into formal `EXP-XXX` entries (or merge into an existing one, sink project-specific details, or `dismiss` noise).
3. **Dual Human/Agent views + zero-cache BM25:** `digest` writes a clean domain-grouped overview for humans; `brief` produces a token-budgeted, privacy-filtered cold-start packet for agents (never reading private profile files). Built-in in-memory BM25 with bilingual CN/EN synonyms powers `exp search` and `exp recommend`.
4. **One-line wiring across 4 channels + `pre-commit` red-line guard:** `setup --hooks` previews (and safely writes with `.bak` backup) configs for Claude Code, Codex, Cursor, Antigravity, and DeepSeek Harness; `hook install` blocks only corrupted EXP formatting, bad tags, or accidental secret leaks.

![Real CLI Demo](docs/assets/cli-demo.png)

---

## 3. Install (4 ways)

### 1. CLI (recommended)
```bash
uv tool install agent-shared-workspace   # or pip install agent-shared-workspace
agent-workspace --help
```

### 2. MCP Server (zero dependencies — Cursor / Claude Desktop / Antigravity)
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

### 3. Agent Skill (`skills.sh` / Codex / Claude Code / Antigravity / Cursor)
```bash
npx skills add MAHONGHAO1/agent-shared-workspace
```

### 4. Claude Code Plugin / DeepSeek Harness Bundle
- **Claude Code:** `/plugin marketplace add MAHONGHAO1/agent-shared-workspace` → `/plugin install agent-shared-workspace`
- **DeepSeek Harness:** ready-to-use bundle in [`integrations/deepseek-harness/`](integrations/deepseek-harness/) (`dsh-agent-shared-workspace`)

---

## 4. 30-second quick start

```bash
export AGENT_WORKSPACE_ROOT=~/agent-workspace
agent-workspace init --lang en
agent-workspace project new "ApiGateway" --owner codex

# Stage a lesson in inbox, then promote after reviewing
agent-workspace inbox add --title "Non-root container fails with EACCES on bind mount" --tag "docker,linux" --source "claude-code"
agent-workspace inbox promote INBOX-001

# Next agent: search pitfalls or pull a trimmed cold-start brief
agent-workspace exp search "EACCES" --tag docker
agent-workspace brief --project 001 --budget 2000

# Wrap up with structured handoff + guard + local Git commit
agent-workspace handoff 001 --agent "codex" --status "Rate limiter verified" --done "Token bucket + 12 tests" --evidence "pytest 12/12" --todo "Canary rollout"
agent-workspace guard
agent-workspace commit -m "docs: initialize workspace and log EXP-001"
```

<details>
<summary>Expand: Full 24-command reference & agent entry-file table</summary>

| Command | Purpose |
| :--- | :--- |
| `--version` | Print CLI version |
| `init [--lang zh\|en] [--no-git]` | Idempotently scaffold docs, `workspace.config.json`, `.gitignore`, and Git |
| `brief [--project id] [--budget 3000] [--json]` | **Agent View:** privacy-safe trimmed cold-start brief |
| `digest [--write] [--days 7] [--json]` | **Human View:** clean domain-grouped workspace overview |
| `status [--guard] [--json]` | Show active projects & Git status (`--guard` exits 1 if dirty) |
| `guard [--warn-only]` | Lightweight uncommitted-changes check |
| `hook install\|uninstall\|status [--force]` | Manage local `.git/hooks/pre-commit` red-line guard |
| `check-staged [--json]` | Lock-free staged check invoked by `pre-commit` |
| `doctor [--strict] [--json]` | Full read-only health check (config, EXP consistency, tags, log size, inbox archive, lock ignore) |
| `exp search [query] [--tag t] [--list-tags] [--json]` | Zero-cache in-memory BM25 + bilingual synonym search |
| `exp recommend [--project id] [--query "..."] [--top 5] [--json]` | Recommend relevant historical EXPs for a project or query |
| `exp get EXP-001 [--json]` | Inspect full index & body of one experience |
| `exp add --title ... [--tag a,b] [--sink 001]` | Append a formal experience with clean human title |
| `exp update EXP-001 --note ...` | Append new evidence to an existing experience |
| `inbox add/list/promote/dismiss/archive` | Full two-stage memory inbox lifecycle |
| `project list/new/update/audit` | Register projects (`compact` or `five_folders`) & run read-only disk/duplicate audit |
| `handoff <id> --agent ... --status ... --done ...` | Atomically write structured handoff and sync board |
| `setup [--client ...] [--hooks] [--write]` | Preview or safely write MCP JSON, snippets, and Claude Code hooks (with `.bak`) |
| `commit -m <message>` | Stage and commit workspace changes (auto-excludes `.workspace.lock`) |

Keep agent entry files thin (only trigger rules from [`examples/AGENTS-snippet.md`](examples/AGENTS-snippet.md)): Codex (`~/.codex/AGENTS.md`), Claude Code (`~/.claude/CLAUDE.md`), DeepSeek Harness (`~/.dsh/AGENTS.md`), Antigravity (`~/.gemini/config/GEMINI.md` or `.agents/skills/shared-workspace/SKILL.md`), WorkBuddy (`~/.workbuddy/MEMORY.md`).

</details>

---

## 5. Where it fits

- **Best for:** running two or more coding agents on one machine, with a solo dev or small team curating dozens to hundreds of sharp engineering lessons.
- **Retrieval:** BM25 + bilingual synonyms + tags + IDs—results you can read and fix by hand; fuzzy semantic search over tens of thousands of documents is a better job for a vector DB.
- **Across machines:** local-first, synced via Git push/pull; live multi-user collaboration, fine-grained permissions, and cloud audit logs call for a server.
- **Single agent:** a hand-written `AGENTS.md` is usually enough; plug this in once agents start handing work to each other.

---

## 6. Tests & CI

```bash
python -m unittest discover -s tests -v
cd integrations/deepseek-harness && npm run check
```

**47 Python end-to-end tests + 4 Node.js DSH checks** run on both **Ubuntu** and **Windows** in GitHub Actions (isolated temp directories), including an 8-process concurrent write stress test, lock timeout checks, dual-view privacy checks, BM25 ranking tests, `pre-commit` guard tests, and full MCP stdio JSON-RPC framing tests.

[Interactive Showcase](https://mahonghao1.github.io/workspace/) · [简体中文 README](README.md) · [Changelog](CHANGELOG.md) · [MIT License](LICENSE)
