"""
AeroTwin — Main FastAPI Application.

Ties together: Simulator → EventBus → Agents → Dashboard WebSocket.
"""

import asyncio
from contextlib import asynccontextmanager
import uuid

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text, update
import structlog

from .config import get_settings
from .logging_config import configure_logging
from .db import database
from .db.database import init_db, get_session_factory, TelemetryRecord, AssetHistory
from .event_bus import get_event_bus
from .simulator.engine import EngineSimulator, FaultScenario
from .twin.digital_twin import DigitalTwin
from .ml.anomaly import AnomalyDetector, RULPredictor
from .api.routes import (
    auth_router, telemetry_router, maintenance_router, simulator_router, ws_router,
    broadcast_to_clients,
)
from .auth.auth import seed_default_users
from .agents.coordinator import setup_agent_subscriptions
from .agents.pipeline_agents import (
    TickSyncState,
    _pending_ticks,
    handle_anomaly_for_predictor,
    handle_telemetry_for_monitor,
    handle_telemetry_for_twin,
    reset_pipeline_agent_state,
    setup_pipeline_agents,
    status_from_score,
)

configure_logging(get_settings().log_level)
logger = structlog.get_logger()

# ── Global instances ──
simulator = EngineSimulator()
digital_twin = DigitalTwin()
anomaly_detector = AnomalyDetector()
rul_predictor = RULPredictor()


async def _record_asset_history_if_new(session, engine_id: str, fault_type: str, score: float, rul) -> None:
    """Insert a `fault_detected` AssetHistory row only when starting a new fault episode."""
    existing = await session.execute(
        select(AssetHistory.id).where(
            AssetHistory.engine_id == engine_id,
            AssetHistory.event_type == "fault_detected",
            AssetHistory.fault_type == fault_type,
            AssetHistory.resolved == False,  # noqa: E712
        ).limit(1)
    )
    if existing.scalar_one_or_none() is None:
        session.add(AssetHistory(
            engine_id=engine_id,
            event_type="fault_detected",
            fault_type=fault_type,
            description=f"Anomaly score: {score:.3f}, RUL: {rul} hours" if rul else f"Anomaly score: {score:.3f}",
            resolved=False,
        ))


async def _resolve_active_faults(engine_id: str = "engine-001", description: str = "Simulator reset; active faults resolved") -> None:
    """Mark any open fault episodes resolved in AssetHistory."""
    if database._session_factory is None:
        return
    try:
        async with database._session_factory() as session:
            result = await session.execute(
                update(AssetHistory)
                .where(
                    AssetHistory.engine_id == engine_id,
                    AssetHistory.resolved == False,  # noqa: E712
                )
                .values(resolved=True)
            )
            if result.rowcount and result.rowcount > 0:
                session.add(AssetHistory(
                    engine_id=engine_id,
                    event_type="fault_resolved",
                    fault_type=None,
                    description=description,
                    resolved=True,
                ))
            await session.commit()
    except Exception as e:
        logger.warning("asset_history_resolve_failed", error=str(e))


