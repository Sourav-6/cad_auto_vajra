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
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
for sub in ("solidworks", "bridges", "builders", "evidence", "blueprint"):
    folder = SCRIPTS / sub
    if folder.is_dir() and str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import solidworks_api as api
import solidworks_commands as commands
import solidworks_mcp_server as server
from frontend.studio import kernels


class CallLog:
    def __init__(self):
        self.calls = []

    def add(self, name, *args):
        self.calls.append((name, args))

    def names(self):
        return [name for name, _ in self.calls]

    def args_for(self, name):
        return [args for cname, args in self.calls if cname == name]


class FakeSurface:
    def __init__(self, plane_params=None, cylinder_params=None):
        self.PlaneParams = plane_params
        self.CylinderParams = cylinder_params

    def IsPlane(self):
        return self.PlaneParams is not None

    def IsCylinder(self):
        return self.CylinderParams is not None


class FakeFace:
    def __init__(self, log, surface):
        self.log = log
        self._surface = surface

    def GetSurface(self):
        return self._surface

    def Select4(self, append, select_data):
        self.log.add("FaceSelect4", append, getattr(select_data, "Mark", None))
        return True

    def Select2(self, append, mark):
        self.log.add("FaceSelect2", append, mark)
        return True


class FakeBody:
    def __init__(self, name="Body1", offset_m=(0.0, 0.0, 0.0), volume_m3=1e-6,
                 transformable=True, faces=None):
        self.Name = name
        self._offset = list(offset_m)
        self._volume_m3 = volume_m3
        self._faces = list(faces or [])
        self.ApplyTransform = None if not transformable else self._apply

    def _apply(self, transform):
        data = transform.ArrayData
        self._offset[0] += data[9]
        self._offset[1] += data[10]
        self._offset[2] += data[11]
        return True

    def GetMassProperties(self, accuracy=1):
        return (0.0, 0.0, 0.0, self._volume_m3)

    def GetBodyBox(self):
        x, y, z = self._offset
        return [x, y, z, x + 0.010, y + 0.010, z + 0.010]

    def GetFaces(self):
        return list(self._faces)

    def Copy(self):
        return FakeBody(
            self.Name, list(self._offset), self._volume_m3,
            transformable=callable(self.ApplyTransform), faces=self._faces,
        )


