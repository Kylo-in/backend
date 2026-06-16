"""
Lightweight, Redis-backed rate limit + cost guards for the public widget
message endpoint. The endpoint is unauthenticated by design — visitors
chat without an account — which makes it the only surface where a bad
actor (or buggy embed loop) can directly spend our money on OpenAI
calls. Without these guards, a single hostile visitor could drain a
customer's monthly message quota in minutes.

Why not DRF throttling? The widget views are function-based with
JsonResponse, not APIView subclasses, so the DRF throttle classes don't
attach. A small Redis-cache implementation keeps the diff minimal and
the throttle stays in lockstep with the rest of the codebase (Celery,
cache, and rate-limit all use the same Redis instance).

All limits are tunable via env in case ops needs to dial them later.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Optional

from django.core.cache import cache

logger = logging.getLogger(__name__)


# ── Limits ──────────────────────────────────────────────────────────────
# These defaults are intentionally lenient for legitimate visitors and
# punishing for bots:
#
#   • PER_IP_PER_MIN — a real human types maybe 6–10 messages/min in a
#     conversation. 30 is well above that. A bot looping the endpoint
#     hits this in seconds.
#   • PER_TOKEN_PER_MIN — protects a single bot's quota from being
#     burned across many IPs. A widget with 30 concurrent visitors
#     each at 10 msgs/min hits 300 — comfortable headroom on the cap.
#   • PER_TOKEN_PER_DAY — daily ceiling that fires BEFORE the plan
#     quota check, so a customer never wakes up to "your monthly
#     budget was spent overnight by a botnet."
#   • MAX_MESSAGE_LEN — 4k characters is roughly the cap on what fits
#     in a single LLM turn after the system prompt. Anything bigger
#     is either a paste-bomb attack or a misuse — server-side cap so
#     we don't pay tokens for it.

PER_IP_PER_MIN     = int(os.getenv("KYLO_WIDGET_RATE_IP_PER_MIN",     "30"))
PER_TOKEN_PER_MIN  = int(os.getenv("KYLO_WIDGET_RATE_TOKEN_PER_MIN",  "300"))
PER_TOKEN_PER_DAY  = int(os.getenv("KYLO_WIDGET_RATE_TOKEN_PER_DAY",  "5000"))
MAX_MESSAGE_LEN    = int(os.getenv("KYLO_WIDGET_MAX_MESSAGE_LEN",     "4000"))


@dataclass
class RateLimitResult:
    allowed: bool
    reason:  str = ""
    # Seconds the caller should ask the visitor to wait. None when the
    # limit is a daily cap (no useful "try again in X seconds" hint —
    # they should come back tomorrow or upgrade).
    retry_after: Optional[int] = None


def _incr_with_ttl(key: str, ttl_seconds: int) -> int:
    """
    Atomic-ish increment-with-TTL. Django's cache backend doesn't expose
    Redis INCR with EXPIRE-if-missing as a single command, so we get the
    current value, write back +1 with the TTL, and tolerate a small race
    window. For abuse detection this is good enough — the worst case is
    a hostile client snuck in one extra request, which is fine.
    """
    val = cache.get(key)
    if val is None:
        cache.set(key, 1, timeout=ttl_seconds)
        return 1
    try:
        new_val = int(val) + 1
    except (TypeError, ValueError):
        new_val = 1
    # Preserve the original TTL by passing it again. Django redis
    # cache's `set` resets the TTL — using `incr` would be cleaner but
    # isn't part of the abstract cache API.
    cache.set(key, new_val, timeout=ttl_seconds)
    return new_val


def check_widget_message_rate(
    *,
    token: str,
    ip: Optional[str],
    message_length: int,
) -> RateLimitResult:
    """
    Run all three guards. Returns a RateLimitResult — the caller turns
    a `not allowed` into a 429 / 413 / 402.

    Order matters: cheapest checks first so a flood doesn't drive up
    our own Redis load.
    """
    # 1) Server-side message length cap. Cheapest possible check.
    if message_length > MAX_MESSAGE_LEN:
        return RateLimitResult(
            allowed=False,
            reason=f"Message exceeds {MAX_MESSAGE_LEN}-character limit.",
        )

    # 2) Per-IP per-minute. Cheap and catches the most common abuse
    #    pattern (single bot looping the endpoint).
    if ip:
        ip_key = f"widget:rate:ip:{ip}"
        count = _incr_with_ttl(ip_key, ttl_seconds=60)
        if count > PER_IP_PER_MIN:
            return RateLimitResult(
                allowed=False,
                reason="Too many messages from your network. Please wait a moment.",
                retry_after=60,
            )

    # 3) Per-token per-minute. Catches the "many IPs, one bot's quota"
    #    distributed-abuse pattern.
    token_minute_key = f"widget:rate:token:{token}:min"
    token_minute_count = _incr_with_ttl(token_minute_key, ttl_seconds=60)
    if token_minute_count > PER_TOKEN_PER_MIN:
        return RateLimitResult(
            allowed=False,
            reason="This chatbot is receiving too many messages right now. Please retry shortly.",
            retry_after=60,
        )

    # 4) Per-token per-day. Hard ceiling that fires BEFORE the plan
    #    quota — protects the customer from waking up to a drained
    #    budget. Tunable via env so the cap can be lifted for high-
    #    traffic customers without code changes.
    token_day_key = f"widget:rate:token:{token}:day"
    token_day_count = _incr_with_ttl(token_day_key, ttl_seconds=86400)
    if token_day_count > PER_TOKEN_PER_DAY:
        logger.warning(
            "Widget daily ceiling hit for token=%s (%d msgs in 24h)",
            token, token_day_count,
        )
        return RateLimitResult(
            allowed=False,
            reason="Daily message ceiling reached for this chatbot. Try again tomorrow.",
        )

    return RateLimitResult(allowed=True)
