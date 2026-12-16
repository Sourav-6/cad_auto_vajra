import { state } from './state.js';

export function appendLog(msg, type = 'muted') {
  const log = document.getElementById('terminalLog');
  if (!log) return;
  const div = document.createElement('div');
  div.className = 'log-' + type;
  const upper = String(msg || '').toUpperCase();
  const cat = (type === 'warning' || upper.includes('[ERROR]') || upper.includes('[REVIEW]') || upper.includes('[CODEX ERROR]') || upper.includes('[API ERROR]'))
    ? 'warn'
    : ((upper.includes('USAGE]') || upper.includes('TOKENS')) ? 'usage' : 'info');
  div.dataset.cat = cat;
  div.innerText = msg;
  if (state.consoleSearchQuery) {
    div.classList.toggle('is-search-hidden', !String(msg || '').toLowerCase().includes(state.consoleSearchQuery));
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

export function appendLogLink(msg, url, type = 'muted') {
  if (!url) return;
  const log = document.getElementById('terminalLog');
  const div = document.createElement('div');
  div.className = 'log-' + type;
  div.dataset.cat = type === 'warning' ? 'warn' : 'info';
  div.innerText = msg + ' ';
  const link = document.createElement('a');
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener';
  link.innerText = url;
  link.style.color = 'inherit';
  link.style.textDecoration = 'underline';
  const copyBtn = document.createElement('button');
  copyBtn.type = 'button';
  copyBtn.className = 'log-copy-btn';
  copyBtn.innerText = 'Copy';
  copyBtn.onclick = () => copyTextToClipboard(url, copyBtn);
  div.append(link, copyBtn);
  if (state.consoleSearchQuery) {
    const fullText = `${msg} ${url}`.toLowerCase();
    div.classList.toggle('is-search-hidden', !fullText.includes(state.consoleSearchQuery));
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

export function applyConsoleSearchFilter() {
  const log = document.getElementById('terminalLog');
  if (!log) return;
  const q = (state.consoleSearchQuery || '').trim().toLowerCase();
  Array.from(log.children).forEach(line => {
    line.classList.toggle('is-search-hidden', Boolean(q) && !String(line.textContent || '').toLowerCase().includes(q));
  });
}

export function toggleSearchExpand(wrapId, inputId, force) {
  const wrap = document.getElementById(wrapId);
  const input = document.getElementById(inputId);
  if (!wrap) return;
  const expand = typeof force === 'boolean' ? force : !wrap.classList.contains('is-expanded');
  wrap.classList.toggle('is-expanded', expand);
  if (expand && input) {
    setTimeout(() => input.focus(), 40);
  }
}

export function wireSearchExpandControl({ wrapId, inputId, onQuery }) {
  const wrap = document.getElementById(wrapId);
  const input = document.getElementById(inputId);
  if (!wrap || !input || wrap.dataset.wired) return;
  wrap.dataset.wired = '1';
  const syncHasQuery = () => wrap.classList.toggle('has-query', Boolean(input.value.trim()));
  input.addEventListener('input', () => {
    syncHasQuery();
    onQuery(input.value);
  });
  input.addEventListener('focus', () => wrap.classList.add('is-expanded'));
  input.addEventListener('blur', () => {
    if (!input.value.trim()) wrap.classList.remove('is-expanded');
  });
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.stopPropagation();
      if (input.value) {
        input.value = '';
        syncHasQuery();
        onQuery('');
      } else {
        wrap.classList.remove('is-expanded');
        input.blur();
      }
    }
  });
}

export function toggleConsoleSearch(force) {
  toggleSearchExpand('consoleSearchExpand', 'consoleSearchInput', force);
}

export function clearConsoleSearch() {
  const input = document.getElementById('consoleSearchInput');
  const wrap = document.getElementById('consoleSearchExpand');
  if (input) input.value = '';
  if (wrap) wrap.classList.remove('has-query');
  state.consoleSearchQuery = '';
  applyConsoleSearchFilter();
  if (input) input.focus();
}

export function triggerHandoffReveal(el) {
  if (!el) return;
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduced) return;
  el.classList.remove('is-handoff-in');
  void el.offsetWidth;
  el.classList.add('is-handoff-in');
  clearTimeout(el._handoffTimer);
  el._handoffTimer = setTimeout(() => el.classList.remove('is-handoff-in'), 260);
}

