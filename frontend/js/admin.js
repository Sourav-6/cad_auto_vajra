/* Dedicated Admin Console entrypoint: shell, routing, theme, auto-refresh, and Overview */

import {
  closeSessionDrawer,
  initAdminViews,
  loadAuditAndSystem,
  loadLiveMonitor,
  loadSessionsView,
  loadTokenAnalytics,
  loadUsersDirectory,
  loadWorkRecordsView,
} from './admin_views.js?v=20261230a';

const VIEW_META = {
  overview: ['Overview', 'Real-time user activity, builds, and token consumption'],
  live: ['Live Monitor', 'Running CAD builds and active browser login sessions'],
  users: ['Users & Activity', 'Select any user to inspect completed tasks, tokens, and sessions'],
  sessions: ['All Sessions', 'Cross-user working sessions, review queue, and exports'],
  'work-records': ['Work Records', 'Permanent admin-only archive of every user build, review, clarification, and approval'],
  tokens: ['Token Analytics', 'Global token breakdowns, run ledger, and CSV export'],
  audit: ['Audit & System', 'Security audit trail and read-only server diagnostics'],
};

export const adminState = {
  currentUser: null,
  activeView: 'overview',
  rangeDays: '7',
  dateFrom: '',
  dateTo: '',
  autoRefreshTimer: null,
  autoRefreshOn: false,
};

export function fmtNum(val) {
  const n = Number(val || 0);
  return Number.isFinite(n) ? n.toLocaleString() : '0';
}

export function fmtDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

export function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function el(tag, attrs = {}, text = '') {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null) continue;
    if (k === 'className') node.className = v;
    else if (k === 'textContent') node.textContent = v;
    else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
    else node.setAttribute(k, String(v));
  }
  if (text !== undefined && text !== null && text !== '') node.textContent = String(text);
  return node;
}

export function showBanner(msg, isError = false) {
  const box = document.getElementById('admBanner');
  if (!box) return;
  box.textContent = msg || '';
  box.hidden = !msg;
  box.classList.toggle('is-error', Boolean(isError));
}

export function rangeQueryString(extra = {}) {
  const qs = new URLSearchParams();
  if (adminState.rangeDays === 'custom') {
    if (adminState.dateFrom) qs.set('from', adminState.dateFrom);
    if (adminState.dateTo) qs.set('to', adminState.dateTo);
  } else if (adminState.rangeDays && adminState.rangeDays !== 'all') {
    qs.set('days', adminState.rangeDays);
  }
  for (const [k, v] of Object.entries(extra)) {
    if (v !== undefined && v !== null && String(v) !== '') qs.set(k, String(v));
  }
  return qs.toString();
}

