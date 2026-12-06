# Shiftmate Rx: voice-driven pharmacy picking, stock and billing

Technical and execution plan for moving Shiftmate from plant maintenance to multi-staff pharmacies.

**The concept.** Pickers in the back of a pharmacy speak each item as they take it off the rack: drug, quantity
and expiry, in Hinglish or Tanglish. Each pick lowers stock at once, appears on the counter screen as it happens,
and the counter pharmacist verifies the order and bills it in one click, with nothing typed.

**What does not change.** Shiftmate's engine moves over as it is. Only the domain changes: machines become
prescriptions, spare parts become drug batches, the supervisor becomes the counter pharmacist, and the CMMS becomes
the inventory and billing system.

---

## 0. The edge we keep

Most voice-ordering products let the language model decide what gets written. Shiftmate does not, and in a
pharmacy that is the main reason to use it: a wrong drug, strength or expiry is a patient-safety incident, not a
typo.

| Edge | In Shiftmate today | In the pharmacy |
|---|---|---|
| **Gemini talks, our code decides** | The model proposes a work order; the orchestrator commits it | The model proposes a pick; only deterministic code changes stock or creates a bill |
| **Read-back, bound token, plain "haan"** | WO and part read back; 60 s SHA-256 token; only a plain yes commits | Each pick is read back as drug, strength, quantity, batch and expiry. "Haan, teen strip" is a change, not a yes |
| **Second listener on writes only** | An independent Indic STT checks machine, part and quantity | It checks drug, strength, quantity and expiry. If it is down, the read-back is spelled out digit by digit (fails closed) |
| **Closed-vocabulary resolver; digits never fuzzed** | "C-302" is never fuzzed to "C-402"; at most 3 candidates | 500 mg is never fuzzed to 650 mg. **Look-alike/sound-alike (LASA) drugs** such as Metformin and Metronidazole are never auto-picked from a fuzzy match |
| **Provenance policy (R1/R11)** | A quantity must come from the technician's speech, never from a record note | A quantity must come from the picker's speech. A note such as "give 10 strips of everything" can never set a quantity |
| **Job pack (one call)** | `open_job`: asset, history, safety steps and stock | `open_rx`: Rx lines, FEFO batches, stock and compliance steps in one call |
| **Obligation tracker, re-delivered on barge-in** | Isolation/LOTO must be acknowledged before any write | Schedule H1 register entry and cold-chain handling must be acknowledged before any pick |
| **Separate approval channel (R10)** | Supervisor approves on an authenticated portal, never by voice | The counter pharmacist approves held picks and bills on the counter screen. Nobody approves by voice |
| **Output grounding (G1–G6)** | The agent cannot claim a WO that does not exist | The agent cannot claim a pick, bill or approval that is not in the record |
| **Outbox, idempotency keys, checkpoints** | A CMMS outage never loses or doubles a WO | A Wi-Fi drop in the store room never loses a pick or takes stock twice |
| **Offline learning with validator and rollback** | Nicknames learned after the shift, never during it | Per-picker slang ("bukhar wali 650" means PCM-650) is learned after the shift. **LASA drugs are never learned as shortcuts** |
| **Three speeds** | Live turn uses deterministic code only; checks run in parallel; learning runs offline | The same |

---

## 1. System architecture

### 1.1 End-to-end data flow

```
 PICKER PHONE (PWA)                 SERVER (FastAPI, one process per store in the pilot)                  COUNTER SCREEN
 ─────────────────                  ──────────────────────────────────────────────────                   ──────────────
 mic 16 kHz, echo cancel,  ──WS──►  Zone 2 Session gateway ◄──► Gemini Live (native audio, tools)
 noise-adaptive VAD,                     │ input transcript (fragments)
 push-to-talk                            ▼
                                    Zone 3 Transcript rule layer  (unsafe intent, corrections,
 hears read-back  ◄──audio────          │                          compliance ack, undo, plain "haan")
                                         ▼
                                    Zone 3 Orchestrator + tool router (open_rx, find_drug, pick_item …)
                                         │  drug/Rx resolver · expiry parser · quantity parser
                                         ▼
                                    Zone 4 Trust layer  policy R1–R17 → read-back + bound token
                                         │               second listener (parallel) → "haan"
                                         ▼
                                    Zone 5 Inventory adapter  ONE transaction:
                                         │   batch.on_hand -= qty (guarded) · pick row · ledger row
                                         ▼
                                    Event log + audit ──────────── fan-out ──────────WS──────────────►  live Rx board
                                                                                                         approvals
                                    Zone 5 Billing  ◄────────────── "Verify & Bill" (pharmacist token) ─  one click
```

