# ACP-Gemini

[English](#english) | [中文说明](#中文说明)

> Thin **FastMCP Server** (`google-genai` SDK fast path + persistent warm `gemini --acp` broker) & standalone **Thin Shell ACP Client** for offloading heavy tasks from a primary coding agent (such as Antigravity / `agy` or Claude Code) to Gemini — following the **"Pass Paths Only, Write Results to Disk, Return Compact Summary"** discipline to dramatically save primary agent token usage.

---

<a id="english"></a>

## English

### Core Principle: How to Actually Save Primary Agent Usage

Offloading to a sub-agent often fails to save tokens when large file contents are copied through the primary agent's context window ("double billing"). **ACP-Gemini** enforces a zero-context-leak architecture:

- **Pass paths only**: The primary agent sends only short instructions + input/output file paths (`input_paths` / `-i`, `output_path` / `-o`).
- **Process & write on disk**: Reading large files, deep reasoning, batch transformations, and writing full deliverables happen entirely on the Gemini side.
- **Hard stdout cap**: Returned summaries are bounded (`max_summary_chars`, default 1200–1500 chars). If Gemini ever becomes verbose, the full reply is automatically saved to disk (`.reply.md` or `.gemini-subagent-out/`) and only a compact pointer is returned.

### Two Modes Included

| Mode | Entrypoint | Latency | Best For |
| --- | --- | --- | --- |
| **1. Dual-Tool FastMCP Server (Recommended)** | `mcp_server.py` | **Fastest** | `gemini_file_task`: direct `google-genai` Interactions API + Python disk I/O (~0.1s local overhead, 1 API round-trip).<br>`gemini_acp_task`: persistent warm `gemini --acp` broker (eliminates repeated 2–5s CLI cold starts) for autonomous repo exploration & multi-file edits. |
| **2. Standalone Thin Shell ACP Client** | `gemini-subagent.sh` | Zero-daemon | Zero third-party dependencies (`bash` + Python 3 stdlib + `gemini` CLI). Ideal for occasional heavy tasks without configuring MCP. |

### Repository Contents

| File | Description |
| --- | --- |
| `mcp_server.py` | Dual-tool FastMCP server (`gemini_file_task` + warm `gemini_acp_task` broker) |
| `pyproject.toml` | Python dependencies (`mcp>=1.9.0`, `google-genai>=3.8.0`) for `uv` / `pip` |
| `gemini-subagent.sh` | Standalone zero-dependency thin shell client for `gemini --acp` |
| `agy-gemini-offload-rule.md` | Drop-in system rule template defining offload thresholds (>500 lines, >3 files, batch ops) |
| `test_mcp_server.py` | End-to-end test suite for both MCP tools (mock SDK + warm ACP broker) |
| `test_gemini_subagent.py` | End-to-end test suite for `gemini-subagent.sh` (mock ACP server) |

### Quickstart — Option 1: Dual-Tool FastMCP Server (Recommended)

1. **Prerequisites**:
   - `gemini_file_task` uses `GEMINI_API_KEY` via the official `google-genai` SDK (default model: `gemini-4-hydrogen`; also supports `gemini-3.5-flash-lite`, `gemini-4-neon`, `gemini-4-carbon`).
   - `gemini_acp_task` uses the official Gemini CLI (`npm install -g @google/gemini-cli`), supporting either `GEMINI_API_KEY` or cached local CLI sign-in.

2. **Install dependencies**:
   ```bash
   git clone https://github.com/tonyhuang23-sys/ACP-Gemini.git
   cd ACP-Gemini
   uv sync
   # or: pip install -U mcp google-genai
   ```

3. **Register in your MCP config (`agy` / Claude Code)**:
   ```json
   {
     "mcpServers": {
       "gemini-subagent": {
         "command": "uv",
         "args": [
           "run",
           "--directory",
           "/path/to/ACP-Gemini",
           "python",
           "mcp_server.py"
         ],
         "env": {
           "GEMINI_API_KEY": "${GEMINI_API_KEY}",
           "GEMINI_FAST_MODEL": "gemini-4-hydrogen",
           "GEMINI_SUBAGENT_AUTH": "auto"
         }
       }
     }
   }
   ```

4. **Add delegation rules to your primary agent**:
   - **Antigravity (`agy`)**: Copy `agy-gemini-offload-rule.md` into `.agent/rules/gemini-offload.md`.
   - **Claude Code**: Append `agy-gemini-offload-rule.md` to `CLAUDE.md`.

### Quickstart — Option 2: Standalone Thin Shell (`gemini-subagent.sh`)

```bash
chmod +x gemini-subagent.sh
mkdir -p ~/.local/bin
ln -sf "$PWD/gemini-subagent.sh" ~/.local/bin/gemini-subagent

# 1. Analyze a large build log (paths only -> full report on disk -> 3-line summary)
gemini-subagent -i logs/build.log -o report.md \
  "Extract all root-cause errors grouped by module. Write full analysis to report.md and return a 3-sentence summary."

# 2. Batch-translate docs (--approve safe allows read/search/edit/move, blocks delete & shell)
gemini-subagent -c "$PWD" -i docs/en -o docs/zh/INDEX.md --approve safe \
  "Translate all Markdown files in docs/en into docs/zh/ and write an index to docs/zh/INDEX.md."

# 3. Generate boilerplate directly to disk
gemini-subagent -m gemini-4-hydrogen -i prisma/schema.prisma -o src/generated/dto.ts \
  "Generate strict TypeScript DTOs and Zod schemas."

# 4. Dry-run the assembled prompt without spawning gemini
gemini-subagent --dry-run -i logs/build.log -o report.md "Summarize errors"
```

### Permission Policies (`--approve` / `approve`)

- `read-only`: Allows `read`, `search`, `think`, `fetch` only.
- `safe` *(default)*: Allows `read-only` + `edit` and `move`; denies `delete` and `execute`.
- `all`: Auto-approves all ACP tool calls (including shell commands and deletions).

### Running Tests (No Real API Key Required)

```bash
python3 test_gemini_subagent.py
python3 test_mcp_server.py
```

---

<a id="中文说明"></a>

## 中文说明

### 核心原则：怎么用才能真正省下主控 Agent 额度？

很多卸载方案之所以没省下多少额度，是因为让主控 Agent 先读取几万字内容、再贴进参数发给子 Agent，最后又把长篇报告吐回主控上下文（两头扣费）。**ACP-Gemini** 从协议和工具层面强制落实 **“只传路径、结果落盘、摘要回传”**：

- **只传路径，不搬运内容**：主控只通过 `input_paths`（或 `-i`）和 `output_path`（或 `-o`）传路径与短指令。
- **重计算与写盘全在 Gemini 侧**：大文件读取、深度思考、批量处理、长文档/样板生成全部在子 Agent 内直接落盘，不穿透主控上下文。
- **stdout 硬上限兜底**：返回给主控的文本受 `max_summary_chars`（默认 1200~1500 字符）限制；即使 Gemini 偶发输出过长，脚本也会自动将完整回复写入磁盘（`.reply.md` 或 `.gemini-subagent-out/`），只给主控返回截断摘要 + 文件路径。

### 两种使用形态

| 形态 | 入口文件 | 速度特点 | 适用场景 |
| --- | --- | --- | --- |
| **1. 双工具极薄 FastMCP Server（推荐）** | `mcp_server.py` | **最快** | `gemini_file_task`：走官方 `google-genai` Interactions API + Python 直接读写盘（无 CLI 冷启、单次 API 往返落盘）。<br>`gemini_acp_task`：内部常驻复用单个热 `gemini --acp` 子进程（省去每次 2~5s 冷启），适合自主搜代码、多文件探索与修改。 |
| **2. 单文件零依赖薄 Shell** | `gemini-subagent.sh` | 零常驻 | 仅依赖 `bash` + Python 3 标准库 + `gemini` CLI，适合不想配置 MCP、只偶尔用 Shell 卸载大任务的场景。 |

### 快速开始 — 方式一：接入双工具 FastMCP Server（推荐）

1. **环境准备**：
   - 使用 `gemini_file_task` 需配置 `GEMINI_API_KEY`（默认模型 `gemini-4-hydrogen`，追求极限低延迟可切 `gemini-3.5-flash-lite`）。
   - 使用 `gemini_acp_task` 需安装 Gemini CLI（`npm install -g @google/gemini-cli`），支持 `GEMINI_API_KEY` 或复用本机已登录缓存。

2. **安装依赖**：
   ```bash
   git clone https://github.com/tonyhuang23-sys/ACP-Gemini.git
   cd ACP-Gemini
   uv sync
   # 或：pip install -U mcp google-genai
   ```

3. **在 `agy` / Claude Code 中配置 MCP**：
   ```json
   {
     "mcpServers": {
       "gemini-subagent": {
         "command": "uv",
         "args": [
           "run",
           "--directory",
           "/path/to/ACP-Gemini",
           "python",
           "mcp_server.py"
         ],
         "env": {
           "GEMINI_API_KEY": "${GEMINI_API_KEY}",
           "GEMINI_FAST_MODEL": "gemini-4-hydrogen",
           "GEMINI_SUBAGENT_AUTH": "auto"
         }
       }
     }
   }
   ```
   > 可选环境变量：
   > - `GEMINI_FAST_MODEL`：`gemini_file_task` 默认模型（默认 `gemini-4-hydrogen`）
   > - `GEMINI_ACP_MODEL`：`gemini_acp_task` 透传给 `gemini -m` 的模型
   > - `GEMINI_ACP_FLAG`：老版本 Gemini CLI 可改为 `--experimental-acp`（默认 `--acp`）
   > - `GEMINI_MCP_CWD`：未传 `cwd` 时的默认工作目录

4. **接入主控分工规则（明确卸载边界）**：
   - **Antigravity / `agy`**：将 `agy-gemini-offload-rule.md` 复制到项目的 `.agent/rules/gemini-offload.md`。
   - **Claude Code**：将 `agy-gemini-offload-rule.md` 追加到 `CLAUDE.md`。

### 快速开始 — 方式二：单独使用薄 Shell（`gemini-subagent.sh`）

```bash
chmod +x gemini-subagent.sh
mkdir -p ~/.local/bin
ln -sf "$PWD/gemini-subagent.sh" ~/.local/bin/gemini-subagent

# 1. 海量日志排障（只传路径 + 报告落盘 + 简短摘要回传）
gemini-subagent -i logs/build.log -o report.md \
  "提取所有报错根因并按模块归类，完整分析写入 report.md，只返回 3 句话摘要。"

# 2. 多文件批量处理（默认 --approve safe：允许读/搜/改/写，禁止删文件与执行 shell）
gemini-subagent -c "$PWD" -i docs/en -o docs/zh/INDEX.md --approve safe \
  "将 docs/en 下全部 Markdown 翻译到 docs/zh/，并在 docs/zh/INDEX.md 生成索引。"

# 3. 样板代码生成（直接写盘，主控只验收结构）
gemini-subagent -m gemini-4-hydrogen -v -i prisma/schema.prisma -o src/generated/dto.ts \
  "根据 schema 生成严格的 TypeScript DTO 与 Zod 校验代码。"

# 4. 演练组装后的指令（不实际拉起 gemini）
gemini-subagent --dry-run -i logs/build.log -o report.md "总结报错"
```

### 权限策略（`--approve` / `approve`）

- `read-only`：仅放行 `read` / `search` / `think` / `fetch`。
- `safe`（默认）：在只读基础上放行 `edit` / `move`，拒绝 `delete` 与 `execute`。
- `all`：全放行（包含 shell 命令执行与文件删除）。

### 运行本地测试（无需真实 API Key）

```bash
python3 test_gemini_subagent.py
python3 test_mcp_server.py
```
