import { studioActions, state, DEFAULT_BUILD_BTN_HTML, DEFAULT_STOP_BTN_HTML, getSession, kernelLabel, shortPartName } from './state.js';
import { appendLog, appendLogLink, getVerifyPhase, playTactileSound, showToast } from './feedback.js';
import { applyMetrics, logValidation, renderUsagePanel, resetMetrics, resetPipelineRail, setApproveReviewVisible, setExports, setPipelineStage, syncPipelineFromStageLabel, updateLiveOperations } from './telemetry.js';
import { refresh3dPreview } from './viewport.js';
import { getSelectedFiles } from './attachments.js';
import { deduplicatePromptLines, extractReviewText, presentNeedsInput, renderVerificationDialog, resetClarification } from './clarification.js';
import { restoreBuildButton, setEngine, setKernel } from './engines.js';
import { askSessionName, defaultSessionName, finishLiveSession, markLiveSession, noteLiveSession, scheduleSessionRefresh, setSessionStage } from './sessions.js';

function handleBuildDoubt(data, resolvedJobId) {
  const reviewText = extractReviewText(data);
  if (!data?.needs_input && !reviewText) return;
  const sig = `${resolvedJobId || ''}::${reviewText}`;
  const repeatPrompt = Boolean(sig && state._lastAutoPoppedDoubtKey === sig && state.clarificationJobId === resolvedJobId);
  state._lastAutoPoppedDoubtKey = sig;
  presentNeedsInput({
    ...data,
    job_id: resolvedJobId,
    clarification: reviewText,
    _repeatPrompt: repeatPrompt,
  });
}

