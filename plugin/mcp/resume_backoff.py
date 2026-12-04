"""Pure read-only resume backoff decisions; no network, notifications or I/O.

The caller persists the returned state before sleeping and before another read.
An offline episode gets at most12 failed reads and the original monitor deadline;
neither a restart nor a brief successful read replenishes those limits. Unknown
submission/resource occupancy is deliberately outside this module and untouched.
"""
from __future__ import annotations

import email.utils
import errno
import http.client
import json
import math
import socket
import ssl
import urllib.error

SCHEMA = "resume-network-backoff/v1"
MAX_DELAY_SECONDS = 300.0
BASE_DELAY_SECONDS = 5.0
_RETRYABLE_HTTP = frozenset({408, 425, 500, 502, 503, 504})
_KINDS = frozenset({"waiting_network", "rate_limited", "needs_auth", "permanent_error", "online", "resume"})
_SAFE_REASONS = frozenset({"transient_transport", "http_retryable", "http_rate_limit", "http_auth",
                          "certificate", "dns", "response_decode", "unclassified", "online",
                          "clock_rollback", "deadline_expired", "attempt_budget_exhausted",
                          "retry_after_exceeds_cap", "retry_after_exceeds_budget", "insufficient_time",
                          "budget_already_paused"})


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(name + " must be a finite number")
    return float(value)


def _chain(error):
    pending, seen = [error], set()
    while pending and len(seen) < 32:
        item = pending.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        pending.extend(x for x in (getattr(item, "reason", None), item.__cause__, item.__context__)
                       if isinstance(x, BaseException))
        pending.extend(x for x in item.args if isinstance(x, BaseException))


def _retry_seconds(value, now):
    if value is None:
        return None
    try:
        seconds = float(value)
    except (ValueError, TypeError, OverflowError):
        if not isinstance(value, str) or now is None:
            return None
        try:
            parsed = email.utils.parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                return None
            seconds = parsed.timestamp() - _number(now, "now")
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def classify_error(error=None, *, http_status=None, retry_after=None, now=None):
    """Classify typed exceptions only; never infer failures from message text.

    The RPC adapter may pass verified HTTP metadata explicitly. Suppressed Python
    exception contexts still retain their original types in the same process;
    only message text or serialization cannot establish a recoverable failure.
    """
    chain = list(_chain(error))
    try:
        import requests.exceptions as request_errors
    except ImportError:
        request_errors = None
    adapter_kinds = []
    for item in chain:
        # The core adapter deliberately preserves only these controlled tags.
        # Arbitrary exception text and unrecognized tags remain unclassified.
        tag = getattr(item, "safe_error_kind", None)
        if tag in ("transient_transport", "certificate", "dns", "response_decode"):
            adapter_kinds.append(tag)
        supplied_status = getattr(item, "http_status", None)
        if http_status is None and type(supplied_status) is int:
            http_status = supplied_status
            if retry_after is None:
                retry_after = getattr(item, "retry_after", None)
    if http_status is None:
        for item in chain:
            if isinstance(item, urllib.error.HTTPError):
                http_status = item.code
                if retry_after is None and item.headers is not None:
                    retry_after = item.headers.get("Retry-After")
                break
            if request_errors is not None and isinstance(item, request_errors.HTTPError):
                response = item.response
                if response is not None:
                    http_status = response.status_code
                    if retry_after is None:
                        retry_after = response.headers.get("Retry-After")
                break
    status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
    result = {"kind": "permanent_error", "reason": "unclassified", "http_status": status,
              "retry_after_seconds": None}
    if http_status is not None and status is None:
        return result
    if "certificate" in adapter_kinds or any(isinstance(item, ssl.SSLCertVerificationError) for item in chain):
        return dict(result, reason="certificate")
    if "dns" in adapter_kinds or any(isinstance(item, socket.gaierror) for item in chain):
        return dict(result, reason="dns")
    if status in (401, 403):
        return dict(result, kind="needs_auth", reason="http_auth")
    if status == 429:
        return dict(result, kind="rate_limited", reason="http_rate_limit",
                    retry_after_seconds=_retry_seconds(retry_after, now))
    if status in _RETRYABLE_HTTP:
        return dict(result, kind="waiting_network", reason="http_retryable")
    if status is not None and status >= 400:
        return result
    if "response_decode" in adapter_kinds:
        return dict(result, reason="response_decode")
    if "transient_transport" in adapter_kinds:
        return dict(result, kind="waiting_network", reason="transient_transport")
    # A genuine decoder failure must not inherit a stale network context. A
    # plain redacted ValueError, however, can wrap a real typed transport error.
    if any(isinstance(item, json.JSONDecodeError)
           or (request_errors is not None and isinstance(item, request_errors.JSONDecodeError))
           for item in chain):
        return dict(result, reason="response_decode")
    network_errnos = {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.ECONNABORTED}
    transient_types = (TimeoutError, ConnectionResetError, ConnectionRefusedError,
                       ConnectionAbortedError, BrokenPipeError,
                       http.client.RemoteDisconnected, http.client.IncompleteRead, ssl.SSLEOFError)
    if any(isinstance(item, transient_types)
           or (request_errors is not None and isinstance(item, request_errors.Timeout))
           or (isinstance(item, OSError) and item.errno in network_errnos) for item in chain):
        return dict(result, kind="waiting_network", reason="transient_transport")
    if error is None and (status is None or status < 400):
        return dict(result, kind="online", reason="online")
    return result


