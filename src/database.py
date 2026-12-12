"""SQLite (WAL mode) persistence layer for Vigilix."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from src.schemas import WarehouseSOP

DEFAULT_DB_PATH = Path("vigilix.db")


def get_connection(db_path: str | Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode and row factory."""
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Context manager for an explicit IMMEDIATE transaction."""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def init_db(db_path: str | Path = DEFAULT_DB_PATH) -> None:
    """Initialize WAL mode and create the core Vigilix tables if they do not exist."""
    conn = get_connection(db_path)
    try:
        with transaction(conn):
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sops (
                    sop_id TEXT NOT NULL, version INTEGER NOT NULL, document TEXT NOT NULL,
                    PRIMARY KEY (sop_id, version)
                )
            """)
            sop_dir = Path(__file__).resolve().parent.parent / "sops"
            for path in sorted(sop_dir.glob("warehouse_safety_v*.json")):
                sop = WarehouseSOP.model_validate_json(path.read_bytes())
                if path.name != f"{sop.sop_id}_v{sop.version}.json":
                    raise ValueError("SOP filename must match the document identity and version.")
                document = sop.model_dump_json()
                conn.execute("INSERT INTO sops VALUES (?, ?, ?) ON CONFLICT(sop_id, version) DO NOTHING",
                             (sop.sop_id, sop.version, document))
                installed = conn.execute("SELECT document FROM sops WHERE sop_id=? AND version=?",
                                         (sop.sop_id, sop.version)).fetchone()
                if installed["document"] != document:
                    raise ValueError("Published SOP differs from the stored version. Publish a new version.")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS camera_memory (
                    asset_id TEXT PRIMARY KEY, document TEXT NOT NULL
                )
            """)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS videos (
                    asset_id TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    first_pts REAL NOT NULL,
                    last_pts REAL NOT NULL,
                    has_audio INTEGER NOT NULL CHECK (has_audio IN (0, 1))
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS video_windows (
                    asset_id TEXT NOT NULL REFERENCES videos(asset_id),
                    start_pts REAL NOT NULL,
                    end_pts REAL NOT NULL CHECK (end_pts > start_pts),
                    search_text TEXT NOT NULL,
                    PRIMARY KEY (asset_id, start_pts)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS verification_jobs (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                    manifest TEXT NOT NULL,
                    result TEXT
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incident_observations (
                    job_id TEXT PRIMARY KEY REFERENCES verification_jobs(job_id),
                    document TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS drafts (
                    draft_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    canonical_args_json TEXT NOT NULL,
                    args_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE
                );
                """
            )
            # Older drafts retain their original hashes and lack a policy evidence binding.
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(drafts)")}
            if "evidence_ids" not in columns:
                conn.execute("ALTER TABLE drafts ADD COLUMN evidence_ids TEXT")
            if "derivative_sha256" not in columns:
                conn.execute("ALTER TABLE drafts ADD COLUMN derivative_sha256 TEXT")
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS freeze_draft_payload
                BEFORE UPDATE OF draft_id, job_id, tool_name, canonical_args_json, args_hash,
                                 idempotency_key, evidence_ids, derivative_sha256 ON drafts
                BEGIN
                    SELECT RAISE(ABORT, 'Draft payload is immutable');
                END
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS draft_approvals (
                    draft_id TEXT PRIMARY KEY REFERENCES drafts(draft_id),
                    args_hash TEXT NOT NULL,
                    decision TEXT NOT NULL CHECK (decision IN ('APPROVED', 'DENIED')),
                    decided_at TEXT NOT NULL
                )
            """)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL
                );
                """
            )
    finally:
        conn.close()


def upsert_job(job_id: str, state: str, db_path: str | Path = DEFAULT_DB_PATH) -> None:
    """Insert or update a job's state in the jobs table."""
    now_iso = datetime.now(timezone.utc).isoformat()
    conn = get_connection(db_path)
    try:
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO jobs (job_id, state, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET state = excluded.state;
                """,
                (job_id, state, now_iso),
            )
    finally:
        conn.close()

