"""SQLite database layer for Appwrite user mirrors, login sessions, and token usage.

Appwrite Auth is the identity provider; the local ``users`` table mirrors
Appwrite accounts keyed by their Appwrite ``$id`` for profile and usage
bookkeeping only. User roles are never stored locally — they come from Appwrite
labels at runtime. Legacy v1 SQLite databases (local scrypt passwords + integer
user IDs) and v2 databases (with a local ``role`` column) are upgraded in place
while preserving working-session and token usage history.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config

SCHEMA_VERSION = 3

_WRITE_LOCK = threading.RLock()
_LOCAL = threading.local()
_ALL_CONNS: list[sqlite3.Connection] = []
_INITIALIZED_PATHS: set[str] = set()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id            TEXT    PRIMARY KEY,
    username      TEXT    NOT NULL DEFAULT '' COLLATE NOCASE,
    display_name  TEXT    NOT NULL DEFAULT '',
    email         TEXT    UNIQUE COLLATE NOCASE,
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id             TEXT    NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash          TEXT    NOT NULL UNIQUE,
    appwrite_session_id TEXT    NOT NULL DEFAULT '',
    created_at          TEXT    NOT NULL,
    expires_at          TEXT    NOT NULL,
    last_seen_at        TEXT    NOT NULL,
    revoked_at          TEXT,
    ip_address          TEXT    NOT NULL DEFAULT '',
    user_agent          TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_exp  ON auth_sessions(expires_at);

CREATE TABLE IF NOT EXISTS working_sessions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           TEXT    NOT NULL UNIQUE,
    user_id          TEXT    REFERENCES users(id) ON DELETE SET NULL,
    session_name     TEXT    NOT NULL,
    engine           TEXT    NOT NULL DEFAULT '',
    kernel           TEXT    NOT NULL DEFAULT 'solidcraft',
    last_model       TEXT    NOT NULL DEFAULT '',
    status           TEXT    NOT NULL DEFAULT 'new',
    input_tokens     INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    cached_tokens    INTEGER NOT NULL DEFAULT 0 CHECK (cached_tokens >= 0),
    output_tokens    INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    reasoning_tokens INTEGER NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0),
    total_tokens     INTEGER NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
    run_count        INTEGER NOT NULL DEFAULT 0 CHECK (run_count >= 0),
    is_deleted       INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
    deleted_at       TEXT,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_working_sessions_user_updated
    ON working_sessions(user_id, is_deleted, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_working_sessions_status_updated
    ON working_sessions(is_deleted, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_working_sessions_updated
    ON working_sessions(updated_at DESC);

CREATE TABLE IF NOT EXISTS token_usage_events (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key       TEXT    NOT NULL UNIQUE,
    user_id               TEXT    REFERENCES users(id) ON DELETE SET NULL,
    working_session_id    INTEGER REFERENCES working_sessions(id) ON DELETE SET NULL,
    session_name_snapshot TEXT    NOT NULL,
    job_id                TEXT    NOT NULL,
    engine                TEXT    NOT NULL DEFAULT '',
    kernel                TEXT    NOT NULL DEFAULT 'solidcraft',
    model                 TEXT    NOT NULL DEFAULT '',
    event_type            TEXT    NOT NULL DEFAULT 'build'
                          CHECK (event_type IN ('build', 'resume', 'clarify')),
    input_tokens          INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    cached_tokens         INTEGER NOT NULL DEFAULT 0 CHECK (cached_tokens >= 0),
    output_tokens         INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    reasoning_tokens      INTEGER NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0),
    total_tokens          INTEGER NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
    duration_s            REAL,
    status                TEXT    NOT NULL DEFAULT '',
    created_at            TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_user_created    ON token_usage_events(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_session_created ON token_usage_events(working_session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_model_created   ON token_usage_events(model, created_at DESC);

CREATE TABLE IF NOT EXISTS audit_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id TEXT    REFERENCES users(id) ON DELETE SET NULL,
    action        TEXT    NOT NULL,
    target_type   TEXT    NOT NULL DEFAULT '',
    target_id     TEXT    NOT NULL DEFAULT '',
    detail_json   TEXT    NOT NULL DEFAULT '{}',
    created_at    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def get_db_path() -> Path:
    env_override = os.environ.get('CAD_STUDIO_DB_PATH', '').strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    return Path(config.server_attr('DB_PATH', config.DB_PATH)).resolve()


def _configure_connection(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON;')
    conn.execute('PRAGMA busy_timeout = 5000;')
    conn.execute('PRAGMA journal_mode = WAL;')
    conn.execute('PRAGMA synchronous = NORMAL;')


def get_conn(db_path: Path | None = None) -> sqlite3.Connection:
    target = Path(db_path).resolve() if db_path is not None else get_db_path()
    target_str = str(target)
    conns: dict[str, sqlite3.Connection] = getattr(_LOCAL, 'conns', None) or {}
    conn = conns.get(target_str)
    if conn is None or not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(target_str, timeout=10.0, isolation_level=None, check_same_thread=False)
        _configure_connection(conn)
        with _WRITE_LOCK:
            _ALL_CONNS.append(conn)
        conns[target_str] = conn
        _LOCAL.conns = conns
    if target_str not in _INITIALIZED_PATHS:
        init_db(target)
    return conn


def close_thread_connections() -> None:
    conns: dict[str, sqlite3.Connection] = getattr(_LOCAL, 'conns', None) or {}
    for conn in list(conns.values()):
        try:
            conn.close()
        except Exception:
            pass
    _LOCAL.conns = {}


def close_all_connections() -> None:
    """Close every SQLite connection opened across all threads (clean shutdown / tests)."""
    with _WRITE_LOCK:
        pending = list(_ALL_CONNS)
        _ALL_CONNS.clear()
    for conn in pending:
        try:
            conn.close()
        except Exception:
            pass
    _LOCAL.conns = {}


def reset_db_cache() -> None:
    """Clear initialized-path cache and close all open connections (for tests)."""
    close_all_connections()
    with _WRITE_LOCK:
        _INITIALIZED_PATHS.clear()


def _exec_schema_statements(conn: sqlite3.Connection, sql: str) -> None:
    """Execute schema statements individually (safe inside an explicit transaction)."""
    for raw in sql.split(';'):
        stmt = raw.strip()
        if stmt:
            conn.execute(stmt)


def _is_legacy_schema(conn: sqlite3.Connection) -> bool:
    try:
        cols = conn.execute('PRAGMA table_info(users);').fetchall()
    except sqlite3.Error:
        return False
    if not cols:
        return False
    return any(str(c['name']) == 'password_hash' for c in cols) or any(
        str(c['name']) == 'id' and 'INT' in str(c['type']).upper() for c in cols
    )


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Rebuild legacy local-password tables with Appwrite string IDs.

    Existing users become inactive ``legacy-<id>`` rows so their working
    sessions and token ledger remain queryable in the admin console. Their
    local login sessions are dropped (Appwrite sessions must be re-established).
    Signing into the matching Appwrite email re-links the history automatically.
    """
    legacy_users = [dict(r) for r in conn.execute('SELECT * FROM users').fetchall()]
    legacy_working = [dict(r) for r in conn.execute('SELECT * FROM working_sessions').fetchall()]
    legacy_usage = [dict(r) for r in conn.execute('SELECT * FROM token_usage_events').fetchall()]
    legacy_audit = [dict(r) for r in conn.execute('SELECT * FROM audit_logs').fetchall()]
    id_map = {str(u['id']): f"legacy-{u['id']}" for u in legacy_users}

    was_fk = bool(conn.execute('PRAGMA foreign_keys;').fetchone()[0])
    conn.execute('PRAGMA foreign_keys = OFF;')
    conn.execute('BEGIN IMMEDIATE')
    try:
        for table in ('token_usage_events', 'working_sessions', 'auth_sessions', 'users', 'audit_logs'):
            conn.execute(f'DROP TABLE IF EXISTS {table};')
        _exec_schema_statements(conn, _SCHEMA_SQL)
        now = utc_now_iso()
        for u in legacy_users:
            new_id = id_map[str(u['id'])]
            conn.execute(
                """
                INSERT INTO users (id, username, display_name, email, is_active, created_at, updated_at, last_login_at)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    new_id,
                    str(u.get('username') or '').lower(),
                    str(u.get('display_name') or ''),
                    u.get('email'),
                    str(u.get('created_at') or now),
                    now,
                    u.get('last_login_at'),
                ),
            )
        for row in legacy_working:
            uid = id_map.get(str(row.get('user_id'))) if row.get('user_id') is not None else None
            conn.execute(
                """
                INSERT INTO working_sessions (
                    id, job_id, user_id, session_name, engine, kernel, last_model, status,
                    input_tokens, cached_tokens, output_tokens, reasoning_tokens, total_tokens,
                    run_count, is_deleted, deleted_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row['id'], row['job_id'], uid, row['session_name'], row.get('engine') or '',
                    row.get('kernel') or 'solidcraft', row.get('last_model') or '', row.get('status') or 'new',
                    row.get('input_tokens') or 0, row.get('cached_tokens') or 0,
                    row.get('output_tokens') or 0, row.get('reasoning_tokens') or 0,
                    row.get('total_tokens') or 0, row.get('run_count') or 0,
                    row.get('is_deleted') or 0, row.get('deleted_at'),
                    row.get('created_at') or now, row.get('updated_at') or now,
                ),
            )
        for row in legacy_usage:
            uid = id_map.get(str(row.get('user_id'))) if row.get('user_id') is not None else None
            conn.execute(
                """
                INSERT INTO token_usage_events (
                    id, idempotency_key, user_id, working_session_id, session_name_snapshot,
                    job_id, engine, kernel, model, event_type,
                    input_tokens, cached_tokens, output_tokens, reasoning_tokens, total_tokens,
                    duration_s, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row['id'], row['idempotency_key'], uid, row.get('working_session_id'),
                    row.get('session_name_snapshot') or '', row['job_id'],
                    row.get('engine') or '', row.get('kernel') or 'solidcraft',
                    row.get('model') or '', row.get('event_type') or 'build',
                    row.get('input_tokens') or 0, row.get('cached_tokens') or 0,
                    row.get('output_tokens') or 0, row.get('reasoning_tokens') or 0,
                    row.get('total_tokens') or 0, row.get('duration_s'),
                    row.get('status') or '', row.get('created_at') or now,
                ),
            )
        for row in legacy_audit:
            uid = id_map.get(str(row.get('actor_user_id'))) if row.get('actor_user_id') is not None else None
            conn.execute(
                """
                INSERT INTO audit_logs (id, actor_user_id, action, target_type, target_id, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row['id'], uid, row['action'], row.get('target_type') or '',
                    row.get('target_id') or '', row.get('detail_json') or '{}',
                    row.get('created_at') or now,
                ),
            )
        conn.execute(
            'INSERT OR REPLACE INTO schema_migrations (version, applied_at) VALUES (?, ?)',
            (SCHEMA_VERSION, now),
        )
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise
    finally:
        if was_fk:
            conn.execute('PRAGMA foreign_keys = ON;')


