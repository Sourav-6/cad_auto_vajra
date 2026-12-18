"""Per-session clarification interaction history and measurement analytics."""

import json
import os
import threading
import time
import uuid
from pathlib import Path

from . import config, sessions


INTERACTIONS_FILENAME = 'interactions.json'
MAX_STORED_EVENTS = 250

_LOCKS_GUARD = threading.Lock()
_JOB_LOCKS: dict[str, threading.Lock] = {}


def _job_lock(job_dir: Path) -> threading.Lock:
    key = str(Path(job_dir).resolve())
    with _LOCKS_GUARD:
        lock = _JOB_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _JOB_LOCKS[key] = lock
        return lock


def _read_store(job_dir: Path) -> dict:
    path = Path(job_dir) / INTERACTIONS_FILENAME
    data = sessions._read_json_file(path)
    if isinstance(data, dict) and isinstance(data.get('events'), list):
        return {'version': 1, 'events': [e for e in data['events'] if isinstance(e, dict)]}
    if isinstance(data, list):
        return {'version': 1, 'events': [e for e in data if isinstance(e, dict)]}
    return {'version': 1, 'events': []}


def _write_store(job_dir: Path, payload: dict) -> None:
    path = Path(job_dir) / INTERACTIONS_FILENAME
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
    os.replace(str(tmp), str(path))


def _float_or_none(val):
    if val is None or isinstance(val, bool) or val == '':
        return None
    try:
        num = float(val)
        return num if num == num else None
    except (TypeError, ValueError):
        return None


def _int_or_none(val):
    if val is None or isinstance(val, bool) or val == '':
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _clean_text(value, limit=2000):
    text = sessions._clean_review_text(value).strip()
    return text[:limit]


def _normalize_usage(usage):
    if not isinstance(usage, dict):
        return None
    out = {}
    for key in ('total_tokens', 'input_tokens', 'cached_tokens', 'output_tokens', 'thought_tokens', 'reasoning_tokens', 'context_used', 'context_size'):
        num = _int_or_none(usage.get(key))
        if num is not None:
            out[key] = num
    if 'thought_tokens' in out and 'reasoning_tokens' not in out:
        out['reasoning_tokens'] = out['thought_tokens']
    if usage.get('model'):
        out['model'] = str(usage.get('model')).strip()[:120]
    if usage.get('reasoning'):
        out['reasoning'] = str(usage.get('reasoning')).strip()[:40]
    return out or None


def _normalize_review_items(items):
    out = []
    if not isinstance(items, list):
        return out
    for it in items[:12]:
        if not isinstance(it, dict):
            continue
        out.append({
            'item': _clean_text(it.get('item'), 160),
            'evidence': _clean_text(it.get('evidence'), 240),
            'issue': _clean_text(it.get('issue'), 320),
            'action': _clean_text(it.get('action') or it.get('confirm'), 240),
        })
    return out


def _normalize_table_responses(rows):
    out = []
    if not isinstance(rows, list):
        return out
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        item = _clean_text(row.get('item'), 160)
        review = _clean_text(row.get('review'), 500)
        correction = _clean_text(row.get('correction'), 500)
        if item or review or correction:
            out.append({'item': item, 'review': review, 'correction': correction})
    return out


def load_interactions(job_dir: str | Path) -> list[dict]:
    """Return chronological interaction/measurement events for one session folder."""
    target = Path(job_dir)
    if not target.is_dir():
        return []
    with _job_lock(target):
        return list(_read_store(target)['events'])


