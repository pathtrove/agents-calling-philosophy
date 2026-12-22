# Changelog

## [Unreleased] (0.4.1)

### 主要变更

- **CLI / MCP 入口拦截与严格溯源审批（Commit 1，`docs#665`、`docs#678`、`#10`、`#13`）**：
  - 覆盖 Claude Code `Bash` 与远端桥接 MCP `bash`、以及 AGY `run_command` / `call_mcp_tool`（远端桥接 `bash`）。
  - 严格结构化人类溯源校验：仅认可 `origin.kind == "human"`、`queued_command` 与 `AskUserQuestion`；剥离 `<pasted_content>` 粘贴块；AGY 侧要求 `USER_INPUT` + `USER_EXPLICIT` 且核对 `history.jsonl`；本会话中枢入站飞书回复经 `comm-hub` `node.db` 核验。
  - 显式表态、否定语义、撤销与 24h 陈旧兜底（`批-4` 新任务仍须重新询问用户）。
  - 单条命令先写后执行、`base64` 解码执行与本地脚本内容检查；落实 `#10` 第 3 条（拒绝后不静默回退到未授权模型）；脱敏审计日志（不记录原始命令或密钥）。
- **缺失网关凭据提示、`--out /dev/stdout` 管道修复与展示微调（Commit 2，`docs#675`、`#14`、`docs#617`、`docs#665`）**：
  - `routes.py` 新增 `has_gateway_credentials`（不返回、不打印密钥值）；`llm-call.py` 与 `tool-call.py` 在缺失网关凭据或凭据文件不可读时直接给出中文提示「这台机器没有网关凭据，模型和 jev 都调不了，请告诉用户。」；`agents_ask` / `agents-query.py ask` 在正常回答首行前置该提示（双端都连不上时保持 `BOTH_DOWN_STOP_MSG` 在首句，提示附在末尾）。
  - 修复 `llm-call.py --out /dev/stdout`（或任意非普通文件）在 `load_done()` 中阻塞挂起的问题（`#14`），普通文件断点续跑保持不变。
  - 4 项展示微调：`BOTH_DOWN_STOP_MSG` 改为「经网关的模型多半也调不通」；`resolve` 在仅 `/tools-status/models` 不可用且无缓存时于 `stderr` 输出 `MODELS_DOWN_STOP_MSG`（保持 `--json` stdout 严格合法 JSON）；总览不可用/降级恢复时间显示为 `(预计恢复 <timestamp>)`；`show harnesses` 在 `stderr` 说明其输出为未经客户端新鲜度与故障规则判定的原始 API JSON（保持 `stdout` 严格合法 JSON）。

### 诚实的已知限制（`0.4.1` 第一步**未**覆盖）

- 无法在本地读取的远端脚本内容；
- `tmux send-keys`、交互式打开 `codex` / `agy` / `claude` 后再在界面内切换模型；
- `agentbus` 的 `create_session` / `set_session_model` 以及 Claude Code Workflow 工具；
- 直接篡改本地 transcript / `history.jsonl` 文件；
- Codex CLI（已移除 `plugin_hooks`）及 Codex transcript 中人类发言与注入内容的歧义（目前仅 `llm-call.py` 检查 Codex transcript 并排除 `[agentbus]` / `comm` 头）；
- 跨会话 / 外部 `comm` 审批（`0.4.1` 一律拒绝，待 `comm` 签发卡片包含正文与模型名；同机跨会话读取延后至第二步）；
- 续接会话（`codex exec resume`、`codex review`、`agy --continue/--conversation`、`claude --resume`）且原始会话记录位于远端或本地不可读时；
- 不写 `history.jsonl` 的 AGY 非 TUI 远端/hub 输入（fail-closed；需走 `comm-hub` 审批）；
- `批-4` 下的新任务边界无法由程序自动判定（24 小时仅作过期兜底，新任务仍需重新询问用户）。

## v0.4.0 (2026-12-22)

### 主要变更

- **切换至实时双端点状态源**：用实时双端点 CPA `/tools-status/models` 与 `/tools-status/harnesses` 取代原有 `agents-local` 本地快照与漂移校验流程，并配套独立故障切换（failover）缓存机制（`docs#640`）。
- **明确宿主状态结论与陈旧宕机保留**：改进 `harnesses` 状态查询与主机维度输出，给出明确的状态结论，并在缓存或远端异常时保留既有的宕机/不可用状态，避免误报为可用（`docs#659`、`docs#661`）。
- **强化 `--user-approval` 点名校验**：`scripts/llm-call.py` 在传入 `--user-approval` 时要求显式点名目标模型（完整 ID、去前缀名、提取系列名或非泛称登记别名），并补齐 `llm-call.py` 与 `hooks/guard_expensive_subagent.py` 负向测试（`docs#664`、`docs#665`）。
- **状态端点不可用时的停下询问指引与拒绝提示**：当状态端点不可用时给出停下并询问用户的明确指引；补充 `hooks/guard_expensive_subagent.py` 的拒绝提示文本，提醒不要擅自回退到未授权模型（`docs#670`、`docs#671`）。
- **工具清理与并发调整**：移除已退役工具 `vela`；将 `jev` 默认并发下调至 `128`（`#8`）。

### `ask_first` 拦截边界说明（明确未将全部入口堵上）

