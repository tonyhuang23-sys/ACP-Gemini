#!/usr/bin/env python3
"""Dual-tool thin FastMCP server for offloading heavy work to Gemini.

Designed to minimize parent agent (agy / Claude Code) token usage ("只传路径、结果落盘"):
  1. `gemini_file_task` (Fastest): Uses official `google-genai` Interactions API directly,
     reading input files and writing deliverables on disk in Python with 1 API round-trip.
  2. `gemini_acp_task` (Agentic): Keeps a single warm `gemini --acp` subprocess alive
     (eliminating repeated 2-5s CLI cold starts) for multi-file exploration and edits.

Run via stdio:
    uv run --directory /path/to/gemini-acp-subagent python mcp_server.py
"""

from __future__ import annotations

import atexit
import glob
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover - fallback for testing without mcp installed
    FastMCP = None  # type: ignore[assignment]


DEFAULT_FAST_MODEL = os.environ.get("GEMINI_FAST_MODEL", "gemini-4-hydrogen")
DEFAULT_ACP_MODEL = os.environ.get("GEMINI_ACP_MODEL", "")
DEFAULT_ACP_FLAG = os.environ.get("GEMINI_ACP_FLAG", "--acp")
DEFAULT_GEMINI_BIN = os.environ.get("GEMINI_BIN", "gemini")
DEFAULT_AUTH_MODE = os.environ.get("GEMINI_SUBAGENT_AUTH", "auto")
DEFAULT_AUTH_METHOD = os.environ.get("GEMINI_SUBAGENT_AUTH_METHOD", "gemini-api-key")
DEFAULT_CWD = os.environ.get("GEMINI_MCP_CWD", "")

READ_ONLY_KINDS = {"read", "search", "think", "fetch"}
SAFE_KINDS = READ_ONLY_KINDS | {"edit", "move"}
SKIP_DIR_NAMES = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    ".next",
}


def _log(msg: str) -> None:
    sys.stderr.write(f"[gemini-mcp] {msg}\n")
    sys.stderr.flush()


def _resolve_cwd(cwd: str) -> Path:
    base = cwd.strip() or DEFAULT_CWD or os.getcwd()
    path = Path(base).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"Working directory does not exist: {base}")
    return path


def _resolve_path(path_str: str, base_cwd: Path) -> Path:
    p = Path(path_str).expanduser()
    if not p.is_absolute():
        p = base_cwd / p
    return p.resolve()


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _expand_input_files(input_paths: List[str], base_cwd: Path, max_files: int = 200) -> List[Path]:
    """Expand files, directories, and glob patterns into sorted unique file paths."""
    collected: List[Path] = []
    seen = set()

    def add_file(fp: Path) -> None:
        resolved = fp.resolve()
        if resolved in seen or not resolved.is_file():
            return
        seen.add(resolved)
        collected.append(resolved)

    for raw in input_paths:
        raw = raw.strip()
        if not raw:
            continue
        has_glob = any(ch in raw for ch in ("*", "?", "["))
        if has_glob:
            pattern = raw if os.path.isabs(raw) else str(base_cwd / raw)
            matches = sorted(glob.glob(pattern, recursive=True))
            if not matches:
                raise FileNotFoundError(f"No files matched glob pattern: {raw}")
            for m in matches:
                mp = Path(m)
                if mp.is_file():
                    add_file(mp)
                elif mp.is_dir():
                    for root, dirs, files in os.walk(mp):
                        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIR_NAMES)
                        for fn in sorted(files):
                            add_file(Path(root) / fn)
        else:
            p = _resolve_path(raw, base_cwd)
            if not p.exists():
                raise FileNotFoundError(f"Input path not found: {raw}")
            if p.is_file():
                add_file(p)
            elif p.is_dir():
                for root, dirs, files in os.walk(p):
                    dirs[:] = sorted(d for d in dirs if d not in SKIP_DIR_NAMES)
                    for fn in sorted(files):
                        add_file(Path(root) / fn)
        if len(collected) > max_files:
            raise ValueError(f"Input expanded to more than {max_files} files; narrow input_paths or use gemini_acp_task.")

    return collected


