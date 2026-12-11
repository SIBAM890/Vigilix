"""FastMCP server exposing Vigilix video incident tools and Propose -> Commit gateway."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import Tool, ToolAnnotations
from pydantic import Field

from database import DEFAULT_DB_PATH, init_db
from schemas import (
    AssetId,
    CandidateWindow,
    CommitResponse,
    DraftResponse,
    Sha256,
    Timestamp,
    VerifyResponse,
    VideoMetadata,
)
from video_index import get_metadata, search_index

Query = Annotated[str, Field(strict=True, min_length=1, max_length=500)]
Title = Annotated[str, Field(strict=True, min_length=1, max_length=200)]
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
def verify_and_redact(asset_id: AssetId, start_pts: Timestamp, end_pts: Timestamp) -> VerifyResponse:
    """Verify and redact a candidate window once the sandbox is configured."""
    raise ValueError("Sandbox verification is unavailable in the Scout stage.")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
def propose_ticket(title: Title, severity: Identifier, evidence_hash: Sha256) -> DraftResponse:
    """Draft a ticket when sandbox QA evidence is available."""
    raise ValueError("Ticket drafting requires QA-verified sandbox evidence.")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True))
def commit_ticket(
    draft_id: Identifier,
    args_hash: Sha256,
    title: Title,
    severity: Identifier,
    evidence_hash: Sha256,
) -> CommitResponse:
    """Commit a human-approved incident ticket backed by sandbox QA evidence."""
    return CommitResponse(status="FAILED", message="Ticket execution requires QA-verified sandbox evidence.")


def run_server(transport: Literal["sse", "streamable-http"] = "sse") -> None:
    """Start the Vigilix FastMCP server on the selected HTTP transport."""
    init_db(db_path)
    mcp.run(transport=transport)


if __name__ == "__main__":
    run_server()

