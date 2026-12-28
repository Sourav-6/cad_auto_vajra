/* Application entrypoint: binds inline DOM handlers and initializes the workbench. */

import { state } from './state.js';
import { appendLog, applyConsoleSearchFilter, applyTheme, clearConsoleSearch, copyMetricVolume, getCurrentTheme, initInteractiveFeedback, initVerifyPhase, loadSfxPreference, setConsoleFilter, setVerifyPhase, toggleConsoleCollapse, toggleConsoleSearch, toggleSfx, toggleTheme, updateAllGlideIndicators, wireSearchExpandControl } from './feedback.js';
import { closeAdminDashboard, createAdminUser, filterAdminUsersList, initAuth, loadAdminSessionDetail, loadAdminUsageSummary, logoutUser, openAdminDashboard, renderAdminSelectedUserSessions, setAdminSessionFilter, setAdminTab, setAuthMode, submitAuthForm } from './auth.js';
import { applyPreviewTransform, clearAllCommittedScales, closeStageContextMenu, commitCrispImageScale, copyLastStageCoords, getActiveTransformKey, getPaneState, hasVisibleViewportImage, hidePdfCrispTile, initStageInspectionTools, refresh3dPreview, resetActivePaneZoom, resetZoom, schedulePdfCrispRender, setViewportMode, startViewportLoop, syncWipeStatesIfNeeded, toggleLoupe, updateCoords, updateOnionOpacity, zoom, zoomAt, zoomToPreset } from './viewport.js';
import { applyPreset, clearAllAttachments, clearFileSelection, clearPresetActive, handleFilesSelected, initDropzone, navSheet, renderAttachmentsTray, selectPreview } from './attachments.js';
import { applyClarification, closeClarificationModal } from './clarification.js';
import { copyHistoryEventText, downloadMeasurementAnalyticsPdf, fillSuggestedChatReply, initHistoryRail, loadSessionHistory, openClarificationModalFromChat, reuseHistoryResponse, scrollChatToLatest, setAnalyticsView, setHistoryFilter, setMeasurementTableCategory, setMeasurementTableSearch, submitChatComposer, toggleAnalyticsPanel, toggleHistoryRail, toggleRailWidthPreset } from './history_rail.js';
import { applyKernelUiState, closeModelPicker, initModelPicker, loadApiOptions, loadCodexOptions, onCodexModelChanged, pingOpenCode, refreshStatus, setEngine, setKernel, setPace, switchAgentTab, toggleCodexParamsDrawer, toggleModelPicker, toggleSysStatusPopover, updateCodexParamsSummary } from './engines.js';
import { approveReview, clearSessionSearch, initSessionSearch, loadSessions, startNewSession, toggleSessionHistory, toggleSessionSearch } from './sessions.js';
import { copyChatGPTSystemPrompt, executeChatGPTCode, loadExampleChatGPTCode, stopBuild, triggerBuild, triggerBuildIfIdle } from './builds.js';
import { closeCommandPalette, initCommandPaletteAndHotkeys, initResizableLayout, openCommandPalette, openOutputDirectory, switchInspectorTab } from './ui.js';