def _read_inputs_bundle(
    input_paths: List[str],
    base_cwd: Path,
    max_total_bytes: int = 2_000_000,
) -> Tuple[str, int, List[str]]:
    """Read text files directly from disk into a single prompt bundle."""
    files = _expand_input_files(input_paths, base_cwd)
    blocks: List[str] = []
    skipped: List[str] = []
    total_bytes = 0

    for fp in files:
        try:
            rel = str(fp.relative_to(base_cwd))
        except ValueError:
            rel = str(fp)

        size = fp.stat().st_size
        with fp.open("rb") as fh:
            head = fh.read(4096)
            if _is_binary_bytes(head):
                skipped.append(f"{rel} (binary)")
                continue
            rest = fh.read()
        raw_bytes = head + rest

        if total_bytes + len(raw_bytes) > max_total_bytes:
            remaining = max(0, max_total_bytes - total_bytes)
            if remaining > 0:
                text = raw_bytes[:remaining].decode("utf-8", errors="replace")
                blocks.append(
                    f"=== FILE: {rel} (TRUNCATED at {remaining}/{size} bytes) ===\n{text}\n=== END FILE ==="
                )
                total_bytes += remaining
            skipped.append(f"{rel} (exceeded max_total_bytes={max_total_bytes})")
            break

        text = raw_bytes.decode("utf-8", errors="replace")
        blocks.append(f"=== FILE: {rel} ({size} bytes) ===\n{text}\n=== END FILE ===")
        total_bytes += len(raw_bytes)

    return "\n\n".join(blocks), len(blocks), skipped


def _save_overflow_reply(full_text: str, base_cwd: Path, out_path: Optional[Path]) -> Path:
    if out_path is not None:
        overflow = out_path.with_name(out_path.name + ".reply.md")
    else:
        out_dir = base_cwd / ".gemini-subagent-out"
        out_dir.mkdir(parents=True, exist_ok=True)
        overflow = out_dir / f"reply-{int(time.time())}-{os.getpid()}.md"
    overflow.parent.mkdir(parents=True, exist_ok=True)
    overflow.write_text(full_text, encoding="utf-8")
    return overflow


def _format_bounded_reply(
    reply_text: str,
    max_summary_chars: int,
    base_cwd: Path,
    out_path: Optional[Path],
    meta_parts: List[str],
) -> str:
    text = reply_text.strip()
    if max_summary_chars > 0 and len(text) > max_summary_chars:
        overflow = _save_overflow_reply(text, base_cwd, out_path)
        text = (
            text[:max_summary_chars].rstrip()
            + f"\n\n... [truncated to {max_summary_chars} chars to save parent tokens; full reply saved to {overflow}]"
        )
        meta_parts.append(f"full_reply={overflow}")
    footer = f"[gemini-mcp] {' | '.join(meta_parts)}"
    return f"{text}\n\n{footer}" if text else footer


# ---------------------------------------------------------------------------
# Fast Path: google-genai Interactions API + Direct Disk I/O
# ---------------------------------------------------------------------------


def _default_genai_client_factory() -> Any:
    from google import genai  # imported lazily so ACP-only users still work without API key

    return genai.Client()


