# apps/analytics/tasks.py
#
# Nightly rollup + on-demand backfill for analytics.
#
# Signals keep `DailyStats` warm in near-real-time, but signals can be missed
# (worker restart, race, code path that bypasses signals, etc.). This task
# RECOMPUTES the row for the given date from the underlying Conversation +
# Message tables, so the dashboard always converges to truth within 24 h.

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import Avg, Count, F, Max, Min, Q
from django.utils import timezone

from apps.analytics.models import ConversationEvent, DailyStats
from apps.chatbots.models import Chatbot, Conversation, Message

logger = logging.getLogger(__name__)


# ── parsing helpers ──────────────────────────────────────────────────────────

def _parse_date(value) -> date:
    if value is None:
        return (timezone.localdate() - timedelta(days=1))
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    return datetime.strptime(str(value), "%Y-%m-%d").date()


def _avg_response_time_seconds_for(chatbot: Chatbot, day: date) -> float | None:
    """
    Avg seconds between an end-user message and the next assistant reply
    within the same conversation, for messages created on `day`.
    """
    # Pull user messages on the day with their next assistant reply timestamp.
    user_msgs = (
        Message.objects
        .filter(
            conversation__chatbot=chatbot,
            role=Message.ROLE_USER,
            created_at__date=day,
        )
        .values("conversation_id", "created_at")
    )
    if not user_msgs:
        return None

    deltas: list[float] = []
    for um in user_msgs:
        reply = (
            Message.objects
            .filter(
                conversation_id=um["conversation_id"],
                role=Message.ROLE_ASSISTANT,
                created_at__gt=um["created_at"],
            )
            .order_by("created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        if reply:
            deltas.append((reply - um["created_at"]).total_seconds())

    if not deltas:
        return None
    return round(sum(deltas) / len(deltas), 2)


# ── core: recompute one (user, chatbot, day) row ─────────────────────────────

def _recompute_one(chatbot: Chatbot, day: date) -> DailyStats:
    """Recompute DailyStats for a single (user, chatbot, day) tuple."""
    owner = chatbot.user

    # Conversations that received at least one message on `day`.
    convs_with_msgs = (
        Conversation.objects
        .filter(chatbot=chatbot, messages__created_at__date=day)
        .exclude(source=Conversation.SOURCE_DASHBOARD)
        .distinct()
    )

    total_conversations = convs_with_msgs.count()
    resolved            = convs_with_msgs.filter(is_active=False).count()
    # Escalation isn't modeled yet — keep the slot at 0 so the UI doesn't break.
    escalated           = 0
    total_messages      = (
        Message.objects
        .filter(conversation__chatbot=chatbot, created_at__date=day)
        .exclude(conversation__source=Conversation.SOURCE_DASHBOARD)
        .count()
    )
    avg_rt = _avg_response_time_seconds_for(chatbot, day)

    stats, _ = DailyStats.objects.update_or_create(
        user=owner, chatbot=chatbot, date=day,
        defaults={
            "total_conversations":  total_conversations,
            "resolved":             resolved,
            "escalated":            escalated,
            "total_messages":       total_messages,
            "avg_response_time_s":  avg_rt,
        },
    )
    return stats


# ── public tasks ──────────────────────────────────────────────────────────────

@shared_task(name="apps.analytics.tasks.recompute_daily_stats")
def recompute_daily_stats(day: str | None = None) -> dict:
    """
    Recompute DailyStats for every chatbot for `day` (default: yesterday).
    Idempotent. Safe to run multiple times.
    """
    target = _parse_date(day)
    count  = 0
    with transaction.atomic():
        for chatbot in Chatbot.objects.all().only("id", "user_id"):
            _recompute_one(chatbot, target)
            count += 1

    logger.info("recompute_daily_stats: %s bots recomputed for %s", count, target)
    return {"date": str(target), "chatbots": count}


@shared_task(name="apps.analytics.tasks.recompute_range")
def recompute_range(start: str, end: str | None = None) -> dict:
    """
    Recompute DailyStats for every day in [start, end] inclusive.
    Use for backfills after schema/logic changes.
    """
    start_d = _parse_date(start)
    end_d   = _parse_date(end) if end else timezone.localdate()
    if end_d < start_d:
        start_d, end_d = end_d, start_d

    days = 0
    current = start_d
    while current <= end_d:
        recompute_daily_stats(str(current))
        current += timedelta(days=1)
        days += 1

    return {"start": str(start_d), "end": str(end_d), "days": days}


# ── housekeeping: trim very old per-conversation events ──────────────────────

@shared_task(name="apps.analytics.tasks.prune_old_events")
def prune_old_events(keep_days: int = 180) -> dict:
    """Drop ConversationEvent rows older than `keep_days` (DailyStats stays)."""
    cutoff = timezone.localdate() - timedelta(days=keep_days)
    deleted, _ = ConversationEvent.objects.filter(date__lt=cutoff).delete()
    logger.info("prune_old_events: deleted %s events older than %s", deleted, cutoff)
    return {"cutoff": str(cutoff), "deleted": deleted}


# ── weekly digest email ──────────────────────────────────────────────────────
#
# Scheduled by celerybeat (see settings/base.py CELERY_BEAT_SCHEDULE).
# Iterates every user with notif_weekly_digest=True and an active account,
# computes their last-7-days KPIs from DailyStats, and sends the digest mail.
# Users with zero conversations in the period are skipped (no flat-zero noise).

@shared_task(name="apps.analytics.tasks.send_weekly_digests")
def send_weekly_digests(force_send: bool = False) -> dict:
    """
    Send the weekly performance digest to opted-in users.

    Parameters
    ----------
    force_send : bool
        If True, send the email even when the user had zero activity. Default
        False — useful for manual runs (testing/preview) but never the
        production behaviour.
    """
    # Import here to keep Celery startup cheap and avoid circular imports.
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from apps.users.services.email import send_weekly_digest_email

    User = get_user_model()

    today = timezone.localdate()
    since = today - timedelta(days=7)

    eligible = User.objects.filter(
        is_active=True,
        is_email_verified=True,
        notif_weekly_digest=True,
    )

    if hasattr(User, "is_deleted"):
        eligible = eligible.filter(is_deleted=False)

    sent = 0
    skipped = 0
    failed = 0

    for user in eligible.only("id", "email", "full_name"):
        try:
            stats = _digest_stats_for_user(user.id, since, today)

            # Skip flat-zero weeks unless caller forced. Users who opted in
            # but have no data yet shouldn't be emailed nothing.
            if not force_send and stats["total_conversations"] == 0:
                skipped += 1
                continue

            stats["period_label"] = "last 7 days"
            dashboard_url = (
                getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
                + "/chatbots"
            )

            send_weekly_digest_email(
                email=user.email,
                full_name=user.full_name or "",
                stats=stats,
                dashboard_url=dashboard_url,
            )
            sent += 1
        except Exception:
            # One user's failure must not stop the run.
            logger.exception("weekly digest failed for user %s", user.id)
            failed += 1

    logger.info(
        "send_weekly_digests done: sent=%s skipped=%s failed=%s",
        sent, skipped, failed,
    )
    return {"sent": sent, "skipped": skipped, "failed": failed}


def _digest_stats_for_user(user_id, since, today) -> dict:
    """
    Aggregate last-7-days KPIs for one user. Inputs are dates (inclusive of
    `since`, exclusive of `today` — same convention as the dashboard).
    """
    from apps.chatbots.models import Conversation

    # KPIs from the pre-aggregated DailyStats — matches the dashboard.
    agg = (
        DailyStats.objects
        .filter(user_id=user_id, date__gte=since, date__lt=today)
        .aggregate(
            total=Count("id"),  # placeholder; replaced below
        )
    )

    from django.db.models import Sum
    agg = (
        DailyStats.objects
        .filter(user_id=user_id, date__gte=since, date__lt=today)
        .aggregate(
            total_conversations=Sum("total_conversations"),
            total_messages=Sum("total_messages"),
            resolved=Sum("resolved"),
        )
    )

    # Busiest bot — by total_conversations across the period.
    top = (
        DailyStats.objects
        .filter(user_id=user_id, date__gte=since, date__lt=today)
        .values("chatbot_id", "chatbot__name")
        .annotate(c=Sum("total_conversations"))
        .order_by("-c")
        .first()
    )

    # Flagged-for-human count (read straight from Conversations for accuracy —
    # this isn't pre-aggregated and won't drift).
    flagged_count = (
        Conversation.objects
        .filter(
            chatbot__user_id=user_id,
            needs_human=True,
            handoff_at__date__gte=since,
            handoff_at__date__lt=today,
        )
        .count()
    )

    return {
        "total_conversations": agg["total_conversations"] or 0,
        "total_messages":      agg["total_messages"] or 0,
        "resolved":            agg["resolved"] or 0,
        "escalated":           0,  # not modelled yet
        "flagged_count":       flagged_count,
        "top_bot_name":        (top or {}).get("chatbot__name"),
        "top_bot_count":       (top or {}).get("c") or 0,
    }
