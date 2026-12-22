# Gemini Sub-Agent 任务卸载规则（节省主控 Agent Token 额度）

当环境中已接入 `gemini-subagent` MCP Server（含 `gemini_file_task` / `gemini_acp_task`），或存在 `gemini-subagent.sh` 时，严格遵守以下路由与“**只传路径、结果落盘**”原则。

## 一、工具路由优先级（先快后全）

1. **优先用 `gemini_file_task`（最快，直连 `google-genai` SDK + Python 读写盘）**
   - 适用：输入/输出路径已知的重任务——大日志排障、长文档提炼、多文件汇总、批量翻译/清洗、根据 schema 生成样板代码并直接落盘到 `output_path`。
   - 特点：无 CLI 冷启、单次 API 往返直接写盘，通常比 ACP 快 2~5 倍。
2. **需要自主搜目录 / 多文件原地改动时用 `gemini_acp_task`（常驻热 `gemini --acp` Broker）**
   - 适用：需要子 Agent 自己 `grep`/探索未知文件、跨多文件批量重构、或按需调用工具的任务。
   - 特点：复用单个常驻 `gemini --acp` 子进程，免去每次 2~5 秒冷启；默认 `approve="safe"`（允许读/搜/改/写，禁止删文件与执行 shell）。
3. **未接入 MCP 时降级使用 `gemini-subagent.sh`**（命令行接口与上述原则完全一致）。

## 二、必须优先卸载的阈值（高 ROI）

凡符合以下任一条件，**不要先自己全量读取文件**，直接传路径卸载给 Gemini Sub-Agent：

1. **单文件 > 500 行**（或体积 > 30 KB）的日志、dump、长文档、大型源码初筛与错误提取。
2. **批量读取 > 3 个文件** 的归纳、跨文件对比或信息提取。
3. **大批量重复性处理**：清洗 JSON/CSV、多文档翻译、统一代码格式/注释。
4. **长篇初稿 / 样板代码生成**：让 Gemini 直接写入 `output_path`，主控只验收结构或 `git diff`。

## 三、禁止卸载的场景（低 ROI）

以下任务直接由主控 Agent 自己完成，**不要**绕道调用子 Agent：

- 改动少于 ~30 行的小修小补、单点 Bug 修复。
- 简单问答、单次小文件（≤ 500 行）精准读取。
- 需要紧贴当前完整对话上下文做精细架构决策的步骤。

## 四、防“两头扣费”铁律

1. **只传路径，绝不粘贴全文**：用 `input_paths`（或 `-i`）传路径/目录/glob，禁止把大文件内容塞进 `instruction`。
2. **长输出必须落盘**：指定 `output_path`（或 `-o`），只让子 Agent 返回 3~5 句摘要。
3. **按最小权限授权**：`gemini_acp_task` 优先用 `approve="read-only"` 或 `approve="safe"`；仅在明确需要跑测试/命令时才用 `approve="all"`。
4. **验收按需抽查**：拿到简短摘要后，仅按需局部读取产物关键片段，不要把几万字报告重新全量读回主控上下文。
