"""Regression tests for the clarification (needs-input) dock.

The dock must never be dismissed by a background session refresh: the build
completion path schedules ``loadSessions()`` a fraction of a second after the
``complete`` event, and that refresh used to close the dock before the user
could read or edit it.
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / 'frontend'
SCRIPTS_DIR = REPO_ROOT / 'scripts'
for path_dir in (FRONTEND_DIR, SCRIPTS_DIR):
    if str(path_dir) not in sys.path:
        sys.path.insert(0, str(path_dir))
# Subfolders so flat imports like ``import codex_acp_bridge`` still resolve after the
# scripts/ reorganization (modules now live under scripts/<folder>/).
for _sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    _sub_dir = SCRIPTS_DIR / _sub
    if _sub_dir.is_dir() and str(_sub_dir) not in sys.path:
        sys.path.insert(0, str(_sub_dir))

import codex_acp_bridge  # noqa: E402
import server  # noqa: E402


INDEX_HTML = (FRONTEND_DIR / 'index.html').read_text(encoding='utf-8')
JS_DIR = FRONTEND_DIR / 'js'
CSS_DIR = FRONTEND_DIR / 'css'
CLARIFICATION_JS = (JS_DIR / 'clarification.js').read_text(encoding='utf-8')
BUILDS_JS = (JS_DIR / 'builds.js').read_text(encoding='utf-8')
SESSIONS_JS = (JS_DIR / 'sessions.js').read_text(encoding='utf-8')


def js_function_body(source, name):
    """Return the body of a top-level JS function in an ES module."""
    pattern = re.compile(
        r'(?:^|\n)(?:export\s+)?(?:async\s+)?function ' + re.escape(name) + r'\([^\n]*\n(.*?)\n\}\s*(?=\n|$)',
        re.DOTALL,
    )
    match = pattern.search(source)
    if not match:
        raise AssertionError(f'function {name} not found')
    return match.group(1)


class ClarificationDockWiringTests(unittest.TestCase):
    def test_session_activation_does_not_dismiss_the_dock(self):
        body = js_function_body(SESSIONS_JS, 'activateSession')
        self.assertNotIn('closeClarificationModal(', body)
        self.assertIn('syncClarificationForSession(', body)

    def test_workspace_reset_only_clears_the_dock_explicitly(self):
        body = js_function_body(SESSIONS_JS, 'resetSessionWorkspace')
        self.assertNotIn('closeClarificationModal(', body)
        self.assertIn('clearClarification', body)

    def test_needs_input_is_presented_from_every_build_path(self):
        self.assertIn('export function presentNeedsInput(', CLARIFICATION_JS)
        self.assertIn('export function extractReviewText(', CLARIFICATION_JS)
        combined = CLARIFICATION_JS + '\n' + BUILDS_JS
        occurrences = combined.count('presentNeedsInput(')
        # definition + SSE ok===false branch + SSE ok!==false branch + JSON fallback
        self.assertGreaterEqual(occurrences, 4)
        sse_fail_block = BUILDS_JS.split('if (data.ok === false)', 1)[1].split('state.eventSource.close();', 1)[0]
        self.assertIn('reviewRequired', sse_fail_block)
        self.assertIn('presentNeedsInput(', sse_fail_block)

    def test_fallback_branch_checks_needs_input_before_failure(self):
        fallback = BUILDS_JS.split('export async function fallbackDirectBuild()', 1)[1]
        fallback = fallback.split('\nexport ', 1)[0]
        needs_input_at = fallback.find('data.needs_input')
        failed_at = fallback.find('data.ok === false')
        self.assertNotEqual(needs_input_at, -1)
        self.assertNotEqual(failed_at, -1)
        self.assertLess(needs_input_at, failed_at)

    def test_bridges_persist_the_clarification_text(self):
        for relative in ('scripts/bridges/codex_acp_bridge.py', 'scripts/bridges/api_agent_bridge.py'):
            source = (REPO_ROOT / relative).read_text(encoding='utf-8')
            self.assertIn('"clarification"', source, relative)

    @unittest.skipUnless(shutil.which('node'), 'Node.js runtime required for frontend JS test')
    def test_ok_false_review_required_opens_dock_on_sse_and_fallback(self):
        script = r"""
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const jsDir = process.argv[1];

