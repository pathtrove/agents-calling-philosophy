# llm-call.py：直接调 LLM API 的批量客户端

脚本：`scripts/llm-call.py`，只用标准库。参数、输入输出字段与默认值见 `--help`，这里不重复。

本文只写 `--help` 不说的行为、每条规则的理由，以及踩坑处。路由与凭据见 SKILL.md 第 3 节；本脚本与之不同的只有下面几条。

## 路由、政策门禁与凭据

- 默认情况下，`--api cpa` / `cpa-v1` / `cpa-8317` / `cpa-auto-free` / `cpa-*` / `auto` / `default` 均解析到 `AGENTS_CPA_BASE_URL`（默认 `http://127.0.0.1:8317/v1`，wire `cpa-v1`），凭据环境变量默认 `OPENAI_LOCAL_8317_TOKEN`；若显式设置 `AGENTS_LOCAL_ROOT`（或 `--local-dir`），则严格按其中的 `api-routes.tsv` 解析（用于离线测试覆写）。
- 不认 `env:`、`file:` 前缀。`credential_ref` 只当变量名处理（`tool-call.py` 才认前缀）。
- `--base-url` 不查路由表，要与 `--key-env` 一起用；`--key-env` 指向一个已设置的环境变量。
- 发请求前会对照实时或缓存的 `GET <CPA_BASE>/tools-status/models` 执行门禁（退出码 2）：
  - `ag/*` / `cpa-ag`（仅限原生 agy 客户端）、`suige/*` / `cpa-suige` 与 `fh/*` / `cpa-fh`（仅限原生 Codex 客户端），或 `usage_policy.use == "not_allowed"`：硬禁（附 `--user-approval` 也拒绝）。
  - 命中 `retired[]`：硬禁并报替代项（禁止静默替换）。
  - `usage_policy.use == "ask_first"`、未单列的受控前缀（`yf/*`、`wb/*`、`zzz/*`、`auto-interactive/*`、`auto-batch/*`）、或未写全通道/模型 ID 的高价裸名（`opus`、`sonnet`、`fable`、`astra`、`luna`、`sol` 等）：必须附 `--user-approval "<用户原话>"` 才放行，且原话须点名目标模型（型号名、系列名或登记别名，不含仅通道前缀或 `claude`/`gpt`/`gemini`/`flash` 等泛称）；若用户只答“同意”，请把点名型号的提问与回答一并传入。
  - 若实时 `/tools-status/models` 与本地缓存**均不可用**，对上述受控前缀、受控通道与高价裸名执行 **fail-closed** 拦截。
- 对 127.0.0.1、localhost、::1 的请求不走环境代理。

## 思考

- 默认开启。请求里既没有 `reasoning_effort`，也没有 `thinking` 时，脚本代设一个：chat 为 `reasoning_effort=high`，Messages 为 `thinking={"type":"enabled"}`。`--no-think` 不代设；显式给的开关照发。
- 理由：漏设开关时模型会悄悄少想，质量下降却不报错，所以默认开。
- 开关名跟协议走。路由不认的字段被丢弃，不报错：开关名写错或放错协议，模型就可能不思考，而且没有任何提示。所以脚本在两种情况下打印警告：Messages 上给了 `reasoning_effort` 而没给 `thinking`；要了思考却没有任何结果带思考内容。
- 不要用 `budget_tokens`。它是思考上限，和输出上限一样会截断答案。
- `--think-limit N` 按字符计，约 3 个字符一个 token。

## 输出与续跑

- 每个请求在 `--out` 文件里占一行 JSONL；写完立刻刷盘。`id` 必须唯一。
- 重跑同一 `--out` 时，跳过满足两个条件的条目：最后一条记录 `ok=true`，且指纹 `fp`（协议加完整请求体）与当前一致。失败的或改了参数的会重跑。
- 续跑只按请求指纹判定。改了系统提示词或模型参数，指纹就变了，旧结果不再算完成。
- `--dry-run` 只打印第一条请求体与计数，不发请求；改了 `--param` 后先跑一次确认字段落在了对的位置。

## 流式、超时与重试

- 默认流式：无字节超过 `--idle-timeout` 算卡死，会重发；`--think-limit` 可以在循环中当场打断。
- 等待超过 120 秒才来的超时（HTTP 408/504/524，或 `--no-stream` 时 `--timeout` 到点）不再重发：重发一次多半还是等满同一个上限。
- 思考失控（达到输出上限而答案为空，或超过 `--think-limit`）在同路由上默认重发 1 次（`--runaway-retries`）；这类失控多是偶然。
- 连续失败达到 `--stop-after-failures`（默认 10）就停止起新请求，退出码为 1；重跑同命令即续跑。

## 前缀缓存与粘性路由

- 稳定的内容（指令、量表、共享材料）放在 system 或 messages 开头，每条不同的放最后。
- 上游各自保存前缀缓存。脚本默认发 `X-Session-ID`，值为 `llm-call-` 加 system 提示词 sha256 前 16 位；同一批共享一个 id，让网关尽量落到同一上游。没有 system 且未给 `--session-id` 时不发。
- `--warmup N`（默认 3）：并发时先单独跑前 N 条，让前缀缓存建立起来，再放开并发。

## 观测与漂移

- 收尾时打印实际返回的 `model` 分布与 `finish_reason` 分布；路由悄悄换了模型或被截断都能看见。
- 通道限制与成本口径见 `pathtrove-docs/网关使用说明.md`（用 `pt_ask` 查询「网关使用说明」）。
