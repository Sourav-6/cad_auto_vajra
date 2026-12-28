import { state, getSession } from './state.js';
import { copyTextToClipboard, playTactileSound, relayoutToasts, showToast, syncSegmentGlide, triggerHandoffReveal, withViewTransition } from './feedback.js';

export function getActiveTransformKey(clientX = null) {
  if (state.viewportMode === '3d') return '3d';
  if (state.viewportMode === '2d' || state.viewportMode === 'wipe') return '2d';
  if (typeof clientX === 'number') {
    const p3Rect = document.getElementById('pane3d')?.getBoundingClientRect();
    if (p3Rect && p3Rect.width > 0 && clientX >= p3Rect.left) {
      state.activeSplitPane = '3d';
      return '3d';
    }
    state.activeSplitPane = '2d';
    return '2d';
  }
  return state.activeSplitPane === '3d' ? '3d' : '2d';
}

export function getPaneState(key = '2d') {
  return state.viewStates[key === '3d' ? '3d' : '2d'];
}

export function getEffectiveStateForImage(key = '2d') {
  if (state.viewportMode === 'wipe' && key === '3d') return state.viewStates['2d'];
  return state.viewStates[key === '3d' ? '3d' : '2d'];
}

export function syncWipeStatesIfNeeded() {
  if (state.viewportMode !== 'wipe') return;
  Object.assign(state.viewStates['3d'], state.viewStates['2d']);
}

export function hasVisibleViewportImage(key = null) {
  const img2 = document.getElementById('previewImg');
  const img3 = document.getElementById('preview3dImg');
  const p2 = document.getElementById('pane2d');
  const p3 = document.getElementById('pane3d');
  const has2 = Boolean(img2 && img2.style.display !== 'none' && (!p2 || !p2.hidden));
  const has3 = Boolean(img3 && img3.style.display !== 'none' && (!p3 || !p3.hidden));
  if (key === '2d') return has2;
  if (key === '3d') return has3;
  return has2 || has3;
}

export function getActivePdfSourceUrl() {
  const file = (state.currentPreviewIndex >= 0 && state.attachedFiles[state.currentPreviewIndex]) ? state.attachedFiles[state.currentPreviewIndex] : null;
  if (file) {
    const directUrl = String(file.url || '');
    if (directUrl.toLowerCase().includes('.pdf') && !directUrl.toLowerCase().endsWith('.pdf.png')) {
      return directUrl;
    }
    const pUrl = String(file.previewUrl || file.dataUrl || '');
    if (pUrl.toLowerCase().endsWith('.pdf.png')) {
      return pUrl.slice(0, -4);
    }
    const fname = String(file.uploadedName || file.name || '');
    if (fname.toLowerCase().endsWith('.pdf')) {
      return `/uploads/${encodeURIComponent(fname)}`;
    }
  }
  const img = document.getElementById('previewImg');
  const rawSrc = img ? String(img.getAttribute('src') || '') : '';
  if (rawSrc.toLowerCase().endsWith('.pdf.png')) {
    return rawSrc.slice(0, -4);
  }
  return '';
}

export function maybeUpgradePdfPreview(imgEl) {
  if (!imgEl || !imgEl.naturalWidth || !imgEl.naturalHeight) return;
  const maxDim = Math.max(imgEl.naturalWidth, imgEl.naturalHeight);
  if (maxDim >= 2200) return;
  const pdfUrl = getActivePdfSourceUrl();
  if (!pdfUrl) return;
  const upgradeUrl = `/api/pdf_preview?file=${encodeURIComponent(pdfUrl)}&page=1`;
  if (imgEl.dataset.upgradedSrc === upgradeUrl) return;
  imgEl.dataset.upgradedSrc = upgradeUrl;
  imgEl.src = upgradeUrl;
}

export function hidePdfCrispTile() {
  clearTimeout(state.pdfCrispTimer);
  state.pdfCrispTimer = null;
  if (state.pdfCrispAbort) {
    state.pdfCrispAbort.abort();
    state.pdfCrispAbort = null;
  }
  const tile = document.getElementById('pdfCrispTile');
  if (tile) tile.style.display = 'none';
}

export function getContainedImageRect(imgEl, scaleMult = 1) {
  if (!imgEl) return null;
  const r = imgEl.getBoundingClientRect();
  if (!r.width || !r.height) return null;
  const cs = getComputedStyle(imgEl);
  const bL = (parseFloat(cs.borderLeftWidth) || 0) * scaleMult;
  const bR = (parseFloat(cs.borderRightWidth) || 0) * scaleMult;
  const bT = (parseFloat(cs.borderTopWidth) || 0) * scaleMult;
  const bB = (parseFloat(cs.borderBottomWidth) || 0) * scaleMult;
  const cL = r.left + bL;
  const cT = r.top + bT;
  const cW = Math.max(1, r.width - bL - bR);
  const cH = Math.max(1, r.height - bT - bB);
  const natW = imgEl.naturalWidth || 0;
  const natH = imgEl.naturalHeight || 0;
  if (!natW || !natH) return { left: cL, top: cT, width: cW, height: cH };
  const natAspect = natW / natH;
  const boxAspect = cW / cH;
  let drawW = cW, drawH = cH, offX = 0, offY = 0;
  if (Math.abs(natAspect - boxAspect) > 0.001) {
    if (natAspect > boxAspect) {
      drawH = cW / natAspect;
      offY = (cH - drawH) / 2;
    } else {
      drawW = cH * natAspect;
      offX = (cW - drawW) / 2;
    }
  }
  return { left: cL + offX, top: cT + offY, width: drawW, height: drawH };
}