export function triggerBuild(resumeJobId = null) {

  if (state.activeBuildId) {
    appendLog('[BUILD] A build is already running. Stop it before starting another.', 'warning');
    return;
  }
  if (state.buildKernel === 'solidworks' && state.buildEngine === 'local') {
    const msg = 'Blueprint + SolidWorks is deferred to M4. Choose Codex ACP or API.';
    showToast(msg, 'error');
    appendLog(`[KERNEL] ${msg}`, 'warning');
    return;
  }
  if (state.buildKernel === 'solidworks' && state.solidworksStatus && !state.solidworksStatus.available) {
    const msg = state.solidworksStatus.reason || 'SolidWorks backend is unavailable on this machine.';
    showToast(msg, 'error');
    appendLog(`[KERNEL] ${msg}`, 'warning');
    return;
  }
  // If no explicit resume job was requested but the active session has a
  // checkpoint (stopped / failed / timed out / review_required), fall back to
  // resuming that session so "Build" continues where the last attempt left off.
  if (!resumeJobId) {
    const active = getSession(state.activeSessionId);
    const activeEngine = active && (active.engine === 'api' || active.engine === 'codex' || active.engine === 'local')
      ? active.engine
      : '';
    const curNames = getSelectedFiles().map(f => String(f.uploadedName || f.name || '').toLowerCase()).filter(Boolean);
    const prevNames = Array.isArray(active?.drawings) ? active.drawings.map(n => String(n).toLowerCase()) : [];
    const sameDrawingSet = curNames.length === 0 || prevNames.length === 0
      || (curNames.length === prevNames.length && curNames.every(n => prevNames.includes(n)));
    if (active && active.has_checkpoint && active.resumable && sameDrawingSet && (!activeEngine || activeEngine === state.buildEngine)) {
      resumeJobId = state.activeSessionId;
    }
  }
  if (resumeJobId) {
    const resumeSession = getSession(resumeJobId);
    const resumeEngine = resumeSession && (resumeSession.engine === 'api' || resumeSession.engine === 'codex' || resumeSession.engine === 'local')
      ? resumeSession.engine
      : '';
    if (resumeEngine && resumeEngine !== state.buildEngine) {
      const seg = document.querySelector(`[data-engine="${resumeEngine}"]`);
      if (seg) setEngine(resumeEngine, seg, true);
    }
    const resumeKernel = resumeSession && resumeSession.backend === 'solidworks' ? 'solidworks' : 'solidcraft';
    if (resumeKernel !== state.buildKernel) {
      setKernel(resumeKernel, document.querySelector(`[data-kernel="${resumeKernel}"]`), true);
    }
  }
  if (!resumeJobId && !state.pendingSessionName) {
    const active = getSession(state.activeSessionId);
    if (active) {
      state.pendingSessionId = state.activeSessionId;
      state.pendingSessionName = active.name || defaultSessionName();
    } else {
      const entered = askSessionName();
      if (entered === null) return;
      state.pendingSessionName = entered;
    }
  }
  const sessionName = resumeJobId ? '' : state.pendingSessionName;
  const sessionId = resumeJobId ? '' : state.pendingSessionId;
  const btn = document.getElementById('btnBuild');
  btn.disabled = true;
  const isResume = Boolean(resumeJobId);
  btn.innerHTML = `<span style="display:inline-block; animation: spin 1s infinite linear;">↻</span> ${isResume ? `Resuming remaining work in ${kernelLabel()}...` : `Building in ${kernelLabel()}...`}`;

  state.stopRequested = false;
  state.activeBuildId = (window.crypto && crypto.randomUUID)
    ? crypto.randomUUID().slice(0, 12)
    : ('b_' + Date.now().toString(36));

  const stopBtn = document.getElementById('btnStopBuild');
  if (stopBtn) {
    stopBtn.style.display = 'inline-flex';
    stopBtn.disabled = false;
    stopBtn.innerHTML = DEFAULT_STOP_BTN_HTML;
  }

  const activeModel = state.buildEngine === 'codex'
    ? (document.getElementById('codexModelSelect')?.value || 'gpt-6.2-astra')
    : state.buildEngine === 'api'
      ? ((document.getElementById('apiModelSelect')?.value || '').trim())
      : document.getElementById('modelSelect').value;
  if (state.buildEngine === 'api' && !activeModel) {
    showToast('Enter or select an API model first (then you can Sync to load options).', 'error');
    appendLog('[API] No model selected. Type a model id (e.g. gpt-4.1, google/gemini-2.5-pro, gemini-2.5-pro).', 'warning');
    const inp = document.getElementById('apiModelSelect');
    if (inp) inp.focus();
    state.activeBuildId = null;
    btn.disabled = false;
    btn.innerHTML = DEFAULT_BUILD_BTN_HTML;
    if (stopBtn) {
      stopBtn.style.display = 'none';
      stopBtn.disabled = false;
      stopBtn.innerHTML = DEFAULT_STOP_BTN_HTML;
    }
    return;
  }
  const activeReasoning = state.buildEngine === 'codex'
    ? (document.getElementById('codexPowerSelect')?.value || 'high')
    : '';
  const activeFast = state.buildEngine === 'codex'
    ? (document.getElementById('codexFastSelect')?.value || 'off')
    : 'off';
  const isAgentEngine = state.buildEngine === 'codex' || state.buildEngine === 'api';
  const usageLabel = state.buildEngine === 'codex'
    ? `${activeModel} · ${activeReasoning}`
    : state.buildEngine === 'api'
      ? (activeModel || 'API engine')
      : 'Local Blueprint';
  const bar = document.getElementById('progressBar');
  bar.style.width = '5%';
  resetPipelineRail();
  setPipelineStage(1, 'is-active');
  const clarificationTarget = String(resumeJobId || state.pendingSessionId || state.activeSessionId || '');
  if (clarificationTarget) state.dismissedClarifications.delete(clarificationTarget);
  state._lastAutoPoppedDoubtKey = '';
  resetClarification();
  studioActions.syncChatComposerState?.();

  const metricStatus = document.getElementById('metricStatus');
  state.validationLogged = false;
  resetMetrics();
  if (metricStatus) {
    metricStatus.style.color = 'var(--accent)';
    metricStatus.innerText = 'Building';
  }
  renderUsagePanel({
    model: usageLabel,
    context_used: 0,
    context_size: 0,
    total_tokens: 0,
    is_final: !isAgentEngine,
    is_local: !isAgentEngine,
  });

  const promptInput = document.getElementById('designPrompt');
  let prompt = promptInput ? deduplicatePromptLines(promptInput.value) : '';
  if (promptInput && prompt !== promptInput.value.trim()) {
    promptInput.value = prompt;
  }

  const selectedFiles = getSelectedFiles();
  const selectedNames = selectedFiles.map(f => f.uploadedName || f.name).filter(Boolean);
  const filename = selectedNames[0] || '';

  const provisionalPart = filename
    ? filename.replace(/\.[^.]+$/, '')
    : (prompt ? prompt.slice(0, 48) : '');
  if (provisionalPart) {
    const partEl = document.getElementById('metricPart');
    if (partEl) partEl.innerText = shortPartName(provisionalPart);
  }

  let customCode = '';
  const chatgptInput = document.getElementById('chatgptCodeInput');
  if (chatgptInput && chatgptInput.value.trim() && document.getElementById('chatgptPane').style.display !== 'none') {
    customCode = chatgptInput.value.trim();
  }

  const targetDesc = selectedNames.length > 1
    ? `${selectedNames.length} files (${selectedNames.join(', ')})`
    : (filename || prompt || 'Custom CAD Model');
  const nameLabel = sessionName ? ` session "${sessionName}"` : '';
  const engineDesc = (state.buildEngine === 'codex'
    ? `Codex ACP (${activeModel} · ${activeReasoning}${activeFast === 'on' ? ' · fast' : ''})`
    : state.buildEngine === 'api'
      ? `API Engine (${activeModel || 'server default model'})`
      : 'Blueprint Engine') + ` · ${kernelLabel()} kernel`;
  appendLog(`[BUILD] ${resumeJobId ? `Resuming checkpoint ${resumeJobId} (continuing remaining work) with ` : 'Starting '}${engineDesc} build${nameLabel} for ${targetDesc}`, 'cherry');

  // When resuming from the active session's checkpoint, forward the session id
  // so the server can tie the build back to the right job folder.
  const effectiveSessionId = resumeJobId ? resumeJobId : sessionId;
  const sseUrl = `/api/stream_build?build_id=${encodeURIComponent(state.activeBuildId)}&resume_job=${encodeURIComponent(resumeJobId || '')}&session_id=${encodeURIComponent(effectiveSessionId || '')}&session_name=${encodeURIComponent(sessionName || '')}&engine=${encodeURIComponent(state.buildEngine)}&kernel=${encodeURIComponent(state.buildKernel)}&model=${encodeURIComponent(activeModel)}&reasoning=${encodeURIComponent(activeReasoning)}&fast_mode=${encodeURIComponent(activeFast)}&verify_phase=${getVerifyPhase() ? '1' : '0'}&speed=${encodeURIComponent(state.buildSpeed)}&prompt=${encodeURIComponent(prompt)}&filename=${encodeURIComponent(filename)}&filenames=${encodeURIComponent(JSON.stringify(selectedNames))}&custom_code=${encodeURIComponent(customCode)}`;

  try {
    if (state.eventSource) state.eventSource.close();
    state.eventSource = new EventSource(sseUrl);

    state.eventSource.onmessage = function(event) {
      try {
        const data = JSON.parse(event.data);
        if (data.type === 'started') {
          if (data.build_id) state.activeBuildId = data.build_id;
          if (data.job_id) {
            state.lastResumableJobId = data.job_id;
            if (!data.resumed) {
              state.pendingSessionName = '';
              state.pendingSessionId = '';
            }
            noteLiveSession(data.job_id, data.resumed ? 'resumed' : 'starting');
            studioActions.refreshHistoryRail?.(data.job_id, { quiet: true });
          }
        } else if (data.type === 'checkpoint') {
          if (data.job_id) state.lastResumableJobId = data.job_id;
          noteLiveSession(data.job_id || state.lastResumableJobId, 'checkpoint saved');
          const cnt = (data.completed_outputs || []).length;
          if (cnt > 0) {
            appendLog(`[CHECKPOINT] Saved ${cnt} artifact(s) to checkpoint.`, 'muted');
          }
          studioActions.refreshHistoryRail?.(data.job_id || state.lastResumableJobId, { quiet: true });
        } else if (data.type === 'log') {
          appendLog(data.text, data.level || 'muted');
        } else if (data.type === 'stage') {
          setSessionStage(state.lastResumableJobId, data.label || '');
          syncPipelineFromStageLabel(data.label || '', data.status || '');
          studioActions.refreshHistoryRail?.(state.lastResumableJobId || state.activeSessionId, { quiet: true });
        } else if (data.type === 'feature') {
          bar.style.width = data.pct + '%';
          setPipelineStage(1, 'is-done');
          setPipelineStage(2, 'is-active');
          updateLiveOperations(data.index);
        } else if (data.type === 'metrics') {
          applyMetrics(data);
        } else if (data.type === 'usage') {
          renderUsagePanel(data);
        } else if (data.type === 'validation') {
          logValidation(data);
          setPipelineStage(3, data.ok ? 'is-done' : 'is-warn');
          renderVerificationDialog(data);
          const valJobId = String(data.job_id || state.lastResumableJobId || state.pendingSessionId || state.activeSessionId || '');
          if (data.needs_input || data.review_required) {
            if (valJobId) state.lastResumableJobId = valJobId;
            handleBuildDoubt(data, valJobId);
          }
          studioActions.refreshHistoryRail?.(valJobId, { quiet: true });
        } else if (data.type === 'complete') {
          state.pendingSessionName = '';
          state.pendingSessionId = '';
          if (data.cancelled) {
            bar.style.width = '0%';
            restoreBuildButton();
            if (data.usage) {
              renderUsagePanel(data.usage);
            }
            if (metricStatus) {
              metricStatus.style.color = 'var(--warn-text)';
              metricStatus.innerText = 'Stopped';
            }
            if (data.resumable && (data.job_id || state.lastResumableJobId)) {
              const savedCount = (data.completed_outputs || []).length;
              state.lastResumableJobId = data.job_id || state.lastResumableJobId;
              if (savedCount > 0) {
                appendLog(`[CHECKPOINT] ${savedCount} file(s) saved.`, 'muted');
              }
            }
            markLiveSession(data.job_id || state.lastResumableJobId, 'stopped', true);
            finishLiveSession(data.job_id || state.lastResumableJobId);
            playTactileSound('warn');
            appendLog('[STOPPED] Build cancelled by user.', 'warning');
            if (state.eventSource) state.eventSource.close();
            state.eventSource = null;
            return;
          }
          bar.style.width = '100%';
          restoreBuildButton();
          if (data.ok === false) {
            const findings = (data.validation && data.validation.findings) || [];
            const reviewRequired = Boolean(data.review_required || data.needs_input);
            if (metricStatus) {
              metricStatus.style.color = 'var(--warn-text)';
              metricStatus.innerText = data.needs_input ? 'Needs Input' : (reviewRequired ? 'Review Required' : 'Failed');
            }
            if (data.resumable && (data.job_id || state.lastResumableJobId)) {
              const savedCount = (data.completed_outputs || []).length;
              state.lastResumableJobId = data.job_id || state.lastResumableJobId;
              if (savedCount > 0) {
                appendLog(`[CHECKPOINT] ${savedCount} file(s) saved.`, 'muted');
              }
            }
            markLiveSession(
              data.job_id || state.lastResumableJobId,
              reviewRequired ? 'review_required' : 'failed',
              Boolean(data.resumable)
            );
            finishLiveSession(data.job_id || state.lastResumableJobId);
            logValidation(data.validation);
            setExports(data.step_url, data.sc_url);
            const hasSc = !!data.sc_url;
            const hasStep = !!data.step_url;
            const exported = hasSc || hasStep;
            if (exported) {
              appendLog(`[DONE] ${data.part_name || 'Model'} finished with review required (artifacts present, not verified).`, 'warning');
            } else {
              appendLog(`[DONE] ${data.part_name || 'Model'} finished but no verified .sc/.step export was produced.`, 'warning');
            }
            appendLogLink('[EVIDENCE]', data.evidence_url);
            appendLogLink('[VALIDATION]', data.validation_url);
            appendLog(`[${reviewRequired ? 'REVIEW' : 'ERROR'}] ${data.error || findings[0] || (reviewRequired ? 'Build requires review' : 'Build failed')}`, 'warning');
            const resolvedJobId = data.job_id || state.activeSessionId || state.lastResumableJobId || '';
            if (data.needs_input || reviewRequired) {
              playTactileSound('warn');
              setApproveReviewVisible(Boolean(!data.needs_input && exported));
              if (!data.needs_input) {
                appendLog('[REVIEW] Review required. Edit Specs/confirmation and click Build to run a new attempt in this session (no auto-rebuild).', 'warning');
              }
              handleBuildDoubt(data, resolvedJobId);
            } else {
              playTactileSound('warn');
              setApproveReviewVisible(false);
            }
            setPipelineStage(1, 'is-done');
            setPipelineStage(2, exported ? 'is-done' : 'is-warn');
            setPipelineStage(3, 'is-warn');
            if (exported && state.viewportMode !== '2d') refresh3dPreview(true);
            state.eventSource.close();
            state.eventSource = null;
            return;
          }

          setExports(data.step_url, data.sc_url);
          setPipelineStage(1, 'is-done');
          setPipelineStage(2, 'is-done');
          setPipelineStage(3, data.review_required ? 'is-warn' : 'is-done');
          setPipelineStage(4, (data.sc_url || data.step_url) ? 'is-done' : 'is-active');
          if ((data.sc_url || data.job_id) && state.viewportMode !== '2d') {
            refresh3dPreview(true);
          }

          applyMetrics({
            part_name: data.part_name,
            volume_mm3: data.volume_mm3,
            features: data.features
          }, { final: true });
          if (data.usage) {
            renderUsagePanel(data.usage);
          }
          const resolvedJobId = data.job_id || state.activeSessionId || state.lastResumableJobId || '';
          if (metricStatus) {
            if (data.needs_input) {
              metricStatus.style.color = 'var(--warn-text)';
              metricStatus.innerText = 'Needs Input';
              setApproveReviewVisible(false);
            } else if (data.review_required) {
              metricStatus.style.color = 'var(--warn-text)';
              metricStatus.innerText = 'Review Required';
              setApproveReviewVisible(true);
            } else {
              const verificationSkipped = !!(data.verification_skipped || (data.validation && data.validation.verification_skipped));
              if (verificationSkipped) {
                metricStatus.style.color = 'var(--warn-text)';
                metricStatus.innerText = 'Unverified';
              } else {
                metricStatus.style.color = data.closed === false ? 'var(--warn-text)' : 'var(--ok-text)';
                metricStatus.innerText = data.closed === false ? 'Open Shell' : 'Watertight';
              }
              setApproveReviewVisible(false);
            }
          }

          if ((data.resumable || data.review_required || data.needs_input) && resolvedJobId) {
            state.lastResumableJobId = resolvedJobId;
          }
          markLiveSession(
            resolvedJobId,
            data.review_required ? 'review_required' : 'completed',
            Boolean(data.resumable || data.review_required)
          );
          finishLiveSession(resolvedJobId);
          logValidation(data.validation);
          if (data.needs_input || data.review_required) {
            handleBuildDoubt(data, resolvedJobId);
          }
          playTactileSound('success');
          appendLog(`[DONE] ${data.part_name} exported (.sc / .step).`, 'success');
          appendLogLink('[EVIDENCE]', data.evidence_url);
          appendLogLink('[VALIDATION]', data.validation_url);

          state.eventSource.close();
          state.eventSource = null;
        }
      } catch (e) {
        console.error('SSE parse error:', e);
      }
    };

    state.eventSource.onerror = function() {
      const droppedBuildId = state.activeBuildId;
      if (state.eventSource) state.eventSource.close();
      state.eventSource = null;
      if (state.stopRequested) {
        restoreBuildButton();
        return;
      }
      if (droppedBuildId) {
        const stopPromise = fetch('/api/stop_build', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ build_id: droppedBuildId }),
          keepalive: true,
        }).catch(() => {});
        if (state.buildEngine !== 'codex' && state.buildEngine !== 'api') {
          stopPromise.finally(() => fallbackDirectBuild());
          return;
        }
      }
      if (state.buildEngine === 'codex' || state.buildEngine === 'api') {
        restoreBuildButton();
        state.pendingSessionName = '';
        state.pendingSessionId = '';
        const droppedJobId = state.lastResumableJobId || state.activeSessionId;
        if (droppedJobId) {
          markLiveSession(droppedJobId, 'stopped', true);
          finishLiveSession(droppedJobId);
        } else {
          studioActions.syncChatComposerState?.();
        }
        const metricStatus = document.getElementById('metricStatus');
        if (metricStatus) {
          metricStatus.style.color = 'var(--err-text)';
          metricStatus.innerText = 'Interrupted';
        }
        appendLog(`[ERROR] ${state.buildEngine === 'api' ? 'API' : 'Codex ACP'} stream closed before completion.`, 'warning');
      } else {
        fallbackDirectBuild();
      }
    };

  } catch (err) {
    fallbackDirectBuild();
  }
}

