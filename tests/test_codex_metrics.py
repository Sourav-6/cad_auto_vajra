"""Tests for live metric extraction from Codex ACP tool output."""

import json
import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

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


if __name__ == '__main__':
    unittest.main()
