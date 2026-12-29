"""Unit & HTTP integration tests for Appwrite Auth, RBAC, and token usage tracking."""

from __future__ import annotations

import http.cookiejar
import json
import os
import sqlite3
import ssl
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
TESTS_DIR = REPO_ROOT / 'tests'
for _p in (str(FRONTEND_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server  # noqa: E402
from appwrite_fake import FakeAppwriteServer  # noqa: E402
from studio import appwrite, auth, config, db, history  # noqa: E402


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HttpClient:
    def __init__(self, base_url: str, *, follow_redirects: bool = True) -> None:
        self.base_url = base_url
        self.jar = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar)]
        if not follow_redirects:
            handlers.append(_NoRedirectHandler())
        self.opener = urllib.request.build_opener(*handlers)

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
        self.fake_appwrite = FakeAppwriteServer()
        self.fake_appwrite.__enter__()
        os.environ['APPWRITE_ENDPOINT'] = self.fake_appwrite.base_url
        os.environ['APPWRITE_PROJECT_ID'] = self.fake_appwrite.project_id
        os.environ['APPWRITE_API_KEY'] = self.fake_appwrite.api_key
        os.environ['APPWRITE_ADMIN_LABEL'] = 'admin'
        os.environ['CAD_STUDIO_DB_PATH'] = str(self.db_path)
        db.reset_db_cache()
        auth._FAILED_LOGINS.clear()
        auth._cache_clear()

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
        self.fake_appwrite.__exit__(None, None, None)
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def test_schema_wal_and_no_local_password_column(self) -> None:
        conn = db.get_conn(self.db_path)
        mode = conn.execute('PRAGMA journal_mode;').fetchone()[0]
        self.assertEqual(str(mode).lower(), 'wal')
        cols = [r['name'] for r in conn.execute('PRAGMA table_info(users);').fetchall()]
        self.assertNotIn('token_quota', cols)
        self.assertNotIn('password_hash', cols)
        self.assertNotIn('role', cols)
        self.assertIn('id', cols)
        mig = conn.execute('SELECT version FROM schema_migrations;').fetchone()[0]
        self.assertEqual(mig, db.SCHEMA_VERSION)
        self.assertEqual(db.SCHEMA_VERSION, 3)

    def test_appwrite_client_uses_project_and_session_headers(self) -> None:
        created = appwrite.create_user(email='client@example.com', password='ClientPass!1', name='Client')
        uid = appwrite.user_id_of(created)
        self.assertTrue(uid)
        session = appwrite.create_email_password_session('client@example.com', 'ClientPass!1')
        self.assertTrue(session.get('secret'))
        account = appwrite.get_account(session['secret'])
        self.assertEqual(account['$id'], uid)
        self.assertEqual(account['email'], 'client@example.com')
        appwrite.update_labels(uid, [appwrite.admin_label()])
        self.assertTrue(appwrite.is_admin_user(appwrite.get_user(uid)))
        with self.assertRaises(appwrite.AppwriteError) as ctx:
            appwrite.create_email_password_session('client@example.com', 'WrongPass!1')
        self.assertEqual(ctx.exception.status, 401)

    def test_full_auth_signup_rbac_token_rollup_and_soft_delete_flow(self) -> None:
        anon = _HttpClient(self.base)
        st, _, data = anon.request('/api/auth/status')
        self.assertEqual(st, 200)
        self.assertFalse(data['authenticated'])
        self.assertTrue(data['needs_setup'])
        self.assertTrue(data['signup_enabled'])
        self.assertEqual(data['auth_provider'], 'appwrite')

        # Unauthenticated workbench endpoints require login.
        for protected in ('/api/status', '/api/sessions', '/api/admin/users'):
            st, _, _ = anon.request(protected)
            self.assertEqual(st, 401, f'Expected 401 for {protected}')
        st, _, _ = anon.request('/api/execute_raw', method='POST', body={'code': ''})
        self.assertEqual(st, 401)

        # First-time admin setup creates an Appwrite account + admin label + session.
        admin_client = _HttpClient(self.base)
        st, hdrs, data = admin_client.request('/api/auth/setup', method='POST', body={
            'email': 'admin1@example.com',
            'display_name': 'Admin One',
            'password': 'AdminPassword!1',
        })
        self.assertEqual(st, 201)
        self.assertEqual(data['user']['role'], 'admin')
        self.assertTrue(str(data['user']['id']).startswith('usr_'))
        self.assertIn('HttpOnly', hdrs.get('Set-Cookie', ''))
        self.assertIn('SameSite=Lax', hdrs.get('Set-Cookie', ''))

        # Second setup blocked.
        st, _, _ = anon.request('/api/auth/setup', method='POST', body={
            'email': 'evil_admin@example.com',
            'password': 'EvilPassword!1',
        })
        self.assertEqual(st, 403)

        # Self-signup ignores role='admin' and creates a standard Appwrite user.
        alice = _HttpClient(self.base)
        st, _, data = alice.request('/api/auth/register', method='POST', body={
            'email': 'alice@example.com',
            'display_name': 'Alice',
            'password': 'AlicePassword!1',
            'role': 'admin',
        })
        self.assertEqual(st, 201)
        self.assertEqual(data['user']['role'], 'user')
        alice_id = data['user']['id']

        bob = _HttpClient(self.base)
        st, _, data = bob.request('/api/auth/register', method='POST', body={
            'email': 'bob@example.com',
            'display_name': 'Bob',
            'password': 'BobPassword!1',
        })
        self.assertEqual(st, 201)
        bob_id = data['user']['id']
        self.assertNotEqual(alice_id, bob_id)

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

        # Audit log never leaks passwords or Appwrite session secrets.
        st, _, audit = admin_client.request('/api/admin/audit')
        self.assertEqual(st, 200)
        audit_blob = json.dumps(audit)
        self.assertNotIn('AlicePassword!1', audit_blob)
        self.assertNotIn('appwrite_secret_', audit_blob)

        # Disabling Alice blocks her Appwrite status and revokes her local session immediately.
        st, _, _ = admin_client.request(f'/api/admin/users/{alice_id}/update', method='POST', body={'is_active': False})
        self.assertEqual(st, 200)
        st, _, _ = alice.request('/api/sessions')
        self.assertEqual(st, 401)
        st, _, _ = anon.request('/api/auth/login', method='POST', body={'email': 'alice@example.com', 'password': 'AlicePassword!1'})
        self.assertEqual(st, 403)

        # Logout revokes Bob's Appwrite session and local cookie.
        st, _, _ = bob.request('/api/auth/logout', method='POST', body={})
        self.assertEqual(st, 200)
        st, _, _ = bob.request('/api/sessions')
        self.assertEqual(st, 401)

        # Login throttling after 5 failed attempts.
        for _ in range(5):
            st, _, _ = anon.request('/api/auth/login', method='POST', body={'email': 'bob@example.com', 'password': 'wrong'})
            self.assertEqual(st, 401)
        st, _, _ = anon.request('/api/auth/login', method='POST', body={'email': 'bob@example.com', 'password': 'wrong'})
        self.assertEqual(st, 429)

        # Throttle cooldown still applies to correct credentials, but other accounts work.
        st, _, _ = bob.request('/api/auth/login', method='POST', body={'email': 'bob@example.com', 'password': 'BobPassword!1'})
        self.assertEqual(st, 429)
        fresh_admin = _HttpClient(self.base)
        st, _, data = fresh_admin.request('/api/auth/login', method='POST', body={'email': 'admin1@example.com', 'password': 'AdminPassword!1'})
        self.assertEqual(st, 200)
        self.assertEqual(data['user']['role'], 'admin')
        st, _, _ = fresh_admin.request('/api/sessions')
        self.assertEqual(st, 200)

    def test_concurrent_token_writes_under_wal(self) -> None:
        u = db.create_user(user_id='appwrite_stress', username='stress', db_path=self.db_path)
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

    def test_dedicated_admin_console_gating_live_monitor_sessions_and_csv_sanitization(self) -> None:
        anon = _HttpClient(self.base, follow_redirects=False)
        st, hdrs, _ = anon.request('/admin')
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get('Location'), '/?next=/admin')

        admin = _HttpClient(self.base, follow_redirects=False)
        st, _, _ = admin.request('/api/auth/setup', method='POST', body={
            'email': 'mgr1@example.com',
            'display_name': 'Manager One',
            'password': 'ManagerPassword!1',
        })
        self.assertEqual(st, 201)

        user_c = _HttpClient(self.base, follow_redirects=False)
        st, _, reg = user_c.request('/api/auth/register', method='POST', body={
            'email': 'builder1@example.com',
            'display_name': 'Builder One',
            'password': 'BuilderPassword!1',
        })
        self.assertEqual(st, 201)
        uid = reg['user']['id']

        # Regular user redirected from /admin and blocked from all new admin APIs.
        st, hdrs, _ = user_c.request('/admin')
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get('Location'), '/')
        for ep in (
            '/api/admin/overview',
            '/api/admin/activity',
            '/api/admin/builds/active',
            '/api/admin/auth_sessions',
            '/api/admin/sessions',
            '/api/admin/usage/analytics',
            '/api/admin/system',
            '/api/admin/export/usage.csv',
            '/api/admin/export/sessions.csv',
        ):
            st_a, _, _ = anon.request(ep)
            st_u, _, _ = user_c.request(ep)
            self.assertEqual(st_a, 401, f'Expected 401 anon on {ep}')
            self.assertEqual(st_u, 403, f'Expected 403 user on {ep}')

        # Admin gets dedicated admin.html and Appwrite auth system info.
        st, hdrs, body = admin.request('/admin')
        self.assertEqual(st, 200)
        self.assertIn('text/html', hdrs.get('Content-Type', ''))
        self.assertIn('SolidFlow Admin Console', body)
        self.assertIn('admin.js', body)
        st, _, sys_info = admin.request('/api/admin/system')
        self.assertEqual(st, 200)
        self.assertEqual(sys_info['auth']['provider'], 'appwrite')
        self.assertEqual(sys_info['auth']['project_id'], self.fake_appwrite.project_id)
        self.assertNotIn('api_key', sys_info['auth'])

        # Create formula-injection session name to verify CSV neutralization.
        dangerous_name = "=CMD|'/C calc'!A0"
        st, _, s_res = user_c.request('/api/sessions/create', method='POST', body={'name': dangerous_name, 'engine': 'codex'})
        self.assertEqual(st, 200)
        job_id = s_res['session']['id']
        db.record_token_usage(
            idempotency_key=f'adm_ev_{job_id}',
            job_id=job_id,
            user_id=uid,
            session_name=dangerous_name,
            engine='codex',
            kernel='solidcraft',
            model='gpt-6.2-astra',
            status='completed',
            usage={'total_tokens': 2400, 'input_tokens': 1600, 'output_tokens': 800},
            duration_s=7.2,
        )

        # Register an active in-memory build and test snapshot + force stop.
        cancel_ev = server.builds._register_build('btest123', metadata={
            'job_id': job_id,
            'user_id': uid,
            'username': 'builder1',
            'display_name': 'Builder One',
            'session_name': dangerous_name,
            'engine': 'codex',
            'kernel': 'solidcraft',
            'model': 'gpt-6.2-astra',
        })
        try:
            st, _, ov = admin.request('/api/admin/overview?days=7')
            self.assertEqual(st, 200)
            self.assertEqual(ov['totals']['live_builds'], 1)
            self.assertEqual(ov['totals']['total_tokens'], 2400)
            self.assertEqual(ov['totals']['completed_sessions'], 1)
            self.assertTrue(len(ov['by_model']) >= 1)
            self.assertTrue(len(ov['daily_tokens']) >= 1)

            st, _, active = admin.request('/api/admin/builds/active')
            self.assertEqual(st, 200)
            self.assertEqual(active['builds'][0]['build_id'], 'btest123')
            self.assertEqual(active['builds'][0]['username'], 'builder1')

            st, _, stopped = admin.request('/api/admin/builds/btest123/stop', method='POST', body={})
            self.assertEqual(st, 200)
            self.assertEqual(stopped['stopped'], 1)
            self.assertTrue(cancel_ev.is_set())
        finally:
            server.builds._unregister_build('btest123')

        # Global sessions filter + CSV formula neutralization.
        st, _, g_sess = admin.request('/api/admin/sessions?status=completed&q=CMD')
        self.assertEqual(st, 200)
        self.assertEqual(g_sess['total'], 1)
        st, hdrs, csv_text = admin.request('/api/admin/export/sessions.csv?status=completed')
        self.assertEqual(st, 200)
        self.assertIn('text/csv', hdrs.get('Content-Type', ''))
        self.assertEqual(hdrs.get('X-Content-Type-Options'), 'nosniff')
        self.assertIn("'=CMD", csv_text)

        # Active activity feed + system info.
        st, _, act = admin.request('/api/admin/activity?limit=20')
        self.assertEqual(st, 200)
        self.assertTrue(len(act['items']) >= 1)
        st, _, sys_info = admin.request('/api/admin/system')
        self.assertEqual(st, 200)
        self.assertEqual(sys_info['database']['schema_version'], db.SCHEMA_VERSION)

        # Admin archive/soft-delete preserves token history.
        st, _, del_res = admin.request(f'/api/admin/sessions/{job_id}/delete', method='POST', body={})
        self.assertEqual(st, 200)
        self.assertTrue(del_res['ok'])
        st, _, ov2 = admin.request('/api/admin/overview?days=all')
        self.assertEqual(st, 200)
        self.assertEqual(ov2['totals']['deleted_sessions'], 1)
        self.assertEqual(ov2['totals']['total_tokens'], 2400)

        # Active login session listing + single revoke immediately locks out builder1 (Appwrite + local).
        st, _, logins = admin.request('/api/admin/auth_sessions')
        self.assertEqual(st, 200)
        builder_sess = [s for s in logins['sessions'] if s['username'] == 'builder1']
        self.assertEqual(len(builder_sess), 1)
        self.assertTrue(builder_sess[0]['appwrite_session_id'])
        st, _, rev = admin.request(f"/api/admin/auth_sessions/{builder_sess[0]['id']}/revoke", method='POST', body={})
        self.assertEqual(st, 200)
        self.assertTrue(rev['revoked'])
        st, _, _ = user_c.request('/api/sessions')
        self.assertEqual(st, 401)

        # Audit log recorded the new managerial actions.
        st, _, audit = admin.request('/api/admin/audit?limit=100')
        self.assertEqual(st, 200)
        actions = {row['action'] for row in audit['logs']}
        for expected in ('admin_build_stopped', 'admin_csv_exported', 'admin_session_deleted', 'admin_session_revoked'):
            self.assertIn(expected, actions)

    def test_admin_user_management_and_revoke_all_sessions(self) -> None:
        admin = _HttpClient(self.base)
        st, _, _ = admin.request('/api/auth/setup', method='POST', body={
            'email': 'owner@example.com',
            'display_name': 'Owner',
            'password': 'OwnerPassword!1',
        })
        self.assertEqual(st, 201)

        # Admin creates a user in Appwrite with a user label.
        st, _, created = admin.request('/api/admin/users', method='POST', body={
            'email': 'teammate@example.com',
            'display_name': 'Teammate',
            'role': 'user',
            'password': 'TeammatePassword!1',
        })
        self.assertEqual(st, 201)
        uid = created['user']['id']
        self.assertEqual(created['user']['role'], 'user')
        self.assertFalse(appwrite.is_admin_user(appwrite.get_user(uid)))

        teammate = _HttpClient(self.base)
        st, _, _ = teammate.request('/api/auth/login', method='POST', body={
            'email': 'teammate@example.com', 'password': 'TeammatePassword!1',
        })
        self.assertEqual(st, 200)
        st, _, _ = teammate.request('/api/sessions')
        self.assertEqual(st, 200)

        # Promote to admin via Appwrite labels; next request sees admin role.
        st, _, promoted = admin.request(f'/api/admin/users/{uid}/update', method='POST', body={'role': 'admin'})
        self.assertEqual(st, 200)
        self.assertEqual(promoted['user']['role'], 'admin')
        self.assertTrue(appwrite.is_admin_user(appwrite.get_user(uid)))
        st, _, _ = teammate.request('/api/admin/overview')
        self.assertEqual(st, 200)

        # Revoke all sessions for a user: removes Appwrite sessions and local cookies.
        st, _, rev = admin.request(f'/api/admin/users/{uid}/revoke_sessions', method='POST', body={})
        self.assertEqual(st, 200)
        self.assertTrue(rev['ok'])
        st, _, _ = teammate.request('/api/sessions')
        self.assertEqual(st, 401)
        self.assertEqual(appwrite.list_user_sessions(uid), [])

        # Cannot demote or disable self.
        st, _, status = admin.request('/api/auth/status')
        self.assertEqual(st, 200)
        self_id = status['user']['id']
        st, _, err = admin.request(f'/api/admin/users/{self_id}/update', method='POST', body={'role': 'user'})
        self.assertEqual(st, 400)
        st, _, err = admin.request(f'/api/admin/users/{self_id}/update', method='POST', body={'is_active': False})
        self.assertEqual(st, 400)

        # Password reset in Appwrite revokes existing sessions.
        fresh = _HttpClient(self.base)
        st, _, _ = fresh.request('/api/auth/login', method='POST', body={
            'email': 'teammate@example.com', 'password': 'TeammatePassword!1',
        })
        self.assertEqual(st, 200)
        st, _, _ = admin.request(f'/api/admin/users/{uid}/update', method='POST', body={'password': 'NewTeammatePass!2'})
        self.assertEqual(st, 200)
        st, _, _ = fresh.request('/api/sessions')
        self.assertEqual(st, 401)
        st, _, _ = admin.request('/api/auth/login', method='POST', body={
            'email': 'teammate@example.com', 'password': 'NewTeammatePass!2',
        })
        self.assertEqual(st, 200)

    def test_legacy_v1_sqlite_migration_preserves_history_and_relinks_on_appwrite_login(self) -> None:
        legacy_path = self.tmp_root / 'legacy.db'
        conn = sqlite3.connect(legacy_path)
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.executescript("""
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00Z');
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                display_name TEXT NOT NULL DEFAULT '', email TEXT UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_login_at TEXT
            );
            CREATE TABLE auth_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
                revoked_at TEXT, ip_address TEXT NOT NULL DEFAULT '', user_agent TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE working_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL UNIQUE,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, session_name TEXT NOT NULL,
                engine TEXT NOT NULL DEFAULT '', kernel TEXT NOT NULL DEFAULT 'solidcraft',
                last_model TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'new',
                input_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0, reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0, run_count INTEGER NOT NULL DEFAULT 0,
                is_deleted INTEGER NOT NULL DEFAULT 0, deleted_at TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE token_usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT NOT NULL UNIQUE,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                working_session_id INTEGER REFERENCES working_sessions(id) ON DELETE SET NULL,
                session_name_snapshot TEXT NOT NULL, job_id TEXT NOT NULL,
                engine TEXT NOT NULL DEFAULT '', kernel TEXT NOT NULL DEFAULT 'solidcraft',
                model TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL DEFAULT 'build',
                input_tokens INTEGER NOT NULL DEFAULT 0, cached_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0, reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0, duration_s REAL, status TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                action TEXT NOT NULL, target_type TEXT NOT NULL DEFAULT '', target_id TEXT NOT NULL DEFAULT '',
                detail_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
            );
            INSERT INTO users VALUES (7, 'olduser', 'Old User', 'olduser@example.com', 'scrypt$16384$8$1$abc$def', 'user', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', NULL);
            INSERT INTO working_sessions (id, job_id, user_id, session_name, status, total_tokens, created_at, updated_at)
                VALUES (1, 'legacy_job', 7, 'Legacy Part', 'completed', 9876, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            INSERT INTO token_usage_events (id, idempotency_key, user_id, working_session_id, session_name_snapshot, job_id, total_tokens, created_at)
                VALUES (1, 'legacy_run', 7, 1, 'Legacy Part', 'legacy_job', 9876, '2026-01-01T00:00:00Z');
            INSERT INTO audit_logs (id, actor_user_id, action, created_at) VALUES (1, 7, 'login_ok', '2026-01-01T00:00:00Z');
        """)
        conn.commit()
        conn.close()

        os.environ['CAD_STUDIO_DB_PATH'] = str(legacy_path)
        db.reset_db_cache()
        db.init_db(legacy_path)
        legacy = db.get_user_by_id('legacy-7', db_path=legacy_path)
        self.assertIsNotNone(legacy)
        self.assertEqual(legacy['email'], 'olduser@example.com')
        self.assertFalse(bool(legacy['is_active']))
        self.assertEqual(db.get_working_session('legacy_job', db_path=legacy_path)['total_tokens'], 9876)
        self.assertEqual(db.SCHEMA_VERSION, 3)
        cols = [r['name'] for r in db.get_conn(legacy_path).execute('PRAGMA table_info(users);').fetchall()]
        self.assertNotIn('role', cols)

        # Signing in with the same Appwrite email re-links the legacy history.
        client = _HttpClient(self.base)
        st, _, reg = client.request('/api/auth/register', method='POST', body={
            'email': 'olduser@example.com',
            'display_name': 'Old User',
            'password': 'NewAppwritePass!1',
        })
        self.assertEqual(st, 201)
        uid = reg['user']['id']
        self.assertIsNone(db.get_user_by_id('legacy-7', db_path=legacy_path))
        ws = db.get_working_session('legacy_job', db_path=legacy_path)
        self.assertEqual(ws['user_id'], uid)
        self.assertEqual(ws['total_tokens'], 9876)
        self.assertEqual(db.get_admin_usage_summary(db_path=legacy_path)[0]['total_tokens'], 9876)
        db.reset_db_cache()

    def test_v2_database_drops_role_column_and_preserves_history(self) -> None:
        v2_path = self.tmp_root / 'v2_schema.db'
        v2_sql = db._SCHEMA_SQL.replace(
            "is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),",
            "role          TEXT    NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),\n"
            "    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),",
            1,
        )
        conn = sqlite3.connect(v2_path)
        conn.executescript(v2_sql)
        now = '2026-01-01T00:00:00Z'
        conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (2, ?)", (now,))
        conn.execute(
            "INSERT INTO users (id, username, display_name, email, role, is_active, created_at, updated_at) "
            "VALUES ('aw_v2_admin', 'v2admin', 'V2 Admin', 'v2admin@example.com', 'admin', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO users (id, username, display_name, email, role, is_active, created_at, updated_at) "
            "VALUES ('aw_v2_user', 'v2user', 'V2 User', 'v2user@example.com', 'user', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO auth_sessions (id, user_id, token_hash, appwrite_session_id, created_at, expires_at, last_seen_at) "
            "VALUES (5, 'aw_v2_admin', 'hash_v2_sess', 'sess_v2', ?, '2099-01-01T00:00:00Z', ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO working_sessions (id, job_id, user_id, session_name, status, total_tokens, created_at, updated_at) "
            "VALUES (3, 'job_v2_keep', 'aw_v2_admin', 'V2 Bracket', 'completed', 4321, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO token_usage_events (id, idempotency_key, user_id, working_session_id, session_name_snapshot, job_id, total_tokens, created_at) "
            "VALUES (2, 'idem_v2', 'aw_v2_admin', 3, 'V2 Bracket', 'job_v2_keep', 4321, ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO audit_logs (id, actor_user_id, action, created_at) VALUES (4, 'aw_v2_admin', 'login_ok', ?)",
            (now,),
        )
        conn.commit()
        conn.close()

        db.init_db(v2_path)
        cols = [r['name'] for r in db.get_conn(v2_path).execute('PRAGMA table_info(users);').fetchall()]
        self.assertNotIn('role', cols)
        versions = [r['version'] for r in db.get_conn(v2_path).execute('SELECT version FROM schema_migrations;').fetchall()]
        self.assertEqual(versions, [3])

        row = db.get_user_by_id('aw_v2_admin', db_path=v2_path)
        self.assertIsNotNone(row)
        self.assertNotIn('role', row)
        self.assertEqual(row['email'], 'v2admin@example.com')
        self.assertEqual(db.get_working_session('job_v2_keep', db_path=v2_path)['total_tokens'], 4321)
        sess = db.get_auth_session_user('hash_v2_sess', db_path=v2_path)
        self.assertIsNotNone(sess)
        self.assertEqual(sess['id'], 'aw_v2_admin')
        self.assertNotIn('role', sess)
        self.assertEqual(len(db.get_usage_events(job_id='job_v2_keep', db_path=v2_path)), 1)
        self.assertEqual(db.list_audit_logs(limit=10, db_path=v2_path)[0]['action'], 'login_ok')

        # New sessions/users after migration do not collide with preserved IDs.
        created = db.create_auth_session(
            user_id='aw_v2_admin', token_hash='hash_after_v2_mig',
            expires_at='2099-01-01T00:00:00Z', db_path=v2_path,
        )
        self.assertGreater(created['id'], 5)

    def test_roles_come_from_appwrite_labels_and_are_never_stored_locally(self) -> None:
        # Pre-existing Appwrite admin with label (local DB is completely empty).
        aw_admin = appwrite.create_user(email='labeladmin@example.com', password='LabelAdminPass!1', name='Label Admin')
        admin_uid = appwrite.user_id_of(aw_admin)
        appwrite.update_labels(admin_uid, ['admin'])
        self.assertEqual(db.list_users(self.db_path), [])

        # needs_setup is False because Appwrite already has an admin label, even with empty local DB.
        anon = _HttpClient(self.base)
        st, _, status = anon.request('/api/auth/status')
        self.assertEqual(st, 200)
        self.assertFalse(status['needs_setup'])

        # First-time setup is also rejected because an Appwrite admin already exists.
        st, _, _ = anon.request('/api/auth/setup', method='POST', body={
            'email': 'secondadmin@example.com', 'password': 'SecondAdminPass!1',
        })
        self.assertEqual(st, 403)

        # Login resolves admin role from label; local SQLite users row has no role column.
        client = _HttpClient(self.base)
        st, _, body = client.request('/api/auth/login', method='POST', body={
            'email': 'labeladmin@example.com', 'password': 'LabelAdminPass!1',
        })
        self.assertEqual(st, 200)
        self.assertEqual(body['user']['role'], 'admin')
        cols = [r['name'] for r in db.get_conn(self.db_path).execute('PRAGMA table_info(users);').fetchall()]
        self.assertNotIn('role', cols)
        local_row = db.get_user_by_id(admin_uid, db_path=self.db_path)
        self.assertNotIn('role', local_row)

        st, _, logins = client.request('/api/admin/auth_sessions')
        self.assertEqual(st, 200)
        self.assertEqual(logins['sessions'][0]['role'], 'admin')
        st, _, summary = client.request('/api/admin/usage/summary')
        self.assertEqual(st, 200)
        self.assertEqual(summary['users'][0]['role'], 'admin')
        st, _, users_dir = client.request('/api/admin/users')
        self.assertEqual(st, 200)
        self.assertEqual(users_dir['users'][0]['role'], 'admin')
        st, _, ov = client.request('/api/admin/overview')
        self.assertEqual(st, 200)
        self.assertEqual(ov['totals']['admin_count'], 1)

        # Removing label directly in Appwrite revokes admin rights without any local DB role write.
        appwrite.update_labels(admin_uid, [])
        auth._cache_clear()
        st, _, status = client.request('/api/auth/status')
        self.assertEqual(st, 200)
        self.assertEqual(status['user']['role'], 'user')
        st, _, _ = client.request('/api/admin/overview')
        self.assertEqual(st, 403)

        # Adding label directly in Appwrite restores admin rights.
        appwrite.update_labels(admin_uid, ['admin'])
        auth._cache_clear()
        st, _, status = client.request('/api/auth/status')
        self.assertEqual(st, 200)
        self.assertEqual(status['user']['role'], 'admin')
        st, _, _ = client.request('/api/admin/overview')
        self.assertEqual(st, 200)


