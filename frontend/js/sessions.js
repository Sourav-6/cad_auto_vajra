import { studioActions, state, engineLabelFor, formatBytes, getSession, persistOpenSessions, readStoredActiveSession, readStoredSessionIds, sessionDisplayStatus, sessionMetaLine, sessionStatusLabel, writeStoredActiveSession } from './state.js';
import { appendLog, showToast, syncSessionGlide, toggleSearchExpand, wireSearchExpandControl } from './feedback.js';
import { applyMetrics, clearExports, resetMetrics, resetPipelineRail, setApproveReviewVisible, setExports, syncPipelineFromSession } from './telemetry.js';
import { clearAllCommittedScales, hidePdfCrispTile, loadPreviewImageWithHandoff, maybeUpgradePdfPreview, refresh3dPreview, resetZoom, updateMinimap } from './viewport.js';
import { renderAttachmentsTray, selectPreview } from './attachments.js';
import { resetClarification, syncClarificationForSession } from './clarification.js';
import { setEngine, setKernel, updateBuildButtonForSession } from './engines.js';

export function renderSessionBar() {
  const tabs = document.getElementById('sessionTabs');
  const countEl = document.getElementById('sessionCount');
  if (!tabs) return;
  const prevGlideRect = tabs._lastGlideRect || null;

  const openSessions = state.sessions.filter(s => state.openSessionIds.includes(s.id));
  tabs.innerHTML = '';
  if (countEl) countEl.innerText = `Sessions (${openSessions.length}/${state.sessions.length})`;

  openSessions.forEach(session => {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.className = 'session-tab' + (session.id === state.activeSessionId ? ' active' : '');
    tab.setAttribute('role', 'tab');
    tab.setAttribute('aria-selected', session.id === state.activeSessionId ? 'true' : 'false');
    tab.dataset.sessionId = session.id;
    tab.title = `${session.title}\n${sessionMetaLine(session)}${session.failure_reason ? '\n' + session.failure_reason : ''}`;
    tab.onclick = () => activateSession(session.id);

    const dot = document.createElement('span');
    dot.className = `session-dot ${session.status}`;

    const name = document.createElement('span');
    name.className = 'session-name';
    name.innerText = session.title || session.id;

    tab.append(dot, name);

    if (state.sessionStages[session.id]) {
      const stage = document.createElement('span');
      stage.className = 'session-stage';
      stage.style.cssText = 'font-family:JetBrains Mono,monospace;font-size:9.5px;color:var(--ink-faint);';
      stage.innerText = state.sessionStages[session.id];
      tab.appendChild(stage);
    }

    if (session.id === state.activeSessionId ? openSessions.length > 1 : true) {
      const close = document.createElement('span');
      close.className = 'session-close';
      close.setAttribute('role', 'button');
      close.setAttribute('aria-label', `Close ${session.title}`);
      close.title = 'Close tab';
      close.innerText = '×';
      close.onclick = (event) => {
        event.stopPropagation();
        closeSessionTab(session.id);
      };
      tab.appendChild(close);
    }

    tabs.appendChild(tab);
  });

  const activeTab = tabs.querySelector('.session-tab.active');
  if (activeTab && activeTab.scrollIntoView) {
    activeTab.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
  syncSessionGlide(tabs, false, prevGlideRect);

  renderSessionDetail();
}

export function renderSessionDetail() {
  const detail = document.getElementById('sessionDetail');
  if (!detail) return;
  const session = getSession(state.activeSessionId);
  if (!session) {
    detail.hidden = true;
    return;
  }
  detail.hidden = false;

  document.getElementById('sessionDetailTitle').innerText = session.title || session.id;
  const meta = sessionMetaLine(session) + (session.failure_reason ? ` · ${session.failure_reason}` : '');
  document.getElementById('sessionDetailMeta').innerText = meta;

  const drawings = document.getElementById('sessionDetailDrawings');
  drawings.innerHTML = '';
  const source = state.sessionDrawingSource[session.id];
  (session.drawings || []).forEach(name => {
    const chip = document.createElement('span');
    chip.className = 'session-drawing'
      + (source === 'queued' ? ' queued' : '')
      + (source === 'fallback' ? ' fallback' : '');
    chip.title = source === 'queued' ? `${name} (restored from drawing queue)`
      : source === 'uploaded' ? `${name} (available in uploads; not in queue)`
      : name;
    chip.innerText = name;
    drawings.appendChild(chip);
  });
  if (source === 'fallback') {
    const chip = document.createElement('span');
    chip.className = 'session-drawing fallback';
    chip.innerText = 'overview crop · drawing not in queue';
    drawings.appendChild(chip);
  } else if (!session.drawings || session.drawings.length === 0) {
    const chip = document.createElement('span');
    chip.className = 'session-drawing';
    chip.innerText = session.prompt ? session.prompt.slice(0, 60) : 'No drawing';
    drawings.appendChild(chip);
  }

  const actions = document.getElementById('sessionDetailActions');
  actions.innerHTML = '';

  if (session.resumable) {
    const resume = document.createElement('button');
    resume.type = 'button';
    resume.className = 'btn btn-sm btn-primary';
    resume.innerText = 'Continue build';
    resume.disabled = Boolean(state.activeBuildId);
    resume.title = session.status === 'review_required'
      ? 'Continue the checkpoint after reviewing the specifications'
      : 'Continue this checkpoint without rebuilding completed parts';
    resume.onclick = () => studioActions.resumeActiveSession?.();
    actions.appendChild(resume);
  }

  const folder = document.createElement('button');
  folder.type = 'button';
  folder.className = 'btn btn-sm';
  folder.innerText = 'Open folder';
  folder.onclick = openActiveSessionFolder;
  actions.appendChild(folder);

  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'btn btn-sm';
  remove.innerText = 'Delete';
  remove.disabled = Boolean(session.active);
  remove.title = session.active ? 'Stop the running build before deleting this session' : 'Delete this session and its artifacts';
  remove.onclick = deleteActiveSession;
  actions.appendChild(remove);

  const outputs = session.outputs || [];
  const picked = [];
  ['sc', 'step', 'stp', 'json', 'png'].forEach(kind => {
    const match = outputs.find(o => o.kind === kind && !picked.includes(o));
    if (match) picked.push(match);
  });
  picked.slice(0, 4).forEach(output => {
    const link = document.createElement('a');
    link.className = 'session-output';
    link.href = output.url;
    link.download = output.name;
    link.title = `${output.name} (${formatBytes(output.size_bytes)})`;
    link.innerText = output.kind.toUpperCase();
    actions.appendChild(link);
  });
}

export function renderSessionBarSkeleton(count = 3) {
  const tabs = document.getElementById('sessionTabs');
  if (!tabs) return;
  tabs.classList.remove('pill-ready');
  tabs.innerHTML = '';
  for (let i = 0; i < count; i++) {
    const skel = document.createElement('span');
    skel.className = 'skel-session-tab';
    skel.setAttribute('aria-hidden', 'true');
    const dot = document.createElement('span');
    dot.className = 'skel';
    dot.style.cssText = 'width:7px;height:7px;border-radius:50%;';
    const line = document.createElement('span');
    line.className = 'skel';
    line.style.cssText = `width:${74 + (i % 3) * 18}px;height:10px;border-radius:4px;`;
    skel.append(dot, line);
    tabs.appendChild(skel);
  }
}

export function renderSessionHistory() {
  const list = document.getElementById('sessionHistoryList');
  if (!list) return;
  list.innerHTML = '';
  const query = (state.sessionSearchQuery || '').trim().toLowerCase();
  const filtered = query
    ? state.sessions.filter(session => {
        const hay = [
          session.title || '',
          session.id || '',
          session.engine || '',
          session.backend || '',
          sessionDisplayStatus(session),
          ...(session.drawings || []),
        ].join(' ').toLowerCase();
        return hay.includes(query);
      })
    : state.sessions;

  if (!filtered.length) {
    const empty = document.createElement('div');
    empty.className = 'session-history-empty';
    empty.innerText = query ? `No sessions matching "${state.sessionSearchQuery.trim()}".` : 'No build sessions on disk yet.';
    list.appendChild(empty);
    return;
  }
  filtered.forEach(session => {
    const item = document.createElement('button');
    item.type = 'button';
    item.className = 'session-history-item';
    item.onclick = () => activateSession(session.id);

    const dot = document.createElement('span');
    dot.className = `session-dot ${session.status}`;

    const name = document.createElement('span');
    name.className = 'session-history-name';
    name.innerText = session.title || session.id;

    const meta = document.createElement('span');
    meta.className = 'session-history-meta';
    meta.innerText = sessionStatusLabel(sessionDisplayStatus(session));

    item.append(dot, name, meta);
    list.appendChild(item);
  });
}

export function toggleSessionSearch(force) {
  toggleSearchExpand('sessionSearchExpand', 'sessionHistorySearch', force);
}

export function clearSessionSearch() {
  const input = document.getElementById('sessionHistorySearch');
  const wrap = document.getElementById('sessionSearchExpand');
  if (input) input.value = '';
  if (wrap) wrap.classList.remove('has-query');
  state.sessionSearchQuery = '';
  renderSessionHistory();
  if (input) input.focus();
}

export function initSessionSearch() {
  wireSearchExpandControl({
    wrapId: 'sessionSearchExpand',
    inputId: 'sessionHistorySearch',
    onQuery: (q) => {
      state.sessionSearchQuery = q;
      renderSessionHistory();
    },
  });
}

export function toggleSessionHistory(force) {
  const popover = document.getElementById('sessionHistory');
  if (!popover) return;
  const show = typeof force === 'boolean' ? force : popover.hidden;
  popover.hidden = !show;
  if (show) renderSessionHistory();
}

export function scheduleSessionRefresh(delay = 400) {
  if (state.sessionRefreshTimer) clearTimeout(state.sessionRefreshTimer);
  state.sessionRefreshTimer = setTimeout(() => {
    state.sessionRefreshTimer = null;
    loadSessions();
  }, delay);
}

export async function loadSessions() {
  if (!state.sessions.length) renderSessionBarSkeleton(3);
  try {
    const res = await fetch('/api/sessions?limit=200');
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || 'Session scan failed');
    state.sessions = Array.isArray(data.sessions) ? data.sessions : [];

    const valid = new Set(state.sessions.map(s => s.id));
    const stored = readStoredSessionIds().filter(id => valid.has(id));
    if (stored.length) {
      state.openSessionIds = stored;
    } else {
      const defaults = state.sessions
        .filter(s => s.status === 'running' || s.resumable)
        .map(s => s.id);
      state.sessions.slice(0, 6).forEach(s => {
        if (!defaults.includes(s.id)) defaults.push(s.id);
      });
      state.openSessionIds = defaults;
    }
    state.sessions.forEach(s => {
      if (s.active && !state.openSessionIds.includes(s.id)) state.openSessionIds.unshift(s.id);
    });
    Object.keys(state.sessionDrawingSource).forEach(id => {
      if (!valid.has(id)) delete state.sessionDrawingSource[id];
    });
    persistOpenSessions();

    let nextActive = state.activeSessionId || readStoredActiveSession();
    if (nextActive && !valid.has(nextActive)) nextActive = null;
    if (!nextActive && state.openSessionIds.length) nextActive = state.openSessionIds[0];

    if (nextActive) {
      await activateSession(nextActive, { log: false, restore: nextActive !== state.activeSessionId });
    } else {
      state.activeSessionId = null;
      state.lastResumableJobId = null;
      writeStoredActiveSession(null);
      resetMetrics();
      renderSessionBar();
    }
    renderSessionHistory();
  } catch (err) {
    console.warn('Session scan failed:', err);
    renderSessionBar();
  }
}

