import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codex_acp_bridge as bridge


FAKE_ACP = r'''
import json
import os
import sys
from pathlib import Path

SESSION_ID = "test-session"


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def respond(request_id, result):
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    message = json.loads(raw)
    request_id = message.get("id")
    method = message.get("method")

    if method == "initialize":
        respond(request_id, {"protocolVersion": 1, "agentCapabilities": {}})
    elif method == "session/new":
        respond(request_id, {"sessionId": SESSION_ID})
    elif method == "session/set_config_option":
        respond(request_id, {})
    elif method == "session/prompt":
        Path(os.environ["FAKE_SC_PATH"]).write_text("x" * 500, encoding="utf-8")
        Path(os.environ["FAKE_STEP_PATH"]).write_text("x" * 500, encoding="utf-8")
        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": SESSION_ID,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Assembly modeled and saved."},
                },
            },
        })
        respond(request_id, {
            "stopReason": "end_turn",
            "usage": {
                "totalTokens": 120,
                "inputTokens": 80,
                "outputTokens": 30,
                "thoughtTokens": 10,
            },
        })
        break
    else:
        respond(request_id, {})
'''


def _write_pdf(path, lines):
    try:
        import pymupdf as fitz
    except ImportError:  # pragma: no cover - older PyMuPDF
        import fitz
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


@unittest.skipUnless(os.name == "nt", "fake codex-acp wrapper is Windows-specific")
class CodexAcpSmokeTests(unittest.TestCase):
    def test_bridge_writes_evidence_and_validation_for_assembly(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fake_acp_py = root / "fake_acp.py"
            fake_acp_py.write_text(FAKE_ACP, encoding="utf-8")
            fake_acp_cmd = root / "fake-acp.cmd"
            fake_acp_cmd.write_text(
                f'@echo off\r\n"{sys.executable}" "{fake_acp_py}" %*\r\n',
                encoding="ascii",
            )

            base_pdf = root / "A1012117000.pdf"
            assembly_pdf = root / "A1012118000.PDF"
            _write_pdf(base_pdf, [
                "BASE DRAWING A1012117000",
                "DIMENSIONS ARE IN INCHES",
            ])
            _write_pdf(assembly_pdf, [
                "PACKER ASSEMBLY A1012118000",
                "DIMENSIONS ARE IN INCHES",
                "ITEM (1):  BASE, PER A1012117000",
                "ITEM (2):  8039K, FAST CDI",
                "10.94±.03",
                "4.94±.03",
                "BOND RUBBER, (ITEM 2), TO BASE, (ITEM 1), ALONG FLAT SURFACE SHOWN ONLY.",
                "RUBBER SHALL NOT BE BONDED TO SIDE SURFACES.",
            ])

            sc_path = root / "assembly.sc"
            step_path = root / "assembly.step"
            job_dir = root / "job"
            measure_data = {
                "total": {"volume_mm3": 200.0},
                "bodies": [
                    {
                        "name": "Base",
                        "closed": True,
                        "volume_mm3": 100.0,
                        "bbox": {"min": [0, 0, 0], "max": [10, 10, 5]},
                    },
                    {
                        "name": "Elastomer",
                        "closed": True,
                        "volume_mm3": 100.0,
                        "bbox": {"min": [0, 0, 5], "max": [10, 10, 6]},
                    },
                ],
            }

            with mock.patch.object(bridge, "find_codex_acp_cmd", return_value=str(fake_acp_cmd)), \
                    mock.patch.object(
                        bridge,
                        "_measure_solidcraft_result",
                        return_value=(200.0, True, 2, measure_data),
                    ), \
                    mock.patch.dict(os.environ, {
                        "FAKE_SC_PATH": str(sc_path),
                        "FAKE_STEP_PATH": str(step_path),
                    }):
                result = bridge.build_with_codex_acp(
                    file_paths=[assembly_pdf, base_pdf],
                    prompt="",
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=["fake-solidcraft-cli", "mcp"],
                    workspace_dir=root,
                    job_dir=job_dir,
                    timeout_s=30,
                    idle_timeout_s=10,
                )

            self.assertTrue(result["ok"])
            self.assertEqual(result["body_count"], 2)
            self.assertFalse(result["needs_input"])
            self.assertTrue(result["review_required"])
            self.assertTrue(sc_path.is_file())
            self.assertTrue(step_path.is_file())
            self.assertTrue((job_dir / "evidence.json").is_file())
            self.assertTrue((job_dir / "evidence.md").is_file())
            self.assertTrue((job_dir / "measurement.json").is_file())
            self.assertTrue((job_dir / "validation.json").is_file())

            validation = result["validation"]
            body_count = next(
                check for check in validation["checks"] if check["id"] == "body_count"
            )
            self.assertEqual(body_count["status"], "passed")
            self.assertEqual(body_count["expected"], 2)
            contact = next(
                check for check in validation["checks"] if check["id"] == "assembly_contact"
            )
            self.assertEqual(contact["status"], "passed")
            self.assertTrue(validation["review_required"])
            self.assertGreaterEqual(validation["requirements"]["unchecked"], 1)

            evidence = result["evidence"]
            self.assertEqual(evidence["document_type"], "assembly")
            self.assertEqual(len(evidence["components"]), 2)
            self.assertEqual(
                evidence["components"][0]["resolved_document"],
                "A1012117000.pdf",
            )


class MissingReferencePreflightTests(unittest.TestCase):
    def test_missing_referenced_drawing_stops_before_codex(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            assembly_pdf = root / "A1012118000.PDF"
            _write_pdf(assembly_pdf, [
                "DIMENSIONS ARE IN INCHES",
                "ITEM (1):  BASE, PER A9999999",
            ])
            job_dir = root / "job"
            sc_path = root / "assembly.sc"
            step_path = root / "assembly.step"

            with mock.patch.object(bridge, "find_codex_acp_cmd") as find_cmd:
                result = bridge.build_with_codex_acp(
                    file_paths=[assembly_pdf],
                    prompt="",
                    sc_path=sc_path,
                    step_path=step_path,
                    solidcraft_args=["fake-solidcraft-cli", "mcp"],
                    workspace_dir=root,
                    job_dir=job_dir,
                    timeout_s=5,
                    idle_timeout_s=5,
                )

            # The deterministic preflight must not start Codex when the drawing
            # set is incomplete.
            find_cmd.assert_not_called()
            self.assertFalse(result["ok"])
            self.assertTrue(result["needs_input"])
            self.assertTrue(result["review_required"])
            self.assertEqual(result["stop_reason"], "input_required")
            self.assertEqual(
                result["validation"]["missing_references"],
                ["A9999999"],
            )
            self.assertTrue((job_dir / "evidence.json").is_file())
            self.assertTrue((job_dir / "validation.json").is_file())
            self.assertFalse(sc_path.exists())
            self.assertFalse(step_path.exists())


if __name__ == "__main__":
    unittest.main()
