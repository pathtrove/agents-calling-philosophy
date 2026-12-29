"""CPA route defaults, credentials file location, and live dual-endpoint status fetcher.

Shared by tool-call.py, llm-call.py, jev-call.py, and agents-query.py.

Route resolution order:
1. If AGENTS_LOCAL_ROOT is set (non-empty), <AGENTS_LOCAL_ROOT>/api-routes.tsv is read strictly:
   missing, dangling symlink, unreadable, or unusable raises RuntimeError with no fallback.
2. Otherwise standard CPA route names resolve to AGENTS_CPA_BASE_URL (default http://127.0.0.1:8317):
   - tool / cpa-tool -> (<CPA_BASE>/tool, wire=cpa-tool)
   - cpa / cpa-v1 / cpa-8317 / cpa-* / auto / default -> (<CPA_BASE>/v1, wire=cpa-v1)
   (cpa-ag is intentionally excluded.)

Live status endpoints:
- GET <CPA_BASE>/tools-status/models (override: AGENTS_MODELS_URL)
- GET <CPA_BASE>/tools-status/harnesses (override: AGENTS_HARNESSES_URL)
Each endpoint is fetched independently with atomic disk caching under
AGENTS_CACHE_DIR (default ${XDG_CACHE_HOME:-~/.cache}/agents-calling-philosophy/{models,harnesses}.json).
Set AGENTS_NO_CACHE=1 to disable both reading and writing disk cache.
A failure on one endpoint falls back to its own cache (or reports unavailable) without blocking the other.

Credentials file: AGENTS_CREDENTIALS_FILE; else <data root>/private/credentials.env; else
~/.config/agents/credentials.env (preserving legacy <plugin dir>/private/credentials.env if it is
the only one present).
"""
from datetime import datetime, timezone
import json
import math
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CPA_BASE_URL = 'http://127.0.0.1:8317'
DEFAULT_CPA_TOKEN_ENV = 'OPENAI_LOCAL_8317_TOKEN'
NO_GATEWAY_CREDS_MSG = '这台机器没有网关凭据，模型和 jev 都调不了，请告诉用户。'
_CRED_LINE_RE = re.compile(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$')
DEFAULT_STATUS_TIMEOUT = 5.0
DEFAULT_FRESHNESS_SECONDS = 5400
HEADER = 'api_id'
VALID_STATUS_KINDS = ('models', 'harnesses')

_DEFAULT_V1_ROUTE_IDS = (
    'cpa',
    'cpa-v1',
    'cpa-8317',
    'cpa-pjlab',
    'cpa-auto-free',
    'cpa-yf',
    'cpa-wb',
    'cpa-suige',
    'cpa-fh',
    'cpa-zzz',
    'cpa-auto-interactive',
    'cpa-auto-batch',
    'auto',
    'default',
)
_DEFAULT_TOOL_ROUTE_IDS = ('tool', 'cpa-tool')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, 'redirect refused', headers, fp)


def _float_env(name, default):
    """A positive finite number from the environment, else default."""
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


DISCOVERY_TIMEOUT = _float_env('AGENTS_STATUS_TIMEOUT', DEFAULT_STATUS_TIMEOUT)


def data_root():
    return next((os.environ[k] for k in ('AGENTS_DATA_ROOT', 'CLAUDE_PLUGIN_DATA', 'PLUGIN_DATA', 'GROK_PLUGIN_DATA')
                 if os.environ.get(k)), '')


def local_override_dir():
    """Return explicit AGENTS_LOCAL_ROOT override path when set and non-empty, else None."""
    value = os.environ.get('AGENTS_LOCAL_ROOT', '').strip()
    return value or None


def local_dir(skill_dir):
    override = local_override_dir()
    if override:
        return override
    root = data_root()
    return os.path.join(root, 'local') if root else os.path.join(skill_dir, 'references', 'local')