export function setConsoleFilter(filter, btn) {
  state.consoleFilter = filter || 'all';
  const log = document.getElementById('terminalLog');
  if (log) log.dataset.filter = state.consoleFilter;
  document.querySelectorAll('.console-filter-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.logfilter === state.consoleFilter);
  });
  syncConsoleFilterGlide(document.getElementById('consoleFilterGroup'), false);
}

export function toggleConsoleCollapse(force) {
  const wrap = document.getElementById('consoleWrap');
  const btn = document.getElementById('btnConsoleToggle');
  if (!wrap) return;
  const collapsed = typeof force === 'boolean' ? force : !wrap.classList.contains('is-collapsed');
  wrap.classList.toggle('is-collapsed', collapsed);
  if (btn) btn.innerText = collapsed ? 'Expand' : 'Collapse';
}

export function showToast(message, type = 'info', durationMs = 4200) {
  const deck = document.getElementById('toastDeck');
  if (!deck || !message) return;
  const item = document.createElement('div');
  item.className = `toast-item toast-${type === 'error' ? 'error' : (type === 'warning' ? 'warning' : (type === 'success' ? 'success' : 'info'))}`;
  const dot = document.createElement('span');
  dot.className = 'toast-dot';
  const msgEl = document.createElement('span');
  msgEl.className = 'toast-msg';
  msgEl.innerText = String(message);
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'toast-close';
  close.innerText = '×';
  close.setAttribute('aria-label', 'Dismiss notification');

  const record = { el: item, timer: null };
  const dismiss = () => {
    clearTimeout(record.timer);
    const idx = state._toastItems.indexOf(record);
    if (idx === -1) return;
    state._toastItems.splice(idx, 1);
    item.style.opacity = '0';
    item.style.transform = 'translateX(28px) scale(0.95)';
    setTimeout(() => item.remove(), 220);
    relayoutToasts(deck.matches(':hover'));
  };
  close.onclick = (e) => { e.stopPropagation(); dismiss(); };
  item.onclick = () => dismiss();
  let swipeStartX = 0;
  item.addEventListener('pointerdown', (e) => { swipeStartX = e.clientX; });
  item.addEventListener('pointerup', (e) => {
    if (swipeStartX && e.clientX - swipeStartX > 48) dismiss();
  });

  item.append(dot, msgEl, close);
  deck.appendChild(item);
  state._toastItems.unshift(record);
  while (state._toastItems.length > 4) {
    const oldest = state._toastItems.pop();
    if (oldest) {
      clearTimeout(oldest.timer);
      oldest.el.remove();
    }
  }
  relayoutToasts(deck.matches(':hover'));
  record.timer = setTimeout(dismiss, durationMs);
}

export function relayoutToasts(expanded = false) {
  let accY = 0;
  state._toastItems.forEach((rec, i) => {
    if (!expanded) {
      rec.el.style.setProperty('--toast-y', `${-i * 10}px`);
      rec.el.style.setProperty('--toast-scale', String(Math.max(0.84, 1 - i * 0.045)));
      rec.el.style.setProperty('--toast-opacity', String(Math.max(0.35, 1 - i * 0.16)));
    } else {
      rec.el.style.setProperty('--toast-y', `${-accY}px`);
      rec.el.style.setProperty('--toast-scale', '1');
      rec.el.style.setProperty('--toast-opacity', '1');
      accY += (rec.el.offsetHeight || 44) + 8;
    }
    rec.el.style.zIndex = String(100 - i);
  });
}

export function getCurrentTheme() {
  return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
}

export function applyTheme(theme, persist = true) {
  const normalized = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', normalized);
  if (persist) {
    try {
      localStorage.setItem('solidflow_theme', normalized);
    } catch (err) {}
  }
  const btn = document.getElementById('themeToggleBtn');
  const sun = document.getElementById('themeIconSun');
  const moon = document.getElementById('themeIconMoon');
  const label = document.getElementById('themeToggleLabel');
  const isDark = normalized === 'dark';
  if (sun) sun.style.display = isDark ? 'inline-block' : 'none';
  if (moon) moon.style.display = isDark ? 'none' : 'inline-block';
  if (label) label.textContent = isDark ? 'Light' : 'Dark';
  if (btn) {
    btn.setAttribute('aria-pressed', isDark ? 'true' : 'false');
    btn.title = isDark ? 'Switch to Light Mode' : 'Switch to Dark Mode';
  }
}

