"""Minimal Appwrite Auth REST client (stdlib only, no SDK dependency).

Appwrite is the authoritative identity provider for SolidFlow CAD Studio:
email/password accounts, sessions, profile fields, and admin role labels all
live in Appwrite. This module speaks the Appwrite v1 HTTP API directly so the
desktop server and PyInstaller bundles work without extra Python packages.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_ENDPOINT = 'https://cloud.appwrite.io/v1'
DEFAULT_ADMIN_LABEL = 'admin'
APPWRITE_ID_RE = __import__('re').compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
_TIMEOUT_S = 15.0


class AppwriteError(Exception):
    """Structured error returned by the Appwrite HTTP API."""

    def __init__(self, status: int, message: str, code: int = 0, appwrite_type: str = ''):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.code = int(code or 0)
        self.type = str(appwrite_type or '')


def endpoint() -> str:
    return (os.environ.get('APPWRITE_ENDPOINT') or DEFAULT_ENDPOINT).strip().rstrip('/') or DEFAULT_ENDPOINT


def project_id() -> str:
    return (os.environ.get('APPWRITE_PROJECT_ID') or '').strip()


def api_key() -> str:
    return (os.environ.get('APPWRITE_API_KEY') or '').strip()


def admin_label() -> str:
    return (os.environ.get('APPWRITE_ADMIN_LABEL') or DEFAULT_ADMIN_LABEL).strip() or DEFAULT_ADMIN_LABEL


def configured() -> bool:
    return bool(project_id())


def admin_api_configured() -> bool:
    return configured() and bool(api_key())


def unique_id() -> str:
    """Tell Appwrite to generate a unique identifier server-side."""
    return 'unique()'


def _request(
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    session: str | None = None,
    use_key: bool = False,
    query: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not configured():
        raise AppwriteError(503, 'Appwrite Auth is not configured. Set APPWRITE_PROJECT_ID.')
    url = f'{endpoint()}{path}'
    if query:
        url += '?' + urllib.parse.urlencode(query)
    headers = {
        'X-Appwrite-Project': project_id(),
        'Accept': 'application/json',
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if session:
        headers['X-Appwrite-Session'] = str(session)
    if use_key:
        key = api_key()
        if not key:
            raise AppwriteError(503, 'Appwrite server API key is not configured. Set APPWRITE_API_KEY.')
        headers['X-Appwrite-Key'] = key
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            return json.loads(raw) if raw.strip().startswith('{') else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode('utf-8', errors='replace')
        try:
            body = json.loads(raw) if raw.strip().startswith('{') else {}
        except ValueError:
            body = {}
        message = str(body.get('message') or raw.strip()[:200] or 'Appwrite request failed.')
        raise AppwriteError(err.code, message, int(body.get('code') or 0), str(body.get('type') or '')) from err
    except urllib.error.URLError as err:
        raise AppwriteError(503, f'Could not reach Appwrite: {err.reason}') from err
    except (TimeoutError, OSError) as err:
        raise AppwriteError(503, f'Could not reach Appwrite: {err}') from err
    except ValueError as err:
        raise AppwriteError(502, 'Invalid response from Appwrite.') from err


# ---------------------------------------------------------------------------
# Account (session-authenticated / public) endpoints
# ---------------------------------------------------------------------------

def create_account(*, email: str, password: str, name: str = '', user_id: str | None = None) -> dict[str, Any]:
    payload = {
        'userId': user_id or 'unique()',
        'email': email,
        'password': password,
        'name': name or email.split('@', 1)[0],
    }
    return _request('POST', '/account', payload=payload)


def create_email_password_session(email: str, password: str) -> dict[str, Any]:
    """Create an Appwrite session using email + password.

    Appwrite 1.5+/1.6 uses ``POST /account/sessions/email``; older self-hosted
    servers use ``POST /account/sessions``. Fall back on 404 so both work.
    """
    payload = {'email': email, 'password': password}
    try:
        return _request('POST', '/account/sessions/email', payload=payload)
    except AppwriteError as exc:
        if exc.status != 404:
            raise
        return _request('POST', '/account/sessions', payload=payload)


def get_account(session: str) -> dict[str, Any]:
    return _request('GET', '/account', session=session)


def delete_session(session: str, session_id: str) -> dict[str, Any]:
    return _request('DELETE', f'/account/sessions/{urllib.parse.quote(session_id, safe="")}', session=session)


def delete_sessions(session: str) -> dict[str, Any]:
    return _request('DELETE', '/account/sessions', session=session)


def update_name(name: str, session: str) -> dict[str, Any]:
    return _request('PATCH', '/account/name', payload={'name': name}, session=session)


def update_prefs(prefs: dict[str, Any], session: str) -> dict[str, Any]:
    return _request('PATCH', '/account/prefs', payload={'prefs': prefs}, session=session)


# ---------------------------------------------------------------------------
# Users (server API key) endpoints
# ---------------------------------------------------------------------------

def get_user(user_id: str) -> dict[str, Any]:
    return _request('GET', f'/users/{urllib.parse.quote(user_id, safe="")}', use_key=True)


def list_users(*, limit: int = 100, search: str = '', cursor: str = '') -> list[dict[str, Any]]:
    query: dict[str, Any] = {'limit': min(max(int(limit), 1), 100)}
    if search:
        query['search'] = search
    if cursor:
        query['cursor'] = cursor
    data = _request('GET', '/users', use_key=True, query=query)
    return list(data.get('users') or [])


def create_user(*, email: str, password: str, name: str = '', user_id: str | None = None) -> dict[str, Any]:
    payload = {
        'userId': user_id or unique_id(),
        'email': email,
        'password': password,
        'name': name or email.split('@', 1)[0],
    }
    return _request('POST', '/users', payload=payload, use_key=True)


def update_user(user_id: str, *, name: str | None = None, email: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if name is not None:
        payload['name'] = name
    if email is not None:
        payload['email'] = email
    if not payload:
        return get_user(user_id)
    return _request('PATCH', f'/users/{urllib.parse.quote(user_id, safe="")}', payload=payload, use_key=True)


def update_labels(user_id: str, labels: list[str]) -> dict[str, Any]:
    clean = list(dict.fromkeys(str(x).strip() for x in labels if str(x).strip()))
    return _request('PUT', f'/users/{urllib.parse.quote(user_id, safe="")}/labels', payload={'labels': clean}, use_key=True)


def update_status(user_id: str, status: str) -> dict[str, Any]:
    clean = str(status or '').strip().lower()
    if clean not in ('active', 'blocked', 'disabled'):
        raise ValueError('Appwrite status must be active, blocked, or disabled.')
    return _request('PATCH', f'/users/{urllib.parse.quote(user_id, safe="")}/status', payload={'status': clean}, use_key=True)


def update_password(user_id: str, password: str) -> dict[str, Any]:
    return _request('PATCH', f'/users/{urllib.parse.quote(user_id, safe="")}/password', payload={'password': password}, use_key=True)


def list_user_sessions(user_id: str) -> list[dict[str, Any]]:
    data = _request('GET', f'/users/{urllib.parse.quote(user_id, safe="")}/sessions', use_key=True)
    return list(data.get('sessions') or [])


def delete_user_sessions(user_id: str) -> dict[str, Any]:
    return _request('DELETE', f'/users/{urllib.parse.quote(user_id, safe="")}/sessions', use_key=True)


def delete_user_session(user_id: str, session_id: str) -> dict[str, Any]:
    uid = urllib.parse.quote(user_id, safe='')
    sid = urllib.parse.quote(session_id, safe='')
    return _request('DELETE', f'/users/{uid}/sessions/{sid}', use_key=True)


def delete_user(user_id: str) -> dict[str, Any]:
    return _request('DELETE', f'/users/{urllib.parse.quote(user_id, safe="")}', use_key=True)


# ---------------------------------------------------------------------------
# Helpers for mapping Appwrite user objects to app roles/identities
# ---------------------------------------------------------------------------

def user_id_of(appwrite_user: dict[str, Any]) -> str:
    return str(appwrite_user.get('$id') or appwrite_user.get('id') or '').strip()


def is_admin_user(appwrite_user: dict[str, Any]) -> bool:
    labels = appwrite_user.get('labels') or []
    return admin_label() in [str(x).strip().lower() for x in labels]


def is_active_user(appwrite_user: dict[str, Any]) -> bool:
    status = str(appwrite_user.get('status') or 'active').strip().lower()
    return status == 'active' and not bool(appwrite_user.get('disabled'))


def username_of(appwrite_user: dict[str, Any]) -> str:
    """Derive a stable display username from the Appwrite account."""
    email = str(appwrite_user.get('email') or '').strip()
    if '@' in email:
        return email.split('@', 1)[0].lower()
    name = str(appwrite_user.get('name') or '').strip().lower()
    return name or user_id_of(appwrite_user)


def display_name_of(appwrite_user: dict[str, Any]) -> str:
    name = str(appwrite_user.get('name') or '').strip()
    return name[:80] or username_of(appwrite_user)