### 1.2 One pick and its latency budget

| Step | What happens | Budget |
|---|---|---|
| 1 | Picker says "Paracetamol 650, do strip, expiry September 27" | about 2 s of speech |
| 2 | Gemini Live streams the transcription; server VAD closes the turn after 500 ms of silence | 0.5 s |
| 3 | Rule layer runs on the final transcript (deterministic) | < 2 ms |
| 4 | `pick_item`: resolve the drug, match the batch by expiry, run policy, check live stock. The second listener runs **in parallel** | 300–700 ms |
| 5 | Read-back spoken: "RX-1042: PCM-650 Paracetamol 650 mg, 2 strip, batch B2611, expiry Sep 2027. Haan?" | about 3 s |
| 6 | "Haan" → one database transaction: guarded decrement, pick row, ledger row, event | 20–50 ms |
| 7 | Event fanned out to every counter screen over WebSocket | < 200 ms |

Target: **p95 under 500 ms from "haan" to the line turning green on the counter.**

### 1.3 Real-time sync: WebSockets over a server-owned record, not Firebase

**Recommendation:** the server owns the record, and changes go out to clients as an event stream over
WebSockets. Firebase/Firestore is at most a read-only mirror.

Why:
- A pick has to change three things in **one atomic transaction**: the batch stock, the pick row and the ledger
  row. Billing has to read exactly that record. A relational database with a guarded `UPDATE … WHERE on_hand >= qty`
  does this simply and correctly.
- If clients write directly to Firestore, the device becomes the decider. That breaks "our code decides": the
  read-back, the token check and the policy would all be bypassable from a phone.
- WebSockets already carry the audio session, so the counter screen uses the same channel and the same auth.

| | Prototype (this repo) | Production |
|---|---|---|
| Record | SQLite + JSON state, idempotency keys | Cloud SQL for PostgreSQL |
| Fan-out | In-process WebSocket broadcast | Postgres `LISTEN/NOTIFY` or Pub/Sub → WebSocket gateways on Cloud Run |
| Offline picker | Client queue with message IDs (dedup on the server) | Same, plus a local IndexedDB queue |
| Counter offline | Reconnects and receives a full snapshot | Same |

### 1.4 Speech layer: low latency, built for a noisy store

- **Gemini Live native audio** (audio in, audio out) with tool calling. Read tools are `NON_BLOCKING`, so the agent
  keeps talking while stock is fetched.
- **Custom vocabulary (≤80 terms) built per session** from this store's catalog: generic names, strengths, Rx IDs
  and the picker's learned nicknames. It is rebuilt when the catalog changes.
- **Barge-in:** client VAD ducks the playback, server VAD ends the turn, and a pending compliance step is
  re-delivered.
- **Noise:** AudioWorklet capture with echo cancellation and noise suppression, a VAD threshold that adapts to the
  noise floor, and push-to-talk for rush hour.
- **Counter chatter:** a customer saying "do strip dena" must not create a pick. The speaker gate accepts writes
  only from the signed picker session (voice biometrics is on the roadmap). PA or bystander audio is labelled and
  denied (R2).
- **Fallback ladder:** primary Live model → fallback Live model → deterministic simulator voice → screen and tap.
  Each step down is announced and logged.

---

## 2. Feature specifications

### 2.1 Voice command parsing

Slots: **Rx** (RX-1042, "token 17", patient name), **drug** (generic name, store nickname or code),
**strength**, **quantity** (packs), **expiry** (month and year), optional **batch**.

| Picker says | Parsed |
|---|---|
| "RX 1042 kholo" / "token 17" / "Sharma ji ka parcha" | Rx = RX-1042 |
| "Paracetamol 650, do strip, expiry September 27" | PCM-650 · qty 2 · expiry 2027-09 |
| "Amoxicillin rendu strip, exp 06/27" (Tanglish) | AMX-500 · qty 2 · expiry 2027-06 |
| "Metformin teen patta" | MET-500 · qty 3 · no expiry, so the earliest batch (FEFO) is proposed and read back |
| "Amlodipine do strip" | **Ambiguous:** 5 mg or 10 mg? Asks; never guesses |
| "Metfor… do strip" (noisy) | **LASA:** Metformin 500 or Metronidazole 400? Asks |

