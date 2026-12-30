"""Monochrome (black & white) tabular PDF exporter for session measurement analytics."""

from __future__ import annotations

import html
import io
import re
import time
from typing import Any

from . import history, sessions


def _esc(value: Any, fallback: str = '-') -> str:
    text = str(value if value is not None else '').strip()
    if not text:
        text = fallback
    # Convert Unicode superscripts to clean HTML tags for base PDF font compatibility
    escaped = html.escape(text, quote=True)
    escaped = escaped.replace('mm³', 'mm<sup>3</sup>').replace('mm²', 'mm<sup>2</sup>')
    escaped = escaped.replace('—', '-')
    return escaped


def _safe_filename(title: str, job_id: str) -> str:
    base = re.sub(r'[^a-zA-Z0-9._-]+', '_', (title or job_id or 'session').strip()).strip('._-')
    if not base:
        base = re.sub(r'[^a-zA-Z0-9._-]+', '_', job_id or 'session').strip('._-') or 'session'
    return f'{base[:48]}_measurement_analytics.pdf'


def _fmt_vol(val: Any) -> str:
    if val is None or val == '':
        return '-'
    try:
        return f'{float(val):,.2f} mm³'
    except (TypeError, ValueError):
        return str(val)


def _fmt_area(val: Any) -> str:
    if val is None or val == '':
        return '-'
    try:
        return f'{float(val):,.1f} mm²'
    except (TypeError, ValueError):
        return str(val)


def _describe_measurement_row(row: dict) -> str:
    """Return an explicit engineering description for an identified measurement row."""
    cat = str(row.get('category') or '').strip().lower()
    kind = str(row.get('kind') or '').strip().lower()
    src = str(row.get('source') or '').strip()
    detail = str(row.get('detail') or '').strip()
    name = str(row.get('name') or '').strip()

    src_note = f'Source: {src}.' if src else ''
    if cat == 'volume' or kind == 'volume':
        core = detail or 'Comparison between expected blueprint volume and measured CAD solid volume.'
        return f'{core}. {src_note}'.strip().replace('..', '.')
    if cat == 'requirement':
        base = detail or f'Verified {kind or "dimensional"} specification requirement against final solid model'
        return f'{base}. {src_note}'.strip().replace('..', '.')
    if cat == 'check' or kind == 'check':
        base = detail if (detail and detail.lower() not in ('ok', 'passed', 'failed')) else ''
        if base:
            return f'{base}. {src_note}'.strip().replace('..', '.')
        status_note = f'Result: {detail}' if detail else f'Result: {row.get("status") or "checked"}'
        return f'Automated CAD verification check for {name or "model geometry"} ({status_note}). {src_note}'.strip()
    if cat == 'body' or kind == 'solid_body':
        base = f'Measured 3D solid body B-Rep volume, surface area, and watertight shell state'
        return f'{base} ({detail}). {src_note}'.strip().replace('..', '.') if detail else f'{base}. {src_note}'.strip()
    if cat == 'evidence':
        base = f'2D drawing dimension ({detail})' if detail else '2D drawing dimension callout extracted from sheet'
        return f'{base}. {src_note}'.strip().replace('..', '.')
    if cat == 'blueprint':
        base = detail or 'Numeric callout identified during initial 2D blueprint scan'
        return f'{base}. {src_note}'.strip().replace('..', '.')
    return (f'{detail}. {src_note}'.strip() if detail else f'Measurement analytics metric recorded during session. {src_note}'.strip())


