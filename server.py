"""FastMCP server exposing Vigilix video incident tools and Propose -> Commit gateway."""

from __future__ import annotations

import hashlib
import logging

from mcp.server.fastmcp import FastMCP

from gateway import AuthorizationGateway
from schemas import CandidateWindow, CommitResponse, DraftResponse, VerifyResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("vigilix.server")

mcp = FastMCP("Vigilix", host="127.0.0.1", port=8000)
gateway = AuthorizationGateway()

INJECT_CORRUPT_FAILURE = False


@mcp.tool()
def search_moments(query: str) -> list[CandidateWindow]:
    """Search indexed video streams for candidate incident windows matching a query."""
    logger.info("search_moments called with query=%r", query)
    return [
        CandidateWindow(
            asset_id="cam_01",
            start_pts=10.0,
            end_pts=25.0,
            retrieval_score=0.95,
        ),
        CandidateWindow(
            asset_id="cam_02",
            start_pts=42.5,
            end_pts=58.0,
            retrieval_score=0.87,
        ),
        CandidateWindow(
            asset_id="cam_04",
            start_pts=120.0,
            end_pts=135.5,
            retrieval_score=0.79,
        ),
    ]


@mcp.tool()
def verify_and_redact(asset_id: str, start_pts: float, end_pts: float) -> VerifyResponse:
    """Decode, verify, and redact a candidate video window in the sandbox."""
    logger.info(
        "verify_and_redact called: asset_id=%s, start_pts=%.2f, end_pts=%.2f",
        asset_id,
        start_pts,
        end_pts,
    )
    job_id = f"job_{asset_id}_{int(start_pts)}_{int(end_pts)}"

    if INJECT_CORRUPT_FAILURE and asset_id == "cam_01":
        return VerifyResponse(
            job_id=job_id,
            decode_status="CORRUPT",
            source_pts=None,
            qa_status="QA_FAILED",
            derivative_sha256=None,
            sandbox_path=None,
            error_message="ffprobe: invalid data found",
        )

    dummy_sha256 = hashlib.sha256(f"{asset_id}:{start_pts}:{end_pts}".encode("utf-8")).hexdigest()
    return VerifyResponse(
        job_id=job_id,
        decode_status="VALID",
        source_pts=start_pts,
        qa_status="QA_PASSED",
        derivative_sha256=dummy_sha256,
        sandbox_path=f"/sandbox/redacted/{job_id}.mp4",
        error_message=None,
    )


@mcp.tool()
def propose_ticket(title: str, severity: str, evidence_hash: str) -> DraftResponse:
    """Propose an incident ticket for human approval via the AuthorizationGateway."""
    job_id = "job_test_123"
    args_dict = {
        "title": title,
        "severity": severity,
        "evidence_hash": evidence_hash,
    }
    return gateway.propose_action(
        job_id=job_id,
        tool_name="commit_ticket",
        args_dict=args_dict,
    )


@mcp.tool(annotations={"destructiveHint": True})
def commit_ticket(
    draft_id: str,
    args_hash: str,
    title: str,
    severity: str,
    evidence_hash: str,
) -> CommitResponse:
    """Commit an approved incident ticket draft. Requires human approval."""
    args_dict = {
        "title": title,
        "severity": severity,
        "evidence_hash": evidence_hash,
    }
    return gateway.commit_action(draft_id, args_hash, args_dict)


def run_server() -> None:
    """Start the Vigilix FastMCP server over SSE."""
    print("Starting Vigilix FastMCP Server on port 8000...")
    mcp.run(transport="sse")


if __name__ == "__main__":
    run_server()

