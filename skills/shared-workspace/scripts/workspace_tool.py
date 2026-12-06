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
import json
import os
import re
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
CLI_VERSION = "0.2.1"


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
    "index": "",
}

DEFAULT_FILES_EN = {
    "agents": "AGENTS.md",
    "board": "WORKSPACE.md",
    "log": "EXPERIENCES.md",
    "sop": "NEW_PROJECT_SOP.md",
    "inbox": "INBOX.md",
    "index": "",
}

DEFAULT_PROJECT_CFG = {
    "prefix": "Project_",
    "layout": "compact",
    "handoff_relpath": "docs/当前状态与交接.md",
    "sink_relpath": "docs/踩坑与复用经验.md",
}

CONFIG_FILENAME = "workspace.config.json"
LOCK_FILENAME = ".workspace.lock"
PROJECT_DIR_RE = re.compile(r"^Project_?(\d+)_(.+)$")
_INVALID_PROJ_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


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
                for key in ("agents", "board", "log", "sop", "inbox", "index"):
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
            return lang, files, project_cfg
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            _warn_stderr(f"警告: 配置文件 {cfg_path} 解析失败（{exc}），已回退默认配置。")

    if (root / DEFAULT_FILES_EN["log"]).exists() or (root / DEFAULT_FILES_EN["board"]).exists():
        if not (root / DEFAULT_FILES_ZH["log"]).exists() and not (root / DEFAULT_FILES_ZH["board"]).exists():
            return "en", dict(DEFAULT_FILES_EN), dict(DEFAULT_PROJECT_CFG)

    return "zh", dict(DEFAULT_FILES_ZH), dict(DEFAULT_PROJECT_CFG)


WORKSPACE_ROOT = resolve_workspace_root()
WORKSPACE_LANG, WORKSPACE_FILES, WORKSPACE_PROJECT = load_workspace_config(WORKSPACE_ROOT)
GLOBAL_LOG = WORKSPACE_ROOT / WORKSPACE_FILES["log"]
GLOBAL_BOARD = WORKSPACE_ROOT / WORKSPACE_FILES["board"]
SOP_FILE = WORKSPACE_ROOT / WORKSPACE_FILES["sop"]
AGENTS_FILE = WORKSPACE_ROOT / WORKSPACE_FILES["agents"]
GLOBAL_INBOX = WORKSPACE_ROOT / WORKSPACE_FILES["inbox"]
GLOBAL_INDEX = (WORKSPACE_ROOT / WORKSPACE_FILES["index"]) if WORKSPACE_FILES.get("index") else None
LOCK_FILE = WORKSPACE_ROOT / LOCK_FILENAME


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
    """Normalize tags from repeated --tag flags or comma/space-separated values."""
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
                result.append(clean)
    return result


def extract_hashtags(text: str) -> list[str]:
    """Extract #tag tokens from markdown text without matching markdown headings."""
    tags: list[str] = []
    for match in re.finditer(r"(?:^|[\s（(\[|，,])#([^\s#|,，。）)\]]+)", text):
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


def cmd_exp_list_tags() -> None:
    if not GLOBAL_LOG.exists():
        print(f"Error: {GLOBAL_LOG} not found.", file=sys.stderr)
        sys.exit(1)

    content = read_text(GLOBAL_LOG)
    tags_by_exp: dict[str, set[str]] = {}
    display_name: dict[str, str] = {}
    index_locations: dict[str, str] = {}

    for line in content.splitlines():
        m_row = re.match(r"^\|\s*(EXP-\d+)\s*\|", line)
        if m_row:
            eid = _normalize_exp_id(m_row.group(1))
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 6:
                index_locations[eid] = parts[5]
            bucket = tags_by_exp.setdefault(eid, set())
            for tag in extract_hashtags(line):
                key = tag.lower()
                bucket.add(key)
                display_name.setdefault(key, tag)

    for eid, sec in _extract_exp_sections(content).items():
        bucket = tags_by_exp.setdefault(eid, set())
        for sec_line in sec.splitlines():
            if sec_line.startswith("### ") or sec_line.startswith("## ") or sec_line.startswith("- 标签：") or sec_line.startswith("- Tags:"):
                for tag in extract_hashtags(sec_line):
                    key = tag.lower()
                    bucket.add(key)
                    display_name.setdefault(key, tag)

    for eid, (_sfile, sec) in _collect_sunk_sections(index_locations).items():
        bucket = tags_by_exp.setdefault(eid, set())
        for sec_line in sec.splitlines():
            if sec_line.startswith("### ") or sec_line.startswith("## ") or sec_line.startswith("- 标签：") or sec_line.startswith("- Tags:"):
                for tag in extract_hashtags(sec_line):
                    key = tag.lower()
                    bucket.add(key)
                    display_name.setdefault(key, tag)

    counts: dict[str, int] = {}
    for tag_set in tags_by_exp.values():
        for key in tag_set:
            counts[key] = counts.get(key, 0) + 1

    if not counts:
        print("当前暂无已登记标签。使用 `exp add --tag <标签>` 为经验打标。")
        return

    print("=== 经验标签统计 ===")
    for key, cnt in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        print(f"#{display_name[key]} ({cnt})")


