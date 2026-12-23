#!/usr/bin/env python3
"""Call an LLM API directly over a JSONL batch: concurrent, retried, resumable.

Each input line is one request:
  {"id": "...", "prompt": "..."}                      single user turn
  {"id": "...", "messages": [{"role": ..., "content": ...}, ...]}
optional per line: "system" (overrides --system-file), "params" (merged into the body).

Each output line is one result, appended as soon as it finishes:
  id, ok, text, reasoning, parsed (--json), model (observed), requested_model, api,
  protocol, tokens, usage (raw), finish, latency_s, attempts, t, error, fp.
tokens.reasoning is 0 on chat and null on Messages when the route does not report a
thinking-token count (Messages usually does not); whether the model thought is then seen
in "reasoning".
Rerunning with the same --out skips ids whose last record is ok and whose request
fingerprint (protocol + full body) is unchanged; failed or changed ids run again.

Thinking is on by default: a request that sets neither reasoning_effort nor thinking (in --param
or in its line's "params") gets reasoning_effort=high on chat and thinking={"type":"enabled"} on
Messages. --no-think drops this default; switches set explicitly are still sent.

Stable content (instructions, rubric, shared context) belongs in the system prompt
or at the start of the messages so that provider prefix caching can reuse it across
requests; the per-item part goes last.

Prefix caches live in each upstream (and account), so requests that share a prefix
should reach the same one. Requests carry an X-Session-ID that a gateway can stick to:
by default "llm-call-" plus the first 16 hex digits of the sha256 of the request's system
prompt (a line's own system counts for that line), so one batch shares one id; set
--session-id for multi-turn work whose shared prefix is in the messages. Requests
without a system prompt and without --session-id carry none.

Requests stream by default, so a stalled upstream is caught by --idle-timeout instead of
waiting out the whole response, and --think-limit can stop a thinking loop as it happens.
A timeout that arrives after more than 120 seconds of waiting (HTTP 408/504/524, or, with
--no-stream, no reply within --timeout) is not resent: the same request would wait out the same limit again. A
thinking runaway (output limit hit with an empty answer, or --think-limit passed) is
resent once on the same route (--runaway-retries); it is usually a one-off.

Standard library only. By default, standard CPA --api names resolve to AGENTS_CPA_BASE_URL
(default http://127.0.0.1:8317/v1, credential OPENAI_LOCAL_8317_TOKEN from env or the private
credentials file, never printed), and model usage policy is checked against live/cached
GET <CPA_BASE>/tools-status/models. If AGENTS_LOCAL_ROOT (or --local-dir) is explicitly set,
api-routes.tsv is read strictly as an override fixture. --base-url with --key-env also works.
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import random
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# No output limit is sent unless --max-tokens is given, on either protocol: thinking can
# run to tens of thousands of tokens and any default would cut some answers off. Routes
# that insist on one (Anthropic's own API) reject the request with a 400, which is loud.
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}
# 10-22: pj-lab returned 504 after ~560s to the same request five times in a row (46 min).
TIMEOUT_STATUS = {408, 504, 524}
LATE_S = 120
# Streamed thinking is counted in characters; ~3 per token (DeepSeek: 462772 chars for 128000 tokens).
CHARS_PER_TOKEN = 3
# Sent when the caller sets no thinking switch (user rule 2026-10-26: thinking on by default). A route
# drops a switch it does not know without error, and deepseek-flash does not think on either
# protocol unless asked (10-26), so a missing switch silently lowers quality.
DEFAULT_THINKING = {'chat': ('reasoning_effort', 'high'), 'messages': ('thinking', {'type': 'enabled'})}


def die(msg):
    print('llm-call: ' + msg, file=sys.stderr)
    sys.exit(2)


def data_paths():
    skill = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    plugin = os.path.dirname(os.path.dirname(skill))
    r = _routes()
    return r.local_dir(skill), r.credentials_file(plugin)


def _routes():
    """routes.py beside this script (loaded by path: callers may run python3 -I)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'agents_routes', os.path.join(os.path.dirname(os.path.realpath(__file__)), 'routes.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _approval_guard():
    """_approval_guard.py beside this script (loaded by path: callers may run python3 -I)."""
    import importlib.util
    mod = sys.modules.get('agents_approval_guard')
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(
        'agents_approval_guard', os.path.join(os.path.dirname(os.path.realpath(__file__)), '_approval_guard.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules['agents_approval_guard'] = module
    spec.loader.exec_module(module)
    return module


def _load_route_rows(local_dir):
    r = _routes()
    if local_dir:
        path = os.path.join(local_dir, 'api-routes.tsv')
        try:
            with open(path, 'rb') as fh:
                text = fh.read().decode('utf-8')
        except FileNotFoundError:
            if os.path.lexists(path):
                die('route registry is not readable: %s (link target missing)' % path)
            die('route registry is missing: %s' % path)
        except (OSError, UnicodeDecodeError) as e:
            die('route registry is not readable: %s (%s)' % (path, type(e).__name__))
        rows = r.parse(text)
        if not r.usable(rows):
            die('route registry has no data row or a row without the 7 required columns: %s' % path)
        return rows, None
    try:
        return r.route_rows(os.path.dirname(os.path.realpath(__file__)))
    except RuntimeError as e:
        die(str(e))


def resolve_route_meta(api, local_dir=None):
    if (api or '').strip().casefold() == 'cpa-ag':
        print('[已拦截] 通道 %s 不允许直接调 API（账号安全限制，仅限原生 agy 客户端）。' % api, file=sys.stderr)
        sys.exit(2)
    if not local_dir:
        r = _routes()
        try:
            resolved = r.resolve_cpa_route(api)
        except RuntimeError as exc:
            die(str(exc))
        if resolved is None:
            die('unregistered API route: ' + api)
        base, wire, cred, notes = resolved
        if wire == 'cpa-tool':
            die('route %s is a tool endpoint (wire=cpa-tool); use tool-call.py instead' % api)
        print('llm-call: route %s -> %s (%s)' % (api, base, notes), file=sys.stderr)
        return base, wire, cred, notes
    rows, note = _load_route_rows(local_dir)
    if note:
        print('llm-call: ' + note, file=sys.stderr)
    rows = [r for r in rows if r and r[0] == api]
    if len(rows) != 1:
        die('unregistered API route: ' + api)
    _, base, wire, cred, _, auth, state = rows[0][:7]
    if base == '-' or auth != 'bearer' or state == 'unavailable':
        die('route %s has no usable direct bearer endpoint (state=%s)' % (api, state))
    notes = rows[0][7] if len(rows[0]) > 7 else ''
    # Cost and availability live in the route notes; surface them on every run.
    print('llm-call: route %s (%s): %s' % (api, state, notes), file=sys.stderr)
    return base, wire, cred, notes


def resolve_route(api, local_dir=None):
    _, creds = data_paths()
    base, wire, cred, _ = resolve_route_meta(api, local_dir=local_dir)
    return base, wire, read_credential(creds, cred)
_GATED_MODEL_PREFIXES = (
    'yf/', 'wb/', 'suige/', 'fh/', 'zzz/',
    'auto-interactive/', 'auto-batch/',
)
_ASK_FIRST_APIS = {'cpa-suige', 'cpa-fh', 'cpa-zzz', 'cpa-auto-interactive', 'cpa-auto-batch'}
_DIRECT_APIS = {'cpa-pjlab', 'cpa-auto-free'}
LLM_CALL_USER_AGENT = 'agents-llm-call/0.4.4'
_GEMINI4_400_HINT = (
    '提示：gemini4-* 不支持经 llm-call.py 直接调用（HTTP 400），请改用 cpa-gemini 或 tool-call.py gemini。'
)


def _is_gemini4_model(model):
    tail = str(model or '').strip().casefold().rsplit('/', 1)[-1]
    return tail.startswith('gemini4-')
_ROUTE_ASK_RE = re.compile(
    r'(先问|ask_first|须文浩点名|未授权|requires\s+wenhao\s+approval|require\s+asking\s+wenhao)',
    re.I,
)
_BARE_HIGH_COST_RE = re.compile(
    r'^(?:claude-(?:[0-9.]+-)*(?:opus|fable|sonnet)(?:[-._0-9a-z]*)?'
    r'|gpt-\d+(?:\.\d+)?-(?:astra|luna|sol)(?:[-._0-9a-z]*)?'
    r'|opus|fable|sonnet|astra|luna|sol)$',
    re.I,
)
_STOP_ASK_FAIL_HINT = (
    '提示：当前免问通道调用失败；若其余免问通道也均不通，请直接向用户说明哪些通道不通并停下来询问是否改用须批准通道，不要继续轮番空试。'
)
_CHANNEL_PREFIX_NAMES = {
    p.rstrip('/') for p in _GATED_MODEL_PREFIXES
} | {'boyue', 'pj-lab', 'pjlab', 'auto-free', 'ag'}
_GENERIC_MODEL_TOKENS = _CHANNEL_PREFIX_NAMES | {
    'claude', 'gpt', 'gemini', 'flash', 'pro', 'ultra', 'auto', 'web',
    'gemini web', 'gemini-web', '网页 gemini',
    'chat', 'model', 'default', 'fast', 'mini', 'lite', 'nano', 'next',
    'low', 'medium', 'high', 'xhigh', 'max', 'tiered',
}
_KNOWN_FAMILY_TOKENS = (
    'opus', 'sonnet', 'fable', 'haiku',
    'astra', 'luna', 'sol',
    'neon', 'carbon', 'helium', 'hydrogen', 'argon',
    'deepseek', 'glm', 'grok', 'kimi', 'qwen',
)


def _effective_local_dir(explicit_dir=None):
    if explicit_dir and str(explicit_dir).strip():
        return str(explicit_dir).strip()
    env_dir = os.environ.get('AGENTS_LOCAL_DIR', '').strip()
    if env_dir:
        return env_dir
    return _routes().local_override_dir()


def _normalize_key(text):
    import unicodedata
    s = unicodedata.normalize('NFKC', text or '').strip()
    s = s.strip("`\"'“”‘’「」『』（）()")
    return re.sub(r'\s+', ' ', s).casefold()


def _retired_msg(entry):
    rep = entry.get('replacement')
    if isinstance(rep, str) and rep.strip():
        return '已下线，禁止静默替换：先告诉用户它已下线，问要不要换成 %s，不要自己换。' % rep.strip()
    return '已下线，禁止静默替换：无替代项，先告诉用户它已下线，不要自己换。'


def _is_generic_approval_token(token):
    norm = _normalize_key(token)
    if not norm or norm in _GENERIC_MODEL_TOKENS:
        return True
    if re.fullmatch(r'[\x00-\x7f]+', norm) and len(norm) < 2:
        return True
    return False


def _model_approval_candidates(model, aliases=None):
    cands = set()
    m = (model or '').strip()
    if not m:
        return cands
    m_norm = _normalize_key(m)
    if m_norm:
        cands.add(m_norm)
    stripped = m.rsplit('/', 1)[-1].strip()
    stripped_norm = _normalize_key(stripped)
    if stripped_norm and not _is_generic_approval_token(stripped_norm):
        cands.add(stripped_norm)
    for fam in _KNOWN_FAMILY_TOKENS:
        if re.search(rf'(?<![a-z0-9]){re.escape(fam)}(?![a-z])', stripped_norm, re.I | re.ASCII):
            cands.add(fam)
    for alias in (aliases if isinstance(aliases, list) else []):
        if not isinstance(alias, str):
            continue
        a_norm = _normalize_key(alias)
        if not _is_generic_approval_token(a_norm):
            cands.add(a_norm)
        if '/' in alias:
            a_stripped = _normalize_key(alias.rsplit('/', 1)[-1])
            if not _is_generic_approval_token(a_stripped):
                cands.add(a_stripped)
    return cands


def _approval_names_model(approval, model, aliases=None):
    text = _normalize_key(approval)
    if not text:
        return False
    for tok in _model_approval_candidates(model, aliases=aliases):
        if re.fullmatch(r'[\x00-\x7f]+', tok):
            parts = [re.escape(p) for p in re.split(r'[\s_-]+', tok) if p]
            if not parts:
                continue
            trail = r'(?![a-z])' if tok[-1].isalpha() else r'(?![a-z0-9])'
            pat = r'(?<![a-z0-9])' + r'[\s_-]+'.join(parts) + trail
            if re.search(pat, text, re.I | re.ASCII):
                return True
        else:
            if tok in text:
                return True
    return False


def _block_ask_first(model, channel_label, reason, user_approval, aliases=None):
    approval = (user_approval or '').strip()
    if len(approval) < 2:
        print(
            '[已拦截] 模型 %s（通道 %s）须先征得用户同意或由用户点名（原因：%s）。'
            '请先停下来向用户说明情况并询问是否同意，不要继续轮番试其他通道；'
            '用户同意或点名后请附 --user-approval "<用户原话>" 重新执行'
            '（须包含该型号的型号名、系列名或登记别名；若用户只答“同意”，请把点名型号的提问和回答一起传入）。'
            % (model, channel_label, reason),
            file=sys.stderr,
        )
        sys.exit(2)
    ag = _approval_guard()
    if not ag.approval_names_model(approval, model, aliases=aliases):
        print(
            '[已拦截] 这句话没有点名 %s（型号名、系列名或登记别名），不算同意；'
            '请停下来问用户能不能用它，也不要换别的要先问的模型、或改用别的命令去调。'
            '（若用户是在回答一个点明了该型号的问题，如“能不能用该型号？”→“同意”，请把提问和回答一起放进 --user-approval。）'
            % model,
            file=sys.stderr,
        )
        sys.exit(2)
    codex_tid = os.environ.get('CODEX_THREAD_ID', '').strip()
    if codex_tid:
        res = ag.verify_codex_approval(model, approval, thread_id=codex_tid, target_aliases=aliases)
        if not res.approved:
            print(
                '[已拦截] Codex 会话记录中未能核验该 --user-approval 原话（原因：%s）；'
                '请不要伪造或复用过期授权，先停下来重新询问用户。'
                % res.reason,
                file=sys.stderr,
            )
            sys.exit(2)
        ag.append_approval_audit(
            program='llm-call.py',
            model=model,
            quote=res.quote,
            approved_at=res.approved_at,
            source=res.source,
            jev_model=res.jev_model,
            jev_scores=res.jev_scores,
        )
    else:
        res = ag.evaluate_approval_quote_detail(approval, model, target_aliases=aliases)
        if not res.approved:
            print(
                '[已拦截] 未能确认用户明确同意使用 %s（核验结果：%s）。'
                '请先停下来向用户确认，不要换别的要先问的模型或改用其他命令绕过。'
                % (model, res.reason),
                file=sys.stderr,
            )
            sys.exit(2)
        ag.append_approval_audit(
            program='llm-call.py',
            model=model,
            quote=res.quote or approval,
            approved_at=res.approved_at,
            source=res.source or 'standalone_cli_quote',
            jev_model=res.jev_model,
            jev_scores=res.jev_scores,
        )
    print('[ask_first 已放行] user-approval: %s' % ag.scrub_secrets(approval), file=sys.stderr)


def _is_local_8317_url(url):
    return _routes().is_local_8317_url(url)


def _match_status_entry(items, model_key, allow_suffix=True):
    matched = None
    matched_rank = None
    for item in items or []:
        if not isinstance(item, dict):
            continue
        raw_id = item.get('id') if isinstance(item.get('id'), str) else ''
        id_key = _normalize_key(raw_id)
        if model_key and id_key and model_key == id_key:
            rank = 0
        else:
            cand = set()
            if allow_suffix and '/' in raw_id:
                cand.add(_normalize_key(raw_id.rsplit('/', 1)[-1]))
            raw_aliases = item.get('aliases')
            for alias in (raw_aliases if isinstance(raw_aliases, list) else []):
                if isinstance(alias, str) and alias.strip():
                    cand.add(_normalize_key(alias))
            if model_key and model_key in cand:
                rank = 1
            else:
                continue
        if matched_rank is None or rank < matched_rank:
            matched = item
            matched_rank = rank
            if rank == 0:
                break
    return matched


def _resolve_status_base(base_url, used_cpa_default):
    env_base = os.environ.get('AGENTS_CPA_BASE_URL', '').strip()
    if env_base:
        return env_base
    if used_cpa_default:
        return _routes().cpa_base_url()
    if _is_local_8317_url(base_url):
        return _routes().DEFAULT_CPA_BASE_URL
    return _routes().DEFAULT_CPA_BASE_URL


def _load_agents_query():
    import importlib.util
    aq_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'agents-query.py')
    spec = importlib.util.spec_from_file_location('agents_query_shared', aq_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _find_native_client_matches(aq, r, model, harnesses_payload, host_aliases, matched_entry=None, api_low=''):
    if not isinstance(harnesses_payload, dict):
        return [], []
    cur_host = aq.detect_current_host(host_aliases)
    model_hits = [matched_entry] if isinstance(matched_entry, dict) else []
    alias_hits = []
    if isinstance(matched_entry, dict):
        for a in (matched_entry.get('aliases') or []):
            if isinstance(a, str) and a.strip():
                alias_hits.append({'id': a.strip()})
    local = aq._match_harnesses_for_model(
        model, harnesses_payload, host_aliases,
        only_host=cur_host, active_only=True, routes_mod=r, model_hits=model_hits,
    )
    other = aq._match_harnesses_for_model(
        model, harnesses_payload, host_aliases,
        exclude_host=cur_host, active_only=True, routes_mod=r, model_hits=model_hits,
    )
    if not local and not other and alias_hits:
        local = aq._match_harnesses_for_model(
            model, harnesses_payload, host_aliases,
            only_host=cur_host, active_only=True, routes_mod=r, model_hits=model_hits + alias_hits,
        )
        other = aq._match_harnesses_for_model(
            model, harnesses_payload, host_aliases,
            exclude_host=cur_host, active_only=True, routes_mod=r, model_hits=model_hits + alias_hits,
        )
    if not local and not other and (model.casefold().startswith('ag/') or api_low == 'cpa-ag'):
        for h in (harnesses_payload.get('harnesses') or []):
            if not isinstance(h, dict):
                continue
            if str(h.get('harness') or '').strip().casefold() != 'agy':
                continue
            if not aq._is_harness_in_service(h, harnesses_payload, r, None):
                continue
            q = h.get('quota') if isinstance(h.get('quota'), dict) else {}
            q_ch = str(q.get('channel') or '').strip().casefold()
            if q_ch and q_ch != 'ag':
                continue
            h_host = aq.normalize_host(h.get('host') or '', host_aliases)
            if h_host == cur_host:
                local.append((h, None, False))
            else:
                other.append((h, None, False))

    def _dedup(hits):
        out = []
        seen = set()
        for h, m_entry, _ in hits:
            hid = str(h.get('id') or f"{h.get('host', '?')}/{h.get('harness', '?')}")
            if hid in seen:
                continue
            seen.add(hid)
            out.append((hid, h))
        return out

    return _dedup(local), _dedup(other)


def _format_not_allowed_message(model, channel_label, note, *, status_base=None, matched_entry=None, api_low='', try_fetch=True):
    fallback_note = note or '禁用'
    base_msg = '[已拦截] 模型 %s（通道 %s）策略为 not_allowed，不允许直接调 API（%s）。' % (model, channel_label, fallback_note)
    if not try_fetch:
        return base_msg
    try:
        r = _routes()
        harnesses_payload, _ = r.fetch_status_endpoint('harnesses', base_url=status_base)
        if not isinstance(harnesses_payload, dict):
            return base_msg
        aq = _load_agents_query()
        if aq is None:
            return base_msg
        host_aliases = harnesses_payload.get('host_aliases')
        cur_host = aq.detect_current_host(host_aliases)
        local_hits, other_hits = _find_native_client_matches(
            aq, r, model, harnesses_payload, host_aliases, matched_entry=matched_entry, api_low=api_low,
        )
        all_hits = local_hits or other_hits
        if not all_hits:
            return base_msg
        clients = []
        for _, h in all_hits:
            hn = str(h.get('harness') or '').strip()
            if hn and hn not in clients:
                clients.append(hn)
        client_label = ' / '.join(clients) if clients else '原生客户端'
        if local_hits:
            local_ids = ' / '.join(hid for hid, _ in local_hits)
            lines = [
                '[已拦截] 模型 %s（通道 %s）策略为 not_allowed，%s 只能在 %s 里用，不许直接调。请在本机改用 %s'
                % (model, channel_label, model, client_label, local_ids)
            ]
            for hid, h in local_hits:
                launch = h.get('launch') if isinstance(h.get('launch'), dict) else {}
                cmd = str(launch.get('command') or '').strip()
                if cmd:
                    lines.append('  - %s: %s' % (hid, cmd))
                else:
                    lines.append('  - %s' % hid)
            return '\n'.join(lines)
        hosts = []
        for _, h in other_hits:
            hn = aq.normalize_host(h.get('host') or '', host_aliases)
            if hn and hn not in hosts:
                hosts.append(hn)
        lines = [
            '[已拦截] 模型 %s（通道 %s）策略为 not_allowed，%s 只能在 %s 里用，不许直接调。%s 上没有 %s，去 %s'
            % (model, channel_label, model, client_label, cur_host, client_label, ' / '.join(hosts))
        ]
        for hid, h in other_hits:
            launch = h.get('launch') if isinstance(h.get('launch'), dict) else {}
            cmd = str(launch.get('command') or '').strip()
            if cmd:
                lines.append('  - %s: %s' % (hid, cmd))
            else:
                lines.append('  - %s' % hid)
        return '\n'.join(lines)
    except Exception:
        return base_msg


def check_model_policy(model, api, route_notes, local_dir, user_approval, channel_label, base_url='', used_cpa_default=False):
    m = (model or '').strip()
    m_low = m.casefold()
    api_id = (api or '').strip()
    api_low = api_id.casefold()

    if m_low.startswith('ag/') or api_low == 'cpa-ag':
        env_cpa_early = bool(os.environ.get('AGENTS_CPA_BASE_URL', '').strip())
        env_harnesses_early = bool(os.environ.get('AGENTS_HARNESSES_URL', '').strip())
        env_models_early = bool(os.environ.get('AGENTS_MODELS_URL', '').strip())
        try_fetch_early = env_cpa_early or env_harnesses_early or used_cpa_default or _is_local_8317_url(base_url or channel_label)
        status_base_early = None if (env_models_early or env_harnesses_early) else _resolve_status_base(base_url or channel_label, used_cpa_default)
        matched_ag_entry = None
        if try_fetch_early:
            try:
                r_early = _routes()
                mp_early, _ = r_early.fetch_status_endpoint('models', base_url=status_base_early if not env_models_early else None)
                if isinstance(mp_early, dict):
                    matched_ag_entry = _match_status_entry(mp_early.get('data') or [], _normalize_key(m))
            except Exception:
                matched_ag_entry = None
        print(
            _format_not_allowed_message(
                m,
                channel_label,
                '账号安全限制，仅限原生 agy 客户端',
                status_base=status_base_early if not env_harnesses_early else None,
                matched_entry=matched_ag_entry,
                api_low=api_low,
                try_fetch=try_fetch_early,
            ),
            file=sys.stderr,
        )
        sys.exit(2)

    is_gated_prefix = m_low.startswith(_GATED_MODEL_PREFIXES)
    is_bare_high = bool(_BARE_HIGH_COST_RE.match(m_low))
    is_gated_api = api_low in _ASK_FIRST_APIS or api_low in ('cpa-yf', 'cpa-wb')
    is_gated = is_gated_prefix or is_bare_high or is_gated_api

    env_cpa_set = bool(os.environ.get('AGENTS_CPA_BASE_URL', '').strip())
    env_models_url = bool(os.environ.get('AGENTS_MODELS_URL', '').strip())
    should_check_status = env_cpa_set or env_models_url or used_cpa_default or _is_local_8317_url(base_url or channel_label) or is_gated

    models_payload = None
    status_meta = None
    if should_check_status:
        r = _routes()
        status_base = None if env_models_url else _resolve_status_base(base_url or channel_label, used_cpa_default)
        models_payload, status_meta = r.fetch_status_endpoint('models', base_url=status_base)
        if status_meta and status_meta.get('source') == 'cache':
            print(
                'llm-call: 模型状态使用缓存于 %s（实时不可用：%s）'
                % (status_meta.get('cached_at') or '未知时间', status_meta.get('error') or '不可达'),
                file=sys.stderr,
            )

    if models_payload is None:
        ag = _approval_guard()
        if should_check_status and (is_gated or not ag.is_known_direct_fallback_model(m)):
            err = (status_meta or {}).get('error') or '端点不可达'
            print(
                '[已拦截] 无法读取 /tools-status/models 且无可用缓存（fail-closed，原因：%s）；'
                '模型 %s（通道 %s）属于受控前缀或高价模型名，暂拒绝调用。'
                % (err, m, channel_label),
                file=sys.stderr,
            )
            sys.exit(2)
        if should_check_status:
            err = (status_meta or {}).get('error') or '端点不可达'
            print('llm-call: warning: /tools-status/models 不可用且无缓存（%s），仅按静态规则检查。' % err, file=sys.stderr)
    else:
        key = _normalize_key(m)
        retired_match = _match_status_entry(models_payload.get('retired') or [], key, allow_suffix=False)
        if retired_match is not None:
            print('[已拦截] 模型 %s（通道 %s）%s' % (m, channel_label, _retired_msg(retired_match)), file=sys.stderr)
            sys.exit(2)

        matched = _match_status_entry(models_payload.get('data') or [], key)
        if matched is not None:
            policy = matched.get('usage_policy') if isinstance(matched.get('usage_policy'), dict) else {}
            use = str(policy.get('use') or '').strip().casefold()
            if use == 'not_allowed':
                env_harnesses_url = bool(os.environ.get('AGENTS_HARNESSES_URL', '').strip())
                h_base = None if env_harnesses_url else status_base
                print(
                    _format_not_allowed_message(
                        m,
                        channel_label,
                        matched.get('note') or '禁用',
                        status_base=h_base,
                        matched_entry=matched,
                        api_low=api_low,
                        try_fetch=should_check_status or env_harnesses_url,
                    ),
                    file=sys.stderr,
                )
                sys.exit(2)
            matched_aliases = list(matched.get('aliases') or []) if isinstance(matched.get('aliases'), list) else []
            if isinstance(matched.get('id'), str) and matched['id'].strip():
                matched_aliases.append(matched['id'].strip())
            if use == 'ask_first':
                reason = matched.get('note') or '/tools-status/models 标记 usage_policy.use=ask_first'
                _block_ask_first(m, channel_label, reason, user_approval, aliases=matched_aliases)
                return
            if use == 'direct':
                if is_bare_high and _normalize_key(matched.get('id') or '') != key:
                    _block_ask_first(m, channel_label, '未写全通道/模型 ID 的高价裸名，须先征得用户同意', user_approval, aliases=matched_aliases)
                    return
                if api_low in _ASK_FIRST_APIS:
                    _block_ask_first(m, channel_label, '须先问用户的收费/受控通道', user_approval, aliases=matched_aliases)
                    return
                return
        elif not (is_gated_prefix or is_gated_api or is_bare_high):
            _block_ask_first(m, channel_label, '未在 /tools-status/models 登记，须先征得用户同意', user_approval)
            return

    if is_gated_prefix:
        prefix_label = m.split('/', 1)[0] + '/*'
        _block_ask_first(m, channel_label, '受控前缀 %s（未在 /tools-status/models 标为 direct）' % prefix_label, user_approval)
        return
    if is_gated_api:
        _block_ask_first(m, channel_label, '须先问用户的收费/受控通道', user_approval)
        return
    if is_bare_high:
        _block_ask_first(m, channel_label, '未单列高价模型名，须先征得用户同意', user_approval)
        return
    if api_id and api_low not in _DIRECT_APIS and route_notes and _ROUTE_ASK_RE.search(route_notes):
        _block_ask_first(m, channel_label, '路由备注标明须先问用户', user_approval)
        return


def read_credential(path, name):
    val = os.environ.get(name)
    if val and val.strip():
        return val
    r = _routes()
    is_gw = (name == r.DEFAULT_CPA_TOKEN_ENV)
    try:
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                m = re.match(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$', line)
                if m and m.group(1) == name:
                    v = m.group(2).strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in '\'"':
                        v = v[1:-1]
                    if v.strip():
                        return v
    except (OSError, UnicodeDecodeError):
        if is_gw:
            die('%s（未读取到凭据文件 %s 中的 %s）' % (r.NO_GATEWAY_CREDS_MSG, path, name))
        die('credentials file is not readable: ' + path)
    if is_gw:
        die('%s（未在环境变量或凭据文件 %s 中找到非空 %s）' % (r.NO_GATEWAY_CREDS_MSG, path, name))
    die('credential %s is not defined' % name)


def build_body(item, a, system):
    params = dict(a.param)
    params.update(item.get('params') or {})
    if not a.no_think and not ({'reasoning_effort', 'thinking'} & set(params)):
        k, v = DEFAULT_THINKING[a.protocol]
        params[k] = v
    msgs = item.get('messages') or [{'role': 'user', 'content': item['prompt']}]
    if 'system' in item:
        system = item['system']
    if a.protocol == 'chat':
        body = {'model': a.model, 'messages': ([{'role': 'system', 'content': system}] if system else []) + msgs}
        if a.max_tokens:
            body['max_tokens'] = a.max_tokens
    else:
        body = {'model': a.model, 'messages': msgs}
        if a.max_tokens:
            body['max_tokens'] = a.max_tokens
        if system:
            block = {'type': 'text', 'text': system}
            if a.cache_system:
                block['cache_control'] = {'type': 'ephemeral'}
            body['system'] = [block]
    body.update(params)
    return body


def fingerprint(protocol, body):
    return hashlib.sha256(json.dumps([protocol, body], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def norm_tokens(protocol, u):
    u = u or {}
    # chat prompt_tokens includes cached and written parts; messages input_tokens excludes both.
    if protocol == 'chat':
        d = u.get('prompt_tokens_details') or {}
        cached = d.get('cached_tokens') or u.get('prompt_cache_hit_tokens') or 0
        write = d.get('cache_write_tokens') or 0
        return {'input': (u.get('prompt_tokens') or 0) - cached - write, 'cache_read': cached, 'cache_write': write,
                'output': u.get('completion_tokens') or 0,
                'reasoning': (u.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0}
    return {'input': u.get('input_tokens') or 0, 'cache_read': u.get('cache_read_input_tokens') or 0,
            'cache_write': u.get('cache_creation_input_tokens') or 0, 'output': u.get('output_tokens') or 0,
            'reasoning': (u.get('output_tokens_details') or {}).get('thinking_tokens')}


def extract(protocol, r):
    if protocol == 'chat':
        c = (r.get('choices') or [{}])[0]
        m = c.get('message') or {}
        return m.get('content'), m.get('reasoning_content') or m.get('reasoning'), c.get('finish_reason')
    blocks = r.get('content') or []
    text = ''.join(b.get('text', '') for b in blocks if b.get('type') == 'text')
    think = ''.join(b.get('thinking', '') for b in blocks if b.get('type') == 'thinking')
    return (text if blocks else None), think or None, r.get('stop_reason')


def parse_json(text):
    t = re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$', '', text or '')
    try:
        return json.loads(t)
    except ValueError:
        pass
    for o, c in (('{', '}'), ('[', ']')):
        i, j = t.find(o), t.rfind(c)
        if 0 <= i < j:
            try:
                return json.loads(t[i:j + 1])
            except ValueError:
                pass
    raise ValueError('output is not JSON')


class Retry(Exception):
    def __init__(self, msg, wait=None):
        super().__init__(msg)
        self.wait = wait


class Runaway(Exception):
    pass


def late(t0, what):
    return RuntimeError('%s after %ds; not resent, the same request would wait out the same limit again '
                        '(try a faster route, or a smaller task)' % (what, time.time() - t0))


def read_stream(resp, protocol, a, t0):
    """Rebuild a non-streaming response body from server-sent events."""
    text, think, finish, model, usage, nthink, started = [], [], None, None, {}, 0, False
    for raw in resp:
        if time.time() - t0 > a.timeout:
            raise late(t0, 'no result within --timeout')
        line = raw.decode('utf-8', 'replace').strip()
        if not line.startswith('data:'):
            continue
        data = line[5:].strip()
        if data == '[DONE]':
            break
        try:
            ev = json.loads(data)
        except ValueError:
            continue
        if ev.get('error') or ev.get('type') == 'error':
            raise Retry('error in stream: %s' % json.dumps(ev.get('error') or ev, ensure_ascii=False)[:300])
        if protocol == 'chat':
            model = ev.get('model') or model
            usage = ev.get('usage') or usage
            for c in ev.get('choices') or []:
                d = c.get('delta') or {}
                if d.get('content'):
                    text.append(d['content'])
                r = d.get('reasoning_content') or d.get('reasoning')
                if r:
                    think.append(r)
                    nthink += len(r)
                finish = c.get('finish_reason') or finish
        else:
            t = ev.get('type')
            if t == 'message_start':
                m = ev.get('message') or {}
                model = m.get('model')
                usage.update(m.get('usage') or {})
            elif t == 'content_block_start':
                started = True
                b = ev.get('content_block') or {}
                if b.get('type') == 'text':
                    text.append(b.get('text') or '')
            elif t == 'content_block_delta':
                d = ev.get('delta') or {}
                if d.get('type') == 'text_delta':
                    text.append(d.get('text') or '')
                elif d.get('type') == 'thinking_delta':
                    think.append(d.get('thinking') or '')
                    nthink += len(d.get('thinking') or '')
            elif t == 'message_delta':
                finish = (ev.get('delta') or {}).get('stop_reason') or finish
                usage.update(ev.get('usage') or {})
            elif t == 'message_stop':
                break
        if a.think_limit and nthink > a.think_limit * CHARS_PER_TOKEN:
            raise Runaway('thinking passed --think-limit %d (~%d tokens streamed, no answer yet: %s)'
                          % (a.think_limit, nthink // CHARS_PER_TOKEN, 'yes' if text else 'no'))
    if finish is None:
        raise Retry('stream ended without a finish reason')
    if protocol == 'chat':
        msg = {'content': ''.join(text), 'reasoning_content': ''.join(think) or None}
        return {'model': model, 'choices': [{'message': msg, 'finish_reason': finish}], 'usage': usage}
    blocks = ([{'type': 'thinking', 'thinking': ''.join(think)}] if think else []) + \
             ([{'type': 'text', 'text': ''.join(text)}] if text or started else [])
    return {'model': model, 'content': blocks, 'stop_reason': finish, 'usage': usage}


def post(opener, url, headers, body, a):
    stream = not a.no_stream
    if stream:
        body = dict(body, stream=True)
        if a.protocol == 'chat':
            body['stream_options'] = {'include_usage': True}
    req_headers = dict(headers or {})
    if not any(str(k).casefold() == 'user-agent' for k in req_headers):
        req_headers['User-Agent'] = LLM_CALL_USER_AGENT
    q = urllib.request.Request(url, data=json.dumps(body).encode(), headers=req_headers)
    t0 = time.time()
    try:
        # The socket timeout applies to each read: with streaming it is the idle limit.
        with opener.open(q, timeout=a.idle_timeout if stream else a.timeout) as resp:
            if stream:
                return read_stream(resp, a.protocol, a, t0)
            raw = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode('utf-8', 'replace')
        if e.code in TIMEOUT_STATUS and time.time() - t0 > LATE_S:
            raise late(t0, 'HTTP %d' % e.code)
        if e.code in RETRY_STATUS:
            ra = e.headers.get('retry-after')
            wait = float(ra) if ra and ra.replace('.', '', 1).isdigit() and float(ra) <= 120 else None
            raise Retry('HTTP %d %s' % (e.code, detail), wait)
        hint = '; this route requires an output limit, pass --max-tokens' if 'max_tokens' in detail else ''
        if e.code == 400 and _is_gemini4_model(body.get('model') or a.model):
            hint += '; ' + _GEMINI4_400_HINT
        raise RuntimeError('HTTP %d %s%s' % (e.code, detail, hint))
    except (urllib.error.URLError, OSError) as e:
        if not stream and 'timed out' in str(e) and time.time() - t0 > LATE_S:
            raise late(t0, 'no reply within --timeout')
        raise Retry('network: %s%s' % (e, ' (nothing for --idle-timeout %ds)' % a.idle_timeout
                                       if stream and 'timed out' in str(e) else ''))
    try:
        r = json.loads(raw)
    except ValueError:
        raise Retry('non-JSON response: %r' % raw[:200])
    if r.get('error'):
        raise Retry('error in body: %s' % json.dumps(r['error'], ensure_ascii=False)[:300])
    return r


def run_one(item, a, ctx):
    body, fp = item['_body'], item['_fp']
    rec = {'id': item['id'], 'ok': False, 'api': a.api, 'protocol': a.protocol, 'requested_model': a.model, 'fp': fp}
    t0, attempt, json_left, runaway_left = time.time(), 0, a.json_retries, a.runaway_retries
    while True:
        attempt += 1
        try:
            headers = dict(ctx['headers'], **({'X-Session-ID': item['_sid']} if item['_sid'] else {}))
            r = post(ctx['opener'], ctx['url'], headers, body, a)
            text, think, finish = extract(a.protocol, r)
            if finish in ('length', 'max_tokens'):
                # A cut-off answer is a failure, never a result; thinking often eats the whole budget.
                # With a partial answer the limit is too small and a resend is cut off the same way;
                # with an empty one it is usually a thinking loop (10-22: 1 of 8 identical calls).
                tok = norm_tokens(a.protocol, r.get('usage'))
                empty = not (text or '').strip()
                rec.update(text=text, reasoning=think, finish=finish, model=r.get('model'), usage=r.get('usage'),
                           tokens=tok, error='truncated: output hit the token limit (finish=%s, output %d tokens, '
                           'answer %s); raise --max-tokens, or drop it if set' % (finish, tok['output'], 'empty' if empty else 'partial'))
                if empty and runaway_left > 0 and attempt < a.attempts:
                    runaway_left -= 1
                    continue
                break
            if text is None:
                raise Retry('no content in response: %s' % json.dumps(r, ensure_ascii=False)[:300])
            rec.update(text=text, reasoning=think, finish=finish, model=r.get('model'),
                       usage=r.get('usage'), tokens=norm_tokens(a.protocol, r.get('usage')))
            if a.json:
                try:
                    rec['parsed'] = parse_json(text)
                except ValueError as e:
                    if json_left > 0 and attempt < a.attempts:
                        json_left -= 1
                        continue
                    rec['error'] = str(e)
                    break
            rec['ok'] = True
            break
        except Retry as e:
            rec['error'] = str(e)
            if attempt >= a.attempts:
                break
            time.sleep(e.wait if e.wait is not None else min(2 * 2 ** (attempt - 1), 60) * (0.75 + 0.5 * random.random()))
        except Runaway as e:
            rec['error'] = 'runaway: %s' % e
            if runaway_left > 0 and attempt < a.attempts:
                runaway_left -= 1
                continue
            break
        except RuntimeError as e:
            rec['error'] = str(e)
            break
    if rec['ok']:
        rec.pop('error', None)
    rec.update(attempts=attempt, latency_s=round(time.time() - t0, 2), t=time.strftime('%Y-%m-%dT%H:%M:%S'))
    return rec


def load_done(path):
    last = {}
    if os.path.exists(path):
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                return {}
        except OSError:
            return {}
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    last[r['id']] = r
                except (ValueError, KeyError):
                    continue
    return {k: v['fp'] for k, v in last.items() if v.get('ok')}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--in', dest='inp', required=True, help='input JSONL, or - for stdin')
    p.add_argument('--out', required=True, help='output JSONL (appended; also the resume record)')
    p.add_argument('--model', required=True, help='model name as the route expects it, e.g. a prefixed gateway name')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--api', help='api_id in the local api-routes.tsv')
    g.add_argument('--base-url', help='endpoint base ending in /v1 (needs --key-env)')
    p.add_argument('--key-env', help='environment variable holding the bearer key for --base-url')
    p.add_argument('--protocol', choices=['chat', 'messages'],
                   help='OpenAI Chat Completions or Anthropic Messages; default follows the route')
    p.add_argument('--system-file', help='shared system prompt for every request')
    p.add_argument('--session-id', help="X-Session-ID for every request (default: 'llm-call-' plus the first 16 hex digits of the sha256 of each request's system prompt)")
    p.add_argument('--cache-system', action='store_true', help='messages protocol: mark the system prompt cache_control ephemeral')
    p.add_argument('--max-tokens', type=int,
                   help='output limit including thinking; none is sent unless set. '
                        'Hitting it is reported as a failure, not accepted')
    p.add_argument('--param', action='append', default=[], metavar='K=V',
                   help='extra body field, V parsed as JSON when possible (e.g. temperature=0). Thinking is on by '
                        'default (see --no-think); set it yourself per protocol: chat reasoning_effort=low|high|max; '
                        'messages thinking=\'{"type":"enabled"}\'. A field the route does not know is dropped without error')
    p.add_argument('--no-think', action='store_true',
                   help='do not add the default thinking switch (chat reasoning_effort=high, messages thinking '
                        'enabled); switches set with --param or a line\'s "params" are still sent')
    p.add_argument('--json', action='store_true', help='parse the reply as JSON into "parsed"; unparseable counts as failed')
    p.add_argument('--json-retries', type=int, default=1, help='re-asks when the reply is not JSON (default 1)')
    p.add_argument('-j', '--concurrency', type=int, default=32,
                   help='parallel requests (default 32; the 8317 gateway queues, backs off and switches upstreams)')
    p.add_argument('--warmup', type=int, default=2,
                   help='with -j > 1, run this many requests one by one first so the shared prefix gets cached (default 2)')
    p.add_argument('--attempts', type=int, default=6, help='tries per request on retryable errors (default 6)')
    p.add_argument('--timeout', type=float, default=3600,
                   help='seconds one attempt may take in total (default 3600); long thinking needs a long wait')
    p.add_argument('--idle-timeout', type=float, default=180,
                   help='streaming: seconds with no data before the attempt is dropped and resent (default 180)')
    p.add_argument('--no-stream', action='store_true',
                   help='wait for the whole response instead (for routes that cannot stream); '
                        '--idle-timeout and --think-limit then do not apply')
    p.add_argument('--think-limit', type=int, default=0, metavar='TOKENS',
                   help='streaming: stop an attempt once its thinking passes about this many tokens '
                        '(counted as %d characters each; default 0 = no limit)' % CHARS_PER_TOKEN)
    p.add_argument('--runaway-retries', type=int, default=1,
                   help='resends on the same route after a thinking runaway (default 1)')
    p.add_argument('--stop-after-failures', type=int, default=10,
                   help='stop starting new requests after this many consecutive failed items (default 10)')
    p.add_argument('--user-approval', default=None,
                   help='verbatim user quote naming the ask_first model (model id, stripped name, family, or registered alias); if the user only replied "同意", pass both the question and answer together')
    p.add_argument('--local-dir', default=None,
                   help='optional override directory containing api-routes.tsv (or set AGENTS_LOCAL_ROOT)')
    p.add_argument('--dry-run', action='store_true', help='print the first request body and counts; no calls')
    a = p.parse_args()

    params = {}
    for kv in a.param:
        k, sep, v = kv.partition('=')
        if not sep:
            die('--param needs K=V: ' + kv)
        try:
            params[k] = json.loads(v)
        except ValueError:
            params[k] = v
    a.param = params

    local_dir = _effective_local_dir(a.local_dir)
    route_notes = ''
    pending_cred = None
    if a.api:
        base, wire, pending_cred, route_notes = resolve_route_meta(a.api, local_dir=local_dir)
        a.protocol = a.protocol or ('messages' if wire == 'anthropic-messages' else 'chat')
    else:
        if not a.key_env or not os.environ.get(a.key_env):
            die('--base-url needs --key-env naming a set environment variable')
        base, key, a.protocol = a.base_url, os.environ[a.key_env], a.protocol or 'chat'
    k, v = DEFAULT_THINKING[a.protocol]
    think = ', '.join('%s=%s' % (f, json.dumps(a.param[f])) for f in ('reasoning_effort', 'thinking') if f in a.param) \
        or ('off (--no-think)' if a.no_think else '%s=%s (default, unless a line sets its own)' % (k, json.dumps(v)))
    base = base.rstrip('/')
    # urllib and http.client echo the whole URL in their exceptions, so a URL that carries user:password@
    # (or might, being malformed) is refused here with fixed text, before anything parses or prints it.
    if '@' in base:
        die('base URL must not contain "@" (user:password@ credentials); use a bearer key instead')
    if '?' in base or '#' in base:
        die('base URL must not contain a query or fragment (a key in ?api_key= would be printed); use a bearer key instead')
    try:
        parsed = urllib.parse.urlsplit(base)
        parsed.port
    except ValueError:
        die('base URL is not a valid URL (scheme://host[:port]/path)')
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        die('base URL is not a valid URL (scheme://host[:port]/path)')
    check_model_policy(a.model, a.api, route_notes, local_dir, a.user_approval, a.api or base, base_url=base, used_cpa_default=bool(a.api and not local_dir))
    if a.api:
        _, creds = data_paths()
        key = read_credential(creds, pending_cred)
    url = base + ('/chat/completions' if a.protocol == 'chat' else '/messages')
    headers = {'Content-Type': 'application/json', 'User-Agent': LLM_CALL_USER_AGENT}
    if a.protocol == 'chat':
        headers['Authorization'] = 'Bearer ' + key
    else:
        headers.update({'x-api-key': key, 'Authorization': 'Bearer ' + key, 'anthropic-version': '2023-06-01'})
    host = parsed.hostname
    opener = urllib.request.build_opener(*([urllib.request.ProxyHandler({})] if host in ('127.0.0.1', 'localhost', '::1') else []))

    system = open(a.system_file, encoding='utf-8').read() if a.system_file else None
    src = sys.stdin if a.inp == '-' else open(a.inp, encoding='utf-8')
    items, seen = [], set()
    for n, line in enumerate(src, 1):
        if not line.strip():
            continue
        try:
            it = json.loads(line)
        except ValueError:
            die('input line %d is not JSON' % n)
        if 'id' not in it or not ('prompt' in it or 'messages' in it):
            die('input line %d needs "id" and "prompt" or "messages"' % n)
        it['id'] = str(it['id'])
        if it['id'] in seen:
            die('duplicate id on input line %d: %s' % (n, it['id']))
        seen.add(it['id'])
        it['_body'] = build_body(it, a, system)
        it['_fp'] = fingerprint(a.protocol, it['_body'])
        sys_used = it.get('system', system)
        it['_sid'] = a.session_id or ('llm-call-' + hashlib.sha256(sys_used.encode()).hexdigest()[:16] if sys_used else None)
        items.append(it)

    done = load_done(a.out)
    todo = [it for it in items if done.get(it['id']) != it['_fp']]
    print('llm-call: %d items, %d already done, %d to run; %s %s via %s; %d session ids; thinking %s'
          % (len(items), len(items) - len(todo), len(todo), a.protocol, a.model, a.api or base,
             len({it['_sid'] for it in items if it['_sid']}), think), file=sys.stderr)
    if a.dry_run:
        if todo:
            print(json.dumps(todo[0]['_body'], ensure_ascii=False, indent=1))
        return 0

    ctx = {'opener': opener, 'url': url, 'headers': headers}
    lock, stop = threading.Lock(), threading.Event()
    state = {'ok': 0, 'fail': 0, 'streak': 0, 'tok': {}, 'models': {}, 'finish': {}, 'thought': 0, 'gemini4_400': False}
    out = open(a.out, 'a', encoding='utf-8')

    def work(it):
        if stop.is_set():
            return
        rec = run_one(it, a, ctx)
        with lock:
            out.write(json.dumps(rec, ensure_ascii=False) + '\n')
            out.flush()
            for key, v in (('models', rec.get('model')), ('finish', rec.get('finish'))):
                if v is not None:
                    state[key][v] = state[key].get(v, 0) + 1
            if rec['ok']:
                state['ok'] += 1
                state['streak'] = 0
                for k, v in rec['tokens'].items():
                    if v is not None:
                        state['tok'][k] = state['tok'].get(k, 0) + v
                if rec.get('reasoning') or rec['tokens'].get('reasoning'):
                    state['thought'] += 1
            else:
                state['fail'] += 1
                state['streak'] += 1
                if _is_gemini4_model(a.model) and str(rec.get('error') or '').startswith('HTTP 400'):
                    state['gemini4_400'] = True
                print('llm-call: %s failed after %d tries: %s' % (rec['id'], rec['attempts'], rec['error'][:200]), file=sys.stderr)
                if state['streak'] >= a.stop_after_failures:
                    stop.set()

    t0 = time.time()
    # Providers persist a shared prefix only after seeing it (DeepSeek: from the third
    # request; Anthropic: once the first response starts), so a burst of parallel first
    # requests all miss the cache. Running a few alone first lets the rest hit it.
    warm = todo[:a.warmup] if a.concurrency > 1 else []
    for it in warm:
        work(it)
    with cf.ThreadPoolExecutor(max_workers=max(1, a.concurrency)) as ex:
        list(ex.map(work, todo[len(warm):]))
    out.close()
    skipped = len(todo) - state['ok'] - state['fail']
    print('llm-call: ok %d, failed %d, not started %d, %.0fs; tokens %s'
          % (state['ok'], state['fail'], skipped, time.time() - t0, json.dumps(state['tok'])), file=sys.stderr)
    # Settings that a route ignores do not error; show what came back so drift is visible.
    print('llm-call: observed models %s; finish reasons %s'
          % (json.dumps(state['models']), json.dumps(state['finish'])), file=sys.stderr)
    print('llm-call: %d of %d ok results show thinking' % (state['thought'], state['ok']), file=sys.stderr)
    if a.protocol == 'messages' and 'reasoning_effort' in a.param and 'thinking' not in a.param:
        print('llm-call: warning: reasoning_effort is a chat field; Messages routes drop it silently. '
              'Use --param thinking=\'{"type":"enabled"}\'', file=sys.stderr)
    elif (not a.no_think or {'reasoning_effort', 'thinking'} & set(a.param)) and state['ok'] and not state['thought']:
        print('llm-call: warning: thinking was requested but no result shows any; check the route honours it',
              file=sys.stderr)
    if stop.is_set():
        print('llm-call: stopped after %d consecutive failures; rerun the same command to resume' % a.stop_after_failures,
              file=sys.stderr)
    if state['ok'] == 0 and state['fail'] > 0:
        print(_GEMINI4_400_HINT if state['gemini4_400'] else _STOP_ASK_FAIL_HINT, file=sys.stderr)
    return 0 if state['fail'] == 0 and skipped == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
