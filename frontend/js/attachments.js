import { state, studioActions } from './state.js';
import { appendLog, copyTextToClipboard, showToast, syncPresetGlide, triggerHandoffReveal } from './feedback.js';
import { clearAllCommittedScales, hidePdfCrispTile, loadPreviewImageWithHandoff, maybeUpgradePdfPreview, resetZoom, schedulePdfCrispRender, updateMinimap } from './viewport.js';

export function handleFilesSelected(e) {
  if (e.target.files.length > 0) {
    processFiles(Array.from(e.target.files));
    e.target.value = '';
  }
}

export function getSelectedFiles() {
  const checked = state.attachedFiles.filter(f => state.selectedFileIds.has(f.id));
  if (checked.length > 0) return checked;
  if (state.currentPreviewIndex >= 0 && state.currentPreviewIndex < state.attachedFiles.length) {
    return [state.attachedFiles[state.currentPreviewIndex]];
  }
  return [];
}

export function clearFileSelection() {
  state.selectedFileIds.clear();
  renderAttachmentsTray();
}

export function toggleFileSelection(fileId, index, checked) {
  if (checked) {
    state.selectedFileIds.add(fileId);
    selectPreview(index, true);
  } else {
    state.selectedFileIds.delete(fileId);
    renderAttachmentsTray();
  }
}

export function processFiles(files) {
  const addedIds = [];
  files.forEach((file) => {
    const fileObj = {
      id: 'att_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7),
      name: file.name,
      size: file.size,
      type: file.type,
      dataUrl: null,
      previewUrl: null,
      detectedTitle: null
    };
    addedIds.push(fileObj.id);

    const reader = new FileReader();
    reader.onload = function(evt) {
      fileObj.dataUrl = evt.target.result;
      renderAttachmentsTray();

      fetch('/api/upload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: state.activeSessionId || state.pendingSessionId || '',
          files: [{
            name: file.name,
            type: file.type,
            data: evt.target.result
          }]
        })
      }).then(res => res.json()).then(data => {
        if (data.ok && data.saved && data.saved.length > 0) {
          const item = data.saved[0];
          fileObj.uploadedName = item.name;
          fileObj.url = item.url;
          fileObj.previewUrl = item.preview_url;
          fileObj.detectedTitle = item.detected_title;
          if (item.preview_url) {
            fileObj.dataUrl = item.preview_url;
          }

          appendLog(`[UPLOAD] ${item.name} -> ${item.detected_title || 'Ready'} (${item.feature_count || 0} ops)`, 'success');

          const idx = state.attachedFiles.indexOf(fileObj);
          if (idx !== -1 && fileObj.id === addedIds[0]) {
            selectPreview(idx, true);
          }
          renderAttachmentsTray();
        } else {
          appendLog(`[ERROR] Upload failed: ${data.error || 'Unknown error'}`, 'warning');
        }
      }).catch(err => {
        appendLog(`[ERROR] Upload request failed: ${err.message}`, 'warning');
      });
    };
    reader.readAsDataURL(file);
    state.attachedFiles.unshift(fileObj);
  });

  state.selectedFileIds = new Set(addedIds);
  appendLog(`[UPLOAD] Processing ${files.length} drawing file(s)...`, 'muted');
  selectPreview(0, true);
  renderAttachmentsTray();
}

