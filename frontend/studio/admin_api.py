"""Admin-only HTTP API endpoints for the dedicated Admin Console (/admin)."""

from __future__ import annotations

import csv
import io
import os
import platform
import re
import shutil
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import appwrite, auth, builds, config, db, kernels, sessions

_STARTED_AT_ISO = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
_BUILD_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


def _csv_safe(value: Any) -> str:
    s = '' if value is None else str(value)
    if s and s[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + s
    return s


def _build_csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\r\n')
    writer.writerow([_csv_safe(h) for h in headers])
    for row in rows:
        writer.writerow([_csv_safe(v) for v in row])
    return buf.getvalue().encode('utf-8-sig')


def _send_csv(handler: Any, filename: str, data: bytes) -> None:
    safe_name = re.sub(r'[^A-Za-z0-9._-]+', '_', filename).strip('._') or 'export.csv'
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/csv; charset=utf-8')
    handler.send_header('Content-Disposition', f'attachment; filename="{safe_name}"')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Content-Length', str(len(data)))
    handler._send_cors_headers()
    handler.end_headers()
    handler.wfile.write(data)


def _parse_date_range(qs: dict[str, list[str]]) -> tuple[str | None, str | None]:
    days_raw = (qs.get('days', [''])[0] or '').strip().lower()
    date_from = (qs.get('from', [''])[0] or '').strip() or None
    date_to = (qs.get('to', [''])[0] or '').strip() or None
    if date_from and len(date_from) == 10:
        date_from = f'{date_from}T00:00:00Z'
    if date_to and len(date_to) == 10:
        date_to = f'{date_to}T23:59:59Z'
    if not date_from and days_raw in ('1', 'today', '7', '30', '90'):
        now = datetime.now(timezone.utc)
        if days_raw in ('1', 'today'):
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            start = now - timedelta(days=int(days_raw))
        date_from = start.strftime('%Y-%m-%dT%H:%M:%SZ')
    return date_from, date_to


def _parse_int(raw: str, default: int, *, minimum: int = 0, maximum: int = 1000) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = default
    return max(minimum, min(val, maximum))


def _backend_health_snapshot() -> dict[str, Any]:
    sc_fn = config.server_attr('get_solidcraft_args', kernels.get_solidcraft_args)
    sw_fn = config.server_attr('get_solidworks_status', kernels.get_solidworks_status)
    try:
        _, sc_live, _ = sc_fn()
    except Exception:
        sc_live = False
    try:
        sw_status = sw_fn()
    except Exception:
        sw_status = {'available': False, 'status': 'UNKNOWN'}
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
    return {
        'solidcraft': {
            'connected': bool(sc_live),
            'status': 'ONLINE' if sc_live else 'HEADLESS READY',
            'cli_found': bool(shutil.which('solidcraft-cli') or Path(r'C:\Program Files\SolidCraft\solidcraft-cli.exe').is_file()),
        },
        'solidworks': {
            'available': bool(sw_status.get('available')),
            'status': str(sw_status.get('status') or ('AVAILABLE' if sw_status.get('available') else 'UNAVAILABLE')),
        },
        'codex_acp': {
            'available': bool(codex_status.get('available')),
            'status': str(codex_status.get('status') or 'UNAVAILABLE'),
        },
        'api_agent': {
            'available': bool(api_status.get('available')),
            'status': str(api_status.get('status') or 'UNAVAILABLE'),
        },
    }


def _system_info_payload() -> dict[str, Any]:
    db_path = db.get_db_path()
    wal_path = Path(str(db_path) + '-wal')
    shm_path = Path(str(db_path) + '-shm')
    db_bytes = db_path.stat().st_size if db_path.is_file() else 0
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
    shm_bytes = shm_path.stat().st_size if shm_path.is_file() else 0

    jobs_dir = sessions._jobs_dir()
    job_count = 0
    jobs_bytes = 0
    if jobs_dir.is_dir():
        try:
            for entry in jobs_dir.iterdir():
                if not entry.is_dir():
                    continue
                job_count += 1
                try:
                    for fp in entry.rglob('*'):
                        if fp.is_file():
                            jobs_bytes += fp.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass

    port_raw = os.environ.get('CAD_STUDIO_PORT', '').strip() or '8080'
    host = os.environ.get('CAD_STUDIO_HOST', '127.0.0.1').strip() or '127.0.0.1'
    return {
        'ok': True,
        'server': {
            'host': host,
            'port': port_raw,
            'started_at': _STARTED_AT_ISO,
            'python_version': platform.python_version(),
            'platform': f'{platform.system()} {platform.release()}',
            'executable_name': Path(sys.executable).name,
        },
        'database': {
            'path': str(db_path),
            'schema_version': db.SCHEMA_VERSION,
            'size_bytes': db_bytes,
            'wal_bytes': wal_bytes,
            'shm_bytes': shm_bytes,
        },
        'storage': {
            'jobs_dir': str(jobs_dir),
            'job_folder_count': job_count,
            'jobs_size_bytes': jobs_bytes,
        },
        'auth': {
            'provider': 'appwrite',
            'configured': appwrite.configured(),
            'endpoint': appwrite.endpoint(),
            'project_id': appwrite.project_id(),
            'admin_label': appwrite.admin_label(),
            'signup_enabled': True,
            'cookie_secure': os.environ.get('CAD_STUDIO_COOKIE_SECURE', '').strip().lower() in ('1', 'true', 'yes'),
            'session_ttl_h': os.environ.get('CAD_STUDIO_SESSION_TTL_H', '168').strip() or '168',
        },
        'backends': _backend_health_snapshot(),
    }


def _require_admin_actor(handler: Any) -> dict[str, Any] | None:
    try:
        return auth.require_admin(handler)
    except auth.AuthError as exc:
        handler.send_json({'ok': False, 'error': exc.message}, exc.status)
        return None


def dispatch(handler: Any, method: str, parsed: Any) -> bool:
    path = parsed.path
    if not path.startswith('/api/admin/'):
        return False

    qs = urllib.parse.parse_qs(parsed.query)

    if method == 'GET':
        if path == '/api/admin/overview':
            if not _require_admin_actor(handler):
                return True
            date_from, date_to = _parse_date_range(qs)
            stats = db.get_admin_overview_stats(date_from=date_from, date_to=date_to)
            live_builds = builds._list_active_builds()
            stats['totals']['live_builds'] = len(live_builds)
            stats['totals']['admin_count'] = auth.count_appwrite_admins()
            handler.send_json({
                'ok': True,
                'range': {'from': date_from, 'to': date_to},
                'live_builds': live_builds,
                'backends': _backend_health_snapshot(),
                **stats,
            })
            return True

        if path == '/api/admin/activity':
            if not _require_admin_actor(handler):
                return True
            limit = _parse_int((qs.get('limit', ['80'])[0] or ''), 80, minimum=1, maximum=300)
            items = db.get_unified_activity_feed(limit=limit)
            live_items = [
                {
                    'kind': 'live',
                    'created_at': b['started_at'],
                    'actor': b['display_name'] or b['username'] or 'unknown',
                    'actor_username': b['username'],
                    'action': 'build_running',
                    'target_type': 'build',
                    'target_id': b['job_id'] or b['build_id'],
                    'status': 'live',
                    'summary': f"{b['display_name'] or b['username'] or 'User'} is building {b['session_name'] or b['build_id']} ({b['engine'] or 'cad'}/{b['kernel']})",
                    'build_id': b['build_id'],
                    'elapsed_s': b['elapsed_s'],
                }
                for b in builds._list_active_builds()
            ]
            handler.send_json({'ok': True, 'items': live_items + items, 'live_count': len(live_items)})
            return True

        if path == '/api/admin/builds/active':
            if not _require_admin_actor(handler):
                return True
            handler.send_json({'ok': True, 'builds': builds._list_active_builds()})
            return True

        if path == '/api/admin/auth_sessions':
            actor = _require_admin_actor(handler)
            if not actor:
                return True
            uid_raw = (qs.get('user_id', [''])[0] or '').strip()
            uid = uid_raw or None
            limit = _parse_int((qs.get('limit', ['200'])[0] or ''), 200, minimum=1, maximum=500)
            rows = auth.attach_appwrite_roles(db.list_active_auth_sessions(user_id=uid, limit=limit), id_key='user_id')
            handler.send_json({
                'ok': True,
                'sessions': rows,
                'current_auth_session_id': actor.get('auth_session_id'),
            })
            return True

        if path == '/api/admin/sessions':
            if not _require_admin_actor(handler):
                return True
            date_from, date_to = _parse_date_range(qs)
            uid_raw = (qs.get('user_id', [''])[0] or '').strip()
            uid = uid_raw or None
            include_deleted = (qs.get('include_deleted', ['1'])[0] or '1') not in ('0', 'false', 'no')
            limit = _parse_int((qs.get('limit', ['100'])[0] or ''), 100, minimum=1, maximum=500)
            offset = _parse_int((qs.get('offset', ['0'])[0] or ''), 0, minimum=0, maximum=100000)
            rows, total = db.list_all_working_sessions(
                status=(qs.get('status', [''])[0] or '').strip() or None,
                user_id=uid,
                engine=(qs.get('engine', [''])[0] or '').strip() or None,
                kernel=(qs.get('kernel', [''])[0] or '').strip() or None,
                model=(qs.get('model', [''])[0] or '').strip() or None,
                q=(qs.get('q', [''])[0] or '').strip() or None,
                include_deleted=include_deleted,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
                offset=offset,
            )
            live_ids = builds._active_job_ids()
            for row in rows:
                row['is_live'] = row.get('job_id') in live_ids
            handler.send_json({'ok': True, 'sessions': rows, 'total': total, 'limit': limit, 'offset': offset})
            return True

        if path == '/api/admin/usage/analytics':
            if not _require_admin_actor(handler):
                return True
            date_from, date_to = _parse_date_range(qs)
            handler.send_json({'ok': True, **db.get_usage_aggregates(date_from=date_from, date_to=date_to)})
            return True

        if path == '/api/admin/usage/events':
            if not _require_admin_actor(handler):
                return True
            date_from, date_to = _parse_date_range(qs)
            uid_raw = (qs.get('user_id', [''])[0] or '').strip()
            uid = uid_raw or None
            kwargs = {
                'user_id': uid,
                'job_id': (qs.get('job_id', [''])[0] or '').strip() or None,
                'date_from': date_from,
                'date_to': date_to,
                'model': (qs.get('model', [''])[0] or '').strip() or None,
                'engine': (qs.get('engine', [''])[0] or '').strip() or None,
                'event_type': (qs.get('event_type', [''])[0] or '').strip() or None,
                'status': (qs.get('status', [''])[0] or '').strip() or None,
            }
            limit = _parse_int((qs.get('limit', ['100'])[0] or ''), 100, minimum=1, maximum=1000)
            offset = _parse_int((qs.get('offset', ['0'])[0] or ''), 0, minimum=0, maximum=100000)
            events = db.get_usage_events(limit=limit, offset=offset, **kwargs)
            total = db.count_usage_events(**kwargs)
            handler.send_json({'ok': True, 'events': events, 'total': total, 'limit': limit, 'offset': offset})
            return True

        if path == '/api/admin/audit':
            if not _require_admin_actor(handler):
                return True
            date_from, date_to = _parse_date_range(qs)
            actor_raw = (qs.get('actor_user_id', [''])[0] or '').strip()
            actor_uid = actor_raw or None
            kwargs = {
                'action': (qs.get('action', [''])[0] or '').strip() or None,
                'actor_user_id': actor_uid,
                'date_from': date_from,
                'date_to': date_to,
                'q': (qs.get('q', [''])[0] or '').strip() or None,
            }
            limit = _parse_int((qs.get('limit', ['100'])[0] or ''), 100, minimum=1, maximum=500)
            offset = _parse_int((qs.get('offset', ['0'])[0] or ''), 0, minimum=0, maximum=100000)
            logs = db.list_audit_logs(limit=limit, offset=offset, **kwargs)
            total = db.count_audit_logs(**kwargs)
            handler.send_json({'ok': True, 'logs': logs, 'total': total, 'limit': limit, 'offset': offset})
            return True

        if path == '/api/admin/system':
            if not _require_admin_actor(handler):
                return True
            handler.send_json(_system_info_payload())
            return True

        if path == '/api/admin/export/usage.csv':
            actor = _require_admin_actor(handler)
            if not actor:
                return True
            date_from, date_to = _parse_date_range(qs)
            uid_raw = (qs.get('user_id', [''])[0] or '').strip()
            uid = uid_raw or None
            rows = db.get_usage_events(
                user_id=uid,
                job_id=(qs.get('job_id', [''])[0] or '').strip() or None,
                date_from=date_from,
                date_to=date_to,
                model=(qs.get('model', [''])[0] or '').strip() or None,
                engine=(qs.get('engine', [''])[0] or '').strip() or None,
                event_type=(qs.get('event_type', [''])[0] or '').strip() or None,
                status=(qs.get('status', [''])[0] or '').strip() or None,
                limit=5000,
                offset=0,
            )
            csv_bytes = _build_csv_bytes(
                ['timestamp', 'username', 'session_name', 'job_id', 'event_type', 'engine', 'kernel', 'model', 'status', 'duration_s', 'input_tokens', 'cached_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens'],
                [
                    [
                        r.get('created_at'), r.get('username') or '', r.get('session_name_snapshot'),
                        r.get('job_id'), r.get('event_type'), r.get('engine'), r.get('kernel'),
                        r.get('model'), r.get('status'), r.get('duration_s'),
                        r.get('input_tokens'), r.get('cached_tokens'), r.get('output_tokens'),
                        r.get('reasoning_tokens'), r.get('total_tokens'),
                    ]
                    for r in rows
                ],
            )
            db.log_audit(actor_user_id=actor['id'], action='admin_csv_exported', target_type='export', target_id='usage.csv', detail={'rows': len(rows)})
            _send_csv(handler, 'cad_studio_token_usage.csv', csv_bytes)
            return True

        if path == '/api/admin/export/sessions.csv':
            actor = _require_admin_actor(handler)
            if not actor:
                return True
            date_from, date_to = _parse_date_range(qs)
            uid_raw = (qs.get('user_id', [''])[0] or '').strip()
            uid = uid_raw or None
            include_deleted = (qs.get('include_deleted', ['1'])[0] or '1') not in ('0', 'false', 'no')
            rows, _ = db.list_all_working_sessions(
                status=(qs.get('status', [''])[0] or '').strip() or None,
                user_id=uid,
                engine=(qs.get('engine', [''])[0] or '').strip() or None,
                kernel=(qs.get('kernel', [''])[0] or '').strip() or None,
                model=(qs.get('model', [''])[0] or '').strip() or None,
                q=(qs.get('q', [''])[0] or '').strip() or None,
                include_deleted=include_deleted,
                date_from=date_from,
                date_to=date_to,
                limit=5000,
                offset=0,
            )
            csv_bytes = _build_csv_bytes(
                ['job_id', 'session_name', 'username', 'engine', 'kernel', 'model', 'status', 'deleted', 'run_count', 'input_tokens', 'cached_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens', 'created_at', 'updated_at'],
                [
                    [
                        r.get('job_id'), r.get('session_name'), r.get('username') or '',
                        r.get('engine'), r.get('kernel'), r.get('last_model'),
                        r.get('status'), bool(r.get('is_deleted')), r.get('run_count'),
                        r.get('input_tokens'), r.get('cached_tokens'), r.get('output_tokens'),
                        r.get('reasoning_tokens'), r.get('total_tokens'),
                        r.get('created_at'), r.get('updated_at'),
                    ]
                    for r in rows
                ],
            )
            db.log_audit(actor_user_id=actor['id'], action='admin_csv_exported', target_type='export', target_id='sessions.csv', detail={'rows': len(rows)})
            _send_csv(handler, 'cad_studio_sessions.csv', csv_bytes)
            return True

    elif method == 'POST':
        m_stop = re.fullmatch(r'/api/admin/builds/([^/]+)/stop', path)
        if m_stop:
            actor = _require_admin_actor(handler)
            if not actor:
                return True
            build_id = urllib.parse.unquote(m_stop.group(1)).strip()
            if not _BUILD_ID_RE.fullmatch(build_id):
                handler.send_json({'ok': False, 'error': 'Invalid build id'}, 400)
                return True
            stopped = builds._stop_active_build(build_id)
            db.log_audit(
                actor_user_id=actor['id'],
                action='admin_build_stopped',
                target_type='build',
                target_id=build_id,
                detail={'stopped_count': stopped},
            )
            handler.send_json({'ok': True, 'build_id': build_id, 'stopped': stopped})
            return True

        m_rev = re.fullmatch(r'/api/admin/auth_sessions/(\d+)/revoke', path)
        if m_rev:
            actor = _require_admin_actor(handler)
            if not actor:
                return True
            sid = int(m_rev.group(1))
            target = db.get_auth_session_by_id(sid)
            if not target:
                handler.send_json({'ok': False, 'error': 'Login session not found'}, 404)
                return True
            if target.get('appwrite_session_id') and appwrite.admin_api_configured():
                try:
                    appwrite.delete_user_session(target['user_id'], target['appwrite_session_id'])
                except appwrite.AppwriteError:
                    pass
            revoked = db.revoke_auth_session_by_id(sid)
            db.log_audit(
                actor_user_id=actor['id'],
                action='admin_session_revoked',
                target_type='auth_session',
                target_id=str(sid),
                detail={'user_id': target.get('user_id'), 'username': target.get('username')},
            )
            handler.send_json({'ok': True, 'revoked': revoked, 'session_id': sid})
            return True

        m_rev_all = re.fullmatch(r'/api/admin/users/([A-Za-z0-9._-]{1,64})/revoke_sessions', path)
        if m_rev_all:
            actor = _require_admin_actor(handler)
            if not actor:
                return True
            uid = m_rev_all.group(1)
            target_user = db.get_user_by_id(uid)
            if not target_user:
                handler.send_json({'ok': False, 'error': 'User not found'}, 404)
                return True
            if appwrite.admin_api_configured():
                try:
                    appwrite.delete_user_sessions(uid)
                except appwrite.AppwriteError:
                    pass
            db.revoke_user_auth_sessions(uid)
            db.log_audit(
                actor_user_id=actor['id'],
                action='admin_user_sessions_revoked',
                target_type='user',
                target_id=str(uid),
                detail={'username': target_user.get('username')},
            )
            handler.send_json({'ok': True, 'user_id': uid})
            return True

        m_del = re.fullmatch(r'/api/admin/sessions/([A-Za-z0-9._-]+)/delete', path)
        if m_del:
            actor = _require_admin_actor(handler)
            if not actor:
                return True
            job_id = m_del.group(1)
            if not config.SESSION_ID_RE.fullmatch(job_id):
                handler.send_json({'ok': False, 'error': 'Invalid session id'}, 400)
                return True
            if sessions._resolve_session_dir(job_id) is not None:
                res = sessions._delete_session(job_id)
                ok = bool(res.get('ok'))
                if not ok:
                    handler.send_json(res, 400)
                    return True
            else:
                ok = db.soft_delete_working_session(job_id)
                if not ok:
                    handler.send_json({'ok': False, 'error': 'Session not found or already deleted'}, 404)
                    return True
            db.log_audit(
                actor_user_id=actor['id'],
                action='admin_session_deleted',
                target_type='session',
                target_id=job_id,
            )
            handler.send_json({'ok': True, 'job_id': job_id})
            return True

    return False
