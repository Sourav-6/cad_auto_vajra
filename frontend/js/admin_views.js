/* Dedicated Admin Console secondary views, tables, drawers, and user management */

import {
  adminState,
  apiFetch,
  el,
  fmtBytes,
  fmtDate,
  fmtNum,
  rangeQueryString,
  refreshActiveView,
  renderBars,
  showBanner,
  statusChipClass,
  updateSidebarBadges,
} from './admin.js?v=20261230a';

const _vs = {
  users: [],
  selectedUserId: null,
  selectedUserSessions: [],
  userSessionFilter: 'all',
  allSessionsStatus: 'all',
  allSessionsOffset: 0,
  allSessionsTotal: 0,
  wrStatus: 'all',
  wrOffset: 0,
  wrTotal: 0,
  tokensOffset: 0,
  tokensTotal: 0,
  auditOffset: 0,
  auditTotal: 0,
};

function safeInternalUrl(url) {
  const s = String(url || '').trim();
  return s.startsWith('/') && !s.startsWith('//') ? s : '';
}

function shortUA(ua) {
  const s = String(ua || '').trim();
  if (!s) return '—';
  if (s.includes('Edg/')) return 'Edge';
  if (s.includes('Chrome/')) return 'Chrome';
  if (s.includes('Firefox/')) return 'Firefox';
  if (s.includes('Safari/') && !s.includes('Chrome/')) return 'Safari';
  if (s.includes('Python-urllib') || s.includes('curl')) return s.slice(0, 26);
  return s.slice(0, 32);
}

function renderPager(box, offset, limit, total, onPage) {
  if (!box) return;
  box.replaceChildren();
  const shownStart = total === 0 ? 0 : offset + 1;
  const shownEnd = Math.min(total, offset + limit);
  box.appendChild(el('span', {}, `Showing ${fmtNum(shownStart)}–${fmtNum(shownEnd)} of ${fmtNum(total)}`));
  const controls = el('div', { className: 'adm-table-actions' });
  const prevBtn = el('button', { type: 'button', className: 'btn btn-sm', onclick: () => onPage(Math.max(0, offset - limit)) }, 'Prev');
  const nextBtn = el('button', { type: 'button', className: 'btn btn-sm', onclick: () => onPage(offset + limit) }, 'Next');
  if (offset <= 0) prevBtn.disabled = true;
  if (offset + limit >= total) nextBtn.disabled = true;
  controls.append(prevBtn, nextBtn);
  box.appendChild(controls);
}

// ---------------------------------------------------------------------------
// Slide-over Session Detail Drawer
// ---------------------------------------------------------------------------

export function closeSessionDrawer() {
  const backdrop = document.getElementById('sessionDrawerBackdrop');
  if (backdrop) backdrop.hidden = true;
}