function makeClassList() {
  const set = new Set();
  return {
    add: (...c) => c.forEach(x => set.add(x)),
    remove: (...c) => c.forEach(x => set.delete(x)),
    toggle: (c, f) => (f === undefined ? (set.has(c) ? (set.delete(c), false) : (set.add(c), true)) : (f ? set.add(c) : set.delete(c), Boolean(f))),
    contains: (c) => set.has(c),
  };
}
function makeEl(id = '', tag = 'div') {
  return {
    id, tagName: tag.toUpperCase(), style: { setProperty() {} }, dataset: {}, children: [],
    value: '', innerText: '', textContent: '', disabled: false, readOnly: false, hidden: false,
    classList: makeClassList(),
    attributes: {},
    options: [],
    addEventListener() {},
    removeEventListener() {},
    querySelector: () => null,
    querySelectorAll: () => [],
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 100, height: 100, right: 100, bottom: 100 }),
    setAttribute(k, v) { this.attributes[k] = String(v); },
    removeAttribute(k) { delete this.attributes[k]; },
    append(...nodes) { this.children.push(...nodes); },
    appendChild(n) { this.children.push(n); return n; },
    scrollIntoView() {},
    focus() { doc.activeElement = this; },
    closest() { return null; },
    set innerHTML(v) { if (!v) this.children = []; this._html = v; this._text = v.replace(/<[^>]*>/g, '').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'"); },
    get innerHTML() { return this._html || ''; },
    get textContent() { return this._text || ''; },
    set textContent(v) { this._text = String(v == null ? '' : v); },
    get innerText() { return this._text || ''; },
    set innerText(v) { this._text = String(v == null ? '' : v); },
  };
}
const byId = {};
function getEl(id, tag = 'div') {
  if (!byId[id]) byId[id] = makeEl(id, tag);
  return byId[id];
}
[
  ['clarificationModal', 'section'],
  ['clarifyDoubtText', 'div'],
  ['clarifyReviewTableWrap', 'div'],
  ['clarifyReviewTableBody', 'tbody'],
  ['clarificationInput', 'textarea'],
  ['metricStatus', 'div'],
  ['metricPart', 'div'],
  ['metricVolume', 'div'],
  ['metricFeatures', 'div'],
  ['usageTotal', 'div'],
  ['progressBar', 'div'],
  ['btnBuild', 'button'],
  ['btnStopBuild', 'button'],
  ['btnApproveReview', 'button'],
  ['terminalLog', 'div'],
  ['designPrompt', 'textarea'],
  ['btnDownloadStep', 'a'],
  ['btnDownloadSc', 'a'],
  ['clarifyVerifyPanel', 'div'],
  ['clarifyDesignState', 'div'],
  ['clarifyDimTable', 'table'],
  ['clarifyDimTableBody', 'tbody'],
  ['clarifyPlanTable', 'table'],
  ['clarifyPlanTableBody', 'tbody'],
  ['clarifyChecksTable', 'table'],
  ['clarifyChecksTableBody', 'tbody'],
  ['clarifyFindings', 'div'],
].forEach(([id, tag]) => { getEl(id, tag); });
const doc = {
  activeElement: null,
  getElementById: (id) => getEl(id),
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl('', tag),
  addEventListener: () => {},
  documentElement: getEl('html', 'html'),
};
const createdES = [];
class FakeEventSource {
  constructor(url) { this.url = url; this.closed = false; createdES.push(this); }
  close() { this.closed = true; }
}
const payload = {
  type: 'complete',
  ok: false,
  resumable: true,
  review_required: true,
  needs_input: false,
  job_id: 'session_platepaker_8ca37c59',
  part_name: 'Codex ACP: Plate_Packer.pdf',
  sc_url: '/output/jobs/session_platepaker_8ca37c59/model.sldprt',
  step_url: '/output/jobs/session_platepaker_8ca37c59/model.step',
  clarification: '',
  validation: {
    ok: false,
    review_required: true,
    needs_input: false,
    review_summary: 'Please confirm upper vs lower R2 corner value before modeling.',
    review_items: [{
      item: 'R2 corner ambiguity',
      evidence: 'Section B-B',
      issue: 'Both upper and lower corners are labeled R2.',
      action: 'Confirm which R2 value applies.',
    }],
    findings: ['No .sc/.step artifact was produced for this run.'],
  },
};

globalThis.document = doc;
globalThis.window = { document: doc, addEventListener: () => {}, removeEventListener: () => {}, matchMedia: () => ({ matches: false }) };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
globalThis.requestAnimationFrame = () => 0;
globalThis.cancelAnimationFrame = () => {};
globalThis.fetch = async () => ({ json: async () => ({ ...payload, message: 'Review required' }) });
globalThis.EventSource = FakeEventSource;