def append_interaction(
    job_dir: str | Path,
    kind: str,
    *,
    engine: str = '',
    model: str = '',
    title: str = '',
    summary: str = '',
    review_items=None,
    table_responses=None,
    response_text: str = '',
    metrics: dict | None = None,
    usage: dict | None = None,
    duration_s: float | None = None,
    status: str = '',
    dedupe_same_request: bool = False,
) -> dict | None:
    """Append a normalized event into job_dir/interactions.json."""
    target = Path(job_dir)
    if not target.is_dir():
        return None
    clean_kind = str(kind or 'note').strip().lower()
    entry = {
        'id': f"evt_{uuid.uuid4().hex[:10]}",
        'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'kind': clean_kind,
    }
    if engine:
        entry['engine'] = str(engine).strip().lower()
    if model:
        entry['model'] = str(model).strip()[:120]
    if status:
        entry['status'] = str(status).strip().lower()
    if title:
        entry['title'] = _clean_text(title, 200)
    if summary:
        entry['summary'] = _clean_text(summary, 2000)
    norm_items = _normalize_review_items(review_items)
    if norm_items:
        entry['review_items'] = norm_items
    norm_rows = _normalize_table_responses(table_responses)
    if norm_rows:
        entry['table_responses'] = norm_rows
    if response_text:
        entry['response_text'] = _clean_text(response_text, 4000)
    if isinstance(metrics, dict):
        clean_metrics = {}
        vol = _float_or_none(metrics.get('volume_mm3'))
        if vol is not None:
            clean_metrics['volume_mm3'] = round(vol, 4)
        tvol = _float_or_none(metrics.get('target_volume_mm3'))
        if tvol is not None:
            clean_metrics['target_volume_mm3'] = round(tvol, 4)
        if metrics.get('closed') is not None:
            clean_metrics['closed'] = bool(metrics.get('closed'))
        bc = _int_or_none(metrics.get('body_count'))
        if bc is not None:
            clean_metrics['body_count'] = bc
        feat = _int_or_none(metrics.get('features'))
        if feat is not None:
            clean_metrics['features'] = feat
        if metrics.get('phase'):
            clean_metrics['phase'] = str(metrics.get('phase')).strip()[:40]
        if clean_metrics:
            entry['metrics'] = clean_metrics
    norm_usage = _normalize_usage(usage)
    if norm_usage:
        entry['usage'] = norm_usage
    dur = _float_or_none(duration_s)
    if dur is not None and dur >= 0:
        entry['duration_s'] = round(dur, 2)

    with _job_lock(target):
        store = _read_store(target)
        events = store['events']
        if dedupe_same_request and events:
            last = events[-1]
            if (
                last.get('kind') == clean_kind
                and last.get('summary', '') == entry.get('summary', '')
                and last.get('title', '') == entry.get('title', '')
            ):
                return last
        events.append(entry)
        if len(events) > MAX_STORED_EVENTS:
            store['events'] = events[-MAX_STORED_EVENTS:]
        try:
            _write_store(target, store)
        except OSError:
            return None
    return entry


def _extract_expected_volume_from_validation(validation: dict) -> float | None:
    if not isinstance(validation, dict):
        return None
    for chk in (validation.get('checks') or []):
        if isinstance(chk, dict) and chk.get('expected_mm3') is not None:
            val = _float_or_none(chk.get('expected_mm3'))
            if val is not None and val > 0:
                return val
    return None


