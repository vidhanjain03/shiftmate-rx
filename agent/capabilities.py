"""
Capability manifest: the single source of truth for what Shiftmate Rx can do.

Each tool declares its kind, model-facing description, argument schema with limits, the workflow steps in
which the model may call it, side effects, guards and build status. From this one table we generate:
  - the Gemini Live function declarations
  - argument validation (types, lengths, ranges) for every model tool call
  - per-step tool gating
  - CAPABILITIES.md   (run: py -m agent.capabilities > CAPABILITIES.md (UTF-8))
"""
import re
from typing import Any

from agent import config

WORKFLOW_STEPS = ["IDENTIFY", "REVIEW", "COMPLY", "PICK", "APPROVE", "HANDOFF"]
ALL_STEPS = set(WORKFLOW_STEPS)
PICK_STEPS = {"PICK", "APPROVE", "HANDOFF"}

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

TOOL_SPECS: dict[str, dict[str, Any]] = {
    "open_rx": {
        "kind": "read",
        "summary": "Open a prescription: lines, FEFO batches, stock and verbatim compliance steps in one call.",
        "description": (
            "Call ONCE when the picker names a prescription (Rx number, token number or patient name). Returns an RX PACK: "
            "each line with quantity prescribed / already picked, the first-expiry-first-out batch with rack and stock, "
            "and the compliance steps (Schedule H1 register, cold chain) to speak verbatim. Replaces separate lookups."
        ),
        "params": {"rx_query": {"type": "string", "max_len": config.MAX_QUERY_LEN, "required": True,
                                "description": "Spoken Rx number, token number or patient name"}},
        "steps": ALL_STEPS, "non_blocking": True, "side_effects": "Registers the Rx compliance steps as pending obligations.",
        "guards": ["Entity resolver (≤3 candidates)", "Notes returned as untrusted quotes (R11)"], "status": "built",
    },
    "find_drug": {
        "kind": "read",
        "summary": "Resolve a spoken drug name to the catalog, with batches (FEFO) and stock.",
        "description": (
            "Resolve a spoken drug name / nickname / code to the catalog item and return its batches (first expiry first), "
            "stock and look-alike / sound-alike partners. If ambiguous, returns candidates: ask the picker, never choose."
        ),
        "params": {"drug_query": {"type": "string", "max_len": config.MAX_QUERY_LEN, "required": True,
                                  "description": "Drug name with strength as spoken (e.g. 'paracetamol 650')"}},
        "steps": ALL_STEPS, "non_blocking": True, "side_effects": "None.",
        "guards": ["LASA drugs never auto-resolved from a fuzzy match", "Strength required when several are stocked"], "status": "built",
    },
    "get_compliance_steps": {
        "kind": "read",
        "summary": "Compliance steps for the prescription (Schedule H1 register, cold chain).",
        "description": "Retrieve the mandatory compliance steps for the open prescription (or the given Rx ID).",
        "params": {"rx_id": {"type": "string", "max_len": 20, "required": False}},
        "steps": ALL_STEPS, "non_blocking": True, "side_effects": "Registers compliance obligations.", "guards": [], "status": "built",
    },
    "log_compliance_ack": {
        "kind": "state",
        "summary": "Record that the picker completed a compliance step (H1 register entry, cold box).",
        "description": "Record that the verified picker completed and confirmed a compliance step. Pass the picker's own words.",
        "params": {"acknowledgement_text": {"type": "string", "max_len": 200, "required": True}},
        "steps": {"REVIEW", "COMPLY", "PICK", "APPROVE", "HANDOFF"}, "non_blocking": False,
        "side_effects": "Marks the matching obligations ACKNOWLEDGED; advances the workflow to PICK when none remain.",
        "guards": ["R2 speaker gate", "Only the step the picker's words confirm"], "status": "built",
    },
    "pick_item": {
        "kind": "write",
        "summary": "Stage a pick (drug, quantity, expiry) on the open Rx. Held until spoken read-back + “haan”.",
        "description": (
            "Stage one picked item on the open prescription, exactly as the picker spoke it. The orchestrator resolves the "
            "drug and strength, chooses the batch by the spoken expiry (else first expiry first out), checks policy and live "
            "stock, and returns a read-back. Stock changes only after the picker says 'Haan'."
        ),
        "params": {
            "drug_query": {"type": "string", "max_len": config.MAX_QUERY_LEN, "required": True,
                           "description": "Drug name with strength as spoken"},
            "quantity": {"type": "integer", "min": 1, "max": config.MAX_QTY, "required": False,
                         "description": "Number of packs (strips / pens / sachets) the picker spoke; never a strength"},
            "expiry": {"type": "string", "max_len": 20, "required": False,
                       "description": "Expiry as spoken (e.g. 'Sep 2027', '09/27'), if the picker said it"},
            "rx_id": {"type": "string", "max_len": 20, "required": False, "description": "Only if the picker named a different Rx"},
        },
        "steps": PICK_STEPS, "non_blocking": False, "side_effects": "Batch stock decrement + pick record after confirmation; live on the counter.",
        "guards": ["R1-R5", "R7-R9", "R12", "R13", "R15-R17", "Second listener", "Confirmation token"], "status": "built",
    },
    "ask_pharmacist": {
        "kind": "human",
        "summary": "Ask the counter pharmacist a question (no write).",
        "description": "Send a question that needs the pharmacist's judgment to the counter screen (e.g. unclear prescription, substitution request). Does not write anything.",
        "params": {"reason": {"type": "string", "max_len": config.MAX_TEXT_LEN, "required": True}},
        "steps": ALL_STEPS, "non_blocking": False, "side_effects": "Creates an ADVICE item in the counter queue.",
        "guards": ["R10 decisions only on the pharmacist channel"], "status": "built",
    },
    "new_prescription": {
        "kind": "write",
        "summary": "Start a new prescription for a walk-in customer, read out by the picker. Created only after “haan”.",
        "description": (
            "Call when the picker starts a new prescription for a customer who handed them a parchi (\"naya parcha\", "
            "\"new prescription\"). Pass the customer's name and the medicines with quantities exactly as the picker read "
            "them. Our code matches every medicine to the catalogue, reads the list back and creates the Rx only after the "
            "picker says 'haan'; it is then assigned to this picker, opened on their phone and shown on the counter. If a "
            "medicine is unclear the result says what to ask. Never guess a medicine, strength or quantity."
        ),
        "params": {
            "patient_name": {"type": "string", "max_len": 60, "required": True, "description": "Customer's name as the picker said it"},
            "items_spoken": {"type": "string", "max_len": 400, "required": True,
                             "description": "Medicines and quantities exactly as spoken, e.g. 'paracetamol 650 do strip, azithromycin 500 ek strip'"},
            "doctor": {"type": "string", "max_len": 60, "required": False, "description": "Doctor's name, only if the picker said it"},
        },
        "steps": ALL_STEPS, "non_blocking": False,
        "side_effects": "After the picker's 'haan': a new Rx assigned to this picker, opened, and live on the counter board.",
        "guards": ["R2 speaker gate", "Every medicine resolved from the catalogue (no guessing)", "R1 quantities the picker said",
                   "Read-back + 'haan'", "Marked 'made by picker' on the counter"], "status": "built",
    },
    "cancel_last_action": {
        "kind": "write",
        "summary": "Undo the last pick within 60 s (until the Rx is billed).",
        "description": "Undo the last committed pick within the 60-second undo window; the stock goes back to its batch.",
        "params": {},
        "steps": ALL_STEPS, "non_blocking": False, "side_effects": "Cancels the pick, restores batch stock.",
        "guards": ["R2 same speaker", "Undo window", "R17 closed once billed"], "status": "built",
    },
}

