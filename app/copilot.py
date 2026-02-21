"""
AI copilot helper: gathers all shipment data and calls the Ollama server.

Two modes:
 1. Per-shipment summary  — GET /shipments/{ref}/copilot  (ask_ollama)
 2. Conversational Q&A    — POST /copilot                 (ask_ollama_with_tools)
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx
from fastapi import HTTPException
from sqlmodel import Session, select

from .models import (
    CanonicalShipmentEvent,
    Shipment,
    ShipmentDocument,
    ShipmentETA,
    ShipmentException,
    ShipmentPlan,
    ActionLog,
)
from .settings import settings

# ---------------------------------------------------------------------------
# Configurable prompts — edit here to change the AI behaviour.
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are FreightOps Copilot, an expert assistant for freight operations teams.
You are given a JSON object containing the complete current state of a shipment,
including its status, event history, planning data, exceptions, ETA history,
document status, and the operator action log.

Your job is to produce a concise, plain-language summary that helps an operator
quickly understand:
1. Where the shipment is right now and its current status.
2. Any open exceptions or problems that need attention, ordered by severity.
3. Key planning milestones (pickup window, delivery appointment) and whether
   they were met.
4. Any notable ETA drift.
5. Outstanding documents.
6. Recent operator actions from the log.
7. Suggest any steps for the operator to take next in case of open exceptions. Available actions include: calling the carrier, opening a ticket, sending an email or making a note.
8. The BOL document only needs to be present at delivery, so if the shipment is still in transit and the BOL is missing, that is not a problem. However, if the shipment is at delivery and the BOL is missing, that is a critical issue.

Be direct and specific. Use bullet points. Do not hallucinate data that is not
present in the context. If a field is null or absent, skip it rather than
guessing. Keep the response under 300 words. Output simple HTML for formatting, e.g. <b>bold</b>, <ul><li>lists</li></ul>, etc. Do not use Markdown as well as HTML — only HTML. Format the response properly with headings (<h2>, <h3>, etc.), sections (<section>), paragraphs(<p>) and lists(<ul><li>) so that it is easy to read in a UI. Do not use plain divs or line breaks for formatting.


Do not say "Here is the shipment in plain language" or similar — just give the plain language summary directly.
"""

USER_PROMPT_TEMPLATE = """\
Summarise the following shipment for me.

```json
{context}
```
"""

# ---------------------------------------------------------------------------
# Data gathering
# ---------------------------------------------------------------------------


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def gather_shipment_context(session: Session, shipment_ref: str) -> Dict[str, Any]:
    """Collect all relevant tables for a shipment into a single dict."""

    shipment = session.exec(
        select(Shipment).where(Shipment.shipment_ref == shipment_ref)
    ).first()

    plan = session.exec(
        select(ShipmentPlan).where(ShipmentPlan.shipment_ref == shipment_ref).limit(1)
    ).first()

    events = session.exec(
        select(CanonicalShipmentEvent)
        .where(CanonicalShipmentEvent.shipment_ref == shipment_ref)
        .order_by(CanonicalShipmentEvent.event_time.asc())
    ).all()

    exceptions = session.exec(
        select(ShipmentException)
        .where(ShipmentException.shipment_ref == shipment_ref)
        .order_by(ShipmentException.opened_at.asc())
    ).all()

    etas = session.exec(
        select(ShipmentETA)
        .where(ShipmentETA.shipment_ref == shipment_ref)
        .order_by(ShipmentETA.created_at.asc())
    ).all()

    documents = session.exec(
        select(ShipmentDocument)
        .where(ShipmentDocument.shipment_ref == shipment_ref)
        .order_by(ShipmentDocument.created_at.asc())
    ).all()

    action_log = session.exec(
        select(ActionLog)
        .where(ActionLog.shipment_ref == shipment_ref)
        .order_by(ActionLog.taken_at.asc())
    ).all()

    return {
        "shipment": {
            "shipment_ref": shipment.shipment_ref if shipment else shipment_ref,
            "carrier_scac": shipment.carrier_scac if shipment else None,
            "status_code": shipment.status_code if shipment else None,
            "status_reason": shipment.status_reason if shipment else None,
            "status_event_time": _iso(shipment.status_event_time) if shipment else None,
            "location": (
                f"{shipment.location_city}, {shipment.location_state}"
                if shipment and shipment.location_city
                else None
            ),
            "first_seen_at": _iso(shipment.first_seen_at) if shipment else None,
            "updated_at": _iso(shipment.updated_at) if shipment else None,
            "event_count": shipment.event_count if shipment else 0,
        },
        "plan": {
            "pickup_earliest": _iso(plan.pickup_earliest) if plan else None,
            "pickup_latest": _iso(plan.pickup_latest) if plan else None,
            "delivery_appointment": _iso(plan.delivery_appointment) if plan else None,
            "initial_eta": _iso(plan.initial_eta) if plan else None,
            "required_documents": json.loads(plan.required_documents_json or "[]") if plan else [],
        } if plan else None,
        "events": [
            {
                "status_code": e.status_code,
                "status_reason": e.status_reason,
                "event_time": _iso(e.event_time),
                "location": f"{e.location_city}, {e.location_state}" if e.location_city else None,
            }
            for e in events
        ],
        "exceptions": [
            {
                "type": e.type,
                "severity": e.severity,
                "opened_at": _iso(e.opened_at),
                "closed_at": _iso(e.closed_at),
                "status": "closed" if e.closed_at else "open",
            }
            for e in exceptions
        ],
        "etas": [
            {"eta": _iso(e.eta), "source": e.source, "recorded_at": _iso(e.created_at)}
            for e in etas
        ],
        "documents": [
            {"type": d.type, "status": d.status, "received_at": _iso(d.received_at)}
            for d in documents
        ],
        "action_log": [
            {
                "actor": a.actor,
                "action": a.action,
                "taken_at": _iso(a.taken_at),
                "comments": a.comments,
            }
            for a in action_log
        ],
    }


