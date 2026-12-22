#!/usr/bin/env bash
# gemini-subagent.sh — Thin Shell ACP Client for offloading heavy tasks to `gemini --acp`
#
# Design principles ("只传路径、结果落盘"):
#   1. Parent agent (agy / Claude Code) passes only short instructions + file paths.
#   2. `gemini --acp` reads/writes files directly on disk inside `--cwd`.
#   3. Stdout returned to parent agent is strictly bounded (`--max-chars`),
#      saving full verbose replies to disk automatically if Gemini gets chatty.
#
# Dependencies: bash, python3 (stdlib only), gemini CLI (`npm i -g @google/gemini-cli`)

set -euo pipefail

CWD="$(pwd)"
MODEL="${GEMINI_SUBAGENT_MODEL:-}"
APPROVE="${GEMINI_SUBAGENT_APPROVE:-safe}"   # read-only | safe | all
AUTH_MODE="${GEMINI_SUBAGENT_AUTH:-auto}"    # auto | api-key | none
AUTH_METHOD="${GEMINI_SUBAGENT_AUTH_METHOD:-gemini-api-key}"
ACP_FLAG="${GEMINI_ACP_FLAG:---acp}"
GEMINI_BIN="${GEMINI_BIN:-gemini}"
TIMEOUT="${GEMINI_SUBAGENT_TIMEOUT:-300}"
MAX_CHARS="${GEMINI_SUBAGENT_MAX_CHARS:-1500}"
OUT_PATH=""
PROMPT_FILE=""
RAW_PROMPT=0
VERBOSE=0
DRY_RUN=0
declare -a IN_PATHS=()
declare -a EXTRA_GEMINI_ARGS=()

usage() {
  cat <<'EOF'
Usage: gemini-subagent.sh [options] -- "<task instruction>"
       gemini-subagent.sh [options] "<task instruction>"

Thin Shell ACP Client that delegates heavy read/write/generation work to `gemini --acp`
using the "paths-only, write-to-disk, short-summary-back" pattern to save parent agent tokens.

Options:
  -c, --cwd <dir>         Working directory for Gemini ACP session (default: current dir)
  -i, --in <path>         Input file/dir path for Gemini to read (repeatable; content is NOT inlined)
  -o, --out <path>        Output file path where Gemini should write the full result
  -m, --model <name>      Gemini model name (passed to `gemini -m <name>`)
  -p, --prompt-file <f>   Read task instruction from file instead of CLI argument
      --approve <policy>  Tool permission policy: read-only | safe (default) | all
                            - read-only: allow read/search/think/fetch only
                            - safe:      allow read-only + edit/move (blocks delete/execute)
                            - all:       auto-approve all tool calls (including shell & delete)
      --auth <mode>       Auth mode: auto (default) | api-key | none
                            - auto:    use GEMINI_API_KEY if set, otherwise rely on cached login
                            - api-key: require GEMINI_API_KEY and send ACP `authenticate`
                            - none:    skip ACP `authenticate` (use cached OAuth/CLI session)
      --acp-flag <flag>   ACP CLI flag (default: --acp; use --experimental-acp for old CLI)
      --max-chars <n>     Hard cap on stdout chars returned to parent agent (default: 1500; 0=unlimited)
      --timeout <sec>     Turn timeout in seconds (default: 300)
      --raw               Send task prompt as-is without the disk-output/concise-summary wrapper
  -v, --verbose           Print ACP tool calls & diagnostics to stderr (never pollutes stdout)
      --dry-run           Print the assembled prompt & command to stderr without running Gemini
  -h, --help              Show this help message

Environment variables:
  GEMINI_BIN              Path/name of gemini CLI binary (default: gemini)
  GEMINI_API_KEY          API key for `api-key` / `auto` auth mode (also checks GOOGLE_API_KEY)
  GEMINI_SUBAGENT_MODEL   Default model name
  GEMINI_SUBAGENT_APPROVE Default approval policy (safe)
  GEMINI_SUBAGENT_TIMEOUT Default timeout in seconds (300)
  GEMINI_ACP_FLAG         Override ACP flag (default: --acp)

Examples:
  # 1. Summarize a huge build log into report.md, returning only 3 lines to agy:
  gemini-subagent.sh -i logs/build.log -o report.md \
    "Extract all root-cause errors and group them by module."

  # 2. Batch-translate multiple docs in-place or into an output dir:
  gemini-subagent.sh -c /repo -i docs/en -o docs/zh/INDEX.md --approve safe \
    "Translate all markdown files in docs/en into docs/zh/ and write a summary index to docs/zh/INDEX.md."

  # 3. Generate boilerplate code directly to disk:
  gemini-subagent.sh -i src/schema.prisma -o src/generated/dto.ts \
    "Generate strict TypeScript DTOs and Zod schemas matching the Prisma models."
EOF
}

