import { studioActions, state, DEFAULT_BUILD_BTN_HTML, DEFAULT_STOP_BTN_HTML, getSession, kernelEngineBlockMessage, kernelLabel } from './state.js';
import { appendLog, playTactileSound, syncSegmentGlide, updateAllGlideIndicators } from './feedback.js';

export function applyKernelUiState() {
  const solidworks = state.buildKernel === 'solidworks';
  const blueprintBtn = document.getElementById('engineBlueprintBtn');
  if (blueprintBtn) {
    blueprintBtn.disabled = solidworks;
    blueprintBtn.title = solidworks
      ? 'Blueprint + SolidWorks is deferred to M4. Choose Codex ACP or API engine.'
      : '';
  }
  const codexBtn = document.getElementById('engineCodexBtn');
  if (codexBtn) {
    codexBtn.disabled = false;
    codexBtn.title = solidworks
      ? 'Codex ACP + SolidWorks (labeling/measures/screenshots via the COM adapter)'
      : '';
  }
  const swBtn = document.getElementById('kernelSolidworksBtn');
  if (swBtn) {
    if (state.solidworksStatus && state.solidworksStatus.available) {
      swBtn.title = `SolidWorks ${state.solidworksStatus.version || ''} (${state.solidworksStatus.running ? 'running' : 'ready'})`.trim();
    } else if (state.solidworksStatus) {
      swBtn.title = state.solidworksStatus.reason || 'SolidWorks backend unavailable';
    } else {
      swBtn.title = 'Optional SolidWorks COM backend';
    }
  }
  const scLabel = document.getElementById('btnDownloadScLabel');
  if (scLabel) scLabel.innerText = state.buildKernel === 'solidworks' ? 'Export .SLDPRT' : 'Export .SC';
  const scBtn = document.getElementById('btnDownloadSc');
  if (scBtn) scBtn.setAttribute('download', state.buildKernel === 'solidworks' ? 'model.sldprt' : 'model.sc');
  const consoleTitle = document.getElementById('buildConsoleTitle');
  if (consoleTitle) {
    consoleTitle.innerHTML = state.buildKernel === 'solidworks'
      ? 'Build Console &middot; SolidWorks COM Adapter'
      : 'Build Console &middot; SolidCraft MCP 127.0.0.1:27878';
  }
}

export function setKernel(kernel, el, quiet = false) {
  if (kernel !== 'solidcraft' && kernel !== 'solidworks') return;
  state.buildKernel = kernel;
  document.querySelectorAll('[data-kernel]').forEach(b => b.classList.remove('active'));
  const target = el || document.querySelector(`[data-kernel="${kernel}"]`);
  if (target) target.classList.add('active');
  applyKernelUiState();
  refreshStatusSummaryText();
  syncSegmentGlide(target ? target.closest('.segmented') : null, false);
  if (!state.activeBuildId) updateBuildButtonForSession();
  if (!quiet) {
    appendLog(`[KERNEL] Selected ${kernelLabel()} kernel.`, 'muted');
    if (kernel === 'solidworks' && state.solidworksStatus && !state.solidworksStatus.available) {
      appendLog(`[KERNEL] ${state.solidworksStatus.reason || 'SolidWorks backend is unavailable.'}`, 'warning');
    }
    if (kernel === 'solidworks') {
      const blockMessage = kernelEngineBlockMessage();
      if (blockMessage) appendLog(`[KERNEL] ${blockMessage}`, 'warning');
    }
  }
}

export function restoreBuildButton() {
  const btn = document.getElementById('btnBuild');
  if (btn) {
    const blockMessage = kernelEngineBlockMessage();
    btn.disabled = Boolean(blockMessage);
    btn.title = blockMessage;
    let html = state.buildEngine === 'codex'
      ? DEFAULT_BUILD_BTN_HTML.replace('Build 3D Model in SolidCraft', 'Build with Codex ACP in SolidCraft')
      : state.buildEngine === 'api'
        ? DEFAULT_BUILD_BTN_HTML.replace('Build 3D Model in SolidCraft', 'Build with API engine in SolidCraft')
        : DEFAULT_BUILD_BTN_HTML;
    html = html.replace('in SolidCraft', `in ${kernelLabel()}`);
    btn.innerHTML = html;
  }
  applyKernelUiState();
  const stopBtn = document.getElementById('btnStopBuild');
  if (stopBtn) {
    stopBtn.style.display = 'none';
    stopBtn.disabled = false;
    stopBtn.innerHTML = DEFAULT_STOP_BTN_HTML;
  }
  state.activeBuildId = null;
  state.stopRequested = false;
  studioActions.syncChatComposerState?.();
}

