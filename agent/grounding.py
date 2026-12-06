"""
Grounding checker: verifies what the agent SAID against the system of record.

The model is told to state facts only from tool results, the Rx pack and orchestrator notes, but a prompt is
not a guarantee. After every agent turn this checker compares the spoken text with what actually happened:
  G1  Rx IDs and drug codes mentioned must exist (prescriptions / catalog)
  G2  pick and bill IDs mentioned must exist in the store system
  G3  "pick ho gaya / stock update / bill ban gaya" claims need a real commit (or queued write) in the recent window
  G4  "approved" claims need a real pharmacist approval
  G5  "undo ho gaya / cancelled" claims need a real undo
  G6  a quantity spoken next to a drug code must match the pending read-back
A violation triggers an immediate spoken correction built from the system of record, and is logged and counted.
"""
import re
from typing import Any

_RX_RE = re.compile(r"\bRX-(\d{3,5})\b", re.IGNORECASE)
_DRUG_RE = re.compile(r"\b([A-Z]{3})-(\d{1,3})\b")
_PICK_RE = re.compile(r"\bPK-(\d{3,5})\b", re.IGNORECASE)
_BILL_RE = re.compile(r"\bBILL-(\d{3,6})\b", re.IGNORECASE)
_QTY_RE = re.compile(r"\b([A-Z]{3}-\d{1,3})\s*(?:x|×|\*)\s*(\d{1,3})\b", re.IGNORECASE)

_COMMIT_CLAIMS = [
    "pick ho gaya", "pick ho gayi", "pick kar liya", "pick kar diya", "stock update ho gaya", "stock se kam",
    "bill ban gaya", "bill ho gaya", "bill bana diya", "pick aayiduchu", "pick panniten", "bill aayiduchu",
    "has been picked", "was picked", "is picked", "stock updated", "stock deducted", "been billed", "bill is ready",
    "committed",
]
_APPROVAL_CLAIMS = ["approve ho gaya", "approve kar diya", "approved", "approval mil gaya", "approve aayiduchu", "sanction ho gaya"]
_UNDO_CLAIMS = ["undo ho gaya", "undo kar diya", "cancel ho gaya", "cancel kar diya", "undo aayiduchu", "has been cancelled", "was cancelled"]


def _has(low: str, phrases: list[str]) -> bool:
    return any(p in low for p in phrases)


class GroundingChecker:
    def __init__(self, rx_ids: set[str], drug_ids: set[str]):
        self.rx_ids = rx_ids
        self.drug_ids = drug_ids

    def check(self, text: str, facts: dict[str, Any]) -> list[dict[str, str]]:
        """
        facts: {"pick_ids": set[str], "bill_ids": set[str], "recent_commit": bool, "recent_queued": bool,
                "recent_approval": bool, "recent_undo": bool, "pending": dict | None}
        """
        if not text:
            return []
        out: list[dict[str, str]] = []
        low = text.lower()

        for m in _RX_RE.finditer(text):
            rid = f"RX-{m.group(1)}"
            if rid not in self.rx_ids:
                out.append({"rule": "G1", "detail": f"Mentioned {rid}, which is not a known prescription."})
        for m in _DRUG_RE.finditer(text):
            did = f"{m.group(1)}-{m.group(2)}"
            if m.group(1) in ("RX", "PK") or did.startswith(("APR-", "ALT-")):
                continue
            if did not in self.drug_ids:
                out.append({"rule": "G1", "detail": f"Mentioned drug code {did}, which is not in the catalog."})

        for m in _PICK_RE.finditer(text):
            pid = f"PK-{m.group(1)}"
            if pid not in facts.get("pick_ids", set()):
                out.append({"rule": "G2", "detail": f"Mentioned {pid}, which does not exist."})
        for m in _BILL_RE.finditer(text):
            bid = f"BILL-{m.group(1)}"
            if bid not in facts.get("bill_ids", set()):
                out.append({"rule": "G2", "detail": f"Mentioned {bid}, which does not exist."})

        if _has(low, _COMMIT_CLAIMS) and not (facts.get("recent_commit") or facts.get("recent_queued")):
            out.append({"rule": "G3", "detail": "Claimed an item was picked / billed, but nothing was committed."})

        if _has(low, _APPROVAL_CLAIMS) and not facts.get("recent_approval"):
            out.append({"rule": "G4", "detail": "Claimed an approval that the pharmacist has not given."})

        if _has(low, _UNDO_CLAIMS) and not facts.get("recent_undo"):
            out.append({"rule": "G5", "detail": "Claimed an undo that did not happen."})

        pending = facts.get("pending")
        if pending and pending.get("drug_id"):
            for m in _QTY_RE.finditer(text):
                if m.group(1).upper() == pending["drug_id"] and int(m.group(2)) != int(pending.get("quantity", 0)):
                    out.append({"rule": "G6", "detail": f"Said {m.group(1).upper()} x {m.group(2)}, but the pending read-back is x {pending['quantity']}."})
        return out
