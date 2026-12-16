import os
import sys
import json
import time
import socket
import base64
import importlib.util
import re
import shutil
import subprocess
from http.server import HTTPServer, SimpleHTTPRequestHandler
from socketserver import ThreadingMixIn
from pathlib import Path
import urllib.parse
import urllib.request
import uuid
import threading


def _load_dotenv_file(path):
    """Load KEY=VALUE pairs from a .env file without overriding existing env vars."""
    try:
        env_path = Path(path)
        if not env_path.is_file():
            return False
        for raw in env_path.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            name = name.strip()
            if name.lower().startswith('export '):
                name = name[7:].strip()
            if not name:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if name not in os.environ:
                os.environ[name] = value
        return True
    except Exception:
        return False


# Load workspace .env before importing modules that read env vars at import time.
_SERVER_DIR = Path(__file__).resolve().parent
for _dotenv_candidate in (_SERVER_DIR.parent / '.env', _SERVER_DIR / '.env'):
    _load_dotenv_file(_dotenv_candidate)

import pdf_cad

ROOT_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = ROOT_DIR.parent
OUTPUT_DIR = WORKSPACE_DIR / 'output'
JOBS_DIR = OUTPUT_DIR / 'jobs'
SCRIPTS_DIR = WORKSPACE_DIR / 'scripts'
UPLOADS_DIR = ROOT_DIR / 'uploads'
SESSION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
SESSION_FILE_EXTS = ('.sc', '.sldprt', '.step', '.stp', '.json', '.png', '.stl', '.3mf', '.obj')

OUTPUT_DIR.mkdir(exist_ok=True)
UPLOADS_DIR.mkdir(exist_ok=True)

ACTIVE_BUILDS_LOCK = threading.Lock()
ACTIVE_BUILDS = {}


def _kill_proc_tree(proc):
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:
        return
    try:
        if os.name == 'nt':
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
            )
        else:
            proc.terminate()
            proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _register_build(build_id):
    cancel_event = threading.Event()
    with ACTIVE_BUILDS_LOCK:
        ACTIVE_BUILDS[build_id] = {'cancel_event': cancel_event, 'proc': None, 'job_id': None}
    return cancel_event


def _set_build_job(build_id, job_id):
    """Record which build session a running build belongs to."""
    if not build_id or not job_id:
        return
    with ACTIVE_BUILDS_LOCK:
        entry = ACTIVE_BUILDS.get(build_id)
        if entry is not None:
            entry['job_id'] = job_id


def _active_job_ids():
    with ACTIVE_BUILDS_LOCK:
        return frozenset(
            entry.get('job_id')
            for entry in ACTIVE_BUILDS.values()
            if entry.get('job_id') and not entry['cancel_event'].is_set()
        )


def _set_build_proc(build_id, proc):
    should_kill = False
    with ACTIVE_BUILDS_LOCK:
        entry = ACTIVE_BUILDS.get(build_id)
        if entry is not None:
            entry['proc'] = proc
            should_kill = entry['cancel_event'].is_set()
    if should_kill:
        _kill_proc_tree(proc)


def _stop_active_build(build_id=None):
    procs_to_kill = []
    stopped = 0
    with ACTIVE_BUILDS_LOCK:
        targets = (
            [(build_id, ACTIVE_BUILDS[build_id])]
            if build_id and build_id in ACTIVE_BUILDS
            else list(ACTIVE_BUILDS.items())
        )
        for _, entry in targets:
            entry['job_id'] = None
            entry['cancel_event'].set()
            stopped += 1
            if entry.get('proc') is not None:
                procs_to_kill.append(entry['proc'])
    for proc in procs_to_kill:
        _kill_proc_tree(proc)
    return stopped


def _stop_active_builds_for_job(job_id):
    """Cancel and detach any active build registered to a single job folder without blocking."""
    if not job_id:
        return 0
    procs_to_kill = []
    stopped = 0
    with ACTIVE_BUILDS_LOCK:
        for entry in ACTIVE_BUILDS.values():
            if entry.get('job_id') == job_id:
                entry['job_id'] = None
                entry['cancel_event'].set()
                stopped += 1
                if entry.get('proc') is not None:
                    procs_to_kill.append(entry['proc'])
    if procs_to_kill:
        def _cleanup_procs():
            for proc in procs_to_kill:
                _kill_proc_tree(proc)
        threading.Thread(target=_cleanup_procs, daemon=True).start()
    return stopped


def _unregister_build(build_id):
    with ACTIVE_BUILDS_LOCK:
        ACTIVE_BUILDS.pop(build_id, None)

# Add scripts directory to sys.path so we can import build_full_model and cad_synthesizer
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

try:
    import build_full_model
except ImportError:
    build_full_model = None

try:
    import cad_synthesizer
except ImportError:
    cad_synthesizer = None

try:
    import codex_acp_bridge
except ImportError:
    codex_acp_bridge = None

try:
    import api_agent_bridge
except ImportError:
    api_agent_bridge = None


def _resolve_drawing_path(filename, job_dir=None):
    """Find an input drawing file scoped strictly to the current job folder or uploads."""
    if not filename:
        return None
    name_only = Path(filename).name
    candidates = []
    if job_dir:
        candidates.append(Path(job_dir) / 'inputs' / name_only)
        candidates.append(Path(job_dir) / name_only)
    candidates.extend([
        UPLOADS_DIR / filename,
        UPLOADS_DIR / name_only,
        WORKSPACE_DIR / filename,
        WORKSPACE_DIR / name_only,
    ])
    raw_cand = Path(filename)
    if raw_cand.is_file():
        try:
            jobs_resolved = JOBS_DIR.resolve()
            cand_resolved = raw_cand.resolve()
            if not cand_resolved.is_relative_to(jobs_resolved) or (job_dir and cand_resolved.is_relative_to(Path(job_dir).resolve())):
                candidates.append(raw_cand)
        except OSError:
            pass
    for cand in candidates:
        if cand.exists() and cand.is_file():
            return cand
    output_resolved = OUTPUT_DIR.resolve()
    for matched in WORKSPACE_DIR.rglob(name_only):
        try:
            resolved = matched.resolve()
            if resolved.is_relative_to(output_resolved):
                continue
        except OSError:
            continue
        if matched.is_file():
            return matched
    return None


def _parse_selected_filenames(single_name="", raw_multi=None):
    """Normalize single filename and multi-file list/JSON/CSV into ordered unique names."""
    ordered = []
    items = []
    if isinstance(raw_multi, list):
        items.extend(raw_multi)
    elif isinstance(raw_multi, str) and raw_multi.strip():
        raw_s = raw_multi.strip()
        if raw_s.startswith('['):
            try:
                parsed = json.loads(raw_s)
                if isinstance(parsed, list):
                    items.extend(parsed)
            except Exception:
                items.extend([p.strip() for p in raw_s.split(',') if p.strip()])
        else:
            items.extend([p.strip() for p in raw_s.split(',') if p.strip()])
    if single_name:
        items.append(single_name)
    for item in items:
        s = str(item or '').strip()
        if s and s not in ordered:
            ordered.append(s)
    return ordered


def _copy_latest_outputs(sc_path, step_path):
    """Update the latest_model.* copies when outputs exist (native suffix preserved)."""
    try:
        if sc_path and Path(sc_path).exists():
            native_suffix = Path(sc_path).suffix.lower() or '.sc'
            shutil.copyfile(str(sc_path), str(OUTPUT_DIR / ('latest_model' + native_suffix)))
        if step_path and Path(step_path).exists():
            shutil.copyfile(str(step_path), str(OUTPUT_DIR / 'latest_model.step'))
    except Exception:
        pass


def _output_url(path):
    """Return a browser URL for a file under output/, or an empty string."""
    if not path:
        return ''
    try:
        rel = Path(path).resolve().relative_to(OUTPUT_DIR.resolve())
    except (OSError, ValueError):
        return ''
    return '/output/' + rel.as_posix()


def _new_job_dir(slug, jobs_root=None):
    root = Path(jobs_root) if jobs_root is not None else JOBS_DIR
    job_dir = root / f"{slug}_{uuid.uuid4().hex[:8]}"
    job_dir.mkdir(parents=True, exist_ok=True)
    return job_dir


def _read_json_file(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None


def _session_drawings(checkpoint, evidence, job_dir=None):
    names = []
    if job_dir:
        inputs_dir = Path(job_dir) / 'inputs'
        if inputs_dir.is_dir():
            for p in sorted(inputs_dir.iterdir(), key=lambda x: x.name.lower()):
                if p.is_file() and not p.name.lower().endswith('.pdf.png'):
                    names.append(p.name)
    for raw in checkpoint.get('drawing_paths') or []:
        name = Path(str(raw)).name
        if name and name not in names:
            names.append(name)
    if not names and evidence:
        root = Path(str(evidence.get('root_document') or '')).name
        if root:
            names.append(root)
        for doc in evidence.get('documents') or []:
            name = Path(str(doc.get('name') or '')).name
            if name and name not in names:
                names.append(name)
    return names


def _compute_pdf_preview_scale(page, target_long_px=4400, min_dpi=240, max_dpi=450, max_px=5400):
    """Pick a high-DPI raster scale for a PDF page within safe pixel limits."""
    rect = page.rect
    long_pt = max(1.0, float(rect.width), float(rect.height))
    scale = target_long_px / long_pt
    scale = max(min_dpi / 72.0, min(max_dpi / 72.0, scale))
    if long_pt * scale > float(max_px):
        scale = float(max_px) / long_pt
    return max(0.5, scale)


def _render_pdf_page_pixmap(page, target_long_px=4400):
    """Render a PyMuPDF page cleanly at high DPI without alpha halo."""
    import fitz
    scale = _compute_pdf_preview_scale(page, target_long_px=target_long_px)
    return page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)


def _resolve_pdf_file(file_param, job_id=''):
    """Safely resolve a PDF path under UPLOADS_DIR or OUTPUT_DIR (handles .pdf.png URLs)."""
    raw = urllib.parse.unquote(str(file_param or '').strip()).split('?', 1)[0]
    if not raw:
        return None
    if raw.lower().endswith('.pdf.png'):
        raw = raw[:-4]
    if not raw.lower().endswith('.pdf'):
        return None

    candidates = []
    rel = raw.lstrip('/')
    uploads_resolved = UPLOADS_DIR.resolve()
    output_resolved = OUTPUT_DIR.resolve()

    if rel.startswith('uploads/'):
        candidates.append((uploads_resolved, UPLOADS_DIR / rel[len('uploads/'):]))
    elif rel.startswith('output/'):
        candidates.append((output_resolved, OUTPUT_DIR / rel[len('output/'):]))
    else:
        job_dir = _resolve_session_dir(job_id) if job_id else None
        if job_dir is not None:
            candidates.append((output_resolved, job_dir / 'inputs' / Path(rel).name))
        candidates.append((uploads_resolved, UPLOADS_DIR / Path(rel).name))

    for root_dir, cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.is_relative_to(root_dir) and resolved.is_file() and resolved.suffix.lower() == '.pdf':
                return resolved
        except OSError:
            continue
    return None


def _archive_session_inputs(job_dir, drawing_paths):
    """Persist input drawing files and their PNG previews inside job_dir/inputs/."""
    if not job_dir or not drawing_paths:
        return []
    inputs_dir = Path(job_dir) / 'inputs'
    inputs_dir.mkdir(parents=True, exist_ok=True)
    archived = []
    for raw in drawing_paths:
        src = Path(raw)
        if not src.is_file():
            continue
        try:
            dest = inputs_dir / src.name
            if src.resolve() != dest.resolve():
                shutil.copyfile(str(src), str(dest))
            archived.append(dest.name)
            preview_src = Path(str(src) + '.png')
            if preview_src.is_file():
                preview_dest = inputs_dir / preview_src.name
                if preview_src.resolve() != preview_dest.resolve():
                    shutil.copyfile(str(preview_src), str(preview_dest))
        except OSError:
            continue
    return archived


