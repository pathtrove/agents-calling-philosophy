#!/usr/bin/env python3
"""Claude Code PreToolUse gate: deny unapproved high-cost native subagents.

Pure gate only (fail-open on any malformed input or unreadable transcript).
Allows cheap models and calls explicitly named or confirmed by human user turns.
"""

import json
import os
import re
import sys

CHEAP_EXACT = {
    "haiku",
    "deepseek",
    "deepseek-flash",
    "helium",
    "flash",
    "luna",
    "gpt-6-luna",
    "auto-free/deepseek-flash",
    "boyue/gpt-6-luna",
}
CHEAP_PREFIXES = (
    "claude-haiku",
    "deepseek",
    "helium",
    "ag/gemini-helium",
    "flash",
    "luna",
    "gpt-6-luna",
    "boyue/gpt-6-luna",
    "auto-free/",
)

EXPENSIVE_FAMILIES = (
    "opus",
    "fable",
    "sonnet",
    "astra",
    "pro",
    "carbon",
    "neon",
)

FAMILY_PATTERNS = {
    fam: re.compile(rf"(?<![a-z0-9]){re.escape(fam)}(?![a-z])", re.I | re.ASCII)
    for fam in EXPENSIVE_FAMILIES
}

CLAUSE_SPLIT_RE = re.compile(r"[。！？!?；;\n,.，]+")
SYS_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S | re.I)
CTX_SUMMARY_RE = re.compile(r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>", re.S | re.I)

NON_HUMAN_USER_PREFIXES = (
    "[agentbus]",
    "<task-notification>",
    "another claude session",
    "this session is being continued",
)

NEGATE_MENTION_RE = re.compile(
    r"(不要用|别用|别派|不用|勿用|禁用|禁止|不能用|不允许|不准|避免|不要|don't\s+use|do\s+not\s+use|never\s+use|avoid|without)",
    re.I,
)
ASK_CUE_RE = re.compile(r"([?？]|是否|要不要|可以吗|能否|同意|批准|确认|改用)")
GENERIC_HIGH_COST_RE = re.compile(r"(高价|付费|须批准|须先问|收费|ask_first|high[- ]cost|paid\s+model)", re.I)
AFFIRM_RE = re.compile(
    r"(可以|同意|好的|好吧|好呀|好啊|没问题|用吧|继续|确认|批准|准了|(?:^|[，,。！!\s])行(?:[啊吧呀的，,。！!\s]|$)|\b(?:yes|ok|okay|approve|approved|sure|go\s+ahead)\b)",
    re.I,
)
REPLY_NEGATE_RE = re.compile(
    r"(不行|不要|不同意|取消|别用|别派|不用|勿用|禁用|禁止|不能|算了|不准|\b(?:no|nope|cancel|stop|deny|reject)\b)",
    re.I,
)


def _classify_expensive_family(model):
    low = model.strip().casefold()
    if not low:
        return None
    if low in CHEAP_EXACT or low.startswith(CHEAP_PREFIXES):
        return None
    for fam in EXPENSIVE_FAMILIES:
        if FAMILY_PATTERNS[fam].search(low):
            return fam
    return None


def _clean_text(text):
    text = SYS_REMINDER_RE.sub("", text)
    text = CTX_SUMMARY_RE.sub("", text)
    return text.strip()


def _extract_plain_text(content):
    """Extract only plain text blocks (never tool_result, thinking, or tool_use)."""
    if isinstance(content, str):
        return _clean_text(content)
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return _clean_text("\n".join(parts))
    return ""


def _is_human_user_record(rec, text):
    if rec.get("isCompactSummary"):
        return False
    origin = rec.get("origin")
    if isinstance(origin, dict) and origin:
        return str(origin.get("kind") or "").strip().lower() == "human"
    if isinstance(origin, str) and origin.strip():
        return origin.strip().lower() == "human"
    if origin is not None and not (isinstance(origin, str) or isinstance(origin, dict)):
        return False
    return not text.lstrip().casefold().startswith(NON_HUMAN_USER_PREFIXES)


def _is_approved_by_transcript(transcript_path, target_family):
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return True  # fail-open
    if not os.path.isfile(transcript_path):
        return True  # fail-open
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return True  # fail-open

    fam_re = FAMILY_PATTERNS[target_family]
    explicit_state = None  # None, "allow", or "deny"
    pending_ask = False
    pending_generic = False
    pending_families = set()
    approved_by_reply = False

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("isSidechain"):
            continue

        rtype = rec.get("type")
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")

        if rtype == "user" and not rec.get("isMeta") and (role is None or role == "user"):
            text = _extract_plain_text(content)
            if not text or not _is_human_user_record(rec, text):
                continue

            for clause in CLAUSE_SPLIT_RE.split(text):
                clause = clause.strip()
                if not clause:
                    continue
                if fam_re.search(clause):
                    if NEGATE_MENTION_RE.search(clause):
                        explicit_state = "deny"
                    else:
                        explicit_state = "allow"

            if pending_ask and (pending_generic or target_family in pending_families):
                if REPLY_NEGATE_RE.search(text):
                    approved_by_reply = False
                    pending_ask = False
                    pending_generic = False
                    pending_families.clear()
                elif AFFIRM_RE.search(text):
                    approved_by_reply = True
                    pending_ask = False
                    pending_generic = False
                    pending_families.clear()

        elif rtype == "assistant" and (role is None or role == "assistant"):
            text = _extract_plain_text(content)
            if not text:
                continue
            if ASK_CUE_RE.search(text):
                mentioned = {fam for fam, pat in FAMILY_PATTERNS.items() if pat.search(text)}
                is_generic = bool(GENERIC_HIGH_COST_RE.search(text))
                if mentioned or is_generic:
                    pending_ask = True
                    pending_generic = is_generic
                    pending_families = mentioned

    if explicit_state == "deny":
        return False
    return explicit_state == "allow" or approved_by_reply


def _deny(model):
    reason = (
        f"已拦截：当前会话中用户未点名或同意使用高价模型（{model}）。"
        "请勿未问就派高价原生子代理；若免问通道（如 gemini4-carbon / boyue/gpt-6-luna）均不通，"
        f"请先向用户说明哪些通道不通并停下来问用户是否同意改用 {model}，得到用户回复后再调用。"
        "换成别的贵模型（opus、sonnet、fable 等）也一样要先问。"
    )
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0


def main():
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
        family = _classify_expensive_family(model)
        if family is None:
            return 0
        if _is_approved_by_transcript(data.get("transcript_path"), family):
            return 0
        return _deny(model)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
