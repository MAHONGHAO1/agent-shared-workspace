#!/usr/bin/env python3
r"""Shared Workspace Management CLI Tool.

Enforces SOP rules, query/append/update experiences (EXP), manage projects,
record handoffs, guard dirty working trees, and perform local Git commits
with cross-process file locking.
"""

from __future__ import annotations

import argparse
import datetime
import errno
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# Local upstream default; set to None in portable distributions to default to cwd.
DEFAULT_WORKSPACE_ROOT: Path | None = None

# Keep this in sync with pyproject.toml; tests/test_cli_copies.py checks it.
CLI_VERSION = "0.4.1"


def cli_version() -> str:
    """Return the installed package version when run as package, or bundled CLI_VERSION."""
    if __package__ != "agent_shared_workspace":
        return CLI_VERSION
    try:
        from importlib.metadata import version

        return version("agent-shared-workspace")
    except Exception:
        return CLI_VERSION


DEFAULT_FILES_ZH = {
    "agents": "AGENTS.md",
    "board": "全局工作台.md",
    "log": "全局复用与踩坑日志.md",
    "sop": "新项目创建SOP.md",
    "inbox": "记忆收件箱.md",
    "digest": "",
    "preferences": "",
    "index": "",
}

DEFAULT_FILES_EN = {
    "agents": "AGENTS.md",
    "board": "WORKSPACE.md",
    "log": "EXPERIENCES.md",
    "sop": "NEW_PROJECT_SOP.md",
    "inbox": "INBOX.md",
    "digest": "",
    "preferences": "",
    "index": "",
}

PRIVACY_EXCLUDED_FILENAMES = {
    "用户个人背景档案.md",
    "PERSONAL_PROFILE.md",
    "PRIVATE_PROFILE.md",
}

DEFAULT_PROJECT_CFG = {
    "prefix": "Project_",
    "layout": "compact",
    "handoff_relpath": "docs/当前状态与交接.md",
    "sink_relpath": "docs/踩坑与复用经验.md",
    "handoff_mode": "auto",
}

DEFAULT_GOVERNANCE_CFG = {
    "tag_policy": "normalize",
    "log_warn_kb": 80,
    "inbox_archive_warn_count": 10,
}

DEFAULT_SYNONYM_GROUPS: list[tuple[str, ...]] = [
    ("权限", "permission", "eacces", "denied", "access", "提权", "uac"),
    ("黑屏", "webgl", "rendering", "blank", "angle", "threejs", "gpu", "渲染"),
    ("乱码", "encoding", "utf8", "utf-8", "gbk", "bom", "mojibake", "编码"),
    ("并发", "concurrency", "lock", "race", "toctou", "竞态", "锁"),
    ("字幕", "subtitle", "tts", "caption", "配音", "静音窗", "silencedetect"),
    ("封面", "cover", "thumbnail", "首帧", "点击率"),
    ("视频", "video", "remotion", "ffmpeg", "mp4", "short-video", "短视频"),
    ("文档", "docx", "ooxml", "word", "ppt", "排版", "解锁"),
    ("代理", "proxy", "network", "tls", "tun", "中转", "relay", "重连"),
    ("自启", "autostart", "schtasks", "daemon", "守护", "计划任务"),
    ("沙箱", "sandbox", "powershell", "reg", "黑名单", "拦截"),
    ("行情", "akshare", "curl_cffi", "stdout", "吞掉", "量化"),
]

HOOK_MARKER = "# managed-by: agent-shared-workspace"
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Private Key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("GitHub Token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("OpenAI/API Secret Key", re.compile(r"\bsk-[A-Za-z0-9_-]{24,}\b")),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("PyPI API Token", re.compile(r"\bpypi-[A-Za-z0-9_-]{40,}\b")),
]

CONFIG_FILENAME = "workspace.config.json"
LOCK_FILENAME = ".workspace.lock"
PROJECT_DIR_RE = re.compile(r"^Project_?(\d+)_(.+)$")
_INVALID_PROJ_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
ASCII_LOWER_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _warn_stderr(msg: str) -> None:
    try:
        print(msg, file=sys.stderr)
    except UnicodeEncodeError:
        enc = getattr(sys.stderr, "encoding", None) or "utf-8"
        safe = msg.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=sys.stderr)


def resolve_workspace_root() -> Path:
    """Resolve workspace root: AGENT_WORKSPACE_ROOT > DEFAULT_WORKSPACE_ROOT > cwd."""
    override = os.environ.get("AGENT_WORKSPACE_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if DEFAULT_WORKSPACE_ROOT is not None:
        return DEFAULT_WORKSPACE_ROOT.resolve()
    return Path.cwd().resolve()


def load_workspace_config(root: Path) -> tuple[str, dict[str, str], dict[str, str]]:
    """Load language, filenames, and project layout from workspace.config.json or auto-detect."""
    cfg_path = root / CONFIG_FILENAME
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("top-level JSON must be an object")
            lang = str(data.get("lang", "zh")).lower()
            defaults = DEFAULT_FILES_EN if lang == "en" else DEFAULT_FILES_ZH
            files = dict(defaults)
            if isinstance(data.get("files"), dict):
                for key in ("agents", "board", "log", "sop", "inbox", "inbox_archive", "digest", "preferences", "index"):
                    val = data["files"].get(key)
                    if isinstance(val, str) and val.strip():
                        files[key] = val.strip()
            project_cfg = dict(DEFAULT_PROJECT_CFG)
            raw_proj = data.get("project")
            if isinstance(raw_proj, dict):
                layout = str(raw_proj.get("layout", project_cfg["layout"])).strip() or "compact"
                project_cfg["layout"] = layout
                if layout == "five_folders":
                    project_cfg["handoff_relpath"] = "04_复盘沉淀/当前状态与交接.md"
                    project_cfg["sink_relpath"] = "04_复盘沉淀/踩坑与复用经验.md"
                for key in ("prefix", "handoff_relpath", "sink_relpath"):
                    val = raw_proj.get(key)
                    if isinstance(val, str) and val.strip():
                        project_cfg[key] = val.strip()
                raw_hmode = raw_proj.get("handoff_mode")
                if isinstance(raw_hmode, str) and raw_hmode.strip().lower() in ("auto", "compact", "append"):
                    project_cfg["handoff_mode"] = raw_hmode.strip().lower()
            return lang, files, project_cfg
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _warn_stderr(f"警告: 配置文件 {cfg_path} 解析失败（{exc}），已回退默认配置。")

    if (root / DEFAULT_FILES_EN["log"]).exists() or (root / DEFAULT_FILES_EN["board"]).exists():
        if not (root / DEFAULT_FILES_ZH["log"]).exists() and not (root / DEFAULT_FILES_ZH["board"]).exists():
            return "en", dict(DEFAULT_FILES_EN), dict(DEFAULT_PROJECT_CFG)

    return "zh", dict(DEFAULT_FILES_ZH), dict(DEFAULT_PROJECT_CFG)


def load_governance_config(root: Path) -> dict[str, Any]:
    """Load optional governance thresholds and tag_policy from workspace.config.json."""
    cfg = dict(DEFAULT_GOVERNANCE_CFG)
    cfg_path = root / CONFIG_FILENAME
    if not cfg_path.is_file():
        return cfg
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return cfg
        gov = data.get("governance") if isinstance(data.get("governance"), dict) else {}
        tag_policy = gov.get("tag_policy", data.get("tag_policy", cfg["tag_policy"]))
        if isinstance(tag_policy, str) and tag_policy.strip():
            cfg["tag_policy"] = tag_policy.strip().lower()
        for num_key in ("log_warn_kb", "inbox_archive_warn_count"):
            raw_val = gov.get(num_key, cfg[num_key])
            try:
                cfg[num_key] = max(1, int(raw_val))
            except (TypeError, ValueError):
                pass
    except (OSError, json.JSONDecodeError):
        pass
    return cfg


def _resolve_inbox_archive_path(root: Path, lang: str, files: dict[str, str], inbox_path: Path) -> Path:
    custom = files.get("inbox_archive", "").strip()
    if custom:
        return root / custom
    if lang == "en":
        return inbox_path.with_name("INBOX_ARCHIVE.md")
    return inbox_path.with_name(f"{inbox_path.stem}_归档{inbox_path.suffix}")


def _resolve_digest_path(root: Path, lang: str, files: dict[str, str], board_path: Path) -> Path:
    custom = files.get("digest", "").strip()
    if custom:
        return root / custom
    if lang == "en":
        return board_path.with_name("WORKSPACE_OVERVIEW.md")
    return board_path.with_name("工作空间可读总览.md")


def _resolve_preferences_path(root: Path, lang: str, files: dict[str, str], board_path: Path) -> Path:
    custom = files.get("preferences", "").strip()
    if custom:
        return root / custom
    if lang == "en":
        return board_path.with_name("PREFERENCES.md")
    return board_path.with_name("用户工作方式与偏好记忆.md")


def _load_search_synonyms(root: Path) -> list[set[str]]:
    """Load default bilingual synonym groups merged with optional workspace.config.json search.synonyms."""
    groups: list[set[str]] = [set(g) for g in DEFAULT_SYNONYM_GROUPS]
    cfg_path = root / CONFIG_FILENAME
    if not cfg_path.is_file():
        return groups
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return groups
        search_cfg = data.get("search")
        if not isinstance(search_cfg, dict):
            return groups
        raw_syn = search_cfg.get("synonyms")
        if isinstance(raw_syn, dict):
            for k, vals in raw_syn.items():
                if not isinstance(vals, list):
                    continue
                grp = {str(k).strip().lower()} | {str(v).strip().lower() for v in vals if str(v).strip()}
                grp.discard("")
                if len(grp) >= 2:
                    groups.append(grp)
        elif isinstance(raw_syn, list):
            for row in raw_syn:
                if not isinstance(row, list):
                    continue
                grp = {str(v).strip().lower() for v in row if str(v).strip()}
                grp.discard("")
                if len(grp) >= 2:
                    groups.append(grp)
    except (OSError, json.JSONDecodeError):
        pass
    return groups


def _configure_workspace_globals(root: Path) -> None:
    """Bind module-level workspace paths and config from the resolved root."""
    global WORKSPACE_ROOT, WORKSPACE_LANG, WORKSPACE_FILES, WORKSPACE_PROJECT
    global WORKSPACE_GOVERNANCE, WORKSPACE_TAG_POLICY, WORKSPACE_LOG_WARN_KB, WORKSPACE_INBOX_ARCHIVE_WARN
    global WORKSPACE_SEARCH_SYNONYMS
    global GLOBAL_LOG, GLOBAL_BOARD, SOP_FILE, AGENTS_FILE
    global GLOBAL_INBOX, GLOBAL_INBOX_ARCHIVE, GLOBAL_DIGEST, GLOBAL_PREFERENCES, GLOBAL_INDEX, LOCK_FILE

    WORKSPACE_ROOT = root.expanduser().resolve()
    WORKSPACE_LANG, WORKSPACE_FILES, WORKSPACE_PROJECT = load_workspace_config(WORKSPACE_ROOT)
    WORKSPACE_GOVERNANCE = load_governance_config(WORKSPACE_ROOT)
    WORKSPACE_TAG_POLICY = str(WORKSPACE_GOVERNANCE["tag_policy"])
    WORKSPACE_LOG_WARN_KB = int(WORKSPACE_GOVERNANCE["log_warn_kb"])
    WORKSPACE_INBOX_ARCHIVE_WARN = int(WORKSPACE_GOVERNANCE["inbox_archive_warn_count"])
    WORKSPACE_SEARCH_SYNONYMS = _load_search_synonyms(WORKSPACE_ROOT)
    GLOBAL_LOG = WORKSPACE_ROOT / WORKSPACE_FILES["log"]
    GLOBAL_BOARD = WORKSPACE_ROOT / WORKSPACE_FILES["board"]
    SOP_FILE = WORKSPACE_ROOT / WORKSPACE_FILES["sop"]
    AGENTS_FILE = WORKSPACE_ROOT / WORKSPACE_FILES["agents"]
    GLOBAL_INBOX = WORKSPACE_ROOT / WORKSPACE_FILES["inbox"]
    GLOBAL_INBOX_ARCHIVE = _resolve_inbox_archive_path(WORKSPACE_ROOT, WORKSPACE_LANG, WORKSPACE_FILES, GLOBAL_INBOX)
    GLOBAL_DIGEST = _resolve_digest_path(WORKSPACE_ROOT, WORKSPACE_LANG, WORKSPACE_FILES, GLOBAL_BOARD)
    GLOBAL_PREFERENCES = _resolve_preferences_path(WORKSPACE_ROOT, WORKSPACE_LANG, WORKSPACE_FILES, GLOBAL_BOARD)
    GLOBAL_INDEX = (WORKSPACE_ROOT / WORKSPACE_FILES["index"]) if WORKSPACE_FILES.get("index") else None
    LOCK_FILE = WORKSPACE_ROOT / LOCK_FILENAME


WORKSPACE_ROOT: Path = Path.cwd().resolve()
WORKSPACE_LANG: str = "zh"
WORKSPACE_FILES: dict[str, str] = dict(DEFAULT_FILES_ZH)
WORKSPACE_PROJECT: dict[str, str] = dict(DEFAULT_PROJECT_CFG)
WORKSPACE_GOVERNANCE: dict[str, Any] = dict(DEFAULT_GOVERNANCE_CFG)
WORKSPACE_TAG_POLICY: str = "normalize"
WORKSPACE_LOG_WARN_KB: int = 80
WORKSPACE_INBOX_ARCHIVE_WARN: int = 10
WORKSPACE_SEARCH_SYNONYMS: list[set[str]] = [set(g) for g in DEFAULT_SYNONYM_GROUPS]
GLOBAL_LOG: Path = WORKSPACE_ROOT / DEFAULT_FILES_ZH["log"]
GLOBAL_BOARD: Path = WORKSPACE_ROOT / DEFAULT_FILES_ZH["board"]
SOP_FILE: Path = WORKSPACE_ROOT / DEFAULT_FILES_ZH["sop"]
AGENTS_FILE: Path = WORKSPACE_ROOT / DEFAULT_FILES_ZH["agents"]
GLOBAL_INBOX: Path = WORKSPACE_ROOT / DEFAULT_FILES_ZH["inbox"]
GLOBAL_INBOX_ARCHIVE: Path = _resolve_inbox_archive_path(WORKSPACE_ROOT, "zh", DEFAULT_FILES_ZH, GLOBAL_INBOX)
GLOBAL_DIGEST: Path = _resolve_digest_path(WORKSPACE_ROOT, "zh", DEFAULT_FILES_ZH, GLOBAL_BOARD)
GLOBAL_PREFERENCES: Path = _resolve_preferences_path(WORKSPACE_ROOT, "zh", DEFAULT_FILES_ZH, GLOBAL_BOARD)
GLOBAL_INDEX: Path | None = None
LOCK_FILE: Path = WORKSPACE_ROOT / LOCK_FILENAME
_configure_workspace_globals(resolve_workspace_root())


def _emit_json(command: str, ok: bool, data: dict[str, Any]) -> None:
    payload = {
        "schema_version": 1,
        "command": command,
        "workspace_root": str(WORKSPACE_ROOT),
        "ok": ok,
        **data,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# -------------------------------------------------------------
# Cross-process & Thread-safe Reentrant File Lock (stdlib only)
# -------------------------------------------------------------
class WorkspaceLock:
    """Cross-process exclusive file lock (msvcrt on Windows, fcntl on POSIX).

    Reentrant within the same (pid, thread_id, lock_path) so compound commands
    like ``handoff`` -> ``project update`` or ``inbox promote`` -> ``exp add``
    never self-deadlock while remaining mutually exclusive across threads/processes.
    """

    _held: dict[tuple[int, int, Path], tuple[int, Any]] = {}
    _guard = threading.Lock()

    def __init__(self, lock_path: Path | None = None, timeout: float | None = None) -> None:
        self.lock_path = (lock_path or LOCK_FILE).resolve()
        if timeout is None:
            env_timeout = os.environ.get("AGENT_WORKSPACE_LOCK_TIMEOUT", "10").strip()
            try:
                timeout = float(env_timeout)
            except ValueError:
                timeout = 10.0
        self.timeout = max(0.0, timeout)

    def _key(self) -> tuple[int, int, Path]:
        return (os.getpid(), threading.get_ident(), self.lock_path)

    def _is_lock_contention(self, exc: OSError) -> bool:
        if isinstance(exc, IsADirectoryError) or self.lock_path.is_dir():
            return False
        winerr = getattr(exc, "winerror", None)
        if winerr in (32, 33):  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
            return True
        if exc.errno in (errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", -1)):
            return True
        return False

    def acquire(self) -> None:
        key = self._key()
        with self._guard:
            if key in self._held:
                depth, handle = self._held[key]
                self._held[key] = (depth + 1, handle)
                return

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout

        while True:
            handle = None
            try:
                if self.lock_path.is_dir():
                    raise IsADirectoryError(errno.EISDIR, "Lock path is a directory", str(self.lock_path))
                handle = open(self.lock_path, "a+b")
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self._guard:
                    self._held[key] = (1, handle)
                return
            except OSError as exc:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                if not self._is_lock_contention(exc):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"等待工作区写锁超时（{self.timeout:.1f}s）：{self.lock_path}。"
                        "可能有其他 Agent 正在写入，请稍后重试。"
                    ) from exc
                time.sleep(0.05)

    def release(self) -> None:
        key = self._key()
        with self._guard:
            entry = self._held.get(key)
            if not entry:
                return
            depth, handle = entry
            if depth > 1:
                self._held[key] = (depth - 1, handle)
                return
            del self._held[key]

        try:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self) -> WorkspaceLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()


# -------------------------------------------------------------
# Basic Helpers
# -------------------------------------------------------------
def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via sibling temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())

        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.02 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def sanitize_table_cell(text: str) -> str:
    """Sanitize a string for safe single-line Markdown table cell embedding."""
    cleaned = re.sub(r"[\r\n]+", " ", text).strip()
    return cleaned.replace("|", "｜")


def _format_multiline_bullet(text: str) -> str:
    """Preserve multi-line field content while indenting continuation lines safely."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return "\n  ".join(lines) if lines else ""


def run_git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git"] + args,
        cwd=str(cwd or WORKSPACE_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _verify_workspace_git_repo() -> tuple[bool, str]:
    """Ensure WORKSPACE_ROOT itself is the top-level Git repository (never a parent repo)."""
    if not (WORKSPACE_ROOT / ".git").exists():
        return False, f"工作区根目录缺少独立的 .git 仓库: {WORKSPACE_ROOT}"

    top = run_git(["rev-parse", "--show-toplevel"])
    if top.returncode != 0 or not top.stdout.strip():
        return False, top.stderr.strip() or top.stdout.strip() or "git rev-parse --show-toplevel 失败"

    try:
        top_resolved = Path(top.stdout.strip()).resolve()
        ws_resolved = WORKSPACE_ROOT.resolve()
    except OSError as exc:
        return False, str(exc)

    if top_resolved != ws_resolved:
        return False, f"Git 顶层目录 ({top_resolved}) 与工作区根目录 ({ws_resolved}) 不一致，拒绝跨仓库操作"
    return True, ""


def get_dirty_files() -> tuple[bool, list[str], str]:
    """Return (is_git_repo, dirty_lines, error_message), excluding the lock file."""
    ok_repo, repo_err = _verify_workspace_git_repo()
    if not ok_repo:
        return False, [], repo_err

    res = run_git(["-c", "core.quotepath=false", "status", "--porcelain"])
    if res.returncode != 0:
        return False, [], res.stderr.strip() or res.stdout.strip()
    lines: list[str] = []
    for raw in res.stdout.splitlines():
        if not raw.strip():
            continue
        path_part = raw[3:].strip().strip('"')
        if path_part == LOCK_FILENAME or path_part.endswith("/" + LOCK_FILENAME):
            continue
        lines.append(raw)
    return True, lines, ""


def find_project_dir(proj_key: str) -> Path | None:
    """Find a Project_xxx or Projectxxx directory by number (e.g. 13, 013, P013) or substring."""
    proj_key_clean = proj_key.strip()
    m = re.match(r"^[pP]?(\d+)$", proj_key_clean)
    target_num = int(m.group(1)) if m else None

    if not WORKSPACE_ROOT.exists():
        return None

    for entry in sorted(WORKSPACE_ROOT.iterdir(), key=lambda x: x.name):
        if not entry.is_dir():
            continue
        pm = PROJECT_DIR_RE.match(entry.name)
        if not pm:
            continue
        if target_num is not None:
            if int(pm.group(1)) == target_num:
                return entry
        else:
            if proj_key_clean.lower() in entry.name.lower():
                return entry
    return None


def parse_tags(raw_tags: list[str] | None) -> list[str]:
    """Normalize tags from repeated --tag flags or comma/space-separated values into lowercase tokens."""
    if not raw_tags:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        for token in re.split(r"[,，\s]+", item.strip()):
            clean = token.strip().lstrip("#")
            if not clean:
                continue
            key = clean.lower()
            if key not in seen:
                seen.add(key)
                result.append(key)
    return result


def validate_tags(tags: list[str], policy: str | None = None) -> list[str]:
    """Validate tags against tag_policy ('normalize' warns on non-ASCII; 'ascii-lower' rejects)."""
    active_policy = (policy or WORKSPACE_TAG_POLICY).strip().lower()
    bad = [t for t in tags if not ASCII_LOWER_TAG_RE.match(t)]
    if not bad:
        return tags
    bad_str = ", ".join(f"#{t}" for t in bad)
    if active_policy == "ascii-lower":
        _warn_stderr(
            f"错误: tag_policy=ascii-lower 模式下禁止非小写英文标签 ({bad_str})；"
            "请改用全小写英文/数字/连字符标签（如 #remotion, #short-video）。"
        )
        sys.exit(1)
    _warn_stderr(f"[TAG WARN] 建议使用全小写英文标签以利跨端检索，发现非常规标签: {bad_str}")
    return tags


def extract_hashtags(text: str) -> list[str]:
    """Extract #tag tokens from markdown text without matching markdown headings."""
    tags: list[str] = []
    for match in re.finditer(r"(?:^|[\s（(\[|，,：:])#([^\s#|,，。）)\]]+)", text):
        tag = match.group(1).strip()
        if tag and not re.fullmatch(r"\d+", tag):
            tags.append(tag)
    return tags


def text_matches_tags(text: str, required_tags: list[str]) -> bool:
    if not required_tags:
        return True
    present = {t.lower() for t in extract_hashtags(text)}
    return all(req.lower() in present for req in required_tags)