export async function fallbackDirectBuild() {
  const bar = document.getElementById('progressBar');
  const metricStatus = document.getElementById('metricStatus');
  bar.style.width = '50%';

  const promptInput = document.getElementById('designPrompt');
  const prompt = promptInput ? promptInput.value.trim() : '';
  const selectedFiles = getSelectedFiles();
  const selectedNames = selectedFiles.map(f => f.uploadedName || f.name).filter(Boolean);
  const filename = selectedNames[0] || '';

  resetMetrics();
  const provisionalPart = filename
    ? filename.replace(/\.[^.]+$/, '')
    : (prompt ? prompt.slice(0, 48) : '');
  if (provisionalPart) {
    const partEl = document.getElementById('metricPart');
    if (partEl) partEl.innerText = shortPartName(provisionalPart);
  }

  const activeModel = state.buildEngine === 'codex'
    ? (document.getElementById('codexModelSelect')?.value || 'gpt-6.2-astra')
    : state.buildEngine === 'api'
      ? ((document.getElementById('apiModelSelect')?.value || '').trim())
      : document.getElementById('modelSelect').value;
  if (state.buildEngine === 'api' && !activeModel) {
    restoreBuildButton();
    showToast('Enter or select an API model first.', 'error');
    appendLog('[API] No model selected. Type a model id before building.', 'warning');
    return;
  }
  const activeReasoning = state.buildEngine === 'codex'
    ? (document.getElementById('codexPowerSelect')?.value || 'high')
    : '';
  const activeFast = state.buildEngine === 'codex'
    ? (document.getElementById('codexFastSelect')?.value || 'off')
    : 'off';

  try {
    const res = await fetch('/api/build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        engine: state.buildEngine,
        kernel: state.buildKernel || 'solidcraft',
        model: activeModel,
        reasoning: activeReasoning,
        fast_mode: activeFast,
        verify_phase: getVerifyPhase(),
        prompt: prompt,
        filename: filename,
        filenames: selectedNames,
        session_id: state.pendingSessionId || '',
        session_name: state.pendingSessionName || ''
      })
    });
    const data = await res.json();
    bar.style.width = '100%';
    restoreBuildButton();
    state.pendingSessionName = '';
    state.pendingSessionId = '';
    scheduleSessionRefresh(300);

    setExports(data.step_url, data.sc_url);

    applyMetrics({
      part_name: data.part_name,
      volume_mm3: data.volume_mm3,
      features: data.features
    }, { final: true });
    const reviewRequired = Boolean(data.review_required || data.needs_input);
    const exported = Boolean(data.step_url || data.sc_url);
    const resolvedJobId = data.job_id || state.activeSessionId || state.lastResumableJobId || '';
    const reviewText = extractReviewText(data);
    if ((data.resumable || reviewRequired) && resolvedJobId) {
      state.lastResumableJobId = resolvedJobId;
    }
    if (metricStatus) {
      if (data.needs_input) {
        metricStatus.style.color = 'var(--warn-text)';
        metricStatus.innerText = 'Needs Input';
        setApproveReviewVisible(false);
      } else if (reviewRequired) {
        metricStatus.style.color = 'var(--warn-text)';
        metricStatus.innerText = 'Review Required';
        setApproveReviewVisible(Boolean(data.ok !== false || exported));
      } else if (data.ok === false) {
        metricStatus.style.color = 'var(--err-text)';
        metricStatus.innerText = 'Failed';
        setApproveReviewVisible(false);
      } else {
        const verificationSkipped = !!(data.verification_skipped || (data.validation && data.validation.verification_skipped));
        if (verificationSkipped) {
          metricStatus.style.color = 'var(--warn-text)';
          metricStatus.innerText = 'Unverified';
        } else {
          metricStatus.style.color = data.closed === false ? 'var(--warn-text)' : 'var(--ok-text)';
          metricStatus.innerText = data.closed === false ? 'Open Shell' : 'Watertight';
        }
        setApproveReviewVisible(false);
      }
    }
    logValidation(data.validation);
    if (resolvedJobId) {
      markLiveSession(
        resolvedJobId,
        data.ok === false ? (reviewRequired ? 'review_required' : 'failed') : (reviewRequired ? 'review_required' : 'completed'),
        Boolean(data.resumable || reviewRequired)
      );
      studioActions.refreshHistoryRail?.(resolvedJobId, { quiet: true });
    }
    if (data.needs_input || reviewRequired) {
      handleBuildDoubt({ ...data, clarification: reviewText }, resolvedJobId);
    }
    appendLogLink('[EVIDENCE]', data.evidence_url);
    appendLogLink('[VALIDATION]', data.validation_url);
    if (data.needs_input) {
      const findings = (data.validation && data.validation.findings) || [];
      appendLog(`[REVIEW] ${findings[0] || data.error || data.message || 'Build requires input'}`, 'warning');
    } else if (data.ok === false) {
      const findings = (data.validation && data.validation.findings) || [];
      appendLog(`[${reviewRequired ? 'REVIEW' : 'ERROR'}] ${data.error || findings[0] || 'Build failed validation'}`, 'warning');
    } else {
      appendLog(`[DONE] ${data.message}`, 'success');
    }
  } catch (e) {
    restoreBuildButton();
    if (metricStatus) {
      metricStatus.style.color = 'var(--err-text)';
      metricStatus.innerText = 'Failed';
    }
    appendLog(`[ERROR] Build failed: ${e.message}`, 'warning');
  }
}

