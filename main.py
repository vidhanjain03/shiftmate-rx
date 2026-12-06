"""
FastAPI + WebSocket Entry Point for Shiftmate Rx (voice-driven pharmacy picking, stock and billing).
Run with:
    py main.py
Then open http://localhost:8000 in Chrome or Edge.

Access model
  - Picker devices get a signed session token from POST /api/session (picker_id + PIN outside demo mode).
    The WebSocket and the picker APIs only accept that token; the identity comes from the token, never
    from a query parameter the client can edit.
  - The counter (pharmacist) channel (/api/counter/*, /ws-counter, learning) needs the counter token
    (X-Counter-Token header, or ?token= for the WebSocket and audio evidence). Approvals and billing happen only here.
  - Demo-only hooks (reset, eval run, PA / second-listener / outage toggles) are disabled when SHIFTMATE_DEMO_MODE=0.
"""
import asyncio
import base64
from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

from agent import capabilities, config, telemetry
from agent.orchestrator import AgentOrchestrator
from agent.trust_layer import PROV_AMBIENT_AUDIO, PROV_VERIFIED_SPEAKER
from agent.ui_shell import APP_SHELL_DOC
from agent.owner_voice import OwnerVoiceSession, answer_without_gemini
from agent.voice_gateway import GeminiLiveSessionBridge, live_spend_today, run_simulated_turn
from eval_runner import run_all_evals

telemetry.setup_logging()

orchestrator = AgentOrchestrator(simulate_store_latency=config.SIMULATE_STORE_LATENCY)
# Coalesce store writes on the server (a burst of picks/taps = one write, off the event loop)
orchestrator.pharmacy.save_debounce_sec = 0.5
active_ws_connections: dict[str, WebSocket] = {}
active_bridges: dict[str, GeminiLiveSessionBridge] = {}
counter_connections: set[WebSocket] = set()
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


