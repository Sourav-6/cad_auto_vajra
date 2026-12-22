"""Tests for the SolidWorks adapter, translator and MCP server.

No SolidWorks installation or pywin32 is required: the COM layer is replaced by
a small fake object graph that records every call, and the command translator is
driven against that same fake document.
"""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / 'scripts'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
# Subfolders so flat imports like ``import solidworks_api`` still resolve after the
# scripts/ reorganization (modules now live under scripts/<folder>/).
for _sub in ('solidworks', 'bridges', 'builders', 'evidence', 'blueprint'):
    _sub_dir = SCRIPTS / _sub
    if _sub_dir.is_dir() and str(_sub_dir) not in sys.path:
        sys.path.insert(0, str(_sub_dir))

import solidworks_api as api  # noqa: E402
import solidworks_commands as commands  # noqa: E402
import solidworks_mcp_server as server  # noqa: E402


# ---------------------------------------------------------------------------
# Fake COM object graph
# ---------------------------------------------------------------------------


class Log:
    def __init__(self):
        self.calls = []

    def add(self, name, *args):
        self.calls.append((name, args))

    def names(self, prefix=''):
        return [name for name, _ in self.calls if name.startswith(prefix)]

    def args_for(self, name):
        return [args for call_name, args in self.calls if call_name == name]


class FakeDimension:
    def __init__(self, log):
        self.log = log
        self.value = None

    def SetSystemValue3(self, value, scope, config):
        self.value = value
        self.log.add('SetSystemValue3', value, scope, config)
        return 0


class FakeDisplayDimension:
    def __init__(self, log, dimension):
        self._dimension = dimension
        self.log = log

    def GetDimension2(self, index):
        return self._dimension


class FakeSketchPoint:
    def __init__(self, x, y, z, log):
        self.X, self.Y, self.Z = x, y, z
        self.log = log

    def Select4(self, append, data):
        self.log.add('point.Select4', append)


class FakeSegment:
    def __init__(self, log, points=None):
        self.log = log
        self.ConstructionGeometry = False
        # (center, start, end), each an (x, y, z) tuple, when the fake knows them
        self._points = points or (None, None, None)

    def Select4(self, append, data):
        self.log.add('segment.Select4', append)

    def Select(self, append):
        self.log.add('segment.Select', append)

    def _point(self, index):
        values = self._points[index]
        if values is None:
            return FakeSketchPoint(0.0, 0.0, 0.0, self.log)
        return FakeSketchPoint(values[0], values[1], values[2], self.log)

    def GetCenterPoint2(self):
        return self._point(0)

    def GetStartPoint2(self):
        return self._point(1)

    def GetEndPoint2(self):
        return self._point(2)


class FakeSketch:
    def __init__(self, feature, log):
        self._feature = feature
        self.log = log
        self.segments = []
        self.points = [FakeSketchPoint(0.0, 0.0, 0.0, log)]
        # identity: sketch is the model frame
        self.ModelToSketchTransform = type('Transform', (), {
            'ArrayData': [1.0, 0.0, 0.0,
                          0.0, 1.0, 0.0,
                          0.0, 0.0, 1.0,
                          0.0, 0.0, 0.0, 1.0],
        })()

    def GetFeature(self):
        return self._feature

    def AddDimension2(self, x, y, z):
        self.log.add('AddDimension2', x, y, z)
        return FakeDisplayDimension(self.log, FakeDimension(self.log))

    def GetConstrainedStatus(self):
        return api.SW_CONSTRAINED_FULL

    def GetSketchSegments(self):
        return list(self.segments)

    def GetSketchPoints2(self):
        return list(self.points)


class FakeSketchManager:
    def __init__(self, doc, log):
        self.doc = doc
        self.log = log
        self.ActiveSketch = None
        self._open = False

    def InsertSketch(self, update):
        self.log.add('InsertSketch', update)
        if self._open:
            # Close the active sketch (matches SolidWorks: ActiveSketch becomes None).
            self._open = False
            self.ActiveSketch = None
            return True
        self._open = True
        self.ActiveSketch = FakeSketch(FakeFeature(f'Sketch{len(self.doc.features) + 1}', self.log), self.log)
        self.doc.features.append(self.ActiveSketch.GetFeature())
        return True

    def CreateLine(self, x1, y1, z1, x2, y2, z2):
        self.log.add('CreateLine', x1, y1, z1, x2, y2, z2)
        segment = FakeSegment(self.log, points=(None, (x1, y1, z1), (x2, y2, z2)))
        self.ActiveSketch.segments.append(segment)
        return segment

    def CreateCornerRectangle(self, x1, y1, z1, x2, y2, z2):
        self.log.add('CreateCornerRectangle', x1, y1, z1, x2, y2, z2)
        corners = [(x1, y1, z1), (x2, y1, z1), (x2, y2, z2), (x1, y2, z2)]
        segments = [FakeSegment(self.log, points=(None, corners[i], corners[(i + 1) % 4]))
                    for i in range(4)]
        self.ActiveSketch.segments.extend(segments)
        return segments

    def CreateCenterRectangle(self, xc, yc, zc, x1, y1, z1):
        self.log.add('CreateCenterRectangle', xc, yc, zc, x1, y1, z1)
        corners = [(x1, y1, z1), (2 * xc - x1, y1, zc), (2 * xc - x1, 2 * yc - y1, zc),
                   (x1, 2 * yc - y1, zc)]
        segments = [FakeSegment(self.log, points=(None, corners[i], corners[(i + 1) % 4]))
                    for i in range(4)]
        segments.extend(FakeSegment(self.log) for _ in range(2))
        self.ActiveSketch.segments.extend(segments)
        return segments

    def CreateCircleByRadius(self, x, y, z, radius):
        self.log.add('CreateCircleByRadius', x, y, z, radius)
        segment = FakeSegment(self.log)
        self.ActiveSketch.segments.append(segment)
        return segment

    def Create3PointArc(self, x1, y1, z1, x2, y2, z2, x3, y3, z3):
        self.log.add('Create3PointArc', x1, y1, z1, x2, y2, z2, x3, y3, z3)
        # centre is not part of the API call; the fake reports the through point
        segment = FakeSegment(self.log, points=(None, (x1, y1, z1), (x2, y2, z2)))
        self.ActiveSketch.segments.append(segment)
        return segment

    def CreateEllipse2(self, xc, yc, zc, x1, y1, z1, x2, y2, z2):
        self.log.add('CreateEllipse2', xc, yc, zc, x1, y1, z1, x2, y2, z2)
        segment = FakeSegment(self.log, points=((xc, yc, zc), (x1, y1, z1), (x2, y2, z2)))
        self.ActiveSketch.segments.append(segment)
        return segment

    def CreatePoint(self, x, y, z):
        self.log.add('CreatePoint', x, y, z)
        point = FakeSketchPoint(x, y, z, self.log)
        self.ActiveSketch.points.append(point)
        return point


class FakeFeature:
    def __init__(self, name, log, kind='Sketch'):
        self.Name = name
        self.log = log
        self.kind = kind
        self._next = None

    def Select2(self, append, mark):
        self.log.add('feature.Select2', self.Name, append, mark)

    def GetTypeName2(self):
        return self.kind

    def GetNextFeature(self):
        return self._next

    def GetErrorCode2(self):
        return 0

    def GetSpecificFeature2(self):
        class Specific:
            class Transform:
                pass
        transform = Specific.Transform()
        transform.ArrayData = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0,
                               0.0, 0.0, 0.0, 1.0]
        specific = type('SpecificFeature', (), {'Transform': transform})()
        return specific


class FakeFace:
    def __init__(self, log):
        self.log = log

    def GetArea(self):
        return 0.0005

    def GetSurface(self):
        return None


class FakeBody:
    def __init__(self, volume_m3, log):
        self.volume_m3 = volume_m3
        self.log = log
        self.Name = 'Body1'

    def GetBodyBox(self):
        return [-0.02, -0.015, 0.0, 0.02, 0.015, 0.02]

    def GetFaces(self):
        return [FakeFace(self.log) for _ in range(6)]


class FakeMassProperty:
    def __init__(self, volume_m3, log):
        self.Volume = volume_m3
        self.SurfaceArea = 0.003
        self.CenterOfMass = (0.0, 0.0, 0.01)
        self.Density = 0.0
        self.Mass = 0.0
        self.log = log
        self._added = []

    def AddBodies(self, bodies):
        self._added = list(bodies)
        self.log.add('AddBodies', len(self._added))


class FakeExtension:
    def __init__(self, doc, log):
        self.doc = doc
        self.log = log
        self.selected = []
        self.ray_ok = True
        self.id_ok = True

    @staticmethod
    def _floats(value):
        values = getattr(value, 'value', value)
        return [float(item) for item in values]

    def SelectByRay(self, wx, wy, wz, dx, dy, dz, radius, kind, append, mark, option):
        start = [wx, wy, wz]
        direction = [dx, dy, dz]
        self.log.add('SelectByRay', start, direction, radius, kind, append)
        if not self.ray_ok:
            return False
        if append:
            self.selected.append((kind, tuple(start)))
        else:
            self.selected = [(kind, tuple(start))]
        return True

    def SelectByID2(self, name, kind, x, y, z, append, mark, callout, option):
        self.log.add('SelectByID2', name, kind, x, y, z, append)
        if not self.id_ok:
            return False
        if append:
            self.selected.append((kind, x, y, z))
        else:
            self.selected = [(kind, x, y, z)]
        return True

    def SaveAs3(self, path, version, options, export_data, advanced, errors, warnings):
        self.log.add('SaveAs3', path, version, options)
        return True

    def GetWhatsWrongCount(self):
        return 0

    def CreateMassProperty(self):
        self.log.add('CreateMassProperty')
        return FakeMassProperty(0.000024, self.log)

    def DeleteSelection2(self, options):
        self.log.add('DeleteSelection2', options)


class FakeFeatureManager:
    def __init__(self, log):
        self.log = log

    def FeatureExtrusion3(self, *args):
        self.log.add('FeatureExtrusion3', *args)
        return FakeFeature('Extrude', self.log, 'Extrusion')

    def FeatureCut4(self, *args):
        self.log.add('FeatureCut4', *args)
        return FakeFeature('Cut', self.log, 'Cut')

    def FeatureFillet3(self, *args):
        self.log.add('FeatureFillet3', *args)
        return FakeFeature('Fillet', self.log, 'Fillet')

    def InsertFeatureChamfer(self, *args):
        self.log.add('InsertFeatureChamfer', *args)
        return FakeFeature('Chamfer', self.log, 'Chamfer')

    def InsertRefPlane(self, *args):
        self.log.add('InsertRefPlane', *args)
        return FakeFeature('Plane', self.log, 'RefPlane')


class FakeDoc:
    def __init__(self, log):
        self.log = log
        self.title = 'Part1'
        self.Extension = FakeExtension(self, log)
        self.SketchManager = FakeSketchManager(self, log)
        self.FeatureManager = FakeFeatureManager(log)
        self.features = [FakeFeature('Front Plane', log, 'RefPlane'),
                         FakeFeature('Top Plane', log, 'RefPlane'),
                         FakeFeature('Right Plane', log, 'RefPlane')]

    def GetTitle(self):
        return self.title

    def ClearSelection2(self, flag):
        self.log.add('ClearSelection2', flag)

    def FeatureByName(self, name):
        for feature in self.features:
            if feature.Name == name:
                return feature
        return None

    def FirstFeature(self):
        return self.features[0] if self.features else None

    def FeatureByPositionReverse(self, index):
        if not self.features:
            return None
        return self.features[-1 - index]

    def GetBodies2(self, body_type, visible):
        if body_type == api.SW_SOLID_BODY:
            return [FakeBody(0.000024, self.log)]
        return []

    def EditRebuild3(self):
        self.log.add('EditRebuild3')

    def ForceRebuild3(self, flag):
        self.log.add('ForceRebuild3', flag)

    def EditDelete(self):
        self.log.add('EditDelete')
        return True

    def SaveAs(self, path):
        self.log.add('SaveAs', path)
        # Write a minimal non-empty file so the screenshot path can be read.
        with open(path, 'wb') as fh:
            fh.write(b'\x89PNG\r\n\x1a\n' + b'fake-png-data')
        return True

    def SketchAddConstraints(self, flag):
        self.log.add('SketchAddConstraints', flag)
        return True


