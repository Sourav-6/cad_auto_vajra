/* Modular Session Chat Timeline, Checkpoint Stream & Toggleable Verification/Measurements Dashboard */

import { state, studioActions, getSession } from './state.js';
import { appendLog, copyTextToClipboard, showToast } from './feedback.js';

const RAIL_OPEN_KEY = 'solidflow.layout.history_open';
const RAIL_ANALYTICS_KEY = 'solidflow.layout.analytics_open';
const RAIL_ANALYTICS_VIEW_KEY = 'solidflow.layout.analytics_view';
const RAIL_WIDE_KEY = 'solidflow.layout.history_wide';
const RAIL_WIDTH_KEY = 'solidflow.layout.history_w';

let _spotlightDoubtTimer = null;
let _focusChatTimer = null;
let _composerUnlockTimer = null;
const _seenChatEventIds = new Set();
let _seenChatSessionKey = '';
let _historyDataRev = 0;
let _lastAnalyticsSig = '';
let _lastMeasTableSig = '';
let _lastVerLogsSig = '';
let _lastMeasLogsSig = '';
let _verLogFilter = 'all';

const CHAT_META = {
  build_started: { role: 'user', label: 'Specification Prompt', cls: 'is-prompt' },
  chat_message: { role: 'user', label: 'User Prompt', cls: 'is-prompt' },
  clarification_submitted: { role: 'user', label: 'Confirmation Sent', cls: 'is-reply' },
  clarification_copied: { role: 'user', label: 'Saved to Specs', cls: 'is-reply' },
  review_approved: { role: 'user', label: 'Approved Design', cls: 'is-ok' },
  stage_reached: { role: 'milestone', label: 'Stage', cls: 'is-milestone' },
  checkpoint_saved: { role: 'milestone', label: 'Checkpoint', cls: 'is-ok' },
  measurement_recorded: { role: 'milestone', label: 'Measured', cls: 'is-milestone' },
  clarification_requested: { role: 'ai', label: 'Clarification Needed', cls: 'is-doubt' },
  build_review_required: { role: 'ai', label: 'Review Required', cls: 'is-doubt' },
  clarification_dismissed: { role: 'ai', label: 'Dismissed Notice', cls: 'is-muted' },
  verification_completed: { role: 'ai', label: 'Verification Report', cls: 'is-ok' },
  build_completed: { role: 'ai', label: 'Build Completed', cls: 'is-ok' },
  build_failed: { role: 'ai', label: 'Build Needs Attention', cls: 'is-err' },
  build_stopped: { role: 'ai', label: 'Build Stopped', cls: 'is-warn' },
};

