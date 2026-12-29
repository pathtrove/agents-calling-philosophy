# Changelog

## v0.4.10 (2026-12-29)

### 变更
- `agents-query` / `agents_ask`：查询结果不再截短备注（展示完整说明），并将网页 Gemini 解析归类为工具（#30）。
- `tool-call.py jev`：放开本地对对象 `state` 与 `span` 题型的拦截，透传 `roles`/`assets`/`videos`/`pdfs`/`documents` 等扩展顶层字段，并保留后端返回的 `spans`/`thresholds` 等扩展字段（#31）。
- `routes.py`：当 `PLUGIN_DATA` / `AGENTS_DATA_ROOT` 非空但 `<data_root>/private/credentials.env` 缺失、且 `~/.config/agents/credentials.env` 存在时回退后者（#31）。
- 文档：更新 `references/tools.md` 与 `vela` 退役提示以区分 `d3-ultra` 与 `mobius-1`（#31）。

### 升级与回滚
- 可直接从 `0.4.9` 升级至 `0.4.10`（升级或回滚时请保留本地凭据目录 `credentials`）；回滚目标版本为 `v0.4.9`。

## v0.4.9 (2026-12-29)

### 主要变更

- **拦截 `model-verify` 启动的模型（`guard_cli_command.py`）**：`model-verify local-fp` 和 `model-verify probe --gateway-url` 会自己启动 codex，以前不问就放行。现在要测哪些模型，就按直接用 codex 调这些模型来判；不带路径或改了文件名的也认得。
- **放宽审批核验时限（`_approval_guard.py`、`guard_cli_command.py`、`hooks.json`、`hooks/hooks.json`）**：单次核验从 `8s` 调整为 `15s`，一条命令的总预算从 `16s` 调整为 `34s`，hook 超时从 `20s` 调整为 `40s`。跨洋链路慢时，已同意的调用不再因超时被拦。核不出来仍然拦下。

### 升级说明

- 可直接从 `0.4.8` 升级至 `0.4.9`（升级或回滚时请保留本地凭据目录 `credentials`）；回滚目标版本为 `v0.4.8`。

## v0.4.8 (2026-12-26)

### 主要变更

- **审批核验委托至 `comm` 插件（`_approval_guard.py`、`guard_expensive_subagent.py`、`guard_cli_command.py`）**：
  - 移除本地重复的转录解析、`jev` HTTP 判定、会话总线 SQLite 查询与签名校验实现，改为 fail-closed 委托调用 `comm` 插件的 `verify_approval.py consent`（自动按同级目录、`installed_plugins.json`、缓存版本及插件目录顺序发现），显著精简 `_approval_guard.py`。
  - 独立原话（无会话记录）仅在 `comm` 不可用时保留单句离线兜底（`同意用 <model>`）；`has_recent_expensive_denial` 跳过 `isSidechain` 记录、收紧普通 `tool_result` 的零子进程 fast-path，在切片时保留原文件名与 `sessionId` 并核对 `approved_at` 是否晚于拦截时间。
  - hook 调用方与 `llm-call.py` 向 `consent` 传入 `purpose`、`machine`、`aliases` 与 `conversation_id` 上下文。
- **Hook 超时与多模型预算（`hooks.json`、`hooks/hooks.json`、`guard_cli_command.py`）**：
  - 将 `PreToolUse` hook 超时从 `15s` 调整为 `20s`，并在 `guard_cli_command.py` 多模型核验循环中维护 `16s` 总预算，剩余时间不足 `2s` 时按 `hook_timeout` fail-closed 拦截。
- **独立原话核验与审计标记（`_approval_guard.py`、`llm-call.py`）**：
  - 独立 `--user-approval` 原话校验改为读取 `comm` `consent` 返回的 `quote_reads_as`（`yes`/`no`/`unsure`）；`llm-call.py` 在 stderr 标注未核对会话记录，审计日志中对 `quote*` 来源写入 `unverified_quote: true`。

