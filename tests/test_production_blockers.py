"""Regression tests for pre-Docker/CI production readiness blocker fixes."""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = REPO_ROOT / 'frontend'
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

from studio import appwrite, auth, config, handlers, kernels, sessions  # noqa: E402


class ProductionBlockersTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        self._tmp = tempfile.TemporaryDirectory()
        self._out = Path(self._tmp.name) / 'output'
        self._jobs = self._out / 'jobs'
        self._uploads = Path(self._tmp.name) / 'uploads'
        self._out.mkdir(parents=True)
        self._jobs.mkdir(parents=True)
        self._uploads.mkdir(parents=True)
        for k in ('CAD_STUDIO_MODE', 'CAD_STUDIO_ALLOWED_HOSTS', 'CAD_STUDIO_ALLOWED_ORIGINS', 'SOLIDCRAFT_CLI'):
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def _start_server(self):
        srv = handlers.ThreadedHTTPServer(('127.0.0.1', 0), handlers.CADStudioHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t

    def _req(self, port: int, method: str, path: str, *, headers=None, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        hdrs = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode('utf-8')
            return resp.status, json.loads(raw) if raw.startswith('{') else raw
        finally:
            conn.close()

    def test_solidcraft_cli_override_and_hosted_headless(self) -> None:
        fake_bin = Path(self._tmp.name) / 'custom-solidcraft-cli'
        fake_bin.write_text('#!/bin/sh\n', encoding='utf-8')
        os.environ['SOLIDCRAFT_CLI'] = str(fake_bin)
        self.assertEqual(config.find_solidcraft_cli(), str(fake_bin))

        os.environ['SOLIDCRAFT_CLI'] = str(Path(self._tmp.name) / 'does-not-exist-cli')
        self.assertIsNone(config.find_solidcraft_cli())

        os.environ['SOLIDCRAFT_CLI'] = str(fake_bin)
        os.environ['CAD_STUDIO_MODE'] = 'hosted'
        with mock.patch('socket.socket.connect_ex', return_value=0):
            args, is_live, desc = kernels.get_solidcraft_args()
        self.assertFalse(is_live)
        self.assertEqual(args, [str(fake_bin), 'mcp', '--headless'])
        self.assertIn('Headless', desc)

    def test_allowed_hosts_and_origins_strict_allowlist(self) -> None:
        self.assertTrue(handlers._is_allowed_host('127.0.0.1'))
        self.assertFalse(handlers._is_allowed_host('cad.example.com'))
        self.assertFalse(handlers._is_allowed_local_origin('https://cad.example.com'))

        os.environ['CAD_STUDIO_ALLOWED_HOSTS'] = 'cad.example.com, *'
        os.environ['CAD_STUDIO_ALLOWED_ORIGINS'] = 'https://cad.example.com, *'
        self.assertTrue(handlers._is_allowed_host('cad.example.com'))
        self.assertFalse(handlers._is_allowed_host('evil.example.com'))
        self.assertFalse(handlers._is_allowed_host('*'))
        self.assertTrue(handlers._is_allowed_local_origin('https://cad.example.com'))
        self.assertFalse(handlers._is_allowed_local_origin('https://evil.example.com'))
        self.assertFalse(handlers._is_allowed_local_origin('*'))

    def test_healthz_readyz_and_hosted_desktop_routes_blocked(self) -> None:
        srv, _ = self._start_server()
        port = srv.server_address[1]
        try:
            with (
                mock.patch.object(sessions, '_output_dir', return_value=self._out),
                mock.patch.object(sessions, '_uploads_dir', return_value=self._uploads),
            ):
                # /healthz works even with a non-loopback Host header (container probe).
                st, data = self._req(port, 'GET', '/healthz', headers={'Host': '10.0.0.5:8080'})
                self.assertEqual(st, 200)
                self.assertTrue(data['ok'])

                # /readyz returns 503 when DB or CLI is missing.
                os.environ.pop('APPWRITE_DATABASE_ID', None)
                st, data = self._req(port, 'GET', '/readyz', headers={'Host': '10.0.0.5:8080'})
                self.assertEqual(st, 503)
                self.assertFalse(data['ok'])
                self.assertFalse(data['checks']['appwrite_db_configured'])

                # /readyz returns 200 when storage, Appwrite config, and CLI are all present.
                fake_bin = Path(self._tmp.name) / 'sc-cli'
                fake_bin.write_text('ok', encoding='utf-8')
                os.environ['SOLIDCRAFT_CLI'] = str(fake_bin)
                os.environ['APPWRITE_PROJECT_ID'] = 'proj_test'
                os.environ['APPWRITE_API_KEY'] = 'key_test'
                os.environ['APPWRITE_DATABASE_ID'] = 'db_test'
                st, data = self._req(port, 'GET', '/readyz')
                self.assertEqual(st, 200)
                self.assertTrue(data['ok'])

                # Hosted mode blocks desktop-only endpoints with 403.
                os.environ['CAD_STUDIO_MODE'] = 'hosted'
                os.environ['CAD_STUDIO_ALLOWED_HOSTS'] = 'cad.example.com'
                for method, path in (
                    ('GET', '/api/open_folder'),
                    ('POST', '/api/open_folder'),
                    ('POST', '/api/sessions/open_folder'),
                    ('POST', '/api/execute_raw'),
                    ('POST', '/api/test_opencode'),
                ):
                    st, data = self._req(
                        port, method, path,
                        headers={'Host': 'cad.example.com'},
                        body={} if method == 'POST' else None,
                    )
                    self.assertEqual(st, 403, f'{method} {path} should be 403 in hosted mode')
                    self.assertIn('hosted mode', data['error'].lower())

                # Unlisted Host header still fails closed with 403.
                st, data = self._req(port, 'POST', '/api/auth/logout', headers={'Host': 'evil.example.com'}, body={})
                self.assertEqual(st, 403)
                self.assertIn('host', data['error'].lower())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_appwrite_unavailable_returns_503_not_403_or_empty_sessions(self) -> None:
        user = {'id': 'u_1', 'username': 'alice', 'role': 'user'}
        with mock.patch('studio.appwrite_db.get_working_session', side_effect=appwrite.AppwriteError(503, 'DB missing')):
            self.assertEqual(auth.check_job_access(user, 'job_x'), 'unavailable')
            self.assertFalse(auth.can_access_job(user, 'job_x'))

        # _create_session cleans up orphaned folder when Appwrite fails.
        with mock.patch('studio.appwrite_db.upsert_working_session', side_effect=appwrite.AppwriteError(503, 'DB missing')):
            with self.assertRaises(appwrite.AppwriteError) as ctx:
                sessions._create_session('orphan check', jobs_root=self._jobs, user_id='u_1')
            self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(list(self._jobs.iterdir()), [])

        # GET /api/sessions returns 503 for non-admin when DB fails (not silent 0/0).
        srv, _ = self._start_server()
        port = srv.server_address[1]
        try:
            with (
                mock.patch.object(auth, 'require_user', return_value=user),
                mock.patch.object(sessions, '_jobs_dir', return_value=self._jobs),
                mock.patch('studio.appwrite_db.list_working_sessions', side_effect=appwrite.AppwriteError(503, 'DB missing')),
            ):
                st, data = self._req(port, 'GET', '/api/sessions')
                self.assertEqual(st, 503)
                self.assertFalse(data['ok'])

            # POST /api/upload enforces session_id ownership check.
            with (
                mock.patch.object(auth, 'require_user', return_value=user),
                mock.patch('studio.appwrite_db.get_working_session', return_value={'user_id': 'other_user', 'is_deleted': False}),
            ):
                st, data = self._req(port, 'POST', '/api/upload', body={'session_id': 'job_other', 'files': []})
                self.assertEqual(st, 403)
                self.assertIn('forbidden', data['error'].lower())

            # /api/stream_build returns 503 (not misleading 403) when DB is unavailable.
            with (
                mock.patch.object(auth, 'require_user', return_value=user),
                mock.patch('studio.appwrite_db.get_working_session', side_effect=appwrite.AppwriteError(503, 'DB missing')),
            ):
                st, data = self._req(port, 'GET', '/api/stream_build?session_id=job_x')
                self.assertEqual(st, 503)
                self.assertIn('unavailable', data['error'].lower())
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