const { state } = await import(pathToFileURL(path.join(jsDir, 'state.js')).href);
const clarification = await import(pathToFileURL(path.join(jsDir, 'clarification.js')).href);
const builds = await import(pathToFileURL(path.join(jsDir, 'builds.js')).href);

state.sessions = [{
  id: 'session_platepaker_8ca37c59',
  engine: 'codex',
  backend: 'solidcraft',
  status: 'review_required',
  resumable: true,
  has_checkpoint: true,
  drawings: [],
  clarification: payload.validation.review_summary,
  review_summary: payload.validation.review_summary,
  review_items: payload.validation.review_items,
  needs_input: false,
  findings: payload.validation.findings,
}];
state.activeSessionId = 'session_platepaker_8ca37c59';
builds.triggerBuild('session_platepaker_8ca37c59');
if (createdES.length !== 1) throw new Error('Expected SSE EventSource to start');
createdES[0].onmessage({ data: JSON.stringify(payload) });

if (!byId.clarificationModal.classList.contains('open')) throw new Error('SSE ok:false review_required did not open dock');
if (!byId.clarifyDoubtText.textContent.includes('R2 corner value')) throw new Error('Missing review summary in SSE dock');
if (byId.clarifyReviewTableWrap.style.display !== 'block' || byId.clarifyReviewTableBody.children.length !== 1) {
  throw new Error('Review table missing on SSE ok:false path');
}
if (byId.clarificationInput.disabled || byId.clarificationInput.readOnly || !byId.clarificationInput.value.includes('R2 corner ambiguity')) {
  throw new Error('Clarification textarea not editable/populated on SSE path');
}
if (byId.clarifyVerifyPanel.style.display !== 'block') throw new Error('Verification panel did not open on SSE validation event');
if (byId.clarifyDimTableBody.children.length !== 0) throw new Error('Dim table should be empty when no requirements.items');
if (byId.clarifyPlanTableBody.children.length !== 0) throw new Error('Plan table should be empty when no plan');
if (byId.clarifyChecksTableBody.children.length !== 0) throw new Error('Checks table should be empty when no checks');
if (!byId.clarifyFindings.textContent.includes('No .sc/.step artifact was produced')) throw new Error('Findings not shown');
if (!byId.clarifyDesignState.innerHTML.includes('Codex ACP: Plate_Packer.pdf')) throw new Error('Design state missing part name');
if (!byId.clarifyDesignState.innerHTML.includes('Artifacts:') || byId.clarifyDesignState.innerHTML.includes('none produced')) throw new Error('Design state missing artifact line');

byId.clarificationInput.focus();
byId.clarificationInput.value = 'Use 0.13 in for top R2';
clarification.syncClarificationForSession(state.sessions[0]);
if (!byId.clarificationModal.classList.contains('open') || byId.clarificationInput.value !== 'Use 0.13 in for top R2') {
  throw new Error('Session refresh disturbed editable dock');
}
doc.activeElement = null;
clarification.syncClarificationForSession(state.sessions[0]);
if (!byId.clarificationModal.classList.contains('open')) throw new Error('Idle session refresh closed review_required dock');

clarification.resetClarification();
state.activeBuildId = null;
byId.clarificationInput.value = '';
await builds.fallbackDirectBuild();
if (!byId.clarificationModal.classList.contains('open')) throw new Error('fallbackDirectBuild ok:false review_required did not open dock');
if (byId.clarifyReviewTableBody.children.length !== 1) throw new Error('fallbackDirectBuild review table missing');
if (byId.clarificationInput.disabled || !byId.clarificationInput.value.includes('R2 corner ambiguity')) {
  throw new Error('fallbackDirectBuild textarea not editable/populated');
}
if (byId.clarifyVerifyPanel.style.display !== 'block') throw new Error('Verification panel did not open on fallback validation');

process.stdout.write('NODE_CLARIFY_PARITY_OK');
"""
        proc = subprocess.run(
            ['node', '--input-type=module', '-e', script, str(JS_DIR)],
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), 'NODE_CLARIFY_PARITY_OK')

    @unittest.skipUnless(shutil.which('node'), 'Node.js runtime required for frontend JS test')
    def test_verification_dialog_renders_dimensions_plan_checks_and_findings(self):
        script = r"""
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const jsDir = process.argv[1];