def advance(state, event, *, now, wall_deadline, max_attempts=12, jitter=0.5):
    """Return the next persistable decision without performing any action.

    ``event`` is classify_error's result, or ``{'kind':'resume'}`` for a restart/
    timer tick, or ``{'kind':'online'}`` after an independently successful read.
    ``jitter`` is a caller-supplied draw in[0,1]; it cannot lower Retry-After.
    Quiet pause is terminal for this budget, requiring an explicitly new task.
    """
    now, requested_deadline = _number(now, "now"), _number(wall_deadline, "wall_deadline")
    jitter = _number(jitter, "jitter")
    if not 0 <= jitter <= 1 or type(max_attempts) is not int or not 1 <= max_attempts <= 12:
        raise ValueError("Invalid jitter or attempt budget")
    if state is None:
        state = {}
    if not isinstance(state, dict) or (state and state.get("schema") != SCHEMA):
        raise ValueError("Invalid persisted network state")
    if not isinstance(event, dict) or event.get("kind") not in _KINDS:
        raise ValueError("Invalid normalized read event")
    old_deadline = _number(state.get("wall_deadline", requested_deadline), "saved deadline")
    deadline = min(requested_deadline, old_deadline)
    attempts = state.get("attempts", 0)
    prior_limit = state.get("max_attempts", max_attempts)
    if (type(attempts) is not int or not 0 <= attempts <= 100000 or type(prior_limit) is not int
            or not 1 <= prior_limit <= 12):
        raise ValueError("Invalid persisted attempt budget")
    limit = min(max_attempts, prior_limit)
    high_water = _number(state.get("high_water_at", now), "saved high-water clock")
    next_retry = state.get("next_retry_at")
    if next_retry is not None:
        next_retry = _number(next_retry, "saved next retry")
    result = {"schema": SCHEMA, "status": state.get("status", "ready"), "attempts": attempts,
              "max_attempts": limit, "wall_deadline": deadline, "high_water_at": max(now, high_water),
              "next_retry_at": next_retry,
              "reason": state.get("reason") if state.get("reason") in _SAFE_REASONS else None,
              "http_status": state.get("http_status") if type(state.get("http_status")) is int else None}

    def pause(reason):
        return dict(result, status="quiet_paused", reason=reason, next_retry_at=None)

    if state.get("status") == "quiet_paused":
        return pause(result["reason"] or "budget_already_paused")
    if now < high_water:
        return pause("clock_rollback")
    if now >= deadline:
        return pause("deadline_expired")
    if attempts >= limit:
        return pause("attempt_budget_exhausted")
    kind = event["kind"]
    if kind == "resume":
        if state.get("status") in ("needs_auth", "permanent_error"):
            return result
        result["status"] = "waiting_network" if next_retry is not None and now < next_retry else "ready"
        return result
    result["http_status"] = event.get("http_status") if type(event.get("http_status")) is int else None
    result["reason"] = event.get("reason") if event.get("reason") in _SAFE_REASONS else None
    if kind == "online":
        return dict(result, status="ready", next_retry_at=None, reason="online")
    if kind in ("needs_auth", "permanent_error"):
        return dict(result, status=kind, next_retry_at=None)
    result["attempts"] = attempts + 1
    if result["attempts"] >= limit:
        return pause("attempt_budget_exhausted")
    delay = min(MAX_DELAY_SECONDS, max(BASE_DELAY_SECONDS,
                BASE_DELAY_SECONDS * (2 ** min(attempts, 20)) * (0.8 + 0.4 * jitter)))
    if kind == "rate_limited":
        retry_after = event.get("retry_after_seconds")
        if retry_after is not None:
            retry_after = _number(retry_after, "Retry-After")
            if retry_after < 0:
                raise ValueError("Retry-After must be nonnegative")
            if retry_after > MAX_DELAY_SECONDS:
                return pause("retry_after_exceeds_cap")
            delay = max(delay, retry_after)
    if now + delay >= deadline:
        return pause("retry_after_exceeds_budget" if kind == "rate_limited" else "insufficient_time")
    # A repeated error or restart must never bring an existing retry forward.
    scheduled = max(now + delay, next_retry or now)
    if scheduled >= deadline:
        return pause("insufficient_time")
    return dict(result, status="waiting_network", next_retry_at=scheduled)