export function clearCommittedScale(imgEl) {
  if (!imgEl) return;
  imgEl._committedScale = 1.0;
  imgEl.style.width = '';
  imgEl.style.height = '';
  imgEl.style.maxWidth = '';
  imgEl.style.maxHeight = '';
  imgEl.style.flexShrink = '';
}

export function clearAllCommittedScales() {
  clearCommittedScale(document.getElementById('previewImg'));
  clearCommittedScale(document.getElementById('preview3dImg'));
}

export function commitCrispImageScale() {
  const pairs = [
    [document.getElementById('previewImg'), getEffectiveStateForImage('2d')],
    [document.getElementById('preview3dImg'), getEffectiveStateForImage('3d')],
  ];
  pairs.forEach(([imgEl, st]) => {
    if (!imgEl || imgEl.style.display === 'none' || !imgEl.offsetWidth) return;
    if (Math.abs(st.scale - 1.0) < 0.03) {
      clearCommittedScale(imgEl);
      imgEl.style.transform = `translate(${st.panX.toFixed(2)}px, ${st.panY.toFixed(2)}px) scale(1)`;
      return;
    }
    const prevCommit = imgEl._committedScale || 1.0;
    const fitW = imgEl.offsetWidth / prevCommit;
    if (!fitW || fitW < 10) return;
    imgEl.style.maxWidth = 'none';
    imgEl.style.maxHeight = 'none';
    imgEl.style.flexShrink = '0';
    imgEl.style.width = `${(fitW * st.scale).toFixed(2)}px`;
    imgEl.style.height = 'auto';
    imgEl._committedScale = st.scale;
    imgEl.style.transform = `translate(${st.panX.toFixed(2)}px, ${st.panY.toFixed(2)}px) scale(1)`;
  });
}

export async function renderCrispPdfTileNow() {
  const pane = document.getElementById('pane2d');
  const img = document.getElementById('previewImg');
  const tile = document.getElementById('pdfCrispTile');
  const st2 = state.viewStates['2d'];
  if (!pane || !img || !tile || pane.hidden || img.style.display === 'none' || st2.scale <= 1.15 || (state.previewDragging && state.activeDragPane === '2d')) {
    return;
  }
  const pdfUrl = getActivePdfSourceUrl();
  if (!pdfUrl) return;

  const relScale = st2.scale / (img._committedScale || 1.0);
  const pRect = pane.getBoundingClientRect();
  const iBox = getContainedImageRect(img, relScale);
  if (!pRect.width || !pRect.height || !iBox || !iBox.width || !iBox.height) return;

  const visL = Math.max(pRect.left, iBox.left);
  const visT = Math.max(pRect.top, iBox.top);
  const visR = Math.min(pRect.right, iBox.left + iBox.width);
  const visB = Math.min(pRect.bottom, iBox.top + iBox.height);
  const visW = visR - visL;
  const visH = visB - visT;
  if (visW < 24 || visH < 24) return;

  const u0 = Math.max(0, Math.min(0.999, (visL - iBox.left) / iBox.width));
  const v0 = Math.max(0, Math.min(0.999, (visT - iBox.top) / iBox.height));
  const u1 = Math.max(u0 + 0.001, Math.min(1, (visR - iBox.left) / iBox.width));
  const v1 = Math.max(v0 + 0.001, Math.min(1, (visB - iBox.top) / iBox.height));

  const superDpr = Math.min(2.5, Math.max(1.25, (window.devicePixelRatio || 1) * 1.25));
  const reqW = Math.min(2800, Math.max(96, Math.round(visW * superDpr)));
  const reqH = Math.min(2400, Math.max(96, Math.round(visH * superDpr)));
  const snapScale = st2.scale;
  const snapPanX = st2.panX;
  const snapPanY = st2.panY;

  if (state.pdfCrispAbort) state.pdfCrispAbort.abort();
  const ctrl = new AbortController();
  state.pdfCrispAbort = ctrl;
  const qs = new URLSearchParams({
    file: pdfUrl,
    page: '1',
    u0: u0.toFixed(6),
    v0: v0.toFixed(6),
    u1: u1.toFixed(6),
    v1: v1.toFixed(6),
    w: String(reqW),
    h: String(reqH),
  });

  try {
    const res = await fetch(`/api/pdf_preview?${qs.toString()}`, { signal: ctrl.signal });
    if (!res.ok) return;
    const blob = await res.blob();
    if (ctrl.signal.aborted) return;
    if (Math.abs(st2.scale - snapScale) > 0.002 || Math.abs(st2.panX - snapPanX) > 0.5 || Math.abs(st2.panY - snapPanY) > 0.5) {
      return;
    }
    const objUrl = URL.createObjectURL(blob);
    if (state.pdfCrispObjUrl) URL.revokeObjectURL(state.pdfCrispObjUrl);
    state.pdfCrispObjUrl = objUrl;
    tile.onload = () => {
      if (ctrl.signal.aborted || Math.abs(st2.scale - snapScale) > 0.002) return;
      const curRel = st2.scale / (img._committedScale || 1.0);
      const curPane = pane.getBoundingClientRect();
      const curImg = getContainedImageRect(img, curRel);
      if (!curImg) return;
      tile.style.left = `${(curImg.left + u0 * curImg.width - curPane.left).toFixed(2)}px`;
      tile.style.top = `${(curImg.top + v0 * curImg.height - curPane.top).toFixed(2)}px`;
      tile.style.width = `${((u1 - u0) * curImg.width).toFixed(2)}px`;
      tile.style.height = `${((v1 - v0) * curImg.height).toFixed(2)}px`;
      tile.style.display = 'block';
      state.pdfTileState = { scale: snapScale, panX: snapPanX, panY: snapPanY };
      if (state.loupeEnabled && state.lastStagePointer.clientX) {
        updateLoupeAt(state.lastStagePointer.clientX, state.lastStagePointer.clientY);
      }
    };
    tile.onerror = () => {
      tile.style.display = 'none';
    };
    tile.src = objUrl;
  } catch (err) {
    if (err && err.name === 'AbortError') return;
  }
}

