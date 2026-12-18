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


def _file_iso_mtime(path: Path) -> str:
    try:
        return time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(path.stat().st_mtime))
    except OSError:
        return ''


def _unwrap_mcp_json(data):
    if isinstance(data, dict) and isinstance(data.get('content'), list):
        for part in data['content']:
            if isinstance(part, dict) and isinstance(part.get('text'), str):
                try:
                    parsed = json.loads(part['text'])
                    if isinstance(parsed, (dict, list)):
                        return parsed
                except Exception:
                    continue
    return data


def _extract_bodies_stats(bodies_raw):
    bodies = []
    if not isinstance(bodies_raw, list):
        return bodies
    for idx, b in enumerate(bodies_raw[:20]):
        if not isinstance(b, dict):
            continue
        vol = _float_or_none(b.get('volume_mm3') if b.get('volume_mm3') is not None else b.get('volume'))
        area = _float_or_none(b.get('area_mm2'))
        bbox_raw = b.get('bbox')
        bbox = None
        if isinstance(bbox_raw, dict) and isinstance(bbox_raw.get('min'), list) and isinstance(bbox_raw.get('max'), list):
            if len(bbox_raw['min']) == 3 and len(bbox_raw['max']) == 3:
                try:
                    bbox = [
                        round(abs(float(bbox_raw['max'][i]) - float(bbox_raw['min'][i])), 2)
                        for i in range(3)
                    ]
                except (TypeError, ValueError):
                    bbox = None
        elif isinstance(bbox_raw, list) and len(bbox_raw) == 3:
            try:
                bbox = [round(float(v), 2) for v in bbox_raw]
            except (TypeError, ValueError):
                bbox = None
        bodies.append({
            'name': _clean_text(b.get('name') or f'Body {idx + 1}', 80),
            'volume_mm3': round(vol, 2) if vol is not None else None,
            'area_mm2': round(area, 2) if area is not None else None,
            'closed': b.get('closed') if b.get('closed') is not None else None,
            'bbox': bbox,
        })
    return bodies


