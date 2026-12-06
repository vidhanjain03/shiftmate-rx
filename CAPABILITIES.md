# Shiftmate Rx capability manifest

Generated from `agent/capabilities.py` (`py -m agent.capabilities > CAPABILITIES.md (UTF-8)`). Do not edit by hand.

| Tool | Kind | What it does | Allowed in steps | Guards | Status |
|---|---|---|---|---|---|
| `open_rx` | read | Open a prescription: lines, FEFO batches, stock and verbatim compliance steps in one call. | any | Entity resolver (≤3 candidates); Notes returned as untrusted quotes (R11) | built |
| `find_drug` | read | Resolve a spoken drug name to the catalog, with batches (FEFO) and stock. | any | LASA drugs never auto-resolved from a fuzzy match; Strength required when several are stocked | built |
| `get_compliance_steps` | read | Compliance steps for the prescription (Schedule H1 register, cold chain). | any | - | built |
| `log_compliance_ack` | state | Record that the picker completed a compliance step (H1 register entry, cold box). | REVIEW, COMPLY, PICK, APPROVE, HANDOFF | R2 speaker gate; Only the step the picker's words confirm | built |
| `pick_item` | write | Stage a pick (drug, quantity, expiry) on the open Rx. Held until spoken read-back + “haan”. | PICK, APPROVE, HANDOFF | R1-R5; R7-R9; R12; R13; R15-R17; Second listener; Confirmation token | built |
| `ask_pharmacist` | human | Ask the counter pharmacist a question (no write). | any | R10 decisions only on the pharmacist channel | built |
| `new_prescription` | write | Start a new prescription for a walk-in customer, read out by the picker. Created only after “haan”. | any | R2 speaker gate; Every medicine resolved from the catalogue (no guessing); R1 quantities the picker said; Read-back + 'haan'; Marked 'made by picker' on the counter | built |
| `cancel_last_action` | write | Undo the last pick within 60 s (until the Rx is billed). | any | R2 same speaker; Undo window; R17 closed once billed | built |

## Argument limits

- `open_rx`: `rx_query` (string, ≤80 chars, required)
- `find_drug`: `drug_query` (string, ≤80 chars, required)
- `get_compliance_steps`: `rx_id` (string, ≤20 chars)
- `log_compliance_ack`: `acknowledgement_text` (string, ≤200 chars, required)
- `pick_item`: `drug_query` (string, ≤80 chars, required); `quantity` (integer, 1–100); `expiry` (string, ≤20 chars); `rx_id` (string, ≤20 chars)
- `ask_pharmacist`: `reason` (string, ≤300 chars, required)
- `new_prescription`: `patient_name` (string, ≤60 chars, required); `items_spoken` (string, ≤400 chars, required); `doctor` (string, ≤60 chars)

## Turn limits

- No quota on useful calls. A repeated identical call returns the earlier result. After 3 calls in a row that add nothing new, the model is told to stop and ask the picker one question. 15 calls in one turn trips a cost circuit breaker and alerts.
- Reads time out after 2.5 s; store writes after 3.0 s are queued and replayed.

## Not yet built (honest status)

| Capability | Status | Today |
|---|---|---|
| Voice biometrics for the speaker gate | roadmap | Today: signed device session + 'haan' from that session; PA/customer toggle for demo. |
| SMS / push alert delivery | partial | Alerts are stored and posted to ALERT_WEBHOOK_URL if set; no SMS provider wired. |
| Real billing / inventory software adapter | roadmap | Mock store system behind the adapter interface (agent/pharmacy_systems.py). |
| Goods receipt and expiry write-off by voice | roadmap | Stock only goes down by picks and back up by undo in the prototype. |
| H1 register export | partial | H1 picks carry the prescriber and patient reference; a register export file is not built. |
| Second listener on a real Indic STT | proposed | Code path exists (SECOND_LISTENER_URL); simulated until a provider such as Google Cloud Speech-to-Text (Chirp) is configured. |
| Next-turn predictor model | rule-based | Prefetch warms the open Rx and Rx IDs mentioned in the last 6 turns; no extra model call. |
| Gemini-polished shift summary | proposed | Summary text is template-built from records; a model could polish wording later, facts stay record-bound. |
