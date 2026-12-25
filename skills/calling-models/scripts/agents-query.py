#!/usr/bin/env python3
"""Query live CPA 8317 model status and harness status endpoints."""

import argparse
import difflib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import re
import shlex
import socket
import sys
import time
import unicodedata

GATEWAY_POINTER = (
    "网关使用说明已迁至 pathtrove-docs/网关使用说明.md（`usage_policy_source: pathtrove-docs/网关使用说明.md#模型通道`）。\n"
    "请调用 ptknow MCP 的 `pt_ask` 查询「网关使用说明」（模型通道、价格、授权与限流口径）。"
)

STOP_ASK_FALLBACK = "若免问通道均不可用或报错，立即停下问用户，勿擅自改用 ask_first 模型或高价子代理。"
BOTH_DOWN_STOP_MSG = (
    "网关连不上，现在查不到哪些模型和 agent 能用，经网关的模型多半也调不通。"
    "请停下来告诉用户，问他是等网关修好，还是点名用哪个。"
    "不要派贵的子代理，不要去问别的会话，也不要一个个试。"
)
MODELS_DOWN_STOP_MSG = (
    "现在查不到模型名单（/tools-status/models 不可用且无缓存），分不清哪些模型要先问；"
    "宿主里标了「不用先问」且现在能用的，可以用；除此之外请停下来问用户，不要自己挑贵的，也不要一个个试。"
)

_GATEWAY_EXACT = {
    "gateway",
    "gateway.md",
    "show gateway",
    "网关",
    "网关说明",
    "网关文档",
    "网关使用说明",
    "模型通道",
    "模型通道说明",
}

_PURPOSE_PATTERNS = (
    ("pdf_parse", re.compile(r"(解析\s*pdf|文档解析|解析文档|解析论文|\bpdf\b|\bmineru\b|\boxr\b|\bocr\b|pdf_parse)", re.I)),
    ("judge", re.compile(r"(批量判定|判定器|批量分类|批量筛选|判别|分类|筛选|打分|\bjudge\b|\bjev\b)", re.I)),
    ("vision", re.compile(r"(看图|读图|识图|图像理解|图片|视觉|多模态|切片图|\bvision\b)", re.I)),
    ("coding_cheap", re.compile(r"(便宜.*代码|写代码|改代码|编码|\bcoding\b|coding_cheap|便宜子代理|便宜代理|杂活|小改动)", re.I)),
    ("strong_review", re.compile(r"(强模型|复核|审查|推理|更强|最强|比我强|比\s*deepseek.*强|strong_review|\breview\b|设计审查|审方案)", re.I)),
    ("overview", re.compile(r"(现在哪些能用|哪些能用|哪些可用|能用哪些|有什么能用|什么能用|全部模型|全部入口|总览|概览|\boverview\b|\bstatus\b|健康|状态)", re.I)),
)

_PURPOSE_LABELS = {
    "strong_review": "强模型 / 复核",
    "vision": "看图 / 多模态",
    "judge": "批量判定",
    "pdf_parse": "解析 PDF",
    "coding_cheap": "便宜写代码 / 子代理",
    "overview": "总览",
}

_MODEL_STATUS_LABELS = {
    "ok": "可用",
    "degraded": "降级",
    "down": "不可用",
    "unknown": "近 1 小时无实测，可以试",
}

_STATUS_LABELS = {
    "ok": "可用",
    "degraded": "降级",
    "down": "不可用",
    "unknown": "未知",
}

_LOGIN_LABELS = {
    "logged_in": "已登录",
    "need_relogin": "要重新登录",
    "unknown": "未知",
}

_USE_LABELS = {
    "direct": "不用先问",
    "ask_first": "须先问文浩",
    "not_allowed": "禁止直调 API (not_allowed)",
}

_UNKNOWN_HARNESS_CONCLUSION = "不知道现在能不能用（近期没有证据；可以试一次，试成之前不要说能用）"
_UNMONITORED_HARNESS_CONCLUSION = "不知道现在能不能用（该机未监控；可以试一次，试成之前不要说能用）"
_RESOLVED_ISSUE_STATUSES = {"resolved", "closed", "fixed"}
_ISSUE_DICT_FIELDS = ("title", "summary", "message", "detail", "reason", "note", "url")
_HOST_ALL_QUERIES = {"overview", "all", "全部", "所有"}
_HOST_QUERY_FILLER_RE = re.compile(
    r"(?:what's\s+available|what\s+is\s+available|what\s+can\s+run|can\s+run|available\s+models?|"
    r"\bwhat\b|\bavailable\b|\bis\b|\bare\b|\bon\b|\bin\b|\bthere\b|\ball\b|\bmodels?\b|\bagents?\b|"
    r"能用什么|有什么|可用什么|有哪些|能跑什么|可以干什么|能干什么|可以跑什么|可以用什么|啥能用|有啥|"
    r"现在哪些能用|哪些能用|哪些可用|能用哪些|有什么能用|什么能用|能用吗|可用吗|能跑吗|"
    r"上的|里的|上|里|在|什么|哪些|全部|所有|的|吗|呢|啊|呀|"
    r"[\s?？。!！,，、:：;；/]+)",
    re.I,
)
_QUOTA_WINDOW_LABELS = {
    "5h": "5 小时",
    "7d": "7 天",
    "1d": "1 天",
    "session": "当前窗口",
}
_BY_USE_LABELS = {
    "session": "会话",
    "batch": "批量",
}
_MIN_FUZZY_SCORE = 0.50

_VISION_BAN_RE = re.compile(r"(看不到图|不能看图|不支持看图|无视觉)")
_KNOWN_FAMILY_TOKENS = {"opus", "fable", "sonnet", "haiku", "luna", "astra", "sol"}
_CLAUDE_NATIVE_FAMILIES = {"opus", "fable", "sonnet", "haiku"}
_CLAUDE_NATIVE_RE = re.compile(r"^claude[-_\s]?(opus|fable|sonnet|haiku)\b", re.I)
_CLAUDE_VENDOR_PREFIX_RE = re.compile(r"^claude[-_\s]+", re.I)
_EFFORT_SUFFIX_RE = re.compile(r"[-_\s]+(?:low|medium|high|xhigh|max)$", re.I)
_CLAUDE_NATIVE_NOTE = "Claude Code 原生子代理：opus/fable/sonnet 须先问文浩，haiku 免问直用"
_STATUS_RANK = {"ok": 0, "unknown": 1, "degraded": 2, "down": 3}
_DEFAULT_HOST_FALLBACKS = ("71", "wsl", "cc-docker", "docker3", "macmini", "cc-clean", "cc-docker2", "nku_3090", "nku_3090_g2a")


