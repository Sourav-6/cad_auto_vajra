# SolidWorks adapter command reference

This is the committed reference for the SolidWorks kernel: exact command ids,
parameter names and reply shapes. All lengths are millimetres, all angles are
degrees, Z is up. The adapter converts to metres/radians only at the COM
boundary.

## MCP tool surface

| Tool | Arguments | Notes |
| --- | --- | --- |
| `new_design` | `type?` (`part`/`assembly`), `template?` | Harness-owned; `type: "assembly"` for `.sldasm` builds |
| `open` | `path` | Opens `.sldprt` or `.sldasm` (type inferred from suffix); harness-owned |
| `save` | `path` | Writes a native document: `.sldprt` for parts, `.sldasm` for assemblies; harness-owned |
| `export` | `path` | `.step`/`.stp` or a native copy (`.sldprt`/`.sldasm`); harness-owned |
| `close_design` | – | Harness-owned |
| `batch` | `commands`, `verbose?`, `rollback?` | All-or-nothing; rolls features back on failure |
| `execute` | `command`, `params?` | One step, rolled back on failure |
| `measure` | `summary?` | SolidCraft-shaped measurement |
| `inspect_design` | `measure?`, `sketches?` | Feature tree, bodies, surfaces, `whats_wrong` |
| `body_topology` | `body?`, `faces?` (`all`/`cylinders`) | Faces; cylinders carry origin/axis/radius |
| `list_commands` | `filter?` | Supported plus explicitly unsupported ids |
| `describe_command` | `id` | Tier, description, `supported`, `review_required` |
| `skill_reference` | `skill?` | Returns this kernel's modeling guide |
| `validate` | – | Closed-solid check; sets `review_required` when it fails |
| `run_macro` | `path`, `module?`, `procedure?`, `timeout_s?` | Guarded trusted local `.swp`/`.swb`; requires `SOLIDWORKS_ALLOW_MACROS=1` and an allowed path |
| `export_replay` | `path` | Writes a deterministic JSON command log for the current design |

Every result is JSON in `content[0].text`. Tool failures set `isError: true`
and return `{ok: false, error: "...", review_required?}`.

## Parameters

| Command | Params |
| --- | --- |
| `parameters.add` | `name`, `expression` (or `value`), `unit?` = `mm`/`deg`/empty |
| `parameters.change` | `name`, `value` or `expression` |
| `set_parameter` | same as `parameters.change` |
| `parameters.list` | `filter?` |

Expressions accept earlier parameter names, `+ - * / ** ( )`,
`abs/ceil/cos/floor/max/min/radians/sin/sqrt/tan`, `pi`,
and unit suffixes (`mm`, `cm`, `m`, `in`, `deg`, `rad`). Unknown names and arbitrary
calls are rejected.

## Sketches

