"""Tests for /api/v1/agent/* gateway, security hardening, and Phase 3 bug fixes."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = REPO_ROOT / 'frontend'
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

import server  # noqa: E402
from studio import agent_api, agent_jobs, build_runner, preview  # noqa: E402


def _make_pdf_bytes(pages: int = 1, text: str = 'OVERALL 100 x 50 x 10 mm\n4X Ø6.0 mm') -> bytes:
    import fitz

    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page(width=420, height=300)
        page.insert_text((36, 60), f'Page {i + 1}\n{text}')
    data = doc.tobytes()
    doc.close()
    return data


def _multipart_body(fields: dict[str, str], files: list[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    boundary = '----CadStudioTestBoundary987654'
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f'--{boundary}\r\n'.encode('utf-8'))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode('utf-8'))
        chunks.append(v.encode('utf-8') + b'\r\n')
    for field_name, filename, content in files:
        chunks.append(f'--{boundary}\r\n'.encode('utf-8'))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f'Content-Type: application/octet-stream\r\n\r\n'.encode('utf-8')
        )
        chunks.append(content + b'\r\n')
    chunks.append(f'--{boundary}--\r\n'.encode('utf-8'))
    return b''.join(chunks), f'multipart/form-data; boundary={boundary}'


def _http_call(url: str, *, method: str = 'GET', data: bytes | None = None, headers: dict[str, str] | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


class AgentApiGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.jobs_dir = self.tmp_root / 'jobs'
        self.uploads_dir = self.tmp_root / 'uploads'
        self.output_dir = self.tmp_root / 'output'
        self.jobs_dir.mkdir()
        self.uploads_dir.mkdir()
        self.output_dir.mkdir()

        self._orig_env = dict(os.environ)
        os.environ['AGENT_API_MODE'] = 'local'
        os.environ['AGENT_API_ENABLED'] = '1'
        os.environ['AGENT_API_TOKENS'] = json.dumps({'tenant_a': 'tok_alpha_1234', 'tenant_b': 'tok_beta_5678'})
        os.environ.pop('AGENT_API_TOKEN', None)
        os.environ['AGENT_API_ALLOWED_ORIGINS'] = 'https://allowed.example'
        os.environ['AGENT_API_RATE_LIMIT_RPM'] = '120'
        os.environ.pop('AGENT_API_LOCAL_NO_AUTH', None)
        agent_api._RATE_BUCKETS.clear()

        self._patches = [
            mock.patch.object(server.sessions, '_jobs_dir', return_value=self.jobs_dir),
            mock.patch.object(server.sessions, '_uploads_dir', return_value=self.uploads_dir),
            mock.patch.object(server.sessions, '_output_dir', return_value=self.output_dir),
        ]
        for p in self._patches:
            p.start()

        self.gateway = agent_api.ThreadedGatewayServer(('127.0.0.1', 0), agent_api.AgentGatewayHandler)
        self.gw_port = self.gateway.server_address[1]
        self.gw_base = f'http://127.0.0.1:{self.gw_port}'
        self.gw_thread = threading.Thread(target=self.gateway.serve_forever, daemon=True)
        self.gw_thread.start()

    def tearDown(self) -> None:
        agent_api._RUNNER_OVERRIDE = None
        self.gateway.shutdown()
        self.gateway.server_close()
        for p in reversed(self._patches):
            p.stop()
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def _auth(self, token: str = 'tok_alpha_1234', extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {'Authorization': f'Bearer {token}'}
        if extra:
            hdrs.update(extra)
        return hdrs

    def _wait_status(self, job_id: str, targets: set[str], token: str = 'tok_alpha_1234') -> dict:
        deadline = time.time() + 6.0
        last = {}
        while time.time() < deadline:
            st, _, raw = _http_call(f'{self.gw_base}/api/v1/agent/jobs/{job_id}', headers=self._auth(token))
            self.assertEqual(st, 200)
            last = json.loads(raw.decode('utf-8'))
            if last.get('status') in targets:
                return last
            time.sleep(0.05)
        self.fail(f'Job {job_id} did not reach {targets}; last={last}')

    def test_auth_cors_rate_limit_and_gateway_isolation(self) -> None:
        # Missing & bad tokens -> 401
        st, hdrs, raw = _http_call(f'{self.gw_base}/api/v1/agent/health')
        self.assertEqual(st, 401)
        self.assertEqual(json.loads(raw)['error']['code'], 'AUTH_REQUIRED')
        self.assertEqual(hdrs.get('X-Content-Type-Options'), 'nosniff')

        st, _, _ = _http_call(f'{self.gw_base}/api/v1/agent/health', headers=self._auth('wrong_token'))
        self.assertEqual(st, 401)

        # Strict CORS allowlist (never wildcard)
        st, hdrs, _ = _http_call(
            f'{self.gw_base}/api/v1/agent/health',
            method='OPTIONS',
            headers={'Origin': 'https://evil.example'},
        )
        self.assertEqual(st, 403)
        self.assertNotIn('Access-Control-Allow-Origin', hdrs)

        st, hdrs, _ = _http_call(
            f'{self.gw_base}/api/v1/agent/health',
            method='OPTIONS',
            headers={'Origin': 'https://allowed.example'},
        )
        self.assertEqual(st, 204)
        self.assertEqual(hdrs.get('Access-Control-Allow-Origin'), 'https://allowed.example')

        # Valid health check
        st, _, raw = _http_call(f'{self.gw_base}/api/v1/agent/health', headers=self._auth())
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertEqual(body['api_version'], 'v1')
        self.assertIn('solidcraft', body['kernels'])
        self.assertIn('solidworks', body['kernels'])

        # Dangerous UI routes / source files are NOT mounted on standalone gateway
        for blocked in ('/api/execute_raw', '/api/test_opencode', '/api/open_folder', '/server.py', '/studio/config.py', '/.env', '/'):
            st, _, _ = _http_call(f'{self.gw_base}{blocked}', method='GET', headers=self._auth())
            self.assertEqual(st, 404, f'Expected 404 on gateway for {blocked}')

        # Rate limiting
        os.environ['AGENT_API_RATE_LIMIT_RPM'] = '2'
        agent_api._RATE_BUCKETS.clear()
        s1, _, _ = _http_call(f'{self.gw_base}/api/v1/agent/health', headers=self._auth())
        s2, _, _ = _http_call(f'{self.gw_base}/api/v1/agent/health', headers=self._auth())
        s3, _, raw3 = _http_call(f'{self.gw_base}/api/v1/agent/health', headers=self._auth())
        self.assertEqual((s1, s2, s3), (200, 200, 429))
        self.assertEqual(json.loads(raw3)['error']['code'], 'RATE_LIMITED')

    def test_upload_validation_and_analyze(self) -> None:
        # Disallowed extensions (.svg, .py)
        for bad_name, content in (('evil.svg', b'<svg></svg>'), ('run.py', b'print(1)')):
            payload = json.dumps({'files': [{'name': bad_name, 'data_base64': base64.b64encode(content).decode()}]}).encode()
            st, _, raw = _http_call(
                f'{self.gw_base}/api/v1/agent/analyze',
                method='POST',
                data=payload,
                headers=self._auth(extra={'Content-Type': 'application/json'}),
            )
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(raw)['error']['code'], 'INVALID_FILE_TYPE')

        # Fake PDF magic bytes
        payload = json.dumps({'files': [{'name': 'fake.pdf', 'data_base64': base64.b64encode(b'NOT A PDF').decode()}]}).encode()
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/analyze',
            method='POST',
            data=payload,
            headers=self._auth(extra={'Content-Type': 'application/json'}),
        )
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'INVALID_FILE_TYPE')

        # PDF > 12 pages rejected
        big_pdf = _make_pdf_bytes(pages=13)
        body, ctype = _multipart_body({}, [('file', 'too_many.pdf', big_pdf)])
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/analyze',
            method='POST',
            data=body,
            headers=self._auth(extra={'Content-Type': ctype}),
        )
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'PDF_PAGE_LIMIT')

        # Valid multipart 1-page PDF analyze
        pdf_bytes = _make_pdf_bytes(pages=1, text='UNITS: MM\nWIDTH 80 mm\nHEIGHT 40 mm\nTHICKNESS 10 mm')
        body, ctype = _multipart_body({}, [('file', 'plate.pdf', pdf_bytes)])
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/analyze',
            method='POST',
            data=body,
            headers=self._auth(extra={'Content-Type': ctype}),
        )
        self.assertEqual(st, 200)
        data = json.loads(raw)
        self.assertTrue(data['ok'])
        self.assertEqual(data['files'][0]['pages'], 1)
        self.assertNotIn(str(self.tmp_root), raw.decode('utf-8'))

        # Oversized Content-Length rejected cleanly
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/analyze',
            method='POST',
            data=b'{}',
            headers=self._auth(extra={'Content-Type': 'application/json', 'Content-Length': str(agent_api.MAX_REQUEST_BYTES + 10)}),
        )
        self.assertEqual(st, 413)
        self.assertEqual(json.loads(raw)['error']['code'], 'FILE_TOO_LARGE')

    def test_job_lifecycle_tenant_isolation_artifacts_and_key_scrubbing(self) -> None:
        secret = 'sk-super-secret-byok-99999'

        def fake_runner(*, job_dir: Path, resume: bool, llm_override, **kwargs):
            self.assertEqual((llm_override or {}).get('api_key'), secret)
            if not resume:
                (job_dir / 'validation.json').write_text(json.dumps({
                    'ok': False,
                    'review_required': True,
                    'needs_input': True,
                    'body_count': 0,
                    'review_summary': 'Confirm hole count',
                    'checks': [],
                    'findings': ['Ambiguous hole count'],
                    'review_items': [{'item': 'Holes', 'issue': '4 vs 6'}],
                }), encoding='utf-8')
                (job_dir / 'evidence.json').write_text(json.dumps({
                    'document_type': 'single_part',
                    'units': 'mm',
                    'dimensions': [{'raw': '80 mm'}],
                }), encoding='utf-8')
                return {'ok': False, 'review_required': True, 'needs_input': True, 'part_name': 'Plate'}
            (job_dir / 'plate.sc').write_bytes(b'SC' * 120)
            (job_dir / 'plate.step').write_bytes(b'ISO-10303-21;' + b'A' * 150)
            (job_dir / 'validation.json').write_text(json.dumps({
                'ok': True,
                'review_required': False,
                'body_count': 1,
                'closed': True,
                'volume_mm3': 32000.0,
                'checks': [{'id': 'topology', 'status': 'passed', 'detail': 'Closed solid'}],
                'findings': [],
            }), encoding='utf-8')
            return {'ok': True, 'part_name': 'Plate', 'volume_mm3': 32000.0, 'features': 3}

        agent_api._RUNNER_OVERRIDE = fake_runner
        pdf_bytes = _make_pdf_bytes(1)
        body, ctype = _multipart_body({'kernel': 'solidcraft', 'engine': 'api', 'prompt': 'Build plate'}, [('file', 'plate.pdf', pdf_bytes)])
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/jobs',
            method='POST',
            data=body,
            headers=self._auth(extra={'Content-Type': ctype, 'X-LLM-API-Key': secret, 'X-LLM-Model': 'demo-model'}),
        )
        self.assertEqual(st, 202)
        job_id = json.loads(raw)['job_id']

        job_state = self._wait_status(job_id, {'review_required'})
        self.assertEqual(job_state['status'], 'review_required')

        # Tenant B cannot read, clarify, approve, download, or delete Tenant A's job
        for method, suffix, payload in (
            ('GET', '', None),
            ('POST', '/clarify', b'{"response_text":"hi"}'),
            ('POST', '/approve', b'{}'),
            ('POST', '/cancel', b'{}'),
            ('GET', '/artifacts/validation_json', None),
            ('DELETE', '', None),
        ):
            st, _, _ = _http_call(
                f'{self.gw_base}/api/v1/agent/jobs/{job_id}{suffix}',
                method=method,
                data=payload,
                headers=self._auth('tok_beta_5678', {'Content-Type': 'application/json'}),
            )
            self.assertEqual(st, 404, f'Tenant isolation failed for {method} {suffix}')

        # Clarify -> resumes -> completed
        st, _, _ = _http_call(
            f'{self.gw_base}/api/v1/agent/jobs/{job_id}/clarify',
            method='POST',
            data=json.dumps({'response_text': 'Use 4 holes'}).encode('utf-8'),
            headers=self._auth(extra={'Content-Type': 'application/json', 'X-LLM-API-Key': secret}),
        )
        self.assertEqual(st, 202)
        done_state = self._wait_status(job_id, {'completed'})
        self.assertEqual(done_state['volume_mm3'], 32000.0)

        # Artifacts download with nosniff + attachment
        for kind, expect_prefix in (('sc', b'SC'), ('step', b'ISO-10303-21;'), ('analytics_pdf', b'%PDF-')):
            st, hdrs, data = _http_call(
                f'{self.gw_base}/api/v1/agent/jobs/{job_id}/artifacts/{kind}',
                headers=self._auth(),
            )
            self.assertEqual(st, 200, f'Artifact {kind} failed')
            self.assertTrue(data.startswith(expect_prefix))
            self.assertEqual(hdrs.get('X-Content-Type-Options'), 'nosniff')
            self.assertIn('attachment;', hdrs.get('Content-Disposition', ''))

        # Disallowed artifact kind rejected
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/jobs/{job_id}/artifacts/py',
            headers=self._auth(),
        )
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'UNSUPPORTED_EXPORT_FORMAT')

        # Secret must NEVER appear anywhere on disk inside the job folder
        job_dir = self.jobs_dir / job_id
        for p in job_dir.rglob('*'):
            if p.is_file() and p.suffix in ('.json', '.md', '.txt', '.log'):
                self.assertNotIn(secret, p.read_text(encoding='utf-8', errors='ignore'), f'Secret leaked in {p.name}')

        # Secret scrubbing when runner throws exception containing the key
        def failing_runner(**kwargs):
            raise RuntimeError(f'Upstream rejected key {secret} at C:\\secret\\path.pdf')

        agent_api._RUNNER_OVERRIDE = failing_runner
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/jobs',
            method='POST',
            data=body,
            headers=self._auth(extra={'Content-Type': ctype, 'X-LLM-API-Key': secret}),
        )
        self.assertEqual(st, 202)
        fail_id = json.loads(raw)['job_id']
        fail_state = self._wait_status(fail_id, {'failed'})
        self.assertNotIn(secret, json.dumps(fail_state))
        self.assertIn('[REDACTED]', fail_state['error']['message'])
        self.assertNotIn('C:\\secret\\path.pdf', fail_state['error']['message'])

        # Delete cleans up cleanly
        st, _, _ = _http_call(f'{self.gw_base}/api/v1/agent/jobs/{job_id}', method='DELETE', headers=self._auth())
        self.assertEqual(st, 200)
        st, _, _ = _http_call(f'{self.gw_base}/api/v1/agent/jobs/{job_id}', headers=self._auth())
        self.assertEqual(st, 404)

    def test_kernel_negotiation_and_hosted_guards(self) -> None:
        pdf_bytes = _make_pdf_bytes(1)
        # SolidWorks + blueprint blocked
        body, ctype = _multipart_body({'kernel': 'solidworks', 'engine': 'blueprint'}, [('file', 'p.pdf', pdf_bytes)])
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/jobs',
            method='POST',
            data=body,
            headers=self._auth(extra={'Content-Type': ctype}),
        )
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'UNSUPPORTED_ENGINE_KERNEL')

        # SolidWorks unavailable -> 503
        with mock.patch.object(server.kernels, 'get_solidworks_status', return_value={'available': False, 'reason': 'No SW'}):
            body, ctype = _multipart_body({'kernel': 'solidworks', 'engine': 'api'}, [('file', 'p.pdf', pdf_bytes)])
            st, _, raw = _http_call(
                f'{self.gw_base}/api/v1/agent/jobs',
                method='POST',
                data=body,
                headers=self._auth(extra={'Content-Type': ctype, 'X-LLM-API-Key': 'sk-12345'}),
            )
            self.assertEqual(st, 503)
            self.assertEqual(json.loads(raw)['error']['code'], 'SOLIDWORKS_UNAVAILABLE')

        # Hosted mode disables SolidWorks & no-auth bypass
        os.environ['AGENT_API_MODE'] = 'hosted'
        os.environ['AGENT_API_LOCAL_NO_AUTH'] = '1'
        body, ctype = _multipart_body({'kernel': 'solidworks', 'engine': 'api'}, [('file', 'p.pdf', pdf_bytes)])
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/jobs',
            method='POST',
            data=body,
            headers=self._auth(extra={'Content-Type': ctype, 'X-LLM-API-Key': 'sk-12345'}),
        )
        self.assertEqual(st, 503)
        self.assertEqual(json.loads(raw)['error']['code'], 'SOLIDWORKS_UNAVAILABLE')

        # Unsupported export format (.stl)
        body, ctype = _multipart_body({'kernel': 'solidcraft', 'engine': 'blueprint', 'export_formats': 'stl'}, [('file', 'p.pdf', pdf_bytes)])
        st, _, raw = _http_call(
            f'{self.gw_base}/api/v1/agent/jobs',
            method='POST',
            data=body,
            headers=self._auth(extra={'Content-Type': ctype}),
        )
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw)['error']['code'], 'UNSUPPORTED_EXPORT_FORMAT')


class MainServerHardeningAndBugFixTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.uploads_dir = self.tmp_root / 'uploads'
        self.jobs_dir = self.tmp_root / 'jobs'
        self.output_dir = self.tmp_root / 'output'
        self.uploads_dir.mkdir()
        self.jobs_dir.mkdir()
        self.output_dir.mkdir()
        self._orig_env = dict(os.environ)
        os.environ['AGENT_API_ENABLED'] = '1'
        os.environ['AGENT_API_TOKEN'] = 'main_tok_123'
        agent_api._RATE_BUCKETS.clear()

        self._patches = [
            mock.patch.object(server.sessions, '_jobs_dir', return_value=self.jobs_dir),
            mock.patch.object(server.sessions, '_uploads_dir', return_value=self.uploads_dir),
            mock.patch.object(server.sessions, '_output_dir', return_value=self.output_dir),
        ]
        for p in self._patches:
            p.start()

        self.srv = server.ThreadedHTTPServer(('127.0.0.1', 0), server.CADStudioHandler)
        self.port = self.srv.server_address[1]
        self.base = f'http://127.0.0.1:{self.port}'
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        for p in reversed(self._patches):
            p.stop()
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def test_static_fallback_blocks_backend_sources_and_fixes_mime(self) -> None:
        # Web UI still works
        st, _, _ = _http_call(f'{self.base}/')
        self.assertEqual(st, 200)
        # Backend Python sources and dotfiles are blocked
        for blocked in ('/server.py', '/studio/handlers.py', '/.env', '/pdf_cad.py'):
            st, _, _ = _http_call(f'{self.base}{blocked}')
            self.assertEqual(st, 404, f'Expected 404 for static path {blocked}')

        # JPEG MIME fix & SVG attachment/nosniff fix
        (self.uploads_dir / 'photo.jpg').write_bytes(b'\xff\xd8\xff\xe0jpg')
        (self.uploads_dir / 'vec.svg').write_bytes(b'<svg></svg>')
        st, hdrs, _ = _http_call(f'{self.base}/uploads/photo.jpg')
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get('Content-Type'), 'image/jpeg')
        self.assertEqual(hdrs.get('X-Content-Type-Options'), 'nosniff')
        st, hdrs, _ = _http_call(f'{self.base}/uploads/vec.svg')
        self.assertEqual(st, 200)
        self.assertIn('attachment;', hdrs.get('Content-Disposition', ''))
        self.assertEqual(hdrs.get('X-Content-Type-Options'), 'nosniff')

        # Mounted /api/v1/agent/health works with token on main server too
        st, _, _ = _http_call(f'{self.base}/api/v1/agent/health')
        self.assertEqual(st, 401)
        st, _, _ = _http_call(f'{self.base}/api/v1/agent/health', headers={'Authorization': 'Bearer main_tok_123'})
        self.assertEqual(st, 200)

    def test_preview_traversal_and_time_import(self) -> None:
        res = preview.analyze_drawing('filename=../../secret.pdf')
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'Invalid filename')

        # Ensure analyze_drawing with job_id writes analyzed_at using imported time module
        job_dir = self.jobs_dir / 'session_demo_12345678'
        (job_dir / 'inputs').mkdir(parents=True)
        pdf_path = self.uploads_dir / 'part.pdf'
        pdf_path.write_bytes(_make_pdf_bytes(1))
        fake_bp = mock.MagicMock()
        fake_bp.extract_drawing_data.return_value = (None, 'UNITS: MM', 100.0, None, [10, 20])
        fake_bp.analyze_and_synthesize.return_value = ([('Extrude', [])], 'Part', {})
        with mock.patch.dict(sys.modules, {'blueprint_analyzer': fake_bp}):
            with mock.patch('importlib.reload', side_effect=lambda m: m):
                out = preview.analyze_drawing('filename=part.pdf&job_id=session_demo_12345678')
        self.assertTrue(out['ok'])
        meta = json.loads((job_dir / 'session.json').read_text(encoding='utf-8'))
        self.assertTrue(meta['blueprint_analysis']['analyzed_at'])

    def test_root_dirs_solidworks_helpers_and_bridge_fixes(self) -> None:
        scripts_dir = REPO_ROOT / 'scripts'
        for sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
            p = str(scripts_dir / sub)
            if p not in sys.path:
                sys.path.insert(0, p)

        import api_agent_bridge
        import cad_synthesizer
        import codex_acp_bridge
        import live_builder
        import solidworks_api

        self.assertEqual(cad_synthesizer._ROOT_DIR, REPO_ROOT)
        self.assertEqual(live_builder.ROOT_DIR, REPO_ROOT)
        self.assertEqual(codex_acp_bridge.ROOT_DIR, REPO_ROOT)
        self.assertEqual(api_agent_bridge.ROOT_DIR, REPO_ROOT)

        self.assertEqual(solidworks_api._resolve_base_plane('XY'), 'Front Plane')
        self.assertEqual(solidworks_api._resolve_base_plane('XZ'), 'Top Plane')
        self.assertEqual(solidworks_api._resolve_base_plane('YZ'), 'Right Plane')

        # codex_acp_bridge._scan_saved_artifacts includes .sldprt
        sld = self.output_dir / 'bracket.sldprt'
        sld.write_bytes(b'SLDPRT')
        found = codex_acp_bridge._scan_saved_artifacts(self.output_dir, time.time() - 10)
        self.assertTrue(any(f['name'] == 'bracket.sldprt' for f in found))

        # No duplicate _resolve_sketch_direction definition in solidworks_commands.py
        sw_cmds = (scripts_dir / 'solidworks' / 'solidworks_commands.py').read_text(encoding='utf-8')
        self.assertEqual(sw_cmds.count('def _resolve_sketch_direction('), 1)

        # local SSE build emits ok: False on driver exception instead of false ok: True
        events: list[tuple[str, dict]] = []
        fake_synth = mock.MagicMock()
        fake_synth.synthesize_model_for_input.return_value = ([('Extrude', [])], 'BadPart')
        with mock.patch.object(build_runner.config, 'cad_synthesizer', fake_synth):
            with mock.patch.object(build_runner.kernels, 'get_backend_args', return_value=(['nonexistent_cli_xyz'], False, '')):
                with mock.patch('importlib.reload', side_effect=lambda m: m):
                    build_runner.run_stream_build(
                        speed=1.0,
                        model='',
                        reasoning='high',
                        fast_mode='off',
                        verify_phase=True,
                        prompt='make box',
                        primary_filename='',
                        selected_filenames=[],
                        custom_code='',
                        engine='local',
                        kernel='solidcraft',
                        resume_job='',
                        session_name='',
                        session_id='',
                        build_id='b_test_1',
                        cancel_event=threading.Event(),
                        emit=lambda et, d: events.append((et, d)),
                    )
        complete_events = [d for et, d in events if et == 'complete']
        self.assertEqual(len(complete_events), 1)
        self.assertFalse(complete_events[0]['ok'])

        # api_agent_bridge defaults solidcraft_args to solidworks_mcp_server.py for backend="solidworks"
        captured_args = {}

        def fake_mcp_init(self_mcp, args, **kwargs):
            captured_args['args'] = list(args)
            raise RuntimeError('stop_after_capture')

        with mock.patch.object(api_agent_bridge._MCPProcess, '__init__', fake_mcp_init):
            with self.assertRaisesRegex(RuntimeError, 'stop_after_capture'):
                api_agent_bridge.build_with_api(
                    prompt='box',
                    job_dir=self.jobs_dir / 'agent_sw_arg_check',
                    backend='solidworks',
                    api_config_override={'api_key': 'sk-dummy-1234', 'model': 'm1'},
                )
        self.assertIn('solidworks_mcp_server.py', ' '.join(captured_args.get('args', [])))


if __name__ == '__main__':
    unittest.main()
