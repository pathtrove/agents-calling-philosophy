# agents-calling-philosophy

Portable **model calling** plugin with the `agents_ask` MCP tool and two JSONL clients for direct LLM APIs and gateway tools (jev, vela, mineru, oxr, gemini).

本机 inventory 与凭据**不进本仓库**。只装插件即可调用：路由表与目标解析默认始终以私有仓库 `DearCaat/agents-local` `origin/main` 为真源并缓存 5 分钟（300 秒，需该私库读取权限）；每台机器只需放好凭据（`~/.config/agents/credentials.env`，或数据根下 `private/credentials.env`）。仅当需要本机覆盖清单时再显式设置 `AGENTS_LOCAL_ROOT`，Claude Code / Codex / Grok 共用。

## 安装

本仓库同时是 Claude Code marketplace（`.claude-plugin/marketplace.json`）和 Codex marketplace（`.agents/plugins/marketplace.json`），市场名均为 `agents-calling-philosophy`。

### Claude Code

```bash
claude plugin marketplace add DearCaat/agents-calling-philosophy
claude plugin install agents@agents-calling-philosophy
```

安装后 `/reload-plugins` 或开新会话生效。

### Codex

```bash
codex plugin marketplace add DearCaat/agents-calling-philosophy --ref main
codex plugin add agents@agents-calling-philosophy
```

### Grok Build

```bash
grok plugin marketplace add DearCaat/agents-calling-philosophy
grok plugin install agents --trust
```

## 查询调用入口

调用插件工具 `agents_ask`，传入 `{"name":"gemini-4-neon"}`；也支持按用途查询（如 `强模型 复核`、`看图`、`批量判定`、`现在哪些能用`）。查询直接读取私有仓库 `DearCaat/agents-local` 的当前入口表。参见[用法与认证](skills/calling-models/references/agents-query.md)。

## 配置调用客户端的本机数据

只装插件时只需放凭据：`~/.config/agents/credentials.env`（`NAME=value`，权限 600）。旧版默认放在插件目录 `private/credentials.env` 的安装照旧可用，但插件目录随版本变，升级前把它移到 `~/.config/agents/`。

下面的数据目录用于**共享凭据与 Git 认证**（`private/credentials.env` 与可选 `.git/config` 的 `core.sshCommand`）；**不会**自动覆盖远端路由表或 `targets.json`。只有显式设置 `AGENTS_LOCAL_ROOT` 时，客户端和 `agents-query.py resolve` 才会改读本机覆盖清单。三家 harness **解析同一目录**：

```bash
export AGENTS_DATA_ROOT=$HOME/.agents/calling-data
mkdir -p "$AGENTS_DATA_ROOT/private"

# 凭据只写这一处（不要提交）：
#   $AGENTS_DATA_ROOT/private/credentials.env

# 可选：若确实需要本机覆盖路由/目标清单，显式设置 AGENTS_LOCAL_ROOT（缺失或不可用时直接报错，不回退云端）：
# mkdir -p "$AGENTS_DATA_ROOT/local"
# cp -R <插件目录>/skills/calling-models/references/local.example/. "$AGENTS_DATA_ROOT/local/"
# export AGENTS_LOCAL_ROOT=$AGENTS_DATA_ROOT/local
```

建议写入 shell 配置（`~/.bashrc` / 各 harness 启动环境），保证 CC / Codex / Grok 进程都能看到 `AGENTS_DATA_ROOT`（以及需要本机覆盖时的 `AGENTS_LOCAL_ROOT`）。

目录布局：

```text
$AGENTS_DATA_ROOT/
  private/
    credentials.env
  .git/config            # 可选：复用 core.sshCommand 访问 agents-local
  local/                 # 可选：仅当显式设置 AGENTS_LOCAL_ROOT 或传 resolve --source local 时读取
```

解析顺序（SKILL.md §3）：

1. **入口与路由真源**：默认始终取私有仓库 `DearCaat/agents-local` `origin/main`（先 SSH 后 https；`api-routes.tsv` 与 `resolve` 各自缓存 5 分钟 / 300 秒，stderr 写明来源/缓存，远端不可用时回退上一份可用缓存并标 `STALE cache`）。仅当显式设置非空 `AGENTS_LOCAL_ROOT` 时才严格读取该目录下的 `api-routes.tsv` / `targets.json`。
2. **数据根**（仅用于 `private/credentials.env`、`.git/config` 及 `resolve --source local` / `check-drift.py` 的本地目录定位）：`AGENTS_DATA_ROOT` -> `CLAUDE_PLUGIN_DATA` / `PLUGIN_DATA` / `GROK_PLUGIN_DATA`。
3. **凭据文件**：`AGENTS_CREDENTIALS_FILE` -> `<数据根>/private/credentials.env` -> `~/.config/agents/credentials.env`。

## 更新（只更新插件，不动本机数据）

发布新版本：bump `.claude-plugin/plugin.json` 与 `.codex-plugin/plugin.json` 的 `version` 并推 `main`。已安装用户：