function makeClassList() {
  const set = new Set();
  return {
    add: (...c) => c.forEach(x => set.add(x)),
    remove: (...c) => c.forEach(x => set.delete(x)),
    toggle: (c, f) => (f === undefined ? (set.has(c) ? (set.delete(c), false) : (set.add(c), true)) : (f ? set.add(c) : set.delete(c), Boolean(f))),
    contains: (c) => set.has(c),
  };
}
function makeEl(id = '', tag = 'div') {
  return {
    id, tagName: tag.toUpperCase(), style: { setProperty(k, v) { this._css = this._css || {}; this._css[k] = v; }, getProperty(k) { return this._css && this._css[k]; } }, dataset: {}, children: [],
    value: '', innerText: '', textContent: '', disabled: false, readOnly: false, hidden: false,
    classList: makeClassList(),
    attributes: {},
    options: [],
    addEventListener() {},
    removeEventListener() {},
    querySelector: () => null,
    querySelectorAll: () => [],
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 100, height: 100, right: 100, bottom: 100 }),
    setAttribute(k, v) { this.attributes[k] = String(v); },
    removeAttribute(k) { delete this.attributes[k]; },
    append(...nodes) { this.children.push(...nodes); },
    appendChild(n) { this.children.push(n); return n; },
    scrollIntoView() {},
    focus() { doc.activeElement = this; },
    closest() { return null; },
    set innerHTML(v) { if (!v) this.children = []; this._html = v; this._text = v.replace(/<[^>]*>/g, '').replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'"); },
    get innerHTML() { return this._html || ''; },
    get textContent() { return this._text || ''; },
    set textContent(v) { this._text = String(v == null ? '' : v); },
    get innerText() { return this._text || ''; },
    set innerText(v) { this._text = String(v == null ? '' : v); },
  };
}
const byId = {};
function getEl(id, tag = 'div') {
  if (!byId[id]) byId[id] = makeEl(id, tag);
  return byId[id];
}
[
  ['clarificationModal', 'section'],
  ['clarifyDoubtText', 'div'],
  ['clarifyReviewTableWrap', 'div'],
  ['clarifyReviewTableBody', 'tbody'],
  ['clarificationInput', 'textarea'],
  ['clarifyVerifyPanel', 'div'],
  ['clarifyDesignState', 'div'],
  ['clarifyDimTable', 'table'],
  ['clarifyDimTableBody', 'tbody'],
  ['clarifyPlanTable', 'table'],
  ['clarifyPlanTableBody', 'tbody'],
  ['clarifyChecksTable', 'table'],
  ['clarifyChecksTableBody', 'tbody'],
  ['clarifyFindings', 'div'],
].forEach(([id, tag]) => { getEl(id, tag); });
const doc = {
  activeElement: null,
  getElementById: (id) => getEl(id),
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => makeEl('', tag),
  addEventListener: () => {},
  documentElement: getEl('html', 'html'),
};
const data = {
  job_id: 'session_verify_001',
  part_name: 'Bracket Slot Plate',
  volume_mm3: 23456.789,
  closed: true,
  body_count: 1,
  sc_url: '/output/jobs/session_verify_001/bracket.sldprt',
  step_url: '/output/jobs/session_verify_001/bracket.step',
  verification_skipped: false,
  validation: {
    ok: false,
    review_required: true,
    needs_input: false,
    review_summary: 'Review the proposed dimensions and plan before approving.',
    findings: [
      'Overall bounding box did not match the drawing: expected [120, 80, 12], got [120.0, 80.0, 12.0].',
      'Volume mismatch: expected 23500.00 mm^3, got 23456.78 mm^3.',
    ],
    checks: [
      { id: 'body_count', status: 'passed', expected: 1, actual: 1, detail: 'Expected component/body count from the drawing evidence.' },
      { id: 'topology', status: 'passed', closed: true, positive_volume: true, detail: 'Every body must be closed with positive volume.' },
      { id: 'overall_size', status: 'passed', expected_mm: [120, 80, 12], actual_mm: [120, 80, 12], detail: 'Bounding-box dimensions compared axis-by-axis using overall_size_axes.', orientation_checked: true },
      { id: 'volume', status: 'failed', expected_mm3: 23500, actual_mm3: 23456.789, detail: 'Measured volume compared with the expected target.' },
    ],
    requirements: {
      total: 4,
      passed: 1,
      failed: 1,
      unchecked: 2,
      items: [
        { id: 'D1', source_document: 'Bracket.pdf', source_text: '120 mm', kind: 'linear', nominal_mm: 120, tolerance_mm: 0.5, status: 'passed', detail: 'Bounding-box dimensions compared axis-by-axis using overall_size_axes.' },
        { id: 'D2', source_document: 'Bracket.pdf', source_text: '80 mm', kind: 'linear', nominal_mm: 80, status: 'proposed', detail: 'No feature-level check is available for this dimension.' },
        { id: 'D3', source_document: 'Bracket.pdf', source_text: 'R12', kind: 'radius', nominal_mm: 12, tolerance_mm: 0.2, status: 'unchecked', detail: 'No feature-level check is available for this dimension.' },
        { id: 'D4', source_document: 'Bracket.pdf', source_text: 'M6 thread', kind: 'thread', nominal_mm: 6, status: 'proposed', detail: 'No feature-level check is available for this dimension.' },
      ],
    },
    artifacts: { ok: true, checks: [], findings: [] },
    plan: [
      { description: 'Extrude Analyzed Mechanical Profile (120.0 x 80.0 x 12.0 mm, 6 vertices)', operation: 'sketch.create, sketch.line, sketch.finish, solid.extrude' },
      { description: 'Cut Internal Through-Bores (2 Detected Holes)', operation: 'solid.cylinder' },
      { description: 'Cut Internal Recesses & Cavities (1 Polygonal Pocket)', operation: 'sketch.create, sketch.line, sketch.finish, solid.extrude' },
    ],
  },
};