export function toggleTheme() {
  const next = getCurrentTheme() === 'dark' ? 'light' : 'dark';
  applyTheme(next, true);
  const activeGlyph = document.getElementById(next === 'dark' ? 'themeIconSun' : 'themeIconMoon');
  if (activeGlyph) {
    activeGlyph.classList.remove('theme-glyph-animate');
    void activeGlyph.offsetWidth;
    activeGlyph.classList.add('theme-glyph-animate');
  }
}

export function getVerifyPhase() {
  const el = document.getElementById('verifyPhaseToggle');
  if (el) return !!el.checked;
  try { return localStorage.getItem('solidflow.build.verify_phase') !== 'off'; } catch (e) { return true; }
}

export function setVerifyPhase(enabled, persist = true) {
  const prev = state.verifyPhaseEnabled;
  state.verifyPhaseEnabled = !!enabled;
  const el = document.getElementById('verifyPhaseToggle');
  if (el) el.checked = state.verifyPhaseEnabled;
  if (persist) {
    try { localStorage.setItem('solidflow.build.verify_phase', state.verifyPhaseEnabled ? 'on' : 'off'); } catch (e) {}
    const wrap = document.getElementById('verifySwitchLabel') || el?.closest?.('.verify-switch');
    const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (wrap && !reduced && prev !== state.verifyPhaseEnabled) {
      wrap.classList.remove('is-squashing-on', 'is-squashing-off');
      void wrap.offsetWidth;
      wrap.classList.add(state.verifyPhaseEnabled ? 'is-squashing-on' : 'is-squashing-off');
      clearTimeout(wrap._squashTimer);
      wrap._squashTimer = setTimeout(() => wrap.classList.remove('is-squashing-on', 'is-squashing-off'), 280);
      playTactileSound('segment');
    }
  }
}

export function initVerifyPhase() {
  let enabled = true;
  try { enabled = localStorage.getItem('solidflow.build.verify_phase') !== 'off'; } catch (e) { enabled = true; }
  setVerifyPhase(enabled, false);
}

export function loadSfxPreference() {
  try {
    state.sfxEnabled = localStorage.getItem('solidflow.audio.sfx') !== 'off';
  } catch (e) {
    state.sfxEnabled = true;
  }
  const btn = document.getElementById('sfxToggleBtn');
  const onIcon = document.getElementById('sfxIconOn');
  const offIcon = document.getElementById('sfxIconMuted');
  const lbl = document.getElementById('sfxToggleLabel');
  if (onIcon) onIcon.style.display = state.sfxEnabled ? 'inline-block' : 'none';
  if (offIcon) offIcon.style.display = state.sfxEnabled ? 'none' : 'inline-block';
  if (lbl) lbl.innerText = state.sfxEnabled ? 'SFX' : 'Muted';
  if (btn) {
    btn.setAttribute('aria-pressed', state.sfxEnabled ? 'true' : 'false');
    btn.title = state.sfxEnabled ? 'Mute tactile audio feedback' : 'Enable tactile audio feedback';
  }
}

export function toggleSfx() {
  state.sfxEnabled = !state.sfxEnabled;
  try { localStorage.setItem('solidflow.audio.sfx', state.sfxEnabled ? 'on' : 'off'); } catch (e) {}
  loadSfxPreference();
  if (state.sfxEnabled) playTactileSound('segment');
}

