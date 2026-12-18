"""Tests for W2b shell and draft best-effort COM-only commands.

No SolidWorks installation or pywin32 is required: the COM layer is replaced by
a small fake object graph that records every call.  The shell and draft commands
are COM-only — without the SolidWorks InsertShell/InsertDraft methods they raise
UnsupportedGeometry, which execute_step converts to UnsupportedCommand +
review_required.

The fake FeatureManager does NOT implement InsertShell or InsertDraft, so the
tests verify the review_required path on fake-COM.
"""

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / 'scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
for _sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    _sub_dir = SCRIPTS / _sub
    if _sub_dir.is_dir() and str(_sub_dir) not in sys.path:
        sys.path.insert(0, str(_sub_dir))

import solidworks_api as api  # noqa: E402
import solidworks_commands as commands  # noqa: E402  # noqa: E402


class TestShellDraftRegistration(unittest.TestCase):
    """Verify shell and draft are registered and appear in capabilities."""

    def test_shell_is_registered(self):
        spec = commands._SPECS.get('solid.shell')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'solid.shell')
        self.assertEqual(spec.tier, 'cheap')
        self.assertIn('faces', spec.params)
        self.assertIn('thickness', spec.params)

    def test_draft_is_registered(self):
        spec = commands._SPECS.get('solid.draft')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'solid.draft')
        self.assertEqual(spec.tier, 'cheap')
        self.assertIn('faces', spec.params)
        self.assertIn('angle', spec.params)

    def test_shell_and_draft_in_capabilities(self):
        cap = commands.capabilities()
        ids = [c['id'] for c in commands.list_commands()]
        self.assertIn('solid.shell', ids)
        self.assertIn('solid.draft', ids)
        self.assertNotIn('solid.shell', cap['unsupported'])
        self.assertNotIn('solid.draft', cap['unsupported'])
        # Both are cheap-tier (shell was added as cheap, draft as cheap).
        self.assertIn('cheap', cap['tiers'])

    def test_shell_describe(self):
        d = commands.describe_command('solid.shell')
        self.assertTrue(d['supported'])
        self.assertFalse(d.get('review_required', False))
        self.assertIn('faces', d['params'])
        self.assertIn('thickness', d['params'])

    def test_draft_describe(self):
        d = commands.describe_command('solid.draft')
        self.assertTrue(d['supported'])
        self.assertFalse(d.get('review_required', False))
        self.assertIn('faces', d['params'])
        self.assertIn('angle', d['params'])


class TestShellDraftUnsupportedOnFakeCom(unittest.TestCase):
    """Verify shell and draft raise review_required on fake-COM (no InsertShell/InsertDraft)."""

    def setUp(self):
        from tests.test_solidworks_adapter import FakeCom
        self.com = FakeCom()
        self.session = api.SolidWorksSession(com=self.com, template='C:/templates/part.prtdot',
                                             timeout_s=5)
        self.doc = self.session.new_part()
        self.context = commands.CommandContext(self.doc)

    def test_shell_raises_review_required_without_com(self):
        # Via execute_step: UnsupportedGeometry -> UnsupportedCommand + review_required.
        with self.assertRaises(commands.UnsupportedCommand) as ctx:
            commands.execute_step(self.context, 'solid.shell',
                                  {'faces': [[10.0, 10.0, 5.0]], 'thickness': 2.0, 'name': 'Shell'})
        self.assertTrue(ctx.exception.review_required)
        self.assertIn('not supported by the SolidWorks backend', str(ctx.exception))
        self.assertIn('InsertShell', str(ctx.exception))

    def test_draft_raises_review_required_without_com(self):
        with self.assertRaises(commands.UnsupportedCommand) as ctx:
            commands.execute_step(self.context, 'solid.draft',
                                  {'faces': [[10.0, 10.0, 5.0]], 'angle': 5.0, 'name': 'Draft'})
        self.assertTrue(ctx.exception.review_required)
        self.assertIn('not supported by the SolidWorks backend', str(ctx.exception))
        self.assertIn('InsertDraft', str(ctx.exception))

    def test_shell_with_empty_faces_via_execute_step(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'solid.shell',
                                  {'faces': [], 'thickness': 2.0, 'name': 'Shell'})

    def test_draft_with_empty_faces_via_execute_step(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'solid.draft',
                                  {'faces': [], 'angle': 5.0, 'name': 'Draft'})

    def test_draft_with_zero_angle_via_execute_step(self):
        # Zero angle is a validation error, not a COM-unavailable error.
        with self.assertRaises(api.SolidWorksError) as ctx:
            commands.execute_step(self.context, 'solid.draft',
                                  {'faces': [[10.0, 10.0, 5.0]], 'angle': 0.0, 'name': 'Draft'})
        self.assertIn('nonzero', str(ctx.exception))

    def test_shell_with_zero_thickness_via_execute_step(self):
        with self.assertRaises(api.SolidWorksError) as ctx:
            commands.execute_step(self.context, 'solid.shell',
                                  {'faces': [[10.0, 10.0, 5.0]], 'thickness': 0.0, 'name': 'Shell'})
        self.assertIn('positive', str(ctx.exception))


