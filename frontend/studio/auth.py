"""Appwrite Auth integration, HTTP cookie sessions, throttling, and RBAC helpers.

Appwrite Auth owns all accounts, passwords, session secrets, and admin role labels.
No local SQLite database is used.
"""

from __future__ import annotations

import hashlib
import http.cookies
import os
import re
import threading
import time
from typing import Any

from . import appwrite, appwrite_db

COOKIE_NAME = 'cad_studio_session'
_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

_THROTTLE_LOCK = threading.Lock()
_FAILED_LOGINS: dict[str, list[float]] = {}
_MAX_LOGIN_FAILS = 5
_LOCKOUT_WINDOW_S = 300.0
_LOCKOUT_COOLDOWN_S = 60.0

_ACCOUNT_CACHE_LOCK = threading.Lock()
_ACCOUNT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ACCOUNT_CACHE_TTL_S = 30.0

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
        hours = int(raw) if raw else 168
    except ValueError:
        hours = 168
    return max(1, min(hours, 24 * 90)) * 3600


def _cookie_secure() -> bool:
    return os.environ.get('CAD_STUDIO_COOKIE_SECURE', '').strip().lower() in ('1', 'true', 'yes')


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token or '').encode('utf-8')).hexdigest()


def parse_cookie_token(headers: Any) -> str:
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
    parts = [f'{COOKIE_NAME}={raw_token}', 'Path=/', f'Max-Age={ttl}', 'HttpOnly', 'SameSite=Lax']
    if _cookie_secure():
        parts.append('Secure')
    return '; '.join(parts)


def build_clear_cookie() -> str:
    parts = [f'{COOKIE_NAME}=', 'Path=/', 'Max-Age=0', 'HttpOnly', 'SameSite=Lax']
    if _cookie_secure():
        parts.append('Secure')
    return '; '.join(parts)


def _validate_email(email: str | None) -> str:
    clean = str(email or '').strip().lower()
    if not clean or len(clean) > 160 or not _EMAIL_RE.fullmatch(clean):
        raise AuthError(400, 'Enter a valid email address.')
    return clean


def _validate_password(password: Any) -> str:
    raw = str(password or '')
    if len(raw) < 8 or len(raw) > 256:
        raise AuthError(400, 'Password must be between 8 and 256 characters.')
    return raw


def _validate_display_name(value: Any, fallback: str = '') -> str:
    clean = str(value or '').strip()[:80]
    return clean or fallback[:80]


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
    appwrite_db.reset_cache('auth:users')


def _appwrite_roles_map(*, force_refresh: bool = False) -> dict[str, str]:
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
    roles = _safe_roles_map()
    for row in rows:
        row['role'] = roles.get(str(row.get(id_key) or ''), 'user')
    return rows


def count_appwrite_admins() -> int:
    return sum(1 for role in _safe_roles_map().values() if role == 'admin')


def _translate_appwrite_error(exc: appwrite.AppwriteError) -> AuthError:
    msg = exc.message or 'Appwrite authentication failed.'
    if exc.status in (400, 401):
        if 'invalid credentials' in msg.lower():
            return AuthError(401, 'Invalid email or password.')
        return AuthError(exc.status, msg)
    if exc.status == 409:
        return AuthError(409, 'An Appwrite account with this email already exists.')
    if exc.status in (403, 404, 429):
        return AuthError(exc.status, msg)
    return AuthError(503, msg)


def _validate_appwrite_account(raw_token: str, tok_hash: str) -> dict[str, Any] | None | bool:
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
    if not appwrite.configured():
        return None
    raw_token = parse_cookie_token(getattr(handler, 'headers', None))
    if not raw_token:
        return None
    tok_hash = hash_session_token(raw_token)
    aw_user = _validate_appwrite_account(raw_token, tok_hash)
    if aw_user is False or not aw_user:
        return None
    if not appwrite.is_active_user(aw_user):
        _cache_clear(tok_hash)
        return None
    pub = appwrite_db.public_user_dict(aw_user)
    if not pub:
        return None
    pub['auth_session_id'] = tok_hash[:16]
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


