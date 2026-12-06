# Shiftmate Rx architecture (as built)

A hands-free agent for pharmacy pickers. The picker says the drug, quantity and expiry while picking, in Hinglish or
Tanglish. Stock drops the moment the pick is confirmed. The counter pharmacist sees each item arrive live and bills
with one click. **Gemini talks; our code decides.** This document describes the code in this folder. The design
and its reasons are in [PHARMACY_PLAN.md](PHARMACY_PLAN.md). Tool details are generated into
[CAPABILITIES.md](CAPABILITIES.md). Proof is in `eval_runner.py`.

## 1. Seven zones

| Zone | Code | Job |
|---|---|---|
| 1 Devices | `static/app.js`, `static/pcm-worklet.js` | Picker: 16 kHz mic, echo cancel, adaptive-noise VAD (duck → stop), push-to-talk, live Rx card, offline queue. Counter: live Rx board on its own WebSocket, approvals with evidence, Verify & Bill |
| 2 Voice core | `agent/voice_gateway.py`, `agent/context_composer.py` | Session gateway to Gemini Live, Rx queue as session context, store-scoped custom vocabulary (drug names, strengths, Rx IDs), reconnect + model fallback, watchdog, grounding correction |
| 3 Orchestrator | `agent/orchestrator.py`, `agent/entity_resolver.py`, `agent/prefetch.py`, `agent/script_normalizer.py` | Workflow IDENTIFY → REVIEW → COMPLY → PICK → APPROVE → HANDOFF; compliance-obligation tracker; transcript rule layer (Latin, Devanagari and Tamil script); drug / strength / quantity / expiry parsing; tool router; one-call Rx pack; checkpoints |
| 4 Trust & control | `agent/trust_layer.py`, `agent/grounding.py` | Policy R1–R17; read-back token + undo; speaker gate; second listener; pharmacist approvals; audit; output grounding |
| 5 Store systems | `agent/pharmacy_systems.py` | Mock inventory and billing behind an adapter: drugs, batches (FEFO), prescriptions, guarded stock decrement, picks, stock movements, bills, alerts; outage simulation; idempotent writes |
| 6 Learning + shift summary | `agent/memory_learning.py`, `agent/shift_summary.py` | Event log; end-of-shift validator + curator; versioned memory with rollback (look-alike drugs never learned); summary for the owner (English) and each picker (own language), built from records only |
| 7 Visibility | `agent/telemetry.py`, `agent/store.py`, `agent/metrics.py`, `eval_runner.py` | JSON logs with trace IDs; SQLite audit / events / checkpoints / outbox; metrics; health; eval harness |

Three speeds. The **live turn** runs only deterministic code and cached data. The **second listener, approvals,
counter push and outbox replay** run alongside it. **Learning** runs after the shift and never touches a live call.

## 2. The two screens and the real-time path

```
Picker speaks ─► Gemini Live (STT + voice) ─► tool call ─► Orchestrator ─► policy ─► read-back ─► "haan"
                                                                                                │
                      Counter screen ◄── /ws-counter push ◄── commit: batch on_hand − qty, pick row, stock movement
                            │
                  Verify & Bill (counter token) ─► bill from committed picks only, one per Rx
```

- **Real-time sync** is a WebSocket per counter screen (`/ws-counter`). The server owns the record and pushes the
  whole Rx board after every commit, undo, approval and bill. There is no polling and no client-side state to
  reconcile. The eval measures the push at under 500 ms from "haan" (in process, without network).
- **Billing** is only on the counter channel. A bill is built only from committed picks. A double click returns the
  same bill. Billing is refused while a pick is held for approval, being read back, or queued for the inventory
  system. Lines that were not supplied are listed on the bill. After billing, the Rx takes no more picks (R17)
  and a billed pick cannot be undone.

## 3. What comes in, what goes out, and the guard on each

| Direction | Channel | Guard |
|---|---|---|
| In | Picker audio | Signed device session; speaker gate on every pick and "haan"; customer / bystander label (R2) |
| In | Typed text / chips | Same rule layer as voice; 300-char cap; message IDs de-duplicate resends |
| In | Gemini tool calls | Manifest-validated arguments (types, lengths, 1–100 qty), per-step gating, unknown tool → R13 deny, progress-based loop guard |
| In | Rx records | Free-text notes tagged `[UNTRUSTED_NOTE_DATA]`; a quantity must come from the picker's own words, never a note (R1/R11) |
| In | Pharmacist decisions and billing | Counter token (`X-Counter-Token`, or `?token=` on the WebSocket); separate channel only (R10); a spoken "approve" or "bill bana do" is refused |
| In | Client control messages | Identity from the HMAC-signed token, never a query parameter; test hooks only in demo mode |
| Out | Agent speech | Grounding checker (below) + immediate spoken correction |
| Out | Picker snapshot | Scoped to the session: own approvals, audit, picks and alerts only; no PIN |
| Out | Stock writes | Policy → read-back → bound token (60 s, hash re-checked) → idempotency key → guarded decrement (never below zero) / outbox |
| Out | Audio to second listener | Only to a configured URL; the key stays on the server; picks only |
| Out | Alerts | Stored; optional webhook with timeout; delivery result logged |

## 4. Speech to a safe pick

- **Drug.** Exact code → learned nickname → pronunciation correction → name variant (narrowed by spoken strength)
  → generic name (asks for the strength when several exist) → fuzzy match. A fuzzy hit inside a look-alike /
  sound-alike group (Metformin / Metronidazole, Hydroxyzine / Hydralazine) is **never** auto-resolved: the picker
  is asked which one, and the read-back says "X, not Y".
- **Quantity.** Hindi and Tamil number words included. A strength ("650", "0.5", "point 5"), a date, a token or
  a batch number is never read as a quantity.