export function renderAttachmentsTray() {
  const tray = document.getElementById('attachmentsTray');
  tray.innerHTML = '';

  const selCount = state.attachedFiles.filter(f => state.selectedFileIds.has(f.id)).length;
  document.getElementById('attachmentCount').innerText = selCount > 0
    ? `${selCount} selected / ${state.attachedFiles.length}`
    : `${state.attachedFiles.length} file${state.attachedFiles.length === 1 ? '' : 's'}`;
  document.getElementById('trayActions').style.display = state.attachedFiles.length > 0 ? 'flex' : 'none';

  state.attachedFiles.forEach((file, index) => {
    const isChecked = state.selectedFileIds.has(file.id);
    const card = document.createElement('div');
    card.className = 'attachment-card'
      + (index === state.currentPreviewIndex ? ' active' : '')
      + (isChecked ? ' selected' : '');
    card.onclick = (e) => {
      if (!e.target.classList.contains('att-remove') && !e.target.classList.contains('att-check')) {
        selectPreview(index, false);
      }
    };

    const sizeFormatted = file.size > 0 ? ((file.size / 1024).toFixed(1) + ' KB') : 'Saved';
    const safeDataImg = (file.dataUrl && !String(file.dataUrl).startsWith('data:application/pdf')) ? file.dataUrl : null;
    const thumbSrc = file.previewUrl || safeDataImg || (file.name.toLowerCase().endsWith('.pdf') ? `/uploads/${encodeURIComponent(file.name)}.png` : null);

    const left = document.createElement('div');
    left.className = 'att-left';

    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.className = 'att-check';
    checkbox.checked = isChecked;
    checkbox.title = 'Include this file in build';
    checkbox.onclick = (e) => e.stopPropagation();
    checkbox.onchange = (e) => toggleFileSelection(file.id, index, e.target.checked);

    const thumb = document.createElement('div');
    thumb.className = 'att-thumb';
    if (thumbSrc) {
      const img = document.createElement('img');
      img.src = thumbSrc;
      img.alt = file.name;
      img.style.cssText = 'width:100%;height:100%;object-fit:cover;';
      img.onerror = () => {
        img.remove();
        thumb.textContent = file.name.toLowerCase().endsWith('.pdf') ? 'PDF' : 'IMG';
      };
      thumb.appendChild(img);
    } else {
      thumb.textContent = file.name.toLowerCase().endsWith('.pdf') ? 'PDF' : 'IMG';
    }

    const info = document.createElement('div');
    info.className = 'att-info';

    const nameEl = document.createElement('span');
    nameEl.className = 'att-name';
    nameEl.title = file.name;
    nameEl.textContent = file.name;

    const metaEl = document.createElement('span');
    metaEl.className = 'att-meta';
    metaEl.textContent = sizeFormatted;

    info.append(nameEl, metaEl);
    left.append(checkbox, thumb, info);

    const removeBtn = document.createElement('button');
    removeBtn.className = 'att-remove';
    removeBtn.title = 'Remove';
    removeBtn.textContent = '×';
    removeBtn.onclick = (e) => {
      e.stopPropagation();
      removeAttachment(index);
    };

    card.append(left, removeBtn);
    tray.appendChild(card);
  });

  updateNavControls();
}

export function selectPreview(index, preserveSelection = false) {
  if (index < 0 || index >= state.attachedFiles.length) return;
  state.currentPreviewIndex = index;
  const file = state.attachedFiles[index];
  if (!preserveSelection && state.selectedFileIds.size <= 1) {
    state.selectedFileIds = new Set([file.id]);
  }

  document.getElementById('previewTitle').innerText = file.name;
  document.getElementById('sheetCounter').innerText = `${index + 1} / ${state.attachedFiles.length}`;

  const img = document.getElementById('previewImg');
  const empty = document.getElementById('emptyPreview');
  const skeleton = document.getElementById('preview2dSkeleton');
  const rawDataUrl = (file.dataUrl && !String(file.dataUrl).startsWith('data:application/pdf')) ? file.dataUrl : null;
  const src = file.previewUrl || rawDataUrl || (file.name.toLowerCase().endsWith('.pdf') ? `/uploads/${encodeURIComponent(file.name)}.png` : null);

  hidePdfCrispTile();
  clearAllCommittedScales();
  if (img) img.dataset.upgradedSrc = '';
  loadPreviewImageWithHandoff(img, empty, skeleton, src, (loadedImg) => {
    maybeUpgradePdfPreview(loadedImg);
    updateMinimap();
    if (state.viewStates['2d'].scale > 1.15) schedulePdfCrispRender(40);
  });

  fetchBlueprintAnalysis(file.uploadedName || file.name);
  resetZoom(true, '2d');
  renderAttachmentsTray();
  updateMinimap();
}

