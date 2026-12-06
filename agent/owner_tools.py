"""
Owner-only, read-only answers for the owner's voice assistant on the Counter screen.

Sales, takings, who picked and sold what, bills, stock, expiry and what is waiting. Nothing here changes data: the
owner still bills, approves and returns with the Counter buttons. These tools are given ONLY to the owner's
assistant (behind the counter token); the picker's voice agent never gets them.
"""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from agent.shop_ops import line_total, local_day, local_now, r2

OWNER_TOOL_SPECS: dict[str, dict[str, Any]] = {
    "sales_summary": {
        "description": ("Sales for a day or a few days: number of bills, takings (gross, refunds, net), prescription bills "
                        "vs counter sales, top medicines, and takings by staff member. Use for 'aaj ki sale', 'kal kitna bika', "
                        "'this week's sales'."),
        "params": {"day": ("STRING", "today, yesterday or YYYY-MM-DD (the last day of the period). Default today."),
                   "days": ("INTEGER", "How many days up to that day, 1 to 31. Default 1.")},
    },
    "staff_activity": {
        "description": ("Who picked and sold what: for each picker, the prescriptions and medicines they picked, packs and value, "
                        "picks undone or put back, and what they are working on now. Optionally one person by name."),
        "params": {"name": ("STRING", "A staff member's name (e.g. Ramesh). Empty for everyone."),
                   "day": ("STRING", "today, yesterday or YYYY-MM-DD. Default today.")},
    },
    "find_bills": {
        "description": "Find bills by customer, medicine, bill or Rx number, or staff name, on a day or recently. Newest first.",
        "params": {"query": ("STRING", "Words to match: customer name, medicine, bill or Rx number, picker name."),
                   "day": ("STRING", "today, yesterday, YYYY-MM-DD, or empty for the last 7 days.")},
    },
    "bill_details": {
        "description": "One bill in full: medicines, quantities, amounts, who picked them, returns.",
        "params": {"bill_id": ("STRING", "Bill number, e.g. BILL-5001.")},
    },
    "stock_lookup": {
        "description": "Stock of a medicine: packs on hand, rack, batches with expiry, low-stock flag.",
        "params": {"medicine": ("STRING", "Medicine name as spoken.")},
    },
    "store_overview": {
        "description": ("The whole store at a glance: how many medicines are in the catalogue and in stock, total packs and "
                        "stock value at MRP, out-of-stock and low-stock medicines, counts by schedule (OTC, H, H1...), cold-chain "
                        "items, expired packs on the shelf. Optionally list only one group. Use for 'store mein kitni dawaiyan hain', "
                        "'how many medicines do we have', 'kya khatam ho raha hai', 'stock ki value', 'fridge mein kya hai'."),
        "params": {"group": ("STRING", "Optional: 'low', 'out', 'cold', 'expired', a schedule like 'H1' or 'OTC', a form like "
                                       "'tablet' or 'syrup', or a rack like 'A2'. Empty for the summary.")},
    },
    "expiring_soon": {
        "description": "Batches that are expired or expire within N days, with stock and value.",
        "params": {"days": ("INTEGER", "Look ahead this many days. Default 30.")},
    },
    "open_work": {
        "description": ("What needs attention now: approvals waiting for the pharmacist, prescriptions being picked or ready "
                        "to bill, sent to the counter, and alerts."),
        "params": {},
    },
}

OWNER_SYSTEM_INSTRUCTION = """You are Shiftmate Rx's assistant for the SHOP OWNER, speaking at the counter of an Indian
pharmacy. The owner asks about the business by voice: sales, takings, who picked or sold what, bills, stock, expiry, and
what is waiting.
- Reply in the owner's language and style (Hindi, English, Hinglish, Tamil...), short and spoken: 1 to 3 sentences,
  most important number first. Say amounts as rupees ("baara sau rupaye" / "1,200 rupees").
- Every number, name and fact comes from a tool result. Call the tool first; never guess or remember figures.
- Read-only: you cannot bill, approve, return, change stock or pick. If asked, say which Counter button does it.
- If no single tool answers it, combine tools or work it out from their results (count, add, compare two periods by
  calling sales_summary twice). Say you can't only when the data isn't recorded at all.
- Not recorded: purchase/cost price (so profit and margin are not available: give takings instead and say so),
  customer phone numbers, supplier dues. Say this plainly in one sentence.
- If the question is unclear (which day, which person), ask one short question.
- Today's date is {today}."""


