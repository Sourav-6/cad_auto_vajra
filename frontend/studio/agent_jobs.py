"""Tenant-scoped, concurrency-bounded job management for /api/v1/agent/*."""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

from . import analytics_pdf, builds, config, history, kernels, sessions

AGENT_JOB_META = 'agent_job.json'
AGENT_JOB_PREFIX = 'agent_'
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_FILES_PER_REQUEST = 6
MAX_PDF_PAGES = 12
ALLOWED_INPUT_EXTS = frozenset({'.pdf', '.png', '.jpg', '.jpeg'})
ALLOWED_EXPORT_FORMATS = frozenset({'step', 'stp'})
ALLOWED_ARTIFACT_KINDS = frozenset({
    'sc', 'sldprt', 'step', 'stp', 'analytics_pdf',
    'evidence_json', 'validation_json', 'preview_png',
})
ALLOWED_ENGINES = frozenset({'api', 'blueprint', 'codex'})

_SAFE_NAME_RE = re.compile(r'[^A-Za-z0-9._-]+')
_PATH_WIN_RE = re.compile(r'[A-Za-z]:[\\/][^\s"\'<>|]+')
_PATH_UNIX_RE = re.compile(r'(?:(?<=[\s"\':])|^)/(?:Users|home|tmp|var|opt|srv|root)/[^\s"\'<>|]+')

_REGISTRY_LOCK = threading.Lock()
_ACTIVE_CANCEL_EVENTS: dict[str, threading.Event] = {}
_ACTIVE_BUILD_IDS: dict[str, str] = {}
_SC_SEMAPHORE: threading.Semaphore | None = None
_SW_SEMAPHORE: threading.Semaphore | None = None
_SEM_LIMITS: tuple[int, int] = (0, 0)


class AgentJobError(Exception):
    """Structured error returned safely by the Agent API without leaking internals."""

    def __init__(self, status: int, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)
        self.retryable = bool(retryable)


def _int_env(name: str, default: int, *, minimum: int = 1, maximum: int = 32) -> int:
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def _get_kernel_semaphore(kernel: str) -> threading.Semaphore:
    global _SC_SEMAPHORE, _SW_SEMAPHORE, _SEM_LIMITS
    sc_lim = _int_env('AGENT_MAX_CONCURRENT_SOLIDCRAFT', 2, minimum=1, maximum=8)
    sw_lim = _int_env('AGENT_MAX_CONCURRENT_SOLIDWORKS', 1, minimum=1, maximum=2)
    with _REGISTRY_LOCK:
        if _SC_SEMAPHORE is None or _SW_SEMAPHORE is None or _SEM_LIMITS != (sc_lim, sw_lim):
            _SC_SEMAPHORE = threading.Semaphore(sc_lim)
            _SW_SEMAPHORE = threading.Semaphore(sw_lim)
            _SEM_LIMITS = (sc_lim, sw_lim)
        return _SW_SEMAPHORE if kernel == config.KERNEL_SOLIDWORKS else _SC_SEMAPHORE


def sanitize_message(text: Any, *secrets: str, max_len: int = 400) -> str:
    """Scrub API keys and server filesystem paths before returning or persisting text."""
    msg = str(text if text is not None else '').strip()
    env_secrets = (
        os.environ.get('API_KEY', ''),
        os.environ.get('OPENAI_API_KEY', ''),
        os.environ.get('AGENT_API_TOKEN', ''),
    )
    for secret in (*secrets, *env_secrets):
        if secret and len(secret) >= 4:
            msg = msg.replace(secret, '[REDACTED]')
    msg = _PATH_WIN_RE.sub('[path]', msg)
    msg = _PATH_UNIX_RE.sub('[path]', msg)
    if len(msg) > max_len:
        msg = msg[: max_len - 1].rstrip() + '…'
    return msg


def _sanitize_filename(raw_name: str, fallback_idx: int) -> str:
    base = Path(str(raw_name or '')).name
    cleaned = _SAFE_NAME_RE.sub('_', base).strip('._- ')
    if not cleaned:
        cleaned = f'drawing_{fallback_idx}.pdf'
    if len(cleaned) > 100:
        stem = cleaned[:88]
        ext = Path(cleaned).suffix[:12]
        cleaned = f'{stem}{ext}'
    return cleaned


def _pdf_page_count(raw_bytes: bytes) -> int:
    """Return PDF page count via PyMuPDF (or pdfinfo fallback). Raises AgentJobError on failure."""
    try:
        import fitz  # PyMuPDF (AGPL-3.0 / commercial — see Phase 2 licensing notes)
        with fitz.open(stream=raw_bytes, filetype='pdf') as doc:
            if getattr(doc, 'needs_pass', False):
                raise AgentJobError(400, 'INVALID_FILE_TYPE', 'Password-protected PDFs are not supported.')
            return int(len(doc))
    except AgentJobError:
        raise
    except ImportError:
        pdfinfo = shutil.which('pdfinfo')
        if not pdfinfo:
            raise AgentJobError(500, 'INTERNAL_ERROR', 'PDF validation library is unavailable on this host.')
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tf:
            tf.write(raw_bytes)
            tmp_path = Path(tf.name)
        try:
            proc = subprocess.run([pdfinfo, str(tmp_path)], capture_output=True, text=True, timeout=15)
            match = re.search(r'^Pages:\s+(\d+)', proc.stdout or '', re.MULTILINE)
            if proc.returncode != 0 or not match:
                raise AgentJobError(400, 'INVALID_FILE_TYPE', 'Uploaded PDF could not be parsed.')
            return int(match.group(1))
        finally:
            tmp_path.unlink(missing_ok=True)
    except Exception:
        raise AgentJobError(400, 'INVALID_FILE_TYPE', 'Uploaded PDF appears corrupt or unreadable.')


