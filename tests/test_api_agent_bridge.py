"""Tests for the OpenAI-compatible API build engine."""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
# Subfolders so flat imports like ``import api_agent_bridge`` still resolve after the
# scripts/ reorganization (modules now live under scripts/<folder>/).
for _sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    _sub_dir = SCRIPTS_DIR / _sub
    if _sub_dir.is_dir() and str(_sub_dir) not in sys.path:
        sys.path.insert(0, str(_sub_dir))

import api_agent_bridge  # noqa: E402


FAKE_MCP_SERVER = r'''
import json
import sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except Exception:
        continue
    if 'id' not in msg:
        continue
    method = msg.get('method')
    rid = msg['id']
    if method == 'initialize':
        result = {
            'protocolVersion': '2024-11-05',
            'capabilities': {},
            'serverInfo': {
                'name': 'fake-solidcraft',
                'version': '1.0',
                'kernel': 'solidcraft',
                'capabilities': {
                    'manifest_version': 1,
                    'fingerprint': '0123456789abcdef',
                    'command_count': 18,
                    'tiers': ['cheap'],
                    'commands': ['batch', 'measure'],
                },
            },
        }
    elif method == 'tools/list':
        result = {'tools': [
            {'name': 'batch', 'description': 'Run CAD commands', 'inputSchema': {'type': 'object', 'properties': {'commands': {'type': 'array'}}}},
            {'name': 'measure', 'description': 'Measure', 'inputSchema': {'type': 'object', 'properties': {}}},
            {'name': 'save', 'description': 'Save', 'inputSchema': {'type': 'object', 'properties': {'path': {'type': 'string'}}}},
            {'name': 'export', 'description': 'Export', 'inputSchema': {'type': 'object', 'properties': {'path': {'type': 'string'}}}},
            {'name': 'new_design', 'description': 'New design', 'inputSchema': {'type': 'object', 'properties': {}}},
            {'name': 'open', 'description': 'Open', 'inputSchema': {'type': 'object', 'properties': {'path': {'type': 'string'}}}},
        ]}
    elif method == 'tools/call':
        name = msg['params']['name']
        args = msg['params'].get('arguments') or {}
        if name == 'measure':
            text = json.dumps({'total': {'volume_mm3': 1000.0}, 'bodies': [{'closed': True}]})
        elif name in ('save', 'export'):
            path = args.get('path')
            if path:
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write('fake cad data')
            text = json.dumps({'ok': True, 'path': path})
        elif name == 'batch':
            text = json.dumps({'ok': True, 'bodies': [{'volume_mm3': 1000.0}]})
        else:
            text = json.dumps({'ok': True})
        result = {'content': [{'type': 'text', 'text': text}]}
    else:
        result = {}
    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': result}) + '\n')
    sys.stdout.flush()
'''