def compute_session_analytics(job_dir: str | Path) -> dict:
    """Aggregate target vs measured geometry, requirement pass rates, and interaction stats."""
    target = Path(job_dir)
    events = load_interactions(target)
    validation = sessions._read_json_file(target / 'validation.json') or {}
    evidence = sessions._read_json_file(target / 'evidence.json') or {}
    checkpoint = sessions._read_json_file(target / 'checkpoint.json') or {}
    meta = sessions._read_json_file(target / 'session.json') or {}
    measurement_file = sessions._read_json_file(target / 'measurement.json') or {}

    target_vol = (
        _extract_expected_volume_from_validation(validation)
        or _float_or_none(meta.get('target_volume_mm3'))
        or _float_or_none(measurement_file.get('expected_volume_mm3'))
    )
    if target_vol is None:
        for ev in reversed(events):
            tv = _float_or_none((ev.get('metrics') or {}).get('target_volume_mm3'))
            if tv is not None and tv > 0:
                target_vol = tv
                break

    volume_history = []
    for ev in events:
        m = ev.get('metrics') or {}
        vol = _float_or_none(m.get('volume_mm3'))
        if vol is not None:
            volume_history.append({
                'id': ev.get('id', ''),
                'ts': ev.get('ts', ''),
                'kind': ev.get('kind', ''),
                'engine': ev.get('engine', ''),
                'volume_mm3': round(vol, 2),
                'closed': m.get('closed'),
                'features': _int_or_none(m.get('features')),
            })

    measured_vol = _float_or_none(validation.get('volume_mm3'))
    if measured_vol is None:
        measured_vol = _float_or_none(meta.get('volume_mm3'))
    if measured_vol is None:
        measured_vol = _float_or_none(checkpoint.get('volume_mm3'))
    if measured_vol is None and volume_history:
        measured_vol = volume_history[-1]['volume_mm3']

    volume_delta = None
    volume_error_pct = None
    if target_vol is not None and target_vol > 0 and measured_vol is not None:
        volume_delta = round(measured_vol - target_vol, 2)
        volume_error_pct = round(((measured_vol - target_vol) / target_vol) * 100.0, 2)

    req_raw = validation.get('requirements') if isinstance(validation.get('requirements'), dict) else {}
    req_items = req_raw.get('items') if isinstance(req_raw.get('items'), list) else []
    passed = _int_or_none(req_raw.get('passed'))
    failed = _int_or_none(req_raw.get('failed'))
    unchecked = _int_or_none(req_raw.get('unchecked'))
    total_req = _int_or_none(req_raw.get('total'))
    if passed is None:
        passed = sum(1 for r in req_items if isinstance(r, dict) and r.get('status') == 'passed')
    if failed is None:
        failed = sum(1 for r in req_items if isinstance(r, dict) and r.get('status') == 'failed')
    if unchecked is None:
        unchecked = sum(1 for r in req_items if isinstance(r, dict) and r.get('status') not in ('passed', 'failed'))
    if total_req is None:
        total_req = len(req_items) or (passed + failed + unchecked)

    artifacts = validation.get('artifacts') if isinstance(validation.get('artifacts'), dict) else {}
    outputs = sessions._session_outputs(target) if target.is_dir() else []
    sc_exists = bool((artifacts.get('sc') or {}).get('exists')) or any(o.get('kind') in ('sc', 'sldprt') for o in outputs)
    step_exists = bool((artifacts.get('step') or {}).get('exists')) or any(o.get('kind') in ('step', 'stp') for o in outputs)

    closed = validation.get('closed')
    if closed is None and volume_history:
        closed = volume_history[-1].get('closed')

    body_count = _int_or_none(validation.get('body_count'))
    features = _int_or_none(meta.get('features'))
    if features is None:
        features = _int_or_none(checkpoint.get('features'))
    if features is None and volume_history:
        features = volume_history[-1].get('features')

    build_attempts = sum(1 for e in events if e.get('kind') == 'build_started')
    clar_reqs = sum(1 for e in events if e.get('kind') == 'clarification_requested')
    clar_resps = sum(1 for e in events if e.get('kind') == 'clarification_submitted')
    dismissals = sum(1 for e in events if e.get('kind') == 'clarification_dismissed')
    approvals = sum(1 for e in events if e.get('kind') == 'review_approved')
    measurements = len(volume_history)

    total_tokens = 0
    input_tokens = 0
    cached_tokens = 0
    output_tokens = 0
    reasoning_tokens = 0
    ctx_used = 0
    ctx_size = 0
    durations = []

    for ev in events:
        if ev.get('kind') in ('build_completed', 'build_failed', 'build_stopped'):
            u = ev.get('usage') or {}
            total_tokens += int(u.get('total_tokens') or 0)
            input_tokens += int(u.get('input_tokens') or 0)
            cached_tokens += int(u.get('cached_tokens') or 0)
            output_tokens += int(u.get('output_tokens') or 0)
            reasoning_tokens += int(u.get('reasoning_tokens') or u.get('thought_tokens') or 0)
            if u.get('context_used'):
                ctx_used = int(u['context_used'])
            if u.get('context_size'):
                ctx_size = int(u['context_size'])
            dur = _float_or_none(ev.get('duration_s'))
            if dur is not None and dur >= 0:
                durations.append(dur)

    prompt_denom = input_tokens + cached_tokens
    cache_hit_pct = round((cached_tokens / prompt_denom) * 100.0, 1) if prompt_denom > 0 else (
        round((cached_tokens / total_tokens) * 100.0, 1) if total_tokens > 0 and cached_tokens > 0 else None
    )
    avg_duration_s = round(sum(durations) / len(durations), 2) if durations else None
    last_duration_s = durations[-1] if durations else None

    return {
        'target_volume_mm3': round(target_vol, 2) if target_vol is not None else None,
        'measured_volume_mm3': round(measured_vol, 2) if measured_vol is not None else None,
        'volume_delta_mm3': volume_delta,
        'volume_error_pct': volume_error_pct,
        'volume_history': volume_history[-20:],
        'requirements': {
            'total': total_req,
            'passed': passed,
            'failed': failed,
            'unchecked': unchecked,
        },
        'geometry': {
            'closed': closed,
            'body_count': body_count,
            'features': features,
            'units': str(evidence.get('units') or '').upper() or None,
            'document_type': evidence.get('document_type') or None,
            'sc_exists': sc_exists,
            'step_exists': step_exists,
        },
        'interactions': {
            'total': len(events),
            'build_attempts': build_attempts,
            'clarification_requests': clar_reqs,
            'clarification_responses': clar_resps,
            'dismissals': dismissals,
            'approvals': approvals,
            'measurements': measurements,
        },
        'efficiency': {
            'total_tokens': total_tokens,
            'input_tokens': input_tokens,
            'cached_tokens': cached_tokens,
            'output_tokens': output_tokens,
            'reasoning_tokens': reasoning_tokens,
            'cache_hit_pct': cache_hit_pct,
            'last_duration_s': last_duration_s,
            'avg_duration_s': avg_duration_s,
            'context_used': ctx_used,
            'context_size': ctx_size,
        },
    }


