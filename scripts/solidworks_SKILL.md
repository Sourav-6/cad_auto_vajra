# SolidWorks modeling skill (SolidFlow adapter)

You are driving SolidWorks 2026 through the SolidWorks kernel of the SolidFlow
workspace. SolidCraft remains the default kernel; this guide applies only when
the run was started with the SolidWorks backend.

## Units and coordinates

- Every length is millimetres, every angle is degrees, Z is up.
- Sketch planes and their 2D axes:
  - `XY` (Front): x = +X, y = +Y, normal = +Z.
  - `XZ` (Top): x = +X, y = -Z, normal = +Y.
  - `YZ` (Right): x = +Y, y = +Z, normal = +X.
- `sketch.create` takes `plane` (`XY`/`XZ`/`YZ`) and an optional `offset` in
  millimetres along that plane's normal.
- Feature values, sketch coordinates and `edges`/`faces` picks are always mm.
  The adapter converts to metres inside the COM boundary; never pass metres.

## Expressions and parameters

- Add named parameters with `parameters.add` (`unit`: `mm`, `deg`, or empty for
  a plain number). Expressions can reference earlier parameters and may carry
  units: `"L/2 - inset"`, `"2 in"`, `"30 deg"`.
- Give every driving dimension a name (`sketch.dimension` with `name`), or use
  `sketch.draw.dimensioned`, so `parameters.change` can re-drive the model.
- After a parameter change, sketch dimensions update and the part rebuilds.
  Verify the new volume; a parameter change that leaves the volume identical
  usually modified nothing.

## Supported commands (W1/W2 subset)

Parameters: `parameters.add`, `parameters.change`, `set_parameter`,
`parameters.list`.

Sketches: `sketch.create`, `sketch.line`, `sketch.circle.center`,
`sketch.circle.two_point`, `sketch.circle.three_point`,
`sketch.rectangle.two_point`, `sketch.rectangle.center`,
`sketch.rectangle.three_point`, `sketch.rectangle.rounded`, `sketch.arc.center_point`,
`sketch.arc.three_point`, `sketch.ellipse`, `sketch.point`,
`sketch.polygon.inscribed`, `sketch.polygon.circumscribed`, `sketch.polygon.edge`,
`sketch.slot.center_to_center`, `sketch.slot.overall`, `sketch.slot.center_point`,
`sketch.slot.arc_three_point`, `sketch.slot.arc_center`,
`sketch.construction`, `sketch.centerline`, `sketch.delete`,
`sketch.constraint.horizontal_vertical`, `sketch.constraint.coincident`,
`sketch.constraint.tangent`, `sketch.constraint.equal`,
`sketch.constraint.parallel`, `sketch.constraint.perpendicular`,
`sketch.constraint.midpoint`, `sketch.constraint.concentric`,
`sketch.constraint.collinear`, `sketch.constraint.symmetry`,
`sketch.constraint.fix`, `sketch.auto_constrain`, `sketch.dimension`,
`sketch.draw.dimensioned`, `sketch.finish`, `sketch.solve`, `sketch.inspect`.

Sketch editing (best-effort, W1c3): `sketch.offset`, `sketch.project`,
`sketch.trim`, `sketch.fillet`, `sketch.chamfer`.  These approximate simple
cases in pure maths (parallel lines, concentric circles, offset arcs, vertex
fillets/chamfers, endpoint projection) and degrade gracefully when the geometry
is not a clean two-line corner or when the SolidWorks machine is absent; on a
real SW install they still use the best-effort codepath until the SketchManager
signatures are verified.

Solids: `solid.extrude` (operations `new`, `join`, `cut`, `auto`; directions
`positive`, `negative`, `symmetric`; `through_all`), `solid.fillet`,
`solid.chamfer`.

Assemblies: call `new_design {"type": "assembly"}` first, then
`assembly.add_component` with an existing absolute `.sldprt`/`.sldasm` path and
explicit `x`/`y`/`z` in mm (or expressions). Insertion is verified against the
component count; `inspect_design` lists `components` and `measure` reports
separate closed bodies in assembly coordinates. Keep bonded components as
separate bodies; never merge them. Deterministic mates
(`assembly.mate.coincident`, `assembly.mate.concentric`, `assembly.mate.distance`)
take `entity1`/`entity2` as `{'component': name, 'face': {...}}` selectors
(`type`: `plane`/`cylinder`, with `normal`/`point`/`axis`/`radius` in
component-local mm) or `{'component': name, 'name': reference_geometry_name}`.
Ambiguous or unmatched selectors fail with `review_required`; do not guess picks.
Validate body count and contact with `measure` before saving `.sldasm` and
exporting `.step`.

