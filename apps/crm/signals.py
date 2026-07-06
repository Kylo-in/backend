# apps/crm/signals.py
#
# Every lead capture event (create or upsert-merge) enqueues a CRM push,
# provided the account has an active connection and the capturing bot
# hasn't opted out (tool_config.capture_lead.push_to_crm === false).

import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(post_save, sender="flows.LeadCapture", dispatch_uid="crm_push_on_capture")
def enqueue_crm_push(sender, instance, **kwargs):
    lead = instance
    # Nothing useful to push without a contact handle.
    if not (lead.email or lead.phone):
        return

    try:
        tool_cfg = (lead.chatbot.tool_config or {}).get("capture_lead") or {}
        if tool_cfg.get("push_to_crm") is False:
            return
    except Exception:  # chatbot gone mid-flight — let the task no-op instead
        pass

    from .models import CrmConnection
    if not CrmConnection.objects.filter(
        user_id=lead.chatbot.user_id, is_active=True,
    ).exists():
        return

    from .tasks import push_lead_to_crm
    lead_id = str(lead.id)
    transaction.on_commit(lambda: push_lead_to_crm.delay(lead_id))