def validate_upload_file(raw_name: str, raw_bytes: bytes, idx: int = 1) -> tuple[str, bytes, int | None]:
    """Validate extension, byte size, magic bytes, and PDF page limit."""
    safe_name = _sanitize_filename(raw_name, idx)
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_INPUT_EXTS:
        raise AgentJobError(
            400,
            'INVALID_FILE_TYPE',
            f'Unsupported file type "{ext or "unknown"}". Allowed: .pdf, .png, .jpg, .jpeg.',
        )
    if not raw_bytes:
        raise AgentJobError(400, 'INVALID_FILE_TYPE', f'Uploaded file "{safe_name}" is empty.')
    if len(raw_bytes) > MAX_PDF_BYTES:
        raise AgentJobError(
            413,
            'FILE_TOO_LARGE',
            f'Uploaded file "{safe_name}" exceeds the {MAX_PDF_BYTES // (1024 * 1024)} MB limit.',
        )

    pages: int | None = None
    if ext == '.pdf':
        if not raw_bytes.startswith(b'%PDF-'):
            raise AgentJobError(400, 'INVALID_FILE_TYPE', f'File "{safe_name}" is not a valid PDF document.')
        pages = _pdf_page_count(raw_bytes)
        if pages < 1 or pages > MAX_PDF_PAGES:
            raise AgentJobError(
                400,
                'PDF_PAGE_LIMIT',
                f'PDF "{safe_name}" has {pages} page(s); limit is 1 to {MAX_PDF_PAGES} pages.',
            )
    elif ext == '.png':
        if not raw_bytes.startswith(b'\x89PNG\r\n\x1a\n'):
            raise AgentJobError(400, 'INVALID_FILE_TYPE', f'File "{safe_name}" is not a valid PNG image.')
    elif ext in ('.jpg', '.jpeg'):
        if not raw_bytes.startswith(b'\xff\xd8\xff'):
            raise AgentJobError(400, 'INVALID_FILE_TYPE', f'File "{safe_name}" is not a valid JPEG image.')

    return safe_name, raw_bytes, pages


def decode_base64_payload(data_str: str, filename: str) -> bytes:
    """Decode base64 or data-URL payload with pre-decode length check."""
    text = str(data_str or '').strip()
    if ',' in text and text.lower().startswith('data:'):
        text = text.split(',', 1)[1].strip()
    # Base64 expands 3 bytes into 4 chars; reject clearly oversized strings before decoding.
    max_b64_chars = int(MAX_PDF_BYTES * 4 / 3) + 1024
    if len(text) > max_b64_chars:
        raise AgentJobError(
            413,
            'FILE_TOO_LARGE',
            f'Uploaded file "{filename}" exceeds the {MAX_PDF_BYTES // (1024 * 1024)} MB limit.',
        )
    try:
        return base64.b64decode(text, validate=True)
    except Exception:
        raise AgentJobError(400, 'INVALID_FILE_TYPE', f'Invalid base64 payload for "{filename}".')


def save_validated_uploads(inputs_dir: Path, uploads: list[tuple[str, bytes]]) -> list[dict[str, Any]]:
    """Validate and save uploaded files solely under an isolated job inputs directory."""
    if not uploads:
        raise AgentJobError(400, 'INVALID_FILE_TYPE', 'At least one drawing file (.pdf, .png, .jpg) is required.')
    if len(uploads) > MAX_FILES_PER_REQUEST:
        raise AgentJobError(400, 'INVALID_FILE_TYPE', f'Maximum {MAX_FILES_PER_REQUEST} files per request.')

    inputs_dir.mkdir(parents=True, exist_ok=True)
    root = inputs_dir.resolve()
    saved: list[dict[str, Any]] = []
    used_names: set[str] = set()
    for idx, (raw_name, raw_bytes) in enumerate(uploads, start=1):
        safe_name, content, pages = validate_upload_file(raw_name, raw_bytes, idx=idx)
        candidate = safe_name
        if candidate.lower() in used_names:
            stem = Path(safe_name).stem
            ext = Path(safe_name).suffix
            candidate = f'{stem}_{uuid.uuid4().hex[:6]}{ext}'
        used_names.add(candidate.lower())
        dest = (inputs_dir / candidate).resolve()
        if not dest.is_relative_to(root):
            raise AgentJobError(400, 'INVALID_FILE_TYPE', 'Invalid upload filename.')
        dest.write_bytes(content)
        saved.append({
            'name': candidate,
            'size_bytes': len(content),
            'pages': pages,
            'path': dest,
        })
    return saved


def _write_agent_meta(job_dir: Path, data: dict[str, Any]) -> None:
    path = job_dir / AGENT_JOB_META
    tmp = job_dir / f'.{AGENT_JOB_META}.{uuid.uuid4().hex[:6]}.tmp'
    tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
    try:
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.015 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _read_agent_meta(job_dir: Path) -> dict[str, Any] | None:
    path = job_dir / AGENT_JOB_META
    if not path.is_file():
        return None
    data = sessions._read_json_file(path)
    return data if isinstance(data, dict) else None


def resolve_tenant_job(job_id: str, tenant_id: str) -> tuple[Path, dict[str, Any]]:
    """Resolve an agent job directory and enforce strict tenant ownership."""
    job_dir = sessions._resolve_session_dir(job_id)
    if job_dir is None:
        raise AgentJobError(404, 'JOB_NOT_FOUND', 'Job not found.')
    meta = _read_agent_meta(job_dir)
    if not meta or str(meta.get('tenant_id') or '') != str(tenant_id):
        raise AgentJobError(404, 'JOB_NOT_FOUND', 'Job not found.')
    return job_dir, meta