// Expose handlers referenced by inline HTML on* attributes under <script type="module">
Object.assign(window, {
  applyClarification,
  applyPreset,
  approveReview,
  clearAllAttachments,
  closeAdminDashboard,
  createAdminUser,
  filterAdminUsersList,
  loadAdminSessionDetail,
  loadAdminUsageSummary,
  logoutUser,
  openAdminDashboard,
  renderAdminSelectedUserSessions,
  setAdminSessionFilter,
  setAdminTab,
  setAuthMode,
  submitAuthForm,
  clearConsoleSearch,
  clearFileSelection,
  clearPresetActive,
  clearSessionSearch,
  closeClarificationModal,
  closeCommandPalette,
  closeStageContextMenu,
  copyHistoryEventText,
  copyChatGPTSystemPrompt,
  copyLastStageCoords,
  copyMetricVolume,
  downloadMeasurementAnalyticsPdf,
  executeChatGPTCode,
  fillSuggestedChatReply,
  getActiveTransformKey,
  handleFilesSelected,
  loadApiOptions,
  loadCodexOptions,
  loadExampleChatGPTCode,
  loadSessionHistory,
  navSheet,
  onCodexModelChanged,
  openClarificationModalFromChat,
  openCommandPalette,
  openOutputDirectory,
  pingOpenCode,
  refresh3dPreview,
  refreshStatus,
  resetActivePaneZoom,
  resetZoom,
  reuseHistoryResponse,
  scrollChatToLatest,
  setAnalyticsView,
  setConsoleFilter,
  setEngine,
  setHistoryFilter,
  setKernel,
  setMeasurementTableCategory,
  setMeasurementTableSearch,
  setPace,
  setVerifyPhase,
  setViewportMode,
  startNewSession,
  stopBuild,
  submitChatComposer,
  switchAgentTab,
  switchInspectorTab,
  toggleAnalyticsPanel,
  toggleCodexParamsDrawer,
  toggleConsoleCollapse,
  toggleConsoleSearch,
  toggleHistoryRail,
  toggleLoupe,
  toggleModelPicker,
  toggleRailWidthPreset,
  toggleSessionHistory,
  toggleSessionSearch,
  toggleSfx,
  toggleSysStatusPopover,
  toggleTheme,
  triggerBuild,
  triggerBuildIfIdle,
  updateCodexParamsSummary,
  updateCoords,
  updateOnionOpacity,
  zoom,
  zoomToPreset,
});
window.addEventListener('DOMContentLoaded', () => {
  applyTheme(getCurrentTheme(), false);
  loadSfxPreference();
  initVerifyPhase();
  initInteractiveFeedback();
  initSessionSearch();
  wireSearchExpandControl({
    wrapId: 'consoleSearchExpand',
    inputId: 'consoleSearchInput',
    onQuery: (q) => {
      state.consoleSearchQuery = q;
      applyConsoleSearchFilter();
    },
  });
  initDropzone();
  initResizableLayout();
  initStageInspectionTools();
  initModelPicker();
  initCommandPaletteAndHotkeys();
  try {
    const savedVmode = localStorage.getItem('solidflow.layout.vmode');
    if (savedVmode === '2d' || savedVmode === '3d' || savedVmode === 'split' || savedVmode === 'wipe') {
      setViewportMode(savedVmode, null, false);
    }
  } catch (e) {}
  setEngine(state.buildEngine, document.querySelector(`[data-engine="${state.buildEngine}"]`), true);
  renderAttachmentsTray();
  selectPreview(0);
  applyKernelUiState();
  requestAnimationFrame(() => updateAllGlideIndicators(true));
  const handleViewportResize = () => {
    updateAllGlideIndicators(true);
    hidePdfCrispTile();
    clearAllCommittedScales();
    applyPreviewTransform();
    if (Math.max(state.viewStates['2d'].scale, state.viewStates['3d'].scale) > 1.05) {
      requestAnimationFrame(() => {
        commitCrispImageScale();
        applyPreviewTransform();
        if (state.viewStates['2d'].scale > 1.15) schedulePdfCrispRender(90);
      });
    }
  };
  window.addEventListener('resize', handleViewportResize);
  initAuth(() => {
    refreshStatus();
    initHistoryRail();
    loadSessions();
  });
  const stage = document.getElementById('previewStage');
  if (stage && window.ResizeObserver) {
    let lastStageW = stage.clientWidth;
    let lastStageH = stage.clientHeight;
    new ResizeObserver(() => {
      const nw = stage.clientWidth;
      const nh = stage.clientHeight;
      if (Math.abs(nw - lastStageW) > 1 || Math.abs(nh - lastStageH) > 1) {
        lastStageW = nw;
        lastStageH = nh;
        handleViewportResize();
      }
    }).observe(stage);
  }
  if (stage) {
    stage.addEventListener('wheel', (event) => {
      if (!hasVisibleViewportImage()) return;
      event.preventDefault();
      zoomAt(event.deltaY < 0 ? 1.14 : 0.88, event.clientX, event.clientY);
    }, { passive: false });
    stage.addEventListener('dblclick', (event) => {
      const clickKey = getActiveTransformKey(event.clientX);
      if (!hasVisibleViewportImage(clickKey)) return;
      const st = getPaneState(clickKey);
      if (Math.abs(st.targetScale - 1.0) < 0.08) {
        zoomAt(1.65 / (st.targetScale || 1), event.clientX, event.clientY, clickKey);
      } else {
        resetZoom(false, state.viewportMode === 'split' ? clickKey : null);
      }
    });
    stage.addEventListener('mousedown', (event) => {
      const dragKey = getActiveTransformKey(event.clientX);
      const st = getPaneState(dragKey);
      if (event.button !== 0 || Math.max(st.scale, st.targetScale) <= 1.02 || !hasVisibleViewportImage(dragKey)) return;
      state.previewDragging = true;
      state.activeDragPane = dragKey;
      st.flingVelX = 0;
      st.flingVelY = 0;
      state.lastPanMoveTs = performance.now();
      state.previewDragStartX = event.clientX - st.panX;
      state.previewDragStartY = event.clientY - st.panY;
      stage.classList.add('is-panning');
    });
    window.addEventListener('mousemove', (event) => {
      if (!state.previewDragging || !state.activeDragPane) return;
      const st = getPaneState(state.activeDragPane);
      const now = performance.now();
      const dt = Math.max(4, now - state.lastPanMoveTs);
      const nextX = event.clientX - state.previewDragStartX;
      const nextY = event.clientY - state.previewDragStartY;
      const dx = nextX - st.panX;
      const dy = nextY - st.panY;
      st.panX = nextX;
      st.panY = nextY;
      st.targetPanX = nextX;
      st.targetPanY = nextY;
      st.flingVelX = (dx / dt) * 16;
      st.flingVelY = (dy / dt) * 16;
      syncWipeStatesIfNeeded();
      state.lastPanMoveTs = now;
      applyPreviewTransform();
    });
    window.addEventListener('mouseup', () => {
      if (!state.previewDragging) return;
      const draggedKey = state.activeDragPane;
      const st = getPaneState(draggedKey || '2d');
      state.previewDragging = false;
      state.activeDragPane = null;
      stage.classList.remove('is-panning');
      if (performance.now() - state.lastPanMoveTs > 90) {
        st.flingVelX = 0;
        st.flingVelY = 0;
        syncWipeStatesIfNeeded();
      }
      startViewportLoop();
    });
  }
  document.addEventListener('click', (event) => {
    const popover = document.getElementById('sessionHistory');
    if (popover && !popover.hidden && !popover.contains(event.target) && !event.target.closest('#btnSessionHistory')) {
      popover.hidden = true;
    }
    const sysPop = document.getElementById('sysStatusPopover');
    if (sysPop && !sysPop.hidden && !sysPop.contains(event.target) && !event.target.closest('#sysStatusWrap')) {
      toggleSysStatusPopover(false);
    }
    const ctxMenu = document.getElementById('stageContextMenu');
    if (ctxMenu && !ctxMenu.hidden && !ctxMenu.contains(event.target)) {
      closeStageContextMenu();
    }
    const modelPop = document.getElementById('modelPickerPopover');
    if (modelPop && !modelPop.hidden && !modelPop.contains(event.target)) {
      closeModelPicker();
    }
  });
  appendLog('[SYSTEM] SolidFlow CAD workbench ready. Press Ctrl+K for Command Palette.', 'muted');
});
