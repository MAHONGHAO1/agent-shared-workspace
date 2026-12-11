# Changelog

## [0.4.0] - 2026-12-11

### Added
- **Single Source, Dual View (`brief` & `digest`)**:
  - `agent-workspace brief [--project ID] [--budget 3000] [--json]` (and MCP `workspace_brief`): one-hop, budget-trimmed, privacy-safe cold-start packet for Agents (strictly excludes private personal profile files).
  - `agent-workspace digest [--write] [--days 7] [--json]` (and MCP `workspace_digest`): generates a topic-grouped human-readable overview (`工作空间可读总览.md` / `WORKSPACE_OVERVIEW.md`).
- **Unified `--json` output & MCP Resources/Prompts**: Added `schema_version: 1` `--json` structured output across 9 read commands (`status`, `doctor`, `brief`, `digest`, `exp search`, `exp search --list-tags`, `exp get`, `inbox list`, `project list`, `project audit`, plus new `exp recommend` / `check-staged` / `hook status`), and exposed `workspace://brief`, `workspace://digest`, `workspace://board`, `workspace://preferences`, `workspace://exp/{exp_id}`, plus `start-project`, `handoff-check`, and `weekly-governance` prompts in `mcp_server`.
- **`project new` index sync**: Automatically updates `files.index` (`工作空间项目索引.md` when configured and present) under `.workspace.lock` with current date, highest project ID, project count, and `最近新增` entry.
- **Git `pre-commit` red-line guard (`hook` & `check-staged`)**: Added `agent-workspace hook install|uninstall|status` and read-only lock-free `check-staged [--json]`, blocking only EXP index/body corruption, `ascii-lower` tag violations on staged additions, and accidental secret/token leaks (without blocking historical warnings).
- **Claude Code SessionStart/Stop hook onboarding (`setup --hooks`)**: Preview or safely merge non-blocking `SessionStart` (`brief --budget 1800`) and `Stop` (`guard --warn-only`) hooks into `.claude/settings.json` with `.bak` backup while preserving existing `env` and other keys. Also added top-level `--workspace` override and `guard --warn-only`.
- **Zero-cache in-memory BM25 + bilingual synonyms + `exp recommend`**: Pure-stdlib BM25 ranker (`k1=1.5, b=0.75`) with ASCII + CJK 2-gram tokenization, bidirectional CN/EN synonym expansion (`DEFAULT_SYNONYM_GROUPS` + `search.synonyms` in `workspace.config.json`), upgraded `exp search`, new `exp recommend` + MCP `exp_recommend`, and BM25-powered `brief` recall.

### Improved
- **Cleaner human index tables (`exp add`)**: Strips `#tag` tails from human titles while storing normalized `#tag` metadata cleanly inside the body (`- 标签：` / `- Tags:`).

## [0.3.0] - 2026-12-11

### Added
- **Governance-closed `inbox`**: `inbox promote` now accepts multiple `INBOX-XXX` IDs, `--tag` override, and `--merge-into EXP-XXX` (including multi-item condensation + `--sink` full-recipe sinking). Added `inbox archive [--dry-run]` to move processed entries to a sibling archive Markdown while preserving ID sequence numbers (`inbox_archive` MCP tool included).
- **Tag normalization & policy gate**: `parse_tags` now always normalizes tags to lowercase; added configurable `governance.tag_policy` (`normalize` warns on non-ASCII tags; `ascii-lower` blocks them at write time).
- **Read-only disk audit (`project audit`)**: `agent-workspace project audit [id] [--top N] [--min-dup-mb M]` (and MCP `project_audit`) reports top project footprints, rebuildable caches (`node_modules`, `.venv`, `.remotion`, `__pycache__`, etc.), and SHA-256 exact duplicate large files without modifying files.
- **External onboarding wizard (`setup`)**: `agent-workspace setup` (and read-only MCP `workspace_setup`) previews ready-to-paste MCP JSON and thin entry snippets for Claude Code, Codex, Cursor, Antigravity, and DeepSeek Harness, with opt-in `--write` backup + marker-block idempotency.

### Improved
- **Smarter `status` & deeper `doctor`**: `status` inspects the status column accurately so closed rows with notes containing `"待"` are not misclassified as active; `doctor` additionally checks non-standard tags, `GLOBAL_LOG` size thresholds, processed inbox archive buildup, project index sync, and URL-encoded (`%XX`) project subdirectories.

## [0.2.1] - 2026-12-06