export async function stopBuild() {
  const stopBtn = document.getElementById('btnStopBuild');
  const bar = document.getElementById('progressBar');
  const metricStatus = document.getElementById('metricStatus');
  const buildIdToStop = state.activeBuildId;
  state.stopRequested = true;

  if (stopBtn) {
    stopBtn.disabled = true;
    stopBtn.innerText = 'Stopping...';
  }

  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }

  try {
    await fetch('/api/stop_build', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ build_id: buildIdToStop })
    });
  } catch (err) {
    console.warn('Stop build request error:', err);
  }

  if (bar) bar.style.width = '0%';
  if (metricStatus) {
    metricStatus.style.color = 'var(--warn-text)';
    metricStatus.innerText = 'Stopped';
  }
  appendLog('[STOPPED] Build cancelled by user. Active model/SolidCraft process terminated to save tokens.', 'warning');
  const stopJobId = state.lastResumableJobId || state.activeSessionId;
  if (stopJobId) {
    markLiveSession(stopJobId, 'stopped', true);
    finishLiveSession(stopJobId);
  }
  restoreBuildButton();
}

export function resumeLastBuild() {
  resumeActiveSession();
}

export function resumeActiveSession() {
  const session = getSession(state.activeSessionId);
  if (!session || !session.resumable) {
    appendLog('[SESSION] Select a stopped, failed, or review-required session with a checkpoint to continue.', 'warning');
    return;
  }
  if (state.activeBuildId) {
    appendLog('[SESSION] Stop the running build before resuming another checkpoint.', 'warning');
    return;
  }
  state.lastResumableJobId = session.id;
  const resumeEngine = session.engine === 'api'
    ? 'api'
    : (session.engine === 'codex' ? 'codex' : 'local');
  if (state.buildEngine !== resumeEngine) {
    const seg = document.querySelector(`[data-engine="${resumeEngine}"]`);
    if (seg) setEngine(resumeEngine, seg);
  }
  const resumeKernel = session.backend === 'solidworks' ? 'solidworks' : 'solidcraft';
  if (state.buildKernel !== resumeKernel) {
    setKernel(resumeKernel, document.querySelector(`[data-kernel="${resumeKernel}"]`), true);
  }
  triggerBuild(session.id);
}

