"""Regression tests for the clarification (needs-input) dock.

The dock must never be dismissed by a background session refresh: the build
completion path schedules ``loadSessions()`` a fraction of a second after the
``complete`` event, and that refresh used to close the dock before the user
could read or edit it.
"""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / 'frontend'
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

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
        occurrences = INDEX_HTML.count('presentNeedsInput(')
        # definition + SSE failure branch + SSE success branch + JSON fallback
        self.assertGreaterEqual(occurrences, 4)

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


if __name__ == '__main__':
    unittest.main()
