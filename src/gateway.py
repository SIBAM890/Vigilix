"""Propose -> Commit authorization gateway for irreversible Vigilix actions."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.database import DEFAULT_DB_PATH, get_connection, init_db, transaction
from src.policy_review import review_job, validate_verification_record
from src.schemas import CommitResponse, DraftResponse, TicketArguments, TicketDraftResponse, TicketEvidence, VerifyResponse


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

    def _save_draft(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        tool_name: str,
        args_dict: dict[str, Any],
        derivative_sha256: str,
    ) -> DraftResponse:
        canonical_json = self.canonicalize_args(args_dict)
        args_hash = self.hash_canonical_json(canonical_json)
        key = self._build_idempotency_key(job_id, tool_name, args_hash)
        conn.execute("""
            INSERT INTO drafts (draft_id, job_id, tool_name, canonical_args_json, args_hash, status,
                                idempotency_key, evidence_ids, derivative_sha256)
            VALUES (?, ?, ?, ?, ?, 'PROPOSED', ?, ?, ?)
            ON CONFLICT(idempotency_key) DO NOTHING
        """, (f"draft_{uuid.uuid4().hex[:12]}", job_id, tool_name, canonical_json, args_hash, key,
              json.dumps([job_id]), derivative_sha256))
        row = conn.execute("SELECT draft_id, status FROM drafts WHERE idempotency_key=?", (key,)).fetchone()
        return DraftResponse(draft_id=row["draft_id"], args_hash=args_hash, status=row["status"],
                             preview_text=f"[{row['status']}] job={job_id} tool={tool_name} args={canonical_json}")

    def propose_action(self, job_id: str, tool_name: str, args_dict: dict[str, Any]) -> DraftResponse:
        """Persist a proposal, applying the review gate to every ticket proposal."""
        if tool_name != "commit_ticket":
            raise ValueError("Unsupported action. Use a policy-reviewed ticket proposal.")
        return self.propose_ticket(job_id=job_id, **args_dict)

    def record_decision(self, draft_id: str, args_hash: str, decision: str) -> None:
        """Record a decision from the trusted local operator interface."""
        if decision not in ("APPROVED", "DENIED"):
            raise ValueError("Invalid approval decision.")
        with closing(get_connection(self.db_path)) as conn, transaction(conn):
            draft = conn.execute(
                "SELECT args_hash, tool_name, status, derivative_sha256 FROM drafts WHERE draft_id=?",
                (draft_id,),
            ).fetchone()
            if (draft is None or draft["status"] != "PROPOSED" or draft["tool_name"] != "commit_ticket"
                    or not draft["derivative_sha256"] or not hmac.compare_digest(draft["args_hash"], args_hash)):
                raise ValueError("Decision must match a pending policy-reviewed draft and its hash.")
            conn.execute(
                "INSERT INTO draft_approvals VALUES (?, ?, ?, ?) ON CONFLICT(draft_id) DO NOTHING",
                (draft_id, args_hash, decision, datetime.now(timezone.utc).isoformat()),
            )
            current = conn.execute(
                "SELECT decision FROM draft_approvals WHERE draft_id=?", (draft_id,),
            ).fetchone()
            if current["decision"] != decision:
                raise ValueError("A decision was already recorded for this draft.")
            if decision == "DENIED":
                conn.execute("UPDATE drafts SET status='REJECTED' WHERE draft_id=?", (draft_id,))

    def _reviewed_arguments(self, job_id: str, title: str, sop_version: int) -> TicketArguments:
        review = review_job(job_id, sop_version, self.db_path)
        if review.assessment != "MATCHED_RULE" or review.observation is None or review.severity is None:
            raise ValueError("Ticket drafting requires a matched SOP rule and a recorded observation.")
        evidence = TicketEvidence(asset_id=review.asset_id, start_s=review.start_s, end_s=review.end_s,
                                  sop_id=review.sop.sop_id, sop_version=review.sop.version,
                                  observation=review.observation, has_audio=review.has_audio,
                                  skipped_assets=review.skipped_assets)
        return TicketArguments(title=title, severity=review.severity, evidence_hash=review.derivative_sha256,
                               evidence=evidence)

    def propose_ticket(self, title: str, severity: str | None = None, evidence_hash: str | None = None,
                       job_id: str | None = None, sop_version: int = 1) -> TicketDraftResponse:
        with closing(get_connection(self.db_path)) as conn, transaction(conn):
            if job_id is None:
                if evidence_hash is None:
                    raise ValueError("Provide the reviewed job_id or its evidence_hash.")
                matches = []
                rows = conn.execute("""
                    SELECT job_id, result FROM verification_jobs JOIN jobs USING (job_id)
                    WHERE jobs.state='QA_PASSED'
                """)
                for row in rows:
                    try:
                        result = VerifyResponse.model_validate_json(row["result"])
                        validate_verification_record(result, row["job_id"])
                    except ValueError as exc:
                        raise ValueError("Malformed QA verification record. Supply a reviewed job_id.") from exc
                    if result.derivative_sha256 == evidence_hash:
                        matches.append(row)
                if len(matches) != 1:
                    raise ValueError("Evidence hash must identify one verified job. Supply the reviewed job_id.")
                job_id = matches[0]["job_id"]

            args = self._reviewed_arguments(job_id, title, sop_version)
            if evidence_hash is not None and args.evidence_hash != evidence_hash:
                raise ValueError("Evidence hash differs from the verified derivative.")
            if severity is not None and severity != args.severity:
                raise ValueError("Severity differs from the matched SOP rule.")
            draft = self._save_draft(conn, job_id, "commit_ticket", args.model_dump(), args.evidence_hash)
            return TicketDraftResponse(**draft.model_dump(), arguments=args)

    def commit_action(
        self,
        draft_id: str,
        submitted_args_hash: str,
        explicit_args: dict[str, Any],
        *,
        expected_tool: str | None = None,
    ) -> CommitResponse:
        """Verify draft state and argument hashes, then atomically create ticket and mark EXECUTED."""
        explicit_canonical = self.canonicalize_args(explicit_args)
        explicit_hash = self.hash_canonical_json(explicit_canonical)

        conn = get_connection(self.db_path)
        try:
            with transaction(conn):
                draft = conn.execute(
                    """
                    SELECT job_id, tool_name, args_hash, status, idempotency_key, derivative_sha256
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

                if draft["tool_name"] != "commit_ticket" or (expected_tool and expected_tool != "commit_ticket"):
                    return CommitResponse(status="FAILED", message="Draft belongs to an unsupported tool.")
                if not draft["derivative_sha256"]:
                    return CommitResponse(status="FAILED", message="Legacy ticket draft requires a new policy-reviewed proposal.")
                approval = conn.execute(
                    "SELECT decision FROM draft_approvals WHERE draft_id=? AND args_hash=?",
                    (draft_id, stored_hash),
                ).fetchone()
                if approval is None or approval["decision"] != "APPROVED":
                    return CommitResponse(status="FAILED", message="A recorded human approval is required.")

                existing = conn.execute("SELECT ticket_id, status FROM tickets WHERE idempotency_key=?",
                                        (draft["idempotency_key"],)).fetchone()
                if existing:
                    if existing["status"] == "RESPONSE_TIMED_OUT":
                        conn.execute(
                            "UPDATE tickets SET status='RESPONSE_RECOVERED_ON_RETRY' WHERE ticket_id=?",
                            (existing["ticket_id"],),
                        )
                    return CommitResponse(status="ALREADY_EXECUTED", ticket_id=existing["ticket_id"],
                                          message="The approved draft already created this ticket.")
                if draft["status"] != "PROPOSED":
                    return CommitResponse(status="FAILED", message="Draft is no longer pending.")
                try:
                    approved = TicketArguments.model_validate(explicit_args)
                    current = self._reviewed_arguments(draft["job_id"], approved.title, approved.evidence.sop_version)
                except (ValueError, OSError):
                    return CommitResponse(status="FAILED", message="Draft evidence or policy review is no longer valid.")
                if current != approved or draft["derivative_sha256"] != current.evidence_hash:
                    return CommitResponse(status="FAILED", message="Policy review changed. Propose a new ticket draft.")

                simulated_timeout = os.getenv("VIGILIX_MOCK_TICKET_TIMEOUT") == "1"
                ticket_id = self._create_mock_ticket(conn, draft["idempotency_key"], simulated_timeout)

                conn.execute(
                    "UPDATE drafts SET status = 'EXECUTED' WHERE draft_id = ?;",
                    (draft_id,),
                )

            if simulated_timeout:
                return CommitResponse(status="TIMEOUT", message="Mock adapter response timed out. Retry the approved draft.")
            return CommitResponse(
                status="EXECUTED",
                ticket_id=ticket_id,
                message=f"Draft '{draft_id}' committed; ticket '{ticket_id}' created.",
            )
        finally:
            conn.close()


    @staticmethod
    def _create_mock_ticket(conn: sqlite3.Connection, key: str, simulated_timeout: bool) -> str:
        ticket_id = f"tkt_{uuid.uuid4().hex[:12]}"
        status = "RESPONSE_TIMED_OUT" if simulated_timeout else "CREATED"
        conn.execute("INSERT INTO tickets VALUES (?, ?, ?)", (ticket_id, key, status))
        return ticket_id


def main() -> None:
    parser = argparse.ArgumentParser(description="Record a local human decision for an incident ticket.")
    parser.add_argument("draft_id")
    parser.add_argument("args_hash")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    args = parser.parse_args()
    gateway = AuthorizationGateway(args.db)
    with closing(get_connection(args.db)) as conn:
        draft = conn.execute("SELECT args_hash, canonical_args_json FROM drafts WHERE draft_id=?",
                             (args.draft_id,)).fetchone()
    if draft is None or not hmac.compare_digest(draft["args_hash"], args.args_hash):
        parser.error("Draft ID or argument hash does not match.")
    print(json.dumps(json.loads(draft["canonical_args_json"]), indent=2, ensure_ascii=True))
    decision = input("Type APPROVED or DENIED to record your decision: ").strip()
    gateway.record_decision(args.draft_id, args.args_hash, decision)
    print(f"Recorded {decision} for {args.draft_id}.")


if __name__ == "__main__":
    main()