export async function activateSession(id, options = {}) {
  const session = getSession(id);
  if (!session) return;
  const changed = state.activeSessionId !== id;
  const isNewSession = session.status === 'new';
  state.pendingSessionName = isNewSession ? (session.title || session.name || '') : '';
  state.pendingSessionId = isNewSession ? session.id : '';
  state.activeSessionId = id;
  state.lastResumableJobId = id;
  writeStoredActiveSession(id);
  if (!state.openSessionIds.includes(id)) {
    state.openSessionIds.unshift(id);
    persistOpenSessions();
  }
  toggleSessionHistory(false);
  renderSessionBar();
  const sessionEngine = (session.engine === 'api' || session.engine === 'codex' || session.engine === 'local')
    ? session.engine
    : '';
  if (!state.activeBuildId && sessionEngine && sessionEngine !== state.buildEngine) {
    const seg = document.querySelector(`[data-engine="${sessionEngine}"]`);
    if (seg) setEngine(sessionEngine, seg, true);
  }
  const sessionKernel = session.backend === 'solidworks' ? 'solidworks' : 'solidcraft';
  if (!state.activeBuildId && sessionKernel !== state.buildKernel) {
    const kSeg = document.querySelector(`[data-kernel="${sessionKernel}"]`);
    setKernel(sessionKernel, kSeg, true);
  }
  updateBuildButtonForSession();
  studioActions.refreshHistoryRail?.(id, { quiet: true });
  if (!state.activeBuildId) {
    syncClarificationForSession(session);
    syncPipelineFromSession(session);
    if (state.viewportMode !== '2d') refresh3dPreview(false);
  }

  if (!state.activeBuildId && changed) {
    resetMetrics();
    const statusEl = document.getElementById('metricStatus');
    if (statusEl) {
      if (session.needs_input) {
        statusEl.style.color = 'var(--warn-text)';
        statusEl.innerText = 'Needs Input';
        setApproveReviewVisible(false);
      } else if (session.status === 'review_required') {
        statusEl.style.color = 'var(--warn-text)';
        statusEl.innerText = 'Review Required';
        setApproveReviewVisible(true);
      } else if (session.status === 'completed') {
        statusEl.style.color = 'var(--ok-text)';
        statusEl.innerText = 'Completed';
        setApproveReviewVisible(false);
      } else if (session.status === 'stopped' || session.status === 'timed_out') {
        statusEl.style.color = 'var(--warn-text)';
        statusEl.innerText = session.status === 'stopped' ? 'Stopped' : 'Timed Out';
        setApproveReviewVisible(false);
      } else if (session.status === 'failed') {
        statusEl.style.color = 'var(--err-text)';
        statusEl.innerText = 'Failed';
        setApproveReviewVisible(false);
      } else {
        statusEl.style.color = 'var(--ink-secondary)';
        statusEl.innerText = 'Idle';
        setApproveReviewVisible(false);
      }
    }
    const hasMetrics = Boolean(session.part_name)
      || (session.volume_mm3 !== null && session.volume_mm3 !== undefined)
      || Number(session.features || 0) > 0;
    if (hasMetrics) {
      applyMetrics({
        part_name: session.part_name,
        volume_mm3: session.volume_mm3,
        features: session.features
      }, { final: true });
    }
  }

  if (options.restore !== false && changed) {
    await restoreSessionContext(session);
  }
  if (options.log !== false) {
    const engineLabel = engineLabelFor(session);
    appendLog(`[SESSION] Restored ${session.title} (${sessionStatusLabel(sessionDisplayStatus(session)).toLowerCase()}, ${engineLabel})`, 'cherry');
  }
  updateBuildButtonForSession();
}

