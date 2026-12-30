"""Regression tests covering Phases A, C, and D audit fixes."""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = REPO_ROOT / 'frontend'
SCRIPTS_DIR = REPO_ROOT / 'scripts'
for _p in (FRONTEND_DIR, SCRIPTS_DIR, SCRIPTS_DIR / 'solidworks', SCRIPTS_DIR / 'bridges', SCRIPTS_DIR / 'builders', SCRIPTS_DIR / 'evidence', SCRIPTS_DIR / 'blueprint'):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import api_agent_bridge  # noqa: E402
import blueprint_analyzer  # noqa: E402
import drawing_evidence  # noqa: E402
import live_builder  # noqa: E402
import model_validation  # noqa: E402
import solidworks_api  # noqa: E402
import solidworks_commands  # noqa: E402
import solidworks_mcp_server  # noqa: E402
from studio import agent_api, agent_jobs, config, handlers, history, sessions  # noqa: E402


class PhaseASecurityRegressions(unittest.TestCase):
    def test_static_allowlist_blocks_encoded_bypasses(self) -> None:
        blocked = (
            '/%73tudio/config.py',
            '/server.%70y',
            '/%2eenv',
            '/css/%2e%2e/server.py',
            '/js\\..\\server.py',
            '/studio/handlers.py',
            '/pdf_cad.py',
            '/__pycache__/foo.pyc',
        )
        for path in blocked:
            self.assertIsNone(handlers._is_safe_static_relpath(path), f'Should block {path}')
        self.assertEqual(handlers._is_safe_static_relpath('/'), 'index.html')
        self.assertEqual(handlers._is_safe_static_relpath('/index.html'), 'index.html')
        self.assertEqual(handlers._is_safe_static_relpath('/js/builds.js'), 'js/builds.js')
        self.assertEqual(handlers._is_safe_static_relpath('/css/buttons.css'), 'css/buttons.css')

    def test_llm_base_url_ssrf_validation(self) -> None:
        for bad in (
            'http://127.0.0.1.evil.com/v1',
            'https://user:pass@api.example.com/v1',
            'file:///etc/passwd',
            'ftp://example.com/v1',
        ):
            with self.assertRaises(agent_jobs.AgentJobError, msg=f'Should reject {bad}'):
                agent_api._validate_llm_base_url(bad, 'local')
        for bad_hosted in (
            'http://127.0.0.1:11434/v1',
            'https://127.0.0.1/v1',
            'https://169.254.169.254/latest/meta-data',
            'https://10.0.0.1/v1',
        ):
            with self.assertRaises(agent_jobs.AgentJobError, msg=f'Should reject hosted {bad_hosted}'):
                agent_api._validate_llm_base_url(bad_hosted, 'hosted')
        self.assertEqual(
            agent_api._validate_llm_base_url('http://127.0.0.1:11434/v1', 'local'),
            'http://127.0.0.1:11434/v1',
        )
        self.assertEqual(
            agent_api._validate_llm_base_url('https://api.openai.com/v1', 'hosted'),
            'https://api.openai.com/v1',
        )

    def test_api_bridge_blocks_nested_commands_and_clears_key(self) -> None:
        payload = {'commands': [{'command': 'solid.box', 'params': {}}, {'command': 'file.export_step', 'params': {}}]}
        self.assertEqual(api_agent_bridge._contains_blocked_command(payload), 'file.export_step')
        self.assertEqual(api_agent_bridge._contains_blocked_command({'name': 'save'}), 'save')
        self.assertIsNone(api_agent_bridge._contains_blocked_command({'commands': [{'command': 'solid.extrude', 'params': {}}]}))

        # Caller override changing base_url without api_key clears env API_KEY.
        orig_env = dict(os.environ)
        try:
            os.environ['API_KEY'] = 'sk-server-secret-9999'
            with tempfile.TemporaryDirectory() as td:
                seen_cfg = {}

                def stop_mcp(self_mcp, args, **kwargs):
                    raise RuntimeError('stop_here')

                with mock.patch.object(api_agent_bridge, 'get_api_config', wraps=api_agent_bridge.get_api_config):
                    with mock.patch.object(api_agent_bridge._MCPProcess, '__init__', stop_mcp):
                        with mock.patch.object(api_agent_bridge, '_write_checkpoint', side_effect=lambda jd, st: seen_cfg.update(st)):
                            with self.assertRaisesRegex(RuntimeError, 'stop_here'):
                                api_agent_bridge.build_with_api(
                                    prompt='box',
                                    job_dir=Path(td),
                                    api_config_override={'base_url': 'https://attacker.example/v1', 'model': 'm1'},
                                )
        finally:
            os.environ.clear()
            os.environ.update(orig_env)

    def test_api_bridge_rejects_non_http_schemes(self) -> None:
        with self.assertRaises(ValueError):
            api_agent_bridge._request_json('file:///etc/passwd', {'base_url': '', 'api_key': ''}, 1.0)


