import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import codex_acp_bridge


class ResumeCheckpointTests(unittest.TestCase):
    def test_checkpoint_roundtrip_and_usage_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "job_1"
            job_dir.mkdir(parents=True)
            state = {
                "job_id": "job_1",
                "status": "stopped",
                "acp_session_id": "sess-abc",
                "completed_outputs": [{"name": "A1008367005.sc", "path": "x.sc", "size_bytes": 123}],
            }
            codex_acp_bridge._write_checkpoint(job_dir, state)
            loaded = codex_acp_bridge.load_checkpoint(job_dir)
            self.assertEqual(loaded["job_id"], "job_1")
            self.assertEqual(loaded["status"], "stopped")
            self.assertEqual(loaded["acp_session_id"], "sess-abc")

            merged = codex_acp_bridge._merge_usage_totals(
                {"total_tokens": 1000, "input_tokens": 700, "cached_tokens": 200, "output_tokens": 100, "thought_tokens": 10},
                {"total_tokens": 500, "input_tokens": 300, "cached_tokens": 150, "output_tokens": 50, "thought_tokens": 5},
            )
            self.assertEqual(merged["total_tokens"], 1500)
            self.assertEqual(merged["input_tokens"], 1000)
            self.assertEqual(merged["output_tokens"], 150)

    def test_scan_saved_artifacts_skips_latest_model_and_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            since = time.time()
            (out_dir / "latest_model.sc").write_bytes(b"123")
            (out_dir / "empty.sc").write_bytes(b"")
            good = out_dir / "A1008367005.sc"
            good.write_bytes(b"solidcraft-data")
            items = codex_acp_bridge._scan_saved_artifacts(out_dir, since)
            self.assertEqual([i["name"] for i in items], ["A1008367005.sc"])

    def test_resume_reuses_evidence_and_preserves_completed_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "job_resume"
            job_dir.mkdir(parents=True)
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            saved_sc = out_dir / "A1008367005.sc"
            saved_sc.write_bytes(b"saved")
            (job_dir / "evidence.json").write_text(
                json.dumps({"document_type": "part", "units": "inch", "documents": [], "missing_references": []}),
                encoding="utf-8",
            )
            codex_acp_bridge._write_checkpoint(job_dir, {
                "job_id": "job_resume",
                "status": "timed_out",
                "completed_outputs": [{"name": "A1008367005.sc", "path": str(saved_sc), "size_bytes": 5}],
            })
            cancel_ev = threading.Event()
            cancel_ev.set()
            res = codex_acp_bridge.build_with_codex_acp(
                sc_path=out_dir / "codex_test.sc",
                step_path=out_dir / "codex_test.step",
                workspace_dir=ROOT,
                cancel_event=cancel_ev,
                resume_job_dir=job_dir,
            )
            self.assertTrue(res["cancelled"])


if __name__ == "__main__":
    unittest.main()
