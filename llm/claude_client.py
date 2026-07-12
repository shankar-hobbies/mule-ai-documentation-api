import logging
import os
import threading
from contextvars import ContextVar

from langchain_anthropic import ChatAnthropic


def get_llm() -> ChatAnthropic:
    return ChatAnthropic(
        model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
        api_key=os.environ["ANTHROPIC_API_KEY"],
        streaming=True,
        timeout=900,
    )


class UsageTracker:
    """Accumulates token usage across every LLM call in one job.

    Lock-protected because the full pipeline runs raml_agent and
    code_reader_agent in parallel branches (separate threads).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_tokens = 0

    def add(self, usage: dict) -> None:
        with self._lock:
            self.input_tokens += usage.get("input_tokens", 0)
            self.output_tokens += usage.get("output_tokens", 0)
            self.total_tokens += usage.get("total_tokens", 0)


# Propagates from background_runners into pipeline threads/coroutines —
# langchain/langgraph copy contextvars into their executors.
_usage_tracker: ContextVar[UsageTracker | None] = ContextVar("llm_usage_tracker", default=None)


def start_usage_tracking() -> UsageTracker:
    """Create a fresh per-job tracker and activate it in the current context."""
    tracker = UsageTracker()
    _usage_tracker.set(tracker)
    return tracker


def log_llm_usage(logger: logging.Logger, response, label: str) -> None:
    usage = getattr(response, "usage_metadata", None) or {}
    logger.info(
        "LLM usage [%s] input_tokens=%d output_tokens=%d total_tokens=%d",
        label,
        usage.get("input_tokens", 0),
        usage.get("output_tokens", 0),
        usage.get("total_tokens", 0),
    )
    tracker = _usage_tracker.get()
    if tracker is not None:
        tracker.add(usage)
