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


if __name__ == '__main__':
    unittest.main()