> **明确说明**：`0.4.0` **未**将全部 `ask_first` 入口堵上。当前仅 `scripts/llm-call.py` 与 Claude Code 原生 `Agent` / `Task` `PreToolUse` hook（存在出错/超时/读不到会话记录时 fail-open 的缺口）具有程序拦截；其余入口仍依赖规范约束，详见 [pathtrove/agents-calling-philosophy#13](https://github.com/pathtrove/agents-calling-philosophy/issues/13)。

| 入口路径 | 可达 `ask_first` 模型 | `0.4.0` 拦截状态 | 现有机制与缺口 |
|---|---|---|---|
| `scripts/llm-call.py` | CPA 上全部 43 个 `ask_first` chat/auto 模型（`/chat/completions`、`/messages`）及外部 `--base-url` | **有程序拦** | 核查 `/tools-status/models`（或缓存；受控前缀/高价裸名不可达时 fail-closed），硬禁 `ag/*`、`cpa-ag`、`not_allowed`、`retired`；`--user-approval` 须显式点名目标模型（完整 ID、去前缀名、提取系列名或非泛称登记别名）。**缺口**：不能核验原话是否真实出现在人类会话记录中（agent 可自编原话），且不识别原话中的否定语义（如“不要用 astra”）。 |
| Claude Code 原生 `Agent` / `Task` 子代理 | Claude 原生 `ask_first`（`claude-opus-5-6`、`claude-sonnet-5-6`、`claude-fable-5-2`）及其他命中 `EXPENSIVE_FAMILIES`（`opus`/`fable`/`sonnet`/`astra`/`pro`/`carbon`/`neon`）的型号 | **有程序拦（仅限 Claude Code `PreToolUse` `Agent\|Task`）** | `hooks/guard_expensive_subagent.py` 读取会话记录中人类发言并判定显式点名/否定/提问确认。**缺口**：**(1) hook 自身出错、超时或读不到会话记录时均会放行（fail-open，`onFailure: "continue"`）**；(2) **`GENERIC_HIGH_COST_RE` 漏洞**：助手泛泛问“要不要改用付费/高价/ask_first 模型？”后用户答「可以」会放行任意高价家族；(3) 关联 `#10` 第 3 条（高价子代理被拒后拦省模型回退）；(4) 未覆盖 `EXPENSIVE_FAMILIES` 之外的 `grok`/`kimi`/`glm`/`argon`。 |
| `scripts/tool-call.py`（`jev`、`mineru`、`oxr`、`gemini`） | 当前无（`d3-ultra`、`mineru`、`oxr`、`gemini4-h`、`gemini4-neon`、`gemini4-carbon` 均为 `direct`） | **无程序拦** | 仅校验 `RETIRED_MESSAGES`（`vela`），无 `usage_policy` / `ask_first` 检查；若后续有工具模型改为 `ask_first` 将直接放行。 |
| `cpa-gemini` | 当前无（`gemini4-h` / `neon` / `carbon` 均为 `direct`） | **无程序拦** | `cpa_gemini/` 源码中无 `/tools-status`、`usage_policy`、`ask_first`、`not_allowed` 校验（仅 `tui.py` 有交互式工具确认界面）。 |
| `codex` / `codex exec` / `codex-api` | `gpt-6.3-astra`（各安装该宿主的机器） | **无程序拦** | 本仓库无 hook 或包装器拦截 `codex exec`。 |
| `agy` | `Gemini 4 Neon (XHigh)`（各安装该宿主的机器） | **无程序拦** | 本仓库无 hook 或包装器拦截 `agy`。 |
| `claude -p` / `claude-old` | `claude-opus-5-6`、`claude-sonnet-5-6`、`claude-fable-5-2`（各安装该宿主的机器；`claude-old` 列表为空） | **无程序拦** | 无头 CLI 绕过 Claude Code `PreToolUse` `Agent\|Task` hook。 |
| `dsh` | 当前仅列 `auto-free/deepseek-flash`（`direct`） | **无程序拦** | 无包装器拦截传入的未单列或 `ask_first` 模型。 |
| `grok` | `grok-4.5`（`ask_first`，当前状态 `unknown`） | **无程序拦** | 本仓库无 hook 或包装器拦截 `grok`。 |
| 直接 HTTP / `curl` / Python SDK / `/responses` | 全部 43 个 `ask_first` 模型（含仅支持 `/responses` 的 `fh/*`） | **无程序拦** | 不经过 `llm-call.py`，门禁仅在 `llm-call.py` 客户端侧，无客户端屏障阻止裸 HTTP/SDK 调用 `8317`。 |
| `agentbus` 的 `create_session` / `set_session_model` | 可带模型参数直接新建 `opus` 等高价会话，或将已有会话切换为高价模型 | **无程序拦** | 不经过 `llm-call.py` 或 Claude Code `PreToolUse` `Agent\|Task` hook。 |
| Claude Code Workflow 工具（`run_workflow` / Workflow 脚本派子代理） | 脚本中派子代理可指定高价模型 | **无程序拦** | 工具名不是 `Agent`/`Task`，现有 `PreToolUse` hook 管不到。 |

后续跟进路线（见 [#13](https://github.com/pathtrove/agents-calling-philosophy/issues/13)）：`0.4.1` 优先补齐命令行（CLI）入口拦截、本会话用户原话与 `comm` 单号核验、否定句拒绝与 `GENERIC_HIGH_COST_RE` 修复，后续版本再推进跨会话记录读取与核验。

### 升级与回滚说明

- 低于 `0.3.1` 的既有安装可直接升级至 `0.4.0`。
- 升级与回滚过程中请保留本地凭据目录（credentials），不要覆盖或删除。
- 如需回滚，目标版本为 `v0.3.1`。