def credentials_file(plugin_dir):
    if os.environ.get('AGENTS_CREDENTIALS_FILE'):
        return os.environ['AGENTS_CREDENTIALS_FILE']
    stable = os.path.join(os.path.expanduser('~'), '.config', 'agents', 'credentials.env')
    root = data_root()
    if root:
        candidate = os.path.join(root, 'private', 'credentials.env')
        if not os.path.isfile(candidate) and os.path.isfile(stable):
            return stable
        return candidate
    legacy = os.path.join(plugin_dir, 'private', 'credentials.env')
    return legacy if os.path.isfile(legacy) and not os.path.isfile(stable) else stable


def _read_cred_from_file(path, name):
    """Read a non-empty credential value for name from path, or None if missing/unreadable."""
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as fh:
            for line in fh:
                m = _CRED_LINE_RE.match(line)
                if m and m.group(1) == name:
                    v = m.group(2).strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in '\'"':
                        v = v[1:-1]
                    if v.strip():
                        return v
    except (OSError, UnicodeDecodeError):
        return None
    return None


def read_credential_optional(path, name):
    """Return credential value from env or credentials file, or None without raising."""
    val = os.environ.get(name)
    if val and val.strip():
        return val
    return _read_cred_from_file(path, name)


def has_gateway_credentials(local_dir=None, cred_env=DEFAULT_CPA_TOKEN_ENV):
    """Return True if cred_env is non-empty in env or the resolved credentials file.

    Never returns, logs, or prints the credential value.
    """
    if os.environ.get(cred_env, '').strip():
        return True
    plugin_dir = local_dir or os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))
    return _read_cred_from_file(credentials_file(plugin_dir), cred_env) is not None


def redact_token(text, token):
    if not token or not text:
        return text
    return str(text).replace(token, '[REDACTED]')


def status_cache_dir(override=None):
    if override:
        return str(override)
    env_dir = os.environ.get('AGENTS_CACHE_DIR', '').strip()
    if env_dir:
        return env_dir
    xdg = os.environ.get('XDG_CACHE_HOME', '').strip()
    base = xdg or os.path.join(os.path.expanduser('~'), '.cache')
    return os.path.join(base, 'agents-calling-philosophy')


def status_cache_path(kind, cache_dir=None):
    if kind not in VALID_STATUS_KINDS:
        raise ValueError('unsupported status endpoint kind: %r' % (kind,))
    return os.path.join(status_cache_dir(cache_dir), kind + '.json')


def validate_base_url(raw_url):
    """Validate an HTTP(S) base URL without echoing credentials, queries, or fragments."""
    base = (raw_url or '').strip().rstrip('/')
    if '@' in base:
        raise RuntimeError('base URL must not contain "@" (user:password@ credentials); use a bearer key instead')
    if '?' in base or '#' in base:
        raise RuntimeError('base URL must not contain a query or fragment (a key in ?api_key= would be printed); use a bearer key instead')
    try:
        parsed = urllib.parse.urlsplit(base)
        parsed.port
    except ValueError:
        raise RuntimeError('base URL is not a valid URL (scheme://host[:port]/path)') from None
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise RuntimeError('base URL is not a valid URL (scheme://host[:port]/path)')
    return base


def _env_truthy(name):
    return os.environ.get(name, '').strip().casefold() in ('1', 'true', 'yes', 'on')


def status_no_cache(override=None):
    if override is not None:
        return bool(override)
    return _env_truthy('AGENTS_NO_CACHE')


def cpa_base_url(base_url=None):
    raw = base_url if base_url is not None else os.environ.get('AGENTS_CPA_BASE_URL', '')
    raw = (raw or '').strip() or DEFAULT_CPA_BASE_URL
    return validate_base_url(raw)


def status_endpoint_url(kind, base_url=None):
    if kind not in VALID_STATUS_KINDS:
        raise ValueError('unsupported status endpoint kind: %r' % (kind,))
    if base_url is None:
        env_name = 'AGENTS_MODELS_URL' if kind == 'models' else 'AGENTS_HARNESSES_URL'
        override = os.environ.get(env_name, '').strip()
        if override:
            return validate_base_url(override)
    base = cpa_base_url(base_url)
    return '%s/tools-status/%s' % (base, kind)


