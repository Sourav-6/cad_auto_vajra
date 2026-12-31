"""Session workspace, metadata, artifact archiving, and clarification summaries."""

import json
import re
import shutil
import time
import urllib.parse
from pathlib import Path

from . import builds, config, kernels


def _jobs_dir():
    return Path(config.server_attr('JOBS_DIR', config.JOBS_DIR))


def _output_dir():
    return Path(config.server_attr('OUTPUT_DIR', config.OUTPUT_DIR))


def _uploads_dir():
    return Path(config.server_attr('UPLOADS_DIR', config.UPLOADS_DIR))


def _workspace_dir():
    return Path(config.server_attr('WORKSPACE_DIR', config.WORKSPACE_DIR))


def _resolve_drawing_path(filename, job_dir=None):
    """Find an input drawing file scoped strictly to the current job folder, uploads, or workspace root."""
    if not filename:
        return None
    uploads_dir = _uploads_dir().resolve()
    workspace_dir = _workspace_dir().resolve()

    name_only = Path(str(filename)).name
    candidates = []
    if job_dir:
        j_res = Path(job_dir).resolve()
        candidates.append((j_res, j_res / 'inputs' / name_only))
        candidates.append((j_res, j_res / name_only))
    candidates.extend([
        (uploads_dir, uploads_dir / str(filename)),
        (uploads_dir, uploads_dir / name_only),
        (workspace_dir, workspace_dir / name_only),
    ])
    for root, cand in candidates:
        try:
            resolved = cand.resolve()
            if not resolved.is_relative_to(root):
                continue
            if resolved.is_file():
                return resolved
        except OSError:
            continue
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
    output_dir = _output_dir()
    try:
        if sc_path and Path(sc_path).exists():
            native_suffix = Path(sc_path).suffix.lower() or '.sc'
            shutil.copyfile(str(sc_path), str(output_dir / ('latest_model' + native_suffix)))
        if step_path and Path(step_path).exists():
            shutil.copyfile(str(step_path), str(output_dir / 'latest_model.step'))
    except Exception:
        pass


def _output_url(path):
    """Return a browser URL for a file under output/, or an empty string."""
    if not path:
        return ''
    try:
        rel = Path(path).resolve().relative_to(_output_dir().resolve())
    except (OSError, ValueError):
        return ''
    return '/output/' + rel.as_posix()


def _new_job_dir(slug, jobs_root=None):
    import uuid
    root = Path(jobs_root) if jobs_root is not None else _jobs_dir()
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