export function updateBuildButtonForSession() {
  const btn = document.getElementById('btnBuild');
  if (!btn || state.activeBuildId) return;
  const active = getSession(state.activeSessionId);
  if (active && active.has_checkpoint && active.resumable) {
    const isCodex = state.buildEngine === 'codex';
    const agent = isCodex ? 'Codex ACP' : (state.buildEngine === 'api' ? 'API engine' : '');
    const resumeTarget = agent ? `Resume remaining work with ${agent}` : `Resume remaining work in ${kernelLabel()}`;
    let base = DEFAULT_BUILD_BTN_HTML.replace('Build 3D Model in SolidCraft', resumeTarget);
    btn.innerHTML = base;
    btn.title = 'Continue this session from its last checkpoint instead of building from scratch';
  } else {
    restoreBuildButton();
  }
}

export function setEngine(engine, el, quiet = false) {
  closeModelPicker();
  state.buildEngine = engine;
  document.querySelectorAll('[data-engine]').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  const cmGroup = document.getElementById('codexModelGroup');
  if (cmGroup) cmGroup.style.display = state.buildEngine === 'codex' ? 'flex' : 'none';
  const amGroup = document.getElementById('apiModelGroup');
  if (amGroup) amGroup.style.display = state.buildEngine === 'api' ? 'flex' : 'none';
  const verifyGroup = document.getElementById('verifyPhaseGroup');
  if (verifyGroup) verifyGroup.style.display = (state.buildEngine === 'api' || state.buildEngine === 'codex') ? 'flex' : 'none';
  const paceGrp = document.getElementById('blueprintPaceGroup');
  if (paceGrp) paceGrp.style.display = state.buildEngine === 'local' ? 'flex' : 'none';
  const drawer = document.getElementById('codexParamsDrawer');
  if (drawer && state.buildEngine !== 'codex') drawer.classList.remove('open');
  if (state.buildEngine === 'codex' && !state.codexCatalog) {
    loadCodexOptions(false);
  }
  if (state.buildEngine === 'api' && !state.apiCatalog) {
    loadApiOptions(false);
  }
  updateCodexParamsSummary();
  refreshStatusSummaryText();
  syncSegmentGlide(el ? el.closest('.segmented') : document.getElementById('engineBlueprintBtn')?.closest('.segmented'), false);
  requestAnimationFrame(() => updateAllGlideIndicators(true));
  const btn = document.getElementById('btnBuild');
  if (btn && !state.activeBuildId) {
    restoreBuildButton();
  } else {
    applyKernelUiState();
  }
  const engineNames = {
    api: 'API Engine (OpenAI-compatible endpoint)',
    codex: 'Codex ACP (Multimodal CAD Agent)',
    local: 'Local Blueprint Engine',
  };
  if (!quiet) appendLog(`[ENGINE] Selected ${engineNames[state.buildEngine] || state.buildEngine}.`, 'muted');
}

export function setPace(val, el) {
  state.buildSpeed = val;
  document.querySelectorAll('[data-pace]').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  syncSegmentGlide(el ? el.closest('.segmented') : null, false);
}

export function onCodexModelChanged() {
  state.codexSelectionDirty = true;
  syncCodexPowersForModel();
  syncCodexModelTrigger();
  const mSel = document.getElementById('codexModelSelect');
  const pSel = document.getElementById('codexPowerSelect');
  if (mSel && pSel) {
    appendLog(`[CODEX] Selected ${mSel.value} (Power: ${pSel.value}).`, 'muted');
  }
}

export function syncCodexPowersForModel() {
  const modelSel = document.getElementById('codexModelSelect');
  const powerSel = document.getElementById('codexPowerSelect');
  if (!modelSel || !powerSel) return;

  const selectedModel = modelSel.value;
  const prevPower = powerSel.value || 'high';
  const defaultEfforts = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
  let allowedEfforts = defaultEfforts;
  let effortMeta = {};

  if (state.codexCatalog && Array.isArray(state.codexCatalog.models)) {
    const mInfo = state.codexCatalog.models.find(m => m.value === selectedModel);
    if (mInfo && Array.isArray(mInfo.efforts) && mInfo.efforts.length > 0) {
      allowedEfforts = mInfo.efforts;
    }
    (state.codexCatalog.reasoning_efforts || []).forEach(e => {
      effortMeta[e.value] = e;
    });
  } else if (selectedModel.includes('luna')) {
    allowedEfforts = ['low', 'medium', 'high', 'xhigh', 'max'];
  }

  powerSel.innerHTML = '';
  allowedEfforts.forEach(eff => {
    const opt = document.createElement('option');
    opt.value = eff;
    opt.textContent = (effortMeta[eff] && effortMeta[eff].name) || (eff.charAt(0).toUpperCase() + eff.slice(1));
    if (effortMeta[eff] && effortMeta[eff].description) opt.title = effortMeta[eff].description;
    powerSel.appendChild(opt);
  });

  if (allowedEfforts.includes(prevPower)) {
    powerSel.value = prevPower;
  } else if (allowedEfforts.includes('max')) {
    powerSel.value = 'max';
  } else if (allowedEfforts.includes('high')) {
    powerSel.value = 'high';
  }
}