def _has_user_role_column(conn: sqlite3.Connection) -> bool:
    try:
        cols = conn.execute('PRAGMA table_info(users);').fetchall()
    except sqlite3.Error:
        return False
    return any(str(c['name']) == 'role' for c in cols)


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """Drop the local ``users.role`` column; Appwrite labels own roles now.

    Rebuilds the table set with the v3 schema and copies every row back so
    sessions, usage history, and audit logs are preserved intact.
    """
    tables = ('token_usage_events', 'working_sessions', 'auth_sessions', 'users', 'audit_logs')
    saved: dict[str, list[dict[str, Any]]] = {}
    for table in tables:
        saved[table] = [dict(r) for r in conn.execute(f'SELECT * FROM {table}').fetchall()]

    insert_columns: dict[str, tuple[str, ...]] = {
        'users': ('id', 'username', 'display_name', 'email', 'is_active', 'created_at', 'updated_at', 'last_login_at'),
        'auth_sessions': (
            'id', 'user_id', 'token_hash', 'appwrite_session_id', 'created_at', 'expires_at',
            'last_seen_at', 'revoked_at', 'ip_address', 'user_agent',
        ),
        'working_sessions': (
            'id', 'job_id', 'user_id', 'session_name', 'engine', 'kernel', 'last_model', 'status',
            'input_tokens', 'cached_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens',
            'run_count', 'is_deleted', 'deleted_at', 'created_at', 'updated_at',
        ),
        'token_usage_events': (
            'id', 'idempotency_key', 'user_id', 'working_session_id', 'session_name_snapshot',
            'job_id', 'engine', 'kernel', 'model', 'event_type', 'input_tokens', 'cached_tokens',
            'output_tokens', 'reasoning_tokens', 'total_tokens', 'duration_s', 'status', 'created_at',
        ),
        'audit_logs': ('id', 'actor_user_id', 'action', 'target_type', 'target_id', 'detail_json', 'created_at'),
    }

    was_fk = bool(conn.execute('PRAGMA foreign_keys;').fetchone()[0])
    conn.execute('PRAGMA foreign_keys = OFF;')
    conn.execute('BEGIN IMMEDIATE')
    try:
        for table in tables:
            conn.execute(f'DROP TABLE IF EXISTS {table};')
        _exec_schema_statements(conn, _SCHEMA_SQL)
        for table in tables:
            cols = insert_columns[table]
            col_list = ', '.join(cols)
            placeholders = ', '.join('?' for _ in cols)
            rows = saved[table]
            if rows:
                conn.executemany(
                    f'INSERT INTO {table} ({col_list}) VALUES ({placeholders})',
                    [tuple(row.get(c) for c in cols) for row in rows],
                )
        now = utc_now_iso()
        conn.execute(
            'INSERT OR REPLACE INTO schema_migrations (version, applied_at) VALUES (?, ?)',
            (SCHEMA_VERSION, now),
        )
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise
    finally:
        if was_fk:
            conn.execute('PRAGMA foreign_keys = ON;')


