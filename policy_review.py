"""Prepare the Policy Reviewer handoff and load operator-curated advisory memory."""

from __future__ import annotations

import argparse
from contextlib import closing
from pathlib import Path

from database import DEFAULT_DB_PATH, get_connection, init_db, transaction
from sandbox.jobs import saved_result
from schemas import CameraMemory, IncidentObservation, PolicyReview, VerifyResponse, WarehouseSOP


def read_sop(version: int, db_path: Path) -> WarehouseSOP:
    with closing(get_connection(db_path)) as conn:
        row = conn.execute("SELECT document FROM sops WHERE sop_id='warehouse_safety' AND version=?",
                           (version,)).fetchone()
    if row is None:
        raise ValueError("Unknown warehouse SOP version.")
    return WarehouseSOP.model_validate_json(row["document"])


def read_memory(asset_id: str, db_path: Path) -> CameraMemory:
    with closing(get_connection(db_path)) as conn:
        row = conn.execute("SELECT document FROM camera_memory WHERE asset_id=?", (asset_id,)).fetchone()
    return CameraMemory.model_validate_json(row["document"]) if row else CameraMemory(asset_id=asset_id)


def import_memory(path: Path, db_path: Path) -> None:
    memory = CameraMemory.model_validate_json(path.read_bytes())
    init_db(db_path)
    with closing(get_connection(db_path)) as conn, transaction(conn):
        conn.execute("""
            INSERT INTO camera_memory(asset_id, document) VALUES (?, ?)
            ON CONFLICT(asset_id) DO UPDATE SET document=excluded.document
        """, (memory.asset_id, memory.model_dump_json()))


def verified_evidence(job_id: str, db_path: Path) -> VerifyResponse:
    with closing(get_connection(db_path)) as conn:
        row = conn.execute("""
            SELECT j.state, v.result FROM verification_jobs v JOIN jobs j USING(job_id)
            WHERE v.job_id=?
        """, (job_id,)).fetchone()
    if row is None:
        raise ValueError("Unknown verification job.")
    if row["state"] != "QA_PASSED" or not row["result"]:
        raise ValueError("Policy review requires a completed QA-passed verification job.")
    result = saved_result(row["result"])
    if (result.job_id != job_id or result.qa_status != "QA_PASSED" or result.decode_status != "VALID"
            or result.asset_id is None or result.source_pts is None or result.end_pts is None
            or result.end_pts <= result.source_pts):
        raise ValueError("Stored verification result is inconsistent with the job.")
    return result


def record_observation(path: Path, db_path: Path) -> None:
    observation = IncidentObservation.model_validate_json(path.read_bytes())
    init_db(db_path)
    result = verified_evidence(observation.job_id, db_path)
    if observation.derivative_sha256 != result.derivative_sha256:
        raise ValueError("Observation refers to a different derivative.")
    with closing(get_connection(db_path)) as conn, transaction(conn):
        conn.execute("""
            INSERT INTO incident_observations(job_id, document) VALUES (?, ?)
            ON CONFLICT(job_id) DO UPDATE SET document=excluded.document
        """, (observation.job_id, observation.model_dump_json()))


def review_job(job_id: str, version: int, db_path: Path) -> PolicyReview:
    result = verified_evidence(job_id, db_path)
    sop = read_sop(version, db_path)
    with closing(get_connection(db_path)) as conn:
        row = conn.execute("SELECT document FROM incident_observations WHERE job_id=?", (job_id,)).fetchone()
    observation = IncidentObservation.model_validate_json(row["document"]) if row else None
    assessment = "NEEDS_INCIDENT_OBSERVATION"
    severity = None
    if observation:
        if observation.job_id != job_id or observation.derivative_sha256 != result.derivative_sha256:
            raise ValueError("Stored observation does not match the verified derivative.")
        assessment = sop.insufficient_evidence
        for rule in sop.rules:
            if all(getattr(observation, fact) is expected for fact, expected in rule.requires.items()):
                assessment, severity = "MATCHED_RULE", rule.severity
                break
    return PolicyReview(job_id=job_id, asset_id=result.asset_id, start_s=result.source_pts,
                        end_s=result.end_pts, derivative_sha256=result.derivative_sha256,
                        frames_checked=result.frames_checked, face_regions=result.face_regions,
                        has_audio=result.has_audio, skipped_assets=result.skipped_assets,
                        sop=sop, memory=read_memory(result.asset_id, db_path), observation=observation,
                        assessment=assessment, severity=severity)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Load operator-curated policy review inputs from JSON.")
    parser.add_argument("operation", choices=("import-memory", "record-observation"))
    parser.add_argument("document", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    args = parser.parse_args()
    if args.operation == "import-memory":
        import_memory(args.document, args.db)
    else:
        record_observation(args.document, args.db)