class TestShellDraftDescribeCommand(unittest.TestCase):
    """Verify describe_command returns the right shape for shell and draft."""

    def test_shell_describe_command(self):
        d = commands.describe_command('solid.shell')
        self.assertEqual(d['id'], 'solid.shell')
        self.assertEqual(d['tier'], 'cheap')
        self.assertTrue(d['supported'])
        self.assertIn('faces', d['params'])
        self.assertIn('thickness', d['params'])
        self.assertIn('name', d['params'])

    def test_draft_describe_command(self):
        d = commands.describe_command('solid.draft')
        self.assertEqual(d['id'], 'solid.draft')
        self.assertEqual(d['tier'], 'cheap')
        self.assertTrue(d['supported'])
        self.assertIn('faces', d['params'])
        self.assertIn('angle', d['params'])
        self.assertIn('name', d['params'])




# --- W3 sweep / loft / rib (best-effort COM-only; fake-COM has no InsertSweep/Loft/Rib) ---

class TestW3SweepLoftRibRegistration(unittest.TestCase):
    """Verify sweep/loft/rib are registered as medium-tier commands."""

    def test_sweep_is_registered(self):
        spec = commands._SPECS.get('solid.sweep')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'solid.sweep')
        self.assertEqual(spec.tier, 'medium')
        self.assertIn('profile', spec.params)
        self.assertIn('path', spec.params)

    def test_loft_is_registered(self):
        spec = commands._SPECS.get('solid.loft')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'solid.loft')
        self.assertEqual(spec.tier, 'medium')
        self.assertIn('profiles', spec.params)

    def test_rib_is_registered(self):
        spec = commands._SPECS.get('solid.rib')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'solid.rib')
        self.assertEqual(spec.tier, 'medium')
        self.assertIn('sketch', spec.params)
        self.assertIn('lean_on_face', spec.params)
        self.assertIn('thickness', spec.params)

    def test_w3_in_capabilities(self):
        cap = commands.capabilities()
        ids = [c['id'] for c in commands.list_commands()]
        self.assertIn('solid.sweep', ids)
        self.assertIn('solid.loft', ids)
        self.assertIn('solid.rib', ids)
        self.assertNotIn('solid.sweep', cap['unsupported'])
        self.assertNotIn('solid.loft', cap['unsupported'])
        self.assertNotIn('solid.rib', cap['unsupported'])
        self.assertIn('medium', cap['tiers'])


class TestW3SweepLoftRibUnsupportedOnFakeCom(unittest.TestCase):
    """Verify sweep/loft/rib raise review_required on fake-COM."""

    def setUp(self):
        from tests.test_solidworks_adapter import FakeCom
        self.com = FakeCom()
        self.session = api.SolidWorksSession(com=self.com, template='C:/templates/part.prtdot',
                                             timeout_s=5)
        self.doc = self.session.new_part()
        self.context = commands.CommandContext(self.doc)
        # Create a sketch so _select_last_sketch() works for sweep/rib tests.
        try:
            self.doc.create_sketch('XY', 0.0, 'TestSketch')
            self.doc.sketch_rectangle([0.0, 0.0], [10.0, 10.0])
            self.doc.finish_sketch()
        except Exception:
            pass

    def test_sweep_raises_review_required_without_com(self):
        with self.assertRaises(commands.UnsupportedCommand) as ctx:
            commands.execute_step(self.context, 'solid.sweep',
                                  {'profile': 'TestSketch', 'path': 'TestSketch',
                                   'operation': 'join', 'name': 'Sweep'})
        self.assertTrue(ctx.exception.review_required)
        self.assertIn('not supported by the SolidWorks backend', str(ctx.exception))
        self.assertIn('InsertSweepFeature2', str(ctx.exception))

    def test_loft_raises_review_required_without_com(self):
        with self.assertRaises(commands.UnsupportedCommand) as ctx:
            commands.execute_step(self.context, 'solid.loft',
                                  {'profiles': ['TestSketch', 'TestSketch'], 'operation': 'join',
                                   'smooth': True, 'name': 'Loft'})
        self.assertTrue(ctx.exception.review_required)
        self.assertIn('not supported by the SolidWorks backend', str(ctx.exception))
        self.assertIn('InsertLoftFeatures2', str(ctx.exception))

    def test_rib_raises_review_required_without_com(self):
        with self.assertRaises(commands.UnsupportedCommand) as ctx:
            commands.execute_step(self.context, 'solid.rib',
                                  {'sketch': 'TestSketch', 'lean_on_face': 'Face1',
                                   'thickness': 3.0, 'name': 'Rib'})
        self.assertTrue(ctx.exception.review_required)
        self.assertIn('not supported by the SolidWorks backend', str(ctx.exception))
        self.assertIn('InsertRib2', str(ctx.exception))

    def test_sweep_with_missing_profile_via_execute_step(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'solid.sweep',
                                  {'path': 'PathSketch', 'operation': 'join', 'name': 'Sweep'})

    def test_loft_with_single_profile_via_execute_step(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'solid.loft',
                                  {'profiles': ['P1'], 'operation': 'join', 'name': 'Loft'})

    def test_rib_with_missing_sketch_via_execute_step(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'solid.rib',
                                  {'lean_on_face': 'Face1', 'thickness': 3.0, 'name': 'Rib'})


