#!/usr/bin/env python3
"""End-to-end tests for gemini-subagent.sh using a realistic mock `gemini --acp` server."""

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent / "gemini-subagent.sh"

MOCK_GEMINI_ACP = r'''#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

MODE = os.environ.get("MOCK_ACP_MODE", "normal")
LOG_FILE = os.environ.get("MOCK_ACP_LOG", "")

def log_event(obj):
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def send(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()

def wait_for_client_reply(expected_id):
    for line in sys.stdin:
        msg = json.loads(line)
        log_event({"dir": "c->a", "msg": msg})
        if "method" not in msg and msg.get("id") == expected_id:
            return msg.get("result")
        if msg.get("method") == "session/cancel":
            return {"outcome": {"outcome": "cancelled"}}
    return None

cwd = os.getcwd()
session_id = "sess_mock_001"

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    log_event({"dir": "c->a", "msg": msg})
    method = msg.get("method")
    req_id = msg.get("id")

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "authMethods": [{"id": "gemini-api-key", "name": "Gemini API Key"}],
                "agentInfo": {"name": "mock-gemini-cli", "version": "0.99.0"},
            },
        })
    elif method == "authenticate":
        key = (msg.get("params") or {}).get("_meta", {}).get("api-key")
        if key == "bad-key":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32001, "message": "Invalid API key"}})
        else:
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "session/new":
        cwd = (msg.get("params") or {}).get("cwd") or cwd
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": session_id}})
    elif method == "session/prompt":
        if MODE == "timeout":
            import select
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                ready, _, _ = select.select([sys.stdin], [], [], 0.1)
                if ready:
                    cancel_line = sys.stdin.readline()
                    if not cancel_line:
                        break
                    cancel_msg = json.loads(cancel_line)
                    log_event({"dir": "c->a", "msg": cancel_msg})
                    if cancel_msg.get("method") == "session/cancel":
                        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                        break
            continue

        # Stream a thought chunk (must NOT appear in stdout)
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "INTERNAL_SECRET_THOUGHT"},
                },
            },
        })

        # Emit a tool call notification
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc_1",
                    "title": "Write report",
                    "kind": "edit",
                    "status": "pending",
                },
            },
        })

        # Intentionally reuse req_id to verify client distinguishes requests vs responses!
        perm_options = [
            {"optionId": "proceed_always", "name": "Allow for this session", "kind": "allow_always"},
            {"optionId": "proceed_once", "name": "Allow", "kind": "allow_once"},
            {"optionId": "cancel", "name": "Reject", "kind": "reject_once"},
        ]

        if MODE == "perm_matrix":
            results = {}
            for idx, kind in enumerate(["read", "edit", "execute"], start=1):
                # First request deliberately collides with req_id!
                pid = req_id if idx == 1 else (100 + idx)
                send({
                    "jsonrpc": "2.0",
                    "id": pid,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": {"toolCallId": f"tc_{kind}", "title": f"Do {kind}", "kind": kind},
                        "options": perm_options,
                    },
                })
                reply = wait_for_client_reply(pid)
                results[kind] = (reply or {}).get("outcome", {}).get("optionId")
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": json.dumps(results, sort_keys=True)},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
            continue

        # Normal or overflow mode: request edit permission and write output file
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {"toolCallId": "tc_1", "title": "Write report.md", "kind": "edit"},
                "options": perm_options,
            },
        })
        reply = wait_for_client_reply(req_id)
        chosen = (reply or {}).get("outcome", {}).get("optionId")
        if chosen in ("proceed_always", "proceed_once"):
            out_target = os.environ.get("MOCK_OUT_REL", "report.md")
            out_file = Path(cwd) / out_target
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text("# Detailed Report\nAll 42 errors analyzed.\n", encoding="utf-8")

        if MODE == "overflow":
            big_reply = "SUMMARY: " + ("X" * 500)
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": big_reply},
                    },
                },
            })
        else:
            for chunk in ["- Done: analyzed log.\n", "- Output written to report.md."]:
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": chunk},
                        },
                    },
                })

        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
'''


