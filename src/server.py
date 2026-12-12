"""FastMCP server exposing Vigilix video incident tools and Propose -> Commit gateway."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import Tool, ToolAnnotations
from pydantic import Field

from src.database import DEFAULT_DB_PATH, init_db
from src.gateway import AuthorizationGateway
from src.policy_review import incident_report, read_memory, read_sop, review_job
from src.schemas import (
    AssetId,
    CameraMemory,
    CandidateWindow,
    CommitResponse,
    JobId,
    PolicyReview,
    Severity,
    Sha256,
    SopVersion,
    StageResponse,
    TicketDraftResponse,
    TicketEvidence,
    TicketTitle,
    VerifyResponse,
    VideoMetadata,
    WarehouseSOP,
)
from src.video_index import get_metadata, search_index
from sandbox.jobs import stage, verify_job

Query = Annotated[str, Field(strict=True, min_length=1, max_length=500)]
Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=64)]


class SightClipMCP(FastMCP):
    """Reject undeclared arguments before FastMCP processes the tool call."""

    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema = {**tool.inputSchema, "additionalProperties": False}
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        tool = next((item for item in await self.list_tools() if item.name == name), None)
        if tool and arguments.keys() - tool.inputSchema["properties"].keys():
            raise ToolError("The tool call contains undeclared arguments.")
        return await super().call_tool(name, arguments)


mcp = SightClipMCP("Vigilix", host="127.0.0.1", port=8000, streamable_http_path="/mcp")
db_path = DEFAULT_DB_PATH


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def search_moments(query: Query) -> list[CandidateWindow]:
    """Find up to three indexed candidate windows from distinct video assets."""
    return search_index(query, db_path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def get_video_metadata(asset_id: AssetId) -> VideoMetadata | None:
    """Return the source hash, frame PTS bounds, and audio presence for an indexed asset."""
    return get_metadata(asset_id, db_path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
async def stage_clip_to_sandbox(query: Query) -> StageResponse:
    """Stage hash-checked candidates for one investigation, ranked by the Scout."""
    return await asyncio.to_thread(stage, query, db_path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
async def verify_and_redact(job_id: JobId) -> VerifyResponse:
    """Verify the staged windows and try the next camera on source failure."""
    return await asyncio.to_thread(verify_job, job_id, db_path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def get_sop(version: SopVersion = 1) -> WarehouseSOP:
    """Read an exact version of the synthetic warehouse safety procedure."""
    return read_sop(version, db_path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def get_memory(asset_id: AssetId) -> CameraMemory:
    """Read operator-curated advisory context for an asset."""
    return read_memory(asset_id, db_path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
async def review_evidence(job_id: JobId, sop_version: SopVersion = 1) -> PolicyReview:
    """Recheck a verified derivative and return compact evidence, SOP and advisory memory."""
    return await asyncio.to_thread(review_job, job_id, sop_version, db_path, interpret=True)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
async def propose_ticket(
    title: TicketTitle,
    severity: Severity | None = None,
    evidence_hash: Sha256 | None = None,
    job_id: JobId | None = None,
    sop_version: SopVersion = 1,
) -> TicketDraftResponse:
    """Draft a ticket from a matched policy review and return the exact arguments for human approval."""
    return await asyncio.to_thread(
        lambda: AuthorizationGateway(db_path).propose_ticket(
            title, severity=severity, evidence_hash=evidence_hash, job_id=job_id, sop_version=sop_version
        )
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
async def commit_ticket(
    draft_id: Identifier,
    args_hash: Sha256,
    title: TicketTitle,
    severity: Severity,
    evidence_hash: Sha256,
    evidence: TicketEvidence | None = None,
) -> CommitResponse:
    """Commit a human-approved incident ticket backed by sandbox QA evidence."""
    arguments = {"title": title, "severity": severity, "evidence_hash": evidence_hash}
    if evidence is not None:
        arguments["evidence"] = evidence.model_dump(exclude_unset=True)
    return await asyncio.to_thread(
        lambda: AuthorizationGateway(db_path).commit_action(
            draft_id, args_hash, arguments, expected_tool="commit_ticket"
        )
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
async def get_incident_report(job_id: JobId, sop_version: SopVersion = 1, draft_id: Identifier | None = None) -> str:
    """Render a concise evidence, decision and ticket brief from the stored investigation."""
    return await asyncio.to_thread(incident_report, job_id, sop_version, db_path, draft_id)


def run_server(transport: Literal["sse", "streamable-http"] = "sse") -> None:
    """Start the Vigilix FastMCP server on the selected HTTP transport."""
    init_db(db_path)
    mcp.run(transport=transport)


if __name__ == "__main__":
    run_server()
