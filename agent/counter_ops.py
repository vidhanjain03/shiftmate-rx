"""
Counter and owner actions that touch live sessions: removing an item the customer no longer wants (voice or tap,
before billing), tap-to-pick on the picker phone, new prescriptions and new medicines (so voice can resolve them).
Mixed into AgentOrchestrator; every action is audited and pushed to the counter screens in real time.
"""
from __future__ import annotations

import re
import time
from typing import Any

from agent import config, telemetry
from agent.script_normalizer import normalize_for_rules
from agent.shop_ops import ShopError
from agent.trust_layer import PROV_VERIFIED_SPEAKER, _short_name

# "naya parcha", "nayi parchi", "new prescription", "puthu prescription" ... (picker starts an Rx for a walk-in customer)
NEW_RX_RE = re.compile(r"\b(naya|nayi|new|puthu|pudhu)\s+(parcha|parchi|parchaa|prescription|rx)\b"
                       r"|\b(parcha|parchi|prescription)\s+(banao|bana do|banado|create|podu|podunga)\b")
NEGATIVE_WORDS = {"nahi", "nahin", "na", "no", "mat", "cancel", "rehne", "rehne do", "chhodo", "illa", "illai",
                  "vendam", "venda", "galat", "wrong"}
NEW_RX_TTL_SEC = 180


def split_new_rx_utterance(text: str) -> tuple[str, str]:
    """'Naya parcha, Sharma ji ke liye: Dolo 650 do strip aur Azithral ek strip' -> ('Sharma ji', 'Dolo 650 ...')."""
    m = NEW_RX_RE.search(text.lower())
    rest = text[m.end():] if m else text
    rest = re.sub(r"^[\s,.:;-]*(banao|bana do|banado|create|karo|podu|podunga)?[\s,.:;-]*", "", rest, flags=re.I)
    m2 = re.search(r"\s+(ke liye|ki|ka|for|ukku)\s*[:,-]?\s*|\s*[:;]\s*|\s*,\s*", rest)
    if not m2:
        return rest.strip(), ""
    name = rest[: m2.start()].strip()
    return re.sub(r"^(for|customer|patient)\s+", "", name, flags=re.I).strip(" ,.-"), rest[m2.end():].strip()


