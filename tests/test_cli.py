"""End-to-end tests for the portable workspace CLI.

Run from the project root:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "src" / "workspace_tool.py"

LOG = """# 全局复用与踩坑日志

## 经验索引

### 现行条目（0 条）

| 编号 | 日期 | 类型 | 标题 | 位置 |
| --- | --- | --- | --- | --- |

## 记录
"""

BOARD = """# 全局工作台

## 项目登记与接续入口

| 编号 | 目录 | 当前状态 | 接续入口 |
| --- | --- | --- | --- |
"""

SOP = "# 新项目创建 SOP\n\n## 1. 启动前阅读与确认\n\n## 2. 编号和建目录\n"

AGENTS = "# 规则\n\n启动前读四份文档。\n"


def _init_git(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=root, check=True)


class WorkspaceCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "全局复用与踩坑日志.md").write_text(LOG, encoding="utf-8")
        (self.root / "全局工作台.md").write_text(BOARD, encoding="utf-8")
        (self.root / "新项目创建SOP.md").write_text(SOP, encoding="utf-8")
        (self.root / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
        _init_git(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_tool(
        self,
        *args: str,
        root: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        target_root = root or self.root
        env = dict(os.environ, AGENT_WORKSPACE_ROOT=str(target_root), PYTHONIOENCODING="utf-8")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(TOOL), *args],
            cwd=target_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )

    def test_status_on_empty_workspace(self) -> None:
        result = self.run_tool("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Workspace", result.stdout)

    def test_exp_add_assigns_sequential_ids(self) -> None:
        first = self.run_tool("exp", "add", "--title", "第一条", "--phenomenon", "现象一")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("EXP-001", first.stdout)
        second = self.run_tool("exp", "add", "--title", "第二条", "--cause", "原因二")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("EXP-002", second.stdout)
        log = (self.root / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
        self.assertIn("EXP-001", log)
        self.assertIn("EXP-002", log)
        self.assertIn("现行条目（2 条）", log)

    def test_exp_update_appends_note(self) -> None:
        self.run_tool("exp", "add", "--title", "待更新")
        result = self.run_tool("exp", "update", "EXP-001", "--note", "补一条新证据")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.root / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
        self.assertIn("补一条新证据", log)

    def test_search_finds_added_experience(self) -> None:
        self.run_tool("exp", "add", "--title", "docker 挂载权限不足")
        result = self.run_tool("exp", "search", "docker")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker 挂载权限不足", result.stdout)

    def test_exp_tags_add_search_and_list(self) -> None:
        r1 = self.run_tool(
            "exp", "add",
            "--title", "容器挂载权限不足",
            "--tag", "docker,linux",
            "--phenomenon", "Permission denied",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self.run_tool(
            "exp", "add",
            "--title", "串口波特率不匹配",
            "--tag", "hardware",
            "--tag", "linux",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)

        by_tag = self.run_tool("exp", "search", "--tag", "docker")
        self.assertEqual(by_tag.returncode, 0, by_tag.stderr)
        self.assertIn("EXP-001", by_tag.stdout)
        self.assertNotIn("EXP-002", by_tag.stdout)

        combined = self.run_tool("exp", "search", "串口", "--tag", "linux")
        self.assertEqual(combined.returncode, 0, combined.stderr)
        self.assertIn("EXP-002", combined.stdout)
        self.assertNotIn("EXP-001", combined.stdout)

        tag_list = self.run_tool("exp", "search", "--list-tags")
        self.assertEqual(tag_list.returncode, 0, tag_list.stderr)
        self.assertIn("#linux", tag_list.stdout)
        self.assertIn("#docker", tag_list.stdout)
        self.assertIn("#hardware", tag_list.stdout)

    def test_project_new_creates_directory_and_registers(self) -> None:
        result = self.run_tool("project", "new", "演示项目", "--owner", "tester")
        self.assertEqual(result.returncode, 0, result.stderr)
        dirs = [p for p in self.root.iterdir() if p.is_dir() and p.name.startswith("Project_")]
        self.assertEqual(len(dirs), 1, dirs)
        self.assertTrue((dirs[0] / "README.md").is_file())
        board = (self.root / "全局工作台.md").read_text(encoding="utf-8")
        self.assertIn("演示项目", board)

    def test_handoff_writes_project_docs(self) -> None:
        self.run_tool("project", "new", "交接项目", "--owner", "tester")
        proj = next(p for p in self.root.iterdir() if p.is_dir() and p.name.startswith("Project_"))
        result = self.run_tool(
            "handoff", proj.name[:10],
            "--agent", "tester",
            "--status", "进行中",
            "--done", "完成第一项",
            "--evidence", "tmp/a.log",
            "--todo", "继续第二项",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        handoff = proj / "docs" / "当前状态与交接.md"
        self.assertTrue(handoff.is_file())
        self.assertIn("完成第一项", handoff.read_text(encoding="utf-8"))

    def test_commit_reports_nothing_to_do_when_clean_and_skips_lock_file(self) -> None:
        commit_res = self.run_tool("commit", "-m", "init workspace")
        self.assertEqual(commit_res.returncode, 0, commit_res.stderr)

        tracked = subprocess.run(
            ["git", "ls-files"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        self.assertNotIn(".workspace.lock", tracked)

        noop = self.run_tool("commit", "-m", "noop")
        self.assertEqual(noop.returncode, 0, noop.stderr)
        self.assertIn("无需提交", noop.stdout)

    def test_guard_and_status_guard_detect_dirty_tree(self) -> None:
        dirty = self.run_tool("guard")
        self.assertEqual(dirty.returncode, 1)
        self.assertIn("GUARD WARNING", dirty.stdout)

        status_dirty = self.run_tool("status", "--guard")
        self.assertEqual(status_dirty.returncode, 1)
        self.assertIn("GUARD WARNING", status_dirty.stdout)

        self.run_tool("commit", "-m", "clean baseline")

        clean = self.run_tool("guard")
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertIn("GUARD OK", clean.stdout)

        status_clean = self.run_tool("status", "--guard")
        self.assertEqual(status_clean.returncode, 0, status_clean.stderr)

    def test_init_english_skeleton_and_full_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as fresh:
            fresh_root = Path(fresh)
            init_res = self.run_tool("init", "--lang", "en", root=fresh_root)
            self.assertEqual(init_res.returncode, 0, init_res.stderr)
            self.assertTrue((fresh_root / "AGENTS.md").is_file())
            self.assertTrue((fresh_root / "WORKSPACE.md").is_file())
            self.assertTrue((fresh_root / "EXPERIENCES.md").is_file())
            self.assertTrue((fresh_root / "NEW_PROJECT_SOP.md").is_file())
            self.assertTrue((fresh_root / "workspace.config.json").is_file())
            self.assertTrue((fresh_root / ".git").is_dir())

            # Configure git identity in fresh repo for commit check
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=fresh_root, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=fresh_root, check=True)

            # Re-running init should be idempotent and never overwrite existing files
            (fresh_root / "AGENTS.md").write_text("# Custom Rule\n", encoding="utf-8")
            reinit = self.run_tool("init", "--lang", "en", root=fresh_root)
            self.assertEqual(reinit.returncode, 0, reinit.stderr)
            self.assertEqual((fresh_root / "AGENTS.md").read_text(encoding="utf-8"), "# Custom Rule\n")

            add_res = self.run_tool("exp", "add", "--title", "Cache miss on CI", "--tag", "ci", root=fresh_root)
            self.assertEqual(add_res.returncode, 0, add_res.stderr)
            log = (fresh_root / "EXPERIENCES.md").read_text(encoding="utf-8")
            self.assertIn("Active Entries (1)", log)
            self.assertIn("EXP-001", log)
            self.assertIn("#ci", log)

            proj_res = self.run_tool("project", "new", "DemoService", "--owner", "codex", root=fresh_root)
            self.assertEqual(proj_res.returncode, 0, proj_res.stderr)
            board = (fresh_root / "WORKSPACE.md").read_text(encoding="utf-8")
            self.assertIn("Project_001_DemoService", board)

            commit_res = self.run_tool("commit", "-m", "initial en workspace", root=fresh_root)
            self.assertEqual(commit_res.returncode, 0, commit_res.stderr)
            guard_res = self.run_tool("guard", root=fresh_root)
            self.assertEqual(guard_res.returncode, 0, guard_res.stderr)

    def test_concurrent_exp_add_is_serialized_by_file_lock(self) -> None:
        workers = 8
        env = dict(os.environ, AGENT_WORKSPACE_ROOT=str(self.root), PYTHONIOENCODING="utf-8")
        procs: list[subprocess.Popen[str]] = []
        for i in range(workers):
            procs.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        str(TOOL),
                        "exp",
                        "add",
                        "--title",
                        f"并发写入条目-{i}",
                        "--tag",
                        "concurrency",
                        "--agent",
                        f"worker-{i}",
                    ],
                    cwd=self.root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                )
            )

        outputs = [p.communicate(timeout=60) for p in procs]
        for idx, (p, (out, err)) in enumerate(zip(procs, outputs)):
            self.assertEqual(p.returncode, 0, f"worker-{idx} failed: stdout={out!r} stderr={err!r}")

        log = (self.root / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
        self.assertIn(f"现行条目（{workers} 条）", log)

        index_ids = re.findall(r"^\|\s*(EXP-\d{3})\s*\|", log, re.MULTILINE)
        self.assertEqual(sorted(index_ids), [f"EXP-{i:03d}" for i in range(1, workers + 1)])

        for i in range(workers):
            self.assertIn(f"并发写入条目-{i}", log)

    def test_lock_timeout_fails_cleanly_when_lock_held(self) -> None:
        holder_code = (
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "lock_path = Path(sys.argv[1])\n"
            "f = open(lock_path, 'a+b')\n"
            "if os.name == 'nt':\n"
            "    import msvcrt\n"
            "    f.seek(0)\n"
            "    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
            "else:\n"
            "    import fcntl\n"
            "    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "print('LOCKED', flush=True)\n"
            "time.sleep(2.0)\n"
            "if os.name == 'nt':\n"
            "    f.seek(0)\n"
            "    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)\n"
            "else:\n"
            "    fcntl.flock(f.fileno(), fcntl.LOCK_UN)\n"
            "f.close()\n"
        )
        lock_file = self.root / ".workspace.lock"
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_code, str(lock_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            ready = holder.stdout.readline().strip()
            self.assertEqual(ready, "LOCKED")

            start = time.monotonic()
            blocked = self.run_tool(
                "exp", "add", "--title", "应超时条目",
                extra_env={"AGENT_WORKSPACE_LOCK_TIMEOUT": "0.25"},
            )
            elapsed = time.monotonic() - start
            self.assertEqual(blocked.returncode, 1)
            self.assertIn("超时", blocked.stderr)
            self.assertGreaterEqual(elapsed, 0.2)
        finally:
            holder.communicate(timeout=10)

    def test_five_folders_layout_and_mixed_project_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            wb = ws / "00_全局工作台"
            wb.mkdir()
            (wb / "全局复利与踩坑日志.md").write_text(LOG, encoding="utf-8")
            (wb / "全局工作台.md").write_text(BOARD, encoding="utf-8")
            (wb / "新项目创建SOP.md").write_text(SOP, encoding="utf-8")
            (wb / "记忆收件箱.md").write_text("# 记忆收件箱\n\n## 当前候选\n", encoding="utf-8")
            (ws / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
            (ws / "Project001_历史项目").mkdir()
            (ws / "Project_002_混合项目").mkdir()
            cfg = {
                "lang": "zh",
                "files": {
                    "agents": "AGENTS.md",
                    "board": "00_全局工作台/全局工作台.md",
                    "log": "00_全局工作台/全局复利与踩坑日志.md",
                    "sop": "00_全局工作台/新项目创建SOP.md",
                    "inbox": "00_全局工作台/记忆收件箱.md",
                },
                "project": {
                    "prefix": "Project",
                    "layout": "five_folders",
                    "handoff_relpath": "04_复盘沉淀/当前状态与交接.md",
                    "sink_relpath": "04_复盘沉淀/踩坑与复用经验.md",
                },
            }
            import json

            (ws / "workspace.config.json").write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )

            listed = self.run_tool("project", "list", root=ws)
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertIn("Project001_历史项目", listed.stdout)
            self.assertIn("Project_002_混合项目", listed.stdout)
            self.assertIn("P002", listed.stdout)

            created = self.run_tool("project", "new", "兼容验证", "--owner", "antigravity", root=ws)
            self.assertEqual(created.returncode, 0, created.stderr)
            p3 = ws / "Project003_兼容验证"
            self.assertTrue((p3 / "00_项目说明" / "项目说明.md").is_file())
            self.assertTrue((p3 / "01_输入资料").is_dir())
            self.assertTrue((p3 / "04_复盘沉淀" / "当前状态与交接.md").is_file())

            handoff = self.run_tool(
                "handoff", "3",
                "--agent", "antigravity",
                "--status", "联调完成",
                "--done", "验证五目录交接",
                root=ws,
            )
            self.assertEqual(handoff.returncode, 0, handoff.stderr)
            self.assertIn("验证五目录交接", (p3 / "04_复盘沉淀" / "当前状态与交接.md").read_text(encoding="utf-8"))

            sunk = self.run_tool(
                "exp", "add",
                "--title", "五目录下沉验证",
                "--tag", "compat",
                "--sink", "003",
                root=ws,
            )
            self.assertEqual(sunk.returncode, 0, sunk.stderr)
            sink_file = p3 / "04_复盘沉淀" / "踩坑与复用经验.md"
            self.assertTrue(sink_file.is_file())
            self.assertIn("EXP-001", sink_file.read_text(encoding="utf-8"))

            up = self.run_tool("exp", "update", "EXP-001", "--note", "下沉追加成功", root=ws)
            self.assertEqual(up.returncode, 0, up.stderr)
            self.assertIn("下沉追加成功", sink_file.read_text(encoding="utf-8"))

    def test_inbox_add_list_and_promote_workflow(self) -> None:
        add_res = self.run_tool(
            "inbox", "add",
            "--title", "PS5.1 中文编码坑",
            "--source", "workbuddy",
            "--tag", "powershell,encoding",
            "--phenomenon", "无 BOM 脚本中文路径乱码",
            "--solution", "保存为 UTF-8 with BOM",
            "--criteria", "脚本稳定执行",
        )
        self.assertEqual(add_res.returncode, 0, add_res.stderr)
        self.assertIn("INBOX-001", add_res.stdout)

        pending = self.run_tool("inbox", "list", "--status", "pending")
        self.assertEqual(pending.returncode, 0, pending.stderr)
        self.assertIn("INBOX-001", pending.stdout)
        self.assertIn("PS5.1 中文编码坑", pending.stdout)

        prom = self.run_tool("inbox", "promote", "001", "--agent", "codex")
        self.assertEqual(prom.returncode, 0, prom.stderr)
        self.assertIn("EXP-001", prom.stdout)

        log = (self.root / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
        self.assertIn("EXP-001", log)
        self.assertIn("PS5.1 中文编码坑", log)
        self.assertIn("#powershell", log)

        inbox_text = (self.root / "记忆收件箱.md").read_text(encoding="utf-8")
        self.assertIn("已提升（EXP-001", inbox_text)

        dup = self.run_tool("inbox", "promote", "INBOX-001")
        self.assertEqual(dup.returncode, 1)

    def test_inbox_dismiss_and_doctor_checks(self) -> None:
        self.run_tool("inbox", "add", "--title", "一次性临时问题", "--source", "codex")
        dismissed = self.run_tool("inbox", "dismiss", "001", "--reason", "无跨项目复用价值")
        self.assertEqual(dismissed.returncode, 0, dismissed.stderr)
        self.assertIn("已驳回", dismissed.stdout)

        pending = self.run_tool("inbox", "list", "--status", "pending")
        self.assertNotIn("INBOX-001", pending.stdout)

        # Promoting a dismissed item must fail
        promote_closed = self.run_tool("inbox", "promote", "INBOX-001")
        self.assertEqual(promote_closed.returncode, 1)

        # Clean committed workspace passes doctor --strict (after adding .gitignore and committing)
        self.run_tool("init", "--lang", "zh")
        self.run_tool("commit", "-m", "clean doctor baseline")
        doc_ok = self.run_tool("doctor", "--strict")
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
        self.assertIn("0 error(s), 0 warning(s)", doc_ok.stdout)

        # Duplicate project ID triggers warning -> doctor exits 0, doctor --strict exits 1
        (self.root / "Project001_Alpha").mkdir()
        (self.root / "Project_001_Beta").mkdir()
        doc_warn = self.run_tool("doctor")
        self.assertEqual(doc_warn.returncode, 0, doc_warn.stdout)
        self.assertIn("存在重复编号", doc_warn.stdout)
        doc_strict = self.run_tool("doctor", "--strict")
        self.assertEqual(doc_strict.returncode, 1)

        # Tampered EXP count triggers error -> doctor exits 1
        log_file = self.root / "全局复用与踩坑日志.md"
        log_file.write_text(log_file.read_text(encoding="utf-8").replace("现行条目（0 条）", "现行条目（9 条）"), encoding="utf-8")
        doc_err = self.run_tool("doctor")
        self.assertEqual(doc_err.returncode, 1)
        self.assertIn("经验索引计数不一致", doc_err.stdout)

    def test_parent_repo_pollution_guard_and_marker_requirement(self) -> None:
        with tempfile.TemporaryDirectory() as outer_tmp:
            parent_repo = Path(outer_tmp)
            _init_git(parent_repo)
            parent_secret = parent_repo / "parent_uncommitted.txt"
            parent_secret.write_text("do not stage me", encoding="utf-8")

            child_ws = parent_repo / "sub_workspace"
            child_ws.mkdir()
            init_res = self.run_tool("init", "--lang", "en", "--no-git", root=child_ws)
            self.assertEqual(init_res.returncode, 0, init_res.stderr)
            self.assertFalse((child_ws / ".git").exists())

            # guard and commit inside child_ws MUST NOT walk up to parent_repo/.git
            guard_res = self.run_tool("guard", root=child_ws)
            self.assertEqual(guard_res.returncode, 2)

            commit_res = self.run_tool("commit", "-m", "should fail", root=child_ws)
            self.assertEqual(commit_res.returncode, 1)

            staged_in_parent = subprocess.run(
                ["git", "diff", "--cached", "--name-only"],
                cwd=parent_repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(staged_in_parent, "")

        # Empty git repo without workspace core files must also refuse commit
        with tempfile.TemporaryDirectory() as bare_ws_tmp:
            bare_ws = Path(bare_ws_tmp)
            _init_git(bare_ws)
            (bare_ws / "random.txt").write_text("unrelated", encoding="utf-8")
            refuse = self.run_tool("commit", "-m", "unrelated repo", root=bare_ws)
            self.assertEqual(refuse.returncode, 1)
            self.assertIn("未检测到工作空间核心文件", refuse.stderr)

    def test_commit_succeeds_without_gitignore_under_windows_mandatory_lock(self) -> None:
        # Even when .gitignore is absent (as in setUp), msvcrt mandatory lock on .workspace.lock
        # must never cause `git add` to fail with exit code 128.
        gi = self.root / ".gitignore"
        if gi.exists():
            gi.unlink()
        (self.root / "AGENTS.md").write_text("# Updated rule\n", encoding="utf-8")
        res = self.run_tool("commit", "-m", "commit without gitignore")
        self.assertEqual(res.returncode, 0, res.stderr)
        tracked = subprocess.check_output(["git", "ls-files"], cwd=self.root, text=True).splitlines()
        self.assertNotIn(".workspace.lock", tracked)

    def test_windows_backslash_paths_never_crash_re_sub(self) -> None:
        self.run_tool("project", "new", "WinPathProj", "--owner", "tester")
        win_status = r"已验证 C:\Users\MA\Desktop\1\r\n\u1234 路径"
        win_entry = r"`C:\Users\MA\project\docs\entry.md`"

        up = self.run_tool("project", "update", "001", "--status", win_status, "--entry", win_entry)
        self.assertEqual(up.returncode, 0, up.stderr)
        board = (self.root / "全局工作台.md").read_text(encoding="utf-8")
        self.assertIn(r"C:\Users\MA\Desktop\1\r\n\u1234", board)
        self.assertIn(win_entry, board)

        ho = self.run_tool(
            "handoff",
            "001",
            "--agent",
            "codex",
            "--status",
            r"输出落盘 C:\Users\MA\output\build",
            "--done",
            r"检查 C:\Users\MA\logs\test.log",
        )
        self.assertEqual(ho.returncode, 0, ho.stderr)

        self.run_tool("inbox", "add", "--title", "Backslash inbox", "--source", "codex")
        dis = self.run_tool("inbox", "dismiss", "001", "--reason", r"日志在 C:\Users\MA\temp\1")
        self.assertEqual(dis.returncode, 0, dis.stderr)
        inbox_txt = (self.root / "记忆收件箱.md").read_text(encoding="utf-8")
        self.assertIn(r"C:\Users\MA\temp\1", inbox_txt)

    def test_transactional_sink_and_atomic_write_leaves_no_tmp(self) -> None:
        self.run_tool("project", "new", "SinkTarget", "--owner", "tester")
        proj_dir = self.root / "Project_001_SinkTarget"
        sink_file = proj_dir / "docs" / "踩坑与复用经验.md"

        # Corrupt GLOBAL_LOG table header -> exp add --sink must fail BEFORE creating sink_file
        (self.root / "全局复用与踩坑日志.md").write_text("# 损坏的日志无表头\n", encoding="utf-8")
        bad = self.run_tool("exp", "add", "--title", "不应写入下沉文件", "--sink", "001")
        self.assertEqual(bad.returncode, 1)
        self.assertFalse(sink_file.exists(), "sink_file should not be written when GLOBAL_LOG header is invalid")

        # Verify no residual .tmp files exist anywhere in workspace
        tmp_files = list(self.root.rglob("*.tmp"))
        self.assertEqual(tmp_files, [])

    def test_inbox_multiline_fields_content_preservation_and_section_spacing(self) -> None:
        r1 = self.run_tool(
            "inbox",
            "add",
            "--title",
            "多行字段与候选正文共存",
            "--source",
            "claude-code",
            "--phenomenon",
            "第一行现象\n第二行现象补充",
            "--solution",
            "1. 步骤一\n2. 步骤二",
            "--content",
            "自由格式上下文第一行\n自由格式上下文第二行",
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self.run_tool("inbox", "add", "--title", "第二条待驳回", "--source", "codex")
        self.assertEqual(r2.returncode, 0, r2.stderr)

        prom = self.run_tool("inbox", "promote", "1", "--agent", "reviewer")
        self.assertEqual(prom.returncode, 0, prom.stderr)

        log_text = (self.root / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
        self.assertIn("第一行现象", log_text)
        self.assertIn("第二行现象补充", log_text)
        self.assertIn("1. 步骤一", log_text)
        self.assertIn("2. 步骤二", log_text)
        self.assertIn("自由格式上下文第一行", log_text)
        self.assertIn("自由格式上下文第二行", log_text)

        dis = self.run_tool("inbox", "dismiss", "2", "--reason", "重复")
        self.assertEqual(dis.returncode, 0, dis.stderr)

        # Ensure double-newline separation between ## INBOX-001 and ## INBOX-002
        inbox_text = (self.root / "记忆收件箱.md").read_text(encoding="utf-8")
        self.assertRegex(inbox_text, r"处理状态：已提升[^\n]*\n\n## INBOX-002")

        # Verify --status dismissed / closed filters
        listed_dis = self.run_tool("inbox", "list", "--status", "dismissed")
        self.assertEqual(listed_dis.returncode, 0, listed_dis.stderr)
        self.assertIn("INBOX-002", listed_dis.stdout)
        self.assertNotIn("INBOX-001", listed_dis.stdout)

    def test_markdown_table_pipe_and_newline_sanitization(self) -> None:
        self.run_tool("init", "--lang", "zh")
        add_res = self.run_tool(
            "exp",
            "add",
            "--title",
            "管道符 A | B\n换行标题",
            "--type",
            "踩坑 | 规范",
            "--tag",
            "pipe",
        )
        self.assertEqual(add_res.returncode, 0, add_res.stderr)

        self.run_tool("project", "new", "PipeProj", "--owner", "tester")
        up_res = self.run_tool(
            "project",
            "update",
            "001",
            "--status",
            "阶段一 | 阶段二\n完成",
            "--entry",
            "`README.md` | `docs/a.md`",
        )
        self.assertEqual(up_res.returncode, 0, up_res.stderr)

        self.run_tool("commit", "-m", "sanitized tables")
        doc = self.run_tool("doctor", "--strict")
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)

    def test_project_new_rejects_invalid_and_traversal_names(self) -> None:
        for bad_name in ("", "   ", ".", "..", "../escape", "a/b", r"a\b", "bad:name", "bad|name", "bad*name", "bad?name"):
            res = self.run_tool("project", "new", bad_name)
            self.assertNotEqual(res.returncode, 0, f"Expected failure for project name {bad_name!r}")

    def test_exp_word_boundaries_numeric_get_missing_exit_and_sunk_spaces_search(self) -> None:
        # Create project with spaces in name and sink an EXP into it
        p_res = self.run_tool("project", "new", "My Cool App", "--owner", "codex")
        self.assertEqual(p_res.returncode, 0, p_res.stderr)

        sunk = self.run_tool(
            "exp",
            "add",
            "--title",
            "First entry (#docker)",
            "--phenomenon",
            "UniqueSunkKeywordInProjectWithSpaces",
            "--sink",
            "1",
        )
        self.assertEqual(sunk.returncode, 0, sunk.stderr)

        # Add normal EXP-002 with body-only keyword while EXP-001 also exists
        r2 = self.run_tool(
            "exp",
            "add",
            "--title",
            "Second entry #docker",
            "--solution",
            "SharedTokenAcrossIndexAndBody plus OnlyInBodyKeyword",
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Manually append EXP-0010 to verify EXP-001 never matches EXP-0010
        log_path = self.root / "全局复用与踩坑日志.md"
        log_txt = log_path.read_text(encoding="utf-8")
        log_txt = log_txt.replace("现行条目（2 条）", "现行条目（3 条）")
        log_txt = log_txt.replace(
            "| --- | --- | --- | --- | --- |\n",
            "| --- | --- | --- | --- | --- |\n| EXP-0010 | 2026-12-06 | 踩坑 | Tenth entry | 正文 |\n",
        )
        log_txt += "\n### EXP-0010｜2026-12-06｜Tenth entry\n\n- 现象：十号条目专属内容\n"
        log_path.write_text(log_txt, encoding="utf-8")

        # Numeric `exp get 1` -> EXP-001 (reads sunk body with spaces in folder name, NEVER EXP-0010!)
        get_1 = self.run_tool("exp", "get", "1")
        self.assertEqual(get_1.returncode, 0, get_1.stderr)
        self.assertIn("EXP-001", get_1.stdout)
        self.assertIn("UniqueSunkKeywordInProjectWithSpaces", get_1.stdout)
        self.assertNotIn("十号条目专属内容", get_1.stdout)

        # `exp update 1` updates sunk EXP-001 in folder with spaces, NOT EXP-0010
        up_1 = self.run_tool("exp", "update", "1", "--note", "AppendedToSunkSpaceProject")
        self.assertEqual(up_1.returncode, 0, up_1.stderr)
        sink_path = self.root / "Project_001_My Cool App" / "docs" / "踩坑与复用经验.md"
        self.assertIn("AppendedToSunkSpaceProject", sink_path.read_text(encoding="utf-8"))
        self.assertNotIn("AppendedToSunkSpaceProject", log_path.read_text(encoding="utf-8"))

        # `exp get EXP-999` returns non-zero exit code
        missing = self.run_tool("exp", "get", "EXP-999")
        self.assertEqual(missing.returncode, 1)

        # `exp search` finds sunk body keyword AND body-only keyword, and `--list-tags` deduplicates per EXP & strips ')'
        s_sunk = self.run_tool("exp", "search", "UniqueSunkKeywordInProjectWithSpaces")
        self.assertEqual(s_sunk.returncode, 0, s_sunk.stderr)
        self.assertIn("EXP-001", s_sunk.stdout)

        s_body = self.run_tool("exp", "search", "OnlyInBodyKeyword")
        self.assertEqual(s_body.returncode, 0, s_body.stderr)
        self.assertIn("EXP-002", s_body.stdout)

        tags_out = self.run_tool("exp", "search", "--list-tags")
        self.assertEqual(tags_out.returncode, 0, tags_out.stderr)
        self.assertIn("#docker (2)", tags_out.stdout)
        self.assertNotIn("docker)", tags_out.stdout)

        # Next exp add must see EXP-0010 and allocate EXP-011
        r11 = self.run_tool("exp", "add", "--title", "After ten")
        self.assertEqual(r11.returncode, 0, r11.stderr)
        self.assertIn("EXP-011", r11.stdout)

    def test_fresh_init_passes_doctor_strict_and_invalid_config_warns_and_4digit_projects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            self.assertEqual(self.run_tool("init", "--lang", "zh", root=ws).returncode, 0)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=ws, check=True)
            self.assertEqual(self.run_tool("commit", "-m", "fresh init", root=ws).returncode, 0)

            # Fresh init + commit immediately passes doctor --strict with 0 warnings!
            doc = self.run_tool("doctor", "--strict", root=ws)
            self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
            self.assertIn("0 error(s), 0 warning(s)", doc.stdout)

            # 4-digit project IDs (>= 1000) work across project new, update, and status
            (ws / "Project_1000_Seed").mkdir()
            p1001 = self.run_tool("project", "new", "ScaleTest", "--owner", "codex", root=ws)
            self.assertEqual(p1001.returncode, 0, p1001.stderr)
            self.assertTrue((ws / "Project_1001_ScaleTest").is_dir())
            up1001 = self.run_tool("project", "update", "1001", "--status", "进行中：千号项目验证", root=ws)
            self.assertEqual(up1001.returncode, 0, up1001.stderr)
            st = self.run_tool("status", root=ws)
            self.assertIn("Project_1001_ScaleTest", st.stdout)

            # Invalid JSON in workspace.config.json surfaces clear warning on stderr
            (ws / "workspace.config.json").write_text("{invalid json", encoding="utf-8")
            bad_cfg_run = self.run_tool("project", "list", root=ws)
            self.assertEqual(bad_cfg_run.returncode, 0)
            self.assertIn("解析失败", bad_cfg_run.stderr)

    def test_workspace_lock_thread_safety_and_non_contention_fail_fast(self) -> None:
        sys.path.insert(0, str(ROOT / "src"))
        from agent_shared_workspace.cli import WorkspaceLock

        # Directory as lock path must fail immediately without waiting for timeout
        bad_dir_lock = self.root / "lock_is_a_dir"
        bad_dir_lock.mkdir()
        t0 = time.monotonic()
        with self.assertRaises(IsADirectoryError):
            with WorkspaceLock(lock_path=bad_dir_lock, timeout=5.0):
                pass
        self.assertLess(time.monotonic() - t0, 1.0)

        # Reentrant in same thread, mutually exclusive across different threads
        shared_lock = self.root / ".thread_test.lock"
        import threading

        other_thread_error: list[BaseException] = []

        def contender() -> None:
            try:
                with WorkspaceLock(lock_path=shared_lock, timeout=0.15):
                    pass
            except BaseException as exc:
                other_thread_error.append(exc)

        with WorkspaceLock(lock_path=shared_lock, timeout=1.0):
            with WorkspaceLock(lock_path=shared_lock, timeout=1.0):
                worker = threading.Thread(target=contender)
                worker.start()
                worker.join(timeout=5.0)

        self.assertEqual(len(other_thread_error), 1)
        self.assertIsInstance(other_thread_error[0], TimeoutError)

    def test_tag_normalization_and_ascii_lower_policy(self) -> None:
        import json

        ok_res = self.run_tool("exp", "add", "--title", "小写归一", "--tag", "Remotion,TTS")
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
        log = (self.root / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
        self.assertIn("#remotion", log)
        self.assertIn("#tts", log)
        self.assertNotIn("#Remotion", log)

        warn_res = self.run_tool("exp", "add", "--title", "兼容警告", "--tag", "短视频")
        self.assertEqual(warn_res.returncode, 0, warn_res.stderr)
        self.assertIn("[TAG WARN]", warn_res.stderr)

        (self.root / "workspace.config.json").write_text(
            json.dumps({"lang": "zh", "governance": {"tag_policy": "ascii-lower"}}),
            encoding="utf-8",
        )
        blocked = self.run_tool("exp", "add", "--title", "严格拒绝", "--tag", "短视频")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("ascii-lower", blocked.stderr)

        passed = self.run_tool("exp", "add", "--title", "严格通过", "--tag", "Short-Video,CI")
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assertIn("#short-video", passed.stdout)

    def test_inbox_promote_merge_sink_and_archive(self) -> None:
        self.run_tool("project", "new", "视频管线", "--owner", "codex")
        self.run_tool("inbox", "add", "--title", "配方一", "--source", "codex", "--tag", "Remotion", "--solution", "方案一")
        self.run_tool("inbox", "add", "--title", "配方二", "--source", "claude", "--tag", "TTS", "--solution", "方案二")
        self.run_tool("inbox", "add", "--title", "配方三", "--source", "antigravity", "--tag", "Script", "--solution", "方案三")
        self.run_tool("inbox", "add", "--title", "待审四", "--source", "codex", "--tag", "ci")

        merged = self.run_tool(
            "inbox", "promote", "001", "002",
            "--tag", "remotion,tts",
            "--sink", "001",
            "--title", "短视频合成规范",
            "--agent", "reviewer",
        )
        self.assertEqual(merged.returncode, 0, merged.stderr)
        self.assertIn("EXP-001", merged.stdout)

        proj = next(p for p in self.root.iterdir() if p.is_dir() and p.name.startswith("Project_001"))
        sink_doc = proj / "docs" / "踩坑与复用经验.md"
        self.assertTrue(sink_doc.is_file())
        sink_text = sink_doc.read_text(encoding="utf-8")
        self.assertIn("INBOX-001", sink_text)
        self.assertIn("INBOX-002", sink_text)

        into = self.run_tool(
            "inbox", "promote", "003",
            "--merge-into", "EXP-001",
            "--tag", "script",
            "--agent", "reviewer",
        )
        self.assertEqual(into.returncode, 0, into.stderr)
        self.assertIn("并入已有经验: EXP-001", into.stdout)

        dry = self.run_tool("inbox", "archive", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("可归档 3 条", dry.stdout)

        arc = self.run_tool("inbox", "archive")
        self.assertEqual(arc.returncode, 0, arc.stderr)
        self.assertIn("已归档 3 条", arc.stdout)

        inbox_now = (self.root / "记忆收件箱.md").read_text(encoding="utf-8")
        self.assertNotIn("INBOX-001", inbox_now)
        self.assertIn("INBOX-004", inbox_now)
        arc_file = self.root / "记忆收件箱_归档.md"
        self.assertTrue(arc_file.is_file())
        self.assertIn("INBOX-003", arc_file.read_text(encoding="utf-8"))

        next_add = self.run_tool("inbox", "add", "--title", "新候选五", "--source", "codex")
        self.assertEqual(next_add.returncode, 0, next_add.stderr)
        self.assertIn("INBOX-005", next_add.stdout)

    def test_status_ignores_closed_rows_and_doctor_enhanced_checks(self) -> None:
        import json

        (self.root / "Project_001_Done").mkdir()
        (self.root / "Project_002_Active").mkdir()
        (self.root / "Project_002_Active" / "00_%E9%A1%B9%E7%9B%AE%E8%AF%B4%E6%98%8E").mkdir()
        (self.root / "项目索引.md").write_text("# 索引\n\n- Project_001_Done\n", encoding="utf-8")
        (self.root / "workspace.config.json").write_text(
            json.dumps(
                {
                    "lang": "zh",
                    "files": {
                        "agents": "AGENTS.md",
                        "board": "全局工作台.md",
                        "log": "全局复用与踩坑日志.md",
                        "sop": "新项目创建SOP.md",
                        "inbox": "记忆收件箱.md",
                        "index": "项目索引.md",
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        board_text = BOARD + (
            "| 001 | Project_001_Done | 2026-12-09 全部完结：已完成部署（待确认是否归档） | `README.md` |\n"
            "| 002 | Project_002_Active | 2026-12-11 已交付验收，待用户审片 | `README.md` |\n"
        )
        (self.root / "全局工作台.md").write_text(board_text, encoding="utf-8")
        self.run_tool("exp", "add", "--title", "带中文标签", "--tag", "中文标签")

        st = self.run_tool("status")
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertNotIn("Project_001_Done", st.stdout)
        self.assertIn("Project_002_Active", st.stdout)

        doc = self.run_tool("doctor")
        self.assertEqual(doc.returncode, 0, doc.stdout)
        self.assertIn("非全小写英文标签", doc.stdout)
        self.assertIn("Project_002_Active", doc.stdout)
        self.assertIn("URL 编码异常子目录", doc.stdout)

    def test_project_audit_readonly_and_duplicates(self) -> None:
        self.run_tool("project", "new", "磁盘审计", "--owner", "codex")
        proj = next(p for p in self.root.iterdir() if p.is_dir() and p.name.startswith("Project_001"))
        cache_dir = proj / "output" / "node_modules" / "pkg"
        cache_dir.mkdir(parents=True)
        (cache_dir / "bundle.bin").write_bytes(b"C" * (2 * 1024 * 1024))

        dup_payload = b"D" * (2 * 1024 * 1024)
        f1 = proj / "docs" / "copy1.bin"
        f2 = proj / "tmp" / "copy2.bin"
        f1.write_bytes(dup_payload)
        f2.write_bytes(dup_payload)

        overview = self.run_tool("project", "audit")
        self.assertEqual(overview.returncode, 0, overview.stderr)
        self.assertIn("Project_001_磁盘审计", overview.stdout)

        detail = self.run_tool("project", "audit", "001", "--min-dup-mb", "1.0")
        self.assertEqual(detail.returncode, 0, detail.stderr)
        self.assertIn("node_modules", detail.stdout)
        self.assertIn("docs/copy1.bin", detail.stdout)
        self.assertIn("tmp/copy2.bin", detail.stdout)
        self.assertTrue(f1.is_file() and f2.is_file() and (cache_dir / "bundle.bin").is_file())

    def test_setup_preview_and_safe_write(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as fake_home:
            home = Path(fake_home)
            preview = self.run_tool("setup", "--client", "all", "--home-dir", str(home))
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertIn("PREVIEW", preview.stdout)
            self.assertFalse((home / ".codex" / "AGENTS.md").exists())

            codex_file = home / ".codex" / "AGENTS.md"
            codex_file.parent.mkdir(parents=True)
            codex_file.write_text("# Custom Codex Rules\n", encoding="utf-8")

            cursor_file = home / ".cursor" / "mcp.json"
            cursor_file.parent.mkdir(parents=True)
            cursor_file.write_text(json.dumps({"mcpServers": {"other": {"command": "echo"}}}), encoding="utf-8")

            w1 = self.run_tool("setup", "--client", "codex", "--command", "pip", "--write", "--home-dir", str(home))
            self.assertEqual(w1.returncode, 0, w1.stderr)
            self.assertTrue((home / ".codex" / "AGENTS.md.bak").is_file())
            text1 = codex_file.read_text(encoding="utf-8")
            self.assertIn("# Custom Codex Rules", text1)
            self.assertEqual(text1.count("<!-- agent-shared-workspace:start -->"), 1)

            w2 = self.run_tool("setup", "--client", "codex", "--command", "pip", "--write", "--home-dir", str(home))
            self.assertEqual(w2.returncode, 0, w2.stderr)
            self.assertEqual(codex_file.read_text(encoding="utf-8").count("<!-- agent-shared-workspace:start -->"), 1)

            wc = self.run_tool("setup", "--client", "cursor", "--command", "uvx", "--write", "--home-dir", str(home))
            self.assertEqual(wc.returncode, 0, wc.stderr)
            self.assertTrue((home / ".cursor" / "mcp.json.bak").is_file())
            mcp_data = json.loads(cursor_file.read_text(encoding="utf-8"))
            self.assertIn("other", mcp_data["mcpServers"])
            self.assertIn("agent-shared-workspace", mcp_data["mcpServers"])
            self.assertEqual(mcp_data["mcpServers"]["agent-shared-workspace"]["command"], "uvx")

    def test_exp_add_clean_human_title_and_body_tag_search(self) -> None:
        res = self.run_tool(
            "exp", "add",
            "--title", "干净中文标题 #Remotion",
            "--tag", "TTS,Short-Video",
            "--solution", "分离标题与标签",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        log = (self.root / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
        index_line = next(ln for ln in log.splitlines() if ln.startswith("| EXP-001 |"))
        self.assertIn("干净中文标题", index_line)
        self.assertNotIn("#remotion", index_line)
        self.assertNotIn("#tts", index_line)
        self.assertIn("- 标签：#tts #short-video #remotion", log)

        by_tag = self.run_tool("exp", "search", "--tag", "remotion")
        self.assertEqual(by_tag.returncode, 0, by_tag.stderr)
        self.assertIn("EXP-001", by_tag.stdout)

        tags_out = self.run_tool("exp", "search", "--list-tags")
        self.assertIn("#remotion (1)", tags_out.stdout)
        self.assertIn("#tts (1)", tags_out.stdout)

    def test_digest_preview_write_and_json(self) -> None:
        import json

        self.run_tool("project", "new", "视频实验", "--owner", "codex")
        self.run_tool("exp", "add", "--title", "渲染采样黑屏修复", "--tag", "remotion,webgl", "--solution", "启用 ANGLE")
        self.run_tool("exp", "add", "--title", "Word 封面保留下划线", "--tag", "docx,ooxml", "--solution", "深拷贝 XML")

        overview_path = self.root / "工作空间可读总览.md"
        preview = self.run_tool("digest")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("工作空间可读总览", preview.stdout)
        self.assertIn("短视频与音视频渲染", preview.stdout)
        self.assertIn("渲染采样黑屏修复", preview.stdout)
        self.assertFalse(overview_path.exists())

        written = self.run_tool("digest", "--write")
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertTrue(overview_path.is_file())
        text = overview_path.read_text(encoding="utf-8")
        self.assertIn("EXP-001", text)
        self.assertIn("EXP-002", text)

        js = self.run_tool("digest", "--json")
        self.assertEqual(js.returncode, 0, js.stderr)
        payload = json.loads(js.stdout)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["command"], "digest")
        self.assertEqual(payload["summary"]["exp_count"], 2)

    def test_brief_privacy_exclusion_budget_and_json(self) -> None:
        import json

        self.run_tool("project", "new", "隐私验证项目", "--owner", "antigravity")
        self.run_tool(
            "handoff", "001",
            "--agent", "antigravity",
            "--status", "进行中",
            "--done", "完成双视图交接验证",
            "--todo", "准备阶段验收",
        )
        self.run_tool("exp", "add", "--title", "Windows 编码坑", "--tag", "windows", "--solution", "强制 UTF-8")
        (self.root / "用户工作方式与偏好记忆.md").write_text(
            "# 偏好\n\n## 一、核心偏好\n- 优先中文沟通，简洁直接。\n\n## 二、已压缩历史\n- SHOULD_SKIP\n",
            encoding="utf-8",
        )
        (self.root / "用户个人背景档案.md").write_text(
            "# 个人隐私\n- PRIVATE_HOME_ADDRESS_SENTINEL\n",
            encoding="utf-8",
        )

        brief_res = self.run_tool("brief", "--project", "001", "--budget", "900")
        self.assertEqual(brief_res.returncode, 0, brief_res.stderr)
        self.assertLessEqual(len(brief_res.stdout.strip()), 905)
        self.assertIn("完成双视图交接验证", brief_res.stdout)
        self.assertNotIn("PRIVATE_HOME_ADDRESS_SENTINEL", brief_res.stdout)
        self.assertNotIn("SHOULD_SKIP", brief_res.stdout)

        brief_json = self.run_tool("brief", "--project", "001", "--budget", "3000", "--json")
        self.assertEqual(brief_json.returncode, 0, brief_json.stderr)
        data = json.loads(brief_json.stdout)
        self.assertEqual(data["command"], "brief")
        self.assertNotIn("PRIVATE_HOME_ADDRESS_SENTINEL", brief_json.stdout)
        self.assertIn("用户个人背景档案.md", data["privacy_excluded_files"])
        self.assertTrue(data["target_project"]["dir"].startswith("Project_001"))

    def test_unified_json_outputs_across_read_commands(self) -> None:
        import json

        self.run_tool("init", "--lang", "zh")
        self.run_tool("project", "new", "JSON验证", "--owner", "codex")
        self.run_tool("exp", "add", "--title", "JSON测试经验", "--tag", "json,ci", "--solution", "输出结构化JSON")
        self.run_tool("inbox", "add", "--title", "JSON待审条目", "--source", "codex", "--tag", "json")

        for args in (
            ("status", "--json"),
            ("doctor", "--json"),
            ("exp", "search", "--tag", "json", "--json"),
            ("exp", "search", "--list-tags", "--json"),
            ("exp", "get", "EXP-001", "--json"),
            ("inbox", "list", "--json"),
            ("project", "list", "--json"),
            ("project", "audit", "--json"),
        ):
            res = self.run_tool(*args)
            self.assertEqual(res.returncode, 0, f"{args} failed: {res.stderr}")
            parsed = json.loads(res.stdout)
            self.assertEqual(parsed["schema_version"], 1)
            self.assertIn("workspace_root", parsed)

    def test_project_new_auto_syncs_project_index(self) -> None:
        import json

        (self.root / "workspace.config.json").write_text(
            json.dumps(
                {
                    "lang": "zh",
                    "files": {
                        "agents": "AGENTS.md",
                        "board": "全局工作台.md",
                        "log": "全局复用与踩坑日志.md",
                        "sop": "新项目创建SOP.md",
                        "inbox": "记忆收件箱.md",
                        "index": "工作空间项目索引.md",
                    },
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        (self.root / "工作空间项目索引.md").write_text(
            "# 工作空间项目索引\n\n"
            "更新日期：2020-01-01\n\n"
            "## 当前状态\n\n"
            "- 当前最大项目编号：`Project_000`\n"
            "- 当前项目总数：0\n"
            "- 最近新增：\n",
            encoding="utf-8",
        )

        res = self.run_tool("project", "new", "自动索引同步", "--owner", "codex")
        self.assertEqual(res.returncode, 0, res.stderr)
        idx_text = (self.root / "工作空间项目索引.md").read_text(encoding="utf-8")
        self.assertIn("- 当前最大项目编号：`Project_001`", idx_text)
        self.assertIn("- 当前项目总数：1", idx_text)
        self.assertIn("`Project_001_自动索引同步`", idx_text)
        self.assertNotIn("2020-01-01", idx_text)

    def test_git_precommit_hook_install_and_redline_guard(self) -> None:
        import json

        (self.root / "workspace.config.json").write_text(
            json.dumps(
                {
                    "lang": "zh",
                    "governance": {"tag_policy": "ascii-lower"},
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        hook_path = self.root / ".git" / "hooks" / "pre-commit"

        st0 = self.run_tool("hook", "status", "--json")
        self.assertEqual(st0.returncode, 0, st0.stderr)
        self.assertFalse(json.loads(st0.stdout)["installed"])

        # Refuse overwriting custom hook unless --force
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
        refuse = self.run_tool("hook", "install")
        self.assertNotEqual(refuse.returncode, 0)

        inst = self.run_tool("hook", "install", "--force")
        self.assertEqual(inst.returncode, 0, inst.stderr)
        st1 = self.run_tool("hook", "status", "--json")
        self.assertTrue(json.loads(st1.stdout)["managed"])

        # Real commit with clean EXP change must pass pre-commit hook (and never deadlock lock)
        self.run_tool("exp", "add", "--title", "干净经验", "--tag", "git,hook", "--solution", "ok")
        cm_ok = self.run_tool("commit", "-m", "chore: clean commit through pre-commit hook")
        self.assertEqual(cm_ok.returncode, 0, cm_ok.stdout + cm_ok.stderr)

        # Fake GitHub token in staged file must be blocked and masked
        secret_tok = "ghp_" + ("A" * 36)
        (self.root / "leak_test.txt").write_text(f"token={secret_tok}\n", encoding="utf-8")
        subprocess.run(["git", "add", "leak_test.txt"], cwd=self.root, check=True)
        blk_sec = self.run_tool("check-staged")
        self.assertNotEqual(blk_sec.returncode, 0)
        self.assertNotIn(secret_tok, blk_sec.stdout + blk_sec.stderr)
        self.assertIn("****", blk_sec.stderr)
        subprocess.run(["git", "reset", "HEAD", "leak_test.txt"], cwd=self.root, check=True)
        (self.root / "leak_test.txt").unlink()

        # Staged non-ASCII tag under ascii-lower must be blocked by check-staged
        log_file = self.root / "全局复用与踩坑日志.md"
        orig_log = log_file.read_text(encoding="utf-8")
        log_file.write_text(orig_log + "\n- 标签：#中文标签\n", encoding="utf-8")
        subprocess.run(["git", "add", "全局复用与踩坑日志.md"], cwd=self.root, check=True)
        blk_tag = self.run_tool("check-staged", "--json")
        self.assertNotEqual(blk_tag.returncode, 0)
        self.assertIn("ascii-lower", blk_tag.stdout)
        subprocess.run(["git", "checkout", "--", "全局复用与踩坑日志.md"], cwd=self.root, check=True)

        # Broken EXP count must be blocked by check-staged
        log_file.write_text(orig_log.replace("现行条目（1 条）", "现行条目（99 条）"), encoding="utf-8")
        subprocess.run(["git", "add", "全局复用与踩坑日志.md"], cwd=self.root, check=True)
        blk_exp = self.run_tool("check-staged")
        self.assertNotEqual(blk_exp.returncode, 0)
        subprocess.run(["git", "checkout", "--", "全局复用与踩坑日志.md"], cwd=self.root, check=True)

        un = self.run_tool("hook", "uninstall")
        self.assertEqual(un.returncode, 0, un.stderr)
        self.assertFalse(hook_path.exists())

    def test_setup_hooks_preview_and_safe_merge(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as fake_home:
            home = Path(fake_home)
            prev = self.run_tool("setup", "--client", "claude", "--hooks", "--home-dir", str(home))
            self.assertEqual(prev.returncode, 0, prev.stderr)
            self.assertIn("SessionStart", prev.stdout)
            self.assertIn("guard --warn-only", prev.stdout)

            claude_dir = home / ".claude"
            claude_dir.mkdir(parents=True)
            settings_path = claude_dir / "settings.json"
            settings_path.write_text(
                json.dumps(
                    {
                        "env": {"ANTHROPIC_AUTH_TOKEN": "keep-this-untouched"},
                        "includeCoAuthoredBy": False,
                        "hooks": {
                            "SessionStart": [{"hooks": [{"type": "command", "command": "echo existing-hook"}]}]
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            w1 = self.run_tool("setup", "--client", "claude", "--hooks", "--write", "--home-dir", str(home))
            self.assertEqual(w1.returncode, 0, w1.stderr)
            self.assertTrue((claude_dir / "settings.json.bak").is_file())
            self.assertNotIn("keep-this-untouched", w1.stdout + w1.stderr)

            w2 = self.run_tool("setup", "--client", "claude", "--hooks", "--write", "--home-dir", str(home))
            self.assertEqual(w2.returncode, 0, w2.stderr)

            merged = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(merged["env"]["ANTHROPIC_AUTH_TOKEN"], "keep-this-untouched")
            self.assertFalse(merged["includeCoAuthoredBy"])
            # Existing custom hook + 1 idempotent managed SessionStart hook
            self.assertEqual(len(merged["hooks"]["SessionStart"]), 2)
            self.assertEqual(len(merged["hooks"]["Stop"]), 1)

            g_warn = self.run_tool("guard", "--warn-only")
            self.assertEqual(g_warn.returncode, 0, g_warn.stderr)

    def test_bm25_bilingual_synonym_search_and_exp_recommend(self) -> None:
        import json

        (self.root / "workspace.config.json").write_text(
            json.dumps(
                {
                    "lang": "zh",
                    "search": {"synonyms": {"渲染黑屏": ["shader-fail"]}},
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.run_tool(
            "exp", "add",
            "--title", "Windows 下 Remotion 启用 ANGLE 渲染 Three.js WebGL",
            "--tag", "remotion,threejs,webgl,windows",
            "--phenomenon", "Chromium 无 GPU 回退时页面 blank",
            "--solution", "chromiumOptions gl=angle",
        )
        self.run_tool(
            "exp", "add",
            "--title", "Excel 报表导出样式对齐",
            "--tag", "data,excel",
            "--solution", "openpyxl set column width",
        )
        self.run_tool(
            "exp", "add",
            "--title", "Shader 编译失败定位",
            "--tag", "shader-fail",
            "--solution", "检查 uniform 类型",
        )

        # Synonym recall: querying '黑屏' recalls WebGL/Three.js EXP-001
        syn_res = self.run_tool("exp", "search", "黑屏", "--json")
        self.assertEqual(syn_res.returncode, 0, syn_res.stderr)
        syn_data = json.loads(syn_res.stdout)
        self.assertGreaterEqual(syn_data["count"], 1)
        self.assertEqual(syn_data["matches"][0]["id"], "EXP-001")

        # Custom config synonym: '渲染黑屏' recalls 'shader-fail' EXP-003
        cfg_res = self.run_tool("exp", "search", "渲染黑屏", "--json")
        self.assertEqual(cfg_res.returncode, 0, cfg_res.stderr)
        cfg_ids = [m["id"] for m in json.loads(cfg_res.stdout)["matches"]]
        self.assertIn("EXP-003", cfg_ids)

        # Recommend based on project context
        self.run_tool("project", "new", "Remotion三维短片WebGL", "--owner", "codex")
        rec_res = self.run_tool("exp", "recommend", "--project", "001", "--top", "2", "--json")
        self.assertEqual(rec_res.returncode, 0, rec_res.stderr)
        rec_data = json.loads(rec_res.stdout)
        self.assertEqual(rec_data["recommendations"][0]["id"], "EXP-001")

        # Brief should also surface EXP-001 at the top via BM25
        br_res = self.run_tool("brief", "--project", "001", "--json")
        self.assertEqual(br_res.returncode, 0, br_res.stderr)
        br_data = json.loads(br_res.stdout)
        self.assertEqual(br_data["relevant_exps"][0]["id"], "EXP-001")



if __name__ == "__main__":
    unittest.main()
