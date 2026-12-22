"""Fake-COM tests for SolidWorks SLDASM insertion, inspection and macro safety.

No SolidWorks installation or pywin32 is required: the COM object graph is
replaced with small doubles that record every call.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / 'scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
for sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    folder = SCRIPTS / sub
    if folder.is_dir() and str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import solidworks_api as api  # noqa: E402
import solidworks_commands as commands  # noqa: E402
import solidworks_mcp_server as server  # noqa: E402
from frontend.studio import kernels  # noqa: E402


class CallLog:
    def __init__(self):
        self.calls = []

    def add(self, name, *args):
        self.calls.append((name, args))

    def names(self):
        return [name for name, _ in self.calls]

    def args_for(self, name):
        return [args for call_name, args in self.calls if call_name == name]


class FakeBody:
    """A 10x10x10 mm local box whose Copy/ApplyTransform models SW bodies."""

    def __init__(self, name='Body1', offset_m=(0.0, 0.0, 0.0), volume_m3=1e-6,
                 transformable=True):
        self.Name = name
        self._offset = list(offset_m)
        self._volume_m3 = volume_m3
        if not transformable:
            self.ApplyTransform = None

    def GetMassProperties(self, accuracy=1):
        return (0.0, 0.0, 0.0, self._volume_m3)

    def GetBodyBox(self):
        x, y, z = self._offset
        return [x, y, z, x + 0.010, y + 0.010, z + 0.010]

    def GetFaces(self):
        return []

    def Copy(self):
        return FakeBody(self.Name, self._offset, self._volume_m3,
                        transformable=callable(self.ApplyTransform))

    def ApplyTransform(self, transform):
        data = transform.ArrayData
        self._offset = [self._offset[0] + data[9],
                        self._offset[1] + data[10],
                        self._offset[2] + data[11]]
        return True


class FakeComponent:
    def __init__(self, name, path, config='Default', transform_mm=(0.0, 0.0, 0.0),
                 local_body=None):
        self.Name2 = name
        self.GetPathName = path
        self.ReferencedConfiguration = config
        x, y, z = transform_mm
        self.Transform2 = type('Transform', (), {
            'ArrayData': [1, 0, 0, 0, 1, 0, 0, 0, 1,
                          x * api.MM, y * api.MM, z * api.MM, 1.0],
        })()
        self.GetSuppression2 = 0
        self._local_body = local_body

    def GetBodies3(self, body_type, *args):
        if body_type != api.SW_SOLID_BODY or self._local_body is None:
            return ([], [])
        return ([self._local_body.Copy()], [])


class FakeAssemblyDoc:
    def __init__(self, log, doc_type=api.SW_DOC_ASSEMBLY, *, add5=None, add4=None,
                 count_delta=1, component_body=None):
        self.log = log
        self.title = 'Assem1'
        self._doc_type = doc_type
        self.Extension = type('Extension', (), {
            'CreateMassProperty': lambda: type('Mass', (), {'Volume': 0.0})(),
            'GetUserPreferenceIntegerValue': lambda *a: 0,
        })()
        self.SketchManager = type('SketchManager', (), {'ActiveSketch': None})()
        self.FeatureManager = type('FeatureManager', (), {
            'GetFeatures': lambda *a: [],
        })()
        self.components = []
        self._add5 = add5
        self._add4 = add4
        self._count_delta = count_delta
        self._component_body = component_body

    def GetTitle(self):
        return self.title

    def GetType(self):
        return self._doc_type

    def ClearSelection2(self, flag):
        self.log.add('ClearSelection2', flag)

    def GetBodies2(self, body_type, visible):
        return []

    def GetComponentCount(self, top_level_only=True):
        return len(self.components)

    def GetComponents(self, top_level_only=True):
        return list(self.components)

    def AddComponent5(self, path, config_option, new_config, use_config, existing_config,
                      x, y, z):
        self.log.add('AddComponent5', path, config_option, new_config, use_config,
                     existing_config, x, y, z)
        if self._add5 is not None:
            result = self._add5(path, config_option, new_config, use_config,
                                existing_config, x, y, z)
        else:
            result = FakeComponent(f'Part{len(self.components) + 1}', path,
                                   existing_config, (x / api.MM, y / api.MM, z / api.MM),
                                   local_body=self._component_body)
        if result is not None and self._count_delta:
            self.components.append(result)
        return result

    def AddComponent4(self, path, config, x, y, z):
        self.log.add('AddComponent4', path, config, x, y, z)
        if self._add4 is not None:
            result = self._add4(path, config, x, y, z)
        else:
            result = FakeComponent(f'Part{len(self.components) + 1}', path, config,
                                   (x / api.MM, y / api.MM, z / api.MM),
                                   local_body=self._component_body)
        if result is not None and self._count_delta:
            self.components.append(result)
        return result


class FakeApp:
    def __init__(self, log, doc, macro_result=True):
        self.log = log
        self.Visible = True
        self.RevisionNumber = '34.4.1'
        self.doc = doc
        self.macro_result = macro_result

    def GetUserPreferenceStringValue(self, index):
        return str((Path(tempfile.gettempdir()) / 'asm.asmdot'))

    def NewDocument(self, template, paper, width, height):
        self.log.add('NewDocument', template)
        return self.doc

    def GetUserPreferenceIntegerValue(self, index):
        return 0

    def RunMacro2(self, path, module, procedure, options, error):
        self.log.add('RunMacro2', path, module, procedure, options, error)
        if isinstance(self.macro_result, Exception):
            raise self.macro_result
        if isinstance(self.macro_result, tuple):
            return self.macro_result
        return self.macro_result

    def CloseDoc(self, title):
        self.log.add('CloseDoc', title)


class FakeCom:
    def __init__(self, log, doc, macro_result=True):
        self.log = log
        self.app = FakeApp(log, doc, macro_result)

    def Dispatch(self, name):
        self.log.add('Dispatch', name)
        return self.app


class AssemblyAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.part = self.root / 'component.sldprt'
        self.part.write_bytes(b'fake-part')
        self.log = CallLog()
        self.doc_backing = FakeAssemblyDoc(self.log)
        self.com = FakeCom(self.log, self.doc_backing)
        self.session = api.SolidWorksSession(com=self.com, timeout_s=5)
        self.doc = self.session.new_assembly(template=str(self.root / 'asm.asmdot'))

    def tearDown(self):
        try:
            self.session.exit()
        finally:
            self.tmp.cleanup()

    def test_add_component_uses_addcomponent5_and_verifies_insertion(self):
        result = self.doc.add_component(str(self.part), 'Default', 10.0, 20.0, 30.0)
        self.assertEqual(result['name'], 'Part1')
        self.assertEqual(result['path'], str(self.part.resolve()))
        self.assertEqual(result['config'], 'Default')
        self.assertEqual(result['component_count'], 1)
        args = self.log.args_for('AddComponent5')
        self.assertEqual(len(args), 1)
        self.assertEqual(args[0][0], str(self.part.resolve()))
        self.assertEqual(args[0][1], 0)
        self.assertEqual(args[0][3], False)
        self.assertEqual(args[0][4], 'Default')
        self.assertAlmostEqual(args[0][5], 0.010)
        self.assertAlmostEqual(args[0][6], 0.020)
        self.assertAlmostEqual(args[0][7], 0.030)

    def test_add_component_falls_back_to_addcomponent4(self):
        self.doc_backing._add5 = lambda *a: None
        result = self.doc.add_component(str(self.part), 'Alt', 5.0, 0.0, 0.0)
        self.assertEqual(result['name'], 'Part1')
        self.assertEqual(result['config'], 'Alt')
        args = self.log.args_for('AddComponent4')
        self.assertEqual(len(args), 1)
        self.assertAlmostEqual(args[0][2], 0.005)

    def test_add_component_rejects_missing_file_and_wrong_extension(self):
        with self.assertRaisesRegex(api.SolidWorksError, 'does not exist'):
            self.doc.add_component(str(self.root / 'missing.sldprt'))
        bad = self.root / 'notes.txt'
        bad.write_text('not a part')
        with self.assertRaisesRegex(api.SolidWorksError, 'not a SolidWorks part'):
            self.doc.add_component(str(bad))

    def test_add_component_fails_when_both_com_calls_return_none(self):
        self.doc_backing._add5 = lambda *a: None
        self.doc_backing._add4 = lambda *a: None
        with self.assertRaisesRegex(api.SolidWorksError, 'could not add component'):
            self.doc.add_component(str(self.part))

    def test_add_component_fails_when_component_count_does_not_increase(self):
        self.doc_backing._count_delta = 0
        with self.assertRaisesRegex(api.SolidWorksError, 'component count stayed at 0'):
            self.doc.add_component(str(self.part))

    def test_add_component_requires_assembly_document(self):
        part_backing = FakeAssemblyDoc(self.log, doc_type=api.SW_DOC_PART)
        self.session._doc = api.SolidWorksDocument(self.session, part_backing)
        with self.assertRaisesRegex(api.SolidWorksError, 'require an open .sldasm'):
            self.session._doc.add_component(str(self.part))

    def test_inspect_lists_assembly_components_and_transforms(self):
        self.doc.add_component(str(self.part), 'Default', 12.0, 0.0, 6.0)
        inspected = self.doc.inspect(measure=False)
        self.assertEqual(len(inspected['components']), 1)
        entry = inspected['components'][0]
        self.assertEqual(entry['name'], 'Part1')
        self.assertEqual(entry['path'], str(self.part.resolve()))
        self.assertEqual(entry['config'], 'Default')
        self.assertEqual(entry['transform_mm'], [12.0, 0.0, 6.0])

    def test_measure_counts_component_bodies_in_assembly_coordinates(self):
        self.doc_backing._component_body = FakeBody()
        self.doc.add_component(str(self.part), 'Default', 0.0, 0.0, 0.0)
        self.doc.add_component(str(self.part), 'Default', 10.0, 0.0, 0.0)
        measured = self.doc.measure(summary=True)
        self.assertEqual(measured['total']['body_count'], 2)
        self.assertTrue(measured['closed'])
        self.assertAlmostEqual(measured['total']['volume_mm3'], 2000.0)
        boxes = [b['bbox'] for b in measured['bodies']]
        self.assertEqual(boxes[0]['min'], [0.0, 0.0, 0.0])
        self.assertEqual(boxes[1]['min'], [10.0, 0.0, 0.0])
        self.assertEqual(boxes[1]['max'], [20.0, 10.0, 10.0])

    def test_measure_fails_explicitly_when_component_transform_cannot_be_applied(self):
        self.doc_backing._component_body = FakeBody(transformable=False)
        self.doc.add_component(str(self.part))
        with self.assertRaisesRegex(api.SolidWorksError, 'assembly coordinates'):
            self.doc.measure(summary=True)


class MacroPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.macro = self.root / 'trusted.swp'
        self.macro.write_bytes(b'fake-macro')
        self.env = {api.MACRO_OPT_IN_ENV: '1', api.MACRO_ROOTS_ENV: str(self.root)}

    def tearDown(self):
        self.tmp.cleanup()

    def test_opt_in_required(self):
        with self.assertRaisesRegex(api.SolidWorksError, 'disabled'):
            api.validate_macro_path(self.macro, environment={})

    def test_path_must_be_in_allowlist_and_have_macro_extension(self):
        with self.assertRaisesRegex(api.SolidWorksError, 'outside the allowed'):
            api.validate_macro_path(self.macro,
                                    environment={api.MACRO_OPT_IN_ENV: '1',
                                                 api.MACRO_ROOTS_ENV: str(self.root / 'other')})
        txt = self.root / 'macro.txt'
        txt.write_text('x')
        with self.assertRaisesRegex(api.SolidWorksError, 'extension'):
            api.validate_macro_path(txt, environment=self.env)

    def test_run_macro_via_mcp_is_guarded_and_reports_failure(self):
        log = CallLog()
        backing = FakeAssemblyDoc(log)
        com = FakeCom(log, backing, macro_result=False)
        srv = server.SolidWorksServer(session=api.SolidWorksSession(com=com, timeout_s=5))
        old_env = dict(os.environ)
        try:
            srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                        'params': {'name': 'new_design', 'arguments': {}}})
            os.environ.pop(api.MACRO_OPT_IN_ENV, None)
            denied = srv.call_tool('run_macro', {'path': str(self.macro)})
            self.assertTrue(denied.get('isError'))
            self.assertIn('disabled', denied['content'][0]['text'])
            self.assertEqual(log.names().count('RunMacro2'), 0)

            os.environ.update(self.env)
            failed = srv.call_tool('run_macro', {'path': str(self.macro), 'module': 'Module1'})
            self.assertTrue(failed.get('isError'))
            self.assertEqual(log.names().count('RunMacro2'), 1)

            com.app.macro_result = True
            ok = srv.call_tool('run_macro', {'path': str(self.macro), 'module': 'Module1',
                                             'procedure': 'main'})
            self.assertFalse(ok.get('isError'), ok)
            payload = json.loads(ok['content'][0]['text'])
            self.assertTrue(payload['ok'])
            args = log.args_for('RunMacro2')[-1]
            self.assertEqual(args[0], str(self.macro))
            self.assertEqual(args[1], 'Module1')
            self.assertEqual(args[2], 'main')
            self.assertEqual(args[3], 0)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            try:
                srv.call_tool('close_design', {})
            except Exception:
                pass
            srv._session.exit()

    def test_run_macro_accepts_late_bound_four_arg_tuple_return(self):
        log = CallLog()
        com = FakeCom(log, FakeAssemblyDoc(log))
        com.app.RunMacro2 = lambda path, module, procedure, options: (
            log.add('RunMacro2', path, module, procedure, options), (True, 0))[1]
        session = api.SolidWorksSession(com=com, timeout_s=5)
        old_env = dict(os.environ)
        try:
            os.environ.update(self.env)
            result = session.run_macro(self.macro, module='Module1', procedure='main')
            self.assertTrue(result['ok'])
            self.assertEqual(len(log.args_for('RunMacro2')), 1)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            session.exit()

    def test_run_macro_without_open_document_does_not_create_one(self):
        log = CallLog()
        com = FakeCom(log, FakeAssemblyDoc(log), macro_result=True)
        srv = server.SolidWorksServer(session=api.SolidWorksSession(com=com, timeout_s=5))
        old_env = dict(os.environ)
        try:
            os.environ.update(self.env)
            ok = srv.call_tool('run_macro', {'path': str(self.macro)})
            self.assertFalse(ok.get('isError'), ok)
            self.assertEqual(len(log.args_for('RunMacro2')), 1)
            self.assertIsNone(srv.document)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            srv._session.exit()

    def test_macro_run_command_rejects_disabled_execution(self):
        context = commands.CommandContext(object())
        old_env = dict(os.environ)
        try:
            os.environ.pop(api.MACRO_OPT_IN_ENV, None)
            with self.assertRaisesRegex(api.SolidWorksError, 'disabled'):
                commands.execute_step(context, 'macro.run', {'path': str(self.macro)})
        finally:
            os.environ.clear()
            os.environ.update(old_env)


class ReplayAndArtifactTests(unittest.TestCase):
    def test_export_replay_writes_deterministic_command_log(self):
        log = CallLog()
        backing = FakeAssemblyDoc(log)
        srv = server.SolidWorksServer(
            session=api.SolidWorksSession(com=FakeCom(log, backing), timeout_s=5))
        try:
            with tempfile.TemporaryDirectory() as td:
                part = Path(td) / 'part.sldprt'
                part.write_bytes(b'fake-part')
                srv.call_tool('new_design', {'type': 'assembly'})
                res = srv.call_tool('execute', {'command': 'assembly.add_component',
                                                'params': {'path': str(part), 'x': '10 mm'}})
                self.assertFalse(res.get('isError'), res)
                target = Path(td) / 'replay.json'
                first = srv.call_tool('export_replay', {'path': str(target)})
                self.assertFalse(first.get('isError'), first)
                payload = json.loads(target.read_text(encoding='utf-8'))
                self.assertEqual(payload['document_type'], 'assembly')
                self.assertEqual(payload['command_count'], 1)
                self.assertEqual(payload['commands'][0]['command'], 'assembly.add_component')
                self.assertEqual(payload['commands'][0]['params']['x'], '10 mm')
                before = target.read_text(encoding='utf-8')
                srv.call_tool('export_replay', {'path': str(target)})
                self.assertEqual(target.read_text(encoding='utf-8'), before)
        finally:
            srv.call_tool('close_design', {})
            srv._session.exit()

    def test_native_model_path_supports_sldasm(self):
        self.assertEqual(kernels.native_model_path('/tmp', 'asm', 'solidworks',
                                                   document_type='assembly'),
                         Path('/tmp/asm.sldasm'))
        self.assertEqual(kernels.native_model_path('/tmp', 'part', 'solidworks'),
                         Path('/tmp/part.sldprt'))
        self.assertEqual(kernels.native_model_path('/tmp', 'part', 'solidcraft',
                                                   document_type='assembly'),
                         Path('/tmp/part.sc'))


if __name__ == '__main__':
    unittest.main()