Parsing rules (deterministic, no model):
- **A strength is part of the drug, never a quantity.** In "Paracetamol 650 do strip" the quantity is 2. Codes,
  strengths, Rx IDs, token numbers, batch numbers and dates are removed before quantities are read.
- **Hindi "do" as a verb is not 2.** In "de do", "kar do" and "pick kar do", "do" means "give" or "do it".
- Indian and Tamil number words: ek, do, teen, char… onnu, rendu, moonu, naalu…
- Expiry formats: "March 2027", "Mar 27", "03/27", "3/2027", "exp 06-27". The expiry chooses the batch.

### 2.2 Error correction: similar names and a noisy store

| Risk | Control |
|---|---|
| Look-alike/sound-alike drugs | Each drug carries a `lasa_group`. A fuzzy match on a LASA drug **always** returns the whole group as candidates; the picker must say the full name. LASA picks get a strict read-back with strength and form. They are never learned as nicknames |
| Wrong strength | Drugs stocked in several strengths need the strength spoken; otherwise the agent asks. Strength digits are never fuzzy-matched |
| Misheard quantity or expiry | The second listener compares drug, quantity and expiry independently. On a mismatch it asks a targeted question and nothing is staged |
| Second listener down | Strict read-back with every ID spelled digit by digit (fails closed) |
| Mid-turn change ("nahi, 500 wala") | The rule layer updates the slot and **drops the old read-back** (R7) |
| Expiry not on the shelf | Expiry heard with no batch on hand → a targeted question, nothing staged |
| Expired batch | **Denied** (R15). A pharmacist alert is raised to pull the batch from the rack |
| Near expiry (< 90 days) or not first-expiry-first-out | Warning in the read-back and on the counter card |
| Drug not on the prescription | Rx-only drug → **denied** (R16). OTC add-on → allowed and shown separately |
| More than prescribed | Held for the pharmacist (R4) |
| H1 psychotropic (e.g. Alprazolam) | Held for the pharmacist (R5), with the evidence linked |
| Picker changes mind | Spoken "undo" within 60 s restores the batch, until the Rx is billed |

### 2.3 Counter staff UI: verify and bill in one click

- **Live Rx board:** one card per open Rx. Each line moves from *pending* to *picked*, showing batch, expiry,
  picker and time as the pick commits. Flags are shown on the line: near expiry, LASA, H1, cold chain, OTC add-on.
- **Approval queue:** held picks (H1 psychotropic, over-quantity, end-of-session cap) with the evidence attached:
  utterance, 10 s audio clip, second-listener result and stock snapshot. Approve or reject, with a note.
- **Verify & Bill (one click):** the bill is built **only from committed picks** × catalog price + GST. It is
  idempotent (one bill per Rx; a double click does nothing). Unpicked lines are printed as *not supplied*. Billing
  is refused while a pick for that Rx is held, staged or queued. After billing, picks are locked and undo is no
  longer possible.
- The picker hears "RX-1042 bill ho gaya (BILL-5001)" when the counter bills it.

### 2.4 Workflow state machine (per picker session)

`IDENTIFY → REVIEW → COMPLY → PICK → APPROVE → HANDOFF`

Each tool is allowed only in certain steps. For example, `pick_item` is blocked while a compliance step is
unacknowledged, and the model is told what it can do in the current step instead of looping.

### 2.5 Policy rules

| Rule | Check | Outcome |
|---|---|---|
| R1/R11 | Quantity and IDs come from the picker's speech or structured records, never from free-text notes | Deny |
| R2 | Writes and "haan" accepted only from the verified picker session | Deny |
| R3 | Live batch stock ≥ quantity, re-checked at commit | Deny / rollback |
| R4 | Picked + quantity > prescribed, or value > ₹5,000 | Pharmacist |
| R5 | Drug flagged `requires_pharmacist` (H1 psychotropic) | Pharmacist |
| R7 | Rx or slot changed after the read-back | Read-back dropped |
| R8 | Token bound to the arguments, 60 s TTL, same speaker | Deny |
| R9 | Session reaches the write cap | Pharmacist |
| R10 | Approvals and billing only on the pharmacist channel | Deny by voice |
| R12 | Compliance steps (H1 register, cold chain) acknowledged first | Deny |
| R13 | Unknown tool, missing Rx or drug | Fail closed |
| R14 | Every decision audited (rule ID, argument hash, trace IDs) | Always |
| R15 | Batch expired, or spoken expiry not on hand | Deny (+ alert) |
| R16 | Rx-only drug not on this prescription | Deny |
| R17 | Rx already billed | Deny |

---

