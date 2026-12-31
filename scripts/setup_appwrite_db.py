"""Idempotent bootstrap script to create Appwrite Database collections, attributes, and indexes.

All collections are created with empty client permissions (server API key only —
no Role.any() or Role.users() access), ensuring user work records, session rollups,
token usage, and audit logs are strictly accessible through admin-gated server APIs.

Usage:
    python scripts/setup_appwrite_db.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = REPO_ROOT / 'frontend'
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

from studio import appwrite, config  # noqa: E402

SCHEMA: list[dict] = [
    {
        'key': 'working_sessions',
        'name': 'Working Sessions',
        'attrs': [
            ('string', 'job_id', {'size': 128, 'required': True}),
            ('string', 'user_id', {'size': 64, 'required': False, 'default': ''}),
            ('string', 'username', {'size': 80, 'required': False, 'default': ''}),
            ('string', 'display_name', {'size': 100, 'required': False, 'default': ''}),
            ('string', 'session_name', {'size': 120, 'required': True}),
            ('string', 'engine', {'size': 40, 'required': False, 'default': ''}),
            ('string', 'kernel', {'size': 40, 'required': False, 'default': 'solidcraft'}),
            ('string', 'last_model', {'size': 120, 'required': False, 'default': ''}),
            ('string', 'status', {'size': 40, 'required': True}),
            ('integer', 'input_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'cached_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'output_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'reasoning_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'total_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'run_count', {'required': False, 'minimum': 0, 'default': 0}),
            ('boolean', 'is_deleted', {'required': False, 'default': False}),
            ('string', 'deleted_at', {'size': 40, 'required': False, 'default': ''}),
            ('string', 'created_at', {'size': 40, 'required': True}),
            ('string', 'updated_at', {'size': 40, 'required': True}),
        ],
        'indexes': [
            ('uidx_ws_job_id', 'unique', ['job_id'], None),
            ('idx_ws_user_updated', 'key', ['user_id', 'updated_at'], ['ASC', 'DESC']),
            ('idx_ws_status_updated', 'key', ['is_deleted', 'status', 'updated_at'], ['ASC', 'ASC', 'DESC']),
            ('idx_ws_updated', 'key', ['updated_at'], ['DESC']),
        ],
    },
    {
        'key': 'token_usage_events',
        'name': 'Token Usage Events',
        'attrs': [
            ('string', 'idempotency_key', {'size': 160, 'required': True}),
            ('string', 'user_id', {'size': 64, 'required': False, 'default': ''}),
            ('string', 'username', {'size': 80, 'required': False, 'default': ''}),
            ('string', 'display_name', {'size': 100, 'required': False, 'default': ''}),
            ('string', 'job_id', {'size': 128, 'required': True}),
            ('string', 'session_name_snapshot', {'size': 120, 'required': True}),
            ('string', 'engine', {'size': 40, 'required': False, 'default': ''}),
            ('string', 'kernel', {'size': 40, 'required': False, 'default': 'solidcraft'}),
            ('string', 'model', {'size': 120, 'required': False, 'default': ''}),
            ('string', 'event_type', {'size': 24, 'required': True}),
            ('integer', 'input_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'cached_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'output_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'reasoning_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'total_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('float', 'duration_s', {'required': False, 'default': 0.0}),
            ('string', 'status', {'size': 40, 'required': False, 'default': ''}),
            ('string', 'created_at', {'size': 40, 'required': True}),
        ],
        'indexes': [
            ('uidx_tue_idem', 'unique', ['idempotency_key'], None),
            ('idx_tue_user_created', 'key', ['user_id', 'created_at'], ['ASC', 'DESC']),
            ('idx_tue_job_created', 'key', ['job_id', 'created_at'], ['ASC', 'DESC']),
            ('idx_tue_model_created', 'key', ['model', 'created_at'], ['ASC', 'DESC']),
            ('idx_tue_created', 'key', ['created_at'], ['DESC']),
        ],
    },
    {
        'key': 'work_records',
        'name': 'Admin Work Records',
        'attrs': [
            ('string', 'idempotency_key', {'size': 160, 'required': True}),
            ('string', 'user_id', {'size': 64, 'required': False, 'default': ''}),
            ('string', 'username_snapshot', {'size': 80, 'required': False, 'default': ''}),
            ('string', 'display_name_snapshot', {'size': 100, 'required': False, 'default': ''}),
            ('string', 'job_id', {'size': 128, 'required': True}),
            ('string', 'session_name_snapshot', {'size': 120, 'required': True}),
            ('string', 'event_type', {'size': 24, 'required': True}),
            ('string', 'engine', {'size': 40, 'required': False, 'default': ''}),
            ('string', 'kernel', {'size': 40, 'required': False, 'default': 'solidcraft'}),
            ('string', 'model', {'size': 120, 'required': False, 'default': ''}),
            ('string', 'status', {'size': 40, 'required': True}),
            ('string', 'part_name', {'size': 200, 'required': False, 'default': ''}),
            ('text', 'prompt_text', {'size': 16384, 'required': False, 'default': ''}),
            ('text', 'drawings_json', {'size': 4096, 'required': False, 'default': '[]'}),
            ('text', 'outputs_json', {'size': 8192, 'required': False, 'default': '[]'}),
            ('text', 'metrics_json', {'size': 4096, 'required': False, 'default': '{}'}),
            ('text', 'validation_summary', {'size': 4096, 'required': False, 'default': ''}),
            ('text', 'findings_json', {'size': 16384, 'required': False, 'default': '[]'}),
            ('text', 'clarification_text', {'size': 8192, 'required': False, 'default': ''}),
            ('text', 'interactions_json', {'size': 32768, 'required': False, 'default': '[]'}),
            ('integer', 'input_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'cached_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'output_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'reasoning_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('integer', 'total_tokens', {'required': False, 'minimum': 0, 'default': 0}),
            ('float', 'duration_s', {'required': False, 'default': 0.0}),
            ('string', 'created_at', {'size': 40, 'required': True}),
        ],
        'indexes': [
            ('uidx_wr_idem', 'unique', ['idempotency_key'], None),
            ('idx_wr_user_created', 'key', ['user_id', 'created_at'], ['ASC', 'DESC']),
            ('idx_wr_job_created', 'key', ['job_id', 'created_at'], ['ASC', 'DESC']),
            ('idx_wr_status_created', 'key', ['status', 'created_at'], ['ASC', 'DESC']),
            ('idx_wr_created', 'key', ['created_at'], ['DESC']),
        ],
    },
    {
        'key': 'audit_logs',
        'name': 'Audit Logs',
        'attrs': [
            ('string', 'actor_user_id', {'size': 64, 'required': False, 'default': ''}),
            ('string', 'actor_username', {'size': 80, 'required': False, 'default': ''}),
            ('string', 'action', {'size': 80, 'required': True}),
            ('string', 'target_type', {'size': 40, 'required': False, 'default': ''}),
            ('string', 'target_id', {'size': 128, 'required': False, 'default': ''}),
            ('string', 'detail_json', {'size': 4096, 'required': False, 'default': '{}'}),
            ('string', 'created_at', {'size': 40, 'required': True}),
        ],
        'indexes': [
            ('idx_al_created', 'key', ['created_at'], ['DESC']),
            ('idx_al_actor_created', 'key', ['actor_user_id', 'created_at'], ['ASC', 'DESC']),
            ('idx_al_action', 'key', ['action'], ['ASC']),
        ],
    },
]


def _ensure_database(db_id: str) -> None:
    try:
        appwrite.get_database(db_id)
        print(f'[OK] Database exists: {db_id}')
    except appwrite.AppwriteError as exc:
        if exc.status != 404:
            raise
        appwrite.create_database(db_id, 'CAD Studio')
        print(f'[CREATED] Database: {db_id}')


def _ensure_collection(db_id: str, col_id: str, name: str) -> None:
    try:
        col = appwrite.get_collection(col_id, db_id=db_id)
        perms = col.get('$permissions') or []
        if any('any' in str(p).lower() or 'users' in str(p).lower() for p in perms):
            print(f'[WARN] Collection {col_id} has non-empty client permissions: {perms}')
        else:
            print(f'[OK] Collection exists (server-only): {col_id}')
    except appwrite.AppwriteError as exc:
        if exc.status != 404:
            raise
        appwrite.create_collection(col_id, name, permissions=[], document_security=False, db_id=db_id)
        print(f'[CREATED] Collection (server-only): {col_id}')


def _create_attr(db_id: str, col_id: str, kind: str, key: str, kwargs: dict) -> None:
    try:
        if kind == 'string':
            appwrite.create_string_attribute(col_id, key, kwargs['size'], required=kwargs.get('required', False), default=kwargs.get('default'), db_id=db_id)
        elif kind == 'text':
            appwrite.create_text_attribute(col_id, key, kwargs.get('size', 16384), required=kwargs.get('required', False), default=kwargs.get('default'), db_id=db_id)
        elif kind == 'integer':
            appwrite.create_integer_attribute(col_id, key, required=kwargs.get('required', False), minimum=kwargs.get('minimum'), maximum=kwargs.get('maximum'), default=kwargs.get('default'), db_id=db_id)
        elif kind == 'float':
            appwrite.create_float_attribute(col_id, key, required=kwargs.get('required', False), default=kwargs.get('default'), db_id=db_id)
        elif kind == 'boolean':
            appwrite.create_boolean_attribute(col_id, key, required=kwargs.get('required', False), default=kwargs.get('default'), db_id=db_id)
        print(f'  [CREATED] attr {col_id}.{key} ({kind})')
    except appwrite.AppwriteError as exc:
        if exc.status == 409:
            return
        raise


def _wait_for_attributes(db_id: str, col_id: str, expected_keys: set[str], timeout_s: float = 60.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        col = appwrite.get_collection(col_id, db_id=db_id)
        attrs = col.get('attributes') or col.get('columns') or []
        statuses = {str(a.get('key')): str(a.get('status') or '') for a in attrs}
        if expected_keys.issubset(statuses.keys()) and all(statuses[k] == 'available' for k in expected_keys):
            return
        failed = [k for k in expected_keys if statuses.get(k) == 'failed']
        if failed:
            raise RuntimeError(f'Appwrite attributes failed on {col_id}: {failed}')
        time.sleep(1.0)
    raise TimeoutError(f'Timed out waiting for attributes on {col_id}')


def _check_schema(db_id: str) -> int:
    """Verify database, tables/collections, columns/attributes, and indexes without mutating."""
    missing = 0
    try:
        info = appwrite.get_database(db_id)
        print(f'[OK] Database exists: {db_id} (type={info.get("type") or "databases"})')
    except appwrite.AppwriteError as exc:
        print(f'[MISSING] Database {db_id}: {exc.message}')
        return 1
    for spec in SCHEMA:
        col_id = appwrite.collection_id(spec['key'])
        try:
            col = appwrite.get_collection(col_id, db_id=db_id)
        except appwrite.AppwriteError as exc:
            print(f'[MISSING] Table/Collection {col_id}: {exc.message}')
            missing += 1
            continue
        perms = col.get('$permissions') or []
        if any('any' in str(p).lower() or 'users' in str(p).lower() for p in perms):
            print(f'[WARN] {col_id} has non-empty client permissions: {perms}')
            missing += 1
        attrs = col.get('attributes') or col.get('columns') or []
        attr_status = {str(a.get('key')): str(a.get('status') or '') for a in attrs}
        expected_attrs = {key for _, key, _ in spec['attrs']}
        bad_attrs = sorted(k for k in expected_attrs if attr_status.get(k) != 'available')
        idxs = col.get('indexes') or []
        idx_status = {str(i.get('key')): str(i.get('status') or '') for i in idxs}
        expected_idxs = {k for k, _, _, _ in spec['indexes']}
        bad_idxs = sorted(k for k in expected_idxs if idx_status.get(k) != 'available')
        if bad_attrs or bad_idxs:
            print(f'[MISSING] {col_id}: attrs={bad_attrs} indexes={bad_idxs}')
            missing += 1
        else:
            print(f'[OK] {col_id}: {len(expected_attrs)} cols, {len(expected_idxs)} indexes (server-only)')
    if missing:
        print(f'\nSchema check FAILED ({missing} issue(s)). Run without --check to repair.')
        return 1
    print('\nSchema check PASSED.')
    return 0


def main() -> int:
    check_only = '--check' in sys.argv[1:]
    for dotenv_path in (REPO_ROOT / '.env', FRONTEND_DIR / '.env'):
        config._load_dotenv_file(dotenv_path)
    if not appwrite.admin_api_configured():
        print('ERROR: Set APPWRITE_PROJECT_ID and APPWRITE_API_KEY in .env first.', file=sys.stderr)
        return 1
    db_id = appwrite.database_id()
    print(f'Endpoint: {appwrite.endpoint()}')
    print(f'Database: {db_id}')
    if check_only:
        return _check_schema(db_id)
    _ensure_database(db_id)
    for spec in SCHEMA:
        col_id = appwrite.collection_id(spec['key'])
        _ensure_collection(db_id, col_id, spec['name'])
        for kind, key, kwargs in spec['attrs']:
            _create_attr(db_id, col_id, kind, key, kwargs)
        expected = {key for _, key, _ in spec['attrs']}
        _wait_for_attributes(db_id, col_id, expected)
        for idx_key, idx_type, idx_attrs, idx_orders in spec['indexes']:
            try:
                appwrite.create_index(col_id, idx_key, idx_type, idx_attrs, orders=idx_orders, db_id=db_id)
                print(f'  [CREATED] index {col_id}.{idx_key}')
            except appwrite.AppwriteError as exc:
                if exc.status != 409:
                    raise
    print('\nAppwrite database setup complete. Set APPWRITE_DATABASE_ID=' + db_id + ' in .env.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
