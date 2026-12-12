"""Verifier integration tests using generated media and private temporary storage."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from mcp.shared.memory import create_connected_server_and_client_session

import json
from contextlib import closing

from src import server
from src.gateway import AuthorizationGateway
from src.database import get_connection, init_db
from src.policy_review import record_observation
from sandbox import verify_and_redact as worker
from sandbox.daytona_runner import backend, run_candidate
from src.video_index import file_sha256, index_video, probe


class BackendTests(unittest.TestCase):
    def test_daytona_failure_deletes_sandbox_and_never_falls_back(self):
        sdk = MagicMock()
        client = sdk.Daytona.return_value
        box = client.create.return_value
        box.process.exec.return_value.exit_code = 1
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {"daytona": sdk}), patch.dict(
            os.environ, {"DAYTONA_API_KEY": "test", "DAYTONA_SNAPSHOT": "media", "VIGILIX_OFFLINE_TEST": "1"}
        ), patch("sandbox.daytona_runner.subprocess.run") as local:
            root = Path(temp)
            source = root / "source.bin"
            source.write_bytes(b"synthetic")
            with self.assertRaisesRegex(RuntimeError, "Daytona media worker failed"):
                run_candidate(source, {}, root / "output", "job")
            self.assertEqual(box.fs.upload_file.call_count, 3)
            box.process.exec.assert_called_once_with("python3 worker.py", cwd="/tmp/sightclip", timeout=240)
            client.delete.assert_called_once_with(box)
            local.assert_not_called()

    def test_local_execution_requires_explicit_flag_and_absent_key(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "Configure Daytona"):
                backend()
            os.environ["VIGILIX_OFFLINE_TEST"] = "1"
            self.assertEqual(backend(), "offline")
            os.environ["DAYTONA_API_KEY"] = "test"
            with self.assertRaisesRegex(ValueError, "DAYTONA_SNAPSHOT"):
                backend()


@unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "requires FFmpeg")
class VerifierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "vigilix.db"
        init_db(self.db)
        for context in (patch.object(server, "db_path", self.db),
                        patch.dict(os.environ, {"DAYTONA_API_KEY": "", "VIGILIX_OFFLINE_TEST": "1"})):
            context.start()
            self.addCleanup(context.stop)
        self.source = self.root / "synthetic.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=80x60:r=5:d=12",
                        "-vf", "setpts=PTS+2/TB", "-fps_mode", "passthrough", "-c:v", "mpeg4",
                        str(self.source)], check=True, timeout=30)
        index_video("cam_b", self.source, "loading dock", db_path=self.db)

    async def test_mcp_same_job_fallback_verified_hash_silent_warning_and_replay(self):
        other = self.root / "alternate.mp4"
        shutil.copyfile(self.source, other)
        index_video("cam_a", other, "loading dock", db_path=self.db)
        other.write_bytes(b"damaged after indexing")
        async with create_connected_server_and_client_session(server.mcp) as session:
            stage = await session.call_tool("stage_clip_to_sandbox", {"query": "loading dock"})
            self.assertFalse(stage.isError, stage.content)
            job = stage.structuredContent["job_id"]
            answer = await session.call_tool("verify_and_redact", {"job_id": job})
            self.assertFalse(answer.isError, answer.content)
            result = answer.structuredContent
            self.assertEqual(result["job_id"], job)
            self.assertEqual(result["skipped_assets"], ["cam_a"])
            self.assertEqual(result["source_failures"], {"cam_a": "HASH_MISMATCH"})
            self.assertEqual(result["asset_id"], "cam_b")
            self.assertEqual(result["qa_status"], "QA_PASSED")
            self.assertEqual(result["source_pts"], 2.0)
            self.assertEqual(result["warnings"], ["Audio unavailable — visual-only verification used"])
            self.assertTrue(Path(result["keyframe"]).is_file())
            self.assertEqual(result["derivative_sha256"], file_sha256(Path(result["sandbox_path"])))
            replay = await session.call_tool("verify_and_redact", {"job_id": job})
            self.assertEqual(replay.structuredContent, result)
            for tool, args in [("get_sop", {"version": 1}), ("get_memory", {"asset_id": "cam_b"})]:
                lookup = await session.call_tool(tool, args)
                self.assertFalse(lookup.isError, lookup.content)
            review = await session.call_tool("review_evidence", {"job_id": job})
            self.assertFalse(review.isError, review.content)
            handoff = review.structuredContent
            self.assertEqual(handoff["derivative_sha256"], result["derivative_sha256"])
            self.assertEqual(handoff["assessment"], "NEEDS_INCIDENT_OBSERVATION")
            self.assertEqual(handoff["skipped_assets"], ["cam_a"])
            self.assertNotIn("sandbox_path", handoff)
            proposal_args = {"title": "Synthetic forklift near miss", "job_id": job}
            premature = await session.call_tool("propose_ticket", proposal_args)
            self.assertTrue(premature.isError)
            observation_path = self.root / "observation.json"
            observation_path.write_text(json.dumps({"job_id": job, "derivative_sha256": result["derivative_sha256"],
                                                    "intersecting_paths": True, "evasive_action": True}), encoding="utf-8")
            record_observation(observation_path, self.db)
            proposal = await session.call_tool("propose_ticket", proposal_args)
            self.assertFalse(proposal.isError, proposal.content)
            draft = proposal.structuredContent
            self.assertEqual(draft["status"], "PROPOSED")
            self.assertEqual(draft["arguments"]["severity"], "HIGH")
            self.assertEqual(draft["arguments"]["evidence"]["skipped_assets"], ["cam_a"])
            self.assertFalse(draft["arguments"]["evidence"]["has_audio"])
            commit_args = {"draft_id": draft["draft_id"], "args_hash": draft["args_hash"], **draft["arguments"]}
            evidence = commit_args["evidence"]
            observation = {key: value for key, value in evidence["observation"].items()
                           if key != "occupied_zone_entry"}
            incomplete = await session.call_tool(
                "commit_ticket", {**commit_args, "evidence": {**evidence, "observation": observation}}
            )
            self.assertFalse(incomplete.isError, incomplete.content)
            self.assertEqual(incomplete.structuredContent["status"], "FAILED")
            self.assertIn("Hash mismatch", incomplete.structuredContent["message"])
            AuthorizationGateway(server.db_path).record_decision(draft["draft_id"], draft["args_hash"], "APPROVED")
            Path(result["sandbox_path"]).write_bytes(b"changed")
            stale = await session.call_tool("commit_ticket", commit_args)
            self.assertFalse(stale.isError, stale.content)
            self.assertEqual(stale.structuredContent["status"], "FAILED")
            self.assertIn("no longer valid", stale.structuredContent["message"])
            self.assertTrue((await session.call_tool("propose_ticket", proposal_args)).isError)
            tampered = await session.call_tool("verify_and_redact", {"job_id": job})
            self.assertTrue(tampered.isError)
            rejected = await session.call_tool("review_evidence", {"job_id": job})
            self.assertTrue(rejected.isError)

    async def test_low_score_returns_only_contact_sheet(self):
        job = await server.stage_clip_to_sandbox("loading forklift")
        result = await server.verify_and_redact(job.job_id)
        self.assertEqual(result.qa_status, "INCONCLUSIVE")
        brief = await server.get_incident_report(job.job_id)
        self.assertIn("Retrieval score 0.5 is below 0.75", brief)
        self.assertIn("Audio unavailable \u2014 visual-only verification used", brief)
        self.assertIsNone(result.derivative_sha256)
        self.assertIsNone(result.sandbox_path)
        self.assertTrue(Path(result.contact_sheet).is_file())
        with self.assertRaisesRegex(ValueError, "QA-passed"):
            AuthorizationGateway(self.db).propose_ticket("Blocked", job_id=job.job_id)

    def test_worker_rejects_undecodable_bytes_even_when_the_hash_matches(self):
        corrupt = self.root / "corrupt.bin"
        corrupt.write_bytes(b"invalid container")
        result = run_candidate(corrupt, {"source_sha256": file_sha256(corrupt)},
                               self.root / "output", "test")
        self.assertEqual(result.decode_status, "CORRUPT")
        self.assertFalse((self.root / "output").exists())

    def test_residual_detection_blocks_release(self):
        shutil.copyfile(self.source, self.root / "source.bin")
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        def disagree(detector, frame, neighbors):
            return [(5, 5, 22, 22)] if neighbors == 2 else []
        with patch.object(worker, "faces", side_effect=disagree):
            result = worker.verify(dict(source_sha256=file_sha256(self.source), start_pts=2.0,
                                        end_pts=13.8, score=1.0))
        self.assertEqual(result["qa_status"], "BLOCKED_REDACTION")
        self.assertNotIn("derivative_sha256", result)
        self.assertTrue(Path("contact.png").is_file())
        job_id = "e" * 32
        with closing(get_connection(self.db)) as conn:
            conn.execute("INSERT INTO jobs VALUES (?, 'BLOCKED_REDACTION', 'fixture')", (job_id,))
            conn.execute("INSERT INTO verification_jobs VALUES (?, '[]', ?)",
                         (job_id, json.dumps({**result, "job_id": job_id})))
        with self.assertRaisesRegex(ValueError, "QA-passed"):
            AuthorizationGateway(self.db).propose_ticket("Blocked", job_id=job_id)

    async def test_stage_preserves_original_pts_and_uploads_only_selected_frames(self):
        source = self.root / "long.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=80x60:r=5:d=45",
                        "-c:v", "mpeg4", str(source)], check=True, timeout=30)
        index_video("cam_c", source, "forklifts close call at dock 2", 11, self.db)
        job = await server.stage_clip_to_sandbox("find the forklift near-miss dock 2")
        self.assertEqual(job.candidates[0].retrieval_score, 1.0)
        staged = self.root / ".vigilix" / job.job_id / "inbox" / "0"
        frames = probe(staged, "-select_streams", "V:0", "-show_entries", "frame=pts_time")["frames"]
        self.assertEqual([float(f["pts_time"]) for f in frames], [11 + i / 5 for i in range(101)])
        with closing(get_connection(self.db)) as conn:
            manifest = json.loads(conn.execute("SELECT manifest FROM verification_jobs WHERE job_id=?",
                                               (job.job_id,)).fetchone()[0])
        self.assertEqual(manifest[0]["staged_sha256"], file_sha256(staged))
        self.assertEqual(manifest[0]["source_sha256"], file_sha256(source))
        result = await server.verify_and_redact(job.job_id)
        self.assertEqual((result.qa_status, result.source_pts, result.end_pts), ("QA_PASSED", 11, 31))

    async def test_full_synthetic_investigation_through_approval_and_report(self):
        # 16.4 - 6.4 is just under 10 in binary floating point.
        source = self.root / "ten-second-window.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=80x60:r=5:d=10.2",
             "-vf", "setpts=PTS+32", "-fps_mode", "passthrough", "-c:v", "mpeg4", str(source)],
            check=True, timeout=30,
        )
        index_video("cam_boundary", source, "minimum window", db_path=self.db)
        async with create_connected_server_and_client_session(server.mcp) as session:
            async def call(tool, **args):
                response = await session.call_tool(tool, args)
                self.assertFalse(response.isError, response.content)
                return response.structuredContent

            found = await call("search_moments", query="minimum window")
            candidate = found["result"][0]
            self.assertEqual(candidate["asset_id"], "cam_boundary")
            self.assertEqual((candidate["start_s"], candidate["end_s"]), (6.4, 16.4))
            self.assertNotIn("SHORT_WINDOW", candidate["warnings"])
            staged = await call("stage_clip_to_sandbox", query="minimum window")
            job_id = staged["job_id"]
            verified = await call("verify_and_redact", job_id=job_id)
            self.assertEqual(verified["qa_status"], "QA_PASSED")
            pending = await call("review_evidence", job_id=job_id)
            self.assertEqual(pending["assessment"], "NEEDS_INCIDENT_OBSERVATION")

            observation = self.root / "operator.json"
            facts = {"job_id": job_id, "derivative_sha256": verified["derivative_sha256"],
                     "intersecting_paths": True, "evasive_action": True}
            observation.write_text(json.dumps(facts), encoding="utf-8")
            record_observation(observation, self.db)
            reviewed = await call("review_evidence", job_id=job_id)
            self.assertEqual((reviewed["assessment"], reviewed["severity"]), ("MATCHED_RULE", "HIGH"))
            draft = await call("propose_ticket", job_id=job_id, title="Synthetic forklift near miss")
            commit_args = {"draft_id": draft["draft_id"], "args_hash": draft["args_hash"], **draft["arguments"]}
            self.assertEqual((await call("commit_ticket", **commit_args))["status"], "FAILED")
            subprocess.run(
                [sys.executable, "-B", "-m", "src.gateway", draft["draft_id"], draft["args_hash"], "--db", str(self.db)],
                cwd=Path(__file__).resolve().parent, input="APPROVED\n", text=True,
                capture_output=True, check=True, timeout=30,
            )
            committed = await call("commit_ticket", **commit_args)
            self.assertEqual(committed["status"], "EXECUTED")

            facts.update(evasive_action=False, occupied_zone_entry=True)
            observation.write_text(json.dumps(facts), encoding="utf-8")
            record_observation(observation, self.db)
            current = await call("review_evidence", job_id=job_id)
            self.assertEqual(current["severity"], "MEDIUM")
            await call("propose_ticket", job_id=job_id, title="New unapproved proposal")
            for report_args in ({}, {"draft_id": draft["draft_id"]}):
                report = (await call("get_incident_report", job_id=job_id, **report_args))["result"]
                self.assertIn("MATCHED_RULE (HIGH)", report)
                self.assertNotIn("MEDIUM", report)
                self.assertIn("APPROVED / EXECUTED", report)
                self.assertIn(committed["ticket_id"], report)
                self.assertIn(verified["derivative_sha256"], report)
                self.assertIn("Audio unavailable \u2014 visual-only verification used", report)
                self.assertLessEqual(len(report.splitlines()), 8)