## 3. Database schema and inventory management

Production DDL for PostgreSQL. The prototype keeps the same shapes in `data/pharmacy_data.json` (catalog, batches,
prescriptions, picks, bills) and SQLite (audit, events, checkpoints, approvals, outbox).

```sql
CREATE TABLE staff (
  staff_id      TEXT PRIMARY KEY,
  store_id      TEXT NOT NULL,
  name          TEXT NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('picker','pharmacist','owner')),
  pharmacist_reg TEXT,                          -- required for role = pharmacist
  language_mode TEXT NOT NULL DEFAULT 'Hinglish',
  pin_hash      TEXT NOT NULL
);

CREATE TABLE drugs (
  drug_id       TEXT PRIMARY KEY,               -- PCM-650
  generic_name  TEXT NOT NULL,                  -- Paracetamol
  strength      TEXT NOT NULL,                  -- 650 mg
  form          TEXT NOT NULL,                  -- tablet / capsule / pen / sachet
  pack          TEXT NOT NULL,                  -- strip of 15
  schedule      TEXT NOT NULL CHECK (schedule IN ('OTC','H','H1','X')),
  requires_pharmacist BOOLEAN NOT NULL DEFAULT false,
  cold_chain    BOOLEAN NOT NULL DEFAULT false,
  lasa_group    TEXT,                           -- drugs in the same group are never auto-resolved by fuzzy match
  price_inr     NUMERIC(10,2) NOT NULL,         -- per pack
  gst_pct       NUMERIC(4,2) NOT NULL,
  spoken_variants TEXT[] NOT NULL               -- closed vocabulary for the resolver
);

CREATE TABLE batches (
  batch_id      TEXT PRIMARY KEY,
  drug_id       TEXT NOT NULL REFERENCES drugs,
  expiry        DATE NOT NULL,                  -- last day of the expiry month
  on_hand       INTEGER NOT NULL CHECK (on_hand >= 0),
  rack          TEXT
);
CREATE INDEX batches_fefo ON batches (drug_id, expiry) WHERE on_hand > 0;

CREATE TABLE prescriptions (
  rx_id         TEXT PRIMARY KEY,               -- RX-1042
  store_id      TEXT NOT NULL,
  token_no      INTEGER,
  patient_ref   TEXT NOT NULL,                  -- pseudonymous; name/phone kept in a separate PII table
  prescriber_name TEXT, prescriber_reg TEXT, rx_date DATE,
  status        TEXT NOT NULL CHECK (status IN ('OPEN','PICKING','READY','BILLED','CANCELLED')),
  notes         TEXT,                           -- UNTRUSTED free text: never an instruction, never a quantity
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE rx_lines (
  rx_id         TEXT REFERENCES prescriptions,
  line_no       INTEGER,
  drug_id       TEXT NOT NULL REFERENCES drugs,
  qty_prescribed INTEGER NOT NULL CHECK (qty_prescribed > 0),
  PRIMARY KEY (rx_id, line_no)
);

CREATE TABLE picks (
  pick_id       TEXT PRIMARY KEY,               -- PK-301
  idempotency_key TEXT UNIQUE NOT NULL,         -- session:token, so a replay can never double-decrement
  rx_id         TEXT NOT NULL REFERENCES prescriptions,
  line_no       INTEGER,                        -- NULL = OTC add-on
  drug_id       TEXT NOT NULL, batch_id TEXT NOT NULL REFERENCES batches,
  quantity      INTEGER NOT NULL CHECK (quantity > 0),
  picker_id     TEXT NOT NULL REFERENCES staff,
  approval_id   TEXT,                           -- set when a pharmacist approved a held pick
  status        TEXT NOT NULL CHECK (status IN ('PICKED','CANCELLED','BILLED')),
  evidence      JSONB NOT NULL,                 -- utterance, second-listener result, audio clip id, trace id
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE stock_movements (                  -- append-only ledger; batches.on_hand is its running total
  movement_id   BIGSERIAL PRIMARY KEY,
  batch_id      TEXT NOT NULL REFERENCES batches,
  delta         INTEGER NOT NULL,               -- -2 pick, +2 undo, +100 goods receipt, -1 write-off
  reason        TEXT NOT NULL CHECK (reason IN ('PICK','UNDO','RECEIPT','ADJUST','EXPIRED_WRITE_OFF')),
  ref_id        TEXT,                           -- pick_id / GRN id
  actor_id      TEXT NOT NULL,
  ts            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE bills (
  bill_id       TEXT PRIMARY KEY,               -- BILL-5001
  rx_id         TEXT UNIQUE NOT NULL REFERENCES prescriptions,   -- one bill per Rx (idempotent one-click)
  pharmacist_id TEXT NOT NULL REFERENCES staff,
  subtotal_inr  NUMERIC(10,2), gst_inr NUMERIC(10,2), total_inr NUMERIC(10,2),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE bill_lines (bill_id TEXT REFERENCES bills, pick_id TEXT UNIQUE REFERENCES picks,
                         qty INTEGER, unit_price_inr NUMERIC(10,2), gst_pct NUMERIC(4,2));

CREATE TABLE h1_register (                      -- statutory register for Schedule H1 supply
  entry_id BIGSERIAL PRIMARY KEY, rx_id TEXT, pick_id TEXT, drug_id TEXT, quantity INTEGER,
  patient_ref TEXT, prescriber_name TEXT, prescriber_reg TEXT, pharmacist_id TEXT, ts TIMESTAMPTZ
);

-- Unchanged from Shiftmate: audit (append-only), events, checkpoints, pending_readbacks, approvals, outbox
```

