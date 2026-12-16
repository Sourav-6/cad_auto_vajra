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
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
}

export function setConsoleFilter(filter, btn) {
  state.consoleFilter = filter || 'all';
  const log = document.getElementById('terminalLog');
  if (log) log.dataset.filter = state.consoleFilter;
  document.querySelectorAll('.console-filter-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.logfilter === state.consoleFilter);
  });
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
  state.verifyPhaseEnabled = !!enabled;
  const el = document.getElementById('verifyPhaseToggle');
  if (el) el.checked = state.verifyPhaseEnabled;
  if (persist) {
    try { localStorage.setItem('solidflow.build.verify_phase', state.verifyPhaseEnabled ? 'on' : 'off'); } catch (e) {}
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

export function syncSegmentGlide(container, instant = false) {
  if (!container) return;
  let pill = container.querySelector('.seg-glide-pill');
  if (!pill) {
    pill = document.createElement('span');
    pill.className = 'seg-glide-pill';
    pill.setAttribute('aria-hidden', 'true');
    container.prepend(pill);
  }
  const active = container.querySelector('.segment-btn.active');
  if (!active || active.offsetWidth <= 0) {
    container.classList.remove('pill-ready');
    return;
  }
  const firstReveal = !container.classList.contains('pill-ready');
  if (instant || firstReveal) pill.style.transition = 'none';
  pill.style.width = `${active.offsetWidth}px`;
  pill.style.transform = `translateX(${active.offsetLeft}px)`;
  container.classList.add('pill-ready');
  if (instant || firstReveal) {
    void pill.offsetWidth;
    pill.style.transition = '';
  }
}

export function syncTabGlide(tabBar, instant = false) {
  if (!tabBar) return;
  let bar = tabBar.querySelector('.tab-glide-bar');
  if (!bar) {
    bar = document.createElement('span');
    bar.className = 'tab-glide-bar';
    bar.setAttribute('aria-hidden', 'true');
    tabBar.appendChild(bar);
  }
  const active = tabBar.querySelector('.tab-btn.active');
  if (!active || active.offsetWidth <= 0) {
    tabBar.classList.remove('pill-ready');
    return;
  }
  const firstReveal = !tabBar.classList.contains('pill-ready');
  if (instant || firstReveal) bar.style.transition = 'none';
  bar.style.width = `${active.offsetWidth}px`;
  bar.style.transform = `translateX(${active.offsetLeft}px)`;
  tabBar.classList.add('pill-ready');
  if (instant || firstReveal) {
    void bar.offsetWidth;
    bar.style.transition = '';
  }
}

export function updateAllGlideIndicators(instant = false) {
  document.querySelectorAll('.segmented').forEach(seg => syncSegmentGlide(seg, instant));
  document.querySelectorAll('.tab-bar').forEach(tb => syncTabGlide(tb, instant));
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
  const prefersReducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function triggerSettle(el) {
    if (!el || prefersReducedMotion) return;
    el.classList.remove('is-clicked');
    void el.offsetWidth;
    el.classList.add('is-clicked');
    clearTimeout(el._settleTimer);
    el._settleTimer = setTimeout(() => el.classList.remove('is-clicked'), 210);
  }

  document.addEventListener('pointerdown', (event) => {
    if (event.button !== undefined && event.button !== 0) return;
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

  document.addEventListener('click', (event) => {
    if (event.detail === 0) return;
    const target = event.target && event.target.closest ? event.target.closest(selector) : null;
    if (!target || target.disabled || target.classList.contains('is-disabled')) return;
    if (event.target.closest('input[type="checkbox"]')) return;
    triggerSettle(target);
  });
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
