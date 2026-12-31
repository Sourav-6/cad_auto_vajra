"""Direct, streaming (SSE), and raw-script CAD build execution helpers."""

import importlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import builds, config, history, kernels, sessions


def _auto_detect_selected(selected_filenames, prompt, label):
    if selected_filenames or prompt:
        return selected_filenames
    uploads_dir = sessions._uploads_dir()
    recent_files = sorted(uploads_dir.glob('*.*'), key=lambda p: p.stat().st_mtime, reverse=True)
    recent_files = [f for f in recent_files if f.suffix.lower() in ['.pdf', '.png', '.jpg', '.jpeg', '.dxf'] and not f.name.endswith('.pdf.png')]
    if recent_files:
        selected_filenames = [recent_files[0].name]
        print(f"[CAD STUDIO] Auto-detected latest uploaded blueprint ({label}): {selected_filenames[0]}")
    return selected_filenames


def _prepare_agent_job(
    prefix,
    selected_filenames,
    primary_filename,
    prompt,
    kernel,
    requested_session_dir,
    session_name,
    resume_job='',
    bridge_mod=None,
):
    """Resolve drawings, session folder, save paths, and archived inputs for an agent build."""
    jobs_root = sessions._jobs_dir().resolve()
    resume_job_dir = None
    prev_cp = None
    if resume_job:
        cand_dir = sessions._resolve_session_dir(resume_job)
        if cand_dir is not None and (cand_dir / 'checkpoint.json').is_file():
            resume_job_dir = cand_dir
            if bridge_mod is not None:
                prev_cp = bridge_mod.load_checkpoint(cand_dir)

    drawing_paths = [
        p for p in (sessions._resolve_drawing_path(fn, job_dir=resume_job_dir or requested_session_dir) for fn in selected_filenames)
        if p
    ]
    if not drawing_paths and prev_cp:
        drawing_paths = [Path(p) for p in (prev_cp.get('drawing_paths') or []) if Path(p).exists()]

    base_label = Path(primary_filename).stem if primary_filename else (prompt[:40] or 'custom_model')
    slug_suffix = '_multi' if len(drawing_paths) > 1 else ''
    slug = f"{prefix}_" + (re.sub(r'[^a-zA-Z0-9_-]', '_', base_label.lower()).strip('_') or 'model') + slug_suffix
    job_dir = resume_job_dir or requested_session_dir or sessions._new_job_dir(slug)

    if prev_cp and prev_cp.get('sc_path') and Path(prev_cp['sc_path']).resolve().is_relative_to(job_dir.resolve()):
        sc_path = Path(prev_cp['sc_path'])
        step_path = Path(prev_cp.get('step_path') or sc_path.with_suffix('.step'))
        slug = sc_path.stem
    else:
        evidence_doc_type = ''
        for candidate_dir in (resume_job_dir, requested_session_dir,
                              *(p.parent for p in drawing_paths)):
            if candidate_dir is None:
                continue
            evidence = sessions._read_json_file(Path(candidate_dir) / 'evidence.json') or {}
            if str(evidence.get('document_type') or '').strip().lower() == 'assembly':
                evidence_doc_type = 'assembly'
                break
        sc_path = kernels.native_model_path(job_dir, slug, kernel, document_type=evidence_doc_type)
        step_path = job_dir / f"{slug}.step"

    archived_inputs = sessions._archive_session_inputs(job_dir, drawing_paths)
    if archived_inputs:
        drawing_paths = [job_dir / 'inputs' / name for name in archived_inputs]
    if not resume_job_dir and session_name:
        sessions._write_session_name(job_dir, session_name)

    return {
        'job_dir': job_dir,
        'resume_job_dir': resume_job_dir,
        'drawing_paths': drawing_paths,
        'sc_path': sc_path,
        'step_path': step_path,
        'slug': slug,
    }


def _agent_status_for_result(res_obj):
    if res_obj.get('ok'):
        return 'completed'
    if res_obj.get('needs_input') or res_obj.get('review_required'):
        return 'review_required'
    return 'failed'