def _build_summary_rows(analytics: dict, meta: dict, meas_logs: list[dict] | None = None) -> list[tuple[str, str, str]]:
    """Build strictly measurement-focused tabular summary rows with descriptions."""
    geo = analytics.get('geometry') if isinstance(analytics.get('geometry'), dict) else {}
    req = analytics.get('requirements') if isinstance(analytics.get('requirements'), dict) else {}
    latest_meas = meas_logs[-1] if isinstance(meas_logs, list) and meas_logs and isinstance(meas_logs[-1], dict) else {}

    target_vol = analytics.get('target_volume_mm3')
    measured_vol = analytics.get('measured_volume_mm3')
    delta_vol = analytics.get('volume_delta_mm3')
    err_pct = analytics.get('volume_error_pct')

    if delta_vol is not None and err_pct is not None:
        sign = '+' if delta_vol > 0 else ''
        psign = '+' if err_pct > 0 else ''
        delta_str = f'{sign}{delta_vol:,.2f} mm³ ({psign}{err_pct:.2f}%)'
    else:
        delta_str = '-'

    closed = geo.get('closed')
    if closed is None and latest_meas:
        closed = latest_meas.get('closed')
    closed_str = 'Watertight (Closed)' if closed is True else ('Open Shell (Warning)' if closed is False else 'Not Verified')
    bodies = geo.get('body_count')
    if bodies is None and latest_meas:
        bodies = latest_meas.get('body_count')
    features = geo.get('features')
    units = geo.get('units') or '-'
    doc_type = geo.get('document_type') or '-'
    req_total = int(req.get('total') or 0)
    req_passed = int(req.get('passed') or 0)
    req_failed = int(req.get('failed') or 0)
    req_unchecked = int(req.get('unchecked') or 0)
    req_summary = (
        f'{req_passed} Passed / {req_failed} Failed / {req_unchecked} Unchecked (Total {req_total})'
        if req_total > 0
        else 'No structured requirement checks recorded'
    )
    sc_ready = 'Yes' if geo.get('sc_exists') else 'No'
    step_ready = 'Yes' if geo.get('step_exists') else 'No'

    rows: list[tuple[str, str, str]] = [
        (
            'Target Blueprint Volume',
            _fmt_vol(target_vol),
            'Expected nominal solid volume parsed from blueprint notes, evidence, or session target.',
        ),
        (
            'Measured CAD Volume',
            _fmt_vol(measured_vol),
            'Final B-Rep solid volume measured directly from exported CAD geometry.',
        ),
        (
            'Volume Deviation (Delta)',
            delta_str,
            'Absolute difference (mm³) and relative percentage error between measured and target volume.',
        ),
        (
            'Solid Body Count',
            str(bodies) if bodies is not None else '-',
            'Total discrete 3D solid bodies detected in the final assembly or single-part model.',
        ),
        (
            'Topology Integrity',
            closed_str,
            'Manifold boundary check verifying whether solid faces enclose watertight volumes.',
        ),
        (
            'Executed Operations / Features',
            str(features) if features is not None else '-',
            'Total parametric CAD modeling steps and Boolean operations applied during build.',
        ),
        (
            'Requirements & Check Pass Rate',
            req_summary,
            'Aggregate pass/fail/unchecked status across dimensional and topological validation rules.',
        ),
        (
            'Unit System & Classification',
            f'{units} / {str(doc_type).replace("_", " ").title()}',
            f'Primary drawing unit standard and part/assembly classification (Native: {sc_ready}, STEP: {step_ready}).',
        ),
    ]
    return rows


def _build_body_measurement_rows(meas_logs: list[dict]) -> list[tuple[str, str, str, str, str, str]]:
    """Build Section 2 solid body and checkpoint measurement log rows."""
    out: list[tuple[str, str, str, str, str, str]] = []
    for ml in (meas_logs or [])[-30:]:
        if not isinstance(ml, dict):
            continue
        label = str(ml.get('part_number') or ml.get('label') or 'Measured Output').strip()
        src = str(ml.get('source') or 'measurement').strip()
        vol_txt = _fmt_vol(ml.get('volume_mm3'))
        area_txt = _fmt_area(ml.get('area_mm2'))
        bcount = ml.get('body_count')
        closed = ml.get('closed')
        topo_txt = 'Closed' if closed is True else ('Open' if closed is False else 'Unknown')
        bodies_info = f'{bcount} bodies ({topo_txt})' if bcount is not None else topo_txt

        bodies = ml.get('bodies') if isinstance(ml.get('bodies'), list) else []
        if bodies:
            bbox_parts = []
            for b in bodies[:3]:
                bb = b.get('bbox') if isinstance(b, dict) else None
                if isinstance(bb, list) and len(bb) == 3:
                    try:
                        bbox_parts.append(f"{b.get('name') or 'Body'}: {'x'.join(f'{float(x):g}' for x in bb)} mm")
                    except (TypeError, ValueError):
                        pass
            desc = (
                f'Recorded solid measurement snapshot with bounding boxes: {"; ".join(bbox_parts)}.'
                if bbox_parts
                else 'Recorded multi-body CAD geometry measurement snapshot with manifold status check.'
            )
        else:
            desc = f'Captured scalar CAD solid volume and boundary topology state at measurement checkpoint ({ml.get("ts") or src}).'

        out.append((label, vol_txt, area_txt, bodies_info, src, desc))
    return out