# -------------------------------------------------------------
# Init Operation
# -------------------------------------------------------------
def _skeleton_docs(lang: str) -> dict[str, str]:
    if lang == "en":
        return {
            DEFAULT_FILES_EN["agents"]: """# Shared Workspace Rules

This workspace is the single source of truth for all coding agents.

## First-turn checklist
1. Read `AGENTS.md`, `WORKSPACE.md`, `NEW_PROJECT_SOP.md`, and the index table of `EXPERIENCES.md`.
2. Before debugging or adding a dependency, run `exp search` first.
3. Keep all project artifacts inside `Project_XXX_<Name>/`.
4. Before ending a task, record `handoff` (when applicable) and run `commit -m "..."`.
""",
            DEFAULT_FILES_EN["board"]: """# Workspace Board

## Projects

| ID | Directory | Status | Entry |
| --- | --- | --- | --- |
""",
            DEFAULT_FILES_EN["log"]: """# Experience & Pitfall Log

## Experience Index

### Active Entries (0)

| ID | Date | Type | Title | Location |
| --- | --- | --- | --- | --- |

## Records
""",
            DEFAULT_FILES_EN["sop"]: """# New Project SOP

1. Check `WORKSPACE.md` to ensure no duplicate project exists.
2. Create the project directory using `workspace_tool.py project new "<name>" --owner "<agent>"`.
3. Update `docs/当前状态与交接.md` via `handoff` before pausing or finishing.
4. Commit all changes via `commit -m "..."`.
""",
            DEFAULT_FILES_EN["inbox"]: "# Memory Inbox\n\n## Pending Candidates\n",
        }

    return {
        DEFAULT_FILES_ZH["agents"]: """# 共享工作空间规则

本工作空间是所有 Agent 的唯一记忆与项目协作入口。

## 启动与操作约定
1. 新建对话首轮读取 `AGENTS.md`、`全局工作台.md`、`新项目创建SOP.md` 及 `全局复用与踩坑日志.md` 的索引表。
2. 排查问题或引入新依赖前，先执行 `exp search "关键词"` 检索已有经验。
3. 所有项目产物必须落盘到对应 `Project_编号_项目名称/` 目录。
4. 阶段完成用 `handoff` 交接，新经验用 `exp add` / `exp update` 沉淀，结束前用 `commit -m "..."` 固化到 Git。
""",
        DEFAULT_FILES_ZH["board"]: """# 全局工作台

## 项目登记与接续入口

| 编号 | 目录 | 当前状态 | 接续入口 |
| --- | --- | --- | --- |
""",
        DEFAULT_FILES_ZH["log"]: """# 全局复用与踩坑日志

## 经验索引

### 现行条目（0 条）

| 编号 | 日期 | 类型 | 标题 | 位置 |
| --- | --- | --- | --- | --- |

## 记录
""",
        DEFAULT_FILES_ZH["sop"]: """# 新项目创建 SOP

1. 检查 `全局工作台.md`，确认无同目标项目。
2. 使用 `workspace_tool.py project new "<名称>" --owner "<agent>"` 建项，不手动建目录。
3. 阶段完成或暂停前使用 `handoff` 更新交接与登记表。
4. 结束前使用 `commit -m "..."` 提交工作区变更。
""",
        DEFAULT_FILES_ZH["inbox"]: "# 记忆收件箱\n\n## 当前候选\n",
    }


def cmd_init(lang: str = "zh", no_git: bool = False) -> None:
    lang = "en" if lang.lower() == "en" else "zh"
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)

    with WorkspaceLock():
        created: list[str] = []
        skipped: list[str] = []

        docs = _skeleton_docs(lang)
        for filename, content in docs.items():
            target = WORKSPACE_ROOT / filename
            if target.exists():
                skipped.append(filename)
            else:
                write_text(target, content)
                created.append(filename)

        cfg_path = WORKSPACE_ROOT / CONFIG_FILENAME
        files_map = {
            k: v
            for k, v in (DEFAULT_FILES_EN if lang == "en" else DEFAULT_FILES_ZH).items()
            if k != "index" or v
        }
        if cfg_path.exists():
            skipped.append(CONFIG_FILENAME)
        else:
            cfg_data = {"lang": lang, "files": files_map}
            write_text(cfg_path, json.dumps(cfg_data, ensure_ascii=False, indent=2) + "\n")
            created.append(CONFIG_FILENAME)

        gitignore_path = WORKSPACE_ROOT / ".gitignore"
        if not gitignore_path.exists():
            write_text(
                gitignore_path,
                f"{LOCK_FILENAME}\n**/tmp/\n**/__pycache__/\n*.pyc\n.DS_Store\n",
            )
            created.append(".gitignore")
        else:
            gi_text = read_text(gitignore_path)
            if LOCK_FILENAME not in gi_text.splitlines():
                write_text(gitignore_path, gi_text.rstrip() + f"\n{LOCK_FILENAME}\n")
                print(f"已向 .gitignore 追加 {LOCK_FILENAME}")
            skipped.append(".gitignore")

        if not no_git and not (WORKSPACE_ROOT / ".git").exists():
            res = run_git(["init"])
            if res.returncode == 0:
                run_git(["config", "core.quotepath", "false"])
                print(f"已初始化 Git 仓库: {WORKSPACE_ROOT}")
            else:
                print(f"警告: git init 失败: {res.stderr.strip()}", file=sys.stderr)

    print(f"工作空间初始化完成（语言: {lang}，目录: {WORKSPACE_ROOT}）")
    if created:
        print("新建文件: " + ", ".join(created))
    if skipped:
        print("已存在跳过: " + ", ".join(skipped))


# -------------------------------------------------------------
# EXP Operations (Read, Add, Update, Tags)
# -------------------------------------------------------------
def _normalize_exp_id(raw_id: str) -> str:
    clean = raw_id.strip().upper()
    if clean.startswith("EXP-"):
        suffix = clean[4:].strip()
        if suffix.isdigit():
            return f"EXP-{int(suffix):03d}" if len(suffix) < 3 else f"EXP-{suffix}"
        return clean
    if clean.isdigit():
        return f"EXP-{int(clean):03d}" if len(clean) < 3 else f"EXP-{clean}"
    return f"EXP-{clean}"


def _resolve_sunk_file(location: str) -> Path | None:
    """Resolve a sunk experience markdown file from an index Location cell (supports spaces in folder names)."""
    loc = location.strip()
    if not loc:
        return None
    m_proj = re.search(r"(Project_?\d+_[^`｜|]+?)(?:\s+`([^`]+)`|\s*$)", loc)
    if not m_proj:
        return None
    proj_name = m_proj.group(1).strip()
    rel_path = m_proj.group(2).strip() if m_proj.group(2) else WORKSPACE_PROJECT["sink_relpath"]

    p_dir = WORKSPACE_ROOT / proj_name
    if not p_dir.is_dir():
        m_num = re.match(r"^Project_?(\d+)_", proj_name)
        if m_num:
            alt = find_project_dir(m_num.group(1))
            if alt is not None:
                p_dir = alt
    if not p_dir.is_dir():
        return None
    return p_dir / rel_path


def _extract_exp_sections(markdown_text: str) -> dict[str, str]:
    """Extract {EXP-XXX: section_text} using exact word boundaries on EXP IDs."""
    heading_pat = re.compile(r"^###?\s+[^\n]*", re.MULTILINE)
    exp_head_pat = re.compile(r"^###?\s+(EXP-\d+)\b", re.IGNORECASE)
    headings = list(heading_pat.finditer(markdown_text))
    sections: dict[str, str] = {}
    for idx, hm in enumerate(headings):
        em = exp_head_pat.match(hm.group(0))
        if not em:
            continue
        eid = _normalize_exp_id(em.group(1))
        start = hm.start()
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(markdown_text)
        sections[eid] = markdown_text[start:end].strip()
    return sections


def _collect_sunk_sections(index_locations: dict[str, str]) -> dict[str, tuple[Path, str]]:
    """Collect {EXP-XXX: (sink_file, section_text)} across referenced sunk files."""
    sunk_map: dict[str, tuple[Path, str]] = {}
    parsed_files: dict[Path, dict[str, str]] = {}
    for eid, loc in index_locations.items():
        if "下沉" not in loc and "sunk" not in loc.lower():
            continue
        sink_file = _resolve_sunk_file(loc)
        if sink_file is None or not sink_file.is_file():
            continue
        resolved = sink_file.resolve()
        if resolved not in parsed_files:
            parsed_files[resolved] = _extract_exp_sections(read_text(sink_file))
        sec = parsed_files[resolved].get(eid)
        if sec:
            sunk_map[eid] = (sink_file, sec)
    return sunk_map


def get_max_exp_id() -> int:
    if not GLOBAL_LOG.exists():
        return 0
    content = read_text(GLOBAL_LOG)
    max_id = 0
    for pat in (r"^\|\s*EXP-(\d+)\s*\|", r"^###?\s+EXP-(\d+)\b"):
        for match in re.finditer(pat, content, re.MULTILINE):
            val = int(match.group(1))
            if val > max_id:
                max_id = val
    return max_id


def _parse_exp_log_index(log_text: str) -> dict[str, Any]:
    """Parse single-table or dual-table (Active + Anchor) EXP index without matching body tables."""
    index_match = re.search(
        r"^##\s*(?:经验索引|Experience Index)[^\n]*\n(.*?)(?=^##\s+|\Z)",
        log_text,
        re.MULTILINE | re.DOTALL,
    )
    if index_match:
        index_block = index_match.group(1)
        has_index_section = True
    else:
        body_start = re.search(r"^###?\s+EXP-\d+\b", log_text, re.MULTILINE)
        index_block = log_text[: body_start.start()] if body_start else log_text
        has_index_section = False

    active_match = re.search(
        r"^###\s*(?:现行条目|Active Entries)[^\n]*\n(.*?)(?=^###\s+|\Z)",
        index_block,
        re.MULTILINE | re.DOTALL,
    )
    anchor_match = re.search(
        r"^###\s*(?:已并入|Merged|Sunk|Anchors)[^\n]*\n(.*?)(?=^###\s+|\Z)",
        index_block,
        re.MULTILINE | re.DOTALL,
    )

    def _parse_table_rows(block: str, is_anchor: bool = False) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        for line in block.splitlines():
            m_row = re.match(r"^\|\s*(EXP-\d+)\s*\|", line)
            if not m_row:
                continue
            eid = _normalize_exp_id(m_row.group(1))
            parts = [p.strip() for p in line.split("|")]
            # 5-column active row: ['', id, date, type, title, location, ''] (len >= 7)
            # 4-column anchor row: ['', id, date, summary, location, ''] (len == 6)
            if is_anchor and len(parts) < 7:
                date_str = parts[2] if len(parts) > 2 else ""
                exp_type = "锚点"
                title_raw = parts[3] if len(parts) > 3 else ""
                location = parts[4] if len(parts) > 4 else ""
            else:
                date_str = parts[2] if len(parts) > 2 else ""
                exp_type = parts[3] if len(parts) > 3 else ""
                title_raw = parts[4] if len(parts) > 4 else ""
                location = parts[5] if len(parts) > 5 else ""
            rows.append(
                {
                    "id": eid,
                    "row": line,
                    "date": date_str,
                    "type": exp_type,
                    "title_raw": title_raw,
                    "location": location,
                }
            )
        return rows

    if active_match:
        active_rows = _parse_table_rows(active_match.group(1), is_anchor=False)
        anchor_rows = _parse_table_rows(anchor_match.group(1), is_anchor=True) if anchor_match else []
    else:
        active_rows = _parse_table_rows(index_block, is_anchor=False)
        anchor_rows = []

    m_cnt = re.search(
        r"###\s*(?:现行条目（(\d+)\s*条）|Active Entries\s*\((\d+)\))",
        index_block,
    )
    declared_count = int(m_cnt.group(1) or m_cnt.group(2)) if m_cnt else None
    all_rows = active_rows + anchor_rows

    seen_ids: set[str] = set()
    dup_ids: set[str] = set()
    for row in all_rows:
        eid = row["id"]
        if eid in seen_ids:
            dup_ids.add(eid)
        seen_ids.add(eid)

    non_sunk_ids = [
        row["id"]
        for row in active_rows
        if "下沉" not in row["location"] and "sunk" not in row["location"].lower()
    ]

    return {
        "has_index_section": has_index_section,
        "index_block": index_block,
        "declared_count": declared_count,
        "active_rows": active_rows,
        "anchor_rows": anchor_rows,
        "all_rows": all_rows,
        "dup_ids": sorted(dup_ids),
        "non_sunk_ids": non_sunk_ids,
    }


def _load_exp_entries() -> list[dict[str, Any]]:
    """Parse GLOBAL_LOG + sunk files into structured human/machine-ready EXP entries."""
    if not GLOBAL_LOG.exists():
        return []
    content = read_text(GLOBAL_LOG)
    ordered_ids: list[str] = []
    seen_ids: set[str] = set()
    rows_meta: dict[str, dict[str, str]] = {}
    index_locations: dict[str, str] = {}

    parsed_index = _parse_exp_log_index(content)
    for row in parsed_index["all_rows"]:
        eid = row["id"]
        rows_meta[eid] = {
            "row": row["row"],
            "date": row["date"],
            "type": row["type"],
            "title_raw": row["title_raw"],
            "location": row["location"],
        }
        index_locations[eid] = row["location"]
        if eid not in seen_ids:
            seen_ids.add(eid)
            ordered_ids.append(eid)

    body_sections = _extract_exp_sections(content)
    for eid in body_sections:
        if eid not in seen_ids:
            seen_ids.add(eid)
            ordered_ids.append(eid)

    sunk_sections = _collect_sunk_sections(index_locations)
    for eid in sunk_sections:
        if eid not in seen_ids:
            seen_ids.add(eid)
            ordered_ids.append(eid)

    entries: list[dict[str, Any]] = []
    for eid in ordered_ids:
        meta = rows_meta.get(eid, {})
        row_line = meta.get("row", "")
        body_sec = body_sections.get(eid, "")
        sunk_info = sunk_sections.get(eid)
        sunk_sec = sunk_info[1] if sunk_info else ""
        detail_sec = sunk_sec or body_sec

        title_raw = meta.get("title_raw", "")
        if not title_raw and detail_sec:
            first_hdr = detail_sec.splitlines()[0]
            title_raw = re.sub(rf"^###?\s+{re.escape(eid)}(?:｜\d{{4}}-\d{{2}}-\d{{2}}｜|\s*\|?\s*)", "", first_hdr).strip()
        title_clean = _strip_hashtags(title_raw) or title_raw

        tag_sources: list[str] = []
        if row_line:
            tag_sources.append(row_line)
        for sec_line in detail_sec.splitlines():
            if sec_line.startswith("### ") or sec_line.startswith("## ") or sec_line.startswith("- 标签：") or sec_line.startswith("- Tags:"):
                tag_sources.append(sec_line)
        tags = sorted({t.lower() for src in tag_sources for t in extract_hashtags(src)})

        entries.append(
            {
                "id": eid,
                "date": meta.get("date", ""),
                "type": meta.get("type", ""),
                "title": title_clean,
                "title_raw": title_raw,
                "location": meta.get("location", "正文"),
                "tags": tags,
                "row": row_line,
                "body": detail_sec,
            }
        )
    return entries


def cmd_exp_list_tags(json_output: bool = False) -> None:
    if not GLOBAL_LOG.exists():
        print(f"Error: {GLOBAL_LOG} not found.", file=sys.stderr)
        sys.exit(1)

    counts: dict[str, int] = {}
    for item in _load_exp_entries():
        for tag in item["tags"]:
            counts[tag] = counts.get(tag, 0) + 1

    sorted_tags = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
    if json_output:
        _emit_json(
            "exp search --list-tags",
            True,
            {"tags": [{"tag": k, "count": c} for k, c in sorted_tags]},
        )
        return

    if not sorted_tags:
        print("当前暂无已登记标签。使用 `exp add --tag <标签>` 为经验打标。")
        return

    print("=== 经验标签统计 ===")
    for key, cnt in sorted_tags:
        print(f"#{key} ({cnt})")


def _tokenize_bilingual(text: str) -> list[str]:
    """Tokenize mixed English/ASCII identifiers and Chinese text (2-grams) for in-memory BM25."""
    tokens: list[str] = []
    lower = text.lower()
    for raw_tok in re.findall(r"[a-z0-9][a-z0-9_-]*", lower):
        if len(raw_tok) >= 2 and not raw_tok.isdigit() and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_tok):
            tokens.append(raw_tok)
        if "-" in raw_tok or "_" in raw_tok:
            for part in re.split(r"[-_]+", raw_tok):
                if len(part) >= 2 and not part.isdigit() and part != raw_tok:
                    tokens.append(part)
    for run in re.findall(r"[\u4e00-\u9fff]+", lower):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return tokens


def _expand_query_terms(
    query: str,
    query_tokens: list[str],
    synonym_groups: list[set[str]],
) -> tuple[list[str], list[str]]:
    """Expand query tokens via bidirectional synonym groups into (direct_terms, expanded_terms)."""
    direct_terms: list[str] = []
    seen_direct: set[str] = set()
    for tok in query_tokens:
        if tok not in seen_direct:
            seen_direct.add(tok)
            direct_terms.append(tok)

    q_lower = query.lower().strip()
    expanded_terms: list[str] = []
    seen_exp: set[str] = set()

    for grp in synonym_groups:
        hit = any(tok in grp for tok in seen_direct)
        if not hit and q_lower:
            for term in grp:
                if any("\u4e00" <= ch <= "\u9fff" for ch in term) and len(term) >= 2 and term in q_lower:
                    hit = True
                    break
        if not hit:
            continue
        for syn in sorted(grp):
            cand_toks = [syn] + _tokenize_bilingual(syn)
            for ct in cand_toks:
                if ct and ct not in seen_direct and ct not in seen_exp:
                    seen_exp.add(ct)
                    expanded_terms.append(ct)
    return direct_terms, expanded_terms


def _bm25_rank_entries(
    entries: list[dict[str, Any]],
    query: str = "",
    required_tags: list[str] | None = None,
    synonym_groups: list[set[str]] | None = None,
    top: int | None = None,
) -> list[dict[str, Any]]:
    """Zero-cache in-memory BM25 + bilingual + synonym ranker over parsed EXP entries."""
    req_tags = [t.lower() for t in (required_tags or [])]
    filtered = [
        item
        for item in entries
        if not req_tags or all(req in item["tags"] for req in req_tags)
    ]
    if not filtered:
        return []

    q_clean = query.strip()
    if not q_clean:
        capped = filtered[:top] if top is not None else filtered
        return [
            {"entry": it, "score": 1.0, "matched_terms": list(req_tags)}
            for it in capped
        ]

    groups = synonym_groups if synonym_groups is not None else WORKSPACE_SEARCH_SYNONYMS
    q_tokens = _tokenize_bilingual(q_clean)
    direct_terms, expanded_terms = _expand_query_terms(q_clean, q_tokens, groups)

    doc_tfs: list[dict[str, int]] = []
    doc_lens: list[int] = []
    df: dict[str, int] = {}

    for it in filtered:
        weighted_text = "\n".join(
            [
                it["id"],
                it["id"],
                it["title"],
                it["title"],
                it["title"],
                " ".join(it["tags"]),
                " ".join(it["tags"]),
                " ".join(it["tags"]),
                it["body"],
            ]
        )
        toks = _tokenize_bilingual(weighted_text)
        tf: dict[str, int] = {}
        for tok in toks:
            tf[tok] = tf.get(tok, 0) + 1
        doc_tfs.append(tf)
        doc_lens.append(len(toks))
        for tok in tf:
            df[tok] = df.get(tok, 0) + 1

    n_docs = len(filtered)
    avgdl = (sum(doc_lens) / n_docs) if n_docs else 1.0
    if avgdl <= 0:
        avgdl = 1.0
    k1 = 1.5
    b = 0.75
    q_lower = q_clean.lower()

    ranked: list[tuple[float, int, dict[str, Any], list[str]]] = []
    for idx, it in enumerate(filtered):
        tf = doc_tfs[idx]
        dl = doc_lens[idx]
        score = 0.0
        term_hits: list[tuple[float, str]] = []

        for term in direct_terms:
            freq = tf.get(term, 0)
            if freq <= 0:
                continue
            term_df = df.get(term, 0)
            idf = math.log(1.0 + (n_docs - term_df + 0.5) / (term_df + 0.5))
            denom = freq + k1 * (1.0 - b + b * (dl / avgdl))
            t_score = idf * ((freq * (k1 + 1.0)) / denom)
            score += t_score
            term_hits.append((t_score, term))

        for term in expanded_terms:
            freq = tf.get(term, 0)
            if freq <= 0:
                continue
            term_df = df.get(term, 0)
            idf = math.log(1.0 + (n_docs - term_df + 0.5) / (term_df + 0.5))
            denom = freq + k1 * (1.0 - b + b * (dl / avgdl))
            t_score = 0.6 * idf * ((freq * (k1 + 1.0)) / denom)
            score += t_score
            term_hits.append((t_score, f"{term}(同义)"))

        term_hits.sort(key=lambda pair: (-pair[0], pair[1]))
        matched = [label for _ts, label in term_hits]

        combined_lower = "\n".join(part for part in (it["row"], it["body"]) if part).lower()
        eid_lower = it["id"].lower()
        if q_lower == eid_lower or eid_lower in q_lower:
            score += 10.0
            if it["id"] not in matched:
                matched.insert(0, it["id"])
        if q_lower in combined_lower:
            score += 3.0
            if not matched:
                matched.append(q_clean)

        if score > 0.0:
            ranked.append((score, idx, it, matched[:8]))

    ranked.sort(key=lambda row: (-row[0], row[1]))
    if top is not None:
        ranked = ranked[:top]
    return [
        {"entry": it, "score": round(sc, 4), "matched_terms": m_terms}
        for sc, _idx, it, m_terms in ranked
    ]


def cmd_exp_search(
    query: str = "",
    raw_tags: list[str] | None = None,
    list_tags: bool = False,
    json_output: bool = False,
) -> None:
    if list_tags:
        cmd_exp_list_tags(json_output=json_output)
        return

    tags = parse_tags(raw_tags)
    if not query and not tags:
        print("错误: 请至少提供检索关键词或 --tag 标签。", file=sys.stderr)
        sys.exit(1)

    if not GLOBAL_LOG.exists():
        print(f"Error: {GLOBAL_LOG} not found.", file=sys.stderr)
        sys.exit(1)

    entries = _load_exp_entries()
    ranked_hits = _bm25_rank_entries(
        entries,
        query=query,
        required_tags=tags,
        synonym_groups=WORKSPACE_SEARCH_SYNONYMS,
    )
    q_lower = query.lower()

    if json_output:
        _emit_json(
            "exp search",
            True,
            {
                "query": query,
                "tags": tags,
                "count": len(ranked_hits),
                "matches": [
                    {
                        "id": hit["entry"]["id"],
                        "date": hit["entry"]["date"],
                        "type": hit["entry"]["type"],
                        "title": hit["entry"]["title"],
                        "location": hit["entry"]["location"],
                        "tags": hit["entry"]["tags"],
                        "score": hit["score"],
                        "matched_terms": hit["matched_terms"],
                    }
                    for hit in ranked_hits
                ],
            },
        )
        return

    cond_parts: list[str] = []
    if query:
        cond_parts.append(f"关键词: '{query}'")
    if tags:
        cond_parts.append("标签: " + " ".join(f"#{t}" for t in tags))
    print(f"=== 搜索踩坑与复用经验 ({'，'.join(cond_parts)}) ===")

    for hit in ranked_hits:
        item = hit["entry"]
        row_line = item["row"]
        detail_src = item["body"]
        syn_hits = [t for t in hit["matched_terms"] if "(同义)" in t]
        if row_line:
            print(row_line)
            if syn_hits:
                print(f"  -> 关联命中: {', '.join(hit['matched_terms'][:5])} (score={hit['score']:.2f})")
            if q_lower and q_lower not in row_line.lower() and detail_src:
                snippet = "\n".join(detail_src.splitlines()[:6])
                print(f"{snippet}\n---")
        elif detail_src:
            snippet = "\n".join(detail_src.splitlines()[:10])
            print(f"\n{snippet}\n---")

    if not ranked_hits:
        print("无匹配经验条目。")
    else:
        print(f"\n共找到 {len(ranked_hits)} 条匹配记录。使用 'exp get EXP-xxx' 查看具体详情。")