class AppwriteTlsTests(unittest.TestCase):
    """TLS trust configuration and actionable certificate-error reporting."""

    # Public cross-signed intermediate (Certainly Intermediate R1 -> Starfield Root G2)
    # representing a CA that may be missing from an OS trust store.
    EXTRA_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIEoDCCA4igAwIBAgIIEYMc3ky1c+UwDQYJKoZIhvcNAQELBQAwgY8xCzAJBgNV
BAYTAlVTMRAwDgYDVQQIEwdBcml6b25hMRMwEQYDVQQHEwpTY290dHNkYWxlMSUw
IwYDVQQKExxTdGFyZmllbGQgVGVjaG5vbG9naWVzLCBJbmMuMTIwMAYDVQQDEylT
dGFyZmllbGQgUm9vdCBDZXJ0aWZpY2F0ZSBBdXRob3JpdHkgLSBHMjAeFw0yMjA2
MjIwMDAwMDBaFw0zMjA2MjEyMzU5NTlaMEUxCzAJBgNVBAYTAlVTMRIwEAYDVQQK
EwlDZXJ0YWlubHkxIjAgBgNVBAMTGUNlcnRhaW5seSBJbnRlcm1lZGlhdGUgUjEw
ggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAwggEKAoIBAQCW0khmsa1kAMrw6Q6kPsiZ
6LfWXQcpcDnu1+Ql7+FYYyBKT3zFSsjx+ZTI2yRG2sFOwbBMchtQf5MGUoQfNznR
ANlqUNXdWlMrkso93JburzqBEoNGy8utK0TNnepMbb1yc4YuXk/nMRZaBPA2Lh8u
twUG3vMvNQHsliV48CQ+4CJutM34rvI9AfJeI2CkcxBUlCyYatGcA12nvCr7dGdy
EKeG5G4XyBak48571FtQqNqkSkCQlqmv93LVoOHqzEQKcJWw8zPxZc0dnORZVmgL
l3Ws/QltCsIf6OTyQOfGHi81ehr6P4j1KQ56MfgWcqBqdeIANxVcb0ZVVb3SiEhT
AgMBAAGjggFHMIIBQzASBgNVHRMBAf8ECDAGAQH/AgEAMA4GA1UdDwEB/wQEAwIB
hjAdBgNVHSUEFjAUBggrBgEFBQcDAQYIKwYBBQUHAwIwHQYDVR0OBBYEFL2Xnd+h
2BslmeMMBAaJZBLXZSTHMB8GA1UdIwQYMBaAFHwMMh+n2TB/xH1oo2Kooc6rB1sn
MF4GCCsGAQUFBwEBBFIwUDBOBggrBgEFBQcwAoZCaHR0cDovL2NlcnRpZmljYXRl
cy5zdGFyZmllbGR0ZWNoLmNvbS9yZXBvc2l0b3J5L3Nmcm9vdC1nMi5jcnQuY2Vy
MDsGA1UdHwQ0MDIwMKAuoCyGKmh0dHA6Ly9jcmwuc3RhcmZpZWxkdGVjaC5jb20v
c2Zyb290LWcyLmNybDAhBgNVHSAEGjAYMAgGBmeBDAECATAMBgorBgEEAYOGGQEB
MA0GCSqGSIb3DQEBCwUAA4IBAQBosoh/lcTPBVC36SxIqjmdnuKwHs4SUDa/o5+y
AJ22DaZDIFMJS+LLhslCVPAO9lQ5LR0AviC8atueKWOxPUw5aNDodEpIe988xSNa
LSuPXsAB93FJ5v2BxdCiDHlIZbJPAOVQAo+rP2WgaTcDFX6g6LvK1b/RS9kL+rCB
OebvFIbOmhfErkXjR7F6p759ftTQ23tT1qoTgegkySRgugEp0mtveWq87UIsGgdI
e3UVWONiA9l3hTmxRyHkaYLlBzDdVPt4MIUkFrxZAz/8ebh+x2KNfAO6Mxi/vdS0
9NEqn0ekjRmQK5UvHXoBNHVvZ1VrbMv6hlIMCt++bfb6UBoK
-----END CERTIFICATE-----
"""

    def setUp(self) -> None:
        self._orig_env = dict(os.environ)
        self._tmp = tempfile.TemporaryDirectory()
        for name in ('APPWRITE_CA_FILE', 'APPWRITE_CA_BUNDLE', 'APPWRITE_TLS_INSECURE'):
            os.environ.pop(name, None)
        os.environ['APPWRITE_ENDPOINT'] = 'https://cloud.appwrite.io/v1'
        os.environ['APPWRITE_PROJECT_ID'] = 'test-project'

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def test_default_context_verifies_and_custom_ca_is_added(self) -> None:
        base = appwrite.ssl_context()
        self.assertEqual(base.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(base.check_hostname)
        base_ca_count = base.cert_store_stats()['x509']

        ca_path = Path(self._tmp.name) / 'extra-ca.pem'
        ca_path.write_text(self.EXTRA_CA_PEM, encoding='ascii')
        os.environ['APPWRITE_CA_FILE'] = str(ca_path)

        ctx = appwrite.ssl_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(ctx.cert_store_stats()['x509'], base_ca_count + 1)

    def test_tls_insecure_opt_in_disables_verification(self) -> None:
        os.environ['APPWRITE_TLS_INSECURE'] = '1'
        ctx = appwrite.ssl_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_NONE)
        self.assertFalse(ctx.check_hostname)

    def test_invalid_ca_file_reports_config_error(self) -> None:
        os.environ['APPWRITE_CA_FILE'] = str(Path(self._tmp.name) / 'missing.pem')
        with self.assertRaises(appwrite.AppwriteError) as ctx:
            appwrite.ssl_context()
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn('APPWRITE_CA_FILE', ctx.exception.message)

    def test_request_passes_context_and_explains_certificate_failure(self) -> None:
        with mock.patch('urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{}'
            appwrite.get_account('session-secret')
            kwargs = urlopen.call_args.kwargs
            self.assertEqual(kwargs['context'].verify_mode, ssl.CERT_REQUIRED)

            urlopen.side_effect = urllib.error.URLError(
                ssl.SSLCertVerificationError(
                    1,
                    '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: '
                    'unable to get local issuer certificate (_ssl.c:1087)',
                )
            )
            with self.assertRaises(appwrite.AppwriteError) as ctx:
                appwrite.get_account('session-secret')
            self.assertEqual(ctx.exception.status, 503)
            self.assertIn('TLS certificate verification failed', ctx.exception.message)
            self.assertIn('APPWRITE_CA_FILE', ctx.exception.message)
            self.assertIn('APPWRITE_TLS_INSECURE=1', ctx.exception.message)


if __name__ == '__main__':
    unittest.main()