export function copyChatGPTSystemPrompt() {
  const activeDrawingName = state.currentPreviewIndex >= 0 ? state.attachedFiles[state.currentPreviewIndex].name : '2D Technical Drawing';
  const promptText = `Target drawing: ${activeDrawingName}

Generate a JSON array of SolidCraft MCP commands:
- parameters.add: {"name": string, "expression": string}
- sketch.create: {"plane": "XY"|"YZ"|"XZ", "name": string, "offset"?: string|number}
- sketch.rectangle.rounded: {"p0": [x, y], "p1": [x, y], "radius": string|number}
- sketch.circle.center: {"center": [x, y], "radius": string|number}
- sketch.finish: {}
- solid.extrude: {"distance": string|number, "operation"?: "new"|"join"|"cut", "name": string}
- solid.cylinder: {"base": [x, y, z], "diameter": string|number, "height": string|number, "operation"?: "cut"|"new", "name": string}
- solid.box: {"center": [x, y, z], "length": string|number, "width": string|number, "height": string|number, "operation"?: "cut"|"new", "name": string}

Output only the JSON command array [ ... ].`;

  if (navigator.clipboard) {
    navigator.clipboard.writeText(promptText).then(() => {
      appendLog('[CLIPBOARD] Copied SolidCraft command schema.', 'success');
    }).catch(() => {
      window.prompt('Copy SolidCraft command schema:', promptText);
    });
  } else {
    window.prompt('Copy SolidCraft command schema:', promptText);
  }
}

