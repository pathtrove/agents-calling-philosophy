#!/usr/bin/env python3
"""Offline tests for routes.py CPA defaults, dual-endpoint status fetcher, credentials, and URL checks."""
import http.server
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = Path(__file__).resolve().parent


def load_routes():
    spec = importlib.util.spec_from_file_location('agents_routes', str(HERE / 'routes.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


routes = ROUTES = load_routes()


def _make_handler(state):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state['requests'].append((self.path, self.headers.get('Authorization')))
            entry = state['routes'].get(self.path)
            if entry is None:
                self.send_response(404)
                self.end_headers()
                return
            code, payload = entry
            raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            return
    return Handler


class RouteTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='routes_test_'))
        self.root = self.tmp
        self.home = self.tmp / 'home'
        self.saved = {k: os.environ.get(k) for k in (
            'AGENTS_LOCAL_ROOT', 'AGENTS_DATA_ROOT', 'CLAUDE_PLUGIN_DATA',
            'PLUGIN_DATA', 'GROK_PLUGIN_DATA', 'AGENTS_CREDENTIALS_FILE',
            'AGENTS_CACHE_DIR', 'AGENTS_CPA_BASE_URL', 'AGENTS_MODELS_URL',
            'AGENTS_HARNESSES_URL', 'AGENTS_NO_CACHE', 'OPENAI_LOCAL_8317_TOKEN',
            'XDG_CACHE_HOME', 'HOME',
        )}
        for k in self.saved:
            os.environ.pop(k, None)
        os.environ['HOME'] = str(self.tmp / 'home')
        os.environ['AGENTS_CACHE_DIR'] = str(self.tmp / 'cache')
        (self.tmp / 'home').mkdir()

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, path, text):
        return self.write(path, text)

    def write(self, path, text):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding='utf-8')
        return p


class CpaRouteDefaultsTests(RouteTestCase):
    def test_default_cpa_routes_and_override(self):
        self.assertEqual(ROUTES.cpa_base_url(), 'http://127.0.0.1:8317')
        self.assertEqual(
            ROUTES.resolve_cpa_route('cpa'),
            ('http://127.0.0.1:8317/v1', 'cpa-v1', 'OPENAI_LOCAL_8317_TOKEN', 'CPA 8317 统一网关 (默认)'),
        )
        self.assertIsNone(ROUTES.resolve_cpa_route('cpa-boyue'))
        self.assertNotIn('cpa-boyue', ROUTES._DEFAULT_V1_ROUTE_IDS)
        self.assertEqual(ROUTES.resolve_cpa_route('cpa-auto-free')[:3], ('http://127.0.0.1:8317/v1', 'cpa-v1', 'OPENAI_LOCAL_8317_TOKEN'))
        self.assertEqual(ROUTES.resolve_cpa_route('cpa-custom-x')[:2], ('http://127.0.0.1:8317/v1', 'cpa-v1'))
        self.assertEqual(ROUTES.resolve_cpa_route('tool')[:2], ('http://127.0.0.1:8317/tool', 'cpa-tool'))
        self.assertEqual(ROUTES.resolve_cpa_route('cpa-tool')[:2], ('http://127.0.0.1:8317/tool', 'cpa-tool'))
        self.assertIsNone(ROUTES.resolve_cpa_route('cpa-ag'))
        self.assertIsNone(ROUTES.resolve_cpa_route('unknown-api'))

        os.environ['AGENTS_CPA_BASE_URL'] = 'http://127.0.0.1:19999/'
        rows, note = ROUTES.route_rows(str(HERE))
        self.assertIn('http://127.0.0.1:19999', note)
        by_id = {r[0]: r for r in rows}
        self.assertNotIn('cpa-boyue', by_id)
        self.assertEqual(by_id['cpa-auto-free'][1], 'http://127.0.0.1:19999/v1')
        self.assertEqual(by_id['tool'][1], 'http://127.0.0.1:19999/tool')
        self.assertNotIn('cpa-ag', by_id)

    def test_explicit_agents_local_root_is_strict(self):
        local = self.tmp / 'local'
        local.mkdir()
        os.environ['AGENTS_LOCAL_ROOT'] = str(local)
        with self.assertRaisesRegex(RuntimeError, 'missing'):
            ROUTES.route_rows(str(HERE))

        # Dangling symlink
        (local / 'api-routes.tsv').symlink_to(local / 'nope.tsv')
        with self.assertRaisesRegex(RuntimeError, 'link target missing'):
            ROUTES.route_rows(str(HERE))
        (local / 'api-routes.tsv').unlink()

        # Truncated row rejected
        self.write(local / 'api-routes.tsv', 'cpa\thttp://127.0.0.1:9/v1\tcpa-v1\n')
        with self.assertRaisesRegex(RuntimeError, '7 required columns'):
            ROUTES.route_rows(str(HERE))

        # Valid TSV honored with note=None
        self.write(
            local / 'api-routes.tsv',
            'api_id\tbase_url\twire_protocol\tcredential_ref\tmodels_path\tauth_scheme\tstate\tnotes\n'
            'fixture\thttp://127.0.0.1:18888/v1\topenai-chat\tFIXTURE_KEY\t/models\tbearer\tavailable\tok\n',
        )
        rows, note = ROUTES.route_rows(str(HERE))
        self.assertIsNone(note)
        self.assertEqual(rows[-1][0], 'fixture')

    def test_validate_base_url_rejects_secrets(self):
        for bad in (
            'http://u:SECRET@127.0.0.1:8317',
            'http://127.0.0.1:8317?api_key=SECRET',
            'http://127.0.0.1:8317#SECRET',
            'ftp://127.0.0.1:8317',
            'http://127.0.0.1:99999',
        ):
            with self.assertRaises(RuntimeError) as ctx:
                ROUTES.validate_base_url(bad)
            self.assertNotIn('SECRET', str(ctx.exception))