class FakeApp:
    def __init__(self, log):
        self.log = log
        self.Visible = True
        self.RevisionNumber = '32.0'
        self.doc = None

    def GetUserPreferenceStringValue(self, index):
        self.log.add('GetUserPreferenceStringValue', index)
        return 'C:/templates/part.prtdot'

    def NewDocument(self, template, paper, width, height):
        self.log.add('NewDocument', template, paper, width, height)
        self.doc = FakeDoc(self.log)
        return self.doc

    def OpenDoc6(self, path, doc_type, options, configuration, errors, warnings):
        self.log.add('OpenDoc6', path, doc_type, options)
        self.doc = FakeDoc(self.log)
        return self.doc

    def CloseDoc(self, title):
        self.log.add('CloseDoc', title)


class FakeCom:
    def __init__(self):
        self.log = Log()
        self.app = FakeApp(self.log)

    def Dispatch(self, name):
        self.log.add('Dispatch', name)
        return self.app


# ---------------------------------------------------------------------------
# Expression and unit tests
# ---------------------------------------------------------------------------


class ExpressionTests(unittest.TestCase):
    def test_parameter_expression(self):
        self.assertAlmostEqual(
            api.evaluate_expression('L/2 - inset', {'L': 80.0, 'inset': 8.0}), 32.0)

    def test_length_units_are_converted_to_mm(self):
        self.assertAlmostEqual(api.evaluate_expression('2 in + 5 mm'), 55.8, places=6)
        self.assertAlmostEqual(api.evaluate_expression('1 cm'), 10.0)

    def test_angle_units_are_converted_to_degrees(self):
        self.assertAlmostEqual(api.evaluate_expression('30 deg', kind='angle'), 30.0)
        self.assertAlmostEqual(api.evaluate_expression(f'{math.pi} rad', kind='angle'), 180.0)

    def test_unknown_name_is_rejected(self):
        with self.assertRaises(api.ExpressionError):
            api.evaluate_expression('width + 1')

    def test_attributes_and_calls_outside_whitelist_are_rejected(self):
        with self.assertRaises(api.ExpressionError):
            api.evaluate_expression('__import__("os")')
        with self.assertRaises(api.ExpressionError):
            api.evaluate_expression('open("x")')

    def test_mm_to_m_and_back(self):
        self.assertAlmostEqual(api.mm_to_m(12.5), 0.0125)
        self.assertAlmostEqual(api.m_to_mm(0.0125), 12.5)


# ---------------------------------------------------------------------------
# COM session tests
# ---------------------------------------------------------------------------


