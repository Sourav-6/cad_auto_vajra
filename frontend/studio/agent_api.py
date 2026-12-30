"""Authenticated, versioned /api/v1/agent/* HTTP router and standalone gateway."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.parse
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any

from . import agent_jobs

API_PREFIX = '/api/v1/agent'
MAX_REQUEST_BYTES = 32 * 1024 * 1024  # 20 MB binary PDF + base64/multipart overhead
_LOOPBACK_IPS = frozenset({'127.0.0.1', '::1', '::ffff:127.0.0.1'})

_JOB_ID_PATH_RE = re.compile(r'^/api/v1/agent/jobs/([A-Za-z0-9_-]{4,120})(?:/(clarify|approve|cancel)|/artifacts/([A-Za-z0-9_-]{1,32}))?$')
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, list[float]] = {}
_RUNNER_OVERRIDE = None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _load_token_map() -> dict[str, str]:
    """Return mapping of tenant_id -> sha256(token) from env (never writes secrets)."""
    mapping: dict[str, str] = {}
    single = os.environ.get('AGENT_API_TOKEN', '').strip()
    if single:
        mapping['default'] = _hash_token(single)
    raw_multi = os.environ.get('AGENT_API_TOKENS', '').strip()
    if raw_multi:
        if raw_multi.startswith('{'):
            try:
                parsed = json.loads(raw_multi)
            except json.JSONDecodeError as exc:
                raise agent_jobs.AgentJobError(
                    503,
                    'AUTH_CONFIG_INVALID',
                    'AGENT_API_TOKENS contains invalid JSON.',
                ) from exc
            if not isinstance(parsed, dict):
                raise agent_jobs.AgentJobError(
                    503,
                    'AUTH_CONFIG_INVALID',
                    'AGENT_API_TOKENS JSON must be an object mapping tenant_id to token.',
                )
            for tid, tok in parsed.items():
                tok_s = str(tok or '').strip()
                tid_s = str(tid or '').strip()
                if tid_s and tok_s:
                    mapping[tid_s] = _hash_token(tok_s)
        else:
            for item in raw_multi.split(','):
                item = item.strip()
                if not item:
                    continue
                if ':' not in item:
                    raise agent_jobs.AgentJobError(
                        503,
                        'AUTH_CONFIG_INVALID',
                        'AGENT_API_TOKENS entries must use tenant_id:token format.',
                    )
                tid_s, tok_s = item.split(':', 1)
                if tid_s.strip() and tok_s.strip():
                    mapping[tid_s.strip()] = _hash_token(tok_s.strip())
    return mapping


def get_mode() -> str:
    raw = os.environ.get('AGENT_API_MODE', 'local').strip().lower()
    return 'hosted' if raw == 'hosted' else 'local'


def is_enabled_on_main_server() -> bool:
    if os.environ.get('AGENT_API_ENABLED', '').strip() in ('1', 'true', 'yes'):
        return True
    if os.environ.get('AGENT_API_TOKEN', '').strip() or os.environ.get('AGENT_API_TOKENS', '').strip():
        return True
    return False


def _allowed_origin(handler: Any) -> str | None:
    origin = str(handler.headers.get('Origin') or '').strip()
    if not origin:
        return None
    raw = os.environ.get('AGENT_API_ALLOWED_ORIGINS', '').strip()
    if not raw:
        return None
    allowlist = {item.strip() for item in raw.split(',') if item.strip()}
    return origin if origin in allowlist else None


def _send_agent_json(handler: Any, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode('utf-8')
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    allowed = _allowed_origin(handler)
    if allowed:
        handler.send_header('Access-Control-Allow-Origin', allowed)
        handler.send_header('Vary', 'Origin')
    handler.end_headers()
    handler.wfile.write(body)


def _send_agent_error(handler: Any, exc: agent_jobs.AgentJobError) -> None:
    retry_after = getattr(exc, 'retry_after', None)
    extra_headers = {'Retry-After': str(int(retry_after))} if retry_after else None
    body = json.dumps({
        'ok': False,
        'error': {
            'code': exc.code,
            'message': exc.message,
            'retryable': exc.retryable,
        },
    }).encode('utf-8')
    handler.send_response(exc.status)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    if extra_headers:
        for hk, hv in extra_headers.items():
            handler.send_header(hk, hv)
    allowed = _allowed_origin(handler)
    if allowed:
        handler.send_header('Access-Control-Allow-Origin', allowed)
        handler.send_header('Vary', 'Origin')
    handler.end_headers()
    handler.wfile.write(body)


def _authenticate(handler: Any) -> tuple[str, bool]:
    """Authenticate Bearer token (or loopback-only opt-in). Returns (tenant_id, auth_required)."""
    mode = get_mode()
    tokens = _load_token_map()
    client_ip = ''
    try:
        client_ip = str(handler.client_address[0] or '')
    except Exception:
        client_ip = ''
    local_no_auth = (
        mode == 'local'
        and os.environ.get('AGENT_API_LOCAL_NO_AUTH', '').strip() in ('1', 'true', 'yes')
        and client_ip in _LOOPBACK_IPS
    )

    if not tokens:
        if local_no_auth:
            return 'local', False
        raise agent_jobs.AgentJobError(
            503 if mode == 'hosted' else 401,
            'AUTH_REQUIRED',
            'Agent API authentication is not configured. Set AGENT_API_TOKEN (or AGENT_API_LOCAL_NO_AUTH=1 on loopback).',
        )

    auth_hdr = str(handler.headers.get('Authorization') or '').strip()
    if not auth_hdr.lower().startswith('bearer '):
        raise agent_jobs.AgentJobError(401, 'AUTH_REQUIRED', 'Missing Authorization: Bearer <token> header.')
    provided = auth_hdr[7:].strip()
    if not provided:
        raise agent_jobs.AgentJobError(401, 'AUTH_REQUIRED', 'Empty bearer token.')
    provided_hash = _hash_token(provided)
    matched_tenant = ''
    for tenant_id, expected_hash in tokens.items():
        if hmac.compare_digest(provided_hash, expected_hash):
            matched_tenant = tenant_id
    if not matched_tenant:
        raise agent_jobs.AgentJobError(401, 'AUTH_REQUIRED', 'Invalid bearer token.')
    return matched_tenant, True


def _check_rate_limit(tenant_id: str) -> None:
    try:
        rpm = max(1, int(os.environ.get('AGENT_API_RATE_LIMIT_RPM', '60') or '60'))
    except ValueError:
        rpm = 60
    now = time.monotonic()
    cutoff = now - 60.0
    with _RATE_LOCK:
        for stale_key in [k for k, v in _RATE_BUCKETS.items() if not v or v[-1] < cutoff]:
            _RATE_BUCKETS.pop(stale_key, None)
        hits = [ts for ts in _RATE_BUCKETS.get(tenant_id, []) if ts >= cutoff]
        if len(hits) >= rpm:
            _RATE_BUCKETS[tenant_id] = hits
            retry_after = max(1, int(60.0 - (now - hits[0])) + 1)
            err = agent_jobs.AgentJobError(429, 'RATE_LIMITED', f'Rate limit exceeded ({rpm} requests/minute).', retryable=True)
            err.retry_after = retry_after
            raise err
        hits.append(now)
        _RATE_BUCKETS[tenant_id] = hits


def _read_bounded_body(handler: Any) -> bytes:
    raw_len = handler.headers.get('Content-Length')
    if raw_len is None:
        raise agent_jobs.AgentJobError(411, 'INVALID_INPUT', 'Content-Length header is required.')
    try:
        length = int(raw_len)
    except ValueError:
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Invalid Content-Length header.')
    if length < 0:
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Invalid Content-Length header.')
    if length > MAX_REQUEST_BYTES:
        raise agent_jobs.AgentJobError(413, 'FILE_TOO_LARGE', f'Request body exceeds {MAX_REQUEST_BYTES // (1024 * 1024)} MB limit.')
    return handler.rfile.read(length) if length > 0 else b''


def _validate_llm_base_url(base_url: str, mode: str) -> str:
    import ipaddress
    parsed = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or '').strip().lower()
    if not host or parsed.username or parsed.password:
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'X-LLM-Base-URL must be a valid URL without credentials.')
    is_loopback = host in ('127.0.0.1', 'localhost', '::1')
    if parsed.scheme == 'http':
        if not (mode == 'local' and is_loopback):
            raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'X-LLM-Base-URL must use https:// (or loopback http:// in local mode).')
    elif parsed.scheme != 'https':
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'X-LLM-Base-URL must use https:// (or loopback http://).')
    if mode == 'hosted':
        if is_loopback:
            raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Loopback X-LLM-Base-URL is not permitted in hosted mode.')
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Private or reserved IP addresses are not permitted for X-LLM-Base-URL.')
        except ValueError:
            pass
    return base_url


def _extract_llm_override(handler: Any, body_obj: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Read optional ephemeral BYOK LLM headers/fields strictly into memory."""
    api_key = str(handler.headers.get('X-LLM-API-Key') or '').strip()
    base_url = str(handler.headers.get('X-LLM-Base-URL') or '').strip()
    model = str(handler.headers.get('X-LLM-Model') or '').strip()
    if body_obj and isinstance(body_obj.get('llm'), dict):
        llm = body_obj['llm']
        base_url = base_url or str(llm.get('base_url') or '').strip()
        model = model or str(llm.get('model') or '').strip()
    if not (api_key or base_url or model):
        return None
    out: dict[str, Any] = {}
    if api_key:
        out['api_key'] = api_key
    if base_url:
        out['base_url'] = _validate_llm_base_url(base_url, get_mode())
    if model:
        out['model'] = model[:160]
    return out