class FakeComponent:
    def __init__(self, name, path, config="Default", transform_mm=(0.0, 0.0, 0.0),
                 local_body=None):
        self.Name2 = name
        self.GetPathName = path
        self.ReferencedConfiguration = config
        x, y, z = transform_mm
        self.Transform2 = type("Transform", (), {
            "ArrayData": [1, 0, 0, 0, 1, 0, 0, 0, 1,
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
                 count_delta=1, component_body=None, mate_result=None,
                 rebuild_ok=True, whats_wrong=0, wrong_delta=0, select_ok=True):
        self.log = log
        self._doc_type = doc_type
        self._selected = []
        self._whats_wrong = whats_wrong
        self._wrong_delta = wrong_delta
        self.mates = []
        self._mate_result = mate_result
        self._rebuild_ok = rebuild_ok
        self._select_ok = select_ok

        ext = type("Extension", (), {
            "CreateMassProperty": self._mass,
            "GetUserPreferenceIntegerValue": self._user_int,
            "GetWhatsWrongCount": self._whats_wrong_fn,
            "CreateSelectData": self._create_select_data,
            "SaveAs3": self._save_as3,
            "SaveAs": self._save_as,
        })()
        self.Extension = ext

        self.SelectionManager = type("SelectionManager", (), {
            "GetSelectedObjectCount2": lambda mark: len(self._selected),
        })()
        self.SketchManager = type("SketchManager", (), {"ActiveSketch": None})()
        self.FeatureManager = type("FeatureManager", (), {"GetFeatures": lambda *a: []})()
        self.components = []
        self._add5 = add5
        self._add4 = add4
        self._count_delta = count_delta
        self._component_body = component_body

    def _mass(self):
        volume = 0.0
        for comp in self.components:
            raw = comp.GetBodies3(api.SW_SOLID_BODY)
            bodies = raw[0] if isinstance(raw, tuple) and raw else raw
            for body in bodies or []:
                volume += float(body.GetMassProperties(1)[3])
        return MassProperty(volume)

    def _user_int(self, *a):
        return 0

    def _whats_wrong_fn(self):
        return self._whats_wrong

    def _create_select_data(self):
        return type("SelectData", (), {"Mark": 0})()

    def _save_as(self, target, *args):
        Path(str(target)).parent.mkdir(parents=True, exist_ok=True)
        Path(str(target)).write_bytes(b"fake-saved")
        return True

    def _save_as3(self, target, *args):
        return self._save_as(target, *args)

    def GetTitle(self):
        return "Assem1"

    def GetType(self):
        return self._doc_type

    def ClearSelection2(self, flag):
        self.log.add("ClearSelection2", flag)
        self._selected = []

    def ForceRebuild3(self, top_only):
        self.log.add("ForceRebuild3", top_only)
        return self._rebuild_ok

    def AddMate5(self, *args):
        self.log.add("AddMate5", *args)
        self._selected = []
        self._whats_wrong += self._wrong_delta
        if self._mate_result is not None:
            result = (self._mate_result(*args) if callable(self._mate_result) else self._mate_result)
        else:
            result = (type("Mate", (), {"Name": f"Mate{len(self.mates) + 1}"})(), 0)
        if isinstance(result, tuple) and result and result[0] is not None:
            self.mates.append(result[0])
        return result

    def GetBodies2(self, body_type, visible):
        return []

    def GetComponentCount(self, top_level_only=True):
        return len(self.components)

    def GetComponents(self, top_level_only=True):
        return list(self.components)

    def AddComponent5(self, path, config_option, new_config, use_config, existing_config,
                      x, y, z):
        self.log.add("AddComponent5", path, config_option, new_config, use_config,
                     existing_config, x, y, z)
        if self._add5 is not None:
            result = self._add5(path, config_option, new_config, use_config,
                                existing_config, x, y, z)
        else:
            result = FakeComponent(
                f"Part{len(self.components) + 1}", path, existing_config,
                (x / api.MM, y / api.MM, z / api.MM),
                local_body=self._component_body,
            )
        if result is not None and self._count_delta:
            self.components.append(result)
        return result

    def AddComponent4(self, path, config, x, y, z):
        self.log.add("AddComponent4", path, config, x, y, z)
        if self._add4 is not None:
            result = self._add4(path, config, x, y, z)
        else:
            result = FakeComponent(
                f"Part{len(self.components) + 1}", path, config,
                (x / api.MM, y / api.MM, z / api.MM),
                local_body=self._component_body,
            )
        if result is not None and self._count_delta:
            self.components.append(result)
        return result


class MassProperty:
    def __init__(self, volume=0.0):
        self.Volume = volume


class FakeApp:
    def __init__(self, log, doc, macro_result=True):
        self.log = log
        self.Visible = True
        self.RevisionNumber = "34.4.1"
        self.doc = doc
        self.macro_result = macro_result

    def GetUserPreferenceStringValue(self, index):
        return str(Path(tempfile.gettempdir()) / "asm.asmdot")

    def NewDocument(self, template, paper, width, height):
        self.log.add("NewDocument", template)
        return self.doc

    def GetUserPreferenceIntegerValue(self, index):
        return 0

    def RunMacro2(self, path, module, procedure, options, error):
        self.log.add("RunMacro2", path, module, procedure, options, error)
        if isinstance(self.macro_result, Exception):
            raise self.macro_result
        if isinstance(self.macro_result, tuple):
            return self.macro_result
        return self.macro_result

    def CloseDoc(self, title):
        self.log.add("CloseDoc", title)


class FakeCom:
    def __init__(self, log, doc, macro_result=True):
        self.log = log
        self.app = FakeApp(log, doc, macro_result)

    def Dispatch(self, name):
        self.log.add("Dispatch", name)
        return self.app


class AssemblyAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.part = self.root / "component.sldprt"
        self.part.write_bytes(b"fake-part")
        self.log = CallLog()
        self.doc_backing = FakeAssemblyDoc(self.log)
        self.com = FakeCom(self.log, self.doc_backing)
        self.session = api.SolidWorksSession(com=self.com, timeout_s=5)
        self.doc = self.session.new_assembly(template=str(self.root / "asm.asmdot"))

    def tearDown(self):
        try:
            self.session.exit()
        finally:
            self.tmp.cleanup()

    def test_add_component_uses_addcomponent5_and_verifies_insertion(self):
        result = self.doc.add_component(str(self.part), "Default", 10.0, 20.0, 30.0)
        self.assertEqual(result["name"], "Part1")
        self.assertEqual(result["path"], str(self.part.resolve()))
        self.assertEqual(result["config"], "Default")
        self.assertEqual(result["component_count"], 1)
        args = self.log.args_for("AddComponent5")
        self.assertEqual(len(args), 1)
        self.assertEqual(args[0][0], str(self.part.resolve()))
        self.assertEqual(args[0][1], 0)
        self.assertEqual(args[0][3], False)
        self.assertEqual(args[0][4], "Default")
        self.assertAlmostEqual(args[0][5], 0.010)
        self.assertAlmostEqual(args[0][6], 0.020)
        self.assertAlmostEqual(args[0][7], 0.030)

    def test_add_component_falls_back_to_addcomponent4(self):
        self.doc_backing._add5 = lambda *a: None
        result = self.doc.add_component(str(self.part), "Alt", 5.0, 0.0, 0.0)
        self.assertEqual(result["name"], "Part1")
        self.assertEqual(result["config"], "Alt")
        args = self.log.args_for("AddComponent4")
        self.assertEqual(len(args), 1)
        self.assertAlmostEqual(args[0][2], 0.005)

    def test_add_component_rejects_missing_file_and_wrong_extension(self):
        with self.assertRaisesRegex(api.SolidWorksError, "does not exist"):
            self.doc.add_component(str(self.root / "missing.sldprt"))
        bad = self.root / "notes.txt"
        bad.write_text("not a part")
        with self.assertRaisesRegex(api.SolidWorksError, "not a SolidWorks part"):
            self.doc.add_component(str(bad))

    def test_add_component_fails_when_both_com_calls_return_none(self):
        self.doc_backing._add5 = lambda *a: None
        self.doc_backing._add4 = lambda *a: None
        with self.assertRaisesRegex(api.SolidWorksError, "could not add component"):
            self.doc.add_component(str(self.part))

    def test_add_component_fails_when_component_count_does_not_increase(self):
        self.doc_backing._count_delta = 0
        with self.assertRaisesRegex(api.SolidWorksError, "component count stayed at 0"):
            self.doc.add_component(str(self.part))

    def test_add_component_requires_assembly_document(self):
        part_backing = FakeAssemblyDoc(self.log, doc_type=api.SW_DOC_PART)
        self.session._doc = api.SolidWorksDocument(self.session, part_backing)
        with self.assertRaisesRegex(api.SolidWorksError, "require an open .sldasm"):
            self.session._doc.add_component(str(self.part))

    def test_inspect_lists_assembly_components_and_transforms(self):
        self.doc.add_component(str(self.part), "Default", 12.0, 0.0, 6.0)
        inspected = self.doc.inspect(measure=False)
        self.assertEqual(len(inspected["components"]), 1)
        entry = inspected["components"][0]
        self.assertEqual(entry["name"], "Part1")
        self.assertEqual(entry["path"], str(self.part.resolve()))
        self.assertEqual(entry["config"], "Default")
        self.assertEqual(entry["transform_mm"], [12.0, 0.0, 6.0])

    def test_measure_counts_component_bodies_in_assembly_coordinates(self):
        self.doc_backing._component_body = FakeBody()
        self.doc.add_component(str(self.part), "Default", 0.0, 0.0, 0.0)
        self.doc.add_component(str(self.part), "Default", 10.0, 0.0, 0.0)
        measured = self.doc.measure(summary=True)
        self.assertEqual(measured["total"]["body_count"], 2)
        self.assertTrue(measured["closed"])
        self.assertAlmostEqual(measured["total"]["volume_mm3"], 2000.0)
        boxes = [b["bbox"] for b in measured["bodies"]]
        self.assertEqual(boxes[0]["min"], [0.0, 0.0, 0.0])
        self.assertEqual(boxes[1]["min"], [10.0, 0.0, 0.0])
        self.assertEqual(boxes[1]["max"], [20.0, 10.0, 10.0])

    def test_measure_fails_explicitly_when_component_transform_cannot_be_applied(self):
        self.doc_backing._component_body = FakeBody(transformable=False)
        self.doc.add_component(str(self.part))
        with self.assertRaisesRegex(api.SolidWorksError, "assembly coordinates"):
            self.doc.measure(summary=True)


class MacroPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.macro = self.root / "trusted.swp"
        self.macro.write_bytes(b"fake-macro")
        self.env = {api.MACRO_OPT_IN_ENV: "1", api.MACRO_ROOTS_ENV: str(self.root)}

    def tearDown(self):
        self.tmp.cleanup()

    def test_opt_in_required(self):
        with self.assertRaisesRegex(api.SolidWorksError, "disabled"):
            api.validate_macro_path(self.macro, environment={})

    def test_path_must_be_in_allowlist_and_have_macro_extension(self):
        with self.assertRaisesRegex(api.SolidWorksError, "outside the allowed"):
            api.validate_macro_path(
                self.macro,
                environment={api.MACRO_OPT_IN_ENV: "1",
                             api.MACRO_ROOTS_ENV: str(self.root / "other")},
            )
        txt = self.root / "macro.txt"
        txt.write_text("x")
        with self.assertRaisesRegex(api.SolidWorksError, "extension"):
            api.validate_macro_path(txt, environment=self.env)

    def test_run_macro_via_mcp_is_guarded_and_reports_failure(self):
        log = CallLog()
        backing = FakeAssemblyDoc(log)
        com = FakeCom(log, backing, macro_result=False)
        srv = server.SolidWorksServer(
            session=api.SolidWorksSession(com=com, timeout_s=5),
        )
        old_env = dict(os.environ)
        saved_macro_result = com.app.macro_result
        try:
            srv.handle({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "new_design", "arguments": {}},
            })
            os.environ.pop(api.MACRO_OPT_IN_ENV, None)
            denied = srv.call_tool("run_macro", {"path": str(self.macro)})
            self.assertTrue(denied.get("isError"))
            self.assertIn("disabled", denied["content"][0]["text"])
            self.assertEqual(log.names().count("RunMacro2"), 0)

            os.environ.update(self.env)
            failed = srv.call_tool("run_macro", {"path": str(self.macro), "module": "Module1"})
            self.assertTrue(failed.get("isError"))
            self.assertEqual(log.names().count("RunMacro2"), 1)

            com.app.macro_result = True
            ok = srv.call_tool(
                "run_macro",
                {"path": str(self.macro), "module": "Module1", "procedure": "main"},
            )
            self.assertFalse(ok.get("isError"), ok)
            payload = json.loads(ok["content"][0]["text"])
            self.assertTrue(payload["ok"])
            args = log.args_for("RunMacro2")[-1]
            self.assertEqual(args[0], str(self.macro))
            self.assertEqual(args[1], "Module1")
            self.assertEqual(args[2], "main")
            self.assertEqual(args[3], 0)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            com.app.macro_result = saved_macro_result
            try:
                srv.call_tool("close_design", {})
            except Exception:
                pass
            srv._session.exit()
        self.assertIn("RunMacro2", log.names())

    def test_run_macro_accepts_late_bound_four_arg_tuple_return(self):
        log = CallLog()
        com = FakeCom(log, FakeAssemblyDoc(log))
        com.app.RunMacro2 = lambda path, module, procedure, options: (
            log.add("RunMacro2", path, module, procedure, options),
            (True, 0),
        )[1]
        session = api.SolidWorksSession(com=com, timeout_s=5)
        old_env = dict(os.environ)
        try:
            os.environ.update(self.env)
            result = session.run_macro(self.macro, module="Module1", procedure="main")
            self.assertTrue(result["ok"])
            self.assertEqual(len(log.args_for("RunMacro2")), 1)
        finally:
            os.environ.clear()
            os.environ.update(old_env)
            session.exit()

    def test_run_macro_without_open_document_does_not_create_one(self):
        log = CallLog()
        com = FakeCom(log, FakeAssemblyDoc(log), macro_result=True)
        srv = server.SolidWorksServer(
            session=api.SolidWorksSession(com=com, timeout_s=5),
        )
        old_env = dict(os.environ)
        try:
            os.environ.update(self.env)
            ok = srv.call_tool("run_macro", {"path": str(self.macro)})
            self.assertFalse(ok.get("isError"), ok)
            self.assertEqual(len(log.args_for("RunMacro2")), 1)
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
            with self.assertRaisesRegex(api.SolidWorksError, "disabled"):
                commands.execute_step(context, "macro.run", {"path": str(self.macro)})
        finally:
            os.environ.clear()
            os.environ.update(old_env)


class AssemblyMateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.log = CallLog()
        self.plane_a = FakeFace(self.log, FakeSurface(plane_params=[0, 0, 0, 0, 0, 1]))
        self.plane_a2 = FakeFace(self.log, FakeSurface(plane_params=[0, 0, 0.010, 0, 0, 1]))
        self.plane_b = FakeFace(self.log, FakeSurface(plane_params=[0, 0, 0.010, 0, 0, 1]))
        self.cyl_a = FakeFace(self.log, FakeSurface(cylinder_params=[0, 0, 0, 0, 0, 1, 0.003]))
        self.cyl_b = FakeFace(self.log, FakeSurface(cylinder_params=[0, 0, 0, 0, 0, 1, 0.003]))
        self.doc_backing = FakeAssemblyDoc(self.log)
        self.doc_backing.components = [
            FakeComponent(
                "Part1-1", str(self.root / "a.sldprt"),
                local_body=FakeBody(faces=[self.plane_a, self.plane_a2, self.cyl_a]),
            ),
            FakeComponent(
                "Part2-1", str(self.root / "b.sldprt"), transform_mm=(10, 0, 0),
                local_body=FakeBody(faces=[self.plane_b, self.cyl_b]),
            ),
        ]
        self.com = FakeCom(self.log, self.doc_backing)
        self.session = api.SolidWorksSession(com=self.com, timeout_s=5)
        self.doc = self.session.new_assembly(template=str(self.root / "asm.asmdot"))
        self.srv = server.SolidWorksServer(session=self.session)
        self.srv.call_tool("new_design", {"type": "assembly"})
        self.doc = self.session._doc

    def tearDown(self):
        self.session.exit()
        self.tmp.cleanup()

    def _execute(self, command, params):
        return self.srv.call_tool("execute", {"command": command, "params": params})

    def test_coincident_mate_resolves_faces_and_checks_rebuild(self):
        res = self._execute(
            "assembly.mate.coincident", {
                "entity1": {
                    "component": "Part1-1",
                    "face": {"type": "plane", "normal": [0, 0, 1], "point": [0, 0, 0]},
                },
                "entity2": {
                    "component": "Part2-1",
                    "face": {"type": "plane", "normal": [0, 0, 1], "point": [0, 0, 10]},
                },
                "align": "anti_aligned",
            },
        )
        self.assertFalse(res.get("isError"), res)
        payload = json.loads(res["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["type"], "coincident")
        self.assertEqual(payload["align"], "anti_aligned")
        self.assertEqual(payload["body_count"], 2)
        self.assertEqual(payload["component_count"], 2)
        self.assertTrue(payload["rebuild_ok"])
        args = self.log.args_for("AddMate5")
        self.assertEqual(len(args), 1)
        self.assertEqual(args[0][0], api.SW_MATE_COINCIDENT)
        self.assertEqual(args[0][1], api.SW_MATE_ALIGN_ANTI_ALIGNED)
        self.assertFalse(args[0][2])
        self.assertAlmostEqual(args[0][3], 0.0)
        self.assertFalse(args[0][11])
        self.assertEqual(self.log.names().count("FaceSelect4"), 2)

    def test_mate_command_returns_review_required_when_named_entity_selection_fails_in_fake_com(self):
        res = self._execute(
            "assembly.mate.distance", {
                "entity1": {
                    "component": "Part1-1",
                    "name": "Front Plane",
                    "entity_type": "PLANE",
                },
                "entity2": {
                    "component": "Part2-1",
                    "name": "Front Plane",
                    "entity_type": "PLANE",
                },
                "distance": "12.5 mm",
                "flip": True,
                "lock_rotation": True,
            },
        )
        self.assertTrue(res.get("isError"))
        payload = json.loads(res["content"][0]["text"])
        self.assertTrue(payload.get("review_required"))
        args = self.log.args_for("AddMate5")
        self.assertEqual(len(args), 0)
        self.assertEqual(self.log.names().count("SelectByID2"), 0)

    def test_concentric_mate_uses_cylinder_selector(self):
        res = self._execute(
            "assembly.mate.concentric", {
                "entity1": {
                    "component": "Part1-1",
                    "face": {"type": "cylinder", "axis": [0, 0, 1], "radius": 3},
                },
                "entity2": {
                    "component": "Part2-1",
                    "face": {"type": "cylinder", "radius": 3},
                },
            },
        )
        self.assertFalse(res.get("isError"), res)
        self.assertEqual(self.log.args_for("AddMate5")[0][0], api.SW_MATE_CONCENTRIC)

    def test_ambiguous_or_missing_face_is_review_required(self):
        ambiguous = self._execute(
            "assembly.mate.coincident", {
                "entity1": {"component": "Part1-1", "face": {"type": "plane"}},
                "entity2": {
                    "component": "Part2-1",
                    "face": {"type": "plane", "normal": [0, 0, 1]},
                },
            },
        )
        self.assertTrue(ambiguous.get("isError"))
        payload = json.loads(ambiguous["content"][0]["text"])
        self.assertTrue(payload["review_required"])
        self.assertIn("ambiguous", payload["error"])
        self.assertEqual(len(self.log.args_for("AddMate5")), 0)

        missing = self._execute(
            "assembly.mate.coincident", {
                "entity1": {
                    "component": "Part1-1",
                    "face": {"type": "plane", "normal": [1, 0, 0]},
                },
                "entity2": {
                    "component": "Part2-1",
                    "face": {"type": "plane", "normal": [0, 0, 1]},
                },
            },
        )
        self.assertTrue(missing.get("isError"))
        self.assertTrue(json.loads(missing["content"][0]["text"])["review_required"])

    def test_mate_fails_on_null_rebuild_failure_and_new_errors(self):
        self.doc_backing._mate_result = (None, 1)
        failed = self._execute(
            "assembly.mate.coincident", {
                "entity1": {
                    "component": "Part1-1",
                    "face": {"type": "plane", "normal": [0, 0, 1], "point": [0, 0, 0]},
                },
                "entity2": {
                    "component": "Part2-1",
                    "face": {"type": "plane", "normal": [0, 0, 1]},
                },
            },
        )
        self.assertTrue(failed.get("isError"))
        self.assertIn("AddMate5 error=1", json.loads(failed["content"][0]["text"])["error"])

        self.doc_backing._mate_result = None
        self.doc_backing._rebuild_ok = False
        failed = self._execute(
            "assembly.mate.coincident", {
                "entity1": {
                    "component": "Part1-1",
                    "face": {"type": "plane", "normal": [0, 0, 1], "point": [0, 0, 0]},
                },
                "entity2": {
                    "component": "Part2-1",
                    "face": {"type": "plane", "normal": [0, 0, 1]},
                },
            },
        )
        self.assertTrue(failed.get("isError"))
        self.assertIn("rebuild", json.loads(failed["content"][0]["text"])["error"])

        self.doc_backing._rebuild_ok = True
        self.doc_backing._wrong_delta = 2
        failed = self._execute(
            "assembly.mate.coincident", {
                "entity1": {
                    "component": "Part1-1",
                    "face": {"type": "plane", "normal": [0, 0, 1], "point": [0, 0, 0]},
                },
                "entity2": {
                    "component": "Part2-1",
                    "face": {"type": "plane", "normal": [0, 0, 1]},
                },
            },
        )
        self.assertTrue(failed.get("isError"))
        self.assertIn("assembly error", json.loads(failed["content"][0]["text"])["error"])

    def test_mate_requires_assembly_document(self):
        part_backing = FakeAssemblyDoc(self.log, doc_type=api.SW_DOC_PART)
        self.session._doc = api.SolidWorksDocument(self.session, part_backing)
        with self.assertRaisesRegex(api.SolidWorksError, "require an open .sldasm"):
            self.session._doc.add_mate(
                "coincident",
                {"component": "A", "name": "Front Plane"},
                {"component": "B", "name": "Front Plane"},
            )


class ReplayAndArtifactTests(unittest.TestCase):
    def test_export_replay_writes_deterministic_command_log(self):
        backing = FakeAssemblyDoc(CallLog())
        srv = server.SolidWorksServer(
            session=api.SolidWorksSession(com=FakeCom(CallLog(), backing), timeout_s=5),
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                part = Path(td) / "part.sldprt"
                part.write_bytes(b"fake-part")
                srv.call_tool("new_design", {"type": "assembly"})
                res = srv.call_tool(
                    "execute",
                    {"command": "assembly.add_component",
                     "params": {"path": str(part), "x": "10 mm"}},
                )
                self.assertFalse(res.get("isError"), res)
                target = Path(td) / "replay.json"
                first = srv.call_tool("export_replay", {"path": str(target)})
                self.assertFalse(first.get("isError"), first)
                payload = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(payload["document_type"], "assembly")
                self.assertEqual(payload["command_count"], 1)
                self.assertEqual(payload["commands"][0]["command"], "assembly.add_component")
                self.assertEqual(payload["commands"][0]["params"]["x"], "10 mm")
                before = target.read_text(encoding="utf-8")
                srv.call_tool("export_replay", {"path": str(target)})
                self.assertEqual(target.read_text(encoding="utf-8"), before)
        finally:
            srv.call_tool("close_design", {})
            srv._session.exit()

    def test_native_model_path_supports_sldasm(self):
        self.assertEqual(
            kernels.native_model_path("/tmp", "asm", "solidworks",
                                      document_type="assembly"),
            Path("/tmp/asm.sldasm"),
        )
        self.assertEqual(
            kernels.native_model_path("/tmp", "part", "solidworks"),
            Path("/tmp/part.sldprt"),
        )
        self.assertEqual(
            kernels.native_model_path("/tmp", "part", "solidcraft",
                                      document_type="assembly"),
            Path("/tmp/part.sc"),
        )


if __name__ == "__main__":
    unittest.main()