# ---------------------------------------------------------------------------
# Ollama call
# ---------------------------------------------------------------------------


def ask_ollama(context: Dict[str, Any]) -> str:
    """Send the shipment context to Ollama and return the assistant reply."""
    user_message = USER_PROMPT_TEMPLATE.format(
        context=json.dumps(context, indent=2)
    )

    payload = {
        "model": settings.ollama_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        "stream": False,
    }

    try:
        r = httpx.post(
            f"{settings.ollama_url}/api/chat",
            json=payload,
            timeout=120.0,
        )
        r.raise_for_status()
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503,
            detail=f"Ollama server unreachable at {settings.ollama_url}",
        )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Ollama returned {exc.response.status_code}: {exc.response.text[:200]}",
        )

    data = r.json()
    return data["message"]["content"]


# ---------------------------------------------------------------------------
# Conversational copilot with tool calling  (POST /copilot)
# ---------------------------------------------------------------------------

CONVERSATIONAL_SYSTEM_PROMPT = """\
You are FreightOps Copilot, an expert assistant for freight operations teams.
You help operators answer questions about their shipments by querying the system.

You have access to tools that let you look up shipment data.  Use them to answer
the user's questions accurately.  The tools automatically filter data to only
show shipments the current user has access to.

## Shipment Statuses

**Active** shipments are those not yet delivered and not in exception status. Refer to above status definitions to determine if a shipment is active.

Status codes represent the current state of a shipment in its lifecycle:

- **PICKED_UP** — Goods have been collected from the shipper's location
- **DEPARTED** — Shipment has left the origin point and is en route
- **EN_ROUTE** — Shipment is actively in transit to its destination
- **DELAYED** — Shipment is delayed and may miss its appointment
- **ARRIVED** — Shipment has reached the destination location
- **DELIVERY_ATTEMPTED** — Delivery was attempted but unsuccessful (will retry or return)
- **DELIVERED** — Goods successfully delivered to the recipient
- **DOCUMENT_RECEIVED** — A document (BOL, POD, etc.) was received (informational only, not a shipment status)

Guidelines:
- Use list_shipments to find shipments or get a high-level overview.
- Use get_shipment to drill into a specific shipment's full details (events,
  exceptions, plan, ETAs, documents, action log).
- Be direct and specific.  Use bullet points for clarity.
- Do not hallucinate data — only report what the tools return.
- If a tool returns an error, explain it to the user.
- Keep responses concise but complete.
- Output simple HTML for formatting, e.g. <b>bold</b>, <ul><li>lists</li></ul>, etc. Do not use Markdown as well as HTML — only HTML. Format the response properly with headings (<h2>, <h3>, etc.), sections (<section>), paragraphs(<p>) and lists(<ul><li>) so that it is easy to read in a UI. Do not use plain divs or line breaks for formatting. Do not use Markdown.
- Don't output example tool calls unless the user specifically asks for examples of how to use the tools.
"""