export function schedulePdfCrispRender(delayMs = 70) {
  clearTimeout(state.pdfCrispTimer);
  const st2 = state.viewStates['2d'];
  if (st2.scale <= 1.15 || (state.previewDragging && state.activeDragPane === '2d')) {
    hidePdfCrispTile();
    return;
  }
  state.pdfCrispTimer = setTimeout(() => {
    state.pdfCrispTimer = null;
    renderCrispPdfTileNow();
  }, delayMs);
}

export function applyPreviewTransform() {
  const img = document.getElementById('previewImg');
  const img3d = document.getElementById('preview3dImg');
  const stage = document.getElementById('previewStage');
  const st2 = getEffectiveStateForImage('2d');
  const st3 = getEffectiveStateForImage('3d');
  if (img) {
    const s2 = st2.scale / (img._committedScale || 1.0);
    img.style.transform = `translate(${st2.panX.toFixed(2)}px, ${st2.panY.toFixed(2)}px) scale(${s2.toFixed(4)})`;
  }
  if (img3d) {
    const s3 = st3.scale / (img3d._committedScale || 1.0);
    img3d.style.transform = `translate(${st3.panX.toFixed(2)}px, ${st3.panY.toFixed(2)}px) scale(${s3.toFixed(4)})`;
  }
  const tile = document.getElementById('pdfCrispTile');
  if (tile && tile.style.display !== 'none') {
    const moved = Math.abs(st2.scale - state.pdfTileState.scale) > 0.004
      || Math.abs(st2.panX - state.pdfTileState.panX) > 0.6
      || Math.abs(st2.panY - state.pdfTileState.panY) > 0.6;
    if (moved) tile.style.display = 'none';
  }
  const activeKey = getActiveTransformKey(null);
  const activeSt = getPaneState(activeKey);
  if (stage) {
    stage.classList.toggle('can-pan', activeSt.scale > 1.02 && hasVisibleViewportImage(activeKey));
  }
  const readout = document.getElementById('zoomReadout');
  if (readout && !readout.classList.contains('is-scrubbing')) {
    readout.innerText = `${Math.round(activeSt.scale * 100)}%`;
  }
  updateMinimap();
}

export function startViewportLoop() {
  if (state.viewportRafId !== null) return;
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const step = () => {
    const keys = state.viewportMode === 'wipe' ? ['2d'] : ['2d', '3d'];
    const k = reduced ? 1 : 0.28;
    let allDone = true;

    keys.forEach((key) => {
      const st = state.viewStates[key];
      const draggingThis = state.previewDragging && state.activeDragPane === key;
      if (!draggingThis && (Math.abs(st.flingVelX) > 0.15 || Math.abs(st.flingVelY) > 0.15)) {
        st.targetPanX += st.flingVelX;
        st.targetPanY += st.flingVelY;
        st.flingVelX *= 0.89;
        st.flingVelY *= 0.89;
        const paneEl = document.getElementById(key === '3d' ? 'pane3d' : 'pane2d') || document.getElementById('previewStage');
        if (paneEl) {
          const maxX = Math.max(200, paneEl.clientWidth) * Math.max(0.8, st.scale * 0.75);
          const maxY = Math.max(200, paneEl.clientHeight) * Math.max(0.8, st.scale * 0.75);
          st.targetPanX = Math.max(-maxX, Math.min(maxX, st.targetPanX));
          st.targetPanY = Math.max(-maxY, Math.min(maxY, st.targetPanY));
        }
      } else {
        st.flingVelX = 0;
        st.flingVelY = 0;
      }

      st.scale += (st.targetScale - st.scale) * k;
      st.panX += (st.targetPanX - st.panX) * k;
      st.panY += (st.targetPanY - st.panY) * k;

      const done = !draggingThis
        && Math.abs(st.flingVelX) <= 0.15
        && Math.abs(st.flingVelY) <= 0.15
        && Math.abs(st.targetScale - st.scale) < 0.0008
        && Math.abs(st.targetPanX - st.panX) < 0.08
        && Math.abs(st.targetPanY - st.panY) < 0.08;

      if (done) {
        st.scale = st.targetScale;
        st.panX = st.targetPanX;
        st.panY = st.targetPanY;
      } else {
        allDone = false;
      }
    });

    syncWipeStatesIfNeeded();

    if (allDone) {
      commitCrispImageScale();
      applyPreviewTransform();
      if (state.viewStates['2d'].scale > 1.15) schedulePdfCrispRender(40);
      state.viewportRafId = null;
      return;
    }
    applyPreviewTransform();
    state.viewportRafId = requestAnimationFrame(step);
  };
  state.viewportRafId = requestAnimationFrame(step);
}

