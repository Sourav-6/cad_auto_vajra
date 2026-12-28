"""Unit & HTTP integration tests for SQLite auth, self-signup, RBAC, and token usage tracking."""

from __future__ import annotations

import http.cookiejar
import json
import os
import sys
import tempfile
import threading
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
from studio import auth, config, db, history  # noqa: E402


class _HttpClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, path: str, *, method: str = 'GET', body: dict | None = None):
        data = json.dumps(body).encode('utf-8') if body is not None else None
        headers = {'Content-Type': 'application/json'} if body is not None else {}
        req = urllib.request.Request(f'{self.base_url}{path}', data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=10) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
                return resp.status, dict(resp.headers.items()), json.loads(raw) if raw.startswith('{') else raw
        except urllib.error.HTTPError as err:
            raw = err.read().decode('utf-8', errors='replace')
            return err.code, dict(err.headers.items()), json.loads(raw) if raw.startswith('{') else raw


class AuthAndUsageDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.db_path = self.tmp_root / 'data' / 'cad_studio.db'
        self.jobs_dir = self.tmp_root / 'jobs'
        self.uploads_dir = self.tmp_root / 'uploads'
        self.output_dir = self.tmp_root / 'output'
        self.jobs_dir.mkdir(parents=True)
        self.uploads_dir.mkdir(parents=True)
        self.output_dir.mkdir(parents=True)

        self._orig_env = dict(os.environ)
        os.environ['CAD_STUDIO_DB_PATH'] = str(self.db_path)
        db.reset_db_cache()
        auth._FAILED_LOGINS.clear()

        self._patches = [
            mock.patch.object(config, 'DB_PATH', self.db_path),
            mock.patch.object(server.sessions, '_jobs_dir', return_value=self.jobs_dir),
            mock.patch.object(server.sessions, '_uploads_dir', return_value=self.uploads_dir),
            mock.patch.object(server.sessions, '_output_dir', return_value=self.output_dir),
        ]
        for p in self._patches:
            p.start()
        db.init_db(self.db_path)

        self.srv = server.ThreadedHTTPServer(('127.0.0.1', 0), server.CADStudioHandler)
        self.port = self.srv.server_address[1]
        self.base = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        db.reset_db_cache()
        for p in reversed(self._patches):
            p.stop()
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def test_schema_wal_and_no_quota_column(self) -> None:
        conn = db.get_conn(self.db_path)
        mode = conn.execute('PRAGMA journal_mode;').fetchone()[0]
        self.assertEqual(str(mode).lower(), 'wal')
        cols = [r['name'] for r in conn.execute('PRAGMA table_info(users);').fetchall()]
        self.assertNotIn('token_quota', cols)
        mig = conn.execute('SELECT version FROM schema_migrations;').fetchone()[0]
        self.assertEqual(mig, db.SCHEMA_VERSION)

    def test_password_hashing_and_verification(self) -> None:
        hashed = auth.hash_password('StrongPass!123')
        self.assertTrue(hashed.startswith('scrypt$'))
        self.assertNotIn('StrongPass!123', hashed)
        self.assertTrue(auth.verify_password('StrongPass!123', hashed))
        self.assertFalse(auth.verify_password('WrongPass!123', hashed))

    def test_full_auth_signup_rbac_token_rollup_and_soft_delete_flow(self) -> None:
        anon = _HttpClient(self.base)
        st, _, data = anon.request('/api/auth/status')
        self.assertEqual(st, 200)
        self.assertFalse(data['authenticated'])
        self.assertTrue(data['needs_setup'])
        self.assertTrue(data['signup_enabled'])

        # Unauthenticated workbench endpoints require login.
        for protected in ('/api/status', '/api/sessions', '/api/admin/users'):
            st, _, _ = anon.request(protected)
            self.assertEqual(st, 401, f'Expected 401 for {protected}')
        st, _, _ = anon.request('/api/execute_raw', method='POST', body={'code': ''})
        self.assertEqual(st, 401)

        # First-time admin setup.
        admin_client = _HttpClient(self.base)
        st, hdrs, data = admin_client.request('/api/auth/setup', method='POST', body={
            'username': 'admin1',
            'display_name': 'Admin One',
            'password': 'AdminPassword!1',
        })
        self.assertEqual(st, 201)
        self.assertEqual(data['user']['role'], 'admin')
        self.assertIn('HttpOnly', hdrs.get('Set-Cookie', ''))
        self.assertIn('SameSite=Lax', hdrs.get('Set-Cookie', ''))

        # Second setup blocked.
        st, _, _ = anon.request('/api/auth/setup', method='POST', body={
            'username': 'evil_admin',
            'password': 'EvilPassword!1',
        })
        self.assertEqual(st, 403)

        # Self-signup ignores role='admin' and creates role='user'.
        alice = _HttpClient(self.base)
        st, _, data = alice.request('/api/auth/register', method='POST', body={
            'username': 'alice',
            'display_name': 'Alice',
            'password': 'AlicePassword!1',
            'role': 'admin',
        })
        self.assertEqual(st, 201)
        self.assertEqual(data['user']['role'], 'user')
        alice_id = data['user']['id']

        bob = _HttpClient(self.base)
        st, _, data = bob.request('/api/auth/register', method='POST', body={
            'username': 'bob',
            'display_name': 'Bob',
            'password': 'BobPassword!1',
        })
        self.assertEqual(st, 201)
        bob_id = data['user']['id']

        # Open space: non-admin user can reach /api/execute_raw (validation error, not 403).
        st, _, raw_resp = alice.request('/api/execute_raw', method='POST', body={'code': ''})
        self.assertEqual(st, 200)
        self.assertFalse(raw_resp['ok'])
        self.assertIn('No commands', raw_resp['error'])

        # Non-admin cannot access admin endpoints.
        st, _, _ = alice.request('/api/admin/usage/summary')
        self.assertEqual(st, 403)

        # Alice & Bob create working sessions.
        st, _, sa = alice.request('/api/sessions/create', method='POST', body={'name': 'Bracket One', 'engine': 'codex'})
        self.assertEqual(st, 200)
        job_a = sa['session']['id']

        st, _, sb = bob.request('/api/sessions/create', method='POST', body={'name': 'Flange Two', 'engine': 'api'})
        self.assertEqual(st, 200)
        job_b = sb['session']['id']
        (self.jobs_dir / job_b / 'secret.step').write_text('STEP-BOB', encoding='utf-8')

        # Cross-user session & artifact access denied.
        st, _, _ = alice.request(f'/api/sessions/history?job_id={job_b}')
        self.assertEqual(st, 403)
        st, _, _ = alice.request(f'/output/jobs/{job_b}/secret.step')
        self.assertEqual(st, 403)

        # Track token usage through BuildHistoryTracker (and verify idempotency).
        t_a = history.BuildHistoryTracker(engine='codex', model='gpt-6.2-astra', kernel='solidcraft', user_id=alice_id, run_id='runA1', session_name='Bracket One')
        t_a.set_job_dir(self.jobs_dir / job_a)
        t_a.record_completion({'ok': True, 'usage': {'total_tokens': 4500, 'input_tokens': 3000, 'cached_tokens': 500, 'output_tokens': 1000, 'thought_tokens': 500}, 'elapsed_s': 10.0})
        db.record_token_usage(idempotency_key=f'runA1:{job_a}', job_id=job_a, user_id=alice_id, usage={'total_tokens': 4500})

        t_b = history.BuildHistoryTracker(engine='api', model='gpt-4.1-mini', kernel='solidcraft', user_id=bob_id, run_id='runB1', session_name='Flange Two')
        t_b.set_job_dir(self.jobs_dir / job_b)
        t_b.record_completion({'ok': True, 'usage': {'total_tokens': 1500, 'input_tokens': 1000, 'output_tokens': 500}, 'elapsed_s': 4.5})

        # Alice sees only her own session in /api/sessions.
        st, _, list_a = alice.request('/api/sessions')
        self.assertEqual(st, 200)
        ids_a = [s['id'] for s in list_a['sessions']]
        self.assertEqual(ids_a, [job_a])
        self.assertEqual(list_a['sessions'][0]['total_tokens'], 4500)

        # Soft-deleting Alice's session removes folder from her list but preserves admin token history.
        st, _, del_res = alice.request('/api/sessions/delete', method='POST', body={'job_id': job_a})
        self.assertEqual(st, 200)
        self.assertTrue(del_res['ok'])

        st, _, summary = admin_client.request('/api/admin/usage/summary')
        self.assertEqual(st, 200)
        by_user = {u['username']: u for u in summary['users']}
        self.assertEqual(by_user['alice']['total_tokens'], 4500)
        self.assertEqual(by_user['alice']['completed_sessions'], 1)
        self.assertEqual(by_user['alice']['deleted_sessions'], 1)
        self.assertEqual(by_user['bob']['total_tokens'], 1500)
        self.assertEqual(by_user['bob']['completed_sessions'], 1)

        st, _, alice_sess = admin_client.request(f'/api/admin/usage/users/{alice_id}/sessions?include_deleted=1')
        self.assertEqual(st, 200)
        self.assertEqual(alice_sess['sessions'][0]['session_name'], 'Bracket One')
        self.assertEqual(alice_sess['sessions'][0]['total_tokens'], 4500)
        self.assertEqual(alice_sess['sessions'][0]['is_deleted'], 1)

        # Admin session detail inspector: 403 for user, full details for admin (active & soft-deleted).
        st, _, _ = bob.request(f'/api/admin/usage/sessions/{job_b}/detail')
        self.assertEqual(st, 403)
        st, _, det_b = admin_client.request(f'/api/admin/usage/sessions/{job_b}/detail')
        self.assertEqual(st, 200)
        self.assertEqual(det_b['session']['session_name'], 'Flange Two')
        self.assertEqual(det_b['runs'][0]['total_tokens'], 1500)
        self.assertIsNotNone(det_b['disk_details'])
        st, _, det_a = admin_client.request(f'/api/admin/usage/sessions/{job_a}/detail')
        self.assertEqual(st, 200)
        self.assertIsNone(det_a['disk_details'])
        self.assertEqual(det_a['runs'][0]['total_tokens'], 4500)

        # Audit log never leaks passwords/hashes.
        st, _, audit = admin_client.request('/api/admin/audit')
        self.assertEqual(st, 200)
        audit_blob = json.dumps(audit)
        self.assertNotIn('AlicePassword!1', audit_blob)
        self.assertNotIn('scrypt$', audit_blob)

        # Disabling Alice revokes her session immediately.
        st, _, _ = admin_client.request(f'/api/admin/users/{alice_id}/update', method='POST', body={'is_active': False})
        self.assertEqual(st, 200)
        st, _, _ = alice.request('/api/sessions')
        self.assertEqual(st, 401)

        # Logout revokes Bob's session.
        st, _, _ = bob.request('/api/auth/logout', method='POST', body={})
        self.assertEqual(st, 200)
        st, _, _ = bob.request('/api/sessions')
        self.assertEqual(st, 401)

        # Login throttling after 5 failed attempts.
        for _ in range(5):
            st, _, _ = anon.request('/api/auth/login', method='POST', body={'username': 'bob', 'password': 'wrong'})
            self.assertEqual(st, 401)
        st, _, _ = anon.request('/api/auth/login', method='POST', body={'username': 'bob', 'password': 'wrong'})
        self.assertEqual(st, 429)

    def test_concurrent_token_writes_under_wal(self) -> None:
        u = db.create_user(username='stress', password_hash='h', role='user', db_path=self.db_path)
        db.upsert_working_session(job_id='job_stress', user_id=u['id'], session_name='Stress Test', db_path=self.db_path)
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for j in range(10):
                    db.record_token_usage(
                        idempotency_key=f't{idx}_r{j}',
                        job_id='job_stress',
                        user_id=u['id'],
                        session_name='Stress Test',
                        usage={'total_tokens': 100, 'input_tokens': 60, 'output_tokens': 40},
                        db_path=self.db_path,
                    )
            except Exception as exc:
                errors.append(exc)
            finally:
                db.close_thread_connections()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        ws = db.get_working_session('job_stress', db_path=self.db_path)
        self.assertEqual(ws['total_tokens'], 6000)
        self.assertEqual(ws['run_count'], 60)


if __name__ == '__main__':
    unittest.main()