export function showSessionPreview(url, label) {
  const img = document.getElementById('previewImg');
  const empty = document.getElementById('emptyPreview');
  const skeleton = document.getElementById('preview2dSkeleton');
  if (!img || !empty) return;
  img.dataset.upgradedSrc = '';
  clearAllCommittedScales();
  hidePdfCrispTile();
  loadPreviewImageWithHandoff(img, empty, skeleton, url, (loadedImg) => {
    maybeUpgradePdfPreview(loadedImg);
    updateMinimap();
  });
  if (url) {
    const title = document.getElementById('previewTitle');
    if (title) title.innerText = label || 'Session drawing';
    resetZoom(true, '2d');
  }
}

export async function headUploadSize(name) {
  try {
    const res = await fetch('/uploads/' + encodeURIComponent(name), { method: 'HEAD' });
    if (!res.ok) return null;
    return Number(res.headers.get('Content-Length') || 0);
  } catch (e) {
    return null;
  }
}

export async function headUpload(name) {
  return (await headUploadSize(name)) !== null;
}

export async function restoreSessionContext(session) {
  const token = ++state.sessionRestoreToken;
  const outputs = session.outputs || [];
  if (!state.activeBuildId) {
    const step = outputs.find(o => o.kind === 'step' || o.kind === 'stp');
    const sc = outputs.find(o => o.kind === 'sc');
    if (step || sc) setExports(step ? step.url : '', sc ? sc.url : '');
    else clearExports();
  }

  const promptInput = document.getElementById('designPrompt');
  if (promptInput && !state.activeBuildId) {
    promptInput.value = typeof session.prompt === 'string' ? session.prompt : '';
  }

  const archivedInputs = Array.isArray(session.input_files) ? session.input_files : [];
  if (archivedInputs.length > 0 && !state.activeBuildId) {
    const restoredFiles = archivedInputs.map((f, idx) => ({
      id: `sess_${session.id}_${idx}_${f.name}`,
      name: f.name,
      uploadedName: f.name,
      size: Number(f.size_bytes || (session.drawing_sizes || {})[f.name] || 0),
      type: f.name.toLowerCase().endsWith('.pdf') ? 'application/pdf' : 'image/png',
      previewUrl: f.preview_url || f.url,
      dataUrl: f.preview_url || f.url,
      url: f.url,
      detectedTitle: `Archived in ${session.title || session.id}: ${f.name}`
    }));
    state.attachedFiles = restoredFiles;
    state.selectedFileIds = new Set(restoredFiles.map(f => f.id));
    state.currentPreviewIndex = 0;
    state.sessionDrawingSource[session.id] = 'archived';
    renderAttachmentsTray();
    selectPreview(0, true);
    renderSessionDetail();
    return;
  }

  const names = session.drawings || [];
  for (const name of names) {
    const index = state.attachedFiles.findIndex(f => (f.uploadedName || f.name) === name);
    if (index !== -1) {
      state.sessionDrawingSource[session.id] = 'queued';
      selectPreview(index, true);
      renderSessionDetail();
      return;
    }
  }

  const drawingSizes = session.drawing_sizes || {};
  const restoredFromUploads = [];
  for (let i = 0; i < names.length; i++) {
    const name = names[i];
    const isPdf = name.toLowerCase().endsWith('.pdf');
    const previewName = isPdf ? `${name}.png` : name;
    const hasPreview = await headUpload(previewName);
    if (token !== state.sessionRestoreToken) return;
    if (hasPreview) {
      let fileSize = Number(drawingSizes[name] || 0);
      if (!fileSize) {
        fileSize = Number((await headUploadSize(name)) || 0);
        if (token !== state.sessionRestoreToken) return;
      }
      const pUrl = '/uploads/' + encodeURIComponent(previewName);
      restoredFromUploads.push({
        id: `sess_${session.id}_up_${i}_${name}`,
        name: name,
        uploadedName: name,
        size: fileSize,
        type: isPdf ? 'application/pdf' : 'image/png',
        previewUrl: pUrl,
        dataUrl: pUrl,
        detectedTitle: `Session drawing: ${name}`
      });
    }
  }
  if (restoredFromUploads.length > 0 && !state.activeBuildId) {
    state.attachedFiles = restoredFromUploads;
    state.selectedFileIds = new Set(restoredFromUploads.map(f => f.id));
    state.currentPreviewIndex = 0;
    state.sessionDrawingSource[session.id] = 'uploaded';
    renderAttachmentsTray();
    selectPreview(0, true);
    renderSessionDetail();
    return;
  }

  if (session.preview_url) {
    state.sessionDrawingSource[session.id] = 'fallback';
    if (!state.activeBuildId) {
      const fallbackName = names[0] || session.title || 'Session drawing';
      const fallbackSize = Number(drawingSizes[fallbackName] || 0);
      const fallbackItem = {
        id: `sess_${session.id}_fb_0`,
        name: fallbackName,
        uploadedName: names[0] || '',
        size: fallbackSize,
        type: fallbackName.toLowerCase().endsWith('.pdf') ? 'application/pdf' : 'image/png',
        previewUrl: session.preview_url,
        dataUrl: session.preview_url,
        detectedTitle: `Session drawing: ${fallbackName}`
      };
      state.attachedFiles = [fallbackItem];
      state.selectedFileIds = new Set([fallbackItem.id]);
      state.currentPreviewIndex = 0;
      renderAttachmentsTray();
      selectPreview(0, true);
    } else {
      showSessionPreview(session.preview_url, session.title);
    }
    renderSessionDetail();
    return;
  }

  if (!state.activeBuildId) {
    resetSessionWorkspace({ clearPrompt: false });
  }
  renderSessionDetail();
}