def init_db(db_path: Path | None = None) -> Path:
    target = Path(db_path).resolve() if db_path is not None else get_db_path()
    target_str = str(target)
    with _WRITE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        conns: dict[str, sqlite3.Connection] = getattr(_LOCAL, 'conns', None) or {}
        conn = conns.get(target_str)
        if conn is None:
            conn = sqlite3.connect(target_str, timeout=10.0, isolation_level=None, check_same_thread=False)
            _configure_connection(conn)
            _ALL_CONNS.append(conn)
            conns[target_str] = conn
            _LOCAL.conns = conns
        if _is_legacy_schema(conn):
            _migrate_v1_to_v2(conn)
        elif _has_user_role_column(conn):
            _migrate_v2_to_v3(conn)
        _exec_schema_statements(conn, _SCHEMA_SQL)
        conn.execute(
            'INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)',
            (SCHEMA_VERSION, utc_now_iso()),
        )
        conn.execute('DELETE FROM schema_migrations WHERE version < ?', (SCHEMA_VERSION,))
        _INITIALIZED_PATHS.add(target_str)
    return target


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _nonneg_int(val: Any) -> int:
    try:
        n = int(val or 0)
    except (TypeError, ValueError):
        return 0
    return n if n >= 0 else 0


def _clean_user_id(val: Any) -> str | None:
    """Normalize an Appwrite user ID (string); legacy integer IDs are accepted."""
    if val is None:
        return None
    clean = str(val).strip()
    return clean or None


