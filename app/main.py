from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Optional, List, Any, Dict

from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from .db import init_db, get_session
from .auth import VALID_SENDERS, create_token, get_current_sender
from .settings import settings
from .models import (
    RawInboundEvent, CanonicalShipmentEvent, SanitizedShipmentEvent,
    Shipment, ShipmentException,
    ShipmentPlan, ShipmentETA, ShipmentDocument, ActionLog,
)
from .schemas_214 import EDI214Message
from .edi214_parser import parse_edi214_raw
from .sanitize import sanitize_and_project
from .exceptions import check_eta_drift, close_document_exceptions_if_resolved
from .copilot import gather_shipment_context, ask_ollama, ask_ollama_with_tools


app = FastAPI(title="FreightOps EDI 214", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


class LoginRequest(BaseModel):
    sender: str = Field(..., description="Sender code: GLBX, AFCG, FSDX, or ADMIN")


@app.post("/auth/login")
def login(req: LoginRequest) -> Dict[str, str]:
    sender = req.sender.strip().upper()
    if sender != "ADMIN" and sender not in VALID_SENDERS:
        raise HTTPException(status_code=401, detail="Unknown sender")
    return {"token": create_token(sender), "sender": sender}


class RawEDIIngestRequest(BaseModel):
    source: str = Field(default="edi214_raw")
    edi_text: str = Field(..., description="Raw EDI X12 message text (segments usually separated by ~)")


class ParsedEDIIngestRequest(BaseModel):
    source: str = Field(default="edi214_parsed")
    message: EDI214Message
    idempotency_key: Optional[str] = None


def _sha256(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _require_shipment_access(shipment_ref: str, sender: str, session: Session) -> Shipment:
    """Return the Shipment if it exists and the sender has access; else 404."""
    shipment = session.exec(
        select(Shipment).where(Shipment.shipment_ref == shipment_ref).limit(1)
    ).first()
    if not shipment:
        raise HTTPException(status_code=404, detail="Shipment not found")
    if sender != "ADMIN" and shipment.carrier_scac != sender:
        raise HTTPException(status_code=404, detail="Shipment not found")
    return shipment


def _best_effort_shipment_ref(parsed: EDI214Message) -> Optional[str]:
    if parsed.header and parsed.header.shipment_ref:
        return parsed.header.shipment_ref
    # fall back to references
    if parsed.header and parsed.header.references:
        return parsed.header.references[0].value
    return None


def _extract_canonical_event(parsed: EDI214Message, raw_event_id: int) -> Optional[CanonicalShipmentEvent]:
    shipment_ref = _best_effort_shipment_ref(parsed)
    if not shipment_ref:
        return None

    loc = parsed.status.location
    refs = [r.model_dump() for r in (parsed.header.references or [])]

    return CanonicalShipmentEvent(
        shipment_ref=shipment_ref,
        event_type="STATUS_UPDATE",
        status_code=parsed.status.status_code,
        status_reason=parsed.status.status_reason,
        event_time=parsed.status.status_event_time,
        location_city=loc.city if loc else None,
        location_state=loc.state if loc else None,
        location_postal_code=loc.postal_code if loc else None,
        location_country=loc.country if loc else None,
        carrier_scac=parsed.header.carrier_scac,
        interchange_control_number=parsed.interchange_control_number,
        group_control_number=parsed.group_control_number,
        transaction_set_control_number=parsed.header.transaction_set_control_number,
        references_json=_canonical_json(refs),
        evidence_raw_event_id=raw_event_id,
    )


@app.post("/events/edi214/raw")
def ingest_edi214_raw(req: RawEDIIngestRequest, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> Dict[str, Any]:
    # Parse minimal useful data from raw EDI
    parsed = parse_edi214_raw(req.edi_text)

    # Store immutable raw event (payload_json is canonical JSON representation)
    payload_obj = {"edi_text": req.edi_text, "parsed": parsed.model_dump(mode="json")}
    payload_json = _canonical_json(payload_obj)
    content_hash = _sha256(payload_json)

    raw = RawInboundEvent(
        source=req.source,
        shipment_ref=_best_effort_shipment_ref(parsed),
        content_hash=content_hash,
        idempotency_key=None,  # could derive from B10+ST02 etc.
        payload_json=payload_json,
        parse_status="ok",
        schema_version="214-lite-v1",
    )
    session.add(raw)
    session.commit()
    session.refresh(raw)

    # Extract canonical event for projections/rules
    canonical = _extract_canonical_event(parsed, raw_event_id=raw.id)
    sanitized = None
    if canonical:
        session.add(canonical)
        session.commit()
        session.refresh(canonical)
        sanitized = sanitize_and_project(session, canonical)

    return {
        "raw_event_id": raw.id,
        "shipment_ref": raw.shipment_ref,
        "canonical_event_id": canonical.id if canonical else None,
        "sanitized_event_id": sanitized.id if sanitized else None,
        "is_duplicate": sanitized.is_duplicate if sanitized else None,
        "is_valid": sanitized.is_valid if sanitized else None,
        "status_code": parsed.status.status_code,
    }


@app.post("/events/edi214/parsed")
def ingest_edi214_parsed(req: ParsedEDIIngestRequest, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> Dict[str, Any]:
    payload_obj = {"message": req.message.model_dump(mode="json"), "idempotency_key": req.idempotency_key}
    payload_json = _canonical_json(payload_obj)
    content_hash = _sha256(payload_json)

    raw = RawInboundEvent(
        source=req.source,
        shipment_ref=_best_effort_shipment_ref(req.message),
        content_hash=content_hash,
        idempotency_key=req.idempotency_key,
        payload_json=payload_json,
        parse_status="ok",
        schema_version="214-lite-v1",
    )
    session.add(raw)
    session.commit()
    session.refresh(raw)

    canonical = _extract_canonical_event(req.message, raw_event_id=raw.id)
    sanitized = None
    if canonical:
        session.add(canonical)
        session.commit()
        session.refresh(canonical)
        sanitized = sanitize_and_project(session, canonical)

    return {
        "raw_event_id": raw.id,
        "shipment_ref": raw.shipment_ref,
        "canonical_event_id": canonical.id if canonical else None,
        "sanitized_event_id": sanitized.id if sanitized else None,
        "is_duplicate": sanitized.is_duplicate if sanitized else None,
        "is_valid": sanitized.is_valid if sanitized else None,
        "status_code": req.message.status.status_code,
    }


@app.get("/events/raw")
def list_raw_events(limit: int = 50, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    limit = max(1, min(limit, 500))
    stmt = select(RawInboundEvent).order_by(RawInboundEvent.received_at.desc())
    if sender != "ADMIN":
        owned = select(Shipment.shipment_ref).where(Shipment.carrier_scac == sender)
        stmt = stmt.where(RawInboundEvent.shipment_ref.in_(owned))
    stmt = stmt.limit(limit)
    rows = session.exec(stmt).all()
    return [
        {
            "id": r.id,
            "received_at": r.received_at.isoformat(),
            "source": r.source,
            "shipment_ref": r.shipment_ref,
            "content_hash": r.content_hash,
            "idempotency_key": r.idempotency_key,
            "parse_status": r.parse_status,
            "schema_version": r.schema_version,
        }
        for r in rows
    ]


@app.get("/events/canonical")
def list_canonical_events(limit: int = 50, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    limit = max(1, min(limit, 500))
    stmt = select(CanonicalShipmentEvent).order_by(CanonicalShipmentEvent.created_at.desc())
    if sender != "ADMIN":
        stmt = stmt.where(CanonicalShipmentEvent.carrier_scac == sender)
    stmt = stmt.limit(limit)
    rows = session.exec(stmt).all()
    out: List[Dict[str, Any]] = []
    for e in rows:
        out.append(
            {
                "id": e.id,
                "created_at": e.created_at.isoformat(),
                "shipment_ref": e.shipment_ref,
                "event_type": e.event_type,
                "status_code": e.status_code,
                "status_reason": e.status_reason,
                "event_time": e.event_time.isoformat() if e.event_time else None,
                "location_city": e.location_city,
                "location_state": e.location_state,
                "location_postal_code": e.location_postal_code,
                "location_country": e.location_country,
                "carrier_scac": e.carrier_scac,
                "interchange_control_number": e.interchange_control_number,
                "group_control_number": e.group_control_number,
                "transaction_set_control_number": e.transaction_set_control_number,
                "references": json.loads(e.references_json or "[]"),
                "evidence_raw_event_id": e.evidence_raw_event_id,
            }
        )
    return out


@app.get("/events/sanitized")
def list_sanitized_events(limit: int = 50, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    limit = max(1, min(limit, 500))
    stmt = select(SanitizedShipmentEvent).order_by(SanitizedShipmentEvent.created_at.desc())
    if sender != "ADMIN":
        stmt = stmt.where(SanitizedShipmentEvent.carrier_scac == sender)
    stmt = stmt.limit(limit)
    rows = session.exec(stmt).all()
    out: List[Dict[str, Any]] = []
    for e in rows:
        out.append(
            {
                "id": e.id,
                "created_at": e.created_at.isoformat(),
                "canonical_event_id": e.canonical_event_id,
                "shipment_ref": e.shipment_ref,
                "event_type": e.event_type,
                "status_code": e.status_code,
                "status_reason": e.status_reason,
                "event_time": e.event_time.isoformat() if e.event_time else None,
                "location_city": e.location_city,
                "location_state": e.location_state,
                "location_postal_code": e.location_postal_code,
                "location_country": e.location_country,
                "carrier_scac": e.carrier_scac,
                "references": json.loads(e.references_json or "[]"),
                "is_duplicate": e.is_duplicate,
                "is_valid": e.is_valid,
                "validation_errors": json.loads(e.validation_errors_json or "[]"),
            }
        )
    return out


@app.get("/shipments")
def list_shipments(limit: int = 50, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    limit = max(1, min(limit, 500))
    stmt = select(Shipment).order_by(Shipment.updated_at.desc())
    if sender != "ADMIN":
        stmt = stmt.where(Shipment.carrier_scac == sender)
    stmt = stmt.limit(limit)
    rows = session.exec(stmt).all()
    out: List[Dict[str, Any]] = []
    for s in rows:
        out.append(
            {
                "id": s.id,
                "shipment_ref": s.shipment_ref,
                "carrier_scac": s.carrier_scac,
                "status_code": s.status_code,
                "status_reason": s.status_reason,
                "status_event_time": s.status_event_time.isoformat() if s.status_event_time else None,
                "location_city": s.location_city,
                "location_state": s.location_state,
                "location_postal_code": s.location_postal_code,
                "location_country": s.location_country,
                "first_seen_at": s.first_seen_at.isoformat(),
                "updated_at": s.updated_at.isoformat(),
                "event_count": s.event_count,
            }
        )
    return out


@app.get("/shipments/{shipment_ref}")
def get_shipment(shipment_ref: str, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> Dict[str, Any]:
    shipment = _require_shipment_access(shipment_ref, sender, session)
    return {
        "id": shipment.id,
        "shipment_ref": shipment.shipment_ref,
        "carrier_scac": shipment.carrier_scac,
        "status_code": shipment.status_code,
        "status_reason": shipment.status_reason,
        "status_event_time": shipment.status_event_time.isoformat() if shipment.status_event_time else None,
        "location_city": shipment.location_city,
        "location_state": shipment.location_state,
        "location_postal_code": shipment.location_postal_code,
        "location_country": shipment.location_country,
        "first_seen_at": shipment.first_seen_at.isoformat(),
        "updated_at": shipment.updated_at.isoformat(),
        "event_count": shipment.event_count,
    }


@app.get("/shipments/{shipment_ref}/events")
def get_shipment_events(shipment_ref: str, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    _require_shipment_access(shipment_ref, sender, session)
    stmt = (
        select(CanonicalShipmentEvent)
        .where(CanonicalShipmentEvent.shipment_ref == shipment_ref)
        .order_by(CanonicalShipmentEvent.event_time.asc())
    )
    rows = session.exec(stmt).all()
    if not rows:
        raise HTTPException(status_code=404, detail="No events found for shipment")
    return [
        {
            "id": e.id,
            "shipment_ref": e.shipment_ref,
            "event_type": e.event_type,
            "status_code": e.status_code,
            "status_reason": e.status_reason,
            "event_time": e.event_time.isoformat() if e.event_time else None,
            "location_city": e.location_city,
            "location_state": e.location_state,
            "location_postal_code": e.location_postal_code,
            "location_country": e.location_country,
            "carrier_scac": e.carrier_scac,
            "interchange_control_number": e.interchange_control_number,
            "group_control_number": e.group_control_number,
            "transaction_set_control_number": e.transaction_set_control_number,
            "references": json.loads(e.references_json or "[]"),
            "evidence_raw_event_id": e.evidence_raw_event_id,
        }
        for e in rows
    ]


@app.get("/shipments/{shipment_ref}/exceptions")
def get_shipment_exceptions(shipment_ref: str, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    _require_shipment_access(shipment_ref, sender, session)
    stmt = (
        select(ShipmentException)
        .where(ShipmentException.shipment_ref == shipment_ref)
        .order_by(ShipmentException.opened_at.asc())
    )
    rows = session.exec(stmt).all()
    return [
        {
            "id": f"ex_{e.id:03d}",
            "type": e.type,
            "severity": e.severity,
            "opened_at": e.opened_at.isoformat(),
            "closed_at": e.closed_at.isoformat() if e.closed_at else None,
            "evidence": json.loads(e.evidence_json or "[]"),
        }
        for e in rows
    ]


# -----------------------------------------------------------------------
# Plan / ETA / Document endpoints
# -----------------------------------------------------------------------


class CreatePlanRequest(BaseModel):
    pickup_earliest: Optional[datetime] = None
    pickup_latest: Optional[datetime] = None
    delivery_appointment: Optional[datetime] = None
    initial_eta: Optional[datetime] = None
    required_documents: List[str] = Field(default_factory=list)


@app.post("/shipments/{shipment_ref}/plan", status_code=201)
def create_plan(
    shipment_ref: str,
    req: CreatePlanRequest,
    session: Session = Depends(get_session),
    sender: str = Depends(get_current_sender),
) -> Dict[str, Any]:
    existing = session.exec(
        select(ShipmentPlan).where(ShipmentPlan.shipment_ref == shipment_ref).limit(1)
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="Plan already exists for this shipment")

    plan = ShipmentPlan(
        shipment_ref=shipment_ref,
        pickup_earliest=req.pickup_earliest,
        pickup_latest=req.pickup_latest,
        delivery_appointment=req.delivery_appointment,
        initial_eta=req.initial_eta,
        required_documents_json=json.dumps(req.required_documents),
    )
    session.add(plan)

    for doc_type in req.required_documents:
        doc = ShipmentDocument(
            shipment_ref=shipment_ref,
            type=doc_type,
            status="required",
        )
        session.add(doc)

    session.commit()
    session.refresh(plan)
    return {
        "id": plan.id,
        "shipment_ref": plan.shipment_ref,
        "pickup_earliest": plan.pickup_earliest.isoformat() if plan.pickup_earliest else None,
        "pickup_latest": plan.pickup_latest.isoformat() if plan.pickup_latest else None,
        "delivery_appointment": plan.delivery_appointment.isoformat() if plan.delivery_appointment else None,
        "initial_eta": plan.initial_eta.isoformat() if plan.initial_eta else None,
        "required_documents": req.required_documents,
    }


@app.get("/shipments/{shipment_ref}/plan")
def get_plan(shipment_ref: str, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> Dict[str, Any]:
    _require_shipment_access(shipment_ref, sender, session)
    plan = session.exec(
        select(ShipmentPlan).where(ShipmentPlan.shipment_ref == shipment_ref).limit(1)
    ).first()
    if not plan:
        raise HTTPException(status_code=404, detail="No plan found for this shipment")
    return {
        "id": plan.id,
        "shipment_ref": plan.shipment_ref,
        "pickup_earliest": plan.pickup_earliest.isoformat() if plan.pickup_earliest else None,
        "pickup_latest": plan.pickup_latest.isoformat() if plan.pickup_latest else None,
        "delivery_appointment": plan.delivery_appointment.isoformat() if plan.delivery_appointment else None,
        "initial_eta": plan.initial_eta.isoformat() if plan.initial_eta else None,
        "required_documents": json.loads(plan.required_documents_json or "[]"),
    }


class PostETARequest(BaseModel):
    eta: datetime
    source: str = "carrier_update"


@app.post("/shipments/{shipment_ref}/eta", status_code=201)
def post_eta(
    shipment_ref: str,
    req: PostETARequest,
    session: Session = Depends(get_session),
    sender: str = Depends(get_current_sender),
) -> Dict[str, Any]:
    eta = ShipmentETA(
        shipment_ref=shipment_ref,
        eta=req.eta,
        source=req.source,
    )
    session.add(eta)
    session.commit()
    session.refresh(eta)

    # Evaluate ETA drift rule
    check_eta_drift(session, shipment_ref, req.eta, eta.id)

    return {
        "id": eta.id,
        "shipment_ref": eta.shipment_ref,
        "eta": eta.eta.isoformat(),
        "source": eta.source,
    }


@app.get("/shipments/{shipment_ref}/eta")
def list_etas(shipment_ref: str, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    _require_shipment_access(shipment_ref, sender, session)
    rows = session.exec(
        select(ShipmentETA)
        .where(ShipmentETA.shipment_ref == shipment_ref)
        .order_by(ShipmentETA.created_at.asc())
    ).all()
    return [
        {
            "id": e.id,
            "shipment_ref": e.shipment_ref,
            "eta": e.eta.isoformat(),
            "source": e.source,
            "created_at": e.created_at.isoformat(),
        }
        for e in rows
    ]


class ReceiveDocumentRequest(BaseModel):
    type: str
    received_at: Optional[datetime] = None


@app.post("/shipments/{shipment_ref}/documents", status_code=201)
def receive_document(
    shipment_ref: str,
    req: ReceiveDocumentRequest,
    session: Session = Depends(get_session),
    sender: str = Depends(get_current_sender),
) -> Dict[str, Any]:
    shipment = _require_shipment_access(shipment_ref, sender, session)
    received_at = req.received_at or datetime.utcnow()

    # Update or create the document record
    doc = session.exec(
        select(ShipmentDocument)
        .where(ShipmentDocument.shipment_ref == shipment_ref)
        .where(ShipmentDocument.type == req.type)
        .limit(1)
    ).first()
    if doc:
        doc.status = "received"
        doc.received_at = received_at
        doc.received_by = sender
    else:
        doc = ShipmentDocument(
            shipment_ref=shipment_ref,
            type=req.type,
            status="received",
            received_at=received_at,
            received_by=sender,
        )
    session.add(doc)
    session.commit()
    session.refresh(doc)

    # Push a DOCUMENT_RECEIVED event through the full pipeline so it appears
    # in the event log and can be inspected just like any EDI-sourced event.
    refs = [{"qualifier": "DOC_TYPE", "value": req.type},
            {"qualifier": "RECEIVED_BY", "value": sender}]
    payload_obj = {"shipment_ref": shipment_ref, "doc_type": req.type,
                   "received_by": sender, "received_at": received_at.isoformat()}
    payload_json = _canonical_json(payload_obj)
    raw = RawInboundEvent(
        source="document_receipt",
        shipment_ref=shipment_ref,
        content_hash=_sha256(payload_json),
        idempotency_key=None,
        payload_json=payload_json,
        parse_status="ok",
        schema_version="214-lite-v1",
    )
    session.add(raw)
    session.commit()
    session.refresh(raw)

    canonical = CanonicalShipmentEvent(
        shipment_ref=shipment_ref,
        event_type="DOCUMENT_RECEIVED",
        status_code="DOCUMENT_RECEIVED",
        status_reason=req.type,
        event_time=received_at,
        carrier_scac=shipment.carrier_scac,
        references_json=_canonical_json(refs),
        evidence_raw_event_id=raw.id,
    )
    session.add(canonical)
    session.commit()
    session.refresh(canonical)
    sanitize_and_project(session, canonical)

    close_document_exceptions_if_resolved(session, shipment_ref)

    return {
        "id": doc.id,
        "shipment_ref": doc.shipment_ref,
        "type": doc.type,
        "status": doc.status,
        "received_at": doc.received_at.isoformat() if doc.received_at else None,
        "received_by": doc.received_by,
    }


@app.get("/shipments/{shipment_ref}/documents")
def list_documents(shipment_ref: str, session: Session = Depends(get_session), sender: str = Depends(get_current_sender)) -> List[Dict[str, Any]]:
    _require_shipment_access(shipment_ref, sender, session)
    rows = session.exec(
        select(ShipmentDocument)
        .where(ShipmentDocument.shipment_ref == shipment_ref)
        .order_by(ShipmentDocument.created_at.asc())
    ).all()
    return [
        {
            "id": d.id,
            "shipment_ref": d.shipment_ref,
            "type": d.type,
            "status": d.status,
            "received_at": d.received_at.isoformat() if d.received_at else None,
            "received_by": d.received_by,
        }
        for d in rows
    ]


# -----------------------------------------------------------------------
# Action log
# -----------------------------------------------------------------------


class CreateActionLogRequest(BaseModel):
    action: str = Field(..., description="Short label, e.g. CALLED_CARRIER, UPDATED_ETA, SENT_EMAIL")
    comments: Optional[str] = Field(default=None, description="Free-text notes about what was done")
    taken_at: Optional[datetime] = Field(default=None, description="When the action was taken (defaults to now)")


@app.post("/shipments/{shipment_ref}/action-log", status_code=201)
def create_action_log(
    shipment_ref: str,
    req: CreateActionLogRequest,
    session: Session = Depends(get_session),
    sender: str = Depends(get_current_sender),
) -> Dict[str, Any]:
    _require_shipment_access(shipment_ref, sender, session)
    entry = ActionLog(
        shipment_ref=shipment_ref,
        actor=sender,
        action=req.action,
        taken_at=req.taken_at or datetime.utcnow(),
        comments=req.comments,
    )
    session.add(entry)
    session.commit()
    session.refresh(entry)
    return {
        "id": entry.id,
        "shipment_ref": entry.shipment_ref,
        "actor": entry.actor,
        "action": entry.action,
        "taken_at": entry.taken_at.isoformat(),
        "comments": entry.comments,
        "created_at": entry.created_at.isoformat(),
    }


@app.get("/shipments/{shipment_ref}/action-log")
def list_action_log(
    shipment_ref: str,
    session: Session = Depends(get_session),
    sender: str = Depends(get_current_sender),
) -> List[Dict[str, Any]]:
    _require_shipment_access(shipment_ref, sender, session)
    rows = session.exec(
        select(ActionLog)
        .where(ActionLog.shipment_ref == shipment_ref)
        .order_by(ActionLog.taken_at.asc())
    ).all()
    return [
        {
            "id": e.id,
            "shipment_ref": e.shipment_ref,
            "actor": e.actor,
            "action": e.action,
            "taken_at": e.taken_at.isoformat(),
            "comments": e.comments,
            "created_at": e.created_at.isoformat(),
        }
        for e in rows
    ]


# -----------------------------------------------------------------------
# AI Copilot
# -----------------------------------------------------------------------


class CopilotRequest(BaseModel):
    question: str = Field(..., description="Free-form question about your shipments")


@app.post("/copilot")
def copilot_chat(
    req: CopilotRequest,
    session: Session = Depends(get_session),
    sender: str = Depends(get_current_sender),
) -> Dict[str, Any]:
    """Ask the AI copilot a free-form question. The LLM can query shipments
    on the user's behalf; access is scoped to the caller's sender code."""
    answer = ask_ollama_with_tools(req.question, session, sender)
    return {
        "question": req.question,
        "answer": answer,
        "model": settings.ollama_model,
        "generated_at": datetime.utcnow().isoformat(),
    }


@app.get("/shipments/{shipment_ref}/copilot")
def shipment_copilot(
    shipment_ref: str,
    session: Session = Depends(get_session),
    sender: str = Depends(get_current_sender),
) -> Dict[str, Any]:
    """Request an AI-generated summary of the shipment from the Ollama server."""
    _require_shipment_access(shipment_ref, sender, session)
    context = gather_shipment_context(session, shipment_ref)
    summary = ask_ollama(context)
    return {
        "shipment_ref": shipment_ref,
        "summary": summary,
        "model": settings.ollama_model,
        "generated_at": datetime.utcnow().isoformat(),
    }
