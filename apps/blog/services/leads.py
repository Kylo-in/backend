# apps/blog/services/leads.py
#
# Single choke-point for turning a blog newsletter signup into a lead. Today it
# stores the NewsletterSubscriber (done by the serializer) and notifies the
# team; the CRM push is stubbed here so external-CRM sync can be wired in one
# place later without touching the view. Everything is best-effort — a signup
# must never fail because a downstream notification/sync failed.

import logging

logger = logging.getLogger(__name__)


def capture_subscriber(subscriber, request=None) -> None:
    """Post-signup side effects. Never raises."""
    try:
        _notify_team(subscriber)
    except Exception:
        logger.exception("blog: team notification failed for %s", subscriber.email)
    try:
        _sync_to_crm(subscriber)
    except Exception:
        logger.exception("blog: CRM sync failed for %s", subscriber.email)


def _notify_team(subscriber) -> None:
    """Best-effort email to the team. Uses the project's email helpers if
    present; silently skips if they're unavailable in this environment."""
    from django.conf import settings
    from django.core.mail import mail_admins

    subject = f"New blog subscriber: {subscriber.email}"
    body = (
        f"Email: {subscriber.email}\n"
        f"Name: {subscriber.name or '—'}\n"
        f"Source: {subscriber.source or '—'}\n"
    )
    # mail_admins is a no-op-safe wrapper when ADMINS is empty.
    if getattr(settings, "ADMINS", None):
        mail_admins(subject, body, fail_silently=True)


def _sync_to_crm(subscriber) -> None:
    """Placeholder for external-CRM sync (HubSpot/Salesforce via apps.crm).

    Intentionally a no-op for v1: the subscriber is already captured in our own
    table (the built-in lead list + CSV export in the admin). When the team
    wants automatic push, implement it here and flip `synced_to_crm`.
    """
    return
