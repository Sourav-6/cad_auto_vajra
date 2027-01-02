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
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_ENDPOINT = 'https://cloud.appwrite.io/v1'
DEFAULT_ADMIN_LABEL = 'admin'
DEFAULT_USER_AGENT = 'SolidFlow-CAD-Studio/1.0'
DEFAULT_DATABASE_ID = 'cad_studio'
DEFAULT_COLLECTIONS = {
    'working_sessions': 'working_sessions',
    'token_usage_events': 'token_usage_events',
    'work_records': 'work_records',
    'audit_logs': 'audit_logs',
}
APPWRITE_ID_RE = __import__('re').compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
_TIMEOUT_S = 15.0
_DB_MODE_LOCK = threading.RLock()
_DB_MODE_CACHE: dict[tuple[str, str, str], str] = {}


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


def database_id() -> str:
    return (os.environ.get('APPWRITE_DATABASE_ID') or DEFAULT_DATABASE_ID).strip() or DEFAULT_DATABASE_ID


def db_configured() -> bool:
    return admin_api_configured() and bool((os.environ.get('APPWRITE_DATABASE_ID') or '').strip())


def collection_id(name: str) -> str:
    default = DEFAULT_COLLECTIONS.get(name, name)
    env_key = f'APPWRITE_COLLECTION_{name.upper()}'
    return (os.environ.get(env_key) or default).strip() or default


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
    # Also trust Mozilla's certifi CA bundle (bundled into CadStudio.exe) so fresh
    # Windows PCs that have not run automatic root updates still verify Appwrite TLS.
    try:
        import certifi
        c_path = certifi.where()
        if c_path and os.path.isfile(c_path):
            ctx.load_verify_locations(cafile=c_path)
    except Exception:
        pass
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
        url += '?' + urllib.parse.urlencode(query, doseq=True)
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


# ---------------------------------------------------------------------------
# Query builders (Appwrite 1.5+ / 2.x JSON query format)
# ---------------------------------------------------------------------------

def q_equal(attribute: str, values: Any) -> str:
    vals = list(values) if isinstance(values, (list, tuple)) else [values]
    return json.dumps({'method': 'equal', 'attribute': attribute, 'values': vals})


def q_not_equal(attribute: str, values: Any) -> str:
    vals = list(values) if isinstance(values, (list, tuple)) else [values]
    return json.dumps({'method': 'notEqual', 'attribute': attribute, 'values': vals})


def q_gte(attribute: str, value: Any) -> str:
    return json.dumps({'method': 'greaterThanEqual', 'attribute': attribute, 'values': [value]})


def q_lte(attribute: str, value: Any) -> str:
    return json.dumps({'method': 'lessThanEqual', 'attribute': attribute, 'values': [value]})


def q_order_desc(attribute: str) -> str:
    return json.dumps({'method': 'orderDesc', 'attribute': attribute})


def q_order_asc(attribute: str) -> str:
    return json.dumps({'method': 'orderAsc', 'attribute': attribute})


def q_limit(limit: int) -> str:
    return json.dumps({'method': 'limit', 'values': [max(1, min(int(limit), 100))]})


def q_offset(offset: int) -> str:
    return json.dumps({'method': 'offset', 'values': [max(0, int(offset))]})


def q_cursor_after(document_id: str) -> str:
    return json.dumps({'method': 'cursorAfter', 'values': [str(document_id)]})


# ---------------------------------------------------------------------------
# Databases / TablesDB REST helpers (server API key only — zero browser access)
# ---------------------------------------------------------------------------

def reset_db_mode_cache() -> None:
    with _DB_MODE_LOCK:
        _DB_MODE_CACHE.clear()


def _db_mode_setting() -> str:
    raw = (os.environ.get('APPWRITE_DB_MODE') or 'auto').strip().lower()
    if raw in ('tablesdb', 'tables', 'table'):
        return 'tablesdb'
    if raw in ('databases', 'database', 'collections', 'documents'):
        return 'databases'
    return 'auto'


def db_is_tablesdb(db_id: str | None = None) -> bool:
    """Return True when the target database uses Appwrite 2.x TablesDB endpoints."""
    setting = _db_mode_setting()
    if setting == 'tablesdb':
        return True
    if setting == 'databases':
        return False
    did = db_id or database_id()
    cache_key = (endpoint(), project_id(), did)
    with _DB_MODE_LOCK:
        cached = _DB_MODE_CACHE.get(cache_key)
    if cached:
        return cached == 'tablesdb'
    mode = 'databases'
    try:
        info = _request('GET', f'/databases/{urllib.parse.quote(did, safe="")}', use_key=True)
        if str(info.get('type') or '').strip().lower() == 'tablesdb':
            mode = 'tablesdb'
    except AppwriteError as exc:
        if exc.status == 404:
            try:
                _request('GET', f'/tablesdb/{urllib.parse.quote(did, safe="")}', use_key=True)
                mode = 'tablesdb'
            except AppwriteError:
                return False
        else:
            # Don't cache transient auth/network errors.
            raise
    with _DB_MODE_LOCK:
        _DB_MODE_CACHE[cache_key] = mode
    return mode == 'tablesdb'