export async function loadCodexOptions(forceRefresh = false) {
  const syncBtn = document.getElementById('btnSyncCodexOpts');
  state.modelSyncing.codex = Boolean(forceRefresh);
  if (state._modelPickerState.open && state._modelPickerState.kind === 'codex') {
    renderModelPickerList();
  }
  if (syncBtn && forceRefresh) {
    syncBtn.disabled = true;
    syncBtn.innerText = 'Syncing...';
  }
  try {
    const res = await fetch(`/api/codex_options${forceRefresh ? '?refresh=1' : ''}`);
    const data = await res.json();
    if (data && data.ok && Array.isArray(data.models) && data.models.length > 0) {
      state.codexCatalog = data;
      const modelSel = document.getElementById('codexModelSelect');
      const fastSel = document.getElementById('codexFastSelect');
      const prevModel = modelSel.value || data.default_model || 'gpt-6.2-astra';
      const prevPower = document.getElementById('codexPowerSelect')?.value || 'high';

      if (forceRefresh || !state.codexSelectionDirty) {
        modelSel.innerHTML = '';
        data.models.forEach(m => {
          const opt = document.createElement('option');
          opt.value = m.value;
          opt.textContent = m.name || m.value;
          if (m.description) opt.title = m.description;
          modelSel.appendChild(opt);
        });
        modelSel.value = data.models.some(m => m.value === prevModel)
          ? prevModel
          : (data.default_model || data.models[0].value);

        if (fastSel && Array.isArray(data.fast_modes) && data.fast_modes.length > 0) {
          const prevFast = fastSel.value || 'off';
          fastSel.innerHTML = '';
          data.fast_modes.forEach(fm => {
            const opt = document.createElement('option');
            opt.value = fm.value;
            opt.textContent = fm.name || fm.value;
            fastSel.appendChild(opt);
          });
          fastSel.value = data.fast_modes.some(f => f.value === prevFast) ? prevFast : 'off';
        }

        syncCodexPowersForModel();
        const powerSel = document.getElementById('codexPowerSelect');
        if (powerSel && Array.from(powerSel.options).some(o => o.value === prevPower)) {
          powerSel.value = prevPower;
        }
        syncCodexModelTrigger();
        if (state._modelPickerState.open && state._modelPickerState.kind === 'codex') {
          renderModelPickerList();
        }
      }
      if (forceRefresh) {
        appendLog(`[CODEX] Synced ${data.models.length} models (${data.source || 'live'}).`, 'success');
      }
    }
  } catch (err) {
    if (forceRefresh) {
      appendLog(`[CODEX] Failed to sync models: ${err.message}`, 'warning');
    }
  } finally {
    state.modelSyncing.codex = false;
    if (state._modelPickerState.open && state._modelPickerState.kind === 'codex') {
      renderModelPickerList();
    }
    if (syncBtn) {
      syncBtn.disabled = false;
      syncBtn.innerText = 'Sync Models';
    }
  }
}

