"""Phase 2 end-to-end test for Vigilix FastMCP tools."""

from __future__ import annotations

import os
from pathlib import Path

from database import DEFAULT_DB_PATH
import server


def main() -> None:
    # Clean slate for deterministic test run
    for suffix in ("", "-wal", "-shm"):
        db_file = Path(f"{DEFAULT_DB_PATH}{suffix}")
        if db_file.exists():
            os.remove(db_file)

    # Re-initialize gateway DB tables after cleanup
    server.gateway = server.AuthorizationGateway(DEFAULT_DB_PATH)

    # 1. Search candidate moments
    candidates = server.search_moments("unauthorized entry near loading dock")
    assert len(candidates) == 3
    top_hit = candidates[0]
    print(f"[1] search_moments returned {len(candidates)} candidates. Top hit: {top_hit}")

    # 2. Verify and redact the top candidate window
    verify_res = server.verify_and_redact(
        asset_id=top_hit.asset_id,
        start_pts=top_hit.start_pts,
        end_pts=top_hit.end_pts,
    )
    assert verify_res.decode_status == "VALID"
    assert verify_res.qa_status == "QA_PASSED"
    assert verify_res.derivative_sha256 is not None
    print(f"[2] verify_and_redact passed: {verify_res}")

    # 3. Propose an incident ticket
    title = "Unauthorized perimeter entry on cam_01"
    severity = "HIGH"
    evidence_hash = verify_res.derivative_sha256
    draft = server.propose_ticket(title=title, severity=severity, evidence_hash=evidence_hash)
    assert draft.status == "PROPOSED"
    print(f"[3] propose_ticket created draft: draft_id={draft.draft_id}, args_hash={draft.args_hash}")

    # 4. Commit the ticket using exact draft_id, args_hash, and explicit args
    commit_res = server.commit_ticket(
        draft_id=draft.draft_id,
        args_hash=draft.args_hash,
        title=title,
        severity=severity,
        evidence_hash=evidence_hash,
    )
    assert commit_res.status == "EXECUTED"
    assert commit_res.ticket_id is not None
    print(f"[4] commit_ticket executed: {commit_res}")

    # 5. Also verify corrupt failure injection works as expected
    server.INJECT_CORRUPT_FAILURE = True
    corrupt_res = server.verify_and_redact(
        asset_id="cam_01",
        start_pts=top_hit.start_pts,
        end_pts=top_hit.end_pts,
    )
    assert corrupt_res.decode_status == "CORRUPT"
    assert corrupt_res.error_message == "ffprobe: invalid data found"
    server.INJECT_CORRUPT_FAILURE = False
    print(f"[5] corrupt injection verified: {corrupt_res}")

    print("ALL PHASE 2 TESTS PASSED!")


if __name__ == "__main__":
    main()

