#!/usr/bin/env python3
"""Zero-dependency MCP (Model Context Protocol) stdio server for Agent Shared Workspace.

Implements JSON-RPC 2.0 over binary UTF-8 stdio using Python's standard library only,
supporting both newline-delimited JSON (MCP 2024-11-05+) and Content-Length framing.
Delegates every operation to ``agent_shared_workspace.cli`` via subprocess so all commands
share identical CLI semantics and cross-process file locking.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__

PROTOCOL_VERSION = "2024-11-05"
CLI_MODULE = "agent_shared_workspace.cli"


class ArgumentValidationError(ValueError):
    """Raised when tool arguments fail type or required-value validation."""


TOOLS: list[dict[str, Any]] = [
    {
        "name": "workspace_init",
        "description": "Idempotently initialize shared workspace skeleton docs, workspace.config.json, .gitignore, and Git.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lang": {"type": "string", "enum": ["zh", "en"], "default": "zh", "description": "Language for skeleton docs."},
                "no_git": {"type": "boolean", "default": False, "description": "Skip git init when true."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "workspace_status",
        "description": "Show active projects and Git working tree status for the shared workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "guard": {"type": "boolean", "default": False, "description": "Return an error status if uncommitted changes exist."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "workspace_brief",
        "description": "Agent View: return a single-hop, budget-trimmed, privacy-safe cold-start brief.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional target project number or name."},
                "budget": {"type": "integer", "default": 3000, "description": "Maximum character budget (minimum 400)."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "workspace_digest",
        "description": "Human View: generate a topic-grouped readable workspace overview (read-only preview or write).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "write": {"type": "boolean", "default": False, "description": "Write 工作空间可读总览.md / WORKSPACE_OVERVIEW.md when true."},
                "days": {"type": "integer", "default": 7, "description": "Recent highlight window in days."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "workspace_guard",
        "description": "Check whether the shared workspace Git tree is clean. Returns an error if uncommitted changes remain.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "exp_search",
        "description": "Search shared pitfall/experience memory by keyword, tag, or list all registered tags.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": "", "description": "Keyword to match in index or entry body."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tag filters (AND match)."},
                "list_tags": {"type": "boolean", "default": False, "description": "When true, list all tags with counts."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "exp_get",
        "description": "Read the index row and full body (or sunk path) of a specific EXP entry, e.g. EXP-001.",
        "inputSchema": {
            "type": "object",
            "required": ["exp_id"],
            "properties": {
                "exp_id": {"type": "string", "description": "Experience ID such as EXP-001 or 001."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "exp_recommend",
        "description": "Recommend top relevant EXP entries using zero-cache in-memory BM25 + bilingual synonyms for a project and/or query.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project ID (e.g. 131) or name substring."},
                "query": {"type": "string", "default": "", "description": "Optional symptom or task description."},
                "top": {"type": "integer", "default": 5, "description": "Number of top recommendations to return."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "exp_add",
        "description": "Record a new verified experience/pitfall with automatic sequential ID and cross-process locking.",
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {
                "title": {"type": "string", "description": "One-line conclusion or pitfall title."},
                "exp_type": {"type": "string", "default": "踩坑+复用方法", "description": "Category label."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional classification tags."},
                "phenomenon": {"type": "string", "default": "", "description": "Observed symptom and trigger condition."},
                "cause": {"type": "string", "default": "", "description": "Verified root cause."},
                "solution": {"type": "string", "default": "", "description": "Fix or reusable procedure."},
                "criteria": {"type": "string", "default": "", "description": "Verification criteria."},
                "sink": {"type": "string", "description": "Optional project ID/name to sink detailed body into."},
                "agent": {"type": "string", "default": "mcp-agent", "description": "Recording agent name."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "exp_update",
        "description": "Append new evidence or follow-up notes to an existing EXP entry without creating a duplicate.",
        "inputSchema": {
            "type": "object",
            "required": ["exp_id", "note"],
            "properties": {
                "exp_id": {"type": "string", "description": "Experience ID such as EXP-001."},
                "note": {"type": "string", "description": "Additional verified evidence or revision note."},
                "agent": {"type": "string", "default": "mcp-agent", "description": "Recording agent name."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "inbox_add",
        "description": "Stage an unconfirmed candidate lesson or pitfall into the memory inbox (two-stage governance).",
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {
                "title": {"type": "string", "description": "Short candidate title."},
                "source": {"type": "string", "default": "mcp-agent", "description": "Source agent or project."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional classification tags."},
                "suggestion": {"type": "string", "default": "", "description": "Suggested target layer."},
                "phenomenon": {"type": "string", "default": "", "description": "Observed symptom."},
                "cause": {"type": "string", "default": "", "description": "Root cause."},
                "solution": {"type": "string", "default": "", "description": "Verified solution or workaround."},
                "criteria": {"type": "string", "default": "", "description": "Verification criteria."},
                "content": {"type": "string", "default": "", "description": "Optional freeform candidate content."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "inbox_list",
        "description": "List staged memory inbox candidates filtered by status (pending, promoted, dismissed/closed, or all).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["pending", "promoted", "dismissed", "closed", "all"],
                    "default": "all",
                    "description": "Filter by candidate status.",
                },
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "inbox_promote",
        "description": "Atomically promote one or more confirmed INBOX-XXX items into a formal EXP-XXX entry (optionally merging or overriding tags).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "inbox_id": {"type": "string", "description": "Single Inbox ID such as INBOX-001 or 001."},
                "inbox_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "One or more Inbox IDs to condense/promote together.",
                },
                "exp_type": {"type": "string", "default": "踩坑+复用方法", "description": "Experience category label."},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional tags overriding inbox hashtags.",
                },
                "merge_into": {
                    "type": "string",
                    "description": "Optional existing EXP-XXX ID to merge promoted items into.",
                },
                "sink": {"type": "string", "description": "Optional project ID/name to sink detailed body into."},
                "agent": {"type": "string", "default": "mcp-agent", "description": "Confirming agent or user."},
                "title": {"type": "string", "description": "Optional title override."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "inbox_dismiss",
        "description": "Dismiss/archive a low-value or obsolete INBOX-XXX candidate while preserving audit history.",
        "inputSchema": {
            "type": "object",
            "required": ["inbox_id"],
            "properties": {
                "inbox_id": {"type": "string", "description": "Inbox ID such as INBOX-001 or 001."},
                "reason": {"type": "string", "default": "", "description": "Reason for dismissing the candidate."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "inbox_archive",
        "description": "Archive promoted/dismissed INBOX-XXX items into the sibling archive markdown while reserving IDs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": False, "description": "Preview items to archive without modifying files."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "workspace_doctor",
        "description": "Run read-only health checks on config, EXP consistency, inbox backlog, project IDs, and Git.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "strict": {"type": "boolean", "default": False, "description": "Fail with isError=true if any warning is found."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "project_list",
        "description": "List all Project_XXX / ProjectXXX directories and the current highest project ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "project_new",
        "description": "Create a new project directory following SOP and register it on the workspace board.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "description": "Short project name."},
                "owner": {"type": "string", "default": "mcp-agent", "description": "Owner agent name."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "project_update",
        "description": "Update a project's status in both its README and the global workspace board.",
        "inputSchema": {
            "type": "object",
            "required": ["project", "status"],
            "properties": {
                "project": {"type": "string", "description": "Project number (e.g. 001) or name substring."},
                "status": {"type": "string", "description": "Updated status text."},
                "entry": {"type": "string", "description": "Optional updated continuation entry pointer."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "project_audit",
        "description": "Read-only disk usage, rebuildable cache, and SHA-256 duplicate large-file audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project number or name; omit for workspace overview."},
                "top": {"type": "integer", "default": 10, "description": "Number of largest projects or files to show."},
                "min_dup_mb": {"type": "number", "default": 5.0, "description": "Minimum file size in MB for SHA-256 duplicate check."},
                "json_output": {"type": "boolean", "default": False, "description": "Emit structured JSON output."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "workspace_setup",
        "description": "Preview read-only MCP JSON and thin entry snippets for Claude, Codex, Cursor, Antigravity, or DSH.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "client": {
                    "type": "string",
                    "enum": ["all", "claude", "codex", "cursor", "antigravity", "dsh"],
                    "default": "all",
                    "description": "Target client to preview snippets for.",
                },
                "lang": {"type": "string", "enum": ["zh", "en"], "description": "Snippet language override."},
                "include_hooks": {"type": "boolean", "default": False, "description": "Include Claude Code SessionStart/Stop hook preview."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "handoff_record",
        "description": "Write a structured multi-agent handoff and atomically sync project README and workspace board.",
        "inputSchema": {
            "type": "object",
            "required": ["project", "agent", "status", "done"],
            "properties": {
                "project": {"type": "string", "description": "Project number or name substring."},
                "agent": {"type": "string", "description": "Agent name performing the handoff."},
                "status": {"type": "string", "description": "Current project status summary."},
                "done": {"type": "string", "description": "Completed items (newline-separated)."},
                "evidence": {"type": "string", "default": "", "description": "Evidence paths or verification results."},
                "todo": {"type": "string", "default": "", "description": "Remaining items and next steps."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
    {
        "name": "workspace_commit",
        "description": "Commit shared workspace changes to local Git (automatically excludes .workspace.lock).",
        "inputSchema": {
            "type": "object",
            "required": ["message"],
            "properties": {
                "message": {"type": "string", "description": "Git commit message."},
                "workspace_root": {"type": "string", "description": "Optional override for AGENT_WORKSPACE_ROOT."},
            },
        },
    },
]


def _req_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if val is None:
        raise ArgumentValidationError(f"Missing or null required argument: '{key}'")
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        raise ArgumentValidationError(f"Argument '{key}' must be a string")
    text = str(val)
    if not text.strip():
        raise ArgumentValidationError(f"Required argument '{key}' cannot be empty")
    return text


def _opt_str(args: dict[str, Any], key: str, default: str = "") -> str:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        raise ArgumentValidationError(f"Argument '{key}' must be a string")
    return str(val)


def _opt_bool(args: dict[str, Any], key: str, default: bool = False) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    raise ArgumentValidationError(f"Argument '{key}' must be a boolean")


def _coerce_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [tok.strip() for tok in re.split(r"[,，\s]+", raw.strip()) if tok.strip()]
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            if item is None:
                continue
            if not isinstance(item, str):
                raise ArgumentValidationError("Each item in 'tags' must be a string")
            out.extend(tok.strip() for tok in re.split(r"[,，\s]+", item.strip()) if tok.strip())
        return out
    raise ArgumentValidationError("Argument 'tags' must be an array of strings or a comma-separated string")


def _build_cli_args(tool_name: str, args: dict[str, Any]) -> list[str]:
    if tool_name == "workspace_init":
        lang = _opt_str(args, "lang", "").strip().lower() or "zh"
        if lang not in ("zh", "en"):
            raise ArgumentValidationError(f"Invalid 'lang': {lang!r} (expected 'zh' or 'en')")
        cmd = ["init", f"--lang={lang}"]
        if _opt_bool(args, "no_git", False):
            cmd.append("--no-git")
        return cmd

    if tool_name == "workspace_status":
        cmd = ["status"]
        if _opt_bool(args, "guard", False):
            cmd.append("--guard")
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        return cmd

    if tool_name == "workspace_brief":
        cmd = ["brief"]
        proj = _opt_str(args, "project", "").strip()
        if proj:
            cmd.append(f"--project={proj}")
        budget_val = args.get("budget")
        if budget_val is not None:
            if isinstance(budget_val, bool) or not isinstance(budget_val, int):
                raise ArgumentValidationError("Argument 'budget' must be an integer")
            cmd.append(f"--budget={budget_val}")
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        return cmd

    if tool_name == "workspace_digest":
        cmd = ["digest"]
        if _opt_bool(args, "write", False):
            cmd.append("--write")
        days_val = args.get("days")
        if days_val is not None:
            if isinstance(days_val, bool) or not isinstance(days_val, int):
                raise ArgumentValidationError("Argument 'days' must be an integer")
            cmd.append(f"--days={days_val}")
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        return cmd

    if tool_name == "workspace_guard":
        return ["guard"]

    if tool_name == "exp_search":
        if _opt_bool(args, "list_tags", False):
            cmd = ["exp", "search", "--list-tags"]
            if _opt_bool(args, "json_output", False):
                cmd.append("--json")
            return cmd
        query = _opt_str(args, "query", "").strip()
        tags = _coerce_tags(args.get("tags"))
        cmd = ["exp", "search"]
        for tag in tags:
            cmd.append(f"--tag={tag}")
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        if query:
            cmd.extend(["--", query])
        return cmd

    if tool_name == "exp_get":
        exp_id = _req_str(args, "exp_id")
        cmd = ["exp", "get"]
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        cmd.extend(["--", exp_id])
        return cmd

    if tool_name == "exp_recommend":
        proj = _opt_str(args, "project", "").strip()
        query = _opt_str(args, "query", "").strip()
        if not proj and not query:
            raise ArgumentValidationError("Must provide at least one of 'project' or 'query'")
        cmd = ["exp", "recommend"]
        if proj:
            cmd.append(f"--project={proj}")
        if query:
            cmd.append(f"--query={query}")
        top_val = args.get("top")
        if top_val is not None:
            if isinstance(top_val, bool) or not isinstance(top_val, int):
                raise ArgumentValidationError("Argument 'top' must be an integer")
            cmd.append(f"--top={top_val}")
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        return cmd

    if tool_name == "exp_add":
        title = _req_str(args, "title")
        exp_type = _opt_str(args, "exp_type", "").strip() or "踩坑+复用方法"
        agent = _opt_str(args, "agent", "").strip() or "mcp-agent"
        cmd = ["exp", "add", f"--title={title}", f"--type={exp_type}", f"--agent={agent}"]
        for tag in _coerce_tags(args.get("tags")):
            cmd.append(f"--tag={tag}")
        for field in ("phenomenon", "cause", "solution", "criteria", "sink"):
            val = _opt_str(args, field, "")
            if val:
                cmd.append(f"--{field}={val}")
        return cmd

    if tool_name == "exp_update":
        exp_id = _req_str(args, "exp_id")
        note = _req_str(args, "note")
        agent = _opt_str(args, "agent", "").strip() or "mcp-agent"
        return ["exp", "update", f"--note={note}", f"--agent={agent}", "--", exp_id]

    if tool_name == "inbox_add":
        title = _req_str(args, "title")
        source = _opt_str(args, "source", "").strip() or "mcp-agent"
        cmd = ["inbox", "add", f"--title={title}", f"--source={source}"]
        for tag in _coerce_tags(args.get("tags")):
            cmd.append(f"--tag={tag}")
        for field in ("suggestion", "phenomenon", "cause", "solution", "criteria", "content"):
            val = _opt_str(args, field, "")
            if val:
                cmd.append(f"--{field}={val}")
        return cmd

    if tool_name == "inbox_list":
        status = _opt_str(args, "status", "").strip().lower() or "all"
        if status not in ("pending", "promoted", "dismissed", "closed", "all"):
            raise ArgumentValidationError(f"Invalid 'status': {status!r}")
        cmd = ["inbox", "list", f"--status={status}"]
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        return cmd

    if tool_name == "inbox_promote":
        raw_ids = args.get("inbox_ids")
        if raw_ids is not None:
            ids = _coerce_tags(raw_ids)
        else:
            ids = [_req_str(args, "inbox_id")]
        if not ids:
            raise ArgumentValidationError("Missing required argument: 'inbox_id' or non-empty 'inbox_ids'")
        exp_type = _opt_str(args, "exp_type", "").strip() or "踩坑+复用方法"
        agent = _opt_str(args, "agent", "").strip() or "mcp-agent"
        cmd = ["inbox", "promote", f"--type={exp_type}", f"--agent={agent}"]
        for tag in _coerce_tags(args.get("tags")):
            cmd.append(f"--tag={tag}")
        merge_into = _opt_str(args, "merge_into", "").strip()
        if merge_into:
            cmd.append(f"--merge-into={merge_into}")
        for field in ("sink", "title"):
            val = _opt_str(args, field, "").strip()
            if val:
                cmd.append(f"--{field}={val}")
        cmd.append("--")
        cmd.extend(ids)
        return cmd

    if tool_name == "inbox_dismiss":
        inbox_id = _req_str(args, "inbox_id")
        reason = _opt_str(args, "reason", "")
        cmd = ["inbox", "dismiss"]
        if reason:
            cmd.append(f"--reason={reason}")
        cmd.extend(["--", inbox_id])
        return cmd

    if tool_name == "inbox_archive":
        cmd = ["inbox", "archive"]
        if _opt_bool(args, "dry_run", False):
            cmd.append("--dry-run")
        return cmd

    if tool_name == "workspace_doctor":
        cmd = ["doctor"]
        if _opt_bool(args, "strict", False):
            cmd.append("--strict")
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        return cmd

    if tool_name == "project_list":
        cmd = ["project", "list"]
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        return cmd

    if tool_name == "project_new":
        name = _req_str(args, "name")
        owner = _opt_str(args, "owner", "").strip() or "mcp-agent"
        return ["project", "new", f"--owner={owner}", "--", name]

    if tool_name == "project_update":
        project = _req_str(args, "project")
        status = _req_str(args, "status")
        entry = _opt_str(args, "entry", "").strip()
        cmd = ["project", "update", f"--status={status}"]
        if entry:
            cmd.append(f"--entry={entry}")
        cmd.extend(["--", project])
        return cmd

    if tool_name == "project_audit":
        cmd = ["project", "audit"]
        top_val = args.get("top")
        if top_val is not None:
            if isinstance(top_val, bool) or not isinstance(top_val, int):
                raise ArgumentValidationError("Argument 'top' must be an integer")
            cmd.append(f"--top={top_val}")
        min_dup_val = args.get("min_dup_mb")
        if min_dup_val is not None:
            if isinstance(min_dup_val, bool) or not isinstance(min_dup_val, (int, float)):
                raise ArgumentValidationError("Argument 'min_dup_mb' must be a number")
            cmd.append(f"--min-dup-mb={min_dup_val}")
        if _opt_bool(args, "json_output", False):
            cmd.append("--json")
        proj = _opt_str(args, "project", "").strip()
        if proj:
            cmd.extend(["--", proj])
        return cmd

    if tool_name == "workspace_setup":
        client = _opt_str(args, "client", "").strip().lower() or "all"
        if client not in ("all", "claude", "codex", "cursor", "antigravity", "dsh"):
            raise ArgumentValidationError(f"Invalid 'client': {client!r}")
        cmd = ["setup", f"--client={client}"]
        lang = _opt_str(args, "lang", "").strip().lower()
        if lang:
            if lang not in ("zh", "en"):
                raise ArgumentValidationError(f"Invalid 'lang': {lang!r} (expected 'zh' or 'en')")
            cmd.append(f"--lang={lang}")
        if _opt_bool(args, "include_hooks", False):
            cmd.append("--hooks")
        return cmd

    if tool_name == "handoff_record":
        project = _req_str(args, "project")
        agent = _req_str(args, "agent")
        status = _req_str(args, "status")
        done = _req_str(args, "done")
        evidence = _opt_str(args, "evidence", "")
        todo = _opt_str(args, "todo", "")
        cmd = [
            "handoff",
            f"--agent={agent}",
            f"--status={status}",
            f"--done={done}",
        ]
        if evidence:
            cmd.append(f"--evidence={evidence}")
        if todo:
            cmd.append(f"--todo={todo}")
        cmd.extend(["--", project])
        return cmd

    if tool_name == "workspace_commit":
        message = _req_str(args, "message")
        return ["commit", f"--message={message}"]

    raise KeyError(f"Unknown tool: {tool_name}")


RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "workspace://brief",
        "name": "Workspace Cold-Start Brief",
        "description": "Layered, privacy-safe cold-start summary for Agents (excludes private profile files).",
        "mimeType": "text/markdown",
    },
    {
        "uri": "workspace://digest",
        "name": "Human-Readable Workspace Overview",
        "description": "Topic-grouped pitfall map, active projects, and recent workspace highlights.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "workspace://board",
        "name": "Global Project Board",
        "description": "Registered projects table and status pointers.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "workspace://preferences",
        "name": "Work Preferences (Privacy-Safe)",
        "description": "Stable user workflow preferences (never includes personal background files).",
        "mimeType": "text/markdown",
    },
]

RESOURCE_TEMPLATES: list[dict[str, Any]] = [
    {
        "uriTemplate": "workspace://exp/{exp_id}",
        "name": "Experience Entry Detail",
        "description": "Read index row and body/sunk content for a specific EXP-XXX entry.",
        "mimeType": "text/markdown",
    }
]

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "start-project",
        "description": "Standard workflow to cold-start and initialize a new project in the shared workspace.",
        "arguments": [
            {
                "name": "project_name",
                "description": "Optional short name for the new project.",
                "required": False,
            }
        ],
    },
    {
        "name": "handoff-check",
        "description": "End-of-phase checklist to record a project handoff and verify Git cleanliness.",
        "arguments": [
            {
                "name": "project",
                "description": "Target project ID (e.g. 001) or name.",
                "required": True,
            }
        ],
    },
    {
        "name": "weekly-governance",
        "description": "Routine governance checklist: doctor audit, inbox triage/archive, and digest refresh.",
        "arguments": [],
    },
]


def _run_cli_raw(cli_args: list[str], ws_override: str = "") -> tuple[str, bool]:
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    if ws_override:
        env["AGENT_WORKSPACE_ROOT"] = ws_override

    pkg_parent = str(Path(__file__).resolve().parents[1])
    existing_pp = env.get("PYTHONPATH", "")
    if pkg_parent not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{pkg_parent}{os.pathsep}{existing_pp}" if existing_pp else pkg_parent

    try:
        proc = subprocess.run(
            [sys.executable, "-m", CLI_MODULE, *cli_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        return f"CLI command timed out after {exc.timeout}s.", True
    except OSError as exc:
        return f"Failed to execute CLI: {exc}", True

    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part).strip()
    if not combined:
        combined = "(no output)"
    return combined, proc.returncode != 0


def _invoke_tool(tool_name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
    try:
        ws_override = _opt_str(arguments, "workspace_root", "").strip()
        cli_args = _build_cli_args(tool_name, arguments)
    except (KeyError, ArgumentValidationError) as exc:
        return f"Invalid arguments for {tool_name}: {exc}", True

    return _run_cli_raw(cli_args, ws_override=ws_override)


def _read_resource(uri: str) -> tuple[str, str]:
    from . import cli as cli_mod

    ws_root = cli_mod.resolve_workspace_root()
    lang, files, _proj = cli_mod.load_workspace_config(ws_root)

    if uri == "workspace://brief":
        text, is_err = _run_cli_raw(["brief"], ws_override=str(ws_root))
        if is_err:
            raise ArgumentValidationError(text)
        return text, "text/markdown"

    if uri == "workspace://digest":
        text, is_err = _run_cli_raw(["digest"], ws_override=str(ws_root))
        if is_err:
            raise ArgumentValidationError(text)
        return text, "text/markdown"

    if uri == "workspace://board":
        board_path = ws_root / files["board"]
        if not board_path.is_file():
            raise ArgumentValidationError(f"Board file not found: {board_path}")
        return board_path.read_text(encoding="utf-8"), "text/markdown"

    if uri == "workspace://preferences":
        board_path = ws_root / files["board"]
        pref_path = cli_mod._resolve_preferences_path(ws_root, lang, files, board_path)
        if pref_path.name in cli_mod.PRIVACY_EXCLUDED_FILENAMES:
            raise ArgumentValidationError("Access denied: private personal profile cannot be read as workspace preferences.")
        if not pref_path.is_file():
            return "# Work Preferences\n\n(No preferences file found yet.)\n", "text/markdown"
        return pref_path.read_text(encoding="utf-8"), "text/markdown"

    if uri.startswith("workspace://exp/"):
        exp_id = uri[len("workspace://exp/") :].strip()
        if not exp_id:
            raise ArgumentValidationError("Missing EXP ID in resource URI")
        text, is_err = _run_cli_raw(["exp", "get", "--", exp_id], ws_override=str(ws_root))
        if is_err:
            raise ArgumentValidationError(text)
        return text, "text/markdown"

    raise ArgumentValidationError(f"Unknown resource URI: {uri}")


def _get_prompt(name: str, arguments: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    if name == "start-project":
        pname = _opt_str(arguments, "project_name", "").strip() or "<project-name>"
        text = (
            f"1. Read `workspace://brief` (or call `workspace_brief`) to inspect current workspace status and work preferences.\n"
            f"2. Run `exp_search` for keywords relevant to `{pname}` before designing or installing dependencies.\n"
            f"3. Create the project cleanly with `project_new(name={pname!r})` instead of manual mkdir.\n"
            f"4. Fill in the project spec (goal, inputs, deliverables, explicit non-goals) before editing code."
        )
        return "Cold-start and initialize a new shared-workspace project.", [
            {"role": "user", "content": {"type": "text", "text": text}}
        ]

    if name == "handoff-check":
        proj = _req_str(arguments, "project")
        text = (
            f"1. Call `handoff_record` for project `{proj}` with concrete `done`, `evidence`, and `todo`.\n"
            f"2. If any new cross-project lesson or pitfall surfaced, stage it via `inbox_add`.\n"
            f"3. Refresh human overview with `workspace_digest(write=True)` if significant updates landed.\n"
            f"4. Run `workspace_guard` and `workspace_commit` so no dirty workspace state remains."
        )
        return f"End-of-phase handoff and commit checklist for project {proj}.", [
            {"role": "user", "content": {"type": "text", "text": text}}
        ]

    if name == "weekly-governance":
        text = (
            "1. Call `workspace_doctor(json_output=True)` and inspect warnings/errors.\n"
            "2. Call `inbox_list(status='pending')`; present candidates to the user for confirmation.\n"
            "3. Promote confirmed items via `inbox_promote` (with `--sink` or `--merge-into` when appropriate), dismiss low-value items, and tidy via `inbox_archive`.\n"
            "4. Refresh the human overview with `workspace_digest(write=True)` and commit via `workspace_commit`."
        )
        return "Weekly memory inbox triage, health check, and overview refresh workflow.", [
            {"role": "user", "content": {"type": "text", "text": text}}
        ]

    raise ArgumentValidationError(f"Unknown prompt: {name}")


def handle_request(request: Any) -> dict[str, Any] | None:
    if not isinstance(request, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }

    # JSON-RPC 2.0 notifications omit 'id' and MUST NOT receive a response.
    if "id" not in request:
        return None

    req_id = request.get("id")
    method = request.get("method")

    if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return None

    if not isinstance(method, str) or not method:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request: 'method' must be a non-empty string"},
        }

    raw_params = request.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
        }

    if method == "initialize":
        raw_ver = params.get("protocolVersion")
        client_ver = raw_ver if isinstance(raw_ver, str) and raw_ver else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {
                    "name": "agent-shared-workspace",
                    "version": __version__,
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": RESOURCES}}

    if method == "resources/templates/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": RESOURCE_TEMPLATES}}

    if method == "resources/read":
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: 'uri' must be a non-empty string"},
            }
        try:
            text, mime_type = _read_resource(uri.strip())
        except ArgumentValidationError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"contents": [{"uri": uri.strip(), "mimeType": mime_type, "text": text}]},
        }

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": PROMPTS}}

    if method == "prompts/get":
        prompt_name = params.get("name")
        if not isinstance(prompt_name, str) or not prompt_name.strip():
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: 'name' must be a non-empty string"},
            }
        raw_p_args = params.get("arguments")
        if raw_p_args is None:
            p_args: dict[str, Any] = {}
        elif isinstance(raw_p_args, dict):
            p_args = raw_p_args
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object"},
            }
        try:
            desc, messages = _get_prompt(prompt_name.strip(), p_args)
        except ArgumentValidationError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"description": desc, "messages": messages},
        }

    if method == "tools/call":
        tool_name = params.get("name")
        valid_names = {t["name"] for t in TOOLS}
        if not isinstance(tool_name, str) or tool_name not in valid_names:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
            }
        raw_arguments = params.get("arguments")
        if raw_arguments is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_arguments, dict):
            arguments = raw_arguments
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: 'arguments' must be a JSON object"},
            }
        text, is_error = _invoke_tool(tool_name, arguments)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_rpc_message(instream: BinaryIO) -> tuple[bytes | None, str, str | None] | None:
    """Read one JSON-RPC message from a binary stream (NDJSON or Content-Length)."""
    while True:
        raw_line = instream.readline()
        if not raw_line:
            return None
        stripped = raw_line.strip()
        if not stripped:
            continue

        lower = stripped.lower()
        if lower.startswith((b"content-length:", b"content-type:")):
            content_length: int | None = None
            header_err: str | None = None

            def _parse_header(line_bytes: bytes) -> None:
                nonlocal content_length, header_err
                if line_bytes.lower().startswith(b"content-length:"):
                    val_part = line_bytes.split(b":", 1)[1].strip()
                    try:
                        parsed = int(val_part.decode("ascii"))
                        if parsed < 0:
                            header_err = "Negative Content-Length"
                        else:
                            content_length = parsed
                    except (ValueError, UnicodeDecodeError):
                        header_err = "Invalid Content-Length header"

            _parse_header(stripped)
            while True:
                hdr_line = instream.readline()
                if not hdr_line:
                    return (None, "content-length", "Unexpected EOF in Content-Length headers")
                hdr_stripped = hdr_line.strip()
                if not hdr_stripped:
                    break
                _parse_header(hdr_stripped)

            if header_err or content_length is None:
                return (None, "content-length", header_err or "Missing Content-Length header")

            chunks: list[bytes] = []
            remaining = content_length
            while remaining > 0:
                chunk = instream.read(remaining)
                if not chunk:
                    return (None, "content-length", "Truncated Content-Length body")
                chunks.append(chunk)
                remaining -= len(chunk)
            return (b"".join(chunks), "content-length", None)

        return (stripped, "ndjson", None)


def _write_rpc_message(outstream: BinaryIO, response: dict[str, Any], framing: str) -> None:
    resp_bytes = json.dumps(response, ensure_ascii=False).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(resp_bytes)}\r\n\r\n".encode("ascii")
        outstream.write(header + resp_bytes)
    else:
        outstream.write(resp_bytes + b"\n")
    outstream.flush()


def serve_streams(instream: BinaryIO, outstream: BinaryIO) -> None:
    while True:
        msg = _read_rpc_message(instream)
        if msg is None:
            break
        raw_bytes, framing, read_err = msg
        if read_err is not None or raw_bytes is None:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {read_err}"},
            }
            _write_rpc_message(outstream, err, framing)
            continue

        try:
            text = raw_bytes.decode("utf-8")
            payload = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_rpc_message(outstream, err, framing)
            continue

        response = handle_request(payload)
        if response is not None:
            _write_rpc_message(outstream, response, framing)


def main() -> None:
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    serve_streams(sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
