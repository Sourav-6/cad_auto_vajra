import sys
import tempfile
import unittest
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import model_validation as validation


ASSEMBLY_EVIDENCE = {
    "document_type": "assembly",
    "components": [
        {"item": 1, "name": "BASE"},
        {"item": 2, "name": "8039K"},
    ],
    "documents": [],
}


def _body(name, minimum, maximum, volume=100.0, closed=True):
    return {
        "name": name,
        "closed": closed,
        "volume_mm3": volume,
        "bbox": {"min": minimum, "max": maximum},
    }


class ArtifactValidationTests(unittest.TestCase):
    def test_missing_step_file_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sc_path = root / "model.sc"
            sc_path.write_text("x" * 200, encoding="utf-8")
            step_path = root / "model.step"
            result = validation.validate_artifacts(
                sc_path=sc_path,
                step_path=step_path,
                validation_path=None,
            )
            self.assertFalse(result["ok"])
            step_check = next(check for check in result["checks"] if check["name"] == "step")
            self.assertFalse(step_check["ok"])

    def test_optional_validation_artifact_is_not_required(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sc_path = root / "model.sc"
            step_path = root / "model.step"
            sc_path.write_text("x" * 200, encoding="utf-8")
            step_path.write_text("x" * 200, encoding="utf-8")
            result = validation.validate_artifacts(sc_path, step_path, None)
            self.assertTrue(result["ok"])


class AssemblyValidationTests(unittest.TestCase):
    def test_assembly_requires_two_separate_bodies(self):
        measure = {
            "total": {"volume_mm3": 100.0},
            "bodies": [_body("Base", [0, 0, 0], [10, 10, 5])],
        }
        result = validation.validate_model(ASSEMBLY_EVIDENCE, measure)
        self.assertFalse(result["ok"])
        count_check = next(check for check in result["checks"] if check["id"] == "body_count")
        self.assertEqual(count_check["status"], "failed")
        self.assertEqual(count_check["actual"], 1)

    def test_assembly_with_face_contact_passes(self):
        measure = {
            "total": {"volume_mm3": 200.0},
            "bodies": [
                _body("Base", [0, 0, 0], [10, 10, 5]),
                _body("Elastomer", [0, 0, 5], [10, 10, 6]),
            ],
        }
        result = validation.validate_model(ASSEMBLY_EVIDENCE, measure)
        self.assertTrue(result["ok"])
        contact = next(check for check in result["checks"] if check["id"] == "assembly_contact")
        self.assertEqual(contact["status"], "passed")
        self.assertEqual(len(contact["pairs"]), 1)

    def test_floating_assembly_bodies_fail_contact(self):
        measure = {
            "total": {"volume_mm3": 200.0},
            "bodies": [
                _body("Base", [0, 0, 0], [10, 10, 5]),
                _body("Elastomer", [0, 0, 6], [10, 10, 7]),
            ],
        }
        result = validation.validate_model(ASSEMBLY_EVIDENCE, measure)
        self.assertFalse(result["ok"])
        contact = next(check for check in result["checks"] if check["id"] == "assembly_contact")
        self.assertEqual(contact["status"], "failed")

    def test_open_body_fails_topology(self):
        measure = {
            "total": {"volume_mm3": 100.0},
            "bodies": [_body("Base", [0, 0, 0], [10, 10, 5], closed=False)],
        }
        result = validation.validate_model(
            {"document_type": "single_part", "documents": []},
            measure,
        )
        self.assertFalse(result["ok"])
        topology = next(check for check in result["checks"] if check["id"] == "topology")
        self.assertEqual(topology["status"], "failed")


class RequirementValidationTests(unittest.TestCase):
    def test_unchecked_dimension_requires_review(self):
        evidence = {
            "document_type": "single_part",
            "documents": [
                {
                    "name": "drawing.pdf",
                    "dimensions": [
                        {"text": "10.00", "nominal_mm": 10.0, "kind": "linear"},
                    ],
                }
            ],
        }
        measure = {
            "total": {"volume_mm3": 100.0},
            "bodies": [_body("Part", [0, 0, 0], [10, 10, 5])],
        }
        result = validation.validate_model(evidence, measure)
        self.assertTrue(result["ok"])
        self.assertTrue(result["review_required"])
        self.assertEqual(result["requirements"]["unchecked"], 1)


class OverallSizeValidationTests(unittest.TestCase):
    def test_axis_aware_size_detects_same_sorted_dimensions(self):
        evidence = {
            "document_type": "single_part",
            "overall_size_mm": {"x": 10.0, "y": 20.0, "z": 30.0},
            "documents": [],
        }
        measure = {
            "total": {"volume_mm3": 100.0},
            "bodies": [_body("Part", [0, 0, 0], [30, 10, 20])],
        }
        result = validation.validate_model(evidence, measure)
        self.assertFalse(result["ok"])
        overall = next(check for check in result["checks"] if check["id"] == "overall_size")
        self.assertEqual(overall["status"], "failed")
        self.assertTrue(overall["orientation_checked"])

    def test_overall_size_axes_order_is_respected(self):
        evidence = {
            "document_type": "single_part",
            "overall_size_mm": [10.0, 20.0, 30.0],
            "overall_size_axes": ["x", "y", "z"],
            "documents": [],
        }
        measure = {
            "total": {"volume_mm3": 100.0},
            "bodies": [_body("Part", [0, 0, 0], [10, 20, 30])],
        }
        result = validation.validate_model(evidence, measure)
        self.assertTrue(result["ok"])
        overall = next(check for check in result["checks"] if check["id"] == "overall_size")
        self.assertEqual(overall["status"], "passed")


class MissingReferenceValidationTests(unittest.TestCase):
    def test_missing_reference_reports_needs_input(self):
        evidence = {
            "document_type": "assembly",
            "components": [{"item": 1, "name": "BASE"}, {"item": 2, "name": "8039K"}],
            "missing_references": ["A1012117000"],
            "documents": [],
        }
        measure = {
            "total": {"volume_mm3": 100.0},
            "bodies": [_body("Base", [0, 0, 0], [10, 10, 5])],
        }
        result = validation.validate_model(evidence, measure)
        self.assertTrue(result["needs_input"])
        self.assertTrue(result["review_required"])
        self.assertEqual(result["missing_references"], ["A1012117000"])
        self.assertTrue(any("Missing referenced drawing" in item for item in result["findings"]))



if __name__ == "__main__":
    unittest.main()
