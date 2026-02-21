# FreightOps EDI 214 Ingestion (FastAPI)

A FastAPI service that ingests EDI X12 214 shipment status messages through a multi-layer pipeline: an **immutable raw event log** → **canonical events** → **sanitized/deduplicated events** → a **materialized shipment projection** with forward-only status rules. A rules engine evaluates each event against planning data and fires exceptions deterministically.

## Setup with micromamba (recommended)

From the repo root:

```bash
micromamba create -f environment.yml
micromamba activate freightops
```

> If your micromamba install does not auto-activate, ensure your shell is initialized:
> `micromamba shell init -s zsh -p ~/micromamba` (adjust shell/path), then restart the shell.

Expects an ollama server to run with the model specified in settings.py

## Run

## Optional: install as an editable package

This is not required to run the API, but can be convenient for tooling:

```bash
pip install -e .
```

## Authentication

The API uses JWT bearer tokens. Every endpoint except `/health` and `/auth/login` requires a valid token.

### Login

```
POST /auth/login
Content-Type: application/json

{"sender": "GLBX"}
```

Valid senders: `GLBX`, `AFCG`, `FSDX`, `ADMIN`.

Response:

```json
{"token": "eyJ...", "sender": "GLBX"}
```

### Using the token

Include the token in the `Authorization` header on every request:

```
Authorization: Bearer eyJ...
```

### Access control

- **GLBX / AFCG / FSDX** — can only see shipments, events, exceptions, plans, ETAs, and documents where `carrier_scac` matches their sender code. Accessing another sender's data returns 404.
- **ADMIN** — full read/write access to all data across all senders.

The simulator authenticates as `ADMIN` to create data for all three carriers.

Configuration (override via environment or `.env`):

| Variable | Default | Description |
|---|---|---|
| `FREIGHTOPS_JWT_SECRET` | `freightops-dev-secret` | HMAC-SHA256 signing key for JWTs |
| `FREIGHTOPS_OLLAMA_URL` | `http://localhost:11434` | Base URL of the Ollama server |
| `FREIGHTOPS_OLLAMA_MODEL` | `llama3.1:8b-instruct-q5_K_M` | Model name passed to Ollama |

The system prompt and user prompt template are defined at the top of [app/copilot.py](app/copilot.py) and can be edited freely without touching any other file.



## Endpoints

### Authentication
- `POST /auth/login` — obtain a JWT (body: `{"sender": "GLBX"}`)

### Event ingestion (auth required)
- `POST /events/edi214/raw` — ingest raw EDI X12 text (segments separated by `~`)
- `POST /events/edi214/parsed` — ingest pre-parsed JSON matching `app/schemas_214.py`

### Event inspection
- `GET /events/raw?limit=50` — list last N raw inbound events
- `GET /events/canonical?limit=50` — list last N canonical shipment events
- `GET /events/sanitized?limit=50` — list last N sanitized events with dedup/validation flags

### Shipments
- `GET /shipments?limit=50` — list shipments (materialized current-state projections)
- `GET /shipments/{ref}` — get current state of a shipment
- `GET /shipments/{ref}/events` — full canonical event history for a shipment

### Planning data
- `POST /shipments/{ref}/plan` — create a shipment plan (pickup window, delivery appointment, initial ETA, required documents); also initializes document tracking records
- `GET /shipments/{ref}/plan` — retrieve the plan
- `POST /shipments/{ref}/eta` — record a new ETA; triggers the ETA drift rule automatically
- `GET /shipments/{ref}/eta` — list all ETA updates in chronological order
- `POST /shipments/{ref}/documents` — mark a document (BOL, POD, …) as received; closes any open `DOCUMENT_MISSING` exceptions if all required docs are now received
- `GET /shipments/{ref}/documents` — list document status for a shipment

### Exceptions & action log
- `GET /shipments/{ref}/exceptions` — list all exceptions (open and historical)
- `POST /shipments/{ref}/action-log` — record an action taken by the authenticated user (actor, timestamp, and comments stored; actor captured from JWT)
- `GET /shipments/{ref}/action-log` — list the action log in chronological order

### AI Copilot
- `POST /copilot` — ask a free-form question about your shipments; the LLM can call tools to query shipment lists and details, scoped to the caller's sender code
- `GET /shipments/{ref}/copilot` — request an AI-generated plain-language summary of a specific shipment (status, exceptions, planning milestones, ETA drift, documents, action log) via the local Ollama server

The `POST /copilot` endpoint accepts `{"question": "..."}` and returns the LLM's answer. Ollama uses tool calling to query `list_shipments` and `get_shipment` internally — both tools enforce the same sender-based access control as the API, so a GLBX user cannot see AFCG shipments even through the copilot.

### Other
- `GET /health`

```bash
uvicorn app.main:app --reload
```


## Exception Rules

Exceptions are created deterministically by the rules engine — never by heuristics or LLM inference. The rules engine runs automatically on every ingested event and on ETA/document updates.

### Status-based rules (fire on incoming EDI events)