class TestGeminiSubagent(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.mock_bin = self.root / "mock-gemini"
        self.mock_bin.write_text(MOCK_GEMINI_ACP, encoding="utf-8")
        self.mock_bin.chmod(self.mock_bin.stat().st_mode | stat.S_IXUSR)

        self.sample_log = self.root / "logs" / "build.log"
        self.sample_log.parent.mkdir(parents=True, exist_ok=True)
        self.sample_log.write_text("ERROR: boom\n" * 100, encoding="utf-8")
        self.acp_log = self.root / "acp-trace.jsonl"

    def tearDown(self):
        self.tmpdir.cleanup()

    def run_shell(self, args, extra_env=None):
        env = os.environ.copy()
        env.pop("GEMINI_API_KEY", None)
        env.pop("GOOGLE_API_KEY", None)
        env["GEMINI_BIN"] = str(self.mock_bin)
        env["MOCK_ACP_LOG"] = str(self.acp_log)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(SCRIPT_PATH), *args],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def read_trace_methods(self):
        events = [json.loads(line) for line in self.acp_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [e["msg"].get("method") for e in events if e["dir"] == "c->a" and e["msg"].get("method")]

    def test_normal_with_api_key_and_disk_output(self):
        res = self.run_shell(
            ["-c", str(self.root), "-i", "logs/build.log", "-o", "report.md", "Analyze build errors"],
            extra_env={"GEMINI_API_KEY": "test-key-123"},
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("- Done: analyzed log.", res.stdout)
        self.assertNotIn("INTERNAL_SECRET_THOUGHT", res.stdout)
        self.assertIn("[gemini-subagent] status=end_turn | tools=1 | out=report.md (", res.stdout)
        self.assertTrue((self.root / "report.md").exists())
        methods = self.read_trace_methods()
        self.assertEqual(methods, ["initialize", "authenticate", "session/new", "session/prompt"])

    def test_cached_login_skips_authenticate(self):
        res = self.run_shell(
            ["-c", str(self.root), "-i", "logs/build.log", "-o", "report.md", "Analyze build errors"]
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        methods = self.read_trace_methods()
        self.assertEqual(methods, ["initialize", "session/new", "session/prompt"])

    def test_permission_policies_and_id_collision(self):
        for policy, expected in [
            ("read-only", {"read": "proceed_always", "edit": "cancel", "execute": "cancel"}),
            ("safe", {"read": "proceed_always", "edit": "proceed_always", "execute": "cancel"}),
            ("all", {"read": "proceed_always", "edit": "proceed_always", "execute": "proceed_always"}),
        ]:
            with self.subTest(policy=policy):
                res = self.run_shell(
                    ["-c", str(self.root), "--approve", policy, "Test permissions"],
                    extra_env={"MOCK_ACP_MODE": "perm_matrix"},
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                first_line = res.stdout.strip().splitlines()[0]
                self.assertEqual(json.loads(first_line), expected)

    def test_stdout_overflow_truncates_and_saves_to_disk(self):
        res = self.run_shell(
            ["-c", str(self.root), "-o", "report.md", "--max-chars", "80", "Verbose task"],
            extra_env={"MOCK_ACP_MODE": "overflow"},
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("truncated to 80 chars", res.stdout)
        overflow_file = self.root / "report.md.reply.md"
        self.assertTrue(overflow_file.exists())
        self.assertIn("X" * 500, overflow_file.read_text(encoding="utf-8"))

    def test_timeout_sends_cancel_and_returns_124(self):
        res = self.run_shell(
            ["-c", str(self.root), "--timeout", "1", "Slow task"],
            extra_env={"MOCK_ACP_MODE": "timeout"},
        )
        self.assertEqual(res.returncode, 124)
        self.assertIn("timed out", res.stderr)
        methods = self.read_trace_methods()
        self.assertIn("session/cancel", methods)

    def test_missing_input_fails_fast(self):
        res = self.run_shell(["-c", str(self.root), "-i", "does/not/exist.log", "Analyze"])
        self.assertEqual(res.returncode, 2)
        self.assertIn("input path(s) not found", res.stderr)

    def test_dry_run_outputs_wrapped_prompt(self):
        res = self.run_shell(
            ["--dry-run", "-c", str(self.root), "-i", "logs/build.log", "-o", "report.md", "Summarize errors"]
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")
        self.assertIn("logs/build.log", res.stderr)
        self.assertIn("report.md", res.stderr)
        self.assertIn("Do NOT paste the full output", res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