export async function loadApiOptions(forceRefresh = false) {
  const syncBtn = document.getElementById('btnSyncApiOpts');
  const statusText = document.getElementById('apiModelStatusText');
  state.modelSyncing.api = Boolean(forceRefresh);
  if (state._modelPickerState.open && state._modelPickerState.kind === 'api') {
    renderModelPickerList();
  }
  if (syncBtn && forceRefresh) {
    syncBtn.disabled = true;
    syncBtn.innerText = 'Syncing...';
  }
  try {
    const res = await fetch(`/api/api_options${forceRefresh ? '?refresh=1' : ''}`);
    const data = await res.json();
    if (statusText) {
      if (data.key_configured) {
        statusText.innerText = 'Key configured';
      } else if (data.configured) {
        statusText.innerText = 'Endpoint configured';
      } else {
        statusText.innerText = 'API key missing';
      }
      statusText.title = [data.base_url || '', data.model || ''].filter(Boolean).join(' | ');
    }
    if (data && data.ok) {
      state.apiCatalog = data;
      const modelInput = document.getElementById('apiModelSelect');
      const modelList = document.getElementById('apiModelOptions');
      if (modelInput) {
        const prevModel = (modelInput.value || '').trim();
        if (modelList) {
          modelList.innerHTML = '';
          (data.models || []).forEach(m => {
            const opt = document.createElement('option');
            opt.value = m.value;
            opt.label = m.name || m.value;
            modelList.appendChild(opt);
          });
        }
        // Never overwrite a user-typed model; only prefill when empty and server provides a configured default.
        if (!prevModel && data.default_model) {
          modelInput.value = data.default_model;
        }
        if (state._modelPickerState.open && state._modelPickerState.kind === 'api') {
          renderModelPickerList();
        }
      }
      if (forceRefresh) {
        const count = Array.isArray(data.models) ? data.models.length : 0;
        const msg = count > 0
          ? `[API] Synced ${count} models from ${data.base_url || 'endpoint'} (${data.source || 'live'}).`
          : `[API] No model list returned by endpoint. Type a model id manually.${data.warning ? ' (' + data.warning + ')' : ''}`;
        appendLog(msg, count > 0 ? 'success' : 'warning');
      }
    } else if (forceRefresh) {
      appendLog(`[API] ${(data && (data.error || data.warning)) || 'No models returned.'}`, 'warning');
    }
  } catch (err) {
    if (statusText) statusText.innerText = 'API offline';
    if (forceRefresh) {
      appendLog(`[API] Failed to sync models: ${err.message}`, 'warning');
    }
  } finally {
    state.modelSyncing.api = false;
    if (state._modelPickerState.open && state._modelPickerState.kind === 'api') {
      renderModelPickerList();
    }
    if (syncBtn) {
      syncBtn.disabled = false;
      syncBtn.innerText = 'Sync Models';
    }
  }
}

export function toggleCodexParamsDrawer(force) {
  const drawer = document.getElementById('codexParamsDrawer');
  if (!drawer) return;
  drawer.classList.toggle('open', typeof force === 'boolean' ? force : !drawer.classList.contains('open'));
}

export function updateCodexParamsSummary() {
  const el = document.getElementById('codexParamsSummary');
  const pSel = document.getElementById('codexPowerSelect');
  const fSel = document.getElementById('codexFastSelect');
  if (!el || !pSel) return;
  const p = pSel.value ? (pSel.value.charAt(0).toUpperCase() + pSel.value.slice(1)) : 'High';
  const f = fSel && fSel.value === 'on' ? 'Fast' : 'Std';
  el.innerText = `${p} · ${f}`;
}

export function syncCodexModelTrigger() {
  const sel = document.getElementById('codexModelSelect');
  const labelEl = document.getElementById('codexModelLabel');
  if (!sel || !labelEl) return;
  const opt = sel.options[sel.selectedIndex];
  labelEl.innerText = (opt && opt.textContent) || sel.value || '6.2 Astra';
}

export function getModelPickerItems(kind, query = '') {
  const items = [];
  if (kind === 'codex') {
    const sel = document.getElementById('codexModelSelect');
    if (!sel) return items;
    const catalogMap = new Map();
    if (state.codexCatalog && Array.isArray(state.codexCatalog.models)) {
      state.codexCatalog.models.forEach(m => catalogMap.set(m.value, m));
    }
    Array.from(sel.options).forEach(opt => {
      const meta = catalogMap.get(opt.value);
      const desc = (meta && meta.description) || opt.title || '';
      items.push({
        value: opt.value,
        label: opt.textContent || opt.value,
        subtitle: desc || (opt.value !== opt.textContent ? opt.value : ''),
        selected: opt.value === sel.value,
      });
    });
    return items;
  }

  const inputEl = document.getElementById('apiModelSelect');
  const currentVal = (inputEl?.value || '').trim();
  const rawList = [];
  if (state.apiCatalog && Array.isArray(state.apiCatalog.models) && state.apiCatalog.models.length > 0) {
    state.apiCatalog.models.forEach(m => {
      rawList.push({
        value: m.value,
        label: m.value,
        subtitle: (m.name && m.name !== m.value) ? m.name : '',
      });
    });
  } else {
    const dl = document.getElementById('apiModelOptions');
    if (dl) {
      Array.from(dl.options).forEach(opt => {
        if (!opt.value) return;
        rawList.push({
          value: opt.value,
          label: opt.value,
          subtitle: (opt.label && opt.label !== opt.value) ? opt.label : '',
        });
      });
    }
  }
  const q = String(query || '').trim().toLowerCase();
  rawList.forEach(item => {
    if (q && !item.value.toLowerCase().includes(q) && !item.subtitle.toLowerCase().includes(q)) return;
    items.push({
      ...item,
      selected: currentVal !== '' && item.value.toLowerCase() === currentVal.toLowerCase(),
    });
  });
  return items;
}

