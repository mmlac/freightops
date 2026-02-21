from __future__ import annotations

from datetime import datetime
from typing import Optional, Dict, Any
from sqlmodel import SQLModel, Field
import json


class RawInboundEvent(SQLModel, table=True):
    """
    Immutable append-only log of inbound messages.
    Store duplicates/out-of-order deliveries exactly as received.
    """
    id: Optional[int] = Field(default=None, primary_key=True)

    received_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    source: str = Field(index=True, description="e.g. edi214_raw, edi214_parsed, api_partner_x")

    # Shipment correlation (best-effort)
    shipment_ref: Optional[str] = Field(default=None, index=True)

    # Payload + metadata
    content_hash: str = Field(index=True, description="sha256 of canonical content")
    idempotency_key: Optional[str] = Field(default=None, index=True)

    # Store raw and/or parsed payload as JSON string
    payload_json: str = Field(description="JSON-serialized payload (raw or parsed)")

    parse_status: str = Field(default="ok", index=True)
    schema_version: str = Field(default="214-lite-v1")

    def payload(self) -> Dict[str, Any]:
        return json.loads(self.payload_json)


class CanonicalShipmentEvent(SQLModel, table=True):
    """
    Normalized business event extracted from inbound messages — all fields
    elevated to first-class columns.
    """
    id: Optional[int] = Field(default=None, primary_key=True)

    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)

    shipment_ref: str = Field(index=True)
    event_type: str = Field(index=True, description="e.g. STATUS_UPDATE")
    status_code: str = Field(index=True, description="e.g. PICKED_UP, DELIVERED")
    status_reason: Optional[str] = Field(default=None, index=True)
    event_time: Optional[datetime] = Field(default=None, index=True)

    location_city: Optional[str] = None
    location_state: Optional[str] = None
    location_postal_code: Optional[str] = None
    location_country: Optional[str] = None

    carrier_scac: Optional[str] = Field(default=None, index=True)
    interchange_control_number: Optional[str] = None
    group_control_number: Optional[str] = None
    transaction_set_control_number: Optional[str] = None

    references_json: str = Field(default="[]", description="JSON array of {qualifier, value} references")

    evidence_raw_event_id: int = Field(index=True, description="Pointer to RawInboundEvent.id")


class SanitizedShipmentEvent(SQLModel, table=True):
    """
    Post-sanitization event: deduplicated, validated, and normalized.
    Invalid/duplicate events are flagged but never deleted.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    canonical_event_id: int = Field(index=True, description="FK to CanonicalShipmentEvent.id")

    shipment_ref: str = Field(index=True)
    event_type: str = Field(index=True)
    status_code: str = Field(index=True)
    status_reason: Optional[str] = None
    event_time: Optional[datetime] = Field(default=None, index=True)

    location_city: Optional[str] = None
    location_state: Optional[str] = None
    location_postal_code: Optional[str] = None
    location_country: Optional[str] = None

    carrier_scac: Optional[str] = Field(default=None, index=True)
    interchange_control_number: Optional[str] = None
    group_control_number: Optional[str] = None
    transaction_set_control_number: Optional[str] = None

    references_json: str = Field(default="[]")

    # Sanitization flags
    is_duplicate: bool = Field(default=False, index=True)
    is_valid: bool = Field(default=True, index=True)
    validation_errors_json: str = Field(default="[]", description="JSON list of error strings")


class Shipment(SQLModel, table=True):
    """
    Materialized current-state projection for each shipment.
    Updated by sanitization rules; status only advances forward.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    shipment_ref: str = Field(index=True, unique=True)

    carrier_scac: Optional[str] = Field(default=None, index=True)

    status_code: str = Field(index=True)
    status_reason: Optional[str] = None
    status_event_time: Optional[datetime] = Field(default=None, index=True)

    location_city: Optional[str] = None
    location_state: Optional[str] = None
    location_postal_code: Optional[str] = None
    location_country: Optional[str] = None

    first_seen_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    updated_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    last_sanitized_event_id: Optional[int] = Field(default=None, index=True)

    event_count: int = Field(default=0)


class ShipmentException(SQLModel, table=True):
    """
    Rules-engine output: an open or historic exception on a shipment.
    Multiple events can contribute evidence to the same exception.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    shipment_ref: str = Field(index=True)

    type: str = Field(index=True, description="e.g. DELIVERY_DELAY, DELIVERY_ATTEMPT_FAILED")
    severity: str = Field(description="high | medium | low")

    opened_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    closed_at: Optional[datetime] = Field(default=None, index=True)

    # JSON array of {canonical_event_id: N} objects
    evidence_json: str = Field(default="[]")


class ShipmentPlan(SQLModel, table=True):
    """
    Planning data for a shipment: pickup window, delivery appointment,
    initial ETA, and required documents.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    shipment_ref: str = Field(index=True, unique=True)

    pickup_earliest: Optional[datetime] = None
    pickup_latest: Optional[datetime] = None
    delivery_appointment: Optional[datetime] = None
    initial_eta: Optional[datetime] = None

    required_documents_json: str = Field(default="[]", description="JSON array of document types, e.g. [\"BOL\",\"POD\"]")


class ShipmentETA(SQLModel, table=True):
    """
    ETA history for a shipment.  Each carrier update or system recalculation
    appends a row so drift can be measured against the plan's initial_eta.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    shipment_ref: str = Field(index=True)

    eta: datetime
    source: str = Field(default="carrier_update", description="initial | carrier_update | system")


class ActionLog(SQLModel, table=True):
    """
    Immutable audit trail of actions taken by human operators.
    The actor is captured from the JWT at write time and cannot be changed.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)

    shipment_ref: str = Field(index=True)
    actor: str = Field(index=True, description="Sender code from JWT, e.g. GLBX")
    action: str = Field(index=True, description="Short label, e.g. CALLED_CARRIER")
    taken_at: datetime = Field(default_factory=datetime.utcnow, index=True,
                               description="When the action was actually performed (user-supplied or server now)")
    comments: Optional[str] = Field(default=None, description="Free-text notes")


class ShipmentDocument(SQLModel, table=True):
    """
    Tracks required and received documents for a shipment (BOL, POD, etc.).
    Created as status='required' from the plan; updated to 'received' on receipt.
    """
    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    shipment_ref: str = Field(index=True)

    type: str = Field(index=True, description="BOL | POD")
    status: str = Field(default="required", index=True, description="required | received")
    received_at: Optional[datetime] = None
    received_by: Optional[str] = Field(default=None, index=True, description="Sender code of the user who marked it received")