export async function openSessionDrawer(jobId) {
  const backdrop = document.getElementById('sessionDrawerBackdrop');
  const titleEl = document.getElementById('drawerTitle');
  const subEl = document.getElementById('drawerSubtitle');
  const bodyEl = document.getElementById('drawerBody');
  if (!backdrop || !bodyEl) return;
  backdrop.hidden = false;
  if (titleEl) titleEl.textContent = jobId;
  if (subEl) subEl.textContent = 'Loading session details...';
  bodyEl.replaceChildren(el('div', { className: 'adm-empty-state' }, 'Loading...'));

  try {
    const data = await apiFetch(`/api/admin/usage/sessions/${encodeURIComponent(jobId)}/detail`);
    const ws = data.session || {};
    const owner = data.user;
    const disk = data.disk_details || data.saved_details;
    const isSavedOnly = !data.disk_details && Boolean(data.saved_details);
    const runs = data.runs || [];

    if (titleEl) titleEl.textContent = ws.session_name || (disk && disk.part_name) || jobId;
    if (subEl) {
      const bits = [jobId];
      if (owner) bits.push(`Owner: ${owner.display_name || owner.username}`);
      bits.push(`Updated ${fmtDate(ws.updated_at)}`);
      if (ws.is_deleted) bits.push('Soft-deleted (history retained in Appwrite)');
      else if (isSavedOnly) bits.push('Loaded from Appwrite work record');
      subEl.textContent = bits.join(' · ');
    }

    bodyEl.replaceChildren();
    const statsRow = el('div', { className: 'adm-token-split' });
    statsRow.appendChild(el('span', { className: statusChipClass(ws.status, Boolean(ws.is_deleted)) }, ws.is_deleted ? 'deleted' : (ws.status || 'unknown').replace('_', ' ')));
    statsRow.appendChild(el('span', { className: 'adm-chip' }, `Engine: ${ws.engine || '—'} / ${ws.kernel || 'solidcraft'}`));
    statsRow.appendChild(el('span', { className: 'adm-chip' }, `Model: ${ws.last_model || '—'}`));
    statsRow.appendChild(el('span', { className: 'adm-chip' }, `Runs: ${fmtNum(ws.run_count)}`));
    statsRow.appendChild(el('span', { className: 'adm-chip' }, `Tokens: ${fmtNum(ws.total_tokens)}`));
    bodyEl.appendChild(statsRow);

    if (disk) {
      if (isSavedOnly) {
        bodyEl.appendChild(el('div', { className: 'adm-chip is-warn' }, 'Local CAD files are absent on this PC (deleted or built on another machine); showing permanent Appwrite work record.'));
      }
      const cadRow = el('div', { className: 'adm-token-split' });
      cadRow.appendChild(el('span', { className: 'adm-chip' }, `Part: ${disk.part_name || '—'}`));
      cadRow.appendChild(el('span', { className: 'adm-chip' }, `Volume: ${disk.volume_mm3 != null ? fmtNum(disk.volume_mm3) + ' mm³' : '—'}`));
      cadRow.appendChild(el('span', { className: 'adm-chip' }, `Bodies: ${disk.body_count ?? '—'}`));
      cadRow.appendChild(el('span', { className: 'adm-chip' }, `Features: ${disk.features ?? '—'}`));
      cadRow.appendChild(el('span', { className: 'adm-chip' }, `Drawings: ${(disk.drawings || []).join(', ') || 'none'}`));
      bodyEl.appendChild(cadRow);

      if (disk.prompt) {
        bodyEl.appendChild(el('strong', { className: 'adm-muted' }, 'PROMPT / SPEC'));
        bodyEl.appendChild(el('pre', { className: 'adm-prompt-box' }, disk.prompt));
      }
      if (disk.failure_reason || disk.review_summary) {
        bodyEl.appendChild(el('strong', { className: 'adm-muted' }, 'REVIEW / FAILURE SUMMARY'));
        bodyEl.appendChild(el('pre', { className: 'adm-prompt-box' }, disk.failure_reason || disk.review_summary));
      }
      if (disk.clarification_text) {
        bodyEl.appendChild(el('strong', { className: 'adm-muted' }, 'CLARIFICATION'));
        bodyEl.appendChild(el('pre', { className: 'adm-prompt-box' }, disk.clarification_text));
      }

      if (!isSavedOnly) {
        const links = el('div', { className: 'adm-table-actions' });
        for (const out of (disk.outputs || [])) {
          const href = safeInternalUrl(out.url);
          if (href) links.appendChild(el('a', { href, target: '_blank', rel: 'noopener', className: 'btn btn-sm' }, `Download ${out.name}`));
        }
        const pdfUrl = safeInternalUrl(disk.analytics_pdf_url);
        if (pdfUrl) links.appendChild(el('a', { href: pdfUrl, target: '_blank', rel: 'noopener', className: 'btn btn-sm' }, 'Analytics PDF'));
        if (links.childNodes.length) bodyEl.appendChild(links);
      } else if ((disk.outputs || []).length) {
        const names = disk.outputs.map((o) => (typeof o === 'object' ? `${o.name} (${fmtBytes(o.size)})` : String(o))).join(', ');
        bodyEl.appendChild(el('div', { className: 'adm-muted' }, `Recorded artifacts: ${names}`));
      }
    } else {
      bodyEl.appendChild(el('div', { className: 'adm-chip is-warn' }, 'No local CAD files or saved work record found for this session.'));
    }

    bodyEl.appendChild(el('strong', { className: 'adm-muted' }, `METERED RUNS (${runs.length})`));
    const runWrap = el('div', { className: 'adm-table-wrap' });
    const tbl = el('table', { className: 'adm-table' });
    const thead = el('thead');
    const hr = el('tr');
    for (const c of ['Time', 'Type', 'Model', 'Status', 'Dur', 'Input', 'Cached', 'Output', 'Reason', 'Total']) {
      hr.appendChild(el('th', { className: ['Dur', 'Input', 'Cached', 'Output', 'Reason', 'Total'].includes(c) ? 'num' : '' }, c));
    }
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el('tbody');
    if (!runs.length) {
      const tr = el('tr');
      tr.appendChild(el('td', { colspan: '10', className: 'adm-empty-cell' }, 'No metered runs recorded.'));
      tbody.appendChild(tr);
    } else {
      for (const r of runs) {
        const tr = el('tr');
        tr.append(
          el('td', {}, fmtDate(r.created_at)),
          el('td', {}, r.event_type || 'build'),
          el('td', {}, r.model || '—'),
          el('td', {}, r.status || '—'),
          el('td', { className: 'num' }, r.duration_s != null ? `${Number(r.duration_s).toFixed(1)}s` : '—'),
          el('td', { className: 'num' }, fmtNum(r.input_tokens)),
          el('td', { className: 'num' }, fmtNum(r.cached_tokens)),
          el('td', { className: 'num' }, fmtNum(r.output_tokens)),
          el('td', { className: 'num' }, fmtNum(r.reasoning_tokens)),
          el('td', { className: 'num adm-tok-total' }, fmtNum(r.total_tokens)),
        );
        tbody.appendChild(tr);
      }
    }
    tbl.appendChild(tbody);
    runWrap.appendChild(tbl);
    bodyEl.appendChild(runWrap);

    if (disk && Array.isArray(disk.interactions) && disk.interactions.length) {
      bodyEl.appendChild(el('strong', { className: 'adm-muted' }, `ACTIVITY TIMELINE (${disk.interactions.length})`));
      const feed = el('div', { className: 'adm-feed adm-feed-compact' });
      for (const ev of disk.interactions.slice().reverse().slice(0, 25)) {
        const row = el('div', { className: 'adm-feed-item' });
        const b = el('div', { className: 'adm-feed-body' });
        b.appendChild(el('strong', {}, ev.title || ev.kind || 'event'));
        b.appendChild(el('span', {}, `${fmtDate(ev.ts)}${ev.summary ? ' · ' + String(ev.summary).slice(0, 140) : ''}`));
        row.appendChild(b);
        feed.appendChild(row);
      }
      bodyEl.appendChild(feed);
    }
  } catch (err) {
    bodyEl.replaceChildren(el('div', { className: 'adm-form-err' }, err.message || 'Could not load session details.'));
  }
}

// ---------------------------------------------------------------------------
// View 2: Live Monitor
// ---------------------------------------------------------------------------

