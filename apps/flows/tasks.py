# apps/flows/tasks.py
#
# Background tasks for the flows app. Currently: notify the account owner when
# one of their agents captures a new lead.

import logging
import re

from celery import shared_task

logger = logging.getLogger(__name__)

# Pure consent/acknowledgement turns — they trigger the lead form but say
# nothing about WHAT the visitor wants, so the notification email skips past
# them to the real question.
_CONSENT_RE = re.compile(
    r"^(?:yes|yeah|yep|ya|sure|ok(?:ay)?|k|fine|alright|great|cool|done|"
    r"go\s+ahead|sounds\s+good|why\s+not|of\s+course|please|pls|yes\s+please|"
    r"yeah\s+sure|ok\s+sure|sure\s+thing|thanks?|thank\s+you|haan|ha|theek\s+hai)"
    r"[\s!.,]*$",
    re.IGNORECASE,
)


def _is_consent_only(text: str) -> bool:
    return bool(_CONSENT_RE.match((text or "").strip()))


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
        conversation_url = settings.FRONTEND_URL.rstrip("/") + "/conversations"
        notes = (lead.data or {}).get("notes", "") if isinstance(lead.data, dict) else ""

        # "Website widget — /treatments": append the page the visitor was on,
        # when the conversation captured a referrer. Internal/backend URLs
        # (widget preview, API routes) are the widget's own plumbing, not a
        # page the visitor browsed — never show those to the owner.
        conv = lead.conversation
        if conv is not None:
            ref = (conv.visitor_metadata or {}).get("referrer") or ""
            try:
                from urllib.parse import urlparse
                path = urlparse(str(ref)).path
                if path and path != "/" and not path.startswith("/api/"):
                    source_label = f"{source_label} — {path}"
            except Exception:
                pass

        # "Captured: Today, 3:14 PM" in the server's local timezone.
        from django.utils import timezone as djtz
        when = djtz.localtime(lead.last_seen_at or lead.created_at)
        today = djtz.localtime()
        if when.date() == today.date():
            day = "Today"
        elif (today.date() - when.date()).days == 1:
            day = "Yesterday"
        else:
            day = when.strftime("%b %d")
        captured_label = f"{day}, {when.strftime('%I:%M %p').lstrip('0')}"

        # "What they asked" — the visitor's last SUBSTANTIAL message before
        # the capture. Consent/acknowledgement turns ("sure", "yes please",
        # "ok") triggered the form but carry no signal for the owner — walk
        # back past them to the message with the actual question.
        asked_text = asked_meta = ""
        if conv is not None:
            try:
                for msg in conv.messages.filter(role="user").order_by("-created_at")[:8]:
                    content = (msg.content or "").strip()
                    if not content or _is_consent_only(content):
                        continue
                    asked_text = content
                    if len(asked_text) > 400:
                        asked_text = asked_text[:399].rstrip() + "…"
                    at = djtz.localtime(msg.created_at).strftime("%I:%M %p").lstrip("0")
                    asked_meta = f"{lead.name or 'Visitor'} · {at}"
                    break
            except Exception:
                logger.warning("notify_new_lead: could not load asked message",
                               exc_info=True)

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
            conversation_url=conversation_url,
            captured_label=captured_label,
            asked_text=asked_text,
            asked_meta=asked_meta,
            # Items the visitor explicitly ASKED about ("tell me more about
            # X") — the real interest signal. Only when they never asked
            # about anything specific does the email fall back to the items
            # they were shown while browsing.
            interests=(
                (lead.data or {}).get("catalog_asked")
                or (lead.data or {}).get("catalog_interests")
                or []
            ),
        )
    except Exception:
        logger.warning("notify_new_lead failed for %s", lead_id, exc_info=True)
