"""Verify old drafts cannot bypass the policy and approval gateway."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from src.database import get_connection
from src.gateway import AuthorizationGateway


def test_legacy_gateway_is_blocked():
    with TemporaryDirectory(prefix="vigilix-phase1-") as scratch:
        db = Path(scratch) / "vigilix.db"
        gateway = AuthorizationGateway(db)
        args = {"title": "Legacy ticket"}
        canonical = gateway.canonicalize_args(args)
        digest = gateway.hash_canonical_json(canonical)
        with closing(get_connection(db)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            conn.execute("""
                INSERT INTO drafts (
                    draft_id, job_id, tool_name, canonical_args_json, args_hash, status, idempotency_key
                ) VALUES ('legacy', 'old-job', 'create_incident_ticket', ?, ?, 'PROPOSED', 'old-key')
            """, (canonical, digest))
        assert gateway.commit_action("legacy", digest, args).status == "FAILED"
        with closing(get_connection(db)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0


if __name__ == "__main__":
    test_legacy_gateway_is_blocked()
