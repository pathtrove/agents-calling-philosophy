# CPA 工具网关：tool-call.py

CPA 在 8317 上提供工具网关，路径为 `/tool/<名字>/...`。客户端是 `scripts/tool-call.py`，每个工具一个模块（`scripts/tools/<名字>.py`）。当前工具：

- `jev`：判定（选项、是/否、打分），普通题型，字符串 state。
- `mineru`：文档解析（MinerU 4.1.2 任务接口：JSON 提交、PUT 上传、轮询、下载 zip）。
- `oxr`：文档解析（OXR 解析器，每个文件一次同步请求，返回 Markdown 与 JSON）。
- `gemini`：Gemini Web 会话（`/tool/gemini`，通过子进程委派给 `cpa-gemini` 执行单轮或批量轮次）。

工具列表、接口和模型 id 以服务端为准，这里不写死：

```
tool-call.py --list                  # 已启用的工具（GET /tool/）
tool-call.py jev --schema            # 接口、限制与常见错误（GET /tool/jev/schema）
tool-call.py jev --list-models       # 模型 id（GET /tool/jev/models）
tool-call.py jev --health            # 健康状态（GET /tool/jev/health）
```

`--list-models`、`--health` 和 `--schema` 对各工具同样可用。

## 通用用法

批量输入是 JSONL，每行一个对象，必须有 `id`（同一文件内唯一）。结果逐条追加到 `--out`；同一命令重跑时，已成功（`ok` 为 true）的 id 会跳过，所以中断后直接重跑即可续跑。

```
tool-call.py jev --in items.jsonl --out results.jsonl --model <模型id>
tool-call.py mineru --file paper.pdf --out results.jsonl --out-dir ./parsed
```

常用选项：

- `-j N`：并发。默认 jev 128、mineru 4、oxr 1。客户端不替网关限流，排队与退避由服务端做。
- `--timeout S`：单个请求的秒数。jev 默认 160；mineru 默认 3600，同时也是单个文件的总等待上限；oxr 默认 3600。
- `--attempts N`：429 和 503 `model_warming` 的最多尝试次数，默认 8，按 `Retry-After` 退避。
- `--stop-after-failures N`：连续失败 N 次后停止发起新请求，默认 10。
- `--dry-run`：打印第一条请求的预览，不发送任何请求。
- `--in -`：从标准输入读 JSONL。

退出码：全部成功为 0；有失败或未开始的条目为 1；输入或参数错误为 2。

重试规则：429 与 503 `model_warming` 按 `Retry-After` 退避后重试；其他状态（包括 502、504）与超时不重放，记为失败，因为服务端可能仍在处理。

路由与凭据：`--api` 默认 `tool`，默认解析至 `AGENTS_CPA_BASE_URL`（默认 `http://127.0.0.1:8317/tool`，wire `cpa-tool`，凭据环境变量 `OPENAI_LOCAL_8317_TOKEN`）；仅在显式设置非空 `AGENTS_LOCAL_ROOT` 时才严格读取其中的 `api-routes.tsv`（见 SKILL.md §3）。任何输出（包括错误信息）都不含凭据值。

## jev

