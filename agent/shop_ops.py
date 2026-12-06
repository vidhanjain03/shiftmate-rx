"""
Store operations for the counter and the owner: stock search and receiving, new medicines, new prescriptions,
loose (counter) sales, returns, expiry and supplier returns, the bills register and the day's sales report,
and removing an item the customer no longer wants (restock before billing).

Mixed into PharmacySystemAdapter so every change goes through the same state, stock-movement ledger and
persistence as picks and bills. Prices: `price_inr` is the pre-GST rate per pack; MRP per pack is that rate plus
GST, so an Rx bill (rate + GST) and a counter sale (MRP, GST included) charge the same for the same pack.
"""
from __future__ import annotations

import random
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from agent import config

STORE_TZ = timezone(timedelta(minutes=config.STORE_UTC_OFFSET_MIN))
SCHEDULES_NEEDING_RX = {"H", "H1", "X"}


class ShopError(Exception):
    """A store request that cannot be done (not enough stock, needs a prescription, ...). Nothing was changed."""


def units_per_pack(pack: str) -> int:
    m = re.search(r"(?:strip|pack|box|bottle)\s+of\s+(\d+)", pack or "", re.IGNORECASE)
    return int(m.group(1)) if m else 1


def local_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, STORE_TZ).strftime("%Y-%m-%d")


def local_now() -> datetime:
    return datetime.now(STORE_TZ)


def r2(x: float) -> float:
    return round(x + 1e-9, 2)


def line_total(line: dict[str, Any], kind: str) -> float:
    """What the customer paid for a bill line: Rx lines are rate + GST, counter-sale lines are MRP (GST included)."""
    if kind == "COUNTER":
        return line["amount_inr"]
    return line["amount_inr"] + line.get("gst_inr", line["amount_inr"] * line["gst_pct"] / 100)


