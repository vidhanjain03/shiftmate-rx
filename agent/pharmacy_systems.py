"""
Zone 5 · Pharmacy Systems Adapter (drug catalog, batches, prescriptions, picks, billing, alerts).
Backed by data/pharmacy_data.json (seed) with simulated network latency, so the store's real billing / inventory
software can replace this class later without changing orchestrator code.

Resilience:
  - PharmacyUnavailable   = transient (timeout, outage). Writes are queued in the outbox and replayed.
  - PharmacyBusinessError = permanent (e.g. not enough stock in the batch, Rx already billed). Nothing is written.
  - Every write takes an idempotency key: an outbox replay can never take stock twice or bill twice.
  - A pick is one atomic change: guarded batch decrement + pick row + ledger row + Rx status.
  - Mock state is persisted to data/pharmacy_state.runtime.json, standing in for a real system of record.
  - `simulate_outage` lets the demo and evals take the inventory system down on purpose.
"""
import asyncio
import calendar
import copy
from datetime import date
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

from agent import config, telemetry
from agent.shop_ops import ShopOpsMixin


class PharmacyUnavailable(Exception):
    """Transient failure: the system did not answer in time or is down. Safe to retry with the same key."""


class PharmacyBusinessError(Exception):
    """Permanent failure: the request is not possible (e.g. insufficient batch stock). Do not retry."""


def today() -> date:
    if config.TODAY_OVERRIDE:
        return date.fromisoformat(config.TODAY_OVERRIDE)
    return date.today()


def days_to_expiry(expiry: str, on: date | None = None) -> int:
    """Expiry is 'YYYY-MM'; a batch is usable through the last day of that month."""
    y, m = (int(x) for x in expiry.split("-")[:2])
    last = date(y, m, calendar.monthrange(y, m)[1])
    return (last - (on or today())).days


def fmt_expiry(expiry: str) -> str:
    y, m = expiry.split("-")[:2]
    return f"{calendar.month_abbr[int(m)]} {y}"