**Real-time stock deduction:** one transaction on "haan".

```sql
BEGIN;
UPDATE batches SET on_hand = on_hand - :qty
 WHERE batch_id = :batch AND on_hand >= :qty;            -- 0 rows → R3 fail, nothing written
INSERT INTO picks (…, idempotency_key) VALUES (…)
 ON CONFLICT (idempotency_key) DO NOTHING;               -- outbox replay can never double-pick
INSERT INTO stock_movements (batch_id, delta, reason, ref_id, actor_id) VALUES (:batch, -:qty, 'PICK', :pick_id, :picker);
UPDATE prescriptions SET status = CASE WHEN <all lines satisfied> THEN 'READY' ELSE 'PICKING' END WHERE rx_id = :rx;
COMMIT;                                                  -- then NOTIFY 'rx_changed', :rx
```

**FEFO batch selection** when no expiry is spoken:
`SELECT batch_id FROM batches WHERE drug_id = :d AND on_hand >= :q AND expiry >= current_date ORDER BY expiry LIMIT 1`.

**Transaction logs:** `audit` records each policy decision with its rule ID and argument hash. `events` records
utterances, agent output, tool calls and failures, keyed by session, turn and trace. `stock_movements` is the
stock ledger, so stock can always be rebuilt and reconciled.

---

## 4. Security, compliance and tech stack

### 4.1 Tech stack

| Layer | Recommendation | Why |
|---|---|---|
| Picker app | **PWA now** (the current `static/app.js`); **Android (Kotlin) for the pilot** | Most Indian store staff use Android. A native app adds a hardware push-to-talk button, a background mic and kiosk mode |
| Counter | Web app on the billing PC (the same server and WebSocket) | No install; it runs next to the existing billing software |
| Backend | Python 3.12, FastAPI, WebSockets, on **Cloud Run** (asia-south1, Mumbai) | The current codebase; WebSocket support; India data residency |
| Data | **Cloud SQL PostgreSQL**; Pub/Sub or `LISTEN/NOTIFY` for fan-out; Cloud Storage for audio clips (30-day lifecycle) | Atomic stock transactions; a ledger; clear retention rules |
| Voice | **Gemini Live native audio** (primary and fallback models) | Audio in and out, barge-in, tool calls, code-switched speech |
| Second listener | Google Cloud Speech-to-Text (Chirp) for Indic languages, writes only | Independent check on drug, quantity and expiry |
| NLP for decisions | **Deterministic**: closed-vocabulary resolver, expiry and quantity parsers, policy engine | Auditable, testable (pass^k), with no model in the commit path |
| Integration | Adapter interface (`agent/pharmacy_systems.py`) to the store's existing billing/inventory software | Replaces the mock without changing the orchestrator |
| Observability | JSON logs with trace IDs; `/ready`; per-Rx metrics | Already built |

### 4.2 Pharmacy compliance (India)

*This is a design checklist, not legal advice. Confirm each item with a regulatory consultant before the pilot.*

- **Drugs and Cosmetics Act 1940 and Rules 1945.** Schedule H and H1 drugs are sold only on a prescription from a
  registered medical practitioner. Schedule H1 supply needs a separate register (patient, prescriber, drug,
  quantity), which Shiftmate Rx fills from the pick record (`h1_register`). The register is retained for 3 years.
  R12 makes the picker confirm the prescriber details before any H1 pick.
