# apps/flows/tasks.py
#
# Background tasks for the flows app. Currently: notify the account owner when
# one of their agents captures a new lead.

import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name="apps.flows.tasks.notify_new_lead", max_retries=0, ignore_result=True)
def notify_new_lead(lead_id):
    """
    Email the account owner that a new lead was captured. Best-effort — this
    must never raise into the capture path, so everything is swallowed + logged.
    Respects the owner's `notif_new_leads` preference.
    """
    try:
        from django.conf import settings

        from apps.flows.models import LeadCapture
        from apps.users.services.email import send_new_lead_notification

        lead = (
            LeadCapture.objects
            .select_related("chatbot", "chatbot__user")
            .filter(id=lead_id)
            .first()
        )
        if lead is None:
            logger.warning("notify_new_lead: lead %s not found", lead_id)
            return

        owner = lead.chatbot.user
        if owner is None or not getattr(owner, "email", ""):
            return
        if not getattr(owner, "notif_new_leads", True):
            return

        full_name = (
            (owner.get_full_name() if hasattr(owner, "get_full_name") else "")
            or getattr(owner, "full_name", "")
            or getattr(owner, "first_name", "")
            or ""
        )
        source_label = dict(LeadCapture.SOURCE_CHOICES).get(
            lead.source, lead.source or "Website widget"
        )
        leads_url = settings.FRONTEND_URL.rstrip("/") + "/leads"
        notes = (lead.data or {}).get("notes", "") if isinstance(lead.data, dict) else ""

        send_new_lead_notification(
            email=owner.email,
            full_name=full_name,
            lead_name=lead.name,
            lead_email=lead.email,
            lead_phone=lead.phone,
            source_label=source_label,
            agent_name=lead.chatbot.name,
            notes=notes,
            leads_url=leads_url,
        )
    except Exception:
        logger.warning("notify_new_lead failed for %s", lead_id, exc_info=True)