def _update_agent_meta(job_dir: Path, **updates: Any) -> dict[str, Any]:
    meta = _read_agent_meta(job_dir) or {}
    meta.update(updates)
    meta['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
    _write_agent_meta(job_dir, meta)
    return meta


def health_payload(mode: str, auth_required: bool) -> dict[str, Any]:
    """Return capability discovery payload without exposing secrets or local paths."""
    sc_cli_ok = bool(shutil.which('solidcraft-cli') or Path(r'C:\Program Files\SolidCraft\solidcraft-cli.exe').is_file())
    sw_status = kernels.get_solidworks_status()
    hosted = (mode == 'hosted')
    sw_available = (not hosted) and bool(sw_status.get('available'))
    sw_reason = (
        'SolidWorks desktop COM is disabled on hosted multi-tenant gateways.'
        if hosted
        else ('' if sw_available else str(sw_status.get('reason') or 'SolidWorks desktop/pywin32 unavailable.'))
    )
    engines = ['api', 'blueprint']
    if not hosted or os.environ.get('AGENT_ALLOW_CODEX', '').strip() == '1':
        if config.codex_acp_bridge:
            try:
                if config.codex_acp_bridge.get_codex_acp_status().get('available'):
                    engines.append('codex')
            except Exception:
                pass
    return {
        'ok': True,
        'api_version': 'v1',
        'mode': mode,
        'os': os.name,
        'auth_required': bool(auth_required),
        'kernels': {
            'solidcraft': {
                'available': sc_cli_ok,
                'headless': sc_cli_ok,
                'native_format': 'sc',
                'export_formats': ['step', 'stp'],
                'engines': [e for e in engines],
            },
            'solidworks': {
                'available': sw_available,
                'headless': False,
                'version': sw_status.get('version') or '',
                'native_format': 'sldprt',
                'export_formats': ['step', 'stp'],
                'engines': [e for e in engines if e != 'blueprint'],
                'reason': sw_reason,
            },
        },
        'supported_inputs': sorted(ALLOWED_INPUT_EXTS),
        'supported_artifacts': sorted(ALLOWED_ARTIFACT_KINDS),
        'limits': {
            'max_file_mb': MAX_PDF_BYTES // (1024 * 1024),
            'max_files_per_request': MAX_FILES_PER_REQUEST,
            'max_pdf_pages': MAX_PDF_PAGES,
        },
    }


def _aggregate_evidence_fields(evidence: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Aggregate projection and dimensions across top-level and per-document manifest entries."""
    projection = str(evidence.get('projection') or '').strip()
    dims: list[dict[str, Any]] = list(evidence.get('dimensions') or [])
    for doc in (evidence.get('documents') or []):
        if not isinstance(doc, dict):
            continue
        if not projection and doc.get('projection'):
            projection = str(doc.get('projection')).strip()
        if not evidence.get('dimensions'):
            for dim in (doc.get('dimensions') or []):
                if isinstance(dim, dict):
                    dims.append(dim)
    return projection, dims


def analyze_uploads(uploads: list[tuple[str, bytes]]) -> dict[str, Any]:
    """Run deterministic drawing evidence extraction without starting a CAD build."""
    with tempfile.TemporaryDirectory(prefix='cad_studio_analyze_') as tmp:
        tmp_dir = Path(tmp)
        saved = save_validated_uploads(tmp_dir / 'inputs', uploads)
        paths = [item['path'] for item in saved]
        import drawing_evidence
        manifest = drawing_evidence.write_evidence_manifest(
            paths,
            tmp_dir / 'evidence',
            dpi=200,
            render_crops=False,
            search_dirs=[tmp_dir / 'inputs'],
        )
        projection, dimensions = _aggregate_evidence_fields(manifest)
        return {
            'ok': True,
            'files': [{'name': s['name'], 'size_bytes': s['size_bytes'], 'pages': s['pages']} for s in saved],
            'document_type': manifest.get('document_type') or 'single_part',
            'units': manifest.get('units') or '',
            'projection': projection,
            'needs_ocr': bool(manifest.get('needs_ocr')),
            'dimensions': dimensions[:200],
            'references': manifest.get('references') or [],
            'missing_references': manifest.get('missing_references') or [],
            'assembly_items': manifest.get('assembly_items') or [],
            'warnings': [sanitize_message(w) for w in (manifest.get('warnings') or [])][:30],
        }


def _find_native_file(job_dir: Path, kernel: str) -> Path | None:
    ext = '.sldprt' if kernel == config.KERNEL_SOLIDWORKS else '.sc'
    files = sorted(
        (p for p in job_dir.glob(f'*{ext}') if p.is_file() and p.name != f'partial{ext}'),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if files:
        return files[0]
    partial = job_dir / f'partial{ext}'
    return partial if partial.is_file() else None


def _find_step_file(job_dir: Path) -> Path | None:
    files = sorted(
        (p for p in job_dir.iterdir() if p.is_file() and p.suffix.lower() in ('.step', '.stp')),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return files[0] if files else None


def resolve_artifact(job_dir: Path, kernel: str, kind: str) -> tuple[Path | bytes, str, str]:
    """Return (path_or_bytes, content_type, download_filename) for allowlisted artifact kinds."""
    clean_kind = str(kind or '').strip().lower()
    if clean_kind not in ALLOWED_ARTIFACT_KINDS:
        raise AgentJobError(400, 'UNSUPPORTED_EXPORT_FORMAT', f'Unsupported artifact kind "{clean_kind}".')

    root = job_dir.resolve()

    def _check_file(p: Path | None) -> Path:
        if p is None or p.is_symlink():
            raise AgentJobError(404, 'JOB_NOT_FOUND', f'Artifact "{clean_kind}" is not available.')
        rp = p.resolve()
        if not rp.is_relative_to(root) or not rp.is_file():
            raise AgentJobError(404, 'JOB_NOT_FOUND', f'Artifact "{clean_kind}" is not available.')
        return rp

    if clean_kind == 'sc':
        fp = _check_file(_find_native_file(job_dir, config.KERNEL_SOLIDCRAFT))
        return fp, 'application/octet-stream', fp.name
    if clean_kind == 'sldprt':
        fp = _check_file(_find_native_file(job_dir, config.KERNEL_SOLIDWORKS))
        return fp, 'application/octet-stream', fp.name
    if clean_kind in ('step', 'stp'):
        fp = _check_file(_find_step_file(job_dir))
        return fp, 'application/step', fp.name
    if clean_kind == 'evidence_json':
        fp = _check_file(job_dir / 'evidence.json')
        return fp, 'application/json; charset=utf-8', 'evidence.json'
    if clean_kind == 'validation_json':
        fp = _check_file(job_dir / 'validation.json')
        return fp, 'application/json; charset=utf-8', 'validation.json'
    if clean_kind == 'analytics_pdf':
        status, payload, filename = analytics_pdf.build_measurement_analytics_pdf(job_dir.name)
        if status != 200 or not isinstance(payload, (bytes, bytearray)):
            raise AgentJobError(500, 'INTERNAL_ERROR', 'Could not generate measurement analytics PDF.')
        return bytes(payload), 'application/pdf', filename
    if clean_kind == 'preview_png':
        renders = sorted((job_dir / 'renders').glob('*.png'), key=lambda p: p.stat().st_mtime, reverse=True) if (job_dir / 'renders').is_dir() else []
        if renders:
            fp = _check_file(renders[0])
            return fp, 'image/png', fp.name
        inputs_png = sorted((job_dir / 'inputs').glob('*.png')) if (job_dir / 'inputs').is_dir() else []
        fp = _check_file(inputs_png[0] if inputs_png else None)
        return fp, 'image/png', fp.name

    raise AgentJobError(404, 'JOB_NOT_FOUND', f'Artifact "{clean_kind}" is not available.')


def _list_available_artifacts(job_dir: Path, kernel: str) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    step_file = _find_step_file(job_dir)
    step_kind = 'stp' if (step_file is not None and step_file.suffix.lower() == '.stp') else 'step'
    preview_file: Path | None = None
    renders_dir = job_dir / 'renders'
    if renders_dir.is_dir():
        renders = sorted(renders_dir.glob('*.png'), key=lambda p: p.stat().st_mtime, reverse=True)
        if renders:
            preview_file = renders[0]
    if preview_file is None and (job_dir / 'inputs').is_dir():
        inputs_png = sorted((job_dir / 'inputs').glob('*.png'))
        if inputs_png:
            preview_file = inputs_png[0]
    checks: list[tuple[str, Path | None]] = [
        ('sc', _find_native_file(job_dir, config.KERNEL_SOLIDCRAFT)),
        ('sldprt', _find_native_file(job_dir, config.KERNEL_SOLIDWORKS)),
        (step_kind, step_file),
        ('evidence_json', job_dir / 'evidence.json'),
        ('validation_json', job_dir / 'validation.json'),
        ('preview_png', preview_file),
    ]
    for kind, p in checks:
        if p is not None and p.is_file() and not p.is_symlink():
            artifacts.append({
                'kind': kind,
                'filename': p.name,
                'size_bytes': p.stat().st_size,
                'url': f'/api/v1/agent/jobs/{job_dir.name}/artifacts/{kind}',
            })
    artifacts.append({
        'kind': 'analytics_pdf',
        'filename': f'{job_dir.name}_measurement_analytics.pdf',
        'size_bytes': None,
        'url': f'/api/v1/agent/jobs/{job_dir.name}/artifacts/analytics_pdf',
    })
    return artifacts


def format_job_response(job_dir: Path, meta: dict[str, Any]) -> dict[str, Any]:
    """Build sanitized external status payload for GET /api/v1/agent/jobs/{id}."""
    validation = sessions._read_json_file(job_dir / 'validation.json') or {}
    evidence = sessions._read_json_file(job_dir / 'evidence.json') or {}
    session_meta = sessions._read_json_file(job_dir / 'session.json') or {}

    if evidence:
        ev_proj, ev_dims = _aggregate_evidence_fields(evidence)
        evidence_summary = {
            'document_type': evidence.get('document_type') or 'single_part',
            'units': evidence.get('units') or '',
            'projection': ev_proj,
            'dimension_count': len(ev_dims),
            'missing_references': evidence.get('missing_references') or [],
            'needs_ocr': bool(evidence.get('needs_ocr')),
        }
    else:
        evidence_summary = None

    validation_summary = {
        'ok': validation.get('ok'),
        'review_required': bool(validation.get('review_required')),
        'needs_input': bool(validation.get('needs_input')),
        'review_summary': sanitize_message(validation.get('review_summary') or '', max_len=600),
        'checks': validation.get('checks') or [],
    } if validation else None

    return {
        'ok': True,
        'job_id': job_dir.name,
        'status': meta.get('status') or session_meta.get('status') or 'queued',
        'stage': meta.get('stage') or '',
        'progress': meta.get('progress', 0),
        'kernel': meta.get('kernel') or config.DEFAULT_KERNEL,
        'engine': meta.get('engine') or 'api',
        'created_at': meta.get('created_at') or '',
        'updated_at': meta.get('updated_at') or '',
        'inputs': [{'name': i['name'], 'size_bytes': i['size_bytes'], 'pages': i.get('pages')} for i in (meta.get('inputs') or [])],
        'body_count': validation.get('body_count') or session_meta.get('body_count'),
        'closed': validation.get('closed'),
        'volume_mm3': validation.get('volume_mm3') if validation.get('volume_mm3') is not None else session_meta.get('volume_mm3'),
        'evidence_summary': evidence_summary,
        'validation_summary': validation_summary,
        'findings': [sanitize_message(f, max_len=300) for f in (validation.get('findings') or [])][:20],
        'review_items': validation.get('review_items') or [],
        'artifacts': _list_available_artifacts(job_dir, str(meta.get('kernel') or config.DEFAULT_KERNEL)),
        'error': meta.get('error'),
    }


def _validate_kernel_engine(kernel_raw: str, engine_raw: str, export_formats: list[str], mode: str) -> tuple[str, str, list[str]]:
    kernel = kernels.normalize_kernel(kernel_raw)
    if kernel not in config.KERNELS:
        raise AgentJobError(400, 'UNSUPPORTED_KERNEL', f'Unsupported kernel "{kernel_raw}". Allowed: solidcraft, solidworks.')
    engine = str(engine_raw or 'api').strip().lower()
    if engine == 'local':
        engine = 'blueprint'
    if engine not in ALLOWED_ENGINES:
        raise AgentJobError(400, 'UNSUPPORTED_ENGINE_KERNEL', f'Unsupported engine "{engine_raw}". Allowed: api, blueprint, codex.')
    combo_err = kernels._kernel_combination_error(kernel, engine)
    if combo_err:
        raise AgentJobError(400, 'UNSUPPORTED_ENGINE_KERNEL', combo_err)
    if mode == 'hosted' and kernel == config.KERNEL_SOLIDWORKS:
        raise AgentJobError(503, 'SOLIDWORKS_UNAVAILABLE', 'SolidWorks desktop COM is disabled on hosted multi-tenant gateways. Use kernel="solidcraft".')
    if mode == 'hosted' and engine == 'codex' and os.environ.get('AGENT_ALLOW_CODEX', '').strip() != '1':
        raise AgentJobError(400, 'UNSUPPORTED_ENGINE_KERNEL', 'Engine "codex" is disabled on hosted gateways. Use engine="api" or "blueprint".')
    if kernel == config.KERNEL_SOLIDWORKS:
        sw = kernels.get_solidworks_status()
        if not sw.get('available'):
            raise AgentJobError(
                503,
                'SOLIDWORKS_UNAVAILABLE',
                sanitize_message(sw.get('reason') or 'SolidWorks desktop or pywin32 is unavailable on this machine.'),
            )

    norm_exports: list[str] = []
    for fmt in (export_formats or ['step']):
        clean_fmt = str(fmt or '').strip().lower().lstrip('.')
        if not clean_fmt:
            continue
        if clean_fmt not in ALLOWED_EXPORT_FORMATS:
            raise AgentJobError(
                400,
                'UNSUPPORTED_EXPORT_FORMAT',
                f'Export format ".{clean_fmt}" is not supported by the current backend. Allowed: step, stp.',
            )
        if clean_fmt not in norm_exports:
            norm_exports.append(clean_fmt)
    if not norm_exports:
        norm_exports = ['step']
    return kernel, engine, norm_exports


def _run_blueprint_job(job_dir: Path, kernel: str, prompt: str, drawing_paths: list[Path], cancel_event: threading.Event, build_id: str) -> dict[str, Any]:
    if kernel != config.KERNEL_SOLIDCRAFT:
        raise AgentJobError(400, 'UNSUPPORTED_ENGINE_KERNEL', 'Blueprint engine supports SolidCraft only.')
    if not config.cad_synthesizer:
        raise AgentJobError(500, 'INTERNAL_ERROR', 'Blueprint synthesizer is unavailable.')

    import drawing_evidence
    drawing_evidence.write_evidence_manifest(drawing_paths, job_dir, dpi=200, render_crops=False, search_dirs=[job_dir / 'inputs'])
    feature_steps, part_title = config.cad_synthesizer.synthesize_model_for_input(
        prompt=prompt,
        drawing_name=str(drawing_paths[0]),
        drawing_names=[str(p) for p in drawing_paths],
    )
    slug = re.sub(r'[^a-zA-Z0-9_-]', '_', part_title.split('(')[0].strip().lower()).strip('_') or 'agent_model'
    sc_path = job_dir / f'{slug}.sc'
    step_path = job_dir / f'{slug}.step'
    args, _, _ = kernels.get_backend_args(kernel)
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        errors='replace',
        bufsize=1,
    )
    builds._set_build_proc(build_id, proc)
    out_q: queue.Queue[str | None] = queue.Queue()

    def _drain_stdout() -> None:
        try:
            for line in proc.stdout:
                out_q.put(line)
        except Exception:
            pass
        finally:
            out_q.put(None)

    def _drain_stderr() -> None:
        try:
            for _ in proc.stderr:
                pass
        except Exception:
            pass

    threading.Thread(target=_drain_stdout, daemon=True).start()
    threading.Thread(target=_drain_stderr, daemon=True).start()
    try:
        def _rpc(method: str, params: dict[str, Any] | None, req_id: int, timeout_s: float = 120.0) -> dict[str, Any]:
            if cancel_event.is_set():
                raise AgentJobError(400, 'CANCELLED', 'Job cancelled.')
            proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params or {}}) + '\n')
            proc.stdin.flush()
            deadline = time.monotonic() + timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AgentJobError(504, 'TIMEOUT', 'CAD engine timed out waiting for response.', retryable=True)
                if cancel_event.is_set():
                    raise AgentJobError(400, 'CANCELLED', 'Job cancelled.')
                try:
                    line = out_q.get(timeout=min(0.5, remaining))
                except queue.Empty:
                    continue
                if line is None:
                    raise AgentJobError(500, 'INTERNAL_ERROR', 'CAD engine exited before replying.')
                try:
                    msg = json.loads(line)
                    if msg.get('id') == req_id:
                        return msg
                except json.JSONDecodeError:
                    continue

        _rpc('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'cad-studio-agent', 'version': '1.0'}}, 1)
        _rpc('tools/call', {'name': 'new_design', 'arguments': {}}, 2)
        cmds = [c for _, step_cmds in feature_steps if isinstance(step_cmds, list) for c in step_cmds if isinstance(c, dict)]
        if cmds:
            _rpc('tools/call', {'name': 'batch', 'arguments': {'commands': cmds, 'verbose': False}}, 3)
        m_res = _rpc('tools/call', {'name': 'measure', 'arguments': {}}, 4)
        _rpc('tools/call', {'name': 'save', 'arguments': {'path': str(sc_path)}}, 5)
        _rpc('tools/call', {'name': 'export', 'arguments': {'path': str(step_path)}}, 6)

        measured_vol = None
        is_closed = False
        body_count = 0
        try:
            text_out = m_res['result']['content'][0]['text']
            m_data = json.loads(text_out)
            measured_vol = (m_data.get('total') or {}).get('volume_mm3')
            if measured_vol is None:
                measured_vol = m_data.get('volume_mm3')
            bodies = m_data.get('bodies') or []
            body_count = len(bodies)
            if bodies:
                is_closed = all(bool(b.get('closed')) for b in bodies if isinstance(b, dict))
        except Exception:
            pass

        validation = {
            'ok': bool(sc_path.is_file() and step_path.is_file() and body_count > 0),
            'review_required': True,
            'needs_input': False,
            'body_count': body_count,
            'closed': is_closed,
            'volume_mm3': measured_vol,
            'review_summary': 'Blueprint engine generates a single-view 2.5D silhouette; verify all dimensions and orthographic heights.',
            'checks': [],
            'findings': ['Blueprint mode does not perform multi-view orthographic reasoning.'],
            'review_items': [],
        }
        (job_dir / 'validation.json').write_text(json.dumps(validation, indent=2), encoding='utf-8')
        return {'ok': validation['ok'], 'review_required': True, 'part_name': part_title, 'volume_mm3': measured_vol, 'validation': validation}
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            builds._kill_proc_tree(proc)


def _launch_job_thread(
    job_dir: Path,
    *,
    kernel: str,
    engine: str,
    prompt: str,
    llm_override: dict[str, Any] | None = None,
    verify: bool = True,
    resume: bool = False,
    runner_fn: Callable[..., dict[str, Any]] | None = None,
) -> None:
    job_id = job_dir.name
    secret_key = str((llm_override or {}).get('api_key') or '')
    build_id = f'agent_{uuid.uuid4().hex[:10]}'
    cancel_event = builds._register_build(build_id)
    builds._set_build_job(build_id, job_id)
    with _REGISTRY_LOCK:
        _ACTIVE_CANCEL_EVENTS[job_id] = cancel_event
        _ACTIVE_BUILD_IDS[job_id] = build_id

    def _worker() -> None:
        sem = _get_kernel_semaphore(kernel)
        acquired = False
        try:
            _update_agent_meta(job_dir, status='queued', stage='waiting_for_worker', progress=5, error=None)
            sem.acquire()
            acquired = True
            if cancel_event.is_set():
                _update_agent_meta(job_dir, status='stopped', stage='cancelled', progress=0)
                return

            _update_agent_meta(job_dir, status='building', stage='modeling', progress=25)
            sessions._write_session_meta(job_dir, status='running', engine=engine, backend=kernel, prompt=prompt)
            meta = _read_agent_meta(job_dir) or {}
            drawing_paths = [job_dir / 'inputs' / i['name'] for i in (meta.get('inputs') or []) if (job_dir / 'inputs' / i['name']).is_file()]
            tracker = history.BuildHistoryTracker(
                engine=engine,
                model=str((llm_override or {}).get('model') or ''),
                kernel=kernel,
                prompt=prompt,
                resumed=resume,
            )
            tracker.set_job_dir(job_dir)

            if runner_fn is not None:
                res = runner_fn(
                    job_dir=job_dir,
                    drawing_paths=drawing_paths,
                    prompt=prompt,
                    kernel=kernel,
                    engine=engine,
                    llm_override=llm_override,
                    cancel_event=cancel_event,
                    verify=verify,
                    resume=resume,
                )
            elif engine == 'blueprint':
                res = _run_blueprint_job(job_dir, kernel, prompt, drawing_paths, cancel_event, build_id)
            elif engine == 'api':
                if not config.api_agent_bridge:
                    raise AgentJobError(500, 'INTERNAL_ERROR', 'API agent bridge is unavailable.')
                args, _, _ = kernels.get_backend_args(kernel)
                slug = job_dir.name
                sc_path = kernels.native_model_path(job_dir, slug, kernel)
                step_path = job_dir / f'{slug}.step'
                res = config.api_agent_bridge.build_with_api(
                    file_paths=drawing_paths,
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=args,
                    workspace_dir=config.WORKSPACE_DIR,
                    job_dir=job_dir,
                    on_event=tracker.observe_event,
                    api_model=str((llm_override or {}).get('model') or '') or None,
                    cancel_event=cancel_event,
                    on_process=lambda p: builds._set_build_proc(build_id, p),
                    resume_job_dir=job_dir if resume else None,
                    backend=kernel,
                    verify_phase=verify,
                    api_config_override=llm_override,
                )
            else:
                if not config.codex_acp_bridge:
                    raise AgentJobError(500, 'INTERNAL_ERROR', 'Codex ACP bridge is unavailable.')
                args, _, _ = kernels.get_backend_args(kernel)
                slug = job_dir.name
                sc_path = kernels.native_model_path(job_dir, slug, kernel)
                step_path = job_dir / f'{slug}.step'
                res = config.codex_acp_bridge.build_with_codex_acp(
                    file_paths=drawing_paths,
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=args,
                    workspace_dir=config.WORKSPACE_DIR,
                    job_dir=job_dir,
                    on_event=tracker.observe_event,
                    cancel_event=cancel_event,
                    on_process=lambda p: builds._set_build_proc(build_id, p),
                    resume_job_dir=job_dir if resume else None,
                    backend=kernel,
                    verify_phase=verify,
                )

            if cancel_event.is_set():
                final_status = 'stopped'
                err_obj = None
            elif res.get('needs_input') or res.get('review_required'):
                final_status = 'review_required'
                err_obj = None
            elif res.get('ok'):
                final_status = 'completed'
                err_obj = None
            else:
                final_status = 'failed'
                raw_err = res.get('error') or 'Build failed.'
                err_obj = {
                    'code': 'BUILD_FAILED',
                    'message': sanitize_message(raw_err, secret_key),
                    'retryable': False,
                }

            sessions._write_session_meta(
                job_dir,
                status=final_status,
                engine=engine,
                backend=kernel,
                part_name=res.get('part_name') or '',
                volume_mm3=res.get('volume_mm3'),
                features=res.get('features'),
                updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
            )
            _update_agent_meta(
                job_dir,
                status=final_status,
                stage='done' if final_status in ('completed', 'review_required') else final_status,
                progress=100 if final_status in ('completed', 'review_required') else 0,
                finished_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                error=err_obj,
            )
        except AgentJobError as exc:
            sessions._write_session_meta(job_dir, status='failed', engine=engine, backend=kernel)
            _update_agent_meta(
                job_dir,
                status='failed',
                stage='failed',
                progress=0,
                finished_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                error={'code': exc.code, 'message': sanitize_message(exc.message, secret_key), 'retryable': exc.retryable},
            )
        except Exception as exc:
            sessions._write_session_meta(job_dir, status='failed', engine=engine, backend=kernel)
            _update_agent_meta(
                job_dir,
                status='failed',
                stage='failed',
                progress=0,
                finished_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                error={'code': 'INTERNAL_ERROR', 'message': sanitize_message(exc, secret_key), 'retryable': False},
            )
        finally:
            if acquired:
                sem.release()
            builds._unregister_build(build_id)
            with _REGISTRY_LOCK:
                _ACTIVE_CANCEL_EVENTS.pop(job_id, None)
                _ACTIVE_BUILD_IDS.pop(job_id, None)

    thread = threading.Thread(target=_worker, name=f'agent-job-{job_id[-8:]}', daemon=True)
    thread.start()


def create_job(
    *,
    tenant_id: str,
    mode: str,
    uploads: list[tuple[str, bytes]],
    kernel: str = 'solidcraft',
    engine: str = 'api',
    prompt: str = '',
    export_formats: list[str] | None = None,
    verify: bool = True,
    llm_override: dict[str, Any] | None = None,
    runner_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate inputs, persist isolated job directory, and start async execution."""
    cleanup_expired_jobs()
    norm_kernel, norm_engine, norm_exports = _validate_kernel_engine(kernel, engine, export_formats or ['step'], mode)

    if norm_engine == 'api' and runner_fn is None:
        has_override_key = bool(str((llm_override or {}).get('api_key') or '').strip())
        override_base = str((llm_override or {}).get('base_url') or '').strip()
        has_custom_base = bool(override_base)
        override_host = (urllib.parse.urlparse(override_base).hostname or '').lower() if override_base else ''
        is_loopback_base = override_host in ('127.0.0.1', 'localhost', '::1')
        env_status = config.api_agent_bridge.get_api_status() if config.api_agent_bridge else {}
        if has_custom_base and not has_override_key and not (mode == 'local' and is_loopback_base):
            raise AgentJobError(400, 'LLM_KEY_MISSING', 'Provide X-LLM-API-Key when overriding X-LLM-Base-URL (server credentials are never forwarded to caller URLs).')
        if mode == 'hosted' and not has_override_key:
            raise AgentJobError(400, 'LLM_KEY_MISSING', 'Provide your LLM API key via X-LLM-API-Key header for hosted API builds.')
        if not has_override_key and not has_custom_base and not (env_status.get('available') or env_status.get('configured')):
            raise AgentJobError(400, 'LLM_KEY_MISSING', 'Configure API_KEY on the backend or pass X-LLM-API-Key header.')

    slug_base = Path(uploads[0][0]).stem if uploads else 'model'
    slug = f'{AGENT_JOB_PREFIX}' + (re.sub(r'[^a-zA-Z0-9_-]', '_', slug_base.lower()).strip('_')[:32] or 'model')
    job_dir = sessions._new_job_dir(slug)
    try:
        saved = save_validated_uploads(job_dir / 'inputs', uploads)
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise

    clean_prompt = str(prompt or '')[:8000]
    now = time.strftime('%Y-%m-%dT%H:%M:%S')
    # Never persist llm_override or API keys to disk.
    meta = {
        'job_id': job_dir.name,
        'tenant_id': str(tenant_id),
        'status': 'queued',
        'stage': 'queued',
        'progress': 0,
        'kernel': norm_kernel,
        'engine': norm_engine,
        'prompt': clean_prompt,
        'export_formats': norm_exports,
        'verify': bool(verify),
        'created_at': now,
        'updated_at': now,
        'inputs': [{'name': s['name'], 'size_bytes': s['size_bytes'], 'pages': s['pages']} for s in saved],
        'error': None,
    }
    _write_agent_meta(job_dir, meta)
    sessions._write_session_meta(job_dir, name=slug_base[:60], status='new', engine=norm_engine, backend=norm_kernel, prompt=clean_prompt)

    _launch_job_thread(
        job_dir,
        kernel=norm_kernel,
        engine=norm_engine,
        prompt=clean_prompt,
        llm_override=llm_override,
        verify=bool(verify),
        resume=False,
        runner_fn=runner_fn,
    )
    return {
        'ok': True,
        'job_id': job_dir.name,
        'status': 'queued',
        'kernel': norm_kernel,
        'engine': norm_engine,
        'poll_url': f'/api/v1/agent/jobs/{job_dir.name}',
    }


def clarify_job(
    *,
    job_id: str,
    tenant_id: str,
    response_text: str,
    table_responses: list[dict[str, Any]] | None = None,
    llm_override: dict[str, Any] | None = None,
    runner_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record clarification answers and re-queue a review_required job."""
    job_dir, meta = resolve_tenant_job(job_id, tenant_id)
    if str(meta.get('engine') or 'api') == 'api' and runner_fn is None:
        has_override_key = bool(str((llm_override or {}).get('api_key') or '').strip())
        override_base = str((llm_override or {}).get('base_url') or '').strip()
        override_host = (urllib.parse.urlparse(override_base).hostname or '').lower() if override_base else ''
        mode = 'hosted' if os.environ.get('AGENT_API_MODE', 'local').strip().lower() == 'hosted' else 'local'
        is_loopback_base = override_host in ('127.0.0.1', 'localhost', '::1')
        if override_base and not has_override_key and not (mode == 'local' and is_loopback_base):
            raise AgentJobError(400, 'LLM_KEY_MISSING', 'Provide X-LLM-API-Key when overriding X-LLM-Base-URL.')
        if mode == 'hosted' and not has_override_key:
            raise AgentJobError(400, 'LLM_KEY_MISSING', 'Provide your LLM API key via X-LLM-API-Key header for hosted API builds.')
    with _REGISTRY_LOCK:
        if job_id in _ACTIVE_BUILD_IDS:
            raise AgentJobError(409, 'JOB_BUSY', 'Job is currently running.')
    clean_resp = str(response_text or '').strip()[:8000]
    table_lines: list[str] = []
    if isinstance(table_responses, list):
        for row in table_responses[:20]:
            if not isinstance(row, dict):
                continue
            item = str(row.get('item') or '').strip()[:160]
            review = str(row.get('review') or '').strip()[:500]
            corr = str(row.get('correction') or '').strip()[:500]
            if item or review or corr:
                parts = [p for p in (item, f'review: {review}' if review else '', f'correction: {corr}' if corr else '') if p]
                table_lines.append('- ' + ' | '.join(parts))
    if not clean_resp and not table_lines:
        raise AgentJobError(400, 'INVALID_INPUT', 'Provide response_text or table_responses.')
    history.record_user_clarification({
        'job_id': job_id,
        'action': 'submitted',
        'engine': meta.get('engine') or 'api',
        'model': str((llm_override or {}).get('model') or ''),
        'title': job_id,
        'response_text': clean_resp,
        'table_responses': table_responses or [],
    })
    clar_body = '\n'.join(part for part in (clean_resp, '\n'.join(table_lines)) if part)
    merged_prompt = ((meta.get('prompt') or '') + f'\n\n[User Clarification]\n{clar_body}').strip()[:12000]
    _update_agent_meta(job_dir, prompt=merged_prompt, status='queued', stage='resuming', progress=10, error=None)
    _launch_job_thread(
        job_dir,
        kernel=str(meta.get('kernel') or config.DEFAULT_KERNEL),
        engine=str(meta.get('engine') or 'api'),
        prompt=merged_prompt,
        llm_override=llm_override,
        verify=bool(meta.get('verify', True)),
        resume=True,
        runner_fn=runner_fn,
    )
    return {'ok': True, 'job_id': job_id, 'status': 'queued', 'poll_url': f'/api/v1/agent/jobs/{job_id}'}


def approve_job(job_id: str, tenant_id: str) -> dict[str, Any]:
    """Explicitly approve a review_required job as completed."""
    job_dir, _ = resolve_tenant_job(job_id, tenant_id)
    status_code, res = sessions.approve_session(job_id)
    if status_code != 200 or not (res or {}).get('ok'):
        raise AgentJobError(status_code if status_code in (400, 404) else 500, 'APPROVE_FAILED', 'Job could not be approved.')
    updated = _update_agent_meta(job_dir, status='completed', stage='approved', progress=100, error=None)
    return format_job_response(job_dir, updated)


def cancel_job(job_id: str, tenant_id: str) -> dict[str, Any]:
    """Cancel only the specified tenant-owned job."""
    job_dir, _ = resolve_tenant_job(job_id, tenant_id)
    with _REGISTRY_LOCK:
        ev = _ACTIVE_CANCEL_EVENTS.get(job_id)
        bid = _ACTIVE_BUILD_IDS.get(job_id)
    if ev is not None:
        ev.set()
    if bid:
        builds._stop_active_build(bid)
    updated = _update_agent_meta(job_dir, status='stopped', stage='cancelled', cancel_requested=True)
    return {'ok': True, 'job_id': job_id, 'status': updated.get('status') or 'stopped'}


def delete_job(job_id: str, tenant_id: str) -> dict[str, Any]:
    """Delete a tenant-owned non-running job directory."""
    job_dir, _ = resolve_tenant_job(job_id, tenant_id)
    with _REGISTRY_LOCK:
        if job_id in _ACTIVE_BUILD_IDS:
            raise AgentJobError(409, 'JOB_BUSY', 'Cancel the job before deleting it.')
    result = sessions._delete_session(job_id)
    if not isinstance(result, dict) or not result.get('ok'):
        raise AgentJobError(400, 'DELETE_FAILED', 'Job could not be deleted.')
    return {'ok': True, 'deleted': True, 'job_id': job_id}


def cleanup_expired_jobs(ttl_seconds: int | None = None) -> int:
    """Delete only expired agent_* job folders (never touches regular UI sessions)."""
    ttl = ttl_seconds if ttl_seconds is not None else int(os.environ.get('AGENT_JOB_TTL_S', '0') or '0')
    if ttl <= 0:
        return 0
    jobs_dir = sessions._jobs_dir()
    if not jobs_dir.is_dir():
        return 0
    cutoff = time.time() - ttl
    removed = 0
    for child in jobs_dir.iterdir():
        if not child.is_dir() or child.is_symlink() or not child.name.startswith(AGENT_JOB_PREFIX):
            continue
        with _REGISTRY_LOCK:
            if child.name in _ACTIVE_BUILD_IDS:
                continue
        if _read_agent_meta(child) is None:
            continue
        try:
            if child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed
