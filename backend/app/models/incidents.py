from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Optional, List, Dict
from datetime import datetime
from enum import Enum
from app.models.traffic import IncidentTypeEnum, IncidentSeverityEnum, IncidentStatusEnum

# Use existing Enums from traffic.py to maintain consistency
IncidentType = IncidentTypeEnum
IncidentSeverity = IncidentSeverityEnum
IncidentStatus = IncidentStatusEnum

class IncidentBase(BaseModel):
    feed_id: Optional[str] = None
    type: IncidentType
    severity: IncidentSeverity
    description: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    snapshot_path: Optional[str] = None # Path to image file
    
class IncidentCreate(IncidentBase):
    pass

class IncidentUpdate(BaseModel):
    status: Optional[IncidentStatus] = None
    description: Optional[str] = None
    assigned_to: Optional[str] = None
    resolution_notes: Optional[str] = None

class Incident(IncidentBase):
    id: str
    status: IncidentStatus = IncidentStatus.REPORTED # Default to REPORTED matches traffic.py
    timestamp: float
    created_at: datetime
    updated_at: datetime
    assigned_to: Optional[str] = None
    resolution_notes: Optional[str] = None
    
    class Config:
        from_attributes = True


# --- Safety-hub read models (feature 1 evidence, feature 2 escalation) ---


class EscalationStateResponse(BaseModel):
    """Computed SLA state for one incident."""

    state: str = Field(..., description="OK | DUE | OVERDUE | ACKED")
    level: Optional[str] = Field(None, description="Escalation level name, or null once ACKED")


class IncidentEscalationsResponse(BaseModel):
    """Bulk escalation poll: states for existing rows plus requested ids the
    backend no longer has (so the UI can prune them without a 404 storm)."""

    states: Dict[str, EscalationStateResponse] = {}
    missing: List[str] = []


class EvidenceManifest(BaseModel):
    """Evidence bundle manifest (live or persisted). `extra="allow"`: sealed
    bundles carry `sealed`/`integrity`/`key_id`/`artefacts` added by the seal
    step and must be returned verbatim."""

    model_config = ConfigDict(extra="allow")

    incident_id: Optional[str] = None
    type: Optional[Any] = None
    severity: Optional[Any] = None
    feed_id: Optional[Any] = None
    timestamp: Optional[Any] = None
    snapshots: List[Any] = []
    clip: Optional[Any] = None
    clip_unavailable: bool = True
    bundled_at: Optional[float] = None
    sealed: Optional[bool] = None
    integrity: Optional[Dict[str, Any]] = None
    key_id: Optional[str] = None


class EvidenceArtefactResult(BaseModel):
    """One artefact checked during verification."""

    model_config = ConfigDict(extra="allow")

    name: Optional[str] = None
    ok: Optional[bool] = None
    present: Optional[bool] = None
    expected_sha256: Optional[str] = None
    actual_sha256: Optional[str] = None
    note: Optional[str] = None


class EvidenceVerifyReport(BaseModel):
    """Verification report for an evidence bundle or masked release."""

    model_config = ConfigDict(extra="allow")

    valid: bool
    sealed: bool
    reason: Optional[str] = None
    incident_id: Optional[str] = None
    key_id: Optional[str] = None
    document: Optional[str] = None
    privacy: Optional[Any] = None
    derived_from_bundle_digest: Optional[str] = None
    artefacts: List[EvidenceArtefactResult] = []
    signature_valid: Optional[bool] = None
    manifest_digest_valid: Optional[bool] = None
    artefacts_valid: Optional[bool] = None
    scheme: Optional[str] = None
    non_repudiation: Optional[bool] = None
    verified_at: Optional[float] = None


class EvidenceExportResponse(BaseModel):
    """Release copy report: what the masking pass actually did and how the
    released artefacts were sealed."""

    model_config = ConfigDict(extra="allow")

    incident_id: str
    release_dir: Optional[str] = None
    privacy_enabled: bool = False
    snapshots_total: int = 0
    snapshots_masked: int = 0
    fully_masked: bool = False
    results: List[Dict[str, Any]] = []
    release_sealed: bool = False
    release_integrity: Optional[Dict[str, Any]] = None
    release_key_id: Optional[str] = None
    derived_from_bundle_digest: Optional[str] = None