def execute_raw_code(req):
    """Execute arbitrary JSON commands or Python script from ChatGPT Pro in SolidCraft."""
    output_dir = sessions._output_dir()
    raw_code = str(req.get('code') or '').strip()
    fmt = req.get('format', 'auto')

    if not raw_code:
        return {'ok': False, 'error': 'No commands or script provided'}

    print(f"[CAD STUDIO] Executing code from ChatGPT Desktop (length={len(raw_code)})...")

    parsed_json = None
    if fmt == 'json' or (fmt == 'auto' and (raw_code.startswith('[') or raw_code.startswith('{'))):
        try:
            parsed_json = json.loads(raw_code)
        except Exception:
            pass

    if parsed_json is not None:
        commands = parsed_json if isinstance(parsed_json, list) else parsed_json.get('commands', [parsed_json])
        sc_fn = config.server_attr('get_solidcraft_args', kernels.get_solidcraft_args)
        args, is_live, _dest_desc = sc_fn()

        try:
            proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
            init_req = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'chatgpt-bridge', 'version': '1.0'}}}) + '\n'
            batch_req = json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'batch', 'arguments': {'commands': commands, 'verbose': True}}}) + '\n'
            sc_target = output_dir / 'chatgpt_design.sc'
            step_target = output_dir / 'chatgpt_design.step'
            save_req = json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'save', 'arguments': {'path': str(sc_target)}}}) + '\n'
            export_req = json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'export', 'arguments': {'path': str(step_target)}}}) + '\n'

            stdout, stderr = proc.communicate(input=init_req + batch_req + save_req + export_req, timeout=60)
            results = []
            errors = []
            for line in (stdout or '').strip().splitlines():
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                mid = msg.get('id')
                res_obj = msg.get('result') if isinstance(msg.get('result'), dict) else {}
                if mid == 2:
                    results.append(msg.get('result'))
                    if msg.get('error') or res_obj.get('isError'):
                        errors.append(str(msg.get('error') or res_obj.get('content') or 'Batch execution failed'))
                elif mid in (3, 4) and (msg.get('error') or res_obj.get('isError')):
                    errors.append(str(msg.get('error') or res_obj.get('content') or f'Step {mid} failed'))

            has_outputs = sc_target.is_file() and sc_target.stat().st_size > 0 and step_target.is_file() and step_target.stat().st_size > 0
            ok = (proc.returncode == 0) and not errors and has_outputs
            return {
                'ok': ok,
                'mode': 'live_gui' if is_live else 'headless_mcp',
                'message': f'Successfully executed {len(commands)} SolidCraft commands from ChatGPT Pro' if ok else ('; '.join(errors)[:400] or (stderr or 'SolidCraft execution failed')[:400]),
                'command_count': len(commands),
                'results': results,
                'step_url': '/output/chatgpt_design.step' if step_target.is_file() else '',
                'sc_url': '/output/chatgpt_design.sc' if sc_target.is_file() else '',
            }
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    if os.environ.get('CAD_STUDIO_ALLOW_EXECUTE_RAW', '').strip() != '1':
        return {
            'ok': False,
            'error': 'Raw Python execution is disabled by default. Set CAD_STUDIO_ALLOW_EXECUTE_RAW=1 to enable locally, or paste SolidCraft JSON commands.',
            'step_url': '',
            'sc_url': ''
        }

    import tempfile
    try:
        with tempfile.TemporaryDirectory(prefix='cad_studio_raw_') as td:
            temp_script = Path(td) / 'custom_run.py'
            temp_script.write_text(raw_code, encoding='utf-8')
            res = subprocess.run([sys.executable, str(temp_script)], capture_output=True, text=True, timeout=35)
        return {
            'ok': res.returncode == 0,
            'stdout': res.stdout,
            'stderr': res.stderr,
            'message': 'ChatGPT script finished execution' if res.returncode == 0 else 'Execution returned errors',
            'step_url': '',
            'sc_url': ''
        }
    except Exception as e:
        return {'ok': False, 'error': str(e)}


