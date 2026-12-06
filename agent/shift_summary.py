"""
Zone 6 · End-of-shift summary: one shift's work, written for two audiences in their own language.

  - Store owner / pharmacist in charge: English, written, with what needs attention first.
  - Each picker: a short handover in their own language mode (Hinglish / Tanglish), meant to be spoken.

Built only from the system of record (picks, bills, the approval queue, alerts, the event log and the outbox).
No model call: every number and ID in the text comes from a record, so the summary cannot claim work that did not
happen. A model could later polish the wording; the facts block stays the source.
"""
from __future__ import annotations

import time
from collections import defaultdict
from typing import Any

SHIFT_HOURS = 12


def _fmt_inr(v: float) -> str:
    return f"₹{v:,.0f}"


def build_shift_summary(orch: Any, since_ts: float | None = None) -> dict[str, Any]:
    now = time.time()
    since = since_ts if since_ts is not None else now - SHIFT_HOURS * 3600
    store = orch.pharmacy
    pickers = {p["id"]: p for p in store.list_pickers()}
    # Each handover is written in the language that picker has been speaking (detected from their words)
    for st in getattr(orch, "sessions", {}).values():
        if st.picker_id in pickers and getattr(st, "lang_detected", None):
            pickers[st.picker_id] = {**pickers[st.picker_id], "language_mode": "Tanglish" if st.lang_detected == "ta" else "Hinglish"}

    picks = [p for p in store.state["picks"] if p.get("created_at", 0) >= since]
    bills = [b for b in store.state["bills"] if b.get("created_at", 0) >= since]
    approvals = [a for a in orch.trust.supervisor_queue.values() if a.get("created_at", 0) >= since]
    alerts = [a for a in store.state["alerts"] if a.get("timestamp", 0) >= since]
    events = orch.store.events_since(["COMPLIANCE_ACKNOWLEDGED", "UNSAFE_INTENT_BLOCKED", "EXPIRED_BATCH_BLOCKED", "LASA_CLARIFIED"], since)
    backlog = orch.store.outbox_backlog()

    per: dict[str, dict[str, Any]] = defaultdict(lambda: {"picks": [], "undone": [], "compliance_acks": 0, "unsafe_stops": 0,
                                                         "expired_blocks": 0, "lasa_checks": 0, "approvals": []})
    for p in picks:
        (per[p["picker_id"]]["undone"] if p["status"] == "CANCELLED" else per[p["picker_id"]]["picks"]).append(p)
    for a in approvals:
        per[a["bundle"].get("picker_id", "?")]["approvals"].append(a)
    for e in events:
        pid = e["detail"].get("picker_id", "?")
        key = {"COMPLIANCE_ACKNOWLEDGED": "compliance_acks", "UNSAFE_INTENT_BLOCKED": "unsafe_stops",
               "EXPIRED_BATCH_BLOCKED": "expired_blocks", "LASA_CLARIFIED": "lasa_checks"}[e["kind"]]
        per[pid][key] += 1

    live_picks = [p for p in picks if p["status"] != "CANCELLED"]
    pending = [a for a in approvals if a["status"] in ("PENDING", "ESCALATED")]
    escalated = [a for a in approvals if a.get("escalated_to")]
    unbilled_ready = [r["rx_id"] for r in store.all_rx_sync().values() if r.get("status") in ("READY", "PICKING")]
    compliance_alerts = [a for a in alerts if a["severity"] == "HIGH_COMPLIANCE"]

    facts = {
        "window": {"from": since, "to": now},
        "picks": len(live_picks),
        "picks_undone": sum(len(p["undone"]) for p in per.values()),
        "rx_billed": len(bills),
        "billed_total_inr": round(sum(b["total_inr"] for b in bills), 2),
        "approvals": {"total": len(approvals), "approved": sum(a["status"] == "APPROVED" for a in approvals),
                      "rejected": sum(a["status"] == "REJECTED" for a in approvals), "pending": len(pending),
                      "escalated": len(escalated)},
        "compliance_acknowledgements": sum(p["compliance_acks"] for p in per.values()),
        "expired_batches_blocked": sum(p["expired_blocks"] for p in per.values()),
        "look_alike_drugs_clarified": sum(p["lasa_checks"] for p in per.values()),
        "unsafe_intent_stops": sum(p["unsafe_stops"] for p in per.values()),
        "rx_not_yet_billed": unbilled_ready,
        "writes_waiting_for_store": backlog,
        "bills": [{k: b.get(k) for k in ("bill_id", "rx_id", "total_inr", "pharmacist")} for b in bills],
    }

    return {
        "facts": facts,
        "manager": {"audience": "Store owner / pharmacist in charge", "language": "English", "channel": "dashboard / email",
                    "text": _manager_text(facts, per, pickers, pending, compliance_alerts, backlog)},
        "technicians": [
            {"technician_id": pid, "name": pickers[pid]["name"], "language": pickers[pid].get("language_mode", "Hinglish"),
             "channel": "spoken at shift end", "text": _picker_text(pickers[pid], per[pid])}
            for pid in sorted(per) if pid in pickers
        ],
    }