export function zoomAt(factor, clientX, clientY, explicitKey = null) {
  let key = explicitKey || getActiveTransformKey(clientX);
  if (!hasVisibleViewportImage(key)) {
    if (typeof clientX !== 'number' && !explicitKey && state.viewportMode === 'split') {
      const other = key === '3d' ? '2d' : '3d';
      if (hasVisibleViewportImage(other)) key = other;
      else return;
    } else {
      return;
    }
  }
  const st = state.viewStates[key];
  const paneEl = document.getElementById(key === '3d' ? 'pane3d' : 'pane2d') || document.getElementById('previewStage');
  const prevScale = st.targetScale || 1.0;
  const nextScale = Math.min(8.0, Math.max(0.4, prevScale * factor));
  if (nextScale <= 1.02) {
    st.targetPanX = 0;
    st.targetPanY = 0;
  } else if (paneEl) {
    const rect = paneEl.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const mx = (typeof clientX === 'number' ? clientX : cx) - cx;
    const my = (typeof clientY === 'number' ? clientY : cy) - cy;
    const ratio = nextScale / prevScale;
    st.targetPanX = mx - (mx - st.targetPanX) * ratio;
    st.targetPanY = my - (my - st.targetPanY) * ratio;
  }
  st.targetScale = nextScale;
  st.flingVelX = 0;
  st.flingVelY = 0;
  syncWipeStatesIfNeeded();
  startViewportLoop();
}

export function zoom(factor) {
  zoomAt(factor);
}

export function zoomToPreset(absScale) {
  const key = getActiveTransformKey(state.lastStagePointer.clientX || null);
  const st = getPaneState(key);
  zoomAt(absScale / (st.targetScale || 1), state.lastStagePointer.clientX || undefined, state.lastStagePointer.clientY || undefined, key);
}

export function resetZoom(instant = false, targetKey = null) {
  const keys = targetKey ? [targetKey] : ['2d', '3d'];
  let moved = false;
  keys.forEach((key) => {
    const st = state.viewStates[key];
    if (Math.abs(st.targetScale - 1.0) > 0.04 || Math.abs(st.targetPanX) > 2 || Math.abs(st.targetPanY) > 2) {
      moved = true;
    }
    st.targetScale = 1.0;
    st.targetPanX = 0;
    st.targetPanY = 0;
    st.flingVelX = 0;
    st.flingVelY = 0;
    if (instant) {
      st.scale = 1.0;
      st.panX = 0;
      st.panY = 0;
    }
  });
  syncWipeStatesIfNeeded();
  if (!targetKey || targetKey === '2d') hidePdfCrispTile();

  if (instant) {
    if (!targetKey && state.viewportRafId !== null) {
      cancelAnimationFrame(state.viewportRafId);
      state.viewportRafId = null;
    }
    if (!targetKey) {
      clearAllCommittedScales();
    } else {
      clearCommittedScale(document.getElementById(targetKey === '3d' ? 'preview3dImg' : 'previewImg'));
    }
    applyPreviewTransform();
  } else {
    if (moved) playTactileSound('fit');
    startViewportLoop();
  }
}

export function updateCoords(e) {
  const rect = e.currentTarget.getBoundingClientRect();
  const x = e.clientX - rect.left;
  const y = e.clientY - rect.top;
  const u = (x / rect.width).toFixed(2);
  const v = ((rect.height - y) / rect.height).toFixed(2);
  state.lastStagePointer = { clientX: e.clientX, clientY: e.clientY, uv: `U ${u}  V ${v}` };
  document.getElementById('coordsReadout').innerText = state.lastStagePointer.uv;
  const cx = document.getElementById('crosshairX');
  const cy = document.getElementById('crosshairY');
  if (cx) cx.style.top = `${Math.round(y)}px`;
  if (cy) cy.style.left = `${Math.round(x)}px`;
  if (state.viewportMode === 'split') {
    const prevSplit = state.activeSplitPane;
    getActiveTransformKey(e.clientX);
    if (state.activeSplitPane !== prevSplit) {
      applyPreviewTransform();
    }
  }
  if (state.loupeEnabled) updateLoupeAt(e.clientX, e.clientY);
}