def run_file_task(
    instruction: str,
    input_paths: Optional[List[str]] = None,
    output_path: str = "",
    cwd: str = "",
    model: str = "",
    thinking_level: str = "",
    max_output_tokens: int = 0,
    max_summary_chars: int = 1200,
    max_input_bytes: int = 2_000_000,
    client_factory: Optional[Callable[[], Any]] = None,
) -> str:
    """Execute a high-speed disk-to-disk task via `google-genai` Interactions API."""
    if not instruction.strip():
        raise ValueError("instruction must not be empty.")

    base_cwd = _resolve_cwd(cwd)
    chosen_model = (model or DEFAULT_FAST_MODEL).strip()
    t0 = time.monotonic()

    bundle_text = ""
    file_count = 0
    skipped: List[str] = []
    if input_paths:
        bundle_text, file_count, skipped = _read_inputs_bundle(
            input_paths, base_cwd, max_total_bytes=max_input_bytes
        )

    out_file: Optional[Path] = _resolve_path(output_path, base_cwd) if output_path.strip() else None

    prompt_parts = [f"Task:\n{instruction.strip()}"]
    if bundle_text:
        prompt_parts.append(f"Input files read from disk (cwd={base_cwd}):\n\n{bundle_text}")
    if skipped:
        prompt_parts.append("Skipped inputs:\n" + "\n".join(f"- {s}" for s in skipped))

    kwargs: Dict[str, Any] = {
        "model": chosen_model,
        "input": "\n\n".join(prompt_parts),
        "store": False,
    }

    gen_config: Dict[str, Any] = {}
    if thinking_level.strip():
        gen_config["thinking_level"] = thinking_level.strip()
    if max_output_tokens > 0:
        gen_config["max_output_tokens"] = max_output_tokens
    if gen_config:
        kwargs["generation_config"] = gen_config

    if out_file is not None:
        kwargs["system_instruction"] = (
            "You are a fast delegated sub-agent. Produce a JSON object with two fields:\n"
            "- `file_content`: the complete, ready-to-save deliverable text to write to disk.\n"
            "- `summary`: an ultra-concise summary (<= 5 short bullet points or 3 sentences) "
            "for the parent agent; never paste the full file content into `summary`."
        )
        kwargs["response_format"] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": {
                "type": "object",
                "properties": {
                    "file_content": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["file_content", "summary"],
            },
        }
    else:
        kwargs["system_instruction"] = (
            "You are a fast delegated sub-agent helping a parent coding agent save context tokens. "
            "Return ONLY a concise, high-signal summary (at most 5 bullet points or 3-5 sentences). "
            "Do not echo raw input files."
        )

    client = (client_factory or _default_genai_client_factory)()
    interaction = client.interactions.create(**kwargs)
    raw_output = getattr(interaction, "output_text", None) or ""
    elapsed = time.monotonic() - t0

    usage = getattr(interaction, "usage", None)
    total_tokens = getattr(usage, "total_tokens", None) if usage is not None else None

    meta = [f"mode=sdk", f"model={chosen_model}", f"files={file_count}", f"elapsed={elapsed:.2f}s"]
    if total_tokens is not None:
        meta.append(f"tokens={total_tokens}")

    if out_file is not None:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            parsed = json.loads(raw_output)
            file_content = str(parsed.get("file_content", ""))
            summary = str(parsed.get("summary", "")).strip()
        except (json.JSONDecodeError, AttributeError, TypeError):
            file_content = raw_output
            summary = (
                "Deliverable written to disk (model output was not valid JSON, saved raw text)."
            )
            meta.append("json_fallback=true")

        out_file.write_text(file_content, encoding="utf-8")
        out_bytes = out_file.stat().st_size
        meta.append(f"out={output_path} ({out_bytes} bytes)")
        return _format_bounded_reply(summary, max_summary_chars, base_cwd, out_file, meta)

    return _format_bounded_reply(raw_output, max_summary_chars, base_cwd, None, meta)


# ---------------------------------------------------------------------------
# Agentic Path: Persistent Warm `gemini --acp` Broker
# ---------------------------------------------------------------------------


def _extract_chunk_text(update: Dict[str, Any]) -> str:
    content = update.get("content")
    if isinstance(content, dict):
        if content.get("type") == "text" or "text" in content:
            return str(content.get("text", ""))
        return ""
    if isinstance(content, list):
        return "".join(str(item.get("text", "")) for item in content if isinstance(item, dict) and "text" in item)
    if isinstance(content, str):
        return content
    return ""


def _choose_permission(params: Dict[str, Any], approve: str) -> Dict[str, Any]:
    tool_call = params.get("toolCall") or {}
    kind = str(tool_call.get("kind") or "other").lower()
    options = params.get("options") or []

    if approve == "all":
        allowed = True
    elif approve == "safe":
        allowed = kind in SAFE_KINDS
    else:
        allowed = kind in READ_ONLY_KINDS

    def pick(pref_kinds: List[str], pref_ids: List[str]) -> Optional[str]:
        for k in pref_kinds:
            for opt in options:
                if str(opt.get("kind", "")).lower() == k and opt.get("optionId"):
                    return str(opt["optionId"])
        for oid in pref_ids:
            for opt in options:
                if str(opt.get("optionId", "")).lower() == oid:
                    return str(opt["optionId"])
        return None

    if allowed:
        oid = pick(["allow_always", "allow_once"], ["proceed_always", "proceed_once", "allow_always", "allow_once"])
        if oid:
            return {"outcome": {"outcome": "selected", "optionId": oid}}
    else:
        oid = pick(["reject_once", "reject_always"], ["cancel", "reject_once", "reject_always"])
        if oid:
            return {"outcome": {"outcome": "selected", "optionId": oid}}
    return {"outcome": {"outcome": "cancelled"}}