export function positionModelPicker() {
  const popover = document.getElementById('modelPickerPopover');
  const listEl = document.getElementById('modelPickerList');
  const anchor = state._modelPickerState.anchor;
  if (!popover || !listEl || !anchor) return;

  let rect = anchor.getBoundingClientRect();
  if (!rect.width && !rect.height) return;

  const minBelow = 164;
  const spaceBelow = window.innerHeight - rect.bottom;
  if (spaceBelow < minBelow && rect.top > 120) {
    const scrollRoom = Math.max(0, document.documentElement.scrollHeight - window.innerHeight - window.scrollY);
    if (scrollRoom > 8) {
      const nudge = Math.min(scrollRoom, Math.min(rect.top - 96, minBelow - spaceBelow + 16));
      if (nudge > 4) {
        window.scrollBy(0, nudge);
        rect = anchor.getBoundingClientRect();
      }
    }
  }

  const top = Math.round(rect.bottom + 6);
  const targetWidth = Math.min(
    380,
    Math.max(Math.round(rect.width), state._modelPickerState.kind === 'codex' ? 236 : 292),
    window.innerWidth - 24
  );
  const left = Math.max(12, Math.min(Math.round(rect.left), window.innerWidth - targetWidth - 12));
  const availBelow = Math.max(124, window.innerHeight - top - 14);

  popover.style.width = `${targetWidth}px`;
  popover.style.left = `${left}px`;
  popover.style.top = `${top}px`;
  listEl.style.maxHeight = `${Math.max(88, Math.min(280, availBelow - 32))}px`;
}

export function renderModelPickerList() {
  const titleEl = document.getElementById('modelPickerTitle');
  const countEl = document.getElementById('modelPickerCount');
  const listEl = document.getElementById('modelPickerList');
  if (!listEl || !state._modelPickerState.kind) return;

  const kind = state._modelPickerState.kind;
  const apiInput = document.getElementById('apiModelSelect');
  const query = (kind === 'api' && state._modelPickerState.filterActive && apiInput) ? apiInput.value : '';
  const items = getModelPickerItems(kind, query);

  if (titleEl) titleEl.innerText = kind === 'codex' ? 'Codex Models' : 'API Models';
  if (countEl) countEl.innerText = `${items.length} model${items.length === 1 ? '' : 's'}`;

  listEl.innerHTML = '';
  if (state.modelSyncing?.[kind]) {
    if (countEl) countEl.innerText = 'Syncing...';
    for (let i = 0; i < 5; i++) {
      const row = document.createElement('div');
      row.className = 'skel-model-row';
      row.setAttribute('aria-hidden', 'true');
      const left = document.createElement('span');
      left.className = 'skel';
      left.style.cssText = `height:12px;width:${52 + ((i * 13) % 30)}%;`;
      const right = document.createElement('span');
      right.className = 'skel';
      right.style.cssText = 'height:10px;width:28px;';
      row.append(left, right);
      listEl.appendChild(row);
    }
    return;
  }
  if (items.length === 0) {
    state._modelPickerState.hiIndex = -1;
    const empty = document.createElement('div');
    empty.className = 'model-picker-empty';
    empty.innerText = kind === 'api'
      ? (query ? 'No synced match — press Enter to use typed model ID.' : 'No models synced yet — click Sync or type a model ID.')
      : 'No models loaded.';
    listEl.appendChild(empty);
    return;
  }

  if (state._modelPickerState.hiIndex < 0 || state._modelPickerState.hiIndex >= items.length) {
    const selIdx = items.findIndex(it => it.selected);
    state._modelPickerState.hiIndex = selIdx >= 0 ? selIdx : 0;
  }

  items.forEach((item, idx) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'model-picker-item';
    if (item.selected) btn.classList.add('is-selected');
    if (idx === state._modelPickerState.hiIndex) btn.classList.add('is-highlighted');
    btn.setAttribute('role', 'option');
    btn.setAttribute('aria-selected', item.selected ? 'true' : 'false');
    btn.style.animationDelay = `${Math.min(idx * 14, 112)}ms`;

    const main = document.createElement('span');
    main.className = 'model-picker-item-main';
    const nameEl = document.createElement('span');
    nameEl.className = 'model-picker-item-name';
    nameEl.innerText = item.label;
    main.appendChild(nameEl);

    if (item.subtitle) {
      const subEl = document.createElement('span');
      subEl.className = 'model-picker-item-sub';
      subEl.innerText = item.subtitle;
      main.appendChild(subEl);
    }

    btn.appendChild(main);
    if (item.selected) {
      const check = document.createElement('span');
      check.className = 'model-picker-check';
      check.innerText = '✓';
      btn.appendChild(check);
    }

    btn.addEventListener('mouseenter', () => {
      state._modelPickerState.hiIndex = idx;
      Array.from(listEl.children).forEach((ch, cIdx) => ch.classList.toggle('is-highlighted', cIdx === idx));
    });
    btn.addEventListener('mousedown', (event) => {
      event.preventDefault();
    });
    btn.addEventListener('click', (event) => {
      event.stopPropagation();
      selectModelPickerValue(kind, item.value);
    });
    listEl.appendChild(btn);
  });
}