class ComAdapterTests(unittest.TestCase):
    def setUp(self):
        self.com = FakeCom()
        self.session = api.SolidWorksSession(com=self.com, template='C:/templates/part.prtdot',
                                             timeout_s=5)
        self.doc = self.session.new_part()

    def test_connect_and_new_part_record_units_and_template(self):
        names = self.com.log.names()
        self.assertIn('Dispatch', names)
        self.assertIn('NewDocument', names)
        args = self.com.log.args_for('NewDocument')[0]
        self.assertEqual(args[0], 'C:/templates/part.prtdot')
        self.assertEqual(self.session.version, '32.0')

    def test_sketch_extrude_cut_and_fillet_sequence(self):
        self.doc.create_sketch('XY', 0.0, 'PlateSketch')
        rect = self.doc.sketch_rectangle([0.0, 0.0], [20.0, 15.0], centered=True)
        self.assertEqual(len(rect['lines']), 4)
        self.doc.add_dimension([rect['sides']['right'], rect['sides']['left']],
                               'distance', 40.0, 'width')
        self.doc.finish_sketch()
        self.doc.extrude(20.0, 'new', 'positive', False, 'Plate')

        # COM receives metres, not millimetres.
        calls = self.com.log.args_for('CreateCenterRectangle')[0]
        self.assertAlmostEqual(calls[3], 0.020)   # corner x
        self.assertAlmostEqual(calls[4], 0.015)   # corner y
        dimension = self.com.log.args_for('SetSystemValue3')[0]
        self.assertAlmostEqual(dimension[0], 0.040)  # 40 mm -> 0.040 m

        extrusion = self.com.log.args_for('FeatureExtrusion3')[0]
        self.assertAlmostEqual(extrusion[5], 0.020)   # depth 20 mm -> 0.020 m
        self.assertEqual(extrusion[3], api.SW_END_COND_BLIND)
        self.assertFalse(extrusion[17])               # merge=False for a new body

        self.doc.fillet([[20.0, 15.0, 20.0]], 5.0, 'Corners')
        ray = self.com.log.args_for('SelectByRay')[0]
        self.assertEqual(ray[3], api.SW_SEL_EDGES)
        self.assertAlmostEqual(ray[2], api.mm_to_m(0.5))   # 0.5 mm ray radius
        start = ray[0]
        self.assertAlmostEqual(start[0] + start[1] + start[2], 0.020 + 0.015 + 0.020 + 0.010)
        self.assertEqual(self.com.log.args_for('SelectByID2'), [])  # ray succeeded first
        fillet = self.com.log.args_for('FeatureFillet3')[0]
        self.assertAlmostEqual(fillet[1], 0.005)

    def test_edge_pick_falls_back_to_select_by_id(self):
        self.doc.ext.ray_ok = False
        self.doc.fillet([[20.0, 15.0, 20.0]], 5.0, 'Corners')
        self.assertTrue(self.com.log.args_for('SelectByRay'))
        selection = self.com.log.args_for('SelectByID2')[0]
        self.assertEqual(selection[1], 'EDGE')
        self.assertAlmostEqual(selection[2], 0.020)
        self.assertAlmostEqual(selection[4], 0.020)

    def test_edge_pick_fails_when_ray_and_id_both_miss(self):
        self.doc.ext.ray_ok = False
        self.doc.ext.id_ok = False
        with self.assertRaises(api.SolidWorksError) as ctx:
            self.doc.fillet([[20.0, 15.0, 20.0]], 5.0)
        self.assertIn('no edge was found', str(ctx.exception))

    def test_extrude_cut_uses_feature_cut4(self):
        self.doc.create_sketch('XY', 0.0, 'CutSketch')
        self.doc.sketch_rectangle([0.0, 0.0], [5.0, 5.0])
        self.doc.finish_sketch()
        self.doc.extrude(3.0, 'cut', 'negative', False, 'Pocket')
        args = self.com.log.args_for('FeatureCut4')[0]
        self.assertEqual(len(args), 27)
        self.assertAlmostEqual(args[5], 0.003)
        self.assertTrue(args[2])  # negative direction flips

    def test_through_all_extrude_uses_through_all_end_condition(self):
        self.doc.create_sketch('XY', 0.0, 'HoleSketch')
        self.doc.sketch_circle([0.0, 0.0], 2.5)
        self.doc.finish_sketch()
        self.doc.extrude(0.0, 'cut', 'positive', True, 'Hole')
        args = self.com.log.args_for('FeatureCut4')[0]
        self.assertEqual(args[3], api.SW_END_COND_THROUGH_ALL)

    def test_measure_has_solidcraft_shape(self):
        measured = self.doc.measure()
        self.assertAlmostEqual(measured['total']['volume_mm3'], 24000.0)
        self.assertEqual(len(measured['bodies']), 1)
        self.assertAlmostEqual(measured['bodies'][0]['volume_mm3'], 24000.0)
        self.assertTrue(measured['bodies'][0]['closed'])
        self.assertEqual(measured['bodies'][0]['bbox']['max'], [20.0, 15.0, 20.0])
        self.assertTrue(measured['closed'])
        self.assertEqual(measured['surfaces'], [])
        self.assertEqual(measured['kernel'], 'solidworks')

    def test_save_and_export_paths(self):
        self.doc.save('output/part.sldprt')
        export = str(Path('output') / 'part.step')
        self.doc.export(export)
        saved = self.com.log.args_for('SaveAs3')
        self.assertTrue(saved[0][0].endswith('part.sldprt'))
        self.assertTrue(saved[1][0].endswith('part.step'))
        self.assertEqual(saved[1][2], api.SW_SAVE_SILENT | api.SW_SAVE_COPY)

    def test_chamfer_uses_angle_distance_options(self):
        self.doc.chamfer([[20.0, 15.0, 20.0]], 1.0)
        args = self.com.log.args_for('InsertFeatureChamfer')[0]
        self.assertEqual(args[0], 4)
        self.assertEqual(args[1], 1)
        self.assertAlmostEqual(args[2], 0.001)
        self.assertAlmostEqual(args[3], math.radians(45))

    def test_angle_dimension_is_written_in_radians(self):
        self.doc.create_sketch('XY', 0.0, 'AngleSketch')
        first = self.doc.sketch_line([0.0, 0.0], [20.0, 0.0])
        second = self.doc.sketch_line([0.0, 0.0], [20.0, 20.0])
        self.doc.add_dimension([first['line'], second['line']], 'angle', 30.0, 'theta')
        values = self.com.log.args_for('SetSystemValue3')
        self.assertAlmostEqual(values[-1][0], math.radians(30.0))
        self.doc.finish_sketch()
        self.doc.set_dimension('theta', 45.0)
        values = self.com.log.args_for('SetSystemValue3')
        self.assertAlmostEqual(values[-1][0], math.radians(45.0))

    # -- W1 wave A: sketch geometry ---------------------------------------
    def test_arc_from_centre_creates_through_point_arc(self):
        self.doc.create_sketch('XY', 0.0, 'ArcSketch')
        result = self.doc.sketch_arc_center([0.0, 0.0], [10.0, 0.0], [0.0, 10.0])
        args = self.com.log.args_for('Create3PointArc')[0]
        self.assertAlmostEqual(args[0], 0.010)
        self.assertAlmostEqual(args[3], 0.0)
        self.assertAlmostEqual(args[4], 0.010)
        self.assertAlmostEqual(args[6], 0.010 * math.cos(math.radians(45.0)), places=6)
        self.assertAlmostEqual(args[7], 0.010 * math.sin(math.radians(45.0)), places=6)
        self.assertAlmostEqual(result['radius_mm'], 10.0)
        self.assertAlmostEqual(result['sweep_deg'], 90.0)
        self.assertEqual(result['points'][0], 'a1.center')

    def test_arc_sweep_computes_the_end_point(self):
        self.doc.create_sketch('XY', 0.0, 'SweepSketch')
        result = self.doc.sketch_arc_center([0.0, 0.0], [10.0, 0.0], sweep=90.0)
        args = self.com.log.args_for('Create3PointArc')[0]
        self.assertAlmostEqual(args[3], 0.0, places=9)
        self.assertAlmostEqual(args[4], 0.010, places=9)
        self.assertAlmostEqual(result['sweep_deg'], 90.0)

    def test_arc_clockwise_sweep_is_negative(self):
        self.doc.create_sketch('XY', 0.0, 'ClockwiseSketch')
        result = self.doc.sketch_arc_center([0.0, 0.0], [10.0, 0.0],
                                           sweep=-90.0)
        args = self.com.log.args_for('Create3PointArc')[0]
        self.assertAlmostEqual(args[3], 0.0, places=9)
        self.assertAlmostEqual(args[4], -0.010, places=9)
        self.assertLess(result['sweep_deg'], 0.0)

    def test_arc_rejects_end_points_at_another_radius(self):
        self.doc.create_sketch('XY', 0.0, 'BadArcSketch')
        with self.assertRaises(api.SolidWorksError):
            self.doc.sketch_arc_center([0.0, 0.0], [10.0, 0.0], [0.0, 5.0])

    def test_three_point_arc_uses_the_circumcircle(self):
        self.doc.create_sketch('XY', 0.0, 'ThreePointSketch')
        result = self.doc.sketch_arc_three_point([10.0, 0.0], [0.0, 10.0],
                                                 [7.0710678, 7.0710678])
        args = self.com.log.args_for('Create3PointArc')[0]
        self.assertAlmostEqual(args[0], 0.010, places=6)
        self.assertAlmostEqual(args[3], 0.0, places=9)
        self.assertAlmostEqual(args[4], 0.010, places=6)
        self.assertAlmostEqual(args[6], 0.0070710678, places=6)
        self.assertAlmostEqual(result['radius_mm'], 10.0, places=5)

    def test_collinear_three_point_arc_is_refused(self):
        self.doc.create_sketch('XY', 0.0, 'CollinearSketch')
        with self.assertRaises(api.SolidWorksError) as ctx:
            self.doc.sketch_arc_three_point([0.0, 0.0], [20.0, 0.0], [10.0, 0.0])
        self.assertIn('collinear', str(ctx.exception))

    def test_two_point_circle_uses_the_midpoint(self):
        self.doc.create_sketch('XY', 0.0, 'TwoPointCircle')
        result = self.doc.sketch_circle_two_point([-5.0, 0.0], [5.0, 0.0])
        args = self.com.log.args_for('CreateCircleByRadius')[0]
        self.assertAlmostEqual(args[0], 0.0)
        self.assertAlmostEqual(args[1], 0.0)
        self.assertAlmostEqual(args[3], 0.005)
        self.assertAlmostEqual(result['radius_mm'], 5.0)

    def test_three_point_circle_uses_the_circumcircle(self):
        self.doc.create_sketch('XY', 0.0, 'ThreePointCircle')
        self.doc.sketch_circle_three_point([0.0, 5.0], [5.0, 0.0], [0.0, -5.0])
        args = self.com.log.args_for('CreateCircleByRadius')[0]
        self.assertAlmostEqual(args[0], 0.0, places=9)
        self.assertAlmostEqual(args[1], 0.0, places=9)
        self.assertAlmostEqual(args[3], 0.005, places=6)

    def test_ellipse_uses_measured_axes(self):
        self.doc.create_sketch('XY', 0.0, 'EllipseSketch')
        result = self.doc.sketch_ellipse([0.0, 0.0], [20.0, 0.0], minor_radius=10.0)
        args = self.com.log.args_for('CreateEllipse2')[0]
        self.assertAlmostEqual(args[3], 0.020)
        self.assertAlmostEqual(args[6], 0.0, places=9)
        self.assertAlmostEqual(args[7], 0.010)
        self.assertAlmostEqual(result['minor_radius_mm'], 10.0)

    def test_ellipse_rejects_a_minor_axis_longer_than_the_major(self):
        self.doc.create_sketch('XY', 0.0, 'FatEllipseSketch')
        with self.assertRaises(api.SolidWorksError) as ctx:
            self.doc.sketch_ellipse([0.0, 0.0], [10.0, 0.0], minor_radius=20.0)
        self.assertIn('minor axis', str(ctx.exception))

    def test_construction_and_centerline_toggle_the_segment_flag(self):
        self.doc.create_sketch('XY', 0.0, 'ConstructionSketch')
        line = self.doc.sketch_line([0.0, 0.0], [10.0, 0.0])
        self.doc.set_construction([line['line']])
        self.assertTrue(self.doc._entities[line['line']].obj.ConstructionGeometry)
        result = self.doc.set_construction([line['line']], False)
        self.assertFalse(result['construction'])
        self.assertFalse(self.doc._entities[line['line']].obj.ConstructionGeometry)
        self.doc.set_centerline([line['line']])
        self.assertTrue(self.doc._entities[line['line']].extra['centerline'])

    def test_centerline_refuses_circles(self):
        self.doc.create_sketch('XY', 0.0, 'CircleCenterline')
        circle = self.doc.sketch_circle([0.0, 0.0], 5.0)
        with self.assertRaises(api.SolidWorksError):
            self.doc.set_centerline([circle['circle']])

    def test_delete_selects_entities_and_forgets_them(self):
        self.doc.create_sketch('XY', 0.0, 'DeleteSketch')
        line = self.doc.sketch_line([0.0, 0.0], [10.0, 0.0])
        self.doc.delete_entities([line['line']])
        args = self.com.log.args_for('EditDelete')
        self.assertEqual(len(args), 1)
        self.assertIn('segment.Select4', self.com.log.names())
        self.assertNotIn(line['line'], self.doc._entities)
        self.assertNotIn(line['line'] + '.start', self.doc._entities)

    # -- W1b wave B: relations --------------------------------------------
    def test_add_constraint_selects_entities_then_calls_modeldoc(self):
        self.doc.create_sketch('XY', 0.0, 'RelationSketch')
        first = self.doc.sketch_line([0.0, 0.0], [10.0, 0.0])
        second = self.doc.sketch_line([0.0, 0.0], [0.0, 10.0])
        result = self.doc.add_constraint('coincident',
                                         [first['points'][0], second['points'][0]])
        self.assertEqual(result['solidworks'], 'sgCOINCIDENT')
        self.assertEqual(self.com.log.args_for('SketchAddConstraints'), [('sgCOINCIDENT',)])
        appends = [call[1][0] for call in self.com.log.calls
                   if call[0] in ('point.Select4', 'segment.Select4')]
        self.assertEqual(appends, [False, True])
        self.assertEqual(self.com.log.args_for('ClearSelection2')[-1], (True,))

    def test_unknown_constraint_is_refused(self):
        self.doc.create_sketch('XY', 0.0, 'UnknownRelation')
        with self.assertRaises(api.SolidWorksError) as ctx:
            self.doc.add_constraint('magnetic', ['p1'])
        self.assertIn('unknown sketch constraint', str(ctx.exception))

    def test_missing_sketch_add_constraints_is_reported(self):
        self.doc.create_sketch('XY', 0.0, 'NoAddConstraints')
        setattr(self.doc.doc, 'SketchAddConstraints', None)
        with self.assertRaises(api.SolidWorksError) as ctx:
            self.doc.add_constraint('coincident', ['p1', 'p2'])
        self.assertIn('SketchAddConstraints', str(ctx.exception))

    def test_line_direction_is_inferred_from_geometry(self):
        self.doc.create_sketch('XY', 0.0, 'DirectionSketch')
        flat = self.doc.sketch_line([0.0, 0.0], [10.0, 0.05])
        upright = self.doc.sketch_line([0.0, 0.0], [0.05, 10.0])
        self.assertEqual(self.doc.constrain_line_direction(flat['line'])['constraint'],
                         'horizontal')
        self.assertEqual(self.doc.constrain_line_direction(upright['line'])['constraint'],
                         'vertical')
        self.assertEqual(self.com.log.args_for('SketchAddConstraints'),
                         [('sgHORIZONTAL',), ('sgVERTICAL',)])

    def test_line_direction_mode_overrides_geometry(self):
        self.doc.create_sketch('XY', 0.0, 'ForcedDirection')
        line = self.doc.sketch_line([0.0, 0.0], [10.0, 0.0])
        self.doc.constrain_line_direction(line['line'], 'vertical')
        self.assertEqual(self.com.log.args_for('SketchAddConstraints'), [('sgVERTICAL',)])

    def test_auto_constrain_welds_a_rounded_rectangle(self):
        self.doc.create_sketch('XY', 0.0, 'RoundedRelations')
        self.doc.sketch_rectangle_rounded([-40.0, -25.0], [40.0, 25.0], 10.0)
        result = self.doc.auto_constrain()
        flags = [call[0] for call in self.com.log.args_for('SketchAddConstraints')]
        self.assertEqual(flags.count('sgHORIZONTAL'), 2)
        self.assertEqual(flags.count('sgVERTICAL'), 2)
        self.assertEqual(flags.count('sgCOINCIDENT'), 10)
        self.assertEqual(result['count'], 14)
        self.assertEqual(result['already_related'], 0)

    # -- W1c wave C: polygons and slots -----------------------------------
    def test_inscribed_hexagon_welds_corners_and_equalises_sides(self):
        self.doc.create_sketch('XY', 0.0, 'Hexagon')
        result = self.doc.sketch_polygon([0.0, 0.0], 10.0, 6)
        self.assertEqual(len(result['lines']), 6)
        self.assertEqual(result['sides'], 6)
        # Six corners welded, five sides made equal to the first, and the centre
        # point connected to the sketch origin because it is drawn on top of it.
        flags = [call[0] for call in self.com.log.args_for('SketchAddConstraints')]
        self.assertEqual(flags.count('sgCOINCIDENT'), 7)
        self.assertEqual(flags.count('sgEQUAL'), 5)
        self.assertEqual(len(flags), 12)
        self.assertIn(result['center'], self.doc._entities)
        # First vertex sits on the X axis; six edges are one 10 mm radius apart.
        first = self.com.log.args_for('CreateLine')[0]
        self.assertAlmostEqual(first[0], 0.010, places=9)
        self.assertAlmostEqual(first[1], 0.0, places=9)

    def test_circumscribed_polygon_puts_edge_midpoint_on_the_radius(self):
        self.doc.create_sketch('XY', 0.0, 'Circumscribed')
        result = self.doc.sketch_polygon([0.0, 0.0], 10.0, 4, inscribed=False,
                                         angle_deg=0.0)
        self.assertEqual(result['sides'], 4)
        # A square's vertex radius is 10 / cos(45 deg) = 14.142 mm; the first
        # edge's midpoint on the X axis means the first vertex is at -45 deg.
        first = self.com.log.args_for('CreateLine')[0]
        expected = 10.0 / math.cos(math.pi / 4)
        self.assertAlmostEqual(first[0], expected / math.sqrt(2) / 1000.0, places=9)
        self.assertAlmostEqual(first[1], -expected / math.sqrt(2) / 1000.0, places=9)

    def test_polygon_edge_closes_and_turns_a_pentagon(self):
        self.doc.create_sketch('XY', 0.0, 'Pentagon')
        self.doc.sketch_polygon_edge([0.0, 0.0], [10.0, 0.0], 5)
        lines = self.com.log.args_for('CreateLine')
        self.assertEqual(len(lines), 5)
        # Each edge is 10 mm long, and the fifth returns to the origin.
        for line in lines:
            length = math.hypot(line[3] - line[0], line[4] - line[1])
            self.assertAlmostEqual(length, 0.010, places=9)
        self.assertAlmostEqual(lines[-1][3], 0.0, places=9)
        self.assertAlmostEqual(lines[-1][4], 0.0, places=9)

    def test_polygon_connect_welds_its_first_vertex_to_an_existing_point(self):
        self.doc.create_sketch('XY', 0.0, 'ConnectPolygon')
        self.doc.sketch_line([10.0, 10.0], [20.0, 10.0])
        connected = self.doc.sketch_polygon_edge([20.0, 10.0], [25.0, 10.0], 4)
        # Four corner welds, three equal sides, and one connect to the line end.
        self.assertEqual(len(connected['relations']), 8)
        self.assertEqual(connected['relations'][-1], 'sgCOINCIDENT')
        flags = [call[0] for call in self.com.log.args_for('SketchAddConstraints')]
        self.assertEqual(flags.count('sgCOINCIDENT'), 5)

    def test_polygon_connect_false_leaves_the_profile_unwelded(self):
        self.doc.create_sketch('XY', 0.0, 'NoConnectPolygon')
        self.doc.sketch_line([10.0, 10.0], [20.0, 10.0])
        loose = self.doc.sketch_polygon_edge([20.0, 10.0], [25.0, 10.0], 4,
                                             connect=False)
        self.assertEqual(len(loose['relations']), 7)
        flags = [call[0] for call in self.com.log.args_for('SketchAddConstraints')]
        self.assertEqual(flags.count('sgCOINCIDENT'), 4)

    def test_polygon_refuses_bad_side_counts(self):
        self.doc.create_sketch('XY', 0.0, 'BadPolygon')
        with self.assertRaises(api.SolidWorksError):
            self.doc.sketch_polygon([0.0, 0.0], 10.0, 2)
        with self.assertRaises(api.SolidWorksError):
            self.doc.sketch_polygon([0.0, 0.0], 10.0, 6.5)

    def test_straight_slot_rounds_both_ends_outward(self):
        self.doc.create_sketch('XY', 0.0, 'StraightSlot')
        result = self.doc.sketch_slot([0.0, 0.0], [20.0, 0.0], 10.0)
        self.assertEqual(len(result['curves']), 4)
        self.assertAlmostEqual(result['radius_mm'], 5.0)
        arcs = self.com.log.args_for('Create3PointArc')
        self.assertEqual(len(arcs), 2)
        # Start cap: through (0, 0) - x * 5; end cap: through (20, 0) + x * 5.
        self.assertAlmostEqual(arcs[0][6], -0.005, places=9)
        self.assertAlmostEqual(arcs[0][7], 0.0, places=9)
        self.assertAlmostEqual(arcs[1][6], 0.025, places=9)
        self.assertAlmostEqual(arcs[1][7], 0.0, places=9)
        flags = [call[0] for call in self.com.log.args_for('SketchAddConstraints')]
        # Four corner welds, four tangencies, the midpoint relation, and the
        # centre line's start welded to the origin it is drawn on.
        self.assertEqual(flags.count('sgCOINCIDENT'), 5)
        self.assertEqual(flags.count('sgTANGENT'), 4)
        self.assertEqual(flags.count('sgMIDPOINT'), 1)
        # Tangency is applied to the curves that meet, not to their end points:
        # four tangent pairs (two curve picks each) plus the centre line.
        segment_picks = [call for call in self.com.log.calls
                         if call[0] == 'segment.Select4']
        point_picks = [call for call in self.com.log.calls
                       if call[0] == 'point.Select4']
        self.assertEqual(len(segment_picks), 9)
        self.assertEqual(len(point_picks), 11)

    def test_slot_overall_insets_its_arc_centres_by_half_the_width(self):
        self.doc.create_sketch('XY', 0.0, 'OverallSlot')
        self.doc.sketch_slot_overall([0.0, 0.0], [30.0, 0.0], 10.0)
        arcs = self.com.log.args_for('Create3PointArc')
        # Start cap start point (5, -5), end cap start point (25, 5) in metres.
        self.assertAlmostEqual(arcs[0][0], 0.005, places=9)
        self.assertAlmostEqual(arcs[0][1], -0.005, places=9)
        self.assertAlmostEqual(arcs[1][0], 0.025, places=9)
        self.assertAlmostEqual(arcs[1][1], 0.005, places=9)

    def test_curved_slot_builds_outer_and_inner_arcs_about_the_centreline(self):
        self.doc.create_sketch('XY', 0.0, 'ArcSlot')
        result = self.doc.sketch_slot_arc_center(
            [0.0, 0.0], [20.0, 0.0], sweep=90.0, width_mm=6.0
        )
        self.assertAlmostEqual(result['centreline_radius_mm'], 20.0)
        self.assertAlmostEqual(result['sweep_deg'], 90.0)
        arcs = self.com.log.args_for('Create3PointArc')
        # outer (23, 0) -> (0, 23), end cap, inner (0, 17) -> (17, 0), start cap
        self.assertAlmostEqual(arcs[0][0], 0.023, places=9)
        self.assertAlmostEqual(arcs[0][1], 0.0, places=9)
        self.assertAlmostEqual(arcs[0][3], 0.0, places=9)
        self.assertAlmostEqual(arcs[0][4], 0.023, places=9)
        self.assertAlmostEqual(arcs[2][0], 0.0, places=9)
        self.assertAlmostEqual(arcs[2][1], 0.017, places=9)
        self.assertAlmostEqual(arcs[2][3], 0.017, places=9)
        self.assertAlmostEqual(arcs[2][4], 0.0, places=9)
        # The construction centre arc is the fifth one, through (20*cos45, 20*sin45).
        self.assertEqual(len(arcs), 5)
        self.assertAlmostEqual(arcs[4][6], 0.020 / math.sqrt(2), places=9)

    def test_curved_slot_refuses_a_width_wider_than_its_arc(self):
        self.doc.create_sketch('XY', 0.0, 'TooWideSlot')
        with self.assertRaises(api.SolidWorksError):
            self.doc.sketch_slot_arc_center([0.0, 0.0], [5.0, 0.0], sweep=90.0,
                                            width_mm=12.0)

    def test_slot_refuses_coincident_centres(self):
        self.doc.create_sketch('XY', 0.0, 'ZeroSlot')
        with self.assertRaises(api.SolidWorksError):
            self.doc.sketch_slot([1.0, 1.0], [1.0, 1.0], 5.0)


