import { studioActions, state, getSession } from './state.js';

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function suggestClarificationPrompt(doubtText) {
  const t = (doubtText || '').toLowerCase();
  if (t.includes('rubber r2') || t.includes('fillet r2') || (t.includes('r2') && t.includes('corner'))) {
    return 'Use RUBBER R2 for the upper outer elastomer corner radius and FILLET R2 for the lower corner fillet at the base. Omit non-geometric markings and build using best engineering judgment.';
  }
  if (t.includes('marking') || t.includes('f059969') || t.includes('character') || t.includes('font') || t.includes('engrave')) {
    return 'Omit modeled markings/engraving and cosmetic specification callouts; build, save, and export the 3D B-Rep geometry using best engineering judgment.';
  }
  if (t.includes('part-number') || t.includes('part number') || t.includes('tabulated')) {
    return 'Build each distinct dimensional configuration from the table one by one (saving each part number), and use best engineering judgment for any minor callouts.';
  }
  if (t.includes('missing referenced drawing')) {
    return 'Proceed using the dimensions visible in the attached sheets and best engineering judgment for any unattached reference details.';
  }
  if (t.includes('bond') || t.includes('elastomer') || t.includes('assembly') || t.includes('contact')) {
    return 'Keep each assembly component as a separate closed body (do not merge bonded parts), align mating flat faces in contact, omit non-geometric callouts, and proceed using best engineering judgment.';
  }
  return 'Proceed using your best engineering judgment for any ambiguous or unlisted details, omit non-geometric callouts, and build, verify, save, and export the 3D model while listing your assumptions.';
}

export function showClarificationModal(doubtText, options = {}) {
  const modal = document.getElementById('clarificationModal');
  const doubtEl = document.getElementById('clarifyDoubtText');
  const inputEl = document.getElementById('clarificationInput');
  if (!modal || !doubtEl) return;
  const jobId = String(options.jobId || state.activeSessionId || state.lastResumableJobId || '');
  if (jobId && state.dismissedClarifications.has(jobId)) return;
  const text = (doubtText || 'The model stopped and requires confirmation in the Specifications panel before continuing.').trim();
  const sameRequest = Boolean(state.clarificationJobId && state.clarificationJobId === jobId);
  const inputFocused = Boolean(inputEl && modal.classList.contains('open') && sameRequest && document.activeElement === inputEl);
  const prevDoubtText = state.clarificationDoubtText;
  state.clarificationJobId = jobId || state.clarificationJobId;
  state.clarificationDoubtText = text;
  if ((doubtEl.textContent || '') !== text) doubtEl.textContent = text;
  const reviewItems = normalizeReviewItems(options.reviewItems ? { review_items: options.reviewItems } : (options.data || {}));
  renderClarificationReview(reviewItems, text);
  renderVerificationDialog(options.data || options.reviewItems ? options.data || { validation: {} } : null);
  const doubtChanged = Boolean(text && text !== prevDoubtText);
  if (inputEl && (!sameRequest || !inputEl.value.trim() || (options.fromBuild && doubtChanged)) && !inputFocused) {
    const template = reviewItems.length ? buildReviewResponseTemplate(text, reviewItems) : suggestClarificationPrompt(text);
    inputEl.value = template;
  }
  if (modal.dataset) modal.dataset.jobId = state.clarificationJobId || '';
  if (!modal.classList.contains('open')) modal.classList.add('open');
  if (!sameRequest && !inputFocused) {
    modal.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    if (inputEl) setTimeout(() => {
      if (document.getElementById('clarificationModal')?.classList.contains('open')
        && document.activeElement !== inputEl
        && !inputEl.value.trim()) {
        inputEl.focus({ preventScroll: true });
      }
    }, 120);
  }
}

export function clearClarificationState() {
  state.clarificationJobId = null;
  state.clarificationDoubtText = '';
}

export function closeClarificationModal() {
  const modal = document.getElementById('clarificationModal');
  if (modal) modal.classList.remove('open');
  // Treat explicit dismiss as "don't auto-pop this same blocker again" for this session.
  if (state.clarificationJobId) state.dismissedClarifications.add(state.clarificationJobId);
  clearClarificationState();
}