export function openModelPicker(kind, anchorEl, filterActive = false) {
  const popover = document.getElementById('modelPickerPopover');
  if (!popover || !anchorEl) return;
  state._modelPickerState = {
    open: true,
    kind,
    anchor: anchorEl,
    hiIndex: -1,
    filterActive: Boolean(filterActive),
  };
  document.getElementById('codexModelTrigger')?.classList.toggle('is-picker-open', kind === 'codex');
  document.getElementById('codexModelTrigger')?.setAttribute('aria-expanded', kind === 'codex' ? 'true' : 'false');
  document.getElementById('apiModelBox')?.classList.toggle('is-picker-open', kind === 'api');
  document.getElementById('btnApiModelMenu')?.setAttribute('aria-expanded', kind === 'api' ? 'true' : 'false');
  document.getElementById('apiModelSelect')?.setAttribute('aria-expanded', kind === 'api' ? 'true' : 'false');

  renderModelPickerList();
  popover.hidden = false;
  positionModelPicker();
}

export function closeModelPicker() {
  const popover = document.getElementById('modelPickerPopover');
  state._modelPickerState.open = false;
  state._modelPickerState.kind = null;
  state._modelPickerState.anchor = null;
  state._modelPickerState.hiIndex = -1;
  state._modelPickerState.filterActive = false;
  if (popover) popover.hidden = true;
  document.getElementById('codexModelTrigger')?.classList.remove('is-picker-open');
  document.getElementById('codexModelTrigger')?.setAttribute('aria-expanded', 'false');
  document.getElementById('apiModelBox')?.classList.remove('is-picker-open');
  document.getElementById('btnApiModelMenu')?.setAttribute('aria-expanded', 'false');
  document.getElementById('apiModelSelect')?.setAttribute('aria-expanded', 'false');
}

export function toggleModelPicker(kind, anchorEl) {
  if (state._modelPickerState.open && state._modelPickerState.kind === kind) {
    closeModelPicker();
  } else {
    openModelPicker(kind, anchorEl, false);
  }
}

export function selectModelPickerValue(kind, value) {
  if (kind === 'codex') {
    const sel = document.getElementById('codexModelSelect');
    if (sel) {
      sel.value = value;
      onCodexModelChanged();
    }
  } else if (kind === 'api') {
    const inputEl = document.getElementById('apiModelSelect');
    if (inputEl) {
      inputEl.value = value;
      appendLog(`[API] Selected model: ${value}`, 'muted');
    }
  }
  playTactileSound('click');
  closeModelPicker();
}

export function stepModelPickerHighlight(delta) {
  const listEl = document.getElementById('modelPickerList');
  if (!listEl) return;
  const rows = Array.from(listEl.querySelectorAll('.model-picker-item'));
  if (rows.length === 0) return;
  const next = state._modelPickerState.hiIndex < 0
    ? (delta > 0 ? 0 : rows.length - 1)
    : (state._modelPickerState.hiIndex + delta + rows.length) % rows.length;
  state._modelPickerState.hiIndex = next;
  rows.forEach((row, idx) => row.classList.toggle('is-highlighted', idx === next));
  rows[next].scrollIntoView({ block: 'nearest' });
}

