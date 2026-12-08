"""Tests for the build-session scanner and session filesystem guards."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / 'frontend'
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

import server  # noqa: E402


def make_job(root, name, checkpoint=None, evidence=None, validation=None, files=()):
    job_dir = Path(root) / name
    job_dir.mkdir(parents=True, exist_ok=True)
    if checkpoint is not None:
        (job_dir / 'checkpoint.json').write_text(json.dumps(checkpoint), encoding='utf-8')
    if evidence is not None:
        (job_dir / 'evidence.json').write_text(json.dumps(evidence), encoding='utf-8')
    if validation is not None:
        (job_dir / 'validation.json').write_text(json.dumps(validation), encoding='utf-8')
    for filename, content in files:
        (job_dir / filename).write_text(content, encoding='utf-8')
    return job_dir


class SessionScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_lists_every_status_newest_first(self):
        make_job(self.root, 'codex_done_00000001', checkpoint={
            'status': 'completed',
            'model': 'gpt-6.2-astra',
            'drawing_paths': [str(self.root / 'part_a.pdf')],
            'updated_at': '2026-12-04T10:00:00',
        })
        stopped_dir = self.root / 'codex_stopped_00000002'
        make_job(self.root, 'codex_stopped_00000002', checkpoint={
            'status': 'stopped',
            'failure_reason': 'user stopped',
            'partial_sc_path': str(stopped_dir / 'partial.sc'),
        }, files=[('partial.sc', 'partial')])
        make_job(self.root, 'legacy_00000003', evidence={
            'root_document': 'legacy_drawing.PDF',
            'documents': [{'name': 'legacy_drawing.PDF'}],
        })

        sessions = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())
        by_id = {s['id']: s for s in sessions}

        self.assertEqual(len(sessions), 3)
        self.assertEqual(by_id['codex_done_00000001']['status'], 'completed')
        self.assertEqual(by_id['codex_done_00000001']['title'], 'part_a.pdf')
        self.assertFalse(by_id['codex_done_00000001']['resumable'])

        self.assertEqual(by_id['codex_stopped_00000002']['status'], 'stopped')
        self.assertTrue(by_id['codex_stopped_00000002']['resumable'])
        self.assertEqual(by_id['codex_stopped_00000002']['failure_reason'], 'user stopped')
        self.assertTrue(by_id['codex_stopped_00000002']['partial'])

        self.assertEqual(by_id['legacy_00000003']['status'], 'archived')
        self.assertFalse(by_id['legacy_00000003']['has_checkpoint'])
        self.assertEqual(by_id['legacy_00000003']['title'], 'legacy_drawing.PDF')

    def test_explicit_session_name_wins_and_is_not_an_output(self):
        job_dir = make_job(self.root, 'codex_named_00000007', checkpoint={
            'status': 'completed',
            'drawing_paths': [str(self.root / 'ignored.pdf')],
        })
        self.assertEqual(server._write_session_name(job_dir, '  Bracket   redesign  '), 'Bracket redesign')
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['title'], 'Bracket redesign')
        self.assertEqual(session['name'], 'Bracket redesign')
        self.assertNotIn('session.json', [o['name'] for o in session['outputs']])

    def test_created_session_is_a_named_new_tab(self):
        session = server._create_session('  My part  ', engine='codex', jobs_root=self.root)
        self.assertTrue(session['id'].startswith('session_my_part_'))
        self.assertEqual(session['title'], 'My part')
        self.assertEqual(session['name'], 'My part')
        self.assertEqual(session['status'], 'new')
        self.assertEqual(session['engine'], 'codex')
        self.assertFalse(session['has_checkpoint'])
        self.assertEqual(session['outputs'], [])

        job_dir = self.root / session['id']
        self.assertTrue((job_dir / 'session.json').is_file())

        self.assertEqual(server._write_session_name(job_dir, 'Renamed part'), 'Renamed part')
        meta = json.loads((job_dir / 'session.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['name'], 'Renamed part')
        self.assertEqual(meta['status'], 'new')
        self.assertEqual(meta['engine'], 'codex')

        server._write_session_meta(job_dir, status='completed')
        scanned = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(scanned['status'], 'completed')
        self.assertEqual(scanned['engine'], 'codex')

    def test_created_api_session_keeps_api_engine(self):
        session = server._create_session('  API part  ', engine='api', jobs_root=self.root)
        self.assertEqual(session['engine'], 'api')
        self.assertEqual(session['status'], 'new')
        job_dir = self.root / session['id']
        self.assertTrue((job_dir / 'session.json').is_file())
        meta = json.loads((job_dir / 'session.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['engine'], 'api')

    def test_api_job_folder_infers_api_engine(self):
        make_job(self.root, 'api_bracket_00000009', checkpoint={'status': 'completed'})
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['engine'], 'api')

    def test_session_summary_reports_build_metrics(self):
        job_dir = make_job(self.root, 'session_metrics_00000008', checkpoint={'status': 'completed'})
        server._write_session_meta(
            job_dir,
            part_name='Parametric Bracket',
            volume_mm3=1250.5,
            features=7,
        )
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['part_name'], 'Parametric Bracket')
        self.assertEqual(session['volume_mm3'], 1250.5)
        self.assertEqual(session['features'], 7)

    def test_active_build_overrides_checkpoint_status(self):
        make_job(self.root, 'codex_live_00000004', checkpoint={'status': 'stopped'})
        sessions = server._scan_sessions(
            limit=10, jobs_root=self.root, active_ids=frozenset({'codex_live_00000004'})
        )
        self.assertEqual(sessions[0]['status'], 'running')
        self.assertTrue(sessions[0]['active'])
        self.assertFalse(sessions[0]['resumable'])

    def test_stale_running_checkpoint_becomes_stopped(self):
        job_dir = make_job(self.root, 'codex_stale_00000006', checkpoint={'status': 'running'})
        old = time.time() - 3600
        os.utime(job_dir / 'checkpoint.json', (old, old))
        os.utime(job_dir, (old, old))
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['status'], 'stopped')
        self.assertTrue(session['resumable'])
        self.assertFalse(session['active'])

    def test_validation_fallback_and_outputs(self):
        make_job(
            self.root,
            'codex_validated_00000005',
            validation={'ok': True},
            files=[
                ('codex_part.step', 'step'),
                ('codex_part.sc', 'sc'),
                ('overview.png', 'png'),
                ('notes.txt', 'ignored'),
            ],
        )
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['status'], 'completed')
        kinds = [o['kind'] for o in session['outputs']]
        self.assertIn('sc', kinds)
        self.assertIn('step', kinds)
        self.assertIn('png', kinds)
        self.assertNotIn('txt', kinds)
        self.assertTrue(session['preview_url'].endswith('/overview.png'))
        self.assertIn('/codex_validated_00000005/', session['preview_url'])

    def test_limit_is_applied(self):
        for index in range(4):
            make_job(self.root, f'job_{index}', checkpoint={'status': 'completed'})
        sessions = server._scan_sessions(limit=2, jobs_root=self.root, active_ids=frozenset())
        self.assertEqual(len(sessions), 2)

    def test_missing_root_is_empty(self):
        sessions = server._scan_sessions(limit=5, jobs_root=self.root / 'nope', active_ids=frozenset())
        self.assertEqual(sessions, [])


class SessionPathTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_resolves_plain_id(self):
        make_job(self.root, 'job_ok_1234')
        resolved = server._resolve_session_dir('job_ok_1234', jobs_root=self.root)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.name, 'job_ok_1234')

    def test_rejects_traversal_and_absolute(self):
        self.assertIsNone(server._resolve_session_dir('..', jobs_root=self.root))
        self.assertIsNone(server._resolve_session_dir('../outside', jobs_root=self.root))
        self.assertIsNone(server._resolve_session_dir(str(self.root), jobs_root=self.root))
        self.assertIsNone(server._resolve_session_dir('', jobs_root=self.root))
        self.assertIsNone(server._resolve_session_dir('bad/slash', jobs_root=self.root))

    def test_rejects_missing_and_files(self):
        (self.root / 'not_a_dir.txt').write_text('x', encoding='utf-8')
        self.assertIsNone(server._resolve_session_dir('not_a_dir.txt', jobs_root=self.root))
        self.assertIsNone(server._resolve_session_dir('absent', jobs_root=self.root))

    def test_delete_removes_session(self):
        job_dir = make_job(self.root, 'job_delete_1234', checkpoint={'status': 'completed'},
                           files=[('part.sc', 'sc')])
        result = server._delete_session('job_delete_1234', jobs_root=self.root)
        self.assertTrue(result['ok'])
        self.assertEqual(result['removed_files'], 2)
        self.assertFalse(job_dir.exists())

    def test_delete_refuses_active_and_unknown(self):
        make_job(self.root, 'job_active_1234', checkpoint={'status': 'stopped'})
        original = server._active_job_ids
        server._active_job_ids = lambda: frozenset({'job_active_1234'})
        try:
            result = server._delete_session('job_active_1234', jobs_root=self.root)
            self.assertFalse(result['ok'])
            self.assertIn('running', result['error'])
        finally:
            server._active_job_ids = original

        self.assertFalse(server._delete_session('missing', jobs_root=self.root)['ok'])


if __name__ == '__main__':
    unittest.main()
