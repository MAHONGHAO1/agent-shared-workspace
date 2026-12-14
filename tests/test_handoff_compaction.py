"""Regression tests for dual-mode compact handoffs, dual-table EXP logs, and status filtering."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "src" / "workspace_tool.py"

DUAL_TABLE_LOG = """# 全局复用与踩坑日志

## 经验索引

### 现行条目（1 条）

| 编号 | 日期 | 类型 | 标题 | 位置 |
| --- | --- | --- | --- | --- |
| EXP-001 | 2026-12-09 | 复用方法 | 测试经验 #workspace | 正文 |

### 已并入 / 下沉 / 固化锚点（1 条）

| 编号 | 日期 | 一句结论 | 位置 |
| --- | --- | --- | --- |
| EXP-002 | 2026-12-08 | 旧经验归档锚点 | P001 |

## 经验正文

### EXP-001｜2026-12-09｜测试经验

正文附带参考表不应干扰索引校验：

| EXP-001 | 示例引用 |
| --- | --- |
| EXP-002 | 不应被误判重复 |
"""

BOARD = """# 全局工作台

## 项目登记与接续入口

| 编号 | 目录 | 当前状态 | 接续入口 |
| --- | --- | --- | --- |
"""


class HandoffCompactionAndDualTableTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "AGENTS.md").write_text("# 规则\n", encoding="utf-8")
        (self.root / "全局工作台.md").write_text(BOARD, encoding="utf-8")
        (self.root / "全局复用与踩坑日志.md").write_text(DUAL_TABLE_LOG, encoding="utf-8")
        (self.root / "新项目创建SOP.md").write_text("# SOP\n", encoding="utf-8")
        (self.root / ".gitignore").write_text(".workspace.lock\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=self.root, check=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_config(self, handoff_mode: str = "compact") -> None:
        cfg = {
            "lang": "zh",
            "project": {"handoff_mode": handoff_mode},
        }
        (self.root / "workspace.config.json").write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, AGENT_WORKSPACE_ROOT=str(self.root), PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, str(TOOL), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )

    def test_compact_mode_updates_current_block_archive_and_avoids_duplicate_date(self) -> None:
        self._write_config("compact")
        self.assertEqual(self.run_tool("project", "new", "Demo", "--owner", "tester").returncode, 0)

        result = self.run_tool(
            "handoff",
            "001",
            "--agent",
            "tester",
            "--status",
            "2026-12-14 进行中：压缩测试",
            "--done",
            "完成当前块\n完成归档",
            "--evidence",
            "tests/test_handoff_compaction.py",
            "--todo",
            "运行回归",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        project = self.root / "Project_001_Demo"
        current = (project / "docs" / "当前状态与交接.md").read_text(encoding="utf-8")
        self.assertIn("<!-- CURRENT:START -->", current)
        self.assertIn("<!-- CURRENT:END -->", current)
        self.assertIn("进行中：压缩测试", current)
        self.assertNotIn("## tester 交接", current)

        archive = project / "docs" / "交接归档"
        self.assertTrue(any(archive.glob("交接-*.md")))
        archived = "\n".join(p.read_text(encoding="utf-8") for p in archive.glob("交接-*.md"))
        self.assertIn("## tester 交接", archived)
        self.assertIn("完成当前块", archived)

        board = (self.root / "全局工作台.md").read_text(encoding="utf-8")
        self.assertIn("2026-12-14 进行中：压缩测试", board)
        self.assertNotIn("2026-12-14 2026-12-14", board)

    def test_auto_mode_preserves_append_until_migrated_then_stays_compact(self) -> None:
        self._write_config("auto")
        self.assertEqual(self.run_tool("project", "new", "AutoDemo", "--owner", "tester").returncode, 0)
        project = self.root / "Project_001_AutoDemo"
        handoff = project / "docs" / "当前状态与交接.md"

        # Before migration: auto keeps legacy append mode
        first = self.run_tool(
            "handoff",
            "001",
            "--agent",
            "tester",
            "--status",
            "进行中：追加模式",
            "--done",
            "第一轮记录",
        )
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        text_after_append = handoff.read_text(encoding="utf-8")
        self.assertIn("## tester 交接", text_after_append)
        self.assertNotIn("<!-- CURRENT:START -->", text_after_append)

        # Migrate -> lossless freeze + idempotency
        mig1 = self.run_tool("handoff", "migrate", "001")
        self.assertEqual(mig1.returncode, 0, mig1.stdout + mig1.stderr)
        archive_dir = project / "docs" / "交接归档"
        legacy_files = list(archive_dir.glob("legacy-*.md"))
        self.assertEqual(len(legacy_files), 1)
        self.assertEqual(legacy_files[0].read_text(encoding="utf-8"), text_after_append)

        mig2 = self.run_tool("handoff", "migrate", "001")
        self.assertEqual(mig2.returncode, 0, mig2.stdout + mig2.stderr)
        self.assertEqual(len(list(archive_dir.glob("legacy-*.md"))), 1)

        # After migration: auto detects markers and uses compact mode
        second = self.run_tool(
            "handoff",
            "001",
            "--agent",
            "tester",
            "--status",
            "已完成：自动识别压缩",
            "--done",
            "第二轮压缩",
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        text_after_compact = handoff.read_text(encoding="utf-8")
        self.assertIn("<!-- CURRENT:START -->", text_after_compact)
        self.assertIn("已完成：自动识别压缩", text_after_compact)
        self.assertNotIn("## tester 交接", text_after_compact)

    def test_dual_table_exp_log_passes_doctor_check_staged_and_search(self) -> None:
        self._write_config("compact")
        self.assertEqual(self.run_tool("project", "new", "DocCheck", "--owner", "tester").returncode, 0)
        self.assertEqual(
            self.run_tool(
                "handoff",
                "001",
                "--agent",
                "tester",
                "--status",
                "进行中：验证体检",
                "--done",
                "初始化完成",
            ).returncode,
            0,
        )
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)

        staged = self.run_tool("check-staged")
        self.assertEqual(staged.returncode, 0, staged.stdout + staged.stderr)
        self.assertIn("CHECK-STAGED OK", staged.stdout)

        subprocess.run(["git", "commit", "-m", "baseline"], cwd=self.root, check=True, capture_output=True)
        doc = self.run_tool("doctor")
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        self.assertIn("现行 1 条，锚点 1 条", doc.stdout)
        self.assertNotIn("计数不一致", doc.stdout)
        self.assertNotIn("重复 EXP", doc.stdout)
        self.assertNotIn("缺少正文段落", doc.stdout)

        search = self.run_tool("exp", "search", "归档锚点", "--json")
        self.assertEqual(search.returncode, 0, search.stdout + search.stderr)
        payload = json.loads(search.stdout)
        ids = [r["id"] for r in payload["matches"]]
        self.assertIn("EXP-002", ids)

    def test_status_filters_delivered_as_closed_unless_strong_active(self) -> None:
        board = (
            "# 全局工作台\n\n"
            "| 编号 | 目录 | 当前状态 | 接续入口 |\n"
            "| --- | --- | --- | --- |\n"
            "| 001 | Project_001_Delivered | 已交付：2026-10-27 根因已清，待用户核对 | `README.md` |\n"
            "| 002 | Project_002_Review | 2026-12-11 已交付验收，待用户审片 | `README.md` |\n"
            "| 003 | Project_003_Blocked | 阻塞：等待权限开通 | `README.md` |\n"
        )
        (self.root / "全局工作台.md").write_text(board, encoding="utf-8")
        res = self.run_tool("status", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        active_ids = [p["id"] for p in json.loads(res.stdout)["active_projects"]]
        self.assertNotIn("001", active_ids)
        self.assertIn("002", active_ids)
        self.assertIn("003", active_ids)


if __name__ == "__main__":
    unittest.main()