def extract_measurement_logs(job_dir: str | Path, events: list[dict] | None = None) -> list[dict]:
    """Collect normalized per-part, per-body, and checkpoint geometry measurements from disk."""
    target = Path(job_dir)
    if not target.is_dir():
        return []

    records = []
    seen_keys = set()

    def _add_record(*, source: str, ts: str, label: str, part_number: str = '',
                    volume_mm3=None, area_mm2=None, closed=None, body_count=None,
                    bodies=None, features=None):
        vol_val = _float_or_none(volume_mm3)
        bodies_list = bodies or []
        if vol_val is None and bodies_list:
            vols = [b['volume_mm3'] for b in bodies_list if b.get('volume_mm3') is not None]
            if vols:
                vol_val = sum(vols)
        area_val = _float_or_none(area_mm2)
        if area_val is None and bodies_list:
            areas = [b['area_mm2'] for b in bodies_list if b.get('area_mm2') is not None]
            if areas:
                area_val = sum(areas)
        if body_count is None and bodies_list:
            body_count = len(bodies_list)
        if closed is None and bodies_list:
            closed_flags = [b['closed'] for b in bodies_list if b.get('closed') is not None]
            if closed_flags:
                closed = all(bool(x) for x in closed_flags)
        if vol_val is None and not bodies_list:
            return
        dedupe_key = (
            (part_number or label).strip().lower(),
            round(vol_val, 1) if vol_val is not None else None,
            int(body_count) if body_count is not None else None,
            source,
        )
        if dedupe_key in seen_keys:
            return
        seen_keys.add(dedupe_key)
        records.append({
            'id': f"meas_{len(records) + 1}",
            'ts': ts or '',
            'source': source,
            'label': _clean_text(label, 140),
            'part_number': _clean_text(part_number, 64),
            'volume_mm3': round(vol_val, 2) if vol_val is not None else None,
            'area_mm2': round(area_val, 2) if area_val is not None else None,
            'closed': closed,
            'body_count': _int_or_none(body_count),
            'features': _int_or_none(features),
            'bodies': bodies_list,
        })

    # 1. Recorded interaction measurements
    for ev in (events or []):
        m = ev.get('metrics') or {}
        if m.get('volume_mm3') is not None:
            _add_record(
                source='interactions',
                ts=ev.get('ts', ''),
                label=ev.get('title') or ev.get('kind', '').replace('_', ' ').title(),
                volume_mm3=m.get('volume_mm3'),
                closed=m.get('closed'),
                body_count=m.get('body_count'),
                features=m.get('features'),
            )

    # 2. Batch measurements.json / measurement.json
    for fname in ('measurements.json', 'measurement.json'):
        fpath = target / fname
        raw = _unwrap_mcp_json(sessions._read_json_file(fpath))
        ts = _file_iso_mtime(fpath) if fpath.is_file() else ''
        if isinstance(raw, list):
            for idx, item in enumerate(raw[:30]):
                if not isinstance(item, dict):
                    continue
                pn = str(item.get('pn') or item.get('part_number') or item.get('name') or f'Config {idx + 1}')
                bodies = _extract_bodies_stats(
                    (item.get('bodies_data') or {}).get('bodies') if isinstance(item.get('bodies_data'), dict)
                    else item.get('bodies')
                )
                vol = item.get('volume_mm3') if item.get('volume_mm3') is not None else item.get('volume')
                _add_record(
                    source=fname,
                    ts=ts,
                    label=pn,
                    part_number=pn,
                    volume_mm3=vol,
                    closed=item.get('closed'),
                    body_count=item.get('bodies') if isinstance(item.get('bodies'), int) else len(bodies) or None,
                    bodies=bodies,
                )
        elif isinstance(raw, dict):
            bodies = _extract_bodies_stats(
                (raw.get('bodies_data') or {}).get('bodies') if isinstance(raw.get('bodies_data'), dict)
                else raw.get('bodies')
            )
            vol = raw.get('volume_mm3') if raw.get('volume_mm3') is not None else raw.get('volume')
            if vol is not None or bodies:
                _add_record(
                    source=fname,
                    ts=ts,
                    label=str(raw.get('pn') or raw.get('part_number') or fname),
                    part_number=str(raw.get('pn') or raw.get('part_number') or ''),
                    volume_mm3=vol,
                    closed=raw.get('closed'),
                    body_count=raw.get('body_count'),
                    bodies=bodies,
                )

    # 3. Per-part *_measure.json files (e.g. A1008367005_measure.json, resumed_006_measure.json)
    measure_files = sorted(
        list(target.glob('*_measure.json')),
        key=lambda p: p.stat().st_mtime if p.exists() else 0,
    )
    for fpath in measure_files[:30]:
        raw = _unwrap_mcp_json(sessions._read_json_file(fpath))
        if not isinstance(raw, dict):
            continue
        bodies = _extract_bodies_stats(raw.get('bodies'))
        vol = raw.get('volume_mm3') if raw.get('volume_mm3') is not None else raw.get('volume')
        label = fpath.stem.replace('_measure', '')
        _add_record(
            source=fpath.name,
            ts=_file_iso_mtime(fpath),
            label=label,
            part_number=label if label.upper().startswith('A') else '',
            volume_mm3=vol,
            closed=raw.get('closed'),
            body_count=raw.get('body_count'),
            bodies=bodies,
        )

    # 4. CAD validation configuration measures (e.g. cad_validation.json, *_validation.json)
    cad_val_files = [target / 'cad_validation.json'] + sorted(target.glob('*_validation.json'))
    for fpath in cad_val_files[:20]:
        if not fpath.is_file() or fpath.name == 'validation.json':
            continue
        raw = sessions._read_json_file(fpath)
        if not isinstance(raw, dict):
            continue
        ts = _file_iso_mtime(fpath)
        configs = raw.get('configurations') if isinstance(raw.get('configurations'), list) else [raw]
        for cfg in configs[:16]:
            if not isinstance(cfg, dict):
                continue
            meas = cfg.get('measure') if isinstance(cfg.get('measure'), dict) else cfg
            bodies = _extract_bodies_stats(meas.get('bodies'))
            if not bodies and meas.get('volume_mm3') is None:
                continue
            pns = cfg.get('part_numbers') if isinstance(cfg.get('part_numbers'), list) else []
            pn_label = ' / '.join(str(x) for x in pns[:4]) if pns else fpath.stem
            _add_record(
                source=fpath.name,
                ts=ts,
                label=pn_label,
                part_number=str(pns[0]) if pns else '',
                volume_mm3=meas.get('volume_mm3'),
                closed=meas.get('closed'),
                body_count=meas.get('body_count'),
                bodies=bodies,
            )

    # 5. Fallback to validation.json / session.json if still empty
    val = sessions._read_json_file(target / 'validation.json') or {}
    meta = sessions._read_json_file(target / 'session.json') or {}
    if not records:
        v = _float_or_none(val.get('volume_mm3')) or _float_or_none(meta.get('volume_mm3'))
        if v is not None:
            _add_record(
                source='validation.json' if val.get('volume_mm3') is not None else 'session.json',
                ts=str(meta.get('updated_at') or ''),
                label=str(meta.get('part_name') or meta.get('name') or target.name),
                volume_mm3=v,
                closed=val.get('closed'),
                body_count=val.get('body_count'),
                features=meta.get('features'),
            )

    return records