POSITIONAL=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -c|--cwd)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      CWD="$2"; shift 2 ;;
    -i|--in)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      IN_PATHS+=("$2"); shift 2 ;;
    -o|--out)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      OUT_PATH="$2"; shift 2 ;;
    -m|--model)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      MODEL="$2"; shift 2 ;;
    -p|--prompt-file)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      PROMPT_FILE="$2"; shift 2 ;;
    --approve)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      APPROVE="$2"; shift 2 ;;
    --auth)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      AUTH_MODE="$2"; shift 2 ;;
    --auth-method)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      AUTH_METHOD="$2"; shift 2 ;;
    --acp-flag)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      ACP_FLAG="$2"; shift 2 ;;
    --max-chars)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      MAX_CHARS="$2"; shift 2 ;;
    --timeout)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      TIMEOUT="$2"; shift 2 ;;
    --raw)
      RAW_PROMPT=1; shift ;;
    -v|--verbose)
      VERBOSE=1; shift ;;
    --dry-run)
      DRY_RUN=1; shift ;;
    --gemini-arg)
      [[ $# -ge 2 ]] || { echo "[gemini-subagent] missing value for $1" >&2; exit 2; }
      EXTRA_GEMINI_ARGS+=("$2"); shift 2 ;;
    -h|--help)
      usage; exit 0 ;;
    --)
      shift
      while [[ $# -gt 0 ]]; do POSITIONAL+=("$1"); shift; done
      break ;;
    -*)
      echo "[gemini-subagent] unknown option: $1 (use --help)" >&2
      exit 2 ;;
    *)
      POSITIONAL+=("$1"); shift ;;
  esac
done

case "$APPROVE" in
  read-only|safe|all) ;;
  *)
    echo "[gemini-subagent] invalid --approve value: '$APPROVE' (expected: read-only | safe | all)" >&2
    exit 2 ;;
esac

case "$AUTH_MODE" in
  auto|api-key|none) ;;
  *)
    echo "[gemini-subagent] invalid --auth value: '$AUTH_MODE' (expected: auto | api-key | none)" >&2
    exit 2 ;;
esac

if [[ ! -d "$CWD" ]]; then
  echo "[gemini-subagent] --cwd directory does not exist: $CWD" >&2
  exit 2
fi
ABS_CWD="$(cd "$CWD" && pwd -P)"

if [[ -n "$PROMPT_FILE" ]]; then
  if [[ ! -f "$PROMPT_FILE" ]]; then
    echo "[gemini-subagent] --prompt-file not found: $PROMPT_FILE" >&2
    exit 2
  fi
  TASK_PROMPT="$(cat "$PROMPT_FILE")"
