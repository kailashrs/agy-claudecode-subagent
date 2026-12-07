#!/usr/bin/env python3
"""Unit tests for the claude-subagent MCP server."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server


class ClaudeSubagentServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.sessions_file = Path(self.tmpdir.name) / ".sessions.json"
        self.orig_sessions_path = server.SESSIONS_PATH
        server.SESSIONS_PATH = self.sessions_file

    def tearDown(self) -> None:
        server.SESSIONS_PATH = self.orig_sessions_path
        self.tmpdir.cleanup()

    def test_mcp_initialize_and_tools_list(self) -> None:
        init_resp = server.process_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        )
        self.assertIsNotNone(init_resp)
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "claude-subagent")

        # Notification returns None
        self.assertIsNone(server.process_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        list_resp = server.process_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            tool_names,
            ["claude_spawn", "claude_message", "claude_list_sessions", "claude_health"],
        )

    def test_role_presets_command_flags(self) -> None:
        reviewer_cmd = server.build_claude_args(
            claude_bin="/usr/local/bin/claude",
            session_id="sid-1",
            role="reviewer",
            worktree=False,
        )
        self.assertIn("--disallowedTools", reviewer_cmd)
        self.assertIn("Edit,Write", reviewer_cmd)
        self.assertNotIn("--permission-mode", reviewer_cmd)
        self.assertNotIn("--worktree", reviewer_cmd)

        coder_cmd = server.build_claude_args(
            claude_bin="/usr/local/bin/claude",
            session_id="sid-2",
            role="coder",
            worktree="feat-fix",
            model="sonnet",
            bare=True,
        )
        self.assertIn("--permission-mode", coder_cmd)
        self.assertIn("acceptEdits", coder_cmd)
        self.assertIn("--worktree", coder_cmd)
        self.assertIn("feat-fix", coder_cmd)
        self.assertIn("--model", coder_cmd)
        self.assertIn("sonnet", coder_cmd)
        self.assertIn("--bare", coder_cmd)

    def test_spawn_and_resume_session_lifecycle(self) -> None:
        fake_stdout_1 = json.dumps({"session_id": "uuid-123", "result": "Initial findings", "num_turns": 2})
        fake_stdout_2 = json.dumps({"session_id": "uuid-123", "result": "Follow-up verified", "num_turns": 1})

        with mock.patch.object(server, "find_claude_binary", return_value="/usr/local/bin/claude"):
            with mock.patch("subprocess.run") as mock_run:
                mock_run.side_effect = [
                    subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_stdout_1, stderr=""),
                    subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_stdout_2, stderr=""),
                ]

                spawn_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "claude_spawn",
                            "arguments": {"task": "Check auth flow", "cwd": self.tmpdir.name, "role": "researcher"},
                        },
                    }
                )
                spawn_data = json.loads(spawn_resp["result"]["content"][0]["text"])
                self.assertTrue(spawn_data["ok"])
                self.assertEqual(spawn_data["session_id"], "uuid-123")
                self.assertEqual(spawn_data["output"], "Initial findings")

                # Resume without passing cwd or role explicitly: inherits from stored session
                msg_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "claude_message",
                            "arguments": {"session_id": "uuid-123", "message": "Check line 42"},
                        },
                    }
                )
                msg_data = json.loads(msg_resp["result"]["content"][0]["text"])
                self.assertTrue(msg_data["ok"])
                self.assertEqual(msg_data["role"], "researcher")
                self.assertEqual(msg_data["output"], "Follow-up verified")

                resumed_cmd = mock_run.call_args_list[1].args[0]
                self.assertIn("--resume", resumed_cmd)
                self.assertIn("uuid-123", resumed_cmd)
                self.assertIn("--disallowedTools", resumed_cmd)
                self.assertNotIn("--max-turns", mock_run.call_args_list[0].args[0])
                self.assertIsNone(mock_run.call_args_list[0].kwargs["timeout"])
                self.assertIsNone(mock_run.call_args_list[1].kwargs["timeout"])
                self.assertIn("Check auth flow", mock_run.call_args_list[0].kwargs["input"])
                self.assertEqual(mock_run.call_args_list[1].kwargs["input"], "Check line 42")

                list_resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {"name": "claude_list_sessions", "arguments": {}},
                    }
                )
                list_data = json.loads(list_resp["result"]["content"][0]["text"])
                self.assertEqual(list_data["total"], 1)
                self.assertEqual(list_data["sessions"][0]["turns"], 2)

    def test_missing_claude_binary_returns_actionable_error(self) -> None:
        with mock.patch.object(server, "find_claude_binary", return_value=None):
            resp = server.process_request(
                {
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tools/call",
                    "params": {"name": "claude_health", "arguments": {}},
                }
            )
            self.assertTrue(resp["result"]["isError"])
            data = json.loads(resp["result"]["content"][0]["text"])
            self.assertFalse(data["ok"])
            self.assertIn("CLAUDE_BIN", data["error"])

    def test_desktop_version_key_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "2.1.328" / "aaa" / "claude.app" / "Contents" / "MacOS" / "claude"
            p2 = Path(tmp) / "2.1.330" / "bbb" / "claude.app" / "Contents" / "MacOS" / "claude"
            p1.parent.mkdir(parents=True)
            p2.parent.mkdir(parents=True)
            p1.write_text("x")
            p2.write_text("x")
            ordered = sorted([p1, p2], key=server._version_key, reverse=True)
            self.assertEqual(ordered[0], p2)

    def test_health_reports_unauthenticated_cli(self) -> None:
        with mock.patch.object(server, "find_claude_binary", return_value="/tmp/claude"):
            with mock.patch("subprocess.run") as mock_run:
                mock_run.side_effect = [
                    subprocess.CompletedProcess(args=[], returncode=0, stdout="2.1.330 (Claude Code)\n", stderr=""),
                    subprocess.CompletedProcess(
                        args=[],
                        returncode=0,
                        stdout='{"loggedIn": false, "authMethod": "none"}\n',
                        stderr="",
                    ),
                ]
                resp = server.process_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 21,
                        "method": "tools/call",
                        "params": {"name": "claude_health", "arguments": {}},
                    }
                )
                self.assertTrue(resp["result"]["isError"])
                data = json.loads(resp["result"]["content"][0]["text"])
                self.assertFalse(data["ok"])
                self.assertFalse(data["loggedIn"])
                self.assertIn("auth login", data["error"])


if __name__ == "__main__":
    unittest.main()
