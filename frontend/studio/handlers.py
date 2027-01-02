"""HTTP server and request routing for the SolidFlow CAD Studio workbench."""

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn

from . import admin_api, agent_api, analytics_pdf, appwrite, appwrite_db as db, auth, build_runner, builds, config, history, kernels, preview, sessions


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # Avoid Windows SO_REUSEADDR allowing two servers to bind to port 8080 simultaneously
    allow_reuse_address = (os.name != 'nt')


def _is_loopback_host(hostname):
    h = str(hostname or '').strip().lower().strip('[]')
    return h in ('127.0.0.1', 'localhost', '::1')


def _allowed_hosts():
    raw = os.environ.get('CAD_STUDIO_ALLOWED_HOSTS', '')
    return {
        h.strip().lower().strip('[]').split(':', 1)[0]
        for h in raw.split(',')
        if h.strip() and h.strip() != '*'
    }


def _allowed_origins():
    raw = os.environ.get('CAD_STUDIO_ALLOWED_ORIGINS', '')
    return {o.strip().rstrip('/') for o in raw.split(',') if o.strip() and o.strip() != '*'}


def _is_allowed_host(hostname):
    h = str(hostname or '').strip().lower().strip('[]')
    return _is_loopback_host(h) or (h in _allowed_hosts())


def _is_allowed_local_origin(origin):
    if not origin:
        return True
    try:
        parsed = urllib.parse.urlparse(origin)
        if parsed.scheme not in ('http', 'https'):
            return False
        if _is_loopback_host(parsed.hostname):
            return True
        norm = f'{parsed.scheme}://{parsed.netloc}'.rstrip('/')
        return norm in _allowed_origins()
    except Exception:
        return False


_STATIC_ALLOWED_EXTS = {'.html', '.css', '.js', '.mjs', '.png', '.jpg', '.jpeg', '.svg', '.ico', '.woff2'}


def _is_safe_static_relpath(raw_path):
    decoded = raw_path
    for _ in range(4):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if '\x00' in decoded or '\\' in decoded:
        return None
    low = decoded.lower()
    parts = [p for p in low.split('/') if p]
    if not parts:
        return 'index.html'
    if any(p in ('.', '..') or p.startswith('.') or p.endswith(('.', ' ')) or p == '__pycache__' for p in parts):
        return None
    if parts[0] == 'studio' or low.endswith(('.py', '.pyc', '.pyo')):
        return None
    if parts[0] not in ('css', 'js', 'index.html'):
        return None
    rel = '/'.join(p for p in decoded.split('/') if p)
    if Path(rel).suffix.lower() not in _STATIC_ALLOWED_EXTS:
        return None
    return rel