- 能力与输入：面向分类、筛选、打分、抽取、核对等成批判定，按题输出概率与可选扩展字段（如 `spans`、`thresholds`）。
- 入口：`POST /tool/jev/systemone`。
- 输入：`state` 为非空字符串或对象（扩展请求带 `roles`/`assets` 时可省略 `state`）；`questions` 为非空对象；`model` 写在行内或用 `--model`；可选 `images`（图片路径或 base64 data URI，`--max-side PIXELS` 可缩小）以及 `roles`/`assets`/`videos`/`pdfs`/`documents` 等扩展顶层字段原样透传。
- 按模型区分协议（由模型后端校验）：`d3-ultra` 仅收字符串 `state` 与 `noul`/`choice`/`score`（`score` 用 `levels`）；`mobius-1` 支持 `vllm-sr/5.0`（对象 `state`、`roles`/`assets`、`span`/`extract`/`verify`/`relation` 等扩展题型，`score` 用 `criteria`、`span` 用 dict `criteria`）。当前 `mobius-1` 处于评估态，视觉/PDF/box/track 以 `GET /tool/jev/models` 返回为准。
- 发送前本地拒收（整批都不发送）：模型名带上游前缀（模型名只写 id，上游由 CPA 选择）；缺少 `questions` 或既无有效 `state` 也无 `roles`/`assets`。原 `vela` 工具已下线：常规判定用 `d3-ultra`，对象 `state` 与 `span`/抽取类任务可在 `mobius-1` 启用时改用 `--model mobius-1`。
- 返回保留 `answers`、`usage`、`model` 及后端给出的 `spans`/`thresholds` 等扩展顶层字段。阈值按任务另定，不同模型的概率不能共用阈值。
- 默认 `-j 128`，超时 160 秒。

输入行示例：

```
{"id":"s1","state":"Fix the off-by-one error in this loop.","questions":{"kind":{"type":"choice","instructions":"What kind of work is this?","criteria":{"code":"Writing or fixing code","math":"Mathematics","chat":"Anything else"}}}}
```


## mineru

- 入口：`/tool/mineru/...`，后端是 MinerU 4.1.2 的任务接口。`tool-call.py mineru` 把"提交、上传、轮询、下载"封装成一个批量命令。
- 输入：JSONL 每行 `{"id", "file", "tier"?, "output_formats"?}`；或命令行 `--file PATH`（可重复，id 取文件名），此时必须给 `--out-dir`。
- `id` 只用字母、数字、`_`、`.`、`-`，它会成为结果文件名。`file` 是本地文件路径（相对当前目录），单个文件不超过 200 MiB，超过则发送前拒收。
- `--tier` 默认 `advanced`。可选值用 `GET /tool/mineru/tiers` 查看（2026-11-02 为 flash、basic、standard、advanced）。
- `output_formats` 可选。`"markdown"`、`"zip"` 只说明客户端返回什么，不发给上游；上游接受的 `default`、`docx`、`html`、`latex` 放进请求体，其他值发送前拒收。结果总是 zip（内含 `markdown.md`、JSON 与图片），写到 `<out-dir>/<id>.zip`。上游已不提供单独的 JSON 结果，所以不再写 `.json`。
- 流程（2026-11-02 实测）：
  1. `POST /tool/mineru/tasks`，JSON 体 `{"files": [{"file_name", "bytes"}], "tier", "output_formats"?}`；得到 `task_id` 与 `files[0].upload.url`，状态为 `waiting-file`。
  2. 把文件原始字节 `PUT` 到上传地址（CPA 路径为 `/tool/mineru/tasks/<id>/uploads/<file_id>`）。
  3. 先等 5 秒再轮询 `GET /tool/mineru/tasks/<id>`，之后间隔加倍，最长 60 秒。状态 `completed` 时取 `files[0].result_url` 下载；`failed` 时记为失败；总等待超过 `--timeout` 时记为超时。
- 上游在回答里给的是绝对地址 `http://<上游>/v1/...`。2026-11-02 实测 CPA 没有改写它，网关 schema 也没有列出这种地址。客户端只取 `/v1/` 之后的路径，接到 `/tool/mineru/` 下请求，不直接连上游地址。
- 旧写法已被上游拒绝：查询串提交（400，"POST parameters must be supplied in the JSON body"）、`tasks/<id>/result`（404）。
- 结果在上游只保留一段时间，取到后应及时处理。
- 输出 JSONL 每行记录：`id`、`ok`、`task_id`、`task_status`、`result_file`、`status`（最后一次 HTTP 状态）、`attempts`、`latency_s`、`error`。
- 默认 `-j 4`：上游一次只解析一个任务，其余排队。每个并发文件都会整体读入内存，并发高时注意内存。
- `--poll-interval S`：首次轮询前的等待秒数，默认 5，之后翻倍，最长 60。

