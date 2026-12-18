"""Tests for live metric extraction from Codex ACP tool output."""

import json
import sys
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
# Subfolders so flat imports like ``import codex_acp_bridge`` still resolve after the
# scripts/ reorganization (modules now live under scripts/<folder>/).
for _sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    _sub_dir = SCRIPTS_DIR / _sub
    if _sub_dir.is_dir() and str(_sub_dir) not in sys.path:
        sys.path.insert(0, str(_sub_dir))

import codex_acp_bridge  # noqa: E402


class MeasureMetricsTests(unittest.TestCase):
    def test_reads_raw_measure_json(self):
        text = json.dumps({
            'total': {'volume_mm3': 1234.5},
            'bodies': [{'closed': True}, {'closed': True}],
        })
        metrics = codex_acp_bridge._scan_measure_metrics(text)
        self.assertEqual(metrics['volume_mm3'], 1234.5)
        self.assertTrue(metrics['closed'])
        self.assertEqual(metrics['body_count'], 2)

    def test_prefers_total_over_per_body_volumes(self):
        text = json.dumps({
            'total': {'volume_mm3': 900.0},
            'bodies': [
                {'closed': True, 'volume_mm3': 500.0},
                {'closed': True, 'volume_mm3': 400.0},
            ],
        })
        metrics = codex_acp_bridge._scan_measure_metrics(text)
        self.assertEqual(metrics['volume_mm3'], 900.0)
        self.assertEqual(metrics['body_count'], 2)
        self.assertTrue(metrics['closed'])

    def test_reads_escaped_json_string(self):
        inner = json.dumps({'total': {'volume_mm3': 99.25}, 'bodies': [{'closed': False}]})
        text = json.dumps({'content': [{'text': inner}]})
        metrics = codex_acp_bridge._scan_measure_metrics(text)
        self.assertEqual(metrics['volume_mm3'], 99.25)
        self.assertFalse(metrics['closed'])

    def test_ignores_text_without_volume(self):
        self.assertIsNone(codex_acp_bridge._scan_measure_metrics('saved bracket.sc'))
        self.assertIsNone(codex_acp_bridge._scan_measure_metrics(''))

    def test_iter_text_values_walks_nested_payloads(self):
        payload = {
            'content': [
                {'content': {'text': 'first'}},
                {'text': 'second'},
            ],
            'rawOutput': 'third',
        }
        joined = '\n'.join(codex_acp_bridge._iter_text_values(payload))
        self.assertIn('first', joined)
        self.assertIn('second', joined)
        self.assertIn('third', joined)


class KernelDispatchTests(unittest.TestCase):
    def test_measure_dispatch_uses_the_kernel(self):
        with mock.patch.object(codex_acp_bridge, '_measure_solidworks_result',
                               return_value=(24000.0, True, 1, {'bodies': [{'closed': True}]})) as sw, \
                mock.patch.object(codex_acp_bridge, '_measure_solidcraft_result',
                                  return_value=(1000.0, True, 1, {})) as sc:
            measured = codex_acp_bridge._measure_backend_result('solidworks', ['adapter'], 'part.sldprt')
            self.assertEqual(measured[0], 24000.0)
            sw.assert_called_once_with(['adapter'], 'part.sldprt')
            sc.assert_not_called()

            codex_acp_bridge._measure_backend_result('solidcraft', ['cli'], 'part.sc')
            sc.assert_called_once_with(['cli'], 'part.sc')

    def test_missing_native_file_is_not_measured(self):
        self.assertEqual(codex_acp_bridge._measure_solidworks_result(['adapter'], ''), (None, False, 0, {}))
        self.assertEqual(codex_acp_bridge._measure_solidworks_result(['adapter'], None), (None, False, 0, {}))


if __name__ == '__main__':
    unittest.main()