const FILTER_GROUPS = {
  all: null,
  doubts: new Set(['clarification_requested', 'build_review_required']),
  checkpoints: new Set(['stage_reached', 'checkpoint_saved', 'measurement_recorded', 'build_started']),
  verified: new Set(['verification_completed', 'build_completed', 'review_approved', 'build_failed']),
  responses: new Set(['clarification_submitted', 'clarification_copied', 'clarification_dismissed', 'chat_message', 'review_approved']),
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

function fmtArea(value) {
  const num = Number(value);
  if (value == null || !Number.isFinite(num)) return '—';
  return `${num.toLocaleString(undefined, { maximumFractionDigits: 1 })} mm²`;
}

function renderLogSummaryKpis(overviewEl, kpis) {
  if (!overviewEl) return;
  if (!Array.isArray(kpis) || !kpis.length) {
    overviewEl.hidden = true;
    overviewEl.innerHTML = '';
    return;
  }
  overviewEl.hidden = false;
  overviewEl.innerHTML = kpis.map(k => `
    <div class="rail-kpi">
      <span class="rail-kpi-label">${escapeHtml(k.label)}</span>
      <span class="rail-kpi-val ${k.cls || ''}">${escapeHtml(k.val)}</span>
    </div>
  `).join('');
}

function createStructuredLogCard({
  orderLabel,
  title,
  subBits = [],
  statusLabel = 'INFO',
  statusCls = '',
  toneCls = '',
  defaultOpen = true,
  toggleHint = '',
}) {
  const card = document.createElement('div');
  card.className = `rail-log-card is-structured ${toneCls} ${defaultOpen ? '' : 'is-collapsed'}`.replace(/\s+/g, ' ').trim();

  const head = document.createElement('div');
  head.className = 'vlog-head';

  const titleBlock = document.createElement('div');
  titleBlock.className = 'vlog-title-block';

  const titleRow = document.createElement('div');
  titleRow.className = 'vlog-title-row';
  if (orderLabel) {
    const idxChip = document.createElement('span');
    idxChip.className = 'vlog-index-chip';
    idxChip.textContent = orderLabel;
    titleRow.appendChild(idxChip);
  }
  const titleEl = document.createElement('span');
  titleEl.className = 'rail-log-title';
  titleEl.textContent = title || 'Record';
  titleEl.title = title || '';
  titleRow.appendChild(titleEl);
  titleBlock.appendChild(titleRow);

  if (subBits.length) {
    const subline = document.createElement('div');
    subline.className = 'vlog-subline';
    subline.textContent = subBits.join(' · ');
    titleBlock.appendChild(subline);
  }

  const actions = document.createElement('div');
  actions.className = 'vlog-head-actions';

  const pill = document.createElement('span');
  pill.className = `rail-status-pill ${statusCls}`.trim();
  pill.textContent = statusLabel;
  actions.appendChild(pill);

  const body = document.createElement('div');
  body.className = 'vlog-body';
  body.hidden = !defaultOpen;

  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'vlog-toggle-btn';
  const syncToggleLabel = (isOpen) => {
    toggleBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    toggleBtn.textContent = isOpen ? '▴' : (toggleHint ? `▾ ${toggleHint}` : '▾');
    toggleBtn.title = isOpen ? 'Collapse details' : 'Expand details';
  };
  syncToggleLabel(defaultOpen);
  toggleBtn.addEventListener('click', () => {
    const nextOpen = body.hidden;
    body.hidden = !nextOpen;
    card.classList.toggle('is-collapsed', !nextOpen);
    syncToggleLabel(nextOpen);
  });
  actions.appendChild(toggleBtn);

  head.append(titleBlock, actions);
  card.append(head, body);
  return { card, body };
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

function isClarificationActiveForRail() {
  const cId = String(state.clarificationJobId || '');
  const tId = String(state.historyJobId || state.activeSessionId || '');
  return Boolean(cId && tId && cId === tId);
}

function updateRailCounts() {
  const evCount = Array.isArray(state.historyEvents) ? state.historyEvents.length : 0;
  const verCount = Array.isArray(state.historyVerificationLogs) ? state.historyVerificationLogs.length : 0;
  const measCount = Array.isArray(state.historyMeasurementLogs) ? state.historyMeasurementLogs.length : 0;
  const identCount = Array.isArray(state.historyIdentifiedMeasurements) ? state.historyIdentifiedMeasurements.length : 0;
  const headerTotal = evCount > 0 ? evCount : (verCount + measCount + identCount);

  const headerBadge = document.getElementById('historyRailHeaderBadge');
  const railBadge = document.getElementById('historyRailCountBadge');
  const verBadge = document.getElementById('railVerCountBadge');
  const measBadge = document.getElementById('railMeasCountBadge');
  const tlBadge = document.getElementById('railTimelineCountBadge');
  const identBadge = document.getElementById('railIdentMeasCountBadge');
  const analyticsToggleBadge = document.getElementById('railAnalyticsToggleBadge');
  const tabVerBadge = document.getElementById('analyticsTabVerCount');
  const tabMeasBadge = document.getElementById('analyticsTabMeasCount');

  if (headerBadge) headerBadge.textContent = String(headerTotal);
  if (railBadge) railBadge.textContent = String(headerTotal);
  if (verBadge) verBadge.textContent = String(verCount);
  if (measBadge) measBadge.textContent = String(measCount);
  if (tabVerBadge) tabVerBadge.textContent = String(verCount);
  if (tabMeasBadge) tabMeasBadge.textContent = String(measCount);
  if (tlBadge) tlBadge.textContent = String(evCount);
  if (identBadge) identBadge.textContent = String(identCount);
  if (analyticsToggleBadge) analyticsToggleBadge.textContent = String(identCount || (verCount + measCount));

  const pdfBtn = document.getElementById('btnDownloadAnalyticsPdf');
  const activeJob = String(state.historyJobId || state.activeSessionId || '').trim();
  if (pdfBtn && !pdfBtn.dataset.downloading) {
    pdfBtn.disabled = !activeJob;
  }
}

export function applyAnalyticsViewState() {
  const analyticsPane = document.getElementById('railAnalyticsPane');
  const valid = ['all', 'table', 'verification', 'measurements'];
  const view = valid.includes(state.analyticsView) ? state.analyticsView : 'all';
  state.analyticsView = view;
  if (analyticsPane) {
    analyticsPane.dataset.aview = view;
  }
  document.querySelectorAll('#analyticsViewPills .history-filter-btn').forEach(btn => {
    const active = btn.dataset.aview === view;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  const verFocusBtn = document.getElementById('btnFocusVerLogs');
  if (verFocusBtn) {
    const isVerFocused = view === 'verification';
    verFocusBtn.textContent = isVerFocused ? 'Show All Views' : 'Full Height';
    verFocusBtn.setAttribute('aria-pressed', isVerFocused ? 'true' : 'false');
  }
  const measFocusBtn = document.getElementById('btnFocusMeasLogs');
  if (measFocusBtn) {
    const isMeasFocused = view === 'measurements';
    measFocusBtn.textContent = isMeasFocused ? 'Show All Views' : 'Full Height';
    measFocusBtn.setAttribute('aria-pressed', isMeasFocused ? 'true' : 'false');
  }
}

export function setAnalyticsView(view, btn = null) {
  const valid = ['all', 'table', 'verification', 'measurements'];
  const next = valid.includes(view) ? view : 'all';
  state.analyticsView = next;
  try { localStorage.setItem(RAIL_ANALYTICS_VIEW_KEY, next); } catch (e) {}
  applyAnalyticsViewState();
  if (btn && typeof btn.blur === 'function') btn.blur();
  const scrollEl = document.getElementById('historyRailScroll');
  if (scrollEl) scrollEl.scrollTop = 0;
  if (!state.historyAnalyticsOpen) {
    toggleAnalyticsPanel(true);
  }
}

export function applyAnalyticsPanelState() {
  const chatPane = document.getElementById('railChatPane');
  const analyticsPane = document.getElementById('railAnalyticsPane');
  const analyticsBtn = document.getElementById('btnAnalyticsToggle');
  const titleText = document.getElementById('historyRailTitleText');
  const on = Boolean(state.historyAnalyticsOpen);

  if (chatPane) chatPane.hidden = on;
  if (analyticsPane) analyticsPane.hidden = !on;
  if (analyticsBtn) analyticsBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
  applyAnalyticsViewState();
  if (titleText) {
    const nextTitle = on ? 'Verification & Analytics' : 'Session Chat';
    if (titleText.textContent !== nextTitle) {
      titleText.textContent = nextTitle;
      titleText.classList.remove('is-swapping');
      requestAnimationFrame(() => {
        titleText.classList.add('is-swapping');
        clearTimeout(titleText._swapTimer);
        titleText._swapTimer = setTimeout(() => titleText.classList.remove('is-swapping'), 250);
      });
    }
  }
}

export function applyRailWidthState() {
  const rail = document.getElementById('historyRail');
  const widthBtn = document.getElementById('btnRailWidthToggle');
  const wide = Boolean(state.historyRailWide);
  if (rail) rail.classList.toggle('is-rail-wide', wide);
  if (widthBtn) {
    widthBtn.setAttribute('aria-pressed', wide ? 'true' : 'false');
    widthBtn.textContent = wide ? '><' : '↔';
  }
}

export function applyHistoryRailState() {
  const main = document.querySelector('main');
  const toggleBtn = document.getElementById('btnHistoryRailToggle');
  const open = Boolean(state.historyRailOpen);
  if (main) main.classList.toggle('is-history-collapsed', !open);
  if (toggleBtn) toggleBtn.setAttribute('aria-pressed', open ? 'true' : 'false');
  applyAnalyticsPanelState();
  applyRailWidthState();
}

export function toggleHistoryRail(force) {
  const next = typeof force === 'boolean' ? force : !state.historyRailOpen;
  state.historyRailOpen = next;
  try { localStorage.setItem(RAIL_OPEN_KEY, next ? '1' : '0'); } catch (e) {}
  applyHistoryRailState();
  if (next) {
    const targetId = state.activeSessionId || state.pendingSessionId || state.lastResumableJobId;
    requestAnimationFrame(() => {
      if (!state.historyRailOpen) return;
      if (targetId && !state.historyEvents.length && !state.historyIdentifiedMeasurements.length) {
        loadSessionHistory(targetId, { quiet: true });
      } else if (!state.historyAnalyticsOpen) {
        scrollChatToLatest();
      }
    });
  }
}

export function toggleAnalyticsPanel(force) {
  const next = typeof force === 'boolean' ? force : !state.historyAnalyticsOpen;
  state.historyAnalyticsOpen = next;
  try { localStorage.setItem(RAIL_ANALYTICS_KEY, next ? '1' : '0'); } catch (e) {}
  if (!state.historyRailOpen && next) {
    state.historyRailOpen = true;
    try { localStorage.setItem(RAIL_OPEN_KEY, '1'); } catch (e) {}
  }
  applyHistoryRailState();
  if (next) {
    const session = getSession(state.historyJobId || state.activeSessionId);
    renderMeasurementsAnalytics(state.historyAnalytics, session);
    renderIdentifiedMeasurementsTable(state.historyIdentifiedMeasurements);
    renderVerificationLogs(state.historyVerificationLogs);
    renderMeasurementLogs(state.historyMeasurementLogs);
  } else {
    requestAnimationFrame(() => scrollChatToLatest());
  }
}

export function toggleRailWidthPreset(force) {
  const next = typeof force === 'boolean' ? force : !state.historyRailWide;
  state.historyRailWide = next;
  const targetPx = next ? 580 : 350;
  document.documentElement.style.setProperty('--history-rail-w', `${targetPx}px`);
  try {
    localStorage.setItem(RAIL_WIDE_KEY, next ? '1' : '0');
    localStorage.setItem(RAIL_WIDTH_KEY, String(targetPx));
  } catch (e) {}
  applyRailWidthState();
}

export function scrollChatToLatest(behavior = 'auto') {
  const feed = document.getElementById('historyTimelineList');
  const jumpBtn = document.getElementById('btnChatJumpLatest');
  if (!feed) return;
  if (behavior === 'smooth' && typeof feed.scrollTo === 'function') {
    feed.scrollTo({ top: feed.scrollHeight, behavior: 'smooth' });
  } else {
    feed.scrollTop = feed.scrollHeight;
  }
  if (jumpBtn) jumpBtn.hidden = true;
}

export function revealActiveDoubtInChat({ focusInput = false, pulse = false } = {}) {
  const feed = document.getElementById('historyTimelineList');
  const activeRow = feed ? (feed.querySelector('.chat-row.is-active-doubt') || feed.querySelector('.chat-row-ai.is-doubt:last-of-type')) : null;
  if (activeRow && feed) {
    const targetTop = Math.max(0, (activeRow.offsetTop || 0) - Math.max(0, (feed.clientHeight || 0) - (activeRow.offsetHeight || 0) - 14));
    if (typeof feed.scrollTo === 'function') {
      feed.scrollTo({ top: targetTop, behavior: 'smooth' });
    } else {
      feed.scrollTop = feed.scrollHeight;
    }
    if (pulse) {
      activeRow.classList.remove('is-just-arrived');
      void activeRow.offsetWidth;
      activeRow.classList.add('is-just-arrived');
      clearTimeout(_spotlightDoubtTimer);
      _spotlightDoubtTimer = setTimeout(() => activeRow.classList.remove('is-just-arrived'), 1200);
    }
  } else {
    scrollChatToLatest(pulse ? 'smooth' : 'auto');
  }
  const composerEl = document.getElementById('railChatComposer');
  if (pulse && composerEl && !composerEl.hidden) {
    composerEl.classList.remove('is-unlocking');
    void composerEl.offsetWidth;
    composerEl.classList.add('is-unlocking');
    clearTimeout(_composerUnlockTimer);
    _composerUnlockTimer = setTimeout(() => composerEl.classList.remove('is-unlocking'), 750);
  }
  clearTimeout(_focusChatTimer);
  const tryFocusChatInput = () => {
    const chatIn = document.getElementById('railChatInput');
    const activeEl = document.activeElement;
    const editingInline = activeEl && activeEl.classList && activeEl.classList.contains('clarify-table-input');
    if (chatIn && !chatIn.disabled && !chatIn.readOnly && state.historyRailOpen && !state.historyAnalyticsOpen && !editingInline) {
      chatIn.focus({ preventScroll: true });
    }
  };
  if (focusInput && isClarificationActiveForRail() && state.historyRailOpen && !state.historyAnalyticsOpen) {
    tryFocusChatInput();
    _focusChatTimer = setTimeout(tryFocusChatInput, 260);
  }
}

export function clearHistoryRail() {
  ++state._historySeq;
  ++_historyDataRev;
  _verLogFilter = 'all';
  _seenChatEventIds.clear();
  _seenChatSessionKey = '';
  document.querySelectorAll('#verLogFilterPills .history-filter-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.vfilter === 'all');
  });
  state.historyJobId = null;
  state.historySessionPrompt = '';
  state.historyEvents = [];
  state.historyVerificationLogs = [];
  state.historyMeasurementLogs = [];
  state.historyIdentifiedMeasurements = [];
  state.historySynthetic = false;
  state.historyAnalytics = null;
  const titleEl = document.getElementById('historyRailSessionTitle');
  if (titleEl) titleEl.textContent = 'No active session selected';
  const statusEl = document.getElementById('railAnalyticsStatus');
  if (statusEl) statusEl.textContent = '—';
  updateRailCounts();
  renderMeasurementsAnalytics(null, null);
  renderIdentifiedMeasurementsTable([]);
  renderVerificationLogs([]);
  renderMeasurementLogs([]);
  renderHistoryTimeline([], state.historyFilter);
  syncChatComposerState();
}

export function setHistoryFilter(filter, btn) {
  state.historyFilter = filter || 'all';
  document.querySelectorAll('#historyFilterPills .history-filter-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.hfilter === state.historyFilter);
  });
  renderHistoryTimeline(state.historyEvents, state.historyFilter);
}

export function setMeasurementTableCategory(category, btn) {
  state.historyTableCategory = category || 'all';
  document.querySelectorAll('#measTableFilterPills .history-filter-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.mcat === state.historyTableCategory);
  });
  renderIdentifiedMeasurementsTable(state.historyIdentifiedMeasurements);
}

export function setMeasurementTableSearch(query) {
  state.historyTableSearch = String(query || '').trim();
  renderIdentifiedMeasurementsTable(state.historyIdentifiedMeasurements);
}

export function syncChatComposerState() {
  const composerEl = document.getElementById('railChatComposer');
  const lockedEl = document.getElementById('chatLockedBanner');
  const ctxEl = document.getElementById('chatComposerContext');
  const sendBtn = document.getElementById('btnChatSend');
  const copyBtn = document.getElementById('btnChatCopySpecs');
  const popBtn = document.getElementById('btnChatPopoutClarify');
  const sugBtn = document.getElementById('btnChatUseSuggested');
  const hintEl = document.getElementById('chatComposerHint');
  const inputEl = document.getElementById('railChatInput');

  const activeClarify = isClarificationActiveForRail();
  const isBuilding = Boolean(state.activeBuildId) && !activeClarify;
  const session = getSession(state.historyJobId || state.activeSessionId);
  const canResume = Boolean(session && session.resumable);
  const railCard = document.querySelector('#historyRail .history-rail-card');
  if (railCard) railCard.classList.toggle('has-active-doubt', activeClarify);

  if (composerEl) {
    composerEl.hidden = !activeClarify;
    composerEl.setAttribute('aria-hidden', activeClarify ? 'false' : 'true');
  }
  if (lockedEl) {
    lockedEl.hidden = activeClarify;
    lockedEl.classList.toggle('is-building', isBuilding);
    const lockMsg = document.getElementById('chatLockedBannerText')
      || Array.from(lockedEl.querySelectorAll ? lockedEl.querySelectorAll('span') : []).find(s => !s.classList?.contains('chat-lock-dot'));
    if (lockMsg) {
      lockMsg.textContent = isBuilding
        ? 'Build in progress · Reply input unlocks automatically if a doubt appears.'
        : 'No active doubt · Reply input unlocks when a clarification doubt appears.';
    }
  }

  if (inputEl) {
    inputEl.disabled = !activeClarify;
    inputEl.readOnly = !activeClarify;
    if (!activeClarify) {
      inputEl.value = '';
    } else if (!inputEl.value.trim()) {
      const draft = studioActions.getClarificationDraft?.();
      if (draft && draft.text && document.activeElement !== inputEl) {
        inputEl.value = draft.text;
      }
    }
  }
  if (ctxEl) {
    ctxEl.textContent = 'Needs Clarification — Confirm to Resume';
    ctxEl.classList.toggle('is-warn', activeClarify);
  }
  if (popBtn) popBtn.hidden = !activeClarify;
  if (sugBtn) sugBtn.hidden = !activeClarify;
  if (copyBtn) copyBtn.disabled = !activeClarify;
  if (sendBtn) {
    sendBtn.disabled = !activeClarify;
    sendBtn.textContent = canResume ? 'Apply & Resume' : 'Apply & Build';
  }
  if (hintEl) {
    hintEl.textContent = 'Fill inline table or edit reply below, then Apply & Resume (Ctrl+Enter)';
  }
}

export function fillSuggestedChatReply() {
  if (!isClarificationActiveForRail()) return;
  const inputEl = document.getElementById('railChatInput');
  const draft = studioActions.getClarificationDraft?.();
  const text = (draft && (draft.suggested || draft.text)) || '';
  if (inputEl && text) {
    inputEl.value = text;
    const modalIn = document.getElementById('clarificationInput');
    if (modalIn) {
      modalIn.value = text;
      modalIn.dataset.manualEdit = 'true';
    }
    inputEl.focus();
  }
}

export function openClarificationModalFromChat() {
  studioActions.openFullClarificationModal?.();
}

function readInlineChatReviewEntries() {
  const feed = document.getElementById('historyTimelineList');
  if (!feed) return null;
  const rows = Array.from(feed.querySelectorAll('.chat-review-row'));
  if (!rows.length) return null;
  return rows.map((row, idx) => ({
    item: row.dataset.reviewItem || `Item ${idx + 1}`,
    review: row.querySelector('.chat-rev-note')?.value?.trim() || '',
    correction: row.querySelector('.chat-rev-corr')?.value?.trim() || '',
  }));
}

export async function submitChatComposer(andContinue = true) {
  const inputEl = document.getElementById('railChatInput');
  const text = inputEl ? inputEl.value.trim() : '';
  const activeClarify = isClarificationActiveForRail();

  if (!activeClarify || !studioActions.applyClarificationFromChat) {
    showToast('Chat reply is only enabled when a clarification doubt appears.', 'info', 2200);
    return;
  }

  const inlineEntries = readInlineChatReviewEntries();
  studioActions.applyClarificationFromChat({
    text,
    tableEntries: inlineEntries,
    andContinue,
  });
  if (inputEl) inputEl.value = '';
  syncChatComposerState();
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
  const renderSig = `${_historyDataRev}::${state.historyJobId || ''}::${session ? `${session.status || ''}:${session.volume_mm3 ?? ''}` : 'none'}`;
  if (_lastAnalyticsSig === renderSig) return;
  _lastAnalyticsSig = renderSig;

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
  const units = geo.units || val.units || '';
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
    container.innerHTML = '<div class="history-empty">Select or start a session to inspect analytics, verification logs, and all identified measurements.</div>';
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

export function renderIdentifiedMeasurementsTable(rows) {
  const tbody = document.getElementById('railIdentMeasTableBody');
  const countBadge = document.getElementById('railIdentMeasCountBadge');
  if (!tbody) return;

  const all = Array.isArray(rows) ? rows : [];
  const cat = state.historyTableCategory || 'all';
  const q = (state.historyTableSearch || '').toLowerCase();
  const tableSig = `${_historyDataRev}::${all.length}::${cat}::${q}`;
  if (_lastMeasTableSig === tableSig) return;
  _lastMeasTableSig = tableSig;

  const filtered = all.filter(r => {
    if (!r) return false;
    if (cat === 'evidence') {
      if (r.category !== 'evidence' && r.category !== 'requirement' && r.category !== 'blueprint') return false;
    } else if (cat === 'body') {
      if (r.category !== 'body' && r.category !== 'volume') return false;
    } else if (cat === 'check') {
      if (r.category !== 'check' && r.category !== 'requirement') return false;
    } else if (cat === 'issues') {
      if (r.status !== 'failed' && r.status !== 'unchecked' && r.status !== 'review_required' && r.status !== 'warn') return false;
    }
    if (q) {
      const hay = `${r.id} ${r.name} ${r.source} ${r.kind} ${r.nominal} ${r.actual} ${r.delta} ${r.status} ${r.detail}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (countBadge) {
    countBadge.textContent = filtered.length === all.length ? String(all.length) : `${filtered.length}/${all.length}`;
  }

  tbody.innerHTML = '';
  if (!filtered.length) {
    const tr = document.createElement('tr');
    const td = document.createElement('td');
    td.colSpan = 7;
    td.style.cssText = 'text-align:center; padding:14px 10px; color:var(--ink-muted);';
    td.textContent = all.length ? 'No measurements match your filter.' : 'No identified measurements or dimensions analyzed for this session yet.';
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }

  const frag = typeof document.createDocumentFragment === 'function' ? document.createDocumentFragment() : tbody;
  filtered.slice(0, 200).forEach(r => {
    const tr = document.createElement('tr');
    const st = String(r.status || 'identified').toLowerCase();
    const stCls = (st === 'passed' || st === 'ok')
      ? 'is-ok'
      : ((st === 'failed' || st === 'fail') ? 'is-err' : ((st === 'unchecked' || st === 'review_required' || st === 'warn') ? 'is-warn' : ''));

    const idTd = document.createElement('td');
    idTd.className = 'meas-mono';
    idTd.textContent = r.id || '—';

    const itemTd = document.createElement('td');
    itemTd.className = 'meas-item-cell';
    itemTd.append(document.createTextNode(r.name || '—'));
    if (r.detail) {
      const sub = document.createElement('span');
      sub.className = 'meas-sub-detail';
      sub.textContent = r.detail;
      itemTd.appendChild(sub);
    }

    const srcTd = document.createElement('td');
    srcTd.textContent = r.source || '—';

    const nomTd = document.createElement('td');
    nomTd.className = 'meas-mono';
    nomTd.textContent = r.nominal || '—';

    const actTd = document.createElement('td');
    actTd.className = 'meas-mono';
    actTd.textContent = r.actual || '—';

    const delTd = document.createElement('td');
    delTd.className = 'meas-mono';
    delTd.textContent = r.delta || '—';

    const stTd = document.createElement('td');
    const pill = document.createElement('span');
    pill.className = `rail-status-pill ${stCls}`.trim();
    pill.textContent = st.toUpperCase();
    stTd.appendChild(pill);

    tr.append(idTd, itemTd, srcTd, nomTd, actTd, delTd, stTd);
    frag.appendChild(tr);
  });
  if (frag !== tbody) tbody.appendChild(frag);
}

export function renderVerificationLogs(logs) {
  const listEl = document.getElementById('railVerificationList');
  const overviewEl = document.getElementById('railVerificationOverview');
  const filterPillsEl = document.getElementById('verLogFilterPills');
  if (!listEl) return;

  const items = Array.isArray(logs) ? logs : [];
  const verSig = `${_historyDataRev}::${state.historyJobId || ''}::${items.length}::${_verLogFilter}`;
  if (_lastVerLogsSig === verSig) return;
  _lastVerLogsSig = verSig;

  if (!items.length) {
    renderLogSummaryKpis(overviewEl, []);
    if (filterPillsEl) filterPillsEl.hidden = true;
    const msg = !state.historyJobId && !state.activeSessionId
      ? 'Select a session to inspect verification checks and QA reports.'
      : 'No verification reports or automated checks recorded yet.';
    listEl.innerHTML = `<div class="history-empty">${escapeHtml(msg)}</div>`;
    return;
  }

  let totalChecks = 0;
  let passedChecks = 0;
  let failedChecks = 0;
  let totalFindings = 0;
  items.forEach(it => {
    const chks = Array.isArray(it.checks) ? it.checks : [];
    totalChecks += chks.length;
    chks.forEach(c => {
      const cs = String(c.status || '').toLowerCase();
      if (cs === 'passed' || cs === 'ok') passedChecks++;
      else if (cs === 'failed' || cs === 'fail') failedChecks++;
    });
    totalFindings += (Array.isArray(it.findings) ? it.findings.length : 0) + (Array.isArray(it.review_items) ? it.review_items.length : 0);
  });

  renderLogSummaryKpis(overviewEl, [
    { label: 'Reports', val: String(items.length) },
    {
      label: 'Checks Passed',
      val: totalChecks ? `${passedChecks} / ${totalChecks}` : '0 / 0',
      cls: totalChecks ? (failedChecks > 0 ? 'is-err' : (passedChecks === totalChecks ? 'is-ok' : 'is-warn')) : '',
    },
    { label: 'Findings / Review', val: String(totalFindings), cls: totalFindings > 0 ? 'is-warn' : 'is-ok' },
    { label: 'Failed Checks', val: String(failedChecks), cls: failedChecks > 0 ? 'is-err' : 'is-ok' },
  ]);

  if (filterPillsEl) {
    filterPillsEl.hidden = items.length <= 1;
    filterPillsEl.querySelectorAll('.history-filter-btn').forEach(b => {
      b.classList.toggle('active', b.dataset.vfilter === _verLogFilter);
    });
  }

  const filtered = items.filter(it => {
    const st = String(it.status || 'info').toLowerCase();
    if (_verLogFilter === 'issues') return st !== 'passed' && st !== 'info';
    if (_verLogFilter === 'passed') return st === 'passed';
    return true;
  });

  listEl.innerHTML = '';
  if (!filtered.length) {
    listEl.innerHTML = `<div class="history-empty">${escapeHtml('No verification reports match this status filter.')}</div>`;
    return;
  }

  const verFrag = typeof document.createDocumentFragment === 'function' ? document.createDocumentFragment() : listEl;
  filtered.forEach((item, idx) => {
    const st = String(item.status || 'info').toLowerCase();
    const stCls = st === 'passed' ? 'is-ok' : (st === 'failed' || st === 'err' ? 'is-err' : (st === 'review_required' || st === 'warn' ? 'is-warn' : ''));
    const toneCls = st === 'passed' ? 'tone-ok' : (st === 'failed' || st === 'err' ? 'tone-err' : (st === 'review_required' || st === 'warn' ? 'tone-warn' : 'tone-info'));
    const stLabel = st.replace(/_/g, ' ').toUpperCase();

    const chks = Array.isArray(item.checks) ? item.checks : [];
    const findings = Array.isArray(item.findings) ? item.findings : [];
    const assumptions = Array.isArray(item.assumptions) ? item.assumptions : [];
    const reviewItems = Array.isArray(item.review_items) ? item.review_items : [];
    const subBits = [item.source || '', fmtTimeShort(item.ts)].filter(Boolean);
    const expandAllByDefault = filtered.length <= 3 || idx === 0 || st !== 'passed';

    const { card, body } = createStructuredLogCard({
      orderLabel: `#${idx + 1}`,
      title: item.title || item.source || 'Verification Report',
      subBits,
      statusLabel: stLabel,
      statusCls: stCls,
      toneCls,
      defaultOpen: expandAllByDefault,
      toggleHint: chks.length ? `${chks.length} checks` : 'details',
    });

    const passInCard = chks.filter(c => ['passed', 'ok'].includes(String(c.status || '').toLowerCase())).length;
    const specCells = [];
    if (item.volume_mm3 != null) specCells.push({ label: 'Measured Vol', val: fmtVol(item.volume_mm3) });
    if (item.body_count != null) specCells.push({ label: 'Bodies', val: String(item.body_count) });
    if (item.closed !== null && item.closed !== undefined) {
      specCells.push({ label: 'Shell', val: item.closed ? 'Watertight' : 'Open', cls: item.closed ? 'is-ok' : 'is-warn' });
    }
    if (chks.length && specCells.length > 0) {
      specCells.push({
        label: 'Checks Score',
        val: `${passInCard} / ${chks.length} pass`,
        cls: passInCard === chks.length ? 'is-ok' : 'is-warn',
      });
    }
    if (specCells.length) {
      const mGrid = document.createElement('div');
      mGrid.className = 'vlog-metrics-grid';
      specCells.forEach(sc => {
        const cell = document.createElement('div');
        cell.className = 'vlog-metric-cell';
        cell.innerHTML = `<span class="vlog-metric-label">${escapeHtml(sc.label)}</span><span class="vlog-metric-val ${sc.cls || ''}">${escapeHtml(sc.val)}</span>`;
        mGrid.appendChild(cell);
      });
      body.appendChild(mGrid);
    }

    if (item.summary) {
      const sumBox = document.createElement('div');
      sumBox.className = `vlog-callout ${st === 'passed' ? '' : 'is-warn'}`.trim();
      sumBox.innerHTML = `<span class="vlog-callout-label">Engineering Summary</span><div class="vlog-callout-text">${escapeHtml(item.summary)}</div>`;
      body.appendChild(sumBox);
    }

    if (chks.length) {
      const subhead = document.createElement('div');
      subhead.className = 'vlog-subhead';
      subhead.innerHTML = `<span class="rail-section-label">Automated Checks (${chks.length})</span><span class="vlog-val-chip">${passInCard}/${chks.length} passed</span>`;
      body.appendChild(subhead);

      const chkList = document.createElement('div');
      chkList.className = 'vlog-check-list';
      const initialLimit = 10;
      const extraRows = [];

      chks.forEach((chk, cIdx) => {
        const cStatus = String(chk.status || 'unchecked').toLowerCase();
        const isPass = cStatus === 'passed' || cStatus === 'ok';
        const isFail = cStatus === 'failed' || cStatus === 'fail';

        const row = document.createElement('div');
        row.className = `vlog-check-row ${isFail ? 'is-fail' : (!isPass ? 'is-warn' : '')}`.trim();
        if (cIdx >= initialLimit) {
          row.hidden = true;
          extraRows.push(row);
        }

        const top = document.createElement('div');
        top.className = 'vlog-check-top';

        const idWrap = document.createElement('div');
        idWrap.className = 'vlog-check-id-wrap';
        const mark = document.createElement('span');
        mark.className = `rail-check-badge ${isPass ? 'is-ok' : (isFail ? 'is-err' : 'is-warn')}`;
        mark.textContent = isPass ? '[PASS]' : (isFail ? '[FAIL]' : '[WARN]');
        const nameEl = document.createElement('span');
        nameEl.className = 'vlog-check-name';
        nameEl.textContent = chk.id || `check_${cIdx + 1}`;
        idWrap.append(mark, nameEl);
        top.appendChild(idWrap);

        if (chk.expected != null || chk.actual != null) {
          const ea = document.createElement('div');
          ea.className = 'vlog-check-expact';
          if (chk.expected != null) {
            const expChip = document.createElement('span');
            expChip.className = 'vlog-val-chip';
            expChip.textContent = `Exp: ${chk.expected}`;
            ea.appendChild(expChip);
          }
          if (chk.actual != null) {
            const actChip = document.createElement('span');
            actChip.className = 'vlog-val-chip';
            actChip.textContent = `Act: ${chk.actual}`;
            ea.appendChild(actChip);
          }
          top.appendChild(ea);
        }
        row.appendChild(top);

        if (chk.detail) {
          const detEl = document.createElement('div');
          detEl.className = 'vlog-check-detail';
          detEl.textContent = chk.detail;
          row.appendChild(detEl);
        }
        chkList.appendChild(row);
      });
      body.appendChild(chkList);

      if (extraRows.length) {
        const moreBtn = document.createElement('button');
        moreBtn.type = 'button';
        moreBtn.className = 'vlog-expand-btn';
        moreBtn.textContent = `Show all ${chks.length} checks (+${extraRows.length} more)`;
        moreBtn.addEventListener('click', () => {
          const showingAll = !extraRows[0].hidden;
          extraRows.forEach(r => { r.hidden = showingAll; });
          moreBtn.textContent = showingAll
            ? `Show all ${chks.length} checks (+${extraRows.length} more)`
            : `Show fewer checks`;
        });
        body.appendChild(moreBtn);
      }
    }

    if (reviewItems.length) {
      const revBox = document.createElement('div');
      revBox.className = 'vlog-callout is-warn';
      revBox.innerHTML = `<span class="vlog-callout-label">Review Items (${reviewItems.length})</span>`;
      const ul = document.createElement('ul');
      ul.className = 'vlog-list-items';
      reviewItems.forEach(rv => {
        const li = document.createElement('li');
        const bits = [rv.evidence ? `Evidence: ${rv.evidence}` : '', rv.issue ? `Issue: ${rv.issue}` : '', rv.action ? `Action: ${rv.action}` : ''].filter(Boolean).join(' · ');
        li.textContent = [rv.item || 'Review item', bits].filter(Boolean).join(' — ');
        ul.appendChild(li);
      });
      revBox.appendChild(ul);
      body.appendChild(revBox);
    }

    if (findings.length) {
      const fBox = document.createElement('div');
      fBox.className = 'vlog-callout is-warn';
      fBox.innerHTML = `<span class="vlog-callout-label">Findings (${findings.length})</span>`;
      const ul = document.createElement('ul');
      ul.className = 'vlog-list-items';
      findings.forEach(f => {
        const li = document.createElement('li');
        li.textContent = f;
        ul.appendChild(li);
      });
      fBox.appendChild(ul);
      body.appendChild(fBox);
    }

    if (assumptions.length) {
      const aBox = document.createElement('div');
      aBox.className = 'vlog-callout is-muted';
      aBox.innerHTML = `<span class="vlog-callout-label">Assumptions (${assumptions.length})</span>`;
      const ul = document.createElement('ul');
      ul.className = 'vlog-list-items';
      assumptions.forEach(a => {
        const li = document.createElement('li');
        li.textContent = a;
        ul.appendChild(li);
      });
      aBox.appendChild(ul);
      body.appendChild(aBox);
    }

    verFrag.appendChild(card);
  });
  if (verFrag !== listEl) listEl.appendChild(verFrag);
}

export function renderMeasurementLogs(logs) {
  const listEl = document.getElementById('railMeasurementsList');
  const overviewEl = document.getElementById('railMeasurementsOverview');
  if (!listEl) return;

  const items = Array.isArray(logs) ? logs : [];
  const measSig = `${_historyDataRev}::${state.historyJobId || ''}::${items.length}`;
  if (_lastMeasLogsSig === measSig) return;
  _lastMeasLogsSig = measSig;

  if (!items.length) {
    renderLogSummaryKpis(overviewEl, []);
    const msg = !state.historyJobId && !state.activeSessionId
      ? 'Select a session to inspect part/body solid volumes and bounding boxes.'
      : 'No solid measurements recorded yet.';
    listEl.innerHTML = `<div class="history-empty">${escapeHtml(msg)}</div>`;
    return;
  }

  const ordered = [...items].reverse();
  const latest = ordered[0] || {};
  const shellText = latest.closed === true
    ? `Watertight${latest.body_count != null ? ` (${latest.body_count})` : ''}`
    : (latest.closed === false ? 'Open Sheet' : (latest.body_count != null ? `${latest.body_count} bodies` : 'Measured'));

  renderLogSummaryKpis(overviewEl, [
    { label: 'Snapshots', val: String(items.length) },
    { label: 'Latest Volume', val: fmtVol(latest.volume_mm3), cls: latest.volume_mm3 != null ? 'is-accent' : '' },
    { label: 'Latest Area', val: fmtArea(latest.area_mm2) },
    { label: 'Latest Shell', val: shellText, cls: latest.closed === true ? 'is-ok' : (latest.closed === false ? 'is-warn' : '') },
  ]);

  listEl.innerHTML = '';
  const measFrag = typeof document.createDocumentFragment === 'function' ? document.createDocumentFragment() : listEl;
  ordered.forEach((m, idx) => {
    const isLatest = idx === 0;
    const statusLabel = m.closed === true ? 'WATERTIGHT' : (m.closed === false ? 'OPEN' : (m.volume_mm3 != null ? 'MEASURED' : 'LOG'));
    const statusCls = m.closed === true ? 'is-ok' : (m.closed === false ? 'is-warn' : '');
    const toneCls = m.closed === true ? 'tone-ok' : (m.closed === false ? 'tone-warn' : 'tone-info');
    const subBits = [
      m.source || '',
      m.part_number && m.part_number !== m.label ? `PN: ${m.part_number}` : '',
      fmtTimeShort(m.ts),
    ].filter(Boolean);
    const bodies = Array.isArray(m.bodies) ? m.bodies : [];

    const { card, body } = createStructuredLogCard({
      orderLabel: isLatest ? '#1 LATEST' : `#${idx + 1}`,
      title: m.part_number || m.label || m.source || 'Measurement Snapshot',
      subBits,
      statusLabel,
      statusCls,
      toneCls,
      defaultOpen: idx < 3 || m.closed === false,
      toggleHint: bodies.length ? `${bodies.length} bodies` : fmtVol(m.volume_mm3),
    });

    const specGrid = document.createElement('div');
    specGrid.className = 'mlog-spec-grid';
    [
      { label: 'Total Volume', val: fmtVol(m.volume_mm3), cls: m.volume_mm3 != null ? 'is-ok' : '' },
      { label: 'Surface Area', val: fmtArea(m.area_mm2) },
      { label: 'Solid Bodies', val: m.body_count != null ? String(m.body_count) : (bodies.length ? String(bodies.length) : '—') },
      { label: 'Topology / Ops', val: m.features != null ? `${m.features} features` : (m.closed === true ? 'Closed Solid' : (m.closed === false ? 'Open Shell' : '—')) },
    ].forEach(sp => {
      const cell = document.createElement('div');
      cell.className = 'vlog-metric-cell';
      cell.innerHTML = `<span class="vlog-metric-label">${escapeHtml(sp.label)}</span><span class="vlog-metric-val ${sp.cls || ''}">${escapeHtml(sp.val)}</span>`;
      specGrid.appendChild(cell);
    });
    body.appendChild(specGrid);

    if (bodies.length) {
      const subhead = document.createElement('div');
      subhead.className = 'vlog-subhead';
      subhead.innerHTML = `<span class="rail-section-label">Solid Bodies &amp; Envelopes (${bodies.length})</span>`;
      body.appendChild(subhead);

      const hasAnyArea = bodies.some(b => b && b.area_mm2 != null);
      const wrap = document.createElement('div');
      wrap.className = 'mlog-bodies-wrap';
      const tbl = document.createElement('table');
      tbl.className = 'mlog-bodies-table';
      const thead = document.createElement('thead');
      thead.innerHTML = `<tr><th>Body / Part</th><th>Envelope (mm)</th><th class="mlog-num-right">Volume</th>${hasAnyArea ? '<th class="mlog-num-right">Area</th>' : ''}</tr>`;
      const tbody = document.createElement('tbody');

      const initialLimit = 10;
      const extraBodyRows = [];
      bodies.forEach((b, bIdx) => {
        const tr = document.createElement('tr');
        if (bIdx >= initialLimit) {
          tr.hidden = true;
          extraBodyRows.push(tr);
        }
        const nameTd = document.createElement('td');
        const shellTag = b.closed === true ? ' · closed' : (b.closed === false ? ' · open' : '');
        nameTd.textContent = `${b.name || `Body ${bIdx + 1}`}${shellTag}`;

        const bboxTd = document.createElement('td');
        bboxTd.className = 'mlog-num';
        bboxTd.textContent = (Array.isArray(b.bbox) && b.bbox.length === 3)
          ? b.bbox.map(v => Number(v).toFixed(1)).join(' × ')
          : '—';

        const volTd = document.createElement('td');
        volTd.className = 'mlog-num mlog-num-right';
        volTd.textContent = fmtVol(b.volume_mm3);

        tr.append(nameTd, bboxTd, volTd);
        if (hasAnyArea) {
          const areaTd = document.createElement('td');
          areaTd.className = 'mlog-num mlog-num-right';
          areaTd.textContent = fmtArea(b.area_mm2);
          tr.appendChild(areaTd);
        }
        tbody.appendChild(tr);
      });

      tbl.append(thead, tbody);
      wrap.appendChild(tbl);
      body.appendChild(wrap);

      if (extraBodyRows.length) {
        const moreBtn = document.createElement('button');
        moreBtn.type = 'button';
        moreBtn.className = 'vlog-expand-btn';
        moreBtn.textContent = `Show all ${bodies.length} bodies (+${extraBodyRows.length} more)`;
        moreBtn.addEventListener('click', () => {
          const showingAll = !extraBodyRows[0].hidden;
          extraBodyRows.forEach(r => { r.hidden = showingAll; });
          moreBtn.textContent = showingAll
            ? `Show all ${bodies.length} bodies (+${extraBodyRows.length} more)`
            : `Show fewer bodies`;
        });
        body.appendChild(moreBtn);
      }
    }

    measFrag.appendChild(card);
  });
  if (measFrag !== listEl) listEl.appendChild(measFrag);
}

function bindChatScrollListener(feedEl) {
  if (!feedEl || feedEl.dataset.chatScrollBound) return;
  feedEl.dataset.chatScrollBound = '1';
  feedEl.addEventListener('scroll', () => {
    const jumpBtn = document.getElementById('btnChatJumpLatest');
    if (!jumpBtn) return;
    const distFromBottom = (feedEl.scrollHeight - feedEl.clientHeight) - feedEl.scrollTop;
    jumpBtn.hidden = distFromBottom < 48;
  }, { passive: true });
}

export function renderHistoryTimeline(events, filter = state.historyFilter) {
  const listEl = document.getElementById('historyTimelineList');
  if (!listEl) return;
  bindChatScrollListener(listEl);

  const wasNearBottom = ((listEl.scrollHeight - listEl.clientHeight) - listEl.scrollTop) < 60;
  const all = Array.isArray(events) ? events : [];
  const f = filter || 'all';
  const allowSet = FILTER_GROUPS[f] || null;
  const activeClarify = isClarificationActiveForRail();
  const filtered = all.filter(ev => {
    if (!ev || !ev.kind) return false;
    return allowSet ? allowSet.has(ev.kind) : true;
  });

  if (activeClarify && state.clarificationDoubtText && (f === 'all' || f === 'doubts')) {
    const lastDoubtIdx = all.reduce((acc, ev, i) => (ev && ev.kind === 'clarification_requested' ? i : acc), -1);
    const lastAckOrStartIdx = all.reduce((acc, ev, i) => (
      ev && (ev.kind === 'clarification_submitted' || ev.kind === 'clarification_copied' || ev.kind === 'review_approved' || ev.kind === 'build_started') ? i : acc
    ), -1);
    const hasUnresolvedInList = lastDoubtIdx > lastAckOrStartIdx;
    if (!hasUnresolvedInList) {
      const draft = studioActions.getClarificationDraft?.();
      filtered.push({
        id: 'live_active_doubt',
        kind: 'clarification_requested',
        ts: new Date().toISOString(),
        title: 'Clarification Needed',
        doubt_text: state.clarificationDoubtText,
        review_items: (draft && Array.isArray(draft.items)) ? draft.items : [],
        engine: state.buildEngine || '',
        is_live_doubt: true,
      });
    }
  }

  if (!filtered.length) {
    const emptyMsg = !state.historyJobId && !state.activeSessionId
      ? 'Select or create a session to view the chat timeline, build checkpoints, and verification turns.'
      : (all.length
          ? `No turns match "${f}".`
          : 'No timeline messages yet. Upload a drawing, enter your specification, and build to stream checkpoints here.');
    listEl.innerHTML = `<div class="history-empty">${escapeHtml(emptyMsg)}</div>`;
    return;
  }

  listEl.innerHTML = '';
  const chatFrag = typeof document.createDocumentFragment === 'function' ? document.createDocumentFragment() : listEl;
  const scopeKey = `${state.historyJobId || state.activeSessionId || 'none'}::${f}`;
  const isNewScope = scopeKey !== _seenChatSessionKey;
  if (isNewScope) {
    _seenChatEventIds.clear();
    _seenChatSessionKey = scopeKey;
  }
  const animateWindowStart = Math.max(0, filtered.length - 6);
  let enterStaggerIdx = 0;
  const tagChatEntrance = (el, key, rowIndex) => {
    if (!key || _seenChatEventIds.has(key)) return;
    _seenChatEventIds.add(key);
    if (isNewScope && rowIndex < animateWindowStart) return;
    el.classList.add('is-chat-enter');
    if (isNewScope) {
      el.style.setProperty('--chat-enter-delay', `${Math.min(enterStaggerIdx++, 5) * 28}ms`);
    }
  };
  const lastClarifyIdx = filtered.reduce((acc, ev, idx) => (ev.kind === 'clarification_requested' ? idx : acc), -1);

  filtered.forEach((ev, idx) => {
    const chatMeta = CHAT_META[ev.kind] || { role: 'ai', label: String(ev.kind).replace(/_/g, ' '), cls: 'is-muted' };
    const m = ev.metrics || {};
    const u = ev.usage || ev.tokens || {};
    const volVal = m.volume_mm3 != null ? m.volume_mm3 : ev.volume_mm3;
    const featVal = m.features != null ? m.features : ev.features;
    const bodyVal = m.body_count != null ? m.body_count : ev.body_count;
    const tokVal = u.total_tokens;
    const bodyText = (ev.response_text || ev.doubt_text || ev.summary || '').trim();
    const isEmptyBuildStart = ev.kind === 'build_started' && !bodyText;
    const rowAnimKey = ev.id ? String(ev.id) : `${ev.kind || 'ev'}_${idx}`;

    // 1. Centered Milestone / Checkpoint pills (plus prompt-less build starts)
    if (chatMeta.role === 'milestone' || isEmptyBuildStart) {
      const row = document.createElement('div');
      row.className = 'chat-row chat-row-milestone';
      row.dataset.eventId = ev.id || '';
      tagChatEntrance(row, rowAnimKey, idx);
      const pill = document.createElement('div');
      const mCls = ev.kind === 'checkpoint_saved' ? 'is-ok' : (ev.status === 'warning' ? 'is-warn' : '');
      pill.className = `chat-milestone-pill ${mCls}`.trim();
      const bits = [ev.title || chatMeta.label];
      if (volVal != null && Number.isFinite(Number(volVal)) && !String(bits[0]).includes('mm³')) bits.push(fmtVol(volVal));
      if (featVal != null) bits.push(`${featVal} ops`);
      if (bodyText && !isEmptyBuildStart && bodyText !== ev.title) bits.push(bodyText);
      const tStr = fmtTimeShort(ev.ts);
      const txtSpan = document.createElement('span');
      txtSpan.textContent = bits.join(' · ');
      pill.appendChild(txtSpan);
      if (tStr) {
        const tmSpan = document.createElement('span');
        tmSpan.style.cssText = "opacity:0.7;font-family:'JetBrains Mono',monospace;font-size:9.5px;";
        tmSpan.textContent = tStr;
        pill.appendChild(tmSpan);
      }
      row.appendChild(pill);
      chatFrag.appendChild(row);
      return;
    }

    // 2. Conversational User or AI / Verification Bubble
    const row = document.createElement('article');
    const roleCls = chatMeta.role === 'user' ? 'chat-row-user' : `chat-row-ai ${chatMeta.cls}`;
    row.className = `chat-row ${roleCls}`;
    row.dataset.eventId = ev.id || '';
    tagChatEntrance(row, rowAnimKey, idx);

    const bubble = document.createElement('div');
    bubble.className = 'chat-bubble';

    const sHead = document.createElement('div');
    sHead.className = 'chat-sender-row';
    const who = document.createElement('span');
    who.className = 'chat-sender-name';
    who.textContent = chatMeta.role === 'user'
      ? `You · ${chatMeta.label}`
      : `${ev.engine ? ev.engine.toUpperCase() : 'CAD Agent'} · ${chatMeta.label}`;
    const when = document.createElement('span');
    when.className = 'history-entry-time';
    when.textContent = fmtTimeShort(ev.ts) || ev.ts || '';
    sHead.append(who, when);
    bubble.appendChild(sHead);

    const pills = [];
    if (ev.model) pills.push(ev.model);
    if (volVal != null && Number.isFinite(Number(volVal))) pills.push(fmtVol(volVal));
    if (bodyVal != null) pills.push(`${bodyVal} bodies`);
    if (featVal != null) pills.push(`${featVal} ops`);
    if (ev.duration_s != null) pills.push(`${Number(ev.duration_s).toFixed(1)}s`);
    if (tokVal) pills.push(`${fmtTokens(tokVal)} tok`);
    if (ev.synthetic) pills.push('session archive');
    if (pills.length) {
      const mRow = document.createElement('div');
      mRow.className = 'history-entry-meta';
      pills.forEach(p => {
        const sp = document.createElement('span');
        sp.className = 'history-entry-pill';
        sp.textContent = p;
        mRow.appendChild(sp);
      });
      bubble.appendChild(mRow);
    }

    if (ev.title && ev.title.trim() && ev.title.trim() !== bodyText && ev.kind !== 'build_started') {
      const tEl = document.createElement('div');
      tEl.className = 'history-entry-title';
      tEl.textContent = ev.title.trim();
      bubble.appendChild(tEl);
    }
    if (bodyText) {
      const txtEl = document.createElement('div');
      txtEl.className = 'chat-msg-text';
      txtEl.textContent = bodyText;
      bubble.appendChild(txtEl);
    }

    // Inline interactive review table on the active clarification doubt bubble
    const revItems = Array.isArray(ev.review_items) ? ev.review_items.filter(Boolean) : [];
    const isCurrentBlocker = activeClarify && ev.kind === 'clarification_requested' && idx === lastClarifyIdx;
    if (isCurrentBlocker) {
      row.classList.add('is-active-doubt');
    }
    if (revItems.length) {
      if (isCurrentBlocker) {
        const rBox = document.createElement('div');
        rBox.className = 'chat-inline-review';
        const draft = studioActions.getClarificationDraft?.();
        const existingEntries = (draft && Array.isArray(draft.tableEntries)) ? draft.tableEntries : [];
        revItems.forEach((it, rIdx) => {
          const rRow = document.createElement('div');
          rRow.className = 'chat-review-row';
          rRow.dataset.reviewItem = it.item || `Item ${rIdx + 1}`;
          const info = document.createElement('div');
          info.className = 'chat-review-issue';
          info.innerHTML = `<strong>${escapeHtml(it.item || `Item ${rIdx + 1}`)}</strong> — ${escapeHtml([it.evidence, it.issue, it.action ? `Suggested: ${it.action}` : ''].filter(Boolean).join(' · '))}`;
          const ins = document.createElement('div');
          ins.className = 'chat-review-inputs';
          const prev = existingEntries[rIdx] || {};

          const rIn = document.createElement('input');
          rIn.type = 'text';
          rIn.className = 'clarify-table-input chat-rev-note';
          rIn.placeholder = 'Review...';
          rIn.value = prev.review || '';
          rIn.addEventListener('input', () => studioActions.syncReviewEntryFromChat?.(rIdx, 'review', rIn.value));

          const cIn = document.createElement('input');
          cIn.type = 'text';
          cIn.className = 'clarify-table-input chat-rev-corr';
          cIn.placeholder = 'Decision / fix...';
          cIn.value = prev.correction || '';
          cIn.addEventListener('input', () => studioActions.syncReviewEntryFromChat?.(rIdx, 'correction', cIn.value));

          ins.append(rIn, cIn);
          rRow.append(info, ins);
          rBox.appendChild(rRow);
        });
        bubble.appendChild(rBox);
      } else {
        const rList = document.createElement('div');
        rList.className = 'history-entry-table-list';
        revItems.slice(0, 6).forEach(r => {
          const line = document.createElement('div');
          line.textContent = [r.item || 'Item', r.issue || r.evidence].filter(Boolean).join(': ');
          rList.appendChild(line);
        });
        bubble.appendChild(rList);
      }
    }

    const tableRows = Array.isArray(ev.table_responses)
      ? ev.table_responses.filter(r => r && (r.review || r.correction))
      : [];
    if (tableRows.length) {
      const tWrap = document.createElement('div');
      tWrap.className = 'history-entry-table-list';
      tableRows.forEach(tr => {
        const line = document.createElement('div');
        const bits = [];
        if (tr.review) bits.push(`Review: ${tr.review}`);
        if (tr.correction) bits.push(`Decision: ${tr.correction}`);
        line.textContent = `${tr.item || 'Item'} — ${bits.join(' | ')}`;
        tWrap.appendChild(line);
      });
      bubble.appendChild(tWrap);
    }

    const actRow = document.createElement('div');
    actRow.className = 'history-entry-actions';
    if (ev.kind === 'verification_completed' || ev.kind === 'build_completed' || ev.kind === 'build_failed') {
      const openDashBtn = document.createElement('button');
      openDashBtn.type = 'button';
      openDashBtn.className = 'history-action-btn';
      openDashBtn.textContent = 'Analytics & Table';
      openDashBtn.onclick = () => toggleAnalyticsPanel(true);
      actRow.appendChild(openDashBtn);
    }
    const copyable = eventCopyableText(ev);
    if (copyable) {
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
    }
    if (actRow.children.length) bubble.appendChild(actRow);

    row.appendChild(bubble);
    chatFrag.appendChild(row);
  });
  if (chatFrag !== listEl) listEl.appendChild(chatFrag);

  if (wasNearBottom) {
    listEl.scrollTop = listEl.scrollHeight;
  }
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
  const chatInput = document.getElementById('railChatInput');
  if (state.historyRailOpen && !state.historyAnalyticsOpen && isClarificationActiveForRail() && chatInput) {
    const cur = chatInput.value.trim();
    chatInput.value = cur ? `${cur}\n\n${text}` : text;
    chatInput.focus();
    showToast('Loaded text into clarification reply', 'success', 2200);
    return;
  }
  const promptEl = document.getElementById('designPrompt');
  if (promptEl) {
    const existing = promptEl.value.trim();
    promptEl.value = existing ? `${existing}\n[Confirmation] ${text}` : `[Confirmation] ${text}`;
    studioActions.switchInspectorTab?.('specs');
    promptEl.focus();
    showToast('Inserted response into Specifications panel', 'success', 2200);
  }
}

function parseDownloadFilename(contentDisposition, fallbackName) {
  const header = String(contentDisposition || '');
  const utf8Match = header.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf8Match && utf8Match[1]) {
    try { return decodeURIComponent(utf8Match[1].trim()); } catch (e) {}
  }
  const plainMatch = header.match(/filename="?([^";]+)"?/i);
  if (plainMatch && plainMatch[1]) {
    return plainMatch[1].trim();
  }
  return fallbackName;
}

