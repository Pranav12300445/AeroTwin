"""Pydantic models for telemetry, faults, events, and maintenance."""

from pydantic import BaseModel, Field, StrictStr, field_validator
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Optional


# ──────────────────────────────────────────────
# Enums
# ──────────────────────────────────────────────

class EngineStatus(str, Enum):
    NORMAL = "normal"
    WARNING = "warning"
    CRITICAL = "critical"


class UserRole(str, Enum):
    OPERATOR = "operator"
    MAINTENANCE_ENGINEER = "maintenance_engineer"
    ADMIN = "admin"


class MaintenanceStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


# ──────────────────────────────────────────────
# Telemetry
# ──────────────────────────────────────────────

class TelemetryReading(BaseModel):
    """Single telemetry snapshot from all 6 sensor channels."""

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    engine_id: str = "engine-001"

    # Channel 1: Exhaust Gas Temperature (°C)
    egt: float = Field(..., description="Exhaust Gas Temperature in °C", ge=0, le=1200)

    # Channel 2: RPM — Spool speeds
    rpm_n1: float = Field(..., description="Low-pressure spool RPM", ge=0, le=120000)
    rpm_n2: float = Field(..., description="High-pressure spool RPM", ge=0, le=120000)

    # Channel 3: Vibration (g)
    vibration: float = Field(..., description="Vibration in g-force", ge=0, le=50)

    # Channel 4: Fuel flow (L/min)
    fuel_flow: float = Field(..., description="Fuel flow rate in L/min", ge=0, le=10)

    # Channel 5: Oil
    oil_pressure: float = Field(..., description="Oil pressure in PSI", ge=0, le=150)
    oil_temp: float = Field(..., description="Oil temperature in °C", ge=0, le=200)

    # Channel 6: Ambient
    oat: float = Field(default=25.0, description="Outside Air Temperature in °C")
    altitude: float = Field(default=0.0, description="Altitude in meters")


# ──────────────────────────────────────────────
# Agent Events & Maintenance Validation
# ──────────────────────────────────────────────

class AnomalyEventPayload(BaseModel):
    """Validated payload published on `anomaly.detected`."""

    message: StrictStr
    anomaly_score: float = Field(..., ge=0.0, le=1.0)
    fault_type: StrictStr
    rul_hours: Optional[float] = Field(default=None, ge=0.0)
    top_feature: StrictStr
    feature_scores: dict[str, float]
    engine_id: StrictStr = "engine-001"


class TwinResidualEventPayload(BaseModel):
    """Validated payload published on `twin.residual`."""

    message: StrictStr
    expected_egt: float
    actual_egt: float
    residual: float
    residual_pct: float
    health_factor: float = Field(..., ge=0.0, le=1.0)
    drift_detected: bool
    engine_id: StrictStr = "engine-001"


class FaultPredictedEventPayload(BaseModel):
    """Validated payload published on `fault.predicted`."""

    message: StrictStr
    fault_type: StrictStr
    confidence: float = Field(..., ge=0.0, le=1.0)
    rul_hours: Optional[float] = Field(default=None, ge=0.0)
    severity: EngineStatus
    twin_confirmed: bool = False
    engine_id: StrictStr = "engine-001"


class LLMRecommendationSchema(BaseModel):
    """Strict schema for JSON returned by Groq LLM."""

    summary: StrictStr = Field(..., min_length=1)
    urgency: Literal["routine", "urgent", "emergency"] = "urgent"
    steps: list[StrictStr] = Field(default_factory=list)
    estimated_downtime: StrictStr = "TBD"
    safety_note: StrictStr = ""

    @field_validator("urgency", mode="before")
    @classmethod
    def normalize_urgency(cls, v):
        if isinstance(v, str):
            return v.strip().lower()
        return v


class MaintenanceRecommendationPayload(BaseModel):
    """Validated payload published on `maintenance.recommended` and pushed over WS."""

    id: Optional[int] = None
    engine_id: StrictStr = "engine-001"
    fault_type: StrictStr
    confidence: float = Field(..., ge=0.0, le=1.0)
    rul_hours: Optional[float] = Field(default=None, ge=0.0)
    priority: Literal["routine", "urgent", "emergency"]
    procedure_summary: StrictStr
    steps: list[StrictStr] = Field(default_factory=list)
    estimated_downtime: StrictStr = "TBD"
    safety_note: StrictStr = ""
    source_documents: list[StrictStr] = Field(default_factory=list)
    llm_enhanced: bool
    status: MaintenanceStatus = MaintenanceStatus.PENDING
    reviewed_by: Optional[StrictStr] = None
    reviewed_at: Optional[datetime] = None
    review_notes: Optional[StrictStr] = None
    message: StrictStr


class MaintenanceDecisionRequest(BaseModel):
    """Engineer/Admin approval or rejection of a maintenance recommendation."""

    decision: Literal["approved", "rejected"]
    notes: str = Field(default="", max_length=500)


# ──────────────────────────────────────────────
# Auth
# ──────────────────────────────────────────────

class UserResponse(BaseModel):
    username: str
    role: UserRole


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: UserRole
