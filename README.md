# agents-calling-philosophy

Portable **model calling** plugin: ask `agents_ask` first (before SSHing) to check which model or machine agent is currently usable and how to invoke it, with two JSONL clients for direct LLM APIs and gateway tools (jev, mineru, oxr, gemini).

本插件**不维护本地清单副本，也不再依赖私有仓库同步**。状态与路由统一实时读取本机 CPA 8317 双接口（可用 `AGENTS_CPA_BASE_URL` 覆盖，默认 `http://127.0.0.1:8317`）：

- `GET <CPA_BASE>/tools-status/models`：模型/工具健康状态、用途标签（`purposes`）、使用政策（`usage_policy`）、下线清单（`retired`）
- `GET <CPA_BASE>/tools-status/harnesses`：各机器宿主 harness 状态、登录态、可用模型列表、启动命令与 freshness 窗口

两个端点**独立容灾缓存**至 `$AGENTS_CACHE_DIR/{models,harnesses}.json`（默认 `~/.cache/agents-calling-philosophy/`）；单侧超时或返回异常时，该侧回退缓存（带时间戳）或提示「查不到」，**不阻塞另一侧**。

网关政策与模型通道口径已迁至 `pathtrove-docs/网关使用说明.md`（经 `pt_ask` 查询「网关使用说明」）。

## 范围

**agents**：想用哪个模型、哪个执行者，一查就知道现在能不能用、能做什么、不能做什么、怎么调。
- 管：查现在什么能用、能做什么、不能做什么、怎么调；批量调用的命令；拦没经你同意的高价调用（派子代理、命令行直接起的都算）；开长期会话时选哪个宿主、什么模型。
- 不管：模型和宿主的状态（CPA、harness 运维出，它只转述）；这件事该不该派出去（delegation-nudge）；会话在目标机器上怎么启动（agentbus）。

## 安装

本仓库同时是 Claude Code marketplace（`.claude-plugin/marketplace.json`）和 Codex marketplace（`.agents/plugins/marketplace.json`），市场名均为 `agents-calling-philosophy`。

### Claude Code

```bash
claude plugin marketplace add pathtrove/agents-calling-philosophy
claude plugin install agents@agents-calling-philosophy
```

安装后 `/reload-plugins` 或开新会话生效。

### Codex

```bash
codex plugin marketplace add pathtrove/agents-calling-philosophy --ref main
codex plugin add agents@agents-calling-philosophy
```

### Grok Build

```bash
grok plugin marketplace add pathtrove/agents-calling-philosophy
grok plugin install agents --trust
```

## 查询调用入口

调用插件工具 `agents_ask`，传入 `{"name":"luna"}` 或 `{"name":"claude","host":"71"}`；也支持按用途查询（如 `强模型 复核`、`看图`、`批量判定`、`解析 PDF`、`便宜写代码`、`现在哪些能用`）以及 `show gateway` 指针查询。

- 默认自动识别当前机器并仅展示当前机器的宿主 harness（也支持 `AGENTS_HOST`、MCP 参数 `host`、CLI `--host` 或自然语言如 `71 上 claude`、`cascades 哪些能用`、`docker3 codex`、`macmini agy`）。
- 命中 `models.retired` 或 `harnesses.retired` 时直接报「已下线」及替代项，禁止静默替换。
- 同时命中宿主与 API 时，分成 `【派 agent / 宿主（<host>）】` 与 `【直接调 API / 模型（CPA 8317）】` 两块返回。
- 宿主状态在客户端强制校验 `freshness_seconds`（`generated_at` 或 `checked_at` 过期/缺失一律覆写为 `未知（已过期）`）。

参见[用法说明](skills/calling-models/references/agents-query.md)。

## 凭据与环境变量

每台机器只需放好 bearer 凭据（模板见 `skills/calling-models/references/credentials.env.example`，权限 600，不要提交）：

```text
~/.config/agents/credentials.env
# 或：
$AGENTS_DATA_ROOT/private/credentials.env
```

常用环境变量：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `AGENTS_CPA_BASE_URL` | `http://127.0.0.1:8317` | CPA 统一网关基址（双状态接口与默认 `/v1`、`/tool` 路由均从此派生） |
| `OPENAI_LOCAL_8317_TOKEN` | 从凭据文件读取 | CPA bearer token（仅在回显中脱敏，绝不打印） |
| `AGENTS_HOST` | 自动识别 | 覆盖当前机器名（按 `host_aliases` 归一化） |
| `AGENTS_CACHE_DIR` | `~/.cache/agents-calling-philosophy` | `{models,harnesses}.json` 独立容灾缓存目录 |
| `AGENTS_CREDENTIALS_FILE` | 自动解析 | 显式指定凭据文件路径 |
| `AGENTS_LOCAL_ROOT` | 未设置 | 仅用于离线测试/特殊覆写：显式指向含 `api-routes.tsv` 的目录（严格校验，不回退） |

## 改动何时生效

| 改动类型 | 生效方式 | 说明 |
|---|---|---|
| `/tools-status/{models,harnesses}` 数据变化 | 热生效 | 每次查询先请求实时接口，仅在实时失败时回退独立缓存。 |
| `llm-call.py` / `tool-call.py` / `agents-query.py` 脚本 | 热生效 | 每次子进程调用即加载最新文件。 |
| `agents-mcp.py` MCP 进程与 `SKILL.md` 元数据 | 冷生效 | 长会话需重载插件或重开会话。 |
| `hooks/guard_expensive_subagent.py` | 热生效 | 每次 Claude Code `PreToolUse` 调用重新执行。 |

## 发版与上架

- 本仓库自带的市场索引文件（`.claude-plugin/marketplace.json` 与 `.agents/plugins/marketplace.json`）保留给外部用户按上文「安装」方式直接安装。
- 在集中式插件市场（`pathtrove-plugins`）管理的环境中，版本按 40 位提交 SHA 统一钉选：**合入本仓 `main` 分支不再自动上架，更新集中式插件市场清单中的对应钉版条目才算正式上架**。

## 文档结构

- Skill: `skills/calling-models/SKILL.md`
- Query reference: `skills/calling-models/references/agents-query.md`
- LLM client reference: `skills/calling-models/references/llm-call.md`
- Tool gateway reference: `skills/calling-models/references/tools.md`
- Credentials template: `skills/calling-models/references/credentials.env.example`
