/* Shared workbench state, constants, storage helpers, and formatters. */

export const SESSION_OPEN_KEY = 'solidflow.sessions.open';
export const SESSION_ACTIVE_KEY = 'solidflow.sessions.active';

export const SESSION_STATUS_LABELS = {
  new: 'New',
  running: 'Building',
  completed: 'Completed',
  failed: 'Failed',
  stopped: 'Stopped',
  timed_out: 'Timed out',
  review_required: 'Review required',
  needs_input: 'Needs input',
  archived: 'Archived'
};

export const DEFAULT_BUILD_BTN_HTML = `
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
    <polygon points="5 3 19 12 5 21 5 3"/>
  </svg>
  <span>Build 3D Model in SolidCraft</span>
`;

export const DEFAULT_STOP_BTN_HTML = `
  <svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
    <rect x="5" y="5" width="14" height="14" rx="2"/>
  </svg>
  <span>Stop Build</span>
`;

export const studioActions = {};

export const state = {
  attachedFiles: [],
  currentPreviewIndex: -1,
  buildSpeed: 1.0,
  buildEngine: 'local',
  buildKernel: 'solidcraft',
  solidworksStatus: null,
  codexCatalog: null,
  codexSelectionDirty: false,
  apiCatalog: null,
  selectedFileIds: new Set(),
  eventSource: null,
  activeBuildId: null,
  sessions: [],
  activeSessionId: null,
  openSessionIds: [],
  lastResumableJobId: null,
  sessionRefreshTimer: null,
  sessionStages: {},
  sessionDrawingSource: {},
  sessionRestoreToken: 0,
  pendingSessionName: '',
  pendingSessionId: '',
  liveOpsDone: 0,
  liveOpsTotal: 0,
  stopRequested: false,
  validationLogged: false,
  clarificationJobId: null,
  clarificationDoubtText: '',
  dismissedClarifications: new Set(),
  viewStates: {
    '2d': { scale: 1.0, panX: 0, panY: 0, targetScale: 1.0, targetPanX: 0, targetPanY: 0, flingVelX: 0, flingVelY: 0 },
    '3d': { scale: 1.0, panX: 0, panY: 0, targetScale: 1.0, targetPanX: 0, targetPanY: 0, flingVelX: 0, flingVelY: 0 },
  },
  activeSplitPane: '2d',
  activeDragPane: null,
  lastPanMoveTs: 0,
  viewportRafId: null,
  previewDragging: false,
  previewDragStartX: 0,
  previewDragStartY: 0,
  pdfCrispTimer: null,
  pdfCrispAbort: null,
  pdfCrispObjUrl: '',
  pdfTileState: { scale: 1, panX: 0, panY: 0 },
  sfxEnabled: true,
  sfxCtx: null,
  verifyPhaseEnabled: true,
  viewportMode: '2d',
  consoleFilter: 'all',
  consoleSearchQuery: '',
  sessionSearchQuery: '',
  _analysisSeq: 0,
  _preview3dSeq: 0,
  modelSyncing: { codex: false, api: false },
  cmdkSelectedIndex: 0,
  loupeEnabled: false,
  loupeKeyDownAt: 0,
  loupeWasEnabledOnKeyDown: false,
  lastStagePointer: { clientX: 0, clientY: 0, uv: 'U 0.00  V 0.00' },
  _toastItems: [],
  _modelPickerState: { open: false, kind: null, anchor: null, hiIndex: -1, filterActive: false },
  historyJobId: null,
  historySessionPrompt: '',
  historyEvents: [],
  historyVerificationLogs: [],
  historyMeasurementLogs: [],
  historyIdentifiedMeasurements: [],
  historySynthetic: false,
  historyAnalytics: null,
  historyFilter: 'all',
  historyRailOpen: false,
  historyAnalyticsOpen: false,
  historyRailWide: false,
  analyticsView: 'all',
  historyTableCategory: 'all',
  historyTableSearch: '',
  historyLoading: false,
  _historySeq: 0,
};

export function readStoredSessionIds() {
  try {
    const parsed = JSON.parse(localStorage.getItem(SESSION_OPEN_KEY) || '[]');
    return Array.isArray(parsed) ? parsed.filter(id => typeof id === 'string') : [];
  } catch (e) {
    return [];
  }
}

export function writeStoredSessionIds(ids) {
  try { localStorage.setItem(SESSION_OPEN_KEY, JSON.stringify(ids)); } catch (e) { /* storage disabled */ }
}

export function readStoredActiveSession() {
  try { return localStorage.getItem(SESSION_ACTIVE_KEY) || null; } catch (e) { return null; }
}

export function writeStoredActiveSession(id) {
  try {
    if (id) localStorage.setItem(SESSION_ACTIVE_KEY, id);
    else localStorage.removeItem(SESSION_ACTIVE_KEY);
  } catch (e) { /* storage disabled */ }
}

export function sessionStatusLabel(status) {
  return SESSION_STATUS_LABELS[status] || (status ? String(status).replace(/_/g, ' ') : 'Session');
}

export function sessionDisplayStatus(session) {
  return session && session.needs_input ? 'needs_input' : (session ? session.status : '');
}

export function getSession(id) {
  return state.sessions.find(s => s.id === id) || null;
}

export function formatSessionTime(raw) {
  if (!raw) return '';
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

export function formatBytes(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1048576) return `${(value / 1048576).toFixed(1)} MB`;
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${value} B`;
}

export function sessionMetaLine(session) {
  const bits = [sessionStatusLabel(sessionDisplayStatus(session))];
  bits.push(engineLabelFor(session));
  const when = formatSessionTime(session.updated_at);
  if (when) bits.push(when);
  return bits.join(' · ');
}

export function kernelLabel(kernel = state.buildKernel) {
  return kernel === 'solidworks' ? 'SolidWorks' : 'SolidCraft';
}

export function kernelEngineBlockMessage() {
  if (state.buildKernel !== 'solidworks') return '';
  if (state.buildEngine === 'local') {
    return 'Blueprint + SolidWorks is deferred to M4. Choose Codex ACP or API engine.';
  }
  return '';
}

export function engineLabelFor(session) {
  if (!session) return 'Blueprint engine';
  let label = 'Blueprint engine';
  if (session.engine === 'codex') label = session.model || 'Codex ACP';
  else if (session.engine === 'api') label = session.model ? `API · ${session.model}` : 'API engine';
  if (session.backend === 'solidworks') label += ' · SolidWorks';
  return label;
}

export function shortPartName(name) {
  return String(name || '').split('(')[0].trim();
}

export function formatVolume(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return '';
  return `${num.toLocaleString(undefined, { maximumFractionDigits: 1 })} mm³`;
}

export function persistOpenSessions() {
  writeStoredSessionIds(state.openSessionIds);
}