def _load_routes_module():
    path = Path(__file__).with_name("routes.py")
    spec = importlib.util.spec_from_file_location("agents_routes", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalize(value):
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    text = text.strip("`\"'“”‘’「」『』（）()")
    return re.sub(r"\s+", " ", text).casefold()


def _compact_key(value):
    return re.sub(r"[\s_-]+", "", normalize(value))


def _short_note(text, limit=96):
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


def _is_gateway_query(raw_query):
    norm = normalize(raw_query)
    if norm in _GATEWAY_EXACT:
        return True
    if "网关使用说明" in norm or "gateway.md" in norm or norm.startswith("show gateway"):
        return True
    return False


def _read_hostname():
    try:
        text = Path("/etc/hostname").read_text(encoding="utf-8", errors="ignore").strip()
        if text:
            return text.splitlines()[0].strip()
    except OSError:
        pass
    try:
        return socket.gethostname().strip()
    except OSError:
        return ""


def _alias_map(host_aliases):
    mapping = {}
    if isinstance(host_aliases, dict):
        for canon, aliases in host_aliases.items():
            if not isinstance(canon, str) or not canon.strip():
                continue
            c = canon.strip()
            mapping[c.casefold()] = c
            if isinstance(aliases, list):
                for alias in aliases:
                    if isinstance(alias, str) and alias.strip():
                        mapping[alias.strip().casefold()] = c
    return mapping


def normalize_host(raw, host_aliases=None):
    key = normalize(raw)
    if not key:
        return "unknown"
    amap = _alias_map(host_aliases)
    return amap.get(key, key)


def detect_current_host(host_aliases=None):
    """Detect the current machine host and normalize via host_aliases."""
    amap = _alias_map(host_aliases)
    env_host = os.environ.get("AGENTS_HOST", "").strip()
    if env_host:
        return normalize_host(env_host, host_aliases)

    inst_host = os.environ.get("CLAUDE_INSTANCE_NAME", "").strip()
    if inst_host:
        return normalize_host(inst_host, host_aliases)

    raw_host = _read_hostname()
    if raw_host:
        low = raw_host.casefold()
        if low in amap:
            return amap[low]
        short = low.split(".", 1)[0]
        if short in amap:
            return amap[short]

    if platform.system() == "Darwin":
        return amap.get("macmini", "macmini")

    try:
        proc_ver = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
        if "microsoft" in proc_ver.casefold():
            return amap.get("wsl", "wsl")
    except OSError:
        pass

    home_name = Path.home().name.strip().casefold()
    if home_name in amap:
        return amap[home_name]
    if home_name in ("docker3", "cc-docker", "cc-clean", "cc-docker2"):
        return home_name

    if raw_host:
        return normalize_host(raw_host.split(".", 1)[0], host_aliases)
    return "unknown"


def _known_host_tokens(harnesses_payload):
    tokens = set(_DEFAULT_HOST_FALLBACKS)
    if isinstance(harnesses_payload, dict):
        ha = harnesses_payload.get("host_aliases")
        if isinstance(ha, dict):
            for canon, aliases in ha.items():
                if isinstance(canon, str) and canon.strip():
                    tokens.add(canon.strip())
                if isinstance(aliases, list):
                    for a in aliases:
                        if isinstance(a, str) and a.strip():
                            tokens.add(a.strip())
        for h in harnesses_payload.get("harnesses") or []:
            if isinstance(h, dict) and isinstance(h.get("host"), str) and h["host"].strip():
                tokens.add(h["host"].strip())
    return sorted(tokens, key=len, reverse=True)


def extract_host_from_query(raw_query, host_aliases=None, harnesses_payload=None):
    """Extract a leading/bounded host mention from a natural-language query.

    Returns (normalized_host_or_None, remaining_query).
    """
    text = str(raw_query or "").strip()
    if not text:
        return None, ""
    tokens = _known_host_tokens(harnesses_payload)
    if "/" in text and " " not in text:
        return None, text
    norm = normalize(text)
    for tok in tokens:
        t_low = tok.casefold()
        m_all_lead = re.compile(
            r"^(?:all|全部|所有)\s+(?<![a-z0-9_-])" + re.escape(t_low) + r"(?=$)",
            re.I | re.ASCII,
        ).match(norm)
        if m_all_lead:
            return normalize_host(tok, host_aliases), "all"
        pattern = re.compile(
            r"(?:^|(?<=[\s，,]))(?<![a-z0-9_-])"
            + re.escape(t_low)
            + r"(?:(?:\s*上的|\s*上|\s*里的|\s*里|\s*的|\s+)|(?=[^\x00-\x7f])|(?=$))",
            re.I | re.ASCII,
        )
        m = pattern.match(norm)
        if m:
            rest = norm[m.end():].strip()
            return normalize_host(tok, host_aliases), rest or "overview"
        m_mid = re.search(
            r"(?:(?:^|\s|在)(?<![a-z0-9_-])" + re.escape(t_low) + r"\s*(?:上的?|里的?|的)(?:\s*|$)"
            r"|(?:^|\s)(?:on|in)\s+(?<![a-z0-9_-])" + re.escape(t_low) + r"(?=$|[\s?？。!！,，]))",
            norm,
            re.I | re.ASCII,
        )
        if m_mid:
            rest = (norm[: m_mid.start()] + " " + norm[m_mid.end():]).strip()
            return normalize_host(tok, host_aliases), rest or "overview"
    return None, text


def _is_host_only_filler(text):
    s = normalize(text)
    if not s:
        return True
    return _HOST_QUERY_FILLER_RE.sub("", s) == ""



def _has_checked_at(entry):
    raw = entry.get("checked_at") if isinstance(entry, dict) else None
    return isinstance(raw, str) and bool(raw.strip())


def _unresolved_active_issues(entry):
    """Return list of full untruncated unresolved active_issues strings."""
    raw_issues = entry.get("active_issues") if isinstance(entry, dict) else None
    if not isinstance(raw_issues, list):
        return []
    result = []
    for item in raw_issues:
        if item is None:
            continue
        if isinstance(item, str):
            text = re.sub(r"\s+", " ", item).strip()
            if text:
                result.append(text)
        elif isinstance(item, dict):
            if item.get("resolved") is True:
                continue
            status = str(item.get("status") or "").strip().casefold()
            if status in _RESOLVED_ISSUE_STATUSES:
                continue
            parts = []
            for key in _ISSUE_DICT_FIELDS:
                val = item.get(key)
                if val is not None:
                    s = re.sub(r"\s+", " ", str(val)).strip()
                    if s and s not in parts:
                        parts.append(s)
            if parts:
                result.append(" | ".join(parts))
            else:
                result.append(json.dumps(item, ensure_ascii=False))
        else:
            text = re.sub(r"\s+", " ", str(item)).strip()
            if text:
                result.append(text)
    return result


def effective_harness_status(entry, generated_at, freshness_seconds, now_ts=None, routes_mod=None):
    """Compute (effective_status, zh_label, stale_reason) as single source of truth.

    Implements the 3-rule harness classification (docs#659 + #659#issuecomment-7961687456):
    1. raw_status == "down" -> "down" (even if stale, unless recover_at has elapsed per docs#661).
    2. raw_status != "down" AND checked_at is non-empty AND unresolved active_issues -> "down"
       (even if stale, unless recover_at has elapsed per docs#661).
    3. raw_status != "down" AND checked_at is empty -> "unknown" (unmonitored / no check evidence),
       regardless of active_issues contents.
    """
    if routes_mod is None:
        routes_mod = _load_routes_module()
    if now_ts is None:
        now_ts = time.time()
    try:
        fresh_s = float(freshness_seconds)
        if fresh_s <= 0:
            fresh_s = float(routes_mod.DEFAULT_FRESHNESS_SECONDS)
    except (TypeError, ValueError):
        fresh_s = float(routes_mod.DEFAULT_FRESHNESS_SECONDS)

    raw_status = str(entry.get("status") or "").strip().casefold()
    if raw_status not in _STATUS_LABELS:
        raw_status = "unknown"

    has_checked = _has_checked_at(entry)
    unresolved = _unresolved_active_issues(entry)
    checked_faults = bool(has_checked and unresolved)

    gen_ts = routes_mod.parse_iso_timestamp(generated_at)
    chk_ts = routes_mod.parse_iso_timestamp(entry.get("checked_at"))
    last_checked_str = str(entry.get("checked_at") or generated_at or "").strip()

    recover_at = entry.get("recover_at")
    recover_ts = routes_mod.parse_iso_timestamp(recover_at) if recover_at else None
    recover_elapsed = recover_ts is not None and now_ts >= recover_ts

    stale_cause = None
    if gen_ts is None:
        stale_cause = "generated_at 缺失或无效"
    elif (now_ts - gen_ts) > fresh_s:
        stale_cause = "generated_at 已过期"
    elif chk_ts is None:
        if raw_status in ("ok", "degraded"):
            stale_cause = "checked_at 缺失"
    elif (now_ts - chk_ts) > fresh_s:
        stale_cause = "checked_at 已过期"

    if stale_cause is not None:
        last_part = f"上次核验：{last_checked_str}，" if last_checked_str else ""
        if recover_at and recover_elapsed:
            reason = (
                f"已到预计恢复时间 {recover_at}（{last_part}已过期；{stale_cause}），"
                "可以试一次，试成之前不要说能用"
            )
            return "unknown", "未知（已到预计恢复时间）", reason
        if raw_status == "down" or checked_faults:
            reason = f"{last_part}已过期（{stale_cause}）"
            return "down", _STATUS_LABELS["down"], reason
        reason = (
            f"{stale_cause}（上次核验：{last_checked_str}）"
            if last_checked_str
            else stale_cause
        )
        return "unknown", "未知（已过期）", reason

    if raw_status == "down":
        return "down", _STATUS_LABELS["down"], None
    if checked_faults:
        return "down", _STATUS_LABELS["down"], None
    if not has_checked:
        return "unknown", _STATUS_LABELS["unknown"], None
    return raw_status, _STATUS_LABELS[raw_status], None


def _harness_conclusion(eff_st, entry, unresolved_issues, stale_reason=None):
    """Return unambiguous Chinese conclusion matching effective_harness_status."""
    has_checked = _has_checked_at(entry)
    if eff_st == "down":
        reasons = []
        if has_checked and unresolved_issues:
            reasons.append("存在未恢复故障")
        elif unresolved_issues and entry.get("installed") is not False and str(entry.get("login_status") or "").strip().casefold() != "need_relogin":
            reasons.append("存在未恢复故障")
        else:
            if entry.get("installed") is False:
                reasons.append("未安装")
            if str(entry.get("login_status") or "").strip().casefold() == "need_relogin":
                reasons.append("要重新登录")
        if stale_reason:
            reasons.append(stale_reason)
        if reasons:
            return f"现在不能用（{'；'.join(reasons)}）"
        return "现在不能用"
    if eff_st == "ok":
        return "现在能用"
    if eff_st == "degraded":
        if stale_reason:
            return f"现在降级异常（原因：{stale_reason}）"
        return "现在降级异常"
    if stale_reason:
        if stale_reason.startswith("已到预计恢复时间"):
            return f"不知道现在能不能用（{stale_reason}）"
        return f"不知道现在能不能用（未知（已过期）：{stale_reason}；可以试一次，试成之前不要说能用）"
    if not has_checked:
        if entry.get("monitored") is False:
            return _UNMONITORED_HARNESS_CONCLUSION
        return _UNKNOWN_HARNESS_CONCLUSION
    return _UNKNOWN_HARNESS_CONCLUSION


def _login_label(value):
    key = str(value or "").strip().casefold()
    return _LOGIN_LABELS.get(key, "未知")


def _iter_aliases(entry):
    raw = entry.get("aliases") if isinstance(entry, dict) else None
    if not isinstance(raw, list):
        return []
    return [a.strip() for a in raw if isinstance(a, str) and a.strip()]


def _model_use(entry):
    policy = entry.get("usage_policy")
    if isinstance(policy, dict):
        use = str(policy.get("use") or "").strip().casefold()
        if use in _USE_LABELS:
            return use
    return "ask_first"


def _harness_model_use(model_entry):
    if not isinstance(model_entry, dict):
        return "ask_first"
    use = str(model_entry.get("use") or "").strip().casefold()
    if use in _USE_LABELS:
        return use
    return "ask_first"


def _source_banner(label, meta):
    src = meta.get("source")
    if src == "cache":
        ts = meta.get("cached_at") or "未知时间"
        err = meta.get("error") or "实时接口不可用"
        return f"{label}：使用缓存于 {ts}（实时不可用：{err}）"
    if src == "unavailable":
        err = meta.get("error") or "不可达"
        return f"{label}：查不到（{err}）"
    return None


def _retired_lines(item, source_label):
    rid = str(item.get("id") or "")
    rep = str(item.get("replacement") or "").strip()
    lines = [f"已下线：{rid}（来源：{source_label}）"]
    aliases = _iter_aliases(item)
    if aliases:
        lines.append("别名：" + ", ".join(aliases))
    if rep:
        lines.append(f"禁止静默替换：先告诉用户它已下线，问要不要换成 {rep}，不要自己换。")
    else:
        lines.append("禁止静默替换：无替代项，先告诉用户它已下线，不要自己换。")
    if item.get("retired_at"):
        lines.append(f"下线时间：{item['retired_at']}")
    if item.get("note"):
        lines.append(f"备注：{item['note']}")
    return lines


def _match_retired(query, models_payload, harnesses_payload):
    q_norm = normalize(query)
    q_comp = _compact_key(query)
    if not q_norm:
        return []
    merged = {}
    order = []
    for label, payload in (("models", models_payload), ("harnesses", harnesses_payload)):
        if not isinstance(payload, dict):
            continue
        for item in payload.get("retired") or []:
            if not isinstance(item, dict):
                continue
            keys = set()
            rid = item.get("id")
            rid_str = rid.strip() if isinstance(rid, str) else ""
            if rid_str:
                keys.add(normalize(rid_str))
                keys.add(_compact_key(rid_str))
            aliases = _iter_aliases(item)
            for alias in aliases:
                keys.add(normalize(alias))
                keys.add(_compact_key(alias))
            if q_norm not in keys and not (q_comp and q_comp in keys):
                continue
            canon_key = normalize(rid_str) if rid_str else tuple(sorted(keys))
            if canon_key not in merged:
                merged[canon_key] = {
                    "sources": [label],
                    "item": {
                        "id": rid_str,
                        "aliases": list(aliases),
                        "retired_at": str(item.get("retired_at") or "").strip(),
                        "replacement": str(item.get("replacement") or "").strip(),
                        "note": str(item.get("note") or "").strip(),
                    },
                }
                order.append(canon_key)
                continue
            rec = merged[canon_key]
            if label not in rec["sources"]:
                rec["sources"].append(label)
            cur = rec["item"]
            if not cur["id"] and rid_str:
                cur["id"] = rid_str
            seen_aliases = {normalize(a) for a in cur["aliases"]}
            for a in aliases:
                an = normalize(a)
                if an not in seen_aliases:
                    seen_aliases.add(an)
                    cur["aliases"].append(a)
            for field in ("retired_at", "replacement", "note"):
                if not cur[field]:
                    val = str(item.get(field) or "").strip()
                    if val:
                        cur[field] = val
    return [(", ".join(merged[k]["sources"]), merged[k]["item"]) for k in order]


def _family_tokens(text):
    return {tok for tok in re.split(r"[/_\-\s.:]+", normalize(text)) if tok}


def _strip_effort_suffix(text):
    """Strip trailing effort suffix (e.g. -xhigh, -high) when a non-empty model base remains."""
    norm = normalize(text)
    if not norm:
        return ""
    stripped = _EFFORT_SUFFIX_RE.sub("", norm).strip(" -_")
    return stripped if stripped else norm


def _model_version_tokens(text):
    """Split normalized model name on separators (including dots) into exact token tuple."""
    norm = normalize(text)
    if not norm:
        return ()
    return tuple(tok for tok in re.split(r"[\s_.\-]+", norm) if tok)


def _build_harness_model_keys(m_entry):
    """Build (exact_keys, version_token_tuples, family_tokens_set) for a harness model entry."""
    mname = str(m_entry.get("model") or "").strip()
    if not mname:
        return set(), set(), set()
    raw_candidates = [mname]
    if "/" in mname:
        raw_candidates.append(mname.rsplit("/", 1)[-1])
    raw_candidates.extend(_iter_aliases(m_entry))
    exact_keys = set()
    token_keys = set()
    for cand in raw_candidates:
        cn = normalize(cand)
        if not cn:
            continue
        exact_keys.add(cn)
        exact_keys.add(_compact_key(cn))
        tk = _model_version_tokens(cn)
        if tk:
            token_keys.add(tk)
        # Allow claude-opus-5-6 to match shorthand opus-5.6 / opus-5-6 without cross-version false hits
        if _CLAUDE_VENDOR_PREFIX_RE.match(cn):
            no_vendor = _CLAUDE_VENDOR_PREFIX_RE.sub("", cn).strip()
            nv_tk = _model_version_tokens(no_vendor)
            if nv_tk:
                token_keys.add(nv_tk)
    return exact_keys, token_keys, _family_tokens(mname)


def _match_harness_model_hit(m_entry, q_norm, q_comp=None):
    """Return True when q_norm matches m_entry (exact, alias, effort-stripped, claude- shorthand, or family token)."""
    if not q_norm:
        return False
    exact_keys, token_keys, fam_tokens = _build_harness_model_keys(m_entry)
    if not exact_keys and not token_keys:
        return False
    if q_norm in exact_keys or (q_comp and q_comp in exact_keys):
        return True
    if q_norm in _KNOWN_FAMILY_TOKENS and q_norm in fam_tokens:
        return True
    q_base = _strip_effort_suffix(q_norm)
    q_candidates = [q_norm]
    if q_base and q_base != q_norm:
        q_candidates.append(q_base)
        q_base_comp = _compact_key(q_base)
        if q_base in exact_keys or (q_base_comp and q_base_comp in exact_keys):
            return True
        if q_base in _KNOWN_FAMILY_TOKENS and q_base in fam_tokens:
            return True
    for qc in q_candidates:
        q_tk = _model_version_tokens(qc)
        if q_tk and q_tk in token_keys:
            return True
    return False


_HARNESS_ONLY_SUBSTR_SKIP = {"claude", "codex", "agy", "dsh", "grok", "gemini"}


def _match_model_entries(query, models_payload):
    if not isinstance(models_payload, dict):
        return []
    q_norm = normalize(query)
    q_comp = _compact_key(query)
    if not q_norm:
        return []
    exact_hits = []
    family_hits = []
    substr_hits = []
    allow_substr = len(q_norm) >= 4 and " " not in q_norm and q_norm not in _HARNESS_ONLY_SUBSTR_SKIP
    for item in models_payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        mid_norm = normalize(mid)
        exact_keys = {mid_norm, _compact_key(mid)}
        if "/" in mid:
            short = mid.rsplit("/", 1)[-1]
            exact_keys.add(normalize(short))
            exact_keys.add(_compact_key(short))
        aliases = _iter_aliases(item)
        for alias in aliases:
            exact_keys.add(normalize(alias))
            exact_keys.add(_compact_key(alias))
        if q_norm in exact_keys or (q_comp and q_comp in exact_keys):
            exact_hits.append(item)
            continue
        if q_norm in _KNOWN_FAMILY_TOKENS and q_norm in _family_tokens(mid):
            family_hits.append(item)
            continue
        if allow_substr and (q_norm in mid_norm or any(q_norm in normalize(a) for a in aliases)):
            substr_hits.append(item)
    if exact_hits:
        return exact_hits
    if family_hits:
        return family_hits
    return substr_hits


def _match_harness_entries(query, harnesses_payload, target_host, host_aliases, host_scoped=False):
    """Return list of (harness_entry, matched_model_entry_or_None, matched_by_harness_name)."""
    if not isinstance(harnesses_payload, dict):
        return []
    q_norm = normalize(query)
    q_comp = _compact_key(query)
    if not q_norm:
        return []
    items = [h for h in (harnesses_payload.get("harnesses") or []) if isinstance(h, dict)]

    if "/" in q_norm:
        left, right = q_norm.split("/", 1)
        left_norm = normalize_host(left, host_aliases)
        direct = []
        for h in items:
            hid = normalize(h.get("id") or "")
            h_host = normalize_host(h.get("host") or "", host_aliases)
            h_name = normalize(h.get("harness") or "")
            if hid == q_norm or (h_host == left_norm and h_name == right):
                direct.append((h, None, True))
        if direct:
            return direct

    results = []
    for h in items:
        h_host = normalize_host(h.get("host") or "", host_aliases)
        if h_host != target_host:
            continue
        h_keys = set()
        for raw_k in (h.get("id"), h.get("harness")):
            if isinstance(raw_k, str) and raw_k.strip():
                h_keys.add(normalize(raw_k))
                h_keys.add(_compact_key(raw_k))
        for alias in _iter_aliases(h):
            h_keys.add(normalize(alias))
            h_keys.add(_compact_key(alias))
        if q_norm in h_keys or (q_comp and q_comp in h_keys):
            results.append((h, None, True))
            continue

        matched_models = []
        for m in h.get("models") or []:
            if not isinstance(m, dict):
                continue
            if _match_harness_model_hit(m, q_norm, q_comp):
                matched_models.append(m)
        if matched_models:
            for m in matched_models:
                results.append((h, m, False))
            continue

        def_model = h.get("default_model")
        if isinstance(def_model, str) and def_model.strip():
            dm_entry = {"model": def_model.strip(), "use": "ask_first", "note": "未在 models 列表单列，默认须先问文浩"}
            if _match_harness_model_hit(dm_entry, q_norm, q_comp):
                results.append((h, dm_entry, False))
    return results


def _is_harness_in_service(h, harnesses_payload, routes_mod, now_ts):
    if not isinstance(h, dict) or h.get("installed") is False:
        return False
    gen_at = harnesses_payload.get("generated_at") if isinstance(harnesses_payload, dict) else None
    fresh_s = harnesses_payload.get("freshness_seconds") if isinstance(harnesses_payload, dict) else None
    eff_st, _, _ = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
    return eff_st != "down"


def _match_cross_host_harnesses_by_name(query, harnesses_payload, target_host, host_aliases, routes_mod, now_ts):
    """Find in-service harnesses on other hosts matching a harness name or alias."""
    if not isinstance(harnesses_payload, dict):
        return []
    q_norm = normalize(query)
    q_comp = _compact_key(query)
    if not q_norm or "/" in q_norm:
        return []
    gen_at = harnesses_payload.get("generated_at")
    fresh_s = harnesses_payload.get("freshness_seconds")
    hits = []
    for h in harnesses_payload.get("harnesses") or []:
        if not isinstance(h, dict):
            continue
        h_host = normalize_host(h.get("host") or "", host_aliases)
        if h_host == target_host:
            continue
        if not _is_harness_in_service(h, harnesses_payload, routes_mod, now_ts):
            continue
        h_keys = set()
        h_name = h.get("harness")
        if isinstance(h_name, str) and h_name.strip():
            h_keys.add(normalize(h_name))
            h_keys.add(_compact_key(h_name))
        for alias in _iter_aliases(h):
            h_keys.add(normalize(alias))
            h_keys.add(_compact_key(alias))
        if q_norm in h_keys or (q_comp and q_comp in h_keys):
            hits.append(h)

    def _sort_key(h):
        eff_st, _, _ = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
        return (
            _STATUS_RANK.get(eff_st, 2),
            normalize_host(h.get("host") or "", host_aliases),
            normalize(h.get("harness") or ""),
            normalize(h.get("id") or ""),
        )

    hits.sort(key=_sort_key)
    return hits


def _harness_model_match_rank(h, m_entry, q_norm, q_comp, q_prefix=None, q_bare=None, q_bare_comp=None):
    """Return 0 for exact/channel-matched model hit, 1 for bare-model fallback hit, else None."""
    mname = str(m_entry.get("model") or "").strip()
    if not mname:
        return None
    if _match_harness_model_hit(m_entry, q_norm, q_comp):
        return 0
    if q_prefix and q_bare:
        if _match_harness_model_hit(m_entry, q_bare, q_bare_comp):
            ch = _resolve_harness_model_channel(h, mname)
            ch_norm = normalize(ch) if ch else ""
            if (ch_norm and ch_norm == q_prefix) or normalize(mname).startswith(f"{q_prefix}/"):
                return 0
            return 1
    return None


def _match_harnesses_for_model(
    query,
    harnesses_payload,
    host_aliases,
    *,
    exclude_host=None,
    only_host=None,
    active_only=False,
    routes_mod=None,
    now_ts=None,
    model_hits=None,
    strong_only=False,
):
    """Match harnesses supporting a model query (including channel/model prefix fallback).

    Prefers exact or channel-matched hits (rank 0) over bare-model fallback hits (rank 1).
    Returns sorted list of (harness_entry, matched_model_entry, False).
    """
    if not isinstance(harnesses_payload, dict):
        return []
    q_norm = normalize(query)
    q_comp = _compact_key(query)
    if not q_norm:
        return []
    known_hosts = _known_host_tokens(harnesses_payload)
    queries = [(q_norm, q_comp)]
    seen_q = {q_norm}
    if "/" in q_norm:
        left, _ = q_norm.split("/", 1)
        left_norm = normalize_host(left, host_aliases)
        if left in known_hosts or left_norm in known_hosts:
            return []
    if model_hits:
        for mh in model_hits:
            if not isinstance(mh, dict):
                continue
            mid = normalize(mh.get("id") or "")
            if mid and mid not in seen_q:
                seen_q.add(mid)
                queries.append((mid, _compact_key(mid)))

    gen_at = harnesses_payload.get("generated_at")
    fresh_s = harnesses_payload.get("freshness_seconds")
    items = [h for h in (harnesses_payload.get("harnesses") or []) if isinstance(h, dict)]
    strong = []
    fallback = []
    seen_pairs = set()

    def _record(rank, h, m_entry):
        hid = normalize(h.get("id") or f"{h.get('host', '')}/{h.get('harness', '')}")
        mkey = normalize(m_entry.get("model") or "")
        pair = (hid, mkey)
        if pair in seen_pairs:
            return
        seen_pairs.add(pair)
        if rank == 0:
            strong.append((h, m_entry, False))
        else:
            fallback.append((h, m_entry, False))

    for h in items:
        h_host = normalize_host(h.get("host") or "", host_aliases)
        if exclude_host is not None and h_host == exclude_host:
            continue
        if only_host is not None and h_host != only_host:
            continue
        if active_only and not _is_harness_in_service(h, harnesses_payload, routes_mod, now_ts):
            continue
        h_models = [m for m in (h.get("models") or []) if isinstance(m, dict)]
        best_by_model = {}
        for cq_norm, cq_comp in queries:
            q_prefix = q_bare = q_bare_comp = None
            if "/" in cq_norm:
                p, b = cq_norm.split("/", 1)
                if p.strip() and b.strip():
                    q_prefix = p.strip()
                    q_bare = b.strip()
                    q_bare_comp = _compact_key(q_bare)
            for m in h_models:
                rank = _harness_model_match_rank(
                    h, m, cq_norm, cq_comp,
                    q_prefix=q_prefix, q_bare=q_bare, q_bare_comp=q_bare_comp,
                )
                if rank is not None:
                    mkey = normalize(m.get("model") or "")
                    prev = best_by_model.get(mkey)
                    if prev is None or rank < prev[0]:
                        best_by_model[mkey] = (rank, m)
        if best_by_model:
            for rank, m in best_by_model.values():
                _record(rank, h, m)
            continue
        def_model = h.get("default_model")
        if isinstance(def_model, str) and def_model.strip():
            dm_entry = {"model": def_model.strip(), "use": "ask_first", "note": "未在 models 列表单列，默认须先问用户"}
            best_dm = None
            for cq_norm, cq_comp in queries:
                q_prefix = q_bare = q_bare_comp = None
                if "/" in cq_norm:
                    p, b = cq_norm.split("/", 1)
                    if p.strip() and b.strip():
                        q_prefix = p.strip()
                        q_bare = b.strip()
                        q_bare_comp = _compact_key(q_bare)
                rank = _harness_model_match_rank(
                    h, dm_entry, cq_norm, cq_comp,
                    q_prefix=q_prefix, q_bare=q_bare, q_bare_comp=q_bare_comp,
                )
                if rank is not None and (best_dm is None or rank < best_dm):
                    best_dm = rank
            if best_dm is not None:
                _record(best_dm, h, dm_entry)

    chosen = strong if (strong or strong_only) else fallback

    def _sort_key(tup):
        h = tup[0]
        eff_st, _, _ = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
        return (
            _STATUS_RANK.get(eff_st, 2),
            normalize_host(h.get("host") or "", host_aliases),
            normalize(h.get("harness") or ""),
            normalize(h.get("id") or ""),
        )

    chosen.sort(key=_sort_key)
    return chosen


def _match_multi_harness_tokens(query, harnesses_payload, target_host, host_aliases, host_is_explicit=False):
    """Match multiple space/comma-separated harness names/aliases on target_host."""
    if not isinstance(harnesses_payload, dict):
        return []
    tokens = [t.strip() for t in re.split(r"[\s,，、]+", normalize(query)) if t.strip()]
    if len(tokens) < 2:
        return []
    items = [h for h in (harnesses_payload.get("harnesses") or []) if isinstance(h, dict)]
    host_items = [h for h in items if normalize_host(h.get("host") or "", host_aliases) == target_host]
    if not host_items:
        return []
    matched = []
    seen_ids = set()
    matched_token_count = 0
    for tok in tokens:
        t_comp = _compact_key(tok)
        tok_hits = []
        for h in host_items:
            h_keys = set()
            for raw_k in (h.get("id"), h.get("harness")):
                if isinstance(raw_k, str) and raw_k.strip():
                    h_keys.add(normalize(raw_k))
                    h_keys.add(_compact_key(raw_k))
            for alias in _iter_aliases(h):
                h_keys.add(normalize(alias))
                h_keys.add(_compact_key(alias))
            if tok in h_keys or (t_comp and t_comp in h_keys):
                tok_hits.append(h)
        if tok_hits:
            matched_token_count += 1
            for h in tok_hits:
                hid = str(h.get("id") or f"{h.get('host', '?')}/{h.get('harness', '?')}")
                if hid not in seen_ids:
                    seen_ids.add(hid)
                    matched.append((h, None, True))
    if matched and (matched_token_count == len(tokens) or (host_is_explicit and matched_token_count >= 2)):
        return matched
    return []


def _extract_tool_name(entry):
    for ep in entry.get("endpoints") or []:
        if isinstance(ep, str) and ep.strip().casefold().startswith("/tool/"):
            parts = [part for part in ep.strip().split("/") if part]
            if len(parts) >= 2 and parts[0].casefold() == "tool":
                return parts[1].casefold()
    mid = str(entry.get("id") or "").strip()
    return mid.rsplit("/", 1)[-1].casefold()


def _model_bare_cmd(entry):
    mid = str(entry.get("id") or "").strip()
    kind = str(entry.get("entry_kind") or entry.get("type") or "").strip().casefold()
    ep_low = [str(e).strip().casefold() for e in (entry.get("endpoints") or []) if isinstance(e, str)]
    if entry.get("command"):
        return str(entry["command"]).strip()
    if kind == "tool_gemini_web" or any(e.startswith("/tool/gemini") for e in ep_low):
        return f'cpa-gemini --model {mid} -p "<prompt>"'
    if kind == "tool":
        tool = _extract_tool_name(entry)
        if tool == "jev":
            return f"tool-call.py jev --model {mid} --in <in.jsonl> --out <out.jsonl>"
        return f"tool-call.py {tool} --file <path> --out <out.jsonl> --out-dir ./parsed"
    if "messages" in ep_low and "chat" not in ep_low:
        return f"llm-call.py --api cpa --protocol messages --model {mid} --in <in.jsonl> --out <out.jsonl>"
    if "responses" in ep_low and "chat" not in ep_low and "messages" not in ep_low:
        return f"POST /v1/responses (model={mid}; llm-call.py 暂仅支持 chat/messages)"
    return f"llm-call.py --api cpa --model {mid} --in <in.jsonl> --out <out.jsonl>"


def _render_direct_examples(model_entries):
    """Return compact copy-paste examples (at most one jev and one llm-call) for direct models."""
    jev_ok = jev_fb = llm_ok = llm_fb = None
    for entry in model_entries or ():
        if not isinstance(entry, dict) or _model_use(entry) != "direct":
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        st = str(entry.get("status") or "unknown").strip().casefold()
        if st == "down":
            continue
        kind = str(entry.get("entry_kind") or entry.get("type") or "").strip().casefold()
        ep_low = [str(e).strip().casefold() for e in (entry.get("endpoints") or []) if isinstance(e, str)]
        if kind == "tool_gemini_web" or any(e.startswith("/tool/gemini") for e in ep_low):
            continue
        if kind == "tool":
            if _extract_tool_name(entry) != "jev":
                continue
            if st == "ok" and jev_ok is None:
                jev_ok = mid
            elif jev_fb is None:
                jev_fb = mid
        else:
            if "responses" in ep_low and "chat" not in ep_low and "messages" not in ep_low:
                continue
            proto_flag = " --protocol messages" if ("messages" in ep_low and "chat" not in ep_low) else ""
            if st == "ok" and llm_ok is None:
                llm_ok = (mid, proto_flag)
            elif llm_fb is None:
                llm_fb = (mid, proto_flag)

    script_dir = Path(__file__).resolve().parent
    jev_mid = jev_ok or jev_fb
    llm_pick = llm_ok or llm_fb
    lines = []
    if jev_mid:
        tool_script = shlex.quote(str(script_dir / "tool-call.py"))
        jev_model_arg = shlex.quote(jev_mid)
        jev_sample = json.dumps(
            {
                "id": "1",
                "state": "Weakly supervised WSI classification",
                "questions": {
                    "rel": {"type": "noul", "instructions": "Is this computational pathology?"},
                    "kind": {
                        "type": "choice",
                        "instructions": "Area?",
                        "criteria": {"cpath": "Pathology", "other": "Other"},
                    },
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        lines.extend([
            "示例（jev，改改就跑；state 须字符串；题型 noul / choice(criteria=对象) / score(criteria=列表)）：",
            f"  printf '%s\\n' {shlex.quote(jev_sample)} | python3 {tool_script} jev --model {jev_model_arg} --in - --out /tmp/jev.jsonl",
            "  结果（/tmp/jev.jsonl 每行 JSON）：ok, answers.<题名>.noul / .choice+.probabilities+.confidence / .score+.legend, error",
        ])
    if llm_pick:
        llm_mid, proto_flag = llm_pick
        llm_script = shlex.quote(str(script_dir / "llm-call.py"))
        llm_model_arg = shlex.quote(llm_mid)
        llm_sample = json.dumps(
            {"id": "1", "prompt": "把 Hello 翻成中文"},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        lines.extend([
            '示例（llm-call，改改就跑；多轮改用 "messages":[{"role":"user","content":"..."}]）：',
            f"  printf '%s\\n' {shlex.quote(llm_sample)} | python3 {llm_script} --api cpa{proto_flag} --model {llm_model_arg} --in - --out /tmp/out.jsonl",
            "  结果（/tmp/out.jsonl 每行 JSON）：ok, text, reasoning, model, finish, error",
        ])
    return lines


_PERF_MIN_SAMPLES = 20
_PERF_PRICE_KEYS = (
    ("入", ("input", "input_per_1m", "input_price", "input_per_mtok")),
    ("出", ("output", "output_per_1m", "output_price", "output_per_mtok")),
    ("缓读", ("cache_read", "cache_read_per_1m", "cache_read_price", "cache_read_per_mtok")),
    ("缓写", ("cache_write", "cache_write_per_1m", "cache_write_price", "cache_write_per_mtok")),
)


def _is_num(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _build_performance_index(perf_payload):
    if not isinstance(perf_payload, dict):
        return {}
    items = None
    for key in ("data", "models", "items"):
        raw = perf_payload.get(key)
        if isinstance(raw, list):
            items = raw
            break
    if not items:
        return {}
    exact = {}
    alias = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        eid = entry.get("id")
        if isinstance(eid, str) and eid.strip():
            exact.setdefault(normalize(eid.strip()), entry)
    for entry in items:
        if not isinstance(entry, dict):
            continue
        em = entry.get("model")
        if isinstance(em, str) and em.strip():
            exact.setdefault(normalize(em.strip()), entry)
        for a in _iter_aliases(entry):
            alias.setdefault(normalize(a), entry)
    return {"exact": exact, "alias": alias}


def _lookup_performance(perf_index, *candidate_ids, allow_alias=True):
    if not perf_index:
        return None
    exact = perf_index.get("exact") if isinstance(perf_index.get("exact"), dict) else {}
    alias = perf_index.get("alias") if isinstance(perf_index.get("alias"), dict) else {}
    for cid in candidate_ids:
        if isinstance(cid, str) and cid.strip():
            hit = exact.get(normalize(cid.strip()))
            if hit is not None:
                return hit
    if allow_alias:
        for cid in candidate_ids:
            if isinstance(cid, str) and cid.strip():
                hit = alias.get(normalize(cid.strip()))
                if hit is not None:
                    return hit
    return None


def _build_models_index(models_payload):
    if not isinstance(models_payload, dict):
        return {}
    idx = {}
    for entry in models_payload.get("data") or []:
        if not isinstance(entry, dict):
            continue
        eid = entry.get("id")
        if isinstance(eid, str) and eid.strip():
            idx.setdefault(normalize(eid.strip()), entry)
    return idx


def _resolve_harness_model_channel(h, model_name):
    if not isinstance(h, dict):
        return None
    q = h.get("quota")
    if not isinstance(q, dict):
        return None
    m_norm = normalize(model_name) if isinstance(model_name, str) and model_name.strip() else ""
    if m_norm:
        for map_key in ("channels_by_model", "by_model", "models"):
            mp = q.get(map_key)
            if not isinstance(mp, dict):
                continue
            for mk, mv in mp.items():
                if normalize(mk) != m_norm:
                    continue
                if isinstance(mv, str) and mv.strip():
                    return mv.strip()
                if isinstance(mv, dict) and isinstance(mv.get("channel"), str) and mv["channel"].strip():
                    return mv["channel"].strip()
    ch = q.get("channel")
    if isinstance(ch, str) and ch.strip():
        return ch.strip()
    return None


def _lookup_harness_model_perf_and_limits(h, matched_model, perf_index=None, models_index=None):
    hid = str(h.get("id") or f"{h.get('host', '?')}/{h.get('harness', '?')}").strip() if isinstance(h, dict) else ""
    m_name = str(matched_model.get("model") or "").strip() if isinstance(matched_model, dict) else ""
    ch = _resolve_harness_model_channel(h, m_name)
    perf_cands = []
    if hid and m_name:
        perf_cands.append(f"{hid}:{m_name}")
    if ch and m_name and "/" not in m_name:
        perf_cands.append(f"{ch}/{m_name}")
    if m_name:
        perf_cands.append(m_name)
    perf_entry = _lookup_performance(perf_index, *perf_cands, allow_alias=False) if perf_index else None

    model_for_limits = matched_model
    if models_index and isinstance(matched_model, dict):
        model_cands = []
        if ch and m_name and "/" not in m_name:
            model_cands.append(f"{ch}/{m_name}")
        if m_name:
            model_cands.append(m_name)
        backing = None
        for cid in model_cands:
            hit = models_index.get(normalize(cid))
            if hit is not None:
                backing = hit
                break
        if backing is not None:
            merged = dict(matched_model)
            for field in ("context_tokens", "max_output_tokens", "limits_note"):
                if merged.get(field) is None and backing.get(field) is not None:
                    merged[field] = backing[field]
            model_for_limits = merged
    return perf_entry, model_for_limits


def _format_token_limit(val):
    if not _is_num(val) or float(val) <= 0:
        return None
    n = float(val)
    if n >= 1_000_000:
        if n % 1_048_576 == 0:
            return f"{int(n // 1_048_576)}M"
        if n % 1_000_000 == 0:
            return f"{int(n // 1_000_000)}M"
        return f"{round(n / 1_000_000.0, 2):g}M"
    if n >= 1000:
        if n % 1000 == 0:
            return f"{int(n // 1000)}K"
        if n % 1024 == 0:
            return f"{int(n // 1024)}K"
        return f"{n / 1000.0:.1f}K".replace(".0K", "K")
    return f"{int(round(n))}"


def _format_limits(model_entry, perf_entry=None):
    ctx_raw = None
    out_raw = None
    note_raw = None
    for src in (model_entry, perf_entry):
        if not isinstance(src, dict):
            continue
        if ctx_raw is None and src.get("context_tokens") is not None:
            ctx_raw = src.get("context_tokens")
        if out_raw is None and src.get("max_output_tokens") is not None:
            out_raw = src.get("max_output_tokens")
        if note_raw is None and isinstance(src.get("limits_note"), str) and src.get("limits_note").strip():
            note_raw = src.get("limits_note").strip()
    ctx_s = _format_token_limit(ctx_raw)
    out_s = _format_token_limit(out_raw)
    if ctx_s and out_s:
        val = f"{ctx_s}/{out_s}"
    elif ctx_s:
        val = f"{ctx_s}/没核到"
    elif out_s:
        val = f"没核到/{out_s}"
    else:
        val = "没核到"
    if note_raw:
        return f"上限 {val}({_short_note(note_raw, 24)})"
    return f"上限 {val}"


def _fmt_usd(val):
    return f"{float(val):.2f}".rstrip("0").rstrip(".")


def _fmt_quota_amount(val, unit="USD"):
    u = str(unit or "USD").strip()
    u_low = u.casefold()
    n = float(val)
    if abs(n - round(n)) < 1e-9:
        num_s = f"{int(round(n))}"
    elif abs(n) >= 10:
        num_s = f"{n:.1f}".rstrip("0").rstrip(".")
    else:
        num_s = f"{n:.2f}".rstrip("0").rstrip(".")
    if u_low in ("usd", "$", ""):
        return f"${num_s}"
    return f"{num_s}{u}"


def _get_channel_quotas(models_payload):
    if not isinstance(models_payload, dict):
        return {}
    raw = models_payload.get("channel_quotas")
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if isinstance(k, str) and k.strip() and isinstance(v, dict):
            out[k.strip().casefold()] = v
    return out


def _pick_text_note(obj):
    if not isinstance(obj, dict):
        return None
    for k in ("display", "note", "summary", "description", "text", "message"):
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _format_channel_quota(q_entry, channel_name=None, include_reset=False):
    if not isinstance(q_entry, dict):
        return None
    shared = str(q_entry.get("shared") or "").strip()
    label = shared or (f"{channel_name} 额度" if channel_name else "共享额度")
    rem = q_entry.get("remaining")
    lim = q_entry.get("limit")
    unit = q_entry.get("unit")
    pct = q_entry.get("remaining_pct")
    if _is_num(rem) and _is_num(lim):
        amt = f"余{_fmt_quota_amount(rem, unit)}/{_fmt_quota_amount(lim, unit)}"
        if _is_num(pct):
            amt += f"({float(pct):.1f}%)"
        elif float(lim) > 0:
            amt += f"({(float(rem) / float(lim)) * 100.0:.1f}%)"
    elif _is_num(rem):
        amt = f"余{_fmt_quota_amount(rem, unit)}"
    else:
        txt = _pick_text_note(q_entry)
        return txt if txt else None
    reset_at = str(q_entry.get("reset_at") or "").strip()
    reset_part = f"，重置 {reset_at}" if (include_reset and reset_at) else ""
    return f"{label}: {amt}{reset_part}"


def _model_quota_suffix(model_entry, perf_entry=None, channel_quotas=None):
    if channel_quotas and isinstance(model_entry, dict):
        mid = str(model_entry.get("id") or "").strip()
        if "/" in mid:
            ch_name = mid.split("/", 1)[0]
            q_hit = channel_quotas.get(ch_name.casefold())
            if q_hit is not None:
                txt = _format_channel_quota(q_hit, channel_name=ch_name, include_reset=False)
                if txt:
                    return txt
    for src in (model_entry, perf_entry):
        if not isinstance(src, dict):
            continue
        q = src.get("quota")
        if not isinstance(q, dict):
            continue
        rem = q.get("remaining_usd")
        lim = q.get("limit_usd")
        if _is_num(rem) and _is_num(lim):
            return f"今日余 ${_fmt_usd(rem)}/${_fmt_usd(lim)}"
        if _is_num(q.get("remaining")) and _is_num(q.get("limit")):
            unit = q.get("unit")
            return f"今日余 {_fmt_quota_amount(q[remaining], unit)}/{_fmt_quota_amount(q[limit], unit)}"
    return None


def _format_quota_label(q_obj):
    if not isinstance(q_obj, dict):
        return None
    label = q_obj.get("label")
    if not (isinstance(label, str) and label.strip()):
        return None
    label_s = label.strip()
    raw_windows = q_obj.get("windows")
    if isinstance(raw_windows, list):
        win_list = [w for w in raw_windows if isinstance(w, dict)]
    elif isinstance(raw_windows, dict):
        win_list = [raw_windows]
    else:
        win_list = []
    parts = []
    for w in win_list:
        rem = w.get("remaining")
        lim = w.get("limit")
        unit = w.get("unit")
        pct = w.get("remaining_pct")
        amt = None
        if _is_num(rem) and _is_num(lim):
            amt = f"余{_fmt_quota_amount(rem, unit)}/{_fmt_quota_amount(lim, unit)}"
            if _is_num(pct):
                amt += f"({float(pct):.1f}%)"
            elif float(lim) > 0:
                amt += f"({(float(rem) / float(lim)) * 100.0:.1f}%)"
        elif _is_num(rem):
            amt = f"余{_fmt_quota_amount(rem, unit)}"
            if _is_num(pct):
                amt += f"({float(pct):.1f}%)"
        elif _is_num(pct):
            amt = f"余{float(pct):.1f}%"
        if not amt:
            continue
        reset_at = str(w.get("reset_at") or "").strip()
        seg = f"{amt}，重置 {reset_at}" if reset_at else amt
        if len(win_list) > 1:
            w_tag = str(w.get("window") or w.get("id") or "").strip()
            if w_tag:
                seg = f"{w_tag} {seg}"
        parts.append(seg)
    if parts:
        return f"{label_s}：{'; '.join(parts)}"
    return label_s


def _fmt_pct(val):
    fv = float(val)
    if math.isfinite(fv) and abs(fv - round(fv)) < 1e-6:
        return f"{int(round(fv))}%"
    return f"{fv:.1f}%"


def _window_display_name(w, fallback_name=""):
    raw = str(w.get("window") or w.get("id") or fallback_name or "").strip()
    if not raw:
        return ""
    return _QUOTA_WINDOW_LABELS.get(raw.casefold(), raw)


def _format_quota_windows(q_obj):
    if not isinstance(q_obj, dict):
        return None
    raw_windows = q_obj.get("windows")
    win_items = []
    if isinstance(raw_windows, list):
        for w in raw_windows:
            if isinstance(w, dict):
                win_items.append(("", w))
    elif isinstance(raw_windows, dict):
        window_fields = {"remaining", "remaining_pct", "limit", "used", "reset_at", "window", "id", "unit"}
        if any(k in window_fields for k in raw_windows):
            win_items.append(("", raw_windows))
        else:
            for wk, wv in raw_windows.items():
                if isinstance(wv, dict):
                    win_items.append((str(wk).strip(), wv))
    if not win_items:
        return None
    parts = []
    for fallback_name, w in win_items:
        rem = w.get("remaining")
        lim = w.get("limit")
        unit = w.get("unit")
        pct = w.get("remaining_pct")
        amt = None
        if _is_num(rem) and _is_num(lim):
            amt = f"剩 {_fmt_quota_amount(rem, unit)}/{_fmt_quota_amount(lim, unit)}"
            if _is_num(pct):
                amt += f"（{_fmt_pct(pct)}）"
            elif float(lim) > 0:
                amt += f"（{_fmt_pct((float(rem) / float(lim)) * 100.0)}）"
        elif _is_num(rem):
            amt = f"剩 {_fmt_quota_amount(rem, unit)}"
            if _is_num(pct):
                amt += f"（{_fmt_pct(pct)}）"
        elif _is_num(pct):
            amt = f"剩 {_fmt_pct(pct)}"
        if not amt:
            continue
        reset_at = str(w.get("reset_at") or "").strip()
        w_name = _window_display_name(w, fallback_name=fallback_name)
        seg = f"{w_name}{amt}" if w_name else amt
        if reset_at:
            seg += f"（重置 {reset_at}）"
        parts.append(seg)
    if not parts:
        return None
    txt = "，".join(parts)
    raw_shared = q_obj.get("shared_with")
    shared = []
    if isinstance(raw_shared, list):
        for s in raw_shared:
            if isinstance(s, str):
                ss = s.strip()
                if ss and "@" not in ss:
                    shared.append(ss)
    ag = q_obj.get("account_group")
    ag_s = ag.strip() if isinstance(ag, str) and "@" not in ag else ""
    if shared:
        share_txt = f"与 {'、'.join(shared)} 共用"
        if ag_s:
            share_txt += f"（账号组 {ag_s}）"
        txt += f"；{share_txt}"
    elif ag_s:
        txt += f"；账号组 {ag_s}"
    return txt


def _resolve_single_harness_quota(q_obj, channel_quotas=None):
    if isinstance(q_obj, str):
        return q_obj.strip() or None
    if not isinstance(q_obj, dict):
        return None
    ch = q_obj.get("channel")
    has_ch = isinstance(ch, str) and bool(ch.strip())
    has_label = isinstance(q_obj.get("label"), str) and bool(q_obj.get("label").strip())
    has_windows = bool(q_obj.get("windows"))
    if has_label and (has_windows or not has_ch):
        return _format_quota_label(q_obj)
    if has_ch:
        ch_name = ch.strip()
        q_hit = (channel_quotas or {}).get(ch_name.casefold())
        if q_hit is not None:
            txt = _format_channel_quota(q_hit, channel_name=ch_name, include_reset=True)
            if txt:
                return txt
        # Channel not tracked in channel_quotas: pass through harness description verbatim
        return _pick_text_note(q_obj)
    if has_windows:
        txt = _format_quota_windows(q_obj)
        if txt:
            return txt
    return _pick_text_note(q_obj)


def _format_harness_quota_lines(h, channel_quotas=None, matched_model=None):
    if not isinstance(h, dict):
        return []
    q = h.get("quota")
    if not isinstance(q, dict):
        return []
    # Case 0: explicit quota.label with windows or without channel
    has_ch = isinstance(q.get("channel"), str) and bool(q.get("channel").strip())
    has_label = isinstance(q.get("label"), str) and bool(q.get("label").strip())
    has_windows = bool(q.get("windows"))
    if has_label and (has_windows or not has_ch):
        txt = _format_quota_label(q)
        return [f"  额度：{txt}"] if txt else []
    # Case 1: direct channel quota reference
    if has_ch:
        txt = _resolve_single_harness_quota(q, channel_quotas=channel_quotas)
        return [f"  额度：{txt}"] if txt else []
    # Case 1b: direct account windows without label/channel
    if has_windows:
        txt = _format_quota_windows(q)
        if txt:
            return [f"  额度：{txt}"]
    # Case 2: per-model mapping (either nested under by_model/models or direct model->obj dict)
    mapping = None
    for nested_key in ("by_model", "models"):
        if isinstance(q.get(nested_key), dict):
            mapping = q.get(nested_key)
            break
    if mapping is None:
        meta_keys = {
            "channel", "channels_by_model", "label", "windows", "account_group",
            "shared_with", "source", "captured_at", "unavailable_reason",
            "display", "note", "summary", "description", "text", "message", "status",
        }
        if any(k not in meta_keys and isinstance(v, (dict, str)) for k, v in q.items()):
            mapping = {k: v for k, v in q.items() if k not in meta_keys and isinstance(v, (dict, str))}
    if mapping is not None:
        if matched_model is not None:
            m_name = str(matched_model.get("model") or "").strip()
            m_norm = normalize(m_name)
            hit_val = None
            for mk, mv in mapping.items():
                if normalize(mk) == m_norm:
                    hit_val = mv
                    break
            if hit_val is None:
                return []
            txt = _resolve_single_harness_quota(hit_val, channel_quotas=channel_quotas)
            return [f"  额度：{txt}"] if txt else []
        out = []
        for mk, mv in mapping.items():
            txt = _resolve_single_harness_quota(mv, channel_quotas=channel_quotas)
            if txt:
                out.append(f"  额度（{mk}）：{txt}")
        return out
    # Case 3: plain harness quota description
    txt = _pick_text_note(q)
    return [f"  额度：{txt}"] if txt else []


def _format_pricing(perf_entry, model_entry=None):
    # Priority 1: explicit human-readable pricing.display
    for src in (perf_entry, model_entry):
        if not isinstance(src, dict):
            continue
        pricing = src.get("pricing")
        if isinstance(pricing, dict):
            disp = pricing.get("display")
            if isinstance(disp, str) and disp.strip():
                return disp.strip()
    # Priority 2: structured flags / numeric fields
    for src in (perf_entry, model_entry):
        if not isinstance(src, dict):
            continue
        pricing = src.get("pricing")
        if not isinstance(pricing, dict):
            continue
        p_status = str(pricing.get("status") or "").strip().casefold()
        if pricing.get("verified") is False or p_status in ("unverified", "unknown"):
            return "单价 没核到"
        if (
            pricing.get("free") is True
            or pricing.get("is_free") is True
            or p_status == "free"
            or str(pricing.get("billing") or "").strip().casefold() == "free"
        ):
            return "免费"
        parts = []
        vals = []
        has_io = False
        for label, keys in _PERF_PRICE_KEYS:
            found = None
            for k in keys:
                if _is_num(pricing.get(k)):
                    found = float(pricing[k])
                    break
            if found is not None:
                if label in ("入", "出"):
                    has_io = True
                vals.append(found)
                parts.append(f"{label}{found:g}")
        if parts:
            if has_io and all(v == 0.0 for v in vals):
                return "免费"
            cur = str(pricing.get("currency") or "").strip()
            unit = str(pricing.get("unit") or "").strip()
            if unit.lower().startswith("per_"):
                unit = unit[4:]
            elif unit.lower().startswith("per "):
                unit = unit[4:].strip()
            price_txt = "/".join(parts)
            if cur and unit:
                return f"{price_txt} {cur}/{unit}"
            if cur:
                return f"{price_txt} {cur}"
            return price_txt
        return "单价 没核到"
    for src in (perf_entry, model_entry):
        if isinstance(src, dict):
            policy = src.get("usage_policy")
            if isinstance(policy, dict) and str(policy.get("billing") or "").strip().casefold() == "free":
                return "免费"
    return "单价 没核到"


def _format_performance_line(perf_entry, preferred_use="batch", model_entry=None, window="24h", channel_quotas=None):
    if not isinstance(perf_entry, dict):
        return None
    summary = perf_entry.get("summary") if isinstance(perf_entry.get("summary"), dict) else None
    by_use = perf_entry.get("by_use") if isinstance(perf_entry.get("by_use"), dict) else None
    mixed = False
    bucket = None
    used_use = None
    if by_use is not None:
        cand = by_use.get(preferred_use) if isinstance(by_use.get(preferred_use), dict) else None
        cand_n = cand.get("sample_count") if cand is not None else None
        if cand is not None and _is_num(cand_n) and cand_n >= _PERF_MIN_SAMPLES:
            bucket = cand
            used_use = preferred_use
        elif summary is not None:
            bucket = summary
            mixed = True
        else:
            bucket = cand
    else:
        bucket = summary

    sample_n = None
    if isinstance(bucket, dict) and _is_num(bucket.get("sample_count")):
        sample_n = int(bucket["sample_count"])

    bits = [_format_limits(model_entry, perf_entry=perf_entry)]

    err_rate = bucket.get("error_rate") if isinstance(bucket, dict) else None
    succ_n = bucket.get("success_count") if isinstance(bucket, dict) else None
    if _is_num(err_rate):
        bits.append(f"成功率{(1.0 - float(err_rate)) * 100.0:.1f}%")
    elif _is_num(succ_n) and sample_n is not None and sample_n > 0:
        bits.append(f"成功率{(float(succ_n) / float(sample_n)) * 100.0:.1f}%")
    else:
        bits.append("成功率 没核到")

    ttft = bucket.get("ttft_p50_ms") if isinstance(bucket, dict) else None
    if _is_num(ttft):
        bits.append(f"首字{int(round(float(ttft)))}ms")
    else:
        bits.append("首字 没核到")

    tps = bucket.get("tps_p50") if isinstance(bucket, dict) else None
    if _is_num(tps):
        bits.append(f"速度{float(tps):.1f}tok/s")
    else:
        bits.append("速度 没核到")

    cache_ratio = bucket.get("cache_read_ratio") if isinstance(bucket, dict) else None
    if _is_num(cache_ratio):
        bits.append(f"缓存{float(cache_ratio) * 100.0:.1f}%")
    else:
        bits.append("缓存 没核到")

    bits.append(_format_pricing(perf_entry, model_entry=model_entry))

    win = str(perf_entry.get("window") or window or "24h").strip() or "24h"
    if sample_n is not None:
        bits.append(f"样本{sample_n}(样本少)" if sample_n < _PERF_MIN_SAMPLES else f"样本{sample_n}")
    else:
        bits.append("样本 没核到")

    if used_use in _BY_USE_LABELS:
        bits.append(_BY_USE_LABELS[used_use])
    elif mixed:
        bits.append("各种用法混在一起")
        if by_use is not None:
            use_notes = []
            for uk in ("session", "batch"):
                uv = by_use.get(uk) if isinstance(by_use.get(uk), dict) else None
                un = uv.get("sample_count") if uv is not None else None
                if _is_num(un) and int(un) > 0:
                    use_notes.append(f"{_BY_USE_LABELS[uk]}样本{int(un)}")
            if use_notes:
                bits.append("/".join(use_notes))

    quota_txt = _model_quota_suffix(model_entry, perf_entry=perf_entry, channel_quotas=channel_quotas)
    if quota_txt:
        bits.append(quota_txt)

    line = f"  实测({win}): " + " | ".join(bits)
    mf = perf_entry.get("metrics_from")
    if isinstance(mf, str) and mf.strip():
        line += f"（统计来源: {mf.strip()}）"
    return line


def _format_model_line(entry):
    mid = str(entry.get("id") or "")
    st = str(entry.get("status") or "unknown").strip().casefold()
    st_label = _MODEL_STATUS_LABELS.get(st, st or "近 1 小时无实测，可以试")
    use = _model_use(entry)
    use_label = _USE_LABELS[use]
    if use == "not_allowed":
        bits = [f"- {mid} [{use_label}]"]
    else:
        bits = [f"- {mid} [{st_label} | {use_label}]"]
    if st in ("degraded", "down") and entry.get("recover_at"):
        bits.append(f"恢复={entry['recover_at']}")
    if use != "not_allowed":
        bits.append(f"命令: `{_model_bare_cmd(entry)}`")
    conc = entry.get("suggested_concurrency")
    if conc is not None:
        bits.append(f"建议并发={conc}")
    if entry.get("note"):
        bits.append(f"备注: {_short_note(entry['note'], 90)}")
    if entry.get("detail") and st in ("degraded", "down"):
        bits.append(f"详情: {_short_note(entry['detail'], 60)}")
    return " | ".join(bits)


def _format_harness_block(h, matched_model, harnesses_payload, routes_mod, now_ts, perf_index=None, channel_quotas=None, models_index=None):
    gen_at = harnesses_payload.get("generated_at") if isinstance(harnesses_payload, dict) else None
    fresh_s = harnesses_payload.get("freshness_seconds") if isinstance(harnesses_payload, dict) else None
    eff_st, _, stale_reason = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
    has_checked = _has_checked_at(h)
    unresolved = _unresolved_active_issues(h)
    conclusion = _harness_conclusion(eff_st, h, unresolved, stale_reason=stale_reason)
    hid = str(h.get("id") or f"{h.get('host', '?')}/{h.get('harness', '?')}")
    login = _login_label(h.get("login_status"))
    mon_tag = " | 未监控" if h.get("monitored") is False else ""
    ver = f" v{h['version']}" if h.get("version") else ""
    lines = [f"- {hid}{ver}：{conclusion} | 登录：{login}{mon_tag}"]
    if unresolved:
        if eff_st == "down" or has_checked:
            for issue in unresolved:
                lines.append(f"  未恢复故障：{issue}")
        else:
            for issue in unresolved:
                lines.append(f"  备注：{issue}")
    if h.get("recover_at") and eff_st in ("degraded", "down"):
        lines.append(f"  预计恢复：{h['recover_at']}")
    if h.get("model_windows") is not None:
        lines.append("  窗口：" + _short_note(json.dumps(h["model_windows"], ensure_ascii=False), 100))

    if matched_model is not None:
        use = _harness_model_use(matched_model)
        note = f"（{_short_note(matched_model['note'], 70)}）" if matched_model.get("note") else ""
        lines.append(f"  模型：{matched_model.get('model')} [{_USE_LABELS[use]}]{note}")
        if perf_index:
            perf_entry, model_for_limits = _lookup_harness_model_perf_and_limits(
                h, matched_model, perf_index=perf_index, models_index=models_index
            )
            p_line = _format_performance_line(perf_entry, preferred_use="session", model_entry=model_for_limits)
            if p_line:
                lines.append(p_line)
        lines.extend(_format_harness_quota_lines(h, channel_quotas=channel_quotas, matched_model=matched_model))
    else:
        listed = h.get("models") or []
        if listed:
            m_parts = []
            for m in listed:
                if not isinstance(m, dict):
                    continue
                u = _harness_model_use(m)
                m_parts.append(f"{m.get('model')}({_USE_LABELS[u]})")
            if m_parts:
                lines.append("  模型：" + ", ".join(m_parts) + "（未单列模型默认须先问文浩/ask_first）")
            else:
                lines.append("  说明：未在列表单列的模型默认须先问文浩（ask_first）")
        else:
            lines.append("  说明：未在列表单列的模型默认须先问文浩（ask_first）")
        lines.extend(_format_harness_quota_lines(h, channel_quotas=channel_quotas, matched_model=None))

    launch = h.get("launch")
    if isinstance(launch, dict):
        ver_status = str(launch.get("verification") or "").strip().casefold()
        ver_at = str(launch.get("verified_at") or "").strip()
        ver_note = ""
        if ver_status == "verified":
            ver_note = f"启动命令核过：{ver_at}" if ver_at else "启动命令核过"
        elif ver_status == "unverified":
            ver_note = f"启动命令未核验（{ver_at}）" if ver_at else "启动命令未核验"
        elif ver_status:
            ver_note = f"启动命令状态：{launch['verification']}（{ver_at}）" if ver_at else f"启动命令状态：{launch['verification']}"
        elif ver_at:
            ver_note = f"启动命令核过：{ver_at}"
        cmd_text = str(launch.get("command") or "")
        remote_entry = launch.get("remote_entry")
        remote_note = ""
        if isinstance(remote_entry, dict) and "跨机：" not in cmd_text:
            prefix = str(remote_entry.get("prefix") or "").strip()
            if prefix:
                remote_note = f"跨机：`{prefix}`"
        if cmd_text:
            cmd_line = f"  启动：`{cmd_text}`"
            if ver_note:
                cmd_line += f" | {ver_note}"
            lines.append(cmd_line)
        elif ver_note:
            lines.append(f"  {ver_note}")
        if remote_note:
            lines.append(f"  {remote_note}")
        lims = launch.get("limitations") or []
        if lims:
            lines.append("  限制：" + "; ".join(_short_note(x, 60) for x in lims[:3]))
    return lines


def _sort_harnesses_by_availability(harnesses, harnesses_payload, routes_mod, now_ts):
    gen_at = harnesses_payload.get("generated_at") if isinstance(harnesses_payload, dict) else None
    fresh_s = harnesses_payload.get("freshness_seconds") if isinstance(harnesses_payload, dict) else None
    ranked = []
    for h in harnesses:
        eff_st, _, _ = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
        ranked.append((_STATUS_RANK.get(eff_st, 2), h))
    ranked.sort(key=lambda pair: pair[0])
    return [h for _, h in ranked]


def _render_host_harnesses(target_host, harnesses_payload, harnesses_meta, models_meta, routes_mod, now_ts, matched_entries=None, perf_index=None, channel_quotas=None, models_index=None):
    host_aliases = harnesses_payload.get("host_aliases") if isinstance(harnesses_payload, dict) else None
    lines = [f"指定机器：{target_host}"]
    for b in (_source_banner("宿主状态", harnesses_meta), _source_banner("模型状态", models_meta)):
        if b:
            lines.append(b)
    lines.append(f"【派 agent / 宿主（{target_host}）】")
    if harnesses_payload is None:
        lines.append("  （宿主状态查不到）")
        return "\n".join(lines)
    if matched_entries is not None:
        for h, m_entry, _ in matched_entries:
            lines.extend(_format_harness_block(h, m_entry, harnesses_payload, routes_mod, now_ts, perf_index=perf_index, channel_quotas=channel_quotas, models_index=models_index))
        return "\n".join(lines)
    all_h = [h for h in (harnesses_payload.get("harnesses") or []) if isinstance(h, dict)]
    host_h = [h for h in all_h if normalize_host(h.get("host") or "", host_aliases) == target_host]
    if not host_h:
        known = sorted({normalize_host(h.get("host") or "", host_aliases) for h in all_h if h.get("host")})
        known_txt = ", ".join(known) if known else "无"
        lines.append(f"  （{target_host} 暂无宿主记录；已知机器：{known_txt}）")
        return "\n".join(lines)
    for h in _sort_harnesses_by_availability(host_h, harnesses_payload, routes_mod, now_ts):
        lines.extend(_format_harness_block(h, None, harnesses_payload, routes_mod, now_ts, channel_quotas=channel_quotas))
    return "\n".join(lines)


def _match_purpose(query):
    text = str(query or "").strip()
    if not text:
        return None
    for name, pat in _PURPOSE_PATTERNS:
        if pat.search(text):
            return name
    return None


def _render_overview(target_host, host_is_explicit, models_payload, models_meta, harnesses_payload, harnesses_meta, routes_mod, now_ts):
    host_aliases = harnesses_payload.get("host_aliases") if isinstance(harnesses_payload, dict) else None
    lines = [
        f"{'指定机器' if host_is_explicit else '当前机器'}：{target_host}"
        f" | models={models_meta['source']} | harnesses={harnesses_meta['source']}"
    ]
    for b in (_source_banner("宿主状态", harnesses_meta), _source_banner("模型状态", models_meta)):
        if b:
            lines.append(b)

    lines.append(f"【宿主 / Harness（{target_host}）】")
    if harnesses_payload is None:
        lines.append("  （宿主状态查不到）")
    else:
        gen_at = harnesses_payload.get("generated_at")
        fresh_s = harnesses_payload.get("freshness_seconds")
        all_h = [h for h in (harnesses_payload.get("harnesses") or []) if isinstance(h, dict)]
        host_h = [h for h in all_h if normalize_host(h.get("host") or "", host_aliases) == target_host]
        if not host_h:
            known = sorted({normalize_host(h.get("host") or "", host_aliases) for h in all_h if h.get("host")})
            known_txt = ", ".join(known) if known else "无"
            lines.append(f"  （{target_host} 暂无宿主记录；已知机器：{known_txt}）")
        else:
            for h in _sort_harnesses_by_availability(host_h, harnesses_payload, routes_mod, now_ts):
                eff_st, _, stale_reason = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
                has_checked = _has_checked_at(h)
                unresolved = _unresolved_active_issues(h)
                conclusion = _harness_conclusion(eff_st, h, unresolved, stale_reason=stale_reason)
                hid = str(h.get("id") or f"{h.get('host', '?')}/{h.get('harness', '?')}")
                login = _login_label(h.get("login_status"))
                extra = []
                if h.get("monitored") is False:
                    extra.append("未监控")
                if h.get("version"):
                    extra.append(f"v{h['version']}")
                if h.get("recover_at") and eff_st in ("degraded", "down"):
                    extra.append(f"预计恢复：{h['recover_at']}")
                if unresolved:
                    if eff_st == "down" or has_checked:
                        extra.append("未恢复故障：" + "；".join(unresolved))
                    else:
                        extra.append("备注：" + "；".join(unresolved))
                ext_txt = " | " + " | ".join(extra) if extra else ""
                lines.append(f"  - {hid}：{conclusion} | 登录：{login}{ext_txt}")

    lines.append("【CPA 模型与工具（8317）】")
    if models_payload is None:
        lines.append("  （模型状态查不到）")
    else:
        data = [m for m in (models_payload.get("data") or []) if isinstance(m, dict)]
        counts = {"ok": 0, "degraded": 0, "down": 0, "unknown": 0}
        direct_ok = []
        ask_ok = 0
        ban_count = 0
        degraded_items = []
        for m in data:
            st = str(m.get("status") or "unknown").strip().casefold()
            if st not in counts:
                st = "unknown"
            counts[st] += 1
            use = _model_use(m)
            if use == "not_allowed":
                ban_count += 1
            elif st == "ok":
                if use == "direct":
                    direct_ok.append(str(m.get("id") or ""))
                else:
                    ask_ok += 1
            if st in ("degraded", "down"):
                tag = str(m.get("id") or "")
                if m.get("recover_at"):
                    tag += f"(预计恢复 {m['recover_at']})"
                degraded_items.append(tag)
        retired_n = len(models_payload.get("retired") or [])
        lines.append(
            f"  状态：ok={counts['ok']} / degraded={counts['degraded']} / down={counts['down']} / 近1h无实测(可试)={counts['unknown']}"
            f" | 不用先问ok={len(direct_ok)} | 须先问ok={ask_ok} | 禁直调={ban_count} | 已下线={retired_n}"
        )
        if direct_ok:
            shown = ", ".join(direct_ok[:6]) + (f" 等{len(direct_ok)}个" if len(direct_ok) > 6 else "")
            lines.append(f"  不用先问(ok)：{shown}")
        if degraded_items:
            shown = ", ".join(degraded_items[:5]) + (f" 等{len(degraded_items)}个" if len(degraded_items) > 5 else "")
            lines.append(f"  异常/降级：{shown}")
    return "\n".join(lines)


def _model_family_and_version(mid):
    """Return ((prefix, family), semver_tuple, snapshot_date_int) for collapsing series."""
    raw = str(mid or "").strip()
    if "/" in raw:
        prefix, bare = raw.split("/", 1)
    else:
        prefix, bare = "", raw
    prefix_key = prefix.strip().casefold()
    bare_key = bare.strip().casefold()
    m = re.match(r"^(.*?)-(\d+(?:[.-]\d+)*)$", bare_key)
    if m and m.group(1):
        family = m.group(1)
        parts = [part for part in re.split(r"[.-]", m.group(2)) if part.isdigit()]
        date_int = 0
        if len(parts) > 1 and len(parts[-1]) == 8 and parts[-1].startswith("20"):
            date_int = int(parts.pop())
        ver = tuple(int(part) for part in parts)
        return (prefix_key, family), ver, date_int
    return (prefix_key, bare_key), (), 0


def _collapse_cpa_candidates(candidates):
    """Pick 1 best representative per (prefix, family): healthiest status, then latest version."""
    groups = {}
    for cand in candidates:
        fam_key, ver, date_int = _model_family_and_version(cand["id"])
        cand["_ver"] = ver
        cand["_date"] = date_int
        groups.setdefault(fam_key, []).append(cand)
    reps = []
    for members in groups.values():
        # Stable sorts: id asc -> (semver, snapshot_date) desc -> status rank asc
        members.sort(key=lambda c: c["id"])
        members.sort(key=lambda c: (c["_ver"], c["_date"]), reverse=True)
        members.sort(key=lambda c: c["rank"])
        best = dict(members[0])
        if len(members) > 1:
            best["line"] = f"{best['line']}（+{len(members) - 1}同系列）"
        reps.append(best)
    return reps


def _render_purpose(purpose, target_host, host_is_explicit, models_payload, models_meta, harnesses_payload, harnesses_meta, routes_mod, now_ts, perf_index=None, channel_quotas=None, models_index=None):
    host_aliases = harnesses_payload.get("host_aliases") if isinstance(harnesses_payload, dict) else None
    lines = [f"用途：{_PURPOSE_LABELS[purpose]}（{'指定机器' if host_is_explicit else '当前机器'}：{target_host}）"]
    for b in (_source_banner("模型状态", models_meta), _source_banner("宿主状态", harnesses_meta)):
        if b:
            lines.append(b)

    direct_cpa = []
    ask_cpa = []
    direct_harness = []
    ask_harness = []
    matched_ids = set()
    vision_ban_ids = []

    if isinstance(models_payload, dict):
        for m in models_payload.get("data") or []:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if purpose == "vision" and isinstance(m.get("note"), str) and _VISION_BAN_RE.search(m["note"]):
                if mid:
                    vision_ban_ids.append(mid)
            purposes = [str(p).strip().casefold() for p in (m.get("purposes") or []) if isinstance(p, str)]
            if purpose not in purposes:
                continue
            use = _model_use(m)
            if use == "not_allowed":
                continue
            matched_ids.add(normalize(mid))
            if "/" in mid:
                matched_ids.add(normalize(mid.rsplit("/", 1)[-1]))
            st = str(m.get("status") or "unknown").strip().casefold()
            if st not in _STATUS_RANK:
                st = "unknown"
            st_label = _MODEL_STATUS_LABELS.get(st, st or "近 1 小时无实测，可以试")
            conc = f" 并发{m['suggested_concurrency']}" if m.get("suggested_concurrency") is not None else ""
            item_line = f"- {mid} [{st_label}]{conc} `{_model_bare_cmd(m)}`"
            perf_entry = _lookup_performance(perf_index, mid)
            perf_line = _format_performance_line(perf_entry, preferred_use="batch", model_entry=m, channel_quotas=channel_quotas)
            extra_lines = []
            if not perf_line:
                q_txt = _model_quota_suffix(m, None, channel_quotas=channel_quotas)
                if q_txt:
                    extra_lines.append(f"  额度：{q_txt}")
            cand = {"id": mid, "rank": _STATUS_RANK[st], "kind_rank": 1, "line": item_line, "perf_line": perf_line, "extra_lines": extra_lines, "entry": m}
            if use == "direct":
                direct_cpa.append(cand)
            else:
                ask_cpa.append(cand)

    if isinstance(harnesses_payload, dict):
        gen_at = harnesses_payload.get("generated_at")
        fresh_s = harnesses_payload.get("freshness_seconds")
        any_declared = any(
            isinstance(m, dict) and isinstance(m.get("purposes"), list) and m.get("purposes")
            for h in (harnesses_payload.get("harnesses") or []) if isinstance(h, dict)
            for m in (h.get("models") or [])
        )
        for h in harnesses_payload.get("harnesses") or []:
            if not isinstance(h, dict):
                continue
            if h.get("installed") is False:
                continue
            if normalize_host(h.get("host") or "", host_aliases) != target_host:
                continue
            eff_st, _, stale_reason = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
            if eff_st == "down":
                continue
            hid = str(h.get("id") or f"{h.get('host', '?')}/{h.get('harness', '?')}")
            st_rank = _STATUS_RANK.get(eff_st, 2)
            if eff_st == "ok":
                p_st_label = "现在能用"
            elif eff_st == "degraded":
                p_st_label = "现在降级异常"
            else:
                p_st_label = "不知道现在能不能用，可试一次，试成前别说能用"
            for m in h.get("models") or []:
                if not isinstance(m, dict):
                    continue
                use = _harness_model_use(m)
                if use == "not_allowed":
                    continue
                m_purposes = [str(p).strip().casefold() for p in (m.get("purposes") or []) if isinstance(p, str)]
                include = False
                if m_purposes:
                    include = purpose in m_purposes
                elif not any_declared:
                    if purpose == "coding_cheap" and use == "direct":
                        include = True
                    elif purpose == "strong_review" and use == "ask_first":
                        include = True
                if not include:
                    continue
                mon_note = " | 未监控" if h.get("monitored") is False and eff_st == "unknown" else ""
                stale_note = f" | {stale_reason}" if stale_reason else ""
                h_line = f"- {hid}:{m.get('model')} [{p_st_label}{stale_note}{mon_note}]"
                m_name = m.get("model")
                perf_entry, model_for_limits = _lookup_harness_model_perf_and_limits(
                    h, m, perf_index=perf_index, models_index=models_index
                )
                perf_line = _format_performance_line(perf_entry, preferred_use="session", model_entry=model_for_limits)
                extra_lines = _format_harness_quota_lines(h, channel_quotas=channel_quotas, matched_model=m)
                cand = {"id": f"{hid}:{m_name}", "rank": st_rank, "kind_rank": 0, "line": h_line, "perf_line": perf_line, "extra_lines": extra_lines}
                if use == "direct":
                    direct_harness.append(cand)
                else:
                    ask_harness.append(cand)

    direct_all = sorted(
        _collapse_cpa_candidates(direct_cpa) + direct_harness,
        key=lambda c: (c["rank"], c["kind_rank"], c["id"]),
    )
    ask_all = sorted(
        _collapse_cpa_candidates(ask_cpa) + ask_harness,
        key=lambda c: (c["rank"], c["kind_rank"], c["id"]),
    )

    def _cap(items, limit=4):
        out = []
        for c in items[:limit]:
            out.append(c["line"])
            if c.get("perf_line"):
                out.append(c["perf_line"])
            for ex in c.get("extra_lines") or ():
                out.append(ex)
        if len(items) > limit:
            out.append(f"- ...另 {len(items) - limit} 项")
        return out

    if direct_all:
        lines.append("不用先问（direct）：")
        lines.extend(_cap(direct_all, 4))
    else:
        lines.append("不用先问（direct）：无")

    if ask_all:
        lines.append("须先问文浩（ask_first）：")
        lines.extend(_cap(ask_all, 4))

    if vision_ban_ids:
        lines.append("注意：备注标明看不到图、勿用于看图：" + ", ".join(vision_ban_ids[:4]))

    if isinstance(models_payload, dict):
        retired_notes = []
        for r in models_payload.get("retired") or []:
            if not isinstance(r, dict):
                continue
            rep = normalize(r.get("replacement") or "")
            if rep and rep in matched_ids:
                retired_notes.append(f"{r.get('id')}→{r.get('replacement')}")
        if retired_notes:
            lines.append("已下线提醒：" + ", ".join(retired_notes[:3]) + "（禁止静默替换）")

    shown_direct_entries = [c["entry"] for c in direct_all[:4] if c.get("entry")]
    lines.extend(_render_direct_examples(shown_direct_entries))
    lines.append(STOP_ASK_FALLBACK)
    return "\n".join(lines)

def _fuzzy_suggestions(raw_query, models_payload, harnesses_payload, target_host, host_aliases, limit=5):
    q = normalize(raw_query)
    candidates = []
    seen = set()

    def add(name, label, extra=""):
        key = (label, name)
        if not name or key in seen:
            return
        seen.add(key)
        n_norm = normalize(name)
        score = difflib.SequenceMatcher(None, q, n_norm).ratio()
        if q and n_norm and min(len(q), len(n_norm)) >= 3 and (q in n_norm or n_norm in q):
            score = max(score, 0.72)
        candidates.append((score, name, label, extra))

    if isinstance(models_payload, dict):
        for m in models_payload.get("data") or []:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "")
            st_key = str(m.get("status") or "unknown").strip().casefold()
            st_lbl = _MODEL_STATUS_LABELS.get(st_key, st_key)
            add(mid, "CPA", st_lbl)
            for a in _iter_aliases(m):
                add(mid, "CPA", f"{st_lbl}, 别名={a}")
        for r in models_payload.get("retired") or []:
            if isinstance(r, dict):
                add(str(r.get("id") or ""), "已下线", str(r.get("replacement") or ""))

    if isinstance(harnesses_payload, dict):
        for h in harnesses_payload.get("harnesses") or []:
            if not isinstance(h, dict):
                continue
            hid = str(h.get("id") or "")
            is_local = normalize_host(h.get("host") or "", host_aliases) == target_host
            tag = "宿主-当前机" if is_local else "宿主"
            add(hid, tag, str(h.get("status") or "unknown"))
            for m in h.get("models") or []:
                if isinstance(m, dict) and m.get("model"):
                    use_lbl = _harness_model_use(m)
                    add(f"{hid}:{m['model']}", tag, use_lbl)
                    for alias in _iter_aliases(m):
                        a_norm = normalize(alias)
                        score = difflib.SequenceMatcher(None, q, a_norm).ratio()
                        if q and a_norm and min(len(q), len(a_norm)) >= 3 and (q in a_norm or a_norm in q):
                            score = max(score, 0.72)
                        candidates.append((score, f"{hid}:{m['model']}", tag, f"{use_lbl}, 别名={alias}"))
        for r in harnesses_payload.get("retired") or []:
            if isinstance(r, dict):
                add(str(r.get("id") or ""), "已下线", str(r.get("replacement") or ""))

    candidates.sort(key=lambda x: (-x[0], x[1]))
    dedup = []
    seen_names = set()
    for score, name, label, extra in candidates:
        if score < _MIN_FUZZY_SCORE:
            continue
        if name in seen_names:
            continue
        seen_names.add(name)
        dedup.append({"id": name, "kind": label, "extra": extra, "score": round(score, 3)})
        if len(dedup) >= limit:
            break
    return dedup


def _fetch_both(base_url=None, cache_dir=None, timeout=None, routes_mod=None):
    if routes_mod is None:
        routes_mod = _load_routes_module()
    t = routes_mod.DEFAULT_STATUS_TIMEOUT if timeout is None else timeout
    models_payload, models_meta = routes_mod.fetch_status_endpoint(
        "models", base_url=base_url, cache_dir=cache_dir, timeout=t
    )
    harnesses_payload, harnesses_meta = routes_mod.fetch_status_endpoint(
        "harnesses", base_url=base_url, cache_dir=cache_dir, timeout=t
    )
    return models_payload, models_meta, harnesses_payload, harnesses_meta


def _fetch_performance(base_url=None, cache_dir=None, timeout=None, routes_mod=None, window="24h"):
    if routes_mod is None:
        routes_mod = _load_routes_module()
    fn = getattr(routes_mod, "fetch_performance_endpoint", None)
    if not callable(fn):
        return None
    t = routes_mod.DEFAULT_STATUS_TIMEOUT if timeout is None else timeout
    try:
        payload, _meta = fn(base_url=base_url, cache_dir=cache_dir, timeout=t, window=window)
        return payload
    except Exception:
        return None


def _prepare_host_and_query(raw_query, explicit_host, harnesses_payload, host_aliases):
    raw_s = str(raw_query).strip()
    if explicit_host and str(explicit_host).strip():
        target = normalize_host(explicit_host, host_aliases)
        ext_host, rest = extract_host_from_query(raw_s, host_aliases=host_aliases, harnesses_payload=harnesses_payload)
        if ext_host is not None and ext_host == target:
            return target, rest, True, False
        return target, raw_s, True, False
    extracted_host, rest = extract_host_from_query(raw_s, host_aliases=host_aliases, harnesses_payload=harnesses_payload)
    if extracted_host is not None:
        return extracted_host, rest, True, True
    return detect_current_host(host_aliases), raw_s, False, False


def ask_query(name, *, host=None, base_url=None, cache_dir=None, timeout=None, now_ts=None):
    """Return (text, exit_code) for `ask` / MCP `agents_ask`."""
    if _is_gateway_query(name):
        return GATEWAY_POINTER, 0

    routes_mod = _load_routes_module()
    models_payload, models_meta, harnesses_payload, harnesses_meta = _fetch_both(
        base_url=base_url, cache_dir=cache_dir, timeout=timeout, routes_mod=routes_mod
    )
    has_creds = routes_mod.has_gateway_credentials()
    creds_notice = f"提示：{routes_mod.NO_GATEWAY_CREDS_MSG}"
    if models_payload is None and harnesses_payload is None:
        msg = (
            f"{BOTH_DOWN_STOP_MSG}\n"
            f"模型状态：查不到（{models_meta.get('error')}）\n"
            f"宿主状态：查不到（{harnesses_meta.get('error')}）"
        )
        if not has_creds:
            msg = f"{msg}\n{creds_notice}"
        return msg, 2

    perf_payload = _fetch_performance(
        base_url=base_url, cache_dir=cache_dir, timeout=timeout, routes_mod=routes_mod
    )
    text, rc = _render_ask_with_payloads(
        name, host, models_payload, models_meta, harnesses_payload, harnesses_meta, routes_mod, now_ts,
        perf_payload=perf_payload,
    )
    if not has_creds:
        text = f"{creds_notice}\n{text}"
    if models_payload is None:
        text = f"{MODELS_DOWN_STOP_MSG}\n{text}"
    return text, rc


def _render_ask_with_payloads(name, host, models_payload, models_meta, harnesses_payload, harnesses_meta, routes_mod, now_ts, perf_payload=None):

    perf_index = _build_performance_index(perf_payload)
    models_index = _build_models_index(models_payload)
    channel_quotas = _get_channel_quotas(models_payload)
    host_aliases = harnesses_payload.get("host_aliases") if isinstance(harnesses_payload, dict) else None
    target_host, effective_query, host_is_explicit, host_from_text = _prepare_host_and_query(
        name, host, harnesses_payload, host_aliases
    )
    if now_ts is None:
        now_ts = time.time()

    # Priority 1: retired match across both endpoints
    retired_hits = _match_retired(effective_query, models_payload, harnesses_payload)
    if not retired_hits and effective_query != str(name).strip():
        retired_hits = _match_retired(name, models_payload, harnesses_payload)
    if retired_hits:
        lines = []
        for b in (_source_banner("模型状态", models_meta), _source_banner("宿主状态", harnesses_meta)):
            if b:
                lines.append(b)
        for src_label, item in retired_hits:
            lines.extend(_retired_lines(item, src_label))
        return "\n".join(lines), 0

    # Explicit host-only or natural-language host query (e.g. "host-a", "host-a all", "host-a 上能用什么")
    if host_is_explicit and (normalize(effective_query) in _HOST_ALL_QUERIES or _is_host_only_filler(effective_query)):
        return _render_host_harnesses(
            target_host, harnesses_payload, harnesses_meta, models_meta, routes_mod, now_ts,
            channel_quotas=channel_quotas,
        ), 0

    # Priority 2: exact ID / alias / harness-model / family match across both endpoints
    harness_hits = _match_harness_entries(effective_query, harnesses_payload, target_host, host_aliases, host_scoped=host_from_text)
    if not harness_hits:
        multi_hits = _match_multi_harness_tokens(
            effective_query, harnesses_payload, target_host, host_aliases, host_is_explicit=host_is_explicit
        )
        if multi_hits:
            return _render_host_harnesses(
                target_host, harnesses_payload, harnesses_meta, models_meta, routes_mod, now_ts,
                matched_entries=multi_hits, perf_index=perf_index, channel_quotas=channel_quotas, models_index=models_index,
            ), 0
    matched_by_harness_name = any(by_h for _, _, by_h in harness_hits)
    model_hits = _match_model_entries(effective_query, models_payload)
    if host_from_text and matched_by_harness_name:
        q_norm = normalize(effective_query)
        model_hits = [
            m for m in model_hits
            if q_norm == normalize(m.get("id") or "")
            or q_norm in {normalize(a) for a in _iter_aliases(m)}
        ]

    q_norm_eff = normalize(effective_query)
    is_claude_native = q_norm_eff in _CLAUDE_NATIVE_FAMILIES or bool(_CLAUDE_NATIVE_RE.match(q_norm_eff))
    if not harness_hits and not is_claude_native and harnesses_payload is not None:
        cross_name_hits = _match_cross_host_harnesses_by_name(
            effective_query, harnesses_payload, target_host, host_aliases, routes_mod, now_ts
        )
        if cross_name_hits:
            canon_names = []
            hosts_found = []
            for h in cross_name_hits:
                hn = str(h.get("harness") or "").strip()
                if hn and hn not in canon_names:
                    canon_names.append(hn)
                hh = normalize_host(h.get("host") or "", host_aliases)
                if hh and hh not in hosts_found:
                    hosts_found.append(hh)
            display_harness = canon_names[0] if len(canon_names) == 1 else effective_query
            lines = [f"{target_host} 上没有 {display_harness}；{'、'.join(hosts_found)} 有"]
            for b in (_source_banner("宿主状态", harnesses_meta), _source_banner("模型状态", models_meta)):
                if b:
                    lines.append(b)
            for h in cross_name_hits:
                lines.extend(
                    _format_harness_block(
                        h, None, harnesses_payload, routes_mod, now_ts,
                        perf_index=perf_index, channel_quotas=channel_quotas, models_index=models_index,
                    )
                )
            if model_hits:
                lines.append("【直接调 API / 模型（CPA 8317）】")
                for m in model_hits:
                    lines.append(_format_model_line(m))
                    if _model_use(m) != "not_allowed":
                        perf_entry = _lookup_performance(perf_index, m.get("id")) if perf_index else None
                        p_line = _format_performance_line(
                            perf_entry, preferred_use="batch", model_entry=m, channel_quotas=channel_quotas
                        )
                        if p_line:
                            lines.append(p_line)
                        else:
                            q_txt = _model_quota_suffix(m, None, channel_quotas=channel_quotas)
                            if q_txt:
                                lines.append(f"  额度：{q_txt}")
                lines.extend(_render_direct_examples(model_hits))
            return "\n".join(lines), 0

    cross_host_hits = []
    if not matched_by_harness_name and not is_claude_native:
        local_active = any(
            _is_harness_in_service(h, harnesses_payload, routes_mod, now_ts)
            for h, _, _ in harness_hits
        )
        if not local_active and "/" in q_norm_eff:
            local_strong_hits = _match_harnesses_for_model(
                effective_query, harnesses_payload, host_aliases,
                only_host=target_host, active_only=True,
                routes_mod=routes_mod, now_ts=now_ts, model_hits=model_hits,
                strong_only=True,
            )
            if local_strong_hits:
                existing_pairs = {
                    (normalize(h.get("id") or ""), normalize((m or {}).get("model") or ""))
                    for h, m, _ in harness_hits
                }
                for tup in local_strong_hits:
                    key_pair = (normalize(tup[0].get("id") or ""), normalize((tup[1] or {}).get("model") or ""))
                    if key_pair not in existing_pairs:
                        harness_hits.append(tup)
                        existing_pairs.add(key_pair)
                local_active = True
            else:
                local_any_hits = _match_harnesses_for_model(
                    effective_query, harnesses_payload, host_aliases,
                    only_host=target_host, active_only=True,
                    routes_mod=routes_mod, now_ts=now_ts, model_hits=model_hits,
                )
                if local_any_hits:
                    local_active = True
        if not local_active and harnesses_payload is not None:
            cross_host_hits = _match_harnesses_for_model(
                effective_query, harnesses_payload, host_aliases,
                exclude_host=target_host, active_only=True,
                routes_mod=routes_mod, now_ts=now_ts, model_hits=model_hits,
            )

    if harness_hits or model_hits or cross_host_hits or is_claude_native:
        shown_host = target_host
        exact_harness = next(
            (h for h, _, by_h in harness_hits if by_h and normalize(h.get("id") or "") == q_norm_eff),
            None,
        )
        if exact_harness is not None:
            shown_host = normalize_host(exact_harness.get("host") or target_host, host_aliases)
            host_is_explicit = True
        lines = [f"{'指定机器' if host_is_explicit else '当前机器'}：{shown_host}"]
        for b in (_source_banner("宿主状态", harnesses_meta), _source_banner("模型状态", models_meta)):
            if b:
                lines.append(b)
        if harness_hits or is_claude_native:
            lines.append(f"【派 agent / 宿主（{shown_host}）】")
            if is_claude_native:
                lines.append(f"- {_CLAUDE_NATIVE_NOTE}")
            for h, m_entry, _ in harness_hits:
                lines.extend(_format_harness_block(h, m_entry, harnesses_payload, routes_mod, now_ts, perf_index=perf_index, channel_quotas=channel_quotas, models_index=models_index))
        if cross_host_hits:
            host_word = f"{shown_host} " if host_is_explicit else "本机"
            miss_word = "无在役对应客户端" if harness_hits else "无对应客户端"
            lines.append(f"【其他机器可用宿主（{host_word}{miss_word}）】")
            for h, m_entry, _ in cross_host_hits:
                lines.extend(_format_harness_block(h, m_entry, harnesses_payload, routes_mod, now_ts, perf_index=perf_index, channel_quotas=channel_quotas, models_index=models_index))
        if model_hits:
            lines.append("【直接调 API / 模型（CPA 8317）】")
            for m in model_hits:
                lines.append(_format_model_line(m))
                if _model_use(m) != "not_allowed":
                    perf_entry = _lookup_performance(perf_index, m.get("id")) if perf_index else None
                    p_line = _format_performance_line(
                        perf_entry, preferred_use="batch", model_entry=m, channel_quotas=channel_quotas
                    )
                    if p_line:
                        lines.append(p_line)
                    else:
                        q_txt = _model_quota_suffix(m, None, channel_quotas=channel_quotas)
                        if q_txt:
                            lines.append(f"  额度：{q_txt}")
            lines.extend(_render_direct_examples(model_hits))
        return "\n".join(lines), 0

    # Priority 3: dynamic purpose match
    purpose = _match_purpose(effective_query)
    if purpose == "overview":
        return _render_overview(
            target_host, host_is_explicit, models_payload, models_meta, harnesses_payload, harnesses_meta, routes_mod, now_ts
        ), 0
    if purpose is not None:
        return _render_purpose(
            purpose, target_host, host_is_explicit, models_payload, models_meta, harnesses_payload, harnesses_meta, routes_mod, now_ts,
            perf_index=perf_index, channel_quotas=channel_quotas, models_index=models_index,
        ), 0

    # Priority 4: fuzzy top-5 suggestions
    suggestions = _fuzzy_suggestions(effective_query, models_payload, harnesses_payload, target_host, host_aliases, limit=5)
    lines = [f"未匹配：{name}（{'指定机器' if host_is_explicit else '当前机器'}：{target_host}）"]
    for b in (_source_banner("宿主状态", harnesses_meta), _source_banner("模型状态", models_meta)):
        if b:
            lines.append(b)
    if suggestions:
        lines.append("相近候选：")
        for s in suggestions:
            extra = f" ({s['extra']})" if s.get("extra") else ""
            lines.append(f"- {s['id']} [{s['kind']}]{extra}")
    else:
        lines.append("（无相近候选；可查 `agents-query.py show models` / `show harnesses` / `show gateway`）")
    return "\n".join(lines), 1


def resolve_target(name, *, host=None, base_url=None, cache_dir=None, timeout=None, now_ts=None):
    """Structured dual-endpoint resolution for callers and `agents-query.py resolve`."""
    routes_mod = _load_routes_module()
    models_payload, models_meta, harnesses_payload, harnesses_meta = _fetch_both(
        base_url=base_url, cache_dir=cache_dir, timeout=timeout, routes_mod=routes_mod
    )
    if models_payload is None and harnesses_payload is None:
        raise RuntimeError(
            f"{BOTH_DOWN_STOP_MSG}\n"
            f"模型状态与宿主状态均不可用：models={models_meta.get('error')}; harnesses={harnesses_meta.get('error')}"
        )

    host_aliases = harnesses_payload.get("host_aliases") if isinstance(harnesses_payload, dict) else None
    target_host, effective_query, _, host_from_text = _prepare_host_and_query(name, host, harnesses_payload, host_aliases)
    if now_ts is None:
        now_ts = time.time()
    cpa_base = routes_mod.cpa_base_url(base_url)
    source_meta = {"models": models_meta["source"], "harnesses": harnesses_meta["source"]}

    retired_hits = _match_retired(effective_query, models_payload, harnesses_payload)
    if retired_hits:
        src_label, item = retired_hits[0]
        rep = item.get("replacement")
        notice = (
            f"已下线，禁止静默替换：先告诉用户它已下线，问要不要换成 {rep}，不要自己换。"
            if rep else "已下线，禁止静默替换：无替代项，先告诉用户它已下线，不要自己换。"
        )
        src_list = [s.strip() for s in src_label.split(",") if s.strip()]
        return {
            "status": "unavailable",
            "id": item.get("id"),
            "kind": f"retired_{src_list[0]}" if src_list else "retired",
            "sources": src_list,
            "state": "unavailable",
            "replacement": rep,
            "notice": notice,
            "note": item.get("note"),
            "host": target_host,
            "source": source_meta,
        }

    harness_hits = _match_harness_entries(effective_query, harnesses_payload, target_host, host_aliases, host_scoped=host_from_text)
    model_hits = _match_model_entries(effective_query, models_payload)
    if host_from_text and any(by_h for _, _, by_h in harness_hits):
        q_norm = normalize(effective_query)
        model_hits = [
            m for m in model_hits
            if q_norm == normalize(m.get("id") or "")
            or q_norm in {normalize(a) for a in _iter_aliases(m)}
        ]

    candidates = []
    for h, m_entry, _ in harness_hits:
        gen_at = harnesses_payload.get("generated_at") if isinstance(harnesses_payload, dict) else None
        fresh_s = harnesses_payload.get("freshness_seconds") if isinstance(harnesses_payload, dict) else None
        eff_st, _, stale_reason = effective_harness_status(h, gen_at, fresh_s, now_ts=now_ts, routes_mod=routes_mod)
        has_checked = _has_checked_at(h)
        unresolved = _unresolved_active_issues(h)
        conclusion = _harness_conclusion(eff_st, h, unresolved, stale_reason=stale_reason)
        use = _harness_model_use(m_entry) if m_entry is not None else "ask_first"
        if eff_st == "down":
            h_state = "down"
            h_status_label = "现在不能用"
            if has_checked and unresolved:
                reasons = [f"存在未恢复故障：{'；'.join(unresolved)}"]
                if stale_reason:
                    reasons.append(stale_reason)
                h_notice = f"现在不能用（{'；'.join(reasons)}）"
            else:
                h_notice = conclusion
        elif eff_st == "ok":
            h_state = "available"
            h_status_label = "现在能用"
            h_notice = None
        elif eff_st == "degraded":
            h_state = "degraded"
            h_status_label = "现在降级异常"
            h_notice = conclusion
        else:
            h_state = "unknown"
            h_status_label = conclusion
            h_notice = conclusion
        h_cand = {
            "id": h.get("id"),
            "kind": "harness",
            "host": normalize_host(h.get("host") or "", host_aliases),
            "model": m_entry.get("model") if m_entry else h.get("default_model"),
            "state": h_state,
            "status_label": h_status_label,
            "stale_reason": stale_reason,
            "login_status": h.get("login_status") or "unknown",
            "use": use,
            "ask_first": use != "direct",
            "command": (h.get("launch") or {}).get("command") if isinstance(h.get("launch"), dict) else None,
            "note": m_entry.get("note") if m_entry else None,
        }
        if unresolved and (eff_st == "down" or has_checked):
            h_cand["active_issues"] = unresolved
        if h.get("recover_at") and eff_st in ("degraded", "down"):
            h_cand["recover_at"] = h["recover_at"]
        if h_notice:
            h_cand["notice"] = h_notice
        candidates.append(h_cand)

    for m in model_hits:
        kind = str(m.get("entry_kind") or m.get("type") or "model")
        st = str(m.get("status") or "unknown").strip().casefold()
        use = _model_use(m)
        if use == "not_allowed":
            m_state = "not_allowed"
            m_cmd = None
            m_notice = "禁止直调 API (not_allowed)"
        else:
            m_state = "available" if st == "ok" else ("unavailable" if st == "down" else st)
            m_cmd = _model_bare_cmd(m)
            if st == "unknown":
                m_notice = _UNKNOWN_HARNESS_CONCLUSION
            elif st == "down":
                m_notice = "现在不能用"
            else:
                m_notice = None
        cand = {
            "id": m.get("id"),
            "kind": "tool" if kind == "tool" else "model",
            "model": m.get("id"),
            "state": m_state,
            "status_label": _MODEL_STATUS_LABELS.get(st, st or "近 1 小时无实测，可以试"),
            "use": use,
            "ask_first": use != "direct",
            "api_id": "tool" if kind == "tool" else "cpa",
            "base_url": f"{cpa_base}/tool" if kind == "tool" else f"{cpa_base}/v1",
            "command": m_cmd,
            "suggested_concurrency": m.get("suggested_concurrency"),
            "note": m.get("note"),
        }
        if m_notice:
            cand["notice"] = m_notice
        candidates.append(cand)

    if not candidates:
        return {
            "status": "not_found",
            "host": target_host,
            "suggestions": _fuzzy_suggestions(effective_query, models_payload, harnesses_payload, target_host, host_aliases, limit=5),
            "source": source_meta,
        }
    if len(candidates) == 1:
        single = dict(candidates[0])
        single["host"] = target_host
        single["source"] = source_meta
        return single
    return {
        "status": "ambiguous",
        "matches": [str(c.get("id") or "") for c in candidates],
        "candidates": candidates,
        "host": target_host,
        "source": source_meta,
    }


def _format_resolved_text(resolved):
    lines = []
    for k, v in resolved.items():
        if isinstance(v, (list, dict, bool)):
            lines.append(f"{k}  {json.dumps(v, ensure_ascii=False)}")
        elif v is not None:
            lines.append(f"{k}  {v}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    ask = commands.add_parser("ask", help="query live models/harnesses status, purpose routing, or gateway pointer")
    ask.add_argument("name")
    ask.add_argument("--host", default=None, help="override target host (default: auto-detect current machine)")
    ask.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds")

    show = commands.add_parser("show", help="show gateway pointer or raw live status JSON")
    show.add_argument("table", choices=("gateway", "models", "harnesses"))
    show.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds")

    resolve = commands.add_parser("resolve", help="resolve a model, tool, or harness against live endpoints")
    resolve.add_argument("name")
    resolve.add_argument("--host", default=None, help="override target host (default: auto-detect current machine)")
    resolve.add_argument("--json", action="store_true", help="emit compact JSON to stdout")
    resolve.add_argument("--live", action="store_true", help="accepted for compatibility (endpoints are live by default)")
    resolve.add_argument("--refresh", action="store_true", help="accepted for compatibility (live fetch runs first)")
    resolve.add_argument("--timeout", type=float, default=None, help="HTTP timeout in seconds")

    args = parser.parse_args(argv)
    try:
        if args.command == "ask":
            text, rc = ask_query(args.name, host=args.host, timeout=args.timeout)
            print(text, file=(sys.stdout if rc == 0 else sys.stderr))
            return rc

        if args.command == "show":
            if args.table == "gateway":
                print(GATEWAY_POINTER)
                return 0
            routes_mod = _load_routes_module()
            t = routes_mod.DEFAULT_STATUS_TIMEOUT if args.timeout is None else args.timeout
            payload, meta = routes_mod.fetch_status_endpoint(args.table, timeout=t)
            if payload is None:
                print(f"{args.table} 状态查不到（{meta.get('error')}）", file=sys.stderr)
                return 2
            if meta["source"] == "cache":
                print(f"{args.table}: cache ({meta.get('cached_at')}; live failed: {meta.get('error')})", file=sys.stderr)
            else:
                print(f"{args.table}: live ({meta.get('url')})", file=sys.stderr)
            if args.table == "harnesses":
                print(
                    "提示：show harnesses 输出的是 /tools-status/harnesses 原始 API JSON（未经客户端新鲜度与故障规则判定）；"
                    "判断现在能不能用请用 agents_ask 或 agents-query.py ask。",
                    file=sys.stderr,
                )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if args.command == "resolve":
            result = resolve_target(args.name, host=args.host, timeout=args.timeout)
            src = result.get("source") if isinstance(result.get("source"), dict) else {}
            if src.get("models") == "unavailable" and src.get("harnesses") != "unavailable":
                print(MODELS_DOWN_STOP_MSG, file=sys.stderr)
            st = result.get("status")
            if st == "not_found":
                if args.json:
                    print(json.dumps(result, ensure_ascii=False))
                print(f"未找到目标：{args.name}", file=sys.stderr)
                return 1
            if st == "ambiguous":
                if args.json:
                    print(json.dumps(result, ensure_ascii=False))
                print(f"名称对应多个目标：{', '.join(result.get('matches') or [])}", file=sys.stderr)
                return 1
            state = result.get("state")
            if state == "unknown":
                if args.json:
                    print(json.dumps(result, ensure_ascii=False))
                else:
                    print(_format_resolved_text(result))
                print(result.get("notice") or _UNKNOWN_HARNESS_CONCLUSION, file=sys.stderr)
                return 0
            if state != "available":
                if args.json:
                    print(json.dumps(result, ensure_ascii=False))
                else:
                    print(_format_resolved_text(result))
                reason = result.get("notice") or result.get("stale_reason") or f"state={state}"
                if state in ("down", "unavailable"):
                    print(reason if str(reason).startswith(("现在不能用", "已下线")) else f"现在不能用 ({state}): {reason}", file=sys.stderr)
                elif state == "degraded":
                    print(reason if str(reason).startswith("现在降级异常") else f"现在降级异常 ({state}): {reason}", file=sys.stderr)
                else:
                    print(f"目标不可用 ({state}): {reason}", file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(_format_resolved_text(result))
            return 0
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