| Command | Params |
| --- | --- |
| `sketch.create` | `plane` (`XY`/`XZ`/`YZ`), `offset?`, `name?` |
| `sketch.line` | `p0`, `p1` (2D mm), `construction?` |
| `sketch.circle.center` | `center` (2D mm), `radius` xor `diameter`, `construction?` |
| `sketch.circle.two_point` | `p0`, `p1` (diameter ends), `construction?` |
| `sketch.circle.three_point` | `p0`, `p1`, `p2` (points on the circle), `construction?` |
| `sketch.arc.center_point` | `center`, `start`, `end` xor `sweep` (deg), `clockwise?`, `construction?` |
| `sketch.arc.three_point` | `start`, `end`, `through`, `construction?` |
| `sketch.rectangle.two_point` | `p0`, `p1`, `construction?` |
| `sketch.rectangle.center` | `center`, `corner`, `construction?` |
| `sketch.rectangle.three_point` | `p0`, `p1`, `p2`, `construction?` |
| `sketch.rectangle.rounded` | `p0`, `p1`, `radius`, `construction?` |
| `sketch.ellipse` | `center`, `major`, `minor` xor `minor_radius`, `axes?`, `construction?` |
| `sketch.polygon.inscribed` | `center`, `radius` (to vertices), `sides` (3–1000), `angle?`, `connect?` (default true), `construction?` |
| `sketch.polygon.circumscribed` | `center`, `radius` (to edge midpoints), `sides`, `angle?`, `connect?`, `construction?` |
| `sketch.polygon.edge` | `p0`, `p1` (one edge), `sides`, `connect?`, `construction?` |
| `sketch.slot.center_to_center` | `p0`, `p1` (arc centres), `width`, `connect?`, `construction?` |
| `sketch.slot.overall` | `p0`, `p1` (overall ends), `width`, `connect?`, `construction?` |
| `sketch.slot.center_point` | `center`, `end` (one arc centre), `width`, `connect?`, `construction?` |
| `sketch.slot.arc_three_point` | `start`, `through`, `end` (on the centre arc), `width`, `connect?`, `construction?` |
| `sketch.slot.arc_center` | `center`, `start`, `end` (direction) xor `sweep` (0–360), `width`, `connect?`, `construction?` |
| `sketch.point` | `point` |
| `sketch.construction` | `curves` (id or list), `value?` (toggles when omitted) |
| `sketch.centerline` | `curves` (line ids), `value?` |
| `sketch.delete` | `entities` (id or list) |
| `sketch.constraint.horizontal_vertical` | `line` xor `points` (two ids), `mode?` = `horizontal`/`vertical` |
| `sketch.constraint.coincident` | `a`, `b` (points or point + curve) |
| `sketch.constraint.tangent` | `a`, `b` (curves) |
| `sketch.constraint.equal` | `a`, `b` or `curves` (2–200; each equal to the first) |
| `sketch.constraint.parallel` | `a`, `b` (lines) |
| `sketch.constraint.perpendicular` | `a`, `b` (lines) |
| `sketch.constraint.midpoint` | `point`, `line` (or `a`, `b`) |
| `sketch.constraint.concentric` | `a`, `b` (curves, or curve + point) |
| `sketch.constraint.collinear` | `a`, `b` (lines) |
| `sketch.constraint.symmetry` | `a`, `b`, `line` |
| `sketch.constraint.fix` | `entity` or `entities`; `fixed` must stay true |
| `sketch.auto_constrain` | `tolerance?` (mm, default 0.01), `angle_tolerance?` (deg, default 1), `dimensions: false` required |
| `sketch.dimension` | `entities` (id or list), `type`, `value`, `name?` |
| `sketch.draw.dimensioned` | `command`, `params`, `dimensions` |
| `sketch.solve` | – |
| `sketch.finish` | – |
| `sketch.inspect` | `sketch?` |

Sketch ids: `l1…` lines, `c1…` circles, `a1…` arcs, `e1…` ellipses, `p1…`
points. Lines add `l1.start`/`l1.end`, circles add `c1.center`, arcs add
`a1.center`/`a1.start`/`a1.end`; those can be dimensioned. Rectangles return
`sides` (`bottom`, `right`, `top`, `left`) and `corners`
(`bottom_left`, `bottom_right`, `top_right`, `top_left`).

Dimension types: `length` (one line), `diameter` (one circle), `horizontal`
and `vertical` (one entity, measured to the origin), `distance` (two
entities), `angle` (two lines). `radius` is rejected; use `diameter`.

Relations are applied to the live selection (`ModelDoc2.SketchAddConstraints`),
so ids must name entities SolidWorks exposes: line/circle/arc ids, their
`start`/`end`/`center` points, or `origin`. A relation SolidWorks already
carries is reported under `already_related` by `sketch.auto_constrain`; an
explicit `sketch.constraint.*` call that SolidWorks rejects fails with the
relation flag in the message. `sketch.constraint.fix` cannot unfix
(`fixed: false` is `review_required`), and `sketch.auto_constrain` requires
`dimensions: false` because this adapter does not solve for driving dimensions.

Polygons and slots weld their own corners before they return: a polygon adds a
coincident relation per corner and makes every side equal to the first; a slot
adds four coincident and four tangent relations plus a midpoint relation on its
construction centre line (or centre arc). Tangency is applied to the curves that
meet, never to their end points. With `connect` (the default) every new point
drawn on top of a point already in the sketch — the origin included — also gets
a coincident relation, so a polygon edge that starts on an existing line end
stays welded; `connect: false` leaves those points loose. `width` sizes the
geometry directly; the driven dimension is a separate `sketch.dimension` call,
as for circles and lines.