export function resetClarification() {
  const modal = document.getElementById('clarificationModal');
  if (modal) modal.classList.remove('open');
  clearClarificationState();
}

export function normalizeReviewItems(data) {
  const src = (data && (data.review_items || (data.validation && data.validation.review_items))) || [];
  if (!Array.isArray(src)) return [];
  return src
    .filter((x) => x && typeof x === 'object')
    .map((x, i) => ({
      item: String(x.item || `Item ${i + 1}`).trim(),
      evidence: String(x.evidence || '').trim(),
      issue: String(x.issue || '').trim(),
      action: String(x.action || x.confirm || '').trim(),
    }))
    .filter((x) => x.item || x.evidence || x.issue || x.action);
}

export function renderClarificationReview(items, summary) {
  const wrap = document.getElementById('clarifyReviewTableWrap');
  const body = document.getElementById('clarifyReviewTableBody');
  if (!wrap || !body) return [];
  let normalized = normalizeReviewItems({ review_items: items });
  // Hide meaningless generic-only rows when a real summary exists.
  const summaryText = String(summary || '').trim().toLowerCase();
  const genericOnly = normalized.length > 0 && normalized.every((it) => {
    const s = `${it.item} ${it.issue}`.toLowerCase();
    return s.includes('no .sldprt/.step artifact was produced') || s.includes('no .sc/.step artifact was produced');
  });
  if (genericOnly && summaryText && !summaryText.includes('no .sldprt/.step artifact was produced')) {
    normalized = [];
  }
  body.innerHTML = '';
  if (!normalized.length) {
    wrap.style.display = 'none';
    return [];
  }
  normalized.forEach((it, idx) => {
    const tr = document.createElement('tr');
    tr.dataset.reviewItem = it.item || `Item ${idx + 1}`;

    const makeCell = () => {
      const td = document.createElement('td');
      td.style.padding = '8px';
      td.style.borderBottom = '1px solid rgba(255,255,255,0.06)';
      td.style.verticalAlign = 'top';
      td.style.whiteSpace = 'pre-wrap';
      return td;
    };
    const makeInput = (value = '', placeholder = '', cls = '') => {
      const input = document.createElement('input');
      input.type = 'text';
      input.className = `form-control clarify-review-input ${cls}`.trim();
      input.value = value || '';
      input.placeholder = placeholder;
      input.style.minWidth = '120px';
      input.style.width = '100%';
      input.style.padding = '6px 8px';
      input.style.fontSize = '12px';
      return input;
    };

    const itemTd = makeCell();
    itemTd.textContent = it.item || `Item ${idx + 1}`;
    itemTd.style.color = 'var(--ink-primary)';
    tr.appendChild(itemTd);

    const evidenceTd = makeCell();
    const evidenceText = [it.evidence, it.issue, it.action ? `Suggested: ${it.action}` : ''].filter(Boolean).join('\n');
    evidenceTd.textContent = evidenceText || '-';
    evidenceTd.style.color = 'var(--ink-secondary)';
    tr.appendChild(evidenceTd);

    const reviewTd = makeCell();
    reviewTd.appendChild(makeInput('', 'Write review...', 'clarify-review-note'));
    tr.appendChild(reviewTd);

    const correctionTd = makeCell();
    correctionTd.appendChild(makeInput('', 'Write correction / decision...', 'clarify-review-correction'));
    tr.appendChild(correctionTd);

    body.appendChild(tr);
  });
  wrap.style.display = 'block';
  return normalized;
}

export function buildReviewResponseTemplate(summary, items) {
  const lines = [];
  const s = String(summary || '').trim();
  if (s) lines.push('Review summary:', s, '');
  const normalized = normalizeReviewItems({ review_items: items });
  if (!normalized.length) {
    lines.push('My response / confirmations:');
    lines.push('- ');
    lines.push('', 'After clarification, rerun Build (no auto-rebuild).');
    return lines.join('\n').trim();
  }
  lines.push('Please confirm/provide the following:');
  normalized.forEach((it, i) => {
    lines.push(`${i + 1}. ${it.item || `Item ${i + 1}`}`);
    if (it.issue) lines.push(`   - Issue: ${it.issue}`);
    if (it.evidence) lines.push(`   - Evidence: ${it.evidence}`);
    lines.push(`   - Decision/answer: `);
  });
  lines.push('', 'After clarification, rerun Build (no auto-rebuild).');
  return lines.join('\n');
}