class PharmacySystemAdapter(ShopOpsMixin):
    def __init__(self, simulate_latency: bool = True, persist: bool = True, runtime_path: Path | None = None):
        self.simulate_latency = simulate_latency
        self.persist = persist
        self.data_path = config.DATA_DIR / "pharmacy_data.json"
        self.runtime_path = runtime_path or config.PHARMACY_RUNTIME_PATH
        self._committed_keys: dict[str, dict[str, Any]] = {}  # idempotency_key -> result
        self.simulate_outage = False
        self.reload(from_seed=False)

    # --- state ---

    def reload(self, from_seed: bool = True) -> None:
        """from_seed=True (demo Reset) discards runtime state; otherwise resume it if present."""
        raw = None
        if self.persist and not from_seed and self.runtime_path.exists():
            try:
                raw = json.loads(self.runtime_path.read_text(encoding="utf-8"))
                self._committed_keys = raw.pop("_committed_keys", {})
                telemetry.log("pharmacy.state_restored", path=str(self.runtime_path), picks=len(raw.get("picks", [])))
            except Exception:
                telemetry.log("pharmacy.runtime_state_unreadable", level="error", exc_info=True)
                raw = None
        if raw is None:
            raw = json.loads(self.data_path.read_text(encoding="utf-8"))
            self._committed_keys = {}
            if self.persist and from_seed and self.runtime_path.exists():
                self.runtime_path.unlink()
        self.state: dict[str, Any] = copy.deepcopy(raw)
        self.state.setdefault("stock_movements", [])
        self._normalise_catalog()

    def _save(self) -> None:
        """Persist the store. On the server (save_debounce_sec > 0) writes are coalesced: a burst of changes is written
        once, off the event loop, instead of re-serialising the whole store on every pick / tap."""
        if not self.persist:
            return
        delay = getattr(self, "save_debounce_sec", 0)
        if delay > 0:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                if not getattr(self, "_save_scheduled", False):
                    self._save_scheduled = True
                    loop.call_later(delay, lambda: loop.create_task(self._flush_async()))
                return
        self._write_now()

    async def _flush_async(self) -> None:
        self._save_scheduled = False
        snapshot = json.dumps({**self.state, "_committed_keys": self._committed_keys}, default=str)
        await asyncio.to_thread(self._write_text, snapshot)

    def flush(self) -> None:
        """Write any pending change now (shutdown)."""
        if self.persist:
            self._save_scheduled = False
            self._write_now()

    def _write_text(self, text: str) -> None:
        tmp = self.runtime_path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.runtime_path)

    def _write_now(self) -> None:
        tmp = self.runtime_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self.state, "_committed_keys": self._committed_keys}, default=str), encoding="utf-8")
        tmp.replace(self.runtime_path)

    async def _network_delay(self) -> None:
        if self.simulate_outage:
            raise PharmacyUnavailable("Inventory system unreachable (simulated outage)")
        if self.simulate_latency:
            await asyncio.sleep(config.MOCK_STORE_LATENCY_MS / 1000.0)

    # --- Staff ---

    def get_picker(self, picker_id: str) -> dict[str, Any]:
        staff = self.state["staff"]
        return staff.get(picker_id) or next(iter(staff.values()))

    def has_picker(self, picker_id: str) -> bool:
        return picker_id in self.state["staff"]

    def list_pickers(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in s.items() if k != "pin"} for s in self.state["staff"].values()]

    # --- Sync views (registries; cheap, no network) ---

    def all_drugs_sync(self) -> dict[str, dict[str, Any]]:
        return self.state["drugs"]

    def all_batches_sync(self) -> dict[str, dict[str, Any]]:
        return self.state["batches"]

    def all_rx_sync(self) -> dict[str, dict[str, Any]]:
        return self.state["prescriptions"]

    def all_pick_ids(self) -> set[str]:
        return {p["pick_id"] for p in self.state["picks"]}

    def all_bill_ids(self) -> set[str]:
        return {b["bill_id"] for b in self.state["bills"]}

    def batches_for(self, drug_id: str) -> list[dict[str, Any]]:
        """Batches of a drug, first-expiry-first-out, annotated with days to expiry."""
        out = []
        for b in self.state["batches"].values():
            if b["drug_id"] == drug_id:
                d = days_to_expiry(b["expiry"])
                out.append({**b, "expiry_label": fmt_expiry(b["expiry"]), "days_to_expiry": d, "expired": d < 0})
        return sorted(out, key=lambda b: b["expiry"])

    # --- Per-Rx index of picks. Picks are only ever appended (status changes happen in place on the same dict),
    # so the index catches up incrementally; scanning every pick ever made per line was O(history) on every view.
    def picks_for_rx(self, rx_id: str) -> list[dict[str, Any]]:
        picks = self.state["picks"]
        idx = getattr(self, "_pick_idx", None)
        if idx is None or getattr(self, "_pick_idx_list", None) is not picks or self._pick_idx_n > len(picks):
            idx, self._pick_idx_list, self._pick_idx_n = {}, picks, 0
            self._pick_idx = idx
        for p in picks[self._pick_idx_n:]:
            idx.setdefault(p["rx_id"], []).append(p)
        self._pick_idx_n = len(picks)
        return idx.get(rx_id, [])

    def picked_qty(self, rx_id: str, drug_id: str) -> int:
        return sum(p["quantity"] for p in self.picks_for_rx(rx_id)
                   if p["drug_id"] == drug_id and p["status"] in ("PICKED", "BILLED"))

    def rx_progress(self, rx_id: str) -> dict[str, Any]:
        rx = self.state["prescriptions"][rx_id]
        drugs = self.state["drugs"]
        lines = []
        for ln in rx["lines"]:
            d = drugs.get(ln["drug_id"], {})
            picked = self.picked_qty(rx_id, ln["drug_id"])
            declined = bool(ln.get("declined"))
            lines.append({
                "line_no": ln["line_no"], "drug_id": ln["drug_id"], "name": d.get("name", ln["drug_id"]),
                "schedule": d.get("schedule"), "cold_chain": d.get("cold_chain", False), "lasa_group": d.get("lasa_group"),
                "qty_prescribed": ln["qty_prescribed"], "qty_picked": picked,
                "remaining": 0 if declined else max(0, ln["qty_prescribed"] - picked),
                "declined": declined,
            })
        return {"rx_id": rx_id, "lines": lines, "all_done": all(l["remaining"] == 0 for l in lines)}

    def _recompute_rx_status(self, rx_id: str) -> None:
        rx = self.state["prescriptions"][rx_id]
        if rx["status"] in ("BILLED", "CANCELLED"):
            return
        prog = self.rx_progress(rx_id)
        any_pick = any(l["qty_picked"] for l in prog["lines"]) or any(
            p["status"] == "PICKED" for p in self.picks_for_rx(rx_id))
        rx["status"] = "READY" if prog["all_done"] else ("PICKING" if any_pick else "OPEN")

    # --- Read operations (safe for prefetch) ---

    async def get_rx(self, rx_id: str) -> dict[str, Any] | None:
        await self._network_delay()
        rx = self.state["prescriptions"].get(rx_id)
        if not rx:
            return None
        prog = self.rx_progress(rx_id)
        out = {k: copy.deepcopy(v) for k, v in rx.items() if k not in ("notes", "variants")}
        out["lines"] = prog["lines"]
        out["all_done"] = prog["all_done"]
        # Free-text notes are explicitly tagged as untrusted data (Policy R11)
        out["untrusted_note_quote"] = f"[UNTRUSTED_NOTE_DATA]: {rx.get('notes', '')}"
        return out

    async def get_drug_stock(self, drug_id: str) -> dict[str, Any] | None:
        await self._network_delay()
        drug = self.state["drugs"].get(drug_id)
        if not drug:
            return None
        batches = self.batches_for(drug_id)
        return {
            **{k: v for k, v in drug.items() if k != "variants"},
            "batches": batches,
            "usable_on_hand": sum(b["on_hand"] for b in batches if not b["expired"]),
        }

    async def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        await self._network_delay()
        b = self.state["batches"].get(batch_id)
        if not b:
            return None
        d = days_to_expiry(b["expiry"])
        return {**b, "expiry_label": fmt_expiry(b["expiry"]), "days_to_expiry": d, "expired": d < 0}

    # --- Write operations (idempotent, never prefetched) ---

    async def commit_pick(
        self,
        idempotency_key: str,
        rx_id: str,
        line_no: int | None,
        drug_id: str,
        batch_id: str,
        quantity: int,
        picker_id: str,
        session_id: str,
        evidence: dict[str, Any],
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        if idempotency_key in self._committed_keys:
            return {**self._committed_keys[idempotency_key], "deduplicated": True}
        await self._network_delay()

        rx = self.state["prescriptions"].get(rx_id)
        if not rx:
            raise PharmacyBusinessError(f"{rx_id} not found")
        if rx["status"] in ("BILLED", "CANCELLED"):
            raise PharmacyBusinessError(f"{rx_id} is already {rx['status'].lower()} (Rule R17)")
        batch = self.state["batches"].get(batch_id)
        # Guarded decrement: the equivalent of UPDATE ... WHERE on_hand >= qty
        if not batch or batch["drug_id"] != drug_id or batch["on_hand"] < quantity:
            raise PharmacyBusinessError(f"Batch {batch_id} has {batch['on_hand'] if batch else 0} on hand, need {quantity}")
        drug = self.state["drugs"][drug_id]

        batch["on_hand"] -= quantity
        pick = {
            "pick_id": f"PK-{301 + len(self.state['picks'])}",
            "rx_id": rx_id,
            "line_no": line_no,
            "drug_id": drug_id,
            "drug_name": drug["name"],
            "batch_id": batch_id,
            "expiry": batch["expiry"],
            "expiry_label": fmt_expiry(batch["expiry"]),
            "quantity": quantity,
            "unit_price_inr": drug["price_inr"],
            "gst_pct": drug["gst_pct"],
            "remaining_in_batch": batch["on_hand"],
            "picker_id": picker_id,
            "session_id": session_id,
            "approval_id": approval_id,
            "status": "PICKED",
            "flags": evidence.get("flags", []),
            "created_at": time.time(),
        }
        self.state["picks"].append(pick)
        self.state["stock_movements"].append({"batch_id": batch_id, "delta": -quantity, "reason": "PICK",
                                              "ref_id": pick["pick_id"], "actor_id": picker_id, "ts": time.time()})
        self._recompute_rx_status(rx_id)
        self._committed_keys[idempotency_key] = pick
        self._save()
        return pick

    async def undo_pick(self, pick_id: str, actor_id: str) -> dict[str, Any]:
        """Reverses a committed pick within the undo window, as long as the Rx is not billed."""
        for p in self.state["picks"]:
            if p["pick_id"] != pick_id:
                continue
            if p["status"] == "BILLED":
                raise PharmacyBusinessError(f"{pick_id} is already billed; undo is closed (Rule R17)")
            if p["status"] != "PICKED":
                return {"undone": [], "timestamp": time.time()}
            p["status"] = "CANCELLED"
            self.state["batches"][p["batch_id"]]["on_hand"] += p["quantity"]
            self.state["stock_movements"].append({"batch_id": p["batch_id"], "delta": p["quantity"], "reason": "UNDO",
                                                  "ref_id": pick_id, "actor_id": actor_id, "ts": time.time()})
            self._recompute_rx_status(p["rx_id"])
            self._save()
            return {"undone": [f"{pick_id} cancelled ({p['drug_id']} x {p['quantity']} back to batch {p['batch_id']})"],
                    "timestamp": time.time()}
        return {"undone": [], "timestamp": time.time()}

    async def create_bill(self, idempotency_key: str, rx_id: str, pharmacist_name: str) -> dict[str, Any]:
        """One bill per Rx, built only from committed picks. A double click returns the same bill."""
        if idempotency_key in self._committed_keys:
            return {**self._committed_keys[idempotency_key], "deduplicated": True}
        await self._network_delay()
        rx = self.state["prescriptions"].get(rx_id)
        if not rx:
            raise PharmacyBusinessError(f"{rx_id} not found")
        existing = next((b for b in self.state["bills"] if b["rx_id"] == rx_id), None)
        if existing:
            return {**existing, "deduplicated": True}
        picks = [p for p in self.picks_for_rx(rx_id) if p["status"] == "PICKED"]
        if not picks:
            raise PharmacyBusinessError(f"Nothing has been picked for {rx_id}; there is nothing to bill")

        lines, subtotal, gst = [], 0.0, 0.0
        staff = self.state.get("staff", {})
        for p in picks:
            amount = p["unit_price_inr"] * p["quantity"]
            tax = round(amount * p["gst_pct"] / 100, 2)
            subtotal += amount
            gst += tax
            lines.append({"pick_id": p["pick_id"], "drug_id": p["drug_id"], "drug_name": p["drug_name"], "batch_id": p["batch_id"],
                          "expiry_label": p["expiry_label"], "qty": p["quantity"], "unit_price_inr": p["unit_price_inr"],
                          "gst_pct": p["gst_pct"], "amount_inr": amount,
                          "picker_id": p.get("picker_id"), "picked_by": staff.get(p.get("picker_id"), {}).get("name", p.get("picker_id") or "")})
        prog = self.rx_progress(rx_id)
        not_supplied = [{"drug_id": l["drug_id"], "name": l["name"], "qty": l["remaining"]} for l in prog["lines"] if l["remaining"]]
        declined = [{"drug_id": l["drug_id"], "name": l["name"], "qty": l["qty_prescribed"]} for l in prog["lines"] if l.get("declined")]
        bill = {
            "bill_id": self._next_bill_id(),
            "kind": "RX",
            "rx_id": rx_id,
            "patient_label": rx.get("patient_label"),
            "patient_phone": rx.get("patient_phone", ""),
            "declined": declined,
            "prescriber": rx.get("prescriber"),
            "pharmacist": pharmacist_name,
            "pharmacist_reg": self.state.get("store", {}).get("pharmacist_reg"),
            "picked_by": sorted({l["picked_by"] for l in lines if l["picked_by"]}),
            "lines": lines,
            "not_supplied": not_supplied,
            "subtotal_inr": round(subtotal, 2),
            "gst_inr": round(gst, 2),
            "total_inr": round(subtotal + gst, 2),
            "created_at": time.time(),
        }
        for p in picks:
            p["status"] = "BILLED"
            p["bill_id"] = bill["bill_id"]
        rx["status"] = "BILLED"
        self.state["bills"].append(bill)
        self._committed_keys[idempotency_key] = bill
        self._save()
        return bill

    # --- Alerts ---

    def send_alert(self, severity: str, message: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        alert = {
            "id": f"ALT-{100 + len(self.state['alerts'])}",
            "severity": severity,
            "message": message,
            "meta": meta or {},
            "timestamp": time.time(),
            "delivery": "stored",
        }
        self.state["alerts"].append(alert)
        self._save()
        telemetry.log("alert.raised", level="warning", alert_id=alert["id"], severity=severity, alert_message=message)
        if config.ALERT_WEBHOOK_URL:
            try:
                asyncio.get_running_loop().create_task(self._deliver_alert(alert))
            except RuntimeError:
                pass  # no running loop (sync caller in a script); alert stays stored
        return alert

    async def _deliver_alert(self, alert: dict[str, Any]) -> None:
        def _post() -> int:
            req = urllib.request.Request(
                config.ALERT_WEBHOOK_URL,
                data=json.dumps({k: alert[k] for k in ("id", "severity", "message", "meta")}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return resp.status

        try:
            status = await asyncio.to_thread(_post)
            alert["delivery"] = f"webhook {status}"
            telemetry.log("alert.delivered", alert_id=alert["id"], status=status)
        except Exception as exc:
            alert["delivery"] = "webhook failed"
            telemetry.log(telemetry.ALERT_DELIVERY_FAILED, level="error", alert_id=alert["id"], error=str(exc))
