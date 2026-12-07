"""
API Routes — Telemetry, Auth, Maintenance Decisions, Simulator Control, and Dashboard endpoints.
"""

from datetime import datetime, timezone
import json

from fastapi import APIRouter, Depends, HTTPException, status, WebSocket, WebSocketDisconnect
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select, desc, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.database import get_db, User, TelemetryRecord, AssetHistory, MaintenanceRecommendationRecord
from ..auth.auth import (
    verify_password, create_access_token, decode_access_token,
    get_current_user, require_role,
)
from ..models.schemas import (
    UserResponse, TokenResponse, UserRole, MaintenanceDecisionRequest,
)
from ..event_bus import get_event_bus


# ──────────────────────────────────────────────
# Auth Router
# ──────────────────────────────────────────────

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])


@auth_router.post("/login", response_model=TokenResponse)
async def login(form: OAuth2PasswordRequestForm = Depends(), db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.username == form.username))
    user = result.scalar_one_or_none()
    if not user or not verify_password(form.password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")
    token = create_access_token(user.username, user.role)
    return TokenResponse(access_token=token, role=UserRole(user.role))


@auth_router.get("/me", response_model=UserResponse)
async def get_me(user: User = Depends(get_current_user)):
    return UserResponse(username=user.username, role=UserRole(user.role))


# ──────────────────────────────────────────────
# Telemetry Router
# ──────────────────────────────────────────────

telemetry_router = APIRouter(prefix="/api/telemetry", tags=["telemetry"])


@telemetry_router.get("/history")
async def get_telemetry_history(
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Get recent telemetry records."""
    result = await db.execute(
        select(TelemetryRecord).order_by(desc(TelemetryRecord.timestamp)).limit(limit)
    )
    records = result.scalars().all()
    return [
        {
            "timestamp": r.timestamp.isoformat(),
            "engine_id": r.engine_id,
            "egt": r.egt,
            "rpm_n1": r.rpm_n1,
            "rpm_n2": r.rpm_n2,
            "vibration": r.vibration,
            "fuel_flow": r.fuel_flow,
            "oil_pressure": r.oil_pressure,
            "oil_temp": r.oil_temp,
            "anomaly_score": r.anomaly_score,
            "is_anomaly": r.is_anomaly,
        }
        for r in reversed(records)
    ]


@telemetry_router.get("/asset-history")
async def get_asset_history(
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Get asset maintenance history."""
    result = await db.execute(
        select(AssetHistory).order_by(desc(AssetHistory.timestamp)).limit(limit)
    )
    records = result.scalars().all()
    return [
        {
            "timestamp": r.timestamp.isoformat(),
            "engine_id": r.engine_id,
            "event_type": r.event_type,
            "fault_type": r.fault_type,
            "description": r.description,
            "resolved": r.resolved,
        }
        for r in reversed(records)
    ]


# ──────────────────────────────────────────────
# Maintenance Router (Human-in-the-loop approval)
# ──────────────────────────────────────────────

maintenance_router = APIRouter(prefix="/api/maintenance", tags=["maintenance"])


def _serialize_recommendation(r: MaintenanceRecommendationRecord) -> dict:
    return {
        "id": r.id,
        "created_at": r.created_at.isoformat(),
        "engine_id": r.engine_id,
        "fault_type": r.fault_type,
        "confidence": r.confidence,
        "rul_hours": r.rul_hours,
        "priority": r.priority,
        "procedure_summary": r.procedure_summary,
        "steps": json.loads(r.steps_json or "[]"),
        "estimated_downtime": r.estimated_downtime,
        "safety_note": r.safety_note,
        "source_documents": json.loads(r.source_documents_json or "[]"),
        "llm_enhanced": r.llm_enhanced,
        "status": r.status,
        "reviewed_by": r.reviewed_by,
        "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
        "review_notes": r.review_notes,
    }


@maintenance_router.get("/recommendations")
async def list_recommendations(
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(UserRole.ADMIN, UserRole.MAINTENANCE_ENGINEER)),
):
    """List recent maintenance recommendations (engineer/admin only)."""
    result = await db.execute(
        select(MaintenanceRecommendationRecord)
        .order_by(desc(MaintenanceRecommendationRecord.created_at))
        .limit(limit)
    )
    return [_serialize_recommendation(r) for r in result.scalars().all()]


@maintenance_router.post("/recommendations/{rec_id}/decision")
async def decide_recommendation(
    rec_id: int,
    body: MaintenanceDecisionRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_role(UserRole.ADMIN, UserRole.MAINTENANCE_ENGINEER)),
):
    """Approve or reject a maintenance recommendation (engineer/admin only)."""
    result = await db.execute(
        select(MaintenanceRecommendationRecord).where(MaintenanceRecommendationRecord.id == rec_id)
    )
    rec = result.scalar_one_or_none()
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recommendation not found")

    now = datetime.now(timezone.utc)
    rec.status = body.decision
    rec.reviewed_by = user.username
    rec.reviewed_at = now
    rec.review_notes = body.notes

    # Mark active fault history resolved when maintenance is approved
    if body.decision == "approved":
        await db.execute(
            update(AssetHistory)
            .where(
                AssetHistory.engine_id == rec.engine_id,
                AssetHistory.fault_type == rec.fault_type,
                AssetHistory.resolved == False,  # noqa: E712
            )
            .values(resolved=True)
        )

    session_desc = f"Maintenance {body.decision} by {user.username}"
    if body.notes:
        session_desc += f": {body.notes}"
    db.add(AssetHistory(
        engine_id=rec.engine_id,
        event_type=f"maintenance_{body.decision}",
        fault_type=rec.fault_type,
        description=session_desc,
        resolved=(body.decision == "approved"),
    ))
    await db.commit()
    await db.refresh(rec)

    payload = _serialize_recommendation(rec)
    payload["message"] = f"[Maintenance {body.decision.upper()}] {rec.fault_type.replace('_', ' ').title()} by {user.username}"
    bus = get_event_bus()
    if bus._redis is not None:
        await bus.publish("maintenance.decision", payload, agent_name=user.username)
    return payload


