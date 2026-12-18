/* Modular Right-Side Clarification History, Verification Logs & Measurements Analytics Rail */

import { state, studioActions, getSession } from './state.js';
import { appendLog, copyTextToClipboard, showToast, triggerHandoffReveal } from './feedback.js';

const RAIL_OPEN_KEY = 'solidflow.layout.history_open';
const RAIL_WIDTH_KEY = 'solidflow.layout.history_w';

const EVENT_META = {
  clarification_requested: { label: 'Clarification Needed', cls: 'kind-doubt', group: 'doubts' },
  build_review_required: { label: 'Review Required', cls: 'kind-doubt', group: 'doubts' },
  clarification_submitted: { label: 'Applied & Continued', cls: 'kind-response', group: 'responses' },
  clarification_copied: { label: 'Copied to Specs', cls: 'kind-response', group: 'responses' },
  clarification_dismissed: { label: 'Dismissed Doubt', cls: 'kind-muted', group: 'responses' },
  review_approved: { label: 'Review Approved', cls: 'kind-ok', group: 'responses' },
  build_started: { label: 'Build Started', cls: 'kind-muted', group: 'builds' },
  build_completed: { label: 'Build Completed', cls: 'kind-ok', group: 'builds' },
  build_failed: { label: 'Build Failed', cls: 'kind-err', group: 'builds' },
  build_stopped: { label: 'Build Stopped', cls: 'kind-muted', group: 'builds' },
  measurement_recorded: { label: 'Measurement Recorded', cls: 'kind-ok', group: 'builds' },
};

