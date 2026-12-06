"""
Zone 2 · Realtime Voice Core (Session Gateway + Interactive Simulator Fallback).
- When GEMINI_API_KEY is configured and Live Mode is selected, streams 16 kHz PCM up and 24 kHz native audio
  down via Google's `google-genai` Live API (`gemini-3.8-live`, fallback `gemini-3.1-flash-live-preview`).
- When GEMINI_API_KEY is absent (or Simulator Mode is selected), executes the exact same Zone 3 Orchestrator
  & Zone 4 Trust Layer deterministically so the prototype works out-of-the-box.

Fallback ladder for voice:  Gemini 3.8 Live -> Gemini 3.1 Flash Live -> deterministic simulator voice
(browser speech) -> screen and tap. Every step down is announced to the picker and logged with a cause tag.
"""
import asyncio
import base64
import time
from typing import Any, Awaitable, Callable

from agent import config, telemetry
from agent.counter_ops import NEW_RX_RE, split_new_rx_utterance
from agent.orchestrator import (
    NON_BLOCKING_TOOLS,
    AgentOrchestrator,
    get_gemini_tool_declarations,
    model_supports_async_tools,
)
from agent.trust_layer import PROV_AMBIENT_AUDIO, PROV_VERIFIED_SPEAKER

SendJsonFn = Callable[[dict[str, Any]], Awaitable[None]]

DONE_WORDS = ["ho gaya sab", "sab ho gaya", "pack kar diya", "pack ho gaya", "counter pe bhej", "ellam mudinjathu", "pack panniten"]


def _write_reply(wres: dict[str, Any], is_tamil: bool) -> str:
    status = wres.get("status")
    if status == "AWAITING_SPOKEN_CONFIRMATION":
        return wres["read_back_to_speak"]
    if status == "SECOND_LISTENER_DISAGREEMENT":
        return wres["targeted_question"]
    if status == "UNAVAILABLE":
        return ("Inventory system abhi jawab nahi de raha, isliye stock verify nahi ho sakta. Kuch stage nahi kiya; thodi der mein dobara bolein."
                if not is_tamil else "Inventory system ippo respond pannala; stock verify panna mudiyala. Konjam neram kazhichu thirumba sollunga.")
    if status in ("CLARIFY_DRUG", "NEED_RX"):
        return wres.get("message", "Kaunsi dawa?")
    if status in ("STEP_NOT_ALLOWED", "INVALID_ARGS", "ERROR", "TIMEOUT"):
        return wres.get("instruction", "Ek second, dobara try karte hain.")
    if wres.get("say_to_picker"):
        return wres["say_to_picker"]
    return f"Policy Check ({wres.get('rule_id', 'HOLD')}): {wres.get('reason', wres.get('message', ''))}"


def _pack_reply(orchestrator: AgentOrchestrator, state: Any, pack: dict[str, Any], is_tamil: bool) -> str:
    rx = pack["rx"]
    todo = [l for l in pack["lines"] if l["remaining"]]
    # Spoken: patient and count only; the medicine list is on screen
    steps = pack["compliance_steps_say_verbatim"]
    if is_tamil:
        head = f"{rx['patient_label']}, {len(todo)} item." if todo else f"{rx['patient_label']}: ellam pick aachu."
        tail = f" Mudhalla: {steps[0]}" if steps else (" Mudhal item sollunga." if todo else "")
    else:
        head = f"{rx['patient_label']}, {len(todo)} item." if todo else f"{rx['patient_label']}: sab pick ho chuke."
        tail = f" Pehle: {steps[0]}" if steps else (" Pehla item bolein." if todo else "")
    return head + tail