def check_job_access(user: dict[str, Any] | None, job_id: str) -> str:
    """Return 'ok', 'forbidden', or 'unavailable' (when Appwrite DB cannot be reached)."""
    if not user:
        return 'forbidden'
    if user.get('role') == 'admin':
        return 'ok'
    try:
        ws = appwrite_db.get_working_session(str(job_id or '').strip())
    except appwrite.AppwriteError:
        return 'unavailable'
    if not ws or ws.get('is_deleted'):
        return 'forbidden'
    return 'ok' if ws.get('user_id') == user.get('id') else 'forbidden'


def can_access_job(user: dict[str, Any] | None, job_id: str) -> bool:
    return check_job_access(user, job_id) == 'ok'


def auth_status_payload(handler: Any) -> dict[str, Any]:
    user = get_current_user(handler)
    needs_setup = False
    if not user and appwrite.admin_api_configured():
        try:
            needs_setup = not appwrite.has_admin_user()
        except appwrite.AppwriteError:
            needs_setup = False
    return {
        'ok': True,
        'authenticated': bool(user),
        'needs_setup': needs_setup,
        'signup_enabled': True,
        'auth_provider': 'appwrite',
        'db_provider': 'appwrite',
        'configured': appwrite.configured(),
        'db_configured': appwrite.db_configured(),
        'user': user,
    }


def _require_appwrite() -> None:
    if not appwrite.configured():
        raise AuthError(503, 'Appwrite Auth is not configured. Set APPWRITE_PROJECT_ID in .env.')


