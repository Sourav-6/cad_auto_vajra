"""Appwrite-backed authentication, HttpOnly session cookies, and RBAC helpers.

Appwrite owns credentials, session secrets, and admin role labels. The SQLite
database keeps an Appwrite-ID-keyed user mirror plus login-session bookkeeping
so admin session revocation and token usage analytics continue to work.
"""

from __future__ import annotations

import hashlib
import http.cookies
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import appwrite, db

COOKIE_NAME = 'cad_studio_session'
_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

_THROTTLE_LOCK = threading.Lock()
_FAILED_LOGINS: dict[str, list[float]] = {}
_MAX_LOGIN_FAILS = 5
_LOCKOUT_WINDOW_S = 300.0
_LOCKOUT_COOLDOWN_S = 60.0

# Short-lived verification cache to avoid one Appwrite round-trip per API call.
# Local revocations and logouts clear individual entries immediately.
_ACCOUNT_CACHE_LOCK = threading.Lock()
_ACCOUNT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ACCOUNT_CACHE_TTL_S = 10.0

# Roles live exclusively in Appwrite user labels (never in SQLite). This brief
# in-memory cache only serves admin directory listings that show role badges.
_ROLES_CACHE_LOCK = threading.Lock()
_ROLES_CACHE: tuple[float, dict[str, str]] | None = None
_ROLES_CACHE_TTL_S = 10.0