### 升级说明

- **前置依赖**：审批核验要求安装支持 `consent` 子命令的 `comm >= 0.5.54`；若 `comm` 缺失或版本过旧，受控高价模型调用将 fail-closed 拦截并提示升级。
- 可直接从 `0.4.7` 升级至 `0.4.8`（升级或回滚时请保留本地凭据目录 `credentials`）；回滚目标版本为 `v0.4.7`。

## v0.4.7 (2026-12-26)

### 主要变更

- **审批守卫 `comm` 配对与自动通知过滤加固（`_approval_guard.py`）**：
  - `comm` 卡片索引键改由工具返回 URL 字段严格解析并归一化为 `owner/repo#N`，不再接受裸 `#N` 或从正文/任意文本抓取引用，并忽略失败、未发送与 `dry_run` 结果。
  - 在 `comm-hub` 入站校验与信封解析中识别并过滤自动通知（包括信封类型/提示字段与消息首行标记），并仅在回复正文区间匹配审批/驳回按钮文案。
  - 移除 AGY 转录中无 ID `comm` 调用的跨轮 FIFO 移位配对，改为按调用 ID 精确配对；同一轮存在多条无 ID 调用或失败结果时不再错位关联。
- **职责范围与 `jev` 描述澄清（`SKILL.md`、`README.md`、`references/tools.md`）**：
  - 统一补充「范围」描述为「能做什么、不能做什么、怎么调」，并更新对应守卫测试断言。
  - 将 `jev` 文档表述改为客观的能力与输入说明（单字符串 `state`、闭合题型 `noul`/`choice`/`score`、支持 `images`）。
- **发版与上架说明（`README.md`）**：
  - 补充集中式插件市场按 40 位提交 SHA 钉版上架的说明，明确合入 `main` 与正式上架的区别。

### 升级说明

- 可直接从 `0.4.6` 升级至 `0.4.7`；本次变更收紧了审批守卫的 `comm` 配对与自动通知过滤，不影响既有凭据目录。升级或回滚时请保留本地凭据目录（credentials）。回滚目标版本为 `v0.4.6`。

## v0.4.6 (2026-12-25)

### 主要变更

- **直调命令可复制示例（`agents-query.py`）**：
  - 在用途查询与模型命中结果中为直调 `jev` 与 `llm-call` 各附加最多一条去重、改改就跑的单行 JSONL 示例（含 stdin 管道命令与关键输出字段说明），自动排除 `ask_first`、`not_allowed`、`retired` 与 `down` 模型；优先选择 `ok` 条目，`messages`-only 模型自动补 `--protocol messages`。
  - 将宿主块中「未单列模型默认须先问文浩」与启动命令核验状态折叠到既有行，保持输出紧凑。
- **查询解析与跨机入口回退修复（`agents-query.py`）**：
  - 支持识别主机名后的中文「的」连接词（如 `<host> 的 <model>`）、尾部档位后缀（`-low`/`-medium`/`-high`/`-xhigh`/`-max`）剥离、`claude-` 厂商前缀简称与点号/连字符版本分词精确匹配（避免跨版本误命中），并复用至 `default_model` 与带通道前缀匹配。
  - 宿主启动命令缺失「跨机：」说明且 `launch.remote_entry.prefix` 存在时，自动补充渲染 跨机：`<prefix>`。
- **职责范围说明（`SKILL.md`、`README.md`）**：
  - 新增「范围」一节，明确 `agents` 的职责边界（负责查状态/怎么调、批量调用命令、高价调用拦截与会话宿主/模型选择；不负责状态生产、派发判断与目标机启动）。

### 升级说明

- 可直接从 `0.4.5` 升级至 `0.4.6`；本次变更不涉及审批核验（`jev`）判法与阈值。升级或回滚时请保留本地凭据目录（credentials）。回滚目标版本为 `v0.4.5`。