export function initModelPicker() {
  syncCodexModelTrigger();
  const apiInput = document.getElementById('apiModelSelect');
  const apiBox = document.getElementById('apiModelBox');
  const apiBtn = document.getElementById('btnApiModelMenu');
  const codexBtn = document.getElementById('codexModelTrigger');
  const popover = document.getElementById('modelPickerPopover');

  if (apiBox) {
    apiBox.addEventListener('click', (event) => event.stopPropagation());
  }
  if (apiBtn) {
    apiBtn.addEventListener('click', (event) => event.stopPropagation());
  }
  if (codexBtn) {
    codexBtn.addEventListener('click', (event) => event.stopPropagation());
    codexBtn.addEventListener('keydown', (event) => {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        if (!state._modelPickerState.open || state._modelPickerState.kind !== 'codex') {
          openModelPicker('codex', codexBtn, false);
        } else {
          stepModelPickerHighlight(event.key === 'ArrowDown' ? 1 : -1);
        }
      } else if (event.key === 'Enter' && state._modelPickerState.open && state._modelPickerState.kind === 'codex') {
        event.preventDefault();
        const items = getModelPickerItems('codex');
        const chosen = items[state._modelPickerState.hiIndex];
        if (chosen) selectModelPickerValue('codex', chosen.value);
      } else if (event.key === 'Tab') {
        closeModelPicker();
      }
    });
  }
  if (apiInput && apiBox) {
    apiInput.addEventListener('focus', () => openModelPicker('api', apiBox, false));
    apiInput.addEventListener('click', () => openModelPicker('api', apiBox, false));
    apiInput.addEventListener('input', () => {
      if (!state._modelPickerState.open || state._modelPickerState.kind !== 'api') {
        openModelPicker('api', apiBox, true);
      } else {
        state._modelPickerState.filterActive = true;
        state._modelPickerState.hiIndex = -1;
        renderModelPickerList();
        positionModelPicker();
      }
    });
    apiInput.addEventListener('keydown', (event) => {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        if (!state._modelPickerState.open || state._modelPickerState.kind !== 'api') {
          openModelPicker('api', apiBox, false);
        } else {
          stepModelPickerHighlight(event.key === 'ArrowDown' ? 1 : -1);
        }
      } else if (event.key === 'Enter' && state._modelPickerState.open && state._modelPickerState.kind === 'api') {
        const items = getModelPickerItems('api', state._modelPickerState.filterActive ? apiInput.value : '');
        const chosen = items[state._modelPickerState.hiIndex];
        if (chosen) {
          event.preventDefault();
          selectModelPickerValue('api', chosen.value);
        } else {
          closeModelPicker();
        }
      } else if (event.key === 'Tab') {
        closeModelPicker();
      }
    });
  }
  if (popover) {
    popover.addEventListener('click', (event) => event.stopPropagation());
  }
  window.addEventListener('resize', () => {
    if (state._modelPickerState.open) positionModelPicker();
  });
  window.addEventListener('scroll', (event) => {
    const listEl = document.getElementById('modelPickerList');
    if (state._modelPickerState.open && (!listEl || event.target !== listEl)) {
      positionModelPicker();
    }
  }, true);
}

export function toggleSysStatusPopover(force) {
  const pop = document.getElementById('sysStatusPopover');
  const btn = document.getElementById('sysStatusBtn');
  if (!pop) return;
  const show = typeof force === 'boolean' ? force : pop.hidden;
  pop.hidden = !show;
  if (btn) btn.setAttribute('aria-expanded', show ? 'true' : 'false');
}

export function refreshStatusSummaryText(statusPayload = null) {
  const btn = document.getElementById('sysStatusBtn');
  const summaryEl = document.getElementById('sysStatusSummary');
  if (!btn || !summaryEl) return;
  const scText = document.getElementById('solidcraftStatusText')?.innerText || '';
  const cxText = document.getElementById('codexStatusText')?.innerText || '';
  const axText = document.getElementById('apiStatusText')?.innerText || '';
  const swText = document.getElementById('solidworksStatusText')?.innerText || '';
  const kernelShort = state.buildKernel === 'solidworks'
    ? (swText.includes('Ready') ? 'SolidWorks Ready' : 'SolidWorks Offline')
    : (scText.includes('Connected') ? 'SolidCraft :27878' : 'SolidCraft Headless');
  const engineShort = state.buildEngine === 'codex'
    ? (cxText.includes('Ready') ? 'Codex Ready' : 'Codex Missing')
    : state.buildEngine === 'api'
      ? (axText.includes('Ready') ? 'API Ready' : 'API Check')
      : 'Blueprint Engine';
  const healthy = (state.buildKernel === 'solidworks' ? swText.includes('Ready') : scText.includes('Connected') || scText.includes('Headless'))
    && (state.buildEngine === 'local' || (state.buildEngine === 'codex' ? cxText.includes('Ready') : axText.includes('Ready')));
  btn.className = `sys-status-btn ${healthy ? 'online' : 'standby'}`;
  summaryEl.innerText = `${kernelShort} · ${engineShort}`;
}