elif [[ ${#POSITIONAL[@]} -gt 0 ]]; then
  TASK_PROMPT="${POSITIONAL[*]}"
elif [[ ! -t 0 ]]; then
  TASK_PROMPT="$(cat)"
else
  echo "[gemini-subagent] missing task instruction. Run with --help for usage." >&2
  exit 2
fi

if [[ -z "${TASK_PROMPT// }" ]]; then
  echo "[gemini-subagent] task instruction is empty." >&2
  exit 2
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[gemini-subagent] python3 is required on PATH." >&2
  exit 127
fi

if [[ "$DRY_RUN" -eq 0 ]] && ! command -v "$GEMINI_BIN" >/dev/null 2>&1; then
  echo "[gemini-subagent] '$GEMINI_BIN' CLI not found on PATH." >&2
  echo "Install with: npm install -g @google/gemini-cli" >&2
  exit 127
fi

# Serialize repeatable arrays using NUL-free newline-safe env vars via Python argv
IN_PATHS_JOINED=""
if [[ ${#IN_PATHS[@]} -gt 0 ]]; then
  IN_PATHS_JOINED="$(printf '%s\n' "${IN_PATHS[@]}")"
fi

EXTRA_ARGS_JOINED=""
if [[ ${#EXTRA_GEMINI_ARGS[@]} -gt 0 ]]; then
  EXTRA_ARGS_JOINED="$(printf '%s\n' "${EXTRA_GEMINI_ARGS[@]}")"
fi

export GSA_CWD="$ABS_CWD"
export GSA_MODEL="$MODEL"
export GSA_APPROVE="$APPROVE"
export GSA_AUTH_MODE="$AUTH_MODE"
export GSA_AUTH_METHOD="$AUTH_METHOD"
export GSA_ACP_FLAG="$ACP_FLAG"
export GSA_GEMINI_BIN="$GEMINI_BIN"
export GSA_TIMEOUT="$TIMEOUT"
export GSA_MAX_CHARS="$MAX_CHARS"
export GSA_OUT_PATH="$OUT_PATH"
export GSA_IN_PATHS="$IN_PATHS_JOINED"
export GSA_EXTRA_ARGS="$EXTRA_ARGS_JOINED"
export GSA_RAW_PROMPT="$RAW_PROMPT"
export GSA_VERBOSE="$VERBOSE"
export GSA_DRY_RUN="$DRY_RUN"
export GSA_TASK_PROMPT="$TASK_PROMPT"

exec python3 - <<'PY'
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


READ_ONLY_KINDS = {"read", "search", "think", "fetch"}
SAFE_KINDS = READ_ONLY_KINDS | {"edit", "move"}


def log_err(msg: str, verbose_only: bool = False) -> None:
    if verbose_only and not VERBOSE:
        return
    sys.stderr.write(f"[gemini-subagent] {msg}\n")
    sys.stderr.flush()


def env_lines(name: str) -> List[str]:
    val = os.environ.get(name, "")
    return [line for line in val.splitlines() if line.strip()]


CWD = os.environ["GSA_CWD"]
MODEL = os.environ.get("GSA_MODEL", "").strip()
APPROVE = os.environ.get("GSA_APPROVE", "safe").strip()
AUTH_MODE = os.environ.get("GSA_AUTH_MODE", "auto").strip()
AUTH_METHOD = os.environ.get("GSA_AUTH_METHOD", "gemini-api-key").strip()
ACP_FLAG = os.environ.get("GSA_ACP_FLAG", "--acp").strip()
GEMINI_BIN = os.environ.get("GSA_GEMINI_BIN", "gemini").strip()
TIMEOUT = int(os.environ.get("GSA_TIMEOUT", "300"))
MAX_CHARS = int(os.environ.get("GSA_MAX_CHARS", "1500"))
OUT_PATH = os.environ.get("GSA_OUT_PATH", "").strip()
IN_PATHS = env_lines("GSA_IN_PATHS")
EXTRA_ARGS = env_lines("GSA_EXTRA_ARGS")
RAW_PROMPT = os.environ.get("GSA_RAW_PROMPT", "0") == "1"
VERBOSE = os.environ.get("GSA_VERBOSE", "0") == "1"
DRY_RUN = os.environ.get("GSA_DRY_RUN", "0") == "1"
TASK_PROMPT = os.environ.get("GSA_TASK_PROMPT", "")


def resolve_path(p: str) -> Path:
    path = Path(p)
    if not path.is_absolute():
        path = Path(CWD) / path
    return path


def validate_inputs() -> None:
    missing = [p for p in IN_PATHS if not resolve_path(p).exists()]
    if missing:
        log_err(f"input path(s) not found: {', '.join(missing)}")
        sys.exit(2)


def build_prompt() -> str:
    if RAW_PROMPT:
        return TASK_PROMPT

    sections: List[str] = [
        "You are acting as a delegated sub-agent executing a heavy task on disk so the parent agent saves context tokens.",
        "Task:",
        TASK_PROMPT.strip(),
    ]

    if IN_PATHS:
        lines = "\n".join(f"- {p}" for p in IN_PATHS)
        sections.append(f"Input path(s) to read directly from disk (cwd: {CWD}):\n{lines}")

    if OUT_PATH:
        sections.append(
            f"Output requirement:\n"
            f"- Write the complete, detailed deliverable directly to `{OUT_PATH}` on disk (create parent directories if needed).\n"
            f"- Do NOT paste the full output or raw file contents into your final reply."
        )

    sections.append(
        "Final reply format (STRICT — will be consumed by the parent agent):\n"
        "- Return ONLY a concise summary (at most 5 short bullet points or 3-5 sentences).\n"
        "- Include: status, key findings/changes, and exact path(s) of any files created or modified.\n"
        "- Never dump raw logs, full code listings, or verbose prose in the final reply."
    )
    return "\n\n".join(sections)


def build_cmd() -> List[str]:
    cmd = [GEMINI_BIN]
    if ACP_FLAG:
        cmd.append(ACP_FLAG)
    if MODEL:
        cmd.extend(["-m", MODEL])
    cmd.extend(EXTRA_ARGS)
    return cmd


def extract_chunk_text(update: Dict[str, Any]) -> str:
    content = update.get("content")
    if isinstance(content, dict):
        if content.get("type") == "text" or "text" in content:
            return str(content.get("text", ""))
        return ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    if isinstance(content, str):
        return content
    return ""


def choose_permission_option(params: Dict[str, Any]) -> Dict[str, Any]:
    tool_call = params.get("toolCall") or {}
    kind = str(tool_call.get("kind") or "other").lower()
    title = str(tool_call.get("title") or kind)
    options = params.get("options") or []

    if APPROVE == "all":
        allowed = True
    elif APPROVE == "safe":
        allowed = kind in SAFE_KINDS
    else:  # read-only
        allowed = kind in READ_ONLY_KINDS

    def find_by_kinds(preferred_kinds: List[str], preferred_ids: List[str]) -> Optional[str]:
        for k in preferred_kinds:
            for opt in options:
                if str(opt.get("kind", "")).lower() == k and opt.get("optionId"):
                    return str(opt["optionId"])
        for oid in preferred_ids:
            for opt in options:
                if str(opt.get("optionId", "")).lower() == oid:
                    return str(opt["optionId"])
        return None

    if allowed:
        opt_id = find_by_kinds(
            ["allow_always", "allow_once"],
            ["proceed_always", "proceed_once", "allow_always", "allow_once"],
        )
        if opt_id:
            log_err(f"permission ALLOW ({APPROVE}): kind={kind} title={title!r} -> {opt_id}", verbose_only=True)
            return {"outcome": {"outcome": "selected", "optionId": opt_id}}
    else:
        opt_id = find_by_kinds(
            ["reject_once", "reject_always"],
            ["cancel", "reject_once", "reject_always"],
        )
        log_err(f"permission DENY ({APPROVE}): kind={kind} title={title!r} -> {opt_id or 'cancelled'}")
        if opt_id:
            return {"outcome": {"outcome": "selected", "optionId": opt_id}}
        return {"outcome": {"outcome": "cancelled"}}

    log_err(f"permission fallback cancel for kind={kind} (no matching optionId)")
    return {"outcome": {"outcome": "cancelled"}}


class AcpSubagentClient:
    def __init__(self, cmd: List[str], cwd: str) -> None:
        self.cmd = cmd
        self.cwd = cwd
        self.proc: Optional[subprocess.Popen] = None
        self.next_id = 0
        self.line_queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self.stderr_tail: List[str] = []
        self.text_chunks: List[str] = []
        self.tool_count = 0
        self.session_id: Optional[str] = None
        self._cancel_requested = False

    def start(self) -> None:
        log_err(f"spawning: {' '.join(self.cmd)} (cwd={self.cwd})", verbose_only=True)
        self.proc = subprocess.Popen(
            self.cmd,
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.line_queue.put(line)
        finally:
            self.line_queue.put(None)

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for line in self.proc.stderr:
            stripped = line.rstrip("\r\n")
            if stripped:
                self.stderr_tail.append(stripped)
                if len(self.stderr_tail) > 30:
                    self.stderr_tail.pop(0)
                if VERBOSE:
                    sys.stderr.write(f"[gemini stderr] {stripped}\n")
                    sys.stderr.flush()

    def send(self, payload: Dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def call(self, method: str, params: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        self.next_id += 1
        req_id = self.next_id
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        return self._wait_response(req_id, timeout)

    def cancel_session(self) -> None:
        self._cancel_requested = True
        if self.session_id and self.proc and self.proc.poll() is None:
            try:
                self.send({
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.session_id},
                })
            except Exception:
                pass

    def _wait_response(self, req_id: int, timeout: float) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.cancel_session()
                raise TimeoutError(f"ACP request id={req_id} timed out after {timeout:.0f}s")
            try:
                line = self.line_queue.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if self._cancel_requested:
                    raise KeyboardInterrupt("cancelled")
                continue

            if line is None:
                rc = self.proc.poll() if self.proc else None
                tail = "\n".join(self.stderr_tail[-10:])
                raise RuntimeError(
                    f"gemini ACP process closed stdout unexpectedly (exit={rc})."
                    + (f"\nLast stderr:\n{tail}" if tail else "")
                )

            stripped = line.strip()
            if not stripped:
                continue

            try:
                msg = json.loads(stripped)
            except json.JSONDecodeError:
                log_err(f"ignoring non-JSON stdout line: {stripped[:160]}", verbose_only=True)
                continue

            if not isinstance(msg, dict):
                continue

            # 1. Response to one of our requests (no 'method' field)
            if "method" not in msg and msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    raise RuntimeError(f"ACP error: {json.dumps(msg['error'], ensure_ascii=False)}")
                return msg.get("result") or {}

            # 2. Agent-to-client request (has both 'method' and 'id')
            method = msg.get("method")
            if method and "id" in msg:
                self._handle_agent_request(msg["id"], method, msg.get("params") or {})
                continue

            # 3. Notification (has 'method', no 'id')
            if method == "session/update":
                self._handle_session_update(msg.get("params") or {})

    def _handle_agent_request(self, agent_req_id: Any, method: str, params: Dict[str, Any]) -> None:
        if method == "session/request_permission":
            if self._cancel_requested:
                result = {"outcome": {"outcome": "cancelled"}}
            else:
                result = choose_permission_option(params)
            self.send({"jsonrpc": "2.0", "id": agent_req_id, "result": result})
            return

        log_err(f"unsupported agent callback method: {method}", verbose_only=True)
        self.send({
            "jsonrpc": "2.0",
            "id": agent_req_id,
            "error": {"code": -32601, "message": f"Method not supported by thin shell client: {method}"},
        })

    def _handle_session_update(self, params: Dict[str, Any]) -> None:
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            chunk = extract_chunk_text(update)
            if chunk:
                self.text_chunks.append(chunk)
        elif kind == "tool_call":
            self.tool_count += 1
            log_err(
                f"tool_call #{self.tool_count}: [{update.get('kind', 'other')}] {update.get('title', '')}",
                verbose_only=True,
            )
        elif kind == "tool_call_update":
            status = update.get("status")
            if status in ("completed", "failed"):
                log_err(
                    f"tool_call_update ({update.get('toolCallId', '')}): {status}",
                    verbose_only=True,
                )
        elif kind == "usage_update":
            log_err(f"usage_update: {json.dumps(update, ensure_ascii=False)}", verbose_only=True)

    def close(self) -> None:
        if not self.proc:
            return
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def save_overflow_reply(full_text: str) -> Path:
    if OUT_PATH:
        out_p = resolve_path(OUT_PATH)
        overflow = out_p.with_name(out_p.name + ".reply.md")
    else:
        out_dir = Path(CWD) / ".gemini-subagent-out"
        out_dir.mkdir(parents=True, exist_ok=True)
        overflow = out_dir / f"reply-{int(time.time())}-{os.getpid()}.md"
    overflow.parent.mkdir(parents=True, exist_ok=True)
    overflow.write_text(full_text, encoding="utf-8")
    return overflow


def emit_bounded_output(reply_text: str, stop_reason: str, tool_count: int) -> None:
    text = reply_text.strip()
    truncated_path: Optional[Path] = None

    if MAX_CHARS > 0 and len(text) > MAX_CHARS:
        truncated_path = save_overflow_reply(text)
        text = (
            text[:MAX_CHARS].rstrip()
            + f"\n\n... [truncated to {MAX_CHARS} chars to save parent tokens; full reply saved to {truncated_path}]"
        )

    if text:
        sys.stdout.write(text + "\n")

    meta_parts = [f"status={stop_reason}", f"tools={tool_count}"]
    if OUT_PATH:
        out_p = resolve_path(OUT_PATH)
        if out_p.exists():
            size = out_p.stat().st_size
            meta_parts.append(f"out={OUT_PATH} ({size} bytes)")
        else:
            meta_parts.append(f"out={OUT_PATH} (MISSING)")
    if truncated_path:
        meta_parts.append(f"full_reply={truncated_path}")

    sys.stdout.write(f"\n[gemini-subagent] {' | '.join(meta_parts)}\n")
    sys.stdout.flush()


def main() -> int:
    validate_inputs()
    prompt_text = build_prompt()
    cmd = build_cmd()

    if DRY_RUN:
        log_err(f"DRY RUN command: {json.dumps(cmd)}")
        log_err(f"DRY RUN cwd: {CWD}")
        log_err(f"DRY RUN approve={APPROVE} auth={AUTH_MODE} max_chars={MAX_CHARS} timeout={TIMEOUT}s")
        sys.stderr.write("--- PROMPT ---\n" + prompt_text + "\n--------------\n")
        return 0

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if AUTH_MODE == "api-key" and not api_key:
        log_err("--auth api-key requires GEMINI_API_KEY (or GOOGLE_API_KEY) to be set.")
        return 2

    client = AcpSubagentClient(cmd=cmd, cwd=CWD)

    def handle_sig(signum: int, _frame: Any) -> None:
        log_err(f"received signal {signum}, cancelling ACP session...")
        client.cancel_session()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    try:
        client.start()

        # 1. ACP initialize (tell agent to use its own local fs/tools directly)
        init_res = client.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "gemini-subagent-shell", "version": "1.0.0"},
            },
            timeout=min(30, TIMEOUT),
        )
        log_err(f"initialized: protocolVersion={init_res.get('protocolVersion')}", verbose_only=True)

        # 2. Optional authenticate
        auth_methods = init_res.get("authMethods") or []
        method_ids = {m.get("id") for m in auth_methods if isinstance(m, dict)}
        should_auth = False
        if AUTH_MODE == "api-key":
            should_auth = True
        elif AUTH_MODE == "auto" and api_key:
            should_auth = (not method_ids) or (AUTH_METHOD in method_ids)

        if should_auth:
            log_err(f"authenticating with methodId={AUTH_METHOD}", verbose_only=True)
            client.call(
                "authenticate",
                {"methodId": AUTH_METHOD, "_meta": {"api-key": api_key}},
                timeout=min(30, TIMEOUT),
            )

        # 3. Create session in target cwd
        sess_res = client.call(
            "session/new",
            {"cwd": CWD, "mcpServers": []},
            timeout=min(30, TIMEOUT),
        )
        session_id = sess_res.get("sessionId")
        if not session_id:
            raise RuntimeError(f"session/new did not return sessionId: {sess_res}")
        client.session_id = str(session_id)
        log_err(f"session created: {client.session_id}", verbose_only=True)

        # 4. Send prompt and stream updates until turn finishes
        prompt_res = client.call(
            "session/prompt",
            {
                "sessionId": client.session_id,
                "prompt": [{"type": "text", "text": prompt_text}],
            },
            timeout=TIMEOUT,
        )
        stop_reason = str(prompt_res.get("stopReason") or "end_turn")
        emit_bounded_output("".join(client.text_chunks), stop_reason, client.tool_count)
        return 0 if stop_reason == "end_turn" else 1

    except TimeoutError as exc:
        log_err(str(exc))
        return 124
    except KeyboardInterrupt:
        log_err("interrupted by signal.")
        return 130
    except Exception as exc:
        log_err(str(exc))
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
PY