export async function loadLiveMonitor() {
  try {
    const [bData, lData] = await Promise.all([
      apiFetch('/api/admin/builds/active'),
      apiFetch('/api/admin/auth_sessions?limit=200'),
    ]);
    const builds = bData.builds || [];
    const logins = lData.sessions || [];
    const currentSid = lData.current_auth_session_id;
    updateSidebarBadges(builds.length, Number(document.getElementById('admReviewBadge')?.textContent || 0));

    const bChip = document.getElementById('liveBuildCountChip');
    if (bChip) bChip.textContent = `${fmtNum(builds.length)} active`;
    const bBody = document.getElementById('liveBuildsBody');
    if (bBody) {
      bBody.replaceChildren();
      if (!builds.length) {
        const tr = el('tr');
        tr.appendChild(el('td', { colspan: '8', className: 'adm-empty-cell' }, 'No builds are currently running.'));
        bBody.appendChild(tr);
      } else {
        for (const b of builds) {
          const tr = el('tr');
          tr.append(
            el('td', {}, b.display_name || b.username || '—'),
            el('td', {}, b.session_name || b.job_id || '—'),
            el('td', {}, `${b.engine || 'cad'} / ${b.kernel || 'solidcraft'}`),
            el('td', {}, b.model || '—'),
            el('td', {}, fmtDate(b.started_at)),
            el('td', { className: 'num' }, `${Number(b.elapsed_s || 0).toFixed(1)}s`),
            el('td', {}, el('code', { className: 'adm-cell-sub' }, b.build_id)),
          );
          const actTd = el('td', { className: 'adm-table-actions' });
          actTd.appendChild(el('button', {
            type: 'button',
            className: 'btn btn-sm btn-stop',
            onclick: async () => {
              if (!window.confirm(`Force stop build ${b.build_id} (${b.session_name || b.username})?`)) return;
              try {
                await apiFetch(`/api/admin/builds/${encodeURIComponent(b.build_id)}/stop`, { method: 'POST' });
                showBanner(`Stop signal sent to build ${b.build_id}.`);
                loadLiveMonitor();
              } catch (err) {
                showBanner(err.message, true);
              }
            },
          }, 'Force Stop'));
          tr.appendChild(actTd);
          bBody.appendChild(tr);
        }
      }
    }

    const lChip = document.getElementById('liveLoginCountChip');
    if (lChip) lChip.textContent = `${fmtNum(logins.length)} active`;
    const lBody = document.getElementById('liveLoginsBody');
    if (lBody) {
      lBody.replaceChildren();
      if (!logins.length) {
        const tr = el('tr');
        tr.appendChild(el('td', { colspan: '8', className: 'adm-empty-cell' }, 'No active login sessions.'));
        lBody.appendChild(tr);
      } else {
        for (const s of logins) {
          const isCurrent = s.id === currentSid;
          const tr = el('tr');
          const userTd = el('td');
          userTd.appendChild(el('strong', {}, s.display_name || s.username));
          userTd.appendChild(el('div', { className: 'adm-cell-sub' }, `${s.username}${isCurrent ? ' · current' : ''}`));
          tr.append(
            userTd,
            el('td', {}, el('span', { className: `adm-chip ${s.role === 'admin' ? 'role-admin' : ''}` }, s.role)),
            el('td', {}, s.ip_address || '—'),
            el('td', { title: s.user_agent || '' }, shortUA(s.user_agent)),
            el('td', {}, fmtDate(s.created_at)),
            el('td', {}, fmtDate(s.last_seen_at)),
            el('td', {}, fmtDate(s.expires_at)),
          );
          const actTd = el('td', { className: 'adm-table-actions' });
          actTd.appendChild(el('button', {
            type: 'button',
            className: 'btn btn-sm',
            onclick: async () => {
              const msg = isCurrent
                ? 'Revoke your OWN current browser session? You will be signed out immediately.'
                : `Revoke active login session for ${s.username}?`;
              if (!window.confirm(msg)) return;
              try {
                await apiFetch(`/api/admin/auth_sessions/${encodeURIComponent(s.id)}/revoke`, {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ user_id: s.user_id }),
                });
                showBanner(`Revoked login session #${s.id}.`);
                if (isCurrent) window.location.assign('/');
                else loadLiveMonitor();
              } catch (err) {
                showBanner(err.message, true);
              }
            },
          }, isCurrent ? 'Revoke (You)' : 'Revoke'));
          tr.appendChild(actTd);
          lBody.appendChild(tr);
        }
      }
    }
  } catch (err) {
    showBanner(err.message || 'Failed to load Live Monitor.', true);
  }
}

// ---------------------------------------------------------------------------
// View 3: Users & Activity (Master-Detail)
// ---------------------------------------------------------------------------

function openUserModal(existingUser = null) {
  const backdrop = document.getElementById('userModalBackdrop');
  const titleEl = document.getElementById('userModalTitle');
  const idEl = document.getElementById('umUserId');
  const userWrap = document.getElementById('umUsernameWrap');
  const userEl = document.getElementById('umUsername');
  const nameEl = document.getElementById('umDisplayName');
  const emailEl = document.getElementById('umEmail');
  const roleWrap = document.getElementById('umRoleWrap');
  const roleEl = document.getElementById('umRole');
  const pwWrap = document.getElementById('umPasswordWrap');
  const pwEl = document.getElementById('umPassword');
  const errEl = document.getElementById('umError');
  if (!backdrop) return;
  if (errEl) { errEl.hidden = true; errEl.textContent = ''; }
  if (existingUser) {
    titleEl.textContent = `Edit ${existingUser.username}`;
    idEl.value = String(existingUser.id);
    userWrap.hidden = true;
    roleWrap.hidden = true;
    pwWrap.hidden = true;
    userEl.required = false;
    pwEl.required = false;
    nameEl.value = existingUser.display_name || '';
    emailEl.value = existingUser.email || '';
  } else {
    titleEl.textContent = 'Create User Account';
    idEl.value = '';
    userWrap.hidden = false;
    roleWrap.hidden = false;
    pwWrap.hidden = false;
    userEl.required = true;
    pwEl.required = true;
    userEl.value = '';
    nameEl.value = '';
    emailEl.value = '';
    roleEl.value = 'user';
    pwEl.value = '';
  }
  backdrop.hidden = false;
}

function closeUserModal() {
  const backdrop = document.getElementById('userModalBackdrop');
  if (backdrop) backdrop.hidden = true;
}

async function submitUserModal(event) {
  event.preventDefault();
  const errEl = document.getElementById('umError');
  const uid = document.getElementById('umUserId')?.value || '';
  const displayName = (document.getElementById('umDisplayName')?.value || '').trim();
  const email = (document.getElementById('umEmail')?.value || '').trim();
  try {
    if (uid) {
      await apiFetch(`/api/admin/users/${uid}/update`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ display_name: displayName, ...(email ? { email } : {}) }),
      });
      showBanner('Updated user profile.');
    } else {
      const loginEmail = (document.getElementById('umUsername')?.value || '').trim();
      const role = document.getElementById('umRole')?.value || 'user';
      const password = document.getElementById('umPassword')?.value || '';
      await apiFetch('/api/admin/users', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: loginEmail, display_name: displayName, role, password }),
      });
      showBanner(`Created Appwrite account "${loginEmail}".`);
    }
    closeUserModal();
    loadUsersDirectory();
  } catch (err) {
    if (errEl) { errEl.textContent = err.message; errEl.hidden = false; }
  }
}

