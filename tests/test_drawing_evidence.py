import sys
import tempfile
import unittest
from pathlib import Path

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover - older PyMuPDF
    import fitz


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import drawing_evidence as evidence


REAL_DRAWINGS = Path(r"C:\Users\user\Downloads\2d")


def _write_pdf(path: Path, lines):
    document = fitz.open()
    try:
        page = document.new_page(width=792, height=612)
        y = 60
        for line in lines:
            page.insert_text((50, y), line, fontsize=11)
            y += 22
        document.save(str(path))
    finally:
        document.close()


class DimensionParsingTests(unittest.TestCase):
    def test_inch_dimensions_keep_tolerance_and_count(self):
        dims = evidence.parse_dimensions(
            "10.94±.03  4X R1.90  4X R1.14  R6.13±.03  R.16  .60",
            "inch",
        )
        by_text = {item["text"]: item for item in dims}

        overall = by_text["10.94±.03"]
        self.assertEqual(overall["kind"], "linear")
        self.assertAlmostEqual(overall["nominal"], 10.94)
        self.assertAlmostEqual(overall["tolerance"], 0.03)
        self.assertAlmostEqual(overall["nominal_mm"], 10.94 * 25.4)

        radius = by_text["4X R1.90"]
        self.assertEqual(radius["kind"], "radius")
        self.assertEqual(radius["count"], 4)
        self.assertAlmostEqual(radius["nominal"], 1.90)

        self.assertEqual(by_text["R6.13±.03"]["kind"], "radius")
        self.assertAlmostEqual(by_text["R6.13±.03"]["tolerance"], 0.03)
        self.assertEqual(by_text["R.16"]["kind"], "radius")
        self.assertAlmostEqual(by_text[".60"]["nominal"], 0.60)

    def test_ignores_dates_fractions_and_ratios(self):
        dims = evidence.parse_dimensions(
            "29-Nov-2018  ASME Y14.5-2009  1/64  1:1  SEE DETAIL A",
            "inch",
        )
        values = {item["text"] for item in dims}
        self.assertEqual(values, set())

    def test_notes_and_title_descriptions_are_not_dimensions(self):
        for line in (
            "BOND RUBBER, (ITEM 2), TO BASE, (ITEM 1), ALONG FLAT SURFACE SHOWN ONLY.",
            "FINISHES 125 MAX",
            "VERSION 2.0",
            "PACKER, 12.25 RCX EXCEL,",
            "PER SPECIFICATION F059969000, METHOD 1 OR 7.",
            'MOLDED ELASTOMER SHALL INCLUDE MARKED SIZE (12.25"),',
        ):
            self.assertEqual(evidence.parse_dimensions(line, "inch"), [], line)

    def test_item_rows_and_bare_labels_are_not_dimensions(self):
        self.assertEqual(
            evidence.parse_dimensions("ITEM (1):  BASE, PER A1012117000", "inch"),
            [],
        )
        self.assertEqual(evidence.parse_dimensions("1", "inch"), [])
        self.assertEqual(evidence.parse_dimensions("2", "inch"), [])

    def test_assembly_item_extraction(self):
        items = evidence.extract_assembly_items([
            {"text": "ITEM (1):  BASE, PER A1012117000", "page": 1, "bbox": None},
            {"text": "ITEM (2):  8039K, FAST CDI", "page": 1, "bbox": None},
        ])
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["name"], "BASE")
        self.assertEqual(items[0]["drawing"], "A1012117000")
        self.assertEqual(items[1]["name"], "8039K")
        self.assertIsNone(items[1]["drawing"])

    def test_assembly_constraint_notes_are_structured(self):
        constraints = evidence._assembly_constraints([
            {"text": "BOND RUBBER, (ITEM 2), TO BASE, (ITEM 1), ALONG FLAT SURFACE SHOWN ONLY.",
             "page": 1, "bbox": None},
            {"text": "RUBBER SHALL NOT BE BONDED TO SIDE SURFACES.",
             "page": 1, "bbox": None},
            {"text": 'MOLDED ELASTOMER SHALL INCLUDE MARKED SIZE (12.25"),',
             "page": 1, "bbox": None},
        ])
        self.assertEqual([item["kind"] for item in constraints],
                         ["bond_surface", "bond_exclusion", "marking"])
        self.assertEqual(constraints[2]["marked_size"], '12.25"')



