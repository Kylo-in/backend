# apps/billing/managers.py
#
# Custom QuerySets + Managers for billing-domain models.

from __future__ import annotations
from django.db import models
from django.utils import timezone


# ── Subscription ──────────────────────────────────────────────────────────────

class SubscriptionQuerySet(models.QuerySet):
    def active(self):
        return self.filter(status__in=["trial", "active", "paused"])

    def expired(self):
        return self.filter(status__in=["expired", "cancelled", "halted"])

    def trials(self):
        return self.filter(status="trial")

    def for_user(self, user):
        return self.filter(user=user)


SubscriptionManager = models.Manager.from_queryset(SubscriptionQuerySet)


# ── UsageTracker ──────────────────────────────────────────────────────────────

class UsageTrackerQuerySet(models.QuerySet):
    # Note: there is no `period_end` column on UsageTracker — billing periods
    # are bounded by the Subscription row, not the tracker. Any "is this row
    # in the current period?" check needs to join Subscription. Keeping this
    # QuerySet minimal until a real callsite shows up.
    def for_user(self, user):
        return self.filter(user=user)


UsageTrackerManager = models.Manager.from_queryset(UsageTrackerQuerySet)
