"""Verification tests for the modular frontend/studio backend and CSS/ES module layout."""

import re
import shutil
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from urllib.request import urlopen


REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / 'frontend'
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

import server  # noqa: E402


EXPECTED_STUDIO_MODULES = (
    '__init__.py',
    'config.py',
    'builds.py',
    'kernels.py',
    'sessions.py',
    'preview.py',
    'build_runner.py',
    'handlers.py',
)

EXPECTED_CSS_MODULES = (
    'tokens.css',
    'buttons.css',
    'layout.css',
    'viewport.css',
    'components.css',
)

EXPECTED_JS_MODULES = (
    'state.js',
    'feedback.js',
    'telemetry.js',
    'viewport.js',
    'attachments.js',
    'clarification.js',
    'engines.js',
    'sessions.js',
    'builds.js',
    'ui.js',
    'main.js',
)


class ModularArchitectureTests(unittest.TestCase):
    def test_expected_module_files_exist(self):
        for name in EXPECTED_STUDIO_MODULES:
            path = FRONTEND_DIR / 'studio' / name
            self.assertTrue(path.is_file(), f'Missing studio module: {path}')
        for name in EXPECTED_CSS_MODULES:
            path = FRONTEND_DIR / 'css' / name
            self.assertTrue(path.is_file(), f'Missing CSS module: {path}')
            self.assertGreater(path.stat().st_size, 0, f'Empty CSS module: {path}')
        for name in EXPECTED_JS_MODULES:
            path = FRONTEND_DIR / 'js' / name
            self.assertTrue(path.is_file(), f'Missing JS module: {path}')
            self.assertGreater(path.stat().st_size, 0, f'Empty JS module: {path}')

    def test_index_html_links_css_and_es_module_entrypoint(self):
        html = (FRONTEND_DIR / 'index.html').read_text(encoding='utf-8')
        for css_name in EXPECTED_CSS_MODULES:
            self.assertIn(f'./css/{css_name}', html)
        self.assertIn('<script type="module" src="./js/main.js"></script>', html)
        self.assertNotIn('<style>', html)

    def test_every_inline_html_handler_is_bound_on_window_in_main_js(self):
        html = (FRONTEND_DIR / 'index.html').read_text(encoding='utf-8')
        main_js = (FRONTEND_DIR / 'js' / 'main.js').read_text(encoding='utf-8')
        self.assertIn('Object.assign(window, {', main_js)
        bound_block = main_js.split('Object.assign(window, {', 1)[1].split('});', 1)[0]
        bound_names = set(re.findall(r'\b([A-Za-z_$][A-Za-z0-9_$]*)\b', bound_block))

        handlers = re.findall(r'\bon[a-z]+\s*=\s*"([^"]+)"', html)
        self.assertGreater(len(handlers), 0)
        dom_builtins = {'getElementById', 'click'}
        for expr in handlers:
            for fn in re.findall(r'\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(', expr):
                if fn in dom_builtins:
                    continue
                self.assertIn(
                    fn,
                    bound_names,
                    f'Inline HTML handler `{fn}()` is not exposed on window in frontend/js/main.js',
                )

    @unittest.skipUnless(shutil.which('node'), 'Node.js runtime required for ES module syntax/import checks')
    def test_all_js_modules_pass_node_syntax_and_esm_import(self):
        for name in EXPECTED_JS_MODULES:
            proc = subprocess.run(
                ['node', '--check', str(FRONTEND_DIR / 'js' / name)],
                capture_output=True,
                text=True,
                encoding='utf-8',
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, f'{name} failed node --check: {proc.stderr}')

        esm_probe = r"""
import { pathToFileURL } from 'node:url';
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.document = {
  documentElement: { setAttribute() {}, removeAttribute() {}, getAttribute() { return null; } },
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener: () => {},
};
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
await import(pathToFileURL(process.argv[1]).href);
process.stdout.write('ESM_OK');
"""
        proc = subprocess.run(
            ['node', '--input-type=module', '-e', esm_probe, str(FRONTEND_DIR / 'js' / 'main.js')],
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), 'ESM_OK')

    def test_http_handler_serves_modular_html_css_and_js_with_strict_mime_types(self):
        httpd = server.ThreadedHTTPServer(('127.0.0.1', 0), server.CADStudioHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f'http://127.0.0.1:{port}/', timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn('text/html', resp.headers.get('Content-Type', ''))
                body = resp.read().decode('utf-8')
                self.assertIn('./js/main.js', body)

            for css_name in EXPECTED_CSS_MODULES:
                with urlopen(f'http://127.0.0.1:{port}/css/{css_name}', timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn('text/css', resp.headers.get('Content-Type', ''))

            for js_name in EXPECTED_JS_MODULES:
                with urlopen(f'http://127.0.0.1:{port}/js/{js_name}', timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    ctype = resp.headers.get('Content-Type', '')
                    self.assertIn('javascript', ctype.lower(), f'Bad JS MIME type for {js_name}: {ctype}')
        finally:
            httpd.shutdown()
            httpd.server_close()

    @unittest.skipUnless(shutil.which('node'), 'Node.js runtime required for interaction checks')
    def test_six_motion_interactions_behave_correctly_in_node_esm(self):
        script = r"""
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const jsDir = process.argv[1];
const docListeners = {};
const winListeners = {};

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach(x => x && set.add(x)),
    remove: (...c) => c.forEach(x => set.delete(x)),
    toggle: (c, f) => (f === undefined ? (set.has(c) ? (set.delete(c), false) : (set.add(c), true)) : (f ? set.add(c) : set.delete(c), Boolean(f))),
    contains: (c) => set.has(c),
    _set: set,
  };
}

function makeStyle() {
  return {
    setProperty(k, v) { this[k] = String(v); },
    getPropertyValue(k) { return this[k] || ''; },
  };
}

function makeEl(id = '', tag = 'div', classes = []) {
  const listeners = {};
  const style = makeStyle();
  const classList = makeClassList(classes);
  const el = {
    id,
    tagName: tag.toUpperCase(),
    set className(v) {
      classList._set.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach(c => classList._set.add(c));
    },
    get className() { return Array.from(classList._set).join(' '); },
    style,
    dataset: {},
    children: [],
    parentNode: null,
    isConnected: true,
    checked: true,
    disabled: false,
    offsetWidth: 88,
    offsetHeight: 30,
    offsetLeft: 24,
    offsetTop: 8,
    innerText: '',
    textContent: '',
    value: '',
    attributes: {},
    options: [],
    classList,
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    addEventListener(type, fn) { (listeners[type] ||= []).push(fn); },
    dispatch(type, evt) { (listeners[type] || []).forEach(fn => fn(evt)); },
    matches(sel) {
      return sel.split(',').map(s => s.trim()).some(part => {
        if (part.startsWith('#')) return this.id === part.slice(1);
        if (part.startsWith('.')) {
          return part.slice(1).split('.').every(cls => this.classList.contains(cls));
        }
        return false;
      });
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur.matches(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    getBoundingClientRect: () => ({ left: 100, top: 100, width: 140, height: 38, right: 240, bottom: 138 }),
    querySelector: (sel) => el.children.find(ch => ch.matches(sel)) || null,
    querySelectorAll: (sel) => el.children.filter(ch => ch.matches(sel)),
    prepend(n) { n.parentNode = el; el.children.unshift(n); },
    append(...nodes) { nodes.forEach(n => { n.parentNode = el; el.children.push(n); }); },
    appendChild(n) { n.parentNode = el; el.children.push(n); return n; },
    remove() {
      if (el.parentNode) {
        el.parentNode.children = el.parentNode.children.filter(c => c !== el);
        el.parentNode = null;
      }
      el.isConnected = false;
    },
    set innerHTML(v) { if (!v) el.children = []; el._html = v; },
    get innerHTML() { return el._html || ''; },
    focus() {},
    blur() {},
  };
  return el;
}

const byId = {};
function reg(id, tag = 'div', classes = []) {
  byId[id] = makeEl(id, tag, classes);
  return byId[id];
}

// 1. Toggle Squash + Magnetic elements
const verifyLabel = reg('verifySwitchLabel', 'label', ['pace-caption', 'verify-switch']);
const verifyInput = reg('verifyPhaseToggle', 'input', ['verify-switch-input']);
verifyInput.parentNode = verifyLabel;
const magBtn = reg('btnBuild', 'button', ['btn', 'btn-primary', 'btn-magnetic']);
const themeBtn = reg('themeToggleBtn', 'button', ['btn', 'btn-sm', 'theme-toggle-btn', 'btn-magnetic']);

// 2. Tap Pill Glide elements
const sessTabs = reg('sessionTabs', 'div', ['session-tabs']);
const sessA = makeEl('', 'button', ['session-tab', 'active']); sessA.offsetLeft = 10; sessA.offsetWidth = 80;
const sessB = makeEl('', 'button', ['session-tab']); sessB.offsetLeft = 96; sessB.offsetWidth = 92;
sessTabs.append(sessA, sessB);

const consoleGroup = reg('consoleFilterGroup', 'div', ['console-filter-group']);
const cfAll = makeEl('', 'button', ['console-filter-btn', 'active']); cfAll.dataset.logfilter = 'all'; cfAll.offsetLeft = 2; cfAll.offsetWidth = 34;
const cfWarn = makeEl('', 'button', ['console-filter-btn']); cfWarn.dataset.logfilter = 'warn'; cfWarn.offsetLeft = 40; cfWarn.offsetWidth = 66;
consoleGroup.append(cfAll, cfWarn);

const presetGrid = reg('presetChipsGrid', 'div', ['preset-chips']);
const chipA = makeEl('', 'button', ['chip-btn', 'active']); chipA.offsetLeft = 12; chipA.offsetTop = 28; chipA.offsetWidth = 74; chipA.offsetHeight = 26;
presetGrid.append(chipA);

// 3. Skeleton Handoff + Search Expand + Velocity Tilt elements
const analysisEmpty = reg('analysisEmpty');
const analysisSkeleton = reg('analysisSkeleton');
const analysisCard = reg('analysisCard');
reg('analysisTitle'); reg('analysisSubtitle'); reg('analysisUnitsTag');
reg('analysisTargetVol'); reg('analysisConfig'); reg('analysisCallouts'); reg('analysisFeaturesList');
reg('previewImg', 'img', ['preview-canvas-img']);
reg('emptyPreview');
reg('preview2dSkeleton');
reg('previewTitle'); reg('sheetCounter'); reg('btnPrevSheet', 'button'); reg('btnNextSheet', 'button');
reg('attachmentsTray'); reg('attachmentCount'); reg('trayActions');
const termLog = reg('terminalLog');
const sessHistList = reg('sessionHistoryList');
const attCard = reg('attCard1', 'div', ['attachment-card']);
const viewportStage = reg('previewStage', 'div', ['viewport-stage']);
const modelList = reg('modelPickerList');
const modelTitle = reg('modelPickerTitle');
const modelCount = reg('modelPickerCount');

const doc = {
  getElementById: (id) => byId[id] || null,
  querySelector: (sel) => Object.values(byId).find(el => el.matches(sel)) || null,
  querySelectorAll: (sel) => {
    const out = [];
    if (sel.includes('.console-filter-btn')) out.push(cfAll, cfWarn);
    if (sel.includes('.chip-btn')) out.push(chipA);
    return out;
  },
  createElement: (tag) => makeEl('', tag),
  addEventListener: (t, fn) => { (docListeners[t] ||= []).push(fn); },
  documentElement: reg('html', 'html'),
};

globalThis.document = doc;
globalThis.window = {
  document: doc,
  addEventListener: (t, fn) => { (winListeners[t] ||= []).push(fn); },
  removeEventListener: () => {},
  matchMedia: (q) => ({ matches: !String(q).includes('prefers-reduced-motion') }),
};
globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
let nextRaf = null;
globalThis.requestAnimationFrame = (fn) => { nextRaf = fn; return 1; };
globalThis.cancelAnimationFrame = () => { nextRaf = null; };

let resolveAnalyze;
globalThis.fetch = () => new Promise((res) => { resolveAnalyze = res; });

const { state } = await import(pathToFileURL(path.join(jsDir, 'state.js')).href);
const feedback = await import(pathToFileURL(path.join(jsDir, 'feedback.js')).href);
const attachments = await import(pathToFileURL(path.join(jsDir, 'attachments.js')).href);
const sessions = await import(pathToFileURL(path.join(jsDir, 'sessions.js')).href);
const engines = await import(pathToFileURL(path.join(jsDir, 'engines.js')).href);
const viewport = await import(pathToFileURL(path.join(jsDir, 'viewport.js')).href);

feedback.initInteractiveFeedback();

// Check 1: Toggle Squash (Verify switch + button toggle click)
feedback.setVerifyPhase(false, true);
if (!verifyLabel.classList.contains('is-squashing-off')) throw new Error('Verify switch did not trigger squash-off');
(docListeners.click || []).forEach(fn => fn({ detail: 1, target: themeBtn }));
if (!themeBtn.classList.contains('is-toggle-squash')) throw new Error('Theme toggle click did not trigger is-toggle-squash');

// Check 2: Magnetic Button pull + snap back
(docListeners.pointermove || []).forEach(fn => fn({ clientX: 230, clientY: 112, target: magBtn }));
if (!magBtn.classList.contains('is-magnet-active') || magBtn.style.getPropertyValue('--mag-x') === '0px') {
  throw new Error('Magnetic button did not pull toward pointer');
}
(docListeners.pointerdown || []).forEach(fn => fn({ button: 0, clientX: 230, clientY: 112, target: magBtn }));
if (magBtn.classList.contains('is-magnet-active') || magBtn.style.getPropertyValue('--mag-x') !== '0px') {
  throw new Error('Magnetic button did not release on pointerdown');
}

// Check 3: Tap Pill Glide (Session tabs, Console filter, Preset chips)
feedback.syncSessionGlide(sessTabs, true);
if (!sessTabs.classList.contains('pill-ready') || !sessTabs.querySelector('.session-glide-bar')) {
  throw new Error('Session glide bar not initialized');
}
sessA.classList.remove('active'); sessB.classList.add('active');
feedback.syncSessionGlide(sessTabs, false);
if (sessTabs.querySelector('.session-glide-bar').style.transform !== 'translateX(96px)') {
  throw new Error('Session glide bar did not move to second tab');
}
feedback.syncConsoleFilterGlide(consoleGroup, false);
if (!consoleGroup.classList.contains('pill-ready') || !consoleGroup.querySelector('.console-filter-pill')) {
  throw new Error('Console filter pill glide failed');
}
feedback.syncPresetGlide(presetGrid, false);
if (!presetGrid.classList.contains('pill-ready') || !presetGrid.querySelector('.preset-glide-pill')) {
  throw new Error('Preset chips glide failed');
}

// Check 4: Skeleton Handoff (Blueprint analysis + Model sync + 2D image handoff)
const analysisPromise = attachments.fetchBlueprintAnalysis('part.pdf');
if (analysisSkeleton.style.display !== 'flex' || analysisCard.style.display !== 'none') {
  throw new Error('Analysis skeleton did not appear while loading');
}
resolveAnalyze({ json: async () => ({ ok: true, title: 'Part A', units: 'MMGS', callouts: [12], features: ['Extrude'], feature_count: 1 }) });
await analysisPromise;
if (analysisSkeleton.style.display !== 'none' || analysisCard.style.display !== 'flex' || !analysisCard.classList.contains('is-handoff-in')) {
  throw new Error('Analysis card skeleton handoff failed');
}

state._modelPickerState.kind = 'codex';
state.modelSyncing.codex = true;
engines.renderModelPickerList();
if (modelList.children.length !== 5 || !modelList.children[0].classList.contains('skel-model-row')) {
  throw new Error('Model picker skeleton rows missing during sync');
}

viewport.loadPreviewImageWithHandoff(byId.previewImg, byId.emptyPreview, byId.preview2dSkeleton, '/uploads/a.png');
if (byId.preview2dSkeleton.style.display !== 'flex' || !byId.previewImg.classList.contains('is-loading-handoff')) {
  throw new Error('2D preview skeleton did not show during image load');
}
byId.previewImg.onload();
if (byId.preview2dSkeleton.style.display !== 'none' || byId.previewImg.classList.contains('is-loading-handoff')) {
  throw new Error('2D preview skeleton did not hand off on onload');
}

// Check 5: Search Expand (Session History filter + Build Console filter)
state.sessions = [
  { id: 's1', title: 'Valve Body', engine: 'codex', backend: 'solidcraft', status: 'completed', drawings: ['valve.pdf'] },
  { id: 's2', title: 'Packer Ring', engine: 'api', backend: 'solidcraft', status: 'failed', drawings: ['ring.pdf'] },
];
state.sessionSearchQuery = 'valve';
sessions.renderSessionHistory();
if (sessHistList.children.length !== 1 || !sessHistList.children[0].children[1].innerText.includes('Valve')) {
  throw new Error('Session history search filter failed');
}

termLog.innerHTML = '';
feedback.appendLog('Codex built valve', 'success');
feedback.appendLog('Local cache hit', 'muted');
state.consoleSearchQuery = 'VALVE';
feedback.applyConsoleSearchFilter();
if (termLog.children[0].classList.contains('is-search-hidden') || !termLog.children[1].classList.contains('is-search-hidden')) {
  throw new Error('Console log search filter failed');
}

// Check 6: Velocity Tilt (applies to attachment cards, never CAD viewportStage)
(docListeners.pointermove || []).forEach(fn => fn({ clientX: 100, clientY: 100, target: attCard }));
await new Promise(r => setTimeout(r, 12));
(docListeners.pointermove || []).forEach(fn => fn({ clientX: 220, clientY: 110, target: attCard }));
if (typeof nextRaf === 'function') nextRaf();
if (!attCard.style.getPropertyValue('--vtilt-deg') || attCard.style.getPropertyValue('--vtilt-deg') === '0deg') {
  throw new Error('Attachment card did not receive velocity tilt');
}
(docListeners.pointermove || []).forEach(fn => fn({ clientX: 300, clientY: 120, target: viewportStage }));
if (viewportStage.style.getPropertyValue('--vtilt-deg')) {
  throw new Error('CAD viewportStage should remain strictly flat with zero tilt');
}

process.stdout.write('ALL_SIX_MOTIONS_OK');
"""
        proc = subprocess.run(
            ['node', '--input-type=module', '-e', script, str(FRONTEND_DIR / 'js')],
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertEqual(proc.stdout.strip(), 'ALL_SIX_MOTIONS_OK')


if __name__ == '__main__':
    unittest.main()
