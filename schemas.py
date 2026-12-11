"""Pydantic schemas for Vigilix Phase 1."""

from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator


class CandidateWindow(BaseModel):
    """A candidate video segment retrieved for verification."""

    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(..., min_length=1, description="Identifier of the source video asset.")
    start_pts: float = Field(..., ge=0.0, description="Segment start presentation timestamp (seconds).")
    end_pts: float = Field(..., ge=0.0, description="Segment end presentation timestamp (seconds).")
    retrieval_score: float = Field(..., ge=0.0, le=1.0, description="Similarity/relevance score in [0.0, 1.0].")

    @model_validator(mode="after")
    def validate_pts_order(self) -> "CandidateWindow":
        if self.end_pts < self.start_pts:
            raise ValueError("end_pts must be greater than or equal to start_pts")
        return self


class VerifyResponse(BaseModel):
    """Result of decoding and QA verification for a video evidence window."""

    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(..., min_length=1, description="Unique identifier for the verification job.")
    decode_status: Literal["VALID", "CORRUPT", "OK", "FAILED", "PENDING"] = Field(
        ..., description="Decode outcome."
    )
    source_pts: Optional[float] = Field(default=None, ge=0.0, description="Verified source PTS in seconds.")
    qa_status: Literal["QA_PASSED", "QA_FAILED", "PASSED", "FAILED", "PENDING"] = Field(
        ..., description="Quality assurance outcome."
    )
    derivative_sha256: Optional[str] = Field(
        default=None,
        description="SHA-256 digest of the extracted derivative clip, if produced.",
    )
    sandbox_path: Optional[str] = Field(
        default=None,
        description="Path to the verified derivative artifact inside the sandbox.",
    )
    error_message: Optional[str] = Field(
        default=None,
        description="Error details when decode_status or qa_status is FAILED.",
    )


class DraftResponse(BaseModel):
    """Response returned when an irreversible action is proposed for approval."""

    model_config = ConfigDict(extra="forbid")

    draft_id: str = Field(..., min_length=1, description="Unique identifier of the proposed draft.")
    args_hash: str = Field(..., min_length=64, max_length=64, description="SHA-256 hex digest of canonical args.")
    preview_text: str = Field(..., description="Human-readable summary of the proposed action.")
    status: Literal["PROPOSED", "EXECUTED", "REJECTED"] = Field(..., description="Current draft lifecycle status.")


class CommitResponse(BaseModel):
    """Response returned when a proposed action is committed and executed."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["EXECUTED", "FAILED"] = Field(..., description="Execution outcome.")
    ticket_id: Optional[str] = Field(default=None, description="Created ticket identifier, if executed.")
    message: str = Field(..., description="Human-readable commit status message.")