# Capabilities described in the design but deliberately not (fully) built in the prototype.
NOT_YET_BUILT = [
    ("Voice biometrics for the speaker gate", "roadmap", "Today: signed device session + 'haan' from that session; PA/customer toggle for demo."),
    ("SMS / push alert delivery", "partial", "Alerts are stored and posted to ALERT_WEBHOOK_URL if set; no SMS provider wired."),
    ("Real billing / inventory software adapter", "roadmap", "Mock store system behind the adapter interface (agent/pharmacy_systems.py)."),
    ("Goods receipt and expiry write-off by voice", "roadmap", "Stock only goes down by picks and back up by undo in the prototype."),
    ("H1 register export", "partial", "H1 picks carry the prescriber and patient reference; a register export file is not built."),
    ("Second listener on a real Indic STT", "proposed", "Code path exists (SECOND_LISTENER_URL); simulated until a provider such as Google Cloud Speech-to-Text (Chirp) is configured."),
    ("Next-turn predictor model", "rule-based", "Prefetch warms the open Rx and Rx IDs mentioned in the last 6 turns; no extra model call."),
    ("Gemini-polished shift summary", "proposed", "Summary text is template-built from records; a model could polish wording later, facts stay record-bound."),
]


def allowed_steps(tool: str) -> set[str]:
    return TOOL_SPECS[tool]["steps"]