def session_history_payload(job_id: str) -> tuple[int, dict]:
    target = sessions._resolve_session_dir(job_id)
    if target is None:
        return 404, {'ok': False, 'error': 'Unknown session'}
    return 200, {
        'ok': True,
        'job_id': target.name,
        'events': load_interactions(target),
        'analytics': compute_session_analytics(target),
    }


def record_user_clarification(payload: dict) -> tuple[int, dict]:
    """Persist user clarification answers, table edits, or dismissals into the job folder."""
    req = payload if isinstance(payload, dict) else {}
    job_id = str(req.get('job_id') or '').strip()
    target = sessions._resolve_session_dir(job_id)
    if target is None:
        return 404, {'ok': False, 'error': 'Unknown session'}

    action = str(req.get('action') or 'submitted').strip().lower()
    if action == 'dismissed':
        kind = 'clarification_dismissed'
        default_title = 'Dismissed clarification dock'
    elif action == 'copied':
        kind = 'clarification_copied'
        default_title = 'Copied clarification notes to Specifications'
    else:
        kind = 'clarification_submitted'
        default_title = 'Applied clarification response & resumed build'

    table_responses = req.get('table_responses')
    response_text = str(req.get('response_text') or '').strip()
    summary = str(req.get('doubt_text') or '').strip()

    event = append_interaction(
        target,
        kind,
        engine=str(req.get('engine') or '').strip(),
        model=str(req.get('model') or '').strip(),
        title=str(req.get('title') or default_title).strip(),
        summary=summary,
        table_responses=table_responses,
        response_text=response_text,
    )
    return 200, {
        'ok': True,
        'job_id': target.name,
        'event': event,
        'events': load_interactions(target),
        'analytics': compute_session_analytics(target),
    }