# ---------------------------------------------------------------------------
# Translator tests
# ---------------------------------------------------------------------------


class RecordingModeller:
    def __init__(self):
        self.calls = []
        self.sketches = 0

    def create_sketch(self, plane, offset, name):
        self.calls.append(('create_sketch', plane, offset, name))
        self.sketches += 1
        return {'sketch': name, 'plane': plane, 'offset_mm': offset}

    def sketch_rectangle(self, p0, p1, centered=False):
        self.calls.append(('sketch_rectangle', p0, p1, centered))
        return {
            'lines': ['l1', 'l2', 'l3', 'l4'],
            'points': ['p1', 'p2', 'p3', 'p4'],
            'sides': {'bottom': 'l1', 'right': 'l2', 'top': 'l3', 'left': 'l4'},
            'corners': {'bottom_left': 'p1', 'bottom_right': 'p2',
                        'top_right': 'p3', 'top_left': 'p4'},
        }

    def sketch_line(self, p0, p1, construction=False):
        self.calls.append(('sketch_line', p0, p1, construction))
        return {'line': 'l1', 'points': ['l1.start', 'l1.end']}

    def sketch_circle(self, center, radius):
        self.calls.append(('sketch_circle', center, radius))
        return {'circle': 'c1', 'center': 'c1.center'}

    def sketch_point(self, point):
        self.calls.append(('sketch_point', point))
        return {'point': 'p1'}

    def sketch_arc_center(self, center, start, end=None, sweep=None, clockwise=False,
                          construction=False):
        self.calls.append(('sketch_arc_center', center, start, end, sweep, clockwise,
                           construction))
        return {'arc': 'a1', 'points': ['a1.center', 'a1.start', 'a1.end'],
                'radius_mm': 10.0, 'sweep_deg': 90.0 if sweep is None else sweep}

    def sketch_arc_three_point(self, start, end, through, construction=False):
        self.calls.append(('sketch_arc_three_point', start, end, through, construction))
        return {'arc': 'a1', 'points': ['a1.center', 'a1.start', 'a1.end'],
                'radius_mm': 12.5}

    def sketch_circle_two_point(self, p0, p1, construction=False):
        self.calls.append(('sketch_circle_two_point', p0, p1, construction))
        return {'circle': 'c1', 'center': 'c1.center', 'radius_mm': 5.0}

    def sketch_circle_three_point(self, p0, p1, p2, construction=False):
        self.calls.append(('sketch_circle_three_point', p0, p1, p2, construction))
        return {'circle': 'c1', 'center': 'c1.center', 'radius_mm': 5.0}

    def sketch_rectangle_three_point(self, p0, p1, p2, construction=False):
        self.calls.append(('sketch_rectangle_three_point', p0, p1, p2, construction))
        return {
            'lines': ['l1', 'l2', 'l3', 'l4'],
            'points': ['p1', 'p2', 'p3', 'p4'],
            'sides': {'bottom': 'l1', 'right': 'l2', 'top': 'l3', 'left': 'l4'},
            'corners': {'bottom_left': 'p1', 'bottom_right': 'p2',
                        'top_right': 'p3', 'top_left': 'p4'},
        }

    def sketch_rectangle_rounded(self, p0, p1, radius, construction=False):
        self.calls.append(('sketch_rectangle_rounded', p0, p1, radius, construction))
        return {
            'lines': ['l1', 'l2', 'l3', 'l4'],
            'points': ['p1', 'p2'],
            'sides': {'bottom': 'l1', 'right': 'l2', 'top': 'l3', 'left': 'l4'},
            'arcs': {'bottom_left': 'a1', 'bottom_right': 'a2',
                     'top_right': 'a3', 'top_left': 'a4'},
            'diagonal': 'l5',
            'centre': 'p5',
            'radius_mm': radius,
        }

    def sketch_ellipse(self, center, major, minor=None, minor_radius=None, axes=True,
                       construction=False):
        self.calls.append(('sketch_ellipse', center, major, minor, minor_radius, axes,
                           construction))
        return {'ellipse': 'e1', 'curves': ['e1', 'l1', 'l2'], 'points': ['p1'],
                'center': 'p1', 'major_radius_mm': 20.0, 'minor_radius_mm': 10.0}

    def sketch_mirror(self, entity_ids, line=None, x=False, y=False, axis=None):
        self.calls.append(('sketch_mirror', list(entity_ids), line, x, y, axis))
        return {
            'created': {
                'curves': ['l2'],
                'points': ['p2', 'p3'],
                'constraints': ['sgSYMMETRIC', 'sgSYMMETRIC'],
            },
            'source': list(entity_ids),
        }

    def sketch_pattern_rectangular(self, entity_ids, count, spacing_mm, count2=1, spacing2_mm=0.0,
                                   dir1=None, dir2=None, alignment='right', alignment2='right',
                                   reversed1=False, reversed2=False):
        self.calls.append(('sketch_pattern_rectangular', list(entity_ids), count, spacing_mm, count2, spacing2_mm,
                           dir1, dir2, alignment, alignment2, reversed1, reversed2))
        return {
            'created': {'curves': ['c2', 'c3'], 'points': ['p2', 'p3'], 'constraints': []},
            'instances': count * count2,
            'source': list(entity_ids),
        }

    def sketch_pattern_circular(self, entity_ids, center, count, angle_deg=360.0,
                                alignment='right', reversed_dir=False):
        self.calls.append(('sketch_pattern_circular', list(entity_ids), center, count, angle_deg, alignment, reversed_dir))
        return {
            'created': {'curves': ['l2', 'l3'], 'points': ['p2', 'p3'], 'constraints': []},
            'instances': count,
            'center': [float(center[0]), float(center[1])],
            'source': list(entity_ids),
        }

    def sketch_move(self, entity_ids, dx=0.0, dy=0.0, angle_deg=0.0, center=None, copy=False, scale=1.0):
        self.calls.append(('sketch_move', list(entity_ids), dx, dy, angle_deg, center, copy, scale))
        return {
            'created': {'curves': ['l9'], 'points': ['p9']},
            'deleted': [] if copy else list(entity_ids),
            'copy': bool(copy),
            'source': list(entity_ids),
        }

    def sketch_status(self):
        self.calls.append(('sketch_status',))
        return {'sketch': 'Sketch1', 'fully_constrained': True, 'constrained_status': 0, 'dof': 0, 'segments': 1, 'errors': []}


    def sketch_polygon(self, center, radius, sides, inscribed=True, angle_deg=0.0,
                       construction=False, connect=True):
        self.calls.append(('sketch_polygon', center, radius, sides, inscribed,
                           angle_deg, construction, connect))
        return {'polygon': ['pg1', 'pg2', 'pg3'], 'lines': ['pg1', 'pg2', 'pg3'],
                'points': ['p1', 'p2', 'p3', 'p4', 'p5', 'p6', 'c1'],
                'vertices': ['p1', 'p3', 'p5'], 'center': 'c1',
                'relations': ['sgCOINCIDENT'] * 3 + ['sgEQUAL'] * 2, 'sides': sides,
                'radius_mm': radius}

    def sketch_polygon_edge(self, p0, p1, sides, construction=False, connect=True):
        self.calls.append(('sketch_polygon_edge', p0, p1, sides, construction, connect))
        return {'polygon': ['pg1', 'pg2', 'pg3'], 'lines': ['pg1', 'pg2', 'pg3'],
                'points': ['p1', 'p2', 'p3', 'p4', 'p5', 'p6'],
                'vertices': ['p1', 'p3', 'p5'],
                'relations': ['sgCOINCIDENT'] * 3 + ['sgEQUAL'] * 2, 'sides': sides,
                'edge_length_mm': 10.0}

    def sketch_slot(self, p0, p1, width, construction=False, connect=True):
        self.calls.append(('sketch_slot', p0, p1, width, construction, connect))
        return {'curves': ['a1', 'l1', 'a2', 'l2'], 'points': ['p1', 'p2', 'p3', 'p4'],
                'constraints': ['sgCOINCIDENT'] * 4 + ['sgTANGENT'] * 4 + ['sgMIDPOINT'],
                'centre_line': 'l3', 'middle': 'p5', 'radius_mm': width / 2.0}

    def sketch_slot_overall(self, p0, p1, width, construction=False, connect=True):
        self.calls.append(('sketch_slot_overall', p0, p1, width, construction, connect))
        return self.sketch_slot(p0, p1, width, construction, connect)

    def sketch_slot_center_point(self, center, end, width, construction=False,
                                 connect=True):
        self.calls.append(('sketch_slot_center_point', center, end, width, construction,
                           connect))
        return self.sketch_slot(center, end, width, construction, connect)

    def sketch_slot_arc_three_point(self, start, through, end, width, construction=False,
                                    connect=True):
        self.calls.append(('sketch_slot_arc_three_point', start, through, end, width,
                           construction, connect))
        return {'curves': ['a1', 'a2', 'a3', 'a4'], 'points': ['p1', 'p2', 'p3', 'p4'],
                'constraints': ['sgCOINCIDENT'] * 4 + ['sgTANGENT'] * 4 + ['sgMIDPOINT'],
                'centre_arc': 'a5', 'middle': 'p5', 'radius_mm': width / 2.0,
                'centreline_radius_mm': 20.0, 'sweep_deg': 90.0}

    def sketch_slot_arc_center(self, center, start, end=None, sweep=None, width_mm=0.0,
                               construction=False, connect=True):
        self.calls.append(('sketch_slot_arc_center', center, start, end, sweep, width_mm,
                           construction, connect))
        return {'curves': ['a1', 'a2', 'a3', 'a4'], 'points': ['p1', 'p2', 'p3', 'p4'],
                'constraints': ['sgCOINCIDENT'] * 4 + ['sgTANGENT'] * 4 + ['sgMIDPOINT'],
                'centre_arc': 'a5', 'middle': 'p5', 'radius_mm': width_mm / 2.0,
                'centreline_radius_mm': 20.0, 'sweep_deg': sweep or 90.0}

    def set_construction(self, curves, value=None):
        self.calls.append(('set_construction', tuple(curves), value))
        return {'curves': list(curves), 'construction': True if value is None else value}

    def set_centerline(self, curves, value=None):
        self.calls.append(('set_centerline', tuple(curves), value))
        return {'curves': list(curves), 'centerline': True if value is None else value}

    def delete_entities(self, entities):
        self.calls.append(('delete_entities', tuple(entities)))
        return {'deleted': list(entities)}

    def add_constraint(self, kind, entities):
        self.calls.append(('add_constraint', kind, tuple(entities)))
        return {'constraint': kind, 'solidworks': api.SW_CONSTRAINT_FLAGS[kind],
                'entities': list(entities)}

    def constrain_line_direction(self, line_id, mode=None):
        self.calls.append(('constrain_line_direction', line_id, mode))
        kind = mode or 'horizontal'
        return {'constraint': kind, 'solidworks': api.SW_CONSTRAINT_FLAGS[kind],
                'entities': [line_id]}

    def auto_constrain(self, tolerance, angle_tolerance):
        self.calls.append(('auto_constrain', tolerance, angle_tolerance))
        return {'constraints': [], 'count': 0, 'already_related': 0,
                'fully_constrained': True, 'constrained_status': 3}

    def add_dimension(self, entities, kind, value, label=''):
        self.calls.append(('add_dimension', tuple(entities), kind, value, label))
        return {'dimension': label, 'type': kind, 'value': value}

    def set_dimension(self, label, value):
        self.calls.append(('set_dimension', label, value))
        return {'dimension': label, 'value': value}

    def finish_sketch(self):
        self.calls.append(('finish_sketch',))
        return {'sketch': 'Sketch1', 'fully_constrained': True, 'dof': 0}

    def sketch_status(self):
        return {'sketch': 'Sketch1', 'fully_constrained': True, 'dof': 0}

    def extrude(self, distance, operation, direction, through_all, name):
        self.calls.append(('extrude', distance, operation, direction, through_all, name))
        return {'feature': name, 'operation': operation, 'distance_mm': distance}

    def fillet(self, edges, radius, name):
        self.calls.append(('fillet', edges, radius, name))
        return {'feature': name, 'radius_mm': radius, 'edges': len(edges)}

    def chamfer(self, edges, distance, name):
        self.calls.append(('chamfer', edges, distance, name))
        return {'feature': name, 'distance_mm': distance, 'edges': len(edges)}

    def revolve(self, angle_deg, operation='new', direction='positive', axis=None, name='Revolve'):
        self.calls.append(('revolve', angle_deg, operation, direction, axis, name))
        return {'feature': name, 'angle_deg': angle_deg, 'operation': operation, 'axis': axis}

    def mirror_features(self, plane, features=None, bodies=None, name='Mirror'):
        self.calls.append(('mirror_features', plane, features, bodies, name))
        return {'feature': name, 'plane': plane, 'features': list(features or []), 'bodies': list(bodies or [])}

    def combine(self, operation, bodies=None, name='Combine'):
        self.calls.append(('combine', operation, bodies, name))
        return {'feature': name, 'operation': operation, 'bodies': list(bodies) if bodies else None}

    def pattern_linear(self, features, direction, spacing_mm, count, direction2=None, spacing2_mm=0.0, count2=1, name='LinearPattern'):
        self.calls.append(('pattern_linear', features, direction, spacing_mm, count, direction2, spacing2_mm, count2, name))
        return {'feature': name, 'features': list(features), 'count1': count, 'spacing1_mm': spacing_mm}

    def pattern_circular(self, features, axis, count, angle_deg=360.0, name='CircularPattern'):
        self.calls.append(('pattern_circular', features, axis, count, angle_deg, name))
        return {'feature': name, 'features': list(features), 'count': count, 'angle_deg': angle_deg}

    def create_plane_offset(self, base_plane, offset_mm, name='Plane', reverse=False):
        self.calls.append(('create_plane_offset', base_plane, offset_mm, name, reverse))
        return {'feature': name, 'plane': base_plane, 'offset_mm': offset_mm}

    def create_axis(self, point1, point2, name='Axis'):
        self.calls.append(('create_axis', point1, point2, name))
        return {'feature': name, 'point1_mm': list(point1), 'point2_mm': list(point2)}

    def create_point(self, point, name='Point'):
        self.calls.append(('create_point', point, name))
        return {'feature': name, 'point_mm': list(point)}