`sketch.draw.dimensioned` dimensions are driven by role:

- rectangle: `width`, `height` (parallel side pairs).
- circle: `diameter`.
- line: `length`.

## Features

| Command | Params |
| --- | --- |
| `solid.extrude` | `distance` or `through_all: true`, `operation` (`new`/`join`/`cut`/`auto`), `direction` (`positive`/`negative`/`symmetric`), `name?` |
| `solid.revolve` | `angle` (deg, default 360), `axis` (name or `{edge:[x,y,z]}`), `operation?`, `name?` |
| `solid.fillet` | `edges` (world points `[x,y,z]`), `radius`, `name?` |
| `solid.chamfer` | `edges` (world points `[x,y,z]`), `distance`, `name?` |
| `solid.mirror` | `plane`, `features?`, `bodies?`, `name?` |
| `solid.combine` | `operation` (`add`/`subtract`/`intersect`), `bodies?`, `name?` |
| `solid.pattern.rectangular` | `features`, `dir1`, `spacing1`, `count1`, optional `dir2/spacing2/count2`, `name?` | `dir1/dir2` accept axis names/refs or axis-aligned vectors like `[1,0,0]`. |
| `solid.pattern.circular` | `features`, `axis`, `count`, `angle?`, `name?` |
| `construct.plane.offset` | `plane`, `offset`, `name?`, `reverse?` |
| `construct.axis.points` | `point1:[x,y,z]`, `point2:[x,y,z]`, `name?` |
| `construct.point` | `point:[x,y,z]`, `name?` |

`new` makes a separate body; `join` merges with the part; `cut` removes
material; `auto` cuts when the sketch is on a face of the existing solid.

## Assemblies and macros

| Command | Params | Needs |
| --- | --- | --- |
| `assembly.add_component` | `path` (absolute existing `.sldprt`/`.sldasm`), `config?` (default `Default`), `x?`, `y?`, `z?` (mm or expression, default `0`) | `assembly` |
| `assembly.mate.coincident` | `entity1`, `entity2`, `align?` (`aligned`/`anti_aligned`/`closest`), `flip?`, `lock_rotation?` | `assembly` |
| `assembly.mate.concentric` | `entity1`, `entity2`, `align?`, `flip?`, `lock_rotation?` | `assembly` |
| `assembly.mate.distance` | `entity1`, `entity2`, `distance` (mm or expression, positive), `align?`, `flip?`, `lock_rotation?` | `assembly` |
| `macro.run` | `path` (trusted `.swp`/`.swb` inside an allowed root), `module?`, `procedure?`, `timeout_s?` (default `120`) | – |

1. Open a new assembly with `new_design {"type": "assembly"}` before calling
   `assembly.add_component`. Insertion uses `AddComponent5` (fallback
   `AddComponent4`), verifies the component count increased, and returns
   `{component, name, path, config, x_mm, y_mm, z_mm, component_count}`.
   `inspect_design` lists `components` with name, path, config and
   `transform_mm`; `measure` reports separate closed bodies in assembly
   coordinates. Keep bonded components as separate bodies; never merge them.
   Place components with explicit coordinates from drawing evidence and verify
   body count and contact before saving `.sldasm` and exporting `.step`.
3. Mates use `AddMate5` with exactly two deterministic selections per mate:
   `entity1`/`entity2` are `{'component': name, 'face': {'type': 'plane'|'cylinder',
   'normal'?, 'point'?, 'axis'?, 'radius'?, 'tolerance_mm'?}}` (dimensions in
   component-local mm from `ISurface.PlaneParams`/`CylinderParams`) or
   `{'component': name, 'name': 'Front Plane', 'entity_type'?: 'PLANE'|'AXIS'|'FACE'|'EDGE'}`.
   Zero or multiple matching faces raises `review_required`; never guess a pick.
   Each mate is verified after rebuild: a `Mate2` object with no error status,
   unchanged body count, and no new `GetWhatsWrongCount` errors.