export function setViewportMode(mode, btn, persist = true) {
  if (mode !== '2d' && mode !== '3d' && mode !== 'split' && mode !== 'wipe') mode = '2d';
  const changed = state.viewportMode !== mode;
  state.viewportMode = mode;
  if (persist) {
    try { localStorage.setItem('solidflow.layout.vmode', mode); } catch (e) {}
  }
  const applyMode = () => {
    document.querySelectorAll('[data-vmode]').forEach(b => {
      b.classList.toggle('active', b.dataset.vmode === mode);
    });
    const vSeg = document.querySelector('[data-vmode]')?.closest('.segmented');
    syncSegmentGlide(vSeg, !persist);
    const panes = document.getElementById('viewportPanes');
    const p2 = document.getElementById('pane2d');
    const p3 = document.getElementById('pane3d');
    const tag2 = document.getElementById('pane2dTag');
    const angleSel = document.getElementById('view3dAngleSelect');
    const wipeHandle = document.getElementById('wipeHandle');
    const wipeCtrls = document.getElementById('wipeControls');
    if (panes) panes.classList.toggle('is-wipe-mode', mode === 'wipe');
    if (p2) p2.hidden = (mode === '3d');
    if (p3) p3.hidden = (mode === '2d');
    if (tag2) tag2.hidden = (mode !== 'split' && mode !== 'wipe');
    if (angleSel) angleSel.style.display = (mode === '2d') ? 'none' : 'inline-block';
    if (wipeHandle) wipeHandle.hidden = (mode !== 'wipe');
    if (wipeCtrls) wipeCtrls.hidden = (mode !== 'wipe');
  };
  withViewTransition(applyMode, Boolean(persist && changed));
  if (mode === 'wipe') syncWipeStatesIfNeeded();
  hidePdfCrispTile();
  clearAllCommittedScales();
  applyPreviewTransform();
  if (changed && Math.max(state.viewStates['2d'].scale, state.viewStates['3d'].scale) > 1.05) {
    requestAnimationFrame(() => {
      commitCrispImageScale();
      applyPreviewTransform();
      if (state.viewStates['2d'].scale > 1.15) schedulePdfCrispRender(70);
    });
  }
  if (mode !== '2d') refresh3dPreview(false);
  requestAnimationFrame(() => updateMinimap());
}

export function loadPreviewImageWithHandoff(img, emptyEl, skeletonEl, src, onLoaded) {
  if (!img) return;
  if (!src) {
    img.dataset.loadingSrc = '';
    img.dataset.loadedSrc = '';
    img.classList.remove('is-loading-handoff');
    img.style.display = 'none';
    if (skeletonEl) skeletonEl.style.display = 'none';
    if (emptyEl) emptyEl.style.display = 'flex';
    return;
  }

  const reqSrc = String(src);
  img.dataset.loadingSrc = reqSrc;
  const cachedReady = img.dataset.loadedSrc === reqSrc && img.complete && img.naturalWidth > 0;
  if (!cachedReady) {
    img.classList.add('is-loading-handoff');
    if (skeletonEl) skeletonEl.style.display = 'flex';
  } else {
    img.classList.remove('is-loading-handoff');
    if (skeletonEl) skeletonEl.style.display = 'none';
  }
  if (emptyEl) emptyEl.style.display = 'none';

  const handleLoad = () => {
    if (img.dataset.loadingSrc !== reqSrc) return;
    img.dataset.loadedSrc = reqSrc;
    if (skeletonEl) skeletonEl.style.display = 'none';
    img.classList.remove('is-loading-handoff');
    if (!cachedReady) triggerHandoffReveal(img);
    onLoaded?.(img);
  };
  const handleError = () => {
    if (img.dataset.loadingSrc !== reqSrc) return;
    if (skeletonEl) skeletonEl.style.display = 'none';
    img.classList.remove('is-loading-handoff');
    img.style.display = 'none';
    if (emptyEl) emptyEl.style.display = 'flex';
  };

  img.onload = handleLoad;
  img.onerror = handleError;
  img.style.display = 'block';
  if (img.getAttribute('src') !== reqSrc) {
    img.src = reqSrc;
  }
  if (img.complete && img.naturalWidth > 0) {
    handleLoad();
  }
}