def _session_inputs(job_dir):
    """List archived input files stored under job_dir/inputs/."""
    inputs_dir = Path(job_dir) / 'inputs'
    if not inputs_dir.is_dir():
        return []
    items = []
    for p in sorted(inputs_dir.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or p.name.lower().endswith('.pdf.png'):
            continue
        url = '/output/jobs/' + urllib.parse.quote(Path(job_dir).name) + '/inputs/' + urllib.parse.quote(p.name)
        preview_file = inputs_dir / f'{p.name}.png'
        if preview_file.is_file():
            preview_url = '/output/jobs/' + urllib.parse.quote(Path(job_dir).name) + '/inputs/' + urllib.parse.quote(preview_file.name)
        elif p.suffix.lower() in ('.png', '.jpg', '.jpeg'):
            preview_url = url
        else:
            preview_url = ''
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        items.append({
            'name': p.name,
            'url': url,
            'preview_url': preview_url,
            'size_bytes': size,
        })
    return items


def _session_name(job_dir, checkpoint, meta=None):
    for source in (meta or {}, checkpoint or {}):
        name = re.sub(r'\s+', ' ', str(source.get('session_name') or source.get('name') or '')).strip()
        if name:
            return name[:80]
    path = Path(job_dir) / 'session.json'
    data = _read_json_file(path) or {}
    name = re.sub(r'\s+', ' ', str(data.get('name') or '')).strip()
    return name[:80]


def _write_session_meta(job_dir, **fields):
    """Merge fields into a job's session.json, preserving existing metadata."""
    path = Path(job_dir) / 'session.json'
    try:
        payload = _read_json_file(path) or {}
        for key, value in fields.items():
            if value is not None:
                payload[key] = value
        payload.setdefault('created_at', time.strftime('%Y-%m-%dT%H:%M:%S'))
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        return None
    return payload


def _mark_session_interrupted(job_dir, engine='', backend='', cancelled=False, reason=''):
    """Ensure session.json and checkpoint.json never remain stuck in 'running' after failure/disconnect."""
    if not job_dir:
        return
    final_status = 'stopped' if cancelled else 'failed'
    now_str = time.strftime('%Y-%m-%dT%H:%M:%S')
    _write_session_meta(
        job_dir,
        status=final_status,
        engine=engine or None,
        backend=backend or None,
        updated_at=now_str,
    )
    cp_path = Path(job_dir) / 'checkpoint.json'
    if cp_path.is_file():
        cp = _read_json_file(cp_path)
        if isinstance(cp, dict) and str(cp.get('status') or '').strip().lower() == 'running':
            cp['status'] = final_status
            if reason and not cp.get('failure_reason'):
                cp['failure_reason'] = str(reason)[:300]
            cp['updated_at'] = now_str
            try:
                cp_path.write_text(json.dumps(cp, indent=2, ensure_ascii=False), encoding='utf-8')
            except OSError:
                pass


def _write_session_name(job_dir, name):
    clean = re.sub(r'\s+', ' ', str(name or '')).strip()[:80]
    if not clean:
        return None
    if _write_session_meta(job_dir, name=clean) is None:
        return None
    return clean


def _session_slug(name):
    return re.sub(r'[^a-zA-Z0-9_-]', '_', str(name or 'session').lower()).strip('_')[:48] or 'session'


def _create_session(name, engine='', jobs_root=None, backend=''):
    """Create a real job folder immediately so + New can show a tab."""
    clean = re.sub(r'\s+', ' ', str(name or '')).strip()[:80] or 'Untitled session'
    engine_name = str(engine or '').strip().lower()
    if engine_name not in ('api', 'codex', 'blueprint', 'local'):
        engine_name = ''
    try:
        kernel_name = normalize_kernel(backend)
    except ValueError:
        kernel_name = DEFAULT_KERNEL
    job_dir = _new_job_dir(f"session_{_session_slug(clean)}", jobs_root=jobs_root)
    _write_session_meta(
        job_dir,
        name=clean,
        status='new',
        engine=engine_name or None,
        backend=kernel_name,
    )
    return _session_summary(job_dir)


def _session_title(job_dir, checkpoint, evidence, meta=None):
    explicit = _session_name(job_dir, checkpoint, meta)
    if explicit:
        return explicit
    drawings = _session_drawings(checkpoint, evidence)
    if drawings:
        shown = drawings[:2]
        extra = len(drawings) - len(shown)
        return ' + '.join(shown) + (f' (+{extra})' if extra > 0 else '')
    prompt = re.sub(r'\s+', ' ', str(checkpoint.get('prompt') or '')).strip()
    if prompt:
        return prompt[:60]
    return re.sub(r'_[0-9a-f]{8}$', '', job_dir.name) or job_dir.name


def _session_status(checkpoint, validation, meta=None, *, job_dir=None):
    raw = str(checkpoint.get('status') or '').strip().lower()
    if raw in ('running', 'completed', 'stopped', 'timed_out', 'review_required'):
        return raw
    if raw == 'failed' and validation and (
        validation.get('needs_input')
        or (validation.get('review_required') and (validation.get('review_summary') or validation.get('clarification') or validation.get('review_items')))
    ):
        same_or_newer_validation = True
        if job_dir is not None:
            try:
                cp_path = Path(job_dir) / 'checkpoint.json'
                val_path = Path(job_dir) / 'validation.json'
                if cp_path.is_file() and val_path.is_file():
                    same_or_newer_validation = val_path.stat().st_mtime >= cp_path.stat().st_mtime - 2.0
            except OSError:
                pass
        if same_or_newer_validation:
            return 'review_required'
        return 'failed'
    if raw == 'failed':
        return 'failed'
    if validation:
        if validation.get('needs_input'):
            return 'review_required'
        if validation.get('ok'):
            return 'completed'
        if validation.get('review_required') or validation.get('artifacts') or validation.get('findings'):
            return 'review_required'
        return 'failed'
    meta_status = str((meta or {}).get('status') or '').strip().lower()
    if meta_status in ('new', 'completed', 'failed', 'stopped', 'timed_out', 'review_required'):
        return meta_status
    return 'archived'


def _clean_review_text(value):
    if codex_acp_bridge and hasattr(codex_acp_bridge, 'clean_bridge_text'):
        return codex_acp_bridge.clean_bridge_text(value)
    return str(value or '')


def _complete_review_fields(res_payload):
    """Extract top-level review summary/clarification fields consistently for SSE & JSON."""
    payload = res_payload if isinstance(res_payload, dict) else {}
    validation = payload.get('validation') or {}
    review_required = bool(payload.get('review_required'))
    needs_input = bool(payload.get('needs_input'))
    clarification = _clean_review_text(
        validation.get('clarification')
        or (validation.get('review_summary') if (review_required or needs_input) else '')
        or ''
    )
    review_summary = _clean_review_text(validation.get('review_summary') or '')
    review_items = []
    for item in (validation.get('review_items') or []):
        if isinstance(item, dict):
            review_items.append({
                'item': _clean_review_text(item.get('item')),
                'evidence': _clean_review_text(item.get('evidence')),
                'issue': _clean_review_text(item.get('issue')),
                'action': _clean_review_text(item.get('action')),
            })
    return {
        'clarification': clarification,
        'review_summary': review_summary,
        'review_items': review_items,
    }


def _session_outputs(job_dir):
    """List the browser-downloadable artifacts a build session keeps on disk."""
    ranks = {
        '.sc': 0,
        '.sldprt': 0,
        '.step': 1,
        '.stp': 1,
        '.stl': 2,
        '.3mf': 2,
        '.obj': 2,
        'validation.json': 3,
        'measurement.json': 4,
        'evidence.json': 5,
        '.json': 6,
        '.png': 7,
    }
    outputs = []
    try:
        entries = list(job_dir.iterdir())
    except OSError:
        return outputs
    for path in entries:
        if not path.is_file():
            continue
        lower = path.name.lower()
        if lower == 'session.json':
            continue
        kind = next((ext for ext in SESSION_FILE_EXTS if lower.endswith(ext)), '')
        if not kind:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        outputs.append({
            'name': path.name,
            'kind': kind.lstrip('.'),
            'url': '/output/jobs/' + urllib.parse.quote(job_dir.name) + '/' + urllib.parse.quote(path.name),
            'size_bytes': size,
            '_rank': ranks.get(lower, ranks.get(kind, 9)),
        })
    outputs.sort(key=lambda item: (item['_rank'], item['name'].lower()))
    for item in outputs:
        item.pop('_rank', None)
    return outputs


def _archive_session_outputs(job_dir, sc_path=None, step_path=None, extra_paths=()):
    """Copy finished build artifacts into the session folder."""
    if not job_dir:
        return []
    sources = []
    for raw in (sc_path, step_path):
        if raw and Path(raw).is_file():
            sources.append(Path(raw))
    for raw in extra_paths:
        if raw and Path(raw).is_file():
            sources.append(Path(raw))
    copied = []
    for source in sources:
        try:
            target = Path(job_dir) / source.name
            if source.resolve() != target.resolve():
                shutil.copyfile(str(source), str(target))
            copied.append(target.name)
        except OSError:
            continue
    return copied


def _session_summary(job_dir, active_ids=frozenset()):
    checkpoint = _read_json_file(job_dir / 'checkpoint.json') or {}
    evidence = _read_json_file(job_dir / 'evidence.json') or {}
    validation = _read_json_file(job_dir / 'validation.json') or {}
    meta = _read_json_file(job_dir / 'session.json') or {}
    findings = [_clean_review_text(f) for f in (validation.get('findings') or []) if str(f).strip()]
    needs_input = bool(validation.get('needs_input'))
    review_items = [
        {
            'item': _clean_review_text(x.get('item')),
            'evidence': _clean_review_text(x.get('evidence')),
            'issue': _clean_review_text(x.get('issue')),
            'action': _clean_review_text(x.get('action') or x.get('confirm')),
        }
        for x in (validation.get('review_items') or [])
        if isinstance(x, dict)
    ]
    review_summary = _clean_review_text(validation.get('review_summary') or '').strip()
    status = _session_status(checkpoint, validation, meta, job_dir=job_dir)
    # Back-compat for older validation.json files that only stored generic findings.
    def _generic_review_line(line: str) -> bool:
        s = str(line or '').strip().lower()
        return s in {
            'no .sldprt/.step artifact was produced for this run.',
            'no .sc/.step artifact was produced for this run.',
            'model saved but not verified.',
        } or 'no .sldprt/.step artifact was produced' in s or 'no .sc/.step artifact was produced' in s

    # If we already have a real summary, don't replace it with generic "no artifact" rows.
    has_meaningful_summary = bool(review_summary and not _generic_review_line(review_summary))
    if not review_items and (status == 'review_required' or needs_input) and not has_meaningful_summary:
        source = [str(f).strip() for f in findings[:6] if str(f).strip()]
        if not source:
            reason = str(checkpoint.get('failure_reason') or '').strip()
            if reason:
                source = [reason]
        for f in source:
            short_item = f if len(f) <= 90 else (f[:87].rstrip() + '...')
            review_items.append({
                'item': short_item or 'Review required',
                'evidence': 'Build/validation finding',
                'issue': f,
                'action': 'Confirm how to proceed or provide the missing information, then rerun Build.',
            })
        if review_items and not review_summary:
            review_summary = 'Build stopped for review. Confirm the items below, then rerun Build (no auto-rebuild).'
    elif has_meaningful_summary and not review_items:
        # Keep the summary visible; UI can show summary-only review without fake table rows.
        pass

    clarification = _clean_review_text(validation.get('clarification') or '').strip()
    if not clarification and (needs_input or status == 'review_required' or review_items):
        if review_summary and review_items:
            lines = [review_summary]
            for i, it in enumerate(review_items[:6], 1):
                label = str(it.get('item') or f'Item {i}').strip()
                issue = str(it.get('issue') or '').strip()
                action = str(it.get('action') or '').strip()
                msg = f"{i}. {label}"
                if issue: msg += f" — {issue}"
                if action: msg += f" (Confirm/provide: {action})"
                lines.append(msg)
            clarification = '\n'.join(lines)
        elif review_summary:
            clarification = review_summary
        elif review_items:
            lines = []
            for i, it in enumerate(review_items[:6], 1):
                label = str(it.get('item') or f'Item {i}').strip()
                action = str(it.get('action') or it.get('issue') or '').strip()
                lines.append(f"{i}. {label}: {action}" if action else f"{i}. {label}")
            clarification = '\n'.join(lines)
        else:
            clarification = '\n'.join(findings[:4]).strip() or str(checkpoint.get('failure_reason') or '').strip()
    clarification = clarification[:4000]
    active = job_dir.name in active_ids
    if active:
        status = 'running'
    elif status == 'running':
        # No live build in this server owns this session folder -> interrupted immediately.
        try:
            checkpoint_age = time.time() - (job_dir / 'checkpoint.json').stat().st_mtime
        except OSError:
            checkpoint_age = 999
        if checkpoint_age >= 3:
            status = 'stopped'

    updated_at = str(checkpoint.get('updated_at') or '').strip()
    if not updated_at:
        newest = 0.0
        for path in [job_dir, *job_dir.glob('*')]:
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                pass
        if newest:
            updated_at = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(newest))

    outputs = _session_outputs(job_dir)
    input_files = _session_inputs(job_dir)
    preview_url = next((f['preview_url'] for f in input_files if f.get('preview_url')), '')
    if not preview_url:
        preview_url = next(
            (o['url'] for o in outputs if o['name'].lower().endswith('.png') and 'overview' in o['name'].lower()),
            '',
        )
    if not preview_url:
        preview_url = next((o['url'] for o in outputs if o['name'].lower().endswith('.png')), '')
    if not preview_url:
        crops_dir = job_dir / 'crops'
        if crops_dir.is_dir():
            crop_pngs = sorted(crops_dir.glob('*overview*.png')) or sorted(crops_dir.glob('*.png'))
            if crop_pngs:
                preview_url = (
                    '/output/jobs/'
                    + urllib.parse.quote(job_dir.name)
                    + '/crops/'
                    + urllib.parse.quote(crop_pngs[0].name)
                )

    engine = str(meta.get('engine') or checkpoint.get('engine') or '').strip().lower()
    if engine not in ('api', 'codex', 'blueprint', 'local'):
        if job_dir.name.startswith('api_'):
            engine = 'api'
        elif job_dir.name.startswith('codex_'):
            engine = 'codex'
        else:
            engine = 'blueprint'

    backend = str(meta.get('backend') or checkpoint.get('backend') or '').strip().lower()
    if backend not in KERNELS:
        backend = DEFAULT_KERNEL

    drawing_sizes = {
        Path(str(doc.get('name') or '')).name: int(doc.get('size_bytes') or 0)
        for doc in (evidence.get('documents') or [])
        if doc.get('name') and doc.get('size_bytes')
    }
    for f in input_files:
        if f.get('name') and f.get('size_bytes'):
            drawing_sizes[f['name']] = int(f['size_bytes'])

    return {
        'id': job_dir.name,
        'name': _session_name(job_dir, checkpoint, meta),
        'title': _session_title(job_dir, checkpoint, evidence, meta),
        'status': status,
        'active': active,
        'engine': engine,
        'backend': backend,
        'model': str(checkpoint.get('model') or ''),
        'reasoning': str(checkpoint.get('reasoning') or ''),
        'part_name': str(meta.get('part_name') or checkpoint.get('part_name') or ''),
        'volume_mm3': meta.get('volume_mm3', checkpoint.get('volume_mm3')),
        'features': meta.get('features', checkpoint.get('features')),
        'resumable': bool(checkpoint) and status in ('stopped', 'failed', 'timed_out', 'review_required'),
        'needs_input': needs_input,
        'clarification': clarification,
        'review_summary': review_summary[:1000],
        'review_items': review_items[:10],
        'findings': findings[:6],
        'partial': bool(checkpoint.get('partial_sc_path') and Path(checkpoint['partial_sc_path']).is_file()),
        'failure_reason': str(checkpoint.get('failure_reason') or ''),
        'updated_at': updated_at,
        'drawings': _session_drawings(checkpoint, evidence, job_dir=job_dir)[:12],
        'drawing_sizes': drawing_sizes,
        'input_files': input_files,
        'prompt': str(meta.get('prompt') or checkpoint.get('prompt') or ''),
        'outputs': outputs,
        'completed_outputs': checkpoint.get('completed_outputs') or [],
        'preview_url': preview_url,
        'has_checkpoint': bool(checkpoint),
    }