class StatusFetcherTests(RouteTestCase):
    def setUp(self):
        super().setUp()
        self.state = {'routes': {}, 'requests': []}
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _make_handler(self.state))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.models_payload = {
            'generated_at': '2026-12-22T14:40:00Z',
            'usage_policy_source': 'pathtrove-docs/网关使用说明.md#模型通道',
            'data': [{'id': 'auto-free/deepseek-flash', 'status': 'ok', 'usage_policy': {'billing': 'free', 'use': 'direct'}}],
            'retired': [],
        }
        self.harnesses_payload = {
            'schema_version': '1.0',
            'source': 'harness-ops',
            'generated_at': '2026-12-22T14:51:41Z',
            'freshness_seconds': 5400,
            'host_aliases': {'71': ['cascades']},
            'harnesses': [{'id': 'wsl/codex', 'host': 'wsl', 'harness': 'codex', 'status': 'ok'}],
            'retired': [],
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        super().tearDown()

    def test_live_fetch_populates_independent_caches(self):
        self.state['routes']['/tools-status/models'] = (200, self.models_payload)
        self.state['routes']['/tools-status/harnesses'] = (200, self.harnesses_payload)

        m, mm = ROUTES.fetch_status_endpoint('models', base_url=self.base, cache_dir=self.tmp / 'c')
        h, hm = ROUTES.fetch_status_endpoint('harnesses', base_url=self.base, cache_dir=self.tmp / 'c')
        self.assertEqual(mm['source'], 'live')
        self.assertEqual(hm['source'], 'live')
        self.assertEqual(m['data'][0]['id'], 'auto-free/deepseek-flash')
        self.assertEqual(h['harnesses'][0]['id'], 'wsl/codex')
        self.assertTrue((self.tmp / 'c' / 'models.json').is_file())
        self.assertTrue((self.tmp / 'c' / 'harnesses.json').is_file())

    def test_performance_endpoint_live_cache_and_400_fallback(self):
        cdir = self.tmp / 'c_perf'
        perf_payload = {'window': '24h', 'data': [{'id': 'auto-free/deepseek-flash', 'summary': {'sample_count': 20}}]}
        self.state['routes']['/tools-status/performance?window=24h'] = (200, perf_payload)
        p, pm = ROUTES.fetch_performance_endpoint(base_url=self.base, cache_dir=cdir)
        self.assertEqual(pm['source'], 'live')
        self.assertEqual(p['data'][0]['id'], 'auto-free/deepseek-flash')
        self.assertTrue((cdir / 'performance.json').is_file())

        # Legacy 400 with no cache silently degrades to unavailable
        cdir_empty = self.tmp / 'c_perf_empty'
        self.state['routes']['/tools-status/performance?window=24h'] = (400, {'error': 'model query parameter is required'})
        p2, pm2 = ROUTES.fetch_performance_endpoint(base_url=self.base, cache_dir=cdir_empty)
        self.assertIsNone(p2)
        self.assertEqual(pm2['source'], 'unavailable')

        # Legacy 400 with warm cache falls back to cache
        p3, pm3 = ROUTES.fetch_performance_endpoint(base_url=self.base, cache_dir=cdir)
        self.assertEqual(pm3['source'], 'cache')
        self.assertEqual(p3['data'][0]['id'], 'auto-free/deepseek-flash')

    def test_single_side_failure_uses_cache_without_blocking_other_side(self):
        cdir = self.tmp / 'c'
        self.state['routes']['/tools-status/models'] = (200, self.models_payload)
        self.state['routes']['/tools-status/harnesses'] = (200, self.harnesses_payload)
        ROUTES.fetch_status_endpoint('models', base_url=self.base, cache_dir=cdir)
        ROUTES.fetch_status_endpoint('harnesses', base_url=self.base, cache_dir=cdir)

        # Harnesses fails with 503 while models stays live
        self.state['routes']['/tools-status/harnesses'] = (503, {'error': 'down'})
        m, mm = ROUTES.fetch_status_endpoint('models', base_url=self.base, cache_dir=cdir)
        h, hm = ROUTES.fetch_status_endpoint('harnesses', base_url=self.base, cache_dir=cdir)
        self.assertEqual(mm['source'], 'live')
        self.assertEqual(hm['source'], 'cache')
        self.assertTrue(hm['cached_at'])
        self.assertIn('503', hm['error'])
        self.assertEqual(h['harnesses'][0]['id'], 'wsl/codex')

    def test_unavailable_without_cache_and_bad_schema_and_url_mismatch(self):
        cdir = self.tmp / 'c'
        self.state['routes']['/tools-status/models'] = (200, b'{bad json')
        self.state['routes']['/tools-status/harnesses'] = (503, {'error': 'down'})
        m, mm = ROUTES.fetch_status_endpoint('models', base_url=self.base, cache_dir=cdir)
        h, hm = ROUTES.fetch_status_endpoint('harnesses', base_url=self.base, cache_dir=cdir)
        self.assertIsNone(m)
        self.assertEqual(mm['source'], 'unavailable')
        self.assertIsNone(h)
        self.assertEqual(hm['source'], 'unavailable')

        # Schema mismatch falls back to unavailable
        self.state['routes']['/tools-status/models'] = (200, {'unexpected': []})
        m2, mm2 = ROUTES.fetch_status_endpoint('models', base_url=self.base, cache_dir=cdir)
        self.assertIsNone(m2)
        self.assertEqual(mm2['source'], 'unavailable')

        # Mismatched cache URL must not be reused
        self.write(
            cdir / 'models.json',
            json.dumps({'url': 'http://127.0.0.1:1/tools-status/models', 'cached_at': '2026-12-22T00:00:00Z', 'payload': self.models_payload}),
        )
        m3, mm3 = ROUTES.fetch_status_endpoint('models', base_url=self.base, cache_dir=cdir)
        self.assertIsNone(m3)
        self.assertIn('mismatch', mm3['error'])

    def test_unwritable_cache_still_returns_live(self):
        cfile = self.tmp / 'not_a_dir'
        cfile.write_text('x', encoding='utf-8')
        self.state['routes']['/tools-status/models'] = (200, self.models_payload)
        m, mm = ROUTES.fetch_status_endpoint('models', base_url=self.base, cache_dir=cfile)
        self.assertIsNotNone(m)
        self.assertEqual(mm['source'], 'live')
        self.assertTrue(mm['cache_warning'])


    def test_independent_endpoint_urls_and_no_cache_degraded_modes(self):
        cdir = self.tmp / 'c'
        self.state['routes']['/custom-models'] = (200, self.models_payload)
        self.state['routes']['/custom-harnesses'] = (200, self.harnesses_payload)
        os.environ['AGENTS_MODELS_URL'] = self.base + '/custom-models'
        os.environ['AGENTS_HARNESSES_URL'] = self.base + '/custom-harnesses'

        # First populate cache normally
        m0, mm0 = ROUTES.fetch_status_endpoint('models', cache_dir=cdir)
        h0, hm0 = ROUTES.fetch_status_endpoint('harnesses', cache_dir=cdir)
        self.assertEqual((mm0['source'], hm0['source']), ('live', 'live'))
        self.assertTrue((cdir / 'models.json').is_file())
        self.assertTrue((cdir / 'harnesses.json').is_file())

        # With AGENTS_NO_CACHE=1, fresh cache dir stays empty on live success
        cdir2 = self.tmp / 'c2'
        os.environ['AGENTS_NO_CACHE'] = '1'
        m1, mm1 = ROUTES.fetch_status_endpoint('models', cache_dir=cdir2)
        self.assertIsNotNone(m1)
        self.assertEqual(mm1['source'], 'live')
        self.assertFalse((cdir2 / 'models.json').exists())

        # (a) models unreachable + harnesses 200 (must NOT fall back to existing cache!)
        os.environ['AGENTS_MODELS_URL'] = self.base + '/missing-models'
        m_a, mm_a = ROUTES.fetch_status_endpoint('models', cache_dir=cdir)
        h_a, hm_a = ROUTES.fetch_status_endpoint('harnesses', cache_dir=cdir)
        self.assertIsNone(m_a)
        self.assertEqual(mm_a['source'], 'unavailable')
        self.assertIsNotNone(h_a)
        self.assertEqual(hm_a['source'], 'live')

        # (b) models 200 + harnesses unreachable
        os.environ['AGENTS_MODELS_URL'] = self.base + '/custom-models'
        os.environ['AGENTS_HARNESSES_URL'] = self.base + '/missing-harnesses'
        m_b, mm_b = ROUTES.fetch_status_endpoint('models', cache_dir=cdir)
        h_b, hm_b = ROUTES.fetch_status_endpoint('harnesses', cache_dir=cdir)
        self.assertIsNotNone(m_b)
        self.assertEqual(mm_b['source'], 'live')
        self.assertIsNone(h_b)
        self.assertEqual(hm_b['source'], 'unavailable')

        # (c) both unreachable
        os.environ['AGENTS_MODELS_URL'] = self.base + '/missing-models'
        os.environ['AGENTS_HARNESSES_URL'] = self.base + '/missing-harnesses'
        m_c, mm_c = ROUTES.fetch_status_endpoint('models', cache_dir=cdir)
        h_c, hm_c = ROUTES.fetch_status_endpoint('harnesses', cache_dir=cdir)
        self.assertIsNone(m_c)
        self.assertIsNone(h_c)
        self.assertEqual((mm_c['source'], hm_c['source']), ('unavailable', 'unavailable'))


class CredentialsFileTests(RouteTestCase):
    def test_explicit_credentials_variable_wins(self):
        os.environ['AGENTS_CREDENTIALS_FILE'] = '/explicit/creds.env'
        os.environ['AGENTS_DATA_ROOT'] = str(self.root / 'data')
        self.assertEqual(routes.credentials_file(str(self.root / 'plugin')), '/explicit/creds.env')

    def test_data_root_private_file(self):
        os.environ['AGENTS_DATA_ROOT'] = str(self.root / 'data')
        self.assertEqual(routes.credentials_file(str(self.root / 'plugin')),
                         str(self.root / 'data' / 'private' / 'credentials.env'))

    def test_data_root_missing_falls_back_to_home_config(self):
        os.environ['PLUGIN_DATA'] = str(self.root / 'empty-plugin-data')
        stable = self.home / '.config' / 'agents' / 'credentials.env'
        self.put(stable, 'OPENAI_LOCAL_8317_TOKEN=tok\n')
        self.assertEqual(routes.credentials_file(str(self.root / 'plugin')), str(stable))

    def test_only_legacy_plugin_file_exists(self):
        legacy = self.root / 'plugin' / 'private' / 'credentials.env'
        self.put(legacy, 'OPENAI_LOCAL_8317_TOKEN=x\n')
        self.assertEqual(routes.credentials_file(str(self.root / 'plugin')), str(legacy))

    def test_no_file_anywhere_uses_home_config(self):
        self.assertEqual(routes.credentials_file(str(self.root / 'plugin')),
                         str(self.home / '.config' / 'agents' / 'credentials.env'))

    def test_home_config_file_beats_legacy_plugin_file(self):
        self.put(self.root / 'plugin' / 'private' / 'credentials.env', 'OPENAI_LOCAL_8317_TOKEN=old\n')
        stable = self.home / '.config' / 'agents' / 'credentials.env'
        self.put(stable, 'OPENAI_LOCAL_8317_TOKEN=new\n')
        self.assertEqual(routes.credentials_file(str(self.root / 'plugin')), str(stable))

    def test_has_gateway_credentials_env_file_and_negative_cases(self):
        plugin = str(self.root / 'plugin')
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), False)

        # Whitespace-only env var is treated as missing
        os.environ['OPENAI_LOCAL_8317_TOKEN'] = '   '
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), False)

        # Non-empty env var returns True
        os.environ['OPENAI_LOCAL_8317_TOKEN'] = 'dummy-tok-123'
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), True)
        del os.environ['OPENAI_LOCAL_8317_TOKEN']

        # File with unrelated var or empty/whitespace value returns False
        stable = self.home / '.config' / 'agents' / 'credentials.env'
        self.put(stable, 'OTHER_TOKEN=abc\nOPENAI_LOCAL_8317_TOKEN="   "\n')
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), False)

        # File with export + quoted value returns True
        self.put(stable, 'export OPENAI_LOCAL_8317_TOKEN="dummy-file-tok"\n')
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), True)

        # Explicit unreadable/directory AGENTS_CREDENTIALS_FILE returns False
        bad_dir = self.root / 'creds_dir'
        bad_dir.mkdir()
        os.environ['AGENTS_CREDENTIALS_FILE'] = str(bad_dir)
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), False)

        # Non-UTF-8 unreadable content returns False
        bad_bin = self.root / 'creds_bin.env'
        bad_bin.write_bytes(b'\xff\xfe\x00')
        os.environ['AGENTS_CREDENTIALS_FILE'] = str(bad_bin)
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), False)

        # Non-existent explicit file returns False
        os.environ['AGENTS_CREDENTIALS_FILE'] = str(self.root / 'missing.env')
        self.assertIs(routes.has_gateway_credentials(local_dir=plugin), False)




