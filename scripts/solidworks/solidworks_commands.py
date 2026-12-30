"""Command registry and SolidCraft-to-SolidWorks translator.

The translator is deliberately COM-free.  It validates and evaluates every
command against the SolidCraft vocabulary, then calls the millimetre-facing
methods of :class:`solidworks_api.SolidWorksDocument`.  Keeping the two layers
apart means the command contract and the unit/expression rules are testable on
a machine without SolidWorks.

Only the W1/W2 subset implemented by the adapter is listed as supported.
Everything else fails with an explicit ``... is not supported by the
SolidWorks backend`` error and is marked ``review_required``; nothing is
silently approximated.
"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from solidworks_api import (
    ADAPTER_VERSION,
    ExpressionError,
    SolidWorksError,
    UnsupportedGeometry,
    evaluate_expression,
    validate_macro_path,
)

KERNEL = "solidworks"

#: Bumped whenever a command's parameters, tiers or semantics change.
MANIFEST_VERSION = 22


class CommandError(SolidWorksError):
    """A command was rejected before or during translation."""

    review_required = False

    def __init__(self, message: str, *, review_required: bool = False) -> None:
        super().__init__(message)
        self.review_required = bool(review_required)


class UnsupportedCommand(CommandError):
    """The command exists in SolidCraft but has no SolidWorks translation yet."""

    review_required = True


class UnknownCommand(CommandError):
    """No such command id is registered."""


@dataclass
class Parameter:
    name: str
    expression: str
    value: float
    kind: str = "length"        # length | angle | number
    unit: str = "mm"


def _parameter_kind(unit: Optional[str], expression: str) -> str:
    token = str(unit or "").strip().lower()
    if token in {"number", "count", "1", "none", "unitless"}:
        return "number"
    if not token:
        match = str(expression).strip().lower()
        if match.endswith("deg") or match.endswith("rad"):
            return "angle"
        if match.endswith(("mm", "cm", "in")) or (match.endswith("m") and len(match) > 1 and (match[-2].isdigit() or match[-2].isspace())):
            return "length"
        return "number"
    if token in {"deg", "rad", "degree", "degrees"}:
        return "angle"
    return "length"


class ParameterStore:
    """Named expressions evaluated to canonical mm/deg/number values."""

    def __init__(self) -> None:
        self._values: Dict[str, Parameter] = {}

    def __contains__(self, name: str) -> bool:
        return str(name) in self._values

    def values(self) -> Dict[str, float]:
        return {name: parameter.value for name, parameter in self._values.items()}

    def snapshot(self) -> Dict[str, Parameter]:
        return copy.deepcopy(self._values)

    def restore(self, snapshot: Dict[str, Parameter]) -> None:
        self._values = copy.deepcopy(snapshot)

    def list(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": parameter.name,
                "expression": parameter.expression,
                "value": parameter.value,
                "kind": parameter.kind,
                "unit": parameter.unit,
            }
            for parameter in self._values.values()
        ]

    def add(self, name: str, expression: str, unit: Optional[str] = None) -> Parameter:
        name = str(name or "").strip()
        if not name:
            raise CommandError("a parameter needs a name")
        if name in self._values:
            raise CommandError(f"parameter {name!r} already exists; use parameters.change")
        kind = _parameter_kind(unit, str(expression))
        value = self.evaluate(expression, kind)
        parameter = Parameter(name, str(expression), value, kind, str(unit or ("mm" if kind == "length" else "")))
        self._values[name] = parameter
        return parameter

    def change(self, name: str, value: Any = None, expression: Optional[str] = None) -> Parameter:
        name = str(name or "").strip()
        parameter = self._values.get(name)
        if parameter is None:
            raise CommandError(f"unknown parameter {name!r}")
        if expression is None:
            if value is None:
                raise CommandError(f"parameters.change needs a value or expression for {name!r}")
            expression = str(value)
        candidate = self.evaluate(expression, parameter.kind, exclude=name)
        parameter.expression = str(expression)
        parameter.value = candidate
        return parameter

    def evaluate(self, expression: Any, kind: str, exclude: Optional[str] = None) -> float:
        names = {name: parameter.value for name, parameter in self._values.items() if name != exclude}
        try:
            return evaluate_expression(expression, names, kind=kind if kind != "number" else "length")
        except ExpressionError as exc:
            raise CommandError(str(exc)) from exc


@dataclass
class DimensionBinding:
    label: str
    expression: str
    kind: str


@dataclass
class CommandSpec:
    id: str
    tier: str
    description: str
    handler: Callable[["CommandContext", Dict[str, Any]], Dict[str, Any]]
    params: Dict[str, Any] = field(default_factory=dict)
    required: Tuple[str, ...] = ()
    needs: Tuple[str, ...] = ()


class CommandContext:
    """State shared by the commands of one part build."""

    def __init__(self, modeller: Any, session: Any = None) -> None:
        self.modeller = modeller
        self.session = session
        self.parameters = ParameterStore()
        self.dimensions: Dict[str, DimensionBinding] = {}
        self.sketches: Dict[str, Dict[str, Any]] = {}
        self.active_sketch: Optional[str] = None
        self.feature_counts: Dict[str, int] = {}
        self.created_bodies: List[str] = []
        self._dimension_counter = 0

    # -- expressions -------------------------------------------------------
    def length(self, value: Any, what: str = "value") -> float:
        try:
            return self.parameters.evaluate(value, "length")
        except CommandError as exc:
            raise CommandError(f"{what}: {exc}") from exc

    def angle(self, value: Any, what: str = "value") -> float:
        try:
            return self.parameters.evaluate(value, "angle")
        except CommandError as exc:
            raise CommandError(f"{what}: {exc}") from exc

    def number(self, value: Any, what: str = "count") -> float:
        try:
            return self.parameters.evaluate(value, "number")
        except CommandError as exc:
            raise CommandError(f"{what}: {exc}") from exc

    # -- names -------------------------------------------------------------
    def feature_name(self, requested: Any, prefix: str) -> str:
        name = str(requested or "").strip()
        if name:
            return name
        count = self.feature_counts.get(prefix, 0) + 1
        self.feature_counts[prefix] = count
        return f"{prefix}{count}"

    def dimension_label(self, requested: Any = None) -> str:
        if requested:
            return str(requested)
        self._dimension_counter += 1
        return f"D{self._dimension_counter}"

    # -- dimensions --------------------------------------------------------
    def bind_dimension(self, label: str, expression: Any, kind: str) -> str:
        label = str(label)
        self.dimensions[label] = DimensionBinding(label, str(expression), kind)
        return label

    def apply_parameters(self) -> int:
        changed = 0
        for binding in self.dimensions.values():
            value = (self.angle if binding.kind == "angle" else self.length)(binding.expression)
            self.modeller.set_dimension(binding.label, value)
            changed += 1
        return changed

    # -- sketch bookkeeping ------------------------------------------------
    def remember_sketch(self, name: str, payload: Dict[str, Any]) -> None:
        self.sketches[name] = {
            "name": name,
            "plane": payload.get("plane"),
            "offset_mm": payload.get("offset_mm", 0.0),
            "entities": [],
            "point_ids": [],
        }
        self.active_sketch = name

    def remember_entities(self, created: Dict[str, Any]) -> None:
        if not self.active_sketch:
            return
        record = self.sketches.setdefault(
            self.active_sketch,
            {"name": self.active_sketch, "entities": [], "point_ids": []},
        )
        point_ids = record.setdefault("point_ids", [])
        for key in ("line", "lines", "circle", "point", "points", "curves"):
            value = created.get(key)
            if value is None:
                continue
            values = value if isinstance(value, list) else [value]
            for entity in values:
                if entity and entity not in record["entities"]:
                    record["entities"].append(entity)
                if key in ("point", "points") and entity and entity not in point_ids:
                    point_ids.append(entity)

    def finish_active_sketch(self, payload: Dict[str, Any]) -> None:
        if self.active_sketch and self.active_sketch in self.sketches:
            self.sketches[self.active_sketch].update(payload)
        self.active_sketch = None

    # -- rollback ----------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        """Capture translator state so a failed batch can be undone exactly."""
        return {
            "parameters": self.parameters.snapshot(),
            "dimensions": dict(self.dimensions),
            "sketches": copy.deepcopy(self.sketches),
            "active_sketch": self.active_sketch,
            "feature_counts": dict(self.feature_counts),
            "created_bodies": list(self.created_bodies),
            "dimension_counter": self._dimension_counter,
        }

    def restore(self, state: Dict[str, Any]) -> None:
        self.parameters.restore(state["parameters"])
        self.dimensions = dict(state["dimensions"])
        self.sketches = copy.deepcopy(state["sketches"])
        self.active_sketch = state["active_sketch"]
        self.feature_counts = dict(state["feature_counts"])
        self.created_bodies = list(state["created_bodies"])
        self._dimension_counter = state["dimension_counter"]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_SPECS: Dict[str, CommandSpec] = {}


def command(command_id: str, tier: str, description: str, *,
            params: Optional[Dict[str, Any]] = None,
            required: Sequence[str] = (),
            needs: Sequence[str] = ()) -> Callable[[Callable], Callable]:
    def register(handler: Callable[[CommandContext, Dict[str, Any]], Dict[str, Any]]) -> Callable:
        _SPECS[command_id] = CommandSpec(
            command_id,
            tier,
            description,
            handler,
            dict(params or {}),
            tuple(required),
            tuple(needs),
        )
        return handler

    return register


#: Commands known to SolidCraft that this adapter intentionally refuses for now.
_UNSUPPORTED: Dict[str, str] = {
    # solid.draft implemented in W2b (best-effort: COM draft call; needs a SolidWorks machine)
    # solid.sweep / solid.loft / solid.rib implemented in W3 (remote-gated: COM signatures need real-SW verification)
    "solid.boundary_fill": "boundary features are scheduled for W3",
    "solid.box": "primitive boxes are not translated yet; draw a rectangle and extrude",
    "solid.cylinder": "primitive cylinders are not translated yet; draw a circle and extrude",
    "form.surface": "freeform is not supported by the SolidWorks backend",
    # sketch.mirror / sketch.pattern.* implemented in W1c2
    # sketch.offset / sketch.project / sketch.trim / sketch.fillet / sketch.chamfer
    # implemented in W1c3 (remote-gated: new SketchManager signatures need verification)
    # sketch.move/scale implemented in W1c4
    "sketch.constraint.curvature": "curvature relations are scheduled for W3",
    "sketch.constraint.polygon": "polygon behaviours are not translated yet; draw the polygon explicitly",
    "sketch.auto_constrain_from_datum": "auto-constrain against a datum is not translated; use sketch.auto_constrain with dimensions:false",
    "sketch.finish_auto_constrain": "auto-constrain against a datum is not translated; use sketch.auto_constrain with dimensions:false",
    "sketch.constrainer": "the interactive constrainer is not translated; use sketch.constraint.*",
    "sketch.repair_link": "sketch repair has no SolidWorks equivalent; use sketch.solve and fix the profile",
    "sketch.spline.*": "splines are scheduled for W3",
    "sketch.arc.tangent": "tangent and multi-tangent arcs are scheduled for W2",
    "sketch.circle.two_tangent": "tangent circles are scheduled for W2",
    "sketch.circle.three_tangent": "tangent circles are scheduled for W2",
    "surface.boundary": "surfaces are gated on D11/D12 and scheduled for M3.5",
    "surface.fillet": "surfaces are gated on D11/D12 and scheduled for M3.5",
    "form.prototype.*": "freeform is not supported by the SolidWorks backend",
}


def _unsupported_reason(command_id: str) -> Optional[str]:
    if command_id in _SPECS:
        return None
    if command_id in _UNSUPPORTED:
        return _UNSUPPORTED[command_id]
    for pattern, reason in _UNSUPPORTED.items():
        if pattern.endswith(".*") and command_id.startswith(pattern[:-1]):
            return reason
    if command_id.startswith(("surface.", "form.")):
        return "surfaces/freeform are gated on D11/D12"
    return None


def list_commands(filter_text: Optional[str] = None) -> List[Dict[str, Any]]:
    needle = str(filter_text or "").strip().lower()
    items = [_spec_payload(spec) for spec in _SPECS.values()]
    for command_id, reason in _UNSUPPORTED.items():
        if command_id.endswith(".*"):
            continue
        items.append({"id": command_id, "tier": "-", "description": reason,
                      "kernel": KERNEL, "supported": False, "review_required": True})
    if needle:
        items = [item for item in items if needle in item["id"].lower()
                 or needle in item["description"].lower()]
    return sorted(items, key=lambda item: item["id"])


def _spec_payload(spec: CommandSpec) -> Dict[str, Any]:
    return {
        "id": spec.id,
        "tier": spec.tier,
        "description": spec.description,
        "kernel": KERNEL,
        "supported": True,
        "params": dict(spec.params),
        "required": list(spec.required),
        "needs": list(spec.needs),
    }


def describe_command(command_id: str) -> Dict[str, Any]:
    spec = _SPECS.get(command_id)
    if spec:
        return _spec_payload(spec)
    reason = _unsupported_reason(command_id)
    if reason:
        return {"id": command_id, "kernel": KERNEL, "supported": False,
                "review_required": True, "description": reason}
    raise UnknownCommand(f"unknown command {command_id!r}")


def supported_command_ids() -> List[str]:
    return sorted(_SPECS)


def capabilities(solidworks_version: str = "") -> Dict[str, Any]:
    """Describe the command set this adapter build exposes.

    The manifest is COM-free: it is built from the registry, so ``initialize``
    can report it before SolidWorks is attached.  A resumed session compares
    ``fingerprint`` with the manifest stored in its checkpoint.
    """
    commands = {command_id: _spec_payload(spec) for command_id, spec in sorted(_SPECS.items())}
    unsupported = {command_id: reason for command_id, reason in sorted(_UNSUPPORTED.items())}
    return {
        "kernel": KERNEL,
        "adapter_version": ADAPTER_VERSION,
        "manifest_version": MANIFEST_VERSION,
        "fingerprint": manifest_fingerprint(),
        "solidworks_version": str(solidworks_version or ""),
        "command_count": len(commands),
        "tiers": sorted({spec.tier for spec in _SPECS.values()}),
        "commands": commands,
        "unsupported": unsupported,
    }


def manifest_fingerprint() -> str:
    """Stable short hash of the supported command set and its tiers."""
    payload = "\n".join(
        f"{spec.id}|{spec.tier}|{','.join(spec.required)}|{','.join(spec.needs)}"
        for spec in sorted(_SPECS.values(), key=lambda item: item.id)
    )
    digest = hashlib.sha256(f"v{MANIFEST_VERSION}\n{payload}".encode("utf-8")).hexdigest()
    return digest[:16]


def execute_step(context: CommandContext, command_id: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    command_id = str(command_id or "").strip()
    spec = _SPECS.get(command_id)
    if spec is None:
        reason = _unsupported_reason(command_id)
        if reason:
            raise UnsupportedCommand(
                f"{command_id} is not supported by the SolidWorks backend: {reason}",
                review_required=True,
            )
        raise UnknownCommand(f"unknown command {command_id!r}")
    try:
        result = spec.handler(context, dict(params or {}))
    except UnsupportedGeometry as exc:
        raise UnsupportedCommand(
            f"{command_id} is not supported by the SolidWorks backend: {exc}",
            review_required=True,
        ) from exc
    except ExpressionError as exc:
        raise CommandError(str(exc)) from exc
    payload = {"command": command_id, "ok": True}
    payload.update(result or {})
    return payload


# ---------------------------------------------------------------------------
# Handlers: parameters
# ---------------------------------------------------------------------------


def _required(params: Dict[str, Any], key: str) -> Any:
    if key not in params or params[key] is None:
        raise CommandError(f"missing required parameter {key!r}")
    return params[key]


@command("parameters.add", "cheap", "Add a named parameter (mm, deg or unitless).",
         params={"name": "str", "expression": "str (may include mm/deg/in)",
                 "unit": "mm|deg|number (optional)"},
         required=("name", "expression"))
def _parameters_add(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    name = str(_required(params, "name"))
    expression = params.get("expression", params.get("value"))
    if expression is None:
        raise CommandError("parameters.add needs an expression")
    parameter = context.parameters.add(name, str(expression), params.get("unit"))
    return {
        "name": parameter.name,
        "expression": parameter.expression,
        "value": parameter.value,
        "unit": parameter.unit,
        "kind": parameter.kind,
    }


@command("parameters.change", "cheap", "Change a parameter and re-drive bound dimensions.",
         params={"name": "str", "value": "number|str", "expression": "str"},
         required=("name",))
def _parameters_change(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    name = str(_required(params, "name"))
    value = params.get("value")
    expression = params.get("expression")
    if value is None and expression is None:
        raise CommandError("parameters.change needs a value or expression")
    parameter = context.parameters.change(name, value, expression)
    recomputed = context.apply_parameters()
    return {
        "name": parameter.name,
        "expression": parameter.expression,
        "value": parameter.value,
        "recomputed": recomputed,
    }


@command("set_parameter", "cheap", "Alias for parameters.change.",
         params={"name": "str", "value": "number|str", "expression": "str"},
         required=("name",))
def _set_parameter(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    return _parameters_change(context, params)


@command("parameters.list", "cheap", "List the parameters of the part.",
         params={"filter": "str (optional)"})
def _parameters_list(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    filter_text = str(params.get("filter") or "").strip().lower()
    items = context.parameters.list()
    if filter_text and filter_text not in {"all", "parameter", "parameters"}:
        items = [item for item in items if filter_text in item["name"].lower()]
    return {"parameters": items, "count": len(items)}


# ---------------------------------------------------------------------------
# Handlers: sketches
# ---------------------------------------------------------------------------


def _plane_name(value: Any) -> str:
    if isinstance(value, str):
        return value.strip().upper()
    if isinstance(value, dict):
        plane = value.get("plane")
        if isinstance(plane, str):
            return plane.strip().upper()
        if any(key in value for key in ("origin", "x_dir", "y_dir")):
            raise UnsupportedGeometry(
                "custom sketch frames are not supported by the SolidWorks backend; "
                "use XY, XZ or YZ"
            )
    raise CommandError("plane must be XY, XZ or YZ")


@command("sketch.create", "cheap", "Open a sketch on XY, XZ or YZ at an optional offset.",
         params={"plane": "XY|XZ|YZ", "offset": "mm (optional)", "name": "str (optional)"},
         required=("plane",))
def _sketch_create(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    plane = _plane_name(_required(params, "plane"))
    offset = context.length(params.get("offset", 0.0), "sketch offset")
    name = context.feature_name(params.get("name"), "Sketch")
    result = context.modeller.create_sketch(plane, offset, name)
    context.remember_sketch(name, result)
    return {"sketch": name, "plane": plane, "offset_mm": offset}


@command("sketch.line", "cheap", "Draw a line in the open sketch (2D sketch millimetres).",
         params={"p0": "[u,v]", "p1": "[u,v]", "construction": "bool (optional)"},
         required=("p0", "p1"),
         needs=("sketch_open",))
def _sketch_line(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    p0 = params.get("p0") or params.get("start")
    p1 = params.get("p1") or params.get("end")
    if (p0 is None or p1 is None) and isinstance(params.get("points"), list):
        points = params["points"]
        if len(points) == 2:
            p0, p1 = points[0], points[1]
    if p0 is None or p1 is None:
        raise CommandError("sketch.line needs p0 and p1")
    result = context.modeller.sketch_line(p0, p1, bool(params.get("construction", False)))
    created = {"curves": [result["line"]], "points": result["points"]}
    context.remember_entities({"line": result["line"], "points": result["points"]})
    return {"created": created}


@command("sketch.circle.center", "cheap", "Draw a circle from its centre and radius/diameter.",
         params={"center": "[u,v]", "radius": "mm", "diameter": "mm"},
         required=("center",),
         needs=("sketch_open",))
def _sketch_circle(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    center = _required(params, "center")
    if params.get("diameter") is not None:
        radius = context.length(params["diameter"], "diameter") / 2.0
    elif params.get("radius") is not None:
        radius = context.length(params["radius"], "radius")
    else:
        raise CommandError("sketch.circle.center needs radius or diameter")
    result = context.modeller.sketch_circle(center, radius)
    context.remember_entities({"circle": result["circle"]})
    return {"created": {"curves": [result["circle"]], "points": [result["center"]]}}


@command("sketch.rectangle.two_point", "cheap", "Draw a rectangle between two corners.",
         params={"p0": "[u,v]", "p1": "[u,v]"},
         required=("p0", "p1"),
         needs=("sketch_open",))
def _sketch_rectangle_two_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    p0 = params.get("p0") or params.get("corner1")
    p1 = params.get("p1") or params.get("corner2")
    if p0 is None or p1 is None:
        raise CommandError("sketch.rectangle.two_point needs p0 and p1")
    result = context.modeller.sketch_rectangle(p0, p1, centered=False)
    context.remember_entities({"lines": result["lines"], "points": result["points"]})
    return {
        "created": {"curves": result["lines"], "points": result["points"]},
        "sides": result["sides"],
        "corners": result["corners"],
    }


@command("sketch.rectangle.center", "cheap", "Draw a rectangle from its centre and a corner.",
         params={"center": "[u,v]", "corner": "[u,v]"},
         required=("center", "corner"),
         needs=("sketch_open",))
def _sketch_rectangle_center(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    center = _required(params, "center")
    corner = _required(params, "corner")
    result = context.modeller.sketch_rectangle(center, corner, centered=True)
    created = {"curves": result["lines"], "points": result["points"]}
    if result.get("center"):
        created["points"].append(result["center"])
    context.remember_entities({"lines": result["lines"], "points": created["points"]})
    return {
        "created": created,
        "sides": result["sides"],
        "corners": result["corners"],
        "center": result.get("center"),
    }


@command("sketch.point", "cheap", "Create a sketch point.",
         params={"point": "[u,v]"},
         required=("point",),
         needs=("sketch_open",))
def _sketch_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    point = _required(params, "point")
    result = context.modeller.sketch_point(point)
    context.remember_entities({"points": [result["point"]]})
    return {"created": {"points": [result["point"]]}}


@command("sketch.arc.center_point", "cheap",
         "Draw an arc from its centre, start point and end point (or signed sweep).",
         params={"center": "[u,v]", "start": "[u,v]", "end": "[u,v]",
                 "sweep": "deg (instead of end)", "clockwise": "bool",
                 "construction": "bool"},
         required=("center", "start"),
         needs=("sketch_open",))
def _sketch_arc_center_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    center = _required(params, "center")
    start = _required(params, "start")
    end = params.get("end")
    sweep = params.get("sweep")
    if end is None and sweep is None:
        raise CommandError("sketch.arc.center_point needs end or sweep")
    resolved_sweep = None if sweep is None else context.angle(sweep, "arc sweep")
    result = context.modeller.sketch_arc_center(
        center, start,
        end=end,
        sweep=resolved_sweep,
        clockwise=bool(params.get("clockwise", False)),
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({"curves": [result["arc"]], "points": result["points"]})
    return {
        "created": {"curves": [result["arc"]], "points": result["points"]},
        "sweep_deg": result.get("sweep_deg"),
        "radius_mm": result.get("radius_mm"),
    }


@command("sketch.arc.three_point", "cheap",
         "Draw an arc through start, end and a point on the arc.",
         params={"start": "[u,v]", "end": "[u,v]", "through": "[u,v]",
                 "construction": "bool"},
         required=("start", "end", "through"),
         needs=("sketch_open",))
def _sketch_arc_three_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_arc_three_point(
        _required(params, "start"), _required(params, "end"), _required(params, "through"),
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({"curves": [result["arc"]], "points": result["points"]})
    return {
        "created": {"curves": [result["arc"]], "points": result["points"]},
        "radius_mm": result.get("radius_mm"),
    }


@command("sketch.circle.two_point", "cheap", "Draw a circle from two diameter ends.",
         params={"p0": "[u,v]", "p1": "[u,v]", "construction": "bool"},
         required=("p0", "p1"),
         needs=("sketch_open",))
def _sketch_circle_two_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_circle_two_point(
        _required(params, "p0"), _required(params, "p1"),
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({"circle": result["circle"], "points": [result["center"]]})
    return {
        "created": {"curves": [result["circle"]], "points": [result["center"]]},
        "radius_mm": result.get("radius_mm"),
    }


@command("sketch.circle.three_point", "cheap", "Draw the circle through three points.",
         params={"p0": "[u,v]", "p1": "[u,v]", "p2": "[u,v]", "construction": "bool"},
         required=("p0", "p1", "p2"),
         needs=("sketch_open",))
def _sketch_circle_three_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_circle_three_point(
        _required(params, "p0"), _required(params, "p1"), _required(params, "p2"),
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({"circle": result["circle"], "points": [result["center"]]})
    return {
        "created": {"curves": [result["circle"]], "points": [result["center"]]},
        "radius_mm": result.get("radius_mm"),
    }


@command("sketch.rectangle.three_point", "cheap",
         "Draw a rectangle from one edge and a point on the opposite edge.",
         params={"p0": "[u,v]", "p1": "[u,v]", "p2": "[u,v]", "construction": "bool"},
         required=("p0", "p1", "p2"),
         needs=("sketch_open",))
def _sketch_rectangle_three_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_rectangle_three_point(
        _required(params, "p0"), _required(params, "p1"), _required(params, "p2"),
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({"lines": result["lines"], "points": result["points"]})
    return {
        "created": {"curves": result["lines"], "points": result["points"]},
        "sides": result["sides"],
        "corners": result["corners"],
    }


@command("sketch.rectangle.rounded", "cheap",
         "Draw a rectangle between two corners with all four corners rounded.",
         params={"p0": "[u,v]", "p1": "[u,v]", "radius": "mm|expression",
                 "construction": "bool"},
         required=("p0", "p1", "radius"),
         needs=("sketch_open",))
def _sketch_rectangle_rounded(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    radius = context.length(_required(params, "radius"), "corner radius")
    result = context.modeller.sketch_rectangle_rounded(
        _required(params, "p0"), _required(params, "p1"), radius,
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({"lines": result["lines"], "points": result["points"]})
    return {
        "created": {"curves": result["lines"] + list(result["arcs"].values()),
                    "points": result["points"]},
        "sides": result["sides"],
        "arcs": result["arcs"],
        "diagonal": result["diagonal"],
        "centre": result["centre"],
        "radius_mm": radius,
    }


@command("sketch.ellipse", "cheap",
         "Draw an ellipse from its centre, major-axis end and minor-axis point or radius.",
         params={"center": "[u,v]", "major": "[u,v]", "minor": "[u,v]",
                 "minor_radius": "mm|expression", "axes": "bool (optional)",
                 "construction": "bool"},
         required=("center", "major"),
         needs=("sketch_open",))
def _sketch_ellipse(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    center = _required(params, "center")
    major = _required(params, "major")
    minor = params.get("minor")
    minor_radius = params.get("minor_radius")
    if minor is None and minor_radius is None:
        raise CommandError("sketch.ellipse needs minor or minor_radius")
    resolved = None if minor_radius is None else context.length(minor_radius, "minor radius")
    result = context.modeller.sketch_ellipse(
        center, major, minor=minor, minor_radius=resolved,
        axes=bool(params.get("axes", True)),
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({"curves": result["curves"], "points": result["points"]})
    return {
        "created": {"curves": result["curves"], "points": result["points"]},
        "center": result["center"],
        "major_radius_mm": result["major_radius_mm"],
        "minor_radius_mm": result["minor_radius_mm"],
    }


def _polygon_payload(result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "created": {"curves": result["lines"], "points": result["points"],
                    "constraints": result["relations"]},
        "polygon": result["polygon"],
        "vertices": result["vertices"],
        "sides": result["sides"],
        "radius_mm": result.get("radius_mm"),
    }


@command("sketch.polygon.inscribed", "cheap",
         "Draw a regular polygon about its centre with vertices on the radius.",
         params={"center": "[u,v]", "radius": "mm|expression", "sides": "int (3..1000)",
                 "angle": "deg (first vertex, default 0)", "connect": "bool (default true)",
                 "construction": "bool"},
         required=("center", "radius", "sides"),
         needs=("sketch_open",))
def _sketch_polygon_inscribed(context: CommandContext,
                              params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_polygon(
        _required(params, "center"),
        context.length(_required(params, "radius"), "polygon radius"),
        _required(params, "sides"),
        inscribed=True,
        angle_deg=context.angle(params.get("angle", 0.0), "polygon angle"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    context.remember_entities({"lines": result["lines"], "points": result["points"]})
    payload = _polygon_payload(result)
    payload["center"] = result["center"]
    return payload


@command("sketch.polygon.circumscribed", "cheap",
         "Draw a regular polygon about its centre with edge midpoints on the radius.",
         params={"center": "[u,v]", "radius": "mm|expression", "sides": "int (3..1000)",
                 "angle": "deg (first edge midpoint, default 0)", "connect": "bool (default true)",
                 "construction": "bool"},
         required=("center", "radius", "sides"),
         needs=("sketch_open",))
def _sketch_polygon_circumscribed(context: CommandContext,
                                  params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_polygon(
        _required(params, "center"),
        context.length(_required(params, "radius"), "polygon radius"),
        _required(params, "sides"),
        inscribed=False,
        angle_deg=context.angle(params.get("angle", 0.0), "polygon angle"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    context.remember_entities({"lines": result["lines"], "points": result["points"]})
    payload = _polygon_payload(result)
    payload["center"] = result["center"]
    return payload


@command("sketch.polygon.edge", "cheap",
         "Draw a regular polygon from one edge, turning counter-clockwise.",
         params={"p0": "[u,v]", "p1": "[u,v]", "sides": "int (3..1000)",
                 "connect": "bool (default true)", "construction": "bool"},
         required=("p0", "p1", "sides"),
         needs=("sketch_open",))
def _sketch_polygon_edge(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_polygon_edge(
        _required(params, "p0"),
        _required(params, "p1"),
        _required(params, "sides"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    context.remember_entities({"lines": result["lines"], "points": result["points"]})
    payload = _polygon_payload(result)
    payload["edge_length_mm"] = result.get("edge_length_mm")
    return payload


def _slot_payload(result: Dict[str, Any], centre_key: str) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "created": {"curves": result["curves"], "points": result["points"],
                    "constraints": result["constraints"]},
        "middle": result["middle"],
        "radius_mm": result["radius_mm"],
    }
    payload[centre_key] = result[centre_key]
    if "sweep_deg" in result:
        payload["sweep_deg"] = result["sweep_deg"]
        payload["centreline_radius_mm"] = result["centreline_radius_mm"]
    return payload


def _remember_slot(context: CommandContext, result: Dict[str, Any]) -> None:
    context.remember_entities({"curves": result["curves"], "points": result["points"]})


@command("sketch.slot.center_to_center", "cheap",
         "Draw a straight slot between its two arc centres.",
         params={"p0": "[u,v]", "p1": "[u,v]", "width": "mm|expression",
                 "connect": "bool (default true)", "construction": "bool"},
         required=("p0", "p1", "width"),
         needs=("sketch_open",))
def _sketch_slot_center_to_center(context: CommandContext,
                                  params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_slot(
        _required(params, "p0"), _required(params, "p1"),
        context.length(params.get("width"), "slot width"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    _remember_slot(context, result)
    return _slot_payload(result, "centre_line")


@command("sketch.slot.overall", "cheap",
         "Draw a straight slot given its overall ends (caps included).",
         params={"p0": "[u,v]", "p1": "[u,v]", "width": "mm|expression",
                 "connect": "bool (default true)", "construction": "bool"},
         required=("p0", "p1", "width"),
         needs=("sketch_open",))
def _sketch_slot_overall(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_slot_overall(
        _required(params, "p0"), _required(params, "p1"),
        context.length(params.get("width"), "slot width"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    _remember_slot(context, result)
    return _slot_payload(result, "centre_line")


@command("sketch.slot.center_point", "cheap",
         "Draw a straight slot from its middle and one arc centre.",
         params={"center": "[u,v]", "end": "[u,v]", "width": "mm|expression",
                 "connect": "bool (default true)", "construction": "bool"},
         required=("center", "end", "width"),
         needs=("sketch_open",))
def _sketch_slot_center_point(context: CommandContext,
                              params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_slot_center_point(
        _required(params, "center"), _required(params, "end"),
        context.length(params.get("width"), "slot width"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    _remember_slot(context, result)
    return _slot_payload(result, "centre_line")


@command("sketch.slot.arc_three_point", "cheap",
         "Draw a curved slot from three points on its centre arc.",
         params={"start": "[u,v]", "through": "[u,v]", "end": "[u,v]",
                 "width": "mm|expression", "connect": "bool (default true)",
                 "construction": "bool"},
         required=("start", "through", "end", "width"),
         needs=("sketch_open",))
def _sketch_slot_arc_three_point(context: CommandContext,
                                 params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.sketch_slot_arc_three_point(
        _required(params, "start"), _required(params, "through"),
        _required(params, "end"),
        context.length(params.get("width"), "slot width"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    _remember_slot(context, result)
    return _slot_payload(result, "centre_arc")


@command("sketch.slot.arc_center", "cheap",
         "Draw a counter-clockwise curved slot from its centre arc.",
         params={"center": "[u,v]", "start": "[u,v]", "end": "[u,v] (direction)",
                 "sweep": "deg (0..360, instead of end)", "width": "mm|expression",
                 "connect": "bool (default true)", "construction": "bool"},
         required=("center", "start", "width"),
         needs=("sketch_open",))
def _sketch_slot_arc_center(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    end = params.get("end")
    sweep = params.get("sweep")
    if end is None and sweep is None:
        raise CommandError("sketch.slot.arc_center needs end or sweep")
    result = context.modeller.sketch_slot_arc_center(
        _required(params, "center"), _required(params, "start"),
        end=end,
        sweep=None if sweep is None else context.angle(sweep, "slot centre-arc sweep"),
        width_mm=context.length(params.get("width"), "slot width"),
        construction=bool(params.get("construction", False)),
        connect=bool(params.get("connect", True)),
    )
    _remember_slot(context, result)
    return _slot_payload(result, "centre_arc")


@command("sketch.construction", "cheap",
         "Make curves construction geometry, or solid lines when value is false.",
         params={"curves": "list[str]", "value": "bool (optional, toggles)"},
         required=("curves",),
         needs=("sketch_open",))
def _sketch_construction(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    curves = params.get("curves")
    if isinstance(curves, str):
        curves = [curves]
    if not curves:
        raise CommandError("sketch.construction needs curves")
    value = params.get("value")
    return context.modeller.set_construction(
        list(curves), None if value is None else bool(value)
    )


@command("sketch.centerline", "cheap",
         "Toggle lines to the centerline (axis) type, or back to solid lines.",
         params={"curves": "list[str]", "value": "bool (optional, toggles)"},
         required=("curves",),
         needs=("sketch_open",))
def _sketch_centerline(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    curves = params.get("curves")
    if isinstance(curves, str):
        curves = [curves]
    if not curves:
        raise CommandError("sketch.centerline needs curves")
    value = params.get("value")
    return context.modeller.set_centerline(
        list(curves), None if value is None else bool(value)
    )


@command("sketch.delete", "cheap", "Delete sketch curves, points or constraints.",
         params={"entities": "list[str]"},
         required=("entities",),
         needs=("sketch_open",))
def _sketch_delete(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.delete needs entities")
    return context.modeller.delete_entities(list(entities))


@command("sketch.mirror", "cheap",
         "Mirror sketch entities across a line or a sketch-projected axis and add symmetry constraints.",
         params={"entities": "[curve/point ids]", "line": "straight curve id",
                 "x": "bool (mirror across sketch X axis)", "y": "bool (mirror across sketch Y axis)",
                 "axis": "X|Y|Z or {axis: X|Y|Z} (origin axis projected into the sketch plane)"},
         required=("entities",),
         needs=("sketch_open",))
def _sketch_mirror(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.mirror needs entities")
    result = context.modeller.sketch_mirror(
        [str(v) for v in entities],
        line=params.get("line"),
        x=bool(params.get("x", False)),
        y=bool(params.get("y", False)),
        axis=params.get("axis"),
    )
    context.remember_entities({
        "curves": result.get("created", {}).get("curves", []),
        "points": result.get("created", {}).get("points", []),
    })
    return {
        "created": result.get("created", {}),
        "source": result.get("source", []),
    }


@command("sketch.move", "cheap",
         "Move/rotate/scale sketch entities by recreating geometry (exact copy, optional delete of source).",
         params={"entities": "[curve/point ids]", "dx": "mm", "dy": "mm", "angle": "deg",
                 "center": "[u,v]", "scale": "number (>0)", "copy": "bool (default false)"},
         required=("entities",),
         needs=("sketch_open",))
def _sketch_move(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.move needs entities")
    center = params.get("center")
    if center is not None:
        if not (isinstance(center, (list, tuple)) and len(center) == 2):
            raise CommandError("center must be [u,v]")
        center = (float(center[0]), float(center[1]))
    result = context.modeller.sketch_move(
        [str(v) for v in entities],
        dx=context.length(params.get("dx", 0.0), "dx"),
        dy=context.length(params.get("dy", 0.0), "dy"),
        angle_deg=context.angle(params.get("angle", 0.0), "move angle"),
        center=center,
        copy=bool(params.get("copy", False)),
        scale=float(params.get("scale", 1.0) or 1.0),
    )
    context.remember_entities({
        "curves": result.get("created", {}).get("curves", []),
        "points": result.get("created", {}).get("points", []),
    })
    return result


@command("sketch.scale", "cheap",
         "Scale sketch entities about a center (recreates geometry).",
         params={"entities": "[curve/point ids]", "scale": "number (>0)", "center": "[u,v]", "copy": "bool"},
         required=("entities", "scale"),
         needs=("sketch_open",))
def _sketch_scale(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(params)
    payload.setdefault("dx", 0.0)
    payload.setdefault("dy", 0.0)
    payload.setdefault("angle", 0.0)
    return _sketch_move(context, payload)



def _resolve_sketch_direction(context: CommandContext, value: Any, *, name: str) -> Tuple[float, float] | None:
    if value is None:
        return None
    if isinstance(value, str):
        # line id reference
        resolver = getattr(context.modeller, "sketch_line_direction", None)
        if resolver is None:
            raise CommandError(f"{name}: direction line references are not supported by this backend")
        return resolver(value)
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return (float(value[0]), float(value[1]))
    raise CommandError(f"{name} must be a [x,y] vector or a sketch line id")


# --- W1c3 sketch offset / project / trim / fillet / chamfer ----------------

@command("sketch.offset", "cheap",
         "Offset sketch entities by a distance (best-effort: lines, circles, arcs).",
         params={"entities": "[curve/point ids]", "distance": "mm", "construction": "bool"},
         required=("entities", "distance"),
         needs=("sketch_open",))
def _sketch_offset(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.offset needs entities")
    distance = context.length(params.get("distance", 0.0), "offset distance")
    result = context.modeller.sketch_offset(
        [str(v) for v in entities],
        distance_mm=distance,
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({
        "curves": result.get("created", {}).get("curves", []),
        "points": result.get("created", {}).get("points", []),
    })
    return {
        "created": result.get("created", {}),
        "offset": result.get("offset", distance),
        "source": result.get("source", [str(v) for v in entities]),
    }


@command("sketch.project", "cheap",
         "Project world points or sketch entity endpoints onto the active sketch plane.",
         params={"entities_or_points": "[[x,y,z] points or sketch entity ids]", "project_to": "str (optional plane hint)"},
         required=("entities_or_points",),
         needs=("sketch_open",))
def _sketch_project(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    items = params.get("entities_or_points")
    if isinstance(items, str):
        items = [items]
    if not items:
        raise CommandError("sketch.project needs entities or points")
    # Normalise: accept a flat list of point coords and entity ids mixed.
    flat: List[Any] = []
    for item in items:
        if isinstance(item, str):
            flat.append(item)
        elif isinstance(item, (list, tuple)):
            flat.append(list(item))
        else:
            raise CommandError("sketch.project items must be point lists or entity ids")
    result = context.modeller.sketch_project(flat, project_to=params.get("project_to"))
    context.remember_entities({
        "points": result.get("created", {}).get("points", []),
    })
    return {
        "created": result.get("created", {}),
        "count": result.get("count", len(result.get("created", {}).get("points", []))),
    }


@command("sketch.trim", "cheap",
         "Trim sketch entities at the given points (best-effort).",
         params={"entities": "[curve/point ids]", "trim_points": "[point ids or [u,v]]"},
         required=("entities", "trim_points"),
         needs=("sketch_open",))
def _sketch_trim(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.trim needs entities")
    trim_points = params.get("trim_points")
    if isinstance(trim_points, str):
        trim_points = [trim_points]
    if not trim_points:
        raise CommandError("sketch.trim needs trim points")
    result = context.modeller.sketch_trim(
        [str(v) for v in entities],
        trim_points=[str(v) if isinstance(v, str) else list(v) for v in trim_points],
    )
    created = result.get("created", {})
    context.remember_entities({
        "curves": created.get("curves", []),
        "points": created.get("points", []),
    })
    return {
        "trimmed": result.get("trimmed", [str(v) for v in entities]),
        "source": result.get("source", [str(v) for v in entities]),
        "created": created,
        "note": result.get("note", "sketch.trim is best-effort"),
    }


@command("sketch.fillet", "cheap",
         "Fillet sketch vertices (best-effort: replaces two lines meeting at a corner with an arc).",
         params={"vertices": "[point ids where two lines meet]", "radius": "mm", "construction": "bool"},
         required=("vertices", "radius"),
         needs=("sketch_open",))
def _sketch_fillet(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    vertices = params.get("vertices")
    if isinstance(vertices, str):
        vertices = [vertices]
    if not vertices:
        raise CommandError("sketch.fillet needs vertices")
    radius = context.length(params.get("radius", 0.0), "fillet radius")
    result = context.modeller.sketch_fillet(
        [str(v) for v in vertices],
        radius_mm=radius,
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({
        "curves": result.get("created", {}).get("curves", []),
        "points": result.get("created", {}).get("points", []),
    })
    return {
        "created": result.get("created", {}),
        "fillet_radius": result.get("fillet_radius", radius),
        "vertices": result.get("vertices", [str(v) for v in vertices]),
        "deleted": result.get("deleted", []),
    }


@command("sketch.chamfer", "cheap",
         "Chamfer sketch vertices (best-effort: replaces a corner with a short connecting segment).",
         params={"vertices": "[point ids where two lines meet]", "distance": "mm", "construction": "bool"},
         required=("vertices", "distance"),
         needs=("sketch_open",))
def _sketch_chamfer(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    vertices = params.get("vertices")
    if isinstance(vertices, str):
        vertices = [vertices]
    if not vertices:
        raise CommandError("sketch.chamfer needs vertices")
    distance = context.length(params.get("distance", 0.0), "chamfer distance")
    result = context.modeller.sketch_chamfer(
        [str(v) for v in vertices],
        distance_mm=distance,
        construction=bool(params.get("construction", False)),
    )
    context.remember_entities({
        "curves": result.get("created", {}).get("curves", []),
        "points": result.get("created", {}).get("points", []),
    })
    return {
        "created": result.get("created", {}),
        "chamfer_distance": result.get("chamfer_distance", distance),
        "vertices": result.get("vertices", [str(v) for v in vertices]),
        "deleted": result.get("deleted", []),
    }


@command("sketch.pattern.rectangular", "cheap",
         "Copy sketch entities in a rectangular grid (linear pattern).",
         params={"entities": "[curve/point ids]", "count": "int (>=1)", "spacing": "mm|expression",
                 "count2": "int (>=1, default 1)", "spacing2": "mm|expression",
                 "direction": "line id or [x,y]", "direction2": "line id or [x,y]",
                 "dir": "[x,y] vector (alias)", "dir2": "[x,y] vector (alias)",
                 "alignment": "left|center|right", "alignment2": "left|center|right",
                 "reversed": "bool", "reversed2": "bool"},
         required=("entities", "count", "spacing"),
         needs=("sketch_open",))
def _sketch_pattern_rectangular(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.pattern.rectangular needs entities")
    count = int(_required(params, "count"))
    spacing = context.length(_required(params, "spacing"), "spacing")
    count2 = int(params.get("count2", 1) or 1)
    spacing2 = context.length(params.get("spacing2", 0.0), "spacing2") if count2 > 1 else float(params.get("spacing2", 0.0) or 0.0)
    dir1 = _resolve_sketch_direction(context, params.get("direction", params.get("dir")), name="direction")
    dir2 = _resolve_sketch_direction(context, params.get("direction2", params.get("dir2")), name="direction2")
    result = context.modeller.sketch_pattern_rectangular(
        [str(v) for v in entities],
        count=count,
        spacing_mm=float(spacing),
        count2=count2,
        spacing2_mm=float(spacing2),
        dir1=dir1,
        dir2=dir2,
        alignment=str(params.get("alignment", "right")),
        alignment2=str(params.get("alignment2", "right")),
        reversed1=bool(params.get("reversed", False)),
        reversed2=bool(params.get("reversed2", False)),
    )
    context.remember_entities({"curves": result.get("created", {}).get("curves", []), "points": result.get("created", {}).get("points", [])})
    return {
        "created": result.get("created", {}),
        "instances": result.get("instances"),
        "source": result.get("source", []),
    }


@command("sketch.pattern.circular", "cheap",
         "Copy sketch entities around a center point.",
         params={"entities": "[curve/point ids]", "center": "[u,v] or point id", "count": "int (>=2)",
                 "angle": "deg (default 360)", "alignment": "left|center|right", "reversed": "bool"},
         required=("entities", "center", "count"),
         needs=("sketch_open",))
def _sketch_pattern_circular(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.pattern.circular needs entities")
    center = _required(params, "center")
    if isinstance(center, str):
        resolver = getattr(context.modeller, "sketch_point_xy", None)
        if resolver is None:
            raise CommandError("center point references are not supported by this backend")
        center = resolver(center)
    elif isinstance(center, (list, tuple)) and len(center) == 2:
        center = (float(center[0]), float(center[1]))
    else:
        raise CommandError("center must be [u,v] or a point id")
    result = context.modeller.sketch_pattern_circular(
        [str(v) for v in entities],
        center=(float(center[0]), float(center[1])),
        count=int(_required(params, "count")),
        angle_deg=context.angle(params.get("angle", 360.0), "pattern angle"),
        alignment=str(params.get("alignment", "right")),
        reversed_dir=bool(params.get("reversed", False)),
    )
    context.remember_entities({"curves": result.get("created", {}).get("curves", []), "points": result.get("created", {}).get("points", [])})
    return {
        "created": result.get("created", {}),
        "instances": result.get("instances"),
        "center": result.get("center"),
        "source": result.get("source", []),
    }


def _constraint_pair(params: Dict[str, Any], what: str):
    a = params.get("a")
    b = params.get("b")
    if a is None or b is None:
        raise CommandError(f"{what} needs a and b")
    return a, b


def _created_constraint(result: Dict[str, Any]) -> Dict[str, Any]:
    return {"created": {"constraints": [result["solidworks"]]},
            "constraint": result["constraint"], "entities": result["entities"]}


@command("sketch.constraint.horizontal_vertical", "cheap",
         "Make a line horizontal or vertical, or align two points.",
         params={"line": "str", "points": "list[str] (two point ids)",
                 "mode": "horizontal|vertical (inferred for a line)"},
         needs=("sketch_open",))
def _sketch_constraint_horizontal_vertical(context: CommandContext,
                                           params: Dict[str, Any]) -> Dict[str, Any]:
    mode = str(params.get("mode") or "").strip().lower()
    if mode not in ("", "horizontal", "vertical"):
        raise CommandError("mode must be horizontal or vertical")
    line = params.get("line")
    points = params.get("points")
    if line is not None:
        result = context.modeller.constrain_line_direction(line, mode or None)
        return _created_constraint(result)
    if points is None or len(points) != 2:
        raise CommandError("sketch.constraint.horizontal_vertical needs a line or two points")
    result = context.modeller.add_constraint(mode or "horizontal", list(points))
    return _created_constraint(result)


@command("sketch.constraint.coincident", "cheap",
         "Make two points, or a point and a curve, coincident.",
         params={"a": "point or curve id", "b": "point or curve id"},
         required=("a", "b"),
         needs=("sketch_open",))
def _sketch_constraint_coincident(context: CommandContext,
                                  params: Dict[str, Any]) -> Dict[str, Any]:
    a, b = _constraint_pair(params, "sketch.constraint.coincident")
    return _created_constraint(context.modeller.add_constraint("coincident", [a, b]))


@command("sketch.constraint.tangent", "cheap", "Make two curves tangent.",
         params={"a": "curve id", "b": "curve id"},
         required=("a", "b"),
         needs=("sketch_open",))
def _sketch_constraint_tangent(context: CommandContext,
                               params: Dict[str, Any]) -> Dict[str, Any]:
    a, b = _constraint_pair(params, "sketch.constraint.tangent")
    return _created_constraint(context.modeller.add_constraint("tangent", [a, b]))


@command("sketch.constraint.equal", "cheap", "Make two or more curves equal.",
         params={"a": "curve id", "b": "curve id", "curves": "list[str] (2..200)"},
         needs=("sketch_open",))
def _sketch_constraint_equal(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    curves = params.get("curves")
    if curves is None:
        a, b = _constraint_pair(params, "sketch.constraint.equal")
        curves = [a, b]
    if isinstance(curves, str):
        curves = [curves]
    if len(curves) < 2:
        raise CommandError("sketch.constraint.equal needs at least two curves")
    created = [context.modeller.add_constraint("equal", [curves[0], other])
               for other in curves[1:]]
    return {"created": {"constraints": [item["solidworks"] for item in created]},
            "constraint": "equal",
            "entities": [entity for item in created for entity in item["entities"]]}


@command("sketch.constraint.parallel", "cheap", "Make two lines parallel.",
         params={"a": "line id", "b": "line id"},
         required=("a", "b"),
         needs=("sketch_open",))
def _sketch_constraint_parallel(context: CommandContext,
                                params: Dict[str, Any]) -> Dict[str, Any]:
    a, b = _constraint_pair(params, "sketch.constraint.parallel")
    return _created_constraint(context.modeller.add_constraint("parallel", [a, b]))


@command("sketch.constraint.perpendicular", "cheap", "Make two lines perpendicular.",
         params={"a": "line id", "b": "line id"},
         required=("a", "b"),
         needs=("sketch_open",))
def _sketch_constraint_perpendicular(context: CommandContext,
                                     params: Dict[str, Any]) -> Dict[str, Any]:
    a, b = _constraint_pair(params, "sketch.constraint.perpendicular")
    return _created_constraint(context.modeller.add_constraint("perpendicular", [a, b]))


@command("sketch.constraint.midpoint", "cheap", "Tie a point to the middle of a line.",
         params={"point": "point id", "line": "line id", "a": "point or line",
                 "b": "line or point"},
         needs=("sketch_open",))
def _sketch_constraint_midpoint(context: CommandContext,
                                params: Dict[str, Any]) -> Dict[str, Any]:
    point = params.get("point")
    line = params.get("line")
    if point is None or line is None:
        point, line = _constraint_pair(params, "sketch.constraint.midpoint")
    return _created_constraint(context.modeller.add_constraint("midpoint", [point, line]))


@command("sketch.constraint.concentric", "cheap",
         "Make two curves concentric, or a point the centre of a curve.",
         params={"a": "curve or point id", "b": "curve or point id"},
         required=("a", "b"),
         needs=("sketch_open",))
def _sketch_constraint_concentric(context: CommandContext,
                                  params: Dict[str, Any]) -> Dict[str, Any]:
    a, b = _constraint_pair(params, "sketch.constraint.concentric")
    return _created_constraint(context.modeller.add_constraint("concentric", [a, b]))


@command("sketch.constraint.collinear", "cheap", "Make two lines collinear.",
         params={"a": "line id", "b": "line id"},
         required=("a", "b"),
         needs=("sketch_open",))
def _sketch_constraint_collinear(context: CommandContext,
                                 params: Dict[str, Any]) -> Dict[str, Any]:
    a, b = _constraint_pair(params, "sketch.constraint.collinear")
    return _created_constraint(context.modeller.add_constraint("collinear", [a, b]))


@command("sketch.constraint.symmetry", "cheap", "Make two entities symmetric about a line.",
         params={"a": "point or curve id", "b": "point or curve id", "line": "line id"},
         required=("a", "b", "line"),
         needs=("sketch_open",))
def _sketch_constraint_symmetry(context: CommandContext,
                                params: Dict[str, Any]) -> Dict[str, Any]:
    a, b = _constraint_pair(params, "sketch.constraint.symmetry")
    line = _required(params, "line")
    return _created_constraint(context.modeller.add_constraint("symmetry", [a, b, line]))


@command("sketch.constraint.fix", "cheap", "Fix points or curves in place.",
         params={"entity": "point or curve id", "entities": "list[str]",
                 "fixed": "bool (default true; false is refused)"},
         needs=("sketch_open",))
def _sketch_constraint_fix(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    fixed = params.get("fixed", True)
    if fixed is False:
        raise CommandError(
            "this adapter can add a fix relation but cannot remove one; delete and "
            "redraw the entity, or report review_required",
            review_required=True,
        )
    entities = params.get("entities")
    if entities is None:
        entity = params.get("entity")
        if entity is None:
            raise CommandError("sketch.constraint.fix needs entity or entities")
        entities = [entity]
    if isinstance(entities, str):
        entities = [entities]
    if not entities:
        raise CommandError("sketch.constraint.fix needs entity or entities")
    created = [context.modeller.add_constraint("fixed", [entity]) for entity in entities]
    return {"created": {"constraints": [item["solidworks"] for item in created]},
            "constraint": "fixed",
            "entities": [entity for item in created for entity in item["entities"]]}


@command("sketch.auto_constrain", "cheap",
         "Infer coincident and horizontal/vertical relations from measured geometry.",
         params={"tolerance": "mm (default 0.01)", "angle_tolerance": "deg (default 1)",
                 "dimensions": "bool (must be false: this adapter does not solve for dimensions)"},
         needs=("sketch_open",))
def _sketch_auto_constrain(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    if params.get("dimensions", True) is not False:
        raise CommandError(
            "sketch.auto_constrain cannot add the driving dimensions that make a profile "
            "fully constrained; pass dimensions: false and dimension the profile explicitly",
            review_required=True,
        )
    tolerance = context.length(params.get("tolerance", 0.01), "auto-constrain tolerance")
    angle = context.angle(params.get("angle_tolerance", 1.0), "auto-constrain angle tolerance")
    result = context.modeller.auto_constrain(tolerance, angle)
    return result


@command("sketch.dimension", "cheap", "Add and drive a sketch dimension.",
         params={"entities": "list[str]", "type": "length|distance|diameter|angle|horizontal|vertical",
                 "value": "mm|deg|expression", "name": "str (optional)"},
         required=("entities", "value"),
         needs=("sketch_open",))
def _sketch_dimension(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    entities = params.get("entities")
    if not entities:
        raise CommandError("sketch.dimension needs entities")
    if isinstance(entities, str):
        entities = [entities]
    kind = str(params.get("type") or "length").lower()
    value = _required(params, "value")
    resolved = context.angle(value, "dimension") if kind == "angle" else context.length(value, "dimension")
    label = context.dimension_label(params.get("name"))
    result = context.modeller.add_dimension(entities, kind, resolved, label)
    context.bind_dimension(label, value, "angle" if kind == "angle" else "length")
    return {"dimension": label, "type": kind, "value": resolved, "created": {"dimensions": [label]}}


@command("sketch.draw.dimensioned", "cheap",
         "Create a shape and its driving dimensions in one step.",
         params={"command": "sketch.* shape command", "params": "object",
                 "dimensions": "object, e.g. {width, height} or {diameter}"},
         required=("command",),
         needs=("sketch_open",))
def _sketch_draw_dimensioned(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    inner = params.get("command")
    if not inner:
        raise CommandError("sketch.draw.dimensioned needs an inner command")
    inner_params = dict(params.get("params") or {})
    result = execute_step(context, str(inner), inner_params)
    dimensions = params.get("dimensions") or {}
    applied: List[str] = []
    created = result.get("created") or {}
    if str(inner).startswith("sketch.rectangle"):
        sides = result.get("sides") or {}
        roles = {
            "width": [sides.get("right"), sides.get("left")],
            "height": [sides.get("bottom"), sides.get("top")],
        }
        for role, expression in dimensions.items():
            ids = roles.get(str(role))
            if not ids or any(entity is None for entity in ids):
                raise UnsupportedGeometry(f"the rectangle has no {role!r} dimension role")
            value = context.length(expression, role)
            label = context.dimension_label()
            context.modeller.add_dimension(ids, "distance", value, label)
            context.bind_dimension(label, expression, "length")
            applied.append(label)
    elif str(inner).startswith("sketch.circle"):
        circle = (created.get("curves") or [None])[0]
        if circle is None:
            raise CommandError("the circle command created no curve")
        for role, expression in dimensions.items():
            if str(role) not in {"diameter", "radius"}:
                raise UnsupportedGeometry(f"the circle has no {role!r} dimension role")
            if str(role) == "radius":
                raise UnsupportedGeometry(
                    "the SolidWorks backend supports diameter dimensions; use 'diameter'"
                )
            value = context.length(expression, "diameter")
            label = context.dimension_label()
            context.modeller.add_dimension([circle], "diameter", value, label)
            context.bind_dimension(label, expression, "length")
            applied.append(label)
    elif str(inner) == "sketch.line":
        line = (created.get("curves") or [None])[0]
        if line is None:
            raise CommandError("the line command created no curve")
        for role, expression in dimensions.items():
            if str(role) != "length":
                raise UnsupportedGeometry(f"the line has no {role!r} dimension role")
            value = context.length(expression, "length")
            label = context.dimension_label()
            context.modeller.add_dimension([line], "length", value, label)
            context.bind_dimension(label, expression, "length")
            applied.append(label)
    elif dimensions:
        raise UnsupportedGeometry(
            f"sketch.draw.dimensioned does not translate {inner!r} yet"
        )
    result["dimensions"] = applied
    return result


@command("sketch.finish", "cheap", "Close the open sketch.",
         params={"require_fully_constrained": "bool (default false)"},
         needs=("sketch_open",))
def _sketch_finish(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    if bool(params.get("require_fully_constrained", False)):
        status = context.modeller.sketch_status()
        if not status.get("fully_constrained"):
            raise CommandError(
                f"sketch is not fully constrained (status={status.get('constrained_status')}, dof={status.get('dof')})"
            )
    result = context.modeller.finish_sketch()
    context.finish_active_sketch(result)
    return result


@command("sketch.solve", "cheap", "Report the constraint state of the open sketch.",
         params={"require_fully_constrained": "bool (default false)"},
         needs=("sketch_open",))
def _sketch_solve(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    status = context.modeller.sketch_status()
    if bool(params.get("require_fully_constrained", False)):
        if not status.get("fully_constrained"):
            raise CommandError(
                f"sketch is not fully constrained (status={status.get('constrained_status')}, dof={status.get('dof')})"
            )
    return status


@command("sketch.inspect", "cheap", "List the entities created in a sketch.",
         params={"sketch": "str (optional)"})
def _sketch_inspect(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    name = str(params.get("sketch") or context.active_sketch or "")
    record = context.sketches.get(name)
    if record is None:
        raise CommandError(f"unknown sketch {name!r}")
    return {"sketch": name, "entities": list(record.get("entities") or []),
            "count": len(record.get("entities") or [])}


# ---------------------------------------------------------------------------
# Handlers: features
# ---------------------------------------------------------------------------


@command("solid.extrude", "cheap", "Extrude the last sketch as a boss or a cut.",
         params={"distance": "mm|expression", "through_all": "bool",
                 "operation": "new|join|cut|auto", "direction": "positive|negative|symmetric",
                 "name": "str (optional)"},
         needs=("finished_sketch",))
def _solid_extrude(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    through_all = bool(params.get("through_all", False))
    distance = 0.0
    if params.get("distance") is not None:
        distance = context.length(params["distance"], "extrude distance")
    elif not through_all:
        raise CommandError("solid.extrude needs distance (or through_all: true)")
    if distance <= 0 and not through_all:
        raise CommandError("extrude distance must be greater than zero")
    operation = str(params.get("operation") or "new").lower()
    direction = str(params.get("direction") or "positive").lower()
    name = context.feature_name(params.get("name"), "Extrude")
    result = context.modeller.extrude(distance, operation, direction, through_all, name)
    result.setdefault("through_all", bool(through_all))
    result.setdefault("distance_mm", distance)
    return result


@command("solid.revolve", "cheap", "Revolve the active sketch around an axis.",
         params={"angle": "deg|expression (default 360)", "operation": "new|join|cut|auto",
                 "direction": "positive|negative|symmetric", "axis": "axis name or {edge:[x,y,z]}",
                 "name": "str (optional)"},
         required=(),
         needs=("finished_sketch",))
def _solid_revolve(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    angle = context.angle(params.get("angle", 360.0), "revolve angle")
    if angle <= 0 or angle > 360.0:
        raise CommandError("revolve angle must be between 0 and 360 degrees")
    operation = str(params.get("operation") or "new").lower()
    direction = str(params.get("direction") or "positive").lower()
    axis = params.get("axis")
    name = context.feature_name(params.get("name"), "Revolve")
    result = context.modeller.revolve(angle, operation, direction, axis, name)
    result.setdefault("angle_deg", angle)
    return result


@command("solid.fillet", "cheap", "Round one or more edges selected by point.",
         params={"edges": "list[[x,y,z] mm]", "radius": "mm|expression", "name": "str (optional)"},
         required=("edges", "radius"),
         needs=("edge_pick",))
def _solid_fillet(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    edges = params.get("edges")
    if not edges:
        raise CommandError("solid.fillet needs edges")
    radius = context.length(_required(params, "radius"), "fillet radius")
    if radius <= 0:
        raise CommandError("fillet radius must be greater than zero")
    name = context.feature_name(params.get("name"), "Fillet")
    return context.modeller.fillet(edges, radius, name)


@command("solid.chamfer", "cheap", "Chamfer one or more edges selected by point.",
         params={"edges": "list[[x,y,z] mm]", "distance": "mm|expression", "name": "str (optional)"},
         required=("edges", "distance"),
         needs=("edge_pick",))
def _solid_chamfer(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    edges = params.get("edges")
    if not edges:
        raise CommandError("solid.chamfer needs edges")
    distance = context.length(_required(params, "distance"), "chamfer distance")
    if distance <= 0:
        raise CommandError("chamfer distance must be greater than zero")
    name = context.feature_name(params.get("name"), "Chamfer")
    return context.modeller.chamfer(edges, distance, name)


def _axis_ref(params: Dict[str, Any], key: str = "axis") -> Any:
    axis = params.get(key)
    if axis is None:
        raise CommandError(f"{key} is required")
    if isinstance(axis, str):
        return axis
    if isinstance(axis, dict):
        if "edge" in axis or "feature" in axis or "name" in axis:
            return axis
    if isinstance(axis, (list, tuple)) and len(axis) == 3:
        return list(axis)
    raise CommandError(f"{key} must be an axis name or a reference object")


def _direction_axis(direction: Any, what: str) -> tuple[Any, int]:
    # Accept axis names/refs or axis-aligned vectors like [1,0,0] / [-1,0,0].
    # Returns (axis_ref, sign). Sign flips spacing for negative axis-aligned vectors.
    if isinstance(direction, str) or isinstance(direction, dict):
        return direction, 1
    if isinstance(direction, (list, tuple)) and len(direction) == 3:
        vals = [float(v) for v in direction]
        nz = [(i, v) for i, v in enumerate(vals) if abs(v) > 1e-9]
        if len(nz) == 1:
            idx, v = nz[0]
            return ("X-Axis", "Y-Axis", "Z-Axis")[idx], (1 if v > 0 else -1)
        raise CommandError(
            f"{what} vector must be axis-aligned (e.g. [1,0,0]); arbitrary vectors need a named edge/axis reference")
    raise CommandError(f"{what} must be an axis name, edge reference, or axis-aligned vector")


@command("solid.mirror", "cheap", "Mirror features or bodies across a plane.",
         params={"features": "list[str] (optional)", "bodies": "list[str] (optional)",
                 "plane": "plane name (XY/XZ/YZ or ref plane)", "name": "str (optional)"},
         required=("plane",),
         needs=("body",))
def _solid_mirror(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    features = params.get("features") or []
    bodies = params.get("bodies") or []
    if not features and not bodies:
        raise CommandError("solid.mirror needs features or bodies")
    plane = _required(params, "plane")
    name = context.feature_name(params.get("name"), "Mirror")
    return context.modeller.mirror_features(plane, features or None, bodies or None, name)


@command("solid.combine", "cheap", "Combine solid bodies (add/subtract/intersect).",
         params={"operation": "add|subtract|intersect", "bodies": "list[str] (optional, defaults to all solids)",
                 "name": "str (optional)"},
         required=("operation",),
         needs=("body",))
def _solid_combine(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    operation = str(_required(params, "operation")).lower()
    bodies = params.get("bodies")
    name = context.feature_name(params.get("name"), "Combine")
    return context.modeller.combine(operation, bodies, name)


@command("solid.pattern.rectangular", "cheap", "Linear/rectangular pattern of features.",
         params={"features": "list[str]", "dir1|direction": "axis/edge ref name", "spacing1|spacing": "mm|expression",
                 "count1|count": "int", "dir2|direction2": "axis/edge ref name (optional)",
                 "spacing2": "mm|expression", "count2": "int (optional)", "name": "str (optional)"},
         required=("features",),
         needs=("body",))
def _solid_pattern_rectangular(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    features = params.get("features") or []
    if not features:
        raise CommandError("solid.pattern.rectangular needs features")
    direction = params.get("dir1", params.get("direction"))
    if direction is None:
        raise CommandError("solid.pattern.rectangular needs dir1/direction (axis or edge reference name)")
    direction, sign1 = _direction_axis(direction, "dir1")
    spacing = context.length(params.get("spacing1", params.get("spacing")), "spacing1") if (params.get("spacing1") is not None or params.get("spacing") is not None) else None
    if spacing is None:
        raise CommandError("solid.pattern.rectangular needs spacing1/spacing")
    spacing = spacing * sign1
    count = params.get("count1", params.get("count"))
    if count is None:
        raise CommandError("solid.pattern.rectangular needs count1/count")
    count = int(context.number(count, "count1"))
    direction2 = params.get("dir2", params.get("direction2"))
    sign2 = 1
    if direction2 is not None:
        direction2, sign2 = _direction_axis(direction2, "dir2")
    spacing2 = context.length(params.get("spacing2", 0.0), "spacing2") * sign2 if direction2 else 0.0
    count2 = int(context.number(params.get("count2", 1), "count2")) if direction2 else 1
    name = context.feature_name(params.get("name"), "LinearPattern")
    return context.modeller.pattern_linear(features, direction, spacing, count,
                                           direction2, spacing2, count2, name)


@command("solid.pattern.circular", "cheap", "Circular pattern of features around an axis.",
         params={"features": "list[str]", "axis": "axis name or {edge:[x,y,z]}", "count": "int",
                 "angle": "deg|expression (default 360)", "name": "str (optional)"},
         required=("features", "axis", "count"),
         needs=("body",))
def _solid_pattern_circular(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    features = params.get("features") or []
    if not features:
        raise CommandError("solid.pattern.circular needs features")
    axis = _axis_ref(params, "axis")
    count = int(context.number(_required(params, "count"), "count"))
    angle = context.angle(params.get("angle", 360.0), "angle")
    name = context.feature_name(params.get("name"), "CircularPattern")
    return context.modeller.pattern_circular(features, axis, count, angle, name)


@command("construct.plane.offset", "cheap", "Create a reference plane offset from a base plane.",
         params={"plane": "base plane name", "offset": "mm|expression", "name": "str (optional)",
                 "reverse": "bool (optional)"},
         required=("plane", "offset"),
         needs=())
def _construct_plane_offset(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    plane = _required(params, "plane")
    offset = context.length(_required(params, "offset"), "offset")
    name = context.feature_name(params.get("name"), "Plane")
    reverse = bool(params.get("reverse", False))
    return context.modeller.create_plane_offset(plane, offset, name, reverse)


@command("construct.axis.points", "cheap", "Create a reference axis through two points.",
         params={"point1": "[x,y,z] mm", "point2": "[x,y,z] mm", "name": "str (optional)"},
         required=("point1", "point2"),
         needs=())
def _construct_axis_points(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    p1 = _required(params, "point1")
    p2 = _required(params, "point2")
    if not (isinstance(p1, (list, tuple)) and len(p1) == 3 and isinstance(p2, (list, tuple)) and len(p2) == 3):
        raise CommandError("point1 and point2 must be [x,y,z]")
    name = context.feature_name(params.get("name"), "Axis")
    return context.modeller.create_axis(p1, p2, name)


@command("construct.point", "cheap", "Create a reference point.",
         params={"point": "[x,y,z] mm", "name": "str (optional)"},
         required=("point",),
         needs=())
def _construct_point(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    point = _required(params, "point")
    if not (isinstance(point, (list, tuple)) and len(point) == 3):
        raise CommandError("point must be [x,y,z]")
    name = context.feature_name(params.get("name"), "Point")
    return context.modeller.create_point(point, name)


# --- W3 sweep / loft / rib (remote-gated: COM signatures need real-SW verification) -

@command("solid.sweep", "medium",
         "Sweep a profile sketch along a path (best-effort: COM call only; needs a SolidWorks machine).",
         params={"profile": "finished sketch name", "path": "sketch name or edge reference",
                 "operation": "join|cut|intersection (default join)",
                 "direction": "positive|negative (default positive)",
                 "draft_angle": "deg|expression (default 0)",
                 "type": "solid|surface (default solid)", "name": "str (optional)"},
         required=("profile", "path"),
         needs=("body",))
def _solid_sweep(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    profile = _required(params, "profile")
    path = _required(params, "path")
    result = context.modeller.sweep(
        profile_sketch=str(profile),
        path=path,
        operation=str(params.get("operation", "join")),
        direction=str(params.get("direction", "positive")),
        draft_angle_deg=context.angle(params.get("draft_angle", 0.0), "draft angle"),
        operation_type=str(params.get("type", "solid")),
        name=context.feature_name(params.get("name"), "Sweep"),
    )
    return result


@command("solid.loft", "medium",
         "Loft between multiple profile sketches (best-effort: COM call only; needs a SolidWorks machine).",
         params={"profiles": "list[str] (at least 2 finished sketch names)",
                 "operation": "join|cut|intersection (default join)",
                 "guide_curves": "list of curve/edge refs (optional)",
                 "centerline": "curve/edge ref or [x,y,z] (optional)",
                 "smooth": "bool (default true)", "name": "str (optional)"},
         required=("profiles",),
         needs=("body",))
def _solid_loft(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    profiles = params.get("profiles") or []
    if not profiles or len(profiles) < 2:
        raise CommandError("solid.loft needs at least 2 profiles")
    result = context.modeller.loft(
        profiles=[str(p) for p in profiles],
        operation=str(params.get("operation", "join")),
        guide_curves=params.get("guide_curves"),
        centerline=params.get("centerline"),
        smooth=bool(params.get("smooth", True)),
        name=context.feature_name(params.get("name"), "Loft"),
    )
    return result


@command("solid.rib", "medium",
         "Add a rib from a sketch onto a lean-on face (best-effort: COM call only; needs a SolidWorks machine).",
         params={"sketch": "finished sketch name", "lean_on_face": "face id or name",
                 "thickness": "mm|expression", "direction": "same|opposite (default opposite)",
                 "draft_angle": "deg|expression (default 0)", "symmetric": "bool (default false)",
                 "name": "str (optional)"},
         required=("sketch", "lean_on_face", "thickness"),
         needs=("body",))
def _solid_rib(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    sketch = _required(params, "sketch")
    lean_on_face = _required(params, "lean_on_face")
    thickness = context.length(_required(params, "thickness"), "thickness")
    result = context.modeller.rib(
        sketch=str(sketch),
        lean_on_face=lean_on_face,
        rib_thickness_mm=thickness,
        rib_direction=str(params.get("direction", "opposite")),
        draft_angle_deg=context.angle(params.get("draft_angle", 0.0), "draft angle"),
        symmetric=bool(params.get("symmetric", False)),
                name=context.feature_name(params.get("name"), "Rib"),
    )
    return result


# --- W3 emboss/wrap (best-effort: COM wrap call; needs a SolidWorks machine) ---

@command("solid.emboss", "medium",
         "Wrap/emboss a sketch contour onto a target face (best-effort: COM call only; needs a SolidWorks machine).",
         params={"sketch": "finished sketch name", "face": "face id or name",
                 "thickness": "mm|expression (default 0)",
                 "type": "emboss|deboss (default emboss)",
                 "reverse": "bool (default false)", "name": "str (optional)"},
         required=("sketch", "face"),
         needs=("body",))
def _solid_emboss(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    sketch = _required(params, "sketch")
    face = _required(params, "face")
    thickness = context.length(params.get("thickness", 0.0), "thickness") if params.get("thickness") is not None else 0.0
    result = context.modeller.emboss(
        sketch=str(sketch),
        target_face=face,
        thickness_mm=thickness,
        emboss_type=str(params.get("type", "emboss")),
        reverse=bool(params.get("reverse", False)),
        name=context.feature_name(params.get("name"), "Emboss"),
    )
    return result


# --- W3 delete face (best-effort: COM delete-face call; needs a SolidWorks machine) ---

@command("solid.remove", "medium",
         "Delete a face (best-effort: COM call only; needs a SolidWorks machine).",
         params={"face": "face id or name", "refill": "bool (default true)",
                 "name": "str (optional)"},
         required=("face",),
         needs=("body",))
def _solid_remove(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    face = _required(params, "face")
    result = context.modeller.delete_face(
        face=face,
        refill=bool(params.get("refill", True)),
        name=context.feature_name(params.get("name"), "DeleteFace"),
    )
    return result


# --- W2b hole wizard (best-effort: simple/counterbore/clearance via cut extrude) ---

@command("solid.hole", "medium",
         "Best-effort hole: simple/counterbore/clearance via circle + cut extrude; countersink needs the SolidWorks Hole Wizard.",
         params={"sketch": "finished sketch name with hole-centre points",
                 "diameter": "mm|expression",
                 "type": "simple|counterbore|clearance (default simple)",
                 "depth": "mm|expression (optional; through_all if absent)",
                 "through_all": "bool (default false)",
                 "cb_diameter": "mm|expression (counterbore diameter)",
                 "cb_depth": "mm|expression (counterbore depth)",
                 "name": "str (optional)"},
         required=("sketch", "diameter"),
         needs=("body",))
def _solid_hole(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    sketch_name = _required(params, "sketch")
    diameter = context.length(_required(params, "diameter"), "diameter")
    hole_type = str(params.get("type", "simple")).lower()
    if hole_type not in {"simple", "counterbore", "clearance"}:
        raise CommandError(
            f"hole type {hole_type!r} is not supported by the best-effort path "
            "(countersink and other types need the SolidWorks Hole Wizard)"
        )
    through_all = bool(params.get("through_all", False))
    depth = context.length(params.get("depth"), "depth") if not through_all and params.get("depth") is not None else None
    cb_diameter = context.length(params.get("cb_diameter"), "cb_diameter") if hole_type == "counterbore" and params.get("cb_diameter") is not None else None
    cb_depth = context.length(params.get("cb_depth"), "cb_depth") if hole_type == "counterbore" and params.get("cb_depth") is not None else None
    if hole_type == "counterbore" and (cb_diameter is None or cb_depth is None):
        raise CommandError("counterbore holes require both cb_diameter and cb_depth")

    # Look up the source sketch plane and points.
    sk = context.sketches.get(sketch_name)
    if sk is None:
        raise CommandError(f"unknown sketch {sketch_name!r}")
    plane = sk.get("plane")
    if plane is None:
        raise CommandError(f"sketch {sketch_name!r} has no plane recorded")
    offset_mm = float(sk.get("offset_mm", 0.0))

    # Collect point coordinates from tracked sketch point IDs.
    tracked_ids = list(sk.get("point_ids") or [])
    entity_map = getattr(context.modeller, "_entities", {}) or {}
    points: List[Tuple[float, float]] = []
    for eid in tracked_ids:
        entity = entity_map.get(eid)
        if entity is not None and getattr(entity, "kind", "") == "point":
            points.append((float(entity.u), float(entity.v)))

    if not points:
        raise CommandError(f"sketch {sketch_name!r} has no points")

    hole_name = context.feature_name(params.get("name"), "Hole")
    # For counterbore, create the counterbore first then the drill hole.
    if hole_type == "counterbore":
        base_name = str(params.get("name") or "").strip()
        cb_name = f"{base_name}_Counterbore" if base_name else context.feature_name(None, "Counterbore")
        context.modeller.hole(
            plane=plane,
            offset_mm=offset_mm,
            points=points,
            diameter_mm=cb_diameter,
            hole_type="simple",
            depth_mm=cb_depth,
            name=cb_name,
        )
        context.modeller.hole(
            plane=plane,
            offset_mm=offset_mm,
            points=points,
            diameter_mm=diameter,
            hole_type="simple",
            depth_mm=depth,
            through_all=through_all or (depth is None),
            name=hole_name,
        )
        return {
            "feature": hole_name,
            "counterbore_feature": cb_name,
            "hole_type": hole_type,
            "diameter_mm": float(diameter),
            "cb_diameter_mm": float(cb_diameter),
            "cb_depth_mm": float(cb_depth),
            "points": points,
            "plane": plane,
        }

    result = context.modeller.hole(
        plane=plane,
        offset_mm=offset_mm,
        points=points,
        diameter_mm=diameter,
        hole_type=hole_type,
        depth_mm=depth,
        through_all=through_all,
        name=hole_name,
    )
    return {
        "feature": result.get("feature") or hole_name,
        "hole_type": hole_type,
        "diameter_mm": float(diameter),
        "through_all": bool(through_all),
        "depth_mm": float(depth) if depth is not None else None,
        "points": points,
        "plane": plane,
    }


# --- W2b shell (best-effort: COM shell/thicken call; needs a SolidWorks machine) ---

@command("solid.shell", "cheap",
         "Best-effort shell: offset faces inward by a thickness; needs the SolidWorks shell/thicken API.",
         params={"faces": "list of [x,y,z] points on faces to remove", "thickness": "mm|expression",
                 "name": "str (optional)"},
         required=("faces", "thickness"),
         needs=("body",))
def _solid_shell(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    faces = params.get("faces")
    if isinstance(faces, str):
        faces = [faces]
    if not faces:
        raise CommandError("solid.shell needs faces")
    thickness = context.length(_required(params, "thickness"), "thickness")
    result = context.modeller.shell(
        faces=[list(f) for f in faces],
        thickness_mm=thickness,
                name=context.feature_name(params.get("name"), "Shell"),
    )
    return result


# --- W2b draft (best-effort: COM draft call; needs a SolidWorks machine) ---

@command("solid.draft", "cheap",
         "Best-effort draft: taper selected faces by an angle; needs the SolidWorks draft API.",
         params={"faces": "list of [x,y,z] points on faces to draft",
                 "angle": "deg|expression",
                 "direction": "axis/plane ref (optional)",
                 "taper_in": "bool (default true)",
                 "name": "str (optional)"},
         required=("faces", "angle"),
         needs=("body",))
def _solid_draft(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    faces = params.get("faces")
    if isinstance(faces, str):
        faces = [faces]
    if not faces:
        raise CommandError("solid.draft needs faces")
    angle = context.angle(_required(params, "angle"), "draft angle")
    taper_in = bool(params.get("taper_in", True))
    direction = params.get("direction")
    result = context.modeller.draft(
        faces=[list(f) for f in faces],
        angle_deg=angle,
        direction=direction,
        taper_in=taper_in,
        name=context.feature_name(params.get("name"), "Draft"),
    )
    return result







@command("assembly.add_component", "medium", "Add a component from a part file to the assembly.",
         params={"path": "str (.sldprt/.sldasm path)",
                 "config": "str (default 'Default')",
                 "x": "mm|expression (optional)",
                 "y": "mm|expression (optional)",
                 "z": "mm|expression (optional)"},
         required=("path",),
         needs=("assembly",))
def _assembly_add_component(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = str(_required(params, "path"))
    config = str(params.get("config") or "Default")
    x = context.length(params.get("x") or 0.0, "component x")
    y = context.length(params.get("y") or 0.0, "component y")
    z = context.length(params.get("z") or 0.0, "component z")
    result = context.modeller.add_component(path, config, x, y, z)
    if isinstance(result, dict):
        return {"component": result.get("name"), **result}
    return {"component": result, "path": path, "config": config,
            "x_mm": x, "y_mm": y, "z_mm": z}


def _mate_args(context: CommandContext, params: Dict[str, Any],
               mate_type: str) -> Dict[str, Any]:
    entity1 = _required(params, "entity1")
    entity2 = _required(params, "entity2")
    if not isinstance(entity1, dict) or not isinstance(entity2, dict):
        raise CommandError("mate entities must be dicts with 'component' and 'face' or 'name'")
    distance_mm = (context.length(_required(params, "distance"), f"{mate_type} mate distance")
                   if mate_type == "distance" else None)
    return {
        "mate_type": mate_type,
        "entity1": entity1,
        "entity2": entity2,
        "align": str(params.get("align") or "closest"),
        "distance_mm": distance_mm,
        "flip": bool(params.get("flip") or False),
        "lock_rotation": bool(params.get("lock_rotation") or False),
    }


_MATE_ENTITY_DOCS = (
    "dict: {'component': name, 'face': {'type': 'plane'|'cylinder', "
    "'normal'|'axis'|'point'|'radius'?}} or {'component': name, 'name': ref_name}"
)


@command("assembly.mate.coincident", "medium",
         "Create a coincident mate between two deterministic assembly entities.",
         params={"entity1": _MATE_ENTITY_DOCS, "entity2": _MATE_ENTITY_DOCS,
                 "align": "aligned|anti_aligned|closest (default closest)",
                 "flip": "bool (optional)", "lock_rotation": "bool (optional)"},
         required=("entity1", "entity2"),
         needs=("assembly",))
def _assembly_mate_coincident(context: CommandContext,
                              params: Dict[str, Any]) -> Dict[str, Any]:
    return context.modeller.add_mate(**_mate_args(context, params, "coincident"))


@command("assembly.mate.concentric", "medium",
         "Create a concentric mate between two deterministic cylindrical entities.",
         params={"entity1": _MATE_ENTITY_DOCS, "entity2": _MATE_ENTITY_DOCS,
                 "align": "aligned|anti_aligned|closest (default closest)",
                 "flip": "bool (optional)", "lock_rotation": "bool (optional)"},
         required=("entity1", "entity2"),
         needs=("assembly",))
def _assembly_mate_concentric(context: CommandContext,
                              params: Dict[str, Any]) -> Dict[str, Any]:
    return context.modeller.add_mate(**_mate_args(context, params, "concentric"))


@command("assembly.mate.distance", "medium",
         "Create a distance mate between two deterministic assembly entities.",
         params={"entity1": _MATE_ENTITY_DOCS, "entity2": _MATE_ENTITY_DOCS,
                 "distance": "mm|expression (positive)",
                 "align": "aligned|anti_aligned|closest (default closest)",
                 "flip": "bool (optional)", "lock_rotation": "bool (optional)"},
         required=("entity1", "entity2", "distance"),
         needs=("assembly",))
def _assembly_mate_distance(context: CommandContext,
                            params: Dict[str, Any]) -> Dict[str, Any]:
    return context.modeller.add_mate(**_mate_args(context, params, "distance"))


@command("macro.run", "medium",
         "Run a trusted local SolidWorks macro (.swp/.swb) via RunMacro2. "
         "Disabled unless SOLIDWORKS_ALLOW_MACROS=1 and the path is inside an allowed root.",
         params={"path": "str (.swp/.swb path inside an allowed macro root)",
                 "module": "str (optional VBA module name)",
                 "procedure": "str (optional VBA procedure name)",
                 "timeout_s": "number (optional, default 120)"},
         required=("path",))
def _macro_run(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    path = str(_required(params, "path"))
    target = validate_macro_path(path)
    module = str(params.get("module") or "")
    procedure = str(params.get("procedure") or "")
    timeout_s = float(params.get("timeout_s") or 120.0)
    if timeout_s <= 0:
        raise CommandError("macro timeout_s must be greater than zero")
    owner = getattr(context.modeller, "session", None) or context.session
    runner = getattr(owner, "run_macro", None)
    if not callable(runner):
        raise CommandError("macro.run requires an active SolidWorks session")
    result = runner(str(target), module=module, procedure=procedure, timeout_s=timeout_s)
    return result if isinstance(result, dict) else {"path": str(target), "ok": True}


@command("surface.extrude", "medium", "Extrude the last sketch into a surface body.",
         params={"distance": "mm|expression", "direction": "positive|negative (default positive)",
                 "name": "str (optional)"},
         required=("distance",),
         needs=("finished_sketch",))
def _surface_extrude(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    distance = context.length(_required(params, "distance"), "extrude distance")
    if distance <= 0:
        raise CommandError("surface extrude distance must be greater than zero")
    direction = str(params.get("direction") or "positive").lower()
    if direction not in {"positive", "negative"}:
        raise CommandError(f"surface extrude direction {direction!r} is not supported")
    name = context.feature_name(params.get("name"), "Surface-Extrude")
    result = context.modeller.surface_extrude(distance, direction, name)
    result.setdefault("distance_mm", distance)
    return result


@command("surface.revolve", "medium", "Revolve the last sketch into a surface body (sketch needs a centerline).",
         params={"angle": "deg|expression (default 360)", "name": "str (optional)"},
         required=(),
         needs=("finished_sketch",))
def _surface_revolve(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    angle = context.angle(params.get("angle", 360.0), "revolve angle")
    if angle <= 0 or angle > 360.0:
        raise CommandError("revolve angle must be between 0 and 360 degrees")
    name = context.feature_name(params.get("name"), "Surface-Revolve")
    result = context.modeller.surface_revolve(angle, name)
    result.setdefault("angle_deg", angle)
    return result


# --- M4 timeline (best-effort: COM roll call; needs a SolidWorks machine) ---

@command("timeline.roll_to", "medium",
         "Roll the feature tree to a named feature (best-effort: COM call only; needs a SolidWorks machine).",
         params={"feature": "feature name", "location": "int (default 2)",
                 "name": "str (optional)"},
         required=("feature",),
         needs=("body",))
def _timeline_roll_to(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    feature = _required(params, "feature")
    location = int(params.get("location", 2))
    result = context.modeller.roll_to(feature=str(feature), location=location)
    return result


# --- M3.5 surface patch (best-effort: COM fill surface; needs a SolidWorks machine) ---

@command("surface.patch", "medium",
         "Create a filled/planar surface from the last sketch loop (best-effort: COM call only; needs a SolidWorks machine).",
         params={"resolution": "float (default 0.01)", "name": "str (optional)"},
         required=(),
         needs=("finished_sketch",))
def _surface_patch(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    resolution = float(params.get("resolution", 0.01))
    name = context.feature_name(params.get("name"), "Surface-Patch")
    result = context.modeller.surface_patch(resolution=resolution, name=name)
    return result


# --- M3.5 surface untrim (best-effort: COM call; needs a SolidWorks machine) ---

@command("surface.untrim", "medium",
         "Untrim a surface (best-effort: COM call only; needs a SolidWorks machine).",
         params={"face_untrim_type": "int (default 0)", "edge_untrim_type": "int (default 0)",
                 "distance": "mm|expression (default 0)", "merge": "bool (default true)",
                 "name": "str (optional)"},
         required=(),
         needs=("body",))
def _surface_untrim(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    distance = context.length(params.get("distance", 0.0), "distance") if params.get("distance") is not None else 0.0
    result = context.modeller.surface_untrim(
        face_untrim_type=int(params.get("face_untrim_type", 0)),
        edge_untrim_type=int(params.get("edge_untrim_type", 0)),
        distance_mm=distance,
        merge=bool(params.get("merge", True)),
        name=context.feature_name(params.get("name"), "Surface-Untrim"),
    )
    return result


# --- M3.5 surface ruled (best-effort: COM call; needs a SolidWorks machine) ---

@command("surface.ruled", "medium",
         "Create a ruled surface from an edge (best-effort: COM call only; needs a SolidWorks machine).",
         params={"edge": "edge id or name", "length": "mm|expression (default 10)",
                 "type": "int (default 0)", "flip_pull": "bool (default false)",
                 "flip_dir": "bool (default false)", "trim_and_sew": "bool (default false)",
                 "angle": "deg|expression (default 0)", "name": "str (optional)"},
         required=("edge",),
         needs=("body",))
def _surface_ruled(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    edge = _required(params, "edge")
    length = context.length(params.get("length", 10.0), "length")
    result = context.modeller.surface_ruled(
        edge=edge,
        length_mm=length,
        ruled_type=int(params.get("type", 0)),
        flip_pull=bool(params.get("flip_pull", False)),
        flip_dir=bool(params.get("flip_dir", False)),
        trim_and_sew=bool(params.get("trim_and_sew", False)),
        angle_deg=context.angle(params.get("angle", 0.0), "angle"),
        name=context.feature_name(params.get("name"), "Surface-Ruled"),
    )
    return result


# --- M3.5 surface sweep (best-effort: COM call; needs a SolidWorks machine) ---

@command("surface.sweep", "medium",
         "Sweep a profile sketch into a surface (best-effort: COM call only; needs a SolidWorks machine).",
         params={"profile": "finished sketch name", "path": "sketch name or edge reference",
                 "name": "str (optional)"},
         required=("profile", "path"),
         needs=("body",))
def _surface_sweep(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    profile = _required(params, "profile")
    path = _required(params, "path")
    result = context.modeller.surface_sweep(
        profile_sketch=str(profile), path=path,
        name=context.feature_name(params.get("name"), "Surface-Sweep"),
    )
    return result


# --- M3.5 surface trim (best-effort: COM call; needs a SolidWorks machine) ---

@command("surface.trim", "medium",
         "Trim surfaces (best-effort: COM call only; needs a SolidWorks machine).",
         params={"mutual": "bool (default true)", "split_system": "bool (default true)",
                 "split_linear": "bool (default false)", "remove_picked": "bool (default false)",
                 "sew": "bool (default true)", "name": "str (optional)"},
         required=(),
         needs=("body",))
def _surface_trim(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.surface_trim(
        mutual=bool(params.get("mutual", True)),
        split_system=bool(params.get("split_system", True)),
        split_linear=bool(params.get("split_linear", False)),
        remove_picked=bool(params.get("remove_picked", False)),
        sew=bool(params.get("sew", True)),
        name=context.feature_name(params.get("name"), "Surface-Trim"),
    )
    return result


# --- M3.5 surface offset/extend + replace face + stitch (IModelDoc2 methods) ---

@command("surface.offset", "medium",
         "Offset a surface (best-effort: COM call only; needs a SolidWorks machine).",
         params={"thickness": "mm|expression", "reverse": "bool (default false)",
                 "name": "str (optional)"},
         required=("thickness",),
         needs=("body",))
def _surface_offset(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    thickness = context.length(_required(params, "thickness"), "thickness")
    result = context.modeller.surface_offset(
        thickness_mm=thickness,
        reverse=bool(params.get("reverse", False)),
        name=context.feature_name(params.get("name"), "Surface-Offset"),
    )
    return result


@command("surface.extend", "medium",
         "Extend a surface (best-effort: COM call only; needs a SolidWorks machine).",
         params={"extend_linear": "bool (default true)", "end_condition": "int (default 0)",
                 "distance": "mm|expression (default 0)", "name": "str (optional)"},
         required=(),
         needs=("body",))
def _surface_extend(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    distance = context.length(params.get("distance", 0.0), "distance") if params.get("distance") is not None else 0.0
    result = context.modeller.surface_extend(
        extend_linear=bool(params.get("extend_linear", True)),
        end_condition=int(params.get("end_condition", 0)),
        distance_mm=distance,
        name=context.feature_name(params.get("name"), "Surface-Extend"),
    )
    return result


@command("solid.replace_face", "medium",
         "Replace a face (best-effort: COM call only; needs a SolidWorks machine).",
         params={"name": "str (optional)"},
         required=(),
         needs=("body",))
def _solid_replace_face(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.replace_face(
        name=context.feature_name(params.get("name"), "ReplaceFace"),
    )
    return result


@command("surface.stitch", "medium",
         "Stitch/knit surfaces into a solid (best-effort: COM call only; needs a SolidWorks machine).",
         params={"name": "str (optional)"},
         required=(),
         needs=("body",))
def _surface_stitch(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.surface_stitch(
        name=context.feature_name(params.get("name"), "Surface-Stitch"),
    )
    return result


# --- M3.5 surface thicken (best-effort: tries IModelDoc2 + FeatureManager) ---

@command("surface.thicken", "medium",
         "Thicken a surface into a solid (best-effort: COM call only; needs a SolidWorks machine).",
         params={"thickness": "mm|expression", "direction": "int (default 0)",
                 "face_index": "int (default 0)", "fill_volume": "bool (default false)",
                 "name": "str (optional)"},
         required=("thickness",),
         needs=("body",))
def _surface_thicken(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    thickness = context.length(_required(params, "thickness"), "thickness")
    result = context.modeller.thicken(
        thickness_mm=thickness,
        direction=int(params.get("direction", 0)),
        face_index=int(params.get("face_index", 0)),
        fill_volume=bool(params.get("fill_volume", False)),
        name=context.feature_name(params.get("name"), "Thicken"),
    )
    return result


# --- M3.5 surface loft (best-effort: IModelDoc2.InsertLoftRefSurface) ---

@command("surface.loft", "medium",
         "Loft profiles into a surface (best-effort: COM call only; needs a SolidWorks machine).",
         params={"closed": "bool (default false)", "keep_tangency": "bool (default true)",
                 "force_non_rational": "bool (default false)", "name": "str (optional)"},
         required=(),
         needs=("body",))
def _surface_loft(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.surface_loft(
        closed=bool(params.get("closed", False)),
        keep_tangency=bool(params.get("keep_tangency", True)),
        force_non_rational=bool(params.get("force_non_rational", False)),
        name=context.feature_name(params.get("name"), "Surface-Loft"),
    )
    return result


# --- M3.5 surface cut (best-effort: IModelDoc2.InsertCutSurface) ---

@command("surface.cut", "medium",
         "Cut a surface with another surface (best-effort: COM call only; needs a SolidWorks machine).",
         params={"flip": "bool (default false)", "keep_piece_index": "int (default 0)",
                 "name": "str (optional)"},
         required=(),
         needs=("body",))
def _surface_cut(context: CommandContext, params: Dict[str, Any]) -> Dict[str, Any]:
    result = context.modeller.surface_cut(
        flip=bool(params.get("flip", False)),
        keep_piece_index=int(params.get("keep_piece_index", 0)),
        name=context.feature_name(params.get("name"), "Surface-Cut"),
    )
    return result