export async function refreshStatus() {
  const pill = document.getElementById('solidcraftStatus');
  const label = document.getElementById('solidcraftStatusText');
  const codexPill = document.getElementById('codexStatus');
  const codexLabel = document.getElementById('codexStatusText');
  const apiPill = document.getElementById('apiStatus');
  const apiLabel = document.getElementById('apiStatusText');
  const swPill = document.getElementById('solidworksStatus');
  const swLabel = document.getElementById('solidworksStatusText');
  try {
    const res = await fetch('/api/status');
    const data = await res.json();
    const sc = data.solidcraft || {};
    if (sc.connected) {
      pill.className = 'conn-pill online';
      label.innerText = 'SolidCraft :27878 Connected';
    } else {
      pill.className = 'conn-pill standby';
      label.innerText = 'SolidCraft Headless';
    }
    const cx = data.codex_acp || {};
    if (codexPill && codexLabel) {
      if (cx.available) {
        codexPill.className = 'conn-pill online';
        codexLabel.innerText = 'Codex ACP Ready';
      } else {
        codexPill.className = 'conn-pill standby';
        codexLabel.innerText = 'Codex ACP Missing';
      }
    }
    const ax = data.api_agent || {};
    if (apiPill && apiLabel) {
      if (ax.available) {
        apiPill.className = 'conn-pill online';
        apiLabel.innerText = `API Ready${ax.model ? ' · ' + ax.model : ''}`;
      } else {
        apiPill.className = 'conn-pill standby';
        apiLabel.innerText = 'API Key Missing';
      }
      apiPill.title = [ax.base_url || 'OpenAI-compatible API engine', ax.model || ''].filter(Boolean).join(' · ');
    }
    const sw = data.solidworks || {};
    state.solidworksStatus = sw;
    if (swPill && swLabel) {
      if (sw.available) {
        swPill.className = 'conn-pill online';
        swLabel.innerText = `SolidWorks Ready${sw.version ? ' · ' + sw.version : ''}`;
      } else {
        swPill.className = 'conn-pill standby';
        swLabel.innerText = sw.installed ? 'SolidWorks Adapter Missing' : 'SolidWorks Not Installed';
      }
      swPill.title = sw.reason || (sw.available
        ? `SolidWorks ${sw.version || ''} ${sw.running ? '(running)' : '(ready)'}`.trim()
        : 'SolidWorks backend unavailable');
    }
    applyKernelUiState();
    refreshStatusSummaryText(data);
  } catch (e) {
    pill.className = 'conn-pill standby';
    label.innerText = 'Server Offline';
    if (codexPill && codexLabel) {
      codexPill.className = 'conn-pill standby';
      codexLabel.innerText = 'Codex ACP Unknown';
    }
    if (apiPill && apiLabel) {
      apiPill.className = 'conn-pill standby';
      apiLabel.innerText = 'API Unknown';
    }
    state.solidworksStatus = { available: false, reason: 'Server offline' };
    const swPill = document.getElementById('solidworksConnPill');
    const swLabel = document.getElementById('solidworksConnLabel');
    if (swPill && swLabel) {
      swPill.className = 'conn-pill standby';
      swLabel.innerText = 'SolidWorks Unknown';
    }
    refreshStatusSummaryText();
  }
}

export async function pingOpenCode() {
  const statusText = document.getElementById('pingStatusText');
  const model = document.getElementById('modelSelect').value;
  const endpointRaw = (document.getElementById('endpointInput')?.value || 'http://127.0.0.1:4096').trim();
  let host = '127.0.0.1';
  let port = 4096;
  try {
    const parsed = new URL(endpointRaw.includes('://') ? endpointRaw : `http://${endpointRaw}`);
    host = parsed.hostname || '127.0.0.1';
    port = parsed.port ? parseInt(parsed.port, 10) : (parsed.protocol === 'https:' ? 443 : 80);
  } catch (err) {
    statusText.innerText = 'Invalid URL';
    appendLog(`[BRIDGE] Invalid OpenCode endpoint: ${endpointRaw}`, 'warning');
    return;
  }
  statusText.innerText = 'Testing...';

  try {
    const res = await fetch('/api/test_opencode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ host, port, model })
    });
    const data = await res.json();
    statusText.innerText = data.ok
      ? (data.is_live ? `Connected (${data.latency_ms} ms)` : `Bridge Standby (${host}:${port})`)
      : (data.error || 'Unavailable');
    appendLog(`[BRIDGE] ${data.message || data.error}`, data.is_live ? 'success' : 'muted');
  } catch (e) {
    statusText.innerText = 'Unavailable';
    appendLog('[BRIDGE] Connection test failed.', 'warning');
  }
}

export function switchAgentTab(tab) {
  const tabOpenCode = document.getElementById('tabOpenCode');
  const tabChatGPT = document.getElementById('tabChatGPT');
  const opencodePane = document.getElementById('opencodePane');
  const chatgptPane = document.getElementById('chatgptPane');

  if (tab === 'chatgpt') {
    tabOpenCode.classList.remove('active');
    tabChatGPT.classList.add('active');
    opencodePane.style.display = 'none';
    chatgptPane.style.display = 'flex';
  } else {
    tabChatGPT.classList.remove('active');
    tabOpenCode.classList.add('active');
    chatgptPane.style.display = 'none';
    opencodePane.style.display = 'flex';
  }
  syncSegmentGlide(tabOpenCode.closest('.segmented'), false);
}
