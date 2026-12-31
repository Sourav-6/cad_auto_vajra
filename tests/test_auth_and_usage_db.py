"""Integration & unit tests for Appwrite-only Auth, Databases, admin-only work_records, and TLS."""

from __future__ import annotations

import http.cookiejar
import json
import os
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
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import server  # noqa: E402
from appwrite_fake import FakeAppwriteServer  # noqa: E402
from studio import appwrite, appwrite_db, auth, builds, history, sessions  # noqa: E402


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


def _bootstrap_fake_db(aw: FakeAppwriteServer, db_id: str = 'cad_studio') -> None:
    appwrite.create_database(db_id, 'CAD Studio')
    for col in ('working_sessions', 'token_usage_events', 'work_records', 'audit_logs'):
        appwrite.create_collection(col, col, permissions=[], document_security=False, db_id=db_id)


class AppwriteAuthAndWorkRecordsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.jobs_dir = self.tmp_root / 'jobs'
        self.uploads_dir = self.tmp_root / 'uploads'
        self.output_dir = self.tmp_root / 'output'
        self.jobs_dir.mkdir(parents=True)
        self.uploads_dir.mkdir(parents=True)
        self.output_dir.mkdir(parents=True)

        self.aw = FakeAppwriteServer()
        self.aw.__enter__()

        self._orig_env = dict(os.environ)
        os.environ['APPWRITE_ENDPOINT'] = self.aw.base_url
        os.environ['APPWRITE_PROJECT_ID'] = self.aw.project_id
        os.environ['APPWRITE_API_KEY'] = self.aw.api_key
        os.environ['APPWRITE_DATABASE_ID'] = 'cad_studio'
        os.environ['APPWRITE_ADMIN_LABEL'] = 'admin'
        _bootstrap_fake_db(self.aw, 'cad_studio')

        auth._cache_clear()
        auth._FAILED_LOGINS.clear()
        appwrite_db.reset_cache()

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
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        auth._cache_clear()
        appwrite_db.reset_cache()
        for p in reversed(self._patches):
            p.stop()
        self.aw.__exit__(None, None, None)
        os.environ.clear()
        os.environ.update(self._orig_env)
        self._tmp.cleanup()

    def test_appwrite_only_work_records_admin_isolation_and_delete_retention(self) -> None:
        anon = _HttpClient(self.base, follow_redirects=False)
        st, _, status_data = anon.request('/api/auth/status')
        self.assertEqual(st, 200)
        self.assertEqual(status_data['auth_provider'], 'appwrite')
        self.assertEqual(status_data['db_provider'], 'appwrite')
        self.assertTrue(status_data['needs_setup'])

        # Admin setup (role stored exclusively in Appwrite labels).
        admin = _HttpClient(self.base, follow_redirects=False)
        st, hdrs, adm = admin.request('/api/auth/setup', method='POST', body={
            'email': 'mgr@example.com',
            'display_name': 'Manager One',
            'password': 'ManagerPassword!1',
        })
        self.assertEqual(st, 201)
        self.assertEqual(adm['user']['role'], 'admin')
        self.assertIn('HttpOnly', hdrs.get('Set-Cookie', ''))

        # Second setup blocked.
        st, _, _ = anon.request('/api/auth/setup', method='POST', body={
            'email': 'evil@example.com',
            'password': 'EvilPassword!1',
        })
        self.assertEqual(st, 403)

        # User self-signup (always role='user').
        alice = _HttpClient(self.base, follow_redirects=False)
        st, _, reg = alice.request('/api/auth/register', method='POST', body={
            'email': 'alice@example.com',
            'display_name': 'Alice',
            'password': 'AlicePassword!1',
            'role': 'admin',
        })
        self.assertEqual(st, 201)
        self.assertEqual(reg['user']['role'], 'user')
        alice_id = reg['user']['id']

        # Alice creates a session and completes a build + clarification + approval.
        st, _, sa = alice.request('/api/sessions/create', method='POST', body={
            'name': "=CMD|'/C calc'!A0",
            'engine': 'codex',
        })
        self.assertEqual(st, 200)
        job_id = sa['session']['id']
        jdir = self.jobs_dir / job_id
        (jdir / 'inputs').mkdir(parents=True, exist_ok=True)
        (jdir / 'inputs' / 'bracket.pdf').write_bytes(b'%PDF-1.4 test')
        (jdir / 'bracket.step').write_text('STEP-DATA', encoding='utf-8')

        tracker = history.BuildHistoryTracker(
            engine='codex',
            model='gpt-6.2-astra',
            kernel='solidcraft',
            prompt='Build a 100x60x10 mounting bracket with 4x M8 holes',
            user_id=alice_id,
            username='alice',
            display_name='Alice',
            run_id='run_aw_1',
            session_name="=CMD|'/C calc'!A0",
        )
        tracker.set_job_dir(jdir)
        completion = {
            'ok': True,
            'part_name': 'Mounting Bracket',
            'volume_mm3': 57955.0,
            'body_count': 1,
            'closed': True,
            'features': 6,
            'elapsed_s': 12.4,
            'usage': {'total_tokens': 3200, 'input_tokens': 2200, 'cached_tokens': 400, 'output_tokens': 1000},
        }
        tracker.record_completion(completion)

        # Idempotent retry must NOT double-count tokens or duplicate work_records.
        appwrite_db.record_token_usage(
            idempotency_key=f'run_aw_1:{job_id}',
            job_id=job_id,
            user_id=alice_id,
            usage={'total_tokens': 3200},
        )
        appwrite_db.record_work_detail(
            idempotency_key=f'run_aw_1:{job_id}',
            job_id=job_id,
            user_id=alice_id,
            session_name='dup',
        )

        # Clarification & approval also recorded in work_records.
        st, _, _ = alice.request('/api/sessions/clarify', method='POST', body={
            'job_id': job_id,
            'action': 'submitted',
            'doubt_text': 'Confirm fillet radius',
            'response_text': 'Use R2 on outer corners',
        })
        self.assertEqual(st, 200)
        st, _, _ = alice.request('/api/sessions/approve', method='POST', body={'job_id': job_id})
        self.assertEqual(st, 200)

        # Strict admin-only visibility: Alice CANNOT access work-records endpoints even for her own work!
        for ep in (
            '/api/admin/work-records',
            f'/api/admin/users/{alice_id}/work-records',
            '/api/admin/export/work-records.csv',
            '/api/admin/overview',
            '/api/admin/system',
        ):
            st_anon, _, _ = anon.request(ep)
            st_usr, _, _ = alice.request(ep)
            self.assertEqual(st_anon, 401, f'Expected 401 anon on {ep}')
            self.assertEqual(st_usr, 403, f'Expected 403 user on {ep}')

        # Regular /api/sessions never leaks admin work_records payloads.
        st, _, my_sess = alice.request('/api/sessions')
        self.assertEqual(st, 200)
        self.assertNotIn('work_records', json.dumps(my_sess))

        # Admin sees all 3 work records (build + clarify + approve).
        st, _, wr_list = admin.request('/api/admin/work-records')
        self.assertEqual(st, 200)
        self.assertEqual(wr_list['total'], 3)
        build_rec = next(r for r in wr_list['records'] if r['event_type'] == 'build')
        self.assertEqual(build_rec['part_name'], 'Mounting Bracket')
        self.assertIn('100x60x10', build_rec['prompt_text'])
        self.assertEqual(build_rec['metrics']['volume_mm3'], 57955.0)
        self.assertEqual(build_rec['total_tokens'], 3200)
        self.assertEqual(build_rec['drawings'][0]['name'], 'bracket.pdf')

        # Single work record endpoint blocked for Alice, allowed for Admin.
        st, _, _ = alice.request(f"/api/admin/work-records/{build_rec['id']}")
        self.assertEqual(st, 403)
        st, _, wr_one = admin.request(f"/api/admin/work-records/{build_rec['id']}")
        self.assertEqual(st, 200)
        self.assertTrue(wr_one['has_local_files'])

        # CSV export neutralizes formula injection.
        st, hdrs, csv_text = admin.request('/api/admin/export/work-records.csv')
        self.assertEqual(st, 200)
        self.assertIn('text/csv', hdrs.get('Content-Type', ''))
        self.assertEqual(hdrs.get('X-Content-Type-Options'), 'nosniff')
        self.assertIn("'=CMD", csv_text)

        # Soft-deleting Alice's session removes local folder, but Admin STILL sees full saved work details!
        st, _, del_res = alice.request('/api/sessions/delete', method='POST', body={'job_id': job_id})
        self.assertEqual(st, 200)
        self.assertTrue(del_res['ok'])

        st, _, det = admin.request(f'/api/admin/usage/sessions/{job_id}/detail')
        self.assertEqual(st, 200)
        self.assertIsNone(det['disk_details'])
        self.assertIsNotNone(det['saved_details'])
        self.assertEqual(det['saved_details']['source'], 'appwrite_work_records')
        self.assertEqual(det['runs'][0]['total_tokens'], 3200)

        # System info reports Appwrite Database health.
        st, _, sys_info = admin.request('/api/admin/system')
        self.assertEqual(st, 200)
        self.assertEqual(sys_info['database']['provider'], 'appwrite')
        self.assertTrue(sys_info['database']['healthy'])

        # Active Appwrite Auth sessions list & single revoke.
        st, _, logins = admin.request('/api/admin/auth_sessions')
        self.assertEqual(st, 200)
        alice_logins = [s for s in logins['sessions'] if s['user_id'] == alice_id]
        self.assertEqual(len(alice_logins), 1)
        st, _, rev = admin.request(
            f"/api/admin/auth_sessions/{alice_logins[0]['id']}/revoke",
            method='POST',
            body={'user_id': alice_id},
        )
        self.assertEqual(st, 200)
        self.assertTrue(rev['revoked'])
        st, _, _ = alice.request('/api/sessions')
        self.assertEqual(st, 401)

    def test_fail_closed_when_database_id_missing(self) -> None:
        os.environ.pop('APPWRITE_DATABASE_ID', None)
        with self.assertRaises(appwrite.AppwriteError) as ctx:
            appwrite_db.list_work_records()
        self.assertEqual(ctx.exception.status, 503)

    def test_build_self_cancel_guard(self) -> None:
        c1 = builds._register_build('old_b', {'job_id': 'job_guard'})
        c2 = builds._register_build('new_b', {'job_id': 'job_guard'})
        try:
            self.assertIn('job_guard', builds._active_job_ids(exclude_build_id='new_b'))
            self.assertEqual(builds._stop_active_builds_for_job('job_guard', exclude_build_id='new_b'), 1)
            self.assertTrue(c1.is_set())
            self.assertFalse(c2.is_set())
        finally:
            builds._unregister_build('old_b')
            builds._unregister_build('new_b')


class AppwriteTlsTests(unittest.TestCase):
    """TLS trust configuration and actionable certificate-error reporting."""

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