def cmd_exp_search(query: str = "", raw_tags: list[str] | None = None, list_tags: bool = False) -> None:
    if list_tags:
        cmd_exp_list_tags()
        return

    tags = parse_tags(raw_tags)
    if not query and not tags:
        print("错误: 请至少提供检索关键词或 --tag 标签。", file=sys.stderr)
        sys.exit(1)

    if not GLOBAL_LOG.exists():
        print(f"Error: {GLOBAL_LOG} not found.", file=sys.stderr)
        sys.exit(1)

    content = read_text(GLOBAL_LOG)

    cond_parts: list[str] = []
    if query:
        cond_parts.append(f"关键词: '{query}'")
    if tags:
        cond_parts.append("标签: " + " ".join(f"#{t}" for t in tags))
    print(f"=== 搜索踩坑与复用经验 ({'，'.join(cond_parts)}) ===")

    ordered_ids: list[str] = []
    seen_ids: set[str] = set()
    index_rows: dict[str, str] = {}
    index_locations: dict[str, str] = {}

    for line in content.splitlines():
        m_row = re.match(r"^\|\s*(EXP-\d+)\s*\|", line)
        if m_row:
            eid = _normalize_exp_id(m_row.group(1))
            index_rows[eid] = line
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 6:
                index_locations[eid] = parts[5]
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

    q_lower = query.lower()
    matches = 0
    for eid in ordered_ids:
        row_line = index_rows.get(eid, "")
        body_sec = body_sections.get(eid, "")
        sunk_info = sunk_sections.get(eid)
        sunk_sec = sunk_info[1] if sunk_info else ""

        combined_text = "\n".join(part for part in (row_line, body_sec, sunk_sec) if part)
        q_ok = (not q_lower) or (q_lower in combined_text.lower())
        t_ok = text_matches_tags(combined_text, tags)
        if not (q_ok and t_ok):
            continue

        matches += 1
        if row_line:
            print(row_line)
            if q_lower and q_lower not in row_line.lower():
                detail_src = sunk_sec or body_sec
                if detail_src:
                    snippet = "\n".join(detail_src.splitlines()[:6])
                    print(f"{snippet}\n---")
        else:
            detail_src = body_sec or sunk_sec
            snippet = "\n".join(detail_src.splitlines()[:10])
            print(f"\n{snippet}\n---")

    if matches == 0:
        print("无匹配经验条目。")
    else:
        print(f"\n共找到 {matches} 条匹配记录。使用 'exp get EXP-xxx' 查看具体详情。")


