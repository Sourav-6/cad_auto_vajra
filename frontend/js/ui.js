import { studioActions, state } from './state.js';
import { getCurrentTheme, setConsoleFilter, toggleConsoleCollapse, toggleSfx, toggleTheme, updateAllGlideIndicators } from './feedback.js';
import { closeStageContextMenu, resetZoom, setViewportMode, toggleLoupe, zoom } from './viewport.js';
import { navSheet } from './attachments.js';
import { applyClarification } from './clarification.js';
import { closeModelPicker, setEngine, toggleSysStatusPopover } from './engines.js';
import { activateSession, approveReview, startNewSession, toggleSessionHistory } from './sessions.js';
import { stopBuild, triggerBuild } from './builds.js';

export function switchInspectorTab(tabName) {
  const mapping = {
    analysis: ['tabBtnAnalysis', 'panelAnalysis'],
    specs: ['tabBtnSpecs', 'panelSpecs'],
    script: ['tabBtnScript', 'panelScript']
  };
  Object.entries(mapping).forEach(([key, [btnId, panelId]]) => {
    document.getElementById(btnId).classList.toggle('active', key === tabName);
    document.getElementById(panelId).classList.toggle('active', key === tabName);
  });
  requestAnimationFrame(() => updateAllGlideIndicators(false));
}

export function initResizableLayout() {
  const root = document.documentElement;
  try {
    const sw = localStorage.getItem('solidflow.layout.sidebar_w');
    const hw = localStorage.getItem('solidflow.layout.history_w');
    const vh = localStorage.getItem('solidflow.layout.viewport_h');
    const ch = localStorage.getItem('solidflow.layout.console_h');
    if (sw) root.style.setProperty('--sidebar-w', `${Math.min(560, Math.max(270, Number(sw)))}px`);
    if (hw) root.style.setProperty('--history-rail-w', `${Math.min(760, Math.max(280, Number(hw)))}px`);
    if (vh) root.style.setProperty('--viewport-h', `${Math.min(820, Math.max(260, Number(vh)))}px`);
    if (ch) root.style.setProperty('--console-h', `${Math.min(500, Math.max(80, Number(ch)))}px`);
  } catch (e) {}

  const bindDrag = (el, onMove, onReset) => {
    if (!el) return;
    el.addEventListener('dblclick', onReset);
    el.addEventListener('mousedown', (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      el.classList.add('is-dragging');
      document.body.classList.add('is-resizing-layout');
      const moveHandler = (mv) => onMove(mv);
      const upHandler = () => {
        el.classList.remove('is-dragging');
        document.body.classList.remove('is-resizing-layout');
        window.removeEventListener('mousemove', moveHandler);
        window.removeEventListener('mouseup', upHandler);
      };
      window.addEventListener('mousemove', moveHandler);
      window.addEventListener('mouseup', upHandler);
    });
  };

  const col = document.getElementById('colSplitter');
  bindDrag(col, (mv) => {
    const mainRect = document.querySelector('main')?.getBoundingClientRect();
    if (!mainRect) return;
    const w = Math.round(Math.min(560, Math.max(270, mv.clientX - mainRect.left - 24)));
    root.style.setProperty('--sidebar-w', `${w}px`);
    try { localStorage.setItem('solidflow.layout.sidebar_w', String(w)); } catch (e) {}
  }, () => {
    root.style.setProperty('--sidebar-w', '360px');
    try { localStorage.removeItem('solidflow.layout.sidebar_w'); } catch (e) {}
  });

  const rightCol = document.getElementById('rightColSplitter');
  bindDrag(rightCol, (mv) => {
    const maxW = Math.min(760, Math.max(360, Math.round(window.innerWidth - 48)));
    const w = Math.round(Math.min(maxW, Math.max(320, window.innerWidth - 12 - mv.clientX)));
    root.style.setProperty('--history-rail-w', `${w}px`);
    try {
      localStorage.setItem('solidflow.layout.history_w', String(w));
      localStorage.setItem('solidflow.layout.history_wide', w >= 500 ? '1' : '0');
    } catch (e) {}
  }, () => {
    root.style.setProperty('--history-rail-w', '350px');
    try {
      localStorage.removeItem('solidflow.layout.history_w');
      localStorage.setItem('solidflow.layout.history_wide', '0');
    } catch (e) {}
    document.getElementById('historyRail')?.classList.remove('is-rail-wide');
  });

  const vSplit = document.getElementById('viewportSplitter');
  bindDrag(vSplit, (mv) => {
    const cardRect = document.getElementById('viewportCard')?.getBoundingClientRect();
    if (!cardRect) return;
    const h = Math.round(Math.min(820, Math.max(260, mv.clientY - cardRect.top)));
    root.style.setProperty('--viewport-h', `${h}px`);
    try { localStorage.setItem('solidflow.layout.viewport_h', String(h)); } catch (e) {}
  }, () => {
    root.style.setProperty('--viewport-h', '460px');
    try { localStorage.removeItem('solidflow.layout.viewport_h'); } catch (e) {}
  });

  const cSplit = document.getElementById('consoleSplitter');
  bindDrag(cSplit, (mv) => {
    const term = document.getElementById('terminalLog');
    if (!term) return;
    const rect = term.getBoundingClientRect();
    const delta = rect.top - mv.clientY;
    const currentH = rect.height || 170;
    const h = Math.round(Math.min(500, Math.max(90, currentH + delta)));
    root.style.setProperty('--console-h', `${h}px`);
    try { localStorage.setItem('solidflow.layout.console_h', String(h)); } catch (e) {}
  }, () => {
    root.style.setProperty('--console-h', '170px');
    try { localStorage.removeItem('solidflow.layout.console_h'); } catch (e) {}
  });
}