Trusted macros: `macro.run` / `run_macro` executes a local `.swp`/`.swb` via
`RunMacro2` only when `SOLIDWORKS_ALLOW_MACROS=1` and the path is inside
`output/`, `macros/`, or `SOLIDWORKS_MACRO_ROOTS`. Never derive a macro path
from drawing or PDF content; after running a macro, verify with `measure` /
`inspect_design`. `export_replay` writes a deterministic JSON command log
without executing code.

W2b medium-tier (best-effort — simple/counterbore/clearance via circle +
cut extrude; countersink needs the SolidWorks Hole Wizard): `solid.hole`
(sketch with points, diameter, type, optional depth/through_all, optional
counterbore diameter/depth).

W2b cheap-tier (best-effort — COM shell/thicken call only; without COM
raises `review_required`): `solid.shell` (faces as ``[x,y,z]`` points,
thickness).

W2b cheap-tier (best-effort — COM draft call only; without COM raises
`review_required`): `solid.draft` (faces as ``[x,y,z]`` points, angle,
optional direction, taper_in).

W3 medium-tier (best-effort, COM-only — needs a SolidWorks machine; without
COM they raise `review_required`): `solid.sweep` (profile + path),
`solid.loft` (2+ profiles), `solid.rib` (sketch + lean-on face).  These
call `InsertSweepFeature2` / `InsertLoftFeatures2` / `InsertRib2` on the
SolidWorks FeatureManager and degrade gracefully when the method signature
differs; on a real SW install they still use the best-effort codepath until
the signatures are verified.

Unsupported (hole wizard, shell, draft, surfaces,
freeform, reference geometry, splines)
fail with `... is not supported by the SolidWorks backend` and are marked
`review_required`. Never substitute a rough box for a feature the drawings
require: report the gap instead.

## Polygons and slots

- `sketch.polygon.inscribed` takes `center`, `radius` (to the vertices) and
  `sides` (3–1000); `sketch.polygon.circumscribed` measures `radius` to the edge
  midpoints instead. `angle` turns the first vertex (inscribed) or the first
  edge midpoint (circumscribed) away from +u.
- `sketch.polygon.edge` takes one edge `p0`–`p1` and `sides`, and turns
  counter-clockwise. All three weld their corners and make every side equal to
  the first; a `construction: true` polygon is reference geometry only.
- Every polygon and slot takes `connect` (default `true`): a new point drawn on
  top of one already in the sketch, or on the origin, is made coincident with
  it, so a profile that starts on an existing line end stays welded. Set
  `connect: false` to leave the new points loose.
- Straight slots: `sketch.slot.center_to_center` takes the two arc centres,
  `sketch.slot.overall` takes the outer ends (caps included), and
  `sketch.slot.center_point` takes the slot middle and one arc centre. Each
  needs `width` and returns a construction `centre_line` and the `middle` point.
- Curved slots: `sketch.slot.arc_three_point` takes `start`, `through`, `end` on
  the centre arc; `sketch.slot.arc_center` takes the centre, a start point and
  either an `end` direction or a counter-clockwise `sweep` (0–360). Both return
  the construction `centre_arc` and `middle`.
- Slots weld their four joins and add tangent relations, so the outline stays
  closed when a dimension changes. `width` sizes the geometry now; add a driven
  `sketch.dimension` afterwards if the drawing dimension must track a parameter.
- A slot whose width is not smaller than twice its centre-arc radius is refused
  rather than approximated.

## Reliable sketch workflow

1. `sketch.create` on the plane you need.
2. Draw the profile. `sketch.rectangle.center` takes `center` and `corner`;
   `sketch.rectangle.two_point` takes two opposite corners.
3. Dimension it. Prefer `sketch.draw.dimensioned` with the drawing's named
   sizes, e.g. width `L`, height `W`. Diameters drive circles (`type:
   diameter`); radius dimensions are rejected.