export function extractReviewText(data) {
  if (!data) return '';
  const val = data.validation || {};
  const findings = Array.isArray(val.findings)
    ? val.findings.filter(Boolean).slice(0, 6).join('\n')
    : '';
  return String(
    data.clarification
    || val.clarification
    || data.review_summary
    || val.review_summary
    || findings
    || data.summary
    || data.error
    || ''
  ).trim();
}

export function _statusBadge(status) {
  const map = {
    passed: 'var(--ok-text)',
    failed: 'var(--err-text)',
    unchecked: 'var(--warn-text)',
    proposed: 'var(--accent)',
  };
  const color = map[status] || 'var(--ink-muted)';
  return `<span style="color:${color}; font-weight:600; white-space:nowrap;">${String(status || '').toUpperCase()}</span>`;
}

export function _fmtDim(value) {
  if (value == null || value === '') return '—';
  if (Array.isArray(value)) {
    return value.map(v => _fmtDim(v)).join(' × ') || '—';
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return '—';
    if (Math.abs(value) >= 1000) return value.toLocaleString(undefined, { maximumFractionDigits: 1 });
    return value.toFixed(value < 10 ? 2 : 1);
  }
  const s = String(value).trim();
  if (/^-?\d+\.\d+$/.test(s)) {
    const n = parseFloat(s);
    return n.toFixed(n < 10 ? 2 : 1);
  }
  return s;
}

export function _nominalWithUnit(value) {
  if (value == null || value === '') return '—';
  const formatted = _fmtDim(value);
  if (Array.isArray(value) || (typeof value === 'number')) return `${formatted} mm`;
  const s = String(value).trim();
  if (/^-?\d+\.\d+$/.test(s) || /^-?\d+$/.test(s)) return `${formatted} mm`;
  return formatted;
}

export function renderVerificationDialog(data) {
  const panel = document.getElementById('clarifyVerifyPanel');
  if (!panel) return;
  const val = (data && data.validation) || {};
  const plan = (data && data.plan) || (val && val.plan) || [];
  const dims = (val && val.requirements && Array.isArray(val.requirements.items)) ? val.requirements.items : [];
  const checks = Array.isArray(val.checks) ? val.checks : [];
  const findings = Array.isArray(val.findings) ? val.findings.filter(Boolean) : [];
  const bodyCount = val.body_count != null ? val.body_count : (data && data.body_count != null ? data.body_count : null);
  const volume = val.volume_mm3 != null ? val.volume_mm3 : (data && data.volume_mm3 != null ? data.volume_mm3 : null);
  const closed = val.closed != null ? Boolean(val.closed) : (data && data.closed != null ? Boolean(data.closed) : null);
  const verificationSkipped = Boolean(val.verification_skipped || (data && data.verification_skipped));
  const ok = Boolean(val.ok != null ? val.ok : (data && data.ok != null ? data.ok : null));
  const partName = (data && data.part_name) || '';
  const artifacts = val.artifacts || {};

  // Design state text
  const stateEl = document.getElementById('clarifyDesignState');
  if (stateEl) {
    const lines = [];
    if (partName) lines.push(`<span style="color:var(--ink-primary); font-weight:600;">${escapeHtml(partName)}</span>`);
    if (volume != null && Number.isFinite(volume)) {
      lines.push(`Vol: <span style="font-family:'JetBrains Mono',monospace; color:var(--accent);">${volume.toFixed(1)} mm³</span>`);
    } else {
      lines.push(`Vol: <span style="color:var(--ink-muted);">not measured</span>`);
    }
    if (closed != null) {
      lines.push(`Closed: ${closed ? '<span style="color:var(--ok-text); font-weight:600;">Watertight</span>' : '<span style="color:var(--warn-text); font-weight:600;">Open</span>'}`);
    }
    if (bodyCount != null) {
      lines.push(`Bodies: <span style="font-family:'JetBrains Mono',monospace;">${bodyCount}</span>`);
    }
    if (verificationSkipped) {
      lines.push(`Verification: <span style="color:var(--warn-text);">skipped — artifacts saved, not measured</span>`);
    } else if (ok != null) {
      lines.push(`Verification: ${ok ? '<span style="color:var(--ok-text);">passed</span>' : '<span style="color:var(--warn-text);">needs review</span>'}`);
    }
    const scUrl = (data && data.sc_url) || (artifacts && artifacts.sc_path) || '';
    const stepUrl = (data && data.step_url) || (artifacts && artifacts.step_path) || '';
    if (scUrl || stepUrl) {
      const parts = [];
      if (scUrl) parts.push('native .sc');
      if (stepUrl) parts.push('AP242 .step');
      lines.push(`Artifacts: <span style="color:var(--ok-text);">${parts.join(' + ')}</span>`);
    } else {
      lines.push(`Artifacts: <span style="color:var(--warn-text);">none produced</span>`);
    }
    stateEl.innerHTML = lines.join(' · ') || '<span style="color:var(--ink-muted);">No design state available.</span>';
  }

  renderDimTable(dims);
  renderPlanTable(plan);
  renderChecksTable(checks);
  renderFindings(findings);
  const hasContent = dims.length || plan.length || checks.length || findings.length
    || (stateEl && stateEl.innerHTML && stateEl.innerHTML !== '<span style="color:var(--ink-muted);">No design state available.</span>');
  panel.style.display = hasContent ? 'block' : 'none';
}

