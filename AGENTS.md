# agents-calling-philosophy

Portable **model calling** plugin with `agents_ask` for live dual-endpoint status lookup (`<CPA_BASE>/tools-status/models` and `<CPA_BASE>/tools-status/harnesses`, default `http://127.0.0.1:8317`), `llm-call.py` for direct LLM APIs, and `tool-call.py` for gateway tools (jev, mineru, oxr, gemini). 网关政策与模型通道说明见 `pathtrove-docs/网关使用说明.md`（经 `pt_ask` 查询）。凭据放在 `~/.config/agents/credentials.env` 或 `$AGENTS_DATA_ROOT/private/credentials.env`。

调用模型时先读：`skills/calling-models/SKILL.md`。  
路由与凭据解析见 `skills/calling-models/SKILL.md` §3。
