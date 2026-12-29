"""In-process fake Appwrite v1 Auth server for integration tests."""

from __future__ import annotations

import json
import secrets
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse


def _iso(dt: datetime) -> str:
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


class FakeAppwriteState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.users: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.counter = 0

    def next_id(self, prefix: str) -> str:
        self.counter += 1
        return f'{prefix}_{self.counter:04d}_{secrets.token_hex(3)}'

    def public_user(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            '$id': row['$id'],
            'name': row['name'],
            'email': row['email'],
            'status': row['status'],
            'labels': list(row['labels']),
            'emailVerification': False,
            'registration': row['registration'],
        }


class _FakeHandler(BaseHTTPRequestHandler):
    state: FakeAppwriteState
    project_id: str
    api_key: str

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: Any) -> None:
        raw = json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _error(self, status: int, message: str, code: int = 0, etype: str = 'general') -> None:
        self._send(status, {'message': message, 'code': code, 'type': etype})

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get('Content-Length') or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return {}

    def _check_project(self) -> bool:
        if self.headers.get('X-Appwrite-Project') != self.project_id:
            self._error(401, 'Missing or invalid project ID', 401, 'project_invalid')
            return False
        return True

    def _check_key(self) -> bool:
        if self.headers.get('X-Appwrite-Key') != self.api_key:
            self._error(401, 'Missing or invalid API key', 401, 'user_unauthorized')
            return False
        return True

    def _session_user(self) -> dict[str, Any] | None:
        secret = self.headers.get('X-Appwrite-Session') or ''
        with self.state.lock:
            sess = self.state.sessions.get(secret)
            if not sess:
                self._error(401, 'Invalid session', 401, 'user_unauthorized')
                return None
            user = self.state.users.get(sess['userId'])
            if not user:
                self._error(401, 'Invalid session', 401, 'user_unauthorized')
                return None
            return user

    def _find_by_email(self, email: str) -> dict[str, Any] | None:
        clean = str(email or '').strip().lower()
        for row in self.state.users.values():
            if row['email'].lower() == clean:
                return row
        return None

    def _create_user(self, payload: dict[str, Any], status: int = 201) -> None:
        email = str(payload.get('email') or '').strip().lower()
        password = str(payload.get('password') or '')
        if '@' not in email or len(password) < 8:
            self._error(400, 'Invalid email or password', 400, 'user_invalid')
            return
        with self.state.lock:
            if self._find_by_email(email):
                self._error(409, 'Account with the same email already exists', 409, 'user_already_exists')
                return
            uid = str(payload.get('userId') or '').strip()
            if uid == 'unique()' or not uid:
                uid = self.state.next_id('usr')
            elif uid in self.state.users:
                self._error(409, 'User ID already exists', 409, 'user_already_exists')
                return
            now = _iso(datetime.now(timezone.utc))
            row = {
                '$id': uid,
                'name': str(payload.get('name') or email.split('@', 1)[0]),
                'email': email,
                'password': password,
                'labels': [],
                'status': 'active',
                'registration': now,
            }
            self.state.users[uid] = row
            self._send(status, self.state.public_user(row))

    def _create_session(self, payload: dict[str, Any]) -> None:
        email = str(payload.get('email') or '').strip().lower()
        password = str(payload.get('password') or '')
        with self.state.lock:
            user = self._find_by_email(email)
            if not user or user['password'] != password:
                self._error(401, 'Invalid credentials', 401, 'user_invalid_credentials')
                return
            if user['status'] != 'active':
                self._error(403, 'User is blocked', 403, 'user_blocked')
                return
            secret = f'appwrite_secret_{secrets.token_urlsafe(24)}'
            sid = self.state.next_id('sess')
            self.state.sessions[secret] = {
                '$id': sid,
                'userId': user['$id'],
                'secret': secret,
                'expire': _iso(datetime.now(timezone.utc) + timedelta(days=30)),
            }
            self._send(201, self.state.sessions[secret])

    def do_GET(self) -> None:
        if not self._check_project():
            return
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip('/').split('/') if p]
        # /v1/account
        if parts == ['v1', 'account']:
            user = self._session_user()
            if user:
                self._send(200, self.state.public_user(user))
            return
        # /v1/users or /v1/users/{id} or /v1/users/{id}/sessions
        if len(parts) >= 2 and parts[:2] == ['v1', 'users']:
            if not self._check_key():
                return
            if len(parts) == 2:
                qs = parse_qs(parsed.query)
                search = (qs.get('search', [''])[0] or '').strip().lower()
                cursor = (qs.get('cursor', [''])[0] or '').strip()
                limit = min(int(qs.get('limit', ['100'])[0] or 100), 100)
                with self.state.lock:
                    matched = [
                        u for u in self.state.users.values()
                        if not search or search in str(u.get('email') or '').lower() or search in str(u.get('name') or '').lower()
                    ]
                    if cursor:
                        idx = next((i for i, u in enumerate(matched) if u['$id'] == cursor), None)
                        if idx is not None:
                            matched = matched[idx + 1:]
                    rows = [self.state.public_user(u) for u in matched[:limit]]
                    total = len(matched)
                self._send(200, {'total': total, 'users': rows})
                return
            uid = parts[2]
            with self.state.lock:
                user = self.state.users.get(uid)
                if not user:
                    self._error(404, 'User not found', 404, 'user_not_found')
                    return
                if len(parts) == 3:
                    self._send(200, self.state.public_user(user))
                    return
                if len(parts) == 4 and parts[3] == 'sessions':
                    sessions = [s for s in self.state.sessions.values() if s['userId'] == uid]
                    self._send(200, {'total': len(sessions), 'sessions': sessions})
                    return
            self._error(404, 'Not found', 404, 'general')
            return
        self._error(404, 'Not found', 404, 'general')

    def do_POST(self) -> None:
        if not self._check_project():
            return
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip('/').split('/') if p]
        body = self._body()
        if parts == ['v1', 'account']:
            self._create_user(body)
            return
        if parts in (['v1', 'account', 'sessions'], ['v1', 'account', 'sessions', 'email']):
            self._create_session(body)
            return
        if parts == ['v1', 'users']:
            if not self._check_key():
                return
            self._create_user(body)
            return
        self._error(404, 'Not found', 404, 'general')

    def do_PUT(self) -> None:
        if not self._check_project() or not self._check_key():
            return
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip('/').split('/') if p]
        body = self._body()
        if len(parts) == 4 and parts[:2] == ['v1', 'users'] and parts[3] == 'labels':
            with self.state.lock:
                user = self.state.users.get(parts[2])
                if not user:
                    self._error(404, 'User not found', 404, 'user_not_found')
                    return
                user['labels'] = [str(x) for x in (body.get('labels') or [])]
                self._send(200, self.state.public_user(user))
                return
        self._error(404, 'Not found', 404, 'general')

    def do_PATCH(self) -> None:
        if not self._check_project() or not self._check_key():
            return
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip('/').split('/') if p]
        body = self._body()
        if len(parts) == 3 and parts[:2] == ['v1', 'users']:
            with self.state.lock:
                user = self.state.users.get(parts[2])
                if not user:
                    self._error(404, 'User not found', 404, 'user_not_found')
                    return
                if 'name' in body:
                    user['name'] = str(body['name'])
                if 'email' in body:
                    user['email'] = str(body['email']).strip().lower()
                self._send(200, self.state.public_user(user))
                return
        if len(parts) == 4 and parts[:2] == ['v1', 'users']:
            with self.state.lock:
                user = self.state.users.get(parts[2])
                if not user:
                    self._error(404, 'User not found', 404, 'user_not_found')
                    return
                if parts[3] == 'status':
                    user['status'] = str(body.get('status') or 'active')
                elif parts[3] == 'password':
                    user['password'] = str(body.get('password') or '')
                    for key in [k for k, s in self.state.sessions.items() if s['userId'] == user['$id']]:
                        self.state.sessions.pop(key, None)
                else:
                    self._error(404, 'Not found', 404, 'general')
                    return
                self._send(200, self.state.public_user(user))
                return
        self._error(404, 'Not found', 404, 'general')

    def do_DELETE(self) -> None:
        if not self._check_project():
            return
        parsed = urlparse(self.path)
        parts = [unquote(p) for p in parsed.path.strip('/').split('/') if p]
        if parts == ['v1', 'account', 'sessions']:
            user = self._session_user()
            if user:
                secret = self.headers.get('X-Appwrite-Session') or ''
                with self.state.lock:
                    for key in [k for k, s in self.state.sessions.items() if s['userId'] == user['$id'] and k == secret]:
                        self.state.sessions.pop(key, None)
                    self._send(204, {})
            return
        if len(parts) == 4 and parts[:2] == ['v1', 'account', 'sessions']:
            user = self._session_user()
            if user:
                sid = parts[3]
                with self.state.lock:
                    for key in [k for k, s in self.state.sessions.items() if s['userId'] == user['$id'] and s['$id'] == sid]:
                        self.state.sessions.pop(key, None)
                    self._send(204, {})
            return
        if len(parts) >= 4 and parts[:2] == ['v1', 'users']:
            if not self._check_key():
                return
            uid = parts[2]
            with self.state.lock:
                if uid not in self.state.users:
                    self._error(404, 'User not found', 404, 'user_not_found')
                    return
                if len(parts) == 4 and parts[3] == 'sessions':
                    for key in [k for k, s in self.state.sessions.items() if s['userId'] == uid]:
                        self.state.sessions.pop(key, None)
                    self._send(204, {})
                    return
                if len(parts) == 5 and parts[3] == 'sessions':
                    sid = parts[4]
                    for key in [k for k, s in self.state.sessions.items() if s['userId'] == uid and s['$id'] == sid]:
                        self.state.sessions.pop(key, None)
                    self._send(204, {})
                    return
        self._error(404, 'Not found', 404, 'general')


class FakeAppwriteServer:
    """Context manager hosting the fake Appwrite REST API on a local port."""

    def __init__(self, project_id: str = 'test-project', api_key: str = 'test-api-key') -> None:
        self.project_id = project_id
        self.api_key = api_key
        self.state = FakeAppwriteState()
        handler = type('_BoundFakeHandler', (_FakeHandler,), {
            'state': self.state,
            'project_id': project_id,
            'api_key': api_key,
        })
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f'http://127.0.0.1:{self.port}/v1'
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> 'FakeAppwriteServer':
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