def setup_first_admin(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    _require_appwrite()
    if not appwrite.admin_api_configured():
        raise AuthError(503, 'Appwrite server API key is required for admin setup. Set APPWRITE_API_KEY.')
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
    secret = str(session.get('secret') or '')
    if not secret:
        raise AuthError(502, 'Appwrite did not return a session secret.')
    _cache_clear()
    pub = appwrite_db.public_user_dict(fresh, role='admin')
    appwrite_db.log_audit(actor_user_id=pub['id'], actor_username=pub['username'], action='admin_setup', target_type='user', target_id=pub['id'], detail={'email': email})
    return {'ok': True, 'user': pub}, build_set_cookie(secret)


def register_user(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    _require_appwrite()
    email = _validate_email(data.get('email') or data.get('username'))
    password = _validate_password(data.get('password'))
    display_name = _validate_display_name(data.get('display_name'), email.split('@', 1)[0])
    try:
        appwrite.create_account(email=email, password=password, name=display_name)
        session = appwrite.create_email_password_session(email, password)
        secret = str(session.get('secret') or '')
        if not secret:
            raise AuthError(502, 'Appwrite did not return a session secret.')
        aw_user = appwrite.get_account(secret)
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    if appwrite.is_admin_user(aw_user) and appwrite.admin_api_configured():
        uid = appwrite.user_id_of(aw_user)
        labels = [str(x) for x in (aw_user.get('labels') or []) if str(x).lower() != appwrite.admin_label()]
        try:
            aw_user = appwrite.update_labels(uid, labels)
        except appwrite.AppwriteError:
            pass
    _cache_clear()
    pub = appwrite_db.public_user_dict(aw_user, role='user')
    appwrite_db.log_audit(actor_user_id=pub['id'], actor_username=pub['username'], action='user_registered', target_type='user', target_id=pub['id'], detail={'email': email})
    return {'ok': True, 'user': pub}, build_set_cookie(secret)


def login_user(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    _require_appwrite()
    ip = _client_ip(handler)
    email = _validate_email(data.get('email') or data.get('username'))
    password = str(data.get('password') or '')
    if not password:
        raise AuthError(400, 'Email and password are required.')
    throttle_key = f'{ip}|{email}'
    _check_login_throttle(throttle_key)
    try:
        session = appwrite.create_email_password_session(email, password)
        secret = str(session.get('secret') or '')
        if not secret:
            raise AuthError(502, 'Appwrite did not return a session secret.')
        aw_user = appwrite.get_account(secret)
    except appwrite.AppwriteError as exc:
        if exc.status in (400, 401):
            _record_login_failure(throttle_key)
            appwrite_db.log_audit(actor_user_id=None, actor_username=email.split('@', 1)[0], action='login_failed', target_type='auth', target_id=email)
            raise AuthError(401, 'Invalid email or password.') from exc
        if exc.status == 429:
            raise AuthError(429, exc.message) from exc
        raise _translate_appwrite_error(exc) from exc
    if not appwrite.is_active_user(aw_user):
        raise AuthError(403, 'This account is disabled.')
    _clear_login_failures(throttle_key)
    _cache_clear()
    pub = appwrite_db.public_user_dict(aw_user)
    appwrite_db.log_audit(actor_user_id=pub['id'], actor_username=pub['username'], action='login_ok', target_type='auth', target_id=pub['id'])
    return {'ok': True, 'user': pub}, build_set_cookie(secret)


def logout_user(handler: Any) -> tuple[dict[str, Any], str]:
    raw_token = parse_cookie_token(getattr(handler, 'headers', None))
    if raw_token:
        tok_hash = hash_session_token(raw_token)
        pub = get_current_user(handler)
        if appwrite.configured():
            try:
                appwrite.delete_sessions(raw_token)
            except appwrite.AppwriteError:
                pass
        _cache_clear(tok_hash)
        if pub:
            appwrite_db.log_audit(actor_user_id=pub['id'], actor_username=pub['username'], action='logout', target_type='auth', target_id=pub['id'])
    return {'ok': True}, build_clear_cookie()


def bootstrap_env_admin() -> bool:
    email_raw = os.environ.get('CAD_STUDIO_ADMIN_EMAIL', '').strip().lower()
    password = os.environ.get('CAD_STUDIO_ADMIN_PASSWORD', '')
    if not email_raw or not password or not appwrite.admin_api_configured():
        return False
    try:
        if appwrite.has_admin_user():
            return False
    except appwrite.AppwriteError:
        return False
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
    except appwrite.AppwriteError:
        return False
    _cache_clear()
    pub = appwrite_db.public_user_dict(aw_user, role='admin')
    if pub:
        appwrite_db.log_audit(actor_user_id=pub['id'], actor_username=pub['username'], action='admin_env_bootstrap', target_type='user', target_id=pub['id'])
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
    _cache_clear()
    pub = appwrite_db.public_user_dict(aw_user)
    appwrite_db.log_audit(
        actor_user_id=actor['id'],
        actor_username=actor['username'],
        action='admin_user_created',
        target_type='user',
        target_id=pub['id'],
        detail={'email': email, 'role': role},
    )
    return {'ok': True, 'user': pub}


def admin_update_user(actor: dict[str, Any], user_id: str, data: dict[str, Any]) -> dict[str, Any]:
    if not appwrite.admin_api_configured():
        raise AuthError(503, 'Appwrite server API key is required to update users.')
    try:
        aw_current = appwrite.get_user(user_id)
    except appwrite.AppwriteError as exc:
        if exc.status == 404:
            raise AuthError(404, 'User not found.') from exc
        raise _translate_appwrite_error(exc) from exc
    uid = appwrite.user_id_of(aw_current)
    role = data.get('role')
    if role is not None:
        role = str(role).strip().lower()
        if role not in ('user', 'admin'):
            raise AuthError(400, 'Role must be "user" or "admin".')
        if uid == actor['id'] and role != 'admin':
            raise AuthError(400, 'You cannot remove admin role from your own account.')
    is_active = data.get('is_active')
    if is_active is not None:
        is_active = bool(is_active)
        if uid == actor['id'] and not is_active:
            raise AuthError(400, 'You cannot disable your own account.')
    email = _validate_email(data['email']) if 'email' in data and data['email'] else None
    display_name = str(data['display_name']).strip()[:80] if data.get('display_name') is not None else None
    password = _validate_password(data['password']) if data.get('password') else None
    try:
        if role is not None:
            appwrite.update_labels(uid, _labels_with_admin(aw_current.get('labels') or [], role == 'admin'))
        if is_active is not None:
            appwrite.update_status(uid, 'active' if is_active else 'blocked')
        if display_name is not None or email is not None:
            appwrite.update_user(uid, name=display_name, email=email)
        if password is not None:
            appwrite.update_password(uid, password)
        if is_active is False or password is not None:
            appwrite.delete_user_sessions(uid)
        aw_updated = appwrite.get_user(uid)
    except appwrite.AppwriteError as exc:
        raise _translate_appwrite_error(exc) from exc
    _cache_clear()
    pub = appwrite_db.public_user_dict(aw_updated)
    appwrite_db.log_audit(
        actor_user_id=actor['id'],
        actor_username=actor['username'],
        action='admin_user_updated',
        target_type='user',
        target_id=uid,
        detail={
            'role': pub['role'],
            'is_active': pub['is_active'],
            'password_reset': bool(password),
        },
    )
    return {'ok': True, 'user': pub}
