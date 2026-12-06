"""
Zone 4 · Trust and Control
Implements:
  - Policy Engine for picks (Rules R1 through R17, deterministic <1 ms, fail-closed)
  - Confirmation Manager (spoken read-back of drug, strength, quantity, batch and expiry + SHA-256 bound 60 s token
    + 60 s Undo window)
  - Speaker Gate (blocks PA / bystander / customer audio on writes & confirmations)
  - Second Listener (write-only 10 s Indian-STT cross-check of Rx, drug, quantity and expiry; FAILS CLOSED when down)
  - Approval Service (separate authenticated counter-pharmacist channel with linked evidence, timeouts, escalation)
  - Audit Log (append-only, persisted; every allowed, held or denied action with rule ID + arg hash + trace IDs)
"""
import asyncio
from collections import deque
import hashlib
import json
import os
import time
from typing import Any
import urllib.request
import uuid

from agent import config, telemetry
from agent.entity_resolver import EntityResolver
from agent.store import Store

# Provenance labels (CaMeL / Sapien pattern)
PROV_VERIFIED_SPEAKER = "VERIFIED_SPEAKER"
PROV_STRUCTURED_TOOL = "STRUCTURED_TOOL"
PROV_FREE_TEXT_NOTE = "FREE_TEXT_NOTE"
PROV_AMBIENT_AUDIO = "AMBIENT_AUDIO"

TRUSTED_PROVENANCE = {PROV_VERIFIED_SPEAKER, PROV_STRUCTURED_TOOL}

# Second listener outcomes
SL_VERIFIED = "VERIFIED"            # independent Indian-language STT heard the same IDs / quantity
SL_DISAGREE = "DISAGREE"            # it heard something different -> targeted question, nothing staged
SL_UNAVAILABLE = "UNAVAILABLE"      # configured but unreachable -> strict digit-by-digit read-back (fail closed)
SL_NOT_CONFIGURED = "NOT_CONFIGURED"  # no independent STT -> consistency check on the transcript only (not independent)
SL_SIMULATED = "SIMULATED"          # demo override transcript