def _db_base(db_id: str | None = None, *, tablesdb: bool | None = None) -> str:
    did = urllib.parse.quote(db_id or database_id(), safe='')
    use_tables = db_is_tablesdb(db_id) if tablesdb is None else bool(tablesdb)
    prefix = '/tablesdb' if use_tables else '/databases'
    return f'{prefix}/{did}'


def _col_base(col_id: str, db_id: str | None = None, *, tablesdb: bool | None = None) -> str:
    cid = urllib.parse.quote(col_id, safe='')
    use_tables = db_is_tablesdb(db_id) if tablesdb is None else bool(tablesdb)
    segment = 'tables' if use_tables else 'collections'
    return f'{_db_base(db_id, tablesdb=use_tables)}/{segment}/{cid}'


def create_database(db_id: str, name: str) -> dict[str, Any]:
    use_tables = _db_mode_setting() == 'tablesdb'
    if use_tables:
        return _request('POST', '/tablesdb', payload={'databaseId': db_id, 'name': name, 'enabled': True}, use_key=True)
    return _request('POST', '/databases', payload={'databaseId': db_id, 'name': name, 'enabled': True}, use_key=True)


def get_database(db_id: str | None = None) -> dict[str, Any]:
    did = urllib.parse.quote(db_id or database_id(), safe='')
    if _db_mode_setting() == 'tablesdb':
        return _request('GET', f'/tablesdb/{did}', use_key=True)
    info = _request('GET', f'/databases/{did}', use_key=True)
    if _db_mode_setting() == 'auto':
        cache_key = (endpoint(), project_id(), db_id or database_id())
        mode = 'tablesdb' if str(info.get('type') or '').strip().lower() == 'tablesdb' else 'databases'
        with _DB_MODE_LOCK:
            _DB_MODE_CACHE[cache_key] = mode
    return info


def create_collection(
    col_id: str,
    name: str,
    *,
    permissions: list[str] | None = None,
    document_security: bool = False,
    db_id: str | None = None,
) -> dict[str, Any]:
    # Default permissions=[] enforces server-API-key-only access (no Role.any/Role.users).
    use_tables = db_is_tablesdb(db_id)
    if use_tables:
        return _request(
            'POST',
            f'{_db_base(db_id, tablesdb=True)}/tables',
            payload={
                'tableId': col_id,
                'name': name,
                'permissions': list(permissions or []),
                'rowSecurity': bool(document_security),
                'enabled': True,
            },
            use_key=True,
        )
    return _request(
        'POST',
        f'{_db_base(db_id, tablesdb=False)}/collections',
        payload={
            'collectionId': col_id,
            'name': name,
            'permissions': list(permissions or []),
            'documentSecurity': bool(document_security),
            'enabled': True,
        },
        use_key=True,
    )


def get_collection(col_id: str, *, db_id: str | None = None) -> dict[str, Any]:
    use_tables = db_is_tablesdb(db_id)
    return _request('GET', _col_base(col_id, db_id, tablesdb=use_tables), use_key=True)


def list_collections(*, db_id: str | None = None) -> list[dict[str, Any]]:
    use_tables = db_is_tablesdb(db_id)
    segment = 'tables' if use_tables else 'collections'
    data = _request('GET', f'{_db_base(db_id, tablesdb=use_tables)}/{segment}', use_key=True)
    return list(data.get(segment) or data.get('tables') or data.get('collections') or [])


def _attr_path(col_id: str, kind: str, db_id: str | None = None) -> str:
    use_tables = db_is_tablesdb(db_id)
    segment = 'columns' if use_tables else 'attributes'
    return f'{_col_base(col_id, db_id, tablesdb=use_tables)}/{segment}/{kind}'