```bash
# Claude Code
claude plugin marketplace update agents-calling-philosophy
claude plugin update agents@agents-calling-philosophy

# Codex
codex plugin marketplace upgrade agents-calling-philosophy
codex plugin add agents@agents-calling-philosophy
```

然后开新 session（或 Claude Code `/reload-plugins`）。  
`$AGENTS_DATA_ROOT` 在插件 cache 之外，**update / 重装插件不会覆盖** 本机清单与 credentials。

## 改动何时生效

### 长会话中的冷热更新边界

| 组件 | 生效方式 | 说明与刷新动作 |
| --- | --- | --- |
| 入口查询数据（`agents_ask` / `agents-query.py ask\|show`） | 热生效 | 每次调用实时拉取远端 `agents-local` `main` 分支，不缓存数据内容。 |
| 本地清单覆盖（`AGENTS_LOCAL_ROOT`） | 热生效 | 显式设置 `AGENTS_LOCAL_ROOT`（或 `resolve --source local`）时，直接读该目录文件（不再自动读取 `$AGENTS_DATA_ROOT/local/`）。 |
| 路由与目标远端缓存（`api-routes.json` / `targets.json`） | TTL 内沿用缓存 | 默认从云端 `origin/main` 拉取并缓存 5 分钟（`CACHE_TTL=300`）；`resolve` 可传 `--refresh` 立即绕过缓存，或删除 `$AGENTS_CACHE_DIR/{api-routes.json,targets.json}`（默认 `~/.cache/agents/`）后重跑。 |
| 客户端脚本（`scripts/*.py`） | 依安装方式而定 | 同目录直接改写脚本时，下次 `python3` 调用即加载最新代码；但插件按版本更新到新缓存目录时，已启动的长会话仍指向旧目录，需重载或重开会话。 |
| MCP 进程与配置（`agents-mcp.py`、`.mcp.json` / `.codex-mcp.json` / `mcp_config.json`） | 冷生效 | MCP server 在会话初始化时常驻启动，长会话内不会重启；配置变更或脚本更新需重载插件或重开会话（其内部 `tools/call` 子进程仍每次读最新远端入口表）。 |
| 技能正文与触发描述（`SKILL.md`、`references/*.md`） | 冷生效（按安全口径） | `SKILL.md` 的 `name`/`description` 在会话启动时注入上下文，且多版本缓存下技能路径已绑定旧版；更新后需在 Claude Code 运行 `/reload-plugins` 或在各宿主重开会话。 |
| Claude Code PreToolUse 门禁（`hooks/hooks.json`、`hooks/guard_expensive_subagent.py`） | 冷生效 | 需 `/reload-plugins` 或重开会话；装上后未点名/未同意派 `opus`/`fable`/`sonnet` 等高价原生子代理将被拦截，点名照常放行；`llm-call.py` 对 `ask_first` 模型默认 exit 2 拦截，需 `--user-approval "<用户原话>"`。 |

### 如何核对实际加载版本与路由缓存提交号

- **核对插件版本**：查看当前上下文读取到的 `SKILL.md` 所在插件根目录下的 manifest（`.claude-plugin/plugin.json`、`.codex-plugin/plugin.json` 或 `.antigravity-plugin/plugin.json`）中的 `version` 字段及插件缓存路径版本/提交目录。更新后在 Claude Code 中运行 `/reload-plugins` 或开新会话，在 Codex / 其他宿主中开新会话并核对工具列表里出现 `agents_ask`。若长会话无法直接读回内存中已注入的旧版 `description` 或常驻 MCP 版本，不要凭安装目录推断已生效，应显式说明未核实内存快照并开新会话从已知版本重新加载。
- **核对路由表提交号与缓存**：运行 `llm-call.py`、`tool-call.py` 或 `agents-query.py resolve` 时，**stderr** 会写明缓存命中或回退来源（例如 `route registry from cache ... (agents-local@<7位sha>, ...)`、`route registry from agents-local@<7位sha>` 或 `target registry from cache ...`；若走 `AGENTS_LOCAL_ROOT` 覆盖表则不输出远端提交号）。也可直接查看 `~/.cache/agents/api-routes.json` 与 `targets.json` 中的 `commit` 与 `fetched_at` 字段，或执行 `python3 <技能目录>/scripts/agents-query.py show routes` 从 stderr 核对远端最新提交。

## 仓库里有什么

- Skill: `skills/calling-models/`（`SKILL.md`，入口表的查法与两个客户端）
- Reference: `references/agents-query.md`、`references/llm-call.md`、`references/tools.md`
- Scripts: `scripts/`（`agents-query.py`、`llm-call.py`、`tool-call.py`、旧包装 `jev-call.py`、`tools/`）
- Hooks: `hooks/hooks.json`、`hooks/guard_expensive_subagent.py`
- Overlay template: `references/local.example/`（`api-routes.tsv`、`harnesses.md`、`entries.md`）

## 仓库里没有什么

- 无 `private/` 凭据
- 无填好的 `references/local/` inventory