export async function refresh3dPreview(forceRender = false) {
  const img3d = document.getElementById('preview3dImg');
  const empty3d = document.getElementById('emptyPreview3d');
  const skeleton3d = document.getElementById('preview3dSkeleton');
  const skeletonLabel = document.getElementById('preview3dSkeletonLabel');
  const titleEl = document.getElementById('preview3dStatusTitle');
  const subEl = document.getElementById('preview3dStatusSub');
  const btn = document.getElementById('btnRefresh3d');
  if (!img3d || !empty3d) return;

  const jobId = state.activeSessionId || state.lastResumableJobId || '';
  const rawScHref = document.getElementById('btnDownloadSc')?.getAttribute('href') || '';
  const scHref = rawScHref.toLowerCase().endsWith('.sc') ? rawScHref : '';
  const session = getSession(jobId);
  const hasScInSession = Boolean(scHref) || Boolean(session && (session.outputs || []).some(o => o.kind === 'sc'));

  if (!jobId && !scHref) {
    img3d.style.display = 'none';
    if (skeleton3d) skeleton3d.style.display = 'none';
    empty3d.style.display = 'flex';
    if (titleEl) titleEl.innerText = 'No 3D Model Built Yet';
    if (subEl) subEl.innerText = 'Build or select a completed session to render a 3D view.';
    if (btn) btn.style.display = 'none';
    return;
  }
  if (!hasScInSession && !forceRender) {
    img3d.style.display = 'none';
    if (skeleton3d) skeleton3d.style.display = 'none';
    empty3d.style.display = 'flex';
    if (titleEl) titleEl.innerText = 'No .sc Artifact in Session';
    if (subEl) subEl.innerText = 'Run Build to generate SolidCraft 3D geometry.';
    if (btn) btn.style.display = 'none';
    return;
  }

  const seq = ++state._preview3dSeq;
  const angle = document.getElementById('view3dAngleSelect')?.value || 'iso';
  if (titleEl) titleEl.innerText = `Rendering ${angle.toUpperCase()} view...`;
  if (subEl) subEl.innerText = 'Capturing 3D B-Rep snapshot via SolidCraft headless renderer.';
  if (btn) btn.style.display = 'none';
  if (skeleton3d) {
    if (skeletonLabel) skeletonLabel.innerText = `Rendering ${angle.toUpperCase()} view...`;
    skeleton3d.style.display = 'flex';
    empty3d.style.display = 'none';
    img3d.classList.add('is-loading-handoff');
  }

  const url = `/api/preview_3d?job_id=${encodeURIComponent(jobId)}&sc=${encodeURIComponent(scHref)}&view=${encodeURIComponent(angle)}${forceRender ? `&t=${Date.now()}` : ''}`;
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    if (seq !== state._preview3dSeq) return;
    const objUrl = URL.createObjectURL(blob);
    if (img3d._objUrl) URL.revokeObjectURL(img3d._objUrl);
    img3d._objUrl = objUrl;
    img3d.onload = () => {
      if (seq !== state._preview3dSeq) return;
      if (skeleton3d) skeleton3d.style.display = 'none';
      img3d.classList.remove('is-loading-handoff');
      triggerHandoffReveal(img3d);
      updateMinimap();
    };
    img3d.onerror = () => {
      if (seq !== state._preview3dSeq) return;
      if (skeleton3d) skeleton3d.style.display = 'none';
      img3d.classList.remove('is-loading-handoff');
      img3d.style.display = 'none';
      empty3d.style.display = 'flex';
      if (titleEl) titleEl.innerText = '3D Render Unavailable';
      if (subEl) subEl.innerText = 'Failed to decode rendered snapshot.';
      if (btn && hasScInSession) btn.style.display = 'inline-flex';
    };
    img3d.src = objUrl;
    img3d.style.display = 'block';
    empty3d.style.display = 'none';
    updateMinimap();
  } catch (err) {
    if (seq !== state._preview3dSeq) return;
    if (skeleton3d) skeleton3d.style.display = 'none';
    img3d.classList.remove('is-loading-handoff');
    img3d.style.display = 'none';
    empty3d.style.display = 'flex';
    if (titleEl) titleEl.innerText = '3D Render Unavailable';
    if (subEl) subEl.innerText = 'No verified .sc solid found yet for this session.';
    if (btn && hasScInSession) btn.style.display = 'inline-flex';
  }
}

export function getActiveViewportImg(clientX = null) {
  const img2 = document.getElementById('previewImg');
  const img3 = document.getElementById('preview3dImg');
  const has2 = img2 && img2.style.display !== 'none' && img2.src;
  const has3 = img3 && img3.style.display !== 'none' && img3.src;
  if (state.viewportMode === '3d') return has3 ? img3 : null;
  if (state.viewportMode === 'split' && has3 && clientX !== null) {
    const p3Rect = document.getElementById('pane3d')?.getBoundingClientRect();
    if (p3Rect && clientX >= p3Rect.left) return img3;
  }
  if (state.viewportMode === 'wipe' && has3 && clientX !== null) {
    const wipeEl = document.getElementById('wipeHandle');
    const wRect = wipeEl && !wipeEl.hidden ? wipeEl.getBoundingClientRect() : null;
    if (wRect && clientX >= wRect.left) return img3;
  }
  return has2 ? img2 : (has3 ? img3 : null);
}

export function toggleLoupe(force) {
  state.loupeEnabled = typeof force === 'boolean' ? force : !state.loupeEnabled;
  const btn = document.getElementById('btnLoupeToggle');
  const loupe = document.getElementById('viewportLoupe');
  if (btn) btn.classList.toggle('btn-toggle-active', state.loupeEnabled);
  if (!state.loupeEnabled && loupe) {
    loupe.style.display = 'none';
  } else if (state.loupeEnabled && state.lastStagePointer.clientX) {
    updateLoupeAt(state.lastStagePointer.clientX, state.lastStagePointer.clientY);
  }
}

export function updateLoupeAt(clientX, clientY) {
  const loupe = document.getElementById('viewportLoupe');
  const stage = document.getElementById('previewStage');
  if (!loupe || !stage || !state.loupeEnabled) return;
  const activeImg = getActiveViewportImg(clientX);
  if (!activeImg) {
    loupe.style.display = 'none';
    return;
  }
  const sRect = stage.getBoundingClientRect();
  let loupeImg = activeImg;
  let iRect = activeImg.getBoundingClientRect();
  if (activeImg.id === 'previewImg') {
    const tile = document.getElementById('pdfCrispTile');
    if (tile && tile.style.display !== 'none' && tile.src) {
      const tRect = tile.getBoundingClientRect();
      if (clientX >= tRect.left && clientX <= tRect.right && clientY >= tRect.top && clientY <= tRect.bottom) {
        loupeImg = tile;
        iRect = tRect;
      }
    }
  }
  if (clientX < iRect.left - 24 || clientX > iRect.right + 24 || clientY < iRect.top - 24 || clientY > iRect.bottom + 24) {
    loupe.style.display = 'none';
    return;
  }
  const loupeScale = 2.6;
  const half = 88;
  loupe.style.display = 'block';
  loupe.style.left = `${clientX - sRect.left}px`;
  loupe.style.top = `${clientY - sRect.top}px`;
  loupe.style.backgroundImage = `url("${loupeImg.currentSrc || loupeImg.src}")`;
  loupe.style.backgroundSize = `${(iRect.width * loupeScale).toFixed(1)}px ${(iRect.height * loupeScale).toFixed(1)}px`;
  const bgX = half - (clientX - iRect.left) * loupeScale;
  const bgY = half - (clientY - iRect.top) * loupeScale;
  loupe.style.backgroundPosition = `${bgX.toFixed(1)}px ${bgY.toFixed(1)}px`;
  loupe.style.backgroundColor = activeImg.id === 'preview3dImg' ? '#0F172A' : '#FFFFFF';
}