export async function fetchBlueprintAnalysis(filename) {
  const card = document.getElementById('analysisCard');
  const empty = document.getElementById('analysisEmpty');
  const skeleton = document.getElementById('analysisSkeleton');
  if (!card || !filename) return;
  const seq = ++state._analysisSeq;
  card.style.display = 'none';
  if (empty) empty.style.display = 'none';
  if (skeleton) skeleton.style.display = 'flex';

  try {
    const activeJobId = state.activeSessionId || state.pendingSessionId || '';
    const analyzeUrl = activeJobId
      ? `/api/analyze?filename=${encodeURIComponent(filename)}&job_id=${encodeURIComponent(activeJobId)}`
      : `/api/analyze?filename=${encodeURIComponent(filename)}`;
    const resp = await fetch(analyzeUrl);
    const data = await resp.json();
    if (seq !== state._analysisSeq) return;
    if (skeleton) skeleton.style.display = 'none';
    if (data && data.ok) {
      if (activeJobId && data.target_vol) {
        studioActions.refreshHistoryRail?.(activeJobId, { quiet: true });
      }
      card.style.display = 'flex';
      if (empty) empty.style.display = 'none';
      triggerHandoffReveal(card);
      document.getElementById('analysisTitle').innerText = data.title || filename;
      document.getElementById('analysisSubtitle').innerText = data.problem_id ? `Problem ID: ${data.problem_id}` : (data.filename || '');
      document.getElementById('analysisUnitsTag').innerText = data.units || 'MMGS';

      document.getElementById('analysisTargetVol').innerText = data.target_vol
        ? `${Number(data.target_vol).toLocaleString(undefined, { maximumFractionDigits: 1 })} mm³`
        : 'Unspecified';

      const intentText = data.active_config || (data.design_intent && data.design_intent.length > 0 ? data.design_intent[0] : 'Standard Origin');
      document.getElementById('analysisConfig').innerText = intentText;

      const calloutsContainer = document.getElementById('analysisCallouts');
      calloutsContainer.innerHTML = '';
      if (data.callouts && data.callouts.length > 0) {
        data.callouts.forEach(val => {
          const label = `${val} ${data.units === 'IPS' ? 'in' : 'mm'}`;
          const tag = document.createElement('button');
          tag.type = 'button';
          tag.className = 'callout-chip';
          tag.title = `Click to insert "${label}" into Specifications`;
          tag.innerText = label;
          tag.onclick = () => insertDimensionIntoSpecs(label, tag);
          calloutsContainer.appendChild(tag);
        });
      } else {
        calloutsContainer.innerHTML = '<span style="font-size:11.5px; color:var(--ink-muted);">Contour geometry extraction</span>';
      }

      const featuresList = document.getElementById('analysisFeaturesList');
      featuresList.innerHTML = '';
      if (data.features && data.features.length > 0) {
        data.features.forEach(f => {
          const li = document.createElement('li');
          li.innerText = f;
          featuresList.appendChild(li);
        });
      }

      appendLog(`[ANALYZER] ${data.title} (${data.feature_count} ops)`, 'muted');
    } else if (empty) {
      empty.style.display = 'block';
    }
  } catch (err) {
    if (seq === state._analysisSeq) {
      if (skeleton) skeleton.style.display = 'none';
      if (empty && card.style.display === 'none') empty.style.display = 'block';
    }
    console.warn('Blueprint analysis fetch error:', err);
  }
}

export function navSheet(direction) {
  const target = state.currentPreviewIndex + direction;
  if (target >= 0 && target < state.attachedFiles.length) {
    selectPreview(target);
  }
}

export function updateNavControls() {
  const prevBtn = document.getElementById('btnPrevSheet');
  const nextBtn = document.getElementById('btnNextSheet');

  if (state.attachedFiles.length <= 1) {
    prevBtn.disabled = true;
    nextBtn.disabled = true;
  } else {
    prevBtn.disabled = state.currentPreviewIndex <= 0;
    nextBtn.disabled = state.currentPreviewIndex >= state.attachedFiles.length - 1;
  }

  if (state.attachedFiles.length === 0) {
    document.getElementById('sheetCounter').innerText = '0 / 0';
    document.getElementById('previewTitle').innerText = 'No drawing selected';
    loadPreviewImageWithHandoff(document.getElementById('previewImg'), document.getElementById('emptyPreview'), document.getElementById('preview2dSkeleton'), null);
    hidePdfCrispTile();
    clearAllCommittedScales();
    const skel = document.getElementById('analysisSkeleton');
    if (skel) skel.style.display = 'none';
    document.getElementById('analysisCard').style.display = 'none';
    const empty = document.getElementById('analysisEmpty');
    if (empty) empty.style.display = 'block';
  }
}