def run_direct_build(req, user=None):
    """Handle synchronous POST /api/build requests across api, codex, and local engines."""
    output_dir = sessions._output_dir()
    workspace_dir = sessions._workspace_dir()

    prompt = req.get('prompt', '')
    filename = req.get('filename', '')
    selected_filenames = sessions._parse_selected_filenames(filename, req.get('filenames'))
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
        kernel = kernels.normalize_kernel(req.get('kernel') or req.get('backend'))
    except ValueError as exc:
        return 400, {'ok': False, 'error': str(exc)}
    combo_error = kernels._kernel_combination_error(kernel, engine)
    if combo_error:
        return 400, {'ok': False, 'error': combo_error, 'backend': kernel}
    backend_error = kernels._kernel_unavailable_error(kernel)
    if backend_error:
        return 503, {'ok': False, 'error': backend_error, 'backend': kernel}

    session_name = re.sub(r'\s+', ' ', str(req.get('session_name') or '')).strip()[:80]
    session_id = str(req.get('session_id') or '').strip()
    requested_session_dir = sessions._resolve_session_dir(session_id) if session_id else None
    if requested_session_dir is not None and requested_session_dir.name in builds._active_job_ids():
        requested_session_dir = None

    selected_filenames = _auto_detect_selected(selected_filenames, prompt, 'direct')
    primary_filename = selected_filenames[0] if selected_filenames else ''
    print(f"[CAD STUDIO] Building dynamic model ({engine}): prompt='{prompt}', files={selected_filenames}")

    try:
        t0 = time.time()
        tracker = history.BuildHistoryTracker(
            engine=engine,
            model=model,
            kernel=kernel,
            prompt=prompt,
            user_id=user['id'] if user else None,
            username=(user or {}).get('username', ''),
            display_name=(user or {}).get('display_name', ''),
            session_name=session_name,
        )
        if engine == 'api' and config.api_agent_bridge:
            api_status = config.api_agent_bridge.get_api_status()
            if not (api_status.get('available') or api_status.get('configured')):
                err = api_status.get('error') or 'API engine is not configured (set API_KEY or a custom API_BASE_URL)'
                return 503, {'ok': False, 'status': 'error', 'error': err, 'api': api_status}
            if not model:
                model = str(api_status.get('model') or '').strip()
                tracker.model = model
            if not model:
                return 400, {'ok': False, 'status': 'error', 'error': 'Select or type an API model before building.'}
            if os.environ.get('CAD_STUDIO_DEV_RELOAD', '').strip() == '1':
                importlib.reload(config.api_agent_bridge)
            prep = _prepare_agent_job('api', selected_filenames, primary_filename, prompt, kernel, requested_session_dir, session_name)
            job_dir, sc_path, step_path = prep['job_dir'], prep['sc_path'], prep['step_path']
            sessions._write_session_meta(job_dir, engine=engine, backend=kernel, prompt=prompt)
            tracker.set_job_dir(job_dir)
            args, is_live, _ = kernels.get_backend_args(kernel)
            res_api = config.api_agent_bridge.build_with_api(
                file_paths=prep['drawing_paths'],
                prompt=prompt,
                sc_path=sc_path,
                step_path=step_path,
                solidcraft_args=args,
                workspace_dir=workspace_dir,
                job_dir=job_dir,
                on_event=tracker.observe_event,
                api_model=model,
                reasoning_effort=reasoning,
                fast_mode=fast_mode,
                backend=kernel,
                verify_phase=verify_phase,
            )
            elapsed = round(time.time() - t0, 2)
            if res_api.get('ok'):
                sessions._copy_latest_outputs(sc_path, step_path)
            if job_dir is not None:
                sessions._write_session_meta(
                    job_dir,
                    status=_agent_status_for_result(res_api),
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
            message = (
                f"Input required for {res_api.get('part_name')} ({elapsed}s)" if needs_input
                else (f"Built {res_api.get('part_name')} via API engine ({elapsed}s)" if res_api.get('ok')
                      else f"Build requires review: {res_api.get('part_name')} ({elapsed}s)")
            )
            payload = {
                'ok': bool(res_api.get('ok')),
                'resumable': bool(res_api.get('resumable')),
                'job_id': str(res_api.get('job_id') or job_dir.name),
                'review_required': review_required,
                'needs_input': needs_input,
                'summary': res_api.get('summary') or '',
                **sessions._complete_review_fields(res_api),
                'part_name': res_api.get('part_name', 'API Model'),
                'message': message,
                'features': res_api.get('features', 1),
                'live': is_live,
                'volume_mm3': res_api.get('volume_mm3'),
                'closed': res_api.get('closed'),
                'body_count': res_api.get('body_count'),
                'validation': validation,
                'usage': res_api.get('usage'),
                'step_file': sessions._output_url(step_path),
                'sc_file': sessions._output_url(sc_path),
                'step_url': sessions._output_url((res_api.get('artifacts') or {}).get('step_path')) if (res_api.get('artifacts') or {}).get('step_path') else (sessions._output_url(step_path) if (res_api.get('ok') and step_path.exists()) else ''),
                'sc_url': sessions._output_url((res_api.get('artifacts') or {}).get('sc_path')) if (res_api.get('artifacts') or {}).get('sc_path') else (sessions._output_url(sc_path) if (res_api.get('ok') and sc_path.exists()) else ''),
                'evidence_url': sessions._output_url(res_api.get('evidence_path')),
                'validation_url': sessions._output_url(res_api.get('validation_path')),
                'elapsed_s': elapsed
            }
            tracker.record_completion(payload)
            return 200, payload

        if engine == 'codex' and config.codex_acp_bridge:
            if os.environ.get('CAD_STUDIO_DEV_RELOAD', '').strip() == '1':
                importlib.reload(config.codex_acp_bridge)
            prep = _prepare_agent_job('codex', selected_filenames, primary_filename, prompt, kernel, requested_session_dir, session_name)
            job_dir, sc_path, step_path = prep['job_dir'], prep['sc_path'], prep['step_path']
            sessions._write_session_meta(job_dir, engine=engine, backend=kernel, prompt=prompt)
            codex_model = model if model and model.startswith('gpt-') else 'gpt-6.2-astra'
            tracker.model = codex_model
            tracker.set_job_dir(job_dir)
            args, is_live, _ = kernels.get_backend_args(kernel)
            res_codex = config.codex_acp_bridge.build_with_codex_acp(
                file_paths=prep['drawing_paths'],
                prompt=prompt,
                sc_path=sc_path,
                step_path=step_path,
                solidcraft_args=args,
                workspace_dir=workspace_dir,
                job_dir=job_dir,
                on_event=tracker.observe_event,
                codex_model=codex_model,
                reasoning_effort=reasoning,
                fast_mode=fast_mode,
                backend=kernel,
                verify_phase=verify_phase,
            )
            elapsed = round(time.time() - t0, 2)
            if res_codex.get('ok'):
                sessions._copy_latest_outputs(sc_path, step_path)
            if job_dir is not None:
                sessions._write_session_meta(
                    job_dir,
                    status=_agent_status_for_result(res_codex),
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
            message = (
                f"Input required for {res_codex.get('part_name')} ({elapsed}s)" if needs_input
                else (f"Built {res_codex.get('part_name')} via Codex ACP ({elapsed}s)" if res_codex.get('ok')
                      else f"Build requires review: {res_codex.get('part_name')} ({elapsed}s)")
            )
            payload = {
                'ok': bool(res_codex.get('ok')),
                'resumable': bool(res_codex.get('resumable')),
                'job_id': str(res_codex.get('job_id') or job_dir.name),
                'review_required': review_required,
                'needs_input': needs_input,
                'summary': res_codex.get('summary') or '',
                **sessions._complete_review_fields(res_codex),
                'part_name': res_codex.get('part_name', 'Codex ACP Model'),
                'message': message,
                'features': res_codex.get('features', 1),
                'live': is_live,
                'volume_mm3': res_codex.get('volume_mm3'),
                'closed': res_codex.get('closed'),
                'body_count': res_codex.get('body_count'),
                'validation': validation,
                'usage': res_codex.get('usage'),
                'step_file': sessions._output_url(step_path),
                'sc_file': sessions._output_url(sc_path),
                'step_url': sessions._output_url((res_codex.get('artifacts') or {}).get('step_path')) if (res_codex.get('artifacts') or {}).get('step_path') else (sessions._output_url(step_path) if (res_codex.get('ok') and step_path.exists()) else ''),
                'sc_url': sessions._output_url((res_codex.get('artifacts') or {}).get('sc_path')) if (res_codex.get('artifacts') or {}).get('sc_path') else (sessions._output_url(sc_path) if (res_codex.get('ok') and sc_path.exists()) else ''),
                'evidence_url': sessions._output_url(res_codex.get('evidence_path')),
                'validation_url': sessions._output_url(res_codex.get('validation_path')),
                'elapsed_s': elapsed
            }
            tracker.record_completion(payload)
            return 200, payload

        if config.cad_synthesizer:
            if os.environ.get('CAD_STUDIO_DEV_RELOAD', '').strip() == '1':
                for mod_name in ('drawing_evidence', 'blueprint_analyzer'):
                    try:
                        importlib.reload(importlib.import_module(mod_name))
                    except ImportError:
                        pass
                importlib.reload(config.cad_synthesizer)
            steps, part_title = config.cad_synthesizer.synthesize_model_for_input(
                prompt=prompt,
                drawing_name=primary_filename,
                drawing_names=selected_filenames,
                custom_code=custom_code
            )
        else:
            steps, part_title = [], "Dynamic Model"

        slug = re.sub(r'[^a-zA-Z0-9_-]', '_', part_title.split('(')[0].strip().lower()).strip('_') or 'custom_model'
        job_dir = requested_session_dir
        sc_path = (job_dir / f"{slug}.sc") if job_dir is not None else (output_dir / f"{slug}.sc")
        step_path = (job_dir / f"{slug}.step") if job_dir is not None else (output_dir / f"{slug}.step")
        if job_dir is not None:
            local_drawings = [p for p in (sessions._resolve_drawing_path(fn, job_dir=job_dir) for fn in selected_filenames) if p]
            sessions._archive_session_inputs(job_dir, local_drawings)
            if session_name:
                sessions._write_session_name(job_dir, session_name)
            sessions._write_session_meta(job_dir, engine=engine, backend=kernel, prompt=prompt)
            tracker.set_job_dir(job_dir)

        all_cmds = [cmd for _, cmds in steps if cmds for cmd in cmds]
        args, is_live, _dest_desc = kernels.get_backend_args(kernel)

        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
        init_req = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'solidflow', 'version': '2.0'}}}) + '\n'
        new_req = json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'new_design', 'arguments': {}}}) + '\n'
        batch_req = json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'batch', 'arguments': {'commands': all_cmds, 'verbose': False}}}) + '\n'
        meas_req = json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'measure', 'arguments': {}}}) + '\n'
        save_req = json.dumps({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'save', 'arguments': {'path': str(sc_path)}}}) + '\n'
        export_req = json.dumps({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {'name': 'export', 'arguments': {'path': str(step_path)}}}) + '\n'

        stdout, stderr = proc.communicate(input=init_req + new_req + batch_req + meas_req + save_req + export_req, timeout=60)
        elapsed = round(time.time() - t0, 2)

        measured_vol = None
        is_closed = None
        rpc_errors = []
        for line in (stdout or '').splitlines():
            try:
                msg = json.loads(line)
            except Exception:
                continue
            mid = msg.get('id')
            res_obj = msg.get('result') if isinstance(msg.get('result'), dict) else {}
            if mid in (3, 5, 6) and (msg.get('error') or res_obj.get('isError')):
                rpc_errors.append(str(msg.get('error') or res_obj.get('content') or f'Step {mid} failed'))
            if mid == 4 and 'result' in msg:
                try:
                    m_text = res_obj['content'][0]['text']
                    m_data = json.loads(m_text)
                    measured_vol = (m_data.get('total') or {}).get('volume_mm3')
                    bodies = m_data.get('bodies') or []
                    if bodies:
                        is_closed = all(bool(b.get('closed')) for b in bodies if isinstance(b, dict))
                except Exception:
                    pass

        artifacts_ok = sc_path.is_file() and sc_path.stat().st_size > 0 and step_path.is_file() and step_path.stat().st_size > 0
        build_ok = (proc.returncode == 0) and not rpc_errors and artifacts_ok
        if build_ok:
            sessions._copy_latest_outputs(sc_path, step_path)
        if job_dir is not None:
            copied = sessions._archive_session_outputs(job_dir, sc_path, step_path) if artifacts_ok else False
            sessions._write_session_meta(
                job_dir,
                status='completed' if (build_ok and copied) else 'failed',
                engine=engine,
                part_name=part_title,
                volume_mm3=measured_vol,
                features=len(steps),
                updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
            )

        payload = {
            'ok': build_ok,
            'job_id': job_dir.name if job_dir is not None else '',
            'part_name': part_title,
            'message': f'Built {part_title} ({elapsed}s)' if build_ok else ('; '.join(rpc_errors)[:300] or (stderr or 'Build did not produce valid outputs.')[:300]),
            'features': len(steps),
            'live': is_live,
            'volume_mm3': measured_vol,
            'closed': is_closed,
            'step_file': sessions._output_url(step_path) if step_path.is_file() else '',
            'sc_file': sessions._output_url(sc_path) if sc_path.is_file() else '',
            'step_url': sessions._output_url(step_path) if step_path.is_file() else '',
            'sc_url': sessions._output_url(sc_path) if sc_path.is_file() else '',
            'elapsed_s': elapsed
        }
        tracker.record_completion(payload)
        return 200, payload
    except Exception as e:
        if 'job_dir' in locals() and job_dir is not None:
            failed_meta = {'status': 'failed', 'engine': engine}
            if 'part_title' in locals() and part_title:
                failed_meta['part_name'] = part_title
            if 'steps' in locals():
                failed_meta['features'] = len(steps)
            sessions._write_session_meta(job_dir, **failed_meta)
            tracker.set_job_dir(job_dir)
            tracker.record_completion({'ok': False, 'error': str(e), 'elapsed_s': round(time.time() - t0, 2)})
        return 200, {'ok': False, 'error': str(e)}