export function loadExampleChatGPTCode() {
  const sample = [
    {"command": "parameters.add", "params": {"name": "L_base", "expression": "11 in"}},
    {"command": "parameters.add", "params": {"name": "W_base", "expression": "5 in"}},
    {"command": "parameters.add", "params": {"name": "H_flange", "expression": "0.47 in"}},
    {"command": "parameters.add", "params": {"name": "H_total", "expression": "0.91 in"}},
    {"command": "parameters.add", "params": {"name": "R_base", "expression": "1.9 in"}},
    {"command": "sketch.create", "params": {"plane": "XY", "name": "BaseSketch"}},
    {"command": "sketch.rectangle.rounded", "params": {"p0": [-139.7, -63.5], "p1": [139.7, 63.5], "radius": "R_base"}},
    {"command": "sketch.finish", "params": {}},
    {"command": "solid.extrude", "params": {"distance": "H_flange", "name": "BaseFlange"}},
    {"command": "solid.cylinder", "params": {"base": [0, 0, -1.0], "diameter": "2.74 in", "height": "H_total + 2.0 mm", "operation": "cut", "name": "CenterBore"}}
  ];
  document.getElementById('chatgptCodeInput').value = JSON.stringify(sample, null, 2);
  appendLog('[SCRIPT] Loaded sample SolidCraft command list.', 'muted');
}