def _parse_upload_request(handler: Any) -> tuple[list[tuple[str, bytes]], dict[str, Any]]:
    """Parse bounded JSON (base64) or multipart/form-data upload request."""
    ctype = str(handler.headers.get('Content-Type') or '').strip()
    body = _read_bounded_body(handler)
    if ctype.lower().startswith('multipart/form-data'):
        header_blob = f'Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n'.encode('utf-8')
        msg = BytesParser(policy=email_default_policy).parsebytes(header_blob + body)
        if not msg.is_multipart():
            raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Malformed multipart/form-data body.')
        uploads: list[tuple[str, bytes]] = []
        fields: dict[str, Any] = {}
        for part in msg.iter_parts():
            disp_name = part.get_param('name', header='content-disposition') or ''
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b''
            if filename:
                uploads.append((filename, payload))
            elif disp_name:
                fields[disp_name] = payload.decode('utf-8', errors='replace')
        if 'export_formats' in fields and isinstance(fields['export_formats'], str):
            raw_exp = fields['export_formats'].strip()
            if raw_exp.startswith('['):
                try:
                    fields['export_formats'] = json.loads(raw_exp)
                except Exception:
                    fields['export_formats'] = [x.strip() for x in raw_exp.split(',') if x.strip()]
            else:
                fields['export_formats'] = [x.strip() for x in raw_exp.split(',') if x.strip()]
        if 'verify' in fields and isinstance(fields['verify'], str):
            fields['verify'] = fields['verify'].strip().lower() not in ('0', 'false', 'no')
        return uploads, fields

    if not body:
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Empty request body.')
    try:
        obj = json.loads(body.decode('utf-8'))
    except Exception:
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Invalid JSON body.')
    if not isinstance(obj, dict):
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'JSON body must be an object.')
    raw_files = obj.get('files') or []
    if not isinstance(raw_files, list):
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', '"files" must be a list.')
    if len(raw_files) > agent_jobs.MAX_FILES_PER_REQUEST:
        raise agent_jobs.AgentJobError(400, 'INVALID_FILE_TYPE', f'Maximum {agent_jobs.MAX_FILES_PER_REQUEST} files per request.')
    uploads = []
    for item in raw_files:
        if not isinstance(item, dict):
            raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Each entry in "files" must be an object.')
        fname = str(item.get('name') or item.get('filename') or '')
        b64 = str(item.get('data_base64') or item.get('data') or '')
        uploads.append((fname, agent_jobs.decode_base64_payload(b64, fname)))
    return uploads, obj


