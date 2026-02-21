from __future__ import annotations

from datetime import datetime
from typing import List, Optional
from pydantic import BaseModel, Field


class EDI214Party(BaseModel):
    qualifier: str = Field(..., description="N1 qualifier, e.g. SH (Shipper), CN (Consignee)")
    name: Optional[str] = None
    id_code_qualifier: Optional[str] = None
    id_code: Optional[str] = None


class EDI214Location(BaseModel):
    city: Optional[str] = None
    state: Optional[str] = None
    postal_code: Optional[str] = None
    country: Optional[str] = None


class EDI214ReferenceNumber(BaseModel):
    qualifier: str = Field(..., description="Reference qualifier, e.g. BM (Bill of Lading), CN (Carrier's ref)")
    value: str


class EDI214Status(BaseModel):
    status_code: str = Field(..., description="Status code (internal mapped), e.g. IN_TRANSIT, DELIVERED")
    status_reason: Optional[str] = None
    status_event_time: Optional[datetime] = Field(
        default=None, description="Event timestamp from the message (AT7/AT8 equivalent)"
    )
    location: Optional[EDI214Location] = None


class EDI214Stop(BaseModel):
    stop_sequence: Optional[int] = Field(default=None, description="Stop number (pickup=1, delivery=2, etc.)")
    stop_type: Optional[str] = Field(default=None, description="PICKUP / DELIVERY / INTERMEDIATE")
    location: Optional[EDI214Location] = None
    earliest: Optional[datetime] = None
    latest: Optional[datetime] = None


class EDI214Header(BaseModel):
    transaction_set_control_number: Optional[str] = Field(default=None, description="ST02")
    carrier_scac: Optional[str] = Field(default=None, description="B10 carrier SCAC")
    shipment_ref: Optional[str] = Field(default=None, description="Best-effort shipment identifier, e.g. PRO/BOL")
    references: List[EDI214ReferenceNumber] = Field(default_factory=list)


class EDI214Message(BaseModel):
    """
    EDI 214 (lite) parsed representation.
    This is NOT a full X12 model, it’s the subset needed for ops timeline + status updates.
    """
    interchange_control_number: Optional[str] = None  # ISA13
    group_control_number: Optional[str] = None        # GS06
    header: EDI214Header
    parties: List[EDI214Party] = Field(default_factory=list)
    status: EDI214Status
    stops: List[EDI214Stop] = Field(default_factory=list)
    raw_segments: Optional[List[str]] = Field(default=None, description="Optional list of raw segment strings")