## v0.4.5 (2026-12-24)

### 主要变更

- **审批判定完整上下文传递（`_approval_guard.py`、`llm-call.py`）**：
  - 移除 `_build_turns_from_events` 中基于字面模型名匹配的首次提及截断与预算裁剪后二次字面预筛，在 24 小时窗口、截断至最后一条已核验人类发言、连续助手发言折叠与 `MAX_JEV_STATE_CHARS = 24000` 预算内，把完整对话上下文直接交给 `jev` 语义判定；单条最后人类发言超限仍按 `state_exceeds_limit` 拒绝。
  - 移除 `llm-call.py --user-approval` 调用路径上的字面模型名预筛，避免包含错字、简称或口头叫法的合法授权在进入语义判定前被误拦。
  - 非高价/免问命令仍保持外层跳过，不触发额外 `jev` 请求。
- **`jev-call.py` 库接口兼容修复（`#19`）**：
  - `resolve_route("jev")` 在路由表中不存在字面 `jev` 行时，自动回退查找 `tool` 路由并在 `base` 末尾补齐 `/jev`（避免双斜杠），使 `base + "/systemone"` 指向 `/tool/jev/systemone`；若自定义路由表含显式 `jev` 行则优先使用原值。

### 升级说明

- 可直接从 `0.4.4` 升级至 `0.4.5`；升级或回滚时请保留本地凭据目录（credentials）。回滚目标版本为 `v0.4.4`。

## v0.4.4 (2026-12-23)

### 主要变更

- **退役前缀防误劫持与 `not_allowed` 替代宿主指引（`llm-call.py`）**：
  - 修复 `_match_status_entry` 对 `retired` 条目的匹配逻辑：传入 `allow_suffix=False`，仅精确匹配完整 `id` 或显式 `aliases`，避免带前缀的下线条目后缀误劫持活跃裸名模型。
  - 当命中 `usage_policy.use == "not_allowed"` 或受限前缀（`ag/` / `cpa-ag`）时，复用 `agents-query.py` 动态检索在役原生客户端宿主（含别名展开与 `ag/` 渠道回退），在硬拦（exit 2，即使带批准参数也拒绝）提示中直接给出本机或跨机 `<host>/<client>` 与 `launch.command`；端点不可达时优雅降级不报错。
- **自有账号窗口额度展示（`agents-query.py`）**：
  - `_format_harness_quota_lines` 与 `_resolve_single_harness_quota` 支持仅有 `quota.windows`（无 `label` / `channel`）的宿主额度渲染：窗名映射为中文（`5h` → `5 小时`、`7d` → `7 天`、`1d` → `1 天`、`session` → `当前窗口`），格式清晰展示剩余百分比/金额、重置时间及共享关系（`shared_with` / `account_group`，过滤含 `@` 字段避免泄露邮箱）。
- **跨机宿主名查询与收紧模糊候选阈值（`agents-query.py`）**：
  - 当本机无对应宿主而其他机器存在在役同名（或别名）宿主时，不再返回「未匹配」，直接输出 `<cur_host> 上没有 <harness>；<host1>、<host2> 有` 并紧接完整宿主块（状态、权限、额度、启动命令）。
  - 为 `_fuzzy_suggestions` 增加最低相似度阈值（`0.50`）与子串加权最小长度限制（`>= 3`），避免无关查询推荐出不相干候选。
- **自然语言整机查询（`agents-query.py`）**：
  - 扩展 `extract_host_from_query`、`_prepare_host_and_query` 与 `_is_host_only_filler`：识别「`<host>` 上能用什么」「`<host>` 有什么」「`<host>` 里能跑什么」「what can run on `<host>`?」等口语化整机提问（含同时传入 `--host <host>` 的重复前缀场景），按只问该机器处理并列出宿主状态、额度与启动命令。
