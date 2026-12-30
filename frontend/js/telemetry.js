import { state, formatVolume, shortPartName } from './state.js';
import { appendLog } from './feedback.js';

export function logValidation(data) {
  if (!data || state.validationLogged) return;
  state.validationLogged = true;
  const req = data.requirements || {};
  const summary = `${req.passed || 0} passed, ${req.failed || 0} failed, ${req.unchecked || 0} unchecked`;
  const label = data.needs_input ? 'Input required' : (data.ok ? 'Model built' : 'Build incomplete');
  appendLog(`[VALIDATION] ${label} · ${summary}`, data.ok ? 'success' : 'warning');
  (data.findings || []).slice(0, 6).forEach(item => appendLog(`[VALIDATION] ${item}`, 'warning'));
  if (data.validation_path) appendLog(`[VALIDATION REPORT] ${data.validation_path}`, 'muted');
}

export function setExports(stepUrl, scUrl) {
  const stepBtn = document.getElementById('btnDownloadStep');
  const scBtn = document.getElementById('btnDownloadSc');
  if (stepBtn) {
    if (stepUrl) {
      stepBtn.href = stepUrl;
      stepBtn.setAttribute('download', stepUrl.split('/').pop());
      stepBtn.classList.remove('is-disabled');
      stepBtn.removeAttribute('aria-disabled');
    } else {
      stepBtn.removeAttribute('href');
      stepBtn.removeAttribute('download');
      stepBtn.classList.add('is-disabled');
      stepBtn.setAttribute('aria-disabled', 'true');
    }
  }
  if (scBtn) {
    if (scUrl) {
      scBtn.href = scUrl;
      scBtn.setAttribute('download', scUrl.split('/').pop());
      scBtn.classList.remove('is-disabled');
      scBtn.removeAttribute('aria-disabled');
    } else {
      scBtn.removeAttribute('href');
      scBtn.removeAttribute('download');
      scBtn.classList.add('is-disabled');
      scBtn.setAttribute('aria-disabled', 'true');
    }
  }
}

export function clearExports() {
  ['btnDownloadStep', 'btnDownloadSc'].forEach(id => {
    const btn = document.getElementById(id);
    if (!btn) return;
    btn.removeAttribute('href');
    btn.classList.add('is-disabled');
  });
}

export function setApproveReviewVisible(visible) {
  const btn = document.getElementById('btnApproveReview');
  if (btn) {
    btn.style.display = visible ? 'inline-flex' : 'none';
    btn.disabled = false;
  }
}

export function animateNumericText(el, targetNum, formatter, durationMs = 280) {
  if (!el || !Number.isFinite(targetNum)) return;
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const startVal = Number.isFinite(el._animNum) ? el._animNum : 0;
  if (el._animRaf) {
    cancelAnimationFrame(el._animRaf);
    el._animRaf = null;
  }
  if (reduced || startVal === targetNum) {
    el._animNum = targetNum;
    el.innerText = formatter(targetNum);
    return;
  }
  const t0 = performance.now();
  const tick = (now) => {
    const progress = Math.min(1, (now - t0) / durationMs);
    const eased = 1 - Math.pow(1 - progress, 3);
    const cur = startVal + (targetNum - startVal) * eased;
    el._animNum = cur;
    el.innerText = formatter(cur);
    if (progress < 1) {
      el._animRaf = requestAnimationFrame(tick);
    } else {
      el._animNum = targetNum;
      el.innerText = formatter(targetNum);
      el._animRaf = null;
    }
  };
  el._animRaf = requestAnimationFrame(tick);
}

export function resetMetrics() {
  state.liveOpsDone = 0;
  state.liveOpsTotal = 0;
  setApproveReviewVisible(false);
  const partEl = document.getElementById('metricPart');
  const volumeEl = document.getElementById('metricVolume');
  const opsEl = document.getElementById('metricFeatures');
  const usageEl = document.getElementById('usageTotal');
  if (partEl) partEl.innerText = '—';
  if (volumeEl) {
    if (volumeEl._animRaf) cancelAnimationFrame(volumeEl._animRaf);
    volumeEl._animNum = 0;
    volumeEl.innerText = '—';
  }
  if (opsEl) opsEl.innerText = '—';
  if (usageEl) {
    if (usageEl._animRaf) cancelAnimationFrame(usageEl._animRaf);
    usageEl._animNum = 0;
  }
}

export function applyMetrics(data = {}, options = {}) {
  if (!data) return;
  const partEl = document.getElementById('metricPart');
  const volumeEl = document.getElementById('metricVolume');
  const opsEl = document.getElementById('metricFeatures');

  if (partEl && data.part_name) {
    partEl.innerText = shortPartName(data.part_name);
  }

  if (volumeEl) {
    const numVol = Number(data.volume_mm3);
    if (data.volume_mm3 !== null && data.volume_mm3 !== undefined && Number.isFinite(numVol) && formatVolume(numVol)) {
      animateNumericText(volumeEl, numVol, v => formatVolume(v), 300);
    } else if (data.phase === 'measuring') {
      if (volumeEl._animRaf) cancelAnimationFrame(volumeEl._animRaf);
      volumeEl.innerText = 'Measuring…';
    }
  }

  if (opsEl && data.features !== null && data.features !== undefined) {
    const total = Number(data.features);
    if (options.final) {
      state.liveOpsTotal = 0;
      state.liveOpsDone = 0;
      opsEl.innerText = `${total} ops`;
    } else if (total > 0) {
      state.liveOpsTotal = total;
      opsEl.innerText = `${state.liveOpsDone} / ${state.liveOpsTotal} ops`;
    }
  }
}