| Rule | Trigger | Severity | Closes |
|---|---|---|---|
| `DELIVERY_DELAY` | `DELAYED` status received | high | On `DELIVERED` |
| `DELIVERY_ATTEMPT_FAILED` | `DELIVERY_ATTEMPTED` status received | medium | On `DELIVERED` |

### Planning-based rules (require a plan to be posted first)

| Rule | Trigger | Severity | Closes |
|---|---|---|---|
| `LATE_PICKUP` | `PICKED_UP` event_time > plan.pickup_latest | high | On `DELIVERED` |
| `APPOINTMENT_MISSED` | `ARRIVED` event_time > plan.delivery_appointment | high | On `DELIVERED` |
| `STALLED` | Gap between consecutive valid events > `STALL_THRESHOLD_HOURS` (default 8 h) | medium | Immediately (detection = shipment has resumed) |
| `ETA_DRIFT` | New ETA is later than initial ETA by > `ETA_DRIFT_PCT` (default 20%) of original transit time | medium | On `DELIVERED` |
| `DOCUMENT_MISSING` | `DELIVERED` but a required document has not been received | medium | When all required documents are marked received |

Notes:
- `DOCUMENT_MISSING` is **excluded** from the terminal-status auto-close: it must be resolved explicitly by posting the missing document.
- Evidence accumulates on open exceptions — multiple events contributing to the same open exception append to the evidence list rather than opening a duplicate.
- Threshold env vars: `STALL_THRESHOLD_HOURS` (default `8`), `ETA_DRIFT_PCT` (default `0.20`).

## Sanitization Pipeline

Every ingested event passes through `app/sanitize.py` before projection:

1. **Normalize** — SCAC uppercased/stripped; reference qualifiers mapped (`BM`→`BOL`, `CN`→`CARRIER_REF`, etc.)
2. **Validate** — checks for missing shipment ref, unknown status codes, malformed SCAC
3. **Deduplicate** — exact match on (shipment_ref, status_code, event_time) against existing sanitized events
4. **Project** — updates the `Shipment` table; status only advances forward (both event_time and status rank must be >= current)

Invalid and duplicate events are flagged and stored — never silently dropped.

## Shipment Simulator

Generates realistic EDI 214 shipment events and POSTs them to the API. The simulator authenticates as `ADMIN` and creates shipments for three carriers — **GLBX**, **AFCG**, **FSDX** — so the UI can demonstrate per-sender access control. Each shipment completes in ~10 minutes of wall-clock time while event timestamps span `SIM_LOGICAL_HOURS` (default 24 h) of realistic transit time. 30% of shipments include EDI exception events; 30% have events delivered out of order; 30% trigger one or more deterministic rule violations.

For every shipment the simulator also posts:
- A **plan** (pickup window, delivery appointment, initial ETA, required documents BOL + POD)
- A **BOL document** at pickup
- A mid-transit **ETA update**
- A **POD document** at delivery (skipped for `doc_missing` violations)

```bash
# Start the API first
uvicorn app.main:app --reload

# In another terminal — run the simulator
python -m simulator

# Or with a custom API URL
python -m simulator --base-url http://localhost:8000
```

Tuning via environment variables:

| Variable | Default | Description |
|---|---|---|
| `SIM_DURATION_SECS` | `600` | Wall-clock shipment lifecycle duration (seconds) |
| `SIM_ACTIVE` | `10` | Number of concurrent active shipments |
| `SIM_RAMP_INTERVAL` | `30` | Seconds between launches at startup |
| `SIM_EXCEPTION_RATE` | `0.30` | Fraction of shipments with EDI exception events (DELAYED, DELIVERY_ATTEMPTED) |
| `SIM_OUT_OF_ORDER_RATE` | `0.30` | Fraction of shipments with out-of-order event delivery |
| `SIM_RULE_VIOLATION_RATE` | `0.30` | Fraction of shipments that trigger planning-based rule violations |
| `SIM_LOGICAL_HOURS` | `24` | Logical transit hours spanned by event timestamps |

Rule violation types — each is evaluated independently at `SIM_RULE_VIOLATION_RATE` per shipment, so a single shipment can have any combination:

| Violation | Effect |
|---|---|
| `late_pickup` | Sets pickup_latest before the actual pickup time → fires `LATE_PICKUP` |
| `appointment_missed` | Sets delivery_appointment before actual arrival → fires `APPOINTMENT_MISSED` |
| `stalled` | Removes intermediate en-route scans, creating a gap > 8 h → fires `STALLED` |
| `eta_drift` | Posts an optimistic initial ETA, then a realistic update > 20% later → fires `ETA_DRIFT` |
| `doc_missing` | Skips POD posting after delivery → fires `DOCUMENT_MISSING` |

## Notes

- Raw inbound events are append-only and store duplicates/out-of-order deliveries exactly as received.
- Canonical events are normalized for building projections and rules; each references its raw event record as evidence.
- The EDI 214 schema here is **214-lite** (useful subset), not a full X12 implementation.
- Status ordering for forward-only projection: `PICKED_UP(10)` < `DEPARTED(20)` < `DELAYED(25)` < `EN_ROUTE(30)` < `ARRIVED(40)` < `DELIVERY_ATTEMPTED(45)` < `DELIVERED(50)`.