def cmd_exp_recommend(
    proj_key: str | None = None,
    query: str = "",
    top: int = 5,
    json_output: bool = False,
) -> None:
    """Recommend top relevant EXP entries based on project context and/or natural-language query."""
    if not GLOBAL_LOG.exists():
        print(f"Error: {GLOBAL_LOG} not found.", file=sys.stderr)
        sys.exit(1)

    top = max(1, int(top))
    proj_dir_name = ""
    seed_parts: list[str] = []
    if proj_key:
        p_dir = find_project_dir(proj_key)
        if not p_dir:
            print(f"错误: 找不到项目 '{proj_key}'", file=sys.stderr)
            sys.exit(1)
        proj_dir_name = p_dir.name
        ctx = _extract_project_brief_context(p_dir)
        seed_parts.extend([ctx["dir"], ctx["spec_excerpt"], ctx["latest_handoff"]])
    if query.strip():
        seed_parts.append(query.strip())

    seed_text = "\n".join(part for part in seed_parts if part.strip()).strip()
    if not seed_text:
        print("错误: 请至少提供 --project 或 --query 参数用于推荐。", file=sys.stderr)
        sys.exit(1)

    entries = _load_exp_entries()
    ranked = _bm25_rank_entries(
        entries,
        query=seed_text,
        synonym_groups=WORKSPACE_SEARCH_SYNONYMS,
        top=top,
    )

    if json_output:
        _emit_json(
            "exp recommend",
            True,
            {
                "project": proj_dir_name,
                "query": query,
                "top": top,
                "count": len(ranked),
                "recommendations": [
                    {
                        "id": hit["entry"]["id"],
                        "date": hit["entry"]["date"],
                        "type": hit["entry"]["type"],
                        "title": hit["entry"]["title"],
                        "location": hit["entry"]["location"],
                        "tags": hit["entry"]["tags"],
                        "score": hit["score"],
                        "matched_terms": hit["matched_terms"],
                    }
                    for hit in ranked
                ],
            },
        )
        return

    header_bits: list[str] = []
    if proj_dir_name:
        header_bits.append(f"项目: {proj_dir_name}")
    if query.strip():
        header_bits.append(f"描述: {query.strip()}")
    print(f"=== 智能推荐历史避坑经验 ({' | '.join(header_bits)}，Top {top}) ===")
    if not ranked:
        print("暂未匹配到强相关历史经验。")
        return
    for idx, hit in enumerate(ranked, start=1):
        it = hit["entry"]
        tags_str = " ".join(f"#{t}" for t in it["tags"])
        why_str = ", ".join(hit["matched_terms"][:6])
        print(f"{idx}. [{it['id']}] {it['title']} (score={hit['score']:.2f})")
        print(f"   标签: {tags_str or '（无）'} | 位置: {it['location']}")
        if why_str:
            print(f"   命中原因: {why_str}")


def cmd_exp_get(exp_id: str, json_output: bool = False) -> None:
    exp_id = _normalize_exp_id(exp_id)

    if not GLOBAL_LOG.exists():
        print(f"Error: {GLOBAL_LOG} not found.", file=sys.stderr)
        sys.exit(1)

    content = read_text(GLOBAL_LOG)
    lines = content.splitlines()

    found_index = False
    index_row = ""
    location = None
    row_pat = re.compile(rf"^\|\s*{re.escape(exp_id)}\s*\|")
    for line in lines:
        if row_pat.match(line):
            found_index = True
            index_row = line
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 6:
                location = parts[5]
            break

    body_sections = _extract_exp_sections(content)
    found_body = False
    body_text = ""
    sunk_path_str = ""
    if exp_id in body_sections:
        found_body = True
        body_text = body_sections[exp_id]

    if not found_body and location and ("下沉" in location or "sunk" in location.lower()):
        sink_file = _resolve_sunk_file(location)
        if sink_file is not None:
            sunk_path_str = str(sink_file)
            if sink_file.is_file():
                sunk_sections = _extract_exp_sections(read_text(sink_file))
                if exp_id in sunk_sections:
                    body_text = sunk_sections[exp_id]
                    found_body = True

    if not found_index and not found_body:
        print(f"错误: 未找到经验条目 {exp_id}。", file=sys.stderr)
        sys.exit(1)

    if json_output:
        entry_meta = next((it for it in _load_exp_entries() if it["id"] == exp_id), None)
        _emit_json(
            "exp get",
            True,
            {
                "id": exp_id,
                "date": entry_meta["date"] if entry_meta else "",
                "type": entry_meta["type"] if entry_meta else "",
                "title": entry_meta["title"] if entry_meta else "",
                "location": location or "正文",
                "sunk_file": sunk_path_str,
                "tags": entry_meta["tags"] if entry_meta else [],
                "body": body_text,
            },
        )
        return

    if found_index:
        print(f"【索引登记】: {index_row}")
    if exp_id in body_sections:
        print(body_sections[exp_id])
    elif location and ("下沉" in location or "sunk" in location.lower()):
        print(f"\n该条目细节已下沉至项目文档: {location}")
        if found_body:
            print(f"\n{body_text}")
    elif found_index and not found_body:
        print(f"\n未在全局日志正文中检索到 {exp_id} 的详情。可能已归档或下沉。")


def cmd_exp_add(
    title: str,
    exp_type: str = "踩坑+复用方法",
    phenomenon: str = "",
    cause: str = "",
    solution: str = "",
    criteria: str = "",
    sink_proj: str | None = None,
    agent: str = "Agent",
    raw_tags: list[str] | None = None,
) -> str:
    if not GLOBAL_LOG.exists():
        print(f"错误: 找不到 {GLOBAL_LOG}", file=sys.stderr)
        sys.exit(1)

    combined_raw_tags = list(raw_tags or []) + extract_hashtags(title)
    tags = validate_tags(parse_tags(combined_raw_tags))
    tag_str = " ".join(f"#{t}" for t in tags)
    raw_clean_title = sanitize_table_cell(title)
    if not raw_clean_title:
        print("错误: 经验标题不能为空。", file=sys.stderr)
        sys.exit(1)

    display_title = _strip_hashtags(raw_clean_title) or raw_clean_title
    if len(display_title) > 48:
        _warn_stderr(f"[TITLE TIP] 建议标题控制在 36 字以内以保持目录表清爽（当前 {len(display_title)} 字）。")

    safe_exp_type = sanitize_table_cell(exp_type) or "踩坑+复用方法"
    safe_agent = sanitize_table_cell(agent) or "Agent"
    sink_relpath = WORKSPACE_PROJECT["sink_relpath"]

    table_header_pat = (
        r"(\|\s*(?:编号|ID)\s*\|\s*(?:日期|Date)\s*\|\s*(?:类型|Type)\s*"
        r"\|\s*(?:标题|Title)\s*\|\s*(?:位置|Location)\s*\|\s*\n\|\s*---[^\n]+\n)"
    )

    with WorkspaceLock():
        # Validate GLOBAL_LOG table header BEFORE touching any sink file so --sink is transactional.
        content = read_text(GLOBAL_LOG)
        if not re.search(table_header_pat, content):
            print("错误: 无法在全局日志中定位索引表格头！", file=sys.stderr)
            sys.exit(1)

        next_id = get_max_exp_id() + 1
        exp_tag = f"EXP-{next_id:03d}"
        today = datetime.date.today().strftime("%Y-%m-%d")

        sink_dir = find_project_dir(sink_proj) if sink_proj else None
        if sink_proj and not sink_dir:
            print(f"警告: 找不到项目 '{sink_proj}'，将直接写入全局正文。", file=sys.stderr)

        tag_meta_line = f"- 标签：{tag_str}\n" if tag_str else ""
        fmt_phen = _format_multiline_bullet(phenomenon)
        fmt_cause = _format_multiline_bullet(cause)
        fmt_sol = _format_multiline_bullet(solution)
        fmt_crit = _format_multiline_bullet(criteria)

        if sink_dir:
            p_name = sink_dir.name
            sink_file = sink_dir / sink_relpath
            location_str = sanitize_table_cell(f"下沉；{p_name} `{sink_relpath}`")

            sink_body = (
                f"### {exp_tag}｜{today}｜{display_title}\n\n"
                f"- 记录主体：{safe_agent}；类型：{safe_exp_type}\n"
                f"{tag_meta_line}"
                f"- 现象：{fmt_phen or '（无）'}\n"
                f"- 定位：{fmt_cause or '（无）'}\n"
                f"- 处理：{fmt_sol or '（无）'}\n"
                f"- 判据：{fmt_crit or '（无）'}\n"
            )
        else:
            sink_file = None
            sink_body = ""
            location_str = "正文"

        def repl_count_zh(m: re.Match[str]) -> str:
            return f"### 现行条目（{int(m.group(1)) + 1} 条）"

        def repl_count_en(m: re.Match[str]) -> str:
            return f"### Active Entries ({int(m.group(1)) + 1})"

        content, n_zh = re.subn(r"### 现行条目（(\d+)\s*条）", repl_count_zh, content, count=1)
        if n_zh == 0:
            content = re.sub(r"### Active Entries \((\d+)\)", repl_count_en, content, count=1)

        m_header = re.search(table_header_pat, content)
        assert m_header is not None

        new_row = f"| {exp_tag} | {today} | {safe_exp_type} | {display_title} | {location_str} |\n"
        pos = m_header.end()
        content = content[:pos] + new_row + content[pos:]

        if not sink_dir:
            exp_body = (
                f"### {exp_tag}｜{today}｜{display_title}\n\n"
                f"- 类型：{safe_exp_type}；记录主体：{safe_agent}。\n"
                f"{tag_meta_line}"
                f"- 现象：{fmt_phen or '待补充'}\n"
                f"- 定位：{fmt_cause or '待补充'}\n"
                f"- 处理：{fmt_sol or '待补充'}\n"
                f"- 判据：{fmt_crit or '待补充'}\n\n"
            )
            body_pat = r"(\n### EXP-\d+\b)"
            m_body = re.search(body_pat, content)
            if m_body:
                b_pos = m_body.start() + 1
                content = content[:b_pos] + exp_body + content[b_pos:]
            else:
                content = content.rstrip() + "\n\n" + exp_body

        if sink_file is not None:
            sink_file.parent.mkdir(parents=True, exist_ok=True)
            if sink_file.exists():
                old_sink = read_text(sink_file)
                write_text(sink_file, old_sink.rstrip() + "\n\n" + sink_body)
            else:
                header = f"# {sink_dir.name} 踩坑与复用经验下沉库\n\n"  # type: ignore[union-attr]
                write_text(sink_file, header + sink_body)
            print(f"详细经验已下沉写入: {sink_file}")

        write_text(GLOBAL_LOG, content)

    print(f"成功沉淀新经验记忆: {exp_tag}")
    print(f"标题: {display_title}")
    if tag_str:
        print(f"标签: {tag_str}")
    print(f"位置: {location_str}")
    return exp_tag


def cmd_exp_update(exp_id: str, note: str, agent: str = "Agent") -> None:
    exp_id = _normalize_exp_id(exp_id)

    if not GLOBAL_LOG.exists():
        print(f"错误: 找不到 {GLOBAL_LOG}", file=sys.stderr)
        sys.exit(1)

    safe_agent = sanitize_table_cell(agent) or "Agent"
    fmt_note = _format_multiline_bullet(note)
    if not fmt_note:
        print("错误: 补充内容不能为空。", file=sys.stderr)
        sys.exit(1)

    with WorkspaceLock():
        content = read_text(GLOBAL_LOG)
        today = datetime.date.today().strftime("%Y-%m-%d")

        pat = re.compile(rf"(^###?\s+{re.escape(exp_id)}\b[^\n]*\n(?:(?!^###?\s+).)*)", re.MULTILINE | re.DOTALL)
        m = pat.search(content)
        if m:
            original_section = m.group(1).rstrip()
            append_line = f"\n- 补充（{today} {safe_agent}）：{fmt_note}\n\n"
            tail = content[m.end(1) :].lstrip("\n")
            new_content = content[: m.start(1)] + original_section + (append_line if tail else append_line.rstrip() + "\n") + tail
            write_text(GLOBAL_LOG, new_content)
            print(f"成功为 {exp_id} 追加补充更新记忆。")
            return

        row_pat = re.compile(rf"^\|\s*{re.escape(exp_id)}\s*\|")
        for line in content.splitlines():
            if row_pat.match(line) and ("下沉" in line or "sunk" in line.lower()):
                parts = [p.strip() for p in line.split("|")]
                loc = parts[5] if len(parts) >= 6 else ""
                sink_file = _resolve_sunk_file(loc)
                if sink_file is not None and sink_file.exists():
                    s_content = read_text(sink_file)
                    s_m = pat.search(s_content)
                    if s_m:
                        orig_s = s_m.group(1).rstrip()
                        append_s = f"\n- 补充（{today} {safe_agent}）：{fmt_note}\n\n"
                        s_tail = s_content[s_m.end(1) :].lstrip("\n")
                        new_s_content = (
                            s_content[: s_m.start(1)]
                            + orig_s
                            + (append_s if s_tail else append_s.rstrip() + "\n")
                            + s_tail
                        )
                        write_text(sink_file, new_s_content)
                        print(f"成功在下沉文件 {sink_file} 中更新 {exp_id}。")
                        return

    print(f"未找到 {exp_id} 的正文段落，无法追加。请核对编号。", file=sys.stderr)
    sys.exit(1)


# -------------------------------------------------------------
# Inbox Operations (Stage, List, Promote, Dismiss)
# -------------------------------------------------------------
_INBOX_FIELD_STOP_LOOKAHEAD = (
    r"(?=\n(?:-\s*)?(?:"
    r"来源|Source|标签|Tags|候选内容|内容|Content|"
    r"现象|Phenomenon|定位|原因|Cause|处理|正确做法|Solution|"
    r"判据|验证|Criteria|建议归属|Suggestion|质量评分|Score|处理状态|Status"
    r")[：:]|\Z)"
)


def _normalize_inbox_id(raw_id: str) -> str:
    clean = raw_id.strip().upper()
    if clean.startswith("INBOX-"):
        suffix = clean[6:].strip()
        if suffix.isdigit():
            return f"INBOX-{int(suffix):03d}" if len(suffix) < 3 else f"INBOX-{suffix}"
        return clean
    if clean.isdigit():
        return f"INBOX-{int(clean):03d}" if len(clean) < 3 else f"INBOX-{clean}"
    return clean


def _ensure_inbox_file() -> None:
    if GLOBAL_INBOX.exists():
        return
    GLOBAL_INBOX.parent.mkdir(parents=True, exist_ok=True)
    if WORKSPACE_LANG == "en":
        skeleton = "# Memory Inbox\n\n## Pending Candidates\n"
    else:
        skeleton = "# 记忆收件箱\n\n## 当前候选\n"
    write_text(GLOBAL_INBOX, skeleton)


def get_max_inbox_id() -> int:
    max_id = 0
    for path in (GLOBAL_INBOX, GLOBAL_INBOX_ARCHIVE):
        if not path.exists():
            continue
        content = read_text(path)
        for match in re.finditer(r"^##\s+INBOX-(\d+)\b", content, re.MULTILINE):
            val = int(match.group(1))
            if val > max_id:
                max_id = val
    return max_id


def _parse_inbox_sections(content: str) -> list[dict[str, str]]:
    """Split inbox markdown into candidate sections (supports INBOX-XXX and legacy dated headings)."""
    sections: list[dict[str, str]] = []
    heading_pat = re.compile(r"^(##\s+(?:INBOX-\d+\b|\d{4}-\d{2}-\d{2}_)[^\n]*)", re.MULTILINE)
    matches = list(heading_pat.finditer(content))
    for idx, m in enumerate(matches):
        start = m.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(content)
        block = content[start:end].strip()
        header = m.group(1).strip()

        id_match = re.match(r"^##\s+(INBOX-\d+)\b", header)
        item_id = id_match.group(1) if id_match else f"LEGACY-{idx + 1:03d}"

        status_match = re.search(r"^(?:处理状态|Status)[：:]\s*(.+)$", block, re.MULTILINE)
        status_raw = status_match.group(1).strip() if status_match else "待巡检"
        if "已提升" in status_raw or "promoted" in status_raw.lower():
            status_kind = "promoted"
        elif (
            "已合并" in status_raw
            or "已降级" in status_raw
            or "已删除" in status_raw
            or "已驳回" in status_raw
            or "dismissed" in status_raw.lower()
        ):
            status_kind = "closed"
        else:
            status_kind = "pending"

        sections.append(
            {
                "id": item_id,
                "header": header,
                "status_raw": status_raw,
                "status_kind": status_kind,
                "block": block,
                "start": str(start),
                "end": str(end),
            }
        )
    return sections


def cmd_inbox_add(
    title: str,
    source: str = "Agent",
    raw_tags: list[str] | None = None,
    suggestion: str = "",
    phenomenon: str = "",
    cause: str = "",
    solution: str = "",
    criteria: str = "",
    content_note: str = "",
) -> str:
    tags = validate_tags(parse_tags(raw_tags))
    tag_str = " ".join(f"#{t}" for t in tags)
    display_title = sanitize_table_cell(title)
    if not display_title:
        print("错误: 候选标题不能为空。", file=sys.stderr)
        sys.exit(1)

    if tags:
        existing_tags = {t.lower() for t in extract_hashtags(display_title)}
        missing_tags = [f"#{t}" for t in tags if t.lower() not in existing_tags]
        if missing_tags:
            display_title = f"{display_title} {' '.join(missing_tags)}"

    safe_source = sanitize_table_cell(source) or "Agent"

    with WorkspaceLock():
        _ensure_inbox_file()
        next_id = get_max_inbox_id() + 1
        inbox_id = f"INBOX-{next_id:03d}"
        today = datetime.date.today().strftime("%Y-%m-%d")

        lines = [
            f"## {inbox_id}｜{today}｜{display_title}",
            "",
            f"来源：{safe_source}",
        ]
        if tag_str:
            lines.append(f"标签：{tag_str}")
        if content_note.strip():
            lines.extend(["", "候选内容：", "", content_note.strip()])
        if phenomenon.strip():
            lines.append(f"现象：{phenomenon.strip()}")
        if cause.strip():
            lines.append(f"定位：{cause.strip()}")
        if solution.strip():
            lines.append(f"处理：{solution.strip()}")
        if criteria.strip():
            lines.append(f"判据：{criteria.strip()}")
        if suggestion.strip():
            lines.append(f"建议归属：{suggestion.strip()}")
        lines.append("处理状态：待巡检")

        entry_text = "\n".join(lines) + "\n"
        old = read_text(GLOBAL_INBOX).rstrip()
        write_text(GLOBAL_INBOX, old + "\n\n" + entry_text)

    print(f"已暂存记忆候选: {inbox_id}")
    print(f"标题: {display_title}")
    if tag_str:
        print(f"标签: {tag_str}")
    print(f"文件: {GLOBAL_INBOX}")
    return inbox_id


def cmd_inbox_list(status_filter: str = "all", json_output: bool = False) -> None:
    if not GLOBAL_INBOX.exists():
        if json_output:
            _emit_json(
                "inbox list",
                True,
                {"status_filter": status_filter, "count": 0, "items": [], "exists": False},
            )
            return
        print(f"收件箱文件不存在: {GLOBAL_INBOX}")
        return
    content = read_text(GLOBAL_INBOX)
    items = _parse_inbox_sections(content)
    filtered = [
        it
        for it in items
        if status_filter == "all"
        or (status_filter == "pending" and it["status_kind"] == "pending")
        or (status_filter == "promoted" and it["status_kind"] == "promoted")
        or (status_filter in ("dismissed", "closed") and it["status_kind"] == "closed")
    ]

    if json_output:
        _emit_json(
            "inbox list",
            True,
            {
                "status_filter": status_filter,
                "count": len(filtered),
                "items": [
                    {
                        "id": it["id"],
                        "title": it["header"].lstrip("# ").strip(),
                        "status_raw": it["status_raw"],
                        "status_kind": it["status_kind"],
                        "tags": sorted({t.lower() for t in extract_hashtags(it["block"])}),
                    }
                    for it in filtered
                ],
            },
        )
        return

    print(f"=== 记忆收件箱 ({GLOBAL_INBOX}) [筛选: {status_filter}] ===")
    if not filtered:
        print("暂无匹配的收件箱候选条目。")
        return
    for it in filtered:
        title_line = it["header"].lstrip("# ").strip()
        print(f"- [{it['id']}] {title_line} | 状态: {it['status_raw']}")
    print(f"\n共 {len(filtered)} 条记录。")


def _extract_inbox_field(block: str, labels: tuple[str, ...]) -> str:
    for label in labels:
        m = re.search(
            rf"^(?:-\s*)?{re.escape(label)}[：:][ \t]*(.*?){_INBOX_FIELD_STOP_LOOKAHEAD}",
            block,
            re.MULTILINE | re.DOTALL,
        )
        if m:
            val = m.group(1).strip()
            if val:
                return val
    return ""


def _extract_candidate_body(block: str) -> str:
    m = re.search(
        rf"^(?:-\s*)?(?:候选内容|内容|Content)[：:][ \t]*\n?(.*?){_INBOX_FIELD_STOP_LOOKAHEAD}",
        block,
        re.MULTILINE | re.DOTALL,
    )
    if not m:
        return ""
    lines = [ln.strip() for ln in m.group(1).splitlines() if ln.strip()]
    return "\n".join(lines)


def _strip_hashtags(text: str) -> str:
    cleaned = re.sub(r"(?:^|[\s（(\[|，,：:])#[^\s#|,，。）\]]+", "", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_inbox_id_list(raw_ids: str | list[str]) -> list[str]:
    raw_list = [raw_ids] if isinstance(raw_ids, str) else list(raw_ids)
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        for tok in re.split(r"[,，\s]+", item.strip()):
            if not tok:
                continue
            nid = _normalize_inbox_id(tok)
            if nid not in seen:
                seen.add(nid)
                result.append(nid)
    return result


def _append_inbox_blocks_to_sink(sink_proj: str, blocks: list[tuple[str, str]], exp_ref: str) -> Path | None:
    sink_dir = find_project_dir(sink_proj)
    if not sink_dir:
        _warn_stderr(f"警告: 找不到下沉目标项目 '{sink_proj}'，跳过项目下沉。")
        return None
    sink_relpath = WORKSPACE_PROJECT["sink_relpath"]
    sink_file = sink_dir / sink_relpath
    sink_file.parent.mkdir(parents=True, exist_ok=True)
    today = datetime.date.today().strftime("%Y-%m-%d")

    rendered = [f"<!-- 源自 {nid}（{today}，关联 {exp_ref}） -->\n{blk.strip()}" for nid, blk in blocks]
    addition = "\n\n---\n\n".join(rendered) + "\n"
    if sink_file.exists():
        old = read_text(sink_file).rstrip()
        write_text(sink_file, old + "\n\n" + addition)
    else:
        header = f"# {sink_dir.name} 踩坑与复用经验下沉库\n\n关联全局经验：`{exp_ref}`\n\n"
        write_text(sink_file, header + addition)
    print(f"完整配方已下沉写入: {sink_file}")
    return sink_file


def _update_inbox_status_blocks(content: str, updates: list[tuple[dict[str, str], str]]) -> str:
    new_content = content
    for target, new_status_line in sorted(updates, key=lambda pair: int(pair[0]["start"]), reverse=True):
        block = target["block"]
        if re.search(r"^(?:处理状态|Status)[：:].*$", block, re.MULTILINE):
            updated_block = re.sub(
                r"^(?:处理状态|Status)[：:].*$",
                lambda _m: new_status_line,
                block,
                count=1,
                flags=re.MULTILINE,
            )
        else:
            updated_block = block.rstrip() + f"\n{new_status_line}"
        start = int(target["start"])
        end = int(target["end"])
        tail = new_content[end:].lstrip("\n")
        sep = "\n\n" if tail else "\n"
        new_content = new_content[:start] + updated_block.rstrip() + sep + tail
    return new_content.rstrip() + "\n"


def cmd_inbox_promote(
    inbox_ids: str | list[str],
    exp_type: str = "踩坑+复用方法",
    sink_proj: str | None = None,
    agent: str = "Agent",
    title_override: str | None = None,
    raw_tags: list[str] | None = None,
    merge_into: str | None = None,
) -> str:
    norm_ids = _normalize_inbox_id_list(inbox_ids)
    if not norm_ids:
        print("错误: 请至少指定一个收件箱条目编号（如 INBOX-001）。", file=sys.stderr)
        sys.exit(1)
    if not GLOBAL_INBOX.exists():
        print(f"错误: 找不到收件箱文件 {GLOBAL_INBOX}", file=sys.stderr)
        sys.exit(1)

    with WorkspaceLock():
        content = read_text(GLOBAL_INBOX)
        items = _parse_inbox_sections(content)
        by_id = {it["id"]: it for it in items}

        targets: list[dict[str, str]] = []
        for nid in norm_ids:
            target = by_id.get(nid)
            if not target:
                print(f"错误: 在收件箱中找不到条目 {nid}", file=sys.stderr)
                sys.exit(1)
            if target["status_kind"] == "promoted":
                print(f"错误: {nid} 已提升（{target['status_raw']}），跳过重复提升。", file=sys.stderr)
                sys.exit(1)
            if target["status_kind"] == "closed":
                print(f"错误: {nid} 已关闭/驳回（{target['status_raw']}），无法提升。", file=sys.stderr)
                sys.exit(1)
            targets.append(target)

        if raw_tags is not None:
            tags = validate_tags(parse_tags(raw_tags))
        else:
            collected_tags: list[str] = []
            for t in targets:
                collected_tags.extend(extract_hashtags(t["block"]))
            tags = validate_tags(parse_tags(collected_tags))

        clean_titles: list[str] = []
        phenomena: list[str] = []
        causes: list[str] = []
        solutions: list[str] = []
        criterias: list[str] = []
        sources: list[str] = []

        for t in targets:
            nid = t["id"]
            block = t["block"]
            raw_title = re.sub(
                rf"^##\s+{re.escape(nid)}(?:｜\d{{4}}-\d{{2}}-\d{{2}}｜|\s+)",
                "",
                t["header"],
            ).strip()
            clean_titles.append(_strip_hashtags(raw_title) or raw_title)

            ph = _extract_inbox_field(block, ("现象", "Phenomenon"))
            ca = _extract_inbox_field(block, ("定位", "原因", "Cause"))
            so = _extract_inbox_field(block, ("处理", "正确做法", "Solution"))
            cr = _extract_inbox_field(block, ("判据", "验证", "Criteria"))
            sr = _extract_inbox_field(block, ("来源", "Source"))
            cb = _extract_candidate_body(block)
            if cb:
                if not so:
                    so = cb
                elif cb not in so:
                    so = f"{so}\n补充内容：{cb}"
            if not ph and sr:
                ph = f"来自收件箱 {nid}（{sr}）"

            prefix = f"[{nid}] " if len(targets) > 1 else ""
            if ph:
                phenomena.append(f"{prefix}{ph}")
            if ca:
                causes.append(f"{prefix}{ca}")
            if so:
                solutions.append(f"{prefix}{so}")
            if cr:
                criterias.append(f"{prefix}{cr}")
            if sr and sr not in sources:
                sources.append(sr)

        effective_agent = agent if agent != "Agent" else (", ".join(sources) if sources else agent)
        today = datetime.date.today().strftime("%Y-%m-%d")

        if merge_into:
            target_exp = _normalize_exp_id(merge_into)
            sink_file = (
                _append_inbox_blocks_to_sink(sink_proj, [(t["id"], t["block"]) for t in targets], target_exp)
                if sink_proj
                else None
            )
            summary_bits = [f"并入收件箱条目 {', '.join(norm_ids)}：{'；'.join(clean_titles)}"]
            if solutions:
                summary_bits.append(f"处理要点：{'；'.join(solutions)}")
            sink_dir = find_project_dir(sink_proj) if (sink_file and sink_proj) else None
            if sink_dir:
                summary_bits.append(f"完整详情已下沉：{sink_dir.name}/{WORKSPACE_PROJECT['sink_relpath']}")
            cmd_exp_update(target_exp, " | ".join(summary_bits), agent=effective_agent)

            sink_suffix = f" + 下沉 {sink_dir.name}" if sink_dir else ""
            status_line = f"处理状态：已提升（并入 {target_exp}{sink_suffix}，{today}）"
            new_content = _update_inbox_status_blocks(content, [(t, status_line) for t in targets])
            write_text(GLOBAL_INBOX, new_content)
            print(f"成功将 {', '.join(norm_ids)} 并入已有经验: {target_exp}")
            return target_exp

        if len(targets) == 1:
            final_title = (title_override or clean_titles[0]).strip()
            exp_id = cmd_exp_add(
                title=final_title,
                exp_type=exp_type,
                phenomenon="；".join(phenomena),
                cause="；".join(causes),
                solution="；".join(solutions),
                criteria="；".join(criterias),
                sink_proj=sink_proj,
                agent=effective_agent,
                raw_tags=tags or None,
            )
            status_line = f"处理状态：已提升（{exp_id}，{today}）"
            new_content = _update_inbox_status_blocks(content, [(targets[0], status_line)])
            write_text(GLOBAL_INBOX, new_content)
            print(f"成功将 {norm_ids[0]} 提升为正式经验: {exp_id}")
            return exp_id

        final_title = (title_override or f"{clean_titles[0]}（合并 {len(targets)} 项）").strip()
        sink_dir = find_project_dir(sink_proj) if sink_proj else None
        solution_text = "；".join(solutions)
        if sink_dir:
            rel_s = WORKSPACE_PROJECT["sink_relpath"]
            note = f"完整原始配方（{', '.join(norm_ids)}）已下沉至 {sink_dir.name}/{rel_s}"
            solution_text = f"{solution_text}；{note}" if solution_text else note

        exp_id = cmd_exp_add(
            title=final_title,
            exp_type=exp_type,
            phenomenon="；".join(phenomena),
            cause="；".join(causes),
            solution=solution_text,
            criteria="；".join(criterias),
            sink_proj=None,
            agent=effective_agent,
            raw_tags=tags or None,
        )
        if sink_dir and sink_proj:
            _append_inbox_blocks_to_sink(sink_proj, [(t["id"], t["block"]) for t in targets], exp_id)
            status_line = f"处理状态：已提升（合并入 {exp_id} + 下沉 {sink_dir.name}，{today}）"
        else:
            status_line = f"处理状态：已提升（合并入 {exp_id}，{today}）"

        new_content = _update_inbox_status_blocks(content, [(t, status_line) for t in targets])
        write_text(GLOBAL_INBOX, new_content)

    print(f"成功将 {', '.join(norm_ids)} 合并提升为正式经验: {exp_id}")
    return exp_id


def cmd_inbox_archive(dry_run: bool = False) -> None:
    """Archive promoted/dismissed inbox items into a sibling archive markdown file."""
    if not GLOBAL_INBOX.exists():
        print(f"收件箱文件不存在: {GLOBAL_INBOX}")
        return

    with WorkspaceLock():
        content = read_text(GLOBAL_INBOX)
        items = _parse_inbox_sections(content)
        to_archive = [it for it in items if it["status_kind"] in ("promoted", "closed")]
        keep = [it for it in items if it["status_kind"] == "pending"]

        if not to_archive:
            print("没有需要归档的已处理收件箱条目。")
            return

        archived_ids = [it["id"] for it in to_archive]
        if dry_run:
            print(f"[DRY-RUN] 可归档 {len(to_archive)} 条已处理条目 -> {GLOBAL_INBOX_ARCHIVE}")
            print("条目清单: " + ", ".join(archived_ids))
            print(f"归档后保留待巡检条目: {len(keep)} 条")
            return

        first_start = int(items[0]["start"]) if items else len(content)
        preamble = content[:first_start].rstrip()
        if not preamble:
            preamble = "# Memory Inbox\n\n## Pending Candidates" if WORKSPACE_LANG == "en" else "# 记忆收件箱\n\n## 当前候选"

        if keep:
            new_inbox = preamble + "\n\n" + "\n\n".join(it["block"].strip() for it in keep) + "\n"
        else:
            new_inbox = preamble + "\n"

        archive_body = "\n\n".join(it["block"].strip() for it in to_archive) + "\n"
        if GLOBAL_INBOX_ARCHIVE.exists():
            old_arc = read_text(GLOBAL_INBOX_ARCHIVE).rstrip()
            new_arc = old_arc + "\n\n" + archive_body
        else:
            arc_title = "# Memory Inbox Archive" if WORKSPACE_LANG == "en" else "# 记忆收件箱归档"
            arc_note = (
                "Archived promoted/dismissed inbox items (IDs remain reserved to avoid collisions)."
                if WORKSPACE_LANG == "en"
                else "说明：本文件存放已提升（promoted）或已驳回（dismissed）的历史收件箱条目，保留 `INBOX-XXX` 标题以防编号撞车。"
            )
            new_arc = f"{arc_title}\n\n{arc_note}\n\n{archive_body}"

        write_text(GLOBAL_INBOX_ARCHIVE, new_arc)
        write_text(GLOBAL_INBOX, new_inbox)

    print(f"已归档 {len(to_archive)} 条收件箱历史条目 -> {GLOBAL_INBOX_ARCHIVE}")
    print("归档编号: " + ", ".join(archived_ids))
    print(f"当前收件箱保留待巡检条目: {len(keep)} 条")


def cmd_inbox_dismiss(inbox_id: str, reason: str = "") -> None:
    norm_id = _normalize_inbox_id(inbox_id)
    if not GLOBAL_INBOX.exists():
        print(f"错误: 找不到收件箱文件 {GLOBAL_INBOX}", file=sys.stderr)
        sys.exit(1)

    with WorkspaceLock():
        content = read_text(GLOBAL_INBOX)
        items = _parse_inbox_sections(content)
        target = next((it for it in items if it["id"] == norm_id), None)
        if not target:
            print(f"错误: 在收件箱中找不到条目 {norm_id}", file=sys.stderr)
            sys.exit(1)
        if target["status_kind"] != "pending":
            print(f"错误: {norm_id} 当前状态为「{target['status_raw']}」，仅待巡检条目可驳回。", file=sys.stderr)
            sys.exit(1)

        today = datetime.date.today().strftime("%Y-%m-%d")
        reason_clean = re.sub(r"[\r\n]+", " ", reason).strip()
        suffix = f"：{reason_clean}" if reason_clean else ""
        new_status_line = f"处理状态：已驳回（{today}{suffix}）"
        block = target["block"]
        if re.search(r"^(?:处理状态|Status)[：:].*$", block, re.MULTILINE):
            updated_block = re.sub(
                r"^(?:处理状态|Status)[：:].*$",
                lambda _m: new_status_line,
                block,
                count=1,
                flags=re.MULTILINE,
            )
        else:
            updated_block = block.rstrip() + f"\n{new_status_line}"

        start = int(target["start"])
        end = int(target["end"])
        tail = content[end:].lstrip("\n")
        sep = "\n\n" if tail else "\n"
        new_content = content[:start] + updated_block.rstrip() + sep + tail
        write_text(GLOBAL_INBOX, new_content.rstrip() + "\n")

    print(f"已驳回收件箱条目: {norm_id}（{new_status_line}）")


# -------------------------------------------------------------
# Project Operations (Read, New, Update, Handoff)
# -------------------------------------------------------------
def _validate_project_name(raw_name: str) -> str:
    clean = raw_name.strip()
    if not clean or clean in {".", ".."} or clean.endswith("."):
        print(f"错误: 非法项目名称 {raw_name!r}（名称不能为空或 '.' / '..'）。", file=sys.stderr)
        sys.exit(1)
    if _INVALID_PROJ_NAME_RE.search(clean):
        print(
            f"错误: 非法项目名称 {raw_name!r}（不能包含路径分隔符、控制字符或 Windows 保留字符 :*?\"<>|）。",
            file=sys.stderr,
        )
        sys.exit(1)
    return clean


def get_max_project_id() -> int:
    max_id = 0
    if not WORKSPACE_ROOT.exists():
        return 0
    for entry in WORKSPACE_ROOT.iterdir():
        if entry.is_dir():
            m = PROJECT_DIR_RE.match(entry.name)
            if m:
                num = int(m.group(1))
                if num > max_id:
                    max_id = num
    return max_id


def cmd_project_list(json_output: bool = False) -> None:
    projects: list[tuple[int, str, str]] = []
    if WORKSPACE_ROOT.exists():
        for entry in sorted(WORKSPACE_ROOT.iterdir(), key=lambda x: x.name):
            if entry.is_dir():
                m = PROJECT_DIR_RE.match(entry.name)
                if m:
                    pid = int(m.group(1))
                    mtime = datetime.datetime.fromtimestamp(entry.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                    projects.append((pid, entry.name, mtime))

    sorted_projs = sorted(projects, key=lambda x: (x[0], x[1]))
    max_pid = get_max_project_id()
    if json_output:
        _emit_json(
            "project list",
            True,
            {
                "count": len(sorted_projs),
                "max_id": f"P{max_pid:03d}",
                "projects": [
                    {"id": f"P{pid:03d}", "num": pid, "dir": name, "updated_at": mtime}
                    for pid, name, mtime in sorted_projs
                ],
            },
        )
        return

    print(f"{'编号':<6} {'目录名':<45} {'更新时间'}")
    print("-" * 75)
    for pid, name, mtime in sorted_projs:
        print(f"P{pid:03d}   {name:<45} {mtime}")
    print(f"\n当前共 {len(sorted_projs)} 个项目，最大编号: P{max_pid:03d}")


def cmd_project_new(name: str, owner: str = "Agent") -> None:
    clean_name = _validate_project_name(name)
    safe_owner = sanitize_table_cell(owner) or "Agent"

    with WorkspaceLock():
        next_id = get_max_project_id() + 1
        prefix = WORKSPACE_PROJECT["prefix"]
        layout = WORKSPACE_PROJECT["layout"]
        handoff_relpath = WORKSPACE_PROJECT["handoff_relpath"]
        dir_name = f"{prefix}{next_id:03d}_{clean_name}"
        proj_dir = WORKSPACE_ROOT / dir_name

        if proj_dir.exists():
            print(f"错误: 目标目录 {proj_dir} 已存在！", file=sys.stderr)
            sys.exit(1)

        today = datetime.date.today().strftime("%Y-%m-%d")

        if layout == "five_folders":
            for sub in ("00_项目说明", "01_输入资料", "02_过程文件", "03_交付成果", "04_复盘沉淀"):
                (proj_dir / sub).mkdir(parents=True, exist_ok=True)

            spec_content = f"""# {dir_name}

- 目标：
- 开始日期：{today}
- 负责人或执行主体：{safe_owner}
- 当前状态：进行中
- 输入来源：
- 交付内容：
- 明确不做/不改的边界：
"""
            write_text(proj_dir / "00_项目说明" / "项目说明.md", spec_content)

            retro_content = f"""# {dir_name} 复盘

- 已完成：
- 未完成/待跟进：
- 踩坑：
- 下次检查点：
"""
            write_text(proj_dir / "04_复盘沉淀" / "复盘.md", retro_content)
            entry_col = sanitize_table_cell(f"`00_项目说明/项目说明.md` → `{handoff_relpath}`")
        else:
            proj_dir.mkdir(parents=True)
            (proj_dir / "docs").mkdir()
            (proj_dir / "output").mkdir()
            (proj_dir / "tmp").mkdir()

            readme_content = f"""# {clean_name}

- 项目编号：{prefix}{next_id:03d}
- 目标与范围：
- 负责人或执行主体：{safe_owner}
- 当前状态：进行中
- 启动日期：{today}
- 启动前检查：已阅读 `{WORKSPACE_FILES['agents']}`、`{WORKSPACE_FILES['board']}`、`{WORKSPACE_FILES['sop']}` 全文及 `{WORKSPACE_FILES['log']}` 经验索引
- 相关经验：暂无
- 主要目录与文件：
  - `docs/`: 状态交接与过程方案
  - `output/`: 构建产物与交付件
  - `tmp/`: 过程临时数据
- 验证与交付标准：
"""
            write_text(proj_dir / "README.md", readme_content)
            entry_col = sanitize_table_cell(f"`README.md` → `{handoff_relpath}`")

        handoff_file = proj_dir / handoff_relpath
        handoff_file.parent.mkdir(parents=True, exist_ok=True)
        if WORKSPACE_PROJECT.get("handoff_mode", "auto") == "compact":
            _ensure_archive_index(handoff_file.parent / "交接归档")
            current_block = _render_current_block(
                agent=safe_owner,
                now_str=f"{today} 00:00",
                status="进行中：初始化建项",
                done="项目目录、README 与交接入口已建立",
                evidence="`README.md`",
                todo="开始业务需求分析与一手事实核验",
            )
            write_text(handoff_file, _render_current_document(dir_name, current_block))
        else:
            handoff_content = f"""# 当前状态与交接

- 项目：{dir_name}
- 记录主体：{safe_owner}
- 创建时间：{today}

## 1. 当前目标与范围
- 待补充

## 2. 已完成工作与一手证据
- 基础目录结构已按 SOP 初始化完成。

## 3. 未完成与下一步
- 开始业务需求分析与一手事实核验。
"""
            write_text(handoff_file, handoff_content)

        if GLOBAL_BOARD.exists():
            board_content = read_text(GLOBAL_BOARD)
            new_row = f"| {next_id:03d} | {dir_name} | 进行中：初始化建项 | {entry_col} |\n"
            pattern = r"(\|\s*\d{3,}\s*\|\s*Project_?\d+_[^\n]+\n)"
            matches = list(re.finditer(pattern, board_content))
            if matches:
                insert_pos = matches[-1].end()
                updated_board = board_content[:insert_pos] + new_row + board_content[insert_pos:]
            else:
                header = re.search(
                    r"\|\s*(?:编号|ID)\s*\|\s*(?:目录|Directory)\s*\|\s*(?:当前状态|Status)\s*\|\s*(?:接续入口|Entry)\s*\|\n\|\s*---[^\n]+\n",
                    board_content,
                )
                if header:
                    insert_pos = header.end()
                    updated_board = board_content[:insert_pos] + new_row + board_content[insert_pos:]
                else:
                    updated_board = (
                        board_content.rstrip()
                        + "\n\n## 进行中与近期项目登记\n\n"
                        + "| 编号 | 目录 | 当前状态 | 接续入口 |\n"
                        + "| --- | --- | --- | --- |\n"
                        + new_row
                    )
            write_text(GLOBAL_BOARD, updated_board)
            print(f"已自动登记到 {GLOBAL_BOARD.name} 项目登记表。")

        _sync_project_index_on_new(dir_name, next_id, today)

    print(f"成功创建新项目：{dir_name}")
    print(f"路径: {proj_dir}")


def _sync_project_index_on_new(dir_name: str, next_id: int, today: str) -> bool:
    """Sync GLOBAL_INDEX (if configured and present) when creating a project via project new."""
    if GLOBAL_INDEX is None or not GLOBAL_INDEX.is_file():
        return False
    text = read_text(GLOBAL_INDEX)
    prefix = WORKSPACE_PROJECT["prefix"]
    max_badge = f"`{prefix}{next_id:03d}`"
    total_projs = sum(
        1
        for entry in WORKSPACE_ROOT.iterdir()
        if entry.is_dir() and PROJECT_DIR_RE.match(entry.name)
    )

    updated = re.sub(
        r"^更新日期[：:].*$",
        lambda _m: f"更新日期：{today}",
        text,
        count=1,
        flags=re.MULTILINE,
    )
    updated = re.sub(
        r"^(-\s*当前最大项目编号[：:]\s*)(?:`[^`\n]+`|Project_?\d+)",
        lambda m: f"{m.group(1)}{max_badge}",
        updated,
        count=1,
        flags=re.MULTILINE,
    )
    updated = re.sub(
        r"^(-\s*当前项目总数[：:]\s*)\d+",
        lambda m: f"{m.group(1)}{total_projs}",
        updated,
        count=1,
        flags=re.MULTILINE,
    )

    if dir_name not in updated:
        m_rec = re.search(
            r"(^-\s*最近新增[：:]\s*(?:\n[ \t]+-\s+[^\n]*)*)",
            updated,
            re.MULTILINE,
        )
        if m_rec:
            pos = m_rec.end()
            updated = updated[:pos] + f"\n  - `{dir_name}`" + updated[pos:]
        else:
            updated = updated.rstrip() + f"\n\n- `{dir_name}`\n"

    if updated != text:
        write_text(GLOBAL_INDEX, updated)
        print(f"已同步更新项目索引: {GLOBAL_INDEX.name}")
        return True
    return False


def cmd_project_update(proj_key: str, status: str, entry: str | None = None) -> None:
    safe_status = sanitize_table_cell(status)
    safe_entry = sanitize_table_cell(entry) if entry is not None else None

    with WorkspaceLock():
        p_dir = find_project_dir(proj_key)
        if not p_dir:
            print(f"错误: 找不到项目 '{proj_key}'", file=sys.stderr)
            sys.exit(1)

        m = PROJECT_DIR_RE.match(p_dir.name)
        num_str = f"{int(m.group(1)):03d}" if m else ""

        for meta_rel in ("README.md", "00_项目说明/项目说明.md"):
            meta_file = p_dir / meta_rel
            if meta_file.exists():
                r_text = read_text(meta_file)
                new_r_text = re.sub(
                    r"-\s*(?:\*\*)?(?:当前状态|Status)(?:\*\*)?[：:]\s*[^\n]+",
                    lambda _m: f"- 当前状态：{safe_status}",
                    r_text,
                )
                if new_r_text != r_text:
                    write_text(meta_file, new_r_text)
                    print(f"已更新 {p_dir.name}/{meta_rel} 中的当前状态。")

        if GLOBAL_BOARD.exists() and num_str:
            b_text = read_text(GLOBAL_BOARD)
            row_pat = rf"(\|\s*{re.escape(num_str)}\s*\|\s*{re.escape(p_dir.name)}\s*\|)([^|]+)(\|)([^|]+)(\|)"
            m_row = re.search(row_pat, b_text)
            if m_row:
                new_entry_col = f" {safe_entry} " if safe_entry else m_row.group(4)
                b_text = re.sub(
                    row_pat,
                    lambda m_r: f"{m_r.group(1)} {safe_status} {m_r.group(3)}{new_entry_col}{m_r.group(5)}",
                    b_text,
                    count=1,
                )
                write_text(GLOBAL_BOARD, b_text)
                print(f"已同步更新 {GLOBAL_BOARD.name} 登记表状态。")
            else:
                header = re.search(
                    r"\|\s*(?:编号|ID)\s*\|\s*(?:目录|Directory)\s*\|\s*(?:当前状态|Status)\s*\|\s*(?:接续入口|Entry)\s*\|\n\|\s*---[^\n]+\n",
                    b_text,
                )
                if header:
                    default_entry = safe_entry if safe_entry else sanitize_table_cell(f"`{WORKSPACE_PROJECT['handoff_relpath']}`")
                    new_row = f"| {num_str} | {p_dir.name} | {safe_status} | {default_entry} |\n"
                    matches = list(re.finditer(r"(\|\s*\d{3,}\s*\|\s*Project_?\d+_[^\n]+\n)", b_text))
                    pos = matches[-1].end() if matches else header.end()
                    write_text(GLOBAL_BOARD, b_text[:pos] + new_row + b_text[pos:])
                    print(f"已补登并更新 {GLOBAL_BOARD.name} 登记表状态。")


CURRENT_START = "<!-- CURRENT:START -->"
CURRENT_END = "<!-- CURRENT:END -->"
HANDOFF_WARN_LINES = 120
HANDOFF_WARN_BYTES = 16 * 1024
HANDOFF_TEMPLATE_MARKERS = (
    "基础目录结构已按 SOP 初始化完成",
    "开始业务需求分析与一手事实核验",
    "- 待补充",
)


def _bullet_lines(text: str, empty: str = "- 待定") -> str:
    lines: list[str] = []
    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        lines.append(clean if re.match(r"^[-*]\s+", clean) else f"- {clean}")
    return "\n".join(lines) if lines else empty


def _render_current_block(
    agent: str,
    now_str: str,
    status: str,
    done: str,
    evidence: str = "",
    todo: str = "",
) -> str:
    evidence_section = ""
    if evidence.strip():
        evidence_section = f"\n### 证据\n{_bullet_lines(evidence)}\n"
    return (
        f"{CURRENT_START}\n"
        f"- 更新时间：{now_str}（{agent}）\n"
        f"- 当前状态：{status.strip()}\n\n"
        f"### 已完成\n{_bullet_lines(done)}\n"
        f"{evidence_section}\n"
        f"### 未完成与下一步\n{_bullet_lines(todo)}\n"
        f"{CURRENT_END}"
    )


def _render_current_document(project_name: str, current_block: str) -> str:
    return (
        "# 当前状态与交接\n\n"
        f"- 项目：{project_name}\n"
        "- 维护规则：本文件只保留当前状态；完整交接历史见 `交接归档/`。\n\n"
        f"{current_block.strip()}\n\n"
        "## 归档索引\n\n"
        "- [交接归档](交接归档/README.md)\n"
    )


def _ensure_archive_index(archive_dir: Path) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    index_file = archive_dir / "README.md"
    if not index_file.exists():
        write_text(
            index_file,
            "# 交接归档索引\n\n"
            "- 归档只增不改；更正另写并注明取代关系。\n"
            "- 当前状态请返回上级 `当前状态与交接.md`。\n",
        )
    return index_file


def _append_archive(archive_file: Path, turn_block: str) -> None:
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    block = turn_block.strip()
    if archive_file.exists():
        old_text = read_text(archive_file)
        if block in old_text:
            return
        write_text(archive_file, old_text.rstrip() + "\n\n" + block + "\n")
    else:
        write_text(archive_file, "# 交接归档\n\n" + block + "\n")

    index_file = _ensure_archive_index(archive_file.parent)
    index_text = read_text(index_file)
    entry = f"- `{archive_file.name}`：{archive_file.stem.removeprefix('交接-')}"
    if entry not in index_text:
        write_text(index_file, index_text.rstrip() + "\n" + entry + "\n")


def _extract_latest_handoff(text: str) -> dict[str, str] | None:
    pattern = re.compile(
        r"(?m)^##\s+(.+?)\s+交接（(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})）\s*$"
    )
    matches = list(pattern.finditer(text))
    if not matches:
        return None
    match = matches[-1]
    section = text[match.start() :].strip()
    status_match = re.search(r"(?m)^-\s*当前状态：(.+)$", section)
    done_match = re.search(r"(?ms)^###\s*已完成\s*\n(.*?)(?=^###\s|\Z)", section)
    evidence_match = re.search(r"(?ms)^###\s*证据\s*\n(.*?)(?=^###\s|\Z)", section)
    todo_match = re.search(r"(?ms)^###\s*未完成与下一步\s*\n(.*?)(?=^###\s|\Z)", section)
    return {
        "agent": match.group(1).strip(),
        "now_str": f"{match.group(2)} {match.group(3)}",
        "status": status_match.group(1).strip() if status_match else "状态待人工核对",
        "done": done_match.group(1).strip() if done_match else "已冻结旧交接文件",
        "evidence": evidence_match.group(1).strip() if evidence_match else "",
        "todo": todo_match.group(1).strip() if todo_match else "人工核对当前状态",
    }


def _read_readme_status(project_dir: Path) -> str:
    for rel in ("README.md", "00_项目说明/项目说明.md"):
        path = project_dir / rel
        if not path.exists():
            continue
        match = re.search(
            r"(?m)^-\s*(?:\*\*)?(?:当前状态|Status)(?:\*\*)?[：:]\s*(.+)$",
            read_text(path),
        )
        if match:
            return match.group(1).strip()
    return ""


def _migrate_legacy_handoff(project_dir: Path, handoff_file: Path) -> tuple[dict[str, str], Path]:
    original = read_text(handoff_file)
    digest = hashlib.sha256(original.encode("utf-8")).hexdigest()
    archive_dir = handoff_file.parent / "交接归档"
    archive_file = archive_dir / f"legacy-当前状态与交接-{datetime.date.today():%Y%m%d}-{digest[:8]}.md"
    write_text(archive_file, original)

    index_file = _ensure_archive_index(archive_dir)
    index_text = read_text(index_file)
    entry = f"- `{archive_file.name}`：旧当前态冻结快照，SHA-256 `{digest}`"
    if entry not in index_text:
        write_text(index_file, index_text.rstrip() + "\n" + entry + "\n")

    latest = _extract_latest_handoff(original)
    if latest is None:
        latest = {
            "agent": "migration",
            "now_str": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "status": _read_readme_status(project_dir) or "状态待人工核对",
            "done": "已冻结旧交接文件，未识别到标准交接段",
            "evidence": f"`{archive_file.relative_to(project_dir).as_posix()}`",
            "todo": "人工核对当前状态并补充标准交接",
        }
    block = _render_current_block(**latest)
    write_text(handoff_file, _render_current_document(project_dir.name, block))
    return latest, archive_file


def _replace_current_block(text: str, current_block: str) -> str:
    pattern = re.compile(r"<!-- CURRENT:START -->.*?<!-- CURRENT:END -->", re.DOTALL)
    if pattern.search(text):
        return pattern.sub(lambda _: current_block, text, count=1)
    return text.rstrip() + "\n\n" + current_block + "\n"


def _status_category(status: str) -> str:
    clean = re.sub(r"^\d{4}-\d{2}-\d{2}\s+", "", status.strip())
    for prefix in ("已完成", "已交付", "已归档", "进行中", "阻塞", "暂停"):
        if clean.startswith(prefix):
            return "已完成" if prefix == "已交付" else prefix
    return ""


def _format_board_status(now: datetime.datetime, safe_status: str) -> str:
    clean_status = safe_status.strip()
    if re.match(
        r"^(?:\d{4}-\d{2}-\d{2}\b|(?:进行中|阻塞|已交付|已完成|已归档|in progress|blocked|delivered|done|archived)[：:\s]+\d{4}-\d{2}-\d{2}\b)",
        clean_status,
        re.IGNORECASE,
    ):
        return clean_status
    return f"{now:%Y-%m-%d} {clean_status}"


def cmd_handoff_record(
    proj_key: str,
    agent: str,
    status: str,
    done: str,
    evidence: str = "",
    todo: str = "",
) -> None:
    safe_agent = sanitize_table_cell(agent) or "Agent"
    safe_status = sanitize_table_cell(status)

    with WorkspaceLock():
        p_dir = find_project_dir(proj_key)
        if not p_dir:
            print(f"错误: 找不到项目 '{proj_key}'", file=sys.stderr)
            sys.exit(1)

        now = datetime.datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M")
        handoff_file = p_dir / WORKSPACE_PROJECT["handoff_relpath"]
        handoff_file.parent.mkdir(parents=True, exist_ok=True)

        mode = WORKSPACE_PROJECT.get("handoff_mode", "auto")
        existing_text = read_text(handoff_file) if handoff_file.exists() else ""
        has_markers = bool(existing_text and CURRENT_START in existing_text and CURRENT_END in existing_text)
        use_compact = (mode == "compact") or (mode == "auto" and has_markers)

        if use_compact:
            if handoff_file.exists() and not has_markers:
                _migrate_legacy_handoff(p_dir, handoff_file)
                existing_text = read_text(handoff_file)

            turn_block = (
                f"## {safe_agent} 交接（{now_str}）\n\n"
                f"- 当前状态：{safe_status}\n\n"
                f"### 已完成\n{_bullet_lines(done)}\n\n"
                f"### 证据\n{_bullet_lines(evidence) if evidence.strip() else '- 无'}\n\n"
                f"### 未完成与下一步\n{_bullet_lines(todo)}"
            ).strip()
            archive_file = handoff_file.parent / "交接归档" / f"交接-{now:%Y%m%d}.md"
            _append_archive(archive_file, turn_block)

            current_block = _render_current_block(
                agent=safe_agent,
                now_str=now_str,
                status=safe_status,
                done=done,
                evidence=evidence,
                todo=todo,
            )
            if handoff_file.exists():
                write_text(handoff_file, _replace_current_block(read_text(handoff_file), current_block))
            else:
                write_text(handoff_file, _render_current_document(p_dir.name, current_block))

            print(f"已更新当前状态并归档完整交接：{handoff_file}")
            print(f"归档文件：{archive_file}")
        else:
            done_lines = _bullet_lines(done)
            todo_lines = _bullet_lines(todo)
            evidence_section = ""
            if evidence.strip():
                evidence_section = f"\n### 证据\n{_bullet_lines(evidence)}\n"

            turn_block = f"""
## {safe_agent} 交接（{now_str}）

- 当前状态：{safe_status}

### 已完成
{done_lines}
{evidence_section}
### 未完成与下一步
{todo_lines}
"""
            if handoff_file.exists():
                write_text(handoff_file, existing_text.rstrip() + "\n\n" + turn_block.strip() + "\n")
            else:
                header = f"# 当前状态与交接\n\n- 项目：{p_dir.name}\n\n"
                write_text(handoff_file, header + turn_block.strip() + "\n")

            print(f"已向 {handoff_file} 写入交接记忆记录。")

        cmd_project_update(proj_key, _format_board_status(now, safe_status))


def cmd_handoff_migrate(proj_key: str) -> None:
    """Migrate a legacy append-only handoff file into current block + archive."""
    with WorkspaceLock():
        p_dir = find_project_dir(proj_key)
        if not p_dir:
            print(f"错误: 找不到项目 '{proj_key}'", file=sys.stderr)
            sys.exit(1)
        handoff_file = p_dir / WORKSPACE_PROJECT["handoff_relpath"]
        if not handoff_file.exists():
            print(f"错误: 交接文件不存在：{handoff_file}", file=sys.stderr)
            sys.exit(1)

        text = read_text(handoff_file)
        if CURRENT_START in text and CURRENT_END in text:
            print(f"已是受控格式，无需迁移：{handoff_file}")
            return

        _latest, archive_file = _migrate_legacy_handoff(p_dir, handoff_file)
        print(f"迁移完成：{handoff_file}")
        print(f"旧文件已冻结：{archive_file}")
        print("README 与全局登记状态保持不变；如需同步请使用 project update。")


CACHE_DIR_NAMES = {
    "node_modules",
    ".venv",
    "venv",
    ".remotion",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
}
URL_ENCODED_NAME_RE = re.compile(r"%[0-9A-Fa-f]{2}")
SETUP_START_MARKER = "<!-- agent-shared-workspace:start -->"
SETUP_END_MARKER = "<!-- agent-shared-workspace:end -->"


def _fmt_size(size_bytes: int) -> str:
    mb = size_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB ({mb:.1f} MB)"
    return f"{mb:.1f} MB"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def cmd_project_audit(
    proj_key: str | None = None,
    top: int = 10,
    min_dup_mb: float = 5.0,
    json_output: bool = False,
) -> None:
    """Read-only disk usage, cache, and exact duplicate large-file audit for projects."""
    top = max(1, int(top))
    min_dup_bytes = int(max(0.1, float(min_dup_mb)) * 1024 * 1024)

    if not proj_key:
        rows: list[tuple[int, int, str]] = []
        total_all = 0
        if WORKSPACE_ROOT.exists():
            for entry in sorted(WORKSPACE_ROOT.iterdir(), key=lambda p: p.name):
                if entry.is_dir() and PROJECT_DIR_RE.match(entry.name):
                    sz = 0
                    cnt = 0
                    for dp, _, fns in os.walk(entry):
                        for fn in fns:
                            try:
                                sz += (Path(dp) / fn).stat().st_size
                                cnt += 1
                            except OSError:
                                continue
                    total_all += sz
                    rows.append((sz, cnt, entry.name))
        rows.sort(reverse=True, key=lambda x: x[0])
        if json_output:
            _emit_json(
                "project audit",
                True,
                {
                    "mode": "overview",
                    "project_count": len(rows),
                    "total_bytes": total_all,
                    "top_projects": [
                        {"dir": name, "bytes": sz, "files": cnt} for sz, cnt, name in rows[:top]
                    ],
                },
            )
            return

        print(f"=== Workspace 全量项目磁盘占用总览（只读，Top {top}） ===")
        if not rows:
            print("当前暂无符合规范的项目目录。")
            return
        for idx, (sz, cnt, name) in enumerate(rows[:top], start=1):
            print(f"{idx:>2}. {name:<45} {_fmt_size(sz):>16} ({cnt} files)")
        print(f"\n合计 {len(rows)} 个项目，总占用：{_fmt_size(total_all)}（只读审计，未删除任何文件）")
        return

    p_dir = find_project_dir(proj_key)
    if not p_dir:
        print(f"错误: 找不到项目 '{proj_key}'", file=sys.stderr)
        sys.exit(1)

    total_bytes = 0
    file_count = 0
    bucket_bytes: dict[str, int] = {}
    bucket_files: dict[str, int] = {}
    cache_bytes: dict[str, int] = {}
    all_files: list[tuple[int, str]] = []
    size_groups: dict[int, list[str]] = {}

    for dp, _, fns in os.walk(p_dir):
        cur = Path(dp)
        rel_parts = cur.relative_to(p_dir).parts
        cache_root = None
        for idx, part in enumerate(rel_parts):
            if part in CACHE_DIR_NAMES:
                cache_root = "/".join(rel_parts[: idx + 1])
                break
        for fn in fns:
            fp = cur / fn
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            total_bytes += sz
            file_count += 1
            rel_file = fp.relative_to(p_dir)
            top_key = rel_file.parts[0] if len(rel_file.parts) > 1 else "(root)"
            rel_posix = str(rel_file).replace("\\", "/")
            bucket_bytes[top_key] = bucket_bytes.get(top_key, 0) + sz
            bucket_files[top_key] = bucket_files.get(top_key, 0) + 1
            all_files.append((sz, rel_posix))
            if cache_root:
                cache_bytes[cache_root] = cache_bytes.get(cache_root, 0) + sz
            if sz >= min_dup_bytes:
                size_groups.setdefault(sz, []).append(rel_posix)

    dup_groups: list[tuple[int, list[str]]] = []
    for sz, paths in size_groups.items():
        if len(paths) < 2:
            continue
        by_hash: dict[str, list[str]] = {}
        for rel_p in paths:
            try:
                digest = _sha256_file(p_dir / rel_p)
            except OSError:
                continue
            by_hash.setdefault(digest, []).append(rel_p)
        for same_paths in by_hash.values():
            if len(same_paths) >= 2:
                dup_groups.append((sz, sorted(same_paths)))

    sorted_dups = sorted(dup_groups, key=lambda x: x[0] * (len(x[1]) - 1), reverse=True)
    reclaimable = sum(sz * (len(paths) - 1) for sz, paths in sorted_dups)
    sorted_files = sorted(all_files, reverse=True, key=lambda x: x[0])[:top]

    if json_output:
        _emit_json(
            "project audit",
            True,
            {
                "mode": "project",
                "project": p_dir.name,
                "total_bytes": total_bytes,
                "file_count": file_count,
                "subdirectories": [
                    {"name": key, "bytes": sz, "files": bucket_files[key]}
                    for key, sz in sorted(bucket_bytes.items(), key=lambda x: x[1], reverse=True)
                ],
                "caches": [
                    {"path": cp, "bytes": sz}
                    for cp, sz in sorted(cache_bytes.items(), key=lambda x: x[1], reverse=True)
                ],
                "cache_total_bytes": sum(cache_bytes.values()),
                "duplicate_groups": [
                    {
                        "file_bytes": sz,
                        "copies": len(paths),
                        "reclaimable_bytes": sz * (len(paths) - 1),
                        "paths": paths,
                    }
                    for sz, paths in sorted_dups
                ],
                "duplicate_reclaimable_bytes": reclaimable,
                "top_files": [{"path": rp, "bytes": sz} for sz, rp in sorted_files],
            },
        )
        return

    print(f"=== 项目磁盘只读体检: {p_dir.name} ===")
    print(f"总占用: {_fmt_size(total_bytes)}（共 {file_count} 个文件，零删除）")

    print("\n【一级子目录占用】:")
    for key, sz in sorted(bucket_bytes.items(), key=lambda x: x[1], reverse=True):
        pct = (sz / total_bytes * 100.0) if total_bytes else 0.0
        print(f"- {key:<32} {_fmt_size(sz):>14} ({pct:5.1f}%, {bucket_files[key]} files)")

    print("\n【可重建缓存目录】:")
    if cache_bytes:
        for cpath, sz in sorted(cache_bytes.items(), key=lambda x: x[1], reverse=True):
            print(f"- {cpath}: {_fmt_size(sz)}")
        print(f"可重建缓存合计: {_fmt_size(sum(cache_bytes.values()))}")
    else:
        print("- 未检出 node_modules / .venv / .remotion / __pycache__ 等缓存目录。")

    print(f"\n【完全重复大文件（>= {min_dup_mb:.1f} MB，SHA-256 精确核验）】:")
    if sorted_dups:
        for sz, paths in sorted_dups:
            print(f"- 单文件 {_fmt_size(sz)} x {len(paths)} 份（可省 {_fmt_size(sz * (len(paths) - 1))}）:")
            for rp in paths:
                print(f"    * {rp}")
        print(f"重复大文件可释放空间合计: {_fmt_size(reclaimable)}")
    else:
        print("- 未发现完全重复的大文件。")

    print(f"\n【Top {top} 最大单文件】:")
    for idx, (sz, rel_p) in enumerate(sorted_files, start=1):
        print(f"{idx:>2}. {_fmt_size(sz):>14}  {rel_p}")


# -------------------------------------------------------------
# Status, Guard and Git Operations
# -------------------------------------------------------------
def cmd_guard(warn_only: bool = False) -> None:
    is_repo, dirty_lines, err = get_dirty_files()
    if not is_repo:
        if warn_only:
            return
        print(f"[GUARD ERROR] 当前目录不是有效的 Git 仓库：{err}", file=sys.stderr)
        sys.exit(2)

    if dirty_lines:
        if warn_only:
            print(f"[GUARD REMINDER] 工作区尚有 {len(dirty_lines)} 项未提交改动，收尾前记得运行 `agent-workspace commit -m \"...\"`。")
            return
        print(f"[GUARD WARNING] 检测到 {len(dirty_lines)} 项未提交的工作区变更！")
        for line in dirty_lines:
            print(f"  {line}")
        print('建议立即固化版本：agent-workspace commit -m "<变更说明>"')
        sys.exit(1)

    print("[GUARD OK] 工作树干净，无未提交改动。")


def _mask_secret(token: str) -> str:
    """Mask sensitive tokens before printing diagnostics so secrets never leak to stdout/logs."""
    if len(token) <= 8:
        return "****"
    return f"{token[:4]}****{token[-2:]}"


def _read_staged_or_disk_text(path: Path) -> str | None:
    """Read staged index blob for path relative to WORKSPACE_ROOT, falling back to disk."""
    try:
        rel_posix = path.resolve().relative_to(WORKSPACE_ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        return read_text(path) if path.is_file() else None
    res = run_git(["-c", "core.quotepath=false", "show", f":0:{rel_posix}"])
    if res.returncode == 0:
        return res.stdout
    return read_text(path) if path.is_file() else None


def _sh_quote(val: str) -> str:
    return "'" + val.replace("'", "'\"'\"'") + "'"


def _build_precommit_hook_script() -> str:
    cli_script = _sh_quote(Path(__file__).resolve().as_posix())
    py_exe = _sh_quote(Path(sys.executable).resolve().as_posix())
    return (
        "#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        "# Soft pre-commit red-line guard (blocks only EXP corruption, ascii-lower tag violations on staged additions, and secret leaks)\n"
        "export PYTHONUTF8=1\n"
        "export PYTHONIOENCODING=utf-8\n"
        'WS_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"\n'
        f"CLI_SCRIPT={cli_script}\n"
        f"PY_EXE={py_exe}\n"
        "if command -v agent-workspace >/dev/null 2>&1; then\n"
        '  agent-workspace --workspace "$WS_ROOT" check-staged\n'
        'elif [ -f "$CLI_SCRIPT" ]; then\n'
        '  if [ -x "$PY_EXE" ]; then\n'
        '    "$PY_EXE" "$CLI_SCRIPT" --workspace "$WS_ROOT" check-staged\n'
        "  elif command -v python3 >/dev/null 2>&1; then\n"
        '    python3 "$CLI_SCRIPT" --workspace "$WS_ROOT" check-staged\n'
        "  else\n"
        '    python "$CLI_SCRIPT" --workspace "$WS_ROOT" check-staged\n'
        "  fi\n"
        "elif command -v python3 >/dev/null 2>&1; then\n"
        '  python3 -m agent_shared_workspace.cli --workspace "$WS_ROOT" check-staged\n'
        "else\n"
        '  python -m agent_shared_workspace.cli --workspace "$WS_ROOT" check-staged\n'
        "fi\n"
    )


def _resolve_precommit_hook_path() -> Path:
    ok_repo, repo_err = _verify_workspace_git_repo()
    if not ok_repo:
        print(f"错误: {repo_err}", file=sys.stderr)
        sys.exit(1)
    res = run_git(["rev-parse", "--git-path", "hooks/pre-commit"])
    if res.returncode != 0 or not res.stdout.strip():
        print(f"错误: 无法解析 Git hook 路径: {res.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    raw_path = Path(res.stdout.strip())
    return raw_path if raw_path.is_absolute() else (WORKSPACE_ROOT / raw_path).resolve()


def cmd_check_staged(json_output: bool = False) -> None:
    """Read-only staged red-line guard (never acquires WorkspaceLock so pre-commit cannot deadlock)."""
    ok_repo, repo_err = _verify_workspace_git_repo()
    if not ok_repo:
        if json_output:
            _emit_json("check-staged", False, {"passed": False, "error_count": 1, "errors": [repo_err]})
        else:
            print(f"[CHECK-STAGED ERROR] {repo_err}", file=sys.stderr)
        sys.exit(2)

    errors: list[str] = []

    # 1. EXP structural hard errors only (never block on historical warnings)
    log_text = _read_staged_or_disk_text(GLOBAL_LOG)
    if log_text is not None:
        parsed_idx = _parse_exp_log_index(log_text)
        declared_count = parsed_idx["declared_count"]
        active_rows = parsed_idx["active_rows"]
        dup_ids = parsed_idx["dup_ids"]
        non_sunk_ids = parsed_idx["non_sunk_ids"]

        if declared_count is not None and declared_count != len(active_rows):
            errors.append(
                f"经验索引计数不一致: 标题声明 {declared_count} 条，索引表实际 {len(active_rows)} 行。"
            )
        if dup_ids:
            errors.append(f"发现重复 EXP 编号: {', '.join(dup_ids)}")
        missing_bodies = [
            eid
            for eid in non_sunk_ids
            if not re.search(rf"^###?\s+{re.escape(eid)}\b", log_text, re.MULTILINE)
        ]
        if missing_bodies:
            errors.append(f"以下非下沉 EXP 缺少正文段落: {', '.join(missing_bodies)}")

    # 2. Staged diff inspection: high-risk secrets & staged ascii-lower tag violations
    try:
        log_rel = GLOBAL_LOG.resolve().relative_to(WORKSPACE_ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        log_rel = GLOBAL_LOG.name
    try:
        inbox_rel = GLOBAL_INBOX.resolve().relative_to(WORKSPACE_ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        inbox_rel = GLOBAL_INBOX.name

    diff_res = run_git(["-c", "core.quotepath=false", "diff", "--cached", "-U0", "--no-color"])
    if diff_res.returncode == 0 and diff_res.stdout:
        current_file = ""
        for raw_ln in diff_res.stdout.splitlines():
            if raw_ln.startswith("+++ "):
                target_spec = raw_ln[4:].strip()
                if target_spec == "/dev/null":
                    current_file = ""
                else:
                    target_spec = target_spec.strip('"')
                    if target_spec.startswith("b/"):
                        target_spec = target_spec[2:]
                    current_file = target_spec.replace("\\", "/")
                continue
            if not raw_ln.startswith("+") or raw_ln.startswith("+++"):
                continue
            added = raw_ln[1:]
            for label, pat in SECRET_PATTERNS:
                for m_sec in pat.finditer(added):
                    errors.append(
                        f"已暂存文件 `{current_file or '<staged>'}` 疑似包含明文凭证 ({label}: {_mask_secret(m_sec.group(0))})，已拦截提交。"
                    )

            if WORKSPACE_TAG_POLICY == "ascii-lower" and current_file in (log_rel, inbox_rel):
                stripped_add = added.lstrip()
                if stripped_add.startswith(("| EXP-", "### EXP-", "- 标签：", "- Tags:", "标签：", "Tags:", "## INBOX-")):
                    for tag in extract_hashtags(added):
                        if not ASCII_LOWER_TAG_RE.match(tag):
                            errors.append(
                                f"已暂存 `{current_file}` 新增非全小写英文标签 #{tag}（当前策略 tag_policy=ascii-lower）。"
                            )

    passed = len(errors) == 0
    if json_output:
        _emit_json(
            "check-staged",
            passed,
            {"passed": passed, "error_count": len(errors), "errors": errors},
        )
        if not passed:
            sys.exit(1)
        return

    if passed:
        print("[CHECK-STAGED OK] 红线校验通过（无 EXP 损坏、标签违规或明文凭证风险）。")
        return

    print(f"[CHECK-STAGED BLOCKED] 发现 {len(errors)} 项红线错误，已阻断提交：", file=sys.stderr)
    for err_msg in errors:
        print(f"  - {err_msg}", file=sys.stderr)
    sys.exit(1)


def cmd_hook(action: str, force: bool = False, json_output: bool = False) -> None:
    hook_path = _resolve_precommit_hook_path()
    exists = hook_path.exists()
    managed = False
    executable = False
    if exists:
        try:
            managed = HOOK_MARKER in read_text(hook_path)
        except OSError:
            managed = False
        executable = bool(hook_path.stat().st_mode & stat.S_IXUSR) if os.name != "nt" else True

    if action == "status":
        if json_output:
            _emit_json(
                "hook status",
                True,
                {
                    "hook_path": str(hook_path),
                    "installed": exists,
                    "managed": managed,
                    "executable": executable,
                },
            )
            return
        if not exists:
            print(f"pre-commit hook 状态: 未安装 ({hook_path})")
        elif managed:
            print(f"pre-commit hook 状态: 已安装且受 agent-shared-workspace 托管 ({hook_path})")
        else:
            print(f"pre-commit hook 状态: 存在非受管自定义 hook ({hook_path})")
        return

    if action == "install":
        if exists and not managed and not force:
            print(
                f"错误: 检测到已存在的自定义 hook `{hook_path}`，拒绝覆盖；如需接管请追加 `--force`。",
                file=sys.stderr,
            )
            sys.exit(1)
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_bytes(_build_precommit_hook_script().encode("utf-8"))
        try:
            current_mode = hook_path.stat().st_mode
            hook_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass
        print(f"[OK] 已安装工作空间 pre-commit 红线守卫 -> {hook_path}")
        return

    if action == "uninstall":
        if not exists:
            print(f"pre-commit hook 未安装，无需卸载 ({hook_path})。")
            return
        if not managed:
            print(
                f"错误: `{hook_path}` 不是受 agent-shared-workspace 托管的 hook，拒绝删除。",
                file=sys.stderr,
            )
            sys.exit(1)
        hook_path.unlink()
        print(f"[OK] 已卸载受管 pre-commit hook: {hook_path}")
        return

    print(f"错误: 未知 hook 操作 {action!r}", file=sys.stderr)
    sys.exit(1)


CLOSED_STATUS_MARKERS = (
    "全部完结",
    "已完结",
    "已归档",
    "已完成",
    "已交付完结",
    "已交付",
    "archived",
    "completed",
    "closed",
    "delivered",
    "done",
)
STRONG_ACTIVE_MARKERS = ("进行中", "阻塞", "待用户审片", "待审片", "in progress", "blocked", "wip")
ACTIVE_STATUS_MARKERS = ("进行中", "阻塞", "待", "验证", "in progress", "blocked", "pending", "wip")


def _is_active_status_cell(status_cell: str) -> bool:
    lower = status_cell.lower()
    has_strong_active = any(m in lower for m in STRONG_ACTIVE_MARKERS)
    has_closed = any(m in lower for m in CLOSED_STATUS_MARKERS)
    if has_closed and not has_strong_active:
        return False
    return any(m in lower for m in ACTIVE_STATUS_MARKERS)


def _load_board_projects() -> list[dict[str, Any]]:
    if not GLOBAL_BOARD.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in read_text(GLOBAL_BOARD).splitlines():
        m = re.match(r"^\|\s*(\d{3,})\s*\|", line)
        if not m:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 5:
            continue
        pid = parts[1]
        pdir = parts[2]
        status_cell = parts[3]
        entry = parts[4]
        rows.append(
            {
                "id": pid,
                "dir": pdir,
                "status": status_cell,
                "entry": entry,
                "active": _is_active_status_cell(status_cell),
                "raw": line,
            }
        )
    return rows


def cmd_status(guard: bool = False, json_output: bool = False) -> None:
    board_rows = _load_board_projects()
    active_rows = [r for r in board_rows if r["active"]]
    is_repo, dirty_lines, err = get_dirty_files()

    if json_output:
        ok_status = is_repo and (not guard or not dirty_lines)
        _emit_json(
            "status",
            ok_status,
            {
                "active_projects": [
                    {"id": r["id"], "dir": r["dir"], "status": r["status"], "entry": r["entry"]}
                    for r in active_rows
                ],
                "git": {
                    "is_repo": is_repo,
                    "clean": is_repo and not dirty_lines,
                    "dirty_count": len(dirty_lines),
                    "dirty_files": dirty_lines,
                    "error": err,
                },
            },
        )
        if not is_repo and guard:
            sys.exit(2)
        if dirty_lines and guard:
            sys.exit(1)
        return

    print(f"=== Workspace 当前全局状态概览 ({WORKSPACE_ROOT}) ===")
    if GLOBAL_BOARD.exists():
        print("\n【进行中 / 重点项目】:")
        for row in active_rows:
            print(row["raw"])

    print("\n【Git 变更状态】:")
    if not is_repo:
        print(f"未检测到 Git 仓库：{err}")
        if guard:
            sys.exit(2)
        return

    if dirty_lines:
        print("\n".join(dirty_lines))
        if guard:
            print(f"\n[GUARD WARNING] 检测到 {len(dirty_lines)} 项未提交变更，退出前请执行 commit。")
            sys.exit(1)
    else:
        print("工作树干净，无未提交改动。")


def cmd_commit(msg: str) -> None:
    clean_msg = msg.strip()
    if not clean_msg:
        print("错误: 必须提供 commit 信息 (-m)", file=sys.stderr)
        sys.exit(1)

    ok_repo, repo_err = _verify_workspace_git_repo()
    if not ok_repo:
        print(f"错误: {repo_err}", file=sys.stderr)
        sys.exit(1)

    has_marker = (
        (WORKSPACE_ROOT / CONFIG_FILENAME).exists()
        or GLOBAL_BOARD.exists()
        or GLOBAL_LOG.exists()
    )
    if not has_marker:
        print(
            f"错误: {WORKSPACE_ROOT} 未检测到工作空间核心文件（{CONFIG_FILENAME} / {GLOBAL_BOARD.name} / {GLOBAL_LOG.name}），拒绝提交。",
            file=sys.stderr,
        )
        sys.exit(1)

    with WorkspaceLock():
        print(f"=== 提交 Workspace 变更: '{clean_msg}' ===")
        # Exclude .workspace.lock so Windows mandatory byte-range lock never triggers
        # git ReadFile ERROR_LOCK_VIOLATION (exit 128) even without .gitignore, while
        # avoiding git add's ignored-pathspec error when .gitignore already ignores it.
        is_ignored = run_git(["check-ignore", "-q", "--", LOCK_FILENAME]).returncode == 0
        add_args = ["add", "-A", "--", "."] if is_ignored else ["add", "-A", "--", ".", f":(exclude){LOCK_FILENAME}"]
        add_res = run_git(add_args)
        if add_res.returncode != 0:
            print(f"git add 失败: {add_res.stderr}", file=sys.stderr)
            sys.exit(1)

        # Only unstage .workspace.lock if it was previously tracked in the index.
        if run_git(["ls-files", "--error-unmatch", "--", LOCK_FILENAME]).returncode == 0:
            rst = run_git(["reset", "-q", "--", LOCK_FILENAME])
            if rst.returncode != 0:
                run_git(["rm", "--cached", "-q", "--", LOCK_FILENAME])

        diff_res = run_git(["diff", "--cached", "--quiet"])
        if diff_res.returncode == 0:
            print("无需提交：无文件变更。")
            return

        commit_res = run_git(["commit", "-m", clean_msg])
        if commit_res.returncode != 0:
            err_msg = commit_res.stderr.strip() or commit_res.stdout.strip()
            print(f"git commit 失败: {err_msg}", file=sys.stderr)
            sys.exit(1)

        print(commit_res.stdout.strip())


def cmd_doctor(strict: bool = False, json_output: bool = False) -> None:
    """Run read-only workspace health checks across config, EXP log, inbox, projects, and Git."""
    errors = 0
    warnings = 0
    checks: list[dict[str, str]] = []

    def ok(msg: str) -> None:
        checks.append({"level": "ok", "message": msg})
        if not json_output:
            print(f"[OK]    {msg}")

    def warn(msg: str) -> None:
        nonlocal warnings
        warnings += 1
        checks.append({"level": "warn", "message": msg})
        if not json_output:
            print(f"[WARN]  {msg}")

    def err(msg: str) -> None:
        nonlocal errors
        errors += 1
        checks.append({"level": "error", "message": msg})
        if not json_output:
            print(f"[ERROR] {msg}")

    if not json_output:
        print(f"=== Workspace 健康体检 ({WORKSPACE_ROOT}) ===")

    # 1. Config check
    cfg_path = WORKSPACE_ROOT / CONFIG_FILENAME
    if cfg_path.is_file():
        try:
            parsed_cfg = json.loads(read_text(cfg_path))
            if not isinstance(parsed_cfg, dict):
                raise ValueError("top-level JSON must be an object")
            ok(
                f"配置文件有效: {CONFIG_FILENAME} "
                f"(lang={WORKSPACE_LANG}, prefix={WORKSPACE_PROJECT['prefix']}, "
                f"layout={WORKSPACE_PROJECT['layout']}, handoff_mode={WORKSPACE_PROJECT.get('handoff_mode', 'auto')})"
            )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            err(f"配置文件解析失败: {cfg_path} ({exc})")
    else:
        warn(f"缺少 {CONFIG_FILENAME}，当前使用自动探测布局。")

    # 2. Core files check
    for label, path in (
        ("规则入口", AGENTS_FILE),
        ("全局工作台", GLOBAL_BOARD),
        ("经验日志", GLOBAL_LOG),
        ("建项SOP", SOP_FILE),
    ):
        if path.is_file():
            ok(f"{label}存在: {path.name}")
        else:
            err(f"缺少核心文档 ({label}): {path}")

    if GLOBAL_INBOX.is_file():
        ok(f"记忆收件箱存在: {GLOBAL_INBOX.name}")
    else:
        ok("记忆收件箱未启用（inbox add 时可按需创建）。")

    # 3. EXP log consistency
    if GLOBAL_LOG.is_file():
        log_text = read_text(GLOBAL_LOG)
        parsed_idx = _parse_exp_log_index(log_text)
        declared_count = parsed_idx["declared_count"]
        active_rows = parsed_idx["active_rows"]
        anchor_rows = parsed_idx["anchor_rows"]
        all_rows = parsed_idx["all_rows"]
        dup_ids = parsed_idx["dup_ids"]
        non_sunk_ids = parsed_idx["non_sunk_ids"]

        if declared_count is None:
            warn("经验日志未找到现行条目计数标题。")
        elif declared_count != len(active_rows):
            err(f"经验索引计数不一致: 标题声明 {declared_count} 条，索引表实际 {len(active_rows)} 行。")
        elif anchor_rows:
            ok(f"经验索引计数一致: 现行 {len(active_rows)} 条，锚点 {len(anchor_rows)} 条。")
        else:
            ok(f"经验索引计数一致: 共 {len(active_rows)} 条 EXP。")

        if dup_ids:
            err(f"发现重复 EXP 编号: {', '.join(dup_ids)}")
        elif all_rows:
            ok(f"EXP 编号唯一: 共 {len(all_rows)} 个。")

        missing_bodies = [
            eid
            for eid in non_sunk_ids
            if not re.search(rf"^###?\s+{re.escape(eid)}\b", log_text, re.MULTILINE)
        ]
        if missing_bodies:
            err(f"以下非下沉 EXP 缺少正文段落: {', '.join(missing_bodies)}")
        elif non_sunk_ids:
            ok("所有非下沉 EXP 均有对应正文段落。")

        # Tag compliance check
        bad_tags: list[str] = []
        seen_bad: set[str] = set()
        for line in log_text.splitlines():
            if line.startswith("| EXP-") or line.startswith("### EXP-") or line.startswith("- 标签：") or line.startswith("- Tags:"):
                for tag in extract_hashtags(line):
                    if not ASCII_LOWER_TAG_RE.match(tag) and tag not in seen_bad:
                        seen_bad.add(tag)
                        bad_tags.append(tag)
        if bad_tags:
            sample = ", ".join(f"#{t}" for t in bad_tags[:6])
            warn(f"发现 {len(bad_tags)} 个非全小写英文标签（示例: {sample}）；建议统一为小写英文短标签。")
        elif all_rows:
            ok("所有 EXP 标签均符合全小写英文规范。")

        # File bloat check
        log_kb = GLOBAL_LOG.stat().st_size / 1024.0
        if log_kb > WORKSPACE_LOG_WARN_KB:
            warn(
                f"经验日志体积偏大 ({log_kb:.1f} KB > 阈值 {WORKSPACE_LOG_WARN_KB} KB)；"
                "建议将项目专属细节下沉或归档冷条目。"
            )
        else:
            ok(f"经验日志体积健康 ({log_kb:.1f} KB / 阈值 {WORKSPACE_LOG_WARN_KB} KB)。")

    # 4. Inbox backlog & archive hygiene
    if GLOBAL_INBOX.is_file():
        items = _parse_inbox_sections(read_text(GLOBAL_INBOX))
        pending_items = [it for it in items if it["status_kind"] == "pending"]
        processed_items = [it for it in items if it["status_kind"] in ("promoted", "closed")]
        if pending_items:
            warn(
                f"记忆收件箱有 {len(pending_items)} 条待巡检候选（"
                + ", ".join(it["id"] for it in pending_items[:5])
                + ("..." if len(pending_items) > 5 else "")
                + "）；请及时 inbox promote 或 inbox dismiss。"
            )
        else:
            ok(f"记忆收件箱无积压待巡检条目（当前条目 {len(items)} 条）。")

        if len(processed_items) >= WORKSPACE_INBOX_ARCHIVE_WARN:
            warn(
                f"记忆收件箱已有 {len(processed_items)} 条已处理历史条目（阈值 {WORKSPACE_INBOX_ARCHIVE_WARN}），"
                "建议运行 `inbox archive` 归档瘦身。"
            )
        else:
            ok(f"收件箱已处理留存条目可控 ({len(processed_items)}/{WORKSPACE_INBOX_ARCHIVE_WARN})。")

    # 5. Project numbering, index sync & abnormal subdirs
    proj_counts: dict[int, list[str]] = {}
    proj_dirs_on_disk: list[Path] = []
    if WORKSPACE_ROOT.exists():
        for entry in sorted(WORKSPACE_ROOT.iterdir(), key=lambda x: x.name):
            if entry.is_dir():
                pm = PROJECT_DIR_RE.match(entry.name)
                if pm:
                    pid = int(pm.group(1))
                    proj_counts.setdefault(pid, []).append(entry.name)
                    proj_dirs_on_disk.append(entry)
    total_projs = sum(len(v) for v in proj_counts.values())
    max_pid = max(proj_counts.keys(), default=0)
    dup_projs = {pid: names for pid, names in proj_counts.items() if len(names) > 1}
    if dup_projs:
        dup_desc = "; ".join(f"P{pid:03d}({len(names)})" for pid, names in sorted(dup_projs.items()))
        warn(f"共 {total_projs} 个项目（最大 P{max_pid:03d}），存在重复编号: {dup_desc}")
    else:
        ok(f"共 {total_projs} 个项目，编号连续唯一（最大 P{max_pid:03d}）。")

    if GLOBAL_INDEX and GLOBAL_INDEX.is_file() and proj_dirs_on_disk:
        index_text = read_text(GLOBAL_INDEX)
        missing_in_index = [p.name for p in proj_dirs_on_disk if p.name not in index_text]
        if missing_in_index:
            sample = ", ".join(missing_in_index[:5])
            warn(f"项目索引 ({GLOBAL_INDEX.name}) 缺少 {len(missing_in_index)} 个磁盘项目: {sample}")
        else:
            ok(f"项目索引 ({GLOBAL_INDEX.name}) 已覆盖全部 {len(proj_dirs_on_disk)} 个磁盘项目。")

    if proj_dirs_on_disk:
        bad_subdirs: list[str] = []
        for p_entry in proj_dirs_on_disk:
            try:
                for sub in p_entry.iterdir():
                    if sub.is_dir() and URL_ENCODED_NAME_RE.search(sub.name):
                        bad_subdirs.append(f"{p_entry.name}/{sub.name}")
            except OSError:
                continue
        if bad_subdirs:
            warn(f"检出 {len(bad_subdirs)} 个疑似 URL 编码异常子目录: {', '.join(bad_subdirs[:5])}")
        else:
            ok("未检出异常 URL 编码项目子目录。")

    # 5b. Compact handoff hygiene & board/README status consistency
    if proj_dirs_on_disk:
        board_status_map = {r["dir"]: r["status"] for r in _load_board_projects()}
        h_mode = WORKSPACE_PROJECT.get("handoff_mode", "auto")
        handoff_issues = 0
        status_issues = 0
        checked_compact = 0
        for p_entry in proj_dirs_on_disk:
            board_status = board_status_map.get(p_entry.name, "")
            readme_status = _read_readme_status(p_entry)
            if board_status and readme_status:
                board_cat = _status_category(board_status)
                readme_cat = _status_category(readme_status)
                if board_cat and readme_cat and board_cat != readme_cat:
                    status_issues += 1
                    warn(f"状态冲突: {p_entry.name} 登记表={board_cat}，README={readme_cat}")

            handoff_file = p_entry / WORKSPACE_PROJECT["handoff_relpath"]
            if not handoff_file.exists():
                if h_mode == "compact" and _status_category(board_status) in ("进行中", "阻塞"):
                    handoff_issues += 1
                    warn(f"活跃项目缺交接文件: {p_entry.name}")
                continue

            h_text = read_text(handoff_file)
            is_compact_file = CURRENT_START in h_text or CURRENT_END in h_text
            if h_mode == "compact" or is_compact_file:
                checked_compact += 1
                if h_text.count(CURRENT_START) != 1 or h_text.count(CURRENT_END) != 1:
                    handoff_issues += 1
                    warn(f"交接缺受控当前块: {p_entry.name}")
                if any(marker in h_text for marker in HANDOFF_TEMPLATE_MARKERS):
                    handoff_issues += 1
                    warn(f"交接残留建项模板: {p_entry.name}")
                h_lines = len(h_text.splitlines())
                h_bytes = len(h_text.encode("utf-8"))
                if h_lines > HANDOFF_WARN_LINES or h_bytes > HANDOFF_WARN_BYTES:
                    handoff_issues += 1
                    warn(f"交接文件超预算: {p_entry.name} {h_lines} 行 / {h_bytes} B")

        if checked_compact > 0 and handoff_issues == 0:
            ok("项目交接当前块与体积检查通过。")
        if status_issues == 0:
            ok("登记表与 README 状态分类一致。")

    # 6. Git & lock safety
    is_repo, dirty_lines, git_err = get_dirty_files()
    if not is_repo:
        warn(f"未检测到 Git 仓库: {git_err}")
    elif dirty_lines:
        warn(f"Git 工作树有 {len(dirty_lines)} 项未提交改动。")
    else:
        ok("Git 工作树干净，无未提交改动。")

    gi_path = WORKSPACE_ROOT / ".gitignore"
    if gi_path.is_file() and LOCK_FILENAME in read_text(gi_path).splitlines():
        ok(f"{LOCK_FILENAME} 已受 .gitignore 保护。")
    else:
        warn(f".gitignore 未包含 {LOCK_FILENAME}。")

    if json_output:
        passed = errors == 0 and (not strict or warnings == 0)
        _emit_json(
            "doctor",
            passed,
            {
                "errors": errors,
                "warnings": warnings,
                "strict": strict,
                "checks": checks,
            },
        )
        if not passed:
            sys.exit(1)
        return

    print(f"\n体检完成: {errors} error(s), {warnings} warning(s).")
    if errors > 0 or (strict and warnings > 0):
        sys.exit(1)


def _setup_rule_block(ws_root: Path, lang: str) -> str:
    ws_str = str(ws_root)
    if lang == "en":
        body = (
            f"## Shared Agent Workspace\n\n"
            f"- Workspace root: `{ws_str}` (or set `AGENT_WORKSPACE_ROOT`).\n"
            f"- Before debugging or adopting a new library: run `exp search` / `exp get`.\n"
            f"- Stage unconfirmed lessons with `inbox add`; promote after review via `inbox promote`.\n"
            f"- Create new projects with `project new` and record milestones with `handoff`.\n"
            f"- Before finishing: run `doctor`, `guard`, and `commit -m \"...\"`.\n"
            f"- Full rules live in `{ws_str}/AGENTS.md`."
        )
    else:
        body = (
            f"## 共享工作空间约定（agent-shared-workspace）\n\n"
            f"- 共享工作空间根目录：`{ws_str}`（或通过 `AGENT_WORKSPACE_ROOT` 传入）。\n"
            f"- 排障/用新库前先 `exp search` / `exp get`；待确认新坑先 `inbox add` 进收件箱。\n"
            f"- 建项目统一用 `project new`，阶段交接用 `handoff`，结束前运行 `guard` 与 `commit`。\n"
            f"- 完整规范见 `{ws_str}/AGENTS.md`。"
        )
    return f"{SETUP_START_MARKER}\n{body}\n{SETUP_END_MARKER}\n"


def _write_marked_markdown(target: Path, block: str) -> tuple[bool, Path | None]:
    target.parent.mkdir(parents=True, exist_ok=True)
    bak_path: Path | None = None
    if target.exists():
        bak_path = target.with_name(f"{target.name}.bak")
        shutil.copy2(target, bak_path)
        old_text = read_text(target)
        pat = re.compile(
            rf"{re.escape(SETUP_START_MARKER)}.*?{re.escape(SETUP_END_MARKER)}\n?",
            re.DOTALL,
        )
        if pat.search(old_text):
            new_text = pat.sub(lambda _m: block, old_text, count=1)
        else:
            sep = "\n\n" if old_text.strip() else ""
            new_text = old_text.rstrip() + sep + block
    else:
        new_text = block
    write_text(target, new_text)
    return True, bak_path


def _write_cursor_mcp_json(target: Path, server_cfg: dict[str, Any]) -> Path | None:
    target.parent.mkdir(parents=True, exist_ok=True)
    bak_path: Path | None = None
    data: dict[str, Any] = {}
    if target.exists():
        raw = read_text(target).strip()
        if raw:
            try:
                loaded = json.loads(raw)
            except json.JSONDecodeError as exc:
                print(f"错误: {target} 不是有效 JSON，已中止写入以防覆盖原配置: {exc}", file=sys.stderr)
                sys.exit(1)
            if not isinstance(loaded, dict):
                print(f"错误: {target} 根节点必须是 JSON 对象。", file=sys.stderr)
                sys.exit(1)
            data = loaded
        bak_path = target.with_name(f"{target.name}.bak")
        shutil.copy2(target, bak_path)

    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        print(f"错误: {target} 中的 mcpServers 必须是对象。", file=sys.stderr)
        sys.exit(1)
    servers["agent-shared-workspace"] = server_cfg
    write_text(target, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return bak_path


def _build_claude_hooks_payload(ws_root: Path) -> dict[str, list[dict[str, Any]]]:
    ws_quoted = str(ws_root).replace('"', '\\"')
    return {
        "SessionStart": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f'agent-workspace --workspace "{ws_quoted}" brief --budget 1800',
                    }
                ]
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f'agent-workspace --workspace "{ws_quoted}" guard --warn-only',
                    }
                ]
            }
        ],
    }


def _write_claude_settings_hooks(target: Path, ws_root: Path) -> Path | None:
    """Safely merge managed SessionStart/Stop hooks into Claude settings.json while preserving env and other keys."""
    target.parent.mkdir(parents=True, exist_ok=True)
    bak_path: Path | None = None
    data: dict[str, Any] = {}
    if target.exists():
        raw = read_text(target).strip()
        if raw:
            try:
                loaded = json.loads(raw)
            except json.JSONDecodeError as exc:
                print(f"错误: {target} 不是有效 JSON，已中止写入以防破坏原配置: {exc}", file=sys.stderr)
                sys.exit(1)
            if not isinstance(loaded, dict):
                print(f"错误: {target} 根节点必须是 JSON 对象。", file=sys.stderr)
                sys.exit(1)
            data = loaded
        bak_path = target.with_name(f"{target.name}.bak")
        shutil.copy2(target, bak_path)

    hooks_obj = data.setdefault("hooks", {})
    if not isinstance(hooks_obj, dict):
        print(f"错误: {target} 中的 hooks 必须是 JSON 对象。", file=sys.stderr)
        sys.exit(1)

    desired = _build_claude_hooks_payload(ws_root)
    for event_name, desired_entries in desired.items():
        marker_sub = "brief --budget" if event_name == "SessionStart" else "guard --warn-only"
        existing_list = hooks_obj.get(event_name)
        if existing_list is None:
            hooks_obj[event_name] = list(desired_entries)
            continue
        if not isinstance(existing_list, list):
            print(f"错误: {target} 中的 hooks.{event_name} 必须是 JSON 数组。", file=sys.stderr)
            sys.exit(1)

        replaced = False
        new_list: list[Any] = []
        for item in existing_list:
            is_managed = False
            if isinstance(item, dict) and isinstance(item.get("hooks"), list):
                for h_item in item["hooks"]:
                    if isinstance(h_item, dict):
                        cmd_val = str(h_item.get("command", ""))
                        if "agent-workspace" in cmd_val and marker_sub in cmd_val:
                            is_managed = True
                            break
            if is_managed:
                if not replaced:
                    new_list.append(desired_entries[0])
                    replaced = True
            else:
                new_list.append(item)
        if not replaced:
            new_list.append(desired_entries[0])
        hooks_obj[event_name] = new_list

    write_text(target, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return bak_path


def cmd_setup(
    client: str = "all",
    lang: str | None = None,
    workspace: str | None = None,
    command_mode: str = "auto",
    write: bool = False,
    home_dir: str | None = None,
    include_hooks: bool = False,
) -> None:
    """Preview (default) or safely write (--write) multi-client MCP, thin rules, and optional Claude hooks."""
    ws_root = Path(workspace).expanduser().resolve() if workspace else WORKSPACE_ROOT
    target_lang = (lang or WORKSPACE_LANG).strip().lower()
    base_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()

    if command_mode == "pip":
        mcp_entry: dict[str, Any] = {
            "command": "agent-workspace-mcp",
            "args": [],
            "env": {"AGENT_WORKSPACE_ROOT": str(ws_root)},
        }
    elif command_mode == "uvx":
        mcp_entry = {
            "command": "uvx",
            "args": ["agent-shared-workspace"],
            "env": {"AGENT_WORKSPACE_ROOT": str(ws_root)},
        }
    else:
        if shutil.which("agent-workspace-mcp"):
            mcp_entry = {
                "command": "agent-workspace-mcp",
                "args": [],
                "env": {"AGENT_WORKSPACE_ROOT": str(ws_root)},
            }
        else:
            mcp_entry = {
                "command": "uvx",
                "args": ["agent-shared-workspace"],
                "env": {"AGENT_WORKSPACE_ROOT": str(ws_root)},
            }

    rule_block = _setup_rule_block(ws_root, target_lang)
    mcp_snippet = json.dumps({"mcpServers": {"agent-shared-workspace": mcp_entry}}, ensure_ascii=False, indent=2)
    hooks_snippet = json.dumps({"hooks": _build_claude_hooks_payload(ws_root)}, ensure_ascii=False, indent=2)
    clients = ["claude", "codex", "cursor", "antigravity", "dsh"] if client == "all" else [client]

    if not write:
        print("=== Agent Shared Workspace Onboarding [PREVIEW - 只读预览，未修改任何文件] ===")
        print(f"目标工作空间: {ws_root}")
        print(f"语言模式: {target_lang} | MCP 启动命令: {mcp_entry['command']}")
        print("\n[通用 MCP Server JSON 配置片段]:")
        print(mcp_snippet)

        for c in clients:
            print(f"\n--- {c} ---")
            if c == "claude":
                print(f"规则目标文件: {base_home / '.claude' / 'CLAUDE.md'}")
                print("插件安装（可选）: /plugin marketplace add MAHONGHAO1/agent-shared-workspace")
                print(rule_block.rstrip())
                if include_hooks:
                    print(f"\nHooks 目标文件: {base_home / '.claude' / 'settings.json'}（保留已有 env 等字段）")
                    print(hooks_snippet)
            elif c == "codex":
                print(f"规则目标文件: {base_home / '.codex' / 'AGENTS.md'}")
                print(rule_block.rstrip())
            elif c == "cursor":
                print(f"MCP 配置文件: {base_home / '.cursor' / 'mcp.json'}")
                print(mcp_snippet)
            elif c == "antigravity":
                print("Skill 安装: npx skills add MAHONGHAO1/agent-shared-workspace")
                print("或在 Antigravity MCP 配置中加入上面的 `agent-shared-workspace` JSON 块。")
            elif c == "dsh":
                print(f"规则目标文件: {base_home / '.dsh' / 'AGENTS.md'}")
                print("DSH 插件目录: integrations/deepseek-harness/（内置 shared-workspace Skill）")
                print(rule_block.rstrip())

        print("\n提示: 如需自动写入受管配置文件（带 .bak 备份与幂等标记块），请显式追加 `--write`。")
        return

    print("=== Agent Shared Workspace Onboarding [WRITE MODE] ===")
    print(f"基准用户目录: {base_home} | 工作空间: {ws_root}")
    for c in clients:
        if c == "claude":
            target = base_home / ".claude" / "CLAUDE.md"
            _, bak = _write_marked_markdown(target, rule_block)
            print(f"[OK] claude -> {target}" + (f" (备份: {bak})" if bak else ""))
            if include_hooks:
                settings_path = base_home / ".claude" / "settings.json"
                h_bak = _write_claude_settings_hooks(settings_path, ws_root)
                print(f"[OK] claude hooks -> {settings_path}" + (f" (备份: {h_bak})" if h_bak else ""))
        elif c == "codex":
            target = base_home / ".codex" / "AGENTS.md"
            _, bak = _write_marked_markdown(target, rule_block)
            print(f"[OK] codex -> {target}" + (f" (备份: {bak})" if bak else ""))
        elif c == "dsh":
            target = base_home / ".dsh" / "AGENTS.md"
            _, bak = _write_marked_markdown(target, rule_block)
            print(f"[OK] dsh -> {target}" + (f" (备份: {bak})" if bak else ""))
        elif c == "cursor":
            target = base_home / ".cursor" / "mcp.json"
            bak = _write_cursor_mcp_json(target, mcp_entry)
            print(f"[OK] cursor -> {target}" + (f" (备份: {bak})" if bak else ""))
        elif c == "antigravity":
            print("[INFO] antigravity 请执行 `npx skills add MAHONGHAO1/agent-shared-workspace` 或将上述 MCP JSON 加入配置（未覆盖已有文件）。")


TOPIC_GROUPS: list[tuple[str, str, set[str]]] = [
    (
        "短视频与音视频渲染",
        "Short-Video & Media Rendering",
        {
            "short-video",
            "remotion",
            "threejs",
            "webgl",
            "svg",
            "tts",
            "audio-mix",
            "rendering",
            "glow",
            "script",
            "storytelling",
            "vibe-coding",
            "xiaohongshu",
            "douyin",
            "growth",
        },
    ),
    (
        "多 Agent 协同与桌面环境",
        "Multi-Agent & Desktop Environment",
        {
            "windows",
            "antigravity",
            "codex",
            "claude",
            "dsh",
            "agent",
            "memory",
            "workspace",
            "inbox",
            "powershell",
            "schtasks",
            "daemon",
            "browser",
            "electron",
            "uri-protocol",
            "theme-patch",
            "qclaw",
            "relay",
            "sandbox",
            "privacy",
        },
    ),
    (
        "构建、容器与工程研发",
        "Build, Containers & Engineering",
        {
            "docker",
            "build",
            "ci",
            "macos",
            "python",
            "packaging",
            "subprocess",
            "concurrency",
            "toctou",
            "shell",
            "zsh",
            "expect",
            "network",
            "env",
            "tools",
            "api",
            "security",
            "config",
            "google-ultra",
            "editor-sdk",
        },
    ),
    (
        "文档排版、数据与交付",
        "Docs, Data & Delivery",
        {"docx", "ooxml", "ppt", "image", "image-edit", "data", "delivery", "qc", "workflow"},
    ),
]


def _classify_exp_topic(tags: list[str], lang: str) -> str:
    tag_set = {t.lower() for t in tags if t.lower() != "legacy"}
    best_idx = -1
    best_score = 0
    for idx, (_zh, _en, keywords) in enumerate(TOPIC_GROUPS):
        score = sum(1 for t in tag_set if t in keywords)
        if score > best_score:
            best_score = score
            best_idx = idx
    if best_idx >= 0:
        return TOPIC_GROUPS[best_idx][1] if lang == "en" else TOPIC_GROUPS[best_idx][0]
    return "General & Other" if lang == "en" else "其他通用经验"


def _gather_workspace_overview_counts() -> dict[str, Any]:
    proj_dirs = []
    if WORKSPACE_ROOT.exists():
        proj_dirs = [d for d in WORKSPACE_ROOT.iterdir() if d.is_dir() and PROJECT_DIR_RE.match(d.name)]
    board_rows = _load_board_projects()
    active_rows = [r for r in board_rows if r["active"]]
    exp_entries = _load_exp_entries()
    pending_inbox = 0
    if GLOBAL_INBOX.is_file():
        pending_inbox = sum(1 for it in _parse_inbox_sections(read_text(GLOBAL_INBOX)) if it["status_kind"] == "pending")
    is_repo, dirty_lines, _ = get_dirty_files()
    return {
        "project_count": len(proj_dirs),
        "active_projects": active_rows,
        "exp_entries": exp_entries,
        "pending_inbox_count": pending_inbox,
        "git_is_repo": is_repo,
        "git_dirty_count": len(dirty_lines),
    }


def cmd_digest(write: bool = False, days: int = 7, json_output: bool = False) -> None:
    """Human View: render or write a clean, topic-grouped readable workspace overview."""
    days = max(1, int(days))
    stats = _gather_workspace_overview_counts()
    today_date = datetime.date.today()
    today_str = today_date.strftime("%Y-%m-%d")
    cutoff_str = (today_date - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    is_en = WORKSPACE_LANG == "en"

    active_rows: list[dict[str, Any]] = stats["active_projects"]
    exp_entries: list[dict[str, Any]] = stats["exp_entries"]

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in exp_entries:
        topic = _classify_exp_topic(item["tags"], WORKSPACE_LANG)
        grouped.setdefault(topic, []).append(item)

    recent_exps = [it for it in exp_entries if it["date"] and it["date"] >= cutoff_str]
    git_summary = (
        ("clean" if stats["git_dirty_count"] == 0 else f"{stats['git_dirty_count']} uncommitted")
        if is_en
        else ("干净无未提交改动" if stats["git_dirty_count"] == 0 else f"{stats['git_dirty_count']} 项未提交改动")
    )
    if not stats["git_is_repo"]:
        git_summary = "not a Git repo" if is_en else "非 Git 仓库"

    lines: list[str] = []
    if is_en:
        lines.extend(
            [
                "# Workspace Readable Overview",
                "",
                f"> Auto-generated read-only human digest (Updated: {today_str}). Source of truth remains `{WORKSPACE_FILES['board']}` and `{WORKSPACE_FILES['log']}`.",
                "",
                "## 1. At a Glance",
                "",
                f"- **Projects**: {stats['project_count']} total ({len(active_rows)} active)",
                f"- **Verified Experiences (EXP)**: {len(exp_entries)}",
                f"- **Pending Inbox**: {stats['pending_inbox_count']}",
                f"- **Git Tree**: {git_summary}",
                "",
                "## 2. Active Projects",
                "",
            ]
        )
        if active_rows:
            lines.extend(["| ID | Project | Current Status | Entry |", "| --- | --- | --- | --- |"])
            for r in active_rows:
                lines.append(f"| {r['id']} | `{r['dir']}` | {r['status']} | {r['entry']} |")
        else:
            lines.append("- No active projects right now.")
        lines.extend(["", "## 3. Pitfall & Experience Map (By Domain)", ""])
    else:
        lines.extend(
            [
                "# 工作空间可读总览",
                "",
                f"> 说明：本文件为只读人类导览视图（更新日期：{today_str}），由 `agent-workspace digest --write` 从 `{WORKSPACE_FILES['board']}` 与 `{WORKSPACE_FILES['log']}` 自动聚合生成；日常修改仍以源文档为准。",
                "",
                "## 一、全局一目了然",
                "",
                f"- **项目总数**：{stats['project_count']} 个（当前活跃 {len(active_rows)} 个）",
                f"- **正式经验库（EXP）**：{len(exp_entries)} 条",
                f"- **记忆收件箱待巡检**：{stats['pending_inbox_count']} 条",
                f"- **Git 工作树状态**：{git_summary}",
                "",
                "## 二、当前活跃项目",
                "",
            ]
        )
        if active_rows:
            lines.extend(["| 编号 | 项目目录 | 当前状态 | 接续入口 |", "| --- | --- | --- | --- |"])
            for r in active_rows:
                lines.append(f"| {r['id']} | `{r['dir']}` | {r['status']} | {r['entry']} |")
        else:
            lines.append("- 当前暂无标注进行中的项目。")
        lines.extend(["", "## 三、按领域浏览避坑地图", ""])

    topic_order = [g[1] if is_en else g[0] for g in TOPIC_GROUPS] + [
        "General & Other" if is_en else "其他通用经验"
    ]
    for topic in topic_order:
        items_in_group = grouped.get(topic, [])
        if not items_in_group:
            continue
        lines.append(f"### {topic}（{len(items_in_group)} 条）" if not is_en else f"### {topic} ({len(items_in_group)})")
        lines.append("")
        for it in items_in_group:
            loc_badge = "下沉项目" if ("下沉" in it["location"] or "sunk" in it["location"].lower()) else "正文"
            if is_en:
                loc_badge = "sunk" if loc_badge == "下沉项目" else "log"
            tags_preview = ", ".join(it["tags"][:4])
            meta_suffix = f"（{it['date']} · {loc_badge}" + (f" · {tags_preview}" if tags_preview else "") + "）"
            lines.append(f"- **{it['id']}**｜{it['title']}{meta_suffix}")
        lines.append("")

    if is_en:
        lines.extend([f"## 4. Recent Highlights (Last {days} Days)", ""])
    else:
        lines.extend([f"## 四、近期动态（最近 {days} 天）", ""])
    if recent_exps:
        for it in recent_exps[:12]:
            lines.append(f"- `{it['date']}` **{it['id']}**：{it['title']}")
    else:
        lines.append("- No new EXP entries in this window." if is_en else "- 该时间窗口内暂无新增 EXP 条目。")
    lines.append("")

    digest_md = "\n".join(lines)
    if write:
        with WorkspaceLock():
            GLOBAL_DIGEST.parent.mkdir(parents=True, exist_ok=True)
            write_text(GLOBAL_DIGEST, digest_md)

    if json_output:
        _emit_json(
            "digest",
            True,
            {
                "written": write,
                "output_path": str(GLOBAL_DIGEST),
                "days": days,
                "summary": {
                    "project_count": stats["project_count"],
                    "active_project_count": len(active_rows),
                    "exp_count": len(exp_entries),
                    "pending_inbox_count": stats["pending_inbox_count"],
                    "git_dirty_count": stats["git_dirty_count"],
                },
                "active_projects": [
                    {"id": r["id"], "dir": r["dir"], "status": r["status"], "entry": r["entry"]}
                    for r in active_rows
                ],
                "topics": [
                    {
                        "name": topic,
                        "count": len(grouped[topic]),
                        "entries": [
                            {"id": it["id"], "date": it["date"], "title": it["title"], "tags": it["tags"]}
                            for it in grouped[topic]
                        ],
                    }
                    for topic in topic_order
                    if grouped.get(topic)
                ],
                "recent_exps": [
                    {"id": it["id"], "date": it["date"], "title": it["title"]} for it in recent_exps[:12]
                ],
                "markdown": digest_md,
            },
        )
        return

    if write:
        print(f"已生成人类可读总览: {GLOBAL_DIGEST}")
        print(f"包含 {len(active_rows)} 个活跃项目、{len(exp_entries)} 条经验（按领域分组）与最近 {days} 天动态。")
    else:
        print(digest_md.rstrip())


def _extract_safe_preferences() -> list[str]:
    """Read concise work preferences, strictly skipping private personal profile docs."""
    if not GLOBAL_PREFERENCES.is_file():
        return []
    if GLOBAL_PREFERENCES.name in PRIVACY_EXCLUDED_FILENAMES:
        return []
    lines_out: list[str] = []
    for raw_ln in read_text(GLOBAL_PREFERENCES).splitlines():
        s = raw_ln.strip()
        if re.match(r"^##\s+.*(?:已压缩历史|Compressed History)", s, re.IGNORECASE):
            break
        if s.startswith("## ") or s.startswith("- "):
            lines_out.append(s)
    return lines_out


def _extract_project_brief_context(p_dir: Path) -> dict[str, str]:
    spec_lines: list[str] = []
    for spec_rel in ("00_项目说明/项目说明.md", "README.md"):
        sp = p_dir / spec_rel
        if sp.is_file() and sp.name not in PRIVACY_EXCLUDED_FILENAMES:
            for ln in read_text(sp).splitlines():
                if ln.strip():
                    spec_lines.append(ln.strip())
                if len(spec_lines) >= 10:
                    break
            break

    handoff_latest = ""
    hp = p_dir / WORKSPACE_PROJECT["handoff_relpath"]
    if hp.is_file() and hp.name not in PRIVACY_EXCLUDED_FILENAMES:
        h_text = read_text(hp).strip()
        blocks = [b.strip() for b in re.split(r"(?=^##\s+)", h_text, flags=re.MULTILINE) if b.strip().startswith("## ")]
        handoff_latest = blocks[-1] if blocks else "\n".join(h_text.splitlines()[-15:])

    return {
        "dir": p_dir.name,
        "spec_excerpt": "\n".join(spec_lines),
        "latest_handoff": handoff_latest,
    }


def _rank_relevant_exps(exp_entries: list[dict[str, Any]], context_text: str, limit: int = 8) -> list[dict[str, Any]]:
    if not exp_entries:
        return []
    if not context_text.strip():
        return exp_entries[:limit]
    ranked = _bm25_rank_entries(
        exp_entries,
        query=context_text,
        synonym_groups=WORKSPACE_SEARCH_SYNONYMS,
        top=limit,
    )
    if ranked:
        return [hit["entry"] for hit in ranked]
    return exp_entries[:limit]


def _render_brief_markdown(
    stats: dict[str, Any],
    proj_ctx: dict[str, str] | None,
    pref_lines: list[str],
    rel_exps: list[dict[str, Any]],
) -> str:
    sections: list[str] = [
        f"# Agent Workspace Cold-Start Brief (`{WORKSPACE_ROOT}`)",
        "",
        "## Summary",
        f"- lang={WORKSPACE_LANG} | tag_policy={WORKSPACE_TAG_POLICY} | projects={stats['project_count']} (active={len(stats['active_projects'])}) | exp={len(stats['exp_entries'])} | pending_inbox={stats['pending_inbox_count']} | git_dirty={stats['git_dirty_count']}",
    ]
    if proj_ctx:
        sections.extend(["", f"## Target Project: {proj_ctx['dir']}"])
        if proj_ctx["spec_excerpt"]:
            sections.extend(["### Spec", proj_ctx["spec_excerpt"]])
        if proj_ctx["latest_handoff"]:
            sections.extend(["### Latest Handoff", proj_ctx["latest_handoff"]])

    sections.extend(["", "## Active Projects"])
    if stats["active_projects"]:
        for r in stats["active_projects"]:
            sections.append(f"- `{r['id']}` {r['dir']}: {r['status']}")
    else:
        sections.append("- (none)")

    if rel_exps:
        sections.extend(["", "## Relevant EXP Index"])
        for it in rel_exps:
            tag_part = " ".join(f"#{t}" for t in it["tags"])
            sections.append(f"- {it['id']}｜{it['title']}" + (f" [{tag_part}]" if tag_part else ""))

    if pref_lines:
        sections.extend(["", "## Core Work Preferences (Privacy-Safe)"])
        sections.extend(pref_lines)

    return "\n".join(sections).strip() + "\n"


def cmd_brief(proj_key: str | None = None, budget: int = 3000, json_output: bool = False) -> None:
    """Agent View: single-hop privacy-safe cold-start context packet with budget trimming."""
    budget = max(400, int(budget))
    proj_ctx: dict[str, str] | None = None
    if proj_key:
        p_dir = find_project_dir(proj_key)
        if not p_dir:
            print(f"错误: 找不到项目 '{proj_key}'", file=sys.stderr)
            sys.exit(1)
        proj_ctx = _extract_project_brief_context(p_dir)

    stats = _gather_workspace_overview_counts()
    raw_prefs = _extract_safe_preferences()
    context_seed = (proj_ctx["dir"] + "\n" + proj_ctx["spec_excerpt"] + "\n" + proj_ctx["latest_handoff"]) if proj_ctx else ""
    all_exps = _rank_relevant_exps(stats["exp_entries"], context_seed, limit=8)

    prefs_used = list(raw_prefs)
    exps_used = list(all_exps)
    proj_used = dict(proj_ctx) if proj_ctx else None

    rendered = _render_brief_markdown(stats, proj_used, prefs_used, exps_used)
    if len(rendered) > budget:
        prefs_used = prefs_used[:8]
        rendered = _render_brief_markdown(stats, proj_used, prefs_used, exps_used)
    if len(rendered) > budget:
        prefs_used = []
        rendered = _render_brief_markdown(stats, proj_used, prefs_used, exps_used)
    for cap in (4, 2, 0):
        if len(rendered) <= budget:
            break
        exps_used = all_exps[:cap]
        rendered = _render_brief_markdown(stats, proj_used, prefs_used, exps_used)
    if len(rendered) > budget and proj_used and proj_used.get("spec_excerpt"):
        proj_used["spec_excerpt"] = "\n".join(proj_used["spec_excerpt"].splitlines()[:5])
        rendered = _render_brief_markdown(stats, proj_used, prefs_used, exps_used)
    if len(rendered) > budget:
        marker = "\n...(truncated to budget)\n"
        rendered = rendered[: max(100, budget - len(marker))].rstrip() + marker

    if json_output:
        _emit_json(
            "brief",
            True,
            {
                "budget": budget,
                "char_count": len(rendered),
                "privacy_excluded_files": sorted(PRIVACY_EXCLUDED_FILENAMES),
                "summary": {
                    "lang": WORKSPACE_LANG,
                    "tag_policy": WORKSPACE_TAG_POLICY,
                    "project_count": stats["project_count"],
                    "active_project_count": len(stats["active_projects"]),
                    "exp_count": len(stats["exp_entries"]),
                    "pending_inbox_count": stats["pending_inbox_count"],
                    "git_dirty_count": stats["git_dirty_count"],
                },
                "target_project": proj_used,
                "active_projects": [
                    {"id": r["id"], "dir": r["dir"], "status": r["status"]} for r in stats["active_projects"]
                ],
                "relevant_exps": [
                    {"id": it["id"], "title": it["title"], "tags": it["tags"], "location": it["location"]}
                    for it in exps_used
                ],
                "preferences_included": bool(prefs_used),
                "preferences": prefs_used,
                "markdown": rendered,
            },
        )
        return

    print(rendered.rstrip())


# -------------------------------------------------------------
# Main CLI Router
# -------------------------------------------------------------
def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    parser = argparse.ArgumentParser(description="Multi-Agent Workspace Hub CLI")
    parser.add_argument(
        "--version", action="version", version=f"agent-workspace {cli_version()}"
    )
    parser.add_argument(
        "--workspace", default=None, help="显式指定工作空间根目录（优先级高于当前工作目录）"
    )
    subparsers = parser.add_subparsers(dest="command")

    # --- init ---
    init_p = subparsers.add_parser("init", help="初始化共享工作空间骨架文档与配置")
    init_p.add_argument("--lang", choices=["zh", "en"], default="zh", help="骨架文档语言（默认 zh）")
    init_p.add_argument("--no-git", action="store_true", help="跳过 git init")

    # --- exp ---
    exp_parser = subparsers.add_parser("exp", help="查询、沉淀与修订踩坑经验")
    exp_sub = exp_parser.add_subparsers(dest="exp_command")

    # exp search
    exp_search_p = exp_sub.add_parser("search", help="按关键词和/或标签搜索经验索引")
    exp_search_p.add_argument("query", nargs="?", default="", help="关键词（可选，与 --tag 组合或单独使用）")
    exp_search_p.add_argument("--tag", action="append", default=None, help="按标签筛选（支持逗号分隔或多次传参）")
    exp_search_p.add_argument("--list-tags", action="store_true", help="列出所有已登记标签及频次")
    exp_search_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    # exp get
    exp_get_p = exp_sub.add_parser("get", help="查看指定 EXP 条目详情")
    exp_get_p.add_argument("exp_id", help="经验编号，如 EXP-146")
    exp_get_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    # exp add
    exp_add_p = exp_sub.add_parser("add", help="沉淀新增经验条目")
    exp_add_p.add_argument("--title", required=True, help="一句话标题/结论")
    exp_add_p.add_argument("--type", default="踩坑+复用方法", help="类型，默认'踩坑+复用方法'")
    exp_add_p.add_argument("--tag", action="append", default=None, help="分类标签（如 --tag docker,linux）")
    exp_add_p.add_argument("--phenomenon", default="", help="触发条件与现象")
    exp_add_p.add_argument("--cause", default="", help="定位与根本原因")
    exp_add_p.add_argument("--solution", default="", help="解决步骤与处理")
    exp_add_p.add_argument("--criteria", default="", help="判据与验证结论")
    exp_add_p.add_argument("--sink", default=None, help="下沉目标项目编号/目录（若提供则落盘到该项目docs）")
    exp_add_p.add_argument("--agent", default="Agent", help="记录主体 Agent")

    # exp update
    exp_up_p = exp_sub.add_parser("update", help="为已有经验追加补充更新")
    exp_up_p.add_argument("exp_id", help="经验编号，如 EXP-146")
    exp_up_p.add_argument("--note", required=True, help="补充内容或验证结论")
    exp_up_p.add_argument("--agent", default="Agent", help="记录主体 Agent")

    # exp recommend
    exp_rec_p = exp_sub.add_parser("recommend", help="基于项目上下文或自然语言描述智能推荐最相关 EXP")
    exp_rec_p.add_argument("--project", default=None, help="目标项目编号或名称（如 131 或 P131）")
    exp_rec_p.add_argument("--query", default="", help="补充自然语言描述或排障症状")
    exp_rec_p.add_argument("--top", type=int, default=5, help="返回前 N 条推荐（默认 5）")
    exp_rec_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    # --- inbox ---
    inbox_parser = subparsers.add_parser("inbox", help="两阶段记忆收件箱（暂存、巡检与提升）")
    inbox_sub = inbox_parser.add_subparsers(dest="inbox_command")

    inbox_add_p = inbox_sub.add_parser("add", help="暂存待确认的候选经验到记忆收件箱")
    inbox_add_p.add_argument("--title", required=True, help="候选经验一句话标题")
    inbox_add_p.add_argument("--source", default="Agent", help="来源 Agent 或项目")
    inbox_add_p.add_argument("--tag", action="append", default=None, help="分类标签（如 --tag docker,linux）")
    inbox_add_p.add_argument("--suggestion", default="", help="建议归属")
    inbox_add_p.add_argument("--phenomenon", default="", help="触发条件与现象")
    inbox_add_p.add_argument("--cause", default="", help="定位与原因")
    inbox_add_p.add_argument("--solution", default="", help="处理与正确做法")
    inbox_add_p.add_argument("--criteria", default="", help="验证判据")
    inbox_add_p.add_argument("--content", default="", help="自由格式候选内容")

    inbox_list_p = inbox_sub.add_parser("list", help="列出收件箱候选条目")
    inbox_list_p.add_argument(
        "--status",
        choices=["pending", "promoted", "dismissed", "closed", "all"],
        default="all",
        help="按状态筛选（pending/promoted/dismissed/closed/all，默认 all）",
    )
    inbox_list_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    inbox_promote_p = inbox_sub.add_parser("promote", help="将收件箱条目原子提升为正式 EXP-XXX（支持多条合并或并入已有 EXP）")
    inbox_promote_p.add_argument("inbox_ids", nargs="+", help="收件箱编号，如 INBOX-001 或 INBOX-007 INBOX-008")
    inbox_promote_p.add_argument("--type", default="踩坑+复用方法", help="经验类型")
    inbox_promote_p.add_argument("--sink", default=None, help="下沉目标项目编号/目录")
    inbox_promote_p.add_argument("--agent", default="Agent", help="提升确认主体")
    inbox_promote_p.add_argument("--title", default=None, help="可选覆盖标题")
    inbox_promote_p.add_argument("--tag", action="append", default=None, help="可选覆盖标签（如 --tag remotion,tts）")
    inbox_promote_p.add_argument("--merge-into", default=None, help="并入已有 EXP 编号（如 EXP-046）")

    inbox_dismiss_p = inbox_sub.add_parser("dismiss", help="驳回/归档收件箱中的低价值或过期候选")
    inbox_dismiss_p.add_argument("inbox_id", help="收件箱编号，如 INBOX-001 或 001")
    inbox_dismiss_p.add_argument("--reason", default="", help="驳回或归档原因")

    inbox_archive_p = inbox_sub.add_parser("archive", help="将已提升/已驳回的收件箱条目迁移至同目录归档文件")
    inbox_archive_p.add_argument("--dry-run", action="store_true", help="仅预览将归档的条目，不修改文件")

    # --- project ---
    proj_parser = subparsers.add_parser("project", help="项目管理与 SOP 建项")
    proj_sub = proj_parser.add_subparsers(dest="proj_command")
    proj_list_p = proj_sub.add_parser("list", help="列出所有项目")
    proj_list_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    proj_new_p = proj_sub.add_parser("new", help="按 SOP 规范创建新项目")
    proj_new_p.add_argument("name", help="项目简短名称")
    proj_new_p.add_argument("--owner", default="Agent", help="负责人或执行主体")

    proj_up_p = proj_sub.add_parser("update", help="更新项目状态与接续入口")
    proj_up_p.add_argument("project", help="项目编号或名称")
    proj_up_p.add_argument("--status", required=True, help="最新状态说明")
    proj_up_p.add_argument("--entry", default=None, help="接续入口路径")

    proj_audit_p = proj_sub.add_parser("audit", help="只读审计项目磁盘占用、可重建缓存与完全重复大文件")
    proj_audit_p.add_argument("project", nargs="?", default=None, help="项目编号或名称（省略则总览全工作空间项目体积）")
    proj_audit_p.add_argument("--top", type=int, default=10, help="显示前 N 个最大项目或单文件（默认 10）")
    proj_audit_p.add_argument("--min-dup-mb", type=float, default=5.0, help="重复大文件核验下限 MB（默认 5.0）")
    proj_audit_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    # --- handoff ---
    handoff_parser = subparsers.add_parser("handoff", help="多 Agent 交接记录管理")
    handoff_parser.add_argument("project_or_action", help="项目编号/名称，或 migrate")
    handoff_parser.add_argument("project", nargs="?", help="migrate 模式下的项目编号/名称")
    handoff_parser.add_argument("--agent", help="执行主体 Agent 名字（记录模式必填）")
    handoff_parser.add_argument("--status", help="最新状态（记录模式必填）")
    handoff_parser.add_argument("--done", help="已完成工作清单（记录模式必填）")
    handoff_parser.add_argument("--evidence", default="", help="关键证据路径或核验证明")
    handoff_parser.add_argument("--todo", default="", help="未完成与下一步计划")

    # --- setup ---
    setup_p = subparsers.add_parser("setup", help="生成或写入各 Agent 客户端（Claude/Codex/Cursor/Antigravity/DSH）接入配置")
    setup_p.add_argument(
        "--client",
        choices=["all", "claude", "codex", "cursor", "antigravity", "dsh"],
        default="all",
        help="目标客户端（默认 all）",
    )
    setup_p.add_argument("--lang", choices=["zh", "en"], default=None, help="引导规则文本语言")
    setup_p.add_argument("--workspace", default=None, help="指定工作空间路径（默认当前工作空间）")
    setup_p.add_argument("--command", dest="command_mode", choices=["auto", "uvx", "pip"], default="auto", help="MCP 启动方式")
    setup_p.add_argument("--write", action="store_true", help="显式写入配置文件（带 .bak 备份与幂等标记块）")
    setup_p.add_argument("--home-dir", default=None, help="覆盖基准用户目录（默认 Path.home()）")
    setup_p.add_argument("--hooks", action="store_true", help="为 Claude Code 合并 SessionStart/Stop 自动冷启动与收尾提醒 hooks")

    # --- brief, digest, status, guard, doctor, hook, check-staged & commit ---
    brief_p = subparsers.add_parser("brief", help="生成面向 Agent 的脱敏冷启动上下文包（严格排除个人隐私档案）")
    brief_p.add_argument("--project", default=None, help="目标项目编号或名称")
    brief_p.add_argument("--budget", type=int, default=3000, help="最大输出字符预算（默认 3000）")
    brief_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    digest_p = subparsers.add_parser("digest", help="生成面向人类的工作空间可读总览（支持按领域逛避坑地图）")
    digest_p.add_argument("--write", action="store_true", help="写入工作空间可读总览文件（默认仅终端预览）")
    digest_p.add_argument("--days", type=int, default=7, help="近期动态时间窗口天数（默认 7）")
    digest_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    status_p = subparsers.add_parser("status", help="查看活跃项目与工作区状态")
    status_p.add_argument("--guard", action="store_true", help="若有未提交改动则打印警告并返回退出码 1")
    status_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")
    guard_p = subparsers.add_parser("guard", help="巡检工作树是否干净（有未提交改动则返回退出码 1）")
    guard_p.add_argument("--warn-only", action="store_true", help="仅打印温和提醒并始终返回退出码 0（适用于 Stop hook）")
    doctor_p = subparsers.add_parser("doctor", help="只读全面体检：配置、EXP 一致性、收件箱积压、项目编号与 Git 守卫")
    doctor_p.add_argument("--strict", action="store_true", help="若存在任何 warning 也返回退出码 1")
    doctor_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    hook_parser = subparsers.add_parser("hook", help="管理工作区本机 Git pre-commit 红线守卫")
    hook_sub = hook_parser.add_subparsers(dest="hook_command")
    hook_install_p = hook_sub.add_parser("install", help="安装受管 .git/hooks/pre-commit 红线守卫")
    hook_install_p.add_argument("--force", action="store_true", help="覆盖已存在的非受管自定义 pre-commit hook")
    hook_sub.add_parser("uninstall", help="卸载受管的 .git/hooks/pre-commit 守卫")
    hook_status_p = hook_sub.add_parser("status", help="检查 pre-commit hook 安装与托管状态")
    hook_status_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    check_staged_p = subparsers.add_parser("check-staged", help="只读检查 Git 暂存区红线（EXP 损坏 / 标签违规 / 明文凭证）")
    check_staged_p.add_argument("--json", dest="json_output", action="store_true", help="输出结构化 JSON")

    commit_p = subparsers.add_parser("commit", help="提交工作区全局文档与项目变更到本地 Git")
    commit_p.add_argument("-m", "--message", required=True, help="提交日志")

    args = parser.parse_args()
    if args.workspace:
        _configure_workspace_globals(Path(args.workspace))

    try:
        if args.command == "init":
            cmd_init(lang=args.lang, no_git=args.no_git)
        elif args.command == "exp":
            if args.exp_command == "search":
                cmd_exp_search(
                    args.query,
                    raw_tags=args.tag,
                    list_tags=args.list_tags,
                    json_output=args.json_output,
                )
            elif args.exp_command == "get":
                cmd_exp_get(args.exp_id, json_output=args.json_output)
            elif args.exp_command == "add":
                cmd_exp_add(
                    title=args.title,
                    exp_type=args.type,
                    phenomenon=args.phenomenon,
                    cause=args.cause,
                    solution=args.solution,
                    criteria=args.criteria,
                    sink_proj=args.sink,
                    agent=args.agent,
                    raw_tags=args.tag,
                )
            elif args.exp_command == "update":
                cmd_exp_update(args.exp_id, args.note, args.agent)
            elif args.exp_command == "recommend":
                cmd_exp_recommend(
                    proj_key=args.project,
                    query=args.query,
                    top=args.top,
                    json_output=args.json_output,
                )
            else:
                exp_parser.print_help()
        elif args.command == "inbox":
            if args.inbox_command == "add":
                cmd_inbox_add(
                    title=args.title,
                    source=args.source,
                    raw_tags=args.tag,
                    suggestion=args.suggestion,
                    phenomenon=args.phenomenon,
                    cause=args.cause,
                    solution=args.solution,
                    criteria=args.criteria,
                    content_note=args.content,
                )
            elif args.inbox_command == "list":
                cmd_inbox_list(status_filter=args.status, json_output=args.json_output)
            elif args.inbox_command == "promote":
                cmd_inbox_promote(
                    inbox_ids=args.inbox_ids,
                    exp_type=args.type,
                    sink_proj=args.sink,
                    agent=args.agent,
                    title_override=args.title,
                    raw_tags=args.tag,
                    merge_into=args.merge_into,
                )
            elif args.inbox_command == "dismiss":
                cmd_inbox_dismiss(inbox_id=args.inbox_id, reason=args.reason)
            elif args.inbox_command == "archive":
                cmd_inbox_archive(dry_run=args.dry_run)
            else:
                inbox_parser.print_help()
        elif args.command == "project":
            if args.proj_command == "list":
                cmd_project_list(json_output=args.json_output)
            elif args.proj_command == "new":
                cmd_project_new(args.name, args.owner)
            elif args.proj_command == "update":
                cmd_project_update(args.project, args.status, args.entry)
            elif args.proj_command == "audit":
                cmd_project_audit(
                    proj_key=args.project,
                    top=args.top,
                    min_dup_mb=args.min_dup_mb,
                    json_output=args.json_output,
                )
            else:
                proj_parser.print_help()
        elif args.command == "brief":
            cmd_brief(proj_key=args.project, budget=args.budget, json_output=args.json_output)
        elif args.command == "digest":
            cmd_digest(write=args.write, days=args.days, json_output=args.json_output)
        elif args.command == "setup":
            cmd_setup(
                client=args.client,
                lang=args.lang,
                workspace=args.workspace,
                command_mode=args.command_mode,
                write=args.write,
                home_dir=args.home_dir,
                include_hooks=args.hooks,
            )
        elif args.command == "handoff":
            if args.project_or_action == "migrate":
                if not args.project:
                    handoff_parser.error("handoff migrate 需要项目编号或名称")
                cmd_handoff_migrate(args.project)
            else:
                if not args.agent or not args.status or not args.done:
                    handoff_parser.error("记录模式需要 --agent、--status、--done")
                cmd_handoff_record(
                    proj_key=args.project_or_action,
                    agent=args.agent,
                    status=args.status,
                    done=args.done,
                    evidence=args.evidence,
                    todo=args.todo,
                )
        elif args.command == "status":
            cmd_status(guard=args.guard, json_output=args.json_output)
        elif args.command == "guard":
            cmd_guard(warn_only=args.warn_only)
        elif args.command == "doctor":
            cmd_doctor(strict=args.strict, json_output=args.json_output)
        elif args.command == "hook":
            if args.hook_command in ("install", "uninstall", "status"):
                cmd_hook(
                    args.hook_command,
                    force=getattr(args, "force", False),
                    json_output=getattr(args, "json_output", False),
                )
            else:
                hook_parser.print_help()
        elif args.command == "check-staged":
            cmd_check_staged(json_output=args.json_output)
        elif args.command == "commit":
            cmd_commit(args.message)
        else:
            parser.print_help()
    except TimeoutError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