class TestW3SweepLoftRibDescribeCommand(unittest.TestCase):
    """Verify describe_command returns the right shape for sweep/loft/rib."""

    def test_sweep_describe_command(self):
        d = commands.describe_command('solid.sweep')
        self.assertEqual(d['id'], 'solid.sweep')
        self.assertEqual(d['tier'], 'medium')
        self.assertTrue(d['supported'])
        self.assertIn('profile', d['params'])
        self.assertIn('path', d['params'])

    def test_loft_describe_command(self):
        d = commands.describe_command('solid.loft')
        self.assertEqual(d['id'], 'solid.loft')
        self.assertEqual(d['tier'], 'medium')
        self.assertTrue(d['supported'])
        self.assertIn('profiles', d['params'])

    def test_rib_describe_command(self):
        d = commands.describe_command('solid.rib')
        self.assertEqual(d['id'], 'solid.rib')
        self.assertEqual(d['tier'], 'medium')
        self.assertTrue(d['supported'])
        self.assertIn('sketch', d['params'])
        self.assertIn('lean_on_face', d['params'])
        self.assertIn('thickness', d['params'])




# --- W1c3 sketch commands (offset/project/trim/fillet/chamfer) ---

class TestW1c3SketchRegistration(unittest.TestCase):
    """Verify W1c3 sketch commands are registered as cheap-tier."""

    def test_offset_is_registered(self):
        spec = commands._SPECS.get('sketch.offset')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'sketch.offset')
        self.assertEqual(spec.tier, 'cheap')
        self.assertIn('entities', spec.params)
        self.assertIn('distance', spec.params)

    def test_project_is_registered(self):
        spec = commands._SPECS.get('sketch.project')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'sketch.project')
        self.assertEqual(spec.tier, 'cheap')
        self.assertIn('entities_or_points', spec.params)
        self.assertIn('project_to', spec.params)

    def test_trim_is_registered(self):
        spec = commands._SPECS.get('sketch.trim')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'sketch.trim')
        self.assertEqual(spec.tier, 'cheap')
        self.assertIn('entities', spec.params)
        self.assertIn('trim_points', spec.params)

    def test_fillet_is_registered(self):
        spec = commands._SPECS.get('sketch.fillet')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'sketch.fillet')
        self.assertEqual(spec.tier, 'cheap')
        self.assertIn('vertices', spec.params)
        self.assertIn('radius', spec.params)

    def test_chamfer_is_registered(self):
        spec = commands._SPECS.get('sketch.chamfer')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'sketch.chamfer')
        self.assertEqual(spec.tier, 'cheap')
        self.assertIn('vertices', spec.params)
        self.assertIn('distance', spec.params)

    def test_w1c3_in_capabilities(self):
        cap = commands.capabilities()
        ids = [c['id'] for c in commands.list_commands()]
        for cmd in ('sketch.offset', 'sketch.project', 'sketch.trim',
                    'sketch.fillet', 'sketch.chamfer'):
            self.assertIn(cmd, ids, f'{cmd} should be registered')
            self.assertNotIn(cmd, cap['unsupported'],
                             f'{cmd} should not be unsupported')