globalThis.document = doc;
globalThis.window = { document: doc, addEventListener: () => {}, removeEventListener: () => {}, matchMedia: () => ({ matches: false }) };
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
globalThis.requestAnimationFrame = () => 0;
globalThis.cancelAnimationFrame = () => {};
globalThis.fetch = async () => ({ json: async () => ({ ok: true, message: 'done' }) });

const { state } = await import(pathToFileURL(path.join(jsDir, 'state.js')).href);
const clarification = await import(pathToFileURL(path.join(jsDir, 'clarification.js')).href);

clarification.renderVerificationDialog(data);

if (byId.clarifyVerifyPanel.style.display !== 'block') throw new Error('Verification panel should be open for full validation payload');
if (byId.clarifyDimTable.style.display === 'none') throw new Error('Dim table should be visible when requirements.items present');
if (byId.clarifyDimTableBody.children.length !== 4) throw new Error('Dim table should render 4 dimension rows');
if (byId.clarifyPlanTable.style.display === 'none') throw new Error('Plan table should be visible when plan present');
if (byId.clarifyPlanTableBody.children.length !== 3) throw new Error('Plan table should render 3 plan rows');
if (byId.clarifyChecksTable.style.display === 'none') throw new Error('Checks table should be visible when checks present');
if (byId.clarifyChecksTableBody.children.length !== 4) throw new Error('Checks table should render 4 check rows');
if (byId.clarifyFindings.innerHTML.indexOf('Volume mismatch') === -1) throw new Error('Findings should include volume mismatch');
if (byId.clarifyFindings.innerHTML.indexOf('and 0 more') !== -1) throw new Error('Findings should not mention more when under limit');

const ds = byId.clarifyDesignState.innerHTML;
if (ds.indexOf('Bracket Slot Plate') === -1) throw new Error('Design state missing part name');
if (ds.indexOf('23456.8 mm') === -1 && ds.indexOf('23,456.8 mm') === -1) throw new Error('Design state missing volume');
if (ds.indexOf('Watertight') === -1) throw new Error('Design state missing closed status');
if (ds.indexOf('Bodies:') === -1 || ds.indexOf('1') === -1) throw new Error('Design state missing body count');
if (ds.indexOf('Artifacts:') === -1 || ds.indexOf('native .sc') === -1 || ds.indexOf('AP242 .step') === -1) throw new Error('Design state missing artifact line');
if (ds.indexOf('Verification:') === -1 || ds.indexOf('needs review') === -1) throw new Error('Design state missing verification status');

// Check status badges render for each status kind.
const dimRows = byId.clarifyDimTableBody.children;
const dimStatuses = [];
for (let i = 0; i < dimRows.length; i++) {
  const tds = dimRows[i].children;
  if (tds.length >= 6) dimStatuses.push(tds[5].textContent.trim());
}
if (dimStatuses.join('|') !== 'PASSED|PROPOSED|UNCHECKED|PROPOSED') throw new Error('Dim status badges wrong: ' + dimStatuses.join('|'));