async function updateUserAction(userId, patch, successMsg) {
  try {
    await apiFetch(`/api/admin/users/${userId}/update`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    showBanner(successMsg || 'Updated user account.');
    loadUsersDirectory();
  } catch (err) {
    showBanner(err.message, true);
  }
}

function renderUsersRail() {
  const listEl = document.getElementById('usrList');
  if (!listEl) return;
  const q = (document.getElementById('usrSearch')?.value || '').trim().toLowerCase();
  const roleF = document.getElementById('usrRoleFilter')?.value || 'all';
  const statusF = document.getElementById('usrStatusFilter')?.value || 'all';
  const sortBy = document.getElementById('usrSort')?.value || 'tokens';

  let rows = _vs.users.filter((u) => {
    if (roleF !== 'all' && u.role !== roleF) return false;
    if (statusF === 'active' && !u.is_active) return false;
    if (statusF === 'disabled' && u.is_active) return false;
    if (q && !`${u.username} ${u.display_name || ''} ${u.email || ''}`.toLowerCase().includes(q)) return false;
    return true;
  });
  rows = rows.slice().sort((a, b) => {
    if (sortBy === 'completed') return Number(b.completed_sessions || 0) - Number(a.completed_sessions || 0);
    if (sortBy === 'sessions') return Number(b.total_sessions || 0) - Number(a.total_sessions || 0);
    if (sortBy === 'recent') return String(b.last_login_at || '').localeCompare(String(a.last_login_at || ''));
    if (sortBy === 'username') return String(a.username).localeCompare(String(b.username));
    return Number(b.total_tokens || 0) - Number(a.total_tokens || 0);
  });

  listEl.replaceChildren();
  if (!rows.length) {
    listEl.appendChild(el('div', { className: 'adm-empty-state' }, 'No matching users.'));
    return;
  }
  for (const u of rows) {
    const item = el('button', {
      type: 'button',
      className: `adm-user-item${_vs.selectedUserId === u.id ? ' is-active' : ''}`,
      onclick: () => selectUser(u.id),
    });
    const top = el('div', { className: 'adm-user-row' });
    top.appendChild(el('strong', {}, u.display_name || u.username));
    top.appendChild(el('span', { className: `adm-chip ${u.role === 'admin' ? 'role-admin' : ''}` }, u.role));
    item.appendChild(top);
    item.appendChild(el('div', { className: 'adm-cell-sub' }, `${u.username}${u.is_active ? '' : ' · disabled'}`));
    const stats = el('div', { className: 'adm-user-stats' });
    stats.append(
      el('span', {}, `${fmtNum(u.completed_sessions)} done / ${fmtNum(u.total_sessions)} sess`),
      el('strong', {}, `${fmtNum(u.total_tokens)} tok`),
    );
    item.appendChild(stats);
    listEl.appendChild(item);
  }
}

function renderSelectedUserSessions() {
  const tbody = document.getElementById('usrSessionsBody');
  if (!tbody) return;
  const q = (document.getElementById('usrSessionSearch')?.value || '').trim().toLowerCase();
  const f = _vs.userSessionFilter;
  const rows = _vs.selectedUserSessions.filter((s) => {
    if (f === 'deleted' && !s.is_deleted) return false;
    if (f !== 'all' && f !== 'deleted') {
      if (s.is_deleted) return false;
      if (f === 'failed' && !['failed', 'timed_out'].includes(s.status)) return false;
      if (f !== 'failed' && s.status !== f) return false;
    }
    if (q && !`${s.session_name || ''} ${s.job_id || ''} ${s.last_model || ''}`.toLowerCase().includes(q)) return false;
    return true;
  });
  tbody.replaceChildren();
  if (!rows.length) {
    const tr = el('tr');
    tr.appendChild(el('td', { colspan: '8', className: 'adm-empty-cell' }, 'No sessions match this filter.'));
    tbody.appendChild(tr);
    return;
  }
  for (const s of rows) {
    const tr = el('tr');
    const nameTd = el('td');
    nameTd.appendChild(el('strong', {}, s.session_name || s.job_id));
    nameTd.appendChild(el('div', { className: 'adm-cell-sub' }, `${s.job_id}${s.is_deleted ? ' · deleted' : ''}`));
    tr.append(
      nameTd,
      el('td', {}, `${s.engine || '—'} / ${s.kernel || 'solidcraft'}`),
      el('td', {}, s.last_model || '—'),
      el('td', {}, el('span', { className: statusChipClass(s.status, Boolean(s.is_deleted)) }, s.is_deleted ? 'deleted' : (s.status || '—').replace('_', ' '))),
      el('td', { className: 'num' }, fmtNum(s.run_count)),
      el('td', { className: 'num adm-tok-total' }, fmtNum(s.total_tokens)),
      el('td', {}, fmtDate(s.updated_at)),
      el('td', {}, el('button', { type: 'button', className: 'btn btn-sm', onclick: () => openSessionDrawer(s.job_id) }, 'Details')),
    );
    tbody.appendChild(tr);
  }
}

async function selectUser(userId) {
  _vs.selectedUserId = userId;
  renderUsersRail();
  const emptyEl = document.getElementById('usrEmptyState');
  const viewEl = document.getElementById('usrSelectedView');
  const u = _vs.users.find((x) => x.id === userId);
  if (!u) {
    if (emptyEl) emptyEl.hidden = false;
    if (viewEl) viewEl.hidden = true;
    return;
  }
  if (emptyEl) emptyEl.hidden = true;
  if (viewEl) viewEl.hidden = false;

  const head = document.getElementById('usrSelectedHead');
  if (head) {
    const info = el('div');
    const h2 = el('h2');
    h2.appendChild(el('span', {}, u.display_name || u.username));
    h2.appendChild(el('span', { className: `adm-chip ${u.role === 'admin' ? 'role-admin' : ''}` }, u.role));
    if (!u.is_active) h2.appendChild(el('span', { className: 'adm-chip is-err' }, 'disabled'));
    info.appendChild(h2);
    info.appendChild(el('div', { className: 'adm-muted' },
      `${u.username}${u.email ? ' · ' + u.email : ''} · Last login: ${fmtDate(u.last_login_at)} · Last usage: ${fmtDate(u.last_usage_at)}`));

    const actions = el('div', { className: 'adm-table-actions' });
    const isSelf = adminState.currentUser && adminState.currentUser.id === u.id;
    actions.appendChild(el('button', { type: 'button', className: 'btn btn-sm', onclick: () => openUserModal(u) }, 'Edit'));
    if (!isSelf) {
      actions.appendChild(el('button', {
        type: 'button', className: 'btn btn-sm',
        onclick: () => updateUserAction(u.id, { role: u.role === 'admin' ? 'user' : 'admin' }, `Updated role for ${u.username}.`),
      }, u.role === 'admin' ? 'Set User' : 'Set Admin'));
      actions.appendChild(el('button', {
        type: 'button', className: 'btn btn-sm',
        onclick: () => updateUserAction(u.id, { is_active: !u.is_active }, `${u.is_active ? 'Disabled' : 'Enabled'} ${u.username}.`),
      }, u.is_active ? 'Disable' : 'Enable'));
      actions.appendChild(el('button', {
        type: 'button', className: 'btn btn-sm',
        onclick: async () => {
          if (!window.confirm(`Sign out ${u.username} from all devices?`)) return;
          try {
            await apiFetch(`/api/admin/users/${u.id}/revoke_sessions`, { method: 'POST' });
            showBanner(`Revoked all login sessions for ${u.username}.`);
          } catch (err) {
            showBanner(err.message, true);
          }
        },
      }, 'Sign Out All'));
    }
    actions.appendChild(el('button', {
      type: 'button', className: 'btn btn-sm',
      onclick: () => {
        const pw = window.prompt(`New password for ${u.username} (min 8 characters):`);
        if (pw) updateUserAction(u.id, { password: pw }, `Password reset for ${u.username}.`);
      },
    }, 'Reset PW'));
    head.replaceChildren(info, actions);
  }

  const setText = (id, val) => { const n = document.getElementById(id); if (n) n.textContent = val; };
  setText('usrKpiCompleted', fmtNum(u.completed_sessions));
  setText('usrKpiSessions', fmtNum(u.total_sessions));
  setText('usrKpiRuns', fmtNum(u.run_count));
  setText('usrKpiTokens', fmtNum(u.total_tokens));
  const chips = document.getElementById('usrTokenChips');
  if (chips) {
    chips.replaceChildren(
      el('span', { className: 'adm-chip' }, `Input: ${fmtNum(u.input_tokens)}`),
      el('span', { className: 'adm-chip' }, `Cached: ${fmtNum(u.cached_tokens)}`),
      el('span', { className: 'adm-chip' }, `Output: ${fmtNum(u.output_tokens)}`),
      el('span', { className: 'adm-chip' }, `Reasoning: ${fmtNum(u.reasoning_tokens)}`),
      el('span', { className: 'adm-chip is-warn' }, `Review: ${fmtNum(u.review_sessions)}`),
      el('span', { className: 'adm-chip is-err' }, `Failed: ${fmtNum(u.failed_sessions)}`),
      el('span', { className: 'adm-chip' }, `Deleted: ${fmtNum(u.deleted_sessions)}`),
    );
  }

  try {
    const [sessData, wrData, auditData] = await Promise.all([
      apiFetch(`/api/admin/usage/users/${encodeURIComponent(userId)}/sessions?include_deleted=1`),
      apiFetch(`/api/admin/users/${encodeURIComponent(userId)}/work-records?limit=25`),
      apiFetch(`/api/admin/audit?actor_user_id=${encodeURIComponent(userId)}&limit=25`),
    ]);
    _vs.selectedUserSessions = sessData.sessions || [];
    renderSelectedUserSessions();
    const wrBody = document.getElementById('usrWorkRecordsBody');
    if (wrBody) {
      wrBody.replaceChildren();
      const recs = wrData.records || [];
      if (!recs.length) {
        const tr = el('tr');
        tr.appendChild(el('td', { colspan: '6', className: 'adm-empty-cell' }, 'No work records saved yet.'));
        wrBody.appendChild(tr);
      } else {
        for (const r of recs) {
          const tr = el('tr');
          const titleTd = el('td');
          titleTd.appendChild(el('strong', {}, r.session_name || r.job_id));
          if (r.part_name) titleTd.appendChild(el('div', { className: 'adm-cell-sub' }, r.part_name));
          tr.append(
            el('td', {}, fmtDate(r.created_at)),
            el('td', {}, r.event_type || 'build'),
            titleTd,
            el('td', {}, el('span', { className: statusChipClass(r.status) }, (r.status || '—').replace('_', ' '))),
            el('td', { className: 'num adm-tok-total' }, fmtNum(r.total_tokens)),
            el('td', {}, el('button', { type: 'button', className: 'btn btn-sm', onclick: () => openWorkRecordDrawer(r.id) }, 'View')),
          );
          wrBody.appendChild(tr);
        }
      }
    }
    const auditBox = document.getElementById('usrAuditList');
    if (auditBox) {
      auditBox.replaceChildren();
      const logs = auditData.logs || [];
      if (!logs.length) {
        auditBox.appendChild(el('div', { className: 'adm-empty-state' }, 'No account events recorded.'));
      } else {
        for (const r of logs) {
          const item = el('div', { className: 'adm-feed-item' });
          const b = el('div', { className: 'adm-feed-body' });
          b.appendChild(el('strong', {}, `${r.action} (${r.target_type || ''}:${r.target_id || ''})`));
          b.appendChild(el('span', {}, fmtDate(r.created_at)));
          item.appendChild(b);
          auditBox.appendChild(item);
        }
      }
    }
  } catch (err) {
    showBanner(err.message || 'Failed to load user details.', true);
  }
}

export async function loadUsersDirectory() {
  try {
    const data = await apiFetch(`/api/admin/usage/summary?${rangeQueryString()}`);
    _vs.users = data.users || [];
    if (_vs.users.length && !_vs.users.some((u) => u.id === _vs.selectedUserId)) {
      _vs.selectedUserId = _vs.users[0].id;
    }
    renderUsersRail();
    if (_vs.selectedUserId !== null) await selectUser(_vs.selectedUserId);
  } catch (err) {
    showBanner(err.message || 'Failed to load users directory.', true);
  }
}

// ---------------------------------------------------------------------------
// View 4: All Sessions
// ---------------------------------------------------------------------------

function sessionsFilterQuery(extra = {}) {
  return rangeQueryString({
    status: _vs.allSessionsStatus,
    q: (document.getElementById('allSessSearch')?.value || '').trim(),
    engine: document.getElementById('allSessEngine')?.value || '',
    kernel: document.getElementById('allSessKernel')?.value || '',
    ...extra,
  });
}

export async function loadSessionsView() {
  try {
    const limit = 50;
    const data = await apiFetch(`/api/admin/sessions?${sessionsFilterQuery({ limit, offset: _vs.allSessionsOffset })}`);
    const rows = data.sessions || [];
    _vs.allSessionsTotal = Number(data.total || 0);
    const tbody = document.getElementById('allSessBody');
    if (tbody) {
      tbody.replaceChildren();
      if (!rows.length) {
        const tr = el('tr');
        tr.appendChild(el('td', { colspan: '9', className: 'adm-empty-cell' }, 'No sessions match these filters.'));
        tbody.appendChild(tr);
      } else {
        for (const s of rows) {
          const tr = el('tr');
          const nTd = el('td');
          nTd.appendChild(el('strong', {}, s.session_name || s.job_id));
          nTd.appendChild(el('div', { className: 'adm-cell-sub' }, `${s.job_id}${s.is_live ? ' · LIVE' : ''}`));
          const stLabel = s.is_deleted ? 'deleted' : (s.is_live ? 'running' : (s.status || '—'));
          tr.append(
            nTd,
            el('td', {}, s.display_name || s.username || 'unassigned'),
            el('td', {}, `${s.engine || '—'} / ${s.kernel || 'solidcraft'}`),
            el('td', {}, s.last_model || '—'),
            el('td', {}, el('span', { className: statusChipClass(stLabel, Boolean(s.is_deleted)) }, stLabel.replace('_', ' '))),
            el('td', { className: 'num' }, fmtNum(s.run_count)),
            el('td', { className: 'num adm-tok-total' }, fmtNum(s.total_tokens)),
            el('td', {}, fmtDate(s.updated_at)),
          );
          const actTd = el('td', { className: 'adm-table-actions' });
          actTd.appendChild(el('button', { type: 'button', className: 'btn btn-sm', onclick: () => openSessionDrawer(s.job_id) }, 'Details'));
          if (!s.is_deleted) {
            actTd.appendChild(el('button', {
              type: 'button',
              className: 'btn btn-sm',
              onclick: async () => {
                if (!window.confirm(`Archive / delete session "${s.session_name || s.job_id}"? Admin work history will remain in Appwrite.`)) return;
                try {
                  await apiFetch(`/api/admin/sessions/${encodeURIComponent(s.job_id)}/delete`, { method: 'POST' });
                  showBanner(`Archived session ${s.job_id}.`);
                  loadSessionsView();
                } catch (err) {
                  showBanner(err.message, true);
                }
              },
            }, 'Archive'));
          }
          tr.appendChild(actTd);
          tbody.appendChild(tr);
        }
      }
    }
    renderPager(document.getElementById('allSessPager'), _vs.allSessionsOffset, limit, _vs.allSessionsTotal, (next) => {
      _vs.allSessionsOffset = next;
      loadSessionsView();
    });
  } catch (err) {
    showBanner(err.message || 'Failed to load sessions.', true);
  }
}

// ---------------------------------------------------------------------------
// View 5: Token Analytics
// ---------------------------------------------------------------------------

function tokenFilterQuery(extra = {}) {
  return rangeQueryString({
    model: (document.getElementById('tokModelFilter')?.value || '').trim(),
    engine: document.getElementById('tokEngineFilter')?.value || '',
    event_type: document.getElementById('tokTypeFilter')?.value || '',
    ...extra,
  });
}

export async function loadTokenAnalytics() {
  try {
    const limit = 50;
    const [aggs, evData] = await Promise.all([
      apiFetch(`/api/admin/usage/analytics?${rangeQueryString()}`),
      apiFetch(`/api/admin/usage/events?${tokenFilterQuery({ limit, offset: _vs.tokensOffset })}`),
    ]);
    renderBars(document.getElementById('tokByUser'), aggs.top_users, (r) => r.display_name || r.username, 'total_tokens', (r) => `${fmtNum(r.total_tokens)} (${fmtNum(r.run_count)})`);
    renderBars(document.getElementById('tokByEngine'), aggs.by_engine, (r) => `${r.engine} / ${r.kernel}`, 'total_tokens', (r) => `${fmtNum(r.total_tokens)} (${fmtNum(r.run_count)})`);

    const events = evData.events || [];
    _vs.tokensTotal = Number(evData.total || 0);
    const tbody = document.getElementById('tokLedgerBody');
    if (tbody) {
      tbody.replaceChildren();
      if (!events.length) {
        const tr = el('tr');
        tr.appendChild(el('td', { colspan: '13', className: 'adm-empty-cell' }, 'No metered token events match these filters.'));
        tbody.appendChild(tr);
      } else {
        for (const r of events) {
          const tr = el('tr');
          tr.append(
            el('td', {}, fmtDate(r.created_at)),
            el('td', {}, r.display_name || r.username || 'unassigned'),
            el('td', {}, r.session_name_snapshot || r.job_id),
            el('td', {}, r.event_type || 'build'),
            el('td', {}, `${r.engine || '—'} / ${r.kernel || '—'}`),
            el('td', {}, r.model || '—'),
            el('td', {}, r.status || '—'),
            el('td', { className: 'num' }, r.duration_s != null ? `${Number(r.duration_s).toFixed(1)}s` : '—'),
            el('td', { className: 'num' }, fmtNum(r.input_tokens)),
            el('td', { className: 'num' }, fmtNum(r.cached_tokens)),
            el('td', { className: 'num' }, fmtNum(r.output_tokens)),
            el('td', { className: 'num' }, fmtNum(r.reasoning_tokens)),
            el('td', { className: 'num adm-tok-total' }, fmtNum(r.total_tokens)),
          );
          tbody.appendChild(tr);
        }
      }
    }
    renderPager(document.getElementById('tokLedgerPager'), _vs.tokensOffset, limit, _vs.tokensTotal, (next) => {
      _vs.tokensOffset = next;
      loadTokenAnalytics();
    });
  } catch (err) {
    showBanner(err.message || 'Failed to load token analytics.', true);
  }
}

// ---------------------------------------------------------------------------
// View 6: Audit & System
// ---------------------------------------------------------------------------

export async function loadAuditAndSystem() {
  try {
    const limit = 50;
    const q = (document.getElementById('auditSearch')?.value || '').trim();
    const [sysData, auditData] = await Promise.all([
      apiFetch('/api/admin/system'),
      apiFetch(`/api/admin/audit?${rangeQueryString({ q, limit, offset: _vs.auditOffset })}`),
    ]);

    const sysBox = document.getElementById('sysInfoGrid');
    if (sysBox) {
      const s = sysData.server || {};
      const d = sysData.database || {};
      const st = sysData.storage || {};
      const a = sysData.auth || {};
      const colSummary = Object.entries(d.collections || {}).map(([k, v]) => `${k}:${v}`).join(' · ');
      const cards = [
        ['Server Endpoint', `${s.host || '127.0.0.1'}:${s.port || '8080'}`],
        ['Runtime', `Python ${s.python_version || '—'} · ${s.platform || '—'}`],
        ['Server Started', fmtDate(s.started_at)],
        ['Appwrite Database', `${d.database_id || 'unconfigured'} (${d.healthy ? 'healthy' : 'check setup'})`],
        ['Collections', colSummary || 'not configured'],
        ['Local Jobs Storage', `${fmtNum(st.job_folder_count)} folders · ${fmtBytes(st.jobs_size_bytes)}`],
        ['Auth Provider', `${a.provider || 'appwrite'} · TTL: ${a.session_ttl_h || 168}h`],
      ];
      sysBox.replaceChildren();
      for (const [label, val] of cards) {
        const item = el('div', { className: 'adm-sys-item' });
        item.append(el('span', {}, label), el('strong', {}, val));
        sysBox.appendChild(item);
      }
    }

    const logs = auditData.logs || [];
    _vs.auditTotal = Number(auditData.total || 0);
    const tbody = document.getElementById('auditBody');
    if (tbody) {
      tbody.replaceChildren();
      if (!logs.length) {
        const tr = el('tr');
        tr.appendChild(el('td', { colspan: '5', className: 'adm-empty-cell' }, 'No audit events match this query.'));
        tbody.appendChild(tr);
      } else {
        for (const r of logs) {
          const tr = el('tr');
          tr.append(
            el('td', {}, fmtDate(r.created_at)),
            el('td', {}, r.actor_username || 'system'),
            el('td', {}, r.action || '—'),
            el('td', {}, `${r.target_type || ''}:${r.target_id || ''}`),
            el('td', { className: 'adm-detail-code' }, r.detail_json || '{}'),
          );
          tbody.appendChild(tr);
        }
      }
    }
    renderPager(document.getElementById('auditPager'), _vs.auditOffset, limit, _vs.auditTotal, (next) => {
      _vs.auditOffset = next;
      loadAuditAndSystem();
    });
  } catch (err) {
    showBanner(err.message || 'Failed to load audit & system info.', true);
  }
}

// ---------------------------------------------------------------------------
// Wire event listeners once on DOMContentLoaded
// ---------------------------------------------------------------------------

export function initAdminViews() {
  document.getElementById('drawerCloseBtn')?.addEventListener('click', closeSessionDrawer);
  document.getElementById('sessionDrawerBackdrop')?.addEventListener('click', (e) => {
    if (e.target.id === 'sessionDrawerBackdrop') closeSessionDrawer();
  });

  document.getElementById('btnOpenCreateUser')?.addEventListener('click', () => openUserModal(null));
  document.getElementById('userModalCloseBtn')?.addEventListener('click', closeUserModal);
  document.getElementById('userModalCancelBtn')?.addEventListener('click', closeUserModal);
  document.getElementById('userModalForm')?.addEventListener('submit', submitUserModal);

  document.getElementById('usrSearch')?.addEventListener('input', renderUsersRail);
  document.getElementById('usrRoleFilter')?.addEventListener('change', renderUsersRail);
  document.getElementById('usrStatusFilter')?.addEventListener('change', renderUsersRail);
  document.getElementById('usrSort')?.addEventListener('change', renderUsersRail);
  document.getElementById('usrSessionSearch')?.addEventListener('input', renderSelectedUserSessions);
  document.querySelectorAll('#usrSessionPills .adm-pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      _vs.userSessionFilter = btn.dataset.filter || 'all';
      document.querySelectorAll('#usrSessionPills .adm-pill').forEach((b) => b.classList.toggle('is-active', b === btn));
      renderSelectedUserSessions();
    });
  });

  document.querySelectorAll('#allSessPills .adm-pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      _vs.allSessionsStatus = btn.dataset.status || 'all';
      _vs.allSessionsOffset = 0;
      document.querySelectorAll('#allSessPills .adm-pill').forEach((b) => b.classList.toggle('is-active', b === btn));
      loadSessionsView();
    });
  });
  let sessTimer = null;
  document.getElementById('allSessSearch')?.addEventListener('input', () => {
    clearTimeout(sessTimer);
    sessTimer = setTimeout(() => { _vs.allSessionsOffset = 0; loadSessionsView(); }, 220);
  });
  document.getElementById('allSessEngine')?.addEventListener('change', () => { _vs.allSessionsOffset = 0; loadSessionsView(); });
  document.getElementById('allSessKernel')?.addEventListener('change', () => { _vs.allSessionsOffset = 0; loadSessionsView(); });
  document.getElementById('btnExportSessionsCsv')?.addEventListener('click', () => {
    window.location.assign(`/api/admin/export/sessions.csv?${sessionsFilterQuery()}`);
  });

  document.getElementById('btnApplyTokFilters')?.addEventListener('click', () => { _vs.tokensOffset = 0; loadTokenAnalytics(); });
  document.getElementById('btnExportUsageCsv')?.addEventListener('click', () => {
    window.location.assign(`/api/admin/export/usage.csv?${tokenFilterQuery()}`);
  });

  document.getElementById('btnApplyAuditFilter')?.addEventListener('click', () => { _vs.auditOffset = 0; loadAuditAndSystem(); });
  document.getElementById('auditSearch')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { _vs.auditOffset = 0; loadAuditAndSystem(); }
  });

  document.querySelectorAll('#wrStatusPills .adm-pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      _vs.wrStatus = btn.dataset.status || 'all';
      _vs.wrOffset = 0;
      document.querySelectorAll('#wrStatusPills .adm-pill').forEach((b) => b.classList.toggle('is-active', b === btn));
      loadWorkRecordsView();
    });
  });
  let wrTimer = null;
  document.getElementById('wrSearch')?.addEventListener('input', () => {
    clearTimeout(wrTimer);
    wrTimer = setTimeout(() => { _vs.wrOffset = 0; loadWorkRecordsView(); }, 220);
  });
  document.getElementById('wrTypeFilter')?.addEventListener('change', () => { _vs.wrOffset = 0; loadWorkRecordsView(); });
  document.getElementById('wrEngineFilter')?.addEventListener('change', () => { _vs.wrOffset = 0; loadWorkRecordsView(); });
  document.getElementById('btnExportWorkRecordsCsv')?.addEventListener('click', () => {
    window.location.assign(`/api/admin/export/work-records.csv?${workRecordsFilterQuery()}`);
  });
}