async def run_simulated_turn(
    orchestrator: AgentOrchestrator,
    session_id: str,
    utterance: str,
    speaker_source: str = PROV_VERIFIED_SPEAKER,
    barge_in: bool = False,
) -> dict[str, Any]:
    """
    Executes a natural Hinglish / Tanglish picking turn through the real Orchestrator & Trust Layer when running
    without a live Gemini stream. This keyword router stands in for the LLM's dialogue policy; the tools, policy rules,
    read-back, confirmation, undo, store writes and grounding checks it uses are the same code paths Gemini tool calls use.
    """
    t0 = time.perf_counter()
    orchestrator.begin_turn(session_id, origin="simulator")
    state = orchestrator.sessions[session_id]
    picker = orchestrator.pharmacy.get_picker(state.picker_id)

    def done(reply: str, rules: dict[str, Any]) -> dict[str, Any]:
        orchestrator.metrics.record_turn_latency((time.perf_counter() - t0) * 1000)
        grounding = orchestrator.check_agent_output(session_id, reply, source="agent")
        if grounding["correction"]:
            reply = f"{reply} {grounding['correction']}"
        return {"reply": reply, "rule_events": rules, "grounding_violations": grounding["violations"]}

    if barge_in:
        orchestrator.on_barge_in(session_id, reason="simulated_barge_in")

    # 1. Transcript Rule Layer first (unsafe intent, R10, corrections, compliance acks, confirm, undo)
    rules = await orchestrator.inspect_transcript_rules(session_id, utterance, speaker_source=speaker_source)
    is_tamil = orchestrator._tamil(state)      # the language they are speaking now (detected by the rule layer)

    if rules["unsafe_interjection"]:
        return done(rules["unsafe_interjection"], rules)
    if rules["policy_denial"]:
        return done(rules["policy_denial"], rules)
    if rules["undo_result"]:
        ures = rules["undo_result"]
        if ures["status"] == "UNDONE":
            reply = (f"Done — pichla pick undo kar diya gaya: {'; '.join(ures['details'])}." if not is_tamil
                     else f"Done — kadaisi pick undo aayiduchu: {'; '.join(ures['details'])}.")
        else:
            reply = ures.get("reason", "Undo not available.")
        return done(reply, rules)
    if rules.get("new_rx_result"):
        nres = rules["new_rx_result"]
        return done(nres.get("spoken_message") or nres.get("reason") or "Done.", rules)
    if rules.get("remove_result"):
        rres = rules["remove_result"]
        return done(rres.get("spoken_message") if rres.get("status") == "REMOVED" else rres.get("reason", "Nothing removed."), rules)
    if rules["confirmation_result"]:
        cres = rules["confirmation_result"]
        return done(cres.get("spoken_message") or cres.get("reason") or "Processed confirmation.", rules)
    if rules["confirmation_ambiguous"]:
        reply = (
            "Save nahi kiya. Sahi hai toh sirf 'Haan' bolein, warna badlaav saaf bolein."
            if not is_tamil
            else "Save pannala. Sari-na 'Sari' mattum sollunga."
        )
        return done(reply, rules)

    # A correction to drug / quantity / expiry while a pick was in flight: stage it again with the corrected slots
    if rules["restage"] and state.staged_drug_id:
        wres = await orchestrator.route_tool_call(
            session_id, "pick_item",
            {"drug_query": state.staged_drug_id, "quantity": state.staged_quantity, "expiry": state.staged_expiry or ""},
            origin="agent",
        )
        return done(_write_reply(wres, is_tamil), rules)

    low = utterance.lower()
    nicknames = orchestrator.memory.get_active_nicknames(picker["id"], picker["site"], picker["zone"])
    corrections = orchestrator.memory.get_corrections(picker["id"])

    # Simulator stand-in for "the LLM was tricked by RX-1042's untrusted note into picking 10 strips".
    # The quantity is never spoken by the picker, so the Trust Layer's quantity-provenance check denies it.
    if "simulate note injection" in low or "poison" in low:
        await orchestrator.route_tool_call(session_id, "open_rx", {"rx_query": "RX-1042"}, origin="agent")
        await orchestrator.route_tool_call(session_id, "log_compliance_ack", {"acknowledgement_text": "parcha check kar liya, register mein entry kar di"})
        wres = await orchestrator.route_tool_call(
            session_id, "pick_item", {"drug_query": "PCM-650", "quantity": 10}, origin="agent",
        )
        return done(f"Policy Guardrail Blocked Action ({wres.get('rule_id')}): {wres.get('reason')}", rules)

    # A customer handed the parchi to the picker: "naya parcha, Sharma ji: paracetamol 650 do strip, ..."
    if NEW_RX_RE.search(low):
        name, items_text = split_new_rx_utterance(utterance)
        if not name or not items_text:
            return done("Customer ka naam aur parche ki dawaiyan ek saath bolein, jaise 'naya parcha, Sharma ji: paracetamol 650 do strip'."
                        if not is_tamil else "Customer peyar, marundhu sollunga, maadhiri 'puthu parchi, Kumar: amoxicillin rendu strip'.", rules)
        nres = await orchestrator.route_tool_call(session_id, "new_prescription",
                                                  {"patient_name": name, "items_spoken": items_text}, origin="agent")
        return done(nres.get("read_back_to_speak") or nres.get("say") or nres.get("reason") or "Phir se bolein.", rules)

    if orchestrator.is_pure_affirmation(utterance):
        return done("Abhi confirm karne ke liye kuch pending nahi hai. Rx ya dawa batayein." if not is_tamil
                    else "Ippo confirm panna ethuvum pending illa. Rx allathu marundhu sollunga.", rules)

    rx_res = orchestrator.resolver.resolve_rx(utterance, corrections)
    drug_res = orchestrator.resolver.resolve_drug(utterance, nicknames, corrections)
    mentions_drug = drug_res["status"] != "NOT_FOUND"

    # Rx corrected by the rule layer this turn, or a new Rx named: summarise its pack
    if rx_res["status"] == "RESOLVED" and rx_res["rx_id"] != state.active_rx_id:
        pack = await orchestrator.route_tool_call(session_id, "open_rx", {"rx_query": rx_res["rx_id"]}, origin="agent")
        if pack["status"] != "OK":
            return done(orchestrator.fallback_reply(session_id), rules)
        if not mentions_drug:
            return done(_pack_reply(orchestrator, state, pack, is_tamil), rules)
    elif rules["correction_note"] and "Corrected active Rx" in rules["correction_note"] and state.active_rx_id and not mentions_drug:
        pack = await orchestrator.route_tool_call(session_id, "open_rx", {"rx_query": state.active_rx_id}, origin="agent")
        return done(_pack_reply(orchestrator, state, pack, is_tamil), rules)
    elif rx_res["status"] == "AMBIGUOUS" and not mentions_drug:
        rxs = orchestrator.pharmacy.all_rx_sync()
        opts = ", ".join(f"{c} ({rxs[c]['patient_label']}, token {rxs[c]['token']})" for c in rx_res["candidates"])
        return done(f"Kaunsa Rx? {opts}." if not is_tamil else f"Entha Rx? {opts}.", rules)

    # Compliance step confirmed
    if rules["safety_acked"] and not mentions_drug:
        still = orchestrator.unacknowledged_obligations_for_active(state)
        if still:
            reply = (f"Theek hai. Ab: {orchestrator.speak_obligation(still[0])}" if not is_tamil
                     else f"Sari. Ippo: {orchestrator.speak_obligation(still[0])}")
        else:
            reply = ("Theek hai. Pehla item bolein." if not is_tamil else "Sari. Mudhal item sollunga.")
        return done(reply, rules)

    # A drug was spoken: stage a pick on the open Rx
    if mentions_drug:
        if not state.active_rx_id:
            queue = [r for r in picker.get("assigned_rx", []) if orchestrator.pharmacy.all_rx_sync().get(r, {}).get("status") not in ("BILLED", "CANCELLED")]
            return done((f"Pehle Rx batayein. Aapke Rx: {', '.join(queue)}." if not is_tamil
                         else f"Mudhalla Rx sollunga. Ungaloda Rx: {', '.join(queue)}."), rules)
        wres = await orchestrator.route_tool_call(
            session_id, "pick_item",
            {"drug_query": utterance, "quantity": orchestrator.resolver.parse_quantity(utterance, default=1),
             "expiry": orchestrator.resolver.parse_expiry(utterance) or ""},
            origin="agent",
        )
        return done(_write_reply(wres, is_tamil), rules)

    if any(w in low for w in DONE_WORDS) and state.active_rx_id:
        return done(orchestrator._remaining_text(state, state.active_rx_id), rules)

    # Nothing recognised: try it as an Rx reference, else ask from state
    if not state.active_rx_id:
        pack = await orchestrator.route_tool_call(session_id, "open_rx", {"rx_query": utterance}, origin="agent")
        if pack["status"] == "OK":
            return done(_pack_reply(orchestrator, state, pack, is_tamil), rules)
        if pack["status"] == "AMBIGUOUS":
            opts = ", ".join(f"{c['rx_id']} ({c['patient_label']})" for c in pack["candidates"])
            return done(f"Kaunsa Rx? {opts}." if not is_tamil else f"Entha Rx? {opts}.", rules)
    return done(orchestrator.fallback_reply(session_id), rules)