class TranslatorTests(unittest.TestCase):
    def setUp(self):
        self.modeller = RecordingModeller()
        self.context = commands.CommandContext(self.modeller)

    def run_command(self, command_id, params):
        return commands.execute_step(self.context, command_id, params)

    def test_parametric_plate_uses_millimetres(self):
        self.run_command('parameters.add', {'name': 'L', 'expression': '80 mm'})
        self.run_command('parameters.add', {'name': 'W', 'expression': '50 mm'})
        self.run_command('parameters.add', {'name': 'T', 'expression': '6 mm'})
        self.run_command('sketch.create', {'plane': 'XY', 'name': 'PlateSketch'})
        self.run_command('sketch.draw.dimensioned', {
            'command': 'sketch.rectangle.center',
            'params': {'center': [0, 0], 'corner': [40, 25]},
            'dimensions': {'width': 'L', 'height': 'W'},
        })
        self.run_command('sketch.finish', {})
        result = self.run_command('solid.extrude', {'distance': 'T', 'name': 'Plate'})
        self.assertEqual(result['feature'], 'Plate')
        extrude = [call for call in self.modeller.calls if call[0] == 'extrude'][0]
        self.assertEqual(extrude[1], 6.0)
        self.assertEqual(extrude[2], 'new')

        # width and height dimensions are driven by L and W, in mm
        dimensions = [call for call in self.modeller.calls if call[0] == 'add_dimension']
        self.assertEqual(len(dimensions), 2)
        self.assertEqual(dimensions[0][2], 'distance')
        self.assertEqual(dimensions[0][3], 80.0)
        self.assertEqual(dimensions[1][3], 50.0)

    def test_parameter_change_redrives_bound_dimensions(self):
        self.run_command('parameters.add', {'name': 'L', 'expression': '80 mm'})
        self.context.modeller = self.modeller
        self.context.bind_dimension('D1', 'L', 'length')
        changed = self.run_command('parameters.change', {'name': 'L', 'value': '120 mm'})
        self.assertEqual(changed['value'], 120.0)
        set_calls = [call for call in self.modeller.calls if call[0] == 'set_dimension']
        self.assertEqual(set_calls[-1][1:], ('D1', 120.0))

    def test_sketch_dimension_can_be_angular(self):
        self.run_command('parameters.add', {'name': 'A', 'expression': '30 deg', 'unit': 'deg'})
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.line', {'p0': [0, 0], 'p1': [10, 0]})
        result = self.run_command('sketch.dimension', {
            'entities': ['l1'], 'type': 'angle', 'value': 'A',
        })
        self.assertEqual(result['value'], 30.0)

    def test_revolve_command_translates(self):
        self.run_command('sketch.create', {'plane': 'XY', 'name': 'Rev'})
        self.run_command('sketch.circle.center', {'center': [10, 0], 'radius': 2})
        self.run_command('sketch.finish', {})
        result = self.run_command('solid.revolve', {'angle': 360, 'axis': 'Y-Axis', 'name': 'Rev1'})
        self.assertEqual(result['feature'], 'Rev1')
        call = [c for c in self.modeller.calls if c[0] == 'revolve'][0]
        self.assertEqual(call[1], 360.0)
        self.assertEqual(call[4], 'Y-Axis')

    def test_mirror_command_translates(self):
        result = self.run_command('solid.mirror', {'plane': 'YZ', 'features': ['Extrude1'], 'name': 'Mir'})
        self.assertEqual(result['feature'], 'Mir')
        call = [c for c in self.modeller.calls if c[0] == 'mirror_features'][0]
        self.assertEqual(call[1], 'YZ')
        self.assertEqual(call[2], ['Extrude1'])

    def test_combine_command_translates(self):
        result = self.run_command('solid.combine', {'operation': 'intersect', 'bodies': ['Body1', 'Body2'], 'name': 'Int'})
        self.assertEqual(result['operation'], 'intersect')
        call = [c for c in self.modeller.calls if c[0] == 'combine'][0]
        self.assertEqual(call[1], 'intersect')

    def test_pattern_rectangular_translates(self):
        result = self.run_command('solid.pattern.rectangular', {
            'features': ['Hole'], 'dir1': 'X-Axis', 'count1': 2, 'spacing1': 10,
            'dir2': 'Y-Axis', 'count2': 3, 'spacing2': 5, 'name': 'Pat'
        })
        self.assertEqual(result['feature'], 'Pat')
        call = [c for c in self.modeller.calls if c[0] == 'pattern_linear'][0]
        self.assertEqual(call[1], ['Hole'])
        self.assertEqual(call[2], 'X-Axis')
        self.assertEqual(call[4], 2)

    def test_pattern_rectangular_accepts_axis_aligned_vectors(self):
        result = self.run_command('solid.pattern.rectangular', {
            'features': ['Hole'], 'dir1': [-1, 0, 0], 'count1': 2, 'spacing1': 10,
            'dir2': [0, 1, 0], 'count2': 2, 'spacing2': 5, 'name': 'Pat2'
        })
        self.assertEqual(result['feature'], 'Pat2')
        call = [c for c in self.modeller.calls if c[0] == 'pattern_linear'][-1]
        self.assertEqual(call[2], 'X-Axis')
        self.assertEqual(call[3], -10.0)  # negative dir flips spacing sign
        self.assertEqual(call[5], 'Y-Axis')
        self.assertEqual(call[6], 5.0)

    def test_pattern_circular_translates(self):
        result = self.run_command('solid.pattern.circular', {
            'features': ['Cut1'], 'axis': 'Z-Axis', 'count': 6, 'angle': 360, 'name': 'CPat'
        })
        self.assertEqual(result['feature'], 'CPat')
        call = [c for c in self.modeller.calls if c[0] == 'pattern_circular'][0]
        self.assertEqual(call[2], 'Z-Axis')
        self.assertEqual(call[3], 6)

    def test_construct_commands_translate(self):
        p = self.run_command('construct.plane.offset', {'plane': 'XY', 'offset': 10, 'name': 'P1'})
        self.assertEqual(p['feature'], 'P1')
        a = self.run_command('construct.axis.points', {'point1': [0,0,0], 'point2': [0,0,10], 'name': 'A1'})
        self.assertEqual(a['feature'], 'A1')
        pt = self.run_command('construct.point', {'point': [1,2,3], 'name': 'Pt1'})
        self.assertEqual(pt['point_mm'], [1.0,2.0,3.0])

    def test_unsupported_command_is_explicit_and_review_required(self):
        with self.assertRaises(commands.UnsupportedCommand) as ctx:
            self.run_command('solid.boundary_fill', {})
        self.assertTrue(ctx.exception.review_required)
        self.assertIn('not supported by the SolidWorks backend', str(ctx.exception))

    def test_freeform_is_declared_unsupported(self):
        with self.assertRaises(commands.UnsupportedCommand) as ctx:
            self.run_command('form.surface', {})
        self.assertIn('freeform is not supported by the SolidWorks backend', str(ctx.exception))

    def test_unknown_command_is_not_review_required(self):
        with self.assertRaises(commands.UnknownCommand):
            self.run_command('solid.not_a_command', {})

    def test_capabilities_manifest_covers_the_registry(self):
        manifest = commands.capabilities('2026')
        self.assertEqual(manifest['kernel'], 'solidworks')
        self.assertEqual(manifest['solidworks_version'], '2026')
        self.assertEqual(set(manifest['commands']), set(commands.supported_command_ids()))
        self.assertEqual(manifest['fingerprint'], commands.manifest_fingerprint())
        self.assertEqual(len(manifest['fingerprint']), 16)
        for payload in manifest['commands'].values():
            self.assertIn(payload['tier'], ('cheap', 'medium', 'expensive'))
            self.assertTrue(payload['description'])
        self.assertEqual(manifest['commands']['solid.fillet']['needs'], ['edge_pick'])
        self.assertIn('freeform', manifest['unsupported']['form.surface'])
        self.assertIsNone(commands._unsupported_reason('sketch.circle.center'))

    def test_through_all_extrude_needs_no_distance(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.circle.center', {'center': [0, 0], 'diameter': 5})
        self.run_command('sketch.finish', {})
        result = self.run_command('solid.extrude', {'through_all': True, 'operation': 'cut'})
        self.assertEqual(result['through_all'], True)
        self.assertEqual(result['operation'], 'cut')

    def test_fillet_and_chamfer_use_world_points(self):
        self.run_command('solid.fillet', {'edges': [[20, 15, 20]], 'radius': 5})
        self.run_command('solid.chamfer', {'edges': [[20, 15, 20]], 'distance': 1})
        fillet = [call for call in self.modeller.calls if call[0] == 'fillet'][0]
        chamfer = [call for call in self.modeller.calls if call[0] == 'chamfer'][0]
        self.assertEqual(fillet[2], 5.0)
        self.assertEqual(chamfer[2], 1.0)

    # -- W1 wave A: sketch geometry ---------------------------------------
    def test_arc_from_centre_and_sweep(self):
        self.run_command('parameters.add', {'name': 'A', 'expression': '90 deg',
                                            'unit': 'deg'})
        self.run_command('sketch.create', {'plane': 'XY'})
        result = self.run_command('sketch.arc.center_point', {
            'center': [0, 0], 'start': [10, 0], 'sweep': 'A',
        })
        call = [c for c in self.modeller.calls if c[0] == 'sketch_arc_center'][0]
        self.assertEqual(call[1], [0, 0])
        self.assertEqual(call[2], [10, 0])
        self.assertIsNone(call[3])
        self.assertEqual(call[4], 90.0)
        self.assertFalse(call[5])
        self.assertEqual(result['created']['curves'], ['a1'])
        self.assertEqual(result['sweep_deg'], 90.0)

    def test_arc_needs_end_or_sweep(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.arc.center_point', {'center': [0, 0],
                                                          'start': [10, 0]})

    def test_arc_three_point_and_circles_pass_points_through(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.arc.three_point', {
            'start': [10, 0], 'end': [0, 10], 'through': [7.07, 7.07],
        })
        self.run_command('sketch.circle.two_point', {'p0': [-5, 0], 'p1': [5, 0]})
        self.run_command('sketch.circle.three_point', {
            'p0': [0, 5], 'p1': [5, 0], 'p2': [0, -5],
        })
        three_point_arc = [c for c in self.modeller.calls
                           if c[0] == 'sketch_arc_three_point'][0]
        two_point_circle = [c for c in self.modeller.calls
                            if c[0] == 'sketch_circle_two_point'][0]
        three_point_circle = [c for c in self.modeller.calls
                              if c[0] == 'sketch_circle_three_point'][0]
        self.assertEqual(three_point_arc[3], [7.07, 7.07])
        self.assertEqual(two_point_circle[1:3], ([-5, 0], [5, 0]))
        self.assertEqual(three_point_circle[3], [0, -5])

    def test_rounded_rectangle_resolves_radius_in_mm(self):
        self.run_command('parameters.add', {'name': 'R', 'expression': '2.5 mm'})
        self.run_command('sketch.create', {'plane': 'XY'})
        result = self.run_command('sketch.rectangle.rounded', {
            'p0': [-20, -10], 'p1': [20, 10], 'radius': 'R',
        })
        call = [c for c in self.modeller.calls if c[0] == 'sketch_rectangle_rounded'][0]
        self.assertEqual(call[3], 2.5)
        self.assertEqual(len(result['created']['curves']), 8)

    def test_ellipse_needs_minor_input(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.ellipse', {'center': [0, 0], 'major': [20, 0]})
        self.run_command('sketch.ellipse', {
            'center': [0, 0], 'major': [20, 0], 'minor_radius': '10 mm',
        })
        call = [c for c in self.modeller.calls if c[0] == 'sketch_ellipse'][0]
        self.assertEqual(call[4], 10.0)

    def test_construction_centerline_and_delete(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.construction', {'curves': 'l1'})
        self.run_command('sketch.centerline', {'curves': ['l2'], 'value': True})
        self.run_command('sketch.delete', {'entities': ['l3']})
        construction = [c for c in self.modeller.calls if c[0] == 'set_construction'][0]
        centerline = [c for c in self.modeller.calls if c[0] == 'set_centerline'][0]
        deleted = [c for c in self.modeller.calls if c[0] == 'delete_entities'][0]
        self.assertEqual(construction[1], ('l1',))
        self.assertIsNone(construction[2])
        self.assertEqual(centerline[1:], (('l2',), True))
        self.assertEqual(deleted[1], ('l3',))

    def test_sketch_delete_requires_entities(self):
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.delete', {'entities': []})

    # -- W1b wave B: relations --------------------------------------------
    def test_horizontal_vertical_line_and_points(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.constraint.horizontal_vertical', {'line': 'l1'})
        self.run_command('sketch.constraint.horizontal_vertical',
                         {'line': 'l2', 'mode': 'vertical'})
        result = self.run_command('sketch.constraint.horizontal_vertical',
                                  {'points': ['p1', 'p2'], 'mode': 'vertical'})
        direction = [call for call in self.modeller.calls
                     if call[0] == 'constrain_line_direction']
        points = [call for call in self.modeller.calls if call[0] == 'add_constraint'][-1]
        self.assertEqual(direction[0][1:], ('l1', None))
        self.assertEqual(direction[1][1:], ('l2', 'vertical'))
        self.assertEqual(points[1:], ('vertical', ('p1', 'p2')))
        self.assertEqual(result['constraint'], 'vertical')

    def test_horizontal_vertical_rejects_a_bad_mode(self):
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.constraint.horizontal_vertical',
                             {'line': 'l1', 'mode': 'diagonal'})

    def test_pair_relations_select_both_entities(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        for command_id, kind in (('sketch.constraint.coincident', 'coincident'),
                                 ('sketch.constraint.tangent', 'tangent'),
                                 ('sketch.constraint.parallel', 'parallel'),
                                 ('sketch.constraint.perpendicular', 'perpendicular'),
                                 ('sketch.constraint.concentric', 'concentric'),
                                 ('sketch.constraint.collinear', 'collinear'),
                                 ('sketch.constraint.midpoint', 'midpoint')):
            result = self.run_command(command_id, {'a': 'p1', 'b': 'l1'})
            self.assertEqual(result['created']['constraints'],
                             [api.SW_CONSTRAINT_FLAGS[kind]])
        calls = [call for call in self.modeller.calls if call[0] == 'add_constraint']
        self.assertEqual([call[1] for call in calls],
                         ['coincident', 'tangent', 'parallel', 'perpendicular',
                          'concentric', 'collinear', 'midpoint'])
        for call in calls:
            self.assertEqual(call[2], ('p1', 'l1'))

    def test_pair_relation_needs_both_ids(self):
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.constraint.coincident', {'a': 'p1'})

    def test_midpoint_accepts_point_and_line_names(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.constraint.midpoint', {'point': 'p1', 'line': 'l1'})
        call = [c for c in self.modeller.calls if c[0] == 'add_constraint'][0]
        self.assertEqual(call[2], ('p1', 'l1'))

    def test_symmetry_selects_a_b_then_the_line(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.constraint.symmetry', {'a': 'l1', 'b': 'l2', 'line': 'l3'})
        call = [c for c in self.modeller.calls if c[0] == 'add_constraint'][0]
        self.assertEqual(call[1], 'symmetry')
        self.assertEqual(call[2], ('l1', 'l2', 'l3'))

    def test_equal_chains_each_curve_to_the_first(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        result = self.run_command('sketch.constraint.equal',
                                  {'curves': ['l1', 'l2', 'l3']})
        calls = [c for c in self.modeller.calls if c[0] == 'add_constraint']
        self.assertEqual([call[2] for call in calls],
                         [('l1', 'l2'), ('l1', 'l3')])
        self.assertEqual(result['entities'], ['l1', 'l2', 'l1', 'l3'])

    def test_fix_adds_but_refuses_to_unfix(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.constraint.fix', {'entities': ['p1', 'l1']})
        calls = [c for c in self.modeller.calls if c[0] == 'add_constraint']
        self.assertEqual([call[2] for call in calls], [('p1',), ('l1',)])
        with self.assertRaises(commands.CommandError) as ctx:
            self.run_command('sketch.constraint.fix', {'entity': 'p1', 'fixed': False})
        self.assertTrue(ctx.exception.review_required)

    def test_auto_constrain_requires_dimensions_false(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        with self.assertRaises(commands.CommandError) as ctx:
            self.run_command('sketch.auto_constrain', {})
        self.assertTrue(ctx.exception.review_required)
        result = self.run_command('sketch.auto_constrain',
                                  {'tolerance': '0.02 mm', 'angle_tolerance': '2 deg',
                                   'dimensions': False})
        call = [c for c in self.modeller.calls if c[0] == 'auto_constrain'][0]
        self.assertAlmostEqual(call[1], 0.02)
        self.assertAlmostEqual(call[2], 2.0)
        self.assertTrue(result['fully_constrained'])

    # -- W1c wave C: polygons and slots -----------------------------------
    def test_polygon_commands_resolve_expressions_and_report_created(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('parameters.add', {'name': 'R', 'expression': '12 mm'})
        result = self.run_command('sketch.polygon.inscribed',
                                  {'center': [0, 0], 'radius': 'R', 'sides': 6,
                                   'angle': '30 deg'})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_polygon'][0]
        self.assertEqual(call[2], 12.0)
        self.assertEqual(call[3], 6)
        self.assertTrue(call[4])
        self.assertAlmostEqual(call[5], 30.0)
        self.assertFalse(call[6])
        self.assertTrue(call[7])
        self.assertEqual(result['created']['curves'], ['pg1', 'pg2', 'pg3'])
        self.assertEqual(result['created']['constraints'],
                         ['sgCOINCIDENT'] * 3 + ['sgEQUAL'] * 2)
        self.assertEqual(result['center'], 'c1')

        circumscribed = self.run_command('sketch.polygon.circumscribed',
                                         {'center': [0, 0], 'radius': 12, 'sides': 4})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_polygon'][-1]
        self.assertFalse(call[4])
        self.assertEqual(circumscribed['center'], 'c1')

    def test_polygon_edge_needs_both_ends(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.polygon.edge', {'p0': [0, 0], 'sides': 5})

    def test_polygon_edge_forwards_connect(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.run_command('sketch.polygon.edge',
                         {'p0': [10, 10], 'p1': [20, 10], 'sides': 5,
                          'connect': False})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_polygon_edge'][-1]
        self.assertFalse(call[4])
        self.assertFalse(call[5])

    def test_slot_commands_report_the_centre_line_or_arc(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        straight = self.run_command('sketch.slot.center_to_center',
                                    {'p0': [0, 0], 'p1': [20, 0], 'width': '10 mm'})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_slot'][0]
        self.assertEqual(call[3], 10.0)
        self.assertFalse(call[4])
        self.assertTrue(call[5])
        self.assertEqual(straight['centre_line'], 'l3')
        self.assertEqual(straight['middle'], 'p5')
        self.assertEqual(straight['created']['curves'], ['a1', 'l1', 'a2', 'l2'])
        self.assertEqual(straight['created']['constraints'][-1], 'sgMIDPOINT')

        self.run_command('sketch.slot.overall',
                         {'p0': [0, 0], 'p1': [30, 0], 'width': 10, 'connect': False})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_slot_overall'][0]
        self.assertEqual(call[1:3], ([0, 0], [30, 0]))
        self.assertFalse(call[5])

        self.run_command('sketch.slot.center_point',
                         {'center': [0, 0], 'end': [10, 0], 'width': 8})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_slot_center_point'][0]
        self.assertEqual(call[1:3], ([0, 0], [10, 0]))

        curved = self.run_command('sketch.slot.arc_three_point',
                                  {'start': [20, 0], 'through': [0.0, 21.0],
                                   'end': [0, 20], 'width': 6})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_slot_arc_three_point'][0]
        self.assertEqual(call[4], 6.0)
        self.assertEqual(curved['centre_arc'], 'a5')
        self.assertEqual(curved['sweep_deg'], 90.0)

        swept = self.run_command('sketch.slot.arc_center',
                                 {'center': [0, 0], 'start': [20, 0], 'sweep': '90 deg',
                                  'width': '6 mm'})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_slot_arc_center'][0]
        self.assertAlmostEqual(call[4], 90.0)
        self.assertEqual(call[5], 6.0)
        self.assertEqual(swept['centreline_radius_mm'], 20.0)

    def test_slot_arc_center_needs_end_or_sweep(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.slot.arc_center',
                             {'center': [0, 0], 'start': [20, 0], 'width': 6})

    def test_sketch_mirror_reports_created_entities(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        result = self.run_command('sketch.mirror', {
            'entities': ['l1'],
            'x': True,
        })
        call = [c for c in self.modeller.calls if c[0] == 'sketch_mirror'][0]
        self.assertEqual(call[1], ['l1'])
        self.assertTrue(call[3])  # x flag
        self.assertEqual(result['created']['curves'], ['l2'])
        self.assertIn('source', result)

    def test_sketch_pattern_rectangular_forwards_args(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        result = self.run_command('sketch.pattern.rectangular', {
            'entities': ['c1'],
            'count': 3,
            'spacing': '10 mm',
            'count2': 2,
            'spacing2': '5 mm',
        })
        call = [c for c in self.modeller.calls if c[0] == 'sketch_pattern_rectangular'][0]
        self.assertEqual(call[1], ['c1'])
        self.assertEqual(call[2], 3)
        self.assertEqual(call[3], 10.0)
        self.assertEqual(result['instances'], 6)

    def test_sketch_pattern_circular_forwards_args(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        result = self.run_command('sketch.pattern.circular', {
            'entities': ['l1'],
            'center': [0, 0],
            'count': 4,
            'angle': 360,
        })
        call = [c for c in self.modeller.calls if c[0] == 'sketch_pattern_circular'][0]
        self.assertEqual(call[1], ['l1'])
        self.assertEqual(call[2], (0.0, 0.0))
        self.assertEqual(call[3], 4)
        self.assertEqual(result['instances'], 4)

    def test_sketch_move_and_scale_forward_args(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        moved = self.run_command('sketch.move', {
            'entities': ['l1'], 'dx': '10 mm', 'dy': 5, 'angle': '15 deg', 'scale': 2.0, 'copy': True,
        })
        call = [c for c in self.modeller.calls if c[0] == 'sketch_move'][0]
        self.assertEqual(call[1], ['l1'])
        self.assertEqual(call[2], 10.0)
        self.assertEqual(call[3], 5.0)
        self.assertAlmostEqual(call[4], 15.0)
        self.assertTrue(call[6])
        self.assertEqual(call[7], 2.0)
        self.assertTrue(moved['copy'])

        scaled = self.run_command('sketch.scale', {'entities': ['l1'], 'scale': 0.5, 'center': [0, 0]})
        call = [c for c in self.modeller.calls if c[0] == 'sketch_move'][-1]
        self.assertEqual(call[7], 0.5)
        self.assertEqual(scaled['source'], ['l1'])

    def test_sketch_solve_can_require_fully_constrained(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        ok = self.run_command('sketch.solve', {'require_fully_constrained': True})
        self.assertTrue(ok['fully_constrained'])

        self.modeller.sketch_status = lambda: {'sketch': 'Sketch1', 'fully_constrained': False, 'constrained_status': 1, 'dof': 2, 'segments': 1, 'errors': []}
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.solve', {'require_fully_constrained': True})

    def test_sketch_finish_can_require_fully_constrained(self):
        self.run_command('sketch.create', {'plane': 'XY'})
        self.modeller.sketch_status = lambda: {'sketch': 'Sketch1', 'fully_constrained': False, 'constrained_status': 1, 'dof': 2, 'segments': 1, 'errors': []}
        with self.assertRaises(commands.CommandError):
            self.run_command('sketch.finish', {'require_fully_constrained': True})



# ---------------------------------------------------------------------------
# MCP server tests
# ---------------------------------------------------------------------------


class FakeMarkedDocument(RecordingModeller):
    """Document double for the MCP server with feature-count rollback."""

    def __init__(self, fail=True):
        super().__init__()
        self.feature_total = 0
        self.rollback_to = []
        self.fail = fail

    def feature_count(self):
        return self.feature_total

    def abort_sketch(self):
        self.aborted = True

    def rollback(self, count):
        self.rollback_to.append(count)
        self.feature_total = count

    def measure(self, summary=False):
        return {
            'kernel': 'solidworks',
            'total': {'volume_mm3': 24000.0, 'body_count': 1},
            'bodies': [{'name': 'Body1', 'volume_mm3': 24000.0, 'closed': True}],
            'surfaces': [],
            'closed': True,
            'whats_wrong': 0,
        }

    def inspect(self, measure=True):
        return {'kernel': 'solidworks', 'features': [], 'bodies': [], 'surfaces': []}

    def body_topology(self, body=None, faces='all'):
        return {'bodies': []}


class FakeSession:
    def __init__(self, doc):
        self.doc = doc
        self.closed = False
        self.opened = []

    def new_part(self, template=None):
        return self.doc

    def new_assembly(self, template=None):
        return self.doc

    def open_part(self, path):
        self.opened.append(path)
        return self.doc

    def open_document(self, path):
        self.opened.append(path)
        return self.doc

    def close_document(self):
        self.closed = True

    def exit(self):
        self.closed = True


class McpServerTests(unittest.TestCase):
    def make_server(self, fail=True):
        doc = FakeMarkedDocument(fail=fail)
        return server.SolidWorksServer(session=FakeSession(doc)), doc

    def test_lifecycle_log_capture_writes_when_enabled(self):
        import tempfile
        old = server._LOG_PATH
        try:
            with tempfile.TemporaryDirectory() as td:
                log_path = str(Path(td) / 'sw_mcp.log')
                server._LOG_PATH = log_path
                srv, _ = self.make_server()
                srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                            'params': {'name': 'new_design', 'arguments': {}}})
                srv.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                            'params': {'name': 'close_design', 'arguments': {}}})
                text = Path(log_path).read_text(encoding='utf-8')
                self.assertIn('new_design', text)
                self.assertIn('close_design', text)
        finally:
            server._LOG_PATH = old


    def test_initialize_and_tools_list(self):
        srv, _ = self.make_server()
        response = srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                               'params': {'protocolVersion': '2024-11-05'}})
        self.assertEqual(response['result']['serverInfo']['name'], 'solidworks-mcp')
        tools = srv.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})['result']['tools']
        names = {tool['name'] for tool in tools}
        for required in ('batch', 'measure', 'inspect_design', 'body_topology',
                         'new_design', 'open', 'save', 'export', 'capabilities'):
            self.assertIn(required, names)

    def test_initialize_reports_capability_manifest(self):
        srv, _ = self.make_server()
        info = srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                           'params': {}})['result']['serverInfo']
        self.assertEqual(info['kernel'], 'solidworks')
        manifest = info['capabilities']
        self.assertEqual(manifest['manifest_version'], 22)
        self.assertEqual(manifest['command_count'], len(commands.supported_command_ids()))
        self.assertIn('solid.extrude', manifest['commands'])
        self.assertEqual(manifest['tiers'], ['cheap', 'medium'])
        self.assertRegex(manifest['fingerprint'], r'^[0-9a-f]{16}$')

    def test_capabilities_tool_has_params_and_unsupported(self):
        srv, _ = self.make_server()
        result = srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                             'params': {'name': 'capabilities', 'arguments': {}}})['result']
        self.assertFalse(result.get('isError', False))
        manifest = json.loads(result['content'][0]['text'])
        self.assertEqual(manifest['fingerprint'], commands.manifest_fingerprint())
        fillet = manifest['commands']['solid.fillet']
        self.assertEqual(fillet['needs'], ['edge_pick'])
        self.assertEqual(fillet['required'], ['edges', 'radius'])
        self.assertIn('freeform', manifest['unsupported']['form.surface'])
        # COM is not touched by a capability query: no document was opened.
        self.assertIsNone(srv._doc)
        self.assertIsNone(srv._context)

    def test_list_commands_carries_manifest_fingerprint(self):
        srv, _ = self.make_server()
        result = srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                             'params': {'name': 'list_commands',
                                        'arguments': {'filter': 'sketch'}}})['result']
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual(payload['kernel'], 'solidworks')
        self.assertEqual(payload['fingerprint'], commands.manifest_fingerprint())
        self.assertTrue(payload['commands'])
        for item in payload['commands']:
            self.assertTrue('sketch' in item['id'].lower() or 'sketch' in item['description'].lower())
        self.assertIn('sketch.create', {item['id'] for item in payload['commands']})

    def test_batch_rolls_back_on_unsupported_step(self):
        srv, doc = self.make_server()
        srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'new_design', 'arguments': {}}})
        result = srv.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                             'params': {'name': 'batch', 'arguments': {'commands': [
                                 {'command': 'parameters.add',
                                  'params': {'name': 'L', 'expression': '80 mm'}},
                                 {'command': 'solid.boundary_fill', 'params': {}},
                             ]}}})['result']
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['failed']['index'], 1)
        self.assertTrue(payload['failed']['review_required'])
        self.assertIn('not supported by the SolidWorks backend', payload['failed'].get('finding', ''))
        self.assertTrue(payload['rolled_back'])
        self.assertEqual(doc.rollback_to, [0])
        # The parameter added by the failed batch is rolled back with its features.
        self.assertNotIn('L', srv._context.parameters.values())

    def test_measure_tool_returns_closed_solid(self):
        srv, _ = self.make_server()
        srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'new_design', 'arguments': {}}})
        result = srv.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                             'params': {'name': 'measure', 'arguments': {}}})['result']
        self.assertFalse(result.get('isError', False))
        payload = json.loads(result['content'][0]['text'])
        self.assertTrue(payload['closed'])
        self.assertAlmostEqual(payload['total']['volume_mm3'], 24000.0)

    def test_model_tool_requires_a_design(self):
        srv, _ = self.make_server()
        result = srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                             'params': {'name': 'measure', 'arguments': {}}})['result']
        self.assertTrue(result['isError'])
        self.assertIn('no design is open', result['content'][0]['text'])

    def test_export_rejects_unsupported_format(self):
        srv, _ = self.make_server()
        srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'new_design', 'arguments': {}}})
        result = srv.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                             'params': {'name': 'export',
                                        'arguments': {'path': 'model.stl'}}})['result']
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertTrue(payload['review_required'])

    def test_save_rejects_unsupported_format(self):
        srv, _ = self.make_server()
        srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': 'new_design', 'arguments': {}}})
        result = srv.handle({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                             'params': {'name': 'save',
                                        'arguments': {'path': 'model.step'}}})['result']
        self.assertTrue(result['isError'])
        payload = json.loads(result['content'][0]['text'])
        self.assertTrue(payload['review_required'])
        self.assertIn('.sldprt', payload['finding'])
        self.assertIn('.sldasm', payload['finding'])

    def test_open_dispatches_assembly_documents(self):
        session = FakeSession(FakeMarkedDocument())
        srv = server.SolidWorksServer(session=session)
        result = srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                             'params': {'name': 'open',
                                        'arguments': {'path': 'asm.sldasm'}}})['result']
        payload = json.loads(result['content'][0]['text'])
        self.assertTrue(payload['ok'], payload)
        self.assertEqual(session.opened, ['asm.sldasm'])

    def test_skill_reference_names_supported_commands(self):
        srv, _ = self.make_server()
        result = srv.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                             'params': {'name': 'skill_reference',
                                        'arguments': {'skill': 'solidworks-modeling'}}})['result']
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual(payload['kernel'], 'solidworks')
        self.assertIn('solid.extrude', payload['supported_commands'])


