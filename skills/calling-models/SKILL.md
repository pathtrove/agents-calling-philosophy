---
name: calling-models
description: 想知道哪个模型、哪台机器上的哪个 agent 现在能不能用、怎么调，先用本技能（agents_ask / agents-query.py）查，不要 ssh 过去看。需要用模型、用户点名某个执行者（如「gemini」「luna」「astra」「cc」），或要批量或直接调 LLM API、调判定模型 jev 或其他网关工具（mineru、oxr、gemini）时使用。选哪类执行者（脚本、判定模型、API、harness）不在这里。
---

# 调用模型与网关工具

SKILL = 本文件所在目录（`scripts/`、`references/` 均相对此目录）。

## 范围

**agents**：想用哪个模型、哪个执行者，一查就知道现在能不能用、能做什么、不能做什么、怎么调。
- 管：查现在什么能用、能做什么、不能做什么、怎么调；批量调用的命令；拦没经你同意的高价调用（派子代理、命令行直接起的都算）；开长期会话时选哪个宿主、什么模型。
- 不管：模型和宿主的状态（CPA、harness 运维出，它只转述）；这件事该不该派出去（delegation-nudge）；会话在目标机器上怎么启动（agentbus）。

## 1. 先查实时状态与入口

- **想知道哪个模型、哪台机器上的哪个 agent 现在能不能用、怎么调，先问 `agents_ask`，不要 ssh 过去看。** 宿主未加载 MCP 或需结构化解析时，用 `python3 "$SKILL/scripts/agents-query.py" ask "说法"`、`resolve "说法" --json` 或 `show gateway`（亦支持 `--host <machine>`、MCP 参数 `host`，以及只传机器名如 `docker3`、`docker3 all`、`docker3 claude codex`）。
- 拿不准型号可按用途查（如 `ask "强模型 复核"`、`"看图"`、`"批量判定"`、`"解析 PDF"`、`"便宜写代码"`、`"现在哪些能用"`）；全部推荐均由实时 `models.data[].purposes` 与 `harnesses.harnesses[].models` 动态生成。用法见 [查询入口](references/agents-query.md)。
- 默认只展示当前机器的宿主 harness（可传 `--host` / MCP `host` 或在问句里带机器名，如 `71 上 claude`、`cascades 哪些能用`）；同时命中宿主与 API 时会分成 `【派 agent / 宿主】` 与 `【直接调 API / 模型】` 两块。
- 查不到时，去问 `agentbus_peers`（在不在某台机器上活着的会话）或文浩；不凭旧记忆猜地址、型号或是否免问。
- **使用与停止边界**：
  - 标注「须先问文浩 / `ask_first`」的型号或通道（以及宿主未单列的模型），须先征得用户同意或由用户点名；用户只说想要更强的模型，不算同意用要先问的模型（`llm-call.py` 调用须附 `--user-approval "<用户原话>"`，原话须包含该型号的型号名、系列名或登记别名；若用户是在回答提问后说“同意”，请把提问和回答一并传入）。
  - 标注「禁直调 API / `not_allowed`」的模型禁止直接调 API（含 `ag/*` 仅限原生 agy 客户端、`suige/*` 与 `fh/*` 仅限原生 Codex 客户端；`zzz/*` 保留为显式调用通道）。
  - 若所有免问通道都不可用，立即停下向用户说明并询问，勿擅自轮番空试或改用 `ask_first` 模型/高价子代理。
  - 命中 `retired` 已下线入口时：**先告诉用户它已下线、问要不要换成指定替代项（无替代项则如实告知），不要自己换。**

## 2. 两个客户端

- **判定工具（jev）**：`scripts/tool-call.py jev` 面向分类、筛选、打分等成批判定，按题输出概率、支持传图（`images`），输入为单字符串 `state` 与闭合题型（`noul`/`choice`/`score`）。
- **统一 API 入口**：直接调 LLM API 的批量任务统一走 `scripts/llm-call.py`（`references/llm-call.md` 明示例外除外），不另写平行封装或临时请求循环。
- `scripts/llm-call.py`：直接调 LLM API 的 JSONL 批量客户端，协议为 Chat 或 Messages，并发、重试、续跑，并在发请求前对照 `/tools-status/models` 校验下线、`not_allowed`、`ask_first` 与受控前缀/高价裸名（受控前缀在端点与缓存均不可达时 fail-closed 拦截）。用法见 `references/llm-call.md` 与 `--help`。
- `scripts/tool-call.py`：调 CPA 工具网关 `/tool/<name>` 的 JSONL 批量客户端，工具为 jev、mineru、oxr、gemini，另可只读查询（其中 `gemini` 通过子进程委派给 `cpa-gemini`）。用法见 `references/tools.md` 与 `--help`。
- 本插件是最底层入口目录与无状态/单轮/批量调用原语；跨机/跨 harness 活会话由 `agentbus` 承接，代码依赖单向。

```sh
python3 "$SKILL/scripts/llm-call.py" --in items.jsonl --out results.jsonl --api cpa --model <前缀/模型名>
python3 "$SKILL/scripts/tool-call.py" jev --in items.jsonl --out results.jsonl --model <模型 id>
```

## 3. 路由与凭据

- **默认 CPA 路由**：未设置 `AGENTS_LOCAL_ROOT` 时，标准 CPA `--api` 名称（`cpa`、`cpa-v1`、`cpa-8317`、`cpa-auto-free`、`cpa-*`、`auto`、`default`）自动解析到 `AGENTS_CPA_BASE_URL`（默认 `http://127.0.0.1:8317`）的 `/v1`（wire `cpa-v1`）；`tool` / `cpa-tool` 解析到 `/tool`（wire `cpa-tool`）；凭据变量名为 `OPENAI_LOCAL_8317_TOKEN`（`cpa-ag` 禁止直调）。
- **独立容灾缓存**：`GET <CPA_BASE>/tools-status/{models,harnesses}` 各自缓存于 `$AGENTS_CACHE_DIR/{models,harnesses}.json`（默认 `~/.cache/agents-calling-philosophy/`）；实时失败时回退对应缓存并标注时间，或报「查不到」，单侧故障不拖垮另一侧。
- **显式本地覆写（测试/特例）**：仅当设置非空 `AGENTS_LOCAL_ROOT` 时才严格读取 `<AGENTS_LOCAL_ROOT>/api-routes.tsv`（缺失、断链或格式无效直接报错，不回退）。
- **凭据文件**：`AGENTS_CREDENTIALS_FILE`；未设时为数据根（`AGENTS_DATA_ROOT` 等首个非空值）下 `private/credentials.env`；没有数据根时为 `~/.config/agents/credentials.env`（若仅旧位置插件目录下 `private/credentials.env` 存在则继续兼容）。凭据值绝不进 prompt、文档、回显或仓库。
- **冷热更新**：双接口数据与客户端脚本均为热生效；长会话中 `agents-mcp.py` 进程与 `SKILL.md` front matter 为冷生效，需重载插件或重开会话。

## 4. 指针

- 选哪类执行者（脚本、判定模型、API、harness）：research-foundation 插件的 `delegating` 技能。
- 在线会话之间的通信：agentbus。
- 通道、价格、授权、限流与网关说明：见 `pathtrove-docs/网关使用说明.md`（可用 `python3 "$SKILL/scripts/agents-query.py" show gateway` 看指针，并用 `pt_ask` 查询「网关使用说明」）。