4. `sketch.solve` and require `fully_constrained: true` (dof 0) before
   finishing. A partly constrained profile is fragile under parameter changes.
5. `sketch.finish`, then `solid.extrude`.

Sketch ids follow SolidCraft: `l1`… for lines, `c1`… for circles, `a1`… for
arcs, `e1`… for ellipses, `p1`… for points. Rectangle results also return
`sides` (`bottom`, `right`, `top`, `left`) and `corners`; use those names in
dimension requests. Arcs add `a1.center`, `a1.start`, `a1.end`.

## Arcs, ellipses and derived profiles

- `sketch.arc.center_point` takes `center`, `start` and either `end` (the two
  radii must match) or `sweep` in degrees; a negative `sweep` (or
  `clockwise: true`) draws the other way round.
- `sketch.arc.three_point` takes `start`, `end` and `through`; the arc is the
  circle through all three, so collinear points are refused.
- `sketch.circle.two_point` takes two diameter ends; `sketch.circle.three_point`
  takes three points on the circle.
- `sketch.rectangle.three_point` takes one edge (`p0`, `p1`) and a point on the
  opposite edge; `sketch.rectangle.rounded` takes two corners and `radius`, and
  must be less than half the shorter side.
- `sketch.ellipse` takes `center`, a `major` axis end and either a `minor` axis
  point or `minor_radius`; the minor axis must be shorter than the major.
  Construction axes are drawn with `axes: true` (the default).
- A profile assembled from several curves must be closed before it will
  extrude. If a multi-curve profile is rejected as open, say so and stop; do not
  bridge it with approximating geometry.
- `sketch.construction` marks curves as reference geometry, `sketch.centerline`
  marks lines as centre lines, and `sketch.delete` removes entities by id
  (`entities: [...]`).

## Relations

- `sketch.constraint.horizontal_vertical` takes `line` (direction inferred from
  the drawn geometry unless `mode` says otherwise) or `points` (two point ids,
  aligned horizontally by default).
- The other relations take `a` and `b`: `coincident`, `tangent`, `parallel`,
  `perpendicular`, `concentric`, `collinear`; `midpoint` takes `point` and
  `line`; `symmetry` takes `a`, `b` and `line`; `equal` takes `a`/`b` or
  `curves` (2 or more, each made equal to the first).
- `sketch.constraint.fix` takes `entity` or `entities`; it can fix but not
  unfix, so `fixed: false` is refused with `review_required`.
- `sketch.auto_constrain` infers coincident relations between endpoints that
  sit within `tolerance` (default 0.01 mm) and horizontal/vertical relations on
  lines within `angle_tolerance` (default 1 deg). It cannot add the driving
  dimensions that make a profile fully constrained, so it needs
  `dimensions: false`; dimension the profile explicitly afterwards.
- Relations are added through the current selection, so a point that SolidWorks
  does not expose as a selectable point (some synthetic points) is refused
  rather than guessed.

## Features and picks

- A boss uses `operation: "new"` for the first body and `join` for later
  material. A pocket uses `operation: "cut"`; prefer `through_all: true` when
  the drawing says through.
- `solid.fillet` and `solid.chamfer` select edges by world point `[x, y, z]` in
  millimetres. When a pick is not obvious, call `body_topology` and read the
  face/edge data instead of guessing.
- Give every feature a name; names appear in `inspect_design` and make
  failures diagnosable.

## Verification rules

- Call `measure {}` after every stage. It returns the SolidCraft shape:
  `total.volume_mm3`, `bodies[].volume_mm3/closed/bbox`, `surfaces[]`,
  `closed`, `whats_wrong`.
- Check the expected bounding box, the expected volume, and `closed: true`.
  A cut that leaves the volume unchanged has missed; a join that adds a body
  did not touch the parent.
- For hole and boss positions, trust `body_topology` cylinder `origin`, `axis`
  and `radius`, not the centre of mass of a symmetric part.
- Surface bodies are listed separately and never count as a closed solid.

## Assemblies and limits

- Assemblies are out of scope for this scaffold (deferred to M4). Model a
  single part per job.
- If the drawing needs an unsupported feature, or a dimension is unreadable or
  ambiguous, stop and report `review_required` with the reason. Do not guess.