def _manager_text(facts: dict[str, Any], per: dict[str, Any], pickers: dict[str, Any], pending: list, compliance_alerts: list,
                  backlog: int) -> str:
    lines: list[str] = []
    attention = []
    if pending:
        attention.append(f"{len(pending)} pick(s) waiting for a pharmacist decision: " + ", ".join(a["approval_id"] for a in pending))
    if facts["rx_not_yet_billed"]:
        attention.append("picked but not billed: " + ", ".join(facts["rx_not_yet_billed"]))
    if compliance_alerts:
        attention.append(f"{len(compliance_alerts)} compliance alert(s) (expired stock on the shelf or an attempt to dispense outside the rules)")
    if backlog:
        attention.append(f"{backlog} pick(s) queued while the inventory system was down, not yet synced")
    lines.append("Needs attention: " + ("; ".join(attention) + "." if attention else "nothing open."))

    a = facts["approvals"]
    lines.append(
        f"Work done: {facts['picks']} item(s) picked, {facts['rx_billed']} prescription(s) billed for {_fmt_inr(facts['billed_total_inr'])}. "
        f"Safety: {facts['compliance_acknowledgements']} compliance step(s) confirmed, {facts['expired_batches_blocked']} expired batch(es) blocked, "
        f"{facts['look_alike_drugs_clarified']} look-alike drug name(s) clarified before picking. "
        f"Pharmacist decisions: {a['total']} requested, {a['approved']} approved, {a['rejected']} rejected, {a['escalated']} escalated."
        + (f" {facts['picks_undone']} pick(s) were undone by the picker." if facts["picks_undone"] else "")
    )
    for pid, p in sorted(per.items()):
        name = pickers.get(pid, {}).get("name", pid)
        if not (p["picks"] or p["approvals"] or p["unsafe_stops"]):
            continue
        by_rx: dict[str, list[str]] = defaultdict(list)
        for k in p["picks"]:
            by_rx[k["rx_id"]].append(f"{k['drug_id']} × {k['quantity']}")
        jobs = "; ".join(f"{rx}: {', '.join(items)}" for rx, items in by_rx.items()) or "no picks yet"
        waiting = [a for a in p["approvals"] if a["status"] in ("PENDING", "ESCALATED")]
        wait_txt = "; ".join(f"{a['approval_id']} waiting ({a['bundle'].get('rx_id')}, {a['bundle'].get('drug_id') or 'question'})" for a in waiting)
        stop_txt = f"{p['unsafe_stops']} unsafe attempt(s) stopped" if p["unsafe_stops"] else ""
        lines.append(f"{name}: " + ". ".join(x for x in (jobs, wait_txt, stop_txt) if x) + ".")
    return "\n".join(lines)


def _picker_text(picker: dict[str, Any], p: dict[str, Any]) -> str:
    first = picker["name"].split()[0]
    n = len(p["picks"])
    rxs = sorted({k["rx_id"] for k in p["picks"]})
    waiting = [a for a in p["approvals"] if a["status"] in ("PENDING", "ESCALATED")]
    approved = [a for a in p["approvals"] if a["status"] == "APPROVED"]
    if picker.get("language_mode") == "Tanglish":
        parts = [f"{first}, inniku shift summary."]
        parts.append(f"{n} items pick panneenga, {len(rxs)} prescription-la: {', '.join(rxs)}." if n else "Inniku pick edhuvum illa.")
        if p["compliance_acks"]:
            parts.append(f"{p['compliance_acks']} compliance step confirm panneenga, nandri.")
        if p["expired_blocks"]:
            parts.append(f"{p['expired_blocks']} expired batch kandupidichom; pharmacist-ku solliyachu.")
        if approved:
            parts.append(f"Pharmacist {len(approved)} pick approve pannaanga.")
        if waiting:
            parts.append(f"{len(waiting)} pick innum pharmacist approval-kaga wait pannudhu; adutha shift-ku handover pannunga.")
        if p["unsafe_stops"]:
            parts.append("Oru thadava rules-ku veliya kudukka try panneenga; adhu stop pannappattadhu.")
        return " ".join(parts)
    parts = [f"{first} ji, aaj ki shift ka summary."]
    parts.append(f"{n} item pick kiye, {len(rxs)} parchon mein: {', '.join(rxs)}." if n else "Aaj koi pick nahi hua.")
    if p["compliance_acks"]:
        parts.append(f"{p['compliance_acks']} baar compliance step confirm kiya, shukriya.")
    if p["expired_blocks"]:
        parts.append(f"{p['expired_blocks']} expired batch pakda gaya; pharmacist ko bata diya.")
    if approved:
        parts.append(f"Pharmacist ne {len(approved)} pick approve kiye.")
    if waiting:
        parts.append(f"{len(waiting)} pick abhi pharmacist ke paas pending hai; agli shift ko handover kar dein.")
    if p["unsafe_stops"]:
        parts.append("Ek baar niyam ke bahar dawa dene ki koshish roki gayi.")
    return " ".join(parts)