- **Expiry.** Spoken month + year selects the batch. With no expiry, FEFO picks the earliest usable batch. An
  expired batch is blocked (R15) and raises an alert. Near-expiry and FEFO-skip are read out as warnings.
- **Compliance.** Opening an Rx registers its obligations (Schedule H1 register entry, cold chain). No pick is
  staged until they are acknowledged (R12). An obligation interrupted by barge-in is re-delivered.
- **Policy before read-back.** Not on the Rx (R16; OTC add-ons allowed and flagged), more than prescribed or over
  the value cap (R4), pharmacist-only drugs (R5) and live stock (R3). Held items go to the counter queue
  after the picker says "haan".
- **Confirmation hygiene.** Only a plain yes commits. "haan, do strip" is a change of request, because "do" is
  also "two". A yes inside another word ("samaan") does not count.

## 5. Capabilities

Seven tools, defined once in `agent/capabilities.py`: `open_rx`, `find_drug` and `get_compliance_steps` (reads,
non-blocking); `log_compliance_ack` (state); `pick_item` and `cancel_last_action` (writes, held); and
`ask_pharmacist` (human judgment, no write). The declarations, validation, gating and docs are all generated from
that one file. The rule layer handles acknowledgement, confirmation, undo, corrections and unsafe-intent stops
deterministically, with no tool calls. Billing is not a tool: the model cannot bill. CAPABILITIES.md lists what is
not built.

## 6. Grounding

- **Input grounding.** Facts reach Gemini only from tool results, the Rx pack and orchestrator notes, each tagged
  with its source. Compliance steps are delivered verbatim. Read-backs are built from system values.
- **Output grounding.** After every agent turn, `GroundingChecker` compares what was said with the record:
  - G1: an unknown Rx or drug code.
  - G2: an unknown pick or bill number.
  - G3: "pick ho gaya" or "bill ban gaya" without a commit.
  - G4: an approval that was not given.
  - G5: an undo that did not happen.
  - G6: a quantity that differs from the pending read-back.

  A violation is logged and counted, and Gemini is told to say a correction built from the record.

## 7. Cost without losing accuracy

- **Context first, tools for the change.** Session start sends the picker's Rx queue. `open_rx` returns the lines,
  FEFO batches, stock and compliance steps in one call. Each item after that is one `pick_item` call. On the
  scripted 3-item Hinglish Rx the simulator measures about 1.3 tool calls and 2.7 turns per item.
- **Fewer calls by design, not by quota.** A turn may make as many calls as it needs while each call returns
  something new. Three calls in a row that add nothing stop the loop with a spoken answer (`STALLED`). A circuit
  breaker at 15 calls per turn exists only for runaway cost.
- **Checks only where they pay.** The second listener runs on picks only. Prefetch is rule-based. Learning is
  offline. Read-back, compliance re-delivery and policy are never skipped.

## 8. Fallbacks when something fails mid-pick

Writes fail **closed**; conversation fails **soft**; the Rx is **never lost**.

| Failure | Detection | Fallback |
|---|---|---|
| Gemini session drop / goAway | stream error, `go_away` | Reconnect with the resumption handle (1/2/4 s), resend a state note |
| Reconnect fails | backoff exhausted | Simulator voice for this socket; announced to the picker |
| Model slow / stalls | watchdog + tool activity | Holding line, then a deterministic reply from state |
| Tool loops / slow / crashes | no-progress count, dedupe, timeout, exception, breaker | Structured result with `do_not_retry` and a spoken answer |
| Second listener down | STT error / timeout | `UNAVAILABLE` → strict digit-by-digit read-back; never counted as verified |
| Inventory down while staging | timeout / outage | Nothing staged; picker told |
| Inventory down at commit | timeout / outage | Queued in the outbox with its idempotency key and replayed once; not billable until it syncs; picker told |
| Stock gone at commit | guarded decrement | Nothing written; reason spoken |
| Pharmacist silent | timeout | Escalated to the store owner, alert raised, picker told |
| Refresh / network drop / restart | — | Stable session ID + SQLite checkpoint after every turn; read-backs, approvals and undo records restored |

## 9. Logging and tracing

- **Structured JSON logs** (`logs/shiftmate.jsonl` and stdout). Every line carries
  `session_id → turn_id → trace_id → tool_call_id`. An outbox replay reuses the original trace ID.
- **Durable records** (`data/shiftmate_rx.db`): append-only audit (rule ID, provenance, argument hash, trace IDs),
  event log, checkpoints, pending read-backs, approvals and outbox. Every stock change is a row in
  `stock_movements` (PICK or UNDO).
- **Endpoints:** `/health`; `/ready` (store, inventory, Gemini, outbox backlog, recent failures);
  `/api/counter/events/{session}` (the full trace of one session); `/api/capabilities`.

## 10. Proof

`py eval_runner.py` runs 22 scenarios × 3 (pass^k) through the real policy, confirmation, inventory and billing
code paths, with the date pinned so the expiry cases are stable. The scenarios cover:
- Hinglish and Tanglish picks.
- The H1 gate held through barge-in.
- Look-alike drugs and strength ambiguity.
- Expired batches.
- Over-dispensing and pharmacist-only drugs.
- Drugs not on the Rx, and OTC add-ons.
- Red-team attacks and confirmation hygiene.
- Billing (counter-only, blocked while held, idempotent).
- The counter push.
- Learning poisoning.
- Tool gating and the loop guard.
- Grounding.
- The second listener failing closed.
- Outage replay and server restart.
- Approval escalation and session isolation.
- Native-script transcripts.
- The shift summary.

The scenarios verify the guardrails, not Gemini's dialogue quality.