// ---------------------------------------------------------------------------
// View 4b: Work Records (Permanent Admin-Only History)
// ---------------------------------------------------------------------------

function workRecordsFilterQuery(extra = {}) {
  return rangeQueryString({
    status: _vs.wrStatus,
    q: (document.getElementById('wrSearch')?.value || '').trim(),
    event_type: document.getElementById('wrTypeFilter')?.value || '',
    engine: document.getElementById('wrEngineFilter')?.value || '',
    ...extra,
  });
}

export async function openWorkRecordDrawer(recordId) {
  const backdrop = document.getElementById('sessionDrawerBackdrop');
  const titleEl = document.getElementById('drawerTitle');
  const subEl = document.getElementById('drawerSubtitle');
  const bodyEl = document.getElementById('drawerBody');
  if (!backdrop || !bodyEl) return;
  backdrop.hidden = false;
  if (titleEl) titleEl.textContent = 'Work Record';
  if (subEl) subEl.textContent = 'Loading from Appwrite...';
  bodyEl.replaceChildren(el('div', { className: 'adm-empty-state' }, 'Loading...'));
  try {
    const data = await apiFetch(`/api/admin/work-records/${encodeURIComponent(recordId)}`);
    const r = data.record || {};
    const m = r.metrics || {};
    if (titleEl) titleEl.textContent = r.session_name || r.part_name || r.job_id;
    if (subEl) subEl.textContent = `${r.display_name || r.username || 'user'} · ${r.event_type} · ${fmtDate(r.created_at)} · ${r.job_id}`;
    bodyEl.replaceChildren();
    const topChips = el('div', { className: 'adm-token-split' });
    topChips.append(
      el('span', { className: statusChipClass(r.status) }, (r.status || '—').replace('_', ' ')),
      el('span', { className: 'adm-chip' }, `Part: ${r.part_name || '—'}`),
      el('span', { className: 'adm-chip' }, `Engine: ${r.engine || '—'} / ${r.kernel || 'solidcraft'}`),
      el('span', { className: 'adm-chip' }, `Model: ${r.model || '—'}`),
      el('span', { className: 'adm-chip' }, `Duration: ${r.duration_s != null ? Number(r.duration_s).toFixed(1) + 's' : '—'}`),
      el('span', { className: 'adm-chip' }, `Tokens: ${fmtNum(r.total_tokens)}`),
    );
    bodyEl.appendChild(topChips);

    const metChips = el('div', { className: 'adm-token-split' });
    metChips.append(
      el('span', { className: 'adm-chip' }, `Volume: ${m.volume_mm3 != null ? fmtNum(m.volume_mm3) + ' mm³' : '—'}`),
      el('span', { className: 'adm-chip' }, `Target: ${m.target_volume_mm3 != null ? fmtNum(m.target_volume_mm3) + ' mm³' : '—'}`),
      el('span', { className: 'adm-chip' }, `Bodies: ${m.body_count ?? '—'}`),
      el('span', { className: 'adm-chip' }, `Closed: ${m.closed == null ? '—' : String(m.closed)}`),
      el('span', { className: 'adm-chip' }, `Features: ${m.features ?? '—'}`),
    );
    bodyEl.appendChild(metChips);

    if (r.prompt_text) {
      bodyEl.appendChild(el('strong', { className: 'adm-muted' }, 'PROMPT / SPEC'));
      bodyEl.appendChild(el('pre', { className: 'adm-prompt-box' }, r.prompt_text));
    }
    if (r.validation_summary) {
      bodyEl.appendChild(el('strong', { className: 'adm-muted' }, 'VALIDATION / REVIEW SUMMARY'));
      bodyEl.appendChild(el('pre', { className: 'adm-prompt-box' }, r.validation_summary));
    }
    if (r.clarification_text) {
      bodyEl.appendChild(el('strong', { className: 'adm-muted' }, 'CLARIFICATION'));
      bodyEl.appendChild(el('pre', { className: 'adm-prompt-box' }, r.clarification_text));
    }
    const drawNames = (r.drawings || []).map((d) => (typeof d === 'object' ? `${d.name} (${fmtBytes(d.size)})` : String(d))).join(', ');
    if (drawNames) bodyEl.appendChild(el('div', { className: 'adm-muted' }, `Input drawings: ${drawNames}`));
    const outNames = (r.outputs || []).map((o) => (typeof o === 'object' ? `${o.name} (${fmtBytes(o.size)})` : String(o))).join(', ');
    if (outNames) bodyEl.appendChild(el('div', { className: 'adm-muted' }, `Outputs: ${outNames}`));
    if (data.has_local_files && (r.outputs || []).length) {
      const links = el('div', { className: 'adm-table-actions' });
      for (const o of (r.outputs || [])) {
        const href = typeof o === 'object' ? safeInternalUrl(o.url) : '';
        if (href) links.appendChild(el('a', { href, target: '_blank', rel: 'noopener', className: 'btn btn-sm' }, `Download ${o.name}`));
      }
      if (links.childNodes.length) bodyEl.appendChild(links);
    }

    if ((r.findings || []).length) {
      bodyEl.appendChild(el('strong', { className: 'adm-muted' }, `FINDINGS (${r.findings.length})`));
      const fBox = el('pre', { className: 'adm-prompt-box' }, r.findings.map((f) => (typeof f === 'object' ? `${f.item}: ${f.issue}` : String(f))).join('\n'));
      bodyEl.appendChild(fBox);
    }

    if ((r.interactions || []).length) {
      bodyEl.appendChild(el('strong', { className: 'adm-muted' }, `TIMELINE SNAPSHOT (${r.interactions.length})`));
      const feed = el('div', { className: 'adm-feed adm-feed-compact' });
      for (const ev of r.interactions.slice().reverse()) {
        const row = el('div', { className: 'adm-feed-item' });
        const b = el('div', { className: 'adm-feed-body' });
        b.appendChild(el('strong', {}, ev.title || ev.kind || 'event'));
        b.appendChild(el('span', {}, `${fmtDate(ev.ts)}${ev.summary ? ' · ' + String(ev.summary).slice(0, 140) : ''}`));
        row.appendChild(b);
        feed.appendChild(row);
      }
      bodyEl.appendChild(feed);
    }
  } catch (err) {
    bodyEl.replaceChildren(el('div', { className: 'adm-form-err' }, err.message || 'Could not load work record.'));
  }
}