class ManifestTests(unittest.TestCase):
    def test_assembly_manifest_resolves_referenced_base_drawing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            base_path = root / "A1012117000.pdf"
            assembly_path = root / "A1012118000.PDF"
            _write_pdf(base_path, [
                "BASE DRAWING A1012117000",
                "DIMENSIONS ARE IN INCHES",
            ])
            _write_pdf(assembly_path, [
                "PACKER ASSEMBLY A1012118000",
                "DIMENSIONS ARE IN INCHES",
                "THIRD ANGLE PROJECTION",
                "ITEM (1):  BASE, PER A1012117000",
                "ITEM (2):  8039K, FAST CDI",
                "10.94±.03",
                "4X R1.90",
                "BOND RUBBER, (ITEM 2), TO BASE, (ITEM 1), ALONG FLAT SURFACE SHOWN ONLY.",
                "RUBBER SHALL NOT BE BONDED TO SIDE SURFACES.",
            ])

            manifest = evidence.write_evidence_manifest(
                [assembly_path, base_path],
                root / "job",
                render_crops=False,
            )

            self.assertEqual(manifest["document_type"], "assembly")
            self.assertEqual(manifest["units"], "inch")
            self.assertEqual(len(manifest["components"]), 2)
            self.assertFalse(manifest["missing_references"])

            assembly = next(doc for doc in manifest["documents"] if doc["name"] == assembly_path.name)
            self.assertEqual(assembly["type"], "vector")
            self.assertEqual(assembly["projection"], "third_angle")
            self.assertEqual(assembly["references"], ["A1012117000"])
            self.assertTrue(assembly["resolved_references"][0]["resolved"])
            self.assertEqual(
                assembly["resolved_references"][0]["document"],
                "A1012117000.pdf",
            )
            self.assertEqual(
                assembly["assembly_items"][0]["resolved_document"],
                "A1012117000.pdf",
            )
            self.assertIsNone(assembly["assembly_items"][1]["resolved_document"])
            self.assertEqual(
                [item["kind"] for item in manifest["assembly_constraints"]],
                ["bond_surface", "bond_exclusion"],
            )
            self.assertTrue((root / "job" / "evidence.json").is_file())
            self.assertTrue((root / "job" / "evidence.md").is_file())


@unittest.skipUnless(
    (REAL_DRAWINGS / "A1012117000.pdf").is_file()
    and (REAL_DRAWINGS / "A1012118000.PDF").is_file(),
    "real packer drawings are not available",
)
class RealDrawingIntegrationTests(unittest.TestCase):
    def test_real_drawings_are_assembly_with_base_reference(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = evidence.write_evidence_manifest(
                [REAL_DRAWINGS / "A1012117000.pdf", REAL_DRAWINGS / "A1012118000.PDF"],
                temp,
                render_crops=False,
            )
            self.assertEqual(manifest["document_type"], "assembly")
            self.assertEqual(manifest["units"], "inch")
            self.assertEqual(len(manifest["components"]), 2)
            self.assertEqual(manifest["components"][0]["resolved_document"], "A1012117000.pdf")
            self.assertTrue(manifest["needs_ocr"])

            by_name = {doc["name"]: doc for doc in manifest["documents"]}
            self.assertEqual(by_name["A1012117000.pdf"]["type"], "raster")
            self.assertEqual(by_name["A1012118000.PDF"]["type"], "vector")
            tokens = {dim["text"] for dim in by_name["A1012118000.PDF"]["dimensions"]}
            for token in ("10.94±.03", "4.94±.03", "4X R1.90", "4X R1.14", "R6.13±.03"):
                self.assertIn(token, tokens)
            self.assertNotIn('12.25"', tokens)
            kinds = {item["kind"] for item in manifest["assembly_constraints"]}
            self.assertEqual(kinds, {"bond_surface", "bond_exclusion", "marking"})


if __name__ == "__main__":
    unittest.main()
