"""
Sanitization layer: deduplication, validation, normalization, and shipment
projection with forward-only status updates.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import List, Optional

from sqlmodel import Session, select

from .models import CanonicalShipmentEvent, SanitizedShipmentEvent, Shipment
from .exceptions import apply_exception_rules

# ---------------------------------------------------------------------------
# Status ordering — higher number = logically later in a shipment lifecycle.
# An event can only advance the shipment status, never regress it.
# ---------------------------------------------------------------------------

STATUS_ORDER: dict[str, int] = {
    "PICKED_UP": 10,
    "DEPARTED": 20,
    "EN_ROUTE": 30,
    "DELAYED": 25,              # informational; doesn't advance past EN_ROUTE
    "ARRIVED": 40,
    "DELIVERY_ATTEMPTED": 45,   # informational; doesn't advance past ARRIVED
    "DELIVERED": 50,
    "DOCUMENT_RECEIVED": 0,     # informational only; never advances shipment status
}

# Unmapped / AT7_* codes get order 0 so they never override a known status.
_DEFAULT_ORDER = 0

# ---------------------------------------------------------------------------
# SCAC normalization
# ---------------------------------------------------------------------------

_SCAC_RE = re.compile(r"^[A-Z0-9]{2,4}$")


def normalize_scac(scac: Optional[str]) -> Optional[str]:
    if not scac:
        return None
    return scac.strip().upper()


# ---------------------------------------------------------------------------
# Reference qualifier normalization
# ---------------------------------------------------------------------------

REFERENCE_QUALIFIER_MAP: dict[str, str] = {
    "BM": "BOL",
    "BN": "BOL",
    "CN": "CARRIER_REF",
    "CR": "CARRIER_REF",
    "PO": "PURCHASE_ORDER",
    "SI": "SHIPPER_REF",
    "QN": "CARRIER_PRO",
}


def normalize_reference_qualifier(qualifier: str) -> str:
    return REFERENCE_QUALIFIER_MAP.get(qualifier.strip().upper(), qualifier.strip().upper())


def normalize_references(refs_json: str) -> str:
    """Normalize qualifier codes in a JSON references array."""
    refs = json.loads(refs_json or "[]")
    for ref in refs:
        if "qualifier" in ref:
            ref["qualifier"] = normalize_reference_qualifier(ref["qualifier"])
    return json.dumps(refs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_event(ev: CanonicalShipmentEvent) -> List[str]:
    """Return a list of validation error strings (empty = valid)."""
    errors: List[str] = []

    if not ev.shipment_ref or not ev.shipment_ref.strip():
        errors.append("missing_shipment_ref")

    if not ev.status_code or not ev.status_code.strip():
        errors.append("missing_status_code")
    elif ev.status_code not in STATUS_ORDER and not ev.status_code.startswith("AT7_"):
        errors.append(f"unknown_status_code:{ev.status_code}")

    if ev.event_time is None:
        errors.append("missing_event_time")

    if ev.carrier_scac:
        normalized = ev.carrier_scac.strip().upper()
        if not _SCAC_RE.match(normalized):
            errors.append(f"invalid_scac_format:{ev.carrier_scac}")

    return errors


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------


def is_duplicate(session: Session, ev: CanonicalShipmentEvent) -> bool:
    """
    Check for an existing sanitized event with the same shipment_ref,
    status_code, and event_time (exact match).  This catches true content
    duplicates delivered via EDI VAN retransmission.
    """
    stmt = (
        select(SanitizedShipmentEvent)
        .where(SanitizedShipmentEvent.shipment_ref == ev.shipment_ref)
        .where(SanitizedShipmentEvent.status_code == ev.status_code)
        .where(SanitizedShipmentEvent.event_time == ev.event_time)
        .where(SanitizedShipmentEvent.is_duplicate == False)  # noqa: E712
        .limit(1)
    )
    return session.exec(stmt).first() is not None


# ---------------------------------------------------------------------------
# Pipeline: canonical → sanitized + shipment projection
# ---------------------------------------------------------------------------


def _canonical_json(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sanitize_and_project(session: Session, canonical: CanonicalShipmentEvent) -> SanitizedShipmentEvent:
    """
    Run the full sanitization pipeline on a canonical event:
    1. Normalize SCAC and reference qualifiers
    2. Validate
    3. Deduplicate
    4. Persist SanitizedShipmentEvent
    5. Update Shipment projection (forward-only)

    Returns the persisted SanitizedShipmentEvent.
    """

    # --- Normalize ---
    norm_scac = normalize_scac(canonical.carrier_scac)
    norm_refs = normalize_references(canonical.references_json)

    # --- Validate ---
    errors = validate_event(canonical)

    # --- Deduplicate ---
    dup = is_duplicate(session, canonical)

    sanitized = SanitizedShipmentEvent(
        canonical_event_id=canonical.id,
        shipment_ref=canonical.shipment_ref,
        event_type=canonical.event_type,
        status_code=canonical.status_code,
        status_reason=canonical.status_reason,
        event_time=canonical.event_time,
        location_city=canonical.location_city,
        location_state=canonical.location_state,
        location_postal_code=canonical.location_postal_code,
        location_country=canonical.location_country,
        carrier_scac=norm_scac,
        interchange_control_number=canonical.interchange_control_number,
        group_control_number=canonical.group_control_number,
        transaction_set_control_number=canonical.transaction_set_control_number,
        references_json=norm_refs,
        is_duplicate=dup,
        is_valid=len(errors) == 0,
        validation_errors_json=_canonical_json(errors),
    )
    session.add(sanitized)
    session.commit()
    session.refresh(sanitized)

    # --- Shipment projection + exception rules ---
    if sanitized.is_valid and not sanitized.is_duplicate:
        _update_shipment_projection(session, sanitized)
        apply_exception_rules(session, sanitized)

    return sanitized


# ---------------------------------------------------------------------------
# Shipment projection — forward-only status updates
# ---------------------------------------------------------------------------


def _status_rank(code: str) -> int:
    return STATUS_ORDER.get(code, _DEFAULT_ORDER)


def _update_shipment_projection(session: Session, ev: SanitizedShipmentEvent) -> None:
    """
    Create or update the Shipment record.

    Rules:
    1. A late-arriving event (earlier event_time) cannot override the current
       status.
    2. An event with a logically earlier status code (e.g. EN_ROUTE) cannot
       override a logically later one (e.g. DELIVERED).
    Both conditions must be met to advance the status.
    """
    shipment = session.exec(
        select(Shipment).where(Shipment.shipment_ref == ev.shipment_ref)
    ).first()

    now = datetime.utcnow()

    if shipment is None:
        shipment = Shipment(
            shipment_ref=ev.shipment_ref,
            carrier_scac=ev.carrier_scac,
            status_code=ev.status_code,
            status_reason=ev.status_reason,
            status_event_time=ev.event_time,
            location_city=ev.location_city,
            location_state=ev.location_state,
            location_postal_code=ev.location_postal_code,
            location_country=ev.location_country,
            first_seen_at=now,
            updated_at=now,
            last_sanitized_event_id=ev.id,
            event_count=1,
        )
        session.add(shipment)
        session.commit()
        session.refresh(shipment)
        return

    # Always count the event
    shipment.event_count += 1
    shipment.updated_at = now

    # Populate carrier if we didn't have one yet
    if ev.carrier_scac and not shipment.carrier_scac:
        shipment.carrier_scac = ev.carrier_scac

    # --- Forward-only status check ---
    new_rank = _status_rank(ev.status_code)
    cur_rank = _status_rank(shipment.status_code)

    time_ok = True
    if ev.event_time and shipment.status_event_time:
        time_ok = ev.event_time >= shipment.status_event_time

    status_ok = new_rank >= cur_rank

    if time_ok and status_ok:
        shipment.status_code = ev.status_code
        shipment.status_reason = ev.status_reason
        shipment.status_event_time = ev.event_time
        shipment.location_city = ev.location_city
        shipment.location_state = ev.location_state
        shipment.location_postal_code = ev.location_postal_code
        shipment.location_country = ev.location_country
        shipment.last_sanitized_event_id = ev.id

    session.add(shipment)
    session.commit()
    session.refresh(shipment)