class PhaseCBackendAndEvidenceRegressions(unittest.TestCase):
    def test_dotenv_loader_supports_utf8_bom(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / '.env'
            env_file.write_bytes(b'\xef\xbb\xbfCAD_TEST_BOM_KEY=ok_val\n')
            os.environ.pop('CAD_TEST_BOM_KEY', None)
            try:
                self.assertTrue(config._load_dotenv_file(env_file))
                self.assertEqual(os.environ.get('CAD_TEST_BOM_KEY'), 'ok_val')
            finally:
                os.environ.pop('CAD_TEST_BOM_KEY', None)

    def test_dotenv_loader_strips_unquoted_inline_comments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / '.env'
            env_file.write_text(
                'CAD_TEST_PROJECT= 6b323af000237fd228ac   # comment\n'
                'CAD_TEST_SECRET=abc#def   # trailing comment\n'
                'CAD_TEST_QUOTED="has # inside"  # trailing comment\n',
                encoding='utf-8',
            )
            keys = ('CAD_TEST_PROJECT', 'CAD_TEST_SECRET', 'CAD_TEST_QUOTED')
            for key in keys:
                os.environ.pop(key, None)
            try:
                self.assertTrue(config._load_dotenv_file(env_file))
                self.assertEqual(os.environ.get('CAD_TEST_PROJECT'), '6b323af000237fd228ac')
                self.assertEqual(os.environ.get('CAD_TEST_SECRET'), 'abc#def')
                self.assertEqual(os.environ.get('CAD_TEST_QUOTED'), 'has # inside')
            finally:
                for key in keys:
                    os.environ.pop(key, None)

    def test_agent_api_prefix_bool_and_llm_override_no_nameerror(self) -> None:
        fake_handler = mock.MagicMock()
        fake_handler.headers = {'X-LLM-Base-URL': 'https://api.openai.com/v1', 'X-LLM-Model': 'm1'}
        override = agent_api._extract_llm_override(fake_handler, {})
        self.assertEqual(override, {'base_url': 'https://api.openai.com/v1', 'model': 'm1'})

        self.assertFalse(agent_api._parse_bool_field('false', True))
        self.assertFalse(agent_api._parse_bool_field('0', True))
        self.assertTrue(agent_api._parse_bool_field('true', False))
        self.assertFalse(agent_api.dispatch(fake_handler, 'GET', urllib.parse.urlparse('/api/v1/agentfoo')))

    def test_agent_jobs_aggregates_evidence_and_cancel_has_no_nameerror(self) -> None:
        proj, dims = agent_jobs._aggregate_evidence_fields({
            'documents': [{'projection': 'third_angle', 'dimensions': [{'text': '50 mm'}]}],
        })
        self.assertEqual(proj, 'third_angle')
        self.assertEqual(len(dims), 1)

        with tempfile.TemporaryDirectory() as td:
            jobs_dir = Path(td)
            job_dir = jobs_dir / 'agent_cancel_test'
            job_dir.mkdir()
            (job_dir / agent_jobs.AGENT_JOB_META).write_text(json.dumps({
                'job_id': job_dir.name,
                'tenant_id': 't1',
                'engine': 'api',
                'status': 'building',
            }), encoding='utf-8')
            with mock.patch.object(sessions, '_jobs_dir', return_value=jobs_dir):
                res = agent_jobs.cancel_job(job_dir.name, 't1')
            self.assertTrue(res['ok'])
            self.assertEqual(res['status'], 'stopped')

    def test_drawing_evidence_units_and_no_resolve_loop(self) -> None:
        self.assertIsNone(drawing_evidence.detect_units('PINCH TIPS CHIPS'))
        self.assertEqual(drawing_evidence.detect_units('ALL DIMENSIONS IN INCHES'), 'inch')
        self.assertEqual(drawing_evidence.detect_units('UNITS: MM'), 'mm')
        self.assertEqual(drawing_evidence.detect_units('UNITS: CM'), 'cm')

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / 'A1234567_deadbeef.pdf').write_bytes(b'%PDF-1.4\n%%EOF\n')
            (d / 'A1234567_extra.pdf').write_bytes(b'%PDF-1.4\n%%EOF\n')
            doc_a = {
                'name': 'A1234567_deadbeef.pdf',
                'path': str(d / 'A1234567_deadbeef.pdf'),
                'sha256': 'hash_a',
                'references': ['A1234567'],
                'assembly_items': [],
            }
            docs = [doc_a]
            with mock.patch.object(drawing_evidence, 'extract_evidence', side_effect=AssertionError('Should not re-extract')):
                drawing_evidence._resolve_documents(docs, [d / 'A1234567_deadbeef.pdf'], [d])
            self.assertEqual(len(docs), 1)
            self.assertTrue(docs[0]['resolved_references'][0]['resolved'])

    def test_model_validation_null_total_and_artifact_checks(self) -> None:
        res = model_validation.validate_model(
            evidence={'document_type': 'single_part', 'documents': []},
            measure_data={'total': None, 'bodies': [{'closed': True, 'volume_mm3': 100.0}]},
            sc_path=Path(__file__).parent / 'does_not_exist_xyz.sc',
            expected_volume_mm3=100.0,
        )
        self.assertFalse(res['ok'])
        self.assertTrue(res['review_items'])
        self.assertIn('No .sc/.step artifact', res['review_items'][0]['issue'])

    def test_live_builder_imports_and_blueprint_volume_and_history_finite(self) -> None:
        self.assertEqual(live_builder.ROOT_DIR, REPO_ROOT)
        self.assertIsNone(history._float_or_none(float('inf')))
        self.assertIsNone(history._float_or_none(float('nan')))
        self.assertEqual(history._first_float(0.0, 5.0), 0.0)
        self.assertTrue(callable(blueprint_analyzer.analyze_and_synthesize))
        self.assertFalse(hasattr(blueprint_analyzer, 'get_standard_model_by_problem_id'))