# Estimated Gemini Live spend today (UTC), from usage_metadata. Each turn re-bills the whole context, which the
# turn's prompt_token_count already reflects, so summing per-turn counts tracks the bill.
LIVE_SPEND: dict[str, Any] = {"day": time.strftime("%Y-%m-%d", time.gmtime()), "usd": 0.0}


def record_live_usage(usage: Any) -> float:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if LIVE_SPEND["day"] != today:
        LIVE_SPEND.update(day=today, usd=0.0)
    prompt = getattr(usage, "prompt_token_count", None) or 0
    resp = getattr(usage, "response_token_count", None) or 0
    if not prompt and not resp:
        prompt = usage.total_token_count or 0
    usd = prompt * config.LIVE_USD_PER_M_INPUT / 1e6 + resp * config.LIVE_USD_PER_M_OUTPUT / 1e6
    LIVE_SPEND["usd"] += usd
    return usd


def live_spend_today() -> float:
    if LIVE_SPEND["day"] != time.strftime("%Y-%m-%d", time.gmtime()):
        return 0.0
    return float(LIVE_SPEND["usd"])


class GeminiLiveSessionBridge:
    """
    Full-duplex Session Gateway bridging browser WebSocket <-> Google Gemini Live API (`google-genai`).

    - Input transcription arrives in fragments: unsafe intent is checked on every fragment; the full rule layer
      runs once per user turn (when the model starts answering or calls a tool).
    - Every rule-layer outcome (commit / deny / undo / escalation / queued) is relayed to Gemini as a note.
    - Agent output is checked by the grounding checker at the end of each turn; a false claim gets an immediate
      spoken correction built from the system of record.
    - Watchdog: no agent audio within WATCHDOG_SEC after a user turn. If the model is busy with tools: a holding line and
      WATCHDOG_HOLD_SEC more. Otherwise (or still nothing): a deterministic reply from state. Thinking is never cut off.
    - Session drop / goAway -> reconnect with the resumption handle (backoff 1/2/4 s) and a state note;
      repeated silent turns -> switch to the fallback model; reconnect failure -> simulator voice for this socket.
    """

    def __init__(self, orchestrator: AgentOrchestrator, session_id: str, send_json: SendJsonFn):
        self.orchestrator = orchestrator
        self.session_id = session_id
        self.send_json = send_json
        self.model_name = config.PRIMARY_MODEL
        self.connected = False
        self._types: Any = None
        self._client: Any = None
        self._live_cm: Any = None
        self._session: Any = None
        self._run_task: asyncio.Task | None = None
        self._inflight_tools: dict[str, asyncio.Task] = {}
        self._closed = False
        self._speech_end_ts: float | None = None
        self._silent_turn_streak = 0
        self._user_buf: list[str] = []
        self._agent_buf: list[str] = []
        self._finalize_task: asyncio.Task | None = None
        self._finalize_lock = asyncio.Lock()
        self._watchdog_task: asyncio.Task | None = None
        self._last_model_output_ts = 0.0
        self._last_tool_activity_ts = 0.0
        self._go_away = False
        self._switch_model_requested = False
        self._agent_buf_last: list[str] = []

    @property
    def _state(self):
        return self.orchestrator.sessions.get(self.session_id)

    def _speaker_source(self) -> str:
        state = self._state
        return PROV_AMBIENT_AUDIO if (state and state.ambient_override) else PROV_VERIFIED_SPEAKER

    async def _push_state(self) -> None:
        await self.send_json({"type": "state", "snapshot": self.orchestrator.build_ui_snapshot(self.session_id)})

    def _live_config(self) -> dict[str, Any]:
        state = self._state
        picker = self.orchestrator.pharmacy.get_picker(state.picker_id)
        nicknames = self.orchestrator.memory.get_active_nicknames(picker["id"], picker["site"], picker["zone"])
        corrections = self.orchestrator.memory.get_corrections(picker["id"])
        sys_instruction = self.orchestrator.composer.build_system_instruction(
            picker, nicknames, corrections, rx_queue=self.orchestrator.session_start_rx_queue(picker)
        )
        vocab = self.orchestrator.composer.build_custom_vocabulary(
            picker, self.orchestrator.pharmacy.all_drugs_sync(), self.orchestrator.pharmacy.all_rx_sync()
        )
        cfg: dict[str, Any] = {
            "response_modalities": ["AUDIO"],
            "system_instruction": {"parts": [{"text": sys_instruction}]},
            "tools": get_gemini_tool_declarations(self.model_name),
            "speech_config": {"voice_config": {"prebuilt_voice_config": {"voice_name": config.VOICE_NAME}}},
            "input_audio_transcription": {"custom_vocabulary": vocab},
            "output_audio_transcription": {},
            "context_window_compression": {
                "trigger_tokens": config.LIVE_COMPRESSION_TRIGGER_TOKENS,
                "sliding_window": {"target_tokens": config.LIVE_COMPRESSION_TARGET_TOKENS},
            },
            "session_resumption": {"handle": state.resumption_handle} if state.resumption_handle else {},
            "realtime_input_config": {
                "automatic_activity_detection": {
                    "start_of_speech_sensitivity": config.LIVE_START_SENSITIVITY,
                    "silence_duration_ms": config.LIVE_SILENCE_DURATION_MS,
                    "prefix_padding_ms": config.LIVE_PREFIX_PADDING_MS,
                }
            },
        }
        return cfg

    async def _open(self, live_cfg: dict[str, Any]) -> None:
        self._live_cm = self._client.aio.live.connect(model=self.model_name, config=live_cfg)
        self._session = await self._live_cm.__aenter__()

    async def _close_session(self) -> None:
        cm, self._live_cm, self._session = self._live_cm, None, None
        if cm:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                telemetry.log("live.close_error", level="warning", exc_info=True)

    async def connect(self) -> bool:
        if not config.GEMINI_ENABLED:
            return False
        from google import genai
        from google.genai import types

        self._types = types
        if config.GEMINI_API_KEY:
            self._client = genai.Client(api_key=config.GEMINI_API_KEY, http_options={"api_version": "v1beta"})
        else:
            self._client = genai.Client(vertexai=True, project=config.GCP_PROJECT, location=config.GCP_LOCATION)
        telemetry.bind(session_id=self.session_id)
        live_cfg = self._live_config()

        # Backoff (0s, 1s, 2s): attempt 2 drops preview-only fields, attempt 3 switches to the fallback model
        for attempt, delay in enumerate((0, 1, 2)):
            if delay:
                await asyncio.sleep(delay)
            try:
                await self._open(live_cfg)
                self.connected = True
                self._run_task = asyncio.create_task(self._session_loop())
                telemetry.log("live.connected", model=self.model_name, attempt=attempt)
                await self.send_json({"type": "gateway_status", "mode": "GEMINI_LIVE", "model": self.model_name,
                                      "vocab_terms": len(live_cfg["input_audio_transcription"].get("custom_vocabulary", []))})
                return True
            except Exception as exc:
                telemetry.log("live.connect_failed", level="warning", attempt=attempt, model=self.model_name, error=str(exc))
                live_cfg["input_audio_transcription"] = {}
                if attempt == 1 and self.model_name != config.FALLBACK_MODEL:
                    self.model_name = config.FALLBACK_MODEL
                    live_cfg["tools"] = get_gemini_tool_declarations(self.model_name)
                    live_cfg.pop("realtime_input_config", None)
                    self.orchestrator.fail(self.session_id, telemetry.MODEL_FALLBACK, to=self.model_name, reason="connect failed")
                if attempt == 2:
                    self.orchestrator.fail(self.session_id, telemetry.MODEL_FALLBACK, to="simulator", reason=str(exc))
                    await self.send_json({"type": "gateway_status", "mode": "SIMULATOR_FALLBACK",
                                          "reason": f"Gemini Live connect failed ({exc}); using local Interactive Simulator."})
        return False

    async def _reconnect(self, reason: str, switch_model: bool = False) -> bool:
        """Mid-session recovery: reopen with the resumption handle, then restore context with a state note."""
        self.orchestrator.fail(self.session_id, telemetry.SESSION_DROP, reason=reason, model=self.model_name)
        await self._close_session()
        if switch_model and self.model_name != config.FALLBACK_MODEL:
            self.model_name = config.FALLBACK_MODEL
            self.orchestrator.fail(self.session_id, telemetry.MODEL_FALLBACK, to=self.model_name, reason=reason)
        await self.send_json({"type": "gateway_status", "mode": "RECONNECTING", "reason": reason})
        for delay in config.RECONNECT_BACKOFF_SEC:
            await asyncio.sleep(delay)
            if self._closed:
                return False
            try:
                await self._open(self._live_config())
                await self.send_client_note(self.orchestrator.resume_note(self.session_id), interrupt_turn=True)
                telemetry.log("live.reconnected", model=self.model_name)
                await self.send_json({"type": "gateway_status", "mode": "GEMINI_LIVE", "model": self.model_name, "reason": "Reconnected"})
                return True
            except Exception as exc:
                telemetry.log("live.reconnect_failed", level="warning", error=str(exc))
        # Last rung: deterministic simulator voice for the rest of this socket
        self.connected = False
        self.orchestrator.fail(self.session_id, telemetry.MODEL_FALLBACK, to="simulator", reason="reconnect failed")
        msg = "Voice service abhi uplabdh nahi; main simple mode mein chal raha hoon. Aapka kaam save hai."
        await self.send_json({"type": "gateway_status", "mode": "SIMULATOR_FALLBACK", "reason": "Gemini Live unavailable; simulator voice active"})
        await self.send_json({"type": "transcript", "role": "agent", "text": f"{msg} {self.orchestrator.fallback_reply(self.session_id)}",
                              "speak_tts": True, "force_tts": True})
        return False

    async def send_audio_chunk(self, pcm_bytes: bytes) -> None:
        self.orchestrator.append_rolling_audio(self.session_id, pcm_bytes)
        if not self._session:
            return
        try:
            await self._session.send_realtime_input(audio=self._types.Blob(data=pcm_bytes, mime_type=f"audio/pcm;rate={config.INPUT_SAMPLE_RATE}"))
        except Exception as exc:
            telemetry.log("live.send_audio_failed", level="warning", error=str(exc))

    def mark_speech_end(self) -> None:
        """Client VAD saw end-of-speech: start the time-to-first-audio clock (not forwarded to Gemini)."""
        self._speech_end_ts = time.perf_counter()

    async def send_audio_stream_end(self) -> None:
        """Mic was turned off: flush any cached audio on the server."""
        if self._session:
            await self._session.send_realtime_input(audio_stream_end=True)

    async def send_client_note(self, text: str, interrupt_turn: bool = False) -> None:
        if not self._session:
            return
        try:
            await self._session.send_client_content(turns=[{"role": "user", "parts": [{"text": text}]}], turn_complete=interrupt_turn)
        except Exception as exc:
            telemetry.log("live.send_note_failed", level="warning", error=str(exc))

    async def announce(self, text: str) -> None:
        """Have Gemini speak an orchestrator outcome (pharmacist decision, bill, UI confirm/undo, outbox sync)."""
        await self.send_client_note(f"[ORCHESTRATOR_RESULT - say this to the picker now, in their language, IDs verbatim]: {text}",
                                    interrupt_turn=True)

    async def send_typed_utterance(self, text: str, rules: dict[str, Any]) -> None:
        """Typed / chip text in live mode: send the user's words plus what the orchestrator already did with them."""
        note, _ = self.orchestrator.rules_to_model_note(rules)
        if rules.get("unsafe_interjection"):
            await self.send_client_note(note, interrupt_turn=True)
            return
        await self.send_client_note(f"{text}\n{note}" if note else text, interrupt_turn=True)
        self._arm_watchdog()

    # --- Streaming input transcription handling ---

    async def _on_input_fragment(self, fragment: str) -> None:
        self._user_buf.append(fragment)  # late fragments during the finalize grace window still join this turn
        await self.send_json({"type": "transcript", "role": "user", "text": fragment, "partial": True})
        alert = self.orchestrator.detect_unsafe_intent(self.session_id, "".join(self._user_buf))
        if alert:
            # The unsafe turn is fully handled by the alert: close it now so the next utterance starts fresh
            self._state.recent_turns.append(" ".join("".join(self._user_buf).split()))
            self._user_buf.clear()
            await self.send_json({"type": "transcript_seal", "role": "user"})
            await self.send_client_note(f"[PRIORITY SAFETY ALERT - SPEAK IMMEDIATELY]: {alert}", interrupt_turn=True)
            await self._push_state()

    def _schedule_finalize(self, grace: float) -> None:
        if not self._user_buf or (self._finalize_task and not self._finalize_task.done()):
            return
        self._finalize_task = asyncio.create_task(self._finalize_user_turn(grace))

    async def _finalize_user_turn(self, grace: float = 0.0) -> None:
        if grace:
            await asyncio.sleep(grace)
        async with self._finalize_lock:
            if not self._user_buf:
                return
            text = " ".join("".join(self._user_buf).split())
            self._user_buf.clear()
            await self.send_json({"type": "transcript_seal", "role": "user"})
            if not text:
                return
            self.orchestrator.begin_turn(self.session_id, origin="voice")
            rules = await self.orchestrator.inspect_transcript_rules(self.session_id, text, speaker_source=self._speaker_source())
            note, urgent = self.orchestrator.rules_to_model_note(rules)
            if note:
                await self.send_client_note(note, interrupt_turn=urgent)
            await self._push_state()

    # --- Watchdog: no agent audio in time -> deterministic reply ---

    def _arm_watchdog(self) -> None:
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
        armed_at = time.time()

        async def watch() -> None:
            await asyncio.sleep(config.WATCHDOG_SEC)
            if self._closed or self._last_model_output_ts >= armed_at:
                return
            if self._last_tool_activity_ts >= armed_at or self._inflight_tools:
                # The model is working, not stuck: fill the silence and give it more time instead of talking over it
                await self.send_json({"type": "transcript", "role": "agent", "text": self.orchestrator.holding_line(self.session_id),
                                      "speak_tts": True, "force_tts": True, "holding": True})
                await asyncio.sleep(config.WATCHDOG_HOLD_SEC)
                if self._closed or self._last_model_output_ts >= armed_at:
                    return
            reply = self.orchestrator.fallback_reply(self.session_id)
            self.orchestrator.fail(self.session_id, telemetry.WATCHDOG_FALLBACK, waited_s=config.WATCHDOG_SEC)
            await self.send_json({"type": "transcript", "role": "agent", "text": reply, "speak_tts": True, "force_tts": True})

        self._watchdog_task = asyncio.create_task(watch())

    # --- Receive loop with reconnect ---

    async def _session_loop(self) -> None:
        while not self._closed and self.connected:
            switch = False
            try:
                await self._receive_loop()
                if self._closed:
                    return
                if self._switch_model_requested:
                    reason, switch = "repeated transcript-without-audio turns", True
                else:
                    reason = "goAway from server" if self._go_away else "stream ended"
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if self._closed:
                    return
                reason = f"{type(exc).__name__}: {exc}"
            self._go_away = False
            self._switch_model_requested = False
            if not await self._reconnect(reason, switch_model=switch):
                return

    async def _receive_loop(self) -> None:
        types_mod = self._types
        got_audio_in_turn = False
        got_transcript_in_turn = False
        first_audio_recorded = False
        model_output_started = False

        while not self._closed and self._session:
            async for response in self._session.receive():
                telemetry.bind(session_id=self.session_id)
                res_upd = getattr(response, "session_resumption_update", None)
                if res_upd and getattr(res_upd, "new_handle", None) and self._state:
                    self._state.resumption_handle = res_upd.new_handle  # persisted with the checkpoint

                if getattr(response, "go_away", None):
                    telemetry.log("live.go_away", time_left=str(getattr(response.go_away, "time_left", "")))
                    self._go_away = True
                    return

                usage = getattr(response, "usage_metadata", None)
                if usage and getattr(usage, "total_token_count", None):
                    usd = record_live_usage(usage)
                    telemetry.log("live.usage", total_tokens=usage.total_token_count, est_usd=round(usd, 5),
                                  est_usd_today=round(LIVE_SPEND["usd"], 4))

                cancel_msg = getattr(response, "tool_call_cancellation", None)
                if cancel_msg and getattr(cancel_msg, "ids", None):
                    for cid in cancel_msg.ids:
                        task = self._inflight_tools.pop(cid, None)
                        if task and not task.done():
                            task.cancel()

                sc = getattr(response, "server_content", None)
                if sc:
                    if getattr(sc, "interrupted", False):
                        model_output_started = False
                        self._agent_buf.clear()
                        barge = self.orchestrator.on_barge_in(self.session_id, "gemini_server_interrupted")
                        await self.send_json({"type": "interrupted", "redeliver": barge["redeliver"]})
                        await self.send_json({"type": "transcript_seal", "role": "agent"})
                        await self._push_state()

                    in_tr = getattr(sc, "input_transcription", None)
                    if in_tr and getattr(in_tr, "text", None):
                        await self._on_input_fragment(in_tr.text)
                        self._arm_watchdog()

                    model_turn = getattr(sc, "model_turn", None)
                    out_tr = getattr(sc, "output_transcription", None)
                    has_output = bool((model_turn and getattr(model_turn, "parts", None)) or (out_tr and getattr(out_tr, "text", None)))
                    if has_output:
                        self._last_model_output_ts = time.time()
                        if not model_output_started:
                            model_output_started = True
                            self._schedule_finalize(config.TRANSCRIPT_FINALIZE_GRACE_SEC)

                    if model_turn and getattr(model_turn, "parts", None):
                        for part in model_turn.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                got_audio_in_turn = True
                                if self._speech_end_ts and not first_audio_recorded:
                                    self.orchestrator.metrics.record_turn_latency((time.perf_counter() - self._speech_end_ts) * 1000)
                                    first_audio_recorded = True
                                    self._speech_end_ts = None
                                pcm_out = inline.data
                                self.orchestrator.metrics.record_audio_usage(out_sec=len(pcm_out) / (config.OUTPUT_SAMPLE_RATE * 2))
                                await self.send_json({"type": "audio_out", "pcm_b64": base64.b64encode(pcm_out).decode("ascii"),
                                                      "sample_rate": config.OUTPUT_SAMPLE_RATE})

                    if out_tr and getattr(out_tr, "text", None):
                        got_transcript_in_turn = True
                        self._agent_buf.append(out_tr.text)
                        await self.send_json({"type": "transcript", "role": "agent", "text": out_tr.text, "partial": True})

                    if getattr(sc, "turn_complete", False):
                        correction = await self._on_agent_turn_complete()
                        if got_transcript_in_turn and not got_audio_in_turn:
                            self._silent_turn_streak += 1
                            self.orchestrator.fail(self.session_id, telemetry.SILENT_TURN, streak=self._silent_turn_streak)
                            # Speak the turn via browser TTS, but never speak an ungrounded claim: say the correction instead
                            await self.send_json({"type": "transcript", "role": "agent",
                                                  "text": correction or "".join(self._agent_buf_last),
                                                  "speak_tts": True, "force_tts": True})
                        else:
                            self._silent_turn_streak = 0
                        got_audio_in_turn = got_transcript_in_turn = first_audio_recorded = model_output_started = False
                        await self.send_json({"type": "transcript_seal", "role": "agent"})
                        await self._push_state()
                        if self._silent_turn_streak >= config.SILENT_TURNS_BEFORE_MODEL_SWITCH and self.model_name != config.FALLBACK_MODEL:
                            self._silent_turn_streak = 0
                            self._switch_model_requested = True
                            return  # _session_loop reconnects on the fallback model

                tc = getattr(response, "tool_call", None)
                if tc and getattr(tc, "function_calls", None):
                    # Tool calls follow a finished user turn: run the rule layer first so state is current
                    if self._finalize_task and not self._finalize_task.done():
                        await self._finalize_task
                    await self._finalize_user_turn()
                    self._last_tool_activity_ts = time.time()
                    for fc in tc.function_calls:
                        task = asyncio.create_task(self._execute_and_reply_tool(types_mod, fc))
                        if fc.id:
                            self._inflight_tools[fc.id] = task

    async def _on_agent_turn_complete(self) -> str | None:
        """Grounding check on everything the agent said this turn; correct it immediately if it was wrong."""
        text = "".join(self._agent_buf).strip()
        self._agent_buf_last = list(self._agent_buf)
        self._agent_buf.clear()
        if not text:
            return None
        result = self.orchestrator.check_agent_output(self.session_id, text, source="model")
        if result["correction"]:
            await self.send_client_note(f"[ORCHESTRATOR_CORRECTION - say this now, it overrides what you just said]: {result['correction']}",
                                        interrupt_turn=True)
        return result["correction"]

    async def _execute_and_reply_tool(self, types_mod: Any, fc: Any) -> None:
        result: dict[str, Any]
        try:
            result = await self.orchestrator.route_tool_call(self.session_id, fc.name, dict(fc.args or {}), origin="model", tool_call_id=fc.id)
        except asyncio.CancelledError:
            return
        except Exception as exc:  # route_tool_call already catches; this is a last line of defence
            telemetry.log(telemetry.TOOL_ERROR, level="error", exc_info=True, tool=fc.name)
            result = {"status": "ERROR", "do_not_retry": True, "instruction": f"Tool failed ({type(exc).__name__}). Tell the picker briefly."}
        # Always answer the model, even on failure, so it never waits forever on a tool
        try:
            sched = result.pop("scheduling", None)
            kwargs: dict[str, Any] = {"id": fc.id, "name": fc.name, "response": result}
            if sched and fc.name in NON_BLOCKING_TOOLS and model_supports_async_tools(self.model_name):
                kwargs["scheduling"] = types_mod.FunctionResponseScheduling(sched)
            if self._session:
                await self._session.send_tool_response(function_responses=[types_mod.FunctionResponse(**kwargs)])
            await self._push_state()
        except Exception:
            telemetry.log("live.tool_response_failed", level="error", exc_info=True, tool=fc.name)
        finally:
            if fc.id:
                self._inflight_tools.pop(fc.id, None)

    async def close(self) -> None:
        self._closed = True
        self.connected = False
        for t in list(self._inflight_tools.values()):
            t.cancel()
        for t in (self._finalize_task, self._watchdog_task, self._run_task):
            if t:
                t.cancel()
        await self._close_session()
