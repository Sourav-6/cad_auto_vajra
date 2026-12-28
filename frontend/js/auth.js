/* Authentication overlay (Sign In / Sign Up / Admin Setup) and Admin Token Dashboard. */

import { state } from './state.js';

let _authMode = 'login';
let _onAuthed = null;
let _needsSetup = false;
let _adminTab = 'usage';
let _selectedAdminUserId = null;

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
  const body = document.getElementById('adminUsageBody');
  const kpiUsers = document.getElementById('adminKpiUsers');
  const kpiSessions = document.getElementById('adminKpiSessions');
  const kpiTokens = document.getElementById('adminKpiTokens');
  if (!body) return;
  body.replaceChildren(el('tr', {}, ''));
  try {
    const res = await fetch(`/api/admin/usage/summary?${qs.toString()}`, { credentials: 'same-origin' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Failed to load token summary.', true);
      return;
    }
    const users = data.users || [];
    let totSessions = 0;
    let totTokens = 0;
    body.replaceChildren();
    for (const u of users) {
      totSessions += Number(u.total_sessions || 0);
      totTokens += Number(u.total_tokens || 0);
      const tr = el('tr', { className: _selectedAdminUserId === u.id ? 'is-selected' : '' });
      const userCell = el('td');
      userCell.appendChild(el('strong', {}, u.display_name || u.username));
      userCell.appendChild(el('div', { className: 'admin-sub' }, u.username + (u.is_active ? '' : ' · disabled')));
      tr.appendChild(userCell);
      tr.appendChild(el('td', {}, u.role));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(u.total_sessions)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(u.run_count)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(u.input_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(u.cached_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(u.output_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(u.reasoning_tokens)));
      tr.appendChild(el('td', { className: 'num admin-tok-total' }, fmtNum(u.total_tokens)));
      tr.appendChild(el('td', {}, fmtDate(u.last_usage_at || u.last_login_at)));
      const actionTd = el('td');
      actionTd.appendChild(el('button', {
        type: 'button',
        className: 'btn btn-sm',
        onclick: () => loadAdminUserSessions(u.id, u.display_name || u.username),
      }, 'Sessions'));
      tr.appendChild(actionTd);
      body.appendChild(tr);
    }
    if (!users.length) {
      const tr = el('tr');
      tr.appendChild(el('td', { colspan: '11', className: 'admin-empty' }, 'No users registered yet.'));
      body.appendChild(tr);
    }
    if (kpiUsers) kpiUsers.textContent = fmtNum(users.length);
    if (kpiSessions) kpiSessions.textContent = fmtNum(totSessions);
    if (kpiTokens) kpiTokens.textContent = fmtNum(totTokens);
  } catch (err) {
    setAdminMessage('Network error loading admin token summary.', true);
  }
}

export async function loadAdminUserSessions(userId, label) {
  _selectedAdminUserId = userId;
  const wrap = document.getElementById('adminUserSessionsWrap');
  const title = document.getElementById('adminUserSessionsTitle');
  const tbody = document.getElementById('adminUserSessionsBody');
  if (!wrap || !tbody) return;
  wrap.hidden = false;
  if (title) title.textContent = `Working Sessions — ${label || `User #${userId}`}`;
  tbody.replaceChildren();
  try {
    const res = await fetch(`/api/admin/usage/users/${userId}/sessions?include_deleted=1`, { credentials: 'same-origin' });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setAdminMessage(data.error || 'Failed to load user sessions.', true);
      return;
    }
    const sessions = data.sessions || [];
    for (const s of sessions) {
      const tr = el('tr');
      const nameTd = el('td');
      nameTd.appendChild(el('strong', {}, s.session_name || s.job_id));
      const subBits = [s.job_id];
      if (s.is_deleted) subBits.push('deleted');
      nameTd.appendChild(el('div', { className: 'admin-sub' }, subBits.join(' · ')));
      tr.appendChild(nameTd);
      tr.appendChild(el('td', {}, `${s.engine || '—'} / ${s.kernel || 'solidcraft'}`));
      tr.appendChild(el('td', {}, s.last_model || '—'));
      tr.appendChild(el('td', {}, s.status || '—'));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(s.run_count)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(s.input_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(s.cached_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(s.output_tokens)));
      tr.appendChild(el('td', { className: 'num' }, fmtNum(s.reasoning_tokens)));
      tr.appendChild(el('td', { className: 'num admin-tok-total' }, fmtNum(s.total_tokens)));
      tr.appendChild(el('td', {}, fmtDate(s.updated_at)));
      tbody.appendChild(tr);
    }
    if (!sessions.length) {
      const tr = el('tr');
      tr.appendChild(el('td', { colspan: '11', className: 'admin-empty' }, 'No working sessions recorded for this user yet.'));
      tbody.appendChild(tr);
    }
  } catch (err) {
    setAdminMessage('Network error loading working sessions.', true);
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
