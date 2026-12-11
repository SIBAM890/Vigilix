"""Propose -> Commit authorization gateway for irreversible Vigilix actions."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from database import DEFAULT_DB_PATH, get_connection, init_db, transaction
from schemas import CommitResponse, DraftResponse


class AuthorizationGateway:
    """Enforces human-in-the-loop Propose -> Commit gating backed by SQLite."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        init_db(self.db_path)

    @staticmethod
    def canonicalize_args(args_dict: dict[str, Any]) -> str:
        """Serialize arguments into a deterministic, canonical JSON string."""
        return json.dumps(args_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    @staticmethod
    def hash_canonical_json(canonical_json: str) -> str:
        """Compute SHA-256 hex digest of a canonical JSON string."""
        return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    @staticmethod
    def _build_idempotency_key(job_id: str, tool_name: str, args_hash: str) -> str:
        raw = f"{job_id}:{tool_name}:{args_hash}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _build_preview_text(job_id: str, tool_name: str, canonical_json: str) -> str:
        return f"[PROPOSED] job={job_id} tool={tool_name} args={canonical_json}"

    def propose_action(
        self,
        job_id: str,
        tool_name: str,
        args_dict: dict[str, Any],
    ) -> DraftResponse:
        """Create a canonical draft proposal in SQLite and return its draft_id and args_hash."""
        if not job_id or not tool_name:
            raise ValueError("job_id and tool_name must be non-empty strings")

        canonical_json = self.canonicalize_args(args_dict)
        args_hash = self.hash_canonical_json(canonical_json)
        idempotency_key = self._build_idempotency_key(job_id, tool_name, args_hash)
        preview_text = self._build_preview_text(job_id, tool_name, canonical_json)

        conn = get_connection(self.db_path)
        try:
            with transaction(conn):
                existing = conn.execute(
                    "SELECT draft_id, args_hash, status FROM drafts WHERE idempotency_key = ?;",
                    (idempotency_key,),
                ).fetchone()

                if existing is not None:
                    return DraftResponse(
                        draft_id=existing["draft_id"],
                        args_hash=existing["args_hash"],
                        preview_text=preview_text,
                        status=existing["status"],
                    )

                draft_id = f"draft_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO drafts (
                        draft_id, job_id, tool_name, canonical_args_json,
                        args_hash, status, idempotency_key
                    )
                    VALUES (?, ?, ?, ?, ?, 'PROPOSED', ?);
                    """,
                    (draft_id, job_id, tool_name, canonical_json, args_hash, idempotency_key),
                )

            return DraftResponse(
                draft_id=draft_id,
                args_hash=args_hash,
                preview_text=preview_text,
                status="PROPOSED",
            )
        finally:
            conn.close()

    def commit_action(
        self,
        draft_id: str,
        submitted_args_hash: str,
        explicit_args: dict[str, Any],
    ) -> CommitResponse:
        """Verify draft state and argument hashes, then atomically create ticket and mark EXECUTED."""
        explicit_canonical = self.canonicalize_args(explicit_args)
        explicit_hash = self.hash_canonical_json(explicit_canonical)

        conn = get_connection(self.db_path)
        try:
            with transaction(conn):
                draft = conn.execute(
                    """
                    SELECT draft_id, args_hash, status, idempotency_key
                    FROM drafts
                    WHERE draft_id = ?;
                    """,
                    (draft_id,),
                ).fetchone()

                if draft is None:
                    return CommitResponse(
                        status="FAILED",
                        ticket_id=None,
                        message=f"Draft '{draft_id}' not found.",
                    )

                if draft["status"] != "PROPOSED":
                    return CommitResponse(
                        status="FAILED",
                        ticket_id=None,
                        message=f"Draft '{draft_id}' cannot be committed from status '{draft['status']}'.",
                    )

                stored_hash: str = draft["args_hash"]
                if not hmac.compare_digest(submitted_args_hash, stored_hash):
                    return CommitResponse(
                        status="FAILED",
                        ticket_id=None,
                        message="SECURITY ALERT: Hash mismatch between submitted_args_hash and stored draft.",
                    )

                if not hmac.compare_digest(explicit_hash, stored_hash):
                    return CommitResponse(
                        status="FAILED",
                        ticket_id=None,
                        message="SECURITY ALERT: Hash mismatch between explicit_args and stored draft.",
                    )

                ticket_id = f"tkt_{uuid.uuid4().hex[:12]}"
                idempotency_key: str = draft["idempotency_key"]

                try:
                    conn.execute(
                        """
                        INSERT INTO tickets (ticket_id, idempotency_key, status)
                        VALUES (?, ?, 'CREATED');
                        """,
                        (ticket_id, idempotency_key),
                    )
                except sqlite3.IntegrityError:
                    return CommitResponse(
                        status="FAILED",
                        ticket_id=None,
                        message=f"Duplicate ticket blocked by idempotency_key for draft '{draft_id}'.",
                    )

                conn.execute(
                    "UPDATE drafts SET status = 'EXECUTED' WHERE draft_id = ?;",
                    (draft_id,),
                )

            return CommitResponse(
                status="EXECUTED",
                ticket_id=ticket_id,
                message=f"Draft '{draft_id}' committed; ticket '{ticket_id}' created.",
            )
        finally:
            conn.close()