def _build_analytics_html(
    *,
    job_id: str,
    title: str,
    meta: dict,
    analytics: dict,
    ident_meas: list[dict],
    meas_logs: list[dict],
) -> str:
    """Render pure black-and-white tabular HTML suitable for PyMuPDF fitz.Story pagination."""
    summary_rows = _build_summary_rows(analytics, meta, meas_logs)
    body_rows = _build_body_measurement_rows(meas_logs)
    generated_at = time.strftime('%Y-%m-%d %H:%M:%S')
    engine = str(meta.get('engine') or '-').upper()
    kernel = str(meta.get('backend') or 'solidcraft').title()
    status = str(meta.get('status') or 'recorded').replace('_', ' ').title()

    summary_trs = '\n'.join(
        f'<tr><td class="col-metric">{_esc(m)}</td>'
        f'<td class="col-val mono">{_esc(v)}</td>'
        f'<td class="col-desc">{_esc(d)}</td></tr>'
        for m, v, d in summary_rows
    )

    body_section = ''
    if body_rows:
        body_trs = '\n'.join(
            f'<tr><td>{_esc(lbl)}</td>'
            f'<td class="mono">{_esc(vol)}</td>'
            f'<td class="mono">{_esc(area)}</td>'
            f'<td>{_esc(topo)}</td>'
            f'<td>{_esc(src)}</td>'
            f'<td>{_esc(desc)}</td></tr>'
            for lbl, vol, area, topo, src, desc in body_rows
        )
        body_section = f'''
        <h2>2. Solid Body &amp; Checkpoint Measurements ({len(body_rows)})</h2>
        <table>
          <colgroup>
            <col style="width: 17%;" />
            <col style="width: 13%;" />
            <col style="width: 11%;" />
            <col style="width: 13%;" />
            <col style="width: 13%;" />
            <col style="width: 33%;" />
          </colgroup>
          <thead>
            <tr>
              <th>Part / Snapshot</th>
              <th>Volume</th>
              <th>Surface Area</th>
              <th>Bodies &amp; Shell</th>
              <th>Source</th>
              <th>Description</th>
            </tr>
          </thead>
          <tbody>{body_trs}</tbody>
        </table>
        '''

    ident_list = ident_meas[:300]
    if ident_list:
        ident_trs = '\n'.join(
            f'<tr>'
            f'<td class="mono">{_esc(r.get("id"))}</td>'
            f'<td class="bold">{_esc(r.get("name"))}</td>'
            f'<td>{_esc(_describe_measurement_row(r))}</td>'
            f'<td class="mono">{_esc(r.get("nominal"))}</td>'
            f'<td class="mono">{_esc(r.get("actual"))}</td>'
            f'<td class="mono">{_esc(r.get("delta"))}</td>'
            f'<td class="mono status-cell">{_esc(str(r.get("status") or "identified").upper())}</td>'
            f'</tr>'
            for r in ident_list
        )
    else:
        ident_trs = (
            '<tr><td colspan="7" style="text-align:center; padding:10px;">'
            'No identified measurements or validation checks recorded for this session.'
            '</td></tr>'
        )

    sec3_num = '3' if body_rows else '2'

    return f'''<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  @page {{
    size: a4 landscape;
    margin: 28pt 30pt 36pt 30pt;
  }}
  body {{
    font-family: Helvetica, Arial, sans-serif;
    font-size: 8.5pt;
    line-height: 1.35;
    color: #000000;
    background: #FFFFFF;
    margin: 0;
    padding: 0;
  }}
  .doc-header {{
    border-bottom: 1.5pt solid #000000;
    padding-bottom: 6pt;
    margin-bottom: 10pt;
  }}
  h1 {{
    font-size: 13pt;
    font-weight: bold;
    letter-spacing: 0.4pt;
    margin: 0 0 4pt 0;
    color: #000000;
  }}
  .subtitle {{
    font-size: 8pt;
    color: #222222;
    margin: 0;
  }}
  h2 {{
    font-size: 9.5pt;
    font-weight: bold;
    margin: 11pt 0 5pt 0;
    padding-bottom: 2pt;
    border-bottom: 0.8pt solid #000000;
    color: #000000;
    page-break-after: avoid;
    break-after: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    margin-bottom: 6pt;
    font-size: 7.2pt;
  }}
  thead {{
    display: table-header-group;
  }}
  tr {{
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  th, td {{
    border: 0.5pt solid #666666;
    padding: 2.6pt 4.5pt;
    text-align: left;
    vertical-align: top;
    word-wrap: break-word;
    overflow-wrap: break-word;
    color: #000000;
  }}
  th {{
    background: #EAEAEA;
    font-weight: bold;
    font-size: 7pt;
    text-transform: uppercase;
    letter-spacing: 0.2pt;
    border-top: 1pt solid #000000;
    border-bottom: 1pt solid #000000;
  }}
  tbody tr:nth-child(even) td {{
    background: #F7F7F7;
  }}
  .meta-table td {{
    background: #FFFFFF !important;
    font-size: 7.8pt;
    padding: 3pt 5pt;
  }}
  .meta-key {{
    font-weight: bold;
    background: #F2F2F2 !important;
    width: 13%;
  }}
  .meta-val {{
    width: 20%;
  }}
  .mono {{
    font-family: Courier, monospace;
    font-size: 6.9pt;
  }}
  .bold {{
    font-weight: bold;
  }}
  .col-metric {{
    width: 22%;
    font-weight: bold;
  }}
  .col-val {{
    width: 20%;
  }}
  .col-desc {{
    width: 58%;
  }}
  .status-cell {{
    font-weight: bold;
    text-align: center;
  }}
</style>
</head>
<body>
  <div class="doc-header">
    <h1>MEASUREMENT ANALYTICS REPORT</h1>
    <p class="subtitle">SolidFlow CAD Engineering Quantitative Summary &amp; Tabular Verification Breakdown</p>
  </div>

  <table class="meta-table">
    <tbody>
      <tr>
        <td class="meta-key">Session</td>
        <td class="meta-val">{_esc(title)}</td>
        <td class="meta-key">Job ID</td>
        <td class="meta-val mono">{_esc(job_id)}</td>
        <td class="meta-key">Status</td>
        <td class="meta-val">{_esc(status)}</td>
      </tr>
      <tr>
        <td class="meta-key">Engine / Kernel</td>
        <td class="meta-val">{_esc(engine)} / {_esc(kernel)}</td>
        <td class="meta-key">Analyzed Items</td>
        <td class="meta-val mono">{len(ident_meas)}</td>
        <td class="meta-key">Generated</td>
        <td class="meta-val mono">{_esc(generated_at)}</td>
      </tr>
    </tbody>
  </table>

  <h2>1. Volume &amp; Geometric Summary</h2>
  <table>
    <thead>
      <tr>
        <th style="width:22%;">Metric</th>
        <th style="width:20%;">Measured Value</th>
        <th style="width:58%;">Description</th>
      </tr>
    </thead>
    <tbody>
      {summary_trs}
    </tbody>
  </table>

  {body_section}

  <h2>{sec3_num}. Identified Measurements &amp; Validation Checks ({len(ident_list)})</h2>
  <table>
    <colgroup>
      <col style="width: 8%;" />
      <col style="width: 13%;" />
      <col style="width: 41%;" />
      <col style="width: 12%;" />
      <col style="width: 10%;" />
      <col style="width: 8%;" />
      <col style="width: 8%;" />
    </colgroup>
    <thead>
      <tr>
        <th>ID</th>
        <th>Identified Item</th>
        <th>Description</th>
        <th>Target / Nominal</th>
        <th>Actual / Measured</th>
        <th>Tol / Delta</th>
        <th style="text-align:center;">Status</th>
      </tr>
    </thead>
    <tbody>
      {ident_trs}
    </tbody>
  </table>
</body>
</html>'''


