"""SolidWorks adapter smoke test for the M2 acceptance parts.

Run this on a Windows machine with SolidWorks 2026 (or a best-effort newer
version) and a matching 64-bit Python with ``pywin32`` installed::

    python scripts/solidworks/smoke_solidworks.py
    python scripts/solidworks/smoke_solidworks.py --output-dir output/smoke_solidworks
    python scripts/solidworks/smoke_solidworks.py --probe
    python scripts/solidworks/smoke_solidworks.py --case wave-a

``--probe`` prints the SolidWorks build, the part template and the adapter
version without building anything (M0 check). ``--case wave-a`` builds the
rounded-corner plate that exercises arcs and auto-constrain; a failed volume
usually means the profile is still open (relations did not weld the corners)
rather than that the arcs were created wrongly. ``--case wave-b`` builds a
hexagonal plate with a through slot, which exercises polygons, slots, tangency
and equal relations in one part.

It drives the same MCP tool surface the bridges use:

1. 40 x 30 x 20 mm box -> 24,000 mm3, one closed body, save, export, reopen.
2. 80 x 50 x 6 mm plate, four through Ø6 holes and a 3 mm edge fillet -> the
   measured volume drops by the hole and fillet volumes.
3. ``--case wave-a``: 80 x 50 x 6 mm plate with 10 mm rounded corners ->
   (80*50 - (4 - pi)*10^2) * 6 = 23,484.96 mm3.

Exit codes: 0 pass, 2 SolidWorks/pywin32 unavailable, 1 geometry or assertion
failure. A JSON report is written next to the artifacts.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import solidworks_api as api  # noqa: E402
import solidworks_mcp_server as server  # noqa: E402


class SmokeFailure(RuntimeError):
    """A model was built but did not meet the expected measurement."""


def _payload(response: Dict[str, Any]) -> Dict[str, Any]:
    result = response.get("result") or {}
    blocks = result.get("content") or []
    text = blocks[0].get("text") if blocks else "{}"
    data = json.loads(text or "{}")
    if result.get("isError"):
        message = str(data.get("error") or data)
        if message.startswith("SolidWorks unavailable"):
            raise api.SolidWorksUnavailable(message)
        raise SmokeFailure(message)
    return data


def call(srv: server.SolidWorksServer, tool: str, arguments: Optional[Dict[str, Any]] = None,
         ) -> Dict[str, Any]:
    return _payload(srv.handle({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments or {}},
    }))


def close(actual: float, expected: float, tolerance: float = 0.02) -> bool:
    return abs(actual - expected) <= abs(expected) * tolerance


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)


def measure(srv: server.SolidWorksServer) -> Dict[str, Any]:
    data = call(srv, "measure", {})
    require(bool(data.get("closed")), "measure reported an open or invalid solid")
    require(int((data.get("total") or {}).get("body_count") or 0) >= 1,
            "measure reported no solid body")
    volume = (data.get("total") or {}).get("volume_mm3")
    require(isinstance(volume, (int, float)) and volume > 0,
            "measure reported no positive volume")
    return data


def volume_of(data: Dict[str, Any]) -> float:
    return float((data.get("total") or {}).get("volume_mm3") or 0.0)


def step(name: str, details: Dict[str, Any], report: list) -> None:
    entry = {"step": name, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **details}
    report.append(entry)
    print(f"[ok] {name}: {json.dumps(details, default=str)}")


def probe() -> Dict[str, Any]:
    """Report the SolidWorks build and template the machine will use (M0 check)."""
    session = api.SolidWorksSession()
    try:
        session.connect()
        info: Dict[str, Any] = {
            "adapter": api.ADAPTER_VERSION,
            "solidworks_version": session.version,
            "session_template": session.template or "",
            "visible": session.visible,
        }
        try:
            def _tmpl():
                return str(session.app.GetUserPreferenceStringValue(api.SW_DEFAULT_TEMPLATE_PART) or "")
            info["default_part_template"] = session.call(_tmpl)
        except Exception as exc:  # noqa: BLE001 - report, do not fail the probe
            info["default_part_template"] = f"<unreadable: {exc}>"
        return info
    finally:
        try:
            session.exit()
        except Exception:
            pass


def run_wave_a(output_dir: Path) -> Dict[str, Any]:
    """Wave A: arcs, ellipse and rounded-rectangle profile through the real COM calls."""
    srv = server.SolidWorksServer()
    report: list = []
    outputs: Dict[str, str] = {}

    try:
        call(srv, "new_design", {})
        call(srv, "batch", {"commands": [
            {"command": "sketch.create", "params": {"plane": "XY", "name": "RoundedSketch"}},
            {"command": "sketch.rectangle.rounded",
             "params": {"p0": [-40, -25], "p1": [40, 25], "radius": 10}},
            {"command": "sketch.auto_constrain", "params": {"dimensions": False}},
            {"command": "sketch.solve", "params": {}},
            {"command": "sketch.finish", "params": {}},
            {"command": "solid.extrude",
             "params": {"distance": 6, "operation": "new", "name": "RoundedPlate"}},
        ]})
        plate = measure(srv)
        area = 80.0 * 50.0 - (4.0 - math.pi) * 10.0 ** 2
        expected = area * 6.0
        require(close(volume_of(plate), expected, tolerance=0.02),
                f"rounded plate volume {volume_of(plate):.1f} mm3 is not "
                f"{expected:.1f} mm3 (open profile or wrong arc sweep)")
        step("rounded_plate", {"volume_mm3": volume_of(plate),
                               "expected_mm3": expected,
                               "radius_mm": 10.0}, report)

        plate_native = output_dir / "SmokeRoundedPlate.sldprt"
        plate_step = output_dir / "SmokeRoundedPlate.step"
        call(srv, "save", {"path": str(plate_native)})
        call(srv, "export", {"path": str(plate_step)})
        outputs["rounded_plate_sldprt"] = str(plate_native)
        outputs["rounded_plate_step"] = str(plate_step)

        return {
            "ok": True,
            "case": "wave-a",
            "adapter": api.ADAPTER_VERSION,
            "volume_mm3": volume_of(plate),
            "outputs": outputs,
            "steps": report,
        }
    finally:
        try:
            call(srv, "close_design", {})
        except Exception:
            pass


def run_wave_b(output_dir: Path) -> Dict[str, Any]:
    """Wave B/C: polygon plus slot profile through the real COM calls."""
    srv = server.SolidWorksServer()
    report: list = []
    outputs: Dict[str, str] = {}

    try:
        call(srv, "new_design", {})
        call(srv, "batch", {"commands": [
            {"command": "sketch.create", "params": {"plane": "XY", "name": "HexPlateSketch"}},
            {"command": "sketch.polygon.inscribed",
             "params": {"center": [0, 0], "radius": 40, "sides": 6}},
            {"command": "sketch.solve", "params": {}},
            {"command": "sketch.finish", "params": {}},
            {"command": "solid.extrude",
             "params": {"distance": 10, "operation": "new", "name": "HexPlate"}},
        ]})
        plate = measure(srv)
        hex_area = 1.5 * math.sqrt(3.0) * 40.0 ** 2
        expected_plate = hex_area * 10.0
        require(close(volume_of(plate), expected_plate, tolerance=0.02),
                f"hexagonal plate volume {volume_of(plate):.1f} mm3 is not "
                f"{expected_plate:.1f} mm3 (polygon did not close)")

        call(srv, "batch", {"commands": [
            {"command": "sketch.create",
             "params": {"plane": "XY", "offset": 10, "name": "SlotSketch"}},
            {"command": "sketch.slot.center_to_center",
             "params": {"p0": [-10, 0], "p1": [10, 0], "width": 12}},
            {"command": "sketch.solve", "params": {}},
            {"command": "sketch.finish", "params": {}},
            {"command": "solid.extrude",
             "params": {"through_all": True, "operation": "cut",
                        "direction": "negative", "name": "Slot"}},
        ]})
        slotted = measure(srv)
        slot_area = 20.0 * 12.0 + math.pi * 6.0 ** 2
        expected_slot = slot_area * 10.0
        expected_final = expected_plate - expected_slot
        require(close(volume_of(slotted), expected_final, tolerance=0.02),
                f"slotted plate volume {volume_of(slotted):.1f} mm3 is not "
                f"{expected_final:.1f} mm3 (slot arcs or tangency wrong)")
        step("hex_plate_slotted", {
            "volume_mm3": volume_of(slotted),
            "plate_mm3": expected_plate,
            "slot_mm3": expected_slot,
        }, report)

        require(call(srv, "validate", {}).get("ok"), "validate rejected the slotted plate")
        plate_native = output_dir / "SmokeHexPlate.sldprt"
        plate_step = output_dir / "SmokeHexPlate.step"
        call(srv, "save", {"path": str(plate_native)})
        call(srv, "export", {"path": str(plate_step)})
        outputs["hex_plate_sldprt"] = str(plate_native)
        outputs["hex_plate_step"] = str(plate_step)

        return {
            "ok": True,
            "case": "wave-b",
            "adapter": api.ADAPTER_VERSION,
            "volume_mm3": volume_of(slotted),
            "outputs": outputs,
            "steps": report,
        }
    finally:
        try:
            call(srv, "close_design", {})
        except Exception:
            pass


def run(output_dir: Path, fillet: bool = True, case: str = "all") -> Dict[str, Any]:
    if case == "wave-a":
        return run_wave_a(output_dir)
    if case == "wave-b":
        return run_wave_b(output_dir)

    srv = server.SolidWorksServer()
    report: list = []
    outputs: Dict[str, str] = {}

    try:
        call(srv, "new_design", {})
        call(srv, "batch", {"commands": [
            {"command": "sketch.create", "params": {"plane": "XY", "name": "BoxSketch"}},
            {"command": "sketch.rectangle.center",
             "params": {"center": [0, 0], "corner": [20, 15]}},
            {"command": "sketch.solve", "params": {}},
            {"command": "sketch.finish", "params": {}},
            {"command": "solid.extrude",
             "params": {"distance": 20, "operation": "new", "name": "Box"}},
        ]})
        box = measure(srv)
        require(close(volume_of(box), 24000.0),
                f"box volume {volume_of(box):.1f} mm3 is not 24,000 mm3")
        step("box", {"volume_mm3": volume_of(box), "bodies": box["total"]["body_count"]}, report)

        box_native = output_dir / "SmokeBox.sldprt"
        box_step = output_dir / "SmokeBox.step"
        call(srv, "save", {"path": str(box_native)})
        call(srv, "export", {"path": str(box_step)})
        call(srv, "close_design", {})
        call(srv, "open", {"path": str(box_native)})
        reopened = measure(srv)
        require(close(volume_of(reopened), volume_of(box)),
                f"reopened volume {volume_of(reopened):.1f} != {volume_of(box):.1f}")
        outputs["box_sldprt"] = str(box_native)
        outputs["box_step"] = str(box_step)
        step("box_round_trip", {"volume_mm3": volume_of(reopened)}, report)

        call(srv, "new_design", {})
        call(srv, "batch", {"commands": [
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
            {"command": "solid.extrude",
             "params": {"distance": "T", "operation": "new", "name": "Plate"}},
        ]})
        solid_plate = measure(srv)
        require(close(volume_of(solid_plate), 24000.0),
                f"solid plate volume {volume_of(solid_plate):.1f} mm3 is not 24,000 mm3")
        step("plate_solid", {"volume_mm3": volume_of(solid_plate)}, report)

        call(srv, "batch", {"commands": [
            {"command": "parameters.add", "params": {"name": "HOLE_D", "expression": "6 mm"}},
            {"command": "parameters.add", "params": {"name": "HOLE_HX", "expression": "30 mm"}},
            {"command": "parameters.add", "params": {"name": "HOLE_HY", "expression": "15 mm"}},
            {"command": "sketch.create",
             "params": {"plane": "XY", "offset": "T", "name": "HoleSketch"}},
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
            {"command": "sketch.dimension", "params": {
                "entities": ["c1.center"], "type": "horizontal", "value": "HOLE_HX"}},
            {"command": "sketch.dimension", "params": {
                "entities": ["c1.center"], "type": "vertical", "value": "HOLE_HY"}},
            {"command": "sketch.dimension", "params": {
                "entities": ["c2.center"], "type": "horizontal", "value": "HOLE_HX"}},
            {"command": "sketch.dimension", "params": {
                "entities": ["c2.center"], "type": "vertical", "value": "HOLE_HY"}},
            {"command": "sketch.dimension", "params": {
                "entities": ["c3.center"], "type": "horizontal", "value": "HOLE_HX"}},
            {"command": "sketch.dimension", "params": {
                "entities": ["c3.center"], "type": "vertical", "value": "HOLE_HY"}},
            {"command": "sketch.dimension", "params": {
                "entities": ["c4.center"], "type": "horizontal", "value": "HOLE_HX"}},
            {"command": "sketch.dimension", "params": {
                "entities": ["c4.center"], "type": "vertical", "value": "HOLE_HY"}},
            {"command": "sketch.solve", "params": {}},
            {"command": "sketch.finish", "params": {}},
            {"command": "solid.extrude", "params": {
                "through_all": True, "operation": "cut",
                "direction": "negative", "name": "MountingHoles"}},
        ]})
        drilled = measure(srv)
        expected_holes = 4.0 * math.pi * 3.0 ** 2 * 6.0
        expected_drilled = 24000.0 - expected_holes
        require(close(volume_of(drilled), expected_drilled, tolerance=0.01),
                f"drilled volume {volume_of(drilled):.1f} mm3 is not "
                f"{expected_drilled:.1f} mm3")
        topology = call(srv, "body_topology", {"faces": "cylinders"})
        cylinders = [face for body in topology.get("bodies", [])
                     for face in body.get("faces", []) if face.get("type") == "cylinder"]
        require(len(cylinders) == 4,
                f"expected 4 hole cylinders, found {len(cylinders)}")
        for face in cylinders:
            require(close(float(face.get("radius") or 0.0), 3.0, tolerance=0.02),
                    f"hole radius {face.get('radius')} mm is not 3 mm")
        step("plate_drilled", {
            "volume_mm3": volume_of(drilled),
            "hole_volume_mm3": expected_holes,
            "cylinders": len(cylinders),
        }, report)

        final = drilled
        if fillet:
            call(srv, "execute", {"command": "solid.fillet", "params": {
                "edges": [[0, 25, 6]],
                "radius": 3,
                "name": "TopFillet"}})
            final = measure(srv)
            removed = volume_of(drilled) - volume_of(final)
            require(removed > 1.0, "fillet did not remove any material")
            require(removed < 5000.0, f"fillet removed an implausible {removed:.1f} mm3")
            step("plate_fillet", {"volume_mm3": volume_of(final),
                                  "removed_mm3": removed}, report)

        require(call(srv, "validate", {}).get("ok"), "validate rejected the plate")
        plate_native = output_dir / "SmokePlate.sldprt"
        plate_step = output_dir / "SmokePlate.step"
        call(srv, "save", {"path": str(plate_native)})
        call(srv, "export", {"path": str(plate_step)})
        outputs["plate_sldprt"] = str(plate_native)
        outputs["plate_step"] = str(plate_step)

        document = srv.document
        solidworks_version = ""
        if document is not None and getattr(document, "session", None) is not None:
            solidworks_version = str(getattr(document.session, "version", "") or "")

        return {
            "ok": True,
            "adapter": api.ADAPTER_VERSION,
            "solidworks_version": solidworks_version,
            "volume_mm3": volume_of(final),
            "outputs": outputs,
            "steps": report,
        }
    finally:
        try:
            call(srv, "close_design", {})
        except Exception:
            pass


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default=str(
        Path(__file__).resolve().parent.parent.parent / "output" / "smoke_solidworks"))
    parser.add_argument("--no-fillet", action="store_true",
                        help="skip the edge fillet (use when the pick is under review)")
    parser.add_argument("--case", default="all", choices=("all", "wave-a", "wave-b"),
                        help="which acceptance part to build (default: the M2 box and plate)")
    parser.add_argument("--probe", action="store_true",
                        help="only report the SolidWorks version and part template, then exit")
    args = parser.parse_args(argv)

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    if args.probe:
        try:
            info = probe()
        except api.SolidWorksUnavailable as exc:
            print(f"[unavailable] {exc}", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - surface COM failures plainly
            print(f"[fail] {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(info, indent=2, default=str))
        return 0

    try:
        result = run(output_dir, fillet=not args.no_fillet, case=args.case)
    except api.SolidWorksUnavailable as exc:
        print(f"[unavailable] {exc}", file=sys.stderr)
        return 2
    except SmokeFailure as exc:
        print(f"[fail] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - surface COM failures plainly
        print(f"[fail] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    report_name = ("smoke_solidworks.json" if args.case == "all"
                   else f"smoke_solidworks_{args.case.replace('-', '_')}.json")
    report_path = output_dir / report_name
    report_path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(f"[done] {result['volume_mm3']:.1f} mm3; report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
