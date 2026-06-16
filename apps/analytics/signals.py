# apps/analytics/signals.py
#
# Real-time analytics maintenance.
#
# Strategy: every time a Message lands, we incrementally bump the relevant
# `DailyStats` row (per user, per chatbot, per today). The nightly Celery beat
# task in `tasks.recompute_daily_stats` then RECOMPUTES the row from scratch
# so any signals missed during downtime / races are corrected.
#
# We also touch `Conversation.last_message_at` here because nothing else in
# the codebase keeps it fresh — without that, sidebar unread badges and the
# inbox sort order would be wrong.

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Avg, Count, F, Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from apps.analytics.models import ConversationEvent, DailyStats
from apps.chatbots.models import Conversation, Message

logger = logging.getLogger(__name__)


# ── helpers ───────────────────────────────────────────────────────────────────

def _conversation_status(conv: Conversation) -> str:
    """Derive an analytics status from the Conversation row."""
    if not conv.is_active:
        return ConversationEvent.Status.RESOLVED
    return ConversationEvent.Status.OPEN


def _owner_user(conv: Conversation):
    """The dashboard owner — needed because widget conversations have user=None."""
    return conv.user or conv.chatbot.user


# ── Message → DailyStats + ConversationEvent + Conversation.last_message_at ──

@receiver(post_save, sender=Message, dispatch_uid="analytics_message_post_save")
def on_message_saved(sender, instance: Message, created: bool, **kwargs):
    if not created:
        return

    try:
        conversation = instance.conversation
        # Dashboard "Test your bot" chats are not real traffic — keep them out
        # of analytics entirely.
        if conversation.source == Conversation.SOURCE_DASHBOARD:
            return
        chatbot      = conversation.chatbot
        owner        = _owner_user(conversation)
        if owner is None:
            return  # nothing to attribute the row to

        today = timezone.localdate()

        with transaction.atomic():
            # 1. Bump Conversation.last_message_at so the inbox sort + unread
            #    badge logic stays accurate.
            Conversation.objects.filter(pk=conversation.pk).update(
                last_message_at=instance.created_at,
            )

            # 2. Upsert the per-(user, chatbot, date) analytics row.
            event, ev_created = ConversationEvent.objects.get_or_create(
                user=owner, chatbot=chatbot, date=today,
                defaults={
                    "status":        _conversation_status(conversation),
                    "message_count": 1,
                },
            )
            if not ev_created:
                ConversationEvent.objects.filter(pk=event.pk).update(
                    message_count=F("message_count") + 1,
                    status=_conversation_status(conversation),
                )

            # 3. Incrementally bump the DailyStats counters. The nightly
            #    rollup task will recompute the row from truth, so any drift
            #    self-heals within 24 h.
            stats, _ = DailyStats.objects.get_or_create(
                user=owner, chatbot=chatbot, date=today,
            )
            updates = {"total_messages": F("total_messages") + 1}
            if _is_first_message_today(conversation, today):
                updates["total_conversations"] = F("total_conversations") + 1
            DailyStats.objects.filter(pk=stats.pk).update(**updates)

    except Exception:
        # Analytics must never break the user-facing write path.
        logger.exception("analytics signal failed for message %s", instance.pk)


def _is_first_message_today(conv: Conversation, today) -> bool:
    """True if `conv` was created today AND this is its first message."""
    return (
        conv.created_at.astimezone(timezone.get_current_timezone()).date() == today
        and conv.messages.count() == 1
    )


# ── Conversation status change → ConversationEvent.status ────────────────────

@receiver(post_save, sender=Conversation, dispatch_uid="analytics_conv_post_save")
def on_conversation_saved(sender, instance: Conversation, created: bool, **kwargs):
    """Keep ConversationEvent.status in sync when the conversation closes."""
    if created:
        return
    try:
        owner = _owner_user(instance)
        if owner is None:
            return

        today = timezone.localdate()
        new_status = _conversation_status(instance)

        # If the conversation closes, bump the resolved counter on today's
        # DailyStats too. Idempotent because the nightly rollup truth-fixes.
        if not instance.is_active:
            DailyStats.objects.filter(
                user=owner, chatbot=instance.chatbot, date=today,
            ).update(resolved=F("resolved") + 1)

        ConversationEvent.objects.filter(
            user=owner, chatbot=instance.chatbot, date=today,
        ).update(status=new_status)

    except Exception:
        logger.exception("analytics signal failed for conversation %s", instance.pk)
