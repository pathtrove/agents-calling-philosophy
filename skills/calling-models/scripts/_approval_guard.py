"""Shared stdlib-only approval verification adapter and audit logger.

Delegates consent verification (transcript parsing, provenance checks, comm-hub
relay verification, Codex quote verification, TTL, and semantic judgement) to the
sibling/installed `comm` plugin via `python3 <comm_root>/comm/verify_approval.py consent`.

Imported by:
- hooks/guard_expensive_subagent.py (Claude Code Agent/Task PreToolUse)
- hooks/guard_cli_command.py (Claude Code & AGY CLI/MCP PreToolUse)
- skills/calling-models/scripts/llm-call.py (API client ask_first gate)

No third-party dependencies, no environment bypass switches.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from typing import Optional
import unicodedata

APPROVAL_TTL_SECONDS = 24 * 3600
DEFAULT_CONSENT_TIMEOUT_S = 15.0
MIN_CONSENT_TIMEOUT_S = 2.0
MAX_CONSENT_TIMEOUT_S = 15.0
MAX_AUDIT_QUOTE_CHARS = 200

DEFAULT_AUDIT_LOG = Path.home() / ".agents" / "audit" / "ask-first-approvals.jsonl"

CHEAP_EXACT = {
    "haiku",
    "deepseek",
    "deepseek-flash",
    "helium",
    "flash",
    "luna",
    "gpt-6-luna",
    "auto-free/deepseek-flash",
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

_CHANNEL_PREFIX_SLASH_RE = re.compile(
    r"(?<![a-z0-9])(?:" + "|".join(re.escape(p) for p in sorted(CHANNEL_PREFIX_NAMES)) + r")/",
    re.I | re.ASCII,
)

# Untrusted / injected markup stripping (handles Claude Code closing tags with id="...")
_STRIP_BLOCK_RES = (
    re.compile(r"<pasted_content\b[^>]*>.*?(?:</pasted_content(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<system-reminder\b[^>]*>.*?(?:</system-reminder(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<CONTEXT_SUMMARY\b[^>]*>.*?(?:</CONTEXT_SUMMARY(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<ADDITIONAL_METADATA\b[^>]*>.*?(?:</ADDITIONAL_METADATA(?:\s+[^>]*)?>|$)", re.S | re.I),
    re.compile(r"<USER_SETTINGS_CHANGE\b[^>]*>.*?(?:</USER_SETTINGS_CHANGE(?:\s+[^>]*)?>|$)", re.S | re.I),
)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST\b[^>]*>(.*?)</USER_REQUEST>", re.S | re.I)

# Single offline fallback for standalone quote-only calls when comm is unavailable.
_EXACT_AGREE_RE = re.compile(r"^同意用\s*(.+)$", re.I)

DENIAL_MARKER_RE = re.compile(r"已拦截：当前会话中用户未点名或同意使用高价模型")
DENIAL_MODEL_RE = re.compile(r"已拦截：当前会话中用户未点名或同意使用高价模型（([^）]+)）")

_SEMVER_RE = re.compile(r"^v?(\d+(?:\.\d+)*)$")

_FALLBACK_GATED_PREFIXES = (
    "suige/",
    "fh/",
    "zzz/",
    "auto-interactive/",
    "auto-batch/",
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

_COMM_ERR_REASONS = {
    "comm_unavailable": "comm_unavailable（未找到支持 consent 的 comm 插件，请升级到 >=0.5.54）",
    "comm_timeout": "comm_timeout（调用 comm consent 超时）",
    "comm_exec_failed": "comm_exec_failed（无法启动 comm verify_approval.py）",
    "comm_empty_output": "comm_empty_output（comm consent 未返回输出）",
    "comm_invalid_json": "comm_invalid_json（comm consent 返回非 JSON）",
}

_ROUTES_MOD = None


@dataclass
class ApprovalResult:
    approved: bool
    source: str = ""
    quote: str = ""
    approved_at: str = ""
    reason: str = ""
    denied_recently_expensive: bool = False
    jev_model: str = ""
    jev_scores: Optional[dict] = None
    ask: str = ""
    quote_reads_as: str = ""


def _routes():
    """Load routes.py beside this script (works under python3 -I)."""
    global _ROUTES_MOD
    if _ROUTES_MOD is not None:
        return _ROUTES_MOD
    import importlib.util
    mod = sys.modules.get("agents_routes") or sys.modules.get("routes")
    if mod is not None and hasattr(mod, "cpa_base_url"):
        _ROUTES_MOD = mod
        return mod
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "routes.py")
    spec = importlib.util.spec_from_file_location("agents_routes", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["agents_routes"] = module
    spec.loader.exec_module(module)
    _ROUTES_MOD = module
    return module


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


def is_known_direct_fallback_model(model):
    """Return True ONLY for known direct/free models when /tools-status is unreachable."""
    raw = str(model or "").strip().casefold()
    if not raw:
        return False
    if raw.startswith(_FALLBACK_GATED_PREFIXES) or raw.startswith("boyue/"):
        return False
    tail = raw.rsplit("/", 1)[-1]
    norm_raw = re.sub(r"[\s_]+", "-", normalize_for_match(raw)).strip("-")
    norm_tail = re.sub(r"[\s_]+", "-", normalize_for_match(tail)).strip("-")
    if norm_tail == "haiku" or norm_tail.startswith("claude-haiku-"):
        return True
    if norm_tail in ("luna", "gpt-6-luna") or norm_raw in ("luna", "gpt-6-luna"):
        return True
    if norm_tail in ("helium", "gemini-helium") or norm_tail.startswith("gemini-helium-"):
        return True
    if norm_tail == "deepseek-flash" or norm_raw in (
        "deepseek-flash",
        "wb/deepseek-flash",
        "yf/deepseek-flash",
        "auto-free/deepseek-flash",
        "pj-lab/deepseek-flash",
    ):
        return True
    return False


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


def _load_cached_harnesses_payload():
    """Best-effort disk-cache read (ZERO network calls) for host alias normalization."""
    try:
        rt = _routes()
        if rt.status_no_cache():
            return None
        cpath = rt.status_cache_path("harnesses")
        if not os.path.isfile(cpath):
            return None
        with open(cpath, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        payload = obj.get("payload") if isinstance(obj, dict) else None
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def _build_host_alias_map(harnesses_payload=None):
    hp = harnesses_payload if isinstance(harnesses_payload, dict) else _load_cached_harnesses_payload()
    mapping = {}
    if isinstance(hp, dict) and isinstance(hp.get("host_aliases"), dict):
        for k, v in hp["host_aliases"].items():
            if not isinstance(k, str) or not k.strip():
                continue
            k_low = k.strip().casefold()
            if isinstance(v, list):
                # Primary /tools-status/harnesses format: {canonical: [alias1, alias2, ...]}
                mapping[k_low] = k_low
                for alias in v:
                    if isinstance(alias, str) and alias.strip():
                        mapping[alias.strip().casefold()] = k_low
            elif isinstance(v, str) and v.strip():
                # Alternate format: {alias: canonical}
                c_low = v.strip().casefold()
                mapping[k_low] = c_low
                mapping.setdefault(c_low, c_low)
    return mapping


def _alias_lookup(raw_val, amap):
    h = str(raw_val or "").strip()
    if not h:
        return ""
    if "@" in h:
        h = h.rsplit("@", 1)[1].strip()
    h_low = h.casefold()
    if h_low in amap:
        return amap[h_low]
    short = h_low.split(".", 1)[0]
    if short in amap:
        return amap[short]
    return h_low


def _known_harnesses_hosts(harnesses_payload, amap):
    known = set(amap.values())
    hp = harnesses_payload if isinstance(harnesses_payload, dict) else _load_cached_harnesses_payload()
    if isinstance(hp, dict) and isinstance(hp.get("harnesses"), list):
        for item in hp["harnesses"]:
            if isinstance(item, dict) and isinstance(item.get("host"), str) and item["host"].strip():
                h_low = item["host"].strip().casefold()
                known.add(amap.get(h_low, h_low))
    return known


def detect_local_host(harnesses_payload=None):
    """Dynamically detect and normalize local hostname (zero hardcoded private machine names)."""
    amap = _build_host_alias_map(harnesses_payload)
    resolved = ""
    env_host = os.environ.get("AGENTS_HOST", "").strip()
    if env_host:
        resolved = _alias_lookup(env_host, amap)
    if not resolved:
        inst_host = os.environ.get("CLAUDE_INSTANCE_NAME", "").strip()
        if inst_host:
            resolved = _alias_lookup(inst_host, amap)
    try:
        raw_host = socket.gethostname().strip()
    except OSError:
        raw_host = ""
    if not resolved and raw_host:
        raw_low = raw_host.casefold()
        if raw_low in amap:
            resolved = amap[raw_low]
        else:
            short = raw_low.split(".", 1)[0]
            if short in amap:
                resolved = amap[short]
    known = _known_harnesses_hosts(harnesses_payload, amap) if not resolved else set()
    if not resolved and sys.platform == "darwin":
        for cand in ("darwin", "mac", "macos"):
            if cand in amap:
                resolved = amap[cand]
                break
        if not resolved:
            for kh in sorted(known):
                if re.match(r"^(?:darwin|mac(?:os|mini|book|studio|pro)?)(?:$|[-_0-9])", kh):
                    resolved = kh
                    break
    if not resolved:
        try:
            proc_ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
            if "microsoft" in proc_ver.casefold():
                resolved = amap.get("wsl", "wsl")
        except OSError:
            pass
    if not resolved:
        try:
            home_name = Path.home().name.strip().casefold()
        except Exception:
            home_name = ""
        if home_name:
            if home_name in amap:
                resolved = amap[home_name]
            elif home_name in known:
                resolved = home_name
    if not resolved:
        resolved = raw_host.split(".", 1)[0].casefold() if raw_host else "unknown"
    return resolved


def normalize_host(raw_host, harnesses_payload=None):
    if not raw_host or not str(raw_host).strip():
        return detect_local_host(harnesses_payload)
    return _alias_lookup(raw_host, _build_host_alias_map(harnesses_payload))


# ---------------------------------------------------------------------------
# Timestamp & tool_result helpers
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Offline exact-sentence fallback (standalone quote ONLY when comm unavailable)
# ---------------------------------------------------------------------------

def _dedupe_aliases(target_aliases):
    out = []
    seen = set()
    if not target_aliases:
        return out
    for item in target_aliases:
        if not isinstance(item, str):
            continue
        s = item.strip()
        if not s:
            continue
        k = s.casefold()
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _own_aliases(model, aliases):
    """Drop aliases that mention a different known model family than `model`."""
    tail_norm = normalize_for_match(str(model or "").rsplit("/", 1)[-1])
    model_fams = {f for f in KNOWN_FAMILY_TOKENS if FAMILY_PATTERNS[f].search(tail_norm)}
    if not model_fams:
        return list(aliases)
    out = []
    for a in aliases:
        a_norm = normalize_for_match(a)
        a_fams = {f for f in KNOWN_FAMILY_TOKENS if FAMILY_PATTERNS[f].search(a_norm)}
        if not a_fams or (a_fams & model_fams):
            out.append(a)
    return out


def _named_tokens(model, aliases):
    m = str(model or "").strip()
    out = {normalize_for_match(m)} if m else set()
    tail = normalize_for_match(m.rsplit("/", 1)[-1])
    if m:
        out |= {f for f in KNOWN_FAMILY_TOKENS if FAMILY_PATTERNS[f].search(tail)}
    for raw in [tail] + [y for a in _own_aliases(m, aliases) for y in (normalize_for_match(a), normalize_for_match(a.rsplit("/", 1)[-1]))]:
        if raw and not is_generic_approval_token(raw):
            out.add(raw)
    return out


def exact_agree_match(text, target_model, target_aliases=None):
    """Full-sentence `同意用 <model>` matcher mirroring comm/consent.py `exact()`.

    Does NOT accept short `用 <model>`. Rejects generic tokens and requires the full
    model string when `target_model` includes a channel prefix and the quote mentions
    a channel prefix.
    """
    cleaned = strip_untrusted_markup(text).strip("`\"'“”‘’「」『』 \t\r\n")
    if not cleaned:
        return False
    m = _EXACT_AGREE_RE.match(re.sub(r"[。！？!.]+$", "", cleaned).strip())
    if not m:
        return False
    x = normalize_for_match(m.group(1).strip().strip("`\"'“”‘’「」『』"))
    if not x or is_generic_approval_token(x):
        return False
    model = str(target_model or "").strip()
    if x not in _named_tokens(model, _dedupe_aliases(target_aliases)):
        return False
    if "/" in model and _CHANNEL_PREFIX_SLASH_RE.search(cleaned):
        if model.casefold() not in cleaned.casefold():
            return False
    return True


# ---------------------------------------------------------------------------
# comm consent discovery and IPC adapter
# ---------------------------------------------------------------------------

def _has_comm_consent(root):
    p = Path(root)
    return (p / "comm" / "verify_approval.py").is_file() and (p / "comm" / "consent.py").is_file()


def _semver_tuple(name):
    m = _SEMVER_RE.fullmatch(str(name or "").strip())
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _best_semver_comm_dir(parent_dirs):
    best_ver = None
    best_path = None
    for d in parent_dirs:
        if not d.is_dir():
            continue
        ver = _semver_tuple(d.name)
        if ver is None or not _has_comm_consent(d):
            continue
        if best_ver is None or ver > best_ver:
            best_ver = ver
            best_path = d
    return best_path


def discover_comm_root(agents_root=None):
    """Locate a `comm` plugin root containing both comm/verify_approval.py and comm/consent.py.

    Order:
    1. Sibling plugin dir: <agents_root>/../comm
    2. ~/.claude/plugins/installed_plugins.json entry whose key starts with `comm@`
    3. ~/.claude/plugins/cache/*/comm/<ver> (highest numeric semver with consent.py)
    4. ~/.codex/plugins/cache/*/comm/<ver> (highest numeric semver with consent.py)
    5. ~/.gemini/config/plugins/comm
    """
    base = Path(agents_root) if agents_root is not None else Path(__file__).resolve().parents[3]
    sibling = base.resolve().parent / "comm"
    if _has_comm_consent(sibling):
        return sibling

    home = Path.home()
    installed_json = home / ".claude" / "plugins" / "installed_plugins.json"
    if installed_json.is_file():
        try:
            data = json.loads(installed_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            plugins = data.get("plugins") if isinstance(data.get("plugins"), dict) else data
            candidates = []
            for key, val in plugins.items():
                if not isinstance(key, str) or not key.startswith("comm@"):
                    continue
                entries = val if isinstance(val, list) else ([val] if isinstance(val, dict) else [])
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    ip = entry.get("installPath")
                    if not isinstance(ip, str) or not ip.strip():
                        continue
                    p = Path(ip.strip())
                    if _has_comm_consent(p):
                        ver = _semver_tuple(entry.get("version")) or _semver_tuple(p.name) or ()
                        candidates.append((ver, p))
            if candidates:
                candidates.sort(key=lambda item: item[0], reverse=True)
                return candidates[0][1]

    for cache_root in (
        home / ".claude" / "plugins" / "cache",
        home / ".codex" / "plugins" / "cache",
    ):
        if not cache_root.is_dir():
            continue
        ver_dirs = []
        try:
            for market in cache_root.iterdir():
                comm_dir = market / "comm"
                if comm_dir.is_dir():
                    for child in comm_dir.iterdir():
                        if child.is_dir():
                            ver_dirs.append(child)
        except OSError:
            continue
        hit = _best_semver_comm_dir(ver_dirs)
        if hit is not None:
            return hit

    gemini_comm = home / ".gemini" / "config" / "plugins" / "comm"
    if _has_comm_consent(gemini_comm):
        return gemini_comm
    return None


def _clamp_timeout_s(timeout_s):
    try:
        val = float(timeout_s) if timeout_s is not None else DEFAULT_CONSENT_TIMEOUT_S
    except (TypeError, ValueError):
        val = DEFAULT_CONSENT_TIMEOUT_S
    return max(MIN_CONSENT_TIMEOUT_S, min(MAX_CONSENT_TIMEOUT_S, val))


def _format_comm_err(err):
    if err in _COMM_ERR_REASONS:
        return _COMM_ERR_REASONS[err]
    if err and err.startswith("comm_rc_"):
        return f"{err}（comm 版本过旧或执行异常，请升级到 >=0.5.54）"
    return err or "comm_unavailable"


def _call_comm_consent(req_dict, *, timeout_s=DEFAULT_CONSENT_TIMEOUT_S, comm_root=None):
    """Invoke `<comm_root>/comm/verify_approval.py consent` over stdin/stdout JSON.

    Returns (resp_dict, None) on success or (None, err_code) when comm is unavailable/failed.
    When `comm_root` is None, discovery requires both verify_approval.py and consent.py.
    When `comm_root` is explicitly supplied, only verify_approval.py is checked so older
    comm releases (exit code 2) fail closed cleanly.
    """
    root = Path(comm_root) if comm_root is not None else discover_comm_root()
    if root is None:
        return None, "comm_unavailable"
    verify_script = root / "comm" / "verify_approval.py"
    if not verify_script.is_file():
        return None, "comm_unavailable"

    eff_timeout = _clamp_timeout_s(timeout_s)
    payload = dict(req_dict)
    payload["timeout_s"] = eff_timeout

    try:
        proc = subprocess.run(
            [sys.executable, str(verify_script), "consent"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=eff_timeout + 2.0,
        )
    except subprocess.TimeoutExpired:
        return None, "comm_timeout"
    except (OSError, subprocess.SubprocessError):
        return None, "comm_exec_failed"

    if proc.returncode != 0:
        return None, f"comm_rc_{proc.returncode}"

    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None, "comm_empty_output"
    try:
        obj = json.loads(lines[-1])
    except ValueError:
        return None, "comm_invalid_json"
    if not isinstance(obj, dict):
        return None, "comm_invalid_json"
    return obj, None


def _result_from_comm(resp):
    consent_val = str(resp.get("consent") or "").strip().casefold()
    scores = resp.get("scores") if isinstance(resp.get("scores"), dict) else None
    return ApprovalResult(
        approved=(consent_val == "yes"),
        source=str(resp.get("source") or ""),
        quote=str(resp.get("quote") or ""),
        approved_at=str(resp.get("at") or ""),
        reason=str(resp.get("why") or consent_val or "unsure"),
        jev_model=str(resp.get("jev_model") or ""),
        jev_scores=scores,
        ask=str(resp.get("ask") or ""),
        quote_reads_as=str(resp.get("quote_reads_as") or ""),
    )


def verify_transcript_approval(
    transcript_path,
    target_model,
    *,
    harness="claude",
    target_aliases=None,
    conversation_id=None,
    machine="",
    purpose="",
    timeout_s=None,
    comm_root=None,
):
    """Verify approval in a Claude Code or AGY transcript via `comm` consent (fail-closed)."""
    model = str(target_model or "").strip()
    if not model:
        return ApprovalResult(approved=False, reason="missing_target_model")
    req = {
        "harness": str(harness or "claude").strip().casefold(),
        "model": model,
        "names": _dedupe_aliases(target_aliases),
    }
    if transcript_path:
        req["transcript"] = str(transcript_path)
    if conversation_id and str(conversation_id).strip():
        req["session"] = str(conversation_id).strip()
    if not req.get("transcript") and not req.get("session"):
        return ApprovalResult(approved=False, reason="missing_transcript_or_session（找不到会话记录）")
    if machine and str(machine).strip():
        req["machine"] = str(machine).strip()
    if purpose and str(purpose).strip():
        req["purpose"] = str(purpose).strip()

    resp, err = _call_comm_consent(req, timeout_s=timeout_s, comm_root=comm_root)
    if err is not None:
        return ApprovalResult(approved=False, reason=_format_comm_err(err))
    return _result_from_comm(resp)


def verify_codex_approval(
    target_model,
    approval_quote,
    *,
    thread_id=None,
    transcript_path=None,
    target_aliases=None,
    machine="",
    purpose="",
    timeout_s=None,
    comm_root=None,
):
    """Verify a Codex approval quote against its session log via `comm` consent (fail-closed)."""
    model = str(target_model or "").strip()
    quote = str(approval_quote or "").strip()
    if not model:
        return ApprovalResult(approved=False, reason="missing_target_model")
    req = {
        "harness": "codex",
        "model": model,
        "names": _dedupe_aliases(target_aliases),
        "quote": quote,
    }
    if thread_id and str(thread_id).strip():
        req["session"] = str(thread_id).strip()
    if transcript_path:
        req["transcript"] = str(transcript_path)
    if not req.get("session") and not req.get("transcript"):
        return ApprovalResult(approved=False, reason="missing_codex_session（找不到 Codex 会话记录）")
    if machine and str(machine).strip():
        req["machine"] = str(machine).strip()
    if purpose and str(purpose).strip():
        req["purpose"] = str(purpose).strip()

    resp, err = _call_comm_consent(req, timeout_s=timeout_s, comm_root=comm_root)
    if err is not None:
        return ApprovalResult(approved=False, reason=_format_comm_err(err))
    return _result_from_comm(resp)


def evaluate_approval_quote_detail(
    approval_quote,
    target_model,
    *,
    target_aliases=None,
    machine="",
    purpose="",
    timeout_s=None,
    comm_root=None,
):
    """Evaluate a standalone quote (no transcript/session) via `comm` consent `quote_reads_as`.

    When `comm` is unavailable, falls back ONLY to full-sentence `同意用 <model>`.
    """
    quote = str(approval_quote or "").strip()
    model = str(target_model or "").strip()
    if not quote:
        return ApprovalResult(approved=False, reason="empty_quote")
    if not model:
        return ApprovalResult(approved=False, reason="missing_target_model")

    req = {
        "harness": "claude",  # comm/consent.py validates harness before entering _quoted()
        "quote": quote,
        "model": model,
        "names": _dedupe_aliases(target_aliases),
    }
    if machine and str(machine).strip():
        req["machine"] = str(machine).strip()
    if purpose and str(purpose).strip():
        req["purpose"] = str(purpose).strip()

    resp, err = _call_comm_consent(req, timeout_s=timeout_s, comm_root=comm_root)
    if err is None:
        quote_reads_as = str(resp.get("quote_reads_as") or "").strip().casefold()
        scores = resp.get("scores") if isinstance(resp.get("scores"), dict) else None
        if quote_reads_as == "yes":
            return ApprovalResult(
                approved=True,
                reason="原话语义匹配（原话未核对会话记录）",
                quote=str(resp.get("quote") or quote),
                approved_at=_iso_utc(time.time()),
                source="quote_unverified",
                jev_model=str(resp.get("jev_model") or ""),
                jev_scores=scores,
                ask=str(resp.get("ask") or ""),
                quote_reads_as=quote_reads_as,
            )
        base_why = str(resp.get("why") or "quote_rejected")
        reason = f"{base_why}（quote_reads_as={quote_reads_as}）" if quote_reads_as else base_why
        return ApprovalResult(
            approved=False,
            reason=reason,
            quote=str(resp.get("quote") or quote),
            source="quote_unverified",
            jev_model=str(resp.get("jev_model") or ""),
            jev_scores=scores,
            ask=str(resp.get("ask") or ""),
            quote_reads_as=quote_reads_as,
        )

    if exact_agree_match(quote, model, target_aliases):
        return ApprovalResult(
            approved=True,
            source="quote_offline_exact",
            quote=strip_untrusted_markup(quote)[:MAX_AUDIT_QUOTE_CHARS],
            approved_at=_iso_utc(time.time()),
            reason="原话离线整句匹配（原话未核对会话记录）",
        )
    return ApprovalResult(approved=False, reason=_format_comm_err(err))


def evaluate_approval_quote(
    approval_quote,
    target_model,
    *,
    target_aliases=None,
    machine="",
    purpose="",
    timeout_s=None,
    comm_root=None,
):
    """Return `(approved, reason)` wrapper over `evaluate_approval_quote_detail`."""
    res = evaluate_approval_quote_detail(
        approval_quote,
        target_model,
        target_aliases=target_aliases,
        machine=machine,
        purpose=purpose,
        timeout_s=timeout_s,
        comm_root=comm_root,
    )
    return res.approved, res.reason


def _is_potential_human_record(rec):
    """True if a non-sidechain transcript record could carry human approval input."""
    if not isinstance(rec, dict) or rec.get("isSidechain") is True:
        return False
    rtype = rec.get("type")
    if rtype == "attachment":
        return True
    if rtype != "user":
        return False
    msg = rec.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str) and content.strip():
        return True
    tur = rec.get("toolUseResult")
    if isinstance(tur, dict) and bool(tur.get("answers")):
        return True
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                return True
            txt = _extract_tool_result_text(block.get("content"))
            if "User has answered" in txt or "[agentbus]" in txt:
                return True
    return False


def has_recent_expensive_denial(
    transcript_path,
    *,
    harness="claude",
    now_ts=None,
    timeout_s=None,
    comm_root=None,
):
    """Return True if a Claude transcript has a recent expensive-model denial not cleared afterward.

    Fast-path (ZERO `comm` subprocess calls):
    - No denial marker within 24h -> False
    - No subsequent `user` / `attachment` JSON lines after last denial -> True
    - Empty denied model -> True
    Otherwise slices only lines strictly after the last denial into a temp file with the
    same basename (preserving `sessionId` on the first sliced line if missing) and delegates
    verification to `verify_transcript_approval`.
    """
    if str(harness or "").strip().casefold() != "claude":
        return False
    if not transcript_path or not os.path.isfile(str(transcript_path)):
        return False

    try:
        with open(str(transcript_path), "r", encoding="utf-8", errors="replace") as fh:
            raw_lines = fh.readlines()
    except OSError:
        return False

    now = time.time() if now_ts is None else float(now_ts)
    first_session_id = ""
    parsed_lines = []
    denials = []

    for idx, raw in enumerate(raw_lines):
        rec = None
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                rec = obj
        except ValueError:
            rec = None
        parsed_lines.append((raw, rec))
        if rec is None or rec.get("isSidechain") is True:
            continue
        if not first_session_id and isinstance(rec.get("sessionId"), str) and rec["sessionId"].strip():
            first_session_id = rec["sessionId"].strip()
        if rec.get("type") != "user":
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        for block in msg["content"]:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            txt = _extract_tool_result_text(block.get("content"))
            if DENIAL_MARKER_RE.search(txt):
                m_mod = DENIAL_MODEL_RE.search(txt)
                denied_model = m_mod.group(1).strip() if m_mod else ""
                ts = _parse_timestamp(rec.get("timestamp"))
                denials.append((idx, ts, denied_model))

    recent_denials = [
        d for d in denials
        if d[1] is None or (0 <= now - d[1] <= APPROVAL_TTL_SECONDS)
    ]
    if not recent_denials:
        return False

    last_denial_idx, last_denial_ts, denied_model = recent_denials[-1]
    after_items = parsed_lines[last_denial_idx + 1:]
    if not any(_is_potential_human_record(rec) for _, rec in after_items):
        return True
    if not denied_model:
        return True

    basename = os.path.basename(str(transcript_path))
    with tempfile.TemporaryDirectory() as td:
        slice_path = Path(td) / basename
        injected = False
        out_lines = []
        for raw, rec in after_items:
            if not raw.strip():
                continue
            if isinstance(rec, dict) and rec.get("isSidechain") is True:
                continue
            if rec is not None and not injected:
                injected = True
                if first_session_id and not rec.get("sessionId"):
                    rec_copy = dict(rec)
                    rec_copy["sessionId"] = first_session_id
                    out_lines.append(json.dumps(rec_copy, ensure_ascii=False) + "\n")
                    continue
            out_lines.append(raw if raw.endswith("\n") else raw + "\n")
        slice_path.write_text("".join(out_lines), encoding="utf-8")

        res = verify_transcript_approval(
            slice_path,
            denied_model,
            harness="claude",
            target_aliases=[denied_model],
            timeout_s=timeout_s,
            comm_root=comm_root,
        )

    if res.approved and last_denial_ts is not None and res.approved_at:
        approved_ts = _parse_timestamp(res.approved_at)
        if approved_ts is not None and approved_ts < last_denial_ts - 1.0:
            return True
    return not res.approved


def append_approval_audit(
    *,
    program,
    model,
    quote,
    approved_at,
    source,
    host=None,
    harnesses_payload=None,
    audit_path=None,
    jev_model=None,
    jev_scores=None,
):
    """Write a sanitized JSONL audit record (NEVER logs raw command line, env vars, or keys)."""
    dest = Path(audit_path) if audit_path is not None else DEFAULT_AUDIT_LOG
    eff_host = str(host).strip() if host else detect_local_host(harnesses_payload)
    src_str = str(source or "")
    entry = {
        "timestamp": _iso_utc(time.time()),
        "host": eff_host or "unknown",
        "program": str(program or "unknown"),
        "model": str(model or ""),
        "quote": scrub_secrets(str(quote or ""))[:MAX_AUDIT_QUOTE_CHARS],
        "approved_at": str(approved_at or ""),
        "source": src_str,
    }
    if src_str.startswith("quote"):
        entry["unverified_quote"] = True
    if jev_model:
        entry["jev_model"] = str(jev_model)
    if isinstance(jev_scores, dict) and jev_scores:
        entry["jev_scores"] = jev_scores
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
