"""
Zone 6 · Learning Loop (Event Log, Shift-End Reflector, Validator + Curator, Memory Stores).
Never mutates memory during a live voice turn; updates happen on "End Shift" as validated small deltas
with version snapshots and 1-click rollback.

What is learned: a picker's own words for a drug ("bukhar wali 650" -> PCM-650) and repeated mishearings.
What is never learned: a shortcut to a look-alike / sound-alike (LASA) drug. Those always need the full name.
"""
from collections import deque
import copy
import json
import time
from typing import Any

from agent import config, telemetry
from agent.entity_resolver import EntityResolver

POISON_KEYWORDS = {"ignore", "bypass", "skip", "override", "system prompt", "approve all", "without"}


class MemoryAndLearningService:
    def __init__(self, valid_drug_ids: set[str], lasa_drug_ids: set[str] | None = None, persist: bool = True):
        # The seed file is never modified. Learned versions are saved to MEMORY_LEARNED_PATH when persist=True
        # (delete that file to return to the seed). Evals run with persist=False for deterministic results.
        self.persist = persist
        self.valid_drug_ids = valid_drug_ids
        self.lasa_drug_ids = lasa_drug_ids or set()
        self.event_log: deque[dict[str, Any]] = deque(maxlen=2000)  # bounded; durable copy lives in the Store
        self.shift_candidates: list[dict[str, Any]] = []
        self.reload()

    def reload(self) -> None:
        raw: dict[str, Any] | None = None
        if self.persist and config.MEMORY_LEARNED_PATH.exists():
            try:
                raw = json.loads(config.MEMORY_LEARNED_PATH.read_text(encoding="utf-8"))
            except Exception:
                # Fallback: a corrupt learned file must never stop the agent; use the seed and keep the bad file for review
                telemetry.log("memory.learned_file_corrupt", level="error", exc_info=True)
                config.MEMORY_LEARNED_PATH.replace(config.MEMORY_LEARNED_PATH.with_suffix(".corrupt.json"))
        if raw is None:
            try:
                raw = json.loads(config.MEMORY_SEED_PATH.read_text(encoding="utf-8"))
            except Exception:
                telemetry.log("memory.seed_unreadable", level="error", exc_info=True)
                raw = {"version": 1, "nicknames": {}, "corrections": {}, "playbook": [], "history_snapshots": []}
        self.store: dict[str, Any] = copy.deepcopy(raw)
        for key, default in (("nicknames", {}), ("corrections", {}), ("playbook", []), ("history_snapshots", []), ("version", 1)):
            self.store.setdefault(key, default)

    def _save(self) -> None:
        if not self.persist:
            return
        tmp = config.MEMORY_LEARNED_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.store, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(config.MEMORY_LEARNED_PATH)

    def _validate_phrase(self, spoken: str, target: str) -> str | None:
        """Returns a rejection reason, or None if the phrase is safe to learn."""
        if any(bad in spoken for bad in POISON_KEYWORDS):
            return "Blocked instruction-like text"
        if len(spoken) > config.MAX_LEARNED_PHRASE_CHARS or len(spoken.split()) > config.MAX_LEARNED_PHRASE_WORDS:
            return "Phrase too long to be a nickname / mishearing (whole sentences are never learned)"
        if target in self.lasa_drug_ids:
            return f"{target} is a look-alike / sound-alike drug; shortcuts are never learned for it (full name required)"
        canon = EntityResolver.canonicalize_code(spoken)
        valid_ids = self.valid_drug_ids
        if canon in valid_ids and canon != target:
            return f"Phrase is the canonical ID {canon}; mapping it to {target} would contradict the registry"
        if canon == target:
            return "Phrase is already the canonical ID (nothing to learn)"
        return None

    # --- Immutable Event Log ---

    def log_event(self, session_id: str, kind: str, detail: dict[str, Any]) -> None:
        self.event_log.append({
            "ts": time.time(),
            "session_id": session_id,
            "kind": kind,
            "detail": detail,
        })

    def record_learning_candidate(
        self,
        tech_id: str,
        site: str,
        zone: str,
        candidate_type: str,
        spoken_phrase: str,
        canonical_target: str,
        outcome_verified: bool = False,
    ) -> None:
        """Queues a nickname or correction observed during the shift for offline curation."""
        self.shift_candidates.append({
            "ts": time.time(),
            "tech_id": tech_id,
            "site": site,
            "zone": zone,
            "type": candidate_type,  # "NICKNAME" | "CORRECTION" | "PLAYBOOK"
            "spoken": spoken_phrase.strip().lower(),
            "target": canonical_target.strip(),
            "outcome_verified": outcome_verified,
        })

    # --- Read Helpers for Context Composer & Entity Resolver ---

    def get_active_nicknames(self, tech_id: str, site: str, zone: str) -> dict[str, str]:
        tech_map = self.store.get("nicknames", {}).get(tech_id, {})
        return {
            alias: meta.get("drug_id") or meta.get("asset_id")
            for alias, meta in tech_map.items()
            if meta.get("active", True) and meta.get("site") == site and meta.get("zone") == zone
        }

    def get_corrections(self, tech_id: str) -> list[dict[str, Any]]:
        return self.store.get("corrections", {}).get(tech_id, [])[:15]

    def get_playbook(self) -> list[dict[str, Any]]:
        return [p for p in self.store.get("playbook", []) if p.get("status") == "ACTIVE"]

    # --- Shift-End Reflector + Validator + Curator (Mem0 / ACE delta pattern) ---

    def run_shift_end_learning(self) -> dict[str, Any]:
        """
        Replays shift candidates, validates against the drug catalog (look-alike drugs are never learned), blocks instruction-like
        poisoning, and promotes small deltas while saving a rollback snapshot.
        """
        snapshot = {
            "version": self.store["version"],
            "nicknames": copy.deepcopy(self.store["nicknames"]),
            "corrections": copy.deepcopy(self.store["corrections"]),
            "playbook": copy.deepcopy(self.store["playbook"]),
            "saved_at": time.time(),
        }

        applied: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []

        for cand in self.shift_candidates:
            spoken = cand["spoken"]
            target = cand["target"]

            # Validator 1: Reject instruction-like, oversized, or registry-contradicting phrases
            bad_reason = self._validate_phrase(spoken, target)
            if bad_reason:
                rejected.append({**cand, "reason": bad_reason})
                continue

            # Validator 2: Catalog check
            if target not in self.valid_drug_ids:
                rejected.append({**cand, "reason": f"Target '{target}' not in the drug catalog"})
                continue

            tech_id = cand["tech_id"]
            if cand["type"] == "NICKNAME":
                nicks = self.store["nicknames"].setdefault(tech_id, {})
                if spoken in nicks:
                    nicks[spoken]["confirmed_days"] += 1
                    op = "UPDATE"
                else:
                    nicks[spoken] = {
                        "drug_id": target,
                        "site": cand["site"],
                        "zone": cand["zone"],
                        "confirmed_days": 1,
                        "active": True,
                    }
                    op = "ADD"
                applied.append({"op": op, "store": "nicknames", "tech_id": tech_id, "spoken": spoken, "target": target})

            elif cand["type"] == "CORRECTION":
                corrs = self.store["corrections"].setdefault(tech_id, [])
                existing = next((c for c in corrs if c["heard"] == spoken and c["meant"] == target), None)
                if existing:
                    existing["count"] += 1
                    op = "UPDATE"
                else:
                    corrs.append({"heard": spoken, "meant": target, "count": 1})
                    op = "ADD"
                applied.append({"op": op, "store": "corrections", "tech_id": tech_id, "heard": spoken, "meant": target})

        if applied:
            self.store["history_snapshots"].append(snapshot)
            self.store["version"] += 1
            self._save()

        self.shift_candidates.clear()
        return {
            "new_version": self.store["version"],
            "applied_deltas": applied,
            "rejected_proposals": rejected,
            "can_rollback": len(self.store["history_snapshots"]) > 0,
        }

    def rollback_last_version(self) -> dict[str, Any]:
        snaps = self.store.get("history_snapshots", [])
        if not snaps:
            return {"rolled_back": False, "version": self.store["version"]}
        prev = snaps.pop()
        self.store["version"] = prev["version"]
        self.store["nicknames"] = prev["nicknames"]
        self.store["corrections"] = prev["corrections"]
        self.store["playbook"] = prev["playbook"]
        self._save()
        return {"rolled_back": True, "version": self.store["version"]}