def is_loopback_url(url):
    try:
        parsed = urllib.parse.urlsplit(url or '')
        return parsed.hostname in ('127.0.0.1', 'localhost', '::1')
    except ValueError:
        return False


def is_local_8317_url(url):
    try:
        parsed = urllib.parse.urlsplit(url or '')
        return parsed.hostname in ('127.0.0.1', 'localhost', '::1') and parsed.port == 8317
    except ValueError:
        return False


def parse(text):
    return [line.rstrip('\r\n').split('\t') for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith('#')]


def usable(rows):
    """A TSV registry is usable when it has >=1 data row and every data row has >=7 columns."""
    data = [r for r in rows if r and r[0] != HEADER]
    return bool(data) and all(len(r) >= 7 and r[0].strip() for r in data)


def resolve_cpa_route(api, base_url=None):
    """Resolve a standard CPA --api name to (base_url, wire, token_env, notes), or None."""
    api_low = (api or '').strip().casefold()
    if not api_low or api_low in ('cpa-ag', 'cpa-boyue'):
        return None
    base = cpa_base_url(base_url)
    if api_low in _DEFAULT_TOOL_ROUTE_IDS:
        return base + '/tool', 'cpa-tool', DEFAULT_CPA_TOKEN_ENV, 'CPA 工具网关 (默认)'
    if api_low in _DEFAULT_V1_ROUTE_IDS or api_low.startswith('cpa-'):
        return base + '/v1', 'cpa-v1', DEFAULT_CPA_TOKEN_ENV, 'CPA 8317 统一网关 (默认)'
    return None


def default_cpa_rows(base_url=None):
    base = cpa_base_url(base_url)
    rows = []
    for api_id in _DEFAULT_TOOL_ROUTE_IDS:
        rows.append([api_id, base + '/tool', 'cpa-tool', DEFAULT_CPA_TOKEN_ENV, '/', 'bearer', 'available', 'CPA 工具网关 (默认)'])
    for api_id in _DEFAULT_V1_ROUTE_IDS:
        rows.append([api_id, base + '/v1', 'cpa-v1', DEFAULT_CPA_TOKEN_ENV, '/models', 'bearer', 'available', 'CPA 8317 统一网关 (默认)'])
    return rows


def route_rows(script_dir=None):
    """Return (rows, note). note is None when loaded from an explicit AGENTS_LOCAL_ROOT override."""
    override = local_override_dir()
    if override is not None:
        path = os.path.join(override, 'api-routes.tsv')
        try:
            with open(path, 'rb') as f:
                text = f.read().decode('utf-8')
        except FileNotFoundError:
            if os.path.lexists(path):
                raise RuntimeError('route registry is not readable: %s (link target missing)' % path)
            raise RuntimeError('route registry is missing: %s' % path)
        except (OSError, UnicodeDecodeError) as e:
            raise RuntimeError('route registry is not readable: %s (%s)' % (path, type(e).__name__))
        rows = parse(text)
        if not usable(rows):
            raise RuntimeError('route registry has no data row or a row without the 7 required columns: %s' % path)
        return rows, None
    base = cpa_base_url()
    return default_cpa_rows(base), 'route from CPA default (%s)' % base


def _valid_status_payload(kind, payload):
    if not isinstance(payload, dict):
        return False
    if kind == 'models':
        return isinstance(payload.get('data'), list)
    if kind == 'harnesses':
        return isinstance(payload.get('harnesses'), list)
    if kind == 'performance':
        return any(isinstance(payload.get(k), list) for k in ('data', 'models', 'items'))
    return False


def performance_endpoint_url(base_url=None, window='24h'):
    if base_url is None:
        override = os.environ.get('AGENTS_PERFORMANCE_URL', '').strip()
        if override:
            if '@' in override or '#' in override:
                raise RuntimeError('performance URL must not contain "@" or "#"')
            parsed = urllib.parse.urlsplit(override)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                raise RuntimeError('performance URL is not a valid HTTP(S) URL')
            return override
    base = cpa_base_url(base_url)
    win = urllib.parse.quote(str(window or '24h').strip() or '24h', safe='')
    return '%s/tools-status/performance?window=%s' % (base, win)


