"""Tests for the CAD-kernel (backend) selection plumbing.

SolidCraft remains the default and must keep working unchanged; SolidWorks is an
optional kernel selected per request/session. These tests cover the boundary
logic only (no COM, no SolidWorks installation required).
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / 'frontend'
if str(FRONTEND_DIR) not in sys.path:
    sys.path.insert(0, str(FRONTEND_DIR))

import server  # noqa: E402


class KernelSelectionTests(unittest.TestCase):
    def test_default_kernel_is_solidcraft(self):
        self.assertEqual(server.normalize_kernel(''), server.DEFAULT_KERNEL)
        self.assertEqual(server.normalize_kernel(None), server.DEFAULT_KERNEL)
        self.assertIn(server.normalize_kernel(''), server.KERNELS)

    def test_known_kernels_are_case_insensitive(self):
        self.assertEqual(server.normalize_kernel(' SolidCraft '), 'solidcraft')
        self.assertEqual(server.normalize_kernel('SOLIDWORKS'), 'solidworks')

    def test_unknown_kernel_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            server.normalize_kernel('freecad')
        message = str(ctx.exception)
        self.assertIn('freecad', message)
        self.assertIn('solidcraft', message)
        self.assertIn('solidworks', message)

    def test_solidcraft_backend_delegates_to_existing_args(self):
        sentinel = (['solidcraft-cli', 'mcp'], False, 'SolidCraft Engine (Headless MCP)')
        with mock.patch.object(server, 'get_solidcraft_args', return_value=sentinel) as get_args:
            self.assertEqual(server.get_backend_args('solidcraft'), sentinel)
        get_args.assert_called_once()

    def test_solidworks_backend_fails_clearly_when_unavailable(self):
        status = {
            'available': False,
            'installed': False,
            'reason': 'SolidWorks is not installed on this machine.',
        }
        with mock.patch.object(server, 'get_solidworks_status', return_value=status):
            with self.assertRaises(server.BackendUnavailable) as ctx:
                server.get_backend_args('solidworks')
        message = str(ctx.exception)
        self.assertIn('SolidWorks backend unavailable', message)
        self.assertIn('not installed', message)

    def test_solidworks_backend_launches_adapter_when_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter_dir = Path(tmp) / 'solidworks'
            adapter_dir.mkdir()
            adapter = adapter_dir / 'solidworks_mcp_server.py'
            adapter.write_text('', encoding='utf-8')
            status = {
                'available': True,
                'installed': True,
                'running': True,
                'version': '2024',
                'reason': '',
            }
            with mock.patch.object(server, 'SCRIPTS_DIR', Path(tmp)), \
                    mock.patch.object(server, 'get_solidworks_status', return_value=status):
                args, is_live, description = server.get_backend_args('solidworks')
        self.assertEqual(args[1], str(adapter))
        self.assertTrue(is_live)
        self.assertIn('SolidWorks', description)

    def test_blueprint_with_solidworks_is_blocked(self):
        message = server._kernel_combination_error('solidworks', 'local')
        self.assertIn('Blueprint', message)
        self.assertIn('M4', message)
        self.assertEqual(server._kernel_combination_error('solidcraft', 'local'), '')
        self.assertEqual(server._kernel_combination_error('solidworks', 'api'), '')

    def test_codex_with_solidworks_is_allowed(self):
        self.assertEqual(server._kernel_combination_error('solidworks', 'codex'), '')
        self.assertEqual(server._kernel_combination_error('solidcraft', 'codex'), '')

    def test_native_model_path_follows_kernel(self):
        self.assertEqual(server.native_model_path(Path('job'), 'part', 'solidworks').name, 'part.sldprt')
        self.assertEqual(server.native_model_path(Path('job'), 'part', 'SOLIDWORKS').name, 'part.sldprt')
        self.assertEqual(server.native_model_path(Path('job'), 'part', 'solidcraft').name, 'part.sc')
        self.assertEqual(server.native_model_path(Path('job'), 'part', None).name, 'part.sc')

    def test_unavailable_error_is_empty_for_solidcraft(self):
        self.assertEqual(server._kernel_unavailable_error('solidcraft'), '')

    def test_unavailable_error_names_adapter(self):
        status = {'available': False, 'reason': 'SolidWorks adapter is not installed.'}
        with mock.patch.object(server, 'get_solidworks_status', return_value=status):
            message = server._kernel_unavailable_error('solidworks')
        self.assertIn('SolidWorks backend unavailable', message)
        self.assertIn('adapter', message)


class SolidWorksStatusTests(unittest.TestCase):
    def setUp(self):
        server._reset_solidworks_status_cache()

    def tearDown(self):
        server._reset_solidworks_status_cache()

    def test_status_shape(self):
        status = server.get_solidworks_status(refresh=True)
        for key in ('available', 'installed', 'adapter', 'com_ready', 'version',
                    'running', 'status', 'description', 'reason', 'capabilities'):
            self.assertIn(key, status)
        self.assertIsInstance(status['available'], bool)
        self.assertIsInstance(status['installed'], bool)
        self.assertIsInstance(status['running'], bool)
        if not status['available']:
            self.assertTrue(status['reason'], 'unavailable status must explain why')

    def test_status_reports_the_command_manifest(self):
        manifest = server.get_solidworks_status(refresh=True)['capabilities']
        self.assertTrue(manifest['available'], manifest)
        self.assertEqual(manifest['kernel'], 'solidworks')
        self.assertEqual(manifest['manifest_version'], 18)
        self.assertGreaterEqual(manifest['command_count'], 18)
        self.assertRegex(manifest['fingerprint'], r'^[0-9a-f]{16}$')
        self.assertIn('cheap', manifest['tiers'])

    def test_status_is_cached(self):
        calls = []

        def fake_exe():
            calls.append(1)
            return None

        with mock.patch.object(server, '_solidworks_exe_path', side_effect=fake_exe):
            server.get_solidworks_status(refresh=True)
            server.get_solidworks_status(refresh=False)
        self.assertEqual(len(calls), 1)

    def test_status_refresh_bypasses_cache(self):
        calls = []

        def fake_exe():
            calls.append(1)
            return None

        with mock.patch.object(server, '_solidworks_exe_path', side_effect=fake_exe):
            server.get_solidworks_status(refresh=True)
            server.get_solidworks_status(refresh=True)
        self.assertEqual(len(calls), 2)


def make_job(root, name, checkpoint=None, meta=None):
    job_dir = Path(root) / name
    job_dir.mkdir(parents=True, exist_ok=True)
    if checkpoint is not None:
        (job_dir / 'checkpoint.json').write_text(json.dumps(checkpoint), encoding='utf-8')
    if meta is not None:
        (job_dir / 'session.json').write_text(json.dumps(meta), encoding='utf-8')
    return job_dir


class SessionBackendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_session_defaults_to_solidcraft_backend(self):
        make_job(self.root, 'legacy_00000001', checkpoint={'status': 'completed'})
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['backend'], 'solidcraft')

    def test_session_meta_backend_is_reported(self):
        make_job(self.root, 'job_00000002', checkpoint={'status': 'completed'},
                 meta={'backend': 'solidworks', 'engine': 'api'})
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['backend'], 'solidworks')

    def test_checkpoint_backend_is_fallback(self):
        make_job(self.root, 'job_00000003',
                 checkpoint={'status': 'completed', 'backend': 'solidworks'})
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['backend'], 'solidworks')

    def test_unknown_backend_falls_back_to_default(self):
        make_job(self.root, 'job_00000004', checkpoint={'status': 'completed'},
                 meta={'backend': 'freecad'})
        session = server._scan_sessions(limit=10, jobs_root=self.root, active_ids=frozenset())[0]
        self.assertEqual(session['backend'], server.DEFAULT_KERNEL)

    def test_created_session_persists_backend(self):
        session = server._create_session('  SW bracket  ', engine='api',
                                         jobs_root=self.root, backend='solidworks')
        self.assertEqual(session['backend'], 'solidworks')
        self.assertEqual(session['engine'], 'api')
        meta = json.loads((self.root / session['id'] / 'session.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['backend'], 'solidworks')

    def test_created_session_defaults_backend(self):
        session = server._create_session('Plain session', engine='codex', jobs_root=self.root)
        self.assertEqual(session['backend'], server.DEFAULT_KERNEL)


if __name__ == '__main__':
    unittest.main()