export function playTactileSound(kind = 'click') {
  if (!state.sfxEnabled) return;
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return;
  try {
    if (!state.sfxCtx) state.sfxCtx = new AC();
    if (state.sfxCtx.state === 'suspended') state.sfxCtx.resume().catch(() => {});
    const now = state.sfxCtx.currentTime;
    const tone = (fStart, fEnd, dur, gainPeak, delay = 0) => {
      const osc = state.sfxCtx.createOscillator();
      const gain = state.sfxCtx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(fStart, now + delay);
      osc.frequency.exponentialRampToValueAtTime(Math.max(40, fEnd), now + delay + dur);
      gain.gain.setValueAtTime(0.0001, now + delay);
      gain.gain.linearRampToValueAtTime(gainPeak, now + delay + 0.002);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + delay + dur);
      osc.connect(gain);
      gain.connect(state.sfxCtx.destination);
      osc.start(now + delay);
      osc.stop(now + delay + dur + 0.01);
    };
    if (kind === 'segment') {
      tone(760, 320, 0.014, 0.022);
    } else if (kind === 'fit') {
      tone(430, 660, 0.024, 0.022);
    } else if (kind === 'success') {
      tone(523.25, 523.25, 0.09, 0.026, 0);
      tone(659.25, 659.25, 0.13, 0.028, 0.065);
    } else if (kind === 'warn') {
      tone(240, 175, 0.055, 0.026, 0);
      tone(195, 145, 0.065, 0.024, 0.075);
    } else {
      tone(520, 210, 0.012, 0.024);
    }
  } catch (e) {}
}

function glideHorizontalBar(container, pillClass, activeSelector, instant = false, prepend = true, initialRect = null) {
  if (!container) return;
  let pill = container.querySelector(`.${pillClass}`);
  if (!pill) {
    pill = document.createElement('span');
    pill.className = pillClass;
    pill.setAttribute('aria-hidden', 'true');
    if (prepend && typeof container.prepend === 'function') {
      container.prepend(pill);
    } else if (typeof container.appendChild === 'function') {
      container.appendChild(pill);
    }
  }
  const active = container.querySelector(activeSelector);
  if (!active || active.offsetWidth <= 0) {
    container.classList.remove('pill-ready');
    return;
  }
  const nextLeft = active.offsetLeft;
  const nextWidth = active.offsetWidth;
  const firstReveal = !container.classList.contains('pill-ready') && !initialRect;
  const startRect = initialRect || (typeof pill._glideLeft === 'number' ? { left: pill._glideLeft, width: pill._glideWidth } : null);

  if (instant || firstReveal) {
    pill.style.transition = 'none';
    pill.style.width = `${nextWidth}px`;
    pill.style.transform = `translateX(${nextLeft}px)`;
    container.classList.add('pill-ready');
    void pill.offsetWidth;
    pill.style.transition = '';
  } else if (initialRect) {
    pill.style.transition = 'none';
    pill.style.width = `${initialRect.width}px`;
    pill.style.transform = `translateX(${initialRect.left}px)`;
    container.classList.add('pill-ready');
    void pill.offsetWidth;
    pill.style.transition = '';
    pill.style.width = `${nextWidth}px`;
    pill.style.transform = `translateX(${nextLeft}px)`;
  } else {
    pill.style.width = `${nextWidth}px`;
    pill.style.transform = `translateX(${nextLeft}px)`;
    container.classList.add('pill-ready');
  }

  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (!instant && !reduced && startRect && Math.abs(nextLeft - startRect.left) > 6) {
    pill.classList.remove('is-gliding');
    void pill.offsetWidth;
    pill.classList.add('is-gliding');
    clearTimeout(pill._glideTimer);
    pill._glideTimer = setTimeout(() => pill.classList.remove('is-gliding'), 190);
  }
  pill._glideLeft = nextLeft;
  pill._glideWidth = nextWidth;
  container._lastGlideRect = { left: nextLeft, width: nextWidth };
}

export function syncSegmentGlide(container, instant = false) {
  glideHorizontalBar(container, 'seg-glide-pill', '.segment-btn.active', instant, true);
}

export function syncTabGlide(tabBar, instant = false) {
  glideHorizontalBar(tabBar, 'tab-glide-bar', '.tab-btn.active', instant, false);
}

export function syncSessionGlide(tabsEl, instant = false, prevRect = null) {
  glideHorizontalBar(tabsEl, 'session-glide-bar', '.session-tab.active', instant, false, prevRect);
}

export function syncConsoleFilterGlide(groupEl, instant = false) {
  glideHorizontalBar(groupEl, 'console-filter-pill', '.console-filter-btn.active', instant, true);
}