export function renderDimTable(items) {
  const body = document.getElementById('clarifyDimTableBody');
  const table = document.getElementById('clarifyDimTable');
  if (!body || !table) return;
  const dims = Array.isArray(items) ? items.filter(d => d && typeof d === 'object') : [];
  body.innerHTML = '';
  if (!dims.length) {
    table.style.display = 'none';
    return;
  }
  table.style.display = '';
  dims.forEach(dim => {
    const tr = document.createElement('tr');
    tr.style.borderBottom = '1px solid rgba(255,255,255,0.04)';
    tr.style.background = 'rgba(255,255,255,0.015)';
    const cells = [
      String(dim.id || '').trim() || '—',
      (dim.source_text || dim.source_document || '').trim() || '—',
      _nominalWithUnit(dim.nominal_mm),
      dim.tolerance_mm != null && dim.tolerance_mm !== '' ? String(dim.tolerance_mm).trim() + ' mm' : '—',
      (dim.kind || '').trim() || 'linear',
      _statusBadge(dim.status || 'proposed'),
    ];
    cells.forEach(val => {
      const td = document.createElement('td');
      td.style.padding = '5px 8px';
      td.style.verticalAlign = 'top';
      td.style.whiteSpace = 'pre-wrap';
      td.style.color = 'var(--ink-secondary)';
      td.innerHTML = val;
      tr.appendChild(td);
    });
    body.appendChild(tr);
  });
}

export function renderPlanTable(plan) {
  const body = document.getElementById('clarifyPlanTableBody');
  const table = document.getElementById('clarifyPlanTable');
  if (!body || !table) return;
  const steps = Array.isArray(plan) ? plan : [];
  body.innerHTML = '';
  if (!steps.length) {
    table.style.display = 'none';
    return;
  }
  table.style.display = '';
  steps.forEach((step, i) => {
    const tr = document.createElement('tr');
    tr.style.borderBottom = '1px solid rgba(255,255,255,0.04)';
    tr.style.background = (i % 2 === 0) ? 'rgba(255,255,255,0.015)' : 'transparent';
    const desc = typeof step === 'string' ? step : (step && typeof step === 'object' ? (step.description || step.desc || step.title || step.step || '') : '');
    const op = typeof step === 'string' ? '' : (step && typeof step === 'object' ? (step.operation || step.command || step.op || '') : '');
    const cells = [
      String(i + 1),
      (op || '').trim() || '—',
      desc.trim() || '—',
    ];
    cells.forEach((val, ci) => {
      const td = document.createElement('td');
      td.style.padding = '5px 8px';
      td.style.verticalAlign = 'top';
      td.style.whiteSpace = 'pre-wrap';
      td.style.color = ci === 0 ? 'var(--ink-muted)' : 'var(--ink-secondary)';
      td.textContent = val;
      if (ci === 0) td.style.fontFamily = "'JetBrains Mono',monospace";
      tr.appendChild(td);
    });
    body.appendChild(tr);
  });
}

