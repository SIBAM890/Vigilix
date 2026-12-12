"""Bind a Scout search to a private staging directory and one durable verification result."""

import json
import shutil
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from database import get_connection, transaction
from schemas import StageResponse, VerifyResponse
from video_index import file_sha256, search_index
from sandbox.daytona_runner import backend, run_candidate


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
                row = conn.execute("SELECT source_path, source_sha256 FROM videos WHERE asset_id=?",
                                   (candidate.asset_id,)).fetchone()
                staged = inbox / str(position)
                try:
                    shutil.copyfile(row["source_path"], staged)
                    failure = None if file_sha256(staged) == row["source_sha256"] else "HASH_MISMATCH"
                except FileNotFoundError:
                    failure = "MISSING"
                manifest.append(dict(asset_id=candidate.asset_id, start_pts=candidate.start_pts,
                                     end_pts=candidate.end_pts, score=candidate.retrieval_score,
                                     source_sha256=row["source_sha256"], failure=failure))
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

    job_dir = db_path.resolve().parent / ".vigilix" / job_id
    inbox = job_dir / "inbox"
    destination = job_dir / uuid4().hex
    failures = {}
    try:
        for position, candidate in enumerate(json.loads(row["manifest"])):
            asset = candidate["asset_id"]
            failure = candidate.pop("failure")
            if failure is None:
                result = run_candidate(inbox / str(position), candidate, destination, job_id)
                if result.decode_status != "CORRUPT":
                    result.asset_id = asset
                    if result.has_audio is False:
                        result.warnings.append("Audio unavailable — visual-only verification used")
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
