#!/usr/bin/env python3
"""End-to-end tests for dual-tool mcp_server.py (SDK fast path + warm ACP broker)."""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import mcp_server


MOCK_WARM_ACP = r'''#!/usr/bin/env python3
import json
import os
import select
import sys
import time
from pathlib import Path

LOG_FILE = os.environ.get("MOCK_WARM_LOG", "")
TIMEOUT_ONCE_FLAG = os.environ.get("MOCK_TIMEOUT_FLAG_FILE", "")


def log_ev(obj):
    if LOG_FILE:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def send(obj):
    sys.stdout.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def wait_reply(expected_id):
    for line in sys.stdin:
        msg = json.loads(line)
        log_ev(msg)
        if "method" not in msg and msg.get("id") == expected_id:
            return msg.get("result")
    return None


sess_counter = 0
sessions = {}
perm_options = [
    {"optionId": "proceed_always", "name": "Allow for this session", "kind": "allow_always"},
    {"optionId": "proceed_once", "name": "Allow", "kind": "allow_once"},
    {"optionId": "cancel", "name": "Reject", "kind": "reject_once"},
]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    log_ev(msg)
    method = msg.get("method")
    req_id = msg.get("id")

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "authMethods": [{"id": "gemini-api-key", "name": "API Key"}],
            },
        })
    elif method == "authenticate":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "session/new":
        sess_counter += 1
        sid = f"warm_sess_{sess_counter}"
        sessions[sid] = (msg.get("params") or {}).get("cwd") or os.getcwd()
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
    elif method == "session/prompt":
        params = msg.get("params") or {}
        sid = params.get("sessionId")
        cwd = sessions.get(sid, os.getcwd())
        prompt_text = (params.get("prompt") or [{}])[0].get("text", "")

        if TIMEOUT_ONCE_FLAG and Path(TIMEOUT_ONCE_FLAG).exists():
            Path(TIMEOUT_ONCE_FLAG).unlink()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                ready, _, _ = select.select([sys.stdin], [], [], 0.1)
                if ready:
                    cline = sys.stdin.readline()
                    if not cline:
                        break
                    cmsg = json.loads(cline)
                    log_ev(cmsg)
                    if cmsg.get("method") == "session/cancel":
                        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                        break
            continue

        # Ask permission for edit & execute to verify per-call approve policy on warm broker
        outcomes = {}
        for idx, kind in enumerate(["edit", "execute"], start=1):
            pid = req_id if idx == 1 else (500 + idx)
            send({
                "jsonrpc": "2.0",
                "id": pid,
                "method": "session/request_permission",
                "params": {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": f"tc_{idx}", "title": f"Op {kind}", "kind": kind},
                    "options": perm_options,
                },
            })
            rep = wait_reply(pid)
            outcomes[kind] = (rep or {}).get("outcome", {}).get("optionId")

        if outcomes.get("edit") in ("proceed_always", "proceed_once") and "out.md" in prompt_text:
            (Path(cwd) / "out.md").write_text(f"written in {sid}\n", encoding="utf-8")

        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "tool_call", "toolCallId": "tc_1", "kind": "edit", "title": "Write"},
            },
        })
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": json.dumps({"sid": sid, "cwd": cwd, "outcomes": outcomes, "argv": sys.argv[1:]})},
                },
            },
        })
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
'''


class FakeInteractionsClient:
    def __init__(self, response_text: str, total_tokens: int = 321):
        self.calls = []
        self._response_text = response_text
        self._total_tokens = total_tokens
        self.interactions = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            output_text=self._response_text,
            usage=SimpleNamespace(total_tokens=self._total_tokens),
        )