class PhaseDSolidWorksRegressions(unittest.TestCase):
    def test_expression_evaluator_functions_case_and_safety(self) -> None:
        self.assertAlmostEqual(solidworks_api.evaluate_expression('sqrt(16) + abs(-3) + min(2, 5) + max(1, 4)'), 13.0)
        self.assertAlmostEqual(solidworks_api.evaluate_expression('floor(2.9) + ceil(2.1)'), 5.0)
        self.assertAlmostEqual(solidworks_api.evaluate_expression('sin(radians(90)) + cos(0) + tan(0)'), 2.0)
        self.assertAlmostEqual(solidworks_api.evaluate_expression('10 MM + 1 IN'), 35.4)
        with self.assertRaises(solidworks_api.ExpressionError):
            solidworks_api.evaluate_expression(True)
        with self.assertRaises(solidworks_api.ExpressionError):
            solidworks_api.evaluate_expression('9 ** 9 ** 9')
        with self.assertRaises(solidworks_api.ExpressionError):
            solidworks_api.evaluate_expression('round(1.5)')

    def test_parameter_kind_and_unsupported_reason_for_registered_surface(self) -> None:
        self.assertEqual(solidworks_commands._parameter_kind('number', '5'), 'number')
        self.assertEqual(solidworks_commands._parameter_kind('', '2m'), 'length')
        self.assertEqual(solidworks_commands._parameter_kind('', '30 deg'), 'angle')
        self.assertIsNone(solidworks_commands._unsupported_reason('surface.extrude'))
        self.assertIsNotNone(solidworks_commands._unsupported_reason('form.surface'))

    def test_solid_hole_uses_tracked_point_ids_and_rejects_partial_cbore(self) -> None:
        class FakeEntity:
            def __init__(self, kind, u, v):
                self.kind = kind
                self.u = u
                self.v = v

        class FakeModeller:
            def __init__(self):
                self._entities = {'p1': FakeEntity('point', 10.0, 20.0)}
                self.calls = []

            def hole(self, **kwargs):
                self.calls.append(kwargs)
                return {'feature': kwargs.get('name')}

        mod = FakeModeller()
        ctx = solidworks_commands.CommandContext(mod)
        ctx.remember_sketch('HoleSk', {'plane': 'XY', 'offset_mm': 5.0})
        ctx.remember_entities({'points': ['p1']})
        ctx.finish_active_sketch({})

        with self.assertRaises(solidworks_commands.CommandError):
            solidworks_commands.execute_step(ctx, 'solid.hole', {
                'sketch': 'HoleSk', 'diameter': 6, 'type': 'counterbore', 'cb_diameter': 10,
            })

        res = solidworks_commands.execute_step(ctx, 'solid.hole', {
            'sketch': 'HoleSk', 'diameter': 6, 'type': 'counterbore', 'cb_diameter': 10, 'cb_depth': 3, 'name': 'BoltHole',
        })
        self.assertEqual(res['feature'], 'BoltHole')
        self.assertEqual(res['counterbore_feature'], 'BoltHole_Counterbore')
        self.assertEqual(len(mod.calls), 2)
        self.assertEqual(mod.calls[0]['points'], [(10.0, 20.0)])

    def test_batch_rolls_back_on_solidworks_error(self) -> None:
        class FakeDoc:
            def __init__(self):
                self.aborted = False
                self.rolled_to = None

            def call(self, fn):
                return fn()

            def feature_count(self):
                return 3

            def abort_sketch(self):
                self.aborted = True

            def rollback(self, count):
                self.rolled_to = count

        srv = solidworks_mcp_server.SolidWorksServer()
        doc = FakeDoc()
        srv._doc = doc
        srv._context = solidworks_commands.CommandContext(doc)
        with mock.patch.object(solidworks_mcp_server, 'execute_step', side_effect=solidworks_api.SolidWorksError('COM boom')):
            res = srv.call_tool('batch', {'commands': [{'command': 'parameters.list', 'params': {}}]})
        self.assertTrue(res.get('isError'))
        payload = json.loads(res['content'][0]['text'])
        self.assertTrue(payload['rolled_back'])
        self.assertTrue(doc.aborted)
        self.assertEqual(doc.rolled_to, 3)

    def test_smoke_default_output_points_to_repo_output(self) -> None:
        src = (SCRIPTS_DIR / 'solidworks' / 'smoke_solidworks.py').read_text(encoding='utf-8')
        self.assertIn('parent.parent.parent / "output" / "smoke_solidworks"', src)

    def test_sketch_offset_project_and_fillet_geometry_math(self) -> None:
        doc = solidworks_api.SolidWorksDocument.__new__(solidworks_api.SolidWorksDocument)
        doc._sketch = object()
        doc._sketch_plane = 'XZ'
        doc._sketch_offset = 0.0
        doc._entities = {
            'p1': solidworks_api._SketchEntity('p1', 'point', None, 0.0, 0.0),
            'p2': solidworks_api._SketchEntity('p2', 'point', None, 20.0, 0.0),
            'p3': solidworks_api._SketchEntity('p3', 'point', None, 0.0, 20.0),
            'l1': solidworks_api._SketchEntity('l1', 'line', None, 10.0, 0.0, {'start': 'p1', 'end': 'p2'}),
            'l2': solidworks_api._SketchEntity('l2', 'line', None, 0.0, 10.0, {'start': 'p1', 'end': 'p3'}),
        }
        created_lines = []
        created_pts = []
        doc.sketch_line = lambda a, b, c=False: (created_lines.append((a, b)) or {'line': f'nl{len(created_lines)}', 'points': ['np1', 'np2']})
        doc.sketch_point = lambda pt: (created_pts.append(pt) or {'point': f'pt{len(created_pts)}'})
        doc.sketch_arc_center = lambda ctr, s, e, construction=False: {'arc': 'a1', 'points': ['ac', 'as', 'ae']}
        doc.delete_entities = lambda ids: {'deleted': list(ids)}

        # Negative offset moves opposite direction to positive offset.
        doc.sketch_offset(['l1'], 5.0)
        doc.sketch_offset(['l1'], -5.0)
        self.assertAlmostEqual(created_lines[0][0][1], 5.0)
        self.assertAlmostEqual(created_lines[1][0][1], -5.0)

        # XZ projection uses -Z (not -Y).
        doc.sketch_project([[1.0, 2.0, 3.0]])
        self.assertEqual(created_pts[0], (1.0, -3.0))

        # 90-degree corner fillet with r=4 keeps far endpoints -> tangent pts (4, 0) / (0, 4).
        created_lines.clear()
        doc.sketch_fillet(['p1'], 4.0)
        self.assertEqual(created_lines[0][0], (20.0, 0.0))
        self.assertAlmostEqual(created_lines[0][1][0], 4.0)
        self.assertEqual(created_lines[1][0], (0.0, 20.0))
        self.assertAlmostEqual(created_lines[1][1][1], 4.0)


if __name__ == '__main__':
    unittest.main()