export async function apiFetch(path, options = {}) {
  const res = await fetch(path, { credentials: 'same-origin', ...options });
  if (res.status === 401) {
    window.location.assign('/?next=/admin');
    throw new Error('Authentication required');
  }
  if (res.status === 403) {
    window.location.assign('/');
    throw new Error('Admin privileges required');
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

export function statusChipClass(status, isDeleted = false) {
  if (isDeleted) return 'adm-chip is-err';
  const s = String(status || '').toLowerCase();
  if (s === 'completed') return 'adm-chip is-ok';
  if (s === 'running' || s === 'live') return 'adm-chip is-live';
  if (s === 'review_required' || s === 'needs_input' || s === 'stopped') return 'adm-chip is-warn';
  if (s === 'failed' || s === 'timed_out' || s === 'deleted') return 'adm-chip is-err';
  return 'adm-chip';
}

export function renderBars(container, rows, labelKey, valueKey = 'total_tokens', subFormatter = null) {
  if (!container) return;
  container.replaceChildren();
  if (!rows || !rows.length) {
    container.appendChild(el('div', { className: 'adm-empty-state' }, 'No token data in this period yet.'));
    return;
  }
  const maxVal = Math.max(1, ...rows.map((r) => Number(r[valueKey] || 0)));
  for (const r of rows) {
    const val = Number(r[valueKey] || 0);
    const pct = Math.max(2, Math.round((val / maxVal) * 100));
    const row = el('div', { className: 'adm-bar-row' });
    const labelText = typeof labelKey === 'function' ? labelKey(r) : (r[labelKey] || 'unspecified');
    const lbl = el('span', { className: 'adm-bar-label', title: labelText }, labelText);
    const track = el('div', { className: 'adm-bar-track' });
    const fill = el('div', { className: 'adm-bar-fill' });
    fill.style.width = `${pct}%`;
    track.appendChild(fill);
    const rightText = subFormatter ? subFormatter(r) : fmtNum(val);
    row.append(lbl, track, el('span', { className: 'adm-bar-val' }, rightText));
    container.appendChild(row);
  }
}

function renderDailyChart(container, dailyRows) {
  if (!container) return;
  container.replaceChildren();
  if (!dailyRows || !dailyRows.length) {
    container.appendChild(el('div', { className: 'adm-empty-state' }, 'No metered runs recorded in this period.'));
    return;
  }
  const W = 640;
  const H = 170;
  const padL = 8;
  const padR = 8;
  const padT = 16;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const maxTok = Math.max(1, ...dailyRows.map((d) => Number(d.total_tokens || 0)));
  const svgNS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(svgNS, 'svg');
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.setAttribute('class', 'adm-daily-svg');

  const step = plotW / dailyRows.length;
  const barW = Math.max(4, Math.min(34, step * 0.68));
  const labelStride = Math.max(1, Math.ceil(dailyRows.length / 8));

  dailyRows.forEach((d, idx) => {
    const val = Number(d.total_tokens || 0);
    const h = Math.max(2, (val / maxTok) * plotH);
    const x = padL + idx * step + (step - barW) / 2;
    const y = padT + (plotH - h);
    const rect = document.createElementNS(svgNS, 'rect');
    rect.setAttribute('x', x.toFixed(1));
    rect.setAttribute('y', y.toFixed(1));
    rect.setAttribute('width', barW.toFixed(1));
    rect.setAttribute('height', h.toFixed(1));
    rect.setAttribute('rx', '3');
    rect.setAttribute('fill', 'var(--accent)');
    const title = document.createElementNS(svgNS, 'title');
    title.textContent = `${d.day}: ${fmtNum(val)} tokens (${fmtNum(d.run_count)} runs)`;
    rect.appendChild(title);
    svg.appendChild(rect);

    if (idx % labelStride === 0 || idx === dailyRows.length - 1) {
      const txt = document.createElementNS(svgNS, 'text');
      txt.setAttribute('x', (x + barW / 2).toFixed(1));
      txt.setAttribute('y', String(H - 6));
      txt.setAttribute('text-anchor', 'middle');
      txt.setAttribute('font-size', '10');
      txt.setAttribute('fill', 'var(--ink-muted)');
      txt.textContent = String(d.day || '').slice(5);
      svg.appendChild(txt);
    }
  });
  container.appendChild(svg);
}

function renderHealthStrip(backends) {
  const box = document.getElementById('ovHealthStrip');
  if (!box || !backends) return;
  const defs = [
    ['SolidCraft', backends.solidcraft?.status || 'UNKNOWN', Boolean(backends.solidcraft?.connected || backends.solidcraft?.cli_found)],
    ['SolidWorks', backends.solidworks?.status || 'UNAVAILABLE', Boolean(backends.solidworks?.available)],
    ['Codex ACP', backends.codex_acp?.status || 'UNAVAILABLE', Boolean(backends.codex_acp?.available)],
    ['API Agent', backends.api_agent?.status || 'UNAVAILABLE', Boolean(backends.api_agent?.available)],
  ];
  box.replaceChildren();
  for (const [name, status, ok] of defs) {
    const item = el('div', { className: 'adm-health-item' });
    item.appendChild(el('strong', {}, name));
    const line = el('span');
    line.appendChild(el('i', { className: `adm-dot ${ok ? 'is-ok' : 'is-warn'}` }));
    line.appendChild(el('b', {}, status));
    item.appendChild(line);
    box.appendChild(item);
  }
}

export function updateSidebarBadges(liveCount, reviewCount) {
  const liveBadge = document.getElementById('admLiveBadge');
  if (liveBadge) {
    liveBadge.textContent = String(liveCount || 0);
    liveBadge.hidden = !liveCount;
  }
  const revBadge = document.getElementById('admReviewBadge');
  if (revBadge) {
    revBadge.textContent = String(reviewCount || 0);
    revBadge.hidden = !reviewCount;
  }
}

export async function loadOverview() {
  try {
    const [ov, act] = await Promise.all([
      apiFetch(`/api/admin/overview?${rangeQueryString()}`),
      apiFetch('/api/admin/activity?limit=40'),
    ]);
    const t = ov.totals || {};
    const setText = (id, val) => { const n = document.getElementById(id); if (n) n.textContent = val; };
    setText('ovKpiActiveUsers', fmtNum(t.active_users_window));
    setText('ovKpiUsersSub', `${fmtNum(t.total_users)} total · ${fmtNum(t.active_accounts)} enabled`);
    setText('ovKpiLiveBuilds', fmtNum(t.live_builds));
    setText('ovKpiLoginsSub', `${fmtNum(t.active_logins)} active logins`);
    setText('ovKpiReview', fmtNum(t.review_sessions));
    setText('ovKpiCompleted', fmtNum(t.completed_sessions));
    setText('ovKpiTotalSessionsSub', `${fmtNum(t.total_sessions)} total (${fmtNum(t.deleted_sessions)} deleted)`);
    setText('ovKpiFailed', fmtNum(t.failed_sessions));
    setText('ovKpiStoppedSub', `${fmtNum(t.stopped_sessions)} stopped`);
    setText('ovKpiTokens', fmtNum(t.total_tokens));
    setText('ovKpiRunsSub', `${fmtNum(t.run_count)} metered runs`);
    setText('ovHealthUpdated', `Updated ${new Date().toLocaleTimeString()}`);
    updateSidebarBadges(t.live_builds, t.review_sessions);

    const split = document.getElementById('ovTokenSplit');
    if (split) {
      split.replaceChildren(
        el('span', { className: 'adm-chip' }, `Input: ${fmtNum(t.input_tokens)}`),
        el('span', { className: 'adm-chip' }, `Cached: ${fmtNum(t.cached_tokens)}`),
        el('span', { className: 'adm-chip' }, `Output: ${fmtNum(t.output_tokens)}`),
        el('span', { className: 'adm-chip' }, `Reasoning: ${fmtNum(t.reasoning_tokens)}`),
      );
    }

    renderHealthStrip(ov.backends);
    renderDailyChart(document.getElementById('ovDailyChart'), ov.daily_tokens);
    renderBars(document.getElementById('ovModelBars'), ov.by_model, 'model', 'total_tokens', (r) => `${fmtNum(r.total_tokens)} (${fmtNum(r.run_count)})`);
    renderBars(document.getElementById('ovTopUsers'), ov.top_users, (r) => r.display_name || r.username, 'total_tokens', (r) => `${fmtNum(r.total_tokens)} tok`);

    const feed = document.getElementById('ovActivityFeed');
    const items = act.items || [];
    setText('ovFeedCount', `${fmtNum(items.length)} events`);
    if (feed) {
      feed.replaceChildren();
      if (!items.length) {
        feed.appendChild(el('div', { className: 'adm-empty-state' }, 'No recent activity recorded yet.'));
      } else {
        for (const item of items) {
          const row = el('div', { className: 'adm-feed-item' });
          const dotClass = item.status === 'ok' ? 'is-ok' : (item.status === 'warning' || item.status === 'error' ? 'is-warn' : (item.status === 'live' ? 'is-ok' : ''));
          row.appendChild(el('i', { className: `adm-dot ${dotClass}`, style: 'margin-top:4px;' }));
          const body = el('div', { className: 'adm-feed-body' });
          body.appendChild(el('strong', {}, item.summary || item.action));
          body.appendChild(el('span', {}, `${fmtDate(item.created_at)} · ${item.kind || 'event'}`));
          row.appendChild(body);
          feed.appendChild(row);
        }
      }
    }
  } catch (err) {
    showBanner(err.message || 'Failed to load overview.', true);
  }
}

export async function refreshActiveView() {
  showBanner('');
  const v = adminState.activeView;
  if (v === 'overview') return loadOverview();
  if (v === 'live') return loadLiveMonitor();
  if (v === 'users') return loadUsersDirectory();
  if (v === 'sessions') return loadSessionsView();
  if (v === 'work-records') return loadWorkRecordsView();
  if (v === 'tokens') return loadTokenAnalytics();
  if (v === 'audit') return loadAuditAndSystem();
}

export function switchView(viewName) {
  if (!VIEW_META[viewName]) viewName = 'overview';
  adminState.activeView = viewName;
  window.location.hash = viewName;
  const [title, sub] = VIEW_META[viewName];
  const tEl = document.getElementById('admPageTitle');
  const sEl = document.getElementById('admPageSubtitle');
  if (tEl) tEl.textContent = title;
  if (sEl) sEl.textContent = sub;
  document.querySelectorAll('#admNav .adm-nav-item').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.view === viewName);
  });
  document.querySelectorAll('.adm-view').forEach((sec) => {
    sec.hidden = sec.id !== `view-${viewName}`;
  });
  refreshActiveView();
}

