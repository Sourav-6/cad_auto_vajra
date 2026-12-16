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


if __name__ == '__main__':
    unittest.main()