def _create_session(name, engine='', jobs_root=None, backend='', user_id=None):
    """Create a real job folder immediately so + New can show a tab."""
    clean = re.sub(r'\s+', ' ', str(name or '')).strip()[:80] or 'Untitled session'
    engine_name = str(engine or '').strip().lower()
    if engine_name not in ('api', 'codex', 'blueprint', 'local'):
        engine_name = ''
    try:
        kernel_name = kernels.normalize_kernel(backend)
    except ValueError:
        kernel_name = config.DEFAULT_KERNEL
    job_dir = _new_job_dir(f"session_{_session_slug(clean)}", jobs_root=jobs_root)
    _write_session_meta(
        job_dir,
        name=clean,
        status='new',
        engine=engine_name or None,
        backend=kernel_name,
    )
    if user_id is not None:
        from . import appwrite as _aw_mod, appwrite_db as _db_mod
        try:
            _db_mod.upsert_working_session(
                job_id=job_dir.name,
                user_id=str(user_id),
                session_name=clean,
                engine=engine_name,
                kernel=kernel_name,
                status='new',
            )
        except _aw_mod.AppwriteError:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        except Exception:
            pass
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
    bridge = config.codex_acp_bridge
    if bridge and hasattr(bridge, 'clean_bridge_text'):
        return bridge.clean_bridge_text(value)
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
        '.sldasm': 0,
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
        if lower in ('session.json', 'interactions.json'):
            continue
        kind = next((ext for ext in config.SESSION_FILE_EXTS if lower.endswith(ext)), '')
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

    def _generic_review_line(line: str) -> bool:
        s = str(line or '').strip().lower()
        return s in {
            'no .sldprt/.step artifact was produced for this run.',
            'no .sldasm/.step artifact was produced for this run.',
            'no .sc/.step artifact was produced for this run.',
            'model saved but not verified.',
        } or 'no .sldprt/.step artifact was produced' in s or 'no .sldasm/.step artifact was produced' in s or 'no .sc/.step artifact was produced' in s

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

    clarification = _clean_review_text(validation.get('clarification') or '').strip()
    if not clarification and (needs_input or status == 'review_required' or review_items):
        if review_summary and review_items:
            lines = [review_summary]
            for i, it in enumerate(review_items[:6], 1):
                label = str(it.get('item') or f'Item {i}').strip()
                issue = str(it.get('issue') or '').strip()
                action = str(it.get('action') or '').strip()
                msg = f"{i}. {label}"
                if issue:
                    msg += f" — {issue}"
                if action:
                    msg += f" (Confirm/provide: {action})"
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
    if backend not in config.KERNELS:
        backend = config.DEFAULT_KERNEL

    drawing_sizes = {
        Path(str(doc.get('name') or '')).name: int(doc.get('size_bytes') or 0)
        for doc in (evidence.get('documents') or [])
        if doc.get('name') and doc.get('size_bytes')
    }
    for f in input_files:
        if f.get('name') and f.get('size_bytes'):
            drawing_sizes[f['name']] = int(f['size_bytes'])

    step_out = next((o for o in outputs if o.get('kind') in ('step', 'stp')), None)
    sc_out = next((o for o in outputs if o.get('kind') in ('sc', 'sldprt', 'sldasm')), None)
    val_req = validation.get('requirements') if isinstance(validation.get('requirements'), dict) else {}
    val_snapshot = {
        'ok': validation.get('ok'),
        'closed': validation.get('closed'),
        'body_count': validation.get('body_count'),
        'volume_mm3': validation.get('volume_mm3', meta.get('volume_mm3', checkpoint.get('volume_mm3'))),
        'verification_skipped': bool(validation.get('verification_skipped')),
        'review_required': bool(validation.get('review_required')),
        'needs_input': bool(validation.get('needs_input')),
        'findings': findings[:8],
        'checks': [c for c in (validation.get('checks') or []) if isinstance(c, dict)][:16],
        'requirements': {
            'total': val_req.get('total', 0),
            'passed': val_req.get('passed', 0),
            'failed': val_req.get('failed', 0),
            'unchecked': val_req.get('unchecked', 0),
            'items': [it for it in (val_req.get('items') or []) if isinstance(it, dict)][:20],
        },
        'plan': [p for p in (validation.get('plan') or []) if isinstance(p, (dict, str))][:12],
        'artifacts': {
            **(validation.get('artifacts') if isinstance(validation.get('artifacts'), dict) else {}),
            'sc_path': sc_out['url'] if sc_out else '',
            'step_path': step_out['url'] if step_out else '',
        },
    }

    target_vol = meta.get('target_volume_mm3')
    if target_vol is None:
        for chk in val_snapshot['checks']:
            if chk.get('expected_mm3') is not None:
                target_vol = chk.get('expected_mm3')
                break

    from . import history as _history_mod
    interaction_count = len(_history_mod.load_interactions(job_dir))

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
        'target_volume_mm3': target_vol,
        'features': meta.get('features', checkpoint.get('features')),
        'closed': val_snapshot['closed'],
        'body_count': val_snapshot['body_count'],
        'resumable': bool(checkpoint) and status in ('stopped', 'failed', 'timed_out', 'review_required'),
        'needs_input': needs_input,
        'clarification': clarification,
        'review_summary': review_summary[:1000],
        'review_items': review_items[:10],
        'findings': findings[:6],
        'validation': val_snapshot,
        'sc_url': sc_out['url'] if sc_out else '',
        'step_url': step_out['url'] if step_out else '',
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
        'interaction_count': interaction_count,
    }