# ──────────────────────────────────────────────
# Simulator Control Router
# ──────────────────────────────────────────────

simulator_router = APIRouter(prefix="/api/simulator", tags=["simulator"])


@simulator_router.post("/fault/{scenario}")
async def inject_fault(
    scenario: str,
    user: User = Depends(require_role(UserRole.ADMIN, UserRole.MAINTENANCE_ENGINEER)),
):
    """Inject a fault scenario into the simulator."""
    from ..simulator.engine import FaultScenario

    valid = [f.value for f in FaultScenario]
    if scenario not in valid:
        raise HTTPException(status_code=400, detail=f"Invalid scenario. Valid: {valid}")

    bus = get_event_bus()
    await bus.publish("simulator.command", {"action": "inject_fault", "scenario": scenario}, agent_name="api")
    return {"status": "ok", "scenario": scenario}


@simulator_router.post("/reset")
async def reset_simulator(
    user: User = Depends(require_role(UserRole.ADMIN, UserRole.MAINTENANCE_ENGINEER)),
):
    """Reset simulator to normal operation."""
    bus = get_event_bus()
    await bus.publish("simulator.command", {"action": "reset"}, agent_name="api")
    return {"status": "ok", "action": "reset"}


# ──────────────────────────────────────────────
# WebSocket — Real-time Telemetry Stream (with server-side RBAC filtering)
# ──────────────────────────────────────────────

ws_router = APIRouter()

_ws_connections: set[WebSocket] = set()
_ws_roles: dict[WebSocket, str] = {}


# Roles allowed to send commands over the socket (same as the REST fault endpoints)
_WS_COMMAND_ROLES = {UserRole.ADMIN.value, UserRole.MAINTENANCE_ENGINEER.value}


@ws_router.websocket("/ws/telemetry")
async def telemetry_ws(websocket: WebSocket, token: str = ""):
    """WebSocket endpoint for real-time telemetry + agent events.

    Requires a valid JWT as ?token=... — an invalid token is rejected (policy violation, 1008).
    """
    claims = decode_access_token(token)
    if claims is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    role = claims.get("role", UserRole.OPERATOR.value)

    await websocket.accept()
    _ws_connections.add(websocket)
    _ws_roles[websocket] = role
    try:
        while True:
            data = await websocket.receive_text()
            try:
                cmd = json.loads(data)
                if cmd.get("action") == "inject_fault" and role in _WS_COMMAND_ROLES:
                    bus = get_event_bus()
                    await bus.publish(
                        "simulator.command",
                        {"action": "inject_fault", "scenario": cmd.get("scenario", "none")},
                        agent_name="dashboard",
                    )
                elif cmd.get("action") == "reset" and role in _WS_COMMAND_ROLES:
                    bus = get_event_bus()
                    await bus.publish(
                        "simulator.command",
                        {"action": "reset"},
                        agent_name="dashboard",
                    )
            except (json.JSONDecodeError, AttributeError):
                pass  # ignore malformed commands
    except WebSocketDisconnect:
        pass
    finally:
        _ws_connections.discard(websocket)
        _ws_roles.pop(websocket, None)


def _filter_payload_for_role(event_type: str, data: dict, role: str | None) -> dict | None:
    """Enforce server-side RBAC on WebSocket broadcasts. Returns None to skip sending."""
    if role != UserRole.OPERATOR.value:
        return data

    # Operators do not receive internal agent trace
    if event_type == "agent_activity":
        return None

    # Operators receive only a redacted summary for maintenance events (no procedures/steps/notes)
    if event_type in ("maintenance", "maintenance_decision"):
        return {
            "engine_id": data.get("engine_id", "engine-001"),
            "fault_type": data.get("fault_type"),
            "priority": data.get("priority"),
            "status": data.get("status", "pending"),
            "restricted": True,
            "message": "Maintenance action required — contact maintenance engineer",
        }

    return data


async def broadcast_to_clients(event_type: str, data: dict):
    """Broadcast data to connected WebSocket clients, enforcing server-side RBAC per connection."""
    if not _ws_connections:
        return
    dead = set()
    serialized_cache: dict[str, str] = {}
    for ws in list(_ws_connections):  # copy: handlers may add/discard while we await
        role = _ws_roles.get(ws)
        filtered = _filter_payload_for_role(event_type, data, role)
        if filtered is None:
            continue
        cache_key = "operator" if (role == UserRole.OPERATOR.value and event_type in ("maintenance", "maintenance_decision")) else "full"
        if cache_key not in serialized_cache:
            serialized_cache[cache_key] = json.dumps({"type": event_type, "data": filtered}, default=str)
        try:
            await ws.send_text(serialized_cache[cache_key])
        except Exception:
            dead.add(ws)
    if dead:
        _ws_connections.difference_update(dead)  # in-place: `-=` would rebind the global and raise UnboundLocalError
        for ws in dead:
            _ws_roles.pop(ws, None)
