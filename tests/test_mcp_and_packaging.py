"""Tests for the zero-dependency MCP stdio server and multi-channel packaging."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_shared_workspace import mcp_server  # noqa: E402


class McpAndPackagingTest(unittest.TestCase):
    def _clean_mcp_env(self, workspace_root: Path) -> dict[str, str]:
        """Build child env WITHOUT PYTHONIOENCODING / PYTHONUTF8 crutches so real OS pipe encoding is tested."""
        env = dict(os.environ, AGENT_WORKSPACE_ROOT=str(workspace_root))
        env.pop("PYTHONIOENCODING", None)
        env.pop("PYTHONUTF8", None)
        src_dir = str(SRC_DIR)
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
        return env

    def _send_rpc_session(self, requests: list[dict], workspace_root: Path) -> list[dict]:
        env = self._clean_mcp_env(workspace_root)
        payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n").encode("utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "agent_shared_workspace.mcp_server"],
            input=payload,
            capture_output=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"MCP server exited non-zero: {proc.stderr.decode('utf-8', errors='replace')}",
        )
        stdout_text = proc.stdout.decode("utf-8")
        responses = []
        for line in stdout_text.splitlines():
            line = line.strip()
            if line:
                responses.append(json.loads(line))
        return responses

    def _send_content_length_session(self, requests: list[dict], workspace_root: Path) -> list[dict]:
        env = self._clean_mcp_env(workspace_root)
        frames: list[bytes] = []
        for idx, req in enumerate(requests):
            body = json.dumps(req, ensure_ascii=False).encode("utf-8")
            extra_hdr = b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n" if idx % 2 == 1 else b""
            header = f"Content-Length: {len(body)}\r\n".encode("ascii") + extra_hdr + b"\r\n"
            frames.append(header + body)

        proc = subprocess.run(
            [sys.executable, "-m", "agent_shared_workspace.mcp_server"],
            input=b"".join(frames),
            capture_output=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"MCP server exited non-zero: {proc.stderr.decode('utf-8', errors='replace')}",
        )

        # Parse Content-Length framed responses strictly by UTF-8 byte length
        stream = io.BytesIO(proc.stdout)
        responses: list[dict] = []
        while True:
            hdr = stream.readline()
            if not hdr:
                break
            if not hdr.strip():
                continue
            self.assertTrue(hdr.lower().startswith(b"content-length:"), f"Expected Content-Length header, got {hdr!r}")
            byte_len = int(hdr.split(b":", 1)[1].strip().decode("ascii"))
            sep = stream.readline()
            self.assertEqual(sep, b"\r\n")
            body = stream.read(byte_len)
            self.assertEqual(len(body), byte_len)
            responses.append(json.loads(body.decode("utf-8")))
        return responses

    def test_mcp_stdio_full_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            responses = self._send_rpc_session(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
                    },
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 999}},
                    {"jsonrpc": "2.0", "method": "custom/unsolicited_notification"},
                    {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "workspace_init", "arguments": {"lang": "en"}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "exp_add",
                            "arguments": {
                                "title": "MCP stdio stdout must stay clean",
                                "tags": ["mcp", "stdio"],
                                "phenomenon": "Client fails to parse JSON-RPC",
                                "cause": "Debug print wrote to stdout",
                                "solution": "Write logs to stderr only",
                                "criteria": "tools/list succeeds",
                                "agent": "test-client",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "exp_search", "arguments": {"tags": ["mcp"]}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "workspace_guard", "arguments": {}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {
                            "name": "inbox_add",
                            "arguments": {
                                "title": "Stage via MCP",
                                "source": "antigravity",
                                "tags": ["mcp"],
                                "solution": "Verify two-stage flow",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {"name": "inbox_list", "arguments": {"status": "pending"}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": "inbox_promote", "arguments": {"inbox_id": "INBOX-001", "agent": "reviewer"}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "inbox_add",
                            "arguments": {"title": "Disposable note", "source": "tester"},
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "inbox_dismiss",
                            "arguments": {"inbox_id": "INBOX-002", "reason": "not reusable"},
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 13,
                        "method": "tools/call",
                        "params": {"name": "workspace_doctor", "arguments": {}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 14,
                        "method": "tools/call",
                        "params": {"name": "inbox_archive", "arguments": {"dry_run": True}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 15,
                        "method": "tools/call",
                        "params": {"name": "project_audit", "arguments": {"top": 5}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 16,
                        "method": "tools/call",
                        "params": {"name": "workspace_setup", "arguments": {"client": "claude", "lang": "en", "include_hooks": True}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 26,
                        "method": "tools/call",
                        "params": {"name": "exp_recommend", "arguments": {"query": "stdio stdout", "top": 3, "json_output": True}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 17,
                        "method": "tools/call",
                        "params": {"name": "workspace_brief", "arguments": {"json_output": True, "budget": 1500}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 18,
                        "method": "tools/call",
                        "params": {"name": "workspace_digest", "arguments": {"write": False, "json_output": True}},
                    },
                    {"jsonrpc": "2.0", "id": 19, "method": "resources/list", "params": {}},
                    {"jsonrpc": "2.0", "id": 20, "method": "resources/templates/list", "params": {}},
                    {"jsonrpc": "2.0", "id": 21, "method": "resources/read", "params": {"uri": "workspace://brief"}},
                    {"jsonrpc": "2.0", "id": 22, "method": "resources/read", "params": {"uri": "workspace://exp/EXP-001"}},
                    {"jsonrpc": "2.0", "id": 23, "method": "resources/read", "params": {"uri": "workspace://unknown"}},
                    {"jsonrpc": "2.0", "id": 24, "method": "prompts/list", "params": {}},
                    {"jsonrpc": "2.0", "id": 25, "method": "prompts/get", "params": {"name": "handoff-check", "arguments": {"project": "001"}}},
                ],
                ws,
            )

            by_id = {r["id"]: r for r in responses}
            self.assertEqual(set(by_id.keys()), set(range(1, 27)))

            self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "agent-shared-workspace")
            self.assertEqual(by_id[1]["result"]["serverInfo"]["version"], "0.4.0")
            self.assertIn("resources", by_id[1]["result"]["capabilities"])
            self.assertIn("prompts", by_id[1]["result"]["capabilities"])
            tool_names = {t["name"] for t in by_id[3]["result"]["tools"]}
            self.assertIn("exp_add", tool_names)
            self.assertIn("inbox_add", tool_names)
            self.assertIn("inbox_list", tool_names)
            self.assertIn("inbox_promote", tool_names)
            self.assertIn("inbox_dismiss", tool_names)
            self.assertIn("inbox_archive", tool_names)
            self.assertIn("project_audit", tool_names)
            self.assertIn("workspace_setup", tool_names)
            self.assertIn("workspace_brief", tool_names)
            self.assertIn("workspace_digest", tool_names)
            self.assertIn("exp_recommend", tool_names)
            self.assertIn("workspace_doctor", tool_names)
            self.assertIn("handoff_record", tool_names)
            self.assertIn("workspace_guard", tool_names)

            self.assertFalse(by_id[4]["result"]["isError"])
            self.assertTrue((ws / "EXPERIENCES.md").is_file())
            self.assertTrue((ws / "INBOX.md").is_file())

            self.assertFalse(by_id[5]["result"]["isError"])
            self.assertIn("EXP-001", by_id[5]["result"]["content"][0]["text"])

            self.assertFalse(by_id[6]["result"]["isError"])
            self.assertIn("MCP stdio stdout must stay clean", by_id[6]["result"]["content"][0]["text"])

            self.assertTrue(by_id[7]["result"]["isError"])
            self.assertIn("GUARD WARNING", by_id[7]["result"]["content"][0]["text"])

            self.assertFalse(by_id[8]["result"]["isError"])
            self.assertIn("INBOX-001", by_id[8]["result"]["content"][0]["text"])
            self.assertFalse(by_id[9]["result"]["isError"])
            self.assertIn("Stage via MCP", by_id[9]["result"]["content"][0]["text"])
            self.assertFalse(by_id[10]["result"]["isError"])
            self.assertIn("EXP-002", by_id[10]["result"]["content"][0]["text"])

            self.assertFalse(by_id[11]["result"]["isError"])
            self.assertFalse(by_id[12]["result"]["isError"])
            self.assertIn("已驳回", by_id[12]["result"]["content"][0]["text"])
            self.assertFalse(by_id[13]["result"]["isError"])
            self.assertIn("0 error(s)", by_id[13]["result"]["content"][0]["text"])
            self.assertFalse(by_id[14]["result"]["isError"])
            self.assertIn("DRY-RUN", by_id[14]["result"]["content"][0]["text"])
            self.assertFalse(by_id[15]["result"]["isError"])
            self.assertFalse(by_id[16]["result"]["isError"])
            self.assertIn("agent-shared-workspace", by_id[16]["result"]["content"][0]["text"])
            self.assertIn("SessionStart", by_id[16]["result"]["content"][0]["text"])
            self.assertFalse(by_id[26]["result"]["isError"])
            rec_payload = json.loads(by_id[26]["result"]["content"][0]["text"])
            self.assertEqual(rec_payload["command"], "exp recommend")
            self.assertGreaterEqual(rec_payload["count"], 1)
            # Stage 1 Dual View & MCP Resources/Prompts
            self.assertFalse(by_id[17]["result"]["isError"])
            brief_payload = json.loads(by_id[17]["result"]["content"][0]["text"])
            self.assertEqual(brief_payload["command"], "brief")
            self.assertFalse(by_id[18]["result"]["isError"])
            digest_payload = json.loads(by_id[18]["result"]["content"][0]["text"])
            self.assertEqual(digest_payload["command"], "digest")
            res_uris = {r["uri"] for r in by_id[19]["result"]["resources"]}
            self.assertIn("workspace://brief", res_uris)
            self.assertIn("workspace://digest", res_uris)
            self.assertEqual(by_id[20]["result"]["resourceTemplates"][0]["uriTemplate"], "workspace://exp/{exp_id}")
            self.assertIn("Agent Workspace Cold-Start Brief", by_id[21]["result"]["contents"][0]["text"])
            self.assertIn("EXP-001", by_id[22]["result"]["contents"][0]["text"])
            self.assertEqual(by_id[23]["error"]["code"], -32602)
            prompt_names = {p["name"] for p in by_id[24]["result"]["prompts"]}
            self.assertIn("handoff-check", prompt_names)
            self.assertIn("handoff_record", by_id[25]["result"]["messages"][0]["content"]["text"])

    def test_mcp_utf8_chinese_content_length_framing_and_arg_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            responses = self._send_content_length_session(
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": None,
                    },
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {
                        # Omit lang -> must default to 'zh' matching cli.py, and lang: null must not become "None"
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "workspace_init", "arguments": {"lang": None, "no_git": True}},
                    },
                    {
                        # Chinese text + string tags ("docker,中文标签") + null optional fields + hyphen-prefixed values
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "exp_add",
                            "arguments": {
                                "title": "--no-localhost 中文管道编码与参数测试",
                                "tags": "docker,中文标签",
                                "phenomenon": None,
                                "cause": "--flag-like-cause",
                                "solution": "-m safe solution",
                                "criteria": None,
                            },
                        },
                    },
                    {
                        # Search hyphen-prefixed query and string tag
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "exp_search",
                            "arguments": {"query": "--no-localhost", "tags": "中文标签"},
                        },
                    },
                    {
                        # Null required argument must return isError=True cleanly
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "exp_add",
                            "arguments": {"title": None},
                        },
                    },
                    {
                        # Invalid arguments type -> JSON-RPC -32602
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "exp_get", "arguments": ["bad"]},
                    },
                    {
                        # Invalid params type -> JSON-RPC -32602
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/list",
                        "params": ["bad"],
                    },
                ],
                ws,
            )

            by_id = {r["id"]: r for r in responses}
            self.assertEqual(set(by_id.keys()), {1, 2, 3, 4, 5, 6, 7})

            # Default lang='zh' created Chinese skeleton docs
            self.assertFalse(by_id[2]["result"]["isError"])
            self.assertTrue((ws / "全局复用与踩坑日志.md").is_file())
            self.assertTrue((ws / "记忆收件箱.md").is_file())

            # Chinese + string tags + null optional fields + hyphen-prefixed values
            self.assertFalse(by_id[3]["result"]["isError"], by_id[3])
            log_text = (ws / "全局复用与踩坑日志.md").read_text(encoding="utf-8")
            self.assertIn("--no-localhost 中文管道编码与参数测试", log_text)
            self.assertIn("#docker", log_text)
            self.assertIn("#中文标签", log_text)
            self.assertNotIn("#d ", log_text)
            self.assertNotIn("None", log_text)
            self.assertIn("mcp-agent", log_text)
            self.assertIn("--flag-like-cause", log_text)

            # Hyphen-prefixed query search matched
            self.assertFalse(by_id[4]["result"]["isError"], by_id[4])
            self.assertIn("EXP-001", by_id[4]["result"]["content"][0]["text"])

            # Null required title rejected cleanly
            self.assertTrue(by_id[5]["result"]["isError"])
            self.assertIn("title", by_id[5]["result"]["content"][0]["text"])

            # Malformed arguments / params return -32602
            self.assertEqual(by_id[6]["error"]["code"], -32602)
            self.assertEqual(by_id[7]["error"]["code"], -32602)

    def test_mcp_protocol_error_handling_and_subprocess_failures(self) -> None:
        # Non-dict request -> -32600
        resp_arr = mcp_server.handle_request(["not", "an", "object"])
        assert resp_arr is not None
        self.assertEqual(resp_arr["error"]["code"], -32600)

        # Notification without id -> None (never responds)
        self.assertIsNone(mcp_server.handle_request({"jsonrpc": "2.0", "method": "any/notification"}))

        # Missing method with id -> -32600
        resp_no_method = mcp_server.handle_request({"jsonrpc": "2.0", "id": 99})
        assert resp_no_method is not None
        self.assertEqual(resp_no_method["error"]["code"], -32600)

        # TimeoutExpired and OSError inside _invoke_tool return structured isError=True
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="cli", timeout=60)):
            text_t, is_err_t = mcp_server._invoke_tool("workspace_guard", {})
            self.assertTrue(is_err_t)
            self.assertIn("timed out", text_t)

        with mock.patch("subprocess.run", side_effect=OSError("spawn failed")):
            text_o, is_err_o = mcp_server._invoke_tool("workspace_guard", {})
            self.assertTrue(is_err_o)
            self.assertIn("spawn failed", text_o)

    def test_mcp_json_config_boots_cleanly_without_claude_plugin_root(self) -> None:
        mcp_cfg = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))
        srv = mcp_cfg["mcpServers"]["agent-shared-workspace"]
        env = dict(os.environ)
        env.pop("CLAUDE_PLUGIN_ROOT", None)
        # Simulate an MCP client that passes unexpanded ${CLAUDE_PLUGIN_ROOT:-.}/src literally
        for k, v in srv.get("env", {}).items():
            env[k] = v

        req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
        proc = subprocess.run(
            [sys.executable, *srv["args"]],
            cwd=ROOT,
            input=req.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        reply = json.loads(proc.stdout.decode("utf-8").strip())
        self.assertEqual(reply["result"]["serverInfo"]["version"], "0.4.0")

    def test_bundled_copies_are_in_sync(self) -> None:
        canonical_tool = (ROOT / "src" / "workspace_tool.py").read_bytes()
        for copy_path in (
            ROOT / "src" / "agent_shared_workspace" / "cli.py",
            ROOT / "skills" / "shared-workspace" / "scripts" / "workspace_tool.py",
            ROOT / "integrations" / "deepseek-harness" / "skills" / "shared-workspace" / "scripts" / "workspace_tool.py",
        ):
            self.assertTrue(copy_path.is_file(), f"Missing bundled copy: {copy_path}")
            self.assertEqual(copy_path.read_bytes(), canonical_tool, f"Out-of-sync copy: {copy_path}")

        canonical_skill = (ROOT / "skills" / "shared-workspace" / "SKILL.md").read_bytes()
        dsh_skill = ROOT / "integrations" / "deepseek-harness" / "skills" / "shared-workspace" / "SKILL.md"
        self.assertEqual(dsh_skill.read_bytes(), canonical_skill)

    def test_plugin_and_registry_manifests_are_valid_json(self) -> None:
        for rel in (
            ".claude-plugin/plugin.json",
            ".claude-plugin/marketplace.json",
            ".mcp.json",
            "server.json",
            "integrations/deepseek-harness/package.json",
        ):
            path = ROOT / rel
            self.assertTrue(path.is_file(), f"Missing manifest: {rel}")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)

        plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["name"], "agent-shared-workspace")
        market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertTrue(market["plugins"])


if __name__ == "__main__":
    unittest.main()