- **复核 `by_use` 性能行渲染（`agents-query.py`）**：
  - 保留最小样本量阈值（`_PERF_MIN_SAMPLES = 20`）回退 `summary` 的既有契约；在命中独立场景桶时明确附加 `会话` / `批量` 标记，在回退总 `summary` 且存在少样本 `session` / `batch` 数据时附加对应样本计数，仅 `other` 有数据时保持简洁 `各种用法混在一起` 说明。

### 升级说明

- 可直接从 `0.4.3` 升级至 `0.4.4`；升级或回滚时请保留本地凭据目录（credentials）。回滚目标版本为 `v0.4.3`。

## v0.4.3 (2026-12-23)

### 主要变更

- **无本地对应宿主时的跨机宿主可发现性（`agents-query.py`）**：
  - 执行 `agents-query.py ask` 查询模型或别名（如 `astra`、`gpt-6.3-astra`、`gpt-6-luna` 或带通道前缀的 `<channel>/<model>`）时，若本机没有任何在役对应宿主（缺少该客户端，或本机对应宿主已不可用），自动增显`【其他机器可用宿主（本机无对应客户端）】`区块（显式指定机器时显示该机器名，存在本地不可用宿主时标注`无在役对应客户端`），置顶于直调 API 列表之前。
  - 跨机区块按可用性与机器/宿主排序，复用标准宿主渲染块展示 `<host>/<harness>`、状态、对应模型权限（`不用先问` / `须先问`）、实测行、共享额度与完整 `launch` 启动命令，并排除 `down` 或未安装宿主。
  - 支持带通道前缀查询（如 `<channel>/<model>`）在宿主侧按精确/通道匹配优先、裸模型名兜底匹配；本机已有在役对应宿主时按相同规则识别，且仅在精确/通道匹配时注入本机宿主区块，避免无关联通道误污染或误报本机无客户端。
  - 保留`【直接调 API / 模型（CPA 8317）】`中的 `not_allowed` 提示，确保调用方同时看到跨机客户端入口与直调禁用说明。
- **原生客户端策略隔离回归锁死（`guard_cli_command.py` / `llm-call.py`）**：
  - 补齐回归单测锁死契约：当 `/tools-status/models` 将相关直调 API 模型（含通道前缀与裸名）标为 `use: not_allowed` 时，`llm-call.py` 直接调 API 仍被硬拦（即使带批准参数也拒绝），而原生 `codex` 调用严格按宿主条目与 `ask_first` 策略判定（`direct` 放行、`ask_first` 无批准拦/有批准放行），不会被 `/tools-status/models` 的 `not_allowed` 误拦死。

### 升级说明

- 可直接从 `0.4.2` 升级至 `0.4.3`；升级或回滚时请保留本地凭据目录（credentials）。回滚目标版本为 `v0.4.2`。

## v0.4.2 (2026-12-23)

### 主要变更

- **性能与额度展示对齐（`agents-query.py`）**：
  - 接入批量 `/tools-status/performance?window=24h`（服务端返回 HTTP 400 或不可用时静默降级，不报错）；对齐实测行字段顺序（上限、成功率、首字、速度、缓存、单价、样本与共享额度），去掉同一行重复的 `(24h)` 标记；未知状态文案与 `channel_quotas` 共享额度联动。
  - **两层性能索引（精确 ID 优先）**：拆分精确 ID 索引与别名索引，防止带前缀条目的别名/后缀覆盖精确 ID 项（如裸名或路由池条目）。
  - **宿主模型按通道查实测与上限**：当宿主 `quota` 指明 `channel` 或按模型映射 `channels_by_model`/`by_model`/`models` 时，优先查 `<channel>/<model>` 的实测行（禁用别名盲回退），并从 `/tools-status/models` 精确 ID 条目合并缺失的 `context_tokens`、`max_output_tokens`、`limits_note`。
  - **支持宿主 `quota.label`**：当 `quota` 带有非空 `label` 且存在 `windows` 或未指定 `channel` 时，直接显示 `额度：<label>`，有窗口数值时附带剩余额度、百分比与重置时间。
