/* Authentication overlay (Sign In / Sign Up / Admin Setup) and Admin Token Dashboard. */

import { state } from './state.js';

let _authMode = 'login';
let _onAuthed = null;
let _needsSetup = false;
let _adminTab = 'usage';
let _selectedAdminUserId = null;
let _adminUsersCache = [];
let _adminSelectedSessions = [];
let _adminSessionFilter = 'all';
let _adminSelectedJobId = null;

function fmtNum(val) {
  const n = Number(val || 0);
  return Number.isFinite(n) ? n.toLocaleString() : '0';
}

function fmtDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

function el(tag, attrs = {}, text = '') {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null) continue;
    if (k === 'className') node.className = v;
    else if (k === 'textContent') node.textContent = v;
    else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
    else node.setAttribute(k, String(v));
  }
  if (text) node.textContent = text;
  return node;
}

function setAuthError(msg) {
  const box = document.getElementById('authErrorBox');
  if (!box) return;
  box.textContent = msg || '';
  box.hidden = !msg;
}

export function setAuthMode(mode) {
  _authMode = mode;
  setAuthError('');
  const titleEl = document.getElementById('authCardTitle');
  const subEl = document.getElementById('authCardSubtitle');
  const nameWrap = document.getElementById('authDisplayNameWrap');
  const emailWrap = document.getElementById('authEmailWrap');
  const submitBtn = document.getElementById('authSubmitBtn');
  const tabsWrap = document.getElementById('authModeTabs');
  const tabLogin = document.getElementById('authTabLogin');
  const tabReg = document.getElementById('authTabRegister');
  const setupBanner = document.getElementById('authSetupBanner');

  if (mode === 'setup') {
    if (tabsWrap) tabsWrap.hidden = true;
    if (setupBanner) setupBanner.hidden = false;
    if (nameWrap) nameWrap.hidden = false;
    if (emailWrap) emailWrap.hidden = false;
    if (titleEl) titleEl.textContent = 'Create Admin Account';
    if (subEl) subEl.textContent = 'First-time setup for SolidFlow CAD Studio';
    if (submitBtn) submitBtn.textContent = 'Create Admin & Enter';
    return;
  }

  if (tabsWrap) tabsWrap.hidden = false;
  if (setupBanner) setupBanner.hidden = true;
  const isReg = mode === 'register';
  if (tabLogin) tabLogin.classList.toggle('is-active', !isReg);
  if (tabReg) tabReg.classList.toggle('is-active', isReg);
  if (nameWrap) nameWrap.hidden = !isReg;
  if (emailWrap) emailWrap.hidden = !isReg;
  if (titleEl) titleEl.textContent = isReg ? 'Create Account' : 'Sign In';
  if (subEl) subEl.textContent = isReg
    ? 'Register a workspace account to save sessions and models'
    : 'Sign in to access SolidFlow CAD Studio';
  if (submitBtn) submitBtn.textContent = isReg ? 'Sign Up & Enter' : 'Sign In';
}

function renderHeaderUser(user) {
  const wrap = document.getElementById('authUserWrap');
  const badge = document.getElementById('authUserBadge');
  const adminBtn = document.getElementById('btnAdminPanel');
  if (!wrap || !badge) return;
  if (!user) {
    wrap.hidden = true;
    return;
  }
  wrap.hidden = false;
  badge.textContent = `${user.display_name || user.username} (${user.role})`;
  badge.title = `Signed in as ${user.username} · role: ${user.role}`;
  if (adminBtn) adminBtn.hidden = user.role !== 'admin';
}

function showAuthOverlay(show) {
  const overlay = document.getElementById('authOverlay');
  if (!overlay) return;
  overlay.hidden = !show;
  if (show) {
    const input = document.getElementById('authUsername');
    if (input) setTimeout(() => input.focus(), 40);
  }
}

export async function initAuth(onAuthenticated) {
  _onAuthed = onAuthenticated;
  try {
    const res = await fetch('/api/auth/status', { credentials: 'same-origin' });
    const data = await res.json();
    _needsSetup = Boolean(data.needs_setup);
    if (data.authenticated && data.user) {
      state.currentUser = data.user;
      renderHeaderUser(data.user);
      showAuthOverlay(false);
      if (typeof _onAuthed === 'function') _onAuthed(data.user);
      return;
    }
    state.currentUser = null;
    renderHeaderUser(null);
    setAuthMode(_needsSetup ? 'setup' : 'login');
    showAuthOverlay(true);
  } catch (err) {
    setAuthMode('login');
    setAuthError('Could not reach server authentication status.');
    showAuthOverlay(true);
  }
}