export function syncPresetGlide(gridEl, instant = false) {
  if (!gridEl) return;
  let pill = gridEl.querySelector('.preset-glide-pill');
  if (!pill) {
    pill = document.createElement('span');
    pill.className = 'preset-glide-pill';
    pill.setAttribute('aria-hidden', 'true');
    if (typeof gridEl.prepend === 'function') gridEl.prepend(pill);
  }
  const active = gridEl.querySelector('.chip-btn.active');
  if (!active || active.offsetWidth <= 0) {
    gridEl.classList.remove('pill-ready');
    return;
  }
  const firstReveal = !gridEl.classList.contains('pill-ready');
  const nextX = active.offsetLeft;
  const nextY = active.offsetTop;
  if (instant || firstReveal) pill.style.transition = 'none';
  pill.style.width = `${active.offsetWidth}px`;
  pill.style.height = `${active.offsetHeight}px`;
  pill.style.transform = `translate(${nextX}px, ${nextY}px)`;
  gridEl.classList.add('pill-ready');
  if (instant || firstReveal) {
    void pill.offsetWidth;
    pill.style.transition = '';
  } else {
    const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (!reduced && typeof pill._glideX === 'number' && (Math.abs(nextX - pill._glideX) > 6 || Math.abs(nextY - pill._glideY) > 6)) {
      pill.classList.remove('is-gliding');
      void pill.offsetWidth;
      pill.classList.add('is-gliding');
      clearTimeout(pill._glideTimer);
      pill._glideTimer = setTimeout(() => pill.classList.remove('is-gliding'), 190);
    }
  }
  pill._glideX = nextX;
  pill._glideY = nextY;
}

export function updateAllGlideIndicators(instant = false) {
  document.querySelectorAll('.segmented').forEach(seg => syncSegmentGlide(seg, instant));
  document.querySelectorAll('.tab-bar').forEach(tb => syncTabGlide(tb, instant));
  const sessionTabs = document.getElementById('sessionTabs');
  if (sessionTabs) syncSessionGlide(sessionTabs, instant);
  const consoleGroup = document.getElementById('consoleFilterGroup');
  if (consoleGroup) syncConsoleFilterGlide(consoleGroup, instant);
  const presetGrid = document.getElementById('presetChipsGrid');
  if (presetGrid) syncPresetGlide(presetGrid, instant);
}

export function withViewTransition(fn, useTransition = true) {
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (useTransition && !reduced && typeof document.startViewTransition === 'function') {
    try {
      document.startViewTransition(() => fn());
      return;
    } catch (e) {}
  }
  fn();
}