def _extract_checks_from_validation_dict(v: dict) -> list[dict]:
    out = []
    if not isinstance(v, dict):
        return out
    for chk in (v.get('checks') or []):
        if isinstance(chk, dict):
            out.append({
                'id': _clean_text(chk.get('id') or chk.get('name') or 'check', 80),
                'status': str(chk.get('status') or ('passed' if chk.get('ok') else 'failed' if chk.get('ok') is False else 'unchecked')).lower(),
                'detail': _clean_text(chk.get('detail') or chk.get('message') or '', 200),
                'expected': chk.get('expected') if chk.get('expected') is not None else chk.get('expected_mm3'),
                'actual': chk.get('actual') if chk.get('actual') is not None else chk.get('actual_mm3'),
            })
    art = v.get('artifacts')
    if isinstance(art, dict):
        for chk in (art.get('checks') or []):
            if isinstance(chk, dict):
                out.append({
                    'id': _clean_text(chk.get('name') or chk.get('id') or 'artifact', 80),
                    'status': 'passed' if chk.get('ok') else ('failed' if chk.get('ok') is False else str(chk.get('status') or 'info').lower()),
                    'detail': _clean_text(chk.get('detail') or chk.get('path') or '', 200),
                    'expected': None,
                    'actual': None,
                })
    return out