const checkRows = byId.clarifyChecksTableBody.children;
const checkStatuses = [];
for (let i = 0; i < checkRows.length; i++) {
  const tds = checkRows[i].children;
  if (tds.length >= 2) checkStatuses.push(tds[1].textContent.trim());
}
if (checkStatuses.join('|') !== 'PASSED|PASSED|PASSED|FAILED') throw new Error('Check status badges wrong: ' + checkStatuses.join('|'));

// Plan row content.
const planRows = byId.clarifyPlanTableBody.children;
if (planRows[0].children[1].textContent !== 'sketch.create, sketch.line, sketch.finish, solid.extrude') throw new Error('Plan op column wrong');
if (planRows[0].children[2].textContent.indexOf('Extrude Analyzed Mechanical Profile') === -1) throw new Error('Plan desc column wrong');

process.stdout.write('NODE_VERIFY_DIALOG_OK');
"""
        proc = subprocess.run(
            ['node', '--input-type=module', '-e', script, str(JS_DIR)],
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

class SessionSummaryClarificationTests(unittest.TestCase):
    def _summary(self, validation):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            (job_dir / 'validation.json').write_text(json.dumps(validation), encoding='utf-8')
            return server._session_summary(job_dir)

    def test_needs_input_and_clarification_are_exposed(self):
        summary = self._summary({
            'ok': False,
            'review_required': True,
            'needs_input': True,
            'clarification': 'R2 corner is ambiguous; confirm rubber radius.',
            'findings': ['No closed body was verified.'],
        })
        self.assertTrue(summary['needs_input'])
        self.assertEqual(summary['clarification'], 'R2 corner is ambiguous; confirm rubber radius.')
        self.assertEqual(summary['findings'], ['No closed body was verified.'])
        self.assertEqual(summary['status'], 'review_required')

    def test_clarification_falls_back_to_findings(self):
        summary = self._summary({
            'ok': False,
            'needs_input': True,
            'findings': ['Missing referenced drawing(s): A1012117000.PDF'],
        })
        self.assertIn('Missing referenced drawing(s): A1012117000.PDF', summary['clarification'])
        self.assertTrue(summary['review_items'])
        self.assertIn('A1012117000.PDF', summary['review_items'][0]['item'])

    def test_review_required_exposes_review_details_for_ui(self):
        summary = self._summary({
            'ok': False,
            'review_required': True,
            'needs_input': False,
            'clarification': '',
            'findings': ['No .sldprt/.step artifact was produced for this run.'],
        })
        self.assertFalse(summary['needs_input'])
        self.assertEqual(summary['status'], 'review_required')
        self.assertIn('No .sldprt/.step artifact was produced', summary['clarification'])
        self.assertTrue(summary['review_items'])
        self.assertTrue(summary['review_summary'])

    def test_review_required_with_failed_checkpoint_keeps_review_status_and_cleans_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp)
            (job_dir / 'checkpoint.json').write_text(json.dumps({
                'status': 'failed',
                'failure_reason': 'No .sc/.step artifact was produced for this run.',
            }), encoding='utf-8')
            (job_dir / 'validation.json').write_text(json.dumps({
                'ok': False,
                'review_required': True,
                'needs_input': False,
                'review_summary': 'Packer 3.88\ufffd?" Section B\u00e2\u20ac\u201dB: confirm R2? "0.13 in"',
                'review_items': [{
                    'item': 'R2\ufffd?" radius',
                    'evidence': 'Section B\u00e2\u20ac\u201dB',
                    'issue': 'Ambiguous R2?',
                    'action': 'Confirm radius',
                }],
                'findings': ['No .sc/.step artifact was produced for this run.'],
            }), encoding='utf-8')
            summary = server._session_summary(job_dir)
        self.assertEqual(summary['status'], 'review_required')
        self.assertEqual(summary['review_summary'], 'Packer 3.88" Section B\u2014B: confirm R2? "0.13 in"')
        self.assertNotIn('\ufffd', summary['clarification'])
        self.assertEqual(summary['review_items'][0]['item'], 'R2" radius')

    def test_clean_bridge_text_fixes_garbled_quotes_without_breaking_questions(self):
        raw = 'Confirm 3.88\ufffd?" width \u00e2\u20ac\u0153A\u00e2\u20ac\u009d and section B\u00e2\u20ac\u201dB? "Yes"'
        cleaned = codex_acp_bridge.clean_bridge_text(raw)
        self.assertEqual(cleaned, 'Confirm 3.88" width "A" and section B\u2014B? "Yes"')


if __name__ == '__main__':
    unittest.main()

