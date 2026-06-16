# apps/analytics/models.py
#
# Analytics models — aggregated event data for the dashboard.
# Raw events are computed from chatbots/conversations/messages;
# these models cache the rolled-up numbers for fast retrieval.

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class ConversationEvent(models.Model):
    """
    One row per conversation — captures outcome and metadata for trend charts.
    Written by a post-save signal on Conversation.closed or by a daily Celery task.
    """

    class Status(models.TextChoices):
        OPEN      = "open",      _("Open")
        RESOLVED  = "resolved",  _("Resolved")
        ESCALATED = "escalated", _("Escalated")

    # ── Relations ─────────────────────────────────────────────────────────────
    user    = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="analytics_events",
    )
    chatbot = models.ForeignKey(
        "chatbots.Chatbot",
        on_delete=models.CASCADE,
        related_name="analytics_events",
        null=True, blank=True,
    )

    # ── Business fields ───────────────────────────────────────────────────────
    date            = models.DateField(db_index=True)
    status          = models.CharField(
        max_length=20, choices=Status.choices,
        default=Status.OPEN, db_index=True,
    )
    message_count   = models.PositiveIntegerField(default=0)
    response_time_s = models.FloatField(null=True, blank=True)   # avg seconds

    # ── Audit tail ────────────────────────────────────────────────────────────
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering            = ["-date", "-created_at"]
        verbose_name        = "Conversation Event"
        verbose_name_plural = "Conversation Events"
        indexes             = [models.Index(fields=["user", "date"])]
        unique_together     = [("user", "chatbot", "date")]

    def __str__(self) -> str:
        return f"{self.date} | {self.chatbot_id} | {self.status}"


class DailyStats(models.Model):
    """
    Pre-aggregated daily stats per user (and optionally per chatbot).
    Rebuilt nightly by a Celery task — never written from request handlers.
    """

    # ── Relations ─────────────────────────────────────────────────────────────
    user    = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="daily_stats",
    )
    chatbot = models.ForeignKey(
        "chatbots.Chatbot",
        on_delete=models.CASCADE,
        related_name="daily_stats",
        null=True, blank=True,
    )

    # ── Business fields ───────────────────────────────────────────────────────
    date               = models.DateField(db_index=True)
    total_conversations = models.PositiveIntegerField(default=0)
    resolved           = models.PositiveIntegerField(default=0)
    escalated          = models.PositiveIntegerField(default=0)
    total_messages     = models.PositiveIntegerField(default=0)
    avg_response_time_s = models.FloatField(null=True, blank=True)

    # ── Audit tail ────────────────────────────────────────────────────────────
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering            = ["-date"]
        verbose_name        = "Daily Stats"
        verbose_name_plural = "Daily Stats"
        unique_together     = [("user", "chatbot", "date")]
        indexes             = [models.Index(fields=["user", "date"])]

    def __str__(self) -> str:
        return f"{self.date} | user={self.user_id} | bot={self.chatbot_id}"