def extract_verification_logs(job_dir: str | Path) -> list[dict]:
    """Collect structured verification, automated-check, and engineering review logs from disk."""
    target = Path(job_dir)
    if not target.is_dir():
        return []

    logs = []
    candidates = [
        'validation.json',
        'final_validation.json',
        'pre_save_validation.json',
        'resumed_final_validation.json',
        'validation_before_final_resume.json',
        'cad_validation_before_final_resume.json',
        'validation_report.json',
        'cad_validation.json',
        'cad_review_notes.json',
        'resume_review.json',
        'modeling_review.json',
        'resume_primary_verification.json',
        'resume_primary_interference.json',
    ]
    seen_files = set()
    ordered_paths = []
    for name in candidates:
        p = target / name
        if p.is_file() and p.name not in seen_files:
            seen_files.add(p.name)
            ordered_paths.append(p)
    for pattern in ('*_automated_checks.json', '*_validation.json'):
        for p in sorted(target.glob(pattern)):
            if p.is_file() and p.name not in seen_files:
                seen_files.add(p.name)
                ordered_paths.append(p)

    for p in ordered_paths[:30]:
        raw = sessions._read_json_file(p)
        if raw is None:
            continue
        ts = _file_iso_mtime(p)
        items = raw if isinstance(raw, list) else [raw]
        for idx, entry in enumerate(items[:10]):
            if not isinstance(entry, dict):
                continue
            checks = _extract_checks_from_validation_dict(entry)
            findings = [_clean_text(f, 300) for f in (entry.get('findings') or []) if f]
            assumptions = [_clean_text(a, 240) for a in (entry.get('assumptions') or []) if a]
            review_items = _normalize_review_items(entry.get('review_items'))
            vol = _float_or_none(entry.get('volume_mm3') or entry.get('measured_volume_mm3'))
            closed = entry.get('closed')
            body_count = _int_or_none(entry.get('body_count'))

            # Skip empty placeholder validation dicts when they carry no useful verification info
            has_signal = bool(
                checks
                or findings
                or assumptions
                or review_items
                or vol is not None
                or entry.get('configurations')
                or entry.get('omitted_feature')
                or entry.get('review_summary')
                or entry.get('clarification')
                or entry.get('status')
            )
            if not has_signal:
                continue

            status_raw = str(entry.get('status') or '').strip().lower()
            if entry.get('ok') is False or 'fail' in status_raw or 'blocked' in status_raw:
                norm_status = 'review_required' if entry.get('review_required') else ('failed' if entry.get('ok') is False else 'warn')
            elif entry.get('review_required') or 'review' in status_raw or entry.get('needs_input'):
                norm_status = 'review_required'
            elif entry.get('ok') is True or 'complete' in status_raw or 'pass' in status_raw:
                norm_status = 'passed'
            else:
                norm_status = 'info'

            pns = entry.get('part_numbers') if isinstance(entry.get('part_numbers'), list) else []
            title = str(
                entry.get('title')
                or (' / '.join(str(x) for x in pns[:4]) if pns else '')
                or f"{p.stem}" + (f" #{idx + 1}" if len(items) > 1 else '')
            ).strip()
            summary = _clean_text(
                entry.get('review_summary')
                or entry.get('clarification')
                or (f"Omitted: {entry.get('omitted_feature')}" if entry.get('omitted_feature') else '')
                or '',
                500,
            )

            # Expand configurations summary from cad_validation.json if present
            if isinstance(entry.get('configurations'), list):
                for cfg in entry['configurations'][:10]:
                    if not isinstance(cfg, dict):
                        continue
                    c_pns = ' / '.join(str(x) for x in (cfg.get('part_numbers') or [])[:3]) or 'Config'
                    meas = cfg.get('measure') if isinstance(cfg.get('measure'), dict) else {}
                    c_bodies = meas.get('bodies') if isinstance(meas.get('bodies'), list) else []
                    all_closed = bool(c_bodies) and all(bool(b.get('closed')) for b in c_bodies if isinstance(b, dict))
                    tot_v = sum(float(b.get('volume_mm3') or 0) for b in c_bodies if isinstance(b, dict))
                    checks.append({
                        'id': c_pns,
                        'status': 'passed' if all_closed or not c_bodies else 'warn',
                        'detail': f"{len(c_bodies)} bodies · {tot_v:,.1f} mm³" if c_bodies else str(cfg.get('status') or 'verified'),
                        'expected': None,
                        'actual': None,
                    })

            logs.append({
                'id': f"ver_{len(logs) + 1}",
                'ts': ts,
                'source': p.name,
                'title': _clean_text(title, 160),
                'status': norm_status,
                'summary': summary,
                'volume_mm3': round(vol, 2) if vol is not None else None,
                'closed': closed,
                'body_count': body_count,
                'checks': checks[:24],
                'findings': findings[:12],
                'assumptions': assumptions[:10],
                'review_items': review_items,
            })

    return logs


