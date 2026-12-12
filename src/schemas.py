"""Pydantic schemas for Vigilix MCP tools."""

from __future__ import annotations

from typing import Annotated, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

AssetId = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]
Timestamp = Annotated[float, Field(strict=True, ge=0.0, allow_inf_nan=False)]
Sha256 = Annotated[str, Field(strict=True, pattern=r"^[a-f0-9]{64}$")]
JobId = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{32}$")]
SopVersion = Annotated[int, Field(strict=True, ge=1)]
Severity = Literal["HIGH", "MEDIUM"]
TicketTitle = Annotated[str, Field(strict=True, min_length=1, max_length=200)]


class PolicyModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SeverityRule(PolicyModel):
    severity: Severity
    observed_condition: str = Field(min_length=1, max_length=240)
    requires: dict[Literal["intersecting_paths", "evasive_action", "occupied_zone_entry"], bool] = Field(
        min_length=1, max_length=3
    )


class WarehouseSOP(PolicyModel):
    sop_id: Literal["warehouse_safety"]
    version: SopVersion
    scope: str = Field(min_length=1, max_length=160)
    rules: list[SeverityRule] = Field(min_length=1, max_length=8)
    insufficient_evidence: Literal["INCONCLUSIVE"]


class ApprovedCase(PolicyModel):
    ticket_id: AssetId
    finding: Literal["FORKLIFT_NEAR_MISS", "OCCUPIED_ZONE_ENTRY", "ADJUDICATED_FALSE_POSITIVE"]


class CameraMemory(PolicyModel):
    asset_id: AssetId
    advisory_only: Literal[True] = True
    aliases: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(default_factory=list, max_length=4)
    verified_clock_offset_ms: int | None = None
    false_positive_patterns: list[Literal["AFTERNOON_GLARE", "REFLECTION", "MOVING_SHADOW"]] = Field(
        default_factory=list, max_length=3
    )
    approved_cases: list[ApprovedCase] = Field(default_factory=list, max_length=5)


class FrameInterpretation(PolicyModel):
    intersecting_paths: bool | None
    evasive_action: bool | None
    occupied_zone_entry: bool | None


class IncidentObservation(PolicyModel):
    job_id: JobId
    derivative_sha256: Sha256
    intersecting_paths: bool | None = None
    evasive_action: bool | None = None
    occupied_zone_entry: bool | None = None


class PolicyReview(PolicyModel):
    job_id: JobId
    asset_id: AssetId
    start_s: Timestamp
    end_s: Timestamp
    derivative_sha256: Sha256
    frames_checked: int = Field(gt=0)
    face_regions: int = Field(ge=0)
    has_audio: bool
    skipped_assets: list[AssetId] = Field(max_length=3)
    sop: WarehouseSOP
    memory: CameraMemory
    observation: IncidentObservation | None
    assessment: Literal["NEEDS_INCIDENT_OBSERVATION", "INCONCLUSIVE", "MATCHED_RULE"]
    severity: Severity | None
    advisory_frame_interpretation: FrameInterpretation | None = None


class CandidateWindow(BaseModel):
    """A candidate video segment retrieved for verification."""

    model_config = ConfigDict(extra="forbid", strict=True, validate_by_name=True, serialize_by_alias=True)

    asset_id: AssetId
    start_pts: Timestamp = Field(alias="start_s")
    end_pts: Timestamp = Field(alias="end_s")
    retrieval_score: float = Field(ge=0.0, le=1.0, alias="score")
    warnings: list[Literal["AUDIO_UNAVAILABLE", "LOW_CONFIDENCE", "SHORT_WINDOW"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_pts_order(self) -> "CandidateWindow":
        if self.end_pts < self.start_pts:
            raise ValueError("end_pts must be greater than or equal to start_pts")
        return self


class VideoMetadata(BaseModel):
    """Compact source metadata. The local source path stays in SQLite."""

    model_config = ConfigDict(extra="forbid", strict=True)

    asset_id: AssetId
    source_sha256: Sha256
    first_pts: Timestamp
    last_pts: Timestamp
    has_audio: bool


class StageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str
    candidates: list[CandidateWindow] = Field(max_length=3)


class VerifyResponse(BaseModel):
    """Result of decoding and QA verification for a video evidence window."""

    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str = Field(..., min_length=1, description="Unique identifier for the verification job.")
    decode_status: Literal["VALID", "CORRUPT", "OK", "FAILED", "PENDING"] = Field(
        ..., description="Decode outcome."
    )
    source_pts: Optional[float] = Field(default=None, ge=0.0, description="Verified source PTS in seconds.")
    qa_status: Literal["QA_PASSED", "QA_FAILED", "BLOCKED_REDACTION", "INCONCLUSIVE", "PASSED", "FAILED", "PENDING"] = Field(
        ..., description="Quality assurance outcome."
    )
    asset_id: AssetId | None = None
    end_pts: Timestamp | None = None
    frames_checked: int = Field(default=0, ge=0)
    face_regions: int = Field(default=0, ge=0)
    has_audio: bool | None = None
    contact_sheet: str | None = None
    keyframe: str | None = None
    skipped_assets: list[AssetId] = Field(default_factory=list, max_length=3)
    source_failures: dict[AssetId, Literal["MISSING", "HASH_MISMATCH", "DECODE_FAILED"]] = Field(
        default_factory=dict, max_length=3
    )
    warnings: list[str] = Field(default_factory=list)
    derivative_sha256: Optional[Sha256] = Field(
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

    model_config = ConfigDict(extra="forbid", strict=True)

    draft_id: str = Field(..., min_length=1, description="Unique identifier of the proposed draft.")
    args_hash: Sha256 = Field(description="SHA-256 hex digest of canonical args.")
    preview_text: str = Field(..., description="Human-readable summary of the proposed action.")
    status: Literal["PROPOSED", "EXECUTED", "REJECTED"] = Field(..., description="Current draft lifecycle status.")


class TicketEvidence(PolicyModel):
    asset_id: AssetId
    start_s: Timestamp
    end_s: Timestamp
    sop_id: Literal["warehouse_safety"]
    sop_version: SopVersion
    observation: IncidentObservation
    has_audio: bool
    skipped_assets: list[AssetId] = Field(max_length=3)


class TicketArguments(PolicyModel):
    title: TicketTitle
    severity: Severity
    evidence_hash: Sha256
    evidence: TicketEvidence


class TicketDraftResponse(DraftResponse):
    arguments: TicketArguments


class CommitResponse(BaseModel):
    """Response returned when a proposed action is committed and executed."""

    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["EXECUTED", "ALREADY_EXECUTED", "TIMEOUT", "FAILED"] = Field(..., description="Execution outcome.")
    ticket_id: Optional[str] = Field(default=None, description="Created ticket identifier, if executed.")
    message: str = Field(..., description="Human-readable commit status message.")