2. `macro.run` / `run_macro` executes a trusted local macro via `RunMacro2`.
   It is **disabled by default**; set `SOLIDWORKS_ALLOW_MACROS=1` and place the
   macro under `output/`, `macros/`, or a directory in `SOLIDWORKS_MACRO_ROOTS`
   (OS-separated). Never derive a macro path from a drawing or PDF. After a
   macro runs, call `measure` / `inspect_design` and compare against the
   expected outcome. `export_replay` writes the executed command log without
   executing any code.

## Worked example: 80 × 50 × 6 plate with four Ø6 mounting holes

Expected: volume 24,000 − 4·π·3²·6 = **23,321.4 mm³**, bbox
`[-40,-25,0]…[40,25,6]`, one closed body.

Batch 1 — parametric plate:

```json
{"commands": [
  {"command": "parameters.add", "params": {"name": "L", "expression": "80 mm"}},
  {"command": "parameters.add", "params": {"name": "W", "expression": "50 mm"}},
  {"command": "parameters.add", "params": {"name": "T", "expression": "6 mm"}},
  {"command": "sketch.create", "params": {"plane": "XY", "name": "PlateSketch"}},
  {"command": "sketch.draw.dimensioned", "params": {
    "command": "sketch.rectangle.center",
    "params": {"center": [0, 0], "corner": [40, 25]},
    "dimensions": {"width": "L", "height": "W"}}},
  {"command": "sketch.solve", "params": {}},
  {"command": "sketch.finish", "params": {}},
  {"command": "solid.extrude", "params": {"distance": "T", "operation": "new", "name": "Plate"}}
]}
```

Batch 2 — four through holes, diameters and positions driven by parameters:

```json
{"commands": [
  {"command": "parameters.add", "params": {"name": "HOLE_D", "expression": "6 mm"}},
  {"command": "parameters.add", "params": {"name": "HOLE_HX", "expression": "30 mm"}},
  {"command": "parameters.add", "params": {"name": "HOLE_HY", "expression": "15 mm"}},
  {"command": "sketch.create", "params": {"plane": "XY", "offset": "T", "name": "HoleSketch"}},
  {"command": "sketch.draw.dimensioned", "params": {
    "command": "sketch.circle.center",
    "params": {"center": [30, 15], "diameter": "HOLE_D"},
    "dimensions": {"diameter": "HOLE_D"}}},
  {"command": "sketch.draw.dimensioned", "params": {
    "command": "sketch.circle.center",
    "params": {"center": [-30, 15], "diameter": "HOLE_D"},
    "dimensions": {"diameter": "HOLE_D"}}},
  {"command": "sketch.draw.dimensioned", "params": {
    "command": "sketch.circle.center",
    "params": {"center": [-30, -15], "diameter": "HOLE_D"},
    "dimensions": {"diameter": "HOLE_D"}}},
  {"command": "sketch.draw.dimensioned", "params": {
    "command": "sketch.circle.center",
    "params": {"center": [30, -15], "diameter": "HOLE_D"},
    "dimensions": {"diameter": "HOLE_D"}}},
  {"command": "sketch.dimension", "params": {"entities": ["c1.center"], "type": "horizontal", "value": "HOLE_HX"}},
  {"command": "sketch.dimension", "params": {"entities": ["c1.center"], "type": "vertical", "value": "HOLE_HY"}},
  {"command": "sketch.dimension", "params": {"entities": ["c2.center"], "type": "horizontal", "value": "HOLE_HX"}},
  {"command": "sketch.dimension", "params": {"entities": ["c2.center"], "type": "vertical", "value": "HOLE_HY"}},
  {"command": "sketch.dimension", "params": {"entities": ["c3.center"], "type": "horizontal", "value": "HOLE_HX"}},
  {"command": "sketch.dimension", "params": {"entities": ["c3.center"], "type": "vertical", "value": "HOLE_HY"}},
  {"command": "sketch.dimension", "params": {"entities": ["c4.center"], "type": "horizontal", "value": "HOLE_HX"}},
  {"command": "sketch.dimension", "params": {"entities": ["c4.center"], "type": "vertical", "value": "HOLE_HY"}},
  {"command": "sketch.solve", "params": {}},
  {"command": "sketch.finish", "params": {}},
  {"command": "solid.extrude", "params": {"through_all": true, "operation": "cut",
                                          "direction": "negative", "name": "MountingHoles"}}
]}
```