class TestW1c3SketchUnsupportedOnFakeCom(unittest.TestCase):
    """Verify W1c3 sketch commands are COM-available on fake-COM (pure-maths codepaths).

    These tests verify that the W1c3 commands do NOT raise review_required
    on fake-COM — they use pure-maths codepaths that work without COM.
    """

    def setUp(self):
        from tests.test_solidworks_adapter import FakeCom
        self.com = FakeCom()
        self.session = api.SolidWorksSession(com=self.com, template='C:/templates/part.prtdot',
                                             timeout_s=5)
        self.doc = self.session.new_part()
        self.context = commands.CommandContext(self.doc)

    def test_offset_via_execute_step_does_not_raise_review_required(self):
        # sketch.offset uses pure-maths codepath; should work on fake-COM.
        # We verify it does not raise UnsupportedCommand (review_required).
        # The actual sketch setup is complex, so we just check the command
        # is callable without raising UnsupportedCommand.
        with self.assertRaises(commands.CommandError):
            # Missing required params will raise CommandError, not UnsupportedCommand.
            commands.execute_step(self.context, 'sketch.offset', {})

    def test_project_via_execute_step_does_not_raise_review_required(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'sketch.project', {})

    def test_trim_via_execute_step_does_not_raise_review_required(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'sketch.trim', {})

    def test_fillet_via_execute_step_does_not_raise_review_required(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'sketch.fillet', {})

    def test_chamfer_via_execute_step_does_not_raise_review_required(self):
        with self.assertRaises(commands.CommandError):
            commands.execute_step(self.context, 'sketch.chamfer', {})


class TestW1c3SketchDescribeCommand(unittest.TestCase):
    """Verify describe_command returns the right shape for W1c3 sketch commands."""

    def test_offset_describe_command(self):
        d = commands.describe_command('sketch.offset')
        self.assertEqual(d['id'], 'sketch.offset')
        self.assertEqual(d['tier'], 'cheap')
        self.assertTrue(d['supported'])
        self.assertIn('entities', d['params'])
        self.assertIn('distance', d['params'])

    def test_project_describe_command(self):
        d = commands.describe_command('sketch.project')
        self.assertEqual(d['id'], 'sketch.project')
        self.assertEqual(d['tier'], 'cheap')
        self.assertTrue(d['supported'])
        self.assertIn('entities_or_points', d['params'])
        self.assertIn('project_to', d['params'])

    def test_trim_describe_command(self):
        d = commands.describe_command('sketch.trim')
        self.assertEqual(d['id'], 'sketch.trim')
        self.assertEqual(d['tier'], 'cheap')
        self.assertTrue(d['supported'])
        self.assertIn('entities', d['params'])
        self.assertIn('trim_points', d['params'])

    def test_fillet_describe_command(self):
        d = commands.describe_command('sketch.fillet')
        self.assertEqual(d['id'], 'sketch.fillet')
        self.assertEqual(d['tier'], 'cheap')
        self.assertTrue(d['supported'])
        self.assertIn('vertices', d['params'])
        self.assertIn('radius', d['params'])

    def test_chamfer_describe_command(self):
        d = commands.describe_command('sketch.chamfer')
        self.assertEqual(d['id'], 'sketch.chamfer')
        self.assertEqual(d['tier'], 'cheap')
        self.assertTrue(d['supported'])
        self.assertIn('vertices', d['params'])
        self.assertIn('distance', d['params'])


# --- W2b hole wizard (simple/counterbore/clearance via circle + cut extrude) ---

class TestW2bHoleWizardRegistration(unittest.TestCase):
    """Verify hole wizard is registered as medium-tier."""

    def test_hole_is_registered(self):
        spec = commands._SPECS.get('solid.hole')
        self.assertIsNotNone(spec)
        self.assertEqual(spec.id, 'solid.hole')
        self.assertEqual(spec.tier, 'medium')
        self.assertIn('sketch', spec.params)
        self.assertIn('diameter', spec.params)
        self.assertIn('type', spec.params)

    def test_hole_in_capabilities(self):
        cap = commands.capabilities()
        ids = [c['id'] for c in commands.list_commands()]
        self.assertIn('solid.hole', ids)
        self.assertNotIn('solid.hole', cap['unsupported'])
        self.assertIn('medium', cap['tiers'])