class AuthError(Exception):
    """Structured HTTP authentication/authorization error."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


def _session_ttl_seconds() -> int:
    raw = os.environ.get('CAD_STUDIO_SESSION_TTL_H', '').strip()
    try:
        hours = int(raw) if raw else 168  # 7 days default
    except ValueError:
        hours = 168
    hours = max(1, min(hours, 24 * 90))
    return hours * 3600


def _cookie_secure() -> bool:
    return os.environ.get('CAD_STUDIO_COOKIE_SECURE', '').strip().lower() in ('1', 'true', 'yes')


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token or '').encode('utf-8')).hexdigest()


def parse_cookie_token(headers: Any) -> str:
    raw_cookie = ''
    try:
        raw_cookie = str(headers.get('Cookie') or '')
    except Exception:
        return ''
    if not raw_cookie:
        return ''
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(raw_cookie)
    except http.cookies.CookieError:
        return ''
    morsel = jar.get(COOKIE_NAME)
    return morsel.value.strip() if morsel else ''


def build_set_cookie(raw_token: str, max_age_s: int | None = None) -> str:
    ttl = _session_ttl_seconds() if max_age_s is None else max(0, int(max_age_s))
    parts = [
        f'{COOKIE_NAME}={raw_token}',
        'Path=/',
        f'Max-Age={ttl}',
        'HttpOnly',
        'SameSite=Lax',
    ]
    if _cookie_secure():
        parts.append('Secure')
    return '; '.join(parts)


def build_clear_cookie() -> str:
    parts = [
        f'{COOKIE_NAME}=',
        'Path=/',
        'Max-Age=0',
        'HttpOnly',
        'SameSite=Lax',
    ]
    if _cookie_secure():
        parts.append('Secure')
    return '; '.join(parts)


def _validate_email(email: Any) -> str:
    clean = str(email or '').strip().lower()
    if len(clean) > 160 or not _EMAIL_RE.fullmatch(clean):
        raise AuthError(400, 'Enter a valid email address.')
    return clean


def _validate_password(password: Any) -> str:
    raw = str(password or '')
    if len(raw) < 8 or len(raw) > 256:
        raise AuthError(400, 'Password must be between 8 and 256 characters.')
    return raw


def _validate_display_name(name: Any, fallback: str) -> str:
    return str(name or '').strip()[:80] or fallback


def _client_ip(handler: Any) -> str:
    try:
        return str(handler.client_address[0] or '')
    except Exception:
        return ''


def _user_agent(handler: Any) -> str:
    try:
        return str(handler.headers.get('User-Agent') or '')[:256]
    except Exception:
        return ''


def _check_login_throttle(key: str) -> None:
    now = time.monotonic()
    with _THROTTLE_LOCK:
        for stale in [k for k, v in _FAILED_LOGINS.items() if not v or now - v[-1] > _LOCKOUT_WINDOW_S]:
            _FAILED_LOGINS.pop(stale, None)
        attempts = [ts for ts in _FAILED_LOGINS.get(key, []) if now - ts <= _LOCKOUT_WINDOW_S]
        if len(attempts) >= _MAX_LOGIN_FAILS and (now - attempts[-1]) < _LOCKOUT_COOLDOWN_S:
            raise AuthError(429, 'Too many failed login attempts. Try again in a minute.')


def _record_login_failure(key: str) -> None:
    now = time.monotonic()
    with _THROTTLE_LOCK:
        attempts = [ts for ts in _FAILED_LOGINS.get(key, []) if now - ts <= _LOCKOUT_WINDOW_S]
        attempts.append(now)
        _FAILED_LOGINS[key] = attempts


def _clear_login_failures(key: str) -> None:
    with _THROTTLE_LOCK:
        _FAILED_LOGINS.pop(key, None)


def _cache_clear(token_hash: str | None = None) -> None:
    global _ROLES_CACHE
    with _ACCOUNT_CACHE_LOCK:
        if token_hash is None:
            _ACCOUNT_CACHE.clear()
        else:
            _ACCOUNT_CACHE.pop(token_hash, None)
    with _ROLES_CACHE_LOCK:
        _ROLES_CACHE = None


def _appwrite_roles_map(*, force_refresh: bool = False) -> dict[str, str]:
    """Return ``{appwrite_user_id: 'admin'|'user'}`` derived from Appwrite labels.

    Nothing is persisted locally; a 10-second in-memory cache avoids hammering
    Appwrite when admin dashboards poll several endpoints at once.
    """
    global _ROLES_CACHE
    if not appwrite.admin_api_configured():
        return {}
    now = time.monotonic()
    with _ROLES_CACHE_LOCK:
        if not force_refresh and _ROLES_CACHE and (now - _ROLES_CACHE[0]) < _ROLES_CACHE_TTL_S:
            return dict(_ROLES_CACHE[1])
    roles: dict[str, str] = {}
    for item in appwrite.list_all_users():
        uid = appwrite.user_id_of(item)
        if uid:
            roles[uid] = 'admin' if appwrite.is_admin_user(item) else 'user'
    with _ROLES_CACHE_LOCK:
        _ROLES_CACHE = (now, dict(roles))
    return roles


def _safe_roles_map() -> dict[str, str]:
    try:
        return _appwrite_roles_map()
    except appwrite.AppwriteError:
        return {}


def appwrite_role_for_user_id(user_id: str) -> str:
    return _safe_roles_map().get(str(user_id or ''), 'user')


def attach_appwrite_roles(rows: list[dict[str, Any]], *, id_key: str = 'id') -> list[dict[str, Any]]:
    """Attach ``role`` to row dicts from Appwrite labels (never from SQLite)."""
    roles = _safe_roles_map()
    for row in rows:
        row['role'] = roles.get(str(row.get(id_key) or ''), 'user')
    return rows


def count_appwrite_admins() -> int:
    return sum(1 for role in _safe_roles_map().values() if role == 'admin')


def _translate_appwrite_error(exc: appwrite.AppwriteError) -> AuthError:
    msg = exc.message or 'Appwrite authentication failed.'
    if exc.status in (400, 401):
        if 'invalid credentials' in msg.lower() or exc.code in (401, 400):
            return AuthError(401, 'Invalid email or password.')
        return AuthError(400, msg)
    if exc.status == 403:
        return AuthError(403, msg)
    if exc.status == 404:
        return AuthError(404, msg)
    if exc.status == 409:
        return AuthError(409, 'An Appwrite account with this email already exists.')
    if exc.status == 429:
        return AuthError(429, msg)
    return AuthError(503, msg)


def sync_appwrite_user(appwrite_user: dict[str, Any]) -> dict[str, Any]:
    """Mirror an Appwrite account locally, preserving legacy v1 usage history."""
    uid = appwrite.user_id_of(appwrite_user)
    if not uid:
        raise AuthError(502, 'Appwrite returned an account without a user ID.')
    email = str(appwrite_user.get('email') or '').strip().lower() or None
    db.relink_legacy_user(uid, email)
    role = 'admin' if appwrite.is_admin_user(appwrite_user) else 'user'
    row = db.create_user(
        user_id=uid,
        username=appwrite.username_of(appwrite_user),
        display_name=appwrite.display_name_of(appwrite_user),
        email=email,
        is_active=appwrite.is_active_user(appwrite_user),
    )
    return db.public_user_dict(row, role=role) or {}


def _issue_session(
    user: dict[str, Any],
    *,
    secret: str,
    appwrite_session_id: str = '',
    ip: str = '',
    user_agent: str = '',
) -> tuple[str, dict[str, Any]]:
    raw_token = str(secret or '')
    if not raw_token:
        raise AuthError(502, 'Appwrite did not return a session secret.')
    tok_hash = hash_session_token(raw_token)
    ttl = _session_ttl_seconds()
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).strftime('%Y-%m-%dT%H:%M:%SZ')
    db.create_auth_session(
        user_id=user['id'],
        token_hash=tok_hash,
        appwrite_session_id=appwrite_session_id,
        expires_at=expires_at,
        ip_address=ip,
        user_agent=user_agent,
    )
    db.update_user_last_login(user['id'])
    _cache_clear(tok_hash)
    return build_set_cookie(raw_token, ttl), user


def _validate_appwrite_account(raw_token: str, tok_hash: str) -> dict[str, Any] | None | bool:
    """Resolve the Appwrite account for a local cookie's session secret.

    Returns ``None`` when Appwrite definitively rejects the session, ``False``
    on transient Appwrite/network failure (fail closed without revoking), or
    the Appwrite account dict on success.
    """
    now = time.monotonic()
    with _ACCOUNT_CACHE_LOCK:
        cached = _ACCOUNT_CACHE.get(tok_hash)
        if cached and (now - cached[0]) < _ACCOUNT_CACHE_TTL_S:
            return cached[1]
    try:
        aw_user = appwrite.get_account(raw_token)
    except appwrite.AppwriteError as exc:
        _cache_clear(tok_hash)
        return None if exc.status in (401, 403, 404) else False
    with _ACCOUNT_CACHE_LOCK:
        _ACCOUNT_CACHE[tok_hash] = (now, aw_user)
    return aw_user


def get_current_user(handler: Any) -> dict[str, Any] | None:
    raw_token = parse_cookie_token(getattr(handler, 'headers', None))
    if not raw_token:
        return None
    tok_hash = hash_session_token(raw_token)
    local = db.get_auth_session_user(tok_hash)
    if not local:
        return None
    aw_user = _validate_appwrite_account(raw_token, tok_hash)
    if aw_user is False:
        return None
    if not aw_user or appwrite.user_id_of(aw_user) != local['id']:
        db.revoke_auth_session(tok_hash)
        _cache_clear(tok_hash)
        return None
    if not appwrite.is_active_user(aw_user):
        db.revoke_user_auth_sessions(local['id'])
        _cache_clear(tok_hash)
        return None
    pub = sync_appwrite_user(aw_user)
    pub['auth_session_id'] = local['auth_session_id']
    pub['appwrite_session_id'] = local.get('appwrite_session_id') or ''
    return pub


def require_user(handler: Any) -> dict[str, Any]:
    user = get_current_user(handler)
    if not user:
        raise AuthError(401, 'Authentication required. Please sign in.')
    return user


def require_admin(handler: Any) -> dict[str, Any]:
    user = require_user(handler)
    if user.get('role') != 'admin':
        raise AuthError(403, 'Admin privileges required.')
    return user


def can_access_job(user: dict[str, Any] | None, job_id: str) -> bool:
    if not user:
        return False
    if user.get('role') == 'admin':
        return True
    ws = db.get_working_session(str(job_id or '').strip())
    if not ws or ws.get('is_deleted'):
        return False
    return ws.get('user_id') == user.get('id')


def auth_status_payload(handler: Any) -> dict[str, Any]:
    db.init_db()
    user = get_current_user(handler)
    needs_setup = False
    if not user and appwrite.admin_api_configured():
        try:
            needs_setup = not appwrite.has_admin_user()
        except appwrite.AppwriteError:
            # Fail safe to normal Sign In rather than forcing the setup form.
            needs_setup = False
    return {
        'ok': True,
        'authenticated': bool(user),
        'needs_setup': needs_setup,
        'signup_enabled': True,
        'auth_provider': 'appwrite',
        'configured': appwrite.configured(),
        'user': user,
    }


def _require_appwrite() -> None:
    if not appwrite.configured():
        raise AuthError(503, 'Appwrite Auth is not configured. Set APPWRITE_PROJECT_ID in .env.')


def setup_first_admin(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    _require_appwrite()
    if not appwrite.admin_api_configured():
        raise AuthError(503, 'Appwrite server API key is required for admin setup. Set APPWRITE_API_KEY.')
    db.init_db()
    try:
        already_has_admin = appwrite.has_admin_user()
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    if already_has_admin:
        raise AuthError(403, 'Admin account has already been configured.')
    email = _validate_email(data.get('email') or data.get('username'))
    password = _validate_password(data.get('password'))
    display_name = _validate_display_name(data.get('display_name'), email.split('@', 1)[0])
    try:
        created = appwrite.create_user(email=email, password=password, name=display_name)
        uid = appwrite.user_id_of(created)
        existing_labels = list(created.get('labels') or [])
        if appwrite.admin_label() not in [str(x).lower() for x in existing_labels]:
            appwrite.update_labels(uid, existing_labels + [appwrite.admin_label()])
        fresh = appwrite.get_user(uid)
        session = appwrite.create_email_password_session(email, password)
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    user = sync_appwrite_user(fresh)
    db.log_audit(actor_user_id=user['id'], action='admin_setup', target_type='user', target_id=user['id'], detail={'email': email})
    cookie, pub = _issue_session(
        user,
        secret=str(session.get('secret') or ''),
        appwrite_session_id=str(session.get('$id') or ''),
        ip=_client_ip(handler),
        user_agent=_user_agent(handler),
    )
    return {'ok': True, 'user': pub}, cookie


def register_user(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    """Self-signup via Appwrite: credentials are never stored locally."""
    _require_appwrite()
    db.init_db()
    email = _validate_email(data.get('email') or data.get('username'))
    password = _validate_password(data.get('password'))
    display_name = _validate_display_name(data.get('display_name'), email.split('@', 1)[0])
    try:
        created = appwrite.create_account(email=email, password=password, name=display_name)
        session = appwrite.create_email_password_session(email, password)
        aw_user = appwrite.get_account(str(session.get('secret') or ''))
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    user = sync_appwrite_user(aw_user)
    # Self-signup never assigns the admin label; role comes strictly from Appwrite.
    if user.get('role') == 'admin' and appwrite.admin_api_configured():
        labels = [str(x) for x in (aw_user.get('labels') or []) if str(x).lower() != appwrite.admin_label()]
        try:
            appwrite.update_labels(user['id'], labels)
            user['role'] = 'user'
            _cache_clear()
        except appwrite.AppwriteError:
            pass
    db.log_audit(actor_user_id=user['id'], action='user_registered', target_type='user', target_id=user['id'], detail={'email': email})
    cookie, pub = _issue_session(
        user,
        secret=str(session.get('secret') or ''),
        appwrite_session_id=str(session.get('$id') or ''),
        ip=_client_ip(handler),
        user_agent=_user_agent(handler),
    )
    return {'ok': True, 'user': pub}, cookie


def _resolve_login_email(identifier: str) -> str:
    clean = str(identifier or '').strip().lower()
    if '@' in clean:
        return _validate_email(clean)
    mirror = db.get_user_by_username(clean)
    if mirror and mirror.get('email'):
        return str(mirror['email']).lower()
    raise AuthError(400, 'Enter your Appwrite email address and password.')


def login_user(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    _require_appwrite()
    db.init_db()
    ip = _client_ip(handler)
    identifier = str(data.get('email') or data.get('username') or '').strip().lower()
    password = str(data.get('password') or '')
    if not identifier or not password:
        raise AuthError(400, 'Email and password are required.')
    email = _resolve_login_email(identifier)
    throttle_key = f'{ip}|{email}'
    _check_login_throttle(throttle_key)
    try:
        session = appwrite.create_email_password_session(email, password)
        aw_user = appwrite.get_account(str(session.get('secret') or ''))
    except appwrite.AppwriteError as exc:
        if exc.status in (400, 401):
            _record_login_failure(throttle_key)
            db.log_audit(actor_user_id=None, action='login_failed', target_type='auth', target_id=email)
            raise AuthError(401, 'Invalid email or password.') from exc
        if exc.status == 429:
            raise AuthError(429, exc.message) from exc
        raise _translate_appwrite_error(exc) from exc
    if not appwrite.is_active_user(aw_user):
        raise AuthError(403, 'This account is disabled.')
    user = sync_appwrite_user(aw_user)
    _clear_login_failures(throttle_key)
    db.log_audit(actor_user_id=user['id'], action='login_ok', target_type='auth', target_id=user['id'])
    cookie, pub = _issue_session(
        user,
        secret=str(session.get('secret') or ''),
        appwrite_session_id=str(session.get('$id') or ''),
        ip=ip,
        user_agent=_user_agent(handler),
    )
    return {'ok': True, 'user': pub}, cookie


def logout_user(handler: Any) -> tuple[dict[str, Any], str]:
    raw_token = parse_cookie_token(getattr(handler, 'headers', None))
    if raw_token:
        tok_hash = hash_session_token(raw_token)
        local = db.get_auth_session_user(tok_hash)
        try:
            if local and local.get('appwrite_session_id'):
                appwrite.delete_session(raw_token, local['appwrite_session_id'])
            elif raw_token and appwrite.configured():
                appwrite.delete_sessions(raw_token)
        except appwrite.AppwriteError:
            pass
        db.revoke_auth_session(tok_hash)
        _cache_clear(tok_hash)
        if local:
            db.log_audit(actor_user_id=local['id'], action='logout', target_type='auth', target_id=local['id'])
    return {'ok': True}, build_clear_cookie()


def bootstrap_env_admin() -> bool:
    """Optionally promote/seed the first admin from env vars (never hardcodes credentials)."""
    email_raw = os.environ.get('CAD_STUDIO_ADMIN_EMAIL', '').strip().lower()
    password = os.environ.get('CAD_STUDIO_ADMIN_PASSWORD', '')
    if not email_raw or not password or not appwrite.admin_api_configured():
        return False
    db.init_db()
    try:
        if appwrite.has_admin_user():
            return False
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    email = _validate_email(email_raw)
    pw = _validate_password(password)
    try:
        matches = [u for u in appwrite.list_users(search=email) if str(u.get('email') or '').lower() == email]
        if matches:
            uid = appwrite.user_id_of(matches[0])
            labels = [str(x) for x in (matches[0].get('labels') or [])]
            if appwrite.admin_label() not in [x.lower() for x in labels]:
                appwrite.update_labels(uid, labels + [appwrite.admin_label()])
        else:
            created = appwrite.create_user(email=email, password=pw, name=email.split('@', 1)[0])
            uid = appwrite.user_id_of(created)
            appwrite.update_labels(uid, list(created.get('labels') or []) + [appwrite.admin_label()])
        aw_user = appwrite.get_user(uid)
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    user = sync_appwrite_user(aw_user)
    _cache_clear()
    db.log_audit(actor_user_id=user['id'], action='admin_env_bootstrap', target_type='user', target_id=user['id'])
    return True


def _labels_with_admin(labels: list[Any], admin: bool) -> list[str]:
    base = [str(x).strip() for x in labels if str(x).strip() and str(x).strip().lower() != appwrite.admin_label()]
    if admin:
        base.append(appwrite.admin_label())
    return base


def admin_create_user(actor: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    if not appwrite.admin_api_configured():
        raise AuthError(503, 'Appwrite server API key is required to create users.')
    email = _validate_email(data.get('email') or data.get('username'))
    password = _validate_password(data.get('password'))
    display_name = _validate_display_name(data.get('display_name'), email.split('@', 1)[0])
    role = 'admin' if str(data.get('role') or 'user').strip().lower() == 'admin' else 'user'
    try:
        created = appwrite.create_user(email=email, password=password, name=display_name)
        uid = appwrite.user_id_of(created)
        if role == 'admin':
            appwrite.update_labels(uid, _labels_with_admin(created.get('labels') or [], True))
        aw_user = appwrite.get_user(uid)
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    user = sync_appwrite_user(aw_user)
    _cache_clear()
    db.log_audit(
        actor_user_id=actor['id'],
        action='admin_user_created',
        target_type='user',
        target_id=user['id'],
        detail={'email': email, 'role': role},
    )
    return {'ok': True, 'user': user}


def admin_update_user(actor: dict[str, Any], user_id: str, data: dict[str, Any]) -> dict[str, Any]:
    if not appwrite.admin_api_configured():
        raise AuthError(503, 'Appwrite server API key is required to update users.')
    target = db.get_user_by_id(user_id)
    if not target:
        try:
            target = sync_appwrite_user(appwrite.get_user(user_id))
        except appwrite.AppwriteError as exc:
            if exc.status == 404:
                raise AuthError(404, 'User not found.') from exc
            raise _translate_appwrite_error(exc) from exc
    role = data.get('role')
    if role is not None:
        role = str(role).strip().lower()
        if role not in ('user', 'admin'):
            raise AuthError(400, 'Role must be "user" or "admin".')
        if target['id'] == actor['id'] and role != 'admin':
            raise AuthError(400, 'You cannot remove admin role from your own account.')
    is_active = data.get('is_active')
    if is_active is not None:
        is_active = bool(is_active)
        if target['id'] == actor['id'] and not is_active:
            raise AuthError(400, 'You cannot disable your own account.')
    email = _validate_email(data['email']) if 'email' in data else None
    display_name = str(data['display_name']).strip()[:80] if data.get('display_name') is not None else None
    password = _validate_password(data['password']) if data.get('password') else None
    try:
        aw_current = appwrite.get_user(target['id'])
        if role is not None:
            appwrite.update_labels(target['id'], _labels_with_admin(aw_current.get('labels') or [], role == 'admin'))
        if is_active is not None:
            appwrite.update_status(target['id'], 'active' if is_active else 'blocked')
        if display_name is not None or email is not None:
            appwrite.update_user(target['id'], name=display_name, email=email)
        if password is not None:
            appwrite.update_password(target['id'], password)
        aw_updated = appwrite.get_user(target['id'])
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    updated = sync_appwrite_user(aw_updated)
    _cache_clear()
    if is_active is False or password is not None:
        db.revoke_user_auth_sessions(target['id'])
    db.log_audit(
        actor_user_id=actor['id'],
        action='admin_user_updated',
        target_type='user',
        target_id=target['id'],
        detail={
            'role': 'admin' if appwrite.is_admin_user(aw_updated) else 'user',
            'is_active': is_active if is_active is not None else appwrite.is_active_user(aw_updated),
            'password_reset': bool(password),
        },
    )
    return {'ok': True, 'user': updated}
