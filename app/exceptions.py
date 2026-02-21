"""
Rules engine: evaluate incoming sanitized events and maintain ShipmentException records.

Rules:
    1. DELIVERY_DELAY        — status is DELAYED
    2. DELIVERY_ATTEMPT_FAILED — status is DELIVERY_ATTEMPTED
    3. LATE_PICKUP            — PICKED_UP event_time > plan.pickup_latest
    4. APPOINTMENT_MISSED     — ARRIVED event_time > plan.delivery_appointment
    5. STALLED                — gap since previous event > STALL_THRESHOLD_HOURS
    6. ETA_DRIFT              — new ETA drifts > 20 % of original transit time
    7. DOCUMENT_MISSING       — shipment DELIVERED but required docs not received
    *  Terminal (DELIVERED) closes all open exceptions except DOCUMENT_MISSING
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from .models import (
    SanitizedShipmentEvent,
    ShipmentException,
    ShipmentPlan,
    ShipmentDocument,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

STALL_THRESHOLD_HOURS = float(os.environ.get("STALL_THRESHOLD_HOURS", "8"))
ETA_DRIFT_PCT = float(os.environ.get("ETA_DRIFT_PCT", "0.20"))

# ---------------------------------------------------------------------------
# Exception type definitions
# ---------------------------------------------------------------------------

# status_code → (exception_type, severity)
STATUS_EXCEPTION_MAP: dict[str, tuple[str, str]] = {
    "DELAYED":             ("DELIVERY_DELAY",            "high"),
    "DELIVERY_ATTEMPTED":  ("DELIVERY_ATTEMPT_FAILED",   "medium"),
}

# Status codes that signal the shipment is done → close most open exceptions.
TERMINAL_STATUS_CODES = {"DELIVERED"}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_evidence(exc: ShipmentException) -> list[dict]:
    return json.loads(exc.evidence_json or "[]")


def _save_evidence(exc: ShipmentException, evidence: list[dict]) -> None:
    exc.evidence_json = json.dumps(evidence, sort_keys=True, separators=(",", ":"))


def _naive(dt: datetime) -> datetime:
    """Strip timezone info for comparison with DB-stored naive datetimes."""
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def _open_or_append(
    session: Session,
    shipment_ref: str,
    exc_type: str,
    severity: str,
    evidence_entry: dict,
) -> ShipmentException:
    """Open a new exception or append evidence to an existing open one."""
    existing: Optional[ShipmentException] = session.exec(
        select(ShipmentException)
        .where(ShipmentException.shipment_ref == shipment_ref)
        .where(ShipmentException.type == exc_type)
        .where(ShipmentException.closed_at == None)  # noqa: E711
        .order_by(ShipmentException.opened_at.desc())
        .limit(1)
    ).first()

    if existing:
        evidence = _load_evidence(existing)
        evidence.append(evidence_entry)
        _save_evidence(existing, evidence)
        session.add(existing)
        session.commit()
        return existing

    exc = ShipmentException(
        shipment_ref=shipment_ref,
        type=exc_type,
        severity=severity,
        evidence_json=json.dumps([evidence_entry], separators=(",", ":")),
    )
    session.add(exc)
    session.commit()
    session.refresh(exc)
    return exc


def _get_plan(session: Session, shipment_ref: str) -> Optional[ShipmentPlan]:
    return session.exec(
        select(ShipmentPlan).where(ShipmentPlan.shipment_ref == shipment_ref).limit(1)
    ).first()


# ---------------------------------------------------------------------------
# Rule: status-based exceptions (DELIVERY_DELAY, DELIVERY_ATTEMPT_FAILED)
# ---------------------------------------------------------------------------


def _check_status_rules(session: Session, ev: SanitizedShipmentEvent) -> None:
    exc_def = STATUS_EXCEPTION_MAP.get(ev.status_code)
    if not exc_def:
        return
    exc_type, severity = exc_def
    _open_or_append(session, ev.shipment_ref, exc_type, severity,
                    {"canonical_event_id": ev.canonical_event_id})


# ---------------------------------------------------------------------------
# Rule: LATE_PICKUP — picked up after the plan's pickup window closed
# ---------------------------------------------------------------------------


def _check_late_pickup(session: Session, ev: SanitizedShipmentEvent) -> None:
    if ev.status_code != "PICKED_UP" or ev.event_time is None:
        return
    plan = _get_plan(session, ev.shipment_ref)
    if not plan or plan.pickup_latest is None:
        return
    if _naive(ev.event_time) > _naive(plan.pickup_latest):
        _open_or_append(session, ev.shipment_ref, "LATE_PICKUP", "high", {
            "canonical_event_id": ev.canonical_event_id,
            "pickup_latest": plan.pickup_latest.isoformat(),
            "actual_pickup": ev.event_time.isoformat(),
        })


# ---------------------------------------------------------------------------
# Rule: APPOINTMENT_MISSED — arrived after delivery appointment
# ---------------------------------------------------------------------------


def _check_appointment_missed(session: Session, ev: SanitizedShipmentEvent) -> None:
    if ev.status_code not in ("ARRIVED", "DELIVERED") or ev.event_time is None:
        return
    plan = _get_plan(session, ev.shipment_ref)
    if not plan or plan.delivery_appointment is None:
        return
    if _naive(ev.event_time) > _naive(plan.delivery_appointment):
        _open_or_append(session, ev.shipment_ref, "APPOINTMENT_MISSED", "high", {
            "canonical_event_id": ev.canonical_event_id,
            "delivery_appointment": plan.delivery_appointment.isoformat(),
            "actual_time": ev.event_time.isoformat(),
        })


# ---------------------------------------------------------------------------
# Rule: STALLED — gap between consecutive events exceeds threshold
# ---------------------------------------------------------------------------


def _check_stalled(session: Session, ev: SanitizedShipmentEvent) -> None:
    if ev.event_time is None:
        return
    prev: Optional[SanitizedShipmentEvent] = session.exec(
        select(SanitizedShipmentEvent)
        .where(SanitizedShipmentEvent.shipment_ref == ev.shipment_ref)
        .where(SanitizedShipmentEvent.is_valid == True)   # noqa: E712
        .where(SanitizedShipmentEvent.is_duplicate == False)  # noqa: E712
        .where(SanitizedShipmentEvent.id != ev.id)
        .where(SanitizedShipmentEvent.event_time != None)  # noqa: E711
        .order_by(SanitizedShipmentEvent.event_time.desc())
        .limit(1)
    ).first()
    if prev is None or prev.event_time is None:
        return
    gap_hours = (ev.event_time - prev.event_time).total_seconds() / 3600
    if gap_hours > STALL_THRESHOLD_HOURS:
        exc = _open_or_append(session, ev.shipment_ref, "STALLED", "medium", {
            "canonical_event_id": ev.canonical_event_id,
            "previous_event_time": prev.event_time.isoformat(),
            "current_event_time": ev.event_time.isoformat(),
            "gap_hours": round(gap_hours, 2),
        })
        # Stall is detected when the shipment *resumes* — close immediately.
        exc.closed_at = datetime.utcnow()
        session.add(exc)
        session.commit()


# ---------------------------------------------------------------------------
# Rule: DOCUMENT_MISSING — delivered but required documents not received
# ---------------------------------------------------------------------------


def _check_document_missing(session: Session, ev: SanitizedShipmentEvent) -> None:
    if ev.status_code != "DELIVERED":
        return
    plan = _get_plan(session, ev.shipment_ref)
    if not plan:
        return
    required = json.loads(plan.required_documents_json or "[]")
    for doc_type in required:
        doc: Optional[ShipmentDocument] = session.exec(
            select(ShipmentDocument)
            .where(ShipmentDocument.shipment_ref == ev.shipment_ref)
            .where(ShipmentDocument.type == doc_type)
            .where(ShipmentDocument.status == "received")
            .limit(1)
        ).first()
        if not doc:
            _open_or_append(session, ev.shipment_ref, "DOCUMENT_MISSING", "medium", {
                "canonical_event_id": ev.canonical_event_id,
                "missing_document": doc_type,
            })


# ---------------------------------------------------------------------------
# Rule: ETA_DRIFT — called from the ETA endpoint, not from event ingestion
# ---------------------------------------------------------------------------


def check_eta_drift(session: Session, shipment_ref: str, new_eta: datetime, eta_id: int) -> None:
    """Evaluate ETA drift when a new ETA is submitted."""
    plan = _get_plan(session, shipment_ref)
    if not plan or plan.initial_eta is None:
        return
    # Normalize to naive UTC for comparison
    eta = new_eta.replace(tzinfo=None) if new_eta.tzinfo else new_eta
    initial = plan.initial_eta.replace(tzinfo=None) if plan.initial_eta.tzinfo else plan.initial_eta
    drift_secs = (eta - initial).total_seconds()
    if drift_secs <= 0:
        return
    origin_time = plan.pickup_earliest or plan.created_at
    if origin_time and origin_time.tzinfo:
        origin_time = origin_time.replace(tzinfo=None)
    transit_secs = (initial - origin_time).total_seconds()
    if transit_secs <= 0:
        return
    drift_pct = drift_secs / transit_secs
    if drift_pct > ETA_DRIFT_PCT:
        _open_or_append(session, shipment_ref, "ETA_DRIFT", "medium", {
            "eta_id": eta_id,
            "initial_eta": plan.initial_eta.isoformat(),
            "new_eta": new_eta.isoformat(),
            "drift_pct": round(drift_pct, 4),
        })


# ---------------------------------------------------------------------------
# Close DOCUMENT_MISSING exceptions when all required docs are received
# ---------------------------------------------------------------------------


def close_document_exceptions_if_resolved(session: Session, shipment_ref: str) -> None:
    """Called after a document is marked received."""
    plan = _get_plan(session, shipment_ref)
    if not plan:
        return
    required = json.loads(plan.required_documents_json or "[]")
    all_received = True
    for doc_type in required:
        doc = session.exec(
            select(ShipmentDocument)
            .where(ShipmentDocument.shipment_ref == shipment_ref)
            .where(ShipmentDocument.type == doc_type)
            .where(ShipmentDocument.status == "received")
            .limit(1)
        ).first()
        if not doc:
            all_received = False
            break
    if all_received:
        open_doc_excs = session.exec(
            select(ShipmentException)
            .where(ShipmentException.shipment_ref == shipment_ref)
            .where(ShipmentException.type == "DOCUMENT_MISSING")
            .where(ShipmentException.closed_at == None)  # noqa: E711
        ).all()
        now = datetime.utcnow()
        for exc in open_doc_excs:
            exc.closed_at = now
            session.add(exc)
        if open_doc_excs:
            session.commit()


# ---------------------------------------------------------------------------
# Terminal rule — close all open exceptions except DOCUMENT_MISSING
# ---------------------------------------------------------------------------


def _close_all_open(session: Session, shipment_ref: str) -> None:
    open_exceptions = session.exec(
        select(ShipmentException)
        .where(ShipmentException.shipment_ref == shipment_ref)
        .where(ShipmentException.closed_at == None)  # noqa: E711
        .where(ShipmentException.type != "DOCUMENT_MISSING")
    ).all()

    now = datetime.utcnow()
    for exc in open_exceptions:
        exc.closed_at = now
        session.add(exc)

    if open_exceptions:
        session.commit()


# ---------------------------------------------------------------------------
# Main entry point — called from sanitize.py after projection
# ---------------------------------------------------------------------------


def apply_exception_rules(session: Session, ev: SanitizedShipmentEvent) -> None:
    """
    Evaluate all event-driven exception rules against a newly committed
    sanitized event.
    """
    # Terminal status: close everything except DOCUMENT_MISSING, then run
    # document-missing check (delivery just happened).
    if ev.status_code in TERMINAL_STATUS_CODES:
        _close_all_open(session, ev.shipment_ref)
        _check_document_missing(session, ev)
        return

    _check_status_rules(session, ev)
    _check_late_pickup(session, ev)
    _check_appointment_missed(session, ev)
    _check_stalled(session, ev)
