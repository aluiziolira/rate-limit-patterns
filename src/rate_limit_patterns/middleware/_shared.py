"""Shared types and event emission for the middleware integrations."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Literal

from rate_limit_patterns.exceptions import RateLimitBackendUnavailableError
from rate_limit_patterns.models import AlgorithmType, RateLimitEvent, RateLimitResult

FailureMode = Literal["fail_closed", "fail_open"]
EventHookFailure = Literal["raise", "log"]

logger = logging.getLogger(__name__)


def emit_rate_limit_event(
    hook: Callable[[RateLimitEvent], None] | None,
    failure_policy: EventHookFailure,
    *,
    algorithm: AlgorithmType,
    result: RateLimitResult,
    backend_type: str,
    latency_ms: float,
) -> None:
    """Invoke the hook for a check event, honoring the configured failure policy."""
    if hook is None:
        return
    event = RateLimitEvent(
        algorithm=algorithm,
        allowed=result.allowed,
        remaining=result.remaining,
        retry_after=result.retry_after,
        backend_type=backend_type,
        latency_ms=latency_ms,
    )
    _deliver_event(hook, event, failure_policy)


def emit_backend_unavailable_event(
    hook: Callable[[RateLimitEvent], None] | None,
    *,
    algorithm: AlgorithmType,
    backend_type: str,
    latency_ms: float,
    failure_mode: FailureMode,
    error: RateLimitBackendUnavailableError,
) -> None:
    """Invoke the hook for an outage event; hook failures are logged and ignored."""
    if hook is None:
        return
    event = RateLimitEvent(
        algorithm=algorithm,
        allowed=failure_mode == "fail_open",
        remaining=0,
        retry_after=None,
        backend_type=backend_type,
        latency_ms=latency_ms,
        kind="backend_unavailable",
        failure_mode=failure_mode,
        exception_type=type(error).__name__,
    )
    _deliver_event(hook, event, "log")


def _deliver_event(
    hook: Callable[[RateLimitEvent], None],
    event: RateLimitEvent,
    failure_policy: EventHookFailure,
) -> None:
    """Deliver an event, applying the configured callback failure policy."""
    if failure_policy == "raise":
        hook(event)
        return
    try:
        hook(event)
    except Exception as exc:
        if event.kind == "backend_unavailable":
            logger.error(
                "Rate limit event hook failed during backend outage: %s",
                type(exc).__name__,
            )
        else:
            logger.exception("Rate limit event hook failed")
