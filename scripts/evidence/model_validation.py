"""Post-build validation for Codex ACP/SolidCraft models.

The validator combines three kinds of evidence:

  * artifact checks (native file, STEP file, SolidCraft validation JSON)
  * geometry/topology checks (body count, closed bodies, positive volume, bbox)
  * drawing requirements (overall dimensions and dimensions that can be checked)

It is intentionally conservative: a requirement that cannot be checked is
reported as ``unchecked`` rather than silently passing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable


def _load_json(path: str | Path | None) -> dict:
    if not path:
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _bodies(measure_data: dict | None) -> list[dict]:
    if not isinstance(measure_data, dict):
        return []
    bodies = measure_data.get("bodies")
    if isinstance(bodies, list):
        return [body for body in bodies if isinstance(body, dict)]
    body = measure_data.get("body")
    return [body] if isinstance(body, dict) else []


def _bbox_of(bodies: Iterable[dict]) -> dict | None:
    mins: list[float] = []
    maxs: list[float] = []
    for body in bodies:
        bbox = body.get("bbox") or {}
        lo = bbox.get("min")
        hi = bbox.get("max")
        if not (isinstance(lo, list) and isinstance(hi, list) and len(lo) == 3 and len(hi) == 3):
            continue
        if not mins:
            mins = [float(v) for v in lo]
            maxs = [float(v) for v in hi]
        else:
            mins = [min(mins[i], float(lo[i])) for i in range(3)]
            maxs = [max(maxs[i], float(hi[i])) for i in range(3)]
    if not mins:
        return None
    return {"min": mins, "max": maxs}


def _bbox_size(bbox: dict | None) -> list[float] | None:
    if not bbox:
        return None
    try:
        return [float(bbox["max"][i]) - float(bbox["min"][i]) for i in range(3)]
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _close_enough(actual: float, expected: float, tolerance: float = 0.5, relative: float = 0.01) -> bool:
    return abs(actual - expected) <= max(tolerance, abs(expected) * relative)


def validate_artifacts(
    sc_path: str | Path | None = None,
    step_path: str | Path | None = None,
    validation_path: str | Path | None = None,
) -> dict:
    """Check that the expected output files exist and are non-empty."""
    checks: list[dict] = []
    findings: list[str] = []
    for name, path, minimum in (
        ("native_sc", sc_path, 100),
        ("step", step_path, 100),
        ("solidcraft_validation", validation_path, 2),
    ):
        if path is None:
            # Optional artifact: absence is not a failure.  The caller may write
            # the validation report after the geometry checks complete.
            continue
        candidate = Path(path)
        exists = candidate.is_file()
        size = candidate.stat().st_size if exists else 0
        ok = exists and size >= minimum
        checks.append(
            {
                "name": name,
                "ok": ok,
                "path": str(candidate),
                "size_bytes": size,
                "detail": "ok" if ok else ("missing" if not exists else "empty/too small"),
            }
        )
        if not ok:
            findings.append(f"{name} artifact is missing or empty: {candidate}")
    return {"ok": all(check["ok"] for check in checks), "checks": checks, "findings": findings}


def _requirements_from_evidence(evidence: dict | None) -> list[dict]:
    requirements: list[dict] = []
    if not evidence:
        return requirements
    index = 0
    note_index = 0
    for document in evidence.get("documents", []):
        for dim in document.get("dimensions", []):
            nominal_mm = dim.get("nominal_mm")
            if nominal_mm is None:
                continue
            index += 1
            requirements.append(
                {
                    "id": f"D{index}",
                    "source_document": document.get("name"),
                    "source_text": dim.get("text"),
                    "kind": dim.get("kind") or "linear",
                    "nominal_mm": nominal_mm,
                    "tolerance_mm": dim.get("tolerance_mm"),
                    "count": dim.get("count") or 1,
                    "status": "unchecked",
                    "detail": "No feature-level check is available for this dimension.",
                }
            )
        for constraint in document.get("assembly_constraints", []):
            note_index += 1
            requirements.append(
                {
                    "id": f"N{note_index}",
                    "source_document": document.get("name"),
                    "source_text": constraint.get("text"),
                    "kind": constraint.get("kind") or "assembly_note",
                    "nominal_mm": None,
                    "status": "unchecked",
                    "detail": "Assembly note requires visual/interference review.",
                }
            )
    return requirements


def _expected_body_count(evidence: dict | None, explicit: int | None) -> int | None:
    if explicit is not None:
        return int(explicit)
    if not evidence:
        return None
    if evidence.get("document_type") == "assembly":
        components = evidence.get("components") or evidence.get("assembly_items") or []
        if components:
            return len(components)
        return 2
    return 1


def _assembly_contact_check(evidence: dict | None, bodies: list[dict]) -> dict | None:
    """Check that separate assembly bodies actually touch instead of floating apart.

    Measurement data only gives bounding boxes, so this is deliberately coarse:
    two boxes must overlap or touch on every axis and have positive overlap on
    at least two axes.  That is consistent with face contact without pretending
    to prove the exact bonded surface.
    """
    if not isinstance(evidence, dict) or evidence.get("document_type") != "assembly":
        return None
    if len(bodies) < 2:
        return {
            "id": "assembly_contact",
            "status": "unchecked",
            "detail": "Fewer than two bodies were returned, so contact cannot be checked.",
        }

    boxes = []
    for body in bodies:
        bbox = body.get("bbox") or {}
        lo = bbox.get("min")
        hi = bbox.get("max")
        if isinstance(lo, list) and isinstance(hi, list) and len(lo) == 3 and len(hi) == 3:
            boxes.append((body.get("name") or body.get("id") or "body", lo, hi))
    if len(boxes) < 2:
        return {
            "id": "assembly_contact",
            "status": "unchecked",
            "detail": "Body bounding boxes were not available for contact checking.",
        }

    tol = 0.05
    contact_pairs = []
    for i in range(len(boxes)):
        for j in range(i + 1, len(boxes)):
            name_a, lo_a, hi_a = boxes[i]
            name_b, lo_b, hi_b = boxes[j]
            overlaps = [
                min(float(hi_a[axis]), float(hi_b[axis]))
                - max(float(lo_a[axis]), float(lo_b[axis]))
                for axis in range(3)
            ]
            touches = all(overlap >= -tol for overlap in overlaps)
            face_like = sum(1 for overlap in overlaps if overlap > tol) >= 2
            if touches and face_like:
                contact_pairs.append(
                    {
                        "a": str(name_a),
                        "b": str(name_b),
                        "overlap_mm": [round(value, 3) for value in overlaps],
                    }
                )

    if contact_pairs:
        return {
            "id": "assembly_contact",
            "status": "passed",
            "pairs": contact_pairs,
            "detail": "At least one pair of assembly bodies touches face-to-face.",
        }
    return {
        "id": "assembly_contact",
        "status": "failed",
        "detail": "Separate assembly bodies were found, but no face-to-face contact was detected.",
    }


def _overall_check(evidence: dict | None, bodies: list[dict]) -> dict | None:
    if not evidence:
        return None
    expected = evidence.get("overall_size_mm")
    if not (
        (isinstance(expected, list) and len(expected) == 3)
        or (isinstance(expected, dict) and all(axis in expected for axis in ("x", "y", "z")))
    ):
        return None
    actual = _bbox_size(_bbox_of(bodies))
    if not actual:
        return {
            "id": "overall_size",
            "status": "failed",
            "detail": "No body bounding box was available.",
            "expected_mm": expected,
            "actual_mm": None,
        }

    if isinstance(expected, dict):
        expected_by_axis = {axis: float(expected[axis]) for axis in ("x", "y", "z")}
        actual_by_axis = {axis: float(actual[i]) for i, axis in enumerate(("x", "y", "z"))}
        matched = all(
            _close_enough(actual_by_axis[axis], expected_by_axis[axis],
                          tolerance=0.5, relative=0.01)
            for axis in ("x", "y", "z")
        )
        return {
            "id": "overall_size",
            "status": "passed" if matched else "failed",
            "detail": "Bounding-box dimensions compared axis-by-axis.",
            "expected_mm": expected,
            "actual_mm": actual,
            "orientation_checked": True,
        }

    axes = evidence.get("overall_size_axes")
    if (
        isinstance(axes, list)
        and len(axes) == 3
        and sorted(str(axis).lower() for axis in axes) == ["x", "y", "z"]
    ):
        actual_by_axis = {axis: float(actual[i]) for i, axis in enumerate(("x", "y", "z"))}
        expected_by_axis = {
            str(axis).lower(): float(value) for axis, value in zip(axes, expected)
        }
        matched = all(
            _close_enough(actual_by_axis[axis], expected_by_axis[axis],
                          tolerance=0.5, relative=0.01)
            for axis in ("x", "y", "z")
        )
        return {
            "id": "overall_size",
            "status": "passed" if matched else "failed",
            "detail": "Bounding-box dimensions compared axis-by-axis using overall_size_axes.",
            "expected_mm": expected,
            "actual_mm": actual,
            "orientation_checked": True,
        }

    # Orientation is not guaranteed from the drawing evidence, so compare sorted
    # dimensions and record that orientation was not checked.
    expected_sorted = sorted(float(v) for v in expected)
    actual_sorted = sorted(float(v) for v in actual)
    matched = all(
        _close_enough(got, want, tolerance=0.5, relative=0.01)
        for want, got in zip(expected_sorted, actual_sorted)
    )
    return {
        "id": "overall_size",
        "status": "passed" if matched else "failed",
        "detail": "Bounding-box dimensions compared without axis orientation.",
        "expected_mm": expected,
        "actual_mm": actual,
        "orientation_checked": False,
    }


def validate_model(
    evidence: dict | None,
    measure_data: dict | None,
    *,
    sc_path: str | Path | None = None,
    step_path: str | Path | None = None,
    validation_path: str | Path | None = None,
    expected_body_count: int | None = None,
    expected_volume_mm3: float | None = None,
) -> dict:
    """Validate a built model against artifacts, geometry, and drawing evidence."""
    artifacts = validate_artifacts(sc_path, step_path, validation_path)
    bodies = _bodies(measure_data)
    body_count = len(bodies)
    expected_count = _expected_body_count(evidence, expected_body_count)
    findings: list[str] = list(artifacts.get("findings", []))
    checks: list[dict] = []

    if expected_count is not None:
        count_ok = body_count == expected_count
        checks.append(
            {
                "id": "body_count",
                "status": "passed" if count_ok else "failed",
                "expected": expected_count,
                "actual": body_count,
                "detail": "Expected component/body count from the drawing evidence.",
            }
        )
        if not count_ok:
            findings.append(
                f"Expected {expected_count} closed body/component(ies), found {body_count}."
            )
    else:
        checks.append(
            {
                "id": "body_count",
                "status": "unchecked",
                "actual": body_count,
                "detail": "No expected body count was available.",
            }
        )

    if not bodies:
        findings.append("SolidCraft returned no body geometry.")
        checks.append(
            {
                "id": "topology",
                "status": "failed",
                "detail": "No body was returned by SolidCraft measure/eval.",
            }
        )
    else:
        closed_ok = all(bool(body.get("closed")) for body in bodies)
        volume_ok = all(
            isinstance(body.get("volume_mm3"), (int, float)) and body.get("volume_mm3", 0) > 0
            for body in bodies
        )
        checks.append(
            {
                "id": "topology",
                "status": "passed" if (closed_ok and volume_ok) else "failed",
                "closed": closed_ok,
                "positive_volume": volume_ok,
                "detail": "Every body must be closed with positive volume.",
            }
        )
        if not closed_ok:
            findings.append("At least one body is not closed.")
        if not volume_ok:
            findings.append("At least one body has non-positive or missing volume.")

    contact = _assembly_contact_check(evidence, bodies)
    if contact:
        checks.append(contact)
        if contact["status"] == "failed":
            findings.append(contact["detail"])

    overall = _overall_check(evidence, bodies)
    if overall:
        checks.append(overall)
        if overall["status"] == "failed":
            findings.append(
                f"Overall bounding box did not match the drawing: "
                f"expected {overall.get('expected_mm')}, got {overall.get('actual_mm')}."
            )

    if expected_volume_mm3 is not None:
        actual_volume = None
        if isinstance(measure_data, dict):
            actual_volume = (measure_data.get("total") or {}).get("volume_mm3")
            if actual_volume is None and bodies:
                try:
                    actual_volume = sum(float(body.get("volume_mm3") or 0) for body in bodies)
                except (TypeError, ValueError):
                    actual_volume = None
        if actual_volume is None:
            checks.append(
                {
                    "id": "volume",
                    "status": "failed",
                    "expected_mm3": expected_volume_mm3,
                    "actual_mm3": None,
                    "detail": "Expected target volume was supplied, but no measured volume exists.",
                }
            )
            findings.append("Target volume could not be checked.")
        else:
            volume_ok = _close_enough(float(actual_volume), float(expected_volume_mm3),
                                      tolerance=1.0, relative=0.01)
            checks.append(
                {
                    "id": "volume",
                    "status": "passed" if volume_ok else "failed",
                    "expected_mm3": expected_volume_mm3,
                    "actual_mm3": actual_volume,
                    "detail": "Measured volume compared with the expected target.",
                }
            )
            if not volume_ok:
                findings.append(
                    f"Volume mismatch: expected {expected_volume_mm3:.2f} mm^3, "
                    f"got {actual_volume:.2f} mm^3."
                )

    requirements = _requirements_from_evidence(evidence)
    # Promote an overall size to a checkable requirement when the evidence has one.
    if isinstance(evidence, dict) and isinstance(
        evidence.get("overall_size_mm"), (list, dict)
    ):
        requirements.insert(
            0,
            {
                "id": "overall_size",
                "source_document": evidence.get("root_document"),
                "source_text": "overall size",
                "kind": "overall",
                "nominal_mm": evidence.get("overall_size_mm"),
                "status": overall["status"] if overall else "unchecked",
                "detail": overall.get("detail") if overall else "No body bounding box.",
            },
        )

    statuses = [item.get("status") for item in requirements]
    passed = sum(1 for status in statuses if status == "passed")
    failed = sum(1 for status in statuses if status == "failed")
    unchecked = sum(1 for status in statuses if status == "unchecked")

    failed_checks = [check for check in checks if check.get("status") == "failed"]
    unchecked_critical = unchecked > 0
    review_required = bool(
        not artifacts.get("ok")
        or failed_checks
        or (isinstance(evidence, dict) and evidence.get("needs_ocr"))
        or (isinstance(evidence, dict) and evidence.get("missing_references"))
        or unchecked_critical
    )
    missing_references = (
        list(evidence.get("missing_references") or [])
        if isinstance(evidence, dict)
        else []
    )
    needs_input = bool(missing_references)

    for check in failed_checks:
        detail = str(check.get("detail") or "").strip()
        if detail and detail not in findings:
            findings.append(detail)
    if missing_references:
        msg = "Missing referenced drawing(s): " + ", ".join(missing_references)
        if msg not in findings:
            findings.append(msg)
    if isinstance(evidence, dict) and evidence.get("needs_ocr"):
        msg = "One or more raster drawings require OCR/visual inspection."
        if msg not in findings:
            findings.append(msg)

    ok = bool(artifacts.get("ok")) and not failed_checks

    review_items = []
    if missing_references:
        for ref in missing_references:
            review_items.append({
                "item": f"Referenced drawing {ref}",
                "evidence": "Drawing references / BOM",
                "issue": "Referenced drawing is missing from job inputs.",
                "action": f"Provide {ref} (or confirm it is not required for this build).",
            })
    if isinstance(evidence, dict) and evidence.get("needs_ocr"):
        review_items.append({
            "item": "Raster drawing readability",
            "evidence": "Evidence extraction",
            "issue": "One or more raster drawings require OCR/visual inspection.",
            "action": "Provide a clearer drawing/PDF or confirm the interpreted dimensions.",
        })
    if not artifacts.get("ok"):
        checks_by_name = {
            str(chk.get("name") or ""): chk
            for chk in (artifacts.get("checks") or [])
            if isinstance(chk, dict)
        }
        missing = [
            name for name in ("native_sc", "step")
            if name in checks_by_name and not checks_by_name[name].get("ok")
        ]
        detail = "No .sc/.step artifact was produced for this run." if missing else "Required build artifacts are missing/invalid."
        review_items.append({
            "item": "Build artifact status",
            "evidence": "Build output",
            "issue": detail,
            "action": "Resolve the review items above, then rerun Build (no auto-rebuild).",
        })
    # Keep explicit review items authoritative when present.
    review_summary = ""
    if review_items:
        if needs_input:
            review_summary = "Review required before building. Confirm/provide the items below."
        elif not artifacts.get("ok"):
            review_summary = "Build stopped before a verified model artifact was produced. Review the items below."
        else:
            review_summary = "Review required. Confirm the items below."

    return {
        "ok": ok,
        "review_required": review_required,
        "needs_input": needs_input,
        "missing_references": missing_references,
        "artifacts": artifacts,
        "checks": checks,
        "requirements": {
            "total": len(requirements),
            "passed": passed,
            "failed": failed,
            "unchecked": unchecked,
            "items": requirements,
        },
        "findings": findings,
        "review_summary": review_summary,
        "review_items": review_items,
    }
