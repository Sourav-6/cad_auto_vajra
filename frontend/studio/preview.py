"""PDF rasterization, 3D model thumbnail rendering, uploads, and blueprint analysis."""

import base64
import importlib
import json
import os
import re
import subprocess
import time
import urllib.parse
import uuid
from pathlib import Path

from . import config, kernels, sessions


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
    uploads_dir = sessions._uploads_dir()
    output_dir = sessions._output_dir()
    raw = urllib.parse.unquote(str(file_param or '').strip()).split('?', 1)[0]
    if not raw:
        return None
    if raw.lower().endswith('.pdf.png'):
        raw = raw[:-4]
    if not raw.lower().endswith('.pdf'):
        return None

    candidates = []
    rel = raw.lstrip('/')
    uploads_resolved = uploads_dir.resolve()
    output_resolved = output_dir.resolve()

    if rel.startswith('uploads/'):
        candidates.append((uploads_resolved, uploads_dir / rel[len('uploads/'):]))
    elif rel.startswith('output/'):
        candidates.append((output_resolved, output_dir / rel[len('output/'):]))
    else:
        job_dir = sessions._resolve_session_dir(job_id) if job_id else None
        if job_dir is not None:
            candidates.append((output_resolved, job_dir / 'inputs' / Path(rel).name))
        candidates.append((uploads_resolved, uploads_dir / Path(rel).name))

    for root_dir, cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.is_relative_to(root_dir) and resolved.is_file() and resolved.suffix.lower() == '.pdf':
                return resolved
        except OSError:
            continue
    return None


def process_uploads(req):
    uploads_dir = sessions._uploads_dir()
    files = req.get('files', [])
    upload_session_id = str(req.get('session_id') or '').strip()
    upload_session_dir = sessions._resolve_session_dir(upload_session_id) if upload_session_id else None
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
            if len(raw_bytes) > config.pdf_cad.MAX_PDF_BYTES:
                raise ValueError('File exceeds 20 MB.')
            if name.lower().endswith('.pdf') and not raw_bytes.startswith(b'%PDF-'):
                raise ValueError('Invalid PDF header.')
            if (uploads_dir / name).exists():
                name = f'{Path(name).stem[:80]}_{uuid.uuid4().hex[:8]}{Path(name).suffix}'
            dest = uploads_dir / name
            with open(dest, 'wb') as out_f:
                out_f.write(raw_bytes)

            preview_url = f'/uploads/{name}'
            if name.lower().endswith('.pdf'):
                try:
                    import fitz
                    with fitz.open(str(dest)) as doc:
                        if len(doc) > 0:
                            pix = _render_pdf_page_pixmap(doc[0], target_long_px=4400)
                            png_name = f"{name}.png"
                            pix.save(str(uploads_dir / png_name))
                            preview_url = f'/uploads/{png_name}'
                except Exception as pe:
                    print(f"Notice: PDF preview rendering: {pe}")

            if upload_session_dir is not None:
                sessions._archive_session_inputs(upload_session_dir, [dest])

            detected_title = "Engineering Drawing"
            feature_count = 0
            details = {}
            if config.cad_synthesizer:
                try:
                    import blueprint_analyzer
                    importlib.reload(blueprint_analyzer)
                    _, text, target_vol, problem_id, callout_numbers = blueprint_analyzer.extract_drawing_data(dest)
                    steps, detected_title, _meta = blueprint_analyzer.analyze_and_synthesize(dest)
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

    return (200 if saved else 400), {'ok': bool(saved), 'saved': saved, 'error': '; '.join(errors) if errors else None}