def create_string_attribute(
    col_id: str,
    key: str,
    size: int,
    *,
    required: bool = False,
    default: str | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {'key': key, 'size': int(size), 'required': bool(required), 'array': False}
    if not required and default is not None:
        payload['default'] = default
    return _request('POST', _attr_path(col_id, 'string', db_id), payload=payload, use_key=True)


def create_text_attribute(
    col_id: str,
    key: str,
    size: int = 16384,
    *,
    required: bool = False,
    default: str | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    """Create an off-row text column on TablesDB (or string attribute on legacy Databases)."""
    if db_is_tablesdb(db_id):
        payload: dict[str, Any] = {'key': key, 'required': bool(required), 'array': False}
        if not required and default is not None:
            payload['default'] = default
        return _request('POST', _attr_path(col_id, 'text', db_id), payload=payload, use_key=True)
    return create_string_attribute(col_id, key, size, required=required, default=default, db_id=db_id)


def create_integer_attribute(
    col_id: str,
    key: str,
    *,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
    default: int | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {'key': key, 'required': bool(required), 'array': False}
    if minimum is not None:
        payload['min'] = int(minimum)
    if maximum is not None:
        payload['max'] = int(maximum)
    if not required and default is not None:
        payload['default'] = int(default)
    return _request('POST', _attr_path(col_id, 'integer', db_id), payload=payload, use_key=True)


def create_float_attribute(
    col_id: str,
    key: str,
    *,
    required: bool = False,
    default: float | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {'key': key, 'required': bool(required), 'array': False}
    if not required and default is not None:
        payload['default'] = float(default)
    return _request('POST', _attr_path(col_id, 'float', db_id), payload=payload, use_key=True)


def create_boolean_attribute(
    col_id: str,
    key: str,
    *,
    required: bool = False,
    default: bool | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {'key': key, 'required': bool(required), 'array': False}
    if not required and default is not None:
        payload['default'] = bool(default)
    return _request('POST', _attr_path(col_id, 'boolean', db_id), payload=payload, use_key=True)


def create_index(
    col_id: str,
    key: str,
    index_type: str,
    attributes: list[str],
    *,
    orders: list[str] | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    use_tables = db_is_tablesdb(db_id)
    field_key = 'columns' if use_tables else 'attributes'
    payload: dict[str, Any] = {'key': key, 'type': index_type, field_key: list(attributes)}
    if orders:
        payload['orders'] = list(orders)
    return _request('POST', f'{_col_base(col_id, db_id, tablesdb=use_tables)}/indexes', payload=payload, use_key=True)


def create_document(
    col_id: str,
    data: dict[str, Any],
    *,
    document_id: str | None = None,
    permissions: list[str] | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    use_tables = db_is_tablesdb(db_id)
    if use_tables:
        payload: dict[str, Any] = {
            'rowId': document_id or unique_id(),
            'data': dict(data),
            'permissions': list(permissions or []),
        }
        return _request('POST', f'{_col_base(col_id, db_id, tablesdb=True)}/rows', payload=payload, use_key=True)
    payload = {
        'documentId': document_id or unique_id(),
        'data': dict(data),
        'permissions': list(permissions or []),
    }
    return _request('POST', f'{_col_base(col_id, db_id, tablesdb=False)}/documents', payload=payload, use_key=True)


def get_document(col_id: str, document_id: str, *, db_id: str | None = None) -> dict[str, Any]:
    use_tables = db_is_tablesdb(db_id)
    segment = 'rows' if use_tables else 'documents'
    did = urllib.parse.quote(str(document_id), safe='')
    return _request('GET', f'{_col_base(col_id, db_id, tablesdb=use_tables)}/{segment}/{did}', use_key=True)


def update_document(
    col_id: str,
    document_id: str,
    data: dict[str, Any],
    *,
    permissions: list[str] | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    use_tables = db_is_tablesdb(db_id)
    segment = 'rows' if use_tables else 'documents'
    did = urllib.parse.quote(str(document_id), safe='')
    payload: dict[str, Any] = {'data': dict(data)}
    if permissions is not None:
        payload['permissions'] = list(permissions)
    return _request('PATCH', f'{_col_base(col_id, db_id, tablesdb=use_tables)}/{segment}/{did}', payload=payload, use_key=True)


def delete_document(col_id: str, document_id: str, *, db_id: str | None = None) -> dict[str, Any]:
    use_tables = db_is_tablesdb(db_id)
    segment = 'rows' if use_tables else 'documents'
    did = urllib.parse.quote(str(document_id), safe='')
    return _request('DELETE', f'{_col_base(col_id, db_id, tablesdb=use_tables)}/{segment}/{did}', use_key=True)


def list_documents(
    col_id: str,
    *,
    queries: list[str] | None = None,
    db_id: str | None = None,
) -> dict[str, Any]:
    use_tables = db_is_tablesdb(db_id)
    segment = 'rows' if use_tables else 'documents'
    q_params: dict[str, Any] = {}
    if queries:
        q_params['queries[]'] = list(queries)
    resp = _request('GET', f'{_col_base(col_id, db_id, tablesdb=use_tables)}/{segment}', use_key=True, query=q_params or None)
    if use_tables and isinstance(resp, dict) and 'documents' not in resp and 'rows' in resp:
        resp = {**resp, 'documents': list(resp.get('rows') or [])}
    return resp


def list_all_documents(
    col_id: str,
    *,
    queries: list[str] | None = None,
    max_docs: int = 5000,
    db_id: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch documents/rows across pages via cursorAfter (respects Appwrite 100/page limit)."""
    base_queries = list(queries or [])
    out: list[dict[str, Any]] = []
    cursor = ''
    while len(out) < max_docs:
        page_limit = min(100, max_docs - len(out))
        page_queries = list(base_queries) + [q_limit(page_limit)]
        if cursor:
            page_queries.append(q_cursor_after(cursor))
        resp = list_documents(col_id, queries=page_queries, db_id=db_id)
        docs = list(resp.get('documents') or resp.get('rows') or [])
        out.extend(docs)
        if len(docs) < page_limit:
            break
        next_cursor = str(docs[-1].get('$id') or '') if docs else ''
        if not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return out
