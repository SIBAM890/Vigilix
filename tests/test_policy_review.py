"""Policy review and ticket drafting checks."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import ValidationError

from src import server
from src.database import get_connection, init_db, transaction
from src.gateway import AuthorizationGateway
from src.policy_review import incident_report, interpret_frame, import_memory, read_memory, read_sop, record_observation, review_job
from src.schemas import VerifyResponse
from src.video_index import file_sha256


class PolicyTests(unittest.IsolatedAsyncioTestCase):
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

    def test_policy_rejects_each_evidence_minimum(self):
        for end_pts, frames in [(22.1, 120), (24.2, 99)]:
            with self.subTest(end_pts=end_pts, frames=frames):
                with closing(get_connection(self.db)) as conn:
                    conn.execute(
                        "UPDATE verification_jobs SET result=json_set(result, '$.end_pts', ?, '$.frames_checked', ?)",
                        (end_pts, frames),
                    )
                with self.assertRaisesRegex(ValueError, "at least 10 seconds and 100 checked frames"):
                    review_job(self.job, 1, self.db)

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

    def test_ticket_draft_is_immutable_idempotent_and_bound_to_the_observation(self):
        gateway = AuthorizationGateway(self.db)
        title = "Review forklift near miss"
        with self.assertRaisesRegex(ValueError, "matched SOP"):
            gateway.propose_ticket(title, job_id=self.job)
        facts = {"job_id": self.job, "derivative_sha256": self.digest,
                 "intersecting_paths": True, "evasive_action": True}
        record_observation(self.document(facts), self.db)
        with self.assertRaisesRegex(ValueError, "Severity differs"):
            gateway.propose_ticket(title, "MEDIUM", self.digest)
        with self.assertRaisesRegex(ValueError, "Evidence hash differs"):
            gateway.propose_ticket(title, evidence_hash="0"*64, job_id=self.job)

        with ThreadPoolExecutor(max_workers=2) as pool:
            proposals = list(pool.map(lambda _: gateway.propose_ticket(title, job_id=self.job), range(2)))
        draft, retry = proposals
        self.assertEqual(draft, retry)
        self.assertEqual(gateway.propose_ticket(title, "HIGH", self.digest), draft)
        args = draft.arguments.model_dump()
        self.assertEqual(args["evidence"]["observation"], {**facts, "occupied_zone_entry": None})
        self.assertEqual(args["evidence"]["start_s"], 12.2)
        self.assertEqual(args["evidence"]["sop_version"], 1)
        with closing(get_connection(self.db)) as conn:
            row = conn.execute("SELECT * FROM drafts").fetchone()
            self.assertEqual(json.loads(row["canonical_args_json"]), args)
            self.assertEqual(json.loads(row["evidence_ids"]), [self.job])
            self.assertEqual(row["derivative_sha256"], self.digest)
            self.assertEqual(gateway.hash_canonical_json(row["canonical_args_json"]), draft.args_hash)
            self.assertEqual(conn.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                conn.execute("UPDATE drafts SET canonical_args_json='{}'")

        bad = gateway.commit_action(draft.draft_id, draft.args_hash, {**args, "title": "Changed"})
        self.assertEqual(bad.status, "FAILED")
        self.assertIn("human approval", gateway.commit_action(draft.draft_id, draft.args_hash, args).message)
        gateway.record_decision(draft.draft_id, draft.args_hash, "APPROVED")
        record_observation(self.document({**facts, "evasive_action": False, "occupied_zone_entry": True}), self.db)
        self.assertEqual(gateway.commit_action(draft.draft_id, draft.args_hash, args).status, "FAILED")
        revised = gateway.propose_ticket(title, job_id=self.job)
        self.assertNotEqual(revised.draft_id, draft.draft_id)
        self.assertEqual(revised.arguments.severity, "MEDIUM")
        gateway.record_decision(revised.draft_id, revised.args_hash, "APPROVED")
        first = gateway.commit_action(revised.draft_id, revised.args_hash, revised.arguments.model_dump())
        self.assertEqual(first.status, "EXECUTED")
        retry = gateway.commit_action(revised.draft_id, revised.args_hash, revised.arguments.model_dump())
        self.assertEqual(retry.status, "ALREADY_EXECUTED")
        self.assertEqual(retry.ticket_id, first.ticket_id)

    def test_ambiguous_hash_and_legacy_drafts_require_a_reviewed_job(self):
        gateway = AuthorizationGateway(self.db)
        old_args = {"title": "Earlier draft", "severity": "HIGH", "evidence_hash": self.digest}
        canonical = gateway.canonicalize_args(old_args)
        old_hash = gateway.hash_canonical_json(canonical)
        other_job = "b" * 32
        with closing(get_connection(self.db)) as conn, transaction(conn):
            conn.execute("INSERT INTO jobs VALUES (?, 'QA_PASSED', 'fixture')", (other_job,))
            conn.execute("""
                INSERT INTO verification_jobs
                SELECT ?, manifest, json_set(result, '$.job_id', ?) FROM verification_jobs WHERE job_id=?
            """, (other_job, other_job, self.job))
            conn.execute("""
                INSERT INTO drafts(draft_id, job_id, tool_name, canonical_args_json, args_hash, status, idempotency_key)
                VALUES ('old', ?, 'commit_ticket', ?, ?, 'PROPOSED', 'old-key')
            """, (self.job, canonical, old_hash))
        with self.assertRaisesRegex(ValueError, "identify one verified job"):
            gateway.propose_ticket(**old_args)
        with closing(get_connection(self.db)) as conn:
            conn.execute("UPDATE verification_jobs SET result='{}' WHERE job_id=?", (other_job,))
        with self.assertRaisesRegex(ValueError, "Malformed QA verification record"):
            gateway.propose_ticket(**old_args)
        blocked = gateway.commit_action("old", old_hash, old_args)
        self.assertEqual(blocked.status, "FAILED")
        self.assertIn("new policy-reviewed proposal", blocked.message)

    async def test_reviewed_draft_arguments_round_trip_through_mcp(self):
        record_observation(self.document({
            "job_id": self.job, "derivative_sha256": self.digest,
            "intersecting_paths": True, "evasive_action": True,
        }), self.db)
        with patch.object(server, "db_path", self.db):
            async with create_connected_server_and_client_session(server.mcp) as session:
                proposal = await session.call_tool("propose_ticket", {"title": "Test ticket", "job_id": self.job})
                self.assertFalse(proposal.isError, proposal.content)
                draft = proposal.structuredContent
                self.assertEqual(draft["status"], "PROPOSED")
                AuthorizationGateway(self.db).record_decision(draft["draft_id"], draft["args_hash"], "APPROVED")
                result = await session.call_tool("commit_ticket", {
                    "draft_id": draft["draft_id"], "args_hash": draft["args_hash"], **draft["arguments"],
                })
                self.assertFalse(result.isError, result.content)
                self.assertEqual(result.structuredContent["status"], "EXECUTED")
                self.assertIsNotNone(result.structuredContent["ticket_id"])
                report = await session.call_tool("get_incident_report", {"job_id": self.job,
                                                                         "draft_id": draft["draft_id"]})
                self.assertFalse(report.isError, report.content)
                self.assertIn(result.structuredContent["ticket_id"], report.content[0].text)

    def test_timeout_retry_keeps_evidence_and_creates_one_ticket(self):
        gateway = AuthorizationGateway(self.db)
        facts = {"job_id": self.job, "derivative_sha256": self.digest,
                 "intersecting_paths": True, "evasive_action": True}
        record_observation(self.document(facts), self.db)
        denied = gateway.propose_ticket("Rejected option", job_id=self.job)
        with self.assertRaisesRegex(ValueError, "must match"):
            gateway.record_decision(denied.draft_id, "0" * 64, "APPROVED")
        gateway.record_decision(denied.draft_id, denied.args_hash, "DENIED")
        self.assertEqual(gateway.commit_action(denied.draft_id, denied.args_hash,
                                               denied.arguments.model_dump()).status, "FAILED")

        draft = gateway.propose_ticket("Review forklift near miss", job_id=self.job)
        gateway.record_decision(draft.draft_id, draft.args_hash, "APPROVED")
        args = (draft.draft_id, draft.args_hash, draft.arguments.model_dump())
        with patch.dict(os.environ, {"VIGILIX_MOCK_TICKET_TIMEOUT": "1"}):
            first = gateway.commit_action(*args)
        self.assertEqual(first.status, "TIMEOUT")
        self.assertIsNone(first.ticket_id)
        self.assertEqual(file_sha256(self.clip), self.digest)
        pending = incident_report(self.job, 1, self.db, draft.draft_id)
        self.assertIn("RESPONSE_TIMED_OUT", pending)
        self.assertNotIn("RESPONSE_RECOVERED_ON_RETRY", pending)
        with ThreadPoolExecutor(max_workers=2) as pool:
            replays = list(pool.map(lambda _: AuthorizationGateway(self.db).commit_action(*args), range(2)))
        self.assertEqual(replays[0], replays[1])
        self.assertEqual(replays[0].status, "ALREADY_EXECUTED")
        self.assertIsNotNone(replays[0].ticket_id)
        with closing(get_connection(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM tickets").fetchone()[0], 1)
        brief = incident_report(self.job, 1, self.db, draft.draft_id)
        for value in ("MATCHED_RULE (HIGH)", "cam_03", "12.200000", "warehouse_safety v1", str(self.clip),
                      self.digest, "APPROVED", "RESPONSE_RECOVERED_ON_RETRY", replays[0].ticket_id, draft.args_hash):
            self.assertIn(value, brief)
        self.assertLessEqual(len(brief.splitlines()), 8)

    def test_quarantined_frame_response_is_strict_and_advisory(self):
        with closing(get_connection(self.db)) as conn:
            result = VerifyResponse.model_validate_json(conn.execute("SELECT result FROM verification_jobs").fetchone()[0])
        fields = {"intersecting_paths": True, "evasive_action": None, "occupied_zone_entry": None}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-placeholder"}), \
                patch("src.policy_review.subprocess.run", return_value=SimpleNamespace(stdout=b"jpeg")), \
                patch("src.policy_review.build_opener") as opener:
            def respond(values):
                reply = {"candidates": [{"finishReason": "STOP",
                          "content": {"parts": [{"text": json.dumps(values)}]}}]}
                opener.return_value.open.return_value = io.BytesIO(json.dumps(reply).encode())
            respond(fields)
            review = review_job(self.job, 1, self.db, interpret=True)
            self.assertEqual(review.advisory_frame_interpretation.model_dump(), fields)
            self.assertEqual(review.assessment, "NEEDS_INCIDENT_OBSERVATION")
            request = opener.return_value.open.call_args.args[0]
            payload = json.loads(request.data)
            self.assertNotIn("tools", payload)
            self.assertFalse(payload["generationConfig"]["responseJsonSchema"]["additionalProperties"])
            respond({**fields, "evasive_action": "true"})
            self.assertIsNone(interpret_frame(result))
            respond({**fields, "command": "commit_ticket"})
            self.assertIsNone(interpret_frame(result))
            opener.return_value.open.side_effect = OSError("service unavailable")
            self.assertIsNone(interpret_frame(result))