def _day_arg(day: str | None) -> str:
    d = (day or "").strip().lower()
    now = local_now()
    if d in ("", "today", "aaj", "inniku"):
        return now.strftime("%Y-%m-%d")
    if d in ("yesterday", "kal", "nethu"):
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    m = re.match(r"(\d{4}-\d{2}-\d{2})", d)
    return m.group(1) if m else now.strftime("%Y-%m-%d")


class OwnerTools:
    def __init__(self, orch: Any):
        self.o = orch
        self.p = orch.pharmacy

    # --- helpers ---
    def _names(self) -> dict[str, str]:
        return {s["id"]: s["name"] for s in self.p.list_pickers()}

    def _pick_owner(self) -> dict[str, str]:
        names = self._names()
        return {pk["pick_id"]: names.get(pk.get("picker_id"), pk.get("picker_id") or "?") for pk in self.p.state["picks"]}

    def run(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(self, name, None)
        if name not in OWNER_TOOL_SPECS or fn is None:
            return {"error": f"unknown tool {name}"}
        try:
            return fn(**{k: v for k, v in (args or {}).items() if k in OWNER_TOOL_SPECS[name]["params"]})
        except Exception as exc:  # a read never crashes the conversation
            return {"error": f"{type(exc).__name__}: {exc}"}

    # --- tools ---
    def sales_summary(self, day: str = "", days: int = 1) -> dict[str, Any]:
        end = _day_arg(day)
        days = max(1, min(int(days or 1), 31))
        from datetime import date
        end_d = date.fromisoformat(end)
        period = [(end_d - timedelta(days=i)).isoformat() for i in range(days)][::-1]
        reports = [self.p.day_report(d) for d in period]
        by_staff: dict[str, dict[str, Any]] = {}
        sold: dict[str, dict[str, Any]] = {}
        for d in period:
            for b in self.p.state["bills"]:
                if local_day(b["created_at"]) != d:
                    continue
                kind = b.get("kind", "RX")
                for l in b["lines"]:
                    amt = line_total(l, kind)
                    who = self.p.line_picker(b, l) or ("Counter" if kind != "RX" else "not recorded")
                    row = by_staff.setdefault(who, {"name": who, "role": "picker" if kind == "RX" else "counter",
                                                    "bills": set(), "amount_inr": 0.0})
                    row["bills"].add(b["bill_id"])
                    row["amount_inr"] += amt
                    s = sold.setdefault(l["drug_name"], {"medicine": l["drug_name"], "qty": 0, "amount_inr": 0.0})
                    s["qty"] += l["qty"]
                    s["amount_inr"] += amt
        return {
            "period": f"{period[0]} to {period[-1]}" if days > 1 else period[0],
            "bills": sum(r["bills_count"] for r in reports),
            "prescription_bills": sum(r["rx_bills"] for r in reports),
            "counter_sales": sum(r["counter_sales"] for r in reports),
            "gross_inr": r2(sum(r["gross_inr"] for r in reports)),
            "refunds_inr": r2(sum(r["refunds_inr"] for r in reports)),
            "net_inr": r2(sum(r["net_inr"] for r in reports)),
            "gst_inr": r2(sum(r["gst_inr"] for r in reports)),
            "top_medicines": sorted(({**v, "amount_inr": r2(v["amount_inr"])} for v in sold.values()),
                                    key=lambda x: -x["amount_inr"])[:5],
            "by_staff": sorted(({"name": v["name"], "role": v["role"], "bills": len(v["bills"]), "amount_inr": r2(v["amount_inr"])}
                                for v in by_staff.values()), key=lambda x: -x["amount_inr"]),
            "note": "Takings by staff: prescription items count for the picker who picked them; counter sales for the counter.",
        }

    def staff_activity(self, name: str = "", day: str = "") -> dict[str, Any]:
        d = _day_arg(day)
        names = self._names()
        want = (name or "").strip().lower()
        people = {pid: n for pid, n in names.items() if not want or want in n.lower()}
        if want and not people:
            return {"error": f"No staff member called '{name}'. Staff: {', '.join(names.values())}"}
        rxs = self.p.all_rx_sync()
        out = []
        for pid, pname in people.items():
            picks = [pk for pk in self.p.state["picks"] if pk.get("picker_id") == pid and local_day(pk.get("created_at", 0)) == d]
            done = [pk for pk in picks if pk["status"] in ("PICKED", "BILLED")]
            undone = [pk for pk in picks if pk["status"] == "CANCELLED"]
            meds: dict[str, int] = {}
            for pk in done:
                meds[pk["drug_name"]] = meds.get(pk["drug_name"], 0) + pk["quantity"]
            working = [f"{r} ({rx['patient_label']})" for r, rx in rxs.items()
                       if rx.get("assigned_to") == pid and rx.get("status") not in ("BILLED", "CANCELLED")]
            out.append({
                "name": pname, "day": d,
                "prescriptions_picked": sorted({pk["rx_id"] for pk in done}),
                "packs_picked": sum(pk["quantity"] for pk in done),
                "value_picked_inr": r2(sum(pk["quantity"] * pk.get("unit_price_inr", 0) for pk in done)),
                "billed_value_inr": r2(sum(pk["quantity"] * pk.get("unit_price_inr", 0) for pk in done if pk["status"] == "BILLED")),
                "medicines": [{"medicine": k, "packs": v} for k, v in sorted(meds.items(), key=lambda kv: -kv[1])],
                "picks_undone_or_put_back": len(undone),
                "working_on_now": working,
            })
        return {"day": d, "staff": out}

    def find_bills(self, query: str = "", day: str = "") -> dict[str, Any]:
        if day:
            d = _day_arg(day)
            frm, to = d, d
        else:
            to = local_now().strftime("%Y-%m-%d")
            from datetime import date
            frm = (date.fromisoformat(to) - timedelta(days=7)).isoformat()
        q = (query or "").strip()
        names = {n.lower(): n for n in self._names().values()}
        staff_q = next((n for low, n in names.items() if q and q.lower() in low), None)
        rows = self.p.bills_query("" if staff_q else q, date_from=frm, date_to=to, limit=200)
        out = []
        for s in rows:
            b = next(x for x in self.p.state["bills"] if x["bill_id"] == s["bill_id"])
            pickers = self.p.bill_pickers(b)
            if staff_q and staff_q not in pickers:
                continue
            out.append({"bill_id": s["bill_id"], "day": s["day"], "customer": s["patient_label"], "kind": s["kind"],
                        "total_inr": s["total_inr"], "refund_inr": s["refund_inr"], "medicines": s["medicines"],
                        "picked_by": pickers})
            if len(out) >= 8:
                break
        return {"from": frm, "to": to, "count": len(out), "bills": out}

    def bill_details(self, bill_id: str) -> dict[str, Any]:
        bid = (bill_id or "").upper().replace(" ", "-")
        if bid and not bid.startswith("BILL"):
            bid = f"BILL-{re.sub(r'[^0-9]', '', bid)}"
        b = self.p.bill_detail(bid)
        if not b:
            return {"error": f"No bill {bid}"}
        return {"bill_id": b["bill_id"], "day": b["summary"]["day"], "customer": b.get("patient_label"), "kind": b.get("kind", "RX"),
                "pharmacist": b.get("pharmacist"), "total_inr": b["total_inr"],
                "lines": [{"medicine": l["drug_name"], "qty": l["qty"], "amount_inr": r2(line_total(l, b.get("kind", "RX"))),
                           "picked_by": l.get("picked_by", ""), "returned": l.get("returned", 0)} for l in b["lines"]],
                "not_supplied": b.get("not_supplied", []), "refund_inr": b["summary"]["refund_inr"]}

    def stock_lookup(self, medicine: str) -> dict[str, Any]:
        rows = self.p.stock_list(medicine or "")
        if not rows:
            words = [w for w in re.findall(r"[a-z]{4,}", (medicine or "").lower())]
            for w in words:
                rows = self.p.stock_list(w)
                if rows:
                    break
        return {"results": rows[:3]} if rows else {"error": f"No medicine matching '{medicine}'"}

    def store_overview(self, group: str = "") -> dict[str, Any]:
        rows = self.p.stock_list("")
        def val(r):
            return r["packs"] * r["mrp_inr"] + r["loose_units"] * r["mrp_per_unit_inr"]
        def brief(r):
            return {"medicine": r["name"], "packs": r["packs"], "loose_units": r["loose_units"], "racks": r["racks"],
                    "schedule": r["schedule"], "nearest_expiry": r["nearest_expiry_label"]}
        g = (group or "").strip().lower()
        if g:
            tests = {
                "low": lambda r: r["low"] and r["total_units"] > 0, "out": lambda r: r["total_units"] == 0,
                "cold": lambda r: r["cold_chain"], "fridge": lambda r: r["cold_chain"], "expired": lambda r: r["expired_packs"] > 0,
            }
            key = next((k for k in tests if k in g), None)
            if key:
                pick = [r for r in rows if tests[key](r)]
            else:
                pick = [r for r in rows if g in (r["schedule"] or "").lower() or g in (r["form"] or "").lower()
                        or any(g == x.lower() for x in r["racks"])]
            return {"group": group, "count": len(pick), "medicines": [brief(r) for r in pick[:15]]}
        sched: dict[str, int] = {}
        for r in rows:
            sched[r["schedule"] or "-"] = sched.get(r["schedule"] or "-", 0) + 1
        in_stock = [r for r in rows if r["total_units"] > 0]
        return {
            "medicines_in_catalogue": len(rows),
            "medicines_in_stock": len(in_stock),
            "total_packs": sum(r["packs"] for r in rows),
            "loose_units": sum(r["loose_units"] for r in rows),
            "stock_value_at_mrp_inr": r2(sum(val(r) for r in in_stock)),
            "out_of_stock": [r["name"] for r in rows if r["total_units"] == 0],
            "low_stock": [{"medicine": r["name"], "packs": r["packs"]} for r in rows if r["low"] and r["total_units"] > 0],
            "by_schedule": sched,
            "cold_chain_items": [r["name"] for r in rows if r["cold_chain"]],
            "expired_packs_on_shelf": sum(r["expired_packs"] for r in rows),
            "expiring_in_30_days": len(self.p.expiry_list(30)),
            "note": "Value is at selling price (MRP); purchase price isn't recorded.",
        }

    def expiring_soon(self, days: int = 30) -> dict[str, Any]:
        rows = self.p.expiry_list(max(1, min(int(days or 30), 365)))
        return {"days": days, "count": len(rows), "batches": rows[:10]}

    def open_work(self) -> dict[str, Any]:
        view = self.o.build_counter_view()
        approvals = [a for a in view.get("approvals", []) if a.get("status") in ("PENDING", "ESCALATED")]
        board = view.get("rx_board", [])
        return {
            "approvals_waiting": [{"rx_id": a["bundle"].get("rx_id"), "medicine": a["bundle"].get("drug_name"),
                                   "qty": a["bundle"].get("quantity"), "why": a.get("reasons", [])[:2]} for a in approvals],
            "being_picked": [c["rx_id"] for c in board if c.get("picks") and not c.get("all_done") and not c.get("bill_id")],
            "ready_to_bill": [c["rx_id"] for c in board if c.get("all_done") and not c.get("bill_id")],
            "not_started": [c["rx_id"] for c in board if not c.get("picks") and not c.get("bill_id")],
            "alerts": [a.get("message") for a in self.p.state.get("alerts", [])[-5:]],
            "today": view.get("today"),
        }


def owner_tool_declarations() -> list[dict[str, Any]]:
    decls = []
    for name, spec in OWNER_TOOL_SPECS.items():
        props = {p: {"type": t, "description": d} for p, (t, d) in spec["params"].items()}
        decls.append({"name": name, "description": spec["description"],
                      "parameters": {"type": "OBJECT", "properties": props, "required": [k for k in ("bill_id", "medicine") if k in props]}})
    return [{"function_declarations": decls}]
