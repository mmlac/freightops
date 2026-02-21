from __future__ import annotations

import re
from datetime import datetime
from typing import Optional, List

from .schemas_214 import (
    EDI214Message,
    EDI214Header,
    EDI214Status,
    EDI214Location,
    EDI214ReferenceNumber,
)

# NOTE: This is a minimal helper that can extract a few useful fields from raw EDI 214 text.
# It does NOT attempt to be a compliant X12 parser.
# In a real system you would use a robust X12 parser library or vendor mapping.


def _split_segments(edi_text: str) -> List[str]:
    # Most X12 uses ~ as segment terminator, but it can vary.
    # We'll try to detect a terminator by looking at ISA segment (position 106 in fixed ISA).
    edi_text = edi_text.strip()
    if not edi_text:
        return []
    # naive split by ~ first, fallback to newline
    segs = [s.strip() for s in edi_text.split("~") if s.strip()]
    if len(segs) <= 1:
        segs = [s.strip() for s in edi_text.splitlines() if s.strip()]
    return segs


def _parse_dt(dt_str: str) -> Optional[datetime]:
    # Common formats in EDI: CCYYMMDD and HHMM
    # Here: accept ISO, CCYYMMDD, or CCYYMMDDHHMM.
    if not dt_str:
        return None
    dt_str = dt_str.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y%m%d", "%Y%m%d%H%M"):
        try:
            return datetime.strptime(dt_str, fmt)
        except ValueError:
            pass
    return None


def parse_edi214_raw(edi_text: str) -> EDI214Message:
    segs = _split_segments(edi_text)

    isa13 = None
    gs06 = None
    st02 = None
    scac = None
    shipment_ref = None

    # We'll attempt to extract:
    # - ISA13 (interchange control)
    # - GS06 (group control)
    # - ST02 (transaction set control)
    # - B10*...*SCAC
    # - One reference number from L11 (e.g. BM/BOL)
    # - Status code/time from AT7/AT8-ish
    # - Location from MS1 (city/state/postal/country) when present

    location = EDI214Location()
    references: List[EDI214ReferenceNumber] = []

    status_code = "UNKNOWN"
    status_reason = None
    status_time = None

    for seg in segs:
        parts = seg.split("*")
        tag = parts[0] if parts else ""

        if tag == "ISA" and len(parts) > 13:
            isa13 = parts[13].strip()
        elif tag == "GS" and len(parts) > 6:
            gs06 = parts[6].strip()
        elif tag == "ST" and len(parts) > 2:
            st02 = parts[2].strip()
        elif tag == "B10":
            # B10*reference*SCAC (varies; often SCAC in element 3)
            if len(parts) >= 3:
                shipment_ref = shipment_ref or (parts[1].strip() or None)
                scac = parts[2].strip() or scac
        elif tag == "L11" and len(parts) >= 3:
            # L11*ref*qual
            ref = parts[1].strip()
            qual = parts[2].strip()
            if ref and qual:
                references.append(EDI214ReferenceNumber(qualifier=qual, value=ref))
                # choose shipment_ref if not set
                shipment_ref = shipment_ref or ref
        elif tag == "AT7":
            # AT7*status_code*reason_code*...*date*time (varies)
            # We'll capture parts[1] as raw status and map lightly.
            raw = parts[1].strip() if len(parts) > 1 else ""
            reason = parts[2].strip() if len(parts) > 2 else None
            date = parts[5].strip() if len(parts) > 5 else ""
            time = parts[6].strip() if len(parts) > 6 else ""
            # naive mapping to internal
            status_code = map_at7_to_internal(raw) if raw else status_code
            status_reason = reason or status_reason
            if date and time:
                status_time = _parse_dt(date + time)
            elif date:
                status_time = _parse_dt(date)
        elif tag == "MS1":
            # MS1*city*state*postal*country
            if len(parts) > 1:
                location.city = parts[1].strip() or location.city
            if len(parts) > 2:
                location.state = parts[2].strip() or location.state
            if len(parts) > 3:
                location.postal_code = parts[3].strip() or location.postal_code
            if len(parts) > 4:
                location.country = parts[4].strip() or location.country

    header = EDI214Header(
        transaction_set_control_number=st02,
        carrier_scac=scac,
        shipment_ref=shipment_ref,
        references=references,
    )

    status = EDI214Status(
        status_code=status_code,
        status_reason=status_reason,
        status_event_time=status_time,
        location=location if any([location.city, location.state, location.postal_code, location.country]) else None,
    )

    return EDI214Message(
        interchange_control_number=isa13,
        group_control_number=gs06,
        header=header,
        status=status,
        raw_segments=segs,
    )


def map_at7_to_internal(at7_code: str) -> str:
    # Minimal mapping; extend as needed.
    c = (at7_code or "").upper()
    mapping = {
        "X1": "PICKED_UP",
        "AF": "DELIVERED",
        "D1": "DEPARTED",
        "X3": "ARRIVED",
        "XB": "DELAYED",
        "AG": "DELIVERY_ATTEMPTED",
        "X6": "EN_ROUTE",
    }
    return mapping.get(c, f"AT7_{c}" if c else "UNKNOWN")
