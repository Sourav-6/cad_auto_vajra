"""Appwrite Databases persistent storage layer (single source of truth — no SQLite).

Stores four server/admin-only collections in Appwrite Databases:
- ``working_sessions``: per-user CAD session state & token rollups (soft-deletable).
- ``token_usage_events``: append-only, idempotent metered run ledger.
- ``work_records``: permanent admin-only snapshot of every user's CAD work details
  (prompt, drawings, outputs metadata, CAD metrics, validation findings, clarifications,
  recent timeline events, tokens, duration).
- ``audit_logs``: login/logout/admin action trail.

User accounts, roles (via labels), and active login sessions live natively in
Appwrite Auth and are never duplicated locally.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from typing import Any

from . import appwrite, config

_CACHE_LOCK = threading.RLock()
_CACHE_TTL_S = 10.0
_CACHE: dict[str, tuple[float, Any]] = {}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _require_db() -> None:
    if not appwrite.db_configured():
        raise appwrite.AppwriteError(
            503,
            'Appwrite Database is not configured. Set APPWRITE_PROJECT_ID, APPWRITE_API_KEY, and APPWRITE_DATABASE_ID in .env.',
        )


def _doc_id(prefix: str, key: str) -> str:
    digest = hashlib.sha256(str(key).encode('utf-8')).hexdigest()[:30]
    return f'{prefix}{digest}'


def _nonneg_int(val: Any) -> int:
    try:
        n = int(val or 0)
    except (TypeError, ValueError):
        return 0
    return n if n >= 0 else 0


def _clip_str(val: Any, limit: int) -> str:
    s = '' if val is None else str(val)
    return s if len(s) <= limit else s[:limit]


def _clip_json(val: Any, limit: int, default: str = '{}') -> str:
    try:
        raw = json.dumps(val, ensure_ascii=False)
    except Exception:
        return default
    if len(raw) <= limit:
        return raw
    if isinstance(val, list):
        kept = list(val)
        while kept and len(json.dumps(kept, ensure_ascii=False)) > limit:
            kept.pop()
        return json.dumps(kept, ensure_ascii=False)
    return default


def _cache_get(key: str) -> Any | None:
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _CACHE_TTL_S:
            return hit[1]
    return None


def _cache_set(key: str, value: Any) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), value)


def reset_cache(*prefixes: str) -> None:
    with _CACHE_LOCK:
        if not prefixes:
            _CACHE.clear()
            return
        for k in [k for k in _CACHE if any(k.startswith(p) for p in prefixes)]:
            _CACHE.pop(k, None)


def _col(name: str) -> str:
    return appwrite.collection_id(name)


def _list_cached(col_key: str, *, max_docs: int = 5000, order_attr: str = '') -> list[dict[str, Any]]:
    _require_db()
    cache_key = f'col:{col_key}:{max_docs}:{order_attr}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return list(cached)
    queries = [appwrite.q_order_desc(order_attr)] if order_attr else []
    docs = appwrite.list_all_documents(_col(col_key), queries=queries, max_docs=max_docs)
    _cache_set(cache_key, docs)
    return list(docs)


def _user_map(*, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
    cache_key = 'auth:users'
    if not force_refresh:
        cached = _cache_get(cache_key)
        if cached is not None:
            return dict(cached)
    if not appwrite.admin_api_configured():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for aw_u in appwrite.list_all_users():
        pub = public_user_dict(aw_u)
        if pub and pub.get('id'):
            out[pub['id']] = pub
    _cache_set(cache_key, out)
    return dict(out)


def _safe_user_map() -> dict[str, dict[str, Any]]:
    try:
        return _user_map()
    except appwrite.AppwriteError:
        return {}


# ---------------------------------------------------------------------------
# Users & native Appwrite login sessions
# ---------------------------------------------------------------------------

def public_user_dict(aw_user: dict[str, Any] | None, *, role: str | None = None) -> dict[str, Any] | None:
    if not aw_user:
        return None
    uid = appwrite.user_id_of(aw_user) or str(aw_user.get('id') or '').strip()
    if not uid:
        return None
    eff_role = role if role in ('admin', 'user') else ('admin' if appwrite.is_admin_user(aw_user) else 'user')
    return {
        'id': uid,
        'username': aw_user.get('username') or appwrite.username_of(aw_user),
        'display_name': aw_user.get('display_name') or appwrite.display_name_of(aw_user),
        'email': str(aw_user.get('email') or '').strip().lower() or None,
        'role': eff_role,
        'is_active': appwrite.is_active_user(aw_user) if 'status' in aw_user else bool(aw_user.get('is_active', True)),
        'created_at': str(aw_user.get('registration') or aw_user.get('$createdAt') or aw_user.get('created_at') or ''),
        'updated_at': str(aw_user.get('$updatedAt') or aw_user.get('updated_at') or ''),
        'last_login_at': str(aw_user.get('accessedAt') or aw_user.get('last_login_at') or '') or None,
    }


def get_user_by_id(user_id: str) -> dict[str, Any] | None:
    uid = str(user_id or '').strip()
    if not uid or not appwrite.admin_api_configured():
        return None
    try:
        return public_user_dict(appwrite.get_user(uid))
    except appwrite.AppwriteError as exc:
        if exc.status == 404:
            return None
        raise


def list_users() -> list[dict[str, Any]]:
    users = list(_user_map().values())
    users.sort(key=lambda u: (0 if u.get('role') == 'admin' else 1, str(u.get('username') or '')))
    return users


def list_active_auth_sessions(*, user_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    if not appwrite.admin_api_configured():
        return []
    targets = [get_user_by_id(user_id)] if user_id else list_users()
    now_iso = utc_now_iso()
    rows: list[dict[str, Any]] = []
    for u in targets:
        if not u:
            continue
        try:
            sessions = appwrite.list_user_sessions(u['id'])
        except appwrite.AppwriteError:
            continue
        for s in sessions:
            exp = str(s.get('expire') or '')
            if exp and exp < now_iso:
                continue
            rows.append({
                'id': str(s.get('$id') or s.get('id') or ''),
                'user_id': u['id'],
                'username': u['username'],
                'display_name': u['display_name'],
                'role': u['role'],
                'is_active': u['is_active'],
                'ip_address': str(s.get('ip') or ''),
                'user_agent': ' '.join(
                    p for p in (
                        str(s.get('clientName') or '').strip(),
                        str(s.get('clientVersion') or '').strip(),
                        str(s.get('osName') or '').strip(),
                    )
                    if p
                ) or str(s.get('userAgent') or ''),
                'created_at': str(s.get('$createdAt') or s.get('createdAt') or ''),
                'last_seen_at': str(s.get('$updatedAt') or s.get('$createdAt') or ''),
                'expires_at': exp,
            })
    rows.sort(key=lambda r: str(r.get('last_seen_at') or r.get('created_at') or ''), reverse=True)
    return rows[:max(1, min(int(limit), 500))]


def revoke_auth_session_by_id(session_id: str, *, user_id: str | None = None) -> tuple[bool, dict[str, Any] | None]:
    sid = str(session_id or '').strip()
    if not sid or not appwrite.admin_api_configured():
        return False, None
    if user_id:
        try:
            appwrite.delete_user_session(str(user_id), sid)
            return True, get_user_by_id(user_id)
        except appwrite.AppwriteError as exc:
            if exc.status == 404:
                return False, None
            raise
    for s in list_active_auth_sessions(limit=500):
        if s['id'] == sid:
            appwrite.delete_user_session(s['user_id'], sid)
            return True, {'id': s['user_id'], 'username': s['username']}
    return False, None


def revoke_user_auth_sessions(user_id: str) -> None:
    uid = str(user_id or '').strip()
    if not uid or not appwrite.admin_api_configured():
        return
    appwrite.delete_user_sessions(uid)


# ---------------------------------------------------------------------------
# working_sessions collection
# ---------------------------------------------------------------------------

def _norm_ws(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        'id': doc.get('$id') or '',
        'job_id': str(doc.get('job_id') or ''),
        'user_id': str(doc.get('user_id') or '') or None,
        'username': str(doc.get('username') or ''),
        'display_name': str(doc.get('display_name') or doc.get('username') or ''),
        'session_name': str(doc.get('session_name') or doc.get('job_id') or ''),
        'engine': str(doc.get('engine') or ''),
        'kernel': str(doc.get('kernel') or config.DEFAULT_KERNEL),
        'last_model': str(doc.get('last_model') or ''),
        'status': str(doc.get('status') or 'new'),
        'input_tokens': _nonneg_int(doc.get('input_tokens')),
        'cached_tokens': _nonneg_int(doc.get('cached_tokens')),
        'output_tokens': _nonneg_int(doc.get('output_tokens')),
        'reasoning_tokens': _nonneg_int(doc.get('reasoning_tokens')),
        'total_tokens': _nonneg_int(doc.get('total_tokens')),
        'run_count': _nonneg_int(doc.get('run_count')),
        'is_deleted': bool(doc.get('is_deleted', False)),
        'deleted_at': str(doc.get('deleted_at') or '') or None,
        'created_at': str(doc.get('created_at') or doc.get('$createdAt') or ''),
        'updated_at': str(doc.get('updated_at') or doc.get('$updatedAt') or ''),
    }


def _owner_snapshot(user_id: str | None, username: str = '', display_name: str = '') -> tuple[str, str, str]:
    uid = str(user_id or '').strip()
    u_name = str(username or '').strip()
    d_name = str(display_name or '').strip()
    if uid and (not u_name or not d_name):
        info = _safe_user_map().get(uid)
        if info:
            u_name = u_name or str(info.get('username') or '')
            d_name = d_name or str(info.get('display_name') or u_name)
    return _clip_str(uid, 64), _clip_str(u_name, 80), _clip_str(d_name or u_name, 100)


def upsert_working_session(
    *,
    job_id: str,
    user_id: str | None = None,
    username: str = '',
    display_name: str = '',
    session_name: str | None = None,
    engine: str | None = None,
    kernel: str | None = None,
    last_model: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    _require_db()
    clean_job = _clip_str(str(job_id or '').strip(), 128)
    if not clean_job:
        raise ValueError('job_id is required')
    doc_id = _doc_id('ws', clean_job)
    now = utc_now_iso()
    uid, u_name, d_name = _owner_snapshot(user_id, username, display_name)

    existing = None
    try:
        existing = appwrite.get_document(_col('working_sessions'), doc_id)
    except appwrite.AppwriteError as exc:
        if exc.status != 404:
            raise

    if existing is None:
        data = {
            'job_id': clean_job,
            'user_id': uid,
            'username': u_name,
            'display_name': d_name,
            'session_name': _clip_str(str(session_name or '').strip() or clean_job, 120),
            'engine': _clip_str(str(engine or '').strip().lower(), 40),
            'kernel': _clip_str(str(kernel or config.DEFAULT_KERNEL).strip().lower(), 40),
            'last_model': _clip_str(str(last_model or '').strip(), 120),
            'status': _clip_str(str(status or 'new').strip().lower(), 40),
            'input_tokens': 0,
            'cached_tokens': 0,
            'output_tokens': 0,
            'reasoning_tokens': 0,
            'total_tokens': 0,
            'run_count': 0,
            'is_deleted': False,
            'deleted_at': '',
            'created_at': now,
            'updated_at': now,
        }
        try:
            doc = appwrite.create_document(_col('working_sessions'), data, document_id=doc_id, permissions=[])
        except appwrite.AppwriteError as exc:
            if exc.status != 409:
                raise
            doc = appwrite.get_document(_col('working_sessions'), doc_id)
    else:
        patch: dict[str, Any] = {'updated_at': now}
        if uid and not str(existing.get('user_id') or '').strip():
            patch['user_id'] = uid
            patch['username'] = u_name
            patch['display_name'] = d_name
        elif u_name and not str(existing.get('username') or '').strip():
            patch['username'] = u_name
            patch['display_name'] = d_name
        if session_name is not None and str(session_name).strip():
            patch['session_name'] = _clip_str(str(session_name).strip(), 120)
        if engine is not None and str(engine).strip():
            patch['engine'] = _clip_str(str(engine).strip().lower(), 40)
        if kernel is not None and str(kernel).strip():
            patch['kernel'] = _clip_str(str(kernel).strip().lower(), 40)
        if last_model is not None and str(last_model).strip():
            patch['last_model'] = _clip_str(str(last_model).strip(), 120)
        if status is not None and str(status).strip():
            patch['status'] = _clip_str(str(status).strip().lower(), 40)
        doc = appwrite.update_document(_col('working_sessions'), doc_id, patch)

    reset_cache('col:working_sessions')
    return _norm_ws(doc)


def get_working_session(job_id: str) -> dict[str, Any] | None:
    _require_db()
    clean_job = str(job_id or '').strip()
    if not clean_job:
        return None
    try:
        return _norm_ws(appwrite.get_document(_col('working_sessions'), _doc_id('ws', clean_job)))
    except appwrite.AppwriteError as exc:
        if exc.status == 404:
            return None
        raise


def list_working_sessions(
    *,
    user_id: str | None = None,
    include_deleted: bool = False,
    limit: int = 200,
    offset: int = 0,
) -> list[dict[str, Any]]:
    rows = [_norm_ws(d) for d in _list_cached('working_sessions', order_attr='updated_at')]
    uid = str(user_id or '').strip() or None
    out = [
        r for r in rows
        if (uid is None or r['user_id'] == uid) and (include_deleted or not r['is_deleted'])
    ]
    out.sort(key=lambda r: r['updated_at'], reverse=True)
    off = max(0, int(offset))
    lim = max(1, min(int(limit), 500))
    return out[off:off + lim]


def list_all_working_sessions(
    *,
    status: str | None = None,
    user_id: str | None = None,
    engine: str | None = None,
    kernel: str | None = None,
    model: str | None = None,
    q: str | None = None,
    include_deleted: bool = True,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    rows = [_norm_ws(d) for d in _list_cached('working_sessions', order_attr='updated_at')]
    clean_status = str(status or '').strip().lower()
    uid = str(user_id or '').strip() or None
    eng = str(engine or '').strip().lower() or None
    kern = str(kernel or '').strip().lower() or None
    mod = str(model or '').strip().lower() or None
    ql = str(q or '').strip().lower()

    matched = []
    for r in rows:
        if clean_status == 'deleted':
            if not r['is_deleted']:
                continue
        elif clean_status and clean_status != 'all':
            if r['is_deleted']:
                continue
            if clean_status == 'failed' and r['status'] not in ('failed', 'timed_out'):
                continue
            elif clean_status in ('review', 'review_required') and r['status'] not in ('review_required', 'needs_input'):
                continue
            elif clean_status not in ('failed', 'review', 'review_required') and r['status'].lower() != clean_status:
                continue
        elif not include_deleted and r['is_deleted']:
            continue
        if uid and r['user_id'] != uid:
            continue
        if eng and r['engine'].lower() != eng:
            continue
        if kern and r['kernel'].lower() != kern:
            continue
        if mod and r['last_model'].lower() != mod:
            continue
        if date_from and r['updated_at'] < str(date_from):
            continue
        if date_to and r['updated_at'] > str(date_to):
            continue
        if ql and ql not in f"{r['session_name']} {r['job_id']} {r['last_model']} {r['username']} {r['display_name']}".lower():
            continue
        matched.append(r)

    matched.sort(key=lambda r: r['updated_at'], reverse=True)
    total = len(matched)
    off = max(0, int(offset))
    lim = max(1, min(int(limit), 5000))
    return matched[off:off + lim], total


def soft_delete_working_session(job_id: str) -> bool:
    _require_db()
    clean_job = str(job_id or '').strip()
    if not clean_job:
        return False
    doc_id = _doc_id('ws', clean_job)
    try:
        existing = appwrite.get_document(_col('working_sessions'), doc_id)
    except appwrite.AppwriteError as exc:
        if exc.status == 404:
            return False
        raise
    if bool(existing.get('is_deleted')):
        return False
    now = utc_now_iso()
    appwrite.update_document(_col('working_sessions'), doc_id, {'is_deleted': True, 'deleted_at': now, 'updated_at': now})
    reset_cache('col:working_sessions')
    return True


# ---------------------------------------------------------------------------
# token_usage_events collection (append-only, idempotent) + session rollups
# ---------------------------------------------------------------------------

def _norm_tue(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        'id': doc.get('$id') or '',
        'idempotency_key': str(doc.get('idempotency_key') or ''),
        'user_id': str(doc.get('user_id') or '') or None,
        'username': str(doc.get('username') or ''),
        'display_name': str(doc.get('display_name') or doc.get('username') or ''),
        'job_id': str(doc.get('job_id') or ''),
        'session_name_snapshot': str(doc.get('session_name_snapshot') or doc.get('job_id') or ''),
        'engine': str(doc.get('engine') or ''),
        'kernel': str(doc.get('kernel') or config.DEFAULT_KERNEL),
        'model': str(doc.get('model') or ''),
        'event_type': str(doc.get('event_type') or 'build'),
        'input_tokens': _nonneg_int(doc.get('input_tokens')),
        'cached_tokens': _nonneg_int(doc.get('cached_tokens')),
        'output_tokens': _nonneg_int(doc.get('output_tokens')),
        'reasoning_tokens': _nonneg_int(doc.get('reasoning_tokens')),
        'total_tokens': _nonneg_int(doc.get('total_tokens')),
        'duration_s': doc.get('duration_s'),
        'status': str(doc.get('status') or ''),
        'created_at': str(doc.get('created_at') or doc.get('$createdAt') or ''),
    }


def record_token_usage(
    *,
    idempotency_key: str,
    job_id: str,
    user_id: str | None = None,
    username: str = '',
    display_name: str = '',
    session_name: str | None = None,
    engine: str = '',
    kernel: str = 'solidcraft',
    model: str = '',
    event_type: str = 'build',
    usage: dict[str, Any] | None = None,
    duration_s: float | None = None,
    status: str = '',
) -> tuple[bool, dict[str, Any]]:
    _require_db()
    clean_key = _clip_str(str(idempotency_key or '').strip(), 160)
    clean_job = _clip_str(str(job_id or '').strip(), 128)
    if not clean_key or not clean_job:
        raise ValueError('idempotency_key and job_id are required')

    ev_type = event_type if event_type in ('build', 'resume', 'clarify') else 'build'
    u = usage if isinstance(usage, dict) else {}
    in_tok = _nonneg_int(u.get('input_tokens'))
    cached_tok = _nonneg_int(u.get('cached_tokens'))
    out_tok = _nonneg_int(u.get('output_tokens'))
    reason_tok = _nonneg_int(
        u.get('reasoning_tokens') if u.get('reasoning_tokens') is not None else u.get('thought_tokens')
    )
    total_tok = _nonneg_int(u.get('total_tokens'))
    if total_tok == 0 and (in_tok or out_tok or reason_tok):
        total_tok = in_tok + out_tok + reason_tok

    clean_model = _clip_str(str(model or u.get('model') or '').strip(), 120)
    clean_engine = _clip_str(str(engine or '').strip().lower(), 40)
    clean_kernel = _clip_str(str(kernel or config.DEFAULT_KERNEL).strip().lower(), 40)
    clean_status = _clip_str(str(status or '').strip().lower(), 40)
    dur = float(duration_s) if duration_s is not None else 0.0
    now = utc_now_iso()

    ws = upsert_working_session(
        job_id=clean_job,
        user_id=user_id,
        username=username,
        display_name=display_name,
        session_name=session_name,
        engine=clean_engine or None,
        kernel=clean_kernel or None,
        last_model=clean_model or None,
        status=clean_status or None,
    )
    uid, u_name, d_name = _owner_snapshot(user_id or ws.get('user_id'), username or ws.get('username', ''), display_name or ws.get('display_name', ''))
    eff_name = _clip_str(str(session_name or '').strip() or ws['session_name'] or clean_job, 120)

    ev_doc_id = _doc_id('tu', clean_key)
    inserted = True
    try:
        appwrite.create_document(
            _col('token_usage_events'),
            {
                'idempotency_key': clean_key,
                'user_id': uid,
                'username': u_name,
                'display_name': d_name,
                'job_id': clean_job,
                'session_name_snapshot': eff_name,
                'engine': clean_engine,
                'kernel': clean_kernel,
                'model': clean_model,
                'event_type': ev_type,
                'input_tokens': in_tok,
                'cached_tokens': cached_tok,
                'output_tokens': out_tok,
                'reasoning_tokens': reason_tok,
                'total_tokens': total_tok,
                'duration_s': dur,
                'status': clean_status,
                'created_at': now,
            },
            document_id=ev_doc_id,
            permissions=[],
        )
    except appwrite.AppwriteError as exc:
        if exc.status == 409:
            inserted = False
        else:
            raise

    if inserted:
        ws_doc_id = _doc_id('ws', clean_job)
        updated_doc = appwrite.update_document(
            _col('working_sessions'),
            ws_doc_id,
            {
                'input_tokens': ws['input_tokens'] + in_tok,
                'cached_tokens': ws['cached_tokens'] + cached_tok,
                'output_tokens': ws['output_tokens'] + out_tok,
                'reasoning_tokens': ws['reasoning_tokens'] + reason_tok,
                'total_tokens': ws['total_tokens'] + total_tok,
                'run_count': ws['run_count'] + 1,
                'status': clean_status or ws['status'],
                'last_model': clean_model or ws['last_model'],
                'engine': clean_engine or ws['engine'],
                'kernel': clean_kernel or ws['kernel'],
                'updated_at': now,
            },
        )
        ws = _norm_ws(updated_doc)
        reset_cache('col:working_sessions', 'col:token_usage_events')
    return inserted, ws


def _filter_usage_events(
    rows: list[dict[str, Any]],
    *,
    user_id: str | None = None,
    job_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    model: str | None = None,
    engine: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    uid = str(user_id or '').strip() or None
    jid = str(job_id or '').strip() or None
    mod = str(model or '').strip().lower() or None
    eng = str(engine or '').strip().lower() or None
    ev = str(event_type or '').strip().lower() or None
    st = str(status or '').strip().lower() or None
    out = []
    for r in rows:
        if uid and r['user_id'] != uid:
            continue
        if jid and r['job_id'] != jid:
            continue
        if date_from and r['created_at'] < str(date_from):
            continue
        if date_to and r['created_at'] > str(date_to):
            continue
        if mod and r['model'].lower() != mod:
            continue
        if eng and r['engine'].lower() != eng:
            continue
        if ev and r['event_type'].lower() != ev:
            continue
        if st and r['status'].lower() != st:
            continue
        out.append(r)
    return out


def get_usage_events(
    *,
    user_id: str | None = None,
    job_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    model: str | None = None,
    engine: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[dict[str, Any]]:
    rows = [_norm_tue(d) for d in _list_cached('token_usage_events', order_attr='created_at')]
    matched = _filter_usage_events(
        rows, user_id=user_id, job_id=job_id, date_from=date_from, date_to=date_to,
        model=model, engine=engine, event_type=event_type, status=status,
    )
    matched.sort(key=lambda r: r['created_at'], reverse=True)
    off = max(0, int(offset))
    lim = max(1, min(int(limit), 5000))
    return matched[off:off + lim]


def count_usage_events(**kwargs: Any) -> int:
    rows = [_norm_tue(d) for d in _list_cached('token_usage_events', order_attr='created_at')]
    return len(_filter_usage_events(rows, **kwargs))


# ---------------------------------------------------------------------------
# work_records collection (permanent admin-only user work details)
# ---------------------------------------------------------------------------

def _norm_wr(doc: dict[str, Any]) -> dict[str, Any]:
    def _loads(raw: Any, fallback: Any) -> Any:
        try:
            return json.loads(raw) if isinstance(raw, str) and raw.strip() else fallback
        except Exception:
            return fallback

    return {
        'id': str(doc.get('$id') or ''),
        'idempotency_key': str(doc.get('idempotency_key') or ''),
        'user_id': str(doc.get('user_id') or '') or None,
        'username': str(doc.get('username_snapshot') or ''),
        'display_name': str(doc.get('display_name_snapshot') or doc.get('username_snapshot') or ''),
        'job_id': str(doc.get('job_id') or ''),
        'session_name': str(doc.get('session_name_snapshot') or doc.get('job_id') or ''),
        'event_type': str(doc.get('event_type') or 'build'),
        'engine': str(doc.get('engine') or ''),
        'kernel': str(doc.get('kernel') or config.DEFAULT_KERNEL),
        'model': str(doc.get('model') or ''),
        'status': str(doc.get('status') or ''),
        'part_name': str(doc.get('part_name') or ''),
        'prompt_text': str(doc.get('prompt_text') or ''),
        'drawings': _loads(doc.get('drawings_json'), []),
        'outputs': _loads(doc.get('outputs_json'), []),
        'metrics': _loads(doc.get('metrics_json'), {}),
        'validation_summary': str(doc.get('validation_summary') or ''),
        'findings': _loads(doc.get('findings_json'), []),
        'clarification_text': str(doc.get('clarification_text') or ''),
        'interactions': _loads(doc.get('interactions_json'), []),
        'input_tokens': _nonneg_int(doc.get('input_tokens')),
        'cached_tokens': _nonneg_int(doc.get('cached_tokens')),
        'output_tokens': _nonneg_int(doc.get('output_tokens')),
        'reasoning_tokens': _nonneg_int(doc.get('reasoning_tokens')),
        'total_tokens': _nonneg_int(doc.get('total_tokens')),
        'duration_s': doc.get('duration_s'),
        'created_at': str(doc.get('created_at') or doc.get('$createdAt') or ''),
    }


def record_work_detail(
    *,
    idempotency_key: str,
    job_id: str,
    user_id: str | None = None,
    username: str = '',
    display_name: str = '',
    session_name: str = '',
    event_type: str = 'build',
    engine: str = '',
    kernel: str = 'solidcraft',
    model: str = '',
    status: str = '',
    part_name: str = '',
    prompt_text: str = '',
    drawings: list[Any] | None = None,
    outputs: list[Any] | None = None,
    metrics: dict[str, Any] | None = None,
    validation_summary: str = '',
    findings: list[Any] | None = None,
    clarification_text: str = '',
    interactions: list[Any] | None = None,
    usage: dict[str, Any] | None = None,
    duration_s: float | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    _require_db()
    clean_key = _clip_str(str(idempotency_key or '').strip(), 160)
    clean_job = _clip_str(str(job_id or '').strip(), 128)
    if not clean_key or not clean_job:
        raise ValueError('idempotency_key and job_id are required')

    ev_type = event_type if event_type in ('build', 'resume', 'clarify', 'approve') else 'build'
    uid, u_name, d_name = _owner_snapshot(user_id, username, display_name)
    u = usage if isinstance(usage, dict) else {}
    in_tok = _nonneg_int(u.get('input_tokens'))
    cached_tok = _nonneg_int(u.get('cached_tokens'))
    out_tok = _nonneg_int(u.get('output_tokens'))
    reason_tok = _nonneg_int(
        u.get('reasoning_tokens') if u.get('reasoning_tokens') is not None else u.get('thought_tokens')
    )
    total_tok = _nonneg_int(u.get('total_tokens'))
    if total_tok == 0 and (in_tok or out_tok or reason_tok):
        total_tok = in_tok + out_tok + reason_tok

    doc_id = _doc_id('wr', clean_key)
    data = {
        'idempotency_key': clean_key,
        'user_id': uid,
        'username_snapshot': u_name,
        'display_name_snapshot': d_name,
        'job_id': clean_job,
        'session_name_snapshot': _clip_str(str(session_name or clean_job).strip(), 120),
        'event_type': ev_type,
        'engine': _clip_str(str(engine or '').strip().lower(), 40),
        'kernel': _clip_str(str(kernel or config.DEFAULT_KERNEL).strip().lower(), 40),
        'model': _clip_str(str(model or u.get('model') or '').strip(), 120),
        'status': _clip_str(str(status or 'completed').strip().lower(), 40),
        'part_name': _clip_str(str(part_name or '').strip(), 200),
        'prompt_text': _clip_str(str(prompt_text or ''), 16384),
        'drawings_json': _clip_json(list(drawings or []), 4096, '[]'),
        'outputs_json': _clip_json(list(outputs or []), 8192, '[]'),
        'metrics_json': _clip_json(dict(metrics or {}), 4096, '{}'),
        'validation_summary': _clip_str(str(validation_summary or ''), 4096),
        'findings_json': _clip_json(list(findings or []), 16384, '[]'),
        'clarification_text': _clip_str(str(clarification_text or ''), 8192),
        'interactions_json': _clip_json(list(interactions or [])[-30:], 32768, '[]'),
        'input_tokens': in_tok,
        'cached_tokens': cached_tok,
        'output_tokens': out_tok,
        'reasoning_tokens': reason_tok,
        'total_tokens': total_tok,
        'duration_s': float(duration_s) if duration_s is not None else 0.0,
        'created_at': utc_now_iso(),
    }
    try:
        doc = appwrite.create_document(_col('work_records'), data, document_id=doc_id, permissions=[])
        reset_cache('col:work_records')
        return True, _norm_wr(doc)
    except appwrite.AppwriteError as exc:
        if exc.status == 409:
            return False, get_work_record_by_id(doc_id)
        raise


def get_work_record_by_id(record_id: str) -> dict[str, Any] | None:
    _require_db()
    rid = str(record_id or '').strip()
    if not rid:
        return None
    try:
        return _norm_wr(appwrite.get_document(_col('work_records'), rid))
    except appwrite.AppwriteError as exc:
        if exc.status == 404:
            return None
        raise


def _filter_work_records(
    rows: list[dict[str, Any]],
    *,
    user_id: str | None = None,
    job_id: str | None = None,
    status: str | None = None,
    engine: str | None = None,
    kernel: str | None = None,
    event_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
) -> list[dict[str, Any]]:
    uid = str(user_id or '').strip() or None
    jid = str(job_id or '').strip() or None
    st = str(status or '').strip().lower() or None
    eng = str(engine or '').strip().lower() or None
    kern = str(kernel or '').strip().lower() or None
    ev = str(event_type or '').strip().lower() or None
    ql = str(q or '').strip().lower()
    out = []
    for r in rows:
        if uid and r['user_id'] != uid:
            continue
        if jid and r['job_id'] != jid:
            continue
        if st and st != 'all':
            if st == 'failed' and r['status'] not in ('failed', 'timed_out'):
                continue
            elif st in ('review', 'review_required') and r['status'] not in ('review_required', 'needs_input'):
                continue
            elif st not in ('failed', 'review', 'review_required') and r['status'].lower() != st:
                continue
        if eng and r['engine'].lower() != eng:
            continue
        if kern and r['kernel'].lower() != kern:
            continue
        if ev and r['event_type'].lower() != ev:
            continue
        if date_from and r['created_at'] < str(date_from):
            continue
        if date_to and r['created_at'] > str(date_to):
            continue
        if ql:
            hay = f"{r['session_name']} {r['job_id']} {r['part_name']} {r['prompt_text']} {r['username']} {r['display_name']} {r['model']}".lower()
            if ql not in hay:
                continue
        out.append(r)
    return out


def list_work_records(
    *,
    user_id: str | None = None,
    job_id: str | None = None,
    status: str | None = None,
    engine: str | None = None,
    kernel: str | None = None,
    event_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    rows = [_norm_wr(d) for d in _list_cached('work_records', order_attr='created_at')]
    matched = _filter_work_records(
        rows, user_id=user_id, job_id=job_id, status=status, engine=engine,
        kernel=kernel, event_type=event_type, date_from=date_from, date_to=date_to, q=q,
    )
    matched.sort(key=lambda r: r['created_at'], reverse=True)
    off = max(0, int(offset))
    lim = max(1, min(int(limit), 5000))
    return matched[off:off + lim]


def count_work_records(**kwargs: Any) -> int:
    rows = [_norm_wr(d) for d in _list_cached('work_records', order_attr='created_at')]
    return len(_filter_work_records(rows, **kwargs))


# ---------------------------------------------------------------------------
# Admin reporting / aggregations
# ---------------------------------------------------------------------------

def get_admin_usage_summary(*, date_from: str | None = None, date_to: str | None = None) -> list[dict[str, Any]]:
    users = list_users()
    ws_rows = [_norm_ws(d) for d in _list_cached('working_sessions', order_attr='updated_at')]
    tue_rows = _filter_usage_events(
        [_norm_tue(d) for d in _list_cached('token_usage_events', order_attr='created_at')],
        date_from=date_from,
        date_to=date_to,
    )
    wr_rows = [_norm_wr(d) for d in _list_cached('work_records', order_attr='created_at')]

    ws_by_user: dict[str, list[dict[str, Any]]] = {}
    for w in ws_rows:
        if w['user_id']:
            ws_by_user.setdefault(w['user_id'], []).append(w)
    tue_by_user: dict[str, list[dict[str, Any]]] = {}
    for t in tue_rows:
        if t['user_id']:
            tue_by_user.setdefault(t['user_id'], []).append(t)
    wr_by_user: dict[str, int] = {}
    for r in wr_rows:
        if r['user_id']:
            wr_by_user[r['user_id']] = wr_by_user.get(r['user_id'], 0) + 1

    out: list[dict[str, Any]] = []
    for u in users:
        uid = u['id']
        uws = ws_by_user.get(uid, [])
        ut = tue_by_user.get(uid, [])
        last_usage = max((t['created_at'] for t in ut), default=None)
        out.append({
            **u,
            'total_sessions': len(uws),
            'active_sessions': sum(1 for w in uws if not w['is_deleted']),
            'completed_sessions': sum(1 for w in uws if w['status'] == 'completed'),
            'review_sessions': sum(1 for w in uws if w['status'] in ('review_required', 'needs_input')),
            'failed_sessions': sum(1 for w in uws if w['status'] in ('failed', 'timed_out')),
            'deleted_sessions': sum(1 for w in uws if w['is_deleted']),
            'work_record_count': wr_by_user.get(uid, 0),
            'total_tokens': sum(t['total_tokens'] for t in ut),
            'input_tokens': sum(t['input_tokens'] for t in ut),
            'cached_tokens': sum(t['cached_tokens'] for t in ut),
            'output_tokens': sum(t['output_tokens'] for t in ut),
            'reasoning_tokens': sum(t['reasoning_tokens'] for t in ut),
            'run_count': len(ut),
            'last_usage_at': last_usage,
        })
    out.sort(key=lambda r: (-r['total_tokens'], str(r['username'])))
    return out


def get_usage_aggregates(*, date_from: str | None = None, date_to: str | None = None) -> dict[str, list[dict[str, Any]]]:
    rows = _filter_usage_events(
        [_norm_tue(d) for d in _list_cached('token_usage_events', order_attr='created_at')],
        date_from=date_from,
        date_to=date_to,
    )
    daily: dict[str, dict[str, Any]] = {}
    models: dict[str, dict[str, Any]] = {}
    engines: dict[tuple[str, str], dict[str, Any]] = {}
    users: dict[str, dict[str, Any]] = {}

    for r in rows:
        day = (r['created_at'] or '')[:10]
        if day:
            d = daily.setdefault(day, {'day': day, 'total_tokens': 0, 'input_tokens': 0, 'output_tokens': 0, 'run_count': 0})
            d['total_tokens'] += r['total_tokens']
            d['input_tokens'] += r['input_tokens']
            d['output_tokens'] += r['output_tokens']
            d['run_count'] += 1

        m_key = r['model'] or 'unspecified'
        m = models.setdefault(m_key, {'model': m_key, 'total_tokens': 0, 'input_tokens': 0, 'output_tokens': 0, 'run_count': 0})
        m['total_tokens'] += r['total_tokens']
        m['input_tokens'] += r['input_tokens']
        m['output_tokens'] += r['output_tokens']
        m['run_count'] += 1

        e_key = (r['engine'] or 'unspecified', r['kernel'] or 'solidcraft')
        e = engines.setdefault(e_key, {'engine': e_key[0], 'kernel': e_key[1], 'total_tokens': 0, 'run_count': 0})
        e['total_tokens'] += r['total_tokens']
        e['run_count'] += 1

        u_key = r['user_id'] or 'unassigned'
        u = users.setdefault(u_key, {
            'user_id': r['user_id'],
            'username': r['username'] or 'unassigned',
            'display_name': r['display_name'] or r['username'] or 'Unassigned',
            'total_tokens': 0,
            'run_count': 0,
        })
        u['total_tokens'] += r['total_tokens']
        u['run_count'] += 1

    return {
        'daily_tokens': sorted(daily.values(), key=lambda x: x['day'])[-90:],
        'by_model': sorted(models.values(), key=lambda x: (-x['total_tokens'], -x['run_count']))[:12],
        'by_engine': sorted(engines.values(), key=lambda x: (-x['total_tokens'], -x['run_count'])),
        'top_users': sorted(users.values(), key=lambda x: (-x['total_tokens'], -x['run_count']))[:10],
    }


def get_admin_overview_stats(*, date_from: str | None = None, date_to: str | None = None) -> dict[str, Any]:
    users = list_users()
    ws_rows = [_norm_ws(d) for d in _list_cached('working_sessions', order_attr='updated_at')]
    if date_from:
        ws_rows = [w for w in ws_rows if w['updated_at'] >= str(date_from)]
    if date_to:
        ws_rows = [w for w in ws_rows if w['updated_at'] <= str(date_to)]
    tue_rows = _filter_usage_events(
        [_norm_tue(d) for d in _list_cached('token_usage_events', order_attr='created_at')],
        date_from=date_from,
        date_to=date_to,
    )
    wr_count = count_work_records(date_from=date_from, date_to=date_to)
    active_logins = list_active_auth_sessions(limit=500)
    aggs = get_usage_aggregates(date_from=date_from, date_to=date_to)
    return {
        'totals': {
            'total_users': len(users),
            'active_accounts': sum(1 for u in users if u['is_active']),
            'admin_count': sum(1 for u in users if u['role'] == 'admin'),
            'active_logins': len(active_logins),
            'active_login_users': len({s['user_id'] for s in active_logins}),
            'active_users_window': len({t['user_id'] for t in tue_rows if t['user_id']}),
            'total_sessions': len(ws_rows),
            'active_sessions': sum(1 for w in ws_rows if not w['is_deleted']),
            'deleted_sessions': sum(1 for w in ws_rows if w['is_deleted']),
            'completed_sessions': sum(1 for w in ws_rows if w['status'] == 'completed'),
            'running_sessions': sum(1 for w in ws_rows if not w['is_deleted'] and w['status'] == 'running'),
            'review_sessions': sum(1 for w in ws_rows if not w['is_deleted'] and w['status'] in ('review_required', 'needs_input')),
            'failed_sessions': sum(1 for w in ws_rows if w['status'] in ('failed', 'timed_out')),
            'stopped_sessions': sum(1 for w in ws_rows if w['status'] == 'stopped'),
            'work_record_count': wr_count,
            'total_tokens': sum(t['total_tokens'] for t in tue_rows),
            'input_tokens': sum(t['input_tokens'] for t in tue_rows),
            'cached_tokens': sum(t['cached_tokens'] for t in tue_rows),
            'output_tokens': sum(t['output_tokens'] for t in tue_rows),
            'reasoning_tokens': sum(t['reasoning_tokens'] for t in tue_rows),
            'run_count': len(tue_rows),
        },
        **aggs,
    }


# ---------------------------------------------------------------------------
# audit_logs collection & unified activity feed
# ---------------------------------------------------------------------------

def _norm_audit(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        'id': str(doc.get('$id') or ''),
        'actor_user_id': str(doc.get('actor_user_id') or '') or None,
        'actor_username': str(doc.get('actor_username') or 'system'),
        'action': str(doc.get('action') or ''),
        'target_type': str(doc.get('target_type') or ''),
        'target_id': str(doc.get('target_id') or ''),
        'detail_json': str(doc.get('detail_json') or '{}'),
        'created_at': str(doc.get('created_at') or doc.get('$createdAt') or ''),
    }


def log_audit(
    *,
    actor_user_id: str | None,
    action: str,
    target_type: str = '',
    target_id: str = '',
    actor_username: str = '',
    detail: dict[str, Any] | None = None,
) -> None:
    if not appwrite.db_configured():
        return
    uid, u_name, _ = _owner_snapshot(actor_user_id, actor_username, '')
    try:
        appwrite.create_document(
            _col('audit_logs'),
            {
                'actor_user_id': uid,
                'actor_username': u_name or 'system',
                'action': _clip_str(action, 80),
                'target_type': _clip_str(target_type, 40),
                'target_id': _clip_str(target_id, 128),
                'detail_json': _clip_json(detail or {}, 4096, '{}'),
                'created_at': utc_now_iso(),
            },
            permissions=[],
        )
        reset_cache('col:audit_logs')
    except Exception:
        pass


def _filter_audit(
    rows: list[dict[str, Any]],
    *,
    action: str | None = None,
    actor_user_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
) -> list[dict[str, Any]]:
    act = str(action or '').strip().lower() or None
    auid = str(actor_user_id or '').strip() or None
    ql = str(q or '').strip().lower()
    out = []
    for r in rows:
        if act and r['action'].lower() != act:
            continue
        if auid and r['actor_user_id'] != auid:
            continue
        if date_from and r['created_at'] < str(date_from):
            continue
        if date_to and r['created_at'] > str(date_to):
            continue
        if ql and ql not in f"{r['action']} {r['target_id']} {r['detail_json']} {r['actor_username']}".lower():
            continue
        out.append(r)
    return out


def list_audit_logs(
    *,
    action: str | None = None,
    actor_user_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    rows = [_norm_audit(d) for d in _list_cached('audit_logs', order_attr='created_at')]
    matched = _filter_audit(rows, action=action, actor_user_id=actor_user_id, date_from=date_from, date_to=date_to, q=q)
    matched.sort(key=lambda r: r['created_at'], reverse=True)
    off = max(0, int(offset))
    lim = max(1, min(int(limit), 500))
    return matched[off:off + lim]


def count_audit_logs(**kwargs: Any) -> int:
    rows = [_norm_audit(d) for d in _list_cached('audit_logs', order_attr='created_at')]
    return len(_filter_audit(rows, **kwargs))


def get_unified_activity_feed(*, limit: int = 80) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 300))
    audits = list_audit_logs(limit=lim)
    runs = get_usage_events(limit=lim)
    items: list[dict[str, Any]] = []
    for r in audits:
        actor = r['actor_username'] or 'system'
        items.append({
            'kind': 'audit',
            'created_at': r['created_at'],
            'actor': actor,
            'actor_username': r['actor_username'],
            'action': r['action'],
            'target_type': r['target_type'],
            'target_id': r['target_id'],
            'status': 'warning' if any(k in r['action'] for k in ('fail', 'stop', 'revok')) else 'info',
            'summary': f"{actor}: {r['action']} ({r['target_type']}:{r['target_id']})",
            'detail': r['detail_json'],
        })
    for r in runs:
        actor = r['display_name'] or r['username'] or 'unassigned'
        st = r['status'].lower()
        lvl = 'ok' if st == 'completed' else ('warning' if st in ('review_required', 'needs_input', 'stopped') else ('error' if st in ('failed', 'timed_out') else 'info'))
        items.append({
            'kind': 'run',
            'created_at': r['created_at'],
            'actor': actor,
            'actor_username': r['username'],
            'action': f"{r['event_type']}_{st or 'done'}",
            'target_type': 'session',
            'target_id': r['job_id'],
            'status': lvl,
            'summary': f"{actor} ran {r['session_name_snapshot']} ({r['engine'] or 'cad'}/{r['kernel']} · {r['model'] or 'default'}) — {r['total_tokens']:,} tokens",
            'tokens': r['total_tokens'],
            'duration_s': r['duration_s'],
        })
    items.sort(key=lambda x: str(x.get('created_at') or ''), reverse=True)
    return items[:lim]


def database_status() -> dict[str, Any]:
    col_statuses: dict[str, str] = {}
    ok = appwrite.db_configured()
    if ok:
        for key in ('working_sessions', 'token_usage_events', 'work_records', 'audit_logs'):
            cid = _col(key)
            try:
                appwrite.get_collection(cid)
                col_statuses[key] = 'ok'
            except appwrite.AppwriteError as exc:
                col_statuses[key] = f'error ({exc.status})'
                ok = False
    return {
        'provider': 'appwrite',
        'configured': appwrite.db_configured(),
        'endpoint': appwrite.endpoint(),
        'project_id': appwrite.project_id(),
        'database_id': appwrite.database_id() if appwrite.db_configured() else '',
        'healthy': ok,
        'collections': col_statuses,
    }