export function renderChecksTable(checks) {
  const body = document.getElementById('clarifyChecksTableBody');
  const table = document.getElementById('clarifyChecksTable');
  if (!body || !table) return;
  const items = Array.isArray(checks) ? checks.filter(c => c && typeof c === 'object') : [];
  body.innerHTML = '';
  if (!items.length) {
    table.style.display = 'none';
    return;
  }
  table.style.display = '';
  items.forEach(check => {
    const tr = document.createElement('tr');
    tr.style.borderBottom = '1px solid rgba(255,255,255,0.04)';
    tr.style.background = 'rgba(255,255,255,0.015)';
    const status = (check.status || '').trim() || 'unchecked';
    let expectedActual = '';
    if (check.expected != null || check.actual != null) {
      const parts = [];
      if (check.expected != null) parts.push(`exp: ${_fmtDim(check.expected)}`);
      if (check.actual != null) parts.push(`act: ${_fmtDim(check.actual)}`);
      expectedActual = parts.join(' · ');
    } else if (check.expected_mm != null || check.actual_mm != null) {
      const parts = [];
      if (check.expected_mm != null) parts.push(`exp: ${_fmtDim(check.expected_mm)} mm³`);
      if (check.actual_mm != null) parts.push(`act: ${_fmtDim(check.actual_mm)} mm³`);
      expectedActual = parts.join(' · ');
    }
    const detail = (check.detail || '').trim() || '—';
    const id = (check.id || check.name || '').trim() || '—';
    const cells = [
      id,
      _statusBadge(status),
      expectedActual || '—',
      detail,
    ];
    cells.forEach(val => {
      const td = document.createElement('td');
      td.style.padding = '5px 8px';
      td.style.verticalAlign = 'top';
      td.style.whiteSpace = 'pre-wrap';
      td.style.color = 'var(--ink-secondary)';
      td.innerHTML = val;
      tr.appendChild(td);
    });
    body.appendChild(tr);
  });
}
export function renderFindings(items) {
  const el = document.getElementById('clarifyFindings');
  if (!el) return;
  const list = Array.isArray(items) ? items.filter(Boolean) : [];
  if (!list.length) {
    el.innerHTML = '<span style="color:var(--ink-muted); font-style:italic;">No findings.</span>';
    return;
  }
  el.innerHTML = '<div style="color:var(--warn-text); font-weight:600; margin-bottom:4px;">Findings</div>' +
    list.slice(0, 8).map(f => `<div style="padding:2px 0; color:var(--ink-secondary);">• ${escapeHtml(String(f))}</div>`).join('') +
    (list.length > 8 ? `<div style="color:var(--ink-muted); margin-top:3px; font-size:10.5px;">…and ${list.length - 8} more (see validation report)</div>` : '');
}

export function presentNeedsInput(data) {
  const summary = extractReviewText(data);
  const reviewItems = normalizeReviewItems(data);
  const jobId = String((data && (data.job_id || data.session_id || data.id)) || state.lastResumableJobId || state.activeSessionId || '');
  if (jobId) state.dismissedClarifications.delete(jobId);
  showClarificationModal(summary, { jobId, reviewItems, data, reviewSummary: summary, fromBuild: true });
}