class FakeChatHandler(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length > 0 else b'{}'
        try:
            body = json.loads(raw.decode('utf-8'))
        except Exception:
            body = {}
        FakeChatHandler.calls.append(body)
        if len(FakeChatHandler.calls) == 1:
            message = {
                'role': 'assistant',
                'content': None,
                'tool_calls': [{
                    'id': 'call_1',
                    'type': 'function',
                    'function': {'name': 'batch', 'arguments': json.dumps({'commands': [{'command': 'solid.box'}]})},
                }],
            }
            finish = 'tool_calls'
        else:
            message = {'role': 'assistant', 'content': 'Built the part.'}
            finish = 'stop'
        payload = {
            'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120},
        }
        data = json.dumps(payload).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class ApiConfigTests(unittest.TestCase):
    def test_reads_openai_compatible_environment(self):
        env = {
            'API_BASE_URL': 'https://openrouter.ai/api/v1',
            'API_KEY': 'secret-key',
            'API_MODEL': 'vendor/model',
            'API_CHAT_PATH': 'chat/completions',
            'API_KEY_HEADER': 'x-api-key',
            'API_INCLUDE_IMAGES': '0',
            'API_MAX_STEPS': '12',
        }
        with mock.patch.dict(os.environ, env, clear=True):
            cfg = api_agent_bridge.get_api_config()
            self.assertEqual(cfg['base_url'], 'https://openrouter.ai/api/v1')
            self.assertEqual(cfg['api_key'], 'secret-key')
            self.assertEqual(cfg['model'], 'vendor/model')
            self.assertEqual(cfg['chat_path'], '/chat/completions')
            self.assertEqual(cfg['key_header'], 'x-api-key')
            self.assertFalse(cfg['include_images'])
            self.assertEqual(cfg['max_steps'], 12)
            self.assertEqual(api_agent_bridge._chat_url(cfg), 'https://openrouter.ai/api/v1/chat/completions')
            self.assertEqual(api_agent_bridge._models_url(cfg), 'https://openrouter.ai/api/v1/models')

    def test_status_never_exposes_the_key(self):
        env = {'API_KEY': 'secret-key', 'API_BASE_URL': 'https://example.test/v1'}
        with mock.patch.dict(os.environ, env, clear=True):
            status = api_agent_bridge.get_api_status()
            self.assertTrue(status['configured'])
            self.assertNotIn('secret-key', json.dumps(status))

    def test_tool_definitions_filter_lifecycle_tools(self):
        tools = [
            {'name': 'batch', 'description': 'batch', 'inputSchema': {'type': 'object'}},
            {'name': 'solid.box', 'description': 'box', 'inputSchema': {'type': 'object'}},
            {'name': 'save', 'description': 'save', 'inputSchema': {'type': 'object'}},
            {'name': 'new_design', 'description': 'new', 'inputSchema': {'type': 'object'}},
        ]
        definitions, mapping = api_agent_bridge._tool_definitions(tools)
        names = [item['function']['name'] for item in definitions]
        self.assertIn('batch', names)
        self.assertIn('solid__box', names)
        self.assertNotIn('save', names)
        self.assertNotIn('new_design', names)
        self.assertEqual(mapping['solid__box'], 'solid.box')

    def test_sanitize_messages_strips_images(self):
        messages = [{
            'role': 'user',
            'content': [
                {'type': 'text', 'text': 'drawing'},
                {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}},
            ],
        }]
        cleaned = api_agent_bridge._sanitize_messages(messages)
        self.assertNotIn('image_url', json.dumps(cleaned))
        self.assertIn('drawing', json.dumps(cleaned))


    def test_system_prompt_switches_kernel_docs(self):
        solidcraft = api_agent_bridge._system_prompt({'include_reference': True}, 'solidcraft')
        self.assertIn('SOLIDCRAFT MODELING SKILL', solidcraft)
        self.assertIn('SolidCraft through the provided MCP tools', solidcraft)
        self.assertIn('`.sc`', solidcraft)

        solidworks = api_agent_bridge._system_prompt({'include_reference': True}, 'solidworks')
        self.assertIn('SOLIDWORKS MODELING SKILL', solidworks)
        self.assertIn('SolidWorks 2026 through the provided MCP tools', solidworks)
        self.assertIn('`.sldprt`', solidworks)
        self.assertNotIn('SolidCraft through the provided MCP tools', solidworks)
        self.assertNotIn('`screenshot`', solidworks)


    def test_mcp_manifest_reads_solidworks_server_info(self):
        init = {
            'protocolVersion': '2024-11-05',
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {
                'name': 'solidworks-mcp',
                'version': '0.1.0',
                'kernel': 'solidworks',
                'solidworks_version': '2026',
                'capabilities': {
                    'manifest_version': 1,
                    'fingerprint': 'abcdef0123456789',
                    'command_count': 18,
                    'tiers': ['cheap'],
                    'commands': ['solid.extrude', 'sketch.solve'],
                },
            },
        }
        manifest = api_agent_bridge._mcp_manifest(init)
        self.assertEqual(manifest['kernel'], 'solidworks')
        self.assertEqual(manifest['adapter_version'], '0.1.0')
        self.assertEqual(manifest['solidworks_version'], '2026')
        self.assertEqual(manifest['fingerprint'], 'abcdef0123456789')
        self.assertEqual(manifest['command_count'], 18)
        self.assertNotIn('name', manifest)

        self.assertEqual(api_agent_bridge._mcp_manifest(None), {})
        self.assertEqual(api_agent_bridge._mcp_manifest({'serverInfo': {}}), {})

    def test_solidworks_measure_shape_feeds_metrics(self):
        text = json.dumps({
            'kernel': 'solidworks',
            'total': {'volume_mm3': 24000.0, 'body_count': 1},
            'bodies': [{'name': 'Plate', 'type': 'solid', 'closed': True, 'volume_mm3': 24000.0}],
            'closed': True,
        })
        metrics = api_agent_bridge._scan_measure_metrics(text)
        self.assertIsNotNone(metrics)
        self.assertAlmostEqual(metrics['volume_mm3'], 24000.0)
        self.assertEqual(metrics['body_count'], 1)
        self.assertTrue(metrics['closed'])

        batch = json.dumps({'ok': True, 'count': 8, 'bodies': [{'volume_mm3': 24000.0}]})
        batch_metrics = api_agent_bridge._batch_metrics(batch)
        self.assertAlmostEqual(batch_metrics['volume_mm3'], 24000.0)


class ApiBuildTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.mcp_script = self.root / 'fake_mcp.py'
        self.mcp_script.write_text(FAKE_MCP_SERVER, encoding='utf-8')
        FakeChatHandler.calls = []
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), FakeChatHandler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _env(self):
        return {
            'API_BASE_URL': self.base_url,
            'API_KEY': 'test-key',
            'API_MODEL': 'fake-model',
            'API_INCLUDE_IMAGES': '0',
            'API_INCLUDE_REFERENCE': '0',
            'API_MAX_STEPS': '5',
            'API_REQUEST_TIMEOUT_S': '30',
            'API_BUILD_TIMEOUT_S': '60',
            'API_IDLE_TIMEOUT_S': '30',
            'API_PARTIAL_SAVE': '0',
        }

    def _build(self, cancel_event=None, on_event=None, backend=''):
        return api_agent_bridge.build_with_api(
            prompt='Make a 100 mm cube',
            sc_path=self.root / 'part.sc',
            step_path=self.root / 'part.step',
            solidcraft_args=[sys.executable, str(self.mcp_script)],
            workspace_dir=self.root,
            job_dir=self.root / 'job',
            on_event=on_event,
            api_model='fake-model',
            cancel_event=cancel_event,
            backend=backend,
        )

    def test_build_executes_tools_saves_and_validates(self):
        events = []
        with mock.patch.dict(os.environ, self._env(), clear=False), \
                mock.patch.object(api_agent_bridge, 'drawing_evidence', None), \
                mock.patch.object(api_agent_bridge, '_prepare_multi_drawing_context', None):
            result = self._build(on_event=lambda kind, data: events.append((kind, data)))

        self.assertTrue(result['ok'], result)
        self.assertEqual(result['body_count'], 1)
        self.assertEqual(result['volume_mm3'], 1000.0)
        self.assertTrue((self.root / 'part.sc').is_file())
        self.assertTrue((self.root / 'part.step').is_file())
        self.assertTrue((self.root / 'job' / 'validation.json').is_file())
        self.assertTrue((self.root / 'job' / 'checkpoint.json').is_file())

        tool_messages = [m for m in FakeChatHandler.calls[1]['messages'] if m.get('role') == 'tool']
        self.assertTrue(tool_messages)
        self.assertEqual(tool_messages[0]['name'], 'batch')

        kinds = [kind for kind, _ in events]
        self.assertIn('stage', kinds)
        self.assertIn('metrics', kinds)
        self.assertIn('usage', kinds)
        self.assertIn('validation', kinds)

        checkpoint_text = (self.root / 'job' / 'checkpoint.json').read_text(encoding='utf-8')
        self.assertNotIn('test-key', checkpoint_text)

    def test_solidworks_backend_writes_sldprt_and_records_kernel(self):
        with mock.patch.dict(os.environ, self._env(), clear=False), \
                mock.patch.object(api_agent_bridge, 'drawing_evidence', None), \
                mock.patch.object(api_agent_bridge, '_prepare_multi_drawing_context', None):
            result = self._build(backend='solidworks')

        self.assertTrue(result['ok'], result)
        self.assertTrue((self.root / 'part.sldprt').is_file())
        self.assertFalse((self.root / 'part.sc').is_file())
        checkpoint = json.loads((self.root / 'job' / 'checkpoint.json').read_text(encoding='utf-8'))
        self.assertEqual(checkpoint['backend'], 'solidworks')
        self.assertTrue(str(checkpoint['sc_path']).endswith('.sldprt'))
        self.assertEqual(checkpoint['capabilities']['fingerprint'], '0123456789abcdef')
        self.assertEqual(checkpoint['capabilities']['command_count'], 18)

    def test_cancel_returns_stopped_checkpoint(self):
        cancel_event = threading.Event()
        cancel_event.set()
        with mock.patch.dict(os.environ, self._env(), clear=False), \
                mock.patch.object(api_agent_bridge, 'drawing_evidence', None), \
                mock.patch.object(api_agent_bridge, '_prepare_multi_drawing_context', None):
            result = self._build(cancel_event=cancel_event)

        self.assertTrue(result.get('cancelled'))
        self.assertTrue(result.get('resumable'))
        checkpoint = json.loads((self.root / 'job' / 'checkpoint.json').read_text(encoding='utf-8'))
        self.assertEqual(checkpoint['status'], 'stopped')
        self.assertEqual(checkpoint['engine'], 'api')


if __name__ == '__main__':
    unittest.main()