export function updateMinimap() {
  const mini = document.getElementById('viewportMinimap');
  const thumb = document.getElementById('minimapThumb');
  const rectEl = document.getElementById('minimapRect');
  const stage = document.getElementById('previewStage');
  if (!mini || !thumb || !rectEl || !stage) return;
  const activeKey = getActiveTransformKey(null);
  const st = getPaneState(activeKey);
  const imgId = activeKey === '3d' ? 'preview3dImg' : 'previewImg';
  const activeImg = hasVisibleViewportImage(activeKey) ? document.getElementById(imgId) : null;
  if (!activeImg || !activeImg.src || Math.max(st.scale, st.targetScale) <= 1.3) {
    mini.classList.remove('visible');
    return;
  }
  if (thumb.src !== (activeImg.currentSrc || activeImg.src)) {
    thumb.src = activeImg.currentSrc || activeImg.src;
  }
  const paneRect = (activeImg.closest('.viewport-pane') || stage).getBoundingClientRect();
  const imgRect = activeImg.getBoundingClientRect();
  if (!imgRect.width || !imgRect.height || !paneRect.width) return;

  const u0 = Math.max(0, Math.min(1, (paneRect.left - imgRect.left) / imgRect.width));
  const v0 = Math.max(0, Math.min(1, (paneRect.top - imgRect.top) / imgRect.height));
  const u1 = Math.max(0, Math.min(1, (paneRect.right - imgRect.left) / imgRect.width));
  const v1 = Math.max(0, Math.min(1, (paneRect.bottom - imgRect.top) / imgRect.height));

  const mW = mini.clientWidth || 126;
  const mH = mini.clientHeight || 86;
  const imgAspect = imgRect.width / imgRect.height;
  const boxAspect = mW / mH;
  let drawW = mW, drawH = mH, offX = 0, offY = 0;
  if (imgAspect > boxAspect) {
    drawH = mW / imgAspect;
    offY = (mH - drawH) / 2;
  } else {
    drawW = mH * imgAspect;
    offX = (mW - drawW) / 2;
  }
  rectEl.style.left = `${(offX + u0 * drawW).toFixed(1)}px`;
  rectEl.style.top = `${(offY + v0 * drawH).toFixed(1)}px`;
  rectEl.style.width = `${Math.max(8, (u1 - u0) * drawW).toFixed(1)}px`;
  rectEl.style.height = `${Math.max(8, (v1 - v0) * drawH).toFixed(1)}px`;
  mini.classList.add('visible');
}

export function teleportFromMinimap(clientX, clientY) {
  const mini = document.getElementById('viewportMinimap');
  const activeKey = getActiveTransformKey(null);
  const st = getPaneState(activeKey);
  const activeImg = hasVisibleViewportImage(activeKey)
    ? document.getElementById(activeKey === '3d' ? 'preview3dImg' : 'previewImg')
    : null;
  if (!mini || !activeImg) return;
  const mRect = mini.getBoundingClientRect();
  const imgRect = activeImg.getBoundingClientRect();
  if (!imgRect.width || !imgRect.height) return;
  const mW = mRect.width, mH = mRect.height;
  const imgAspect = imgRect.width / imgRect.height;
  const boxAspect = mW / mH;
  let drawW = mW, drawH = mH, offX = 0, offY = 0;
  if (imgAspect > boxAspect) {
    drawH = mW / imgAspect;
    offY = (mH - drawH) / 2;
  } else {
    drawW = mH * imgAspect;
    offX = (mW - drawW) / 2;
  }
  const nx = Math.max(0, Math.min(1, (clientX - mRect.left - offX) / drawW));
  const ny = Math.max(0, Math.min(1, (clientY - mRect.top - offY) / drawH));
  const scaleFactor = (st.targetScale || 1) / (st.scale || 1);
  st.targetPanX = (0.5 - nx) * imgRect.width * scaleFactor;
  st.targetPanY = (0.5 - ny) * imgRect.height * scaleFactor;
  st.flingVelX = 0;
  st.flingVelY = 0;
  syncWipeStatesIfNeeded();
  startViewportLoop();
}

export function updateOnionOpacity(val) {
  const panes = document.getElementById('viewportPanes');
  if (panes) panes.style.setProperty('--onion-opacity', String(Math.max(0.1, Math.min(1, Number(val) / 100))));
}