- **已下线匹配收敛与默认路由清理**：
  - `_match_retired` 仅在精确命中完整 `id` 或显式 `aliases` 时短路拦截，防止带前缀下线条目（`<prefix>/<name>`）以裸后缀劫持仍在役的同名宿主或模型查询。
  - 移除已退役渠道的默认路由并收紧策略文档与拦截规则。
- **调用体验改进（`llm-call.py` / `routes.py`）**：
  - 补充 `llm-call.py` 请求 `User-Agent` 标识，以及 `gemini4` 系列返回 400 时的排查提示。

### 升级说明

- 可直接从 `0.4.1` 升级至 `0.4.2`；升级或回滚时请保留本地凭据目录（credentials）。回滚目标版本为 `v0.4.1`。

## v0.4.1 (2026-12-23)

### 主要变更

- **CLI / MCP 入口拦截与严格溯源审批（Commit 1 & 3，`docs#665`、`docs#678`、`#10`、`#13`）**：
  - 覆盖 Claude Code `Bash` 与远端桥接 MCP `bash`、以及 AGY `run_command` / `call_mcp_tool`（远端桥接 `bash`）。
  - 严格结构化人类溯源校验：仅认可 `origin.kind == "human"`、`queued_command` 与 `AskUserQuestion`（含选项）；剥离 `<pasted_content>` 粘贴块；AGY 侧要求 `USER_INPUT` + `USER_EXPLICIT` 且核对 `history.jsonl`；本会话中枢入站飞书回复经 `comm-hub` `node.db` 核验。
  - **由 `jev` 判定“是否明确同意”**：移除关键词/否定/拆句规则，按定稿 `judge_ref.py` 接入独立函数 `judge_approval_with_jev(turns, target_model, ...)`——固定使用 `d3-ultra`（四问提示语与 `0.6` 阈值针对该模型校准；若 `d3-ultra` 返回 400/404/502/超时/缺凭据/响应异常则一律按 `jev` 不通走兜底），直接以结构化 JSON 列表（`说话人`/`内容`）一次请求 `POST <CPA_BASE>/tool/jev/systemone` 同时问 `d`/`a`/`y`/`r` 四题（阈值 `0.6`，判定 `(d >= 0.6 or (a >= 0.6 and y >= 0.6)) and r < 0.6`；任一问项缺失或非数值均按 `jev` 不通走兜底）。窗口取 24h 内第一次提及目标模型的事件起至最后一条已核验人类发言（首条为用户发言时连带紧邻前一条助手发言；每次用户回复前的连续助手发言仅保留最后一段且完整不截断；总长上限 `MAX_JEV_STATE_CHARS = 24000`，对应 `jev` 32k token 窗口，超长从最早 turn 逐条丢弃）。整句精确匹配「同意用 `<模型名>`」无论 `jev` 通不通均无条件放行；`jev` 不通时另放行整句「用 `<模型名>`」，其余拒绝并提示。`llm-call.py --user-approval` 与 hook 共用同一判定与兜底；拒绝文案不再写死具体免问模型，统一引导先查 `agents_ask`。
  - **跨机编码脚本传输、变量展开、`xargs` 拆包与零联网快路径**：覆盖 `$(base64 -w0 /tmp/f.sh)` / 反引号 / `$(cat /tmp/f.sh)` / `$(</tmp/f.sh)` / `base64 -w 0 ... | tr -d '\n'` / `printf '%s' "$B" | base64 -d | sh` / `tar czf - | base64` / `gzip -c | base64` / `scp|rsync|wsl-cp` + `ssh` / `ssh 'cat > run.sh && bash run.sh'`（含 stdin heredoc 及 `base64 -d > run.sh && bash run.sh`）；展开同命令简单变量赋值与 `for` 循环；命令行上算不出来的变量模型名（含 `xargs -I{}` 占位符）直接拒绝；`xargs` 拆出目标命令继续核验；静态解析阶段零联网（未发现实际 CLI/模型调用前不查 `/tools-status`）；修复写文档 heredoc 内反引号、`command -v`/`type`/`which`/`whereis`/`hash`、带前置选项的管理子命令及 `bash -n` 语法检查等误拦；脱敏审计日志统一调用共享 `detect_local_host()` 归一化主机名（不记录原始命令或密钥）。
  - 落实 `#10` 第 3 条（拒绝高价子代理后，省略 `model` 回退默认高价模型仍被拦；普通 `haiku` 派发与普通命令不调 `jev`）。
