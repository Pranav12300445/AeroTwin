"""Regression and feature tests for audit fixes:
- AssetHistory episode deduplication and resolution
- Server-side WebSocket RBAC filtering
- Strict LLM / event schema validation
- Human-in-the-loop maintenance approve/reject workflow
- Healthcheck DB + Redis verification
- Event-driven pipeline agent correlation
"""

import json
from datetime import datetime, timezone

import pytest

from app import main
from app.agents import coordinator, pipeline_agents
from app.api import routes
from app.simulator.engine import FaultScenario
from tests.conftest import wait_for


# ── AssetHistory deduplication & resolution ──

@pytest.mark.integration
async def test_asset_history_deduplicates_fault_episode_and_resolves_on_reset(client, auth, run_ticks):
    await run_ticks(10)
    await run_ticks(25, fault=FaultScenario.BEARING_WEAR)

    rows = (await client.get("/api/telemetry/asset-history", headers=auth["engineer"])).json()
    detected = [r for r in rows if r["event_type"] == "fault_detected"]
    assert len(detected) == 1
    assert detected[0]["fault_type"] == "bearing_wear"
    assert detected[0]["resolved"] is False

    # Reset resolves the active fault episode
    await main.handle_simulator_command({"data": {"action": "reset"}})
    rows_after = (await client.get("/api/telemetry/asset-history", headers=auth["engineer"])).json()
    assert all(r["resolved"] is True for r in rows_after)
    assert any(r["event_type"] == "fault_resolved" for r in rows_after)


# ── Server-side WebSocket RBAC filtering ──

@pytest.mark.integration
async def test_broadcast_filters_sensitive_data_from_operators(fake_ws):
    op_sock = fake_ws()
    eng_sock = fake_ws()
    admin_sock = fake_ws()
    routes._ws_connections.update({op_sock, eng_sock, admin_sock})
    routes._ws_roles[op_sock] = "operator"
    routes._ws_roles[eng_sock] = "maintenance_engineer"
    routes._ws_roles[admin_sock] = "admin"

    # 1. agent_activity must NOT reach operator
    await routes.broadcast_to_clients("agent_activity", {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "agent": "fault_predictor",
        "event": "fault.predicted",
        "summary": "Bearing wear predicted",
    })
    assert op_sock.sent == []
    assert len(eng_sock.sent) == 1
    assert len(admin_sock.sent) == 1

    # 2. maintenance details must be redacted for operator
    await routes.broadcast_to_clients("maintenance", {
        "id": 7,
        "engine_id": "engine-001",
        "fault_type": "bearing_wear",
        "priority": "urgent",
        "procedure_summary": "Secret detailed steps",
        "steps": ["Step 1", "Step 2"],
        "safety_note": "Hot engine",
        "source_documents": ["bearing_inspection.md"],
        "status": "pending",
    })
    assert len(op_sock.sent) == 1
    op_msg = json.loads(op_sock.sent[0])
    assert op_msg["type"] == "maintenance"
    assert op_msg["data"]["restricted"] is True
    assert "steps" not in op_msg["data"]
    assert "procedure_summary" not in op_msg["data"]
    assert "safety_note" not in op_msg["data"]

    eng_msg = json.loads(eng_sock.sent[1])
    assert eng_msg["data"]["steps"] == ["Step 1", "Step 2"]
    assert eng_msg["data"]["procedure_summary"] == "Secret detailed steps"


# ── Strict LLM validation ──

@pytest.mark.parametrize("bad_json", [
    json.dumps({"summary": "ok", "urgency": 123}),
    json.dumps({"summary": "ok", "steps": "not-a-list"}),
    json.dumps({"summary": ["not", "a", "string"]}),
    json.dumps({"summary": "ok", "urgency": "super_critical"}),
    json.dumps({"urgency": "urgent"}),  # missing summary
])
async def test_malformed_llm_field_types_fall_back_safely(monkeypatch, stub_rag, stub_llm, bad_json):
    calls = []
    bus = type("B", (), {})()

    async def pub(ch, data, agent_name="system"):
        calls.append((ch, data, agent_name))

    bus.publish = pub
    monkeypatch.setattr(coordinator, "get_event_bus", lambda: bus)

    stub_llm.response = bad_json
    await coordinator.handle_fault_predicted({
        "data": {"fault_type": "bearing_wear", "confidence": 0.9, "rul_hours": 10.0, "severity": "critical"}
    })

    rec = calls[0][1]
    assert rec["llm_enhanced"] is False
    assert rec["priority"] == "emergency"
    assert rec["steps"] == []