export async function submitAuthForm(event) {
  if (event) event.preventDefault();
  setAuthError('');
  const username = (document.getElementById('authUsername')?.value || '').trim();
  const password = document.getElementById('authPassword')?.value || '';
  const displayName = (document.getElementById('authDisplayName')?.value || '').trim();
  const email = (document.getElementById('authEmail')?.value || '').trim();
  const submitBtn = document.getElementById('authSubmitBtn');
  if (!username || !password) {
    setAuthError('Username and password are required.');
    return;
  }
  const endpoint = _authMode === 'setup'
    ? '/api/auth/setup'
    : (_authMode === 'register' ? '/api/auth/register' : '/api/auth/login');
  const body = _authMode === 'login'
    ? { username, password }
    : { username, password, display_name: displayName, email };
  if (submitBtn) submitBtn.disabled = true;
  try {
    const res = await fetch(endpoint, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      setAuthError(data.error || 'Authentication failed.');
      return;
    }
    state.currentUser = data.user;
    _needsSetup = false;
    renderHeaderUser(data.user);
    const pwInput = document.getElementById('authPassword');
    if (pwInput) pwInput.value = '';
    showAuthOverlay(false);
    if (typeof _onAuthed === 'function') _onAuthed(data.user);
  } catch (err) {
    setAuthError('Network error while signing in.');
  } finally {
    if (submitBtn) submitBtn.disabled = false;
  }
}

export async function logoutUser() {
  try {
    await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
  } catch (err) {}
  window.location.reload();
}

// ---------------------------------------------------------------------------
// Admin Token Usage Dashboard
// ---------------------------------------------------------------------------

export function openAdminDashboard() {
  if (!state.currentUser || state.currentUser.role !== 'admin') return;
  const modal = document.getElementById('adminDashboardModal');
  if (!modal) return;
  modal.hidden = false;
  setAdminTab(_adminTab || 'usage');
}

export function closeAdminDashboard() {
  const modal = document.getElementById('adminDashboardModal');
  if (modal) modal.hidden = true;
}

export function setAdminTab(tab) {
  _adminTab = tab;
  for (const t of ['usage', 'users', 'audit']) {
    const btn = document.getElementById(`adminTab_${t}`);
    const pane = document.getElementById(`adminPane_${t}`);
    if (btn) btn.classList.toggle('is-active', t === tab);
    if (pane) pane.hidden = (t !== tab);
  }
  if (tab === 'usage') loadAdminUsageSummary();
  else if (tab === 'users') loadAdminUsers();
  else if (tab === 'audit') loadAdminAudit();
}

function setAdminMessage(msg, isErr = false) {
  const box = document.getElementById('adminStatusMsg');
  if (!box) return;
  box.textContent = msg || '';
  box.hidden = !msg;
  box.classList.toggle('is-error', Boolean(isErr));
}

