"""Keep the packaged CLI, skill copies, and all versioned manifests in sync."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class CliCopiesAndManifestsTest(unittest.TestCase):
    def test_cli_and_skill_copies_are_in_sync(self) -> None:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "sync_cli.py"), "--check"],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_all_manifests_share_identical_version_and_valid_schema(self) -> None:
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        m_pyproj = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
        self.assertIsNotNone(m_pyproj, "version missing from pyproject.toml")
        expected = m_pyproj.group(1)  # type: ignore[union-attr]
        self.assertEqual(expected, "0.2.1")

        # Verify all three console script entrypoints exist in pyproject.toml
        for script_name in ("agent-shared-workspace", "agent-workspace", "agent-workspace-mcp"):
            self.assertRegex(
                pyproject,
                re.compile(rf"^{re.escape(script_name)}\s*=", re.MULTILINE),
                f"Missing script {script_name}",
            )

        init_py = (ROOT / "src" / "agent_shared_workspace" / "__init__.py").read_text(encoding="utf-8")
        m_init = re.search(r'^__version__\s*=\s*"([^"]+)"', init_py, re.MULTILINE)
        self.assertIsNotNone(m_init)
        self.assertEqual(m_init.group(1), expected)  # type: ignore[union-attr]

        cli_py = (ROOT / "src" / "agent_shared_workspace" / "cli.py").read_text(encoding="utf-8")
        m_cli = re.search(r'^CLI_VERSION\s*=\s*"([^"]+)"', cli_py, re.MULTILINE)
        self.assertIsNotNone(m_cli)
        self.assertEqual(m_cli.group(1), expected)  # type: ignore[union-attr]

        server_json = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        self.assertEqual(server_json["version"], expected)
        self.assertEqual(server_json["packages"][0]["version"], expected)
        self.assertLessEqual(
            len(server_json["description"]),
            100,
            f"server.json description exceeds 100 chars ({len(server_json['description'])})",
        )

        plugin_json = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin_json["version"], expected)

        marketplace_json = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(marketplace_json["plugins"][0]["version"], expected)

        dsh_pkg = json.loads((ROOT / "integrations" / "deepseek-harness" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(dsh_pkg["version"], expected)

    def test_version_flag_works_from_standalone_copy_and_ignores_stale_pip_metadata(self) -> None:
        output = subprocess.check_output(
            [sys.executable, str(ROOT / "src" / "workspace_tool.py"), "--version"],
            cwd=ROOT,
            text=True,
        )
        self.assertEqual(output.strip(), "agent-workspace 0.2.1")

        # Load standalone workspace_tool.py with __package__ = None and mock importlib.metadata.version
        spec = importlib.util.spec_from_file_location("workspace_tool_standalone", ROOT / "src" / "workspace_tool.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with mock.patch("importlib.metadata.version", return_value="0.0.1-stale"):
            self.assertEqual(module.cli_version(), module.CLI_VERSION)


if __name__ == "__main__":
    unittest.main()