export function setSessionStage(jobId, label) {
  if (!jobId) return;
  if (label) state.sessionStages[jobId] = label;
  else delete state.sessionStages[jobId];
  const safeId = (window.CSS && CSS.escape) ? CSS.escape(jobId) : String(jobId).replace(/"/g, '\\"');
  const tab = document.querySelector(`.session-tab[data-session-id="${safeId}"]`);
  if (tab) tab.title = `${getSession(jobId)?.title || jobId}\n${label || ''}`.trim();
  renderSessionBar();
}

export function noteLiveSession(jobId, stageLabel = '') {
  if (!jobId) return;
  if (stageLabel) state.sessionStages[jobId] = stageLabel;
  state.activeSessionId = jobId;
  state.lastResumableJobId = jobId;
  writeStoredActiveSession(jobId);
  if (!state.openSessionIds.includes(jobId)) {
    state.openSessionIds.unshift(jobId);
    persistOpenSessions();
  }
  renderSessionBar();
  scheduleSessionRefresh(120);
}

export function finishLiveSession(jobId) {
  if (jobId) delete state.sessionStages[jobId];
  const session = getSession(jobId || state.activeSessionId);
  if (session) session.active = false;
  renderSessionBar();
  scheduleSessionRefresh(700);
  studioActions.refreshHistoryRail?.(jobId || state.activeSessionId, { quiet: true });
}

export function markLiveSession(jobId, status, resumable) {
  if (jobId) delete state.sessionStages[jobId];
  const session = getSession(jobId || state.activeSessionId);
  if (!session) return;
  session.status = status;
  session.resumable = Boolean(resumable);
  session.active = false;
  renderSessionBar();
}

export function closeSessionTab(jobId) {
  state.openSessionIds = state.openSessionIds.filter(id => id !== jobId);
  persistOpenSessions();
  if (state.activeSessionId === jobId) {
    const next = state.openSessionIds[0] || null;
    if (next) activateSession(next, { log: false, restore: true });
    else clearActiveSession();
    return;
  }
  renderSessionBar();
}

export function defaultSessionName() {
  return `Session ${new Date().toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}`;
}

export function askSessionName(suggested) {
  const entered = window.prompt('Name this build session:', suggested || defaultSessionName());
  return entered === null ? null : entered.trim().slice(0, 80);
}

export function resetSessionWorkspace(options = {}) {
  const clearPrompt = options.clearPrompt !== false;
  state.attachedFiles = [];
  state.selectedFileIds.clear();
  state.currentPreviewIndex = -1;
  const fileInput = document.getElementById('multiFileInput');
  if (fileInput) fileInput.value = '';
  if (clearPrompt) {
    const promptInput = document.getElementById('designPrompt');
    if (promptInput) promptInput.value = '';
  }
  if (options.clearClarification) {
    resetClarification();
  }
  if (!state.activeBuildId) {
    clearExports();
    setApproveReviewVisible(false);
    resetPipelineRail();
  }
  resetZoom();
  renderAttachmentsTray();
  updateBuildButtonForSession();
  if (!state.activeBuildId && state.viewportMode !== '2d') refresh3dPreview(false);
}

export function clearActiveSession() {
  ++state.sessionRestoreToken;
  state.pendingSessionName = '';
  state.pendingSessionId = '';
  state.activeSessionId = null;
  state.lastResumableJobId = null;
  writeStoredActiveSession(null);
  toggleSessionHistory(false);
  resetMetrics();
  resetSessionWorkspace({ clearPrompt: true, clearClarification: true });
  studioActions.clearHistoryRail?.();
  renderSessionBar();
}

export async function startNewSession(options = {}) {
  let name = '';
  if (options.askName) {
    name = askSessionName('');
    if (name === null) return;
  }
  const requestedName = (name || '').trim() || defaultSessionName();

  let session = null;
  try {
    const res = await fetch('/api/sessions/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: requestedName, engine: state.buildEngine, backend: state.buildKernel })
    });
    const data = await res.json();
    if (!data.ok || !data.session) {
      throw new Error(data.error || 'Could not create the session');
    }
    session = data.session;
  } catch (err) {
    appendLog(`[SESSION] Could not create session: ${err.message}`, 'warning');
    return;
  }

  ++state.sessionRestoreToken;
  state.sessions = state.sessions.filter(s => s.id !== session.id);
  state.sessions.unshift(session);
  state.openSessionIds = state.openSessionIds.filter(id => id !== session.id);
  state.openSessionIds.unshift(session.id);
  persistOpenSessions();
  state.pendingSessionName = session.title || session.name || requestedName;
  state.pendingSessionId = session.id;
  state.activeSessionId = session.id;
  state.lastResumableJobId = null;
  writeStoredActiveSession(session.id);
  toggleSessionHistory(false);
  resetMetrics();
  resetSessionWorkspace({ clearPrompt: true, clearClarification: true });
  renderSessionBar();
  studioActions.refreshHistoryRail?.(session.id, { quiet: true });
  appendLog(`[SESSION] New session "${state.pendingSessionName}" created. Add a drawing or describe the part, then build.`, 'muted');
  const promptInput = document.getElementById('designPrompt');
  if (promptInput) promptInput.focus();
}