class TestDualToolMcpServer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        (self.root / "logs").mkdir()
        (self.root / "logs" / "a.log").write_text("ERROR A1\n", encoding="utf-8")
        (self.root / "logs" / "b.log").write_text("ERROR B2\n", encoding="utf-8")
        (self.root / "logs" / "bin.dat").write_bytes(b"\x00\x01\x02binary")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "skip.js").write_text("should skip", encoding="utf-8")

        self.mock_bin = self.root / "mock-gemini"
        self.mock_bin.write_text(MOCK_WARM_ACP, encoding="utf-8")
        self.mock_bin.chmod(self.mock_bin.stat().st_mode | stat.S_IXUSR)
        self.trace_log = self.root / "warm-trace.jsonl"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_sdk_fast_path_writes_output_and_returns_compact_summary(self):
        fake = FakeInteractionsClient(
            json.dumps({
                "file_content": "# Error Report\n- A1\n- B2\n",
                "summary": "- Found 2 errors (A1, B2).\n- Report written to reports/err.md.",
            }),
            total_tokens=456,
        )
        res = mcp_server.run_file_task(
            instruction="Extract all errors into a markdown report.",
            input_paths=["logs"],
            output_path="reports/err.md",
            cwd=str(self.root),
            thinking_level="low",
            client_factory=lambda: fake,
        )

        # Verify Interactions API contract
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertEqual(call["model"], "gemini-4-hydrogen")
        self.assertIs(call["store"], False)
        self.assertEqual(call["generation_config"], {"thinking_level": "low"})
        self.assertEqual(call["response_format"]["type"], "text")
        self.assertEqual(call["response_format"]["mime_type"], "application/json")
        self.assertIn("ERROR A1", call["input"])
        self.assertIn("ERROR B2", call["input"])
        self.assertIn("bin.dat (binary)", call["input"])

        # Verify disk output & compact summary
        out_file = self.root / "reports" / "err.md"
        self.assertTrue(out_file.exists())
        self.assertEqual(out_file.read_text(encoding="utf-8"), "# Error Report\n- A1\n- B2\n")
        self.assertIn("Found 2 errors", res)
        self.assertNotIn("# Error Report", res)
        self.assertIn("mode=sdk", res)
        self.assertIn("files=2", res)
        self.assertIn("tokens=456", res)
        self.assertIn("out=reports/err.md", res)

    def test_sdk_fast_path_json_fallback_and_overflow_truncation(self):
        # 1. Non-JSON fallback still saves deliverable to disk
        fake_raw = FakeInteractionsClient("RAW NON-JSON DELIVERABLE")
        res1 = mcp_server.run_file_task(
            instruction="Generate text",
            output_path="raw.txt",
            cwd=str(self.root),
            client_factory=lambda: fake_raw,
        )
        self.assertEqual((self.root / "raw.txt").read_text(encoding="utf-8"), "RAW NON-JSON DELIVERABLE")
        self.assertIn("json_fallback=true", res1)

        # 2. No output_path + verbose reply triggers truncation & overflow file
        fake_big = FakeInteractionsClient("SUMMARY: " + ("Z" * 300))
        res2 = mcp_server.run_file_task(
            instruction="Summarize",
            cwd=str(self.root),
            max_summary_chars=60,
            client_factory=lambda: fake_big,
        )
        self.assertIn("truncated to 60 chars", res2)
        overflow_files = list((self.root / ".gemini-subagent-out").glob("reply-*.md"))
        self.assertEqual(len(overflow_files), 1)
        self.assertIn("Z" * 300, overflow_files[0].read_text(encoding="utf-8"))

    def test_warm_acp_broker_reuses_single_process_across_calls(self):
        old_log = os.environ.get("MOCK_WARM_LOG")
        os.environ["MOCK_WARM_LOG"] = str(self.trace_log)
        broker = mcp_server.PersistentAcpBroker(gemini_bin=str(self.mock_bin), auth_mode="none")
        try:
            sub_dir = self.root / "subproj"
            sub_dir.mkdir()

            # Call 1: cold start with approve=safe
            r1 = broker.run_task(
                instruction="Write summary to out.md",
                output_path="out.md",
                cwd=str(self.root),
                approve="safe",
            )
            self.assertIn("mode=acp-cold", r1)
            self.assertEqual(broker.spawn_count, 1)
            p1 = json.loads(r1.splitlines()[0])
            self.assertEqual(p1["sid"], "warm_sess_1")
            self.assertEqual(p1["outcomes"], {"edit": "proceed_always", "execute": "cancel"})
            self.assertTrue((self.root / "out.md").exists())

            # Call 2: warm reuse in a DIFFERENT cwd and with approve=all!
            r2 = broker.run_task(
                instruction="Run check in subproj",
                cwd=str(sub_dir),
                approve="all",
            )
            self.assertIn("mode=acp-warm", r2)
            self.assertEqual(broker.spawn_count, 1)
            p2 = json.loads(r2.splitlines()[0])
            self.assertEqual(p2["sid"], "warm_sess_2")
            self.assertEqual(p2["cwd"], str(sub_dir.resolve()))
            self.assertEqual(p2["outcomes"], {"edit": "proceed_always", "execute": "proceed_always"})

            # Verify initialize was sent ONLY ONCE, while session/new was sent TWICE
            events = [json.loads(l) for l in self.trace_log.read_text(encoding="utf-8").splitlines() if l.strip()]
            methods = [e.get("method") for e in events if e.get("method")]
            self.assertEqual(methods.count("initialize"), 1)
            self.assertEqual(methods.count("session/new"), 2)

            # Call 3: switching model restarts broker cleanly
            r3 = broker.run_task(
                instruction="Use neon",
                cwd=str(self.root),
                model="gemini-4-neon",
                approve="read-only",
            )
            self.assertIn("mode=acp-cold", r3)
            self.assertEqual(broker.spawn_count, 2)
            p3 = json.loads(r3.splitlines()[0])
            self.assertEqual(p3["argv"], ["--acp", "-m", "gemini-4-neon"])
            self.assertEqual(p3["outcomes"], {"edit": "cancel", "execute": "cancel"})
        finally:
            broker.close()
            if old_log is None:
                os.environ.pop("MOCK_WARM_LOG", None)
            else:
                os.environ["MOCK_WARM_LOG"] = old_log

    def test_warm_acp_broker_recovers_after_timeout(self):
        flag_file = self.root / "trigger_timeout"
        flag_file.write_text("1", encoding="utf-8")
        old_flag = os.environ.get("MOCK_TIMEOUT_FLAG_FILE")
        os.environ["MOCK_TIMEOUT_FLAG_FILE"] = str(flag_file)
        broker = mcp_server.PersistentAcpBroker(gemini_bin=str(self.mock_bin), auth_mode="none")
        try:
            with self.assertRaises(TimeoutError):
                broker.run_task(instruction="Slow", cwd=str(self.root), timeout=1)

            # Next call should transparently cold-start a fresh broker and succeed
            r = broker.run_task(instruction="Recover", cwd=str(self.root), timeout=5)
            self.assertIn("mode=acp-cold", r)
            self.assertEqual(broker.spawn_count, 2)
        finally:
            broker.close()
            if old_flag is None:
                os.environ.pop("MOCK_TIMEOUT_FLAG_FILE", None)
            else:
                os.environ["MOCK_TIMEOUT_FLAG_FILE"] = old_flag


if __name__ == "__main__":
    unittest.main(verbosity=2)