- **缺失网关凭据提示、`--out /dev/stdout` 管道修复与展示微调（Commit 2，`docs#675`、`#14`、`docs#617`、`docs#665`）**：
  - `routes.py` 新增 `has_gateway_credentials`（不返回、不打印密钥值）；`llm-call.py` 与 `tool-call.py` 在缺失网关凭据或凭据文件不可读时直接给出中文提示「这台机器没有网关凭据，模型和 jev 都调不了，请告诉用户。」；`agents_ask` / `agents-query.py ask` 在正常回答首行前置该提示（双端都连不上时保持 `BOTH_DOWN_STOP_MSG` 在首句，提示附在末尾）。
  - 修复 `llm-call.py --out /dev/stdout`（或任意非普通文件）在 `load_done()` 中阻塞挂起的问题（`#14`），普通文件断点续跑保持不变。
  - 4 项展示微调：`BOTH_DOWN_STOP_MSG` 改为「经网关的模型多半也调不通」；`resolve` 在仅 `/tools-status/models` 不可用且无缓存时于 `stderr` 输出 `MODELS_DOWN_STOP_MSG`（保持 `--json` stdout 严格合法 JSON）；总览不可用/降级恢复时间显示为 `(预计恢复 <timestamp>)`；`show harnesses` 在 `stderr` 说明其输出为未经客户端新鲜度与故障规则判定的原始 API JSON（保持 `stdout` 严格合法 JSON）。

- **收口加固（Commit 4，`docs#678`）**：
  - 补齐 `setsid` 包装器、`<` 输入文件重定向与 `<<<` here-string 送脚本、`(...)` 子 shell 括号 / `{ ...; }` 花括号与 `if`/`then`/`elif`/`else`/`fi`/`while`/`until`/`do`/`done`/`!` 关键字剥离、`python3 - <<'EOF'`（及 stdin）内 `subprocess.run` 检查，并将递归层数上限 `MAX_DEPTH` 由 `4` 上调至 `12`；
  - 状态表可达时未登记模型一律按 `ask_first` 拦截；状态表不可达时放行已知免问模型（`haiku`/`claude-haiku-*`、`luna`/`gpt-6-luna`/`boyue/gpt-6-luna`、`gemini-helium*`/`ag/gemini-helium*`、`deepseek-flash`/`wb|yf|auto-free|pj-lab/deepseek-flash`），其余未知或高价模型拦截；
  - 中枢 `node.db` `incoming2` 核验新增 `to_key` 精确会话号匹配（覆盖 Claude Code 主会话、子代理所属主会话、AGY 当前会话），不按 `origin.kind == "peer"` 误拒正常中枢消息；
  - 修复经 `wsl-shell` 传递并由 `$(cat /tmp/m.json)` 作为普通参数传给 `python3` 时，内含字面反引号的 JSON 数据被误当命令解析的误拦（保持命令位置 `$(cat f.sh)` 仍拦截）；
  - 审计日志 `ask-first-approvals.jsonl` 在 `jev` 判通过时写入 `jev_model`（`d3-ultra`）与 `jev_scores`（`d`/`a`/`y`/`r`）；
  - 单测全部接入本地离线 mock（含 `/tool/jev/systemone` 与 `/tools-status/*`），在无网关凭据隔离环境下全量通过。