def _scan_sessions(limit=50, jobs_root=None, active_ids=None, user_id=None, is_admin=True, raise_on_db_error=False):
    """Return build sessions newest first, one per output/jobs/<job_id> folder.

    When user_id is provided and is_admin is False, returns only active sessions
    owned by that user in Appwrite Databases (leaving legacy folders admin-only).
    """
    root = Path(jobs_root) if jobs_root is not None else _jobs_dir()
    if active_ids is None:
        active_ids = builds._active_job_ids()
    sessions = []
    if not root.is_dir():
        return sessions

    ws_by_job = {}
    if user_id is not None or is_admin:
        from . import appwrite as _aw_mod, appwrite_db as _db_mod
        try:
            if jobs_root is None:
                for row in _db_mod.list_working_sessions(
                    user_id=None if is_admin else str(user_id),
                    include_deleted=False,
                    limit=500,
                ):
                    ws_by_job[row['job_id']] = row
        except _aw_mod.AppwriteError:
            if raise_on_db_error:
                raise
            ws_by_job = {}
        except Exception:
            ws_by_job = {}

    def _mtime(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    job_dirs = [d for d in root.iterdir() if d.is_dir() and not d.is_symlink()]
    job_dirs.sort(key=_mtime, reverse=True)
    lim = max(0, int(limit))
    for job_dir in job_dirs:
        if len(sessions) >= lim:
            break
        ws_row = ws_by_job.get(job_dir.name)
        if user_id is not None and not is_admin:
            if not ws_row or ws_row.get('user_id') != str(user_id):
                continue
        try:
            item = _session_summary(job_dir, active_ids)
            if ws_row:
                item['total_tokens'] = int(ws_row.get('total_tokens') or 0)
                item['run_count'] = int(ws_row.get('run_count') or 0)
                item['owner_username'] = ws_row.get('username') or ''
            sessions.append(item)
        except OSError:
            continue
    return sessions


def _resolve_session_dir(job_id, jobs_root=None):
    """Resolve a session id to its job folder, refusing traversal and symlinks."""
    job_id = str(job_id or '').strip()
    if not config.SESSION_ID_RE.fullmatch(job_id):
        return None
    root = (Path(jobs_root) if jobs_root is not None else _jobs_dir()).resolve()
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
    if job_id in builds._active_job_ids():
        return {'ok': False, 'error': 'Session is running; stop the build first'}
    try:
        removed_files = sum(1 for path in target.rglob('*') if path.is_file())
        shutil.rmtree(target)
    except OSError as exc:
        return {'ok': False, 'error': str(exc)}
    if jobs_root is None:
        try:
            from . import appwrite_db as _db_mod
            _db_mod.soft_delete_working_session(job_id)
        except Exception:
            pass
    return {'ok': True, 'job_id': job_id, 'removed_files': removed_files}


def approve_session(job_id, user=None):
    """Mark a review-required session as user-approved and completed."""
    target = _resolve_session_dir(job_id)
    if target is None:
        return 404, {'ok': False, 'error': 'Unknown session'}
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
            cp['review_approved'] = True
            cp['updated_at'] = now_str
            cp_path.write_text(json.dumps(cp, indent=2, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass
    from . import history as _history_mod
    summary = _session_summary(target)
    _history_mod.append_interaction(
        target,
        'review_approved',
        engine=summary.get('engine', ''),
        model=summary.get('model', ''),
        status='completed',
        title='Approved model review & marked Completed',
        metrics={
            k: v
            for k, v in (
                ('volume_mm3', summary.get('volume_mm3')),
                ('target_volume_mm3', summary.get('target_volume_mm3')),
                ('closed', summary.get('closed')),
                ('body_count', summary.get('body_count')),
                ('features', summary.get('features')),
            )
            if v is not None
        } or None,
    )
    summary['interaction_count'] = len(_history_mod.load_interactions(target))
    try:
        from . import appwrite_db as _db_mod
        if _db_mod.get_working_session(job_id):
            _db_mod.upsert_working_session(job_id=job_id, status='completed')
        snap = _history_mod._snapshot_job_work_files(target)
        _db_mod.record_work_detail(
            idempotency_key=f'approve_{now_str}:{job_id}',
            job_id=job_id,
            user_id=user['id'] if user else None,
            username=(user or {}).get('username', ''),
            display_name=(user or {}).get('display_name', ''),
            session_name=summary.get('title') or job_id,
            event_type='approve',
            engine=summary.get('engine', ''),
            kernel=summary.get('backend', 'solidcraft'),
            model=summary.get('model', ''),
            status='approved',
            part_name=summary.get('part_name', ''),
            prompt_text=summary.get('prompt', ''),
            drawings=snap['drawings'],
            outputs=snap['outputs'],
            metrics={
                k: v for k, v in (
                    ('volume_mm3', summary.get('volume_mm3')),
                    ('target_volume_mm3', summary.get('target_volume_mm3')),
                    ('closed', summary.get('closed')),
                    ('body_count', summary.get('body_count')),
                    ('features', summary.get('features')),
                ) if v is not None
            },
            validation_summary='User approved review & marked completed.',
            findings=snap['findings'],
            interactions=snap['interactions'],
        )
    except Exception:
        pass
    return 200, {'ok': True, 'job_id': job_id, 'status': 'completed', 'session': summary}


def resumable_jobs_payload():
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
    return {'ok': True, 'jobs': items[:8]}