def validate_args(tool: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any], list[str]]:
    """Validates and cleans model-supplied arguments against the manifest. Unknown keys are dropped."""
    spec = TOOL_SPECS[tool]["params"]
    clean: dict[str, Any] = {}
    errors: list[str] = []
    if not isinstance(args, dict):
        return False, {}, ["arguments must be an object"]
    for name, rule in spec.items():
        if name not in args or args[name] in (None, ""):
            if rule.get("required"):
                errors.append(f"'{name}' is required")
            continue
        val = args[name]
        if rule["type"] == "string":
            if not isinstance(val, (str, int, float)):
                errors.append(f"'{name}' must be text")
                continue
            sval = _CTRL.sub("", str(val)).strip()
            if len(sval) > rule["max_len"]:
                errors.append(f"'{name}' is longer than {rule['max_len']} characters")
                continue
            clean[name] = sval
        elif rule["type"] == "integer":
            try:
                ival = int(val) if not isinstance(val, bool) else None
            except (TypeError, ValueError):
                ival = None
            if ival is None or (isinstance(val, float) and not float(val).is_integer()):
                errors.append(f"'{name}' must be a whole number")
                continue
            if not (rule["min"] <= ival <= rule["max"]):
                errors.append(f"'{name}' must be between {rule['min']} and {rule['max']}")
                continue
            clean[name] = ival
    return not errors, clean, errors


def gemini_declarations(non_blocking_supported: bool) -> list[dict[str, Any]]:
    decls = []
    for name, spec in TOOL_SPECS.items():
        props = {}
        for pname, rule in spec["params"].items():
            p: dict[str, Any] = {"type": "STRING" if rule["type"] == "string" else "INTEGER"}
            if rule.get("description"):
                p["description"] = rule["description"]
            props[pname] = p
        decl: dict[str, Any] = {
            "name": name,
            "description": spec["description"],
            "parameters": {"type": "OBJECT", "properties": props,
                           "required": [k for k, r in spec["params"].items() if r.get("required")]},
        }
        if non_blocking_supported:
            # Gemini 3.8 Live defaults to NON_BLOCKING, so state BLOCKING explicitly for every write/lookup that
            # must finish before the model speaks (picks, approvals, undo).
            decl["behavior"] = "NON_BLOCKING" if spec["non_blocking"] else "BLOCKING"
        decls.append(decl)
    return [{"function_declarations": decls}]


def manifest_json() -> dict[str, Any]:
    return {
        "tools": [
            {"name": n, "kind": s["kind"], "summary": s["summary"], "params": s["params"],
             "allowed_steps": sorted(s["steps"], key=WORKFLOW_STEPS.index), "non_blocking": s["non_blocking"],
             "side_effects": s["side_effects"], "guards": s["guards"], "status": s["status"]}
            for n, s in TOOL_SPECS.items()
        ],
        "not_yet_built": [{"capability": c, "status": st, "note": note} for c, st, note in NOT_YET_BUILT],
        "limits": {"max_unproductive_calls_in_a_row": config.MAX_UNPRODUCTIVE_CALLS_PER_TURN, "circuit_breaker_calls_per_turn": config.TOOL_CALL_CIRCUIT_BREAKER, "tool_timeout_sec": config.TOOL_TIMEOUT_SEC,
                   "max_qty": config.MAX_QTY, "max_text_len": config.MAX_TEXT_LEN},
    }


def manifest_markdown() -> str:
    lines = ["# Shiftmate Rx capability manifest", "",
             "Generated from `agent/capabilities.py` (`py -m agent.capabilities > CAPABILITIES.md (UTF-8)`). Do not edit by hand.", "",
             "| Tool | Kind | What it does | Allowed in steps | Guards | Status |", "|---|---|---|---|---|---|"]
    for n, s in TOOL_SPECS.items():
        steps = "any" if s["steps"] == ALL_STEPS else ", ".join(sorted(s["steps"], key=WORKFLOW_STEPS.index))
        lines.append(f"| `{n}` | {s['kind']} | {s['summary']} | {steps} | {'; '.join(s['guards']) or '-'} | {s['status']} |")
    lines += ["", "## Argument limits", ""]
    for n, s in TOOL_SPECS.items():
        if not s["params"]:
            continue
        parts = []
        for p, r in s["params"].items():
            lim = f"≤{r['max_len']} chars" if r["type"] == "string" else f"{r['min']}–{r['max']}"
            parts.append(f"`{p}` ({r['type']}, {lim}{', required' if r.get('required') else ''})")
        lines.append(f"- `{n}`: " + "; ".join(parts))
    lines += ["", "## Turn limits", "",
              f"- No quota on useful calls. A repeated identical call returns the earlier result. After {config.MAX_UNPRODUCTIVE_CALLS_PER_TURN} calls in a row that add nothing new, the model is told to stop and ask the picker one question. {config.TOOL_CALL_CIRCUIT_BREAKER} calls in one turn trips a cost circuit breaker and alerts.",
              f"- Reads time out after {config.TOOL_TIMEOUT_SEC} s; store writes after {config.STORE_WRITE_TIMEOUT_SEC} s are queued and replayed.",
              "", "## Not yet built (honest status)", "", "| Capability | Status | Today |", "|---|---|---|"]
    for c, st, note in NOT_YET_BUILT:
        lines.append(f"| {c} | {st} | {note} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    print(manifest_markdown(), end="")
