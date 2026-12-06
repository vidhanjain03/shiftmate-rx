"""
Zone 7 · Observability: structured JSON logs, trace context and timed spans.

Every log line carries the trace context of the request that caused it:
    session_id -> turn_id -> trace_id -> tool_call_id
so one spoken request can be followed from audio to Gemini tool call to policy decision to inventory commit.
Logs go to stdout and to logs/shiftmate.jsonl (rotating). Failures are tagged with a fixed taxonomy so they can
be counted, alerted on and replayed.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
from logging.handlers import RotatingFileHandler
import time
import traceback
import uuid
from typing import Any, Iterator

from agent import config

cv_session: ContextVar[str | None] = ContextVar("session_id", default=None)
cv_turn: ContextVar[int | None] = ContextVar("turn_id", default=None)
cv_trace: ContextVar[str | None] = ContextVar("trace_id", default=None)
cv_tool_call: ContextVar[str | None] = ContextVar("tool_call_id", default=None)

# Failure taxonomy (counted in metrics, written to the event store, shown on the dashboard)
SESSION_DROP = "SESSION_DROP"              # Gemini Live connection closed / goAway / 1011 / 1008
MODEL_FALLBACK = "MODEL_FALLBACK"          # switched 3.8 -> 3.1, or Live -> deterministic simulator voice
SILENT_TURN = "SILENT_TURN"                # transcript arrived without audio
WATCHDOG_FALLBACK = "WATCHDOG_FALLBACK"    # no agent audio in time; orchestrator spoke a template reply
LOOP_GUARD = "LOOP_GUARD"                  # duplicate call, no-progress stop, or circuit breaker
TOOL_ERROR = "TOOL_ERROR"
TOOL_TIMEOUT = "TOOL_TIMEOUT"
INVALID_TOOL_ARGS = "INVALID_TOOL_ARGS"
STEP_NOT_ALLOWED = "STEP_NOT_ALLOWED"
STT_UNAVAILABLE = "STT_UNAVAILABLE"        # second listener configured but unreachable -> strict read-back
STT_DISAGREE = "STT_DISAGREE"
STORE_UNAVAILABLE = "STORE_UNAVAILABLE"    # inventory system down; write queued in the outbox
OUTBOX_GAVE_UP = "OUTBOX_GAVE_UP"
COMMIT_FAILED = "COMMIT_FAILED"
APPROVAL_TIMEOUT = "APPROVAL_TIMEOUT"
GROUNDING_VIOLATION = "GROUNDING_VIOLATION"
AUTH_DENIED = "AUTH_DENIED"
ALERT_DELIVERY_FAILED = "ALERT_DELIVERY_FAILED"
STORE_ERROR = "STORE_ERROR"

logger = logging.getLogger("shiftmate")
_EXPECTED_TRANSIENT = {"PharmacyUnavailable", "TimeoutError"}
_configured = False


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "event": record.getMessage(),
            "session_id": cv_session.get(),
            "turn_id": cv_turn.get(),
            "trace_id": cv_trace.get(),
            "tool_call_id": cv_tool_call.get(),
        }
        fields = getattr(record, "fields", None)
        if fields:
            payload.update(fields)
        if record.exc_info:
            payload["exception"] = "".join(traceback.format_exception(*record.exc_info))[-2000:]
        return json.dumps({k: v for k, v in payload.items() if v is not None}, default=str, ensure_ascii=False)


def setup_logging(to_file: bool | None = None) -> None:
    """Idempotent. Called by main.py at startup; evals call it with to_file=False."""
    global _configured
    if _configured:
        return
    _configured = True
    logger.setLevel(getattr(logging, config.LOG_LEVEL, logging.INFO))
    logger.propagate = False
    fmt = _JsonFormatter()
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    logger.addHandler(stream)
    if config.LOG_TO_FILE if to_file is None else to_file:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(config.LOG_DIR / "shiftmate.jsonl", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)


def log(event: str, level: str = "info", exc_info: bool = False, **fields: Any) -> None:
    logger.log(getattr(logging, level.upper(), logging.INFO), event, exc_info=exc_info, extra={"fields": fields})


def bind(session_id: str | None = None, turn_id: int | None = None, trace_id: str | None = None) -> None:
    if session_id is not None:
        cv_session.set(session_id)
    if turn_id is not None:
        cv_turn.set(turn_id)
    if trace_id is not None:
        cv_trace.set(trace_id)


def new_trace_id() -> str:
    return uuid.uuid4().hex[:16]


def context() -> dict[str, Any]:
    return {
        "session_id": cv_session.get(),
        "turn_id": cv_turn.get(),
        "trace_id": cv_trace.get(),
        "tool_call_id": cv_tool_call.get(),
    }


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[dict[str, Any]]:
    """Timed span. Logs one line on exit with duration and status; exceptions are logged and re-raised."""
    t0 = time.perf_counter()
    rec: dict[str, Any] = {"status": "ok"}
    try:
        yield rec
    except Exception as exc:
        # Transient, handled failures (inventory outage, timeouts) are warnings without a stack trace; anything else is an error
        expected = type(exc).__name__ in _EXPECTED_TRANSIENT
        rec["status"] = "transient" if expected else "error"
        log(f"span.{name}", level="warning" if expected else "error", exc_info=not expected,
            duration_ms=round((time.perf_counter() - t0) * 1000, 1), error=f"{type(exc).__name__}: {exc}", **attrs)
        raise
    else:
        log(f"span.{name}", duration_ms=round((time.perf_counter() - t0) * 1000, 1), **{**attrs, **rec})