def build_measurement_analytics_pdf(job_id: str) -> tuple[int, bytes | dict, str | None]:
    """Generate a black-and-white tabular PDF containing only measurement analytics."""
    target = sessions._resolve_session_dir(job_id)
    if target is None:
        return 404, {'ok': False, 'error': 'Unknown session'}, None

    try:
        import fitz  # PyMuPDF
    except ImportError:
        return 500, {'ok': False, 'error': 'PyMuPDF (fitz) is required to generate analytics PDF'}, None

    events, ver_logs, meas_logs, _ = history.load_effective_interactions(target)
    ident_meas = history.extract_identified_measurements(target, ver_logs=ver_logs, meas_logs=meas_logs)
    analytics = history.compute_session_analytics(target, events=events, ver_logs=ver_logs, meas_logs=meas_logs)
    meta = sessions._read_json_file(target / 'session.json') or {}
    checkpoint = sessions._read_json_file(target / 'checkpoint.json') or {}
    evidence = sessions._read_json_file(target / 'evidence.json') or {}

    title = sessions._session_title(target, checkpoint, evidence, meta) or target.name
    html_doc = _build_analytics_html(
        job_id=target.name,
        title=title,
        meta=meta,
        analytics=analytics,
        ident_meas=ident_meas,
        meas_logs=meas_logs,
    )

    bio = io.BytesIO()
    story = fitz.Story(html=html_doc)
    mediabox = fitz.paper_rect('a4-l')
    content_rect = mediabox + (30, 32, -30, -36)
    writer = fitz.DocumentWriter(bio)
    more = True
    while more:
        device = writer.begin_page(mediabox)
        more, _ = story.place(content_rect)
        story.draw(device, None)
        writer.end_page()
    writer.close()

    with fitz.open('pdf', bio.getvalue()) as pdf_doc:
        total_pages = len(pdf_doc)
        for idx, page in enumerate(pdf_doc, start=1):
            w = page.rect.width
            h = page.rect.height
            if idx > 1:
                page.insert_text(
                    fitz.Point(30, 20),
                    f'{title} - Measurement Analytics (Continued)',
                    fontname='helv',
                    fontsize=7.5,
                    color=(0.25, 0.25, 0.25),
                )
                page.draw_line(
                    fitz.Point(30, 24),
                    fitz.Point(w - 30, 24),
                    color=(0.6, 0.6, 0.6),
                    width=0.4,
                )
            page.draw_line(
                fitz.Point(30, h - 26),
                fitz.Point(w - 30, h - 26),
                color=(0.45, 0.45, 0.45),
                width=0.5,
            )
            page.insert_text(
                fitz.Point(30, h - 14),
                f'SolidFlow CAD - Measurement Analytics Report ({target.name})',
                fontname='helv',
                fontsize=7.5,
                color=(0.2, 0.2, 0.2),
            )
            page.insert_text(
                fitz.Point(w - 78, h - 14),
                f'Page {idx} of {total_pages}',
                fontname='helv',
                fontsize=7.5,
                color=(0.2, 0.2, 0.2),
            )

        out_bytes = pdf_doc.tobytes(garbage=3, deflate=True)
    filename = _safe_filename(title, target.name)
    return 200, out_bytes, filename
