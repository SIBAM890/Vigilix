"""Step 3 checks for SOP selection, evidence binding and advisory memory."""

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from pydantic import ValidationError

from database import get_connection, init_db, transaction
from policy_review import import_memory, read_memory, read_sop, record_observation, review_job
from schemas import VerifyResponse
from video_index import file_sha256


class PolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "test.db"
        init_db(self.db)
        self.job = "a" * 32
        self.clip = self.root / "review.mkv"
        self.clip.write_bytes(b"derivative fixture")
        self.digest = file_sha256(self.clip)
        result = VerifyResponse(job_id=self.job, asset_id="cam_03", decode_status="VALID", qa_status="QA_PASSED",
                                source_pts=12.2, end_pts=24.2, frames_checked=120, has_audio=False,
                                sandbox_path=str(self.clip), derivative_sha256=self.digest)
        with closing(get_connection(self.db)) as conn, transaction(conn):
            conn.execute("INSERT INTO jobs VALUES (?, 'QA_PASSED', 'fixture')", (self.job,))
            conn.execute("INSERT INTO verification_jobs VALUES (?, '[]', ?)", (self.job, result.model_dump_json()))

    def document(self, data):
        path = self.root / "operator.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_sop_thresholds_and_advisory_memory(self):
        memory = {"asset_id": "cam_03", "aliases": ["Dock"], "verified_clock_offset_ms": -850,
                  "false_positive_patterns": ["AFTERNOON_GLARE"],
                  "approved_cases": [{"ticket_id": "case_1", "finding": "ADJUDICATED_FALSE_POSITIVE"}]}
        import_memory(self.document(memory), self.db)
        init_db(self.db)
        self.assertEqual(read_memory("cam_03", self.db).aliases, ["Dock"])
        self.assertEqual(read_memory("other", self.db).approved_cases, [])
        pending = review_job(self.job, 1, self.db)
        self.assertEqual(pending.assessment, "NEEDS_INCIDENT_OBSERVATION")
        self.assertIsNone(pending.severity)
        self.assertEqual(pending.start_s, 12.2)
        for facts, severity in [
            ({"occupied_zone_entry": True}, None),
            ({"occupied_zone_entry": True, "evasive_action": False}, "MEDIUM"),
            ({"intersecting_paths": True, "evasive_action": True}, "HIGH"),
        ]:
            with self.subTest(facts=facts):
                record_observation(self.document({"job_id": self.job, "derivative_sha256": self.digest, **facts}), self.db)
                review = review_job(self.job, 1, self.db)
                self.assertEqual(review.assessment, "MATCHED_RULE" if severity else "INCONCLUSIVE")
                self.assertEqual(review.severity, severity)
                self.assertTrue(review.memory.advisory_only)
                self.assertEqual(review.sop.version, 1)

    def test_rejects_wrong_artifact_unverified_jobs_and_unsupported_fields(self):
        with self.assertRaisesRegex(ValueError, "different derivative"):
            record_observation(self.document({"job_id": self.job, "derivative_sha256": "0"*64}), self.db)
        with self.assertRaises(ValidationError):
            import_memory(self.document({"asset_id": "cam_03", "suppress": True}), self.db)
        with self.assertRaisesRegex(ValueError, "Unknown warehouse SOP"):
            read_sop(2, self.db)
        with self.assertRaisesRegex(ValueError, "Unknown verification job"):
            review_job("b"*32, 1, self.db)
        for state in ("STAGED", "BLOCKED_REDACTION", "QA_FAILED", "INCONCLUSIVE"):
            with closing(get_connection(self.db)) as conn:
                conn.execute("UPDATE jobs SET state=? WHERE job_id=?", (state, self.job))
            with self.assertRaisesRegex(ValueError, "QA-passed"):
                review_job(self.job, 1, self.db)

    def test_published_sop_cannot_be_silently_replaced_on_restart(self):
        with closing(get_connection(self.db)) as conn:
            conn.execute("UPDATE sops SET document='{}' WHERE version=1")
        with self.assertRaisesRegex(ValueError, "Publish a new version"):
            init_db(self.db)