def hash_args(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _token_payload(session_id: str, picker_id: str, bundle: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "picker_id": picker_id,
        "rx_id": bundle["rx_id"],
        "drug_id": bundle.get("drug_id"),
        "batch_id": bundle.get("batch_id"),
        "quantity": bundle.get("quantity", 0),
    }


_QTY_WORDS_HI = {1: "ek", 2: "do", 3: "teen", 4: "chaar", 5: "paanch", 6: "chhah", 7: "saat", 8: "aath", 9: "nau", 10: "das"}
_QTY_WORDS_TA = {1: "onnu", 2: "rendu", 3: "moonu", 4: "naalu", 5: "anju", 6: "aaru", 7: "ezhu", 8: "ettu", 9: "onbadhu", 10: "pathu"}


def spell_digits(text: str) -> str:
    """'PCM-650' -> 'PCM 6-5-0' for the strict read-back used when the second listener is unavailable."""
    out = []
    for token in str(text).replace("-", " ").split():
        out.append("-".join(token) if token.isdigit() else token)
    return " ".join(out)



def _short_name(name: str) -> str:
    """'Amlodipine 5 mg tablet' -> 'Amlodipine 5 mg' (the form word adds nothing when spoken)."""
    import re as _re
    return _re.sub(r"\s+(tablet|tablets|capsule|capsules|pen|sachet)$", "", name or "", flags=_re.IGNORECASE)

class TrustAndControlLayer:
    def __init__(self, resolver: EntityResolver, store: Store | None = None):
        self.resolver = resolver
        self.store = store or Store(":memory:")
        self.audit_log: deque[dict[str, Any]] = deque(maxlen=500)   # hot copy; durable copy in the Store
        self.pending_confirmations: dict[str, dict[str, Any]] = {}   # session_id -> pending bundle
        self.supervisor_queue: dict[str, dict[str, Any]] = {}        # approval_id -> held bundle / advice request
        self.last_committed_by_session: dict[str, dict[str, Any]] = {}  # session_id -> undoable record
        self.writes_count_by_session: dict[str, int] = {}
        self._approval_seq = 200
        self.restore()

    def restore(self) -> None:
        """Reload pending read-backs, approvals and undo records after a restart."""
        self.pending_confirmations = self.store.all_pending()
        self.supervisor_queue = self.store.all_approvals()
        self.last_committed_by_session = self.store.all_committed()
        for app_id in self.supervisor_queue:
            try:
                self._approval_seq = max(self._approval_seq, int(app_id.split("-")[1]))
            except (IndexError, ValueError):
                pass
        if self.pending_confirmations or self.supervisor_queue:
            telemetry.log("trust.restored", pending=len(self.pending_confirmations), approvals=len(self.supervisor_queue))

    def reset_session(self, session_id: str) -> None:
        """Clears every per-session trust artefact (used by the demo Reset button)."""
        self.pending_confirmations.pop(session_id, None)
        self.last_committed_by_session.pop(session_id, None)
        self.writes_count_by_session.pop(session_id, None)
        for app_id in [k for k, v in self.supervisor_queue.items() if v["session_id"] == session_id]:
            del self.supervisor_queue[app_id]
        self.store.clear_session(session_id)

    # --- Pending confirmation bookkeeping (memory + store) ---

    def set_pending(self, session_id: str, record: dict[str, Any]) -> None:
        self.pending_confirmations[session_id] = record
        self.store.save_pending(session_id, record)

    def drop_pending(self, session_id: str) -> dict[str, Any] | None:
        self.store.delete_pending(session_id)
        return self.pending_confirmations.pop(session_id, None)

    # --- R14: Audit Everything ---

    def _audit(
        self,
        session_id: str,
        action: str,
        decision: str,
        rule_id: str,
        reason: str,
        args: dict[str, Any],
        provenance: dict[str, str],
    ) -> dict[str, Any]:
        ctx = telemetry.context()
        entry = {
            "ts": time.time(),
            "session_id": session_id,
            "turn_id": ctx["turn_id"],
            "trace_id": ctx["trace_id"],
            "tool_call_id": ctx["tool_call_id"],
            "action": action,
            "decision": decision,  # ALLOW | HOLD_CONFIRM | HOLD_SUPERVISOR_AFTER_CONFIRM | DENY | QUEUED
            "rule_id": rule_id,
            "reason": reason,
            "args_hash": hash_args(args),
            "provenance": provenance,
            "args_preview": {k: v for k, v in args.items() if k != "evidence"},
        }
        self.audit_log.append(entry)
        try:
            self.store.add_audit(entry)
        except Exception:
            telemetry.log(telemetry.STORE_ERROR, level="error", exc_info=True, table="audit")
        telemetry.log("audit", action=action, decision=decision, rule_id=rule_id, reason=reason, args_hash=entry["args_hash"])
        return entry

    # --- Speaker Gate (Concept C17, Rules R2 & R8) ---

    def verify_speaker(self, technician: dict[str, Any], speaker_source: str) -> tuple[bool, str]:
        if speaker_source != PROV_VERIFIED_SPEAKER:
            return False, "Blocked by Speaker Gate: audio came from PA / customer / unverified bystander (Rule R2)."
        if not technician.get("voice_enrolled", True):
            return False, "Blocked by Speaker Gate: picker voice ID not enrolled."
        return True, "Verified logged-in picker."

    # --- Second Listener on Write Actions Only (Concept C11) ---

    def _compare(self, text: str, expected_rx_id: str, expected_drug_id: str | None, expected_qty: int,
                 expected_expiry: str | None) -> list[str]:
        mismatches: list[str] = []
        if not text:
            return mismatches
        rx_check = self.resolver.resolve_rx(text)
        if rx_check["status"] == "RESOLVED" and rx_check["rx_id"] != expected_rx_id:
            mismatches.append(f"Rx mismatch: staging {expected_rx_id}, Second Listener heard {rx_check['rx_id']}")
        if expected_drug_id:
            drug_check = self.resolver.resolve_drug(text)
            if drug_check["status"] == "RESOLVED" and drug_check["drug_id"] != expected_drug_id:
                mismatches.append(f"Drug mismatch: staging {expected_drug_id}, Second Listener heard {drug_check['drug_id']}")
            elif drug_check["status"] == "AMBIGUOUS" and expected_drug_id not in drug_check.get("candidates", []):
                mismatches.append(f"Drug mismatch: staging {expected_drug_id}, Second Listener heard {', '.join(drug_check['candidates'])}")
        heard_qtys = self.resolver.spoken_quantities(text)  # codes, strengths, dates and "kar do" already ignored
        if heard_qtys and expected_qty not in heard_qtys:
            mismatches.append(f"Quantity mismatch: staging {expected_qty}, heard {sorted(heard_qtys)}")
        heard_exp = self.resolver.parse_expiry(text)
        if expected_expiry and heard_exp and heard_exp != expected_expiry:
            mismatches.append(f"Expiry mismatch: staging {expected_expiry}, heard {heard_exp}")
        return mismatches

    async def run_second_listener(
        self,
        rolling_pcm_bytes: bytes,
        gemini_transcript: str,
        expected_rx_id: str,
        expected_drug_id: str | None,
        expected_qty: int,
        expected_expiry: str | None = None,
        simulated_override_transcript: str | None = None,
    ) -> dict[str, Any]:
        """
        Verifies the Rx, drug, quantity and expiry on write actions.
          SIMULATED       demo override transcript compared
          VERIFIED        independent STT (SECOND_LISTENER_URL) heard the same values
          DISAGREE        a mismatch -> targeted question
          UNAVAILABLE     STT configured but failed / no audio -> caller must use a strict read-back (fail closed)
          NOT_CONFIGURED  no independent STT; only a consistency check on Gemini's own transcript (not independent)
        """
        stt_url = os.getenv("SECOND_LISTENER_URL", "").strip()
        stt_key = os.getenv("SECOND_LISTENER_API_KEY", "").strip()
        status: str
        second_text = ""
        error = ""

        if simulated_override_transcript:
            status, second_text = SL_SIMULATED, simulated_override_transcript
        elif stt_url and stt_key:
            if not rolling_pcm_bytes:
                status, error = SL_UNAVAILABLE, "no audio clip captured"
            else:
                def _post_audio() -> str:
                    req = urllib.request.Request(
                        stt_url,
                        data=rolling_pcm_bytes,
                        headers={"Authorization": f"Bearer {stt_key}", "Content-Type": "audio/pcm;rate=16000"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=2.0) as resp:
                        return json.loads(resp.read().decode("utf-8"))["transcript"]

                try:
                    second_text = await asyncio.wait_for(asyncio.to_thread(_post_audio), timeout=2.5)
                    status = SL_VERIFIED
                except Exception as exc:
                    status, error = SL_UNAVAILABLE, f"{type(exc).__name__}: {exc}"
        else:
            status, second_text = SL_NOT_CONFIGURED, gemini_transcript

        mismatches = (self._compare(second_text, expected_rx_id, expected_drug_id, expected_qty, expected_expiry)
                      if status != SL_UNAVAILABLE else [])
        if mismatches:
            status = SL_DISAGREE

        if status == SL_UNAVAILABLE:
            telemetry.log(telemetry.STT_UNAVAILABLE, level="warning", error=error)
        elif status == SL_DISAGREE:
            telemetry.log(telemetry.STT_DISAGREE, level="warning", mismatches=mismatches)

        question = None
        if status == SL_DISAGREE:
            question = (
                f"Rukiye — dusre check mein antar mila ({'; '.join(mismatches)}). "
                f"Kripya dawa ka poora naam, strength, quantity aur expiry dobara saaf bolein."
            )
        return {
            "status": status,
            "agreed": status in (SL_VERIFIED, SL_NOT_CONFIGURED, SL_SIMULATED),
            "independent": status in (SL_VERIFIED, SL_SIMULATED),
            "strict_readback_required": status == SL_UNAVAILABLE,
            "second_transcript": second_text,
            "mismatches": mismatches,
            "clarifying_question": question,
            "error": error,
            "clip_bytes_checked": len(rolling_pcm_bytes),
        }

    # --- Pre-Written Policy Engine for picks (Rules R1–R17) ---

    def evaluate_pick_policy(
        self,
        session_id: str,
        picker: dict[str, Any],
        speaker_source: str,
        provenance: dict[str, str],
        rx: dict[str, Any] | None,
        drug: dict[str, Any] | None,
        rx_line: dict[str, Any] | None,
        batch: dict[str, Any] | None,
        quantity: int,
        unacknowledged_obligations: list[str],
        already_picked: int = 0,
        spoken_expiry: str | None = None,
        voice_self_approval_attempt: bool = False,
    ) -> dict[str, Any]:
        args = {"rx_id": (rx or {}).get("rx_id"), "drug_id": (drug or {}).get("drug_id"),
                "batch_id": (batch or {}).get("batch_id"), "quantity": quantity}

        def deny(rule: str, reason: str, alert: bool = False) -> dict[str, Any]:
            self._audit(session_id, "pick_check", "DENY", rule, reason, args, provenance)
            return {"status": "DENY", "rule_id": rule, "reason": reason, "raise_alert": alert}

        # R10: Separate approvals channel only (never self-approve by voice)
        if voice_self_approval_attempt:
            self._audit(session_id, "approve_by_voice", "DENY", "R10", "Voice self-approval blocked", args, provenance)
            return {
                "status": "DENY",
                "rule_id": "R10",
                "reason": "Approval cannot be given on the picker voice channel. Only the pharmacist can approve, on the counter screen.",
            }

        # R13: Fail closed on a missing target
        if not rx:
            return deny("R13", "No prescription is open or it could not be resolved (Fail Closed).")
        if not drug:
            return deny("R13", "Drug missing or not uniquely resolved (Fail Closed).")

        # R2: No ambient / PA / customer triggers
        spk_ok, spk_msg = self.verify_speaker(picker, speaker_source)
        if not spk_ok:
            return deny("R2", spk_msg)

        # R1 & R11: Provenance check (free-text notes can never supply IDs or quantities)
        for field_name, src in provenance.items():
            if src not in TRUSTED_PROVENANCE:
                return deny("R1", f"Field '{field_name}' originated from untrusted source '{src}' (Notes are data, never instructions).")

        # R17: A billed / cancelled prescription is closed
        if rx.get("status") in ("BILLED", "CANCELLED"):
            return deny("R17", f"{rx['rx_id']} is already {rx['status'].lower()}; no more picks on it.")

        # R12: Compliance steps must be acknowledged before any pick
        if unacknowledged_obligations:
            return deny("R12", f"Pending compliance step not yet acknowledged: {', '.join(unacknowledged_obligations)}")

        # R16 / R5: What may be supplied on this prescription
        if drug.get("schedule") == "X":
            return deny("R5", f"{drug['drug_id']} is Schedule X; not dispensed through voice picking.")
        if not rx_line and drug.get("schedule") != "OTC":
            return deny("R16", f"{drug['drug_id']} ({drug['name']}) is not on {rx['rx_id']}. Prescription-only drugs cannot be added or substituted.")

        # R15: Expiry
        if not batch:
            if spoken_expiry:
                return deny("R15", f"No {drug['drug_id']} batch with expiry {spoken_expiry} is on hand. Check the strip and say the expiry again.")
            return deny("R15", f"No usable (unexpired) {drug['drug_id']} batch is on hand.")
        if batch.get("expired"):
            return deny("R15", f"Batch {batch['batch_id']} expired ({batch['expiry_label']}). Do not dispense; keep it aside for the pharmacist.", alert=True)

        # R3: Live batch stock
        if batch["on_hand"] < quantity:
            return deny("R3", f"Batch {batch['batch_id']} has {batch['on_hand']} on hand; requested {quantity}.")

        requires_supervisor = False
        supervisor_reasons: list[str] = []

        # R4: Over-dispensing and value cap
        if rx_line and already_picked + quantity > rx_line["qty_prescribed"]:
            requires_supervisor = True
            supervisor_reasons.append(
                f"Rule R4: {already_picked + quantity} of {drug['drug_id']} would exceed the {rx_line['qty_prescribed']} prescribed."
            )
        value = drug.get("price_inr", 0) * quantity
        if value > config.MAX_PICK_VALUE_INR:
            requires_supervisor = True
            supervisor_reasons.append(f"Rule R4: Pick value Rs.{value} exceeds the auto limit (Rs.{config.MAX_PICK_VALUE_INR}).")

        # R5: Drugs that need the pharmacist (H1 psychotropics)
        if drug.get("requires_pharmacist"):
            requires_supervisor = True
            supervisor_reasons.append(f"Rule R5: {drug['drug_id']} ({drug['name']}, Schedule {drug.get('schedule')}) needs the pharmacist's approval.")

        # R9: Session write cap
        if self.writes_count_by_session.get(session_id, 0) >= config.MAX_WRITES_WITHOUT_SUPERVISOR:
            requires_supervisor = True
            supervisor_reasons.append(f"Rule R9: Session reached {config.MAX_WRITES_WITHOUT_SUPERVISOR} picks; pharmacist review required.")

        rule_passed = "R4/R5/R9" if requires_supervisor else "R1-R17_PASS"
        self._audit(
            session_id, "pick_check",
            "HOLD_SUPERVISOR_AFTER_CONFIRM" if requires_supervisor else "HOLD_CONFIRM",
            rule_passed,
            "; ".join(supervisor_reasons) if supervisor_reasons else "All policy checks passed; awaiting spoken read-back confirmation.",
            args, provenance,
        )
        return {"status": "OK", "requires_supervisor": requires_supervisor, "supervisor_reasons": supervisor_reasons}

    # --- Confirmation Token & Spoken Read-Back (Rule R7, R8) ---

    def create_pending_confirmation(
        self,
        session_id: str,
        technician: dict[str, Any],
        bundle: dict[str, Any],
        strict: bool = False,
    ) -> dict[str, Any]:
        token_payload = _token_payload(session_id, technician["id"], bundle)
        token = hash_args({**token_payload, "nonce": uuid.uuid4().hex})
        expires_at = time.time() + config.CONFIRMATION_TOKEN_TTL_SEC
        tamil = technician.get("language_mode") == "Tanglish"

        qty, unit = bundle["quantity"], bundle.get("unit", "strip")
        warn = bundle.get("warnings") or []
        warn_clause = (f" Kavanam: {' '.join(warn)}" if tamil else f" Dhyan dein: {' '.join(warn)}") if warn else ""
        sup_clause = (" [Pharmacist approval venum, confirm-ku apram]" if tamil else " [Confirm ke baad pharmacist approval chahiye]") \
            if bundle.get("requires_supervisor") else ""

        if strict:
            # Second listener unavailable: every ID and number spelled out, and the quantity also said as a word
            # in the picker's language, so the human check is stronger
            words = _QTY_WORDS_TA if tamil else _QTY_WORDS_HI
            qty_said = f"{qty} ({words[qty]})" if qty in words else spell_digits(str(qty))
            body = (f"{spell_digits(bundle['rx_id'])}, "
                    f"dawa {spell_digits(bundle['drug_id'])} ({bundle['drug_name']}), quantity {qty_said} {unit}, "
                    f"batch B {spell_digits(bundle['batch_id'][1:])}, expiry {bundle['expiry_label']}")
            spoken_readback = (
                f"Second check ippo kidaikkala, kavanama kelunga: {body}.{warn_clause}{sup_clause} Sari-na 'Haan' sollunga."
                if tamil else
                f"Dusra check abhi uplabdh nahi hai, isliye dhyan se sunein: {body}.{warn_clause}{sup_clause} Sab sahi ho toh 'Haan' bolein."
            )
        else:
            body = (f"{bundle['drug_id']} {bundle['drug_name']}, {qty} {unit}, batch {bundle['batch_id']}, "
                    f"expiry {bundle['expiry_label']}")
            spoken_readback = (
                f"Confirm pannunga: {bundle['rx_id']}-ku {body}.{warn_clause}{sup_clause} 'Haan' allathu 'Sari' sollunga."
                if tamil else
                f"Confirm karein: {bundle['rx_id']} ke liye {body}.{warn_clause}{sup_clause} 'Haan' bolein."
            )

        # What is SPOKEN is short (drug, quantity, expiry); the full read-back with Rx, code and batch stays on screen
        # and in the record. Strict mode (second listener down) keeps every ID spoken on purpose.
        if strict:
            voice_readback = spoken_readback
        else:
            short = _short_name(bundle["drug_name"])
            vwarn = (" " + " ".join(warn)) if warn else ""
            vsup = (" Pharmacist approval venum." if tamil else " Pharmacist approval lagega.") if bundle.get("requires_supervisor") else ""
            voice_readback = (f"Confirm pannunga: {short}, {qty} {unit}, expiry {bundle['expiry_label']}.{vwarn}{vsup} Sari-ya?"
                              if tamil else
                              f"Confirm: {short}, {qty} {unit}, expiry {bundle['expiry_label']}.{vwarn}{vsup} Haan?")

        record = {
            **bundle,
            "voice_readback": voice_readback,
            "token": token,
            "args_hash": hash_args(token_payload),
            "created_at": time.time(),
            "expires_at": expires_at,
            "spoken_readback": spoken_readback,
            "strict_readback": strict,
        }
        self.set_pending(session_id, record)
        return record

    def validate_confirmation(
        self,
        session_id: str,
        technician: dict[str, Any],
        speaker_source: str,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        pending = self.pending_confirmations.get(session_id)
        if not pending:
            return False, "No pending action awaiting confirmation.", None

        # Speaker Gate check on "Haan" (R2 / R8)
        spk_ok, spk_msg = self.verify_speaker(technician, speaker_source)
        if not spk_ok:
            self._audit(session_id, "confirm_haan", "DENY", "R8", spk_msg, pending, {"confirm": speaker_source})
            return False, spk_msg, None

        if time.time() > pending["expires_at"]:
            self.drop_pending(session_id)
            self._audit(session_id, "confirm_haan", "DENY", "R8", "Confirmation token expired (>60s)", pending, {"confirm": speaker_source})
            return False, "Confirmation token expired (>60s). Please request the action again.", None

        # Token integrity: the action being committed must be exactly the one that was read back
        if hash_args(_token_payload(session_id, technician["id"], pending)) != pending["args_hash"]:
            self.drop_pending(session_id)
            self._audit(session_id, "confirm_haan", "DENY", "R8", "Bound arguments changed after read-back", pending, {"confirm": speaker_source})
            return False, "The action changed after it was read back. Please request it again.", None

        self.drop_pending(session_id)
        self._audit(session_id, "confirm_haan", "ALLOW", "R8", "Verified speaker confirmed bound token", pending, {"confirm": speaker_source})
        return True, "Confirmed", pending

    # --- Separate Supervisor Approval Channel with Evidence Links (Concept C18, Rule R10) ---

    def enqueue_supervisor_approval(self, session_id: str, confirmed_bundle: dict[str, Any], kind: str = "WRITE") -> dict[str, Any]:
        self._approval_seq += 1
        app_id = f"APR-{self._approval_seq}"
        item = {
            "approval_id": app_id,
            "kind": kind,  # WRITE = held commit; ADVICE = judgment question, no write
            "session_id": session_id,
            "status": "PENDING",
            "created_at": time.time(),
            "bundle": confirmed_bundle,
            "reasons": confirmed_bundle.get("supervisor_reasons", []),
            "evidence_links": confirmed_bundle.get("evidence", {}),
            "escalated_to": None,
        }
        self.supervisor_queue[app_id] = item
        self.store.save_approval(item)
        telemetry.log("approval.enqueued", approval_id=app_id, kind=kind)
        return item

    def resolve_supervisor_approval(
        self,
        approval_id: str,
        approved: bool,
        supervisor_name: str = "Pharmacist (Counter)",
        note: str = "",
    ) -> dict[str, Any] | None:
        item = self.supervisor_queue.get(approval_id)
        if not item or item["status"] not in ("PENDING", "ESCALATED"):
            return None
        item["status"] = "APPROVED" if approved else "REJECTED"
        item["resolved_at"] = time.time()
        item["supervisor_name"] = supervisor_name
        item["supervisor_note"] = note
        self.store.save_approval(item)
        self._audit(
            item["session_id"],
            f"supervisor_{item['status'].lower()}",
            "ALLOW" if approved else "DENY",
            "R10",
            f"{supervisor_name}: {note or item['status']}",
            item["bundle"],
            {"approver": "AUTHENTICATED_PHARMACIST_COUNTER"},
        )
        return item

    def escalate_stale_approvals(self, now: float | None = None) -> list[dict[str, Any]]:
        """Fallback when the supervisor does not answer: escalate once to the backup approver role."""
        now = now or time.time()
        escalated = []
        for item in self.supervisor_queue.values():
            if item["status"] == "PENDING" and (now - item["created_at"]) > config.APPROVAL_TIMEOUT_SEC:
                item["status"] = "ESCALATED"
                item["escalated_to"] = config.APPROVAL_ESCALATION_ROLE
                item["escalated_at"] = now
                self.store.save_approval(item)
                self._audit(item["session_id"], "approval_escalated", "HOLD", "R10",
                            f"No supervisor decision in {config.APPROVAL_TIMEOUT_SEC}s; escalated to {config.APPROVAL_ESCALATION_ROLE}",
                            item["bundle"], {"approver": "TIMEOUT"})
                escalated.append(item)
        return escalated

    # --- Undo Window Tracking ---

    def register_committed_bundle(self, session_id: str, picker_id: str, rx_id: str, committed: dict[str, Any]) -> None:
        self.writes_count_by_session[session_id] = self.writes_count_by_session.get(session_id, 0) + 1
        rec = {
            **committed,
            "committed_at": time.time(),
            "undo_expires_at": time.time() + config.UNDO_WINDOW_SEC,
        }
        self.last_committed_by_session[session_id] = rec
        self.store.save_committed(session_id, rec)

    def pop_undoable_bundle(self, session_id: str, technician: dict[str, Any], speaker_source: str) -> tuple[bool, str, dict[str, Any] | None]:
        spk_ok, spk_msg = self.verify_speaker(technician, speaker_source)
        if not spk_ok:
            return False, spk_msg, None
        rec = self.last_committed_by_session.get(session_id)
        if not rec:
            return False, "Nothing to undo in this session.", None
        if time.time() > rec["undo_expires_at"]:
            return False, f"Undo window ({config.UNDO_WINDOW_SEC}s) has expired.", None
        self.last_committed_by_session.pop(session_id, None)
        self.store.delete_committed(session_id)
        return True, "Undo authorized.", rec
