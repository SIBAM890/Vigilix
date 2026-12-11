"""Phase 1 verification test for Vigilix Propose -> Commit gateway."""

from __future__ import annotations

import os
from pathlib import Path

from database import DEFAULT_DB_PATH, get_connection, init_db
from gateway import AuthorizationGateway


def main() -> None:
    # Clean slate for deterministic test run
    for suffix in ("", "-wal", "-shm"):
        db_file = Path(f"{DEFAULT_DB_PATH}{suffix}")
        if db_file.exists():
            os.remove(db_file)

    # 1. Initialize the DB
    init_db(DEFAULT_DB_PATH)
    conn = get_connection(DEFAULT_DB_PATH)
    journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    conn.close()
    assert journal_mode.lower() == "wal", f"Expected WAL mode, got {journal_mode}"
    print(f"[1] DB initialized ({DEFAULT_DB_PATH}, journal_mode={journal_mode})")

    gateway = AuthorizationGateway(DEFAULT_DB_PATH)

    # 2. Propose an action
    job_id = "job_cam04_001"
    tool_name = "create_incident_ticket"
    args_dict = {
        "asset_id": "cam-04",
        "start_pts": 124.5,
        "end_pts": 131.0,
        "severity": "HIGH",
        "summary": "Unauthorized perimeter entry detected",
    }
    draft = gateway.propose_action(job_id=job_id, tool_name=tool_name, args_dict=args_dict)
    assert draft.status == "PROPOSED"
    print(f"[2] Proposed draft: draft_id={draft.draft_id}, args_hash={draft.args_hash}")

    # 3. Attempt a commit with a fake hash (should fail with SECURITY ALERT)
    fake_hash = "0" * 64
    bad_commit = gateway.commit_action(
        draft_id=draft.draft_id,
        submitted_args_hash=fake_hash,
        explicit_args=args_dict,
    )
    assert bad_commit.status == "FAILED"
    assert "SECURITY ALERT" in bad_commit.message
    print(f"[3] Fake hash rejected: status={bad_commit.status}, message={bad_commit.message}")

    # 4. Attempt a commit with the correct hash (should succeed and generate a ticket ID)
    good_commit = gateway.commit_action(
        draft_id=draft.draft_id,
        submitted_args_hash=draft.args_hash,
        explicit_args=args_dict,
    )
    assert good_commit.status == "EXECUTED"
    assert good_commit.ticket_id is not None and good_commit.ticket_id.startswith("tkt_")
    print(f"[4] Valid commit succeeded: status={good_commit.status}, ticket_id={good_commit.ticket_id}")

    # 5. Attempt to commit the same draft again (should fail)
    repeat_commit = gateway.commit_action(
        draft_id=draft.draft_id,
        submitted_args_hash=draft.args_hash,
        explicit_args=args_dict,
    )
    assert repeat_commit.status == "FAILED"
    print(f"[5] Repeat commit rejected: status={repeat_commit.status}, message={repeat_commit.message}")

    print("ALL PHASE 1 TESTS PASSED!")


if __name__ == "__main__":
    main()