export function initInteractiveFeedback() {
  const selector = '.btn, .sys-status-btn, .tab-btn, .segment-btn, .chip-btn, .callout-chip, .console-filter-btn, .cmdk-item, .session-tab, .session-close, .session-output, .console-clear, .att-remove, .dropzone, .attachment-card, .session-history-item';
  const toggleSelector = '.theme-toggle-btn, #btnLoupeToggle, #sysStatusBtn, #btnSessionHistory, #btnCodexParams, #btnConsoleToggle, .console-filter-btn, .chip-btn, .model-select-trigger, .model-combobox-toggle';
  const prefersReducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const finePointer = window.matchMedia && window.matchMedia('(hover: hover) and (pointer: fine)').matches;

  function triggerClassPulse(el, className, durationMs = 240) {
    if (!el || prefersReducedMotion) return;
    el.classList.remove(className);
    void el.offsetWidth;
    el.classList.add(className);
    clearTimeout(el._settleTimer);
    el._settleTimer = setTimeout(() => el.classList.remove(className), durationMs);
  }

  function resetMagnet(el) {
    if (!el) return;
    el.classList.remove('is-magnet-active');
    el.style.setProperty('--mag-x', '0px');
    el.style.setProperty('--mag-y', '0px');
    el.style.setProperty('--mag-inner-x', '0px');
    el.style.setProperty('--mag-inner-y', '0px');
  }

  let activeMagnetEl = null;

  document.addEventListener('pointerdown', (event) => {
    if (event.button !== undefined && event.button !== 0) return;
    if (activeMagnetEl) {
      resetMagnet(activeMagnetEl);
      activeMagnetEl = null;
    }
    const segBtn = event.target && event.target.closest ? event.target.closest('.segment-btn') : null;
    if (segBtn && !segBtn.disabled) {
      const segPill = segBtn.closest('.segmented')?.querySelector('.seg-glide-pill');
      if (segPill) segPill.classList.add('is-pressing');
    }
    const target = event.target && event.target.closest ? event.target.closest(selector) : null;
    if (!target || target.disabled || target.classList.contains('is-disabled')) return;
    if (event.target.closest('input[type="checkbox"]')) return;
    const isSwitch = target.matches('.segment-btn, .tab-btn, .chip-btn, .session-tab, .console-filter-btn');
    playTactileSound(isSwitch ? 'segment' : 'click');
    if (prefersReducedMotion) return;

    const rect = target.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const size = Math.max(rect.width, rect.height) * 2.05;
    const ripple = document.createElement('span');
    ripple.className = 'ui-ripple';
    ripple.style.width = `${size}px`;
    ripple.style.height = `${size}px`;
    ripple.style.left = `${event.clientX - rect.left}px`;
    ripple.style.top = `${event.clientY - rect.top}px`;
    target.appendChild(ripple);
    const cleanup = () => ripple.remove();
    ripple.addEventListener('animationend', cleanup, { once: true });
    setTimeout(cleanup, 460);
  });

  const releasePressingPills = () => {
    document.querySelectorAll('.seg-glide-pill.is-pressing').forEach(p => p.classList.remove('is-pressing'));
  };
  document.addEventListener('pointerup', releasePressingPills, { passive: true });
  document.addEventListener('pointercancel', releasePressingPills, { passive: true });

  document.addEventListener('click', (event) => {
    if (event.detail === 0) return;
    const target = event.target && event.target.closest ? event.target.closest(selector) : null;
    if (!target || target.disabled || target.classList.contains('is-disabled')) return;
    if (event.target.closest('input[type="checkbox"]')) return;
    if (target.matches(toggleSelector)) {
      target.classList.remove('is-clicked');
      triggerClassPulse(target, 'is-toggle-squash', 250);
    } else {
      triggerClassPulse(target, 'is-clicked', 210);
    }
  });

  if (finePointer && !prefersReducedMotion) {
    document.addEventListener('pointermove', (event) => {
      const btn = event.target && event.target.closest ? event.target.closest('.btn-magnetic') : null;
      if (activeMagnetEl && activeMagnetEl !== btn) {
        resetMagnet(activeMagnetEl);
        activeMagnetEl = null;
      }
      if (!btn || btn.disabled || btn.classList.contains('is-disabled')) return;
      const rect = btn.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const relX = (event.clientX - (rect.left + rect.width / 2)) / (rect.width / 2);
      const relY = (event.clientY - (rect.top + rect.height / 2)) / (rect.height / 2);
      const maxX = Math.min(6.5, rect.width * 0.08);
      const maxY = Math.min(4.5, rect.height * 0.14);
      const pullX = Math.max(-1, Math.min(1, relX)) * maxX;
      const pullY = Math.max(-1, Math.min(1, relY)) * maxY;
      btn.classList.add('is-magnet-active');
      btn.style.setProperty('--mag-x', `${pullX.toFixed(2)}px`);
      btn.style.setProperty('--mag-y', `${pullY.toFixed(2)}px`);
      btn.style.setProperty('--mag-inner-x', `${(pullX * 0.38).toFixed(2)}px`);
      btn.style.setProperty('--mag-inner-y', `${(pullY * 0.38).toFixed(2)}px`);
      activeMagnetEl = btn;
    }, { passive: true });

    window.addEventListener('blur', () => {
      if (activeMagnetEl) {
        resetMagnet(activeMagnetEl);
        activeMagnetEl = null;
      }
    });
  }
}

export function copyTextToClipboard(text, feedbackEl = null) {
  if (!text) return;
  const done = () => {
    if (feedbackEl) {
      const prev = feedbackEl.innerText;
      feedbackEl.innerText = 'Copied!';
      setTimeout(() => { feedbackEl.innerText = prev; }, 1100);
    }
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(() => {});
  }
}

export function copyMetricVolume() {
  const el = document.getElementById('metricVolume');
  if (!el) return;
  const val = el.innerText.trim();
  if (!val || val === '—') return;
  copyTextToClipboard(val, el);
  showToast(`Copied volume: ${val}`, 'info', 2000);
}
