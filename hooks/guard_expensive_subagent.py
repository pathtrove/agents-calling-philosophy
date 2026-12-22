#!/usr/bin/env python3
"""Claude Code PreToolUse gate: deny unapproved high-cost native subagents.

Delegates jev-backed approval verification, provenance checks, TTL, subagent parent
lookup, comm-hub node.db verification, and sanitized audit logging to
skills/calling-models/scripts/_approval_guard.py.

Fail-open on malformed stdin / non-target tools.
Fail-closed once a call is confirmed to target an expensive (ask_first) model and the
transcript is missing, unreadable, corrupted, or lacks a valid recent approval.
"""

import json
import os
from pathlib import Path
import sys

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "calling-models" / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from _approval_guard import (
    append_approval_audit,
    classify_expensive_family,
    has_recent_expensive_denial,
    verify_transcript_approval,
)


def _deny(reason):
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0


def _deny_model(model, detail=""):
    extra = f"（核验结果：{detail}）" if detail else ""
    reason = (
        f"已拦截：当前会话中用户未点名或同意使用高价模型（{model}）{extra}。"
        "请勿未问就派高价原生子代理；请先用 agents_ask 查现在能用的、不用先问的模型；若免问通道均不通，"
        f"请先向用户说明哪些通道不通并停下来问用户是否同意改用 {model}，得到用户回复后再调用。"
        "换成别的贵模型（opus、sonnet、fable 等）也一样要先问。（同样涵盖 astra、grok、kimi、glm、argon。）"
        "（24 小时仅为过期上限；新任务按规则仍须重新询问。）"
    )
    return _deny(reason)


def _deny_omitted_after_denial():
    reason = (
        "已拦截：当前会话中刚刚拦截过高价模型子代理调用，此时省略 model 参数会默认继承主会话模型。"
        "请停下来先问用户是否同意使用高价模型，或先用 agents_ask 查现在能用的、不用先问的模型。"
    )
    return _deny(reason)


def main():
    # Fail-open ONLY for malformed stdin / non-target tools before confirming expensive model
    try:
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return 0
        data = json.loads(raw)
        if not isinstance(data, dict):
            return 0
        if data.get("tool_name") not in ("Agent", "Task"):
            return 0
        tool_input = data.get("tool_input")
        if not isinstance(tool_input, dict):
            return 0
        model = str(tool_input.get("model") or "").strip()
        transcript_path = data.get("transcript_path")
    except Exception:
        return 0

    # agents#10 item 3: block omitted model right after an expensive denial
    if not model:
        try:
            if has_recent_expensive_denial(transcript_path, harness="claude"):
                return _deny_omitted_after_denial()
        except Exception:
            return 0
        return 0

    family = classify_expensive_family(model)
    if family is None:
        return 0

    # Fail-closed once model is confirmed expensive / ask_first
    try:
        res = verify_transcript_approval(
            transcript_path,
            model,
            harness="claude",
        )
    except Exception:
        return _deny_model(model, "verify_error")

    if res.approved:
        try:
            append_approval_audit(
                program="claude-agent",
                model=model,
                quote=res.quote,
                approved_at=res.approved_at,
                source=res.source,
                jev_model=res.jev_model,
                jev_scores=res.jev_scores,
            )
        except Exception:
            pass
        return 0
    return _deny_model(model, res.reason)


if __name__ == "__main__":
    raise SystemExit(main())