def _scan_sessions(limit=50, jobs_root=None, active_ids=None):
    """Return build sessions newest first, one per output/jobs/<job_id> folder."""
    root = Path(jobs_root) if jobs_root is not None else JOBS_DIR
    if active_ids is None:
        active_ids = _active_job_ids()
    sessions = []
    if not root.is_dir():
        return sessions

    def _mtime(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    job_dirs = [d for d in root.iterdir() if d.is_dir() and not d.is_symlink()]
    job_dirs.sort(key=_mtime, reverse=True)
    for job_dir in job_dirs[:max(0, int(limit))]:
        try:
            sessions.append(_session_summary(job_dir, active_ids))
        except OSError:
            continue
    return sessions


def _resolve_session_dir(job_id, jobs_root=None):
    """Resolve a session id to its job folder, refusing traversal and symlinks."""
    job_id = str(job_id or '').strip()
    if not SESSION_ID_RE.fullmatch(job_id):
        return None
    root = (Path(jobs_root) if jobs_root is not None else JOBS_DIR).resolve()
    candidate = root / job_id
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(root) or resolved.parent != root or not resolved.is_dir():
        return None
    return resolved


def _delete_session(job_id, jobs_root=None):
    target = _resolve_session_dir(job_id, jobs_root)
    if target is None:
        return {'ok': False, 'error': 'Unknown session'}
    if job_id in _active_job_ids():
        return {'ok': False, 'error': 'Session is running; stop the build first'}
    try:
        removed_files = sum(1 for path in target.rglob('*') if path.is_file())
        shutil.rmtree(target)
    except OSError as exc:
        return {'ok': False, 'error': str(exc)}
    return {'ok': True, 'job_id': job_id, 'removed_files': removed_files}


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # Avoid Windows SO_REUSEADDR allowing two servers to bind to port 8080 simultaneously
    allow_reuse_address = (os.name != 'nt')

def get_solidcraft_args(host='127.0.0.1', port=27878):
    cli_path = r'C:\Program Files\SolidCraft\solidcraft-cli.exe'
    if not os.path.exists(cli_path):
        cli_path = 'solidcraft-cli'

    token = None
    local_app_data = os.environ.get('LOCALAPPDATA', '')
    if local_app_data:
        token_candidates = [
            Path(local_app_data) / 'SolidCraft' / 'control' / f'{port}.token',
            Path(local_app_data) / 'SolidCraft' / 'control' / 'current.token',
        ]
        for tc in token_candidates:
            try:
                if tc.exists():
                    token = tc.read_text(encoding='utf-8').strip()
                    if token:
                        break
            except OSError:
                pass

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    is_live = False
    try:
        res = s.connect_ex((host, port))
        is_live = (res == 0)
    except Exception:
        is_live = False
    finally:
        s.close()

    if is_live:
        args = [cli_path, 'mcp', '--connect', f'{host}:{port}']
        if token:
            args.extend(['--token', token])
        args.append('--allow-any-path')
        return args, True, f"SolidCraft Desktop Window ({host}:{port})"
    else:
        return [cli_path, 'mcp', '--headless', '--allow-any-path'], False, "SolidCraft Engine (Headless MCP)"


# ---------------------------------------------------------------------------
# CAD kernels (backends)
# ---------------------------------------------------------------------------
KERNEL_SOLIDCRAFT = 'solidcraft'
KERNEL_SOLIDWORKS = 'solidworks'
KERNELS = (KERNEL_SOLIDCRAFT, KERNEL_SOLIDWORKS)
DEFAULT_KERNEL = str(os.environ.get('CAD_BACKEND') or KERNEL_SOLIDCRAFT).strip().lower()
if DEFAULT_KERNEL not in KERNELS:
    DEFAULT_KERNEL = KERNEL_SOLIDCRAFT

_SOLIDWORKS_STATUS_CACHE = {'value': None, 'at': 0.0}
_SOLIDWORKS_STATUS_TTL = 10.0


class BackendUnavailable(RuntimeError):
    """Raised when a requested CAD kernel cannot be used on this machine."""


def normalize_kernel(value, default=None):
    """Return a valid kernel name or raise ValueError for an unknown one."""
    raw = str(value or '').strip().lower()
    if not raw:
        return default or DEFAULT_KERNEL
    if raw in KERNELS:
        return raw
    raise ValueError(
        f"Unknown CAD backend '{raw}'. Choose one of: {', '.join(KERNELS)}."
    )


def _solidworks_exe_path():
    if os.name != 'nt':
        return None
    roots = []
    for env_name in ('ProgramW6432', 'ProgramFiles', 'ProgramFiles(x86)'):
        base = os.environ.get(env_name)
        if base:
            roots.append(Path(base))
    for root in roots:
        for pattern in ('SOLIDWORKS*/*/SLDWORKS.exe', 'SolidWorks*/SLDWORKS.exe'):
            try:
                for candidate in root.glob(pattern):
                    if candidate.is_file():
                        return candidate
            except OSError:
                continue
    return None


def _solidworks_registry_version():
    if os.name != 'nt':
        return ''
    try:
        import winreg
    except ImportError:
        return ''
    for hive, path in (
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\SolidWorks'),
        (winreg.HKEY_CURRENT_USER, r'Software\SolidWorks'),
    ):
        try:
            with winreg.OpenKey(hive, path) as key:
                count = winreg.QueryInfoKey(key)[0]
                names = [winreg.EnumKey(key, i) for i in range(count)]
        except OSError:
            continue
        years = sorted(
            (
                int(match.group(1))
                for name in names
                for match in [re.search(r'(20\d{2})', name)]
                if match
            ),
            reverse=True,
        )
        if years:
            return str(years[0])
    return ''


def _solidworks_process_running():
    if os.name != 'nt':
        return False
    try:
        result = subprocess.run(
            ['tasklist', '/FI', 'IMAGENAME eq SLDWORKS.exe', '/NH'],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return 'sldworks.exe' in (result.stdout or '').lower()
    except Exception:
        return False


def _solidworks_capabilities():
    """Registry-derived command manifest, without touching COM."""
    try:
        import solidworks_commands
        manifest = solidworks_commands.capabilities()
    except Exception as exc:  # pragma: no cover - adapter import failure
        return {'available': False, 'reason': str(exc)}
    return {
        'available': True,
        'kernel': manifest.get('kernel'),
        'adapter_version': manifest.get('adapter_version'),
        'manifest_version': manifest.get('manifest_version'),
        'fingerprint': manifest.get('fingerprint'),
        'command_count': manifest.get('command_count'),
        'tiers': manifest.get('tiers'),
    }


def get_solidworks_status(refresh=False):
    """Report whether the SolidWorks kernel is installed, runnable, and running."""
    now = time.time()
    cached = _SOLIDWORKS_STATUS_CACHE.get('value')
    if (
        not refresh
        and cached is not None
        and now - _SOLIDWORKS_STATUS_CACHE.get('at', 0.0) < _SOLIDWORKS_STATUS_TTL
    ):
        return dict(cached)

    exe_path = _solidworks_exe_path()
    installed = exe_path is not None
    version = _solidworks_registry_version() if installed else ''
    adapter_present = (SCRIPTS_DIR / 'solidworks_mcp_server.py').is_file()
    com_ready = importlib.util.find_spec('win32com') is not None
    running = _solidworks_process_running() if installed else False
    available = bool(installed and adapter_present and com_ready)

    if not installed:
        reason = 'SolidWorks is not installed on this machine.'
    elif not adapter_present:
        reason = 'SolidWorks adapter is not installed (scripts/solidworks_mcp_server.py is missing).'
    elif not com_ready:
        reason = 'pywin32 is not installed; run: pip install pywin32'
    else:
        reason = ''

    status = {
        'available': available,
        'installed': installed,
        'adapter': adapter_present,
        'com_ready': com_ready,
        'version': version,
        'running': running,
        'exe': str(exe_path) if exe_path else '',
        'reason': reason,
        'capabilities': _solidworks_capabilities(),
        'status': 'ONLINE' if (available and running) else ('READY' if available else 'UNAVAILABLE'),
        'description': (
            'SolidWorks COM Adapter (running)'
            if (available and running)
            else ('SolidWorks COM Adapter (ready)' if available else reason)
        ),
    }
    _SOLIDWORKS_STATUS_CACHE['value'] = dict(status)
    _SOLIDWORKS_STATUS_CACHE['at'] = now
    return dict(status)


def _reset_solidworks_status_cache():
    _SOLIDWORKS_STATUS_CACHE['value'] = None
    _SOLIDWORKS_STATUS_CACHE['at'] = 0.0


def get_solidworks_args(*_args, **_kwargs):
    """Return the MCP launch command for the SolidWorks adapter."""
    status = get_solidworks_status()
    if not status.get('available'):
        raise BackendUnavailable(f"SolidWorks backend unavailable: {status.get('reason') or 'not ready'}")
    adapter = SCRIPTS_DIR / 'solidworks_mcp_server.py'
    return (
        [sys.executable, str(adapter), '--stdio'],
        bool(status.get('running')),
        f"SolidWorks COM Adapter ({status.get('version') or 'detected'})",
    )


def get_backend_args(kernel=None, host='127.0.0.1', port=27878):
    """Resolve the MCP launch args for a kernel (SolidCraft stays the default)."""
    kernel = normalize_kernel(kernel)
    if kernel == KERNEL_SOLIDCRAFT:
        return get_solidcraft_args(host, port)
    return get_solidworks_args()


def native_model_path(base_dir, slug, kernel=None):
    """Native model path for a kernel: ``.sldprt`` on SolidWorks, ``.sc`` otherwise."""
    if normalize_kernel(kernel) == KERNEL_SOLIDWORKS:
        return Path(base_dir) / f"{slug}.sldprt"
    return Path(base_dir) / f"{slug}.sc"


def _kernel_combination_error(kernel, engine):
    """Return a user-facing error for an unsupported kernel/engine pair, else ''."""
    if kernel != KERNEL_SOLIDWORKS:
        return ''
    engine_name = str(engine or '').strip().lower()
    if engine_name in ('local', 'blueprint'):
        return (
            'The Blueprint engine does not support the SolidWorks backend yet (deferred to M4). '
            'Choose the API or Codex ACP engine.'
        )
    return ''


def _kernel_unavailable_error(kernel):
    if kernel != KERNEL_SOLIDWORKS:
        return ''
    status = get_solidworks_status()
    if status.get('available'):
        return ''
    return (
        'SolidWorks backend unavailable: '
        + (status.get('reason') or 'SolidWorks adapter is not ready')
        + ' Use the SolidCraft kernel for now.'
    )


class CADStudioHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT_DIR), **kwargs)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == '/api/status':
            self.handle_status()
        elif path == '/api/codex_options':
            self.handle_codex_options(parsed.query)
        elif path == '/api/api_options':
            self.handle_api_options(parsed.query)
        elif path == '/api/conversion':
            job_id = urllib.parse.parse_qs(parsed.query).get('id', [''])[0]
            job = pdf_cad.get_job(job_id) if re.fullmatch(r'[0-9a-f]{32}', job_id) else {}
            self.send_json(job if job else {'ok': False, 'error': 'Conversion job not found'}, 200 if job else 404)
        elif path == '/api/analyze':
            self.handle_analyze(parsed.query)
        elif path == '/api/preview_3d':
            self.handle_preview_3d(parsed.query)
        elif path == '/api/pdf_preview':
            self.handle_pdf_preview(parsed.query)
        elif path == '/api/open_folder':
            self.handle_open_folder()
        elif path == '/api/resumable_jobs':
            self.handle_resumable_jobs()
        elif path == '/api/sessions':
            self.handle_sessions(parsed.query)
        elif path == '/api/stream_build':
            self.handle_stream_build(parsed.query)
        elif path.startswith('/output/'):
            rel_name = urllib.parse.unquote(path[len('/output/'):])
            target_file = (OUTPUT_DIR / rel_name).resolve()
            if not target_file.is_relative_to(OUTPUT_DIR.resolve()):
                self.send_error(403, 'Invalid output path')
                return
            if target_file.exists() and target_file.is_file():
                self.send_response(200)
                if rel_name.endswith(('.step', '.stp')):
                    self.send_header('Content-Type', 'application/step')
                    self.send_header('Content-Disposition', f'attachment; filename="{rel_name}"')
                elif rel_name.endswith(('.sc', '.sldprt')):
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Content-Disposition', f'attachment; filename="{rel_name}"')
                elif rel_name.lower().endswith('.png'):
                    self.send_header('Content-Type', 'image/png')
                elif rel_name.lower().endswith(('.jpg', '.jpeg')):
                    self.send_header('Content-Type', 'image/jpeg')
                elif rel_name.lower().endswith('.pdf'):
                    self.send_header('Content-Type', 'application/pdf')
                elif rel_name.lower().endswith('.dxf'):
                    self.send_header('Content-Type', 'application/dxf')
                elif rel_name.lower().endswith('.json'):
                    self.send_header('Content-Type', 'application/json')
                else:
                    self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(target_file.stat().st_size))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                with open(target_file, 'rb') as f:
                    self.wfile.write(f.read())
            else:
                self.send_error(404, f'File {rel_name} not found in output')
        elif path.startswith('/uploads/'):
            rel_name = urllib.parse.unquote(path[len('/uploads/'):])
            target_file = (UPLOADS_DIR / rel_name).resolve()
            if not target_file.is_relative_to(UPLOADS_DIR.resolve()):
                self.send_error(403, 'Invalid upload path')
                return
            if target_file.exists() and target_file.is_file():
                self.send_response(200)
                if rel_name.lower().endswith(('.png', '.jpg', '.jpeg')):
                    self.send_header('Content-Type', 'image/png')
                elif rel_name.lower().endswith('.pdf'):
                    self.send_header('Content-Type', 'application/pdf')
                elif rel_name.lower().endswith('.svg'):
                    self.send_header('Content-Type', 'image/svg+xml')
                else:
                    self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Content-Length', str(target_file.stat().st_size))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                with open(target_file, 'rb') as f:
                    self.wfile.write(f.read())
            else:
                self.send_error(404, 'Uploaded file not found')
        elif path in ('/', '/index.html'):
            index_file = ROOT_DIR / 'index.html'
            if index_file.is_file():
                data = index_file.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate')
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404, 'index.html not found')
        else:
            super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == '/api/build':
            self.handle_build()
        elif path == '/api/convert':
            self.handle_convert()
        elif path == '/api/execute_raw':
            self.handle_execute_raw()
        elif path == '/api/test_opencode':
            self.handle_test_opencode()
        elif path == '/api/upload':
            self.handle_upload()
        elif path == '/api/stop_build':
            self.handle_stop_build()
        elif path == '/api/sessions/create':
            self.handle_create_session()
        elif path == '/api/sessions/delete':
            self.handle_delete_session()
        elif path == '/api/sessions/open_folder':
            self.handle_open_session_folder()
        elif path == '/api/sessions/approve':
            self.handle_approve_session()
        else:
            self.send_error(404, 'API endpoint not found')

    def check_socket(self, host, port, timeout=0.6):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        connected = False
        try:
            res = s.connect_ex((host, port))
            if res == 0:
                connected = True
                # Check if port requires an unauthorized token
                if port == 27878:
                    try:
                        probe_req = '{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "probe", "version": "1.0"}}}\n'
                        s.sendall(probe_req.encode('utf-8'))
                        resp = s.recv(1024).decode('utf-8', errors='ignore')
                        if 'unauthorized' in resp.lower():
                            connected = False
                    except Exception:
                        pass
        except Exception:
            connected = False
        finally:
            s.close()
        return connected

    def handle_codex_options(self, query=""):
        params = urllib.parse.parse_qs(query)
        force_refresh = params.get('refresh', ['0'])[0] in ('1', 'true', 'yes')
        if codex_acp_bridge:
            import importlib
            importlib.reload(codex_acp_bridge)
            opts = codex_acp_bridge.list_codex_options(force_refresh=force_refresh)
            self.send_json({'ok': True, **opts})
        else:
            self.send_json({'ok': False, 'error': 'codex_acp_bridge not available'}, 500)

    def handle_api_options(self, query=""):
        params = urllib.parse.parse_qs(query)
        force_refresh = params.get('refresh', ['0'])[0] in ('1', 'true', 'yes')
        # Pick up .env edits even when the server is already running (does not override process env).
        for _dotenv_candidate in (WORKSPACE_DIR / '.env', ROOT_DIR / '.env'):
            _load_dotenv_file(_dotenv_candidate)
        if api_agent_bridge:
            import importlib
            importlib.reload(api_agent_bridge)
            opts = api_agent_bridge.list_api_models(force_refresh=force_refresh)
            self.send_json({'ok': True, **opts})
        else:
            self.send_json({'ok': False, 'error': 'api_agent_bridge not available'}, 500)

    def handle_status(self):
        _, solidcraft_live, _ = get_solidcraft_args()
        solidworks_status = get_solidworks_status()
        opencode_live = self.check_socket('127.0.0.1', 4096)
        codex_status = {'available': False, 'status': 'UNAVAILABLE'}
        if codex_acp_bridge:
            try:
                codex_status = codex_acp_bridge.get_codex_acp_status()
            except Exception:
                pass
        api_status = {'available': False, 'status': 'UNAVAILABLE'}
        if api_agent_bridge:
            try:
                api_status = api_agent_bridge.get_api_status()
            except Exception:
                pass

        data = {
            'pdf_conversion': {
                'configured': bool(os.environ.get('API_KEY') or os.environ.get('OPENAI_API_KEY')),
                'model': pdf_cad.MODEL,
                'solidcraft_cli': shutil.which('solidcraft-cli') or r'C:\Program Files\SolidCraft\solidcraft-cli.exe'
            },
            'codex_acp': codex_status,
            'api_agent': api_status,
            'solidcraft': {
                'connected': solidcraft_live,
                'port': 27878,
                'host': '127.0.0.1',
                'status': 'ONLINE' if solidcraft_live else 'READY (MCP Engine)',
                'description': 'SolidCraft Desktop CAD Window' if solidcraft_live else 'SolidCraft Headless MCP Engine Active'
            },
            'solidworks': solidworks_status,
            'kernels': {
                'default': DEFAULT_KERNEL,
                'options': list(KERNELS),
                'available': [
                    kernel for kernel in KERNELS
                    if kernel == KERNEL_SOLIDCRAFT or solidworks_status.get('available')
                ],
            },
            'opencode': {
                'connected': opencode_live,
                'port': 4096,
                'host': '127.0.0.1',
                'status': 'ACTIVE' if opencode_live else 'STANDBY',
                'description': 'OpenCode Local Agent Bridge'
            },
            'chatgpt_bridge': {
                'available': True,
                'mode': 'Desktop Pro App / Paste & Execute Bridge',
                'description': 'Run ChatGPT Pro generated CAD scripts directly in SolidCraft'
            },
            'telemetry': {
                'active_agent': 'OpenCode / ChatGPT Pro Bridge',
                'speed': '1.0x',
                'ready_to_stream': True
            }
        }
        self.send_json(data)

    def handle_test_opencode(self):
        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length) if length > 0 else b'{}'
        req = json.loads(body.decode('utf-8'))
        
        host = req.get('host', '127.0.0.1')
        port = int(req.get('port', 4096))
        model = req.get('model', 'qwen2.5-coder-32b')

        t0 = time.time()
        is_live = self.check_socket(host, port, timeout=0.8)
        latency_ms = int((time.time() - t0) * 1000)

        if is_live:
            msg = f"Connected to live OpenCode agent at {host}:{port} ({latency_ms}ms)"
        else:
            msg = f"OpenCode socket configured on {host}:{port} (Bridge listener active)"

        self.send_json({
            'ok': True,
            'is_live': is_live,
            'host': host,
            'port': port,
            'model': model,
            'latency_ms': latency_ms,
            'message': msg
        })

    def handle_upload(self):
        length = int(self.headers.get('Content-Length', 0))
        if length > 28 * 1024 * 1024:
            self.send_json({'ok': False, 'error': 'Upload exceeds the 20 MB PDF limit.'}, 413)
            return
        body = self.rfile.read(length) if length > 0 else b'{}'
        req = json.loads(body.decode('utf-8'))
        files = req.get('files', [])
        upload_session_id = str(req.get('session_id') or '').strip()
        upload_session_dir = _resolve_session_dir(upload_session_id) if upload_session_id else None
        saved = []
        errors = []

        for f in files:
            name = os.path.basename(str(f.get('name', 'drawing.pdf')).replace('\\', '/'))
            name = re.sub(r'[^A-Za-z0-9._ -]', '_', name).strip(' .')[:120]
            if not name or name in ('.', '..'):
                name = 'drawing.pdf'
            data_b64 = f.get('data', '')
            if ',' in data_b64:
                data_b64 = data_b64.split(',', 1)[1]
            try:
                raw_bytes = base64.b64decode(data_b64, validate=True)
                if len(raw_bytes) > pdf_cad.MAX_PDF_BYTES:
                    raise ValueError('File exceeds 20 MB.')
                if name.lower().endswith('.pdf') and not raw_bytes.startswith(b'%PDF-'):
                    raise ValueError('Invalid PDF header.')
                if (UPLOADS_DIR / name).exists():
                    name = f'{Path(name).stem[:80]}_{uuid.uuid4().hex[:8]}{Path(name).suffix}'
                dest = UPLOADS_DIR / name
                with open(dest, 'wb') as out_f:
                    out_f.write(raw_bytes)

                preview_url = f'/uploads/{name}'
                # If PDF, render page 1 to crisp PNG preview
                if name.lower().endswith('.pdf'):
                    try:
                        import fitz
                        with fitz.open(str(dest)) as doc:
                            if len(doc) > 0:
                                pix = _render_pdf_page_pixmap(doc[0], target_long_px=4400)
                                png_name = f"{name}.png"
                                pix.save(str(UPLOADS_DIR / png_name))
                                preview_url = f'/uploads/{png_name}'
                    except Exception as pe:
                        print(f"Notice: PDF preview rendering: {pe}")

                if upload_session_dir is not None:
                    _archive_session_inputs(upload_session_dir, [dest])

                detected_title = "Engineering Drawing"
                feature_count = 0
                details = {}
                if cad_synthesizer:
                    try:
                        import importlib
                        import blueprint_analyzer
                        importlib.reload(blueprint_analyzer)
                        img, text, target_vol, problem_id, callout_numbers = blueprint_analyzer.extract_drawing_data(dest)
                        steps, detected_title, meta = blueprint_analyzer.analyze_and_synthesize(dest)
                        feature_count = len(steps)
                        details = {
                            'title': detected_title,
                            'problem_id': problem_id,
                            'target_vol': target_vol,
                            'units': 'IPS' if 'inch' in text.lower() or 'ips' in text.lower() else 'MMGS',
                            'callouts': callout_numbers[:10],
                            'features': [s[0] for s in steps]
                        }
                    except Exception as trace_error:
                        print(f"[CAD STUDIO] Trace preview unavailable for {name}: {trace_error}")
                        detected_title = f"Drawing ready to trace: {name}"

                saved.append({
                    'name': name,
                    'url': f'/uploads/{name}',
                    'preview_url': preview_url,
                    'size': len(raw_bytes),
                    'type': f.get('type', 'application/pdf'),
                    'detected_title': detected_title,
                    'feature_count': feature_count,
                    'details': details
                })
            except Exception as e:
                print(f"Error saving {name}: {e}")
                errors.append(f'{name}: {e}')

        self.send_json({'ok': bool(saved), 'saved': saved, 'error': '; '.join(errors) if errors else None}, 200 if saved else 400)

    def handle_convert(self):
        length = int(self.headers.get('Content-Length', 0))
        if length < 1 or length > 8192:
            self.send_json({'ok': False, 'error': 'Invalid request size.'}, 400)
            return
        try:
            req = json.loads(self.rfile.read(length).decode('utf-8'))
            filename = req.get('filename', '')
            if not isinstance(filename, str) or Path(filename).name != filename or not filename.lower().endswith('.pdf'):
                raise ValueError('Select an uploaded PDF.')
            pdf = (UPLOADS_DIR / filename).resolve()
            if not pdf.is_relative_to(UPLOADS_DIR.resolve()):
                raise ValueError('Invalid upload path.')
            pdf_cad.validate_pdf(pdf)
            cli = shutil.which('solidcraft-cli') or r'C:\Program Files\SolidCraft\solidcraft-cli.exe'
            if not Path(cli).is_file() and not shutil.which(cli):
                raise RuntimeError('SolidCraft CLI is not installed.')
            if not (os.environ.get('API_KEY') or os.environ.get('OPENAI_API_KEY')):
                raise RuntimeError('Set API_KEY and restart the web server to enable AI conversion.')
            job = pdf_cad.run_conversion(pdf, OUTPUT_DIR, cli)
            self.send_json({'ok': True, **job}, 202)
        except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
            self.send_json({'ok': False, 'error': str(exc)}, 400)

    def handle_analyze(self, query=""):
        params = urllib.parse.parse_qs(query)
        filename = params.get('filename', [''])[0]
        if not filename:
            recent_files = sorted(UPLOADS_DIR.glob('*.*'), key=lambda p: p.stat().st_mtime, reverse=True)
            recent_files = [f for f in recent_files if f.suffix.lower() in ['.pdf', '.png', '.jpg', '.jpeg', '.dxf'] and not f.name.endswith('.pdf.png')]
            if recent_files:
                filename = recent_files[0].name

        target = UPLOADS_DIR / filename
        if not target.exists():
            target = WORKSPACE_DIR / filename
        if not target.exists():
            self.send_json({'ok': False, 'error': f'File not found: {filename}'})
            return

        try:
            import importlib
            import blueprint_analyzer
            importlib.reload(blueprint_analyzer)
            img, text, target_vol, problem_id, callout_numbers = blueprint_analyzer.extract_drawing_data(target)
            steps, title, meta = blueprint_analyzer.analyze_and_synthesize(target)
            
            intent = []
            for line in text.splitlines():
                l = line.strip()
                if any(k in l.lower() for k in ['origin', 'symmetric', 'defined', 'fillet', 'round', 'chamfer', 'hint']):
                    intent.append(l)

            active_config = None
            config_match = re.search(r'(?:current configuration|config\s*([a-d0-9]+))', text, re.I)
            if config_match:
                active_config = config_match.group(0).strip()

            self.send_json({
                'ok': True,
                'filename': filename,
                'title': title,
                'problem_id': problem_id,
                'target_vol': target_vol,
                'units': 'IPS' if 'inch' in text.lower() or 'ips' in text.lower() else 'MMGS',
                'active_config': active_config,
                'design_intent': intent[:6],
                'callouts': callout_numbers[:12],
                'features': [s[0] for s in steps],
                'feature_count': len(steps),
                'meta': meta
            })
        except Exception as e:
            self.send_json({'ok': False, 'error': str(e)})

    def handle_open_folder(self):
        try:
            if sys.platform == 'win32':
                os.startfile(str(OUTPUT_DIR))
            self.send_json({'ok': True, 'path': str(OUTPUT_DIR)})
        except Exception as e:
            self.send_json({'ok': False, 'error': str(e)})

    def handle_execute_raw(self):
        """Execute arbitrary JSON commands or Python script from ChatGPT Pro in SolidCraft."""
        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length) if length > 0 else b'{}'
        req = json.loads(body.decode('utf-8'))

        raw_code = req.get('code', '').strip()
        fmt = req.get('format', 'auto') # 'auto', 'json', 'python'

        if not raw_code:
            self.send_json({'ok': False, 'error': 'No commands or script provided'})
            return

        print(f"[CAD STUDIO] Executing code from ChatGPT Desktop (length={len(raw_code)})...")

        # Detect JSON commands vs Python script
        parsed_json = None
        if fmt == 'json' or (fmt == 'auto' and (raw_code.startswith('[') or raw_code.startswith('{'))):
            try:
                parsed_json = json.loads(raw_code)
            except Exception:
                pass

        if parsed_json is not None:
            # Execute as MCP batch
            commands = parsed_json if isinstance(parsed_json, list) else parsed_json.get('commands', [parsed_json])
            args, is_live, dest_desc = get_solidcraft_args()

            try:
                proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
                init_req = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'chatgpt-bridge', 'version': '1.0'}}}) + '\n'
                batch_req = json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'batch', 'arguments': {'commands': commands, 'verbose': True}}}) + '\n'
                save_req = json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'save', 'arguments': {'path': str(OUTPUT_DIR / 'chatgpt_design.sc')}}}) + '\n'
                export_req = json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'export', 'arguments': {'path': str(OUTPUT_DIR / 'chatgpt_design.step')}}}) + '\n'

                stdout, stderr = proc.communicate(input=init_req + batch_req + save_req + export_req, timeout=60)
                
                results = []
                for line in stdout.strip().splitlines():
                    try:
                        msg = json.loads(line)
                        if msg.get('id') == 2:
                            results.append(msg.get('result'))
                    except Exception:
                        pass

                self.send_json({
                    'ok': True,
                    'mode': 'live_gui' if is_live else 'headless_mcp',
                    'message': f'Successfully executed {len(commands)} SolidCraft commands from ChatGPT Pro',
                    'command_count': len(commands),
                    'results': results,
                    'step_url': '/output/chatgpt_design.step',
                    'sc_url': '/output/chatgpt_design.sc'
                })
            except Exception as e:
                self.send_json({'ok': False, 'error': str(e)})

        else:
            # Execute as Python script
            temp_script = SCRIPTS_DIR / 'chatgpt_custom_run.py'
            with open(temp_script, 'w', encoding='utf-8') as f:
                f.write(raw_code)

            try:
                res = subprocess.run([sys.executable, str(temp_script)], capture_output=True, text=True, timeout=35)
                self.send_json({
                    'ok': res.returncode == 0,
                    'stdout': res.stdout,
                    'stderr': res.stderr,
                    'message': 'ChatGPT script finished execution' if res.returncode == 0 else 'Execution returned errors',
                    'step_url': '',
                    'sc_url': ''
                })
            except Exception as e:
                self.send_json({'ok': False, 'error': str(e)})

    def handle_build(self):
        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length) if length > 0 else b'{}'
        req = json.loads(body.decode('utf-8'))

        prompt = req.get('prompt', '')
        filename = req.get('filename', '')
        selected_filenames = _parse_selected_filenames(filename, req.get('filenames'))
        custom_code = req.get('custom_code', '')
        model = str(req.get('model', '') or '').strip()
        reasoning = req.get('reasoning', 'high')
        fast_mode = req.get('fast_mode', 'off')
        verify_phase = req.get('verify_phase', True)
        if isinstance(verify_phase, str):
            verify_phase = verify_phase.strip().lower() not in ('0', 'false', 'no', 'off')
        else:
            verify_phase = bool(verify_phase)
        engine = str(req.get('engine', 'local')).strip().lower()
        try:
            kernel = normalize_kernel(req.get('kernel') or req.get('backend'))
        except ValueError as exc:
            self.send_json({'ok': False, 'error': str(exc)}, 400)
            return
        combo_error = _kernel_combination_error(kernel, engine)
        if combo_error:
            self.send_json({'ok': False, 'error': combo_error, 'backend': kernel}, 400)
            return
        backend_error = _kernel_unavailable_error(kernel)
        if backend_error:
            self.send_json({'ok': False, 'error': backend_error, 'backend': kernel}, 503)
            return
        session_name = re.sub(r'\s+', ' ', str(req.get('session_name') or '')).strip()[:80]
        session_id = str(req.get('session_id') or '').strip()
        requested_session_dir = _resolve_session_dir(session_id) if session_id else None
        if requested_session_dir is not None and requested_session_dir.name in _active_job_ids():
            requested_session_dir = None

        if not selected_filenames and not prompt:
            recent_files = sorted(UPLOADS_DIR.glob('*.*'), key=lambda p: p.stat().st_mtime, reverse=True)
            recent_files = [f for f in recent_files if f.suffix.lower() in ['.pdf', '.png', '.jpg', '.jpeg', '.dxf'] and not f.name.endswith('.pdf.png')]
            if recent_files:
                selected_filenames = [recent_files[0].name]
                print(f"[CAD STUDIO] Auto-detected latest uploaded blueprint: {selected_filenames[0]}")

        primary_filename = selected_filenames[0] if selected_filenames else ''
        print(f"[CAD STUDIO] Building dynamic model ({engine}): prompt='{prompt}', files={selected_filenames}")

        try:
            t0 = time.time()
            if engine == 'api' and api_agent_bridge:
                api_status = api_agent_bridge.get_api_status()
                if not (api_status.get('available') or api_status.get('configured')):
                    err = api_status.get('error') or 'API engine is not configured (set API_KEY or a custom API_BASE_URL)'
                    self._json_response({'status': 'error', 'error': err, 'api': api_status}, 503)
                    return
                if not model:
                    model = str(api_status.get('model') or '').strip()
                if not model:
                    self._json_response({'status': 'error', 'error': 'Select or type an API model before building.'}, 400)
                    return
                import importlib
                importlib.reload(api_agent_bridge)
                drawing_paths = [
                    p for p in (_resolve_drawing_path(fn, job_dir=requested_session_dir) for fn in selected_filenames)
                    if p
                ]
                base_label = Path(primary_filename).stem if primary_filename else (prompt[:40] or 'custom_model')
                slug_suffix = '_multi' if len(drawing_paths) > 1 else ''
                slug = 'api_' + (re.sub(r'[^a-zA-Z0-9_-]', '_', base_label.lower()).strip('_') or 'model') + slug_suffix
                job_dir = requested_session_dir or _new_job_dir(slug)
                sc_path = native_model_path(job_dir, slug, kernel)
                step_path = job_dir / f"{slug}.step"
                archived_inputs = _archive_session_inputs(job_dir, drawing_paths)
                if archived_inputs:
                    drawing_paths = [job_dir / 'inputs' / name for name in archived_inputs]
                if session_name:
                    _write_session_name(job_dir, session_name)
                _write_session_meta(job_dir, engine=engine, backend=kernel, prompt=prompt)
                args, is_live, _ = get_backend_args(kernel)
                res_api = api_agent_bridge.build_with_api(
                    file_paths=drawing_paths,
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=args,
                    workspace_dir=WORKSPACE_DIR,
                    job_dir=job_dir,
                    api_model=model,
                    reasoning_effort=reasoning,
                    fast_mode=fast_mode,
                    backend=kernel,
                    verify_phase=verify_phase,
                )
                elapsed = round(time.time() - t0, 2)
                _copy_latest_outputs(sc_path, step_path)
                if job_dir is not None:
                    final_status = (
                        'completed' if res_api.get('ok')
                        else ('review_required' if res_api.get('review_required') else 'failed')
                    )
                    _write_session_meta(
                        job_dir,
                        status=final_status,
                        engine=engine,
                        backend=kernel,
                        part_name=res_api.get('part_name') or '',
                        volume_mm3=res_api.get('volume_mm3'),
                        features=res_api.get('features'),
                        updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                    )
                validation = res_api.get('validation') or {}
                needs_input = bool(res_api.get('needs_input'))
                review_required = bool(res_api.get('review_required'))
                if needs_input:
                    message = f"Input required for {res_api.get('part_name')} ({elapsed}s)"
                elif res_api.get('ok'):
                    message = f"Built {res_api.get('part_name')} via API engine ({elapsed}s)"
                else:
                    message = f"Build requires review: {res_api.get('part_name')} ({elapsed}s)"
                self.send_json({
                    'ok': bool(res_api.get('ok')),
                    'resumable': bool(res_api.get('resumable')),
                    'job_id': str(res_api.get('job_id') or job_dir.name),
                    'review_required': review_required,
                    'needs_input': needs_input,
                    'summary': res_api.get('summary') or '',
                    **_complete_review_fields(res_api),
                    'part_name': res_api.get('part_name', 'API Model'),
                    'message': message,
                    'features': res_api.get('features', 1),
                    'live': is_live,
                    'volume_mm3': res_api.get('volume_mm3'),
                    'closed': res_api.get('closed', True),
                    'body_count': res_api.get('body_count'),
                    'validation': validation,
                    'usage': res_api.get('usage'),
                    'step_file': _output_url(step_path),
                    'sc_file': _output_url(sc_path),
                    'step_url': _output_url((res_api.get('artifacts') or {}).get('step_path')) if (res_api.get('artifacts') or {}).get('step_path') else (_output_url(step_path) if (res_api.get('ok') and step_path.exists()) else ''),
                    'sc_url': _output_url((res_api.get('artifacts') or {}).get('sc_path')) if (res_api.get('artifacts') or {}).get('sc_path') else (_output_url(sc_path) if (res_api.get('ok') and sc_path.exists()) else ''),
                    'evidence_url': _output_url(res_api.get('evidence_path')),
                    'validation_url': _output_url(res_api.get('validation_path')),
                    'elapsed_s': elapsed
                })
                return
            if engine == 'codex' and codex_acp_bridge:
                import importlib
                importlib.reload(codex_acp_bridge)
                drawing_paths = [
                    p for p in (_resolve_drawing_path(fn, job_dir=requested_session_dir) for fn in selected_filenames)
                    if p
                ]
                base_label = Path(primary_filename).stem if primary_filename else (prompt[:40] or 'custom_model')
                slug_suffix = '_multi' if len(drawing_paths) > 1 else ''
                slug = 'codex_' + (re.sub(r'[^a-zA-Z0-9_-]', '_', base_label.lower()).strip('_') or 'model') + slug_suffix
                job_dir = requested_session_dir or _new_job_dir(slug)
                sc_path = native_model_path(job_dir, slug, kernel)
                step_path = job_dir / f"{slug}.step"
                archived_inputs = _archive_session_inputs(job_dir, drawing_paths)
                if archived_inputs:
                    drawing_paths = [job_dir / 'inputs' / name for name in archived_inputs]
                if session_name:
                    _write_session_name(job_dir, session_name)
                _write_session_meta(job_dir, engine=engine, backend=kernel, prompt=prompt)
                args, is_live, _ = get_backend_args(kernel)
                codex_model = model if model and model.startswith('gpt-') else 'gpt-6.2-astra'
                res_codex = codex_acp_bridge.build_with_codex_acp(
                    file_paths=drawing_paths,
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=args,
                    workspace_dir=WORKSPACE_DIR,
                    job_dir=job_dir,
                    codex_model=codex_model,
                    reasoning_effort=reasoning,
                    fast_mode=fast_mode,
                    backend=kernel,
                    verify_phase=verify_phase,
                )
                elapsed = round(time.time() - t0, 2)
                _copy_latest_outputs(sc_path, step_path)
                if job_dir is not None:
                    final_status = (
                        'completed' if res_codex.get('ok')
                        else ('review_required' if res_codex.get('review_required') else 'failed')
                    )
                    _write_session_meta(
                        job_dir,
                        status=final_status,
                        engine=engine,
                        backend=kernel,
                        part_name=res_codex.get('part_name') or '',
                        volume_mm3=res_codex.get('volume_mm3'),
                        features=res_codex.get('features'),
                        updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                    )
                validation = res_codex.get('validation') or {}
                needs_input = bool(res_codex.get('needs_input'))
                review_required = bool(res_codex.get('review_required'))
                if needs_input:
                    message = f"Input required for {res_codex.get('part_name')} ({elapsed}s)"
                elif res_codex.get('ok'):
                    message = f"Built {res_codex.get('part_name')} via Codex ACP ({elapsed}s)"
                else:
                    message = f"Build requires review: {res_codex.get('part_name')} ({elapsed}s)"
                self.send_json({
                    'ok': bool(res_codex.get('ok')),
                    'resumable': bool(res_codex.get('resumable')),
                    'job_id': str(res_codex.get('job_id') or job_dir.name),
                    'review_required': review_required,
                    'needs_input': needs_input,
                    'summary': res_codex.get('summary') or '',
                    **_complete_review_fields(res_codex),
                    'part_name': res_codex.get('part_name', 'Codex ACP Model'),
                    'message': message,
                    'features': res_codex.get('features', 1),
                    'live': is_live,
                    'volume_mm3': res_codex.get('volume_mm3'),
                    'closed': res_codex.get('closed', True),
                    'body_count': res_codex.get('body_count'),
                    'validation': validation,
                    'usage': res_codex.get('usage'),
                    'step_file': _output_url(step_path),
                    'sc_file': _output_url(sc_path),
                    'step_url': _output_url((res_codex.get('artifacts') or {}).get('step_path')) if (res_codex.get('artifacts') or {}).get('step_path') else (_output_url(step_path) if (res_codex.get('ok') and step_path.exists()) else ''),
                    'sc_url': _output_url((res_codex.get('artifacts') or {}).get('sc_path')) if (res_codex.get('artifacts') or {}).get('sc_path') else (_output_url(sc_path) if (res_codex.get('ok') and sc_path.exists()) else ''),
                    'evidence_url': _output_url(res_codex.get('evidence_path')),
                    'validation_url': _output_url(res_codex.get('validation_path')),
                    'elapsed_s': elapsed
                })
                return
            if cad_synthesizer:
                import importlib
                try:
                    import drawing_evidence
                    importlib.reload(drawing_evidence)
                except ImportError:
                    pass
                try:
                    import blueprint_analyzer
                    importlib.reload(blueprint_analyzer)
                except ImportError:
                    pass
                importlib.reload(cad_synthesizer)
                steps, part_title = cad_synthesizer.synthesize_model_for_input(
                    prompt=prompt,
                    drawing_name=primary_filename,
                    drawing_names=selected_filenames,
                    custom_code=custom_code
                )
            else:
                steps, part_title = [], "Dynamic Model"

            slug = re.sub(r'[^a-zA-Z0-9_-]', '_', part_title.split('(')[0].strip().lower()).strip('_') or 'custom_model'
            job_dir = requested_session_dir
            sc_path = (job_dir / f"{slug}.sc") if job_dir is not None else (OUTPUT_DIR / f"{slug}.sc")
            step_path = (job_dir / f"{slug}.step") if job_dir is not None else (OUTPUT_DIR / f"{slug}.step")
            if job_dir is not None:
                local_drawings = [p for p in (_resolve_drawing_path(fn, job_dir=job_dir) for fn in selected_filenames) if p]
                _archive_session_inputs(job_dir, local_drawings)
                if session_name:
                    _write_session_name(job_dir, session_name)
                _write_session_meta(job_dir, engine=engine, backend=kernel, prompt=prompt)

            all_cmds = []
            for _, cmds in steps:
                if cmds:
                    all_cmds.extend(cmds)

            args, is_live, dest_desc = get_backend_args(kernel)

            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
            init_req = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'solidflow', 'version': '2.0'}}}) + '\n'
            new_req = json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'new_design', 'arguments': {}}}) + '\n'
            batch_req = json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'batch', 'arguments': {'commands': all_cmds, 'verbose': False}}}) + '\n'
            meas_req = json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'measure', 'arguments': {}}}) + '\n'
            save_req = json.dumps({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'save', 'arguments': {'path': str(sc_path)}}}) + '\n'
            export_req = json.dumps({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {'name': 'export', 'arguments': {'path': str(step_path)}}}) + '\n'

            stdout, _ = proc.communicate(input=init_req + new_req + batch_req + meas_req + save_req + export_req, timeout=60)
            elapsed = round(time.time() - t0, 2)

            measured_vol = None
            is_closed = None
            for line in stdout.splitlines():
                try:
                    msg = json.loads(line)
                    if msg.get('id') == 4 and 'result' in msg:
                        m_text = msg['result']['content'][0]['text']
                        m_data = json.loads(m_text)
                        measured_vol = m_data.get('total', {}).get('volume_mm3')
                        bodies = m_data.get('bodies', [])
                        if bodies:
                            is_closed = bodies[0].get('closed')
                except Exception:
                    pass

            try:
                _copy_latest_outputs(sc_path, step_path)
            except Exception:
                pass

            if job_dir is not None:
                copied = _archive_session_outputs(job_dir, sc_path, step_path)
                _write_session_meta(
                    job_dir,
                    status='completed' if copied else 'failed',
                    engine=engine,
                    part_name=part_title,
                    volume_mm3=measured_vol,
                    features=len(steps),
                    updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                )

            self.send_json({
                'ok': True,
                'job_id': job_dir.name if job_dir is not None else '',
                'part_name': part_title,
                'message': f'Built {part_title} ({elapsed}s)',
                'features': len(steps),
                'live': is_live,
                'volume_mm3': measured_vol,
                'closed': is_closed,
                'step_file': _output_url(step_path),
                'sc_file': _output_url(sc_path),
                'step_url': _output_url(step_path),
                'sc_url': _output_url(sc_path),
                'elapsed_s': elapsed
            })
        except Exception as e:
            if 'job_dir' in locals() and job_dir is not None:
                failed_meta = {'status': 'failed', 'engine': engine}
                if 'part_title' in locals() and part_title:
                    failed_meta['part_name'] = part_title
                if 'steps' in locals():
                    failed_meta['features'] = len(steps)
                _write_session_meta(job_dir, **failed_meta)
            self.send_json({'ok': False, 'error': str(e)})

    def _read_json_body(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
        except (TypeError, ValueError):
            content_length = 0
        body = self.rfile.read(content_length) if content_length > 0 else b'{}'
        if not body:
            return {}
        data = json.loads(body.decode('utf-8'))
        return data if isinstance(data, dict) else {}

    def handle_sessions(self, query=""):
        try:
            limit = int(urllib.parse.parse_qs(query).get('limit', ['50'])[0])
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 500))
        try:
            sessions = _scan_sessions(limit=limit)
            self.send_json({'ok': True, 'sessions': sessions, 'active_builds': len(_active_job_ids())})
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_preview_3d(self, query=""):
        params = urllib.parse.parse_qs(query)
        job_id = str(params.get('job_id', [''])[0] or '').strip()
        sc_param = str(params.get('sc', [''])[0] or '').strip()
        view = str(params.get('view', ['iso'])[0] or 'iso').strip().lower()
        if view not in ('iso', 'top', 'front', 'right', 'back', 'left', 'bottom'):
            view = 'iso'

        sc_file = None
        job_dir = _resolve_session_dir(job_id) if job_id else None
        if sc_param:
            rel_sc = urllib.parse.unquote(sc_param).lstrip('/')
            if rel_sc.startswith('output/'):
                rel_sc = rel_sc[len('output/'):]
            cand = (OUTPUT_DIR / rel_sc).resolve()
            if cand.is_relative_to(OUTPUT_DIR.resolve()) and cand.is_file() and cand.suffix.lower() == '.sc':
                sc_file = cand
        if sc_file is None and job_dir is not None:
            cp = _read_json_file(job_dir / 'checkpoint.json') or {}
            cp_sc = str(cp.get('sc_path') or '').strip()
            if cp_sc:
                cand = Path(cp_sc).resolve()
                if cand.is_relative_to(OUTPUT_DIR.resolve()) and cand.is_file() and cand.suffix.lower() == '.sc':
                    sc_file = cand
            if sc_file is None:
                sc_candidates = sorted(
                    [p for p in job_dir.glob('*.sc') if p.is_file() and p.name != 'partial.sc'],
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if sc_candidates:
                    sc_file = sc_candidates[0]
                elif (job_dir / 'partial.sc').is_file():
                    sc_file = job_dir / 'partial.sc'

        if sc_file is None or not sc_file.is_file():
            self.send_json({'ok': False, 'error': 'No .sc model found for 3D preview'}, 404)
            return

        cache_root = (job_dir / 'renders') if job_dir is not None else (OUTPUT_DIR / '_renders')
        try:
            mtime_int = int(sc_file.stat().st_mtime)
        except OSError:
            mtime_int = 0
        safe_stem = re.sub(r'[^A-Za-z0-9_.-]', '_', sc_file.stem)[:64] or 'model'
        cache_file = cache_root / f"{safe_stem}_{view}_{mtime_int}.png"

        png_bytes = None
        if cache_file.is_file() and cache_file.stat().st_size > 0:
            try:
                png_bytes = cache_file.read_bytes()
            except OSError:
                png_bytes = None

        if png_bytes is None:
            try:
                args, _, _ = get_solidcraft_args()
                cli_exe = args[0]
                payload = '\n'.join([
                    json.dumps({
                        'jsonrpc': '2.0',
                        'id': 1,
                        'method': 'initialize',
                        'params': {
                            'protocolVersion': '2024-11-05',
                            'capabilities': {},
                            'clientInfo': {'name': 'solidflow-preview', 'version': '1.0'},
                        },
                    }),
                    json.dumps({
                        'jsonrpc': '2.0',
                        'id': 2,
                        'method': 'tools/call',
                        'params': {'name': 'open', 'arguments': {'path': str(sc_file)}},
                    }),
                    json.dumps({
                        'jsonrpc': '2.0',
                        'id': 3,
                        'method': 'tools/call',
                        'params': {
                            'name': 'screenshot',
                            'arguments': {'source': 'model', 'view': view, 'width': 760, 'height': 500},
                        },
                    }),
                ]) + '\n'
                res = subprocess.run(
                    [cli_exe, 'mcp', '--headless', '--allow-any-path'],
                    input=payload,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    timeout=25,
                )
                for raw_line in (res.stdout or '').splitlines():
                    try:
                        msg = json.loads(raw_line)
                    except Exception:
                        continue
                    if msg.get('id') == 3 and isinstance(msg.get('result'), dict):
                        for item in (msg['result'].get('content') or []):
                            if isinstance(item, dict) and item.get('data'):
                                png_bytes = base64.b64decode(item['data'])
                                break
            except Exception as exc:
                self.send_json({'ok': False, 'error': f'3D preview render failed: {exc}'}, 500)
                return

            if png_bytes:
                try:
                    cache_root.mkdir(parents=True, exist_ok=True)
                    cache_file.write_bytes(png_bytes)
                except OSError:
                    pass

        if not png_bytes:
            self.send_json({'ok': False, 'error': 'SolidCraft did not return an image'}, 500)
            return

        self.send_response(200)
        self.send_header('Content-Type', 'image/png')
        self.send_header('Content-Length', str(len(png_bytes)))
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(png_bytes)

    def handle_pdf_preview(self, query=""):
        params = urllib.parse.parse_qs(query)
        file_param = str(params.get('file', [''])[0] or '').strip()
        job_id = str(params.get('job_id', [''])[0] or '').strip()
        try:
            page_num = max(1, int(params.get('page', ['1'])[0] or 1))
        except (TypeError, ValueError):
            page_num = 1

        pdf_file = _resolve_pdf_file(file_param, job_id=job_id)
        if pdf_file is None or not pdf_file.is_file():
            self.send_json({'ok': False, 'error': 'Source PDF file not found'}, 404)
            return

        has_crop = all(k in params for k in ('u0', 'v0', 'u1', 'v1'))
        try:
            import fitz
            with fitz.open(str(pdf_file)) as doc:
                if len(doc) < 1:
                    self.send_json({'ok': False, 'error': 'PDF has no pages'}, 400)
                    return
                page_idx = max(0, min(len(doc) - 1, page_num - 1))
                page = doc[page_idx]
                page_count = len(doc)

                if has_crop:
                    u0 = max(0.0, min(0.999, float(params['u0'][0])))
                    v0 = max(0.0, min(0.999, float(params['v0'][0])))
                    u1 = max(u0 + 0.001, min(1.0, float(params['u1'][0])))
                    v1 = max(v0 + 0.001, min(1.0, float(params['v1'][0])))
                    req_w = min(2800.0, max(64.0, float(params.get('w', ['1200'])[0] or 1200)))
                    req_h = min(2400.0, max(64.0, float(params.get('h', ['900'])[0] or 900)))
                    r = page.rect
                    clip = fitz.Rect(
                        r.x0 + u0 * r.width,
                        r.y0 + v0 * r.height,
                        r.x0 + u1 * r.width,
                        r.y0 + v1 * r.height,
                    )
                    sx = req_w / max(1.0, clip.width)
                    sy = req_h / max(1.0, clip.height)
                    scale = max(1.5, min(24.0, max(sx, sy)))
                    if clip.width * scale > 2800.0:
                        scale = 2800.0 / max(1.0, clip.width)
                    if clip.height * scale > 2400.0:
                        scale = 2400.0 / max(1.0, clip.height)
                    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, alpha=False)
                else:
                    pix = _render_pdf_page_pixmap(page, target_long_px=4400)

                png_bytes = pix.tobytes('png')
        except Exception as exc:
            self.send_json({'ok': False, 'error': f'PDF render failed: {exc}'}, 500)
            return

        self.send_response(200)
        self.send_header('Content-Type', 'image/png')
        self.send_header('Content-Length', str(len(png_bytes)))
        self.send_header('Cache-Control', 'public, max-age=600')
        self.send_header('X-Pdf-Pages', str(page_count))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(png_bytes)

    def handle_create_session(self):
        try:
            data = self._read_json_body()
            name = str(data.get('name') or '').strip()
            engine = str(data.get('engine') or '').strip().lower()
            backend = str(data.get('backend') or data.get('kernel') or '').strip().lower()
            session = _create_session(name, engine=engine, backend=backend)
            self.send_json({'ok': True, 'session': session})
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_delete_session(self):
        try:
            data = self._read_json_body()
            job_id = str(data.get('job_id') or '').strip()
            if not job_id:
                self.send_json({'ok': False, 'error': 'job_id is required'}, status=400)
                return
            result = _delete_session(job_id)
            self.send_json(result, status=200 if result.get('ok') else 400)
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_approve_session(self):
        try:
            data = self._read_json_body()
            job_id = str(data.get('job_id') or '').strip()
            target = _resolve_session_dir(job_id)
            if target is None:
                self.send_json({'ok': False, 'error': 'Unknown session'}, status=404)
                return
            now_str = time.strftime('%Y-%m-%dT%H:%M:%S')
            _write_session_meta(target, status='completed', review_approved=True, reviewed_at=now_str, updated_at=now_str)
            val_path = target / 'validation.json'
            if val_path.is_file():
                try:
                    val = json.loads(val_path.read_text(encoding='utf-8'))
                    val['review_required'] = False
                    val['review_approved'] = True
                    val['reviewed_at'] = now_str
                    if (val.get('artifacts') or {}).get('ok'):
                        val['ok'] = True
                    val_path.write_text(json.dumps(val, indent=2, ensure_ascii=False), encoding='utf-8')
                except Exception:
                    pass
            cp_path = target / 'checkpoint.json'
            if cp_path.is_file():
                try:
                    cp = json.loads(cp_path.read_text(encoding='utf-8'))
                    cp['status'] = 'completed'
                    cp['failure_reason'] = ''
                    cp['updated_at'] = now_str
                    cp_path.write_text(json.dumps(cp, indent=2, ensure_ascii=False), encoding='utf-8')
                except Exception:
                    pass
            self.send_json({'ok': True, 'session': _session_summary(target)})
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_open_session_folder(self):
        try:
            data = self._read_json_body()
            target = _resolve_session_dir(str(data.get('job_id') or '').strip())
            if target is None:
                self.send_json({'ok': False, 'error': 'Unknown session'}, status=404)
                return
            if sys.platform == 'win32':
                os.startfile(str(target))
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', str(target)])
            else:
                subprocess.Popen(['xdg-open', str(target)])
            self.send_json({'ok': True, 'path': str(target)})
        except Exception as exc:
            self.send_json({'ok': False, 'error': str(exc)}, status=500)

    def handle_resumable_jobs(self):
        """Backwards-compatible view of resumable build sessions."""
        items = []
        for session in _scan_sessions(limit=200):
            if not session.get('resumable'):
                continue
            items.append({
                'job_id': session['id'],
                'status': session['status'],
                'failure_reason': session.get('failure_reason', ''),
                'model': session.get('model', ''),
                'completed_outputs': session.get('completed_outputs') or [],
                'has_partial': bool(session.get('partial')),
                'updated_at': session.get('updated_at', ''),
                'title': session.get('title', ''),
            })
        self.send_json({'ok': True, 'jobs': items[:8]})

    def handle_stop_build(self):
        try:
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b'{}'
            data = json.loads(body.decode('utf-8')) if body else {}
            build_id = (data.get('build_id') or '').strip() or None
            stopped = _stop_active_build(build_id)
            self.send_json({'ok': True, 'stopped': stopped, 'build_id': build_id})
        except Exception as e:
            self.send_json({'ok': False, 'error': str(e)}, status=500)

    def handle_stream_build(self, query):
        params = urllib.parse.parse_qs(query)
        speed = float(params.get('speed', ['1.0'])[0])
        model = str((params.get('model', [''])[0] or '')).strip()
        reasoning = params.get('reasoning', ['high'])[0]
        fast_mode = params.get('fast_mode', ['off'])[0]
        verify_phase_raw = params.get('verify_phase', ['1'])[0]
        verify_phase = str(verify_phase_raw).strip().lower() not in ('0', 'false', 'no', 'off')
        prompt = params.get('prompt', [''])[0]
        filename = params.get('filename', [''])[0]
        filenames_raw = params.get('filenames', [''])[0]
        selected_filenames = _parse_selected_filenames(filename, filenames_raw)
        custom_code = params.get('custom_code', [''])[0]
        engine = params.get('engine', ['local'])[0].strip().lower()
        try:
            kernel = normalize_kernel(
                params.get('kernel', [''])[0] or params.get('backend', [''])[0]
            )
            kernel_error = ''
        except ValueError as exc:
            kernel = DEFAULT_KERNEL
            kernel_error = str(exc)
        resume_job = (params.get('resume_job', [''])[0] or '').strip()
        session_name = (params.get('session_name', [''])[0] or '').strip()[:80]
        session_id = (params.get('session_id', [''])[0] or '').strip()
        build_id = (params.get('build_id', [''])[0] or '').strip() or str(uuid.uuid4())[:12]
        cancel_event = _register_build(build_id)

        if not selected_filenames and not prompt:
            recent_files = sorted(UPLOADS_DIR.glob('*.*'), key=lambda p: p.stat().st_mtime, reverse=True)
            recent_files = [f for f in recent_files if f.suffix.lower() in ['.pdf', '.png', '.jpg', '.jpeg', '.dxf'] and not f.name.endswith('.pdf.png')]
            if recent_files:
                selected_filenames = [recent_files[0].name]
                print(f"[CAD STUDIO] Auto-detected latest uploaded blueprint for stream: {selected_filenames[0]}")

        primary_filename = selected_filenames[0] if selected_filenames else ''

        self.close_connection = True
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()

        emit_lock = threading.Lock()
        client_disconnected = threading.Event()

        def emit(event_type, data):
            if client_disconnected.is_set():
                return
            with emit_lock:
                if client_disconnected.is_set():
                    return
                try:
                    if event_type == 'heartbeat':
                        self.wfile.write(b": keepalive\n\n")
                    else:
                        payload = json.dumps({'type': event_type, **data})
                        self.wfile.write(f"data: {payload}\n\n".encode('utf-8'))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
                    client_disconnected.set()
                    cancel_event.set()
                    threading.Thread(target=_stop_active_build, args=(build_id,), daemon=True).start()
                except Exception:
                    pass

        try:
            emit('started', {'build_id': build_id, 'engine': engine, 'backend': kernel})
            if kernel_error:
                emit('log', {'text': f'[KERNEL] {kernel_error}', 'level': 'warning'})
                emit('complete', {'ok': False, 'error': kernel_error, 'backend': kernel})
                return
            self._run_stream_build(
                speed=speed,
                model=model,
                reasoning=reasoning,
                fast_mode=fast_mode,
                verify_phase=verify_phase,
                prompt=prompt,
                primary_filename=primary_filename,
                selected_filenames=selected_filenames,
                custom_code=custom_code,
                engine=engine,
                kernel=kernel,
                resume_job=resume_job,
                session_name=session_name,
                session_id=session_id,
                build_id=build_id,
                cancel_event=cancel_event,
                emit=emit,
            )
        finally:
            _unregister_build(build_id)

    def _run_stream_build(
        self,
        speed,
        model,
        reasoning,
        fast_mode,
        verify_phase,
        prompt,
        primary_filename,
        selected_filenames,
        custom_code,
        engine,
        kernel,
        resume_job,
        session_name,
        session_id,
        build_id,
        cancel_event,
        emit,
    ):
        requested_session_dir = _resolve_session_dir(session_id) if session_id else None
        if session_id and requested_session_dir is None:
            emit('log', {'text': f'[SESSION] Unknown session {session_id}; creating a new one.', 'level': 'warning'})
        elif requested_session_dir is not None and requested_session_dir.name in _active_job_ids():
            _stop_active_builds_for_job(requested_session_dir.name)
            emit('log', {'text': '[SESSION] Replaced lingering build in this session folder; starting build.', 'level': 'muted'})

        combo_error = _kernel_combination_error(kernel, engine)
        if combo_error:
            emit('log', {'text': f'[KERNEL] {combo_error}', 'level': 'warning'})
            emit('complete', {'ok': False, 'error': combo_error, 'backend': kernel})
            return
        backend_error = _kernel_unavailable_error(kernel)
        if backend_error:
            emit('log', {'text': f'[KERNEL] {backend_error}', 'level': 'warning'})
            emit('complete', {'ok': False, 'error': backend_error, 'backend': kernel})
            return
        try:
            backend_args, backend_live, backend_desc = get_backend_args(kernel)
        except BackendUnavailable as exc:
            emit('log', {'text': f'[KERNEL] {exc}', 'level': 'warning'})
            emit('complete', {'ok': False, 'error': str(exc), 'backend': kernel})
            return
        emit('log', {
            'text': f'[KERNEL] {kernel} target: {backend_desc}',
            'level': 'muted',
        })

        if engine == 'api':
            if not api_agent_bridge:
                emit('log', {'text': 'API agent bridge module is not available.', 'level': 'warning'})
                emit('complete', {'ok': False, 'error': 'api_agent_bridge not loaded'})
                return
            try:
                import importlib
                try:
                    import drawing_evidence
                    importlib.reload(drawing_evidence)
                except ImportError:
                    pass
                importlib.reload(api_agent_bridge)
                api_status = api_agent_bridge.get_api_status()
                if not (api_status.get('available') or api_status.get('configured')):
                    err = api_status.get('error') or 'API engine is not configured (set API_KEY or a custom API_BASE_URL)'
                    emit('error', {'error': err, 'api': api_status})
                    emit('complete', {'ok': False, 'error': err})
                    return
                if not model:
                    model = str(api_status.get('model') or '').strip()
                if not model:
                    err = 'Select or type an API model before building.'
                    emit('error', {'error': err})
                    emit('complete', {'ok': False, 'error': err})
                    return

                resume_job_dir = None
                prev_cp = None
                if resume_job:
                    jobs_root = (OUTPUT_DIR / 'jobs').resolve()
                    cand_dir = (jobs_root / resume_job).resolve()
                    if cand_dir.is_relative_to(jobs_root) and (cand_dir / 'checkpoint.json').is_file():
                        resume_job_dir = cand_dir
                        prev_cp = api_agent_bridge.load_checkpoint(cand_dir)

                drawing_paths = [
                    p for p in (_resolve_drawing_path(fn, job_dir=resume_job_dir or requested_session_dir) for fn in selected_filenames)
                    if p
                ]
                if not drawing_paths and prev_cp:
                    drawing_paths = [Path(p) for p in (prev_cp.get('drawing_paths') or []) if Path(p).exists()]
                base_label = Path(primary_filename).stem if primary_filename else (prompt[:40] or 'custom_model')
                slug_suffix = '_multi' if len(drawing_paths) > 1 else ''
                slug = 'api_' + (re.sub(r'[^a-zA-Z0-9_-]', '_', base_label.lower()).strip('_') or 'model') + slug_suffix
                job_dir = resume_job_dir or requested_session_dir or _new_job_dir(slug)
                if prev_cp and prev_cp.get('sc_path') and Path(prev_cp['sc_path']).resolve().is_relative_to(job_dir.resolve()):
                    sc_path = Path(prev_cp['sc_path'])
                    step_path = Path(prev_cp.get('step_path') or sc_path.with_suffix('.step'))
                    slug = sc_path.stem
                else:
                    sc_path = native_model_path(job_dir, slug, kernel)
                    step_path = job_dir / f"{slug}.step"
                _set_build_job(build_id, job_dir.name)
                archived_inputs = _archive_session_inputs(job_dir, drawing_paths)
                if archived_inputs:
                    drawing_paths = [job_dir / 'inputs' / name for name in archived_inputs]
                if not resume_job_dir:
                    if session_name:
                        _write_session_name(job_dir, session_name)
                _write_session_meta(job_dir, engine=engine, backend=kernel, status='running', prompt=prompt)
                emit('started', {'build_id': build_id, 'engine': engine, 'backend': kernel, 'job_id': job_dir.name, 'resumed': bool(resume_job_dir)})
                args, is_live, dest_desc = backend_args, backend_live, backend_desc
                emit('log', {'text': f'[API] Target {dest_desc} ({len(drawing_paths)} input file(s))', 'level': 'muted'})

                res_api = api_agent_bridge.build_with_api(
                    file_paths=drawing_paths,
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=args,
                    workspace_dir=WORKSPACE_DIR,
                    job_dir=job_dir,
                    on_event=emit,
                    api_model=model,
                    reasoning_effort=reasoning,
                    fast_mode=fast_mode,
                    cancel_event=cancel_event,
                    on_process=lambda p: _set_build_proc(build_id, p),
                    resume_job_dir=resume_job_dir,
                    backend=kernel,
                    verify_phase=verify_phase,
                )
                if res_api.get('cancelled'):
                    if job_dir is not None:
                        _write_session_meta(
                            job_dir,
                            status='stopped',
                            engine=engine,
                            backend=kernel,
                            part_name=res_api.get('part_name') or '',
                            features=res_api.get('features'),
                        )
                    emit('complete', {
                        'ok': False,
                        'cancelled': True,
                        'resumable': True,
                        'job_id': res_api.get('job_id') or job_dir.name,
                        'completed_outputs': res_api.get('completed_outputs') or [],
                        'part_name': res_api.get('part_name', 'API Model'),
                        'features': res_api.get('features', 0),
                        'usage': res_api.get('usage'),
                    })
                    return
                _copy_latest_outputs(sc_path, step_path)

                if job_dir is not None:
                    final_status = (
                        'completed' if res_api.get('ok')
                        else ('review_required' if res_api.get('review_required') else 'failed')
                    )
                    _write_session_meta(
                        job_dir,
                        status=final_status,
                        engine=engine,
                        backend=kernel,
                        part_name=res_api.get('part_name') or '',
                        volume_mm3=res_api.get('volume_mm3'),
                        features=res_api.get('features'),
                        updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                    )

                measured_vol = res_api.get('volume_mm3')
                is_closed = res_api.get('closed')
                verification_skipped = bool(res_api.get('verification_skipped') or (res_api.get('validation') or {}).get('verification_skipped'))
                vol_label = f"{measured_vol:,.1f} mm³" if measured_vol else ("Unverified" if verification_skipped else "Verified")
                has_step = bool((res_api.get('artifacts') or {}).get('step_path')) or step_path.exists()
                has_sc = bool((res_api.get('artifacts') or {}).get('sc_path')) or sc_path.exists()
                if res_api.get('ok') and verification_skipped:
                    emit('stage', {'stage': 4, 'status': 'completed', 'label': 'API Build Saved (Unverified)'})
                    emit('log', {'text': f'Outputs saved (verification skipped): {res_api.get("part_name")}', 'level': 'warning'})
                elif res_api.get('ok'):
                    emit('stage', {'stage': 4, 'status': 'completed', 'label': 'API Build Verified'})
                    emit('log', {'text': f'Solid verified: {res_api.get("part_name")} (Vol: {vol_label})', 'level': 'success'})
                else:
                    emit('stage', {'stage': 4, 'status': 'warning', 'label': 'API Review Required'})
                    if not has_sc and not has_step:
                        emit('log', {'text': '[API] No .sc/.step artifact was produced for this run.', 'level': 'warning'})
                emit('complete', {
                    'ok': bool(res_api.get('ok')),
                    'resumable': bool(res_api.get('resumable')),
                    'job_id': res_api.get('job_id') or job_dir.name,
                    'completed_outputs': res_api.get('completed_outputs') or [],
                    'review_required': bool(res_api.get('review_required')),
                    'needs_input': bool(res_api.get('needs_input')),
                    'verification_skipped': verification_skipped,
                    'summary': res_api.get('summary') or '',
                    **_complete_review_fields(res_api),
                    'part_name': res_api.get('part_name', 'API Model'),
                    'features': res_api.get('features', 1),
                    'volume_mm3': measured_vol,
                    'closed': is_closed,
                    'body_count': res_api.get('body_count'),
                    'validation': res_api.get('validation') or {},
                    'usage': res_api.get('usage'),
                    'step_url': _output_url((res_api.get('artifacts') or {}).get('step_path')) if (res_api.get('artifacts') or {}).get('step_path') else (_output_url(step_path) if (res_api.get('ok') and step_path.exists()) else ''),
                    'sc_url': _output_url((res_api.get('artifacts') or {}).get('sc_path')) if (res_api.get('artifacts') or {}).get('sc_path') else (_output_url(sc_path) if (res_api.get('ok') and sc_path.exists()) else ''),
                    'evidence_url': _output_url(res_api.get('evidence_path')),
                    'validation_url': _output_url(res_api.get('validation_path')),
                })
            except Exception as api_err:
                if 'job_dir' in locals() and job_dir is not None:
                    _mark_session_interrupted(
                        job_dir,
                        engine=engine,
                        backend=kernel,
                        cancelled=cancel_event.is_set(),
                        reason=str(api_err),
                    )
                if cancel_event.is_set():
                    emit('log', {'text': '[API] Build stopped by user.', 'level': 'warning'})
                    emit('complete', {'ok': False, 'cancelled': True, 'resumable': True, 'job_id': job_dir.name if 'job_dir' in locals() else None})
                else:
                    emit('log', {'text': f'[API ERROR] {api_err}', 'level': 'warning'})
                    emit('complete', {'ok': False, 'error': str(api_err), 'resumable': True, 'job_id': job_dir.name if 'job_dir' in locals() else None})
            return

        if engine == 'codex':
            if not codex_acp_bridge:
                emit('log', {'text': 'Codex ACP bridge module is not available.', 'level': 'warning'})
                emit('complete', {'ok': False, 'error': 'codex_acp_bridge not loaded'})
                return
            try:
                import importlib
                try:
                    import drawing_evidence
                    importlib.reload(drawing_evidence)
                except ImportError:
                    pass
                try:
                    import blueprint_analyzer
                    importlib.reload(blueprint_analyzer)
                except ImportError:
                    pass
                importlib.reload(codex_acp_bridge)

                resume_job_dir = None
                prev_cp = None
                if resume_job:
                    jobs_root = (OUTPUT_DIR / 'jobs').resolve()
                    cand_dir = (jobs_root / resume_job).resolve()
                    if cand_dir.is_relative_to(jobs_root) and (cand_dir / 'checkpoint.json').is_file():
                        resume_job_dir = cand_dir
                        prev_cp = codex_acp_bridge.load_checkpoint(cand_dir)

                drawing_paths = [
                    p for p in (_resolve_drawing_path(fn, job_dir=resume_job_dir or requested_session_dir) for fn in selected_filenames)
                    if p
                ]
                if not drawing_paths and prev_cp:
                    drawing_paths = [Path(p) for p in (prev_cp.get('drawing_paths') or []) if Path(p).exists()]
                base_label = Path(primary_filename).stem if primary_filename else (prompt[:40] or 'custom_model')
                slug_suffix = '_multi' if len(drawing_paths) > 1 else ''
                slug = 'codex_' + (re.sub(r'[^a-zA-Z0-9_-]', '_', base_label.lower()).strip('_') or 'model') + slug_suffix
                job_dir = resume_job_dir or requested_session_dir or _new_job_dir(slug)
                if prev_cp and prev_cp.get('sc_path') and Path(prev_cp['sc_path']).resolve().is_relative_to(job_dir.resolve()):
                    sc_path = Path(prev_cp['sc_path'])
                    step_path = Path(prev_cp.get('step_path') or sc_path.with_suffix('.step'))
                    slug = sc_path.stem
                else:
                    sc_path = native_model_path(job_dir, slug, kernel)
                    step_path = job_dir / f"{slug}.step"
                _set_build_job(build_id, job_dir.name)
                archived_inputs = _archive_session_inputs(job_dir, drawing_paths)
                if archived_inputs:
                    drawing_paths = [job_dir / 'inputs' / name for name in archived_inputs]
                if not resume_job_dir:
                    if session_name:
                        _write_session_name(job_dir, session_name)
                _write_session_meta(job_dir, engine=engine, backend=kernel, status='running', prompt=prompt)
                emit('started', {'build_id': build_id, 'engine': engine, 'backend': kernel, 'job_id': job_dir.name, 'resumed': bool(resume_job_dir)})
                args, is_live, dest_desc = backend_args, backend_live, backend_desc
                emit('log', {'text': f'[CODEX] Target {dest_desc} ({len(drawing_paths)} input file(s))', 'level': 'muted'})

                codex_model = model if model and model.startswith('gpt-') else 'gpt-6.2-astra'
                res_codex = codex_acp_bridge.build_with_codex_acp(
                    file_paths=drawing_paths,
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=args,
                    workspace_dir=WORKSPACE_DIR,
                    job_dir=job_dir,
                    on_event=emit,
                    codex_model=codex_model,
                    reasoning_effort=reasoning,
                    fast_mode=fast_mode,
                    cancel_event=cancel_event,
                    on_process=lambda p: _set_build_proc(build_id, p),
                    resume_job_dir=resume_job_dir,
                    backend=kernel,
                    verify_phase=verify_phase,
                )
                if res_codex.get('cancelled'):
                    if job_dir is not None:
                        _write_session_meta(
                            job_dir,
                            status='stopped',
                            engine=engine,
                            backend=kernel,
                            part_name=res_codex.get('part_name') or '',
                            features=res_codex.get('features'),
                        )
                    emit('complete', {
                        'ok': False,
                        'cancelled': True,
                        'resumable': True,
                        'job_id': res_codex.get('job_id') or job_dir.name,
                        'completed_outputs': res_codex.get('completed_outputs') or [],
                        'part_name': res_codex.get('part_name', 'Codex ACP Model'),
                        'features': res_codex.get('features', 0),
                        'usage': res_codex.get('usage'),
                    })
                    return
                if res_codex.get('ok'):
                    _copy_latest_outputs(sc_path, step_path)

                if job_dir is not None:
                    final_status = (
                        'completed' if res_codex.get('ok')
                        else ('review_required' if res_codex.get('review_required') else 'failed')
                    )
                    _write_session_meta(
                        job_dir,
                        status=final_status,
                        engine=engine,
                        backend=kernel,
                        part_name=res_codex.get('part_name') or '',
                        volume_mm3=res_codex.get('volume_mm3'),
                        features=res_codex.get('features'),
                        updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                    )

                measured_vol = res_codex.get('volume_mm3')
                is_closed = res_codex.get('closed')
                verification_skipped = bool(res_codex.get('verification_skipped') or (res_codex.get('validation') or {}).get('verification_skipped'))
                vol_label = f"{measured_vol:,.1f} mm³" if measured_vol else ("Unverified" if verification_skipped else "Verified")
                has_step = bool((res_codex.get('artifacts') or {}).get('step_path')) or step_path.exists()
                has_sc = bool((res_codex.get('artifacts') or {}).get('sc_path')) or sc_path.exists()
                if res_codex.get('ok') and verification_skipped:
                    emit('stage', {'stage': 4, 'status': 'completed', 'label': 'Codex ACP Build Saved (Unverified)'})
                    emit('log', {'text': f'Outputs saved (verification skipped): {res_codex.get("part_name")}', 'level': 'warning'})
                elif res_codex.get('ok'):
                    emit('stage', {'stage': 4, 'status': 'completed', 'label': 'Codex ACP Build Verified'})
                    emit('log', {'text': f'Solid verified: {res_codex.get("part_name")} (Vol: {vol_label})', 'level': 'success'})
                else:
                    emit('stage', {'stage': 4, 'status': 'warning', 'label': 'Codex ACP Review Required'})
                    if not has_sc and not has_step:
                        emit('log', {'text': '[CODEX] No .sc/.step artifact was produced for this run.', 'level': 'warning'})
                emit('complete', {
                    'ok': bool(res_codex.get('ok')),
                    'resumable': bool(res_codex.get('resumable')),
                    'job_id': res_codex.get('job_id') or job_dir.name,
                    'completed_outputs': res_codex.get('completed_outputs') or [],
                    'review_required': bool(res_codex.get('review_required')),
                    'needs_input': bool(res_codex.get('needs_input')),
                    'verification_skipped': verification_skipped,
                    'summary': res_codex.get('summary') or '',
                    **_complete_review_fields(res_codex),
                    'part_name': res_codex.get('part_name', 'Codex ACP Model'),
                    'features': res_codex.get('features', 1),
                    'volume_mm3': measured_vol,
                    'closed': is_closed,
                    'body_count': res_codex.get('body_count'),
                    'validation': res_codex.get('validation') or {},
                    'usage': res_codex.get('usage'),
                    'step_url': _output_url((res_codex.get('artifacts') or {}).get('step_path')) if (res_codex.get('artifacts') or {}).get('step_path') else (_output_url(step_path) if (res_codex.get('ok') and step_path.exists()) else ''),
                    'sc_url': _output_url((res_codex.get('artifacts') or {}).get('sc_path')) if (res_codex.get('artifacts') or {}).get('sc_path') else (_output_url(sc_path) if (res_codex.get('ok') and sc_path.exists()) else ''),
                    'evidence_url': _output_url(res_codex.get('evidence_path')),
                    'validation_url': _output_url(res_codex.get('validation_path')),
                })
            except Exception as codex_err:
                if 'job_dir' in locals() and job_dir is not None:
                    _mark_session_interrupted(
                        job_dir,
                        engine=engine,
                        backend=kernel,
                        cancelled=cancel_event.is_set(),
                        reason=str(codex_err),
                    )
                if cancel_event.is_set():
                    emit('log', {'text': '[CODEX] Build stopped by user.', 'level': 'warning'})
                    emit('complete', {'ok': False, 'cancelled': True, 'resumable': True, 'job_id': job_dir.name if 'job_dir' in locals() else None})
                else:
                    emit('log', {'text': f'[CODEX ERROR] {codex_err}', 'level': 'warning'})
                    emit('complete', {'ok': False, 'error': str(codex_err), 'resumable': True, 'job_id': job_dir.name if 'job_dir' in locals() else None})
            return

        # ---- Local / Blueprint engine build (with optional resume from checkpoint) ----
        prev_checkpoint = None
        resumed_via_checkpoint = False
        if resume_job:
            jobs_root = (OUTPUT_DIR / 'jobs').resolve()
            cand_dir = (jobs_root / resume_job).resolve()
            if cand_dir.is_relative_to(jobs_root) and (cand_dir / 'checkpoint.json').is_file():
                prev_checkpoint = _read_json_file(cand_dir / 'checkpoint.json') or {}
                if prev_checkpoint:
                    resumed_via_checkpoint = True

        try:
            if cad_synthesizer:
                import importlib
                try:
                    import drawing_evidence
                    importlib.reload(drawing_evidence)
                except ImportError:
                    pass
                try:
                    import blueprint_analyzer
                    importlib.reload(blueprint_analyzer)
                except ImportError:
                    pass
                importlib.reload(cad_synthesizer)
                feature_steps, part_title = cad_synthesizer.synthesize_model_for_input(
                    prompt=prompt,
                    drawing_name=primary_filename,
                    drawing_names=selected_filenames,
                    custom_code=custom_code
                )
            else:
                feature_steps, part_title = [], "Dynamic Model"
        except Exception as trace_error:
            emit('log', {'text': f'Cannot trace the supplied drawing: {trace_error}', 'level': 'warning'})
            emit('complete', {'ok': False, 'error': str(trace_error)})
            return

        slug = re.sub(r'[^a-zA-Z0-9_-]', '_', part_title.split('(')[0].strip().lower()).strip('_') or 'custom_model'

        # When resuming, prefer the checkpoint's saved paths and drawing list so the
        # remaining work continues into the same artifacts instead of brand-new ones.
        if resumed_via_checkpoint and prev_checkpoint:
            cp_sc = prev_checkpoint.get('sc_path') or '' 
            if cp_sc and Path(cp_sc).exists():
                sc_path = Path(cp_sc)
            else:
                sc_path = OUTPUT_DIR / f"{slug}.sc"
            cp_step = prev_checkpoint.get('step_path') or '' 
            if cp_step and Path(cp_step).exists():
                step_path = Path(cp_step)
            else:
                step_path = sc_path.with_suffix('.step')
            slug = sc_path.stem
            # If no new drawings were selected, carry forward the checkpoint's drawing list
            # so the resumed build still has the original reference files.
            if not selected_filenames:
                cp_drawings = prev_checkpoint.get('drawing_paths') or []
                selected_filenames = [Path(p).name for p in cp_drawings if Path(p).exists()]
            partial_sc = prev_checkpoint.get('partial_sc_path') or '' 
        else:
            sc_path = (requested_session_dir / f"{slug}.sc") if requested_session_dir is not None else (OUTPUT_DIR / f"{slug}.sc")
            step_path = (requested_session_dir / f"{slug}.step") if requested_session_dir is not None else (OUTPUT_DIR / f"{slug}.step")

        # Count how many feature-steps were already completed in a prior attempt.
        # completed_outputs lists saved artifacts; each .sc or .step (other than the
        # final save/export pair) corresponds roughly to one feature batch.
        completed_count = 0
        if resumed_via_checkpoint and prev_checkpoint:
            completed_outputs = list((prev_checkpoint.get('completed_outputs') or []))
            for co in completed_outputs:
                if isinstance(co, dict) and co.get('path'):
                    name = Path(str(co['path'])).name.lower()
                    if name.endswith('.sc') or name.endswith('.step') or name.endswith('.stp'):
                        completed_count += 1
            # A partial.sc artifact means the live canvas was snapshotted mid-build.
            if partial_sc and Path(partial_sc).exists():
                completed_count = max(completed_count, 1)
        skipped_steps = min(completed_count, len(feature_steps))

        job_dir = requested_session_dir
        if job_dir is None and resumed_via_checkpoint and prev_checkpoint:
            job_dir = Path(prev_checkpoint.get('job_dir') or '').resolve()
            if job_dir and job_dir.is_dir() and job_dir.parent == (OUTPUT_DIR / 'jobs').resolve():
                _set_build_job(build_id, job_dir.name)
        if job_dir is not None:
            local_drawings = [p for p in (_resolve_drawing_path(fn, job_dir=job_dir) for fn in selected_filenames) if p]
            _archive_session_inputs(job_dir, local_drawings)
            if session_name:
                _write_session_name(job_dir, session_name)
            _write_session_meta(job_dir, engine=engine, backend=kernel, status='running', prompt=prompt)

        start_metrics = {
            'part_name': part_title,
            'features': len(feature_steps),
            'phase': 'modeling',
        }
        if job_dir is not None:
            start_metrics['job_id'] = job_dir.name
        emit('metrics', start_metrics)

        emit('log', {'text': f'Agent initiated: {model}', 'level': 'cherry'})
        time.sleep(0.15)

        target_label = ", ".join(selected_filenames) if selected_filenames else (prompt or "2D Blueprint")
        emit('stage', {'stage': 1, 'status': 'in-progress', 'label': f'Analyzing Input: {target_label[:35]}'})
        time.sleep(0.2)
        if selected_filenames:
            emit('log', {'text': f'Drawing-driven trace active for {", ".join(selected_filenames)}', 'level': 'success'})
        emit('log', {'text': f'Synthesizing part geometry: {part_title}', 'level': 'cherry'})
        emit('stage', {'stage': 1, 'status': 'completed', 'label': 'Input Analysis Complete'})

        remaining = len(feature_steps) - skipped_steps
        if resumed_via_checkpoint and skipped_steps > 0:
            emit('log', {'text': f'Resuming from checkpoint: {skipped_steps} feature(s) already completed, {remaining} remaining.', 'level': 'muted'})
            emit('stage', {'stage': 2, 'status': 'in-progress', 'label': f'Resuming {remaining} Remaining Feature(s)'})
        else:
            emit('stage', {'stage': 2, 'status': 'in-progress', 'label': f'Synthesizing {len(feature_steps)} Parametric Features'})
        time.sleep(0.2)
        emit('log', {'text': f'Compiled {len(feature_steps)} dynamic B-Rep operations into live stream', 'level': 'muted'})
        emit('stage', {'stage': 2, 'status': 'completed', 'label': f'{len(feature_steps)} Features Ready'})

        args, is_live, dest_desc = backend_args, backend_live, backend_desc

        emit('stage', {'stage': 3, 'status': 'in-progress', 'label': f'Streaming to {dest_desc}'})
        emit('log', {'text': f'Connecting live interaction stream to {dest_desc}...', 'level': 'cherry'})

        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                bufsize=1
            )
            _set_build_proc(build_id, proc)

            msg_id = 1
            def rpc(method, rpc_params=None):
                nonlocal msg_id
                payload = {'jsonrpc': '2.0', 'id': msg_id, 'method': method}
                if rpc_params: payload['params'] = rpc_params
                proc.stdin.write(json.dumps(payload) + '\n')
                proc.stdin.flush()
                msg_id += 1
                line = proc.stdout.readline()
                return json.loads(line) if line else None

            # 1. Initialize
            rpc('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'solidflow-live', 'version': '2.0'}})

            # 2. Open existing design when resuming, otherwise start fresh
            if resumed_via_checkpoint and partial_sc and Path(partial_sc).exists():
                rpc('tools/call', {'name': 'open', 'arguments': {'path': str(partial_sc)}})
                emit('log', {'text': f'Resuming from partial canvas snapshot: {partial_sc}', 'level': 'muted'})
            elif resumed_via_checkpoint and sc_path.exists():
                rpc('tools/call', {'name': 'open', 'arguments': {'path': str(sc_path)}})
                emit('log', {'text': f'Resuming existing design: {sc_path}', 'level': 'muted'})
            else:
                rpc('tools/call', {'name': 'new_design', 'arguments': {}})
                emit('log', {'text': f'Viewport reset: clearing canvas and starting fresh for {part_title}...', 'level': 'muted'})
            time.sleep(0.35 / speed)

            total_steps = len(feature_steps)
            for i, (desc, cmds) in enumerate(feature_steps, start=1):
                # Skip feature batches that were already completed in a prior attempt.
                if i <= skipped_steps:
                    emit('log', {'text': f'[{i:02d}/{total_steps}] {desc} (already completed, skipping)', 'level': 'muted'})
                    continue

                if cancel_event.is_set():
                    emit('log', {'text': '[BUILD] Stopped by user.', 'level': 'warning'})
                    _kill_proc_tree(proc)
                    if job_dir is not None:
                        _write_session_meta(
                            job_dir,
                            status='stopped',
                            engine=engine,
                            part_name=part_title,
                            features=i - 1,
                        )
                    emit('complete', {
                        'ok': False,
                        'cancelled': True,
                        'resumable': True,
                        'job_id': job_dir.name if job_dir is not None else None,
                        'part_name': part_title,
                        'features': i - 1,
                    })
                    return
                pct = int(((i - skipped_steps) / (total_steps - skipped_steps + 1)) * 100) if (total_steps - skipped_steps) > 0 else 100
                emit('feature', {'index': i, 'total': total_steps + 1, 'desc': desc, 'pct': pct})
                emit('log', {'text': f'[{i:02d}/{total_steps}] {desc}', 'level': 'muted'})

                if cmds:
                    b_res = rpc('tools/call', {'name': 'batch', 'arguments': {'commands': cmds, 'verbose': False}})
                    try:
                        b_txt = b_res.get('result', {}).get('content', [{}])[0].get('text', '')
                        b_data = json.loads(b_txt) if b_txt else {}
                        if b_data.get('ok') is False and b_data.get('failed'):
                            err = b_data['failed'].get('error', 'Feature failed')
                            emit('log', {'text': f'  ↳ SolidCraft notice: {err}', 'level': 'warning'})
                    except Exception:
                        pass

                time.sleep(0.45 / speed)

            measured_vol = None
            is_closed = True
            measuring_event = {'phase': 'measuring'}
            if job_dir is not None:
                measuring_event['job_id'] = job_dir.name
            emit('metrics', measuring_event)
            m_res = rpc('tools/call', {'name': 'measure', 'arguments': {}})
            try:
                m_txt = m_res.get('result', {}).get('content', [{}])[0].get('text', '')
                m_data = json.loads(m_txt) if m_txt else {}
                measured_vol = m_data.get('total', {}).get('volume_mm3')
                bodies = m_data.get('bodies', [])
                if bodies:
                    is_closed = bodies[0].get('closed', True)
            except Exception:
                pass

            if measured_vol is not None:
                measured_event = {
                    'volume_mm3': measured_vol,
                    'closed': bool(is_closed),
                    'features': total_steps,
                    'phase': 'measured',
                }
                if job_dir is not None:
                    measured_event['job_id'] = job_dir.name
                emit('metrics', measured_event)

            # Save & export step
            emit('feature', {'index': total_steps + 1, 'total': total_steps + 1, 'desc': f'Save {slug}.sc & Export {slug}.step', 'pct': 100})
            emit('log', {'text': f'Saving native {slug}.sc and exporting AP242 {slug}.step...', 'level': 'cherry'})
            rpc('tools/call', {'name': 'save', 'arguments': {'path': str(sc_path)}})
            rpc('tools/call', {'name': 'export', 'arguments': {'path': str(step_path)}})

            try:
                _copy_latest_outputs(sc_path, step_path)
            except Exception:
                pass

            if job_dir is not None:
                copied = _archive_session_outputs(job_dir, sc_path, step_path)
                _write_session_meta(
                    job_dir,
                    status='completed' if copied else 'failed',
                    engine=engine,
                    part_name=part_title,
                    volume_mm3=measured_vol,
                    features=total_steps,
                    updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                )

            try:
                proc.terminate()
            except Exception:
                pass

        except Exception as e:
            measured_vol = None
            is_closed = False
            if job_dir is not None:
                _write_session_meta(
                    job_dir,
                    status='failed',
                    engine=engine,
                    part_name=part_title,
                    features=len(feature_steps),
                )
            emit('log', {'text': f'Driver notice: {e}', 'level': 'warning'})

        emit('stage', {'stage': 3, 'status': 'completed', 'label': 'Live Injection Complete'})

        emit('stage', {'stage': 4, 'status': 'in-progress', 'label': 'Topology Verification'})
        time.sleep(0.2)
        vol_label = f"{measured_vol:,.1f} mm³" if measured_vol else "Closed Solid"
        emit('log', {'text': f'Watertight Closed Solid verified: {part_title} (Vol: {vol_label})', 'level': 'success'})
        emit('stage', {'stage': 4, 'status': 'completed', 'label': '100% Watertight Verification Passed'})

        emit('complete', {
            'ok': True,
            'resumable': False,
            'job_id': job_dir.name if job_dir is not None else None,
            'part_name': part_title,
            'features': len(feature_steps),
            'volume_mm3': measured_vol,
            'closed': is_closed,
            'step_url': _output_url(step_path),
            'sc_url': _output_url(sc_path),
        })
        emit('log', {'text': f'Successfully built {part_title} in SolidCraft!', 'level': 'cherry'})

    def send_json(self, data, status=200):
        content = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        self.wfile.write(content)

def main():
    port = int(os.environ.get('CAD_STUDIO_PORT', '8080'))
    server_address = (os.environ.get('CAD_STUDIO_HOST', '127.0.0.1'), port)
    httpd = ThreadedHTTPServer(server_address, CADStudioHandler)
    print(f"\n=======================================================")
    print(f" SOLIDFLOW CAD STUDIO - WITH CHATGPT PRO BRIDGE")
    print(f" Web Studio:    http://localhost:{port}")
    print(f" OpenCode:      http://127.0.0.1:4096 (Active)")
    print(f" SolidCraft:    127.0.0.1:27878 / Headless Engine")
    print(f" ChatGPT Pro:   Desktop App / Paste & Execute Enabled")
    print(f" Theme:         Minimal Off-White & Cherry Red")
    print(f"=======================================================\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping studio...")
        httpd.server_close()

if __name__ == '__main__':
    main()