def cmd_exp_get(exp_id: str) -> None:
    exp_id = _normalize_exp_id(exp_id)

    if not GLOBAL_LOG.exists():
        print(f"Error: {GLOBAL_LOG} not found.", file=sys.stderr)
        sys.exit(1)

    content = read_text(GLOBAL_LOG)
    lines = content.splitlines()

    found_index = False
    location = None
    row_pat = re.compile(rf"^\|\s*{re.escape(exp_id)}\s*\|")
    for line in lines:
        if row_pat.match(line):
            print(f"【索引登记】: {line}")
            found_index = True
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 6:
                location = parts[5]
            break

    body_sections = _extract_exp_sections(content)
    found_body = False
    if exp_id in body_sections:
        print(body_sections[exp_id])
        found_body = True

    if not found_body and location and ("下沉" in location or "sunk" in location.lower()):
        print(f"\n该条目细节已下沉至项目文档: {location}")
        sink_file = _resolve_sunk_file(location)
        if sink_file is not None and sink_file.is_file():
            sunk_sections = _extract_exp_sections(read_text(sink_file))
            if exp_id in sunk_sections:
                print(f"\n{sunk_sections[exp_id]}")
                found_body = True

    if not found_index and not found_body:
        print(f"错误: 未找到经验条目 {exp_id}。", file=sys.stderr)
        sys.exit(1)

    if found_index and not found_body and not (location and ("下沉" in location or "sunk" in location.lower())):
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

    tags = parse_tags(raw_tags)
    tag_str = " ".join(f"#{t}" for t in tags)
    display_title = sanitize_table_cell(title)
    if not display_title:
        print("错误: 经验标题不能为空。", file=sys.stderr)
        sys.exit(1)

    if tags:
        existing_tags = {t.lower() for t in extract_hashtags(display_title)}
        missing_tags = [f"#{t}" for t in tags if t.lower() not in existing_tags]
        if missing_tags:
            display_title = f"{display_title} {' '.join(missing_tags)}"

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
    if not GLOBAL_INBOX.exists():
        return 0
    content = read_text(GLOBAL_INBOX)
    max_id = 0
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
    tags = parse_tags(raw_tags)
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


def cmd_inbox_list(status_filter: str = "all") -> None:
    if not GLOBAL_INBOX.exists():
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


def cmd_inbox_promote(
    inbox_id: str,
    exp_type: str = "踩坑+复用方法",
    sink_proj: str | None = None,
    agent: str = "Agent",
    title_override: str | None = None,
) -> str:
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

        if target["status_kind"] == "promoted":
            print(f"错误: {norm_id} 已提升（{target['status_raw']}），跳过重复提升。", file=sys.stderr)
            sys.exit(1)
        if target["status_kind"] == "closed":
            print(f"错误: {norm_id} 已关闭/驳回（{target['status_raw']}），无法提升。", file=sys.stderr)
            sys.exit(1)

        block = target["block"]
        raw_title = re.sub(
            rf"^##\s+{re.escape(norm_id)}(?:｜\d{{4}}-\d{{2}}-\d{{2}}｜|\s+)",
            "",
            target["header"],
        ).strip()
        final_title = (title_override or raw_title).strip()
        tags = extract_hashtags(block)

        phenomenon = _extract_inbox_field(block, ("现象", "Phenomenon"))
        cause = _extract_inbox_field(block, ("定位", "原因", "Cause"))
        solution = _extract_inbox_field(block, ("处理", "正确做法", "Solution"))
        criteria = _extract_inbox_field(block, ("判据", "验证", "Criteria"))
        source = _extract_inbox_field(block, ("来源", "Source"))
        candidate_body = _extract_candidate_body(block)

        if candidate_body:
            if not solution:
                solution = candidate_body
            elif candidate_body not in solution:
                solution = f"{solution}\n补充内容：{candidate_body}"

        if not phenomenon and source:
            phenomenon = f"来自收件箱 {norm_id}（{source}）"

        exp_id = cmd_exp_add(
            title=final_title,
            exp_type=exp_type,
            phenomenon=phenomenon,
            cause=cause,
            solution=solution,
            criteria=criteria,
            sink_proj=sink_proj,
            agent=agent if agent != "Agent" else (source or agent),
            raw_tags=tags or None,
        )

        today = datetime.date.today().strftime("%Y-%m-%d")
        new_status_line = f"处理状态：已提升（{exp_id}，{today}）"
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

    print(f"成功将 {norm_id} 提升为正式经验: {exp_id}")
    return exp_id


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


