import sys
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "frontend"))
import pdf_cad


class PlanValidationTests(unittest.TestCase):
    def test_valid_primitives_compile_to_solidcraft_commands(self):
        plan = {"status": "modelable", "operations": [
            {"kind": "box", "operation": "new", "name": "Plate", "center": [0, 0, 2],
             "length": 20, "width": 10, "height": 4},
            {"kind": "cylinder", "operation": "cut", "name": "Bore", "base": [0, 0, -1],
             "diameter": 5, "height": 6},
        ]}
        commands = pdf_cad.compile_plan(plan)
        self.assertEqual([c["command"] for c in commands], ["solid.box", "solid.cylinder"])
        self.assertEqual(commands[1]["params"]["operation"], "cut")

    def test_rejects_unsupported_or_unbounded_geometry(self):
        base = {"status": "modelable", "operations": [{"kind": "box", "operation": "new",
            "center": [0, 0, 0], "length": 1, "width": 1, "height": 1}]}
        with self.assertRaises(ValueError):
            pdf_cad.compile_plan({"status": "modelable", "operations": [
                {"kind": "file.delete", "operation": "new"}]})
        base["operations"][0]["height"] = float("nan")
        with self.assertRaises(ValueError):
            pdf_cad.compile_plan(base)
        with self.assertRaises(ValueError):
            pdf_cad.compile_plan({"status": "unsupported", "operations": base["operations"]})

    def test_agent_accepts_feature_history_and_rejects_file_commands(self):
        script = {"commands": [
            {"command": "sketch.create", "params": {"plane": "XY", "name": "Profile"}},
            {"command": "sketch.circle.center", "params": {"center": [0, 0], "radius": 10}},
            {"command": "sketch.finish", "params": {}},
            {"command": "solid.extrude", "params": {"distance": 5, "operation": "new"}},
        ]}
        self.assertEqual(len(pdf_cad.validate_agent_script(json.dumps(script))["commands"]), 4)
        script["commands"].append({"command": "file.export", "params": {"path": "elsewhere"}})
        with self.assertRaises(ValueError):
            pdf_cad.validate_agent_script(json.dumps(script))

    def test_agent_uses_solidcraft_feedback_to_retry(self):
        script = json.dumps({"commands": [{"command": "solid.box", "params": {
            "length": 20, "width": 10, "height": 5}}]})
        calls = []
        outputs = iter([
            {"id": "r1", "status": "completed", "output": [{"type": "function_call",
                "name": "build_in_solidcraft", "call_id": "c1",
                "arguments": json.dumps({"script_json": script, "overall_size_mm": [20, 10, 5]})}]},
            {"id": "r2", "status": "completed", "output": [{"type": "function_call",
                "name": "build_in_solidcraft", "call_id": "c2",
                "arguments": json.dumps({"script_json": script, "overall_size_mm": [20, 10, 5]})}]},
            {"id": "r3", "status": "completed", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps({"title": "Test part", "units": "mm",
                 "status": "modelable", "reason": "built", "overall_size_mm": [20, 10, 5],
                 "measurements": [], "assumptions": []})}]}]},
        ])

        def fake_api(payload, key):
            calls.append(payload)
            return next(outputs)

        result = {"ok": True, "command_count": 1, "volume_mm3": 1000,
                  "bbox": {"min": [0, 0, 0], "max": [20, 10, 5]},
                  "sc_path": "model.sc", "step_path": "model.step",
                  "validation_path": "validation.json"}
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"OPENAI_API_KEY": "test"}), \
             patch.object(pdf_cad, "_run_agent_script", side_effect=[
                 {"ok": False, "error": "step 2 failed"}, result]):
            pdf = Path(temp) / "drawing.pdf"
            pdf.write_bytes(b"%PDF-test")
            summary, best, attempts = pdf_cad.run_agent(pdf, Path(temp), "solidcraft-cli",
                lambda **_: None, api_post=fake_api)
        self.assertEqual(summary["title"], "Test part")
        self.assertEqual(best["volume_mm3"], 1000)
        self.assertEqual(len(attempts), 2)
        self.assertIn("step 2 failed", calls[1]["input"][0]["output"])


if __name__ == "__main__":
    unittest.main()