export function updateLiveOperations(index) {
  const opsEl = document.getElementById('metricFeatures');
  if (!opsEl) return;
  const raw = Number(index) || 0;
  const done = state.liveOpsTotal > 0 ? Math.min(raw, state.liveOpsTotal) : raw;
  state.liveOpsDone = done;
  opsEl.innerText = state.liveOpsTotal > 0 ? `${done} / ${state.liveOpsTotal} ops` : `${done} ops`;
}

export function renderUsagePanel(u) {
  const mEl = document.getElementById('usageModel');
  const cEl = document.getElementById('usageContext');
  const tEl = document.getElementById('usageTotal');
  const bEl = document.getElementById('usageBreakdown');
  if (!mEl || !cEl || !tEl || !bEl) return;

  if (u.is_local) {
    mEl.innerText = 'Local Blueprint Engine';
    cEl.innerText = 'N/A';
    tEl.innerText = '0 tokens';
    bEl.innerText = 'No Codex quota used';
    return;
  }

  const powerSuffix = u.reasoning ? ` · ${u.reasoning}` : '';
  mEl.innerText = (u.model || 'Codex ACP') + powerSuffix;

  const ctxUsed = Number(u.context_used || 0);
  const ctxSize = Number(u.context_size || 0);
  cEl.innerText = ctxUsed > 0
    ? (ctxSize > 0 ? `${ctxUsed.toLocaleString()} / ${ctxSize.toLocaleString()}` : ctxUsed.toLocaleString())
    : 'Starting...';

  const totalTok = Number(u.total_tokens || 0);
  if (totalTok > 0) {
    animateNumericText(tEl, totalTok, v => `${Math.round(v).toLocaleString()} tokens`, 320);
    const parts = [
      `in ${Number(u.input_tokens || 0).toLocaleString()}`,
      `cached ${Number(u.cached_tokens || 0).toLocaleString()}`,
      `out ${Number(u.output_tokens || 0).toLocaleString()}`,
    ];
    if (Number(u.thought_tokens || 0) > 0) {
      parts.push(`reasoning ${Number(u.thought_tokens).toLocaleString()}`);
    }
    bEl.innerText = parts.join(' · ');
  } else if (u.is_final) {
    tEl.innerText = 'Not reported';
    bEl.innerText = ctxUsed > 0 ? `${ctxUsed.toLocaleString()} in context` : '—';
  } else if (ctxUsed > 0) {
    tEl.innerText = `≥ ${ctxUsed.toLocaleString()} tokens`;
    bEl.innerText = 'Live context · exact totals at turn end';
  } else {
    tEl.innerText = 'Pending...';
    bEl.innerText = '—';
  }
}

export function resetPipelineRail() {
  document.querySelectorAll('.pipe-step').forEach(el => {
    el.classList.remove('is-active', 'is-done', 'is-warn');
  });
}

export function setPipelineStage(stepNum, stateClass) {
  const target = document.querySelector(`.pipe-step[data-pipe="${stepNum}"]`);
  if (!target) return;
  target.classList.remove('is-active', 'is-done', 'is-warn');
  if (stateClass) target.classList.add(stateClass);
}

export function syncPipelineFromStageLabel(label = '', status = '') {
  const low = String(label || '').toLowerCase();
  if (low.includes('evidence') || low.includes('ready')) {
    setPipelineStage(1, status === 'completed' ? 'is-done' : 'is-active');
    if (status === 'completed') setPipelineStage(2, 'is-active');
  } else if (low.includes('model') || low.includes('analyz')) {
    setPipelineStage(1, 'is-done');
    setPipelineStage(2, status === 'completed' ? 'is-done' : 'is-active');
    if (status === 'completed') setPipelineStage(3, 'is-active');
  } else if (low.includes('verify') || low.includes('measure')) {
    setPipelineStage(1, 'is-done');
    setPipelineStage(2, 'is-done');
    setPipelineStage(3, status === 'completed' ? 'is-done' : (status === 'warning' ? 'is-warn' : 'is-active'));
  } else if (low.includes('export') || low.includes('verified')) {
    setPipelineStage(1, 'is-done');
    setPipelineStage(2, 'is-done');
    setPipelineStage(3, status === 'warning' ? 'is-warn' : 'is-done');
    setPipelineStage(4, status === 'warning' ? 'is-warn' : 'is-done');
  }
}

export function syncPipelineFromSession(session) {
  resetPipelineRail();
  if (!session || session.status === 'new') return;
  if (session.status === 'completed') {
    [1, 2, 3, 4].forEach(n => setPipelineStage(n, 'is-done'));
  } else if (session.status === 'review_required') {
    setPipelineStage(1, 'is-done');
    setPipelineStage(2, 'is-done');
    setPipelineStage(3, 'is-warn');
  } else if (session.status === 'stopped' || session.status === 'timed_out' || session.status === 'failed') {
    setPipelineStage(1, 'is-done');
    setPipelineStage(2, 'is-warn');
  } else if (session.status === 'running') {
    setPipelineStage(1, 'is-done');
    setPipelineStage(2, 'is-active');
  }
}
