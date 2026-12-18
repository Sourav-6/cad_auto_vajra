"""CLI wiring for the SolidWorks smoke script (no SolidWorks required)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / 'scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
# Subfolders so flat imports like ``import smoke_solidworks`` still resolve after the
# scripts/ reorganization (modules now live under scripts/<folder>/).
for _sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    _sub_dir = SCRIPTS / _sub
    if _sub_dir.is_dir() and str(_sub_dir) not in sys.path:
        sys.path.insert(0, str(_sub_dir))

import smoke_solidworks as smoke  # noqa: E402
import solidworks_api as api  # noqa: E402


class SmokeCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = Path(self._tmp.name) / 'smoke'

    def tearDown(self):
        self._tmp.cleanup()

    def test_unavailable_returns_exit_2(self):
        with mock.patch.object(smoke, 'run',
                               side_effect=api.SolidWorksUnavailable('not installed')):
            code = smoke.main(['--output-dir', str(self.out)])
        self.assertEqual(code, 2)

    def test_assertion_failure_returns_exit_1(self):
        with mock.patch.object(smoke, 'run', side_effect=smoke.SmokeFailure('volume mismatch')):
            code = smoke.main(['--output-dir', str(self.out)])
        self.assertEqual(code, 1)

    def test_success_writes_report(self):
        result = {'ok': True, 'volume_mm3': 23166.9, 'outputs': {}, 'steps': []}
        with mock.patch.object(smoke, 'run', return_value=result):
            code = smoke.main(['--output-dir', str(self.out)])
        self.assertEqual(code, 0)
        report = json.loads((self.out / 'smoke_solidworks.json').read_text(encoding='utf-8'))
        self.assertAlmostEqual(report['volume_mm3'], 23166.9)

    def test_no_fillet_flag_is_forwarded(self):
        with mock.patch.object(smoke, 'run', return_value={'ok': True, 'volume_mm3': 1.0,
                                                           'outputs': {}, 'steps': []}) as run:
            code = smoke.main(['--output-dir', str(self.out), '--no-fillet'])
        self.assertEqual(code, 0)
        self.assertFalse(run.call_args.kwargs['fillet'])

    def test_case_is_forwarded_and_gets_its_own_report(self):
        result = {'ok': True, 'volume_mm3': 23484.96, 'outputs': {}, 'steps': []}
        with mock.patch.object(smoke, 'run', return_value=result) as run:
            code = smoke.main(['--output-dir', str(self.out), '--case', 'wave-a'])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs['case'], 'wave-a')
        report = self.out / 'smoke_solidworks_wave_a.json'
        self.assertTrue(report.exists())

    def test_wave_b_builds_the_polygon_slot_case(self):
        result = {'ok': True, 'volume_mm3': 38038.2, 'outputs': {}, 'steps': []}
        with mock.patch.object(smoke, 'run', return_value=result) as run:
            code = smoke.main(['--output-dir', str(self.out), '--case', 'wave-b'])
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs['case'], 'wave-b')
        report = self.out / 'smoke_solidworks_wave_b.json'
        self.assertTrue(report.exists())

    def test_probe_reports_and_does_not_build(self):
        info = {'solidworks_version': '2026', 'default_part_template': 'C:/t.prtdot'}
        with mock.patch.object(smoke, 'probe', return_value=info) as probe:
            with mock.patch.object(smoke, 'run') as run:
                code = smoke.main(['--output-dir', str(self.out), '--probe'])
        self.assertEqual(code, 0)
        probe.assert_called_once_with()
        run.assert_not_called()

    def test_probe_unavailable_returns_exit_2(self):
        with mock.patch.object(smoke, 'probe',
                               side_effect=api.SolidWorksUnavailable('no com')):
            code = smoke.main(['--output-dir', str(self.out), '--probe'])
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