## oxr

- 入口：`POST /tool/oxr/parse/sync`，`multipart/form-data`。每个文件一次同步请求，结果直接写入 `--out-dir`。
- 输入：JSONL 每行 `{"id", "file", "output_formats"?, "element_formats"?}`；或命令行 `--file PATH`（可重复，id 取文件名），此时必须给 `--out-dir`。`id` 规则同 mineru，它成为结果文件名。
- `file` 是本地 PDF 或图片，整个读入内存，单个不超过 200 MiB，超过则发送前拒收。构造请求体时每个并发条目约占两倍文件大小的内存。
- `output_formats`：`markdown`、`json` 的列表，默认两者都要。
- `element_formats`：可选 JSON 对象，原样传给服务端；不写则用服务端默认值。`--element-formats '<json>'` 作用于整批，行内字段可覆盖它。
- 输出：`<out-dir>/<id>.json` 为完整响应体；要求 markdown 时另写 `<out-dir>/<id>.md`。
- 图片：Markdown 中的图片引用是计算节点上的文件路径，无法下载。文字、公式（LaTeX）、表格（默认 HTML；`element_formats` 的 `table` 设为 `markdown` 则为 Markdown 表）都已在结果中。图片的位置和 bbox 在 JSON 输出中类型为 `Picture` 的块里。2026-10-28 经 CPA 实测：`image` 设为 `base64` 时服务端接受，但 Markdown 里的图片仍是路径、没有内嵌，所以客户端不把它设为默认。
- 错误：HTTP 200 而 `code` 不为 0 的（如 1133，参数错误）记为失败，`code` 与 `message` 原样记录。`503` 且 `code` 为 `model_warming` 按 `Retry-After` 重试；502、504 与超时不重放。
- 输出 JSONL 每行记录：`id`、`ok`、`status`（HTTP 状态）、`code`、`message`、`pages`（`metadata.page_num`）、`processing_time_ms`、`markdown_file`、`json_file`、`attempts`、`latency_s`、`error`。
- 默认 `-j 1`，`--timeout` 默认 3600 秒（单次请求）。吞吐有限；服务端一次只处理一个文件，`-j` 大于 1 时请求在 CPA 排队，超过 30 秒返回 429 后重试，速度不会更快。

## gemini

- 入口：`/tool/gemini/...`。`--schema`、`--list-models`、`--health`（请求 `GET /tool/gemini/healthz`）走 `tool-call.py` 只读请求；执行对话轮次时通过子进程委派给 `cpa-gemini`（不重复实现 HTTP 客户端），通过 `--cpa-url` 传入网关地址，bearer 凭据仅经子进程环境变量（`--token-env`）传递，不出现在命令行参数中。
- 调用方式：单轮可用 `--prompt TEXT`（或 `--prompt -` 读标准输入）配合 `--out`；批量可用 `--in FILE` JSONL（每行 `{"id", "prompt"|"text", "model"?, "mode"?, "effort"?, "resume"?, "attach"?, "on_confirm"?, "title"?}`）。`--prompt` 与 `--in` 不能同时使用。
- 常用选项：`--model`（默认 `gemini4-h`）、`--mode`（`ask` 或 `task`，默认 `ask`）、`--effort`、`--resume`、`--attach PATH`（可重复）、`--on-confirm`（`fail` / `approve` / `always_allow`，默认 `fail`）、`--title`、`--cpa-gemini-bin PATH`（覆盖 `CPA_GEMINI_BIN` / `PATH`）。
- 需确认（`confirmation_required`）在 `--on-confirm fail` 时由 `cpa-gemini` 返回非零退出码，`tool-call.py` 将该条记为 `ok: false` 并保留 `session_id`、`request_id`、`confirmation` 等字段。
- 默认 `-j 1`，`--timeout` 默认 600 秒。