class LiveBudget:
    """Caps Gemini Live usage on a public demo URL: concurrent sessions, minutes per session, minutes per day.
    Past a limit, sessions run in the Interactive Simulator (same orchestrator and rules, browser voice)."""

    def __init__(self) -> None:
        self.active: dict[str, float] = {}
        self.day = time.strftime("%Y-%m-%d")
        self.used_min = 0.0

    def _roll(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day, self.used_min = today, 0.0

    def can_start(self) -> tuple[bool, str]:
        self._roll()
        if len(self.active) >= config.MAX_LIVE_SESSIONS:
            return False, f"{config.MAX_LIVE_SESSIONS} live voice sessions already open"
        if self.used_min >= config.MAX_LIVE_MINUTES_PER_DAY or live_spend_today() >= config.MAX_LIVE_USD_PER_DAY:
            return False, "today's live voice budget is used up"
        return True, ""

    def over_daily(self) -> bool:
        live_now = sum((time.time() - t) / 60 for t in self.active.values())
        return (self.used_min + live_now >= config.MAX_LIVE_MINUTES_PER_DAY
                or live_spend_today() >= config.MAX_LIVE_USD_PER_DAY)

    def start(self, sid: str) -> None:
        self.active[sid] = time.time()

    def stop(self, sid: str) -> None:
        started = self.active.pop(sid, None)
        if started:
            self._roll()
            self.used_min += (time.time() - started) / 60

    def snapshot(self) -> dict[str, Any]:
        self._roll()
        live_now = sum((time.time() - t) / 60 for t in self.active.values())
        return {"active_sessions": len(self.active), "minutes_today": round(self.used_min + live_now, 1),
                "max_minutes_per_day": config.MAX_LIVE_MINUTES_PER_DAY, "max_sessions": config.MAX_LIVE_SESSIONS,
                "est_usd_today": round(live_spend_today(), 3), "max_usd_per_day": config.MAX_LIVE_USD_PER_DAY}


live_budget = LiveBudget()


# --- Auth helpers ---

def _sign(session_id: str, picker_id: str) -> str:
    return hmac.new(config.SESSION_SECRET.encode(), f"{session_id}|{picker_id}".encode(), hashlib.sha256).hexdigest()[:32]


def issue_session_token(session_id: str, picker_id: str) -> str:
    return f"{picker_id}.{_sign(session_id, picker_id)}"


def verify_session_token(session_id: str, token: str | None) -> str | None:
    """Returns the picker id bound to (session_id, token), or None."""
    if not token or "." not in token or not _SID_RE.match(session_id):
        return None
    picker_id, sig = token.rsplit(".", 1)
    if orchestrator.pharmacy.has_picker(picker_id) and hmac.compare_digest(sig, _sign(session_id, picker_id)):
        return picker_id
    return None


def require_picker(session_id: str, token: str | None) -> str:
    picker_id = verify_session_token(session_id, token)
    if not picker_id:
        orchestrator.fail(None, telemetry.AUTH_DENIED, channel="picker", target_session=session_id)
        raise HTTPException(status_code=401, detail="Invalid or missing picker session token")
    return picker_id


def counter_token_ok(token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(token, config.SUPERVISOR_TOKEN)


def require_counter(token: str | None) -> None:
    if not counter_token_ok(token):
        orchestrator.fail(None, telemetry.AUTH_DENIED, channel="counter")
        raise HTTPException(status_code=401, detail="Counter (pharmacist) token required")


def require_demo() -> None:
    if not config.DEMO_MODE:
        raise HTTPException(status_code=403, detail="Disabled outside demo mode")


# --- Delivery to one session ---

async def announce_to_session(session_id: str, text: str) -> None:
    """Speaks an orchestrator outcome to ONE picker session only: Gemini voice when live, browser TTS otherwise."""
    if not text:
        return
    bridge = active_bridges.get(session_id)
    if bridge and bridge.connected:
        await bridge.announce(text)
    ws = active_ws_connections.get(session_id)
    if ws:
        try:
            if not (bridge and bridge.connected):
                await ws.send_json({"type": "transcript", "role": "agent", "text": text, "speak_tts": True})
            await ws.send_json({"type": "state", "snapshot": orchestrator.build_ui_snapshot(session_id)})
        except Exception:
            telemetry.log("announce_failed", level="warning", exc_info=True, target_session=session_id)


_last_counter_payload: str = ""


async def push_counter(force: bool = False) -> None:
    """Real-time sync: every counter screen gets the live Rx board as soon as a pick, undo, approval or bill lands.

    Only sends when the board actually changed. Before this, the picker's microphone (8 audio frames a second)
    made every counter screen receive and redraw the whole board 8 times a second while someone was speaking,
    which swallowed taps on the counter's buttons."""
    global _last_counter_payload
    if not counter_connections:
        return
    view = orchestrator.build_counter_view()
    payload = json.dumps({"type": "counter_state", "view": view}, default=str)
    if payload == _last_counter_payload and not force:
        return
    _last_counter_payload = payload
    for ws in list(counter_connections):
        try:
            await ws.send_text(payload)
        except Exception:
            counter_connections.discard(ws)


async def push_state_to_all() -> None:
    """Each connected picker gets its own scoped snapshot; counters get the board."""
    for sid, ws in list(active_ws_connections.items()):
        try:
            await ws.send_json({"type": "state", "snapshot": orchestrator.build_ui_snapshot(sid)})
        except Exception:
            telemetry.log("push_state_failed", level="warning", exc_info=True, target_session=sid)
    await push_counter()


PICKER_STREAM_TYPES = {"audio", "audio_chunk", "ping", "speech_end", "audio_stream_end", "client_barge_in", "set_bystander"}

orchestrator.notifier = announce_to_session
orchestrator.counter_notifier = push_counter


async def maintenance_loop() -> None:
    """Outbox replay (queued picks) and pharmacist-approval timeouts."""
    while True:
        await asyncio.sleep(config.MAINTENANCE_INTERVAL_SEC)
        try:
            await orchestrator.run_maintenance()
        except Exception:
            telemetry.log("maintenance_loop_error", level="error", exc_info=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if config.SUPERVISOR_TOKEN_GENERATED:
        telemetry.log("startup.supervisor_token_generated", level="warning",
                      note="Set COUNTER_TOKEN in .env for a stable token", counter_token=config.SUPERVISOR_TOKEN)
        print(f"\n  Counter (pharmacist) token for this run: {config.SUPERVISOR_TOKEN}\n")
    telemetry.log("startup", demo_mode=config.DEMO_MODE, live=config.GEMINI_ENABLED, vertex=config.USE_VERTEX, db=str(config.DB_PATH))
    if config.DEMO_MODE and config.SEED_DEMO_HISTORY:
        orchestrator.pharmacy.seed_demo_history()
    task = asyncio.create_task(maintenance_loop())
    yield
    task.cancel()
    orchestrator.pharmacy.flush()


app = FastAPI(title="Shiftmate Rx · Voice Pharmacy Picking & Billing", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(config.BASE_DIR / "static")), name="static")


class SessionReq(BaseModel):
    picker_id: str | None = None
    tech_id: str | None = None   # accepted for older clients
    session_id: str | None = None
    pin: str | None = None


class CounterDecisionReq(BaseModel):
    approval_id: str
    approved: bool
    note: str = ""
    pharmacist_name: str = "Pharmacist"


class BillReq(BaseModel):
    rx_id: str
    pharmacist_name: str = "Pharmacist"


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return APP_SHELL_DOC


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "ts": time.time()}


@app.get("/ready")
async def ready() -> dict[str, Any]:
    checks: dict[str, Any] = {}
    try:
        checks["store"] = orchestrator.store.ping()
    except Exception as exc:
        checks["store"] = f"error: {exc}"
    checks["inventory_reachable"] = not orchestrator.pharmacy.simulate_outage
    checks["gemini_configured"] = config.GEMINI_ENABLED
    checks["live_budget"] = live_budget.snapshot()
    checks["outbox_backlog"] = orchestrator.store.outbox_backlog()
    checks["failures_last_5_min"] = orchestrator.store.count_events(
        [telemetry.SESSION_DROP, telemetry.TOOL_ERROR, telemetry.TOOL_TIMEOUT, telemetry.STORE_UNAVAILABLE,
         telemetry.WATCHDOG_FALLBACK, telemetry.GROUNDING_VIOLATION, telemetry.STT_UNAVAILABLE], time.time() - 300)
    degraded = checks["store"] is not True or not checks["inventory_reachable"] or checks["outbox_backlog"] > 0
    return {"status": "degraded" if degraded else "ready", "checks": checks}


@app.get("/api/pickers")
async def list_pickers() -> dict[str, Any]:
    return {"pickers": orchestrator.pharmacy.list_pickers(), "demo_mode": config.DEMO_MODE}


@app.get("/api/demo/reviewer-token")
async def reviewer_token() -> dict[str, Any]:
    """Demo only: lets a hackathon reviewer sign in to the Counter. Off when SHIFTMATE_SHOW_REVIEWER_TOKEN=0 or demo mode is off."""
    if not config.SHOW_REVIEWER_TOKEN:
        raise HTTPException(status_code=404, detail="Not available")
    return {"token": config.SUPERVISOR_TOKEN}


@app.get("/api/capabilities")
async def get_capabilities() -> dict[str, Any]:
    return capabilities.manifest_json()


@app.post("/api/session")
async def create_session(req: SessionReq) -> dict[str, Any]:
    picker_id = req.picker_id or req.tech_id or ""
    if not orchestrator.pharmacy.has_picker(picker_id):
        raise HTTPException(status_code=404, detail="Unknown picker")
    picker = orchestrator.pharmacy.get_picker(picker_id)
    if not config.DEMO_MODE and picker.get("pin") and not hmac.compare_digest(str(req.pin or ""), str(picker["pin"])):
        orchestrator.fail(None, telemetry.AUTH_DENIED, channel="login", picker_id=picker_id)
        raise HTTPException(status_code=401, detail="Wrong PIN")
    sid = req.session_id if (req.session_id and _SID_RE.match(req.session_id)) else f"sess_{secrets.token_hex(6)}"
    return {"session_id": sid, "token": issue_session_token(sid, picker_id), "demo_mode": config.DEMO_MODE}


@app.get("/api/state/{session_id}")
async def get_state(session_id: str, token: str | None = Query(None)) -> dict[str, Any]:
    picker_id = require_picker(session_id, token)
    await orchestrator.start_or_get_session(session_id, picker_id)
    return orchestrator.build_ui_snapshot(session_id)


# --- Counter (pharmacist) channel, token-protected ---

@app.get("/api/counter/view")
async def counter_view(x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    return orchestrator.build_counter_view()


@app.post("/api/counter/decide")
async def counter_decide(req: CounterDecisionReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    res = await orchestrator.handle_supervisor_decision(req.approval_id, req.approved, req.note, supervisor_name=req.pharmacist_name)
    if res.get("session_id"):
        # Speak to the picker in the background: the pharmacist's button answers at once
        asyncio.create_task(announce_to_session(res["session_id"], res.get("spoken_message", "")))
    await push_state_to_all()
    return res


@app.post("/api/counter/bill")
async def counter_bill(req: BillReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    """One-click verify & bill: built from committed picks only; one bill per Rx (a double click returns the same bill)."""
    require_counter(x_counter_token)
    res = await orchestrator.verify_and_bill(req.rx_id.strip().upper(), req.pharmacist_name)
    await push_state_to_all()
    return res


@app.get("/api/counter/evidence/{approval_id}")
async def counter_evidence(approval_id: str, token: str | None = Query(None)):
    require_counter(token)
    item = orchestrator.trust.supervisor_queue.get(approval_id)
    clip = (item or {}).get("evidence_links", {}).get("audio_clip_id")
    if not clip or not re.match(r"^[0-9a-f]{12}$", clip):
        raise HTTPException(status_code=404, detail="No audio clip for this request")
    path = config.EVIDENCE_DIR / f"{clip}.wav"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Clip missing")
    return FileResponse(path, media_type="audio/wav")


@app.get("/api/counter/events/{session_id}")
async def counter_events(session_id: str, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    """Trace a session end to end: utterances, agent output, tool calls, policy decisions, failures."""
    require_counter(x_counter_token)
    return {"events": orchestrator.store.events(session_id, limit=200), "audit": orchestrator.store.recent_audit(session_id, limit=100)}


@app.get("/api/counter/shift-summary")
async def shift_summary(x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    """The shift's work as an English summary for the owner and a spoken handover per picker."""
    require_counter(x_counter_token)
    return orchestrator.build_shift_summary()


@app.post("/api/learning/end-shift")
async def run_end_shift(x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    return orchestrator.memory.run_shift_end_learning()


@app.post("/api/learning/rollback")
async def rollback_memory(x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    return orchestrator.memory.rollback_last_version()


# --- Demo-only ---

@app.post("/api/eval/run")
async def trigger_eval() -> dict[str, Any]:
    require_demo()
    return await run_all_evals(k=3)


@app.post("/api/reset/{session_id}")
async def reset_session(session_id: str, token: str | None = Query(None)) -> dict[str, Any]:
    require_demo()
    picker_id = require_picker(session_id, token)
    await orchestrator.reset_session(session_id, picker_id)
    if config.SEED_DEMO_HISTORY:
        orchestrator.pharmacy.seed_demo_history()
    await push_counter()
    return orchestrator.build_ui_snapshot(session_id)


# --- Store: stock, prescriptions, counter sales, returns, expiry, bills register, day report (counter token) ---

class NewRxReq(BaseModel):
    patient_label: str
    phone: str = ""
    prescriber: str = ""
    prescriber_reg: str = ""
    assign_to: str = "pick_ramesh"
    lines: list[dict[str, Any]]


class RemoveItemReq(BaseModel):
    rx_id: str
    drug_id: str
    restore: bool = False


class SaleReq(BaseModel):
    items: list[dict[str, Any]]
    customer: str = ""
    phone: str = ""
    idempotency_key: str = ""


class ReturnReq(BaseModel):
    items: list[dict[str, Any]]
    reason: str = ""


class ReceiveReq(BaseModel):
    drug_id: str
    quantity: int
    expiry: str
    batch_id: str = ""
    rack: str = ""


class NewDrugReq(BaseModel):
    name: str
    generic: str
    strength: str = ""
    form: str = "tablet"
    units_per_pack: int = 10
    schedule: str = "OTC"
    mrp_inr: float
    gst_pct: float = 12
    cold_chain: bool = False


class SupplierReturnReq(BaseModel):
    batch_id: str
    note: str = ""


class ParseReq(BaseModel):
    text: str


def _shop_call(fn, *a, **kw):
    from agent.shop_ops import ShopError
    try:
        return fn(*a, **kw)
    except ShopError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.get("/api/store/stock")
async def store_stock(q: str = "", x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    return {"items": orchestrator.pharmacy.stock_list(q[:80]), "pickers": orchestrator.pharmacy.list_pickers()}


@app.post("/api/store/stock/receive")
async def store_receive(req: ReceiveReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    res = _shop_call(orchestrator.pharmacy.receive_stock, req.drug_id, req.quantity, req.expiry, req.batch_id, req.rack[:30], "Pharmacist (Counter)")
    orchestrator.prefetch.invalidate_stock(req.drug_id)
    await push_state_to_all()
    return res


@app.post("/api/store/medicines")
async def store_add_medicine(req: NewDrugReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    drug = _shop_call(orchestrator.add_medicine, name=req.name[:80], generic=req.generic[:40], strength=req.strength[:20],
                      form=req.form[:20], units=req.units_per_pack, schedule=req.schedule, mrp_inr=req.mrp_inr,
                      gst_pct=req.gst_pct, cold_chain=req.cold_chain)
    await push_counter()
    return drug


@app.post("/api/counter/rx")
async def counter_new_rx(req: NewRxReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    from agent.shop_ops import ShopError
    try:
        rx = await orchestrator.create_rx(patient_label=req.patient_label, prescriber=req.prescriber, lines=req.lines[:30],
                                          assign_to=req.assign_to, phone=req.phone, prescriber_reg=req.prescriber_reg)
    except ShopError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await push_state_to_all()
    return rx


# --- Picker's own new prescription (customer handed the parchi to the picker). Auth: the picker's session token. ---

class PickerRxReq(BaseModel):
    patient_label: str
    phone: str = ""
    prescriber: str = ""
    lines: list[dict[str, Any]]


@app.get("/api/picker/{session_id}/medicines")
async def picker_medicines(session_id: str, token: str | None = Query(None)) -> dict[str, Any]:
    require_picker(session_id, token)
    return {"items": orchestrator.pharmacy.stock_list(""), "pickers": orchestrator.pharmacy.list_pickers()}


@app.post("/api/picker/{session_id}/parse-items")
async def picker_parse_items(session_id: str, req: ParseReq, token: str | None = Query(None)) -> dict[str, Any]:
    require_picker(session_id, token)
    return {"items": orchestrator.parse_items(req.text[:600])}


@app.post("/api/picker/{session_id}/rx")
async def picker_new_rx(session_id: str, req: PickerRxReq, token: str | None = Query(None)) -> dict[str, Any]:
    picker_id = require_picker(session_id, token)
    await orchestrator.start_or_get_session(session_id, picker_id)
    from agent.shop_ops import ShopError
    lines = [{"drug_id": str(l.get("drug_id") or ""), "qty": int(l.get("qty") or 0)} for l in req.lines[:30]]
    orchestrator.begin_turn(session_id, origin="tap")
    try:
        res = await orchestrator.picker_create_rx(session_id, req.patient_label, lines, prescriber=req.prescriber,
                                                  phone=req.phone, source="picker_touch")
    except ShopError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await announce_to_session(session_id, res["spoken_message"])
    await push_state_to_all()
    return res["rx"]


@app.post("/api/counter/parse-items")
async def counter_parse_items(req: ParseReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    return {"items": orchestrator.parse_items(req.text[:600])}


@app.post("/api/counter/remove-item")
async def counter_remove_item(req: RemoveItemReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    if req.restore:
        res = await orchestrator.restore_item(req.rx_id.strip().upper(), req.drug_id.strip().upper())
    else:
        res = await orchestrator.remove_item(req.rx_id.strip().upper(), req.drug_id.strip().upper(), "Pharmacist (Counter)", channel="counter")
    await push_state_to_all()
    return res


@app.post("/api/counter/sale")
async def counter_sale(req: SaleReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    bill = _shop_call(orchestrator.pharmacy.counter_sale, req.items[:30], req.customer, req.phone, "Pharmacist (Counter)",
                      ("sale:" + req.idempotency_key[:40]) if req.idempotency_key else "")
    for it in req.items[:30]:
        orchestrator.prefetch.invalidate_stock(str(it.get("drug_id")))
    orchestrator.event(None, "COUNTER_SALE", {"bill_id": bill["bill_id"], "total_inr": bill["total_inr"]})
    await push_state_to_all()
    return bill


@app.get("/api/store/bills")
async def store_bills(q: str = "", date_from: str = "", date_to: str = "", kind: str = "", returns_only: bool = False,
                      x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    return {"bills": orchestrator.pharmacy.bills_query(q[:80], date_from[:10], date_to[:10], kind[:10], returns_only)}


@app.get("/api/store/bills/{bill_id}")
async def store_bill(bill_id: str, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    b = orchestrator.pharmacy.bill_detail(bill_id.strip().upper())
    if not b:
        raise HTTPException(status_code=404, detail="Bill not found")
    return b


@app.post("/api/store/bills/{bill_id}/return")
async def store_return(bill_id: str, req: ReturnReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    rec = _shop_call(orchestrator.pharmacy.return_items, bill_id.strip().upper(), req.items[:30], req.reason, "Pharmacist (Counter)")
    orchestrator.event(None, "CUSTOMER_RETURN", {"bill_id": rec["bill_id"], "return_id": rec["return_id"], "refund_inr": rec["refund_inr"]})
    await push_state_to_all()
    return rec


@app.get("/api/store/expiry")
async def store_expiry(days: int = 30, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    days = max(0, min(days, 365))
    return {"days": days, "items": orchestrator.pharmacy.expiry_list(days),
            "supplier_returns": list(reversed(orchestrator.pharmacy.state.get("supplier_returns", [])))[:50]}


@app.post("/api/store/expiry/return")
async def store_supplier_return(req: SupplierReturnReq, x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    rec = _shop_call(orchestrator.pharmacy.return_to_supplier, req.batch_id.strip().upper(), "Pharmacist (Counter)", req.note)
    orchestrator.prefetch.invalidate_stock(rec["drug_id"])
    orchestrator.event(None, "SUPPLIER_RETURN", {"id": rec["id"], "batch_id": rec["batch_id"], "value_inr": rec["value_inr"]})
    await push_state_to_all()
    return rec


@app.get("/api/store/day-report")
async def store_day_report(day: str = "", x_counter_token: str | None = Header(None)) -> dict[str, Any]:
    require_counter(x_counter_token)
    return orchestrator.pharmacy.day_report(day[:10])


# --- Counter WebSocket (live board) ---

@app.websocket("/ws-counter")
async def counter_socket(websocket: WebSocket, token: str | None = None):
    await websocket.accept()
    if not counter_token_ok(token):
        orchestrator.fail(None, telemetry.AUTH_DENIED, channel="counter_ws")
        await websocket.close(code=4401, reason="invalid counter token")
        return
    counter_connections.add(websocket)
    try:
        await websocket.send_json({"type": "counter_state", "view": orchestrator.build_counter_view()})
        # keep-alive only; the counter acts through the REST endpoints. Closed after WS_MAX_MINUTES so a
        # forgotten tab does not keep the Cloud Run instance (and its bill) running.
        await asyncio.wait_for(_drain_forever(websocket), timeout=config.WS_MAX_MINUTES * 60)
    except asyncio.TimeoutError:
        await websocket.close(code=4408, reason="idle timeout")
    except WebSocketDisconnect:
        pass
    finally:
        counter_connections.discard(websocket)


# --- Owner's voice assistant (Counter screen only: counter token; read-only owner tools) ---

@app.websocket("/ws-owner")
async def owner_socket(websocket: WebSocket, token: str | None = None):
    """Owner asks by voice (or typing): sales, who picked and sold what, bills, stock, expiry, pending work.
    A separate Gemini Live session with ONLY read-only owner tools. The picker's phone has no counter token."""
    await websocket.accept()
    if not counter_token_ok(token):
        orchestrator.fail(None, telemetry.AUTH_DENIED, channel="owner_ws")
        await websocket.close(code=4401, reason="invalid counter token")
        return
    send_lock = asyncio.Lock()

    async def send(payload: dict[str, Any]) -> None:
        async with send_lock:
            try:
                await websocket.send_json(payload)
            except Exception:
                pass

    sid = f"owner-{secrets.token_hex(3)}"
    voice: OwnerVoiceSession | None = None
    ok, why = live_budget.can_start()
    if ok and config.GEMINI_ENABLED:
        voice = OwnerVoiceSession(orchestrator, send)
        if await voice.connect():
            live_budget.start(sid)
            await send({"type": "owner_status", "state": "live", "model": voice.model_name})
        else:
            voice = None
    if voice is None:
        await send({"type": "owner_status", "state": "text_only",
                    "reason": why or ("Voice needs Gemini (not configured here)" if not config.GEMINI_ENABLED else "Voice could not connect")})
    try:
        while True:
            msg = await asyncio.wait_for(websocket.receive_json(), timeout=config.WS_MAX_MINUTES * 60)
            mtype = msg.get("type")
            if mtype == "audio" and voice and voice.connected:
                pcm = base64.b64decode(msg.get("pcm_b64", ""))
                if 0 < len(pcm) <= 64_000:
                    await voice.send_audio(pcm)
            elif mtype == "text":
                text = str(msg.get("text", "")).strip()[: config.MAX_TEXT_LEN]
                if not text:
                    continue
                if voice and voice.connected:
                    await voice.send_text(text)
                else:
                    answer = await asyncio.to_thread(answer_without_gemini, voice.tools if voice else _owner_tools(), text)
                    await send({"type": "owner_transcript", "role": "assistant", "text": answer, "final": True})
                    await send({"type": "owner_turn_done"})
            elif mtype == "stop":
                break
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    finally:
        if voice:
            await voice.close()
        live_budget.stop(sid)


def _owner_tools():
    from agent.owner_tools import OwnerTools
    return OwnerTools(orchestrator)


async def _drain_forever(websocket: WebSocket) -> None:
    while True:
        await websocket.receive_text()


# --- Picker WebSocket ---

@app.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str, token: str | None = None, mode: str = "auto"):
    await websocket.accept()
    picker_id = verify_session_token(session_id, token)
    if not picker_id:
        orchestrator.fail(None, telemetry.AUTH_DENIED, channel="websocket", target_session=session_id)
        await websocket.close(code=4401, reason="invalid session token")
        return
    telemetry.bind(session_id=session_id)
    active_ws_connections[session_id] = websocket
    _, info = await orchestrator.start_or_get_session(session_id, picker_id)

    async def safe_send(payload: dict[str, Any]) -> None:
        await websocket.send_json(payload)
        if payload.get("type") == "state":
            # Voice turns change the board without a picker message (Gemini calls the tool): keep counters in step.
            # push_counter only sends when the board actually changed.
            await push_counter()

    async def push_state() -> None:
        await safe_send({"type": "state", "snapshot": orchestrator.build_ui_snapshot(session_id)})

    use_live = config.GEMINI_ENABLED and mode in ("live", "auto")
    budget_reason = ""
    if use_live:
        use_live, budget_reason = live_budget.can_start()
    bridge: GeminiLiveSessionBridge | None = None
    cap_task: asyncio.Task | None = None
    if use_live:
        bridge = GeminiLiveSessionBridge(orchestrator, session_id, safe_send)
        if await bridge.connect():
            active_bridges[session_id] = bridge
            live_budget.start(session_id)

            async def _session_cap(b: GeminiLiveSessionBridge = bridge) -> None:
                deadline = time.time() + config.MAX_LIVE_MINUTES_PER_SESSION * 60
                while time.time() < deadline and not live_budget.over_daily():
                    await asyncio.sleep(15)
                await b.close()
                live_budget.stop(session_id)
                await safe_send({"type": "gateway_status", "mode": "SIMULATOR_FALLBACK",
                                 "reason": "Live voice limit reached (session time or daily budget); simulator voice active. Reload for a new live session."})
            cap_task = asyncio.create_task(_session_cap())
    elif budget_reason:
        await safe_send({"type": "gateway_status", "mode": "INTERACTIVE_SIMULATOR",
                         "reason": f"Gemini Live paused ({budget_reason}); running the same orchestrator with browser voice."})
    else:
        await safe_send({
            "type": "gateway_status",
            "mode": "INTERACTIVE_SIMULATOR",
            "reason": "Running the local orchestrator + browser voice (set GEMINI_API_KEY in .env for Gemini Live native audio).",
        })
    if info.get("restored"):
        await safe_send({"type": "transcript", "role": "agent", "speak_tts": True,
                         "text": f"Wapas aa gaye. {orchestrator.fallback_reply(session_id)}"})
    await push_state()

    opened_at = time.time()
    last_user_turn = time.time()
    try:
        while True:
            # Idle tabs: close when no utterance / button press for PICKER_IDLE_MINUTES (mic audio alone does not
            # count, it streams silence too) or after WS_MAX_MINUTES in total. The page shows a reload message.
            remaining = min(last_user_turn + config.PICKER_IDLE_MINUTES * 60, opened_at + config.WS_MAX_MINUTES * 60) - time.time()
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=max(remaining, 1))
            except asyncio.TimeoutError:
                await websocket.close(code=4408, reason="idle timeout")
                break
            try:
                msg = json.loads(raw)
                if msg.get("type") not in ("audio", "audio_chunk", "ping"):
                    last_user_turn = time.time()
                live = bridge if (bridge and bridge.connected) else None
                await handle_ws_message(msg, session_id, live, safe_send, push_state)
                # Mic audio, pings and barge-in signals never change the board: don't rebuild or push it for them
                if msg.get("type") not in PICKER_STREAM_TYPES:
                    await push_counter()
            except WebSocketDisconnect:
                raise
            except Exception as exc:
                # One bad message (or a downstream failure) must never drop the picker's session
                telemetry.log("ws_message_error", level="error", exc_info=True)
                await safe_send({"type": "gateway_warning", "message": f"Could not process message: {type(exc).__name__}"})
    except WebSocketDisconnect:
        telemetry.log("ws.disconnected")
    finally:
        if active_ws_connections.get(session_id) is websocket:
            active_ws_connections.pop(session_id, None)
        if active_bridges.get(session_id) is bridge:
            active_bridges.pop(session_id, None)
        if cap_task:
            cap_task.cancel()
        if bridge:
            await bridge.close()
            live_budget.stop(session_id)


async def handle_ws_message(msg: dict[str, Any], session_id: str, bridge: GeminiLiveSessionBridge | None, safe_send, push_state) -> None:
    mtype = msg.get("type")
    state = orchestrator.sessions[session_id]

    if mtype == "audio_chunk":
        pcm_bytes = base64.b64decode(msg["pcm_b64"])
        if len(pcm_bytes) > 64_000:  # ~2 s of 16 kHz PCM per chunk is far more than any real client sends
            return
        if bridge:
            await bridge.send_audio_chunk(pcm_bytes)
        else:
            orchestrator.append_rolling_audio(session_id, pcm_bytes)

    elif mtype == "speech_end":
        if bridge:
            bridge.mark_speech_end()

    elif mtype == "audio_stream_end":
        if bridge:
            await bridge.send_audio_stream_end()

    elif mtype == "client_barge_in":
        barge = orchestrator.on_barge_in(session_id, reason="client_vad_barge_in")
        await safe_send({"type": "interrupted", "redeliver": barge["redeliver"]})
        await push_state()

    elif mtype in ("set_test_flags", "set_bystander"):
        if not config.DEMO_MODE:
            await safe_send({"type": "gateway_warning", "message": "Test hooks are disabled outside demo mode."})
            return
        if mtype == "set_bystander":
            state.ambient_override = bool(msg.get("enabled"))
        else:
            if "second_listener_override" in msg:
                state.simulated_second_listener_text = msg.get("second_listener_override") or None
            if "store_outage" in msg:
                orchestrator.pharmacy.simulate_outage = bool(msg.get("store_outage"))
                telemetry.log("demo.store_outage", enabled=orchestrator.pharmacy.simulate_outage)
        await push_state()

    elif mtype == "utterance":
        text = (msg.get("text") or "").strip()[: config.MAX_TEXT_LEN]
        if not text:
            return
        mid = str(msg.get("mid") or "")[:40]
        if mid:
            if mid in state.seen_client_mids:
                return  # resent after a reconnect; already handled
            state.seen_client_mids.append(mid)
            del state.seen_client_mids[:-50]
        bystander = bool(msg.get("bystander", False)) and config.DEMO_MODE
        barge_in = bool(msg.get("barge_in", False))
        spk = PROV_AMBIENT_AUDIO if bystander else PROV_VERIFIED_SPEAKER

        await safe_send({"type": "transcript", "role": "user", "text": text, "bystander": bystander})

        if bridge and not bystander:
            if barge_in:
                orchestrator.on_barge_in(session_id, "text_barge_in")
            orchestrator.begin_turn(session_id, origin="typed")
            rules = await orchestrator.inspect_transcript_rules(session_id, text, speaker_source=spk)
            await bridge.send_typed_utterance(text, rules)
            await push_state()
        else:
            sim = await run_simulated_turn(orchestrator, session_id, text, speaker_source=spk, barge_in=barge_in)
            await safe_send({"type": "transcript", "role": "agent", "text": sim["reply"], "speak_tts": True})
            await push_state()

    elif mtype == "ui_confirm":
        orchestrator.begin_turn(session_id, origin="tap")
        if state.pending_new_rx and not orchestrator.trust.pending_confirmations.get(session_id):
            cres = await orchestrator.confirm_new_rx(session_id, speaker_source=PROV_VERIFIED_SPEAKER)
        else:
            cres = await orchestrator.confirm_pending_write(session_id, speaker_source=PROV_VERIFIED_SPEAKER)
        await announce_to_session(session_id, cres.get("spoken_message") or cres.get("reason") or "Confirmed.")
        await push_state_to_all()

    elif mtype == "ui_pick":
        orchestrator.begin_turn(session_id, origin="tap")
        res = await orchestrator.tap_pick(session_id, str(msg.get("drug_id") or ""), int(msg.get("quantity") or 1))
        reply = res.get("read_back_to_speak") or res.get("message") or res.get("reason") or res.get("instruction") or "Done."
        await announce_to_session(session_id, reply)
        await push_state_to_all()

    elif mtype == "ui_remove":
        orchestrator.begin_turn(session_id, origin="tap")
        st = orchestrator.sessions[session_id]
        if not st.active_rx_id:
            await announce_to_session(session_id, "Pehle parcha kholiye.")
            return
        picker = orchestrator.pharmacy.get_picker(st.picker_id)
        res = await orchestrator.remove_item(st.active_rx_id, str(msg.get("drug_id") or ""), picker["name"], channel="voice", session_id=session_id)
        await announce_to_session(session_id, res.get("spoken_message") or res.get("reason") or "Nothing removed.")
        await push_state_to_all()

    elif mtype == "ui_new_rx_cancel":
        orchestrator.cancel_new_rx(session_id)
        await push_state()

    elif mtype == "ui_undo":
        orchestrator.begin_turn(session_id, origin="tap")
        ures = await orchestrator.route_tool_call(session_id, "cancel_last_action", {})
        reply = f"Undone: {'; '.join(ures.get('details', []))}" if ures.get("status") == "UNDONE" else ures.get("reason", "Nothing to undo.")
        await announce_to_session(session_id, reply)
        await push_state_to_all()


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host=os.getenv("HOST", "127.0.0.1"), port=port, reload=False)