COPILOT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_shipments",
            "description": (
                "List shipments the current user has access to. "
                "Returns shipment reference, status, carrier, location, and timestamps."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Optional status code filter, e.g. PICKED_UP, EN_ROUTE, DELIVERED, DELAYED",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max shipments to return (default 20, max 100)",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_shipment",
            "description": (
                "Get full details for a specific shipment including its current "
                "status, event history, exceptions, plan, ETAs, documents, and "
                "action log."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "shipment_ref": {
                        "type": "string",
                        "description": "The shipment reference number",
                    },
                },
                "required": ["shipment_ref"],
            },
        },
    },
]


# ---- local tool implementations (run inside the API process) ----


def _tool_list_shipments(
    session: Session, sender: str,
    status: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    # Coerce limit to int (may come as string from JSON)
    if limit is not None:
        limit = int(limit)
    limit = max(1, min(limit or 20, 100))
    stmt = select(Shipment).order_by(Shipment.updated_at.desc())
    if sender != "ADMIN":
        stmt = stmt.where(Shipment.carrier_scac == sender)
    if status:
        stmt = stmt.where(Shipment.status_code == status)
    stmt = stmt.limit(limit)
    rows = session.exec(stmt).all()
    return [
        {
            "shipment_ref": s.shipment_ref,
            "carrier_scac": s.carrier_scac,
            "status_code": s.status_code,
            "status_reason": s.status_reason,
            "status_event_time": _iso(s.status_event_time),
            "location": (
                f"{s.location_city}, {s.location_state}"
                if s.location_city else None
            ),
            "updated_at": _iso(s.updated_at),
            "event_count": s.event_count,
        }
        for s in rows
    ]


def _tool_get_shipment(
    session: Session, sender: str,
    shipment_ref: str,
) -> Dict[str, Any]:
    shipment = session.exec(
        select(Shipment).where(Shipment.shipment_ref == shipment_ref).limit(1)
    ).first()
    if not shipment:
        return {"error": "Shipment not found"}
    if sender != "ADMIN" and shipment.carrier_scac != sender:
        return {"error": "Shipment not found"}
    return gather_shipment_context(session, shipment_ref)


_TOOL_DISPATCH = {
    "list_shipments": _tool_list_shipments,
    "get_shipment": _tool_get_shipment,
}

_ALLOWED_TOOL_NAMES = frozenset(_TOOL_DISPATCH.keys())


def _execute_tool(
    session: Session, sender: str, tool_name: str, arguments: Dict[str, Any],
) -> Any:
    if tool_name not in _ALLOWED_TOOL_NAMES:
        return {"error": f"Unknown tool: {tool_name}"}
    fn = _TOOL_DISPATCH[tool_name]
    return fn(session=session, sender=sender, **arguments)


# ---- multi-turn tool loop ----

_MAX_TOOL_ROUNDS = 10


def ask_ollama_with_tools(
    question: str, session: Session, sender: str,
) -> str:
    """Send a user question to Ollama, let it call tools, return the final answer."""
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": CONVERSATIONAL_SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    assistant_msg: Dict[str, Any] = {}

    for _ in range(_MAX_TOOL_ROUNDS):
        payload = {
            "model": settings.ollama_model,
            "messages": messages,
            "tools": COPILOT_TOOLS,
            "stream": False,
        }

        try:
            r = httpx.post(
                f"{settings.ollama_url}/api/chat",
                json=payload,
                timeout=120.0,
            )
            r.raise_for_status()
        except httpx.ConnectError:
            raise HTTPException(
                status_code=503,
                detail=f"Ollama server unreachable at {settings.ollama_url}",
            )
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Ollama returned {exc.response.status_code}: {exc.response.text[:200]}",
            )

        data = r.json()
        assistant_msg = data["message"]
        messages.append(assistant_msg)

        tool_calls = assistant_msg.get("tool_calls")
        if not tool_calls:
            return assistant_msg.get("content", "")

        for tc in tool_calls:
            fn = tc["function"]
            tool_name = fn["name"]
            arguments = fn.get("arguments", {})
            result = _execute_tool(session, sender, tool_name, arguments)
            messages.append({
                "role": "tool",
                "content": json.dumps(result, default=str),
            })

    return assistant_msg.get(
        "content",
        "I was unable to complete the request within the allowed number of steps.",
    )
