"""
Maintenance Planner agent for UAV engine health monitoring.

Subscribes to `fault.predicted`, retrieves maintenance procedures via RAG,
enhances recommendations with Groq LLM, validates outputs with Pydantic schemas,
persists actionable recommendations for engineer approval, and publishes
`maintenance.recommended`.
"""

import json
import time
from typing import Optional

from pydantic import ValidationError
import structlog

from ..db import database
from ..db.database import MaintenanceRecommendationRecord
from ..event_bus import get_event_bus
from ..models.schemas import (
    LLMRecommendationSchema,
    MaintenanceRecommendationPayload,
    MaintenanceStatus,
)
from ..rag.retriever import MaintenanceRAG
from .llm_client import ask_llm

logger = structlog.get_logger()


# ── RAG singleton ──
_rag: Optional[MaintenanceRAG] = None


def get_rag() -> MaintenanceRAG:
    global _rag
    if _rag is None:
        _rag = MaintenanceRAG()
        _rag.initialize()
    return _rag


# fault.predicted fires on every anomalous tick (1 Hz). Without a cooldown each one would hit
# ChromaDB and the LLM (Groq free tier is 30 req/min). A new recommendation is produced when a
# (fault, severity) pair is first seen, then at most once per cooldown.
# ponytail: in-memory dict; move to Redis (SET NX EX) if you ever run more than one API worker.
COOLDOWN_SECONDS = 30.0
_last_handled: dict[tuple[str, str], float] = {}


MAINTENANCE_SYSTEM_PROMPT = """You are the Maintenance Planner agent for AeroTwin, a UAV turbine engine health monitoring system.

Given a detected fault type, anomaly data, and relevant maintenance procedure excerpts, generate a concise maintenance recommendation.

Your response MUST be valid JSON with these fields:
{
  "summary": "1-2 sentence plain-English summary of what's wrong and what to do",
  "urgency": "routine | urgent | emergency",
  "steps": ["step 1", "step 2", ...],
  "estimated_downtime": "X hours",
  "safety_note": "any critical safety warning or empty string"
}

Be specific, actionable, and reference the procedure documents."""


async def _persist_recommendation(rec: MaintenanceRecommendationPayload) -> Optional[int]:
    """Persist recommendation to DB if the database is initialized; return its row ID."""
    if database._session_factory is None:
        return None
    try:
        async with database._session_factory() as session:
            row = MaintenanceRecommendationRecord(
                engine_id=rec.engine_id,
                fault_type=rec.fault_type,
                confidence=rec.confidence,
                rul_hours=rec.rul_hours,
                priority=rec.priority,
                procedure_summary=rec.procedure_summary,
                steps_json=json.dumps(rec.steps),
                estimated_downtime=rec.estimated_downtime,
                safety_note=rec.safety_note,
                source_documents_json=json.dumps(rec.source_documents),
                llm_enhanced=rec.llm_enhanced,
                status=rec.status.value,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id
    except Exception as e:
        logger.warning("recommendation_persist_failed", error=str(e))
        return None


async def handle_fault_predicted(event: dict):
    """
    Maintenance Planner agent logic.

    When a fault is predicted, retrieve relevant maintenance procedures
    via RAG, then use the LLM to generate a validated recommendation.
    """
    data = event.get("data", {})
    fault_type = data.get("fault_type", "none")
    confidence = data.get("confidence", 0)
    rul_hours = data.get("rul_hours")
    severity = data.get("severity", "normal")
    engine_id = data.get("engine_id", "engine-001")

    if fault_type == "none":
        return

    key = (fault_type, severity)
    now = time.monotonic()
    if now - _last_handled.get(key, float("-inf")) < COOLDOWN_SECONDS:
        return
    _last_handled[key] = now

    # 1. RAG retrieval
    try:
        procedures = get_rag().get_procedure_for_fault(fault_type)
    except Exception as e:  # RAG is an enhancement: still issue a recommendation without it
        logger.warning("rag_unavailable", error=str(e))
        procedures = []

    # Build context from retrieved docs
    rag_context = ""
    source_docs = []
    for p in procedures[:3]:
        rag_context += f"\n--- Source: {p['source']} (relevance: {p['relevance_score']:.2f}) ---\n{p['content']}\n"
        if p["source"] not in source_docs:
            source_docs.append(p["source"])

    # 2. LLM reasoning
    user_prompt = (
        f"FAULT DETECTED: {fault_type.replace('_', ' ').title()}\n"
        f"Confidence: {confidence:.1%}\n"
        f"Severity: {severity}\n"
        f"Remaining Useful Life: {rul_hours} flight hours\n\n"
        f"RELEVANT MAINTENANCE PROCEDURES:\n{rag_context}\n\n"
        f"Generate a maintenance recommendation as JSON."
    )

    llm_response = await ask_llm(MAINTENANCE_SYSTEM_PROMPT, user_prompt)

    # 3. Parse & strictly validate LLM response (with fallback on invalid schema/types)
    llm_recommendation: Optional[LLMRecommendationSchema] = None
    if llm_response:
        try:
            clean = llm_response.strip()
            if clean.startswith("```"):
                clean = clean.split("\n", 1)[1].rsplit("```", 1)[0]
            raw_obj = json.loads(clean)
            if isinstance(raw_obj, dict):
                llm_recommendation = LLMRecommendationSchema.model_validate(raw_obj)
        except (json.JSONDecodeError, IndexError, ValidationError) as e:
            logger.warning("llm_response_validation_failed", error=str(e))
            llm_recommendation = None

    # 4. Build validated recommendation (LLM-enhanced or fallback)
    if llm_recommendation is not None:
        procedure_summary = llm_recommendation.summary
        priority = llm_recommendation.urgency
        steps = llm_recommendation.steps
        downtime = llm_recommendation.estimated_downtime
        safety_note = llm_recommendation.safety_note
    else:
        procedure_summary = procedures[0]["content"][:300] if procedures else f"Schedule inspection for {fault_type}"
        priority = "emergency" if severity == "critical" else "urgent"
        steps = []
        downtime = "TBD"
        safety_note = ""

    validated = MaintenanceRecommendationPayload(
        engine_id=engine_id,
        fault_type=fault_type,
        confidence=float(confidence),
        rul_hours=rul_hours,
        priority=priority,
        procedure_summary=procedure_summary,
        steps=steps,
        estimated_downtime=downtime,
        safety_note=safety_note,
        source_documents=source_docs,
        llm_enhanced=llm_recommendation is not None,
        status=MaintenanceStatus.PENDING,
        message=f"[Maintenance Planner] {priority.upper()}: {fault_type.replace('_', ' ').title()} — "
                f"RUL: {rul_hours}h. {procedure_summary[:100]}",
    )

    rec_id = await _persist_recommendation(validated)
    if rec_id is not None:
        validated.id = rec_id

    bus = get_event_bus()
    await bus.publish("maintenance.recommended", validated.model_dump(mode="json"), agent_name="maintenance_planner")


async def setup_agent_subscriptions():
    """Wire up Maintenance Planner subscription. Called during app startup."""
    bus = get_event_bus()
    await bus.subscribe("fault.predicted", handle_fault_predicted)
