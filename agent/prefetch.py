"""
Zone 3 · Prefetch Engine.
1) Login Pre-Warm: loads the picker's assigned prescriptions and the stock / batches of every drug on them.
2) Cross-Turn Predictor: reads the last ~6 turns and speculatively warms read-only lookups keyed strictly by
   canonical ID (never raw transcript text, never write tools).
Picks never trust the cache: stock is always re-checked live before staging and again at commit (Policy R3).
"""
import asyncio
import re
import time
from typing import Any

from agent import config
from agent.pharmacy_systems import PharmacySystemAdapter


class PrefetchEngine:
    def __init__(self, store: PharmacySystemAdapter):
        self.store = store
        self._cache: dict[str, tuple[float, float, Any]] = {}  # key -> (stored_at, ttl_sec, value)
        self.hits = 0
        self.misses = 0
        self.ms_saved_total = 0.0

    def _make_key(self, tool_name: str, canonical_id: str) -> str:
        return f"{tool_name}:{canonical_id}"

    def get_cached(self, tool_name: str, canonical_id: str) -> Any | None:
        key = self._make_key(tool_name, canonical_id)
        entry = self._cache.get(key)
        if not entry:
            self.misses += 1
            return None
        stored_at, ttl, val = entry
        if (time.time() - stored_at) > ttl:
            del self._cache[key]
            self.misses += 1
            return None
        self.hits += 1
        self.ms_saved_total += config.MOCK_STORE_LATENCY_MS
        return val

    def put_cached(self, tool_name: str, canonical_id: str, value: Any, ttl: float) -> None:
        self._cache[self._make_key(tool_name, canonical_id)] = (time.time(), ttl, value)

    def clear(self) -> None:
        self._cache.clear()

    def invalidate_stock(self, drug_id: str) -> None:
        self._cache.pop(self._make_key("drug_stock", drug_id), None)

    def invalidate_rx(self, rx_id: str) -> None:
        self._cache.pop(self._make_key("get_rx", rx_id), None)

    async def _warm_rx(self, rx_id: str, warmed: list[str]) -> None:
        rx, *stocks = await asyncio.gather(
            self.store.get_rx(rx_id),
            *[self.store.get_drug_stock(ln["drug_id"]) for ln in self.store.all_rx_sync().get(rx_id, {}).get("lines", [])],
            return_exceptions=True,
        )
        if isinstance(rx, dict):
            self.put_cached("get_rx", rx_id, rx, config.RX_CACHE_TTL_SECONDS)
            warmed.append(f"get_rx:{rx_id}")
        for s in stocks:
            if isinstance(s, dict):
                self.put_cached("drug_stock", s["drug_id"], s, config.STOCK_CACHE_TTL_SECONDS)
                warmed.append(f"drug_stock:{s['drug_id']}")

    async def prewarm_for_picker(self, picker: dict[str, Any]) -> dict[str, Any]:
        """Pre-warms the picker's Rx queue and the stock of every drug on it, in parallel (best effort)."""
        t0 = time.perf_counter()
        warmed: list[str] = []
        # An outage at login must not block the session: pre-warm is best-effort
        await asyncio.gather(*[self._warm_rx(rid, warmed) for rid in picker.get("assigned_rx", [])], return_exceptions=True)
        return {"warmed_count": len(warmed), "keys": warmed, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}

    async def predict_and_prefetch_next(self, recent_turns: list[str], active_rx_id: str | None) -> list[str]:
        """Warms the Rx IDs mentioned in the last ~6 turns and the drugs still to pick on the active Rx."""
        window = " ".join(recent_turns[-config.PREFETCH_TURN_WINDOW:]).upper()
        warmed: list[str] = []
        targets = [active_rx_id] if active_rx_id else []
        for m in re.finditer(r"RX[-\s]?(\d{4})", window):
            rid = f"RX-{m.group(1)}"
            if rid in self.store.all_rx_sync() and rid not in targets:
                targets.append(rid)
        for rid in targets[:2]:
            if self._make_key("get_rx", rid) not in self._cache:
                await self._warm_rx(rid, warmed)
        return warmed

    def stats(self) -> dict[str, Any]:
        total = self.hits + self.misses
        hit_rate = round((self.hits / total) * 100, 1) if total else 100.0
        return {
            "cache_hits": self.hits,
            "cache_misses": self.misses,
            "hit_rate_pct": hit_rate,
            "ms_saved_total": round(self.ms_saved_total, 0),
            "cached_entries": len(self._cache),
        }
