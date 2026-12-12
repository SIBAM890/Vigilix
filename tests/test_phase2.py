"""Exercise the Scout index and its public FastMCP contract."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.shared.memory import create_connected_server_and_client_session

from src import server
from src.database import init_db
from src.video_index import index_video


def sample_probe(path: Path, *options: str) -> dict:
    if "-show_streams" in options:
        return {"streams": [{"codec_type": "video"}]}
    return {"frames": [{"pts_time": value} for value in ("2.200000", "2.400000", "13.800000", "14.100000")]}


class ScoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="vigilix-scout-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.db_path = self.directory / "vigilix.db"
        init_db(self.db_path)
        db_override = patch.object(server, "db_path", self.db_path)
        db_override.start()
        self.addCleanup(db_override.stop)

    def index_sample(self, asset_id: str, description: str, from_second: float = 0.0) -> None:
        source = self.directory / f"{asset_id}.mp4"
        source.write_bytes(b"sample video bytes")
        with patch("src.video_index.probe", side_effect=sample_probe):
            index_video(asset_id, source, description, from_second, self.db_path)

    async def test_scout_returns_manifest_matches_and_real_probe_values_over_mcp(self) -> None:
        self.index_sample("cam_01", "forklift loading dock")
        self.index_sample("cam_02", "forklift parking bay")
        self.index_sample("cam_03", "forklift near storage")
        self.index_sample("cam_04", "forklift turning")
        self.index_sample("cam_01", "loading dock", from_second=2.3)

        async with create_connected_server_and_client_session(server.mcp) as session:
            result = await session.call_tool("search_moments", {"query": "FORKLIFT loading dock"})
            self.assertFalse(result.isError, result.content)
            candidates = result.structuredContent["result"]
            self.assertEqual([candidate["asset_id"] for candidate in candidates], ["cam_01", "cam_02", "cam_03"])
            self.assertEqual(candidates[0], {
                "asset_id": "cam_01", "start_s": 2.2, "end_s": 14.1, "score": 1.0,
                "warnings": ["AUDIO_UNAVAILABLE"],
            })
            self.assertEqual(json.loads(result.content[0].text), candidates[0])
            self.assertIn("LOW_CONFIDENCE", candidates[1]["warnings"])

            metadata = await session.call_tool("get_video_metadata", {"asset_id": "cam_01"})
            self.assertFalse(metadata.isError, metadata.content)
            self.assertEqual(set(metadata.structuredContent["result"]), {
                "asset_id", "source_sha256", "first_pts", "last_pts", "has_audio",
            })

    async def test_tool_annotations_and_fail_closed_ticket_workflow(self) -> None:
        async with create_connected_server_and_client_session(server.mcp) as session:
            tools = (await session.list_tools()).tools
            self.assertEqual({tool.name: (tool.annotations.readOnlyHint, tool.annotations.destructiveHint)
                              for tool in tools}, {
                "search_moments": (True, False), "get_video_metadata": (True, False),
                "get_sop": (True, False), "get_memory": (True, False), "review_evidence": (True, False),
                "stage_clip_to_sandbox": (False, False), "verify_and_redact": (False, False),
                "propose_ticket": (False, False),
                "commit_ticket": (False, True),
                "get_incident_report": (True, False),
            })
            self.assertTrue(all(tool.inputSchema.get("additionalProperties") is False for tool in tools))
            invalid_search = await session.call_tool("search_moments", {"query": 123})
            self.assertTrue(invalid_search.isError)
            extra_argument = await session.call_tool("search_moments", {"query": "forklift", "start_s": 1})
            self.assertTrue(extra_argument.isError)

            verify = await session.call_tool("verify_and_redact", {
                "job_id": "0" * 32,
            })
            self.assertTrue(verify.isError)
            self.assertIn("Unknown staged verification job", verify.content[0].text)

            ticket_args = {"title": "Synthetic near miss", "severity": "HIGH", "evidence_hash": "a" * 64}
            proposed = await session.call_tool("propose_ticket", ticket_args)
            self.assertTrue(proposed.isError)
            committed = await session.call_tool("commit_ticket", {
                **ticket_args, "draft_id": "draft_123", "args_hash": "b" * 64,
            })
            self.assertFalse(committed.isError, committed.content)
            self.assertEqual(committed.structuredContent["status"], "FAILED")
            self.assertIsNone(committed.structuredContent["ticket_id"])

    def test_empty_index_and_unknown_asset(self) -> None:
        self.assertEqual(server.search_moments("forklift"), [])
        self.assertIsNone(server.get_video_metadata("unknown"))

    def test_conflicting_asset_bytes_leave_the_original_index_intact(self) -> None:
        self.index_sample("cam_01", "forklift")
        source = self.directory / "cam_01.mp4"
        source.write_bytes(b"different footage")
        with patch("src.video_index.probe", side_effect=sample_probe):
            with self.assertRaisesRegex(ValueError, "different source bytes"):
                index_video("cam_01", source, "changed description", db_path=self.db_path)

        self.assertEqual(len(server.search_moments("forklift")), 1)
        self.assertEqual(server.search_moments("changed"), [])

    @unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "requires FFmpeg on PATH")
    def test_real_silent_video_pts_and_corrupt_input(self) -> None:
        source = self.directory / "silent.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x48:r=5:d=14",
            "-vf", "setpts=PTS+2/TB", "-fps_mode", "passthrough", "-c:v", "mpeg4", str(source),
        ], check=True, timeout=30)
        metadata = index_video("silent", source, "forklift", from_second=2.13, db_path=self.db_path)
        self.assertFalse(metadata.has_audio)
        self.assertGreater(metadata.first_pts, 0)
        timestamps = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries", "frame=pts_time",
            "-of", "csv=p=0", str(source),
        ], text=True, timeout=30)
        actual_pts = [float(line) for line in timestamps.splitlines() if line]
        candidate, = server.search_moments("forklift")
        self.assertEqual(candidate.start_pts, min(value for value in actual_pts if value >= 2.13))
        self.assertEqual(candidate.end_pts, max(value for value in actual_pts if value <= candidate.start_pts + 20))
        self.assertIn("AUDIO_UNAVAILABLE", candidate.warnings)

        corrupt = self.directory / "corrupt.mp4"
        corrupt.write_bytes(b"invalid video")
        with self.assertRaisesRegex(ValueError, "ffprobe could not read"):
            index_video("corrupt", corrupt, "forklift", db_path=self.db_path)
        self.assertIsNone(server.get_video_metadata("corrupt"))


if __name__ == "__main__":
    unittest.main()