export function getCommandPaletteItems() {
  const items = [
    { group: 'Build', label: state.activeBuildId ? 'Stop Active Build' : 'Build / Continue Current Model', kbd: 'Ctrl+Enter', run: () => (state.activeBuildId ? stopBuild() : triggerBuild()) },
    { group: 'Session', label: 'New Build Session', kbd: '+ New', run: () => startNewSession({ askName: true }) },
    { group: 'Theme', label: getCurrentTheme() === 'dark' ? 'Switch to Light Mode (Pearl · Python Green · Violet Velvet)' : 'Switch to Dark Mode (Black · White · Lime)', run: () => toggleTheme() },
    { group: 'Audio', label: state.sfxEnabled ? 'Mute Tactile Micro-Clicks (SFX)' : 'Enable Tactile Micro-Clicks (SFX)', run: () => toggleSfx() },
    { group: 'Viewport', label: 'View: 2D Drawing Only', kbd: '1', run: () => setViewportMode('2d') },
    { group: 'Viewport', label: 'View: 3D SolidCraft Render Only', kbd: '2', run: () => setViewportMode('3d') },
    { group: 'Viewport', label: 'View: Split 2D / 3D Side-by-Side', kbd: '3', run: () => setViewportMode('split') },
    { group: 'Viewport', label: 'View: Wipe & Onion Compare Slider', kbd: '4', run: () => setViewportMode('wipe') },
    { group: 'Viewport', label: state.loupeEnabled ? 'Disable Optical Loupe Magnifier' : 'Enable Optical Loupe Magnifier', kbd: 'L', run: () => toggleLoupe() },
    { group: 'Viewport', label: 'Fit Drawing to Viewport', kbd: 'F', run: () => resetZoom() },
    { group: 'Engine', label: 'Switch Engine -> Blueprint', run: () => setEngine('local', document.querySelector('[data-engine="local"]')) },
    { group: 'Engine', label: 'Switch Engine -> Codex ACP', run: () => setEngine('codex', document.querySelector('[data-engine="codex"]')) },
    { group: 'Engine', label: 'Switch Engine -> API', run: () => setEngine('api', document.querySelector('[data-engine="api"]')) },
    { group: 'Inspector', label: 'Open Analysis Tab', run: () => switchInspectorTab('analysis') },
    { group: 'Inspector', label: 'Open Specifications Tab', run: () => switchInspectorTab('specs') },
    { group: 'Inspector', label: 'Open Script & Bridge Tab', run: () => switchInspectorTab('script') },
    { group: 'Console', label: 'Filter Console -> Warnings & Errors', run: () => setConsoleFilter('warn') },
    { group: 'Console', label: 'Filter Console -> All Logs', run: () => setConsoleFilter('all') },
    { group: 'Console', label: 'Toggle Console Collapse', run: () => toggleConsoleCollapse() },
    { group: 'History', label: 'Toggle Session Chat & Checkpoints Panel', kbd: 'Alt+H', run: () => studioActions.toggleHistoryRail?.() },
    { group: 'History', label: 'Toggle Verification & Measurements Analytics Dashboard', run: () => studioActions.toggleAnalyticsPanel?.() },
    { group: 'Analytics', label: 'View Verification Logs (Full Height)', run: () => { studioActions.toggleAnalyticsPanel?.(true); studioActions.setAnalyticsView?.('verification'); } },
    { group: 'Analytics', label: 'View Measurements Log (Full Height)', run: () => { studioActions.toggleAnalyticsPanel?.(true); studioActions.setAnalyticsView?.('measurements'); } },
    { group: 'Analytics', label: 'View All Analytics Sections', run: () => { studioActions.toggleAnalyticsPanel?.(true); studioActions.setAnalyticsView?.('all'); } },
    { group: 'Analytics', label: 'Download Measurement Analytics Report (B&W PDF)', run: () => studioActions.downloadMeasurementAnalyticsPdf?.() },
    { group: 'Files', label: 'Open Output Folder', run: () => openOutputDirectory() },
  ];
  const approveBtn = document.getElementById('btnApproveReview');
  if (approveBtn && approveBtn.style.display !== 'none') {
    items.unshift({ group: 'Review', label: 'Approve Review & Mark Completed', run: () => approveReview() });
  }
  state.sessions.slice(0, 10).forEach(s => {
    items.push({
      group: 'Session',
      label: `Switch to "${s.title || s.name || s.id}" (${s.status})`,
      run: () => activateSession(s.id)
    });
  });
  return items;
}