export function removeAttachment(index) {
  const removed = state.attachedFiles.splice(index, 1)[0];
  if (removed) state.selectedFileIds.delete(removed.id);
  if (state.currentPreviewIndex >= state.attachedFiles.length) {
    state.currentPreviewIndex = state.attachedFiles.length - 1;
  }
  if (state.currentPreviewIndex >= 0) {
    selectPreview(state.currentPreviewIndex, true);
  } else {
    state.currentPreviewIndex = -1;
    renderAttachmentsTray();
  }
}

export function clearAllAttachments() {
  state.attachedFiles = [];
  state.selectedFileIds.clear();
  state.currentPreviewIndex = -1;
  const promptInput = document.getElementById('designPrompt');
  if (promptInput && promptInput.value.startsWith('Drawing: ')) {
    promptInput.value = '';
  }
  renderAttachmentsTray();
  appendLog('[ATTACH] Cleared drawing queue.', 'muted');
}

export function applyPreset(type, el) {
  clearPresetActive();
  if (el) el.classList.add('active');
  const promptInput = document.getElementById('designPrompt');
  if (type === 'cswa_10_9b') {
    promptInput.value = 'SolidWorks CSWA 10.9B Bicycle Pedal Body (83.5x72x16.5mm, dia 14mm boss, 3 pockets, Vol: 42,139 mm³)';
  } else if (type === 'cswa_1_1') {
    promptInput.value = 'SolidWorks CSWA 1.1 Stepped Block (60x30x28mm base, 75mm pillar, 50mm & 38mm steps, dia 12mm hole, Vol: 72,593 mm³)';
  } else if (type === 'cswa_1_3') {
    promptInput.value = 'SolidWorks CSWA 1.3 Pivot Arm (OD 32mm / ID 20mm boss, 38mm center dist, 24mm pin, dia 6mm hole, Vol: 16,268 mm³)';
  } else if (type === 'flange') {
    promptInput.value = 'Circular mounting flange OD 110mm, ID 35mm, 4 bolt holes M8 on 75mm PCD with 15mm raised hub';
  } else if (type === 'bracket') {
    promptInput.value = 'L-bracket 85x60mm base, 65mm upright flange, 8mm thickness with 2 counterbore mounting slots';
  } else if (type === 'enclosure') {
    promptInput.value = 'Machined electronics enclosure box 120x80x40mm with 5mm wall pocket and 4 corner standoff bosses';
  } else if (type === 'shaft') {
    promptInput.value = 'Stepped drive shaft 150mm length, 45mm drive journal, 28mm bearing seats, 20mm threaded stem with 6x30mm keyway';
  } else if (type === 'packer') {
    promptInput.value = 'Packer base plate 11.0x5.0x0.91 inch with dual pockets, bore chambers, and 18 fastener holes';
  }
  appendLog(`[SPEC] Loaded ${type.toUpperCase()} specification.`, 'muted');
  syncPresetGlide(document.getElementById('presetChipsGrid'), false);
}

export function clearPresetActive() {
  document.querySelectorAll('.chip-btn').forEach(btn => btn.classList.remove('active'));
  syncPresetGlide(document.getElementById('presetChipsGrid'), false);
}

export function insertDimensionIntoSpecs(dimLabel, chipEl) {
  const promptEl = document.getElementById('designPrompt');
  if (!promptEl || !dimLabel) return;
  const current = promptEl.value.trim();
  if (!current.toLowerCase().includes(dimLabel.toLowerCase())) {
    promptEl.value = current ? `${current}, ${dimLabel}` : dimLabel;
  }
  copyTextToClipboard(dimLabel, chipEl);
  appendLog(`[SPEC] Inserted dimension ${dimLabel} into Specifications.`, 'muted');
  showToast(`Inserted ${dimLabel} into Specs`, 'info', 2000);
}

export function initDropzone() {
  const dropzone = document.getElementById('dropzone');
  if (!dropzone) return;
  dropzone.addEventListener('dragover', (e) => {
    e.preventDefault();
    dropzone.classList.add('dragover');
  });
  dropzone.addEventListener('dragleave', () => {
    dropzone.classList.remove('dragover');
  });
  dropzone.addEventListener('drop', (e) => {
    e.preventDefault();
    dropzone.classList.remove('dragover');
    if (e.dataTransfer.files.length > 0) {
      processFiles(Array.from(e.dataTransfer.files));
    }
  });
}
