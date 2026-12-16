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

import codex_acp_bridge  # noqa: E402
import server  # noqa: E402


INDEX_HTML = (FRONTEND_DIR / 'index.html').read_text(encoding='utf-8')


def js_function_body(source, name):
    """Return the body of a JS function declared with the editor's indentation."""
    pattern = re.compile(
        r'\n    (?:async )?function ' + re.escape(name) + r'\([^\n]*\n(.*?)\n    \}\n',
        re.DOTALL,
    )
    match = pattern.search(source)
    if not match:
        raise AssertionError(f'function {name} not found in index.html')
    return match.group(1)


class ClarificationDockWiringTests(unittest.TestCase):
    def test_session_activation_does_not_dismiss_the_dock(self):
        body = js_function_body(INDEX_HTML, 'activateSession')
        self.assertNotIn('closeClarificationModal(', body)
        self.assertIn('syncClarificationForSession(', body)

    def test_workspace_reset_only_clears_the_dock_explicitly(self):
        body = js_function_body(INDEX_HTML, 'resetSessionWorkspace')
        self.assertNotIn('closeClarificationModal(', body)
        self.assertIn('clearClarification', body)

    def test_needs_input_is_presented_from_every_build_path(self):
        self.assertIn('function presentNeedsInput(', INDEX_HTML)
        self.assertIn('function extractReviewText(', INDEX_HTML)
        occurrences = INDEX_HTML.count('presentNeedsInput(')
        # definition + SSE ok===false branch + SSE ok!==false branch + JSON fallback
        self.assertGreaterEqual(occurrences, 4)
        sse_fail_block = INDEX_HTML.split('if (data.ok === false)', 1)[1].split('eventSource.close();', 1)[0]
        self.assertIn('reviewRequired', sse_fail_block)
        self.assertIn('presentNeedsInput(', sse_fail_block)

    def test_fallback_branch_checks_needs_input_before_failure(self):
        fallback = INDEX_HTML.split('async function fallbackDirectBuild()', 1)[1]
        fallback = fallback.split('\n    function ', 1)[0]
        needs_input_at = fallback.find('data.needs_input')
        failed_at = fallback.find('data.ok === false')
        self.assertNotEqual(needs_input_at, -1)
        self.assertNotEqual(failed_at, -1)
        self.assertLess(needs_input_at, failed_at)

    def test_bridges_persist_the_clarification_text(self):
        for relative in ('scripts/codex_acp_bridge.py', 'scripts/api_agent_bridge.py'):
            source = (REPO_ROOT / relative).read_text(encoding='utf-8')
            self.assertIn('"clarification"', source, relative)

    @unittest.skipUnless(shutil.which('node'), 'Node.js runtime required for frontend JS test')
    def test_ok_false_review_required_opens_dock_on_sse_and_fallback(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const html = fs.readFileSync(process.argv[1], 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
const mainScript = scripts[scripts.length - 1];

function makeClassList(el) {
  const set = new Set();
  return {
    add: (...c) => c.forEach(x => set.add(x)),
    remove: (...c) => c.forEach(x => set.delete(x)),
    toggle: (c, f) => (f === undefined ? (set.has(c) ? (set.delete(c), false) : (set.add(c), true)) : (f ? set.add(c) : set.delete(c), Boolean(f))),
    contains: (c) => set.has(c),
  };
}
function makeEl(id = '', tag = 'div') {
  const el = {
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
    set innerHTML(v) { if (!v) this.children = []; this._html = v; },
    get innerHTML() { return this._html || ''; },
  };
  return el;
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
const ctx = {
  window: { addEventListener: () => {}, removeEventListener: () => {}, matchMedia: () => ({ matches: false }) },
  document: doc,
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  navigator: {},
  requestAnimationFrame: (fn) => 0,
  cancelAnimationFrame: () => {},
  setTimeout: (fn) => { return 0; },
  clearTimeout: () => {},
  fetch: async (url) => ({ json: async () => ({ ...payload, message: 'Review required' }) }),
  EventSource: FakeEventSource,
  console: { log: () => {}, warn: () => {}, error: () => {} },
};
ctx.window.document = doc;
vm.runInNewContext(mainScript, ctx);

ctx.sessions = [{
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
ctx.activeSessionId = 'session_platepaker_8ca37c59';
ctx.triggerBuild('session_platepaker_8ca37c59');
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
// Background session refresh while user types must keep dock open and preserve edits.
byId.clarificationInput.focus();
byId.clarificationInput.value = 'Use 0.13 in for top R2';
ctx.syncClarificationForSession(ctx.sessions[0]);
if (!byId.clarificationModal.classList.contains('open') || byId.clarificationInput.value !== 'Use 0.13 in for top R2') {
  throw new Error('Session refresh disturbed editable dock');
}
doc.activeElement = null;
ctx.syncClarificationForSession(ctx.sessions[0]);
if (!byId.clarificationModal.classList.contains('open')) throw new Error('Idle session refresh closed review_required dock');

// Now verify non-SSE fallbackDirectBuild parity.
ctx.resetClarification();
ctx.activeBuildId = null;
byId.clarificationInput.value = '';
(async () => {
  await ctx.fallbackDirectBuild();
  if (!byId.clarificationModal.classList.contains('open')) throw new Error('fallbackDirectBuild ok:false review_required did not open dock');
  if (byId.clarifyReviewTableBody.children.length !== 1) throw new Error('fallbackDirectBuild review table missing');
  if (byId.clarificationInput.disabled || !byId.clarificationInput.value.includes('R2 corner ambiguity')) {
    throw new Error('fallbackDirectBuild textarea not editable/populated');
  }
  process.stdout.write('NODE_CLARIFY_PARITY_OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ['node', '-e', script, str(FRONTEND_DIR / 'index.html')],
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), 'NODE_CLARIFY_PARITY_OK')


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