class CADStudioHandler(SimpleHTTPRequestHandler):
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        '.js': 'application/javascript; charset=utf-8',
        '.mjs': 'application/javascript; charset=utf-8',
        '.css': 'text/css; charset=utf-8',
        '.json': 'application/json; charset=utf-8',
        '.svg': 'image/svg+xml',
    }

    def __init__(self, *args, **kwargs):
        self._cache_control_sent = False
        super().__init__(*args, directory=str(config.ROOT_DIR), **kwargs)

    def send_header(self, keyword, value):
        if str(keyword).lower() == 'cache-control':
            self._cache_control_sent = True
        super().send_header(keyword, value)

    def end_headers(self):
        req_path = urllib.parse.urlparse(getattr(self, 'path', '') or '').path.lower()
        if not getattr(self, '_cache_control_sent', False) and (
            req_path in ('', '/') or req_path.endswith(('.html', '.js', '.mjs', '.css'))
        ):
            super().send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
        self._cache_control_sent = False
        super().end_headers()

    def _cors_origin(self):
        origin = str(self.headers.get('Origin') or '').strip()
        if origin and _is_allowed_local_origin(origin):
            return origin
        return None

    def _send_cors_headers(self):
        origin = self._cors_origin()
        if origin:
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Access-Control-Allow-Credentials', 'true')
            self.send_header('Vary', 'Origin')

    def _require_local_request(self):
        host_hdr = str(self.headers.get('Host') or '').strip()
        if host_hdr:
            host_only = host_hdr.split(']', 1)[0].lstrip('[') if host_hdr.startswith('[') else host_hdr.split(':', 1)[0]
            if not _is_allowed_host(host_only):
                self.send_json({'ok': False, 'error': 'Forbidden Host header'}, 403)
                return False
        origin = str(self.headers.get('Origin') or '').strip()
        if origin and not _is_allowed_local_origin(origin):
            self.send_json({'ok': False, 'error': 'Cross-origin request blocked'}, 403)
            return False
        return True

    def _require_local_desktop_mode(self):
        if config.is_hosted_mode():
            self.send_json({'ok': False, 'error': 'This endpoint is disabled in hosted mode.'}, 403)
            return False
        return True

    def _readyz_payload(self):
        def _writable(path):
            try:
                p = Path(path)
                p.mkdir(parents=True, exist_ok=True)
                probe = p / f'.readyz_{uuid.uuid4().hex[:8]}'
                probe.write_bytes(b'ok')
                probe.unlink(missing_ok=True)
                return True
            except OSError:
                return False

        out_ok = _writable(sessions._output_dir())
        up_ok = _writable(sessions._uploads_dir())
        aw_auth_ok = appwrite.configured()
        aw_db_ok = appwrite.db_configured()
        sc_ok = bool(config.find_solidcraft_cli())
        ready = out_ok and up_ok and aw_auth_ok and aw_db_ok and sc_ok
        return (200 if ready else 503), {
            'ok': ready,
            'status': 'ready' if ready else 'degraded',
            'mode': 'hosted' if config.is_hosted_mode() else 'local',
            'checks': {
                'storage_output': out_ok,
                'storage_uploads': up_ok,
                'appwrite_auth_configured': aw_auth_ok,
                'appwrite_db_configured': aw_db_ok,
                'solidcraft_cli_found': sc_ok,
            },
        }

    def do_OPTIONS(self):
        parsed = urllib.parse.urlparse(self.path)
        if agent_api.dispatch(self, 'OPTIONS', parsed):
            return
        if not self._require_local_request():
            return
        self.send_response(200)
        self._send_cors_headers()
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.end_headers()

    def _auth_user(self):
        try:
            return auth.require_user(self)
        except auth.AuthError as exc:
            self.send_json({'ok': False, 'error': exc.message}, exc.status)
            return None

    def _auth_admin(self):
        try:
            return auth.require_admin(self)
        except auth.AuthError as exc:
            self.send_json({'ok': False, 'error': exc.message}, exc.status)
            return None

    def _check_job_access(self, user, job_id):
        result = auth.check_job_access(user, job_id)
        if result == 'ok':
            return True
        if result == 'unavailable':
            self.send_json({'ok': False, 'error': 'Appwrite Database is unavailable or not configured.'}, 503)
            return False
        self.send_json({'ok': False, 'error': 'Forbidden: session belongs to another user.'}, 403)
        return False

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if agent_api.dispatch(self, 'GET', parsed):
            return
        if admin_api.dispatch(self, 'GET', parsed):
            return
        path = parsed.path

        if path == '/healthz':
            self.send_json({'ok': True, 'status': 'alive'})
            return
        if path == '/readyz':
            code, payload = self._readyz_payload()
            self.send_json(payload, code)
            return

        if path in ('/admin', '/admin.html'):
            user = auth.get_current_user(self)
            if not user:
                self.send_response(302)
                self.send_header('Location', '/?next=/admin')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            if user.get('role') != 'admin':
                self.send_response(302)
                self.send_header('Location', '/')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                return
            admin_file = config.ROOT_DIR / 'admin.html'
            if admin_file.is_file():
                data = admin_file.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404, 'admin.html not found')
            return
        if path == '/api/auth/status':
            self.send_json(auth.auth_status_payload(self))
        elif path == '/api/admin/usage/summary':
            if not self._auth_admin():
                return
            qs = urllib.parse.parse_qs(parsed.query)
            date_from = (qs.get('from', [''])[0] or '').strip() or None
            date_to = (qs.get('to', [''])[0] or '').strip() or None
            summary_rows = db.get_admin_usage_summary(date_from=date_from, date_to=date_to)
            self.send_json({'ok': True, 'users': auth.attach_appwrite_roles(summary_rows)})
        elif re.fullmatch(r'/api/admin/usage/users/[A-Za-z0-9._-]{1,64}/sessions', path):
            if not self._auth_admin():
                return
            uid = path.split('/')[5]
            qs = urllib.parse.parse_qs(parsed.query)
            include_deleted = qs.get('include_deleted', ['1'])[0] not in ('0', 'false', 'no')
            target_user = db.get_user_by_id(uid)
            if not target_user:
                self.send_json({'ok': False, 'error': 'User not found'}, 404)
                return
            rows = db.list_working_sessions(user_id=uid, include_deleted=include_deleted, limit=500)
            self.send_json({
                'ok': True,
                'user': db.public_user_dict(target_user, role=auth.appwrite_role_for_user_id(uid)),
                'sessions': rows,
            })
        elif re.fullmatch(r'/api/admin/usage/sessions/[A-Za-z0-9._-]+/detail', path):
            if not self._auth_admin():
                return
            job_id = path.split('/')[5]
            if not config.SESSION_ID_RE.fullmatch(job_id):
                self.send_json({'ok': False, 'error': 'Invalid session id'}, 400)
                return
            ws = db.get_working_session(job_id)
            work_records = db.list_work_records(job_id=job_id, limit=50)
            job_dir = sessions._resolve_session_dir(job_id)
            if ws is None and job_dir is None and not work_records:
                self.send_json({'ok': False, 'error': 'Session not found'}, 404)
                return
            owner = db.get_user_by_id(ws['user_id']) if (ws and ws.get('user_id') is not None) else None
            runs = db.get_usage_events(job_id=job_id, limit=200)
            disk_details = None
            saved_details = None
            if job_dir is not None:
                summary = sessions._session_summary(job_dir)
                events, ver_logs, _meas_logs, _syn = history.load_effective_interactions(job_dir)
                disk_details = {
                    'prompt': summary.get('prompt') or '',
                    'part_name': summary.get('part_name') or '',
                    'volume_mm3': summary.get('volume_mm3'),
                    'body_count': summary.get('body_count'),
                    'closed': summary.get('closed'),
                    'features': summary.get('features'),
                    'model': summary.get('model') or '',
                    'drawings': summary.get('drawings') or [],
                    'outputs': summary.get('outputs') or [],
                    'failure_reason': summary.get('failure_reason') or '',
                    'review_summary': summary.get('review_summary') or '',
                    'analytics_pdf_url': f'/api/sessions/analytics_pdf?job_id={urllib.parse.quote(job_id)}',
                    'interactions': events[-50:],
                    'verification_count': len(ver_logs or []),
                }
            if work_records:
                latest = work_records[0]
                m = latest.get('metrics') or {}
                saved_details = {
                    'source': 'appwrite_work_records',
                    'record_id': latest.get('id'),
                    'prompt': latest.get('prompt_text') or '',
                    'part_name': latest.get('part_name') or '',
                    'volume_mm3': m.get('volume_mm3'),
                    'body_count': m.get('body_count'),
                    'closed': m.get('closed'),
                    'features': m.get('features'),
                    'model': latest.get('model') or '',
                    'drawings': [d.get('name') if isinstance(d, dict) else str(d) for d in (latest.get('drawings') or [])],
                    'outputs': latest.get('outputs') or [],
                    'failure_reason': '',
                    'review_summary': latest.get('validation_summary') or '',
                    'clarification_text': latest.get('clarification_text') or '',
                    'findings': latest.get('findings') or [],
                    'interactions': latest.get('interactions') or [],
                }
            self.send_json({
                'ok': True,
                'session': ws,
                'user': db.public_user_dict(owner, role=auth.appwrite_role_for_user_id(owner['id']) if owner else 'user'),
                'runs': runs,
                'work_records': work_records,
                'disk_details': disk_details,
                'saved_details': saved_details,
            })
        elif path == '/api/admin/users':
            if not self._auth_admin():
                return
            local_users = auth.attach_appwrite_roles(db.list_users())
            self.send_json({'ok': True, 'users': [db.public_user_dict(u, role=u['role']) for u in local_users]})
        elif path == '/api/status':
            if not self._auth_user():
                return
            self.handle_status()
        elif path == '/api/codex_options':
            if not self._auth_user():
                return
            self.handle_codex_options(parsed.query)
        elif path == '/api/api_options':
            if not self._auth_user():
                return
            self.handle_api_options(parsed.query)
        elif path == '/api/conversion':
            if not self._auth_user():
                return
            job_id = urllib.parse.parse_qs(parsed.query).get('id', [''])[0]
            job = config.pdf_cad.get_job(job_id) if re.fullmatch(r'[0-9a-f]{32}', job_id) else {}
            self.send_json(job if job else {'ok': False, 'error': 'Conversion job not found'}, 200 if job else 404)
        elif path == '/api/analyze':
            user = self._auth_user()
            if not user:
                return
            qs = urllib.parse.parse_qs(parsed.query)
            jid = (qs.get('job_id', [''])[0] or '').strip()
            if jid and not self._check_job_access(user, jid):
                return
            self.send_json(preview.analyze_drawing(parsed.query))
        elif path == '/api/preview_3d':
            if not self._auth_user():
                return
            self._send_binary_or_json(*preview.render_preview_3d_png(parsed.query), content_type='image/png')
        elif path == '/api/pdf_preview':
            if not self._auth_user():
                return
            self._send_binary_or_json(*preview.render_pdf_preview_png(parsed.query), content_type='image/png')
        elif path == '/api/open_folder':
            if not self._require_local_desktop_mode():
                return
            if not self._require_local_request():
                return
            if not self._auth_user():
                return
            self.handle_open_folder()
        elif path == '/api/resumable_jobs':
            user = self._auth_user()
            if not user:
                return
            is_admin = (user.get('role') == 'admin')
            items = []
            for session in sessions._scan_sessions(limit=200, user_id=user['id'], is_admin=is_admin):
                if not session.get('resumable'):
                    continue
                items.append({
                    'job_id': session['id'],
                    'status': session['status'],
                    'failure_reason': session.get('failure_reason', ''),
                    'model': session.get('model', ''),
                    'completed_outputs': session.get('completed_outputs') or [],
                    'has_partial': bool(session.get('partial')),
                    'updated_at': session.get('updated_at', ''),
                    'title': session.get('title', ''),
                })
            self.send_json({'ok': True, 'jobs': items[:8]})
        elif path == '/api/sessions':
            user = self._auth_user()
            if not user:
                return
            self.handle_sessions(parsed.query, user=user)
        elif path == '/api/sessions/history':
            user = self._auth_user()
            if not user:
                return
            jid = str(urllib.parse.parse_qs(parsed.query).get('job_id', [''])[0] or '').strip()
            if jid and not self._check_job_access(user, jid):
                return
            self.handle_session_history(parsed.query)
        elif path == '/api/sessions/analytics_pdf':
            user = self._auth_user()
            if not user:
                return
            jid = str(urllib.parse.parse_qs(parsed.query).get('job_id', [''])[0] or '').strip()
            if jid and not self._check_job_access(user, jid):
                return
            self.handle_session_analytics_pdf(parsed.query)
        elif path == '/api/stream_build':
            user = self._auth_user()
            if not user:
                return
            self.handle_stream_build(parsed.query, user=user)
        elif path.startswith('/output/'):
            rel_out = urllib.parse.unquote(path[len('/output/'):])
            if rel_out.lower().startswith('jobs/'):
                user = self._auth_user()
                if not user:
                    return
                parts = rel_out.split('/')
                if len(parts) >= 2 and parts[1] and not self._check_job_access(user, parts[1]):
                    return
            self._serve_output_file(rel_out)
        elif path.startswith('/uploads/'):
            self._serve_upload_file(urllib.parse.unquote(path[len('/uploads/'):]))
        elif path in ('/', '/index.html'):
            index_file = config.ROOT_DIR / 'index.html'
            if index_file.is_file():
                data = index_file.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404, 'index.html not found')
        else:
            # Explicit allowlist after iterative URL-decoding; never serve backend Python, dotfiles, or studio/.
            safe_rel = _is_safe_static_relpath(path)
            if not safe_rel:
                self.send_error(404, 'File not found')
                return
            root_resolved = config.ROOT_DIR.resolve()
            cand = (root_resolved / safe_rel).resolve()
            if not cand.is_relative_to(root_resolved) or not cand.is_file():
                self.send_error(404, 'File not found')
                return
            data = cand.read_bytes()
            ctype = self.guess_type(str(cand))
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if agent_api.dispatch(self, 'DELETE', parsed):
            return
        self.send_error(404, 'API endpoint not found')

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if agent_api.dispatch(self, 'POST', parsed):
            return
        path = parsed.path

        if not self._require_local_request():
            return
        if admin_api.dispatch(self, 'POST', parsed):
            return

        if path == '/api/auth/setup':
            try:
                data = self._read_json_body(max_bytes=16384)
                payload, cookie = auth.setup_first_admin(data, self)
                self.send_json(payload, 201, extra_headers={'Set-Cookie': cookie})
            except auth.AuthError as exc:
                self.send_json({'ok': False, 'error': exc.message}, exc.status)
            except ValueError as exc:
                self.send_json({'ok': False, 'error': str(exc)}, 400)
        elif path == '/api/auth/register':
            try:
                data = self._read_json_body(max_bytes=16384)
                payload, cookie = auth.register_user(data, self)
                self.send_json(payload, 201, extra_headers={'Set-Cookie': cookie})
            except auth.AuthError as exc:
                self.send_json({'ok': False, 'error': exc.message}, exc.status)
            except ValueError as exc:
                self.send_json({'ok': False, 'error': str(exc)}, 400)
        elif path == '/api/auth/login':
            try:
                data = self._read_json_body(max_bytes=16384)
                payload, cookie = auth.login_user(data, self)
                self.send_json(payload, 200, extra_headers={'Set-Cookie': cookie})
            except auth.AuthError as exc:
                self.send_json({'ok': False, 'error': exc.message}, exc.status)
            except ValueError as exc:
                self.send_json({'ok': False, 'error': str(exc)}, 400)
        elif path == '/api/auth/logout':
            payload, cookie = auth.logout_user(self)
            self.send_json(payload, 200, extra_headers={'Set-Cookie': cookie})
        elif path == '/api/admin/users':
            actor = self._auth_admin()
            if not actor:
                return
            try:
                data = self._read_json_body(max_bytes=16384)
                self.send_json(auth.admin_create_user(actor, data), 201)
            except auth.AuthError as exc:
                self.send_json({'ok': False, 'error': exc.message}, exc.status)
            except ValueError as exc:
                self.send_json({'ok': False, 'error': str(exc)}, 400)
        elif re.fullmatch(r'/api/admin/users/[A-Za-z0-9._-]{1,64}/update', path):
            actor = self._auth_admin()
            if not actor:
                return
            uid = path.split('/')[4]
            try:
                data = self._read_json_body(max_bytes=16384)
                self.send_json(auth.admin_update_user(actor, uid, data), 200)
            except auth.AuthError as exc:
                self.send_json({'ok': False, 'error': exc.message}, exc.status)
            except ValueError as exc:
                self.send_json({'ok': False, 'error': str(exc)}, 400)
        elif path == '/api/build':
            user = self._auth_user()
            if not user:
                return
            self.handle_build(user=user)
        elif path == '/api/convert':
            if not self._auth_user():
                return
            self.handle_convert()
        elif path == '/api/execute_raw':
            if not self._require_local_desktop_mode():
                return
            if not self._auth_user():
                return
            try:
                req = self._read_json_body()
            except ValueError as exc:
                self.send_json({'ok': False, 'error': str(exc)}, 400)
                return
            self.send_json(build_runner.execute_raw_code(req))
        elif path == '/api/test_opencode':
            if not self._require_local_desktop_mode():
                return
            if not self._auth_user():
                return
            self.handle_test_opencode()
        elif path == '/api/open_folder':
            if not self._require_local_desktop_mode():
                return
            if not self._auth_user():
                return
            self.handle_open_folder()
        elif path == '/api/upload':
            user = self._auth_user()
            if not user:
                return
            try:
                req = self._read_json_body(max_bytes=64 * 1024 * 1024)
            except ValueError as exc:
                self.send_json({'ok': False, 'error': str(exc)}, 400)
                return
            sid_upload = str(req.get('session_id') or '').strip()
            if sid_upload and not self._check_job_access(user, sid_upload):
                return
            status_code, payload = preview.process_uploads(req)
            self.send_json(payload, status_code)
        elif path == '/api/stop_build':
            if not self._auth_user():
                return
            self.handle_stop_build()
        elif path == '/api/sessions/create':
            user = self._auth_user()
            if not user:
                return
            self.handle_create_session(user=user)
        elif path == '/api/sessions/delete':
            user = self._auth_user()
            if not user:
                return
            self.handle_delete_session(user=user)
        elif path == '/api/sessions/open_folder':
            if not self._require_local_desktop_mode():
                return
            user = self._auth_user()
            if not user:
                return
            self.handle_open_session_folder(user=user)
        elif path == '/api/sessions/approve':
            user = self._auth_user()
            if not user:
                return
            self.handle_approve_session(user=user)
        elif path == '/api/sessions/clarify':
            user = self._auth_user()
            if not user:
                return
            self.handle_session_clarify(user=user)
        else:
            self.send_error(404, 'API endpoint not found')

    def _send_binary_or_json(self, status, body, headers, content_type):
        if isinstance(body, dict):
            self.send_json(body, status)
            return
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _serve_output_file(self, rel_name):
        output_dir = sessions._output_dir()
        target_file = (output_dir / rel_name).resolve()
        if not target_file.is_relative_to(output_dir.resolve()):
            self.send_error(403, 'Invalid output path')
            return
        if not (target_file.exists() and target_file.is_file()):
            self.send_error(404, f'File {rel_name} not found in output')
            return
        self.send_response(200)
        safe_dl = re.sub(r'[^A-Za-z0-9._-]+', '_', Path(rel_name).name).strip('._') or 'artifact'
        if rel_name.lower().endswith(('.step', '.stp')):
            self.send_header('Content-Type', 'application/step')
            self.send_header('Content-Disposition', f'attachment; filename="{safe_dl}"')
        elif rel_name.lower().endswith(('.sc', '.sldprt', '.sldasm')):
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Disposition', f'attachment; filename="{safe_dl}"')
        elif rel_name.lower().endswith('.png'):
            self.send_header('Content-Type', 'image/png')
        elif rel_name.lower().endswith(('.jpg', '.jpeg')):
            self.send_header('Content-Type', 'image/jpeg')
        elif rel_name.lower().endswith('.pdf'):
            self.send_header('Content-Type', 'application/pdf')
        elif rel_name.lower().endswith('.dxf'):
            self.send_header('Content-Type', 'application/dxf')
        elif rel_name.lower().endswith('.json'):
            self.send_header('Content-Type', 'application/json; charset=utf-8')
        else:
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(target_file.stat().st_size))
        self._send_cors_headers()
        self.end_headers()
        with open(target_file, 'rb') as f:
            shutil.copyfileobj(f, self.wfile)

    def _serve_upload_file(self, rel_name):
        uploads_dir = sessions._uploads_dir()
        target_file = (uploads_dir / rel_name).resolve()
        if not target_file.is_relative_to(uploads_dir.resolve()):
            self.send_error(403, 'Invalid upload path')
            return
        if not (target_file.exists() and target_file.is_file()):
            self.send_error(404, 'Uploaded file not found')
            return
        self.send_response(200)
        lower_rel = rel_name.lower()
        if lower_rel.endswith('.png'):
            self.send_header('Content-Type', 'image/png')
        elif lower_rel.endswith(('.jpg', '.jpeg')):
            self.send_header('Content-Type', 'image/jpeg')
        elif lower_rel.endswith('.pdf'):
            self.send_header('Content-Type', 'application/pdf')
        elif lower_rel.endswith('.svg'):
            safe_svg = re.sub(r'[^A-Za-z0-9._-]+', '_', Path(rel_name).name).strip('._') or 'image.svg'
            self.send_header('Content-Type', 'image/svg+xml')
            self.send_header('Content-Disposition', f'attachment; filename="{safe_svg}"')
        else:
            self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(target_file.stat().st_size))
        self._send_cors_headers()
        self.end_headers()
        with open(target_file, 'rb') as f:
            shutil.copyfileobj(f, self.wfile)

    def handle_codex_options(self, query=""):
        params = urllib.parse.parse_qs(query)
        force_refresh = params.get('refresh', ['0'])[0] in ('1', 'true', 'yes')
        if config.codex_acp_bridge:
            if os.environ.get('CAD_STUDIO_DEV_RELOAD', '').strip() == '1':
                importlib.reload(config.codex_acp_bridge)
            opts = config.codex_acp_bridge.list_codex_options(force_refresh=force_refresh)
            self.send_json({'ok': True, **opts})
        else:
            self.send_json({'ok': False, 'error': 'codex_acp_bridge not available'}, 500)

    def handle_api_options(self, query=""):
        params = urllib.parse.parse_qs(query)
        force_refresh = params.get('refresh', ['0'])[0] in ('1', 'true', 'yes')
        workspace_dir = sessions._workspace_dir()
        for _dotenv_candidate in (workspace_dir / '.env', config.ROOT_DIR / '.env'):
            config._load_dotenv_file(_dotenv_candidate)
        if config.api_agent_bridge:
            if os.environ.get('CAD_STUDIO_DEV_RELOAD', '').strip() == '1':
                importlib.reload(config.api_agent_bridge)
            opts = config.api_agent_bridge.list_api_models(force_refresh=force_refresh)
            self.send_json({'ok': True, **opts})
        else:
            self.send_json({'ok': False, 'error': 'api_agent_bridge not available'}, 500)

    def handle_status(self):
        sc_fn = config.server_attr('get_solidcraft_args', kernels.get_solidcraft_args)
        sw_fn = config.server_attr('get_solidworks_status', kernels.get_solidworks_status)
        _, solidcraft_live, _ = sc_fn()
        solidworks_status = sw_fn()
        opencode_live = builds.check_socket('127.0.0.1', 4096)
        codex_status = {'available': False, 'status': 'UNAVAILABLE'}
        if config.codex_acp_bridge:
            try:
                codex_status = config.codex_acp_bridge.get_codex_acp_status()
            except Exception:
                pass
        api_status = {'available': False, 'status': 'UNAVAILABLE'}
        if config.api_agent_bridge:
            try:
                api_status = config.api_agent_bridge.get_api_status()
            except Exception:
                pass

        data = {
            'pdf_conversion': {
                'configured': bool(os.environ.get('API_KEY') or os.environ.get('OPENAI_API_KEY')),
                'model': config.pdf_cad.MODEL,
                'solidcraft_cli': config.find_solidcraft_cli() or ''
            },
            'codex_acp': codex_status,
            'api_agent': api_status,
            'solidcraft': {
                'connected': solidcraft_live,
                'port': 27878,
                'host': '127.0.0.1',
                'status': 'ONLINE' if solidcraft_live else 'READY (MCP Engine)',
                'description': 'SolidCraft Desktop CAD Window' if solidcraft_live else 'SolidCraft Headless MCP Engine Active'
            },
            'solidworks': solidworks_status,
            'kernels': {
                'default': config.DEFAULT_KERNEL,
                'options': list(config.KERNELS),
                'available': [
                    kernel for kernel in config.KERNELS
                    if kernel == config.KERNEL_SOLIDCRAFT or solidworks_status.get('available')
                ],
            },
            'opencode': {
                'connected': opencode_live,
                'port': 4096,
                'host': '127.0.0.1',
                'status': 'ACTIVE' if opencode_live else 'STANDBY',
                'description': 'OpenCode Local Agent Bridge'
            },
            'chatgpt_bridge': {
                'available': True,
                'mode': 'Desktop Pro App / Paste & Execute Bridge',
                'description': 'Run ChatGPT Pro generated CAD scripts directly in SolidCraft'
            },
            'telemetry': {
                'active_agent': 'OpenCode / ChatGPT Pro Bridge',
                'speed': '1.0x',
                'ready_to_stream': True
            }
        }
        self.send_json(data)

    def handle_test_opencode(self):
        try:
            req = self._read_json_body()
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, 400)
            return
        host = str(req.get('host', '127.0.0.1') or '').strip()
        if not _is_loopback_host(host):
            self.send_json({'ok': False, 'error': 'Only loopback hosts (127.0.0.1, localhost, ::1) are allowed.'}, 400)
            return
        try:
            port = int(req.get('port', 4096))
        except (TypeError, ValueError):
            self.send_json({'ok': False, 'error': 'Invalid port number.'}, 400)
            return
        if not (1 <= port <= 65535):
            self.send_json({'ok': False, 'error': 'Port must be between 1 and 65535.'}, 400)
            return
        model = str(req.get('model', 'qwen2.5-coder-32b') or '')[:120]

        t0 = time.time()
        is_live = builds.check_socket(host, port, timeout=0.8)
        latency_ms = int((time.time() - t0) * 1000)
        msg = (
            f"Connected to live OpenCode agent at {host}:{port} ({latency_ms}ms)"
            if is_live
            else f"OpenCode socket configured on {host}:{port} (Bridge listener active)"
        )
        self.send_json({
            'ok': True,
            'is_live': is_live,
            'host': host,
            'port': port,
            'model': model,
            'latency_ms': latency_ms,
            'message': msg
        })

    def handle_convert(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            self.send_json({'ok': False, 'error': 'Invalid Content-Length header.'}, 400)
            return
        if length < 1 or length > 8192:
            self.send_json({'ok': False, 'error': 'Invalid request size.'}, 400)
            return
        try:
            req = json.loads(self.rfile.read(length).decode('utf-8'))
            filename = req.get('filename', '')
            if not isinstance(filename, str) or Path(filename).name != filename or not filename.lower().endswith('.pdf'):
                raise ValueError('Select an uploaded PDF.')
            uploads_dir = sessions._uploads_dir()
            pdf = (uploads_dir / filename).resolve()
            if not pdf.is_relative_to(uploads_dir.resolve()):
                raise ValueError('Invalid upload path.')
            config.pdf_cad.validate_pdf(pdf)
            cli = config.find_solidcraft_cli()
            if not cli:
                raise RuntimeError('SolidCraft CLI is not installed.')
            if not (os.environ.get('API_KEY') or os.environ.get('OPENAI_API_KEY')):
                raise RuntimeError('Set API_KEY and restart the web server to enable AI conversion.')
            job = config.pdf_cad.run_conversion(pdf, sessions._output_dir(), cli)
            self.send_json({'ok': True, **job}, 202)
        except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
            self.send_json({'ok': False, 'error': str(exc)}, 400)

    def handle_open_folder(self):
        output_dir = sessions._output_dir()
        try:
            if sys.platform == 'win32':
                os.startfile(str(output_dir))
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', str(output_dir)])
            else:
                subprocess.Popen(['xdg-open', str(output_dir)])
            self.send_json({'ok': True, 'path': str(output_dir)})
        except Exception as e:
            self.send_json({'ok': False, 'error': str(e)}, 500)

    def handle_build(self, user=None):
        try:
            req = self._read_json_body()
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, 400)
            return
        if user and req.get('session_id') and not self._check_job_access(user, str(req.get('session_id'))):
            return
        status_code, payload = build_runner.run_direct_build(req, user=user)
        self.send_json(payload, status_code)

    def _read_json_body(self, max_bytes=16 * 1024 * 1024):
        raw_len = self.headers.get('Content-Length', '0')
        try:
            content_length = int(raw_len)
        except (TypeError, ValueError):
            raise ValueError('Invalid Content-Length header.')
        if content_length < 0:
            raise ValueError('Invalid Content-Length header.')
        if content_length > max_bytes:
            raise ValueError(f'Request body exceeds {max_bytes // (1024 * 1024)} MB limit.')
        body = self.rfile.read(content_length) if content_length > 0 else b'{}'
        if not body:
            return {}
        try:
            data = json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError('Invalid JSON request body.') from exc
        if not isinstance(data, dict):
            raise ValueError('JSON request body must be an object.')
        return data

    def handle_sessions(self, query="", user=None):
        try:
            limit = int(urllib.parse.parse_qs(query).get('limit', ['50'])[0])
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 500))
        try:
            uid = user['id'] if user else None
            is_admin = (user.get('role') == 'admin') if user else True
            items = sessions._scan_sessions(
                limit=limit,
                user_id=uid,
                is_admin=is_admin,
                raise_on_db_error=(user is not None and not is_admin),
            )
            self.send_json({'ok': True, 'sessions': items, 'active_builds': len(builds._active_job_ids())})
        except appwrite.AppwriteError as exc:
            self.send_json({'ok': False, 'error': exc.message}, status=exc.status if exc.status >= 400 else 503)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_create_session(self, user=None):
        try:
            data = self._read_json_body()
            name = str(data.get('name') or '').strip()
            engine = str(data.get('engine') or '').strip().lower()
            backend = str(data.get('backend') or data.get('kernel') or '').strip().lower()
            session = sessions._create_session(name, engine=engine, backend=backend, user_id=user['id'] if user else None)
            self.send_json({'ok': True, 'session': session})
        except appwrite.AppwriteError as exc:
            self.send_json({'ok': False, 'error': exc.message}, status=exc.status if exc.status >= 400 else 503)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_delete_session(self, user=None):
        try:
            data = self._read_json_body()
            job_id = str(data.get('job_id') or '').strip()
            if not job_id:
                self.send_json({'ok': False, 'error': 'job_id is required'}, status=400)
                return
            if user and not self._check_job_access(user, job_id):
                return
            result = sessions._delete_session(job_id)
            self.send_json(result, status=200 if result.get('ok') else 400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_approve_session(self, user=None):
        try:
            data = self._read_json_body()
            job_id = str(data.get('job_id') or '').strip()
            if user and job_id and not self._check_job_access(user, job_id):
                return
            status_code, payload = sessions.approve_session(job_id, user=user)
            self.send_json(payload, status=status_code)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_session_history(self, query=""):
        try:
            job_id = str(urllib.parse.parse_qs(query).get('job_id', [''])[0] or '').strip()
            status_code, payload = history.session_history_payload(job_id)
            self.send_json(payload, status=status_code)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_session_analytics_pdf(self, query=""):
        try:
            job_id = str(urllib.parse.parse_qs(query).get('job_id', [''])[0] or '').strip()
            status_code, payload, filename = analytics_pdf.build_measurement_analytics_pdf(job_id)
            if status_code != 200:
                self.send_json(payload if isinstance(payload, dict) else {'ok': False, 'error': 'PDF export failed'}, status=status_code)
                return
            pdf_bytes = bytes(payload)
            self.send_response(200)
            self.send_header('Content-Type', 'application/pdf')
            self.send_header('Content-Disposition', f'attachment; filename="{filename or "measurement_analytics.pdf"}"')
            self.send_header('Content-Length', str(len(pdf_bytes)))
            self.send_header('Cache-Control', 'no-store')
            self._send_cors_headers()
            self.end_headers()
            self.wfile.write(pdf_bytes)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_session_clarify(self, user=None):
        try:
            data = self._read_json_body()
            jid = str(data.get('job_id') or '').strip()
            if user and jid and not self._check_job_access(user, jid):
                return
            status_code, payload = history.record_user_clarification(data, user=user)
            self.send_json(payload, status=status_code)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_open_session_folder(self, user=None):
        try:
            data = self._read_json_body()
            jid = str(data.get('job_id') or '').strip()
            if user and jid and not self._check_job_access(user, jid):
                return
            target = sessions._resolve_session_dir(jid)
            if target is None:
                self.send_json({'ok': False, 'error': 'Unknown session'}, status=404)
                return
            if sys.platform == 'win32':
                os.startfile(str(target))
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', str(target)])
            else:
                subprocess.Popen(['xdg-open', str(target)])
            self.send_json({'ok': True, 'path': str(target)})
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_stop_build(self):
        try:
            data = self._read_json_body()
            build_id = (data.get('build_id') or '').strip() or None
            stopped = builds._stop_active_build(build_id)
            self.send_json({'ok': True, 'stopped': stopped, 'build_id': build_id})
        except Exception as e:
            self.send_json({'ok': False, 'error': str(e)}, status=500)

    def handle_stream_build(self, query, user=None):
        params = urllib.parse.parse_qs(query)
        sid_check = (params.get('session_id', [''])[0] or '').strip()
        if user and sid_check and not self._check_job_access(user, sid_check):
            return
        res_check = (params.get('resume_job', [''])[0] or '').strip()
        if user and res_check and not self._check_job_access(user, res_check):
            return
        try:
            speed = float(params.get('speed', ['1.0'])[0])
        except (TypeError, ValueError):
            speed = 1.0
        if not (speed == speed and 0.1 <= speed <= 10.0):
            speed = 1.0
        model = str((params.get('model', [''])[0] or '')).strip()
        reasoning = params.get('reasoning', ['high'])[0]
        fast_mode = params.get('fast_mode', ['off'])[0]
        verify_phase_raw = params.get('verify_phase', ['1'])[0]
        verify_phase = str(verify_phase_raw).strip().lower() not in ('0', 'false', 'no', 'off')
        prompt = params.get('prompt', [''])[0]
        filename = params.get('filename', [''])[0]
        filenames_raw = params.get('filenames', [''])[0]
        selected_filenames = sessions._parse_selected_filenames(filename, filenames_raw)
        custom_code = params.get('custom_code', [''])[0]
        engine = params.get('engine', ['local'])[0].strip().lower()
        try:
            kernel = kernels.normalize_kernel(
                params.get('kernel', [''])[0] or params.get('backend', [''])[0]
            )
            kernel_error = ''
        except ValueError as exc:
            kernel = config.DEFAULT_KERNEL
            kernel_error = str(exc)
        resume_job = (params.get('resume_job', [''])[0] or '').strip()
        session_name = (params.get('session_name', [''])[0] or '').strip()[:80]
        session_id = (params.get('session_id', [''])[0] or '').strip()
        build_id = (params.get('build_id', [''])[0] or '').strip() or str(uuid.uuid4())[:12]
        cancel_event = builds._register_build(build_id, metadata={
            'job_id': session_id or resume_job or None,
            'user_id': user['id'] if user else None,
            'username': user.get('username', '') if user else '',
            'display_name': user.get('display_name', '') if user else '',
            'session_name': session_name,
            'engine': engine,
            'kernel': kernel,
            'model': model,
        })

        selected_filenames = build_runner._auto_detect_selected(selected_filenames, prompt, 'stream')
        primary_filename = selected_filenames[0] if selected_filenames else ''

        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self._send_cors_headers()
        self.end_headers()

        emit_lock = threading.Lock()
        client_disconnected = threading.Event()

        def emit(event_type, data):
            if client_disconnected.is_set():
                return
            with emit_lock:
                if client_disconnected.is_set():
                    return
                try:
                    if event_type == 'heartbeat':
                        self.wfile.write(b": keepalive\n\n")
                    else:
                        payload = json.dumps({'type': event_type, **data})
                        self.wfile.write(f"data: {payload}\n\n".encode('utf-8'))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
                    client_disconnected.set()
                    cancel_event.set()
                    threading.Thread(target=builds._stop_active_build, args=(build_id,), daemon=True).start()
                except Exception:
                    pass

        try:
            emit('started', {'build_id': build_id, 'engine': engine, 'backend': kernel})
            if kernel_error:
                emit('log', {'text': f'[KERNEL] {kernel_error}', 'level': 'warning'})
                emit('complete', {'ok': False, 'error': kernel_error, 'backend': kernel})
                return
            build_runner.run_stream_build(
                speed=speed,
                model=model,
                reasoning=reasoning,
                fast_mode=fast_mode,
                verify_phase=verify_phase,
                prompt=prompt,
                primary_filename=primary_filename,
                selected_filenames=selected_filenames,
                custom_code=custom_code,
                engine=engine,
                kernel=kernel,
                resume_job=resume_job,
                session_name=session_name,
                session_id=session_id,
                build_id=build_id,
                cancel_event=cancel_event,
                emit=emit,
                user=user,
            )
        except Exception as exc:
            emit('log', {'text': f'[ERROR] Unexpected build error: {exc}', 'level': 'warning'})
            emit('complete', {'ok': False, 'error': str(exc), 'backend': kernel})
        finally:
            builds._unregister_build(build_id)

    def send_json(self, data, status=200, extra_headers=None):
        content = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(content)))
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(content)