class BuildHistoryTracker:
    """Tracks one build attempt cleanly and writes lifecycle/measurement events per job."""

    def __init__(self, *, engine='', model='', kernel='', prompt='', resumed=False):
        self.engine = str(engine or '').strip().lower()
        self.model = str(model or '').strip()
        self.kernel = str(kernel or '').strip().lower()
        self.prompt = str(prompt or '').strip()
        self.resumed = bool(resumed)
        self.started_at = time.time()
        self.job_dir: Path | None = None
        self.started_logged = False
        self.completed_logged = False
        self.last_usage: dict | None = None
        self.last_volume: float | None = None
        self.last_features: int | None = None
        self.last_closed = None

    def set_job_dir(self, job_dir: str | Path | None) -> None:
        if job_dir is None:
            return
        resolved = Path(job_dir)
        if not resolved.is_dir():
            return
        self.job_dir = resolved
        if not self.started_logged:
            self.started_logged = True
            append_interaction(
                resolved,
                'build_started',
                engine=self.engine,
                model=self.model,
                title=('Resumed build checkpoint' if self.resumed else 'Started CAD build'),
                summary=self.prompt[:400] if self.prompt else '',
                status='running',
            )

    def observe_event(self, event_type: str, data: dict) -> None:
        if not isinstance(data, dict):
            return
        if data.get('job_id') and self.job_dir is None:
            cand = sessions._resolve_session_dir(str(data.get('job_id')))
            if cand is not None:
                self.set_job_dir(cand)
        if self.job_dir is None:
            return

        if event_type == 'usage':
            norm = _normalize_usage(data)
            if norm:
                self.last_usage = norm
                if norm.get('model') and not self.model:
                    self.model = norm['model']
        elif event_type == 'metrics':
            vol = _float_or_none(data.get('volume_mm3'))
            feat = _int_or_none(data.get('features'))
            if feat is not None:
                self.last_features = feat
            if data.get('closed') is not None:
                self.last_closed = bool(data.get('closed'))
            if vol is not None and (self.last_volume is None or abs(vol - self.last_volume) > 1e-4):
                self.last_volume = vol
                append_interaction(
                    self.job_dir,
                    'measurement_recorded',
                    engine=self.engine,
                    model=self.model,
                    title=f"Measured solid volume: {vol:,.1f} mm³",
                    metrics={
                        'volume_mm3': vol,
                        'closed': self.last_closed,
                        'body_count': data.get('body_count'),
                        'features': self.last_features,
                        'phase': data.get('phase') or 'measured',
                    },
                )
        elif event_type == 'complete':
            self.record_completion(data)

    def record_completion(self, data: dict) -> None:
        if self.completed_logged or self.job_dir is None or not isinstance(data, dict):
            return
        self.completed_logged = True
        elapsed = _float_or_none(data.get('elapsed_s'))
        if elapsed is None:
            elapsed = round(time.time() - self.started_at, 2)

        usage = _normalize_usage(data.get('usage')) or self.last_usage
        validation = data.get('validation') if isinstance(data.get('validation'), dict) else {}
        vol = _float_or_none(data.get('volume_mm3'))
        if vol is None:
            vol = _float_or_none(validation.get('volume_mm3')) or self.last_volume
        target_vol = _extract_expected_volume_from_validation(validation)
        closed = data.get('closed') if data.get('closed') is not None else validation.get('closed', self.last_closed)
        body_count = _int_or_none(data.get('body_count') if data.get('body_count') is not None else validation.get('body_count'))
        features = _int_or_none(data.get('features')) or self.last_features

        cancelled = bool(data.get('cancelled'))
        ok = bool(data.get('ok'))
        review_required = bool(data.get('review_required'))
        needs_input = bool(data.get('needs_input'))

        metrics_snap = {
            k: v
            for k, v in (
                ('volume_mm3', vol),
                ('target_volume_mm3', target_vol),
                ('closed', closed),
                ('body_count', body_count),
                ('features', features),
            )
            if v is not None
        }

        if vol is not None and (self.last_volume is None or abs(vol - self.last_volume) > 1e-4):
            self.last_volume = vol
            append_interaction(
                self.job_dir,
                'measurement_recorded',
                engine=self.engine,
                model=self.model,
                title=f"Final measurement: {vol:,.1f} mm³",
                metrics=metrics_snap,
            )

        if (needs_input or review_required) and not cancelled:
            review_fields = sessions._complete_review_fields(data)
            summary_txt = (
                review_fields.get('clarification')
                or review_fields.get('review_summary')
                or str(data.get('error') or '').strip()
                or 'Review required before continuing build.'
            )
            append_interaction(
                self.job_dir,
                'clarification_requested',
                engine=self.engine,
                model=self.model,
                status='needs_input' if needs_input else 'review_required',
                title='Needs clarification' if needs_input else 'Verification review required',
                summary=summary_txt,
                review_items=review_fields.get('review_items'),
                metrics=metrics_snap or None,
                dedupe_same_request=True,
            )

        if cancelled:
            end_kind = 'build_stopped'
            end_status = 'stopped'
            end_title = 'Build stopped by user'
        elif ok:
            end_kind = 'build_completed'
            end_status = 'completed'
            end_title = f"Completed {data.get('part_name') or 'model'}"
        else:
            end_kind = 'build_failed'
            end_status = 'review_required' if review_required else 'failed'
            end_title = str(data.get('error') or data.get('summary') or ('Review required' if review_required else 'Build failed'))

        append_interaction(
            self.job_dir,
            end_kind,
            engine=self.engine,
            model=self.model,
            status=end_status,
            title=end_title[:200],
            metrics=metrics_snap or None,
            usage=usage,
            duration_s=elapsed,
        )