class CounterOpsMixin:
    # --- Remove an item from an unbilled prescription (customer changed their mind) ---

    async def remove_item(self, rx_id: str, drug_id: str, actor: str, channel: str = "counter",
                          session_id: str | None = None) -> dict[str, Any]:
        rx = self.pharmacy.all_rx_sync().get(rx_id)
        if not rx:
            return {"status": "NOT_FOUND", "reason": f"{rx_id} not found"}
        drug = self.pharmacy.all_drugs_sync().get(drug_id, {})
        held = [a["approval_id"] for a in self.trust.supervisor_queue.values()
                if a.get("kind", "WRITE") == "WRITE" and a["bundle"].get("rx_id") == rx_id
                and a["bundle"].get("drug_id") == drug_id and a["status"] in ("PENDING", "ESCALATED")]
        if held:
            return {"status": "DENIED", "reason": f"{drug.get('name', drug_id)} is waiting for the pharmacist ({', '.join(held)}). Reject it there instead."}
        if any(p.get("bundle", {}).get("rx_id") == rx_id and p.get("bundle", {}).get("drug_id") == drug_id
               for p in self.store.outbox_queued_payloads()):
            return {"status": "DENIED", "reason": "That pick is still syncing to stock. Try again in a moment."}
        # A read-back of the same item that was never confirmed simply goes away
        for sid, p in list(self.trust.pending_confirmations.items()):
            if p.get("rx_id") == rx_id and p.get("drug_id") == drug_id:
                self.trust.drop_pending(sid)
        try:
            res = self.pharmacy.decline_line(rx_id, drug_id, actor)
        except ShopError as exc:
            return {"status": "DENIED", "reason": str(exc)}
        self.prefetch.invalidate_stock(drug_id)
        self.prefetch.invalidate_rx(rx_id)
        # A removed pick can no longer be "undone": drop its undo window so the picker isn't offered it
        gone = {r["pick_id"] for r in res["restocked"]}
        for sid, rec in list(self.trust.last_committed_by_session.items()):
            if rec and rec.get("pick_id") in gone:
                self.trust.last_committed_by_session.pop(sid, None)
        for st in self.sessions.values():
            if st.active_rx_id == rx_id and st.staged_drug_id == drug_id:
                st.staged_drug_id = None
        packs = res["restocked_packs"]
        batches = ", ".join(sorted({r["batch_id"] for r in res["restocked"]}))
        unit = "pen" if drug.get("form") == "pen" else "sachet" if drug.get("form") == "sachet" else "strip"
        put_back = f" {packs} {unit} wapas rack {self._rack_of(batches)} par rakhein (batch {batches})." if packs else ""
        spoken = f"{drug.get('name', drug_id)} {rx_id} se hata diya.{put_back}"
        self.trust._audit(session_id or channel, "remove_item", "ALLOW", "R18",
                          f"{actor} removed {drug_id} from {rx_id} (customer declined); {packs} pack(s) restocked",
                          {"rx_id": rx_id, "drug_id": drug_id, "restocked": res["restocked"]},
                          {"actor": PROV_VERIFIED_SPEAKER if channel == "voice" else "AUTHENTICATED_COUNTER"})
        self.event(session_id, "ITEM_REMOVED", {"rx_id": rx_id, "drug_id": drug_id, "restocked": res["restocked"], "channel": channel})
        if channel == "counter":
            for sid, st in self.sessions.items():
                if st.active_rx_id == rx_id:
                    await self._notify(sid, f"Counter ne {drug.get('name', drug_id)} hata diya (customer ko nahi chahiye).")
        await self._counter_changed()
        return {"status": "REMOVED", **res, "spoken_message": spoken, "put_back": put_back.strip()}

    def _rack_of(self, batch_ids: str) -> str:
        first = (batch_ids or "").split(",")[0].strip()
        return self.pharmacy.all_batches_sync().get(first, {}).get("rack", "") if first else ""

    async def restore_item(self, rx_id: str, drug_id: str) -> dict[str, Any]:
        try:
            self.pharmacy.restore_line(rx_id, drug_id)
        except ShopError as exc:
            return {"status": "DENIED", "reason": str(exc)}
        self.prefetch.invalidate_rx(rx_id)
        await self._counter_changed()
        return {"status": "RESTORED"}

    def wants_removal(self, low: str) -> bool:
        if any(self._phrase_in(u, low) for u in config.UNDO_WORDS):
            return False
        return any(self._phrase_in(p, low) for p in config.REMOVE_PHRASES)

    async def voice_remove(self, session_id: str, utterance: str, speaker_source: str) -> dict[str, Any]:
        state = self.sessions[session_id]
        picker = self._picker(state)
        ok, why = self.trust.verify_speaker(picker, speaker_source)
        if not ok:
            return {"status": "DENIED", "reason": why}
        rx_id = state.active_rx_id
        lines = self.pharmacy.rx_progress(rx_id)["lines"]
        nick, corr = self._nick_corr(state)
        res = self.resolver.resolve_drug(utterance, nick, corr)
        on_rx = {l["drug_id"] for l in lines if not l.get("declined")}
        if res["status"] == "RESOLVED" and res["drug_id"] in on_rx:
            return await self.remove_item(rx_id, res["drug_id"], picker["name"], channel="voice", session_id=session_id)
        if res["status"] == "RESOLVED":
            return {"status": "DENIED", "reason": f"{self.pharmacy.all_drugs_sync()[res['drug_id']]['name']} {rx_id} mein nahi hai."}
        names = " ya ".join(l["name"] for l in lines if l["drug_id"] in on_rx)
        return {"status": "CLARIFY", "reason": f"Kaunsi dawa hatani hai? {names}."}

    # --- Tap to pick (same staging, read-back and rules as voice) ---

    async def tap_pick(self, session_id: str, drug_id: str, quantity: int) -> dict[str, Any]:
        state = self.sessions[session_id]
        if drug_id not in self.pharmacy.all_drugs_sync():
            return {"status": "DENIED", "message": "Unknown medicine."}
        qty = max(1, min(int(quantity or 1), config.MAX_QTY))
        # The tap is the picker's own input on their device: record it so quantity provenance (R1) traces to them
        state.recent_turns.append(f"tap pick {drug_id} {qty}")
        state.speaker_source = PROV_VERIFIED_SPEAKER
        state.last_utterance = f"[tap] {drug_id} x {qty}"
        return await self.route_tool_call(session_id, "pick_item", {"drug_query": drug_id, "quantity": qty}, origin="agent")

    # --- New prescription / new medicine ---

    async def create_rx(self, notify_session_skip: str | None = None, **kw: Any) -> dict[str, Any]:
        rx = self.pharmacy.create_prescription(**kw)
        self._build_registries()
        self.prefetch.invalidate_rx(rx["rx_id"])
        self.event(None, "RX_CREATED", {"rx_id": rx["rx_id"], "assigned_to": rx["assigned_to"], "lines": len(rx["lines"]),
                                        "source": rx.get("source", "counter")})
        for sid, st in self.sessions.items():
            if st.picker_id == rx["assigned_to"] and sid != notify_session_skip:
                await self._notify(sid, f"Naya parcha {rx['rx_id']}, token {rx['token']}, {rx['patient_label']}. "
                                        f"Kholne ke liye bolein '{rx['rx_id'].replace('-', ' ')} kholo'.")
        await self._counter_changed()
        return rx

    # --- A picker starts a new prescription (customer hands a parchi straight to the picker) ---
    # Voice: Gemini collects the name and the medicines and calls new_prescription; our code resolves every medicine
    # against the catalogue, reads the list back, and creates the Rx only after the picker's own "haan" (same gate as
    # a pick). Touch: the form on the picker's phone is the confirmation. Either way the Rx is assigned to that picker,
    # opens on their phone, and shows on the counter like any other, marked so the pharmacist checks the paper parchi.

    async def _tool_new_prescription(self, state: Any, args: dict[str, Any], t0: float) -> dict[str, Any]:
        picker = self._picker(state)
        tamil = self._tamil(state)
        ok, why = self.trust.verify_speaker(picker, state.speaker_source)
        if not ok:
            return {"status": "DENIED", "reason": why, "do_not_retry": True}
        name = str(args.get("patient_name", "")).strip(" ,.")
        items_text = str(args.get("items_spoken", "")).strip()
        if not name:
            return {"status": "NEEDS_INFO", "instruction": "Ask only for the customer's name.",
                    "say": "Customer ka naam batayein." if not tamil else "Customer peyar sollunga."}
        items = self.parse_items(items_text)
        if not items:
            return {"status": "NEEDS_INFO", "instruction": "Ask the picker to read out the medicines and quantities on the parchi.",
                    "say": "Parche ki dawaiyan aur kitni, bolein." if not tamil else "Parchi-la irukkura marundhu, evvalavu-nu sollunga."}
        unclear = [i for i in items if i["status"] != "RESOLVED"]
        if unclear:
            u = unclear[0]
            opts = " ya ".join(c["name"] for c in u.get("candidates", [])[:3])
            say = (f"'{u['text']}' samajh nahi aaya." + (f" {opts}?" if opts else " Poora naam aur strength bolein.")) if not tamil \
                else (f"'{u['text']}' puriyala." + (f" {opts}?" if opts else " Muzhu peyar, strength sollunga."))
            return {"status": "CLARIFY", "unclear": u["text"], "candidates": u.get("candidates", []), "say": say,
                    "instruction": "Ask about this one medicine, then call new_prescription again with the full list. Never guess."}
        # R1 for a new Rx: every quantity above 1 must have been said by the picker (or typed by them)
        if state.speaker_source == PROV_VERIFIED_SPEAKER:
            said = self.resolver.spoken_quantities(" ".join(state.recent_turns[-6:]))
            for it in items:
                if it["qty"] > 1 and it["qty"] not in said:
                    return {"status": "CLARIFY", "rule_id": "R1", "instruction": f"Ask how many of {it['name']}; use only a number the picker says.",
                            "say": f"{_short_name(it['name'])} kitne?" if not tamil else f"{_short_name(it['name'])} evvalavu?"}
        lines, seen = [], {}
        for it in items:
            if it["drug_id"] in seen:
                seen[it["drug_id"]]["qty"] = it["qty"]
                continue
            ln = {"drug_id": it["drug_id"], "name": it["name"], "qty": it["qty"], "schedule": it.get("schedule")}
            seen[it["drug_id"]] = ln
            lines.append(ln)
        self.trust.drop_pending(state.session_id)       # one "haan" can only mean one thing
        state.pending_new_rx = {"patient_label": name[:60], "prescriber": str(args.get("doctor", "")).strip()[:60],
                                "lines": lines, "expires_at": time.time() + NEW_RX_TTL_SEC}
        listing = ", ".join(f"{_short_name(l['name'])} {l['qty']}" for l in lines)
        readback = (f"Naya parcha, {name}: {listing}. Haan?" if not tamil else f"Puthu parchi, {name}: {listing}. Sari-ya?")
        state.pending_new_rx["readback"] = readback
        self._trace(state, "NEW_RX_STAGED", f"{name}: {listing} (waiting for the picker's yes)", (time.perf_counter() - t0) * 1000, "INFO")
        self.checkpoint(state)
        return {"status": "NEEDS_CONFIRMATION", "read_back_to_speak": readback,
                "instruction": "Say read_back_to_speak and wait. When the picker says 'haan', do NOT call a tool: the orchestrator creates the Rx."}

    async def answer_new_rx(self, session_id: str, utterance: str, low: str, speaker_source: str) -> dict[str, Any] | None:
        """The picker's reply to a new-Rx read-back. Returns a result, or None if the words are about something else."""
        state = self.sessions[session_id]
        tamil = self._tamil(state)
        if self.is_pure_affirmation(utterance):
            return await self.confirm_new_rx(session_id, speaker_source)
        tokens = set(re.findall(r"[a-z]+", low))
        if tokens and (tokens <= NEGATIVE_WORDS | config.AFFIRMATION_FILLERS or low.strip().startswith(("nahi", "no ", "illa", "vendam", "cancel"))):
            state.pending_new_rx = None
            self._trace(state, "NEW_RX_DROPPED", "Picker said no / changed it; nothing created", 0.2, "INFO")
            return {"status": "NOT_CREATED", "spoken_message": "Theek hai, nahi banaya. Naam aur dawaiyan phir se bolein." if not tamil
                    else "Sari, panna-la. Peyar, marundhu thirumba sollunga."}
        if self.has_affirmative(utterance):
            return {"status": "NOT_CONFIRMED", "spoken_message": "Sahi hai toh sirf 'haan' bolein." if not tamil else "Sari-na 'sari' mattum sollunga."}
        return None

    async def confirm_new_rx(self, session_id: str, speaker_source: str = PROV_VERIFIED_SPEAKER) -> dict[str, Any]:
        state = self.sessions[session_id]
        draft = state.pending_new_rx
        tamil = self._tamil(state)
        if not draft:
            return {"status": "DENIED", "reason": "No new prescription is waiting."}
        ok, why = self.trust.verify_speaker(self._picker(state), speaker_source)
        if not ok:
            self._trace(state, "NEW_RX_CONFIRM_BLOCKED", why, 0.2, "POLICY_DENY")
            return {"status": "DENIED", "reason": why}
        if time.time() > draft["expires_at"]:
            state.pending_new_rx = None
            return {"status": "EXPIRED", "spoken_message": "Bahut der ho gayi, phir se bolein." if not tamil else "Romba neram aachu, thirumba sollunga."}
        return await self.picker_create_rx(session_id, draft["patient_label"], draft["lines"], prescriber=draft.get("prescriber", ""),
                                           source="picker_voice")

    async def picker_create_rx(self, session_id: str, patient_label: str, lines: list[dict[str, Any]], prescriber: str = "",
                               phone: str = "", source: str = "picker_touch") -> dict[str, Any]:
        t0 = time.perf_counter()
        state = self.sessions[session_id]
        picker = self.pharmacy.get_picker(state.picker_id)
        tamil = self._tamil(state)
        rx = await self.create_rx(notify_session_skip=session_id, patient_label=patient_label, prescriber=prescriber,
                                  lines=[{"drug_id": l["drug_id"], "qty": l["qty"]} for l in lines], assign_to=state.picker_id,
                                  phone=phone, source=source, created_by=picker["name"])
        state.pending_new_rx = None
        self._trace(state, f"NEW_RX_CREATED ({rx['rx_id']})", f"{source}: {rx['patient_label']}, {len(rx['lines'])} item(s)",
                    (time.perf_counter() - t0) * 1000, "INFO")
        await self.route_tool_call(session_id, "open_rx", {"rx_query": rx["rx_id"]}, origin="internal")
        obs = self.unacknowledged_obligations_for_active(state)
        nxt = self.speak_obligation(obs[0]) if obs else ("Pehla item bolein." if not tamil else "Mudhal item sollunga.")
        msg = (f"{rx['rx_id']} ban gaya, token {rx['token']}. {nxt}" if not tamil else f"{rx['rx_id']} ready, token {rx['token']}. {nxt}")
        self.checkpoint(state)
        return {"status": "CREATED", "rx_id": rx["rx_id"], "token": rx["token"], "spoken_message": msg, "rx": rx}

    def cancel_new_rx(self, session_id: str) -> None:
        self.sessions[session_id].pending_new_rx = None

    def add_medicine(self, **kw: Any) -> dict[str, Any]:
        drug = self.pharmacy.add_medicine(**kw)
        self._build_registries()
        self.memory.valid_drug_ids.add(drug["drug_id"])
        self.event(None, "DRUG_ADDED", {"drug_id": drug["drug_id"], "name": drug["name"]})
        return drug

    def parse_items(self, text: str) -> list[dict[str, Any]]:
        """Dictated list ("paracetamol 650 do strip, amoxicillin teen strip aur ORS") -> items to confirm on screen."""
        out = []
        for chunk in re.split(r"[,;\n]|\s+(?:aur|and|phir|then|matrum)\s+", text or ""):
            chunk = chunk.strip()
            if len(chunk) < 3:
                continue
            res = self.resolver.resolve_drug(chunk)
            low = normalize_for_rules(chunk)
            loose = bool(re.search(r"\b(goli|goliyan|tablet|tablets|tab|pill|pills|capsule|capsules|mathirai)\b", low)) \
                and not re.search(r"\b(strip|strips|patta|pack|packs)\b", low)
            item = {"text": chunk, "status": res["status"], "qty": self.resolver.parse_quantity(chunk, default=1),
                    "unit": "unit" if loose else "pack"}
            if res["status"] == "RESOLVED":
                d = self.pharmacy.all_drugs_sync()[res["drug_id"]]
                item.update(drug_id=d["drug_id"], name=d["name"], schedule=d.get("schedule"))
                # "Azithral 500 ek strip": 500 is the strength, not the quantity
                q_text = chunk
                for n in re.findall(r"\d+(?:\.\d+)?", d["name"]):
                    q_text = re.sub(rf"(?<![\d.]){re.escape(n)}(?![\d.])", " ", q_text, count=1)
                item["qty"] = self.resolver.parse_quantity(q_text, default=1)
            else:
                item["candidates"] = [{"drug_id": c, "name": self.pharmacy.all_drugs_sync()[c]["name"]} for c in res.get("candidates", [])]
            out.append(item)
        return out[:20]

    async def store_changed(self) -> None:
        """Owner/counter screens refresh on every stock or bill change."""
        await self._counter_changed()
        telemetry.log("store.changed")
        _ = time.time()