# ── Human approve / reject workflow ──

@pytest.mark.integration
async def test_maintenance_approval_workflow_and_rbac(client, auth, db, stub_rag, stub_llm):
    stub_llm.response = json.dumps({
        "summary": "Inspect bearings.",
        "urgency": "urgent",
        "steps": ["Rotate shaft", "Check play"],
        "estimated_downtime": "4 hours",
        "safety_note": "Cool engine first.",
    })
    await coordinator.handle_fault_predicted({
        "data": {"fault_type": "bearing_wear", "confidence": 0.88, "rul_hours": 15.0, "severity": "warning"}
    })

    # Operator cannot list or decide recommendations
    assert (await client.get("/api/maintenance/recommendations", headers=auth["operator"])).status_code == 403
    assert (await client.post(
        "/api/maintenance/recommendations/1/decision",
        json={"decision": "approved", "notes": "done"},
        headers=auth["operator"],
    )).status_code == 403

    # Engineer sees the persisted recommendation
    recs = (await client.get("/api/maintenance/recommendations", headers=auth["engineer"])).json()
    assert len(recs) == 1
    rec_id = recs[0]["id"]
    assert recs[0]["status"] == "pending"

    # Engineer approves it
    decision = await client.post(
        f"/api/maintenance/recommendations/{rec_id}/decision",
        json={"decision": "approved", "notes": "Bearing replaced and tested"},
        headers=auth["engineer"],
    )
    assert decision.status_code == 200
    body = decision.json()
    assert body["status"] == "approved"
    assert body["reviewed_by"] == "engineer"
    assert body["review_notes"] == "Bearing replaced and tested"

    # AssetHistory recorded the approval
    hist = (await client.get("/api/telemetry/asset-history", headers=auth["engineer"])).json()
    assert any(h["event_type"] == "maintenance_approved" and h["resolved"] is True for h in hist)

    # Unknown ID -> 404
    missing = await client.post(
        "/api/maintenance/recommendations/9999/decision",
        json={"decision": "rejected"},
        headers=auth["admin"],
    )
    assert missing.status_code == 404


# ── Healthcheck DB + Redis verification ──

@pytest.mark.integration
async def test_healthcheck_reports_degraded_when_redis_down(client, bus, monkeypatch):
    async def fail_ping():
        raise ConnectionError("redis down")

    monkeypatch.setattr(bus._redis, "ping", fail_ping)
    resp = await client.get("/api/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "degraded", "checks": {"database": "ok", "redis": "error"}}


# ── Event-driven agent correlation ──

async def test_fault_predictor_correlates_twin_residual_event(bus):
    await pipeline_agents.handle_twin_residual_for_predictor({
        "data": {"engine_id": "engine-001", "drift_detected": True}
    })
    res = await pipeline_agents.handle_anomaly_for_predictor({
        "data": {
            "engine_id": "engine-001",
            "anomaly_score": 0.65,
            "feature_scores": {"vibration": 0.5, "fuel_flow": 4.2, "egt": 3.5, "rpm_n1": 0.1, "rpm_n2": 0.1, "oil_pressure": 0.1, "oil_temp": 0.1},
        }
    })
    assert res["fault_type"] == "fuel_nozzle_clog"
    assert res["twin_confirmed"] is True
    assert res["confidence"] == 0.7  # 0.65 + 0.05 twin boost


def test_json_logging_outputs_valid_json(capsys):
    import structlog
    from app.logging_config import configure_logging

    configure_logging("INFO")
    log = structlog.get_logger()
    log.info("test_structured_event", component="audit")
    out = capsys.readouterr().out.strip().splitlines()[-1]
    parsed = json.loads(out)
    assert parsed["event"] == "test_structured_event"
    assert parsed["component"] == "audit"
    assert parsed["level"] == "info"
    assert "timestamp" in parsed