export function renderCommandPalette(query = '') {
  const listEl = document.getElementById('cmdkList');
  if (!listEl) return;
  const q = (query || '').trim().toLowerCase();
  const all = getCommandPaletteItems();
  const filtered = q
    ? all.filter(i => i.label.toLowerCase().includes(q) || i.group.toLowerCase().includes(q))
    : all;
  if (state.cmdkSelectedIndex >= filtered.length) state.cmdkSelectedIndex = Math.max(0, filtered.length - 1);
  listEl._filteredItems = filtered;
  listEl.innerHTML = '';
  if (!filtered.length) {
    const empty = document.createElement('div');
    empty.style.cssText = 'padding:12px; font-size:12px; color:var(--ink-muted);';
    empty.innerText = 'No matching commands.';
    listEl.appendChild(empty);
    return;
  }
  filtered.forEach((item, idx) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'cmdk-item' + (idx === state.cmdkSelectedIndex ? ' is-selected' : '');
    const left = document.createElement('span');
    const grp = document.createElement('span');
    grp.className = 'cmdk-item-group';
    grp.innerText = item.group;
    left.append(grp, document.createTextNode(item.label));
    btn.appendChild(left);
    if (item.kbd) {
      const kbd = document.createElement('span');
      kbd.className = 'kbd-chip';
      kbd.innerText = item.kbd;
      btn.appendChild(kbd);
    }
    btn.onclick = () => {
      closeCommandPalette();
      item.run();
    };
    listEl.appendChild(btn);
  });
}

export function openCommandPalette() {
  const backdrop = document.getElementById('cmdPalette');
  const input = document.getElementById('cmdkInput');
  if (!backdrop) return;
  state.cmdkSelectedIndex = 0;
  backdrop.classList.add('open');
  renderCommandPalette('');
  if (input) {
    input.value = '';
    setTimeout(() => input.focus(), 20);
  }
}

export function closeCommandPalette() {
  const backdrop = document.getElementById('cmdPalette');
  if (backdrop) backdrop.classList.remove('open');
}