export async function loadAdminUsageSummary() {
  setAdminMessage('');
  const fromVal = (document.getElementById('adminDateFrom')?.value || '').trim();
  const toVal = (document.getElementById('adminDateTo')?.value || '').trim();
  const qs = new URLSearchParams();
  if (fromVal) qs.set('from', `${fromVal}T00:00:00Z`);
  if (toVal) qs.set('to', `${toVal}T23:59:59Z`);
  try {
    const res = await fetch(`/api/admin/usage/summary?${qs.toString()}`, { credentials: 'same-origin' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Failed to load token summary.', true);
      return;
    }
    _adminUsersCache = data.users || [];
    const totalsEl = document.getElementById('adminGlobalTotals');
    if (totalsEl) {
      const totUsers = _adminUsersCache.length;
      const totDone = _adminUsersCache.reduce((acc, u) => acc + Number(u.completed_sessions || 0), 0);
      const totTok = _adminUsersCache.reduce((acc, u) => acc + Number(u.total_tokens || 0), 0);
      totalsEl.textContent = `${fmtNum(totUsers)} users · ${fmtNum(totDone)} completed · ${fmtNum(totTok)} tokens`;
    }
    if (_adminUsersCache.length && !_adminUsersCache.some((u) => u.id === _selectedAdminUserId)) {
      _selectedAdminUserId = _adminUsersCache[0].id;
    }
    filterAdminUsersList();
    if (_selectedAdminUserId !== null) {
      const sel = _adminUsersCache.find((u) => u.id === _selectedAdminUserId);
      if (sel) loadAdminUserSessions(sel.id, sel.display_name || sel.username);
    } else {
      const emptyEl = document.getElementById('adminEmptyUserState');
      const viewEl = document.getElementById('adminSelectedUserView');
      if (emptyEl) emptyEl.hidden = false;
      if (viewEl) viewEl.hidden = true;
    }
  } catch (err) {
    setAdminMessage('Network error loading admin token summary.', true);
  }
}

export function filterAdminUsersList() {
  const listEl = document.getElementById('adminUserList');
  if (!listEl) return;
  const q = (document.getElementById('adminUserSearch')?.value || '').trim().toLowerCase();
  const filtered = q
    ? _adminUsersCache.filter((u) => (
      `${u.username} ${u.display_name || ''} ${u.email || ''} ${u.role}`.toLowerCase().includes(q)
    ))
    : _adminUsersCache;
  listEl.replaceChildren();
  if (!filtered.length) {
    listEl.appendChild(el('div', { className: 'admin-empty' }, 'No matching users.'));
    return;
  }
  for (const u of filtered) {
    const item = el('button', {
      type: 'button',
      className: `admin-user-item${_selectedAdminUserId === u.id ? ' is-active' : ''}`,
      onclick: () => loadAdminUserSessions(u.id, u.display_name || u.username),
    });
    const top = el('div', { className: 'admin-user-item-top' });
    top.appendChild(el('strong', {}, u.display_name || u.username));
    const badge = el('span', { className: `admin-role-badge role-${u.role}` }, u.role);
    top.appendChild(badge);
    item.appendChild(top);
    const meta = el('div', { className: 'admin-sub' },
      `${u.username}${u.is_active ? '' : ' · disabled'}`);
    item.appendChild(meta);
    const stats = el('div', { className: 'admin-user-item-stats' });
    stats.appendChild(el('span', {}, `${fmtNum(u.completed_sessions)} done / ${fmtNum(u.total_sessions)} sess`));
    stats.appendChild(el('strong', {}, `${fmtNum(u.total_tokens)} tok`));
    item.appendChild(stats);
    listEl.appendChild(item);
  }
}

function renderSelectedUserHeader(userSummary) {
  const head = document.getElementById('adminSelectedUserHead');
  const kComp = document.getElementById('adminUserKpiCompleted');
  const kSess = document.getElementById('adminUserKpiSessions');
  const kRuns = document.getElementById('adminUserKpiRuns');
  const kTok = document.getElementById('adminUserKpiTokens');
  const bd = document.getElementById('adminUserTokenBreakdown');
  if (!head || !userSummary) return;

  const info = el('div', {});
  const nameLine = el('div', { className: 'admin-user-title-row' });
  nameLine.appendChild(el('h3', {}, userSummary.display_name || userSummary.username));
  nameLine.appendChild(el('span', { className: `admin-role-badge role-${userSummary.role}` }, userSummary.role));
  if (!userSummary.is_active) {
    nameLine.appendChild(el('span', { className: 'admin-status-chip st-failed' }, 'Disabled'));
  }
  info.appendChild(nameLine);
  info.appendChild(el('div', { className: 'admin-sub' },
    `${userSummary.username}${userSummary.email ? ' · ' + userSummary.email : ''} · Last login: ${fmtDate(userSummary.last_login_at)} · Last usage: ${fmtDate(userSummary.last_usage_at)}`));

  const actions = el('div', { className: 'admin-actions-cell' });
  const isSelf = state.currentUser && state.currentUser.id === userSummary.id;
  if (!isSelf) {
    actions.appendChild(el('button', {
      type: 'button',
      className: 'btn btn-sm',
      onclick: () => updateAdminUser(userSummary.id, { role: userSummary.role === 'admin' ? 'user' : 'admin' }),
    }, userSummary.role === 'admin' ? 'Set User' : 'Set Admin'));
    actions.appendChild(el('button', {
      type: 'button',
      className: 'btn btn-sm',
      onclick: () => updateAdminUser(userSummary.id, { is_active: !userSummary.is_active }),
    }, userSummary.is_active ? 'Disable' : 'Enable'));
  }
  actions.appendChild(el('button', {
    type: 'button',
    className: 'btn btn-sm',
    onclick: () => {
      const pw = window.prompt(`New password for ${userSummary.username} (min 8 characters):`);
      if (pw) updateAdminUser(userSummary.id, { password: pw });
    },
  }, 'Reset PW'));

  head.replaceChildren(info, actions);
  if (kComp) kComp.textContent = fmtNum(userSummary.completed_sessions);
  if (kSess) kSess.textContent = fmtNum(userSummary.total_sessions);
  if (kRuns) kRuns.textContent = fmtNum(userSummary.run_count);
  if (kTok) kTok.textContent = fmtNum(userSummary.total_tokens);
  if (bd) {
    bd.replaceChildren(
      el('span', { className: 'admin-tok-chip' }, `Input: ${fmtNum(userSummary.input_tokens)}`),
      el('span', { className: 'admin-tok-chip' }, `Cached: ${fmtNum(userSummary.cached_tokens)}`),
      el('span', { className: 'admin-tok-chip' }, `Output: ${fmtNum(userSummary.output_tokens)}`),
      el('span', { className: 'admin-tok-chip' }, `Reasoning: ${fmtNum(userSummary.reasoning_tokens)}`),
      el('span', { className: 'admin-tok-chip' }, `Review: ${fmtNum(userSummary.review_sessions)}`),
      el('span', { className: 'admin-tok-chip' }, `Failed: ${fmtNum(userSummary.failed_sessions)}`),
      el('span', { className: 'admin-tok-chip' }, `Deleted: ${fmtNum(userSummary.deleted_sessions)}`),
    );
  }
}

export function setAdminSessionFilter(filterName) {
  _adminSessionFilter = filterName;
  document.querySelectorAll('#adminSessionFilterPills .admin-pill').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.filter === filterName);
  });
  renderAdminSelectedUserSessions();
}

