/* Authentication overlay (Sign In / Sign Up / Admin Setup) and role-based routing. */

import { state } from './state.js';

let _authMode = 'login';
let _onAuthed = null;
let _needsSetup = false;

function _stayOnWorkbench() {
  try {
    return new URLSearchParams(window.location.search).get('stay') === 'workbench';
  } catch (e) {
    return false;
  }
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
  const submitBtn = document.getElementById('authSubmitBtn');
  const tabsWrap = document.getElementById('authModeTabs');
  const tabLogin = document.getElementById('authTabLogin');
  const tabReg = document.getElementById('authTabRegister');
  const setupBanner = document.getElementById('authSetupBanner');

  if (mode === 'setup') {
    if (tabsWrap) tabsWrap.hidden = true;
    if (setupBanner) setupBanner.hidden = false;
    if (nameWrap) nameWrap.hidden = false;
    if (titleEl) titleEl.textContent = 'Create Admin Account';
    if (subEl) subEl.textContent = 'First-time setup · secured by Appwrite Auth';
    if (submitBtn) submitBtn.textContent = 'Create Admin & Enter';
    return;
  }

  if (tabsWrap) tabsWrap.hidden = false;
  if (setupBanner) setupBanner.hidden = true;
  const isReg = mode === 'register';
  if (tabLogin) tabLogin.classList.toggle('is-active', !isReg);
  if (tabReg) tabReg.classList.toggle('is-active', isReg);
  if (nameWrap) nameWrap.hidden = !isReg;
  if (titleEl) titleEl.textContent = isReg ? 'Create Account' : 'Sign In';
  if (subEl) subEl.textContent = isReg
    ? 'Register with Appwrite Auth to save sessions and models'
    : 'Sign in with your Appwrite account';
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
    const input = document.getElementById('authEmail');
    if (input) setTimeout(() => input.focus(), 40);
  }
}

export async function initAuth(onAuthenticated) {
  _onAuthed = onAuthenticated;
  try {
    const res = await fetch('/api/auth/status', { credentials: 'same-origin' });
    const data = await res.json();
    _needsSetup = Boolean(data.needs_setup);
    if (data.configured === false) {
      setAuthMode('login');
      setAuthError('Appwrite Auth is not configured. Set APPWRITE_PROJECT_ID in .env and restart the server.');
      showAuthOverlay(true);
      return;
    }
    if (data.authenticated && data.user) {
      if (data.user.role === 'admin' && !_stayOnWorkbench()) {
        window.location.replace('/admin');
        return;
      }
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
  const email = (document.getElementById('authEmail')?.value || '').trim();
  const password = document.getElementById('authPassword')?.value || '';
  const displayName = (document.getElementById('authDisplayName')?.value || '').trim();
  const submitBtn = document.getElementById('authSubmitBtn');
  if (!email || !password) {
    setAuthError('Email and password are required.');
    return;
  }
  const endpoint = _authMode === 'setup'
    ? '/api/auth/setup'
    : (_authMode === 'register' ? '/api/auth/register' : '/api/auth/login');
  const body = _authMode === 'login'
    ? { email, password }
    : { email, password, display_name: displayName };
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
    const pwInput = document.getElementById('authPassword');
    if (pwInput) pwInput.value = '';
    if (data.user && data.user.role === 'admin' && !_stayOnWorkbench()) {
      window.location.assign('/admin');
      return;
    }
    state.currentUser = data.user;
    _needsSetup = false;
    renderHeaderUser(data.user);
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
  window.location.assign('/');
}
