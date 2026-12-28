"""SQLite database layer for users, login sessions, working sessions, and token usage."""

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

SCHEMA_VERSION = 1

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
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT    NOT NULL DEFAULT '',
    email         TEXT    UNIQUE COLLATE NOCASE,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   TEXT    NOT NULL UNIQUE,
    created_at   TEXT    NOT NULL,
    expires_at   TEXT    NOT NULL,
    last_seen_at TEXT    NOT NULL,
    revoked_at   TEXT,
    ip_address   TEXT    NOT NULL DEFAULT '',
    user_agent   TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_exp  ON auth_sessions(expires_at);

CREATE TABLE IF NOT EXISTS working_sessions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id           TEXT    NOT NULL UNIQUE,
    user_id          INTEGER REFERENCES users(id) ON DELETE SET NULL,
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

CREATE TABLE IF NOT EXISTS token_usage_events (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key       TEXT    NOT NULL UNIQUE,
    user_id               INTEGER REFERENCES users(id) ON DELETE SET NULL,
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
    actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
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
        conn.executescript(_SCHEMA_SQL)
        row = conn.execute(
            'SELECT version FROM schema_migrations WHERE version = ?',
            (SCHEMA_VERSION,),
        ).fetchone()
        if row is None:
            conn.execute(
                'INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)',
                (SCHEMA_VERSION, utc_now_iso()),
            )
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


def public_user_dict(user: dict[str, Any] | None) -> dict[str, Any] | None:
    if not user:
        return None
    return {
        'id': user['id'],
        'username': user['username'],
        'display_name': user.get('display_name') or user['username'],
        'email': user.get('email'),
        'role': user['role'],
        'is_active': bool(user.get('is_active', 1)),
        'created_at': user.get('created_at') or '',
        'updated_at': user.get('updated_at') or '',
        'last_login_at': user.get('last_login_at'),
    }


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

def count_admins(db_path: Path | None = None) -> int:
    conn = get_conn(db_path)
    row = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'").fetchone()
    return int(row['cnt']) if row else 0


def create_user(
    *,
    username: str,
    password_hash: str,
    display_name: str = '',
    email: str | None = None,
    role: str = 'user',
    db_path: Path | None = None,
) -> dict[str, Any]:
    clean_user = str(username or '').strip().lower()
    clean_display = str(display_name or '').strip()[:80] or clean_user
    clean_email = str(email).strip().lower() if email and str(email).strip() else None
    clean_role = 'admin' if role == 'admin' else 'user'
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            cur = conn.execute(
                """
                INSERT INTO users (username, display_name, email, password_hash, role, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (clean_user, clean_display, clean_email, password_hash, clean_role, now, now),
            )
            user_id = cur.lastrowid
            row = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
            conn.execute('COMMIT')
            return dict(row)
        except Exception:
            conn.execute('ROLLBACK')
            raise


def get_user_by_id(user_id: int, db_path: Path | None = None) -> dict[str, Any] | None:
    conn = get_conn(db_path)
    row = conn.execute('SELECT * FROM users WHERE id = ?', (int(user_id),)).fetchone()
    return _row_to_dict(row)


def get_user_by_username(username: str, db_path: Path | None = None) -> dict[str, Any] | None:
    clean = str(username or '').strip().lower()
    if not clean:
        return None
    conn = get_conn(db_path)
    row = conn.execute('SELECT * FROM users WHERE username = ?', (clean,)).fetchone()
    return _row_to_dict(row)


def list_users(db_path: Path | None = None) -> list[dict[str, Any]]:
    conn = get_conn(db_path)
    rows = conn.execute('SELECT * FROM users ORDER BY role DESC, username ASC').fetchall()
    return [dict(r) for r in rows]


def update_user_last_login(user_id: int, db_path: Path | None = None) -> None:
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute(
            'UPDATE users SET last_login_at = ?, updated_at = ? WHERE id = ?',
            (now, now, int(user_id)),
        )


def update_user(
    user_id: int,
    *,
    display_name: str | None = None,
    email: str | None = None,
    role: str | None = None,
    is_active: bool | None = None,
    password_hash: str | None = None,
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
    if role is not None:
        if role not in ('user', 'admin'):
            raise ValueError('Invalid role')
        fields.append('role = ?')
        params.append(role)
    if is_active is not None:
        fields.append('is_active = ?')
        params.append(1 if is_active else 0)
    if password_hash is not None:
        fields.append('password_hash = ?')
        params.append(password_hash)
    if not fields:
        return get_user_by_id(user_id, db_path)
    fields.append('updated_at = ?')
    params.append(utc_now_iso())
    params.append(int(user_id))
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", params)
            row = conn.execute('SELECT * FROM users WHERE id = ?', (int(user_id),)).fetchone()
            conn.execute('COMMIT')
            return _row_to_dict(row)
        except Exception:
            conn.execute('ROLLBACK')
            raise


# ---------------------------------------------------------------------------
# Auth sessions (login cookies — separate from CAD working_sessions)
# ---------------------------------------------------------------------------

def create_auth_session(
    *,
    user_id: int,
    token_hash: str,
    expires_at: str,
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
                INSERT INTO auth_sessions (user_id, token_hash, created_at, expires_at, last_seen_at, ip_address, user_agent)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    str(token_hash),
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
        SELECT u.*, s.id AS auth_session_id, s.expires_at, s.revoked_at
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


def revoke_user_auth_sessions(user_id: int, db_path: Path | None = None) -> None:
    now = utc_now_iso()
    with _WRITE_LOCK:
        conn = get_conn(db_path)
        conn.execute(
            'UPDATE auth_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL',
            (now, int(user_id)),
        )


# ---------------------------------------------------------------------------
# CAD working_sessions (session_name + consumed token rollups)
# ---------------------------------------------------------------------------

def upsert_working_session(
    *,
    job_id: str,
    user_id: int | None = None,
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
                    params.append(int(user_id))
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
    user_id: int | None = None,
    include_deleted: bool = False,
    limit: int = 200,
    offset: int = 0,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append('user_id = ?')
        params.append(int(user_id))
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
    user_id: int | None = None,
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
            eff_user_id = int(user_id) if user_id is not None else ws['user_id']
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
            u.role,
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
    user_id: int | None = None,
    job_id: str | None = None,
    limit: int = 200,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append('t.user_id = ?')
        params.append(int(user_id))
    if job_id:
        clauses.append('t.job_id = ?')
        params.append(str(job_id).strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ''
    lim = max(1, min(int(limit), 1000))
    params.append(lim)
    conn = get_conn(db_path)
    rows = conn.execute(
        f"""
        SELECT t.*, u.username, u.display_name
        FROM token_usage_events t
        LEFT JOIN users u ON u.id = t.user_id
        {where}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def log_audit(
    *,
    actor_user_id: int | None,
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


def list_audit_logs(*, limit: int = 100, db_path: Path | None = None) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 500))
    conn = get_conn(db_path)
    rows = conn.execute(
        """
        SELECT a.*, u.username AS actor_username
        FROM audit_logs a
        LEFT JOIN users u ON u.id = a.actor_user_id
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT ?
        """,
        (lim,),
    ).fetchall()
    return [dict(r) for r in rows]
