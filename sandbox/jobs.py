"""Bind a Scout search to a private staging directory and one durable verification result."""

import json
import shutil
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from src.database import get_connection, transaction
from src.schemas import StageResponse, VerifyResponse
from src.video_index import file_sha256, probe, search_index
from sandbox.daytona_runner import backend, run_candidate


AUDIO_UNAVAILABLE_WARNING = "Audio unavailable \u2014 visual-only verification used"


def stage_window(source, staged, start, end):
    """Write only the selected video frames, retaining their original presentation times."""
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
        "-copyts", "-i", str(source), "-map", "0:V:0", "-map_metadata", "-1", "-an",
        "-vf", f"settb=1/1000000,trim=start={start:.6f}:end={end + 0.000001:.6f}",
        "-fps_mode", "passthrough", "-enc_time_base", "1:1000000",
        "-c:v", "ffv1", "-threads", "1", "-f", "nut", str(staged),
    ]
    result = subprocess.run(command, capture_output=True, timeout=120)
    if result.returncode or result.stderr.strip():
        raise ValueError("Candidate window could not be staged.")
    frames = probe(staged, "-select_streams", "V:0", "-show_entries", "frame=pts_time").get("frames", [])
    pts = [float(frame["pts_time"]) for frame in frames if "pts_time" in frame]
    if not pts or min(pts) != start or max(pts) != end:
        raise ValueError("Staged clip does not preserve the candidate frame timestamps.")


def stage(query, db_path):
    backend()
    candidates = search_index(query, db_path)
    if not candidates:
        raise ValueError("No indexed candidate matches the query.")
    job_id = uuid4().hex
    inbox = db_path.resolve().parent / ".vigilix" / job_id / "inbox"
    inbox.mkdir(parents=True, mode=0o700)
    manifest = []
    try:
        with closing(get_connection(db_path)) as conn:
            for position, candidate in enumerate(candidates):
                row = conn.execute("SELECT source_path, source_sha256, has_audio FROM videos WHERE asset_id=?",
                                   (candidate.asset_id,)).fetchone()
                staged = inbox / str(position)
                source = Path(row["source_path"])
                failure = None
                digest = None
                try:
                    if file_sha256(source) != row["source_sha256"]:
                        failure = "HASH_MISMATCH"
                    else:
                        stage_window(source, staged, candidate.start_pts, candidate.end_pts)
                        if file_sha256(source) != row["source_sha256"]:
                            failure = "HASH_MISMATCH"
                        else:
                            digest = file_sha256(staged)
                except FileNotFoundError:
                    if source.exists():
                        raise
                    failure = "MISSING"
                except (ValueError, subprocess.TimeoutExpired):
                    failure = "DECODE_FAILED"
                if failure:
                    staged.unlink(missing_ok=True)
                manifest.append(dict(asset_id=candidate.asset_id, start_pts=candidate.start_pts,
                                     end_pts=candidate.end_pts, score=candidate.retrieval_score,
                                     source_sha256=row["source_sha256"], staged_sha256=digest,
                                     source_has_audio=bool(row["has_audio"]), failure=failure))
            with transaction(conn):
                conn.execute("INSERT INTO jobs VALUES (?, 'STAGED', ?)",
                             (job_id, datetime.now(timezone.utc).isoformat()))
                conn.execute("INSERT INTO verification_jobs(job_id, manifest) VALUES (?, ?)",
                             (job_id, json.dumps(manifest)))
    except Exception:
        shutil.rmtree(inbox)
        raise
    return StageResponse(job_id=job_id, candidates=candidates)


def saved_result(payload):
    result = VerifyResponse.model_validate_json(payload)
    if result.qa_status == "QA_PASSED":
        if result.sandbox_path is None or result.derivative_sha256 is None:
            raise ValueError("Stored verification is missing its derivative path or hash.")
        path = Path(result.sandbox_path)
        if not path.is_file() or file_sha256(path) != result.derivative_sha256:
            raise ValueError("Stored derivative failed its integrity check.")
    return result


def verify_job(job_id, db_path):
    with closing(get_connection(db_path)) as conn:
        row = conn.execute("SELECT manifest, result FROM verification_jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown staged verification job.")
    if row["result"]:
        return saved_result(row["result"])

    candidates = json.loads(row["manifest"])
    if any("staged_sha256" not in candidate for candidate in candidates):
        raise ValueError("This pending job predates window-only staging. Stage the query again.")
    job_dir = db_path.resolve().parent / ".vigilix" / job_id
    inbox = job_dir / "inbox"
    destination = job_dir / uuid4().hex
    failures = {}
    try:
        for position, candidate in enumerate(candidates):
            asset = candidate["asset_id"]
            failure = candidate.pop("failure")
            if failure is None:
                result = run_candidate(inbox / str(position), candidate, destination, job_id)
                if result.decode_status != "CORRUPT":
                    result.asset_id = asset
                    if result.has_audio is False:
                        result.warnings.append(AUDIO_UNAVAILABLE_WARNING)
                    break
            failures[asset] = failure or "DECODE_FAILED"
        else:
            result = VerifyResponse(job_id=job_id, decode_status="CORRUPT", qa_status="QA_FAILED",
                                    error_message="All candidate sources were missing, changed, or undecodable.")
        result.skipped_assets = list(failures)
        result.source_failures = failures
        with closing(get_connection(db_path)) as conn, transaction(conn):
            changed = conn.execute("UPDATE verification_jobs SET result=? WHERE job_id=? AND result IS NULL",
                                   (result.model_dump_json(), job_id)).rowcount
            if changed:
                conn.execute("UPDATE jobs SET state=? WHERE job_id=?", (result.qa_status, job_id))
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        # A concurrent successful verification may already have released its input files.
        with closing(get_connection(db_path)) as conn:
            completed = conn.execute("SELECT result FROM verification_jobs WHERE job_id=?", (job_id,)).fetchone()[0]
        if completed:
            return saved_result(completed)
        raise
    if not changed:
        shutil.rmtree(destination, ignore_errors=True)
        return verify_job(job_id, db_path)
    shutil.rmtree(inbox, ignore_errors=True)
    return result