Dimension labels default to `D1`, `D2`, … Bind a label to a parameter by
creating the same dimension again with `"name": "HX"` when you will re-drive
it, or rely on `parameters.change` recomputing the bound expression.

## Worked example: 80 × 50 × 6 plate with 10 mm rounded corners

Expected area `80·50 − (4 − π)·10² = 3,914.159 mm²`, volume
**23,484.96 mm³** at `T = 6 mm`; bbox unchanged.

```json
{"commands": [
  {"command": "sketch.create", "params": {"plane": "XY", "name": "RoundedSketch"}},
  {"command": "sketch.rectangle.rounded",
   "params": {"p0": [-40, -25], "p1": [40, 25], "radius": 10}},
  {"command": "sketch.solve", "params": {}},
  {"command": "sketch.finish", "params": {}},
  {"command": "solid.extrude", "params": {"distance": 6, "operation": "new", "name": "RoundedPlate"}}
]}
```

The four side lines and four arcs must form one closed loop. If the extrude
reports an open profile, the sketch needs coincident relations at the eight
corners; report that instead of approximating the shape with a plain
rectangle.

Then `measure {}` and check volume, bbox and `closed`.

## Worked example: hexagonal plate with a through slot (wave B)

A regular hexagon with circumradius 40 has area `1.5·√3·40² = 4,156.92 mm²`;
at 10 mm thick that is **41,569.22 mm³**. A 12 mm wide slot between arc centres
at `x = ±10` removes `(20·12 + π·6²)·10 = 3,530.97 mm³`, leaving
**38,038.25 mm³**.

```json
{"commands": [
  {"command": "sketch.create", "params": {"plane": "XY", "name": "HexPlateSketch"}},
  {"command": "sketch.polygon.inscribed",
   "params": {"center": [0, 0], "radius": 40, "sides": 6}},
  {"command": "sketch.solve", "params": {}},
  {"command": "sketch.finish", "params": {}},
  {"command": "solid.extrude", "params": {"distance": 10, "operation": "new", "name": "HexPlate"}}
]}
```

```json
{"commands": [
  {"command": "sketch.create", "params": {"plane": "XY", "offset": 10, "name": "SlotSketch"}},
  {"command": "sketch.slot.center_to_center",
   "params": {"p0": [-10, 0], "p1": [10, 0], "width": 12}},
  {"command": "sketch.solve", "params": {}},
  {"command": "sketch.finish", "params": {}},
  {"command": "solid.extrude", "params": {"through_all": true, "operation": "cut",
                                          "direction": "negative", "name": "Slot"}}
]}
```

The polygon adds 6 corner coincidences and 5 equal relations, plus the connect
relation that welds its centre point to the origin; the slot adds 4 coincident,
4 tangent and 1 midpoint relation, plus one connect relation because its middle
point lands on the origin. A volume short of the expected value means one of
those welds was rejected or a slot cap was drawn on the wrong side: read the
failing relation flag from the error and report it.

## Failure messages and what to do

| Message | Action |
| --- | --- |
| `... is not supported by the SolidWorks backend: <reason>` | Do not approximate; report `review_required` with the reason |
| `no edge was found at [x, y, z] mm` | Re-pick using `body_topology` face/edge data |
| `SolidWorks could not create the cut; check that the sketch forms a closed profile` | Fix the profile or its plane/offset |
| `SolidWorks could not add the sketch dimension; ... already fully constrained` | Remove a redundant dimension or constraint |
| `unknown driving dimension 'X'` | Use a label created by `sketch.dimension`/`sketch.draw.dimensioned` |
| `no design is open; call new_design or open first` | Lifecycle is harness-owned; this indicates a harness bug |
| `SolidWorks unavailable: ...` | The desktop/SolidWorks session is missing; the run needs review |