function applyTheme(theme) {
  const next = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  try { localStorage.setItem('solidflow_theme', next); } catch (e) {}
  const btn = document.getElementById('admThemeBtn');
  if (btn) btn.textContent = next === 'dark' ? 'Light' : 'Dark';
}

function toggleAutoRefresh() {
  adminState.autoRefreshOn = !adminState.autoRefreshOn;
  const btn = document.getElementById('admAutoRefreshBtn');
  const lbl = document.getElementById('admAutoLabel');
  if (btn) btn.setAttribute('aria-pressed', String(adminState.autoRefreshOn));
  if (lbl) lbl.textContent = adminState.autoRefreshOn ? 'Auto: 10s' : 'Auto: Off';
  if (adminState.autoRefreshTimer) {
    clearInterval(adminState.autoRefreshTimer);
    adminState.autoRefreshTimer = null;
  }
  if (adminState.autoRefreshOn) {
    adminState.autoRefreshTimer = setInterval(() => {
      if (document.visibilityState === 'visible') refreshActiveView();
    }, 10000);
  }
}

window.addEventListener('DOMContentLoaded', async () => {
  applyTheme(document.documentElement.getAttribute('data-theme') || 'light');

  document.querySelectorAll('#admNav .adm-nav-item').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  });
  document.querySelectorAll('[data-goto]').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.goto));
  });
  document.querySelectorAll('#admRangePills .adm-pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      adminState.rangeDays = btn.dataset.days || '7';
      document.querySelectorAll('#admRangePills .adm-pill').forEach((b) => b.classList.toggle('is-active', b === btn));
      const customBox = document.getElementById('admCustomRange');
      if (customBox) customBox.hidden = adminState.rangeDays !== 'custom';
      refreshActiveView();
    });
  });
  document.getElementById('admDateFrom')?.addEventListener('change', (e) => { adminState.dateFrom = e.target.value; refreshActiveView(); });
  document.getElementById('admDateTo')?.addEventListener('change', (e) => { adminState.dateTo = e.target.value; refreshActiveView(); });
  document.getElementById('admRefreshBtn')?.addEventListener('click', () => refreshActiveView());
  document.getElementById('admAutoRefreshBtn')?.addEventListener('click', toggleAutoRefresh);
  document.getElementById('admThemeBtn')?.addEventListener('click', () => {
    const cur = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
    applyTheme(cur === 'dark' ? 'light' : 'dark');
  });
  document.getElementById('admLogoutBtn')?.addEventListener('click', async () => {
    try { await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' }); } catch (e) {}
    window.location.assign('/');
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeSessionDrawer();
  });

  initAdminViews();

  try {
    const st = await apiFetch('/api/auth/status');
    if (!st.authenticated || !st.user) {
      window.location.assign('/?next=/admin');
      return;
    }
    if (st.user.role !== 'admin') {
      window.location.assign('/');
      return;
    }
    adminState.currentUser = st.user;
    const name = st.user.display_name || st.user.username;
    const nameEl = document.getElementById('admAdminName');
    const subEl = document.getElementById('admAdminSub');
    const avEl = document.getElementById('admAvatarInitials');
    if (nameEl) nameEl.textContent = name;
    if (subEl) subEl.textContent = `${st.user.username} · admin`;
    if (avEl) avEl.textContent = String(name || 'A').trim().charAt(0).toUpperCase();
  } catch (err) {
    return;
  }

  const hashView = window.location.hash.replace('#', '');
  switchView(VIEW_META[hashView] ? hashView : 'overview');
});