export async function downloadMeasurementAnalyticsPdf(jobId = null) {
  const targetId = String(jobId || state.historyJobId || state.activeSessionId || state.pendingSessionId || state.lastResumableJobId || '').trim();
  if (!targetId) {
    showToast('Select or run a session first to download Measurement Analytics PDF.', 'warning', 2600);
    return false;
  }
  const btn = document.getElementById('btnDownloadAnalyticsPdf');
  const prevLabel = btn ? btn.textContent : '';
  if (btn) {
    btn.dataset.downloading = '1';
    btn.disabled = true;
    btn.textContent = 'Generating…';
  }
  try {
    const res = await fetch(`/api/sessions/analytics_pdf?job_id=${encodeURIComponent(targetId)}`);
    if (!res.ok) {
      let errMsg = `HTTP ${res.status}`;
      try {
        const errData = await res.json();
        if (errData && errData.error) errMsg = errData.error;
      } catch (e) {}
      throw new Error(errMsg);
    }
    const ctype = String(res.headers.get('content-type') || '').toLowerCase();
    if (!ctype.includes('application/pdf')) {
      throw new Error(`Unexpected response type: ${ctype || 'unknown'}`);
    }
    const blob = await res.blob();
    if (!blob || blob.size === 0) {
      throw new Error('Generated PDF was empty');
    }
    const safeFallback = `${targetId.replace(/[^a-zA-Z0-9._-]+/g, '_')}_measurement_analytics.pdf`;
    const filename = parseDownloadFilename(res.headers.get('content-disposition'), safeFallback);
    const blobUrl = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = blobUrl;
    link.download = filename;
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 1500);
    appendLog(`[ANALYTICS] Downloaded B&W Measurement Analytics PDF: ${filename}`, 'info');
    showToast(`Downloaded ${filename}`, 'success', 2600);
    return true;
  } catch (err) {
    const msg = err && err.message ? err.message : 'PDF download failed';
    appendLog(`[ANALYTICS] PDF export failed: ${msg}`, 'warning');
    showToast(`Measurement PDF failed: ${msg}`, 'warning', 3200);
    return false;
  } finally {
    if (btn) {
      delete btn.dataset.downloading;
      btn.textContent = prevLabel || 'Download PDF';
    }
    updateRailCounts();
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
  updateRailCounts();

  try {
    const res = await fetch(`/api/sessions/history?job_id=${encodeURIComponent(targetId)}`);
    const data = await res.json();
    if (seq !== state._historySeq) return null;
    state.historyLoading = false;
    ++_historyDataRev;
    if (!res.ok || !data || !data.ok) {
      state.historyEvents = [];
      state.historyVerificationLogs = [];
      state.historyMeasurementLogs = [];
      state.historyIdentifiedMeasurements = [];
      updateRailCounts();
      renderMeasurementsAnalytics(null, session);
      renderIdentifiedMeasurementsTable([]);
      renderVerificationLogs([]);
      renderMeasurementLogs([]);
      renderHistoryTimeline([], state.historyFilter);
      syncChatComposerState();
      return null;
    }
    state.historySessionPrompt = data.prompt || '';
    state.historyEvents = Array.isArray(data.events) ? data.events : [];
    state.historyVerificationLogs = Array.isArray(data.verification_logs) ? data.verification_logs : [];
    state.historyMeasurementLogs = Array.isArray(data.measurement_logs) ? data.measurement_logs : [];
    state.historyIdentifiedMeasurements = Array.isArray(data.identified_measurements) ? data.identified_measurements : [];
    state.historySynthetic = Boolean(data.has_synthetic_history);
    state.historyAnalytics = data.analytics || null;
    updateRailCounts();
    renderMeasurementsAnalytics(state.historyAnalytics, session || { id: targetId });
    renderIdentifiedMeasurementsTable(state.historyIdentifiedMeasurements);
    renderVerificationLogs(state.historyVerificationLogs);
    renderMeasurementLogs(state.historyMeasurementLogs);
    renderHistoryTimeline(state.historyEvents, state.historyFilter);
    syncChatComposerState();
    return data;
  } catch (err) {
    if (seq === state._historySeq) {
      state.historyLoading = false;
      ++_historyDataRev;
      updateRailCounts();
      renderMeasurementsAnalytics(null, session);
      renderIdentifiedMeasurementsTable([]);
      renderVerificationLogs([]);
      renderMeasurementLogs([]);
      renderHistoryTimeline([], state.historyFilter);
      syncChatComposerState();
      if (!options.quiet) appendLog(`[HISTORY] Could not load session timeline: ${err.message}`, 'warning');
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
        title: payload.title || (session && (session.title || session.name)) || payload.jobId,
        doubt_text: payload.doubtText || '',
        table_responses: Array.isArray(payload.tableResponses) ? payload.tableResponses : [],
        response_text: payload.responseText || '',
      }),
    });
    const data = await res.json();
    if (res.ok && data && data.ok) {
      if (state.historyJobId === payload.jobId || state.activeSessionId === payload.jobId) {
        ++_historyDataRev;
        state.historyJobId = payload.jobId;
        state.historySessionPrompt = data.prompt || state.historySessionPrompt;
        state.historyEvents = Array.isArray(data.events) ? data.events : [];
        state.historyVerificationLogs = Array.isArray(data.verification_logs) ? data.verification_logs : state.historyVerificationLogs;
        state.historyMeasurementLogs = Array.isArray(data.measurement_logs) ? data.measurement_logs : state.historyMeasurementLogs;
        state.historyIdentifiedMeasurements = Array.isArray(data.identified_measurements) ? data.identified_measurements : state.historyIdentifiedMeasurements;
        state.historyAnalytics = data.analytics || state.historyAnalytics;
        updateRailCounts();
        renderMeasurementsAnalytics(state.historyAnalytics, session || { id: payload.jobId });
        renderIdentifiedMeasurementsTable(state.historyIdentifiedMeasurements);
        renderVerificationLogs(state.historyVerificationLogs);
        renderMeasurementLogs(state.historyMeasurementLogs);
        renderHistoryTimeline(state.historyEvents, state.historyFilter);
        syncChatComposerState();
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
    state.historyRailOpen = savedOpen === '1';
    const savedAnalytics = localStorage.getItem(RAIL_ANALYTICS_KEY);
    state.historyAnalyticsOpen = savedAnalytics === '1';
    const savedAnalyticsView = localStorage.getItem(RAIL_ANALYTICS_VIEW_KEY);
    if (['all', 'table', 'verification', 'measurements'].includes(savedAnalyticsView)) {
      state.analyticsView = savedAnalyticsView;
    }
    const savedWide = localStorage.getItem(RAIL_WIDE_KEY);
    state.historyRailWide = savedWide === '1';
    const savedW = localStorage.getItem(RAIL_WIDTH_KEY);
    if (savedW) {
      const clamped = Math.min(760, Math.max(280, Number(savedW)));
      if (Number.isFinite(clamped)) {
        document.documentElement.style.setProperty('--history-rail-w', `${clamped}px`);
      }
    }
  } catch (e) {}

  const chatInput = document.getElementById('railChatInput');
  if (chatInput && !chatInput.dataset.chatBound) {
    chatInput.dataset.chatBound = '1';
    chatInput.addEventListener('input', () => {
      const modalIn = document.getElementById('clarificationInput');
      if (modalIn && isClarificationActiveForRail()) {
        modalIn.value = chatInput.value;
        modalIn.dataset.manualEdit = 'true';
      }
    });
    chatInput.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        if (!isClarificationActiveForRail()) return;
        e.preventDefault();
        submitChatComposer(true);
      }
    });
  }

  const verFocusBtn = document.getElementById('btnFocusVerLogs');
  if (verFocusBtn && !verFocusBtn.dataset.bound) {
    verFocusBtn.dataset.bound = '1';
    verFocusBtn.addEventListener('click', () => {
      setAnalyticsView(state.analyticsView === 'verification' ? 'all' : 'verification', verFocusBtn);
    });
  }
  const measFocusBtn = document.getElementById('btnFocusMeasLogs');
  if (measFocusBtn && !measFocusBtn.dataset.bound) {
    measFocusBtn.dataset.bound = '1';
    measFocusBtn.addEventListener('click', () => {
      setAnalyticsView(state.analyticsView === 'measurements' ? 'all' : 'measurements', measFocusBtn);
    });
  }
  const verFilterWrap = document.getElementById('verLogFilterPills');
  if (verFilterWrap && !verFilterWrap.dataset.bound) {
    verFilterWrap.dataset.bound = '1';
    verFilterWrap.addEventListener('click', (event) => {
      const btn = event.target && event.target.closest ? event.target.closest('.history-filter-btn[data-vfilter]') : null;
      if (!btn) return;
      _verLogFilter = btn.dataset.vfilter || 'all';
      renderVerificationLogs(state.historyVerificationLogs);
    });
  }

  studioActions.refreshHistoryRail = (jobId, opts) => loadSessionHistory(jobId, opts || {});
  studioActions.clearHistoryRail = () => clearHistoryRail();
  studioActions.onClarificationAction = (payload) => recordClarificationAction(payload);
  studioActions.toggleHistoryRail = (force) => toggleHistoryRail(force);
  studioActions.toggleAnalyticsPanel = (force) => toggleAnalyticsPanel(force);
  studioActions.setAnalyticsView = (view, btn) => setAnalyticsView(view, btn);
  studioActions.downloadMeasurementAnalyticsPdf = (jobId) => downloadMeasurementAnalyticsPdf(jobId);
  studioActions.syncChatComposerState = () => syncChatComposerState();
  studioActions.onClarificationCleared = () => {
    clearTimeout(_focusChatTimer);
    const chatIn = document.getElementById('railChatInput');
    if (chatIn) chatIn.value = '';
    syncChatComposerState();
    renderHistoryTimeline(state.historyEvents, state.historyFilter);
  };
  studioActions.onClarificationOpened = (payload) => {
    const isBuildDoubt = Boolean(payload && payload.fromBuild && !payload.forceDialog);
    const justArrived = Boolean(payload && payload.justArrived);
    if (isBuildDoubt) {
      state.historyAnalyticsOpen = false;
      try { localStorage.setItem(RAIL_ANALYTICS_KEY, '0'); } catch (e) {}
      if (state.historyFilter !== 'all' && state.historyFilter !== 'doubts') {
        const allBtn = document.querySelector('#historyFilterPills .history-filter-btn[data-hfilter="all"]');
        setHistoryFilter('all', allBtn);
      }
      if (!state.historyRailOpen) {
        toggleHistoryRail(true);
      } else {
        applyHistoryRailState();
      }
    }
    const chatIn = document.getElementById('railChatInput');
    if (chatIn && payload && payload.template && document.activeElement !== chatIn) {
      chatIn.value = payload.template;
    }
    syncChatComposerState();
    if (payload && payload.jobId) {
      if (state.historyJobId !== payload.jobId) {
        state.historyJobId = payload.jobId;
        state.historyEvents = [];
      }
      renderHistoryTimeline(state.historyEvents, state.historyFilter);
      if (isBuildDoubt && !state.historyAnalyticsOpen) {
        requestAnimationFrame(() => revealActiveDoubtInChat({ focusInput: true, pulse: justArrived }));
      }
      loadSessionHistory(payload.jobId, { quiet: true }).then(() => {
        if (!state.historyAnalyticsOpen) {
          requestAnimationFrame(() => revealActiveDoubtInChat({ focusInput: isBuildDoubt, pulse: false }));
        }
      });
    } else {
      renderHistoryTimeline(state.historyEvents, state.historyFilter);
      if (isBuildDoubt && !state.historyAnalyticsOpen) {
        requestAnimationFrame(() => revealActiveDoubtInChat({ focusInput: true, pulse: justArrived }));
      }
    }
  };

  const mainEl = document.querySelector('main');
  if (mainEl) mainEl.classList.add('is-hydrating');
  applyHistoryRailState();
  if (mainEl) {
    requestAnimationFrame(() => requestAnimationFrame(() => mainEl.classList.remove('is-hydrating')));
  }
  updateRailCounts();
  renderMeasurementsAnalytics(null, null);
  renderIdentifiedMeasurementsTable([]);
  renderVerificationLogs([]);
  renderMeasurementLogs([]);
  renderHistoryTimeline([], state.historyFilter);
  syncChatComposerState();
}