def fetch_performance_endpoint(
    *,
    base_url=None,
    cache_dir=None,
    timeout=DEFAULT_STATUS_TIMEOUT,
    token=None,
    no_cache=None,
    window='24h',
):
    """Fetch <CPA_BASE>/tools-status/performance?window=<window> with atomic cache fallback.

    Returns (payload_or_None, meta). HTTP errors (including legacy 400) or network issues
    never raise and silently degrade to cache or unavailable.
    """
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        timeout = DEFAULT_STATUS_TIMEOUT

    try:
        url = performance_endpoint_url(base_url=base_url, window=window)
    except RuntimeError as exc:
        return None, {
            'source': 'unavailable',
            'kind': 'performance',
            'url': None,
            'generated_at': None,
            'cached_at': None,
            'error': str(exc),
            'cache_warning': None,
        }

    skip_cache = status_no_cache(no_cache)
    cpath = os.path.join(status_cache_dir(cache_dir), 'performance.json')

    effective_token = token
    if effective_token is None and is_loopback_url(url):
        plugin_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))
        effective_token = read_credential_optional(credentials_file(plugin_dir), DEFAULT_CPA_TOKEN_ENV)

    headers = {'Accept': 'application/json'}
    if effective_token:
        headers['Authorization'] = 'Bearer ' + effective_token

    handlers = [_NoRedirect()]
    if is_loopback_url(url):
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)

    err_summary = None
    try:
        req = urllib.request.Request(url, headers=headers, method='GET')
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
        payload = json.loads(raw.decode('utf-8'))
        if not _valid_status_payload('performance', payload):
            raise RuntimeError('返回 JSON 结构不符合 performance 契约')
        cache_warning = None
        if not skip_cache:
            try:
                _write_json_atomic(cpath, {'url': url, 'cached_at': _utc_now_iso(), 'payload': payload},
                                   prefix='.performance_')
            except OSError as exc:
                cache_warning = '缓存写入失败 (%s)' % type(exc).__name__
        return payload, {
            'source': 'live',
            'kind': 'performance',
            'url': url,
            'generated_at': payload.get('generated_at'),
            'cached_at': None,
            'error': None,
            'cache_warning': cache_warning,
        }
    except Exception as exc:
        err_summary = _summarize_fetch_error(exc, token=effective_token)

    if skip_cache:
        return None, {
            'source': 'unavailable',
            'kind': 'performance',
            'url': url,
            'generated_at': None,
            'cached_at': None,
            'error': err_summary,
            'cache_warning': None,
        }

    cached, cache_err = _read_status_cache(cpath, 'performance', url)
    if cached is not None:
        payload = cached['payload']
        return payload, {
            'source': 'cache',
            'kind': 'performance',
            'url': url,
            'generated_at': payload.get('generated_at'),
            'cached_at': cached['cached_at'],
            'error': err_summary,
            'cache_warning': None,
        }
    detail = err_summary if not cache_err else '%s; %s' % (err_summary, cache_err)
    return None, {
        'source': 'unavailable',
        'kind': 'performance',
        'url': url,
        'generated_at': None,
        'cached_at': None,
        'error': detail,
        'cache_warning': None,
    }


def _write_json_atomic(path, record, prefix='.status_'):
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=prefix)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(record, f, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_status_cache(path, kind, expected_url):
    try:
        with open(path, 'rb') as fh:
            rec = json.loads(fh.read().decode('utf-8'))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as exc:
        return None, 'cache unreadable (%s)' % type(exc).__name__
    if not isinstance(rec, dict):
        return None, 'cache format invalid'
    rec_url = rec.get('url')
    if isinstance(rec_url, str) and rec_url and rec_url.rstrip('/') != expected_url.rstrip('/'):
        return None, 'cache URL mismatch'
    payload = rec.get('payload')
    if not _valid_status_payload(kind, payload):
        return None, 'cache payload invalid'
    cached_at = rec.get('cached_at')
    if not isinstance(cached_at, str) or not cached_at.strip():
        try:
            mtime = os.path.getmtime(path)
            cached_at = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        except OSError:
            cached_at = 'unknown'
    return {'payload': payload, 'cached_at': cached_at.strip()}, None


def _summarize_fetch_error(exc, token=None):
    if isinstance(exc, urllib.error.HTTPError):
        return redact_token('HTTP %s' % exc.code, token)
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, TimeoutError) or 'timed out' in str(reason).casefold():
            return '请求超时'
        return redact_token(str(reason)[:120], token)
    if isinstance(exc, TimeoutError) or 'timed out' in str(exc).casefold():
        return '请求超时'
    if isinstance(exc, RuntimeError):
        return redact_token(str(exc)[:120], token)
    return redact_token('%s: %s' % (type(exc).__name__, str(exc)[:80]), token)


