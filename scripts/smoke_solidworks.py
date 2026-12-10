"""SolidWorks adapter smoke test for the M2 acceptance parts.

Run this on a Windows machine with SolidWorks 2026 (or a best-effort newer
version) and a matching 64-bit Python with ``pywin32`` installed::

    python scripts/smoke_solidworks.py
    python scripts/smoke_solidworks.py --output-dir output/smoke_solidworks

It drives the same MCP tool surface the bridges use:

1. 40 x 30 x 20 mm box -> 24,000 mm3, one closed body, save, export, reopen.
2. 80 x 50 x 6 mm plate, four through Ø6 holes and a 3 mm edge fillet -> the
   measured volume drops by the hole and fillet volumes.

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

SCRIPTS_DIR = Path(__file__).resolve().parent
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


def run(output_dir: Path, fillet: bool = True) -> Dict[str, Any]:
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
        Path(__file__).resolve().parent.parent / "output" / "smoke_solidworks"))
    parser.add_argument("--no-fillet", action="store_true",
                        help="skip the edge fillet (use when the pick is under review)")
    args = parser.parse_args(argv)

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        result = run(output_dir, fillet=not args.no_fillet)
    except api.SolidWorksUnavailable as exc:
        print(f"[unavailable] {exc}", file=sys.stderr)
        return 2
    except SmokeFailure as exc:
        print(f"[fail] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - surface COM failures plainly
        print(f"[fail] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    report_path = output_dir / "smoke_solidworks.json"
    report_path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(f"[done] {result['volume_mm3']:.1f} mm3; report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