def _synthesize_legacy_events(
    job_dir: Path,
    meas_logs: list[dict] | None = None,
    ver_logs: list[dict] | None = None,
) -> list[dict]:
    """Build clean chronological events from artifacts on disk when interactions.json is absent."""
    meta = sessions._read_json_file(job_dir / 'session.json') or {}
    val = sessions._read_json_file(job_dir / 'validation.json') or {}
    mod_rev = sessions._read_json_file(job_dir / 'modeling_review.json') or {}
    res_rev = sessions._read_json_file(job_dir / 'resume_review.json') or {}

    if not meta and not val and not (meas_logs or ver_logs):
        return []

    events = []
    engine = str(meta.get('engine') or '').strip().lower()
    model = str(meta.get('model') or '').strip()
    created_ts = str(meta.get('created_at') or _file_iso_mtime(job_dir / 'session.json') or '')
    updated_ts = str(meta.get('updated_at') or _file_iso_mtime(job_dir / 'validation.json') or created_ts)

    events.append({
        'id': 'syn_start',
        'ts': created_ts,
        'kind': 'build_started',
        'engine': engine,
        'model': model,
        'status': 'running',
        'title': f"Started CAD session: {meta.get('name') or job_dir.name}",
        'summary': _clean_text(meta.get('prompt') or '', 400),
        'synthetic': True,
    })

    rev_text = _clean_text(
        val.get('clarification')
        or val.get('review_summary')
        or res_rev.get('status')
        or (f"Review status: {mod_rev.get('status')} — {mod_rev.get('title')}" if mod_rev else '')
        or '',
        1200,
    )
    rev_items = _normalize_review_items(val.get('review_items'))
    if rev_text or rev_items or meta.get('status') == 'review_required' or val.get('review_required') or val.get('needs_input'):
        events.append({
            'id': 'syn_clarify',
            'ts': updated_ts,
            'kind': 'clarification_requested',
            'engine': engine,
            'model': model,
            'status': 'needs_input' if val.get('needs_input') else 'review_required',
            'title': 'Verification / Design Review Note',
            'summary': rev_text or 'Review required on built geometry.',
            'review_items': rev_items,
            'synthetic': True,
        })

    for idx, ml in enumerate((meas_logs or [])[:6]):
        events.append({
            'id': f"syn_meas_{idx + 1}",
            'ts': ml.get('ts') or updated_ts,
            'kind': 'measurement_recorded',
            'engine': engine,
            'model': model,
            'title': f"Measured {ml.get('label') or 'model'}: {ml['volume_mm3']:,.1f} mm³" if ml.get('volume_mm3') is not None else f"Measured {ml.get('label') or 'model'}",
            'summary': f"Source: {ml.get('source', '')}",
            'metrics': {
                'volume_mm3': ml.get('volume_mm3'),
                'closed': ml.get('closed'),
                'body_count': ml.get('body_count'),
                'features': ml.get('features'),
            },
            'synthetic': True,
        })

    checkpoint = sessions._read_json_file(job_dir / 'checkpoint.json') or {}
    status = sessions._session_status(checkpoint, val, meta, job_dir=job_dir)
    end_kind = 'build_completed' if status == 'completed' else ('build_stopped' if status == 'stopped' else 'build_failed')
    if status in ('completed', 'review_required', 'failed', 'stopped', 'timed_out'):
        events.append({
            'id': 'syn_end',
            'ts': updated_ts,
            'kind': end_kind,
            'engine': engine,
            'model': model,
            'status': status,
            'title': f"{status.replace('_', ' ').title()}: {meta.get('part_name') or meta.get('name') or job_dir.name}",
            'summary': _clean_text(meta.get('failure_reason') or val.get('review_summary') or '', 400),
            'metrics': {
                k: v
                for k, v in (
                    ('volume_mm3', _float_or_none(val.get('volume_mm3')) or _float_or_none(meta.get('volume_mm3'))),
                    ('closed', val.get('closed')),
                    ('body_count', _int_or_none(val.get('body_count'))),
                    ('features', _int_or_none(meta.get('features'))),
                )
                if v is not None
            } or None,
            'synthetic': True,
        })

    return events


def load_effective_interactions(job_dir: str | Path) -> tuple[list[dict], list[dict], list[dict], bool]:
    """Return (events, verification_logs, measurement_logs, has_synthetic_history)."""
    target = Path(job_dir)
    if not target.is_dir():
        return [], [], [], False
    real_events = load_interactions(target)
    meas_logs = extract_measurement_logs(target, real_events)
    ver_logs = extract_verification_logs(target)
    if real_events:
        return real_events, ver_logs, meas_logs, False
    syn_events = _synthesize_legacy_events(target, meas_logs, ver_logs)
    return syn_events, ver_logs, meas_logs, bool(syn_events)