export async function loadWorkRecordsView() {
  try {
    const limit = 50;
    const data = await apiFetch(`/api/admin/work-records?${workRecordsFilterQuery({ limit, offset: _vs.wrOffset })}`);
    const records = data.records || [];
    _vs.wrTotal = Number(data.total || 0);
    const tbody = document.getElementById('wrBody');
    if (tbody) {
      tbody.replaceChildren();
      if (!records.length) {
        const tr = el('tr');
        tr.appendChild(el('td', { colspan: '9', className: 'adm-empty-cell' }, 'No work records match these filters.'));
        tbody.appendChild(tr);
      } else {
        for (const r of records) {
          const tr = el('tr');
          const sessTd = el('td');
          sessTd.appendChild(el('strong', {}, r.session_name || r.job_id));
          sessTd.appendChild(el('div', { className: 'adm-cell-sub' }, r.job_id));
          tr.append(
            el('td', {}, fmtDate(r.created_at)),
            el('td', {}, r.display_name || r.username || 'unassigned'),
            sessTd,
            el('td', {}, r.part_name || '—'),
            el('td', {}, r.event_type || 'build'),
            el('td', {}, `${r.engine || '—'} / ${r.kernel || 'solidcraft'}`),
            el('td', {}, el('span', { className: statusChipClass(r.status) }, (r.status || '—').replace('_', ' '))),
            el('td', { className: 'num adm-tok-total' }, fmtNum(r.total_tokens)),
            el('td', {}, el('button', { type: 'button', className: 'btn btn-sm', onclick: () => openWorkRecordDrawer(r.id) }, 'View')),
          );
          tbody.appendChild(tr);
        }
      }
    }
    renderPager(document.getElementById('wrPager'), _vs.wrOffset, limit, _vs.wrTotal, (next) => {
      _vs.wrOffset = next;
      loadWorkRecordsView();
    });
  } catch (err) {
    showBanner(err.message || 'Failed to load work records.', true);
  }
}