export async function executeChatGPTCode() {
  const raw = document.getElementById('chatgptCodeInput').value.trim();
  if (!raw) {
    appendLog('[SCRIPT] Paste a command JSON array or click "Load Sample" first.', 'warning');
    return;
  }

  const btn = document.getElementById('btnRunChatGPT');
  btn.disabled = true;
  btn.innerText = 'Executing...';
  appendLog('[SCRIPT] Executing raw commands via SolidCraft MCP...', 'cherry');

  try {
    const res = await fetch('/api/execute_raw', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code: raw, format: 'auto' })
    });
    const data = await res.json();
    btn.disabled = false;
    btn.innerText = 'Execute Script';

    if (data.ok) {
      setExports(data.step_url, data.sc_url);
      if (data.usage) renderUsagePanel(data.usage);
      appendLog(`[DONE] ${data.message} (${data.command_count || 0} ops)`, 'success');
      const bar = document.getElementById('progressBar');
      if (bar) bar.style.width = '100%';
    } else {
      appendLog(`[ERROR] ${data.error || 'Execution failed'}`, 'warning');
    }
  } catch (err) {
    btn.disabled = false;
    btn.innerText = 'Execute Script';
    appendLog(`[ERROR] Request failed: ${err.message}`, 'warning');
  }
}

export function triggerBuildIfIdle() {
  if (!state.activeBuildId) triggerBuild();
}

studioActions.triggerBuild = triggerBuild;
studioActions.resumeActiveSession = resumeActiveSession;
