"""Minimal Appwrite Auth REST client (stdlib only, no SDK dependency).

Appwrite is the authoritative identity provider for SolidFlow CAD Studio:
email/password accounts, sessions, profile fields, and admin role labels all
live in Appwrite. This module speaks the Appwrite v1 HTTP API directly so the
desktop server and PyInstaller bundles work without extra Python packages.
"""

from __future__ import annotations

import http.cookies
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_ENDPOINT = 'https://cloud.appwrite.io/v1'
DEFAULT_ADMIN_LABEL = 'admin'
DEFAULT_USER_AGENT = 'SolidFlow-CAD-Studio/1.0'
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


def ca_bundle() -> str:
    """Optional extra CA bundle (PEM) trusted in addition to system roots."""
    return (os.environ.get('APPWRITE_CA_FILE') or os.environ.get('APPWRITE_CA_BUNDLE') or '').strip()


def tls_insecure() -> bool:
    """Opt-in escape hatch for hosts with a TLS-inspecting proxy and no CA bundle."""
    return (os.environ.get('APPWRITE_TLS_INSECURE') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def ssl_context() -> ssl.SSLContext:
    """Build the TLS context used for Appwrite requests.

    System root CAs are always trusted. ``APPWRITE_CA_FILE`` adds an extra CA
    bundle (useful for corporate proxies, self-hosted Appwrite, or a server
    whose intermediate chain is not trusted by the local OS store).
    ``APPWRITE_TLS_INSECURE=1`` disables certificate verification; it is meant
    only for local troubleshooting and should never be used in production.
    """
    if tls_insecure():
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context()
    bundle = ca_bundle()
    if bundle:
        try:
            ctx.load_verify_locations(cafile=bundle)
        except (OSError, ssl.SSLError) as err:
            raise AppwriteError(503, f'Could not load APPWRITE_CA_FILE "{bundle}": {err}') from err
    return ctx


def unique_id() -> str:
    """Tell Appwrite to generate a unique identifier server-side."""
    return 'unique()'


def _session_secret_from_headers(headers: Any, body: dict[str, Any]) -> dict[str, Any]:
    """Recover the session secret when Appwrite sends it via headers.

    Appwrite Cloud creates sessions with ``POST /account/sessions/email`` (and
    legacy ``POST /account/sessions``) and returns the session object in the
    JSON body without ``secret``; the secret is delivered in
    ``X-Fallback-Cookies`` and ``Set-Cookie`` instead. Self-hosted fakes and
    older servers still include ``secret`` in the body, which takes precedence.
    """
    if body.get('secret'):
        return body
    secret = ''
    fallback = headers.get('X-Fallback-Cookies') or ''
    if fallback:
        try:
            cookies = json.loads(fallback)
        except ValueError:
            cookies = {}
        if isinstance(cookies, dict):
            for name, value in cookies.items():
                if str(name).startswith('a_session_') and value:
                    secret = str(value)
                    break
    if not secret and headers.get('Set-Cookie'):
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(headers.get('Set-Cookie'))
        except http.cookies.CookieError:
            pass
        for morsel in jar.values():
            if morsel.key.startswith('a_session_') and morsel.value:
                secret = morsel.value
                break
    if secret:
        body = dict(body)
        body['secret'] = secret
    return body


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
        'User-Agent': DEFAULT_USER_AGENT,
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
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S, context=ssl_context()) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            body = json.loads(raw) if raw.strip().startswith('{') else {}
            if method.upper() == 'POST' and '/sessions' in path and not use_key:
                body = _session_secret_from_headers(resp.headers, body)
            return body
    except AppwriteError:
        raise
    except urllib.error.HTTPError as err:
        raw = err.read().decode('utf-8', errors='replace')
        try:
            body = json.loads(raw) if raw.strip().startswith('{') else {}
        except ValueError:
            body = {}
        message = str(body.get('message') or body.get('detail') or body.get('title') or raw.strip()[:200] or 'Appwrite request failed.')
        raise AppwriteError(err.code, message, int(body.get('code') or 0), str(body.get('type') or '')) from err
    except urllib.error.URLError as err:
        if isinstance(err.reason, ssl.SSLCertVerificationError):
            raise AppwriteError(
                503,
                f'Could not reach Appwrite: TLS certificate verification failed ({err.reason}). '
                'Install the server CA in the system trust store or set APPWRITE_CA_FILE to a PEM CA bundle. '
                'For local troubleshooting only, APPWRITE_TLS_INSECURE=1 disables verification.',
            ) from err
        raise AppwriteError(503, f'Could not reach Appwrite: {err.reason}') from err
    except (TimeoutError, OSError) as err:
        if isinstance(err, ssl.SSLCertVerificationError):
            raise AppwriteError(
                503,
                f'Could not reach Appwrite: TLS certificate verification failed ({err}). '
                'Install the server CA in the system trust store or set APPWRITE_CA_FILE to a PEM CA bundle. '
                'For local troubleshooting only, APPWRITE_TLS_INSECURE=1 disables verification.',
            ) from err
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


def list_all_users(*, page_size: int = 100) -> list[dict[str, Any]]:
    """Fetch every Appwrite user (paginated)."""
    out: list[dict[str, Any]] = []
    cursor = ''
    limit = min(max(int(page_size), 1), 100)
    while True:
        batch = list_users(limit=limit, cursor=cursor)
        out.extend(batch)
        if len(batch) < limit:
            break
        next_cursor = str(batch[-1].get('$id') or '') if batch else ''
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return out


def has_admin_user() -> bool:
    """True when at least one Appwrite user carries the admin label."""
    cursor = ''
    while True:
        batch = list_users(limit=100, cursor=cursor)
        if any(is_admin_user(u) for u in batch):
            return True
        if len(batch) < 100:
            return False
        next_cursor = str(batch[-1].get('$id') or '') if batch else ''
        if not next_cursor or next_cursor == cursor:
            return False
        cursor = next_cursor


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
    # Appwrite Cloud may return status as a boolean (true/false) instead of 'active'/'blocked'.
    status = appwrite_user.get('status', 'active')
    if isinstance(status, bool):
        return status and not bool(appwrite_user.get('disabled'))
    clean = str(status or 'active').strip().lower()
    return clean == 'active' and not bool(appwrite_user.get('disabled'))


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
