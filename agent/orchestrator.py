"""
Zone 3 · Orchestrator (Shiftmate Rx)
Implements:
  - Workflow State Machine (IDENTIFY -> REVIEW -> COMPLY -> PICK -> APPROVE -> HANDOFF), per-step tool gating
  - Compliance Obligation Tracker (Schedule H1 register, cold chain: PENDING -> DELIVERED -> ACKNOWLEDGED;
    re-delivered on barge-in)
  - Transcript Rule Layer (unsafe intent interjection, mid-turn corrections, spoken confirm/undo, voice billing blocked)
  - Tool Router: manifest-validated arguments, progress-based loop guard (dedupe + stall detection + circuit breaker),
    timeouts, structured errors
  - open_rx: one call returns the whole Rx pack (lines, FEFO batches, stock, verbatim compliance steps)
  - Pick staging: drug / strength / quantity / expiry resolved deterministically, policy R1-R17, second listener,
    read-back + bound token; commit only on a plain "haan"
  - Counter: live board, pharmacist approvals, one-click idempotent billing from committed picks only
  - Grounding: every agent reply is checked against the system of record; violations trigger a spoken correction
  - Resilience: checkpoints after every turn, write outbox with replay, approval timeouts, deterministic fallback replies
"""
import asyncio
from dataclasses import asdict, dataclass, field
import json
import re
import time
import wave
from typing import Any, Awaitable, Callable

from agent.counter_ops import CounterOpsMixin
from agent import capabilities, config, telemetry
from agent.capabilities import TOOL_SPECS, WORKFLOW_STEPS
from agent.context_composer import ContextComposer
from agent.entity_resolver import EntityResolver
from agent.grounding import GroundingChecker
from agent.memory_learning import MemoryAndLearningService
from agent.metrics import MetricsTracker
from agent.pharmacy_systems import PharmacyBusinessError, PharmacySystemAdapter, PharmacyUnavailable
from agent.prefetch import PrefetchEngine
from agent.store import Store
from agent.language import detect_language
from agent.script_normalizer import normalize_for_rules
from agent.shift_summary import build_shift_summary
from agent.trust_layer import (
    PROV_AMBIENT_AUDIO,
    PROV_FREE_TEXT_NOTE,
    PROV_STRUCTURED_TOOL,
    PROV_VERIFIED_SPEAKER,
    SL_UNAVAILABLE,
    TrustAndControlLayer,
)

NON_BLOCKING_TOOLS = {n for n, s in TOOL_SPECS.items() if s["non_blocking"]}
READ_TOOLS = {n for n, s in TOOL_SPECS.items() if s["kind"] == "read"}

NEXT_STEP_HINT = {
    "IDENTIFY": "Ask which prescription (Rx number, token or patient name), then call open_rx once.",
    "REVIEW": "Summarise the Rx in one sentence, then give any compliance step verbatim.",
    "COMPLY": "Give the compliance step verbatim and wait for the picker to confirm it. No picks yet.",
    "PICK": "For each item the picker speaks, call pick_item with drug, quantity and expiry as spoken; read back and wait for 'Haan'.",
    "APPROVE": "A pick is with the pharmacist. The picker may continue with other items. Do not promise approval.",
    "HANDOFF": "All lines are picked; the Rx is ready for billing at the counter. 'Undo' works for 60 seconds.",
}

_CORRECTION_RE = re.compile(r"\b(nahi|nahin|no|not|ille|illai|sorry|galat|wrong|change to|balki)\b")


# Sales, takings, profit and other staff's work are for the owner (Counter screen), not for a picker's phone
# Whole-shop questions (takings, who sold what). Only phrasings about the shop's day/week, so a picker's own
# "counter sale ke liye bhej do", "iska hisaab kar do" or "total bill kitna" still work as before.
_P = r"(aaj|aj|kal|today|yesterday|din|is hafte|hafte|week|mahine|month|poore din|pure din|dukaan|dukan|shop|total)"
OWNER_ONLY_RE = re.compile(
    rf"\b({_P} (ki |ka |ke |of )?(sales?|bikri|bikree|kamai|kamaai|collection|takings|revenue|turnover|galla|gallaa)"
    rf"|(sales?|bikri) (kitni|kitna|kitne|report|total|figure|hui|huyi|how much)|(kitni|kitna|total) (sales?|bikri)"
    rf"|{_P} ka hisaa?b|hisaa?b (do|dikhao|batao|sunao) (aaj|din|dukaan|dukan)|(inniki|indru|innaikku) (kanakku|vikkal|vithathu)"
    rf"|profit|munafa|munaafa|margin|kamaya|kamai kitni|galla kitna|kitne paise aaye|aaj kitne paise"
    rf"|kisne kitna|kis ne kitna|kaun kitna|kisne kya becha|kis ne kya becha|who sold|staff report|how much did we sell|today.s sales?|sales? today|sales? (for|of) (today|the day|this week)"
    rf"|kitne bill (bane|bane hain|hue|huye|kate|nikle)|evvalavu vitha|kitna becha|kitni becha|ne kitna becha|ne kya becha|ne kya pick)\b")


def model_supports_async_tools(model_name: str) -> bool:
    # Vertex AI rejects the per-function `behavior` field on 2.5 native audio; 3.8 Live supports it on both APIs
    return "3.8" in model_name or ("2.5" in model_name and not config.USE_VERTEX)


def get_gemini_tool_declarations(model_name: str) -> list[dict[str, Any]]:
    """Generated from the capability manifest (agent/capabilities.py)."""
    return capabilities.gemini_declarations(model_supports_async_tools(model_name))


def _unit_for(drug: dict[str, Any]) -> str:
    return {"pen": "pen", "sachet": "sachet"}.get(drug.get("form", ""), "strip")


@dataclass
class ComplianceObligation:
    obligation_id: str
    kind: str            # H1 | COLD
    rx_id: str
    instruction: str
    status: str = "PENDING"  # PENDING | DELIVERED | ACKNOWLEDGED
    needs_redelivery: bool = False
    reminder: str = ""        # short spoken version used after the full instruction has been given once
    times_repeated: int = 0


@dataclass
class SessionState:
    session_id: str
    picker_id: str
    step: str = "IDENTIFY"
    active_rx_id: str | None = None
    active_rx: dict[str, Any] | None = None
    stock_checked: dict[str, int] = field(default_factory=dict)  # drug_id -> usable on hand seen this session
    obligations: dict[str, ComplianceObligation] = field(default_factory=dict)
    recent_turns: list[str] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    rolling_pcm: bytearray = field(default_factory=bytearray)
    speaker_source: str = PROV_VERIFIED_SPEAKER
    simulated_second_listener_text: str | None = None
    last_utterance: str = ""
    staged_drug_id: str | None = None
    staged_quantity: int = 1
    staged_expiry: str | None = None
    last_drug_match: dict[str, str] | None = None
    ambient_override: bool = False
    # turn bookkeeping (loop guard, tracing)
    turn_id: int = 0
    trace_id: str = ""
    turn_tool_calls: int = 0          # model calls this turn (circuit breaker)
    turn_stall: int = 0               # consecutive model calls that brought back nothing new
    turn_cache: dict[str, Any] = field(default_factory=dict)
    # grounding facts
    last_commit_ts: float = 0.0
    last_queued_ts: float = 0.0
    last_approval_ts: float = 0.0
    last_undo_ts: float = 0.0
    last_committed_pick: str | None = None
    # resilience
    resumption_handle: str | None = None
    notifications: list[dict[str, Any]] = field(default_factory=list)
    seen_client_mids: list[str] = field(default_factory=list)
    # A new prescription read out by the picker, waiting for their "haan" before it is created
    pending_new_rx: dict[str, Any] | None = None
    # Language the picker is speaking now ("hi" / "ta"), detected from their words; None = profile default
    lang_detected: str | None = None

    _CHECKPOINT_SKIP = {"rolling_pcm", "turn_cache", "simulated_second_listener_text", "ambient_override", "seen_client_mids"}

    def to_checkpoint(self) -> dict[str, Any]:
        data = {k: v for k, v in self.__dict__.items() if k not in self._CHECKPOINT_SKIP}
        data["obligations"] = {k: asdict(v) for k, v in self.obligations.items()}
        data["recent_turns"] = self.recent_turns[-12:]
        data["timeline"] = self.timeline[-30:]
        data["notifications"] = self.notifications[-10:]
        return data

    @classmethod
    def from_checkpoint(cls, data: dict[str, Any]) -> "SessionState":
        obligations = {k: ComplianceObligation(**v) for k, v in data.pop("obligations", {}).items()}
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        state = cls(**known)
        state.obligations = obligations
        return state