export function syncClarificationForSession(session) {
  if (!session) return;
  const modal = document.getElementById('clarificationModal');
  const inputEl = document.getElementById('clarificationInput');
  const isOpen = Boolean(modal && modal.classList.contains('open'));
  const jobId = String(session.id || '');
  const sameSessionOpen = Boolean(isOpen && state.clarificationJobId === jobId);
  const userEditing = Boolean(sameSessionOpen && inputEl && document.activeElement === inputEl);

  const needsClarification = Boolean(
    session.needs_input
    || (session.status === 'review_required' && (session.clarification || (Array.isArray(session.findings) && session.findings.length) || session.failure_reason))
  );
  const text = (session.clarification
    || (Array.isArray(session.findings) && session.findings.filter(Boolean).slice(0, 6).join('\n'))
    || session.failure_reason
    || '').trim();

  if (needsClarification) {
    if (jobId && state.dismissedClarifications.has(jobId)) {
      if (isOpen && state.clarificationJobId && state.clarificationJobId !== jobId) resetClarification();
      return;
    }
    const reviewItems = normalizeReviewItems(session);
    const summaryText = (text || session.review_summary || 'Review required.').trim();
    if (sameSessionOpen) {
      // Keep the dock stable while the user reads/types; only refresh text when it changed.
      if (summaryText && summaryText !== state.clarificationDoubtText && !userEditing) {
        showClarificationModal(summaryText, { jobId, reviewItems, data: session });
      } else {
        renderClarificationReview(reviewItems, state.clarificationDoubtText || summaryText);
        renderVerificationDialog(session);
      }
      return;
    }
    if (!summaryText && !reviewItems.length) return;
    showClarificationModal(summaryText, { jobId, reviewItems, data: session });
    renderVerificationDialog(session);
    return;
  }

  // Keep same-session dock stable during background session refreshes.
  // Auto-close same-session dock only when backend says input is no longer needed
  // and the user is not actively typing.
  if (sameSessionOpen) {
    if (!needsClarification && !userEditing) resetClarification();
    return;
  }
  if (isOpen && state.clarificationJobId && state.clarificationJobId !== jobId) {
    resetClarification();
  }
}

export function deduplicatePromptLines(text) {
  const seen = new Set();
  const lines = (text || '').split(/\r?\n/);
  const out = [];
  for (const rawLine of lines) {
    const trimmed = rawLine.trim();
    if (!trimmed) continue;
    const canonical = trimmed.replace(/^\[Confirmation\]\s*/i, '').trim().toLowerCase();
    if (seen.has(canonical)) continue;
    seen.add(canonical);
    out.push(trimmed);
  }
  return out.join('\n');
}

function collectClarificationTableResponse() {
  const body = document.getElementById('clarifyReviewTableBody');
  if (!body) return '';
  const rows = Array.from(body.querySelectorAll('tr'));
  const lines = [];
  rows.forEach((tr, idx) => {
    const cells = Array.from(tr.children);
    const item = (tr.dataset.reviewItem || cells[0]?.textContent || `Item ${idx + 1}`).trim();
    const review = tr.querySelector('.clarify-review-note')?.value?.trim() || '';
    const correction = tr.querySelector('.clarify-review-correction')?.value?.trim() || '';
    if (!review && !correction) return;
    lines.push(`${idx + 1}. ${item}`);
    if (review) lines.push(`   - Review: ${review}`);
    if (correction) lines.push(`   - Correction/decision: ${correction}`);
  });
  return lines.join('\n').trim();
}

export function applyClarification(andContinue) {
  if (andContinue && state.activeBuildId) return;
  const inputEl = document.getElementById('clarificationInput');
  const promptEl = document.getElementById('designPrompt');
  const tableAnswer = collectClarificationTableResponse();
  const freeText = inputEl ? inputEl.value.trim() : '';
  const answerParts = [];
  if (tableAnswer) answerParts.push('Review table corrections:\n' + tableAnswer);
  if (freeText) answerParts.push(freeText);
  const answer = answerParts.join('\n\n').trim();
  if (answer && promptEl) {
    const cleanedExisting = deduplicatePromptLines(promptEl.value);
    const canonicalAnswer = answer.replace(/^\[Confirmation\]\s*/i, '').trim().toLowerCase();
    const existingLines = cleanedExisting ? cleanedExisting.split('\n') : [];
    const alreadyIncluded = existingLines.some(line => line.replace(/^\[Confirmation\]\s*/i, '').trim().toLowerCase() === canonicalAnswer);
    if (!alreadyIncluded) {
      promptEl.value = cleanedExisting ? `${cleanedExisting}\n[Confirmation] ${answer}` : `[Confirmation] ${answer}`;
    } else {
      promptEl.value = cleanedExisting;
    }
  }
  studioActions.switchInspectorTab?.('specs');
  if (state.clarificationJobId) state.dismissedClarifications.delete(state.clarificationJobId);
  resetClarification();
  if (andContinue) {
    const session = getSession(state.activeSessionId);
    if (session && session.resumable) {
      studioActions.resumeActiveSession?.();
    } else {
      studioActions.triggerBuild?.();
    }
  }
}