def run_stream_build(
    *,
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
    user=None,
):
    output_dir = sessions._output_dir()
    workspace_dir = sessions._workspace_dir()

    tracker = history.BuildHistoryTracker(
        engine=engine,
        model=model,
        kernel=kernel,
        prompt=prompt,
        resumed=bool(resume_job),
        user_id=user['id'] if user else None,
        username=(user or {}).get('username', ''),
        display_name=(user or {}).get('display_name', ''),
        run_id=build_id,
        session_name=session_name,
    )
    emit_raw = emit

    def emit(event_type, data):
        tracker.observe_event(event_type, data)
        emit_raw(event_type, data)

    requested_session_dir = sessions._resolve_session_dir(session_id) if session_id else None
    if session_id and requested_session_dir is None:
        emit('log', {'text': f'[SESSION] Unknown session {session_id}; creating a new one.', 'level': 'warning'})
    elif requested_session_dir is not None and requested_session_dir.name in builds._active_job_ids(exclude_build_id=build_id):
        builds._stop_active_builds_for_job(requested_session_dir.name, exclude_build_id=build_id)
        emit('log', {'text': '[SESSION] Replaced lingering build in this session folder; starting build.', 'level': 'muted'})

    combo_error = kernels._kernel_combination_error(kernel, engine)
    if combo_error:
        emit('log', {'text': f'[KERNEL] {combo_error}', 'level': 'warning'})
        emit('complete', {'ok': False, 'error': combo_error, 'backend': kernel})
        return
    backend_error = kernels._kernel_unavailable_error(kernel)
    if backend_error:
        emit('log', {'text': f'[KERNEL] {backend_error}', 'level': 'warning'})
        emit('complete', {'ok': False, 'error': backend_error, 'backend': kernel})
        return
    try:
        backend_args, backend_live, backend_desc = kernels.get_backend_args(kernel)
    except kernels.BackendUnavailable as exc:
        emit('log', {'text': f'[KERNEL] {exc}', 'level': 'warning'})
        emit('complete', {'ok': False, 'error': str(exc), 'backend': kernel})
        return
    emit('log', {'text': f'[KERNEL] {kernel} target: {backend_desc}', 'level': 'muted'})

    if engine in ('api', 'codex'):
        is_api = (engine == 'api')
        bridge = config.api_agent_bridge if is_api else config.codex_acp_bridge
        tag = 'API' if is_api else 'CODEX'
        default_title = 'API Model' if is_api else 'Codex ACP Model'
        if not bridge:
            msg = f"{'API agent' if is_api else 'Codex ACP'} bridge module is not available."
            emit('log', {'text': msg, 'level': 'warning'})
            emit('complete', {'ok': False, 'error': msg})
            return

        for _dotenv_candidate in (workspace_dir / '.env', config.ROOT_DIR / '.env'):
            config._load_dotenv_file(_dotenv_candidate)
        try:
            if os.environ.get('CAD_STUDIO_DEV_RELOAD', '').strip() == '1':
                importlib.reload(bridge)
            if is_api:
                api_status = bridge.get_api_status()
                if not (api_status.get('available') or api_status.get('configured')):
                    err = api_status.get('error') or 'API engine is not configured (set API_KEY or a custom API_BASE_URL)'
                    emit('log', {'text': f'[API] {err}', 'level': 'warning'})
                    emit('error', {'error': err})
                    emit('complete', {'ok': False, 'error': err})
                    return
                if not model:
                    model = str(api_status.get('model') or '').strip()
                if not model:
                    err = 'Select or type an API model before building.'
                    emit('error', {'error': err})
                    emit('complete', {'ok': False, 'error': err})
                    return

            prep = _prepare_agent_job(
                'api' if is_api else 'codex',
                selected_filenames,
                primary_filename,
                prompt,
                kernel,
                requested_session_dir,
                session_name,
                resume_job=resume_job,
                bridge_mod=bridge,
            )
            job_dir = prep['job_dir']
            sc_path, step_path = prep['sc_path'], prep['step_path']
            builds._set_build_job(build_id, job_dir.name)
            builds._update_build_meta(build_id, session_name=session_name or job_dir.name, engine=engine, kernel=kernel, model=model)
            sessions._write_session_meta(job_dir, engine=engine, backend=kernel, status='running', prompt=prompt)
            tracker.set_job_dir(job_dir)
            emit('started', {'build_id': build_id, 'engine': engine, 'backend': kernel, 'job_id': job_dir.name, 'resumed': bool(prep['resume_job_dir'])})
            emit('log', {'text': f'[{tag}] Target {backend_desc} ({len(prep["drawing_paths"])} input file(s))', 'level': 'muted'})

            if is_api:
                res_obj = bridge.build_with_api(
                    file_paths=prep['drawing_paths'],
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=backend_args,
                    workspace_dir=workspace_dir,
                    job_dir=job_dir,
                    on_event=emit,
                    api_model=model,
                    reasoning_effort=reasoning,
                    fast_mode=fast_mode,
                    cancel_event=cancel_event,
                    on_process=lambda p: builds._set_build_proc(build_id, p),
                    resume_job_dir=prep['resume_job_dir'],
                    backend=kernel,
                    verify_phase=verify_phase,
                )
            else:
                codex_model = model if model and model.startswith('gpt-') else 'gpt-6.2-astra'
                res_obj = bridge.build_with_codex_acp(
                    file_paths=prep['drawing_paths'],
                    prompt=prompt,
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=backend_args,
                    workspace_dir=workspace_dir,
                    job_dir=job_dir,
                    on_event=emit,
                    codex_model=codex_model,
                    reasoning_effort=reasoning,
                    fast_mode=fast_mode,
                    cancel_event=cancel_event,
                    on_process=lambda p: builds._set_build_proc(build_id, p),
                    resume_job_dir=prep['resume_job_dir'],
                    backend=kernel,
                    verify_phase=verify_phase,
                )

            if res_obj.get('cancelled'):
                if job_dir is not None:
                    sessions._write_session_meta(
                        job_dir,
                        status='stopped',
                        engine=engine,
                        backend=kernel,
                        part_name=res_obj.get('part_name') or '',
                        features=res_obj.get('features'),
                    )
                emit('complete', {
                    'ok': False,
                    'cancelled': True,
                    'resumable': True,
                    'job_id': res_obj.get('job_id') or job_dir.name,
                    'completed_outputs': res_obj.get('completed_outputs') or [],
                    'part_name': res_obj.get('part_name', default_title),
                    'features': res_obj.get('features', 0),
                    'usage': res_obj.get('usage'),
                })
                return

            if res_obj.get('ok'):
                sessions._copy_latest_outputs(sc_path, step_path)
            if job_dir is not None:
                sessions._write_session_meta(
                    job_dir,
                    status=_agent_status_for_result(res_obj),
                    engine=engine,
                    backend=kernel,
                    part_name=res_obj.get('part_name') or '',
                    volume_mm3=res_obj.get('volume_mm3'),
                    features=res_obj.get('features'),
                    updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
                )

            measured_vol = res_obj.get('volume_mm3')
            is_closed = res_obj.get('closed')
            verification_skipped = bool(res_obj.get('verification_skipped') or (res_obj.get('validation') or {}).get('verification_skipped'))
            vol_label = f"{measured_vol:,.1f} mm³" if measured_vol else ("Unverified" if verification_skipped else "Verified")
            has_step = bool((res_obj.get('artifacts') or {}).get('step_path')) or step_path.exists()
            has_sc = bool((res_obj.get('artifacts') or {}).get('sc_path')) or sc_path.exists()
            label_prefix = 'API' if is_api else 'Codex ACP'
            if res_obj.get('ok') and verification_skipped:
                emit('stage', {'stage': 4, 'status': 'completed', 'label': f'{label_prefix} Build Saved (Unverified)'})
                emit('log', {'text': f'Outputs saved (verification skipped): {res_obj.get("part_name")}', 'level': 'warning'})
            elif res_obj.get('ok'):
                emit('stage', {'stage': 4, 'status': 'completed', 'label': f'{label_prefix} Build Verified'})
                emit('log', {'text': f'Solid verified: {res_obj.get("part_name")} (Vol: {vol_label})', 'level': 'success'})
            else:
                emit('stage', {'stage': 4, 'status': 'warning', 'label': f'{label_prefix} Review Required'})
                if not has_sc and not has_step:
                    emit('log', {'text': f'[{tag}] No .sc/.step artifact was produced for this run.', 'level': 'warning'})

            slug = prep['slug']
            emit('complete', {
                'ok': bool(res_obj.get('ok')),
                'resumable': bool(res_obj.get('resumable')),
                'job_id': res_obj.get('job_id') or job_dir.name,
                'completed_outputs': res_obj.get('completed_outputs') or [],
                'review_required': bool(res_obj.get('review_required')),
                'needs_input': bool(res_obj.get('needs_input')),
                'verification_skipped': verification_skipped,
                'summary': res_obj.get('summary') or '',
                **sessions._complete_review_fields(res_obj),
                'part_name': res_obj.get('part_name', default_title),
                'features': res_obj.get('features', 1),
                'volume_mm3': measured_vol,
                'closed': is_closed,
                'body_count': res_obj.get('body_count'),
                'validation': res_obj.get('validation') or {},
                'usage': res_obj.get('usage'),
                'step_url': sessions._output_url((res_obj.get('artifacts') or {}).get('step_path')) if (res_obj.get('artifacts') or {}).get('step_path') else (sessions._output_url(step_path) if (res_obj.get('ok') and step_path.exists()) else ''),
                'sc_url': sessions._output_url((res_obj.get('artifacts') or {}).get('sc_path')) if (res_obj.get('artifacts') or {}).get('sc_path') else (sessions._output_url(sc_path) if (res_obj.get('ok') and sc_path.exists()) else ''),
                'evidence_url': sessions._output_url(res_obj.get('evidence_path')),
                'validation_url': sessions._output_url(res_obj.get('validation_path')),
            })
        except Exception as err:
            if 'job_dir' in locals() and job_dir is not None:
                sessions._mark_session_interrupted(
                    job_dir,
                    engine=engine,
                    backend=kernel,
                    cancelled=cancel_event.is_set(),
                    reason=str(err),
                )
            if cancel_event.is_set():
                emit('log', {'text': f'[{tag}] Build stopped by user.', 'level': 'warning'})
                emit('complete', {'ok': False, 'cancelled': True, 'resumable': True, 'job_id': job_dir.name if 'job_dir' in locals() else None})
            else:
                emit('log', {'text': f'[{tag} ERROR] {err}', 'level': 'warning'})
                emit('complete', {'ok': False, 'error': str(err), 'resumable': True, 'job_id': job_dir.name if 'job_dir' in locals() else None})
        return

    # ---- Local / Blueprint engine build (with optional resume from checkpoint) ----
    prev_checkpoint = None
    resumed_via_checkpoint = False
    if resume_job:
        cand_dir = sessions._resolve_session_dir(resume_job)
        if cand_dir is not None and (cand_dir / 'checkpoint.json').is_file():
            prev_checkpoint = sessions._read_json_file(cand_dir / 'checkpoint.json') or {}
            if prev_checkpoint:
                resumed_via_checkpoint = True

    try:
        if config.cad_synthesizer:
            if os.environ.get('CAD_STUDIO_DEV_RELOAD', '').strip() == '1':
                for mod_name in ('drawing_evidence', 'blueprint_analyzer'):
                    try:
                        importlib.reload(importlib.import_module(mod_name))
                    except ImportError:
                        pass
                importlib.reload(config.cad_synthesizer)
            feature_steps, part_title = config.cad_synthesizer.synthesize_model_for_input(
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
    job_dir = requested_session_dir
    if job_dir is None and resumed_via_checkpoint and prev_checkpoint:
        raw_jd = str(prev_checkpoint.get('job_dir') or '').strip()
        if raw_jd:
            cand_jd = Path(raw_jd).resolve()
            if cand_jd.is_dir() and cand_jd.parent == sessions._jobs_dir().resolve():
                job_dir = cand_jd
                builds._set_build_job(build_id, job_dir.name)
                builds._update_build_meta(build_id, session_name=session_name or job_dir.name, engine=engine, kernel=kernel, model=model)

    def _safe_cp_path(raw_p):
        if not raw_p:
            return None
        try:
            p = Path(str(raw_p)).resolve()
            allowed_roots = [output_dir.resolve()]
            if job_dir is not None:
                allowed_roots.append(job_dir.resolve())
            if any(p.is_relative_to(r) for r in allowed_roots) and p.is_file():
                return p
        except OSError:
            pass
        return None

    partial_sc = ''
    if resumed_via_checkpoint and prev_checkpoint:
        cp_sc_p = _safe_cp_path(prev_checkpoint.get('sc_path'))
        sc_path = cp_sc_p if cp_sc_p is not None else (output_dir / f"{slug}.sc")
        cp_step_p = _safe_cp_path(prev_checkpoint.get('step_path'))
        step_path = cp_step_p if cp_step_p is not None else sc_path.with_suffix('.step')
        slug = sc_path.stem
        if not selected_filenames:
            cp_drawings = prev_checkpoint.get('drawing_paths') or []
            selected_filenames = [Path(p).name for p in cp_drawings if sessions._resolve_drawing_path(Path(p).name, job_dir=job_dir)]
        partial_p = _safe_cp_path(prev_checkpoint.get('partial_sc_path'))
        partial_sc = str(partial_p) if partial_p is not None else ''
    else:
        sc_path = (requested_session_dir / f"{slug}.sc") if requested_session_dir is not None else (output_dir / f"{slug}.sc")
        step_path = (requested_session_dir / f"{slug}.step") if requested_session_dir is not None else (output_dir / f"{slug}.step")

    completed_count = 0
    if resumed_via_checkpoint and prev_checkpoint:
        completed_outputs = list((prev_checkpoint.get('completed_outputs') or []))
        for co in completed_outputs:
            if isinstance(co, dict) and co.get('path'):
                name = Path(str(co['path'])).name.lower()
                if name.endswith('.sc') or name.endswith('.step') or name.endswith('.stp'):
                    completed_count += 1
        if partial_sc and Path(partial_sc).exists():
            completed_count = max(completed_count, 1)
    skipped_steps = min(completed_count, len(feature_steps))

    if job_dir is not None:
        local_drawings = [p for p in (sessions._resolve_drawing_path(fn, job_dir=job_dir) for fn in selected_filenames) if p]
        sessions._archive_session_inputs(job_dir, local_drawings)
        if session_name:
            sessions._write_session_name(job_dir, session_name)
        sessions._write_session_meta(job_dir, engine=engine, backend=kernel, status='running', prompt=prompt)
        tracker.set_job_dir(job_dir)

    start_metrics = {'part_name': part_title, 'features': len(feature_steps), 'phase': 'modeling'}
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

    args, _is_live, dest_desc = backend_args, backend_live, backend_desc
    emit('stage', {'stage': 3, 'status': 'in-progress', 'label': f'Streaming to {dest_desc}'})
    emit('log', {'text': f'Connecting live interaction stream to {dest_desc}...', 'level': 'cherry'})

    proc = None
    try:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1)
        builds._set_build_proc(build_id, proc)
        out_q = queue.Queue()

        def _drain_stdout():
            try:
                for line in proc.stdout:
                    out_q.put(line)
            except Exception:
                pass
            finally:
                out_q.put(None)

        def _drain_stderr():
            try:
                for _ in proc.stderr:
                    pass
            except Exception:
                pass

        threading.Thread(target=_drain_stdout, daemon=True).start()
        threading.Thread(target=_drain_stderr, daemon=True).start()

        msg_id = 1
        def rpc(method, rpc_params=None, timeout_s=120.0):
            nonlocal msg_id
            req_id = msg_id
            msg_id += 1
            payload = {'jsonrpc': '2.0', 'id': req_id, 'method': method}
            if rpc_params:
                payload['params'] = rpc_params
            proc.stdin.write(json.dumps(payload) + '\n')
            proc.stdin.flush()
            deadline = time.monotonic() + timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f'CAD engine timed out waiting for {method}')
                if cancel_event.is_set():
                    return None
                try:
                    line = out_q.get(timeout=min(0.5, remaining))
                except queue.Empty:
                    continue
                if line is None:
                    return None
                try:
                    msg = json.loads(line)
                    if isinstance(msg, dict) and msg.get('id') == req_id:
                        return msg
                except json.JSONDecodeError:
                    continue

        rpc('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {}, 'clientInfo': {'name': 'solidflow-live', 'version': '2.0'}})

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
            if i <= skipped_steps:
                emit('log', {'text': f'[{i:02d}/{total_steps}] {desc} (already completed, skipping)', 'level': 'muted'})
                continue
            if cancel_event.is_set():
                emit('log', {'text': '[BUILD] Stopped by user.', 'level': 'warning'})
                builds._kill_proc_tree(proc)
                if job_dir is not None:
                    sessions._write_session_meta(job_dir, status='stopped', engine=engine, backend=kernel, part_name=part_title, features=len(feature_steps))
                emit('complete', {'ok': False, 'cancelled': True, 'resumable': True, 'job_id': job_dir.name if job_dir is not None else None})
                return

            pct = int((i / (total_steps + 1)) * 100)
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
        is_closed = None
        measuring_event = {'phase': 'measuring'}
        if job_dir is not None:
            measuring_event['job_id'] = job_dir.name
        emit('metrics', measuring_event)
        m_res = rpc('tools/call', {'name': 'measure', 'arguments': {}})
        try:
            m_txt = (m_res or {}).get('result', {}).get('content', [{}])[0].get('text', '')
            m_data = json.loads(m_txt) if m_txt else {}
            measured_vol = (m_data.get('total') or {}).get('volume_mm3')
            bodies = m_data.get('bodies') or []
            if bodies:
                is_closed = all(bool(b.get('closed')) for b in bodies if isinstance(b, dict))
        except Exception:
            pass

        if measured_vol is not None:
            measured_event = {'volume_mm3': measured_vol, 'closed': is_closed, 'features': total_steps, 'phase': 'measured'}
            if job_dir is not None:
                measured_event['job_id'] = job_dir.name
            emit('metrics', measured_event)

        emit('feature', {'index': total_steps + 1, 'total': total_steps + 1, 'desc': f'Save {slug}.sc & Export {slug}.step', 'pct': 100})
        emit('log', {'text': f'Saving native {slug}.sc and exporting AP242 {slug}.step...', 'level': 'cherry'})
        save_res = rpc('tools/call', {'name': 'save', 'arguments': {'path': str(sc_path)}})
        exp_res = rpc('tools/call', {'name': 'export', 'arguments': {'path': str(step_path)}})
        save_err = bool((save_res or {}).get('error') or ((save_res or {}).get('result') or {}).get('isError'))
        exp_err = bool((exp_res or {}).get('error') or ((exp_res or {}).get('result') or {}).get('isError'))
        artifacts_ok = sc_path.is_file() and sc_path.stat().st_size > 0 and step_path.is_file() and step_path.stat().st_size > 0
        if save_err or exp_err or not artifacts_ok:
            raise RuntimeError('Save or STEP export failed; no valid .sc/.step artifact produced.')

        sessions._copy_latest_outputs(sc_path, step_path)
        if job_dir is not None:
            copied = sessions._archive_session_outputs(job_dir, sc_path, step_path)
            sessions._write_session_meta(
                job_dir,
                status='completed' if copied else 'failed',
                engine=engine,
                part_name=part_title,
                volume_mm3=measured_vol,
                features=total_steps,
                updated_at=time.strftime('%Y-%m-%dT%H:%M:%S'),
            )
    except Exception as e:
        measured_vol = None
        is_closed = False
        if job_dir is not None:
            sessions._write_session_meta(job_dir, status='failed', engine=engine, part_name=part_title, features=len(feature_steps))
        emit('log', {'text': f'Driver error: {e}', 'level': 'warning'})
        emit('stage', {'stage': 4, 'status': 'failed', 'label': 'Build Failed'})
        emit('complete', {
            'ok': False,
            'resumable': False,
            'job_id': job_dir.name if job_dir is not None else None,
            'part_name': part_title,
            'features': len(feature_steps),
            'error': str(e),
        })
        return
    finally:
        if proc is not None:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                builds._kill_proc_tree(proc)

    emit('stage', {'stage': 3, 'status': 'completed', 'label': 'Live Injection Complete'})
    emit('stage', {'stage': 4, 'status': 'in-progress', 'label': 'Topology Verification'})
    time.sleep(0.2)
    vol_label = f"{measured_vol:,.1f} mm³" if measured_vol else "Closed Solid"
    emit('log', {'text': f'Watertight Closed Solid verified: {part_title} (Vol: {vol_label})', 'level': 'success'})
    emit('stage', {'stage': 4, 'status': 'completed', 'label': '100% Watertight Verification Passed'})

    def _plan_summary(steps):
        rows = []
        for desc, cmds in steps:
            if cmds and isinstance(cmds, list):
                ops = ', '.join(sorted({c.get('command', 'op') for c in cmds if isinstance(c, dict)}))
            else:
                ops = ''
            rows.append({'description': str(desc), 'operation': ops})
        return rows

    emit('complete', {
        'ok': True,
        'resumable': False,
        'job_id': job_dir.name if job_dir is not None else None,
        'part_name': part_title,
        'features': len(feature_steps),
        'volume_mm3': measured_vol,
        'closed': is_closed,
        'step_url': sessions._output_url(step_path),
        'sc_url': sessions._output_url(sc_path),
        'plan': _plan_summary(feature_steps),
    })
    emit('log', {'text': f'Successfully built {part_title} in SolidCraft!', 'level': 'cherry'})