function escapeHtml(raw) {
  return String(raw ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtVol(value) {
  const num = Number(value);
  if (value == null || !Number.isFinite(num)) return '—';
  if (Math.abs(num) >= 100) return `${num.toLocaleString(undefined, { maximumFractionDigits: 1 })} mm³`;
  return `${num.toFixed(2)} mm³`;
}

function fmtSignedVol(value) {
  const num = Number(value);
  if (value == null || !Number.isFinite(num)) return '—';
  const sign = num > 0 ? '+' : '';
  return `${sign}${num.toLocaleString(undefined, { maximumFractionDigits: 1 })} mm³`;
}

function fmtTokens(value) {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return '—';
  if (num >= 1000000) return `${(num / 1000000).toFixed(2)}M`;
  if (num >= 1000) return `${(num / 1000).toFixed(1)}k`;
  return String(Math.round(num));
}

function fmtTimeShort(raw) {
  if (!raw) return '';
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function formatTableEntries(entries) {
  if (!Array.isArray(entries) || !entries.length) return '';
  return entries
    .filter(e => e && (e.review || e.correction))
    .map((e, i) => {
      const parts = [`${i + 1}. ${e.item || `Item ${i + 1}`}`];
      if (e.review) parts.push(`   - Review: ${e.review}`);
      if (e.correction) parts.push(`   - Decision/answer: ${e.correction}`);
      return parts.join('\n');
    })
    .join('\n');
}

function eventCopyableText(ev) {
  if (!ev) return '';
  const tableText = formatTableEntries(ev.table_responses);
  if (ev.response_text) return String(ev.response_text).trim();
  if (tableText) return tableText;
  if (ev.doubt_text) return String(ev.doubt_text).trim();
  if (ev.summary) return String(ev.summary).trim();
  if (ev.title) return String(ev.title).trim();
  return '';
}

function updateRailCounts() {
  const evCount = Array.isArray(state.historyEvents) ? state.historyEvents.length : 0;
  const verCount = Array.isArray(state.historyVerificationLogs) ? state.historyVerificationLogs.length : 0;
  const measCount = Array.isArray(state.historyMeasurementLogs) ? state.historyMeasurementLogs.length : 0;
  const headerTotal = evCount > 0 ? evCount : (verCount + measCount);

  const headerBadge = document.getElementById('historyRailHeaderBadge');
  const railBadge = document.getElementById('historyRailCountBadge');
  const verBadge = document.getElementById('railVerCountBadge');
  const measBadge = document.getElementById('railMeasCountBadge');
  const tlBadge = document.getElementById('railTimelineCountBadge');

  if (headerBadge) headerBadge.textContent = String(headerTotal);
  if (railBadge) railBadge.textContent = String(headerTotal);
  if (verBadge) verBadge.textContent = String(verCount);
  if (measBadge) measBadge.textContent = String(measCount);
  if (tlBadge) tlBadge.textContent = String(evCount);
}

export function applyHistoryRailState() {
  const main = document.querySelector('main');
  const toggleBtn = document.getElementById('btnHistoryRailToggle');
  const open = Boolean(state.historyRailOpen);
  if (main) main.classList.toggle('is-history-collapsed', !open);
  if (toggleBtn) toggleBtn.setAttribute('aria-pressed', open ? 'true' : 'false');
}

export function toggleHistoryRail(force) {
  const next = typeof force === 'boolean' ? force : !state.historyRailOpen;
  state.historyRailOpen = next;
  try { localStorage.setItem(RAIL_OPEN_KEY, next ? '1' : '0'); } catch (e) {}
  applyHistoryRailState();
  if (next && !state.historyEvents.length && !state.historyVerificationLogs.length && !state.historyMeasurementLogs.length) {
    const targetId = state.activeSessionId || state.pendingSessionId || state.lastResumableJobId;
    if (targetId) loadSessionHistory(targetId, { quiet: true });
  }
}

export function clearHistoryRail() {
  ++state._historySeq;
  state.historyJobId = null;
  state.historyEvents = [];
  state.historyVerificationLogs = [];
  state.historyMeasurementLogs = [];
  state.historyAnalytics = null;
  const titleEl = document.getElementById('historyRailSessionTitle');
  if (titleEl) titleEl.textContent = 'No active session selected';
  const statusEl = document.getElementById('railAnalyticsStatus');
  if (statusEl) statusEl.textContent = '—';
  updateRailCounts();
  renderMeasurementsAnalytics(null, null);
  renderVerificationLogs([]);
  renderMeasurementLogs([]);
  renderHistoryTimeline([], state.historyFilter);
}

export function setHistoryFilter(filter, btn) {
  state.historyFilter = filter || 'all';
  document.querySelectorAll('.history-filter-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.hfilter === state.historyFilter);
  });
  renderHistoryTimeline(state.historyEvents, state.historyFilter);
}

function renderVolumeBarSvg(targetVol, measuredVol, errPct) {
  if (targetVol == null && measuredVol == null) return '';
  const tVal = Number.isFinite(Number(targetVol)) ? Math.max(0, Number(targetVol)) : 0;
  const mVal = Number.isFinite(Number(measuredVol)) ? Math.max(0, Number(measuredVol)) : 0;
  const maxVal = Math.max(tVal, mVal, 1);
  const tWidth = tVal > 0 ? Math.max(6, Math.round((tVal / maxVal) * 165)) : 0;
  const mWidth = mVal > 0 ? Math.max(6, Math.round((mVal / maxVal) * 165)) : 0;
  const mColor = (errPct != null && Math.abs(errPct) <= 2.0)
    ? 'var(--ok-text)'
    : (errPct != null && Math.abs(errPct) > 8.0 ? 'var(--warn-text)' : 'var(--accent)');
  const errText = errPct != null ? `${errPct > 0 ? '+' : ''}${errPct.toFixed(2)}% err` : 'Target vs Measured';

  return `
    <div class="rail-svg-box">
      <div class="rail-svg-caption">
        <span>Volume Comparison</span>
        <span style="font-family:'JetBrains Mono',monospace;">${escapeHtml(errText)}</span>
      </div>
      <svg viewBox="0 0 260 44" aria-label="Target vs Measured Volume">
        <text x="0" y="13" font-size="9.5" fill="var(--ink-muted)" font-family="Inter, sans-serif">Target</text>
        <rect x="52" y="4" width="168" height="10" rx="3" fill="var(--bg-muted)"></rect>
        ${tWidth ? `<rect x="52" y="4" width="${tWidth}" height="10" rx="3" fill="var(--ink-muted)" opacity="0.72"></rect>` : ''}
        <text x="258" y="13" text-anchor="end" font-size="9.5" fill="var(--ink-secondary)" font-family="JetBrains Mono, monospace">${escapeHtml(targetVol != null ? Number(targetVol).toFixed(0) : '—')}</text>
        <text x="0" y="33" font-size="9.5" fill="var(--ink-muted)" font-family="Inter, sans-serif">Measured</text>
        <rect x="52" y="24" width="168" height="10" rx="3" fill="var(--bg-muted)"></rect>
        ${mWidth ? `<rect x="52" y="24" width="${mWidth}" height="10" rx="3" fill="${mColor}"></rect>` : ''}
        <text x="258" y="33" text-anchor="end" font-size="9.5" fill="var(--ink-primary)" font-family="JetBrains Mono, monospace">${escapeHtml(measuredVol != null ? Number(measuredVol).toFixed(0) : '—')}</text>
      </svg>
    </div>
  `;
}

function renderVolumeTrendSvg(history, targetVol) {
  const pts = Array.isArray(history)
    ? history.filter(h => h && h.volume_mm3 != null && Number.isFinite(Number(h.volume_mm3)))
    : [];
  if (pts.length < 2) return '';
  const values = pts.map(p => Number(p.volume_mm3));
  const ref = Number.isFinite(Number(targetVol)) ? Number(targetVol) : null;
  const allVals = ref != null ? [...values, ref] : values;
  const minV = Math.min(...allVals);
  const maxV = Math.max(...allVals);
  const span = Math.max(maxV - minV, maxV * 0.05, 1);
  const w = 256;
  const h = 42;
  const padX = 8;
  const padY = 7;
  const coords = values.map((v, i) => {
    const x = padX + (i / Math.max(1, values.length - 1)) * (w - padX * 2);
    const y = h - padY - ((v - minV) / span) * (h - padY * 2);
    return { x: Number(x.toFixed(1)), y: Number(y.toFixed(1)), v };
  });
  const poly = coords.map(c => `${c.x},${c.y}`).join(' ');
  const refY = ref != null
    ? Number((h - padY - ((ref - minV) / span) * (h - padY * 2)).toFixed(1))
    : null;

  return `
    <div class="rail-svg-box">
      <div class="rail-svg-caption">
        <span>Volume Progression (${pts.length} pts)</span>
        <span style="font-family:'JetBrains Mono',monospace;">Latest: ${escapeHtml(fmtVol(values[values.length - 1]))}</span>
      </div>
      <svg viewBox="0 0 ${w} ${h}" aria-label="Volume progression trend">
        ${refY != null ? `<line x1="${padX}" y1="${refY}" x2="${w - padX}" y2="${refY}" stroke="var(--ink-muted)" stroke-width="1" stroke-dasharray="3 3" opacity="0.65"></line>` : ''}
        <polyline fill="none" stroke="var(--accent)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" points="${poly}"></polyline>
        ${coords.map(c => `<circle cx="${c.x}" cy="${c.y}" r="2.8" fill="var(--bg-surface)" stroke="var(--accent)" stroke-width="1.8"></circle>`).join('')}
      </svg>
    </div>
  `;
}

export function renderMeasurementsAnalytics(analytics, session = null) {
  const container = document.getElementById('railAnalyticsBody');
  const statusEl = document.getElementById('railAnalyticsStatus');
  if (!container) return;

  const targetVol = analytics && analytics.target_volume_mm3 != null
    ? analytics.target_volume_mm3
    : (session && session.target_volume_mm3 != null ? session.target_volume_mm3 : null);
  const measuredVol = analytics && analytics.measured_volume_mm3 != null
    ? analytics.measured_volume_mm3
    : (session && session.volume_mm3 != null ? session.volume_mm3 : null);
  const deltaVol = analytics && analytics.volume_delta_mm3 != null
    ? analytics.volume_delta_mm3
    : (targetVol != null && measuredVol != null ? Number(measuredVol) - Number(targetVol) : null);
  const errPct = analytics && analytics.volume_error_pct != null
    ? analytics.volume_error_pct
    : (targetVol != null && Number(targetVol) > 0 && deltaVol != null ? (deltaVol / Number(targetVol)) * 100 : null);

  const geo = (analytics && analytics.geometry) || {};
  const val = (session && session.validation) || {};
  const closed = geo.closed != null ? geo.closed : (val.closed != null ? val.closed : (session ? session.closed : null));
  const bodyCount = geo.body_count != null ? geo.body_count : (val.body_count != null ? val.body_count : null);
  const features = geo.features != null ? geo.features : (session && session.features != null ? session.features : null);
  const units = geo.units || (val.units) || '';
  const scExists = geo.sc_exists != null ? geo.sc_exists : Boolean(session && session.sc_url);
  const stepExists = geo.step_exists != null ? geo.step_exists : Boolean(session && session.step_url);
  const interactions = (analytics && analytics.interactions) || {};
  const eff = (analytics && analytics.efficiency) || {};
  const req = (analytics && analytics.requirements) || { total: 0, passed: 0, failed: 0, unchecked: 0 };

  if (statusEl) {
    if (closed === true) statusEl.innerHTML = '<span style="color:var(--ok-text); font-weight:700;">Watertight</span>';
    else if (closed === false) statusEl.innerHTML = '<span style="color:var(--warn-text); font-weight:700;">Open Shell</span>';
    else if (session) statusEl.textContent = session.status ? String(session.status).replace(/_/g, ' ') : 'Pending';
    else statusEl.textContent = '—';
  }

  if (!analytics && !session) {
    container.innerHTML = '<div class="history-empty">Select or start a session to track measured volumes, verification checks, and build metrics.</div>';
    return;
  }

  const deltaClass = errPct == null
    ? ''
    : (Math.abs(errPct) <= 2.0 ? 'is-ok' : (Math.abs(errPct) <= 8.0 ? 'is-warn' : 'is-err'));
  const clarifyTotal = (interactions.clarification_requests || 0) + (interactions.clarification_responses || 0);

  let reqHtml = '';
  if (req.total > 0) {
    const pPct = (req.passed / req.total) * 100;
    const fPct = (req.failed / req.total) * 100;
    const uPct = (req.unchecked / req.total) * 100;
    reqHtml = `
      <div class="rail-req-row">
        <div class="rail-svg-caption">
          <span>Checks &amp; Requirements</span>
          <span style="font-family:'JetBrains Mono',monospace;">${req.passed}/${req.total} pass</span>
        </div>
        <div class="rail-req-track" role="img" aria-label="Passed ${req.passed}, Failed ${req.failed}, Unchecked ${req.unchecked}">
          ${pPct > 0 ? `<div class="rail-req-seg-pass" style="width:${pPct.toFixed(1)}%"></div>` : ''}
          ${fPct > 0 ? `<div class="rail-req-seg-fail" style="width:${fPct.toFixed(1)}%"></div>` : ''}
          ${uPct > 0 ? `<div class="rail-req-seg-unk" style="width:${uPct.toFixed(1)}%"></div>` : ''}
        </div>
        <div class="rail-req-legend">
          <span style="color:var(--ok-text);">Pass: ${req.passed}</span>
          <span style="color:var(--err-text);">Fail: ${req.failed}</span>
          <span style="color:var(--warn-text);">Unchecked: ${req.unchecked}</span>
        </div>
      </div>
    `;
  }

  const chips = [];
  if (closed === true) chips.push('<span class="rail-chip is-ok">Watertight</span>');
  else if (closed === false) chips.push('<span class="rail-chip is-warn">Open Shell</span>');
  if (bodyCount != null) chips.push(`<span class="rail-chip">${bodyCount} ${bodyCount === 1 ? 'Body' : 'Bodies'}</span>`);
  if (features != null) chips.push(`<span class="rail-chip">${features} Ops</span>`);
  if (units) chips.push(`<span class="rail-chip">${escapeHtml(units)}</span>`);
  if (scExists) chips.push('<span class="rail-chip is-ok">.SC</span>');
  if (stepExists) chips.push('<span class="rail-chip is-ok">.STEP</span>');

  const effParts = [];
  if (eff.total_tokens) effParts.push(`Tok ${fmtTokens(eff.total_tokens)}`);
  if (eff.cache_hit_pct != null) effParts.push(`Cache ${Number(eff.cache_hit_pct).toFixed(0)}%`);
  if (eff.avg_duration_s != null) effParts.push(`Avg ${Number(eff.avg_duration_s).toFixed(1)}s`);
  if (interactions.build_attempts) effParts.push(`Builds ${interactions.build_attempts}`);

  container.innerHTML = `
    <div class="rail-kpi-grid">
      <div class="rail-kpi">
        <span class="rail-kpi-label">Target Vol</span>
        <span class="rail-kpi-val">${escapeHtml(fmtVol(targetVol))}</span>
      </div>
      <div class="rail-kpi">
        <span class="rail-kpi-label">Measured Vol</span>
        <span class="rail-kpi-val is-accent">${escapeHtml(fmtVol(measuredVol))}</span>
      </div>
      <div class="rail-kpi">
        <span class="rail-kpi-label">Volume Delta</span>
        <span class="rail-kpi-val ${deltaClass}">${escapeHtml(deltaVol != null ? fmtSignedVol(deltaVol) : '—')}${errPct != null ? ` (${errPct > 0 ? '+' : ''}${errPct.toFixed(1)}%)` : ''}</span>
      </div>
      <div class="rail-kpi">
        <span class="rail-kpi-label">Clarifications</span>
        <span class="rail-kpi-val">${interactions.clarification_requests || 0} req · ${interactions.clarification_responses || 0} ans${clarifyTotal === 0 ? ' (0)' : ''}</span>
      </div>
    </div>
    ${renderVolumeBarSvg(targetVol, measuredVol, errPct)}
    ${renderVolumeTrendSvg(analytics && analytics.volume_history, targetVol)}
    ${reqHtml}
    ${chips.length ? `<div class="rail-geo-chips">${chips.join('')}</div>` : ''}
    ${effParts.length ? `<div class="rail-eff-line">${effParts.map(p => `<span>${escapeHtml(p)}</span>`).join('')}</div>` : ''}
  `;
}

export function renderVerificationLogs(logs) {
  const listEl = document.getElementById('railVerificationList');
  if (!listEl) return;
  const items = Array.isArray(logs) ? logs : [];
  if (!items.length) {
    const msg = !state.historyJobId && !state.activeSessionId
      ? 'Select a session to inspect verification checks, automated QA, and review notes.'
      : 'No verification reports or automated checks recorded for this session yet.';
    listEl.innerHTML = `<div class="history-empty">${escapeHtml(msg)}</div>`;
    return;
  }

  listEl.innerHTML = '';
  items.forEach(item => {
    const card = document.createElement('div');
    card.className = 'rail-log-card';
    const st = String(item.status || 'info').toLowerCase();
    const stCls = st === 'passed' ? 'is-ok' : (st === 'failed' || st === 'err' ? 'is-err' : (st === 'review_required' || st === 'warn' ? 'is-warn' : ''));
    const stLabel = st.replace(/_/g, ' ').toUpperCase();

    const head = document.createElement('div');
    head.className = 'rail-log-head';
    const title = document.createElement('span');
    title.className = 'rail-log-title';
    title.textContent = item.title || item.source || 'Verification';
    title.title = `${item.title || ''} (${item.source || ''})`;
    const pill = document.createElement('span');
    pill.className = `rail-status-pill ${stCls}`.trim();
    pill.textContent = stLabel;
    head.append(title, pill);
    card.appendChild(head);

    const metaBits = [];
    if (item.source) metaBits.push(item.source);
    if (item.volume_mm3 != null) metaBits.push(fmtVol(item.volume_mm3));
    if (item.body_count != null) metaBits.push(`${item.body_count} bodies`);
    if (item.ts) metaBits.push(fmtTimeShort(item.ts));
    if (metaBits.length) {
      const mRow = document.createElement('div');
      mRow.className = 'history-entry-meta';
      metaBits.forEach(b => {
        const sp = document.createElement('span');
        sp.className = 'history-entry-pill';
        sp.textContent = b;
        mRow.appendChild(sp);
      });
      card.appendChild(mRow);
    }

    if (item.summary) {
      const sumEl = document.createElement('div');
      sumEl.className = 'history-entry-body';
      sumEl.textContent = item.summary;
      card.appendChild(sumEl);
    }

    const checks = Array.isArray(item.checks) ? item.checks : [];
    checks.slice(0, 6).forEach(chk => {
      const cStatus = String(chk.status || 'unchecked').toLowerCase();
      const isPass = cStatus === 'passed' || cStatus === 'ok';
      const isFail = cStatus === 'failed' || cStatus === 'fail';
      const line = document.createElement('div');
      line.className = 'rail-check-line';
      const mark = document.createElement('span');
      mark.className = `rail-check-badge ${isPass ? 'is-ok' : (isFail ? 'is-err' : 'is-warn')}`;
      mark.textContent = isPass ? '[PASS]' : (isFail ? '[FAIL]' : '[WARN]');
      const txt = document.createElement('span');
      const expAct = [chk.expected != null ? `exp ${chk.expected}` : '', chk.actual != null ? `act ${chk.actual}` : ''].filter(Boolean).join(', ');
      txt.textContent = [chk.id || 'check', expAct, chk.detail].filter(Boolean).join(' · ');
      line.append(mark, txt);
      card.appendChild(line);
    });

    const findings = Array.isArray(item.findings) ? item.findings : [];
    const assumptions = Array.isArray(item.assumptions) ? item.assumptions : [];
    findings.slice(0, 4).forEach(f => {
      const line = document.createElement('div');
      line.className = 'rail-check-line';
      line.innerHTML = `<span class="rail-check-badge is-warn">!</span><span>${escapeHtml(f)}</span>`;
      card.appendChild(line);
    });
    assumptions.slice(0, 3).forEach(a => {
      const line = document.createElement('div');
      line.className = 'rail-check-line';
      line.innerHTML = `<span class="rail-check-badge">•</span><span>${escapeHtml(a)}</span>`;
      card.appendChild(line);
    });

    listEl.appendChild(card);
  });
}

export function renderMeasurementLogs(logs) {
  const listEl = document.getElementById('railMeasurementsList');
  if (!listEl) return;
  const items = Array.isArray(logs) ? logs : [];
  if (!items.length) {
    const msg = !state.historyJobId && !state.activeSessionId
      ? 'Select a session to inspect part/body solid volumes, areas, and bounding boxes.'
      : 'No solid measurements recorded for this session yet.';
    listEl.innerHTML = `<div class="history-empty">${escapeHtml(msg)}</div>`;
    return;
  }

  listEl.innerHTML = '';
  [...items].reverse().forEach(m => {
    const card = document.createElement('div');
    card.className = 'rail-log-card';

    const head = document.createElement('div');
    head.className = 'rail-log-head';
    const title = document.createElement('span');
    title.className = 'rail-log-title';
    title.textContent = m.part_number || m.label || m.source || 'Measurement';
    const pill = document.createElement('span');
    if (m.closed === true) {
      pill.className = 'rail-status-pill is-ok';
      pill.textContent = 'WATERTIGHT';
    } else if (m.closed === false) {
      pill.className = 'rail-status-pill is-warn';
      pill.textContent = 'OPEN';
    } else {
      pill.className = 'rail-status-pill';
      pill.textContent = m.volume_mm3 != null ? 'MEASURED' : 'LOG';
    }
    head.append(title, pill);
    card.appendChild(head);

    const pills = [];
    if (m.volume_mm3 != null) pills.push(`Vol: ${fmtVol(m.volume_mm3)}`);
    if (m.area_mm2 != null) pills.push(`Area: ${Number(m.area_mm2).toLocaleString(undefined, { maximumFractionDigits: 0 })} mm²`);
    if (m.body_count != null) pills.push(`${m.body_count} ${m.body_count === 1 ? 'body' : 'bodies'}`);
    if (m.source) pills.push(m.source);
    if (m.ts) pills.push(fmtTimeShort(m.ts));
    if (pills.length) {
      const mRow = document.createElement('div');
      mRow.className = 'history-entry-meta';
      pills.forEach(p => {
        const sp = document.createElement('span');
        sp.className = 'history-entry-pill';
        sp.textContent = p;
        mRow.appendChild(sp);
      });
      card.appendChild(mRow);
    }

    const bodies = Array.isArray(m.bodies) ? m.bodies : [];
    bodies.slice(0, 6).forEach(b => {
      const bRow = document.createElement('div');
      bRow.className = 'rail-body-row';
      const left = document.createElement('span');
      left.textContent = b.name || 'Body';
      const right = document.createElement('span');
      right.style.fontFamily = "'JetBrains Mono', monospace";
      const dimTxt = Array.isArray(b.bbox) && b.bbox.length === 3 ? ` · ${b.bbox.map(v => Number(v).toFixed(1)).join('×')}` : '';
      right.textContent = `${fmtVol(b.volume_mm3)}${dimTxt}`;
      bRow.append(left, right);
      card.appendChild(bRow);
    });

    listEl.appendChild(card);
  });
}

export function renderHistoryTimeline(events, filter = state.historyFilter) {
  const listEl = document.getElementById('historyTimelineList');
  if (!listEl) return;
  const all = Array.isArray(events) ? events : [];
  const f = filter || 'all';
  const filtered = all.filter((ev) => {
    if (!ev || !ev.kind) return false;
    if (f === 'all') return true;
    const meta = EVENT_META[ev.kind] || { group: 'builds' };
    return meta.group === f;
  });

  if (!filtered.length) {
    const emptyMsg = !state.historyJobId && !state.activeSessionId
      ? 'Open or create a session to inspect clarification doubts, user decisions, and build history.'
      : (all.length
          ? `No events match filter "${f}".`
          : 'No interactions recorded for this session yet. Clarifications, approvals, and build checkpoints appear here automatically.');
    listEl.innerHTML = `<div class="history-empty">${escapeHtml(emptyMsg)}</div>`;
    return;
  }

  listEl.innerHTML = '';
  const ordered = [...filtered].reverse();
  ordered.forEach((ev, idx) => {
    const stepNum = filtered.length - idx;
    const meta = EVENT_META[ev.kind] || { label: String(ev.kind).replace(/_/g, ' '), cls: 'kind-muted', group: 'builds' };
    const card = document.createElement('article');
    card.className = `history-entry ${meta.cls}`;
    card.dataset.eventId = ev.id || '';

    const head = document.createElement('div');
    head.className = 'history-entry-head';
    const typeEl = document.createElement('span');
    typeEl.className = 'history-entry-type';
    const dot = document.createElement('span');
    dot.className = 'history-entry-dot';
    const labelSpan = document.createElement('span');
    labelSpan.textContent = `#${stepNum} · ${meta.label}`;
    typeEl.append(dot, labelSpan);
    const timeEl = document.createElement('span');
    timeEl.className = 'history-entry-time';
    timeEl.textContent = fmtTimeShort(ev.ts) || ev.ts || '';
    head.append(typeEl, timeEl);
    card.appendChild(head);

    const m = ev.metrics || {};
    const u = ev.usage || ev.tokens || {};
    const volVal = m.volume_mm3 != null ? m.volume_mm3 : ev.volume_mm3;
    const featVal = m.features != null ? m.features : ev.features;
    const bodyVal = m.body_count != null ? m.body_count : ev.body_count;
    const tokVal = u.total_tokens;

    const pills = [];
    if (ev.engine) pills.push(ev.model ? `${ev.engine} · ${ev.model}` : ev.engine);
    if (volVal != null && Number.isFinite(Number(volVal))) pills.push(fmtVol(volVal));
    if (bodyVal != null) pills.push(`${bodyVal} bodies`);
    if (featVal != null) pills.push(`${featVal} ops`);
    if (ev.duration_s != null) pills.push(`${Number(ev.duration_s).toFixed(1)}s`);
    if (tokVal) pills.push(`${fmtTokens(tokVal)} tok`);
    if (ev.synthetic) pills.push('from artifacts');
    if (pills.length) {
      const metaRow = document.createElement('div');
      metaRow.className = 'history-entry-meta';
      pills.forEach(p => {
        const pill = document.createElement('span');
        pill.className = 'history-entry-pill';
        pill.textContent = p;
        metaRow.appendChild(pill);
      });
      card.appendChild(metaRow);
    }

    const bodyText = (ev.response_text || ev.doubt_text || ev.summary || '').trim();
    if (ev.title && ev.title.trim() && ev.title.trim() !== bodyText) {
      const titleEl = document.createElement('div');
      titleEl.className = 'history-entry-title';
      titleEl.textContent = ev.title.trim();
      card.appendChild(titleEl);
    }
    if (bodyText) {
      const bodyEl = document.createElement('div');
      bodyEl.className = 'history-entry-body';
      bodyEl.textContent = bodyText;
      card.appendChild(bodyEl);
    }

    const revItems = Array.isArray(ev.review_items) ? ev.review_items.filter(Boolean) : [];
    if (revItems.length) {
      const rWrap = document.createElement('div');
      rWrap.className = 'history-entry-table-list';
      revItems.slice(0, 6).forEach(r => {
        const line = document.createElement('div');
        line.textContent = [r.item || 'Review', r.issue || r.evidence].filter(Boolean).join(': ');
        rWrap.appendChild(line);
      });
      card.appendChild(rWrap);
    }

    const tableRows = Array.isArray(ev.table_responses)
      ? ev.table_responses.filter(r => r && (r.review || r.correction))
      : [];
    if (tableRows.length) {
      const tWrap = document.createElement('div');
      tWrap.className = 'history-entry-table-list';
      tableRows.forEach(row => {
        const line = document.createElement('div');
        const bits = [];
        if (row.review) bits.push(`Review: ${row.review}`);
        if (row.correction) bits.push(`Decision: ${row.correction}`);
        line.textContent = `${row.item || 'Item'} — ${bits.join(' | ')}`;
        tWrap.appendChild(line);
      });
      card.appendChild(tWrap);
    }

    const copyable = eventCopyableText(ev);
    if (copyable) {
      const actRow = document.createElement('div');
      actRow.className = 'history-entry-actions';

      const copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 'history-action-btn';
      copyBtn.textContent = 'Copy';
      copyBtn.onclick = () => copyHistoryEventText(ev.id, copyBtn);

      const reuseBtn = document.createElement('button');
      reuseBtn.type = 'button';
      reuseBtn.className = 'history-action-btn';
      reuseBtn.textContent = 'Reuse';
      reuseBtn.onclick = () => reuseHistoryResponse(ev.id);

      actRow.append(copyBtn, reuseBtn);
      card.appendChild(actRow);
    }

    listEl.appendChild(card);
  });
}

export function copyHistoryEventText(eventId, btnEl = null) {
  const ev = (state.historyEvents || []).find(e => e && e.id === eventId);
  const text = eventCopyableText(ev);
  if (!text) return;
  copyTextToClipboard(text, btnEl);
}

export function reuseHistoryResponse(eventId) {
  const ev = (state.historyEvents || []).find(e => e && e.id === eventId);
  const text = eventCopyableText(ev);
  if (!text) return;
  const modal = document.getElementById('clarificationModal');
  const clarifyInput = document.getElementById('clarificationInput');
  if (modal && modal.classList.contains('open') && clarifyInput) {
    const existing = clarifyInput.value.trim();
    clarifyInput.value = existing ? `${existing}\n\n${text}` : text;
    clarifyInput.dataset.manualEdit = 'true';
    clarifyInput.focus();
    showToast('Loaded response into Clarification editor', 'success', 2400);
    return;
  }
  const promptEl = document.getElementById('designPrompt');
  if (promptEl) {
    const existing = promptEl.value.trim();
    promptEl.value = existing ? `${existing}\n[Confirmation] ${text}` : `[Confirmation] ${text}`;
    studioActions.switchInspectorTab?.('specs');
    promptEl.focus();
    showToast('Inserted response into Specifications panel', 'success', 2400);
  }
}

export async function loadSessionHistory(jobId = null, options = {}) {
  const targetId = String(jobId || state.activeSessionId || state.pendingSessionId || state.lastResumableJobId || '').trim();
  const titleEl = document.getElementById('historyRailSessionTitle');
  const session = getSession(targetId);
  if (!targetId) {
    clearHistoryRail();
    return null;
  }
  if (titleEl) titleEl.textContent = (session && (session.title || session.name)) || targetId;

  const seq = ++state._historySeq;
  state.historyJobId = targetId;
  state.historyLoading = true;
  if (session && !options.quiet && !state.historyEvents.length) {
    renderMeasurementsAnalytics(null, session);
  }

  try {
    const res = await fetch(`/api/sessions/history?job_id=${encodeURIComponent(targetId)}`);
    const data = await res.json();
    if (seq !== state._historySeq) return null;
    state.historyLoading = false;
    if (!res.ok || !data || !data.ok) {
      renderMeasurementsAnalytics(null, session);
      renderVerificationLogs([]);
      renderMeasurementLogs([]);
      renderHistoryTimeline([], state.historyFilter);
      updateRailCounts();
      return null;
    }
    state.historyEvents = Array.isArray(data.events) ? data.events : [];
    state.historyVerificationLogs = Array.isArray(data.verification_logs) ? data.verification_logs : [];
    state.historyMeasurementLogs = Array.isArray(data.measurement_logs) ? data.measurement_logs : [];
    state.historyAnalytics = data.analytics || null;
    updateRailCounts();
    renderMeasurementsAnalytics(state.historyAnalytics, session || { id: targetId });
    renderVerificationLogs(state.historyVerificationLogs);
    renderMeasurementLogs(state.historyMeasurementLogs);
    renderHistoryTimeline(state.historyEvents, state.historyFilter);
    if (!options.quiet) {
      triggerHandoffReveal(document.getElementById('historyRail'));
    }
    return data;
  } catch (err) {
    if (seq === state._historySeq) {
      state.historyLoading = false;
      renderMeasurementsAnalytics(null, session);
      renderVerificationLogs([]);
      renderMeasurementLogs([]);
      renderHistoryTimeline([], state.historyFilter);
      updateRailCounts();
      if (!options.quiet) appendLog(`[HISTORY] Could not load session history: ${err.message}`, 'warning');
    }
    return null;
  }
}

export async function recordClarificationAction(payload) {
  if (!payload || !payload.jobId) return null;
  const session = getSession(payload.jobId);
  const activeModel = state.buildEngine === 'codex'
    ? (document.getElementById('codexModelSelect')?.value || '')
    : (state.buildEngine === 'api'
      ? (document.getElementById('apiModelSelect')?.value || '')
      : (document.getElementById('modelSelect')?.value || ''));

  try {
    const res = await fetch('/api/sessions/clarify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        job_id: payload.jobId,
        action: payload.action || 'submitted',
        engine: (session && session.engine) || state.buildEngine || '',
        model: activeModel || (session && session.model) || '',
        title: (session && (session.title || session.name)) || payload.jobId,
        doubt_text: payload.doubtText || '',
        table_responses: Array.isArray(payload.tableResponses) ? payload.tableResponses : [],
        response_text: payload.responseText || '',
      }),
    });
    const data = await res.json();
    if (res.ok && data && data.ok) {
      if (state.historyJobId === payload.jobId || state.activeSessionId === payload.jobId) {
        state.historyJobId = payload.jobId;
        state.historyEvents = Array.isArray(data.events) ? data.events : [];
        state.historyVerificationLogs = Array.isArray(data.verification_logs) ? data.verification_logs : state.historyVerificationLogs;
        state.historyMeasurementLogs = Array.isArray(data.measurement_logs) ? data.measurement_logs : state.historyMeasurementLogs;
        state.historyAnalytics = data.analytics || state.historyAnalytics;
        updateRailCounts();
        renderMeasurementsAnalytics(state.historyAnalytics, session || { id: payload.jobId });
        renderVerificationLogs(state.historyVerificationLogs);
        renderMeasurementLogs(state.historyMeasurementLogs);
        renderHistoryTimeline(state.historyEvents, state.historyFilter);
      }
      return data;
    }
  } catch (err) {
    console.warn('Clarification log error:', err);
  }
  return null;
}

export function initHistoryRail() {
  try {
    const savedOpen = localStorage.getItem(RAIL_OPEN_KEY);
    if (savedOpen === '0' || savedOpen === '1') {
      state.historyRailOpen = savedOpen === '1';
    }
    const savedW = localStorage.getItem(RAIL_WIDTH_KEY);
    if (savedW) {
      const clamped = Math.min(520, Math.max(260, Number(savedW)));
      if (Number.isFinite(clamped)) {
        document.documentElement.style.setProperty('--history-rail-w', `${clamped}px`);
      }
    }
  } catch (e) {}

  studioActions.refreshHistoryRail = (jobId, opts) => loadSessionHistory(jobId, opts || {});
  studioActions.clearHistoryRail = () => clearHistoryRail();
  studioActions.onClarificationAction = (payload) => recordClarificationAction(payload);
  studioActions.toggleHistoryRail = (force) => toggleHistoryRail(force);

  applyHistoryRailState();
  updateRailCounts();
  renderMeasurementsAnalytics(null, null);
  renderVerificationLogs([]);
  renderMeasurementLogs([]);
  renderHistoryTimeline([], state.historyFilter);
}
