"""
Zone 7 · Live Metrics & Cost Tracker.
p50 / p95 turn latency, cache hits, safety re-deliveries, human interventions, ₹ per transaction, and the
cost-efficiency metrics that prove savings don't cost accuracy: tool calls per job, turns per job,
agent speech seconds per job, grounding violations and tagged failures.
"""
from collections import Counter, deque
import math
from typing import Any

from agent import config


class MetricsTracker:
    def __init__(self):
        self.turn_latencies_ms: deque[float] = deque(maxlen=1000)
        self.entity_resolutions_ok = 0
        self.entity_resolutions_total = 0
        self.safety_redeliveries = 0
        self.human_interventions = 0
        self.completed_transactions = 0
        self.audio_in_seconds = 0.0
        self.audio_out_seconds = 0.0
        self.agent_speech_sec = 0.0          # simulator estimate; live mode uses audio_out_seconds
        self.tool_calls = 0                  # agent / model tool round trips
        self.turns = 0
        self.dedup_hits = 0
        self.loop_stops = 0
        self.grounding_violations = 0
        self.failures: Counter[str] = Counter()

    def record_turn_latency(self, ms: float) -> None:
        self.turn_latencies_ms.append(round(ms, 1))

    def record_entity_attempt(self, resolved: bool) -> None:
        self.entity_resolutions_total += 1
        if resolved:
            self.entity_resolutions_ok += 1

    def record_audio_usage(self, in_sec: float = 0.0, out_sec: float = 0.0) -> None:
        self.audio_in_seconds += in_sec
        self.audio_out_seconds += out_sec

    def record_tool_call(self) -> None:
        self.tool_calls += 1

    def record_turn(self) -> None:
        self.turns += 1

    def record_failure(self, kind: str) -> None:
        self.failures[kind] += 1

    @staticmethod
    def _percentile(values: Any, pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
        return round(ordered[idx], 1)

    def snapshot(self, prefetch_stats: dict[str, Any]) -> dict[str, Any]:
        in_min = max(self.audio_in_seconds / 60.0, 0.0)
        out_min = max(self.audio_out_seconds / 60.0, 0.0)
        usd_total = (in_min * config.AUDIO_IN_USD_PER_MIN) + (out_min * config.AUDIO_OUT_USD_PER_MIN)
        inr_total = usd_total * config.USD_TO_INR

        # Reference 2-min transaction cost when session just started
        ref_2min_inr = round(((2 * config.AUDIO_IN_USD_PER_MIN) + (1 * config.AUDIO_OUT_USD_PER_MIN)) * config.USD_TO_INR, 2)
        jobs = max(1, self.completed_transactions)
        cost_per_tx = round(inr_total / jobs, 2) if inr_total > 0 else ref_2min_inr
        speech = self.audio_out_seconds or self.agent_speech_sec

        ent_acc = (
            round((self.entity_resolutions_ok / self.entity_resolutions_total) * 100, 1)
            if self.entity_resolutions_total
            else 100.0
        )

        return {
            "p50_latency_ms": self._percentile(self.turn_latencies_ms, 50),
            "p95_latency_ms": self._percentile(self.turn_latencies_ms, 95),
            "last_latency_ms": self.turn_latencies_ms[-1] if self.turn_latencies_ms else 0.0,
            "turns_count": len(self.turn_latencies_ms),
            "entity_accuracy_pct": ent_acc,
            "safety_redeliveries": self.safety_redeliveries,
            "human_interventions": self.human_interventions,
            "completed_transactions": self.completed_transactions,
            "estimated_inr_per_tx": cost_per_tx,
            "session_cost_inr": round(inr_total, 2),
            "tool_calls_per_job": round(self.tool_calls / jobs, 1),
            "turns_per_job": round(self.turns / jobs, 1),
            "agent_speech_sec_per_job": round(speech / jobs, 1),
            "agent_speech_is_estimate": self.audio_out_seconds == 0,
            "dedup_hits": self.dedup_hits,
            "loop_stops": self.loop_stops,
            "grounding_violations": self.grounding_violations,
            "failures": dict(self.failures),
            "prefetch": prefetch_stats,
        }
