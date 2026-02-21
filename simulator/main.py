"""
FreightOps Shipment Simulator

Generates realistic EDI X12 214 shipment status events and POSTs them to the
FreightOps API.  Each simulated shipment completes within ~10 minutes of wall-
clock time; 30 % of shipments include EDI exception events (DELAYED /
DELIVERY_ATTEMPTED); 30 % have events delivered out of order.  Each of the
five planning-based rule violations is evaluated independently at 30 %,
so any given shipment may have zero, one, or several active violations.

Each shipment also posts planning data (plan, ETA, documents) so the rules
engine can evaluate conditions against the plan.

Event timestamps use SIM_LOGICAL_HOURS (default 24) so that logical time spans
a realistic transit duration even though wall-clock time is only ~10 minutes.

Usage:
    python -m simulator                          # default: http://localhost:8000
    python -m simulator --base-url http://host:port
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

import httpx

# ---------------------------------------------------------------------------
# Configuration (can be overridden with env vars)
# ---------------------------------------------------------------------------

SHIPMENT_DURATION_SECS = int(os.environ.get("SIM_DURATION_SECS", "600"))
TARGET_ACTIVE = int(os.environ.get("SIM_ACTIVE", "10"))
RAMP_INTERVAL_SECS = int(os.environ.get("SIM_RAMP_INTERVAL", "30"))
EXCEPTION_RATE = float(os.environ.get("SIM_EXCEPTION_RATE", "0.30"))
OUT_OF_ORDER_RATE = float(os.environ.get("SIM_OUT_OF_ORDER_RATE", "0.30"))
RULE_VIOLATION_RATE = float(os.environ.get("SIM_RULE_VIOLATION_RATE", "0.30"))

# Logical hours — event timestamps span this many hours even though wall-clock
# is only SHIPMENT_DURATION_SECS.  Keeps stall thresholds and ETA drift
# realistic.
SIM_LOGICAL_HOURS = int(os.environ.get("SIM_LOGICAL_HOURS", "24"))

# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------

CITIES: List[Tuple[str, str, str]] = [
    ("CHICAGO", "IL", "60601"),
    ("LOS ANGELES", "CA", "90001"),
    ("NEW YORK", "NY", "10001"),
    ("DALLAS", "TX", "75201"),
    ("ATLANTA", "GA", "30301"),
    ("SEATTLE", "WA", "98101"),
    ("DENVER", "CO", "80201"),
    ("MIAMI", "FL", "33101"),
    ("BOSTON", "MA", "02101"),
    ("PHOENIX", "AZ", "85001"),
    ("MEMPHIS", "TN", "38101"),
    ("COLUMBUS", "OH", "43201"),
    ("LOUISVILLE", "KY", "40201"),
    ("INDIANAPOLIS", "IN", "46201"),
    ("KANSAS CITY", "MO", "64101"),
]

CARRIER_SCACS = ["GLBX", "AFCG", "FSDX"]

# ---------------------------------------------------------------------------
# Event timeline templates
#
# Each entry is (fraction_of_duration, AT7_status_code).
# 6-event normal timelines keep max gap < 0.25 of total → < 6 h at 24 h
# logical scale, safely below the default 8 h stall threshold.
# ---------------------------------------------------------------------------

NORMAL_TIMELINES = [
    [(0.00, "X1"), (0.10, "D1"), (0.30, "X6"), (0.55, "X6"), (0.75, "X3"), (1.00, "AF")],
    [(0.00, "X1"), (0.12, "D1"), (0.32, "X6"), (0.52, "X6"), (0.72, "X3"), (1.00, "AF")],
    [(0.00, "X1"), (0.08, "D1"), (0.28, "X6"), (0.50, "X6"), (0.70, "X3"), (1.00, "AF")],
]

EXCEPTION_TIMELINES = [
    # Delay during transit
    [(0.00, "X1"), (0.12, "D1"), (0.25, "XB"), (0.40, "X6"), (0.60, "X6"), (0.78, "X3"), (1.00, "AF")],
    # Delivery attempted, then delivered
    [(0.00, "X1"), (0.10, "D1"), (0.28, "X6"), (0.48, "X6"), (0.65, "X3"), (0.82, "AG"), (1.00, "AF")],
    # Delay + delivery attempted
    [(0.00, "X1"), (0.10, "D1"), (0.22, "XB"), (0.38, "X6"), (0.55, "X3"), (0.72, "AG"), (1.00, "AF")],
    # Multiple delays
    [(0.00, "X1"), (0.10, "D1"), (0.22, "XB"), (0.38, "X6"), (0.52, "XB"), (0.68, "X3"), (1.00, "AF")],
]

# Which AT7 codes happen at origin / destination / in between
ORIGIN_CODES = {"X1", "D1"}
DESTINATION_CODES = {"X3", "AF", "AG"}

# Reason codes for exception status codes
EXCEPTION_REASONS = {
    "XB": ["A1", "B1", "HB"],   # weather, mechanical breakdown, traffic
    "AG": ["A3", "B6"],          # consignee unavailable, no access
}

AT7_LABELS = {
    "X1": "Picked up",
    "D1": "Departed",
    "X6": "En route",
    "X3": "Arrived",
    "AF": "Delivered",
    "XB": "Delayed",
    "AG": "Delivery attempted",
}

# Rule violation types the simulator can introduce
VIOLATION_TYPES = ["late_pickup", "appointment_missed", "stalled", "eta_drift", "doc_missing"]

# ---------------------------------------------------------------------------
# Control-number generator (monotonic across the process lifetime)
# ---------------------------------------------------------------------------

_control_seq = itertools.count(1)


def _next_ctrl(width: int = 9) -> str:
    return str(next(_control_seq)).zfill(width)


# ---------------------------------------------------------------------------
# EDI X12 214 message builder
# ---------------------------------------------------------------------------


def build_edi_message(
    *,
    shipment_ref: str,
    scac: str,
    bol: str,
    at7_code: str,
    reason_code: str,
    event_time: datetime,
    city: str,
    state: str,
    postal_code: str,
) -> str:
    """Build a minimal but structurally valid EDI X12 214 interchange."""
    isa_ctrl = _next_ctrl(9)
    gs_ctrl = _next_ctrl(9)
    st_ctrl = _next_ctrl(4)

    isa_date = event_time.strftime("%y%m%d")
    isa_time = event_time.strftime("%H%M")
    gs_date = event_time.strftime("%Y%m%d")

    segments = [
        f"ISA*00*          *00*          *ZZ*{scac:<15s}*ZZ*FREIGHTOPS     *{isa_date}*{isa_time}*U*00401*{isa_ctrl}*0*P*>",
        f"GS*QM*SIMULATOR*FREIGHTOPS*{gs_date}*{isa_time}*{gs_ctrl}*X*004010",
        f"ST*214*{st_ctrl}",
        f"B10*{shipment_ref}*{scac}*{scac}",
        f"L11*{bol}*BM",
        f"AT7*{at7_code}*{reason_code}***{gs_date}*{isa_time}",
        f"MS1*{city}*{state}*{postal_code}*US",
        f"SE*6*{st_ctrl}",
        f"GE*1*{gs_ctrl}",
        f"IEA*1*{isa_ctrl}",
    ]
    return "~".join(segments) + "~"


# ---------------------------------------------------------------------------
# Single-shipment lifecycle
# ---------------------------------------------------------------------------


def _pick_violations() -> list[str]:
    """Each violation type is independently active at RULE_VIOLATION_RATE.

    This ensures every type fires ~30 % of the time rather than a small
    fraction produced by gated sampling from the full list.
    """
    return [v for v in VIOLATION_TYPES if random.random() < RULE_VIOLATION_RATE]


def _logical_time(start: datetime, frac: float) -> datetime:
    """Convert a timeline fraction to a logical timestamp."""
    return start + timedelta(hours=frac * SIM_LOGICAL_HOURS)


async def _post_plan(
    client: httpx.AsyncClient,
    shipment_ref: str,
    plan: dict,
) -> None:
    try:
        r = await client.post(f"/shipments/{shipment_ref}/plan", json=plan)
        r.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"    [!] {shipment_ref} plan POST failed: {exc}")


async def _post_eta(
    client: httpx.AsyncClient,
    shipment_ref: str,
    eta_iso: str,
    source: str,
) -> None:
    try:
        r = await client.post(
            f"/shipments/{shipment_ref}/eta",
            json={"eta": eta_iso, "source": source},
        )
        r.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"    [!] {shipment_ref} ETA POST failed: {exc}")


async def _post_document(
    client: httpx.AsyncClient,
    shipment_ref: str,
    doc_type: str,
    received_at_iso: str,
) -> None:
    try:
        r = await client.post(
            f"/shipments/{shipment_ref}/documents",
            json={"type": doc_type, "received_at": received_at_iso},
        )
        r.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"    [!] {shipment_ref} document POST failed: {exc}")


async def run_shipment(client: httpx.AsyncClient, shipment_num: int) -> None:
    """Simulate one full shipment lifecycle (pickup → delivery)."""

    is_exception = random.random() < EXCEPTION_RATE
    is_out_of_order = random.random() < OUT_OF_ORDER_RATE
    # Each violation type is independently rolled — not gated on a single flag.
    violations = _pick_violations()

    # Pick timeline; for stalled violations, remove intermediate X6 events
    # to create a gap exceeding the stall threshold.
    timeline = list(random.choice(EXCEPTION_TIMELINES if is_exception else NORMAL_TIMELINES))

    if "stalled" in violations:
        timeline = [ev for ev in timeline if ev[1] != "X6"]

    # Pick origin, destination (and optional midpoint) cities
    origin, destination, *rest = random.sample(CITIES, k=3)
    midpoint = rest[0] if rest else origin

    scac = random.choice(CARRIER_SCACS)
    shipment_ref = f"SIM{shipment_num:06d}"
    bol = f"BOL{shipment_num:06d}"

    # Logical start time — event timestamps span SIM_LOGICAL_HOURS from here.
    start_logical = datetime.now(tz=timezone.utc)

    # Find key fractions for plan creation
    arrival_frac = next((f for f, c in timeline if c == "X3"), 0.75)
    delivery_frac = timeline[-1][0]  # 1.0
    pickup_frac = timeline[0][0]     # 0.0

    pickup_time = _logical_time(start_logical, pickup_frac)
    arrival_time = _logical_time(start_logical, arrival_frac)
    delivery_time = _logical_time(start_logical, delivery_frac)

    # ---- Build plan ----
    # Normal: generous windows.  Violations tighten/break them.
    pickup_earliest = pickup_time - timedelta(hours=2)
    pickup_latest = pickup_time + timedelta(hours=2)
    delivery_appointment = arrival_time + timedelta(hours=1)
    initial_eta = delivery_time

    if "late_pickup" in violations:
        # Window already closed before actual pickup → LATE_PICKUP fires
        pickup_latest = pickup_time - timedelta(hours=1)

    if "appointment_missed" in violations:
        # Appointment was well before the actual arrival → APPOINTMENT_MISSED fires
        delivery_appointment = arrival_time - timedelta(hours=2)

    if "eta_drift" in violations:
        # Optimistic initial ETA — mid-transit update will show drift > 20 %
        initial_eta = delivery_time - timedelta(hours=int(SIM_LOGICAL_HOURS * 0.30))

    plan_body = {
        "pickup_earliest": pickup_earliest.isoformat(),
        "pickup_latest": pickup_latest.isoformat(),
        "delivery_appointment": delivery_appointment.isoformat(),
        "initial_eta": initial_eta.isoformat(),
        "required_documents": ["BOL", "POD"],
    }

    # ---- POST plan before events ----
    await _post_plan(client, shipment_ref, plan_body)

    # Build stable event objects
    events = []
    for logical_pos, (frac, at7_code) in enumerate(timeline):
        if at7_code in ORIGIN_CODES:
            city, state, postal = origin
        elif at7_code in DESTINATION_CODES:
            city, state, postal = destination
        else:
            city, state, postal = midpoint
        reason = random.choice(EXCEPTION_REASONS[at7_code]) if at7_code in EXCEPTION_REASONS else ""
        events.append({
            "logical_pos": logical_pos,
            "send_frac": frac,
            "logical_frac": frac,
            "at7_code": at7_code,
            "city": city,
            "state": state,
            "postal": postal,
            "reason": reason,
            "ooo": False,
        })

    # Out-of-order: swap the send_frac of 1-2 pairs of interior events.
    if is_out_of_order and len(events) >= 4:
        interior = list(range(1, len(events) - 1))
        n_swaps = random.randint(1, min(2, len(interior) // 2))
        chosen = random.sample(interior, k=min(n_swaps * 2, len(interior)))
        chosen = chosen[: len(chosen) - len(chosen) % 2]
        for k in range(len(chosen) // 2):
            i, j = chosen[k * 2], chosen[k * 2 + 1]
            if events[i]["logical_frac"] > events[j]["logical_frac"]:
                i, j = j, i
            events[i]["send_frac"], events[j]["send_frac"] = (
                events[j]["send_frac"],
                events[i]["send_frac"],
            )
            events[i]["ooo"] = True
            events[j]["ooo"] = True

    # Sort by send_frac to build the actual posting schedule
    send_schedule = sorted(events, key=lambda e: e["send_frac"])

    tags = []
    if is_exception:
        tags.append("EXC")
    if is_out_of_order:
        tags.append("OOO")
    if violations:
        tags.append("RUL:" + ",".join(v[:3] for v in violations))
    tag = "+".join(tags) or "normal"
    print(
        f"  [{tag:>20}] Shipment #{shipment_num} ({shipment_ref})  "
        f"{origin[0]},{origin[1]} → {destination[0]},{destination[1]}  "
        f"({len(send_schedule)} events)"
    )

    start_wall = datetime.now(tz=timezone.utc)
    start_loop = asyncio.get_event_loop().time()

    # Track whether we've sent the mid-transit ETA update
    eta_update_sent = False
    mid_point_pos = len(send_schedule) // 2

    for send_pos, ev in enumerate(send_schedule):
        # Wait until this event's scheduled send time
        target_offset = ev["send_frac"] * SHIPMENT_DURATION_SECS
        elapsed = asyncio.get_event_loop().time() - start_loop
        delay = target_offset - elapsed
        if delay > 0:
            await asyncio.sleep(delay)

        # EDI timestamp = logical event time (SIM_LOGICAL_HOURS scale)
        logical_event_time = _logical_time(start_logical, ev["logical_frac"])

        edi_text = build_edi_message(
            shipment_ref=shipment_ref,
            scac=scac,
            bol=bol,
            at7_code=ev["at7_code"],
            reason_code=ev["reason"],
            event_time=logical_event_time,
            city=ev["city"],
            state=ev["state"],
            postal_code=ev["postal"],
        )

        label = AT7_LABELS.get(ev["at7_code"], ev["at7_code"])
        ooo_marker = " [OOO]" if ev["ooo"] else "      "
        try:
            resp = await client.post(
                "/events/edi214/raw",
                json={"source": "simulator", "edi_text": edi_text},
            )
            resp.raise_for_status()
            data = resp.json()
            print(
                f"           #{shipment_num} [{send_pos + 1}/{len(send_schedule)}]{ooo_marker} "
                f"{ev['at7_code']} {label:<20s} → {ev['city']},{ev['state']}  "
                f"(raw_id={data.get('raw_event_id')})"
            )
        except httpx.HTTPError as exc:
            print(
                f"    [!]    #{shipment_num} [{send_pos + 1}/{len(send_schedule)}]{ooo_marker} "
                f"{ev['at7_code']} {label:<20s} FAILED: {exc}"
            )

        # ---- Document: BOL at pickup ----
        if ev["at7_code"] == "X1":
            await _post_document(
                client, shipment_ref, "BOL", logical_event_time.isoformat(),
            )

        # ---- Mid-transit ETA update ----
        if not eta_update_sent and send_pos >= mid_point_pos:
            eta_update_sent = True
            if "eta_drift" in violations:
                # Realistic delivery time — much later than optimistic initial
                updated_eta = delivery_time + timedelta(hours=1)
            else:
                # Tiny adjustment — no drift
                updated_eta = delivery_time + timedelta(minutes=random.randint(-15, 15))
            await _post_eta(
                client, shipment_ref, updated_eta.isoformat(), "carrier_update",
            )

        # ---- Document: POD at delivery (skip for doc_missing violations) ----
        if ev["at7_code"] == "AF":
            if "doc_missing" not in violations:
                await _post_document(
                    client, shipment_ref, "POD", logical_event_time.isoformat(),
                )

    elapsed_min = (asyncio.get_event_loop().time() - start_loop) / 60
    print(f"  [  done ] Shipment #{shipment_num} completed in {elapsed_min:.1f} min")


# ---------------------------------------------------------------------------
# Orchestrator — keeps TARGET_ACTIVE shipments running at all times
# ---------------------------------------------------------------------------


async def orchestrate(base_url: str) -> None:
    print(f"FreightOps Simulator  →  {base_url}")
    print(
        f"  duration={SHIPMENT_DURATION_SECS}s  active={TARGET_ACTIVE}  "
        f"ramp={RAMP_INTERVAL_SECS}s  exception_rate={EXCEPTION_RATE:.0%}  "
        f"out_of_order_rate={OUT_OF_ORDER_RATE:.0%}  "
        f"rule_violation_rate={RULE_VIOLATION_RATE:.0%}  "
        f"logical_hours={SIM_LOGICAL_HOURS}"
    )
    print()

    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
        # Verify the API is reachable
        try:
            r = await client.get("/health")
            r.raise_for_status()
            print("API health check OK")
        except httpx.HTTPError as exc:
            print(f"ERROR: cannot reach API at {base_url}/health — {exc}", file=sys.stderr)
            sys.exit(1)

        # Authenticate as ADMIN
        try:
            r = await client.post("/auth/login", json={"sender": "ADMIN"})
            r.raise_for_status()
            token = r.json()["token"]
            client.headers["Authorization"] = f"Bearer {token}"
            print("Authenticated as ADMIN\n")
        except httpx.HTTPError as exc:
            print(f"ERROR: login failed — {exc}", file=sys.stderr)
            sys.exit(1)

        shipment_num = 0
        tasks: set[asyncio.Task] = set()

        async def _launch() -> None:
            nonlocal shipment_num
            shipment_num += 1
            num = shipment_num

            async def _safe() -> None:
                try:
                    await run_shipment(client, num)
                except Exception as exc:
                    print(f"  [!] Shipment #{num} crashed: {exc}", file=sys.stderr)

            t = asyncio.create_task(_safe())
            tasks.add(t)
            t.add_done_callback(tasks.discard)

        # --- Ramp-up phase ---
        for i in range(TARGET_ACTIVE):
            await _launch()
            print(f"  [ramp   ] {i + 1}/{TARGET_ACTIVE} shipments launched")
            if i < TARGET_ACTIVE - 1:
                await asyncio.sleep(RAMP_INTERVAL_SECS)

        print(f"\n  Ramp-up complete — maintaining {TARGET_ACTIVE} active shipments\n")

        # --- Steady state ---
        while True:
            while len(tasks) < TARGET_ACTIVE:
                await _launch()
            await asyncio.sleep(1)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description="FreightOps shipment simulator")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("FREIGHTOPS_API_URL", "http://localhost:8000"),
        help="Base URL of the FreightOps API (default: http://localhost:8000)",
    )
    args = parser.parse_args()

    try:
        asyncio.run(orchestrate(args.base_url))
    except KeyboardInterrupt:
        print("\nSimulator stopped.")