async def process_telemetry(reading):
    """
    Main pipeline: Simulator -> telemetry.raw -> Agents (Twin + Monitor -> Fault Predictor -> Maintenance Planner).

    Uses Redis Pub/Sub subscribers when the EventBus listener + pipeline agents are running;
    executes the same agent handlers synchronously when invoked standalone in unit/pipeline tests.
    """
    bus = get_event_bus()
    reading_dict = reading.model_dump()
    iso_ts = reading_dict["timestamp"].isoformat() if hasattr(reading_dict["timestamp"], "isoformat") else str(reading_dict["timestamp"])
    raw_payload = {**reading_dict, "timestamp": iso_ts}

    use_async_agents = bus._running and len(bus._subscribers.get("telemetry.raw", [])) >= 2

    twin_result = None
    anomaly_result = None
    fault_type = "none"
    rul = None

    if use_async_agents:
        tick_id = uuid.uuid4().hex
        state = TickSyncState(tick_id=tick_id)
        _pending_ticks[tick_id] = state
        try:
            await bus.publish("telemetry.raw", {**raw_payload, "_tick_id": tick_id}, agent_name="simulator")
            try:
                await asyncio.wait_for(state.done_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                logger.warning("pipeline_tick_timeout", tick_id=tick_id)
        finally:
            _pending_ticks.pop(tick_id, None)

        twin_result = state.twin_result
        anomaly_result = state.anomaly_result
        if state.fault_result is not None:
            fault_type = state.fault_result["fault_type"]
            rul = state.fault_result["rul_hours"]

    if twin_result is None or anomaly_result is None:
        # Synchronous path (unit/pipeline tests or timeout fallback)
        await bus.publish("telemetry.raw", raw_payload, agent_name="telemetry_monitor")
        twin_result = await handle_telemetry_for_twin({"data": raw_payload})
        anomaly_result = await handle_telemetry_for_monitor({"data": raw_payload})
        if anomaly_result["is_anomaly"]:
            fault_res = await handle_anomaly_for_predictor({
                "data": {
                    "anomaly_score": anomaly_result["anomaly_score"],
                    "feature_scores": anomaly_result["feature_scores"],
                    "engine_id": reading.engine_id,
                }
            })
            fault_type = fault_res["fault_type"]
            rul = fault_res["rul_hours"]
        else:
            rul = rul_predictor.predict(anomaly_result["anomaly_score"], "none")

    score = anomaly_result["anomaly_score"]
    status = status_from_score(score).value

    dashboard_payload = {
        **raw_payload,
        "twin_expected_egt": twin_result["expected_egt"],
        "twin_residual": twin_result["residual"],
        "twin_health_factor": twin_result["health_factor"],
        "twin_drift_detected": twin_result["drift_detected"],
        "anomaly_score": score,
        "is_anomaly": anomaly_result["is_anomaly"],
        "top_anomaly_feature": anomaly_result["top_anomaly_feature"],
        "fault_type": fault_type,
        "rul_hours": rul,
        "engine_status": status,
    }

    # Broadcast unified 1 Hz snapshot to WebSocket clients (filtered per role in broadcast_to_clients)
    await broadcast_to_clients("telemetry", dashboard_payload)

    # Store in DB (async, non-blocking) with deduplicated AssetHistory
    try:
        factory = get_session_factory()
        async with factory() as session:
            record = TelemetryRecord(
                timestamp=reading.timestamp,
                engine_id=reading.engine_id,
                egt=reading.egt,
                rpm_n1=reading.rpm_n1,
                rpm_n2=reading.rpm_n2,
                vibration=reading.vibration,
                fuel_flow=reading.fuel_flow,
                oil_pressure=reading.oil_pressure,
                oil_temp=reading.oil_temp,
                oat=reading.oat,
                altitude=reading.altitude,
                anomaly_score=score,
                is_anomaly=anomaly_result["is_anomaly"],
                fault_type=fault_type if fault_type != "none" else None,
            )
            session.add(record)

            if anomaly_result["is_anomaly"] and fault_type != "none":
                await _record_asset_history_if_new(session, reading.engine_id, fault_type, score, rul)

            await session.commit()
    except Exception as e:
        logger.warning("db_write_failed", error=str(e))


async def handle_simulator_command(event: dict):
    """Handle simulator control commands from API/dashboard."""
    data = event.get("data", {})
    action = data.get("action")

    if action == "inject_fault":
        scenario = data.get("scenario", "none")
        try:
            fault = FaultScenario(scenario)
            simulator.inject_fault(fault)
            logger.info("fault_injected", scenario=scenario)
        except ValueError:
            logger.warning("invalid_fault_scenario", scenario=scenario)

    elif action == "reset":
        simulator.inject_fault(FaultScenario.NONE)
        digital_twin.reset()
        reset_pipeline_agent_state()
        await _resolve_active_faults(simulator.engine_id)
        logger.info("simulator_reset")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown lifecycle."""
    settings = get_settings()
    configure_logging(settings.log_level)

    # 1. Init database
    logger.info("initializing_database")
    await init_db()

    # 2. Seed default users
    factory = get_session_factory()
    async with factory() as session:
        await seed_default_users(session)

    # 3. Connect event bus
    bus = get_event_bus()
    await bus.connect()
    logger.info("event_bus_connected")

    # 4. Subscribe to simulator commands
    await bus.subscribe("simulator.command", handle_simulator_command)

    # 5. Wire up all 4 agents on the Redis event bus
    await setup_pipeline_agents()
    await setup_agent_subscriptions()

    # 6. Subscribe to maintenance + decisions + agent activity for WebSocket forwarding
    async def forward_maintenance(event: dict):
        await broadcast_to_clients("maintenance", event.get("data", {}))

    async def forward_maintenance_decision(event: dict):
        await broadcast_to_clients("maintenance_decision", event.get("data", {}))

    async def forward_agent_activity(event: dict):
        await broadcast_to_clients("agent_activity", event.get("data", event))

    await bus.subscribe("maintenance.recommended", forward_maintenance)
    await bus.subscribe("maintenance.decision", forward_maintenance_decision)
    await bus.subscribe("agent.activity", forward_agent_activity)

    # 7. Start event bus listener
    listener_task = asyncio.create_task(bus.listen())

    # 8. Start simulator
    simulator_task = None
    if settings.simulator_enabled:
        simulator.interval_ms = settings.simulator_interval_ms
        simulator_task = asyncio.create_task(simulator.run(process_telemetry))
        logger.info("simulator_started", interval_ms=settings.simulator_interval_ms)

    logger.info("aerotwin_started", env=settings.app_env)

    yield

    # Shutdown
    simulator.stop()
    bus.stop()
    tasks = [t for t in (simulator_task, listener_task) if t]
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await bus.disconnect()
    logger.info("aerotwin_shutdown")


# ── Create FastAPI app ──
app = FastAPI(
    title="AeroTwin",
    description="UAV Engine Digital-Twin Health Monitoring Agent",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS — configurable via CORS_ORIGINS env var
_cors_raw = get_settings().cors_origins
_cors_list = [o.strip() for o in _cors_raw.split(",") if o.strip()] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register routers
app.include_router(auth_router)
app.include_router(telemetry_router)
app.include_router(maintenance_router)
app.include_router(simulator_router)
app.include_router(ws_router)


@app.get("/")
async def root():
    return {
        "app": "AeroTwin",
        "version": "1.0.0",
        "description": "UAV Engine Digital-Twin Health Monitoring Agent",
        "status": "running",
        "active_fault": simulator.active_fault.value,
    }


@app.get("/api/health")
async def health():
    checks = {"database": "ok", "redis": "ok"}

    try:
        factory = get_session_factory()
        async with factory() as session:
            await session.execute(text("SELECT 1"))
    except Exception as e:
        logger.warning("healthcheck_db_failed", error=str(e))
        checks["database"] = "error"

    try:
        bus = get_event_bus()
        if bus._redis is None:
            raise RuntimeError("Redis client not connected")
        await bus._redis.ping()
    except Exception as e:
        logger.warning("healthcheck_redis_failed", error=str(e))
        checks["redis"] = "error"

    all_ok = all(v == "ok" for v in checks.values())
    status_code = 200 if all_ok else 503
    return JSONResponse(
        status_code=status_code,
        content={"status": "healthy" if all_ok else "degraded", "checks": checks},
    )

