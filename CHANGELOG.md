# Changelog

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