class EndToEndFakeComTests(unittest.TestCase):
    """The whole stack (MCP â†’ translator â†’ adapter â†’ fake COM) without SolidWorks."""

    def setUp(self):
        self.com = FakeCom()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.session = api.SolidWorksSession(
            com=self.com, template='C:/templates/part.prtdot', timeout_s=5)
        self.srv = server.SolidWorksServer(session=self.session)

    def tearDown(self):
        self._tmp.cleanup()

    def call(self, tool, arguments=None):
        response = self.srv.handle({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': tool, 'arguments': arguments or {}},
        })
        result = response['result']
        payload = json.loads(result['content'][0]['text'])
        if result.get('isError'):
            payload['_is_error'] = True
        return payload

    def test_acceptance_box_through_mcp(self):
        self.assertTrue(self.call('new_design', {})['ok'])
        batch = self.call('batch', {'commands': [
            {'command': 'sketch.create', 'params': {'plane': 'XY', 'name': 'BoxSketch'}},
            {'command': 'sketch.rectangle.center', 'params': {'center': [0, 0], 'corner': [20, 15]}},
            {'command': 'sketch.solve', 'params': {}},
            {'command': 'sketch.finish', 'params': {}},
            {'command': 'solid.extrude', 'params': {'distance': 20, 'operation': 'new',
                                                   'name': 'Box'}},
        ]})
        self.assertTrue(batch['ok'], batch)
        extrusion = self.com.log.args_for('FeatureExtrusion3')[0]
        self.assertAlmostEqual(extrusion[5], 0.02)  # 20 mm -> 0.02 m

        measured = self.call('measure', {})
        self.assertTrue(measured['closed'])
        self.assertAlmostEqual(measured['total']['volume_mm3'], 24000.0)
        self.assertEqual(measured['total']['body_count'], 1)

        saved = self.call('save', {'path': str(self.root / 'box.sldprt')})
        self.assertTrue(saved['ok'], saved)
        self.assertTrue(saved['path'].endswith('box.sldprt'))
        self.assertEqual(saved['format'], '.sldprt')
        exported = self.call('export', {'path': str(self.root / 'box.step')})
        self.assertTrue(exported['ok'], exported)
        self.assertTrue(exported['path'].endswith('box.step'))
        self.assertEqual(exported['format'], '.step')

    def test_native_part_and_assembly_formats_through_mcp(self):
        self.assertTrue(self.call('new_design', {})['ok'])
        part_copy = self.call('export', {'path': str(self.root / 'part-copy.sldprt')})
        self.assertTrue(part_copy['ok'], part_copy)
        self.assertTrue(part_copy['path'].endswith('part-copy.sldprt'))
        self.assertEqual(part_copy['format'], '.sldprt')

        self.assertTrue(self.call('new_design', {'type': 'assembly'})['ok'])
        asm_saved = self.call('save', {'path': str(self.root / 'asm.sldasm')})
        self.assertTrue(asm_saved['ok'], asm_saved)
        self.assertTrue(asm_saved['path'].endswith('asm.sldasm'))
        self.assertEqual(asm_saved['format'], '.sldasm')

        asm_copy = self.call('export', {'path': str(self.root / 'asm-copy.sldasm')})
        self.assertTrue(asm_copy['ok'], asm_copy)
        self.assertTrue(asm_copy['path'].endswith('asm-copy.sldasm'))
        self.assertEqual(asm_copy['format'], '.sldasm')

        asm_step = self.call('export', {'path': str(self.root / 'asm.step')})
        self.assertTrue(asm_step['ok'], asm_step)
        self.assertTrue(asm_step['path'].endswith('asm.step'))
        self.assertEqual(asm_step['format'], '.step')

        save_calls = self.com.log.args_for('SaveAs3')
        self.assertTrue(save_calls[-4][0].endswith('part-copy.sldprt'))
        self.assertEqual(save_calls[-4][2], api.SW_SAVE_SILENT | api.SW_SAVE_COPY)
        self.assertTrue(save_calls[-3][0].endswith('asm.sldasm'))
        self.assertEqual(save_calls[-3][2], api.SW_SAVE_SILENT)
        self.assertTrue(save_calls[-2][0].endswith('asm-copy.sldasm'))
        self.assertTrue(save_calls[-1][0].endswith('asm.step'))

    def test_parametric_plate_batch_over_mcp(self):
        self.assertTrue(self.call('new_design', {})['ok'])
        batch = self.call('batch', {'commands': [
            {'command': 'parameters.add', 'params': {'name': 'L', 'expression': '80 mm'}},
            {'command': 'parameters.add', 'params': {'name': 'W', 'expression': '50 mm'}},
            {'command': 'parameters.add', 'params': {'name': 'T', 'expression': '6 mm'}},
            {'command': 'sketch.create', 'params': {'plane': 'XY', 'name': 'PlateSketch'}},
            {'command': 'sketch.draw.dimensioned', 'params': {
                'command': 'sketch.rectangle.center',
                'params': {'center': [0, 0], 'corner': [40, 25]},
                'dimensions': {'width': 'L', 'height': 'W'}}},
            {'command': 'sketch.solve', 'params': {}},
            {'command': 'sketch.finish', 'params': {}},
            {'command': 'solid.extrude', 'params': {'distance': 'T', 'name': 'Plate'}},
        ]})
        self.assertTrue(batch['ok'], batch)
        self.assertEqual(batch['count'], 8)
        extrusion = self.com.log.args_for('FeatureExtrusion3')[0]
        self.assertAlmostEqual(extrusion[5], 0.006)   # 6 mm -> 0.006 m
        self.assertEqual(extrusion[3], api.SW_END_COND_BLIND)

        measured = self.call('measure', {})
        self.assertTrue(measured['closed'])
        self.assertAlmostEqual(measured['total']['volume_mm3'], 24000.0)
        self.assertEqual(measured['total']['body_count'], 1)

        self.assertTrue(self.call('validate', {})['ok'])
        self.assertNotIn('_is_error', measured)

    def test_unsupported_freeform_through_mcp_is_review_required(self):
        self.call('new_design', {})
        payload = self.call('execute', {'command': 'form.surface', 'params': {}})
        self.assertTrue(payload.get('_is_error'))
        self.assertTrue(payload.get('review_required'))
        self.assertIn('freeform is not supported by the SolidWorks backend',
                      payload.get('error', ''))
        self.assertEqual(payload.get('finding'), payload.get('error'))

    def test_screenshot_returns_image_data(self):
        self.call('new_design', {})
        payload = self.call('screenshot', {'view': 'iso'})
        content = payload.get('content') or []
        self.assertTrue(any(isinstance(item, dict) and item.get('data') for item in content))

    def test_compare_picture_still_review_required(self):
        self.call('new_design', {})
        payload = self.call('compare_picture', {})
        self.assertTrue(payload.get('_is_error'))
        self.assertTrue(payload.get('review_required'))
        self.assertIn('SolidWorks backend', payload.get('error', ''))


if __name__ == '__main__':
    unittest.main()