def analyze_drawing(query=""):
    uploads_dir = sessions._uploads_dir()
    workspace_dir = sessions._workspace_dir()
    params = urllib.parse.parse_qs(query)
    filename = params.get('filename', [''])[0]
    job_id = str(params.get('job_id', [''])[0] or '').strip()
    job_dir = sessions._resolve_session_dir(job_id) if job_id else None
    if not filename:
        recent_files = sorted(uploads_dir.glob('*.*'), key=lambda p: p.stat().st_mtime, reverse=True)
        recent_files = [f for f in recent_files if f.suffix.lower() in ['.pdf', '.png', '.jpg', '.jpeg', '.dxf'] and not f.name.endswith('.pdf.png')]
        if recent_files:
            filename = recent_files[0].name

    if Path(filename).suffix.lower() not in ('.pdf', '.png', '.jpg', '.jpeg', '.dxf'):
        return {'ok': False, 'error': 'Unsupported drawing file type'}
    target = (uploads_dir / filename).resolve()
    if not target.is_relative_to(uploads_dir.resolve()):
        return {'ok': False, 'error': 'Invalid filename'}
    if not target.exists() and job_dir is not None:
        resolved = sessions._resolve_drawing_path(filename, job_dir=job_dir)
        if resolved is not None:
            target = resolved
    if not target.exists():
        return {'ok': False, 'error': f'File not found: {Path(filename).name}'}

    try:
        import blueprint_analyzer
        importlib.reload(blueprint_analyzer)
        _, text, target_vol, problem_id, callout_numbers = blueprint_analyzer.extract_drawing_data(target)
        steps, title, meta = blueprint_analyzer.analyze_and_synthesize(target)
        bp_units = 'IPS' if 'inch' in text.lower() or 'ips' in text.lower() else 'MMGS'
        if job_dir is not None:
            bp_meta = {
                'filename': filename,
                'title': title,
                'units': bp_units,
                'target_volume_mm3': target_vol,
                'callouts': list(callout_numbers or [])[:24],
                'features': [str(s[0]) for s in (steps or [])][:12],
                'analyzed_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
            }
            meta_kwargs = {'blueprint_analysis': bp_meta}
            if target_vol is not None:
                meta_kwargs['target_volume_mm3'] = target_vol
            sessions._write_session_meta(job_dir, **meta_kwargs)

        intent = []
        for line in text.splitlines():
            l = line.strip()
            if any(k in l.lower() for k in ['origin', 'symmetric', 'defined', 'fillet', 'round', 'chamfer', 'hint']):
                intent.append(l)

        active_config = None
        config_match = re.search(r'(?:current configuration|config\s*([a-d0-9]+))', text, re.I)
        if config_match:
            active_config = config_match.group(0).strip()

        return {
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
        }
    except Exception as e:
        return {'ok': False, 'error': str(e)}


def render_preview_3d_png(query=""):
    output_dir = sessions._output_dir()
    params = urllib.parse.parse_qs(query)
    job_id = str(params.get('job_id', [''])[0] or '').strip()
    sc_param = str(params.get('sc', [''])[0] or '').strip()
    view = str(params.get('view', ['iso'])[0] or 'iso').strip().lower()
    if view not in ('iso', 'top', 'front', 'right', 'back', 'left', 'bottom'):
        view = 'iso'

    sc_file = None
    job_dir = sessions._resolve_session_dir(job_id) if job_id else None
    if sc_param:
        rel_sc = urllib.parse.unquote(sc_param).lstrip('/')
        if rel_sc.startswith('output/'):
            rel_sc = rel_sc[len('output/'):]
        cand = (output_dir / rel_sc).resolve()
        if cand.is_relative_to(output_dir.resolve()) and cand.is_file() and cand.suffix.lower() == '.sc':
            sc_file = cand
    if sc_file is None and job_dir is not None:
        cp = sessions._read_json_file(job_dir / 'checkpoint.json') or {}
        cp_sc = str(cp.get('sc_path') or '').strip()
        if cp_sc:
            cand = Path(cp_sc).resolve()
            if cand.is_relative_to(output_dir.resolve()) and cand.is_file() and cand.suffix.lower() == '.sc':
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
        return 404, {'ok': False, 'error': 'No .sc model found for 3D preview'}, {}

    cache_root = (job_dir / 'renders') if job_dir is not None else (output_dir / '_renders')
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
            sc_fn = config.server_attr('get_solidcraft_args', kernels.get_solidcraft_args)
            args, _, _ = sc_fn()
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
            cli_args = [cli_exe, 'mcp', '--headless']
            if os.environ.get('CAD_STUDIO_ALLOW_ANY_PATH', '').strip() == '1':
                cli_args.append('--allow-any-path')
            res = subprocess.run(
                cli_args,
                input=payload,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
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
            return 500, {'ok': False, 'error': f'3D preview render failed: {exc}'}, {}

        if png_bytes:
            try:
                cache_root.mkdir(parents=True, exist_ok=True)
                cache_file.write_bytes(png_bytes)
            except OSError:
                pass

    if not png_bytes:
        return 500, {'ok': False, 'error': 'SolidCraft did not return an image'}, {}

    return 200, png_bytes, {'Cache-Control': 'no-cache'}


def render_pdf_preview_png(query=""):
    params = urllib.parse.parse_qs(query)
    file_param = params.get('file', [''])[0]
    job_id = str(params.get('job_id', [''])[0] or '').strip()
    try:
        page_num = max(1, int(params.get('page', ['1'])[0] or 1))
    except (TypeError, ValueError):
        page_num = 1

    pdf_file = _resolve_pdf_file(file_param, job_id=job_id)
    if pdf_file is None or not pdf_file.is_file():
        return 404, {'ok': False, 'error': 'Source PDF file not found'}, {}

    has_crop = all(k in params for k in ('u0', 'v0', 'u1', 'v1'))
    try:
        import fitz
        with fitz.open(str(pdf_file)) as doc:
            if len(doc) < 1:
                return 400, {'ok': False, 'error': 'PDF has no pages'}, {}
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
        return 500, {'ok': False, 'error': f'PDF render failed: {exc}'}, {}

    return 200, png_bytes, {'Cache-Control': 'public, max-age=600', 'X-Pdf-Pages': str(page_count)}