def _utc_now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_iso_timestamp(value):
    """Parse an ISO-8601 timestamp string into a UTC POSIX float, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def fetch_status_endpoint(
    kind,
    *,
    base_url=None,
    cache_dir=None,
    timeout=DEFAULT_STATUS_TIMEOUT,
    token=None,
    no_cache=None,
):
    """Fetch <CPA_BASE>/tools-status/<kind> with independent atomic cache fallback.

    Returns (payload_or_None, meta) where meta['source'] is 'live', 'cache', or 'unavailable'.
    """
    if kind not in VALID_STATUS_KINDS:
        raise ValueError('unsupported status endpoint kind: %r' % (kind,))
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        timeout = DEFAULT_STATUS_TIMEOUT

    try:
        url = status_endpoint_url(kind, base_url=base_url)
    except RuntimeError as exc:
        return None, {
            'source': 'unavailable',
            'kind': kind,
            'url': None,
            'generated_at': None,
            'cached_at': None,
            'error': str(exc),
            'cache_warning': None,
        }

    skip_cache = status_no_cache(no_cache)
    cpath = status_cache_path(kind, cache_dir=cache_dir)

    effective_token = token
    if effective_token is None and is_loopback_url(url):
        plugin_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))
        effective_token = read_credential_optional(credentials_file(plugin_dir), DEFAULT_CPA_TOKEN_ENV)

    headers = {'Accept': 'application/json'}
    if effective_token:
        headers['Authorization'] = 'Bearer ' + effective_token

    handlers = [_NoRedirect()]
    if is_loopback_url(url):
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)

    err_summary = None
    try:
        req = urllib.request.Request(url, headers=headers, method='GET')
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
        payload = json.loads(raw.decode('utf-8'))
        if not _valid_status_payload(kind, payload):
            raise RuntimeError('返回 JSON 结构不符合 %s 契约' % kind)
        cache_warning = None
        if not skip_cache:
            try:
                _write_json_atomic(cpath, {'url': url, 'cached_at': _utc_now_iso(), 'payload': payload},
                                   prefix='.%s_' % kind)
            except OSError as exc:
                cache_warning = '缓存写入失败 (%s)' % type(exc).__name__
        return payload, {
            'source': 'live',
            'kind': kind,
            'url': url,
            'generated_at': payload.get('generated_at'),
            'cached_at': None,
            'error': None,
            'cache_warning': cache_warning,
        }
    except Exception as exc:
        err_summary = _summarize_fetch_error(exc, token=effective_token)

    if skip_cache:
        return None, {
            'source': 'unavailable',
            'kind': kind,
            'url': url,
            'generated_at': None,
            'cached_at': None,
            'error': err_summary,
            'cache_warning': None,
        }

    cached, cache_err = _read_status_cache(cpath, kind, url)
    if cached is not None:
        payload = cached['payload']
        return payload, {
            'source': 'cache',
            'kind': kind,
            'url': url,
            'generated_at': payload.get('generated_at'),
            'cached_at': cached['cached_at'],
            'error': err_summary,
            'cache_warning': None,
        }
    detail = err_summary if not cache_err else '%s; %s' % (err_summary, cache_err)
    return None, {
        'source': 'unavailable',
        'kind': kind,
        'url': url,
        'generated_at': None,
        'cached_at': None,
        'error': detail,
        'cache_warning': None,
    }