def _parse_json_object(handler: Any) -> dict[str, Any]:
    body = _read_bounded_body(handler)
    if not body:
        return {}
    try:
        obj = json.loads(body.decode('utf-8'))
    except Exception:
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'Invalid JSON body.')
    if not isinstance(obj, dict):
        raise agent_jobs.AgentJobError(400, 'INVALID_INPUT', 'JSON body must be an object.')
    return obj


def _safe_attachment_name(name: str) -> str:
    return re.sub(r'[^A-Za-z0-9._-]+', '_', Path(str(name or 'artifact')).name).strip('._') or 'artifact'


def _parse_bool_field(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    s = str(val).strip().lower()
    if s in ('0', 'false', 'no', 'off'):
        return False
    if s in ('1', 'true', 'yes', 'on'):
        return True
    return default


def dispatch(handler: Any, method: str, parsed: urllib.parse.ParseResult, *, enforce_enabled: bool = True) -> bool:
    """Handle any /api/v1/agent/* request. Returns True if handled."""
    path = parsed.path
    if path != API_PREFIX and not path.startswith(API_PREFIX + '/'):
        return False

    if method == 'OPTIONS':
        allowed = _allowed_origin(handler)
        if not allowed:
            handler.send_response(403)
            handler.send_header('Content-Length', '0')
            handler.end_headers()
            return True
        handler.send_response(204)
        handler.send_header('Access-Control-Allow-Origin', allowed)
        handler.send_header('Vary', 'Origin')
        handler.send_header('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS')
        handler.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type, X-LLM-API-Key, X-LLM-Base-URL, X-LLM-Model')
        handler.send_header('Content-Length', '0')
        handler.end_headers()
        return True

    if enforce_enabled and not is_enabled_on_main_server():
        _send_agent_error(
            handler,
            agent_jobs.AgentJobError(503, 'AGENT_API_DISABLED', 'Agent API is disabled. Set AGENT_API_ENABLED=1 and AGENT_API_TOKEN.'),
        )
        return True

    try:
        tenant_id, auth_required = _authenticate(handler)
        _check_rate_limit(tenant_id)
        mode = get_mode()

        if method == 'GET' and path == f'{API_PREFIX}/health':
            _send_agent_json(handler, 200, agent_jobs.health_payload(mode, auth_required))
            return True

        if method == 'POST' and path == f'{API_PREFIX}/analyze':
            uploads, _ = _parse_upload_request(handler)
            _send_agent_json(handler, 200, agent_jobs.analyze_uploads(uploads))
            return True

        if method == 'POST' and path == f'{API_PREFIX}/jobs':
            uploads, fields = _parse_upload_request(handler)
            llm_override = _extract_llm_override(handler, fields)
            exp_formats = fields.get('export_formats')
            if isinstance(exp_formats, str):
                exp_formats = [x.strip() for x in exp_formats.split(',') if x.strip()]
            res = agent_jobs.create_job(
                tenant_id=tenant_id,
                mode=mode,
                uploads=uploads,
                kernel=str(fields.get('kernel') or fields.get('backend') or 'solidcraft'),
                engine=str(fields.get('engine') or 'api'),
                prompt=str(fields.get('prompt') or ''),
                export_formats=exp_formats if isinstance(exp_formats, list) else ['step'],
                verify=_parse_bool_field(fields.get('verify'), True),
                llm_override=llm_override,
                runner_fn=_RUNNER_OVERRIDE,
            )
            _send_agent_json(handler, 202, res)
            return True

        match = _JOB_ID_PATH_RE.match(path)
        if not match:
            raise agent_jobs.AgentJobError(404, 'NOT_FOUND', 'Agent API endpoint not found.')

        job_id, action, artifact_kind = match.group(1), match.group(2), match.group(3)

        if method == 'GET' and action is None and artifact_kind is None:
            job_dir, meta = agent_jobs.resolve_tenant_job(job_id, tenant_id)
            _send_agent_json(handler, 200, agent_jobs.format_job_response(job_dir, meta))
            return True

        if method == 'DELETE' and action is None and artifact_kind is None:
            _send_agent_json(handler, 200, agent_jobs.delete_job(job_id, tenant_id))
            return True

        if method == 'GET' and artifact_kind is not None:
            job_dir, meta = agent_jobs.resolve_tenant_job(job_id, tenant_id)
            item, content_type, fname = agent_jobs.resolve_artifact(job_dir, str(meta.get('kernel') or 'solidcraft'), artifact_kind)
            data = item.read_bytes() if isinstance(item, Path) else item
            safe_fname = _safe_attachment_name(fname)
            handler.send_response(200)
            handler.send_header('Content-Type', content_type)
            handler.send_header('Content-Disposition', f'attachment; filename="{safe_fname}"')
            handler.send_header('Content-Length', str(len(data)))
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('X-Content-Type-Options', 'nosniff')
            allowed = _allowed_origin(handler)
            if allowed:
                handler.send_header('Access-Control-Allow-Origin', allowed)
                handler.send_header('Vary', 'Origin')
            handler.end_headers()
            handler.wfile.write(data)
            return True

        if method == 'POST' and action == 'clarify':
            obj = _parse_json_object(handler)
            llm_override = _extract_llm_override(handler, obj)
            res = agent_jobs.clarify_job(
                job_id=job_id,
                tenant_id=tenant_id,
                response_text=str(obj.get('response_text') or ''),
                table_responses=obj.get('table_responses') if isinstance(obj.get('table_responses'), list) else None,
                llm_override=llm_override,
                runner_fn=_RUNNER_OVERRIDE,
            )
            _send_agent_json(handler, 202, res)
            return True

        if method == 'POST' and action == 'approve':
            _send_agent_json(handler, 200, agent_jobs.approve_job(job_id, tenant_id))
            return True

        if method == 'POST' and action == 'cancel':
            _send_agent_json(handler, 200, agent_jobs.cancel_job(job_id, tenant_id))
            return True

        raise agent_jobs.AgentJobError(405, 'METHOD_NOT_ALLOWED', f'Method {method} not allowed on this endpoint.')
    except agent_jobs.AgentJobError as exc:
        _send_agent_error(handler, exc)
        return True
    except Exception:
        _send_agent_error(handler, agent_jobs.AgentJobError(500, 'INTERNAL_ERROR', 'Unexpected server error.'))
        return True


class ThreadedGatewayServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = (os.name != 'nt')


class AgentGatewayHandler(BaseHTTPRequestHandler):
    """Standalone HTTP handler exposing ONLY /api/v1/agent/* (zero UI/RCE/SSRF routes)."""

    def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover - quiet access logs
        pass

    def _handle(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if not dispatch(self, method, parsed, enforce_enabled=False):
            _send_agent_error(self, agent_jobs.AgentJobError(404, 'NOT_FOUND', 'Endpoint not found.'))

    def do_OPTIONS(self) -> None:
        self._handle('OPTIONS')

    def do_GET(self) -> None:
        self._handle('GET')

    def do_POST(self) -> None:
        self._handle('POST')

    def do_DELETE(self) -> None:
        self._handle('DELETE')


def run_gateway() -> None:  # pragma: no cover - CLI entrypoint
    host = os.environ.get('AGENT_API_HOST', '127.0.0.1').strip() or '127.0.0.1'
    port = int(os.environ.get('AGENT_API_PORT', '8095') or '8095')
    server = ThreadedGatewayServer((host, port), AgentGatewayHandler)
    print(f'CAD Studio Agent API Gateway ({get_mode()}) listening on http://{host}:{port}/api/v1/agent/health')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopping Agent API Gateway...')
    finally:
        server.server_close()


if __name__ == '__main__':  # pragma: no cover
    run_gateway()
