"""
Event-driven telemetry pipeline agents:
    - TelemetryMonitorAgent: subscribes to `telemetry.raw`, runs AnomalyDetector, emits `anomaly.detected`
    - DigitalTwinSyncAgent: subscribes to `telemetry.raw`, runs DigitalTwin, emits `twin.residual` on drift
    - FaultPredictorAgent: subscribes to `anomaly.detected` and `twin.residual`, correlates both signals,
      runs fault classification + RUL prediction, and emits `fault.predicted`

When the Redis EventBus listener is running (live app / full integration tests), these run as real
independent subscribers over Redis Pub/Sub. When `process_telemetry` is invoked directly in unit tests
without a running listener loop, the exact same agent handlers execute synchronously in-process.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Optional

import structlog

from ..event_bus import get_event_bus
from ..ml.anomaly import classify_fault
from ..models.schemas import (
    AnomalyEventPayload,
    EngineStatus,
    FaultPredictedEventPayload,
    TelemetryReading,
    TwinResidualEventPayload,
)

logger = structlog.get_logger()


@dataclass
class TickSyncState:
    """Tracks per-tick agent results so the 1 Hz dashboard broadcast stays unified."""

    tick_id: str
    twin_result: Optional[dict] = None
    anomaly_result: Optional[dict] = None
    fault_result: Optional[dict] = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)

    def maybe_complete(self) -> None:
        if self.twin_result is not None and self.anomaly_result is not None:
            if not self.anomaly_result["is_anomaly"] or self.fault_result is not None:
                self.done_event.set()


# Per-tick coordination buffer (only populated during active async Redis ticks)
_pending_ticks: dict[str, TickSyncState] = {}
# Latest physics drift flag per engine_id updated by FaultPredictorAgent on `twin.residual`
_latest_twin_drift: dict[str, bool] = {}


def reset_pipeline_agent_state() -> None:
    """Clear in-memory coordination buffers (called on reset / test isolation)."""
    _pending_ticks.clear()
    _latest_twin_drift.clear()


def _get_models():
    """Fetch model singletons from app.main dynamically so test monkeypatches apply."""
    from .. import main
    return main.digital_twin, main.anomaly_detector, main.rul_predictor


def status_from_score(score: float) -> EngineStatus:
    if score > 0.7:
        return EngineStatus.CRITICAL
    if score > 0.4:
        return EngineStatus.WARNING
    return EngineStatus.NORMAL


async def handle_telemetry_for_twin(event: dict) -> dict:
    """Digital Twin Sync agent: `telemetry.raw` -> `twin.residual` (when drift detected)."""
    data = event.get("data", {})
    tick_id = data.get("_tick_id")
    digital_twin, _, _ = _get_models()

    reading = TelemetryReading.model_validate(data)
    twin_result = digital_twin.compute_residual(reading)

    if tick_id and tick_id in _pending_ticks:
        _pending_ticks[tick_id].twin_result = twin_result
        _pending_ticks[tick_id].maybe_complete()

    if twin_result["drift_detected"]:
        payload = TwinResidualEventPayload(
            message=f"Twin drift detected! Residual: {twin_result['residual']:.1f}°C, Health: {twin_result['health_factor']:.3f}",
            engine_id=reading.engine_id,
            **twin_result,
        )
        out = payload.model_dump()
        if tick_id:
            out["_tick_id"] = tick_id
        bus = get_event_bus()
        await bus.publish("twin.residual", out, agent_name="digital_twin_sync")

    return twin_result


async def handle_telemetry_for_monitor(event: dict) -> dict:
    """Telemetry Monitor agent: `telemetry.raw` -> `anomaly.detected` (when anomalous)."""
    data = event.get("data", {})
    tick_id = data.get("_tick_id")
    engine_id = data.get("engine_id", "engine-001")
    _, anomaly_detector, _ = _get_models()

    anomaly_result = anomaly_detector.score(data)

    if tick_id and tick_id in _pending_ticks:
        _pending_ticks[tick_id].anomaly_result = anomaly_result
        _pending_ticks[tick_id].maybe_complete()

    if anomaly_result["is_anomaly"]:
        score = anomaly_result["anomaly_score"]
        fault_hint = classify_fault(anomaly_result["feature_scores"])
        payload = AnomalyEventPayload(
            message=f"Anomaly detected! Score: {score:.3f}, Feature: {anomaly_result['top_anomaly_feature']}",
            anomaly_score=score,
            fault_type=fault_hint,
            rul_hours=None,
            top_feature=anomaly_result["top_anomaly_feature"],
            feature_scores=anomaly_result["feature_scores"],
            engine_id=engine_id,
        )
        out = payload.model_dump()
        if tick_id:
            out["_tick_id"] = tick_id
        bus = get_event_bus()
        await bus.publish("anomaly.detected", out, agent_name="telemetry_monitor")

    return anomaly_result


async def handle_twin_residual_for_predictor(event: dict) -> None:
    """Fault Predictor agent receives `twin.residual` and records physics-drift corroboration."""
    data = event.get("data", {})
    engine_id = data.get("engine_id", "engine-001")
    _latest_twin_drift[engine_id] = bool(data.get("drift_detected", False))


async def handle_anomaly_for_predictor(event: dict) -> dict:
    """Fault Predictor agent: (`anomaly.detected` + `twin.residual` context) -> `fault.predicted`."""
    data = event.get("data", {})
    tick_id = data.get("_tick_id")
    engine_id = data.get("engine_id", "engine-001")
    score = float(data.get("anomaly_score", 0.0))
    feature_scores = data.get("feature_scores", {})
    _, _, rul_predictor = _get_models()

    fault_type = classify_fault(feature_scores)
    rul = rul_predictor.predict(score, fault_type)
    twin_confirmed = _latest_twin_drift.get(engine_id, False)
    confidence = min(1.0, round(score + (0.05 if twin_confirmed else 0.0), 4))
    severity = status_from_score(score)

    fault_result = {
        "fault_type": fault_type,
        "rul_hours": rul,
        "confidence": confidence,
        "severity": severity.value,
        "twin_confirmed": twin_confirmed,
    }

    if tick_id and tick_id in _pending_ticks:
        _pending_ticks[tick_id].fault_result = fault_result
        _pending_ticks[tick_id].maybe_complete()

    if fault_type != "none":
        payload = FaultPredictedEventPayload(
            message=f"Fault predicted: {fault_type} (confidence: {confidence:.1%}), RUL: {rul} hours",
            fault_type=fault_type,
            confidence=confidence,
            rul_hours=rul,
            severity=severity,
            twin_confirmed=twin_confirmed,
            engine_id=engine_id,
        )
        bus = get_event_bus()
        await bus.publish("fault.predicted", payload.model_dump(mode="json"), agent_name="fault_predictor")

    return fault_result


async def setup_pipeline_agents() -> None:
    """Subscribe Telemetry Monitor, Digital Twin Sync, and Fault Predictor to Redis channels."""
    bus = get_event_bus()
    await bus.subscribe("telemetry.raw", handle_telemetry_for_twin)
    await bus.subscribe("telemetry.raw", handle_telemetry_for_monitor)
    await bus.subscribe("twin.residual", handle_twin_residual_for_predictor)
    await bus.subscribe("anomaly.detected", handle_anomaly_for_predictor)
