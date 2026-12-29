"""Authentication, password hashing (scrypt), cookies, throttling, and RBAC helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookies
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db

COOKIE_NAME = 'cad_studio_session'
_USERNAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{2,39}$')
_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32

_THROTTLE_LOCK = threading.Lock()
_FAILED_LOGINS: dict[str, list[float]] = {}
_MAX_LOGIN_FAILS = 5
_LOCKOUT_WINDOW_S = 300.0
_LOCKOUT_COOLDOWN_S = 60.0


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


def hash_password(password: str) -> str:
    raw = str(password or '')
    if len(raw) < 8 or len(raw) > 256:
        raise AuthError(400, 'Password must be between 8 and 256 characters.')
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        raw.encode('utf-8'),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode('ascii')
    hash_b64 = base64.urlsafe_b64encode(digest).decode('ascii')
    return f'scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${hash_b64}'


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = str(stored_hash or '').split('$')
        if len(parts) != 6 or parts[0] != 'scrypt':
            return False
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode('ascii'))
        expected = base64.urlsafe_b64decode(parts[5].encode('ascii'))
        actual = hashlib.scrypt(
            str(password or '').encode('utf-8'),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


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


def _validate_username(username: str) -> str:
    clean = str(username or '').strip().lower()
    if not _USERNAME_RE.fullmatch(clean):
        raise AuthError(400, 'Username must be 3-40 characters (letters, numbers, ".", "_", "-").')
    return clean


def _validate_email(email: str | None) -> str | None:
    if email is None:
        return None
    clean = str(email).strip().lower()
    if not clean:
        return None
    if len(clean) > 160 or not _EMAIL_RE.fullmatch(clean):
        raise AuthError(400, 'Enter a valid email address.')
    return clean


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


def _issue_session(user: dict[str, Any], *, ip: str = '', user_agent: str = '') -> tuple[str, dict[str, Any]]:
    raw_token = secrets.token_urlsafe(32)
    ttl = _session_ttl_seconds()
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).strftime('%Y-%m-%dT%H:%M:%SZ')
    db.create_auth_session(
        user_id=user['id'],
        token_hash=hash_session_token(raw_token),
        expires_at=expires_at,
        ip_address=ip,
        user_agent=user_agent,
    )
    db.update_user_last_login(user['id'])
    cookie_val = build_set_cookie(raw_token, ttl)
    return cookie_val, db.public_user_dict(user)


def get_current_user(handler: Any) -> dict[str, Any] | None:
    raw_token = parse_cookie_token(getattr(handler, 'headers', None))
    if not raw_token:
        return None
    return db.get_auth_session_user(hash_session_token(raw_token))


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
    return {
        'ok': True,
        'authenticated': bool(user),
        'needs_setup': db.count_admins() == 0,
        'signup_enabled': True,
        'user': db.public_user_dict(user),
    }


def setup_first_admin(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    db.init_db()
    if db.count_admins() > 0:
        raise AuthError(403, 'Admin account has already been configured.')
    username = _validate_username(data.get('username'))
    display_name = str(data.get('display_name') or username).strip()[:80]
    email = _validate_email(data.get('email'))
    pw_hash = hash_password(data.get('password'))
    try:
        user = db.create_user(
            username=username,
            password_hash=pw_hash,
            display_name=display_name,
            email=email,
            role='admin',
        )
    except Exception as exc:
        if 'UNIQUE' in str(exc).upper():
            raise AuthError(409, 'Username or email is already taken.') from exc
        raise
    db.log_audit(actor_user_id=user['id'], action='admin_setup', target_type='user', target_id=str(user['id']), detail={'username': username})
    cookie, pub = _issue_session(user, ip=_client_ip(handler), user_agent=_user_agent(handler))
    return {'ok': True, 'user': pub}, cookie


def register_user(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    """Self-signup endpoint: ALWAYS assigns role='user'."""
    db.init_db()
    username = _validate_username(data.get('username'))
    display_name = str(data.get('display_name') or username).strip()[:80]
    email = _validate_email(data.get('email'))
    pw_hash = hash_password(data.get('password'))
    try:
        user = db.create_user(
            username=username,
            password_hash=pw_hash,
            display_name=display_name,
            email=email,
            role='user',
        )
    except Exception as exc:
        if 'UNIQUE' in str(exc).upper():
            raise AuthError(409, 'Username or email is already registered.') from exc
        raise
    db.log_audit(actor_user_id=user['id'], action='user_registered', target_type='user', target_id=str(user['id']), detail={'username': username})
    cookie, pub = _issue_session(user, ip=_client_ip(handler), user_agent=_user_agent(handler))
    return {'ok': True, 'user': pub}, cookie


def login_user(data: dict[str, Any], handler: Any) -> tuple[dict[str, Any], str]:
    db.init_db()
    ip = _client_ip(handler)
    username = str(data.get('username') or '').strip().lower()
    password = str(data.get('password') or '')
    throttle_key = f'{ip}|{username}'
    _check_login_throttle(throttle_key)
    if not username or not password:
        raise AuthError(400, 'Username and password are required.')
    user = db.get_user_by_username(username)
    if not user or not user.get('is_active') or not verify_password(password, user.get('password_hash', '')):
        _record_login_failure(throttle_key)
        db.log_audit(actor_user_id=user['id'] if user else None, action='login_failed', target_type='auth', target_id=username)
        raise AuthError(401, 'Invalid username or password.')
    _clear_login_failures(throttle_key)
    db.log_audit(actor_user_id=user['id'], action='login_ok', target_type='auth', target_id=str(user['id']))
    cookie, pub = _issue_session(user, ip=ip, user_agent=_user_agent(handler))
    return {'ok': True, 'user': pub}, cookie


def logout_user(handler: Any) -> tuple[dict[str, Any], str]:
    raw_token = parse_cookie_token(getattr(handler, 'headers', None))
    if raw_token:
        tok_hash = hash_session_token(raw_token)
        user = db.get_auth_session_user(tok_hash)
        db.revoke_auth_session(tok_hash)
        if user:
            db.log_audit(actor_user_id=user['id'], action='logout', target_type='auth', target_id=str(user['id']))
    return {'ok': True}, build_clear_cookie()


def bootstrap_env_admin() -> bool:
    """Optionally seed the first admin from env vars (never hardcodes credentials)."""
    admin_user = os.environ.get('CAD_STUDIO_ADMIN_USER', '').strip()
    admin_pw = os.environ.get('CAD_STUDIO_ADMIN_PASSWORD', '')
    if not admin_user or not admin_pw:
        return False
    db.init_db()
    if db.count_admins() > 0:
        return False
    username = _validate_username(admin_user)
    pw_hash = hash_password(admin_pw)
    user = db.create_user(username=username, password_hash=pw_hash, display_name=username, role='admin')
    db.log_audit(actor_user_id=user['id'], action='admin_env_bootstrap', target_type='user', target_id=str(user['id']))
    return True


def admin_create_user(actor: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    username = _validate_username(data.get('username'))
    display_name = str(data.get('display_name') or username).strip()[:80]
    email = _validate_email(data.get('email'))
    role = 'admin' if str(data.get('role') or 'user').strip().lower() == 'admin' else 'user'
    pw_hash = hash_password(data.get('password'))
    try:
        user = db.create_user(username=username, password_hash=pw_hash, display_name=display_name, email=email, role=role)
    except Exception as exc:
        if 'UNIQUE' in str(exc).upper():
            raise AuthError(409, 'Username or email is already registered.') from exc
        raise
    db.log_audit(
        actor_user_id=actor['id'],
        action='admin_user_created',
        target_type='user',
        target_id=str(user['id']),
        detail={'username': username, 'role': role},
    )
    return {'ok': True, 'user': db.public_user_dict(user)}


def admin_update_user(actor: dict[str, Any], user_id: int, data: dict[str, Any]) -> dict[str, Any]:
    target = db.get_user_by_id(user_id)
    if not target:
        raise AuthError(404, 'User not found.')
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
    display_name = str(data['display_name']).strip()[:80] if 'display_name' in data and data['display_name'] is not None else None
    pw_hash = hash_password(data['password']) if data.get('password') else None
    try:
        updated = db.update_user(
            user_id,
            display_name=display_name,
            email=email,
            role=role,
            is_active=is_active,
            password_hash=pw_hash,
        )
    except Exception as exc:
        if 'UNIQUE' in str(exc).upper():
            raise AuthError(409, 'Email is already in use.') from exc
        raise
    if is_active is False or pw_hash is not None:
        db.revoke_user_auth_sessions(user_id)
    db.log_audit(
        actor_user_id=actor['id'],
        action='admin_user_updated',
        target_type='user',
        target_id=str(user_id),
        detail={
            'role': role if role is not None else target['role'],
            'is_active': is_active if is_active is not None else bool(target['is_active']),
            'password_reset': bool(pw_hash),
        },
    )
    return {'ok': True, 'user': db.public_user_dict(updated)}