- **真实命令审计收口修复（Commit 5，`docs#678`）**：
  - 补齐直接路径执行脚本拦截（`/dir/a.sh`、`sub/a.sh`、`$P/sub/a.sh`、`setsid`/`nohup` 无后缀脚本及 Python shebang），单文件精准读取放开 `/data`、`/shared` 限制并加 `300 KB` 上限、`512` 字节 `\x00` 二进制跳过与 `0.5s` 读超时保护（`os.walk` 目录扫描仍跳过 `/data`、`/shared`）；
  - 对照真实 `--help` 补齐 `claude`、`codex`、`grok`、`agy` 只读/管理子命令，消除默认高价模型主机上的误拦；
  - 补齐 `codex exec --profile` / `-p` / `-p<name>` / `-c profile=...`（兼容 `<codex_home>/<profile>.config.toml` 与 `<codex_home>/config.toml` 的 `[profiles.<name>]`，远端/不可读/缺字段/越界一律 `ask_first`），并将 `codex fork` 与 `codex cloud exec`（及未知 `cloud` 子命令）纳入拦截检查；
  - 宿主模型表未列到时继续查询 `/tools-status/models`（精确 `id` 与非受控前缀别名），修复 `codex exec -m deepseek-flash` / `-m auto-free/deepseek-flash` 误拦，同时保持未登记及受控前缀模型拦截；
  - 修复 `test_guard_v041.py` 中依赖运行宿主机名的用例，确保跨机器无凭据离线通过。

- **位置参数代换与 `codex` 通道前缀归一化（Commit 6，`docs#678`）**：
  - 本地脚本调用（`bash`/`sh`/`zsh`/`dash`、`source`/`.`、直接路径执行）收集位置参数构造子 `svars`（清除外层数字键避免误继承），支持 `$1`..`$9`、`${1}`/`${10}`、`${1:-default}`/`${1-default}`（及已定义命名变量的 `${VAR:-default}`/`${VAR-default}`），并在 `_VAR_REF_RE` 中移出 `$[0-9@*]` 与非命名 `${...}` 使缺失位置参数按未登记模型拦截（保留脚本内靠环境变量给的 `$MODEL` 已知限制放行）；
  - 仅对 `codex` / `codex-api`（含 `-m`、`-c model=`、`--profile`、`resume`/`fork`、`default_model`）在匹配宿主模型表 `entry["models"]` 时去掉 `suige/` 通道前缀再查（不去掉 `fh/`，`fh/` 仍按 `ask_first` 拦截）；`claude`/`agy`/`grok` 与 `llm-call.py` 保持不变。

- **`codex` 前缀收敛、同命令先写后用与 `$(...)` 内嵌 heredoc（Commit 7，`docs#678`）**：
  - `CODEX_CHANNEL_PREFIXES` 收窄为仅 `suige`（不再剥离 `fh/`）；状态接口不可达时仅对 `codex` / `codex-api` 放行 `suige/gpt-6-luna`（与裸名 `gpt-6-luna` 一致），`fh/gpt-6-luna`、`suige/gpt-6.1-sol` 与 `llm-call.py --model suige/gpt-6-luna` 在线及离线均继续拦截；
  - 推迟 `$(...)` / 反引号求值至管道执行循环内按顺序进行（单遍展开），确保同命令先写后用（含覆盖盘上既有文件、空文件与多次覆写）始终读取新写入内容，不再误读旧文件；
  - `_read_dollar_subst` 与 `_eval_subst_output` 支持 `$(...)` 内嵌 heredoc（`cat`/`base64`/`gzip`/`tr`，兼容 `<<'EOF'`/`<<"EOF"`/`<<EOF`/`<<-'EOF'` 与管道写法），正文仅作为数据传递、仅在后续执行时才按命令检查（同时修复含 `'claude|codex|tmux'` 的 `ps | grep` 误拦）。