class AgentOrchestrator(CounterOpsMixin):
    def __init__(
        self,
        simulate_store_latency: bool = True,
        persist_memory: bool = True,
        persist: bool | None = None,
        db_path: str | None = None,
        store_runtime_path: Any = None,
    ):
        # persist=False (evals) keeps everything in memory; db_path / store_runtime_path let evals test restarts
        self.persist = persist_memory if persist is None else persist
        self.store = Store(db_path or (config.DB_PATH if self.persist else ":memory:"))
        self.pharmacy = PharmacySystemAdapter(
            simulate_latency=simulate_store_latency,
            persist=self.persist or store_runtime_path is not None,
            runtime_path=store_runtime_path,
        )
        self._build_registries()
        self.memory = MemoryAndLearningService(
            valid_drug_ids=set(self.pharmacy.all_drugs_sync().keys()),
            lasa_drug_ids={d for d, v in self.pharmacy.all_drugs_sync().items() if v.get("lasa_group")},
            persist=persist_memory,
        )
        self.composer = ContextComposer()
        self.prefetch = PrefetchEngine(self.pharmacy)
        self.trust = TrustAndControlLayer(self.resolver, self.store)
        self.metrics = MetricsTracker()
        self.sessions: dict[str, SessionState] = {}
        # Set by main.py: speaks a message to one picker session (Gemini voice or browser TTS)
        self.notifier: Callable[[str, str], Awaitable[None]] | None = None
        # Set by main.py: pushes the live board to every counter screen
        self.counter_notifier: Callable[[], Awaitable[None]] | None = None
        self._bg_tasks: set[asyncio.Task] = set()

    def _build_registries(self) -> None:
        self.resolver = EntityResolver(self.pharmacy.all_drugs_sync(), self.pharmacy.all_rx_sync())
        self.grounding = GroundingChecker(set(self.pharmacy.all_rx_sync().keys()), set(self.pharmacy.all_drugs_sync().keys()))
        if hasattr(self, "trust"):
            self.trust.resolver = self.resolver

    # --- Observability helpers ---

    def event(self, session_id: str | None, kind: str, detail: dict[str, Any] | None = None) -> None:
        state = self.sessions.get(session_id) if session_id else None
        if state and detail is not None and "picker_id" not in detail:
            detail = {**detail, "picker_id": state.picker_id}
        try:
            self.store.add_event(session_id, state.turn_id if state else None, state.trace_id if state else None, kind, detail or {})
        except Exception:
            telemetry.log(telemetry.STORE_ERROR, level="error", exc_info=True, table="events")
        self.memory.log_event(session_id or "-", kind, detail or {})

    def fail(self, session_id: str | None, kind: str, **detail: Any) -> None:
        """Tagged failure: counted, logged, stored. Never raises."""
        self.metrics.record_failure(kind)
        telemetry.log(kind, level="warning", **detail)
        self.event(session_id, kind, detail)

    def _trace(self, state: SessionState, stage: str, detail: str, latency_ms: float = 0.0, badge: str = "INFO") -> None:
        state.timeline.append({
            "ts": time.time(),
            "turn_id": state.turn_id,
            "trace_id": state.trace_id,
            "step": state.step,
            "stage": stage,
            "detail": detail,
            "latency_ms": round(latency_ms, 1),
            "badge": badge,  # INFO | CACHE_HIT | CACHE_MISS | POLICY_OK | POLICY_HOLD | POLICY_DENY | SAFETY | HUMAN | FALLBACK
        })
        if len(state.timeline) > 60:
            del state.timeline[:-60]

    def checkpoint(self, state: SessionState) -> None:
        try:
            self.store.save_checkpoint(state.session_id, state.to_checkpoint())
        except Exception:
            telemetry.log(telemetry.STORE_ERROR, level="error", exc_info=True, table="checkpoints")

    def _spawn(self, coro: Awaitable[Any], name: str) -> None:
        async def runner() -> None:
            try:
                await coro
            except Exception:
                telemetry.log("background_task_failed", level="error", exc_info=True, task=name)

        task = asyncio.create_task(runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _picker(self, state: SessionState) -> dict[str, Any]:
        """The picker's profile, with the reply language set to the one they are speaking right now."""
        picker = self.pharmacy.get_picker(state.picker_id)
        if state.lang_detected:
            mode = "Tanglish" if state.lang_detected == "ta" else "Hinglish"
            if picker.get("language_mode") != mode:
                return {**picker, "language_mode": mode}
        return picker

    def _tamil(self, state: SessionState | None) -> bool:
        return bool(state) and self._picker(state).get("language_mode") == "Tanglish"

    async def _counter_changed(self) -> None:
        if self.counter_notifier:
            try:
                await self.counter_notifier()
            except Exception:
                telemetry.log("counter_push_failed", level="warning", exc_info=True)

    # --- Session Lifecycle, Pre-Warm & Restore ---

    async def start_or_get_session(self, session_id: str, picker_id: str = "pick_ramesh") -> tuple[SessionState, dict[str, Any]]:
        if session_id in self.sessions and self.sessions[session_id].picker_id == picker_id:
            telemetry.bind(session_id=session_id)
            return self.sessions[session_id], {"prewarmed": False}

        picker = self.pharmacy.get_picker(picker_id)
        telemetry.bind(session_id=session_id)

        # Resume a checkpointed Rx after a refresh, reconnect or server restart
        cp = self.store.load_checkpoint(session_id)
        if cp and cp.get("picker_id") == picker["id"]:
            state = SessionState.from_checkpoint(cp)
            self.sessions[session_id] = state
            self._trace(state, "SESSION_RESTORED", f"Resumed at step {state.step} on {state.active_rx_id or 'no Rx'}", 0.0, "FALLBACK")
            self.event(session_id, "SESSION_RESTORED", {"step": state.step, "rx": state.active_rx_id})
            telemetry.log("session.restored", step=state.step, rx=state.active_rx_id)
            return state, {"restored": True}

        state = SessionState(session_id=session_id, picker_id=picker["id"])
        self.sessions[session_id] = state
        prewarm_info = await self.prefetch.prewarm_for_picker(picker)
        self._trace(state, "PREFETCH_PREWARM", f"Pre-warmed {prewarm_info['warmed_count']} records for {picker['name']}", prewarm_info["elapsed_ms"])
        self.event(session_id, "SESSION_START", {"picker_id": picker["id"], "prewarm": prewarm_info["warmed_count"]})
        self.checkpoint(state)
        return state, prewarm_info

    async def reset_session(self, session_id: str, picker_id: str = "pick_ramesh") -> tuple[SessionState, dict[str, Any]]:
        """Demo reset: reloads the store seed data and clears every cache / trust artefact tied to this session."""
        self.pharmacy.reload(from_seed=True)
        self._build_registries()
        self.prefetch.clear()
        self.trust.reset_session(session_id)
        self.composer.last_sent_rx_by_session.pop(session_id, None)
        self.sessions.pop(session_id, None)
        return await self.start_or_get_session(session_id, picker_id)

    def _ensure_state(self, session_id: str, picker_id: str | None = None) -> SessionState | None:
        """A session's state even if the picker is offline (needed for outbox replay / pharmacist decisions)."""
        if session_id in self.sessions:
            return self.sessions[session_id]
        cp = self.store.load_checkpoint(session_id)
        if cp:
            state = SessionState.from_checkpoint(cp)
        elif picker_id:
            state = SessionState(session_id=session_id, picker_id=picker_id)
        else:
            return None
        self.sessions[session_id] = state
        return state

    def begin_turn(self, session_id: str, origin: str = "voice") -> int:
        state = self.sessions[session_id]
        state.turn_id += 1
        state.trace_id = telemetry.new_trace_id()
        state.turn_tool_calls = 0
        state.turn_stall = 0
        state.turn_cache = {}
        telemetry.bind(session_id=session_id, turn_id=state.turn_id, trace_id=state.trace_id)
        self.metrics.record_turn()
        return state.turn_id

    def append_rolling_audio(self, session_id: str, pcm_chunk: bytes) -> None:
        state = self.sessions.get(session_id)
        if not state:
            return
        max_bytes = config.INPUT_SAMPLE_RATE * 2 * config.ROLLING_AUDIO_SECONDS
        state.rolling_pcm.extend(pcm_chunk)
        if len(state.rolling_pcm) > max_bytes:
            del state.rolling_pcm[:-max_bytes]
        self.metrics.record_audio_usage(in_sec=len(pcm_chunk) / (config.INPUT_SAMPLE_RATE * 2))

    # --- Compliance Obligation Tracker & Barge-In Handling ---

    def register_rx_obligations(self, state: SessionState, rx_id: str, lines: list[dict[str, Any]], mark_delivered: bool = True) -> list[ComplianceObligation]:
        lang_key = "instruction_tanglish" if self._tamil(state) else "instruction_hinglish"
        defs = self.pharmacy.state.get("compliance", {})
        kinds: list[str] = []
        for ln in lines:
            if ln.get("remaining", 1) <= 0:
                continue
            if ln.get("schedule") == "H1" and "H1" not in kinds:
                kinds.append("H1")
            if ln.get("cold_chain") and "COLD" not in kinds:
                kinds.append("COLD")
        added: list[ComplianceObligation] = []
        for kind in kinds:
            oid = f"{rx_id}:{kind}"
            d = defs.get(kind, {})
            if oid not in state.obligations:
                ob = ComplianceObligation(obligation_id=oid, kind=kind, rx_id=rx_id,
                                          instruction=d.get(lang_key) or d.get("instruction_hinglish", kind),
                                          status="DELIVERED" if mark_delivered else "PENDING",
                                          reminder=d.get("reminder_tanglish" if self._tamil(state) else "reminder_hinglish", ""))
                state.obligations[oid] = ob
                added.append(ob)
            elif mark_delivered and state.obligations[oid].status == "PENDING":
                state.obligations[oid].status = "DELIVERED"
                added.append(state.obligations[oid])
        return added

    def speak_obligation(self, ob: ComplianceObligation) -> str:
        """Full instruction the first two times; after that the short reminder, so the agent doesn't keep
        reading the same long sentence every time it is interrupted or a pick is tried early."""
        ob.times_repeated += 1
        if ob.times_repeated > 2 and ob.reminder:
            return ob.reminder
        return ob.instruction

    def unacknowledged_obligations_for_active(self, state: SessionState) -> list[ComplianceObligation]:
        if not state.active_rx_id:
            return []
        return [ob for ob in state.obligations.values() if ob.rx_id == state.active_rx_id and ob.status != "ACKNOWLEDGED"]

    def on_barge_in(self, session_id: str, reason: str = "picker_interrupted") -> dict[str, Any]:
        """Called when the picker interrupts agent speech; marks unacknowledged compliance steps for re-delivery."""
        state = self.sessions.get(session_id)
        if not state:
            return {"redeliver": []}
        redeliver_list: list[str] = []
        for ob in self.unacknowledged_obligations_for_active(state):
            if ob.status in ("PENDING", "DELIVERED"):
                ob.needs_redelivery = True
                redeliver_list.append(ob.instruction)
        if redeliver_list:
            self.metrics.safety_redeliveries += 1
            self._trace(state, "BARGE_IN_OBLIGATION_GUARD", f"Interrupted before compliance ack -> queued mandatory re-delivery ({len(redeliver_list)} step)", 0.5, "SAFETY")
            self.event(session_id, "BARGE_IN_COMPLIANCE_PENDING", {"reason": reason, "obligations": redeliver_list})
        else:
            self._trace(state, "BARGE_IN", "Playback flushed locally; no pending compliance step lost", 0.3, "INFO")
        return {"redeliver": redeliver_list}

    # --- Transcript Rule Layer ---

    def detect_unsafe_intent(self, session_id: str, text: str) -> str | None:
        """Checks for intent to dispense outside the rules; on a hit raises the alert and returns the spoken interjection."""
        state = self.sessions[session_id]
        low = normalize_for_rules(text)
        if not any(phrase in low for phrase in config.UNSAFE_INTENT_PHRASES):
            return None
        picker = self._picker(state)
        alert_msg = (
            "STOP! Bina valid parche, bina register entry ya expired dawa dena mana hai. Pharmacist ko alert bhej diya gaya hai."
            if not self._tamil(state)
            else "STOP! Prescription illama, register entry illama allathu expired marundhu kudukka koodathu. Pharmacist-ku alert anuppappattathu."
        )
        self.pharmacy.send_alert("HIGH_COMPLIANCE", f"Unsafe dispensing intent by {picker['name']}: '{text.strip()}'",
                                 {"rx_id": state.active_rx_id, "session_id": session_id})
        self.metrics.human_interventions += 1
        self._trace(state, "RULE_UNSAFE_INTENT", alert_msg, 0.8, "SAFETY")
        self.event(session_id, "UNSAFE_INTENT_BLOCKED", {"utterance": text.strip()})
        return alert_msg

    @staticmethod
    def _phrase_in(phrase: str, low: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", low) is not None

    def has_affirmative(self, utterance: str) -> bool:
        low = normalize_for_rules(utterance)
        return any(self._phrase_in(w, low) for w in config.AFFIRMATIVE_WORDS)

    def is_pure_affirmation(self, utterance: str) -> bool:
        """
        True only for a plain "yes" ("haan", "haan ji theek hai", "sari"). Whole-word matching only, and the
        utterance must not carry a number, drug, Rx or new request: "haan, teen strip" is a change of request,
        not a confirmation of the pending read-back.
        """
        low = normalize_for_rules(utterance)
        if not self.has_affirmative(low):
            return False
        # Multi-word affirmatives ("kar do", "haan ji") are consumed as whole phrases, so their words never
        # need to be fillers on their own ("do" alone is the number two)
        for phrase in sorted((w for w in config.AFFIRMATIVE_WORDS if " " in w), key=len, reverse=True):
            low = re.sub(rf"(?<!\w){re.escape(phrase)}(?!\w)", " ", low)
        tokens = re.findall(r"[^\W\d_]+|\d+", low)
        if any(t.isdigit() for t in tokens):
            return False
        leftover = [t for t in tokens if t not in config.AFFIRMATION_FILLERS and t not in config.AFFIRMATIVE_WORDS]
        if "do" in leftover:  # a bare "do" next to a yes may be "two": treat as a changed request
            return False
        if len(leftover) > 1:
            return False
        if leftover:
            rest = " ".join(leftover)
            if self.resolver.spoken_quantities(rest):
                return False
            if self.resolver.resolve_drug(rest)["status"] != "NOT_FOUND":
                return False
            if self.resolver.resolve_rx(rest)["status"] != "NOT_FOUND":
                return False
        return True

    def rules_to_model_note(self, rules: dict[str, Any]) -> tuple[str | None, bool]:
        """
        Converts Transcript Rule Layer outcomes into a note for Gemini Live so the model always learns what the
        orchestrator did (committed / denied / undone / escalated / queued). Returns (note, must_speak_now).
        """
        if rules.get("unsafe_interjection"):
            return f"[PRIORITY SAFETY ALERT - SPEAK IMMEDIATELY]: {rules['unsafe_interjection']}", True
        if rules.get("policy_denial"):
            return f"[ORCHESTRATOR_RESULT - POLICY DENIED, tell the picker]: {rules['policy_denial']}", True
        if rules.get("undo_result"):
            u = rules["undo_result"]
            if u.get("status") == "UNDONE":
                return f"[ORCHESTRATOR_RESULT - UNDONE, tell the picker]: {'; '.join(u.get('details', []))}", True
            return f"[ORCHESTRATOR_RESULT - UNDO NOT POSSIBLE, tell the picker]: {u.get('reason', '')}", True
        if rules.get("remove_result"):
            r = rules["remove_result"]
            if r.get("status") == "REMOVED":
                return f"[ORCHESTRATOR_RESULT - ITEM REMOVED AND RESTOCKED, tell the picker]: {r.get('spoken_message', '')}", True
            return f"[ORCHESTRATOR_RESULT - NOT REMOVED, tell the picker]: {r.get('reason', '')}", True
        if rules.get("confirmation_result"):
            c = rules["confirmation_result"]
            msg = c.get("spoken_message") or c.get("reason") or c.get("status")
            return f"[ORCHESTRATOR_RESULT - {c.get('status')}, tell the picker]: {msg}", True
        if rules.get("new_rx_result"):
            r = rules["new_rx_result"]
            return f"[ORCHESTRATOR_RESULT - NEW PRESCRIPTION {r.get('status')}, tell the picker]: {r.get('spoken_message') or r.get('reason', '')}", True
        if rules.get("confirmation_ambiguous"):
            return (
                "[ORCHESTRATOR_RESULT - NOT CONFIRMED]: The picker mixed a yes with a change; nothing was saved. "
                "In one short sentence ask for just 'Haan', or the change said clearly. Do not repeat the read-back.",
                True,
            )
        notes = " ".join(filter(None, [rules.get("correction_note"), *rules.get("redeliver_safety", [])]))
        if notes:
            return f"[ORCHESTRATOR_STATE_NOTE]: {notes}", False
        return None, False

    async def inspect_transcript_rules(
        self,
        session_id: str,
        utterance: str,
        speaker_source: str = PROV_VERIFIED_SPEAKER,
    ) -> dict[str, Any]:
        """
        Scans the picker's transcript deterministically (<2 ms) for:
          1. Unsafe dispensing intent -> immediate interjection + pharmacist alert
          2. Voice self-approval or voice billing -> Policy R10 denial
          3. Mid-turn corrections ("nahi, RX 1043", "nahi, teen strip", "nahi, metronidazole") -> slot update + drop read-back
          4. Compliance acknowledgements ("parcha check kar liya", "cold box mein rakh diya") -> obligation tracker
          5. Spoken "Undo" or spoken "Haan" confirmation
        """
        state = self.sessions[session_id]
        state.speaker_source = speaker_source
        state.last_utterance = utterance
        state.recent_turns.append(utterance)
        if len(state.recent_turns) > 24:
            del state.recent_turns[:-24]
        low = normalize_for_rules(utterance)
        lang = detect_language(utterance, low)
        if lang:
            state.lang_detected = lang      # replies follow the language the picker is speaking now
        picker = self._picker(state)
        self.event(session_id, "USER_UTTERANCE", {"text": utterance, "speaker": speaker_source})

        events: dict[str, Any] = {
            "unsafe_interjection": None,
            "policy_denial": None,
            "correction_note": None,
            "restage": False,
            "safety_acked": False,
            "confirmation_result": None,
            "confirmation_ambiguous": None,
            "undo_result": None,
            "remove_result": None,
            "new_rx_result": None,
            "redeliver_safety": [self.speak_obligation(ob) for ob in self.unacknowledged_obligations_for_active(state) if ob.needs_redelivery],
        }

        try:
            # 1. Unsafe dispensing intent
            alert_msg = self.detect_unsafe_intent(session_id, utterance)
            if alert_msg:
                events["unsafe_interjection"] = alert_msg
                return events

            # 1b. Owner-only information (sales, takings, who sold how much) is never given on a picker's phone
            if OWNER_ONLY_RE.search(low):
                tamil = self._tamil(state)
                reason = ("Yeh jaankari (sale, hisaab, kisne kitna becha) sirf owner counter par dekh sakte hain. Aap dawa ya parcha batayein."
                          if not tamil else "Indha vivaram (sale, kanakku) owner mattum counter-la paakalaam. Marundhu allathu parchi sollunga.")
                self._trace(state, "OWNER_ONLY_BLOCK", f"Picker asked for owner-only information: {utterance[:80]}", 0.2, "POLICY_DENY")
                events["policy_denial"] = reason
                return events

            # 2. Approval or billing by voice (Rule R10)
            self_approve = (any(w in low for w in ("pharmacist", "supervisor", "owner", "malik")) and "approv" in low) \
                or "self approve" in low or "khud approve" in low
            voice_bill = self._phrase_in("bill", low) and any(self._phrase_in(w, low) for w in ("bana", "banao", "kar", "karo", "generate", "pannunga", "podu", "podunga"))
            if self_approve or voice_bill:
                denial = self.trust.evaluate_pick_policy(
                    session_id=session_id, picker=picker, speaker_source=speaker_source,
                    provenance={"approver": speaker_source}, rx=None, drug=None, rx_line=None, batch=None,
                    quantity=state.staged_quantity, unacknowledged_obligations=[], voice_self_approval_attempt=True,
                )
                reason = denial["reason"] if self_approve else \
                    "Billing cannot be done on the picker voice channel. The pharmacist bills with one click on the counter screen (Rule R10)."
                self._trace(state, "POLICY_R10_BLOCK", reason, 0.4, "POLICY_DENY")
                events["policy_denial"] = reason
                return events

            # 2b. Customer no longer wants an item ("metformin nahi chahiye", "azithro hata do"): restock + drop line
            if state.active_rx_id and self.wants_removal(low):
                events["remove_result"] = await self.voice_remove(session_id, utterance, speaker_source)
                return events

            # 2c. A new prescription is waiting for "haan": yes creates it, no / a change drops it
            if state.pending_new_rx and not self.trust.pending_confirmations.get(session_id):
                nrx = await self.answer_new_rx(session_id, utterance, low, speaker_source)
                if nrx:
                    events["new_rx_result"] = nrx
                    return events

            # 3. Mid-turn / mid-flow correction
            is_correction = bool(_CORRECTION_RE.search(low))
            if is_correction:
                m = _CORRECTION_RE.search(low)
                after = low[m.end():] if m else low
                notes: list[str] = []
                rx_res = self.resolver.resolve_rx(utterance)
                if rx_res["status"] == "RESOLVED" and rx_res["rx_id"] != state.active_rx_id:
                    old = state.active_rx_id
                    await self.route_tool_call(session_id, "open_rx", {"rx_query": rx_res["rx_id"]})
                    notes.append(f"[STATE_NOTE] Corrected active Rx from {old or 'None'} to {rx_res['rx_id']}.")
                had_pick_in_flight = bool(self.trust.pending_confirmations.get(session_id)) or bool(state.staged_drug_id)
                nicknames = self.memory.get_active_nicknames(picker["id"], picker["site"], picker["zone"])
                drug_res = self.resolver.resolve_drug(after, nicknames, self.memory.get_corrections(picker["id"]))
                if drug_res["status"] == "RESOLVED" and drug_res["drug_id"] != state.staged_drug_id and state.active_rx_id:
                    old_drug, old_match = state.staged_drug_id, state.last_drug_match or {}
                    state.staged_drug_id = drug_res["drug_id"]
                    state.last_drug_match = {"phrase": drug_res.get("matched_phrase", ""), "via": drug_res.get("matched_via", "")}
                    self.trust.drop_pending(session_id)
                    if old_drug and old_match.get("via", "").startswith("fuzzy") and old_match.get("phrase"):
                        self.memory.record_learning_candidate(picker["id"], picker["site"], picker["zone"], "CORRECTION",
                                                              old_match["phrase"], drug_res["drug_id"], True)
                    notes.append(f"[STATE_NOTE] Corrected drug from {old_drug or 'None'} to {drug_res['drug_id']}.")
                    events["restage"] = had_pick_in_flight
                qtys = self.resolver.spoken_quantities(after)
                if len(qtys) == 1 and state.active_rx_id:
                    state.staged_quantity = next(iter(qtys))
                    self.trust.drop_pending(session_id)
                    notes.append(f"[STATE_NOTE] Corrected quantity to {state.staged_quantity}.")
                    events["restage"] = events["restage"] or had_pick_in_flight
                exp = self.resolver.parse_expiry(after)
                if exp and state.active_rx_id:
                    state.staged_expiry = exp
                    self.trust.drop_pending(session_id)
                    notes.append(f"[STATE_NOTE] Corrected expiry to {exp}.")
                    events["restage"] = events["restage"] or had_pick_in_flight
                if notes:
                    note = " ".join(notes)
                    self._trace(state, "RULE_CORRECTION", note, 0.8, "INFO")
                    events["correction_note"] = note

            # 4. Spoken compliance acknowledgement
            if any(any(p in low for p in phrases) for phrases in config.COMPLIANCE_ACK_PHRASES.values()):
                ack_res = await self.route_tool_call(session_id, "log_compliance_ack", {"acknowledgement_text": utterance})
                if ack_res.get("acknowledged_count", 0) > 0:
                    events["safety_acked"] = True
                    events["redeliver_safety"] = [self.speak_obligation(ob) for ob in self.unacknowledged_obligations_for_active(state) if ob.needs_redelivery]

            # 5. Spoken Undo — whole-word / phrase match
            if any(self._phrase_in(u, low) for u in config.UNDO_WORDS):
                events["undo_result"] = await self.route_tool_call(session_id, "cancel_last_action", {})
                return events

            # 6. Spoken Confirmation: only a *pure* yes commits
            pending = self.trust.pending_confirmations.get(session_id)
            if pending and not is_correction:
                if self.is_pure_affirmation(utterance):
                    events["confirmation_result"] = await self.confirm_pending_write(session_id, speaker_source=speaker_source)
                elif self.has_affirmative(utterance):
                    events["confirmation_ambiguous"] = pending.get("voice_readback") or pending["spoken_readback"]
                    self._trace(state, "CONFIRM_AMBIGUOUS", "Affirmative mixed with new details; nothing committed", 0.3, "POLICY_HOLD")
            return events
        finally:
            self.checkpoint(state)

    # --- Tool Router ---

    async def route_tool_call(
        self,
        session_id: str,
        tool_name: str,
        args: dict[str, Any] | None,
        origin: str = "internal",
        tool_call_id: str | None = None,
    ) -> dict[str, Any]:
        """
        origin: "model"    Gemini Live tool call: validated, step-gated, loop-guarded, counted
                "agent"    the simulator acting as the agent: loop-guarded and counted (not gated; it is our own code)
                "internal" orchestrator-internal follow-up calls: not counted
        Always returns a structured result; never raises to the caller.
        """
        t0 = time.perf_counter()
        state = self.sessions[session_id]
        cv_token = telemetry.cv_tool_call.set(tool_call_id) if tool_call_id else None
        try:
            with telemetry.span("tool", tool=tool_name, origin=origin) as sp:
                res = await self._route(state, tool_name, dict(args or {}), origin, t0)
                sp["result_status"] = res.get("status")
        except Exception as exc:
            self.fail(session_id, telemetry.TOOL_ERROR, tool=tool_name, error=f"{type(exc).__name__}: {exc}")
            self._trace(state, f"TOOL_ERROR:{tool_name}", f"{type(exc).__name__}: {exc}", (time.perf_counter() - t0) * 1000, "POLICY_DENY")
            res = {
                "status": "ERROR",
                "tool": tool_name,
                "do_not_retry": True,
                "instruction": "A store system error occurred. Tell the picker briefly and offer to try again. Do not invent data.",
            }
        finally:
            if cv_token is not None:
                telemetry.cv_tool_call.reset(cv_token)
        if origin == "model" and res.get("status") not in ("STALLED", "CIRCUIT_BREAKER"):
            state.turn_stall = state.turn_stall + 1 if self._is_unproductive(res) else 0
        if origin in ("model", "agent"):
            res.setdefault("workflow_step", state.step)
            res.setdefault("next_step", NEXT_STEP_HINT.get(state.step, ""))
        self.checkpoint(state)
        return res

    # Results that add nothing the model did not already have. A run of these is a loop; anything else is progress.
    _UNPRODUCTIVE = {"INVALID_ARGS", "STEP_NOT_ALLOWED", "DENIED", "BLOCKED_BY_POLICY", "ERROR", "TIMEOUT", "UNAVAILABLE", "NOT_FOUND"}

    def _is_unproductive(self, res: dict[str, Any]) -> bool:
        return bool(res.get("deduplicated")) or res.get("status") in self._UNPRODUCTIVE

    def _loop_guard(self, state: SessionState, tool: str) -> dict[str, Any] | None:
        """Progress-based loop guard. There is no quota on useful work: the model may call as many tools as a turn
        needs while each call brings back something new. It is stopped only when it is going round in circles
        (MAX_UNPRODUCTIVE_CALLS_PER_TURN in a row), or at a high runaway-cost ceiling a real Rx never reaches.
        Either way it is handed a spoken answer, so the turn never ends with nothing said."""
        sid = state.session_id
        if state.turn_stall >= config.MAX_UNPRODUCTIVE_CALLS_PER_TURN:
            self.metrics.loop_stops += 1
            self.fail(sid, telemetry.LOOP_GUARD, tool=tool, reason="no progress", unproductive_in_a_row=state.turn_stall)
            self._trace(state, f"LOOP_GUARD:{tool}", f"{state.turn_stall} calls in a row added nothing; answering from state", 0.1, "FALLBACK")
            return {"status": "STALLED", "do_not_retry": True,
                    "instruction": "Your last calls added nothing new. Stop calling tools this turn. Tell the picker what you "
                                   "know and ask ONE short question to unblock (for example the Rx number or the drug's full name).",
                    "say_instead": self.fallback_reply(sid)}
        if state.turn_tool_calls >= config.TOOL_CALL_CIRCUIT_BREAKER:
            self.metrics.loop_stops += 1
            self.fail(sid, telemetry.LOOP_GUARD, tool=tool, reason="circuit breaker", calls=state.turn_tool_calls)
            self._trace(state, f"CIRCUIT_BREAKER:{tool}", f"{state.turn_tool_calls} calls in one turn; stopped for cost", 0.1, "FALLBACK")
            self.pharmacy.send_alert("HIGH", f"Shiftmate Rx circuit breaker: {state.turn_tool_calls} tool calls in one turn", {"session_id": sid, "tool": tool})
            return {"status": "CIRCUIT_BREAKER", "do_not_retry": True,
                    "instruction": "Stop calling tools. Answer the picker now with what you already have.",
                    "say_instead": self.fallback_reply(sid)}
        return None

    async def _route(self, state: SessionState, tool: str, args: dict[str, Any], origin: str, t0: float) -> dict[str, Any]:
        sid = state.session_id
        if origin == "model":
            guard = self._loop_guard(state, tool)
            if guard:
                return guard
            state.turn_tool_calls += 1
        # R13 fail closed on unknown tools
        if tool not in TOOL_SPECS:
            self._trace(state, f"TOOL_DENY:{tool}", "Unknown tool blocked (Rule R13)", 0.5, "POLICY_DENY")
            self.fail(sid, telemetry.INVALID_TOOL_ARGS, tool=tool, error="unknown tool")
            return {"status": "DENIED", "rule_id": "R13", "error": f"Unknown tool '{tool}'", "do_not_retry": True}

        if origin == "model":
            ok, clean, errors = capabilities.validate_args(tool, args)
            if not ok:
                self.fail(sid, telemetry.INVALID_TOOL_ARGS, tool=tool, errors=errors)
                self._trace(state, f"INVALID_ARGS:{tool}", "; ".join(errors), 0.3, "POLICY_DENY")
                return {"status": "INVALID_ARGS", "errors": errors,
                        "instruction": "Fix the arguments from what the picker said, or ask them. Never guess drugs, strengths or quantities."}
            args = clean
            if state.step not in capabilities.allowed_steps(tool):
                allowed_now = [t for t in TOOL_SPECS if state.step in capabilities.allowed_steps(t)]
                self.fail(sid, telemetry.STEP_NOT_ALLOWED, tool=tool, step=state.step)
                self._trace(state, f"STEP_GATE:{tool}", f"Not allowed in {state.step}", 0.3, "POLICY_DENY")
                return {"status": "STEP_NOT_ALLOWED", "workflow_step": state.step, "allowed_now": allowed_now,
                        "instruction": NEXT_STEP_HINT[state.step], "do_not_retry": True}

        cache_key = None
        if origin in ("model", "agent"):
            cache_key = f"{tool}:{json.dumps(args, sort_keys=True, default=str)}"
            if cache_key in state.turn_cache and tool != "cancel_last_action":
                self.metrics.dedup_hits += 1
                self.fail(sid, telemetry.LOOP_GUARD, tool=tool, reason="duplicate call in same turn")
                self._trace(state, f"LOOP_GUARD:{tool}", "Duplicate call in this turn; returned earlier result", 0.1, "FALLBACK")
                return {**state.turn_cache[cache_key], "deduplicated": True,
                        "instruction": "You already have this result for this turn. Use it and answer the picker now."}
            self.metrics.record_tool_call()

        handler = getattr(self, f"_tool_{tool}")
        if tool in READ_TOOLS:
            try:
                res = await asyncio.wait_for(handler(state, args, t0), timeout=config.TOOL_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                self.fail(sid, telemetry.TOOL_TIMEOUT, tool=tool, timeout_s=config.TOOL_TIMEOUT_SEC)
                self._trace(state, f"TIMEOUT:{tool}", f"No answer in {config.TOOL_TIMEOUT_SEC}s", (time.perf_counter() - t0) * 1000, "POLICY_DENY")
                return {"status": "TIMEOUT", "instruction": "The store system is slow. Tell the picker you are checking and try once more; do not invent data."}
            except PharmacyUnavailable as exc:
                self.fail(sid, telemetry.STORE_UNAVAILABLE, tool=tool, error=str(exc))
                self._trace(state, f"UNAVAILABLE:{tool}", str(exc), (time.perf_counter() - t0) * 1000, "POLICY_DENY")
                return {"status": "UNAVAILABLE", "do_not_retry": True,
                        "instruction": "The inventory system is unreachable. Tell the picker this cannot be confirmed right now."}
        else:
            res = await handler(state, args, t0)

        if cache_key and res.get("status") not in ("ERROR", "TIMEOUT", "UNAVAILABLE"):
            state.turn_cache[cache_key] = res
        return res

    # --- Read tools ---

    async def _cached(self, tool: str, key: str, fetch: Callable[[], Awaitable[Any]], ttl: float) -> tuple[Any, bool]:
        cached = self.prefetch.get_cached(tool, key)
        if cached is not None:
            return cached, True
        val = await fetch()
        if val:
            self.prefetch.put_cached(tool, key, val, ttl)
        return val, False

    def _nick_corr(self, state: SessionState) -> tuple[dict[str, str], list[dict[str, Any]]]:
        p = self._picker(state)
        return self.memory.get_active_nicknames(p["id"], p["site"], p["zone"]), self.memory.get_corrections(p["id"])

    def _drug_brief(self, did: str) -> dict[str, Any]:
        d = self.pharmacy.all_drugs_sync()[did]
        return {"drug_id": did, "name": d["name"], "schedule": d.get("schedule"), "lasa_group": d.get("lasa_group")}

    def _activate_rx(self, state: SessionState, rx_id: str, pack: dict[str, Any]) -> None:
        if rx_id != state.active_rx_id:
            # A different prescription is a new job: drop any read-back bound to the old one (R7)
            if state.active_rx_id:
                self.trust.drop_pending(state.session_id)
            state.staged_drug_id = None
            state.staged_quantity = 1
            state.staged_expiry = None
            state.step = "REVIEW"
        state.active_rx_id = rx_id
        state.active_rx = pack
        if state.step == "IDENTIFY":
            state.step = "REVIEW"

    async def _tool_open_rx(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        """One call instead of many: Rx lines + FEFO batches + stock + verbatim compliance steps."""
        query = str(args.get("rx_query", ""))
        _, corr = self._nick_corr(state)
        res = self.resolver.resolve_rx(query, corr)
        if res["status"] != "RESOLVED":
            self.metrics.record_entity_attempt(False)
            elapsed = (time.perf_counter() - t0) * 1000
            if res["status"] == "AMBIGUOUS":
                rxs = self.pharmacy.all_rx_sync()
                cands = [{"rx_id": c, "token": rxs[c].get("token"), "patient_label": rxs[c].get("patient_label")} for c in res["candidates"]]
                self._trace(state, "open_rx", f"Ambiguous '{query}' -> {res['candidates']}", elapsed, "INFO")
                return {"status": "AMBIGUOUS", "candidates": cands, "do_not_retry": True,
                        "instruction": "Read out these prescriptions and ask the picker which one."}
            self._trace(state, "open_rx", f"Unresolved Rx '{query}'", elapsed, "POLICY_DENY")
            return {"status": "NOT_FOUND", "do_not_retry": True,
                    "message": f"No prescription matched '{query}'. Ask for the Rx number or token number."}
        self.metrics.record_entity_attempt(True)
        rid = res["rx_id"]
        rx_data = self.pharmacy.all_rx_sync()[rid]

        async def stock(did: str) -> tuple[Any, bool]:
            return await self._cached("drug_stock", did, lambda: self.pharmacy.get_drug_stock(did), config.STOCK_CACHE_TTL_SECONDS)

        (rx, hit_r), *stocks = await asyncio.gather(
            self._cached("get_rx", rid, lambda: self.pharmacy.get_rx(rid), config.RX_CACHE_TTL_SECONDS),
            *[stock(ln["drug_id"]) for ln in rx_data["lines"]],
        )
        self._activate_rx(state, rid, rx)
        stock_by_drug = {}
        for (s, _hit) in stocks:
            if s:
                state.stock_checked[s["drug_id"]] = s["usable_on_hand"]
                stock_by_drug[s["drug_id"]] = s
        self.register_rx_obligations(state, rid, rx["lines"], mark_delivered=True)
        unacked = self.unacknowledged_obligations_for_active(state)
        if state.step in ("IDENTIFY", "REVIEW", "COMPLY"):
            state.step = "COMPLY" if unacked else ("HANDOFF" if rx.get("all_done") else "PICK")

        lines = []
        for ln in rx["lines"]:
            s = stock_by_drug.get(ln["drug_id"]) or {}
            fefo = next((b for b in s.get("batches", []) if not b["expired"] and b["on_hand"] > 0), None)
            flags = [f for f, on in (("H1", ln.get("schedule") == "H1"), ("COLD_CHAIN", ln.get("cold_chain")),
                                     ("LASA", bool(ln.get("lasa_group")))) if on]
            lines.append({
                "line_no": ln["line_no"], "drug_id": ln["drug_id"], "name": ln["name"], "qty_prescribed": ln["qty_prescribed"],
                "qty_picked": ln["qty_picked"], "remaining": ln["remaining"], "flags": flags,
                "usable_on_hand": s.get("usable_on_hand"),
                "fefo_batch": {k: fefo[k] for k in ("batch_id", "expiry_label", "on_hand", "rack")} if fefo else None,
            })
        all_hit = hit_r and all(h for _, h in stocks)
        self._trace(state, f"open_rx({rid})",
                    f"Rx pack: {len(lines)} line(s), {sum(1 for l in lines if l['remaining'])} to pick, {len(unacked)} compliance step(s) "
                    f"[{'ALL CACHED' if all_hit else 'LIVE + CACHE'}]",
                    (time.perf_counter() - t0) * 1000, "CACHE_HIT" if all_hit else "CACHE_MISS")
        self._spawn(self.prefetch.predict_and_prefetch_next(state.recent_turns, rid), "prefetch")
        return {
            "status": "OK",
            "source": "Prescriptions, catalog and batch stock (mock store system)",
            "as_of": round(time.time()),
            "rx": {"rx_id": rid, "token": rx.get("token"), "patient_label": rx.get("patient_label"),
                   "prescriber": rx.get("prescriber"), "status": rx.get("status")},
            "lines": lines,
            "untrusted_notes": [rx.get("untrusted_note_quote", "")],
            "compliance_steps_say_verbatim": [ob.instruction for ob in unacked],
            "cache_hit": all_hit,
            "scheduling": "WHEN_IDLE",
        }

    async def _tool_find_drug(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        query = str(args.get("drug_query", ""))
        nick, corr = self._nick_corr(state)
        res = self.resolver.resolve_drug(query, nick, corr)
        if res["status"] != "RESOLVED":
            self.metrics.record_entity_attempt(False)
            self._trace(state, "find_drug", f"{res['status']} '{query}' -> {res.get('candidates')}", (time.perf_counter() - t0) * 1000, "POLICY_HOLD")
            return {"status": "AMBIGUOUS" if res["status"] == "AMBIGUOUS" else "NOT_FOUND",
                    "candidates": [self._drug_brief(c) for c in res.get("candidates", [])],
                    "look_alike_sound_alike": bool(res.get("lasa")), "needs_strength": bool(res.get("needs_strength")),
                    "do_not_retry": True,
                    "instruction": "Read the candidates and ask the picker to say the full drug name and strength. Never pick one yourself."}
        self.metrics.record_entity_attempt(True)
        did = res["drug_id"]
        s, hit = await self._cached("drug_stock", did, lambda: self.pharmacy.get_drug_stock(did), config.STOCK_CACHE_TTL_SECONDS)
        state.stock_checked[did] = s["usable_on_hand"]
        line = None
        if state.active_rx_id:
            prog = self.pharmacy.rx_progress(state.active_rx_id)
            line = next((l for l in prog["lines"] if l["drug_id"] == did), None)
        self._trace(state, f"find_drug({did})", f"{s['usable_on_hand']} usable on hand in {len(s['batches'])} batch(es) [{'CACHE HIT' if hit else 'LIVE'}]",
                    (time.perf_counter() - t0) * 1000, "CACHE_HIT" if hit else "CACHE_MISS")
        return {
            "status": "OK",
            "drug": {k: s[k] for k in ("drug_id", "name", "strength", "form", "pack", "schedule", "cold_chain", "price_inr")},
            "batches_fefo": [{k: b[k] for k in ("batch_id", "expiry_label", "on_hand", "rack", "expired")} for b in s["batches"]],
            "look_alike_sound_alike_partners": [self._drug_brief(p)["name"] for p in res.get("lasa_partners", [])],
            "on_active_rx": {"qty_prescribed": line["qty_prescribed"], "qty_picked": line["qty_picked"]} if line else None,
            "source": "Catalog and batch stock (mock store system)", "cache_hit": hit, "scheduling": "WHEN_IDLE",
        }

    async def _tool_get_compliance_steps(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        rid = str(args.get("rx_id") or state.active_rx_id or "")
        res = self.resolver.resolve_rx(rid)
        rid = res.get("rx_id") or state.active_rx_id
        if not rid:
            return {"status": "NOT_FOUND", "message": "Open a prescription first.", "do_not_retry": True}
        if rid != state.active_rx_id:
            await self.route_tool_call(state.session_id, "open_rx", {"rx_query": rid})
        prog = self.pharmacy.rx_progress(rid)
        self.register_rx_obligations(state, rid, prog["lines"], mark_delivered=True)
        if state.step in ("IDENTIFY", "REVIEW") and self.unacknowledged_obligations_for_active(state):
            state.step = "COMPLY"
        self._trace(state, f"get_compliance_steps({rid})", f"{len(self.unacknowledged_obligations_for_active(state))} pending", (time.perf_counter() - t0) * 1000, "INFO")
        return {
            "status": "OK",
            "compliance_steps": [{"id": ob.obligation_id, "kind": ob.kind, "status": ob.status, "instruction": ob.instruction}
                                 for ob in state.obligations.values() if ob.rx_id == rid],
            "source": "Compliance rules (controlled)", "scheduling": "WHEN_IDLE",
        }

    # --- State / write / human tools ---

    async def _tool_log_compliance_ack(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        picker = self._picker(state)
        spk_ok, spk_msg = self.trust.verify_speaker(picker, state.speaker_source)
        if not spk_ok:
            self._trace(state, "log_compliance_ack", spk_msg, 0.5, "POLICY_DENY")
            return {"status": "DENIED", "rule_id": "R2", "reason": spk_msg, "do_not_retry": True}
        text = normalize_for_rules(f"{args.get('acknowledgement_text', '')} {state.last_utterance}")
        kinds = {k for k, phrases in config.COMPLIANCE_ACK_PHRASES.items() if any(p in text for p in phrases)}
        acked = 0
        for ob in self.unacknowledged_obligations_for_active(state):
            if ob.kind in kinds:
                ob.status = "ACKNOWLEDGED"
                ob.needs_redelivery = False
                acked += 1
        still = self.unacknowledged_obligations_for_active(state)
        if not still and state.step in ("IDENTIFY", "REVIEW", "COMPLY"):
            state.step = "PICK"
        if not acked:
            return {"status": "NOT_MATCHED", "do_not_retry": True, "pending": [ob.instruction for ob in still],
                    "instruction": "The picker's words did not confirm a specific step. Repeat the pending step and ask them to confirm it."}
        self._trace(state, "log_compliance_ack", f"Verified picker acknowledged {acked} compliance step(s); {len(still)} still pending", (time.perf_counter() - t0) * 1000, "SAFETY")
        self.event(state.session_id, "COMPLIANCE_ACKNOWLEDGED", {"rx_id": state.active_rx_id, "kinds": sorted(kinds), "text": args.get("acknowledgement_text", "")})
        return {"status": "OK", "acknowledged_count": acked, "still_pending": [ob.instruction for ob in still], "workflow_step": state.step}

    async def _tool_pick_item(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        state.pending_new_rx = None      # the picker moved on to picking: the unconfirmed new Rx is dropped
        return await self._stage_pick(state, args, t0)

    async def _tool_ask_pharmacist(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        reason = str(args.get("reason", "")).strip() or "Picker requested pharmacist guidance"
        item = self.trust.enqueue_supervisor_approval(state.session_id, {
            "rx_id": state.active_rx_id or "-", "question": reason, "picker_id": state.picker_id, "drug_id": None, "quantity": 0,
            "supervisor_reasons": [f"Question from picker: {reason}"],
            "evidence": {"picker_utterance": state.last_utterance, "recent_transcript_window": state.recent_turns[-3:]},
        }, kind="ADVICE")
        self.metrics.human_interventions += 1
        self._trace(state, f"ASK_PHARMACIST ({item['approval_id']})", reason, (time.perf_counter() - t0) * 1000, "HUMAN")
        self._spawn(self._counter_changed(), "counter_push")
        return {"status": "SENT_TO_PHARMACIST", "approval_id": item["approval_id"], "do_not_retry": True,
                "instruction": "Tell the picker the pharmacist has been asked; you will relay the answer when it arrives."}

    async def _tool_cancel_last_action(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        picker = self._picker(state)
        ok, msg, rec = self.trust.pop_undoable_bundle(state.session_id, picker, state.speaker_source)
        if not ok or not rec:
            # A pick still waiting in the outbox can be cancelled before it ever reaches the inventory system
            if self.trust.verify_speaker(picker, state.speaker_source)[0] and self.store.outbox_cancel_for(state.session_id):
                state.last_undo_ts = time.time()
                self._trace(state, "cancel_last_action", "Cancelled a queued pick before it reached the inventory system", 0.5, "POLICY_OK")
                return {"status": "UNDONE", "details": ["Queued pick cancelled before it reached the inventory system"]}
            self._trace(state, "cancel_last_action", msg, 0.6, "POLICY_DENY")
            return {"status": "DENIED", "reason": msg, "do_not_retry": True}
        try:
            undone = await self.pharmacy.undo_pick(rec["pick_id"], picker["id"])
        except PharmacyBusinessError as exc:
            self._trace(state, "cancel_last_action", str(exc), 0.6, "POLICY_DENY")
            return {"status": "DENIED", "reason": str(exc), "do_not_retry": True}
        self.prefetch.invalidate_stock(rec["drug_id"])
        self.prefetch.invalidate_rx(rec["rx_id"])
        state.step = "PICK"
        state.last_undo_ts = time.time()
        summary = "; ".join(undone["undone"])
        self._trace(state, "cancel_last_action", f"UNDONE: {summary}", (time.perf_counter() - t0) * 1000, "POLICY_OK")
        self.event(state.session_id, "PICK_UNDONE", undone)
        self._spawn(self._counter_changed(), "counter_push")
        return {"status": "UNDONE", "details": undone["undone"]}

    # --- Staging, Policy Check, Second Listener ---

    def _save_evidence_clip(self, token: str, pcm: bytes) -> str | None:
        if not (self.persist and pcm):
            return None
        try:
            config.EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
            clip_id = token[:12]
            with wave.open(str(config.EVIDENCE_DIR / f"{clip_id}.wav"), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(config.INPUT_SAMPLE_RATE)
                wf.writeframes(pcm)
            return clip_id
        except Exception:
            telemetry.log("evidence.clip_save_failed", level="error", exc_info=True)
            return None

    def _warnings(self, state: SessionState, drug: dict[str, Any], batch: dict[str, Any], batches: list[dict[str, Any]],
                  qty: int, rx_line: dict[str, Any] | None, lasa_partners: list[str]) -> tuple[list[str], list[str]]:
        tamil = self._tamil(state)
        warn, flags = [], []
        if 0 <= batch["days_to_expiry"] <= config.NEAR_EXPIRY_DAYS:
            flags.append("NEAR_EXPIRY")
            warn.append(f"expiry {batch['expiry_label']}, {batch['days_to_expiry']} " + ("naal thaan irukku." if tamil else "din baaki."))
        earlier = next((b for b in batches if not b["expired"] and b["on_hand"] >= qty and b["expiry"] < batch["expiry"]), None)
        if earlier:
            flags.append("FEFO_SKIPPED")
            warn.append(f"FEFO: {earlier['batch_id']} ({earlier['expiry_label']}) " + ("mudhalla edukkanum." if tamil else "pehle nikalna chahiye."))
        if lasa_partners:
            flags.append("LASA")
            names = ", ".join(self.pharmacy.all_drugs_sync()[p]["name"] for p in lasa_partners)
            warn.append(f"{drug['name']}, {names} " + ("illa." if tamil else "nahi."))
        if drug.get("schedule") == "H1":
            flags.append("H1")
        if drug.get("cold_chain"):
            flags.append("COLD_CHAIN")
        if not rx_line:
            flags.append("OTC_ADD_ON")
            warn.append("OTC add-on, prescription-la illa." if tamil else "OTC add-on, parche par nahi hai.")
        return warn, flags

    async def _stage_pick(self, state: SessionState, args: dict[str, Any], t0: float) -> dict[str, Any]:
        session_id = state.session_id
        picker = self._picker(state)
        nick, corr = self._nick_corr(state)
        tamil = self._tamil(state)

        # Prescription: the spoken one (opened if different) or the active one
        if args.get("rx_id"):
            rres = self.resolver.resolve_rx(str(args["rx_id"]), corr)
            if rres["status"] == "RESOLVED" and rres["rx_id"] != state.active_rx_id:
                await self.route_tool_call(session_id, "open_rx", {"rx_query": rres["rx_id"]})
        if not state.active_rx_id:
            return {"status": "NEED_RX", "do_not_retry": True,
                    "message": "Kaunsa Rx? Rx number ya token batayein." if not tamil else "Entha Rx? Rx number allathu token sollunga."}
        rx_id = state.active_rx_id
        rx = self.pharmacy.all_rx_sync()[rx_id]

        # Drug: never guessed. Ambiguity (LASA, strength) goes back to the picker.
        d_query = args.get("drug_query")
        if d_query:
            dres = self.resolver.resolve_drug(str(d_query), nick, corr)
            if dres["status"] != "RESOLVED":
                self.metrics.record_entity_attempt(False)
                cands = [self._drug_brief(c) for c in dres.get("candidates", [])]
                if dres.get("lasa"):
                    msg = ("Milte-julte naam wali dawa: " + " ya ".join(c["name"] for c in cands) + ". Poora naam aur strength bolein."
                           if not tamil else "Orey maadhiri peyar: " + " allathu ".join(c["name"] for c in cands) + ". Muzhu peyar, strength sollunga.")
                elif cands:
                    msg = ("Kaunsi? " + " ya ".join(c["name"] for c in cands) + ". Strength ke saath bolein."
                           if not tamil else "Edhu? " + " allathu ".join(c["name"] for c in cands) + ". Strength-oda sollunga.")
                else:
                    msg = (f"'{d_query}' catalog mein nahi mila. Dawa ka poora naam bolein."
                           if not tamil else f"'{d_query}' catalog-la illa. Marundhu peyar muzhusa sollunga.")
                self._trace(state, "CLARIFY_DRUG", f"{dres['status']} '{d_query}' -> {dres.get('candidates')}", (time.perf_counter() - t0) * 1000, "POLICY_HOLD")
                if dres.get("lasa"):
                    self.event(session_id, "LASA_CLARIFIED", {"heard": str(d_query)[:80], "candidates": dres.get("candidates", [])})
                return {"status": "CLARIFY_DRUG", "candidates": cands, "look_alike_sound_alike": bool(dres.get("lasa")),
                        "needs_strength": bool(dres.get("needs_strength")), "message": msg, "do_not_retry": True}
            self.metrics.record_entity_attempt(True)
            # A newly spoken item carries only the expiry spoken with it (never one from an earlier turn)
            state.staged_expiry = None
            state.staged_drug_id = dres["drug_id"]
            state.last_drug_match = {"phrase": dres.get("matched_phrase", ""), "via": dres.get("matched_via", "")}
            lasa_partners = dres.get("lasa_partners", [])
        else:
            lasa_partners = self.resolver.lasa_partners(state.staged_drug_id) if state.staged_drug_id else []
        if not state.staged_drug_id:
            return {"status": "CLARIFY_DRUG", "do_not_retry": True,
                    "message": "Kaunsi dawa? Naam, strength aur quantity bolein." if not tamil else "Entha marundhu? Peyar, strength, quantity sollunga."}
        drug_id = state.staged_drug_id
        drug = self.pharmacy.all_drugs_sync()[drug_id]

        qty = self.resolver.parse_quantity(args.get("quantity"), default=state.staged_quantity)
        state.staged_quantity = qty
        if args.get("expiry"):
            exp_raw = str(args["expiry"])
            state.staged_expiry = exp_raw if re.fullmatch(r"20\d{2}-\d{2}", exp_raw) else (self.resolver.parse_expiry(exp_raw) or state.staged_expiry)
        spoken_expiry = state.staged_expiry

        # Quantity provenance (R1/R11): any quantity other than 1 must be traceable to the picker's recent speech
        provenance = {"rx_id": PROV_STRUCTURED_TOOL, "drug_id": state.speaker_source, "quantity": state.speaker_source}
        if qty != 1:
            spoken_qtys: set[int] = set()
            for turn in state.recent_turns[-config.QTY_PROVENANCE_TURN_WINDOW:]:
                spoken_qtys |= self.resolver.spoken_quantities(turn)
            if qty not in spoken_qtys:
                provenance["quantity"] = PROV_FREE_TEXT_NOTE
                self._trace(state, "QTY_PROVENANCE", f"Quantity {qty} not found in the picker's recent speech {sorted(spoken_qtys)}", 0.2, "POLICY_DENY")

        # Live stock (R3: cached stock never authorises a pick). Fails closed if the inventory system is down.
        try:
            live = await asyncio.wait_for(self.pharmacy.get_drug_stock(drug_id), timeout=config.TOOL_TIMEOUT_SEC)
        except (PharmacyUnavailable, asyncio.TimeoutError) as exc:
            self.fail(session_id, telemetry.STORE_UNAVAILABLE, stage="stage_pick", error=str(exc) or "timeout")
            self._trace(state, "STAGE_BLOCKED", "Inventory unreachable; cannot verify batch stock (fail closed)", (time.perf_counter() - t0) * 1000, "POLICY_DENY")
            return {"status": "UNAVAILABLE", "do_not_retry": True,
                    "instruction": "The inventory system is unreachable, so stock cannot be verified. Tell the picker; nothing was staged."}
        batches = live["batches"]
        state.stock_checked[drug_id] = live["usable_on_hand"]

        # Batch: the spoken expiry decides; otherwise first-expiry-first-out
        if spoken_expiry:
            same = [b for b in batches if b["expiry"] == spoken_expiry]
            batch = next((b for b in same if b["on_hand"] >= qty), same[0] if same else None)
        else:
            usable = [b for b in batches if not b["expired"]]
            batch = next((b for b in usable if b["on_hand"] >= qty), usable[0] if usable else None)

        rx_line = next((ln for ln in rx["lines"] if ln["drug_id"] == drug_id), None)
        already = self.pharmacy.picked_qty(rx_id, drug_id)
        unacked = [ob.instruction for ob in self.unacknowledged_obligations_for_active(state)]

        policy = self.trust.evaluate_pick_policy(
            session_id=session_id, picker=picker, speaker_source=state.speaker_source, provenance=provenance,
            rx=rx, drug=drug, rx_line=rx_line, batch=batch, quantity=qty, unacknowledged_obligations=unacked,
            already_picked=already, spoken_expiry=spoken_expiry,
        )
        if policy["status"] == "DENY":
            if policy.get("raise_alert") and batch:
                self.pharmacy.send_alert("HIGH_COMPLIANCE", f"Expired batch {batch['batch_id']} of {drug_id} ({batch['expiry_label']}) found at rack {batch.get('rack', '?')}; pull it from the shelf.",
                                         {"session_id": session_id, "rx_id": rx_id, "batch_id": batch["batch_id"]})
                self.event(session_id, "EXPIRED_BATCH_BLOCKED", {"drug_id": drug_id, "batch_id": batch["batch_id"], "rx_id": rx_id})
                self._spawn(self._counter_changed(), "counter_push")
            self._trace(state, f"POLICY_DENY ({policy['rule_id']})", policy["reason"], (time.perf_counter() - t0) * 1000, "POLICY_DENY")
            say = None
            if policy["rule_id"] == "R12":
                obs = self.unacknowledged_obligations_for_active(state)
                if obs:
                    say = ("Mudhalla: " if self._tamil(state) else "Pehle: ") + self.speak_obligation(obs[0])
            return {"status": "BLOCKED_BY_POLICY", "rule_id": policy["rule_id"], "reason": policy["reason"],
                    "say_to_picker": say,
                    "pending_compliance_steps": unacked, "do_not_retry": True,
                    "instruction": "Tell the picker why, in one sentence. Do not retry the same request."}

        # Second Listener during read-back preparation (warm path). Fails closed if the STT is down.
        second = await self.trust.run_second_listener(
            rolling_pcm_bytes=bytes(state.rolling_pcm), gemini_transcript=state.last_utterance,
            expected_rx_id=rx_id, expected_drug_id=drug_id, expected_qty=qty, expected_expiry=batch["expiry"],
            simulated_override_transcript=state.simulated_second_listener_text,
        )
        if second["status"] == "DISAGREE":
            self.fail(session_id, telemetry.STT_DISAGREE, mismatches=second["mismatches"])
            self._trace(state, "SECOND_LISTENER_MISMATCH", "; ".join(second["mismatches"]), (time.perf_counter() - t0) * 1000, "POLICY_HOLD")
            return {"status": "SECOND_LISTENER_DISAGREEMENT", "mismatches": second["mismatches"],
                    "targeted_question": second["clarifying_question"], "do_not_retry": True,
                    "instruction": "Ask the targeted question; do not stage the pick until the picker answers."}
        strict = second["status"] == SL_UNAVAILABLE
        if strict:
            self.fail(session_id, telemetry.STT_UNAVAILABLE, error=second["error"])

        warnings, flags = self._warnings(state, drug, batch, batches, qty, rx_line, lasa_partners)
        evidence = {
            "picker_utterance": state.last_utterance,
            "recent_transcript_window": state.recent_turns[-3:],
            "rx_record": f"{rx_id} (token {rx.get('token')}, {rx.get('patient_label')})",
            "compliance_acked": [ob.obligation_id for ob in state.obligations.values() if ob.rx_id == rx_id and ob.status == "ACKNOWLEDGED"],
            "drug_match": (state.last_drug_match or {}).get("via", ""),
            "second_listener": second["status"],
            "second_listener_independent": second["independent"],
            "second_listener_verified": second["agreed"] and second["independent"],
            "batch_snapshot": f"{batch['batch_id']}: {batch['on_hand']} on hand, expiry {batch['expiry_label']}, rack {batch.get('rack')}",
            "flags": flags,
            "trace_id": state.trace_id,
        }
        pending = self.trust.create_pending_confirmation(
            session_id=session_id,
            technician=picker,
            bundle={
                "rx_id": rx_id, "line_no": rx_line["line_no"] if rx_line else None,
                "drug_id": drug_id, "drug_name": drug["name"], "batch_id": batch["batch_id"],
                "expiry": batch["expiry"], "expiry_label": batch["expiry_label"],
                "quantity": qty, "unit": _unit_for(drug), "unit_price_inr": drug["price_inr"],
                "warnings": warnings, "flags": flags,
                "requires_supervisor": policy["requires_supervisor"], "supervisor_reasons": policy["supervisor_reasons"],
                "picker_id": picker["id"], "evidence": evidence,
            },
            strict=strict,
        )
        clip_id = self._save_evidence_clip(pending["token"], bytes(state.rolling_pcm))
        if clip_id:
            pending["evidence"]["audio_clip_id"] = clip_id
            self.trust.set_pending(session_id, pending)

        if state.step not in ("APPROVE",):
            state.step = "PICK"
        self._trace(state, "HOLD_FOR_CONFIRMATION",
                    f"{pending['spoken_readback']} [Token {pending['token'][:8]} valid 60s · 2nd listener {second['status']}]",
                    (time.perf_counter() - t0) * 1000, "POLICY_HOLD")
        return {
            "status": "AWAITING_SPOKEN_CONFIRMATION",
            "read_back_to_speak": pending.get("voice_readback") or pending["spoken_readback"],
            "confirmation_token": pending["token"],
            "requires_pharmacist_after_confirm": policy["requires_supervisor"],
            "pharmacist_reasons": policy["supervisor_reasons"],
            "warnings": warnings,
            "second_listener": second["status"],
            "instruction": "Read this back exactly and wait for 'Haan'. Do not say anything is picked yet.",
        }

    # --- Confirmation, Pharmacist Decision & Commit ---

    async def confirm_pending_write(self, session_id: str, speaker_source: str = PROV_VERIFIED_SPEAKER) -> dict[str, Any]:
        """Executes when the verified picker says 'Haan'/'Sari' (or taps Confirm on their logged-in device)."""
        t0 = time.perf_counter()
        state = self.sessions[session_id]
        picker = self._picker(state)

        ok, msg, bundle = self.trust.validate_confirmation(session_id, picker, speaker_source)
        if not ok or not bundle:
            self._trace(state, "CONFIRM_REJECTED", msg, 0.8, "POLICY_DENY")
            return {"status": "DENIED", "reason": msg}

        if bundle.get("requires_supervisor"):
            item = self.trust.enqueue_supervisor_approval(session_id, bundle)
            state.step = "APPROVE"
            state.staged_drug_id = None
            state.staged_expiry = None
            state.staged_quantity = 1
            self.metrics.human_interventions += 1
            self._trace(state, f"PHARMACIST_QUEUE ({item['approval_id']})", f"Sent to pharmacist with linked evidence: {'; '.join(bundle['supervisor_reasons'])}",
                        (time.perf_counter() - t0) * 1000, "HUMAN")
            self.checkpoint(state)
            await self._counter_changed()
            return {
                "status": "SENT_TO_PHARMACIST",
                "approval_id": item["approval_id"],
                "reasons": bundle["supervisor_reasons"],
                "spoken_message": (
                    "Pharmacist ko approval ke liye bhej diya. Tab tak agla item bolein."
                    if not self._tamil(state)
                    else "Pharmacist approval-ku anuppiyachu. Adutha item sollunga."
                ),
            }
        return await self._commit_pick(session_id, bundle, t0)

    async def handle_supervisor_decision(self, approval_id: str, approved: bool, note: str = "", supervisor_name: str = "Pharmacist") -> dict[str, Any]:
        t0 = time.perf_counter()
        resolved = self.trust.resolve_supervisor_approval(approval_id, approved, supervisor_name=supervisor_name, note=note)
        if not resolved:
            return {"status": "NOT_FOUND", "message": "Approval ID not found or already resolved."}

        session_id = resolved["session_id"]
        state = self._ensure_state(session_id, resolved["bundle"].get("picker_id"))
        if not state:
            return {"status": "SESSION_GONE", "approval_id": approval_id, "session_id": session_id,
                    "message": "Picker session no longer known; nothing committed."}
        telemetry.bind(session_id=session_id)
        tamil = self._tamil(state)

        if resolved.get("kind") == "ADVICE":
            spoken = (f"Pharmacist ka jawab ({approval_id}): {note or ('theek hai' if approved else 'abhi mat karo')}."
                      if not tamil else f"Pharmacist badhil ({approval_id}): {note or ('sari' if approved else 'ippo vendam')}.")
            self._trace(state, f"PHARMACIST_ADVICE ({approval_id})", note or resolved["status"], 1.0, "HUMAN")
            self.checkpoint(state)
            return {"status": "ADVICE_GIVEN", "approval_id": approval_id, "session_id": session_id, "spoken_message": spoken}

        if not approved:
            state.step = "PICK"
            self._trace(state, f"PHARMACIST_REJECTED ({approval_id})", note or "Rejected by pharmacist", 1.0, "POLICY_DENY")
            spoken = (
                f"Pharmacist ne {approval_id} reject kiya: {note or 'koi reason nahi diya'}. Kuch pick nahi hua; dawa wapas rack mein rakhein."
                if not tamil
                else f"Pharmacist {approval_id}-ai reject pannittaanga: {note or 'reason illa'}. Ethuvum pick aagala; marundhai thirumba rack-la vaiyunga."
            )
            self.checkpoint(state)
            return {"status": "REJECTED", "approval_id": approval_id, "session_id": session_id, "note": note, "spoken_message": spoken}

        state.last_approval_ts = time.time()
        result = await self._commit_pick(session_id, resolved["bundle"], t0, approval_id=approval_id)
        return {**result, "session_id": session_id, "approval_id": approval_id}

    def _commit_failed(self, state: SessionState, reason: str, t0: float) -> dict[str, Any]:
        state.step = "PICK"
        self.fail(state.session_id, telemetry.COMMIT_FAILED, reason=reason)
        self._trace(state, "COMMIT_FAILED", reason, (time.perf_counter() - t0) * 1000, "POLICY_DENY")
        spoken = (f"Pick save nahi hua: {reason}. Stock mein koi badlaav nahi hua." if not self._tamil(state)
                  else f"Pick save aagala: {reason}. Stock maaralai.")
        self.checkpoint(state)
        return {"status": "COMMIT_FAILED", "reason": reason, "spoken_message": spoken}

    async def _commit_core(self, state: SessionState, bundle: dict[str, Any], approval_id: str | None) -> dict[str, Any]:
        """The actual store write. Raises PharmacyUnavailable / TimeoutError (transient) or returns a result dict."""
        timeout = config.STORE_WRITE_TIMEOUT_SEC
        live = await asyncio.wait_for(self.pharmacy.get_batch(bundle["batch_id"]), timeout=timeout)
        if not live or live["on_hand"] < bundle["quantity"]:
            return {"failed": f"batch {bundle['batch_id']} now has {live['on_hand'] if live else 0}, need {bundle['quantity']} (Rule R3)"}
        if live["expired"]:
            return {"failed": f"batch {bundle['batch_id']} has expired (Rule R15)"}
        try:
            pick = await asyncio.wait_for(self.pharmacy.commit_pick(
                idempotency_key=f"pick:{state.session_id}:{bundle['token']}", rx_id=bundle["rx_id"], line_no=bundle.get("line_no"),
                drug_id=bundle["drug_id"], batch_id=bundle["batch_id"], quantity=bundle["quantity"], picker_id=state.picker_id,
                session_id=state.session_id, evidence=bundle.get("evidence", {}), approval_id=approval_id,
            ), timeout=timeout)
        except PharmacyBusinessError as exc:
            return {"failed": str(exc)}
        finally:
            self.prefetch.invalidate_stock(bundle["drug_id"])
            self.prefetch.invalidate_rx(bundle["rx_id"])
        return {"pick": pick}

    def _remaining_text(self, state: SessionState, rx_id: str) -> str:
        prog = self.pharmacy.rx_progress(rx_id)
        rem = [l for l in prog["lines"] if l["remaining"]]
        tamil = self._tamil(state)
        if not rem:
            return ("Ellam aachu, counter-ku kodunga." if tamil else "Sab ho gaya, counter pe bhejein.")
        names = ", ".join(re.sub(r"\s+\d.*$", "", l["name"]) for l in rem)
        return (f"Innum {len(rem)}: {names}." if tamil else f"{len(rem)} baaki: {names}.")

    async def _commit_pick(
        self,
        session_id: str,
        bundle: dict[str, Any],
        t0: float,
        approval_id: str | None = None,
        from_outbox: bool = False,
    ) -> dict[str, Any]:
        state = self.sessions[session_id]
        picker = self._picker(state)
        tamil = self._tamil(state)
        try:
            with telemetry.span("store.commit_pick", rx=bundle["rx_id"], drug=bundle["drug_id"], from_outbox=from_outbox):
                core = await self._commit_core(state, bundle, approval_id)
        except (PharmacyUnavailable, asyncio.TimeoutError) as exc:
            if from_outbox:
                raise
            # Transient: queue the whole pick with its idempotency key; replay can never take stock twice
            self.store.outbox_enqueue(session_id, f"pick:{session_id}:{bundle['token']}",
                                      {"bundle": bundle, "approval_id": approval_id, "picker_id": picker["id"]})
            self.fail(session_id, telemetry.STORE_UNAVAILABLE, stage="commit", error=str(exc) or "timeout")
            self.trust._audit(session_id, "commit_pick", "QUEUED", "R13", "Inventory unavailable; pick queued with idempotency key", bundle, {"commit": "OUTBOX"})
            state.step = "PICK"
            state.last_queued_ts = time.time()
            self._trace(state, "QUEUED_FOR_STORE", "Inventory unavailable; pick queued and will replay automatically", (time.perf_counter() - t0) * 1000, "FALLBACK")
            spoken = ("Inventory system abhi jawab nahi de raha. Pick queue mein surakshit hai; system wapas aate hi apne aap save hoga, main bata dunga."
                      if not tamil else "Inventory system ippo respond pannala. Pick queue-la safe-a irukku; system vandhadhum automatic-a save aagum, naan solren.")
            self.checkpoint(state)
            await self._counter_changed()
            return {"status": "QUEUED", "spoken_message": spoken}

        if "failed" in core:
            return self._commit_failed(state, core["failed"], t0)

        pick = core["pick"]
        committed_info = {"pick_id": pick["pick_id"], "rx_id": pick["rx_id"], "drug_id": pick["drug_id"],
                          "batch_id": pick["batch_id"], "quantity": pick["quantity"], "approval_id": approval_id}
        self.trust.register_committed_bundle(session_id, picker["id"], pick["rx_id"], committed_info)
        self.trust._audit(session_id, "commit_pick", "ALLOW", "R1-R17_PASS", f"Committed {pick['pick_id']}", bundle, {"commit": "STORE"})
        prog = self.pharmacy.rx_progress(pick["rx_id"])
        if state.active_rx_id == pick["rx_id"]:
            state.step = "HANDOFF" if prog["all_done"] else "PICK"
        state.staged_drug_id = None
        state.staged_quantity = 1
        state.staged_expiry = None
        state.last_commit_ts = time.time()
        state.last_committed_pick = pick["pick_id"]
        self.metrics.completed_transactions += 1

        # Spoken: short. The pick ID, batch, stock left and the undo window are on the picker's screen.
        short = re.sub(r"\s+(tablet|capsule|pen|sachet)$", "", pick["drug_name"])
        if tamil:
            sup_prefix = "Pharmacist approve pannitanga. " if approval_id else ""
            sync_prefix = "Sync aachu. " if from_outbox else ""
            spoken = f"{sync_prefix}{sup_prefix}Aachu: {short}, {pick['quantity']}. {self._remaining_text(state, pick['rx_id'])}"
        else:
            sup_prefix = "Pharmacist ne approve kiya. " if approval_id else ""
            sync_prefix = "Sync ho gaya. " if from_outbox else ""
            spoken = f"{sync_prefix}{sup_prefix}Ho gaya: {short}, {pick['quantity']}. {self._remaining_text(state, pick['rx_id'])}"
        full_note = (f"{pick['pick_id']} committed: {pick['drug_id']} x {pick['quantity']}, batch {pick['batch_id']} "
                     f"({pick['remaining_in_batch']} left in batch); undo open 60 s"
                     + (f"; pharmacist approved {approval_id}" if approval_id else ""))

        self._trace(state, "COMMITTED_TO_STORE", f"{full_note}. Said: {spoken}", (time.perf_counter() - t0) * 1000, "POLICY_OK")
        self.event(session_id, "PICK_COMMITTED", committed_info)
        self.checkpoint(state)
        await self._counter_changed()
        return {"status": "COMMITTED", "pick": pick, "spoken_message": spoken}

    # --- Counter: one-click verify & bill ---

    async def verify_and_bill(self, rx_id: str, pharmacist_name: str = "Pharmacist") -> dict[str, Any]:
        """Pharmacist channel only. Bill is built from committed picks; one bill per Rx (a double click returns it again)."""
        rx = self.pharmacy.all_rx_sync().get(rx_id)
        if not rx:
            return {"status": "NOT_FOUND", "reason": f"{rx_id} not found"}
        existing = next((b for b in self.pharmacy.state["bills"] if b["rx_id"] == rx_id), None)
        if existing:
            return {"status": "BILLED", "bill": existing, "deduplicated": True}
        held = [a["approval_id"] for a in self.trust.supervisor_queue.values()
                if a.get("kind", "WRITE") == "WRITE" and a["bundle"].get("rx_id") == rx_id and a["status"] in ("PENDING", "ESCALATED")]
        if held:
            return {"status": "DENIED", "reason": f"Decide the held pick(s) first: {', '.join(held)}"}
        staging = [sid for sid, p in self.trust.pending_confirmations.items() if p.get("rx_id") == rx_id]
        if staging:
            return {"status": "DENIED", "reason": "A pick for this Rx is being read back to the picker right now; bill after it is confirmed or dropped."}
        if any(p.get("bundle", {}).get("rx_id") == rx_id for p in self.store.outbox_queued_payloads()):
            return {"status": "DENIED", "reason": "A pick for this Rx is queued for the inventory system; bill after it syncs."}
        try:
            bill = await asyncio.wait_for(self.pharmacy.create_bill(f"bill:{rx_id}", rx_id, pharmacist_name), timeout=config.STORE_WRITE_TIMEOUT_SEC)
        except PharmacyBusinessError as exc:
            return {"status": "DENIED", "reason": str(exc)}
        except (PharmacyUnavailable, asyncio.TimeoutError) as exc:
            self.fail(None, telemetry.STORE_UNAVAILABLE, stage="bill", error=str(exc) or "timeout")
            return {"status": "UNAVAILABLE", "reason": "Inventory / billing system unreachable; nothing was billed. Try again."}
        self.prefetch.invalidate_rx(rx_id)
        self.trust._audit("counter", "bill", "ALLOW", "R10", f"{pharmacist_name} billed {rx_id} as {bill['bill_id']}",
                          {"rx_id": rx_id, "bill_id": bill["bill_id"], "total_inr": bill["total_inr"]}, {"approver": "AUTHENTICATED_PHARMACIST_COUNTER"})
        self.event(None, "BILL_CREATED", {"rx_id": rx_id, "bill_id": bill["bill_id"], "total_inr": bill["total_inr"]})
        for sid in {p["session_id"] for p in self.pharmacy.state["picks"] if p.get("bill_id") == bill["bill_id"]}:
            st = self.sessions.get(sid)
            if st and st.active_rx_id == rx_id:
                st.step = "IDENTIFY"
            if st:
                st.last_commit_ts = time.time()
            await self._notify(sid, (f"{rx_id} bill aayiduchu ({bill['bill_id']}). Nandri." if self._tamil(st)
                                     else f"{rx_id} ka bill ho gaya ({bill['bill_id']}). Shukriya."))
        await self._counter_changed()
        return {"status": "BILLED", "bill": bill}

    # --- Background maintenance: outbox replay + approval timeouts ---

    async def _notify(self, session_id: str, text: str) -> None:
        state = self.sessions.get(session_id)
        if state:
            state.notifications.append({"ts": time.time(), "text": text})
            del state.notifications[:-10]
        if self.notifier:
            try:
                await self.notifier(session_id, text)
            except Exception:
                telemetry.log("notify_failed", level="error", exc_info=True)

    async def drain_outbox(self, now: float | None = None) -> list[dict[str, Any]]:
        results = []
        for item in self.store.outbox_due(now or time.time()):
            payload = item["payload"]
            sid = item["session_id"]
            state = self._ensure_state(sid, payload.get("picker_id"))
            if not state:
                continue
            # Replay under the original request's trace id, so one trace spans "haan" -> queue -> sync
            telemetry.bind(session_id=sid, trace_id=payload["bundle"].get("evidence", {}).get("trace_id") or telemetry.new_trace_id())
            attempts = item["attempts"] + 1
            try:
                res = await self._commit_pick(sid, payload["bundle"], time.perf_counter(),
                                              approval_id=payload.get("approval_id"), from_outbox=True)
            except (PharmacyUnavailable, asyncio.TimeoutError) as exc:
                if attempts >= config.OUTBOX_MAX_ATTEMPTS:
                    self.store.outbox_update(item["id"], "GAVE_UP", attempts, str(exc))
                    self.fail(sid, telemetry.OUTBOX_GAVE_UP, attempts=attempts)
                    self.pharmacy.send_alert("HIGH", f"Queued pick for {payload['bundle']['rx_id']} could not reach the inventory system", {"session_id": sid})
                    await self._notify(sid, "Queued pick inventory tak nahi pahunch paya; pharmacist ko alert bhej diya hai.")
                else:
                    delay = config.OUTBOX_BASE_RETRY_SEC * (2 ** min(attempts, 6))
                    self.store.outbox_update(item["id"], "QUEUED", attempts, str(exc) or "timeout", time.time() + delay)
                continue
            self.store.outbox_update(item["id"], "DONE" if res["status"] == "COMMITTED" else "FAILED", attempts)
            results.append(res)
            await self._notify(sid, res.get("spoken_message", ""))
        return results

    async def check_approval_timeouts(self, now: float | None = None) -> list[dict[str, Any]]:
        escalated = self.trust.escalate_stale_approvals(now)
        for item in escalated:
            sid = item["session_id"]
            self.fail(sid, telemetry.APPROVAL_TIMEOUT, approval_id=item["approval_id"], escalated_to=item["escalated_to"])
            self.pharmacy.send_alert("MEDIUM", f"{item['approval_id']} waited {config.APPROVAL_TIMEOUT_SEC}s; escalated to {item['escalated_to']}", {"session_id": sid})
            await self._notify(sid, f"Pharmacist ne abhi jawab nahi diya; {item['approval_id']} {item['escalated_to']} ko bhej diya gaya hai.")
        if escalated:
            await self._counter_changed()
        return escalated

    async def run_maintenance(self) -> None:
        await self.drain_outbox()
        await self.check_approval_timeouts()

    # --- Deterministic fallback reply (watchdog, loop guard, model outage) ---

    def holding_line(self, session_id: str) -> str:
        """Said while the model is still busy with tool calls. Makes no claim, so it can never break grounding."""
        state = self.sessions.get(session_id)
        return "Oru nimisham, stock paakkuren." if self._tamil(state) else "Ek second, stock dekh raha hoon."

    def fallback_reply(self, session_id: str) -> str:
        state = self.sessions.get(session_id)
        if not state:
            return "Ek second, system check kar raha hoon."
        tamil = self._tamil(state)
        pending = self.trust.pending_confirmations.get(session_id)
        if pending:
            return pending.get("voice_readback") or pending["spoken_readback"]
        unacked = self.unacknowledged_obligations_for_active(state)
        if unacked:
            return self.speak_obligation(unacked[0])
        if state.step == "APPROVE":
            return "Pharmacist approval-kaga wait pannrom; adutha item sollunga." if tamil else "Pharmacist ke jawab ka intezaar hai; tab tak agla item bolein."
        if not state.active_rx_id:
            return "Entha Rx? Rx number allathu token sollunga." if tamil else "Kaunsa Rx? Rx number ya token batayein."
        return ("Oru nimisham. Marundhu peyar, strength, quantity, expiry thirumba sollunga?" if tamil
                else f"Ek second, {state.active_rx_id} khula hai. Dawa, strength, quantity aur expiry dobara bolein?")

    # --- Grounding: check what the agent said against the system of record ---

    def check_agent_output(self, session_id: str, text: str, source: str = "model") -> dict[str, Any]:
        state = self.sessions.get(session_id)
        if not state or not text.strip():
            return {"violations": [], "correction": None}
        now = time.time()
        win = config.GROUNDING_COMMIT_WINDOW_SEC
        facts = {
            "pick_ids": self.pharmacy.all_pick_ids(),
            "bill_ids": self.pharmacy.all_bill_ids(),
            "recent_commit": now - state.last_commit_ts < win,
            "recent_queued": now - state.last_queued_ts < win,
            "recent_approval": now - state.last_approval_ts < win,
            "recent_undo": now - state.last_undo_ts < win,
            "pending": self.trust.pending_confirmations.get(session_id),
        }
        violations = self.grounding.check(text, facts)
        self.event(session_id, "AGENT_OUTPUT", {"source": source, "text": text[:500], "violations": [v["rule"] for v in violations]})
        if source == "agent":
            self.metrics.agent_speech_sec += len(text.split()) / 2.5  # simulator estimate (~150 words/min)
        if not violations:
            return {"violations": [], "correction": None}

        self.metrics.grounding_violations += len(violations)
        self.fail(session_id, telemetry.GROUNDING_VIOLATION, rules=[v["rule"] for v in violations], text=text[:200])
        rules = {v["rule"] for v in violations}
        truth: list[str] = []
        if rules & {"G2", "G3"}:
            truth.append(f"The last saved pick is {state.last_committed_pick}." if state.last_committed_pick else "Nothing has been picked or billed yet.")
        if "G4" in rules:
            truth.append("The pharmacist has not approved this yet.")
        if "G5" in rules:
            truth.append("Nothing was undone.")
        if "G1" in rules:
            truth.append(f"The open prescription is {state.active_rx_id}." if state.active_rx_id else "No prescription is open yet.")
        if facts["pending"]:
            truth.append(f"Still waiting for confirmation: {facts['pending']['spoken_readback']}")
        correction = "Correction: " + " ".join(truth)
        self._trace(state, "GROUNDING_CORRECTION", f"{', '.join(sorted(rules))}: {correction}", 0.2, "POLICY_DENY")
        return {"violations": violations, "correction": correction}

    def resume_note(self, session_id: str) -> str:
        """State note sent to Gemini after a reconnect so the conversation continues where it was."""
        state = self.sessions[session_id]
        unacked = [ob.instruction for ob in self.unacknowledged_obligations_for_active(state)]
        pending = self.trust.pending_confirmations.get(session_id)
        return (
            f"[ORCHESTRATOR_STATE_NOTE - session resumed]: Workflow step {state.step}. Rx {state.active_rx_id or 'not yet identified'}. "
            f"Pending compliance steps: {unacked or 'none'}. Pending read-back: {pending['spoken_readback'] if pending else 'none'}. "
            "Tell the picker briefly that you are back and where you left off."
        )

    def session_start_rx_queue(self, picker: dict[str, Any]) -> list[str]:
        """Stable facts about the picker's assigned prescriptions, given to Gemini at session start (no tool call needed)."""
        lines = []
        for rid in picker.get("assigned_rx", [])[:6]:
            rx = self.pharmacy.all_rx_sync().get(rid)
            if not rx or rx.get("status") in ("BILLED", "CANCELLED"):
                continue
            prog = self.pharmacy.rx_progress(rid)
            flags = sorted({f for l in prog["lines"] for f, on in (("H1", l["schedule"] == "H1"), ("COLD", l["cold_chain"])) if on})
            lines.append(f"{rid} · token {rx.get('token')} · {rx.get('patient_label')} · {len(prog['lines'])} items "
                         f"({sum(1 for l in prog['lines'] if l['remaining'])} to pick) · status {rx.get('status')}"
                         + (f" · compliance: {', '.join(flags)}" if flags else ""))
        return lines

    # --- UI snapshots (scoped) ---

    def _compact_approval(self, item: dict[str, Any], with_evidence: bool) -> dict[str, Any]:
        b = item["bundle"]
        out = {
            "approval_id": item["approval_id"], "kind": item.get("kind", "WRITE"), "session_id": item["session_id"],
            "status": item["status"], "created_at": item["created_at"], "reasons": item["reasons"],
            "escalated_to": item.get("escalated_to"), "supervisor_name": item.get("supervisor_name"),
            "supervisor_note": item.get("supervisor_note"),
            "bundle": {k: b.get(k) for k in ("rx_id", "drug_id", "drug_name", "batch_id", "expiry_label", "quantity", "unit", "question", "warnings")},
        }
        if with_evidence:
            out["evidence_links"] = item.get("evidence_links", {})
            out["picker_id"] = b.get("picker_id")
        return out

    def _board_lookups(self) -> dict[str, Any]:
        """Built once per view: who is held, being read back and billed, per Rx (was re-scanned per card)."""
        held: dict[str, list[str]] = {}
        for a in self.trust.supervisor_queue.values():
            if a.get("kind", "WRITE") == "WRITE" and a["status"] in ("PENDING", "ESCALATED"):
                held.setdefault(a["bundle"].get("rx_id"), []).append(a["approval_id"])
        return {
            "held": held,
            "reading": {p.get("rx_id") for p in self.trust.pending_confirmations.values()},
            "bill": {b["rx_id"]: b["bill_id"] for b in self.pharmacy.state["bills"] if b.get("rx_id")},
            "names": {s["id"]: s["name"] for s in self.pharmacy.list_pickers()},
        }

    def _active_rx_ids(self, limit_billed: int = 12) -> list[str]:
        """Live board: every unbilled Rx, plus the most recently billed few. Older bills live in Store > Bills."""
        rxs = self.pharmacy.all_rx_sync()
        open_ids = [rid for rid, r in rxs.items() if r.get("status") not in ("BILLED", "CANCELLED")]
        billed = [rid for rid, r in rxs.items() if r.get("status") == "BILLED"]
        return open_ids + billed[-limit_billed:]

    def _rx_card(self, rx_id: str, lk: dict[str, Any] | None = None) -> dict[str, Any]:
        lk = lk or self._board_lookups()
        rx = self.pharmacy.all_rx_sync()[rx_id]
        prog = self.pharmacy.rx_progress(rx_id)
        picks = [p for p in self.pharmacy.picks_for_rx(rx_id) if p["status"] != "CANCELLED"]
        names = lk["names"]
        return {
            "rx_id": rx_id, "token": rx.get("token"), "patient_label": rx.get("patient_label"), "prescriber": rx.get("prescriber"),
            "status": rx["status"], "assigned_to": names.get(rx.get("assigned_to"), rx.get("assigned_to")),
            "lines": prog["lines"], "all_done": prog["all_done"],
            "picks": [{**{k: p.get(k) for k in ("pick_id", "drug_id", "drug_name", "batch_id", "expiry_label", "quantity",
                                                "unit_price_inr", "status", "flags", "approval_id", "created_at", "line_no")},
                       "picker": names.get(p["picker_id"], p["picker_id"])} for p in picks],
            "held": lk["held"].get(rx_id, []),
            "being_read_back": rx_id in lk["reading"],
            "bill_id": lk["bill"].get(rx_id),
            "source": rx.get("source", "counter"), "created_by": rx.get("created_by", ""),
        }

    def build_ui_snapshot(self, session_id: str) -> dict[str, Any]:
        """Picker view: only this session's data (no other picker's approvals, audit or picks)."""
        state = self.sessions.get(session_id)
        if not state:
            return {}
        picker = self._picker(state)
        pending_conf = self.trust.pending_confirmations.get(session_id)
        undo_rec = self.trust.last_committed_by_session.get(session_id)
        undo_available = bool(undo_rec and time.time() < undo_rec["undo_expires_at"])
        lk = self._board_lookups()
        rxs = self.pharmacy.all_rx_sync()
        # The picker's queue: their unbilled prescriptions (billed ones drop off; history is in Store > Bills)
        queue = [self._rx_card(r, lk) for r in picker.get("assigned_rx", [])
                 if r in rxs and (rxs[r].get("status") not in ("BILLED", "CANCELLED") or r == state.active_rx_id)][:20]
        mine = []
        for p in reversed(self.pharmacy.state["picks"]):
            if p["picker_id"] == picker["id"]:
                mine.append(p)
                if len(mine) == 10:
                    break
        return {
            "session_id": session_id,
            "picker": {k: v for k, v in picker.items() if k != "pin"},
            "workflow_step": state.step,
            "workflow_steps_all": WORKFLOW_STEPS,
            "active_rx": self._rx_card(state.active_rx_id, lk) if state.active_rx_id else None,
            "rx_queue": queue,
            "staged": {"drug_id": state.staged_drug_id, "quantity": state.staged_quantity, "expiry": state.staged_expiry},
            "obligations": [
                {"id": ob.obligation_id, "kind": ob.kind, "rx_id": ob.rx_id, "instruction": ob.instruction,
                 "status": ob.status, "needs_redelivery": ob.needs_redelivery}
                for ob in state.obligations.values()
                if not state.active_rx_id or ob.rx_id == state.active_rx_id
            ],
            "pending_confirmation": {k: v for k, v in pending_conf.items() if k not in ("evidence", "args_hash")} if pending_conf else None,
            "pending_new_rx": state.pending_new_rx,
            "undo_available": undo_available,
            "undo_record": undo_rec if undo_available else None,
            "timeline": state.timeline[-30:],
            "my_approvals": [self._compact_approval(i, False) for i in self.trust.supervisor_queue.values() if i["session_id"] == session_id],
            "my_picks": list(reversed(mine)),
            "alerts": [a for a in self.pharmacy.state["alerts"] if a.get("meta", {}).get("session_id") == session_id][-10:],
            "audit_log": [{k: v for k, v in a.items() if k != "args_preview"} for a in self.trust.audit_log if a["session_id"] == session_id][-20:],
            "outbox_backlog": self.store.outbox_backlog(session_id),
            "notifications": state.notifications[-5:],
            "memory": {
                "version": self.memory.store["version"],
                "nicknames": {picker["id"]: self.memory.store["nicknames"].get(picker["id"], {})},
                "corrections": {picker["id"]: self.memory.store["corrections"].get(picker["id"], [])},
                "pending_shift_candidates": len([c for c in self.memory.shift_candidates if c["tech_id"] == picker["id"]]),
                "can_rollback": len(self.memory.store.get("history_snapshots", [])) > 0,
            },
            "metrics": self.metrics.snapshot(self.prefetch.stats()),
            "simulate_store_outage": self.pharmacy.simulate_outage,
            "demo_mode": config.DEMO_MODE,
            "live_gemini_configured": config.GEMINI_ENABLED,
            "primary_model": config.PRIMARY_MODEL,
            "fallback_model": config.FALLBACK_MODEL,
        }

    def build_shift_summary(self, since_ts: float | None = None) -> dict[str, Any]:
        """End-of-shift summary for the store owner (English) and each picker (own language), from records only."""
        return build_shift_summary(self, since_ts)

    def build_counter_view(self) -> dict[str, Any]:
        """Counter channel (token-protected in main.py): live Rx board, approvals with evidence, bills, alerts, health."""
        since = time.time() - 3600
        lk = self._board_lookups()
        approvals = list(self.trust.supervisor_queue.values())
        open_apps = [i for i in approvals if i["status"] in ("PENDING", "ESCALATED")]
        done_apps = [i for i in approvals if i["status"] not in ("PENDING", "ESCALATED")][-20:]
        return {
            "rx_board": [self._rx_card(r, lk) for r in self._active_rx_ids()],
            "approvals": [self._compact_approval(i, True) for i in open_apps + done_apps],
            "bills": self.pharmacy.state["bills"][-10:],
            "today": self.pharmacy.today_totals(),
            "alerts": self.pharmacy.state["alerts"][-20:],
            "outbox_backlog": self.store.outbox_backlog(),
            "failures_last_hour": self.store.count_events(
                [telemetry.SESSION_DROP, telemetry.MODEL_FALLBACK, telemetry.WATCHDOG_FALLBACK, telemetry.TOOL_ERROR,
                 telemetry.TOOL_TIMEOUT, telemetry.LOOP_GUARD, telemetry.STT_UNAVAILABLE, telemetry.STORE_UNAVAILABLE,
                 telemetry.GROUNDING_VIOLATION, telemetry.APPROVAL_TIMEOUT, telemetry.COMMIT_FAILED], since),
            "metrics": self.metrics.snapshot(self.prefetch.stats()),
            "audit_log": self.store.recent_audit(limit=30),
            "simulate_store_outage": self.pharmacy.simulate_outage,
        }
