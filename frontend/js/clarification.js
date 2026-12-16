import { studioActions, state, getSession } from './state.js';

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
  normalized.forEach((it) => {
    const tr = document.createElement('tr');
    [it.item, it.evidence, it.issue, it.action].forEach((val) => {
      const td = document.createElement('td');
      td.style.padding = '8px';
      td.style.borderBottom = '1px solid rgba(255,255,255,0.06)';
      td.style.verticalAlign = 'top';
      td.style.whiteSpace = 'pre-wrap';
      td.textContent = val || '-';
      tr.appendChild(td);
    });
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

export function presentNeedsInput(data) {
  const summary = extractReviewText(data);
  const reviewItems = normalizeReviewItems(data);
  const jobId = String((data && (data.job_id || data.session_id || data.id)) || state.lastResumableJobId || state.activeSessionId || '');
  if (jobId) state.dismissedClarifications.delete(jobId);
  showClarificationModal(summary, { jobId, reviewItems, reviewSummary: summary, fromBuild: true });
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
      }
      return;
    }
    if (!summaryText && !reviewItems.length) return;
    showClarificationModal(summaryText, { jobId, reviewItems, data: session });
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

export function applyClarification(andContinue) {
  if (andContinue && state.activeBuildId) return;
  const inputEl = document.getElementById('clarificationInput');
  const promptEl = document.getElementById('designPrompt');
  const answer = inputEl ? inputEl.value.trim() : '';
  if (answer && promptEl) {
    const cleanedExisting = deduplicatePromptLines(promptEl.value);
    const canonicalAnswer = answer.replace(/^\[Confirmation\]\s*/i, '').trim().toLowerCase();
    const existingLines = cleanedExisting ? cleanedExisting.split('\n') : [];
    const alreadyIncluded = existingLines.some(line => line.replace(/^\[Confirmation\]\s*/i, '').trim().toLowerCase() === canonicalAnswer);
    if (!alreadyIncluded) {
      promptEl.value = cleanedExisting ? `${cleanedExisting}\n[Confirmation] ${answer}` : answer;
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