### Added
- **Direct `uvx agent-shared-workspace` MCP entrypoint**: Added `agent-shared-workspace` console script alongside `agent-workspace` and `agent-workspace-mcp` so `uvx agent-shared-workspace` launches the MCP stdio server out of the box.
- **Dual-framing MCP stdio (`Content-Length` + NDJSON)**: `mcp_server` now auto-detects and replies in matching `Content-Length` byte-counted headers or newline-delimited JSON over binary UTF-8 streams.
- **Inbox `dismissed`/`closed` filter & initial inbox scaffolding**: `init` now scaffolds `记忆收件箱.md` / `INBOX.md` so a fresh `init` + `commit` immediately passes `doctor --strict`; `inbox list --status dismissed` lists archived/rejected items.

### Fixed
- **Windows UTF-8 stdio & MCP argument hardening**: Switched MCP stdio to `sys.stdin.buffer` / `sys.stdout.buffer` so Windows `gbk`/`cp1252` pipe defaults never corrupt Chinese text; dropped all id-less JSON-RPC notifications cleanly; coerced comma-separated string `tags`; guarded `None` optional/required arguments; formatted CLI flags as `--flag=value` (with `--` before positionals) so hyphen-prefixed values never break `argparse`; caught `TimeoutExpired`/`OSError` in tool invocation; aligned `workspace_init` default `lang` (`zh`) with CLI.
- **Scoped Git safety & Windows mandatory lock compatibility**: `guard` and `commit` now verify that `WORKSPACE_ROOT` owns its own top-level `.git` repository (preventing parent-repo staging pollution) and exclude `.workspace.lock` safely even when `.gitignore` is absent on Windows (`msvcrt` mandatory byte-range lock).
- **Windows backslash regex safety**: Replaced dynamic `re.sub` string replacements with callables so Windows paths (`C:\Users\...`) never raise `re.error: bad escape \U`.
- **Atomic writes, transactional `--sink`, table pipe sanitization, and multi-line inbox promotion**: `write_text` now writes via `fsync` + `os.replace`; `exp add --sink` validates the global index table before touching project files; table cells sanitize `|` and newlines; `inbox promote` preserves multi-line fields, freeform `--content`, and `\n\n` section spacing.
- **Search, tag deduplication, project validation, & DSH bundle resolution**: `exp search` now queries index rows, body sections, and sunk project files (including project folders with spaces) with ID deduplication; `exp get`/`exp update` enforce word boundaries (`EXP-001` vs `EXP-0010`) and support numeric IDs; `project new` rejects path traversal and reserved characters; shortened `server.json` description (`<= 100` chars); fixed `createRequire` directory anchor resolution and exported `apply()` in `dsh-agent-shared-workspace`.

## [0.2.0] - 2026-12-04

### Added
- **Two-stage memory inbox (`inbox`)**: `inbox add`, `inbox list [--status pending|promoted|all]`, `inbox promote`, and `inbox dismiss [--reason ...]` (plus MCP tools `inbox_add`, `inbox_list`, `inbox_promote`, `inbox_dismiss`), sharing the reentrant `.workspace.lock`.
- **Workspace health check (`doctor`)**: `agent-workspace doctor [--strict]` (and MCP `workspace_doctor`) validates `workspace.config.json`, core docs, `EXP-XXX` index/body consistency, inbox backlog, duplicate project IDs, and Git/`.gitignore` `.workspace.lock` protection.
- **Configurable project layouts & dual naming**: `workspace.config.json` now supports `project.prefix` (`Project_` or `Project`), `project.layout` (`compact` or `five_folders`), `project.handoff_relpath`, `project.sink_relpath`, `files.inbox`, and `files.index`. `project list`, `project new`, `handoff`, and `exp add --sink` seamlessly recognize both `Project_XXX_` and `ProjectXXX_` directories.

### Fixed
- Synced CLI `--version` (`0.2.0`) across `pyproject.toml`, `server.json`, `.claude-plugin/*.json`, `cli.py`, `__init__.py`, and `integrations/deepseek-harness/package.json`.

## [0.1.0] - 2026-11-22

### Added
- Initial public release: stdlib-only CLI (`init`, `status`, `guard`, `exp`, `project`, `handoff`, `commit`), cross-process file locking (`.workspace.lock`), MCP stdio JSON-RPC server (`agent-workspace-mcp`), Claude Code plugin manifests, Skill bundle, and DeepSeek Harness plugin bundle.
