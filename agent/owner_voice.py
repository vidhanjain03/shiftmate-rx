"""
The owner's voice assistant on the Counter screen: a separate Gemini Live session (native audio in and out) with
ONLY the owner's read-only tools (agent/owner_tools.py). Opened from the Counter screen, behind the counter token;
the picker's phone never gets these tools or this session.

Same Live API calls as the picker's bridge (voice_gateway.py), kept small: no picking rules here because nothing can
be changed. The owner can also type a question; without Gemini (local demo or budget used up) a simple router
answers the common questions from the same tools in text.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from typing import Any, Awaitable, Callable

from agent import config, telemetry
from agent.owner_tools import OWNER_SYSTEM_INSTRUCTION, OwnerTools, owner_tool_declarations
from agent.shop_ops import local_now

SendJsonFn = Callable[[dict[str, Any]], Awaitable[None]]

IDLE_CLOSE_SEC = 180          # nobody spoke for 3 minutes: close the session (Live is billed while open)
MAX_SESSION_SEC = 10 * 60


class OwnerVoiceSession:
    def __init__(self, orchestrator: Any, send_json: SendJsonFn):
        self.o = orchestrator
        self.tools = OwnerTools(orchestrator)
        self.send_json = send_json
        self.model_name = config.PRIMARY_MODEL
        self._client: Any = None
        self._types: Any = None
        self._cm: Any = None
        self._session: Any = None
        self._task: asyncio.Task | None = None
        self._guard: asyncio.Task | None = None
        self.connected = False
        self._closed = False
        self._last_activity = time.time()
        self._started = time.time()

    # --- connection (same calls as voice_gateway.GeminiLiveSessionBridge) ---
    def _config(self) -> dict[str, Any]:
        return {
            "response_modalities": ["AUDIO"],
            "system_instruction": {"parts": [{"text": OWNER_SYSTEM_INSTRUCTION.format(today=local_now().strftime("%d %B %Y, %A"))}]},
            "tools": owner_tool_declarations(),
            "speech_config": {"voice_config": {"prebuilt_voice_config": {"voice_name": config.VOICE_NAME}}},
            "input_audio_transcription": {},
            "output_audio_transcription": {},
            "realtime_input_config": {
                "automatic_activity_detection": {
                    "start_of_speech_sensitivity": config.LIVE_START_SENSITIVITY,
                    "silence_duration_ms": config.LIVE_SILENCE_DURATION_MS,
                    "prefix_padding_ms": config.LIVE_PREFIX_PADDING_MS,
                }
            },
        }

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
        cfg = self._config()
        for attempt in range(2):
            try:
                self._cm = self._client.aio.live.connect(model=self.model_name, config=cfg)
                self._session = await self._cm.__aenter__()
                self.connected = True
                self._task = asyncio.create_task(self._receive_loop())
                self._guard = asyncio.create_task(self._idle_guard())
                telemetry.log("owner_voice.connected", model=self.model_name)
                return True
            except Exception as exc:
                telemetry.log("owner_voice.connect_failed", level="warning", attempt=attempt, error=str(exc)[:300])
                cfg.pop("realtime_input_config", None)
                if self.model_name != config.FALLBACK_MODEL:
                    self.model_name = config.FALLBACK_MODEL
        return False

    async def _idle_guard(self) -> None:
        while not self._closed:
            await asyncio.sleep(10)
            now = time.time()
            if now - self._last_activity > IDLE_CLOSE_SEC or now - self._started > MAX_SESSION_SEC:
                await self.send_json({"type": "owner_status", "state": "closed",
                                      "reason": "Closed after a quiet spell to save cost. Tap the mic to ask again."})
                await self.close()
                return

    # --- input ---
    async def send_audio(self, pcm: bytes) -> None:
        if not self._session:
            return
        try:
            await self._session.send_realtime_input(audio=self._types.Blob(data=pcm, mime_type=f"audio/pcm;rate={config.INPUT_SAMPLE_RATE}"))
        except Exception as exc:
            telemetry.log("owner_voice.send_audio_failed", level="warning", error=str(exc)[:200])

    async def send_text(self, text: str) -> None:
        self._last_activity = time.time()
        if not self._session:
            return
        await self._session.send_client_content(turns=[{"role": "user", "parts": [{"text": text}]}], turn_complete=True)

    # --- output ---
    async def _receive_loop(self) -> None:
        from agent.voice_gateway import record_live_usage
        types_mod = self._types
        try:
            while not self._closed and self._session:
                async for response in self._session.receive():
                    usage = getattr(response, "usage_metadata", None)
                    if usage and getattr(usage, "total_token_count", None):
                        record_live_usage(usage)
                    sc = getattr(response, "server_content", None)
                    if sc:
                        if getattr(sc, "interrupted", False):
                            await self.send_json({"type": "owner_interrupted"})
                        in_tr = getattr(sc, "input_transcription", None)
                        if in_tr and getattr(in_tr, "text", None):
                            self._last_activity = time.time()
                            await self.send_json({"type": "owner_transcript", "role": "owner", "text": in_tr.text})
                        mt = getattr(sc, "model_turn", None)
                        if mt and getattr(mt, "parts", None):
                            for part in mt.parts:
                                inline = getattr(part, "inline_data", None)
                                if inline and getattr(inline, "data", None):
                                    await self.send_json({"type": "owner_audio", "pcm_b64": base64.b64encode(inline.data).decode("ascii"),
                                                          "sample_rate": config.OUTPUT_SAMPLE_RATE})
                        out_tr = getattr(sc, "output_transcription", None)
                        if out_tr and getattr(out_tr, "text", None):
                            await self.send_json({"type": "owner_transcript", "role": "assistant", "text": out_tr.text})
                        if getattr(sc, "turn_complete", False):
                            await self.send_json({"type": "owner_turn_done"})
                    tc = getattr(response, "tool_call", None)
                    if tc and getattr(tc, "function_calls", None):
                        responses = []
                        for fc in tc.function_calls:
                            await self.send_json({"type": "owner_tool", "name": fc.name})
                            result = await asyncio.to_thread(self.tools.run, fc.name, dict(fc.args or {}))
                            responses.append(types_mod.FunctionResponse(id=fc.id, name=fc.name, response=_compact(result)))
                        await self._session.send_tool_response(function_responses=responses)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            telemetry.log("owner_voice.receive_failed", level="warning", error=str(exc)[:300])
            if not self._closed:
                await self.send_json({"type": "owner_status", "state": "closed", "reason": "Voice connection dropped. Tap the mic to ask again."})
                await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.connected = False
        for t in (self._task, self._guard):
            if t and t is not asyncio.current_task():
                t.cancel()
        cm, self._cm, self._session = self._cm, None, None
        if cm:
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass


def _compact(result: dict[str, Any], limit: int = 6000) -> dict[str, Any]:
    """Tool results go back to Gemini; keep them small (fewer tokens, faster answers)."""
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return result
    return {"result_json_truncated": text[:limit]}


# --- Typed questions without Gemini (local demo, or the day's voice budget is used up) ---

def _rs(x: float) -> str:
    return f"₹{x:,.0f}"


def answer_without_gemini(tools: OwnerTools, question: str) -> str:
    q = question.lower()
    day = "yesterday" if re.search(r"\b(kal|yesterday)\b", q) else "today"
    days = 7 if re.search(r"\b(week|hafte|hafta|7 din)\b", q) else 1
    if re.search(r"expir|kharab|khatam hone", q):
        r = tools.expiring_soon(60)
        if not r["count"]:
            return "Agle 60 din mein koi batch expire nahi ho raha."
        parts = [f"{b['name']} ({b['expiry_label']}, {b['on_hand']} pack{' - expired' if b['expired'] else ''})" for b in r["batches"][:4]]
        return "Expiry: " + "; ".join(parts) + "."
    if re.search(r"profit|munafa|munaafa|margin", q):
        r = tools.sales_summary(day, days)
        return (f"Kharid ki keemat (purchase price) record nahi hoti, isliye munafa nahi bata sakta. "
                f"{'Is hafte' if days > 1 else ('Aaj' if day == 'today' else 'Kal')} ki net bikri {_rs(r['net_inr'])} hai.")
    if re.search(r"how many medicines|how many items|kitni dawa|kitne dawa|kitni medicine|kitne item|total stock|stock (ki )?value|"
                 r"stock kitne ka|out of stock|khatam ho (gaya|gayi|gaye|raha|rahi)|low stock|kam stock|fridge|cold", q):
        if re.search(r"fridge|cold", q):
            r = tools.store_overview("cold")
            return "Fridge wali dawaiyan: " + "; ".join(f"{m['medicine']} {m['packs']} pack" for m in r["medicines"]) + "."
        r = tools.store_overview("")
        low = ", ".join(f"{m['medicine'].split(' ')[0]} ({m['packs']})" for m in r["low_stock"][:4])
        out = ", ".join(n.split(" ")[0] for n in r["out_of_stock"][:4])
        return (f"Store mein {r['medicines_in_catalogue']} dawaiyan hain, {r['medicines_in_stock']} stock mein, kul {r['total_packs']} pack, "
                f"MRP par value {_rs(r['stock_value_at_mrp_inr'])}. "
                + (f"Kam stock: {low}. " if low else "") + (f"Khatam: {out}." if out else "")).strip()
    if re.search(r"stock|kitna bacha|kitne bache|kitni bachi|available", q):
        words = [w for w in re.findall(r"[a-z]{4,}", q) if w not in ("stock", "kitna", "kitne", "kitni", "bacha", "bache", "bachi", "available", "hai")]
        r = tools.stock_lookup(" ".join(words[:2]))
        if r.get("error"):
            return "Kaunsi dawa? Naam bolein."
        s = r["results"][0]
        return f"{s['name']}: {s['packs']} pack, rack {', '.join(s['racks'])}, sabse pehle expiry {s['nearest_expiry_label']}." + (" Stock kam hai." if s.get("low") else "")
    if re.search(r"pending|waiting|baaki|approval|kya chal", q):
        r = tools.open_work()
        return (f"{len(r['approvals_waiting'])} approval waiting, {len(r['being_picked'])} parche pick ho rahe hain, "
                f"{len(r['ready_to_bill'])} bill ke liye ready, {len(r['not_started'])} shuru nahi hue.")
    names = {s["name"].split()[0].lower(): s["name"] for s in tools.p.list_pickers()}
    who = next((full for first, full in names.items() if first in q), "")
    if who or re.search(r"kisne|kis ne|who|staff|picker|kaun", q):
        r = tools.staff_activity(who, day)
        if r.get("error"):
            return r["error"]
        bits = [f"{s['name']}: {len(s['prescriptions_picked'])} parche, {s['packs_picked']} pack, {_rs(s['value_picked_inr'])}"
                for s in r["staff"]]
        return ("Aaj " if day == "today" else "Kal ") + "; ".join(bits) + "."
    if re.search(r"sale|sales|bikri|bika|becha|kamai|kamaai|galla|collection|takings|revenue|kitne ka", q):
        r = tools.sales_summary(day, days)
        top = ", ".join(t["medicine"].split(" ")[0] for t in r["top_medicines"][:3])
        when = "Is hafte" if days > 1 else ("Aaj" if day == "today" else "Kal")
        return (f"{when} {r['bills']} bill, net {_rs(r['net_inr'])} (refund {_rs(r['refunds_inr'])}). "
                + (f"Sabse zyada: {top}." if top else ""))
    return "Main sale, staff ka kaam, bills, poore store ka stock, kisi dawa ka stock, expiry aur pending kaam bata sakta hoon. Kya jaanna hai?"