export function renderAdminSelectedUserSessions() {
  const tbody = document.getElementById('adminUserSessionsBody');
  if (!tbody) return;
  const q = (document.getElementById('adminSessionSearch')?.value || '').trim().toLowerCase();
  const rows = _adminSelectedSessions.filter((s) => {
    if (_adminSessionFilter === 'deleted' && !s.is_deleted) return false;
    if (_adminSessionFilter !== 'all' && _adminSessionFilter !== 'deleted') {
      if (s.is_deleted) return false;
      if (_adminSessionFilter === 'failed' && !['failed', 'timed_out'].includes(s.status)) return false;
      else if (_adminSessionFilter !== 'failed' && s.status !== _adminSessionFilter) return false;
    }
    if (q && !`${s.session_name || ''} ${s.job_id || ''} ${s.last_model || ''}`.toLowerCase().includes(q)) return false;
    return true;
  });
  tbody.replaceChildren();
  for (const s of rows) {
    const tr = el('tr', { className: _adminSelectedJobId === s.job_id ? 'is-selected' : '' });
    const nameTd = el('td');
    nameTd.appendChild(el('strong', {}, s.session_name || s.job_id));
    const subBits = [s.job_id];
    if (s.is_deleted) subBits.push('deleted');
    nameTd.appendChild(el('div', { className: 'admin-sub' }, subBits.join(' · ')));
    tr.appendChild(nameTd);
    tr.appendChild(el('td', {}, `${s.engine || '—'} / ${s.kernel || 'solidcraft'}`));
    tr.appendChild(el('td', {}, s.last_model || '—'));
    const stTd = el('td');
    const stLabel = s.is_deleted ? 'deleted' : (s.status || '—');
    stTd.appendChild(el('span', { className: `admin-status-chip st-${stLabel}` }, stLabel.replace('_', ' ')));
    tr.appendChild(stTd);
    tr.appendChild(el('td', { className: 'num' }, fmtNum(s.run_count)));
    tr.appendChild(el('td', { className: 'num admin-tok-total' }, fmtNum(s.total_tokens)));
    tr.appendChild(el('td', {}, fmtDate(s.updated_at)));
    const actTd = el('td');
    actTd.appendChild(el('button', {
      type: 'button',
      className: 'btn btn-sm',
      onclick: () => loadAdminSessionDetail(s.job_id),
    }, 'Details'));
    tr.appendChild(actTd);
    tbody.appendChild(tr);
  }
  if (!rows.length) {
    const tr = el('tr');
    tr.appendChild(el('td', { colspan: '8', className: 'admin-empty' }, 'No sessions match this filter.'));
    tbody.appendChild(tr);
  }
}