def public_user_dict(user: dict[str, Any] | None, *, role: str = 'user') -> dict[str, Any] | None:
    if not user:
        return None
    return {
        'id': user['id'],
        'username': user['username'],
        'display_name': user.get('display_name') or user['username'],
        'email': user.get('email'),
        'role': role,
        'is_active': bool(user.get('is_active', 1)),
        'created_at': user.get('created_at') or '',
        'updated_at': user.get('updated_at') or '',
        'last_login_at': user.get('last_login_at'),
    }


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def create_user(
    *,
    user_id: str,
    username: str = '',
    display_name: str = '',
    email: str | None = None,
    is_active: bool = True,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Upsert a local profile mirror row for an Appwrite account (no role stored)."""
    clean_id = _clean_user_id(user_id)
    if not clean_id:
        raise ValueError('user_id is required')
    clean_email = str(email).strip().lower() if email and str(email).strip() else None
    clean_user = str(username or '').strip().lower() or (clean_email.split('@', 1)[0] if clean_email else clean_id)
    clean_display = str(display_name or '').strip()[:80] or clean_user
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute(
                """
                INSERT INTO users (id, username, display_name, email, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    username = excluded.username,
                    display_name = excluded.display_name,
                    email = excluded.email,
                    is_active = excluded.is_active,
                    updated_at = excluded.updated_at
                """,
                (clean_id, clean_user, clean_display, clean_email, 1 if is_active else 0, now, now),
            )
            row = conn.execute('SELECT * FROM users WHERE id = ?', (clean_id,)).fetchone()
            conn.execute('COMMIT')
            return dict(row)
        except Exception:
            conn.execute('ROLLBACK')
            raise


def get_user_by_id(user_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    clean_id = _clean_user_id(user_id)
    if not clean_id:
        return None
    conn = get_conn(db_path)
    row = conn.execute('SELECT * FROM users WHERE id = ?', (clean_id,)).fetchone()
    return _row_to_dict(row)


def get_user_by_username(username: str, db_path: Path | None = None) -> dict[str, Any] | None:
    clean = str(username or '').strip().lower()
    if not clean:
        return None
    conn = get_conn(db_path)
    row = conn.execute('SELECT * FROM users WHERE username = ? OR email = ?', (clean, clean)).fetchone()
    return _row_to_dict(row)


def get_user_by_email(email: str, db_path: Path | None = None) -> dict[str, Any] | None:
    clean = str(email or '').strip().lower()
    if not clean:
        return None
    conn = get_conn(db_path)
    row = conn.execute('SELECT * FROM users WHERE email = ?', (clean,)).fetchone()
    return _row_to_dict(row)


def relink_legacy_user(appwrite_user_id: str, email: str, db_path: Path | None = None) -> int:
    """Attach a legacy v1 user's history to the matching Appwrite account by email.

    Returns the number of rows re-linked (0 when nothing to migrate).
    """
    clean_id = _clean_user_id(appwrite_user_id)
    clean_email = str(email or '').strip().lower()
    if not clean_id or not clean_email:
        return 0
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        legacy = conn.execute('SELECT id FROM users WHERE id LIKE ? AND email = ?', ('legacy-%', clean_email)).fetchone()
        if legacy is None:
            return 0
        old_id = str(legacy['id'])
        now = utc_now_iso()
        conn.execute('BEGIN IMMEDIATE')
        try:
            # Ensure the Appwrite ID exists before re-pointing foreign keys.
            conn.execute(
                """
                INSERT OR IGNORE INTO users (id, username, display_name, email, is_active, created_at, updated_at)
                VALUES (?, '', '', NULL, 0, ?, ?)
                """,
                (clean_id, now, now),
            )
            for table, col in (('working_sessions', 'user_id'), ('token_usage_events', 'user_id'), ('audit_logs', 'actor_user_id')):
                conn.execute(f'UPDATE {table} SET {col} = ? WHERE {col} = ?', (clean_id, old_id))
            conn.execute('DELETE FROM auth_sessions WHERE user_id = ?', (old_id,))
            conn.execute('DELETE FROM users WHERE id = ?', (old_id,))
            conn.execute('COMMIT')
            return 1
        except Exception:
            conn.execute('ROLLBACK')
            raise


def list_users(db_path: Path | None = None) -> list[dict[str, Any]]:
    conn = get_conn(db_path)
    rows = conn.execute('SELECT * FROM users ORDER BY username ASC').fetchall()
    return [dict(r) for r in rows]


def update_user_last_login(user_id: str, db_path: Path | None = None) -> None:
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute(
            'UPDATE users SET last_login_at = ?, updated_at = ? WHERE id = ?',
            (now, now, _clean_user_id(user_id)),
        )


def update_user(
    user_id: str,
    *,
    display_name: str | None = None,
    email: str | None = None,
    is_active: bool | None = None,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    fields: list[str] = []
    params: list[Any] = []
    if display_name is not None:
        fields.append('display_name = ?')
        params.append(str(display_name).strip()[:80])
    if email is not None:
        clean_email = str(email).strip().lower() or None
        fields.append('email = ?')
        params.append(clean_email)
    if is_active is not None:
        fields.append('is_active = ?')
        params.append(1 if is_active else 0)
    clean_id = _clean_user_id(user_id)
    if not fields:
        return get_user_by_id(clean_id, db_path)
    fields.append('updated_at = ?')
    params.append(utc_now_iso())
    params.append(clean_id)
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", params)
            row = conn.execute('SELECT * FROM users WHERE id = ?', (clean_id,)).fetchone()
            conn.execute('COMMIT')
            return _row_to_dict(row)
        except Exception:
            conn.execute('ROLLBACK')
            raise


# ---------------------------------------------------------------------------
# Auth sessions (local HttpOnly cookies backed by Appwrite session secrets)
# ---------------------------------------------------------------------------

def create_auth_session(
    *,
    user_id: str,
    token_hash: str,
    expires_at: str,
    appwrite_session_id: str = '',
    ip_address: str = '',
    user_agent: str = '',
    db_path: Path | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            cur = conn.execute(
                """
                INSERT INTO auth_sessions (
                    user_id, token_hash, appwrite_session_id, created_at, expires_at,
                    last_seen_at, ip_address, user_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _clean_user_id(user_id),
                    str(token_hash),
                    str(appwrite_session_id or '')[:128],
                    now,
                    str(expires_at),
                    now,
                    str(ip_address or '')[:64],
                    str(user_agent or '')[:256],
                ),
            )
            row = conn.execute('SELECT * FROM auth_sessions WHERE id = ?', (cur.lastrowid,)).fetchone()
            conn.execute('COMMIT')
            return dict(row)
        except Exception:
            conn.execute('ROLLBACK')
            raise


def get_auth_session_user(token_hash: str, db_path: Path | None = None) -> dict[str, Any] | None:
    if not token_hash:
        return None
    now = utc_now_iso()
    conn = get_conn(db_path)
    row = conn.execute(
        """
        SELECT u.*, s.id AS auth_session_id, s.appwrite_session_id, s.expires_at, s.revoked_at
        FROM auth_sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ? AND s.revoked_at IS NULL AND s.expires_at > ? AND u.is_active = 1
        """,
        (str(token_hash), now),
    ).fetchone()
    if row is None:
        return None
    user = dict(row)
    with _WRITE_LOCK:
        conn.execute(
            'UPDATE auth_sessions SET last_seen_at = ? WHERE id = ?',
            (now, user['auth_session_id']),
        )
    return user


def revoke_auth_session(token_hash: str, db_path: Path | None = None) -> None:
    if not token_hash:
        return
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute(
            'UPDATE auth_sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL',
            (now, str(token_hash)),
        )


def revoke_user_auth_sessions(user_id: str, db_path: Path | None = None) -> None:
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute(
            'UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL',
            (now, _clean_user_id(user_id)),
        )


# ---------------------------------------------------------------------------
# CAD working_sessions (session_name + consumed token rollups)
# ---------------------------------------------------------------------------

def upsert_working_session(
    *,
    job_id: str,
    user_id: str | None = None,
    session_name: str | None = None,
    engine: str | None = None,
    kernel: str | None = None,
    last_model: str | None = None,
    status: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    clean_job = str(job_id or '').strip()
    if not clean_job:
        raise ValueError('job_id is required')
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            existing = conn.execute(
                'SELECT * FROM working_sessions WHERE job_id = ?',
                (clean_job,),
            ).fetchone()
            if existing is None:
                name_val = (str(session_name or '').strip() or clean_job)[:80]
                eng_val = str(engine or '').strip().lower()
                kern_val = str(kernel or config.DEFAULT_KERNEL).strip().lower()
                mod_val = str(last_model or '').strip()[:120]
                stat_val = str(status or 'new').strip().lower()
                conn.execute(
                    """
                    INSERT INTO working_sessions (
                        job_id, user_id, session_name, engine, kernel, last_model,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (clean_job, user_id, name_val, eng_val, kern_val, mod_val, stat_val, now, now),
                )
            else:
                updates: list[str] = ['updated_at = ?']
                params: list[Any] = [now]
                if user_id is not None and existing['user_id'] is None:
                    updates.append('user_id = ?')
                    params.append(_clean_user_id(user_id))
                if session_name is not None and str(session_name).strip():
                    updates.append('session_name = ?')
                    params.append(str(session_name).strip()[:80])
                if engine is not None and str(engine).strip():
                    updates.append('engine = ?')
                    params.append(str(engine).strip().lower())
                if kernel is not None and str(kernel).strip():
                    updates.append('kernel = ?')
                    params.append(str(kernel).strip().lower())
                if last_model is not None and str(last_model).strip():
                    updates.append('last_model = ?')
                    params.append(str(last_model).strip()[:120])
                if status is not None and str(status).strip():
                    updates.append('status = ?')
                    params.append(str(status).strip().lower())
                params.append(clean_job)
                conn.execute(
                    f"UPDATE working_sessions SET {', '.join(updates)} WHERE job_id = ?",
                    params,
                )
            row = conn.execute(
                'SELECT * FROM working_sessions WHERE job_id = ?',
                (clean_job,),
            ).fetchone()
            conn.execute('COMMIT')
            return dict(row)
        except Exception:
            conn.execute('ROLLBACK')
            raise


def get_working_session(job_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    clean_job = str(job_id or '').strip()
    if not clean_job:
        return None
    conn = get_conn(db_path)
    row = conn.execute('SELECT * FROM working_sessions WHERE job_id = ?', (clean_job,)).fetchone()
    return _row_to_dict(row)


def list_working_sessions(
    *,
    user_id: str | None = None,
    include_deleted: bool = False,
    limit: int = 200,
    offset: int = 0,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append('user_id = ?')
        params.append(_clean_user_id(user_id))
    if not include_deleted:
        clauses.append('is_deleted = 0')
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    params.extend([lim, off])
    conn = get_conn(db_path)
    rows = conn.execute(
        f"""
        SELECT ws.*, u.username, u.display_name
        FROM working_sessions ws
        LEFT JOIN users u ON u.id = ws.user_id
        {where}
        ORDER BY ws.updated_at DESC, ws.id DESC
        LIMIT ? OFFSET ?
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def soft_delete_working_session(job_id: str, db_path: Path | None = None) -> bool:
    clean_job = str(job_id or '').strip()
    if not clean_job:
        return False
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        cur = conn.execute(
            """
            UPDATE working_sessions
            SET is_deleted = 1, deleted_at = ?, updated_at = ?
            WHERE job_id = ? AND is_deleted = 0
            """,
            (now, now, clean_job),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Token usage ledger (append-only, idempotent) + atomic session rollups
# ---------------------------------------------------------------------------

def record_token_usage(
    *,
    idempotency_key: str,
    job_id: str,
    user_id: str | None = None,
    session_name: str | None = None,
    engine: str = '',
    kernel: str = 'solidcraft',
    model: str = '',
    event_type: str = 'build',
    usage: dict[str, Any] | None = None,
    duration_s: float | None = None,
    status: str = '',
    db_path: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically append a metered run event and update working_sessions totals.

    Returns (inserted, working_session_row). Duplicate idempotency keys are ignored
    so retries never double-count consumed tokens.
    """
    clean_key = str(idempotency_key or '').strip()
    clean_job = str(job_id or '').strip()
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
    clean_model = str(model or u.get('model') or '').strip()[:120]
    clean_engine = str(engine or '').strip().lower()
    clean_kernel = str(kernel or config.DEFAULT_KERNEL).strip().lower()
    clean_status = str(status or '').strip().lower()
    dur = float(duration_s) if duration_s is not None else None
    now = utc_now_iso()

    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            ws = conn.execute(
                'SELECT * FROM working_sessions WHERE job_id = ?',
                (clean_job,),
            ).fetchone()
            if ws is None:
                name_val = (str(session_name or '').strip() or clean_job)[:80]
                conn.execute(
                    """
                    INSERT INTO working_sessions (
                        job_id, user_id, session_name, engine, kernel, last_model,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (clean_job, user_id, name_val, clean_engine, clean_kernel, clean_model, clean_status or 'running', now, now),
                )
                ws = conn.execute('SELECT * FROM working_sessions WHERE job_id = ?', (clean_job,)).fetchone()
            ws_id = int(ws['id'])
            eff_user_id = _clean_user_id(user_id) if user_id is not None else ws['user_id']
            eff_name = (str(session_name or '').strip() or str(ws['session_name'] or clean_job))[:80]

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO token_usage_events (
                    idempotency_key, user_id, working_session_id, session_name_snapshot,
                    job_id, engine, kernel, model, event_type,
                    input_tokens, cached_tokens, output_tokens, reasoning_tokens, total_tokens,
                    duration_s, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_key, eff_user_id, ws_id, eff_name,
                    clean_job, clean_engine, clean_kernel, clean_model, ev_type,
                    in_tok, cached_tok, out_tok, reason_tok, total_tok,
                    dur, clean_status, now,
                ),
            )
            inserted = cur.rowcount > 0
            if inserted:
                conn.execute(
                    """
                    UPDATE working_sessions
                    SET
                        user_id = COALESCE(user_id, ?),
                        session_name = CASE WHEN ? != '' THEN ? ELSE session_name END,
                        engine = CASE WHEN ? != '' THEN ? ELSE engine END,
                        kernel = CASE WHEN ? != '' THEN ? ELSE kernel END,
                        last_model = CASE WHEN ? != '' THEN ? ELSE last_model END,
                        status = CASE WHEN ? != '' THEN ? ELSE status END,
                        input_tokens = input_tokens + ?,
                        cached_tokens = cached_tokens + ?,
                        output_tokens = output_tokens + ?,
                        reasoning_tokens = reasoning_tokens + ?,
                        total_tokens = total_tokens + ?,
                        run_count = run_count + 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        eff_user_id,
                        str(session_name or '').strip()[:80], str(session_name or '').strip()[:80],
                        clean_engine, clean_engine,
                        clean_kernel, clean_kernel,
                        clean_model, clean_model,
                        clean_status, clean_status,
                        in_tok, cached_tok, out_tok, reason_tok, total_tok,
                        now, ws_id,
                    ),
                )
            updated = conn.execute('SELECT * FROM working_sessions WHERE id = ?', (ws_id,)).fetchone()
            conn.execute('COMMIT')
            return inserted, dict(updated)
        except Exception:
            conn.execute('ROLLBACK')
            raise


# ---------------------------------------------------------------------------
# Admin reporting queries
# ---------------------------------------------------------------------------

def get_admin_usage_summary(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    date_clauses: list[str] = []
    date_params: list[Any] = []
    if date_from:
        date_clauses.append('t.created_at >= ?')
        date_params.append(str(date_from).strip())
    if date_to:
        date_clauses.append('t.created_at <= ?')
        date_params.append(str(date_to).strip())
    t_join_extra = f" AND {' AND '.join(date_clauses)}" if date_clauses else ''

    conn = get_conn(db_path)
    rows = conn.execute(
        f"""
        SELECT
            u.id,
            u.username,
            u.display_name,
            u.email,
            u.is_active,
            u.last_login_at,
            u.created_at,
            (SELECT COUNT(*) FROM working_sessions ws WHERE ws.user_id = u.id) AS total_sessions,
            (SELECT COUNT(*) FROM working_sessions ws WHERE ws.user_id = u.id AND ws.is_deleted = 0) AS active_sessions,
            (SELECT COUNT(*) FROM working_sessions ws WHERE ws.user_id = u.id AND ws.status = 'completed') AS completed_sessions,
            (SELECT COUNT(*) FROM working_sessions ws WHERE ws.user_id = u.id AND ws.status = 'review_required') AS review_sessions,
            (SELECT COUNT(*) FROM working_sessions ws WHERE ws.user_id = u.id AND ws.status IN ('failed', 'timed_out')) AS failed_sessions,
            (SELECT COUNT(*) FROM working_sessions ws WHERE ws.user_id = u.id AND ws.is_deleted = 1) AS deleted_sessions,
            COALESCE(SUM(t.total_tokens), 0) AS total_tokens,
            COALESCE(SUM(t.input_tokens), 0) AS input_tokens,
            COALESCE(SUM(t.cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(t.output_tokens), 0) AS output_tokens,
            COALESCE(SUM(t.reasoning_tokens), 0) AS reasoning_tokens,
            COUNT(t.id) AS run_count,
            MAX(t.created_at) AS last_usage_at
        FROM users u
        LEFT JOIN token_usage_events t ON t.user_id = u.id {t_join_extra}
        GROUP BY u.id
        ORDER BY total_tokens DESC, u.username ASC
        """,
        date_params,
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['is_active'] = bool(d.get('is_active', 1))
        out.append(d)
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
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    clauses, params = _usage_event_where(
        user_id=user_id,
        job_id=job_id,
        date_from=date_from,
        date_to=date_to,
        model=model,
        engine=engine,
        event_type=event_type,
        status=status,
    )
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    lim = max(1, min(int(limit), 5000))
    off = max(0, int(offset))
    params.extend([lim, off])
    conn = get_conn(db_path)
    rows = conn.execute(
        f"""
        SELECT t.*, u.username, u.display_name
        FROM token_usage_events t
        LEFT JOIN users u ON u.id = t.user_id
        {where}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ? OFFSET ?
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def _usage_event_where(
    *,
    user_id: str | None = None,
    job_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    model: str | None = None,
    engine: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append('t.user_id = ?')
        params.append(_clean_user_id(user_id))
    if job_id:
        clauses.append('t.job_id = ?')
        params.append(str(job_id).strip())
    if date_from:
        clauses.append('t.created_at >= ?')
        params.append(str(date_from).strip())
    if date_to:
        clauses.append('t.created_at <= ?')
        params.append(str(date_to).strip())
    if model:
        clauses.append('LOWER(t.model) = LOWER(?)')
        params.append(str(model).strip())
    if engine:
        clauses.append('LOWER(t.engine) = LOWER(?)')
        params.append(str(engine).strip())
    if event_type:
        clauses.append('t.event_type = ?')
        params.append(str(event_type).strip().lower())
    if status:
        clauses.append('LOWER(t.status) = LOWER(?)')
        params.append(str(status).strip())
    return clauses, params


def count_usage_events(
    *,
    user_id: str | None = None,
    job_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    model: str | None = None,
    engine: str | None = None,
    event_type: str | None = None,
    status: str | None = None,
    db_path: Path | None = None,
) -> int:
    clauses, params = _usage_event_where(
        user_id=user_id,
        job_id=job_id,
        date_from=date_from,
        date_to=date_to,
        model=model,
        engine=engine,
        event_type=event_type,
        status=status,
    )
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    conn = get_conn(db_path)
    row = conn.execute(f'SELECT COUNT(*) AS cnt FROM token_usage_events t {where}', params).fetchone()
    return int(row['cnt']) if row else 0


def _escape_like(raw: str) -> str:
    return str(raw).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def list_active_auth_sessions(
    *,
    user_id: str | None = None,
    limit: int = 200,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    now = utc_now_iso()
    clauses = ['s.revoked_at IS NULL', 's.expires_at > ?']
    params: list[Any] = [now]
    if user_id is not None:
        clauses.append('s.user_id = ?')
        params.append(_clean_user_id(user_id))
    lim = max(1, min(int(limit), 500))
    params.append(lim)
    conn = get_conn(db_path)
    rows = conn.execute(
        f"""
        SELECT s.id, s.user_id, s.appwrite_session_id, s.created_at, s.expires_at, s.last_seen_at,
               s.ip_address, s.user_agent,
               u.username, u.display_name, u.is_active
        FROM auth_sessions s
        JOIN users u ON u.id = s.user_id
        WHERE {' AND '.join(clauses)}
        ORDER BY s.last_seen_at DESC, s.id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['is_active'] = bool(d.get('is_active', 1))
        out.append(d)
    return out


def get_auth_session_by_id(session_id: int, db_path: Path | None = None) -> dict[str, Any] | None:
    conn = get_conn(db_path)
    row = conn.execute(
        """
        SELECT s.id, s.user_id, s.token_hash, s.appwrite_session_id, s.created_at, s.expires_at, s.last_seen_at,
               s.revoked_at, s.ip_address, s.user_agent,
               u.username, u.display_name
        FROM auth_sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.id = ?
        """,
        (int(session_id),),
    ).fetchone()
    return _row_to_dict(row)


def revoke_auth_session_by_id(session_id: int, db_path: Path | None = None) -> bool:
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        cur = conn.execute(
            'UPDATE auth_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL',
            (now, int(session_id)),
        )
        return cur.rowcount > 0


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
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    clauses: list[str] = []
    params: list[Any] = []
    clean_status = str(status or '').strip().lower()
    if clean_status == 'deleted':
        clauses.append('ws.is_deleted = 1')
    elif clean_status and clean_status != 'all':
        clauses.append('ws.is_deleted = 0')
        if clean_status == 'failed':
            clauses.append("ws.status IN ('failed', 'timed_out')")
        elif clean_status in ('review', 'review_required'):
            clauses.append("ws.status IN ('review_required', 'needs_input')")
        else:
            clauses.append('LOWER(ws.status) = ?')
            params.append(clean_status)
    elif not include_deleted:
        clauses.append('ws.is_deleted = 0')
    if user_id is not None:
        clauses.append('ws.user_id = ?')
        params.append(_clean_user_id(user_id))
    if engine:
        clauses.append('LOWER(ws.engine) = LOWER(?)')
        params.append(str(engine).strip())
    if kernel:
        clauses.append('LOWER(ws.kernel) = LOWER(?)')
        params.append(str(kernel).strip())
    if model:
        clauses.append('LOWER(ws.last_model) = LOWER(?)')
        params.append(str(model).strip())
    if date_from:
        clauses.append('ws.updated_at >= ?')
        params.append(str(date_from).strip())
    if date_to:
        clauses.append('ws.updated_at <= ?')
        params.append(str(date_to).strip())
    if q and str(q).strip():
        pat = f'%{_escape_like(str(q).strip().lower())}%'
        clauses.append(
            "(LOWER(ws.session_name) LIKE ? ESCAPE '\\' OR LOWER(ws.job_id) LIKE ? ESCAPE '\\' "
            "OR LOWER(ws.last_model) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(u.username, '')) LIKE ? ESCAPE '\\')"
        )
        params.extend([pat, pat, pat, pat])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    conn = get_conn(db_path)
    cnt_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM working_sessions ws
        LEFT JOIN users u ON u.id = ws.user_id
        {where}
        """,
        params,
    ).fetchone()
    total = int(cnt_row['cnt']) if cnt_row else 0
    lim = max(1, min(int(limit), 5000))
    off = max(0, int(offset))
    rows = conn.execute(
        f"""
        SELECT ws.*, u.username, u.display_name
        FROM working_sessions ws
        LEFT JOIN users u ON u.id = ws.user_id
        {where}
        ORDER BY ws.updated_at DESC, ws.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [lim, off],
    ).fetchall()
    return [dict(r) for r in rows], total


def get_admin_overview_stats(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    t_clauses: list[str] = []
    t_params: list[Any] = []
    ws_clauses: list[str] = []
    ws_params: list[Any] = []
    if date_from:
        t_clauses.append('created_at >= ?')
        t_params.append(str(date_from).strip())
        ws_clauses.append('updated_at >= ?')
        ws_params.append(str(date_from).strip())
    if date_to:
        t_clauses.append('created_at <= ?')
        t_params.append(str(date_to).strip())
        ws_clauses.append('updated_at <= ?')
        ws_params.append(str(date_to).strip())
    t_where = f"WHERE {' AND '.join(t_clauses)}" if t_clauses else ''
    ws_where = f"WHERE {' AND '.join(ws_clauses)}" if ws_clauses else ''

    conn = get_conn(db_path)
    user_row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_users,
            SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_accounts
        FROM users
        """
    ).fetchone()
    login_row = conn.execute(
        """
        SELECT COUNT(*) AS active_logins, COUNT(DISTINCT user_id) AS active_login_users
        FROM auth_sessions
        WHERE revoked_at IS NULL AND expires_at > ?
        """,
        (now,),
    ).fetchone()
    ws_row = conn.execute(
        f"""
        SELECT
            COUNT(*) AS total_sessions,
            SUM(CASE WHEN is_deleted = 0 THEN 1 ELSE 0 END) AS active_sessions,
            SUM(CASE WHEN is_deleted = 1 THEN 1 ELSE 0 END) AS deleted_sessions,
            SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_sessions,
            SUM(CASE WHEN is_deleted = 0 AND status = 'running' THEN 1 ELSE 0 END) AS running_sessions,
            SUM(CASE WHEN is_deleted = 0 AND status IN ('review_required', 'needs_input') THEN 1 ELSE 0 END) AS review_sessions,
            SUM(CASE WHEN status IN ('failed', 'timed_out') THEN 1 ELSE 0 END) AS failed_sessions,
            SUM(CASE WHEN status = 'stopped' THEN 1 ELSE 0 END) AS stopped_sessions
        FROM working_sessions
        {ws_where}
        """,
        ws_params,
    ).fetchone()
    tok_row = conn.execute(
        f"""
        SELECT
            COALESCE(SUM(total_tokens), 0) AS total_tokens,
            COALESCE(SUM(input_tokens), 0) AS input_tokens,
            COALESCE(SUM(cached_tokens), 0) AS cached_tokens,
            COALESCE(SUM(output_tokens), 0) AS output_tokens,
            COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
            COUNT(*) AS run_count,
            COUNT(DISTINCT user_id) AS active_users_window
        FROM token_usage_events
        {t_where}
        """,
        t_params,
    ).fetchone()

    aggs = get_usage_aggregates(date_from=date_from, date_to=date_to, db_path=db_path)
    return {
        'totals': {
            'total_users': _nonneg_int(user_row['total_users']) if user_row else 0,
            'active_accounts': _nonneg_int(user_row['active_accounts']) if user_row else 0,
            'active_logins': _nonneg_int(login_row['active_logins']) if login_row else 0,
            'active_login_users': _nonneg_int(login_row['active_login_users']) if login_row else 0,
            'active_users_window': _nonneg_int(tok_row['active_users_window']) if tok_row else 0,
            'total_sessions': _nonneg_int(ws_row['total_sessions']) if ws_row else 0,
            'active_sessions': _nonneg_int(ws_row['active_sessions']) if ws_row else 0,
            'deleted_sessions': _nonneg_int(ws_row['deleted_sessions']) if ws_row else 0,
            'completed_sessions': _nonneg_int(ws_row['completed_sessions']) if ws_row else 0,
            'running_sessions': _nonneg_int(ws_row['running_sessions']) if ws_row else 0,
            'review_sessions': _nonneg_int(ws_row['review_sessions']) if ws_row else 0,
            'failed_sessions': _nonneg_int(ws_row['failed_sessions']) if ws_row else 0,
            'stopped_sessions': _nonneg_int(ws_row['stopped_sessions']) if ws_row else 0,
            'total_tokens': _nonneg_int(tok_row['total_tokens']) if tok_row else 0,
            'input_tokens': _nonneg_int(tok_row['input_tokens']) if tok_row else 0,
            'cached_tokens': _nonneg_int(tok_row['cached_tokens']) if tok_row else 0,
            'output_tokens': _nonneg_int(tok_row['output_tokens']) if tok_row else 0,
            'reasoning_tokens': _nonneg_int(tok_row['reasoning_tokens']) if tok_row else 0,
            'run_count': _nonneg_int(tok_row['run_count']) if tok_row else 0,
        },
        **aggs,
    }


def get_usage_aggregates(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    db_path: Path | None = None,
) -> dict[str, list[dict[str, Any]]]:
    clauses, params = _usage_event_where(date_from=date_from, date_to=date_to)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    conn = get_conn(db_path)

    daily_rows = conn.execute(
        f"""
        SELECT SUBSTR(t.created_at, 1, 10) AS day,
               COALESCE(SUM(t.total_tokens), 0) AS total_tokens,
               COALESCE(SUM(t.input_tokens), 0) AS input_tokens,
               COALESCE(SUM(t.output_tokens), 0) AS output_tokens,
               COUNT(*) AS run_count
        FROM token_usage_events t
        {where}
        GROUP BY day
        ORDER BY day ASC
        LIMIT 90
        """,
        params,
    ).fetchall()
    model_rows = conn.execute(
        f"""
        SELECT CASE WHEN TRIM(COALESCE(t.model, '')) = '' THEN 'unspecified' ELSE t.model END AS model,
               COALESCE(SUM(t.total_tokens), 0) AS total_tokens,
               COALESCE(SUM(t.input_tokens), 0) AS input_tokens,
               COALESCE(SUM(t.output_tokens), 0) AS output_tokens,
               COUNT(*) AS run_count
        FROM token_usage_events t
        {where}
        GROUP BY 1
        ORDER BY total_tokens DESC, run_count DESC
        LIMIT 12
        """,
        params,
    ).fetchall()
    engine_rows = conn.execute(
        f"""
        SELECT CASE WHEN TRIM(COALESCE(t.engine, '')) = '' THEN 'unspecified' ELSE t.engine END AS engine,
               CASE WHEN TRIM(COALESCE(t.kernel, '')) = '' THEN 'solidcraft' ELSE t.kernel END AS kernel,
               COALESCE(SUM(t.total_tokens), 0) AS total_tokens,
               COUNT(*) AS run_count
        FROM token_usage_events t
        {where}
        GROUP BY 1, 2
        ORDER BY total_tokens DESC, run_count DESC
        """,
        params,
    ).fetchall()
    top_user_rows = conn.execute(
        f"""
        SELECT t.user_id,
               COALESCE(u.username, 'unassigned') AS username,
               COALESCE(u.display_name, u.username, 'Unassigned') AS display_name,
               COALESCE(SUM(t.total_tokens), 0) AS total_tokens,
               COUNT(*) AS run_count
        FROM token_usage_events t
        LEFT JOIN users u ON u.id = t.user_id
        {where}
        GROUP BY t.user_id
        ORDER BY total_tokens DESC, run_count DESC
        LIMIT 10
        """,
        params,
    ).fetchall()
    return {
        'daily_tokens': [dict(r) for r in daily_rows],
        'by_model': [dict(r) for r in model_rows],
        'by_engine': [dict(r) for r in engine_rows],
        'top_users': [dict(r) for r in top_user_rows],
    }


def get_unified_activity_feed(*, limit: int = 80, db_path: Path | None = None) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 300))
    conn = get_conn(db_path)
    audit_rows = conn.execute(
        """
        SELECT a.id, a.created_at, a.action, a.target_type, a.target_id, a.detail_json,
               u.username AS actor_username, u.display_name AS actor_display_name
        FROM audit_logs a
        LEFT JOIN users u ON u.id = a.actor_user_id
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT ?
        """,
        (lim,),
    ).fetchall()
    usage_rows = conn.execute(
        """
        SELECT t.id, t.created_at, t.job_id, t.session_name_snapshot, t.engine, t.kernel,
               t.model, t.event_type, t.status, t.total_tokens, t.duration_s,
               u.username AS actor_username, u.display_name AS actor_display_name
        FROM token_usage_events t
        LEFT JOIN users u ON u.id = t.user_id
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ?
        """,
        (lim,),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for r in audit_rows:
        actor = r['actor_display_name'] or r['actor_username'] or 'system'
        items.append({
            'kind': 'audit',
            'created_at': r['created_at'],
            'actor': actor,
            'actor_username': r['actor_username'] or '',
            'action': r['action'],
            'target_type': r['target_type'] or '',
            'target_id': r['target_id'] or '',
            'status': 'warning' if 'fail' in (r['action'] or '') or 'stop' in (r['action'] or '') or 'revok' in (r['action'] or '') else 'info',
            'summary': f"{actor}: {r['action']} ({r['target_type']}:{r['target_id']})",
            'detail': r['detail_json'] or '{}',
        })
    for r in usage_rows:
        actor = r['actor_display_name'] or r['actor_username'] or 'unassigned'
        tok = _nonneg_int(r['total_tokens'])
        st = str(r['status'] or '').lower()
        lvl = 'ok' if st == 'completed' else ('warning' if st in ('review_required', 'needs_input', 'stopped') else ('error' if st in ('failed', 'timed_out') else 'info'))
        items.append({
            'kind': 'run',
            'created_at': r['created_at'],
            'actor': actor,
            'actor_username': r['actor_username'] or '',
            'action': f"{r['event_type']}_{st or 'done'}",
            'target_type': 'session',
            'target_id': r['job_id'],
            'status': lvl,
            'summary': f"{actor} ran {r['session_name_snapshot']} ({r['engine'] or 'cad'}/{r['kernel'] or 'solidcraft'} · {r['model'] or 'default'}) — {tok:,} tokens",
            'tokens': tok,
            'duration_s': r['duration_s'],
        })
    items.sort(key=lambda x: str(x.get('created_at') or ''), reverse=True)
    return items[:lim]


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def log_audit(
    *,
    actor_user_id: str | None,
    action: str,
    target_type: str = '',
    target_id: str = '',
    detail: dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> None:
    try:
        detail_str = json.dumps(detail or {}, ensure_ascii=False)[:2000]
    except Exception:
        detail_str = '{}'
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute(
            """
            INSERT INTO audit_logs (actor_user_id, action, target_type, target_id, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (actor_user_id, str(action)[:80], str(target_type)[:40], str(target_id)[:120], detail_str, utc_now_iso()),
        )


def _audit_where(
    *,
    action: str | None = None,
    actor_user_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
) -> tuple[list[str], list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if action:
        clauses.append('LOWER(a.action) = LOWER(?)')
        params.append(str(action).strip())
    if actor_user_id is not None:
        clauses.append('a.actor_user_id = ?')
        params.append(_clean_user_id(actor_user_id))
    if date_from:
        clauses.append('a.created_at >= ?')
        params.append(str(date_from).strip())
    if date_to:
        clauses.append('a.created_at <= ?')
        params.append(str(date_to).strip())
    if q and str(q).strip():
        pat = f'%{_escape_like(str(q).strip().lower())}%'
        clauses.append(
            "(LOWER(a.action) LIKE ? ESCAPE '\\' OR LOWER(a.target_id) LIKE ? ESCAPE '\\' "
            "OR LOWER(a.detail_json) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(u.username, '')) LIKE ? ESCAPE '\\')"
        )
        params.extend([pat, pat, pat, pat])
    return clauses, params


def list_audit_logs(
    *,
    action: str | None = None,
    actor_user_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    clauses, params = _audit_where(action=action, actor_user_id=actor_user_id, date_from=date_from, date_to=date_to, q=q)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    params.extend([lim, off])
    conn = get_conn(db_path)
    rows = conn.execute(
        f"""
        SELECT a.*, u.username AS actor_username
        FROM audit_logs a
        LEFT JOIN users u ON u.id = a.actor_user_id
        {where}
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT ? OFFSET ?
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def count_audit_logs(
    *,
    action: str | None = None,
    actor_user_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    db_path: Path | None = None,
) -> int:
    clauses, params = _audit_where(action=action, actor_user_id=actor_user_id, date_from=date_from, date_to=date_to, q=q)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    conn = get_conn(db_path)
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM audit_logs a
        LEFT JOIN users u ON u.id = a.actor_user_id
        {where}
        """,
        params,
    ).fetchone()
    return int(row['cnt']) if row else 0