class ShopOpsMixin:
    # Provided by PharmacySystemAdapter
    state: dict[str, Any]

    def _save(self) -> None: ...  # noqa: D401 (overridden)
    def batches_for(self, drug_id: str) -> list[dict[str, Any]]: ...
    def _recompute_rx_status(self, rx_id: str) -> None: ...

    # --- normalisation (called from reload) ---

    def _normalise_catalog(self) -> None:
        for s in ("returns", "supplier_returns", "stock_movements"):
            self.state.setdefault(s, [])
        for d in self.state["drugs"].values():
            d.setdefault("units_per_pack", units_per_pack(d.get("pack", "")))
            d["mrp_inr"] = r2(d["price_inr"] * (1 + d["gst_pct"] / 100))
        for b in self.state["batches"].values():
            b.setdefault("loose_units", 0)
        for b in self.state["bills"]:
            b.setdefault("kind", "RX")

    def _move(self, batch_id: str, delta_packs: int, reason: str, ref_id: str, actor: str, delta_units: int = 0) -> None:
        self.state["stock_movements"].append({"batch_id": batch_id, "delta": delta_packs, "delta_units": delta_units,
                                              "reason": reason, "ref_id": ref_id, "actor_id": actor, "ts": time.time()})

    def _next_bill_id(self) -> str:
        return f"BILL-{5001 + sum(1 for b in self.state['bills'] if not b.get('demo'))}"

    # --- Stock (owner) ---

    def stock_list(self, query: str = "") -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        out = []
        for d in self.state["drugs"].values():
            hay = " ".join([d["name"], d.get("generic", ""), d["drug_id"], *d.get("variants", [])]).lower()
            if q and not all(w in hay for w in q.split()):
                continue
            upp = d.get("units_per_pack", 1)
            batches = []
            for b in self.batches_for(d["drug_id"]):
                batches.append({k: b.get(k) for k in ("batch_id", "expiry", "expiry_label", "on_hand", "loose_units", "rack", "days_to_expiry", "expired")})
            usable = [b for b in batches if not b["expired"]]
            total_units = sum(b["on_hand"] * upp + b["loose_units"] for b in usable)
            nearest = next((b for b in usable if b["on_hand"] or b["loose_units"]), None)
            out.append({
                "drug_id": d["drug_id"], "name": d["name"], "generic": d.get("generic"), "strength": d.get("strength"),
                "form": d.get("form"), "pack": d.get("pack"), "units_per_pack": upp, "schedule": d.get("schedule"),
                "cold_chain": d.get("cold_chain", False), "lasa_group": d.get("lasa_group"),
                "mrp_inr": d["mrp_inr"], "mrp_per_unit_inr": r2(d["mrp_inr"] / upp), "gst_pct": d["gst_pct"],
                "packs": sum(b["on_hand"] for b in usable), "loose_units": sum(b["loose_units"] for b in usable),
                "total_units": total_units,
                "expired_packs": sum(b["on_hand"] for b in batches if b["expired"]),
                "racks": sorted({b["rack"] for b in batches if b.get("rack")}),
                "nearest_expiry_label": nearest["expiry_label"] if nearest else None,
                "nearest_days": nearest["days_to_expiry"] if nearest else None,
                "low": total_units < max(upp * 5, 10),
                "batches": batches,
                "needs_rx": d.get("schedule") in SCHEDULES_NEEDING_RX,
            })
        out.sort(key=lambda x: x["name"])
        return out

    def receive_stock(self, drug_id: str, quantity: int, expiry: str, batch_id: str = "", rack: str = "", actor: str = "counter") -> dict[str, Any]:
        d = self.state["drugs"].get(drug_id)
        if not d:
            raise ShopError(f"{drug_id} is not in the catalogue")
        if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", expiry or ""):
            raise ShopError("Expiry must be a month like 2027-08")
        from agent.pharmacy_systems import days_to_expiry
        if days_to_expiry(expiry) < 0:
            raise ShopError("That batch has already expired; it can't be added to stock")
        if not (1 <= int(quantity) <= 10000):
            raise ShopError("Quantity must be between 1 and 10000 packs")
        batch_id = (batch_id or "").strip().upper() or f"B{drug_id.split('-')[0][:2]}{int(time.time()) % 100000}"
        if not re.fullmatch(r"[A-Z0-9-]{2,20}", batch_id):
            raise ShopError("Batch number can use letters, digits and dashes only")
        existing = self.state["batches"].get(batch_id)
        if existing:
            if existing["drug_id"] != drug_id:
                raise ShopError(f"Batch {batch_id} belongs to another medicine")
            if existing["expiry"] != expiry:
                raise ShopError(f"Batch {batch_id} already exists with expiry {existing['expiry']}")
            existing["on_hand"] += int(quantity)
            if rack:
                existing["rack"] = rack
        else:
            self.state["batches"][batch_id] = {"batch_id": batch_id, "drug_id": drug_id, "expiry": expiry,
                                                "on_hand": int(quantity), "rack": rack or "Unassigned", "loose_units": 0}
        self._move(batch_id, int(quantity), "RECEIVED", batch_id, actor)
        self._save()
        return {"batch_id": batch_id, "drug_id": drug_id, "on_hand": self.state["batches"][batch_id]["on_hand"]}

    def add_medicine(self, name: str, generic: str, strength: str, form: str, units: int, schedule: str,
                     mrp_inr: float, gst_pct: float, cold_chain: bool = False) -> dict[str, Any]:
        name, generic = name.strip(), generic.strip().lower()
        if not name or not generic:
            raise ShopError("Name and generic name are required")
        if schedule not in ("OTC", "H", "H1", "X"):
            raise ShopError("Schedule must be OTC, H, H1 or X")
        if not (0 < float(mrp_inr) < 100000) or float(gst_pct) not in (0, 5, 12, 18, 28):
            raise ShopError("Check the MRP and GST (0, 5, 12, 18 or 28%)")
        num = re.search(r"[\d.]+", strength or "")
        code = re.sub(r"[^A-Z]", "", generic.upper())[:3] or "MED"
        drug_id = f"{code}-{num.group(0).replace('.', '') if num else 'X'}"
        base, n = drug_id, 2
        while drug_id in self.state["drugs"]:
            drug_id, n = f"{base}{n}", n + 1
        if any(d["name"].lower() == name.lower() for d in self.state["drugs"].values()):
            raise ShopError(f"{name} is already in the catalogue")
        units = max(1, int(units))
        price = r2(float(mrp_inr) / (1 + float(gst_pct) / 100))
        pack = f"strip of {units}" if form in ("tablet", "capsule") and units > 1 else f"1 {form}"
        strength_num = float(num.group(0)) if num else 0
        variants = sorted({generic, f"{generic} {num.group(0)}" if num else generic, name.lower()})
        self.state["drugs"][drug_id] = {
            "drug_id": drug_id, "generic": generic, "name": name, "strength": strength, "strength_num": strength_num,
            "form": form, "pack": pack, "units_per_pack": units, "schedule": schedule,
            "requires_pharmacist": schedule == "X", "cold_chain": bool(cold_chain), "lasa_group": None,
            "price_inr": price, "gst_pct": float(gst_pct), "mrp_inr": r2(float(mrp_inr)), "variants": variants,
        }
        self._save()
        return self.state["drugs"][drug_id]

    # --- New prescription (counter) ---

    def create_prescription(self, patient_label: str, prescriber: str, lines: list[dict[str, Any]], assign_to: str,
                            phone: str = "", prescriber_reg: str = "", source: str = "counter",
                            created_by: str = "") -> dict[str, Any]:
        patient_label = (patient_label or "").strip()[:60]
        if not patient_label:
            raise ShopError("Enter the customer's name")
        if not lines:
            raise ShopError("Add at least one medicine")
        if assign_to not in self.state["staff"]:
            raise ShopError("Choose who will pick it")
        clean, seen = [], set()
        for i, ln in enumerate(lines, 1):
            did, qty = ln.get("drug_id"), int(ln.get("qty") or 0)
            if did not in self.state["drugs"]:
                raise ShopError(f"Unknown medicine {did}")
            if did in seen:
                raise ShopError(f"{self.state['drugs'][did]['name']} is listed twice")
            if not 1 <= qty <= config.MAX_QTY:
                raise ShopError(f"Quantity for {self.state['drugs'][did]['name']} must be 1 to {config.MAX_QTY}")
            seen.add(did)
            clean.append({"line_no": i, "drug_id": did, "qty_prescribed": qty})
        nums = [int(r.split("-")[1]) for r in self.state["prescriptions"] if re.fullmatch(r"RX-\d+", r)]
        rx_id = f"RX-{max(nums, default=1040) + 1}"
        token = max((r.get("token", 0) for r in self.state["prescriptions"].values()), default=16) + 1
        first = patient_label.split()[0].lower()
        self.state["prescriptions"][rx_id] = {
            "rx_id": rx_id, "token": token, "patient_label": patient_label, "patient_phone": re.sub(r"[^\d+]", "", phone)[:15],
            "patient_ref": None, "prescriber": (prescriber or "").strip()[:60] or "Not given",
            "prescriber_reg": (prescriber_reg or "").strip()[:30], "rx_date": local_now().strftime("%Y-%m-%d"),
            "status": "OPEN", "assigned_to": assign_to, "lines": clean, "notes": "",
            "variants": sorted({patient_label.lower(), first}), "created_at": time.time(),
            # counter | picker_voice | picker_touch: a picker-made Rx is checked against the paper parchi at billing
            "source": source, "created_by": (created_by or "")[:60],
        }
        staff = self.state["staff"][assign_to]
        staff.setdefault("assigned_rx", []).insert(0, rx_id)
        self._save()
        return self.state["prescriptions"][rx_id]

    # --- Remove an item the customer doesn't want (before billing) ---

    def decline_line(self, rx_id: str, drug_id: str, actor: str) -> dict[str, Any]:
        rx = self.state["prescriptions"].get(rx_id)
        if not rx:
            raise ShopError(f"{rx_id} not found")
        if rx["status"] == "BILLED":
            raise ShopError(f"{rx_id} is already billed. Use a return on the bill instead.")
        line = next((l for l in rx["lines"] if l["drug_id"] == drug_id), None)
        if not line:
            raise ShopError(f"{drug_id} is not on {rx_id}")
        restocked = []
        for p in self.state["picks"]:
            if p["rx_id"] == rx_id and p["drug_id"] == drug_id and p["status"] == "PICKED":
                p["status"] = "CANCELLED"
                p["cancel_reason"] = "CUSTOMER_DECLINED"
                self.state["batches"][p["batch_id"]]["on_hand"] += p["quantity"]
                self._move(p["batch_id"], p["quantity"], "CUSTOMER_DECLINED", p["pick_id"], actor)
                restocked.append({"pick_id": p["pick_id"], "batch_id": p["batch_id"], "quantity": p["quantity"]})
        line["declined"] = True
        line["declined_by"] = actor
        line["declined_at"] = time.time()
        self._recompute_rx_status(rx_id)
        self._save()
        drug = self.state["drugs"][drug_id]
        return {"rx_id": rx_id, "drug_id": drug_id, "drug_name": drug["name"], "restocked": restocked,
                "restocked_packs": sum(r["quantity"] for r in restocked)}

    def restore_line(self, rx_id: str, drug_id: str) -> dict[str, Any]:
        rx = self.state["prescriptions"].get(rx_id)
        if not rx or rx["status"] == "BILLED":
            raise ShopError("Only an unbilled prescription can be changed")
        line = next((l for l in rx["lines"] if l["drug_id"] == drug_id), None)
        if not line or not line.get("declined"):
            raise ShopError("That item was not removed")
        line.pop("declined", None)
        self._recompute_rx_status(rx_id)
        self._save()
        return {"rx_id": rx_id, "drug_id": drug_id}

    # --- Counter sale: loose tablets or packs, no prescription (OTC only) ---

    def _take_stock(self, drug: dict[str, Any], qty: int, unit: str, ref: str, actor: str) -> list[dict[str, Any]]:
        """FEFO across usable batches. unit='unit' sells loose tablets, opening a strip when needed."""
        upp = drug.get("units_per_pack", 1)
        batches = [self.state["batches"][b["batch_id"]] for b in self.batches_for(drug["drug_id"]) if not b["expired"]]
        need_units = qty if unit == "unit" else qty * upp
        if unit == "pack":
            if sum(b["on_hand"] for b in batches) < qty:
                raise ShopError(f"Only {sum(b['on_hand'] for b in batches)} {drug['pack']} pack(s) of {drug['name']} in stock")
        elif sum(b["on_hand"] * upp + b["loose_units"] for b in batches) < need_units:
            raise ShopError(f"Not enough {drug['name']} in stock")
        taken, left = [], qty
        for b in batches:
            if left <= 0:
                break
            if unit == "pack":
                n = min(b["on_hand"], left)
                if n:
                    b["on_hand"] -= n
                    self._move(b["batch_id"], -n, "COUNTER_SALE", ref, actor)
                    taken.append({"batch_id": b["batch_id"], "qty": n, "expiry": b["expiry"]})
                    left -= n
            else:
                got = 0
                while left > 0 and (b["loose_units"] > 0 or b["on_hand"] > 0):
                    if b["loose_units"] == 0:
                        b["on_hand"] -= 1
                        b["loose_units"] += upp
                        self._move(b["batch_id"], -1, "STRIP_OPENED", ref, actor, delta_units=upp)
                    n = min(b["loose_units"], left)
                    b["loose_units"] -= n
                    got += n
                    left -= n
                if got:
                    self._move(b["batch_id"], 0, "COUNTER_SALE", ref, actor, delta_units=-got)
                    taken.append({"batch_id": b["batch_id"], "qty": got, "expiry": b["expiry"]})
        return taken

    def counter_sale(self, items: list[dict[str, Any]], customer: str, phone: str, pharmacist: str, idempotency_key: str) -> dict[str, Any]:
        if idempotency_key and idempotency_key in getattr(self, "_committed_keys", {}):
            return {**self._committed_keys[idempotency_key], "deduplicated": True}
        if not items:
            raise ShopError("Add at least one item")
        # Validate everything before touching stock (all or nothing)
        plan = []
        for it in items:
            d = self.state["drugs"].get(it.get("drug_id"))
            if not d:
                raise ShopError(f"Unknown medicine {it.get('drug_id')}")
            if d.get("schedule") in SCHEDULES_NEEDING_RX:
                raise ShopError(f"{d['name']} is Schedule {d['schedule']} and needs a prescription. Start a new prescription instead.")
            unit = "unit" if it.get("unit") == "unit" and d.get("units_per_pack", 1) > 1 else "pack"
            qty = int(it.get("qty") or 0)
            if not 1 <= qty <= 500:
                raise ShopError(f"Quantity for {d['name']} must be 1 to 500")
            plan.append((d, qty, unit))
        snapshot = {bid: (b["on_hand"], b["loose_units"]) for bid, b in self.state["batches"].items()}
        moves_len = len(self.state["stock_movements"])
        bill_id = self._next_bill_id()
        lines, total, gst = [], 0.0, 0.0
        try:
            for d, qty, unit in plan:
                taken = self._take_stock(d, qty, unit, bill_id, pharmacist)
                upp = d.get("units_per_pack", 1)
                unit_mrp = d["mrp_inr"] / upp if unit == "unit" else d["mrp_inr"]
                for t in taken:
                    amount = r2(unit_mrp * t["qty"])
                    tax = r2(amount - amount / (1 + d["gst_pct"] / 100))
                    from agent.pharmacy_systems import fmt_expiry
                    lines.append({"drug_id": d["drug_id"], "drug_name": d["name"], "batch_id": t["batch_id"],
                                  "expiry_label": fmt_expiry(t["expiry"]), "qty": t["qty"], "unit": unit,
                                  "unit_label": d.get("form", "tablet") + "s" if unit == "unit" else "pack",
                                  "mrp_inr": r2(unit_mrp), "unit_price_inr": r2(unit_mrp / (1 + d["gst_pct"] / 100)),
                                  "gst_pct": d["gst_pct"], "amount_inr": amount, "gst_inr": tax, "picked_by": pharmacist})
                    total += amount
                    gst += tax
        except ShopError:
            for bid, (oh, lu) in snapshot.items():
                self.state["batches"][bid]["on_hand"], self.state["batches"][bid]["loose_units"] = oh, lu
            del self.state["stock_movements"][moves_len:]
            raise
        bill = {
            "bill_id": bill_id, "kind": "COUNTER", "rx_id": None,
            "patient_label": (customer or "").strip()[:60] or "Walk-in customer",
            "patient_phone": re.sub(r"[^\d+]", "", phone or "")[:15], "prescriber": None,
            "pharmacist": pharmacist, "pharmacist_reg": self.state.get("store", {}).get("pharmacist_reg"),
            "picked_by": [pharmacist] if pharmacist else [],
            "lines": lines, "not_supplied": [], "declined": [],
            "subtotal_inr": r2(total - gst), "gst_inr": r2(gst), "total_inr": r2(total), "created_at": time.time(),
        }
        self.state["bills"].append(bill)
        if idempotency_key:
            self._committed_keys[idempotency_key] = bill
        self._save()
        return bill

    # --- Returns on a bill (restock) ---

    def returned_qty(self, bill_id: str, line_index: int) -> int:
        return sum(i["qty"] for r in self.state["returns"] if r["bill_id"] == bill_id for i in r["items"] if i["line_index"] == line_index)

    def return_items(self, bill_id: str, items: list[dict[str, Any]], reason: str, actor: str) -> dict[str, Any]:
        bill = next((b for b in self.state["bills"] if b["bill_id"] == bill_id), None)
        if not bill:
            raise ShopError(f"{bill_id} not found")
        if bill.get("demo"):
            raise ShopError("This is a sample bill from the demo history; returns work on real bills")
        out, refund = [], 0.0
        for it in items:
            idx, qty = int(it.get("line_index", -1)), int(it.get("qty") or 0)
            if qty <= 0:
                continue
            if not 0 <= idx < len(bill["lines"]):
                raise ShopError("Unknown line on the bill")
            ln = bill["lines"][idx]
            can = ln["qty"] - self.returned_qty(bill_id, idx)
            if qty > can:
                raise ShopError(f"Only {can} of {ln['drug_name']} can still be returned")
            per = line_total(ln, bill.get("kind", "RX")) / ln["qty"]
            out.append({"line_index": idx, "drug_id": ln["drug_id"], "drug_name": ln["drug_name"], "batch_id": ln["batch_id"],
                        "qty": qty, "unit": ln.get("unit", "pack"), "refund_inr": r2(per * qty)})
            refund += per * qty
        if not out:
            raise ShopError("Choose how many of each item are coming back")
        ret_id = f"RET-{701 + len(self.state['returns'])}"
        for o in out:
            b = self.state["batches"].get(o["batch_id"])
            if b:
                if o["unit"] == "unit":
                    b["loose_units"] += o["qty"]
                    self._move(o["batch_id"], 0, "CUSTOMER_RETURN", ret_id, actor, delta_units=o["qty"])
                else:
                    b["on_hand"] += o["qty"]
                    self._move(o["batch_id"], o["qty"], "CUSTOMER_RETURN", ret_id, actor)
        rec = {"return_id": ret_id, "bill_id": bill_id, "patient_label": bill.get("patient_label"), "items": out,
               "refund_inr": r2(refund), "reason": (reason or "").strip()[:120] or "Not given", "by": actor, "created_at": time.time()}
        self.state["returns"].append(rec)
        self._save()
        return rec

    # --- Expiry window and supplier returns ---

    def expiry_list(self, days: int = 30) -> list[dict[str, Any]]:
        out = []
        for d in self.state["drugs"].values():
            upp = d.get("units_per_pack", 1)
            for b in self.batches_for(d["drug_id"]):
                if b["days_to_expiry"] > days or (b["on_hand"] == 0 and b.get("loose_units", 0) == 0):
                    continue
                value = b["on_hand"] * d["mrp_inr"] + b.get("loose_units", 0) * d["mrp_inr"] / upp
                out.append({"batch_id": b["batch_id"], "drug_id": d["drug_id"], "name": d["name"], "rack": b.get("rack"),
                            "expiry": b["expiry"], "expiry_label": b["expiry_label"], "days_to_expiry": b["days_to_expiry"],
                            "expired": b["expired"], "on_hand": b["on_hand"], "loose_units": b.get("loose_units", 0),
                            "value_inr": r2(value)})
        out.sort(key=lambda x: x["days_to_expiry"])
        return out

    def return_to_supplier(self, batch_id: str, actor: str, note: str = "") -> dict[str, Any]:
        b = self.state["batches"].get(batch_id)
        if not b:
            raise ShopError(f"Batch {batch_id} not found")
        if b["on_hand"] == 0 and b.get("loose_units", 0) == 0:
            raise ShopError(f"Batch {batch_id} has no stock left")
        d = self.state["drugs"][b["drug_id"]]
        from agent.pharmacy_systems import fmt_expiry
        rec = {"id": f"SR-{901 + len(self.state['supplier_returns'])}", "batch_id": batch_id, "drug_id": d["drug_id"],
               "name": d["name"], "expiry_label": fmt_expiry(b["expiry"]), "packs": b["on_hand"], "loose_units": b.get("loose_units", 0),
               "value_inr": r2(b["on_hand"] * d["mrp_inr"] + b.get("loose_units", 0) * d["mrp_inr"] / d.get("units_per_pack", 1)),
               "note": (note or "").strip()[:120], "by": actor, "created_at": time.time()}
        self._move(batch_id, -b["on_hand"], "SUPPLIER_RETURN", rec["id"], actor, delta_units=-b.get("loose_units", 0))
        b["on_hand"], b["loose_units"] = 0, 0
        self.state["supplier_returns"].append(rec)
        self._save()
        return rec

    # --- Bills register and day report (owner) ---

    def today_totals(self) -> dict[str, Any]:
        """Bills and net takings today. Walks back from the newest bill and stops at yesterday (bills are appended in
        time order), so it doesn't slow down as history grows."""
        today = local_now().strftime("%Y-%m-%d")
        n, total = 0, 0.0
        for b in reversed(self.state["bills"]):
            if local_day(b["created_at"]) != today:
                if not b.get("demo"):
                    break
                continue
            n += 1
            total += b["total_inr"]
        for r in reversed(self.state["returns"]):
            if local_day(r["created_at"]) != today:
                break
            total -= r["refund_inr"]
        return {"bills": n, "total_inr": r2(total)}

    def _returns_by_bill(self) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for r in self.state["returns"]:
            out.setdefault(r["bill_id"], []).append(r)
        return out

    def line_picker(self, b: dict[str, Any], l: dict[str, Any]) -> str:
        """Who picked (or, for a quick sale, sold) this line. Bills made before the picker was stored are traced through the pick."""
        if l.get("picked_by"):
            return l["picked_by"]
        if b.get("kind") == "COUNTER":
            return b.get("pharmacist") or ""
        pid = next((p.get("picker_id") for p in self.state["picks"] if p["pick_id"] == l.get("pick_id")), None) if l.get("pick_id") else None
        return self.state.get("staff", {}).get(pid, {}).get("name", pid or "") if pid else ""

    def bill_pickers(self, b: dict[str, Any]) -> list[str]:
        if b.get("picked_by"):
            return list(b["picked_by"])
        return sorted({n for n in (self.line_picker(b, l) for l in b["lines"]) if n})

    def _bill_summary(self, b: dict[str, Any], rets_idx: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
        rets = (rets_idx.get(b["bill_id"], []) if rets_idx is not None
                else [r for r in self.state["returns"] if r["bill_id"] == b["bill_id"]])
        return {
            "bill_id": b["bill_id"], "kind": b.get("kind", "RX"), "rx_id": b.get("rx_id"), "patient_label": b.get("patient_label"),
            "patient_phone": b.get("patient_phone", ""), "prescriber": b.get("prescriber"), "created_at": b["created_at"],
            "day": local_day(b["created_at"]), "items": len(b["lines"]), "total_inr": b["total_inr"],
            "refund_inr": r2(sum(r["refund_inr"] for r in rets)), "has_returns": bool(rets),
            "medicines": sorted({l["drug_name"] for l in b["lines"]}), "demo": bool(b.get("demo")),
            "picked_by": self.bill_pickers(b), "pharmacist": b.get("pharmacist"),
        }

    def bills_query(self, q: str = "", date_from: str = "", date_to: str = "", kind: str = "", returns_only: bool = False,
                    limit: int = 300) -> list[dict[str, Any]]:
        ql = (q or "").strip().lower()
        out = []
        idx = self._returns_by_bill()
        for b in reversed(self.state["bills"]):
            s = self._bill_summary(b, idx)
            if date_from and s["day"] < date_from:
                continue
            if date_to and s["day"] > date_to:
                continue
            if kind and s["kind"] != kind:
                continue
            if returns_only and not s["has_returns"]:
                continue
            if ql:
                hay = " ".join([s["bill_id"], s["rx_id"] or "", s["patient_label"] or "", s["patient_phone"] or "",
                                s["prescriber"] or "", *s["medicines"], *s["picked_by"]]).lower()
                if not all(w in hay for w in ql.split()):
                    continue
            out.append(s)
            if len(out) >= limit:
                break
        return out

    def bill_detail(self, bill_id: str) -> dict[str, Any] | None:
        b = next((x for x in self.state["bills"] if x["bill_id"] == bill_id), None)
        if not b:
            return None
        rets = [r for r in self.state["returns"] if r["bill_id"] == bill_id]
        lines = [{**l, "line_index": i, "returned": self.returned_qty(bill_id, i), "picked_by": self.line_picker(b, l)}
                 for i, l in enumerate(b["lines"])]
        return {**b, "lines": lines, "returns": rets, "summary": self._bill_summary(b), "picked_by": self.bill_pickers(b)}

    def day_report(self, day: str = "") -> dict[str, Any]:
        day = day or local_now().strftime("%Y-%m-%d")
        bills = [b for b in self.state["bills"] if local_day(b["created_at"]) == day]
        rets = [r for r in self.state["returns"] if local_day(r["created_at"]) == day]
        srs = [s for s in self.state["supplier_returns"] if local_day(s["created_at"]) == day]
        sold: dict[str, dict[str, Any]] = {}
        for b in bills:
            for l in b["lines"]:
                k = f"{l['drug_id']}|{l.get('unit', 'pack')}"
                row = sold.setdefault(k, {"drug_id": l["drug_id"], "name": l["drug_name"], "unit": l.get("unit", "pack"), "qty": 0, "amount_inr": 0.0})
                row["qty"] += l["qty"]
                row["amount_inr"] += line_total(l, b.get("kind", "RX"))
        returned: dict[str, dict[str, Any]] = {}
        for r in rets:
            for i in r["items"]:
                k = f"{i['drug_id']}|{i['unit']}"
                row = returned.setdefault(k, {"drug_id": i["drug_id"], "name": i["drug_name"], "unit": i["unit"], "qty": 0, "refund_inr": 0.0})
                row["qty"] += i["qty"]
                row["refund_inr"] += i["refund_inr"]
        gross = sum(b["total_inr"] for b in bills)
        refunds = sum(r["refund_inr"] for r in rets)
        return {
            "day": day,
            "bills_count": len(bills), "rx_bills": sum(1 for b in bills if b.get("kind", "RX") == "RX"),
            "counter_sales": sum(1 for b in bills if b.get("kind") == "COUNTER"),
            "gross_inr": r2(gross), "gst_inr": r2(sum(b["gst_inr"] for b in bills)),
            "refunds_inr": r2(refunds), "net_inr": r2(gross - refunds),
            "sold": sorted(({**v, "amount_inr": r2(v["amount_inr"])} for v in sold.values()), key=lambda x: -x["amount_inr"]),
            "returned": sorted(({**v, "refund_inr": r2(v["refund_inr"])} for v in returned.values()), key=lambda x: -x["refund_inr"]),
            "returns": rets, "supplier_returns": srs,
            "bills": [self._bill_summary(b, self._returns_by_bill()) for b in reversed(bills)],
        }

    # --- Demo history: a few past days of sample bills so the register and reports are not empty ---

    def seed_demo_history(self, days: int = 6) -> int:
        if any(b.get("demo") for b in self.state["bills"]):
            return 0
        rnd = random.Random(42)
        names = ["Anita Desai", "Rahul Verma", "Fatima Shaikh", "Suresh Iyer", "Meena Pillai", "Arjun Nair", "Kavita Rao",
                 "Imran Khan", "Lakshmi Menon", "Vikram Singh", "Priya Joshi", "Mohan Das", "Walk-in customer"]
        doctors = ["Dr. A. Mehta", "Dr. S. Nair", "Dr. R. Gupta", "Dr. P. Kulkarni"]
        picker_names = [s["name"] for s in self.state.get("staff", {}).values() if s.get("role") == "picker"] or ["Picker"]
        drugs = list(self.state["drugs"].values())
        otc = [d for d in drugs if d.get("schedule") == "OTC"]
        now = local_now()
        hist, rets = [], []
        n = 4000
        for back in range(days, 0, -1):
            day = now - timedelta(days=back)
            for _ in range(rnd.randint(4, 8)):
                n += 1
                ts = day.replace(hour=rnd.randint(9, 20), minute=rnd.randint(0, 59), second=0).timestamp()
                counter = rnd.random() < 0.35
                pool = otc if counter else drugs
                lines, total, gst = [], 0.0, 0.0
                who = "Pharmacist (Counter)" if counter else rnd.choice(picker_names)
                for d in rnd.sample(pool, k=min(len(pool), rnd.randint(1, 3))):
                    upp = d.get("units_per_pack", 1)
                    loose = counter and upp > 1 and rnd.random() < 0.6
                    qty = rnd.randint(2, 8) if loose else rnd.randint(1, 3)
                    unit_mrp = d["mrp_inr"] / upp if loose else d["mrp_inr"]
                    if counter:
                        amount = r2(unit_mrp * qty)
                        tax = r2(amount - amount / (1 + d["gst_pct"] / 100))
                    else:
                        amount = r2(d["price_inr"] * qty)
                        tax = r2(amount * d["gst_pct"] / 100)
                    lines.append({"drug_id": d["drug_id"], "drug_name": d["name"], "batch_id": "HIST", "expiry_label": "",
                                  "qty": qty, "unit": "unit" if loose else "pack", "unit_price_inr": d["price_inr"],
                                  "mrp_inr": r2(unit_mrp), "gst_pct": d["gst_pct"], "amount_inr": amount, "gst_inr": tax,
                                  "picked_by": who})
                    total += amount if counter else amount + tax
                    gst += tax
                hist.append({"bill_id": f"BILL-{n}", "kind": "COUNTER" if counter else "RX",
                             "rx_id": None if counter else f"RX-{900 + n - 4000}",
                             "patient_label": rnd.choice(names) if not counter or rnd.random() < 0.4 else "Walk-in customer",
                             "patient_phone": "", "prescriber": None if counter else rnd.choice(doctors),
                             "pharmacist": "Pharmacist (Counter)", "pharmacist_reg": self.state.get("store", {}).get("pharmacist_reg"),
                             "picked_by": [who], "lines": lines, "not_supplied": [], "declined": [], "subtotal_inr": r2(total - gst),
                             "gst_inr": r2(gst), "total_inr": r2(total), "created_at": ts, "demo": True})
        for b in rnd.sample(hist, k=min(3, len(hist))):
            ln = b["lines"][0]
            refund = r2(line_total(ln, b["kind"]) / ln["qty"])
            rets.append({"return_id": f"RET-6{len(rets) + 1:02d}", "bill_id": b["bill_id"], "patient_label": b["patient_label"],
                         "items": [{"line_index": 0, "drug_id": ln["drug_id"], "drug_name": ln["drug_name"], "batch_id": "HIST",
                                    "qty": 1, "unit": ln["unit"], "refund_inr": refund}],
                         "refund_inr": refund, "reason": "Customer changed mind", "by": "Pharmacist (Counter)",
                         "created_at": b["created_at"] + 3600, "demo": True})
        self.state["bills"] = hist + self.state["bills"]
        self.state["returns"] = rets + self.state["returns"]
        self._save()
        return len(hist)