def _open_browser_when_ready(url, health_url, timeout_s=30):
    """Open the web UI once the local server is responding (best-effort)."""
    import threading
    import time
    import urllib.request
    import webbrowser

    def _worker():
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(health_url, timeout=2) as resp:
                    if 200 <= resp.status < 300:
                        webbrowser.open(url)
                        return
            except Exception:
                pass
            time.sleep(0.3)

    threading.Thread(target=_worker, daemon=True).start()


def main():
    try:
        auth.bootstrap_env_admin()
    except Exception as exc:
        print(f"[WARN] Admin bootstrap skipped: {exc}", flush=True)
    raw_port = os.environ.get('CAD_STUDIO_PORT', '').strip()
    try:
        port = int(raw_port) if raw_port else 8080
    except ValueError:
        port = 8080
    if not (1 <= port <= 65535):
        port = 8080
    host = os.environ.get('CAD_STUDIO_HOST', '127.0.0.1')
    server_address = (host, port)
    httpd = ThreadedHTTPServer(server_address, CADStudioHandler)
    display_host = 'localhost' if host in ('127.0.0.1', '0.0.0.0', '::', 'localhost') else host
    url = f"http://{display_host}:{port}"
    print("\n=======================================================")
    print(" SOLIDFLOW CAD STUDIO - WITH CHATGPT PRO BRIDGE")
    print(f" Web Studio:    {url}")
    print(" OpenCode:      http://127.0.0.1:4096 (Active)")
    print(" SolidCraft:    127.0.0.1:27878 / Headless Engine")
    print(" ChatGPT Pro:   Desktop App / Paste & Execute Enabled")
    print(" Theme:         Minimal Off-White & Cherry Red")
    print("=======================================================\n", flush=True)
    no_browser = str(os.environ.get('CAD_STUDIO_NO_BROWSER', '')).strip().lower()
    if no_browser not in ('1', 'true', 'yes', 'on'):
        _open_browser_when_ready(url, f"{url}/healthz")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping studio...")
        httpd.server_close()