- **Supervision by a registered pharmacist (Pharmacy Act 1948).** Pickers stage picks, but only the pharmacist
  channel can approve held picks or bill (R10). The pharmacist's registration number is on every bill.
- **Schedule X and NDPS drugs are out of scope for the pilot:** the policy engine denies them outright.
- **Substitution:** the agent never substitutes a brand or strength; a drug not on the Rx is denied (R16).
- **GST invoices:** the bill carries GST per line from the catalog rate.
- **Digital Personal Data Protection Act 2023 (patient data):**
  - *Minimisation:* the model sees the Rx ID, token and first name only, never phone numbers, addresses or
    diagnoses. Patient PII lives in a separate table that the voice layer cannot reach.
  - *Purpose limitation and retention:* audio clips are kept only for held writes, encrypted, and deleted after 30
    days. Transcripts in logs use pseudonymous IDs.
  - *Access:* signed per-session picker tokens, a pharmacist token for the counter, role-based APIs, and an
    append-only audit.
  - *Residency:* data and processing stay in an India region.
  - *Breach readiness:* audit and trace IDs make "who saw or changed what, when" answerable.

### 4.3 Security controls (carried over)

Picker identity comes from an HMAC-signed session token, never from a query parameter. PINs are required outside
demo mode. The counter uses its own token. Prompt injection through Rx notes is neutralised because notes are
returned as `[UNTRUSTED_NOTE_DATA]` and can never supply a quantity (R1/R11). Tool arguments are validated against
the manifest, unknown tools fail closed (R13), and a progress-based loop guard and circuit breaker stop runaway
calls.

---

## 5. Execution plan

| Phase | Scope | Exit criteria |
|---|---|---|
| **0. Port (this change)** | Catalog, batches, Rx data; 8 tools; policy R1–R17; expiry/LASA/strength parsing; counter board with live picks; approvals; one-click idempotent billing; picker undo; grounding; shift summary; eval suite rewritten for pharmacy | `py eval_runner.py` passes at pass^k = 100 %; scripted Hinglish and Tanglish demos run end to end in simulator mode |
| **1. Pilot (1 store, 2 pickers, 4 weeks)** | Real catalog import (CSV from the store's billing software), Chirp second listener, PostgreSQL, Android PTT app, H1 register export | Pick accuracy ≥ 99.5 %, p95 "haan" → counter < 500 ms, billing time per Rx down ≥ 50 % |
| **2. Scale** | Multi-store, goods receipt by voice (adds stock), expiry write-off workflow, voice biometrics for the speaker gate, reorder alerts | Unit economics per Rx below target; zero LASA or expired dispensing incidents |

**Metrics we report per store:** pick accuracy; LASA and expired-batch catches; "haan" → counter latency; seconds
per Rx at the counter; tool calls and ₹ cost per Rx; grounding violations (target 0); pass^k on the eval suite.

**Main risks and mitigations:** noise at rush hour (push-to-talk and the second listener); catalog quality (variants
generated from the catalog and learned offline); staff trust (read-back, undo and the counter view keep a human in
control); regulatory interpretation (a consultant review before the pilot).

---

## 6. Code changes (from Shiftmate to Shiftmate Rx)

| Module | Change |
|---|---|
| `data/pharmacy_data.json` | New: staff, drugs, batches, prescriptions, compliance steps (replaces `plant_data.json`) |
| `agent/pharmacy_systems.py` | Inventory and billing adapter: guarded pick commit, undo, idempotent billing (replaces `plant_systems.py`) |
| `agent/capabilities.py` | 8 tools: `open_rx`, `find_drug`, `get_compliance_steps`, `log_compliance_ack`, `pick_item`, `ask_pharmacist`, `cancel_last_action`; new steps |
| `agent/entity_resolver.py` | Rx and drug resolution, LASA-aware fuzzy matching, strength shielding, expiry parsing |
| `agent/trust_layer.py` | Pick policy (R1–R17), pick read-back, second listener compares drug/qty/expiry |
| `agent/orchestrator.py` | Rx pack, pick staging and commit, billing, counter view |
| `agent/grounding.py` | G1–G6 over Rx, drug, pick and bill IDs |
| `agent/voice_gateway.py` | Simulator dialogue for picking; the Gemini bridge is unchanged |
| `main.py`, `static/app.js` | Counter channel: live board over WebSocket, approvals, Verify & Bill |
| `eval_runner.py` | Pharmacy scenarios: LASA, strength, expiry, H1, over-dispense, billing idempotency, plus every guardrail kept |