export function openStageContextMenu(clientX, clientY) {
  const menu = document.getElementById('stageContextMenu');
  if (!menu) return;
  state.lastStagePointer = { ...state.lastStagePointer, clientX, clientY };
  if (state.viewportMode === 'split') getActiveTransformKey(clientX);
  menu.hidden = false;
  const maxX = Math.max(12, window.innerWidth - 224);
  const maxY = Math.max(12, window.innerHeight - 290);
  menu.style.left = `${Math.min(clientX, maxX)}px`;
  menu.style.top = `${Math.min(clientY, maxY)}px`;
}

export function closeStageContextMenu() {
  const menu = document.getElementById('stageContextMenu');
  if (menu) menu.hidden = true;
}

export function copyLastStageCoords() {
  const text = state.lastStagePointer.uv || 'U 0.00  V 0.00';
  copyTextToClipboard(text);
  showToast(`Copied cursor coordinates (${text})`, 'info', 2000);
}

export function initStageInspectionTools() {
  // 1. Raycast Spotlight hover tracking
  document.addEventListener('pointermove', (event) => {
    const host = event.target && event.target.closest
      ? event.target.closest('.surface-card, .attachment-card, .cmdk-modal')
      : null;
    if (!host) return;
    const rect = host.getBoundingClientRect();
    host.style.setProperty('--mx', `${(event.clientX - rect.left).toFixed(0)}px`);
    host.style.setProperty('--my', `${(event.clientY - rect.top).toFixed(0)}px`);
  }, { passive: true });

  // 2. Sonner Toast Deck hover fan-out
  const deck = document.getElementById('toastDeck');
  if (deck) {
    deck.addEventListener('mouseenter', () => relayoutToasts(true));
    deck.addEventListener('mouseleave', () => relayoutToasts(false));
  }

  // 3. Scrubbable Zoom Readout
  const zReadout = document.getElementById('zoomReadout');
  if (zReadout) {
    zReadout.addEventListener('dblclick', () => resetZoom(false, state.viewportMode === 'split' ? getActiveTransformKey(null) : null));
    zReadout.addEventListener('mousedown', (event) => {
      const scrubKey = getActiveTransformKey(null);
      if (event.button !== 0 || !hasVisibleViewportImage(scrubKey)) return;
      event.preventDefault();
      zReadout.classList.add('is-scrubbing');
      const st = getPaneState(scrubKey);
      const startX = event.clientX;
      const startScale = st.targetScale || 1.0;
      const move = (mv) => {
        const sensitivity = mv.shiftKey ? 0.0025 : 0.008;
        const dx = mv.clientX - startX;
        const nextScale = Math.min(8.0, Math.max(0.4, startScale * Math.exp(dx * sensitivity)));
        st.targetScale = nextScale;
        if (nextScale <= 1.02) {
          st.targetPanX = 0;
          st.targetPanY = 0;
        }
        syncWipeStatesIfNeeded();
        zReadout.innerText = `${Math.round(nextScale * 100)}%`;
        startViewportLoop();
      };
      const up = () => {
        zReadout.classList.remove('is-scrubbing');
        commitCrispImageScale();
        applyPreviewTransform();
        if (state.viewStates['2d'].scale > 1.15) schedulePdfCrispRender(50);
        window.removeEventListener('mousemove', move);
        window.removeEventListener('mouseup', up);
      };
      window.addEventListener('mousemove', move);
      window.addEventListener('mouseup', up);
    });
  }

  // 4. Curtain Wipe Compare Drag Handle
  const wipeHandle = document.getElementById('wipeHandle');
  const panes = document.getElementById('viewportPanes');
  if (wipeHandle && panes) {
    wipeHandle.addEventListener('mousedown', (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      event.stopPropagation();
      const updateWipe = (mv) => {
        const r = panes.getBoundingClientRect();
        if (!r.width) return;
        const pct = Math.max(4, Math.min(96, ((mv.clientX - r.left) / r.width) * 100));
        panes.style.setProperty('--wipe-pct', `${pct.toFixed(1)}%`);
        wipeHandle.style.left = `${pct.toFixed(1)}%`;
      };
      const stopWipe = () => {
        window.removeEventListener('mousemove', updateWipe);
        window.removeEventListener('mouseup', stopWipe);
      };
      window.addEventListener('mousemove', updateWipe);
      window.addEventListener('mouseup', stopWipe);
    });
  }

  // 5. Minimap Click / Drag Teleport
  const mini = document.getElementById('viewportMinimap');
  if (mini) {
    let miniDrag = false;
    mini.addEventListener('mousedown', (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      event.stopPropagation();
      miniDrag = true;
      teleportFromMinimap(event.clientX, event.clientY);
    });
    window.addEventListener('mousemove', (event) => {
      if (miniDrag) teleportFromMinimap(event.clientX, event.clientY);
    });
    window.addEventListener('mouseup', () => { miniDrag = false; });
  }

  // 6. Stage Loupe Leave & Right-Click Context Menu
  const stage = document.getElementById('previewStage');
  if (stage) {
    stage.addEventListener('mouseleave', () => {
      const loupe = document.getElementById('viewportLoupe');
      if (loupe) loupe.style.display = 'none';
    });
    stage.addEventListener('contextmenu', (event) => {
      event.preventDefault();
      openStageContextMenu(event.clientX, event.clientY);
    });
  }
}

export function resetActivePaneZoom() {
  resetZoom(false, state.viewportMode === 'split' ? getActiveTransformKey(state.lastStagePointer.clientX) : null);
}
