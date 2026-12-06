"""
Read-only tools for the store owner. Each one calls an endpoint the Shiftmate Rx app already has (GET only), so this
agent can look at stock, expiry, bills, sales and the shift, but it can never pick, bill, approve or change stock.
Those stay in the app, behind the pharmacist and the safety rules.

The counter token is read from Secret Manager (the same secret the app uses), never from a file.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

TIMEOUT_SEC = 8
_token_cache: str | None = None


def _base_url() -> str:
    url = os.getenv("SHIFTMATE_URL", "").rstrip("/")
    if not url:
        raise RuntimeError("SHIFTMATE_URL is not set")
    return url


def _token() -> str:
    global _token_cache
    if _token_cache:
        return _token_cache
    local = os.getenv("SHIFTMATE_COUNTER_TOKEN")          # local testing only
    if local:
        _token_cache = local
        return local
    from google.cloud import secretmanager
    project = os.environ["GOOGLE_CLOUD_PROJECT"]
    secret = os.getenv("SHIFTMATE_TOKEN_SECRET", "shiftmate-counter-token")
    client = secretmanager.SecretManagerServiceClient()
    resp = client.access_secret_version(name=f"projects/{project}/secrets/{secret}/versions/latest")
    _token_cache = resp.payload.data.decode("utf-8").strip()
    return _token_cache


def _get(path: str, **params: Any) -> dict[str, Any]:
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    url = f"{_base_url()}{path}" + (f"?{query}" if query else "")
    req = urllib.request.Request(url, headers={"X-Counter-Token": _token(), "Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"error": "not_found"}
        return {"error": f"The shop system answered {exc.code}. Try again in a moment."}
    except Exception:
        return {"error": "The shop system is not reachable right now. Try again in a moment."}


# --- Tools (the docstrings are what Gemini reads to choose a tool) ---

def search_stock(medicine: str) -> dict[str, Any]:
    """Look up a medicine in the shop's stock: how much is left, where it is kept, nearest expiry and the price.

    Args:
        medicine: Brand or generic name as the owner wrote it, e.g. "paracetamol 650" or "insulin". Empty for all.
    Returns:
        Matching medicines with stock in packs and loose units, rack, nearest expiry, MRP and whether stock is low.
    """
    data = _get("/api/store/stock", q=medicine[:80])
    if "error" in data:
        return data
    items = []
    for it in data.get("items", [])[:15]:
        items.append({
            "name": it["name"], "schedule": it.get("schedule"), "pack": it.get("pack"),
            "packs_in_stock": it.get("packs"), "loose_units": it.get("loose_units"), "low_stock": it.get("low"),
            "racks": it.get("racks"), "nearest_expiry": it.get("nearest_expiry_label"),
            "days_to_nearest_expiry": it.get("nearest_days"), "expired_packs": it.get("expired_packs"),
            "mrp_inr_per_pack": it.get("mrp_inr"), "cold_chain": it.get("cold_chain"),
        })
    return {"source": "Shiftmate Rx stock", "count": len(items), "medicines": items}


def expiring_medicines(days: int = 30) -> dict[str, Any]:
    """Batches that have expired or will expire within the next `days` days, and what was already sent back to suppliers.

    Args:
        days: Look-ahead window in days (default 30, at most 365).
    Returns:
        Each batch with medicine, batch number, expiry, packs on hand and value; plus recent supplier returns.
    """
    data = _get("/api/store/expiry", days=max(0, min(int(days or 30), 365)))
    if "error" in data:
        return data
    return {"source": "Shiftmate Rx expiry window", "days": data.get("days"), "batches": data.get("items", [])[:40],
            "recent_supplier_returns": data.get("supplier_returns", [])[:10]}


def find_bills(customer_or_bill: str = "", date_from: str = "", date_to: str = "", only_with_returns: bool = False) -> dict[str, Any]:
    """Search bills (prescription bills and counter sales) by customer name, bill number, Rx number or date range.

    Args:
        customer_or_bill: Customer name, bill number (BILL-…) or Rx number (RX-…). Empty for all.
        date_from: First day, YYYY-MM-DD. Empty for no limit.
        date_to: Last day, YYYY-MM-DD. Empty for no limit.
        only_with_returns: True to list only bills that had a return.
    Returns:
        Up to 25 bills, newest first, with date, customer, medicines, total and refunds.
    """
    data = _get("/api/store/bills", q=customer_or_bill[:80], date_from=date_from[:10], date_to=date_to[:10],
                returns_only="true" if only_with_returns else "")
    if "error" in data:
        return data
    bills = [{k: b.get(k) for k in ("bill_id", "day", "kind", "rx_id", "patient_label", "medicines", "total_inr",
                                    "refund_inr", "has_returns", "demo")} for b in data.get("bills", [])[:25]]
    return {"source": "Shiftmate Rx bills register", "count": len(data.get("bills", [])), "bills": bills,
            "note": "Bills marked demo=true are sample history."}


def bill_details(bill_id: str) -> dict[str, Any]:
    """Full detail of one bill: each medicine, batch, quantity, price, GST and anything returned.

    Args:
        bill_id: The bill number, e.g. "BILL-5002".
    """
    data = _get(f"/api/store/bills/{urllib.parse.quote(bill_id.strip().upper())}")
    if data.get("error") == "not_found":
        return {"error": f"No bill {bill_id} found."}
    if "error" in data:
        return data
    data.pop("patient_phone", None)          # the owner can see it in the app; not needed in a chat answer
    return {"source": "Shiftmate Rx bills register", "bill": data}


def sales_report(day: str = "") -> dict[str, Any]:
    """End-of-day sales for one day: number of bills, gross, GST, refunds, net, what sold and what was returned.

    Args:
        day: The day as YYYY-MM-DD. Empty for today.
    """
    data = _get("/api/store/day-report", day=day[:10])
    if "error" in data:
        return data
    return {"source": "Shiftmate Rx day report", **data}


def shift_summary() -> dict[str, Any]:
    """The current shift written from the records: work done, safety checks, pharmacist decisions, what needs attention,
    and each picker's handover."""
    data = _get("/api/counter/shift-summary")
    if "error" in data:
        return data
    return {"source": "Shiftmate Rx shift records", "owner_summary": data.get("manager", {}).get("text"),
            "facts": data.get("facts"), "picker_handovers": [
                {"name": t.get("name"), "text": t.get("text")} for t in data.get("technicians", [])]}