export async function loadAdminUserSessions(userId, label) {
  _selectedAdminUserId = userId;
  _adminSelectedJobId = null;
  filterAdminUsersList();
  const emptyEl = document.getElementById('adminEmptyUserState');
  const viewEl = document.getElementById('adminSelectedUserView');
  const inspector = document.getElementById('adminSessionInspector');
  if (emptyEl) emptyEl.hidden = true;
  if (viewEl) viewEl.hidden = false;
  if (inspector) inspector.hidden = true;

  const userSummary = _adminUsersCache.find((u) => u.id === userId) || { id: userId, username: label, display_name: label, role: 'user', is_active: true };
  renderSelectedUserHeader(userSummary);

  try {
    const res = await fetch(`/api/admin/usage/users/${userId}/sessions?include_deleted=1`, { credentials: 'same-origin' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Failed to load user sessions.', true);
      return;
    }
    _adminSelectedSessions = data.sessions || [];
    renderAdminSelectedUserSessions();
  } catch (err) {
    setAdminMessage('Network error loading working sessions.', true);
  }
}

export async function loadAdminSessionDetail(jobId) {
  _adminSelectedJobId = jobId;
  renderAdminSelectedUserSessions();
  const inspector = document.getElementById('adminSessionInspector');
  if (!inspector) return;
  inspector.hidden = false;
  inspector.replaceChildren(el('div', { className: 'admin-sub' }, 'Loading session details...'));
  try {
    const res = await fetch(`/api/admin/usage/sessions/${encodeURIComponent(jobId)}/detail`, { credentials: 'same-origin' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      inspector.replaceChildren(el('div', { className: 'auth-error' }, data.error || 'Could not load session details.'));
      return;
    }
    const ws = data.session || {};
    const disk = data.disk_details;
    const runs = data.runs || [];

    inspector.replaceChildren();
    const head = el('div', { className: 'admin-inspector-head' });
    const titleBox = el('div');
    titleBox.appendChild(el('h4', {}, ws.session_name || jobId));
    titleBox.appendChild(el('div', { className: 'admin-sub' },
      `${jobId} · Created ${fmtDate(ws.created_at)} · Updated ${fmtDate(ws.updated_at)}${ws.is_deleted ? ' · Soft-deleted (history retained)' : ''}`));
    head.appendChild(titleBox);
    head.appendChild(el('button', {
      type: 'button',
      className: 'btn btn-sm',
      onclick: () => { inspector.hidden = true; _adminSelectedJobId = null; renderAdminSelectedUserSessions(); },
    }, 'Close'));
    inspector.appendChild(head);

    if (disk) {
      const metaRow = el('div', { className: 'admin-token-breakdown' });
      metaRow.appendChild(el('span', { className: 'admin-tok-chip' }, `Part: ${disk.part_name || '—'}`));
      metaRow.appendChild(el('span', { className: 'admin-tok-chip' }, `Volume: ${disk.volume_mm3 != null ? Number(disk.volume_mm3).toLocaleString() + ' mm³' : '—'}`));
      metaRow.appendChild(el('span', { className: 'admin-tok-chip' }, `Bodies: ${disk.body_count ?? '—'}`));
      metaRow.appendChild(el('span', { className: 'admin-tok-chip' }, `Features: ${disk.features ?? '—'}`));
      metaRow.appendChild(el('span', { className: 'admin-tok-chip' }, `Drawings: ${(disk.drawings || []).join(', ') || 'none'}`));
      inspector.appendChild(metaRow);

      if (disk.prompt) {
        inspector.appendChild(el('div', { className: 'admin-detail-label' }, 'User Prompt / Spec'));
        inspector.appendChild(el('pre', { className: 'admin-prompt-box' }, disk.prompt));
      }
      if (disk.failure_reason || disk.review_summary) {
        inspector.appendChild(el('div', { className: 'admin-detail-label' }, 'Review / Failure Summary'));
        inspector.appendChild(el('pre', { className: 'admin-prompt-box' }, disk.failure_reason || disk.review_summary));
      }
      const linksRow = el('div', { className: 'admin-actions-cell', style: 'margin-bottom:10px;' });
      for (const out of (disk.outputs || [])) {
        linksRow.appendChild(el('a', { href: out.url, target: '_blank', rel: 'noopener', className: 'btn btn-sm' }, `Download ${out.name}`));
      }
      if (disk.analytics_pdf_url) {
        linksRow.appendChild(el('a', { href: disk.analytics_pdf_url, target: '_blank', rel: 'noopener', className: 'btn btn-sm' }, 'Analytics PDF'));
      }
      if (linksRow.childNodes.length) inspector.appendChild(linksRow);
    } else {
      inspector.appendChild(el('div', { className: 'admin-sub', style: 'margin-bottom:10px;' },
        'CAD files for this session were deleted from disk; SQLite token usage history is preserved below.'));
    }

    inspector.appendChild(el('div', { className: 'admin-detail-label' }, `Metered Runs (${runs.length})`));
    const runWrap = el('div', { className: 'admin-table-wrap' });
    const runTable = el('table', { className: 'admin-table' });
    const rHead = el('thead');
    const rHr = el('tr');
    for (const col of ['Time', 'Type', 'Engine', 'Model', 'Status', 'Duration', 'Input', 'Cached', 'Output', 'Reasoning', 'Total']) {
      rHr.appendChild(el('th', { className: ['Duration', 'Input', 'Cached', 'Output', 'Reasoning', 'Total'].includes(col) ? 'num' : '' }, col));
    }
    rHead.appendChild(rHr);
    runTable.appendChild(rHead);
    const rBody = el('tbody');
    for (const r of runs) {
      const tr = el('tr');
      tr.appendChild(el('td', {}, fmtDate(r.created_at)));
      tr.appendChild(el('td', {}, r.event_type || 'build'));
      tr.appendChild(el('td', {}, `${r.engine || '—'}/${r.kernel || '—'}`));
      tr.appendChild(el('td', {}, r.model || '—'));
      tr.appendChild(el('td', {}, r.status || '—'));
      tr.appendChild(el('td', { className: 'num' }, r.duration_s != null ? `${Number(r.duration_s).toFixed(1)}s` : '—'));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(r.input_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(r.cached_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(r.output_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(r.reasoning_tokens)));
      tr.appendChild(el('td', { className: 'num admin-tok-total' }, fmtNum(r.total_tokens)));
      rBody.appendChild(tr);
    }
    if (!runs.length) {
      const tr = el('tr');
      tr.appendChild(el('td', { colspan: '11', className: 'admin-empty' }, 'No metered runs recorded yet.'));
      rBody.appendChild(tr);
    }
    runTable.appendChild(rBody);
    runWrap.appendChild(runTable);
    inspector.appendChild(runWrap);

    if (disk && Array.isArray(disk.interactions) && disk.interactions.length) {
      inspector.appendChild(el('div', { className: 'admin-detail-label', style: 'margin-top:12px;' }, `Recent Activity Timeline (${disk.interactions.length})`));
      const tlWrap = el('div', { className: 'admin-timeline-box' });
      for (const ev of disk.interactions.slice().reverse().slice(0, 20)) {
        const line = el('div', { className: 'admin-timeline-item' });
        line.appendChild(el('span', { className: 'admin-sub' }, fmtDate(ev.ts)));
        line.appendChild(el('strong', {}, ev.title || ev.kind || 'event'));
        if (ev.summary) line.appendChild(el('span', { className: 'admin-sub' }, String(ev.summary).slice(0, 140)));
        tlWrap.appendChild(line);
      }
      inspector.appendChild(tlWrap);
    }
  } catch (err) {
    inspector.replaceChildren(el('div', { className: 'auth-error' }, 'Network error loading session details.'));
  }
}

export async function loadAdminUsers() {
  setAdminMessage('');
  const tbody = document.getElementById('adminUsersBody');
  if (!tbody) return;
  tbody.replaceChildren();
  try {
    const res = await fetch('/api/admin/users', { credentials: 'same-origin' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Failed to load users.', true);
      return;
    }
    for (const u of (data.users || [])) {
      const tr = el('tr');
      tr.appendChild(el('td', {}, u.username));
      tr.appendChild(el('td', {}, u.display_name || u.username));
      tr.appendChild(el('td', {}, u.email || '—'));
      tr.appendChild(el('td', {}, u.role));
      tr.appendChild(el('td', {}, u.is_active ? 'Active' : 'Disabled'));
      tr.appendChild(el('td', {}, fmtDate(u.last_login_at)));
      const actions = el('td', { className: 'admin-actions-cell' });
      const isSelf = state.currentUser && state.currentUser.id === u.id;
      if (!isSelf) {
        actions.appendChild(el('button', {
          type: 'button',
          className: 'btn btn-sm',
          onclick: () => updateAdminUser(u.id, { role: u.role === 'admin' ? 'user' : 'admin' }),
        }, u.role === 'admin' ? 'Set User' : 'Set Admin'));
        actions.appendChild(el('button', {
          type: 'button',
          className: 'btn btn-sm',
          onclick: () => updateAdminUser(u.id, { is_active: !u.is_active }),
        }, u.is_active ? 'Disable' : 'Enable'));
      }
      actions.appendChild(el('button', {
        type: 'button',
        className: 'btn btn-sm',
        onclick: () => {
          const pw = window.prompt(`New password for ${u.username} (min 8 characters):`);
          if (pw) updateAdminUser(u.id, { password: pw });
        },
      }, 'Reset PW'));
      tr.appendChild(actions);
      tbody.appendChild(tr);
    }
  } catch (err) {
    setAdminMessage('Network error loading users.', true);
  }
}

export async function createAdminUser(event) {
  if (event) event.preventDefault();
  setAdminMessage('');
  const username = (document.getElementById('adminNewUsername')?.value || '').trim();
  const displayName = (document.getElementById('adminNewDisplayName')?.value || '').trim();
  const email = (document.getElementById('adminNewEmail')?.value || '').trim();
  const password = document.getElementById('adminNewPassword')?.value || '';
  const role = document.getElementById('adminNewRole')?.value || 'user';
  try {
    const res = await fetch('/api/admin/users', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, display_name: displayName, email, password, role }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Could not create user.', true);
      return;
    }
    const form = document.getElementById('adminCreateUserForm');
    if (form) form.reset();
    setAdminMessage(`Created ${data.user.role} account "${data.user.username}".`, false);
    loadAdminUsers();
    loadAdminUsageSummary();
  } catch (err) {
    setAdminMessage('Network error creating user.', true);
  }
}

async function updateAdminUser(userId, patch) {
  setAdminMessage('');
  try {
    const res = await fetch(`/api/admin/users/${userId}/update`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Failed to update user.', true);
      return;
    }
    setAdminMessage(`Updated account "${data.user.username}".`, false);
    loadAdminUsers();
    loadAdminUsageSummary();
  } catch (err) {
    setAdminMessage('Network error updating user.', true);
  }
}

export async function loadAdminAudit() {
  setAdminMessage('');
  const tbody = document.getElementById('adminAuditBody');
  if (!tbody) return;
  tbody.replaceChildren();
  try {
    const res = await fetch('/api/admin/audit', { credentials: 'same-origin' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Failed to load audit log.', true);
      return;
    }
    for (const row of (data.logs || [])) {
      const tr = el('tr');
      tr.appendChild(el('td', {}, fmtDate(row.created_at)));
      tr.appendChild(el('td', {}, row.actor_username || 'system'));
      tr.appendChild(el('td', {}, row.action || '—'));
      tr.appendChild(el('td', {}, `${row.target_type || ''}:${row.target_id || ''}`));
      tr.appendChild(el('td', { className: 'admin-sub' }, row.detail_json || '{}'));
      tbody.appendChild(tr);
    }
  } catch (err) {
    setAdminMessage('Network error loading audit logs.', true);
  }
}
