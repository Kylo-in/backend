# apps/crm/tasks.py

import logging

import requests
from celery import shared_task
from django.utils import timezone

from .models import CrmConnection, LeadSyncRecord
from .services import leadsquared

logger = logging.getLogger(__name__)


@shared_task(
    bind=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=30,          # 30s, 60s, 120s, …
    retry_backoff_max=1800,
    retry_jitter=True,
    max_retries=5,
)
def push_lead_to_crm(self, lead_id: str):
    """Push one lead to the account's active CRM connection(s).

    Idempotent: one LeadSyncRecord per (connection, lead); LeadSquared's
    Lead.Capture upserts by email, so retries and repeat capture events
    update the same CRM record instead of duplicating it.
    """
    from apps.flows.models import LeadCapture

    lead = (
        LeadCapture.objects
        .select_related("chatbot")
        .filter(id=lead_id)
        .first()
    )
    if lead is None:
        logger.warning("crm push: lead %s vanished, skipping", lead_id)
        return

    connections = CrmConnection.objects.filter(
        user_id=lead.chatbot.user_id, is_active=True,
    )
    for conn in connections:
        record, _ = LeadSyncRecord.objects.get_or_create(connection=conn, lead=lead)
        record.attempts += 1
        record.last_attempt_at = timezone.now()
        try:
            external_id = leadsquared.push_lead(
                conn.region_host, conn.access_key, conn.secret_key, lead,
            )
            record.status = LeadSyncRecord.STATUS_SYNCED
            record.external_id = external_id or record.external_id
            record.error = ""
            record.synced_count += 1
            record.save()
            CrmConnection.objects.filter(pk=conn.pk).update(last_push_at=timezone.now())
        except leadsquared.LeadSquaredError as e:
            # Permanent failure (bad keys / bad payload) — record it, don't retry.
            record.status = LeadSyncRecord.STATUS_FAILED
            record.error = str(e)[:1000]
            record.save()
            logger.warning("crm push: permanent failure for lead %s: %s", lead_id, e)
        except requests.RequestException as e:
            # Transient — persist the state, then let autoretry reschedule.
            record.status = LeadSyncRecord.STATUS_FAILED
            record.error = str(e)[:1000]
            record.save()
            raise