class LlmCallUserinfoTests(unittest.TestCase):
    """llm-call.py refuses a bad --base-url before any request or output file, and its messages never echo the URL."""

    def refused(self, base_url):
        with tempfile.TemporaryDirectory() as tmp:
            infile = os.path.join(tmp, 'in.jsonl')
            outfile = os.path.join(tmp, 'out.jsonl')
            Path(infile).write_text('{"id": "1", "prompt": "hi"}\n', encoding='utf-8')
            env = {'PATH': os.environ.get('PATH', ''), 'X': 'x'}  # X is the bearer key placeholder
            try:
                result = subprocess.run(
                    [sys.executable, '-B', str(HERE / 'llm-call.py'), '--base-url', base_url, '--key-env', 'X',
                     '--model', 'm', '--in', infile, '--out', outfile],
                    env=env, cwd=tmp, capture_output=True, text=True, timeout=30)  # a refusal takes milliseconds
            except subprocess.TimeoutExpired:
                self.fail('llm-call did not refuse %r; it kept running for 30 s' % base_url)
            out_created = os.path.exists(outfile)
        return result, out_created

    def assert_refused(self, base_url, message):
        result, out_created = self.refused(base_url)
        self.assertEqual(result.returncode, 2)
        self.assertIn(message, result.stderr)
        self.assertNotIn('PLACEHOLDERSECRET', result.stdout + result.stderr)
        self.assertNotIn(base_url, result.stderr)  # the message does not echo the URL
        self.assertFalse(out_created)  # refused before any output was opened

    def test_userinfo_is_refused_with_fixed_text(self):
        self.assert_refused('http://user:PLACEHOLDERSECRET@127.0.0.1/v1', 'must not contain')

    def test_fullwidth_colon_before_the_port_with_userinfo(self):
        self.assert_refused('http://user:PLACEHOLDERSECRET@127.0.0.1：8317/v1', 'must not contain')

    def test_missing_colon_after_the_scheme_with_userinfo(self):
        self.assert_refused('http//u:PLACEHOLDERSECRET@h/v1', 'must not contain')

    def test_fullwidth_colon_before_the_port_without_userinfo_is_not_a_valid_url(self):
        self.assert_refused('http://127.0.0.1：8317/v1', 'not a valid URL')

    def test_non_http_scheme_is_not_a_valid_url(self):
        self.assert_refused('ftp://127.0.0.1/v1', 'not a valid URL')

    def test_non_numeric_port_is_not_a_valid_url(self):
        self.assert_refused('http://127.0.0.1:abc/v1', 'not a valid URL')

    def test_port_out_of_range_is_not_a_valid_url(self):
        self.assert_refused('http://127.0.0.1:99999/v1', 'not a valid URL')

    def test_empty_host_is_not_a_valid_url(self):
        self.assert_refused('http:///v1', 'not a valid URL')

    def test_query_string_is_refused_without_echoing_the_key(self):
        self.assert_refused('http://127.0.0.1/v1?api_key=PLACEHOLDERSECRET', 'must not contain a query or fragment')

    def test_fragment_is_refused_without_echoing_it(self):
        self.assert_refused('http://127.0.0.1/v1#PLACEHOLDERSECRET', 'must not contain a query or fragment')


if __name__ == '__main__':
    unittest.main()
