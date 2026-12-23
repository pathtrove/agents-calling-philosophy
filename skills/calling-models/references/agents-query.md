# 查询入口

调用插件工具 `agents_ask` 时传入 `{"name":"luna"}`，可选 `host` 参数（如 `{"name":"claude","host":"71"}`）。CLI 等价命令：

```sh
python3 "$SKILL/scripts/agents-query.py" ask "luna"
python3 "$SKILL/scripts/agents-query.py" ask "claude" --host 71
python3 "$SKILL/scripts/agents-query.py" ask "71 上 claude"
python3 "$SKILL/scripts/agents-query.py" resolve "auto-free/deepseek-flash" --json [--host HOST] [--timeout 5]
python3 "$SKILL/scripts/agents-query.py" show gateway
python3 "$SKILL/scripts/agents-query.py" show models
python3 "$SKILL/scripts/agents-query.py" show harnesses
```

## 数据源与容灾

- 默认请求 `AGENTS_CPA_BASE_URL`（默认 `http://127.0.0.1:8317`）上的两个实时接口：
  - `GET /tools-status/models`：CPA 模型/工具状态、`purposes`、`usage_policy`、`retired`
  - `GET /tools-status/harnesses`：各机器宿主状态、`host_aliases`、`freshness_seconds`、`login_status`、`models`、`launch`、`retired`
- 每次查询优先实时拉取；单侧失败时自动回退该侧独立磁盘缓存（`$AGENTS_CACHE_DIR/{models,harnesses}.json`，默认 `~/.cache/agents-calling-philosophy/`），并在输出开头标明「使用缓存于 `<时间>`」或「查不到」，不阻塞另一侧。
- 宿主状态在客户端强制校验 `freshness_seconds`：若 `now - generated_at > freshness_seconds`、`now - checked_at > freshness_seconds` 或 `status` 为 `ok`/`degraded` 而 `checked_at` 缺失，一律覆写为 `未知（已过期）`，不误报过期 `ok`。

## 匹配顺序与输出

1. **网关文档指针**：`show gateway` 或问「网关使用说明 / gateway.md」时，返回指向 `pathtrove-docs/网关使用说明.md` 的 2–3 行指针，提示用 `pt_ask` 查询「网关使用说明」。
2. **已下线检查（优先）**：同时检查 `models.retired` 与 `harnesses.retired`；命中即报「已下线」及替代项与备注，**不给调用命令**。
3. **精确 ID / 别名 / 宿主模型 / 家族匹配**：
   - 同时命中宿主与 API 时分成两块：`【派 agent / 宿主（<host>）】` 与 `【直接调 API / 模型（CPA 8317）】`（`opus`/`fable`/`sonnet`/`haiku` 先列原生宿主子代理，再列 CPA 接口）。
   - 一个别名命中多个型号（如 `astra`）时全部列出，附各自状态、`use` 与备注，不替用户挑选。
   - 宿主 `models` 列表未单列的模型默认按 `ask_first`（用前先问文浩）处理。
4. **用途路由**：支持 `strong_review`、`vision`、`judge`、`pdf_parse`、`coding_cheap`、`overview`（如「强模型 复核」「看图」「批量判定」「解析 PDF」「便宜写代码」「现在哪些能用」），100% 由 `models.data[].purposes` 与 `harnesses.harnesses[].models` 动态聚合；分成「不用先问」与「须先问文浩」，并在 `vision` 查询时提示备注标明「看不到图」的模型。
5. **模糊候选**：无匹配时返回 Top-5 相近候选（CLI 退出码 1）；双侧接口与缓存全部不可达时退出码 2。

## 机器识别

默认按 `AGENTS_HOST` → `/etc/hostname` / `socket.gethostname()` → 系统/容器特征（macOS / WSL / 用户 `HOME` 目录名）识别当前机器，并按 `host_aliases`（如 `cascades` ↔ `71`、`wenhao-wsl` ↔ `wsl`）归一化。也可通过 `--host`、MCP `host` 参数或问句中的机器名显式指定。