export function initCommandPaletteAndHotkeys() {
  const backdrop = document.getElementById('cmdPalette');
  const input = document.getElementById('cmdkInput');
  const listEl = document.getElementById('cmdkList');
  if (backdrop) {
    backdrop.addEventListener('click', (event) => {
      if (event.target === backdrop) closeCommandPalette();
    });
  }
  if (input) {
    input.addEventListener('input', () => {
      state.cmdkSelectedIndex = 0;
      renderCommandPalette(input.value);
    });
    input.addEventListener('keydown', (event) => {
      const items = listEl?._filteredItems || [];
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        state.cmdkSelectedIndex = items.length ? (state.cmdkSelectedIndex + 1) % items.length : 0;
        renderCommandPalette(input.value);
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        state.cmdkSelectedIndex = items.length ? (state.cmdkSelectedIndex - 1 + items.length) % items.length : 0;
        renderCommandPalette(input.value);
      } else if (event.key === 'Enter' && items[state.cmdkSelectedIndex]) {
        event.preventDefault();
        const chosen = items[state.cmdkSelectedIndex];
        closeCommandPalette();
        chosen.run();
      } else if (event.key === 'Escape') {
        event.preventDefault();
        closeCommandPalette();
      }
    });
  }

  document.addEventListener('keydown', (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      const isOpen = backdrop && backdrop.classList.contains('open');
      if (isOpen) closeCommandPalette();
      else openCommandPalette();
      return;
    }
    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
      event.preventDefault();
      if (document.getElementById('clarificationModal')?.classList.contains('open')) {
        applyClarification(true);
      } else if (!state.activeBuildId) {
        triggerBuild();
      }
      return;
    }
    if (event.altKey && event.key.toLowerCase() === 'h' && !event.ctrlKey && !event.metaKey) {
      event.preventDefault();
      studioActions.toggleHistoryRail?.();
      return;
    }
    if (event.key === 'Escape') {
      const hadOverlay = Boolean(
        document.getElementById('cmdPalette')?.classList.contains('open')
        || !document.getElementById('stageContextMenu')?.hidden
        || !document.getElementById('modelPickerPopover')?.hidden
      );
      closeCommandPalette();
      closeStageContextMenu();
      toggleSysStatusPopover(false);
      toggleSessionHistory(false);
      closeModelPicker();
      if (state.loupeEnabled) toggleLoupe(false);
      const activeTag = (document.activeElement && document.activeElement.tagName || '').toLowerCase();
      if (!hadOverlay && state.historyRailOpen && activeTag !== 'textarea' && activeTag !== 'input') {
        studioActions.toggleHistoryRail?.(false);
      }
      return;
    }
    const tag = (event.target && event.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || event.target?.isContentEditable) return;

    if (event.key.toLowerCase() === 'l' && !event.repeat && !event.ctrlKey && !event.metaKey) {
      state.loupeKeyDownAt = performance.now();
      state.loupeWasEnabledOnKeyDown = state.loupeEnabled;
      if (!state.loupeEnabled) toggleLoupe(true);
    } else if (event.key.toLowerCase() === 'f' || event.key === '0') {
      resetZoom();
    } else if (event.key === '[') {
      navSheet(-1);
    } else if (event.key === ']') {
      navSheet(1);
    } else if (event.key === '=' || event.key === '+') {
      zoom(1.16);
    } else if (event.key === '-') {
      zoom(0.86);
    } else if (event.key === '1') {
      setViewportMode('2d');
    } else if (event.key === '2') {
      setViewportMode('3d');
    } else if (event.key === '3') {
      setViewportMode('split');
    } else if (event.key === '4') {
      setViewportMode('wipe');
    }
  });

  document.addEventListener('keyup', (event) => {
    if (event.key.toLowerCase() === 'l' && state.loupeKeyDownAt > 0) {
      const heldMs = performance.now() - state.loupeKeyDownAt;
      state.loupeKeyDownAt = 0;
      if (heldMs > 240) {
        toggleLoupe(false);
      } else if (state.loupeWasEnabledOnKeyDown) {
        toggleLoupe(false);
      }
    }
  });
  window.addEventListener('blur', () => {
    if (state.loupeKeyDownAt > 0) {
      state.loupeKeyDownAt = 0;
      toggleLoupe(false);
    }
  });
}

export function openOutputDirectory() {
  fetch('/api/open_folder');
}

studioActions.switchInspectorTab = switchInspectorTab;