def open_work() -> dict[str, Any]:
    """What is happening in the shop right now: prescriptions being picked or waiting for billing, picks waiting
    for the pharmacist's decision, alerts and today's totals."""
    data = _get("/api/counter/view")
    if "error" in data:
        return data
    board = [{"rx_id": c["rx_id"], "customer": c.get("patient_label"), "status": c.get("status"),
              "picker": c.get("assigned_to"), "made_on_picker_phone": str(c.get("source", "")).startswith("picker"),
              "lines_left": sum(1 for l in c.get("lines", []) if l.get("remaining", 0) > 0 and not l.get("declined"))}
             for c in data.get("rx_board", []) if c.get("status") != "BILLED"][:20]
    waiting = [{"approval_id": a["approval_id"], "rx_id": a.get("bundle", {}).get("rx_id"),
                "medicine": a.get("bundle", {}).get("drug_name"), "why": a.get("reasons")}
               for a in data.get("approvals", []) if a.get("status") in ("PENDING", "ESCALATED")]
    return {"source": "Shiftmate Rx live counter", "open_prescriptions": board, "waiting_for_pharmacist": waiting,
            "alerts": data.get("alerts", [])[:10], "today": data.get("today")}


READ_ONLY_TOOLS = [search_stock, expiring_medicines, find_bills, bill_details, sales_report, shift_summary, open_work]