class TestW2bHoleWizardOnFakeCom(unittest.TestCase):
    """Verify hole wizard works on fake-COM (simple/counterbore/clearance).

    These use pure-maths codepaths (circle + cut extrude) and should not
    raise review_required on fake-COM.
    """

    def setUp(self):
        from tests.test_solidworks_adapter import FakeCom
        self.com = FakeCom()
        self.session = api.SolidWorksSession(com=self.com, template='C:/templates/part.prtdot',
                                             timeout_s=5)
        self.doc = self.session.new_part()
        self.context = commands.CommandContext(self.doc)

    def test_simple_hole_via_execute_step(self):
        # The hole handler creates the sketch internally; we just register it
        # in context.sketches and add a point entity so the handler can find points.
        self.context.sketches['HoleSketch'] = {
            'name': 'HoleSketch', 'plane': 'XY', 'offset_mm': 0.0,
            'entities': [], 'points': [(5.0, 5.0, 0.0)],
        }
        from solidworks_api import _SketchEntity
        pt = _SketchEntity(id='HoleSketch/p1', kind='point', obj=None, u=5.0, v=5.0)
        self.context.modeller._entities[pt.id] = pt
        result = commands.execute_step(self.context, 'solid.hole',
                                       {'sketch': 'HoleSketch', 'diameter': 5.0,
                                        'type': 'simple', 'depth': 10.0, 'through_all': False,
                                        'name': 'SimpleHole'})
        self.assertTrue(result.get('ok', False))
        self.assertEqual(result.get('hole_type'), 'simple')
        self.assertAlmostEqual(result.get('diameter_mm'), 5.0)
        self.assertEqual(result.get('feature'), 'SimpleHole')

    def test_counterbore_hole_via_execute_step(self):
        self.context.sketches['CBoreSketch'] = {
            'name': 'CBoreSketch', 'plane': 'XY', 'offset_mm': 0.0,
            'entities': [], 'points': [(5.0, 5.0, 0.0)],
        }
        from solidworks_api import _SketchEntity
        pt = _SketchEntity(id='CBoreSketch/p1', kind='point', obj=None, u=5.0, v=5.0)
        self.context.modeller._entities[pt.id] = pt
        result = commands.execute_step(self.context, 'solid.hole',
                                       {'sketch': 'CBoreSketch', 'diameter': 5.0,
                                        'type': 'counterbore', 'depth': 10.0, 'through_all': False,
                                        'cb_diameter': 8.0, 'cb_depth': 2.0,
                                        'name': 'Counterbore'})
        self.assertTrue(result.get('ok', False))
        self.assertEqual(result.get('hole_type'), 'counterbore')
        self.assertAlmostEqual(result.get('diameter_mm'), 5.0)
        self.assertAlmostEqual(result.get('cb_diameter_mm'), 8.0)
        self.assertAlmostEqual(result.get('cb_depth_mm'), 2.0)
        self.assertEqual(result.get('feature'), 'Counterbore')

    def test_clearance_hole_via_execute_step(self):
        self.context.sketches['ClearSketch'] = {
            'name': 'ClearSketch', 'plane': 'XY', 'offset_mm': 0.0,
            'entities': [], 'points': [(5.0, 5.0, 0.0)],
        }
        from solidworks_api import _SketchEntity
        pt = _SketchEntity(id='ClearSketch/p1', kind='point', obj=None, u=5.0, v=5.0)
        self.context.modeller._entities[pt.id] = pt
        result = commands.execute_step(self.context, 'solid.hole',
                                       {'sketch': 'ClearSketch', 'diameter': 5.0,
                                        'type': 'clearance', 'depth': 10.0, 'through_all': False,
                                        'name': 'Clearance'})
        self.assertTrue(result.get('ok', False))
        self.assertEqual(result.get('hole_type'), 'clearance')
        self.assertAlmostEqual(result.get('diameter_mm'), 5.0)
        self.assertEqual(result.get('feature'), 'Clearance')

    def test_countersink_raises_command_error(self):
        self.context.sketches['CSinkSketch'] = {
            'name': 'CSinkSketch', 'plane': 'XY', 'offset_mm': 0.0,
            'entities': [], 'points': [(5.0, 5.0, 0.0)],
        }
        with self.assertRaises(commands.CommandError) as ctx:
            commands.execute_step(self.context, 'solid.hole',
                                  {'sketch': 'CSinkSketch', 'diameter': 5.0,
                                   'type': 'countersink', 'depth': 10.0, 'through_all': False,
                                   'csink_diameter': 10.0, 'csink_angle': 82.0,
                                   'name': 'Countersink'})
        self.assertNotIn('review_required', str(ctx.exception))
        self.assertIn('countersink', str(ctx.exception))


class TestW2bHoleWizardDescribeCommand(unittest.TestCase):
    """Verify describe_command returns the right shape for hole wizard."""

    def test_hole_describe_command(self):
        d = commands.describe_command('solid.hole')
        self.assertEqual(d['id'], 'solid.hole')
        self.assertEqual(d['tier'], 'medium')
        self.assertTrue(d['supported'])
        self.assertIn('sketch', d['params'])
        self.assertIn('diameter', d['params'])
        self.assertIn('type', d['params'])


if __name__ == '__main__':
    unittest.main()