def cmd_project_list() -> None:
    print(f"{'编号':<6} {'目录名':<45} {'更新时间'}")
    print("-" * 75)
    projects: list[tuple[int, str, str]] = []
    if WORKSPACE_ROOT.exists():
        for entry in sorted(WORKSPACE_ROOT.iterdir(), key=lambda x: x.name):
            if entry.is_dir():
                m = PROJECT_DIR_RE.match(entry.name)
                if m:
                    pid = int(m.group(1))
                    mtime = datetime.datetime.fromtimestamp(entry.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                    projects.append((pid, entry.name, mtime))

    for pid, name, mtime in sorted(projects, key=lambda x: (x[0], x[1])):
        print(f"P{pid:03d}   {name:<45} {mtime}")
    print(f"\n当前共 {len(projects)} 个项目，最大编号: P{get_max_project_id():03d}")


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

    print(f"成功创建新项目：{dir_name}")
    print(f"路径: {proj_dir}")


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

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        handoff_file = p_dir / WORKSPACE_PROJECT["handoff_relpath"]
        handoff_file.parent.mkdir(parents=True, exist_ok=True)

        done_lines = "\n".join(f"- {line.strip()}" for line in done.splitlines() if line.strip())
        todo_lines = "\n".join(f"- {line.strip()}" for line in todo.splitlines() if line.strip()) if todo else "- 待定"
        evidence_section = ""
        if evidence:
            evidence_lines = "\n".join(f"- {line.strip()}" for line in evidence.splitlines() if line.strip())
            evidence_section = f"\n### 证据\n{evidence_lines}\n"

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
            old_text = read_text(handoff_file)
            write_text(handoff_file, old_text.rstrip() + "\n\n" + turn_block.strip() + "\n")
        else:
            header = f"# 当前状态与交接\n\n- 项目：{p_dir.name}\n\n"
            write_text(handoff_file, header + turn_block.strip() + "\n")

        print(f"已向 {handoff_file} 写入交接记忆记录。")
        cmd_project_update(proj_key, f"{now_str.split()[0]} {safe_status}")


# -------------------------------------------------------------
# Status, Guard and Git Operations
# -------------------------------------------------------------
def cmd_guard() -> None:
    is_repo, dirty_lines, err = get_dirty_files()
    if not is_repo:
        print(f"[GUARD ERROR] 当前目录不是有效的 Git 仓库：{err}", file=sys.stderr)
        sys.exit(2)

    if dirty_lines:
        print(f"[GUARD WARNING] 检测到 {len(dirty_lines)} 项未提交的工作区变更！")
        for line in dirty_lines:
            print(f"  {line}")
        print('建议立即固化版本：python workspace_tool.py commit -m "<变更说明>"')
        sys.exit(1)

    print("[GUARD OK] 工作树干净，无未提交改动。")


def cmd_status(guard: bool = False) -> None:
    print(f"=== Workspace 当前全局状态概览 ({WORKSPACE_ROOT}) ===")
    if GLOBAL_BOARD.exists():
        content = read_text(GLOBAL_BOARD)
        print("\n【进行中 / 重点项目】:")
        for line in content.splitlines():
            if re.match(r"^\|\s*\d{3,}\s*\|", line) and (
                "进行中" in line or "待" in line or "验证" in line or "in progress" in line.lower()
            ):
                print(line)

    print("\n【Git 变更状态】:")
    is_repo, dirty_lines, err = get_dirty_files()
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


def cmd_doctor(strict: bool = False) -> None:
    """Run read-only workspace health checks across config, EXP log, inbox, projects, and Git."""
    print(f"=== Workspace 健康体检 ({WORKSPACE_ROOT}) ===")
    errors = 0
    warnings = 0

    def ok(msg: str) -> None:
        print(f"[OK]    {msg}")

    def warn(msg: str) -> None:
        nonlocal warnings
        warnings += 1
        print(f"[WARN]  {msg}")

    def err(msg: str) -> None:
        nonlocal errors
        errors += 1
        print(f"[ERROR] {msg}")

    # 1. Config check
    cfg_path = WORKSPACE_ROOT / CONFIG_FILENAME
    if cfg_path.is_file():
        try:
            parsed_cfg = json.loads(read_text(cfg_path))
            if not isinstance(parsed_cfg, dict):
                raise ValueError("top-level JSON must be an object")
            ok(
                f"配置文件有效: {CONFIG_FILENAME} "
                f"(lang={WORKSPACE_LANG}, prefix={WORKSPACE_PROJECT['prefix']}, layout={WORKSPACE_PROJECT['layout']})"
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
        warn(f"未找到记忆收件箱 ({GLOBAL_INBOX.name})，首次 inbox add 时将自动创建。")

    # 3. EXP log consistency
    if GLOBAL_LOG.is_file():
        log_text = read_text(GLOBAL_LOG)
        m_cnt = re.search(r"### 现行条目（(\d+)\s*条）|### Active Entries \((\d+)\)", log_text)
        declared_count = int(m_cnt.group(1) or m_cnt.group(2)) if m_cnt else None

        row_ids: list[str] = []
        non_sunk_ids: list[str] = []
        for line in log_text.splitlines():
            m_row = re.match(r"^\|\s*(EXP-\d+)\s*\|", line)
            if m_row:
                eid = _normalize_exp_id(m_row.group(1))
                row_ids.append(eid)
                parts = [p.strip() for p in line.split("|")]
                loc = parts[5] if len(parts) >= 6 else ""
                if "下沉" not in loc and "sunk" not in loc.lower():
                    non_sunk_ids.append(eid)

        if declared_count is None:
            warn("经验日志未找到现行条目计数标题。")
        elif declared_count != len(row_ids):
            err(f"经验索引计数不一致: 标题声明 {declared_count} 条，索引表实际 {len(row_ids)} 行。")
        else:
            ok(f"经验索引计数一致: 共 {len(row_ids)} 条 EXP。")

        seen_ids: set[str] = set()
        dup_ids: set[str] = set()
        for eid in row_ids:
            if eid in seen_ids:
                dup_ids.add(eid)
            seen_ids.add(eid)
        if dup_ids:
            err(f"发现重复 EXP 编号: {', '.join(sorted(dup_ids))}")

        missing_bodies = [
            eid
            for eid in non_sunk_ids
            if not re.search(rf"^###?\s+{re.escape(eid)}\b", log_text, re.MULTILINE)
        ]
        if missing_bodies:
            err(f"以下非下沉 EXP 缺少正文段落: {', '.join(missing_bodies)}")
        elif row_ids:
            ok("所有非下沉 EXP 均有对应正文段落。")

    # 4. Inbox backlog
    if GLOBAL_INBOX.is_file():
        items = _parse_inbox_sections(read_text(GLOBAL_INBOX))
        pending_items = [it for it in items if it["status_kind"] == "pending"]
        if pending_items:
            warn(
                f"记忆收件箱有 {len(pending_items)} 条待巡检候选（"
                + ", ".join(it["id"] for it in pending_items[:5])
                + ("..." if len(pending_items) > 5 else "")
                + "）；请及时 inbox promote 或 inbox dismiss。"
            )
        else:
            ok(f"记忆收件箱无积压待巡检条目（总条目 {len(items)} 条）。")

    # 5. Project numbering
    proj_counts: dict[int, list[str]] = {}
    if WORKSPACE_ROOT.exists():
        for entry in sorted(WORKSPACE_ROOT.iterdir(), key=lambda x: x.name):
            if entry.is_dir():
                pm = PROJECT_DIR_RE.match(entry.name)
                if pm:
                    pid = int(pm.group(1))
                    proj_counts.setdefault(pid, []).append(entry.name)
    total_projs = sum(len(v) for v in proj_counts.values())
    max_pid = max(proj_counts.keys(), default=0)
    dup_projs = {pid: names for pid, names in proj_counts.items() if len(names) > 1}
    if dup_projs:
        dup_desc = "; ".join(f"P{pid:03d}({len(names)})" for pid, names in sorted(dup_projs.items()))
        warn(f"共 {total_projs} 个项目（最大 P{max_pid:03d}），存在重复编号: {dup_desc}")
    else:
        ok(f"共 {total_projs} 个项目，编号连续唯一（最大 P{max_pid:03d}）。")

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

    print(f"\n体检完成: {errors} error(s), {warnings} warning(s).")
    if errors > 0 or (strict and warnings > 0):
        sys.exit(1)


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

    # exp get
    exp_get_p = exp_sub.add_parser("get", help="查看指定 EXP 条目详情")
    exp_get_p.add_argument("exp_id", help="经验编号，如 EXP-146")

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

    inbox_promote_p = inbox_sub.add_parser("promote", help="将收件箱条目原子提升为正式 EXP-XXX")
    inbox_promote_p.add_argument("inbox_id", help="收件箱编号，如 INBOX-001 或 001")
    inbox_promote_p.add_argument("--type", default="踩坑+复用方法", help="经验类型")
    inbox_promote_p.add_argument("--sink", default=None, help="下沉目标项目编号/目录")
    inbox_promote_p.add_argument("--agent", default="Agent", help="提升确认主体")
    inbox_promote_p.add_argument("--title", default=None, help="可选覆盖标题")

    inbox_dismiss_p = inbox_sub.add_parser("dismiss", help="驳回/归档收件箱中的低价值或过期候选")
    inbox_dismiss_p.add_argument("inbox_id", help="收件箱编号，如 INBOX-001 或 001")
    inbox_dismiss_p.add_argument("--reason", default="", help="驳回或归档原因")

    # --- project ---
    proj_parser = subparsers.add_parser("project", help="项目管理与 SOP 建项")
    proj_sub = proj_parser.add_subparsers(dest="proj_command")
    proj_sub.add_parser("list", help="列出所有项目")

    proj_new_p = proj_sub.add_parser("new", help="按 SOP 规范创建新项目")
    proj_new_p.add_argument("name", help="项目简短名称")
    proj_new_p.add_argument("--owner", default="Agent", help="负责人或执行主体")

    proj_up_p = proj_sub.add_parser("update", help="更新项目状态与接续入口")
    proj_up_p.add_argument("project", help="项目编号或名称")
    proj_up_p.add_argument("--status", required=True, help="最新状态说明")
    proj_up_p.add_argument("--entry", default=None, help="接续入口路径")

    # --- handoff ---
    handoff_parser = subparsers.add_parser("handoff", help="多 Agent 交接记录管理")
    handoff_parser.add_argument("project", help="项目编号或名称")
    handoff_parser.add_argument("--agent", required=True, help="执行主体 Agent 名字")
    handoff_parser.add_argument("--status", required=True, help="最新状态")
    handoff_parser.add_argument("--done", required=True, help="已完成工作清单")
    handoff_parser.add_argument("--evidence", default="", help="关键证据路径或核验证明")
    handoff_parser.add_argument("--todo", default="", help="未完成与下一步计划")

    # --- status, guard, doctor & commit ---
    status_p = subparsers.add_parser("status", help="查看活跃项目与工作区状态")
    status_p.add_argument("--guard", action="store_true", help="若有未提交改动则打印警告并返回退出码 1")
    subparsers.add_parser("guard", help="巡检工作树是否干净（有未提交改动则返回退出码 1）")
    doctor_p = subparsers.add_parser("doctor", help="只读全面体检：配置、EXP 一致性、收件箱积压、项目编号与 Git 守卫")
    doctor_p.add_argument("--strict", action="store_true", help="若存在任何 warning 也返回退出码 1")
    commit_p = subparsers.add_parser("commit", help="提交工作区全局文档与项目变更到本地 Git")
    commit_p.add_argument("-m", "--message", required=True, help="提交日志")

    args = parser.parse_args()

    try:
        if args.command == "init":
            cmd_init(lang=args.lang, no_git=args.no_git)
        elif args.command == "exp":
            if args.exp_command == "search":
                cmd_exp_search(args.query, raw_tags=args.tag, list_tags=args.list_tags)
            elif args.exp_command == "get":
                cmd_exp_get(args.exp_id)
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
                cmd_inbox_list(status_filter=args.status)
            elif args.inbox_command == "promote":
                cmd_inbox_promote(
                    inbox_id=args.inbox_id,
                    exp_type=args.type,
                    sink_proj=args.sink,
                    agent=args.agent,
                    title_override=args.title,
                )
            elif args.inbox_command == "dismiss":
                cmd_inbox_dismiss(inbox_id=args.inbox_id, reason=args.reason)
            else:
                inbox_parser.print_help()
        elif args.command == "project":
            if args.proj_command == "list":
                cmd_project_list()
            elif args.proj_command == "new":
                cmd_project_new(args.name, args.owner)
            elif args.proj_command == "update":
                cmd_project_update(args.project, args.status, args.entry)
            else:
                proj_parser.print_help()
        elif args.command == "handoff":
            cmd_handoff_record(
                proj_key=args.project,
                agent=args.agent,
                status=args.status,
                done=args.done,
                evidence=args.evidence,
                todo=args.todo,
            )
        elif args.command == "status":
            cmd_status(guard=args.guard)
        elif args.command == "guard":
            cmd_guard()
        elif args.command == "doctor":
            cmd_doctor(strict=args.strict)
        elif args.command == "commit":
            cmd_commit(args.message)
        else:
            parser.print_help()
    except TimeoutError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
