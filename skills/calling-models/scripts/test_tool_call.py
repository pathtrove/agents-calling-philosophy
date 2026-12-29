#!/usr/bin/env python3
"""Offline tests for tool-call.py and its tools, using a local HTTP mock of /tool/... only."""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
from email import message_from_bytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


SCRIPT = Path(__file__).with_name('tool-call.py')
KEY = 'unit-test-key'  # the mock echoes it in some error bodies, to test redaction


def parse_multipart(ctype, body):
    """Split a multipart/form-data body into dicts: name, filename, value (bytes)."""
    message = message_from_bytes(b'Content-Type: ' + ctype.encode('latin-1') + b'\r\n\r\n' + body)
    return [{'name': part.get_param('name', header='content-disposition'),
             'filename': part.get_filename(),
             'value': part.get_payload(decode=True)} for part in message.get_payload()]


class Mock:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []  # dicts: method, path, query, auth, ctype, body
        self.counts = {}
        self.tasks = {}
        self.task_seq = 0


def start_mock():
    mock = Mock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def reply(self, status, payload, ctype='application/json', headers=None):
            if isinstance(payload, (dict, list)):
                payload = json.dumps(payload).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', ctype)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def handle_any(self, method):
            length = int(self.headers.get('Content-Length', '0'))
            body = self.rfile.read(length) if length else b''
            url = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(url.query)
            auth = self.headers.get('Authorization')
            with mock.lock:
                mock.calls.append({'method': method, 'path': url.path, 'query': query, 'auth': auth,
                                   'ctype': self.headers.get('Content-Type'), 'body': body})
            if auth != 'Bearer ' + KEY:
                return self.reply(401, {'error': 'missing or invalid API key'})
            return self.answer(method, url.path, query, body)

        def do_GET(self):
            self.handle_any('GET')

        def do_POST(self):
            self.handle_any('POST')

        def do_PUT(self):
            self.handle_any('PUT')

        def answer(self, method, path, query, body):
            if method == 'GET' and path == '/tool/':
                return self.reply(200, {'object': 'list', 'data': [{'id': 'jev'}, {'id': 'mineru'}, {'id': 'oxr'}]})
            if method == 'GET' and path == '/tool/jev/schema':
                return self.reply(200, {'tool': 'jev', 'endpoints': []})
            if method == 'GET' and path == '/tool/jev/health':
                return self.reply(200, {'status': 'ok'})
            if method == 'GET' and path == '/tool/jev/models':
                return self.reply(500, {'error': 'upstream refused token ' + KEY})
            if method == 'GET' and path == '/tool/gemini/healthz':
                return self.reply(200, {'status': 'ok'})
            if method == 'GET' and path == '/tool/gemini/models':
                return self.reply(200, {'object': 'list', 'data': [{'id': 'gemini4-carbon'}]})
            if method == 'GET' and path == '/tool/gemini/schema':
                return self.reply(200, {'tool': 'gemini', 'endpoints': []})
            if method == 'POST' and path == '/tool/jev/systemone':
                return self.judge(body)
            if path.startswith('/tool/oxr/'):
                return self.oxr(method, path, body)
            if path.startswith('/tool/mineru/'):
                return self.mineru(method, path, query, body)
            return self.reply(404, {'error': 'not found'})

        def judge(self, body):
            data = json.loads(body)
            state = data.get('state', '')
            sample = state['answer'] if isinstance(state, dict) else state
            with mock.lock:
                mock.counts[sample] = mock.counts.get(sample, 0) + 1
                count = mock.counts[sample]
            if sample == 'retry' and count == 1:
                return self.reply(429, b'<html>busy</html>', 'text/html', {'Retry-After': '0'})
            if sample == 'warming' and count == 1:
                return self.reply(503, {'code': 'model_warming'}, headers={'Retry-After': '0'})
            if sample == 'fail504':
                return self.reply(504, {'error': 'processing deadline'})
            if sample == 'fail422':
                return self.reply(422, {'error': 'nonempty state and questions are required'})
            if sample == 'leaky':
                return self.reply(500, {'error': 'gateway logged token ' + KEY})
            answers = {name: {'type': q.get('type', 'noul'), 'noul': 0.75}
                       for name, q in data['questions'].items()}
            return self.reply(200, {'model': 'mock-model', 'answers': answers,
                                    'usage': {'input_tokens': 1, 'output_tokens': 0}})

        def mineru(self, method, path, query, body):
            # MinerU 4.1.2 task API as CPA forwards it: JSON body in, file bytes by PUT, zip out.
            upstream = 'http://127.0.0.1:18001/v1'
            prefix = '/tool/mineru/tasks'
            if method == 'POST' and path == prefix:
                if query:
                    return self.reply(400, {'code': 'invalid_request',
                                            'message': 'POST parameters must be supplied in the JSON body, not the URL'})
                data = json.loads(body)
                f0 = data['files'][0]
                name = f0['file_name']
                formats = data.get('output_formats', [])
                if [f for f in formats if f not in ('default', 'docx', 'html', 'latex')]:
                    return self.reply(400, {'error': {'code': 'invalid_request',
                                                      'message': 'output_formats: %s' % formats}})
                with mock.lock:
                    mock.counts[('submit', name)] = mock.counts.get(('submit', name), 0) + 1
                    retry = name == 'retry-once.pdf' and mock.counts[('submit', name)] == 1
                    if not retry:
                        mock.task_seq += 1
                        tid, fid = 'job_%d' % mock.task_seq, 'file-%d' % mock.task_seq
                        mock.tasks[tid] = {'file': name, 'file_id': fid, 'bytes': f0['bytes'],
                                           'uploaded': False, 'polls': 0, 'output_formats': formats}
                if retry:
                    return self.reply(429, {'error': 'busy'}, headers={'Retry-After': '0'})
                return self.reply(202, {'task_id': tid, 'status': 'waiting-file', 'files': [
                    {'file_id': fid, 'file_name': name, 'status': 'waiting-file',
                     'upload': {'url': '%s/tasks/%s/uploads/%s' % (upstream, tid, fid),
                                'headers': {'Content-Type': 'application/octet-stream'},
                                'expires_at': 4102444800}}]})
            if method == 'PUT' and path.startswith(prefix + '/') and '/uploads/' in path:
                tid, _, fid = path[len(prefix) + 1:].partition('/uploads/')
                with mock.lock:
                    task = mock.tasks.get(tid)
                    accepted = task is not None and fid == task['file_id'] and len(body) == task['bytes']
                    if accepted:
                        task['uploaded'] = True
                if not accepted:
                    return self.reply(404, {'error': 'no such upload'})
                return self.reply(200, {'task_id': tid, 'file_id': fid, 'status': 'pending'})
            if method == 'GET' and path.startswith(prefix + '/') and '/' not in path[len(prefix) + 1:]:
                tid = path[len(prefix) + 1:]
                with mock.lock:
                    task = mock.tasks.get(tid)
                    if task is not None:
                        task['polls'] += 1
                        polls = task['polls']
                if task is None:
                    return self.reply(404, {'error': 'no such task'})
                answer = {'task_id': tid, 'output_formats': task['output_formats'] or ['default'],
                          'files': [{'file_id': task['file_id'], 'file_name': task['file'],
                                     'bytes': task['bytes'], 'status': 'waiting-file'}]}
                if not task['uploaded']:
                    return self.reply(200, dict(answer, status='waiting-file'))
                if task['file'].startswith('fail'):
                    answer['files'][0]['status'] = 'failed'
                    return self.reply(200, dict(answer, status='failed', error={'code': 'parse_failed'}))
                if task['file'].startswith('never') or polls < 3:
                    return self.reply(200, dict(answer, status='pending'))
                answer['files'][0]['status'] = 'completed'
                # The upstream names absolute http://<upstream>/v1/ URLs; CPA does not rewrite them.
                answer['files'][0]['result_url'] = '%s/files/%s/content' % (upstream, task['file_id'])
                return self.reply(200, dict(answer, status='completed'))
            if method == 'GET' and path.startswith('/tool/mineru/files/') and path.endswith('/content'):
                fid = path[len('/tool/mineru/files/'):-len('/content')]
                with mock.lock:
                    names = [t['file'] for t in mock.tasks.values() if t['file_id'] == fid]
                if not names:
                    return self.reply(404, {'error': 'no such file'})
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w') as z:
                    z.writestr('markdown.md', '# parsed %s' % names[0])
                return self.reply(200, buf.getvalue(), 'application/zip')
            return self.reply(404, {'error': 'not found'})

        def oxr(self, method, path, body):
            if method != 'POST' or path != '/tool/oxr/parse/sync':
                return self.reply(404, {'error': 'not found'})
            parts = parse_multipart(self.headers.get('Content-Type'), body)
            name = next((p['filename'] for p in parts if p['name'] == 'file'), '')
            with mock.lock:
                mock.counts[('oxr', name)] = mock.counts.get(('oxr', name), 0) + 1
                count = mock.counts[('oxr', name)]
            if name.startswith('warm') and count == 1:
                return self.reply(503, {'code': 'model_warming', 'message': 'warming up'},
                                  headers={'Retry-After': '0'})
            if name.startswith('bad'):
                return self.reply(200, {'code': 1133, 'message': 'element_formats: unsupported value',
                                        'warnings': [], 'data': None})
            return self.reply(200, {'code': 0, 'message': 'ok', 'warnings': [],
                                    'data': {'task_id': 'oxr-' + name, 'error': None,
                                             'result': {'file_name': name,
                                                        'outputs': {'markdown': '# parsed %s' % name,
                                                                    'json': {'pages': [{'index': 1}]}}},
                                             'metadata': {'file_type': 'pdf', 'page_num': 2,
                                                          'processing_time_ms': 1234}}})

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, mock


class ToolCallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='tool-call-test-')
        self.root = Path(self.tmp.name)
        self.server, self.server_thread, self.mock = start_mock()
        self.local = self.root / 'local'
        self.local.mkdir()
        self.key_file = self.root / 'mock-key'
        self.key_file.write_text(KEY + '\n', encoding='utf-8')
        base = 'http://127.0.0.1:%d/tool' % self.server.server_address[1]
        (self.local / 'api-routes.tsv').write_text(
            'api_id\tbase_url\twire_protocol\tcredential_ref\tmodels_path\tauth_scheme\tstate\tnotes\n'
            'tool\t%s\tcpa-tool\tfile:%s\t/\tbearer\tavailable\tlocal mock\n' % (base, self.key_file),
            encoding='utf-8')
        self.env = dict(os.environ)
        self.env['AGENTS_LOCAL_ROOT'] = str(self.local)
        for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
            self.env.pop(name, None)
        self.input = self.root / 'input.jsonl'
        self.output = self.root / 'output.jsonl'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=2)
        self.tmp.cleanup()

    def run_tool(self, *args, stdin=None):
        return subprocess.run([sys.executable, '-B', str(SCRIPT), *args], env=self.env, text=True,
                              capture_output=True, input=stdin, timeout=60)

    def batch(self, tool, *extra):
        return self.run_tool(tool, '--in', str(self.input), '--out', str(self.output), *extra)

    def write_rows(self, rows):
        self.input.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    def output_rows(self):
        if not self.output.exists():
            return []
        return [json.loads(line) for line in self.output.read_text(encoding='utf-8').splitlines()]

    def make_file(self, name, data=b'%PDF-1.4 unit test bytes\n'):
        path = self.root / name
        path.write_bytes(data)
        return str(path)

    @staticmethod
    def question():
        return {'q': {'type': 'noul', 'instructions': 'Is it true?', 'criteria': {'true': 'yes', 'false': 'no'}}}

    def row(self, item_id, state, **extra):
        item = {'id': item_id, 'state': state, 'questions': self.question()}
        item.update(extra)
        return item

    def posts(self, path):
        return [c for c in self.mock.calls if c['method'] == 'POST' and c['path'] == path]

    # jev (and retired vela)

    def test_jev_judgment_goes_to_the_tool_path(self):
        self.write_rows([self.row('j1', 'normal')])
        result = self.batch('jev', '--model', 'm1', '-j', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        row, = self.output_rows()
        self.assertTrue(row['ok'])
        self.assertEqual(row['model'], 'mock-model')
        call, = self.posts('/tool/jev/systemone')
        self.assertEqual(call['auth'], 'Bearer ' + KEY)
        self.assertEqual(json.loads(call['body'])['model'], 'm1')

    def test_jev_forwards_object_state_span_and_ext_fields(self):
        obj_row = self.row('obj', {'context': 'a', 'answer': 'b'})
        span_row = self.row('span', 'normal')
        span_row['questions'] = {'s': {'type': 'span', 'criteria': {'city': 'city name'}}}
        roles_row = {
            'id': 'roles1',
            'roles': {'context': ['a'], 'answer': 'b'},
            'assets': [{'kind': 'video', 'url': 'x'}],
            'questions': {'v': {'type': 'verify'}},
        }
        self.write_rows([obj_row, span_row, roles_row])
        result = self.batch('jev', '--model', 'mobius-1', '-j', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(c['body']) for c in self.posts('/tool/jev/systemone')]
        self.assertEqual(len(calls), 3)
        by_id = {}
        for rec in self.output_rows():
            self.assertTrue(rec['ok'])
            by_id[rec['id']] = rec
        self.assertEqual(calls[0]['state'], {'context': 'a', 'answer': 'b'})
        self.assertEqual(calls[1]['questions'], {'s': {'type': 'span', 'criteria': {'city': 'city name'}}})
        self.assertNotIn('state', calls[2])
        self.assertEqual(calls[2]['roles'], {'context': ['a'], 'answer': 'b'})
        self.assertEqual(calls[2]['assets'], [{'kind': 'video', 'url': 'x'}])

    def test_jev_preserves_extra_response_fields_like_spans(self):
        from tools import systemone

        class FakeReply:
            status = 200
            attempts = 1
            error = None
            rate_limits = None
            raw = json.dumps({
                'model': 'vllm-sr/mobius-1',
                'answers': {'s': {'type': 'span', 'noul': 0.8}},
                'spans': {'s': [{'label': 'city', 'text': 'Beijing', 'start': 0, 'end': 7}]},
                'thresholds': {'s': 0.5},
                'usage': {'input_tokens': 10, 'output_tokens': 0},
            }).encode('utf-8')

        class FakeClient:
            def call(self, *args, **kwargs):
                return FakeReply()

        class FakeArgs:
            attempts = 1
            timeout = 10.0

        rec = systemone.run_judgment(FakeClient(), '/jev/systemone', {'id': 'r1', 'model': 'mobius-1', 'body': {}}, FakeArgs())
        self.assertTrue(rec['ok'])
        self.assertEqual(rec['spans'], {'s': [{'label': 'city', 'text': 'Beijing', 'start': 0, 'end': 7}]})
        self.assertEqual(rec['thresholds'], {'s': 0.5})

    def test_jev_refuses_missing_state_without_roles_or_assets(self):
        self.write_rows([{'id': 'bad', 'questions': self.question()}])
        result = self.batch('jev', '--model', 'm1')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.mock.calls, [])

    def test_jev_refuses_upstream_prefixed_model_before_any_call(self):
        self.write_rows([self.row('pre', 'normal', model='jev-vllm-dr/some-model')])
        result = self.batch('jev')
        self.assertEqual(result.returncode, 2)
        self.assertIn('upstream prefix', result.stderr)
        self.assertEqual(self.mock.calls, [])

    def test_vela_is_retired_with_migration_hint(self):
        self.write_rows([self.row('v1', 'normal')])
        result = self.batch('vela', '--model', 'd3-ultra')
        self.assertEqual(result.returncode, 2)
        self.assertIn('retired', result.stderr)
        self.assertIn('d3-ultra', result.stderr)
        self.assertEqual(self.mock.calls, [])

    def test_vela_retired_detected_after_api_flag(self):
        for argv in (('--api', 'tool', 'vela', '--list-models'), ('--api=tool', 'vela', '--health')):
            result = self.run_tool(*argv)
            self.assertEqual(result.returncode, 2, argv)
            self.assertIn('retired', result.stderr, argv)
            self.assertIn('d3-ultra', result.stderr, argv)
        self.assertEqual(self.mock.calls, [])

    def test_429_is_retried_after_retry_after(self):
        self.write_rows([self.row('r1', 'retry')])
        result = self.batch('jev', '--model', 'm1', '--attempts', '2', '-j', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        row, = self.output_rows()
        self.assertEqual(row['attempts'], 2)
        self.assertIn('429 responses 1', result.stderr)

    def test_model_warming_503_is_retried(self):
        self.write_rows([self.row('w1', 'warming')])
        result = self.batch('jev', '--model', 'm1', '--attempts', '2', '-j', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.output_rows()[0]['attempts'], 2)

    def test_504_is_not_replayed(self):
        self.write_rows([self.row('late', 'fail504')])
        result = self.batch('jev', '--model', 'm1', '--attempts', '4', '-j', '1')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.output_rows()[0]['attempts'], 1)
        self.assertEqual(len(self.posts('/tool/jev/systemone')), 1)

    def test_resume_skips_successful_ids(self):
        self.write_rows([self.row('once', 'normal')])
        first = self.batch('jev', '--model', 'm1')
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.batch('jev', '--model', 'm1')
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn('1 already done, 0 to run', second.stderr)
        self.assertEqual(len(self.posts('/tool/jev/systemone')), 1)
        self.assertEqual(len(self.output_rows()), 1)

    def test_stdin_input_and_dry_run_make_no_call(self):
        preview = self.run_tool('jev', '--in', '-', '--out', str(self.output), '--model', 'm1', '--dry-run',
                                stdin=json.dumps(self.row('d1', 'normal')) + '\n')
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn('"model": "m1"', preview.stdout)
        self.assertEqual(self.mock.calls, [])
        self.assertFalse(self.output.exists())

    def test_tool_option_on_wrong_tool_is_an_argument_error(self):
        result = self.run_tool('jev', '--file', 'x.pdf', '--out', str(self.output), '--in', str(self.input))
        self.assertEqual(result.returncode, 2)
        self.assertIn('unrecognized arguments', result.stderr)

    # read-only queries and secrets

    def test_list_schema_and_health_print_json(self):
        listed = self.run_tool('--list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn('"id": "jev"', listed.stdout)
        schema = self.run_tool('jev', '--schema')
        self.assertEqual(schema.returncode, 0, schema.stderr)
        self.assertIn('"tool": "jev"', schema.stdout)
        health = self.run_tool('jev', '--health')
        self.assertIn('"status": "ok"', health.stdout)
        self.assertNotIn(KEY, listed.stdout + schema.stdout + health.stdout)

    def test_list_models_error_body_is_redacted(self):
        result = self.run_tool('jev', '--list-models')
        self.assertEqual(result.returncode, 1)
        self.assertIn('[REDACTED]', result.stderr)
        self.assertNotIn(KEY, result.stdout + result.stderr)

    def test_error_text_written_to_output_is_redacted(self):
        self.write_rows([self.row('leak', 'leaky')])
        result = self.batch('jev', '--model', 'm1', '--attempts', '1')
        self.assertEqual(result.returncode, 1)
        text = self.output.read_text(encoding='utf-8')
        self.assertIn('[REDACTED]', text)
        self.assertNotIn(KEY, text + result.stdout + result.stderr)

    # mineru

    def test_mineru_routes_cpa_and_upstream_urls(self):
        from tools import mineru as M
        self.assertEqual(M._route('/tool/mineru/tasks/j/uploads/f'), ('/tool/mineru/tasks/j/uploads/f', True))
        self.assertEqual(M._route('http://127.0.0.1:8317/tool/mineru/tasks/j/uploads/f'),
                         ('/tool/mineru/tasks/j/uploads/f', True))
        self.assertEqual(M._route('http://127.0.0.1:18001/v1/tasks/j/uploads/f'), ('/mineru/tasks/j/uploads/f', False))
        self.assertIsNone(M._route('http://h/tool/mineru/../x'))

    def test_mineru_submit_upload_poll_and_download_zip(self):
        pdf = self.make_file('paper.pdf')
        self.write_rows([{'id': 'p1', 'file': pdf, 'tier': 'standard', 'output_formats': ['markdown', 'zip']}])
        outdir = self.root / 'results'
        result = self.batch('mineru', '--out-dir', str(outdir), '--poll-interval', '0.01')
        self.assertEqual(result.returncode, 0, result.stderr)
        row, = self.output_rows()
        self.assertTrue(row['ok'])
        self.assertEqual(row['task_status'], 'completed')
        self.assertTrue(row['task_id'])
        self.assertEqual(row['result_file'], str(outdir / 'p1.zip'))
        with zipfile.ZipFile(outdir / 'p1.zip') as z:
            self.assertEqual(z.read('markdown.md'), b'# parsed paper.pdf')
        submit, = self.posts('/tool/mineru/tasks')
        self.assertEqual(submit['query'], {})
        self.assertEqual(submit['ctype'], 'application/json')
        self.assertEqual(json.loads(submit['body']), {
            'files': [{'file_name': 'paper.pdf', 'bytes': len(Path(pdf).read_bytes())}], 'tier': 'standard'})
        upload, = [c for c in self.mock.calls if c['method'] == 'PUT']
        self.assertTrue(upload['path'].startswith('/tool/mineru/tasks/%s/uploads/' % row['task_id']))
        self.assertEqual(upload['ctype'], 'application/octet-stream')
        self.assertEqual(upload['body'], Path(pdf).read_bytes())
        # The answers name http://127.0.0.1:18001/v1/... URLs; only their paths are used, so these calls reach the mock.
        download, = [c for c in self.mock.calls if c['method'] == 'GET' and c['path'].endswith('/content')]
        self.assertTrue(download['path'].startswith('/tool/mineru/files/'))
        self.assertEqual(download['query'], {})
        self.assertTrue(all(c['auth'] == 'Bearer ' + KEY for c in self.mock.calls))

    def test_mineru_default_tier_and_zip_result_without_output_formats(self):
        png = self.make_file('doc.png', b'\x89PNG unit')
        self.write_rows([{'id': 'j2', 'file': png}])
        outdir = self.root / 'results'
        result = self.batch('mineru', '--out-dir', str(outdir), '--poll-interval', '0.01')
        self.assertEqual(result.returncode, 0, result.stderr)
        row, = self.output_rows()
        self.assertEqual(row['result_file'], str(outdir / 'j2.zip'))
        self.assertTrue((outdir / 'j2.zip').read_bytes().startswith(b'PK'))
        submit, = self.posts('/tool/mineru/tasks')
        body = json.loads(submit['body'])
        self.assertEqual(body['tier'], 'advanced')
        self.assertEqual(body['files'][0]['file_name'], 'doc.png')
        self.assertNotIn('output_formats', body)

    def test_mineru_upstream_output_formats_go_in_the_body_once_each(self):
        self.write_rows([{'id': 'fm', 'file': self.make_file('fmt.pdf'), 'output_formats': ['docx', 'markdown', 'docx']}])
        result = self.batch('mineru', '--out-dir', str(self.root / 'r'), '--poll-interval', '0.01')
        self.assertEqual(result.returncode, 0, result.stderr)
        submit, = self.posts('/tool/mineru/tasks')
        self.assertEqual(json.loads(submit['body'])['output_formats'], ['docx'])

    def test_mineru_unknown_output_format_is_refused_before_any_call(self):
        self.write_rows([{'id': 'bad', 'file': self.make_file('bad.pdf'), 'output_formats': ['json']}])
        result = self.batch('mineru', '--out-dir', str(self.root / 'r'))
        self.assertEqual(result.returncode, 2)
        self.assertIn('not known', result.stderr)
        self.assertEqual(self.mock.calls, [])

    def test_mineru_failed_task_is_recorded(self):
        self.write_rows([{'id': 'f1', 'file': self.make_file('fail.pdf')}])
        result = self.batch('mineru', '--out-dir', str(self.root / 'r'), '--poll-interval', '0.01')
        self.assertEqual(result.returncode, 1)
        row, = self.output_rows()
        self.assertFalse(row['ok'])
        self.assertEqual(row['task_status'], 'failed')
        self.assertIn('task failed', row['error'])

    def test_mineru_poll_past_timeout_is_recorded(self):
        self.write_rows([{'id': 'n1', 'file': self.make_file('never.pdf')}])
        result = self.batch('mineru', '--out-dir', str(self.root / 'r'), '--poll-interval', '0.02',
                            '--timeout', '0.2')
        self.assertEqual(result.returncode, 1)
        self.assertTrue(self.output_rows()[0]['error'].startswith('timeout'))

    def test_mineru_submit_429_is_retried(self):
        self.write_rows([{'id': 'rt', 'file': self.make_file('retry-once.pdf')}])
        result = self.batch('mineru', '--out-dir', str(self.root / 'r'), '--poll-interval', '0.01')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.posts('/tool/mineru/tasks')), 2)
        self.assertTrue(self.output_rows()[0]['ok'])

    def test_mineru_file_over_200_mib_is_refused_before_any_call(self):
        big = self.root / 'big.pdf'
        with open(big, 'wb') as f:
            f.truncate(201 << 20)
        self.write_rows([{'id': 'big', 'file': str(big)}])
        result = self.batch('mineru', '--out-dir', str(self.root / 'r'))
        self.assertEqual(result.returncode, 2)
        self.assertIn('200 MiB', result.stderr)
        self.assertEqual(self.mock.calls, [])

    def test_mineru_command_line_files_and_argument_checks(self):
        a = self.make_file('one.pdf')
        b = self.make_file('two.pdf')
        outdir = self.root / 'cli'
        missing_dir = self.run_tool('mineru', '--file', a, '--out', str(self.output))
        self.assertEqual(missing_dir.returncode, 2)
        self.assertIn('--out-dir', missing_dir.stderr)
        both = self.run_tool('mineru', '--in', str(self.input), '--file', a, '--out', str(self.output),
                            '--out-dir', str(outdir))
        self.assertEqual(both.returncode, 2)
        self.assertIn('not both', both.stderr)
        ok = self.run_tool('mineru', '--file', a, '--file', b, '--out', str(self.output),
                           '--out-dir', str(outdir), '--poll-interval', '0.01')
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(sorted(r['id'] for r in self.output_rows()), ['one.pdf', 'two.pdf'])
        self.assertTrue((outdir / 'one.pdf.zip').exists())

    def test_mineru_duplicate_command_line_names_are_refused(self):
        a = self.make_file('dup.pdf')
        sub = self.root / 'sub'
        sub.mkdir()
        b = str(sub / 'dup.pdf')
        Path(b).write_bytes(b'x')
        result = self.run_tool('mineru', '--file', a, '--file', b, '--out', str(self.output),
                               '--out-dir', str(self.root / 'o'))
        self.assertEqual(result.returncode, 2)
        self.assertIn('duplicate id', result.stderr)
        self.assertEqual(self.mock.calls, [])


    # oxr

    def test_oxr_multipart_fields_and_server_default_elements(self):
        pdf = self.make_file('report.pdf', b'%PDF-1.7 oxr bytes\n')
        outdir = self.root / 'oxr'
        result = self.run_tool('oxr', '--file', pdf, '--out', str(self.output), '--out-dir', str(outdir))
        self.assertEqual(result.returncode, 0, result.stderr)
        call, = self.posts('/tool/oxr/parse/sync')
        self.assertTrue(call['ctype'].startswith('multipart/form-data; boundary='))
        self.assertEqual(call['auth'], 'Bearer ' + KEY)
        self.assertNotIn(KEY.encode('utf-8'), call['body'])
        parts = parse_multipart(call['ctype'], call['body'])
        names = [p['name'] for p in parts]
        self.assertEqual(names, ['file', 'output_formats', 'output_formats', 'api_key'])
        self.assertEqual(parts[0]['filename'], 'report.pdf')
        self.assertEqual(parts[0]['value'], b'%PDF-1.7 oxr bytes\n')
        self.assertEqual([p['value'] for p in parts if p['name'] == 'output_formats'],
                         [b'markdown', b'json'])
        self.assertEqual(parts[-1]['value'], b'unused')
        self.assertNotIn('element_formats', names)
        row, = self.output_rows()
        self.assertTrue(row['ok'])
        self.assertEqual((row['status'], row['code'], row['pages'], row['processing_time_ms']),
                         (200, 0, 2, 1234))

    def test_oxr_element_formats_pass_through_and_row_override(self):
        a = self.make_file('cli.pdf')
        b = self.make_file('row.pdf')
        self.write_rows([{'id': 'inherit', 'file': a},
                         {'id': 'own', 'file': b, 'element_formats': {'image': 'none'}}])
        result = self.batch('oxr', '--element-formats', '{"table": "markdown"}', '-j', '1',
                            '--out-dir', str(self.root / 'o'))
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = {}
        for call in self.posts('/tool/oxr/parse/sync'):
            parts = parse_multipart(call['ctype'], call['body'])
            name = next(p['filename'] for p in parts if p['name'] == 'file')
            fields = [p for p in parts if p['name'] == 'element_formats']
            sent[name] = json.loads(fields[0]['value']) if fields else None
        self.assertEqual(sent, {'cli.pdf': {'table': 'markdown'}, 'row.pdf': {'image': 'none'}})

    def test_oxr_code_1133_is_recorded_as_failure(self):
        self.write_rows([{'id': 'bad1', 'file': self.make_file('bad.pdf')}])
        outdir = self.root / 'o'
        result = self.batch('oxr', '--out-dir', str(outdir))
        self.assertEqual(result.returncode, 1)
        row, = self.output_rows()
        self.assertFalse(row['ok'])
        self.assertEqual((row['status'], row['code']), (200, 1133))
        self.assertIn('unsupported', row['message'])
        self.assertIn('code 1133', row['error'])
        self.assertFalse((outdir / 'bad1.md').exists())

    def test_oxr_503_model_warming_is_retried(self):
        self.write_rows([{'id': 'w1', 'file': self.make_file('warm.pdf')}])
        result = self.batch('oxr', '--out-dir', str(self.root / 'o'), '--attempts', '2')
        self.assertEqual(result.returncode, 0, result.stderr)
        row, = self.output_rows()
        self.assertTrue(row['ok'])
        self.assertEqual(row['attempts'], 2)
        self.assertEqual(len(self.posts('/tool/oxr/parse/sync')), 2)

    def test_oxr_writes_md_and_json_by_requested_formats(self):
        self.write_rows([{'id': 'doc', 'file': self.make_file('doc.pdf')},
                         {'id': 'jonly', 'file': self.make_file('jonly.pdf'), 'output_formats': ['json']}])
        outdir = self.root / 'o'
        result = self.batch('oxr', '--out-dir', str(outdir), '-j', '1')
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = {r['id']: r for r in self.output_rows()}
        self.assertEqual(rows['doc']['markdown_file'], str(outdir / 'doc.md'))
        self.assertEqual((outdir / 'doc.md').read_text(encoding='utf-8'), '# parsed doc.pdf')
        saved = json.loads((outdir / 'doc.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['code'], 0)
        self.assertEqual(saved['data']['result']['outputs']['markdown'], '# parsed doc.pdf')
        self.assertEqual(rows['doc']['json_file'], str(outdir / 'doc.json'))
        self.assertTrue((outdir / 'jonly.json').exists())
        self.assertFalse((outdir / 'jonly.md').exists())
        self.assertIsNone(rows['jonly']['markdown_file'])

    def test_oxr_refusals_happen_before_any_call(self):
        pdf = self.make_file('r.pdf')
        no_dir = self.run_tool('oxr', '--file', pdf, '--out', str(self.output))
        self.assertEqual(no_dir.returncode, 2)
        self.assertIn('--out-dir', no_dir.stderr)
        bad_json = self.run_tool('oxr', '--file', pdf, '--out', str(self.output),
                                 '--out-dir', str(self.root / 'o'), '--element-formats', '{not json')
        self.assertEqual(bad_json.returncode, 2)
        self.assertIn('--element-formats', bad_json.stderr)
        self.write_rows([{'id': 'zip1', 'file': pdf, 'output_formats': ['zip']}])
        bad_format = self.batch('oxr', '--out-dir', str(self.root / 'o'))
        self.assertEqual(bad_format.returncode, 2)
        self.assertIn('output_formats', bad_format.stderr)
        big = self.root / 'big.pdf'
        with open(big, 'wb') as f:
            f.truncate(201 << 20)
        self.write_rows([{'id': 'big', 'file': str(big)}])
        too_big = self.batch('oxr', '--out-dir', str(self.root / 'o'))
        self.assertEqual(too_big.returncode, 2)
        self.assertIn('200 MiB', too_big.stderr)
        self.assertEqual(self.mock.calls, [])
        self.assertFalse(self.output.exists())


class ToolCallGeminiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='gemini-tool-test-')
        self.root = Path(self.tmp.name)
        self.local = self.root / 'local'
        self.local.mkdir()
        self.server, self.thread, self.mock = start_mock()
        self.origin = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.key_file = self.root / 'cred.txt'
        self.key_file.write_text(KEY + '\n', encoding='utf-8')
        (self.local / 'api-routes.tsv').write_text(
            'api_id\tbase_url\twire_protocol\tcredential_ref\tmodels_path\tauth_scheme\tstate\tnotes\n'
            'tool\t%s/tool\tcpa-tool\tfile:%s\t/\tbearer\tavailable\tmock\n' % (self.origin, self.key_file),
            encoding='utf-8',
        )
        self.stub_log = self.root / 'stub_calls.jsonl'
        self.stub_bin = self.root / 'cpa-gemini'
        self.stub_bin.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'prompt = sys.stdin.read()\n'
            'args = sys.argv[1:]\n'
            'tok_idx = args.index("--token-env")\n'
            'tok_var = args[tok_idx + 1]\n'
            'tok_val = os.environ.get(tok_var, "")\n'
            'log = os.environ["STUB_LOG"]\n'
            'with open(log, "a", encoding="utf-8") as f:\n'
            '    f.write(json.dumps({"argv": args, "prompt": prompt, "token_env": tok_var, "has_token": bool(tok_val)}) + "\\n")\n'
            'if "CONFIRM" in prompt:\n'
            '    print(json.dumps({"session_id": "s-conf", "request_id": "r-conf", "status": "confirmation_required", "reply": None, "confirmation": {"prompt": "Proceed?"}, "error": {"code": "confirmation_required", "detail": "Proceed?"}}))\n'
            '    sys.exit(2)\n'
            'if "LEAK" in prompt:\n'
            '    sys.stderr.write("boom token=" + tok_val + "\\n")\n'
            '    sys.exit(1)\n'
            'print(json.dumps({"session_id": "s-1", "request_id": "r-1", "status": "complete", "reply": "echo:" + prompt.strip(), "external_url": "https://gemini.google.com/app/abc"}))\n',
            encoding='utf-8',
        )
        self.stub_bin.chmod(self.stub_bin.stat().st_mode | stat.S_IXUSR)
        self.env = dict(os.environ)
        self.env['AGENTS_LOCAL_ROOT'] = str(self.local)
        self.env['STUB_LOG'] = str(self.stub_log)
        for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
            self.env.pop(k, None)
        self.out = self.root / 'out.jsonl'
        self.inp = self.root / 'in.jsonl'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def run_tool(self, *args, stdin=None, env=None):
        return subprocess.run(
            [sys.executable, '-B', str(SCRIPT), *args],
            env=env or self.env,
            text=True,
            capture_output=True,
            input=stdin,
            timeout=30,
        )

    def test_health_list_models_and_schema(self):
        health = self.run_tool('gemini', '--health')
        self.assertEqual(health.returncode, 0, health.stderr)
        self.assertEqual(json.loads(health.stdout)['status'], 'ok')
        self.assertIn('/tool/gemini/healthz', [c['path'] for c in self.mock.calls])

        jev_health = self.run_tool('jev', '--health')
        self.assertEqual(jev_health.returncode, 0, jev_health.stderr)
        self.assertIn('/tool/jev/health', [c['path'] for c in self.mock.calls])

        models = self.run_tool('gemini', '--list-models')
        self.assertEqual(models.returncode, 0, models.stderr)
        self.assertIn('gemini4-carbon', models.stdout)

        schema = self.run_tool('gemini', '--schema')
        self.assertEqual(schema.returncode, 0, schema.stderr)
        self.assertEqual(json.loads(schema.stdout)['tool'], 'gemini')

    def test_single_shot_prompt_and_stdin_delegates_without_token_in_argv(self):
        attach_file = self.root / 'note.txt'
        attach_file.write_text('hello', encoding='utf-8')

        res = self.run_tool(
            'gemini',
            '--cpa-gemini-bin', str(self.stub_bin),
            '--prompt', 'hi carbon',
            '--model', 'gemini4-carbon',
            '--effort', 'high',
            '--attach', str(attach_file),
            '--out', str(self.out),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        rows = [json.loads(line) for line in self.out.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['ok'])
        self.assertEqual(rows[0]['reply'], 'echo:hi carbon')
        self.assertEqual(rows[0]['tool_status'], 'complete')
        self.assertEqual(rows[0]['session_id'], 's-1')

        stub_call = json.loads(self.stub_log.read_text(encoding='utf-8').splitlines()[0])
        self.assertTrue(stub_call['has_token'])
        self.assertEqual(stub_call['prompt'], 'hi carbon')
        self.assertNotIn(KEY, ' '.join(stub_call['argv']))
        self.assertIn('%s/tool/gemini' % self.origin, stub_call['argv'])
        self.assertIn('--attach', stub_call['argv'])

        out2 = self.root / 'out2.jsonl'
        res2 = self.run_tool(
            'gemini',
            '--cpa-gemini-bin', str(self.stub_bin),
            '--prompt', '-',
            '--out', str(out2),
            stdin='from stdin\n',
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(json.loads(out2.read_text(encoding='utf-8').strip())['reply'], 'echo:from stdin')

    def test_jsonl_batch_confirmation_required_and_redaction(self):
        self.inp.write_text(
            '\n'.join([
                json.dumps({'id': 'ok1', 'prompt': 'normal', 'model': 'gemini4-carbon'}),
                json.dumps({'id': 'conf1', 'prompt': 'CONFIRM me'}),
                json.dumps({'id': 'leak1', 'prompt': 'LEAK'}),
            ]) + '\n',
            encoding='utf-8',
        )
        res = self.run_tool(
            'gemini',
            '--cpa-gemini-bin', str(self.stub_bin),
            '--in', str(self.inp),
            '--out', str(self.out),
        )
        self.assertEqual(res.returncode, 1)
        rows = {json.loads(l)['id']: json.loads(l) for l in self.out.read_text(encoding='utf-8').splitlines()}
        self.assertTrue(rows['ok1']['ok'])
        self.assertFalse(rows['conf1']['ok'])
        self.assertEqual(rows['conf1']['status'], 2)
        self.assertEqual(rows['conf1']['tool_status'], 'confirmation_required')
        self.assertEqual(rows['conf1']['confirmation'], {'prompt': 'Proceed?'})
        self.assertFalse(rows['leak1']['ok'])
        self.assertIn('[REDACTED]', rows['leak1']['error'])
        self.assertNotIn(KEY, self.out.read_text(encoding='utf-8') + res.stderr)

    def test_missing_binary_and_conflicting_prompt_in_exit_2(self):
        clean_env = dict(self.env)
        clean_env['PATH'] = str(self.root / 'empty_bin')
        clean_env.pop('CPA_GEMINI_BIN', None)
        res = self.run_tool('gemini', '--prompt', 'hi', '--out', str(self.out), env=clean_env)
        self.assertEqual(res.returncode, 2)
        self.assertIn('cpa-gemini binary not found', res.stderr)

        self.inp.write_text('{"id": "1", "prompt": "a"}\n', encoding='utf-8')
        res_both = self.run_tool(
            'gemini',
            '--cpa-gemini-bin', str(self.stub_bin),
            '--prompt', 'hi',
            '--in', str(self.inp),
            '--out', str(self.out),
        )
        self.assertEqual(res_both.returncode, 2)
        self.assertIn('not both', res_both.stderr)


class GatewayCredentialMessageTests(unittest.TestCase):
    def test_tool_call_missing_gateway_creds_vs_custom_cred(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('tool_call_cred_test', SCRIPT)
        tc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tc)
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / 'missing.env')
            empty = Path(tmp) / 'empty.env'
            empty.write_text('OTHER_KEY=val\nOPENAI_LOCAL_8317_TOKEN="  "\n', encoding='utf-8')
            old_gw = os.environ.pop('OPENAI_LOCAL_8317_TOKEN', None)
            old_custom = os.environ.pop('CUSTOM_TEST_KEY', None)
            try:
                # Unreadable file for gateway token
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    with self.assertRaises(SystemExit) as cm:
                        tc.read_credential('OPENAI_LOCAL_8317_TOKEN', missing)
                self.assertEqual(cm.exception.code, 2)
                self.assertIn('这台机器没有网关凭据，模型和 jev 都调不了，请告诉用户。', buf.getvalue())
                self.assertIn(missing, buf.getvalue())

                # Present file without non-empty gateway token
                buf2 = io.StringIO()
                with contextlib.redirect_stderr(buf2):
                    with self.assertRaises(SystemExit) as cm2:
                        tc.read_credential('env:OPENAI_LOCAL_8317_TOKEN', str(empty))
                self.assertEqual(cm2.exception.code, 2)
                self.assertIn('这台机器没有网关凭据，模型和 jev 都调不了，请告诉用户。', buf2.getvalue())

                # Custom non-gateway key keeps normal error messages
                buf3 = io.StringIO()
                with contextlib.redirect_stderr(buf3):
                    with self.assertRaises(SystemExit) as cm3:
                        tc.read_credential('CUSTOM_TEST_KEY', missing)
                self.assertEqual(cm3.exception.code, 2)
                self.assertIn('credentials file is not readable', buf3.getvalue())
                self.assertNotIn('这台机器没有网关凭据', buf3.getvalue())

                buf4 = io.StringIO()
                with contextlib.redirect_stderr(buf4):
                    with self.assertRaises(SystemExit) as cm4:
                        tc.read_credential('CUSTOM_TEST_KEY', str(empty))
                self.assertEqual(cm4.exception.code, 2)
                self.assertIn('credential is not defined for the selected route', buf4.getvalue())
                self.assertNotIn('这台机器没有网关凭据', buf4.getvalue())
            finally:
                if old_gw is not None:
                    os.environ['OPENAI_LOCAL_8317_TOKEN'] = old_gw
                if old_custom is not None:
                    os.environ['CUSTOM_TEST_KEY'] = old_custom


if __name__ == '__main__':
    unittest.main(verbosity=2)