def _extract_expected_volume_from_validation(validation: dict) -> float | None:
    if not isinstance(validation, dict):
        return None
    for chk in (validation.get('checks') or []):
        if isinstance(chk, dict) and chk.get('expected_mm3') is not None:
            val = _float_or_none(chk.get('expected_mm3'))
            if val is not None and val > 0:
                return val
    return None


def compute_session_analytics(
    job_dir: str | Path,
    *,
    events: list[dict] | None = None,
    ver_logs: list[dict] | None = None,
    meas_logs: list[dict] | None = None,
) -> dict:
    """Aggregate target vs measured geometry, requirement pass rates, and interaction stats."""
    target = Path(job_dir)
    if events is None or ver_logs is None or meas_logs is None:
        eff_events, eff_ver, eff_meas, _ = load_effective_interactions(target)
        events = eff_events if events is None else events
        ver_logs = eff_ver if ver_logs is None else ver_logs
        meas_logs = eff_meas if meas_logs is None else meas_logs

    validation = sessions._read_json_file(target / 'validation.json') or {}
    evidence = sessions._read_json_file(target / 'evidence.json') or {}
    checkpoint = sessions._read_json_file(target / 'checkpoint.json') or {}
    meta = sessions._read_json_file(target / 'session.json') or {}
    measurement_file = sessions._read_json_file(target / 'measurement.json') or {}

    target_vol = (
        _extract_expected_volume_from_validation(validation)
        or _float_or_none(meta.get('target_volume_mm3'))
        or _float_or_none(evidence.get('target_volume_mm3') or evidence.get('target_vol'))
        or _float_or_none(measurement_file.get('expected_volume_mm3') if isinstance(measurement_file, dict) else None)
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
    if not volume_history and meas_logs:
        for m in meas_logs[:20]:
            if m.get('volume_mm3') is not None:
                volume_history.append({
                    'id': m.get('id', ''),
                    'ts': m.get('ts', ''),
                    'kind': 'measurement_recorded',
                    'engine': m.get('source', ''),
                    'volume_mm3': m['volume_mm3'],
                    'closed': m.get('closed'),
                    'features': m.get('features'),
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
    if total_req == 0 and ver_logs:
        all_checks = []
        seen_chk_keys = set()
        for vl in ver_logs:
            for c in (vl.get('checks') or []):
                key = (vl.get('source', ''), c.get('id', ''), c.get('status', ''))
                if key not in seen_chk_keys:
                    seen_chk_keys.add(key)
                    all_checks.append(c)
        if all_checks:
            passed = sum(1 for c in all_checks if c.get('status') in ('passed', 'ok'))
            failed = sum(1 for c in all_checks if c.get('status') in ('failed', 'fail'))
            unchecked = len(all_checks) - passed - failed
            total_req = len(all_checks)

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
    measurements = max(len(volume_history), len(meas_logs or []))
    verifications = len(ver_logs or [])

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
            'verifications': verifications,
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
    events, ver_logs, meas_logs, synthetic = load_effective_interactions(target)
    analytics = compute_session_analytics(target, events=events, ver_logs=ver_logs, meas_logs=meas_logs)
    return 200, {
        'ok': True,
        'job_id': target.name,
        'events': events,
        'verification_logs': ver_logs,
        'measurement_logs': meas_logs,
        'has_synthetic_history': synthetic,
        'analytics': analytics,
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
    events, ver_logs, meas_logs, synthetic = load_effective_interactions(target)
    return 200, {
        'ok': True,
        'job_id': target.name,
        'event': event,
        'events': events,
        'verification_logs': ver_logs,
        'measurement_logs': meas_logs,
        'has_synthetic_history': synthetic,
        'analytics': compute_session_analytics(target, events=events, ver_logs=ver_logs, meas_logs=meas_logs),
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