class PersistentAcpBroker:
    """Keeps one warm `gemini --acp` process alive across calls to avoid repeated CLI cold starts."""

    def __init__(
        self,
        gemini_bin: str = DEFAULT_GEMINI_BIN,
        acp_flag: str = DEFAULT_ACP_FLAG,
        auth_mode: str = DEFAULT_AUTH_MODE,
        auth_method: str = DEFAULT_AUTH_METHOD,
    ) -> None:
        self.gemini_bin = gemini_bin
        self.acp_flag = acp_flag
        self.auth_mode = auth_mode
        self.auth_method = auth_method

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._active_model: Optional[str] = None
        self._next_id = 0
        self._line_queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr_tail: List[str] = []
        self._spawn_count = 0

    @property
    def spawn_count(self) -> int:
        return self._spawn_count

    def _is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _build_cmd(self, model: str) -> List[str]:
        cmd = [self.gemini_bin]
        if self.acp_flag:
            cmd.append(self.acp_flag)
        if model:
            cmd.extend(["-m", model])
        return cmd

    def _ensure_started(self, model: str, boot_cwd: str, timeout: float) -> bool:
        """Start and initialize the warm ACP process if needed. Returns True if cold-started."""
        if self._is_alive() and self._active_model == model:
            return False

        self.close_unlocked()
        self._next_id = 0
        self._line_queue = queue.Queue()
        self._stderr_tail = []

        cmd = self._build_cmd(model)
        _log(f"cold-starting warm ACP broker: {' '.join(cmd)}")
        self._proc = subprocess.Popen(
            cmd,
            cwd=boot_cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._active_model = model
        self._spawn_count += 1

        proc_ref = self._proc
        q_ref = self._line_queue

        def read_stdout() -> None:
            assert proc_ref.stdout is not None
            try:
                for line in proc_ref.stdout:
                    q_ref.put(line)
            finally:
                q_ref.put(None)

        def read_stderr() -> None:
            assert proc_ref.stderr is not None
            for line in proc_ref.stderr:
                s = line.rstrip("\r\n")
                if s:
                    self._stderr_tail.append(s)
                    if len(self._stderr_tail) > 30:
                        self._stderr_tail.pop(0)

        threading.Thread(target=read_stdout, daemon=True).start()
        threading.Thread(target=read_stderr, daemon=True).start()

        # Handshake once per warm process lifetime
        init_res = self._call_unlocked(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "gemini-mcp-acp-broker", "version": "0.2.0"},
            },
            timeout=min(30.0, timeout),
            approve="read-only",
        )

        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
        if self.auth_mode == "api-key" and not api_key:
            self.close_unlocked()
            raise RuntimeError("GEMINI_SUBAGENT_AUTH=api-key requires GEMINI_API_KEY or GOOGLE_API_KEY.")

        auth_methods = init_res.get("authMethods") or []
        method_ids = {m.get("id") for m in auth_methods if isinstance(m, dict)}
        should_auth = self.auth_mode == "api-key" or (
            self.auth_mode == "auto" and bool(api_key) and ((not method_ids) or (self.auth_method in method_ids))
        )
        if should_auth:
            self._call_unlocked(
                "authenticate",
                {"methodId": self.auth_method, "_meta": {"api-key": api_key}},
                timeout=min(30.0, timeout),
                approve="read-only",
            )
        return True

    def _send_unlocked(self, payload: Dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self._proc.stdin.write(line + "\n")
        self._proc.stdin.flush()

    def _call_unlocked(
        self,
        method: str,
        params: Dict[str, Any],
        timeout: float,
        approve: str,
        chunks_out: Optional[List[str]] = None,
        tool_counter: Optional[List[int]] = None,
        session_id_for_cancel: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        self._send_unlocked({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if session_id_for_cancel and self._is_alive():
                    try:
                        self._send_unlocked({
                            "jsonrpc": "2.0",
                            "method": "session/cancel",
                            "params": {"sessionId": session_id_for_cancel},
                        })
                    except Exception:
                        pass
                raise TimeoutError(f"ACP {method} timed out after {timeout:.0f}s")

            try:
                line = self._line_queue.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue

            if line is None:
                rc = self._proc.poll() if self._proc else None
                tail = "\n".join(self._stderr_tail[-10:])
                raise RuntimeError(
                    f"Warm gemini --acp process exited unexpectedly (exit={rc})."
                    + (f"\nLast stderr:\n{tail}" if tail else "")
                )

            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue

            # 1. Response to our request
            if "method" not in msg and msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"ACP error: {json.dumps(msg['error'], ensure_ascii=False)}")
                return msg.get("result") or {}

            # 2. Agent-to-client request
            cb_method = msg.get("method")
            if cb_method and "id" in msg:
                if cb_method == "session/request_permission":
                    res = _choose_permission(msg.get("params") or {}, approve)
                    self._send_unlocked({"jsonrpc": "2.0", "id": msg["id"], "result": res})
                else:
                    self._send_unlocked({
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "error": {"code": -32601, "message": f"Unsupported callback: {cb_method}"},
                    })
                continue

            # 3. Streaming notifications
            if cb_method == "session/update":
                update = (msg.get("params") or {}).get("update") or {}
                kind = update.get("sessionUpdate")
                if kind == "agent_message_chunk" and chunks_out is not None:
                    txt = _extract_chunk_text(update)
                    if txt:
                        chunks_out.append(txt)
                elif kind == "tool_call" and tool_counter is not None:
                    tool_counter[0] += 1

    def run_task(
        self,
        instruction: str,
        input_paths: Optional[List[str]] = None,
        output_path: str = "",
        cwd: str = "",
        model: str = "",
        approve: str = "safe",
        timeout: int = 300,
        max_summary_chars: int = 1200,
        raw_prompt: bool = False,
    ) -> str:
        if not instruction.strip():
            raise ValueError("instruction must not be empty.")
        if approve not in ("read-only", "safe", "all"):
            raise ValueError(f"Invalid approve policy: {approve!r} (expected: read-only | safe | all)")

        base_cwd = _resolve_cwd(cwd)
        if input_paths:
            missing = [p for p in input_paths if p.strip() and not _resolve_path(p, base_cwd).exists()]
            if missing:
                raise FileNotFoundError(f"Input path(s) not found: {', '.join(missing)}")

        chosen_model = (model or DEFAULT_ACP_MODEL).strip()
        out_file = _resolve_path(output_path, base_cwd) if output_path.strip() else None

        if raw_prompt:
            prompt_text = instruction.strip()
        else:
            sections = [
                "You are acting as a delegated sub-agent executing a heavy task on disk so the parent agent saves context tokens.",
                f"Task:\n{instruction.strip()}",
            ]
            if input_paths:
                lines = "\n".join(f"- {p}" for p in input_paths if p.strip())
                sections.append(f"Input path(s) to inspect directly on disk (cwd: {base_cwd}):\n{lines}")
            if output_path.strip():
                sections.append(
                    f"Output requirement:\n"
                    f"- Write the complete, detailed deliverable directly to `{output_path}` on disk.\n"
                    f"- Do NOT paste the full deliverable or raw file contents into your final reply."
                )
            sections.append(
                "Final reply format (STRICT):\n"
                "- Return ONLY a concise summary (at most 5 short bullet points or 3-5 sentences).\n"
                "- Include status, key findings/changes, and exact path(s) of created/modified files."
            )
            prompt_text = "\n\n".join(sections)

        t0 = time.monotonic()
        with self._lock:
            try:
                cold_started = self._ensure_started(chosen_model, str(base_cwd), float(timeout))
                sess_res = self._call_unlocked(
                    "session/new",
                    {"cwd": str(base_cwd), "mcpServers": []},
                    timeout=min(30.0, float(timeout)),
                    approve=approve,
                )
                session_id = str(sess_res.get("sessionId") or "")
                if not session_id:
                    raise RuntimeError(f"session/new did not return sessionId: {sess_res}")

                chunks: List[str] = []
                tool_counter = [0]
                prompt_res = self._call_unlocked(
                    "session/prompt",
                    {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                    timeout=float(timeout),
                    approve=approve,
                    chunks_out=chunks,
                    tool_counter=tool_counter,
                    session_id_for_cancel=session_id,
                )
            except Exception:
                # Reset warm process on protocol error / timeout so next call starts cleanly
                self.close_unlocked()
                raise

        elapsed = time.monotonic() - t0
        stop_reason = str(prompt_res.get("stopReason") or "end_turn")
        meta = [
            "mode=acp-warm" if not cold_started else "mode=acp-cold",
            f"status={stop_reason}",
            f"tools={tool_counter[0]}",
            f"elapsed={elapsed:.2f}s",
        ]
        if out_file is not None:
            if out_file.exists():
                meta.append(f"out={output_path} ({out_file.stat().st_size} bytes)")
            else:
                meta.append(f"out={output_path} (MISSING)")

        return _format_bounded_reply("".join(chunks), max_summary_chars, base_cwd, out_file, meta)

    def close_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        self._active_model = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe and not pipe.closed:
                    pipe.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self.close_unlocked()


_GLOBAL_BROKER = PersistentAcpBroker()
atexit.register(_GLOBAL_BROKER.close)


def create_mcp_server() -> Any:
    if FastMCP is None:
        raise RuntimeError(
            "The `mcp` package is not installed. Run `uv sync` or `pip install mcp google-genai`."
        )

    mcp = FastMCP("gemini-subagent")

    @mcp.tool()
    def gemini_file_task(
        instruction: str,
        input_paths: Optional[List[str]] = None,
        output_path: str = "",
        cwd: str = "",
        model: str = "",
        thinking_level: str = "",
        max_summary_chars: int = 1200,
    ) -> str:
        """FASTEST offload tool (direct google-genai SDK + Python disk I/O, 1 API round-trip).

        Use this FIRST whenever input/output paths are known:
        - Summarizing or extracting errors from large logs/docs (>500 lines)
        - Batch-reading >3 known files for synthesis or extraction
        - Translating/cleaning files or generating boilerplate code directly to `output_path`

        Pass file/directory/glob paths in `input_paths` (NEVER paste large file contents into
        `instruction`) and set `output_path` so full deliverables are written to disk while
        only a tiny summary returns to your context window. Do NOT use for tiny <30-line edits.
        """
        return run_file_task(
            instruction=instruction,
            input_paths=input_paths,
            output_path=output_path,
            cwd=cwd,
            model=model,
            thinking_level=thinking_level,
            max_summary_chars=max_summary_chars,
        )

    @mcp.tool()
    def gemini_acp_task(
        instruction: str,
        input_paths: Optional[List[str]] = None,
        output_path: str = "",
        cwd: str = "",
        model: str = "",
        approve: str = "safe",
        timeout: int = 300,
        max_summary_chars: int = 1200,
    ) -> str:
        """AGENTIC offload tool backed by a persistent warm `gemini --acp` broker (no repeated CLI cold starts).

        Use this when Gemini needs to autonomously search a codebase, discover unknown files,
        apply multi-file in-place edits, or run tools inside `cwd`:
        - `approve`: 'read-only' (read/search only), 'safe' (default: + edit/move, blocks delete & shell),
          or 'all' (allows shell commands & delete).
        - Pass paths via `input_paths` and write detailed reports to `output_path` so only a compact
          summary enters your context window. Do NOT use for tiny edits or simple questions.
        """
        return _GLOBAL_BROKER.run_task(
            instruction=instruction,
            input_paths=input_paths,
            output_path=output_path,
            cwd=cwd,
            model=model,
            approve=approve,
            timeout=timeout,
            max_summary_chars=max_summary_chars,
        )

    return mcp


def main() -> None:
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
