# agents-calling-philosophy

Portable **model calling** plugin with `agents_ask` for cloud entry lookup, `llm-call.py` for direct LLM APIs, and `tool-call.py` for gateway tools (jev, mineru, oxr, gemini). 默认以云端 `DearCaat/agents-local` `origin/main` 为入口与路由真源（300 秒缓存）；凭据与 Git 认证放在共享目录 `$AGENTS_DATA_ROOT`（需要本机清单覆盖时再显式设置 `AGENTS_LOCAL_ROOT`，见 README）。

调用模型时先读：`skills/calling-models/SKILL.md`。  
数据根解析见 `skills/calling-models/SKILL.md` §3。
