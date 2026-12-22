"""Shared stdlib-only approval stance evaluator, provenance verifier, and audit logger.

Imported by:
- hooks/guard_expensive_subagent.py (Claude Code Agent/Task PreToolUse)
- hooks/guard_cli_command.py (Claude Code & AGY CLI/MCP PreToolUse)
- skills/calling-models/scripts/llm-call.py (API client ask_first gate)

No third-party dependencies, no network calls, no environment bypass switches.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
import unicodedata

APPROVAL_TTL_SECONDS = 24 * 3600
FUTURE_SKEW_SECONDS = 300
MAX_AUDIT_QUOTE_CHARS = 200

DEFAULT_AUDIT_LOG = Path.home() / ".agents" / "audit" / "ask-first-approvals.jsonl"
DEFAULT_NODE_DB = Path.home() / ".agentbus" / "node.db"
DEFAULT_COMM_PUBKEY = Path.home() / ".config" / "comm" / "hub_ed25519.pub"
DEFAULT_CODEX_SESSIONS_DIR = Path.home() / ".codex" / "sessions"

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
    "boyue/deepseek-flash",
    "boyue/gemini-3.8-flash",
    "boyue/glm-5.3-flash",
    "yf/deepseek-flash",
    "gemini-helium",
    "gemini-helium-high",
    "gemini-helium-xhigh",
    "ag/gemini-helium-high",
    "ag/gemini-helium-xhigh",
    "gemini helium (high)",
    "gemini helium (xhigh)",
}

CHEAP_PREFIXES = (
    "claude-haiku",
    "deepseek",
    "helium",
    "gemini-helium",
    "gemini helium",
    "ag/gemini-helium",
    "flash",
    "luna",
    "gpt-6-luna",
    "boyue/gpt-6-luna",
    "boyue/deepseek",
    "boyue/gemini-3.8-flash",
    "yf/deepseek-flash",
    "auto-free/",
)

KNOWN_FAMILY_TOKENS = (
    "opus",
    "sonnet",
    "fable",
    "haiku",
    "astra",
    "luna",
    "sol",
    "neon",
    "carbon",
    "helium",
    "hydrogen",
    "argon",
    "deepseek",
    "glm",
    "grok",
    "kimi",
    "qwen",
    "pro",
)

EXPENSIVE_FAMILIES = (
    "opus",
    "fable",
    "sonnet",
    "astra",
    "pro",
    "carbon",
    "neon",
    "grok",
    "kimi",
    "glm",
    "argon",
)

CHANNEL_PREFIX_NAMES = {
    "yf",
    "wb",
    "suige",
    "fh",
    "zzz",
    "auto-interactive",
    "auto-batch",
    "boyue",
    "pj-lab",
    "pjlab",
    "auto-free",
    "ag",
}

GENERIC_MODEL_TOKENS = CHANNEL_PREFIX_NAMES | {
    "claude",
    "gpt",
    "gemini",
    "flash",
    "ultra",
    "auto",
    "web",
    "gemini web",
    "gemini-web",
    "网页 gemini",
    "chat",
    "model",
    "default",
    "fast",
    "mini",
    "lite",
    "nano",
    "next",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "tiered",
}

FAMILY_PATTERNS = {
    fam: re.compile(rf"(?<![a-z0-9]){re.escape(fam)}(?![a-z])", re.I | re.ASCII)
    for fam in KNOWN_FAMILY_TOKENS
}

# Untrusted / injected markup stripping (handles Claude Code closing tags with id="...")
_STRIP_BLOCK_RES = (
    re.compile(r"<pasted_content\b[^>]*>.*?(?:</pasted_content(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<system-reminder\b[^>]*>.*?(?:</system-reminder(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<CONTEXT_SUMMARY\b[^>]*>.*?(?:</CONTEXT_SUMMARY(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<ADDITIONAL_METADATA\b[^>]*>.*?(?:</ADDITIONAL_METADATA(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<USER_SETTINGS_CHANGE\b[^>]*>.*?(?:</USER_SETTINGS_CHANGE(?:\s+[^>]*)?>|$)", re.S | re.I),
)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST\b[^>]*>(.*?)</USER_REQUEST>", re.S | re.I)

# Clause splitting: keep trailing ?/？ and do NOT split dotted tokens (6.3, in.jsonl, llm-call.py, ./script.sh)
_CLAUSE_FIND_RE = re.compile(r"(?:[^。！？!?；;\n,，.]|(?:\.(?=[A-Za-z0-9_/-])))+[。！？!?]?")

_NEGATION_PIVOT_RE = re.compile(
    r"(?:不要用|别用|别派|不用|勿用|禁用|禁止|(?<!能)不能用|不允许|不准|不许|避免|不要|别拿|别叫|"
    r"don['’]t\s+use|do\s+not\s+use|never\s+use|cannot\s+use|can['’]t\s+use|"
    r"avoid|without|stop\s+using|no\s+longer\s+use)",
    re.I,
)
_SWITCH_PIVOT_RE = re.compile(
    r"(?:改用|换用|换成|切换到|切到|而是用|还是用|就用|只用|\bswitch\s+to\b|\binstead\s+use\b)",
    re.I,
)

DENY_CUE_RE = re.compile(
    r"(?:不要用|别用|别派|不用|勿用|禁用|禁止|(?<!能)不能用|(?<!能)不能拿来|别拿来|不允许|不准|不许|避免|不要|"
    r"别叫|别拿|换掉|停用|下线|撤掉|取消|拒绝|不同意|(?<!行)不行|算了|"
    r"don['’]t\s+use|do\s+not\s+use|never\s+use|cannot\s+use|can['’]t\s+use|must\s+not\s+use|"
    r"avoid|without|stop\s+using|no\s+longer\s+use|\b(?:reject|deny|cancel|ban|forbid)\b)",
    re.I,
)

QUESTION_CUE_RE = re.compile(
    r"(?:[?？]|有什么区别|区别|是什么|怎么样|审得怎么样|跑得怎么样|好不好|行不行|贵不贵|"
    r"能不能|可以吗|行吗|好吗|是不是|吗$|呢$|什么|哪个|哪一个|哪款|为什么|是否|"
    r"(?:和|与|跟).{0,24}(?:对比|比较)|(?:对比|比较).{0,24}(?:和|与|跟)|"
    r"\b(?:what|why|how|which|difference|compare|versus|vs)\b)",
    re.I,
)

PAST_REF_RE = re.compile(
    r"(?:上次|之前|刚才|昨天|前天|前次|上一轮|上回).{0,32}(?:审|跑|用|写|测|做|看|查|改|发|调)"
)
RERUN_CUE_RE = re.compile(
    r"(?:现在|重新|再次|再用|再跑|再审|再试|继续|请).{0,8}(?:用|跑|审|调|试|改用|换用)"
)

APPROVE_CUE_RE = re.compile(
    r"(?:(?<![作有常通应耐实费占采])用(?![途法户量处词例])|"
    r"改用|换用|调用|(?<![强协低高单微])调(?!查|整|研|度|试|节|色|音|理)|"
    r"跑|派|(?<![以之加网线])上(?![次面轮回午班传线游报升述边方头文])|走|选|(?<![公打展分离])开(?![关始发源放])|"
    r"试试|试一下|试着|"
    r"同意|批准|允许|放行|确认|切到|切换到|让|叫|可以|没问题|准了|"
    r"好的|好吧|好呀|好啊|(?:^|[\s，,、：:])好(?:[，,。！!\s]|$)|"
    r"(?:^|[\s，,、：:])行(?:[吧啊呀的了，,。！!\s]|$)|"
    r"\b(?:use|run|call|try|approve|approved|allow|allowed|switch\s+to|go\s+with|proceed\s+with|ok|okay|yes|sure)\b)",
    re.I,
)

ASK_CUE_RE = re.compile(r"([?？]|是否|要不要|可以吗|能否|同意|批准|确认|改用)")

AFFIRM_RE = re.compile(
    r"(?:可以|同意|批准|准了|放行|确认|好的|好吧|好呀|好啊|没问题|用吧|继续|行吧|行啊|行呀|"
    r"(?:^|[，,。！!\s])行(?:[，,。！!\s]|$)|"
    r"(?:^|[，,。！!\s])好(?:[，,。！!\s]|$)|"
    r"(?:^|[，,。！!\s])是(?:[，,。！!\s]|$)|"
    r"\b(?:yes|ok|okay|approve|approved|sure|go\s+ahead|proceed)\b)",
    re.I,
)

REPLY_NEGATE_RE = re.compile(
    r"(?:不行|不要|不同意|取消|别用|别派|不用|勿用|禁用|禁止|不能|算了|不准|不许|拒绝|停下|先别|别|"
    r"\b(?:no|nope|cancel|stop|deny|reject|never\s*mind|nevermind|don['’]t)\b)",
    re.I,
)

STANDALONE_REVOCATION_RE = re.compile(
    r"^(?:算了[，,\s]*)?(?:先)?(?:别用了|不要用了|不用了|停用吧|停了吧|停下|停|取消吧|取消|"
    r"不要用它了?|别用它了?|算了|不用它了?|"
    r"stop(?:\s+using\s+it)?|don['’]t\s+use\s+it|do\s+not\s+use\s+it|cancel|never\s*mind|nevermind)"
    r"[。！!.\s]*$",
    re.I,
)

SHORT_AFFIRM_RE = re.compile(
    r"^(?:好[的吧呀啊]?|可以[的吧呀啊]?|同意|批准|准了|放行|确认|行[吧呀啊]?|没问题|是[的呀]?|"
    r"use\s+it|yes|ok|okay|sure|approved?|go\s+ahead|proceed)[。！!.\s]*$",
    re.I,
)

QA_PAIR_RE = re.compile(
    r"^(?:问\s*[:：]?\s*)?(?P<q>.+?)(?:[？?]\s*(?:答\s*[:：]?\s*)?|\s*(?:→|->|=>)\s*|\n+\s*(?:答\s*[:：]?\s*)?)(?P<a>.+)$",
    re.S,
)

AGENTBUS_ID_RE = re.compile(r"\[agentbus\]\s+[^\n]*\bid=([A-Za-z0-9_.:-]+)")
AGENTBUS_BODY_RE = re.compile(
    r"---\s*message body begins\s*---\s*(.*?)\s*---\s*message body ends\s*---",
    re.S | re.I,
)
REF_NUM_RE = re.compile(r"(?:#|issues/)(\d+)", re.I)

DENIAL_MARKER_RE = re.compile(
    r"已拦截：当前会话中用户未点名或同意使用高价模型"
)

_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"hf_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b([A-Za-z0-9_]*(?:token|api[_-]?key|secret|password|passwd|credential)[A-Za-z0-9_]*)(\s*[=:]\s*)(\S+)"),
)


@dataclass
class ApprovalResult:
    approved: bool
    source: str = ""
    quote: str = ""
    approved_at: str = ""
    reason: str = ""
    denied_recently_expensive: bool = False


def normalize_key(text):
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    s = s.strip("`\"'“”‘’「」『』（）()")
    return re.sub(r"\s+", " ", s).casefold()


def normalize_for_match(text):
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    s = re.sub(r"[（）()]", " ", s)
    return re.sub(r"\s+", " ", s).casefold()


def strip_untrusted_markup(text):
    if not isinstance(text, str):
        return ""
    out = text
    for pat in _STRIP_BLOCK_RES:
        out = pat.sub("", out)
    out = _USER_REQUEST_RE.sub(lambda m: m.group(1), out)
    return out.strip()


def scrub_secrets(text):
    if not isinstance(text, str):
        return ""
    out = text
    for pat in _SECRET_PATTERNS:
        if pat.groups == 3:
            out = pat.sub(lambda m: f"{m.group(1)}{m.group(2)}***", out)
        elif pat.groups == 1:
            out = pat.sub(lambda m: f"{m.group(1)} ***", out)
        else:
            out = pat.sub("***", out)
    return out


def is_generic_approval_token(token):
    norm = normalize_key(token)
    if not norm or norm in GENERIC_MODEL_TOKENS:
        return True
    if re.fullmatch(r"[\x00-\x7f]+", norm) and len(norm) < 2:
        return True
    return False


def classify_expensive_family(model):
    low = normalize_for_match(model)
    if not low:
        return None
    if low in CHEAP_EXACT or low.startswith(CHEAP_PREFIXES):
        return None
    if re.search(r"(?<![a-z0-9])glm[-._0-9a-z]*flash(?![a-z])", low, re.I | re.ASCII):
        return None
    for fam in EXPENSIVE_FAMILIES:
        if FAMILY_PATTERNS[fam].search(low):
            return fam
    return None


def model_approval_candidates(model, aliases=None):
    cands = set()
    m = str(model or "").strip()
    if not m:
        return cands
    m_norm = normalize_for_match(m)
    if m_norm:
        cands.add(m_norm)
    stripped = m.rsplit("/", 1)[-1].strip()
    stripped_norm = normalize_for_match(stripped)
    if stripped_norm and not is_generic_approval_token(stripped_norm):
        cands.add(stripped_norm)
    for fam in KNOWN_FAMILY_TOKENS:
        if FAMILY_PATTERNS[fam].search(stripped_norm):
            cands.add(fam)
    for alias in (aliases if isinstance(aliases, (list, tuple, set)) else []):
        if not isinstance(alias, str):
            continue
        a_norm = normalize_for_match(alias)
        if not is_generic_approval_token(a_norm):
            cands.add(a_norm)
        if "/" in alias:
            a_stripped = normalize_for_match(alias.rsplit("/", 1)[-1])
            if not is_generic_approval_token(a_stripped):
                cands.add(a_stripped)
    return cands


def _compile_token_pattern(tok):
    if re.fullmatch(r"[\x00-\x7f]+", tok):
        parts = [re.escape(p) for p in re.split(r"[\s_-]+", tok) if p]
        if not parts:
            return None
        trail = r"(?![a-z])" if tok[-1].isalpha() else r"(?![a-z0-9])"
        return re.compile(r"(?<![a-z0-9])" + r"[\s_-]+".join(parts) + trail, re.I | re.ASCII)
    return None


def _text_matches_candidates(text, candidates):
    norm_text = normalize_for_match(text)
    if not norm_text:
        return False
    for tok in candidates:
        pat = _compile_token_pattern(tok)
        if pat is not None:
            if pat.search(norm_text):
                return True
        elif tok and tok in norm_text:
            return True
    return False


def approval_names_model(text, model, aliases=None):
    cleaned = strip_untrusted_markup(text)
    return _text_matches_candidates(cleaned, model_approval_candidates(model, aliases=aliases))


def _mentions_any_known_family(text):
    norm = normalize_for_match(text)
    for fam in KNOWN_FAMILY_TOKENS:
        if FAMILY_PATTERNS[fam].search(norm):
            return True
    return False


def _mentioned_known_families(text):
    norm = normalize_for_match(text)
    return {fam for fam in KNOWN_FAMILY_TOKENS if FAMILY_PATTERNS[fam].search(norm)}


def _split_clause_on_pivots(clause, target_cands):
    """Split inside a clause before negation/switch pivots ONLY when followed by a model name."""
    def _has_any_model(s):
        return _text_matches_candidates(s, target_cands) or _mentions_any_known_family(s)

    pivots = []
    for m in _NEGATION_PIVOT_RE.finditer(clause):
        if m.start() > 0 and _has_any_model(clause[: m.start()]) and _has_any_model(clause[m.end() :]):
            pivots.append(m.start())
    for m in _SWITCH_PIVOT_RE.finditer(clause):
        if m.start() > 0 and _has_any_model(clause[: m.start()]) and _has_any_model(clause[m.end() :]):
            pivots.append(m.start())
    if not pivots:
        return [clause]
    cuts = sorted(set(pivots))
    parts = []
    prev = 0
    for idx in cuts:
        seg = clause[prev:idx].strip()
        if seg:
            parts.append(seg)
        prev = idx
    tail = clause[prev:].strip()
    if tail:
        parts.append(tail)
    return parts or [clause]


def _split_into_subclauses(text, target_cands):
    subclauses = []
    for raw_clause in _CLAUSE_FIND_RE.findall(text):
        clause = raw_clause.strip()
        if not clause:
            continue
        subclauses.extend(_split_clause_on_pivots(clause, target_cands))
    return subclauses


def evaluate_model_stances(text, target_model, target_aliases=None):
    """Return list of (stance, subclause) for every subclause naming target_model.

    stance is one of: "approve", "deny", "neutral".
    Mere mention without explicit directive/consent returns "neutral".
    """
    cleaned = strip_untrusted_markup(text)
    if not cleaned:
        return []
    cands = model_approval_candidates(target_model, aliases=target_aliases)
    if not cands:
        return []
    results = []
    for sub in _split_into_subclauses(cleaned, cands):
        if not _text_matches_candidates(sub, cands):
            continue
        if DENY_CUE_RE.search(sub):
            results.append(("deny", sub))
        elif QUESTION_CUE_RE.search(sub):
            results.append(("neutral", sub))
        elif PAST_REF_RE.search(sub) and not RERUN_CUE_RE.search(sub):
            results.append(("neutral", sub))
        elif APPROVE_CUE_RE.search(sub):
            results.append(("approve", sub))
        else:
            results.append(("neutral", sub))
    return results


def is_standalone_revocation(text):
    cleaned = strip_untrusted_markup(text).strip()
    if not cleaned:
        return False
    if _mentions_any_known_family(cleaned):
        return False
    return bool(STANDALONE_REVOCATION_RE.match(cleaned))


def is_short_affirmation(text):
    cleaned = strip_untrusted_markup(text).strip()
    if not cleaned:
        return False
    if REPLY_NEGATE_RE.search(cleaned):
        return False
    return bool(SHORT_AFFIRM_RE.match(cleaned))


def evaluate_approval_quote(quote, target_model, target_aliases=None):
    """Evaluate a standalone approval quote (used by llm-call.py --user-approval).

    Supports explicit Q&A pairs ("问：能不能用 astra？答：同意") as well as direct directives.
    Returns "approve", "deny", or "neutral".
    """
    cleaned = strip_untrusted_markup(quote).strip()
    if not cleaned:
        return "neutral"
    cands = model_approval_candidates(target_model, aliases=target_aliases)
    if not cands:
        return "neutral"

    qa = QA_PAIR_RE.match(cleaned)
    if qa:
        q_part = qa.group("q").strip()
        a_part = qa.group("a").strip()
        if _text_matches_candidates(q_part, cands) and not DENY_CUE_RE.search(q_part):
            if DENY_CUE_RE.search(a_part) or REPLY_NEGATE_RE.search(a_part):
                return "deny"
            a_fams = _mentioned_known_families(a_part)
            t_fams = {f for f in KNOWN_FAMILY_TOKENS if f in cands}
            if a_fams and not (a_fams & t_fams) and not _text_matches_candidates(a_part, cands):
                return "neutral"
            if is_short_affirmation(a_part) or (AFFIRM_RE.search(a_part) and not REPLY_NEGATE_RE.search(a_part)):
                return "approve"

    stances = evaluate_model_stances(cleaned, target_model, target_aliases=target_aliases)
    last_decisive = "neutral"
    for stance, _ in stances:
        if stance in ("approve", "deny"):
            last_decisive = stance
    return last_decisive


def _parse_timestamp(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return ts if ts > 0 else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", s):
            ts = float(s)
            if ts > 1e12:
                ts /= 1000.0
            return ts if ts > 0 else None
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _iso_utc(ts):
    if ts is None:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_plain_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _extract_tool_result_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return ""


def _extract_refs(text):
    return {f"#{m}" for m in REF_NUM_RE.findall(str(text or ""))}


def _verify_agentbus_comm_hub(msg_id, raw_text, *, node_db_path=None, now_ts=None):
    """Verify an inbound [agentbus] message against local node.db incoming2.

    Returns (ok, body_text, received_at_ts, reason).
    """
    db_path = Path(node_db_path) if node_db_path is not None else DEFAULT_NODE_DB
    if not db_path.is_file():
        return False, "", None, "node_db_missing"
    now = time.time() if now_ts is None else float(now_ts)
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        try:
            row = conn.execute(
                "SELECT from_key, envelope, received_at FROM incoming2 WHERE msg_id = ?",
                (msg_id,),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return False, "", None, "node_db_error"
    if not row:
        return False, "", None, "msg_id_not_found"
    from_key, envelope_raw, received_at_raw = row
    parts = str(from_key or "").split(":")
    if len(parts) < 3 or parts[1] != "service" or parts[2] != "comm-hub":
        return False, "", None, "not_comm_hub"
    recv_ts = _parse_timestamp(received_at_raw)
    if recv_ts is None:
        return False, "", None, "comm_hub_missing_timestamp"
    if now - recv_ts > APPROVAL_TTL_SECONDS or recv_ts > now + FUTURE_SKEW_SECONDS:
        return False, "", recv_ts, "comm_hub_expired"

    body = ""
    if isinstance(envelope_raw, str) and envelope_raw.strip():
        try:
            env = json.loads(envelope_raw)
            if isinstance(env, dict):
                for key in ("text", "body", "message"):
                    val = env.get(key)
                    if isinstance(val, str) and val.strip():
                        body = val
                        break
        except ValueError:
            pass
    if not body:
        m = AGENTBUS_BODY_RE.search(str(raw_text or ""))
        if m:
            body = m.group(1).strip()
    return True, body, recv_ts, "ok"


def _record_is_subagent(transcript_path, first_rec):
    posix = str(transcript_path).replace("\\", "/")
    if re.search(r"/subagents/agent-[^/]+\.jsonl$", posix):
        return True
    if isinstance(first_rec, dict) and first_rec.get("isSidechain") is True:
        return True
    return False


def _find_claude_parent_transcript(transcript_path, first_rec):
    p = Path(transcript_path)
    try:
        parent = p.parents[1].with_suffix(".jsonl")
    except IndexError:
        return None
    if not parent.is_file():
        return None
    if isinstance(first_rec, dict):
        sid = first_rec.get("sessionId")
        if isinstance(sid, str) and sid.strip() and sid.strip() != parent.stem:
            return None
    return parent


def _extract_ask_question_text(q_obj):
    if isinstance(q_obj, str):
        return q_obj
    if isinstance(q_obj, dict):
        parts = []
        for k in ("header", "question", "title", "prompt"):
            v = q_obj.get(k)
            if isinstance(v, str) and v.strip():
                parts.append(v)
        return " ".join(parts)
    return ""


def _parse_ask_tool_result_answers(rec, tool_result_block, questions):
    """Return list of (question_text, answer_text) pairs."""
    pairs = []
    tur = rec.get("toolUseResult")
    if isinstance(tur, dict) and isinstance(tur.get("answers"), dict):
        for q_text, a_text in tur["answers"].items():
            pairs.append((str(q_text), str(a_text)))
        return pairs
    raw = _extract_tool_result_text(tool_result_block.get("content"))
    if raw and questions:
        for q_obj in questions:
            q_text = _extract_ask_question_text(q_obj)
            pairs.append((q_text, raw))
    elif raw:
        pairs.append(("", raw))
    return pairs


def _apply_turn_to_state(
    text,
    ts,
    source_name,
    target_model,
    target_aliases,
    target_cands,
    target_families,
    state,
):
    """Update approval timeline state from one trusted human/verified text turn."""
    cleaned = strip_untrusted_markup(text)
    if not cleaned:
        return

    # 1. Standalone revocation (no model named)
    if is_standalone_revocation(cleaned):
        for mkey in list(state["last_approved_batch"]):
            if mkey == "TARGET":
                state["stance"] = "deny"
                state["source"] = "revocation"
                state["quote"] = cleaned
                state["ts"] = ts
        state["last_approved_batch"] = []
        state["pending_ask_models"] = set()
        state["pending_ask_target"] = False
        return

    # 2. Explicit stance on target model
    stances = evaluate_model_stances(cleaned, target_model, target_aliases=target_aliases)
    saw_explicit_target_stance = False
    for st, sub in stances:
        if st == "approve":
            state["stance"] = "approve"
            state["source"] = source_name
            state["quote"] = sub
            state["ts"] = ts
            state["last_approved_batch"] = ["TARGET"]
            state["recent_expensive_denial"] = False
            saw_explicit_target_stance = True
        elif st == "deny":
            state["stance"] = "deny"
            state["source"] = source_name
            state["quote"] = sub
            state["ts"] = ts
            state["last_approved_batch"] = [x for x in state["last_approved_batch"] if x != "TARGET"]
            saw_explicit_target_stance = True

    if saw_explicit_target_stance:
        state["pending_ask_models"] = set()
        state["pending_ask_target"] = False
        return

    other_fams = _mentioned_known_families(cleaned) - target_families
    if other_fams and not _text_matches_candidates(cleaned, target_cands):
        for of in other_fams:
            if any(st == "approve" for st, _ in evaluate_model_stances(cleaned, of)):
                state["last_approved_batch"] = [f"OTHER:{of}"]
                state["recent_expensive_denial"] = False

    # 3. Reply to a pending assistant ask that specifically named models
    if state["pending_ask_models"] or state["pending_ask_target"]:
        mentions_target = _text_matches_candidates(cleaned, target_cands)
        if REPLY_NEGATE_RE.search(cleaned):
            if state["pending_ask_target"]:
                state["stance"] = "deny"
                state["source"] = source_name
                state["quote"] = cleaned
                state["ts"] = ts
            state["pending_ask_models"] = set()
            state["pending_ask_target"] = False
        elif other_fams and not mentions_target:
            state["pending_ask_models"] = set()
            state["pending_ask_target"] = False
        elif AFFIRM_RE.search(cleaned) and state["pending_ask_target"]:
            state["stance"] = "approve"
            state["source"] = "pending_ask_reply"
            state["quote"] = cleaned
            state["ts"] = ts
            state["last_approved_batch"] = ["TARGET"]
            state["recent_expensive_denial"] = False
            state["pending_ask_models"] = set()
            state["pending_ask_target"] = False


_COMM_HUB_URL_RE = re.compile(r"https?://github\.com/[^\s]+/(?:issues|pull)/\d+[^\n]*")
_COMM_HUB_APPROVE_BTN_RE = re.compile(r"文浩批准了这条请求")
_COMM_HUB_REJECT_BTN_RE = re.compile(r"文浩驳回了这条请求")


def _extract_comm_hub_reply_text(body):
    """Isolate actual reply text from real multi-line comm-hub envelopes:
      [文浩 → ...]
      <issue title>
      https://github.com/.../issues/<N>...

      <actual_reply_text>
    So an agent-written issue title naming a model NEVER triggers false approval.
    """
    text = strip_untrusted_markup(body).strip()
    if not text:
        return ""
    m_url = _COMM_HUB_URL_RE.search(text)
    if m_url:
        after = text[m_url.end() :].lstrip("\r\n ")
        return after.strip()
    lines = text.splitlines()
    if len(lines) >= 2 and lines[0].lstrip().startswith("[") and "→" in lines[0]:
        return "\n".join(lines[1:]).strip()
    return text


def _apply_comm_hub_body(
    body,
    raw_text,
    recv_ts,
    target_model,
    target_aliases,
    target_cands,
    target_families,
    state,
    sent_comm_cards,
):
    raw_cleaned = strip_untrusted_markup(body)
    if not raw_cleaned:
        return
    refs = _extract_refs(raw_cleaned) | _extract_refs(raw_text)

    # Card-button notifications (only valid when matched to THIS session's comm_send card)
    if _COMM_HUB_REJECT_BTN_RE.search(raw_cleaned):
        for ref in refs:
            card_text = sent_comm_cards.get(ref)
            if card_text and _text_matches_candidates(card_text, target_cands):
                state["stance"] = "deny"
                state["source"] = "comm_hub"
                state["quote"] = f"{ref}: 文浩驳回了这条请求"
                state["ts"] = recv_ts
                state["last_approved_batch"] = [x for x in state["last_approved_batch"] if x != "TARGET"]
                return
        return
    if _COMM_HUB_APPROVE_BTN_RE.search(raw_cleaned):
        for ref in refs:
            card_text = sent_comm_cards.get(ref)
            if card_text and _text_matches_candidates(card_text, target_cands):
                state["stance"] = "approve"
                state["source"] = "comm_hub"
                state["quote"] = f"{ref}: 文浩批准了这条请求"
                state["ts"] = recv_ts
                state["last_approved_batch"] = ["TARGET"]
                state["recent_expensive_denial"] = False
                return
        return

    cleaned = _extract_comm_hub_reply_text(raw_cleaned)
    if not cleaned:
        return
    stances = evaluate_model_stances(cleaned, target_model, target_aliases=target_aliases)
    saw = False
    for st, sub in stances:
        if st == "approve":
            state["stance"] = "approve"
            state["source"] = "comm_hub"
            state["quote"] = sub
            state["ts"] = recv_ts
            state["last_approved_batch"] = ["TARGET"]
            state["recent_expensive_denial"] = False
            saw = True
        elif st == "deny":
            state["stance"] = "deny"
            state["source"] = "comm_hub"
            state["quote"] = sub
            state["ts"] = recv_ts
            state["last_approved_batch"] = [x for x in state["last_approved_batch"] if x != "TARGET"]
            saw = True
    if saw:
        return
    if is_standalone_revocation(cleaned):
        if "TARGET" in state["last_approved_batch"]:
            state["stance"] = "deny"
            state["source"] = "comm_hub_revocation"
            state["quote"] = cleaned
            state["ts"] = recv_ts
        state["last_approved_batch"] = []
        return

    # Short affirmation matched ONLY to a comm card sent by THIS session naming target model
    stripped_for_affirm = REF_NUM_RE.sub("", cleaned)
    stripped_for_affirm = re.sub(r"^\[[^\]]{1,80}\]\s*", "", stripped_for_affirm).strip()
    if is_short_affirmation(cleaned) or is_short_affirmation(stripped_for_affirm):
        refs = _extract_refs(body) | _extract_refs(raw_text)
        for ref in refs:
            card_text = sent_comm_cards.get(ref)
            if card_text and _text_matches_candidates(card_text, target_cands):
                state["stance"] = "approve"
                state["source"] = "comm_hub"
                state["quote"] = f"{ref}: {cleaned}"
                state["ts"] = recv_ts
                state["last_approved_batch"] = ["TARGET"]
                state["recent_expensive_denial"] = False
                return


def _finalize_state(state, now_ts):
    now = time.time() if now_ts is None else float(now_ts)
    denied_recent = bool(state["recent_expensive_denial"])
    if state["stance"] != "approve":
        reason = "explicitly_denied" if state["stance"] == "deny" else "no_explicit_approval"
        return ApprovalResult(
            approved=False,
            source=state["source"],
            quote=scrub_secrets(state["quote"])[:MAX_AUDIT_QUOTE_CHARS],
            approved_at=_iso_utc(state["ts"]),
            reason=reason,
            denied_recently_expensive=denied_recent,
        )
    ts = state["ts"]
    if ts is None:
        return ApprovalResult(
            approved=False,
            source=state["source"],
            quote=scrub_secrets(state["quote"])[:MAX_AUDIT_QUOTE_CHARS],
            approved_at="",
            reason="approval_missing_timestamp",
            denied_recently_expensive=denied_recent,
        )
    if now - ts > APPROVAL_TTL_SECONDS:
        return ApprovalResult(
            approved=False,
            source=state["source"],
            quote=scrub_secrets(state["quote"])[:MAX_AUDIT_QUOTE_CHARS],
            approved_at=_iso_utc(ts),
            reason="approval_expired",
            denied_recently_expensive=denied_recent,
        )
    if ts > now + FUTURE_SKEW_SECONDS:
        return ApprovalResult(
            approved=False,
            source=state["source"],
            quote=scrub_secrets(state["quote"])[:MAX_AUDIT_QUOTE_CHARS],
            approved_at=_iso_utc(ts),
            reason="approval_future_timestamp",
            denied_recently_expensive=denied_recent,
        )
    return ApprovalResult(
        approved=True,
        source=state["source"],
        quote=scrub_secrets(state["quote"])[:MAX_AUDIT_QUOTE_CHARS],
        approved_at=_iso_utc(ts),
        reason="approved",
        denied_recently_expensive=denied_recent,
    )


def _new_state():
    return {
        "stance": None,
        "source": "",
        "quote": "",
        "ts": None,
        "last_approved_batch": [],
        "pending_ask_models": set(),
        "pending_ask_target": False,
        "recent_expensive_denial": False,
    }


def _verify_claude_transcript(
    transcript_path,
    target_model,
    target_aliases,
    now_ts,
    node_db_path,
    _allow_parent_lookup=True,
):
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return ApprovalResult(approved=False, reason="transcript_missing")
    if not os.path.isfile(transcript_path):
        return ApprovalResult(approved=False, reason="transcript_unreadable")
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return ApprovalResult(approved=False, reason="transcript_unreadable")

    records = []
    first_rec = None
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            if first_rec is None:
                first_rec = obj
            records.append(obj)

    if not records:
        return ApprovalResult(approved=False, reason="transcript_empty")

    # Subagent transcript MUST NOT self-approve; delegate strictly to parent transcript.
    if _record_is_subagent(transcript_path, first_rec):
        if not _allow_parent_lookup:
            return ApprovalResult(approved=False, reason="subagent_parent_missing")
        parent = _find_claude_parent_transcript(transcript_path, first_rec)
        if parent is None:
            return ApprovalResult(approved=False, reason="subagent_parent_missing")
        return _verify_claude_transcript(
            str(parent),
            target_model,
            target_aliases,
            now_ts,
            node_db_path,
            _allow_parent_lookup=False,
        )

    cands = model_approval_candidates(target_model, aliases=target_aliases)
    target_families = {f for f in KNOWN_FAMILY_TOKENS if f in cands}
    state = _new_state()
    ask_user_q_calls = {}
    pending_comm_calls = {}
    sent_comm_cards = {}

    for rec in records:
        if rec.get("isSidechain"):
            continue
        rtype = rec.get("type")
        ts = _parse_timestamp(rec.get("timestamp"))

        # Case 2: queued_command attachment (strictly origin.kind == "human")
        if rtype == "attachment":
            att = rec.get("attachment")
            if isinstance(att, dict) and att.get("type") == "queued_command":
                origin = att.get("origin")
                prompt = att.get("prompt")
                att_ts = _parse_timestamp(rec.get("timestamp") or att.get("timestamp"))
                if isinstance(origin, dict) and origin.get("kind") == "human":
                    if isinstance(prompt, str) and prompt.strip():
                        _apply_turn_to_state(
                            prompt, att_ts, "queued_command", target_model, target_aliases,
                            cands, target_families, state,
                        )
                elif isinstance(prompt, str) and prompt.strip():
                    m_ab = AGENTBUS_ID_RE.search(prompt)
                    if m_ab:
                        ok, body, recv_ts, _ = _verify_agentbus_comm_hub(
                            m_ab.group(1), prompt, node_db_path=node_db_path, now_ts=now_ts,
                        )
                        if ok:
                            _apply_comm_hub_body(
                                body, prompt, recv_ts, target_model, target_aliases,
                                cands, target_families, state, sent_comm_cards,
                            )
            continue

        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")

        if rtype == "assistant" and (role is None or role == "assistant"):
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        tid = block.get("id")
                        tname = str(block.get("name") or "")
                        tinput = block.get("input") if isinstance(block.get("input"), dict) else {}
                        if tid and tname == "AskUserQuestion":
                            qs = tinput.get("questions")
                            ask_user_q_calls[tid] = qs if isinstance(qs, list) else []
                        elif tid and (tname.endswith("comm_send") or tname.endswith("comm_reply")):
                            card_parts = []
                            for k in ("subject", "title", "content", "body", "text", "message", "question", "reply", "ref"):
                                v = tinput.get(k)
                                if isinstance(v, str) and v.strip():
                                    card_parts.append(v)
                            pending_comm_calls[tid] = "\n".join(card_parts)
            text = _extract_plain_text(content)
            if text and ASK_CUE_RE.search(text):
                # NO generic high-cost matcher: assistant must explicitly name specific model(s)!
                mentioned_fams = _mentioned_known_families(text)
                mentions_target = _text_matches_candidates(text, cands)
                if mentioned_fams or mentions_target:
                    state["pending_ask_models"] = mentioned_fams
                    state["pending_ask_target"] = mentions_target
            continue

        if rtype == "user" and (role is None or role == "user"):
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tid = block.get("tool_use_id")
                    tr_text = _extract_tool_result_text(block.get("content"))
                    if DENIAL_MARKER_RE.search(tr_text):
                        state["recent_expensive_denial"] = True
                    if tid in pending_comm_calls:
                        card_text = pending_comm_calls.pop(tid)
                        for ref in _extract_refs(tr_text) | _extract_refs(card_text):
                            sent_comm_cards[ref] = card_text
                    if tid in ask_user_q_calls:
                        qs = ask_user_q_calls.pop(tid)
                        pairs = _parse_ask_tool_result_answers(rec, block, qs)
                        for q_text, a_text in pairs:
                            q_names_target = _text_matches_candidates(q_text, cands)
                            a_stances = evaluate_model_stances(a_text, target_model, target_aliases=target_aliases)
                            decided = False
                            for st, sub in a_stances:
                                if st in ("approve", "deny"):
                                    state["stance"] = st
                                    state["source"] = "ask_user_question"
                                    state["quote"] = f"{q_text} -> {sub}" if q_text else sub
                                    state["ts"] = ts
                                    if st == "approve":
                                        state["last_approved_batch"] = ["TARGET"]
                                        state["recent_expensive_denial"] = False
                                    else:
                                        state["last_approved_batch"] = [x for x in state["last_approved_batch"] if x != "TARGET"]
                                    decided = True
                            if decided:
                                continue
                            a_other_fams = _mentioned_known_families(a_text) - target_families
                            a_names_target = _text_matches_candidates(a_text, cands)
                            if q_names_target:
                                if REPLY_NEGATE_RE.search(a_text) or (a_other_fams and not a_names_target):
                                    state["stance"] = "deny"
                                    state["source"] = "ask_user_question"
                                    state["quote"] = f"{q_text} -> {a_text}"
                                    state["ts"] = ts
                                    state["last_approved_batch"] = [x for x in state["last_approved_batch"] if x != "TARGET"]
                                elif is_short_affirmation(a_text) or (AFFIRM_RE.search(a_text) and not REPLY_NEGATE_RE.search(a_text)):
                                    state["stance"] = "approve"
                                    state["source"] = "ask_user_question"
                                    state["quote"] = f"{q_text} -> {a_text}"
                                    state["ts"] = ts
                                    state["last_approved_batch"] = ["TARGET"]
                                    state["recent_expensive_denial"] = False

            if rec.get("isMeta") or rec.get("isCompactSummary"):
                continue
            plain_text = _extract_plain_text(content)
            if not plain_text:
                continue

            origin = rec.get("origin")
            is_human = isinstance(origin, dict) and origin.get("kind") == "human"
            if is_human:
                m_ab = AGENTBUS_ID_RE.search(plain_text)
                if m_ab and plain_text.lstrip().startswith("[agentbus]"):
                    ok, body, recv_ts, _ = _verify_agentbus_comm_hub(
                        m_ab.group(1), plain_text, node_db_path=node_db_path, now_ts=now_ts,
                    )
                    if ok:
                        _apply_comm_hub_body(
                            body, plain_text, recv_ts, target_model, target_aliases,
                            cands, target_families, state, sent_comm_cards,
                        )
                    continue
                _apply_turn_to_state(
                    plain_text, ts, "human", target_model, target_aliases,
                    cands, target_families, state,
                )
            else:
                m_ab = AGENTBUS_ID_RE.search(plain_text)
                if m_ab:
                    ok, body, recv_ts, _ = _verify_agentbus_comm_hub(
                        m_ab.group(1), plain_text, node_db_path=node_db_path, now_ts=now_ts,
                    )
                    if ok:
                        _apply_comm_hub_body(
                            body, plain_text, recv_ts, target_model, target_aliases,
                            cands, target_families, state, sent_comm_cards,
                        )

    return _finalize_state(state, now_ts)


def has_recent_expensive_denial(transcript_path, *, harness="claude", now_ts=None):
    """Return True if transcript shows a recent expensive-subagent denial without later user approval."""
    if str(harness or "").strip().casefold() != "claude":
        return False
    if not isinstance(transcript_path, str) or not transcript_path.strip() or not os.path.isfile(transcript_path):
        return False
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return False
    denied = False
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
        if rec.get("type") != "user":
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    if DENIAL_MARKER_RE.search(_extract_tool_result_text(b.get("content"))):
                        denied = True
        if denied and not rec.get("isMeta") and not rec.get("isCompactSummary"):
            origin = rec.get("origin")
            if isinstance(origin, dict) and origin.get("kind") == "human":
                txt = strip_untrusted_markup(_extract_plain_text(content))
                if txt and (
                    any(
                        any(st == "approve" for st, _ in evaluate_model_stances(txt, fam))
                        for fam in EXPENSIVE_FAMILIES
                    )
                    or is_short_affirmation(txt)
                ):
                    denied = False
    return denied


def _load_agy_history_displays(transcript_path, history_path=None):
    """Read history.jsonl (single known file) and return set of normalized displays for this conversationId."""
    tp = Path(transcript_path)
    try:
        conv_id = tp.parents[2].name
    except IndexError:
        return set(), False
    if history_path is not None:
        hp = Path(history_path)
    else:
        try:
            hp = tp.parents[4] / "history.jsonl"
        except IndexError:
            return set(), False
    if not hp.is_file():
        return set(), False
    displays = set()
    try:
        with open(hp, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("conversationId") == conv_id:
                    disp = entry.get("display")
                    if isinstance(disp, str) and disp.strip():
                        displays.add(normalize_key(strip_untrusted_markup(disp)))
    except OSError:
        return set(), False
    return displays, True


def _verify_agy_transcript(transcript_path, target_model, target_aliases, now_ts, node_db_path, history_path):
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return ApprovalResult(approved=False, reason="transcript_missing")
    tp = Path(transcript_path)
    sibling_full = tp.parent / "transcript_full.jsonl"
    actual_tp = sibling_full if sibling_full.is_file() else tp
    if not actual_tp.is_file():
        return ApprovalResult(approved=False, reason="transcript_unreadable")
    try:
        with open(actual_tp, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return ApprovalResult(approved=False, reason="transcript_unreadable")

    history_displays, _history_ok = _load_agy_history_displays(str(tp), history_path=history_path)

    cands = model_approval_candidates(target_model, aliases=target_aliases)
    target_families = {f for f in KNOWN_FAMILY_TOKENS if f in cands}
    state = _new_state()
    pending_comm_texts = []
    sent_comm_cards = {}
    pending_ask_q = None

    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = rec.get("type")
        source = rec.get("source")
        ts = _parse_timestamp(rec.get("created_at") or rec.get("timestamp"))
        content = rec.get("content") if isinstance(rec.get("content"), str) else ""

        if rtype == "PLANNER_RESPONSE":
            if content and ASK_CUE_RE.search(content):
                mentioned_fams = _mentioned_known_families(content)
                mentions_target = _text_matches_candidates(content, cands)
                if mentioned_fams or mentions_target:
                    state["pending_ask_models"] = mentioned_fams
                    state["pending_ask_target"] = mentions_target
            for tc in rec.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "")
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                if tname == "call_mcp_tool":
                    srv = str(args.get("ServerName") or "").strip().strip('"')
                    tool = str(args.get("ToolName") or "").strip().strip('"')
                    if "comm" in srv and tool in ("comm_send", "comm_reply"):
                        raw_args = args.get("Arguments")
                        parsed_args = {}
                        if isinstance(raw_args, str):
                            try:
                                parsed_args = json.loads(raw_args)
                            except ValueError:
                                parsed_args = {}
                        elif isinstance(raw_args, dict):
                            parsed_args = raw_args
                        parts = [
                            str(parsed_args.get(k))
                            for k in ("subject", "title", "content", "body", "text", "message", "question", "reply", "ref")
                            if isinstance(parsed_args.get(k), str) and parsed_args.get(k).strip()
                        ]
                        if parts:
                            pending_comm_texts.append("\n".join(parts))
                elif tname == "ask_question":
                    pending_ask_q = _extract_ask_question_text(args)
            continue

        if rtype == "GENERIC":
            if pending_comm_texts and content and (re.search(r'"ref"\s*:', content) or re.search(r"issues/\d+", content)):
                card_text = pending_comm_texts.pop(0)
                for ref in _extract_refs(content) | _extract_refs(card_text):
                    sent_comm_cards[ref] = card_text
            if content and DENIAL_MARKER_RE.search(content):
                state["recent_expensive_denial"] = True
            continue

        if rtype == "SYSTEM_MESSAGE" and source == "SYSTEM":
            m_ab = AGENTBUS_ID_RE.search(content)
            if m_ab:
                ok, body, recv_ts, _ = _verify_agentbus_comm_hub(
                    m_ab.group(1), content, node_db_path=node_db_path, now_ts=now_ts,
                )
                if ok:
                    _apply_comm_hub_body(
                        body, content, recv_ts, target_model, target_aliases,
                        cands, target_families, state, sent_comm_cards,
                    )
            continue

        if rtype == "USER_INPUT" and source == "USER_EXPLICIT":
            unwrapped = strip_untrusted_markup(content)
            if not unwrapped:
                continue
            # Strictly require matching display entry in history.jsonl for this conversationId!
            # agy -p / agy -p --conversation do NOT write history.jsonl rows and are rejected.
            if normalize_key(unwrapped) not in history_displays:
                continue
            if pending_ask_q:
                q_text = pending_ask_q
                pending_ask_q = None
                if _text_matches_candidates(q_text, cands):
                    if REPLY_NEGATE_RE.search(unwrapped):
                        state["stance"] = "deny"
                        state["source"] = "ask_question"
                        state["quote"] = f"{q_text} -> {unwrapped}"
                        state["ts"] = ts
                        state["last_approved_batch"] = [x for x in state["last_approved_batch"] if x != "TARGET"]
                        continue
                    if is_short_affirmation(unwrapped):
                        state["stance"] = "approve"
                        state["source"] = "ask_question"
                        state["quote"] = f"{q_text} -> {unwrapped}"
                        state["ts"] = ts
                        state["last_approved_batch"] = ["TARGET"]
                        state["recent_expensive_denial"] = False
                        continue
            _apply_turn_to_state(
                unwrapped, ts, "human_history_verified", target_model, target_aliases,
                cands, target_families, state,
            )

    return _finalize_state(state, now_ts)


def verify_transcript_approval(
    transcript_path,
    target_model,
    *,
    harness,
    target_aliases=None,
    now_ts=None,
    node_db_path=None,
    history_path=None,
    requested_quote=None,
):
    """Verify explicit human or comm-hub approval for target_model in a harness transcript."""
    h = str(harness or "").strip().casefold()
    if h == "claude":
        return _verify_claude_transcript(
            transcript_path, target_model, target_aliases, now_ts, node_db_path,
        )
    if h == "agy":
        return _verify_agy_transcript(
            transcript_path, target_model, target_aliases, now_ts, node_db_path, history_path,
        )
    if h == "codex":
        return verify_codex_approval(
            target_model,
            requested_quote or "",
            transcript_path=transcript_path,
            target_aliases=target_aliases,
            now_ts=now_ts,
        )
    return ApprovalResult(approved=False, reason="unsupported_harness")


def _find_codex_session_file(thread_id, sessions_dir=None):
    tid = str(thread_id or "").strip()
    if not tid:
        return None
    root = Path(sessions_dir) if sessions_dir is not None else DEFAULT_CODEX_SESSIONS_DIR
    if not root.is_dir():
        return None
    real_root = os.path.normpath(os.path.realpath(str(root)))
    if real_root == "/data" or real_root.startswith("/data/") or real_root == "/shared" or real_root.startswith("/shared/"):
        return None
    matches = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            if fn.endswith(".jsonl") and tid in fn:
                matches.append(Path(dirpath) / fn)
    if not matches:
        return None
    matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return matches[0]


def verify_codex_approval(
    target_model,
    requested_quote,
    *,
    thread_id=None,
    sessions_dir=None,
    transcript_path=None,
    target_aliases=None,
    now_ts=None,
):
    """Verify --user-approval quote against a Codex session JSONL transcript."""
    if not requested_quote or not str(requested_quote).strip():
        return ApprovalResult(approved=False, reason="missing_quote")
    stance = evaluate_approval_quote(requested_quote, target_model, target_aliases=target_aliases)
    if stance != "approve":
        return ApprovalResult(approved=False, reason="quote_not_explicit_approval")

    if transcript_path is not None:
        sf = Path(transcript_path)
    else:
        sf = _find_codex_session_file(thread_id, sessions_dir=sessions_dir)
    if sf is None or not sf.is_file():
        return ApprovalResult(approved=False, reason="codex_session_not_found")

    req_norm = normalize_key(strip_untrusted_markup(requested_quote))
    now = time.time() if now_ts is None else float(now_ts)
    matched_ts = None
    matched_text = None

    try:
        with open(sf, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                rtype = rec.get("type")
                payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                text = ""
                if rtype == "response_item":
                    if payload.get("type") != "message" or payload.get("role") != "user":
                        continue
                    prov = payload.get("provenance") or rec.get("provenance")
                    if isinstance(prov, dict) and prov.get("type") not in ("user", "user.text"):
                        continue
                    icm = payload.get("internal_chat_message_metadata_passthrough")
                    item_meta = icm.get("content_item_metadata") if isinstance(icm, dict) and isinstance(icm.get("content_item_metadata"), list) else None
                    item_kinds = icm.get("content_item_kinds") if isinstance(icm, dict) and isinstance(icm.get("content_item_kinds"), list) else None
                    allowed_kinds = {"user", "user_message", "user_text", "input_text", "text"}
                    allowed_provs = {"user", "user.text"}
                    content = payload.get("content")
                    if isinstance(content, list):
                        parts = []
                        for idx, b in enumerate(content):
                            if not (isinstance(b, dict) and b.get("type") in ("input_text", "text") and isinstance(b.get("text"), str)):
                                continue
                            if item_meta is not None and idx < len(item_meta) and isinstance(item_meta[idx], dict):
                                m_prov = item_meta[idx].get("provenance")
                                if isinstance(m_prov, dict) and m_prov.get("type") not in allowed_provs:
                                    continue
                            if item_kinds is not None and idx < len(item_kinds) and item_kinds[idx] is not None:
                                if str(item_kinds[idx]).strip().casefold() not in allowed_kinds:
                                    continue
                            parts.append(b["text"])
                        text = "\n".join(parts)
                    elif isinstance(content, str):
                        skip_str = False
                        if item_meta and isinstance(item_meta[0], dict):
                            m_prov = item_meta[0].get("provenance")
                            if isinstance(m_prov, dict) and m_prov.get("type") not in allowed_provs:
                                skip_str = True
                        if item_kinds and item_kinds[0] is not None and str(item_kinds[0]).strip().casefold() not in allowed_kinds:
                            skip_str = True
                        text = "" if skip_str else content
                elif rtype == "event_msg" and payload.get("type") == "user_message":
                    msg = payload.get("message")
                    text = msg if isinstance(msg, str) else ""
                else:
                    continue

                cleaned = strip_untrusted_markup(text)
                if not cleaned:
                    continue
                low_clean = cleaned.casefold()
                if "[agentbus]" in low_clean or "comm-hub" in low_clean or "message body begins" in low_clean:
                    continue
                if req_norm in normalize_key(cleaned):
                    ts = _parse_timestamp(rec.get("timestamp") or payload.get("timestamp"))
                    if ts is None:
                        continue
                    if evaluate_approval_quote(cleaned, target_model, target_aliases=target_aliases) == "approve":
                        matched_ts = ts
                        matched_text = cleaned
    except OSError:
        return ApprovalResult(approved=False, reason="codex_session_unreadable")

    if matched_ts is None:
        return ApprovalResult(approved=False, reason="quote_not_in_codex_transcript")
    if now - matched_ts > APPROVAL_TTL_SECONDS:
        return ApprovalResult(
            approved=False,
            source="codex_transcript",
            quote=scrub_secrets(matched_text)[:MAX_AUDIT_QUOTE_CHARS],
            approved_at=_iso_utc(matched_ts),
            reason="approval_expired",
        )
    if matched_ts > now + FUTURE_SKEW_SECONDS:
        return ApprovalResult(
            approved=False,
            source="codex_transcript",
            quote=scrub_secrets(matched_text)[:MAX_AUDIT_QUOTE_CHARS],
            approved_at=_iso_utc(matched_ts),
            reason="approval_future_timestamp",
        )
    return ApprovalResult(
        approved=True,
        source="codex_transcript",
        quote=scrub_secrets(matched_text)[:MAX_AUDIT_QUOTE_CHARS],
        approved_at=_iso_utc(matched_ts),
        reason="approved",
    )


def verify_comm_hub_sig(
    sig_obj,
    *,
    pubkey_path=None,
    expected_repo=None,
    expected_issue=None,
    target_model=None,
    target_aliases=None,
    comment_body=None,
    namespace="comm-wenhao-reply@pathtrove",
    now_ts=None,
):
    """Offline ed25519 verifier for cross-session comm hub_sig comments.

    Enforces:
    - rejects unsigned comments or invalid signatures
    - rejects v == 2 / subject.kind == "github_pr" (approve_pr signatures)
    - rejects wrong repo/issue
    - rejects expired (>24h) or missing timestamp
    - rejects any signature whose signed payload lacks text_sha256 binding
      to comment_body explicitly approving target_model
    """
    if not isinstance(sig_obj, dict):
        return False, "unsigned"
    signature = sig_obj.get("sig") or sig_obj.get("signature")
    payload = sig_obj.get("payload")
    if not isinstance(signature, str) or not signature.strip():
        return False, "unsigned"
    if not isinstance(payload, dict):
        return False, "missing_payload"

    if payload.get("v") == 2:
        return False, "rejected_v2_signature"
    subject = payload.get("subject")
    if isinstance(subject, dict) and subject.get("kind") == "github_pr":
        return False, "rejected_github_pr_signature"

    if expected_repo is not None and str(payload.get("repo") or "").strip() != str(expected_repo).strip():
        return False, "repo_mismatch"
    if expected_issue is not None and str(payload.get("issue") or "").strip() != str(expected_issue).strip():
        return False, "issue_mismatch"

    ts = _parse_timestamp(payload.get("at") or payload.get("signed_at") or payload.get("timestamp"))
    if ts is None:
        return False, "missing_timestamp"
    now = time.time() if now_ts is None else float(now_ts)
    if now - ts > APPROVAL_TTL_SECONDS or ts > now + FUTURE_SKEW_SECONDS:
        return False, "signature_expired"

    text_sha = payload.get("text_sha256")
    if not isinstance(text_sha, str) or not text_sha.strip():
        return False, "missing_text_sha256"
    if comment_body is None:
        return False, "missing_comment_body"
    actual_sha = hashlib.sha256(str(comment_body).encode("utf-8")).hexdigest()
    if text_sha.strip().casefold() != actual_sha.casefold():
        return False, "text_sha256_mismatch"

    if target_model is not None:
        stance = evaluate_approval_quote(str(comment_body), target_model, target_aliases=target_aliases)
        if stance != "approve":
            return False, "body_does_not_approve_model"

    pk = Path(pubkey_path) if pubkey_path is not None else DEFAULT_COMM_PUBKEY
    if not pk.is_file():
        return False, "pubkey_missing"
    try:
        pub_line = pk.read_text(encoding="utf-8").strip()
    except OSError:
        return False, "pubkey_unreadable"
    if not pub_line:
        return False, "pubkey_empty"

    canonical_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    try:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            allowed = td_path / "allowed_signers"
            allowed.write_text(f"comm-hub {pub_line}\n", encoding="utf-8")
            sig_file = td_path / "msg.sig"
            sig_file.write_text(signature.strip() + "\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    "ssh-keygen",
                    "-Y",
                    "verify",
                    "-f",
                    str(allowed),
                    "-I",
                    "comm-hub",
                    "-n",
                    str(namespace or "comm-wenhao-reply@pathtrove"),
                    "-s",
                    str(sig_file),
                ],
                input=canonical_payload,
                capture_output=True,
                timeout=5,
            )
    except (OSError, subprocess.SubprocessError):
        return False, "verify_exec_failed"
    if proc.returncode != 0:
        return False, "invalid_signature"
    return True, "ok"


def append_approval_audit(
    *,
    program,
    model,
    quote,
    approved_at,
    source,
    host=None,
    audit_path=None,
):
    """Write a sanitized JSONL audit record (NEVER logs raw command line, env vars, or keys)."""
    dest = Path(audit_path) if audit_path is not None else DEFAULT_AUDIT_LOG
    entry = {
        "timestamp": _iso_utc(time.time()),
        "host": str(host or socket.gethostname() or "unknown"),
        "program": str(program or "unknown"),
        "model": str(model or ""),
        "quote": scrub_secrets(str(quote or ""))[:MAX_AUDIT_QUOTE_CHARS],
        "approved_at": str(approved_at or ""),
        "source": str(source or ""),
    }
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(dest.parent, 0o700)
        except OSError:
            pass
        with open(dest, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False