### 诚实的已知限制（`0.4.1` 第一步**未**覆盖）

- 无法在本地读取的远端脚本内容；
- 用 `sed` 现场拼脚本、把脚本打包后在 shell 函数内调用（普通命令行函数传参无法静态算出模型名时会直接拦截并提示写明模型，不会放行）、整条命令放进变量或数组、`eval`、`find -exec`、`sudo -u`、`tmux new`；
- 单个本地脚本超过 300 KB 或读取超时（`0.5s`）时默认放行；
- 未写模型、但通过 `claude --settings` 或 `--agent` 切换了模型；
- 通过 `ANTHROPIC_DEFAULT_HAIKU_MODEL` 将 `haiku` 替换为高价模型；
- `uv run python …/llm-call.py`、`python3.12 …/llm-call.py` 等非标准 Python 启动入口；
- 写好脚本后经 `cp` 或 `mv` 改名再执行；
- 经自写转发脚本执行远端命令（例如 `/tmp/rs.sh a.sh`、`/tmp/h.sh "echo $B | base64 -d | bash"` 等脚本内再 ssh 远端执行）；
- 用 `sed` 等原地修改盘上既有脚本后再执行；
- 本地既有脚本文件内无法静态算出的变量模型名（如磁盘上已存在的 `batch.sh` 内 `codex exec -m "$MODEL"`）默认放行；
- `tmux send-keys`、交互式打开 `codex` / `agy` / `claude` 后再在界面内切换模型；
- `agentbus` 的 `create_session` / `set_session_model` 以及 Claude Code Workflow 工具；
- 直接篡改本地 transcript / `history.jsonl` 文件；
- Codex CLI（已移除 `plugin_hooks`）及 Codex transcript 中人类发言与注入内容的歧义（目前仅 `llm-call.py` 检查 Codex transcript 并排除 `[agentbus]` / `comm` 头）；
- 跨会话 / 外部 `comm` 审批（`0.4.1` 一律拒绝，待 `comm` 签发卡片包含正文与模型名；同机跨会话读取延后至第二步）；
- 续接会话（`codex exec resume`、`codex review`、`agy --continue/--conversation`、`claude --resume`）且原始会话记录位于远端或本地不可读时；
- 不写 `history.jsonl` 的 AGY 非 TUI 远端/hub 输入（fail-closed；需走 `comm-hub` 审批）；
- `jev` 问项 `r` 会在对话中明确提到「做完了 / 后面自己做」时拦截复用旧批准；若对话里未说明前事已做完，24 小时内的任务切换仍无法由程序自动判定（24 小时仅作过期兜底，新任务仍须重新询问用户）。
- `tee f.sh <<'EOF' … EOF` 写脚本后再用 `$(cat f.sh)` 或 `$(base64 -w0 f.sh)` 取出来执行（仍按盘上旧文件判）；
- 脚本内写 `codex exec "$@"` 再经 `ssh` 远端执行（如 `ssh host-a 'bash f.sh -m <model> x'`；本地执行可识别）；
- 脚本内先 `shift` 再用 `$1` 或直接透传 `"$@"` 时，即使传入免问模型也可能保守拦截；

### 升级与运行影响说明

- **未配置网关凭据的宿主**：无法调用 `jev` 审批判定，仅识别整句「同意用 `<模型名>`」或「用 `<模型名>`」，简短回复（如「可以」「批」）会再次向用户确认。
- **指向备用通道的 `codex` 配置档**：若本地 `--profile` 配置档指向 `fh/` 等须先询问的备用通道，执行时会按 `ask_first` 拦截并询问；直接显式指定 `-m gpt-6-luna` 或 `suige/gpt-6-luna` 不受影响。
- **升级与回滚**：`0.4.0` 及更早安装可直接升级至 `0.4.1`；升级与回滚过程中请保留本地凭据目录（credentials），不要覆盖或删除；如需回滚，目标版本为 `v0.4.0`。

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