export async function openActiveSessionFolder() {
  if (!state.activeSessionId) return;
  try {
    const res = await fetch('/api/sessions/open_folder', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job_id: state.activeSessionId })
    });
    const data = await res.json();
    if (!data.ok) appendLog(`[SESSION] ${data.error || 'Could not open the session folder'}`, 'warning');
  } catch (err) {
    appendLog(`[SESSION] Open folder failed: ${err.message}`, 'warning');
  }
}

export async function deleteActiveSession() {
  const session = getSession(state.activeSessionId);
  if (!session) return;
  if (session.active) {
    appendLog('[SESSION] Running sessions cannot be deleted. Stop the build first.', 'warning');
    return;
  }
  if (!confirm(`Delete session "${session.title}"?\n\nThis removes ${session.id} and its artifacts from output/jobs.`)) return;
  try {
    const res = await fetch('/api/sessions/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job_id: session.id })
    });
    const data = await res.json();
    if (!data.ok) {
      appendLog(`[SESSION] ${data.error || 'Delete refused'}`, 'warning');
      return;
    }
    appendLog(`[SESSION] Deleted ${session.title} (${data.removed_files || 0} file(s)).`, 'warning');
    state.openSessionIds = state.openSessionIds.filter(id => id !== session.id);
    persistOpenSessions();
    delete state.sessionDrawingSource[session.id];
    state.activeSessionId = null;
    state.lastResumableJobId = null;
    state.pendingSessionName = '';
    state.pendingSessionId = '';
    writeStoredActiveSession(null);
    resetMetrics();
    await loadSessions();
  } catch (err) {
    appendLog(`[SESSION] Delete failed: ${err.message}`, 'warning');
  }
}

export async function approveReview() {
  const jobId = state.activeSessionId || state.lastResumableJobId;
  if (!jobId) return;
  const btn = document.getElementById('btnApproveReview');
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('/api/sessions/approve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job_id: jobId })
    });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || 'Could not approve review');
    const metricStatus = document.getElementById('metricStatus');
    if (metricStatus) {
      metricStatus.style.color = 'var(--ok-text)';
      metricStatus.innerText = 'Completed';
    }
    setApproveReviewVisible(false);
    resetClarification();
    appendLog('[REVIEW] Approved by user. Status marked Completed.', 'success');
    showToast('Model approved & marked Completed', 'success', 3000);
    await loadSessions();
    studioActions.refreshHistoryRail?.(jobId, { quiet: true });
  } catch (err) {
    if (btn) btn.disabled = false;
    appendLog(`[REVIEW] Approval failed: ${err.message}`, 'warning');
  }
}
